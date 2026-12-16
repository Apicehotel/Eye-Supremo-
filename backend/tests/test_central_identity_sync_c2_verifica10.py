"""Regressioni verifica indipendente bc80c84 (soli dati inventati)."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import text

from app.identity_sync import (
    _actor, _is_known_error_code, _payload_hash, _sanitize_error_code,
    push_identity_sync, set_sync_mode, sync_diagnostics,
)
from app.models import IdentitySyncEntityState, Product
from tests.test_central_identity_sync_c2 import _push_transport, _seed
from tests.test_central_identity_sync_c2_verifica3 import _events, _keep
from tests.test_central_identity_sync_c2_verifica9 import _decision_referente

ACTOR = "utente-inventato"


def _push(db, actor=ACTOR):
    transport, calls = _push_transport()
    result = asyncio.run(push_identity_sync(db, actor=actor, transport=transport))
    return result, calls


@pytest.mark.parametrize("bad", ["utente-inventato\x00", "utente-inventato\x01",
                                 "utente-inventato\u200b", "utente-inventato\x7f"])
def test_actor_controllo_cf_non_valido(bad):
    assert _actor(bad) is None


@pytest.mark.parametrize("shipping_actor", ["utente-inventato\x00",
                                            "utente-inventato\u200b"])
def test_root_shipping_actor_controllo_non_deadlock(db, shipping_actor):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    root.payload_hash = "0" * 64
    root.shipping_counter = 10
    root.shipping_actor = shipping_actor
    root.attempts = 1
    _keep(db, [root, independent])
    _result, calls = _push(db)
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended" and root.shipping_counter is None
    assert independent.status == "acked"
    assert [e["event_uuid"] for a, p in calls if a == "identity_push"
            for e in p["events"]] == [independent.event_uuid]


def test_shipping_actor_senza_counter_non_impersona(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = _events(db, "product")[0]
    event.shipping_actor = "altro-inventato"
    event.shipping_counter = None
    _keep(db, [event])
    _result, calls = _push(db)
    db.refresh(event)
    assert event.status == "pending"
    assert not [c for c in calls if c[0] == "identity_push"]
    _result, calls = _push(db, actor="altro-inventato")
    db.refresh(event)
    assert event.status == "acked" and event.shipping_actor == "altro-inventato"
    envelopes = [e for a, p in calls if a == "identity_push" for e in p["events"]]
    assert envelopes and all(e["actor"] == "altro-inventato" for e in envelopes)


@pytest.mark.parametrize("blocker", ["related_conflict_backoff", "related_pushing"])
def test_decision_referente_related_conflict_pushing_non_bypassa(db, blocker):
    _first, _second, product, related, alias_event, decision = _decision_referente(db)
    if blocker == "related_conflict_backoff":
        related.status = "conflict"
        related.last_error_code = "referenced_product_not_confirmed"
        related.attempts = 1
        related.shipping_counter = 11
        related.shipping_actor = ACTOR
        related.next_attempt_at = (
            datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=1))
    else:
        related.status = "pushing"
        related.attempts = 1
        related.shipping_counter = 11
        related.shipping_actor = ACTOR
        related.claim_token = "claim-inventato"
        related.claimed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    _keep(db, [product, related, alias_event, decision])
    result, calls = _push(db)
    db.refresh(product)
    assert product.status == "conflict" and product.attempts == 1
    assert product.next_attempt_at is not None
    assert not [e for a, p in calls if a == "identity_push"
                for e in p["events"] if e["entity_uuid"] == product.entity_uuid]
    assert result["accepted"] == 0


def test_diagnostica_acked_decisions_solo_coerenti(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    decision = _events(db, "decision")[0]
    payload = json.loads(decision.payload_json)
    db.add(IdentitySyncEntityState(
        entity_type="decision", entity_uuid=decision.entity_uuid,
        central_revision=1, status="acked", payload_json=decision.payload_json,
        payload_hash=decision.payload_hash))
    # State incoerenti: revision testo, hash errato, status non acked.
    for index, (revision, status, payload_hash) in enumerate([
            ("abc", "acked", decision.payload_hash),
            (1, "acked", "0" * 64),
            (1, "conflict", decision.payload_hash)]):
        other = dict(payload)
        other["decision_uuid"] = f"00000000-0000-4000-8000-00000000000{index + 1}"
        db.add(IdentitySyncEntityState(
            entity_type="decision", entity_uuid=other["decision_uuid"],
            central_revision=revision, status=status,
            payload_json=json.dumps(other), payload_hash=payload_hash))
    db.commit()
    diagnostics = sync_diagnostics(db)["central_identity_sync"]
    # La decision locale esiste: nessuna ackata coerente manca.
    assert diagnostics["acked_decisions_missing_local"] == 0


def test_diagnostica_referente_related_dead_dichiarato(db):
    _first, _second, product, related, alias_event, decision = _decision_referente(db)
    related.status = "dead_letter"
    related.last_error_code = "product_name_invalid"
    related.attempts = 1
    product.status = "pending"
    product.last_error_code = None
    product.next_attempt_at = None
    product.shipping_counter = None
    product.shipping_actor = None
    _keep(db, [product, related, alias_event, decision])
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["referente_blocked"] >= 1


@pytest.mark.parametrize("entity_type", ["config", "tracking"])
def test_tombstone_prodotto_provisional_non_ackato_sospeso(db, entity_type):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    event = _events(db, entity_type)[0]
    payload = json.loads(event.payload_json)
    if entity_type == "config":
        for key in ("display_name", "manufacturer", "category", "subcategory",
                    "pieces_per_pack", "normalization_unit"):
            payload[key] = None
    else:
        payload["enabled"] = False
    event.payload_json = json.dumps(payload)
    event.payload_hash = _payload_hash(payload)
    _keep(db, [event])
    assert product.entity_uuid == payload["product_uuid"]
    local = db.query(Product).filter_by(uuid=product.entity_uuid).one()
    local.identity_state = "provisional"
    local.source = None
    db.commit()
    _push(db)
    db.refresh(event)
    assert event.status == "suspended"
    assert event.last_error_code == "dependency_missing_local"


def test_codice_inventato_prefisso_noto_unknown():
    assert not _is_known_error_code("product_banana_invalid")
    assert _sanitize_error_code("product_banana_invalid") == "unknown"
    assert _is_known_error_code("product_name_invalid")


@pytest.mark.parametrize("corruption", ["unknown_status", "huge_attempts"])
def test_raw_status_attempts_non_stranded(db, corruption):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    root, independent = _events(db, "product")[:2]
    _keep(db, [root, independent])
    if corruption == "unknown_status":
        db.execute(text("UPDATE identity_outbox SET status='inventato' "
                        "WHERE event_uuid=:u"), {"u": root.event_uuid})
    else:
        db.execute(text("UPDATE identity_outbox SET attempts=999999999 "
                        "WHERE event_uuid=:u"), {"u": root.event_uuid})
    db.commit(); db.expire_all()
    _push(db)
    db.refresh(root); db.refresh(independent)
    assert root.status == "suspended"
    assert root.last_error_code == "invalid_payload_local"
    assert independent.status == "acked"
