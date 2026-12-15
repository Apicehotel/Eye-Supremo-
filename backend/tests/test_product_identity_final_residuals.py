"""Residui verifica finale PR #152. Solo dati inventati."""
import io
import json
import math
import time
import uuid
from datetime import date
from decimal import Decimal

from app.agent_orchestrator import (
    _merge_selector_reports,
    _report_from_rows,
    _row_key,
    _slim_identity,
)
from app.data_quality import build_data_quality_report, data_quality_csv
from app.models import Invoice, InvoiceRow, InvoiceRowMatch, Product, ProductAlias, Supplier
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    config_for_product_or_row,
    identity_coverage_diagnostics,
    mark_local_authoritative,
    validate_central_identity_contract,
)
from app.report_service import historical_product_report
from app.routers import api as api_router
from app.search_index import invoice_search_page
from app.supplier_order_sheet import article_page, build_sheet_views, build_workbook
from app.supplier_orders import build_supplier_orders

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


def _row(db, supplier, description, *, product=None, legacy_product=None, match_status=None,
         total="20.00", price=None, unit="pz", code=None, evidence=None):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"FIN-{_counter}", data=date(2026, 1, 10),
        imponibile=Decimal(total), iva=Decimal("0"), totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    unit_price = Decimal(price if price is not None else total)
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=(legacy_product.id if legacy_product else product.id if product and match_status in {"confirmed", "auto_high"} else None),
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        codice_articolo_fornitore=code,
        codice_articolo_normalizzato=code.upper() if code else None,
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


def _contract(uuid_value=None, **extra):
    contract = {
        "contract_version": "product-identity-v1", "mode": "on", "reliable": True,
        "product_uuid": uuid_value, "candidate_product_uuid": uuid_value,
        "canonical_name": "Prodotto Finale Inventato",
        "candidate_canonical_name": "Prodotto Finale Inventato",
        "identity_state": "confirmed", "product_status": "active",
        "match_status": "confirmed", "match_band": "confirmed",
        "supplier_id_local": 7,
    }
    contract.update(extra)
    return contract


def _local_identity(product_uuid, *, state="confirmed", mode="on"):
    return {
        "mode": mode, "state": state, "match_status": state, "band": state,
        "identity_state": "confirmed",
        "reliable": mode == "on" and state in {"confirmed", "auto_high"},
        "would_be_reliable": state in {"confirmed", "auto_high"},
        "would_include_in_on": state in {"confirmed", "auto_high"},
        "product_uuid": product_uuid, "product_status": "active",
        "identity_state": "confirmed",
        "canonical_name": "Prodotto Finale Inventato",
        "exclusion_reason": None if state in {"confirmed", "auto_high"} else f"identity_{state}",
    }


def test_validator_strict_shapes():
    good_uuid = str(uuid.uuid4())
    assert validate_central_identity_contract(_contract(good_uuid))["reliable"] is True
    for extra in (
        {"supplier_id_local": 0}, {"supplier_id_local": -1},
        {"supplier_id_local": True}, {"supplier_id_local": "7"},
        {"product_uuid": "00000000-0000-0000-0000-000000000000",
         "candidate_product_uuid": "00000000-0000-0000-0000-000000000000"},
        {"canonical_name": "  "},
        {"identity_state": "provisional"}, {"identity_state": "legacy"},
        {"match_score": math.inf}, {"match_score": math.nan},
        {"match_score": True}, {"match_score": 1.5},
        {"product_status": "archived"},
    ):
        result = validate_central_identity_contract(_contract(good_uuid, **extra))
        assert result["reliable"] is False, extra
        assert result["product_uuid"] is None
    archived = validate_central_identity_contract(_contract(good_uuid, product_status="archived"))
    assert archived["state"] == "archived"
    assert archived["exclusion_reason"] == "identity_archived"
    for status in ("conflict", "rejected", "unknown"):
        result = validate_central_identity_contract(_contract(
            None, reliable=False, would_be_reliable=True,
            candidate_product_uuid=good_uuid, match_status=status, match_band=status,
        ))
        assert result["would_be_reliable"] is False
    shadow = validate_central_identity_contract(_contract(
        None, mode="shadow", reliable=False, would_be_reliable=True,
        candidate_product_uuid=good_uuid,
    ))
    assert shadow["would_be_reliable"] is True
    assert shadow["would_include_in_on"] is True  # preview applicata, mai economica in shadow
    suggested = validate_central_identity_contract(_contract(
        None, reliable=False, would_be_reliable=True,
        candidate_product_uuid=good_uuid, match_status="suggested", match_band="auto_high",
    ))
    assert suggested["would_be_reliable"] is True
    assert suggested["would_include_in_on"] is False
    assert suggested["state"] == "suggested"


