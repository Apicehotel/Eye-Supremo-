"""Regressioni revisione PR #152. Solo dati inventati."""
import asyncio
import json
import time
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import insert

from app.agent_orchestrator import _report_from_rows, _slim_historical, _slim_invoice_rows
from app.data_quality import build_data_quality_report
from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductConfig,
    ProductTracking,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    central_identity_contract,
    identity_coverage_diagnostics,
    mark_local_authoritative,
    stable_product_configs,
    stable_product_tracking,
    validate_central_identity_contract,
)
from app.report_service import historical_product_report
from app.search_index import invoice_search, invoice_search_page
from app.supplier_order_sheet import article_page, build_sheet_views
from app.supplier_orders import build_supplier_orders, sheet_identity_map

_counter = 0


def _supplier(db, name):
    item = Supplier(ragione_sociale=name)
    db.add(item); db.flush(); return item


def _product(db, name, **kwargs):
    item = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source=kwargs.pop("source", "manual"),
        **kwargs,
    )
    db.add(item); db.flush(); return item


def _alias(db, product, description, *, supplier=None, code=None, status="confirmed", scope=None, valid_from=None, valid_to=None):
    item = ProductAlias(
        product_id=product.id,
        supplier_id=supplier.id if supplier else None,
        descrizione=description,
        normalized=normalize_text(description),
        supplier_code=code,
        supplier_code_normalized=code.upper() if code else None,
        scope=scope or ("supplier" if supplier else "global"),
        status=status,
        confirmed=status == "confirmed",
        method="human" if status == "confirmed" else "matcher",
        score=Decimal("1") if status == "confirmed" else Decimal("0.8"),
        valid_from=valid_from,
        valid_to=valid_to,
    )
    db.add(item); db.flush(); return item


def _row(db, supplier, description, *, product=None, match_status=None, code=None, total="20.00", unit="pz", evidence=None, policy=None):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"REV-{_counter}", data=date(2026, 1, 10),
        imponibile=Decimal(total), iva=Decimal("0"), totale=Decimal(total),
    )
    db.add(invoice); db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product.id if product and match_status in {"confirmed", "auto_high", "legacy_unknown"} else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        codice_articolo_fornitore=code,
        codice_articolo_normalizzato=code.upper() if code else None,
        quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit,
        prezzo_unitario=Decimal(total), prezzo_normalizzato=Decimal(total),
        totale_riga=Decimal(total), confidence=Decimal("1"),
    )
    db.add(row); db.flush()
    if match_status:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id if product else None,
            status=match_status, method="human" if match_status == "confirmed" else "matcher",
            score=Decimal("1") if match_status == "confirmed" else Decimal("0.9"),
            evidence_json=json.dumps(evidence or {}),
        )); db.flush()
    if policy:
        db.add(InvoiceRowPolicy(row_id=row.id, analysis_status=policy)); db.flush()
    return row


def _summary_numbers(report):
    return (
        report["summary"]["average_price"],
        report["summary"]["best_supplier"],
        [(b["supplier"], b["unit"], b["average_price"], b["observations"]) for b in report["suppliers"]],
    )


def test_shadow_and_off_report_numbers_identical_and_stable_config_ignored(db):
    supplier = _supplier(db, "Fornitore Revisione A")
    product = _product(db, "Prodotto Revisione 100 g")
    _alias(db, product, "ALIAS OPACO REVISIONE", supplier=supplier, code="REV1")
    _row(db, supplier, "Prodotto Revisione 100 g", total="20.00")
    _row(db, supplier, "DESCRIZIONE OPACA", product=product, match_status="suggested", total="10.00", evidence={"band": "auto_high"})
    db.add(ProductConfig(product_id=product.id, pieces_per_pack=Decimal("10"), normalization_unit="pz", source_name_legacy="product:stable"))
    db.commit()

    off = historical_product_report(db, "Prodotto Revisione 100 g", product_uuid=product.uuid)
    set_product_identity_mode(db, "shadow"); db.commit()
    shadow = historical_product_report(db, "Prodotto Revisione 100 g", product_uuid=product.uuid)
    assert _summary_numbers(shadow) == _summary_numbers(off)
    assert shadow["summary"]["average_price"] == 20.0
    assert shadow["identity"]["excluded_are_preview"] is True
    assert all(not p["identity"]["reliable"] for b in shadow["suppliers"] for p in b["points"])


