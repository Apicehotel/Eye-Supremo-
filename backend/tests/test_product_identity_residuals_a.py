"""Residui seconda revisione PR #152, ambito A. Solo dati inventati."""
import asyncio
import json
import time
import uuid
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import insert

from app.agent_orchestrator import (
    _merge_ask_reports,
    _product_context,
    _report_from_rows,
    _row_identity_reliable,
    _slim_identity,
)
from app.data_quality import build_data_quality_report, data_quality_csv
from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    central_identity_contract,
    config_for_product_or_row,
    identity_coverage_diagnostics,
    mark_local_authoritative,
    row_identity_payload,
    stable_product_configs,
    validate_central_identity_contract,
)
from app.report_service import _cache_observations, historical_product_report
from app.routers import reports_eye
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


def _alias(db, product, description, *, supplier=None, code=None, status="confirmed", valid_from=None, valid_to=None):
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
        valid_from=valid_from,
        valid_to=valid_to,
    )
    db.add(item)
    db.flush()
    return item


def _row(db, supplier, description, *, product=None, legacy_product=None, match_status=None,
         total="20.00", price=None, unit="pz", evidence=None, invoice_date=date(2026, 1, 10)):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"RES-A-{_counter}", data=invoice_date,
        imponibile=Decimal(total), iva=Decimal("0"), totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    unit_price = Decimal(price if price is not None else total)
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=(legacy_product.id if legacy_product else product.id if product and match_status in {"confirmed", "auto_high", "legacy_unknown"} else None),
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit,
        prezzo_unitario=unit_price, prezzo_normalizzato=unit_price,
        totale_riga=Decimal(total), confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    if match_status:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id if product else None,
            status=match_status, method="human" if match_status == "confirmed" else "matcher",
            score=Decimal("1") if match_status == "confirmed" else Decimal("0.9"),
            evidence_json=json.dumps(evidence or {}),
        ))
        db.flush()
    return row


def _contract(product_uuid, *, status="confirmed", band=None, mode="on", reliable=True, **extra):
    contract = {
        "contract_version": "product-identity-v1",
        "mode": mode,
        "reliable": reliable,
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": None if reliable else product_uuid,
        "canonical_name": "Prodotto Inventato" if reliable else None,
        "candidate_canonical_name": None if reliable else "Prodotto Inventato",
        "identity_state": "confirmed",
        "product_status": "active",
        "match_status": status,
        "match_band": band if band is not None else status,
        "supplier_id_local": 7,
    }
    contract.update(extra)
    return contract


def _local_identity(product_uuid, *, mode="on", state="confirmed"):
    return {
        "mode": mode, "state": state, "match_status": state, "band": state,
        "identity_state": "confirmed",
        "reliable": mode == "on" and state in {"confirmed", "auto_high"},
        "would_be_reliable": state in {"confirmed", "auto_high"},
        "would_include_in_on": state in {"confirmed", "auto_high"},
        "product_uuid": product_uuid, "product_status": "active",
        "canonical_name": "Prodotto Inventato",
        "exclusion_reason": None if state in {"confirmed", "auto_high"} else f"identity_{state}",
    }


