"""Residui area A PR #152: Ask/report/search/identity. Solo dati inventati."""
import asyncio
import json
import uuid
from datetime import date, timedelta
from decimal import Decimal

from app.agent_orchestrator import (
    _merge_selector_reports,
    _qwen_structured,
    _report_from_rows,
    _slim_historical,
    _slim_identity,
    _union_excluded_points,
)
from app.models import (
    CentralInvoiceCache,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    identity_search_candidates_with_meta,
    mark_local_authoritative,
    reliability_summary,
    validate_central_identity_contract,
)
from app.report_service import historical_product_report
from app.routers.reports_eye import _central_entries_for_mode
from app.search_index import invoice_search, invoice_search_page

_counter = 0


def _supplier(db, name):
    item = Supplier(ragione_sociale=name)
    db.add(item)
    db.flush()
    return item


def _product(db, name, **kwargs):
    item = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source=kwargs.pop("source", "manual"),
        **kwargs,
    )
    db.add(item)
    db.flush()
    return item


def _alias(db, product, description, *, supplier=None, code=None, status="confirmed"):
    item = ProductAlias(
        product_id=product.id,
        supplier_id=supplier.id if supplier else None,
        descrizione=description,
        normalized=normalize_text(description),
        supplier_code=code,
        supplier_code_normalized=code.upper() if code else None,
        scope="supplier" if supplier else "global",
        status=status,
        confirmed=status == "confirmed",
        method="human" if status == "confirmed" else "matcher",
        score=Decimal("1") if status == "confirmed" else Decimal("0.8"),
    )
    db.add(item)
    db.flush()
    return item


def _row(db, supplier, description, *, product=None, legacy_product=None,
         match_status=None, total="20.00", unit="pz", invoice_date=date(2026, 1, 10),
         accounting_excluded=False):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"AREA-A-{_counter}", data=invoice_date,
        imponibile=Decimal(total), iva=Decimal("0"), totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=(
            legacy_product.id if legacy_product
            else product.id if product and match_status in {"confirmed", "auto_high", "legacy_unknown"}
            else None
        ),
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit,
        prezzo_unitario=Decimal(total), prezzo_normalizzato=Decimal(total),
        totale_riga=Decimal(total), confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    if accounting_excluded:
        db.add(InvoiceRowPolicy(row_id=row.id, analysis_status="accounting_excluded"))
        db.flush()
    if match_status:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id if product else None,
            status=match_status,
            method="human" if match_status == "confirmed" else "matcher",
            score=Decimal("1") if match_status == "confirmed" else Decimal("0.9"),
            evidence_json="{}",
        ))
        db.flush()
    return row


def _contract(product_uuid, *, mode="on", status="confirmed", band=None,
              reliable=True, canonical="Prodotto Area A Inventato", **extra):
    contract = {
        "contract_version": "product-identity-v1",
        "mode": mode,
        "reliable": reliable,
        "would_be_reliable": not reliable,
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": None if reliable else product_uuid,
        "canonical_name": canonical if reliable else None,
        "candidate_canonical_name": None if reliable else canonical,
        "identity_state": "confirmed",
        "product_status": "active",
        "match_status": status,
        "match_band": band if band is not None else status,
        "supplier_id_local": 7,
    }
    contract.update(extra)
    return contract


def _local_identity(product_uuid, *, mode="on", state="confirmed", **extra):
    identity = {
        "mode": mode, "state": state, "match_status": state, "band": state,
        "identity_state": "confirmed", "product_status": "active",
        "reliable": mode == "on" and state in {"confirmed", "auto_high"},
        "would_be_reliable": state in {"confirmed", "auto_high"},
        "would_include_in_on": state in {"confirmed", "auto_high"},
        "product_uuid": product_uuid,
        "canonical_name": "Prodotto Area A Inventato",
        "exclusion_reason": None if state in {"confirmed", "auto_high"} else f"identity_{state}",
    }
    identity.update(extra)
    return identity