def test_on_generic_multi_uuid_selector_and_ask_contract_validation(db):
    supplier = _supplier(db, "Fornitore Revisione B")
    fragola = _product(db, "Succo Revisione Fragola", gusto="fragola")
    pera = _product(db, "Succo Revisione Pera", gusto="pera")
    _row(db, supplier, "Succo Revisione Fragola", product=fragola, match_status="confirmed", total="10.00")
    _row(db, supplier, "Succo Revisione Pera", product=pera, match_status="confirmed", total="30.00")
    set_product_identity_mode(db, "on"); db.commit()

    report = historical_product_report(db, "succo revisione")
    assert report["summary"] is None
    assert {m["product_uuid"] for m in report["identity_matches"]} == {fragola.uuid, pera.uuid}
    assert report["identity"]["excluded"][0]["reason"] == "identity_multiple_candidates"

    stale = {
        "contract_version": "bogus", "mode": "shadow", "reliable": True,
        "product_uuid": fragola.uuid, "match_status": "suggested", "match_band": "suggested",
        "identity_state": "confirmed", "product_status": "active",
    }
    assert validate_central_identity_contract(stale)["reliable"] is False
    ask = _report_from_rows([
        {"supplier": "A", "description": "Succo", "date": "2026-01-01", "unit": "pz", "unit_price": 10, "row_total": 10, "product_identity": stale},
        mark_local_authoritative({"supplier": "B", "description": "Succo", "date": "2026-01-02", "unit": "pz", "unit_price": 30, "row_total": 30, "source": "local",
         "identity": {"mode": "on", "state": "confirmed", "band": "confirmed", "match_status": "confirmed", "product_status": "active", "identity_state": "confirmed", "reliable": True, "applied": True, "would_be_reliable": True, "would_include_in_on": True, "exclusion_reason": None, "product_uuid": pera.uuid, "canonical_name": pera.nome_canonico}}),
    ], "succo", identity_mode="on")
    assert ask["summary"]["average_price"] == 30.0
    assert ask["identity"]["excluded_rows"] == 1
    assert _slim_invoice_rows([mark_local_authoritative({"source": "local", "identity": {"mode": "on", "state": "confirmed", "band": "confirmed", "match_status": "confirmed", "product_status": "active", "identity_state": "confirmed", "reliable": True, "applied": True, "would_be_reliable": True, "would_include_in_on": True, "exclusion_reason": None, "product_uuid": pera.uuid, "canonical_name": pera.nome_canonico}})], identity_mode="on")[0]["identity"]["product_uuid"] == pera.uuid
    # La sola stringa source=local in un payload non è provenienza.
    assert _slim_invoice_rows([{"source": "local", "identity_source": "local_authoritative", "identity": {"mode": "on", "state": "confirmed", "band": "confirmed", "match_status": "confirmed", "product_status": "active", "identity_state": "confirmed", "reliable": True, "applied": True, "would_be_reliable": True, "would_include_in_on": True, "exclusion_reason": None, "product_uuid": pera.uuid, "canonical_name": pera.nome_canonico, "source": "local_authoritative"}}], identity_mode="on")[0]["identity"]["product_uuid"] is None
    assert _slim_historical(report)["identity_matches"]


