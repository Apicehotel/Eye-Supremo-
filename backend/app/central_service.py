import asyncio
import logging
import json
import re

import httpx
from rapidfuzz import fuzz

from .config import settings
from .central_identity import current_identity
from .db_migrations import normalize_supplier_code
from .normalization import fill_normalized_price, normalize_text
from .product_identity_integration import (
    central_identity_badge,
    central_search_identity_meta,
    diversify_by_supplier_normalized,
    finite_float,
    occurrence_key,
    validate_central_identity_contract,
)
from datetime import UTC, datetime


log = logging.getLogger(__name__)

# Contratto repo della RPC catalogo: limit least(greatest(p_limit,1),500).
CENTRAL_CATALOG_RPC_LIMIT = 500

# Codici destinazione hotel ammessi sul centrale (colonna
# eye_central_invoices.destination_hotel, etichette nella Home online).
# Sono i codici degli hotel seed in eye_services.HOTELS: la destinazione
# locale (InvoiceMeta.hotel.code) viene inviata solo se e' uno di questi;
# qualsiasi altro valore diventa None, mai un dato sporco sul centrale.
CENTRAL_DESTINATION_HOTELS = frozenset({"gio", "choco", "brigantino"})


def validated_destination_hotel(code: object) -> str | None:
    """Normalizza un codice destinazione per l'upsert centrale.

    Accetta solo i tre codici ammessi (case/whitespace tollerati); None,
    stringhe vuote e codici sconosciuti diventano None (fattura senza
    destinazione attribuita), mai un valore inventato.
    """
    if not isinstance(code, str):
        return None
    normalized = code.strip().lower()
    return normalized if normalized in CENTRAL_DESTINATION_HOTELS else None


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
    if not product.strip():
        for item in items:
            item.setdefault("preview_only", False)
            item.setdefault("search_basis", "legacy_or_identity")
        return items, []
    from .product_taxonomy import (
        PRODUCT_FAMILY_ALIASES, QUESTION_FILLERS, exact_phrases,
        match_terms, search_terms,
    )

    exact = exact_phrases(product)
    needle_normalized = normalize_text(product)

    def tokens_of(text: str) -> tuple[str, ...]:
        return tuple(
            token for token in normalize_text(text).split()
            if token not in QUESTION_FILLERS
        )

    token_groups: list[list[tuple[str, ...]]] = []
    if needle_normalized in PRODUCT_FAMILY_ALIASES:
        token_groups = [[
            tokens_of(variant)
            for variant in PRODUCT_FAMILY_ALIASES[needle_normalized]
            if tokens_of(variant)
        ]]
    else:
        for token in tokens_of(product):
            alternatives: list[tuple[str, ...]] = [(token,)]
            for variant in (
                *PRODUCT_FAMILY_ALIASES.get(token, ()),
                *search_terms(token), *match_terms(token),
            ):
                variant_tokens = tokens_of(variant)
                if variant_tokens and variant_tokens not in alternatives:
                    alternatives.append(variant_tokens)
            token_groups.append(alternatives)

    def token_matches(token: str, words: list[str]) -> bool:
        if token in words:
            return True
        core = token[:-1] if len(token) >= 7 and token[-1] in "aeiou" else token
        if len(core) >= 6 and any(core in word for word in words):
            return True
        return any(
            abs(len(token) - len(word)) <= 2 and fuzz.ratio(token, word) >= 90
            for word in words
        )

    def classify(texts: list[str]) -> tuple[bool, bool]:
        """(match completo, match parziale multi-token)."""
        partial = False
        for text in texts:
            normalized = normalize_text(text or "")
            if not normalized:
                continue
            if exact and any(
                normalize_text(phrase) in normalized for phrase in exact
            ):
                return True, False
            if needle_normalized == normalized:
                return True, False
            words = normalized.split()
            matched_groups = 0
            for alternatives in token_groups:
                if any(
                    all(token_matches(token, words) for token in variant)
                    for variant in alternatives
                ):
                    matched_groups += 1
            if token_groups and matched_groups == len(token_groups):
                return True, False
            if len(token_groups) > 1 and matched_groups:
                partial = True
        return False, partial

    main: list[dict] = []
    preview: list[dict] = []
    for item in items:
        legacy_match, legacy_partial = classify([
            str(item.get(key) or "") for key in (
                "original_description", "normalized_description",
            )
        ])
        badge = item.get("identity") if isinstance(item.get("identity"), dict) else {}
        identity_texts = [
            str(badge.get(key) or "") for key in (
                "canonical_name", "candidate_canonical_name",
                "product_uuid", "candidate_product_uuid",
            )
        ]
        if not any(identity_texts):
            # Off: badge assente, ma contratto validato decide se la
            # riga è alias/candidato-only (rejected/conflict: nessun
            # candidato qualificato, mai identity-only).
            contract = item.get("product_identity")
            if isinstance(contract, dict) and contract:
                validated = validate_central_identity_contract(contract)
                identity_texts = [
                    str(validated.get(key) or "") for key in (
                        "canonical_name", "candidate_canonical_name",
                        "product_uuid", "candidate_product_uuid",
                    )
                ]
        identity_match, _identity_partial = classify(identity_texts)
        supplier_code = item.get("supplier_code") or item.get("codice_articolo_fornitore")
        if (
            not identity_match and supplier_code
            and normalize_supplier_code(supplier_code)
            and normalize_supplier_code(supplier_code)
            == normalize_supplier_code(product)
        ):
            identity_match = True
        if legacy_partial and not legacy_match and not identity_match:
            # Gateway ha restituito la riga per un solo token di una
            # query multi-parola: non è il prodotto cercato.
            continue
        if mode == "on":
            item["preview_only"] = False
            item["search_basis"] = (
                "legacy_description" if legacy_match
                else "identity" if identity_match
                else "gateway_unclassified"
            )
            main.append(item)
        elif legacy_match or not identity_match:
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
    extra: dict | None = None, identity_preview_offset: int = 0,
) -> dict:
    """Ordina (tier affidabili prima solo in on), conta, poi pagina.

    Conteggi fornitori/reliable/would-include su tutto il pool scaricato
    e deduplicato, prima di offset/limit. ``total`` è il pool fetched
    dichiarato (``total_is_fetched_pool``), non un totale remoto ignoto;
    troncamento/scope arrivano in ``extra`` dal fetch. La preview shadow
    ha risultati/totali/conteggi separati.
    """
    offset = max(0, int(offset or 0))
    preview_offset = max(0, int(identity_preview_offset or 0))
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
    # Preview shadow paginabile a parte con identity_preview_offset:
    # offset main non la sposta, i conteggi restano su tutto il pool.
    preview_page = ordered_preview[preview_offset:preview_offset + cap]
    extra = dict(extra or {})
    fetched_truncated = bool(extra.get("fetched_truncated"))
    has_more_known = offset + len(page) < len(items_all)
    preview_has_more = preview_offset + len(preview_page) < len(preview_items)
    preview_meta = central_search_identity_meta(
        preview_items, consumer_mode=mode,
        counts_basis="fetched_identity_preview_before_offset_limit",
    )
    main_meta = central_search_identity_meta(
        items_all, consumer_mode=mode,
        counts_basis="fetched_deduped_before_limit",
    )
    producer_modes: dict[str, int] = {}
    for meta in (main_meta, preview_meta):
        for producer_mode, count in meta["identity"]["producer_modes"].items():
            producer_modes[producer_mode] = producer_modes.get(producer_mode, 0) + count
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
        "offset_beyond_fetched_pool": bool(
            offset >= len(items_all) and (items_all or offset)
        ),
        "fetched_over_cap": bool(extra.get("fetched_over_cap")),
        "fetched_total_incoherent": bool(extra.get("fetched_total_incoherent")),
        "ordering_scope": "fetched_deduped_before_limit",
        "identity_tiers": (
            ["reliable", "would_be", "other"] if mode == "on"
            else ["legacy_supplier_diversified"]
        ),
        "identity_preview_results": preview_page,
        "identity_preview_total": len(preview_items),
        "identity_preview_returned": len(preview_page),
        "identity_preview_offset": preview_offset,
        "identity_preview_limit": cap,
        "identity_preview_has_more": preview_has_more,
        "identity_preview_has_more_known": preview_has_more,
        "identity_preview_has_more_unknown": bool(
            fetched_truncated and not preview_has_more
        ),
        "identity_preview_next_offset": (
            preview_offset + len(preview_page) if preview_has_more else None
        ),
        "identity_preview_offset_beyond_pool": bool(
            preview_offset >= len(preview_items)
            and (preview_items or preview_offset)
        ),
        "identity_preview_truncated": bool(
            fetched_truncated or len(preview_page) < len(preview_items)
        ),
        "identity_preview_suppliers": preview_meta["suppliers"],
        "identity_preview_supplier_count": preview_meta["supplier_count"],
        "identity_preview_suppliers_would_include": preview_meta["suppliers_would_include"],
        "identity_preview_supplier_count_would_include": preview_meta["supplier_count_would_include"],
        "query": query,
        "producer_modes": dict(sorted(producer_modes.items())),
        "producer_modes_mixed": len([
            count for count in producer_modes.values() if count
        ]) > 1,
        **main_meta,
        **extra,
    }

