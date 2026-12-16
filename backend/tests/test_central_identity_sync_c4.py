"""C4 conflitti e risoluzione: soli dati inventati, nessun centrale reale."""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import select

from app.identity_conflicts import (
    conflicts_diagnostics,
    fetch_central_conflicts,
    list_conflicts,
    preview_resolution,
    refresh_local_conflicts,
    resolve_conflict,
)
from app.identity_pull import apply_changes
from app.identity_sync import (
    SYNC_MODE_KEY,
    _set_setting,
    get_device_id,
    get_device_secret,
    set_sync_mode,
)
from app.models import (
    IdentityConflictItem,
    IdentityInbox,
    IdentityOutbox,
    Product,
    ProductAlias,
    ProductMatchDecision,
)

DEVICE = "22222222-2222-4222-8222-222222222222"
OTHER_DEVICE = "33333333-3333-4333-8333-333333333333"


def _uuid() -> str:
    return str(uuid.uuid4())


def _run(coro):
    return asyncio.run(coro)


def _product(db, name: str) -> Product:
    product = Product(nome_canonico=name, nome_normalizzato=name.lower(),
                      status="active", identity_state="confirmed",
                      source="review_queue")
    db.add(product)
    db.flush()
    return product


def _enable_primary(db):
    return set_sync_mode(db, "on", confirm_primary=True,
                         actor="utente-inventato", device_name="PC inventato")


def _duplicate_item(db, incumbent: Product, challenger: Product, *,
                    conflict_id: int = 41) -> IdentityConflictItem:
    item = IdentityConflictItem(
        conflict_key=f"central:{conflict_id}", source="central",
        central_conflict_id=conflict_id,
        conflict_type="duplicate_product_candidate",
        entity_type="product", entity_key=f"product:{incumbent.uuid}",
        entity_uuid=str(incumbent.uuid),
        incumbent_json=json.dumps({"product_uuid": str(incumbent.uuid)}),
        challenger_json=json.dumps({"product_uuid": str(challenger.uuid)}),
        status="open")
    db.add(item)
    db.commit()
    return item


def test_refresh_materializza_inbox_e_outbox(db):
    db.add(IdentityInbox(
        event_uuid=_uuid(), central_seq=7, entity_type="alias",
        entity_uuid=_uuid(), revision=1, change_type="upsert",
        payload_json="{}", status="conflict",
        error_code="dependency_missing"))
    db.add(IdentityOutbox(
        event_uuid=_uuid(), device_counter=1, entity_type="alias",
        entity_uuid=_uuid(), change_type="upsert", base_revision=0,
        payload_json="{}", payload_hash="x" * 64, status="conflict",
        last_error_code="alias_target_divergent", conflict_id=9))
    db.commit()
    result = refresh_local_conflicts(db)
    assert result["created"] == 2
    assert refresh_local_conflicts(db)["created"] == 0
    queue = list_conflicts(db)
    assert queue["counts"]["open"] == 2
    diag = conflicts_diagnostics(db)
    assert diag["open"] == 2 and "alias_target_divergent" in diag["by_type"]


def _conflicts_page(rows, *, has_more=False, next_after_id=None):
    if next_after_id is None:
        next_after_id = rows[-1]["conflict_id"] if rows else 0
    return {"ok": True, "contract_version": "identity-sync-v1",
            "conflicts": rows, "has_more": has_more,
            "next_after_id": next_after_id}


def _central_row(conflict_id=41, status="open"):
    return {"conflict_id": conflict_id,
            "conflict_type": "alias_target_divergent",
            "entity_type": "alias", "entity_key": "alias: inventata",
            "incumbent": {"alias_uuid": _uuid()},
            "challenger": {"alias_uuid": _uuid()},
            "status": status, "resolution_decision_uuid": None,
            "created_at": "2026-12-16T10:00:00Z",
            "resolved_at": None, "resolved_by": None}


