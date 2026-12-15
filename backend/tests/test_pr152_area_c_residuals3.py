"""PR #152 Area C residui finali: performance/payload/history/Excel.

Solo dati inventati.
"""
import io
import json

import openpyxl

from app.supplier_order_sheet import (
    _slim_identity,
    article_page,
    build_sheet_views,
    build_workbook,
    build_workbook_from_sheet_data,
)
from app.supplier_orders import (
    build_supplier_orders,
    paginate_history_detail,
    supplier_match_key,
)

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def _row(description, code="C1", unit="PZ", qty=1, identity=None, **extra):
    row = {
        "original_description": description, "quantity": qty,
        "unit_price": 10, "line_total": 10 * qty, "original_unit": unit,
        "analysis_status": "product", "supplier_code": code,
        "supplier_code_normalized": code,
    }
    if identity is not None:
        row["identity"] = identity
    row.update(extra)
    return row


def _invoice(rows, **extra):
    invoice = {
        "supplier_id": 7, "supplier_name": "Fornitore Inventato",
        "invoice_number": "F1", "invoice_date": "2026-01-10",
        "total": 20, "rows": rows, "source": "local",
        "identity_provenance": "local_code",
    }
    invoice.update(extra)
    return invoice


def _identity(**extra):
    identity = {
        "mode": "on", "state": "unknown", "reliable": False,
        "would_be_reliable": False, "would_include_in_on": False,
        "product_uuid": None, "candidate_product_uuid": None,
        "canonical_name": None, "candidate_canonical_name": None,
        "identity_state": "confirmed", "product_status": "active",
        "supplier_id": 7, "supplier_code": "C1",
        "supplier_code_normalized": "C1",
    }
    identity.update(extra)
    return identity


def _confirmed(**extra):
    return _identity(
        state="confirmed", match_status="confirmed", band="confirmed",
        reliable=True, would_be_reliable=True, would_include_in_on=True,
        product_uuid=UUID_A, candidate_product_uuid=UUID_A,
        canonical_name="Prodotto Inventato",
        candidate_canonical_name="Prodotto Inventato", **extra,
    )


def test_unknown_different_codes_not_merged_on_legacy_in_shadow():
    rows = [
        _row("Latte", code="A1", identity=_identity(
            supplier_code="A1", supplier_code_normalized="A1")),
        _row("Latte", code="B2", identity=_identity(
            supplier_code="B2", supplier_code_normalized="B2")),
        _row("Latte", code=None, identity=_identity(
            supplier_code=None, supplier_code_normalized=None)),
    ]
    on = build_supplier_orders([_invoice(rows)], identity_mode="on")
    assert len(on["summary"]) == 3
    assert sorted(s["rows"] for s in on["summary"]) == [1, 1, 1]
    shadow = build_supplier_orders([_invoice(rows)], identity_mode="shadow")
    assert len(shadow["summary"]) == 1  # legacy
    off = build_supplier_orders([_invoice(rows)], identity_mode="off")
    assert len(off["summary"]) == 1


def test_empty_unit_with_normalized_kg_groups_with_kg():
    rows = [
        _row("Latte", unit="", identity=_confirmed(), normalized_unit="kg"),
        _row("Latte", unit="KG", identity=_confirmed(), normalized_unit="kg"),
        _row("Latte", unit="CT", identity=_confirmed(), normalized_unit="pz"),
    ]
    on = build_supplier_orders([_invoice(rows)], identity_mode="on")
    by_unit = {s["group_unit"]: s for s in on["summary"]}
    assert by_unit["kg|kg"]["rows"] == 2
    assert by_unit["kg|kg"]["net_quantity"] == 2
    assert len(on["summary"]) == 2  # CT separato


