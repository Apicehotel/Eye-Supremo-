"""Riverifica 3 Area C: paginazione multi-vista, history, cap, bucket.

Solo dati inventati. Copre ordini fatture + foglio: metadata limit0/
history/next/previous, ordine prezzi foglio e tie ordini deterministici,
cap original_units/quantità/reasons/slim, bucket suggested/other e
conteggi would-include preview fornitore, payload UI limit200/history0.
"""
import io
import json

import openpyxl

from app.supplier_orders import build_supplier_orders, paginate_history_detail
from app.supplier_order_sheet import (
    article_page,
    build_sheet_views,
    build_workbook,
    _history_window,
    _pagination_meta,
    _slim_identity,
)

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def _invoice(rows, number="1", date="2026-01-01"):
    total = sum(r.get("line_total") or 0 for r in rows)
    return {
        "invoice_number": number, "invoice_date": date,
        "total": total, "taxable": total, "rows": rows,
        "supplier_name": "Fornitore Inventato C",
        "source": "cache", "identity_provenance": "cache_contract",
    }


def _row(description, **extra):
    row = {
        "original_description": description, "quantity": 1,
        "original_unit": "PZ", "unit_price": 2, "line_total": 2,
    }
    row.update(extra)
    return row


def _sheet_movement(i, **extra):
    movement = {
        "origin_row": i + 2, "article": f"Articolo {i}", "quantity": 1,
        "unit": "PZ", "order_date": "2026-01-10", "code": f"C{i}",
        "order_number": "O", "invoice_number": f"F{i}",
        "invoice_date": "2026-01-11", "document_type": "Fattura", "note": "",
    }
    movement.update(extra)
    return movement


def test_limit_zero_metadata_never_loops_orders_sheet_history():
    meta = _pagination_meta(0, 0, {"movements": 10}, {"movements": 0}, "x")
    assert meta["has_more"] is True and meta["truncated"] is True
    assert meta["next_offset"] is None
    assert meta["limit_zero"] is True and meta["can_progress"] is False
    assert meta["sections"]["movements"]["next_offset"] is None

    window, history = _history_window(list(range(10)), 0, 0)
    assert window == [] and history["next_offset"] is None
    assert history["limit_zero"] is True and history["can_progress"] is False
    _, latest = _history_window(list(range(10)), 0, None)
    assert latest["offset"] == 10
    assert latest["offset_beyond_total"] is False  # fine dichiarata
    _, previous = _history_window(list(range(1200)), 500, None)
    assert previous["offset"] == 700 and previous["has_previous"] is True
    assert previous["previous_offset"] == 200

    built = build_supplier_orders(
        [_invoice([_row(f"Articolo {i}") for i in range(5)])],
        limit=0, history_limit=0,
    )
    assert built["movements"] == []
    assert built["pagination"]["next_offset"] is None
    assert built["pagination"]["totals"]["movements"] == 5
    assert built["checks"]["movements"] == 5  # checks intero pool
    assert built["pagination"]["price_history"]["limit_zero"] is True

    detail = paginate_history_detail(
        {"history": [{"row_id": i} for i in range(1200)], "history_total": 1200},
        history_limit=0, history_offset=0,
    )
    assert detail["history"] == []
    assert detail["history_pagination"]["next_offset"] is None
    assert detail["history_pagination"]["limit_zero"] is True


def test_price_history_previous_and_beyond_declared():
    invoices = [
        _invoice([_row("Latte", unit_price=i + 1, line_total=i + 1)],
                 number=str(i), date=f"2026-{(i % 12) + 1:02d}-01")
        for i in range(30)
    ]
    latest = build_supplier_orders(invoices, history_limit=5)
    price = latest["prices"][0]
    assert price["history_total"] == 30 and price["history_returned"] == 5
    assert price["history_has_previous"] is True
    assert price["history_previous_offset"] == 20
    older = build_supplier_orders(
        invoices, history_limit=5,
        history_offset=price["history_previous_offset"],
    )["prices"][0]
    assert older["history_offset"] == 20 and older["history_returned"] == 5
    beyond = build_supplier_orders(
        invoices, history_limit=5, history_offset=5000,
    )["prices"][0]
    assert beyond["history"] == [] and beyond["history_offset"] == 5000
    assert beyond["history_offset_beyond_total"] is True
    assert beyond["history_next_offset"] is None