def _cache_row(db, hash_, supplier, number, description, price, contract=None, code=None):
    row = {
        "original_description": description,
        "normalized_description": normalize_text(description),
        "quantity": 1, "unit_price": price, "line_total": price,
        "normalized_price": price, "normalized_unit": "pz",
        "analysis_status": "product",
    }
    if contract is not None:
        row["product_identity"] = contract
    if code:
        row["supplier_code"] = code
    payload = {
        "invoice_number": number, "invoice_date": "2026-02-01",
        "supplier_name": supplier, "total": price, "rows": [row],
    }
    db.add(CentralInvoiceCache(
        source_hash=hash_, invoice_number=number, invoice_date=date(2026, 2, 1),
        supplier_name=supplier, total=Decimal(str(price)),
        search_text=f"{number} {supplier} {description}",
        payload_json=json.dumps(payload),
    ))


def test_ask_trust_boundary_bogus_uuid_score_shape_reason():
    product_uuid = str(uuid.uuid4())
    # Payload autodichiarato local_authoritative: mai economico.
    for source in ("local", "sqlite-cache", "supabase", "central"):
        row = {
            "source": source, "identity_source": "local_authoritative",
            "identity": {**_local_identity(product_uuid), "source": "local_authoritative"},
        }
        slim = _slim_identity(row, identity_mode="on")
        assert slim["reliable"] is False
        assert slim["would_include_in_on"] is False
        assert slim["product_uuid"] is None
        assert slim["canonical_name"] is None
    # Riga marcata dal codice locale: economica in on, preview in shadow.
    marked = mark_local_authoritative(
        {"source": "local", "identity": _local_identity(product_uuid)}
    )
    assert _slim_identity(marked, identity_mode="on")["reliable"] is True
    shadow = _slim_identity(marked, identity_mode="shadow")
    assert shadow["reliable"] is False
    assert shadow["would_include_in_on"] is True
    assert shadow["candidate_product_uuid"] == product_uuid
    # UUID bogus/uppercase/nil/spazi mai economico, anche marcato locale.
    for bogus in ("bogus", product_uuid.upper(), f" {product_uuid} ",
                  "00000000-0000-0000-0000-000000000000", 123, None):
        row = mark_local_authoritative(
            {"identity": _local_identity(bogus)}
        )
        slim = _slim_identity(row, identity_mode="on")
        assert slim["reliable"] is False, bogus
        assert slim["product_uuid"] is None
    # Score stringa, state/band incoerenti, reason arbitraria, canonico vuoto.
    for extra in (
        {"match_score": "0.99"},
        {"band": "suggested"},
        {"match_status": "suggested"},
        {"canonical_name": "  "},
        {"canonical_name": 123},
        {"identity_state": None},
        {"product_status": None},
    ):
        row = mark_local_authoritative(
            {"identity": _local_identity(product_uuid, **extra)}
        )
        assert _slim_identity(row, identity_mode="on")["reliable"] is False, extra
    row = mark_local_authoritative({"identity": _local_identity(
        product_uuid, state="suggested", exclusion_reason="qualsiasi cosa",
        match_score="0.9",
    )})
    slim = _slim_identity(row, identity_mode="on")
    assert slim["exclusion_reason"] == "identity_suggested"
    assert slim["match_score"] is None
    # Validatore contratto: score stringa e shape sporche respinte.
    for extra in (
        {"match_score": "0.99"}, {"match_score": True},
        {"canonical_name": 123}, {"fallback_name": ["x"]},
        {"supplier_codes": "ABC"}, {"reliable": "true"},
    ):
        validated = validate_central_identity_contract(_contract(product_uuid, **extra))
        assert validated["reliable"] is False, extra
        assert validated["product_uuid"] is None


