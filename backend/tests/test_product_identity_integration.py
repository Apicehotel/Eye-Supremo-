"""Fase 1 PR 4: uso identità in ricerca/catalogo/report/ordini.

Solo dati inventati. Le descrizioni originali non vengono mai riscritte.
"""
import json
import time
from datetime import date
from decimal import Decimal

from sqlalchemy import insert

from app.agent_orchestrator import _report_from_rows
from app.data_quality import build_data_quality_report, data_quality_csv
from app.models import (
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductRelationship,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_import import import_legacy_product_identity
from app.product_identity_integration import central_identity_contract, mark_local_authoritative
from app.report_service import historical_product_report
from app.search_index import invoice_search, invoice_search_page
from app.supplier_order_sheet import article_page, build_sheet_views
from app.supplier_orders import build_supplier_orders, load_local_invoices, sheet_identity_map


def _supplier(db, name):
    supplier = Supplier(ragione_sociale=name)
    db.add(supplier)
    db.flush()
    return supplier


def _product(db, name, **kwargs):
    product = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source=kwargs.pop("source", "manual"),
        **kwargs,
    )
    db.add(product)
    db.flush()
    return product


def _alias(db, product, description, *, supplier=None, code=None, status="confirmed", scope=None):
    alias = ProductAlias(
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
    )
    db.add(alias)
    db.flush()
    return alias


_counter = 0


def _row(db, supplier, description, *, product=None, match_status=None, code=None,
         total="20.00", unit="pz", normalized_unit="pz", invoice_date=date(2026, 1, 10),
         evidence=None):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id,
        numero=f"INV-{_counter}",
        data=invoice_date,
        imponibile=Decimal(total),
        iva=Decimal("0"),
        totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product.id if product and match_status in {"confirmed", "auto_high", "legacy_unknown"} else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        codice_articolo_fornitore=code,
        codice_articolo_normalizzato=code.upper() if code else None,
        quantita=Decimal("1"),
        unita_originale=unit,
        unita_normalizzata=normalized_unit,
        prezzo_unitario=Decimal(total),
        prezzo_normalizzato=Decimal(total),
        totale_riga=Decimal(total),
        confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    if match_status:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id,
            product_id=product.id if product else None,
            status=match_status,
            method="human" if match_status == "confirmed" else "matcher",
            score=Decimal("1") if match_status == "confirmed" else Decimal("0.9"),
            evidence_json=json.dumps(evidence or {}),
        ))
        db.flush()
    return row


def _seed_report(db):
    supplier_a = _supplier(db, "Fornitore Inventato A")
    supplier_b = _supplier(db, "Fornitore Inventato B")
    product = _product(db, "Succo Inventato Fragola 200 ml", marca="Marca Inventata", gusto="fragola")
    variant = _product(db, "Succo Inventato Pera 200 ml", marca="Marca Inventata", gusto="pera")
    _alias(db, product, "SUCCO FRAGOLA XYZ", supplier=supplier_a, code="ABC123")
    _alias(db, variant, "SUCCO PERA XYZ", supplier=supplier_a, code="ABC123")
    _alias(db, product, "SUCCO FRAGOLA SUGGERITO", supplier=supplier_b, code="SUG1", status="suggested")
    confirmed = _row(db, supplier_a, "SUCCO FRAGOLA XYZ", product=product, match_status="confirmed", code="ABC123", total="10.00")
    auto = _row(db, supplier_b, "Succo Inventato Fragola 200 ml", product=product, match_status="auto_high", total="12.00", invoice_date=date(2026, 2, 10))
    suggested = _row(db, supplier_b, "SUCCO FRAGOLA SUGGERITO", product=product, match_status="suggested", code="SUG1", total="100.00", invoice_date=date(2026, 3, 10))
    unknown = _row(db, supplier_b, "Succo Inventato Fragola 200 ml sconosciuto", total="50.00", invoice_date=date(2026, 3, 11))
    other_unit = _row(db, supplier_a, "SUCCO FRAGOLA XYZ", product=product, match_status="confirmed", code="ABC123", total="30.00", unit="kg", normalized_unit="kg", invoice_date=date(2026, 4, 10))
    variant_row = _row(db, supplier_a, "SUCCO PERA XYZ", product=variant, match_status="confirmed", code="ABC123", total="9.00")
    db.commit()
    return supplier_a, supplier_b, product, variant, [confirmed, auto, suggested, unknown, other_unit, variant_row]