def test_ask_unvalidated_identity_dict_never_economic():
    product_uuid = str(uuid.uuid4())
    for source in ("sqlite-cache", "supabase", "cache", "central", None):
        row = {"source": source, "identity": _local_identity(product_uuid)}
        slim = _slim_identity(row, identity_mode="on")
        assert slim["reliable"] is False
        assert slim["would_include_in_on"] is False
        assert slim["product_uuid"] is None
    for state in ("conflict", "rejected", "archived", "suggested"):
        row = {"source": "supabase", "identity": _local_identity(product_uuid, state=state)}
        slim = _slim_identity(row, identity_mode="on")
        assert slim["state"] == state
        assert slim["reliable"] is False
    report = _report_from_rows([
        {"supplier": "Cache", "description": "Prodotto Finale", "date": "2026-01-01",
         "unit": "pz", "unit_price": 1, "row_total": 1, "source": "sqlite-cache",
         "identity": _local_identity(product_uuid)},
        mark_local_authoritative({"supplier": "Locale", "description": "Prodotto Finale", "date": "2026-01-02",
         "unit": "pz", "unit_price": 10, "row_total": 10, "source": "local",
         "identity": _local_identity(product_uuid)}),
        {"supplier": "Centrale", "description": "Prodotto Finale", "date": "2026-01-03",
         "unit": "pz", "unit_price": 20, "row_total": 20, "source": "supabase",
         "product_identity": _contract(product_uuid)},
    ], "prodotto finale", identity_mode="on")
    assert report["summary"]["average_price"] == 15.0
    assert report["identity"]["included_rows"] == 2
    assert report["identity"]["excluded_rows"] == 1


def test_ask_shadow_preview_alias_only_and_dominant_preview_pool():
    product_uuid = str(uuid.uuid4())
    rows = [mark_local_authoritative(row) for row in [
        {"supplier": "Legacy", "description": "Prodotto Finale", "date": "2026-01-01",
         "unit": "kg", "unit_price": 100, "row_total": 100, "source": "local",
         "identity": _local_identity(product_uuid, state="unknown", mode="shadow")},
        {"supplier": "Alias", "description": "Alias Solo Finale", "date": "2026-01-02",
         "unit": "pz", "unit_price": 10, "row_total": 10, "source": "local",
         "preview_only": True,
         "identity": _local_identity(product_uuid, mode="shadow")},
        {"supplier": "Alias2", "description": "Alias Solo Finale", "date": "2026-01-03",
         "unit": "pz", "unit_price": 20, "row_total": 20, "source": "local",
         "preview_only": True,
         "identity": _local_identity(product_uuid, mode="shadow")},
    ]]
    report = _report_from_rows(rows, "prodotto finale", identity_mode="shadow")
    # Legacy shadow invariato: solo riga kg nei numeri.
    assert report["summary"]["unit"] == "kg"
    assert report["summary"]["average_price"] == 100.0
    # Preview prevede on: pool pz alias-only incluso.
    assert report["identity"]["included_rows"] == 2
    assert report["identity"]["included_absolute_spend_eur"] == 30.0