def test_credited_sign_coherent_orders_and_sheet():
    orders = build_supplier_orders([_invoice([
        _row("Latte", qty=3), _row("Latte", qty=-1),
    ])])
    summary = orders["summary"][0]
    assert summary["credited_quantity"] == -1
    assert summary["credited_quantity_abs"] == 1

    data = {
        "movements": [
            {"origin_row": 2, "article": "Latte", "quantity": 3, "unit": "PZ",
             "order_date": "2026-01-10", "code": "C1", "order_number": "O",
             "invoice_number": "F1", "invoice_date": "2026-01-11",
             "document_type": "Fattura", "note": ""},
            {"origin_row": 3, "article": "Latte", "quantity": -1, "unit": "PZ",
             "order_date": "2026-01-12", "code": "C1", "order_number": "O",
             "invoice_number": "F2", "invoice_date": "2026-01-13",
             "document_type": "Nota di credito", "note": ""},
        ],
        "prices": [], "invoices": [],
    }
    sheet_summary = build_sheet_views(data, 2026)["summary"][0]
    assert sheet_summary["credited_quantity"] == -1
    assert sheet_summary["credited_quantity_abs"] == 1
    article = article_page(data, "C1")
    assert article["credited_quantity"] == -1
    assert article["credited_quantity_abs"] == 1


def test_supplier_legal_e_c_variants():
    for name in (
        "Rossi e C.", "Rossi & C.", "Rossi e C. S.r.l.",
        "Rossi S.r.l. e C.", "Rossi SNC e C.", "Rossi & C. S.a.s.",
        "Rossi S.p.A. e C.",
    ):
        assert supplier_match_key(name) == "rossi", name
    assert supplier_match_key("Rossi e C. Alimentari SNC") == "rossi e c alimentari"
    assert supplier_match_key("E C. Rossi SNC") == "e c rossi"


def test_consumer_mode_absent_or_invalid_fail_closed():
    # Producer on nelle righe, consumatore assente: legacy, mai economico.
    built = build_supplier_orders([_invoice([
        _row("Latte", identity=_confirmed()),
    ])])
    assert built["identity"]["mode"] == "off"
    assert built["summary"][0]["identity"] is None
    assert not built["summary"][0]["key"].startswith("product:")
    invalid = build_supplier_orders(
        [_invoice([_row("Latte", identity=_confirmed())])],
        identity_mode="banana",
    )
    assert invalid["identity"]["mode"] == "off"
    sheet = build_sheet_views(
        {"movements": [], "prices": [], "invoices": []},
        identity_mode="banana",
    )
    assert sheet["identity"]["mode"] == "off"


def test_suggested_unqualified_no_proposed_orders_sheet_excel():
    for extra in (
        {"product_status": "archived"},
        {"identity_state": "provisional"},
        {"candidate_canonical_name": None},
    ):
        identity = _identity(
            state="suggested", match_status="suggested", band="suggested",
            candidate_product_uuid=UUID_A,
            candidate_canonical_name="Candidato Inventato",
        )
        identity.update(extra)
        built = build_supplier_orders(
            [_invoice([_row("Latte", identity=identity)])], identity_mode="on",
        )
        summary = built["summary"][0]
        assert not summary["proposed_key"].startswith("product:"), extra
        assert summary["identity"]["proposed_product_uuid"] is None
        assert summary["canonical_name"] is None
        assert summary["product_uuid"] is None

        slim = _slim_identity({
            "state": "suggested", "mode": "on", "band": "suggested",
            "candidate_product_uuid": UUID_A,
            "candidate_canonical_name": "Candidato Inventato",
            "identity_state": extra.get("identity_state", "confirmed"),
            "product_status": extra.get("product_status", "active"),
            **({"candidate_canonical_name": None}
               if "candidate_canonical_name" in extra else {}),
        })
        assert slim["proposed_key"] is None, extra
        assert slim["proposed_product_uuid"] is None

    # Qualificato: proposta dichiarata, canonico solo candidato.
    identity = _identity(
        state="suggested", match_status="suggested", band="suggested",
        candidate_product_uuid=UUID_A,
        candidate_canonical_name="Candidato Inventato",
    )
    built = build_supplier_orders(
        [_invoice([_row("Latte", identity=identity)])], identity_mode="on",
    )
    summary = built["summary"][0]
    assert summary["proposed_key"] == f"product:{UUID_A}"
    assert summary["candidate_canonical_name"] == "Candidato Inventato"
    assert summary["canonical_name"] is None