def test_contract_shadow_on_consumer_matrix():
    product_uuid = str(uuid.uuid4())
    shadow_contract = _contract(product_uuid, mode="shadow", reliable=False)
    row = {"source": "supabase", "product_identity": shadow_contract}
    preview = _slim_identity(row, identity_mode="shadow")
    assert preview["reliable"] is False
    assert preview["would_be_reliable"] is True
    assert preview["would_include_in_on"] is True
    assert preview["candidate_product_uuid"] == product_uuid
    on = _slim_identity(row, identity_mode="on")
    assert on["reliable"] is False
    assert on["would_include_in_on"] is False
    assert on["product_uuid"] is None
    # Contratto on affidabile in shadow: preview, non economico.
    on_contract = {"source": "supabase", "product_identity": _contract(product_uuid)}
    preview_on = _slim_identity(on_contract, identity_mode="shadow")
    assert preview_on["reliable"] is False
    assert preview_on["would_include_in_on"] is True
    assert preview_on["product_uuid"] is None
    # Suggested/auto_high would-be mai would-include.
    suggested = {"source": "supabase", "product_identity": _contract(
        product_uuid, mode="shadow", reliable=False,
        status="suggested", band="auto_high",
    )}
    for mode in ("shadow", "on"):
        slim = _slim_identity(suggested, identity_mode=mode)
        assert slim["would_be_reliable"] is True
        assert slim["would_include_in_on"] is False
        assert slim["exclusion_reason"] == "identity_suggested"


def test_provisional_legacy_never_reliable_slim_reliability_central(db):
    set_product_identity_mode(db, "on")
    db.commit()
    product_uuid = str(uuid.uuid4())
    for state in ("provisional", "legacy"):
        row = mark_local_authoritative({"identity": _local_identity(
            product_uuid, identity_state=state,
        )})
        slim = _slim_identity(row, identity_mode="on")
        assert slim["state"] == state
        assert slim["reliable"] is False
        assert slim["would_include_in_on"] is False
        assert slim["exclusion_reason"] == ("identity_provisional" if state == "provisional" else "identity_legacy_not_confirmed")
        summary = reliability_summary(
            [{"spend_eur": 10, "identity": slim}], mode="on"
        )
        assert summary["included_rows"] == 0
        assert summary["excluded_rows"] == 1
        # Contratto centrale identity_state non confermato: escluso dichiarato.
        contract = _contract(product_uuid, identity_state=state)
        validated = validate_central_identity_contract(contract)
        assert validated["reliable"] is False
        assert validated["state"] == state
        assert validated["exclusion_reason"] == ("identity_provisional" if state == "provisional" else "identity_legacy_not_confirmed")
        entries, identity, matches, _excluded = _central_entries_for_mode(db, [
            {
                "invoice": "C1", "date": "2026-01-01",
                "supplier": "Centrale Area A", "description": "Prodotto Area A",
                "unit_price": 10, "normalized_price": 10, "unit": "pz",
                "line_total": 10, "quantity": 1, "product_identity": contract,
            }
        ])
        assert entries == []
        assert matches == []
        assert identity["included_rows"] == 0
    # Dict reliability senza identity_state confermato: mai incluso.
    identity = _local_identity(product_uuid)
    del identity["identity_state"]
    identity["would_include_in_on"] = True
    summary = reliability_summary([{"spend_eur": 10, "identity": identity}], mode="on")
    assert summary["included_rows"] == 0


