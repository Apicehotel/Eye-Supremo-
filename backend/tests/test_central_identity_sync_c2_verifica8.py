"""Regressioni verifica C2 2fc003f: root strutturale/too-large, referente
ineleggibile, diagnostica referente, claim futuro, conflict *_invalid.

Soli dati inventati e transport simulato; nessun centrale reale.
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from app import identity_sync
from app.identity_sync import (
    push_identity_sync, retry_dead_letters, set_sync_mode, sync_diagnostics)
from app.models import IdentitySyncEntityState
from tests.test_central_identity_sync_c2 import _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import (
    ACTOR, OTHER, _events, _keep, _manual_event, _push_batches, _transport)


def _pushed_uuids(calls):
    return [event["event_uuid"] for batch in _push_batches(calls)
            for event in batch]


@pytest.mark.parametrize("corruption", [
    "hash", "change_type", "device_counter", "base_revision", "attempts"])
def test_root_pending_strutturale_chiuso_indipendente_procede(db, corruption):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    if corruption == "hash":
        root.payload_hash = "0" * 64
    elif corruption == "change_type":
        root.change_type = "bogus"
    elif corruption == "device_counter":
        root.device_counter = 0
    elif corruption == "base_revision":
        root.base_revision = -1
    else:
        root.attempts = -1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    # Mai spedito (envelope non affidabile), ma dichiarato e barriera
    # risolta: l'indipendente non resta in deadlock.
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None and root.shipping_actor is None
    assert root.event_uuid not in _pushed_uuids(calls)
    assert independent.status == "acked"
    # Stabile: un secondo push non lo riattiva né lo spedisce.
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    assert root.status == "suspended"
    assert root.event_uuid not in _pushed_uuids(calls)


@pytest.mark.parametrize("column,value", [
    ("device_counter", "'abc'"), ("base_revision", "'abc'"),
    ("attempts", "'abc'"), ("shipping_counter", "'abc'"),
    ("shipping_counter", "3.5"), ("attempts", "1.5"),
    ("shipping_counter", "-5")])
def test_root_pending_counter_raw_corrotto_chiuso(db, column, value):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])
    from sqlalchemy import text as _text
    db.execute(_text(
        f"UPDATE identity_outbox SET {column}={value} WHERE id=:id"),
        {"id": root.id})
    db.commit()
    db.expire_all()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.expire_all()
    root = _events(db, "product")[0] if column != "device_counter" else root
    rows = {event.entity_uuid: event for event in _events(db, "product")}
    root_row = rows[root.entity_uuid]
    independent_row = rows[independent.entity_uuid]
    assert root_row.status == "suspended"
    assert root_row.last_error_code == "invalid_payload_local"
    assert independent_row.status == "acked"
    assert root_row.event_uuid not in _pushed_uuids(calls)
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.expire_all()
    rows = {event.entity_uuid: event for event in _events(db, "product")}
    assert rows[root.entity_uuid].status == "suspended"
    assert rows[root.entity_uuid].event_uuid not in _pushed_uuids(calls)


def test_root_suspended_hash_mismatch_resta_suspended_dichiarato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.status = "suspended"
    root.last_error_code = "invalid_payload_local"
    root.payload_hash = "0" * 64
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None
    assert root.event_uuid not in _pushed_uuids(calls)
    assert independent.status == "acked"


def test_root_strutturale_cross_actor_barriera_finche_owner_chiude(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.payload_hash = "0" * 64
    root.shipping_counter = 10
    root.shipping_actor = OTHER
    root.attempts = 1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    # Dichiarato suspended, ma shipping dell'altro actor non viene
    # risolto da chi non lo possiede.
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter == 10 and root.shipping_actor == OTHER
    assert independent.status == "pending"
    assert result["error_code"] == "barrier_root_actor_mismatch"
    assert _push_batches(calls) == []
    # L'owner chiude localmente senza spedire; poi l'indipendente parte.
    asyncio.run(push_identity_sync(db, actor=OTHER, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "suspended" and root.shipping_counter is None
    assert root.event_uuid not in _pushed_uuids(calls)
    assert independent.status == "acked"


def _recoverable_product_in_backoff(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    product.status = "conflict"
    product.attempts = 1
    product.shipping_counter = 10
    product.shipping_actor = ACTOR
    product.last_error_code = "archive_vs_confirm"
    product.next_attempt_at = datetime.now() + timedelta(hours=1)
    return product


def test_referente_eleggibile_bypassa_backoff_controllo_positivo(db):
    product = _recoverable_product_in_backoff(db)
    alias = _events(db, "alias")[0]
    _keep(db, [product, alias])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    db.refresh(alias)
    assert product.status == "acked" and alias.status == "acked"
    assert _push_batches(calls)


@pytest.mark.parametrize("ineligible", [
    "earlier_dead_letter", "earlier_suspended", "change_type",
    "shipping_actor", "shipping_actor_assigned", "counter"])
def test_referente_alias_ineleggibile_non_bypassa_backoff(db, ineligible):
    product = _recoverable_product_in_backoff(db)
    alias = _events(db, "alias")[0]
    _keep(db, [product, alias])
    if ineligible in {"earlier_dead_letter", "earlier_suspended"}:
        earlier = _manual_event(
            db, alias, counter=2, base_revision=0, attempts=1,
            status="dead_letter" if ineligible == "earlier_dead_letter"
            else "suspended",
            last_error_code="alias_fields_invalid"
            if ineligible == "earlier_dead_letter" else "invalid_payload_local")
        assert earlier.device_counter < alias.device_counter
    elif ineligible == "change_type":
        alias.change_type = "bogus"
        db.commit()
    elif ineligible == "shipping_actor":
        alias.shipping_actor = OTHER
        db.commit()
    elif ineligible == "shipping_actor_assigned":
        alias.shipping_counter = 11
        alias.shipping_actor = OTHER
        alias.attempts = 1
        db.commit()
    else:
        alias.base_revision = -1
        db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    db.refresh(alias)
    # Niente rotazione/ack del prodotto da solo prima del backoff.
    assert product.status == "conflict"
    assert product.next_attempt_at > datetime.now()
    assert alias.status != "acked"
    assert _push_batches(calls) == []


def test_referente_decision_altro_actor_non_bypassa_backoff(db):
    product = _recoverable_product_in_backoff(db)
    decision = _events(db, "decision")[0]
    payload = json.loads(decision.payload_json)
    payload["actor"] = OTHER
    decision.payload_json = json.dumps(payload, sort_keys=True)
    decision.payload_hash = identity_sync._payload_hash(payload)
    _keep(db, [product, decision])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    db.refresh(decision)
    assert product.status == "conflict"
    assert decision.status == "pending"
    assert _push_batches(calls) == []


def test_referente_decision_earlier_decision_non_bypassa_backoff(db):
    product = _recoverable_product_in_backoff(db)
    decision = _events(db, "decision")[0]
    _keep(db, [product, decision])
    earlier = _manual_event(
        db, decision, counter=2, base_revision=0, attempts=1,
        status="dead_letter", last_error_code="decision_fields_invalid")
    import uuid as _uuid
    payload = json.loads(earlier.payload_json)
    payload["decision_uuid"] = str(_uuid.uuid4())
    earlier.entity_uuid = payload["decision_uuid"]
    earlier.payload_json = json.dumps(payload, sort_keys=True)
    earlier.payload_hash = identity_sync._payload_hash(payload)
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(product)
    db.refresh(decision)
    assert product.status == "conflict"
    assert decision.status == "pending"
    assert _push_batches(calls) == []


def test_diagnostica_referente_tombstone_superseded_non_conta(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    products = _events(db, "product")
    relationship = _events(db, "relationship")[0]
    # Entrambi i prodotti ackati provisional: relationship confirmed
    # richiede referente (controllo positivo), superseded è tombstone.
    for product in products:
        payload = json.loads(product.payload_json)
        payload["identity_state"] = "provisional"
        payload["source"] = None
        payload["referenced_by_confirmed"] = True
        db.add(IdentitySyncEntityState(
            entity_type="product", entity_uuid=product.entity_uuid,
            central_revision=1, status="acked",
            payload_json=json.dumps(payload, sort_keys=True),
            payload_hash=identity_sync._payload_hash(payload)))
    _keep(db, [relationship])
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["referente_blocked"] == 2
    payload = json.loads(relationship.payload_json)
    payload["status"] = "superseded"
    relationship.payload_json = json.dumps(payload, sort_keys=True)
    relationship.payload_hash = identity_sync._payload_hash(payload)
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["referente_blocked"] == 0
    assert diag["outbox"]["referente_blocked_distinct_products"] == 0


def test_diagnostica_config_prodotto_ackato_confirmed_non_conta(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    config = _events(db, "config")[0]
    # Locale provisional, ma centrale già ackato confirmed coerente:
    # la config non è bloccata da referente mancante.
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked",
        payload_json=product.payload_json,
        payload_hash=product.payload_hash))
    _keep(db, [config])
    db.execute(text(
        "UPDATE products SET identity_state='provisional', source=NULL "
        "WHERE uuid=:uuid"), {"uuid": product.entity_uuid})
    db.commit()
    diag = sync_diagnostics(db)["central_identity_sync"]
    assert diag["outbox"]["referente_blocked"] == 0


def test_claim_pushing_futuro_oltre_tolleranza_scaduto_dichiarato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    now = datetime.now()
    root.status = "pushing"
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    root.claim_token = "claim-inventato"
    root.claimed_at = now + timedelta(days=2)
    root_uuid = root.event_uuid
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(
        db, actor=ACTOR, transport=transport, now=now))
    db.refresh(root)
    db.refresh(independent)
    # Claim invalido dichiarato scaduto: replay esatto stesso
    # uuid/counter, poi indipendente sbloccato.
    assert root.status == "acked"
    assert root.event_uuid == root_uuid and root.shipping_counter == 10
    assert independent.status == "acked"
    assert root_uuid in _pushed_uuids(calls)


def test_claim_pushing_claimed_at_corrotto_scaduto_dichiarato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.status = "pushing"
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    root.claim_token = "claim-inventato"
    _keep(db, [root, independent])
    from sqlalchemy import text as _text
    db.execute(_text(
        "UPDATE identity_outbox SET claimed_at='corrotto' WHERE id=:id"),
        {"id": root.id})
    db.commit()
    db.expire_all()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.expire_all()
    rows = {event.entity_uuid: event for event in _events(db, "product")}
    assert rows[root.entity_uuid].status == "acked"
    assert rows[independent.entity_uuid].status == "acked"
    assert root.event_uuid in _pushed_uuids(calls)


def test_claim_pushing_futuro_entro_tolleranza_non_rubato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    now = datetime.now()
    root.status = "pushing"
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    root.claim_token = "claim-inventato"
    root.claimed_at = now + timedelta(minutes=2)
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(
        db, actor=ACTOR, transport=transport, now=now))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "pushing"
    assert independent.status == "pending"
    assert result["unknown_outcome_blocked"] == 1
    assert _push_batches(calls) == []


def test_root_assegnato_event_too_large_dead_letter_non_spedito(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    payload = json.loads(root.payload_json)
    payload["nota_inventata"] = "x" * 9500
    root.payload_json = json.dumps(payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(payload)
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "dead_letter"
    assert root.last_error_code == "event_too_large"
    assert result["dead_letter"] == 1
    assert root.event_uuid not in _pushed_uuids(calls)
    assert all(len(json.dumps(event, ensure_ascii=False).encode())
               <= identity_sync.MAX_EVENT_BYTES
               for batch in _push_batches(calls) for event in batch)
    assert independent.status == "acked"
    # Stabile: niente loop, niente requeue manuale del too-large.
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert retry_dead_letters(db)["requeued"] == 0
    db.refresh(root)
    assert root.status == "dead_letter"
    assert root.event_uuid not in _pushed_uuids(calls)


def test_root_suspended_invalido_e_too_large_non_spedito(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    payload = json.loads(root.payload_json)
    payload["canonical_name"] = ""
    payload["normalized_name"] = ""
    payload["nota_inventata"] = "x" * 9500
    root.payload_json = json.dumps(payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(payload)
    root.status = "suspended"
    root.last_error_code = "invalid_payload_local"
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "dead_letter"
    assert root.last_error_code == "event_too_large"
    assert root.event_uuid not in _pushed_uuids(calls)
    assert independent.status == "acked"


def test_outcome_conflict_invalid_dead_letter_stabile_no_loop(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    config = _events(db, "config")[0]
    _keep(db, [config])
    transport, calls = _push_transport(
        {"config": ("conflict", "config_fields_invalid")})
    result = asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(config)
    assert result["conflict"] == 1 and result["dead_letter"] == 1
    assert config.status == "dead_letter"
    assert config.last_error_code == "config_fields_invalid"
    assert config.conflict_id == 42
    assert config.next_attempt_at is None
    # Nessun loop automatico; solo retry manuale esplicito, come rejected.
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    assert len(_push_batches(calls)) == 1
    assert retry_dead_letters(db)["requeued"] == 1
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(config)
    assert len(_push_batches(calls)) == 2
    assert config.status == "dead_letter"


def test_dead_invalid_payload_corretto_successivo_non_bloccato(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    config = _events(db, "config")[0]
    _keep(db, [config])
    transport, _calls = _push_transport(
        {"config": ("conflict", "config_fields_invalid")})
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(config)
    assert config.status == "dead_letter"
    # Mutazione reale config: payload corretto supersede il dead
    # invalido, dipendenza prodotto riparata, ack senza deadlock.
    from sqlalchemy import select as _select
    from app.models import ProductConfig
    row = db.scalar(_select(ProductConfig))
    row.display_name = "Prodotto inventato corretto"
    db.commit()
    transport, calls = _push_transport()
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    config_events = _events(db, "config")
    assert config_events and all(
        event.status == "acked" for event in config_events)
    assert _push_batches(calls)


def test_outcome_conflict_invalid_locale_suspended_shipping_risolto(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    payload = json.loads(root.payload_json)
    payload["canonical_name"] = ""
    payload["normalized_name"] = ""
    root.payload_json = json.dumps(payload, sort_keys=True)
    root.payload_hash = identity_sync._payload_hash(payload)
    root.shipping_counter = 10
    root.shipping_actor = ACTOR
    root.attempts = 1
    _keep(db, [root, independent])

    def handler(event):
        if event["entity_uuid"] == root.entity_uuid:
            return "conflict", "entity_uuid_invalid", 42
        return "accepted", "accepted", None

    transport, calls = _transport(handler)
    asyncio.run(push_identity_sync(db, actor=ACTOR, transport=transport))
    db.refresh(root)
    db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert root.shipping_counter is None and root.shipping_actor is None
    assert independent.status == "acked"