def test_on_central_fallback_unverified_and_explicit_bogus_terminal(db, monkeypatch):
    from app.routers import reports_eye

    set_product_identity_mode(db, "on"); db.commit()
    calls = {"page": 0}

    async def page(term, limit=2000):
        calls["page"] += 1
        return {"items": [{"nome_canonico": "Prodotto Centrale Inventato", "purchases": 2}]}

    async def detail(name):
        return {"history": [
            {"invoice_number": "F1", "invoice_date": "2026-01-01", "supplier_name": "A", "unit_price": 10, "normalized_price": 10, "normalized_unit": "pz", "quantity": 2, "source_hash": "h1"},
            {"invoice_number": "F2", "invoice_date": "2026-01-02", "supplier_name": "B", "unit_price": 100, "normalized_price": 100, "normalized_unit": "pz", "quantity": 1, "source_hash": "h2"},
        ]}

    monkeypatch.setattr(reports_eye, "central_product_page", page)
    monkeypatch.setattr(reports_eye, "central_product_detail", detail)
    result = asyncio.run(reports_eye.history_product("prodotto centrale inventato", db=db))
    assert result["summary"] is None
    assert result["identity"]["included_rows"] == 0
    assert result["identity"]["excluded_absolute_spend_eur"] == 120.0
    assert len(result["excluded_identity_points"]) == 2

    calls_before = calls["page"]
    bogus = asyncio.run(reports_eye.history_product("prodotto centrale inventato", product_uuid="bogus", db=db))
    assert bogus["summary"] is None
    assert bogus["identity"]["source"] == "explicit_product_not_found"
    assert calls["page"] == calls_before


def test_catalog_homonyms_archived_units_and_predecessor(client, db):
    supplier = _supplier(db, "Fornitore Catalogo Revisione")
    first = _product(db, "Prodotto Omonimo Revisione", gusto="fragola")
    second = _product(db, "Prodotto Omonimo Revisione", gusto="pera")
    archived = _product(db, "Prodotto Archiviato Revisione", status="archived")
    successor = _product(db, "Prodotto Successore Revisione")
    predecessor = _product(db, "Prodotto Predecessore Revisione", status="merged", merged_into_id=successor.id)
    _alias(db, first, "OMONIMO FRAGOLA", supplier=supplier, code="OM1")
    _alias(db, second, "OMONIMO PERA", supplier=supplier, code="OM2")
    _row(db, supplier, "OMONIMO FRAGOLA", product=first, match_status="confirmed", code="OM1", total="10.00")
    _row(db, supplier, "OMONIMO PERA", product=second, match_status="confirmed", code="OM2", total="30.00")
    _row(db, supplier, "Prodotto Successore Revisione", product=successor, match_status="confirmed", total="10.00")
    _row(db, supplier, "Prodotto Predecessore Revisione", product=predecessor, match_status="confirmed", total="12.00")
    _row(db, supplier, "Prodotto Successore Revisione", product=successor, match_status="confirmed", total="30.00", unit="kg")
    set_product_identity_mode(db, "on"); db.commit()

    items = client.get("/api/products", params={"q": "Prodotto Omonimo Revisione", "limit": 50}).json()
    assert {first.uuid, second.uuid} <= {item.get("product_uuid") for item in items}
    archived_items = client.get("/api/products", params={"q": "Prodotto Archiviato Revisione", "limit": 50}).json()
    assert archived.uuid not in {item.get("product_uuid") for item in archived_items}
    successor_items = client.get("/api/products", params={"q": "Prodotto Successore Revisione", "limit": 50}).json()
    successor_item = next(item for item in successor_items if item.get("product_uuid") == successor.uuid)
    assert successor_item["purchases"] == 2
    assert successor_item["purchases_all_units"] == 3
    assert successor_item["avg_price"] == 11.0


def test_search_code_only_matching_rows_and_separate_summary(db):
    supplier = _supplier(db, "Fornitore Ricerca Revisione")
    other = _supplier(db, "Altro Ricerca Revisione")
    product = _product(db, "Prodotto Ricerca Revisione")
    _alias(db, product, "ALIAS RICERCA", supplier=supplier, code="COD1")
    good = _row(db, supplier, "DESCRIZIONE OPACA", product=product, match_status="confirmed", code="COD1", total="10.00")
    _row(db, supplier, "DESCRIZIONE SENZA CODICE", product=product, match_status="confirmed", total="11.00")
    _row(db, supplier, "RIGA RIFIUTATA", product=product, match_status="rejected", code="COD1", total="12.00")
    unknown = _row(db, supplier, "RIGA IGNOTA CODICE", code="COD1", total="13.00")
    _row(db, other, "ALTRO FORNITORE CODICE", code="COD1", total="14.00")
    set_product_identity_mode(db, "on"); db.commit()

    results = invoice_search(db, "COD1")
    by_id = {item["row_id"]: item for item in results}
    assert good.id in by_id and unknown.id in by_id
    assert all(item["supplier"] == supplier.ragione_sociale for item in results)
    assert all(item["identity"].get("search_reason") != "supplier_code_exact" or item["identity"]["state"] == "confirmed" for item in results)
    page = invoice_search_page(db, "COD1")
    assert page["summary_reliable"]["rows"] == 1
    assert page["summary_unverified"]["rows"] >= 1


