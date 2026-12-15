import json
import re
from datetime import UTC, date, datetime
from decimal import Decimal

from rapidfuzz import fuzz
from sqlalchemy import or_, select, func
from sqlalchemy.orm import Session

from .central_service import central_invoice_page
from .database import SessionLocal
from .models import AppSetting, CentralInvoiceCache
from .normalization import fill_normalized_price
from .product_identity import get_product_identity_mode
from .product_identity_integration import (
    central_identity_badge,
    central_search_identity_meta,
    diversify_by_supplier_normalized,
    identity_mode_semantics,
)
from .product_taxonomy import (
    QUESTION_FILLERS,
    extract_product_query,
    product_stem,
    search_terms,
)


def cache_status(db: Session) -> dict:
    count = db.scalar(select(func.count()).select_from(CentralInvoiceCache)) or 0
    state = db.get(AppSetting, "central_sync_state")
    return {"count": count, "state": state.value if state else "never", "local": True}


def cached_search(db: Session, query: str, limit: int, offset: int = 0) -> dict:
    stmt = select(CentralInvoiceCache).order_by(CentralInvoiceCache.invoice_date.desc()).offset(max(0, offset)).limit(limit)
    if query:
        needle = extract_product_query(query) or query.strip().lower()
        patterns = [f"%{normalize}%" for normalize in dict.fromkeys(
            [needle.lower()] + [t.lower() for t in search_terms(needle)]
        ) if normalize]
        if patterns:
            clause = or_(*[
                or_(
                    CentralInvoiceCache.search_text.ilike(pattern),
                    CentralInvoiceCache.invoice_number.ilike(pattern),
                    CentralInvoiceCache.supplier_name.ilike(pattern),
                )
                for pattern in patterns
            ])
            stmt = stmt.where(clause)
    items = [json.loads(x.payload_json) for x in db.scalars(stmt).all()]
    total_stmt = select(func.count()).select_from(CentralInvoiceCache)
    if query:
        needle = extract_product_query(query) or query.strip().lower()
        patterns = [f"%{normalize}%" for normalize in dict.fromkeys(
            [needle.lower()] + [t.lower() for t in search_terms(needle)]
        ) if normalize]
        if patterns:
            total_stmt = total_stmt.where(or_(*[
                or_(
                    CentralInvoiceCache.search_text.ilike(pattern),
                    CentralInvoiceCache.invoice_number.ilike(pattern),
                    CentralInvoiceCache.supplier_name.ilike(pattern),
                )
                for pattern in patterns
            ]))
    mode = get_product_identity_mode(db)
    return {
        "enabled": True, "local": True, "items": items, "count": len(items),
        "total": db.scalar(total_stmt) or 0, "offset": max(0, offset),
        "limit": limit,
        # Elenco fatture (non righe): nessun conteggio reliable di riga,
        # ma modo/ordinamento dichiarati come nella ricerca righe.
        "suppliers_reliable": [], "supplier_count_reliable": 0,
        "suppliers_would_include": [], "supplier_count_would_include": 0,
        "identity": {
            **identity_mode_semantics(mode),
            "ordering": "legacy_invoice_date_desc",
            "counts_basis": "invoice_list_no_row_identity",
        },
    }


def _query_tokens(query: str) -> list[str]:
    product = extract_product_query(query)
    variants = [normalize_text for normalize_text in (
        [product] + list(search_terms(product or query))
    ) if normalize_text]
    tokens: list[str] = []
    for variant in variants:
        for token in re.findall(r"[a-zàèéìòù0-9]+", variant.lower()):
            if len(token) >= 3 and token not in QUESTION_FILLERS and token not in tokens:
                tokens.append(token)
    if tokens:
        return tokens
    return [t for t in re.findall(r"[a-zàèéìòù0-9]+", (query or "").lower()) if len(t) >= 4 and t not in QUESTION_FILLERS]


