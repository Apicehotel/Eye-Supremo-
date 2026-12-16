"""Regressioni verifica C2 6d372e2: soli dati inventati."""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from app import identity_sync
from app.data_quality import build_data_quality_report, data_quality_csv
from app.identity_sync import (
    _actor, _envelope_invalid_code, _is_known_error_code,
    _local_invalid_code, _pending_referente_products,
    _sanitize_error_code, _shipping_actor, _structural_invalid, _text_ok,
    enqueue_event, push_identity_sync, set_sync_mode, snapshot_events,
    sync_diagnostics,
)
from app.models import (
    IdentityOutbox, IdentitySyncEntityState, Product, ProductAlias,
    ProductMatchDecision, Supplier,
)
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica import _provisional
from tests.test_central_identity_sync_c2_verifica3 import (
    _events, _keep, _manual_event, _transport,
)

ACTOR = "utente-inventato"
MAX_SAFE = 9007199254740991


def _push(db, transport=None, actor=ACTOR):
    transport, calls = transport or _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=actor, transport=transport))
    return result, calls


def _provisional_alias(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier); db.flush()
    product = _provisional(db)
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=product.id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA", normalized="descrizione inventata",
        supplier_code="abc 123", supplier_code_normalized="ABC 123",
        scope="supplier", status="confirmed", confirmed=True, method="human",
        decided_by=ACTOR, version=1)
    db.add(alias); db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product_event = _events(db, "product")[0]
    alias_event = _events(db, "alias")[0]
    _keep(db, [product_event, alias_event])
    return product, alias, product_event, alias_event


def test_actor_canonica_lower_senza_casefold_nfc():
    assert _actor(" ẞ" * 1) == "ß"
    assert _actor("ß" * 60) == "ß" * 60
    assert _actor("ß" * 60) != _actor("s" * 120)
    assert _actor("ß" * 61) == "ß" * 61  # 61 dopo lower, non 122 casefold
    assert _actor("İ" * 60) == "i̇" * 60
    assert _actor("e\u0301-inventato") != _actor("é-inventato")
    assert _actor(" UTENTE-INVENTATO ") == ACTOR
    for bad in ("x" * 121, "ß" * 121, "=admin", "+admin", "-admin",
                "@admin", "|admin", "utente\x00", "utente\u200b",
                "utente\x7f", "", "   "):
        assert _actor(bad) is None, bad
    assert _shipping_actor(type("E", (), {"shipping_actor": "x" * 121})()) is None


def test_root_shipping_actor_121_non_deadlocka_indipendenti(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.payload_hash = "0" * 64
    root.shipping_counter = 10
    root.shipping_actor = "x" * 121
    root.attempts = 1
    _keep(db, [root, independent])
    _result, calls = _push(db)
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None and root.shipping_actor is None
    assert independent.status == "acked"
    assert [e["event_uuid"] for a, p in calls if a == "identity_push"
            for e in p["events"]] == [independent.event_uuid]


def test_set_sync_mode_actor_validata_come_push_senza_troncamento(db):
    with pytest.raises(ValueError, match="actor_too_long"):
        set_sync_mode(db, "on", confirm_primary=True, actor="x" * 121)
    with pytest.raises(ValueError, match="actor_too_long"):
        set_sync_mode(db, "shadow", actor="ß" * 121)
    with pytest.raises(ValueError, match="actor_invalid"):
        set_sync_mode(db, "on", confirm_primary=True, actor="=admin")
    result = set_sync_mode(db, "on", confirm_primary=True, actor="ẞ" * 61)
    assert result["primary_confirmed"] is True
    from app.models import AppSetting
    confirmed_by = db.get(
        AppSetting, identity_sync.PRIMARY_CONFIRMED_BY_KEY).value
    assert confirmed_by == "ß" * 61


def test_snapshot_shadow_actor_canonica_entrambi_lati(db):
    product = _provisional(db)
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), action="confirm_same", actor="ß" * 61,
        source_key="inventata-actor", product_id=product.id,
        idempotency_key="inventata-actor")
    db.add(decision); db.commit()
    snapshot = dict(snapshot_events(db, actor=" " + "ẞ" * 61 + " "))
    assert snapshot["product"]["referenced_by_confirmed"] is True
    assert snapshot["decision"]["actor"] == "ß" * 61

    set_sync_mode(db, "shadow", actor="ẞ" * 61)
    calls = []

    async def transport(action, payload):
        calls.append((action, payload))
        return {"contract_version": "identity-sync-v1", "dry_run": True,
                "persisted": False,
                "results": [{"event_uuid": e["event_uuid"],
                             "status": "accepted", "code": "valid_dry_run"}
                            for e in payload["events"]]}

    result = asyncio.run(push_identity_sync(
        db, actor="ẞ" * 61, transport=transport))
    assert result["skipped_actor_mismatch"] == 0
    envelopes = [e for _a, p in calls for e in p["events"]]
    assert envelopes and all(e["actor"] == "ß" * 61 for e in envelopes)


