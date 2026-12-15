import asyncio
import hashlib
import logging
from collections import Counter, defaultdict
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..database import get_db
from ..models import Hotel, Invoice, InvoiceMeta
from ..central_service import central_invoice_search, central_product_detail, central_product_page
import json

from ..models import AppSetting
from ..normalization import fill_normalized_price, normalize_text
from ..product_recognition import annotate as annotate_recognition, collapse_to_product, set_user_groups
from ..product_variants import annotate_variants, sort_variants, variant_info
from ..product_taxonomy import is_catalog_product, is_family_match, is_product_search_match, merge_product_catalog, search_terms
from ..product_identity import get_product_identity_mode, identity_write_lock
from ..product_identity_import import import_legacy_product_identity
from ..product_identity_integration import (
    cap_excluded_points,
    config_for_product_or_row,
    finite_float,
    identity_mode_semantics,
    occurrence_key,
    reliability_summary,
    resolve_product_reference,
    sanitize_canonical_names,
    selector_totals,
    stable_product_configs,
    validate_central_identity_contract,
)
from ..report_service import historical_product_report, local_variant_matches, report_from_entries

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/eye", tags=["Eye Supremo reports"])

def _with_variants(items):
    """Aggiunge gusto/grammatura e ordina le varianti di una famiglia (marmellate per gusto e peso)."""
    return sort_variants(annotate_variants(items))



def _entry_spend(entry: dict) -> float:
    for key in ("spend_eur", "line_total", "totale_riga", "row_total"):
        if entry.get(key) is not None:
            value = finite_float(entry.get(key))
            return value if value is not None else 0.0
    return (finite_float(entry.get("quantity")) or 0) * (
        finite_float(entry.get("unit_price")) or finite_float(entry.get("price")) or 0
    )


def _entry_price(entry: dict) -> float | None:
    for key in ("price", "normalized_price", "unit_price"):
        if entry.get(key) is not None:
            value = finite_float(entry.get(key))
            return value if value is not None and value > 0 else None
    return None

def _central_identity_for_entry(db: Session, entry: dict, mode: str) -> dict:
    """Identità centrale da contratto validato, coerente shadow/on.

    Contratto ``on`` affidabile: economico in ``on``, preview in ``shadow``.
    Contratto ``shadow`` would-be confirmed/auto_high: preview in
    ``shadow``, mai economico in ``on``. Suggested would-be resta escluso.
    """
    validated = validate_central_identity_contract(entry.get("product_identity"))
    verified = bool(validated["reliable"])
    would_include = bool(
        verified
        or (
            mode == "shadow"
            and validated.get("would_be_reliable")
            and validated.get("state") in {"confirmed", "auto_high"}
        )
    )
    return {
        **identity_mode_semantics(mode),
        **validated,
        "reliable": verified if mode == "on" else False,
        "would_be_reliable": bool(verified or validated.get("would_be_reliable")),
        "would_include_in_on": would_include,
        "exclusion_reason": None if would_include else (
            validated.get("exclusion_reason") or "central_identity_unverified"
        ),
        "source": "central",
    }


def _central_report_identity(
    db: Session,
    rows: list[dict],
    *,
    product_name: str | None = None,
    decisions: list[tuple[dict, bool, str | None]] | None = None,
) -> dict:
    """Identità centrale calcolata sulle decisioni finali.

    ``decisions`` è (entry, included, reason) dopo selettore UUID, filtro
    unità e prezzo valido: i totali non contano più righe poi escluse.
    """
    mode = get_product_identity_mode(db)
    if mode == "off":
        return {**identity_mode_semantics(mode), "applied": False, "source": "central_name"}
    entries = []
    validated_uuids = set()
    included_uuids = set()
    if decisions is None:
        # Compatibilità chiamate semplici: applica gli stessi gate di base.
        prepared = []
        for row in rows:
            identity = _central_identity_for_entry(db, row, mode)
            prepared.append((row, identity))
            if identity.get("would_include_in_on"):
                uuid_value = identity.get("product_uuid") or identity.get("candidate_product_uuid")
                if uuid_value:
                    validated_uuids.add(uuid_value)
        decisions = []
        for row, identity in prepared:
            included = bool(
                identity.get("would_include_in_on")
                and _entry_price(row) is not None
                and len(validated_uuids) <= 1
            )
            if included:
                reason = None
            elif identity.get("would_include_in_on") and _entry_price(row) is None:
                reason = "invalid_price"
            elif identity.get("would_include_in_on") and len(validated_uuids) > 1:
                reason = "identity_multiple_candidates"
            else:
                reason = identity.get("exclusion_reason") or "central_identity_unverified"
            decisions.append((row, included, reason))
    for row, included, reason in decisions:
        identity = row.get("identity") if isinstance(row.get("identity"), dict) else _central_identity_for_entry(db, row, mode)
        identity = dict(identity)
        uuid_value = identity.get("product_uuid") or identity.get("candidate_product_uuid")
        if identity.get("would_include_in_on") and uuid_value:
            validated_uuids.add(uuid_value)
        if included and uuid_value:
            included_uuids.add(uuid_value)
        identity["would_include_in_on"] = bool(included)
        identity["exclusion_reason"] = None if included else reason
        if mode == "on" and not included:
            identity["reliable"] = False
        entries.append({"spend_eur": _entry_spend(row), "identity": identity})
    label = "identity_multiple_candidates" if len(validated_uuids) > 1 else None
    result = {
        **reliability_summary(entries, mode=mode),
        "source": "central_name",
        "fallback": "canonical_name",
        "product_id": None,
        "product_uuid": next(iter(included_uuids)) if len(included_uuids) == 1 else None,
        "canonical_name": product_name,
        "identity_state": None,
        "validated_product_uuids": sorted(validated_uuids),
    }
    if label:
        result["exclusion_reason"] = label
        result["label"] = label
    return result