def test_shadow_summary_product_legacy_and_explicit_bogus_fallback(db, monkeypatch):
    supplier = _supplier(db, "Fornitore Residui A")
    legacy = _product(db, "Nome Legacy Diverso Inventato")
    canonical = _product(db, "Prodotto Residui Inventato")
    _row(db, supplier, "Prodotto Residui Inventato", product=canonical,
         legacy_product=legacy, match_status="confirmed", total="10.00")
    db.commit()

    off = historical_product_report(db, "Prodotto Residui Inventato", product_uuid="bogus")
    assert off["summary"]["product"] == legacy.nome_canonico
    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow = historical_product_report(db, "Prodotto Residui Inventato", product_uuid="bogus")
    assert shadow["summary"]["product"] == legacy.nome_canonico
    assert shadow["identity"]["applied"] is False

    async def page(term, limit=2000):
        return {"items": [{"nome_canonico": "Prodotto Centrale Residui", "purchases": 1}]}

    async def detail(name):
        return {"history": [{
            "invoice_number": "F1", "invoice_date": "2026-01-01", "supplier_name": "Centrale Inventato",
            "unit_price": 12, "normalized_price": 12, "normalized_unit": "pz",
            "quantity": 1, "source_hash": "res-a-central",
        }]}

    monkeypatch.setattr(reports_eye, "central_product_page", page)
    monkeypatch.setattr(reports_eye, "central_product_detail", detail)
    for mode in ("off", "shadow"):
        set_product_identity_mode(db, mode)
        db.commit()
        result = asyncio.run(reports_eye.history_product(
            "prodotto centrale residui", product_uuid="bogus", db=db
        ))
        assert result["summary"] is not None
        assert result["summary"]["average_price"] == 12.0


def test_config_exact_legacy_key_wins_and_ambiguous_variants_prudent(db):
    db.add(AppSetting(key="product_configs", value=json.dumps({
        "Prodotto Config Inventato": {"pieces_per_pack": 2, "normalization_unit": "pz"},
        "prodotto config inventato": {"pieces_per_pack": 99, "normalization_unit": "pz"},
        "PRODOTTO CONFIG INVENTATO": {"pieces_per_pack": 77, "normalization_unit": "pz"},
        "prodotto altro inventato": {"pieces_per_pack": 3},
        "PRODOTTO ALTRO INVENTATO": {"pieces_per_pack": 4},
    })))
    db.commit()
    configs = stable_product_configs(db, include_stable=False)
    exact = config_for_product_or_row(
        db, configs, product=None, description="Prodotto Config Inventato", allow_stable=False
    )
    assert exact["pieces_per_pack"] == 2
    exact_variant = config_for_product_or_row(
        db, configs, product=None, description="prodotto config inventato", allow_stable=False
    )
    assert exact_variant["pieces_per_pack"] == 99
    # Nessuna chiave esatta e sole varianti ambigue: nessuna scelta arbitraria.
    assert config_for_product_or_row(
        db, configs, product=None, description="Prodotto Altro Inventato", allow_stable=False
    ) is None
    assert config_for_product_or_row(
        db, configs, product=None, description="prodotto altro inventato", allow_stable=False
    )["pieces_per_pack"] == 3