def test_provisional_legacy_report_search_ask_db(db):
    supplier = _supplier(db, "Fornitore Provisional Area A")
    for state in ("provisional", "legacy"):
        product = _product(
            db, f"Prodotto {state} Area A", identity_state=state,
        )
        _alias(db, product, f"ALIAS {state.upper()} AREA A", supplier=supplier)
        _row(db, supplier, f"ALIAS {state.upper()} AREA A",
             product=product, match_status="confirmed", total="10.00")
    set_product_identity_mode(db, "on")
    db.commit()
    for state in ("provisional", "legacy"):
        results = [
            r for r in invoice_search(db, f"ALIAS {state.upper()} AREA A")
            if r["description"] == f"ALIAS {state.upper()} AREA A"
        ]
        assert results
        identity = results[0]["identity"]
        assert identity["state"] == state
        assert identity["reliable"] is False
        assert identity["exclusion_reason"] == ("identity_provisional" if state == "provisional" else "identity_legacy_not_confirmed")
        assert identity["search_reason"] == f"alias_{state}"
        report = historical_product_report(db, f"Prodotto {state} Area A")
        assert report["summary"] is None
        assert report["identity"]["included_rows"] == 0
        assert report["identity"]["excluded_rows"] >= 1
        ask = _report_from_rows(results, f"prodotto {state} area a", identity_mode="on")
        assert ask["summary"] is None
        assert ask["identity"]["included_rows"] == 0


def test_ask_shadow_multi_uuid_unit_selector_and_alias_cache():
    uuid_a, uuid_b = str(uuid.uuid4()), str(uuid.uuid4())
    rows = [
        {"supplier": "Legacy", "invoice": "L1", "description": "Prodotto Area A",
         "date": "2026-01-01", "unit": "kg", "unit_price": 100, "row_total": 100,
         "source": "sqlite-cache"},
        mark_local_authoritative({
            "supplier": "Alias A", "invoice": "A1", "description": "Alias Solo A",
            "date": "2026-01-02", "unit": "pz", "unit_price": 10, "row_total": 10,
            "source": "local", "preview_only": True,
            "identity": _local_identity(uuid_a, mode="shadow"),
        }),
        {"supplier": "Cache B", "invoice": "B1", "description": "Alias Solo B",
         "date": "2026-01-03", "unit": "kg", "unit_price": 30, "row_total": 30,
         "source": "sqlite-cache", "preview_only": True,
         "product_identity": _contract(uuid_b, mode="shadow", reliable=False)},
        {"supplier": "Cache B2", "invoice": "B2", "description": "Alias Solo B",
         "date": "2026-01-04", "unit": "pz", "unit_price": 20, "row_total": 20,
         "source": "supabase", "preview_only": True,
         "product_identity": _contract(uuid_b)},
    ]
    report = _report_from_rows(rows, "prodotto area a", identity_mode="shadow")
    # Summary legacy invariato; selector preview multi-UUID/unità.
    assert report["summary"]["unit"] == "kg"
    assert report["summary"]["average_price"] == 100.0
    matches = {(m["product_uuid"], m["unit"]): m for m in report["identity_matches"]}
    assert set(matches) == {(uuid_a, "pz"), (uuid_b, "kg"), (uuid_b, "pz")}
    assert matches[(uuid_b, "kg")]["avg_price"] == 30.0
    assert matches[(uuid_b, "pz")]["unit_label"] == "pz"
    assert all(m["label"] == "identity_multiple_candidates" for m in matches.values())
    assert report["identity"]["included_rows"] == 0
    assert set(report["identity"]["preview_product_uuids"]) == {uuid_a, uuid_b}
    slim = _slim_historical(report)
    assert len(slim["identity_matches"]) == 3
    assert slim["identity_matches"][0]["unit_label"]


def test_ask_dedupe_occurrences_local_cache_central():
    product_uuid = str(uuid.uuid4())
    local = mark_local_authoritative({
        "supplier": "Fornitore Area A", "invoice": "F1",
        "description": "Prodotto Area A", "date": "2026-01-01",
        "unit": "pz", "unit_price": 10, "row_total": 10, "source": "local",
        "identity": _local_identity(product_uuid),
    })
    cache_copy = {
        "supplier": "Fornitore Area A", "invoice": "F1",
        "description": "Prodotto Area A", "date": "2026-01-01",
        "unit": "pz", "unit_price": 10, "row_total": 10, "source": "sqlite-cache",
        "product_identity": _contract(product_uuid),
    }
    central_copy = {**cache_copy, "source": "supabase"}
    report = _report_from_rows(
        [local, cache_copy, central_copy], "prodotto area a", identity_mode="on"
    )
    assert report["summary"]["best_supplier_observations"] == 1
    assert report["identity"]["included_rows"] == 1
    # Due linee identiche distinte locali + una copia cache: restano due.
    local2 = mark_local_authoritative(dict(local))
    report2 = _report_from_rows(
        [local, local2, cache_copy], "prodotto area a", identity_mode="on"
    )
    assert report2["summary"]["best_supplier_observations"] == 2
    assert report2["identity"]["included_rows"] == 2