def _central_search_empty(
    mode: str, *, enabled: bool, message: str, offset: int = 0, limit: int = 50,
    identity_preview_offset: int = 0, fetch_partial: bool = False,
    fetch_failed: bool = False, fetched_by_term: list[dict] | None = None,
) -> dict:
    preview_offset = max(0, int(identity_preview_offset or 0))
    return {
        "enabled": enabled,
        "items": [],
        "count": 0,
        "total": 0,
        "pool_total": 0,
        "total_is_fetched_pool": True,
        "fetched_total": 0,
        "fetched_truncated": bool(fetch_partial or fetch_failed),
        "truncated": bool(fetch_partial or fetch_failed),
        "fetch_partial": bool(fetch_partial),
        "fetch_failed": bool(fetch_failed),
        "fetched_by_term": fetched_by_term or [],
        "scope": "fetched_pool_unavailable" if fetch_failed else "fetched_pool_empty",
        "offset": max(0, int(offset or 0)),
        "limit": max(1, min(int(limit or 50), 500)),
        "has_more": False,
        "has_more_known": False,
        "has_more_unknown": bool(fetch_partial or fetch_failed),
        "next_offset": None,
        "offset_beyond_fetched_pool": bool(max(0, int(offset or 0))),
        "fetched_over_cap": False,
        "fetched_total_incoherent": False,
        "ordering_scope": "fetched_deduped_before_limit",
        "identity_preview_results": [],
        "identity_preview_total": 0,
        "identity_preview_returned": 0,
        "identity_preview_offset": preview_offset,
        "identity_preview_limit": max(1, min(int(limit or 50), 500)),
        "identity_preview_has_more": False,
        "identity_preview_has_more_known": False,
        "identity_preview_has_more_unknown": False,
        "identity_preview_next_offset": None,
        "identity_preview_offset_beyond_pool": False,
        "identity_preview_truncated": False,
        "message": message,
        **central_search_identity_meta(
            [], consumer_mode=mode,
            counts_basis="fetched_deduped_before_limit",
        ),
    }