def test_suggested_auto_high_excluded_until_applied_everywhere(db):
    supplier = _supplier(db, "Fornitore Suggested Residui")
    product = _product(db, "Prodotto Suggested Residui")
    _row(db, supplier, "Prodotto Suggested Residui", product=product,
         match_status="confirmed", total="10.00")
    suggested = _row(
        db, supplier, "Prodotto Suggested Residui", product=product,
        match_status="suggested", total="100.00", evidence={"band": "auto_high"},
        invoice_date=date(2026, 2, 10),
    )
    _row(
        db, supplier, "Prodotto Suggested Residui", product=product,
        match_status="suggested", total="50.00", price="0.00",
        evidence={"band": "auto_high"}, invoice_date=date(2026, 3, 10),
    )
    db.commit()
    match = db.query(InvoiceRowMatch).filter_by(invoice_row_id=suggested.id).one()
    payload = row_identity_payload(mode="shadow", row=suggested, match=match, product=product, supplier=supplier)
    assert payload["would_be_reliable"] is True
    assert payload["would_include_in_on"] is False
    assert payload["exclusion_reason"] == "identity_suggested"

    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow = historical_product_report(db, "Prodotto Suggested Residui")
    assert shadow["summary"]["average_price"] == 55.0  # numeri legacy
    assert shadow["identity"]["included_rows"] == 1
    assert shadow["identity"]["excluded_rows"] == 2
    assert shadow["identity"]["excluded"] == [{
        "reason": "identity_suggested", "rows": 2,
        "spend_eur": 150.0, "absolute_spend_eur": 150.0,
    }]
    assert len(shadow["excluded_identity_points"]) == 2

    set_product_identity_mode(db, "on")
    db.commit()
    report = historical_product_report(db, "Prodotto Suggested Residui")
    assert report["summary"]["average_price"] == 10.0
    assert report["identity"]["included_rows"] == 1
    assert report["identity"]["excluded_rows"] == 2
    assert report["identity"]["excluded_absolute_spend_eur"] == 150.0
    assert {p["identity"]["exclusion_reason"] for p in report["excluded_identity_points"]} == {"identity_suggested"}

    coverage = identity_coverage_diagnostics(db)
    assert coverage["included_rows"] == 1
    assert coverage["excluded_rows"] == 2
    assert coverage["excluded"][0]["reason"] == "identity_suggested"

    contract = central_identity_contract(mode="on", row=suggested, match=match, product=product, supplier=supplier)
    assert contract["reliable"] is False
    assert contract["would_be_reliable"] is True
    assert contract["product_uuid"] is None
    assert contract["candidate_product_uuid"] == product.uuid
    validated = validate_central_identity_contract(contract)
    assert validated["reliable"] is False
    assert validated["would_be_reliable"] is True
    assert validated["would_include_in_on"] is False
    assert validated["product_uuid"] is None


def test_ask_merge_same_uuid_unit_same_supplier_and_selector(db):
    product_uuid = str(uuid.uuid4())
    report = {
        "query": "prodotto inventato",
        "summary": {"product": "Prodotto Inventato", "unit": "pz", "average_price": 10.0,
                    "initial_price": 10.0, "initial_date": "2026-01-01",
                    "latest_price": 10.0, "latest_date": "2026-01-01",
                    "best_price": 10.0, "best_date": "2026-01-01",
                    "best_supplier": "Fornitore A", "best_supplier_average": 10.0,
                    "best_supplier_observations": 1},
        "suppliers": [{
            "supplier": "Fornitore A", "unit": "pz", "average_price": 10.0,
            "initial_price": 10.0, "initial_date": "2026-01-01",
            "latest_price": 10.0, "latest_date": "2026-01-01",
            "best_price": 10.0, "best_date": "2026-01-01", "observations": 1,
            "points": [{
                "row_id": 1, "date": "2026-01-01", "supplier": "Fornitore A",
                "description": "Prodotto Inventato", "price": 10.0, "unit": "pz",
                "spend_eur": 10.0, "source": "local",
                "identity": _local_identity(product_uuid),
            }],
        }],
        "identity": {"mode": "on", "product_uuid": product_uuid, "canonical_name": "Prodotto Inventato"},
        "excluded_identity_points": [],
    }
    row_report = _report_from_rows([
        {"row_id": "cache-1", "supplier": "Fornitore A", "description": "Prodotto Inventato",
         "date": "2026-02-01", "unit": "pz", "unit_price": 20, "row_total": 20,
         "source": "sqlite-cache", "product_identity": _contract(product_uuid)},
        {"row_id": "cache-2", "supplier": "Fornitore B", "description": "Prodotto Inventato",
         "date": "2026-03-01", "unit": "pz", "unit_price": 30, "row_total": 30,
         "source": "supabase", "product_identity": _contract(product_uuid)},
        {"row_id": "cache-3", "supplier": "Fornitore C", "description": "Prodotto Inventato",
         "date": "2026-03-02", "unit": "pz", "unit_price": 1, "row_total": 1,
         "source": "supabase"},
    ], "prodotto inventato", identity_mode="on")
    merged = _merge_ask_reports(report, row_report, identity_mode="on")
    assert merged["summary"]["average_price"] == 20.0
    assert merged["summary"]["initial_price"] == 10.0
    assert merged["summary"]["latest_price"] == 30.0
    assert merged["summary"]["best_price"] == 10.0
    supplier_a = next(b for b in merged["suppliers"] if b["supplier"] == "Fornitore A")
    assert supplier_a["observations"] == 2
    assert supplier_a["average_price"] == 15.0
    assert supplier_a["latest_price"] == 20.0
    assert merged["identity"]["included_rows"] == 3
    assert merged["identity"]["included_absolute_spend_eur"] == 60.0
    assert merged["identity"]["excluded_rows"] == 1
    assert merged["excluded_points_total"] == 1

    other_uuid = str(uuid.uuid4())
    selector = _report_from_rows([mark_local_authoritative(row) for row in [
        {"supplier": "A", "description": "Prodotto Inventato", "date": "2026-01-01",
         "unit": "pz", "unit_price": 10, "row_total": 10, "source": "local",
         "identity": _local_identity(product_uuid)},
        {"supplier": "B", "description": "Prodotto Inventato", "date": "2026-01-02",
         "unit": "kg", "unit_price": 30, "row_total": 30, "source": "local",
         "identity": _local_identity(other_uuid)},
    ]], "prodotto inventato", identity_mode="on")
    assert selector["summary"] is None
    assert selector["identity"]["label"] == "identity_multiple_candidates"
    assert {m["total_spend_eur"] for m in selector["identity_matches"]} == {10.0, 30.0}
    assert {p["identity"]["exclusion_reason"] for p in selector["excluded_identity_points"]} == {
        "identity_multiple_candidates"
    }


