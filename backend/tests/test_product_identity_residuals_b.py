"""Residuali PR 4 ambito B: ordini/foglio/catalogo/config.

Solo dati inventati.
"""
import asyncio
import json
import time
from datetime import date, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import insert

from app.main import app
from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductTracking,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_import import import_legacy_product_identity
from app.routers import api as api_router
from app.routers import eye as eye_router
from app.supplier_order_sheet import article_page, build_sheet_views
from app.supplier_orders import build_supplier_orders, sheet_identity_map


def _supplier(db, name="Fornitore B Inventato"):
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


def _alias(db, product, description, *, supplier=None, code=None, status="confirmed",
           scope=None, valid_from=None, valid_to=None):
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
        valid_from=valid_from,
        valid_to=valid_to,
    )
    db.add(alias)
    db.flush()
    return alias


_counter = 0


def _row(db, supplier, description, *, product=None, match_status=None, code=None,
         total="10.00", unit="pz"):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"B-{_counter}", data=date(2026, 1, 10),
        imponibile=Decimal(total), iva=Decimal("0"), totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product.id if product and match_status in {"confirmed", "auto_high"} else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        codice_articolo_fornitore=code,
        codice_articolo_normalizzato=code.upper() if code else None,
        quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit.lower(),
        prezzo_unitario=Decimal(total), prezzo_normalizzato=Decimal(total),
        totale_riga=Decimal(total), confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    if match_status:
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id if product else None,
            status=match_status, method="human" if match_status == "confirmed" else "matcher",
            score=Decimal("1"), evidence_json="{}",
        ))
        db.flush()
    return row


def _identity(state, *, uuid=None, candidate=None, code="X1", supplier_id=7, reliable=None):
    return {
        "mode": "on", "state": state,
        "reliable": state in {"confirmed", "auto_high"} if reliable is None else reliable,
        "would_be_reliable": state in {"confirmed", "auto_high"},
        "would_include_in_on": state in {"confirmed", "auto_high"},
        "product_uuid": uuid, "candidate_product_uuid": candidate,
        "identity_state": "confirmed", "match_status": state,
        "canonical_name": "Prodotto Canonico B" if uuid else "Prodotto Canonico B" if candidate else None,
        "candidate_canonical_name": "Prodotto Canonico B" if candidate else None,
        "product_status": "active", "supplier_id": supplier_id,
        "supplier_code": code, "supplier_code_normalized": code,
    }


def _order_row(description, identity=None, *, qty=1, price=10, unit="PZ", status="product"):
    row = {
        "original_description": description, "quantity": qty, "unit_price": price,
        "line_total": qty * price, "original_unit": unit, "normalized_unit": unit.lower(),
        "analysis_status": status,
    }
    if identity is not None:
        row["identity"] = identity
    return row


def _invoice(rows, *, supplier_id=7, name="Fornitore B", number="1"):
    return {
        "supplier_id": supplier_id, "supplier_name": name, "invoice_number": number,
        "invoice_date": "2026-01-10", "total": sum(r["line_total"] for r in rows),
        "rows": rows, "source": "local", "identity_provenance": "local_code",
    }