def test_slim_extra_proposed_incoherent_dropped_and_lists_capped():
    slim = _slim_identity({
        "state": "unknown", "mode": "on",
        "proposed_key": f"product:{UUID_A}",
        "proposed_product_uuid": UUID_A,
        "supplier_codes": [f"C{i}" for i in range(80)],
        "evidence": {"big": True},
    })
    assert slim["proposed_key"] is None
    assert slim["proposed_product_uuid"] is None
    assert len(slim["supplier_codes"]) == 50
    assert slim["supplier_codes_total"] == 80
    assert slim["supplier_codes_truncated"] is True
    assert "evidence" not in slim


def test_identity_lists_and_source_descriptions_capped_with_metadata():
    rows = [
        _row(f"Descrizione inventata {i}", code=f"C{i}",
             identity=_confirmed(supplier_code=f"C{i}",
                                 supplier_code_normalized=f"C{i}"))
        for i in range(120)
    ]
    built = build_supplier_orders([_invoice(rows)], identity_mode="on", limit=5)
    summary = built["summary"][0]
    assert len(summary["source_descriptions"]) == 50
    assert summary["source_descriptions_total"] == 120
    assert summary["source_descriptions_truncated"] is True
    assert len(summary["supplier_codes"]) == 50
    assert summary["supplier_codes_total"] == 120
    checks_identity = built["checks"]["identity"]
    assert len(checks_identity["supplier_codes"]) == 50
    assert checks_identity["supplier_codes_total"] == 120
    assert checks_identity["supplier_codes_truncated"] is True

    suggested_rows = [
        _row(f"Articolo {i}", code=f"C{i}", identity=_identity(
            state="suggested", match_status="suggested", band="suggested",
            candidate_product_uuid=f"{i:08d}-1111-4111-8111-111111111111",
            candidate_canonical_name=f"Candidato {i}",
            supplier_code=f"C{i}", supplier_code_normalized=f"C{i}",
        ))
        for i in range(120)
    ]
    built = build_supplier_orders(
        [_invoice(suggested_rows)], identity_mode="on", limit=5,
    )
    checks_identity = built["checks"]["identity"]
    assert len(checks_identity["proposed_keys"]) == 50
    assert checks_identity["proposed_keys_total"] == 120
    assert checks_identity["proposed_keys_truncated"] is True
    assert len(checks_identity["candidate_product_uuids"]) == 50
    assert checks_identity["candidate_product_uuids_total"] == 120
    # Payload limitato nonostante pool 120: niente liste da 120.
    assert len(json.dumps(built)) < 200_000


def test_pagination_metadata_has_more_next_beyond_orders_and_sheet():
    invoices = [_invoice([_row(f"Articolo {i}") for i in range(5)])]
    page = build_supplier_orders(invoices, limit=2, offset=2)
    pagination = page["pagination"]
    assert pagination["has_more"] is True
    assert pagination["next_offset"] == 4
    assert pagination["offset_beyond_total"] is False
    assert pagination["sections"]["movements"]["has_more"] is True
    assert pagination["sections"]["movements"]["next_offset"] == 4
    beyond = build_supplier_orders(invoices, limit=2, offset=10)
    assert beyond["pagination"]["has_more"] is False
    assert beyond["pagination"]["next_offset"] is None
    assert beyond["pagination"]["offset_beyond_total"] is True
    assert beyond["pagination"]["sections"]["movements"]["offset_beyond_total"] is True
    assert beyond["pagination"]["totals"]["movements"] == 5

    data = {
        "movements": [
            {"origin_row": i + 2, "article": f"Articolo {i}", "quantity": 1,
             "unit": "PZ", "order_date": "2026-01-10", "code": f"C{i}",
             "order_number": "O", "invoice_number": f"F{i}",
             "invoice_date": "2026-01-11", "document_type": "Fattura",
             "note": ""}
            for i in range(5)
        ],
        "prices": [], "invoices": [],
    }
    views = build_sheet_views(data, 2026, limit=2, offset=2)
    assert views["pagination"]["has_more"] is True
    assert views["pagination"]["next_offset"] == 4
    beyond = build_sheet_views(data, 2026, limit=2, offset=10)
    assert beyond["pagination"]["offset_beyond_total"] is True
    assert beyond["pagination"]["totals"]["movements"] == 5