def test_ask_llm_identity_always_state_reason_and_shadow_mode(db, monkeypatch):
    product_uuid = str(uuid.uuid4())
    cache_without_contract = {"source": "sqlite-cache", "description": "Prodotto Inventato"}
    slim = _slim_identity(cache_without_contract, identity_mode="shadow")
    assert slim["state"] == "unknown"
    assert slim["exclusion_reason"] == "central_identity_unverified"
    assert slim["reliable"] is False

    contract_row = {"source": "supabase", "product_identity": _contract(product_uuid)}
    slim_contract = _slim_identity(contract_row, identity_mode="shadow")
    assert slim_contract["reliable"] is False
    assert slim_contract["would_be_reliable"] is True
    assert slim_contract["would_include_in_on"] is True
    assert slim_contract["product_uuid"] is None
    assert slim_contract["candidate_product_uuid"] == product_uuid
    assert _row_identity_reliable(contract_row, identity_mode="shadow") is False

    local_row = mark_local_authoritative(
        {"source": "local", "identity": _local_identity(product_uuid, mode="shadow")}
    )
    slim_local = _slim_identity(local_row, identity_mode="shadow")
    assert slim_local["reliable"] is False
    assert slim_local["would_be_reliable"] is True
    assert _row_identity_reliable(local_row, identity_mode="shadow") is False

    set_product_identity_mode(db, "shadow")
    db.commit()
    captured = {}

    def fake_invoice_search(db_session, query, role_name="developer", limit=None):
        return [{
            "row_id": 1, "invoice_id": 1, "invoice": "L1", "date": "2026-01-01",
            "supplier": "Fornitore Locale", "description": "Prodotto Inventato",
            "quantity": 1, "unit_price": 10, "normalized_price": 10, "unit": "pz",
            "row_total": 10, "source": "local",
            "identity": _local_identity(product_uuid, mode="shadow"),
        }]

    def fake_cached(db_session, query, limit=None, offset=0):
        captured["cache_limit"] = limit
        return {"items": [{
            "id": "cache-1", "source_hash": "h1", "invoice_number": "C1",
            "invoice_date": "2026-02-01", "supplier_name": "Fornitore Cache",
            "original_description": "Prodotto Inventato", "quantity": 1,
            "unit_price": 20, "line_total": 20, "normalized_price": 20,
            "normalized_unit": "pz", "product_identity": _contract(product_uuid),
        }], "total": 6000}

    monkeypatch.setattr("app.agent_orchestrator.invoice_search", fake_invoice_search)
    monkeypatch.setattr("app.agent_orchestrator.cached_row_search", fake_cached)
    monkeypatch.setattr("app.agent_orchestrator.historical_product_report", lambda *a, **k: None)
    context = asyncio.run(_product_context("prezzo prodotto inventato", "developer"))
    assert captured["cache_limit"] == 5000
    assert context["cache_truncated"] is True
    totals = context["identity_totals"]
    assert totals["reliable_rows"] == 0
    assert totals["unverified_rows"] == 2
    assert totals["would_be_reliable_rows"] == 2
    assert totals["would_include_rows"] == 2
    assert context["invoice_summary"]["rows"] == 2
    assert context["historical_product"]["identity"]["included_rows"] == 2
    assert all(
        not point["identity"]["reliable"]
        for block in context["historical_product"]["suppliers"]
        for point in block["points"]
    )