def test_sheet_prices_deterministic_order_and_orders_ties():
    prices = [
        {
            "invoice_date": "2026-01-02", "invoice_number": "F2",
            "ddt_date": None, "doc_type": "Fattura", "code": "C2",
            "description": "Beta", "quantity": 1, "unit": "PZ",
            "unit_price": 1, "line_total": 1, "vat_rate": 22,
            "origin_row": 9, "xml_file": "", "invoice_line": 1,
        },
        {
            "invoice_date": "2026-01-01", "invoice_number": "F1",
            "ddt_date": None, "doc_type": "Fattura", "code": "C1",
            "description": "Alfa", "quantity": 1, "unit": "PZ",
            "unit_price": 1, "line_total": 1, "vat_rate": 22,
            "origin_row": 8, "xml_file": "", "invoice_line": 1,
        },
    ]
    data = {"movements": [], "prices": prices, "invoices": []}
    forward = build_sheet_views(data, limit=1, offset=0)
    reversed_input = build_sheet_views(
        {"movements": [], "prices": list(reversed(prices)), "invoices": []},
        limit=1, offset=0,
    )
    assert forward["prices"][0]["code"] == "C1"
    assert reversed_input["prices"][0]["code"] == "C1"
    assert "invoice_date,invoice_number,code" in forward["pagination"]["sort"]["prices"]

    rows = [
        _row("Tie", quantity=i, line_total=i, supplier_code=f"C{i}")
        for i in range(5)
    ]
    page_a = build_supplier_orders([_invoice(rows)], limit=2, offset=2)
    page_b = build_supplier_orders(
        [_invoice(list(reversed(rows)))], limit=2, offset=2,
    )
    assert [m["code"] for m in page_a["movements"]] == ["C2", "C3"]
    assert [m["code"] for m in page_b["movements"]] == ["C2", "C3"]
    assert "invoice_number,code" in page_a["pagination"]["sort"]["movements"]


def test_original_units_and_quantities_capped_with_totals():
    rows = [
        _row("Multi", original_unit=f"U{i:03d}", line_total=1, unit_price=1)
        for i in range(120)
    ]
    built = build_supplier_orders(
        [_invoice(rows)], identity_mode="off", limit=200, history_limit=0,
    )
    for view in (built["summary"][0], built["prices"][0]):
        assert len(view["original_units"]) == 50
        assert view["original_units_total"] == 120
        assert view["original_units_truncated"] is True
        assert "(+70)" in view["unit"]
    assert built["summary"][0]["net_quantity"] == 120  # totale intero pool

    data = {
        "movements": [
            _sheet_movement(0, article="A", code="C1", unit=f"U{i:03d}",
                            invoice_number=str(i))
            for i in range(120)
        ],
        "prices": [], "invoices": [],
    }
    article = article_page(data, "C1", history_limit=5)
    assert len(article["quantities_by_unit"]) == 50
    assert article["quantities_by_unit_total"] == 120
    assert article["quantities_by_unit_truncated"] is True
    assert article["net_quantity"] == 120
    assert article["history_pagination"]["previous_offset"] == 110


def test_excluded_reasons_capped_other_bucket_and_states_other():
    rows = []
    for i in range(120):
        rows.append(_row(
            f"Articolo {i}",
            identity={
                "mode": "on", "state": f"forged_{i}", "reliable": False,
                "exclusion_reason": f"reason_{i}",
            },
        ))
    invoice = _invoice(rows)
    invoice["identity_provenance"] = "local_code"
    invoice["source"] = "local"
    built = build_supplier_orders([invoice], identity_mode="on", limit=5)
    identity = built["checks"]["identity"]
    assert len(identity["excluded"]) == 50
    assert identity["excluded_reasons_total"] == 120
    assert identity["excluded_reasons_truncated"] is True
    other = [b for b in identity["excluded"] if b["reason"] == "other"]
    assert other and other[0]["rows"] == 71
    assert sum(b["rows"] for b in identity["excluded"]) == 120
    assert identity["states"] == {"other": 120}
    assert identity["other_rows"] == 120