def test_orders_off_shadow_exactly_legacy_units_analysis_and_proposed_mixed():
    rows = [
        _order_row("Articolo B", {**_identity("confirmed", uuid="11111111-1111-4111-8111-111111111111"), "mode": "shadow", "reliable": False}, qty=2, price=10, unit="CT"),
        _order_row("Articolo B", {**_identity("suggested", candidate="22222222-2222-4222-8222-222222222222"), "mode": "shadow", "reliable": False}, qty=3, price=2, unit="PZ"),
        _order_row("Servizio B", qty=99, price=99, unit="PZ", status="service"),
    ]
    shadow = build_supplier_orders([_invoice(rows)], identity_mode="shadow")
    assert len(shadow["summary"]) == 1
    item = shadow["summary"][0]
    assert item["net_quantity"] == 5  # legacy: CT+PZ sommati come prima
    assert item["unit"] == "CT, PZ"
    assert item["proposed_key"] is None
    assert item["proposed_key_mixed"] is True
    assert len(item["proposed_keys"]) == 2
    assert len(shadow["deliveries"]["rows"]) == 1
    assert shadow["deliveries"]["rows"][0]["unit"] == "CT"
    assert shadow["deliveries"]["rows"][0]["days"] == {"2026-01-10": 5}
    assert len(shadow["prices"]) == 1
    assert (shadow["prices"][0]["min_price"], shadow["prices"][0]["max_price"]) == (2, 10)
    assert shadow["checks"]["movements"] == 2

    off = build_supplier_orders([_invoice(rows)], identity_mode="off")
    assert len(off["summary"]) == 1
    assert off["summary"][0]["net_quantity"] == 5
    assert off["summary"][0]["identity"] is None
    assert off["checks"]["movements"] == 2


def test_sheet_off_shadow_legacy_and_on_unit_separation():
    data = {"movements": [
        {"origin_row": 2, "article": "Articolo Foglio B", "quantity": 2, "unit": "CT",
         "order_date": "2026-01-10", "code": "FB1", "order_number": "O1",
         "invoice_number": "F1", "invoice_date": "2026-01-11", "document_type": "Fattura", "note": ""},
        {"origin_row": 3, "article": "Articolo Foglio B", "quantity": 3, "unit": "PZ",
         "order_date": "2026-01-10", "code": "FB1", "order_number": "O2",
         "invoice_number": "F2", "invoice_date": "2026-01-11", "document_type": "Fattura", "note": ""},
        {"origin_row": 4, "article": "Servizio Foglio B", "quantity": 99, "unit": "PZ",
         "order_date": "2026-01-10", "code": "FB2", "order_number": "O3",
         "invoice_number": "F3", "invoice_date": "2026-01-11", "document_type": "Fattura", "note": "",
         "analysis_status": "service"},
    ], "prices": [], "invoices": []}
    for mode in ("off", "shadow"):
        views = build_sheet_views(data, 2026, identity_mode=mode)
        assert len(views["summary"]) == 1
        assert views["summary"][0]["net_quantity"] == 5
        assert views["summary"][0]["unit"] == "CT"
        assert len(views["deliveries"]["rows"]) == 1
        assert views["checks"]["movements"] == 2
    on = build_sheet_views(data, 2026, identity_mode="on")
    assert {(item["unit"], item["net_quantity"]) for item in on["summary"]} == {("CT", 2), ("PZ", 3)}
    assert len(on["deliveries"]["rows"]) == 2
    page = article_page(data, "FB1", identity_mode="on")
    assert page["mixed_units"] is True
    assert page["net_quantity"] is None
    assert page["quantities_by_unit"]["ct"]["net_quantity"] == 2
    assert article_page(data, "FB1", identity_mode="on", unit="PZ")["net_quantity"] == 3