def test_central_a4_totals_after_unit_selector_and_invalid_price(db, monkeypatch):
    set_product_identity_mode(db, "on")
    db.commit()
    uuid_a, uuid_b = str(uuid.uuid4()), str(uuid.uuid4())
    entries = [
        {"row_id": 1, "supplier": "A", "unit": "pz", "date": "2026-01-01", "price": 10,
         "spend_eur": 10, "description": "Carta A4 Inventata", "product_identity": _contract(uuid_a)},
        {"row_id": 2, "supplier": "A", "unit": "kg", "date": "2026-01-02", "price": 100,
         "spend_eur": 100, "description": "Carta A4 Inventata", "product_identity": _contract(uuid_a)},
        {"row_id": 3, "supplier": "B", "unit": "pz", "date": "2026-01-03", "price": 1,
         "spend_eur": 1, "description": "Carta A4 Inventata"},
        {"row_id": 4, "supplier": "A", "unit": "pz", "date": "2026-01-04", "price": 0,
         "spend_eur": 5, "description": "Carta A4 Inventata", "product_identity": _contract(uuid_a)},
        {"row_id": 5, "supplier": "A", "unit": "pz", "date": "2026-01-05", "price": None,
         "spend_eur": 7, "description": "Carta A4 Inventata", "product_identity": _contract(uuid_a)},
    ]
    included, identity, matches, excluded = reports_eye._central_entries_for_mode(
        db, entries, product_name="Carta A4 Inventata"
    )
    assert len(included) == 1
    assert identity["included_rows"] == 1
    assert identity["excluded_rows"] == 4
    assert identity["excluded_absolute_spend_eur"] == 113.0
    reasons = {item["reason"]: item["rows"] for item in identity["excluded"]}
    assert reasons == {"unit_incompatible": 1, "central_identity_unverified": 1, "invalid_price": 2}
    assert len(excluded) == 4

    selector_entries = [
        {**entries[0]},
        {"row_id": 6, "supplier": "B", "unit": "kg", "date": "2026-01-06", "price": 30,
         "spend_eur": 30, "description": "Carta A4 Inventata", "product_identity": _contract(uuid_b)},
        {**entries[3]},
    ]
    included, identity, matches, excluded = reports_eye._central_entries_for_mode(
        db, selector_entries, product_name="Carta A4 Inventata"
    )
    assert included == []
    assert identity["label"] == "identity_multiple_candidates"
    assert {m["total_spend_eur"] for m in matches} == {10.0, 30.0}
    assert {p["identity"]["exclusion_reason"] for p in excluded} == {
        "identity_multiple_candidates", "invalid_price"
    }

    async def central_search(term, limit=500):
        return {"items": [
            {"id": 1, "original_description": "CARTA A4 INVENTATA", "quantity": 1,
             "unit_price": 10, "line_total": 10, "normalized_unit": "pz",
             "invoice_number": "A1", "invoice_date": "2026-01-01", "supplier_name": "A",
             "product_identity": _contract(uuid_a)},
            {"id": 2, "original_description": "CARTA A4 INVENTATA", "quantity": 1,
             "unit_price": 0, "line_total": 5, "normalized_unit": "pz",
             "invoice_number": "A2", "invoice_date": "2026-01-02", "supplier_name": "A",
             "product_identity": _contract(uuid_a)},
        ]}

    monkeypatch.setattr(reports_eye, "central_invoice_search", central_search)
    result = asyncio.run(reports_eye.history_product("a4", db=db))
    assert result["summary"]["average_price"] == 10.0
    assert result["identity"]["included_rows"] == 1
    assert result["identity"]["excluded"][0]["reason"] == "invalid_price"
    assert result["excluded_points_total"] == 1