def _central_entries_for_mode(db: Session, entries: list[dict], *, product_name: str | None = None):
    """Gate centrale: prima UUID, poi unità; prezzo null/0 escluso dichiarato.

    Restituisce (entries_incluse, identity, matches, excluded_points).
    In off/shadow le entries economiche restano legacy (prezzo valido) e
    identity è preview calcolata dopo gli stessi gate dichiarati.
    """
    mode = get_product_identity_mode(db)
    prepared: list[dict] = []
    for entry in entries:
        identity = _central_identity_for_entry(db, entry, mode) if mode != "off" else None
        prepared.append({
            **entry,
            "identity": identity,
            "_price": _entry_price(entry),
            "_spend": _entry_spend(entry),
            "_unit": str(entry.get("unit") or "pz").lower(),
            "_uuid": (
                (identity or {}).get("product_uuid") or (identity or {}).get("candidate_product_uuid")
                if identity and identity.get("would_include_in_on")
                else None
            ),
        })

    def excluded_point(item: dict, reason: str) -> dict:
        identity = dict(item.get("identity") or {})
        identity["would_include_in_on"] = False
        identity["exclusion_reason"] = reason
        if mode == "on":
            identity["reliable"] = False
        if reason == "identity_multiple_candidates":
            identity["label"] = reason
        return {
            "row_id": item.get("row_id"), "invoice_id": item.get("invoice_id"),
            "invoice": item.get("invoice"), "date": item.get("date"),
            "supplier": item.get("supplier"), "description": item.get("description"),
            "price": item.get("_price"), "unit": item.get("_unit"),
            "spend_eur": finite_float(item.get("_spend")) or 0, "identity": identity,
            "source": "central",
        }

    valid = [item for item in prepared if item["_price"] is not None]
    verified_valid = [item for item in valid if item["_uuid"]]
    # Multiplicità identità anche se un UUID ha solo prezzo 0/invalido:
    # il selettore dichiara ambiguità, le righe prezzo0 restano
    # invalid_price e non entrano nei totali selettore.
    uuids = sorted({item["_uuid"] for item in prepared if item["_uuid"]})
    matches: list[dict] = []
    decisions: list[tuple[dict, bool, str | None]] = []
    excluded: list[dict] = []

    if len(uuids) > 1:
        for uuid_value in uuids:
            for unit_value in sorted({item["_unit"] for item in verified_valid if item["_uuid"] == uuid_value}):
                values = [
                    item for item in verified_valid
                    if item["_uuid"] == uuid_value and item["_unit"] == unit_value
                ]
                identity = dict(values[0]["identity"] or {})
                identity["exclusion_reason"] = "identity_multiple_candidates"
                identity["label"] = "identity_multiple_candidates"
                name = identity.get("canonical_name") or identity.get("candidate_canonical_name") or product_name or uuid_value
                totals = selector_totals([
                    {"price": item["_price"], "spend_eur": item["_spend"]} for item in values
                ])
                if not totals["purchases"] or totals["avg_price"] is None:
                    continue
                matches.append({
                    "canonical_name": name, "canonical_names": [name],
                    **totals,
                    "unit": unit_value, "price_unit": unit_value, "units": [unit_value],
                    "unit_label": unit_value,
                    "product_uuid": uuid_value, "identity": identity,
                    "exclusion_reason": "identity_multiple_candidates",
                    "label": "identity_multiple_candidates",
                    "occurrences": [
                        {"key": list(occurrence_key(item)), "price": item["_price"],
                         "spend_eur": finite_float(item["_spend"]) or 0}
                        for item in values
                    ],
                })
        for item in prepared:
            if item["_uuid"] and item["_price"] is not None:
                reason = "identity_multiple_candidates"
            elif item["_uuid"]:
                reason = "invalid_price"
            elif mode == "off":
                reason = "invalid_price" if item["_price"] is None else "identity_multiple_candidates"
            else:
                reason = (item.get("identity") or {}).get("exclusion_reason") or "central_identity_unverified"
            decisions.append((item, False, reason))
            excluded.append(excluded_point(item, reason))
        identity = _central_report_identity(db, prepared, product_name=product_name, decisions=decisions)
        included = valid if mode != "on" else []
        # In shadow/off il selettore è solo preview: le entries legacy restano,
        # ma matches/label dichiarano la molteplicità. In on summary null.
        return included, identity, matches, excluded

    selected_uuid = uuids[0] if uuids else None
    pool = verified_valid if mode == "on" else valid
    if not pool:
        for item in prepared:
            if item["_uuid"] and item["_price"] is None:
                reason = "invalid_price"
            elif mode == "off":
                reason = "invalid_price"
            else:
                reason = (item.get("identity") or {}).get("exclusion_reason") or "central_identity_unverified"
            decisions.append((item, False, reason))
            excluded.append(excluded_point(item, reason))
        identity = _central_report_identity(db, prepared, product_name=product_name, decisions=decisions)
        return [], identity, [], excluded

    unit_counts: dict[str, int] = defaultdict(int)
    # Unità dominante preview/economica: in shadow sul pool verificato se
    # esiste, altrimenti legacy; in on solo verificato.
    unit_pool = verified_valid if verified_valid else valid
    for item in unit_pool:
        unit_counts[item["_unit"]] += 1
    dominant = max(unit_counts, key=unit_counts.get)

    included: list[dict] = []
    for item in prepared:
        if mode == "on":
            is_included = bool(item["_uuid"] == selected_uuid and item["_price"] is not None and item["_unit"] == dominant)
            if is_included:
                reason = None
            elif item["_uuid"] and item["_price"] is None:
                reason = "invalid_price"
            elif item["_uuid"]:
                reason = "unit_incompatible"
            else:
                reason = (item.get("identity") or {}).get("exclusion_reason") or "central_identity_unverified"
        elif mode == "shadow":
            is_included = bool(
                item["_uuid"] == selected_uuid
                and selected_uuid is not None
                and item["_price"] is not None
                and item["_unit"] == dominant
            )
            if is_included:
                reason = None
            elif item["_uuid"] and item["_price"] is None:
                reason = "invalid_price"
            elif item["_uuid"]:
                reason = "unit_incompatible"
            else:
                reason = (item.get("identity") or {}).get("exclusion_reason") or "central_identity_unverified"
        else:
            is_included = item["_price"] is not None
            reason = None if is_included else "invalid_price"
        decisions.append((item, is_included, reason))
        if isinstance(item.get("identity"), dict):
            item["identity"] = {
                **item["identity"],
                "would_include_in_on": bool(is_included),
                "exclusion_reason": None if is_included else reason,
            }
        if mode == "on":
            if is_included:
                included.append(item)
            else:
                excluded.append(excluded_point(item, reason or "central_identity_unverified"))
        elif mode == "shadow":
            if item["_price"] is not None:
                included.append(item)
            if not is_included:
                excluded.append(excluded_point(item, reason or "identity_unknown"))
        else:
            if is_included:
                included.append(item)
            else:
                excluded.append(excluded_point(item, reason or "invalid_price"))
    identity = _central_report_identity(db, prepared, product_name=product_name, decisions=decisions)
    return included, identity, [], excluded


