"""Destinazione hotel nell'upsert centrale delle fatture.

La destinazione si assegna in locale (InvoiceMeta.hotel) ma il payload di
upsert non la inviava mai: la colonna centrale destination_hotel restava
NULL su tutte le fatture (verifica 2026-12-18: 20.638/20.638 NULL) e la
classifica «hotel che ha speso di più» della Home online era sempre
vuota. Ora il payload la include sempre, validata sui tre codici ammessi.
"""
import asyncio
import json

import httpx
import pytest

from app import central_service
from app.central_service import central_invoice_upsert, validated_destination_hotel


@pytest.mark.parametrize("code,expected", [
    ("gio", "gio"),
    ("choco", "choco"),
    ("brigantino", "brigantino"),
    (" GIO ", "gio"),
    ("Choco", "choco"),
    (None, None),
    ("", None),
    ("general", None),
    ("altro-hotel", None),
    (42, None),
    (["gio"], None),
])
def test_validated_destination_hotel(code, expected):
    assert validated_destination_hotel(code) == expected


def _run_upsert(monkeypatch, destination):
    captured = {}

    class FakeResponse:
        status_code = 200
        content = b"{}"
        is_success = True

        def json(self):
            return {}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["payload"] = json
            return FakeResponse()

    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(central_service, "_credentials", lambda: ("admin", "654321"))
    monkeypatch.setattr(central_service.httpx, "AsyncClient", FakeClient)
    result = asyncio.run(central_invoice_upsert(
        source_hash="hash-inventato", source_filename="fattura-inventata.xml",
        supplier={"ragione_sociale": "Fornitore Inventato"},
        invoice={"numero": "1", "data": "2026-12-01", "imponibile": "100", "iva": "22", "totale": "122", "valuta": "EUR"},
        rows=[], destination_hotel=destination,
    ))
    assert result["synced"] is True
    return captured["payload"]


def test_upsert_payload_includes_validated_destination(monkeypatch):
    payload = _run_upsert(monkeypatch, "choco")
    assert payload["action"] == "upsert_invoice"
    assert payload["destination_hotel"] == "choco"


def test_upsert_payload_normalizes_and_rejects_dirty_destination(monkeypatch):
    assert _run_upsert(monkeypatch, " GIO ")["destination_hotel"] == "gio"
    assert _run_upsert(monkeypatch, "hotel-sconosciuto")["destination_hotel"] is None
    # Default (chiamate esistenti senza destinazione): campo presente, null.
    assert _run_upsert(monkeypatch, None)["destination_hotel"] is None
    # Il payload resta JSON serializzabile (nessun oggetto sporco).
    json.dumps(_run_upsert(monkeypatch, "brigantino"))


def test_import_confirm_passes_meta_destination_to_upsert(client, monkeypatch):
    """Il confirm dell'import XML legge la destinazione da InvoiceMeta e la
    passa all'upsert centrale con la firma reale (keyword-only)."""
    from pathlib import Path
    from unittest.mock import patch

    captured = {}

    async def fake_upsert(*, source_hash, source_filename, supplier, invoice, rows, destination_hotel=None):
        captured.update(destination_hotel=destination_hotel, rows=len(rows))
        return {"enabled": True, "synced": True}

    fixture = Path(__file__).parent / "fixtures" / "fattura.xml"
    with patch("app.routers.invoices_eye.central_invoice_upsert", new=fake_upsert):
        with fixture.open("rb") as f:
            preview = client.post(
                "/api/eye/invoices/import/preview",
                files={"file": ("fattura.xml", f, "application/xml")},
            ).json()
        confirmed = client.post(f"/api/eye/invoices/import/{preview['job_id']}/confirm", json={})
    assert confirmed.status_code == 200
    # All'import la destinazione non e' ancora assegnata: None dichiarato,
    # e l'upsert e' avvenuto con le righe della fattura.
    assert captured["destination_hotel"] is None
    assert captured["rows"] == 1
    assert confirmed.json()["central_sync"]["synced"] is True