def test_orders_on_no_code_fusion_candidate_grouping_and_mixed_reliable():
    rows = []
    for state in ("unknown", "superseded", "legacy_unknown", "archived", "rejected", "conflict"):
        rows.append(_order_row(f"Articolo {state} uno", _identity(state, candidate={"unknown":"77777777-7777-4777-8777-777777777777","superseded":"88888888-8888-4888-8888-888888888888","legacy_unknown":"99999999-9999-4999-8999-999999999999","archived":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","rejected":"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb","conflict":"cccccccc-cccc-4ccc-8ccc-cccccccccccc"}[state])))
        rows.append(_order_row(f"Articolo {state} due", _identity(state, candidate={"unknown":"77777777-7777-4777-8777-777777777777","superseded":"88888888-8888-4888-8888-888888888888","legacy_unknown":"99999999-9999-4999-8999-999999999999","archived":"aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa","rejected":"bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb","conflict":"cccccccc-cccc-4ccc-8ccc-cccccccccccc"}[state])))
    # Suggerito: stesso candidato+fornitore/codice raggruppa descrizioni
    # diverse; candidato diverso resta separato.
    rows.append(_order_row("Descrizione suggerita uno", _identity("suggested", candidate="33333333-3333-4333-8333-333333333333")))
    rows.append(_order_row("Descrizione suggerita due", _identity("suggested", candidate="33333333-3333-4333-8333-333333333333")))
    rows.append(_order_row("Descrizione suggerita tre", _identity("suggested", candidate="44444444-4444-4444-8444-444444444444")))
    # confirmed + auto_high stesso UUID.
    rows.append(_order_row("Canonico uno", _identity("confirmed", uuid="55555555-5555-4555-8555-555555555555", code="R1")))
    rows.append(_order_row("Canonico due", _identity("auto_high", uuid="55555555-5555-4555-8555-555555555555", code="R2")))
    built = build_supplier_orders([_invoice(rows)], identity_mode="on")
    # 12 stati non affidabili separati + 2 gruppi suggeriti + 1 affidabile.
    assert len(built["summary"]) == 15
    suggested = [item for item in built["summary"] if item["identity"]["state"] == "suggested"]
    assert sorted(item["rows"] for item in suggested) == [1, 2]
    assert all(item["key"].startswith("supplier-code:id:7:X1:suggested:") for item in suggested)
    reliable = next(item for item in built["summary"] if item["key"] == "product:55555555-5555-4555-8555-555555555555")
    assert reliable["identity"]["state"] == "mixed_reliable"
    assert reliable["identity"]["mixed"] is False
    assert reliable["product_uuid"] == "55555555-5555-4555-8555-555555555555"
    assert reliable["canonical_name"] == "Prodotto Canonico B"
    assert reliable["rows"] == 2


def test_orders_on_supplier_id_coherent_local_cache_and_units():
    local = _invoice([
        _order_row("Suggerito locale", _identity("suggested", candidate="11111111-1111-4111-8111-111111111111", supplier_id=7)),
    ], supplier_id=7, name="Nome Vecchio B")
    cache_row = {
        "original_description": "Suggerito cache", "quantity": 1, "unit_price": 5,
        "line_total": 5, "original_unit": "PZ", "supplier_code": "X1",
        "supplier_code_normalized": "X1", "analysis_status": "product",
        "product_identity": {
            "contract_version": "product-identity-v1", "mode": "on", "reliable": False,
            "match_status": "suggested", "match_band": "suggested",
            "candidate_product_uuid": "11111111-1111-4111-8111-111111111111",
                "candidate_canonical_name": "Prodotto Canonico B", "identity_state": "confirmed",
                "product_status": "active", "would_be_reliable": False,
                "exclusion_reason": "identity_suggested", "supplier_id_local": 7,
            "supplier_code": "X1", "supplier_code_normalized": "X1",
        },
    }
    cache = {"supplier_name": "Nome Nuovo B Srl", "invoice_number": "2",
             "invoice_date": "2026-01-11", "total": 5, "rows": [cache_row], "source": "cache"}
    built = build_supplier_orders([local, cache], identity_mode="on")
    assert len(built["summary"]) == 1
    assert built["summary"][0]["key"] == "supplier-code:id:7:X1:suggested:11111111-1111-4111-8111-111111111111"

    units = build_supplier_orders([_invoice([
        _order_row("Canonico CT", _identity("confirmed", uuid="66666666-6666-4666-8666-666666666666", code="U1"), qty=2, price=20, unit="CT"),
        _order_row("Canonico PZ", _identity("confirmed", uuid="66666666-6666-4666-8666-666666666666", code="U1"), qty=3, price=2, unit="PZ"),
    ])], identity_mode="on")
    assert {(item["unit"], item["net_quantity"]) for item in units["summary"]} == {("CT", 2), ("PZ", 3)}
    assert len({item["group_key"] for item in units["summary"]}) == 2
    assert {(item["unit"], item["min_price"]) for item in units["prices"]} == {("CT", 20), ("PZ", 2)}
    assert {(item["unit"], item["days"]["2026-01-10"]) for item in units["deliveries"]["rows"]} == {("CT", 2), ("PZ", 3)}


def _sheet_data(entries):
    return {"movements": [
        {"origin_row": index, "article": article, "quantity": 1, "unit": "PZ",
         "order_date": "2026-01-10", "code": code, "order_number": "O",
         "invoice_number": f"F{index}", "invoice_date": "2026-01-11",
         "document_type": "Fattura", "note": ""}
        for index, (article, code) in enumerate(entries, start=2)
    ], "prices": [], "invoices": []}


def test_sheet_identity_conflicts_global_code_and_collision(db):
    supplier = _supplier(db)
    product_a = _product(db, "Prodotto Foglio B A")
    product_b = _product(db, "Prodotto Foglio B B")
    archived = _product(db, "Prodotto Foglio B Archiviato", status="archived")
    today = date.today()
    # Codice confermato A, descrizione suggerita B: conflitto.
    _alias(db, product_a, "Articolo conflitto B", supplier=supplier, code="CONF-B")
    _alias(db, product_b, "Articolo conflitto B", scope="global", status="suggested")
    # Codice confermato A, descrizione rifiutata verso A: conflitto.
    _alias(db, product_a, "Articolo negativo B", supplier=supplier, code="NEG-B")
    _alias(db, product_a, "Articolo negativo B", scope="global", status="rejected")
    _alias(db, product_a, "Articolo scaduto B", supplier=supplier, code="OLD-B", valid_to=today - timedelta(days=1))
    _alias(db, product_a, "Articolo futuro B", supplier=supplier, code="FUT-B", valid_from=today + timedelta(days=1))
    _alias(db, product_a, "Articolo sostituito B", supplier=supplier, code="SUP-B", status="superseded")
    _alias(db, archived, "Articolo archiviato B", supplier=supplier, code="ARC-B")
    # Alias codice globale (supplier_id nullo): trattato globale dichiarato.
    _alias(db, product_a, "Articolo globale B", code="GLOB-B", scope="supplier")
    set_product_identity_mode(db, "on")
    db.commit()
    data = _sheet_data([
        ("Articolo conflitto B", "CONF-B"), ("Articolo negativo B", "NEG-B"),
        ("Articolo scaduto B", "OLD-B"), ("Articolo futuro B", "FUT-B"),
        ("Articolo sostituito B", "SUP-B"), ("Articolo archiviato B", "ARC-B"),
        ("Articolo globale B", "GLOB-B"),
    ])
    identity = sheet_identity_map(db, supplier.ragione_sociale, data)
    assert identity["CONF-B"]["state"] == "conflict"
    assert identity["NEG-B"]["state"] == "conflict"
    assert identity["OLD-B"]["state"] == "expired"
    assert identity["FUT-B"]["state"] == "future"
    assert identity["SUP-B"]["state"] == "superseded"
    assert identity["ARC-B"]["state"] == "archived"
    assert identity["GLOB-B"]["state"] == "confirmed"
    assert identity["GLOB-B"]["alias_scope"] == "global"
    assert identity["GLOB-B"]["scope_mismatch"] is True
    assert all(not item["reliable"] for key, item in identity.items() if key != "GLOB-B" and "\x1f" not in key)

    collision = _sheet_data([("Articolo codice B", "ABC-B"), ("ABC-B", "")])
    views = build_sheet_views(collision, 2026, identity_by_key=sheet_identity_map(db, supplier.ragione_sociale, collision), identity_mode="on")
    assert views["checks"]["distinct_articles"] == 2
    assert {item["internal_key"] for item in views["summary"]} == {"code:ABC-B", "description:ABC-B"}
    ambiguous = article_page(collision, "ABC-B", identity_mode="on")
    assert ambiguous["ambiguous"] is True
    assert article_page(collision, "ABC-B", identity_mode="on", key_type="code")["article"] == "Articolo codice B"
    assert article_page(collision, "ABC-B", identity_mode="on", key_type="description")["article"] == "ABC-B"


def test_catalog_central_homonyms_uuid_names_archived_and_pagination(client, db, monkeypatch):
    archived = _product(db, "Prodotto Catalogo B Archiviato", status="archived")
    set_product_identity_mode(db, "on")
    db.commit()

    async def central_page(query, limit):
        return {"enabled": True, "items": [
            {"nome_canonico": "Prodotto Catalogo B", "gusto": "fragola", "purchases": 3, "avg_price": 2},
            {"nome_canonico": "Prodotto Catalogo B", "gusto": "pera", "purchases": 4, "avg_price": 3},
            {"nome_canonico": "Prodotto Catalogo B Archiviato", "product_uuid": archived.uuid, "purchases": 9, "avg_price": 9},
        ]}

    monkeypatch.setattr(api_router, "central_product_page", central_page)
    items = client.get("/api/products", params={"q": "Prodotto Catalogo B", "limit": 50}).json()
    homonyms = [item for item in items if item["nome_canonico"] == "Prodotto Catalogo B"]
    assert len(homonyms) == 2
    assert len({item["catalog_key"] for item in homonyms}) == 2
    assert archived.uuid not in {item.get("product_uuid") for item in items}
    assert all(item["purchases"] == 0 for item in homonyms)

    merged = api_router._merge_central_catalog_items([
        {"items": [{"nome_canonico": "Prodotto Uuid B Uno", "product_uuid": "uuid-same"}]},
        {"items": [{"nome_canonico": "Prodotto Uuid B Due", "product_uuid": "uuid-same"}]},
    ], "Prodotto Uuid B")
    assert len(merged) == 1
    assert set(merged[0]["canonical_names"]) == {"Prodotto Uuid B Uno", "Prodotto Uuid B Due"}


def test_catalog_local_pagination_filter_before_slice_and_alias_priority(client, db, monkeypatch):
    supplier = _supplier(db)
    products = [_product(db, f"Prodotto Pagina B {index:02d}") for index in range(5)]
    _product(db, "Servizio Pagina B 00")
    _alias(db, products[-1], "ALIAS PAGINA B", supplier=supplier, code="PAGB1")
    set_product_identity_mode(db, "on")
    db.commit()

    async def no_central(query, limit):
        return {"enabled": False, "items": [], "message": "off"}

    monkeypatch.setattr(api_router, "central_product_page", no_central)
    first = client.get("/api/products", params={"q": "Prodotto Pagina B", "limit": 2, "skip": 0}).json()
    second = client.get("/api/products", params={"q": "Prodotto Pagina B", "limit": 2, "skip": 2}).json()
    assert [item["nome_canonico"] for item in first] == ["Prodotto Pagina B 00", "Prodotto Pagina B 01"]
    assert [item["nome_canonico"] for item in second] == ["Prodotto Pagina B 02", "Prodotto Pagina B 03"]
    by_code = client.get("/api/products", params={"q": "PAGB1", "limit": 1}).json()
    assert by_code[0]["product_uuid"] == products[-1].uuid


def _contract(uuid, *, price=10):
    return {
        "contract_version": "product-identity-v1", "mode": "on", "reliable": True,
        "would_be_reliable": True, "match_status": "confirmed", "match_band": "confirmed",
        "identity_state": "confirmed", "product_status": "active",
        "product_uuid": uuid, "candidate_product_uuid": uuid,
        "canonical_name": "Prodotto Dettaglio B",
    }


def test_central_detail_homonyms_expected_uuid_and_validated_stats(client, db, monkeypatch):
    _product(db, "Prodotto Dettaglio B", gusto="fragola")
    _product(db, "Prodotto Dettaglio B", gusto="pera")
    set_product_identity_mode(db, "on")
    db.commit()

    async def detail(name):
        return {
            "product": {"nome_canonico": name, "purchases": 99, "min_price": 1, "max_price": 999, "avg_price": 999},
            "history": [
                {"description": "Riga X1", "normalized_price": 10, "unit": "pz", "product_identity": _contract("22222222-2222-4222-8222-222222222222")},
                {"description": "Riga X2", "normalized_price": 20, "unit": "pz", "product_identity": _contract("22222222-2222-4222-8222-222222222222")},
                {"description": "Riga Y", "normalized_price": 100, "unit": "pz", "product_identity": _contract("33333333-3333-4333-8333-333333333333")},
            ],
        }

    monkeypatch.setattr(eye_router, "central_product_detail", detail)
    ambiguous = client.get("/api/eye/central/products/Prodotto Dettaglio B").json()
    assert ambiguous["history"] == []
    assert ambiguous["product"]["purchases"] == 0
    assert ambiguous["product"]["avg_price"] is None
    assert ambiguous["identity"]["exclusion_reason"] == "expected_product_uuid_required"

    expected = client.get(
        "/api/eye/central/products/Prodotto Dettaglio B",
        params={"product_uuid": "22222222-2222-4222-8222-222222222222"},
    ).json()
    assert len(expected["history"]) == 2
    assert expected["product"]["purchases"] == 2
    assert expected["product"]["avg_price"] == 15
    assert expected["product"]["avg_price_unverified"] == 999


def test_local_detail_predecessor_and_archived_stats(client, db, monkeypatch):
    supplier = _supplier(db)
    successor = _product(db, "Prodotto Successore B")
    predecessor = _product(db, "Prodotto Predecessore B", status="merged", merged_into_id=successor.id)
    archived = _product(db, "Prodotto Archiviato Dettaglio B", status="archived")
    _row(db, supplier, "Prodotto Successore B", product=successor, match_status="confirmed", total="10.00")
    _row(db, supplier, "Prodotto Predecessore B", product=predecessor, match_status="confirmed", total="20.00")
    _row(db, supplier, "Prodotto Archiviato Dettaglio B", product=archived, match_status="confirmed", total="30.00")
    set_product_identity_mode(db, "on")
    db.commit()

    detail = client.get(f"/api/products/{predecessor.id}").json()
    assert len(detail["history"]) == 2
    assert len(detail["history_reliable"]) == 2
    assert detail["stats"]["purchases"] == 2
    assert detail["stats"]["avg_price"] == 15

    archived_detail = client.get(f"/api/products/{archived.id}").json()
    assert archived_detail["history_reliable"] == []
    assert archived_detail["stats"]["purchases"] == 0
    assert archived_detail["stats"]["avg_price"] is None

    async def no_central(name):
        return {"product": None, "history": []}

    monkeypatch.setattr(eye_router, "central_product_detail", no_central)
    local = client.get("/api/eye/central/products/Prodotto Successore B").json()
    assert len(local["history"]) == 2
    assert local["stats"]["purchases"] == 2


def test_config_tracking_homonym_archived_version_partial_and_stale_json(client, db):
    active = _product(db, "Prodotto Config B")
    archived = _product(db, "Prodotto Config B", status="archived")
    db.add(AppSetting(key="product_configs", value=json.dumps({
        "Prodotto Config B": {"configured_name": "Config archiviata", "manufacturer": "Vecchia"},
    })))
    db.add(AppSetting(key="product_tracking", value=json.dumps({"Prodotto Config B": True})))
    db.commit()
    import_legacy_product_identity(db)
    assert db.get(ProductConfig, active.id) is None
    assert db.get(ProductTracking, active.id) is None
    configs = client.get("/api/product-config").json()
    assert "Prodotto Config B" not in configs
    assert f"product:{active.uuid}" not in configs

    created = client.put("/api/product-config", json={
        "product_uuid": active.uuid, "configured_name": "Config attiva",
        "manufacturer": "Marca B", "pieces_per_pack": 6,
    })
    assert created.status_code == 200
    version = created.json()["version"]
    stale = client.put("/api/product-config", json={
        "product_uuid": active.uuid, "configured_name": "Stale", "expected_version": version - 1,
    })
    assert stale.status_code == 409
    cleared = client.put("/api/product-config", json={
        "product_uuid": active.uuid, "manufacturer": "", "expected_version": version,
    })
    assert cleared.status_code == 200
    assert cleared.json()["manufacturer"] is None
    for bad_pieces in (0, -1, "inf", "nan"):
        bad = client.put("/api/product-config", json={
            "product_uuid": active.uuid, "pieces_per_pack": bad_pieces,
        })
        assert bad.status_code == 400

    # JSON stale con versione vecchia non riesuma il campo azzerato.
    setting = db.get(AppSetting, "product_configs")
    payload = json.loads(setting.value)
    payload[f"product:{active.uuid}"]["manufacturer"] = "Marca riesumata"
    payload[f"product:{active.uuid}"]["version"] = version
    setting.value = json.dumps(payload)
    db.commit()
    import_legacy_product_identity(db)
    db.expire_all()
    assert db.get(ProductConfig, active.id).manufacturer is None
    configs = client.get("/api/product-config").json()
    assert "Prodotto Config B" not in configs  # omonimo archiviato: solo stabile
    assert configs[f"product:{active.uuid}"]["manufacturer"] is None

    tracking = client.put("/api/product-tracking", json={
        "product_uuid": active.uuid, "enabled": True,
    })
    assert tracking.status_code == 200
    tracking_version = tracking.json()["version"]
    partial = client.put("/api/product-tracking", json={
        "product_uuid": active.uuid, "expected_version": tracking_version,
    })
    assert partial.status_code == 200
    assert partial.json()["enabled"] is True
    stale_tracking = client.put("/api/product-tracking", json={
        "product_uuid": active.uuid, "enabled": False, "version": tracking_version,
    })
    assert stale_tracking.status_code == 409


def test_auth_get_config_tracking_products_when_configured(client, db):
    # Il fixture client ha una sessione developer; senza sessione le GET
    # sono protette perché l'auth locale seed è configurata.
    anonymous = TestClient(app)
    assert anonymous.get("/api/products").status_code == 401
    assert anonymous.get("/api/product-config").status_code == 401
    assert anonymous.get("/api/product-tracking").status_code == 401
    assert anonymous.get("/api/v1/products").status_code == 401
    assert anonymous.get("/api/v1/product-config").status_code == 401
    assert client.get("/api/products").status_code == 200
    assert client.get("/api/product-config").status_code == 200
    assert client.get("/api/product-tracking").status_code == 200


def test_benchmark_catalog_200_and_orders_20k(client, db, monkeypatch):
    db.execute(insert(Product), [
        {
            "nome_canonico": f"Prodotto Benchmark B {index:03d}",
            "nome_normalizzato": normalize_text(f"Prodotto Benchmark B {index:03d}"),
            "status": "active", "identity_state": "confirmed", "source": "manual",
        }
        for index in range(200)
    ])
    set_product_identity_mode(db, "on")
    db.commit()

    async def no_central(query, limit):
        return {"enabled": False, "items": [], "message": "off"}

    monkeypatch.setattr(api_router, "central_product_page", no_central)
    started = time.perf_counter()
    items = client.get("/api/products", params={"q": "Prodotto Benchmark B", "limit": 50}).json()
    catalog_elapsed = time.perf_counter() - started
    assert len(items) == 50
    assert catalog_elapsed < 5

    rows = [
        _order_row(
            f"Articolo Benchmark B {index % 200}",
            _identity("confirmed", uuid=f"{index % 200:08d}-0000-4000-8000-{index % 200:012d}", code=f"B{index % 200}"),
            qty=1, price=2, unit="PZ",
        )
        for index in range(20000)
    ]
    started = time.perf_counter()
    built = build_supplier_orders([_invoice(rows)], identity_mode="on")
    orders_elapsed = time.perf_counter() - started
    assert len(built["summary"]) == 200
    assert built["checks"]["movements"] == 20000
    assert orders_elapsed < 5