def _validated_catalog_identity(item: dict) -> tuple[str | None, dict | None]:
    """UUID catalogo solo da contratto validato; bogus/archived non è riferimento."""
    identity = item.get("identity") if isinstance(item.get("identity"), dict) else {}
    contract = identity.get("contract") if isinstance(identity.get("contract"), dict) else None
    if contract is None and isinstance(item.get("product_identity"), dict):
        contract = item["product_identity"]
    if contract is None and identity.get("contract_version"):
        contract = identity
    validated = validate_central_identity_contract(contract) if contract else None
    if validated and validated["reliable"]:
        declared = item.get("product_uuid") or identity.get("product_uuid")
        if declared is None or declared == validated["product_uuid"]:
            return validated["product_uuid"], {**identity, **validated}
    if identity:
        sanitized = dict(identity)
        sanitized["product_uuid"] = None
        sanitized["reliable"] = False
        if sanitized.get("product_status") == "archived":
            sanitized["state"] = "archived"
            sanitized["exclusion_reason"] = "identity_archived"
        elif not sanitized.get("exclusion_reason"):
            sanitized["exclusion_reason"] = "central_identity_unverified"
        return None, sanitized
    return None, None


@router.get("/reports/history-product")
async def history_product(
    q: str = Query(min_length=1, max_length=180),
    product_uuid: str | None = Query(default=None, max_length=64),
    product_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
):
    if not isinstance(product_uuid, str) or not product_uuid.strip():
        product_uuid = None
    if isinstance(product_id, bool) or not isinstance(product_id, int):
        product_id = None
    result = historical_product_report(db, q, product_uuid=product_uuid, product_id=product_id)
    # Family searches must pass through the same semantic guards for both the
    # local database and the central catalogue. Otherwise an old local broad
    # match could reintroduce ``lampada`` when the user asked for ``lampadine``.
    normalized_query = q.strip().lower()
    mode = get_product_identity_mode(db)
    if mode == "on" and (product_uuid or product_id):
        # Explicit terminale solo in on: bogus non viene sostituito per nome.
        # In off/shadow è ignorato e segue il fallback legacy/centrale.
        return result
    if mode == "on" and len(result.get("identity_matches") or []) > 1:
        return {**result, "summary": None, "suppliers": [], "dates": [], "matches": sort_variants(result["identity_matches"], name_key="canonical_name")}
    if mode == "on" and result.get("summary"):
        variants = local_variant_matches(result)
        if variants:
            return {**result, "summary": None, "suppliers": [], "dates": [], "matches": sort_variants(variants, name_key="canonical_name")}
        return result
    if result.get("summary") and normalized_query not in {"lampadine", "a4", "carta a4", "acqua"}:
        # Gusti o formati diversi non vanno mescolati in un solo storico: prima si sceglie la variante.
        variants = local_variant_matches(result)
        if variants:
            return {**result, "summary": None, "suppliers": [], "dates": [], "matches": sort_variants(variants, name_key="canonical_name")}
        return result
    if mode == "on" and (result.get("identity_matches") or result.get("excluded_identity_points")):
        # Identità locale risolta ma nessuna riga affidabile: dichiaralo,
        # senza sostituire silenziosamente il confronto con righe centrali
        # per nome non verificate.
        if len(result.get("identity_matches") or []) > 1:
            return {**result, "matches": sort_variants(result["identity_matches"], name_key="canonical_name")}
        return result
    if q.strip().lower() in {"a4", "carta a4"}:
        search_queries = [q]
        responses = await asyncio.gather(*(central_invoice_search(term, 500) for term in search_queries))
        merged_matches = {}
        for response in responses:
            occurrences: Counter = Counter()
            for item in response.get("items", []):
                identity = (
                    item.get("invoice_number"), item.get("invoice_date"),
                    item.get("supplier_name"), item.get("original_description"),
                    item.get("quantity"), item.get("unit_price"),
                    item.get("line_total"), item.get("supplier_code"),
                )
                occurrence = occurrences[identity]
                occurrences[identity] += 1
                merged_matches.setdefault((identity, occurrence), item)
        matches = {"items": list(merged_matches.values())}
        entries = []
        for row in matches.get("items", []):
            if not is_family_match(row.get("original_description") or row.get("normalized_description") or "", q):
                continue
            if row.get("analysis_status") not in (None, "product"):
                continue
            price = row.get("unit_price")
            try:
                price_value = finite_float(price)
            except (TypeError, ValueError):
                price_value = None
            spend = row.get("line_total") if row.get("line_total") is not None else row.get("totale_riga")
            if spend is None:
                spend = (finite_float(row.get("quantity")) or 0) * (finite_float(price_value) or 0)
            entries.append({"supplier": str(row.get("supplier_name") or "Fornitore"), "unit": str(row.get("normalized_unit") or row.get("original_unit") or "unità").lower(), "date": row.get("invoice_date"), "price": price_value, "quantity": row.get("quantity"), "invoice": row.get("invoice_number"), "invoice_id": row.get("source_hash") or row.get("invoice_id"), "row_id": row.get("id"), "description": row.get("original_description") or q, "spend_eur": spend, "product_identity": row.get("product_identity")})
        note = "Confronto famiglia A4: in modalità identità attiva entrano solo righe con contratto validato e unico UUID; le altre sono escluse e dichiarate." if mode == "on" else "Confronto famiglia A4: sono incluse le righe prodotto A4 di tutti i fornitori."
        included, identity, matches, excluded = _central_entries_for_mode(db, entries, product_name=q.strip())
        capped_excluded, excluded_meta = cap_excluded_points(excluded)
        if not included:
            return {**result, "summary": None, "suppliers": [], "dates": [], "identity": identity, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}
        family_report = report_from_entries(q, included, product=q.strip().upper(), manufacturers=[], note=note, identity=identity)
        if family_report:
            return {**family_report, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}
        return {**result, "summary": None, "suppliers": [], "dates": [], "identity": identity, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}
    # Local-first installations may have no Invoice rows while the shared
    # catalogue is already populated. Adapt the central product detail to the
    # same report contract used by the Excel-inspired UI.
    report_terms = list(search_terms(q))
    if len(q.split()) > 1:
        report_terms.append(q.split()[0])
    pages = [await central_product_page(term, 2000) for term in dict.fromkeys(report_terms)]
    _failed_pages = [
        page for page in pages
        if isinstance(page, dict) and (page.get("fetch_failed") or (page.get("enabled") and page.get("message")))
    ]
    central_catalog = {
        "fetch_partial": bool(_failed_pages and len(_failed_pages) < len(pages)),
        "fetch_failed": bool(pages and len(_failed_pages) == len(pages)),
        "fetch_failed_terms": len(_failed_pages),
        "terms": len(pages),
        "central_total": None,
        "central_total_basis": "term_failed_total_unknown" if _failed_pages else "not_merged_pool",
        "message": (
            "Catalogo centrale parziale: alcuni termini non hanno risposto, totale centrale ignoto"
            if _failed_pages and len(_failed_pages) < len(pages)
            else str(_failed_pages[0].get("message") or "Catalogo centrale non disponibile")
            if _failed_pages else None
        ),
        "truncated": bool(_failed_pages),
        "has_more_unknown": bool(_failed_pages),
    }
    if _failed_pages:
        result = {**result, "central_catalog": central_catalog}
    merged = {}
    for page_item in pages:
        occurrence: dict[tuple, int] = {}
        for item in page_item.get("items", []):
            if item.get("nome_canonico") and is_catalog_product(item["nome_canonico"]) and is_product_search_match(item["nome_canonico"], q):
                validated_uuid, _identity = _validated_catalog_identity(item)
                if validated_uuid:
                    key = ("uuid", validated_uuid)
                else:
                    # Omonimi centrali senza UUID: distinti per fingerprint
                    # + occorrenza, mai fusi per solo nome.
                    fingerprint = json.dumps(
                        {field: item.get(field) for field in (
                            "nome_canonico", "marca", "gusto", "categoria", "unita_base",
                            "contenuto_quantita", "contenuto_unita", "codice",
                        )},
                        ensure_ascii=False, sort_keys=True, default=str,
                    )
                    base = ("fingerprint", fingerprint)
                    index = occurrence.get(base, 0)
                    occurrence[base] = index + 1
                    key = (*base, index)
                    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()
                    item = {**item, "catalog_key": f"fingerprint:{digest}#{index}" if index else f"fingerprint:{digest}"}
                existing = merged.get(key)
                if existing is None:
                    merged[key] = item
                else:
                    existing["canonical_names"] = sanitize_canonical_names(
                        [
                            *sanitize_canonical_names(existing.get("canonical_names")),
                            *sanitize_canonical_names(item.get("canonical_names")),
                        ],
                        existing.get("nome_canonico") or item.get("nome_canonico"),
                    )
    # The historical report has its own variant picker. Keep it aligned with
    # the product catalogue: equivalent descriptions with the same content
    # must appear as one product, while the source names remain available for
    # the detail/history lookup.
    page = {"items": _with_variants(annotate_recognition(collapse_to_product(merge_product_catalog(list(merged.values()), collapse_family="acqua" if q.strip().lower() == "acqua" else None), q)))}
    product = next((x for x in page["items"] if x.get("nome_canonico")), None)
    if not product:
        # Il catalogo centrale può essere vuoto/non aggiornato mentre le righe
        # delle fatture sono già disponibili nella vista di ricerca centrale.
        # In quel caso non lasciare il report vuoto: usa le righe reali,
        # mantenendo il filtro prodotto per evitare fornitori o descrizioni
        # casualmente simili.
        remote = await central_invoice_search(q, 500)
        if remote.get("fetch_partial") or remote.get("fetch_failed"):
            result = {**result, "central_catalog": {
                **central_catalog,
                "fetch_partial": bool(remote.get("fetch_partial")),
                "fetch_failed": bool(remote.get("fetch_failed")),
                "message": remote.get("message"),
                "truncated": True,
                "has_more_unknown": True,
            }}
        rows = []
        for item in remote.get("items", []):
            description = str(item.get("original_description") or item.get("normalized_description") or "").strip()
            if not description or not is_product_search_match(description, q):
                continue
            if item.get("analysis_status") not in (None, "product"):
                continue
            raw_price = item.get("normalized_price") if item.get("normalized_price") is not None else item.get("unit_price")
            price_value = finite_float(raw_price)
            rows.append({**item, "description": description, "price": price_value})
        if not rows:
            return result
        variants = defaultdict(list)
        for row in rows:
            variants[(normalize_text(row["description"]), str(row.get("normalized_unit") or row.get("original_unit") or "pz").lower())].append(row)
        if len(variants) > 1:
            return {
                **result,
                "matches": [
                    {"canonical_name": values[0]["description"], "canonical_names": [values[0]["description"]], **selector_totals([{"price": x.get("price"), "spend_eur": _entry_spend(x)} for x in values]), "unit": str(values[0].get("normalized_unit") or values[0].get("original_unit") or "pz").lower(), "price_unit": str(values[0].get("normalized_unit") or values[0].get("original_unit") or "pz").lower(), "units": [str(values[0].get("normalized_unit") or values[0].get("original_unit") or "pz").lower()], **variant_info(values[0]["description"])}
                    for values in sorted(variants.values(), key=lambda values: values[0]["description"].lower())
                ],
            }
        product_name = next(iter(variants.values()))[0]["description"]
        pieces, configured_unit = _normalization_config(db, [product_name])
        entries = []
        for row in rows:
            unit = str(row.get("normalized_unit") or row.get("original_unit") or "unità").lower()
            price = row["price"]
            if pieces and row.get("unit_price"):
                price = (finite_float(row.get("unit_price")) or 0) / pieces
                unit = configured_unit
            entries.append({"supplier": str(row.get("supplier_name") or "Fornitore"), "unit": unit, "date": row.get("invoice_date"), "price": price, "quantity": row.get("quantity"), "invoice": row.get("invoice_number"), "invoice_id": row.get("source_hash") or row.get("id"), "row_id": row.get("id"), "description": product_name, "spend_eur": row.get("line_total") if row.get("line_total") is not None else (row.get("totale_riga") if row.get("totale_riga") is not None else (finite_float(row.get("quantity")) or 0) * (finite_float(row.get("unit_price")) or finite_float(price) or 0)), "product_identity": row.get("product_identity")})
        included, identity, matches, excluded = _central_entries_for_mode(db, entries, product_name=product_name)
        capped_excluded, excluded_meta = cap_excluded_points(excluded)
        if not included:
            return {**result, "summary": None, "suppliers": [], "dates": [], "identity": identity, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}
        built = report_from_entries(q, included, product=product_name, manufacturers=[], note="Storico centrale: in modalità identità attiva solo contratti validati e unico UUID.", identity=identity)
        if built:
            return {**built, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta, **({"central_catalog": result["central_catalog"]} if "central_catalog" in result else {})}
        return {**result, "summary": None, "suppliers": [], "dates": [], "identity": identity, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}
    matches = []
    for x in page.get("items", []):
        if not x.get("nome_canonico"):
            continue
        validated_uuid, catalog_identity = _validated_catalog_identity(x)
        unverified_stats = mode == "on" and not validated_uuid
        matches.append({
            "canonical_name": x.get("nome_canonico"),
            "canonical_names": sanitize_canonical_names(
                x.get("canonical_names"), x.get("nome_canonico")
            ),
            "brand": x.get("marca"),
            "catalog_key": x.get("catalog_key") or (f"uuid:{validated_uuid}" if validated_uuid else None),
            "unit": x.get("price_unit") or x.get("unita_base"),
            "price_unit": x.get("price_unit") or x.get("unita_base"),
            "purchases": None if unverified_stats else x.get("purchases"),
            "observations": None if unverified_stats else x.get("purchases"),
            "avg_price": None if unverified_stats else x.get("avg_price"),
            "total_spend_eur": None if unverified_stats else x.get("total_spend_eur"),
            "absolute_spend_eur": None if unverified_stats else x.get("absolute_spend_eur"),
            "purchases_unverified": x.get("purchases") if unverified_stats else None,
            "avg_price_unverified": x.get("avg_price") if unverified_stats else None,
            "stats_source": "central_unverified_excluded" if unverified_stats else "central",
            "recognition": x.get("recognition"),
            "identity": catalog_identity or _central_report_identity(db, [], product_name=x.get("nome_canonico")),
            "product_uuid": validated_uuid,
        })
    matches = sort_variants(annotate_variants(matches, name_key="canonical_name"), name_key="canonical_name")
    # A one-word family search (for example "acqua") is intentionally not
    # collapsed into the first catalogue row: let the user choose the exact
    # product variant so older purchases cannot hide newer ones.
    if len(matches) > 1 and len(q.split()) == 1:
        return {**result, "matches": matches}
    detail_names = sanitize_canonical_names(
        product.get("canonical_names"), product["nome_canonico"]
    )
    details = await asyncio.gather(*(central_product_detail(name) for name in detail_names))
    history = []
    seen_history: set = set()
    for detail_name, detail in zip(detail_names, details):
        occurrences: Counter = Counter()
        for row in detail.get("history", []):
            identity = (row.get("invoice_number"), row.get("invoice_date"), row.get("supplier_name"), row.get("unit_price"), row.get("normalized_price"), row.get("line_total"), row.get("quantity"))
            occurrence = occurrences[identity]
            occurrences[identity] += 1
            if (identity, occurrence) in seen_history:
                continue
            seen_history.add((identity, occurrence))
            # Lo storico centrale non porta la descrizione né il prezzo normalizzato: il nome canonico di
            # questa riga contiene il formato (es. «CL.20 X 24»), quindi €/kg, €/l o €/pz si calcolano qui.
            fill_normalized_price(row, description=detail_name)
            history.append(row)
    if not history:
        return result
    pieces = _pieces_per_pack(db, [product["nome_canonico"], *detail_names])
    entries = []
    for row in history:
        unit = str(row.get("normalized_unit") or row.get("original_unit") or "unità").lower()
        price = row.get("normalized_price") if row.get("normalized_price") is not None else row.get("unit_price")
        if pieces and row.get("unit_price"):
            # Pezzi per confezione indicati a mano: normalizza solo il prezzo;
            # la quantità resta quella riportata in fattura.
            price = (finite_float(row.get("unit_price")) or 0) / pieces
            unit = "pz"
        entries.append({"supplier": str(row.get("supplier_name") or "Fornitore"), "unit": unit, "date": row.get("invoice_date"), "price": price, "quantity": row.get("quantity"), "invoice": row.get("invoice_number"), "invoice_id": row.get("source_hash") or row.get("invoice_id"), "row_id": row.get("id"), "description": product["nome_canonico"], "spend_eur": row.get("line_total") if row.get("line_total") is not None else (row.get("totale_riga") if row.get("totale_riga") is not None else (finite_float(row.get("quantity")) or 0) * (finite_float(row.get("unit_price")) or finite_float(price) or 0)), "product_identity": row.get("product_identity")})
    included, identity, matches, excluded = _central_entries_for_mode(db, entries, product_name=product["nome_canonico"])
    capped_excluded, excluded_meta = cap_excluded_points(excluded)
    if not included:
        return {**result, "summary": None, "suppliers": [], "dates": [], "identity": identity, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}
    built = report_from_entries(q, included, product=product["nome_canonico"], manufacturer=product.get("marca"), note="Fallback centrale: in modalità identità attiva solo contratti validati e unico UUID; confronti solo stessa unità.", identity=identity)
    if built:
        return {**built, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta, **({"central_catalog": result["central_catalog"]} if "central_catalog" in result else {})}
    return {**result, "summary": None, "suppliers": [], "dates": [], "identity": identity, "matches": matches, "identity_matches": matches, "excluded_identity_points": capped_excluded, **excluded_meta}