async def central_invoice_search(
    query: str = "", limit: int = 50, identity_mode: str | None = None,
    offset: int = 0, identity_preview_offset: int = 0,
) -> dict:
    mode = _identity_mode(identity_mode)
    offset = max(0, int(offset or 0))
    preview_offset = max(0, int(identity_preview_offset or 0))
    if not configured():
        return _central_search_empty(
            mode, enabled=False, message="Supabase centrale non configurato",
            offset=offset, limit=limit,
            identity_preview_offset=preview_offset,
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
    if query.strip() and all(len(n.strip()) < 2 for n in needles):
        # Query «vuota di fatto» (spazi soli/singola lettera): perimetro
        # vuoto dichiarato, mai l'intero archivio centrale come risultato.
        return _central_search_empty(
            mode, enabled=True,
            message="Ricerca troppo corta: servono almeno 2 caratteri",
            offset=offset, limit=limit,
            identity_preview_offset=preview_offset,
        )

    url = settings.supabase_url.rstrip("/") + f"/functions/v1/{settings.central_function}"
    headers = {"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"}
    cap = max(1, min(limit, 500))
    # In shadow/on si scarica il massimo per termine prima di ordinare
    # per tier e contare: un limit piccolo non deve espellere righe
    # affidabili/would-include né falsare i conteggi fornitori.
    fetch_limit = min(2000, max(500 if mode != "off" else cap, offset + cap))
    fetched_truncated = len(needles) > 12
    fetch_partial = False
    fetched_over_cap = False
    fetched_total_incoherent = False
    fetched_by_term: list[dict] = []
    try:
        items: list[dict] = []
        seen: set[tuple[tuple, int]] = set()
        async with httpx.AsyncClient(timeout=20) as client:
            async def fetch(needle: str) -> tuple[list[dict], int | None]:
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
                if not isinstance(data, dict):
                    return [], None
                batch_items = data.get("items", [])
                batch_total = data.get("total")
                return (
                    batch_items if isinstance(batch_items, list) else [],
                    batch_total if type(batch_total) is int and batch_total >= 0 else None,
                )

            # Interrogazioni in parallelo (prima erano una dopo l'altra): stessa copertura, molto più veloce.
            batches = await asyncio.gather(*(fetch(needle) for needle in needles[:12]), return_exceptions=True)
        failures = [b for b in batches if isinstance(b, Exception)]
        fetch_partial = bool(failures)
        fetched_truncated = bool(fetched_truncated or fetch_partial)
        for needle, batch in zip(needles[:12], batches):
            if isinstance(batch, Exception):
                fetched_by_term.append({
                    "term": needle, "fetched": 0, "total": None,
                    "truncated": True, "over_cap": False,
                    "total_incoherent": False, "error": True,
                })
                continue
            batch_items, batch_total = batch
            over_cap = len(batch_items) > fetch_limit
            incoherent = batch_total is not None and batch_total < len(batch_items)
            truncated = bool(
                over_cap or incoherent
                or (batch_total is not None and batch_total > len(batch_items))
                or (batch_total is None and len(batch_items) >= fetch_limit)
            )
            fetched_over_cap = fetched_over_cap or over_cap
            fetched_total_incoherent = fetched_total_incoherent or incoherent
            fetched_truncated = fetched_truncated or truncated
            fetched_by_term.append({
                "term": needle,
                "fetched": min(len(batch_items), fetch_limit),
                "fetched_raw": len(batch_items),
                "total": None if incoherent else batch_total,
                "truncated": truncated,
                "over_cap": over_cap,
                "total_incoherent": incoherent,
            })
        if failures and len(failures) == len(batches):
            raise failures[0]
        if failures:
            log.warning("Ricerca fatture centrale: %s interrogazioni su %s fallite (%s)", len(failures), len(batches), failures[0])
        for batch in batches:
            if isinstance(batch, Exception):
                continue
            batch_items, _batch_total = batch
            occurrences: dict[tuple, int] = {}
            # Oltre cap dichiarato: pool tagliato al cap per termine.
            for item in batch_items[:fetch_limit]:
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
                broad_data = broad.json() if isinstance(broad.json(), dict) else {}
                candidates = broad_data.get("items", []) if isinstance(broad_data.get("items", []), list) else []
                broad_total = broad_data.get("total")
                broad_total = broad_total if type(broad_total) is int and broad_total >= 0 else None
                fetched_over_cap = fetched_over_cap or len(candidates) > fetch_limit
                fetched_total_incoherent = fetched_total_incoherent or bool(
                    broad_total is not None and broad_total < len(candidates)
                )
                fetched_truncated = bool(
                    fetched_truncated or fetched_over_cap
                    or fetched_total_incoherent
                    or (broad_total is not None and broad_total > len(candidates))
                    or (broad_total is None and len(candidates) >= fetch_limit)
                )
                candidates = candidates[:fetch_limit]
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
            else:
                fetch_partial = True
                fetched_truncated = True
                fetched_by_term.append({
                    "term": prefix, "fetched": 0, "total": None,
                    "truncated": True, "over_cap": False,
                    "total_incoherent": False, "error": True,
                    "message": f"Retry centrale non riuscito ({broad.status_code})",
                })
        main_items, preview_items = _split_identity_preview(
            items, mode=mode, needles=needles, product=product or query,
        )
        return _central_search_result(
            main_items, cap=cap, mode=mode, query=product or query,
            offset=offset, preview_items=preview_items,
            identity_preview_offset=preview_offset,
            extra={
                "fetched_truncated": fetched_truncated,
                "fetch_partial": fetch_partial,
                "fetch_limit_per_term": fetch_limit,
                "fetched_over_cap": fetched_over_cap,
                "fetched_total_incoherent": fetched_total_incoherent,
                "fetched_by_term": fetched_by_term,
                "fetch_terms": min(len(needles), 12),
                "fetch_terms_total": len(needles),
                "scope": (
                    "fetched_pool_partial_terms_failed" if fetch_partial
                    else "fetched_pool_capped_per_term"
                    if fetched_truncated else "fetched_pool_complete_for_terms"
                ),
                **({
                    "message": (
                        "Ricerca centrale parziale: alcuni termini non "
                        "hanno risposto, totale remoto ignoto"
                    ),
                    "fetch_failed_terms": sum(
                        1 for term in fetched_by_term if term.get("error")
                    ),
                } if fetch_partial else {}),
            },
        )
    except Exception as exc:
        return _central_search_empty(
            mode, enabled=True, message=str(exc), offset=offset, limit=limit,
            identity_preview_offset=preview_offset,
            fetch_partial=bool(fetched_by_term) and not all(
                term.get("error") for term in fetched_by_term
            ),
            fetch_failed=True,
            fetched_by_term=fetched_by_term,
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


async def central_invoice_upsert(*, source_hash: str, source_filename: str, supplier: dict, invoice: dict, rows: list[dict], destination_hotel: str | None = None) -> dict:
    if not configured():
        return {"enabled": False, "synced": False, "message": "Supabase centrale non configurato"}
    url = settings.supabase_url.rstrip("/") + f"/functions/v1/{settings.central_function}"
    # destination_hotel: campo top-level letto dal gateway (body.destination_hotel).
    # I gateway precedenti lo ignoravano senza validare i campi del body
    # (nessun rifiuto per campi extra): lo leggevano gia' ma il backend non
    # lo inviava mai, e la colonna centrale restava NULL. Ora viene sempre
    # inviato, validato sui tre codici ammessi; i gateway aggiornati lo
    # rivalidano lato server, quelli vecchi lo salvano cosi' com'e' (gia'
    # normalizzato qui) o lo ignorano se antecedenti alla colonna.
    payload = {"action": "upsert_invoice", "username": _credentials()[0], "pin": _credentials()[1],
               "source_hash": source_hash, "source_filename": source_filename, "supplier": supplier, "invoice": invoice, "rows": rows,
               "destination_hotel": validated_destination_hotel(destination_hotel)}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0, read=20.0, write=10.0, pool=5.0)) as client:
            response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
            _check(response)
        return {"enabled": True, "synced": True, "remote": response.json() if response.content else {}}
    except Exception as exc:
        return {"enabled": True, "synced": False, "message": str(exc)}