def test_merge_selector_occurrences_empty_ambiguous_bogus():
    uuid_a = str(uuid.uuid4())

    def match(occurrences, **extra):
        base = {
            "canonical_name": "Prodotto Area A", "product_uuid": uuid_a,
            "purchases": len(occurrences), "observations": len(occurrences),
            "avg_price": 15.0, "total_spend_eur": 30.0,
            "absolute_spend_eur": 30.0, "unit": "pz", "price_unit": "pz",
            "units": ["pz"], "occurrences": occurrences,
            "identity": {"state": "confirmed", "identity_state": "confirmed", "product_status": "active", "product_uuid": uuid_a, "reliable": True, "would_be_reliable": True, "would_include_in_on": True},
        }
        base.update(extra)
        return base

    occ1 = {"key": ["a", "f1", "2026-01-01", "prodotto", 10.0], "price": 10, "spend_eur": 10}
    occ2 = {"key": ["b", "f2", "2026-01-02", "prodotto", 20.0], "price": 20, "spend_eur": 20}
    occ3 = {"key": ["c", "f3", "2026-01-03", "prodotto", 30.0], "price": 30, "spend_eur": 30}
    left = {"identity": {"mode": "on"}, "identity_matches": [match([occ1, occ2])],
            "excluded_identity_points": [], "excluded_points_total": 0}
    right = {"identity": {"mode": "on"}, "identity_matches": [
        match([occ2, occ3]),
        match([], purchases=0, avg_price=None, total_spend_eur=0),
        match([occ1], product_uuid="bogus"),
        match([occ1], units=["pz", "kg"]),
        match([occ1], identity={"state": "provisional", "identity_state": "provisional"}),
    ], "excluded_identity_points": [], "excluded_points_total": 0}
    merged = _merge_selector_reports(left, right)
    assert len(merged["identity_matches"]) == 1
    only = merged["identity_matches"][0]
    assert only["purchases"] == 3
    assert only["avg_price"] == 20.0
    assert only["total_spend_eur"] == 60.0
    assert only["unit_label"] == "pz"
    # Stesso report: niente raddoppio.
    again = _merge_selector_reports(left, left)
    assert again["identity_matches"][0]["purchases"] == 2
    assert again["identity_matches"][0]["total_spend_eur"] == 30.0


def test_excluded_union_overlap_cap_upper_bound():
    def point(prefix, index):
        return {
            "row_id": f"{prefix}-{index}", "source": "cache", "spend_eur": 1,
            "identity": {"state": "unknown"},
        }

    left = {
        "excluded_identity_points": [point("a", i) for i in range(500)],
        "excluded_points_total": 600,
    }
    right = {
        "excluded_identity_points": [point("b", i) for i in range(500)],
        "excluded_points_total": 700,
    }
    capped, meta = _union_excluded_points([left, right])
    assert len(capped) == 500
    assert meta["excluded_points_total"] == 1300
    assert meta["excluded_points_total_is_upper_bound"] is True
    capped_same, meta_same = _union_excluded_points([left, left])
    assert len(capped_same) == 500
    assert meta_same["excluded_points_total"] == 600
    assert meta_same["excluded_points_total_is_upper_bound"] is False


