import json
import asyncio
from datetime import date
from decimal import Decimal

from app.models import CentralInvoiceCache, Invoice, InvoiceRow, Supplier
from app.report_service import historical_product_report


def _cache_invoice(db, hash_, supplier, number, day, desc, price):
    payload = {"invoice_number": number, "invoice_date": day.isoformat(), "supplier_name": supplier, "total": price,
               "rows": [{"original_description": desc, "normalized_description": desc.lower(), "quantity": 10, "unit_price": price,
                         "line_total": price * 10, "analysis_status": "product"}]}
    db.add(CentralInvoiceCache(source_hash=hash_, invoice_number=number, invoice_date=day, supplier_name=supplier,
                               total=Decimal(str(price * 10)), search_text=f"{number} {supplier} {desc}", payload_json=json.dumps(payload)))


def test_report_lists_suppliers_from_cache_and_local_without_duplicates(db):
    local_supplier = Supplier(ragione_sociale="Forno Locale")
    db.add(local_supplier)
    db.flush()
    inv = Invoice(supplier_id=local_supplier.id, numero="L-1", data=date(2026, 1, 10), imponibile=Decimal("10"), iva=Decimal("0"),
                  totale=Decimal("10"), hash_file="hash-local-dup")
    db.add(inv)
    db.flush()
    db.add(InvoiceRow(invoice_id=inv.id, descrizione_originale="BOMBOLONI CREMA", descrizione_normalizzata="bomboloni crema",
                      quantita=Decimal("10"), unita_normalizzata="pz", prezzo_unitario=Decimal("1.10"), totale_riga=Decimal("11")))
    # stessa fattura anche in cache (non deve contare due volte) + due fornitori solo in cache
    _cache_invoice(db, "hash-local-dup", "Forno Locale", "L-1", date(2026, 1, 10), "BOMBOLONI CREMA", 1.10)
    _cache_invoice(db, "hash-c-1", "Pasticceria Centrale", "C-1", date(2026, 2, 5), "MINIBOMBOLONI ASSORTITI", 0.80)
    _cache_invoice(db, "hash-c-2", "Dolci Srl", "C-2", date(2026, 3, 7), "Bomboloni vuoti", 0.95)
    db.commit()

    report = historical_product_report(db, "bomboloni")
    names = {b["supplier"] for b in report["suppliers"]}
    assert {"Forno Locale", "Pasticceria Centrale", "Dolci Srl"} <= names
    local_block = next(b for b in report["suppliers"] if b["supplier"] == "Forno Locale")
    assert local_block["observations"] == 1
    assert report["sources"]["cache"] == 2 and report["sources"]["suppliers"] >= 3
    central_block = next(b for b in report["suppliers"] if b["supplier"] == "Pasticceria Centrale")
    assert central_block["points"][0]["invoice_id"] == "hash-c-1"
    assert report["summary"]["best_supplier"] == "Pasticceria Centrale"


def test_report_from_cache_only(db):
    _cache_invoice(db, "only-c-1", "Solo Cache A", "A-1", date(2026, 4, 1), "BOMBOLONI", 1.0)
    _cache_invoice(db, "only-c-2", "Solo Cache B", "B-1", date(2026, 4, 2), "BOMBOLONI", 1.2)
    db.commit()
    report = historical_product_report(db, "bomboloni")
    assert {b["supplier"] for b in report["suppliers"]} >= {"Solo Cache A", "Solo Cache B"}


def test_central_history_points_carry_invoice_id(db, monkeypatch):
    import asyncio
    from app.routers import reports_eye

    async def page(term, limit=2000):
        return {"items": [{"nome_canonico": "Crostata marmellata", "categoria": "Dolci", "marca": None, "purchases": 2}]}

    async def detail(name):
        return {"history": [
            {"invoice_number": "F1", "invoice_date": "2026-01-02", "supplier_name": "Dolce Srl", "unit_price": 3.0,
             "normalized_price": 3.0, "normalized_unit": "pz", "quantity": 4, "source_hash": "abc123"}]}

    monkeypatch.setattr(reports_eye, "central_product_page", page)
    monkeypatch.setattr(reports_eye, "central_product_detail", detail)
    monkeypatch.setattr(reports_eye, "historical_product_report", lambda db, q, **kwargs: {})
    res = asyncio.run(reports_eye.history_product("crostata marmellata", db=db))
    pts = [p for b in res.get("suppliers", res.get("blocks", [])) for p in b["points"]]
    assert pts and pts[0]["invoice_id"] == "abc123"


def test_pieces_per_pack_makes_price_per_piece(db, monkeypatch):
    import asyncio
    from app.routers import api, reports_eye
    api.update_product_config({"source_name": "Crostata marmellata", "configured_name": "Crostata marmellata", "pieces_per_pack": 6}, db)
    # senza il campo la configurazione successiva non cancella i pezzi
    api.update_product_config({"source_name": "Crostata marmellata", "configured_name": "Crostata M"}, db)

    async def page(term, limit=2000):
        return {"items": [{"nome_canonico": "Crostata marmellata", "categoria": "Dolci", "marca": None, "purchases": 1}]}

    async def detail(name):
        return {"history": [{"invoice_number": "F1", "invoice_date": "2026-01-02", "supplier_name": "Dolce Srl", "unit_price": 12.0,
                             "normalized_price": 12.0, "normalized_unit": "cartone", "quantity": 2, "source_hash": "h1"}]}

    monkeypatch.setattr(reports_eye, "central_product_page", page)
    monkeypatch.setattr(reports_eye, "central_product_detail", detail)
    monkeypatch.setattr(reports_eye, "historical_product_report", lambda db, q, **kwargs: {})
    res = asyncio.run(reports_eye.history_product("crostata marmellata", db=db))
    p = res["suppliers"][0]["points"][0]
    assert p["price"] == 2.0 and p["unit"] == "pz" and p["quantity"] == 2


def test_pieces_per_pack_applies_to_unlinked_invoice_description(db):
    from app.routers import api

    supplier = Supplier(ragione_sociale="Fornitore bicchieri")
    db.add(supplier); db.flush()
    description = "Bicchiere in carta 240 ml imbustato sing pz 1000"
    inv = Invoice(supplier_id=supplier.id, numero="B-1", data=date(2026, 4, 3), imponibile=Decimal("72.05"), iva=0, totale=Decimal("72.05"))
    db.add(inv); db.flush()
    db.add(InvoiceRow(invoice_id=inv.id, descrizione_originale=description, descrizione_normalizzata=description.lower(), quantita=1, unita_normalizzata="pz", prezzo_unitario=Decimal("72.05"), totale_riga=Decimal("72.05")))
    db.commit()

    api.update_product_config({"source_name": description, "configured_name": "Bicchiere carta 240 ml", "pieces_per_pack": 1000, "normalization_unit": "pz"}, db)
    report = historical_product_report(db, "bicchiere carta")
    point = report["suppliers"][0]["points"][0]
    assert point["price"] == 0.0721
    assert point["unit"] == "pz"
