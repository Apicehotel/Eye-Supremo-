"""Regressioni verifica indipendente 8de7ab3 (soli dati inventati)."""
import asyncio
import copy
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

from app.identity_sync import (
    _payload_hash, push_identity_sync, set_sync_mode, sync_diagnostics,
)
from app.models import (
    IdentityOutbox, IdentitySyncEntityState, Product, ProductAlias,
    ProductMatchDecision, Supplier,
)
from tests.test_central_identity_sync_c2 import _product, _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import _events, _keep, _transport

ACTOR = "utente-inventato"


def _event(db, entity_type, entity_uuid=None):
    events = _events(db, entity_type)
    if entity_uuid is not None:
        events = [e for e in events if e.entity_uuid == entity_uuid]
    assert events, (entity_type, entity_uuid)
    return events[0]


def _push(db, transport=None, actor=ACTOR):
    transport, calls = transport or _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=actor, transport=transport))
    return result, calls


@pytest.mark.parametrize("shipping_actor", [" ", "UTENTE-INVENTATO",
                                            " utente-inventato "])
def test_root_shipping_actor_normalizzato_non_deadlock(db, shipping_actor):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _event(db, "product")
    independent = _events(db, "product")[1]
    root.payload_hash = "0" * 64
    root.shipping_counter = 10
    root.shipping_actor = shipping_actor
    root.attempts = 1
    _keep(db, [root, independent])
    result, calls = _push(db)
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None and root.shipping_actor is None
    assert independent.status == "acked"
    assert not result["barrier_escape_root_only"]
    assert [e["event_uuid"] for a, p in calls if a == "identity_push"
            for e in p["events"]] == [independent.event_uuid]


def test_root_shipping_altro_actor_normalizzato_resta_barriera(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _event(db, "product")
    independent = _events(db, "product")[1]
    root.payload_hash = "0" * 64
    root.shipping_counter = 10
    root.shipping_actor = " ALTRO-INVENTATO "
    root.attempts = 1
    _keep(db, [root, independent])
    result, calls = _push(db)
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended" and root.shipping_counter == 10
    assert root.shipping_actor == "altro-inventato"
    assert independent.status == "pending"
    assert result["error_code"] == "barrier_root_actor_mismatch"
    assert not [c for c in calls if c[0] == "identity_push"]
    # L'owner, anche con actor non normalizzato in input, chiude il root.
    _result, _calls = _push(db, actor=" ALTRO-INVENTATO ")
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended" and root.shipping_counter is None
    assert independent.status == "acked"


def _decision_referente(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato Srl",
                        partita_iva="01234567897")
    db.add(supplier); db.flush()
    first = _product(db, "Prodotto inventato A 100 g")
    first.identity_state = "provisional"; first.source = None
    second = _product(db, "Prodotto inventato B 100 g")
    second.identity_state = "provisional"; second.source = None
    alias = ProductAlias(
        uuid=str(uuid.uuid4()), product_id=first.id, supplier_id=supplier.id,
        descrizione="DESCRIZIONE INVENTATA A",
        normalized="descrizione inventata a", scope="supplier",
        status="confirmed", confirmed=True, method="human",
        decided_by=ACTOR, version=1)
    db.add(alias); db.flush()
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()), alias_id=alias.id, product_id=first.id,
        related_product_id=second.id, action="mark_variants", actor=ACTOR,
        source_key="supplier:999|name:descrizione inventata a",
        before_json='{"status":"suggested"}',
        after_json='{"status":"confirmed","method":"human"}',
        idempotency_key="decisione-inventata-verifica9")
    db.add(decision); db.commit()
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _event(db, "product", first.uuid)
    related = _event(db, "product", second.uuid)
    alias_event = _event(db, "alias")
    decision_event = _event(db, "decision")
    product.status = "conflict"
    product.last_error_code = "archive_vs_confirm"
    product.attempts = 1
    product.shipping_counter = 10
    product.shipping_actor = ACTOR
    product.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    # Alias rifiutato già ackato: soddisfa la dipendenza decision ma non
    # è referente; l'unico referente pending è la decision.
    alias_payload = json.loads(alias_event.payload_json)
    alias_payload["status"] = "rejected"
    alias_event.payload_json = json.dumps(alias_payload)
    alias_event.payload_hash = _payload_hash(alias_payload)
    alias_event.status = "acked"; alias_event.attempts = 1
    alias_event.shipping_counter = 12; alias_event.shipping_actor = ACTOR
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias_event.entity_uuid,
        central_revision=1, status="acked",
        payload_json=alias_event.payload_json,
        payload_hash=alias_event.payload_hash))
    db.commit()
    return first, second, product, related, alias_event, decision_event


@pytest.mark.parametrize("blocker", ["related_dead", "related_backoff",
                                     "alias_dead", "alias_backoff"])