def test_history_detail_pagination_preserves_totals():
    detail = {
        "history": [{"row_id": i} for i in range(1200)],
        "history_total": 1200,
        "history_reliable": [{"row_id": i} for i in range(700)],
        "history_excluded": [{"row_id": i} for i in range(500)],
        "history_excluded_count": 500,
        "history_excluded_reasons": {"identity_unknown": 500},
    }
    paged = paginate_history_detail(dict(detail))
    assert len(paged["history"]) == 500
    assert paged["history"][0]["row_id"] == 700  # ultime
    assert paged["history_total"] == 1200
    assert paged["history_excluded_count"] == 500
    meta = paged["history_pagination"]
    assert meta["total"] == 1200 and meta["returned"] == 500
    assert meta["truncated"] is True and meta["has_more"] is False
    assert meta["lists"]["history_reliable"]["total"] == 700
    assert meta["lists"]["history_excluded"]["returned"] == 500

    window = paginate_history_detail(dict(detail), 10, 5)
    assert [item["row_id"] for item in window["history"]] == list(range(5, 15))
    assert window["history_pagination"]["has_more"] is True
    assert window["history_pagination"]["next_offset"] == 15
    beyond = paginate_history_detail(dict(detail), 10, 5000)
    assert beyond["history"] == []
    assert beyond["history_pagination"]["offset_beyond_total"] is True
    assert beyond["history_total"] == 1200


def test_article_page_history_window_and_totals():
    data = {
        "movements": [
            {"origin_row": i + 2, "article": "Latte", "quantity": 1,
             "unit": "PZ", "order_date": f"2026-01-{(i % 28) + 1:02d}",
             "code": "C1", "order_number": "O", "invoice_number": f"F{i}",
             "invoice_date": "2026-01-11", "document_type": "Fattura",
             "note": ""}
            for i in range(30)
        ] + [
            {"origin_row": 99, "article": "Altro", "quantity": 1, "unit": "PZ",
             "order_date": "2026-01-10", "code": "C2", "order_number": "O",
             "invoice_number": "FX", "invoice_date": "2026-01-11",
             "document_type": "Fattura", "note": ""},
        ],
        "prices": [], "invoices": [],
    }
    article = article_page(data, "C1", history_limit=5)
    assert len(article["movements"]) == 5
    assert article["movements_total"] == 30
    assert article["net_quantity"] == 30
    assert article["history_pagination"]["total"] == 30
    assert article["history_pagination"]["truncated"] is True


def _sheet_data(**movement_extra):
    movement = {
        "origin_row": 2, "article": "Latte", "quantity": 1, "unit": "PZ",
        "order_date": "2026-01-10", "code": "C1", "order_number": "O",
        "invoice_number": "F1", "invoice_date": "2026-01-11",
        "document_type": "Fattura", "note": "",
    }
    movement.update(movement_extra)
    return {"movements": [movement], "prices": [], "invoices": []}


