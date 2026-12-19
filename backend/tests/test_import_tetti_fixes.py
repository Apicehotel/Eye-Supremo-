"""Fix audit generale 2026-12-19: import multi-body/TD04, placeholder XML,
Ask con perimetro parziale, fallback fornitori e tetti dichiarati.

Solo fixture e dati inventati.
"""
from datetime import date
from pathlib import Path

from sqlalchemy import select

from app.importers import parse_xml
from app.models import AuditLog, Invoice, Supplier

FIXTURES = Path(__file__).parent / "fixtures"


# --- 1. Multi-body: documenti distinti, mai mischiati -----------------------

def test_parse_xml_multi_body_keeps_documents_separate():
    result = parse_xml(FIXTURES / "fattura_multi_body.xml")
    assert result["document_count"] == 2
    first, second = result["documents"]
    assert first["invoice"]["numero"] == "A1"
    assert first["invoice"]["data"] == "2026-01-10"
    assert first["invoice"]["imponibile"] == "100.00"
    assert first["invoice"]["iva"] == "22.00"
    assert first["invoice"]["totale"] == "122.00"
    assert [row["descrizione_originale"] for row in first["rows"]] == ["Prodotto inventato uno"]
    assert second["invoice"]["numero"] == "B2"
    assert second["invoice"]["data"] == "2026-02-20"
    assert second["invoice"]["imponibile"] == "50.00"
    assert second["invoice"]["iva"] == "11.00"
    assert second["invoice"]["totale"] == "61.00"
    assert [row["descrizione_originale"] for row in second["rows"]] == ["Prodotto inventato due"]
    # Top-level = primo documento (compatibilità anteprima/chiamanti).
    assert result["invoice"]["numero"] == "A1"
    assert result["supplier"]["ragione_sociale"] == "Fornitore Multi Inventato S.r.l."
    assert any("2 documenti" in warning for warning in result["warnings"])


def test_import_multi_body_confirm_creates_all_documents(client, db):
    fixture = FIXTURES / "fattura_multi_body.xml"
    with fixture.open("rb") as handle:
        preview = client.post(
            "/api/eye/invoices/import/preview",
            files={"file": ("fattura_multi_body.xml", handle, "application/xml")},
        ).json()
    assert preview["document_count"] == 2
    confirmed = client.post(f"/api/eye/invoices/import/{preview['job_id']}/confirm", json={})
    assert confirmed.status_code == 200
    payload = confirmed.json()
    assert payload["documents_imported"] == 2
    assert len(payload["invoice_ids"]) == 2
    invoices = db.scalars(select(Invoice).order_by(Invoice.numero)).all()
    by_number = {invoice.numero: invoice for invoice in invoices}
    assert set(by_number) == {"A1", "B2"}
    assert float(by_number["A1"].totale) == 122.0
    assert float(by_number["A1"].imponibile) == 100.0
    assert float(by_number["B2"].totale) == 61.0
    assert float(by_number["B2"].imponibile) == 50.0
    assert [row.descrizione_originale for row in by_number["A1"].rows] == ["Prodotto inventato uno"]
    assert [row.descrizione_originale for row in by_number["B2"].rows] == ["Prodotto inventato due"]


# --- 2. Note di credito TD04: segno dal TipoDocumento ------------------------

def test_parse_xml_td04_credit_note_gets_negative_totals():
    result = parse_xml(FIXTURES / "fattura_nota_credito.xml")
    invoice = result["invoice"]
    assert invoice["tipo_documento"] == "TD04"
    assert invoice["documento_credito"] is True
    assert invoice["imponibile"] == "-100.00"
    assert invoice["iva"] == "-22.00"
    assert invoice["totale"] == "-122.00"
    assert result["rows"][0]["totale_riga"] == "-100.00"


def test_td04_import_counts_as_credit_not_spend(client, db):
    fixture = FIXTURES / "fattura_nota_credito.xml"
    with fixture.open("rb") as handle:
        preview = client.post(
            "/api/imports/preview",
            files={"file": ("fattura_nota_credito.xml", handle, "application/xml")},
        ).json()
    confirmed = client.post(f"/api/imports/{preview['job_id']}/confirm", json={})
    assert confirmed.status_code == 200
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["kpis"]["invoices"] == 0
    assert dashboard["kpis"]["total_spent"] == 0
    assert dashboard["period"]["credit_documents"] == 1
    assert dashboard["period"]["credit_total"] == -122.0


def test_parse_xml_normal_document_stays_positive():
    result = parse_xml(FIXTURES / "fattura_riepilogo.xml")
    assert result["invoice"]["tipo_documento"] is None
    assert result["invoice"]["documento_credito"] is False
    assert result["invoice"]["totale"] == "122.00"


# --- 3. XML incompleto: placeholder dichiarati, confidenza ridotta ----------