def test_acqua_bogus_and_archived_uuid_not_reference(db, monkeypatch):
    set_product_identity_mode(db, "on")
    db.commit()

    async def page(term, limit=2000):
        return {"items": [
            {"nome_canonico": "Acqua Inventata Naturale 1 l", "purchases": 2,
             "product_uuid": "bogus", "identity": {"product_uuid": "bogus", "reliable": True}},
            {"nome_canonico": "Acqua Inventata Frizzante 1 l", "purchases": 3,
             "product_uuid": str(uuid.uuid4()),
             "identity": {"product_uuid": str(uuid.uuid4()), "product_status": "archived", "reliable": True}},
        ]}

    monkeypatch.setattr(reports_eye, "central_product_page", page)
    result = asyncio.run(reports_eye.history_product("acqua", db=db))
    assert result["summary"] is None
    assert len(result["matches"]) == 2
    assert all(match["product_uuid"] is None for match in result["matches"])
    assert all(match["identity"].get("product_uuid") is None for match in result["matches"])
    assert any(match["identity"].get("state") == "archived" for match in result["matches"])


def test_central_contract_validator_strict():
    product_uuid = str(uuid.uuid4())
    valid = _contract(product_uuid)
    assert validate_central_identity_contract(valid)["reliable"] is True
    mutations = [
        {"product_uuid": f" {product_uuid}"},
        {"product_uuid": product_uuid.upper()},
        {"product_uuid": "bogus"},
        {"match_band": None},
        {"match_band": "auto_high"},
        {"match_status": "suggested", "match_band": "auto_high"},
        {"identity_state": "archived"},
        {"identity_state": "unknown"},
        {"supplier_id_local": True},
        {"supplier_id_local": "7"},
        {"candidate_product_uuid": "bogus"},
        {"product_status": "archived"},
    ]
    for mutation in mutations:
        validated = validate_central_identity_contract({**valid, **mutation})
        assert validated["reliable"] is False, mutation
        assert validated["product_uuid"] is None, mutation
        assert validated["would_include_in_on"] is False, mutation
    assert validate_central_identity_contract(
        valid, expected_product_uuid=str(uuid.uuid4())
    )["reliable"] is False
    shadow = _contract(
        product_uuid, status="suggested", band="auto_high", mode="shadow",
        reliable=False, would_be_reliable=True,
    )
    validated = validate_central_identity_contract(shadow)
    assert validated["reliable"] is False
    assert validated["would_be_reliable"] is True
    assert validated["would_include_in_on"] is False
    assert validated["product_uuid"] is None
    assert validated["candidate_product_uuid"] == product_uuid