def test_orders_do_not_fuse_states_units_or_supplier_key(db):
    invoices = [{
        "supplier_id": 5, "supplier_name": "Fornitore Ordini Revisione", "invoice_number": "1",
        "invoice_date": "2026-01-01", "total": 60,
        "source": "local", "identity_provenance": "local_code",
        "rows": [
            {"original_description": "Articolo A", "quantity": 1, "unit_price": 10, "line_total": 10, "original_unit": "pz",
             "identity": {"mode": "on", "state": "suggested", "reliable": False, "supplier_id": 5, "supplier_code": "X1", "supplier_code_normalized": "X1", "product_uuid": "uuid-a"}},
            {"original_description": "Articolo B", "quantity": 1, "unit_price": 20, "line_total": 20, "original_unit": "pz",
             "identity": {"mode": "on", "state": "rejected", "reliable": False, "supplier_id": 5, "supplier_code": "X1", "supplier_code_normalized": "X1", "product_uuid": "uuid-b"}},
            {"original_description": "Articolo C", "quantity": 1, "unit_price": 30, "line_total": 30, "original_unit": "pz",
             "identity": {"mode": "on", "state": "conflict", "reliable": False, "supplier_id": 5, "supplier_code": "X1", "supplier_code_normalized": "X1", "product_uuid": "uuid-c"}},
        ],
    }]
    built = build_supplier_orders(invoices, identity_mode="on")
    assert len(built["summary"]) == 3
    assert built["checks"]["identity"]["state"] == "mixed"
    assert built["checks"]["identity"]["needs_review_rows"] == 3

    cache_row = {
        "original_description": "Articolo Ignoto", "quantity": 1, "unit_price": 5, "line_total": 5,
        "supplier_code": "X9", "supplier_code_normalized": "X9",
        "product_identity": {"contract_version": "product-identity-v1", "mode": "on", "reliable": False, "supplier_id_local": 5, "supplier_code": "X9", "supplier_code_normalized": "X9"},
    }
    local = build_supplier_orders([{"supplier_id": 5, "supplier_name": "Fornitore Ordini Revisione", "invoice_number": "2", "invoice_date": "2026-01-02", "total": 5, "rows": [cache_row]}], identity_mode="on")
    cache = build_supplier_orders([{"supplier_name": "Fornitore Ordini Revisione", "invoice_number": "3", "invoice_date": "2026-01-03", "total": 5, "rows": [cache_row]}], identity_mode="on")
    assert local["summary"][0]["key"] == cache["summary"][0]["key"]


