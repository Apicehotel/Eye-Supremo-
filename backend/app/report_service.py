from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from types import SimpleNamespace
from decimal import Decimal
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from .models import AppSetting, Invoice, InvoiceRow, InvoiceRowMatch, InvoiceRowPolicy, Product, Supplier
from .db_migrations import normalize_supplier_code
from .normalization import like_contains_pattern, normalize_row_price, normalize_text
from .product_identity import get_product_identity_mode, resolve_active_product
from .product_identity_integration import (
    EXCLUDED_POINTS_LIMIT,
    cap_excluded_points,
    canonical_uuid,
    config_for_product_or_row,
    finite_float,
    identity_mode_semantics,
    identity_product_usable,
    is_reliable_match,
    load_row_identities,
    occurrence_key,
    product_identity_payloads,
    reliability_summary,
    resolve_identity_products_for_query,
    resolve_product_reference,
    row_identity_payload,
    selector_totals,
    supplier_occurrence_key,
    stable_product_configs,
    validate_central_identity_contract,
)
from .product_variants import variant_info
from .product_taxonomy import extract_product_query, is_product_search_match, product_stem, row_matches_product_query, search_terms


log = logging.getLogger(__name__)

REPORT_RECORD_LIMIT = 25000
REPORT_CACHE_LIMIT = 5000


def _money(value) -> float:
    number = finite_float(value)
    return round(number, 4) if number is not None else 0.0


def _dominant_unit(unit_counts: dict) -> str | None:
    """Unità dominante deterministica: max osservazioni, tie unità asc.

    Dichiarato nei payload come ``unit_tie_break``; mai dipendente
    dall'ordine di arrivo delle righe/blocchi.
    """
    if not unit_counts:
        return None
    return max(sorted(unit_counts), key=lambda unit: unit_counts[unit])


UNIT_TIE_BREAK = "max_observations_then_unit_asc"


def _comparable_quantity(row: InvoiceRow, unit: str) -> float:
    """Show the quantity behind the normalized price, not the package label."""
    quantity = _money(row.quantita)
    result = normalize_row_price(
        Decimal(str(row.prezzo_unitario or 0)), Decimal(str(row.quantita or 0)), row.unita_originale, row.descrizione_originale
    )
    if result.basis in {"content", "count"} and result.unit == unit:
        return _money(Decimal(str(quantity)) * result.base_per_unit)
    return quantity


def _point_order(point: dict) -> tuple:
    row_id = point.get("row_id")
    return (point["date"], isinstance(row_id, str), row_id if isinstance(row_id, int) else 0, str(row_id))


def _config_for_row(configs: dict, row: InvoiceRow, product: Product | None, db: Session | None = None, *, allow_stable: bool = True) -> dict | None:
    return config_for_product_or_row(
        db, configs, product=product, description=row.descrizione_originale,
        allow_stable=allow_stable,
    )

def _row_matches_search(row: InvoiceRow, product: Product | None, product_query: str) -> bool:
    """La riga è il prodotto cercato se lo dice la descrizione in fattura oppure il prodotto collegato.

    La query SQL cerca anche in nome canonico e marca: le descrizioni dei fornitori sono
    spesso abbreviate o senza marca («SUCCO ACE 200ML» per Pago), quindi il controllo
    anti-collisione non può guardare solo la descrizione originale.
    """
    description = row.descrizione_originale or row.descrizione_normalizzata or ""
    if is_product_search_match(description, product_query):
        return True
    if row.descrizione_normalizzata and is_product_search_match(row.descrizione_normalizzata, product_query):
        return True
    if product is None:
        return False
    linked = " ".join(part for part in (product.nome_canonico, product.marca) if part)
    return bool(linked) and is_product_search_match(linked, product_query)


def _cache_complete(db: Session) -> bool | None:
    """True/False se la cache fatture è stata verificata completa/incompleta, None se non verificata."""
    row = db.get(AppSetting, "central_sync_complete")
    value = row.value if row else None
    return True if value == "yes" else False if value == "no" else None