async def central_identity_gateway_action(action: str, payload: dict) -> dict:
    """Azione identity-sync-v1 sul gateway esistente (C2).

    Restituisce anche i corpi 422 con esiti per evento (shadow/push
    parziali): è il chiamante a validare shape e decidere ack/retry.
    Credenziali = sessione personale o legacy, come le altre azioni.
    """
    if not configured():
        raise RuntimeError("gateway_unavailable")
    url = settings.supabase_url.rstrip("/") + f"/functions/v1/{settings.central_function}"
    body = {"action": action, "username": _credentials()[0], "pin": _credentials()[1], **payload}
    async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0, read=20.0, write=10.0, pool=5.0)) as client:
        response = await client.post(
            url, json=body,
            headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"},
        )
    try:
        def no_duplicates(pairs):
            out = {}
            for key, value in pairs:
                if key in out:
                    raise ValueError("duplicate_json_key")
                out[key] = value
            return out
        data = json.loads(response.text, object_pairs_hook=no_duplicates,
                          parse_constant=lambda value: (_ for _ in ()).throw(
                              ValueError("non_finite_json")))
    except ValueError:
        data = {}
    # Solo codici macchina: un code libero del gateway non deve finire in
    # eccezioni/risposte API (potrebbe contenere testo non dichiarato).
    raw_code = str(data.get("code") or "") if isinstance(data, dict) else ""
    code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) else ""
    if isinstance(data, dict) and response.is_success:
        return data
    # Solo push/shadow 422 portano esiti per evento da processare; register/
    # revoke/transfer 409/422 sono errori strutturati, mai successi mascherati.
    if isinstance(data, dict) and response.status_code == 422 and action in {
            "identity_push", "identity_shadow_check"} and isinstance(data.get("results"), list):
        return data
    if response.status_code in {409, 422} and code:
        raise RuntimeError(code)
    if response.status_code == 429 or code == "identity_rate_limited":
        raise RuntimeError("identity_rate_limited")
    if response.status_code == 403:
        raise RuntimeError("identity_sync_disabled")
    if response.status_code in {400, 413}:
        raise RuntimeError("gateway_batch_invalid")
    if response.status_code == 501:
        raise RuntimeError("identity_sync_not_implemented")
    raise RuntimeError(code or f"gateway_http_{response.status_code}")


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
    # RPC repo cappata a 500: mai dichiarare/richiedere 2000 per termine.
    effective_limit = max(1, min(int(limit or 200), CENTRAL_CATALOG_RPC_LIMIT))
    if not configured():
        return {
            "enabled": False, "items": [], "total": None,
            "fetch_limit": effective_limit,
            "fetch_limit_requested": limit,
            "rpc_limit": CENTRAL_CATALOG_RPC_LIMIT,
            "fetched": 0, "fetched_raw": 0,
            "fetched_over_cap": False, "total_incoherent": False,
            "fetch_truncated": False, "truncated": False,
            "fetch_partial": False, "fetch_failed": False,
            "total_unknown": True,
            "message": "Supabase centrale non configurato",
        }
    url = settings.supabase_url.rstrip("/") + "/rest/v1/rpc/eye_central_product_page"
    payload = {"p_username": _credentials()[0], "p_pin": _credentials()[1], "p_query": query, "p_limit": effective_limit}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(url, json=payload, headers={"apikey": settings.supabase_publishable_key or "", "Content-Type": "application/json"})
            _check(response)
            data = response.json()
        data = data if isinstance(data, dict) else {}
        items = data.get("items") if isinstance(data.get("items"), list) else []
        total = data.get("total")
        total = total if type(total) is int and total >= 0 else None
        over_cap = len(items) > effective_limit
        total_incoherent = total is not None and total < len(items)
        return {
            "enabled": True,
            **data,
            "items": items[:effective_limit],
            "total": None if total_incoherent else total,
            "fetch_limit": effective_limit,
            "fetch_limit_requested": limit,
            "rpc_limit": CENTRAL_CATALOG_RPC_LIMIT,
            "fetched": min(len(items), effective_limit),
            "fetched_raw": len(items),
            "fetched_over_cap": over_cap,
            "total_incoherent": total_incoherent,
            "fetch_truncated": bool(
                over_cap or total_incoherent
                or (total is not None and total > len(items))
                or (total is None and len(items) >= effective_limit)
            ),
            "truncated": bool(
                over_cap or total_incoherent
                or (total is not None and total > len(items))
                or (total is None and len(items) >= effective_limit)
            ),
            "fetch_partial": False,
            "fetch_failed": False,
            "total_unknown": total is None or total_incoherent,
        }
    except httpx.HTTPStatusError as exc:
        # A stale/missing RPC in Supabase must not turn a local report into a
        # 500. The caller can continue with the local archive and surface the
        # remote diagnostic separately.
        return {
            "enabled": True, "items": [], "total": None,
            "fetch_limit": effective_limit,
            "fetch_limit_requested": limit,
            "rpc_limit": CENTRAL_CATALOG_RPC_LIMIT,
            "fetched": 0, "fetched_raw": 0,
            "fetched_over_cap": False, "total_incoherent": False,
            "fetch_truncated": True, "truncated": True,
            "fetch_partial": False, "fetch_failed": True,
            "total_unknown": True,
            "message": f"Catalogo centrale non disponibile ({exc.response.status_code})",
        }
    except httpx.HTTPError as exc:
        return {
            "enabled": True, "items": [], "total": None,
            "fetch_limit": effective_limit,
            "fetch_limit_requested": limit,
            "rpc_limit": CENTRAL_CATALOG_RPC_LIMIT,
            "fetched": 0, "fetched_raw": 0,
            "fetched_over_cap": False, "total_incoherent": False,
            "fetch_truncated": True, "truncated": True,
            "fetch_partial": False, "fetch_failed": True,
            "total_unknown": True,
            "message": f"Catalogo centrale non raggiungibile: {exc}",
        }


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


