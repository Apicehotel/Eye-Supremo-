"""Regressioni verifica C2 f048457: dati inventati."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select

from app import identity_sync
from app.identity_sync import (
    enqueue_event, push_identity_sync, retry_dead_letters, set_sync_mode,
    snapshot_events, sync_diagnostics,
)
from app.models import AppSetting, IdentityOutbox, IdentitySyncEntityState
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed

ACTOR = "utente-inventato"


def test_barriera_minimo_shipping_e_actor_spedizione(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = db.scalars(select(IdentityOutbox).order_by(IdentityOutbox.device_counter)).all()
    low, high = events[0], events[1]
    low.shipping_counter = 10; low.shipping_actor = ACTOR; low.attempts = 1
    low.next_attempt_at = datetime.now() + timedelta(hours=1)
    high.shipping_counter = 11; high.shipping_actor = ACTOR; high.attempts = 1
    high.next_attempt_at = None
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["unknown_outcome_blocked"] == 1
    assert not [p for a, p in calls if a == "identity_push"]
    low.next_attempt_at = None; db.commit()
    result = asyncio.run(push_identity_sync(db, actor="altro-inventato", transport=transport))
    assert result["unknown_outcome_blocked"] == 1
    assert not [p for a, p in calls if a == "identity_push"]


def test_shadow_post_push_acked_identici_saltati_counter_offset(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, _ = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    max_shipping = max(e.shipping_counter or 0 for e in db.scalars(select(IdentityOutbox)))
    set_sync_mode(db, "shadow", actor=ACTOR)
    calls = []

    async def shadow(action, payload):
        calls.append(payload)
        return {"contract_version": "identity-sync-v1", "dry_run": True,
                "persisted": False, "results": [
                    {"event_uuid": e["event_uuid"], "status": "accepted",
                     "code": "valid_dry_run", "extra_fields_ignored": 0}
                    for e in payload["events"]]}

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=shadow))
    assert result["events"] == 0 and result["skipped_acked_identical"] >= 7
    assert calls == []
    product = db.scalars(select(identity_sync.Product)).first()
    product.nome_canonico = "Prodotto inventato modificato"
    product.nome_normalizzato = "prodotto inventato modificato"
    db.commit()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=shadow))
    assert result["events"] >= 1
    assert all(e["device_counter"] > max_shipping for p in calls for e in p["events"])


def test_tombstone_payload_mancante_sospeso_dichiarato(db):
    _seed(db)
    missing_uuid = str(uuid.uuid4())
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=missing_uuid, central_revision=2,
        status="acked", payload_hash="a" * 64, payload_json=None))
    db.commit()
    snapshot = snapshot_events(db, actor=ACTOR)
    tombstone = [p for kind, p in snapshot if kind == "product"
                 and p.get("product_uuid") == missing_uuid]
    assert tombstone and tombstone[0]["_suspension_code"] == "tombstone_payload_missing_local"
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == missing_uuid))
    assert event.status == "suspended"
    assert event.last_error_code == "tombstone_payload_missing_local"
    diag = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert diag["tombstone_payload_missing"] == 1


def test_timestamp_vuoto_e_last_push_incoerente_null(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    for key in ("central_identity_central_primary_verified_at",
                "central_identity_primary_confirmed_at"):
        row = db.get(AppSetting, key)
        if row:
            row.value = ""
    db.add(AppSetting(key="central_identity_last_push",
                      value=json.dumps({"at": "", "ok": True})))
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["central_primary_verified_at"] is None
    assert diag["last_push"] is None


def test_rotazione_recoverable_conserva_ordine_entita(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = db.scalars(select(IdentityOutbox).order_by(IdentityOutbox.device_counter)).first()
    old_counter, old_uuid = event.device_counter, event.event_uuid
    event.status = "dead_letter"; event.attempts = 2
    event.shipping_counter = 50; event.shipping_actor = ACTOR
    event.last_error_code = "base_revision_divergent"
    db.commit()
    retry_dead_letters(db)
    db.refresh(event)
    assert event.event_uuid != old_uuid
    assert event.device_counter == old_counter
    assert event.shipping_counter is None and event.shipping_actor is None


def test_register_claim_solo_dopo_conferma_e_shadow_parziale(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    claims = [p["primary_claim"] for a, p in calls if a == "identity_register_device"]
    assert claims == [True, False]
    set_sync_mode(db, "shadow", actor=ACTOR)
    product = db.scalars(select(identity_sync.Product)).first()
    product.nome_canonico = "Prodotto inventato shadow fail"
    product.nome_normalizzato = "prodotto inventato shadow fail"
    db.commit()

    async def fail(action, payload):
        raise RuntimeError("device_not_registered")

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=fail))
    assert result["blocked"] is True and result["error_code"] == "device_not_registered"


def test_closure_oltre_cap_deferita(db, monkeypatch):
    from tests.test_central_identity_sync_c2_verifica import _provisional
    from app.models import ProductAlias, ProductMatchDecision, Supplier
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl", partita_iva="01234567897")
    db.add(supplier); db.flush()
    product = _provisional(db)
    other = _provisional(db, "Provvisorio B inventato 100 g")
    decision = ProductMatchDecision(uuid=str(uuid.uuid4()), action="mark_variants",
        actor=ACTOR, source_key="inventata-cap", product_id=product.id,
        related_product_id=other.id, idempotency_key="inventata-cap")
    db.add(decision); db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    monkeypatch.setattr(identity_sync, "MAX_EVENTS", 2)
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    # Almeno la closure alias/prodotto/decision oltre cap non parte intera.
    assert result["skipped_limit"] >= 1
    assert all(len(p["events"]) <= 2 for a, p in calls if a == "identity_push")


def test_risposta_ack_revision_non_avanzata_rifiutata(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)

    async def bad(action, payload):
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": [
                    {"event_uuid": e["event_uuid"], "status": "accepted",
                     "code": "accepted", "seq": 1, "revision": e["base_revision"],
                     "extra_fields_ignored": 0} for e in payload["events"]]}

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=bad))
    assert result["accepted"] == 0
    assert not db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.status == "acked")).all()


def test_conflict_recoverable_riaccodato_da_push_senza_snapshot(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = db.scalars(select(IdentityOutbox).order_by(IdentityOutbox.device_counter)).first()
    old_uuid, old_counter = event.event_uuid, event.device_counter
    event.status = "conflict"; event.conflict_id = 7; event.attempts = 1
    event.shipping_counter = 99; event.shipping_actor = ACTOR
    event.last_error_code = "referenced_product_missing"
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(event)
    assert event.event_uuid != old_uuid and event.device_counter == old_counter
    assert event.status == "acked" and event.conflict_id is None
