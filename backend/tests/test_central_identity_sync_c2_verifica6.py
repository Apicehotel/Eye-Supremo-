"""Regressioni verifica C2 a370a6e: barriera/recoverable/closure/diagnostica.

Soli dati inventati e transport simulato; nessun centrale reale.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import text

from app import identity_sync
from app.data_quality import data_quality_csv
from app.identity_sync import push_identity_sync, set_sync_mode, sync_diagnostics
from app.models import AppSetting, IdentitySyncEntityState
from tests.test_central_identity_sync_c2 import _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import ACTOR, _events, _keep
from tests.test_central_identity_sync_c2_verifica5 import _provisional_seed


def test_root_sospeso_tentato_barriera_e_diagnostica(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _events(db, "alias")[0]
    # C4: le decisioni undo non sono più sospese; la root sospesa che
    # resta valida è un alias senza provenienza umana (fail-closed).
    payload = json.loads(root.payload_json)
    payload["method"] = "matcher"
    payload["decided_by"] = "system"
    root.payload_json = json.dumps(payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(payload)
    root.status = "suspended"
    root.last_error_code = "provenance_missing_local"
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    independent = _events(db, "product")[1]
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert calls == [] or all(action != "identity_push" for action, _ in calls)
    assert result["error_code"] == "barrier_root_suspended"
    diag = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert diag["barrier_root_suspended"] == 1
    assert diag["assigned_unresolved"] >= 1
    assert diag["unknown_outcome_assigned"] >= 1


def test_root_invalido_e_cross_actor_summary_error_code(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.shipping_counter = 10
    root.shipping_actor = "altro-inventato"
    root.attempts = 1
    _keep(db, [root, independent])
    transport, _calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["error_code"] == "barrier_root_actor_mismatch"

    root.shipping_actor = ACTOR
    payload = json.loads(root.payload_json)
    payload["canonical_name"] = ""
    root.payload_json = json.dumps(payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(payload)
    db.commit()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    # Root invalido assegnato: escape root-only, outcome noto solleva
    # la barriera (mock accetta, gateway reale rifiuterebbe).
    db.refresh(root)
    assert root.status in {"acked", "suspended", "conflict"}


def _recoverable_transport(code="alias_reference_missing"):
    calls = []

    async def transport(action, payload):
        calls.append((action, payload))
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        results = [{
            "event_uuid": event["event_uuid"], "status": "rejected", "code": code,
            "recoverable_attempts": 8, "recoverable_cap_exceeded": True,
            "retry_after_seconds": 3600, "extra_fields_ignored": 0,
        } for event in payload["events"]]
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": results,
                "accepted": 0, "duplicate": 0, "conflict": 0,
                "rejected": len(results)}

    return transport, calls


def test_recoverable_rejected_cap_non_ruota_e_backoff(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    product.attempts = 7
    product.shipping_counter = 10
    product.shipping_actor = ACTOR
    _keep(db, [product])
    transport, calls = _recoverable_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict"
    assert product.attempts == 8
    assert product.next_attempt_at is None
    first_uuid = product.event_uuid
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.event_uuid == first_uuid
    pushes = [payload for action, payload in calls if action == "identity_push"]
    assert len(pushes) == 1


def test_evidenza_non_ackata_incoerente_futura_non_sblocca_cap(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    product.status = "conflict"
    product.attempts = 8
    product.shipping_counter = 50
    product.shipping_actor = ACTOR
    product.last_error_code = "identity_state_upgrade_without_decision"
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    product.updated_at = datetime.now()
    _keep(db, [product])
    payload = json.loads(alias.payload_json)
    # Alias locale rejected mai ackato + state conflict/hash incoerente +
    # evidenza futura: nessuno sblocca cap/backoff.
    payload["status"] = "rejected"
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid, central_revision=1,
        status="conflict", payload_json=json.dumps(payload),
        payload_hash="0" * 64,
        updated_at=datetime.now() + timedelta(hours=12)))
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert all(action != "identity_push" for action, _ in calls)

    state = db.get(IdentitySyncEntityState, ("alias", alias.entity_uuid))
    good = json.loads(alias.payload_json)
    state.status = "acked"
    state.payload_json = json.dumps(good)
    state.payload_hash = identity_sync._payload_hash(good)
    state.updated_at = datetime.now() + timedelta(hours=12)
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert all(action != "identity_push" for action, _ in calls)

    # Evidenza futura anche entro skew non sblocca: serve ack passato
    # più nuovo dell'outcome (updated_at arretrato) e coerente.
    state.updated_at = datetime.now() + timedelta(minutes=1)
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict"
    product.updated_at = datetime.now() - timedelta(hours=2)
    product.next_attempt_at = datetime.now() - timedelta(minutes=1)
    state.updated_at = datetime.now() - timedelta(hours=1)
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "acked"


def test_conditional_ready_non_bypassa_backoff(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    product.status = "conflict"
    product.attempts = 1
    product.shipping_counter = 10
    product.shipping_actor = ACTOR
    product.last_error_code = "archive_vs_confirm"
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    product.updated_at = datetime.now()
    _keep(db, [product])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert all(action != "identity_push" for action, _ in calls)


def test_closure_config_tracking_relationship_prodotto_ackato_provisional(db):
    _provisional_seed(db)
    product = _events(db, "product")[0]
    payload = json.loads(product.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked", payload_json=json.dumps(payload),
        payload_hash=identity_sync._payload_hash(payload)))
    for event in _events(db):
        if event.entity_type in {"product", "alias", "decision"}:
            if event.entity_uuid == product.entity_uuid or event.entity_type != "product":
                db.delete(event)
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    pushed = {event["entity_type"] for action, payload_ in calls
              if action == "identity_push" for event in payload_["events"]}
    assert "config" not in pushed
    assert "tracking" not in pushed
    assert "relationship" not in pushed
    assert result["accepted"] == 1  # solo altro prodotto confirmed


def test_last_shadow_skipped_snapshot_e_impossibili(db):
    base = {
        "at": "2026-12-16T00:00:00Z", "ok": True, "blocked": False,
        "incomplete": False, "mode": "shadow", "dry_run": True,
        "persisted": False, "error_code": None, "events": 1,
        "events_checked": 1, "batches": 1, "batches_completed": 1,
        "accepted": 1, "duplicate": 0, "conflict": 0, "conflict_opened": 0,
        "rejected": 0, "skipped_limit": 0, "skipped_suspended": 3,
        "skipped_dependency": 0, "skipped_actor_mismatch": 0,
        "skipped_acked_identical": 7, "codes": {"valid_dry_run": 1},
    }
    assert identity_sync._sanitize_last_shadow(base) is not None
    for broken in (
            {**base, "batches": 0, "batches_completed": 0},
            {**base, "codes": {"base_revision_divergent": 1}},
            {**base, "error_code": "gateway_unavailable"},
            {**base, "skipped_limit": 1},
    ):
        assert identity_sync._sanitize_last_shadow(broken) is None


def test_diagnostica_shipping_non_numerico_e_csv_mappe(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = _events(db)
    db.execute(text(
        "UPDATE identity_outbox SET shipping_counter='abc' WHERE id=:id"),
        {"id": events[0].id})
    db.execute(text(
        "UPDATE identity_outbox SET shipping_counter=3.5 WHERE id=:id"),
        {"id": events[1].id})
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["invalid_shipping_counter_events"] >= 2

    broken = json.loads(json.dumps(diag))
    broken["outbox"]["pending_by_entity"] = {"product": "abc", "alias": -3}
    broken["outbox"]["error_codes"] = {"codice_inventato": True, "altro": "3"}
    broken["legacy_invalid"] = {"product_configs": "3"}
    csv = data_quality_csv({
        "summary": {"invoices": 3, "error_code": "x", "product_spend_eur": "abc"},
        "central_identity_sync": broken})
    assert "summary;error_code" not in csv
    # Mappa incoerente: blocco vuoto con nota, mai valori invalidi/zero.
    assert "outbox_pending_by_entity;;;" in csv
    assert "outbox_pending_by_entity;product;abc" not in csv
    # Codici inventati fuori vocabolario: non esportati.
    assert "codice_inventato" not in csv
    assert "legacy_invalid;product_configs;;" in csv


def test_mode_canonico_counter_lungo_codici_recoverable(db):
    _seed(db)
    row = db.get(AppSetting, identity_sync.SYNC_MODE_KEY)
    if row is None:
        db.add(AppSetting(key=identity_sync.SYNC_MODE_KEY, value=" ON "))
    else:
        row.value = " ON "
    counter = db.get(AppSetting, identity_sync.DEVICE_COUNTER_KEY)
    if counter is None:
        db.add(AppSetting(key=identity_sync.DEVICE_COUNTER_KEY,
                          value="123456789012345678901234"))
    else:
        counter.value = "123456789012345678901234"
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["mode"] == "off"
    assert diag["sync_mode_invalid"] is True
    assert diag["counter_setting_invalid"] is True
    assert identity_sync._is_recoverable_code("db_constraintx") is False
    assert identity_sync._is_recoverable_code("db_constraint:99999") is False
    assert identity_sync._is_recoverable_code("db_constraint:23514") is True