def test_search_reliable_first_diversify_page_supplier_count(db):
    supplier_unknown = _supplier(db, "AAA Ignoto Area A")
    supplier_a = _supplier(db, "Fornitore Affidabile A")
    supplier_b = _supplier(db, "Fornitore Affidabile B")
    product = _product(db, "Prodotto Ricerca Area A")
    # Molte ignote recenti di un fornitore: diversify non deve precedere affidabili.
    for index in range(6):
        _row(db, supplier_unknown, "Prodotto Ricerca Area A",
             total="1.00", invoice_date=date(2026, 6, 1) + timedelta(days=index))
    _row(db, supplier_a, "Prodotto Ricerca Area A", product=product,
         match_status="confirmed", total="10.00", invoice_date=date(2026, 1, 1))
    _row(db, supplier_b, "Prodotto Ricerca Area A", product=product,
         match_status="auto_high", total="20.00", invoice_date=date(2026, 1, 2))
    _row(db, supplier_unknown, "Prodotto Ricerca Area A", product=product,
         match_status="suggested", total="5.00", invoice_date=date(2026, 6, 10))
    set_product_identity_mode(db, "on")
    db.commit()
    page = invoice_search_page(db, "Prodotto Ricerca Area A", limit=2, offset=0)
    states = [item["identity"]["state"] for item in page["results"]]
    assert states == ["confirmed", "auto_high"]
    assert page["supplier_count"] == 2
    assert page["supplier_count_reliable"] == 2
    assert page["supplier_count_all"] == 3
    assert page["summary"]["supplier_count"] == 2


def test_search_shadow_preview_scope_alias_only(db):
    supplier = _supplier(db, "Fornitore Shadow Search")
    product = _product(db, "Prodotto Zebra Area")
    _alias(db, product, "XYZ SOLO", supplier=supplier, code="SHD1")
    _row(db, supplier, "Prodotto Zebra Area", total="100.00", unit="kg")
    _row(db, supplier, "XYZ SOLO", product=product,
         match_status="confirmed", total="10.00", unit="pz")
    set_product_identity_mode(db, "shadow")
    db.commit()
    page = invoice_search_page(db, "Prodotto Zebra Area", limit=10)
    # Legacy invariato: solo riga descrizione nei risultati/summary.
    assert page["total"] == 1
    assert page["summary"]["rows"] == 1
    assert page["identity_preview_total"] == 1
    assert page["identity_preview_results"][0]["description"] == "XYZ SOLO"
    assert page["summary_would_include_preview"]["rows"] == 1
    assert page["identity"]["preview_scope"] == "alias_code_only_preview_outside_legacy_results"
    assert "preview" in page["identity"]["summary_scope"]


def test_search_candidate_cap_exact_and_scan_metadata(db):
    supplier = _supplier(db, "Fornitore Cap Area A")
    set_product_identity_mode(db, "on")
    for index in range(51):
        product = _product(db, f"Prodotto Cap Area A {index:02d}")
        _alias(db, product, f"ALIAS CAP AREA A {index:02d}", supplier=supplier)
    db.commit()
    candidates, meta = identity_search_candidates_with_meta(
        db, "ALIAS CAP AREA A", limit=50
    )
    assert len(candidates) == 50
    assert meta["identity_candidates_total_in_scan"] == 51
    assert meta["identity_candidates_truncated"] is True
    candidates51, meta51 = identity_search_candidates_with_meta(
        db, "ALIAS CAP AREA A", limit=51
    )
    assert len(candidates51) == 51
    assert meta51["identity_candidates_truncated"] is False