# ---------------------------------------------------------------------------
# C7: catalogo online v2 per UUID (RPC eye_identity_*). Letture affiancate
# alla v1 per nome: il default resta v1 finché il gate G5 non viene
# approvato (setting locale `central_catalog_uuid_mode`, default 'name').
# Validazione fail-closed delle risposte: UUID canonici, totali coerenti
# con offset/pagina, cap dichiarati; shape incoerente = catalogo v2 non
# disponibile dichiarato, mai numeri inventati.
# ---------------------------------------------------------------------------

CATALOG_UUID_MODE_KEY = "central_catalog_uuid_mode"
CATALOG_UUID_RPC_LIMIT = 500
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def get_central_catalog_uuid_mode(db) -> str:
    """'name' (default, v1) oppure 'uuid' (v2, solo dopo gate G5)."""
    from .models import AppSetting

    setting = db.get(AppSetting, CATALOG_UUID_MODE_KEY)
    mode = str(setting.value if setting else "name").strip().lower()
    return mode if mode in {"name", "uuid"} else "name"


def _catalog_v2_unavailable(message: str) -> dict:
    return {
        "enabled": True, "available": False, "items": [], "total": None,
        "limit": None, "offset": 0, "rpc_limit": CATALOG_UUID_RPC_LIMIT,
        "has_more": False, "truncated": True, "total_unknown": True,
        "catalog_version": "uuid-v2", "message": message,
    }


