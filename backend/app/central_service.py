import asyncio
import logging

import httpx
from rapidfuzz import fuzz

from .config import settings
from .central_identity import current_identity
from .normalization import fill_normalized_price
from .product_identity_integration import (
    central_identity_badge,
    central_search_identity_meta,
    diversify_by_supplier_normalized,
    finite_float,
    occurrence_key,
)
from datetime import UTC, datetime


log = logging.getLogger(__name__)


def _credentials() -> tuple[str, str]:
    if settings.central_identity_enabled:
        identity = current_identity.get()
        if identity is None or identity.expires_at <= datetime.now(UTC).replace(tzinfo=None):
            return "", ""
        return identity.username, identity.token
    return settings.central_username, settings.central_pin



def _check(response: httpx.Response) -> None:
    """Come raise_for_status, ma include il motivo restituito dal server (es. 'Credenziali non valide')."""
    if response.is_success:
        return
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            detail = " - ".join(str(body[k]) for k in ("message", "details", "hint", "error", "msg") if body.get(k))
    except Exception:  # noqa: BLE001
        detail = (response.text or "")[:200]
    path = response.request.url.path.rsplit("/", 1)[-1]
    raise httpx.HTTPStatusError(
        f"Supabase {response.status_code} su {path}: {detail or response.reason_phrase}"
        + (f" (utente «{_credentials()[0]}», credenziali personali)" if "Credenziali" in detail else ""),
        request=response.request,
        response=response,
    )


def configured() -> bool:
    return bool(settings.supabase_url and settings.supabase_publishable_key and _credentials()[0] and _credentials()[1])


def _identity_mode(explicit: str | None = None) -> str:
    """Modo consumatore locale; fallback legacy se il DB non è leggibile."""
    if explicit in {"off", "shadow", "on"}:
        return explicit
    try:
        from .database import SessionLocal
        from .product_identity import get_product_identity_mode

        db = SessionLocal()
        try:
            return get_product_identity_mode(db)
        finally:
            db.close()
    except Exception:  # noqa: BLE001
        return "off"


def _decorate_central_items(items: list[dict], mode: str) -> list[dict]:
    """Badge solo da contratto validato; ``identity`` grezza scartata."""
    decorated = []
    for item in items:
        if not isinstance(item, dict):
            continue
        copy = dict(item)
        copy.pop("identity", None)
        if not copy.get("supplier_name"):
            copy["supplier_name"] = copy.get("supplier") or copy.get("ragione_sociale")
        badge = central_identity_badge(
            copy.get("product_identity") if isinstance(copy.get("product_identity"), dict) else None,
            consumer_mode=mode,
            supplier_code=copy.get("supplier_code") or copy.get("codice_articolo_fornitore"),
        )
        if badge is not None:
            copy["identity"] = badge
        # Il centrale non conserva il prezzo normalizzato: si calcola in
        # lettura (nessuna scrittura su Supabase).
        decorated.append(fill_normalized_price(copy))
    return decorated


def _split_identity_preview(
    items: list[dict], *, mode: str, needles: list[str], product: str,
) -> tuple[list[dict], list[dict]]:
    """Separa alias/codice/candidato-only dal match legacy online.

    Il gateway può restituire una riga perché canonico/candidato/codice
    del contratto matcha la query mentre la descrizione fattura no:
    in ``off`` è esclusa, in ``shadow`` è preview separata fuori da
    risultati/totali/conteggi legacy, in ``on`` resta nel match set.
    Righe gateway non classificabili (fuzzy legacy) restano principali.
    """
    if mode == "on" or not product.strip():
        for item in items:
            item.setdefault("preview_only", False)
            item.setdefault("search_basis", "legacy_or_identity")
        return items, []
    needle_values = [needle.lower() for needle in needles if needle.strip()]
    product_tokens = [token for token in product.lower().split() if len(token) >= 3]
    main: list[dict] = []
    preview: list[dict] = []
    for item in items:
        legacy_hay = " ".join(str(item.get(key) or "") for key in (
            "original_description", "normalized_description",
            "supplier_name", "invoice_number",
        )).lower()
        contract = item.get("product_identity") if isinstance(item.get("product_identity"), dict) else {}
        identity_hay = " ".join(str(value or "") for value in (
            item.get("supplier_code"), item.get("codice_articolo_fornitore"),
            contract.get("canonical_name"), contract.get("candidate_canonical_name"),
            contract.get("supplier_code"), contract.get("supplier_code_normalized"),
            contract.get("product_uuid"), contract.get("candidate_product_uuid"),
        )).lower()
        legacy_match = bool(
            any(needle in legacy_hay for needle in needle_values)
            or (product_tokens and all(token in legacy_hay for token in product_tokens))
        )
        identity_match = bool(
            identity_hay.strip()
            and (
                any(needle in identity_hay for needle in needle_values)
                or (product_tokens and all(token in identity_hay for token in product_tokens))
            )
        )
        if legacy_match or not identity_match:
            item["preview_only"] = False
            item["search_basis"] = "legacy_description" if legacy_match else "gateway_unclassified"
            main.append(item)
        elif mode == "shadow":
            item["preview_only"] = True
            item["search_basis"] = "identity_preview"
            preview.append(item)
        # off: alias/codice/candidato-only escluso, nessuna preview.
    return main, preview


