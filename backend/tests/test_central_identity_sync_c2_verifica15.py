"""Regressioni verifica C2 83dd1aa: soli dati inventati.

Bloccante unico: `decision_summary_alias_uuid_mismatch` emesso dal
gateway mancava in `_OUTCOME_REJECTED_CODES` backend, quindi una
risposta push reale con rejected stabile veniva rifiutata dal
validatore locale come incoerente. Parita' esatta dei 4 set outcome
backend/gateway e regressione su `_validate_push_response`.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

import pytest

from app import identity_sync
from app.identity_sync import _outcome_code_ok, _validate_push_response

ROOT = Path(__file__).resolve().parents[2]
GATEWAY = ROOT / "supabase/functions/eye-central-gateway/identity_sync.ts"

_SET_NAMES = ("ACCEPTED", "DUPLICATE", "CONFLICT", "REJECTED")


def _gateway_outcome_codes(name: str) -> set[str]:
    text = GATEWAY.read_text()
    match = re.search(
        rf"const OUTCOME_{name}_CODES = new Set\(\[(.*?)\]\);", text, re.S)
    assert match, f"set gateway OUTCOME_{name}_CODES non trovato"
    return set(re.findall(r'"([^"]+)"', match.group(1)))


def _backend_outcome_codes(name: str) -> set[str]:
    return set(getattr(identity_sync, f"_OUTCOME_{name}_CODES"))


@pytest.mark.parametrize("name", _SET_NAMES)
def test_parita_set_outcome_backend_gateway(name):
    backend = _backend_outcome_codes(name)
    gateway = _gateway_outcome_codes(name)
    assert backend == gateway, (
        f"{name}: solo backend={sorted(backend - gateway)} "
        f"solo gateway={sorted(gateway - backend)}")


def test_alias_uuid_mismatch_rejected_in_entrambi_i_set():
    code = "decision_summary_alias_uuid_mismatch"
    assert code in _backend_outcome_codes("REJECTED")
    assert code in _gateway_outcome_codes("REJECTED")
    assert _outcome_code_ok("rejected", code)
    # Il nome senza `_uuid` resta un codice distinto e valido.
    assert _outcome_code_ok("rejected", "decision_summary_alias_mismatch")
    # Mai valido per gli altri status.
    for status in ("accepted", "duplicate", "conflict"):
        assert not _outcome_code_ok(status, code)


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


def test_validate_push_response_rejected_alias_uuid_mismatch_stabile():
    event_uuid = str(uuid.uuid4())
    result = {"event_uuid": event_uuid, "status": "rejected",
              "code": "decision_summary_alias_uuid_mismatch"}
    validated = _validate_push_response(_response(
        result, ok=False, code="events_rejected", accepted=0, rejected=1,
        last_acked_seq=0), {event_uuid})
    assert validated[0]["status"] == "rejected"
    assert validated[0]["code"] == "decision_summary_alias_uuid_mismatch"
    # Un codice rejected inventato resta incoerente e retryable.
    bad = {"event_uuid": event_uuid, "status": "rejected",
           "code": "decision_summary_alias_uuid_mismatch_inventato"}
    with pytest.raises(ValueError):
        _validate_push_response(_response(
            bad, ok=False, code="events_rejected", accepted=0, rejected=1,
            last_acked_seq=0), {event_uuid})
