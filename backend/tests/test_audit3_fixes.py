"""Regressioni audit giro 3 (2026-12-20): le 4 alte.

1. Wildcard LIKE (%/_) neutralizzate ovunque: ricerche letterali corrette
   su locale, cache centrale, legacy e fornitori.
2. Query «vuota di fatto» (spazi soli, singola lettera): perimetro vuoto
   dichiarato, mai l'intero archivio come esito di ricerca.
3. Ask veloce: perimetro dichiarato, flag truncated, mai confidenza high
   su totali calcolati fuori dal contesto mostrato.
4. Conferma import con dati corretti a mano invalidi: 422 comprensibile
   e nessun record parziale (prima: 500 in 5/5 casi).
"""
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.central_cache import cached_row_search, cached_search
from app.models import CentralInvoiceCache, Invoice, InvoiceRow, Supplier
from app.search_index import invoice_search, invoice_search_page
from app.services import search_records

FIXTURE = Path(__file__).parent / "fixtures" / "fattura.xml"


def _seed_search_data(db):
    supplier = Supplier(ragione_sociale="Fornitore Audit S.r.l.", partita_iva="09999999999")
    db.add(supplier)
    db.flush()

    def add(numero, rows):
        inv = Invoice(supplier_id=supplier.id, numero=numero, data=date(2026, 1, 10),
                      imponibile=Decimal("100"), iva=Decimal("22"), totale=Decimal("122"),
                      hash_file=f"audit3-{numero}")
        db.add(inv)
        db.flush()
        for desc, tot in rows:
            db.add(InvoiceRow(invoice_id=inv.id, descrizione_originale=desc,
                              descrizione_normalizzata=desc.lower(), quantita=Decimal("1"),
                              prezzo_unitario=Decimal(str(tot)), totale_riga=Decimal(str(tot)),
                              confidence=Decimal("1")))
        db.flush()

    add("W1", [("SCONTO 100% APPLICATO", 10)])
    add("W2", [("SCONTO 1000 APPLICATO", 20)])
    add("W3", [("CODICE A_B SPECIALE", 30)])
    add("W4", [("CODICE AXB SPECIALE", 40)])
    add("W5", [("BOMBOLONI ALLA CREMA", 10)])
    add("W6", [("ACQUA L'AQUILA 1L", 5)])
    for numero, text in [("W1", "sconto 100% applicato"), ("W2", "sconto 1000 applicato"),
                         ("W3", "codice a_b speciale"), ("W4", "codice axb speciale")]:
        payload = {"invoice_number": numero, "rows": [{"original_description": text.upper(),
                             "normalized_description": text,
                             "quantity": 1, "unit_price": 10, "line_total": 10}]}
        db.add(CentralInvoiceCache(
            source_hash=f"audit3-c-{numero}", invoice_number=numero,
            invoice_date=date(2026, 1, 10), supplier_name="Fornitore Audit S.r.l.",
            total=Decimal("122"), search_text=text, payload_json=json.dumps(payload)))
    db.commit()
    return supplier


def _descriptions(records):
    return sorted(r["description"] for r in records)


# --- Bug 1: wildcard -------------------------------------------------------

def test_wildcard_percent_is_literal_local(db):
    _seed_search_data(db)
    assert _descriptions(invoice_search(db, "100%")) == ["SCONTO 100% APPLICATO"]


def test_wildcard_underscore_is_literal_local(db):
    _seed_search_data(db)
    assert _descriptions(invoice_search(db, "A_B")) == ["CODICE A_B SPECIALE"]


def test_wildcard_cache_rows(db):
    _seed_search_data(db)
    assert cached_row_search(db, "100%")["total"] == 1
    page = cached_row_search(db, "A_B")
    assert page["total"] == 1  # prima la riga vera veniva persa (totale 0)
    assert page["items"][0]["invoice_number"] == "W3"


def test_wildcard_cache_list(db):
    _seed_search_data(db)
    page = cached_search(db, "100%", 50)
    assert page["total"] == 1
    assert page["items"][0]["invoice_number"] == "W1"


def test_wildcard_legacy_search_records(db):
    _seed_search_data(db)
    results = search_records(db, "100%")
    assert [r["descrizione"] for r in results] == ["SCONTO 100% APPLICATO"]


def test_wildcard_suppliers_endpoint(client, db):
    _seed_search_data(db)
    db.add(Supplier(ragione_sociale="Sconto % Forniture", partita_iva="08888888888"))
    db.commit()
    body = client.get("/api/suppliers", params={"q": "%"}).json()
    names = sorted(s["ragione_sociale"] for s in body["items"])
    # Match letterale: il fornitore col % nel nome e quello con una riga
    # «SCONTO 100%…»; nessun altro fornitore deve entrare.
    assert names == ["Fornitore Audit S.r.l.", "Sconto % Forniture"]