def test_envelope_actor_counter_base_bound_e_text_gateway(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = _events(db, "alias")[0]
    payload = json.loads(event.payload_json)
    base = {
        "contract_version": "identity-sync-v1",
        "event_uuid": event.event_uuid, "device_id": event.device_id,
        "device_counter": 1, "entity_type": "alias",
        "entity_uuid": event.entity_uuid, "change_type": "upsert",
        "base_revision": 0, "actor": ACTOR,
        "occurred_at": "2026-12-16T00:00:00Z", "payload": payload,
    }
    assert _envelope_invalid_code(event, base) is None
    for patch in ({"actor": "=admin"}, {"actor": "x" * 121},
                  {"actor": "utente\x00"}, {"actor": "UTENTE-INVENTATO"},
                  {"device_counter": MAX_SAFE + 1},
                  {"base_revision": MAX_SAFE + 1}):
        envelope = {**base, **patch}
        assert _envelope_invalid_code(event, envelope) == "invalid_payload_local"
        assert _structural_invalid(event, envelope) is True
    assert not _text_ok("=admin", 120)
    assert _text_ok("utente\u200b", 120)  # Cf testo: gateway ok
    assert not _text_ok("utente\x01", 120)
    payload["decided_by"] = "=admin"
    assert _local_invalid_code("alias", payload) == "invalid_payload_local"


def test_tombstone_state_incoerente_sospeso_e_contato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    event = _events(db, "config")[0]
    payload = json.loads(event.payload_json)
    for key in ("display_name", "manufacturer", "category", "subcategory",
                "pieces_per_pack", "normalization_unit"):
        payload[key] = None
    event.payload_json = json.dumps(payload)
    event.payload_hash = identity_sync._payload_hash(payload)
    local = db.query(Product).filter_by(uuid=product.entity_uuid).one()
    local.identity_state = "provisional"; local.source = None
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=MAX_SAFE + 1, status="acked",
        payload_json=product.payload_json, payload_hash="0" * 64))
    db.commit()
    _keep(db, [event])
    _push(db)
    db.refresh(event)
    assert event.status == "suspended"
    assert event.last_error_code == "dependency_missing_local"
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["acked_state_incoherent"] == 1


def test_enqueue_snapshot_repair_non_esenzione_state_incoerente(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product, alias = _events(db, "product")[0], _events(db, "alias")[0]
    payload = json.loads(product.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked",
        payload_json=json.dumps({**payload, "canonical_name": "Altro inventato"}),
        payload_hash=product.payload_hash))
    _keep(db, [alias])
    # Suppressione enqueue solo ackato coerente: payload identico allo
    # state incoerente viene riaccodato, non soppresso.
    repaired = enqueue_event(db, "product", payload, actor=ACTOR)
    assert repaired is not None and repaired.status == "pending"
    db.commit()
    result, _calls = _push(db)
    db.refresh(alias); db.refresh(repaired)
    assert result["dependency_repaired"] >= 0
    assert repaired.status == "acked" and alias.status == "acked"
    state = db.get(IdentitySyncEntityState, ("product", product.entity_uuid))
    assert state.status == "acked"
    assert identity_sync._coherent_acked_payload(state) is not None