def test_parse_xml_missing_fields_warn_and_lower_confidence(tmp_path):
    xml = tmp_path / "incompleta.xml"
    xml.write_text(
        """<FatturaElettronica xmlns="urn:test"><FatturaElettronicaHeader><CedentePrestatore><DatiAnagrafici></DatiAnagrafici></CedentePrestatore></FatturaElettronicaHeader><FatturaElettronicaBody><DatiGenerali><DatiGeneraliDocumento><Divisa>EUR</Divisa></DatiGeneraliDocumento></DatiGenerali><DatiBeniServizi><DettaglioLinee><Descrizione>Riga inventata</Descrizione><Quantita>1</Quantita><PrezzoUnitario>10.00</PrezzoUnitario><PrezzoTotale>10.00</PrezzoTotale><AliquotaIVA>22</AliquotaIVA></DettaglioLinee></DatiBeniServizi></FatturaElettronicaBody></FatturaElettronica>""",
        encoding="utf-8",
    )
    result = parse_xml(xml)
    assert result["invoice"]["numero"] == "SENZA-NUMERO"
    assert result["invoice"]["data"] == date.today().isoformat()
    assert result["supplier"]["ragione_sociale"] == "Fornitore da verificare"
    assert result["confidence"] < 1.0
    joined = " ".join(result["warnings"])
    assert "SENZA-NUMERO" in joined
    assert "Data documento assente" in joined
    assert "Riepilogo IVA assente" in joined
    assert "Fornitore assente" in joined


# --- 4. Ask: perimetro parziale dichiarato, niente confidenza alta ----------

def test_ask_verify_flags_truncated_cache():
    from app.agent_orchestrator import _deterministic_answer, _verify

    context = {"cache_truncated": True, "cache_total": 6000, "cache_loaded": 5000, "cache_limit": 5000}
    verification = _verify(context)
    assert verification["ok"] is False
    assert any("Perimetro parziale" in warning and "6000" in warning for warning in verification["warnings"])

    max_context = {
        **context,
        "max_invoice": {"invoice_number": "F-9", "supplier_name": "Fornitore Inventato", "invoice_date": "2026-01-01", "total": 999.0},
    }
    answer = _deterministic_answer("Qual è la fattura più alta?", max_context, verification)
    assert answer is not None
    assert answer["confidence"] == "medium"


def test_ask_verify_complete_cache_stays_ok():
    from app.agent_orchestrator import _verify

    verification = _verify({"cache_truncated": False, "cache_total": 10, "cache_loaded": 10, "cache_limit": 5000})
    assert not any("Perimetro parziale" in warning for warning in verification["warnings"])


# --- 5+6. Fallback locale fornitori: contratto totali e dettaglio apribile --

def _supplier_with_invoices(db):
    supplier = Supplier(ragione_sociale="Fornitore Fallback Inventato")
    db.add(supplier)
    db.flush()
    db.add_all([
        Invoice(supplier_id=supplier.id, numero="F-100", data=date(2026, 1, 10), imponibile=82, iva=18, totale=100),
        Invoice(supplier_id=supplier.id, numero="NC-30", data=date(2026, 1, 12), imponibile=-25, iva=-5, totale=-30),
    ])
    db.commit()
    return supplier


def test_central_suppliers_fallback_uses_central_totals_contract(client, db):
    supplier = _supplier_with_invoices(db)
    payload = client.get("/api/eye/central/suppliers").json()
    assert payload["local"] is True
    item = next(entry for entry in payload["items"] if entry["id"] == str(supplier.id))
    assert item["invoice_count"] == 2
    assert item["total_spent"] == 100.0
    assert item["credit_total"] == -30.0


def test_supplier_detail_falls_back_to_local_supplier(client, db):
    supplier = _supplier_with_invoices(db)
    response = client.get(f"/api/eye/central/suppliers/{supplier.id}")
    assert response.status_code == 200
    detail = response.json()
    assert detail["local"] is True
    assert detail["supplier"]["ragione_sociale"] == "Fornitore Fallback Inventato"
    assert detail["supplier"]["invoice_count"] == 2
    assert detail["supplier"]["total_spent"] == 100.0
    assert detail["supplier"]["credit_total"] == -30.0
    assert len(detail["invoices"]) == 2
    assert detail["invoices_at_limit"] is False


def test_supplier_detail_unknown_local_id_still_404(client, db):
    response = client.get("/api/eye/central/suppliers/987654")
    assert response.status_code == 404


# --- 7. Tetti dichiarati: /suppliers dichiara il totale reale ---------------

def test_suppliers_endpoint_declares_real_total(client, db):
    db.add_all([Supplier(ragione_sociale=f"Fornitore Tetti Inventato {index:02d}") for index in range(51)])
    db.commit()
    payload = client.get("/api/suppliers", params={"q": "Tetti Inventato"}).json()
    assert payload["total"] == 51
    assert len(payload["items"]) == 50
    assert payload["limit"] == 50


# --- 8. Salute dati: conteggio reale degli errori import --------------------

def test_data_health_counts_all_import_errors(client, db):
    db.add_all([AuditLog(event_type="import.error", message=f"Errore inventato {index}") for index in range(11)])
    db.commit()
    payload = client.get("/api/eye/data-health").json()
    assert payload["imports"]["errors"] == 11
    assert payload["imports"]["latest_errors_limit"] == 10
    assert len(payload["imports"]["latest_errors"]) == 10