def _central_search_result(
    items_all: list[dict], *, cap: int, mode: str, query: str,
    offset: int = 0, preview_items: list[dict] | None = None,
    extra: dict | None = None,
) -> dict:
    """Ordina (tier affidabili prima solo in on), conta, poi pagina.

    Conteggi fornitori/reliable/would-include su tutto il pool scaricato
    e deduplicato, prima di offset/limit. ``total`` è il pool fetched
    dichiarato (``total_is_fetched_pool``), non un totale remoto ignoto;
    troncamento/scope arrivano in ``extra`` dal fetch. La preview shadow
    ha risultati/totali/conteggi separati.
    """
    offset = max(0, int(offset or 0))
    cap = max(1, int(cap or 50))
    preview_items = preview_items or []

    def ordered(source: list[dict]) -> list[dict]:
        if mode != "on":
            # Off/shadow: ordine legacy diversificato per fornitore
            # (forma societaria unita), nessun tier identità.
            return diversify_by_supplier_normalized(
                source, supplier_key="supplier_name"
            )
        result: list[dict] = []
        for tier in (0, 1, 2):
            result.extend(diversify_by_supplier_normalized(
                [
                    item for item in source
                    if (
                        0 if (item.get("identity") or {}).get("reliable") is True
                        else 1 if (item.get("identity") or {}).get("would_be_reliable") is True
                        else 2
                    ) == tier
                ],
                supplier_key="supplier_name",
            ))
        return result

    ordered_items = ordered(items_all)
    ordered_preview = ordered(preview_items)
    page = ordered_items[offset:offset + cap]
    preview_page = ordered_preview[:cap]
    extra = dict(extra or {})
    fetched_truncated = bool(extra.get("fetched_truncated"))
    has_more_known = offset + len(page) < len(items_all)
    preview_meta = central_search_identity_meta(
        preview_items, consumer_mode=mode,
        counts_basis="fetched_identity_preview_before_offset_limit",
    )
    return {
        "enabled": True,
        "items": page,
        "count": len(page),
        "total": len(items_all),
        "pool_total": len(items_all),
        "total_is_fetched_pool": True,
        "fetched_total": len(items_all) + len(preview_items),
        "fetched_truncated": fetched_truncated,
        "truncated": fetched_truncated,
        "scope": extra.pop("scope", "fetched_pool"),
        "offset": offset,
        "limit": cap,
        "has_more": has_more_known,
        "has_more_known": has_more_known,
        "has_more_unknown": bool(fetched_truncated and not has_more_known),
        "next_offset": offset + len(page) if has_more_known else None,
        "offset_beyond_fetched_pool": bool(offset >= len(items_all) and items_all),
        "identity_tiers": (
            ["reliable", "would_be", "other"] if mode == "on"
            else ["legacy_supplier_diversified"]
        ),
        "identity_preview_results": preview_page,
        "identity_preview_total": len(preview_items),
        "identity_preview_returned": len(preview_page),
        "identity_preview_truncated": bool(
            fetched_truncated or len(preview_page) < len(preview_items)
        ),
        "identity_preview_suppliers": preview_meta["suppliers"],
        "identity_preview_supplier_count": preview_meta["supplier_count"],
        "identity_preview_suppliers_would_include": preview_meta["suppliers_would_include"],
        "identity_preview_supplier_count_would_include": preview_meta["supplier_count_would_include"],
        "query": query,
        **central_search_identity_meta(
            items_all, consumer_mode=mode,
            counts_basis="fetched_deduped_before_limit",
        ),
        **extra,
    }