def test_snapshot_tombstone_state_incoerente_marker_sospeso(db):
    _supplier, _product_obj, _other, alias, *_ = _seed(db)
    alias.status = "superseded"
    alias_payload = identity_sync.alias_payload(
        db, alias, status_override="confirmed")
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.uuid, central_revision=2,
        status="conflict", payload_json=json.dumps(alias_payload),
        payload_hash=identity_sync._payload_hash(alias_payload)))
    db.commit()
    snapshot = snapshot_events(db, actor=ACTOR)
    alias_events = [payload for kind, payload in snapshot if kind == "alias"]
    assert alias_events
    assert alias_events[0].get("_suspension_code") == "dependency_missing_local"
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = db.scalar(select(IdentityOutbox).where(
        IdentityOutbox.entity_uuid == alias.uuid))
    assert event.status == "suspended"
    assert event.last_error_code == "dependency_missing_local"
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["acked_state_incoherent"] == 1
    assert outbox["error_codes"]["dependency_missing_local"] >= 1


def test_conflict_preserva_acked_referente_cap_ruota_una_volta(db):
    product_obj, _alias_obj, product, alias = _provisional_alias(db)
    stamp = datetime.now() - timedelta(hours=1)
    alias.status = "acked"; alias.attempts = 1
    alias.shipping_counter = 11; alias.shipping_actor = ACTOR
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid,
        central_revision=1, status="acked", payload_json=alias.payload_json,
        payload_hash=alias.payload_hash, updated_at=stamp))
    newer_payload = json.loads(alias.payload_json)
    newer_payload["description"] = "DESCRIZIONE INVENTATA NUOVA"
    newer_payload["normalized"] = "descrizione inventata nuova"
    newer = _manual_event(db, alias, counter=100, payload=newer_payload,
                          base_revision=1)
    product.status = "conflict"; product.attempts = 8
    product.last_error_code = "referenced_product_not_confirmed"
    product.shipping_counter = 10; product.shipping_actor = ACTOR
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    product.updated_at = stamp - timedelta(hours=1)
    db.commit()
    transport, calls = _transport(
        lambda event: ("conflict", "alias_target_divergent", 42)
        if event["entity_type"] == "alias"
        else ("conflict", "referenced_product_not_confirmed", 43))
    _push(db, (transport, calls))
    db.refresh(product); db.refresh(newer)
    state = db.get(IdentitySyncEntityState, ("alias", alias.entity_uuid))
    assert newer.status == "conflict"
    assert state.status == "acked"
    assert state.payload_json == alias.payload_json
    assert state.payload_hash == alias.payload_hash
    assert state.central_revision == 1
    assert state.last_error_code == "alias_target_divergent"
    assert state.updated_at == stamp
    assert product.status == "conflict" and product.attempts == 8
    assert product.recoverable_evidence_at == stamp
    # Seconda push: evidenza consumata, cap non ruota di nuovo.
    transport2, calls2 = _push_transport()
    _push(db, (transport2, calls2))
    assert not [e for a, p in calls2 if a == "identity_push"
                for e in p["events"]
                if e["entity_uuid"] == product.entity_uuid]
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["recoverable_cap"] == 1
    assert outbox["acked_state_incoherent"] == 0
    assert product_obj.uuid == product.entity_uuid


@pytest.mark.parametrize("blocker", [
    "dead_later_pending", "suspended", "invalid", "attempts",
    "full_suspension", "envelope_base"])
def test_referente_earliest_dipendenza_bloccata(db, blocker):
    product_obj, _alias_obj, product, alias = _provisional_alias(db)
    assert product_obj.uuid in _pending_referente_products(db)
    if blocker == "dead_later_pending":
        product.status = "dead_letter"
        product.last_error_code = "product_name_invalid"
        product.attempts = 1
        db.commit()
        _manual_event(db, product, counter=100, base_revision=0)
    elif blocker == "suspended":
        product.status = "suspended"
        product.last_error_code = "dependency_missing_local"
        db.commit()
    elif blocker == "invalid":
        product.payload_hash = "0" * 64
        db.commit()
    elif blocker == "attempts":
        product.attempts = 1_000_001
        db.commit()
    elif blocker == "full_suspension":
        payload = json.loads(product.payload_json)
        payload["status"] = "merged"
        payload["merged_into_uuid"] = str(uuid.uuid4())
        product.payload_json = json.dumps(payload)
        product.payload_hash = identity_sync._payload_hash(payload)
        product.change_type = "merge"
        db.commit()
    else:
        product.base_revision = MAX_SAFE + 1
        db.commit()
    assert product_obj.uuid not in _pending_referente_products(db)
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    if blocker == "suspended":
        assert outbox["referente_blocked"] == 1
    if blocker == "attempts":
        assert outbox["invalid_payload_events"] >= 1
        assert outbox["recoverable_cap"] == 0