def test_ask_selector_uuid_unit_and_dedupe_and_cap_totals():
    uuid_a, uuid_b = str(uuid.uuid4()), str(uuid.uuid4())
    rows = []
    for supplier, unit, price, product_uuid in (
        ("A", "pz", 10, uuid_a), ("A", "kg", 100, uuid_a),
        ("B", "pz", 20, uuid_b), ("B", "kg", 200, uuid_b),
    ):
        rows.append(mark_local_authoritative({
            "supplier": supplier, "description": "Prodotto Finale", "date": "2026-01-01",
            "unit": unit, "unit_price": price, "row_total": price, "source": "local",
            "identity": _local_identity(product_uuid),
        }))
    report = _report_from_rows(rows, "prodotto finale", identity_mode="on")
    matches = {(m["product_uuid"], m["unit"]): m for m in report["identity_matches"]}
    assert len(matches) == 4
    assert matches[(uuid_a, "pz")]["avg_price"] == 10.0
    assert matches[(uuid_a, "kg")]["avg_price"] == 100.0
    merged = _merge_selector_reports(report, report)
    # Stesso insieme: totale esclusi/purchases/spesa/media non raddoppiati.
    assert merged["excluded_points_total"] == report["excluded_points_total"]
    merged_matches = {(m["product_uuid"], m["unit"]): m for m in merged["identity_matches"]}
    assert merged_matches[(uuid_a, "pz")]["purchases"] == 1
    assert merged_matches[(uuid_a, "pz")]["avg_price"] == 10.0
    assert merged_matches[(uuid_a, "pz")]["total_spend_eur"] == 10.0
    # Codice fornitore diverso non duplica; quantità/prezzo distinguono
    # occorrenze a pari spesa (2x5 != 1x10), linee identiche per conteggio.
    base = {"supplier": "A", "invoice": "1", "date": "2026-01-01",
            "description": "Prodotto", "quantity": 1, "unit": "pz",
            "unit_price": 10, "row_total": 10, "supplier_code": "X1"}
    assert _row_key(base) == _row_key({**base, "supplier_code": "X2"})
    assert _row_key(base) != _row_key({**base, "quantity": 2, "unit_price": 5})
    assert _row_key(base) != _row_key({**base, "row_total": 20})
    # Cap esclusi: totali reali oltre cap da sorgenti distinte.
    def selector_report(prefix, total):
        return {
            "identity": {"mode": "on"}, "identity_matches": [],
            "excluded_identity_points": [
                {"row_id": f"{prefix}-{i}", "source": "cache", "spend_eur": 1,
                 "identity": {"state": "unknown"}}
                for i in range(500)
            ],
            "excluded_points_total": total,
        }
    merged_cap = _merge_selector_reports(selector_report("a", 600), selector_report("b", 700))
    assert merged_cap["excluded_points_total"] == 1300
    assert merged_cap["excluded_points_returned"] == 500
    assert merged_cap["excluded_points_truncated"] is True


def test_ask_finite_price_spend():
    product_uuid = str(uuid.uuid4())
    rows = [mark_local_authoritative(row) for row in [
        {"supplier": "A", "description": "Prodotto Finale", "date": "2026-01-01",
         "unit": "pz", "unit_price": math.inf, "row_total": math.nan, "source": "local",
         "identity": _local_identity(product_uuid)},
        {"supplier": "B", "description": "Prodotto Finale", "date": "2026-01-02",
         "unit": "pz", "unit_price": True, "row_total": True, "source": "local",
         "identity": _local_identity(product_uuid)},
        {"supplier": "C", "description": "Prodotto Finale", "date": "2026-01-03",
         "unit": "pz", "unit_price": 10, "row_total": 10, "source": "local",
         "identity": _local_identity(product_uuid)},
    ]]
    report = _report_from_rows(rows, "prodotto finale", identity_mode="on")
    assert report["summary"]["average_price"] == 10.0
    assert report["identity"]["included_rows"] == 1
    assert report["identity"]["excluded_rows"] == 2


def test_report_shadow_alias_only_preview_and_code_other_unknown(db):
    supplier = _supplier(db, "Fornitore Finale Report")
    product = _product(db, "Prodotto Finale Report")
    other = _product(db, "Altro Prodotto Finale")
    _alias(db, product, "Alias Finale Report", supplier=supplier, code="FIN1")
    _row(db, supplier, "Descrizione Legacy Finale", legacy_product=product,
         match_status="unknown", total="100.00", unit="kg")
    _row(db, supplier, "Alias Finale Report", product=product,
         match_status="confirmed", total="10.00", unit="pz", code="FIN1")
    _row(db, supplier, "Alias Finale Report", product=product,
         match_status="confirmed", total="20.00", unit="pz", code="FIN1")
    set_product_identity_mode(db, "shadow")
    db.commit()
    report = historical_product_report(db, "alias finale report")
    assert report["identity"]["included_rows"] == 2
    assert report["identity"]["preview_comparison_unit"] == "pz"

    # Codice verso altro prodotto / ignoto / rifiutato: dichiarato, non esatto.
    _row(db, supplier, "Riga Altro Codice", product=other,
         match_status="confirmed", total="5.00", code="FIN1")
    _row(db, supplier, "Riga Codice Ignota", match_status="unknown",
         total="6.00", code="FIN1")
    _row(db, supplier, "Riga Codice Rifiutata", product=product,
         match_status="rejected", total="7.00", code="FIN1")
    set_product_identity_mode(db, "on")
    db.commit()
    search = invoice_search_page(db, "FIN1", limit=50)
    reasons = {
        (r["description"], (r.get("identity") or {}).get("search_reason"))
        for r in search["results"]
    }
    assert ("Riga Altro Codice", "supplier_code_other_product") in reasons
    assert any(desc == "Riga Codice Ignota" for desc, _ in reasons)
    assert not any(
        desc in {"Riga Altro Codice", "Riga Codice Ignota", "Riga Codice Rifiutata"}
        and reason == "supplier_code_exact"
        for desc, reason in reasons
    )
    assert search["identity_candidate_limit"] == 50
    assert search["identity_candidate_rows_limit"] == 1000
    assert "ordering" in search["identity"]
    assert "summary_scope" in search["identity"]