def test_normal_searches_still_work(db):
    _seed_search_data(db)
    assert _descriptions(invoice_search(db, "bomboloni")) == ["BOMBOLONI ALLA CREMA"]
    assert _descriptions(invoice_search(db, "l'aquila")) == ["ACQUA L'AQUILA 1L"]


# --- Bug 2: query vuota di fatto -------------------------------------------

def test_blank_and_single_letter_queries_are_declared_empty(db):
    _seed_search_data(db)
    for q in (" ", "a"):
        page = invoice_search_page(db, q)
        assert page["summary"]["rows"] == 0
        assert page["query_too_short"] is True
    assert invoice_search_page(db, "bomboloni")["summary"]["rows"] == 1


def test_blank_query_cache_and_legacy(db):
    _seed_search_data(db)
    page = cached_row_search(db, "a")
    assert page["total"] == 0 and page["query_too_short"] is True
    assert search_records(db, " ") == []
    assert search_records(db, "a") == []


def test_central_search_short_query(monkeypatch):
    import asyncio

    from app import central_service

    monkeypatch.setattr(central_service, "configured", lambda: True)
    result = asyncio.run(central_service.central_invoice_search("a"))
    assert result["total"] == 0
    assert "troppo corta" in result["message"]


# --- Bug 3: Ask veloce ------------------------------------------------------

def test_eye_ask_declares_full_perimeter(db, client):
    supplier = Supplier(ragione_sociale="Dolci S.r.l.", partita_iva="07777777777")
    db.add(supplier)
    db.flush()
    for n in range(6):
        inv = Invoice(supplier_id=supplier.id, numero=f"K{n}", data=date(2026, 2, 1),
                      imponibile=Decimal("100"), iva=Decimal("22"), totale=Decimal("122"),
                      hash_file=f"audit3-k{n}")
        db.add(inv)
        db.flush()
        for _ in range(10):
            db.add(InvoiceRow(invoice_id=inv.id, descrizione_originale="BOMBOLONI ALLA CREMA",
                              descrizione_normalizzata="bomboloni alla crema",
                              quantita=Decimal("1"), prezzo_unitario=Decimal("10"),
                              totale_riga=Decimal("10"), confidence=Decimal("1")))
    db.commit()
    body = client.post("/api/eye/ai/ask", json={"question": "Quanto ho speso per i bomboloni?"}).json()
    # Caso audit: 60 righe da EUR 600; prima rispondeva «24 righe, EUR 240» high.
    assert body["truncated"] is True
    assert body["confidence"] != "high"
    assert "60 righe" in body["answer"]
    assert "600.00" in body["answer"]


# --- Bug 4: conferma import --------------------------------------------------

def _preview(client):
    with FIXTURE.open("rb") as f:
        return client.post("/api/imports/preview",
                           files={"file": ("fattura.xml", f, "application/xml")}).json()


@pytest.mark.parametrize("payload", [
    {"invoice": {"data": "2026-02-31"}},
    {"invoice": {"totale": "abc"}},
    {"rows": "non-una-lista"},
    {"rows": [{"descrizione_originale": "X", "quantita": "abc"}]},
    {"invoice": {"numero": None}},
])
def test_import_confirm_invalid_manual_data_is_422_and_atomic(client, db, payload):
    preview = _preview(client)
    response = client.post(f"/api/imports/{preview['job_id']}/confirm", json=payload)
    assert response.status_code == 422
    assert db.query(Invoice).count() == 0
    # Il job non è stato consumato: la conferma pulita riesce dopo l'errore.
    ok = client.post(f"/api/imports/{preview['job_id']}/confirm", json={})
    assert ok.status_code == 200


def test_import_confirm_eye_invalid_data_is_422(client, db):
    with FIXTURE.open("rb") as f:
        preview = client.post("/api/eye/invoices/import/preview",
                              files={"file": ("fattura.xml", f, "application/xml")}).json()
    response = client.post(f"/api/eye/invoices/import/{preview['job_id']}/confirm",
                           json={"invoice": {"data": "2026-02-31"}})
    assert response.status_code == 422
    assert db.query(Invoice).count() == 0


def test_create_invoice_unknown_supplier_is_422(client):
    response = client.post("/api/invoices", json={
        "supplier_id": 999999, "numero": "MAN1", "data": "2026-01-10",
        "imponibile": "10", "iva": "2.2", "totale": "12.2", "rows": []})
    assert response.status_code == 422