def _central_search_empty(
    mode: str, *, enabled: bool, message: str, offset: int = 0, limit: int = 50,
) -> dict:
    return {
        "enabled": enabled,
        "items": [],
        "count": 0,
        "total": 0,
        "pool_total": 0,
        "total_is_fetched_pool": True,
        "fetched_total": 0,
        "fetched_truncated": False,
        "truncated": False,
        "scope": "fetched_pool_empty",
        "offset": max(0, int(offset or 0)),
        "limit": max(1, min(int(limit or 50), 500)),
        "has_more": False,
        "has_more_known": False,
        "has_more_unknown": False,
        "next_offset": None,
        "identity_preview_results": [],
        "identity_preview_total": 0,
        "identity_preview_returned": 0,
        "identity_preview_truncated": False,
        "message": message,
        **central_search_identity_meta(
            [], consumer_mode=mode,
            counts_basis="fetched_deduped_before_limit",
        ),
    }


async def central_invoice_search(
    query: str = "", limit: int = 50, identity_mode: str | None = None,
    offset: int = 0,
) -> dict:
    mode = _identity_mode(identity_mode)
    offset = max(0, int(offset or 0))
    if not configured():
        return _central_search_empty(
            mode, enabled=False, message="Supabase centrale non configurato",
            offset=offset, limit=limit,
        )
    from .product_taxonomy import extract_product_query, search_terms

    # Domande NL («chi mi vende meglio i bomboloni») → cerca solo il prodotto.
    product = (extract_product_query(query) or query or "").strip()
    needles = []
    for term in (product, *search_terms(product)):
        cleaned = (term or "").strip()
        if cleaned and cleaned.lower() not in {n.lower() for n in needles}:
            needles.append(cleaned)
    if not needles and query.strip():
        needles = [query.strip()]

    url = settings.supabase_url.rstrip("/") + f"/functions/v1/{settings.central_function}"
    headers = {"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"}
    cap = max(1, min(limit, 500))
    # In shadow/on si scarica il massimo per termine prima di ordinare
    # per tier e contare: un limit piccolo non deve espellere righe
    # affidabili/would-include né falsare i conteggi fornitori.
    fetch_limit = min(2000, max(500 if mode != "off" else cap, offset + cap))
    fetched_truncated = len(needles) > 12
    fetch_partial = False
    try:
        items: list[dict] = []
        seen: set[tuple[tuple, int]] = set()
        async with httpx.AsyncClient(timeout=20) as client:
            async def fetch(needle: str) -> list[dict]:
                payload = {
                    "action": "search_invoices",
                    "username": _credentials()[0],
                    "pin": _credentials()[1],
                    "query": needle,
                    "limit": fetch_limit,
                }
                response = await client.post(url, json=payload, headers=headers)
                _check(response)
                data = response.json()
                return data.get("items", []) if isinstance(data, dict) else []

            # Interrogazioni in parallelo (prima erano una dopo l'altra): stessa copertura, molto più veloce.
            batches = await asyncio.gather(*(fetch(needle) for needle in needles[:12]), return_exceptions=True)
        failures = [b for b in batches if isinstance(b, Exception)]
        fetch_partial = bool(failures)
        fetched_truncated = bool(
            fetched_truncated or fetch_partial
            or any(isinstance(batch, list) and len(batch) >= fetch_limit for batch in batches)
        )
        if failures and len(failures) == len(batches):
            raise failures[0]
        if failures:
            log.warning("Ricerca fatture centrale: %s interrogazioni su %s fallite (%s)", len(failures), len(batches), failures[0])
        for batch in batches:
            if isinstance(batch, Exception):
                continue
            occurrences: dict[tuple, int] = {}
            for item in batch:
                if not isinstance(item, dict):
                    continue
                # Dedupe a occorrenze tra batch/termini: linee identiche
                # distinte nella stessa risposta restano distinte, la stessa
                # linea ripetuta da un altro termine si assorbe. Fornitore
                # senza forma societaria (S.R.L.=SRL=S.p.A.).
                dedupe = (
                    occurrence_key(item),
                    finite_float(item.get("quantity")),
                    finite_float(item.get("unit_price")),
                )
                occurrence = occurrences.get(dedupe, 0)
                occurrences[dedupe] = occurrence + 1
                if (dedupe, occurrence) in seen:
                    continue
                seen.add((dedupe, occurrence))
                items.append(item)
        items = _decorate_central_items(items, mode)
        if not items and product and len(product) >= 3:
            # Retry sul prefisso prodotto (bo…), non sulla frase NL (Ch…).
            prefix = product[:2]
            async with httpx.AsyncClient(timeout=20) as retry_client:
                broad = await retry_client.post(
                    url,
                    json={
                        "action": "search_invoices",
                        "username": _credentials()[0],
                        "pin": _credentials()[1],
                        "query": prefix,
                        "limit": fetch_limit,
                    },
                    headers=headers,
                )
            if broad.is_success:
                candidates = broad.json().get("items", []) if isinstance(broad.json(), dict) else []
                fetched_truncated = bool(fetched_truncated or len(candidates) >= fetch_limit)
                ranked = []
                needle = product.lower()
                for item in candidates:
                    fields = [str(item.get(k) or "").lower() for k in ("original_description", "normalized_description", "supplier_name")]
                    score = max((fuzz.WRatio(needle, field) for field in fields if field and len(field) >= len(needle) * .75), default=0)
                    if score >= 70:
                        ranked.append((score, item))
                # Score legacy come ordine base; tier/conteggi/limit
                # sono applicati da _central_search_result come sopra.
                items = _decorate_central_items(
                    [item for _, item in sorted(
                        ranked, key=lambda pair: pair[0], reverse=True
                    )],
                    mode,
                )
        main_items, preview_items = _split_identity_preview(
            items, mode=mode, needles=needles, product=product or query,
        )
        return _central_search_result(
            main_items, cap=cap, mode=mode, query=product or query,
            offset=offset, preview_items=preview_items,
            extra={
                "fetched_truncated": fetched_truncated,
                "fetch_partial": fetch_partial,
                "fetch_limit_per_term": fetch_limit,
                "fetch_terms": min(len(needles), 12),
                "fetch_terms_total": len(needles),
                "scope": (
                    "fetched_pool_capped_per_term"
                    if fetched_truncated else "fetched_pool_complete_for_terms"
                ),
            },
        )
    except Exception as exc:
        return _central_search_empty(
            mode, enabled=True, message=str(exc), offset=offset, limit=limit,
        )