def _product_configs(db: Session) -> dict:
    return stable_product_configs(db, include_stable=(get_product_identity_mode(db) == "on"))


def _normalization_config(db: Session, names: list[str]) -> tuple[float | None, str]:
    """Pezzi/unità da configurazione stabile per prodotto, poi fallback nome.

    In ``on`` nome ambiguo (omonimi, alias globale in conflitto o nomi
    che risolvono a prodotti diversi) non ricade sulla config per nome:
    solo prodotto risolto univoco + chiave stabile/nome pulito. In
    off/shadow resta il fallback legacy per nome.
    """
    configs = _product_configs(db)
    mode = get_product_identity_mode(db)
    clean_names = sanitize_canonical_names(names)
    if mode == "on":
        resolved = {}
        for name in clean_names:
            product = resolve_product_reference(db, source_name=name)
            if product is not None:
                resolved[product.id] = product
        if len(resolved) != 1:
            return None, "pz"
        product = next(iter(resolved.values()))
        for name in clean_names:
            # Nome che non risolve a questo prodotto (ambiguo/conflitto/
            # altro) non viene usato come chiave descrizione.
            named = resolve_product_reference(db, source_name=name)
            if named is None or named.id != product.id:
                continue
            config = config_for_product_or_row(
                db, configs, product=product, description=name, allow_stable=True
            )
            value = finite_float(config.get("pieces_per_pack")) if isinstance(config, dict) else None
            if value and value > 0:
                return value, str(config.get("normalization_unit") or "pz")
        return None, "pz"
    for name in clean_names:
        product = resolve_product_reference(db, source_name=name)
        config = config_for_product_or_row(
            db, configs, product=product, description=name, allow_stable=False
        )
        value = finite_float(config.get("pieces_per_pack")) if isinstance(config, dict) else None
        if value and value > 0:
            return value, str(config.get("normalization_unit") or "pz")
    return None, "pz"