def test_decision_referente_dipendenza_ineleggibile_non_bypassa(db, blocker):
    _first, _second, product, related, alias_event, decision = _decision_referente(db)
    if blocker == "related_dead":
        related.status = "dead_letter"; related.last_error_code = "product_name_invalid"
        related.attempts = 1
    elif blocker == "related_backoff":
        related.attempts = 1; related.shipping_counter = 11
        related.shipping_actor = ACTOR
        related.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    elif blocker == "alias_dead":
        state = db.get(IdentitySyncEntityState,
                       ("alias", alias_event.entity_uuid))
        db.delete(state)
        alias_event.status = "dead_letter"
        alias_event.last_error_code = "alias_description_invalid"
        alias_event.attempts = 1
    else:
        state = db.get(IdentitySyncEntityState,
                       ("alias", alias_event.entity_uuid))
        db.delete(state)
        alias_event.status = "pending"
        alias_event.attempts = 1; alias_event.shipping_counter = 11
        alias_event.shipping_actor = ACTOR
        alias_event.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    _keep(db, [product, related, alias_event, decision])
    result, calls = _push(db)
    db.refresh(product)
    assert product.status == "conflict" and product.attempts == 1
    assert not [e for a, p in calls if a == "identity_push"
                for e in p["events"] if e["entity_uuid"] == product.entity_uuid]
    assert result["accepted"] == 0


def test_decision_referente_dipendenze_eleggibili_chiude(db):
    _first, _second, product, related, alias_event, decision = _decision_referente(db)
    _keep(db, [product, related, alias_event, decision])
    result, _calls = _push(db)
    for event in (product, related, alias_event, decision):
        db.refresh(event)
        assert event.status == "acked"
    assert result["accepted"] == 3


def test_cap_evidenza_timestamp_uguale_sblocca_una_volta(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _event(db, "product")
    alias = _event(db, "alias")
    alias.status = "acked"; alias.attempts = 1
    alias.shipping_counter = 11; alias.shipping_actor = ACTOR
    product.status = "conflict"; product.attempts = 8
    product.last_error_code = "referenced_product_not_confirmed"
    product.shipping_counter = 10; product.shipping_actor = ACTOR
    product.next_attempt_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1)
    _keep(db, [product, alias])
    stamp = product.updated_at
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias.entity_uuid,
        central_revision=1, status="acked", payload_json=alias.payload_json,
        payload_hash=alias.payload_hash, updated_at=stamp))
    db.commit()
    db.execute(text("UPDATE identity_sync_entity_state SET updated_at=:s "
                    "WHERE entity_type='alias' AND entity_uuid=:u"),
               {"s": stamp, "u": alias.entity_uuid})
    db.execute(text("UPDATE identity_outbox SET updated_at=:s "
                    "WHERE event_uuid=:u"),
               {"s": stamp, "u": product.event_uuid})
    db.commit(); db.expire_all()
    product = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == product.event_uuid))
    # Gateway ancora in conflitto: ruota una volta e consuma l'evidenza.
    transport, calls = _transport(
        lambda event: ("conflict", "referenced_product_not_confirmed", 42))
    result, calls = _push(db, (transport, calls))
    db.refresh(product)
    assert product.status == "conflict" and product.attempts == 8
    assert product.recoverable_evidence_at == stamp
    result, calls = _push(db)
    db.refresh(product)
    assert product.status == "conflict" and product.attempts == 8
    assert sync_diagnostics(db)["central_identity_sync"]["outbox"]["recoverable_cap"] == 1
    assert not [c for c in calls if c[0] == "identity_push"]


@pytest.mark.parametrize("entity_type", ["config", "tracking"])
def test_tombstone_config_tracking_senza_referente(db, entity_type):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _event(db, "product")
    event = _event(db, entity_type)
    payload = json.loads(event.payload_json)
    if entity_type == "config":
        for key in ("display_name", "manufacturer", "category", "subcategory",
                    "pieces_per_pack", "normalization_unit"):
            payload[key] = None
    else:
        payload["enabled"] = False
    event.payload_json = json.dumps(payload); event.payload_hash = _payload_hash(payload)
    _keep(db, [event])
    provisional = json.loads(product.payload_json)
    provisional["identity_state"] = "provisional"
    provisional["referenced_by_confirmed"] = True
    provisional["source"] = None
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked", payload_json=json.dumps(provisional),
        payload_hash=_payload_hash(provisional)))
    db.commit()
    assert sync_diagnostics(db)["central_identity_sync"]["outbox"]["referente_blocked"] == 0
    _push(db)
    db.refresh(event)
    assert event.status == "acked"


@pytest.mark.parametrize("column", ["created_at", "updated_at",
                                    "next_attempt_at", "acked_at",
                                    "recoverable_evidence_at"])