async def _identity_rpc(name: str, payload: dict) -> dict | None:
    if not configured():
        return None
    url = settings.supabase_url.rstrip("/") + f"/rest/v1/rpc/{name}"
    async with httpx.AsyncClient(timeout=60) as client:
        response = await client.post(url, json=payload, headers={
            "apikey": settings.supabase_publishable_key or "",
            "Content-Type": "application/json"})
        _check(response)
        data = response.json()
    return data if isinstance(data, dict) else None


async def central_identity_product_page(
        query: str = "", limit: int = 200, offset: int = 0) -> dict:
    effective_limit = max(1, min(int(limit or 200), CATALOG_UUID_RPC_LIMIT))
    effective_offset = max(0, int(offset or 0))
    if not configured():
        return {**_catalog_v2_unavailable("Supabase centrale non configurato"),
                "enabled": False, "limit": effective_limit,
                "offset": effective_offset}
    try:
        data = await _identity_rpc("eye_identity_product_page", {
            "p_username": _credentials()[0], "p_pin": _credentials()[1],
            "p_query": query, "p_limit": effective_limit,
            "p_offset": effective_offset})
    except httpx.HTTPError as exc:
        return {**_catalog_v2_unavailable(
            f"Catalogo UUID non raggiungibile: {exc}"),
            "limit": effective_limit, "offset": effective_offset}
    if data is None:
        return {**_catalog_v2_unavailable("Catalogo UUID non disponibile"),
                "limit": effective_limit, "offset": effective_offset}
    items = data.get("items")
    total = data.get("total")
    if (not isinstance(items, list) or type(total) is not int or total < 0
            or len(items) > effective_limit
            or effective_offset + len(items) > total
            or any(not isinstance(item, dict)
                   or not _UUID_RE.match(str(item.get("product_uuid") or ""))
                   for item in items)):
        return {**_catalog_v2_unavailable(
            "Risposta catalogo UUID incoerente"),
            "limit": effective_limit, "offset": effective_offset}
    has_more = effective_offset + len(items) < total
    if data.get("has_more") is not None and bool(data["has_more"]) != has_more:
        return {**_catalog_v2_unavailable(
            "Risposta catalogo UUID incoerente"),
            "limit": effective_limit, "offset": effective_offset}
    return {
        "enabled": True, "available": True, "items": items, "total": total,
        "limit": effective_limit, "offset": effective_offset,
        "rpc_limit": CATALOG_UUID_RPC_LIMIT, "has_more": has_more,
        "truncated": has_more, "total_unknown": False,
        "catalog_version": "uuid-v2",
    }