def test_fetch_off_non_contatta_e_shadow_non_persiste(db):
    calls = []

    async def transport(action, payload):
        calls.append(action)
        return _conflicts_page([_central_row()])

    result = _run(fetch_central_conflicts(db, actor="utente-inventato",
                                          transport=transport))
    assert result["fetched"] == 0 and calls == []
    _set_setting(db, SYNC_MODE_KEY, "shadow")
    get_device_id(db, create=True)
    get_device_secret(db, create=True)
    db.commit()
    result = _run(fetch_central_conflicts(db, actor="utente-inventato",
                                          transport=transport))
    assert result["fetched"] == 1 and result["persisted"] is False
    assert db.scalars(select(IdentityConflictItem)).all() == []


def test_fetch_on_persiste_e_chiude_risolti(db):
    _enable_primary(db)

    async def transport_open(action, payload):
        return _conflicts_page([_central_row(41, "open")])

    result = _run(fetch_central_conflicts(db, actor="utente-inventato",
                                          transport=transport_open))
    assert result["persisted"] is True and result["open"] == 1
    item = db.scalar(select(IdentityConflictItem))
    assert item.status == "open" and item.central_conflict_id == 41

    async def transport_resolved(action, payload):
        return _conflicts_page([_central_row(41, "resolved")])

    _run(fetch_central_conflicts(db, actor="utente-inventato",
                                 transport=transport_resolved))
    db.refresh(item)
    assert item.status == "resolved"


def test_anteprima_obbligatoria_e_token_stale(db):
    _enable_primary(db)
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    item = _duplicate_item(db, incumbent, challenger)
    with pytest.raises(ValueError, match="preview_token_invalid_or_stale"):
        resolve_conflict(db, item, "merge_products", actor="utente-inventato",
                         preview_token="token-inventato",
                         params={"survivor_uuid": str(incumbent.uuid)})
    preview = preview_resolution(db, item, "merge_products",
                                 {"survivor_uuid": str(incumbent.uuid)})
    assert preview["impact"]["automatic"] is False
    assert preview["preview_token"]


def test_risoluzione_merge_e_undo_consapevole(db):
    _enable_primary(db)
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    alias = ProductAlias(product_id=challenger.id,
                         descrizione="DESCRIZIONE INVENTATA",
                         normalized="descrizione inventata", scope="global",
                         status="confirmed", confirmed=True, method="human",
                         decided_by="utente-inventato")
    db.add(alias)
    db.commit()
    item = _duplicate_item(db, incumbent, challenger)
    preview = preview_resolution(db, item, "merge_products",
                                 {"survivor_uuid": str(incumbent.uuid)})
    assert preview["impact"]["aliases_affected"] == 1
    result = resolve_conflict(db, item, "merge_products",
                              actor="utente-inventato",
                              preview_token=preview["preview_token"],
                              params={"survivor_uuid": str(incumbent.uuid)})
    assert result["applied"] is True
    db.refresh(challenger)
    db.refresh(alias)
    assert challenger.status == "merged"
    assert challenger.merged_into_id == incumbent.id
    assert alias.product_id == incumbent.id
    merge_decision = db.scalars(select(ProductMatchDecision).where(
        ProductMatchDecision.action == "merge")).first()
    assert merge_decision is not None
    # Undo della fusione tramite una nuova voce di coda.
    undo_item = IdentityConflictItem(
        conflict_key="inbox:99", source="inbox", central_conflict_id=None,
        conflict_type="undo_vs_later_decision", entity_type="decision",
        entity_key=f"decision:{merge_decision.uuid}",
        entity_uuid=str(merge_decision.uuid), status="open")
    db.add(undo_item)
    db.commit()
    preview = preview_resolution(db, undo_item, "undo_decision",
                                 {"decision_uuid": str(merge_decision.uuid)})
    result = resolve_conflict(db, undo_item, "undo_decision",
                              actor="utente-inventato",
                              preview_token=preview["preview_token"],
                              params={"decision_uuid": str(merge_decision.uuid)})
    assert result["applied"] is True
    db.refresh(challenger)
    db.refresh(alias)
    assert challenger.status == "active" and challenger.merged_into_id is None
    assert alias.product_id == challenger.id