def test_timestamp_raw_corrotto_non_crasha(db, column):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _event(db, "product")
    independent = _events(db, "product")[1]
    if column == "acked_at":
        root.status = "acked"; root.attempts = 1
    if column == "recoverable_evidence_at":
        root.status = "conflict"; root.attempts = 8
        root.last_error_code = "referenced_product_not_confirmed"
        root.shipping_counter = 10; root.shipping_actor = ACTOR
    _keep(db, [root, independent])
    db.execute(text(f"UPDATE identity_outbox SET {column}='corrotto' "
                    "WHERE event_uuid=:u"), {"u": root.event_uuid})
    db.commit(); db.expire_all()
    result, _calls = _push(db)
    independent = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == independent.event_uuid))
    root = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == root.event_uuid))
    assert independent.status == "acked"
    assert result["mode"] == "on"
    if column == "next_attempt_at":
        assert root.status == "pending" and root.next_attempt_at is not None
    elif column == "recoverable_evidence_at":
        assert root.status == "conflict" and root.attempts == 8
    elif column == "acked_at":
        assert root.status == "acked" and root.acked_at is None
    else:
        assert root.status == "acked"


def test_attempts_raw_corrotto_conflict_non_crasha(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _event(db, "product")
    independent = _events(db, "product")[1]
    root.status = "conflict"; root.attempts = 8
    root.last_error_code = "referenced_product_not_confirmed"
    root.shipping_counter = 10; root.shipping_actor = ACTOR
    _keep(db, [root, independent])
    db.execute(text("UPDATE identity_outbox SET attempts='abc' "
                    "WHERE event_uuid=:u"), {"u": root.event_uuid})
    db.commit(); db.expire_all()
    _push(db)
    root = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == root.event_uuid))
    independent = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == independent.event_uuid))
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None
    assert independent.status == "acked"


def test_created_corrotto_tentato_chiuso_dichiarato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _event(db, "product")
    independent = _events(db, "product")[1]
    root.attempts = 1; root.shipping_counter = 10; root.shipping_actor = ACTOR
    _keep(db, [root, independent])
    db.execute(text("UPDATE identity_outbox SET created_at='corrotto' "
                    "WHERE event_uuid=:u"), {"u": root.event_uuid})
    db.commit(); db.expire_all()
    _push(db)
    root = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == root.event_uuid))
    independent = db.scalar(select(IdentityOutbox).where(IdentityOutbox.event_uuid == independent.event_uuid))
    assert root.status == "suspended" and root.shipping_counter is None
    assert independent.status == "acked"


@pytest.mark.parametrize("mutation", ["ref_inventata", "entity_mismatch"])
def test_diagnostica_referente_ref_invalide_non_sovraconta(db, mutation):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    config = _event(db, "config")
    payload = json.loads(config.payload_json)
    if mutation == "ref_inventata":
        payload["product_uuid"] = "non-uuid-inventato"
        config.entity_uuid = payload["product_uuid"]
    else:
        config.entity_uuid = str(uuid.uuid4())
    config.payload_json = json.dumps(payload); config.payload_hash = _payload_hash(payload)
    _keep(db, [config])
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["referente_blocked"] == 0
    assert outbox["invalid_payload_events"] == 1


def test_too_large_strutturale_mai_tentato_dead_letter(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root = _event(db, "product")
    independent = _events(db, "product")[1]
    payload = json.loads(root.payload_json)
    payload["name"] = "x" * 9000
    root.payload_json = json.dumps(payload); root.payload_hash = "0" * 64
    _keep(db, [root, independent])
    _push(db)
    db.refresh(root); db.refresh(independent)
    assert root.status == "dead_letter"
    assert root.last_error_code == "event_too_large"
    assert independent.status == "acked"


@pytest.mark.parametrize("code", ["invalid", "config_invalid_extra"])
def test_conflict_invalid_segmentato_dead_letter(db, code):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = _event(db, "config")
    _keep(db, [event])

    transport, calls = _transport(lambda event: ("conflict", code, 42))
    _push(db, (transport, calls))
    db.refresh(event)
    assert event.status == "dead_letter" and event.last_error_code == code
    result, calls = _push(db)
    assert result["accepted"] == 0
    assert not [c for c in calls if c[0] == "identity_push"]


def test_last_push_futuro_e_codici_inventati_diagnostica(db):
    from app.identity_sync import LAST_PUSH_KEY, _sanitize_error_code, _set_setting
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    future = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
    _set_setting(db, LAST_PUSH_KEY, json.dumps(
        {"at": future, "ok": False, "code": "banana_invalid"}))
    db.commit()
    diagnostics = sync_diagnostics(db)["central_identity_sync"]
    assert diagnostics["last_push"] is None
    assert _sanitize_error_code("banana_invalid") == "unknown"
    assert _sanitize_error_code("db_unique:banana") == "unknown"
    assert _sanitize_error_code("gateway_http_599") == "unknown"
    assert _sanitize_error_code("product_name_invalid") == "product_name_invalid"
    assert _sanitize_error_code("db_constraint:23514") == "db_constraint:23514"
    assert _sanitize_error_code("gateway_http_503") == "gateway_http_503"