def test_catalog_homonyms_no_name_attribution_dedupe_before_pagination(db):
    local = _product(db, "Omonimo Finale")
    set_product_identity_mode(db, "on")
    db.commit()
    pool = [
        {"nome_canonico": "Omonimo Finale", "marca": "Marca A", "purchases": 5,
         "avg_price": 10, "catalog_key": "fingerprint:a", "stable_key": "fingerprint:a"},
        {"nome_canonico": "Omonimo Finale", "marca": "Marca B", "purchases": 7,
         "avg_price": 20, "catalog_key": "fingerprint:b", "stable_key": "fingerprint:b"},
        {"nome_canonico": "Omonimo Finale", "marca": "Marca A", "purchases": 5,
         "avg_price": 10, "catalog_key": "fingerprint:a", "stable_key": "fingerprint:a"},
    ]
    deduped = api_router._dedupe_catalog_pool(db, [dict(item) for item in pool])
    assert len(deduped) == 2
    enriched = api_router._enrich_catalog_identity(db, [dict(item) for item in deduped], "omonimo finale", add_alias_candidates=False)
    assert len(enriched) == 2
    for item in enriched:
        assert item["identity"]["canonical_name_ambiguous"] is True
        assert item.get("product_uuid") in (None, "")
        assert item["purchases"] == 0
        assert item["purchases_unverified"] in (5, 7)
    assert local.uuid not in {item.get("product_uuid") for item in enriched}


def test_config_tracking_ambiguous_active_archived_rejected(client, db):
    active = _product(db, "Omonimo Config Finale")
    _product(db, "Omonimo Config Finale", status="archived")
    db.commit()
    response = client.put("/api/product-config", json={
        "source_name": "Omonimo Config Finale", "configured_name": "Nome Nuovo",
    })
    assert response.status_code == 400
    response = client.put("/api/product-tracking", json={
        "source_name": "Omonimo Config Finale", "enabled": True,
    })
    assert response.status_code == 400
    # Riferimento univoco attivo funziona e non tocca l'archiviato.
    response = client.put("/api/product-config", json={
        "source_name": "Omonimo Config Finale", "product_uuid": active.uuid,
        "configured_name": "Nome Attivo",
    })
    assert response.status_code == 200
    configs = client.get("/api/product-config").json()
    assert configs[f"product:{active.uuid}"]["configured_name"] == "Nome Attivo"
    assert "Omonimo Config Finale" not in configs


def test_detail_history_reliable_excludes_other_product(client, db):
    supplier = _supplier(db, "Fornitore Dettaglio Finale")
    product = _product(db, "Prodotto Dettaglio Finale")
    other = _product(db, "Altro Dettaglio Finale")
    _row(db, supplier, "Riga Buona", product=product, match_status="confirmed", total="10.00")
    _row(db, supplier, "Riga Altro", legacy_product=product, product=other,
         match_status="confirmed", total="99.00")
    set_product_identity_mode(db, "on")
    db.commit()
    detail = client.get(f"/api/products/{product.id}").json()
    assert [row["description"] for row in detail["history_reliable"]] == ["Riga Buona"]
    excluded = {row["description"]: row["identity"]["exclusion_reason"] for row in detail["history_excluded"]}
    assert excluded["Riga Altro"] == "identity_other_product"
    assert detail["history"][0]["invoice_date"]
    assert detail["history"][0]["supplier_name"]