async def central_identity_product_detail(product_uuid: str) -> dict:
    candidate = str(product_uuid or "").strip().lower()
    if not _UUID_RE.match(candidate):
        return {"enabled": configured(), "available": False,
                "product": None, "catalog_version": "uuid-v2",
                "message": "UUID prodotto non valido"}
    if not configured():
        return {"enabled": False, "available": False, "product": None,
                "catalog_version": "uuid-v2",
                "message": "Supabase centrale non configurato"}
    try:
        data = await _identity_rpc("eye_identity_product_detail", {
            "p_username": _credentials()[0], "p_pin": _credentials()[1],
            "p_product_uuid": candidate})
    except httpx.HTTPError as exc:
        return {"enabled": True, "available": False, "product": None,
                "catalog_version": "uuid-v2",
                "message": f"Dettaglio UUID non raggiungibile: {exc}"}
    if data is None or data.get("catalog_version") != "uuid-v2":
        return {"enabled": True, "available": False, "product": None,
                "catalog_version": "uuid-v2",
                "message": "Dettaglio UUID non disponibile"}
    product = data.get("product")
    if product is not None and (
            not isinstance(product, dict)
            or str(product.get("product_uuid") or "").lower() != candidate):
        return {"enabled": True, "available": False, "product": None,
                "catalog_version": "uuid-v2",
                "message": "Dettaglio UUID incoerente"}
    return {"enabled": True, "available": True, **data}


