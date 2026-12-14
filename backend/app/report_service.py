from __future__ import annotations

import json
import logging
from collections import defaultdict
from decimal import Decimal
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from .models import AppSetting, Invoice, InvoiceRow, InvoiceRowMatch, InvoiceRowPolicy, Product, Supplier
from .normalization import normalize_row_price, normalize_text
from .product_identity import get_product_identity_mode, resolve_active_product
from .product_identity_integration import (
    config_for_product_or_row,
    identity_mode_semantics,
    is_reliable_match,
    load_row_identities,
    product_identity_payloads,
    reliability_summary,
    resolve_identity_products_for_query,
    resolve_product_reference,
    row_identity_payload,
    stable_product_configs,
    validate_central_identity_contract,
)
from .product_variants import variant_info
from .product_taxonomy import extract_product_query, is_product_search_match, product_stem, row_matches_product_query, search_terms


log = logging.getLogger(__name__)


def _money(value) -> float:
    return round(float(value or 0), 4)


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
    if db is not None:
        return config_for_product_or_row(
            db, configs, product=product, description=row.descrizione_originale,
            allow_stable=allow_stable,
        )
    if product and product.nome_canonico and isinstance(configs.get(product.nome_canonico), dict):
        return configs[product.nome_canonico]
    description = normalize_text(row.descrizione_originale or row.descrizione_normalizzata or "")
    for source_name, config in configs.items():
        if str(source_name).startswith("product:"):
            continue
        if isinstance(config, dict) and normalize_text(str(source_name)) == description:
            return config
    return None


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


def _cache_observations(db: Session, product_query: str) -> tuple[list[dict], str | None]:
    """Righe prodotto della cache PC (fatture centrali scaricate) per lo storico, senza tetto.

    Restituisce anche l'eventuale errore: la cache non deve rompere il report, ma l'utente deve
    sapere che i fornitori dalla cache mancano per un guasto e non perché non esistono.
    """
    try:
        from .central_cache import cached_row_search

        items = cached_row_search(db, product_query, limit=None).get("items", [])
    except Exception as exc:  # noqa: BLE001
        log.warning("Cache fatture non leggibile per «%s»: il report usa solo le righe locali", product_query, exc_info=True)
        return [], f"{type(exc).__name__}: {exc}"
    out: list[dict] = []
    for item in items:
        if item.get("analysis_status") not in (None, "product"):
            continue
        description = str(item.get("original_description") or item.get("normalized_description") or "")
        if not row_matches_product_query(description, product_query):
            continue
        if not is_product_search_match(description, product_query):
            continue
        raw = item.get("normalized_price")
        price = _money(raw if raw not in (None, 0, "0") else item.get("unit_price"))
        if price <= 0 or not item.get("invoice_date"):
            continue
        out.append({
            "row_id": item.get("id"),
            "hash": str(item.get("source_hash") or item.get("id")),
            "supplier": str(item.get("supplier_name") or "Fornitore"),
            "invoice": str(item.get("invoice_number") or ""),
            "date": str(item.get("invoice_date"))[:10],
            "price": price,
            "quantity": _money(item.get("quantity")),
            "unit": str(item.get("normalized_unit") or item.get("original_unit") or "pz").lower(),
            "description": description,
            "spend_eur": item.get("line_total") or item.get("totale_riga") or (
                float(item.get("quantity") or 0) * float(item.get("unit_price") or 0)
            ),
            "supplier_code": item.get("supplier_code") or item.get("codice_articolo_fornitore"),
            "central_identity": item.get("product_identity") if isinstance(item.get("product_identity"), dict) else None,
        })
    return out, None