def test_referente_dietro_tombstone_eleggibile_push_due_batch(db):
    product_obj, _alias_obj, product, alias = _provisional_alias(db)
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked",
        payload_json=product.payload_json,
        payload_hash=product.payload_hash))
    tombstone_payload = json.loads(alias.payload_json)
    tombstone_payload["status"] = "superseded"
    alias.device_counter = 100
    alias.base_revision = 2
    db.commit()
    tombstone = _manual_event(
        db, alias, counter=50, payload=tombstone_payload, base_revision=1)
    assert product_obj.uuid in _pending_referente_products(db)
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["referente_blocked"] == 0
    _result, calls = _push(db)
    batches = [p["events"] for a, p in calls if a == "identity_push"]
    assert len(batches) == 2
    assert [e["entity_uuid"] for e in batches[0]] == [alias.entity_uuid]
    assert {e["entity_uuid"] for e in batches[1]} == {
        product.entity_uuid, alias.entity_uuid}
    for event in (product, alias, tombstone):
        db.refresh(event)
        assert event.status == "acked"


def test_dependent_earlier_dead_non_referente_blocked(db):
    product = _provisional(db)
    db.commit()
    result = set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    payload = identity_sync.product_payload(db, product, referenced=True)
    earlier = IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=1,
        entity_type="product", entity_uuid=product.uuid,
        change_type="upsert", base_revision=0, actor=ACTOR,
        payload_json=json.dumps(payload, sort_keys=True),
        payload_hash=identity_sync._payload_hash(payload),
        status="dead_letter", last_error_code="product_name_invalid",
        attempts=1, device_id=result["device_id"])
    db.add(earlier); db.commit()
    _manual_event(db, earlier, counter=100, base_revision=0)
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["referente_blocked"] == 0


def test_vocabolario_forbidden_template_e_csv(db):
    assert _is_known_error_code("dependency_missing_central")
    for code in ("product_category_invalid", "product_subcategory_invalid",
                 "product_brand_invalid", "product_flavor_invalid",
                 "decision_product_uuid_invalid",
                 "decision_related_product_uuid_invalid",
                 "decision_alias_uuid_invalid",
                 "decision_undo_of_uuid_invalid",
                 "forbidden_field:pin", "forbidden_field:source_local"):
        assert _is_known_error_code(code), code
    assert _sanitize_error_code("forbidden_field:pin") == "forbidden_field"
    assert _sanitize_error_code("forbidden_field:source_local") == "forbidden_field"
    assert _sanitize_error_code("product_banana_invalid") == "unknown"

    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    events = _events(db)[:3]
    events[0].status = "dead_letter"
    events[0].last_error_code = "forbidden_field:pin"
    events[1].status = "suspended"
    events[1].last_error_code = "forbidden_field:source_local"
    events[2].status = "dead_letter"
    events[2].last_error_code = "product_category_invalid"
    db.add(IdentitySyncEntityState(
        entity_type="decision", entity_uuid=str(uuid.uuid4()),
        central_revision=1, status="acked", payload_json="{}",
        payload_hash="0" * 64))
    db.commit()
    _keep(db, events)
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["error_codes"]["forbidden_field"] == 2
    assert outbox["error_codes"]["product_category_invalid"] == 1
    assert outbox["acked_state_incoherent"] == 1
    csv_text = data_quality_csv(build_data_quality_report(db))
    assert "outbox_error_codes;forbidden_field;2" in csv_text
    assert "outbox_error_codes;product_category_invalid;1" in csv_text
    assert "outbox_acked_state_incoherent;;1" in csv_text


def test_attempts_oltre_bound_cap_diagnostica(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    cap, huge = _events(db, "product")[:2]
    for event, attempts in ((cap, 8), (huge, 1_000_001)):
        event.status = "conflict"
        event.last_error_code = "referenced_product_missing"
        event.attempts = attempts
    db.commit()
    _keep(db, [cap, huge])
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["recoverable_conflict"] == 2
    assert outbox["recoverable_cap"] == 1
    assert outbox["invalid_payload_events"] >= 1
