"""Regressioni verifica C2 c9b38b7: invalid/dead-letter, barriera,
recoverable, diagnostica. Soli dati inventati, nessun centrale reale."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, text

from app import identity_sync
from app.data_quality import data_quality_csv
from app.identity_sync import (
    push_identity_sync, retry_dead_letters, set_sync_mode, sync_diagnostics)
from app.models import AppSetting, IdentityOutbox, IdentitySyncEntityState
from tests.test_central_identity_sync_c2 import _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import ACTOR, _events, _keep


def _pushes(calls):
    return [payload for action, payload in calls if action == "identity_push"]


def test_gateway_invalid_su_payload_valido_dead_letter_no_loop(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    config = _events(db, "config")[0]
    _keep(db, [config])
    transport, calls = _push_transport({"config": ("rejected", "config_fields_invalid")})
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(config)
    assert result["dead_letter"] == 1
    assert config.status == "dead_letter"
    assert config.last_error_code == "config_fields_invalid"
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert len(_pushes(calls)) == 1
    assert retry_dead_letters(db)["requeued"] == 1
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(config)
    assert len(_pushes(calls)) == 2 and config.status == "dead_letter"


def test_root_strutturale_chiuso_locale_indipendente_procede(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.entity_uuid = root.entity_uuid.upper()
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None
    assert independent.status == "acked"
    assert all(event["entity_uuid"] != root.entity_uuid
               for payload in _pushes(calls) for event in payload["events"])


def test_root_suspended_invalid_cross_actor_non_spedito(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    payload = json.loads(root.payload_json)
    payload["canonical_name"] = ""
    root.payload_json = json.dumps(payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(payload)
    root.status = "suspended"
    root.last_error_code = "invalid_payload_local"
    root.shipping_counter = 10
    root.shipping_actor = "altro-inventato"
    root.attempts = 1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert _pushes(calls) == []
    assert result["error_code"] == "barrier_root_actor_mismatch"
    db.refresh(independent)
    assert independent.status == "pending"


def test_assigned_min_suspended_e_oldest_corrotto(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, pending = _events(db, "product")[:2]
    root.status = "suspended"
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    pending.shipping_counter = 20
    pending.shipping_actor = ACTOR
    pending.attempts = 1
    _keep(db, [root, pending])
    db.execute(text("UPDATE identity_outbox SET created_at='corrotto' WHERE id=:id"),
               {"id": pending.id})
    db.execute(text("UPDATE identity_outbox SET updated_at='corrotto' WHERE id=:id"),
               {"id": root.id})
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    outbox = diag["outbox"]
    assert outbox["assigned_unresolved"] == 2
    assert outbox["min_assigned_shipping_counter"] == 10
    assert outbox["pending_invalid_timestamp_events"] == 1
    assert outbox["suspended_invalid_timestamp_events"] == 1
    assert outbox["oldest_pending_at"] is None
    assert outbox["oldest_suspended_at"] is None
    csv = data_quality_csv({"central_identity_sync": diag})
    assert "outbox_pending_invalid_timestamp_events" in csv
    assert "pending+pushing+suspended" in csv


def test_primario_id_uguali_senza_conferma_non_confermato(db):
    _seed(db)
    result = set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    device_id = result["device_id"]
    for key in (identity_sync.PRIMARY_CONFIRMED_BY_KEY,
                identity_sync.PRIMARY_CONFIRMED_AT_KEY):
        row = db.get(AppSetting, key)
        if row is not None:
            db.delete(row)
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["device_id"] == diag["primary_device_id"] == device_id
    assert diag["primary_confirmed"] is False
    assert diag["activation_blocked"] is True


def test_last_push_duplicate_conflict_opened_e_last_shadow_duplicate(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    _keep(db, [product])

    async def transport(action, payload):
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        event = payload["events"][0]
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "accepted": 0, "duplicate": 1,
                "conflict": 0, "rejected": 0,
                "results": [{"event_uuid": event["event_uuid"],
                             "status": "duplicate", "code": "duplicate_event",
                             "seq": 1, "revision": 1, "conflict_id": 42,
                             "extra_fields_ignored": 0}]}

    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["last_push"]["duplicate"] == 1
    assert diag["last_push"]["conflict_opened"] == 1
    assert diag["last_push"]["ok"] is False

    shadow = {
        "at": "2026-12-16T00:00:00Z", "ok": False, "blocked": False,
        "incomplete": False, "mode": "shadow", "dry_run": True,
        "persisted": False, "error_code": None, "events": 1,
        "events_checked": 1, "batches": 1, "batches_completed": 1,
        "accepted": 0, "duplicate": 1, "conflict": 0, "conflict_opened": 1,
        "rejected": 0, "skipped_limit": 0, "skipped_suspended": 0,
        "skipped_dependency": 0, "skipped_actor_mismatch": 0,
        "skipped_acked_identical": 0, "codes": {"duplicate_event": 1},
    }
    assert identity_sync._sanitize_last_shadow(shadow) is not None
    assert identity_sync._sanitize_last_shadow(
        {**shadow, "codes": {"valid_dry_run": 1}}) is None


def test_cap_evidenza_non_pertinente_o_hash_vuoto_non_sblocca(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    alias = _events(db, "alias")[0]
    config = _events(db, "config")[0]
    product.status = "conflict"
    product.attempts = 8
    product.shipping_counter = 50
    product.shipping_actor = ACTOR
    product.last_error_code = "identity_state_upgrade_without_decision"
    product.updated_at = datetime.now() - timedelta(hours=2)
    _keep(db, [product])
    # Config ackata nuova stesso prodotto: non è referente.
    config_payload = json.loads(config.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="config", entity_uuid=config.entity_uuid,
        central_revision=1, status="acked",
        payload_json=json.dumps(config_payload),
        payload_hash=identity_sync._payload_hash(config_payload),
        updated_at=datetime.now() - timedelta(hours=1)))
    # Alias referente ackato ma hash vuoto: non evidenza coerente.
    alias_payload = json.loads(alias.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid,
        central_revision=1, status="acked",
        payload_json=json.dumps(alias_payload), payload_hash="",
        updated_at=datetime.now() - timedelta(hours=1)))
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert _pushes(calls) == []

    state = db.get(IdentitySyncEntityState, ("alias", alias.entity_uuid))
    state.payload_hash = identity_sync._payload_hash(alias_payload)
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "acked"
    assert product.recoverable_evidence_at is not None


def test_referente_pending_non_pertinente_non_bypassa_backoff(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    alias = _events(db, "alias")[0]
    product.status = "conflict"
    product.attempts = 1
    product.shipping_counter = 10
    product.shipping_actor = ACTOR
    product.last_error_code = "archive_vs_confirm"
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    payload = json.loads(alias.payload_json)
    payload["status"] = "rejected"
    alias.payload_json = json.dumps(payload, sort_keys=True)
    alias.payload_hash = identity_sync._payload_hash(payload)
    alias.next_attempt_at = datetime.now() + timedelta(hours=2)
    _keep(db, [product, alias])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert _pushes(calls) == []


def test_dead_letter_too_large_payload_corretto_successivo(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    config = _events(db, "config")[0]
    config.status = "dead_letter"
    config.last_error_code = "event_too_large"
    config.attempts = 1
    _keep(db, [config])
    # Nuovo evento stesso entity payload diverso (corretto): supersede dead.
    payload = json.loads(config.payload_json)
    payload["display_name"] = "Prodotto inventato corretto"
    newer = IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=config.device_counter + 100,
        entity_type="config", entity_uuid=config.entity_uuid,
        change_type=config.change_type, base_revision=config.base_revision,
        actor=ACTOR, payload_json=json.dumps(payload, sort_keys=True),
        payload_hash=identity_sync._payload_hash(payload), status="pending",
        attempts=0, device_id=config.device_id)
    db.add(newer)
    db.commit()
    # Enqueue reale via mutazione config: deve scartare dead obsoleto.
    from app.models import ProductConfig
    row = db.scalar(select(ProductConfig))
    row.display_name = "Prodotto inventato corretto 2"
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(newer)
    assert newer.status in {"acked", "pending"}
    assert _pushes(calls)


def test_device_seed_non_canonico_on_errore_senza_cambio(db):
    _seed(db)
    # Evidenza outbox/primario con device v7 non canonico.
    db.add(AppSetting(key=identity_sync.DEVICE_ID_KEY,
                      value="11111111-1111-7111-8111-111111111111"))
    db.add(AppSetting(key=identity_sync.PRIMARY_DEVICE_KEY,
                      value="11111111-1111-7111-8111-111111111111"))
    db.commit()
    with pytest.raises(ValueError, match="device_identity_noncanonical"):
        set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["mode"] == "off"
    assert db.scalars(select(IdentityOutbox)).all() == []


def test_relationship_referente_blocked_due_prodotti(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    # Rendi entrambi i prodotti provisional senza referente ackato/pending:
    # relationship pending deve contare 2 prodotti distinti.
    for product in _events(db, "product"):
        payload = json.loads(product.payload_json)
        payload["identity_state"] = "provisional"
        payload["source"] = None
        payload["referenced_by_confirmed"] = True
        product.payload_json = json.dumps(payload, sort_keys=True)
        product.payload_hash = identity_sync._payload_hash(payload)
        db.add(IdentitySyncEntityState(
            entity_type="product", entity_uuid=product.entity_uuid,
            central_revision=1, status="acked",
            payload_json=product.payload_json,
            payload_hash=product.payload_hash))
    relationship = _events(db, "relationship")[0]
    _keep(db, [relationship])
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["referente_blocked"] == 2
    assert diag["outbox"]["referente_blocked_distinct_products"] == 2
