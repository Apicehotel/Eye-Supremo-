"""Regressioni verifica C2 8599822: soli dati inventati."""
from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from app import identity_sync
from app.data_quality import _csv_bounded_text, _csv_value
from app.identity_sync import (
    _acked_referente_products, _actor, _local_invalid_code, _parse_payload,
    _payload_hash, _validate_push_response, enqueue_event, set_sync_mode,
    sync_diagnostics,
)
from app.models import IdentitySyncEntityState
from tests.test_central_identity_sync_c2 import _seed
from tests.test_central_identity_sync_c2_verifica3 import _events

ACTOR = "utente-inventato"


def test_payload_surrogate_deep_huge_fail_closed(db):
    assert _parse_payload('{"x":"\\ud800"}') is None
    assert _parse_payload('{"\\ud800":1}') is None
    deep = '{"x":' * 100 + "1" + "}" * 100
    assert _parse_payload(deep) is None
    assert _parse_payload(json.dumps({"x": "a" * 100_000})) is None
    assert _payload_hash({"x": "\ud800"}) == ""
    cyclic: dict = {}
    cyclic["self"] = cyclic
    assert _payload_hash(cyclic) == ""
    assert enqueue_event(db, "product", {"product_uuid": str(uuid.uuid4()),
                                         "canonical_name": "Inventato\ud800"},
                         actor=ACTOR) is None
    assert enqueue_event(db, "product", cyclic, actor=ACTOR) is None


def test_actor_non_stringa_e_decided_by_canonico():
    for bad in (123, True, ["x"], {"x": 1}, b"utente", None):
        assert _actor(bad) is None
    base = {
        "alias_uuid": str(uuid.uuid4()), "product_uuid": str(uuid.uuid4()),
        "scope": "global", "description": "DESCRIZIONE INVENTATA",
        "normalized": "descrizione inventata", "status": "confirmed",
        "method": "human", "decided_by": ACTOR,
    }
    assert _local_invalid_code("alias", base) is None
    for bad in ("system\u200b", "\u200b=2+2", "admin\u0085", "admin\ud800",
                "=admin", "UTENTE-INVENTATO", " utente-inventato ", 123, True):
        assert _local_invalid_code(
            "alias", {**base, "decided_by": bad}) == "invalid_payload_local", bad
        assert _local_invalid_code(
            "alias", {**base, "status": "superseded",
                      "decided_by": bad}) == "invalid_payload_local", bad


def test_payload_extra_e_summary_allowlist_locale():
    product = {
        "product_uuid": str(uuid.uuid4()), "canonical_name": "Prodotto inventato",
        "normalized_name": "prodotto inventato", "status": "active",
        "identity_state": "confirmed",
    }
    assert _local_invalid_code("product", product) is None
    for extra in ({"nota": "x"}, {"supplier_id": 7},
                  {"nested": {"customer": "inventato"}},
                  {"_suspension_code": "invalid_payload_local"}):
        assert _local_invalid_code(
            "product", {**product, **extra}) == "invalid_payload_local"
    decision = {
        "decision_uuid": str(uuid.uuid4()), "action": "create_product",
        "actor": ACTOR, "product_uuid": product["product_uuid"],
        "source_key": "a" * 64,
        "after_summary": {"product_uuid": product["product_uuid"],
                          "status": "active", "identity_state": "confirmed",
                          "method": "human"},
    }
    assert _local_invalid_code("decision", decision) is None
    bad_summary = {**decision, "after_summary": {
        **decision["after_summary"], "note": "testo libero inventato"}}
    assert _local_invalid_code("decision", bad_summary) == "invalid_payload_local"
    assert _local_invalid_code(
        "decision", {**decision, "actor": "system\u200b"}) == "invalid_payload_local"


def test_acked_state_incoherent_righe_grezze_e_varianti(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    product = _events(db, "product")[0]
    # State coerente preferito + duplicato incoerente case-variant: il
    # duplicato nascosto dal dedup resta contato (base righe grezze).
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=product.entity_uuid,
        central_revision=1, status="acked",
        payload_json=product.payload_json, payload_hash=product.payload_hash))
    db.commit()
    db.execute(text(
        "INSERT INTO identity_sync_entity_state "
        "(entity_type, entity_uuid, status, central_revision, payload_hash, "
        "payload_json, updated_at) VALUES "
        "('PRODUCT', :uuid, 'ACKED', '5', 'bad', '{}', CURRENT_TIMESTAMP), "
        "('alias', :alias, 'conflict', 5.0, NULL, NULL, CURRENT_TIMESTAMP), "
        "('decision', :decision, 'sconosciuto', 0, 'hash', '{}', "
        "CURRENT_TIMESTAMP)"),
        {"uuid": product.entity_uuid.upper(),
         "alias": str(uuid.uuid4()), "decision": str(uuid.uuid4())})
    db.commit()
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["acked_state_incoherent"] == 3
    assert "righe state grezze" in outbox["acked_state_incoherent_basis"]
    assert "cap candidati push/shadow" in outbox["referente_blocked_basis"]


def test_evidence_ackata_dedup_terminale_preferito(db):
    _seed(db)
    set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    alias_event = _events(db, "alias")[0]
    payload = json.loads(alias_event.payload_json)
    product_uuid = payload["product_uuid"]
    db.add(IdentitySyncEntityState(
        entity_type="alias", entity_uuid=alias_event.entity_uuid,
        central_revision=1, status="acked",
        payload_json=alias_event.payload_json,
        payload_hash=alias_event.payload_hash))
    db.commit()
    assert product_uuid in _acked_referente_products(db)
    terminal = {**payload, "status": "superseded"}
    state = db.get(IdentitySyncEntityState, ("alias", alias_event.entity_uuid))
    state.central_revision = 2
    state.payload_json = json.dumps(terminal)
    state.payload_hash = _payload_hash(terminal)
    db.commit()
    assert product_uuid not in _acked_referente_products(db)


def test_response_extra_bound_e_totale_coerente():
    event_uuid = str(uuid.uuid4())
    base = {
        "contract_version": "identity-sync-v1", "dry_run": False,
        "persisted": True, "accepted": 1, "duplicate": 0, "conflict": 0,
        "rejected": 0, "extra_fields_ignored": 2,
        "results": [{"event_uuid": event_uuid, "status": "accepted",
                     "code": "accepted", "seq": 1, "revision": 1,
                     "extra_fields_ignored": 1}],
    }
    assert _validate_push_response(base, {event_uuid})
    for bad_total in (-1, 0, 200_001, "2"):
        with pytest.raises(ValueError):
            _validate_push_response(
                {**base, "extra_fields_ignored": bad_total}, {event_uuid})
    bad_result = {**base, "results": [{**base["results"][0],
                                       "extra_fields_ignored": -1}]}
    with pytest.raises(ValueError):
        _validate_push_response(bad_result, {event_uuid})


def test_csv_surrogate_cf_formula():
    assert _csv_value("\u200b=2+2") == "'=2+2"
    assert _csv_value("inventato\ud800") == "inventato"
    assert _csv_bounded_text("inventato\ud800", 100) is None
    assert _csv_bounded_text("inventato\u200b", 100) is None
    assert identity_sync._clean("\u200b=admin", 120) == "'=admin"