async def central_identity_coverage() -> dict:
    if not configured():
        return {"enabled": False, "available": False,
                "catalog_version": "uuid-v2"}
    try:
        data = await _identity_rpc("eye_identity_coverage", {
            "p_username": _credentials()[0], "p_pin": _credentials()[1]})
    except httpx.HTTPError:
        data = None
    if data is None or data.get("catalog_version") != "uuid-v2":
        return {"enabled": True, "available": False,
                "catalog_version": "uuid-v2"}
    required = ("current_rows", "superseded_rows", "reliable_rows",
                "excluded_rows", "excluded_missing_identity",
                "excluded_identity_not_reliable",
                "excluded_product_not_active_or_confirmed")
    if any(type(data.get(key)) is not int or data[key] < 0
           for key in required):
        return {"enabled": True, "available": False,
                "catalog_version": "uuid-v2"}
    excluded_sum = sum(data[key] for key in (
        "excluded_missing_identity", "excluded_identity_not_reliable",
        "excluded_product_not_active_or_confirmed"))
    if excluded_sum != data["excluded_rows"]:
        return {"enabled": True, "available": False,
                "catalog_version": "uuid-v2"}
    return {"enabled": True, "available": True, **data}


async def central_identity_catalog_compare(query: str = "") -> dict:
    if not configured():
        return {"enabled": False, "available": False,
                "catalog_version": "uuid-v2"}
    try:
        data = await _identity_rpc("eye_identity_catalog_compare", {
            "p_username": _credentials()[0], "p_pin": _credentials()[1],
            "p_query": query})
    except httpx.HTTPError:
        data = None
    if data is None:
        return {"enabled": True, "available": False,
                "catalog_version": "uuid-v2"}
    v1, v2 = data.get("v1"), data.get("v2")
    if (not isinstance(v1, dict) or not isinstance(v2, dict)
            or type(v1.get("total")) is not int
            or type(v2.get("total")) is not int
            or not isinstance(data.get("divergences"), list)):
        return {"enabled": True, "available": False,
                "catalog_version": "uuid-v2"}
    return {"enabled": True, "available": True, **data}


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