def test_excel_nbsp_formula_and_long_cell_declared_truncation():
    views = build_sheet_views(
        _sheet_data(article="\u00a0=cmd", note="x" * 40000), 2026,
    )
    workbook = openpyxl.load_workbook(io.BytesIO(
        build_workbook(views, "Fornitore Inventato")
    ))
    detail = workbook["Dettaglio articoli"]
    assert detail["A2"].value == "\u00a0=cmd"
    assert detail["A2"].data_type == "s"
    assert detail["A2"].quotePrefix is True
    note = detail["J2"].value
    assert len(note) == 32767
    assert "troncato Excel: 40000 caratteri" in note
    assert "Ambito export" in workbook.sheetnames
    scope_values = [
        [cell.value for cell in row]
        for row in workbook["Ambito export"].iter_rows()
    ]
    assert any("Celle troncate" in str(row[0]) for row in scope_values)


def test_excel_mixed_canonical_names_and_suggested_qualified():
    views = build_sheet_views(_sheet_data(), 2026, identity_mode="on")
    views["summary"][0].update(
        canonical_name="Nome A", canonical_names=["Nome A", "Nome B"],
        product_uuid=UUID_A, product_uuids=[UUID_A, UUID_B],
        candidate_canonical_name="Candidato A",
        candidate_product_uuid=UUID_B,
        identity={"state": "mixed", "reliable": False,
                  "canonical_names": ["Nome A", "Nome B"],
                  "product_uuids": [UUID_A, UUID_B]},
    )
    workbook = openpyxl.load_workbook(io.BytesIO(
        build_workbook(views, "Fornitore Inventato")
    ))
    summary = workbook["Riepilogo per articolo"]
    headers = [cell.value for cell in summary[1]]
    row = [cell.value for cell in summary[2]]
    # Mixed: niente canonico/UUID prodotto, solo candidato qualificato.
    assert row[headers.index("Prodotto canonico")] is None
    assert row[headers.index("UUID prodotto")] is None
    assert row[headers.index("Prodotto candidato")] == "Candidato A"
    assert row[headers.index("UUID candidato")] == UUID_B

    views["summary"][0].update(
        identity={"state": "suggested", "reliable": False},
    )
    workbook = openpyxl.load_workbook(io.BytesIO(
        build_workbook(views, "Fornitore Inventato")
    ))
    summary = workbook["Riepilogo per articolo"]
    row = [cell.value for cell in summary[2]]
    assert row[headers.index("Prodotto canonico")] is None
    assert row[headers.index("UUID prodotto")] is None
    assert row[headers.index("Prodotto candidato")] == "Candidato A"


def test_excel_views_paginated_before_heavy_build_max_rows():
    data = {
        "movements": [
            {"origin_row": i + 2, "article": f"Articolo {i}", "quantity": 1,
             "unit": "PZ", "order_date": "2026-01-10", "code": f"C{i}",
             "order_number": "O", "invoice_number": f"F{i}",
             "invoice_date": "2026-01-11", "document_type": "Fattura",
             "note": ""}
            for i in range(50)
        ],
        "prices": [], "invoices": [],
    }
    workbook = openpyxl.load_workbook(io.BytesIO(
        build_workbook_from_sheet_data(
            data, "Fornitore Inventato", year=2026, max_rows_per_sheet=3,
        )
    ))
    assert workbook["Dettaglio articoli"].max_row == 4
    assert "prime 3 di 50" in workbook["consegne giornaliere"]["A3"].value


def test_route_history_params_and_defaults():
    import inspect

    from app.routers.api import product_detail
    from app.routers.eye import (
        central_product_detail_route,
        central_supplier_order_article,
        central_supplier_orders,
        export_supplier_orders,
    )

    for func, default in (
        (product_detail, 500),
        (central_product_detail_route, 500),
        (central_supplier_order_article, 500),
        (central_supplier_orders, 200),
    ):
        params = inspect.signature(func).parameters
        assert "history_limit" in params and "history_offset" in params
        assert params["history_limit"].default.default == default
    # Ordini/export: limit/max_rows opt-in (None = pool/export completo,
    # contratto UI attuale), metadata pagination dichiara il troncamento.
    assert inspect.signature(central_supplier_orders).parameters["limit"].default.default is None
    assert inspect.signature(export_supplier_orders).parameters["max_rows_per_sheet"].default.default is None
