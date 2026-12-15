"""Regressioni area B PR #152: ordini/registro/catalogo/diagnostica/export.

Solo dati inventati.
"""
import io
from datetime import date
from decimal import Decimal

import openpyxl

from app.data_quality import _csv_value, build_data_quality_report
from app.models import (
    Invoice, InvoiceRow, InvoiceRowMatch, Product, ProductAlias,
    ProductMatchDecision, Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.routers import api as api_router
from app.supplier_order_sheet import build_sheet_views, build_workbook
from app.supplier_orders import build_supplier_orders

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def _identity(state="confirmed", *, mode="on", uuid=UUID_A, name="Prodotto Inventato A", **extra):
    identity = {
        "mode": mode, "state": state, "match_status": state,
        "band": "auto_high" if state == "suggested" else state,
        "reliable": mode == "on" and state in {"confirmed", "auto_high"},
        "would_be_reliable": state in {"confirmed", "auto_high", "suggested"},
        "would_include_in_on": state in {"confirmed", "auto_high"},
        "product_uuid": uuid if state in {"confirmed", "auto_high"} else None,
        "candidate_product_uuid": uuid,
        "canonical_name": name if state in {"confirmed", "auto_high"} else None,
        "candidate_canonical_name": name,
        "identity_state": "confirmed", "product_status": "active",
        "supplier_id": 7, "supplier_code": "INV1", "supplier_code_normalized": "INV1",
    }
    identity.update(extra)
    return identity


def _row(description, identity=None, *, price=10, contract=None):
    row = {
        "original_description": description, "quantity": 1, "unit_price": price,
        "line_total": price, "original_unit": "PZ", "normalized_unit": "pz",
        "analysis_status": "product", "supplier_code": "INV1",
        "supplier_code_normalized": "INV1",
    }
    if identity is not None:
        row["identity"] = identity
    if contract is not None:
        row["product_identity"] = contract
    return row


def _invoice(rows, **extra):
    invoice = {
        "supplier_id": 7, "supplier_name": "Fornitore Inventato B",
        "invoice_number": "B-1", "invoice_date": "2026-01-10",
        "total": sum(r["line_total"] for r in rows), "taxable": sum(r["line_total"] for r in rows),
        "vat": 0, "rows": rows, "source": "local",
        "identity_provenance": "local_code",
    }
    invoice.update(extra)
    return invoice


def _contract(state="suggested", *, mode="shadow", uuid=UUID_A):
    return {
        "contract_version": "product-identity-v1", "mode": mode,
        "reliable": False, "would_be_reliable": True,
        "match_status": state,
        "match_band": "auto_high" if state == "suggested" else state,
        "identity_state": "confirmed", "product_status": "active",
        "product_uuid": uuid if state in {"confirmed", "auto_high"} else None,
        "candidate_product_uuid": uuid,
        "canonical_name": "Prodotto Inventato A" if state in {"confirmed", "auto_high"} else None,
        "candidate_canonical_name": "Prodotto Inventato A",
        "supplier_id_local": 7, "supplier_code": "INV1",
        "supplier_code_normalized": "INV1", "match_score": 0.99,
    }


def test_shadow_would_be_local_and_contract_would_include_proposed_no_review():
    # Suggested auto_high: would-be ma proposta esclusa da verificare.
    suggested = build_supplier_orders(
        [_invoice([_row("Articolo suggerito", _identity("suggested", mode="shadow"))])],
        identity_mode="shadow",
    )
    assert suggested["movements"][0]["identity"]["would_be_reliable"] is True
    assert suggested["movements"][0]["identity"]["would_include_in_on"] is False
    assert suggested["movements"][0]["identity"]["needs_review"] is True
    assert suggested["invoices"][0]["identity_review_rows"] == 1
    assert suggested["checks"]["identity"]["would_include_rows"] == 0

    for rows, extra in (
        ([_row("Articolo confermato", _identity("confirmed", mode="shadow"))], {}),
        ([_row("Articolo contratto", contract=_contract("confirmed"))],
         {"source": "cache", "identity_provenance": "cache_contract"}),
    ):
        shadow = build_supplier_orders([_invoice(rows, **extra)], identity_mode="shadow")
        movement = shadow["movements"][0]
        assert movement["identity"]["would_include_in_on"] is True
        assert movement["identity"]["reliable"] is False
        assert movement["proposed_key"] == f"product:{UUID_A}"
        assert movement["key"] != f"product:{UUID_A}"  # shadow legacy
        assert movement["product_uuid"] is None  # suggested non applicato
        assert movement["candidate_product_uuid"] == UUID_A
        register = shadow["invoices"][0]
        assert register["identity"]["would_include_in_on"] is True
        assert register["identity"]["would_include_rows"] == 1
        assert register["identity"]["included_rows"] == 1  # anteprima coerente
        assert register["identity"]["excluded_rows"] == 0
        assert register["identity_review_rows"] == 0
        assert register["identity_to_review"] is False
        assert shadow["summary"][0]["identity"]["needs_review_rows"] == 0
        assert shadow["checks"]["identity"]["would_include_rows"] == 1

        # Producer shadow mai economico nemmeno con consumatore on.
        on = build_supplier_orders([_invoice(rows, **extra)], identity_mode="on")
        movement_on = on["movements"][0]
        assert movement_on["identity"]["would_include_in_on"] is False
        assert movement_on["identity"]["reliable"] is False
        assert movement_on["proposed_key"] == f"product:{UUID_A}"
        assert movement_on["key"] != f"product:{UUID_A}"
        assert on["checks"]["identity"]["included_rows"] == 0
        assert on["checks"]["identity"]["would_include_rows"] == 0


def test_producer_shadow_applied_never_economic_in_on():
    rows = [
        _row("Descrizione uno", _identity("confirmed", mode="shadow", reliable=True)),
        _row("Descrizione due", _identity("confirmed", mode="shadow", reliable=True)),
    ]
    on = build_supplier_orders([_invoice(rows)], identity_mode="on")
    assert all(not m["identity"]["reliable"] for m in on["movements"])
    assert all(not m["identity"]["would_include_in_on"] for m in on["movements"])
    assert all(m["proposed_key"] == f"product:{UUID_A}" for m in on["movements"])
    assert len(on["summary"]) == 2  # nessuna fusione economica
    assert on["checks"]["identity"]["included_rows"] == 0


def test_register_multi_product_reliable_and_preview_orders_and_sheet():
    rows_on = [
        _row("Prodotto A riga", _identity("confirmed", uuid=UUID_A)),
        _row("Prodotto B riga", _identity("auto_high", uuid=UUID_B, name="Prodotto Inventato B")),
    ]
    register = build_supplier_orders([_invoice(rows_on)], identity_mode="on")["invoices"][0]
    assert register["identity"]["state"] == "multi_product_reliable"
    assert register["identity"]["mixed"] is False
    assert register["identity"]["reliable"] is True
    assert register["identity"]["product_uuid"] is None
    assert register["identity"]["product_uuids"] == [UUID_A, UUID_B]
    assert register["identity_review_rows"] == 0
    assert register["identity_to_review"] is False
    assert register["identity_review_filter"] == "no_review"
    assert "affidabili" in register["identity_label"]

    rows_shadow = [
        _row("Prodotto A riga", _identity("confirmed", mode="shadow", uuid=UUID_A)),
        _row("Prodotto B riga", _identity("confirmed", mode="shadow", uuid=UUID_B, name="Prodotto Inventato B")),
    ]
    register_shadow = build_supplier_orders(
        [_invoice(rows_shadow)], identity_mode="shadow",
    )["invoices"][0]
    assert register_shadow["identity"]["state"] == "multi_product_preview"
    assert register_shadow["identity"]["would_include_in_on"] is True
    assert register_shadow["identity"]["reliable"] is False
    assert register_shadow["identity_review_rows"] == 0
    assert register_shadow["identity_to_review"] is False

    mixed = build_supplier_orders([_invoice([
        rows_on[0],
        _row("Ignoto", _identity("unknown", reliable=False, would_be_reliable=False,
                                  would_include_in_on=False, candidate_product_uuid=None)),
    ])], identity_mode="on")["invoices"][0]
    assert mixed["identity"]["state"] == "mixed"
    assert mixed["identity_review_rows"] == 1
    assert mixed["identity_to_review"] is True

    # Foglio: registro multi affidabile/preview, vero mixed resta review.
    def sheet_views(identity_by_key, mode):
        data = {
            "movements": [], "invoices": [{
                "invoice_date": "2026-01-10", "invoice_number": "S1",
                "vat": 0, "total": 20, "xml_file": "inventata.xml",
            }],
            "prices": [
                {"invoice_number": "S1", "invoice_date": "2026-01-10", "code": "A1",
                 "description": "Articolo A", "article": "Articolo A", "quantity": 1,
                 "unit": "PZ", "unit_price": 10, "line_total": 10, "vat_rate": 22,
                 "xml_file": "inventata.xml", "invoice_line": 1},
                {"invoice_number": "S1", "invoice_date": "2026-01-10", "code": "B1",
                 "description": "Articolo B", "article": "Articolo B", "quantity": 1,
                 "unit": "PZ", "unit_price": 10, "line_total": 10, "vat_rate": 22,
                 "xml_file": "inventata.xml", "invoice_line": 2},
            ],
        }
        return build_sheet_views(data, identity_by_key=identity_by_key, identity_mode=mode)

    on_views = sheet_views({
        "code:A1\x1farticolo a": _identity("confirmed", uuid=UUID_A),
        "code:B1\x1farticolo b": _identity("confirmed", uuid=UUID_B, name="Prodotto Inventato B"),
    }, "on")
    sheet_register = on_views["invoices"][0]
    assert sheet_register["identity"]["state"] == "multi_product_reliable"
    assert sheet_register["identity_review_rows"] == 0
    assert sheet_register["identity_to_review"] is False
    assert sheet_register["canonical_name"] is None
    assert sheet_register["product_uuid"] is None
    workbook = openpyxl.load_workbook(io.BytesIO(build_workbook(on_views, "Fornitore Inventato")))
    register_sheet = workbook["Fatture ricevute"]
    values = [cell.value for cell in register_sheet[2]]
    assert "più prodotti affidabili" in values
    assert values[-1] == "ok"  # filtro backend/CSV coerente

    shadow_views = sheet_views({
        "code:A1\x1farticolo a": _identity("confirmed", mode="shadow", uuid=UUID_A),
        "code:B1\x1farticolo b": _identity("confirmed", mode="shadow", uuid=UUID_B, name="Prodotto Inventato B"),
    }, "shadow")
    assert shadow_views["invoices"][0]["identity"]["state"] == "multi_product_preview"
    assert shadow_views["invoices"][0]["identity_review_rows"] == 0


def test_provenance_fail_closed_and_incomplete_shape_summary():
    complete = _identity("confirmed")
    for extra in (
        {"source": "local", "identity_provenance": None},
        {"source": None, "identity_provenance": None},
        {"source": "cache", "identity_provenance": None},
    ):
        built = build_supplier_orders(
            [_invoice([_row("Articolo autodichiarato", complete)], **extra)],
            identity_mode="on",
        )
        assert built["movements"][0]["identity"]["reliable"] is False
        assert built["movements"][0]["identity"]["state"] == "unknown"
        assert built["summary"][0]["key"] != f"product:{UUID_A}"
        assert built["checks"]["identity"]["included_rows"] == 0
        assert built["checks"]["identity"]["excluded_rows"] == 1

    incomplete = _identity("confirmed", identity_state=None, product_status=None)
    built = build_supplier_orders(
        [_invoice([_row("Articolo incompleto", incomplete)])], identity_mode="on",
    )
    assert built["movements"][0]["identity"]["reliable"] is False
    assert built["movements"][0]["identity"]["would_include_in_on"] is False
    assert built["checks"]["identity"]["included_rows"] == 0
    assert built["invoices"][0]["identity_review_rows"] == 1


def _product(db, name, **kwargs):
    product = Product(
        nome_canonico=name, nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source="manual", **kwargs,
    )
    db.add(product)
    db.flush()
    return product


def _alias(db, product, description, *, status="confirmed"):
    alias = ProductAlias(
        product_id=product.id, supplier_id=None, descrizione=description,
        normalized=normalize_text(description), scope="global", status=status,
        confirmed=status == "confirmed", method="human", score=Decimal("1"),
    )
    db.add(alias)
    db.flush()
    return alias


def test_catalog_global_alias_archived_or_rejected_candidate_blocks_stats(db):
    active = _product(db, "Prodotto Catalogo Attivo")
    archived = _product(db, "Prodotto Catalogo Archiviato", status="archived")
    other = _product(db, "Prodotto Catalogo Altro")
    _alias(db, active, "Alias Conflitto Inventato")
    _alias(db, archived, "Alias Conflitto Inventato")
    rejected_candidate = _product(db, "Alias Rifiutato Candidato")
    _alias(db, rejected_candidate, "Alias Rifiutato Candidato", status="rejected")
    _alias(db, active, "Alias Pulito Inventato")
    _alias(db, other, "Alias Pulito Inventato", status="rejected")
    set_product_identity_mode(db, "on")
    db.commit()

    for name in ("Alias Conflitto Inventato", "Alias Rifiutato Candidato"):
        enriched = api_router._enrich_catalog_identity(
            db, [{"nome_canonico": name, "purchases": 9, "avg_price": 99,
                  "catalog_key": f"fingerprint:{name}"}],
            name.lower(), add_alias_candidates=False,
        )[0]
        assert enriched["canonical_name_ambiguous"] is True
        assert enriched["alias_conflict"] is True
        assert enriched["identity"]["state"] == "conflict"
        assert enriched["identity"]["ambiguous"] is True
        assert enriched["identity"]["exclusion_reason"] == "identity_alias_conflict"
        assert enriched["purchases"] == 0
        assert enriched["purchases_unverified"] == 9
        assert enriched.get("product_uuid") in (None, "")

    # Rejected verso altra identità non blocca l'attivo pulito...
    clean = api_router._enrich_catalog_identity(
        db, [{"nome_canonico": "Alias Pulito Inventato", "purchases": 9,
              "catalog_key": "fingerprint:pulito"}],
        "alias pulito inventato", add_alias_candidates=False,
    )[0]
    assert clean["product_uuid"] == active.uuid
    assert not clean.get("alias_conflict")

    # ...ma non sblocca un'omonimia canonica attivo/archiviato.
    homonym_active = _product(db, "Omonimo Rejected Inventato")
    homonym_archived = _product(db, "Omonimo Rejected Inventato", status="archived")
    _alias(db, homonym_archived, "Omonimo Rejected Inventato", status="rejected")
    db.commit()
    blocked = api_router._enrich_catalog_identity(
        db, [{"nome_canonico": "Omonimo Rejected Inventato", "purchases": 5,
              "catalog_key": "fingerprint:omonimo"}],
        "omonimo rejected inventato", add_alias_candidates=False,
    )[0]
    assert blocked["canonical_name_ambiguous"] is True
    assert blocked["purchases"] == 0
    assert blocked.get("product_uuid") in (None, "")


def test_catalog_alias_candidate_conflict_and_meta_and_dominant_tie(client, db):
    active = _product(db, "Candidato Alias Attivo")
    archived = _product(db, "Candidato Alias Archiviato", status="archived")
    _alias(db, active, "Ricerca Alias Conflitto")
    _alias(db, archived, "Ricerca Alias Conflitto")
    set_product_identity_mode(db, "on")
    db.commit()
    items = api_router._alias_catalog_items(db, "Ricerca Alias Conflitto", set(), 10)
    assert items and items[0]["alias_conflict"] is True
    enriched = api_router._enrich_catalog_identity(
        db, [dict(items[0])], "ricerca alias conflitto", add_alias_candidates=False,
    )[0]
    assert enriched["identity"]["state"] == "conflict"
    assert enriched["purchases"] == 0

    meta = client.get("/api/products", params={
        "q": "Candidato Alias Attivo", "limit": 2, "meta": 1,
    }).json()
    assert meta["pool_total"] == meta["total"]
    assert meta["total_is_pool"] is True
    assert "truncated" in meta and "alias_candidates_truncated" in meta
    assert meta["has_more"] == (meta["skip"] + meta["returned"] < meta["total"] or meta["truncated"])

    # Tie unità dominante deterministico e dichiarato.
    supplier = Supplier(ragione_sociale="Fornitore Tie Inventato")
    db.add(supplier)
    db.flush()
    for index, unit in enumerate(("pz", "ct")):
        invoice = Invoice(
            supplier_id=supplier.id, numero=f"TIE-{index}", data=date(2026, 1, 10),
            imponibile=Decimal("10"), iva=Decimal("0"), totale=Decimal("10"),
        )
        db.add(invoice)
        db.flush()
        row = InvoiceRow(
            invoice_id=invoice.id, product_id=active.id,
            descrizione_originale=f"Riga tie {unit}",
            descrizione_normalizzata=f"riga tie {unit}",
            quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit,
            prezzo_unitario=Decimal("10"), prezzo_normalizzato=Decimal("10"),
            totale_riga=Decimal("10"), confidence=Decimal("1"),
        )
        db.add(row)
        db.flush()
        db.add(InvoiceRowMatch(
            invoice_row_id=row.id, product_id=active.id, status="confirmed",
            method="human", score=Decimal("1"), evidence_json="{}",
        ))
    db.commit()
    stats = api_router._local_identity_stats(db, [active.id])[active.id]
    assert stats["dominant_unit"] == "ct"  # alfabetico a parità
    assert stats["dominant_units"] == ["ct", "pz"]
    assert stats["dominant_unit_tie"] is True
    assert stats["price_unit"] == stats["dominant_unit"]


def test_pagination_declared_orders_sheet_and_workbook_limit():
    rows = [_row(f"Articolo pagina {index}", _identity("confirmed", uuid=UUID_A))
            for index in range(5)]
    built = build_supplier_orders([_invoice(rows)], identity_mode="on", limit=2, offset=1)
    assert len(built["movements"]) == 2
    assert built["pagination"]["totals"]["movements"] == 5
    assert built["pagination"]["truncated"] is True
    assert built["checks"]["movements"] == 5
    full = build_supplier_orders([_invoice(rows)], identity_mode="on")
    assert full["pagination"]["truncated"] is False
    assert len(full["movements"]) == 5

    data = {
        "movements": [{
            "origin_row": i + 2, "article": f"Articolo foglio {i}", "quantity": 1,
            "unit": "PZ", "order_date": "2026-01-10", "code": f"C{i}",
            "order_number": "", "invoice_number": "S1",
            "invoice_date": "2026-01-10", "document_type": "Fattura", "note": "",
        } for i in range(5)],
        "prices": [], "invoices": [],
    }
    views = build_sheet_views(data, identity_mode="off", limit=2)
    assert len(views["movements"]) == 2
    assert views["pagination"]["totals"]["movements"] == 5
    assert views["pagination"]["truncated"] is True
    workbook = openpyxl.load_workbook(io.BytesIO(
        build_workbook(build_sheet_views(data, identity_mode="off"),
                       "Fornitore Inventato", max_rows_per_sheet=2)
    ))
    detail = workbook["Dettaglio articoli"]
    assert detail.max_row == 3  # header + 2 righe
    assert "prime 2 di 5" in str(detail.cell(2, 18).value)


def test_export_provisional_top_level_zeroed_not_resurrected():
    identity = {
        "mode": "on", "state": "provisional", "identity_state": "provisional",
        "product_status": "active", "reliable": True, "would_be_reliable": True,
        "would_include_in_on": True, "canonical_name": "Canonico Provvisorio",
        "candidate_canonical_name": "Candidato Provvisorio",
        "product_uuid": UUID_A, "candidate_product_uuid": UUID_A,
    }
    views = {
        "identity": {"mode": "on"},
        "movements": [{
            "article": "Articolo provvisorio", "quantity": 1, "unit": "PZ",
            "order_date": "2026-01-10", "code": "P1", "order_number": "",
            "invoice_number": "S1", "invoice_date": "2026-01-10",
            "document_type": "Fattura", "note": "", "identity": identity,
            "canonical_name": None, "candidate_canonical_name": "Candidato Provvisorio",
            "product_uuid": None, "candidate_product_uuid": UUID_A,
        }],
        "summary": [], "deliveries": {"year": 2026, "rows": []},
        "prices": [], "invoices": [], "xml_checks": [],
        "checks": {"distinct_articles": 1, "movements": 1, "undated_movements": 0,
                   "credit_notes": 0, "verify_rows": [], "invoices": 0,
                   "price_rows": 0, "missing_prices": 0,
                   "missing_xml_invoices": 0, "quantity_mismatches": 0},
    }
    workbook = openpyxl.load_workbook(io.BytesIO(build_workbook(views, "%cmd Fornitore")))
    detail = workbook["Dettaglio articoli"]
    headers = [cell.value for cell in detail[1]]
    row = [cell.value for cell in detail[2]]
    assert row[headers.index("Prodotto canonico")] is None
    assert row[headers.index("UUID prodotto")] is None
    assert row[headers.index("Prodotto candidato")] == "Candidato Provvisorio"


def test_diagnostics_actor_trim_case_and_csv_values(db):
    product = _product(db, "Diagnostica Actor Inventata")
    for actor, action in (
        (" System ", "confirm"), ("AI", "confirm"), ("matcher", "confirm"),
        ("Domenico Inventato", "confirm"), ("SYSTEM", "undo"), (" ai ", "undo"),
    ):
        db.add(ProductMatchDecision(
            product_id=product.id, action=action, actor=actor,
            evidence_json="{}", before_json="{}", after_json="{}",
        ))
    db.commit()
    decisions = build_data_quality_report(db)["product_identity_coverage"]["decisions"]
    assert decisions["total"] == 6
    assert decisions["automatic"] == 3  # system x2 + matcher
    assert decisions["unknown_actor"] == 2  # AI x2
    assert decisions["human"] == 1
    assert decisions["undo"] == 2
    assert decisions["undo_automatic"] == 1
    assert decisions["by_actor"]["system"] == 2
    assert decisions["by_actor"]["ai"] == 2

    assert _csv_value("%cmd") == "'%cmd"
    assert _csv_value(" %cmd") == "' %cmd"
    assert _csv_value("-12.5") == "-12,5"
    assert _csv_value("-12,5") == "-12,5"
    assert _csv_value("+3.5") == "3,5"
    assert _csv_value("-cmd") == "'-cmd"
    assert _csv_value(-12.5) == "-12,5"