def test_search_off_shadow_on_alias_and_supplier_code(db):
    supplier_a, _supplier_b, product, _variant, rows = _seed_report(db)

    off = invoice_search(db, "ABC123")
    assert all("identity" not in item for item in off)

    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow = invoice_search_page(db, "SUCCO FRAGOLA XYZ")
    assert shadow["identity"]["mode"] == "shadow"
    assert shadow["identity"]["economic_effect"] == "declared_only"
    assert any(item["identity"]["state"] == "confirmed" for item in shadow["results"])

    set_product_identity_mode(db, "on")
    db.commit()
    by_alias = invoice_search(db, "SUCCO FRAGOLA XYZ")
    assert by_alias
    assert by_alias[0]["identity"]["product_uuid"] == product.uuid
    assert by_alias[0]["supplier_code"] == "ABC123"

    # Stesso codice, fornitori/prodotti diversi: la ricerca per codice li
    # dichiara separati per fornitore/prodotto, non li fonde.
    by_code = invoice_search(db, "ABC123")
    uuids = {item["identity"]["product_uuid"] for item in by_code if item.get("identity")}
    assert len(uuids) >= 2
    assert {item["supplier"] for item in by_code} == {supplier_a.ragione_sociale}


def test_report_shadow_legacy_numbers_and_on_identity_first(db):
    _a, _b, product, _variant, _rows = _seed_report(db)

    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow = historical_product_report(db, "Succo Inventato Fragola 200 ml")
    assert shadow["summary"] is not None
    assert shadow["identity"]["mode"] == "shadow"
    assert shadow["identity"]["applied"] is False
    assert shadow["identity"]["excluded_are_preview"] is True
    assert shadow["identity"]["excluded_rows"] >= 2

    set_product_identity_mode(db, "on")
    db.commit()
    report = historical_product_report(db, "Succo Inventato Fragola 200 ml")
    assert report["summary"]["product"] == product.nome_canonico
    assert report["summary"]["unit"] == "pz"
    # Solo 10 e 12 euro affidabili stessa unità: media 11.
    assert report["summary"]["average_price"] == 11.0
    identity = report["identity"]
    assert identity["mode"] == "on"
    assert identity["included_rows"] == 2
    assert identity["confirmed_rows"] == 1
    assert identity["auto_high_rows"] == 1
    reasons = {item["reason"]: item for item in identity["excluded"]}
    assert reasons["identity_suggested"]["rows"] == 1
    assert reasons["identity_suggested"]["absolute_spend_eur"] == 100.0
    assert reasons["unit_incompatible"]["rows"] == 1
    assert identity["excluded_rows"] >= 3
    assert report["excluded_identity_points"]
    explicit = historical_product_report(db, "succo inventato", product_uuid=product.uuid)
    assert explicit["summary"]["product"] == product.nome_canonico
    assert explicit["identity"]["product_uuid"] == product.uuid


def test_catalog_identity_alias_codes_and_reliability(client, db):
    _a, _b, product, variant, _rows = _seed_report(db)
    db.add(ProductRelationship(
        source_product_id=product.id,
        target_product_id=variant.id,
        relation_type="not_same",
        status="confirmed",
        method="human",
    ))
    set_product_identity_mode(db, "on")
    db.commit()

    response = client.get("/api/products", params={"q": "ABC123", "limit": 50})
    assert response.status_code == 200
    items = response.json()
    by_uuid = {item.get("product_uuid"): item for item in items if item.get("product_uuid")}
    assert product.uuid in by_uuid
    assert variant.uuid in by_uuid
    item = by_uuid[product.uuid]
    assert item["identity"]["confirmed_alias_count"] >= 1
    assert item["supplier_codes"]
    assert item["identity"]["reliability"]["excluded_rows"] >= 1
    assert variant.id in item["identity"]["not_same_product_ids"]
    # Statistiche economiche locali: solo righe affidabili collegate.
    assert item["purchases"] == 2
    assert item["purchases_all_units"] == 3
    assert item["price_unit"] == "pz"