def test_anteprima_undo_dichiara_target_e_conferma_consapevole(db):
    from datetime import datetime, timedelta

    _enable_primary(db)
    product = _product(db, "Prodotto inventato A")
    target = ProductMatchDecision(
        action="same", actor="utente-inventato", source_key="ambito-inventato",
        product_id=product.id, idempotency_key="decisione-target-inventata",
        created_at=datetime(2026, 12, 16, 10, 0, 0))
    db.add(target)
    db.flush()
    later = ProductMatchDecision(
        action="same", actor="utente-inventato", source_key="ambito-inventato",
        product_id=product.id, idempotency_key="decisione-successiva-inventata",
        created_at=datetime(2026, 12, 16, 10, 0, 0) + timedelta(minutes=5))
    db.add(later)
    item = IdentityConflictItem(
        conflict_key="inbox:undo-preview", source="inbox",
        central_conflict_id=None, conflict_type="undo_vs_later_decision",
        entity_type="decision", entity_key=f"decision:{target.uuid}",
        entity_uuid=str(target.uuid), status="open")
    db.add(item)
    db.commit()
    # Senza conferma consapevole: l'anteprima dichiara target e obbligo,
    # e la risoluzione con gli stessi parametri fallisce chiusa.
    preview = preview_resolution(db, item, "undo_decision",
                                 {"decision_uuid": str(target.uuid)})
    assert preview["impact"]["decision_uuid"] == str(target.uuid)
    assert preview["impact"]["undo_target_found"] is True
    assert preview["impact"]["later_decisions_count"] == 1
    assert preview["impact"]["confirm_conscious_required"] is True
    assert preview["impact"]["confirm_conscious"] is False
    with pytest.raises(ValueError, match="undo_vs_later_decision_requires_conscious_confirm"):
        resolve_conflict(db, item, "undo_decision", actor="utente-inventato",
                         preview_token=preview["preview_token"],
                         params={"decision_uuid": str(target.uuid)})
    db.rollback()
    # Con conferma consapevole nei parametri (anteprima coerente con la
    # scelta): token diverso e risoluzione completabile da UI.
    conscious = preview_resolution(
        db, item, "undo_decision",
        {"decision_uuid": str(target.uuid), "confirm_conscious": True})
    assert conscious["preview_token"] != preview["preview_token"]
    assert conscious["impact"]["confirm_conscious"] is True
    result = resolve_conflict(
        db, item, "undo_decision", actor="utente-inventato",
        preview_token=conscious["preview_token"],
        params={"decision_uuid": str(target.uuid), "confirm_conscious": True})
    assert result["applied"] is True


def test_anteprima_archive_dichiara_prodotto_bersaglio(db):
    _enable_primary(db)
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    item = _duplicate_item(db, incumbent, challenger)
    preview = preview_resolution(db, item, "archive_product",
                                 {"product_uuid": str(challenger.uuid)})
    assert preview["impact"]["product_uuid"] == str(challenger.uuid)
    assert preview["impact"]["product_status"] == "active"
    result = resolve_conflict(db, item, "archive_product",
                              actor="utente-inventato",
                              preview_token=preview["preview_token"],
                              params={"product_uuid": str(challenger.uuid)})
    assert result["applied"] is True
    db.refresh(challenger)
    db.refresh(incumbent)
    assert challenger.status == "archived" and incumbent.status == "active"


def test_router_accetta_product_uuid_in_preview_e_resolve(db):
    # Il pannello invia product_uuid: il router deve accettarlo (niente
    # 422 invalid_payload) e inoltrarlo ai parametri di risoluzione.
    from app.routers.product_identity_eye import (
        product_identity_sync_conflict_preview,
        product_identity_sync_conflict_resolve,
    )

    _enable_primary(db)
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    item = _duplicate_item(db, incumbent, challenger)
    preview = product_identity_sync_conflict_preview(
        item.id, {"resolution": "archive_product",
                  "product_uuid": str(challenger.uuid)},
        actor="utente-inventato", db=db)
    assert preview["impact"]["product_uuid"] == str(challenger.uuid)
    result = product_identity_sync_conflict_resolve(
        item.id, {"resolution": "archive_product",
                  "preview_token": preview["preview_token"],
                  "product_uuid": str(challenger.uuid)},
        actor="utente-inventato", db=db)
    assert result["applied"] is True
    db.refresh(challenger)
    assert challenger.status == "archived"