def test_sheet_alias_validity_conflicts_and_original_key(db):
    supplier = _supplier(db, "Fornitore Foglio Revisione")
    product_a = _product(db, "Prodotto Foglio A")
    product_b = _product(db, "Prodotto Foglio B")
    archived = _product(db, "Prodotto Foglio Archiviato", status="archived")
    today = date.today()
    _alias(db, product_a, "ARTICOLO SCADUTO", supplier=supplier, code="OLD1", valid_to=today - timedelta(days=1))
    _alias(db, product_a, "ARTICOLO FUTURO", supplier=supplier, code="FUT1", valid_from=today + timedelta(days=1))
    _alias(db, product_a, "DESCRIZIONE CONFLITTO", supplier=supplier, code="CONF1")
    _alias(db, product_b, "DESCRIZIONE CONFLITTO", scope="global")
    _alias(db, product_a, "ARTICOLO RIFIUTATO", supplier=supplier, code="REJ1", status="rejected")
    _alias(db, archived, "ARTICOLO ARCHIVIATO", supplier=supplier, code="ARC1")
    set_product_identity_mode(db, "on"); db.commit()
    data = {"movements": [
        {"origin_row": i, "article": article, "quantity": 1, "unit": "PZ", "order_date": "2026-01-01", "code": code, "order_number": "O", "invoice_number": "F", "invoice_date": "2026-01-02", "document_type": "Fattura", "note": ""}
        for i, (article, code) in enumerate([
            ("ARTICOLO SCADUTO", "OLD1"), ("ARTICOLO FUTURO", "FUT1"),
            ("DESCRIZIONE CONFLITTO", "CONF1"), ("ARTICOLO RIFIUTATO", "REJ1"),
            ("ARTICOLO ARCHIVIATO", "ARC1"),
        ], start=2)
    ], "prices": [], "invoices": []}
    identity = sheet_identity_map(db, supplier.ragione_sociale, data)
    assert identity["OLD1"]["state"] == "expired"
    assert identity["FUT1"]["state"] == "future"
    assert identity["CONF1"]["state"] == "conflict"
    assert identity["REJ1"]["state"] == "rejected"
    assert identity["ARC1"]["state"] == "archived"
    assert all(not item["reliable"] for item in identity.values())
    views = build_sheet_views(data, 2026, identity_by_key=identity, identity_mode="on")
    assert {item["original_key"] for item in views["summary"]} == {"OLD1", "FUT1", "CONF1", "REJ1", "ARC1"}
    assert article_page(data, f"product:{product_a.uuid}", identity_by_key=identity, identity_mode="on")["movements"] == []


def test_config_partial_incoherent_old_keys_and_homonyms(client, db):
    product = _product(db, "Prodotto Config Revisione")
    other = _product(db, "Prodotto Config Revisione")
    db.commit()
    first = client.put("/api/product-config", json={
        "product_uuid": product.uuid, "source_name": product.nome_canonico,
        "configured_name": "Configurato", "manufacturer": "Marca", "category": "Cat",
        "subcategory": "Sub", "pieces_per_pack": 6, "normalization_unit": "pz",
    })
    assert first.status_code == 200
    version = first.json()["version"]
    second = client.put("/api/product-config", json={
        "product_uuid": product.uuid, "configured_name": "Configurato 2",
    })
    assert second.status_code == 200
    assert second.json()["category"] == "Cat"
    assert second.json()["subcategory"] == "Sub"
    assert second.json()["pieces_per_pack"] == 6
    assert second.json()["version"] == version + 1
    bad = client.put("/api/product-config", json={"product_uuid": product.uuid, "product_id": other.id, "configured_name": "X"})
    assert bad.status_code == 400
    bad_type = client.put("/api/product-config", json={"product_id": True, "configured_name": "X"})
    assert bad_type.status_code == 400
    configs = stable_product_configs(db)
    assert product.nome_canonico not in configs  # omonimo: niente chiave nome ambigua
    assert configs[f"product:{product.uuid}"]["pieces_per_pack"] == 6

    tracking = client.put("/api/product-tracking", json={"product_uuid": product.uuid, "enabled": True})
    assert tracking.status_code == 200
    tracked = stable_product_tracking(db)
    assert tracked[f"product:{product.uuid}"]["enabled"] is True
    assert product.nome_canonico not in tracked


def test_diagnostics_archived_suggested_auto_high_and_preview(db):
    supplier = _supplier(db, "Fornitore Diagnostica Revisione")
    active = _product(db, "Prodotto Diagnostica Attivo")
    archived = _product(db, "Prodotto Diagnostica Archiviato", status="archived")
    _row(db, supplier, "Prodotto Diagnostica Attivo", product=active, match_status="suggested", total="10.00", evidence={"band": "auto_high"})
    _row(db, supplier, "Prodotto Diagnostica Archiviato", product=archived, match_status="confirmed", total="100.00")
    _row(db, supplier, "Servizio Diagnostica", product=active, match_status="confirmed", total="999.00", policy="service")
    db.commit()
    coverage = identity_coverage_diagnostics(db)
    assert coverage["mode"] == "off"
    assert coverage["excluded_are_preview"] is True
    assert coverage["included_rows"] == 0
    reasons = {item["reason"] for item in coverage["excluded"]}
    assert {"identity_suggested", "identity_archived"} <= reasons
    assert build_data_quality_report(db)["product_identity_coverage"]["total_rows"] == 2