def test_search_candidate_rows_cap_reliable_old_first_accounting(db):
    supplier = _supplier(db, "Fornitore Cap Righe")
    product = _product(db, "Prodotto Cap Righe")
    _alias(db, product, "ALIAS CAP RIGHE", supplier=supplier)
    # Affidabile vecchia + molte suggerite recenti + esclusa contabile.
    _row(db, supplier, "ALIAS CAP RIGHE", product=product,
         match_status="confirmed", total="10.00", invoice_date=date(2025, 1, 1))
    for index in range(5):
        _row(db, supplier, "ALIAS CAP RIGHE", product=product,
             match_status="suggested", total="20.00",
             invoice_date=date(2026, 6, 1) + timedelta(days=index))
    _row(db, supplier, "ALIAS CAP RIGHE", product=product,
         match_status="confirmed", total="99.00",
         invoice_date=date(2026, 7, 1), accounting_excluded=True)
    set_product_identity_mode(db, "on")
    db.commit()
    page = invoice_search_page(db, "Prodotto Cap Righe", limit=1)
    assert page["results"][0]["identity"]["state"] == "confirmed"
    assert page["results"][0]["row_total"] == 10.0
    assert page["identity"]["identity_candidate_rows_prefilter"] == "accounting_excluded_sql"


def test_search_labels_alias_code_suggested_confirmed(db):
    supplier = _supplier(db, "Fornitore Label Area A")
    product = _product(db, "Prodotto Label Area A")
    _alias(db, product, "ALIAS LABEL AREA A", supplier=supplier,
           code="LBL1", status="suggested")
    coded = _row(db, supplier, "ALIAS LABEL AREA A", product=product,
                 match_status="confirmed", total="10.00")
    coded.codice_articolo_fornitore = "LBL1"
    coded.codice_articolo_normalizzato = "LBL1"
    db.flush()
    product2 = _product(db, "Prodotto Label Due")
    _alias(db, product2, "ALIAS LABEL DUE", supplier=supplier,
           code="LBL2", status="confirmed")
    _row(db, supplier, "ALIAS LABEL DUE", product=product2,
         match_status="suggested", total="20.00")
    set_product_identity_mode(db, "on")
    db.commit()
    first = [r for r in invoice_search(db, "ALIAS LABEL AREA A")
             if r["description"] == "ALIAS LABEL AREA A"]
    assert first[0]["identity"]["search_reason"] == "alias_suggested_match_confirmed"
    second = [r for r in invoice_search(db, "ALIAS LABEL DUE")
              if r["description"] == "ALIAS LABEL DUE"]
    assert second[0]["identity"]["search_reason"] == "alias_confirmed_match_suggested"
    by_code = invoice_search(db, "LBL1")
    assert by_code
    assert by_code[0]["identity"]["search_reason"] in {
        "supplier_code_suggested_match_confirmed", "alias_suggested_match_confirmed",
    }


def test_report_cache_alias_canonical_shadow_contract(db):
    supplier = _supplier(db, "Fornitore Report Cache Area A")
    product = _product(db, "Prodotto Report Cache Area A")
    _alias(db, product, "ALIAS REPORT CACHE", supplier=supplier, code="RCA1")
    _row(db, supplier, "Prodotto Report Cache Area A", total="100.00", unit="kg")
    # Cache alias-only con contratto shadow would-be.
    _cache_row(
        db, "area-a-cache-1", "Cache Area A", "CA1", "ALIAS REPORT CACHE", 10,
        contract=_contract(
            product.uuid, mode="shadow", reliable=False,
            canonical=product.nome_canonico,
        ),
        code="RCA1",
    )
    set_product_identity_mode(db, "shadow")
    db.commit()
    report = historical_product_report(db, "Prodotto Report Cache Area A")
    assert report["summary"]["unit"] == "kg"
    assert report["summary"]["average_price"] == 100.0
    assert report["identity"]["included_rows"] == 1
    assert report["identity"]["included_absolute_spend_eur"] == 10.0
    assert report["identity"]["preview_product_uuids"] == [product.uuid]
    # In on lo stesso contratto shadow non è economico.
    set_product_identity_mode(db, "on")
    db.commit()
    report_on = historical_product_report(db, "Prodotto Report Cache Area A")
    assert report_on["identity"]["included_rows"] == 0