def _identity_candidate_matches(db: Session, candidates: list[dict], mode: str) -> list[dict]:
    payloads = product_identity_payloads(db, [c["product_id"] for c in candidates], mode=mode, include_aliases=True)
    matches = []
    for candidate in candidates:
        product = candidate["product"]
        identity = payloads.get(product.id) or {}
        reliability = identity.get("reliability") or {}
        matches.append({
            "canonical_name": product.nome_canonico,
            "canonical_names": [product.nome_canonico],
            "brand": product.marca,
            "flavor": product.gusto,
            "content_label": f"{product.contenuto_quantita} {product.contenuto_unita}" if product.contenuto_quantita is not None and product.contenuto_unita else None,
            "content_value": float(product.contenuto_quantita) if product.contenuto_quantita is not None else None,
            "purchases": reliability.get("included_rows", 0),
            "avg_price": None,
            "product_id": product.id,
            "product_uuid": product.uuid,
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
        semantic_clauses.append(and_(*[or_(*[field.ilike(f"%{token}%") for field in text_fields]) for token in tokens]))
    stem = product_stem(q)
    if stem and len(stem) >= 6:
        # Cattura «MINIBOMBOLONI» come unica parola, senza aprire a bombola.
        semantic_clauses.append(or_(*[field.ilike(f"%{stem}%") for field in text_fields]))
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
            }
    candidate_product_ids = {candidate["product_id"] for candidate in identity_candidates}
    selected_product = identity_candidates[0]["product"] if mode == "on" and len(identity_candidates) == 1 else None
    preview_product = identity_candidates[0]["product"] if mode == "shadow" and len(identity_candidates) == 1 else None
    identity_clauses = []
    if mode == "on" and candidate_product_ids:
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
    stmt = (
        select(InvoiceRow, Invoice, Supplier, Product, InvoiceRowPolicy, InvoiceRowMatch)
        .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .outerjoin(Product, Product.id == InvoiceRow.product_id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .where(or_(*semantic_clauses, *identity_clauses))
        .where(or_(InvoiceRowPolicy.analysis_status.is_(None), InvoiceRowPolicy.analysis_status == "product"))
        .order_by(Invoice.data.asc(), InvoiceRow.id.asc())
    )
    # Nessun tetto: storico su tutte le osservazioni dell'archivio.
    if limit is not None and limit > 0:
        stmt = stmt.limit(limit)
    records = db.execute(stmt).all()

    product_configs = stable_product_configs(db, include_stable=(mode == "on"))

    row_identities = load_row_identities(db, [row.id for row, *_rest in records]) if mode != "off" else {}
    identity_entries: list[dict] = []
    excluded_identity_points: list[dict] = []
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    supplier_names: dict[str, str] = {}
    supplier_ids: dict[str, object] = {}
    manufacturers: set[str] = set()
    product_names: list[str] = []
    local_hashes: set[str] = set()
    local_invoice_keys: set[tuple[str, str, str]] = set()
    local_points = 0
    reliable_products: dict[str, Product] = {}
    point_candidates: dict[Any, dict] = {}
    for row, invoice, supplier, product, _policy, match in records:
        legacy_product = product
        matched_product = row_identities.get(row.id, (match, None))[1] if mode != "off" else None
        # In off/shadow il prodotto legacy decide match/config/numeri; il
        # prodotto identità è solo annotazione. In on decide l'identità.
        effective_product = matched_product if mode == "on" else legacy_product
        identity_product = matched_product
        identity = row_identity_payload(mode=mode, row=row, match=match, product=identity_product, supplier=supplier) if mode != "off" else None
        target_product = selected_product or preview_product
        identity_relevant = bool(
            target_product is not None
            and (
                (identity_product is not None and identity_product.id == target_product.id)
                or (match is not None and match.product_id == target_product.id)
            )
        )
        search_product = effective_product if mode == "on" else legacy_product
        if not _row_matches_search(row, search_product, product_query) and not (mode == "on" and identity_relevant):
            continue
        if mode != "off":
            entry_identity = dict(identity or {})
            if target_product is not None and identity_product is not None and identity_product.id != target_product.id:
                entry_identity["would_include_in_on"] = False
                entry_identity["would_be_reliable"] = False
                entry_identity["exclusion_reason"] = "identity_other_product"
            elif mode == "shadow" and len(identity_candidates) > 1:
                entry_identity["would_include_in_on"] = False
                entry_identity["exclusion_reason"] = "identity_multiple_candidates"
            identity_entries.append({"spend_eur": row.totale_riga, "identity": entry_identity, "row_id": row.id})
            point_candidates[row.id] = {
                "row_id": row.id, "invoice_id": invoice.id, "invoice": invoice.numero,
                "date": invoice.data.isoformat(), "supplier": supplier.ragione_sociale,
                "description": row.descrizione_originale,
                "spend_eur": float(row.totale_riga or 0), "identity": entry_identity,
            }
            if mode == "shadow" and not entry_identity.get("would_include_in_on"):
                excluded_identity_points.append(point_candidates[row.id])
            if mode == "on" and not (
                is_reliable_match(match)
                and identity_product is not None
                and identity_product.status == "active"
                and bool(identity_product.uuid)
                and (selected_product is None or identity_relevant)
            ):
                excluded_identity_points.append(point_candidates[row.id])
                continue
            if mode == "on" and identity_product is not None and identity_product.uuid:
                reliable_products[identity_product.uuid] = identity_product
        product = effective_product
        unit = (row.unita_normalizzata or row.unita_originale or (product.unita_base if product else None) or "pz").lower()
        raw_price = row.prezzo_normalizzato if row.prezzo_normalizzato not in (None, Decimal("0")) else row.prezzo_unitario
        price = _money(raw_price)
        product_config = _config_for_row(product_configs, row, product, db, allow_stable=(mode == "on"))
        pieces = float(product_config.get("pieces_per_pack") or 0) if isinstance(product_config, dict) else 0
        if pieces > 0 and row.prezzo_unitario:
            price = _money(Decimal(str(row.prezzo_unitario)) / Decimal(str(pieces)))
            unit = str(product_config.get("normalization_unit") or "pz")
        if price <= 0:
            continue
        manufacturer = (product.marca if product and product.marca else "").strip()
        if manufacturer:
            manufacturers.add(manufacturer)
        if product and product.nome_canonico:
            product_names.append(product.nome_canonico)
        skey = normalize_text(supplier.ragione_sociale)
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
            "quantity": _comparable_quantity(row, unit),
            "unit": unit,
            "description": row.descrizione_originale,
            "manufacturer": manufacturer or None,
            "source": "local",
            "supplier_code": row.codice_articolo_fornitore,
            "spend_eur": float(row.totale_riga or 0),
            "identity": identity,
        })

    # Fatture scaricate nella cache del PC (archivio centrale): senza questo il report
    # vedeva solo le fatture importate in locale e mostrava un solo fornitore.
    cache_points = 0
    cache_rows, cache_error = _cache_observations(db, product_query)
    for item in cache_rows:
        skey = normalize_text(item["supplier"])
        if item["hash"] in local_hashes or (skey, normalize_text(item["invoice"]), item["date"]) in local_invoice_keys:
            continue  # stessa fattura già presente in locale
        central_identity = item.get("central_identity") or {}
        cache_identity = None
        if mode != "off":
            expected_uuid = (selected_product or preview_product).uuid if (selected_product or preview_product) else None
            validated = validate_central_identity_contract(
                central_identity, expected_product_uuid=expected_uuid
            )
            verified = bool(validated["reliable"])
            cache_identity = {
                **identity_mode_semantics(mode),
                **validated,
                "reliable": verified if mode == "on" else False,
                "would_be_reliable": verified,
                "would_include_in_on": verified,
                "exclusion_reason": None if verified else "central_identity_unverified",
                "source": "cache",
            }
            if mode == "shadow" and len(identity_candidates) > 1:
                cache_identity["would_include_in_on"] = False
                cache_identity["exclusion_reason"] = "identity_multiple_candidates"
            identity_entries.append({"spend_eur": item.get("spend_eur") or 0, "identity": cache_identity, "row_id": item.get("row_id")})
            cache_candidate = {
                "row_id": item.get("row_id"), "invoice_id": item["hash"], "invoice": item["invoice"],
                "date": item["date"], "supplier": item["supplier"], "description": item["description"],
                "spend_eur": float(item.get("spend_eur") or 0), "identity": cache_identity, "source": "cache",
            }
            point_candidates[item.get("row_id")] = cache_candidate
            if mode == "shadow" and not cache_identity.get("would_include_in_on"):
                excluded_identity_points.append(cache_candidate)
            if mode == "on" and not verified:
                excluded_identity_points.append(cache_candidate)
                continue
            if mode == "on" and verified and cache_identity.get("product_uuid"):
                reliable_products.setdefault(cache_identity["product_uuid"], selected_product)  # type: ignore[arg-type]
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
            "spend_eur": float(item.get("spend_eur") or 0),
            "identity": cache_identity,
        })

    # In on un report generico con più UUID affidabili si ferma al selettore:
    # varianti/gusti/omonimi non vengono mai fusi in un'unica media.
    reliable_uuids = {
        point["identity"]["product_uuid"]
        for points in grouped.values() for point in points
        if isinstance(point.get("identity"), dict)
        and point["identity"].get("reliable")
        and point["identity"].get("product_uuid")
    }
    if mode == "on" and len(reliable_uuids) > 1:
        for entry in identity_entries:
            identity = entry.get("identity") or {}
            if identity.get("would_include_in_on"):
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "identity_multiple_candidates"
        excluded_ids = {point.get("row_id") for point in excluded_identity_points}
        for points in grouped.values():
            for point in points:
                if point.get("row_id") not in excluded_ids and point.get("row_id") in point_candidates:
                    excluded_identity_points.append(point_candidates[point["row_id"]])
        matches = _identity_candidate_matches(db, identity_candidates, mode)
        if len(matches) < 2:
            matches = []
            for uuid_value in sorted(reliable_uuids):
                product = reliable_products.get(uuid_value)
                points = [
                    point for group in grouped.values() for point in group
                    if (point.get("identity") or {}).get("product_uuid") == uuid_value
                ]
                identity = points[0].get("identity") if points else {}
                matches.append({
                    "canonical_name": (product.nome_canonico if product else identity.get("canonical_name")) or query,
                    "canonical_names": [(product.nome_canonico if product else identity.get("canonical_name")) or query],
                    "brand": product.marca if product else None,
                    "flavor": product.gusto if product else None,
                    "purchases": len(points),
                    "avg_price": round(sum(point["price"] for point in points) / len(points), 4) if points else None,
                    "product_id": product.id if product else identity.get("product_id"),
                    "product_uuid": uuid_value,
                    "identity": identity,
                    "recognition": None,
                })
        return {
            "query": query, "summary": None, "suppliers": [], "dates": [], "units": [],
            "identity": {
                **reliability_summary(identity_entries, mode=mode),
                "source": "identity_selector", "product_uuid": None,
            },
            "identity_matches": matches,
            "matches": matches,
            "excluded_identity_points": excluded_identity_points,
            "comparison_note": "Più prodotti affidabili corrispondono alla ricerca: scegli la variante prima del confronto economico.",
            "sources": {"local": local_points, "cache": cache_points, "suppliers": 0, "cache_complete": _cache_complete(db), "cache_error": cache_error},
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
            "points": points,
        }
        supplier_blocks.append(block)
        all_points.extend([(block, p) for p in points])

    if not supplier_blocks:
        identity = {
            **reliability_summary(identity_entries, mode=mode),
            "product_id": selected_product.id if selected_product else None,
            "product_uuid": selected_product.uuid if selected_product else None,
            "canonical_name": selected_product.nome_canonico if selected_product else None,
            "identity_state": selected_product.identity_state if selected_product else None,
            "source": "local",
        } if mode != "off" else {**identity_mode_semantics(mode), "applied": False}
        return {
            "query": query,
            "summary": None,
            "suppliers": [],
            "dates": [],
            "units": [],
            "identity": identity,
            "identity_matches": _identity_candidate_matches(db, identity_candidates, mode) if mode != "off" else [],
            "excluded_identity_points": excluded_identity_points,
            "sources": {"local": local_points, "cache": cache_points, "suppliers": 0, "cache_complete": _cache_complete(db), "cache_error": cache_error},
        }

    # Do not compare unlike units. The dominant unit is the one with the most observations.
    unit_counts: dict[str, int] = defaultdict(int)
    for block in supplier_blocks:
        unit_counts[block["unit"]] += block["observations"]
    dominant_unit = max(unit_counts, key=unit_counts.get)
    comparable = [b for b in supplier_blocks if b["unit"] == dominant_unit]
    comparable_points = [p for b, p in all_points if b["unit"] == dominant_unit]
    first_point = min(comparable_points, key=_point_order)
    last_point = max(comparable_points, key=_point_order)
    best_point = min(comparable_points, key=lambda p: p["price"])
    best_supplier = min(comparable, key=lambda b: b["average_price"])
    summary = {
        "product": selected_product.nome_canonico if selected_product else (
            next((p["identity"].get("canonical_name") for _b, p in all_points if isinstance(p.get("identity"), dict) and p["identity"].get("canonical_name")), None)
            or (product_names[0] if product_names else query.strip())
        ),
        "manufacturers": sorted(manufacturers),
        "unit": dominant_unit,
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
    if mode != "off":
        comparable_row_ids = {p.get("row_id") for p in comparable_points}
        point_row_ids = {p.get("row_id") for _block, p in all_points}
        excluded_ids = {point.get("row_id") for point in excluded_identity_points}
        for entry in identity_entries:
            identity = entry.get("identity") or {}
            changed = False
            if identity.get("would_include_in_on") and entry.get("row_id") in point_row_ids and entry.get("row_id") not in comparable_row_ids:
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "unit_incompatible"
                changed = True
            elif identity.get("would_include_in_on") and entry.get("row_id") not in point_row_ids:
                identity["would_include_in_on"] = False
                identity["exclusion_reason"] = "invalid_price"
                changed = True
            if changed and entry.get("row_id") not in excluded_ids and entry.get("row_id") in point_candidates:
                excluded_identity_points.append(point_candidates[entry["row_id"]])
        selected_payload = product_identity_payloads(db, [selected_product.id], mode=mode, include_aliases=True).get(selected_product.id) if selected_product else {}
        identity = {
            **reliability_summary(identity_entries, mode=mode),
            "product_id": selected_product.id if selected_product else None,
            "product_uuid": selected_product.uuid if selected_product else (next(iter(reliable_uuids)) if len(reliable_uuids) == 1 else None),
            "canonical_name": selected_product.nome_canonico if selected_product else summary.get("product"),
            "identity_state": selected_product.identity_state if selected_product else None,
            "aliases": selected_payload.get("aliases", []),
            "supplier_codes": selected_payload.get("supplier_codes", []),
            "open_review_cases": selected_payload.get("open_review_cases", 0),
            "comparison_unit": dominant_unit,
            "source": "local" if cache_points == 0 else "local+cache",
        }
    else:
        identity = {**identity_mode_semantics(mode), "applied": False}
    return {
        "query": query,
        "summary": summary,
        "suppliers": supplier_blocks,
        "dates": dates,
        "units": sorted(unit_counts),
        "identity": identity,
        "identity_matches": _identity_candidate_matches(db, identity_candidates, mode) if mode != "off" else [],
        "excluded_identity_points": excluded_identity_points,
        "comparison_note": (
            "Modalità identità attiva: confronto solo su abbinamenti confermati/automatici affidabili e stessa unità; suggeriti, ignoti e unità incompatibili sono esclusi e dichiarati."
            if mode == "on" else
            "Anteprima identità: numeri legacy invariati; esclusioni dichiarate sono quelle previste in modalità attiva."
            if mode == "shadow" else
            "I confronti tra fornitori usano solo prezzi con la stessa unità normalizzata."
        ),
        "sources": {"local": local_points, "cache": cache_points, "suppliers": len(supplier_blocks), "cache_complete": _cache_complete(db), "cache_error": cache_error},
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
            key = ("product", identity.get("product_uuid")) if identity.get("mode") == "on" and identity.get("reliable") and identity.get("product_uuid") else (info["flavor"], info["content_label"])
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
        matches.append({
            "canonical_name": identity.get("canonical_name") or ordered[0],
            "canonical_names": ordered,
            "brand": None,
            "purchases": len(points),
            "avg_price": round(sum(p["price"] for p in points) / len(points), 4),
            "recognition": None,
            "product_id": identity.get("product_id"),
            "product_uuid": identity.get("product_uuid"),
            "identity": identity or None,
            **info,
        })
    return matches


# --- Costruzione del report da righe già raccolte (usata dai percorsi «centrale») -----------------------

def _point(entry: dict, previous: float | None) -> dict:
    price = float(entry["price"])
    delta = None if previous is None else round(price - previous, 4)
    return {
        "date": str(entry.get("date") or "")[:10],
        "price": round(price, 4),
        "quantity": entry.get("quantity"),
        "delta": delta,
        "delta_pct": None if previous in (None, 0) else round(delta / previous * 100, 2),
        "trend": "initial" if previous is None else ("up" if delta > 0 else "down" if delta < 0 else "same"),
        "unit": entry["unit"],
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
    ordered = sorted((e for e in entries if e.get("price") is not None and float(e["price"]) > 0), key=lambda e: (str(e.get("date") or ""), str(e.get("supplier") or "")))
    grouped: dict[tuple[str, str], list[dict]] = {}
    for entry in ordered:
        points = grouped.setdefault((str(entry.get("supplier") or "Fornitore"), entry["unit"]), [])
        points.append(_point(entry, points[-1]["price"] if points else None))
    if not grouped:
        return None
    blocks = []
    for (supplier, unit), points in grouped.items():
        prices = [p["price"] for p in points]
        best = min(points, key=lambda p: p["price"])
        blocks.append({
            "supplier_id": supplier, "supplier": supplier, "unit": unit, "manufacturer": manufacturer,
            "initial_price": prices[0], "initial_date": points[0]["date"],
            "average_price": round(sum(prices) / len(prices), 4),
            "best_price": best["price"], "best_date": best["date"],
            "latest_price": prices[-1], "latest_date": points[-1]["date"],
            "observations": len(points), "points": points,
        })
    unit_counts: dict[str, int] = defaultdict(int)
    for block in blocks:
        unit_counts[block["unit"]] += block["observations"]
    dominant_unit = max(unit_counts, key=unit_counts.get)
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
        "units": sorted(unit_counts),
        "identity": identity,
        "comparison_note": note,
    }