def _pieces_per_pack(db: Session, names: list[str]) -> float | None:
    return _normalization_config(db, names)[0]


def _load_groups(db: Session) -> list[list[str]]:
    row = db.get(AppSetting, "product_groups")
    try:
        return json.loads(row.value) if row else []
    except Exception:  # noqa: BLE001
        return []


def _save_groups(db: Session, groups: list[list[str]]) -> list[list[str]]:
    # JSON, cache in memoria e dual-write identità restano nella stessa
    # sezione critica del rebuild matcher/decisioni/modalità.
    with identity_write_lock(db, expire=True):
        groups = [g for g in groups if len(g) >= 2]
        row = db.get(AppSetting, "product_groups")
        if row:
            row.value = json.dumps(groups, ensure_ascii=False)
        else:
            db.add(AppSetting(key="product_groups", value=json.dumps(groups, ensure_ascii=False)))
        db.commit()
        set_user_groups(groups)
        try:
            import_legacy_product_identity(db)
        except Exception:  # noqa: BLE001 - il JSON resta la fonte compatibile
            db.rollback()
            log.exception("Dual-write identità prodotto per product_groups non riuscito")
        return groups


@router.get("/product-groups")
def product_groups(db: Session = Depends(get_db)):
    # Anche il refresh cache da GET è serializzato: una lettura stale non
    # deve rimettere in cache gruppi precedenti a un salvataggio concorrente.
    with identity_write_lock(db, expire=True):
        groups = _load_groups(db)
        set_user_groups(groups)
        return groups