async def central_invoice_page(offset: int = 0, limit: int = 500, since: str | None = None) -> dict:
    if not configured(): return {"enabled": False, "items": [], "total": 0}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_invoice_page"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_offset": max(0, offset), "p_limit": max(1, min(limit, 500)), "p_since": since or None}
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        if response.is_success:
            return response.json()
        # Older Supabase projects may have the RPC deployed without the anon
        # execute grant. The gateway is already authenticated and exposes the
        # same central search view, so use it as a safe compatibility fallback.
        if response.status_code in {401, 403}:
            fallback = await central_invoice_search("", min(limit, 500))
            flat_items = fallback.get("items", [])
            grouped: dict[str, dict] = {}
            for row in flat_items:
                key = str(row.get("source_hash") or row.get("id"))
                invoice = grouped.setdefault(key, {
                    "id": row.get("id"), "source_hash": row.get("source_hash"),
                    "source_filename": row.get("source_filename"), "invoice_number": row.get("invoice_number"),
                    "invoice_date": row.get("invoice_date"), "taxable": row.get("taxable", 0),
                    "vat": row.get("vat", 0), "total": row.get("total", 0), "currency": row.get("currency", "EUR"),
                    "destination_hotel": row.get("destination_hotel"), "supplier_name": row.get("supplier_name"), "rows": [],
                })
                if row.get("original_description") is not None:
                    invoice["rows"].append({
                        "original_description": row.get("original_description"),
                        "normalized_description": row.get("normalized_description"),
                        "quantity": row.get("quantity"), "unit_price": row.get("unit_price"),
                        "line_total": row.get("line_total"), "analysis_status": row.get("analysis_status"),
                        "normalized_price": row.get("normalized_price"),
                        "normalized_unit": row.get("normalized_unit"),
                        "original_unit": row.get("original_unit"),
                        "supplier_code": row.get("supplier_code") or row.get("codice_articolo_fornitore"),
                        "codice_articolo_fornitore": row.get("codice_articolo_fornitore") or row.get("supplier_code"),
                        # Contratto identità conservato per la cache locale.
                        "product_identity": row.get("product_identity") if isinstance(row.get("product_identity"), dict) else None,
                    })
            return {"items": list(grouped.values()), "offset": offset, "limit": limit, "total": len(grouped), "fallback": True}
        _check(response)


async def central_review_upsert(review: dict) -> dict:
    if not configured(): return {"enabled": False, "synced": False}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_review_upsert"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_review": review}
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        _check(response)
        return {"enabled": True, "synced": True, "remote": response.json()}


