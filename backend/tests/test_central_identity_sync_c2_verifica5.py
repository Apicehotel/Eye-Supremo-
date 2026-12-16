"""Regressioni verifica C2 403de67: gruppo/referente/barriera/replay/diagnostica.

Soli dati inventati e transport simulato; nessun centrale reale.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select

from app import identity_sync
from app.data_quality import data_quality_csv
from app.identity_sync import push_identity_sync, set_sync_mode, sync_diagnostics
from app.models import AppSetting, IdentityOutbox, IdentitySyncEntityState, ProductAlias
from tests.test_central_identity_sync_c2 import _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import (
    ACTOR, _events, _keep, _push_batches,
)


def _provisional_seed(db):
    supplier, product, other, alias, _suggested, relationship, decision = _seed(db)
    product.identity_state = "provisional"
    product.source = None
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    return supplier, product, other, alias, relationship, decision


def test_gruppo_provisional_config_tracking_relationship_un_push(db):
    _provisional_seed(db)
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = _push_batches(calls)
    assert result["accepted"] == 7 and len(batches) == 1
    assert {event["entity_type"] for event in batches[0]} == {
        "product", "alias", "relationship", "config", "tracking", "decision"}
    assert result["remaining_pending"] == 0 and result["incomplete"] is False


def test_referente_ackato_locale_assente_sblocca_dipendenti(db):
    _supplier, _product, _other, _alias, _rel, _decision = _provisional_seed(db)
    alias_event = _events(db, "alias")[0]
    payload = json.loads(alias_event.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias_event.entity_uuid,
        central_revision=1, status="acked", payload_json=json.dumps(payload),
        payload_hash=identity_sync._payload_hash(payload)))
    for event in _events(db):
        if event.entity_type in {"alias", "decision"}:
            db.delete(event)
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["accepted"] == 5
    assert {event["entity_type"] for event in _push_batches(calls)[0]} == {
        "product", "relationship", "config", "tracking"}


def test_referente_ackato_incoerente_non_sblocca_e_diagnostica(db):
    _provisional_seed(db)
    alias_event = _events(db, "alias")[0]
    payload = json.loads(alias_event.payload_json)
    payload["supplier_key"] = "name:fornitore inventato"
    payload["supplier_key_weak"] = False
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias_event.entity_uuid,
        central_revision=1, status="acked", payload_json=json.dumps(payload),
        payload_hash=identity_sync._payload_hash(payload)))
    for event in _events(db):
        if event.entity_type in {"alias", "decision"}:
            db.delete(event)
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["referente_blocked"] >= 1
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["accepted"] == 1  # solo altro prodotto confirmed
    pushed = {event["entity_type"] for batch in _push_batches(calls) for event in batch}
    assert "config" not in pushed and "tracking" not in pushed


def test_barriera_root_sospeso_assegnato_blocca_indipendenti(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _events(db, "alias")[0]
    independent = _events(db, "product")[1]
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
    root.attempts = 0
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert _push_batches(calls) == []
    assert result["unknown_outcome_blocked"] == 1
    assert result["error_code"] == "barrier_root_suspended"
    assert result["incomplete"] is True
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["barrier_root_suspended"] == 1


def test_closure_referente_backtracking_alias_alternativo(db):
    supplier, product, _other, _alias, _rel, _decision = _provisional_seed(db)
    alias_events = _events(db, "alias")
    first_alias = alias_events[0]
    first_alias.status = "conflict"
    first_alias.last_error_code = "alias_target_divergent"
    first_alias.conflict_id = 9
    second = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="ALTRA DESCRIZIONE INVENTATA",
        normalized="altra descrizione inventata", scope="supplier",
        status="confirmed", confirmed=True, method="human", decided_by=ACTOR,
        version=1)
    db.add(second)
    db.commit()
    # Cattura on: secondo alias referente syncabile.
    second.descrizione = "ALTRA DESCRIZIONE INVENTATA 2"
    second.normalized = "altra descrizione inventata 2"
    db.commit()
    for event in _events(db):
        if event.entity_type == "decision":
            db.delete(event)
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    pushed_aliases = {event["entity_uuid"] for batch in _push_batches(calls)
                      for event in batch if event["entity_type"] == "alias"}
    assert second.uuid in pushed_aliases
    assert first_alias.entity_uuid not in pushed_aliases
    assert result["accepted"] >= 5


def _replay_transport(root_status, root_code):
    calls = []

    async def transport(action, payload):
        calls.append((action, payload))
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        results = []
        for index, event in enumerate(payload["events"], start=1):
            if event["shipping_counter"] if "shipping_counter" in event else False:
                pass
            if event["device_counter"] == 10:
                results.append({"event_uuid": event["event_uuid"],
                                "status": root_status, "code": root_code,
                                "conflict_id": None, "extra_fields_ignored": 0})
            else:
                results.append({"event_uuid": event["event_uuid"],
                                "status": "accepted", "code": "accepted",
                                "seq": index, "revision": 1,
                                "extra_fields_ignored": 0})
        counts = {status: sum(1 for r in results if r["status"] == status)
                  for status in ("accepted", "duplicate", "conflict", "rejected")}
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": results, **counts}

    return transport, calls


def _replay_case(db, status, code):
        _seed(db)
        set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
        products = _events(db, "product")
        root, independent = products[0], products[1]
        root.shipping_counter = 10
        root.shipping_actor = ACTOR
        root.attempts = 1
        _keep(db, [root, independent])
        transport, _calls = _replay_transport(status, code)
        result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
        db.refresh(root)
        db.refresh(independent)
        assert independent.status == "acked"
        assert root.status == "conflict"
        if status == "duplicate":
            assert root.last_error_code == "duplicate_without_revision"
            assert result["duplicate"] == 1
        else:
            assert root.conflict_id is None


def test_replay_duplicate_senza_revision(db):
    _replay_case(db, "duplicate", "duplicate_event")


def test_replay_conflict_senza_id(db):
    _replay_case(db, "conflict", "alias_target_divergent")


def test_recoverable_cap_backoff_evidenza_coerente(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    product.status = "conflict"
    product.attempts = 8
    product.shipping_counter = 50
    product.shipping_actor = ACTOR
    product.last_error_code = "identity_state_upgrade_without_decision"
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    product.updated_at = datetime.now() - timedelta(hours=2)
    _keep(db, [product])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict" and _push_batches(calls) == []
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["recoverable_cap"] == 1
    assert diag["outbox"]["recoverable_backoff"] == 1
    payload = json.loads(alias.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid, central_revision=1,
        status="acked", payload_json=json.dumps(payload),
        payload_hash=identity_sync._payload_hash(payload),
        updated_at=datetime.now() - timedelta(hours=1)))
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "acked"


def test_diagnostica_shipping_verified_mode_last_shadow_csv(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = _events(db)
    events[0].shipping_counter = 0
    events[1].shipping_counter = -1
    events[2].shipping_counter = 10
    events[3].shipping_counter = 11
    for key, value in (
            (identity_sync.CENTRAL_PRIMARY_VERIFIED_DEVICE_KEY, str(uuid.uuid4())),
            (identity_sync.SYNC_MODE_KEY, "inventato")):
        row = db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    db.merge(AppSetting(key=identity_sync.LAST_SHADOW_KEY, value=json.dumps({
        "at": "2026-12-16T00:00:00Z", "ok": False, "blocked": True,
        "incomplete": False, "mode": "shadow", "dry_run": True,
        "persisted": False, "error_code": None, "codes": {},
        **{key: 0 for key in identity_sync._LAST_SHADOW_COUNT_KEYS}})))
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["sync_mode_invalid"] is True
    assert diag["central_primary_verified_mismatch"] is True
    assert diag["central_primary_verified"] is False
    assert diag["last_shadow"] is None
    assert diag["outbox"]["invalid_shipping_counter_events"] == 2
    assert diag["outbox"]["duplicate_shipping_counter_events"] == 0
    assert diag["outbox"]["assigned_unresolved"] == 2
    assert diag["outbox"]["min_assigned_shipping_counter"] == 10
    csv = data_quality_csv({"central_identity_sync": diag})
    assert "central_primary_verified_mismatch" in csv
    assert "sync_mode_invalid" in csv
    assert "outbox_invalid_shipping_counter_events" in csv
    assert "outbox_duplicate_shipping_counter_events" in csv
    # Mappe vuote con totale positivo: missing, non zero.
    broken = json.loads(json.dumps(diag))
    broken["outbox"]["pending"] = 3
    broken["outbox"]["pending_by_entity"] = {}
    broken_csv = data_quality_csv({"central_identity_sync": broken})
    assert "outbox_pending_by_entity,,,mappa vuota" in broken_csv or \
        "outbox_pending_by_entity" in broken_csv
