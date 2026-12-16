"""Regressioni verifica C2 1c705ed: soli dati inventati."""
from __future__ import annotations

import json
import uuid

import pytest

from app import identity_sync
from app.data_quality import _csv_value
from app.identity_sync import (
    _clean, _local_invalid_code, _parse_payload, _validate_push_response,
    sync_diagnostics,
)
from app.models import IdentityOutbox
from tests.test_central_identity_sync_c2 import _seed
from tests.test_central_identity_sync_c2_verifica3 import _events

ACTOR = "utente-inventato"


def test_enum_unhashable_fail_closed_e_diagnostica(db):
    product_uuid = str(uuid.uuid4())
    base = {"product_uuid": product_uuid, "canonical_name": "Inventato",
            "normalized_name": "inventato", "status": "active",
            "identity_state": "confirmed"}
    for field in ("status", "identity_state"):
        for bad in ([], {}):
            assert _local_invalid_code(
                "product", {**base, field: bad}) == "invalid_payload_local"
    assert _local_invalid_code("alias", {
        "alias_uuid": str(uuid.uuid4()), "product_uuid": product_uuid,
        "scope": [], "description": "X", "normalized": "x",
        "status": "confirmed", "method": "human", "decided_by": ACTOR,
    }) == "invalid_payload_local"
    assert _local_invalid_code("decision", {
        "decision_uuid": str(uuid.uuid4()), "action": [], "actor": ACTOR,
        "product_uuid": product_uuid,
    }) == "invalid_payload_local"
    _seed(db)
    identity_sync.set_sync_mode(db, "on", confirm_primary=True, actor=ACTOR)
    event = _events(db, "product")[0]
    payload = {**json.loads(event.payload_json), "status": []}
    event.payload_json = json.dumps(payload)
    event.payload_hash = identity_sync._payload_hash(payload)
    db.commit()
    outbox = sync_diagnostics(db)["central_identity_sync"]["outbox"]
    assert outbox["invalid_payload_events"] >= 1
    assert len(outbox["referente_blocked_basis"]) <= 400


def test_duplicate_json_infinity_summary_ghost_e_response_strict():
    assert _parse_payload('{"status":"rejected","status":"confirmed"}') is None
    assert _parse_payload('{"x":Infinity}') is None
    shared = {"x": 1}
    assert identity_sync._bounded_json_value({"a": shared, "b": shared})
    ghost = str(uuid.uuid4())
    decision = {
        "decision_uuid": str(uuid.uuid4()), "action": "confirm_same",
        "actor": ACTOR, "alias_uuid": str(uuid.uuid4()),
        "after_summary": {"product_uuid": ghost},
    }
    assert _local_invalid_code("decision", decision) == "invalid_payload_local"
    event_uuid = str(uuid.uuid4())
    base = {"contract_version": "identity-sync-v1", "dry_run": False,
            "persisted": True, "accepted": 1,
            "results": [{"event_uuid": event_uuid, "status": "accepted",
                         "code": "accepted", "seq": 1, "revision": 1}]}
    assert _validate_push_response(base, {event_uuid})
    for bad in ({**base, "extra": {"x": 1}},
                {**base, "accepted": True},
                {**base, "retry_after_seconds": 3601},
                {**base, "results": [{**base["results"][0], "status": []}]},
                {**base, "results": [{**base["results"][0], "ghost": 1}]}):
        with pytest.raises(ValueError):
            _validate_push_response(bad, {event_uuid})


def test_clean_cf_nbsp_csv_parity():
    assert _clean("\u2060=cmd", 120) == "'=cmd"
    assert _clean("\u00ad=cmd", 120) == "'=cmd"
    assert _clean("\u00a0testo\u00a0inventato", 120) == "testo inventato"
    assert identity_sync._actor("utente\u00a0inventato") is None
    assert _csv_value("\u00a0-12,50") == "-12,50"
    assert _csv_value("\u00ad=cmd") == "'=cmd"
    assert _csv_value("＝cmd") == "'＝cmd"