def test_orders_keys_shadow_on_and_supplier_code_scope(db):
    supplier_a, supplier_b, product, variant, _rows = _seed_report(db)

    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow = build_supplier_orders(load_local_invoices(db, supplier_a.ragione_sociale), identity_mode="shadow")
    assert shadow["identity"]["mode"] == "shadow"
    assert all(not item["key"].startswith("product:") for item in shadow["summary"])
    assert any(item["proposed_key"] == f"product:{product.uuid}" for item in shadow["summary"])

    set_product_identity_mode(db, "on")
    db.commit()
    orders_a = build_supplier_orders(load_local_invoices(db, supplier_a.ragione_sociale), identity_mode="on")
    keys_a = {item["key"] for item in orders_a["summary"]}
    assert f"product:{product.uuid}" in keys_a
    assert f"product:{variant.uuid}" in keys_a
    assert orders_a["checks"]["identity"]["included_rows"] >= 2

    # Codice uguale ma fornitore diverso e identità non affidabile: chiave
    # ambito fornitore, mai unione tra fornitori.
    invoices = [
        {"supplier_id": 1, "supplier_name": "Uno", "invoice_number": "1", "invoice_date": "2026-01-01", "total": 10, "source": "local", "identity_provenance": "local_code",
         "rows": [{"original_description": "Articolo Uno", "quantity": 1, "unit_price": 10, "line_total": 10,
                   "identity": {"mode": "on", "state": "suggested", "reliable": False, "supplier_id": 1,
                                "supplier_code": "X1", "supplier_code_normalized": "X1"}}]},
        {"supplier_id": 2, "supplier_name": "Due", "invoice_number": "2", "invoice_date": "2026-01-01", "total": 20, "source": "local", "identity_provenance": "local_code",
         "rows": [{"original_description": "Articolo Due", "quantity": 1, "unit_price": 20, "line_total": 20,
                   "identity": {"mode": "on", "state": "suggested", "reliable": False, "supplier_id": 2,
                                "supplier_code": "X1", "supplier_code_normalized": "X1"}}]},
    ]
    built = build_supplier_orders(invoices, identity_mode="on")
    assert {item["key"] for item in built["summary"]} == {
        "supplier-code:id:1:X1:suggested:articolo uno",
        "supplier-code:id:2:X1:suggested:articolo due",
    }


def test_sheet_identity_confirmed_suggested_and_original_key(db):
    supplier_a, _b, product, _variant, _rows = _seed_report(db)
    _alias(db, product, "SUCCO FRAGOLA XYZ", supplier=supplier_a, code="FRAG1")
    set_product_identity_mode(db, "on")
    db.commit()
    data = {
        "movements": [
            {"origin_row": 2, "article": "SUCCO FRAGOLA XYZ", "quantity": 2, "unit": "PZ",
             "order_date": "2026-01-10", "code": "FRAG1", "order_number": "O1",
             "invoice_number": "F1", "invoice_date": "2026-01-11", "document_type": "Fattura", "note": ""},
            {"origin_row": 3, "article": "Articolo ignoto", "quantity": 1, "unit": "PZ",
             "order_date": "2026-01-12", "code": "ZZZ", "order_number": "O2",
             "invoice_number": "F2", "invoice_date": "2026-01-13", "document_type": "Fattura", "note": ""},
        ],
        "prices": [],
        "invoices": [],
    }
    identity_map = sheet_identity_map(db, supplier_a.ragione_sociale, data)
    views = build_sheet_views(data, 2026, identity_by_key=identity_map, identity_mode="on")
    confirmed = next(item for item in views["summary"] if item["code"] == "FRAG1")
    assert confirmed["original_key"] == "FRAG1"
    assert confirmed["proposed_key"] == f"product:{product.uuid}"
    assert confirmed["identity"]["state"] == "confirmed"
    unknown = next(item for item in views["summary"] if item["code"] == "ZZZ")
    assert unknown["identity"]["state"] == "unknown"
    page = article_page(data, "FRAG1", identity_by_key=identity_map, identity_mode="on")
    assert page["product_uuid"] == product.uuid


def test_config_tracking_stable_survive_rename(client, db):
    _a, _b, product, _variant, _rows = _seed_report(db)
    set_product_identity_mode(db, "on")
    db.commit()

    config = client.put("/api/product-config", json={
        "product_uuid": product.uuid,
        "source_name": product.nome_canonico,
        "configured_name": "Succo fragola configurato",
        "manufacturer": "Marca Inventata",
        "pieces_per_pack": 24,
        "normalization_unit": "pz",
    })
    assert config.status_code == 200
    assert config.json()["stable_key"] == f"product:{product.uuid}"
    tracking = client.put("/api/product-tracking", json={
        "product_id": product.id,
        "enabled": True,
    })
    assert tracking.status_code == 200
    assert tracking.json()["stable_key"] == f"product:{product.uuid}"

    product.nome_canonico = "Succo Inventato Fragola Rinominato 200 ml"
    product.nome_normalizzato = normalize_text(product.nome_canonico)
    db.commit()
    import_legacy_product_identity(db)

    configs = client.get("/api/product-config").json()
    assert configs[f"product:{product.uuid}"]["pieces_per_pack"] == 24
    assert configs[product.nome_canonico]["stable_key"] == f"product:{product.uuid}"
    tracked = client.get("/api/product-tracking").json()
    assert tracked[f"product:{product.uuid}"]["enabled"] is True
    assert tracked[product.nome_canonico] is True

    report = historical_product_report(db, product.nome_canonico)
    assert report["summary"] is not None
    assert report["identity"]["product_uuid"] == product.uuid