def test_search_alias_reason_rejected_conflict_unknown_and_summary(db):
    supplier = _supplier(db, "Fornitore Alias Residui")
    product = _product(db, "Prodotto Alias Residui")
    _alias(db, product, "ALIAS ESATTO RESIDUI", supplier=supplier)
    _row(db, supplier, "ALIAS ESATTO RESIDUI", product=product, match_status="confirmed", total="10.00")
    _row(db, supplier, "ALIAS ESATTO RESIDUI", product=product, match_status="suggested", total="20.00")
    _row(db, supplier, "ALIAS ESATTO RESIDUI", product=product, match_status="rejected", total="30.00")
    _row(db, supplier, "ALIAS ESATTO RESIDUI", product=product, match_status="conflict", total="40.00")
    _row(db, supplier, "ALIAS ESATTO RESIDUI", total="50.00")
    set_product_identity_mode(db, "on")
    db.commit()

    results = invoice_search(db, "ALIAS ESATTO RESIDUI")
    reasons = {item["identity"]["state"]: item["identity"].get("search_reason") for item in results}
    assert reasons["confirmed"] == "alias_exact"
    assert reasons["suggested"] == "alias_confirmed_match_suggested"
    assert reasons["rejected"] == "alias_rejected"
    assert reasons["conflict"] == "alias_conflict"
    assert reasons["unknown"] == "alias_unverified"
    page = invoice_search_page(db, "ALIAS ESATTO RESIDUI")
    assert page["summary"]["rows"] == 1
    assert page["summary_reliable"]["rows"] == 1
    assert page["summary_unverified"]["rows"] == 4
    assert page["identity"]["search_reason_counts"]["alias_rejected"] == 1
    assert page["identity"]["search_reason_counts"]["alias_unverified"] == 1


def test_diagnostics_merged_successor_alias_validity_and_csv(db):
    supplier = _supplier(db, "Fornitore Diagnostica Residui")
    successor = _product(db, "Prodotto Successore Residui")
    predecessor = _product(
        db, "Prodotto Predecessore Residui", status="merged", merged_into_id=successor.id
    )
    _row(db, supplier, "Prodotto Predecessore Residui", product=predecessor,
         match_status="confirmed", total="10.00")
    today = date.today()
    _alias(db, successor, "ALIAS VALIDO RESIDUI")
    _alias(db, successor, "ALIAS SUGGERITO RESIDUI", status="suggested")
    _alias(db, successor, "ALIAS RIFIUTATO RESIDUI", status="rejected")
    _alias(db, successor, "ALIAS SUPERATO RESIDUI", status="superseded")
    _alias(db, successor, "ALIAS FUTURO RESIDUI", valid_from=today + timedelta(days=1))
    _alias(db, successor, "ALIAS SCADUTO RESIDUI", valid_to=today - timedelta(days=1))
    _alias(
        db, successor, "ALIAS FUTURO SCADUTO RESIDUI",
        valid_from=today + timedelta(days=1), valid_to=today - timedelta(days=1),
    )
    _alias(db, successor, "ALIAS RIFIUTATO SCADUTO RESIDUI", status="rejected",
           valid_to=today - timedelta(days=1))
    set_product_identity_mode(db, "on")
    db.commit()

    coverage = identity_coverage_diagnostics(db)
    assert coverage["included_rows"] == 1
    assert coverage["excluded_rows"] == 0
    aliases = coverage["aliases"]
    assert aliases["total"] == 8
    assert aliases["valid"] == 2
    assert aliases["valid_confirmed"] == 1
    assert aliases["valid_suggested"] == 1
    assert aliases["expired"] == 3
    assert aliases["future"] == 2
    assert aliases["future_and_expired"] == 1
    assert aliases["invalid"] == 6
    assert sum(aliases["by_validity_state"].values()) == aliases["total"]
    assert aliases["by_validity_state"]["future_and_expired"] == 1
    assert aliases["by_validity_state"]["rejected"] == 2
    assert aliases["by_validity_state"]["superseded"] == 1

    csv_text = data_quality_csv(build_data_quality_report(db))
    assert "aliases_by_validity_state;future_and_expired;1" in csv_text
    assert "aliases_by_status;rejected;2" in csv_text
    assert "aliases_valid;;2" in csv_text