def test_non_primario_puo_solo_proporre(db):
    _set_setting(db, SYNC_MODE_KEY, "on")
    get_device_id(db, create=True)
    get_device_secret(db, create=True)
    db.commit()
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    item = _duplicate_item(db, incumbent, challenger)
    preview = preview_resolution(db, item, "merge_products",
                                 {"survivor_uuid": str(incumbent.uuid)})
    result = resolve_conflict(db, item, "merge_products",
                              actor="utente-inventato",
                              preview_token=preview["preview_token"],
                              params={"survivor_uuid": str(incumbent.uuid)})
    assert result["applied"] is False and result["proposed"] is True
    db.refresh(challenger)
    assert challenger.status == "active"
    db.refresh(item)
    assert item.status == "proposed"


def test_off_sola_lettura_niente_risoluzione(db):
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    item = _duplicate_item(db, incumbent, challenger)
    preview = preview_resolution(db, item, "merge_products",
                                 {"survivor_uuid": str(incumbent.uuid)})
    with pytest.raises(ValueError, match="sync_off_read_only"):
        resolve_conflict(db, item, "merge_products", actor="utente-inventato",
                         preview_token=preview["preview_token"],
                         params={"survivor_uuid": str(incumbent.uuid)})


def _decision_change(seq, decision_uuid, payload, change_type="decision"):
    return {"seq": seq, "event_uuid": _uuid(), "entity_type": "decision",
            "entity_uuid": decision_uuid, "revision": 1,
            "change_type": change_type, "payload": payload,
            "actor": "utente-inventato", "device_id": OTHER_DEVICE,
            "base_revision": 0}


def _decision_payload(decision_uuid, action, product_uuid, **over):
    payload = {"decision_uuid": decision_uuid,
               "idempotency_key": f"inventata-{decision_uuid[:8]}",
               "action": action, "actor": "utente-inventato",
               "source_key": "b" * 64, "product_uuid": product_uuid,
               "related_product_uuid": None, "alias_uuid": None,
               "before_summary": None, "after_summary": {"status": "confirmed"},
               "undo_of_uuid": None, "conflict_id": None}
    payload.update(over)
    return payload


def test_pull_applica_merge_archive_e_resolve(db):
    _enable_primary(db)
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    item = _duplicate_item(db, incumbent, challenger, conflict_id=77)
    merge_uuid, archive_uuid, resolve_uuid = _uuid(), _uuid(), _uuid()
    counts = apply_changes(db, [
        _decision_change(1, merge_uuid, _decision_payload(
            merge_uuid, "merge", str(challenger.uuid),
            related_product_uuid=str(incumbent.uuid),
            after_summary={"status": "merged"})),
        _decision_change(2, archive_uuid, _decision_payload(
            archive_uuid, "archive", str(incumbent.uuid),
            after_summary={"status": "archived"})),
        _decision_change(3, resolve_uuid, _decision_payload(
            resolve_uuid, "resolve_conflict", str(incumbent.uuid),
            conflict_id=77), change_type="conflict_resolved"),
    ], apply=True, own_device_id=DEVICE)
    assert counts["applied"] == 3, counts
    db.refresh(challenger)
    db.refresh(incumbent)
    db.refresh(item)
    assert challenger.status == "merged"
    assert incumbent.status == "archived"
    assert item.status == "resolved"
    assert item.resolution_decision_uuid == resolve_uuid


def test_cattura_decisione_merge_non_piu_sospesa(db):
    _enable_primary(db)
    incumbent = _product(db, "Prodotto inventato A")
    challenger = _product(db, "Prodotto inventato B")
    db.add(ProductMatchDecision(
        action="merge", actor="utente-inventato",
        source_key="merge-inventata", product_id=challenger.id,
        related_product_id=incumbent.id,
        idempotency_key="merge-inventata-1"))
    db.commit()
    events = [e for e in db.scalars(select(IdentityOutbox))
              if e.entity_type == "decision"]
    assert events, "la decisione merge deve essere catturata in outbox"
    assert all(e.last_error_code != "decision_suspended_until_c4" for e in events)
    payloads = [json.loads(e.payload_json) for e in events]
    assert any(p.get("action") == "merge" for p in payloads)