def test_report_cache_contract_blocked_by_local_provisional(db):
    supplier = _supplier(db, "Fornitore Blocco Provisional")
    product = _product(
        db, "Prodotto Blocco Provisional", identity_state="provisional",
    )
    _alias(db, product, "ALIAS BLOCCO PROVISIONAL", supplier=supplier)
    _row(db, supplier, "ALIAS BLOCCO PROVISIONAL", product=product,
         match_status="confirmed", total="10.00")
    _cache_row(
        db, "area-a-cache-prov", "Cache Provisional", "CP1",
        "ALIAS BLOCCO PROVISIONAL", 20,
        contract=_contract(product.uuid, canonical=product.nome_canonico),
    )
    set_product_identity_mode(db, "on")
    db.commit()
    report = historical_product_report(db, "Prodotto Blocco Provisional")
    assert report["summary"] is None
    assert report["identity"]["included_rows"] == 0
    reasons = {
        point["identity"].get("exclusion_reason")
        for point in report["excluded_identity_points"]
    }
    assert "identity_provisional" in reasons


def test_central_entries_shadow_multi_uuid_unit_empty(db):
    uuid_a, uuid_b = str(uuid.uuid4()), str(uuid.uuid4())

    def entry(number, price, unit, contract):
        return {
            "invoice": number, "date": "2026-01-01",
            "supplier": "Centrale Area A", "description": "Prodotto Area A",
            "unit_price": price, "normalized_price": price,
            "unit": unit, "line_total": price, "quantity": 1,
            "product_identity": contract,
        }

    set_product_identity_mode(db, "shadow")
    db.commit()
    entries, identity, matches, _excluded = _central_entries_for_mode(db, [
        entry("C1", 10, "pz", _contract(uuid_a, mode="shadow", reliable=False)),
        entry("C2", 30, "kg", _contract(uuid_b)),
        entry("C3", 0, "pz", _contract(uuid_a, mode="shadow", reliable=False)),
        entry("C4", 20, "pz", _contract(
            uuid_b, mode="shadow", reliable=False,
            status="suggested", band="auto_high",
        )),
    ])
    # Preview shadow: entries legacy valide restano; selector preview a parte.
    assert len(entries) == 3
    match_keys = {(m["product_uuid"], m["unit"]) for m in matches}
    assert match_keys == {(uuid_a, "pz"), (uuid_b, "kg")}
    assert all(m["purchases"] >= 1 and m["avg_price"] for m in matches)
    assert all(m["unit_label"] == m["unit"] for m in matches)
    assert identity["included_rows"] == 0  # multi-UUID: selector, non inclusione fusa
    # In on contratto shadow would-be escluso, contratto on incluso.
    set_product_identity_mode(db, "on")
    db.commit()
    entries_on, _identity_on, matches_on, _excluded_on = _central_entries_for_mode(db, [
        entry("C1", 10, "pz", _contract(uuid_a, mode="shadow", reliable=False)),
        entry("C2", 30, "kg", _contract(uuid_b)),
    ])
    assert len(entries_on) == 1
    assert matches_on == []


def test_ask_prompt_identity_rules(monkeypatch):
    captured = {}

    async def fake_generate(**kwargs):
        captured["prompt"] = kwargs["prompt"]
        return {"answer": "ok", "facts": [], "confidence": "high"}

    monkeypatch.setattr("app.agent_orchestrator.generate_with_layers", fake_generate)
    context = {
        "identity_totals": {"mode": "shadow"},
        "historical_product": {
            "summary": {"product": "Prodotto Area A", "unit": "pz"},
            "suppliers": [],
            "identity": {"mode": "shadow"},
            "identity_matches": [],
            "excluded_identity_points": [],
        },
    }
    asyncio.run(_qwen_structured("prezzo prodotto area a", context, runtime=None))
    prompt = captured["prompt"]
    assert "identity.reliable=true" in prompt
    assert "provisional" in prompt and "legacy" in prompt
    assert "preview" in prompt and "legacy" in prompt
    assert "identity_multiple_candidates" in prompt
    assert "mai mediare unità diverse" in prompt