def cached_row_search(db: Session, query: str, limit: int | None = 50, offset: int = 0) -> dict:
    """Cerca righe fattura in TUTTA la cache SQLite locale (niente tetto nascosto)."""
    unlimited = limit is None or int(limit) <= 0
    page_size = None if unlimited else max(1, int(limit))
    offset = max(0, int(offset or 0))
    tokens = _query_tokens(query)
    needle = (extract_product_query(query) or query or "").strip().lower()
    stem = product_stem(query)
    # «mini» da solo è troppo largo: tieni token prodotto ≥4 + stem famiglia.
    tokens = [t for t in tokens if len(t) >= 4 or t == needle]
    stmt = select(CentralInvoiceCache).order_by(CentralInvoiceCache.invoice_date.desc())
    if tokens or (stem and len(stem) >= 6):
        clauses = []
        for term in tokens:
            pattern = f"%{term}%"
            clauses.append(
                or_(
                    CentralInvoiceCache.search_text.ilike(pattern),
                    CentralInvoiceCache.supplier_name.ilike(pattern),
                    CentralInvoiceCache.invoice_number.ilike(pattern),
                    # Alias-only cache: canonico/candidato/codice/UUID del
                    # contratto sono nel payload, non in search_text.
                    CentralInvoiceCache.payload_json.ilike(pattern),
                )
            )
        if stem and len(stem) >= 6:
            clauses.append(CentralInvoiceCache.search_text.ilike(f"%{stem}%"))
        # OR tra varianti prodotto: tutte le fatture candidate nell'archivio.
        stmt = stmt.where(or_(*clauses))
    elif needle:
        pattern = f"%{needle}%"
        stmt = stmt.where(
            or_(
                CentralInvoiceCache.search_text.ilike(pattern),
                CentralInvoiceCache.supplier_name.ilike(pattern),
                CentralInvoiceCache.invoice_number.ilike(pattern),
                CentralInvoiceCache.payload_json.ilike(pattern),
            )
        )
    # Nessun LIMIT sulla query: scandisce tutte le fatture in cache che matchano.
    records = list(db.scalars(stmt).all())
    if not records and tokens:
        term = tokens[0]
        records = list(
            db.scalars(
                select(CentralInvoiceCache)
                .where(CentralInvoiceCache.search_text.ilike(f"%{term}%"))
                .order_by(CentralInvoiceCache.invoice_date.desc())
            ).all()
        )

    def _row_matches(hay: str, words: list[str]) -> float | None:
        """Match famiglia prodotto: substring, stem (minibomboloni), fuzzy stretto."""
        if tokens:
            if any(t in hay for t in tokens):
                return 95.0
            if stem and len(stem) >= 6 and stem in hay.replace(" ", ""):
                return 94.0
            # Token contenuto in una parola composta (minibomboloni ← bomboloni).
            for token in tokens:
                core = token[:-1] if len(token) >= 7 else token
                if len(core) >= 6 and any(core in word for word in words):
                    return 93.0
            score = max(
                (
                    fuzz.ratio(token, word)
                    for token in tokens
                    for word in words
                    if abs(len(token) - len(word)) <= 2
                ),
                default=0,
            )
            return float(score) if score >= 90 else None
        if needle:
            if needle in hay:
                return 95.0
            if stem and len(stem) >= 6 and stem in hay.replace(" ", ""):
                return 94.0
            score = max((fuzz.ratio(needle, word) for word in words), default=0)
            return float(score) if score >= 90 else None
        return 80.0

    identity_mode = get_product_identity_mode(db)
    ranked: list[tuple[tuple[int, float], dict]] = []
    preview_ranked: list[tuple[tuple[int, float], dict]] = []
    for record in records:
        try:
            payload = json.loads(record.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        rows = payload.get("rows") or []
        invoice_date = record.invoice_date.isoformat() if record.invoice_date else None
        if not rows:
            # Un'intestazione fattura senza righe non è un prodotto. Prima il
            # nome del fornitore veniva esposto come descrizione prodotto,
            # creando falsi risultati come ``CARTAA`` per "carta".
            continue
        for idx, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            desc = str(row.get("original_description") or row.get("normalized_description") or "")
            norm = str(row.get("normalized_description") or desc)
            contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else None
            supplier_code = row.get("supplier_code") or row.get("codice_articolo_fornitore")
            contract_text = " ".join(str((contract or {}).get(key) or "") for key in (
                "canonical_name", "candidate_canonical_name",
                "supplier_code", "supplier_code_normalized",
                "product_uuid", "candidate_product_uuid",
            ))
            # Legacy = descrizione fattura. Alias/canonico/candidato/codice/
            # UUID sono prova identità: in off non fanno trovare la riga,
            # in shadow vanno in preview separata fuori da risultati/totali
            # legacy, in on entrano nel match set con tier identità.
            legacy_hay = f"{desc} {norm}".lower()
            legacy_score = _row_matches(
                legacy_hay, re.findall(r"[a-zàèéìòù0-9]+", legacy_hay)
            )
            identity_hay = f"{supplier_code or ''} {contract_text}".lower()
            identity_score = _row_matches(
                identity_hay, re.findall(r"[a-zàèéìòù0-9]+", identity_hay)
            ) if identity_hay.strip() else None
            if legacy_score is not None:
                score = legacy_score
                preview_only = False
            elif identity_score is not None and identity_mode == "shadow":
                score = identity_score
                preview_only = True
            elif identity_score is not None and identity_mode == "on":
                score = identity_score
                preview_only = False
            else:
                continue
            item = {
                "id": f"{record.source_hash}:{idx}",
                "source_hash": record.source_hash,
                "source_filename": payload.get("source_filename"),
                "invoice_number": record.invoice_number,
                "invoice_date": invoice_date,
                "supplier_name": record.supplier_name,
                "original_description": desc,
                "normalized_description": norm,
                "quantity": float(row.get("quantity") or 0),
                "unit_price": float(row.get("unit_price") or 0),
                "line_total": float(row.get("line_total") or 0),
                "analysis_status": row.get("analysis_status") or "product",
                "normalized_price": row.get("normalized_price"),
                "normalized_unit": row.get("normalized_unit"),
                "original_unit": row.get("original_unit"),
                "supplier_code": supplier_code,
                "codice_articolo_fornitore": supplier_code,
                # Solo contratto da validare: nessun dict identity
                # autodichiarato viene propagato come prova. Il badge è
                # costruito dal validatore, coerente col modo consumatore:
                # shadow would-be = would_include preview senza ragione,
                # mai economico in shadow né in on da produttore shadow.
                "product_identity": contract,
                "local_cache": True,
                "preview_only": preview_only,
                "search_basis": "identity_preview" if preview_only else "legacy_description" if legacy_score is not None else "identity",
            }
            badge = central_identity_badge(
                contract, consumer_mode=identity_mode, supplier_code=supplier_code
            )
            if badge is not None:
                item["identity"] = badge
            # Tier solo in on: off/shadow mantengono l'ordine legacy
            # (score, poi diversificazione fornitori) dichiarato sotto.
            if identity_mode == "on" and badge and badge["reliable"]:
                tier = 0
            elif identity_mode == "on" and badge and badge["would_be_reliable"]:
                tier = 1
            else:
                tier = 2 if identity_mode == "on" else 0
            # Il centrale non conserva il prezzo normalizzato: si calcola qui, in lettura.
            target = preview_ranked if preview_only else ranked
            target.append(((tier, -float(score)), fill_normalized_price(item)))

    def ordered_items(source):
        source.sort(key=lambda pair: pair[0])
        ordered = []
        for tier in sorted({key[0] for key, _item in source}):
            ordered.extend(diversify_by_supplier_normalized(
                [item for key, item in source if key[0] == tier],
                supplier_key="supplier_name",
            ))
        return ordered

    # Diversifica i fornitori dentro il tier (on: affidabili prima del
    # limit) o sull'intero match set legacy (off/shadow). La preview
    # shadow è ordinata a parte e non entra in totali/conteggi legacy.
    items = ordered_items(ranked)
    preview_items_all = ordered_items(preview_ranked)
    total = len(items)
    if unlimited:
        page = items
        preview_page = preview_items_all
        page_size = total
    else:
        page = items[offset: offset + page_size]
        preview_page = preview_items_all[:page_size]
    preview_meta = central_search_identity_meta(
        preview_items_all, consumer_mode=identity_mode,
        counts_basis="full_cache_identity_preview_match_set",
    )
    return {
        "items": page,
        "count": len(page),
        "total": total,
        "offset": offset,
        "limit": page_size,
        "identity_preview_results": preview_page,
        "identity_preview_total": len(preview_items_all),
        "identity_preview_returned": len(preview_page),
        "identity_preview_truncated": len(preview_page) < len(preview_items_all),
        "identity_preview_suppliers": preview_meta["suppliers"],
        "identity_preview_supplier_count": preview_meta["supplier_count"],
        "identity_preview_suppliers_would_include": preview_meta["suppliers_would_include"],
        "identity_preview_supplier_count_would_include": preview_meta["supplier_count_would_include"],
        # Conteggi su tutto il match set legacy/on, prima di offset/limit;
        # la preview shadow ha conteggi separati qui sopra.
        **central_search_identity_meta(
            items, consumer_mode=identity_mode,
            counts_basis=(
                "full_cache_match_set" if identity_mode == "on"
                else "full_cache_legacy_match_set"
            ),
        ),
        "local": True,
        "scope": "full-cache-unlimited",
        "fetched_total": total + len(preview_items_all),
        "fetched_truncated": False,
    }


PROGRESS_KEY = "central_sync_progress"
REMOTE_TOTAL_KEY = "central_remote_total"
COMPLETE_KEY = "central_sync_complete"


def _put_setting(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key) or AppSetting(key=key, value=value)
    row.value = value
    db.add(row)


async def _remote_invoice_total() -> int | None:
    """Totale fatture sul server centrale (sonda leggera). None se non verificabile."""
    try:
        page = await central_invoice_page(0, 1, None)
    except Exception:  # noqa: BLE001
        return None
    if page.get("fallback") or page.get("enabled") is False:
        return None
    total = page.get("total")
    return int(total) if isinstance(total, (int, float)) and total >= 0 else None


async def refresh_central_cache() -> dict:
    db = SessionLocal()
    try:
        _put_setting(db, "central_sync_state", "running")
        _put_setting(db, COMPLETE_KEY, "unknown")
        db.commit()
        offset = 0; total = None; imported = 0; fallback_used = False
        checkpoint = db.get(AppSetting, "central_sync_at")
        since = checkpoint.value if checkpoint and checkpoint.value else None
        while True:
            page = await central_invoice_page(offset, 500, since)
            items = page.get("items", [])
            total = page.get("total", total)
            if page.get("fallback"):
                fallback_used = True
            if not items: break
            for item in items:
                source_hash = str(item.get("source_hash") or item.get("id"))
                text = " ".join(str(item.get(k, "")) for k in ("invoice_number", "supplier_name", "source_filename"))
                for row in item.get("rows", []): text += " " + str(row.get("normalized_description") or row.get("original_description") or "")
                existing = db.get(CentralInvoiceCache, source_hash)
                values = dict(source_hash=source_hash, invoice_number=str(item.get("invoice_number") or ""), invoice_date=date.fromisoformat(str(item.get("invoice_date"))[:10]), supplier_name=str(item.get("supplier_name") or ""), total=Decimal(str(item.get("total") or 0)), search_text=text, payload_json=json.dumps(item, default=str), synced_at=datetime.now())
                if existing:
                    for key, value in values.items(): setattr(existing, key, value)
                else: db.add(CentralInvoiceCache(**values))
                imported += 1
            offset += len(items)
            _put_setting(db, PROGRESS_KEY, json.dumps({"downloaded": offset, "total": total, "at": datetime.now(UTC).isoformat()}))
            db.commit()
            # Il percorso alternativo restituisce al massimo 500 righe: non e' un download completo.
            if fallback_used or len(items) < 500 or (total is not None and offset >= total): break

        local_count = db.scalar(select(func.count()).select_from(CentralInvoiceCache)) or 0
        remote_total = None
        if not fallback_used:
            remote_total = int(total) if (since is None and total is not None) else await _remote_invoice_total()
        if remote_total is not None:
            _put_setting(db, REMOTE_TOTAL_KEY, str(remote_total))
        if fallback_used:
            complete: bool | None = False
        elif remote_total is not None:
            complete = local_count >= remote_total
        else:
            complete = None
        _put_setting(db, COMPLETE_KEY, "unknown" if complete is None else ("yes" if complete else "no"))
        _put_setting(db, "central_sync_state", f"ok:{imported}" if complete is not False else f"partial:{local_count}")
        # Il checkpoint incrementale si salva solo se la cache e' completa: altrimenti il prossimo giro riscarica tutto.
        if complete is not False:
            _put_setting(db, "central_sync_at", datetime.now(UTC).isoformat())
        db.commit()
        message = None
        if fallback_used:
            message = f"Percorso alternativo: scaricate solo {local_count} fatture (limite 500 righe). Controlla i permessi Supabase."
        elif complete is False:
            message = f"Cache incompleta: {local_count} di {remote_total} fatture"
        return {"ok": True, "imported": imported, "total": total, "complete": complete, "fallback": fallback_used, "local_count": local_count, "remote_total": remote_total, **({"message": message} if message else {})}
    except Exception as exc:
        db.rollback()
        _put_setting(db, "central_sync_state", f"error:{exc}")
        _put_setting(db, COMPLETE_KEY, "no")
        db.commit()
        return {"ok": False, "message": str(exc)}
    finally: db.close()