def _cache_observations(db: Session, product_query: str) -> tuple[list[dict], str | None, dict]:
    """Righe prodotto della cache PC per lo storico, con tetto dichiarato.

    Restituisce anche errore e metadati di troncamento: la cache non deve
    rompere il report, ma un cap non deve sembrare completezza.
    """
    meta = {
        "cache_limit": REPORT_CACHE_LIMIT, "cache_total": None,
        "cache_returned": 0, "cache_offset": 0, "cache_next_offset": None,
        "cache_has_more": False, "cache_has_more_unknown": False,
        "cache_truncated": False, "cache_preview_total": None,
        "cache_preview_returned": 0, "cache_preview_offset": 0,
        "cache_preview_next_offset": None, "cache_preview_has_more": False,
        "cache_preview_truncated": False,
    }
    try:
        from .central_cache import cached_row_search

        page = cached_row_search(db, product_query, limit=REPORT_CACHE_LIMIT)
        items = page.get("items", [])
        # Shadow: alias/codice-only cache sono preview separata fuori dai
        # totali legacy; il report li consuma solo come preview.
        preview_items = page.get("identity_preview_results") or []
        meta["cache_preview_total"] = page.get("identity_preview_total")
        meta["cache_preview_returned"] = len(preview_items)
        meta["cache_preview_offset"] = page.get("identity_preview_offset", 0)
        preview_total = page.get("identity_preview_total")
        preview_has_more = bool(page.get("identity_preview_has_more")) or bool(
            type(preview_total) is int
            and meta["cache_preview_offset"] + len(preview_items) < preview_total
        )
        meta["cache_preview_has_more"] = preview_has_more
        meta["cache_preview_next_offset"] = page.get("identity_preview_next_offset") or (
            meta["cache_preview_offset"] + len(preview_items)
            if preview_has_more and preview_items else None
        )
        meta["cache_preview_truncated"] = bool(page.get("identity_preview_truncated"))
        items = [*items, *preview_items]
        meta["cache_total"] = page.get("total")
        meta["cache_returned"] = len(page.get("items", []))
        meta["cache_offset"] = page.get("offset", 0)
        cache_has_more = bool(page.get("has_more")) or bool(
            type(page.get("total")) is int
            and meta["cache_offset"] + meta["cache_returned"] < page["total"]
        )
        meta["cache_has_more"] = cache_has_more
        meta["cache_next_offset"] = page.get("next_offset") or (
            meta["cache_offset"] + meta["cache_returned"]
            if cache_has_more and meta["cache_returned"] else None
        )
        meta["cache_has_more_unknown"] = bool(
            page.get("has_more_unknown")
            or (cache_has_more and not meta["cache_returned"])
        )
        meta["cache_truncated"] = bool(
            isinstance(page.get("total"), int) and page["total"] > len(page.get("items", []))
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Cache fatture non leggibile per «%s»: il report usa solo le righe locali", product_query, exc_info=True)
        return [], f"{type(exc).__name__}: {exc}", meta
    out: list[dict] = []
    for item in items:
        if item.get("analysis_status") not in (None, "product"):
            continue
        description = str(item.get("original_description") or item.get("normalized_description") or "")
        description_matches = bool(
            row_matches_product_query(description, product_query)
            and is_product_search_match(description, product_query)
        )
        contract = item.get("product_identity") if isinstance(item.get("product_identity"), dict) else {}
        code = item.get("supplier_code") or item.get("codice_articolo_fornitore") or contract.get("supplier_code")
        code_matches = bool(
            code and normalize_supplier_code(code)
            and normalize_supplier_code(code) == normalize_supplier_code(product_query)
        )
        # Solo nomi qualificati dal validatore: un candidato rejected/
        # conflict autodichiarato non rende rilevante la riga cache.
        validated_contract = validate_central_identity_contract(contract) if contract else {}
        contract_names = {
            normalize_text(str(validated_contract.get(key) or ""))
            for key in ("canonical_name", "candidate_canonical_name")
        }
        contract_name_matches = normalize_text(product_query) in contract_names - {""}
        if not description_matches and not contract and not code_matches:
            continue
        raw = finite_float(item.get("normalized_price"))
        price = _money(raw if raw is not None and raw > 0 else item.get("unit_price"))
        if not item.get("invoice_date"):
            continue
        out.append({
            "description_matches": description_matches,
            "code_matches": code_matches,
            "contract_name_matches": contract_name_matches,
            "price_valid": price > 0,
            "row_id": item.get("id"),
            "hash": str(item.get("source_hash") or item.get("id")),
            "supplier": str(item.get("supplier_name") or "Fornitore"),
            "invoice": str(item.get("invoice_number") or ""),
            "date": str(item.get("invoice_date"))[:10],
            "price": price,
            "quantity": _money(item.get("quantity")),
            "original_quantity": finite_float(item.get("quantity")),
            "unit_price": finite_float(item.get("unit_price")),
            "unit": str(item.get("normalized_unit") or item.get("original_unit") or "pz").lower(),
            "description": description,
            "spend_eur": (
                finite_float(item.get("line_total"))
                if finite_float(item.get("line_total")) is not None
                else finite_float(item.get("totale_riga"))
                if finite_float(item.get("totale_riga")) is not None
                else (finite_float(item.get("quantity")) or 0) * (finite_float(item.get("unit_price")) or 0)
            ),
            "supplier_code": item.get("supplier_code") or item.get("codice_articolo_fornitore"),
            "central_identity": item.get("product_identity") if isinstance(item.get("product_identity"), dict) else None,
        })
    return out, None, meta


def _entry_occurrence(entry: dict) -> dict:
    candidate = entry.get("candidate") or {}
    point = {
        "supplier": candidate.get("supplier") or entry.get("supplier"),
        "invoice": candidate.get("invoice") or entry.get("invoice"),
        "date": candidate.get("date") or entry.get("date"),
        "description": candidate.get("description") or entry.get("description"),
        "spend_eur": entry.get("spend_eur"),
        "original_quantity": candidate.get("original_quantity", candidate.get("quantity")),
        "unit_price": candidate.get("unit_price"),
        "price": entry.get("_price"),
    }
    return {
        "key": list(occurrence_key(point)),
        "price": entry.get("_price"),
        "spend_eur": finite_float(entry.get("spend_eur")) or 0,
    }


def _selector_matches_from_entries(
    entries: list[dict], *, label: str = "identity_multiple_candidates"
) -> list[dict]:
    """Selettore UUID+unità dalle entry preview/incluse originali.

    Mai match vuoti: solo UUID canonici con prezzo valido nel perimetro.
    Le occorrenze semantiche permettono ai merge Ask di deduplicare la
    stessa riga locale/cache/centrale senza sommare purchases/spesa.
    """
    pool = []
    for entry in entries:
        identity = entry.get("identity") or {}
        uuid_value = canonical_uuid(
            identity.get("product_uuid") or identity.get("candidate_product_uuid")
        )
        if not entry.get("_would_original") or not uuid_value:
            continue
        if entry.get("_price") is None or entry.get("_price", 0) <= 0:
            continue
        # Gate stretto selettore: solo confirmed/auto_high verso
        # prodotto attivo con identity_state confirmed. Mixed, senza
        # identity, suggested/provisional/legacy/archived mai forzati.
        if identity.get("state") not in {"confirmed", "auto_high"}:
            continue
        if identity.get("identity_state") != "confirmed":
            continue
        if identity.get("product_status") != "active":
            continue
        if not (identity.get("reliable") or identity.get("would_include_in_on")
                or identity.get("would_be_reliable")):
            continue
        pool.append((uuid_value, entry))
    uuids = {uuid_value for uuid_value, _entry in pool}
    if len(uuids) == 1:
        unit_counts = Counter(str(entry.get("_unit") or "pz").lower() for _u, entry in pool)
        dominant = _dominant_unit(unit_counts)
        pool = [(u, e) for u, e in pool if str(e.get("_unit") or "pz").lower() == dominant]
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for uuid_value, entry in pool:
        grouped[(uuid_value, str(entry.get("_unit") or "pz").lower())].append(entry)
    matches = []
    for (uuid_value, unit), rows in sorted(grouped.items()):
        identity = dict(rows[0].get("identity") or {})
        identity["exclusion_reason"] = label if label == "identity_multiple_candidates" else None
        identity["label"] = label
        name = (
            identity.get("canonical_name")
            or identity.get("candidate_canonical_name")
        )
        if not name:
            continue
        totals = selector_totals([
            {"price": entry.get("_price"), "spend_eur": entry.get("spend_eur")}
            for entry in rows
        ])
        if not totals["purchases"] or totals["avg_price"] is None:
            continue
        matches.append({
            "canonical_name": name,
            "canonical_names": [name],
            "brand": identity.get("brand"),
            "flavor": identity.get("flavor"),
            "content_label": None,
            "content_value": identity.get("content_quantity"),
            **totals,
            "unit": unit,
            "price_unit": unit,
            "units": [unit],
            "unit_label": unit,
            "product_id": identity.get("product_id"),
            "product_uuid": uuid_value,
            "identity": identity,
            "exclusion_reason": label if label == "identity_multiple_candidates" else None,
            "label": label,
            "occurrences": [_entry_occurrence(entry) for entry in rows],
            "recognition": None,
        })
    return matches


def _identity_candidate_matches(db: Session, candidates: list[dict], mode: str, entries: list[dict] | None = None) -> list[dict]:
    """Selettore per UUID+unità sul perimetro query e prezzo valido.

    Mai media kg/pz né affidabilità dell'intero prodotto fuori query e mai
    match vuoti (purchases/spesa/media assenti): purchases/avg/spend
    derivano solo dalle entry incluse (on) o preview incluse (shadow) di
    questa ricerca. In shadow multi-UUID la preview è il selettore che
    ``on`` mostrerebbe, con numeri legacy invariati a parte.
    """
    if entries is not None:
        label = (
            "identity_multiple_candidates"
            if len({
                canonical_uuid((e.get("identity") or {}).get("product_uuid") or (e.get("identity") or {}).get("candidate_product_uuid"))
                for e in entries if e.get("_would_original")
            } - {None}) > 1
            else "identity_preview" if mode == "shadow" else "identity_selected"
        )
        matches = _selector_matches_from_entries(entries, label=label)
        # Arricchisci con payload prodotto locale quando il candidato è noto,
        # senza perdere totali/occorrenze del perimetro.
        payloads = product_identity_payloads(
            db, [c["product_id"] for c in candidates], mode=mode, include_aliases=True
        ) if candidates else {}
        by_uuid = {
            canonical_uuid(c["product"].uuid): c["product"]
            for c in candidates if canonical_uuid(c["product"].uuid)
        }
        for match in matches:
            product = by_uuid.get(match["product_uuid"])
            if product is not None:
                match["product_id"] = product.id
                match["canonical_name"] = product.nome_canonico
                match["canonical_names"] = [product.nome_canonico]
                match["brand"] = product.marca
                match["flavor"] = product.gusto
                match["content_label"] = (
                    f"{product.contenuto_quantita} {product.contenuto_unita}"
                    if product.contenuto_quantita is not None and product.contenuto_unita else None
                )
                match["content_value"] = (
                    float(product.contenuto_quantita)
                    if product.contenuto_quantita is not None else None
                )
                payload = payloads.get(product.id)
                if payload:
                    match["identity"] = {
                        **payload,
                        **{k: match["identity"].get(k) for k in (
                            "state", "band", "match_status", "reliable",
                            "would_be_reliable", "would_include_in_on",
                            "exclusion_reason", "label",
                        ) if match["identity"].get(k) is not None},
                    }
        return matches
    payloads = product_identity_payloads(db, [c["product_id"] for c in candidates], mode=mode, include_aliases=True)
    matches = []
    for candidate in candidates:
        product = candidate["product"]
        if not identity_product_usable(product):
            continue
        identity = payloads.get(product.id) or {}
        reliability = identity.get("reliability") or {}
        purchases = reliability.get("included_rows", 0)
        if not purchases:
            continue
        matches.append({
            "canonical_name": product.nome_canonico,
            "canonical_names": [product.nome_canonico],
            "brand": product.marca,
            "flavor": product.gusto,
            "content_label": f"{product.contenuto_quantita} {product.contenuto_unita}" if product.contenuto_quantita is not None and product.contenuto_unita else None,
            "content_value": float(product.contenuto_quantita) if product.contenuto_quantita is not None else None,
            "purchases": purchases,
            "observations": purchases,
            "avg_price": None,
            "total_spend_eur": reliability.get("included_absolute_spend_eur", 0.0),
            "absolute_spend_eur": reliability.get("included_absolute_spend_eur", 0.0),
            "unit": None,
            "price_unit": None,
            "units": [],
            "unit_label": None,
            "product_id": product.id,
            "product_uuid": canonical_uuid(product.uuid),
            "identity": identity,
            "recognition": None,
        })
    return matches

def historical_product_report(
    db: Session,
    query: str,
    limit: int | None = None,
    *,
    product_uuid: str | None = None,
    product_id: int | None = None,
    offset: int = 0,
) -> dict:
    # Estrae il prodotto dalla domanda («chi mi vende meglio i bomboloni» → bomboloni).
    product_query = extract_product_query(query) or normalize_text(query)
    q = normalize_text(product_query)
    if not q:
        return {"query": query, "summary": None, "suppliers": [], "dates": [], "units": []}

    semantic_terms = tuple(dict.fromkeys(search_terms(q) + (q,)))
    text_fields = (InvoiceRow.descrizione_normalizzata, InvoiceRow.descrizione_originale, Product.nome_canonico, Product.marca)
    semantic_clauses = []
    for term in semantic_terms:
        tokens = normalize_text(term).split()
        if not tokens:
            continue
        # Match every meaningful word independently. This handles supplier
        # abbreviations such as "c igienica" and descriptions with extra
        # package/brand text between the words.
        semantic_clauses.append(and_(*[or_(*[field.ilike(like_contains_pattern(token), escape="\\") for field in text_fields]) for token in tokens]))
    stem = product_stem(q)
    if stem and len(stem) >= 6:
        # Cattura «MINIBOMBOLONI» come unica parola, senza aprire a bombola.
        semantic_clauses.append(or_(*[field.ilike(like_contains_pattern(stem), escape="\\") for field in text_fields]))
    if not semantic_clauses:
        return {"query": query, "summary": None, "suppliers": [], "dates": [], "units": []}
    mode = get_product_identity_mode(db)
    identity_candidates = []
    if mode != "off":
        seen_candidate_products = set()
        for candidate_query in dict.fromkeys((query, product_query)):
            for candidate in resolve_identity_products_for_query(db, candidate_query):
                if candidate["product_id"] not in seen_candidate_products:
                    identity_candidates.append(candidate)
                    seen_candidate_products.add(candidate["product_id"])
    explicit_product = None
    if mode == "on" and (product_uuid or product_id):
        explicit_product = resolve_product_reference(db, product_id=product_id, product_uuid=product_uuid)
        if explicit_product is not None and explicit_product.status == "active":
            identity_candidates = [{
                "product": explicit_product,
                "product_id": explicit_product.id,
                "product_uuid": explicit_product.uuid,
                "alias": None,
                "reason": "explicit_product_uuid",
            }]
        else:
            return {
                "query": query,
                "summary": None,
                "suppliers": [],
                "dates": [],
                "units": [],
                "identity": {**identity_mode_semantics(mode), "source": "explicit_product_not_found"},
                "identity_matches": [],
                "excluded_identity_points": [],
                **cap_excluded_points([])[1],
            }
    candidate_product_ids = {candidate["product_id"] for candidate in identity_candidates}
    selected_product = identity_candidates[0]["product"] if mode == "on" and len(identity_candidates) == 1 else None
    preview_product = identity_candidates[0]["product"] if mode == "shadow" and len(identity_candidates) == 1 else None
    identity_clauses = []
    if mode != "off" and candidate_product_ids:
        identity_clauses.extend([
            InvoiceRow.product_id.in_(candidate_product_ids),
            InvoiceRowMatch.product_id.in_(candidate_product_ids),
        ])
        for candidate in identity_candidates:
            alias = candidate.get("alias")
            if alias is not None and alias.supplier_code_normalized and alias.supplier_id:
                identity_clauses.append(and_(
                    Invoice.supplier_id == alias.supplier_id,
                    InvoiceRow.codice_articolo_normalizzato == alias.supplier_code_normalized,
                ))
            if alias is not None and alias.normalized:
                if alias.scope == "supplier" and alias.supplier_id:
                    identity_clauses.append(and_(
                        Invoice.supplier_id == alias.supplier_id,
                        InvoiceRow.descrizione_normalizzata == alias.normalized,
                    ))
                elif alias.scope == "global":
                    identity_clauses.append(InvoiceRow.descrizione_normalizzata == alias.normalized)
    # Colonne leggere: su token comuni (20k righe) niente ORM completi.
    stmt = (
        select(
            InvoiceRow.id, InvoiceRow.invoice_id, InvoiceRow.product_id,
            InvoiceRow.descrizione_originale, InvoiceRow.descrizione_normalizzata,
            InvoiceRow.codice_articolo_fornitore, InvoiceRow.codice_articolo_normalizzato,
            InvoiceRow.quantita, InvoiceRow.unita_originale, InvoiceRow.unita_normalizzata,
            InvoiceRow.prezzo_unitario, InvoiceRow.prezzo_normalizzato, InvoiceRow.totale_riga,
            Invoice.id, Invoice.supplier_id, Invoice.numero, Invoice.data, Invoice.hash_file,
            Supplier.id, Supplier.ragione_sociale,
            Product.id, Product.uuid, Product.nome_canonico, Product.nome_normalizzato,
            Product.marca, Product.gusto, Product.contenuto_quantita, Product.contenuto_unita,
            Product.pezzi_confezione, Product.unita_vendita, Product.unita_base,
            Product.status, Product.identity_state, Product.source, Product.merged_into_id,
            InvoiceRowPolicy.analysis_status,
            InvoiceRowMatch.invoice_row_id, InvoiceRowMatch.product_id,
            InvoiceRowMatch.status, InvoiceRowMatch.method, InvoiceRowMatch.score,
            InvoiceRowMatch.evidence_json,
        )
        .select_from(InvoiceRow)
        .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .outerjoin(Product, Product.id == InvoiceRow.product_id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .where(or_(*semantic_clauses, *identity_clauses))
        .where(or_(InvoiceRowPolicy.analysis_status.is_(None), InvoiceRowPolicy.analysis_status == "product"))
    )
    # Totale locale esatto prima del cap/pagina: il cap non perde il
    # totale, lo dichiara in sources insieme a offset/next/beyond.
    local_offset = max(0, int(offset or 0))
    count_stmt = (
        select(func.count(func.distinct(InvoiceRow.id)))
        .select_from(InvoiceRow)
        .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .outerjoin(Product, Product.id == InvoiceRow.product_id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .where(or_(*semantic_clauses, *identity_clauses))
        .where(or_(InvoiceRowPolicy.analysis_status.is_(None), InvoiceRowPolicy.analysis_status == "product"))
    )
    local_total = int(db.scalar(count_stmt) or 0)
    # Tetto di materializzazione dichiarato: senza limit esplicito oltre
    # il cap si tengono le osservazioni più recenti; con limit esplicito
    # la pagina è cronologica ascendente (semantica storica).
    if limit is not None and limit > 0:
        local_limit = min(int(limit), REPORT_RECORD_LIMIT)
        stmt = (
            stmt.order_by(Invoice.data.asc(), InvoiceRow.id.asc())
            .offset(local_offset).limit(local_limit)
        )
        records = db.execute(stmt).all()
        local_ordering = "invoice_date_asc"
    else:
        local_limit = REPORT_RECORD_LIMIT
        stmt = (
            stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())
            .offset(local_offset).limit(local_limit)
        )
        records = list(reversed(db.execute(stmt).all()))
        local_ordering = "invoice_date_desc_page_then_asc"
    local_returned = len(records)
    local_has_more = local_offset + local_returned < local_total
    local_meta = {
        "local_total": local_total,
        "local_returned": local_returned,
        "local_offset": local_offset,
        "local_limit": local_limit,
        "local_requested_limit": limit,
        "local_cap": REPORT_RECORD_LIMIT,
        "local_truncated": local_returned < local_total,
        "local_has_more": local_has_more,
        "local_has_more_known": local_has_more,
        "local_has_more_unknown": False,
        "local_next_offset": local_offset + local_returned if local_has_more else None,
        "local_offset_beyond_total": bool(
            local_offset >= local_total and (local_total or local_offset)
        ),
        "local_ordering": local_ordering,
        "local_total_basis": "matching_local_rows_before_cap_page",
    }

    def _record_tuple(values):
        (
            row_id, invoice_id, row_product_id, description, normalized_description,
            supplier_code, supplier_code_normalized, quantity, original_unit,
            normalized_unit, unit_price, normalized_price, row_total,
            inv_id, inv_supplier_id, invoice_number, invoice_date, hash_file,
            supplier_id, supplier_name,
            product_id, product_uuid, canonical_name, product_normalized,
            brand, flavor, content_quantity, content_unit, pack_count,
            sale_unit, base_unit, product_status, identity_state, product_source,
            merged_into_id, analysis_status,
            match_row_id, match_product_id, match_status, match_method,
            match_score, evidence_json,
        ) = values
        row = SimpleNamespace(
            id=row_id, invoice_id=invoice_id, product_id=row_product_id,
            descrizione_originale=description, descrizione_normalizzata=normalized_description,
            codice_articolo_fornitore=supplier_code,
            codice_articolo_normalizzato=supplier_code_normalized,
            quantita=quantity, unita_originale=original_unit,
            unita_normalizzata=normalized_unit, prezzo_unitario=unit_price,
            prezzo_normalizzato=normalized_price, totale_riga=row_total,
        )
        invoice = SimpleNamespace(
            id=inv_id, supplier_id=inv_supplier_id, numero=invoice_number,
            data=invoice_date, hash_file=hash_file,
        )
        supplier = SimpleNamespace(id=supplier_id, ragione_sociale=supplier_name)
        product = SimpleNamespace(
            id=product_id, uuid=product_uuid, nome_canonico=canonical_name,
            nome_normalizzato=product_normalized, marca=brand, gusto=flavor,
            contenuto_quantita=content_quantity, contenuto_unita=content_unit,
            pezzi_confezione=pack_count, unita_vendita=sale_unit,
            unita_base=base_unit, status=product_status,
            identity_state=identity_state, source=product_source,
            merged_into_id=merged_into_id,
        ) if product_id is not None else None
        policy = SimpleNamespace(analysis_status=analysis_status) if analysis_status is not None else None
        match = SimpleNamespace(
            invoice_row_id=match_row_id, product_id=match_product_id,
            status=match_status, method=match_method, score=match_score,
            evidence_json=evidence_json,
        ) if match_row_id is not None else None
        return row, invoice, supplier, product, policy, match

    records = [_record_tuple(values) for values in records]

    product_configs = stable_product_configs(db, include_stable=(mode == "on"))
    # Preview shadow prevede on: config stabile per prezzo/unità preview,
    # senza toccare config/numeri legacy shadow.
    preview_configs = stable_product_configs(db, include_stable=True) if mode == "shadow" else product_configs

    row_identities = load_row_identities(db, [row.id for row, *_rest in records]) if mode != "off" else {}
    identity_entries: list[dict] = []
    excluded_identity_points: list[dict] = []
    excluded_point_objects: set[int] = set()
    # Conteggio per chiave -> sorgente: il confronto con le altre
    # sorgenti è O(sorgenti), mai una scansione di tutte le chiavi
    # per ogni escluso (niente dedupe quadratico su 20k righe).
    excluded_occurrence_counts: dict[tuple, Counter] = {}
    excluded_points_total = 0

    def add_excluded_point(point: dict) -> None:
        """Escluso idempotente e deduplicato a occorrenze tra sorgenti.

        La stessa entry può essere segnalata da più gate (shadow, preview,
        selettore, unità): conta una volta. La copia cache/centrale della
        stessa riga locale viene assorbita fino al numero di occorrenze
        locali; linee identiche distinte restano distinte.
        """
        nonlocal excluded_points_total
        if id(point) in excluded_point_objects:
            return
        excluded_point_objects.add(id(point))
        source = str(point.get("source") or "local")
        if point.get("invoice") and point.get("description"):
            key = occurrence_key(point)
            counts = excluded_occurrence_counts.setdefault(key, Counter())
            same_source = counts[source]
            other_sources = max(
                (count for src, count in counts.items() if src != source),
                default=0,
            )
            counts[source] += 1
            if same_source < other_sources:
                return  # copia di un'occorrenza già contata da altra sorgente
        excluded_points_total += 1
        if len(excluded_identity_points) < EXCLUDED_POINTS_LIMIT:
            excluded_identity_points.append(point)

    def excluded_meta() -> dict:
        return {
            "excluded_points_total": excluded_points_total,
            "excluded_points_returned": len(excluded_identity_points),
            "excluded_points_truncated": excluded_points_total > len(excluded_identity_points),
            "excluded_points_limit": EXCLUDED_POINTS_LIMIT,
            # total_rows/bucket identity contano entry pre-dedupe;
            # excluded points deduplicano copie stessa occorrenza tra
            # sorgenti. Basis dichiarata, numeri non mescolati.
            "excluded_points_basis": "occurrence_deduped_across_sources",
            "identity_total_rows_basis": "identity_entries_before_occurrence_dedupe",
        }

    def reconcile_excluded_points() -> None:
        """Esclusi finali = entry con would_include falso, una volta.

        I gate intermedi (multi-candidato shadow, unità, selettore)
        possono ribaltare would_include/ragione: senza riconciliazione
        un punto incluso in preview restava anche tra gli esclusi, e un
        terzo UUID escluso restava would_include senza ragione.
        """
        nonlocal excluded_points_total
        excluded_identity_points.clear()
        excluded_point_objects.clear()
        excluded_occurrence_counts.clear()
        excluded_points_total = 0
        if mode == "off":
            return
        for entry in identity_entries:
            identity = entry.get("identity") or {}
            candidate = entry.get("candidate")
            if candidate is not None and not identity.get("would_include_in_on"):
                add_excluded_point(candidate)
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    supplier_names: dict[str, str] = {}
    supplier_ids: dict[str, object] = {}
    manufacturers: set[str] = set()
    product_names: list[str] = []
    local_hashes: set[str] = set()
    local_invoice_keys: set[tuple[str, str, str]] = set()
    local_points = 0
    reliable_products: dict[str, Product] = {}
    search_match_cache: dict[tuple, bool] = {}
    identity_cache: dict[tuple, dict] = {}
    config_cache: dict[tuple, dict | None] = {}
    quantity_cache: dict[tuple, float] = {}
    supplier_key_cache: dict[int, str] = {}
    product_names_seen: set[str] = set()
    for row, invoice, supplier, product, _policy, match in records:
        legacy_product = product
        matched_product = row_identities.get(row.id, (match, None))[1] if mode != "off" else None
        # In off/shadow il prodotto legacy decide match/config/numeri; il
        # prodotto identità è solo annotazione. In on decide l'identità.
        effective_product = matched_product if mode == "on" else legacy_product
        identity_product = matched_product
        identity = None
        if mode != "off":
            identity_key = (
                match.status if match else None, match.method if match else None,
                str(match.score) if match else None, match.evidence_json if match else None,
                match.product_id if match else None,
                identity_product.id if identity_product else None,
                supplier.id, row.codice_articolo_fornitore,
                row.codice_articolo_normalizzato, row.product_id,
            )
            template = identity_cache.get(identity_key)
            if template is None:
                template = row_identity_payload(
                    mode=mode, row=row, match=match, product=identity_product, supplier=supplier
                )
                identity_cache[identity_key] = template
            identity = dict(template)
        target_product = selected_product or preview_product
        identity_relevant = bool(
            target_product is not None
            and (
                (identity_product is not None and identity_product.id == target_product.id)
                or (match is not None and match.product_id == target_product.id)
            )
        )
        search_product = effective_product if mode == "on" else legacy_product
        search_key = (
            row.descrizione_originale, row.descrizione_normalizzata,
            search_product.id if search_product else None,
            search_product.nome_canonico if search_product else None,
            search_product.marca if search_product else None,
        )
        matches_search = search_match_cache.get(search_key)
        if matches_search is None:
            matches_search = _row_matches_search(row, search_product, product_query)
            search_match_cache[search_key] = matches_search
        # Rilevanza da clausola identità (codice/alias/match candidato):
        # anche se la descrizione non matcha la query, la riga va dichiarata
        # (altro prodotto/ignota/rifiutata/conflitto), mai omessa né esatta.
        clause_kind = None
        clause_alias_status = None
        for cand in identity_candidates:
            alias = cand.get("alias")
            if alias is not None and alias.supplier_code_normalized and alias.supplier_id:
                if supplier.id == alias.supplier_id and row.codice_articolo_normalizzato == alias.supplier_code_normalized:
                    clause_kind = "supplier_code"
                    clause_alias_status = alias.status
                    break
            if alias is not None and alias.normalized and row.descrizione_normalizzata == alias.normalized:
                if alias.scope != "supplier" or not alias.supplier_id or supplier.id == alias.supplier_id:
                    if clause_kind is None:
                        clause_kind = "alias"
                        clause_alias_status = alias.status
            if (match is not None and match.product_id == cand["product_id"]) or row.product_id == cand["product_id"]:
                clause_kind = clause_kind or "canonical_name"
        clause_relevant = clause_kind is not None
        if not matches_search and not (mode != "off" and (identity_relevant or clause_relevant)):
            continue
        preview_only = bool(mode == "shadow" and not matches_search)
        if mode != "off":
            entry_identity = dict(identity or {})
            would_original = bool(
                entry_identity.get("would_include_in_on")
                and not (
                    identity_product is not None
                    and candidate_product_ids
                    and identity_product.id not in candidate_product_ids
                )
            )
            other_product = bool(
                identity_product is not None
                and candidate_product_ids
                and identity_product.id not in candidate_product_ids
                and entry_identity.get("state") in {"confirmed", "auto_high", "suggested"}
            )
            if other_product:
                # Anche multi-candidato senza target/clausola: il terzo
                # UUID è escluso dichiarato, mai would_include/summary.
                entry_identity["would_include_in_on"] = False
                entry_identity["reliable"] = False if mode == "on" else entry_identity.get("reliable")
                entry_identity["exclusion_reason"] = "identity_other_product"
                entry_identity["label"] = "identity_other_product"
                if not clause_kind:
                    entry_identity["search_reason"] = "identity_other_product"
            elif mode == "shadow" and len(identity_candidates) > 1 and entry_identity.get("would_include_in_on"):
                entry_identity["would_include_in_on"] = False
                entry_identity["exclusion_reason"] = "identity_multiple_candidates"
                entry_identity["label"] = "identity_multiple_candidates"
            if clause_kind:
                state = str(entry_identity.get("state") or "unknown")
                entry_identity["candidate_alias_status"] = clause_alias_status
                if other_product:
                    entry_identity["search_reason"] = f"{clause_kind}_other_product"
                elif state in {"rejected", "conflict", "archived", "provisional", "legacy"}:
                    entry_identity["search_reason"] = f"{clause_kind}_{state}"
                elif state == "suggested":
                    entry_identity["search_reason"] = (
                        f"{clause_kind}_confirmed_match_suggested"
                        if clause_alias_status == "confirmed" and clause_kind != "canonical_name"
                        else f"{clause_kind}_suggested"
                    )
                elif state in {"confirmed", "auto_high"}:
                    entry_identity["search_reason"] = (
                        f"{clause_kind}_suggested_match_{state}"
                        if clause_alias_status == "suggested" and clause_kind != "canonical_name"
                        else f"{clause_kind}_exact" if state == "confirmed"
                        else f"{clause_kind}_auto_high"
                    )
                else:
                    entry_identity["search_reason"] = f"{clause_kind}_unverified"
            # Prezzo/unità preview (shadow prevede on) o economici (on).
            preview_product_for_config = identity_product if mode == "shadow" else effective_product
            preview_unit = (row.unita_normalizzata or row.unita_originale or (preview_product_for_config.unita_base if preview_product_for_config else None) or "pz").lower()
            preview_raw = row.prezzo_normalizzato if row.prezzo_normalizzato not in (None, Decimal("0")) else row.prezzo_unitario
            preview_price = _money(preview_raw)
            preview_config = _config_for_row(
                preview_configs, row, preview_product_for_config, db,
                allow_stable=(mode != "off"),
            )
            preview_pieces = finite_float(preview_config.get("pieces_per_pack")) if isinstance(preview_config, dict) else None
            if preview_pieces and preview_pieces > 0 and finite_float(row.prezzo_unitario):
                preview_price = _money(Decimal(str(row.prezzo_unitario)) / Decimal(str(preview_pieces)))
                preview_unit = str(preview_config.get("normalization_unit") or "pz").lower()
            entry = {
                "spend_eur": row.totale_riga, "identity": entry_identity, "row_id": row.id,
                "_price": preview_price if preview_price > 0 else None,
                "_unit": preview_unit,
                "_preview_only": preview_only,
                "_would_original": would_original,
            }
            identity_entries.append(entry)
            candidate = {
                "row_id": row.id, "invoice_id": invoice.id, "invoice": invoice.numero,
                "date": invoice.data.isoformat(), "supplier": supplier.ragione_sociale,
                "description": row.descrizione_originale, "source": "local",
                "original_quantity": finite_float(row.quantita),
                "unit_price": finite_float(row.prezzo_unitario),
                "spend_eur": finite_float(row.totale_riga) or 0, "identity": entry_identity,
            }
            entry["candidate"] = candidate
            if mode == "shadow" and not entry_identity.get("would_include_in_on"):
                add_excluded_point(candidate)
            if mode == "on" and not (
                is_reliable_match(match)
                and identity_product_usable(identity_product)
                and (selected_product is None or identity_relevant)
                and (not candidate_product_ids or identity_product.id in candidate_product_ids)
            ):
                add_excluded_point(candidate)
                continue
            if preview_only:
                continue
            if mode == "on" and identity_product_usable(identity_product):
                reliable_products[canonical_uuid(identity_product.uuid)] = identity_product
        product = effective_product
        unit = (row.unita_normalizzata or row.unita_originale or (product.unita_base if product else None) or "pz").lower()
        raw_price = row.prezzo_normalizzato if row.prezzo_normalizzato not in (None, Decimal("0")) else row.prezzo_unitario
        price = _money(raw_price)
        config_key = (product.id if product else None, row.descrizione_originale, mode == "on")
        if config_key in config_cache:
            product_config = config_cache[config_key]
        else:
            product_config = _config_for_row(product_configs, row, product, db, allow_stable=(mode == "on"))
            config_cache[config_key] = product_config
        pieces = finite_float(product_config.get("pieces_per_pack")) or 0 if isinstance(product_config, dict) else 0
        if pieces > 0 and row.prezzo_unitario:
            price = _money(Decimal(str(row.prezzo_unitario)) / Decimal(str(pieces)))
            unit = str(product_config.get("normalization_unit") or "pz")
        if price <= 0:
            if mode != "off":
                entry = identity_entries[-1] if identity_entries and identity_entries[-1].get("row_id") == row.id else None
                if entry is not None and entry["identity"].get("would_include_in_on"):
                    # Solo una riga altrimenti inclusa diventa invalid_price:
                    # suggested/conflict/unknown conservano la loro ragione.
                    entry["identity"]["would_include_in_on"] = False
                    entry["identity"]["exclusion_reason"] = "invalid_price"
                    add_excluded_point(entry["candidate"])
            continue
        manufacturer = (product.marca if product and product.marca else "").strip()
        if manufacturer:
            manufacturers.add(manufacturer)
        if product and product.nome_canonico and product.nome_canonico not in product_names_seen:
            product_names_seen.add(product.nome_canonico)
            product_names.append(product.nome_canonico)
        skey = supplier_key_cache.get(supplier.id)
        if skey is None:
            skey = supplier_occurrence_key(supplier.ragione_sociale)
            supplier_key_cache[supplier.id] = skey
        supplier_names.setdefault(skey, supplier.ragione_sociale)
        supplier_ids.setdefault(skey, supplier.id)
        if invoice.hash_file:
            local_hashes.add(invoice.hash_file)
        local_invoice_keys.add((skey, normalize_text(invoice.numero), invoice.data.isoformat()))
        local_points += 1
        grouped[(skey, unit)].append({
            "row_id": row.id,
            "invoice_id": invoice.id,
            "invoice": invoice.numero,
            "date": invoice.data.isoformat(),
            "price": price,
            "quantity": quantity_cache.setdefault(
                (str(row.quantita), str(row.prezzo_unitario), row.unita_originale, row.descrizione_originale, unit),
                _comparable_quantity(row, unit),
            ),
            "unit": unit,
            "description": row.descrizione_originale,
            "supplier": supplier.ragione_sociale,
            "manufacturer": manufacturer or None,
            "source": "local",
            "supplier_code": row.codice_articolo_fornitore,
            "original_quantity": finite_float(row.quantita),
            "unit_price": finite_float(row.prezzo_unitario),
            "spend_eur": finite_float(row.totale_riga) or 0,
            "identity": entry_identity if mode != "off" else identity,
        })

    # Fatture scaricate nella cache del PC (archivio centrale): senza questo il report
    # vedeva solo le fatture importate in locale e mostrava un solo fornitore.
    cache_points = 0
    cache_rows, cache_error, cache_meta = _cache_observations(db, product_query)
    candidate_uuids = {
        canonical_uuid(c["product"].uuid) for c in identity_candidates
        if canonical_uuid(c["product"].uuid)
    }
    unconfirmed_candidate_uuids = {
        canonical_uuid(c["product"].uuid): c["product"].identity_state
        for c in identity_candidates
        if canonical_uuid(c["product"].uuid) and not identity_product_usable(c["product"])
    }
    # Occorrenze locali: la copia cache della stessa riga si assorbe anche
    # se hash/chiave fattura non coincidono; occorrenze extra restano.
    local_occurrence_counts: Counter = Counter()
    if mode != "off":
        for entry in identity_entries:
            candidate = entry.get("candidate") or {}
            if candidate.get("invoice") and candidate.get("description"):
                local_occurrence_counts[occurrence_key(candidate)] += 1
    else:
        for points in grouped.values():
            for point in points:
                if point.get("source") == "local":
                    local_occurrence_counts[occurrence_key(point)] += 1
    cache_occurrence_counts: Counter = Counter()
    for item in cache_rows:
        skey = supplier_occurrence_key(item["supplier"])
        if item["hash"] in local_hashes or (skey, normalize_text(item["invoice"]), item["date"]) in local_invoice_keys:
            continue  # stessa fattura già presente in locale
        cache_key = occurrence_key({
            "supplier": item["supplier"], "invoice": item["invoice"],
            "date": item["date"], "description": item["description"],
            "spend_eur": item.get("spend_eur"),
            "original_quantity": item.get("original_quantity", item.get("quantity")),
            "unit_price": item.get("unit_price"),
            "price": item.get("price"),
        })
        cache_occurrence_counts[cache_key] += 1
        if cache_occurrence_counts[cache_key] <= local_occurrence_counts.get(cache_key, 0):
            continue
        central_identity = item.get("central_identity") or {}
        contract_uuid = canonical_uuid(central_identity.get("product_uuid")) or canonical_uuid(
            central_identity.get("candidate_product_uuid")
        )
        # Rilevanza solo da UUID/nome qualificati dal validatore (o da
        # UUID locale provisional/legacy noto, per dichiarare il blocco):
        # candidato rejected/conflict autodichiarato non è rilevante.
        prevalidated = validate_central_identity_contract(central_identity) if central_identity else {}
        qualified_uuid = canonical_uuid(prevalidated.get("product_uuid")) or canonical_uuid(
            prevalidated.get("candidate_product_uuid")
        )
        qualified_name = prevalidated.get("canonical_name") or prevalidated.get("candidate_canonical_name")
        contract_relevant = bool(
            item.get("description_matches") or item.get("code_matches")
            or (qualified_uuid and qualified_uuid in candidate_uuids)
            or (contract_uuid and contract_uuid in unconfirmed_candidate_uuids)
            or (qualified_name and normalize_text(str(qualified_name)) == q)
        )
        if mode == "off":
            if not item.get("description_matches") or not item.get("price_valid"):
                continue
        elif not contract_relevant:
            continue
        cache_identity = None
        preview_only = bool(mode == "shadow" and not item.get("description_matches"))
        if mode != "off":
            target = selected_product or preview_product
            expected_uuid = canonical_uuid(target.uuid) if target and identity_product_usable(target) else None
            validated = prevalidated
            verified = bool(
                validated.get("reliable")
                and (expected_uuid is None or qualified_uuid == expected_uuid)
                and (not candidate_uuids or qualified_uuid in candidate_uuids)
            )
            other_product = bool(
                qualified_uuid and candidate_uuids
                and qualified_uuid not in candidate_uuids
                and validated.get("state") in {"confirmed", "auto_high", "suggested"}
            )
            blocked_state = unconfirmed_candidate_uuids.get(contract_uuid) if contract_uuid else None
            # Contratto shadow would-be coerente con ``on``: in shadow è
            # preview inclusa, in on un contratto shadow non è economico.
            would_original = bool(
                not other_product and not blocked_state and (
                    verified
                    or (
                        mode == "shadow"
                        and validated.get("would_be_reliable")
                        and validated.get("state") in {"confirmed", "auto_high"}
                    )
                )
            )
            cache_identity = {
                **identity_mode_semantics(mode),
                **validated,
                "reliable": bool(verified and would_original) if mode == "on" else False,
                "would_be_reliable": bool(verified or validated.get("would_be_reliable")),
                "would_include_in_on": would_original,
                "exclusion_reason": None if would_original else (
                    "identity_other_product" if other_product
                    else f"identity_{blocked_state}" if blocked_state in {"provisional", "legacy"}
                    else validated.get("exclusion_reason") or "central_identity_unverified"
                ),
                "source": "cache",
            }
            if blocked_state in {"provisional", "legacy"}:
                cache_identity["state"] = blocked_state
                cache_identity["identity_state"] = blocked_state
            if other_product:
                cache_identity["label"] = "identity_other_product"
                cache_identity["search_reason"] = "supplier_code_other_product" if item.get("code_matches") else "alias_other_product"
            elif item.get("code_matches") or item.get("contract_name_matches"):
                prefix = "supplier_code" if item.get("code_matches") else "canonical_name"
                state = str(cache_identity.get("state") or "unknown")
                if state in {"rejected", "conflict", "archived", "provisional", "legacy", "suggested"}:
                    cache_identity["search_reason"] = f"{prefix}_{state}"
                elif state == "confirmed" and would_original:
                    cache_identity["search_reason"] = f"{prefix}_exact"
                elif state == "auto_high" and would_original:
                    cache_identity["search_reason"] = f"{prefix}_auto_high"
                else:
                    cache_identity["search_reason"] = f"{prefix}_unverified"
            if mode == "shadow" and len(identity_candidates) > 1 and cache_identity.get("would_include_in_on"):
                cache_identity["would_include_in_on"] = False
                cache_identity["exclusion_reason"] = "identity_multiple_candidates"
                cache_identity["label"] = "identity_multiple_candidates"
            if not item.get("price_valid") and cache_identity.get("would_include_in_on"):
                cache_identity["would_include_in_on"] = False
                cache_identity["exclusion_reason"] = "invalid_price"
            entry = {
                "spend_eur": item.get("spend_eur") or 0, "identity": cache_identity,
                "row_id": item.get("row_id"),
                "_price": item["price"] if item.get("price_valid") else None,
                "_unit": item["unit"], "_preview_only": preview_only,
                "_would_original": would_original,
            }
            identity_entries.append(entry)
            cache_candidate = {
                "row_id": item.get("row_id"), "invoice_id": item["hash"], "invoice": item["invoice"],
                "date": item["date"], "supplier": item["supplier"], "description": item["description"],
                "original_quantity": item.get("original_quantity", item.get("quantity")),
                "unit_price": item.get("unit_price"),
                "spend_eur": finite_float(item.get("spend_eur")) or 0, "identity": cache_identity, "source": "cache",
            }
            entry["candidate"] = cache_candidate
            if mode == "shadow" and not cache_identity.get("would_include_in_on"):
                add_excluded_point(cache_candidate)
            if preview_only:
                continue
            if mode == "on" and (not would_original or not item.get("price_valid")):
                add_excluded_point(cache_candidate)
                continue
            if mode == "on" and would_original and cache_identity.get("product_uuid"):
                reliable_products.setdefault(cache_identity["product_uuid"], selected_product)  # type: ignore[arg-type]
        if mode == "shadow" and not item.get("price_valid"):
            continue  # legacy shadow: prezzo invalido fuori dai numeri, dichiarato in preview
        supplier_names.setdefault(skey, item["supplier"])
        supplier_ids.setdefault(skey, item["supplier"])
        cache_points += 1
        grouped[(skey, item["unit"])].append({
            "row_id": item["row_id"],
            "invoice_id": item["hash"],
            "invoice": item["invoice"],
            "date": item["date"],
            "price": item["price"],
            "quantity": item["quantity"],
            "unit": item["unit"],
            "description": item["description"],
            "manufacturer": None,
            "source": "cache",
            "supplier_code": item.get("supplier_code"),
            "supplier": item["supplier"],
            "original_quantity": item.get("original_quantity", item.get("quantity")),
            "unit_price": item.get("unit_price"),
            "spend_eur": finite_float(item.get("spend_eur")) or 0,
            "identity": cache_identity,
        })

    if mode == "shadow":
        # Preview prevede on: pool originale affidabile/would-be (incluse
        # righe solo-alias e cache contratto shadow), numeri legacy
        # invariati. Multi-UUID: selettore preview, nessuna inclusione
        # fusa. Singolo UUID: unità dominante sul pool preview.
        preview_pool = [
            entry for entry in identity_entries
            if entry.get("_would_original") and entry.get("_price")
        ]
        # Multiplicità anche se un UUID ha solo prezzo 0: preview=on.
        preview_uuids = {
            canonical_uuid(
                (entry.get("identity") or {}).get("product_uuid")
                or (entry.get("identity") or {}).get("candidate_product_uuid")
            )
            for entry in identity_entries
            if entry.get("_would_original")
        }
        preview_uuids.discard(None)
        preview_units: dict[str, int] = defaultdict(int)
        for entry in preview_pool:
            preview_units[str(entry.get("_unit") or "pz").lower()] += 1
        preview_dominant = (
            _dominant_unit(preview_units)
            if preview_units and len(preview_uuids) <= 1 else None
        )
        for entry in identity_entries:
            if not entry.get("_would_original"):
                continue
            identity = entry.get("identity") or {}
            if not entry.get("_price"):
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "invalid_price"
                identity["label"] = (
                    "identity_multiple_candidates"
                    if len(preview_uuids) > 1 else "invalid_price"
                )
            elif len(preview_uuids) > 1:
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "identity_multiple_candidates"
                identity["label"] = "identity_multiple_candidates"
            elif preview_dominant and str(entry.get("_unit") or "pz").lower() != preview_dominant:
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "unit_incompatible"
                identity["label"] = "unit_incompatible"
            else:
                identity["would_include_in_on"] = True
                identity["exclusion_reason"] = None
                identity.pop("label", None)
            if not identity.get("would_include_in_on") and entry.get("candidate"):
                add_excluded_point(entry["candidate"])

    # In on un report generico con più UUID affidabili si ferma al selettore:
    # varianti/gusti/omonimi non vengono mai fusi in un'unica media.
    reliable_uuids = {
        canonical_uuid(point["identity"].get("product_uuid"))
        for points in grouped.values() for point in points
        if isinstance(point.get("identity"), dict)
        and point["identity"].get("reliable")
        and canonical_uuid(point["identity"].get("product_uuid"))
    }
    # UUID qualificato con solo prezzo 0 non entra in grouped ma rende
    # comunque ambiguo il report generico: selettore, non scelta muta.
    declared_uuids = {
        canonical_uuid(
            (entry.get("identity") or {}).get("product_uuid")
            or (entry.get("identity") or {}).get("candidate_product_uuid")
        )
        for entry in identity_entries
        if entry.get("_would_original")
        and (entry.get("identity") or {}).get("state") in {"confirmed", "auto_high"}
        and (entry.get("identity") or {}).get("identity_state") == "confirmed"
        and (entry.get("identity") or {}).get("product_status") == "active"
    }
    declared_uuids.discard(None)
    reliable_uuids |= declared_uuids
    if mode == "on" and len(reliable_uuids) > 1:
        matches = _identity_candidate_matches(db, identity_candidates, mode, entries=identity_entries)
        for entry in identity_entries:
            identity = entry.get("identity") or {}
            if identity.get("would_include_in_on"):
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "identity_multiple_candidates"
                identity["label"] = "identity_multiple_candidates"
        for entry in identity_entries:
            if entry.get("candidate"):
                add_excluded_point(entry["candidate"])
        for match_item in matches:
            match_item["exclusion_reason"] = "identity_multiple_candidates"
            match_item["label"] = "identity_multiple_candidates"
            if isinstance(match_item.get("identity"), dict):
                match_item["identity"]["exclusion_reason"] = "identity_multiple_candidates"
                match_item["identity"]["label"] = "identity_multiple_candidates"
                match_item["identity"]["would_include_in_on"] = False
        grouped_uuids = {
            canonical_uuid(point["identity"].get("product_uuid"))
            for points in grouped.values() for point in points
            if isinstance(point.get("identity"), dict)
            and point["identity"].get("reliable")
        }
        grouped_uuids.discard(None)
        if len(matches) < 2 and len(grouped_uuids) > 1:
            matches = []
            for uuid_value in sorted(reliable_uuids):
                product = reliable_products.get(uuid_value)
                points = [
                    point for group in grouped.values() for point in group
                    if (point.get("identity") or {}).get("product_uuid") == uuid_value
                ]
                identity = points[0].get("identity") if points else {}
                by_unit: dict[str, list[dict]] = defaultdict(list)
                for point in points:
                    by_unit[str(point.get("unit") or "pz").lower()].append(point)
                for unit_value, unit_points in sorted(by_unit.items()):
                    totals = selector_totals(unit_points)
                    if not totals["purchases"] or totals["avg_price"] is None:
                        continue
                    name = (product.nome_canonico if product else identity.get("canonical_name") or identity.get("candidate_canonical_name")) or query
                    matches.append({
                    "canonical_name": name,
                    "canonical_names": [name],
                    "brand": product.marca if product else None,
                    "flavor": product.gusto if product else None,
                    **totals,
                    "unit": unit_value,
                    "price_unit": unit_value,
                    "units": [unit_value],
                    "unit_label": unit_value,
                    "exclusion_reason": "identity_multiple_candidates",
                    "label": "identity_multiple_candidates",
                    "product_id": product.id if product else identity.get("product_id"),
                    "product_uuid": uuid_value,
                    "identity": {**identity, "exclusion_reason": "identity_multiple_candidates", "label": "identity_multiple_candidates"},
                    "occurrences": [
                        {"key": list(occurrence_key(point)), "price": point.get("price"),
                         "spend_eur": finite_float(point.get("spend_eur")) or 0}
                        for point in unit_points
                    ],
                    "recognition": None,
                    })
        reconcile_excluded_points()
        return {
            "query": query, "summary": None, "suppliers": [], "dates": [], "units": [],
            "identity": {
                **reliability_summary(identity_entries, mode=mode),
                "source": "identity_selector", "product_uuid": None,
                "exclusion_reason": "identity_multiple_candidates",
                "label": "identity_multiple_candidates",
            },
            "identity_matches": matches,
            "matches": matches,
            "excluded_identity_points": excluded_identity_points,
            **excluded_meta(),
            "comparison_note": "Più prodotti affidabili corrispondono alla ricerca: scegli la variante prima del confronto economico.",
            "sources": {"local": local_points, "cache": cache_points, "suppliers": 0, "cache_complete": _cache_complete(db), "cache_error": cache_error, **local_meta, **cache_meta},
        }
    if mode == "on" and selected_product is None and len(reliable_uuids) == 1:
        selected_product = reliable_products.get(next(iter(reliable_uuids)))

    supplier_blocks = []
    all_points = []
    for (skey, unit), points in grouped.items():
        points.sort(key=_point_order)
        previous = None
        for point in points:
            delta = None if previous is None else round(point["price"] - previous, 4)
            pct = None if previous in (None, 0) else round((point["price"] - previous) / previous * 100, 2)
            point["delta"] = delta
            point["delta_pct"] = pct
            point["trend"] = "initial" if previous is None else ("up" if delta > 0 else "down" if delta < 0 else "same")
            previous = point["price"]
        prices = [p["price"] for p in points]
        best_point = min(points, key=lambda p: p["price"])
        latest = points[-1]
        block = {
            "supplier_id": supplier_ids.get(skey),
            "supplier": supplier_names.get(skey) or skey,
            "unit": unit,
            "manufacturer": next((p["manufacturer"] for p in points if p["manufacturer"]), None),
            "initial_price": prices[0],
            "initial_date": points[0]["date"],
            "average_price": round(sum(prices) / len(prices), 4),
            "best_price": best_point["price"],
            "best_date": best_point["date"],
            "latest_price": latest["price"],
            "latest_date": latest["date"],
            "observations": len(points),
            "total_spend_eur": round(sum(finite_float(p.get("spend_eur")) or 0 for p in points), 2),
            "absolute_spend_eur": round(sum(abs(finite_float(p.get("spend_eur")) or 0) for p in points), 2),
            "points": points,
        }
        supplier_blocks.append(block)
        all_points.extend([(block, p) for p in points])

    if not supplier_blocks:
        identity = {
            **reliability_summary(identity_entries, mode=mode),
            "product_id": selected_product.id if selected_product else None,
            "product_uuid": canonical_uuid(selected_product.uuid) if selected_product and identity_product_usable(selected_product) else None,
            "canonical_name": selected_product.nome_canonico if selected_product else None,
            "identity_state": selected_product.identity_state if selected_product else None,
            "preview_product_uuids": sorted(preview_uuids) if mode == "shadow" and "preview_uuids" in locals() else [],
            "source": "local",
        } if mode != "off" else {**identity_mode_semantics(mode), "applied": False}
        reconcile_excluded_points()
        return {
            "query": query,
            "summary": None,
            "suppliers": [],
            "dates": [],
            "units": [],
            "identity": identity,
            "identity_matches": _identity_candidate_matches(db, identity_candidates, mode, entries=identity_entries) if mode != "off" else [],
            "excluded_identity_points": excluded_identity_points,
            **excluded_meta(),
            "sources": {"local": local_points, "cache": cache_points, "suppliers": 0, "cache_complete": _cache_complete(db), "cache_error": cache_error, **local_meta, **cache_meta},
        }

    # Do not compare unlike units. The dominant unit is the one with the most observations.
    unit_counts: dict[str, int] = defaultdict(int)
    for block in supplier_blocks:
        unit_counts[block["unit"]] += block["observations"]
    dominant_unit = _dominant_unit(unit_counts)
    comparable = [b for b in supplier_blocks if b["unit"] == dominant_unit]
    comparable_points = [p for b, p in all_points if b["unit"] == dominant_unit]
    first_point = min(comparable_points, key=_point_order)
    last_point = max(comparable_points, key=_point_order)
    best_point = min(comparable_points, key=lambda p: p["price"])
    best_supplier = min(comparable, key=lambda b: b["average_price"])
    if selected_product:
        summary_product = selected_product.nome_canonico
    elif mode == "on":
        summary_product = (
            next((p["identity"].get("canonical_name") for _b, p in all_points if isinstance(p.get("identity"), dict) and p["identity"].get("reliable") and p["identity"].get("canonical_name")), None)
            or (product_names[0] if product_names else query.strip())
        )
    else:
        # Off/shadow: etichetta legacy, mai il canonico identità in preview.
        summary_product = product_names[0] if product_names else query.strip()
    summary = {
        "product": summary_product,
        "manufacturers": sorted(manufacturers)[:100],
        "manufacturers_total": len(manufacturers),
        "manufacturers_truncated": len(manufacturers) > 100,
        "unit": dominant_unit,
        "unit_tie_break": UNIT_TIE_BREAK,
        "initial_price": first_point["price"],
        "initial_date": first_point["date"],
        "average_price": round(sum(p["price"] for p in comparable_points) / len(comparable_points), 4),
        "best_price": best_point["price"],
        "best_date": best_point["date"],
        "latest_price": last_point["price"],
        "latest_date": last_point["date"],
        "best_supplier": best_supplier["supplier"],
        "best_supplier_average": best_supplier["average_price"],
        "best_supplier_observations": best_supplier["observations"],
    }
    dates = sorted({p["date"] for block in comparable for p in block["points"]})
    supplier_blocks.sort(key=lambda b: (b["unit"] != dominant_unit, b["average_price"], b["supplier"].lower()))
    for block in supplier_blocks:
        block["comparable"] = block["unit"] == dominant_unit
    if mode == "on":
        comparable_keys = {(p.get("source") or "local", p.get("row_id")) for p in comparable_points}
        point_keys = {(p.get("source") or "local", p.get("row_id")) for _block, p in all_points}
        for entry in identity_entries:
            identity = entry.get("identity") or {}
            candidate = entry.get("candidate") or {}
            key = (candidate.get("source") or "local", entry.get("row_id"))
            if identity.get("would_include_in_on") and key in point_keys and key not in comparable_keys:
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "unit_incompatible"
                identity["label"] = "unit_incompatible"
                add_excluded_point(candidate)
        selected_payload = product_identity_payloads(db, [selected_product.id], mode=mode, include_aliases=True).get(selected_product.id) if selected_product else {}
        identity = {
            **reliability_summary(identity_entries, mode=mode),
            "product_id": selected_product.id if selected_product else None,
            "product_uuid": canonical_uuid(selected_product.uuid) if selected_product and identity_product_usable(selected_product) else (next(iter(reliable_uuids)) if len(reliable_uuids) == 1 else None),
            "canonical_name": selected_product.nome_canonico if selected_product else summary.get("product"),
            "identity_state": selected_product.identity_state if selected_product else None,
            "aliases": selected_payload.get("aliases", []),
            "supplier_codes": selected_payload.get("supplier_codes", []),
            "open_review_cases": selected_payload.get("open_review_cases", 0),
            "comparison_unit": dominant_unit,
            "source": "local" if cache_points == 0 else "local+cache",
        }
    elif mode == "shadow":
        preview_payload = product_identity_payloads(db, [preview_product.id], mode=mode, include_aliases=True).get(preview_product.id) if preview_product else {}
        preview_matches = _identity_candidate_matches(db, identity_candidates, mode, entries=identity_entries)
        single_preview_uuid = next(iter(preview_uuids)) if "preview_uuids" in locals() and len(preview_uuids) == 1 else None
        identity = {
            **reliability_summary(identity_entries, mode=mode),
            "product_id": preview_product.id if preview_product else None,
            "product_uuid": (
                canonical_uuid(preview_product.uuid)
                if preview_product and identity_product_usable(preview_product)
                else single_preview_uuid
            ),
            "preview_product_uuids": sorted(preview_uuids) if "preview_uuids" in locals() else [],
            "canonical_name": preview_product.nome_canonico if preview_product else (preview_matches[0]["canonical_name"] if len(preview_matches) == 1 else None),
            "identity_state": preview_product.identity_state if preview_product else ("confirmed" if single_preview_uuid else None),
            **({"exclusion_reason": "identity_multiple_candidates", "label": "identity_multiple_candidates"}
               if "preview_uuids" in locals() and len(preview_uuids) > 1 else {}),
            "aliases": preview_payload.get("aliases", []),
            "supplier_codes": preview_payload.get("supplier_codes", []),
            "open_review_cases": preview_payload.get("open_review_cases", 0),
            "comparison_unit": dominant_unit,
            "preview_comparison_unit": preview_dominant if "preview_dominant" in locals() else None,
            "preview_unit_tie_break": UNIT_TIE_BREAK,
            "source": "local" if cache_points == 0 else "local+cache",
        }
    else:
        identity = {**identity_mode_semantics(mode), "applied": False}
    reconcile_excluded_points()
    return {
        "query": query,
        "summary": summary,
        "suppliers": supplier_blocks,
        "dates": dates,
        "units": sorted(unit_counts)[:50],
        "units_total": len(unit_counts),
        "units_truncated": len(unit_counts) > 50,
        "original_units": sorted(unit_counts)[:50],
        "original_units_total": len(unit_counts),
        "original_units_truncated": len(unit_counts) > 50,
        "identity": identity,
        "identity_matches": _identity_candidate_matches(db, identity_candidates, mode, entries=identity_entries) if mode != "off" else [],
        "excluded_identity_points": excluded_identity_points,
        **excluded_meta(),
        "comparison_note": (
            "Modalità identità attiva: confronto solo su abbinamenti confermati/automatici affidabili e stessa unità; suggeriti, ignoti e unità incompatibili sono esclusi e dichiarati."
            if mode == "on" else
            "Anteprima identità: numeri legacy invariati; esclusioni dichiarate sono quelle previste in modalità attiva."
            if mode == "shadow" else
            "I confronti tra fornitori usano solo prezzi con la stessa unità normalizzata."
        ),
        "sources": {"local": local_points, "cache": cache_points, "suppliers": len(supplier_blocks), "cache_complete": _cache_complete(db), "cache_error": cache_error, **local_meta, **cache_meta},
    }


def local_variant_matches(report: dict) -> list[dict]:
    """Varianti (gusto + grammatura) presenti nel report locale, o [] se è un solo prodotto.

    Serve a far scegliere la variante («marmellata fragola 350 g») invece di mescolare nello
    stesso storico formati e gusti diversi, i cui prezzi non sono confrontabili.
    """
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for block in report.get("suppliers") or []:
        for point in block.get("points") or []:
            description = str(point.get("description") or "").strip()
            if not description:
                continue
            info = variant_info(description)
            identity = point.get("identity") if isinstance(point.get("identity"), dict) else {}
            unit_key = str(point.get("unit") or block.get("unit") or "pz").lower()
            uuid_value = canonical_uuid(identity.get("product_uuid"))
            key = ("product", uuid_value, unit_key) if identity.get("mode") == "on" and identity.get("reliable") and uuid_value else (info["flavor"], info["content_label"], unit_key)
            groups[key].append({**point, "_info": info})
    if len(groups) < 2:
        return []
    matches = []
    for points in groups.values():
        names: dict[str, int] = defaultdict(int)
        for point in points:
            names[point["description"]] += 1
        ordered = sorted(names, key=lambda name: (-names[name], name.lower()))
        info = points[0]["_info"]
        identity = points[0].get("identity") if isinstance(points[0].get("identity"), dict) else {}
        totals = selector_totals(points)
        if not totals["purchases"] or totals["avg_price"] is None:
            continue
        unit_value = str(points[0].get("unit") or "pz").lower()
        matches.append({
            "canonical_name": identity.get("canonical_name") or ordered[0],
            "canonical_names": ordered,
            "brand": None,
            **totals,
            "recognition": None,
            "product_id": identity.get("product_id"),
            "product_uuid": canonical_uuid(identity.get("product_uuid")),
            "identity": identity or None,
            **info,
            "unit": unit_value,
            "price_unit": unit_value,
            "units": [unit_value],
            "unit_label": unit_value,
            "occurrences": [
                {"key": list(occurrence_key(point)), "price": point.get("price"),
                 "spend_eur": finite_float(point.get("spend_eur")) or 0}
                for point in points
            ],
        })
    return matches


# --- Costruzione del report da righe già raccolte (usata dai percorsi «centrale») -----------------------

def _point(entry: dict, previous: float | None) -> dict:
    price = finite_float(entry.get("price")) or 0
    delta = None if previous is None else round(price - previous, 4)
    return {
        "row_id": entry.get("row_id"),
        "date": str(entry.get("date") or "")[:10],
        "price": round(price, 4),
        "quantity": entry.get("quantity"),
        "original_quantity": entry.get("original_quantity", entry.get("quantity")),
        "unit_price": entry.get("unit_price"),
        "supplier": entry.get("supplier"),
        "delta": delta,
        "delta_pct": None if previous in (None, 0) else round(delta / previous * 100, 2),
        "trend": "initial" if previous is None else ("up" if delta > 0 else "down" if delta < 0 else "same"),
        "unit": str(entry.get("unit") or "pz").lower(),
        "invoice": entry.get("invoice") or "",
        "invoice_id": entry.get("invoice_id"),
        "description": entry.get("description"),
        "supplier_code": entry.get("supplier_code"),
        "spend_eur": entry.get("spend_eur"),
        "source": entry.get("source") or "central",
        "identity": entry.get("identity"),
    }


def report_from_entries(query: str, entries: list[dict], *, product: str, manufacturers: list[str] | None = None, manufacturer: str | None = None, note: str, identity: dict | None = None) -> dict | None:
    """Report prezzi da righe già filtrate: ``entries`` = dict con supplier, unit, date, price, quantity, invoice, invoice_id, description.

    È l'unico punto che costruisce punti, blocchi fornitore e riepilogo per i percorsi che partono
    dall'archivio centrale (famiglie A4/acqua, righe fattura, dettaglio prodotto). Restituisce None se non ci sono righe valide.
    """
    def valid_price(entry: dict) -> bool:
        price = finite_float(entry.get("price"))
        return price is not None and price > 0

    # Righe preview-only (alias-only shadow) non entrano nei numeri
    # economici e non devono rompere il report se mancano unit/price.
    ordered = sorted(
        (
            e for e in entries
            if isinstance(e, dict)
            and not e.get("preview_only") and not e.get("_preview_only")
            and valid_price(e)
        ),
        key=lambda e: (str(e.get("date") or ""), str(e.get("supplier") or "")),
    )
    grouped: dict[tuple[str, str], list[dict]] = {}
    supplier_display: dict[str, str] = {}
    for entry in ordered:
        unit = str(entry.get("unit") or "pz").lower()
        raw_supplier = str(entry.get("supplier") or "Fornitore")
        # Blocchi fornitore senza forma legale suffisso: varianti
        # SNC/S.n.c./S.S. sono un solo blocco (nome = prima forma).
        skey = supplier_occurrence_key(raw_supplier) or raw_supplier
        supplier_display.setdefault(skey, raw_supplier)
        points = grouped.setdefault((skey, unit), [])
        points.append(_point(entry, points[-1]["price"] if points else None))
    if not grouped:
        return None
    blocks = []
    for (skey, unit), points in grouped.items():
        supplier = supplier_display.get(skey) or skey
        prices = [p["price"] for p in points]
        best = min(points, key=lambda p: p["price"])
        blocks.append({
            "supplier_id": supplier, "supplier": supplier, "unit": unit, "manufacturer": manufacturer,
            "initial_price": prices[0], "initial_date": points[0]["date"],
            "average_price": round(sum(prices) / len(prices), 4),
            "best_price": best["price"], "best_date": best["date"],
            "latest_price": prices[-1], "latest_date": points[-1]["date"],
            "observations": len(points),
            "total_spend_eur": round(sum(finite_float(p.get("spend_eur")) or 0 for p in points), 2),
            "absolute_spend_eur": round(sum(abs(finite_float(p.get("spend_eur")) or 0) for p in points), 2),
            "points": points,
        })
    unit_counts: dict[str, int] = defaultdict(int)
    for block in blocks:
        unit_counts[block["unit"]] += block["observations"]
    dominant_unit = _dominant_unit(unit_counts)
    comparable_blocks = [b for b in blocks if b["unit"] == dominant_unit]
    for block in blocks:
        block["comparable"] = block["unit"] == dominant_unit
    all_points = [p for b in comparable_blocks for p in b["points"]]
    best = min(all_points, key=lambda p: p["price"])
    first = min(all_points, key=lambda p: p["date"])
    last = max(all_points, key=lambda p: p["date"])
    best_supplier = min(comparable_blocks, key=lambda b: b["average_price"])
    return {
        "query": query,
        "summary": {
            "product": product,
            "manufacturers": manufacturers if manufacturers is not None else ([manufacturer] if manufacturer else []),
            "unit": dominant_unit,
            "unit_tie_break": UNIT_TIE_BREAK,
            "initial_price": first["price"], "initial_date": first["date"],
            "average_price": round(sum(p["price"] for p in all_points) / len(all_points), 4),
            "best_price": best["price"], "best_date": best["date"],
            "latest_price": last["price"], "latest_date": last["date"],
            "best_supplier": best_supplier["supplier"],
            "best_supplier_average": best_supplier["average_price"],
            "best_supplier_observations": best_supplier["observations"],
        },
        "suppliers": blocks,
        "dates": sorted({p["date"] for p in all_points}),
        "units": sorted(unit_counts)[:50],
        "units_total": len(unit_counts),
        "units_truncated": len(unit_counts) > 50,
        "original_units": sorted(unit_counts)[:50],
        "original_units_total": len(unit_counts),
        "original_units_truncated": len(unit_counts) > 50,
        "identity": identity,
        "comparison_note": note,
    }
