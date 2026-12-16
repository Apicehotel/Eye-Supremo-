"""Regressioni verifica C2 afff66a: barrier/recoverable/sticky/diagnostica/shadow.

Soli dati inventati e transport simulato; nessun centrale reale.
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select, update

from app import identity_sync
from app.data_quality import build_data_quality_report, data_quality_csv
from app.identity_sync import enqueue_event, push_identity_sync, set_sync_mode, sync_diagnostics
from app.models import (
    AppSetting, IdentityOutbox, IdentitySyncEntityState, ProductAlias,
    ProductMatchDecision, Supplier,
)
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica import _provisional

ACTOR = "utente-inventato"
OTHER = "altro-inventato"


def _events(db, entity_type=None):
    stmt = select(IdentityOutbox).order_by(IdentityOutbox.device_counter)
    if entity_type:
        stmt = stmt.where(IdentityOutbox.entity_type == entity_type)
    return list(db.scalars(stmt))


def _keep(db, keep):
    keep_ids = {event.id for event in keep}
    for event in _events(db):
        if event.id not in keep_ids:
            db.delete(event)
    db.commit()


def _transport(handler):
    calls = []

    async def transport(action, payload):
        calls.append((action, payload))
        if action == "identity_register_device":
            return {"ok": True, "device_id": payload["device_id"], "primary": True}
        results = []
        for index, event in enumerate(payload["events"], start=1):
            status, code, conflict_id = handler(event)
            result = {"event_uuid": event["event_uuid"], "status": status,
                      "code": code, "extra_fields_ignored": 0}
            if status in {"accepted", "duplicate"}:
                result.update(seq=index, revision=int(event["base_revision"]) + 1)
            if status == "conflict":
                result["conflict_id"] = conflict_id or 42
            results.append(result)
        return {"contract_version": "identity-sync-v1", "dry_run": False,
                "persisted": True, "results": results}

    return transport, calls


def _push_batches(calls):
    return [payload["events"] for action, payload in calls if action == "identity_push"]


def _manual_event(db, source, *, counter, payload=None, **kwargs):
    payload = payload or json.loads(source.payload_json)
    event = IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=counter,
        entity_type=source.entity_type, entity_uuid=source.entity_uuid,
        change_type=source.change_type, base_revision=kwargs.pop("base_revision", 1),
        actor=ACTOR, payload_json=json.dumps(payload, sort_keys=True),
        payload_hash=identity_sync._payload_hash(payload),
        status=kwargs.pop("status", "pending"), attempts=kwargs.pop("attempts", 0),
        device_id=source.device_id, **kwargs)
    db.add(event)
    db.commit()
    return event


def test_barrier_dependency_acked_revision_update_pending_soddisfatta(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid.upper(),
        central_revision=1, status="acked", payload_json=product.payload_json,
        payload_hash=product.payload_hash))
    alias.shipping_counter = 10
    alias.shipping_actor = ACTOR
    alias.attempts = 1
    _keep(db, [product, alias])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = _push_batches(calls)
    assert [event["entity_uuid"] for event in batches[0]] == [alias.entity_uuid]
    assert batches[0][0]["device_counter"] == 10


def test_barrier_dependency_non_acked_pending_pull_closure(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, config = _events(db, "product")[0], _events(db, "config")[0]
    config.shipping_counter = 10
    config.shipping_actor = ACTOR
    config.attempts = 1
    root_uuid = config.event_uuid
    _keep(db, [product, config])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = _push_batches(calls)
    assert result["accepted"] == 2 and len(batches) == 1
    assert {event["entity_uuid"] for event in batches[0]} == {
        product.entity_uuid, config.entity_uuid}
    root = next(event for event in batches[0] if event["entity_uuid"] == config.entity_uuid)
    assert root["event_uuid"] == root_uuid and root["device_counter"] == 10


def test_referente_ruotato_multi_prodotto_closure_completa(db):
    a = _provisional(db, "Provvisorio A inventato 100 g")
    b = _product(db, "Confermato B inventato 100 g")
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="mark_variants", actor=ACTOR,
        source_key="inventata-ruotata", product_id=a.id, related_product_id=b.id,
        idempotency_key="inventata-ruotata")
    db.add(decision)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = {event.entity_uuid: event for event in _events(db)}
    root = events[a.uuid]
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    referente = events[decision.uuid]
    referente.event_uuid = str(uuid.uuid4())  # rotazione recoverable simulata
    referente.shipping_counter = None
    referente.shipping_actor = None
    referente.attempts = 0
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = _push_batches(calls)
    assert result["accepted"] == 3 and len(batches) == 1
    assert {event["entity_uuid"] for event in batches[0]} == {a.uuid, b.uuid, decision.uuid}


def test_barrier_escape_cross_actor_root_only_poi_closure_altro_actor(db):
    a = _provisional(db, "Provvisorio A inventato 100 g")
    b = _provisional(db, "Provvisorio B inventato 100 g")
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="mark_variants", actor=OTHER,
        source_key="inventata-cross", product_id=a.id, related_product_id=b.id,
        idempotency_key="inventata-cross")
    db.add(decision)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=OTHER)
    root = next(event for event in _events(db) if event.entity_uuid == a.uuid)
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    root_uuid = root.event_uuid
    db.commit()

    def conflict(event):
        return "conflict", "referenced_product_not_confirmed", 9

    transport, calls = _transport(conflict)
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = _push_batches(calls)
    assert result["barrier_escape_root_only"] == 1
    assert len(batches) == 1 and len(batches[0]) == 1
    assert batches[0][0]["event_uuid"] == root_uuid
    assert batches[0][0]["device_counter"] == 10
    assert batches[0][0]["actor"] == ACTOR
    db.refresh(root)
    assert root.status == "conflict" and root.conflict_id == 9

    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=OTHER, transport=transport))
    batches = _push_batches(calls)
    assert result["accepted"] == 3 and len(batches) == 1
    assert {event["entity_uuid"] for event in batches[0]} == {a.uuid, b.uuid, decision.uuid}


def test_barrier_escape_non_solo_backoff_e_cap(db, monkeypatch):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier)
    db.flush()
    product = _provisional(db)
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA", normalized="descrizione inventata",
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by=ACTOR, version=1)
    db.add(alias)
    db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, referente = _events(db, "product")[0], _events(db, "alias")[0]
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    referente.shipping_counter = 11
    referente.shipping_actor = ACTOR
    referente.attempts = 1
    referente.next_attempt_at = datetime.now() + timedelta(hours=1)
    db.commit()
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["unknown_outcome_blocked"] == 1
    assert result["barrier_escape_root_only"] == 0
    assert _push_batches(calls) == []

    referente.next_attempt_at = None
    referente.shipping_counter = None
    referente.shipping_actor = None
    referente.attempts = 0
    db.commit()
    monkeypatch.setattr(identity_sync, "MAX_EVENTS", 1)
    transport, calls = _transport(
        lambda event: ("conflict", "referenced_product_not_confirmed", 11))
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert result["skipped_limit"] == 1
    assert result["barrier_escape_root_only"] == 1
    assert [len(batch) for batch in _push_batches(calls)] == [1]


def test_recoverable_newer_spedito_preservato_e_cleanup_newer_acked(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    recoverable = _events(db, "product")[0]
    recoverable.status = "conflict"
    recoverable.conflict_id = 5
    recoverable.attempts = 1
    recoverable.shipping_counter = 50
    recoverable.shipping_actor = ACTOR
    recoverable.last_error_code = "referenced_product_missing"
    payload = json.loads(recoverable.payload_json)
    payload["canonical_name"] = "Prodotto inventato newer"
    payload["normalized_name"] = "prodotto inventato newer"
    newer = _manual_event(
        db, recoverable, counter=900, payload=payload, base_revision=1,
        attempts=1, shipping_counter=99, shipping_actor=ACTOR,
        next_attempt_at=datetime.now() + timedelta(hours=1))
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(recoverable)
    db.refresh(newer)
    assert recoverable.status == "conflict"
    assert newer.base_revision == 1 and newer.shipping_counter == 99
    assert _push_batches(calls) == []

    newer.status = "acked"
    newer.next_attempt_at = None
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert db.get(IdentityOutbox, recoverable.id) is None


def test_recoverable_newer_mai_spedito_rebase_delete_e_newer_conflict(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    recoverable = _events(db, "product")[0]
    recoverable.status = "conflict"
    recoverable.base_revision = 2
    recoverable.attempts = 1
    recoverable.shipping_counter = 50
    recoverable.last_error_code = "referenced_product_missing"
    payload = json.loads(recoverable.payload_json)
    payload["canonical_name"] = "Prodotto inventato newer"
    payload["normalized_name"] = "prodotto inventato newer"
    newer = _manual_event(db, recoverable, counter=900, payload=payload, base_revision=5)
    _keep(db, [recoverable, newer])
    transport, _calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(newer)
    assert db.get(IdentityOutbox, recoverable.id) is None
    assert newer.base_revision == 2 and newer.status == "acked"


def test_recoverable_rotazione_base_con_newer_conflict_senza_mutarlo(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    recoverable = _events(db, "product")[0]
    recoverable.status = "conflict"
    recoverable.base_revision = 0
    recoverable.attempts = 1
    recoverable.shipping_counter = 50
    recoverable.last_error_code = "referenced_product_missing"
    payload = json.loads(recoverable.payload_json)
    payload["canonical_name"] = "Prodotto inventato newer conflict"
    payload["normalized_name"] = "prodotto inventato newer conflict"
    newer = _manual_event(
        db, recoverable, counter=900, payload=payload, base_revision=1,
        status="conflict", attempts=1, shipping_counter=99,
        shipping_actor=ACTOR, conflict_id=8, last_error_code="base_revision_divergent")
    _keep(db, [recoverable, newer])
    transport, _calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(recoverable)
    db.refresh(newer)
    assert recoverable.status == "acked" and recoverable.base_revision == 0
    assert newer.status == "conflict" and newer.base_revision == 1
    assert newer.shipping_counter == 99


def test_outcome_ack_newer_pulisce_recoverable_obsoleto(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    recoverable = _events(db, "product")[0]
    recoverable.status = "conflict"
    recoverable.attempts = 1
    recoverable.shipping_counter = 50
    recoverable.last_error_code = "referenced_product_missing"
    payload = json.loads(recoverable.payload_json)
    payload["canonical_name"] = "Prodotto inventato newer ack"
    payload["normalized_name"] = "prodotto inventato newer ack"
    newer = _manual_event(
        db, recoverable, counter=900, payload=payload, base_revision=1,
        attempts=1, shipping_counter=99, shipping_actor=ACTOR)
    _keep(db, [recoverable, newer])
    transport, _calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(newer)
    assert result["barrier_escape_root_only"] == 1
    assert newer.status == "acked"
    assert db.get(IdentityOutbox, recoverable.id) is None


def test_suspended_sticky_conflict_enqueue_non_cancella(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]

    def handler(event):
        if event["entity_uuid"] == product.entity_uuid:
            return "conflict", "product_unmerge_suspended_until_c4", 77
        return "accepted", "accepted", None

    transport, _calls = _transport(handler)
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "suspended" and product.conflict_id == 77

    payload = json.loads(product.payload_json)
    payload["canonical_name"] = "Prodotto inventato dopo sticky"
    payload["normalized_name"] = "prodotto inventato dopo sticky"
    newer = enqueue_event(db, "product", payload, actor=ACTOR)
    db.commit()
    db.refresh(product)
    assert product.status == "suspended"
    assert newer is not None and newer.id != product.id
    assert newer.base_revision == product.base_revision + 1

    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    pushed = {event["entity_uuid"] for batch in _push_batches(calls) for event in batch}
    db.refresh(product)
    assert product.status == "suspended" and product.conflict_id == 77
    assert newer.event_uuid not in {
        event["event_uuid"] for batch in _push_batches(calls) for event in batch}
    assert product.entity_uuid not in pushed or newer.event_uuid not in {
        event["event_uuid"] for batch in _push_batches(calls) for event in batch}


def test_decision_effect_sticky_senza_decisione_sospesa_locale_e_alias_resurrection(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    config = _events(db, "config")[0]
    config.status = "suspended"
    config.attempts = 1
    config.last_error_code = "decision_effect_suspended_until_c4"
    db.commit()

    def handler(event):
        if event["entity_type"] == "alias":
            return "rejected", "alias_terminal_resurrection_suspended_until_c4", None
        return "accepted", "accepted", None

    transport, calls = _transport(handler)
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(config)
    alias = _events(db, "alias")[0]
    assert config.status == "suspended"
    assert alias.status == "suspended"
    assert config.event_uuid not in {
        event["event_uuid"] for batch in _push_batches(calls) for event in batch}


def test_recoverable_condizionali_solo_quando_condizione_cambia(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    product.status = "conflict"
    product.attempts = 1
    product.shipping_counter = 50
    product.last_error_code = "identity_state_upgrade_without_decision"
    _keep(db, [product])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict" and _push_batches(calls) == []

    alias_state_payload = json.loads(alias.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid, central_revision=1,
        status="acked", payload_json=json.dumps(alias_state_payload),
        payload_hash=identity_sync._payload_hash(alias_state_payload)))
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "acked"


def test_base_revision_unknown_e_terminal_without_base(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    product.status = "conflict"
    product.base_revision = 3
    product.attempts = 1
    product.shipping_counter = 50
    product.last_error_code = "base_revision_unknown"
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked", payload_json=product.payload_json,
        payload_hash=product.payload_hash))
    _keep(db, [product])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict" and _push_batches(calls) == []
    state = db.scalar(select(IdentitySyncEntityState).where(
        IdentitySyncEntityState.entity_type == "product"))
    state.central_revision = 3
    state.updated_at = datetime.now()
    product.updated_at = datetime.now() - timedelta(hours=1)
    product.next_attempt_at = None
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "acked" and product.base_revision == 3

    alias = _manual_event(
        db, alias, counter=900, base_revision=0, status="conflict", attempts=1,
        shipping_counter=60, shipping_actor=ACTOR,
        last_error_code="terminal_without_base")
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(alias)
    assert alias.status == "conflict"
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid,
        central_revision=2, status="acked", payload_json=alias.payload_json,
        payload_hash=alias.payload_hash))
    alias.updated_at = datetime.now() - timedelta(hours=1)
    alias.next_attempt_at = None
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(alias)
    assert alias.status == "acked" and alias.base_revision == 2


def test_archive_vs_confirm_e_db_device_counter_recoverable(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    payload = json.loads(product.payload_json)
    payload["status"] = "archived"
    product.payload_json = json.dumps(payload, sort_keys=True)
    product.payload_hash = identity_sync._payload_hash(payload)
    product.change_type = "archive"
    product.status = "conflict"
    product.attempts = 1
    product.shipping_counter = 50
    product.last_error_code = "archive_vs_confirm"
    _keep(db, [product, alias])
    transport, calls = _push_transport()
    # Semantica pre-C4 a370a6e: archive causale con referente è chiusura
    # terminale, referente resta evidenza storica.
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "acked"


def test_db_unique_device_counter_reused_e_db_constraint_backoff(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    products = _events(db, "product")
    old_uuids = {event.id: event.event_uuid for event in products}

    def handler(event):
        if event["entity_uuid"] == products[0].entity_uuid:
            return "rejected", "db_unique_conflict", None
        if event["entity_uuid"] == products[1].entity_uuid:
            return "rejected", "device_counter_reused", None
        return "accepted", "accepted", None

    now = datetime(2026, 12, 16, 1, 0)
    transport, _calls = _transport(handler)
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport, now=now))
    for event in products:
        db.refresh(event)
        assert event.status == "pending"
        assert event.shipping_counter is None and event.shipping_actor is None
        assert event.event_uuid != old_uuids[event.id]
        assert event.next_attempt_at > now

    product = products[0]
    product.status = "conflict"
    product.attempts = 2
    product.shipping_counter = 70
    product.shipping_actor = ACTOR
    product.last_error_code = "db_constraint:23514"
    product.next_attempt_at = None
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport, now=now))
    db.refresh(product)
    assert product.status == "pending" and product.next_attempt_at > now
    assert product.event_uuid not in {
        event["event_uuid"] for batch in _push_batches(calls) for event in batch}


def test_uuid_uppercase_invalido_sospende_e_solleva_barriera(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    products = _events(db, "product")
    root, independent = products[0], products[1]
    root.entity_uuid = root.entity_uuid.upper()
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])
    def handler(event):
        if event["entity_uuid"] != event["entity_uuid"].lower():
            return "rejected", "entity_uuid_invalid", None
        return "accepted", "accepted", None
    transport, calls = _transport(handler)
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert independent.status == "acked", ({k: result.get(k) for k in ("accepted","rejected","batches","error_code","barrier_escape_root_only","unknown_outcome_blocked")}, [a for a,_ in calls], root.status, root.last_error_code, root.shipping_counter)
    assert result["accepted"] == 1 and _push_batches(calls)


def test_coalescing_reassign_solo_mai_spedito_non_assegnato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    payload = json.loads(product.payload_json)
    product.shipping_counter = 10
    product.shipping_actor = OTHER
    product.device_id = str(uuid.uuid4())
    original_device = product.device_id
    db.commit()
    same = enqueue_event(db, "product", payload, actor=ACTOR)
    assert same.id == product.id
    assert same.device_id == original_device and same.shipping_actor == OTHER

    changed = dict(payload)
    changed["canonical_name"] = "Prodotto inventato coalescing"
    changed["normalized_name"] = "prodotto inventato coalescing"
    newer = enqueue_event(db, "product", changed, actor=ACTOR)
    db.commit()
    db.refresh(product)
    assert newer.id != product.id
    assert json.loads(product.payload_json)["canonical_name"] == payload["canonical_name"]
    assert product.shipping_counter == 10 and product.shipping_actor == OTHER


def test_diagnostica_crash_sanitizza_e_referente_distinto(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    payload = json.loads(product.payload_json)
    payload["identity_state"] = "provisional"
    payload["referenced_by_confirmed"] = True
    payload["product_uuid"] = str(uuid.uuid4())
    for counter in (900, 901):
        duplicate = _manual_event(
            db, product, counter=counter, payload=payload, base_revision=0)
        duplicate.entity_uuid = payload["product_uuid"]
        db.commit()
    invalid_payloads = ["[]", '"testo"', json.dumps({"product_uuid": str(uuid.uuid4())})]
    for index, raw in enumerate(invalid_payloads):
        db.add(IdentityOutbox(
            event_uuid=str(uuid.uuid4()), device_counter=910 + index,
            entity_type="product" if index < 2 else "inventato",
            entity_uuid=str(uuid.uuid4()), change_type="upsert", base_revision=0,
            actor=ACTOR, payload_json=raw, payload_hash="a" * 64,
            status="pending", attempts=0))
    db.add(IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=920, entity_type="config",
        entity_uuid=product.entity_uuid, change_type="upsert", base_revision=0,
        actor=ACTOR, payload_json=json.dumps(
            {"product_uuid": product.entity_uuid, "display_name": "Inventato"}),
        payload_hash="b" * 64, status="pushing", attempts=1,
        created_at=datetime(2026, 12, 15, 10, 0)))
    db.add(IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=921, entity_type="alias",
        entity_uuid=str(uuid.uuid4()), change_type="upsert", base_revision=0,
        actor=ACTOR, payload_json="{}", payload_hash="c" * 64,
        status="conflict", attempts=1, last_error_code="CODICE INVENTATO!"))
    # Decisione ackata non confermante non soddisfa il referente.
    db.add(IdentitySyncEntityState(
        entity_type="decision", entity_uuid=str(uuid.uuid4()), central_revision=1,
        status="acked", payload_json=json.dumps({
            "action": "archive", "product_uuid": product.entity_uuid})))
    for key, value in (
            ("central_identity_primary_device_id", "non-un-uuid"),
            ("central_identity_central_primary_verified_at", "ieri inventato"),
            ("central_identity_last_push", json.dumps({
                "at": "2026-12-16T00:00:00Z", "ok": False,
                "code": "CODICE INVENTATO!", "accepted": -1, "rejected": "x"})),
            ("central_identity_last_shadow", '{"at":"ieri"}')):
        row = db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    verified_device = db.get(AppSetting, "central_identity_central_primary_verified_device")
    device_id = sync_diagnostics(db)["central_identity_sync"]["device_id"]
    if verified_device is None:
        db.add(AppSetting(
            key="central_identity_central_primary_verified_device", value=device_id))
    else:
        verified_device.value = device_id
    db.commit()

    diag = sync_diagnostics(db)["central_identity_sync"]
    outbox = diag["outbox"]
    assert diag["primary_device_id"] is None
    assert diag["central_primary_verified_at"] is None
    assert diag["last_push"] is None  # code+conteggi incoerenti: missing dichiarato
    assert diag["last_shadow"] is None
    assert outbox["invalid_payload_events"] >= 4
    assert outbox["invalid_payload_events_basis"]
    assert outbox["referente_blocked"] == 1
    assert "actor/device/backoff e cap candidati push/shadow" in outbox["referente_blocked_basis"]
    assert outbox["oldest_pushing_at"] is not None
    assert sum(outbox["pending_by_entity"].values()) == outbox["pending"]
    assert outbox["pending_by_entity"]["unknown"] >= 1
    assert sum(outbox["error_codes"].values()) == (
        outbox["conflict"] + outbox["dead_letter"] + outbox["suspended"])
    assert outbox["error_codes"]["unknown"] >= 1


def test_csv_shape_missing_non_zero_e_formula_cf_bidi_nul(db):
    assert data_quality_csv({})
    csv_text = data_quality_csv({
        "definitions": {"inventata": "\u202e\u200b\x00=2+2"},
        "summary": "non-dict",
        "central_identity_sync": {
            "outbox": "non-dict", "legacy_unresolved": [],
            "last_push": [], "last_shadow": "non-dict"},
        "invoices": [], "coverage": "non-dict", "alerts": None,
        "suspected_duplicates": [],
    })
    assert "\x00" not in csv_text and "\u202e" not in csv_text
    assert "'=2+2" in csv_text
    lines = csv_text.splitlines()
    for metric in ("outbox_pending_by_entity", "outbox_error_codes",
                   "last_push_at", "last_shadow_at"):
        line = next(item for item in lines
                    if item.startswith(f"central_identity_sync;{metric};"))
        assert line.split(";")[3] == "", line


def test_shadow_success_partial_crash_last_shadow_diagnostica_csv(db, monkeypatch):
    _seed(db)
    set_sync_mode(db, "shadow", actor=ACTOR)

    async def accept(action, payload):
        return {"contract_version": "identity-sync-v1", "dry_run": True,
                "persisted": False, "results": [
                    {"event_uuid": event["event_uuid"], "status": "accepted",
                     "code": "valid_dry_run", "extra_fields_ignored": 0}
                    for event in payload["events"]]}

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=accept))
    assert result["events_checked"] == result["events"] == 7
    assert result["batches_completed"] == result["batches"] >= 1
    assert result["incomplete"] is False
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["last_shadow"]["ok"] is True
    assert diag["last_shadow"]["events_checked"] == 7
    csv_text = data_quality_csv(build_data_quality_report(db))
    assert "last_shadow_events_checked" in csv_text
    assert "last_shadow_batches_completed" in csv_text

    monkeypatch.setattr(identity_sync, "MAX_EVENTS", 2)
    calls = 0

    async def fail_second(action, payload):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("gateway_unavailable")
        return await accept(action, payload)

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=fail_second))
    assert result["blocked"] is True and result["incomplete"] is True
    assert result["batches_completed"] == 1
    assert 0 < result["events_checked"] < result["events"]
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["last_shadow"]["incomplete"] is True
    assert diag["last_shadow"]["batches_completed"] == 1

    def crash(_db, _actor):
        raise RuntimeError("boom inventato")

    monkeypatch.setattr(identity_sync, "_shadow_envelopes", crash)
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=accept))
    assert result["blocked"] is True and result["incomplete"] is True
    assert result["events_checked"] == 0 and result["batches_completed"] == 0
    assert result["error_code"] == "shadow_envelopes_failed"
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["last_shadow"]["error_code"] == "shadow_envelopes_failed"


def test_shadow_skipped_limit_incomplete(db, monkeypatch):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier)
    db.flush()
    product = _provisional(db)
    db.add(ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA", normalized="descrizione inventata",
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by=ACTOR, version=1))
    db.commit()
    set_sync_mode(db, "shadow", actor=ACTOR)
    monkeypatch.setattr(identity_sync, "MAX_EVENTS", 1)

    async def accept(action, payload):
        return {"contract_version": "identity-sync-v1", "dry_run": True,
                "persisted": False, "results": [
                    {"event_uuid": event["event_uuid"], "status": "accepted",
                     "code": "valid_dry_run", "extra_fields_ignored": 0}
                    for event in payload["events"]]}

    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=accept))
    assert result["skipped_limit"] > 0
    assert result["incomplete"] is True
    assert result["events_checked"] < result["events"]