@router.post("/product-groups")
def merge_product_names(payload: dict, db: Session = Depends(get_db)):
    """Conferma che questi nomi sono lo stesso prodotto (si uniscono ai gruppi già esistenti)."""
    names = [normalize_text(str(n)) for n in payload.get("names", []) if str(n).strip()]
    names = list(dict.fromkeys(names))
    if len(names) < 2:
        raise HTTPException(400, "Servono almeno due nomi")
    with identity_write_lock(db, expire=True):
        groups = _load_groups(db)
        joined = set(names)
        rest = []
        for g in groups:
            if joined & set(g):
                joined |= set(g)
            else:
                rest.append(g)
        return _save_groups(db, [*rest, sorted(joined)])


@router.delete("/product-groups")
def split_product_name(name: str = Query(min_length=1), db: Session = Depends(get_db)):
    """Toglie un nome dal suo gruppo (separa di nuovo)."""
    key = normalize_text(name)
    with identity_write_lock(db, expire=True):
        groups = [[n for n in g if n != key] for g in _load_groups(db)]
        return _save_groups(db, groups)


@router.get("/invoice-destinations")
def invoice_destinations(limit: int = Query(250, ge=1, le=1000), db: Session = Depends(get_db)):
    items = db.scalars(
        select(Invoice)
        .options(selectinload(Invoice.supplier), selectinload(Invoice.meta).selectinload(InvoiceMeta.hotel))
        .order_by(Invoice.data.desc(), Invoice.id.desc())
        .limit(limit)
    ).all()
    return [
        {
            "id": inv.id,
            "number": inv.numero,
            "date": inv.data.isoformat(),
            "supplier": inv.supplier.ragione_sociale,
            "total": float(inv.totale or 0),
            "destination": inv.meta.hotel.code if inv.meta and inv.meta.hotel else None,
            "destination_name": inv.meta.hotel.name if inv.meta and inv.meta.hotel else "Generale / Apice",
        }
        for inv in items
    ]


@router.put("/invoice-destinations/{invoice_id}")
def set_invoice_destination(invoice_id: int, payload: dict, db: Session = Depends(get_db)):
    invoice = db.scalar(select(Invoice).options(selectinload(Invoice.meta)).where(Invoice.id == invoice_id))
    if not invoice:
        raise HTTPException(404, "Fattura non trovata")
    if not invoice.meta:
        from ..eye_services import ensure_invoice_metadata
        ensure_invoice_metadata(db, invoice, None)
        db.flush()
    code = str(payload.get("hotel_code") or "").strip().lower()
    if not code or code == "general":
        invoice.meta.hotel_id = None
        db.commit()
        return {"ok": True, "destination": None, "destination_name": "Generale / Apice"}
    hotel = db.scalar(select(Hotel).where(Hotel.code == code, Hotel.active.is_(True)))
    if not hotel:
        raise HTTPException(404, "Destinazione hotel non trovata")
    invoice.meta.hotel_id = hotel.id
    db.commit()
    return {"ok": True, "destination": hotel.code, "destination_name": hotel.name}
