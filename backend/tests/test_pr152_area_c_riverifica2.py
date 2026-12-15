"""PR #152 Area C riverifica2: solo dati inventati."""
import io
import json
from datetime import date
from decimal import Decimal

import openpyxl

from app.agent_orchestrator import _dominant_unit, _slim_selector_matches
from app.data_quality import _normalized_decisions
from app.models import Invoice, InvoiceRow, InvoiceRowPolicy, ProductMatchDecision, Supplier
from app.product_identity_integration import occurrence_key, supplier_occurrence_key
from app.report_service import report_from_entries
from app.search_index import invoice_search_page
from app.supplier_order_sheet import (
    _slim_identity,
    build_sheet_views,
    build_workbook,
    build_workbook_from_sheet_data,
)
from app.supplier_orders import build_supplier_orders, supplier_match_key

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def _order_row(description, **extra):
    row = {
        "original_description": description, "quantity": 1, "unit_price": 10,
        "line_total": 10, "original_unit": "PZ", "analysis_status": "product",
        "supplier_code": "C1", "supplier_code_normalized": "C1",
    }
    row.update(extra)
    return row


def _order_invoice(rows, **extra):
    invoice = {
        "supplier_id": 7, "supplier_name": "Fornitore Inventato",
        "invoice_number": "F1", "invoice_date": "2026-01-10",
        "total": 20, "rows": rows,
    }
    invoice.update(extra)
    return invoice


def _identity(**extra):
    identity = {
        "mode": "shadow", "state": "suggested", "match_status": "suggested",
        "band": "suggested", "reliable": False, "would_be_reliable": False,
        "would_include_in_on": False, "product_uuid": None,
        "candidate_product_uuid": UUID_A, "canonical_name": None,
        "candidate_canonical_name": "Prodotto Inventato",
        "identity_state": "confirmed", "product_status": "active",
        "supplier_id": 7, "supplier_code": "C1",
        "supplier_code_normalized": "C1",
    }
    identity.update(extra)
    return identity


def test_legal_form_suffix_only_and_shared_supplier_key():
    cases = {
        "Rossi e C. S.n.c.": "rossi",
        "Rossi & C. SNC": "rossi",
        "Rossi S.a.s. & C.": "rossi",
        "Rossi S.S.": "rossi",
        "Rossi SS": "rossi",
        "Rossi S.p.A. Unipersonale": "rossi",
        "Rossi Unipersonale S.R.L.": "rossi",
        "SRL Rossi": "srl rossi",
        "Rossi SRL Alimentari": "rossi srl alimentari",
        "SS Rossi": "ss rossi",
        "Rossi SS Alimentari": "rossi ss alimentari",
    }
    for name, expected in cases.items():
        assert supplier_occurrence_key(name) == expected, name
        assert supplier_match_key(name) == expected, name


def test_occurrence_key_distinguishes_quantity_unit_price_same_spend():
    base = {
        "supplier": "Rossi SNC", "invoice_number": "F1",
        "invoice_date": "2026-01-01", "description": "Latte inventato",
        "spend": 10,
    }
    local = occurrence_key({**base, "quantity": 2, "unit_price": 5})
    central = occurrence_key({
        **base, "supplier": "Rossi e C. S.n.c.",
        "quantity": 1, "unit_price": 10,
    })
    assert local != central
    assert local[-2:] == (2.0, 5.0)
    assert central[-2:] == (1.0, 10.0)
    assert occurrence_key({**base, "quantity": 2, "unit_price": 5}) == local


