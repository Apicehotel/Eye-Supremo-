"""Regressioni verifica C2 117fbd8: barriera/diagnostica/recoverable/shadow."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

from sqlalchemy import select

from app import identity_sync
from app.data_quality import data_quality_csv
from app.identity_sync import push_identity_sync, set_sync_mode, sync_diagnostics
from app.models import AppSetting, IdentityOutbox
from tests.test_central_identity_sync_c2 import _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import (
    ACTOR, OTHER, _events, _keep, _manual_event, _push_batches, _transport,
)


def test_barrier_earlier_pending_actor_permanente_root_only_sicuro(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    earlier = _manual_event(db, product, counter=900, base_revision=0)
    earlier.entity_type = "decision"
    payload = {"decision_uuid": earlier.entity_uuid, "action": "confirm_same",
               "actor": OTHER, "product_uuid": product.entity_uuid,
               "source_key": "a" * 64, "idempotency_key": "inventata-earlier"}
    earlier.payload_json = json.dumps(payload, sort_keys=True)
    earlier.payload_hash = identity_sync._payload_hash(payload)
    earlier.change_type = "decision"
    # Earlier stessa entità del root: decisione actor diverso, permanente.
    root = _manual_event(db, product, counter=901, base_revision=0,
                         shipping_counter=10, shipping_actor=ACTOR, attempts=1)
    root.entity_type = "decision"
    root_payload = {**payload, "actor": ACTOR, "idempotency_key": "inventata-root"}
    root.payload_json = json.dumps(root_payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(root_payload)
    root.change_type = "decision"
    _keep(db, [earlier, root])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    batches = _push_batches(calls)
    assert result["barrier_escape_root_only"] == 1
    assert [e["event_uuid"] for e in batches[0]] == [root.event_uuid]
    db.refresh(earlier)
    assert earlier.status == "pending"


def test_db_recoverable_backoff_e_cap(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    product.status = "conflict"
    product.attempts = 8
    product.shipping_counter = 50
    product.last_error_code = "db_unique_conflict"
    _keep(db, [product])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict" and _push_batches(calls) == []

    product.attempts = 2
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    db.commit()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    assert product.status == "conflict" and _push_batches(calls) == []


def test_diagnostica_unknown_legacy_last_sanitizzati_csv(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    product.status = "inventato"
    product.entity_type = "inventato"
    for key, value in {
        "product_configs": "{corrotto",
        "product_groups": json.dumps([{"nome": "inventato"}, 42]),
        identity_sync.LAST_PUSH_KEY: json.dumps({
            "at": "2026-12-15T10:00:00Z", "ok": True, "conflict": 1}),
        identity_sync.LAST_SHADOW_KEY: json.dumps({
            "at": "2026-12-15T10:00:00Z", "ok": True, "blocked": True,
            "incomplete": True, "accepted": 1, "duplicate": 0, "conflict": 0,
            "rejected": 0, "events": 1, "events_checked": 1, "batches": 1,
            "batches_completed": 1, "skipped_suspended": 0,
            "skipped_actor_mismatch": 0, "skipped_dependency": 0,
            "skipped_acked_identical": 0, "skipped_limit": 0,
            "conflict_opened": 0, "codes": {"unknown": 0}}),
    }.items():
        row = db.scalar(select(AppSetting).where(AppSetting.key == key))
        if row is None:
            db.add(AppSetting(key=key, value=value))
        else:
            row.value = value
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["unknown_status"] >= 1
    assert diag["legacy_invalid"]["product_configs"] == 1
    assert diag["legacy_invalid"]["product_groups"] == 1
    assert diag["last_push"] is None and diag["last_shadow"] is None
    csv = data_quality_csv({"central_identity_sync": diag})
    assert "legacy_invalid" in csv and "referente_blocked_distinct_products" in csv
    assert "last_shadow_codes" in csv


def test_shadow_rappresentante_alias_overlap_validita():
    product_a, product_b = str(uuid.uuid4()), str(uuid.uuid4())

    def alias(counter, product, valid_from, valid_to):
        return {"event_uuid": str(uuid.uuid4()), "device_counter": counter,
                "entity_type": "alias", "entity_uuid": str(uuid.uuid4()),
                "payload": {"status": "confirmed", "scope": "global",
                            "supplier_key": None, "normalized": "inventato",
                            "product_uuid": product, "valid_from": valid_from,
                            "valid_to": valid_to, "method": "human",
                            "decided_by": ACTOR, "supplier_key_weak": False}}

    envelopes = [
        alias(1, product_a, "2020-01-01", "2020-12-31"),
        alias(2, product_b, "2026-01-01", None),
        alias(3, product_a, "2026-06-01", None),
    ]
    indexes = identity_sync._shadow_indexes(envelopes)
    by_key = {(e["entity_type"], e["entity_uuid"]): e for e in envelopes}
    context = identity_sync._shadow_direct_context(envelopes[2], by_key, indexes)
    assert envelopes[1]["event_uuid"] in {e["event_uuid"] for e in context}
    assert envelopes[0]["event_uuid"] not in {e["event_uuid"] for e in context}


def test_device_v7_non_canonico_e_last_shadow_conflict_non_ok(db):
    db.add(AppSetting(key=identity_sync.DEVICE_ID_KEY,
                      value="00000000-0000-7000-8000-000000000001"))
    db.commit()
    assert identity_sync.get_device_id(db) is None
    record = {"at": "2026-12-16T00:00:00+00:00", "ok": True,
              "blocked": False, "incomplete": False, "mode": "shadow",
              "dry_run": True, "persisted": False, "error_code": None,
              "events": 1, "events_checked": 1, "batches": 1,
              "batches_completed": 1, "accepted": 0, "duplicate": 0,
              "conflict": 1, "rejected": 0, "conflict_opened": 1,
              "skipped_suspended": 0, "skipped_actor_mismatch": 0,
              "skipped_dependency": 0, "skipped_acked_identical": 0,
              "skipped_limit": 0, "codes": {"archive_vs_confirm": 1}}
    assert identity_sync._sanitize_last_shadow(record) is None