def test_diagnostics_and_central_contract(db):
    supplier_a, _b, product, _variant, rows = _seed_report(db)
    set_product_identity_mode(db, "on")
    db.commit()

    report = build_data_quality_report(db)
    coverage = report["product_identity_coverage"]
    assert coverage["mode"] == "on"
    assert coverage["included_rows"] >= 3
    assert coverage["excluded_rows"] >= 2
    assert coverage["aliases"]["with_supplier_code"] >= 2
    assert coverage["supplier_code_coverage"]["rows_with_code"] >= 3
    csv_text = data_quality_csv(report)
    assert "product_identity_coverage" in csv_text
    assert "identity_suggested" in csv_text

    match = db.query(InvoiceRowMatch).filter_by(invoice_row_id=rows[0].id).one()
    contract = central_identity_contract(
        mode="on", row=rows[0], match=match, product=product, supplier=supplier_a
    )
    assert contract["contract_version"] == "product-identity-v1"
    assert contract["product_uuid"] == product.uuid
    assert contract["fallback_name"] == rows[0].descrizione_originale
    assert contract["reliable"] is True
    suggested_match = db.query(InvoiceRowMatch).filter_by(status="suggested").first()
    suggested_row = db.get(InvoiceRow, suggested_match.invoice_row_id)
    suggested_product = db.get(Product, suggested_match.product_id)
    suggested_contract = central_identity_contract(
        mode="on", row=suggested_row, match=suggested_match, product=suggested_product, supplier=supplier_a
    )
    assert suggested_contract["product_uuid"] is None
    assert suggested_contract["candidate_product_uuid"] == suggested_product.uuid
    assert suggested_contract["reliable"] is False
    agent_report = _report_from_rows([
        mark_local_authoritative({"supplier": "Fornitore Inventato", "description": "Prodotto inventato", "date": "2026-01-01", "unit": "pz", "unit_price": 10, "source": "local", "identity": {"mode": "on", "state": "confirmed", "band": "confirmed", "match_status": "confirmed", "product_status": "active", "identity_state": "confirmed", "reliable": True, "applied": True, "would_be_reliable": True, "would_include_in_on": True, "exclusion_reason": None, "product_uuid": product.uuid, "canonical_name": product.nome_canonico}}),
        {"supplier": "Altro Inventato", "description": "Prodotto inventato", "date": "2026-01-02", "unit": "pz", "unit_price": 1, "identity": {"reliable": False, "product_uuid": product.uuid}},
    ], "prodotto inventato", identity_mode="on")
    assert [block["supplier"] for block in agent_report["suppliers"]] == ["Fornitore Inventato"]


def test_identity_integration_performance_reasonable_archive(db):
    supplier = _supplier(db, "Fornitore Benchmark Inventato")
    products = [_product(db, f"Prodotto Benchmark Inventato {i} 100 g") for i in range(200)]
    db.commit()
    invoice = Invoice(
        supplier_id=supplier.id, numero="BENCH-1", data=date(2026, 1, 1),
        imponibile=Decimal("20000"), iva=Decimal("0"), totale=Decimal("20000"),
    )
    db.add(invoice)
    db.flush()
    row_values = []
    for i in range(10000):
        product = products[i % len(products)]
        row_values.append({
            "invoice_id": invoice.id,
            "product_id": product.id,
            "descrizione_originale": product.nome_canonico,
            "descrizione_normalizzata": product.nome_normalizzato,
            "quantita": Decimal("1"),
            "unita_originale": "PZ",
            "unita_normalizzata": "pz",
            "prezzo_unitario": Decimal("2"),
            "prezzo_normalizzato": Decimal("2"),
            "totale_riga": Decimal("2"),
            "confidence": Decimal("1"),
        })
    db.execute(insert(InvoiceRow), row_values)
    db.flush()
    row_ids = [row_id for (row_id,) in db.query(InvoiceRow.id).all()]
    db.execute(insert(InvoiceRowMatch), [
        {
            "invoice_row_id": row_id,
            "product_id": products[index % len(products)].id,
            "status": "confirmed",
            "method": "human",
            "score": Decimal("1"),
            "evidence_json": "{}",
        }
        for index, row_id in enumerate(row_ids)
    ])
    set_product_identity_mode(db, "on")
    db.commit()

    started = time.perf_counter()
    report = historical_product_report(db, products[0].nome_canonico)
    elapsed = time.perf_counter() - started
    assert report["summary"] is not None
    assert report["identity"]["included_rows"] == 50
    # Soglia larga anti-regressione, non benchmark di precisione.
    assert elapsed < 5
