"""Residui PR #152 area C: ordini/foglio/ricerca UI/Excel. Solo dati inventati."""
import io
import json
import time
import uuid
from datetime import date
from decimal import Decimal

import openpyxl

from app.central_cache import cached_row_search
from app.models import (
    CentralInvoiceCache,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.search_index import invoice_search_page
from app.supplier_order_sheet import build_sheet_views, build_workbook
from app.supplier_orders import build_supplier_orders, sheet_identity_map

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"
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


def _row(db, supplier, description, *, product=None, match_status=None, total="10.00", code=None):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"C-{_counter}", data=date(2026, 1, 10),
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
        quantita=Decimal("1"), unita_originale="pz", unita_normalizzata="pz",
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


def _contract(uuid_value=UUID_A, **extra):
    contract = {
        "contract_version": "product-identity-v1", "mode": "on", "reliable": True,
        "would_be_reliable": True, "would_include_in_on": True,
        "product_uuid": uuid_value, "candidate_product_uuid": uuid_value,
        "canonical_name": "Prodotto C Inventato",
        "candidate_canonical_name": "Prodotto C Inventato",
        "identity_state": "confirmed", "product_status": "active",
        "match_status": "confirmed", "match_band": "confirmed",
        "supplier_id_local": 7, "supplier_code": "C1",
        "supplier_code_normalized": "C1", "match_score": 1,
    }
    contract.update(extra)
    return contract


def _local_identity(uuid_value=UUID_A, **extra):
    identity = {
        "mode": "on", "state": "confirmed", "match_status": "confirmed",
        "reliable": True, "would_be_reliable": True, "would_include_in_on": True,
        "product_uuid": uuid_value, "canonical_name": "Prodotto C Inventato",
        "product_status": "active", "identity_state": "confirmed",
        "supplier_id": 7, "supplier_code": "C1", "supplier_code_normalized": "C1",
    }
    identity.update(extra)
    return identity


def _order_invoice(rows, **extra):
    invoice = {
        "supplier_id": 7, "supplier_name": "Fornitore C Inventato",
        "invoice_number": "C-1", "invoice_date": "2026-01-10",
        "total": 20, "rows": rows,
    }
    invoice.update(extra)
    return invoice


def _order_row(description, **extra):
    row = {
        "original_description": description, "quantity": 1, "unit_price": 10,
        "line_total": 10, "original_unit": "PZ", "normalized_unit": "pz",
        "analysis_status": "product", "supplier_code": "C1",
        "supplier_code_normalized": "C1",
    }
    row.update(extra)
    return row


def test_orders_cache_self_declared_local_authoritative_never_economic():
    # Riga cache/centrale che si autodichiara locale autorevole, anche con
    # UUID canonico: senza contratto validato non fonde descrizioni diverse.
    rows = [
        _order_row("Articolo cache uno", identity_source="local_authoritative",
                   identity={**_local_identity(), "source": "local_authoritative"}),
        _order_row("Articolo cache due", identity_source="local_authoritative",
                   identity={**_local_identity(), "source": "local_authoritative"}),
    ]
    for source, provenance in (("cache", "cache_contract"), ("central", "central_contract"), ("cache", None)):
        built = build_supplier_orders(
            [_order_invoice(rows, source=source, identity_provenance=provenance)],
            identity_mode="on",
        )
        assert len(built["summary"]) == 2
        assert all(not item["identity"]["reliable"] for item in built["summary"])
        assert all(item["product_uuid"] is None for item in built["summary"])
        assert not any(item["key"].startswith("product:") for item in built["summary"])

    # Contratto centrale validato: gruppo economico; provisional: mai.
    valid = build_supplier_orders([_order_invoice([
        _order_row("Articolo contratto uno", product_identity=_contract()),
        _order_row("Articolo contratto due", product_identity=_contract()),
    ], source="cache", identity_provenance="cache_contract")], identity_mode="on")
    assert len(valid["summary"]) == 1
    assert valid["summary"][0]["key"] == f"product:{UUID_A}"
    assert valid["summary"][0]["identity"]["reliable"] is True

    provisional = build_supplier_orders([_order_invoice([
        _order_row("Articolo provvisorio uno", product_identity=_contract(identity_state="provisional")),
        _order_row("Articolo provvisorio due", product_identity=_contract(identity_state="provisional")),
    ], source="cache", identity_provenance="cache_contract")], identity_mode="on")
    assert len(provisional["summary"]) == 2
    assert all(not item["identity"]["reliable"] for item in provisional["summary"])
    assert all(not item["identity"]["would_be_reliable"] for item in provisional["summary"])


def test_orders_local_bogus_uuid_and_provisional_legacy_not_reliable():
    for identity, expected_state in (
        (_local_identity("uuid-bogus"), "confirmed"),
        (_local_identity(identity_state="provisional"), "provisional"),
        (_local_identity(identity_state="legacy"), "legacy"),
        (_local_identity(identity_state=None), "confirmed"),
    ):
        built = build_supplier_orders([_order_invoice([
            _order_row("Articolo locale uno", identity=identity),
            _order_row("Articolo locale due", identity=identity),
        ], source="local", identity_provenance="local_code")], identity_mode="on")
        assert len(built["summary"]) == 2, identity
        assert all(not item["identity"]["reliable"] for item in built["summary"])
        assert all(not item["identity"]["would_be_reliable"] for item in built["summary"])
        assert all(item["identity"]["state"] == expected_state for item in built["summary"])
        assert not any(item["key"].startswith("product:") for item in built["summary"])

    # Shadow: provisional non è would-be/would-include.
    shadow = build_supplier_orders([_order_invoice([
        _order_row("Articolo shadow", identity=_local_identity(
            mode="shadow", reliable=False, identity_state="provisional")),
    ], source="local", identity_provenance="local_code")], identity_mode="shadow")
    identity = shadow["movements"][0]["identity"]
    assert identity["state"] == "provisional"
    assert identity["would_be_reliable"] is False
    assert identity["would_include_in_on"] is False

    # Locale confermato con UUID canonico: gruppo unico.
    built = build_supplier_orders([_order_invoice([
        _order_row("Articolo locale uno", identity=_local_identity()),
        _order_row("Articolo locale due", identity=_local_identity()),
    ], source="local", identity_provenance="local_code")], identity_mode="on")
    assert len(built["summary"]) == 1
    assert built["summary"][0]["key"] == f"product:{UUID_A}"


def test_sheet_provisional_legacy_not_reliable_and_payload_slim(db):
    supplier = _supplier(db, "Fornitore Foglio C")
    provisional = _product(db, "Prodotto Foglio Provvisorio C", identity_state="provisional")
    legacy = _product(db, "Prodotto Foglio Legacy C", identity_state="legacy")
    _alias(db, provisional, "ARTICOLO PROVVISORIO C", supplier=supplier, code="PC1")
    _alias(db, legacy, "ARTICOLO LEGACY C", supplier=supplier, code="LC1")
    set_product_identity_mode(db, "on")
    db.commit()
    data = {"movements": [
        {"origin_row": 2, "article": "ARTICOLO PROVVISORIO C", "quantity": 1, "unit": "PZ",
         "order_date": "2026-01-10", "code": "PC1", "order_number": "O1",
         "invoice_number": "F1", "invoice_date": "2026-01-11", "document_type": "Fattura", "note": ""},
        {"origin_row": 3, "article": "ARTICOLO LEGACY C", "quantity": 1, "unit": "PZ",
         "order_date": "2026-01-10", "code": "LC1", "order_number": "O2",
         "invoice_number": "F2", "invoice_date": "2026-01-11", "document_type": "Fattura", "note": ""},
    ], "prices": [], "invoices": []}
    identity_map = sheet_identity_map(db, supplier.ragione_sociale, data)
    states = {item["state"] for item in identity_map.values()}
    assert {"provisional", "legacy"} <= states
    assert all(not item["reliable"] and not item["would_be_reliable"] for item in identity_map.values())
    assert all(not str(item["proposed_key"]).startswith("product:") for item in identity_map.values())
    views = build_sheet_views(data, 2026, identity_by_key=identity_map, identity_mode="on")
    assert views["checks"]["identity_provisional_articles"] == 1
    assert views["checks"]["identity_legacy_unknown_articles"] == 1
    # Payload viste senza evidence duplicata per riga.
    assert all("evidence" not in (row["identity"] or {}) for row in views["movements"])
    assert all(not row["identity"]["reliable"] for row in views["movements"])


def test_excel_formula_injection_all_sheets_numeric_stays_numeric():
    data = {
        "movements": [{
            "origin_row": 2, "article": "=2+2", "quantity": -3, "unit": "PZ",
            "order_date": "2026-01-01", "code": "@SUM(A1)", "order_number": "+cmd",
            "invoice_number": "-2+3", "invoice_date": "2026-01-02",
            "document_type": "Fattura", "note": "\t=cmd|' /C calc'!A0",
        }],
        "prices": [{
            "invoice_date": "2026-01-02", "invoice_number": "=F1", "ddt_date": None,
            "doc_type": "Fattura", "code": "|5|5|", "description": "  =HYPERLINK(\"x\")",
            "quantity": 1, "unit": "PZ", "unit_price": -1.5, "line_total": -1.5,
            "vat_rate": 22, "xml_file": "%cmd", "invoice_line": 1,
        }],
        "invoices": [{
            "invoice_date": "2026-01-02", "invoice_number": "=F1", "ddt_date": None,
            "doc_type": "Fattura", "vat": 0, "total": -1.5, "xml_file": "@x",
        }],
    }
    views = build_sheet_views(data, 2026, identity_mode="off")
    workbook = openpyxl.load_workbook(io.BytesIO(build_workbook(views, "=Fornitore C")))
    formula_like = 0
    for ws in workbook.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                if isinstance(cell.value, str) and cell.value.lstrip(" \t\r\n")[:1] in "=+-@|%":
                    formula_like += 1
                    assert cell.data_type == "s", (ws.title, cell.coordinate, cell.value)
                    assert cell.quotePrefix is True, (ws.title, cell.coordinate, cell.value)
    assert formula_like >= 12
    detail = workbook["Dettaglio articoli"]
    assert detail["B2"].value == -3 and detail["B2"].data_type == "n"
    prices = workbook["Prezzi da fatture"]
    assert prices["I2"].value == -1.5 and prices["I2"].data_type == "n"


def test_search_on_reliable_first_across_suppliers_and_counts(db):
    supplier_a = _supplier(db, "Fornitore Ricerca A C")
    supplier_b = _supplier(db, "Fornitore Ricerca B C")
    product = _product(db, "Prodotto Ricerca C")
    _row(db, supplier_a, "Prodotto Ricerca C uno", product=product, match_status="confirmed")
    _row(db, supplier_a, "Prodotto Ricerca C due", product=product, match_status="confirmed")
    _row(db, supplier_b, "Prodotto Ricerca C ignoto")
    set_product_identity_mode(db, "on")
    db.commit()
    page = invoice_search_page(db, "Prodotto Ricerca C", limit=50)
    states = [item["identity"]["state"] for item in page["results"]]
    assert states[:2] == ["confirmed", "confirmed"]
    assert states[2] != "confirmed"
    assert page["supplier_count_reliable"] == 1
    assert page["supplier_count"] == 1
    assert page["supplier_count_all"] == 2
    assert [item["supplier"] for item in page["suppliers_reliable"]] == ["Fornitore Ricerca A C"]


def test_search_shadow_preview_alias_only_declared_not_legacy(db):
    supplier = _supplier(db, "Fornitore Shadow C")
    product = _product(db, "Prodotto Shadow Canonico C")
    _alias(db, product, "ZQXWALIAS", supplier=supplier, code="SHC1")
    # Descrizione che non matcha la query legacy: trovabile solo da alias.
    _row(db, supplier, "Descrizione diversa shadow", product=product,
         match_status="confirmed", total="30.00", code="SHC1")
    _row(db, supplier, "ZQXWALIAS legacy", total="10.00")
    set_product_identity_mode(db, "shadow")
    db.commit()
    page = invoice_search_page(db, "ZQXWALIAS", limit=50)
    descriptions = [item["description"] for item in page["results"]]
    assert descriptions == ["ZQXWALIAS legacy"]
    assert page["summary"]["row_total"] == 10.0
    assert page["preview_only_rows"] == 1
    assert page["summary_would_include"]["rows"] == 1
    assert page["summary_would_include"]["row_total"] == 30.0
    assert page["supplier_count_would_include"] == 1
    assert page["identity"]["identity_candidates_truncated"] is False
    assert page["identity"]["identity_candidate_rows_truncated"] is False


def test_search_candidate_cap_exact_boundary(db):
    for index in range(50):
        _product(db, f"Captestc Prodotto {index:02d}")
    set_product_identity_mode(db, "on")
    db.commit()
    page = invoice_search_page(db, "captestc", limit=5)
    assert page["identity"]["identity_candidates_returned"] == 50
    assert page["identity"]["identity_candidates_truncated"] is False
    _product(db, "Captestc Prodotto 50")
    db.commit()
    page = invoice_search_page(db, "captestc", limit=5)
    assert page["identity"]["identity_candidates_returned"] == 50
    assert page["identity"]["identity_candidates_truncated"] is True


def test_central_cache_badge_contract_validated_and_counts(db):
    payload = {
        "source_hash": "hash-c-1", "invoice_number": "FC1",
        "invoice_date": "2026-01-10", "supplier_name": "Fornitore Cache C",
        "total": 20, "rows": [
            {
                "original_description": "Articolo cache badge C",
                "normalized_description": "articolo cache badge c",
                "quantity": 1, "unit_price": 10, "line_total": 10,
                "supplier_code": "C1",
                # Autodichiarazione da ignorare: vale solo il contratto.
                "identity": {"mode": "on", "state": "confirmed", "reliable": True,
                             "product_uuid": "uuid-bogus"},
                "product_identity": _contract(),
            },
            {
                "original_description": "Articolo cache badge C provvisorio",
                "normalized_description": "articolo cache badge c provvisorio",
                "quantity": 1, "unit_price": 10, "line_total": 10,
                "supplier_code": "C1",
                "product_identity": _contract(UUID_B, identity_state="provisional"),
            },
        ],
    }
    db.add(CentralInvoiceCache(
        source_hash="hash-c-1", invoice_number="FC1", invoice_date=date(2026, 1, 10),
        supplier_name="Fornitore Cache C", total=Decimal("20"),
        search_text="articolo cache badge c", payload_json=json.dumps(payload),
    ))
    set_product_identity_mode(db, "on")
    db.commit()
    page = cached_row_search(db, "badge", limit=50)
    assert page["identity"]["mode"] == "on"
    reliable = [item for item in page["items"] if item["identity"]["reliable"]]
    assert len(reliable) == 1
    assert reliable[0]["identity"]["product_uuid"] == UUID_A
    assert reliable[0]["supplier_code"] == "C1"
    provisional = [item for item in page["items"] if item["identity"]["state"] == "provisional"]
    assert len(provisional) == 1 and provisional[0]["identity"]["reliable"] is False
    assert page["supplier_count_reliable"] == 1
    # Affidabile prima anche nella cache centrale.
    assert page["items"][0]["identity"]["reliable"] is True


def test_orders_performance_payload_reasonable():
    rows = [
        _order_row(f"Articolo perf {index % 200}", identity=_local_identity(
            f"{index % 200:08d}-0000-4000-8000-{index % 200:012d}"))
        for index in range(5000)
    ]
    started = time.perf_counter()
    built = build_supplier_orders(
        [_order_invoice(rows, source="local", identity_provenance="local_code")],
        identity_mode="on",
    )
    assert time.perf_counter() - started < 5
    assert len(built["summary"]) == 200
    assert len(json.dumps(built)) < 20_000_000