async def central_review_page(offset: int = 0, limit: int = 500, since: str | None = None) -> dict:
    if not configured(): return {"enabled": False, "items": [], "total": 0}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_review_page"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_offset": max(0, offset), "p_limit": max(1, min(limit, 500)), "p_since": since or None}
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Authorization": f"Bearer {settings.supabase_publishable_key or ''}", "Content-Type": "application/json"})
        _check(response)
        return response.json()


async def central_invoice_upsert(*, source_hash: str, source_filename: str, supplier: dict, invoice: dict, rows: list[dict]) -> dict:
    if not configured():
        return {"enabled": False, "synced": False, "message": "Supabase centrale non configurato"}
    url = settings.supabase_url.rstrip("/") + f"/functions/v1/{settings.central_function}"
    payload = {"action": "upsert_invoice", "username": _credentials()[0], "pin": _credentials()[1],
               "source_hash": source_hash, "source_filename": source_filename, "supplier": supplier, "invoice": invoice, "rows": rows}
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
            _check(response)
        return {"enabled": True, "synced": True, "remote": response.json() if response.content else {}}
    except Exception as exc:
        return {"enabled": True, "synced": False, "message": str(exc)}


async def central_invoice_detail(source_hash: str) -> dict:
    if not configured():
        return {"enabled": False, "items": []}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_invoice_detail"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_source_hash": source_hash}
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        _check(response)
        return response.json()


async def central_product_summary() -> dict:
    if not configured():
        return {"enabled": False, "product_rows": 0, "distinct_products": 0}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_product_summary"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1]}
    async with httpx.AsyncClient(timeout=20) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        _check(response)
        data = response.json()
    return {"enabled": True, **(data if isinstance(data, dict) else {})}


async def central_product_page(query: str = "", limit: int = 200) -> dict:
    if not configured():
        return {"enabled": False, "items": [], "total": 0, "message": "Supabase centrale non configurato"}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_product_page"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_query": query, "p_limit": max(1, min(limit, 2000))}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
            _check(response)
            data = response.json()
        return {"enabled": True, **(data if isinstance(data, dict) else {})}
    except httpx.HTTPStatusError as exc:
        # A stale/missing RPC in Supabase must not turn a local report into a
        # 500. The caller can continue with the local archive and surface the
        # remote diagnostic separately.
        return {"enabled": True, "items": [], "total": 0, "message": f"Catalogo centrale non disponibile ({exc.response.status_code})"}
    except httpx.HTTPError as exc:
        return {"enabled": True, "items": [], "total": 0, "message": f"Catalogo centrale non raggiungibile: {exc}"}


async def central_product_detail(canonical_name: str) -> dict:
    if not configured():
        return {"enabled": False, "product": None, "history": []}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_product_detail"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_canonical_name": canonical_name}
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        _check(response)
        data = response.json()
    return data if isinstance(data, dict) else {"product": None, "history": []}


async def central_supplier_page(query: str = "", limit: int = 200) -> dict:
    if not configured():
        return {"enabled": False, "items": [], "total": 0, "message": "Supabase centrale non configurato"}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_supplier_page"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_query": query, "p_limit": max(1, min(limit, 2000))}
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        _check(response)
        data = response.json()
    return {"enabled": True, **(data if isinstance(data, dict) else {"items": []})}


async def central_supplier_detail(supplier_id: str) -> dict:
    if not configured():
        return {"enabled": False, "supplier": None, "invoices": [], "categories": []}
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_supplier_detail"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_supplier_id": supplier_id}
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
        _check(response)
        data = response.json()
    return data if isinstance(data, dict) else {"supplier": None, "invoices": [], "categories": []}



async def central_sheet_save(supplier_key: str, supplier_name: str, filename: str | None, payload: dict) -> bool:
    """Condivide il foglio ordini del fornitore su Supabase. False se il centrale non è configurato o non risponde."""
    if not configured():
        return False
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_supplier_sheet_save"
    body = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_supplier_key": supplier_key,
            "p_supplier_name": supplier_name, "p_filename": filename, "p_payload": payload}
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(url, json=body, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
            _check(response)
        return True
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Condivisione foglio ordini non riuscita: %s", exc)
        return False


async def central_sheet_get(supplier_key: str) -> dict | None:
    """Foglio ordini condiviso (supplier_name, filename, imported_at, data) o None."""
    if not configured():
        return None
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_supplier_sheet_get"
    body = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_supplier_key": supplier_key}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(url, json=body, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
            _check(response)
            data = response.json()
        return data if isinstance(data, dict) and data.get("data") else None
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("Lettura foglio ordini condiviso non riuscita: %s", exc)
        return None
