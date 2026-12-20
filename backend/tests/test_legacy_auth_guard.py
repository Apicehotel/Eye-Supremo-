"""Regressione audit 2026-12-20 (bug 1): le rotte legacy `/api/*` fuori da
`/api/eye/*` ignoravano il login locale configurato — un client senza
sessione poteva creare fornitori/prodotti/fatture e leggere export e
dashboard. Ora la guardia copre tutte le rotte legacy (scritture e
letture); restano pubbliche per design solo `/api/health` (launcher
desktop) e la documentazione API. Il seed configura il PIN di default,
quindi nei test l'auth locale è attiva.
"""
from fastapi.testclient import TestClient

from app.main import app
from app.database import SessionLocal
from app.models import Supplier


def _naked():
    return TestClient(app, raise_server_exceptions=False)


SUPPLIER = {"ragione_sociale": "Fornitore Guardia SRL", "partita_iva": "01234567890"}
PRODUCT = {"nome_canonico": "Prodotto Guardia", "categoria": "test", "unita_base": "pz"}
INVOICE = {
    "supplier_id": 1, "numero": "G1", "data": "2026-01-01",
    "imponibile": 1, "iva": 0, "totale": 1, "rows": [],
}


def test_legacy_writes_require_session():
    naked = _naked()
    assert naked.post("/api/suppliers", json=SUPPLIER).status_code == 401
    assert naked.post("/api/products", json=PRODUCT).status_code == 401
    assert naked.post("/api/invoices", json=INVOICE).status_code == 401
    assert naked.post("/api/imports/preview").status_code == 401
    assert naked.post("/api/imports/1/confirm", json={}).status_code == 401
    assert naked.post("/api/ai/ask", json={"question": "spesa?"}).status_code == 401
    # Alias v1: tradotto in /api/* e protetto allo stesso modo.
    assert naked.post("/api/v1/suppliers", json=SUPPLIER).status_code == 401
    db = SessionLocal()
    try:
        assert db.query(Supplier).filter(
            Supplier.ragione_sociale == "Fornitore Guardia SRL"
        ).count() == 0
    finally:
        db.close()


def test_legacy_reads_require_session():
    naked = _naked()
    for path in (
        "/api/suppliers",
        "/api/products",
        "/api/invoices",
        "/api/dashboard",
        "/api/search?q=guardia",
        "/api/history",
        "/api/anomalies",
        "/api/ollama/status",
        "/api/reports/spending.csv",
    ):
        response = naked.get(path)
        assert response.status_code == 401, f"{path} -> {response.status_code}"


def test_health_stays_public_for_launcher():
    assert _naked().get("/api/health").status_code == 200


def test_legacy_routes_work_with_session(client):
    assert client.post("/api/suppliers", json=SUPPLIER).status_code == 200
    assert client.get("/api/suppliers").status_code == 200
    assert client.get("/api/reports/spending.csv").status_code == 200
    assert client.get("/api/dashboard").status_code == 200