def _add_search_row(db, supplier, number, description, price="5"):
    invoice = Invoice(
        supplier_id=supplier.id, numero=number, data=date(2026, 1, 10),
        imponibile=Decimal(price), iva=Decimal("0"), totale=Decimal(price),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id, descrizione_originale=description,
        descrizione_normalizzata=description.lower(), quantita=Decimal("1"),
        unita_normalizzata="pz", prezzo_unitario=Decimal(price),
        totale_riga=Decimal(price), confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    db.add(InvoiceRowPolicy(row_id=row.id, analysis_status="product"))
    return row


def test_search_and_report_group_supplier_legal_variants(db):
    suppliers = []
    for name in ("Rossi Inventato SNC", "Rossi Inventato e C. S.n.c.",
                 "Rossi Inventato S.S.", "Bianchi Inventato SRL"):
        supplier = Supplier(ragione_sociale=name)
        db.add(supplier)
        suppliers.append(supplier)
    db.flush()
    for index, supplier in enumerate(suppliers):
        _add_search_row(db, supplier, f"F{index}", "Latte inventato speciale")
    db.commit()
    page = invoice_search_page(db, "latte inventato speciale", limit=20)
    assert page["total"] == 4
    assert page["supplier_count"] == 2
    breakdown = {item["supplier"]: item["rows"] for item in page["suppliers"]}
    assert sorted(breakdown.values()) == [1, 3]

    entries = [
        {"supplier": name, "invoice": f"F{i}", "date": "2026-01-01",
         "description": "Latte inventato", "quantity": 1, "unit": "pz",
         "price": 5 + i}
        for i, name in enumerate(
            ("Rossi SNC", "Rossi e C. S.n.c.", "Rossi S.S.", "Bianchi SRL")
        )
    ]
    report = report_from_entries("latte", entries, product="Latte", note="n")
    assert len(report["suppliers"]) == 2
    assert sorted(len(block["points"]) for block in report["suppliers"]) == [1, 3]
    assert report["summary"]["unit_tie_break"] == "max_observations_then_unit_asc"


def test_selector_strict_gate_and_unit_tie_break():
    assert _dominant_unit({"pz": 2, "kg": 2}) == "kg"
    assert _dominant_unit({"kg": 2, "pz": 2}) == "kg"
    assert _dominant_unit({"pz": 3, "kg": 2}) == "pz"

    def match(**identity_extra):
        identity = {
            "state": "confirmed", "identity_state": "confirmed",
            "product_status": "active", "product_uuid": UUID_A,
            "candidate_product_uuid": UUID_A, "reliable": True,
            "would_include_in_on": True,
        }
        identity.update(identity_extra)
        return {
            "product_uuid": UUID_A, "canonical_name": "Latte Inventato",
            "purchases": 1, "observations": 1, "avg_price": 5,
            "total_spend_eur": 5, "unit": "pz", "identity": identity,
        }

    assert len(_slim_selector_matches({"identity_matches": [match()]})) == 1
    assert len(_slim_selector_matches(
        {"identity_matches": [match(state="auto_high")]}
    )) == 1
    rejected = [
        match(state="mixed"), match(state="suggested", identity_state="suggested",
                                    reliable=False, would_include_in_on=False),
        match(identity_state="provisional"), match(state="legacy",
                                                   identity_state="legacy"),
        match(product_status="archived"), match(state="unknown"),
        match(state="conflict"), match(state="rejected"),
        {k: v for k, v in match().items() if k != "identity"},
    ]
    for item in rejected:
        assert _slim_selector_matches({"identity_matches": [item]}) == [], item


def test_suggested_proposed_key_and_shadow_register_coherence():
    for mode in ("shadow", "on"):
        built = build_supplier_orders(
            [_order_invoice(
                [_order_row("Articolo suggerito", identity=_identity(mode=mode))],
                source="local", identity_provenance="local_code",
            )],
            identity_mode=mode,
        )
        summary = built["summary"][0]
        assert summary["proposed_key"] == f"product:{UUID_A}"
        assert summary["proposed_keys"] == [f"product:{UUID_A}"]
        assert summary["identity"]["proposed_keys"] == [f"product:{UUID_A}"]
        assert summary["identity"]["candidate_product_uuid"] == UUID_A
        assert not summary["key"].startswith("product:") or mode == "shadow"
        assert summary["identity"]["reliable"] is False
        assert summary["identity"]["would_include_in_on"] is False

    confirmed = _identity(
        state="confirmed", match_status="confirmed", band="confirmed",
        would_be_reliable=True, would_include_in_on=True,
        product_uuid=UUID_A, canonical_name="Prodotto Inventato",
    )
    built = build_supplier_orders(
        [_order_invoice(
            [_order_row("Articolo confermato", identity=confirmed),
             _order_row("Articolo suggerito", identity=_identity())],
            source="local", identity_provenance="local_code",
        )],
        identity_mode="shadow",
    )
    register = built["invoices"][0]["identity"]
    assert register["proposed_key"] == f"product:{UUID_A}"
    assert register["proposed_keys"] == [f"product:{UUID_A}"]
    assert register["proposed_key_mixed"] is False
    assert register["candidate_product_uuid"] == UUID_A
    assert register["would_include_rows"] == 1
    assert register["needs_review_rows"] == 1
    assert register["state"] == "mixed"


def test_shadow_contract_real_shape_and_provenance_fail_closed():
    # Shape reale producer shadow: UUID/canonico solo nei campi candidato,
    # nessun would_include_in_on dichiarato.
    contract = {
        "contract_version": "product-identity-v1", "mode": "shadow",
        "reliable": False, "would_be_reliable": True,
        "product_uuid": None, "candidate_product_uuid": UUID_A,
        "canonical_name": "Articolo shadow inventato",
        "candidate_canonical_name": "Prodotto Inventato",
        "identity_state": "confirmed", "product_status": "active",
        "match_status": "confirmed", "match_band": "confirmed",
        "supplier_id_local": 7, "supplier_code": "C1",
        "supplier_code_normalized": "C1", "match_score": 1,
    }
    shadow = build_supplier_orders(
        [_order_invoice([_order_row("Articolo shadow inventato",
                                    product_identity=contract)],
                        source="cache", identity_provenance="cache_contract")],
        identity_mode="shadow",
    )
    identity = shadow["summary"][0]["identity"]
    assert identity["reliable"] is False
    assert identity["would_be_reliable"] is True
    assert identity["would_include_in_on"] is True
    assert identity["candidate_product_uuid"] == UUID_A
    assert shadow["summary"][0]["proposed_key"] == f"product:{UUID_A}"
    assert not shadow["summary"][0]["key"].startswith("product:")

    on = build_supplier_orders(
        [_order_invoice([_order_row("Articolo shadow inventato",
                                    product_identity=contract)],
                        source="cache", identity_provenance="cache_contract")],
        identity_mode="on",
    )
    identity = on["summary"][0]["identity"]
    assert identity["reliable"] is False
    assert identity["would_include_in_on"] is False
    assert identity["excluded"]
    assert on["summary"][0]["proposed_key"] == f"product:{UUID_A}"
    assert not on["summary"][0]["key"].startswith("product:")

    # Autodichiarazione locale senza provenance local_code: mai economica.
    forged = build_supplier_orders(
        [_order_invoice([_order_row(
            "Articolo autodichiarato",
            identity=_identity(
                mode="on", state="confirmed", match_status="confirmed",
                reliable=True, would_be_reliable=True,
                would_include_in_on=True, product_uuid=UUID_A,
                canonical_name="Prodotto Inventato",
            ),
        )], source="cache", identity_provenance=None)],
        identity_mode="on",
    )
    assert forged["summary"][0]["identity"]["reliable"] is False
    assert not forged["summary"][0]["key"].startswith("product:")


def test_sheet_slim_candidate_and_suggested_semantics():
    slim = _slim_identity({
        "state": "confirmed", "mode": "shadow", "reliable": False,
        "would_be_reliable": True, "product_uuid": None,
        "candidate_product_uuid": UUID_A, "canonical_name": "Articolo",
        "candidate_canonical_name": "Prodotto Inventato",
        "identity_state": "confirmed", "product_status": "active",
    })
    assert slim["product_uuid"] == UUID_A
    assert slim["candidate_product_uuid"] == UUID_A
    assert slim["candidate_canonical_name"] == "Prodotto Inventato"
    assert slim["proposed_key"] == f"product:{UUID_A}"
    assert slim["reliable"] is False and slim["would_include_in_on"] is True

    suggested = _slim_identity({
        "state": "suggested", "mode": "shadow", "reliable": False,
        "would_be_reliable": False, "product_uuid": None,
        "candidate_product_uuid": UUID_A,
        "candidate_canonical_name": "Prodotto Inventato",
        "identity_state": "confirmed", "product_status": "active",
    })
    assert suggested["band"] == "suggested"
    assert suggested["would_be_reliable"] is False
    assert suggested["would_include_in_on"] is False
    assert suggested["proposed_key"] == f"product:{UUID_A}"

    suggested_auto = _slim_identity({
        "state": "suggested", "band": "auto_high", "mode": "shadow",
        "reliable": False, "would_be_reliable": True, "product_uuid": None,
        "candidate_product_uuid": UUID_A,
        "candidate_canonical_name": "Prodotto Inventato",
        "identity_state": "confirmed", "product_status": "active",
    })
    assert suggested_auto["would_be_reliable"] is True
    assert suggested_auto["would_include_in_on"] is False


def test_diagnostics_actor_trim_case_and_undo_coherence(db):
    decisions = [
        (" System ", "confirm", None), ("system", "confirm", None),
        ("AI", "confirm", None), ("unknown", "confirm", None),
        ("Non Indicato", "confirm", None), (" Mario ", "confirm", None),
        ("mario", "confirm", None), ("mario", "edit", 3),
        ("system", " UNDO ", None),
    ]
    for actor, action, undo_of_id in decisions:
        db.add(ProductMatchDecision(
            actor=actor, action=action, undo_of_id=undo_of_id,
            evidence_json="{}",
        ))
    db.commit()
    normalized = _normalized_decisions(db, {"decisions": {}})["decisions"]
    assert normalized["total"] == 9
    assert normalized["by_actor"]["system"] == 3
    assert normalized["by_actor"]["mario"] == 3
    assert normalized["automatic"] == 3
    assert normalized["unknown_actor"] == 3
    assert normalized["human"] == 3
    assert normalized["undo"] == 2
    assert normalized["undo_automatic"] == 1
    assert normalized["undo_definition"] == (
        "action_undo_trim_case_or_undo_of_id_present"
    )


def _history_invoices(count=250):
    return [
        _order_invoice(
            [_order_row("Latte inventato", unit_price=i + 1, line_total=i + 1)],
            invoice_number=f"F{i}",
            invoice_date=f"{2020 + i // 12}-{(i % 12) + 1:02d}-01",
        )
        for i in range(count)
    ]


def test_orders_price_history_cap_metadata_and_limit_payload():
    invoices = _history_invoices()
    default = build_supplier_orders(invoices)
    price = default["prices"][0]
    assert price["history_total"] == 250
    assert price["history_returned"] == 200
    assert price["history_truncated"] is True
    assert price["history_offset"] == 50
    assert price["history"][0]["price"] == 51
    assert default["pagination"]["price_history"]["window"] == "latest"

    full = build_supplier_orders(invoices, history_limit=None)
    assert full["prices"][0]["history_returned"] == 250
    assert full["prices"][0]["history_truncated"] is False

    empty = build_supplier_orders(invoices, history_limit=0)
    assert empty["prices"][0]["history"] == []
    assert empty["prices"][0]["history_truncated"] is True

    window = build_supplier_orders(invoices, history_limit=3, history_offset=10)
    assert [item["price"] for item in window["prices"][0]["history"]] == [11, 12, 13]
    assert window["prices"][0]["history_offset"] == 10

    limited = build_supplier_orders(invoices, limit=5)
    assert limited["pagination"]["totals"]["movements"] == 250
    assert limited["pagination"]["returned"]["movements"] == 5
    assert limited["checks"]["movements"] == 250
    assert len(json.dumps(limited)) < len(json.dumps(default)) / 4


def _sheet_data(count=3):
    return {
        "movements": [
            {"origin_row": i + 2, "article": f"Articolo {i}\x01=cmd",
             "quantity": 1, "unit": "PZ", "order_date": "2026-01-10",
             "code": f"C{i}", "order_number": "O", "invoice_number": f"F{i}",
             "invoice_date": "2026-01-11", "document_type": "Fattura",
             "note": "=nota\x02"}
            for i in range(count)
        ],
        "prices": [
            {"invoice_date": "2026-01-11", "invoice_number": f"F{i}",
             "code": f"C{i}", "description": f"Articolo {i}", "quantity": 1,
             "unit": "PZ", "unit_price": 10, "line_total": 10,
             "vat_rate": 22, "xml_file": "x.xml", "invoice_line": 1}
            for i in range(count)
        ],
        "invoices": [
            {"invoice_date": "2026-01-11", "invoice_number": f"F{i}",
             "vat": 0, "total": 10, "xml_file": "x.xml"}
            for i in range(count)
        ],
    }


def test_sheet_limit_keeps_full_pool_checks_and_totals():
    views = build_sheet_views(_sheet_data(20), 2026, limit=2)
    assert views["pagination"]["totals"]["movements"] == 20
    assert views["pagination"]["returned"]["movements"] == 2
    assert views["checks"]["movements"] == 20
    assert views["pagination"]["scope"].startswith("page_after_sort")
    assert len(views["deliveries"]["rows"]) == 2


def test_excel_xml_illegal_formula_multi_and_truncation():
    views = build_sheet_views(_sheet_data(3), 2026, identity_mode="shadow")
    views["summary"][0].update(
        canonical_name=None, canonical_names=["Prodotto A", "Prodotto B"],
        product_uuid=None, product_uuids=[UUID_A, UUID_B],
        candidate_canonical_name=None,
        candidate_canonical_names=["Candidato A", "Candidato B"],
        candidate_product_uuid=None,
        candidate_product_uuids=[UUID_A, UUID_B],
        identity={
            "state": "multi_product_preview", "reliable": False,
            "would_include_in_on": False,
            "canonical_names": ["Prodotto A", "Prodotto B"],
            "product_uuids": [UUID_A, UUID_B],
            "candidate_canonical_names": ["Candidato A", "Candidato B"],
            "candidate_product_uuids": [UUID_A, UUID_B],
        },
    )
    content = build_workbook(views, "Fornitore\x01 Inventato", max_rows_per_sheet=1)
    workbook = openpyxl.load_workbook(io.BytesIO(content))
    assert "Ambito export" in workbook.sheetnames
    assert "prime 1 di 3" in workbook["consegne giornaliere"]["A3"].value
    summary = workbook["Riepilogo per articolo"]
    headers = [cell.value for cell in summary[1]]
    row = [cell.value for cell in summary[2]]
    assert row[headers.index("Prodotto canonico")] == "Prodotto A; Prodotto B"
    assert row[headers.index("Prodotto candidato")] == "Candidato A; Candidato B"
    assert row[headers.index("UUID prodotto")] == f"{UUID_A}; {UUID_B}"
    assert row[headers.index("UUID candidato")] == f"{UUID_A}; {UUID_B}"
    for ws in workbook.worksheets:
        for cells in ws.iter_rows():
            for cell in cells:
                if isinstance(cell.value, str):
                    assert "\x01" not in cell.value and "\x02" not in cell.value
                    if cell.value.lstrip(" \t\r\n")[:1] in "=+-@|%":
                        assert cell.data_type == "s"
                        assert cell.quotePrefix is True


def test_excel_max_rows_zero_visible_and_helper_limits_before_views():
    views = build_sheet_views(_sheet_data(3), 2026)
    workbook = openpyxl.load_workbook(io.BytesIO(
        build_workbook(views, "Fornitore Inventato", max_rows_per_sheet=0)
    ))
    assert workbook["Dettaglio articoli"].max_row == 1
    assert "prime 0 di 3" in workbook["consegne giornaliere"]["A3"].value
    scope = workbook["Ambito export"]
    values = [[cell.value for cell in row] for row in scope.iter_rows()]
    assert any("Dettaglio articoli" in str(row[0]) and row[1] == 3
               and row[2] == 0 and row[3] == "sì" for row in values)

    helper = openpyxl.load_workbook(io.BytesIO(build_workbook_from_sheet_data(
        _sheet_data(5), "Fornitore Inventato", year=2026, max_rows_per_sheet=2
    )))
    assert helper["Dettaglio articoli"].max_row == 3
    assert "prime 2 di 5" in helper["consegne giornaliere"]["A3"].value
    assert "Ambito export" in helper.sheetnames
