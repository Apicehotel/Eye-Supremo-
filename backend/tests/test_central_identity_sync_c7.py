"""C7 catalogo online per UUID: soli dati inventati, nessun centrale reale.

Copre: default del gate G5 (catalogo per nome v1, switch UUID solo con
setting esplicito), validazione fail-closed delle risposte RPC v2
(paginazione/totale coerenti, UUID canonici, coverage coerente),
dettaglio per UUID e blocco diagnostico `catalog`.
"""
from __future__ import annotations

import asyncio

import app.central_service as central_service
from app.central_service import (
    central_identity_catalog_compare,
    central_identity_coverage,
    central_identity_product_detail,
    central_identity_product_page,
    get_central_catalog_uuid_mode,
)
from app.identity_sync import _set_setting, sync_diagnostics

UUID_A = "11111111-1111-4111-8111-111111111111"
UUID_B = "22222222-2222-4222-8222-222222222222"


def _page_payload(**over):
    payload = {
        "items": [
            {"product_uuid": UUID_A, "canonical_name": "Prodotto inventato A"},
            {"product_uuid": UUID_B, "canonical_name": "Prodotto inventato A"},
        ],
        "total": 3, "has_more": True, "catalog_version": "uuid-v2",
    }
    payload.update(over)
    return payload


def _patch_rpc(monkeypatch, payload):
    async def fake_rpc(name, args):
        assert name.startswith("eye_identity_")
        return payload

    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(central_service, "_identity_rpc", fake_rpc)


def test_catalog_mode_default_name_and_gate(db):
    assert get_central_catalog_uuid_mode(db) == "name"
    _set_setting(db, "central_catalog_uuid_mode", "uuid")
    db.commit()
    assert get_central_catalog_uuid_mode(db) == "uuid"
    _set_setting(db, "central_catalog_uuid_mode", "valore-inventato")
    db.commit()
    # Valore fuori enum: fail-closed sul default v1.
    assert get_central_catalog_uuid_mode(db) == "name"


def test_diagnostics_catalog_block_default(db):
    block = sync_diagnostics(db)["central_identity_sync"]["catalog"]
    assert block == {
        "mode": "name", "default": "name", "gate_g5_approved": False,
        "active_catalog": "name-v1", "shadow_compare_available": True,
    }
    _set_setting(db, "central_catalog_uuid_mode", "uuid")
    db.commit()
    block = sync_diagnostics(db)["central_identity_sync"]["catalog"]
    assert block["gate_g5_approved"] is True
    assert block["active_catalog"] == "uuid-v2"


def test_identity_page_homonyms_distinct_and_pagination(monkeypatch):
    _patch_rpc(monkeypatch, _page_payload())
    page = asyncio.run(central_identity_product_page("", 2, 0))
    assert page["available"] is True
    # Omonimi: stesso nome, UUID diversi = righe distinte.
    assert [i["product_uuid"] for i in page["items"]] == [UUID_A, UUID_B]
    assert page["total"] == 3 and page["has_more"] is True
    assert page["truncated"] is True and page["total_unknown"] is False


def test_identity_page_incoherent_total_rejected(monkeypatch):
    _patch_rpc(monkeypatch, _page_payload(total=1))
    page = asyncio.run(central_identity_product_page("", 2, 0))
    assert page["available"] is False and page["total"] is None


def test_identity_page_non_uuid_item_rejected(monkeypatch):
    _patch_rpc(monkeypatch, _page_payload(
        items=[{"product_uuid": "non-uuid"}], total=1, has_more=False))
    page = asyncio.run(central_identity_product_page("", 2, 0))
    assert page["available"] is False


def test_identity_detail_validates_uuid(monkeypatch):
    async def fake_rpc(name, args):
        return {"catalog_version": "uuid-v2",
                "product": {"product_uuid": UUID_A,
                            "canonical_name": "Prodotto inventato A"},
                "history": [], "excluded_rows": []}

    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(central_service, "_identity_rpc", fake_rpc)
    detail = asyncio.run(central_identity_product_detail(UUID_A))
    assert detail["available"] is True
    bad = asyncio.run(central_identity_product_detail("non-un-uuid"))
    assert bad["available"] is False and bad["product"] is None


def test_identity_detail_mismatched_uuid_rejected(monkeypatch):
    async def fake_rpc(name, args):
        return {"catalog_version": "uuid-v2",
                "product": {"product_uuid": UUID_B}}

    monkeypatch.setattr(central_service, "configured", lambda: True)
    monkeypatch.setattr(central_service, "_identity_rpc", fake_rpc)
    detail = asyncio.run(central_identity_product_detail(UUID_A))
    assert detail["available"] is False


def test_coverage_exclusion_sum_must_match(monkeypatch):
    base = {
        "catalog_version": "uuid-v2", "current_rows": 10,
        "superseded_rows": 2, "reliable_rows": 6, "excluded_rows": 4,
        "excluded_missing_identity": 2,
        "excluded_identity_not_reliable": 1,
        "excluded_product_not_active_or_confirmed": 1,
    }
    _patch_rpc(monkeypatch, dict(base))
    coverage = asyncio.run(central_identity_coverage())
    assert coverage["available"] is True
    _patch_rpc(monkeypatch, dict(base, excluded_rows=5))
    coverage = asyncio.run(central_identity_coverage())
    assert coverage["available"] is False


def test_compare_requires_coherent_totals(monkeypatch):
    _patch_rpc(monkeypatch, {
        "v1": {"total": 5}, "v2": {"total": 6},
        "divergences": ["homonyms_split_in_v2"]})
    compare = asyncio.run(central_identity_catalog_compare("inventato"))
    assert compare["available"] is True
    _patch_rpc(monkeypatch, {"v1": {}, "v2": {"total": 6}, "divergences": []})
    compare = asyncio.run(central_identity_catalog_compare("inventato"))
    assert compare["available"] is False