def test_excluded_cap_and_cache_report_limit(db, monkeypatch):
    rows = [
        {"row_id": index, "supplier": "Fornitore Inventato", "description": "Prodotto Inventato",
         "date": "2026-01-01", "unit": "pz", "unit_price": 10, "row_total": 10,
         "source": "supabase"}
        for index in range(600)
    ]
    report = _report_from_rows(rows, "prodotto inventato", identity_mode="on")
    assert report["summary"] is None
    assert report["identity"]["excluded_rows"] == 600
    assert report["excluded_points_total"] == 600
    assert report["excluded_points_returned"] == 500
    assert report["excluded_points_truncated"] is True
    assert len(report["excluded_identity_points"]) == 500

    captured = {}

    def fake_cached(db_session, query, limit=None, offset=0):
        captured["limit"] = limit
        return {"items": [], "total": 6000}

    monkeypatch.setattr("app.central_cache.cached_row_search", fake_cached)
    _items, error, meta = _cache_observations(db, "acqua")
    assert error is None
    assert captured["limit"] == 5000
    assert meta == {"cache_limit": 5000, "cache_total": 6000, "cache_returned": 0, "cache_offset": 0, "cache_next_offset": None, "cache_has_more": True, "cache_has_more_unknown": True, "cache_truncated": True, "cache_preview_total": None, "cache_preview_returned": 0, "cache_preview_offset": 0, "cache_preview_next_offset": None, "cache_preview_has_more": False, "cache_preview_truncated": False}


def test_performance_common_token_20k_search_and_report(db):
    supplier = _supplier(db, "Fornitore Benchmark Residui")
    product = _product(db, "Acqua Benchmark Residui 1 l")
    db.commit()
    invoice = Invoice(
        supplier_id=supplier.id, numero="BENCH-RES-A", data=date(2026, 1, 1),
        imponibile=Decimal("40000"), iva=Decimal("0"), totale=Decimal("40000"),
    )
    db.add(invoice)
    db.flush()
    db.execute(insert(InvoiceRow), [
        {
            "invoice_id": invoice.id, "product_id": product.id,
            "descrizione_originale": product.nome_canonico,
            "descrizione_normalizzata": product.nome_normalizzato,
            "quantita": Decimal("1"), "unita_originale": "PZ", "unita_normalizzata": "pz",
            "prezzo_unitario": Decimal("2"), "prezzo_normalizzato": Decimal("2"),
            "totale_riga": Decimal("2"), "confidence": Decimal("1"),
        }
        for _ in range(20000)
    ])
    db.flush()
    row_ids = [row_id for (row_id,) in db.query(InvoiceRow.id).all()]
    db.execute(insert(InvoiceRowMatch), [
        {
            "invoice_row_id": row_id, "product_id": product.id, "status": "confirmed",
            "method": "human", "score": Decimal("1"), "evidence_json": "{}",
        }
        for row_id in row_ids
    ])
    set_product_identity_mode(db, "on")
    db.commit()

    started = time.perf_counter()
    page = invoice_search_page(db, "acqua", limit=50)
    search_elapsed = time.perf_counter() - started
    assert page["total"] == 20000
    assert page["summary_reliable"]["rows"] == 20000
    assert len(page["results"]) == 50

    started = time.perf_counter()
    report = historical_product_report(db, "acqua benchmark residui")
    report_elapsed = time.perf_counter() - started
    assert report["summary"]["average_price"] == 2.0
    assert report["identity"]["included_rows"] == 20000
    assert report["identity"]["excluded_rows"] == 0
    assert report["sources"]["local_truncated"] is False
    print(
        f"BENCHMARK_RESIDUALS_A search_20k={search_elapsed:.3f}s "
        f"report_20k={report_elapsed:.3f}s"
    )
    # Soglie larghe anti-regressione; i tempi reali sono stampati sopra.
    assert search_elapsed < 10
    assert report_elapsed < 10
