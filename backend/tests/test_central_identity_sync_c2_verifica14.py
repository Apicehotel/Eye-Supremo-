"""Regressioni verifica C2 4c20549: soli dati inventati."""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import identity_sync
from app.data_quality import _csv_value
from app.identity_sync import (
    _clean, _dependencies, _evidence_time, _invalidate_row_assertions,
    _sanitize_error_code, _valid_timestamp, _validate_push_response,
    enqueue_event, get_device_id,
)
from app.models import AppSetting, IdentityOutbox, IdentitySyncEntityState

ACTOR = "utente-inventato"
ROOT = Path(__file__).resolve().parents[2]


def _product_payload(**over):
    payload = {
        "product_uuid": str(uuid.uuid4()), "canonical_name": "Inventato",
        "normalized_name": "inventato", "status": "active",
        "identity_state": "confirmed",
    }
    payload.update(over)
    return payload


def test_unhashable_payload_e_enqueue_fail_closed(db):
    for field in ("status", "identity_state"):
        for bad in ([], {}):
            event = enqueue_event(db, "product", _product_payload(**{field: bad}))
            assert event is None or event.status == "suspended"
    marker = enqueue_event(db, "product", _product_payload(_suspension_code=[]))
    assert marker is None or marker.status == "suspended"
    assert enqueue_event(db, "entita-inventata", _product_payload()) is None
    assert enqueue_event(db, "product", {"canonical_name": "Inventato"}) is None
    event = SimpleNamespace(entity_type="decision", entity_uuid=str(uuid.uuid4()))
    assert _dependencies(event, {
        "product_uuid": [1], "related_product_uuid": {"x": 1},
        "alias_uuid": [], "undo_of_uuid": {},
    }) == set()


def test_row_assertion_unhashable_non_crash(db):
    payload = {"row_key": [], "invoice_source_hash": {}}
    db.add(IdentityOutbox(
        event_uuid=str(uuid.uuid4()), device_counter=1, entity_type="row_assertion",
        entity_uuid=str(uuid.uuid4()), change_type="upsert", status="pending",
        payload_json=json.dumps(payload), payload_hash=identity_sync._payload_hash(payload),
        attempts=0,
    ))
    db.commit()
    assert _invalidate_row_assertions(db, invoice_row_ids={999999}) == 0


def test_timestamp_mirror_gateway_e_percento_producer():
    for bad in (
        "2026-12-15 10:00:00Z", "2026-12-15T10:00Z",
        "2026-12-15T10:00:00.123456789Z", "2026-12-15T10:00:00+0000",
        "2026-12-15T10:00:00+14:01", "2026-12-15T10:00:00+15:00",
        "1999-12-31T10:00:00-01:00", "2026-02-31T10:00:00Z",
    ):
        assert not _valid_timestamp(bad), bad
    assert _valid_timestamp("2024-02-29T10:00:00+14:00")
    assert _clean("%cmd", 120) == "'%cmd"
    assert identity_sync._actor("%admin") is None
    assert not identity_sync._text_ok("%testo", 120)
    assert _csv_value("%cmd") == "'%cmd"


def test_evidence_time_tz_aware_e_seed_device_evidenza(db):
    now = datetime(2026, 12, 16, 12, 0)
    aware = datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc)
    assert _evidence_time(aware, now) == datetime(2026, 12, 16, 11, 0)
    db.add(AppSetting(key=identity_sync.DEVICE_ID_KEY,
                      value="seed-legacy-inventato"))
    db.add(IdentitySyncEntityState(
        entity_type="product", entity_uuid=str(uuid.uuid4()), status="acked"))
    db.commit()
    assert get_device_id(db, create=True) is None
    assert identity_sync._setting(db, identity_sync.DEVICE_ID_KEY) == \
        "seed-legacy-inventato"


def _response(result, **over):
    data = {
        "contract_version": "identity-sync-v1", "dry_run": False,
        "persisted": True, "ok": True, "code": "push_applied",
        "accepted": 1, "duplicate": 0, "conflict": 0, "rejected": 0,
        "server_contract_versions": ["identity-sync-v1"],
        "last_acked_seq": 1, "results": [result],
    }
    data.update(over)
    return data


def test_response_gateway_shape_status_code_e_cap():
    event_uuid = str(uuid.uuid4())
    result = {"event_uuid": event_uuid, "status": "accepted",
              "code": "accepted", "seq": 1, "revision": 1,
              "extra_fields_ignored": 2}
    assert _validate_push_response(_response(result), {event_uuid})
    duplicate = {"event_uuid": event_uuid, "status": "duplicate",
                 "code": "duplicate_event", "seq": 1,
                 "revision": 1, "duplicate_candidate_count": 3,
                 "duplicate_candidates_truncated": True}
    assert _validate_push_response(_response(
        duplicate, ok=False, code="events_conflict", accepted=0, duplicate=1,
        last_acked_seq=1), {event_uuid})
    candidate = {"event_uuid": event_uuid, "status": "accepted",
                 "code": "accepted_duplicate_candidate", "seq": 1,
                 "revision": 1, "duplicate_candidate_count": 3,
                 "duplicate_candidates_truncated": True}
    assert _validate_push_response(_response(
        candidate, ok=False, code="events_conflict"), {event_uuid})
    for bad_result, over in (
        ({**result, "code": "banana"}, {}),
        ({**result, "code": "payload_too_deep"}, {}),
        ({**result, "extra_fields_ignored": 1001}, {}),
        (result, {"ok": False}),
        (result, {"code": "banana"}),
        (result, {"retry_after_seconds": 3600}),
        (result, {"last_acked_seq": 0}),
    ):
        with pytest.raises(ValueError):
            _validate_push_response(_response(bad_result, **over), {event_uuid})
    cap = {"event_uuid": event_uuid, "status": "rejected",
           "code": "decision_effect_suspended_until_c4",
           "recoverable_attempts": 8, "recoverable_cap_exceeded": True}
    assert _validate_push_response(_response(
        cap, ok=False, code="events_rejected", accepted=0, rejected=1,
        last_acked_seq=0), {event_uuid})


def test_codici_template_parita_backend_frontend_gateway():
    backend = set(identity_sync._KNOWN_ERROR_CODES)
    frontend = (ROOT / "frontend/src/lib/identitySync.ts").read_text()
    frontend_codes = set(re.findall(r'"([a-z][a-z0-9_:-]{2,})"', frontend))
    gateway = (ROOT / "supabase/functions/eye-central-gateway/identity_sync.ts").read_text()
    for code in (
        "product_content_unit_invalid", "product_sale_unit_invalid",
        "product_base_unit_invalid", "decision_summary_product_uuid_mismatch",
        "decision_summary_related_product_uuid_mismatch",
        "decision_summary_alias_uuid_mismatch", "events_conflict", "push_applied",
    ):
        assert code in backend and code in frontend_codes, code
        assert code in gateway, code
    assert _sanitize_error_code("forbidden_field:local-id") == "forbidden_field"
    assert _sanitize_error_code("forbidden_field:_local") == "forbidden_field"
    assert "payload_too_deep" not in identity_sync._RETRYABLE_CODES
    assert identity_sync._RETRYABLE_CODES <= backend