def test_central_contract_shadow_reliable_false_and_product_status(db):
    supplier = _supplier(db, "Fornitore Contratto Revisione")
    product = _product(db, "Prodotto Contratto Revisione")
    row = _row(db, supplier, "Prodotto Contratto Revisione", product=product, match_status="suggested", total="10.00", evidence={"band": "auto_high"})
    match = db.query(InvoiceRowMatch).filter_by(invoice_row_id=row.id).one()
    contract = central_identity_contract(mode="shadow", row=row, match=match, product=product, supplier=supplier)
    assert contract["reliable"] is False
    assert contract["would_be_reliable"] is True
    assert contract["product_uuid"] is None
    assert contract["candidate_product_uuid"] == product.uuid
    assert contract["product_status"] == "active"
    assert validate_central_identity_contract(contract)["reliable"] is False


def test_performance_catalog_diagnostics_search_orders(db):
    supplier = _supplier(db, "Fornitore Performance Revisione")
    products = [_product(db, f"Acqua Performance Revisione {i}") for i in range(200)]
    db.commit()
    invoice = Invoice(supplier_id=supplier.id, numero="PERF-1", data=date(2026, 1, 1), imponibile=Decimal("10000"), iva=Decimal("0"), totale=Decimal("10000"))
    db.add(invoice); db.flush()
    values = []
    for i in range(5000):
        product = products[i % len(products)]
        values.append({
            "invoice_id": invoice.id, "product_id": product.id,
            "descrizione_originale": product.nome_canonico,
            "descrizione_normalizzata": product.nome_normalizzato,
            "quantita": Decimal("1"), "unita_originale": "PZ", "unita_normalizzata": "pz",
            "prezzo_unitario": Decimal("2"), "prezzo_normalizzato": Decimal("2"),
            "totale_riga": Decimal("2"), "confidence": Decimal("1"),
        })
    db.execute(insert(InvoiceRow), values); db.flush()
    ids = [row_id for (row_id,) in db.query(InvoiceRow.id).all()]
    db.execute(insert(InvoiceRowMatch), [
        {"invoice_row_id": row_id, "product_id": products[i % len(products)].id, "status": "confirmed", "method": "human", "score": Decimal("1"), "evidence_json": "{}"}
        for i, row_id in enumerate(ids)
    ])
    set_product_identity_mode(db, "on"); db.commit()

    started = time.perf_counter(); coverage = identity_coverage_diagnostics(db); diag_elapsed = time.perf_counter() - started
    assert coverage["included_rows"] == 5000
    assert diag_elapsed < 5
    started = time.perf_counter(); page = invoice_search_page(db, "acqua", limit=50); search_elapsed = time.perf_counter() - started
    assert page["total"] >= 50
    assert search_elapsed < 5
    invoices = [{
        "supplier_name": supplier.ragione_sociale, "invoice_number": "PERF-1", "invoice_date": "2026-01-01", "total": 10000,
        "rows": [
            {"original_description": products[i % 200].nome_canonico, "quantity": 1, "unit_price": 2, "line_total": 2,
             "identity": {"mode": "on", "state": "confirmed", "product_status": "active", "reliable": True, "product_uuid": products[i % 200].uuid, "canonical_name": products[i % 200].nome_canonico}}
            for i in range(5000)
        ],
    }]
    started = time.perf_counter(); orders = build_supplier_orders(invoices, identity_mode="on"); orders_elapsed = time.perf_counter() - started
    assert len(orders["summary"]) == 200
    assert orders_elapsed < 5