def test_suggested_other_and_would_include_preview_counts():
    def contract(state, band, **extra):
        base = {
            "contract_version": "product-identity-v1", "mode": "shadow",
            "state": state, "match_status": state, "match_band": band,
            "reliable": False, "would_be_reliable": True,
            "would_include_in_on": state != "suggested",
            "product_uuid": UUID_A, "candidate_product_uuid": UUID_A,
            "canonical_name": "Prodotto Inventato",
            "candidate_canonical_name": "Prodotto Inventato",
            "identity_state": "confirmed", "product_status": "active",
            "supplier_id_local": 3, "supplier_code": "INV1",
            "supplier_codes": ["INV1"], "fallback_name": "inventato",
            "match_score": 1,
        }
        base.update(extra)
        return base

    rows = [
        _row("Confermato", product_identity=contract("confirmed", "confirmed")),
        _row("Suggerito", product_identity=contract("suggested", "auto_high")),
        _row("Ignoto"),
    ]
    shadow = build_supplier_orders([_invoice(rows)], identity_mode="shadow")
    checks = shadow["checks"]
    assert checks["identity_would_include_rows"] == 1
    assert checks["identity_would_be_rows"] == 2
    assert checks["identity_suggested_rows"] == 1
    assert checks["identity_other_rows"] == 1
    assert checks["identity_counts_scope"] == "supplier_movements_full_pool_rows"
    # Shadow: numeri legacy invariati, suggested mai would-include.
    assert shadow["summary"] and checks["movements"] == 3
    suggested = [
        m for m in shadow["movements"] if m["article"] == "Suggerito"
    ][0]
    assert suggested["identity"]["would_include_in_on"] is False
    assert suggested["identity"]["would_be_reliable"] is True


def test_slim_proposed_recalculated_and_dict_capped():
    forged = _slim_identity({
        "state": "unknown",
        "proposed_key": f"product:{UUID_B}",
        "proposed_product_uuid": UUID_B,
        "candidate_product_uuid": UUID_A,
        "states": {f"s{i}": i for i in range(120)},
        "aliases": list(range(120)),
    })
    assert forged["proposed_key"] is None
    assert forged["proposed_product_uuid"] is None
    assert forged["candidate_product_uuid"] is None
    assert len(forged["states"]) == 50 and forged["states_total"] == 120
    assert len(forged["aliases"]) == 50 and forged["aliases_truncated"] is True

    suggested = _slim_identity({
        "state": "suggested", "band": "suggested",
        "identity_state": "confirmed", "product_status": "active",
        "candidate_product_uuid": UUID_A,
        "candidate_canonical_name": "Prodotto Inventato",
        "proposed_key": f"product:{UUID_B}",
        "proposed_product_uuid": UUID_B,
    })
    assert suggested["proposed_key"] == f"product:{UUID_A}"
    assert suggested["would_include_in_on"] is False


def test_excel_formula_leading_unicode_spaces():
    data = {
        "movements": [_sheet_movement(
            0, article="\u00a0=cmd", code="\ufeff@cmd",
            note="\u200b+cmd", invoice_number="\x0b-cmd",
            order_number="\x0c|cmd",
        )],
        "prices": [], "invoices": [],
    }
    workbook = openpyxl.load_workbook(
        io.BytesIO(build_workbook(build_sheet_views(data), "Inventato"))
    )
    cells = list(workbook.active[2])
    for cell in cells:
        if isinstance(cell.value, str) and cell.value.lstrip(
            " \t\r\n\x0b\x0c\u00a0\u200b\ufeff"
        )[:1] in "=+-@|%":
            assert cell.data_type == "s"
            assert cell.quotePrefix is True


def test_ui_payload_limit200_history0_smaller_totals_intact():
    invoices = [
        _invoice(
            [_row(f"Articolo {j}") for j in range(20)],
            number=str(i), date=f"2026-{(i % 12) + 1:02d}-01",
        )
        for i in range(500)
    ]
    ui = build_supplier_orders(
        invoices, identity_mode="off", limit=200, history_limit=0,
    )
    full = build_supplier_orders(invoices, identity_mode="off")
    assert len(ui["movements"]) == 200
    assert ui["pagination"]["totals"]["movements"] == 10000
    assert ui["checks"]["movements"] == 10000
    assert all(p["history"] == [] and p["history_total"] == 500
               for p in ui["prices"])
    assert len(json.dumps(ui)) < len(json.dumps(full)) / 4
    assert ui["pagination"]["sort"]["ui_limit"] == 200
    assert ui["pagination"]["sort"]["ui_history_limit"] == 0