def test_register_identity_orders_and_sheet_and_excel():
    uuid_a = str(uuid.uuid4())
    invoice = {
        "supplier_id": 7, "supplier_name": "Fornitore Registro Finale",
        "invoice_number": "R1", "invoice_date": "2026-01-10", "total": 30,
        "taxable": 30, "vat": 0, "source": "local",
        "identity_provenance": "local_code",
        "rows": [
            {"original_description": "Articolo Registro", "quantity": 1,
             "unit_price": 10, "line_total": 10, "original_unit": "PZ",
             "normalized_unit": "pz", "analysis_status": "product",
             "supplier_code": "REG1", "identity": _local_identity(uuid_a)},
            {"original_description": "Articolo Suggerito", "quantity": 1,
             "unit_price": 20, "line_total": 20, "original_unit": "PZ",
             "normalized_unit": "pz", "analysis_status": "product",
             "supplier_code": "REG2",
             "identity": {**_local_identity(uuid_a, state="suggested"),
                          "candidate_product_uuid": uuid_a, "product_uuid": None}},
        ],
    }
    built = build_supplier_orders([invoice], identity_mode="on")
    register = built["invoices"][0]
    assert register["identity_states"] == {"confirmed": 1, "suggested": 1}
    assert register["identity_review_rows"] == 1
    assert register["identity"]["state"] == "mixed"
    off = build_supplier_orders([invoice], identity_mode="off")
    assert off["invoices"][0]["identity"]["state"] == "legacy"
    assert off["invoices"][0]["identity_review_rows"] == 0

    data = {
        "movements": [{
            "article": "Articolo Foglio", "quantity": 2, "unit": "PZ",
            "order_date": "2026-01-10", "code": "FOG1", "order_number": "",
            "invoice_number": "R1", "invoice_date": "2026-01-10",
            "document_type": "Fattura", "note": "", "origin_row": 2,
        }, {
            "article": "Articolo Foglio", "quantity": 3, "unit": "CT",
            "order_date": "2026-01-11", "code": "FOG1", "order_number": "",
            "invoice_number": "R1", "invoice_date": "2026-01-11",
            "document_type": "Fattura", "note": "", "origin_row": 3,
        }],
        "prices": [{
            "invoice_date": "2026-01-10", "invoice_number": "R1", "ddt_date": None,
            "doc_type": "Fattura", "code": "FOG1", "description": "Articolo Foglio",
            "quantity": 2, "unit": "PZ", "unit_price": 10, "line_total": 20,
            "vat_rate": 22, "origin_row": 6, "xml_file": "x.xml", "invoice_line": 1,
        }],
        "invoices": [{
            "invoice_date": "2026-01-10", "invoice_number": "R1", "ddt_date": None,
            "doc_type": "Fattura", "vat": 0, "total": 20, "xml_file": "x.xml",
        }],
    }
    identity_map = {"code:FOG1\x1farticolo foglio": _local_identity(uuid_a)}
    views = build_sheet_views(data, identity_by_key=identity_map, identity_mode="on")
    assert views["identity"]["applied"] is True
    assert views["invoices"][0]["identity_states"] == {"confirmed": 1}
    assert views["invoices"][0]["identity_review_rows"] == 0
    page = article_page(data, "FOG1", identity_by_key=identity_map,
                        identity_mode="shadow", key_type="code")
    assert page["mixed_units"] is True
    assert page["quantities_by_unit"]["pz"]["net_quantity"] == 2
    assert page["quantities_by_unit"]["ct"]["net_quantity"] == 3
    assert page["legacy_net_quantity"] == 5
    started = time.perf_counter()
    content = build_workbook(views, "Fornitore Registro Finale")
    assert time.perf_counter() - started < 5
    import openpyxl
    workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True)
    headers = [cell.value for cell in next(workbook["Fatture ricevute"].iter_rows(min_row=1, max_row=1))]
    assert "Modalità identità" in headers
    assert "Stato identità" in headers
    assert "Ambito export" in headers
    assert "Righe identità da verificare" in headers


def test_config_legacy_canonical_precedence_and_diagnostics_csv(db):
    product = _product(db, "Canonico Finale Config")
    configs = {
        "Canonico Finale Config": {"configured_name": "Da Canonico", "pieces_per_pack": 6},
        "Descrizione Sorgente Finale": {"configured_name": "Da Descrizione", "pieces_per_pack": 12},
    }
    config = config_for_product_or_row(
        db, configs, product=product,
        description="Descrizione Sorgente Finale", allow_stable=False,
    )
    assert config["configured_name"] == "Da Canonico"

    supplier = _supplier(db, "Fornitore Diagnostica Finale")
    _row(db, supplier, "Prodotto Diagnostica Finale", product=product,
         match_status="suggested", total="10.00",
         evidence={"band": "auto_high"})
    db.commit()
    coverage = identity_coverage_diagnostics(db)
    assert coverage["mode"] == "off"
    assert coverage["excluded_are_preview"] is True
    assert coverage["suggested_rows"] == 1
    assert coverage["would_include_rows"] == 0
    assert coverage["legacy_included_rows"] == coverage["total_rows"]
    assert "decisions" in coverage
    csv_text = data_quality_csv(build_data_quality_report(db))
    assert "suggested_rows" in csv_text
    assert "decisions_total" in csv_text
    assert "coverage_basis" in csv_text
    assert "aliases_by_status_and_validity" in csv_text or "aliases_by_validity_state" in csv_text
