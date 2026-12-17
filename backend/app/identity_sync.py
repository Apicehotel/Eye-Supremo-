"""Outbox locale e push identità centrale (C2, contratto identity-sync-v1).

Semantica flag ``central_identity_sync_mode`` (default ``off``):
- ``off``: nessuna cattura, nessun push, comportamento legacy esatto;
- ``shadow``: nessuna cattura/scrittura centrale (solo ``last_shadow``
  diagnostico locale); lo snapshot
  corrente viene inviato a ``identity_shadow_check`` in dry-run;
- ``on``: solo dopo conferma esplicita che questo è il PC primario; le
  mutazioni stabili Fase 1 scrivono un evento in ``identity_outbox`` nella
  stessa transazione e il push batch raccoglie ack/duplicate/conflict/
  rejected per evento. Il pull è C3: ``on`` qui non applica nulla dal
  centrale e non cambia numeri economici locali. Da C4 resolve/merge/undo/
  archive/unarchive sono riattivati in modo fail-closed (barriera effetti
  fino ad ack della decisione, risoluzione solo umana da coda conflitti);
  da C6 anche le asserzioni riga sono riattivate: nascono solo
  all'import dell'amministrazione (sorgente unica delle fatture XML),
  solo per identità applicate affidabili, e il gateway le applica sulle
  righe centrali per ``row_key`` o le accoda come conflitto.

Mai sincronizzati: candidati ``suggested``, snooze/coda, id SQLite,
evidenze grezze/testo libero. Nessuna fusione automatica, nessun LWW:
divergenze centrali tornano come ``conflict`` e restano visibili.
"""
from __future__ import annotations

import hashlib
import json
import math
import time
import secrets
import unicodedata
import re
import uuid
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Awaitable, Callable

from sqlalchemy import func, inspect as sa_inspect, select, text, update
from sqlalchemy.orm import Session

from .db_migrations import normalize_supplier_code
from .models import (
    AppSetting,
    IdentityOutbox,
    IdentitySyncEntityState,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductTracking,
    Supplier,
)
from .normalization import normalize_text
from .product_identity import get_product_identity_mode, identity_write_lock

SYNC_MODE_KEY = "central_identity_sync_mode"
DEVICE_ID_KEY = "central_identity_device_id"
DEVICE_NAME_KEY = "central_identity_device_name"
DEVICE_SECRET_KEY = "central_identity_device_secret"
DEVICE_COUNTER_KEY = "central_identity_device_counter"
SHIPPING_COUNTER_KEY = "central_identity_shipping_counter"
LAST_PUSH_KEY = "central_identity_last_push"
LAST_SHADOW_KEY = "central_identity_last_shadow"
PRIMARY_DEVICE_KEY = "central_identity_primary_device_id"
PRIMARY_CONFIRMED_BY_KEY = "central_identity_primary_confirmed_by"
PRIMARY_CONFIRMED_AT_KEY = "central_identity_primary_confirmed_at"
CENTRAL_PRIMARY_VERIFIED_AT_KEY = "central_identity_central_primary_verified_at"
CENTRAL_PRIMARY_VERIFIED_DEVICE_KEY = "central_identity_central_primary_verified_device"
PRIMARY_CLAIM_PENDING_KEY = "central_identity_primary_claim_pending"
VALID_SYNC_MODES = ("off", "shadow", "on")
CONTRACT = "identity-sync-v1"
MAX_EVENTS = 200
MAX_BATCH_BYTES = 1_000_000
MAX_EVENT_BYTES = 8_192
MAX_SAFE_INTEGER = 9007199254740991
MAX_ATTEMPTS = 1_000_000
# Payload producer/state: envelope max 8 KB, summary diagnostici piccoli.
# Bound parser anti surrogate/deep/huge: oltre = corrotto fail-closed,
# mai hash/encode ricorsivo su input non affidabile.
_MAX_PAYLOAD_JSON_CHARS = 32_768
_MAX_PAYLOAD_DEPTH = 8
_MAX_PAYLOAD_NODES = 512
# Claim con claimed_at nel futuro: entro questa tolleranza è skew di
# clock legittimo e non va rubato; oltre è claim invalido/scaduto
# dichiarato, altrimenti bloccherebbe la barriera indefinitamente.
_CLAIM_FUTURE_TOLERANCE = timedelta(minutes=5)
_HUMAN_ACTIONS = {
    "confirm_same", "assign_cluster", "create_product_assign", "create_product",
    "mark_variants", "mark_different", "undo", "merge", "resolve_conflict",
    "archive", "unarchive",
}
def _enum_ok(value: Any, allowed: Any) -> bool:
    return isinstance(value, str) and value in allowed


_LEGAL_FORMS = {"srl", "spa", "snc", "sas", "ss", "scarl", "coop", "ltd", "gmbh", "bv", "sa", "sarl", "srls", "sapa", "unipersonale", "cooperativa", "eurl", "nv", "limited", "inc", "llc", "plc", "oy", "ab", "sl", "slu"}
_RETRYABLE_CODES = {
    "identity_rate_limited", "temporarily_unavailable", "gateway_unavailable",
    # Batch-level gateway via eccezione trasporto: retry bounded.
    # payload_too_deep per-evento è deterministico: dead-letter stabile.
    "batch_too_large", "body_too_large",
    "contract_unsupported", "batch_not_object", "events_count_invalid",
    "json_invalid", "actor_invalid", "device_id_invalid",
    "identity_sync_disabled", "device_not_registered", "device_revoked",
    "primary_device_required", "primary_device_mismatch",
    "row_assertion_suspended_until_c6", "decision_suspended_until_c4",
    "merge_suspended_until_c4",
}
_CONFIRMING_ACTIONS = {
    "confirm_same", "assign_cluster", "create_product_assign",
    "create_product", "mark_variants",
}
# Sospensioni C4 "sticky": l'outcome gateway resta sospeso anche se la
# condizione locale non è più (o non è mai stata) visibile; enqueue di un
# payload nuovo accoda dopo, non cancella l'evento tentato.
_STICKY_SUSPENDED_CODES = {
    "decision_effect_suspended_until_c4",
    "product_unmerge", "product_unmerge_suspended_until_c4",
    "product_unarchive", "product_unarchive_suspended_until_c4",
    "alias_terminal_resurrection",
    "alias_terminal_resurrection_suspended_until_c4",
    "relationship_terminal_resurrection",
    "relationship_terminal_resurrection_suspended_until_c4",
}
_SUSPENDED_CODES = {"invalid_payload_local",
    "row_assertion_suspended_until_c6", "decision_suspended_until_c4",
    "merge_suspended_until_c4", "dependency_missing_local",
    "tombstone_payload_missing_local", "device_mismatch_local",
    "provenance_missing_local",
} | _STICKY_SUSPENDED_CODES
_SUSPENDED_DECISION_ACTIONS = {"undo", "resolve_conflict", "merge", "archive", "unarchive"}
# Outcome gateway noto ma recuperabile quando la controparte/dipendenza
# arriva: nuovo evento causale locale (uuid/counter nuovi), mai replay morto.
_RECOVERABLE_OUTCOME_CODES = {
    "referenced_product_missing", "referenced_product_not_confirmed",
    "product_reference_provenance_unverified",
    "decision_reference_missing", "alias_reference_missing",
    "relationship_reference_missing", "config_reference_missing",
    "tracking_reference_missing", "dependency_missing_central",
    "product_reference_missing", "identity_state_upgrade_without_decision",
    "base_revision_unknown", "archive_vs_confirm", "device_counter_reused",
    "device_counter_not_monotonic",
    "terminal_without_base", "db_unique", "db_constraint",
}
# Recoverable condizionali: ruotare subito riprodurrebbe lo stesso outcome
# finché la condizione centrale/locale non cambia davvero.
_CONDITIONAL_RECOVERABLE_CODES = {
    "identity_state_upgrade_without_decision", "base_revision_unknown",
    "archive_vs_confirm", "terminal_without_base",
}
_DB_RECOVERABLE_PREFIXES = ("db_unique", "db_constraint")
_KNOWN_ENTITY_TYPES = {
    "product", "alias", "relationship", "decision", "config", "tracking",
    "row_assertion",
}
_KNOWN_OUTBOX_STATUSES = {
    "pending", "pushing", "suspended", "acked", "conflict", "dead_letter",
}
_ERROR_CODE_RE = re.compile(r"[a-z0-9_:-]{1,120}")
# Vocabolario producer locale/gateway esatto: prefisso/suffisso generico
# non rende noto un codice inventato (product_banana_invalid -> unknown).
_KNOWN_ERROR_CODES = frozenset({
    "accepted",
    "accepted_duplicate_candidate",
    "accepted_existing_content",
    "actor_invalid",
    "actor_mismatch",
    "actor_required",
    "actor_too_long",
    "alias_decided_at_invalid",
    "alias_decision_fields_invalid",
    "alias_description_invalid",
    "alias_global_supplier_code_unexpected",
    "alias_global_supplier_key_unexpected",
    "alias_global_supplier_key_weak_invalid",
    "alias_normalized_not_canonical",
    "alias_provenance_invalid",
    "alias_reference_missing",
    "alias_scope_invalid",
    "alias_status_not_syncable",
    "alias_supplier_code_invalid",
    "alias_supplier_code_normalized_mismatch",
    "alias_supplier_code_pair_invalid",
    "alias_supplier_key_not_canonical",
    "alias_supplier_key_required",
    "alias_supplier_key_strong_invalid",
    "alias_supplier_key_weak_invalid",
    "alias_supplier_key_weak_mismatch",
    "alias_target_divergent",
    "alias_terminal_orphans_provisional",
    "alias_terminal_resurrection",
    "alias_terminal_resurrection_suspended_until_c4",
    "alias_terminal_without_base_revision",
    "alias_uuid_invalid",
    "alias_validity_invalid",
    "alias_validity_order_invalid",
    "archive_vs_confirm",
    "auth_rate_limited",
    "barrier_escape_root_only",
    "barrier_root_actor_mismatch",
    "barrier_root_backoff",
    "barrier_root_dependency",
    "barrier_root_invalid",
    "barrier_root_limit",
    "barrier_root_suspended",
    "base_revision_divergent",
    "base_revision_invalid",
    "base_revision_unknown",
    "batch_not_object",
    "batch_too_large",
    "body_too_large",
    "central_primary_verified_mismatch",
    "central_seed_incoherent",
    "change_type_invalid",
    "config_divergent",
    "config_fields_invalid",
    "config_name_invalid",
    "config_pieces_invalid",
    "config_product_uuid_invalid",
    "config_reference_missing",
    "confirm_revoke_required",
    "confirm_primary_transfer_required",
    "conflict_not_open",
    "conflict_open_race",
    "contract_unsupported",
    "counter_setting_invalid",
    "data_constraint",
    "db_constraint",
    "db_unique",
    "db_unique_conflict",
    "decision_action_invalid",
    "decision_alias_incoherent",
    "decision_change_type_mismatch",
    "decision_conflict_id_invalid",
    "decision_conflict_id_required",
    "decision_alias_uuid_invalid",
    "decision_conflict_id_unexpected",
    "decision_effect_suspended_until_c4",
    "decision_fields_invalid",
    "decision_idempotency_divergent",
    "decision_idempotency_key_invalid",
    "decision_merge_target_invalid",
    "decision_product_uuid_invalid",
    "decision_product_uuid_required",
    "decision_related_product_uuid_invalid",
    "decision_reference_missing",
    "decision_reference_required",
    "decision_source_key_not_hashed",
    "decision_summary_action_mismatch",
    "decision_summary_alias_mismatch",
    "decision_summary_alias_uuid_mismatch",
    "decision_summary_conflict_mismatch",
    "decision_summary_invalid",
    "decision_summary_related_product_uuid_mismatch",
    "decision_summary_product_uuid_mismatch",
    "decision_suspended_until_c4",
    "decision_undo_of_uuid_invalid",
    "decision_undo_target_required",
    "decision_undo_target_unexpected",
    "decision_uuid_invalid",
    "decision_uuid_payload_mismatch",
    "decision_variant_target_invalid",
    "decision_vs_decision",
    "dependency_missing_central",
    "duplicate_product_candidate",
    "dependency_missing_local",
    "device_counter_invalid",
    "device_counter_not_increasing",
    "device_counter_not_monotonic",
    "device_counter_reused",
    "device_id_invalid",
    "device_id_mismatch",
    "device_identity_unbound_requires_manual_claim",
    "device_management_invalid",
    "device_mismatch_local",
    "device_not_registered",
    "device_operation_failed",
    "device_owner_mismatch",
    "device_registered",
    "device_registration_invalid",
    "device_revoked",
    "device_secret_mismatch",
    "device_secret_missing_local",
    "device_secret_required",
    "duplicate",
    "duplicate_alias_semantic",
    "duplicate_content",
    "duplicate_decision",
    "duplicate_event",
    "duplicate_idempotency_key",
    "duplicate_product_candidate",
    "duplicate_relationship_semantic",
    "duplicate_row_assertion",
    "duplicate_without_revision",
    "entity_type_unsupported",
    "entity_uuid_invalid",
    "event_not_object",
    "event_too_large",
    "event_uuid_duplicate_in_batch",
    "event_uuid_invalid",
    "event_uuid_payload_mismatch",
    "events_count_invalid",
    "events_rejected",
    "events_conflict",
    "eye_identity_conflict_open_failed",
    "forbidden_field",
    "forbidden_field:source_local",
    "gateway_batch_invalid",
    "gateway_internal_error",
    "gateway_unavailable",
    "human_review",
    "identity_push_ack_incoherent",
    "identity_push_code_incoherent",
    "identity_push_conflict_incoherent",
    "identity_push_counts_incoherent",
    "identity_push_extra_incoherent",
    "identity_push_recoverable_incoherent",
    "identity_push_rejected_incoherent",
    "identity_push_response_invalid",
    "identity_push_response_not_persisted",
    "identity_push_results_incoherent",
    "identity_rate_limited",
    "identity_state_downgrade",
    "identity_state_upgrade_without_decision",
    "identity_sync_disabled",
    "identity_mode_off",
    "identity_sync_not_implemented",
    "invalid_payload_local",
    "json_invalid",
    "legacy_invalid",
    "merge_suspended_until_c4",
    "mode_changed",
    "mode_or_primary_changed",
    "occurred_at_invalid",
    "other",
    "other_error_code",
    "outcome_unknown",
    "payload_not_object",
    "payload_too_deep",
    "primary_claim_denied",
    "primary_confirmation_required",
    "primary_device_mismatch",
    "primary_device_required",
    "primary_transferred",
    "primary_revoke_requires_transfer_or_confirm",
    "product_brand_invalid",
    "product_base_unit_invalid",
    "product_category_invalid",
    "product_content_unit_invalid",
    "product_change_status_mismatch",
    "product_content_quantity_invalid",
    "product_flavor_invalid",
    "product_identity_not_confirmed",
    "product_identity_state_invalid",
    "product_merged_into_invalid",
    "product_merged_into_unexpected",
    "product_name_invalid",
    "product_normalized_name_not_canonical",
    "product_pieces_invalid",
    "product_reference_missing",
    "product_sale_unit_invalid",
    "product_reference_provenance_unverified",
    "product_referenced_by_confirmed_invalid",
    "product_source_invalid",
    "product_source_provenance_invalid",
    "product_status_invalid",
    "product_subcategory_invalid",
    "product_unarchive",
    "product_unarchive_suspended_until_c4",
    "product_unmerge",
    "product_unmerge_suspended_until_c4",
    "product_uuid_mismatch",
    "provenance_missing_local",
    "push_claim_expired", "push_deadline_exceeded",
    "push_applied",
    "referenced_product_missing",
    "referenced_product_not_confirmed",
    "relationship_contradictory",
    "relationship_decided_at_invalid",
    "relationship_decision_fields_invalid",
    "relationship_endpoints_invalid",
    "relationship_provenance_invalid",
    "relationship_reference_missing",
    "relationship_status_not_syncable",
    "relationship_terminal_resurrection",
    "relationship_terminal_resurrection_suspended_until_c4",
    "relationship_terminal_without_base_revision",
    "relationship_type_invalid",
    "relationship_uuid_invalid",
    "relationship_variant_cycle",
    "row_assertion_contract_invalid",
    "row_assertion_divergent",
    "row_assertion_entity_uuid_mismatch",
    "row_assertion_fields_invalid",
    "row_assertion_identity_invalid",
    "row_assertion_invoice_hash_invalid",
    "row_assertion_key_invalid",
    "row_assertion_match_invalid",
    "row_assertion_not_reliable_applied",
    "row_assertion_product_not_central",
    "row_assertion_row_index_invalid",
    "row_assertion_row_key_mismatch",
    "row_assertion_row_not_central",
    "row_assertion_score_invalid",
    "row_assertion_supplier_code_normalized_mismatch",
    "row_assertion_supplier_code_pair_invalid",
    "row_assertion_suspended_until_c6",
    "row_assertions_suspended_until_c6",
    "sanitized_unknown",
    "shadow_device_not_registered_locally",
    "shadow_envelopes_failed",
    "shadow_summary_incoherent",
    "skipped_actor_mismatch",
    "supplier_key_weak",
    "sync_mode_invalid",
    "temporarily_unavailable",
    "terminal_without_base",
    "tombstone_payload_missing",
    "tombstone_payload_missing_local",
    "tracking_enabled_invalid",
    "tracking_product_uuid_invalid",
    "tracking_reference_missing",
    "undo_vs_later_decision",
    "unknown",
    "unknown_error",
    "unknown_error_code",
    "valid_dry_run",
})
_GATEWAY_HTTP_CODE_RE = re.compile(
    r"gateway_http_(?:400|401|403|404|405|408|409|410|413|415|422|425|"
    r"429|500|502|503|504)")
# Esito trasporto ignoto: il gateway potrebbe aver committato. Finché
# l'evento assegnato non viene riprovato/risolto, nessun primo invio nuovo
# può superarlo nel ledger monotono.
_UNKNOWN_OUTCOME_CODES = {
    "gateway_unavailable", "gateway_internal_error", "identity_rate_limited",
    "temporarily_unavailable", "push_claim_expired", "push_deadline_exceeded",
}
Transport = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


def _lower_uuid(value: Any) -> str:
    return str(value).strip().lower() if isinstance(value, str) else ""


def _canonical_uuid(value: Any) -> str | None:
    """UUID canonico lowercase; uppercase/malformato non è canonico."""
    return value if isinstance(value, str) and _valid_uuid(value) else None


def _entity_key(entity_type: Any, entity_uuid: Any) -> tuple[str, str]:
    return (str(entity_type or "").strip().lower(), _lower_uuid(entity_uuid))


def _bounded_json_value(value: Any, *, max_depth: int = _MAX_PAYLOAD_DEPTH,
                        max_nodes: int = _MAX_PAYLOAD_NODES) -> bool:
    """Struttura JSON bounded: niente surrogate, cicli, deep/huge.

    Iterativo: un payload corrotto annidato non deve far esplodere
    parser/hash/diagnostica con RecursionError o encode surrogate.
    """
    stack: list[tuple[Any, int]] = [(value, 0)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if nodes > max_nodes or depth > max_depth:
            return False
        if isinstance(item, str):
            if len(item) > _MAX_PAYLOAD_JSON_CHARS or any(
                    0xD800 <= ord(char) <= 0xDFFF for char in item):
                return False
        elif isinstance(item, dict):
            for key, child in item.items():
                if not isinstance(key, str) or len(key) > 256 or any(
                        0xD800 <= ord(char) <= 0xDFFF for char in key):
                    return False
                stack.append((child, depth + 1))
        elif isinstance(item, (list, tuple)):
            stack.extend((child, depth + 1) for child in item)
        elif item is None or isinstance(item, (bool, int, float)):
            if isinstance(item, float) and not math.isfinite(item):
                return False
        else:
            return False
    return True


def _json_depth_exceeds(raw: str, max_depth: int) -> bool:
    """Pre-scan bracket fuori stringa: json.loads deep non ricorre."""
    depth = 0
    in_string = False
    escaped = False
    for char in raw:
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char in "[{":
            depth += 1
            if depth > max_depth:
                return True
        elif char in "]}":
            depth = max(0, depth - 1)
    return False


def _loads_no_duplicates(raw: str) -> Any:
    def hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for key, value in pairs:
            if key in out:
                raise ValueError("duplicate_json_key")
            out[key] = value
        return out
    return json.loads(raw, object_pairs_hook=hook,
                      parse_constant=lambda value: (_ for _ in ()).throw(
                          ValueError("non_finite_json")))


def _parse_payload(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        if len(raw) > _MAX_PAYLOAD_JSON_CHARS or _json_depth_exceeds(
                raw, _MAX_PAYLOAD_DEPTH):
            return None
        try:
            parsed = _loads_no_duplicates(raw)
        except (TypeError, ValueError, RecursionError):
            return None
    else:
        parsed = raw
    if not isinstance(parsed, dict) or not _bounded_json_value(parsed):
        return None
    return parsed


_DB_RECOVERABLE_RE = re.compile(
    r"db_unique(?:_conflict)?"
    r"|db_constraint(?::(?:22001|22003|22007|22008|22P02|23502|23503|"
    r"23511|23514|23P01))?")
_TERMINAL_WITHOUT_BASE_CODES = {
    "terminal_without_base", "alias_terminal_without_base_revision",
    "relationship_terminal_without_base_revision",
}


def _is_recoverable_code(code: Any) -> bool:
    return isinstance(code, str) and (
        code in _RECOVERABLE_OUTCOME_CODES
        or code in _TERMINAL_WITHOUT_BASE_CODES
        or _DB_RECOVERABLE_RE.fullmatch(code) is not None)


def _is_sticky_code(code: Any) -> bool:
    return isinstance(code, str) and code in _STICKY_SUSPENDED_CODES


def _is_suspended_code(code: Any) -> bool:
    return isinstance(code, str) and code in _SUSPENDED_CODES


_FORBIDDEN_FIELD_RE = re.compile(r"forbidden_field:[a-z][a-z0-9_]{0,80}")


def _is_known_error_code(code: Any) -> bool:
    return isinstance(code, str) and bool(
        code in _KNOWN_ERROR_CODES
        or _FORBIDDEN_FIELD_RE.fullmatch(code)
        or _DB_RECOVERABLE_RE.fullmatch(code)
        or _GATEWAY_HTTP_CODE_RE.fullmatch(code))


def _sanitize_error_code(code: Any) -> str:
    # Template gateway forbidden_field:<campo>: bucket unico dichiarato,
    # stesso pattern in CSV/frontend; il campo grezzo non è vocabolario.
    if isinstance(code, str) and code.startswith("forbidden_field:"):
        return "forbidden_field"
    return code if _is_known_error_code(code) else "unknown"


def _sanitize_timestamp_value(value: Any) -> str | None:
    """Timestamp producer diagnostico: futuro oltre skew 5 minuti invalido."""
    if not isinstance(value, str) or not value.strip() or not _valid_timestamp(value.strip()):
        return None
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.astimezone(UTC) > datetime.now(UTC) + timedelta(minutes=5):
        return None
    return _timestamp(parsed)


def _clean_diagnostic_text(value: Any, limit: int = 120) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = "".join(
        char for char in value
        if unicodedata.category(char) not in {"Cf", "Cs"}
        and ord(char) >= 32 and ord(char) != 127)
    cleaned = re.sub(r"[\s\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+",
                     " ", cleaned).strip()[:limit]
    if cleaned[:1] in {"=", "+", "-", "@", "|", "%"}:
        cleaned = "'" + cleaned[:limit - 1]
    return cleaned or None


def _setting(db: Session, key: str) -> str | None:
    for pending in list(db.new) + list(db.dirty):
        if isinstance(pending, AppSetting) and pending.key == key:
            return pending.value
    row = db.execute(
        select(AppSetting.value).where(AppSetting.key == key),
        execution_options={"autoflush": False},
    ).scalar_one_or_none()
    return row


def _set_setting(db: Session, key: str, value: str) -> None:
    row = next((o for o in list(db.new) + list(db.dirty)
                if isinstance(o, AppSetting) and o.key == key), None)
    if row is None:
        row = db.get(AppSetting, key, execution_options={"autoflush": False})
    if row is None:
        db.add(AppSetting(key=key, value=value))
    else:
        row.value = value


def sync_mode_invalid(db: Session) -> bool:
    raw = _setting(db, SYNC_MODE_KEY)
    return raw is not None and raw not in VALID_SYNC_MODES


def get_sync_mode(db: Session) -> str:
    mode = _setting(db, SYNC_MODE_KEY) or "off"
    return mode if mode in VALID_SYNC_MODES else "off"


def get_device_id(db: Session, *, create: bool = False) -> str | None:
    value = (_setting(db, DEVICE_ID_KEY) or "").strip().lower()
    if _canonical_uuid(value):
        return value
    if not create:
        return None
    raw = (_setting(db, DEVICE_ID_KEY) or "").strip()
    if raw:
        # Seed legacy non canonico con evidenza outbox/primario: mai
        # sovrascrivere orfanando eventi; diagnostica mismatch dichiara.
        has_evidence = bool((_setting(db, PRIMARY_DEVICE_KEY) or "").strip()) or bool(
            db.scalar(select(func.count()).select_from(IdentityOutbox))) or bool(
            db.scalar(select(func.count()).select_from(IdentitySyncEntityState))) or any(
            (_setting(db, key) or "").strip() not in {"", "0"}
            for key in (DEVICE_COUNTER_KEY, SHIPPING_COUNTER_KEY,
                        DEVICE_SECRET_KEY, LAST_PUSH_KEY))
        if has_evidence:
            return None
    value = str(uuid.uuid4())
    _set_setting(db, DEVICE_ID_KEY, value)
    return value


def get_device_name(db: Session) -> str:
    return (_setting(db, DEVICE_NAME_KEY) or "PC Eye Supremo").strip()[:120] or "PC Eye Supremo"


def get_device_secret(db: Session, *, create: bool = False) -> str | None:
    value = (_setting(db, DEVICE_SECRET_KEY) or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{43,128}", value):
        return value
    if not create:
        return None
    value = secrets.token_urlsafe(48)
    _set_setting(db, DEVICE_SECRET_KEY, value)
    return value


def primary_status(db: Session) -> dict[str, Any]:
    device_id = get_device_id(db)
    raw_primary = (_setting(db, PRIMARY_DEVICE_KEY) or "").strip().lower()
    primary_device_id = raw_primary if _canonical_uuid(raw_primary) else None
    verified_device = (_setting(db, CENTRAL_PRIMARY_VERIFIED_DEVICE_KEY) or "").strip().lower()
    verified_at = _sanitize_timestamp_value(
        _setting(db, CENTRAL_PRIMARY_VERIFIED_AT_KEY))
    # Actor canonica unica: >120/controlli/formula non confermano il
    # primario per troncamento silenzioso del testo diagnostico.
    confirmed_by = _actor(_setting(db, PRIMARY_CONFIRMED_BY_KEY))
    confirmed_at = _sanitize_timestamp_value(_setting(db, PRIMARY_CONFIRMED_AT_KEY))
    primary_confirmed = bool(device_id and primary_device_id == device_id
                             and confirmed_by and confirmed_at)
    central_verified_raw = bool(device_id and verified_device == device_id)
    central_verified = bool(central_verified_raw and primary_confirmed and verified_at)
    verified_evidence = bool(verified_device or _setting(
        db, CENTRAL_PRIMARY_VERIFIED_AT_KEY))
    return {
        "device_id": device_id,
        "primary_device_id": primary_device_id,
        "primary_confirmed": primary_confirmed,
        "primary_confirmed_by": confirmed_by,
        "primary_confirmed_at": confirmed_at,
        "activation_blocked": not primary_confirmed,
        "central_primary_verified": central_verified,
        "central_primary_verified_mismatch": bool(
            verified_evidence and not central_verified),
        "central_primary_verified_at": verified_at if central_verified else None,
        "preparatory_until": "G1",
    }


def _clear_central_primary_verified(db: Session) -> None:
    db.info["identity_sync_suppress"] = True
    try:
        _set_setting(db, CENTRAL_PRIMARY_VERIFIED_DEVICE_KEY, "")
        _set_setting(db, CENTRAL_PRIMARY_VERIFIED_AT_KEY, "")
        db.commit()
    finally:
        db.info.pop("identity_sync_suppress", None)


def deactivate_primary_local(db: Session) -> dict[str, Any]:
    """Dopo transfer/revoke gateway: niente capture/diagnostica stale."""
    with identity_write_lock(db, expire=True):
        db.info["identity_sync_suppress"] = True
        try:
            _set_setting(db, SYNC_MODE_KEY, "off")
            _set_setting(db, PRIMARY_DEVICE_KEY, "")
            _set_setting(db, PRIMARY_CONFIRMED_BY_KEY, "")
            _set_setting(db, PRIMARY_CONFIRMED_AT_KEY, "")
            _set_setting(db, CENTRAL_PRIMARY_VERIFIED_DEVICE_KEY, "")
            _set_setting(db, CENTRAL_PRIMARY_VERIFIED_AT_KEY, "")
            _set_setting(db, PRIMARY_CLAIM_PENDING_KEY, "")
            db.commit()
        finally:
            db.info.pop("identity_sync_suppress", None)
    return sync_diagnostics(db)["central_identity_sync"]


def _reserve_counters(db: Session, count: int) -> None:
    """Riserva atomica di un blocco counter per snapshot O(n)."""
    if count <= 0:
        return
    pending_max = max(
        [int(o.device_counter or 0) for o in db.new if isinstance(o, IdentityOutbox)] or [0])
    outbox_max = db.execute(select(func.max(IdentityOutbox.device_counter)),
                            execution_options={"autoflush": False}).scalar_one_or_none()
    pending_max = max(pending_max, int(outbox_max or 0))
    row = db.execute(text(
        "UPDATE settings SET value = CAST(MAX(CAST(value AS INTEGER), :floor) + :count AS TEXT) "
        "WHERE key = :key RETURNING CAST(value AS INTEGER)"),
        {"key": DEVICE_COUNTER_KEY, "floor": pending_max, "count": count},
        execution_options={"autoflush": False}).scalar_one_or_none()
    if row is None:
        max_outbox = db.execute(select(func.max(IdentityOutbox.device_counter)),
                                execution_options={"autoflush": False}).scalar_one_or_none()
        end = max(pending_max, int(max_outbox or 0)) + count
        db.execute(text("INSERT OR IGNORE INTO settings(key, value) VALUES (:key, :value)"),
                   {"key": DEVICE_COUNTER_KEY, "value": str(end)},
                   execution_options={"autoflush": False})
        if _setting(db, DEVICE_COUNTER_KEY) != str(end):
            return _reserve_counters(db, count)
        row = end
    db.info["identity_sync_counter_reserve"] = [int(row) - count + 1, int(row)]


def _safe_counter_setting(db: Session, key: str) -> int:
    raw = _setting(db, key)
    if raw is None:
        return 0
    if not isinstance(raw, str) or not raw.isdigit() or len(raw) > 16:
        raise ValueError("counter_setting_invalid")
    value = int(raw)
    if value > MAX_SAFE_INTEGER:
        raise ValueError("counter_setting_invalid")
    return value


def _safe_max_counter(db: Session, column: str, where: str = "") -> int:
    from sqlalchemy import text as _t
    row = db.execute(_t(
        f"SELECT MAX({column}) FROM identity_outbox "
        f"WHERE typeof({column})='integer' AND {column} > 0 "
        f"AND {column} <= {MAX_SAFE_INTEGER} {where}"),
        execution_options={"autoflush": False}).scalar_one_or_none()
    return int(row or 0)


def _next_counter(db: Session) -> int:
    """Allocazione atomica SQLite: due sessioni non riusano lo stesso counter."""
    reserve = db.info.get("identity_sync_counter_reserve")
    if reserve and reserve[0] <= reserve[1]:
        value = int(reserve[0]); reserve[0] += 1
        return value
    # Oggetti pending nella stessa transazione: il massimo locale è il pavimento.
    _safe_counter_setting(db, DEVICE_COUNTER_KEY)
    pending_max = max(
        [o.device_counter for o in db.new if isinstance(o, IdentityOutbox)
         and _is_int(o.device_counter) and o.device_counter > 0] or [0])
    pending_max = max(pending_max, _safe_max_counter(db, "device_counter"))
    row = db.execute(
        text(
            "UPDATE settings SET value = CAST(MAX(CAST(value AS INTEGER), :floor) + 1 AS TEXT) "
            "WHERE key = :key RETURNING CAST(value AS INTEGER)"
        ),
        {"key": DEVICE_COUNTER_KEY, "floor": pending_max},
        execution_options={"autoflush": False},
    ).scalar_one_or_none()
    if row is None:
        current = max(pending_max, _safe_max_counter(db, "device_counter")) + 1
        db.execute(
            text("INSERT OR IGNORE INTO settings(key, value) VALUES (:key, :value)"),
            {"key": DEVICE_COUNTER_KEY, "value": str(current)},
            execution_options={"autoflush": False},
        )
        # Se un'altra sessione ha inserito nel frattempo, rialloca atomicamente.
        stored = _setting(db, DEVICE_COUNTER_KEY)
        if stored != str(current):
            return _next_counter(db)
        row = current
    # Allinea eventuale oggetto ORM già in sessione senza farlo riscrivere stale.
    for obj in list(db.new) + list(db.dirty):
        if isinstance(obj, AppSetting) and obj.key == DEVICE_COUNTER_KEY:
            obj.value = str(int(row))
    return int(row)


def _reserve_shipping_counters(db: Session, count: int) -> list[int]:
    """Riserva atomica counter di spedizione; floor su già spediti/legacy tentati."""
    if count <= 0:
        return []
    _safe_counter_setting(db, SHIPPING_COUNTER_KEY)
    floor = _safe_max_counter(db, "shipping_counter")
    legacy_floor = _safe_max_counter(
        db, "device_counter",
        "AND (attempts > 0 OR status IN "
        "('pushing','acked','conflict','dead_letter'))")
    floor = max(floor, legacy_floor)
    row = db.execute(text(
        "UPDATE settings SET value = CAST(MAX(CAST(value AS INTEGER), :floor) + :count AS TEXT) "
        "WHERE key = :key RETURNING CAST(value AS INTEGER)"),
        {"key": SHIPPING_COUNTER_KEY, "floor": floor, "count": count},
        execution_options={"autoflush": False}).scalar_one_or_none()
    if row is None:
        end = floor + count
        db.execute(text("INSERT OR IGNORE INTO settings(key, value) VALUES (:key, :value)"),
                   {"key": SHIPPING_COUNTER_KEY, "value": str(end)},
                   execution_options={"autoflush": False})
        if _setting(db, SHIPPING_COUNTER_KEY) != str(end):
            return _reserve_shipping_counters(db, count)
        row = end
    for obj in list(db.new) + list(db.dirty):
        if isinstance(obj, AppSetting) and obj.key == SHIPPING_COUNTER_KEY:
            obj.value = str(int(row))
    return list(range(int(row) - count + 1, int(row) + 1))


def _clean(value: Any, limit: int) -> str | None:
    """Testo bounded senza troncare in silenzio la provenienza.

    Oltre il limite conserva ``limit + 1`` caratteri: la validazione locale
    sospende l'evento invece di inviare un valore alterato.
    """
    if value is None:
        return None
    text = "".join(char for char in str(value)
                   if unicodedata.category(char) not in {"Cf", "Cs"})
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", text)
    text = re.sub(r"[\s\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+",
                  " ", text).strip()
    # Testo libero non deve diventare formula in export/UI: neutralizza
    # solo il prefisso pericoloso, senza alterare il resto dichiarato.
    if text[:1] in {"=", "+", "-", "@", "|", "%"}:
        text = "'" + text
    return text[:limit + 1] or None


def _actor(value: Any) -> str | None:
    """Actor canonica unica, allineata al gateway: ``strip().lower()``.

    Niente casefold/NFC: ``ß`` resta ``ß`` (ß×60 non collidono con s×120,
    ß×61 è valido con lunghezza 61 dopo lower) e sequenze decomposite
    restano distinte dalle precomposte. Controlli/Cf, prefisso formula
    (=+-@|) e lunghezza dopo lower >120 non sono mai un'identità:
    restituire None evita owner shipping che deadlockano la barriera o
    impersonano l'actor di push.
    """
    if not isinstance(value, str):
        return None
    actor = value.strip().lower()
    if not actor or len(actor) > 120 or actor[:1] in {"=", "+", "-", "@", "|", "%"}:
        return None
    if any(unicodedata.category(char) in {"Cc", "Cf"} or
           (char.isspace() and char != " ") for char in actor):
        return None
    return actor


def _actor_error(value: Any) -> str | None:
    """Codice validazione actor push/set_sync_mode, senza troncare."""
    if not isinstance(value, str) or not value.strip():
        return "actor_required" if value is None or isinstance(value, str) else "actor_invalid"
    if len(value.strip().lower()) > 120:
        return "actor_too_long"
    return None if _actor(value) else "actor_invalid"


def _shipping_actor(event: Any) -> str | None:
    """Owner shipping canonico; invalido/>120 = nessun owner dichiarato."""
    return _actor(getattr(event, "shipping_actor", None))


def _counter_key(event: Any) -> int:
    value = getattr(event, "device_counter", None)
    return value if _counter_ok(value, 1, MAX_SAFE_INTEGER) else 10**18


def _is_earlier(row: Any, event: Any) -> bool:
    """Earlier same-entity; counter corrotti = blocker dichiarato."""
    if row is event:
        return False
    if not _counter_ok(getattr(row, "device_counter", None), 1,
                       MAX_SAFE_INTEGER) \
            or not _counter_ok(getattr(event, "device_counter", None), 1,
                               MAX_SAFE_INTEGER):
        return True
    return row.device_counter < event.device_counter


def _attempts_value(event: Any) -> int:
    """Attempts raw corrotti = cap raggiunto, mai crash int()."""
    value = getattr(event, "attempts", None)
    return value if _counter_ok(value, 0, MAX_ATTEMPTS) else 8


def _is_tombstone_payload(entity_type: str, payload: dict[str, Any]) -> bool:
    """Chiusura terminale esente da referente (mirror gateway)."""
    if entity_type == "alias":
        return _enum_ok(payload.get("status"), {"superseded", "expired", "rejected"})
    if entity_type == "relationship":
        return _enum_ok(payload.get("status"), {"superseded", "expired"})
    if entity_type == "config":
        return all(payload.get(field) is None for field in (
            "display_name", "manufacturer", "category", "subcategory",
            "pieces_per_pack", "normalization_unit"))
    if entity_type == "tracking":
        return payload.get("enabled") is False
    return False


def _is_invalid_outcome_code(code: Any) -> bool:
    """Outcome invalid gateway: exact, *_invalid o *_invalid_* segmentato."""
    return isinstance(code, str) and (
        code == "invalid" or code.endswith("_invalid")
        or "_invalid_" in code)


def _number(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(Decimal(str(value)).quantize(Decimal("0.0001")))
    except Exception:  # noqa: BLE001 - payload fail-closed a valle
        return None
    return number if number == number and abs(number) != float("inf") else None


def _timestamp(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        # Timestamp locali legacy sono Europe/Rome, non UTC.
        try:
            from zoneinfo import ZoneInfo
            value = value.replace(tzinfo=ZoneInfo("Europe/Rome"))
        except Exception:  # noqa: BLE001
            value = value.replace(tzinfo=UTC)
    utc = value.astimezone(UTC)
    return f"{utc.year:04d}-{utc.month:02d}-{utc.day:02d}T{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d}Z"


def _valid_partita_iva(value: str) -> bool:
    if not re.fullmatch(r"\d{11}", value) or value == "0" * 11:
        return False
    total = 0
    for index, char in enumerate(value[:10]):
        digit = int(char)
        if index % 2:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return (10 - total % 10) % 10 == int(value[10])


def _valid_codice_fiscale(value: str) -> bool:
    if re.fullmatch(r"\d{11}", value):
        return _valid_partita_iva(value)
    if not re.fullmatch(r"[A-Z]{6}\d{2}[A-EHLMPRST]\d{2}[A-Z]\d{3}[A-Z]", value):
        return False
    odd = dict(zip("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
                   [1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 2, 4, 18, 20, 11, 3, 6, 8, 12, 14, 16, 10, 22, 25, 24, 23]))
    total = 0
    for index, char in enumerate(value[:15]):
        total += odd[char] if index % 2 == 0 else (int(char) if char.isdigit() else ord(char) - 65)
    return chr(65 + total % 26) == value[15]


def supplier_key(supplier: Supplier | None) -> tuple[str | None, bool]:
    """Chiave fornitore centrale: P.IVA/CF validi, altrimenti nome debole.

    Una stringa lunga ma non valida non diventa mai chiave forte: due
    fornitori omonimi con P.IVA errata restano deboli e fail-closed.
    """
    if supplier is None:
        return None, False
    piva = re.sub(r"[^A-Z0-9]", "", str(supplier.partita_iva or "").upper())
    if piva.startswith("IT"):
        piva = piva[2:]
    if _valid_partita_iva(piva):
        return piva, False
    cf = re.sub(r"[^A-Z0-9]", "", str(supplier.codice_fiscale or "").upper())
    if _valid_codice_fiscale(cf):
        return cf, False
    folded = str(supplier.ragione_sociale or "").replace("ß", "ss").replace("ẞ", "ss")
    tokens = normalize_text(folded).split()
    legal_sequences = (
        ("societa", "cooperativa", "sociale"), ("s", "c", "a", "r", "l"),
        ("societa", "cooperativa"), ("cooperativa", "sociale"),
        ("s", "a", "p", "a"), ("s", "r", "l", "s"), ("s", "a", "r", "l"),
        ("g", "m", "b", "h"), ("coop", "soc"), ("soc", "coop"),
        ("s", "r", "l"), ("s", "p", "a"), ("s", "a", "s"),
        ("s", "n", "c"), ("s", "s"),
    )
    legal_tokens = {
        "srl", "spa", "sas", "snc", "srls", "sapa", "scarl", "ss",
        "unipersonale", "cooperativa", "gmbh", "sarl", "eurl", "bv", "nv",
        "ltd", "limited", "inc", "llc", "plc", "oy", "ab", "sa", "sl", "slu",
    }
    for sequence in (("societa", "cooperativa", "sociale"),
                     ("cooperativa", "sociale"), ("societa", "cooperativa")):
        if len(tokens) >= len(sequence) and tuple(tokens[:len(sequence)]) == sequence:
            tokens = tokens[len(sequence):]
            break
    removed_legal = False
    while len(tokens) > 1:
        size = 0
        for sequence in legal_sequences:
            if len(tokens) > len(sequence) and tuple(tokens[-len(sequence):]) == sequence:
                size = len(sequence)
                break
        if not size and tokens[-1] in legal_tokens:
            size = 1
        if size:
            removed_legal = True
            tokens = tokens[:-size]
            continue
        if len(tokens) > 2 and tokens[-2:] == ["e", "c"]:
            tokens = tokens[:-2]
            continue
        if removed_legal and len(tokens) > 1 and tokens[-1] == "c":
            tokens = tokens[:-1]
            continue
        break
    name = " ".join(tokens).strip()
    # VAT estera non verificata resta debole per nome, dichiarato.
    return (f"name:{name}", True) if name and len(name) <= 155 else (None, True)

def row_assertion_entity_uuid(row_key: str, product_uuid: str, invoice_source_hash: str) -> str:
    """Replica esatta di ``rowAssertionEntityUuid`` del validatore C1."""
    data = f"identity-sync-v1|row_assertion|{invoice_source_hash}|{row_key}|{product_uuid}".encode()
    def fnv(seed: int) -> int:
        h = seed
        for byte in data:
            h ^= byte
            h = (h * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
        return h
    hexed = list(f"{fnv(0xCBF29CE484222325):016x}{fnv(0x84222325CBF29CE4):016x}")
    hexed[12] = "5"
    hexed[16] = format((int(hexed[16], 16) & 0x3) | 0x8, "x")
    h = "".join(hexed)
    return f"{h[:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:]}"


def _by_id(db: Session, model: type, ident: int | None):
    if not ident:
        return None
    cache = db.info.get("identity_sync_payload_cache")
    if isinstance(cache, dict) and (model, ident) in cache:
        return cache[(model, ident)]
    # Prima gli oggetti nuovi/dirty della stessa transazione (id non ancora
    # assegnato o non ancora flushata la relazione), poi il DB.
    for obj in list(db.new) + list(db.dirty):
        if isinstance(obj, model) and getattr(obj, "id", None) == ident:
            return obj
    return db.get(model, ident, execution_options={"autoflush": False})


def _product_uuid(db: Session, product_id: int | None) -> str | None:
    product = _by_id(db, Product, product_id)
    return str(product.uuid).lower() if product is not None and product.uuid else None


def product_payload(db: Session, product: Product, *, referenced: bool = False) -> dict[str, Any] | None:
    if not product.uuid or not (product.nome_canonico or "").strip():
        return None
    if product.status not in {"active", "archived", "merged"}:
        return None
    if product.identity_state not in {"confirmed", "provisional", "legacy"}:
        return None
    if product.identity_state != "confirmed" and not referenced:
        return None
    merged_uuid = _product_uuid(db, product.merged_into_id) if product.status == "merged" else None
    if product.status == "merged" and (not merged_uuid or merged_uuid == str(product.uuid).lower()):
        return None
    source = _clean(product.source, 80)
    if source and source.lower() == "local":
        source = "legacy_product"
    return {
        "product_uuid": str(product.uuid).lower(),
        "canonical_name": _clean(product.nome_canonico, 500),
        "normalized_name": _clean(normalize_text(product.nome_canonico), 500),
        "category": _clean(product.categoria, 160),
        "subcategory": _clean(product.sottocategoria, 160),
        "brand": _clean(product.marca, 160),
        "flavor": _clean(product.gusto, 160),
        "content_quantity": _number(product.contenuto_quantita),
        "content_unit": _clean(product.contenuto_unita, 30),
        "pieces_per_pack": _number(product.pezzi_confezione),
        "sale_unit": _clean(product.unita_vendita, 30),
        "base_unit": _clean(product.unita_base, 30),
        "status": product.status,
        "merged_into_uuid": merged_uuid,
        "identity_state": product.identity_state,
        "referenced_by_confirmed": bool(referenced or product.identity_state == "confirmed"),
        "source": source,
    }


def alias_payload(db: Session, alias: ProductAlias, *, status_override: str | None = None) -> dict[str, Any] | None:
    status = status_override or alias.status
    if status not in {"confirmed", "rejected", "superseded", "expired"} or not alias.uuid:
        return None
    product_uuid = _product_uuid(db, alias.product_id)
    if not product_uuid:
        return None
    if alias.scope not in {"global", "supplier"}:
        return None
    scope = alias.scope
    if scope == "global" and (alias.supplier_id or alias.supplier_code):
        return None
    if scope == "supplier" and not alias.supplier_id:
        return None
    key, weak = (None, False)
    code = _clean(alias.supplier_code, 160)
    if scope == "supplier":
        key, weak = supplier_key(_by_id(db, Supplier, alias.supplier_id))
        if not key:
            return None
    else:
        code = None
    return {
        "alias_uuid": str(alias.uuid).lower(),
        "product_uuid": product_uuid,
        "scope": scope,
        "supplier_key": key,
        "supplier_key_weak": weak,
        "description": _clean(alias.descrizione, 1000),
        "normalized": _clean(normalize_text(alias.descrizione or ""), 1000),
        "supplier_code": code,
        "supplier_code_normalized": normalize_supplier_code(code) if code else None,
        "status": status,
        "method": (_clean(alias.method, 80) or None) and _clean(alias.method, 80).lower(),
        "decided_by": _actor(alias.decided_by),
        "decided_at": _timestamp(alias.decided_at),
        "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
        "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
    }


def relationship_payload(db: Session, rel: ProductRelationship, *, status_override: str | None = None) -> dict[str, Any] | None:
    status = status_override or rel.status
    if status not in {"confirmed", "superseded", "expired"} or not rel.uuid:
        return None
    source, target = _product_uuid(db, rel.source_product_id), _product_uuid(db, rel.target_product_id)
    if not source or not target or source == target:
        return None
    return {
        "relationship_uuid": str(rel.uuid).lower(),
        "source_uuid": source,
        "target_uuid": target,
        "relation_type": rel.relation_type,
        "status": status,
        "method": (_clean(rel.method, 80) or None) and _clean(rel.method, 80).lower(),
        "decided_by": _actor(rel.decided_by),
        "decided_at": _timestamp(rel.decided_at),
    }


def _summary(db: Session, raw: str | None, decision: ProductMatchDecision) -> dict[str, Any] | None:
    """Snapshot ridotto allowlist: UUID/enum/numeri, mai testo libero/id locali."""
    if not isinstance(raw, str) or len(raw) > 1_000_000 or _json_depth_exceeds(raw, 32):
        parsed = None
    else:
        try:
            parsed = _loads_no_duplicates(raw or "null")
        except (TypeError, ValueError, RecursionError):
            parsed = None
        if parsed is not None and not _bounded_json_value(
                parsed, max_depth=32, max_nodes=10_000):
            parsed = None
    # Shape reale product_review: after={summary,snapshot}, before=snapshot
    # {products,aliases,relationships,matches,settings}. Estrai solo enum/
    # UUID allowlist, mai testo libero.
    if isinstance(parsed, dict) and isinstance(parsed.get("summary"), dict):
        merged = dict(parsed["summary"])
        snapshot = parsed.get("snapshot") if isinstance(parsed.get("snapshot"), dict) else {}
        for section in ("products", "aliases", "relationships"):
            items = snapshot.get(section)
            if isinstance(items, list) and items and isinstance(items[0], dict):
                for key in ("status", "identity_state", "relation_type", "scope", "method"):
                    merged.setdefault(key, items[0].get(key))
        parsed = merged
    elif isinstance(parsed, dict) and any(k in parsed for k in ("products", "aliases", "relationships", "matches")):
        merged: dict[str, Any] = {}
        for section in ("products", "aliases", "relationships"):
            items = parsed.get(section)
            if isinstance(items, list) and items and isinstance(items[0], dict):
                for key in ("status", "identity_state", "relation_type", "scope", "method"):
                    merged.setdefault(key, items[0].get(key))
        parsed = merged
    out: dict[str, Any] = {}
    allowed = {
        "status": {"active", "archived", "merged", "confirmed", "rejected", "superseded", "expired", "suggested"},
        "identity_state": {"confirmed", "provisional", "legacy"},
        "match_status": {"confirmed", "auto_high", "suggested", "conflict", "rejected", "superseded", "expired", "unmatched"},
        "match_band": {"confirmed", "auto_high", "suggested_high", "suggested_medium", "suggested_low", "variant_candidate", "conflict", "unmatched"},
        "relation_type": {"variant_of", "not_same"},
        "scope": {"global", "supplier"},
        "action": _HUMAN_ACTIONS,
    }
    if isinstance(parsed, dict):
        for key, values in allowed.items():
            value = parsed.get(key)
            if isinstance(value, str) and value in values:
                out[key] = value
        method = parsed.get("method")
        if isinstance(method, str) and re.fullmatch(r"[A-Za-z0-9_:-]{1,80}", method):
            out["method"] = method.lower()
        unit = parsed.get("normalization_unit")
        if isinstance(unit, str) and re.fullmatch(r"[A-Za-z0-9_/-]{1,30}", unit):
            out["normalization_unit"] = unit.lower()
        score = _number(parsed.get("score"))
        if score is not None and 0 <= score <= 1:
            out["score"] = score
        pieces = _number(parsed.get("pieces_per_pack"))
        if pieces is not None and 0.0001 <= pieces <= 1_000_000:
            out["pieces_per_pack"] = pieces
        if isinstance(parsed.get("enabled"), bool):
            out["enabled"] = parsed["enabled"]
        conflict_id = parsed.get("conflict_id")
        if isinstance(conflict_id, int) and not isinstance(conflict_id, bool) \
                and 1 <= conflict_id <= MAX_SAFE_INTEGER:
            out["conflict_id"] = conflict_id
        # UUID storici dichiarati nello snapshot: mai sostituirli con lo
        # stato corrente (before/after devono restare distinguibili).
        for key in ("product_uuid", "related_product_uuid", "alias_uuid"):
            value = parsed.get(key)
            if isinstance(value, str):
                try:
                    parsed_uuid = uuid.UUID(value.strip().lower())
                except ValueError:
                    continue
                if _valid_uuid(str(parsed_uuid)) and str(parsed_uuid) == value.strip().lower():
                    out[key] = str(parsed_uuid)
    product_uuid = _product_uuid(db, decision.product_id)
    related_uuid = _product_uuid(db, decision.related_product_id)
    alias = _by_id(db, ProductAlias, decision.alias_id)
    if product_uuid and "product_uuid" not in out:
        out["product_uuid"] = product_uuid
    if related_uuid and "related_product_uuid" not in out:
        out["related_product_uuid"] = related_uuid
    if alias is not None and alias.uuid and "alias_uuid" not in out:
        out["alias_uuid"] = str(alias.uuid).lower()
    return out or None


def decision_payload(db: Session, decision: ProductMatchDecision) -> dict[str, Any] | None:
    if decision.action not in _HUMAN_ACTIONS or not decision.uuid:
        return None
    actor = _actor(decision.actor)
    if not actor or actor in {"system", "migration", "matcher", "auto", "automatic", "unknown", "ai", "agent", "n/a", "none", "legacy", "import"}:
        return None
    if decision.action == "resolve_conflict" \
            and _decision_conflict_id(decision) is None:
        # Risoluzione di un conflitto solo locale (inbox/outbox senza
        # conflict_id centrale): resta decisione storica locale, non è un
        # evento sincronizzabile (il gateway richiede il conflict_id).
        return None
    undo_uuid = None
    if decision.action == "undo":
        target = _by_id(db, ProductMatchDecision, decision.undo_of_id)
        undo_uuid = str(target.uuid).lower() if target is not None and target.uuid else None
        if not undo_uuid:
            return None
    product_uuid = _product_uuid(db, decision.product_id)
    related_uuid = _product_uuid(db, decision.related_product_id)
    if decision.action in {"create_product", "create_product_assign", "archive", "unarchive", "merge"} and not product_uuid:
        return None
    if decision.action == "merge" and (not related_uuid or related_uuid == product_uuid):
        return None
    alias = _by_id(db, ProductAlias, decision.alias_id)
    idempotency = decision.idempotency_key
    if idempotency and not re.fullmatch(r"[A-Za-z0-9:_-]{1,200}", idempotency):
        idempotency = "sha256:" + hashlib.sha256(idempotency.encode("utf-8", "surrogatepass")).hexdigest()
    return {
        "decision_uuid": str(decision.uuid).lower(),
        "idempotency_key": idempotency,
        "action": decision.action,
        "actor": actor,
        "source_key": hashlib.sha256(decision.source_key.encode("utf-8", "surrogatepass")).hexdigest() if decision.source_key else None,
        "product_uuid": product_uuid,
        "related_product_uuid": related_uuid,
        "alias_uuid": str(alias.uuid).lower() if alias is not None and alias.uuid else None,
        "before_summary": _summary(db, decision.before_json, decision),
        "after_summary": _summary(db, decision.after_json, decision),
        "undo_of_uuid": undo_uuid,
        "conflict_id": _decision_conflict_id(decision),
    }


def _decision_conflict_id(decision: ProductMatchDecision) -> int | None:
    """conflict_id centrale dichiarato negli snapshot ridotti (C4).

    Solo ``resolve_conflict`` lo porta: viene letto dall'after snapshot
    locale (unico posto dove la decisione di risoluzione lo dichiara),
    mai inventato. Per le altre azioni resta ``None`` come da contratto.
    """
    if decision.action != "resolve_conflict":
        return None
    for raw in (decision.after_json, decision.before_json):
        if not isinstance(raw, str):
            continue
        try:
            parsed = _loads_no_duplicates(raw)
        except (TypeError, ValueError, RecursionError):
            continue
        if isinstance(parsed, dict):
            summary = parsed.get("summary") if isinstance(parsed.get("summary"), dict) else parsed
            value = summary.get("conflict_id") if isinstance(summary, dict) else None
            if isinstance(value, int) and not isinstance(value, bool) \
                    and 1 <= value <= MAX_SAFE_INTEGER:
                return value
    return None


def config_payload(db: Session, config: ProductConfig) -> dict[str, Any] | None:
    product_uuid = _product_uuid(db, config.product_id)
    if not product_uuid:
        return None
    return {
        "product_uuid": product_uuid,
        "display_name": _clean(config.display_name, 500),
        "manufacturer": _clean(config.manufacturer, 240),
        "category": _clean(config.category, 160),
        "subcategory": _clean(config.subcategory, 160),
        "pieces_per_pack": _number(config.pieces_per_pack),
        "normalization_unit": _clean(config.normalization_unit, 30),
    }


def tracking_payload(db: Session, tracking: ProductTracking) -> dict[str, Any] | None:
    product_uuid = _product_uuid(db, tracking.product_id)
    return {"product_uuid": product_uuid, "enabled": bool(tracking.enabled)} if product_uuid else None


def row_assertion_payload(db: Session, match: InvoiceRowMatch) -> dict[str, Any] | None:
    # Solo identità applicata affidabile in on: suggerito/shadow mai sync.
    if match.status not in {"confirmed", "auto_high"}:
        return None
    if get_product_identity_mode(db) != "on":
        return None
    product = _by_id(db, Product, match.product_id)
    row = _by_id(db, InvoiceRow, match.invoice_row_id)
    if product is None or row is None or product.identity_state != "confirmed" or product.status != "active":
        return None
    invoice = _by_id(db, Invoice, row.invoice_id)
    source_hash = _clean(invoice.hash_file if invoice else None, 200)
    if not source_hash or not re.fullmatch(r"[A-Za-z0-9:_-]{8,200}", source_hash):
        return None
    # row_index stabile: posizione della riga nella fattura per id locale.
    # Le righe centrali C6 useranno lo stesso ordine di upsert; senza hash
    # fattura l'asserzione resta locale (fail-closed, dichiarata).
    row_ids = list(db.execute(
        select(InvoiceRow.id).where(InvoiceRow.invoice_id == row.invoice_id).order_by(InvoiceRow.id),
        execution_options={"autoflush": False},
    ).scalars())
    if row.id not in row_ids:
        return None
    row_index = row_ids.index(row.id)
    code = _clean(row.codice_articolo_fornitore, 160)
    return {
        "row_key": f"{source_hash}:{row_index}",
        "invoice_source_hash": source_hash,
        "row_index": row_index,
        "product_uuid": str(product.uuid).lower(),
        "mode": "on",
        "reliable": True,
        "applied": True,
        "match_status": match.status,
        "match_band": match.status,
        "match_method": _clean(match.method, 80),
        "match_score": _number(match.score),
        "identity_state": "confirmed",
        "product_status": "active",
        "contract_version": "product-identity-v1",
        "supplier_code": code,
        "supplier_code_normalized": normalize_supplier_code(code) if code else None,
    }


def _entity_uuid(entity_type: str, payload: dict[str, Any]) -> str:
    if entity_type == "product":
        return _lower_uuid(payload["product_uuid"])
    if entity_type == "alias":
        return _lower_uuid(payload["alias_uuid"])
    if entity_type == "relationship":
        return _lower_uuid(payload["relationship_uuid"])
    if entity_type == "decision":
        return _lower_uuid(payload["decision_uuid"])
    if entity_type in {"config", "tracking"}:
        return _lower_uuid(payload["product_uuid"])
    return row_assertion_entity_uuid(payload["row_key"], payload["product_uuid"], payload["invoice_source_hash"])


def _change_type(entity_type: str, payload: dict[str, Any]) -> str:
    if entity_type == "product":
        status = payload.get("status")
        return {"archived": "archive", "merged": "merge"}.get(status, "upsert") if isinstance(status, str) else "upsert"
    if entity_type == "decision":
        action = payload.get("action")
        return {"undo": "undo", "resolve_conflict": "conflict_resolved"}.get(action, "decision") if isinstance(action, str) else "decision"
    return "upsert"


def _payload_hash(payload: dict[str, Any]) -> str:
    """Hash payload bounded; corrotto = mismatch stabile, mai crash."""
    if not isinstance(payload, dict) or not _bounded_json_value(payload):
        return ""
    try:
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode()
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError):
        return ""
    return hashlib.sha256(raw).hexdigest()


def _state(db: Session, entity_type: str, entity_uuid: str) -> IdentitySyncEntityState | None:
    key = _entity_key(entity_type, entity_uuid)
    cache = db.info.get("identity_sync_state_cache")
    if isinstance(cache, dict):
        return cache.get(key)
    rows = list(db.scalars(select(IdentitySyncEntityState).where(
        IdentitySyncEntityState.entity_type == key[0],
        func.lower(IdentitySyncEntityState.entity_uuid) == key[1]),
        execution_options={"autoflush": False}))
    if not rows:
        return None
    # Legacy uppercase/lowercase duplicati: vince ackato coerente con
    # revisione maggiore; revision testo/oltre max-safe non crasha né vince.
    return max(rows, key=_state_rank)


def _is_acked_state(state: IdentitySyncEntityState | None) -> bool:
    """Claim ackato grezzo (revision 1..max-safe); non basta da solo."""
    return bool(state is not None
                and isinstance(state.central_revision, int)
                and not isinstance(state.central_revision, bool)
                and 1 <= state.central_revision <= MAX_SAFE_INTEGER)


def _state_rank(state: Any) -> tuple[int, int]:
    revision = getattr(state, "central_revision", None)
    bounded = revision if _counter_ok(revision, 0, MAX_SAFE_INTEGER) else 0
    # _coherent_acked_payload è definita sotto: lookup a runtime.
    coherent = 1 if _coherent_acked_payload(state) is not None else 0
    # Revisione più alta vince anche se incoerente: mai evidence stantia
    # da una revisione precedente nascosta da claim più recente.
    return bounded, coherent


def _prefer_state(existing: Any, candidate: Any) -> Any:
    return candidate if existing is None \
        or _state_rank(candidate) > _state_rank(existing) else existing


def _bounded_revision(state: Any) -> int:
    revision = getattr(state, "central_revision", None)
    return revision if _counter_ok(revision, 0, MAX_SAFE_INTEGER) else 0


def _valid_uuid(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return bool(parsed.int) and str(parsed) == value and value[14] in "12345" and value[19] in "89ab"


def _text_ok(value: Any, limit: int, required: bool = False) -> bool:
    """Mirror isText gateway: \x00-\x1f/\x7f e prefisso formula invalidi.

    Così decided_by='=admin' è invalido locale sospeso dichiarato,
    non un dead-letter gateway dopo la spedizione. C1/surrogate sono
    invalidi in ogni testo producer; Cf resta ammesso nel testo libero
    ma mai in actor/decided_by (validati con _actor canonico).
    """
    if value is None:
        return not required
    if not isinstance(value, str) or len(value) > limit:
        return False
    if required and not value.strip():
        return False
    if value.strip()[:1] in {"=", "+", "-", "@", "|", "%"}:
        return False
    return not any(ord(char) < 32 or 127 <= ord(char) <= 159
                   or 0xD800 <= ord(char) <= 0xDFFF for char in value)


def _num_ok(value: Any, low: float, high: float) -> bool:
    return value is None or (isinstance(value, (int, float)) and not isinstance(value, bool)
                             and value == value and abs(value) != float("inf")
                             and low <= float(value) <= high)


def _valid_timestamp(value: Any) -> bool:
    """Forma canonica gateway: T, secondi, fraction 1-6, offset <=14:00."""
    if not isinstance(value, str):
        return False
    match = re.fullmatch(
        r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})"
        r"(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})", value)
    if not match:
        return False
    year, month, day, hour, minute, second = map(int, match.groups()[:6])
    offset = match.group(8)
    if offset != "Z":
        off_h, off_m = map(int, offset[1:].split(":"))
        if off_h > 14 or off_m > 59 or (off_h == 14 and off_m):
            return False
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if not 2000 <= year <= 2100 or hour > 23 or minute > 59 or second > 59:
        return False
    utc = parsed.astimezone(UTC)
    return utc >= datetime(2000, 1, 1, tzinfo=UTC) and \
        utc <= datetime.now(UTC) + timedelta(days=1)


_PAYLOAD_FIELDS = {
    "product": {"product_uuid", "canonical_name", "normalized_name", "category", "subcategory", "brand", "flavor", "content_quantity", "content_unit", "pieces_per_pack", "sale_unit", "base_unit", "status", "merged_into_uuid", "identity_state", "referenced_by_confirmed", "source"},
    "alias": {"alias_uuid", "product_uuid", "scope", "supplier_key", "supplier_key_weak", "description", "normalized", "supplier_code", "supplier_code_normalized", "status", "method", "decided_by", "decided_at", "valid_from", "valid_to"},
    "relationship": {"relationship_uuid", "source_uuid", "target_uuid", "relation_type", "status", "method", "decided_by", "decided_at"},
    "decision": {"decision_uuid", "idempotency_key", "action", "actor", "source_key", "product_uuid", "related_product_uuid", "alias_uuid", "before_summary", "after_summary", "undo_of_uuid", "conflict_id"},
    "config": {"product_uuid", "display_name", "manufacturer", "category", "subcategory", "pieces_per_pack", "normalization_unit"},
    "tracking": {"product_uuid", "enabled"},
    "row_assertion": {"row_key", "invoice_source_hash", "row_index", "product_uuid", "mode", "reliable", "applied", "match_status", "match_band", "match_method", "match_score", "identity_state", "product_status", "contract_version", "supplier_code", "supplier_code_normalized"},
}
_SUMMARY_FIELDS = {
    "product_uuid", "related_product_uuid", "alias_uuid", "status",
    "identity_state", "match_status", "match_band", "relation_type",
    "scope", "action", "method", "normalization_unit", "score",
    "revision", "base_revision", "conflict_id", "pieces_per_pack", "enabled",
}


def _canonical_actor_field(value: Any, *, required: bool = False) -> bool:
    """decided_by/actor payload: solo forma canonica producer esatta."""
    if value is None:
        return not required
    return isinstance(value, str) and value == _actor(value)


def _method_ok(value: Any) -> bool:
    return value is None or (isinstance(value, str)
                             and re.fullmatch(r"[a-z0-9_:-]{1,80}", value) is not None)


def _summary_ok(value: Any) -> bool:
    if value is None:
        return True
    if not isinstance(value, dict) or set(value) - _SUMMARY_FIELDS:
        return False
    enums = {
        "status": {"active", "archived", "merged", "confirmed", "rejected", "superseded", "expired", "suggested"},
        "identity_state": {"confirmed", "provisional", "legacy"},
        "match_status": {"confirmed", "auto_high", "suggested", "conflict", "rejected", "superseded", "expired", "unmatched"},
        "match_band": {"confirmed", "auto_high", "suggested_high", "suggested_medium", "suggested_low", "variant_candidate", "conflict", "unmatched"},
        "relation_type": {"variant_of", "not_same"},
        "scope": {"global", "supplier"},
        "action": _HUMAN_ACTIONS,
    }
    for key, item in value.items():
        if item is None:
            continue
        if key in {"product_uuid", "related_product_uuid", "alias_uuid"}:
            if not _valid_uuid(item): return False
        elif key in enums:
            if not _enum_ok(item, enums[key]): return False
        elif key == "method":
            if not _method_ok(item): return False
        elif key == "normalization_unit":
            if not isinstance(item, str) or not re.fullmatch(r"[a-z0-9_/-]{1,30}", item): return False
        elif key == "score":
            if not _num_ok(item, 0, 1): return False
        elif key in {"revision", "base_revision"}:
            if not _counter_ok(item, 0, MAX_SAFE_INTEGER): return False
        elif key == "conflict_id":
            if not _counter_ok(item, 1, MAX_SAFE_INTEGER): return False
        elif key == "pieces_per_pack":
            if not _num_ok(item, 0.0001, 1_000_000): return False
        elif key == "enabled" and not isinstance(item, bool):
            return False
    return True


def _local_invalid_code(entity_type: str, payload: dict[str, Any]) -> str | None:
    """Mirror fail-closed del validatore gateway sulla shape producer reale."""
    bad = "invalid_payload_local"
    if not isinstance(payload, dict) or not _bounded_json_value(payload):
        return bad
    allowed = _PAYLOAD_FIELDS.get(entity_type) if isinstance(entity_type, str) else None
    if allowed is None or set(payload) - allowed:
        return bad
    if entity_type == "product":
        if not _valid_uuid(payload.get("product_uuid")): return bad
        if not _text_ok(payload.get("canonical_name"), 500, True): return bad
        if not _text_ok(payload.get("normalized_name"), 500, True): return bad
        if payload.get("normalized_name") != normalize_text(str(payload.get("canonical_name") or "")): return bad
        for field in ("category", "subcategory", "brand", "flavor"):
            if not _text_ok(payload.get(field), 160): return bad
        if not _num_ok(payload.get("content_quantity"), 0.0001, 1_000_000): return bad
        pieces = payload.get("pieces_per_pack")
        if pieces is not None and (not _num_ok(pieces, 1, 1_000_000) or float(pieces) != int(float(pieces))): return bad
        for field in ("content_unit", "sale_unit", "base_unit"):
            if not _text_ok(payload.get(field), 30): return bad
        if not _enum_ok(payload.get("status"), {"active", "archived", "merged"}): return bad
        if not _enum_ok(payload.get("identity_state"), {"confirmed", "provisional", "legacy"}): return bad
        if "referenced_by_confirmed" in payload and not isinstance(payload.get("referenced_by_confirmed"), bool): return bad
        if payload.get("identity_state") != "confirmed" and payload.get("referenced_by_confirmed") is not True: return bad
        if payload.get("status") == "merged":
            if not _valid_uuid(payload.get("merged_into_uuid")) or payload.get("merged_into_uuid") == payload.get("product_uuid"): return bad
        elif payload.get("merged_into_uuid") is not None: return bad
        if not _text_ok(payload.get("source"), 80) or payload.get("source") == "local": return bad
        if payload.get("identity_state") == "confirmed" and payload.get("source") is not None and not _enum_ok(payload.get("source"), {"review_queue", "human_review", "legacy_product", "legacy_group"}): return bad
        return None
    if entity_type == "alias":
        if not _valid_uuid(payload.get("alias_uuid")) or not _valid_uuid(payload.get("product_uuid")): return bad
        if not _enum_ok(payload.get("scope"), {"global", "supplier"}): return bad
        if payload.get("scope") == "supplier":
            key = payload.get("supplier_key")
            if not _text_ok(key, 160, True): return bad
            weak = str(key).startswith("name:")
            if weak:
                name = str(key)[5:]
                if not name or name != normalize_text(name) or (name.split() and name.split()[-1] in _LEGAL_FORMS) or name.endswith((" soc coop", " cooperativa sociale", " e c")): return bad
            elif not (_valid_partita_iva(str(key)) or _valid_codice_fiscale(str(key))): return bad
            if not isinstance(payload.get("supplier_key_weak"), bool) or payload.get("supplier_key_weak") is not weak: return bad
        elif payload.get("supplier_key") is not None or payload.get("supplier_key_weak") not in (None, False): return bad
        if not _text_ok(payload.get("description"), 1000, True): return bad
        if not _text_ok(payload.get("normalized"), 1000, True): return bad
        if payload.get("normalized") != normalize_text(str(payload.get("description") or "")): return bad
        if not _text_ok(payload.get("supplier_code"), 160) or not _text_ok(payload.get("supplier_code_normalized"), 160): return bad
        if payload.get("scope") == "global" and (payload.get("supplier_code") is not None or payload.get("supplier_code_normalized") is not None): return bad
        if (payload.get("supplier_code") is None) != (payload.get("supplier_code_normalized") is None): return bad
        if payload.get("supplier_code") is not None and normalize_supplier_code(str(payload["supplier_code"])) != payload.get("supplier_code_normalized"): return bad
        if not _enum_ok(payload.get("status"), {"confirmed", "rejected", "superseded", "expired"}): return bad
        if not _method_ok(payload.get("method")) or not _canonical_actor_field(payload.get("decided_by")): return bad
        for field in ("valid_from", "valid_to"):
            value = payload.get(field)
            if value is not None:
                if not isinstance(value, str): return bad
                try:
                    parsed_date = datetime.strptime(value, "%Y-%m-%d")
                except ValueError:
                    return bad
                if parsed_date.strftime("%Y-%m-%d") != value or not 1900 <= parsed_date.year <= 2100: return bad
        if payload.get("valid_from") and payload.get("valid_to") and payload["valid_from"] > payload["valid_to"]: return bad
        if payload.get("decided_at") is not None and not _valid_timestamp(payload.get("decided_at")): return bad
        return None
    if entity_type == "relationship":
        if not _valid_uuid(payload.get("relationship_uuid")): return bad
        if not _valid_uuid(payload.get("source_uuid")) or not _valid_uuid(payload.get("target_uuid")): return bad
        if payload.get("source_uuid") == payload.get("target_uuid"): return bad
        if not _enum_ok(payload.get("relation_type"), {"variant_of", "not_same"}): return bad
        if not _enum_ok(payload.get("status"), {"confirmed", "superseded", "expired"}): return bad
        if not _method_ok(payload.get("method")) or not _canonical_actor_field(payload.get("decided_by")): return bad
        if payload.get("decided_at") is not None and not _valid_timestamp(payload.get("decided_at")): return bad
        return None
    if entity_type == "decision":
        if not _valid_uuid(payload.get("decision_uuid")): return bad
        if not _enum_ok(payload.get("action"), _HUMAN_ACTIONS): return bad
        if not _canonical_actor_field(payload.get("actor"), required=True) or _enum_ok(payload.get("actor"), {"system", "matcher", "unknown"}): return bad
        if payload.get("idempotency_key") is not None and (not isinstance(payload.get("idempotency_key"), str) or not re.fullmatch(r"[A-Za-z0-9:_-]{1,200}", payload["idempotency_key"])): return bad
        if not _summary_ok(payload.get("before_summary")) or not _summary_ok(payload.get("after_summary")): return bad
        if payload.get("conflict_id") is not None and not _counter_ok(payload.get("conflict_id"), 1, MAX_SAFE_INTEGER): return bad
        if payload.get("action") == "resolve_conflict" and payload.get("conflict_id") is None: return bad
        if payload.get("action") != "resolve_conflict" and payload.get("conflict_id") is not None: return bad
        for field in ("product_uuid", "related_product_uuid", "alias_uuid", "undo_of_uuid"):
            if payload.get(field) is not None and not _valid_uuid(payload.get(field)): return bad
        if payload.get("action") == "undo" and not _valid_uuid(payload.get("undo_of_uuid")): return bad
        if payload.get("action") != "undo" and payload.get("undo_of_uuid") is not None: return bad
        if payload.get("source_key") is not None and (not isinstance(payload.get("source_key"), str) or not re.fullmatch(r"[a-f0-9]{64}", payload["source_key"])): return bad
        for summary in (payload.get("after_summary"),):
            if isinstance(summary, dict):
                if summary.get("action") is not None and summary.get("action") != payload.get("action"): return bad
                if summary.get("conflict_id") is not None and summary.get("conflict_id") != payload.get("conflict_id"): return bad
                for field in ("product_uuid", "related_product_uuid", "alias_uuid"):
                    ref = summary.get(field)
                    if ref is not None and ref not in {
                            payload.get("product_uuid"),
                            payload.get("related_product_uuid"),
                            payload.get("alias_uuid")}:
                        return bad
        return None
    if entity_type == "config":
        if not _valid_uuid(payload.get("product_uuid")): return bad
        if not _text_ok(payload.get("display_name"), 500) or not _text_ok(payload.get("manufacturer"), 240): return bad
        if not _text_ok(payload.get("category"), 160) or not _text_ok(payload.get("subcategory"), 160): return bad
        if not _text_ok(payload.get("normalization_unit"), 30): return bad
        if not _num_ok(payload.get("pieces_per_pack"), 0.0001, 1_000_000): return bad
        return None
    if entity_type == "tracking":
        if not _valid_uuid(payload.get("product_uuid")) or not isinstance(payload.get("enabled"), bool): return bad
        return None
    if entity_type == "row_assertion":
        if not _valid_uuid(payload.get("product_uuid")): return bad
        if not isinstance(payload.get("invoice_source_hash"), str) or not re.fullmatch(r"[A-Za-z0-9:_-]{8,200}", payload["invoice_source_hash"]): return bad
        if not _counter_ok(payload.get("row_index"), 0, 100_000): return bad
        if payload.get("row_key") != f"{payload['invoice_source_hash']}:{payload['row_index']}": return bad
        if payload.get("mode") != "on" or payload.get("reliable") is not True or payload.get("applied") is not True: return bad
        if not _enum_ok(payload.get("match_status"), {"confirmed", "auto_high"}) or payload.get("match_band") != payload.get("match_status"): return bad
        if payload.get("identity_state") != "confirmed" or payload.get("product_status") != "active": return bad
        if payload.get("contract_version") != "product-identity-v1": return bad
        if not _method_ok(payload.get("match_method")) or not _text_ok(payload.get("supplier_code"), 160) or not _text_ok(payload.get("supplier_code_normalized"), 160): return bad
        if (payload.get("supplier_code") is None) != (payload.get("supplier_code_normalized") is None): return bad
        if payload.get("supplier_code") is not None and normalize_supplier_code(payload["supplier_code"]) != payload.get("supplier_code_normalized"): return bad
        if not _num_ok(payload.get("match_score"), 0, 1): return bad
        return None
    return bad


def _counter_ok(value: Any, minimum: int,
                maximum: int | None = None) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) \
        and value >= minimum and (maximum is None or value <= maximum)


def _event_structural_invalid(event: IdentityOutbox,
                              payload: dict[str, Any] | None = None) -> bool:
    """Envelope/ledger strutturalmente non affidabile: mai spedibile.

    Distinto dall'invalido semantico del payload (hash/change_type/
    counter coerenti, envelope esatto che il gateway può rifiutare con
    outcome per-evento): qui hash, change_type, device/base/shipping
    counter, attempts o UUID sono corrotti, quindi non esiste un
    envelope esatto da spedire né un outcome noto da attendere. La
    chiusura è locale suspended dichiarata con shipping risolto
    dall'owner, così la barriera non deadlocka gli indipendenti e
    l'evento non viene perso né spedito.
    """
    if payload is None:
        payload = _parse_payload(event.payload_json)
    if payload is None or not _enum_ok(event.entity_type, _KNOWN_ENTITY_TYPES) \
            or _canonical_uuid(event.event_uuid) is None \
            or _canonical_uuid(event.entity_uuid) is None \
            or (event.device_id is not None
                and _canonical_uuid(event.device_id) is None):
        return True
    if event.payload_hash != _payload_hash(payload) \
            or not _counter_ok(event.device_counter, 1, MAX_SAFE_INTEGER) \
            or not _counter_ok(event.base_revision, 0, MAX_SAFE_INTEGER) \
            or not _counter_ok(event.attempts, 0, MAX_ATTEMPTS) \
            or (event.shipping_counter is not None
                and not _counter_ok(event.shipping_counter, 1,
                                    MAX_SAFE_INTEGER)) \
            or event.change_type != _change_type(event.entity_type, payload):
        return True
    try:
        return _entity_uuid(event.entity_type, payload) != event.entity_uuid
    except Exception:  # noqa: BLE001 - payload incompleto
        return True


def _has_earlier_unresolved(db: Session, event: IdentityOutbox) -> bool:
    """Earlier stessa entità non ackato: blocca la closure dell'evento.

    Raw SQL: counter corrotti (testo/negativi) in earlier non devono
    crashare né risultare ordinabili dopo l'evento; un earlier con
    counter invalido è un blocker dichiarato, non un bypass.
    """
    if not _counter_ok(event.device_counter, 1, MAX_SAFE_INTEGER):
        return True
    key = _entity_key(event.entity_type, event.entity_uuid)
    for other in list(db.new):
        if isinstance(other, IdentityOutbox) and other is not event \
                and other not in db.deleted \
                and _entity_key(other.entity_type, other.entity_uuid) == key \
                and other.status != "acked" \
                and (not _counter_ok(other.device_counter, 1, MAX_SAFE_INTEGER)
                     or other.device_counter < event.device_counter):
            return True
    rows = db.execute(text(
        "SELECT device_counter, status FROM identity_outbox "
        "WHERE entity_type = :entity_type "
        "AND lower(entity_uuid) = :entity_uuid AND id != :event_id"),
        {"entity_type": key[0], "entity_uuid": key[1],
         "event_id": event.id if isinstance(event.id, int) else -1},
        execution_options={"autoflush": False}).all()
    return any(status != "acked"
               and (not _counter_ok(counter, 1, MAX_SAFE_INTEGER)
                    or counter < event.device_counter)
               for counter, status in rows)


def _decision_blocked_by_earlier(db: Session, event: IdentityOutbox,
                                 payload: dict[str, Any]) -> bool:
    """Earlier decision non ackata sugli stessi riferimenti (closure)."""
    if event.entity_type != "decision" \
            or not _counter_ok(event.device_counter, 1, MAX_SAFE_INTEGER):
        return event.entity_type == "decision"
    refs = {_lower_uuid(payload.get(field)) for field in
            ("alias_uuid", "product_uuid", "related_product_uuid")} | {
        str(payload.get("source_key") or "").lower()}
    refs.discard("")
    if not refs:
        return False
    candidates: list[tuple[Any, Any, Any]] = []
    for other in list(db.new):
        if isinstance(other, IdentityOutbox) and other is not event \
                and other not in db.deleted \
                and other.entity_type == "decision":
            candidates.append(
                (other.device_counter, other.status, other.payload_json))
    candidates += [tuple(row) for row in db.execute(text(
        "SELECT device_counter, status, payload_json FROM identity_outbox "
        "WHERE entity_type = 'decision' AND id != :event_id"),
        {"event_id": event.id if isinstance(event.id, int) else -1},
        execution_options={"autoflush": False}).all()]
    for counter, status, payload_json in candidates:
        if status == "acked":
            continue
        if _counter_ok(counter, 1, MAX_SAFE_INTEGER) and counter >= event.device_counter:
            continue
        other_payload = _parse_payload(payload_json)
        if other_payload is None:
            continue
        other_refs = {_lower_uuid(other_payload.get(field)) for field in
                      ("alias_uuid", "product_uuid",
                       "related_product_uuid")} | {
            str(other_payload.get("source_key") or "").lower()}
        if refs & (other_refs - {""}):
            return True
    return False


def _suspension_code(entity_type: str, payload: dict[str, Any]) -> str | None:
    invalid = _local_invalid_code(entity_type, payload)
    if invalid:
        return invalid
    # C6: le asserzioni riga non sono più sospese a priori. Il payload è
    # già validato fail-closed sopra (solo identità applicata affidabile
    # in ``on``, prodotto attivo/confermato, binding deterministico
    # row_key/fattura/prodotto); il gateway ricontrolla prodotto e riga
    # centrali e trasforma le divergenze in conflitto, mai in LWW.
    # C4: decisioni undo/resolve_conflict/merge/archive/unarchive e prodotti
    # merged non sono più sospesi a priori. Restano fail-closed: gli effetti
    # restano barriera finché la decisione non è ackata
    # (``decision_effect_suspended_until_c4`` derivato dallo stato), la
    # fusione richiede ``merged_into_uuid`` valido (controlli payload) e il
    # gateway ricontrolla target/conflitto/undo tardivo per ogni decisione.
    if entity_type in {"alias", "relationship"} and _enum_ok(payload.get("status"), {"confirmed", "rejected"}):
        method = str(payload.get("method") or "")
        decided_by = _actor(payload.get("decided_by"))
        if method not in {"human", "human_review", "review_queue", "legacy_group", "legacy_import"} \
                or not decided_by or decided_by in {"system", "matcher", "unknown"}:
            return "provenance_missing_local"
    return None

def _alias_syncable(payload: dict[str, Any]) -> bool:
    today = datetime.now(UTC).date().isoformat()
    return (payload.get("status") == "confirmed" and not payload.get("supplier_key_weak")
            and not str(payload.get("supplier_key") or "").startswith("name:")
            and _enum_ok(payload.get("method"), {"human", "human_review", "review_queue", "legacy_group", "legacy_import"})
            and _actor(payload.get("decided_by"))
                not in {None, "system", "matcher", "unknown"}
            and not (payload.get("valid_from") and str(payload["valid_from"]) > today)
            and not (payload.get("valid_to") and str(payload["valid_to"]) < today)
            and _local_invalid_code("alias", payload) is None)


def _decision_referente_payload(payload: dict[str, Any]) -> bool:
    return (_enum_ok(payload.get("action"), _CONFIRMING_ACTIONS)
            and _actor(payload.get("actor")) not in {None, "system", "matcher", "unknown"}
            and _local_invalid_code("decision", payload) is None)


def _coherent_acked_payload(
        state: IdentitySyncEntityState | None) -> dict[str, Any] | None:
    """Payload ackato solo se state/hash/entità/shape sono coerenti."""
    if not _is_acked_state(state) or state.status != "acked" \
            or not _enum_ok(state.entity_type, _KNOWN_ENTITY_TYPES) \
            or not _valid_uuid(_lower_uuid(state.entity_uuid)):
        return None
    payload = _parse_payload(state.payload_json)
    if payload is None or state.payload_hash != _payload_hash(payload):
        return None
    try:
        if _entity_uuid(state.entity_type, payload) != _lower_uuid(state.entity_uuid) \
                or _local_invalid_code(state.entity_type, payload) is not None:
            return None
    except Exception:  # noqa: BLE001
        return None
    return payload


def _acked_state_incoherent(state: Any) -> bool:
    """State che dichiara ack/revision ma non è ackato coerente.

    Status conflict con revision 0 e nessun payload è un esito noto,
    non un ack incoerente; status acked o revision positiva/oltre
    max-safe senza payload/hash/shape coerenti invece sì, e va contato
    in diagnostica invece di esentare tombstone/dipendenze.
    """
    if state is None or _coherent_acked_payload(state) is not None:
        return False
    revision = getattr(state, "central_revision", None)
    status = getattr(state, "status", None)
    normalized = status.strip().lower() if isinstance(status, str) else ""
    payload_present = bool(getattr(state, "payload_json", None)
                           or getattr(state, "payload_hash", None))
    # Raw SQLite: revision testo/float/negativa/bool, status ACKED/"acked "
    # o sconosciuto con payload/hash sono claim ack incoerenti, non esenti.
    return bool(normalized == "acked"
                or (revision is not None
                    and not _counter_ok(revision, 0, MAX_SAFE_INTEGER))
                or (isinstance(revision, int)
                    and not isinstance(revision, bool) and revision > 0)
                or (payload_present and normalized not in {
                    "conflict", "pending", "suspended", "dead_letter"}))


def _acked_referente_refs(state: IdentitySyncEntityState) -> set[str]:
    """Referente ackato solo da state coerente e payload completo/hash."""
    if state.entity_type not in {"alias", "decision"}:
        return set()
    payload = _coherent_acked_payload(state)
    if payload is None:
        return set()
    if state.entity_type == "alias":
        return {_lower_uuid(payload.get("product_uuid"))} if _alias_syncable(payload) else set()
    if not _decision_referente_payload(payload):
        return set()
    return {_lower_uuid(payload[field]) for field in
            ("product_uuid", "related_product_uuid") if _valid_uuid(payload.get(field))}


def _pending_referente_products(db: Session) -> set[str]:
    """Referenti pending davvero disponibili nella earliest closure.

    Replica l'eleggibilità di push senza actor/device/backoff (basis
    diagnostica dichiarata): earliest non-ackato di una dipendenza
    dead/suspended/invalido/attempts>1e6/full-suspension/envelope
    blocca il referente; un referente dietro earlier eleggibile (es.
    tombstone) è disponibile perché il push lo chiude in batch
    successivi. Conflict recoverable earliest può ruotare nella
    closure e non blocca da solo.
    """
    if db.info.get("identity_sync_pending_referente_in_progress"):
        context = db.info.get("identity_sync_referente_context")
        return set(context) if isinstance(context, set) else set()
    rows: list[Any] = []
    for values in db.execute(text(
            "SELECT id, event_uuid, device_counter, shipping_counter, "
            "shipping_actor, actor, entity_type, entity_uuid, change_type, "
            "base_revision, payload_json, payload_hash, status, attempts, "
            "device_id, last_error_code FROM identity_outbox"),
            execution_options={"autoflush": False}).all():
        rows.append(SimpleNamespace(
            id=values[0], event_uuid=values[1], device_counter=values[2],
            shipping_counter=values[3], shipping_actor=values[4],
            actor=values[5], entity_type=values[6], entity_uuid=values[7],
            change_type=values[8], base_revision=values[9],
            payload_json=values[10], payload_hash=values[11],
            status=values[12], attempts=values[13], device_id=values[14],
            last_error_code=values[15]))
    for obj in list(db.new):
        if isinstance(obj, IdentityOutbox) and obj not in db.deleted:
            rows.append(obj)
    by_entity: dict[tuple[str, str], list[Any]] = {}
    for row in rows:
        by_entity.setdefault(
            _entity_key(row.entity_type, row.entity_uuid), []).append(row)
    for entity_rows in by_entity.values():
        entity_rows.sort(key=lambda row: (
            0 if not _counter_ok(row.device_counter, 1, MAX_SAFE_INTEGER)
            else 1,
            row.device_counter if _counter_ok(
                row.device_counter, 1, MAX_SAFE_INTEGER) else 0,
            row.id if isinstance(row.id, int) else 0))
    states: dict[tuple[str, str], Any] = {}
    existing_state_cache = db.info.get("identity_sync_state_cache")
    if isinstance(existing_state_cache, dict):
        states = dict(existing_state_cache)
    else:
        for values in db.execute(text(
                "SELECT entity_type, entity_uuid, status, central_revision, "
                "payload_hash, payload_json FROM identity_sync_entity_state"),
                execution_options={"autoflush": False}).all():
            state = SimpleNamespace(
                entity_type=values[0], entity_uuid=values[1],
                status=values[2], central_revision=values[3],
                payload_hash=values[4], payload_json=values[5])
            key = _entity_key(state.entity_type, state.entity_uuid)
            states[key] = _prefer_state(states.get(key), state)
    payload_cache: dict[int, dict[str, Any] | None] = {}

    def payload_of(row: Any) -> dict[str, Any] | None:
        key = id(row)
        if key not in payload_cache:
            payload_cache[key] = _parse_payload(row.payload_json)
        return payload_cache[key]

    # Indice earlier decision per riferimenti condivisi.
    decision_by_ref: dict[str, list[Any]] = {}
    for row in rows:
        if row.entity_type != "decision":
            continue
        payload = payload_of(row) or {}
        refs = {_lower_uuid(payload.get(field)) for field in
                ("alias_uuid", "product_uuid", "related_product_uuid")} | {
            str(payload.get("source_key") or "").lower()}
        for ref in refs - {""}:
            decision_by_ref.setdefault(ref, []).append(row)

    memo: dict[tuple[int, frozenset[str]], bool] = {}

    def dependency_eligible(dep_type: str, dep_uuid: str,
                            stack: frozenset[int]) -> bool:
        key = _entity_key(dep_type, dep_uuid)
        if _coherent_acked_payload(states.get(key)) is not None:
            return True
        dep_rows = [row for row in by_entity.get(key, [])
                    if row.status != "acked"]
        if dep_rows:
            # Earliest non-ackato decide: un pending successivo non
            # bypassa earliest dead/suspended/invalido.
            return event_eligible(dep_rows[0], stack)
        # Nessun evento: repair push può accodare dipendenza locale
        # stabile; assente locale = dipendenza mancante dichiarata.
        if dep_type == "product":
            return db.scalar(select(Product.id).where(
                func.lower(Product.uuid) == key[1]),
                execution_options={"autoflush": False}) is not None
        if dep_type == "alias":
            alias = db.scalar(select(ProductAlias).where(
                func.lower(ProductAlias.uuid) == key[1]),
                execution_options={"autoflush": False})
            return bool(alias is not None and alias.status in {
                "confirmed", "rejected", "superseded", "expired"})
        if dep_type == "decision":
            decision = db.scalar(select(ProductMatchDecision).where(
                func.lower(ProductMatchDecision.uuid) == key[1]),
                execution_options={"autoflush": False})
            return bool(decision is not None
                        and decision_payload(db, decision) is not None)
        return False

    def event_eligible(row: Any, stack: frozenset[int] = frozenset()) -> bool:
        if id(row) in stack:
            return True
        context = db.info.get("identity_sync_referente_context")
        context_key = frozenset(context) if isinstance(context, set) \
            else frozenset()
        memo_key = (id(row), context_key)
        if memo_key in memo:
            return memo[memo_key]
        memo[memo_key] = False  # ciclo: fail-closed finché non provato
        result = _event_eligible(row, stack | {id(row)})
        memo[memo_key] = result
        return result

    def _event_eligible(row: Any, stack: frozenset[int]) -> bool:
        if row.status not in {"pending", "pushing"} and not (
                row.status == "conflict"
                and _is_recoverable_code(row.last_error_code)):
            return False
        payload = payload_of(row)
        if payload is None or _event_structural_invalid(row, payload) \
                or _local_invalid_code(row.entity_type, payload) is not None:
            return False
        if _full_suspension(db, row.entity_type, payload) is not None:
            return False
        envelope = {
            "contract_version": CONTRACT,
            "event_uuid": row.event_uuid,
            "device_id": row.device_id
            or "00000000-0000-4000-8000-000000000000",
            "device_counter": row.shipping_counter
            if _counter_ok(row.shipping_counter, 1, MAX_SAFE_INTEGER)
            else row.device_counter,
            "entity_type": row.entity_type,
            "entity_uuid": row.entity_uuid,
            "change_type": row.change_type,
            "base_revision": row.base_revision,
            "actor": _shipping_actor(row) or _actor(payload.get("actor"))
            or "actor",
            "occurred_at": "2026-01-01T00:00:00Z",
            "payload": payload,
        }
        if _envelope_invalid_code(row, envelope) is not None:
            return False
        # Earlier stessa entità: tutti devono poter chiudere prima
        # (tombstone eleggibile sì, dead/suspended/invalido no).
        for earlier in by_entity.get(
                _entity_key(row.entity_type, row.entity_uuid), []):
            if earlier is row or earlier.status == "acked":
                continue
            if _is_earlier(earlier, row) \
                    and not event_eligible(earlier, stack):
                return False
        if row.entity_type == "decision":
            refs = {_lower_uuid(payload.get(field)) for field in
                    ("alias_uuid", "product_uuid",
                     "related_product_uuid")} | {
                str(payload.get("source_key") or "").lower()}
            blockers: dict[int, Any] = {}
            for ref in refs - {""}:
                for earlier in decision_by_ref.get(ref, []):
                    if earlier is not row and earlier.status != "acked" \
                            and _is_earlier(earlier, row):
                        blockers[id(earlier)] = earlier
            if any(not event_eligible(earlier, stack)
                   for earlier in blockers.values()):
                return False
        return all(dependency_eligible(dep_type, dep_uuid, stack)
                   for dep_type, dep_uuid in _dependencies(row, payload))

    products: set[str] = set()
    previous_context = db.info.get("identity_sync_referente_context")
    db.info["identity_sync_pending_referente_in_progress"] = True
    if not isinstance(existing_state_cache, dict):
        db.info["identity_sync_state_cache"] = states
    try:
        for event in rows:
            if event.entity_type not in {"alias", "decision"} \
                    or event.status not in {"pending", "pushing"}:
                continue
            payload = payload_of(event)
            if payload is None:
                continue
            if event.entity_type == "alias":
                if not _alias_syncable(payload):
                    continue
                refs = {_lower_uuid(payload.get("product_uuid"))}
            else:
                if not _decision_referente_payload(payload):
                    continue
                refs = {_lower_uuid(payload[field]) for field in
                        ("product_uuid", "related_product_uuid")
                        if _valid_uuid(payload.get(field))}
            refs = {ref for ref in refs if _valid_uuid(ref)}
            if not refs:
                continue
            # Il candidato giustifica i suoi prodotti nella closure;
            # contesto esplicito, niente ricorsione pending/full.
            context = set(previous_context) if isinstance(
                previous_context, set) else set()
            db.info["identity_sync_referente_context"] = context | refs
            if event_eligible(event):
                products.update(refs)
    finally:
        db.info.pop("identity_sync_pending_referente_in_progress", None)
        if previous_context is None:
            db.info.pop("identity_sync_referente_context", None)
        else:
            db.info["identity_sync_referente_context"] = previous_context
        if not isinstance(existing_state_cache, dict):
            db.info.pop("identity_sync_state_cache", None)
    return products

def _local_referente_exists(db: Session, product: Product) -> bool:
    for alias in db.scalars(select(ProductAlias).where(
            ProductAlias.product_id == product.id,
            ProductAlias.status == "confirmed"),
            execution_options={"autoflush": False}):
        if _alias_syncable(alias_payload(db, alias) or {}):
            return True
    for decision in db.scalars(select(ProductMatchDecision).where(
            (ProductMatchDecision.product_id == product.id) |
            (ProductMatchDecision.related_product_id == product.id),
            ProductMatchDecision.action.in_(tuple(_CONFIRMING_ACTIONS))),
            execution_options={"autoflush": False}):
        payload = decision_payload(db, decision)
        if payload and _decision_referente_payload(payload):
            return True
    return False


def _has_referente(db: Session, product: Product) -> bool:
    product_uuid = _lower_uuid(product.uuid)
    # Contesto closure referente in valutazione: il referente stesso
    # giustifica il prodotto provisional nella stessa closure, senza
    # ricorsione _pending -> full_suspension -> _has_referente.
    context = db.info.get("identity_sync_referente_context")
    return bool(product_uuid and (
        (isinstance(context, set) and product_uuid in context)
        or product_uuid in _acked_referente_products(db)
        or product_uuid in _pending_referente_products(db)
        or _local_referente_exists(db, product)))


def _dependency_suspension(db: Session, entity_type: str, payload: dict[str, Any]) -> str | None:
    if _is_tombstone_payload(entity_type, payload):
        # Tombstone con state ackato incoerente: sospeso dichiarato
        # (dependency_missing_local + metrica acked_state_incoherent),
        # mai pending muto esente per sola revision > 0.
        try:
            own_state = _state(db, entity_type,
                               _entity_uuid(entity_type, payload))
        except Exception:  # noqa: BLE001 - payload incompleto: altri gate
            own_state = None
        if _acked_state_incoherent(own_state):
            return "dependency_missing_local"
    product_uuids: list[str] = []
    if entity_type in {"alias", "config", "tracking"} and payload.get("product_uuid"):
        product_uuids = [str(payload["product_uuid"])]
    elif entity_type == "relationship":
        product_uuids = [str(payload[k]) for k in ("source_uuid", "target_uuid") if payload.get(k)]
    elif entity_type == "decision":
        product_uuids = [str(payload[k]) for k in ("product_uuid", "related_product_uuid") if payload.get(k)]
    cache = db.info.get("identity_sync_product_uuid_cache")
    for product_uuid in product_uuids:
        product = cache.get(product_uuid) if isinstance(cache, dict) else None
        if product is None and not (isinstance(cache, dict) and product_uuid in cache):
            product = db.scalar(select(Product).where(func.lower(Product.uuid) == _lower_uuid(product_uuid)),
                                execution_options={"autoflush": False})
            if isinstance(cache, dict):
                cache[product_uuid] = product
        if product is None:
            # Prodotto assente locale: se già ackato centrale la dipendenza
            # esiste; altrimenti evento orfano sospeso dichiarato.
            state = _state(db, "product", product_uuid)
            if _coherent_acked_payload(state) is None:
                return "dependency_missing_local"
            continue
        confirming_alias = entity_type == "alias" and _alias_syncable(payload)
        confirming_decision = entity_type == "decision" and _enum_ok(payload.get("action"), _CONFIRMING_ACTIONS)
        if product.status == "merged" and entity_type != "product":
            return "merge_suspended_until_c4"
        if product.identity_state != "confirmed" and not confirming_alias \
                and not confirming_decision:
            acked_product = _state(db, "product", product_uuid)
            if _is_tombstone_payload(entity_type, payload):
                # Tombstone esente referente solo se prodotto già centrale:
                # senza state ackato il gateway lo rifiuterebbe missing e
                # il pending resterebbe per sempre non dichiarato.
                if _coherent_acked_payload(acked_product) is None:
                    return "dependency_missing_local"
            elif _coherent_acked_payload(acked_product) is None \
                    and not _has_referente(db, product):
                return "dependency_missing_local"
        elif product.status == "archived" and (
                (entity_type == "alias" and payload.get("status") == "confirmed")
                or (entity_type == "relationship" and payload.get("status") == "confirmed")
                or (entity_type == "config" and any(payload.get(k) is not None for k in
                    ("display_name", "manufacturer", "category", "subcategory", "pieces_per_pack", "normalization_unit")))
                or (entity_type == "tracking" and payload.get("enabled") is True)):
            return "dependency_missing_local"
    if entity_type == "product" and payload.get("identity_state") != "confirmed":
        state = _state(db, "product", str(payload.get("product_uuid")))
        if _coherent_acked_payload(state) is None:
            product = db.scalar(select(Product).where(func.lower(Product.uuid) == _lower_uuid(payload.get("product_uuid"))),
                                execution_options={"autoflush": False})
            if product is None or not _has_referente(db, product):
                return "dependency_missing_local"
    if entity_type == "decision" and payload.get("alias_uuid"):
        alias = db.scalar(select(ProductAlias).where(func.lower(ProductAlias.uuid) == _lower_uuid(payload["alias_uuid"])),
                          execution_options={"autoflush": False})
        if alias is None:
            state = _state(db, "alias", str(payload["alias_uuid"]))
            if _coherent_acked_payload(state) is None:
                return "dependency_missing_local"
        elif alias.status not in {"confirmed", "rejected", "superseded", "expired"}:
            return "dependency_missing_local"
    return None


def _suspended_decision_effect_refs(db: Session) -> set[tuple[str, str]]:
    """Entità toccate da undo/resolve/merge/archive non ackati (sticky C4).

    Derivato dallo stato DB a ogni rivalutazione: il marker snapshot/capture
    da solo si perdeva in outbox e l'effetto partiva senza la decisione.
    Cache per sessione invalidata da conteggio/max id decisioni sospese.
    """
    override = db.info.get("identity_sync_suspended_effect_override")
    if isinstance(override, set):
        return override
    decisions = list(db.scalars(select(ProductMatchDecision).where(
        ProductMatchDecision.action.in_(_SUSPENDED_DECISION_ACTIONS)),
        execution_options={"autoflush": False}))
    decisions += [o for o in list(db.new) + list(db.dirty)
                  if isinstance(o, ProductMatchDecision)
                  and o.action in _SUSPENDED_DECISION_ACTIONS and o not in decisions]
    # C4: un'entità è "effetto" di una decisione non ackata solo se il suo
    # evento outbox più recente è causale-successivo all'evento della
    # decisione (device_counter maggiore). Eventi precedenti sono
    # prerequisiti della decisione, non effetti: sospenderli crea un
    # deadlock decisione<->effetti nello snapshot di attivazione.
    # Decisione senza evento outbox: counter 0, conservativo.
    decision_counters: dict[str, int] = {}
    latest_event_counter: dict[tuple[str, str], int] = {}
    for outbox_event in db.scalars(select(IdentityOutbox),
                                   execution_options={"autoflush": False}):
        key = (outbox_event.entity_type,
               str(outbox_event.entity_uuid or "").lower())
        # Counter raw corrotti (righe manipolate) non devono crashare la
        # rivalutazione: valore non valido = nessun counter noto (-1).
        raw_counter = outbox_event.device_counter
        counter = raw_counter if _counter_ok(
            raw_counter, 0, MAX_SAFE_INTEGER) else -1
        if counter > latest_event_counter.get(key, -1):
            latest_event_counter[key] = counter
        if outbox_event.entity_type == "decision":
            decision_counters[key[1]] = counter
    acked = {_lower_uuid(state.entity_uuid) for state in db.scalars(select(
        IdentitySyncEntityState).where(
        IdentitySyncEntityState.entity_type == "decision"),
        execution_options={"autoflush": False})
        if _coherent_acked_payload(state) is not None}
    signature = tuple(sorted((d.id or 0, str(d.uuid or ""), d.product_id or 0,
                              d.related_product_id or 0, d.alias_id or 0)
                             for d in decisions)) + (
        tuple(sorted(acked)),
        tuple(sorted(decision_counters.items())),
        tuple(sorted(latest_event_counter.items())))
    cached = db.info.get("identity_sync_suspended_effect_cache")
    if isinstance(cached, tuple) and cached[0] == signature:
        return cached[1]
    refs: set[tuple[str, str]] = set()
    products: set[str] = set()
    product_decision_counter: dict[str, int] = {}
    for decision in decisions:
        if decision.uuid and str(decision.uuid).lower() in acked:
            continue
        decision_counter = decision_counters.get(
            str(decision.uuid or "").lower(), 0)

        def is_effect(entity_type: str, entity_uuid: str) -> bool:
            latest = latest_event_counter.get((entity_type, entity_uuid))
            return latest is None or latest > decision_counter

        def add_product(product_id: Any) -> None:
            product_uuid = _product_uuid(db, product_id)
            if product_uuid and is_effect("product", product_uuid):
                products.add(product_uuid)
                product_decision_counter[product_uuid] = min(
                    product_decision_counter.get(product_uuid, decision_counter),
                    decision_counter)

        for product_id in (decision.product_id, decision.related_product_id):
            add_product(product_id)
        alias = _by_id(db, ProductAlias, decision.alias_id)
        if alias is not None:
            if alias.uuid and is_effect("alias", str(alias.uuid).lower()):
                refs.add(("alias", str(alias.uuid).lower()))
            add_product(alias.product_id)
        # Undo: anche riferimenti della decisione target sono effetti.
        if decision.action == "undo" and decision.undo_of_id:
            target = _by_id(db, ProductMatchDecision, decision.undo_of_id)
            if target is not None:
                for product_id in (target.product_id, target.related_product_id):
                    add_product(product_id)
                target_alias = _by_id(db, ProductAlias, target.alias_id)
                if target_alias is not None:
                    if target_alias.uuid and is_effect(
                            "alias", str(target_alias.uuid).lower()):
                        refs.add(("alias", str(target_alias.uuid).lower()))
                    add_product(target_alias.product_id)
    for product_uuid in products:
        refs.add(("product", product_uuid))
        refs.add(("config", product_uuid))
        refs.add(("tracking", product_uuid))
    if products:
        for alias in db.scalars(select(ProductAlias), execution_options={"autoflush": False}):
            if alias.uuid and _product_uuid(db, alias.product_id) in products:
                alias_uuid = str(alias.uuid).lower()
                latest = latest_event_counter.get(("alias", alias_uuid))
                if latest is None or latest > product_decision_counter.get(
                        _product_uuid(db, alias.product_id) or "", 0):
                    refs.add(("alias", alias_uuid))
        for rel in db.scalars(select(ProductRelationship), execution_options={"autoflush": False}):
            if rel.uuid and {_product_uuid(db, rel.source_product_id),
                             _product_uuid(db, rel.target_product_id)} & products:
                rel_uuid = str(rel.uuid).lower()
                latest = latest_event_counter.get(("relationship", rel_uuid))
                if latest is None or latest > min(
                        (product_decision_counter.get(p or "", 0) for p in
                         (_product_uuid(db, rel.source_product_id),
                          _product_uuid(db, rel.target_product_id))), default=0):
                    refs.add(("relationship", rel_uuid))
    db.info["identity_sync_suspended_effect_cache"] = (signature, refs)
    return refs


def _full_suspension(db: Session, entity_type: str, payload: dict[str, Any],
                     override: str | None = None) -> str | None:
    if override:
        return override
    suspension = _suspension_code(entity_type, payload)
    if suspension:
        return suspension
    if entity_type != "decision":
        try:
            entity_uuid = _entity_uuid(entity_type, payload)
        except Exception:  # noqa: BLE001 - payload incompleto: altri gate
            entity_uuid = ""
        if entity_uuid and (entity_type, entity_uuid) in _suspended_decision_effect_refs(db):
            return "decision_effect_suspended_until_c4"
    return _dependency_suspension(db, entity_type, payload)


def _newer_outbox_events(db: Session, event: IdentityOutbox) -> list[IdentityOutbox]:
    rows = list(db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_type == event.entity_type,
        func.lower(IdentityOutbox.entity_uuid) == _lower_uuid(event.entity_uuid),
        IdentityOutbox.device_counter > event.device_counter)
        .order_by(IdentityOutbox.device_counter),
        execution_options={"autoflush": False}))
    rows += [o for o in list(db.new) if isinstance(o, IdentityOutbox)
             and o is not event and o.entity_type == event.entity_type
             and _lower_uuid(o.entity_uuid) == _lower_uuid(event.entity_uuid)
             and int(o.device_counter or 0) > int(event.device_counter or 0)
             and o not in rows]
    return [row for row in rows if row not in db.deleted]


def _acked_referente_products(db: Session) -> set[str]:
    """Prodotti con referente ackato confermante coerente."""
    # Colonne esplicite: updated_at raw corrotto non crasha diagnostica.
    rows = [SimpleNamespace(
        entity_type=entity_type, entity_uuid=entity_uuid, status=status,
        central_revision=central_revision, payload_hash=payload_hash,
        payload_json=payload_json)
        for entity_type, entity_uuid, status, central_revision, payload_hash, payload_json
        in db.execute(select(
            IdentitySyncEntityState.entity_type,
            IdentitySyncEntityState.entity_uuid,
            IdentitySyncEntityState.status,
            IdentitySyncEntityState.central_revision,
            IdentitySyncEntityState.payload_hash,
            IdentitySyncEntityState.payload_json).where(
            IdentitySyncEntityState.entity_type.in_(("alias", "decision"))),
            execution_options={"autoflush": False}).all()
        if _counter_ok(central_revision, 1, MAX_SAFE_INTEGER)]
    signature = hashlib.sha256(json.dumps([
        [r.entity_type, r.entity_uuid, r.status, r.central_revision,
         r.payload_hash, r.payload_json] for r in rows],
        sort_keys=True, default=str).encode()).hexdigest()
    cached = db.info.get("identity_sync_acked_referente_cache")
    if isinstance(cached, tuple) and cached[0] == signature:
        return set(cached[1])
    preferred: dict[tuple[str, str], Any] = {}
    for state in rows:
        key = _entity_key(state.entity_type, state.entity_uuid)
        preferred[key] = _prefer_state(preferred.get(key), state)
    products: set[str] = set()
    for state in preferred.values():
        products.update(_acked_referente_refs(state))
    db.info["identity_sync_acked_referente_cache"] = (signature, set(products))
    return products


def _evidence_time(value: Any, now: datetime) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    # Evidenza futura non sblocca cap/backoff: clampata a now resterebbe
    # "nuova" a ogni rotazione finché il futuro non arriva (loop cap).
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)
    if value.year < 2000 or value > now:
        return None
    return value


def _acked_referente_evidence_at(db: Session, product_uuid: str) -> tuple[datetime, str] | None:
    latest: tuple[datetime, str] | None = None
    now = datetime.now()
    states = [SimpleNamespace(
        entity_type=entity_type, entity_uuid=entity_uuid, status=status,
        central_revision=central_revision, payload_hash=payload_hash,
        payload_json=payload_json, updated_at=_raw_datetime(updated_at))
        for entity_type, entity_uuid, status, central_revision, payload_hash, payload_json, updated_at
        in db.execute(text(
            "SELECT entity_type, entity_uuid, status, central_revision, "
            "payload_hash, payload_json, updated_at "
            "FROM identity_sync_entity_state "
            "WHERE entity_type IN ('alias', 'decision')"),
            execution_options={"autoflush": False}).all()]
    preferred: dict[tuple[str, str], Any] = {}
    for state in states:
        key = _entity_key(state.entity_type, state.entity_uuid)
        preferred[key] = _prefer_state(preferred.get(key), state)
    for state in preferred.values():
        at = _evidence_time(state.updated_at, now)
        if at and _lower_uuid(product_uuid) in _acked_referente_refs(state):
            key = hashlib.sha256(json.dumps(
                [state.entity_type, _lower_uuid(state.entity_uuid),
                 state.central_revision, state.payload_hash],
                separators=(",", ":")).encode()).hexdigest()
            candidate = (at, key)
            latest = max(latest, candidate) if latest else candidate
    return latest


def _recoverable_evidence_at(db: Session, event: IdentityOutbox,
                             payload: dict[str, Any]) -> tuple[datetime, str] | None:
    """Evidenza ackata coerente e pertinente al codice recoverable.

    Config/tracking/relationship generici che citano il prodotto non
    sbloccano cap/backoff: solo referente esatto, entità mancante esatta
    o stessa entità con revisione pertinente, secondo il codice.
    """
    code = event.last_error_code or ""
    now = datetime.now()
    product_refs = {dep_uuid for dep_type, dep_uuid in _dependencies(event, payload)
                    if dep_type == "product"}
    if event.entity_type == "product":
        product_refs.add(_lower_uuid(event.entity_uuid))
    times: list[tuple[datetime, str]] = []
    def state_time(entity_type: str, entity_uuid: str) -> tuple[datetime, str] | None:
        state = _state(db, entity_type, entity_uuid)
        if _coherent_acked_payload(state) is None:
            return None
        at = _evidence_time(state.updated_at, now)
        if at is None:
            return None
        key = hashlib.sha256(json.dumps(
            [entity_type, _lower_uuid(entity_uuid),
             state.central_revision, state.payload_hash],
            separators=(",", ":")).encode()).hexdigest()
        return at, key
    if code in {"identity_state_upgrade_without_decision",
                "referenced_product_not_confirmed",
                "product_reference_provenance_unverified",
                "archive_vs_confirm"}:
        for ref in product_refs:
            at = _acked_referente_evidence_at(db, ref)
            if at:
                times.append(at)
            state = _state(db, "product", ref)
            state_payload = _coherent_acked_payload(state)
            if state_payload and (state_payload.get("identity_state") == "confirmed"
                                  or _enum_ok(state_payload.get("status"), {"archived", "merged"})):
                at = state_time("product", ref)
                if at:
                    times.append(at)
        return max(times) if times else None
    missing_map = {
        "referenced_product_missing": ("product", product_refs),
        "product_reference_missing": ("product", product_refs),
        "alias_reference_missing": ("alias", {_lower_uuid(payload.get("alias_uuid"))} - {""}),
        "decision_reference_missing": ("decision", {_lower_uuid(payload.get("undo_of_uuid"))} - {""}),
        "relationship_reference_missing": ("relationship", {_lower_uuid(event.entity_uuid)}),
        "config_reference_missing": ("config", {_lower_uuid(event.entity_uuid)}),
        "tracking_reference_missing": ("tracking", {_lower_uuid(event.entity_uuid)}),
    }
    if code in missing_map:
        entity_type, refs = missing_map[code]
        for ref in refs:
            at = state_time(entity_type, ref)
            if at:
                times.append(at)
            if entity_type == "product":
                at = _acked_referente_evidence_at(db, ref)
                if at:
                    times.append(at)
        return max(times) if times else None
    if code == "dependency_missing_central":
        for dep_type, dep_uuid in _dependencies(event, payload):
            at = state_time(dep_type, dep_uuid)
            if at:
                times.append(at)
        return max(times) if times else None
    # base/terminal/db/counter e altri recoverable: solo stessa entità
    # ackata coerente (revisione centrale cambiata), mai dipendenti generici.
    at = state_time(event.entity_type, _lower_uuid(event.entity_uuid))
    return at


def _closure_event_eligible(db: Session, row: IdentityOutbox,
                            payload: dict[str, Any], *,
                            current: datetime,
                            actor: str | None) -> bool:
    """Evento pending davvero includibile in una closure di push."""
    if row.status != "pending":
        return False
    if row.next_attempt_at is not None and (
            not isinstance(row.next_attempt_at, datetime)
            or row.next_attempt_at.replace(tzinfo=None) > current.replace(tzinfo=None)):
        return False
    current_device = get_device_id(db)
    if row.device_id and current_device and row.device_id != current_device:
        return False
    if _event_structural_invalid(row, payload) \
            or _local_invalid_code(row.entity_type, payload) is not None:
        return False
    effective_actor = _actor(actor)
    shipping_actor = _shipping_actor(row)
    if shipping_actor and effective_actor and shipping_actor != effective_actor:
        return False
    if row.entity_type == "decision":
        decision_actor = _actor(payload.get("actor"))
        if effective_actor and decision_actor != effective_actor:
            return False
        if shipping_actor and decision_actor != shipping_actor:
            return False
    if _has_earlier_unresolved(db, row) \
            or _decision_blocked_by_earlier(db, row, payload):
        return False
    if _full_suspension(db, row.entity_type, payload) is not None:
        return False
    envelope = {
        "contract_version": CONTRACT,
        "event_uuid": row.event_uuid,
        "device_id": row.device_id or current_device
        or "00000000-0000-4000-8000-000000000000",
        "device_counter": row.shipping_counter
        if _counter_ok(row.shipping_counter, 1, MAX_SAFE_INTEGER) else row.device_counter,
        "entity_type": row.entity_type,
        "entity_uuid": row.entity_uuid,
        "change_type": row.change_type,
        "base_revision": row.base_revision,
        "actor": effective_actor or shipping_actor
        or _actor(payload.get("actor")) or "actor",
        "occurred_at": _timestamp(row.created_at)
        if isinstance(row.created_at, datetime) else "2026-01-01T00:00:00Z",
        "payload": payload,
    }
    return _envelope_invalid_code(row, envelope) is None


def _closure_dependency_eligible(db: Session, dep_type: str, dep_uuid: str, *,
                                 current: datetime, actor: str | None,
                                 seen: set[tuple[str, str]],
                                 allowed_conflict_product: str | None = None) -> bool:
    """Dipendenza ackata coerente o pending eleggibile ricorsivamente.

    Una decision referente con related_product/alias dead-letter o in
    backoff non è una closure reale: bypassare il backoff recoverable
    farebbe partire il prodotto da solo.
    """
    key = _entity_key(dep_type, dep_uuid)
    if key in seen:
        return True
    if _coherent_acked_payload(_state(db, dep_type, dep_uuid)) is not None:
        return True
    rows = [row for row in db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_type == dep_type,
        func.lower(IdentityOutbox.entity_uuid) == key[1],
        IdentityOutbox.status == "pending"),
        execution_options={"autoflush": False})
        if _counter_ok(row.device_counter, 1, MAX_SAFE_INTEGER)]
    if not rows:
        if dep_type != "product":
            return False
        # Prodotto need coperto dal referente: conflict recoverable è
        # l'evento che ruota nella stessa closure; dead/suspended o
        # conflict non recoverable bloccano. Nessun evento ma prodotto
        # locale presente: repair lo accoda nella stessa push.
        blockers = list(db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.entity_type == "product",
            func.lower(IdentityOutbox.entity_uuid) == key[1],
            IdentityOutbox.status.in_(("dead_letter", "suspended", "conflict", "pushing"))),
            execution_options={"autoflush": False}))
        if any(row.status != "conflict"
               or not _is_recoverable_code(row.last_error_code)
               for row in blockers):
            return False
        if blockers:
            # Solo il prodotto root in conflict recoverable ruota nella
            # closure; related in conflict/backoff o pushing non bypassa.
            return key[1] == _lower_uuid(allowed_conflict_product)
        return db.scalar(select(Product.id).where(
            func.lower(Product.uuid) == key[1]),
            execution_options={"autoflush": False}) is not None
    row = min(rows, key=lambda item: item.device_counter)
    payload = _parse_payload(row.payload_json)
    if payload is None or not _closure_event_eligible(
            db, row, payload, current=current, actor=actor):
        return False
    seen = seen | {key}
    return all(_closure_dependency_eligible(
        db, dep_type, dep_uuid, current=current, actor=actor, seen=seen,
        allowed_conflict_product=allowed_conflict_product)
        for dep_type, dep_uuid in _dependencies(row, payload))


def _referente_closure_eligible(db: Session, row: IdentityOutbox,
                                payload: dict[str, Any], *,
                                current: datetime,
                                actor: str | None,
                                allowed_conflict_product: str | None = None) -> bool:
    """Referente pending davvero includibile nella closure di push.

    Un referente ineleggibile (earlier non ackato stessa entità o
    decision, dipendenza dead-letter/backoff, actor/shipping_actor
    diverso, change_type/counter corrotti, sospensione piena, envelope
    invalido/too-large, backoff o device diverso) non giustifica il
    bypass del backoff recoverable: il prodotto ruoterebbe e
    partirebbe da solo.
    """
    if row.entity_type == "alias":
        if not _alias_syncable(payload):
            return False
    elif row.entity_type == "decision":
        if not _decision_referente_payload(payload):
            return False
    else:
        return False
    if not _closure_event_eligible(
            db, row, payload, current=current, actor=actor):
        return False
    seen = {_entity_key(row.entity_type, row.entity_uuid)}
    return all(_closure_dependency_eligible(
        db, dep_type, dep_uuid, current=current, actor=actor, seen=seen,
        allowed_conflict_product=allowed_conflict_product)
        for dep_type, dep_uuid in _dependencies(row, payload))


def _recoverable_ready(db: Session, event: IdentityOutbox,
                       payload: dict[str, Any], *,
                       actor: str | None = None) -> bool:
    """True solo se ruotare ora può cambiare l'outcome gateway."""
    code = event.last_error_code or ""
    if _full_suspension(db, event.entity_type, payload) is not None:
        return False
    state = _state(db, event.entity_type, event.entity_uuid)
    revision = _bounded_revision(state) \
        if _coherent_acked_payload(state) is not None else 0
    if code == "base_revision_unknown":
        return revision >= int(event.base_revision or 0) and revision > 0
    if code in _TERMINAL_WITHOUT_BASE_CODES:
        return revision > 0
    if code == "identity_state_upgrade_without_decision":
        return _lower_uuid(event.entity_uuid) in _acked_referente_products(db)
    if code == "archive_vs_confirm":
        # Semantica pre-C4: archive causale (base coerente) è chiusura
        # terminale anche con referente alias/decisione; il referente
        # resta evidenza storica, non blocca l'archive.
        return True
    if code == "referenced_product_not_confirmed":
        probe = IdentityOutbox(entity_type=event.entity_type,
                               entity_uuid=event.entity_uuid)
        product_refs = {dep_uuid for dep_type, dep_uuid in _dependencies(probe, payload)
                        if dep_type == "product"}
        if event.entity_type == "product":
            product_refs.add(_lower_uuid(event.entity_uuid))
        acked_referentes = _acked_referente_products(db)
        for product_uuid in product_refs:
            product_state = _state(db, "product", product_uuid)
            state_payload = _coherent_acked_payload(product_state)
            if state_payload and state_payload.get("identity_state") == "confirmed":
                continue
            pending_products = [row for row in db.scalars(select(IdentityOutbox).where(
                IdentityOutbox.entity_type == "product",
                func.lower(IdentityOutbox.entity_uuid) == product_uuid,
                IdentityOutbox.status.in_(("pending", "pushing"))),
                execution_options={"autoflush": False})]
            pending_payloads = [_parse_payload(row.payload_json) or {}
                                for row in pending_products]
            if any(item.get("identity_state") == "confirmed"
                   for item in pending_payloads):
                continue
            if product_uuid in acked_referentes:
                continue
            # Referente pending eleggibile nella closure (earlier/actor/
            # change_type/counter/backoff/sospensione/envelope).
            referente_pending = False
            for row in db.scalars(select(IdentityOutbox).where(
                    IdentityOutbox.entity_type.in_(("alias", "decision")),
                    IdentityOutbox.status == "pending"),
                    execution_options={"autoflush": False}):
                row_payload = _parse_payload(row.payload_json)
                if row_payload is None:
                    continue
                if row.entity_type == "alias":
                    row_refs = {_lower_uuid(row_payload.get("product_uuid"))}
                else:
                    row_refs = {
                        _lower_uuid(row_payload.get("product_uuid")),
                        _lower_uuid(row_payload.get("related_product_uuid"))}
                if product_uuid not in row_refs:
                    continue
                if _referente_closure_eligible(
                        db, row, row_payload, current=datetime.now(),
                        actor=actor or event.shipping_actor or event.actor,
                        allowed_conflict_product=product_uuid):
                    referente_pending = True
                    break
            if not (referente_pending and (
                    pending_products or (
                        event.entity_type == "product"
                        and _lower_uuid(event.entity_uuid) == product_uuid))):
                return False
        return True
    return True


def _rotate_recoverable(db: Session, event: IdentityOutbox,
                        current: datetime | None = None, *,
                        immediate: bool = False) -> None:
    code = event.last_error_code or ""
    old_attempts = _attempts_value(event)
    if code in _TERMINAL_WITHOUT_BASE_CODES:
        state = _state(db, event.entity_type, event.entity_uuid)
        if _coherent_acked_payload(state) is not None \
                and _bounded_revision(state) > int(event.base_revision or 0):
            event.base_revision = int(state.central_revision)
    event.event_uuid = str(uuid.uuid4())
    event.shipping_counter = None
    event.shipping_actor = None
    event.device_id = get_device_id(db) or event.device_id
    event.conflict_id = None
    # Tentativi preservati: backoff/cap recoverable non si azzerano a ogni
    # rotazione (upgrade/db/referenced non devono loopare a ogni push).
    event.attempts = old_attempts
    event.status = "pending"
    event.last_error_code = None
    if immediate:
        event.next_attempt_at = None
    else:
        base_time = current or datetime.now()
        event.next_attempt_at = base_time + timedelta(
            seconds=_backoff_seconds(old_attempts or 1))
    event.updated_at = current or datetime.now()


def _handle_recoverable_conflict(db: Session, event: IdentityOutbox,
                                 current: datetime | None = None, *,
                                 actor: str | None = None) -> str:
    """Pre-pass recoverable senza mutare eventi già spediti più nuovi."""
    newer = _newer_outbox_events(db, event)
    if any(row.status == "acked" for row in newer):
        _discard_outbox_event(db, event)
        return "deleted_newer_acked"
    if newer:
        earliest = newer[0]
        if earliest.status in {"pending", "suspended"} \
                and not earliest.attempts and earliest.shipping_counter is None:
            earliest.base_revision = int(event.base_revision or 0)
            _discard_outbox_event(db, event)
            return "rebased_newer_unshipped"
        if any(row.status in {"pending", "pushing"}
               and (row.attempts or row.shipping_counter is not None)
               for row in newer):
            return "preserved_newer_shipped"
    payload = _parse_payload(event.payload_json)
    if payload is None or not _recoverable_ready(
            db, event, payload, actor=actor):
        return "kept_condition_unchanged"
    if not _counter_ok(event.attempts, 0, MAX_ATTEMPTS) \
            or not _counter_ok(event.base_revision, 0, MAX_SAFE_INTEGER) \
            or not _counter_ok(event.device_counter, 1, MAX_SAFE_INTEGER):
        return "kept_recoverable_cap"
    current = current or datetime.now()
    evidence = _recoverable_evidence_at(db, event, payload)
    evidence_at, evidence_key = evidence if evidence else (None, None)
    consumed = event.recoverable_evidence_at
    # Evidenza ackata nello stesso batch/timestamp dell'outcome cap è
    # pertinente e nuova: >= updated_at, ma watermark consumato stretto
    # impedisce di riusarla una seconda volta.
    evidence_newer = bool(
        evidence_at and isinstance(event.updated_at, datetime)
        and evidence_at >= event.updated_at.replace(tzinfo=None)
        and (not isinstance(consumed, datetime)
             or evidence_at > consumed.replace(tzinfo=None))
        and evidence_key != getattr(event, "recoverable_evidence_key", None))
    if _attempts_value(event) >= 8 and not evidence_newer:
        return "kept_recoverable_cap"
    conditional_ready = (event.last_error_code or "") in {
        "referenced_product_not_confirmed",
        "identity_state_upgrade_without_decision", "archive_vs_confirm",
        "base_revision_unknown"} or \
        (event.last_error_code or "") in _TERMINAL_WITHOUT_BASE_CODES
    # referenced_*_missing: dipendenza ora locale/pending/ackata può
    # chiudere nella stessa closure; immediato solo se backoff scaduto
    # o assente, mai bypass di un next_attempt_at futuro.
    referenced_ready = (event.last_error_code or "") in {
        "referenced_product_missing", "product_reference_missing",
        "alias_reference_missing", "decision_reference_missing",
        "relationship_reference_missing", "config_reference_missing",
        "tracking_reference_missing", "dependency_missing_central"}
    referente_pending = False
    if conditional_ready:
        refs = {_lower_uuid(payload.get(field)) for field in
                ("product_uuid", "related_product_uuid", "source_uuid",
                 "target_uuid")} | {_lower_uuid(event.entity_uuid)}
        for row in db.scalars(select(IdentityOutbox).where(
                IdentityOutbox.status == "pending",
                IdentityOutbox.entity_type.in_(("alias", "decision")))):
            if row.id == event.id:
                continue
            row_payload = _parse_payload(row.payload_json)
            if row_payload is None:
                continue
            if row.entity_type == "alias":
                row_refs = {_lower_uuid(row_payload.get("product_uuid"))}
            else:
                row_refs = {_lower_uuid(row_payload.get(field)) for field in
                            ("product_uuid", "related_product_uuid")}
            if not row_refs & refs:
                continue
            # Bypass backoff solo con referente davvero eleggibile in
            # closure: earlier/actor/change_type/counter/sospensione/
            # envelope/backoff/device verificati, non solo syncabile.
            if _referente_closure_eligible(
                    db, row, row_payload, current=current,
                    actor=actor or event.shipping_actor or event.actor,
                    allowed_conflict_product=(
                        _lower_uuid(event.entity_uuid)
                        if event.entity_type == "product"
                        else _lower_uuid(payload.get("product_uuid")) or None)):
                referente_pending = True
                break
    if event.next_attempt_at is not None and current < event.next_attempt_at \
            and not evidence_newer and not referente_pending:
        return "kept_recoverable_backoff"
    if evidence_newer and _attempts_value(event) >= 8:
        event.attempts = 7
    if evidence_newer:
        event.recoverable_evidence_at = evidence_at
        event.recoverable_evidence_key = evidence_key
    _rotate_recoverable(
        db, event, current,
        immediate=evidence_newer or conditional_ready or referenced_ready)
    return "rotated"


def _reevaluate_outbox_event(db: Session, event: IdentityOutbox,
                             override: str | None = None, *,
                             actor: str | None = None) -> bool:
    """Riattiva suspended risolti; sospende pending non più eleggibili.

    Strutturale invalido (UUID non canonici, entità/hash/change_type/
    counter/attempts corrotti): mai spedibile e mai riattivato pending;
    chiusura suspended dichiarata con shipping risolto solo dall'owner
    (shipping_actor assente o uguale all'actor, decision actor coerente),
    così la barriera non deadlocka ma un altro actor non risolve
    shipping non suo. Invalido semantico con envelope esatto resta
    suspended con shipping conservato per l'escape root-only/outcome
    gateway. Gli sticky C4 restano sospesi anche senza decisione
    locale visibile.
    """
    if event.status not in {"pending", "suspended"}:
        return False
    payload = _parse_payload(event.payload_json)
    # Precedenza too-large deterministica solo se mai tentato/assegnato:
    # envelope oversized non può essere accettato dal gateway. Se già
    # tentato/assegnato e strutturalmente corrotto, l'originale è ignoto
    # e resta suspended dichiarato (barriera owner), non dead-letter.
    if _counter_ok(event.attempts, 0, MAX_ATTEMPTS) and event.attempts == 0 \
            and event.shipping_counter is None \
            and not _is_sticky_code(event.last_error_code):
        envelope_probe = {
            "contract_version": CONTRACT, "event_uuid": event.event_uuid,
            "device_id": event.device_id or "00000000-0000-4000-8000-000000000000",
            "device_counter": event.device_counter,
            "entity_type": event.entity_type, "entity_uuid": event.entity_uuid,
            "change_type": event.change_type, "base_revision": event.base_revision,
            "actor": _shipping_actor(event) or _actor(actor) or "actor",
            "occurred_at": "2026-01-01T00:00:00Z",
            "payload": payload if payload is not None else event.payload_json,
        }
        if len(json.dumps(envelope_probe, ensure_ascii=False).encode()) > MAX_EVENT_BYTES:
            changed = event.status != "dead_letter" \
                or event.last_error_code != "event_too_large"
            event.status = "dead_letter"
            event.last_error_code = "event_too_large"
            event.next_attempt_at = None
            event.claim_token = None
            event.claimed_at = None
            event.shipping_actor = None
            if changed:
                event.updated_at = datetime.now()
            return changed
    structural = _event_structural_invalid(event, payload)
    if structural:
        suspension = event.last_error_code if _is_sticky_code(event.last_error_code) \
            else "invalid_payload_local"
    elif _is_sticky_code(event.last_error_code) and event.status == "suspended" \
            and event.attempts:
        suspension = event.last_error_code
    else:
        suspension = _full_suspension(db, event.entity_type, payload, override)
        if payload.get("_tombstone_missing") is True:
            suspension = "tombstone_payload_missing_local"
        current_device = get_device_id(db)
        if event.device_id and current_device and event.device_id != current_device:
            suspension = "device_mismatch_local"
    if suspension:
        changed = event.status != "suspended" or event.last_error_code != suspension
        if structural:
            effective_actor = _actor(actor)
            decision_actor_mismatch = bool(
                effective_actor and event.entity_type == "decision"
                and payload is not None
                and (_actor(payload.get("actor") or event.actor) or "")
                != effective_actor)
            # Owner shipping risolve anche se decision actor diverso
            # (chiusura locale, nessuna spedizione): altrimenti nessun
            # actor potrebbe mai sollevare la barriera. Senza shipping
            # owner, decide il decision actor.
            shipping_actor = _shipping_actor(event)
            can_resolve_shipping = (
                effective_actor is not None
                and shipping_actor == effective_actor) or (
                shipping_actor is None
                and not decision_actor_mismatch)
            # Shipping counter stesso corrotto: conservarlo come
            # evidenza dichiarata. Cancellarlo renderebbe l'evento
            # apparentemente valido e la rivalutazione successiva lo
            # riattiverebbe/rispedirebbe con esito precedente ignoto;
            # un counter invalido non è comunque barriera assegnata.
            if can_resolve_shipping and (
                    event.shipping_counter is None
                    or _counter_ok(event.shipping_counter, 1, MAX_SAFE_INTEGER)) and (
                    event.shipping_counter is not None
                    or event.shipping_actor is not None):
                event.shipping_counter = None
                event.shipping_actor = None
                changed = True
        event.status = "suspended"
        event.last_error_code = suspension
        event.next_attempt_at = None
        event.claim_token = None
        event.claimed_at = None
        if changed:
            event.updated_at = datetime.now()
        return changed
    if event.status == "suspended":
        if event.attempts and _is_suspended_code(event.last_error_code):
            # Outcome sospeso già consumato: nuovo evento causale, counter
            # di spedizione riassegnato al claim. Mai riassegnare un evento
            # mai tentato ma già assegnato (envelope esatto da conservare).
            event.event_uuid = str(uuid.uuid4())
            event.shipping_counter = None
            event.shipping_actor = None
            event.conflict_id = None
            event.attempts = 0
        event.status = "pending"
        event.last_error_code = None
        event.next_attempt_at = None
        event.updated_at = datetime.now()
        return True
    return False

def _discard_outbox_event(db: Session, event: IdentityOutbox) -> None:
    """Cancella davvero: expunge di un persistente annullerebbe il DELETE."""
    if event in db.new:
        db.expunge(event)
    elif event not in db.deleted:
        db.delete(event)


def enqueue_event(
    db: Session,
    entity_type: str,
    payload: dict[str, Any] | None,
    *,
    actor: str | None = None,
    occurred_at: datetime | None = None,
    suspension_override: str | None = None,
) -> IdentityOutbox | None:
    """Accoda/coalesce un evento; idempotente su contenuto già ackato/pendente."""
    if not payload or not isinstance(payload, dict) \
            or not _bounded_json_value(payload):
        return None
    payload = dict(payload)
    marker_suspension = payload.pop("_suspension_code", None)
    if marker_suspension is not None and not _is_suspended_code(marker_suspension):
        marker_suspension = "invalid_payload_local"
    # Marker locale conservato nel payload outbox: la rivalutazione deve
    # mantenere il codice tombstone, mai degradarlo a invalid generico.
    # È sospeso e _local_invalid_code lo blocca se mai tentasse l'envelope.
    if marker_suspension and not suspension_override:
        suspension_override = marker_suspension
    if not _enum_ok(entity_type, _KNOWN_ENTITY_TYPES):
        return None
    try:
        entity_uuid = _entity_uuid(entity_type, payload)
    except (KeyError, TypeError, ValueError):
        return None
    if not _valid_uuid(entity_uuid):
        return None
    digest = _payload_hash(payload)
    state = _state(db, entity_type, entity_uuid)
    if _coherent_acked_payload(state) is not None \
            and state.payload_hash == digest:
        return None
    outbox_cache = db.info.get("identity_sync_outbox_cache")
    if isinstance(outbox_cache, dict):
        pending = list(outbox_cache.get((entity_type, entity_uuid), []))
    else:
        pending = list(db.execute(
            select(IdentityOutbox).where(
                IdentityOutbox.entity_type == entity_type,
                func.lower(IdentityOutbox.entity_uuid) == entity_uuid,
                IdentityOutbox.status.in_(("pending", "pushing", "suspended", "conflict", "dead_letter")),
            ).order_by(IdentityOutbox.device_counter),
            execution_options={"autoflush": False},
        ).scalars())
    pending = [o for o in pending if o not in db.deleted]
    if not isinstance(outbox_cache, dict):
        # Oggetti appena aggiunti nella stessa transazione non sono in DB.
        # Con cache snapshot la cache è già mantenuta da enqueue_event:
        # niente scan db.new O(n^2) su snapshot grandi.
        pending += [o for o in db.new if isinstance(o, IdentityOutbox)
                    and o.entity_type == entity_type
                    and _lower_uuid(o.entity_uuid) == entity_uuid and o not in pending]
    suspension = _full_suspension(db, entity_type, payload, suspension_override)
    current_device = get_device_id(db)
    for existing in pending:
        if existing.payload_hash != digest:
            continue
        if existing.status == "conflict" and _is_recoverable_code(existing.last_error_code) \
                and not suspension:
            # Rotazione solo se la condizione può cambiare e nessun newer
            # spedito/ackato rende il recoverable obsoleto o da preservare.
            action = _handle_recoverable_conflict(db, existing, datetime.now(), actor=actor)
            if action == "deleted_newer_acked":
                return None
            if action == "rebased_newer_unshipped":
                continue
            return existing
        if existing.device_id and current_device and existing.device_id != current_device:
            if existing.status in {"pending", "suspended"} and not existing.attempts \
                    and existing.shipping_counter is None:
                # Mai visto né assegnato: riassegna al device corrente.
                existing.device_id = current_device
                existing.shipping_actor = None
                _reevaluate_outbox_event(db, existing, suspension_override, actor=actor)
                return existing
            if existing.status in {"pending", "suspended", "pushing"}:
                # Spedito/assegnato altro device: envelope esatto intatto,
                # nessun duplicato corrente che superi la barriera.
                return existing
            continue
        _reevaluate_outbox_event(db, existing, suspension_override, actor=actor)
        return existing
    change_type = _change_type(entity_type, payload)
    # Terminale mai esistito centralmente: non coalescere in un pending
    # confirmed mai tentato creando un superseded base_revision=0.
    terminal_incoherent_suspended = bool(
        suspension_override and _acked_state_incoherent(state))
    if entity_type in {"alias", "relationship"} and _enum_ok(payload.get("status"), {"superseded", "expired"}):
        acked = _coherent_acked_payload(state) is not None
        attempted = any(e.attempts or e.shipping_counter is not None
                        or e.status in {"pushing", "conflict", "dead_letter"}
                        for e in pending)
        if not acked and not attempted \
                and not terminal_incoherent_suspended:
            for existing in pending:
                if existing.status in {"pending", "suspended"} and not existing.attempts \
                        and existing.shipping_counter is None \
                        and not _is_sticky_code(existing.last_error_code):
                    _discard_outbox_event(db, existing)
            return None
    for existing in list(pending):
        if existing.status == "suspended" and existing.attempts \
                and _is_suspended_code(existing.last_error_code) \
                and not _is_sticky_code(existing.last_error_code):
            _discard_outbox_event(db, existing)
            pending.remove(existing)
        elif existing.status == "dead_letter" and existing.payload_hash != digest \
                and (existing.last_error_code in {
                    "event_too_large", "invalid_payload_local"}
                     or _is_invalid_outcome_code(existing.last_error_code)):
            # Payload corretto successivo supersede dead invalido/too-large
            # obsoleto (outcome noto, nessuna revisione centrale): mai
            # entità bloccata per sempre dal vecchio payload.
            _discard_outbox_event(db, existing)
            pending.remove(existing)
    # Coalescing: evento mai tentato = mai visto dal centrale, si aggiorna
    # in posto conservando counter/ordine e base_revision originale.
    for existing in reversed(pending):
        if existing.status in {"pending", "suspended"} and not existing.attempts \
                and existing.shipping_counter is None:
            if existing.device_id and current_device and existing.device_id != current_device:
                existing.device_id = current_device
            existing.shipping_actor = None
            # Recoverable più vecchio: il newer mai spedito ne eredita la
            # base e lo rende obsoleto, senza mutare eventi spediti.
            for older in list(pending):
                if _is_earlier(older, existing) \
                        and older.status == "conflict" \
                        and _is_recoverable_code(older.last_error_code):
                    existing.base_revision = older.base_revision \
                        if _counter_ok(older.base_revision, 0,
                                       MAX_SAFE_INTEGER) \
                        else MAX_SAFE_INTEGER + 1
                    _discard_outbox_event(db, older)
                    pending.remove(older)
            existing.payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
            existing.payload_hash = digest
            existing.change_type = change_type
            existing.actor = _actor(actor) or _actor(existing.actor)
            existing.status = "suspended" if suspension else "pending"
            existing.updated_at = datetime.now()
            existing.next_attempt_at = None
            existing.last_error_code = suspension
            return existing
    base_revision = _bounded_revision(state)
    for existing in pending:
        if existing.status in {"pending", "pushing", "suspended", "conflict", "dead_letter"}:
            # Base raw corrotta/oltre max-safe: sentinel oltre bound,
            # nuovo evento dichiarato invalido, mai crash/bypass.
            candidate = existing.base_revision + 1 \
                if _counter_ok(existing.base_revision, 0,
                               MAX_SAFE_INTEGER) \
                else MAX_SAFE_INTEGER + 1
            base_revision = max(base_revision, candidate)
    # Terminale alias/relazione senza base centrale: non è mai esistito
    # centrale, niente evento (il validator lo rifiuterebbe).
    if entity_type in {"alias", "relationship"} and _enum_ok(payload.get("status"), {"superseded", "expired"}) and base_revision < 1 \
            and not terminal_incoherent_suspended:
        return None
    event = IdentityOutbox(
        event_uuid=str(uuid.uuid4()),
        device_counter=_next_counter(db),
        entity_type=entity_type,
        entity_uuid=entity_uuid,
        change_type=change_type,
        base_revision=base_revision,
        actor=_actor(actor),
        payload_json=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        payload_hash=digest,
        status="suspended" if suspension else "pending",
        device_id=get_device_id(db),
        last_error_code=suspension,
        attempts=0,
        created_at=occurred_at or datetime.now(),
        updated_at=datetime.now(),
    )
    db.add(event)
    if isinstance(outbox_cache, dict):
        outbox_cache.setdefault((entity_type, entity_uuid), []).append(event)
    return event


def _enqueue_product_ref(db: Session, product_id: int | None, *, actor: str | None,
                         suspension_override: str | None = None,
                         referenced: bool = False) -> None:
    product = _by_id(db, Product, product_id)
    if product is not None:
        enqueue_event(db, "product", product_payload(
            db, product, referenced=referenced or _has_referente(db, product)),
                      actor=actor, suspension_override=suspension_override)


def _cancel_or_terminal(db: Session, entity_type: str, entity_uuid: str, terminal_payload: dict[str, Any] | None, *, actor: str | None,
                        suspension_override: str | None = None) -> None:
    """Cancellazione locale senza perdere terminali già visti dal centrale.

    Mai visto centrale: gli eventi mai tentati spariscono e nessun terminale
    viene creato. Già ackato/tentato: il terminale coalesce nell'eventuale
    update mai tentato (stessa base_revision) oppure segue in coda dopo
    l'evento tentato/conflitto/dead, gated dalla stessa entità.
    """
    entity_uuid = _lower_uuid(entity_uuid)
    state = _state(db, entity_type, entity_uuid)
    acked = _coherent_acked_payload(state) is not None
    acked_incoherent = _acked_state_incoherent(state)
    existing_events = list(db.execute(
        select(IdentityOutbox).where(
            IdentityOutbox.entity_type == entity_type,
            func.lower(IdentityOutbox.entity_uuid) == entity_uuid,
            IdentityOutbox.status.in_(("pending", "pushing", "suspended", "conflict", "dead_letter")),
        ).order_by(IdentityOutbox.device_counter),
        execution_options={"autoflush": False},
    ).scalars())
    existing_events = [e for e in existing_events if e not in db.deleted]
    existing_events += [o for o in db.new if isinstance(o, IdentityOutbox)
                        and o.entity_type == entity_type
                        and _lower_uuid(o.entity_uuid) == entity_uuid
                        and o not in existing_events]
    seen_centrally = acked or acked_incoherent or any(
        e.attempts or e.shipping_counter is not None
        or e.status in {"pushing", "conflict", "dead_letter"}
        or _is_sticky_code(e.last_error_code) for e in existing_events)
    if seen_centrally and terminal_payload is None:
        last = _last_acked_payload(db, entity_type, entity_uuid, state)
        if last is not None and entity_type in {"alias", "relationship"}:
            terminal_payload = {**last, "status": "superseded"}
        elif last is not None and entity_type == "product":
            terminal_payload = {**last, "status": "archived", "merged_into_uuid": None}
        elif entity_type == "decision":
            for existing in existing_events:
                if existing.status == "pending" and not _is_sticky_code(existing.last_error_code):
                    existing.status = "suspended"
                    existing.last_error_code = "invalid_payload_local"
                    existing.next_attempt_at = None
            return
        else:
            # Terminale ackato non ricostruibile: marker sospeso dichiarato,
            # mai cancellazione silenziosa.
            marker_key = "product_uuid" if entity_type in {
                "config", "tracking"} else f"{entity_type}_uuid"
            enqueue_event(db, entity_type, {
                marker_key: entity_uuid,
                "_suspension_code": "tombstone_payload_missing_local",
                "_tombstone_missing": True,
            }, actor=actor)
            return
    if terminal_payload and seen_centrally:
        if acked_incoherent and not acked and not suspension_override:
            # Tombstone con state incoerente: suspended dichiarato.
            suspension_override = "dependency_missing_local"
        enqueue_event(db, entity_type, terminal_payload, actor=actor,
                      suspension_override=suspension_override)
        return
    for existing in existing_events:
        if existing.status in {"pending", "suspended"} and not existing.attempts \
                and existing.shipping_counter is None \
                and not _is_sticky_code(existing.last_error_code):
            _discard_outbox_event(db, existing)

def _original_value(obj: Any, attr: str) -> Any:
    try:
        history = sa_inspect(obj).attrs[attr].history
        return history.deleted[0] if history.deleted else getattr(obj, attr, None)
    except Exception:  # noqa: BLE001 - oggetto nuovo/non mappato
        return getattr(obj, attr, None)


def _invalidate_row_assertions(db: Session, *, invoice_row_ids: set[int] | None = None,
                               invoice_ids: set[int] | None = None) -> int:
    """C6 non è attivo: invalida solo eventuali asserzioni legacy in outbox."""
    events = list(db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_type == "row_assertion",
        IdentityOutbox.status.in_(("pending", "suspended")),
        IdentityOutbox.attempts == 0,
        IdentityOutbox.shipping_counter.is_(None),
    ), execution_options={"autoflush": False}))
    if invoice_row_ids is None and invoice_ids is None:
        targets = events
    else:
        hashes: set[str] = set()
        row_keys: set[str] = set()
        if invoice_ids:
            hashes.update(str(h) for h in db.scalars(select(Invoice.hash_file).where(
                Invoice.id.in_(invoice_ids)), execution_options={"autoflush": False}) if h)
        if invoice_row_ids:
            rows = list(db.execute(select(InvoiceRow.id, InvoiceRow.invoice_id, Invoice.hash_file)
                .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
                .where(InvoiceRow.id.in_(invoice_row_ids)),
                execution_options={"autoflush": False}))
            for row_id, invoice_id, source_hash in rows:
                ids = list(db.scalars(select(InvoiceRow.id).where(
                    InvoiceRow.invoice_id == invoice_id).order_by(InvoiceRow.id),
                    execution_options={"autoflush": False}))
                if row_id in ids and source_hash:
                    row_keys.add(f"{source_hash}:{ids.index(row_id)}")
        targets = []
        for event in events:
            payload = _parse_payload(event.payload_json) or {}
            if (isinstance(payload.get("row_key"), str)
                    and payload["row_key"] in row_keys) or (
                    isinstance(payload.get("invoice_source_hash"), str)
                    and payload["invoice_source_hash"] in hashes):
                targets.append(event)
    for event in targets:
        db.delete(event)
    return len(targets)


def capture_matcher_bulk(db: Session, invoice_row_ids: list[int]) -> int:
    """Hook bulk matcher, prima delle scritture Core del blocco.

    Il matcher scrive match con insert/update Core (niente before_flush
    ORM): qui si invalidano eventuali asserzioni pendenti delle righe
    toccate, perché stanno per cambiare. Dopo i chunk di scrittura il
    matcher chiama ``capture_row_assertions`` per accodare lo stato
    finale (C6).
    """
    if not invoice_row_ids or get_sync_mode(db) != "on":
        return 0
    return _invalidate_row_assertions(db, invoice_row_ids=set(invoice_row_ids))


def capture_row_assertions(db: Session, invoice_row_ids: list[int]) -> int:
    """C6: accoda le asserzioni riga correnti per le righe indicate.

    Solo payload affidabili (``row_assertion_payload`` fail-closed);
    un match non più affidabile invalida l'eventuale asserzione
    pendente invece di lasciarla partire stantia. Ritorna quante
    asserzioni sono state accodate/coalesce.
    """
    if not invoice_row_ids or get_sync_mode(db) != "on":
        return 0
    enqueued = 0
    for row_id in invoice_row_ids:
        match = db.scalars(select(InvoiceRowMatch).where(
            InvoiceRowMatch.invoice_row_id == row_id),
            execution_options={"autoflush": False}).first()
        payload = row_assertion_payload(db, match) if match is not None else None
        if payload and enqueue_event(db, "row_assertion", payload) is not None:
            enqueued += 1
        elif match is not None:
            _invalidate_row_assertions(db, invoice_row_ids={row_id})
    return enqueued


def capture_before_flush(session: Session) -> None:
    """Cattura transazionale mutazioni stabili; no-op off/shadow/suppress."""
    if session.info.get("identity_sync_suppress"):
        return
    relevant_types = (Product, ProductAlias, ProductRelationship, ProductMatchDecision,
                      ProductConfig, ProductTracking, InvoiceRowMatch, Supplier,
                      Invoice, InvoiceRow, AppSetting)
    new_dirty = [o for o in list(session.new) + list(session.dirty) if isinstance(o, relevant_types)]
    deleted = [o for o in session.deleted if isinstance(o, relevant_types)]
    if not new_dirty and not deleted:
        return
    try:
        if get_sync_mode(session) != "on" or not primary_status(session)["primary_confirmed"]:
            return
    except Exception:  # noqa: BLE001 - DB parziale/migrazione: niente cattura
        return
    session.info["identity_sync_suppress"] = True
    try:
        get_device_id(session, create=True)
        actor = None
        try:
            from .central_identity import current_identity
            identity = current_identity.get()
            actor = identity.username if identity else None
        except Exception:  # noqa: BLE001
            actor = None
        order = {Supplier: -3, Invoice: -2, InvoiceRow: -1, AppSetting: -1,
                 Product: 0, ProductAlias: 1, ProductRelationship: 2,
                 ProductMatchDecision: 3, ProductConfig: 4, ProductTracking: 5,
                 InvoiceRowMatch: 6}
        for obj in new_dirty:
            if isinstance(obj, (Product, ProductAlias, ProductRelationship, ProductMatchDecision)) and not getattr(obj, "uuid", None):
                obj.uuid = str(uuid.uuid4())
        # Effetti di undo/resolve/merge: decisione sospesa fino C4, quindi
        # anche alias/prodotto/config modificati nella stessa transazione
        # restano sospesi (mai push dell'effetto senza la decisione).
        effect_suspension = ("decision_effect_suspended_until_c4" if any(
            isinstance(o, ProductMatchDecision) and o.action in _SUSPENDED_DECISION_ACTIONS
            for o in new_dirty) else None)
        referenced_ids = set()
        for obj in new_dirty:
            stable_ref = (
                (isinstance(obj, ProductAlias) and _alias_syncable(alias_payload(session, obj) or {}))
                or (isinstance(obj, ProductMatchDecision) and obj.action in {
                    "confirm_same", "assign_cluster", "create_product_assign",
                    "create_product", "mark_variants"} and decision_payload(session, obj) is not None))
            if not stable_ref:
                continue
            for attr in ("product_id", "source_product_id", "target_product_id", "related_product_id"):
                value = getattr(obj, attr, None)
                if value:
                    referenced_ids.add(value)
                original = _original_value(obj, attr)
                if original:
                    referenced_ids.add(original)
        for obj in sorted(new_dirty, key=lambda o: order[type(o)]):
            if isinstance(obj, Supplier):
                # Chiave fornitore cambiata: tutti gli alias stabili di quel
                # fornitore vanno riasseriti con la nuova chiave.
                if obj.id:
                    for alias in session.scalars(select(ProductAlias).where(
                            ProductAlias.supplier_id == obj.id,
                            ProductAlias.status.in_(("confirmed", "rejected", "superseded", "expired"))),
                            execution_options={"autoflush": False}):
                        payload = alias_payload(session, alias)
                        if payload:
                            _enqueue_product_ref(session, alias.product_id, actor=actor or alias.decided_by, suspension_override=effect_suspension, referenced=_alias_syncable(payload))
                            enqueue_event(session, "alias", payload, actor=actor or alias.decided_by, suspension_override=effect_suspension)
            elif isinstance(obj, Invoice):
                if obj.id:
                    _invalidate_row_assertions(session, invoice_ids={obj.id})
            elif isinstance(obj, InvoiceRow):
                if obj.id:
                    _invalidate_row_assertions(session, invoice_row_ids={obj.id})
            elif isinstance(obj, AppSetting):
                if obj.key == "product_identity_v1_mode" and str(obj.value).lower() != "on":
                    _invalidate_row_assertions(session)
            elif isinstance(obj, Product):
                payload = product_payload(session, obj, referenced=obj.id in referenced_ids)
                if payload:
                    enqueue_event(session, "product", payload, actor=actor,
                                  suspension_override=effect_suspension)
                elif obj.uuid:
                    # Downgrade confirmed->provisional/legacy o nome invalido:
                    # se già centrale, riasserisci (conflitto downgrade a
                    # valle); se mai visto, cancella l'eventuale pending.
                    downgrade = product_payload(session, obj, referenced=True)
                    _cancel_or_terminal(session, "product", str(obj.uuid).lower(),
                                        downgrade, actor=actor,
                                        suspension_override=effect_suspension)
            elif isinstance(obj, ProductAlias):
                payload = alias_payload(session, obj)
                if payload:
                    _enqueue_product_ref(session, obj.product_id, actor=actor or obj.decided_by, suspension_override=effect_suspension, referenced=_alias_syncable(payload))
                    enqueue_event(session, "alias", payload, actor=actor or obj.decided_by, suspension_override=effect_suspension)
                elif obj.uuid:
                    terminal = alias_payload(session, obj, status_override="superseded")
                    _cancel_or_terminal(session, "alias", str(obj.uuid).lower(), terminal, actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, ProductRelationship):
                payload = relationship_payload(session, obj)
                if payload:
                    _enqueue_product_ref(session, obj.source_product_id, actor=actor or obj.decided_by, suspension_override=effect_suspension)
                    _enqueue_product_ref(session, obj.target_product_id, actor=actor or obj.decided_by, suspension_override=effect_suspension)
                    enqueue_event(session, "relationship", payload, actor=actor or obj.decided_by, suspension_override=effect_suspension)
                elif obj.uuid:
                    terminal = relationship_payload(session, obj, status_override="superseded")
                    _cancel_or_terminal(session, "relationship", str(obj.uuid).lower(), terminal, actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, ProductMatchDecision):
                payload = decision_payload(session, obj)
                if payload:
                    _enqueue_product_ref(session, obj.product_id, actor=obj.actor, suspension_override=effect_suspension, referenced=obj.action in {"confirm_same", "assign_cluster", "create_product_assign", "create_product", "mark_variants"})
                    _enqueue_product_ref(session, obj.related_product_id, actor=obj.actor, suspension_override=effect_suspension, referenced=obj.action in {"confirm_same", "assign_cluster", "create_product_assign", "create_product", "mark_variants"})
                    alias = _by_id(session, ProductAlias, obj.alias_id)
                    if alias is not None:
                        alias_p = alias_payload(session, alias)
                        if alias_p:
                            _enqueue_product_ref(session, alias.product_id, actor=obj.actor, suspension_override=effect_suspension, referenced=_alias_syncable(alias_p))
                            enqueue_event(session, "alias", alias_p, actor=obj.actor, suspension_override=effect_suspension)
                    enqueue_event(session, "decision", payload, actor=obj.actor)
                elif obj.uuid:
                    _cancel_or_terminal(session, "decision", str(obj.uuid).lower(),
                                        None, actor=actor)
            elif isinstance(obj, ProductConfig):
                original_product_id = _original_value(obj, "product_id")
                if original_product_id and original_product_id != obj.product_id:
                    old_uuid = _product_uuid(session, original_product_id)
                    if old_uuid:
                        _cancel_or_terminal(session, "config", old_uuid, {
                            "product_uuid": old_uuid, "display_name": None,
                            "manufacturer": None, "category": None, "subcategory": None,
                            "pieces_per_pack": None, "normalization_unit": None}, actor=actor,
                                        suspension_override=effect_suspension)
                _enqueue_product_ref(session, obj.product_id, actor=actor, suspension_override=effect_suspension)
                enqueue_event(session, "config", config_payload(session, obj), actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, ProductTracking):
                original_product_id = _original_value(obj, "product_id")
                if original_product_id and original_product_id != obj.product_id:
                    old_uuid = _product_uuid(session, original_product_id)
                    if old_uuid:
                        _cancel_or_terminal(session, "tracking", old_uuid,
                                            {"product_uuid": old_uuid, "enabled": False}, actor=actor,
                                            suspension_override=effect_suspension)
                _enqueue_product_ref(session, obj.product_id, actor=actor, suspension_override=effect_suspension)
                enqueue_event(session, "tracking", tracking_payload(session, obj), actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, InvoiceRowMatch):
                # C6: un match affidabile applicato genera l'asserzione
                # riga in outbox (payload fail-closed: solo confirmed/
                # auto_high in `on`, prodotto attivo/confermato, hash
                # fattura presente). Le asserzioni nascono qui, cioè
                # all'import/matching dell'amministrazione: gli altri PC
                # non importano e le ricevono solo via pull. Se il match
                # non è (più) affidabile, l'eventuale asserzione pendente
                # per la riga viene invalidata, mai spedita stantia.
                payload = row_assertion_payload(session, obj)
                if payload:
                    enqueue_event(session, "row_assertion", payload, actor=actor)
                elif obj.invoice_row_id:
                    _invalidate_row_assertions(session, invoice_row_ids={obj.invoice_row_id})
        for obj in deleted:
            if isinstance(obj, Supplier) and obj.id:
                for alias in session.scalars(select(ProductAlias).where(
                        ProductAlias.supplier_id == obj.id,
                        ProductAlias.status.in_(("confirmed", "rejected"))),
                        execution_options={"autoflush": False}):
                    terminal = alias_payload(session, alias, status_override="superseded")
                    if terminal and alias.uuid:
                        _cancel_or_terminal(session, "alias", str(alias.uuid).lower(), terminal, actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, Invoice) and obj.id:
                _invalidate_row_assertions(session, invoice_ids={obj.id})
            elif isinstance(obj, InvoiceRow) and obj.id:
                _invalidate_row_assertions(session, invoice_row_ids={obj.id})
            elif isinstance(obj, ProductConfig):
                payload = config_payload(session, obj)
                if payload:
                    _cancel_or_terminal(session, "config", payload["product_uuid"],
                                        {**payload, "display_name": None, "manufacturer": None,
                                         "category": None, "subcategory": None,
                                         "pieces_per_pack": None, "normalization_unit": None}, actor=actor,
                                        suspension_override=effect_suspension)
            elif isinstance(obj, ProductTracking):
                payload = tracking_payload(session, obj)
                if payload:
                    _cancel_or_terminal(session, "tracking", payload["product_uuid"],
                                        {**payload, "enabled": False}, actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, ProductAlias) and obj.uuid:
                terminal = alias_payload(session, obj, status_override="superseded")
                _cancel_or_terminal(session, "alias", str(obj.uuid).lower(), terminal, actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, ProductRelationship) and obj.uuid:
                terminal = relationship_payload(session, obj, status_override="superseded")
                _cancel_or_terminal(session, "relationship", str(obj.uuid).lower(), terminal, actor=actor, suspension_override=effect_suspension)
            elif isinstance(obj, Product) and obj.uuid:
                # Cascade DB può rimuovere dipendenti senza session.deleted:
                # terminali espliciti per alias/relazioni/config/tracking.
                if obj.id:
                    for alias in session.scalars(select(ProductAlias).where(
                            ProductAlias.product_id == obj.id),
                            execution_options={"autoflush": False}):
                        if alias.uuid:
                            terminal = alias_payload(session, alias, status_override="superseded")
                            _cancel_or_terminal(session, "alias", str(alias.uuid).lower(),
                                                terminal, actor=actor,
                                                suspension_override=effect_suspension)
                    for rel in session.scalars(select(ProductRelationship).where(
                            (ProductRelationship.source_product_id == obj.id)
                            | (ProductRelationship.target_product_id == obj.id)),
                            execution_options={"autoflush": False}):
                        if rel.uuid:
                            terminal = relationship_payload(session, rel, status_override="superseded")
                            _cancel_or_terminal(session, "relationship", str(rel.uuid).lower(),
                                                terminal, actor=actor,
                                                suspension_override=effect_suspension)
                    for config in session.scalars(select(ProductConfig).where(
                            ProductConfig.product_id == obj.id),
                            execution_options={"autoflush": False}):
                        _cancel_or_terminal(session, "config", str(obj.uuid).lower(), {
                            "product_uuid": str(obj.uuid).lower(), "display_name": None,
                            "manufacturer": None, "category": None, "subcategory": None,
                            "pieces_per_pack": None, "normalization_unit": None},
                            actor=actor, suspension_override=effect_suspension)
                    for tracking in session.scalars(select(ProductTracking).where(
                            ProductTracking.product_id == obj.id),
                            execution_options={"autoflush": False}):
                        _cancel_or_terminal(session, "tracking", str(obj.uuid).lower(),
                                            {"product_uuid": str(obj.uuid).lower(), "enabled": False},
                                            actor=actor, suspension_override=effect_suspension)
                payload = product_payload(session, obj, referenced=True)
                terminal = {**payload, "status": "archived", "merged_into_uuid": None} if payload else None
                _cancel_or_terminal(session, "product", str(obj.uuid).lower(), terminal, actor=actor, suspension_override=effect_suspension)
    finally:
        session.info.pop("identity_sync_suppress", None)


def _last_acked_payload(db: Session, entity_type: str, entity_uuid: str,
                        state: IdentitySyncEntityState | None) -> dict[str, Any] | None:
    """Payload ackato solo coerente: state incoerente non ricostruisce."""
    coherent = _coherent_acked_payload(state)
    if coherent is not None:
        return coherent
    rows = db.execute(select(
        IdentityOutbox.payload_json, IdentityOutbox.payload_hash).where(
        IdentityOutbox.entity_type == entity_type,
        func.lower(IdentityOutbox.entity_uuid) == _lower_uuid(entity_uuid),
        IdentityOutbox.status == "acked")
        .order_by(IdentityOutbox.device_counter.desc()),
        execution_options={"autoflush": False}).all()
    for raw, payload_hash in rows:
        parsed = _parse_payload(raw)
        if parsed is None or payload_hash != _payload_hash(parsed):
            continue
        try:
            if _entity_uuid(entity_type, parsed) == _lower_uuid(entity_uuid) \
                    and _local_invalid_code(entity_type, parsed) is None:
                return parsed
        except Exception:  # noqa: BLE001 - payload legacy incompleto
            continue
    return None


def snapshot_events(db: Session, *, actor: str | None) -> list[tuple[str, dict[str, Any]]]:
    """Snapshot stabile corrente in ordine dipendenze (attivazione/shadow).

    Include tombstone/downgrade di entità già ackate e cancellate o
    declassate mentre la sync era off, terminali ackati e cancellazioni
    config/tracking; esclude i suggeriti mai ackati. Da C6 include anche
    le asserzioni riga affidabili correnti (``row_assertion_payload``
    fail-closed), emesse dopo prodotti e decisioni.
    Gli effetti di decisioni undo/resolve/merge non ancora ackate sono
    marcati ``_suspension_code`` nel payload interno snapshot (rimosso
    prima dell'envelope) e restano sospesi fino C4.
    """
    products = list(db.scalars(select(Product).order_by(Product.id)))
    suppliers = list(db.scalars(select(Supplier).order_by(Supplier.id)))
    aliases_all = list(db.scalars(select(ProductAlias).order_by(ProductAlias.id)))
    relationships_all = list(db.scalars(select(ProductRelationship).order_by(ProductRelationship.id)))
    configs = list(db.scalars(select(ProductConfig).order_by(ProductConfig.product_id)))
    tracking = list(db.scalars(select(ProductTracking).order_by(ProductTracking.product_id)))
    decisions = list(db.scalars(select(ProductMatchDecision).where(
        ProductMatchDecision.action.in_(_HUMAN_ACTIONS)).order_by(ProductMatchDecision.id)))
    states: dict[tuple[str, str], IdentitySyncEntityState] = {}
    for state_row in db.scalars(select(IdentitySyncEntityState)):
        key = _entity_key(state_row.entity_type, state_row.entity_uuid)
        states[key] = _prefer_state(states.get(key), state_row)
    previous_cache = db.info.get("identity_sync_payload_cache")
    previous_states = db.info.get("identity_sync_state_cache")
    db.info["identity_sync_payload_cache"] = {
        **{(Product, p.id): p for p in products},
        **{(Supplier, s.id): s for s in suppliers},
        **{(ProductAlias, a.id): a for a in aliases_all},
        **{(ProductMatchDecision, d.id): d for d in decisions},
    }
    previous_product_uuid_cache = db.info.get("identity_sync_product_uuid_cache")
    db.info["identity_sync_product_uuid_cache"] = {
        str(p.uuid).lower(): p for p in products if p.uuid}
    db.info["identity_sync_state_cache"] = states
    try:
        def was_acked(entity_type: str, entity_uuid: str | None) -> bool:
            state = states.get(_entity_key(entity_type, entity_uuid or ""))
            return _coherent_acked_payload(state) is not None

        def acked_incoherent(entity_type: str,
                             entity_uuid: str | None) -> bool:
            state = states.get(_entity_key(entity_type, entity_uuid or ""))
            return _acked_state_incoherent(state)

        # Entità toccate da decisioni sospese non ackate: effetti sospesi.
        suspended_refs: set[tuple[str, str]] = set()
        for decision in decisions:
            if decision.action not in _SUSPENDED_DECISION_ACTIONS:
                continue
            if was_acked("decision", str(decision.uuid).lower() if decision.uuid else None):
                continue
            for product_id in (decision.product_id, decision.related_product_id):
                product_uuid = _product_uuid(db, product_id)
                if product_uuid:
                    suspended_refs.add(("product", product_uuid))
                    suspended_refs.add(("config", product_uuid))
                    suspended_refs.add(("tracking", product_uuid))
            alias = _by_id(db, ProductAlias, decision.alias_id)
            if alias is not None and alias.uuid:
                suspended_refs.add(("alias", str(alias.uuid).lower()))
                product_uuid = _product_uuid(db, alias.product_id)
                if product_uuid:
                    suspended_refs.add(("product", product_uuid))
                    suspended_refs.add(("config", product_uuid))
                    suspended_refs.add(("tracking", product_uuid))
            target = _by_id(db, ProductMatchDecision, decision.undo_of_id) \
                if getattr(decision, "undo_of_id", None) else None
            if target is not None:
                for product_id in (target.product_id, target.related_product_id):
                    product_uuid = _product_uuid(db, product_id)
                    if product_uuid:
                        suspended_refs.add(("product", product_uuid))
                        suspended_refs.add(("config", product_uuid))
                        suspended_refs.add(("tracking", product_uuid))
                target_alias = _by_id(db, ProductAlias, target.alias_id)
                if target_alias is not None and target_alias.uuid:
                    suspended_refs.add(("alias", str(target_alias.uuid).lower()))
        # Effetti merge/undo: alias ripuntati e relazioni tra i prodotti
        # coinvolti restano sospesi con la decisione fino a C4.
        suspended_products = {uuid for kind, uuid in suspended_refs if kind == "product"}
        if suspended_products:
            for alias in aliases_all:
                if _product_uuid(db, alias.product_id) in suspended_products and alias.uuid:
                    suspended_refs.add(("alias", str(alias.uuid).lower()))
            for rel in relationships_all:
                if {_product_uuid(db, rel.source_product_id),
                        _product_uuid(db, rel.target_product_id)} & suspended_products and rel.uuid:
                    suspended_refs.add(("relationship", str(rel.uuid).lower()))

        aliases: list[ProductAlias] = []
        alias_terminal_override: dict[int, str] = {}
        for alias in aliases_all:
            if alias.status in {"confirmed", "rejected"}:
                aliases.append(alias)
            elif alias.status in {"superseded", "expired"} and (
                    was_acked("alias", str(alias.uuid).lower() if alias.uuid else None)
                    or acked_incoherent(
                        "alias", str(alias.uuid).lower() if alias.uuid else None)):
                aliases.append(alias)
            elif was_acked("alias", str(alias.uuid).lower() if alias.uuid else None) \
                    or acked_incoherent(
                        "alias", str(alias.uuid).lower() if alias.uuid else None):
                # Downgrade a suggested/altro mentre off: terminale esplicito.
                aliases.append(alias)
                alias_terminal_override[alias.id] = "superseded"
        relationships: list[ProductRelationship] = []
        rel_terminal_override: dict[int, str] = {}
        for rel in relationships_all:
            if rel.status == "confirmed":
                relationships.append(rel)
            elif rel.status in {"superseded", "expired"} and (
                    was_acked("relationship", str(rel.uuid).lower() if rel.uuid else None)
                    or acked_incoherent(
                        "relationship", str(rel.uuid).lower() if rel.uuid else None)):
                relationships.append(rel)
            elif was_acked("relationship", str(rel.uuid).lower() if rel.uuid else None) \
                    or acked_incoherent(
                        "relationship", str(rel.uuid).lower() if rel.uuid else None):
                relationships.append(rel)
                rel_terminal_override[rel.id] = "superseded"

        # Payload stabili prima: un riferimento conta solo se l'entità
        # referencing verrà davvero emessa (supplier valido, ecc.).
        alias_payloads = [(a, alias_payload(db, a, status_override=alias_terminal_override.get(a.id)))
                          for a in aliases]
        rel_payloads = [(r, relationship_payload(db, r, status_override=rel_terminal_override.get(r.id)))
                        for r in relationships]
        config_payloads = [(c, config_payload(db, c)) for c in configs]
        tracking_payloads = [(t, tracking_payload(db, t)) for t in tracking]
        decision_payloads = [(d, decision_payload(db, d)) for d in decisions]
        referenced: set[int] = set()
        acked_referente_uuids = _acked_referente_products(db)
        referenced.update(p.id for p in products
                          if p.uuid and str(p.uuid).lower() in acked_referente_uuids)
        for alias, payload in alias_payloads:
            if payload and _alias_syncable(payload):
                referenced.add(alias.product_id)
        for decision, payload in decision_payloads:
            if payload and decision.action in {
                    "confirm_same", "assign_cluster", "create_product_assign",
                    "create_product", "mark_variants"} and (
                    not actor or _actor(payload.get("actor")) == _actor(actor)
                    or was_acked("decision", str(decision.uuid).lower() if decision.uuid else None)):
                # Decisione referente solo se l'alias coinvolto è syncabile
                # o già ackato: altrimenti prodotto e decisione restano locali.
                alias_ok = True
                if decision.alias_id:
                    alias_obj = _by_id(db, ProductAlias, decision.alias_id)
                    alias_payload_value = alias_payload(db, alias_obj) if alias_obj else None
                    alias_ok = bool(alias_payload_value and _alias_syncable(alias_payload_value)) or bool(
                        alias_obj and alias_obj.uuid and was_acked("alias", str(alias_obj.uuid).lower()))
                if alias_ok:
                    referenced.update({x for x in (decision.product_id, decision.related_product_id) if x})

        events: list[tuple[str, dict[str, Any]]] = []
        emitted: set[tuple[str, str]] = set()

        def emit(entity_type: str, payload: dict[str, Any] | None) -> None:
            if not payload:
                return
            entity_uuid = _entity_uuid(entity_type, payload)
            if (entity_type, entity_uuid) in suspended_refs and entity_type != "decision":
                payload = {**payload, "_suspension_code": "decision_effect_suspended_until_c4"}
            events.append((entity_type, payload))
            emitted.add((entity_type, entity_uuid))

        for product in products:
            payload = product_payload(db, product, referenced=product.id in referenced)
            if payload is None and product.uuid and (
                    was_acked("product", str(product.uuid).lower())
                    or acked_incoherent("product", str(product.uuid).lower())):
                # Downgrade/invalido dopo ack: riasserisci per conflitto
                # esplicito, mai sparire dallo snapshot lasciando il centrale.
                payload = product_payload(db, product, referenced=True)
            if payload and _enum_ok(payload.get("status"), {"archived", "merged"}) \
                    and acked_incoherent(
                        "product", str(product.uuid).lower() if product.uuid else None):
                payload = {**payload,
                           "_suspension_code": "dependency_missing_local"}
            emit("product", payload)
        for _alias, payload in alias_payloads:
            if payload and _is_tombstone_payload("alias", payload) \
                    and acked_incoherent("alias", payload.get("alias_uuid")):
                payload = {**payload,
                           "_suspension_code": "dependency_missing_local"}
            emit("alias", payload)
        for _rel, payload in rel_payloads:
            if payload and _is_tombstone_payload("relationship", payload) \
                    and acked_incoherent(
                        "relationship", payload.get("relationship_uuid")):
                payload = {**payload,
                           "_suspension_code": "dependency_missing_local"}
            emit("relationship", payload)
        for _config, payload in config_payloads:
            emit("config", payload)
        for _item, payload in tracking_payloads:
            emit("tracking", payload)
        # Tombstone entità ackate assenti/declassate senza payload corrente.
        # State ackato incoerente: tombstone/marker sospeso dichiarato,
        # mai esenzione o pending muto per sola revision > 0.
        decision_emitted = {
            _entity_uuid("decision", payload)
            for _decision, payload in decision_payloads if payload}
        for (entity_type, entity_uuid), state in sorted(states.items()):
            coherent = _coherent_acked_payload(state) is not None
            incoherent = _acked_state_incoherent(state)
            if (not coherent and not incoherent) \
                    or (entity_type, entity_uuid) in emitted:
                continue
            suspension = ({"_suspension_code": "dependency_missing_local"}
                          if incoherent else {})
            if entity_type == "config":
                emit("config", {
                    "product_uuid": entity_uuid, "display_name": None,
                    "manufacturer": None, "category": None, "subcategory": None,
                    "pieces_per_pack": None, "normalization_unit": None,
                    **suspension})
                continue
            if entity_type == "tracking":
                emit("tracking", {"product_uuid": entity_uuid,
                                  "enabled": False, **suspension})
                continue
            if entity_type == "decision":
                if incoherent and entity_uuid not in decision_emitted:
                    emit("decision", {
                        "_tombstone_missing": True,
                        "decision_uuid": entity_uuid,
                        "_suspension_code": "dependency_missing_local"})
                continue
            if entity_type not in {"product", "alias", "relationship"}:
                continue
            last = _last_acked_payload(db, entity_type, entity_uuid, state)
            if last is None:
                # Nessun payload ricostruibile: evento sospeso dichiarato,
                # mai tombstone inventato. Diagnostica lo conta.
                emit(entity_type, {"_tombstone_missing": True,
                                   f"{entity_type}_uuid": entity_uuid,
                                   "_suspension_code": "tombstone_payload_missing_local"})
                continue
            tombstone = dict(last)
            if entity_type == "product":
                if tombstone.get("status") == "merged" and coherent:
                    continue
                tombstone.update(status="archived", merged_into_uuid=None,
                                 referenced_by_confirmed=True)
            else:
                tombstone["status"] = "superseded"
            emit(entity_type, {**tombstone, **suspension})
        for _decision, payload in decision_payloads:
            emit("decision", payload)
        # C6: asserzioni riga affidabili correnti, per ultime dopo
        # prodotti/decisioni da cui dipendono (payload fail-closed:
        # suggested/shadow/mode non `on` mai inclusi).
        for match in db.scalars(select(InvoiceRowMatch).order_by(InvoiceRowMatch.id),
                                execution_options={"autoflush": False}):
            payload = row_assertion_payload(db, match)
            if payload:
                emit("row_assertion", payload)
        # Tombstone dipendenti prima di archive prodotto; decisioni ultime.
        events.sort(key=lambda item: (
            2 if item[0] == "product" and _enum_ok(item[1].get("status"), {"archived", "merged"})
            else 1 if item[0] == "decision" else 0))
        return events
    finally:
        if previous_cache is None:
            db.info.pop("identity_sync_payload_cache", None)
        else:
            db.info["identity_sync_payload_cache"] = previous_cache
        if previous_states is None:
            db.info.pop("identity_sync_state_cache", None)
        else:
            db.info["identity_sync_state_cache"] = previous_states
        if previous_product_uuid_cache is None:
            db.info.pop("identity_sync_product_uuid_cache", None)
        else:
            db.info["identity_sync_product_uuid_cache"] = previous_product_uuid_cache

def _set_sync_mode_locked(db: Session, mode: str, *, actor: str | None = None,
                  device_name: str | None = None,
                  confirm_primary: bool = False) -> dict[str, Any]:
    """Cambia flag; ``on`` richiede conferma esplicita PC primario.

    C2 è preparatorio (G1/C3/C4 separati): un click generico o un setting
    legacy ``on`` non basta ad attivare cattura/push senza primario.
    """
    if not isinstance(mode, str) or (device_name is not None and not isinstance(device_name, str)):
        raise ValueError("invalid_sync_mode")
    normalized = mode.strip().lower()
    if normalized not in VALID_SYNC_MODES:
        raise ValueError(f"Modalità sincronizzazione identità non valida: {mode!r}")
    if normalized == "on" and confirm_primary is not True:
        raise ValueError("primary_confirmation_required")
    # Stessa validazione actor del push: on richiede actor 1..120
    # canonico; shadow con actor dichiarato invalido/>120 è rifiutato
    # subito, non troncato in confirmed_by o confronto snapshot.
    if normalized == "on" or (normalized == "shadow" and actor is not None):
        actor_error = _actor_error(actor)
        if actor_error:
            raise ValueError(actor_error)
    canonical_actor = _actor(actor)
    previous = get_sync_mode(db)
    db.info["identity_sync_suppress"] = True
    try:
        _set_setting(db, SYNC_MODE_KEY, normalized)
        if device_name and device_name.strip():
            _set_setting(db, DEVICE_NAME_KEY,
                         _clean_diagnostic_text(device_name) or "PC Eye Supremo")
        device_id = get_device_id(db, create=normalized != "off")
        if normalized != "off" and device_id is None:
            db.rollback()
            raise ValueError("device_identity_noncanonical")
        if normalized != "off":
            get_device_secret(db, create=True)
        if normalized == "on":
            _set_setting(db, PRIMARY_DEVICE_KEY, device_id or "")
            _set_setting(db, PRIMARY_CONFIRMED_BY_KEY, canonical_actor or "")
            _set_setting(db, PRIMARY_CONFIRMED_AT_KEY, _timestamp(datetime.now(UTC)) or "")
            _set_setting(db, PRIMARY_CLAIM_PENDING_KEY, "1")
        enqueued = 0
        if normalized == "on":
            # Preload stati/outbox: snapshot O(n), niente query per evento.
            states = {}
            for state_row in db.scalars(select(IdentitySyncEntityState)):
                key = _entity_key(state_row.entity_type, state_row.entity_uuid)
                states[key] = _prefer_state(states.get(key), state_row)
            outbox: dict[tuple[str, str], list[IdentityOutbox]] = {}
            for event in db.scalars(select(IdentityOutbox).where(
                    IdentityOutbox.status.in_(("pending", "pushing", "suspended",
                                               "conflict", "dead_letter")))
                    .order_by(IdentityOutbox.device_counter)):
                outbox.setdefault(_entity_key(event.entity_type, event.entity_uuid), []).append(event)
            db.info["identity_sync_state_cache"] = states
            db.info["identity_sync_outbox_cache"] = outbox
            db.info["identity_sync_suspended_effect_override"] = \
                _suspended_decision_effect_refs(db)
            try:
                events = snapshot_events(db, actor=canonical_actor)
                _reserve_counters(db, len(events) + len(outbox))
                snapshot_keys = set()
                for entity_type, payload in events:
                    clean = {k: v for k, v in payload.items() if not k.startswith("_")}
                    snapshot_keys.add((entity_type, _entity_uuid(entity_type, clean)))
                    event_actor = payload.get("actor") if entity_type == "decision" else canonical_actor
                    if enqueue_event(db, entity_type, payload, actor=event_actor) is not None:
                        enqueued += 1
                # Riconciliazione off->on: pending stale mai tentati di
                # entità cancellate/declassate in off non devono partire;
                # tentati ricevono terminale dopo, decisioni invalide
                # vengono sospese dichiarate.
                stale_cancelled = 0
                for (entity_type, entity_uuid), existing_events in list(outbox.items()):
                    if (entity_type, entity_uuid) in snapshot_keys:
                        continue
                    if entity_type == "row_assertion":
                        continue
                    attempted = [e for e in existing_events
                                 if e.attempts or e.shipping_counter is not None
                                 or e.status in {"pushing", "conflict", "dead_letter"}
                                 or _is_sticky_code(e.last_error_code)]
                    for event in existing_events:
                        if event.status in {"pending", "suspended"} and not event.attempts \
                                and event.shipping_counter is None \
                                and not _is_sticky_code(event.last_error_code):
                            _discard_outbox_event(db, event)
                            stale_cancelled += 1
                    if attempted and entity_type in {"product", "alias", "relationship", "config", "tracking"}:
                        last = attempted[-1]
                        last_payload = _parse_payload(last.payload_json) or {}
                        if entity_type == "product":
                            terminal = {**last_payload, "status": "archived",
                                        "merged_into_uuid": None, "referenced_by_confirmed": True}
                        elif entity_type in {"alias", "relationship"}:
                            terminal = {**last_payload, "status": "superseded"}
                        elif entity_type == "config":
                            terminal = {"product_uuid": entity_uuid, "display_name": None,
                                        "manufacturer": None, "category": None,
                                        "subcategory": None, "pieces_per_pack": None,
                                        "normalization_unit": None}
                        else:
                            terminal = {"product_uuid": entity_uuid, "enabled": False}
                        enqueue_event(db, entity_type, terminal,
                                      actor=canonical_actor)
                    elif attempted and entity_type == "decision":
                        for event in attempted:
                            if event.status == "pending":
                                event.status = "suspended"
                                event.last_error_code = "invalid_payload_local"
                                event.next_attempt_at = None
                db.info["identity_sync_stale_cancelled"] = stale_cancelled
            finally:
                db.info.pop("identity_sync_state_cache", None)
                db.info.pop("identity_sync_outbox_cache", None)
                db.info.pop("identity_sync_counter_reserve", None)
                db.info.pop("identity_sync_suspended_effect_override", None)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.info.pop("identity_sync_suppress", None)
    return {"mode": normalized, "previous_mode": previous, "device_id": device_id,
            "snapshot_events_enqueued_or_present": enqueued if normalized == "on" else 0,
            "snapshot_stale_cancelled": int(db.info.pop("identity_sync_stale_cancelled", 0) or 0),
            **sync_diagnostics(db)["central_identity_sync"]}


def set_sync_mode(db: Session, mode: str, *, actor: str | None = None,
                  device_name: str | None = None,
                  confirm_primary: bool = False) -> dict[str, Any]:
    """Cambio modalità serializzato col lock identità condiviso."""
    with identity_write_lock(db, expire=True):
        return _set_sync_mode_locked(
            db, mode, actor=actor, device_name=device_name,
            confirm_primary=confirm_primary)


def _event_envelope(db: Session, event: IdentityOutbox, actor: str) -> dict[str, Any]:
    return {
        "contract_version": CONTRACT,
        "event_uuid": event.event_uuid,
        "device_id": event.device_id or get_device_id(db, create=True),
        "device_counter": event.shipping_counter
        if isinstance(event.shipping_counter, int) and event.shipping_counter > 0
        else event.device_counter,
        "entity_type": event.entity_type,
        "entity_uuid": event.entity_uuid,
        "change_type": event.change_type,
        "base_revision": event.base_revision,
        "actor": _shipping_actor(event) or _actor(actor) or actor,
        "occurred_at": _timestamp(event.created_at) or _timestamp(datetime.now(UTC)),
        "payload": _parse_payload(event.payload_json) or {},
    }


def _shadow_envelopes(db: Session, actor: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    canonical_actor = _actor(actor)
    if canonical_actor is None:
        raise ValueError(_actor_error(actor) or "actor_invalid")
    actor = canonical_actor
    device_id = get_device_id(db, create=False)
    if not device_id:
        raise ValueError("shadow_device_not_registered_locally")
    states: dict[tuple[str, str], IdentitySyncEntityState] = {}
    for state_row in db.scalars(select(IdentitySyncEntityState)):
        key = _entity_key(state_row.entity_type, state_row.entity_uuid)
        states[key] = _prefer_state(states.get(key), state_row)
    envelopes = []
    skipped = {"suspended": 0, "actor_mismatch": 0, "dependency": 0,
               "acked_identical": 0, "limit": 0}
    # Post-push il ledger centrale è già oltre i counter 1..n: shadow usa
    # counter simulati sopra il massimo shipping locale noto, altrimenti
    # ogni snapshot ackato risulterebbe device_counter_not_monotonic.
    counter_offset = max(
        _safe_max_counter(db, "shipping_counter"),
        _safe_max_counter(db, "device_counter", "AND attempts > 0"),
    )
    try:
        counter_offset = max(counter_offset,
                             _safe_counter_setting(db, SHIPPING_COUNTER_KEY))
    except ValueError:
        pass
    index = counter_offset
    snapshot = snapshot_events(db, actor=actor)
    if counter_offset > MAX_SAFE_INTEGER - len(snapshot):
        raise ValueError("counter_setting_invalid")
    # Chiavi emesse: un dipendente di entità sospesa/altro actor non parte
    # da solo fingendo un missing-dependency centrale.
    available: set[tuple[str, str]] = set()
    for entity_type, payload in snapshot:
        clean = {k: v for k, v in payload.items() if not k.startswith("_")}
        entity_uuid_early = _entity_uuid(entity_type, clean)
        acked_state = states.get((entity_type, entity_uuid_early))
        acked_identical = bool(
            _coherent_acked_payload(acked_state) is not None
            and acked_state.payload_hash == _payload_hash(clean))
        if (payload.get("_suspension_code") or _full_suspension(db, entity_type, clean)) \
                and not acked_identical:
            skipped["suspended"] += 1
            continue
        if acked_identical:
            # Già centrale identico: dipendenza/referente disponibile, ma
            # non reinviare come falso accepted/conflict post-push.
            skipped["acked_identical"] += 1
            available.add((entity_type, entity_uuid_early))
            continue
        if entity_type == "decision" and _actor(clean.get("actor")) != actor:
            skipped["actor_mismatch"] += 1
            continue
        entity_uuid = _entity_uuid(entity_type, clean)
        probe = IdentityOutbox(entity_type=entity_type, entity_uuid=entity_uuid)
        deps = _dependencies(probe, clean)
        if any(dep not in available
               and _coherent_acked_payload(states.get(dep)) is None
               for dep in deps):
            skipped["dependency"] += 1
            continue
        index += 1
        event_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"eye-shadow|{entity_type}|{entity_uuid}|{_payload_hash(clean)}"))
        state = states.get((entity_type, entity_uuid))
        envelopes.append({
            "contract_version": CONTRACT, "event_uuid": event_uuid, "device_id": device_id,
            "device_counter": index, "entity_type": entity_type, "entity_uuid": entity_uuid,
            "change_type": _change_type(entity_type, clean),
            "base_revision": _bounded_revision(state),
            "actor": actor, "occurred_at": _timestamp(datetime.now(UTC)), "payload": clean,
        })
        available.add((entity_type, entity_uuid))
    # Provisional/legacy solo con referente syncabile nello snapshot o già
    # ackato centrale; rimozione iterativa dei dipendenti orfani.
    changed = True
    while changed:
        changed = False
        referenced = set(_acked_referente_products(db))
        for event in envelopes:
            payload = event["payload"]
            if event["entity_type"] == "alias" and _alias_syncable(payload):
                referenced.add(payload.get("product_uuid"))
            elif event["entity_type"] == "decision" and _enum_ok(payload.get("action"), _CONFIRMING_ACTIONS):
                referenced.update({payload.get("product_uuid"), payload.get("related_product_uuid")})
        kept = []
        available = {(e["entity_type"], e["entity_uuid"]) for e in envelopes}
        for event in envelopes:
            payload = event["payload"]
            drop = False
            if event["entity_type"] == "product" and payload.get("identity_state") != "confirmed"                     and event["entity_uuid"] not in referenced:
                state = states.get(("product", event["entity_uuid"]))
                drop = _coherent_acked_payload(state) is None
            if not drop:
                probe = IdentityOutbox(entity_type=event["entity_type"], entity_uuid=event["entity_uuid"])
                for dep in _dependencies(probe, payload):
                    state = states.get(dep)
                    if dep not in available \
                            and _coherent_acked_payload(state) is None:
                        drop = True
                        break
            if drop:
                skipped["dependency"] += 1
                changed = True
            else:
                kept.append(event)
        envelopes = kept
    for index, event in enumerate(envelopes, start=counter_offset + 1):
        event["device_counter"] = index
    return envelopes, skipped


def _shadow_indexes(envelopes: list[dict[str, Any]]) -> dict[str, Any]:
    indexes: dict[str, Any] = {
        "alias_normalized": {}, "alias_code": {}, "relationship_pair": {},
        "product_name": {}, "decision_source": {}, "decision_idempotency": {},
        "referente_by_product": {},
    }
    def add(name: str, key: Any, event: dict[str, Any]) -> None:
        if isinstance(key, (str, tuple, frozenset)):
            indexes[name].setdefault(key, []).append(event)
    for event in envelopes:
        payload = event["payload"]
        if event["entity_type"] == "alias" and payload.get("status") == "confirmed":
            add("alias_normalized", payload.get("normalized"), event)
            if payload.get("supplier_code_normalized"):
                add("alias_code", (payload.get("supplier_key"), payload.get("supplier_code_normalized")), event)
            if _alias_syncable(payload):
                add("referente_by_product", _lower_uuid(payload.get("product_uuid")), event)
        elif event["entity_type"] == "relationship":
            add("relationship_pair", frozenset((payload.get("source_uuid"), payload.get("target_uuid"))), event)
        elif event["entity_type"] == "product" and payload.get("status") == "active":
            add("product_name", payload.get("normalized_name"), event)
        elif event["entity_type"] == "decision":
            add("decision_source", payload.get("source_key"), event)
            add("decision_idempotency", payload.get("idempotency_key"), event)
            if _enum_ok(payload.get("action"), _CONFIRMING_ACTIONS):
                add("referente_by_product", _lower_uuid(payload.get("product_uuid")), event)
                add("referente_by_product", _lower_uuid(payload.get("related_product_uuid")), event)
    return indexes


def _shadow_direct_context(primary: dict[str, Any],
                           by_key: dict[tuple[str, str], dict[str, Any]],
                           indexes: dict[str, Any]) -> list[dict[str, Any]]:
    """Vicini diretti shadow: dipendenze + rappresentanti di clash/referente."""
    neighbours: dict[str, dict[str, Any]] = {}

    def include(event: dict[str, Any] | None) -> None:
        if event is not None and event["event_uuid"] != primary["event_uuid"]:
            neighbours[event["event_uuid"]] = event

    probe = IdentityOutbox(entity_type=primary["entity_type"], entity_uuid=primary["entity_uuid"])
    for dep in _dependencies(probe, primary["payload"]):
        include(by_key.get(dep))
    payload = primary["payload"]
    counter = primary["device_counter"]

    def prior(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [e for e in events if e["device_counter"] < counter]

    representatives: list[dict[str, Any]] = []
    if primary["entity_type"] == "alias" and payload.get("status") == "confirmed":
        clashes = prior(indexes["alias_normalized"].get(payload.get("normalized"), []))
        if payload.get("supplier_code_normalized"):
            seen = {e["event_uuid"] for e in clashes}
            clashes += [e for e in prior(indexes["alias_code"].get(
                (payload.get("supplier_key"), payload.get("supplier_code_normalized")), []))
                if e["event_uuid"] not in seen]
        def alias_clash(e: dict[str, Any]) -> bool:
            q = e["payload"]
            same_scope = q.get("scope") == payload.get("scope") and \
                q.get("supplier_key") == payload.get("supplier_key") and \
                q.get("normalized") == payload.get("normalized")
            same_code = q.get("scope") == payload.get("scope") == "supplier" and \
                q.get("supplier_key") == payload.get("supplier_key") and \
                q.get("supplier_code_normalized") and \
                q.get("supplier_code_normalized") == payload.get("supplier_code_normalized")
            global_vs = q.get("normalized") == payload.get("normalized") and \
                "global" in {q.get("scope"), payload.get("scope")}
            overlap = not (q.get("valid_to") and payload.get("valid_from") and
                           str(q["valid_to"]) < str(payload["valid_from"])) and \
                not (payload.get("valid_to") and q.get("valid_from") and
                     str(payload["valid_to"]) < str(q["valid_from"]))
            return bool((same_scope or same_code or global_vs) and overlap)
        clashes = [e for e in clashes if alias_clash(e)]
        for wanted_same in (True, False):
            match = next((e for e in sorted(clashes, key=lambda x: x["device_counter"])
                          if (e["payload"].get("product_uuid") == payload.get("product_uuid")) is wanted_same), None)
            if match:
                representatives.append(match)
    elif primary["entity_type"] == "relationship":
        pair = frozenset((payload.get("source_uuid"), payload.get("target_uuid")))
        seen_categories = set()
        for e in sorted(prior(indexes["relationship_pair"].get(pair, [])),
                        key=lambda x: x["device_counter"]):
            q = e["payload"]
            if q.get("status") != "confirmed":
                continue
            category = (q.get("relation_type"),
                        q.get("source_uuid") == payload.get("source_uuid"))
            if category not in seen_categories:
                seen_categories.add(category)
                representatives.append(e)
        for field in ("source_uuid", "target_uuid"):
            referentes = indexes["referente_by_product"].get(
                _lower_uuid(payload.get(field)), [])
            if referentes:
                representatives.append(min(
                    referentes, key=lambda e: e["device_counter"]))
    elif primary["entity_type"] == "product" and payload.get("status") == "active":
        dup = next((e for e in prior(indexes["product_name"].get(
            payload.get("normalized_name"), []))
            if all((e["payload"].get(k) or None) == (payload.get(k) or None)
                   for k in ("flavor", "content_unit", "content_quantity", "brand",
                             "category", "subcategory", "pieces_per_pack",
                             "sale_unit", "base_unit"))), None)
        if dup:
            representatives.append(dup)
        # Gruppo referente nello stesso batch shadow: basta il referente
        # eleggibile più antico (come nel push); includerli tutti farebbe
        # esplodere il batch oltre il cap con molti alias sullo stesso prodotto.
        referentes = indexes["referente_by_product"].get(primary["entity_uuid"], [])
        if referentes:
            representatives.append(min(referentes, key=lambda e: e["device_counter"]))
    elif primary["entity_type"] in {"config", "tracking", "relationship"}:
        # Prodotto ackato provisional può essere assente dallo snapshot:
        # il referente rappresentativo deve entrare nel batch shadow.
        for field in ("product_uuid", "source_uuid", "target_uuid"):
            referentes = indexes["referente_by_product"].get(
                _lower_uuid(payload.get(field)), [])
            if referentes:
                representatives.append(min(
                    referentes, key=lambda e: e["device_counter"]))
    elif primary["entity_type"] == "decision":
        for key, field in (("decision_source", "source_key"),
                           ("decision_idempotency", "idempotency_key")):
            candidates = prior(indexes[key].get(payload.get(field), []))
            if candidates:
                representatives.append(candidates[-1])
    for event in representatives:
        include(event)
    return list(neighbours.values())


def _shadow_context(envelopes: list[dict[str, Any]], primary: dict[str, Any],
                    by_key: dict[tuple[str, str], dict[str, Any]],
                    indexes: dict[str, Any] | None = None,
                    memo: dict[str, list[dict[str, Any]]] | None = None) -> list[dict[str, Any]]:
    """Chiusura dipendenze + incumbenti rappresentativi per equivalenza >200.

    Iterativa con visited: prodotto <-> referente (alias/decisione) è un
    ciclo legittimo (il referente dipende dal prodotto, il prodotto
    provisional richiede il referente nello stesso batch); la ricorsione
    con memo solo a fine calcolo non terminava mai su quel ciclo.
    """
    if memo is not None and primary["event_uuid"] in memo:
        return memo[primary["event_uuid"]]
    indexes = indexes or _shadow_indexes(envelopes)
    context: dict[str, dict[str, Any]] = {}
    queue = _shadow_direct_context(primary, by_key, indexes)
    while queue:
        event = queue.pop()
        if event["event_uuid"] == primary["event_uuid"] \
                or event["event_uuid"] in context:
            continue
        context[event["event_uuid"]] = event
        queue.extend(_shadow_direct_context(event, by_key, indexes))
    result = sorted(context.values(), key=lambda e: e["device_counter"])
    if memo is not None:
        memo[primary["event_uuid"]] = result
    return result


def _shadow_minimal_context(primary, by_key, indexes):
    """Closure segmentata con backtracking referente entro cap.

    Prova i referenti alternativi e sceglie la closure più piccola:
    un referente che espande oltre cap non rende il primario skipped
    se un altro referente chiude nel batch.
    """
    best_holder: list[int | None] = [None]
    def diverse(rows):
        groups: dict[str, list] = {}
        for row in rows:
            q = row["payload"]
            signature = "|".join(str(q.get(field) or "") for field in (
                "action", "scope", "supplier_key", "normalized",
                "supplier_code_normalized", "product_uuid",
                "related_product_uuid", "source_key"))
            groups.setdefault(signature, []).append(row)
        ordered = []
        round_index = 0
        while len(ordered) < min(12, len(rows)):
            added = False
            for group in groups.values():
                if round_index < len(group) and len(ordered) < 12:
                    ordered.append(group[round_index])
                    added = True
            if not added:
                break
            round_index += 1
        return ordered
    def solve(included, queue, referente_for, budget):
        if budget[0] <= 0:
            return None
        if best_holder[0] is not None and len(included) >= best_holder[0]:
            return None
        budget[0] -= 1
        queue = [e for e in queue if e["event_uuid"] not in included]
        if not queue:
            if best_holder[0] is None or len(included) < best_holder[0]:
                best_holder[0] = len(included)
            return included
        event, rest = queue[0], queue[1:]
        included = {**included, event["event_uuid"]: event}
        referente_for = set(referente_for)
        payload = event["payload"]
        probe = IdentityOutbox(entity_type=event["entity_type"],
                               entity_uuid=event["entity_uuid"])
        deps = [by_key[d] for d in _dependencies(probe, payload) if d in by_key]
        if event["entity_type"] == "alias" and _alias_syncable(payload):
            referente_for.add(_lower_uuid(payload.get("product_uuid")))
        if event["entity_type"] == "decision" and _decision_referente_payload(payload):
            referente_for.update(_lower_uuid(payload[field]) for field in
                                 ("product_uuid", "related_product_uuid")
                                 if payload.get(field))
        extra = []
        if event["event_uuid"] == primary["event_uuid"]:
            extra = _shadow_direct_context(primary, by_key, indexes)
        dependent_needs: list[str] = []
        if event["entity_type"] in {"config", "tracking", "relationship"}:
            fields = ("product_uuid",) if event["entity_type"] != "relationship" \
                else ("source_uuid", "target_uuid")
            for field in fields:
                ref = _lower_uuid(payload.get(field))
                if ref and ref not in referente_for \
                        and ("product", ref) not in by_key:
                    dependent_needs.append(ref)
        if dependent_needs:
            need = dependent_needs[0]
            referentes_all = sorted(
                indexes["referente_by_product"].get(need, []),
                key=lambda e: e["device_counter"])
            referentes = (diverse([e for e in referentes_all
                                   if e["entity_type"] == "alias"])
                          + diverse([e for e in referentes_all
                                     if e["entity_type"] == "decision"]))
            if not referentes:
                return solve(included, rest + deps + extra, referente_for, budget)
            best = None
            for referente in referentes:
                refs = set(referente_for)
                refs.add(need)
                q = referente["payload"]
                refs.update(_lower_uuid(q[field]) for field in
                            ("product_uuid", "related_product_uuid") if q.get(field))
                branch_included = {k: v for k, v in included.items()
                                   if k != event["event_uuid"]}
                result = solve(branch_included, [referente, event] + rest + deps + extra,
                               refs, budget)
                if result is not None and (best is None or len(result) < len(best)):
                    best = result
            return best
        if event["entity_type"] == "product" \
                and payload.get("identity_state") != "confirmed" \
                and payload.get("status") == "active" \
                and event["entity_uuid"] not in referente_for:
            referentes_all = sorted(
                indexes["referente_by_product"].get(event["entity_uuid"], []),
                key=lambda e: e["device_counter"])
            referentes = (diverse([e for e in referentes_all
                                   if e["entity_type"] == "alias"])
                          + diverse([e for e in referentes_all
                                     if e["entity_type"] == "decision"]))
            if referentes:
                best = None
                for referente in referentes:
                    refs = set(referente_for)
                    refs.add(event["entity_uuid"])
                    q = referente["payload"]
                    refs.update(_lower_uuid(q[field]) for field in
                                ("product_uuid", "related_product_uuid") if q.get(field))
                    result = solve(included, [referente] + rest + deps + extra,
                                   refs, budget)
                    if result is not None and (best is None or len(result) < len(best)):
                        best = result
                return best
            return None  # provisional attivo senza referente: mai da solo
        return solve(included, rest + deps + extra, referente_for, budget)

    included = solve({}, [primary], set(), [512])
    if included is None:
        return None  # budget/no-referente: primario skipped, dichiarato limit
    return [e for e in included.values() if e["event_uuid"] != primary["event_uuid"]]


def _shadow_batches(envelopes: list[dict[str, Any]]) -> list[tuple[list[dict[str, Any]], set[str]]]:
    """Batch shadow dependency/clash-aware; risultati contati una volta."""
    by_key = {(e["entity_type"], e["entity_uuid"]): e for e in envelopes}
    indexes = _shadow_indexes(envelopes)
    memo: dict[str, list[dict[str, Any]]] = {}
    sizes = {e["event_uuid"]: len(json.dumps(e, ensure_ascii=False).encode()) for e in envelopes}
    batches: list[tuple[list[dict[str, Any]], set[str]]] = []
    primaries: list[dict[str, Any]] = []
    included: dict[str, dict[str, Any]] = {}
    included_size = 0

    def flush() -> None:
        nonlocal primaries, included, included_size
        if not primaries:
            return
        ordered = sorted(included.values(), key=lambda e: e["device_counter"])
        base = min(e["device_counter"] for e in envelopes) - 1 if envelopes else 0
        batch = [{**event, "device_counter": counter}
                 for counter, event in enumerate(ordered, start=base + 1)]
        batches.append((batch, {e["event_uuid"] for e in primaries}))
        primaries, included, included_size = [], {}, 0

    for primary in envelopes:
        context = _shadow_context(envelopes, primary, by_key, indexes, memo)
        if len(context) + 1 > MAX_EVENTS or sum(sizes[e["event_uuid"]] for e in context) + sizes[primary["event_uuid"]] > MAX_BATCH_BYTES - 4096:
            context = _shadow_minimal_context(primary, by_key, indexes)
            if context is None:
                continue
        if len(context) + 1 > MAX_EVENTS or sum(sizes[e["event_uuid"]] for e in context) + sizes[primary["event_uuid"]] > MAX_BATCH_BYTES - 4096:
            continue
        additions = {primary["event_uuid"]: primary,
                     **{e["event_uuid"]: e for e in context}}
        new_size = included_size + sum(sizes[k] for k in additions if k not in included)
        new_count = len(included) + sum(1 for k in additions if k not in included)
        if primaries and (new_count > MAX_EVENTS or new_size > MAX_BATCH_BYTES - 4096):
            flush()
            additions = {primary["event_uuid"]: primary,
                         **{e["event_uuid"]: e for e in context}}
            new_size = sum(sizes[k] for k in additions)
            new_count = len(additions)
        primaries.append(primary)
        included.update(additions)
        included_size = new_size
        if len(included) >= MAX_EVENTS:
            flush()
    flush()
    return batches


# Vocabolario outcome gateway status×code (mirror OUTCOME_*_CODES).
_OUTCOME_ACCEPTED_CODES = {
    "accepted",
    "accepted_duplicate_candidate",
    "accepted_existing_content",
}
_OUTCOME_DUPLICATE_CODES = {
    "duplicate_content",
    "duplicate_decision",
    "duplicate_event",
    "duplicate_idempotency_key",
}
_OUTCOME_CONFLICT_CODES = {
    "alias_reference_missing",
    "alias_target_divergent",
    "alias_terminal_orphans_provisional",
    "alias_terminal_resurrection_suspended_until_c4",
    "archive_vs_confirm",
    "base_revision_divergent",
    "base_revision_unknown",
    "central_seed_incoherent",
    "config_reference_missing",
    "db_unique_conflict",
    "decision_alias_incoherent",
    "decision_idempotency_divergent",
    "decision_reference_missing",
    "decision_vs_decision",
    "dependency_missing_central",
    "duplicate_product_candidate",
    "duplicate_alias_semantic",
    "duplicate_relationship_semantic",
    "identity_state_downgrade",
    "identity_state_upgrade_without_decision",
    "product_reference_missing",
    "product_reference_provenance_unverified",
    "product_unarchive_suspended_until_c4",
    "product_unmerge_suspended_until_c4",
    "referenced_product_missing",
    "referenced_product_not_confirmed",
    "relationship_contradictory",
    "relationship_reference_missing",
    "relationship_terminal_resurrection_suspended_until_c4",
    "relationship_variant_cycle",
    "supplier_key_weak",
    "tracking_reference_missing",
    "undo_vs_later_decision",
}
_OUTCOME_REJECTED_CODES = {
    "alias_decided_at_invalid",
    "alias_decision_fields_invalid",
    "alias_description_invalid",
    "alias_global_supplier_code_unexpected",
    "alias_global_supplier_key_unexpected",
    "alias_global_supplier_key_weak_invalid",
    "alias_normalized_not_canonical",
    "alias_provenance_invalid",
    "alias_scope_invalid",
    "alias_status_not_syncable",
    "alias_supplier_code_invalid",
    "alias_supplier_code_normalized_mismatch",
    "alias_supplier_code_pair_invalid",
    "alias_supplier_key_not_canonical",
    "alias_supplier_key_required",
    "alias_supplier_key_strong_invalid",
    "alias_supplier_key_weak_invalid",
    "alias_supplier_key_weak_mismatch",
    "alias_terminal_without_base_revision",
    "alias_uuid_invalid",
    "alias_validity_invalid",
    "alias_validity_order_invalid",
    "config_fields_invalid",
    "config_name_invalid",
    "config_pieces_invalid",
    "config_product_uuid_invalid",
    "conflict_not_open",
    "decision_action_invalid",
    "decision_alias_uuid_invalid",
    "decision_change_type_mismatch",
    "decision_conflict_id_invalid",
    "decision_conflict_id_required",
    "decision_conflict_id_unexpected",
    "decision_effect_suspended_until_c4",
    "decision_fields_invalid",
    "decision_idempotency_key_invalid",
    "decision_merge_target_invalid",
    "decision_product_uuid_invalid",
    "decision_product_uuid_required",
    "decision_reference_required",
    "decision_related_product_uuid_invalid",
    "decision_source_key_not_hashed",
    "decision_summary_action_mismatch",
    "decision_summary_alias_mismatch",
    "decision_summary_alias_uuid_mismatch",
    "decision_summary_conflict_mismatch",
    "decision_summary_invalid",
    "decision_summary_product_uuid_mismatch",
    "decision_summary_related_product_uuid_mismatch",
    "decision_suspended_until_c4",
    "decision_undo_of_uuid_invalid",
    "decision_undo_target_required",
    "decision_undo_target_unexpected",
    "decision_uuid_invalid",
    "decision_uuid_payload_mismatch",
    "decision_variant_target_invalid",
    "device_counter_reused",
    "event_too_large",
    "event_uuid_payload_mismatch",
    "merge_suspended_until_c4",
    "payload_too_deep",
    "product_base_unit_invalid",
    "product_brand_invalid",
    "product_category_invalid",
    "product_change_status_mismatch",
    "product_content_quantity_invalid",
    "product_content_unit_invalid",
    "product_flavor_invalid",
    "product_identity_not_confirmed",
    "product_identity_state_invalid",
    "product_merged_into_invalid",
    "product_merged_into_unexpected",
    "product_name_invalid",
    "product_normalized_name_not_canonical",
    "product_pieces_invalid",
    "product_referenced_by_confirmed_invalid",
    "product_sale_unit_invalid",
    "product_source_invalid",
    "product_source_provenance_invalid",
    "product_status_invalid",
    "product_subcategory_invalid",
    "product_uuid_mismatch",
    "relationship_decided_at_invalid",
    "relationship_decision_fields_invalid",
    "relationship_endpoints_invalid",
    "relationship_provenance_invalid",
    "relationship_status_not_syncable",
    "relationship_terminal_without_base_revision",
    "relationship_type_invalid",
    "relationship_uuid_invalid",
    "row_assertion_contract_invalid",
    "row_assertion_entity_uuid_mismatch",
    "row_assertion_fields_invalid",
    "row_assertion_identity_invalid",
    "row_assertion_invoice_hash_invalid",
    "row_assertion_key_invalid",
    "row_assertion_match_invalid",
    "row_assertion_not_reliable_applied",
    "row_assertion_row_index_invalid",
    "row_assertion_row_key_mismatch",
    "row_assertion_score_invalid",
    "row_assertion_supplier_code_normalized_mismatch",
    "row_assertion_supplier_code_pair_invalid",
    "row_assertion_suspended_until_c6",
    "tracking_enabled_invalid",
    "tracking_product_uuid_invalid",
}
_GATEWAY_CAP_CODES = {
    "alias_reference_missing",
    "alias_terminal_orphans_provisional",
    "alias_terminal_resurrection_suspended_until_c4",
    "alias_terminal_without_base_revision",
    "archive_vs_confirm",
    "base_revision_unknown",
    "central_seed_incoherent",
    "config_reference_missing",
    "db_unique_conflict",
    "decision_alias_incoherent",
    "decision_effect_suspended_until_c4",
    "decision_reference_missing",
    "decision_suspended_until_c4",
    "dependency_missing_central",
    "device_counter_reused",
    "identity_state_upgrade_without_decision",
    "merge_suspended_until_c4",
    "product_reference_missing",
    "product_reference_provenance_unverified",
    "product_unarchive_suspended_until_c4",
    "product_unmerge_suspended_until_c4",
    "referenced_product_missing",
    "referenced_product_not_confirmed",
    "relationship_reference_missing",
    "relationship_terminal_resurrection_suspended_until_c4",
    "relationship_terminal_without_base_revision",
    "row_assertion_suspended_until_c6",
    "tracking_reference_missing",
}
def _outcome_code_ok(status: Any, code: Any) -> bool:
    if not isinstance(code, str):
        return False
    if status == "accepted":
        return code in _OUTCOME_ACCEPTED_CODES or code == "valid_dry_run"
    if status == "duplicate":
        return code in _OUTCOME_DUPLICATE_CODES
    if status == "conflict":
        return code in _OUTCOME_CONFLICT_CODES or bool(
            _DB_RECOVERABLE_RE.fullmatch(code)) or (
            _is_invalid_outcome_code(code))
    if status == "rejected":
        return code in _OUTCOME_REJECTED_CODES or \
            code in _RECOVERABLE_OUTCOME_CODES or \
            _is_recoverable_code(code) or _is_suspended_code(code) or bool(
            _FORBIDDEN_FIELD_RE.fullmatch(code))
    return False


def _gateway_cap_code(code: Any) -> bool:
    return isinstance(code, str) and (code in _GATEWAY_CAP_CODES or code in {
        "db_constraint:22001", "db_constraint:22003", "db_constraint:22007",
        "db_constraint:22008", "db_constraint:22P02", "db_constraint:23502",
        "db_constraint:23503", "db_constraint:23511", "db_constraint:23514",
        "db_constraint:23P01"})


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_push_response(data: Any, expected: set[str], *, dry_run: bool = False,
                            envelopes: list[dict[str, Any]] | None = None,
                            replay_uuids: set[str] | None = None) -> list[dict[str, Any]]:
    """Shape reale gateway; metadata incoerenti = errore retryable, niente ack."""
    if not isinstance(data, dict) or not _bounded_json_value(
            data, max_depth=8, max_nodes=20_000) \
            or data.get("contract_version") != CONTRACT:
        raise ValueError("identity_push_response_invalid")
    if set(data) - {"contract_version", "dry_run", "persisted", "results",
                    "accepted", "duplicate", "conflict", "rejected",
                    "extra_fields_ignored", "ok", "code",
                    "retry_after_seconds", "last_acked_counter",
                    "server_contract_versions", "last_acked_seq",
                    "duplicate_candidates_truncated"}:
        raise ValueError("identity_push_response_invalid")
    if "ok" in data and not isinstance(data["ok"], bool):
        raise ValueError("identity_push_response_invalid")
    if "code" in data and data["code"] not in {
            "push_applied", "events_conflict", "events_rejected",
            "valid_dry_run"}:
        raise ValueError("identity_push_code_incoherent")
    if "server_contract_versions" in data and (
            not isinstance(data["server_contract_versions"], list)
            or not 1 <= len(data["server_contract_versions"]) <= 8
            or CONTRACT not in data["server_contract_versions"]
            or any(not isinstance(v, str) or not re.fullmatch(
                r"[a-z0-9-]{1,80}", v)
                for v in data["server_contract_versions"])):
        raise ValueError("identity_push_response_invalid")
    if "last_acked_seq" in data and not _counter_ok(
            data["last_acked_seq"], 0, MAX_SAFE_INTEGER):
        raise ValueError("identity_push_response_invalid")
    if "duplicate_candidates_truncated" in data and \
            data["duplicate_candidates_truncated"] is not True:
        raise ValueError("identity_push_response_invalid")
    if "retry_after_seconds" in data and (
            not _is_int(data["retry_after_seconds"])
            or not 0 <= data["retry_after_seconds"] <= 3600):
        raise ValueError("identity_push_recoverable_incoherent")
    if "last_acked_counter" in data and data["last_acked_counter"] is not None \
            and not _counter_ok(data["last_acked_counter"], 0, MAX_SAFE_INTEGER):
        raise ValueError("identity_push_response_invalid")
    if data.get("dry_run") is not dry_run or data.get("persisted") is not (not dry_run):
        raise ValueError("identity_push_response_not_persisted")
    results = data.get("results")
    if not isinstance(results, list) or len(results) != len(expected):
        raise ValueError("identity_push_results_incoherent")
    seen = set()
    for result in results:
        if not isinstance(result, dict) or set(result) - {
                "event_uuid", "status", "code", "seq", "revision",
                "conflict_id", "extra_fields_ignored",
                "recoverable_attempts", "recoverable_cap_exceeded",
                "retry_after_seconds", "duplicate_candidate_count",
                "duplicate_candidates_truncated"} \
                or not isinstance(result.get("event_uuid"), str) \
                or result.get("event_uuid") not in expected:
            raise ValueError("identity_push_results_incoherent")
        if result["event_uuid"] in seen or not _enum_ok(
                result.get("status"),
                {"accepted", "duplicate", "conflict", "rejected"}):
            raise ValueError("identity_push_results_incoherent")
        if not _outcome_code_ok(result.get("status"), result.get("code")):
            raise ValueError("identity_push_code_incoherent")
        if "duplicate_candidate_count" in result and not _counter_ok(
                result["duplicate_candidate_count"], 0, 100_000):
            raise ValueError("identity_push_results_incoherent")
        if "duplicate_candidates_truncated" in result and \
                not isinstance(result["duplicate_candidates_truncated"], bool):
            raise ValueError("identity_push_results_incoherent")
        if "extra_fields_ignored" in result and (
                not _is_int(result["extra_fields_ignored"])
                or not 0 <= result["extra_fields_ignored"] <= 1_000):
            raise ValueError("identity_push_extra_incoherent")
        for key, low, high in (("recoverable_attempts", 1, 1000),
                               ("retry_after_seconds", 0, 3600)):
            if key in result and (not _is_int(result[key])
                                  or not low <= result[key] <= high):
                raise ValueError("identity_push_recoverable_incoherent")
        if "recoverable_cap_exceeded" in result and \
                not isinstance(result["recoverable_cap_exceeded"], bool):
            raise ValueError("identity_push_recoverable_incoherent")
        if result.get("recoverable_cap_exceeded") and not (
                _gateway_cap_code(result["code"])
                and result["status"] in {"conflict", "rejected"}
                and int(result.get("recoverable_attempts") or 0) >= 8):
            raise ValueError("identity_push_recoverable_incoherent")
        seen.add(result["event_uuid"])
        if result["status"] in {"accepted", "duplicate"} and not dry_run:
            duplicate_without_id = result["status"] == "duplicate" and (
                not _counter_ok(result.get("seq"), 1, MAX_SAFE_INTEGER)
                or not _counter_ok(result.get("revision"), 1, MAX_SAFE_INTEGER))
            if duplicate_without_id and result["event_uuid"] not in (replay_uuids or set()):
                raise ValueError("identity_push_ack_incoherent")
            if not duplicate_without_id and (
                    not _counter_ok(result.get("seq"), 1, MAX_SAFE_INTEGER)
                    or not _counter_ok(result.get("revision"), 1, MAX_SAFE_INTEGER)):
                raise ValueError("identity_push_ack_incoherent")
            base_by_uuid = {e["event_uuid"]: int(e.get("base_revision") or 0)
                            for e in envelopes or []}
            if not duplicate_without_id and result["event_uuid"] in base_by_uuid and \
                    result["revision"] <= base_by_uuid[result["event_uuid"]]:
                raise ValueError("identity_push_ack_incoherent")
        if result["status"] == "rejected" and (
                result.get("seq") is not None or result.get("revision") is not None
                or result.get("conflict_id") is not None):
            raise ValueError("identity_push_rejected_incoherent")
        if result["status"] == "conflict" and not _is_int(result.get("conflict_id")) \
                and result.get("conflict_id") is not None:
            raise ValueError("identity_push_conflict_incoherent")
        if "conflict_id" in result and result["conflict_id"] is not None and \
                not _counter_ok(result["conflict_id"], 1, MAX_SAFE_INTEGER):
            raise ValueError("identity_push_conflict_incoherent")
    counts = {status: sum(1 for r in results if r["status"] == status)
              for status in ("accepted", "duplicate", "conflict", "rejected")}
    for key, value in counts.items():
        if key in data and (not _is_int(data[key]) or data[key] != value):
            raise ValueError("identity_push_counts_incoherent")
    if "extra_fields_ignored" in data:
        total_extra = data["extra_fields_ignored"]
        result_extra = sum(int(r.get("extra_fields_ignored") or 0)
                           for r in results)
        # Totale = extra body + risultati; bound proporzionato al batch
        # (extra per evento bounded dai nodi payload, body bounded).
        if not _is_int(total_extra) or not result_extra <= total_extra \
                <= result_extra + 1_000:
            raise ValueError("identity_push_extra_incoherent")
    truncated = bool(data.get("duplicate_candidates_truncated")) or any(
        r.get("duplicate_candidates_truncated") for r in results)
    has_conflict = bool(counts["conflict"] or truncated or any(
        r.get("conflict_id") for r in results))
    if "ok" in data and data["ok"] is not (
            not counts["rejected"] and not has_conflict):
        raise ValueError("identity_push_code_incoherent")
    if "code" in data:
        expected_code = ("events_conflict" if has_conflict else
                         "events_rejected" if counts["rejected"] else
                         "push_applied")
        # Shadow dry-run gateway dichiara valid_dry_run a batch valido.
        if data["code"] != expected_code and not (
                dry_run and data["code"] == "valid_dry_run"
                and expected_code == "push_applied"):
            raise ValueError("identity_push_code_incoherent")
    result_retry = max((int(r.get("retry_after_seconds") or 0)
                        for r in results), default=0)
    if "retry_after_seconds" in data and \
            int(data.get("retry_after_seconds") or 0) != result_retry:
        raise ValueError("identity_push_recoverable_incoherent")
    acked_seqs = [r["seq"] for r in results
                  if r["status"] in {"accepted", "duplicate"}
                  and _counter_ok(r.get("seq"), 1, MAX_SAFE_INTEGER)]
    if acked_seqs and "last_acked_seq" in data and \
            data["last_acked_seq"] < max(acked_seqs):
        raise ValueError("identity_push_ack_incoherent")
    if acked_seqs and data.get("last_acked_counter") is not None and \
            data["last_acked_counter"] < max(acked_seqs):
        raise ValueError("identity_push_ack_incoherent")
    return results


def _dependencies(event: IdentityOutbox, payload: dict[str, Any]) -> set[tuple[str, str]]:
    deps: set[tuple[str, str]] = set()
    def add(dep_type: str, value: Any) -> None:
        if _valid_uuid(value):
            deps.add((dep_type, value))
    if event.entity_type in {"alias", "config", "tracking", "row_assertion"}:
        add("product", payload.get("product_uuid"))
    elif event.entity_type == "relationship":
        for field in ("source_uuid", "target_uuid"):
            add("product", payload.get(field))
    elif event.entity_type == "product":
        add("product", payload.get("merged_into_uuid"))
    elif event.entity_type == "decision":
        for field in ("product_uuid", "related_product_uuid"):
            add("product", payload.get(field))
        add("alias", payload.get("alias_uuid"))
        add("decision", payload.get("undo_of_uuid"))
    deps = {_entity_key(dep_type, dep_uuid) for dep_type, dep_uuid in deps}
    deps.discard(_entity_key(event.entity_type, event.entity_uuid))
    return deps


def _backoff_seconds(attempts: int) -> int:
    return min(3600, 30 * (2 ** min(max(int(attempts or 1) - 1, 0), 7)))


def _envelope_invalid_code(event: IdentityOutbox, envelope: dict[str, Any]) -> str | None:
    """Prevalidazione producer: malformati mai in batch centrale."""
    if not _valid_uuid(envelope.get("event_uuid")) or not _valid_uuid(envelope.get("device_id")):
        return "invalid_payload_local"
    if not _valid_uuid(envelope.get("entity_uuid")):
        return "invalid_payload_local"
    if not _counter_ok(envelope.get("device_counter"), 1, MAX_SAFE_INTEGER):
        return "invalid_payload_local"
    if not _counter_ok(envelope.get("base_revision"), 0, MAX_SAFE_INTEGER):
        return "invalid_payload_local"
    # Actor envelope canonica 1..120: niente formula/controlli/Cf/>120.
    if _actor(envelope.get("actor")) is None \
            or envelope.get("actor") != _actor(envelope.get("actor")):
        return "invalid_payload_local"
    if not isinstance(envelope.get("payload"), dict):
        return "invalid_payload_local"
    try:
        if _entity_uuid(event.entity_type, envelope["payload"]) != event.entity_uuid:
            return "invalid_payload_local"
    except Exception:  # noqa: BLE001
        return "invalid_payload_local"
    if envelope.get("change_type") != _change_type(
            event.entity_type, envelope["payload"]):
        return "invalid_payload_local"
    if _payload_hash(envelope["payload"]) != event.payload_hash:
        return "invalid_payload_local"
    if _local_invalid_code(event.entity_type, envelope["payload"]):
        return "invalid_payload_local"
    try:
        envelope_bytes = len(json.dumps(envelope, ensure_ascii=False).encode())
    except (TypeError, ValueError, UnicodeEncodeError, RecursionError):
        return "invalid_payload_local"
    if envelope_bytes > MAX_EVENT_BYTES:
        return "event_too_large"
    return None


def _structural_invalid(event: IdentityOutbox, envelope: dict[str, Any]) -> bool:
    """Malformato strutturale: gateway 400 senza ledger/outcome.

    Mai spedito per consumare counter: chiuso localmente suspended con
    shipping risolto. Invalido semantico payload invece outcome per-evento.
    """
    if _event_structural_invalid(
            event,
            envelope.get("payload") if isinstance(
                envelope.get("payload"), dict) else None):
        return True
    if not _valid_uuid(envelope.get("event_uuid")) \
            or not _valid_uuid(envelope.get("device_id")) \
            or not _valid_uuid(envelope.get("entity_uuid")):
        return True
    if not _counter_ok(envelope.get("device_counter"), 1, MAX_SAFE_INTEGER) \
            or not _counter_ok(envelope.get("base_revision"), 0,
                               MAX_SAFE_INTEGER) \
            or _actor(envelope.get("actor")) is None \
            or envelope.get("actor") != _actor(envelope.get("actor")) \
            or not isinstance(envelope.get("payload"), dict):
        return True
    try:
        if _entity_uuid(event.entity_type, envelope["payload"]) != event.entity_uuid:
            return True
    except Exception:  # noqa: BLE001
        return True
    return envelope.get("change_type") != _change_type(
        event.entity_type, envelope["payload"]) \
        or _payload_hash(envelope["payload"]) != event.payload_hash


def _repair_missing_dependencies(db: Session, actor: str) -> int:
    """Accoda dipendenze stabili mancanti o sospende dipendenti orfani."""
    repaired = 0
    pending = list(db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.status == "pending").order_by(IdentityOutbox.device_counter)))
    # Acked event con state incoerente non soddisfa la dipendenza:
    # repair riaccoda la dipendenza locale o sospende dichiarato.
    known = {_entity_key(e.entity_type, e.entity_uuid) for e in db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.status.in_(("pending", "pushing", "suspended", "conflict", "dead_letter"))))}
    states: dict[tuple[str, str], IdentitySyncEntityState] = {}
    for state_row in db.scalars(select(IdentitySyncEntityState)):
        key = _entity_key(state_row.entity_type, state_row.entity_uuid)
        states[key] = _prefer_state(states.get(key), state_row)
    for event in pending:
        payload = _parse_payload(event.payload_json)
        if payload is None:
            continue
        for dep_type, dep_uuid in _dependencies(event, payload):
            state = states.get((dep_type, dep_uuid))
            if (dep_type, dep_uuid) in known \
                    or _coherent_acked_payload(state) is not None:
                continue
            dep_event = None
            if dep_type == "product":
                product = db.scalar(select(Product).where(func.lower(Product.uuid) == _lower_uuid(dep_uuid)))
                confirming = (event.entity_type == "alias" and _alias_syncable(payload)) or (
                    event.entity_type == "decision" and _enum_ok(payload.get("action"), _CONFIRMING_ACTIONS))
                if product is not None:
                    dep_event = enqueue_event(
                        db, "product",
                        product_payload(db, product, referenced=confirming),
                        actor=actor)
            elif dep_type == "alias":
                alias = db.scalar(select(ProductAlias).where(func.lower(ProductAlias.uuid) == _lower_uuid(dep_uuid)))
                if alias is not None and alias.status in {"confirmed", "rejected"}:
                    _enqueue_product_ref(db, alias.product_id, actor=actor,
                                         referenced=_alias_syncable(alias_payload(db, alias) or {}))
                    dep_event = enqueue_event(db, "alias", alias_payload(db, alias), actor=actor)
            if dep_event is not None:
                repaired += 1
                known.add((dep_type, dep_uuid))
            else:
                event.status = "suspended"
                event.last_error_code = "dependency_missing_local"
                event.next_attempt_at = None
                event.updated_at = datetime.now()
                break
    return repaired


_LAST_SHADOW_COUNT_KEYS = (
    "accepted", "duplicate", "conflict", "rejected", "events",
    "events_checked", "batches", "batches_completed", "skipped_suspended",
    "skipped_actor_mismatch", "skipped_dependency", "skipped_acked_identical",
    "skipped_limit", "conflict_opened",
)


def _sanitize_last_shadow(raw: Any) -> dict[str, Any] | None:
    parsed = _parse_payload(raw) if isinstance(raw, str) else raw
    if not isinstance(parsed, dict):
        return None
    at = _sanitize_timestamp_value(parsed.get("at"))
    if at is None or not isinstance(parsed.get("ok"), bool) \
            or not isinstance(parsed.get("blocked"), bool) \
            or not isinstance(parsed.get("incomplete"), bool) \
            or parsed.get("mode") != "shadow" \
            or parsed.get("dry_run") is not True \
            or parsed.get("persisted") is not False:
        return None
    out: dict[str, Any] = {"at": at, "ok": parsed["ok"],
                           "blocked": parsed["blocked"],
                           "incomplete": parsed["incomplete"],
                           "mode": "shadow", "dry_run": True, "persisted": False}
    for key in _LAST_SHADOW_COUNT_KEYS:
        value = parsed.get(key)
        if not _is_int(value) or value < 0:
            return None
        out[key] = int(value)
    outcomes = out["accepted"] + out["duplicate"] + out["conflict"] + out["rejected"]
    # skipped_* esclusi sono snapshot fuori da events; solo skipped_limit
    # è sottoinsieme degli eventi candidati non controllati.
    skipped_excluded = (out["skipped_suspended"] + out["skipped_actor_mismatch"]
                        + out["skipped_dependency"]
                        + out["skipped_acked_identical"])
    code = parsed.get("error_code")
    if code is not None:
        code = _sanitize_error_code(code)
    if out["blocked"] and not code:
        return None
    if code and (parsed["ok"] or not out["blocked"]):
        return None
    incomplete_expected = bool(out["blocked"] or out["skipped_limit"]
                               or out["events_checked"] < out["events"]
                               or out["batches_completed"] < out["batches"])
    if out["events_checked"] > out["events"] \
            or out["batches_completed"] > out["batches"] \
            or outcomes != out["events_checked"] \
            or out["skipped_limit"] > out["events"] - out["events_checked"] \
            or (out["events"] > 0 and out["batches"] == 0) \
            or (out["events"] == 0 and out["batches"] != 0) \
            or (out["events_checked"] > 0 and out["batches_completed"] == 0) \
            or (out["batches_completed"] > 0 and out["events_checked"] == 0) \
            or out["batches"] > 100 or out["batches_completed"] > 100 \
            or out["conflict_opened"] > out["accepted"] + out["duplicate"] \
            + out["conflict"] \
            or out["incomplete"] != incomplete_expected \
            or parsed["ok"] != (not out["blocked"] and not out["incomplete"]
                                and not out["conflict"] and not out["rejected"]
                                and not out["conflict_opened"]):
        return None
    out["error_code"] = code
    codes = parsed.get("codes")
    if not isinstance(codes, dict):
        return None
    sanitized_codes: dict[str, int] = {}
    for raw_code, count in codes.items():
        if not _is_int(count) or count <= 0:
            return None
        bucket = _sanitize_error_code(raw_code)
        sanitized_codes[bucket] = sanitized_codes.get(bucket, 0) + int(count)
    if sum(sanitized_codes.values()) != outcomes:
        return None
    if sum(sanitized_codes.get(k, 0) for k in (
            "accepted", "valid_dry_run", "accepted_existing_content",
            "accepted_duplicate_candidate")) != out["accepted"]:
        return None
    if sum(sanitized_codes.get(k, 0) for k in (
            "duplicate", "duplicate_event", "duplicate_content",
            "duplicate_decision", "duplicate_row_assertion",
            "duplicate_idempotency_key")) != out["duplicate"]:
        return None
    conflict_codes = sum(count for code, count in sanitized_codes.items()
                         if code.endswith(("_divergent", "_missing",
                                           "_incoherent", "_semantic"))
                         or code in {"duplicate_product_candidate",
                                     "supplier_key_weak",
                                     "identity_state_downgrade"})
    if conflict_codes > out["conflict"] + out["rejected"]:
        return None
    out["codes"] = sanitized_codes
    return out


def _raw_datetime(value: Any) -> datetime | None:
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed is None or not (2000 <= parsed.year <= 2100):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def _sanitize_raw_identity_rows(db: Session, current: datetime,
                                actor: str | None) -> None:
    """Isola timestamp/attempts raw corrotti prima dei load ORM DateTime.

    SQLite type affinity può conservare testo in colonne DateTime/Integer:
    un solo evento corrotto non deve crashare l'intero push né bloccare
    gli indipendenti. Mai tentato/assegnato: created_at riparato a now
    (metadata envelope, payload/hash invariati). Tentato/assegnato o
    attempts corrotti: suspended invalid dichiarato, shipping risolto
    solo da owner normalizzato/blank; cross-actor resta barriera.
    """
    current_naive = current.astimezone(UTC).replace(tzinfo=None) \
        if current.tzinfo is not None else current
    future_limit = current_naive + timedelta(minutes=5)
    effective_actor = _actor(actor)
    changed = False
    rows = db.execute(text(
        "SELECT id, status, attempts, shipping_counter, shipping_actor, "
        "last_error_code, created_at, updated_at, next_attempt_at, "
        "acked_at, claimed_at, recoverable_evidence_at FROM identity_outbox"),
        execution_options={"autoflush": False}).all()
    for (event_id, status, attempts, shipping_counter, shipping_actor,
         _last_error, created_at, updated_at, next_attempt_at, acked_at,
         claimed_at, recoverable_at) in rows:
        updates: dict[str, Any] = {}
        owner = _actor(shipping_actor)
        # Owner senza counter è prenotazione: solo lui può claimare,
        # envelope mai con actor diverso dall'autenticato.
        if shipping_actor != owner:
            updates["shipping_actor"] = owner
        can_resolve = owner is None or owner == effective_actor
        attempts_ok = _counter_ok(attempts, 0, MAX_ATTEMPTS)
        created = _raw_datetime(created_at)
        if created is None or created > future_limit:
            updates["created_at"] = current_naive
            if status in {"pending", "suspended", "pushing"} and not (
                    attempts_ok and attempts == 0 and shipping_counter is None):
                updates.update(status="suspended",
                               last_error_code="invalid_payload_local",
                               next_attempt_at=None, claim_token=None,
                               claimed_at=None, attempts=-1)
                if can_resolve and (shipping_counter is None
                                    or _counter_ok(shipping_counter, 1, MAX_SAFE_INTEGER)):
                    updates["shipping_counter"] = None
                    updates["shipping_actor"] = None
        updated = _raw_datetime(updated_at)
        if updated is None or updated > future_limit:
            updates["updated_at"] = current_naive
        if next_attempt_at is not None:
            next_at = _raw_datetime(next_attempt_at)
            if next_at is None or next_at > current_naive + timedelta(hours=1):
                updates["next_attempt_at"] = (
                    current_naive + timedelta(hours=1)
                    if status in {"pending", "conflict"} else None)
        if acked_at is not None:
            acked = _raw_datetime(acked_at)
            if acked is None or acked > future_limit:
                updates["acked_at"] = None
        if claimed_at is not None and status != "pushing" \
                and _raw_datetime(claimed_at) is None:
            updates["claimed_at"] = None
            updates["claim_token"] = None
        if recoverable_at is not None:
            recoverable = _raw_datetime(recoverable_at)
            if recoverable is None or recoverable > future_limit:
                updates["recoverable_evidence_at"] = (
                    current_naive if status == "conflict" else None)
        if status not in _KNOWN_OUTBOX_STATUSES:
            updates.update(status="suspended", attempts=-1,
                           last_error_code="invalid_payload_local",
                           next_attempt_at=None, claim_token=None,
                           claimed_at=None)
            if can_resolve and (shipping_counter is None
                                or _counter_ok(shipping_counter, 1, MAX_SAFE_INTEGER)):
                updates["shipping_counter"] = None
                updates["shipping_actor"] = None
        if not attempts_ok:
            # Marker strutturale: -1 resta invalid_payload_local stabile,
            # mai riattivato dopo la riparazione raw degli altri campi.
            updates["attempts"] = -1
            if status in {"pending", "suspended", "pushing", "conflict"}:
                updates.update(status="suspended",
                               last_error_code="invalid_payload_local",
                               next_attempt_at=None, claim_token=None,
                               claimed_at=None)
                if can_resolve and (shipping_counter is None
                                    or _counter_ok(shipping_counter, 1, MAX_SAFE_INTEGER)):
                    updates["shipping_counter"] = None
                    updates["shipping_actor"] = None
        if updates:
            assignments = ", ".join(f"{key} = :{key}" for key in updates)
            db.execute(text(
                f"UPDATE identity_outbox SET {assignments} WHERE id = :event_id"),
                {**updates, "event_id": event_id},
                execution_options={"autoflush": False})
            changed = True
    for entity_type, entity_uuid, revision, last_seq, updated_at in db.execute(text(
            "SELECT entity_type, entity_uuid, central_revision, last_seq, "
            "updated_at FROM identity_sync_entity_state"),
            execution_options={"autoflush": False}).all():
        updates = {}
        if not _counter_ok(revision, 0):
            updates["central_revision"] = 0
            updates["status"] = "unknown"
        if last_seq is not None and not _counter_ok(last_seq, 1, MAX_SAFE_INTEGER):
            updates["last_seq"] = None
        updated = _raw_datetime(updated_at)
        if updated is None or updated > future_limit:
            # Evidenza ackata con timestamp corrotto/futuro non è nuova.
            updates["updated_at"] = datetime(2000, 1, 1)
        if updates:
            assignments = ", ".join(f"{key} = :{key}" for key in updates)
            db.execute(text(
                f"UPDATE identity_sync_entity_state SET {assignments} "
                "WHERE entity_type = :entity_type AND entity_uuid = :entity_uuid"),
                {**updates, "entity_type": entity_type,
                 "entity_uuid": entity_uuid},
                execution_options={"autoflush": False})
            changed = True
    if changed:
        db.expire_all()


def _persist_last_shadow(db: Session, summary: dict[str, Any]) -> None:
    """Persiste solo summary shadow coerente per diagnostica/CSV."""
    record = {
        "at": _timestamp(datetime.now(UTC)),
        "ok": (not summary.get("blocked") and not summary.get("incomplete")
               and not summary.get("conflict") and not summary.get("rejected")
               and not summary.get("conflict_opened")),
        "blocked": bool(summary.get("blocked")),
        "incomplete": bool(summary.get("incomplete")),
        "mode": "shadow", "dry_run": True, "persisted": False,
        "error_code": summary.get("error_code"),
        "codes": summary.get("codes") or {},
        **{key: int(summary.get(key) or 0) for key in _LAST_SHADOW_COUNT_KEYS},
    }
    if _sanitize_last_shadow(record) is None:
        record = {
            "at": _timestamp(datetime.now(UTC)), "ok": False, "blocked": True,
            "incomplete": True, "mode": "shadow", "dry_run": True,
            "persisted": False, "error_code": "shadow_summary_incoherent",
            "codes": {}, **{key: 0 for key in _LAST_SHADOW_COUNT_KEYS},
        }
    try:
        with identity_write_lock(db, expire=True):
            db.info["identity_sync_suppress"] = True
            try:
                _set_setting(db, LAST_SHADOW_KEY,
                             json.dumps(record, sort_keys=True))
                db.commit()
            finally:
                db.info.pop("identity_sync_suppress", None)
    except Exception:  # noqa: BLE001 - diagnostica mai blocca shadow
        db.rollback()


def _record_conflict_state(db: Session, event: IdentityOutbox,
                           current: datetime) -> None:
    """Outcome conflict non sovrascrive ackato coerente.

    Status/payload/hash/revision/updated_at ackati restano evidenza
    referente/cap; si salva solo last_error_code. Senza ack coerente
    lo state segue l'esito conflict/suspended/dead dell'evento.
    """
    state = _state(db, event.entity_type, event.entity_uuid)
    if state is not None and _coherent_acked_payload(state) is not None:
        # Core update: onupdate ORM non deve rinnovare updated_at,
        # evidenza ackata referente/cap da preservare esattamente.
        db.execute(update(IdentitySyncEntityState).where(
            IdentitySyncEntityState.entity_type == state.entity_type,
            IdentitySyncEntityState.entity_uuid == state.entity_uuid,
        ).values(last_error_code=event.last_error_code,
                 updated_at=state.updated_at),
            execution_options={"autoflush": False})
        db.expire(state)
        return
    if state is None:
        state = IdentitySyncEntityState(
            entity_type=event.entity_type, entity_uuid=event.entity_uuid)
        db.add(state)
    state.status = event.status
    state.last_error_code = event.last_error_code
    state.updated_at = current


async def push_identity_sync(
    db: Session,
    *,
    actor: str,
    transport: Transport,
    max_batches: int = 20,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Push/shadow secondo flag. ``off`` non contatta il centrale."""
    push_started = time.monotonic()
    mode = get_sync_mode(db)
    if mode == "off":
        return {"mode": mode, "pushed": 0, "dry_run": False, "persisted": False,
                "message": "Sincronizzazione identità spenta: nessun invio."}
    actor_error = _actor_error(actor)
    if actor_error:
        raise ValueError(actor_error)
    actor = _actor(actor) or ""
    if mode == "shadow":
        totals = {"accepted": 0, "duplicate": 0, "conflict": 0, "rejected": 0,
                  "events": 0, "events_checked": 0, "batches": 0,
                  "batches_completed": 0, "skipped_suspended": 0,
                  "skipped_actor_mismatch": 0, "skipped_dependency": 0,
                  "skipped_acked_identical": 0, "skipped_limit": 0,
                  "conflict_opened": 0, "incomplete": False}
        codes: dict[str, int] = {}

        def shadow_result(blocked: bool = False, error_code: str | None = None,
                          result_mode: str = mode) -> dict[str, Any]:
            totals["events_checked"] = sum(
                totals[key] for key in ("accepted", "duplicate", "conflict", "rejected"))
            totals["incomplete"] = bool(
                blocked or totals["skipped_limit"] > 0
                or totals["events_checked"] < totals["events"]
                or totals["batches_completed"] < totals["batches"])
            summary = {"mode": result_mode, "dry_run": True, "persisted": False,
                       **totals, "codes": codes}
            if blocked:
                summary["blocked"] = True
                summary["error_code"] = error_code or "gateway_unavailable"
            _persist_last_shadow(db, summary)
            return summary

        device_secret = get_device_secret(db)
        if not device_secret:
            result = shadow_result(True, "device_secret_missing_local")
            return {**result, "pushed": 0,
                    "message": "Riattiva shadow per generare il segreto dispositivo locale.",
                    **sync_diagnostics(db)["central_identity_sync"]}
        try:
            with identity_write_lock(db, expire=True):
                envelopes, skipped = _shadow_envelopes(db, actor)
                batches = _shadow_batches(envelopes)
        except Exception as exc:  # noqa: BLE001 - crash locale = blocked dichiarato
            raw_code = str(exc)[:120] or "shadow_envelopes_failed"
            code = raw_code if _is_known_error_code(raw_code) \
                else "shadow_envelopes_failed"
            return shadow_result(True, code)
        totals.update({
            "events": len(envelopes), "batches": len(batches),
            "skipped_suspended": skipped["suspended"],
            "skipped_actor_mismatch": skipped["actor_mismatch"],
            "skipped_dependency": skipped["dependency"],
            "skipped_acked_identical": skipped["acked_identical"],
            "skipped_limit": max(0, len(envelopes) - sum(
                len(p) for _b, p in batches[:100])),
        })
        for batch, primary_uuids in batches[:100]:
            if time.monotonic() - push_started > 150:
                return shadow_result(True, "push_deadline_exceeded")
            if get_sync_mode(db) != "shadow":
                return shadow_result(True, "mode_changed", get_sync_mode(db))
            try:
                data = await transport("identity_shadow_check", {
                    "contract_version": CONTRACT,
                    "device_id": batch[0]["device_id"], "device_secret": device_secret,
                    "events": batch,
                })
                results = _validate_push_response(
                    data, {e["event_uuid"] for e in batch}, dry_run=True, envelopes=batch)
            except Exception as exc:  # noqa: BLE001 - summary parziale dichiarato
                raw_code = str(exc)[:120] or "gateway_unavailable"
                code = raw_code if _is_known_error_code(raw_code) else "gateway_unavailable"
                return shadow_result(True, code)
            for result in results:
                if result["event_uuid"] not in primary_uuids:
                    continue
                totals[result["status"]] += 1
                if result.get("conflict_id"):
                    totals["conflict_opened"] += 1
                code = result["code"]
                if code.startswith("forbidden_field:"):
                    code = "forbidden_field"
                codes[code] = codes.get(code, 0) + 1
            totals["batches_completed"] += 1
        if get_sync_mode(db) != "shadow":
            return shadow_result(True, "mode_changed", get_sync_mode(db))
        return shadow_result()

    primary = primary_status(db)
    if not primary["primary_confirmed"]:
        return {"mode": mode, "dry_run": False, "persisted": False, "pushed": 0,
                "blocked": True, "error_code": "primary_confirmation_required",
                "message": "C2 preparatorio: conferma esplicita PC primario richiesta.",
                **sync_diagnostics(db)["central_identity_sync"]}
    device_id = primary["device_id"]
    device_secret = get_device_secret(db)
    if not device_secret:
        return {"mode": mode, "dry_run": False, "persisted": False, "pushed": 0,
                "blocked": True, "error_code": "device_secret_missing_local",
                **sync_diagnostics(db)["central_identity_sync"]}
    try:
        register = await transport("identity_register_device", {
            "contract_version": CONTRACT, "device_id": device_id, "device_secret": device_secret,
            "display_name": get_device_name(db), "app_version": "2.0.53",
            "primary_claim": _setting(db, PRIMARY_CLAIM_PENDING_KEY) == "1",
        })
    except Exception as exc:  # noqa: BLE001 - 409/422 register = bloccato, mai push
        raw_code = str(exc)[:120] or "gateway_unavailable"
        code = raw_code if _is_known_error_code(raw_code) else "gateway_unavailable"
        if code in {"primary_device_mismatch", "device_revoked",
                    "device_owner_mismatch", "device_secret_mismatch",
                    "device_identity_unbound_requires_manual_claim"}:
            _clear_central_primary_verified(db)
        return {"mode": mode, "dry_run": False, "persisted": False, "pushed": 0,
                "blocked": True, "error_code": code,
                **sync_diagnostics(db)["central_identity_sync"]}
    if not isinstance(register, dict) or register.get("ok") is not True \
            or register.get("device_id") != device_id \
            or register.get("primary") is not True:
        code = str(register.get("code") or "device_registration_invalid") \
            if isinstance(register, dict) else "device_registration_invalid"
        if not re.fullmatch(r"[a-z0-9_:-]{1,120}", code):
            code = "device_registration_invalid"
        if isinstance(register, dict) and register.get("primary") is False:
            code = "primary_device_mismatch"
        _clear_central_primary_verified(db)
        return {"mode": mode, "dry_run": False, "persisted": False, "pushed": 0,
                "blocked": True, "error_code": code,
                **sync_diagnostics(db)["central_identity_sync"]}
    current = now or datetime.now()
    with identity_write_lock(db, expire=True):
        if get_sync_mode(db) != "on" or not primary_status(db)["primary_confirmed"] \
                or get_device_id(db) != device_id or get_device_secret(db) != device_secret:
            return {"mode": get_sync_mode(db), "dry_run": False, "persisted": False,
                    "pushed": 0, "blocked": True, "error_code": "mode_or_primary_changed",
                    **sync_diagnostics(db)["central_identity_sync"]}
        db.info["identity_sync_suppress"] = True
        try:
            _set_setting(db, PRIMARY_CLAIM_PENDING_KEY, "")
            _set_setting(db, CENTRAL_PRIMARY_VERIFIED_DEVICE_KEY, device_id)
            _set_setting(db, CENTRAL_PRIMARY_VERIFIED_AT_KEY,
                         _timestamp(current.astimezone(UTC) if current.tzinfo else current.replace(tzinfo=UTC)) or "")
            db.commit()
        finally:
            db.info.pop("identity_sync_suppress", None)
    summary = {"mode": mode, "dry_run": False, "persisted": True, "accepted": 0,
               "duplicate": 0, "conflict": 0, "rejected": 0, "dead_letter": 0,
               "retry_scheduled": 0, "skipped_actor_mismatch": 0,
               "skipped_dependency": 0, "skipped_suspended": 0,
               "conflict_opened": 0, "batches": 0, "dependency_repaired": 0,
               "remaining_pending": 0, "has_more": False, "incomplete": False,
               "unknown_outcome_blocked": 0, "skipped_limit": 0,
               "barrier_escape_root_only": 0}
    # Recupero claim scaduti + sospensione legacy C4/C6, sotto lock identità.
    with identity_write_lock(db, expire=True):
        db.info["identity_sync_suppress"] = True
        try:
            _sanitize_raw_identity_rows(db, current, actor)
            claim_now = current.astimezone(UTC).replace(tzinfo=None) \
                if current.tzinfo is not None else current
            stale_before = claim_now - timedelta(minutes=15)
            # claimed_at futuro oltre tolleranza skew o non parsabile:
            # claim invalido dichiarato scaduto (push_claim_expired),
            # replay esatto stesso uuid/counter; entro tolleranza non
            # si ruba il claim. Raw SQL: un claimed_at corrotto farebbe
            # crashare il processor DateTime ORM prima del recupero.
            future_after = claim_now + _CLAIM_FUTURE_TOLERANCE
            expired_claim_ids = []
            for event_id, claimed_at in db.execute(text(
                    "SELECT id, claimed_at FROM identity_outbox "
                    "WHERE status = 'pushing'"),
                    execution_options={"autoflush": False}).all():
                claimed = None
                if isinstance(claimed_at, datetime):
                    claimed = claimed_at
                elif isinstance(claimed_at, str):
                    try:
                        claimed = datetime.fromisoformat(
                            claimed_at.replace("Z", "+00:00"))
                    except ValueError:
                        claimed = None
                if claimed is not None and claimed.tzinfo is not None:
                    claimed = claimed.astimezone(UTC).replace(tzinfo=None)
                if claimed is None or claimed <= stale_before \
                        or claimed > future_after:
                    expired_claim_ids.append(event_id)
            for event_id in expired_claim_ids:
                db.execute(text(
                    "UPDATE identity_outbox SET status = 'pending', "
                    "claim_token = NULL, claimed_at = NULL, "
                    "next_attempt_at = :current, "
                    "last_error_code = 'push_claim_expired', "
                    "updated_at = :current "
                    "WHERE id = :event_id AND status = 'pushing'"),
                    {"current": current.replace(tzinfo=None).isoformat(
                        sep=" "),
                     "event_id": event_id},
                    execution_options={"autoflush": False})
            if expired_claim_ids:
                db.expire_all()
            for event in list(db.scalars(select(IdentityOutbox).where(
                    IdentityOutbox.status.in_(("pending", "suspended"))))):
                _reevaluate_outbox_event(db, event, actor=actor)
            for event in list(db.scalars(select(IdentityOutbox).where(
                    IdentityOutbox.status == "conflict")
                    .order_by(IdentityOutbox.device_counter))):
                if _is_recoverable_code(event.last_error_code):
                    _handle_recoverable_conflict(db, event, current, actor=actor)
            db.flush()
            summary["dependency_repaired"] = _repair_missing_dependencies(db, actor)
            for event in list(db.scalars(select(IdentityOutbox).where(
                    IdentityOutbox.status.in_(("pending", "suspended"))))):
                _reevaluate_outbox_event(db, event, actor=actor)
            for event in db.scalars(select(IdentityOutbox).where(
                    IdentityOutbox.status == "pending",
                    IdentityOutbox.device_id.is_not(None),
                    IdentityOutbox.device_id != device_id)):
                event.status = "suspended"
                event.last_error_code = "device_mismatch_local"
                event.next_attempt_at = None
                event.updated_at = current
            db.commit()
        finally:
            db.info.pop("identity_sync_suppress", None)

    for _ in range(max(1, min(max_batches, 100))):
        if time.monotonic() - push_started > 150:
            summary["blocked"] = True
            summary["error_code"] = "push_deadline_exceeded"
            break
        if get_sync_mode(db) != "on" or not primary_status(db)["primary_confirmed"] \
                or get_device_id(db) != device_id:
            summary["blocked"] = True
            summary["error_code"] = "mode_or_primary_changed"
            break
        # Scansione completa leggera: >400 decisioni altro actor non devono
        # affamare eventi eleggibili successivi.
        all_events = list(db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.status.in_(("pending", "pushing", "suspended", "conflict", "dead_letter")))
            .order_by(IdentityOutbox.device_counter)))
        states: dict[tuple[str, str], IdentitySyncEntityState] = {}
        for state_row in db.scalars(select(IdentitySyncEntityState)):
            key = _entity_key(state_row.entity_type, state_row.entity_uuid)
            states[key] = _prefer_state(states.get(key), state_row)
        payloads: dict[int, dict[str, Any]] = {}
        by_entity: dict[tuple[str, str], list[IdentityOutbox]] = {}
        earliest_decision_event: dict[str, IdentityOutbox] = {}
        referente_by_product: dict[str, list[IdentityOutbox]] = {}
        for event in all_events:
            by_entity.setdefault(
                _entity_key(event.entity_type, event.entity_uuid), []).append(event)
            payload = _parse_payload(event.payload_json) or {}
            payloads[event.id] = payload
            if event.entity_type == "decision":
                refs = {_lower_uuid(payload.get("alias_uuid")),
                        _lower_uuid(payload.get("product_uuid")),
                        _lower_uuid(payload.get("related_product_uuid")),
                        str(payload.get("source_key") or "").lower()} - {""}
                for ref in refs:
                    previous = earliest_decision_event.get(ref)
                    if previous is None or _counter_key(event) < _counter_key(previous):
                        earliest_decision_event[ref] = event
                if _decision_referente_payload(payload):
                    for product_uuid in {payload.get("product_uuid"),
                                         payload.get("related_product_uuid")} - {None}:
                        referente_by_product.setdefault(
                            _lower_uuid(product_uuid), []).append(event)
            elif event.entity_type == "alias" and _alias_syncable(payload):
                referente_by_product.setdefault(
                    _lower_uuid(payload.get("product_uuid")), []).append(event)
        # Barriera esito ignoto/assegnato: nessun primo invio nuovo può
        # superare nel ledger un counter già assegnato non risolto.
        assigned_unresolved = [e for e in all_events
                               if isinstance(e.shipping_counter, int)
                               and not isinstance(e.shipping_counter, bool)
                               and e.shipping_counter > 0
                               and (e.status in {"pending", "pushing"}
                                    # Sospeso assegnato: esito centrale
                                    # potenzialmente ignoto, sempre barriera.
                                    or e.status == "suspended")]
        barrier_root = min(assigned_unresolved,
                           key=lambda e: int(e.shipping_counter or 0), default=None)
        pushing_active = [e for e in assigned_unresolved if e.status == "pushing"]
        if pushing_active:
            summary["unknown_outcome_blocked"] = len(pushing_active)
            break
        acked_referente_products = _acked_referente_products(db)

        def actor_mismatch(event: IdentityOutbox) -> bool:
            payload = payloads[event.id]
            return bool(
                (_shipping_actor(event)
                 and _shipping_actor(event) != actor)
                or (event.entity_type == "decision"
                    and (_actor(payload.get("actor") or event.actor) or "") != actor))

        def payload_invalid(event: IdentityOutbox) -> bool:
            payload = payloads[event.id]
            return _event_structural_invalid(event, payload) \
                or _local_invalid_code(event.entity_type, payload) is not None

        def blocker_reason(blocker: IdentityOutbox) -> tuple[bool, bool]:
            """(permanent, temporary) per un evento precedente bloccante."""
            if blocker.status in {"conflict", "dead_letter", "suspended"}:
                return True, False
            if blocker.status == "pushing":
                return False, True
            if blocker.status == "pending":
                if actor_mismatch(blocker) or payload_invalid(blocker):
                    return True, False
                return False, True
            return True, False

        def eligible_reason(event: IdentityOutbox, *,
                            barrier_closure: bool = False) -> tuple[bool, bool, bool]:
            """(eligible, permanent_failure, temporary_failure)."""
            if event.status != "pending":
                permanent, temporary = blocker_reason(event)
                return False, permanent, temporary
            if barrier_root is not None and not barrier_closure and event is not barrier_root:
                return False, False, True
            if event.next_attempt_at and event.next_attempt_at > current:
                return False, False, True
            if actor_mismatch(event) or payload_invalid(event):
                return False, True, False
            entity_key = _entity_key(event.entity_type, event.entity_uuid)
            earlier = [row for row in by_entity.get(entity_key, [])
                       if _is_earlier(row, event)]
            if earlier:
                permanent, temporary = blocker_reason(earlier[0])
                return False, permanent, temporary
            if event.entity_type == "decision":
                payload = payloads[event.id]
                refs = {_lower_uuid(payload.get("alias_uuid")),
                        _lower_uuid(payload.get("product_uuid")),
                        _lower_uuid(payload.get("related_product_uuid")),
                        str(payload.get("source_key") or "").lower()} - {""}
                blockers = {earliest_decision_event[ref].id: earliest_decision_event[ref]
                            for ref in refs
                            if ref in earliest_decision_event
                            and _is_earlier(earliest_decision_event[ref], event)}
                if blockers:
                    permanent, temporary = blocker_reason(
                        min(blockers.values(), key=_counter_key))
                    return False, permanent, temporary
            return True, False, False

        def eligible(event: IdentityOutbox, *, barrier_closure: bool = False) -> bool:
            return eligible_reason(event, barrier_closure=barrier_closure)[0]

        def referente_needs(event: IdentityOutbox) -> set[str]:
            """Prodotti provisional/legacy che richiedono referente in closure.

            Include config/tracking/relationship il cui prodotto è ackato
            provisional/legacy (dipendenza ackata non basta) e product
            upgrade da state provisional. Archive/merged e tombstone sono
            chiusure terminali: nessun referente richiesto.
            """
            payload = payloads[event.id]
            if event.entity_type == "product":
                if _enum_ok(payload.get("status"), {"archived", "merged"}):
                    return set()
                if payload.get("identity_state") != "confirmed":
                    return {_lower_uuid(event.entity_uuid)}
                state_payload = _coherent_acked_payload(states.get(
                    _entity_key(event.entity_type, event.entity_uuid)))
                if state_payload and state_payload.get("identity_state") != "confirmed":
                    return {_lower_uuid(event.entity_uuid)}
                return set()
            if event.entity_type in {"config", "tracking", "relationship"}:
                tombstone = _is_tombstone_payload(event.entity_type, payload)
                if tombstone:
                    return set()
                refs = {_lower_uuid(payload.get(field)) for field in (
                    ("product_uuid",) if event.entity_type != "relationship"
                    else ("source_uuid", "target_uuid"))} - {""}
                needs: set[str] = set()
                for ref in refs:
                    state_payload = _coherent_acked_payload(
                        states.get(("product", ref)))
                    if state_payload is not None:
                        if state_payload.get("identity_state") != "confirmed" \
                                and state_payload.get("status") == "active":
                            needs.add(ref)
                        continue
                    # Prodotto pending entra via dipendenza e dichiara lì
                    # il proprio bisogno; ackato incoerente non soddisfa.
                    pending = by_entity.get(("product", ref), [])
                    if not pending or pending[0].status != "pending":
                        needs.add(ref)
                return needs
            return set()

        def closure_for(root: IdentityOutbox, *, barrier_closure: bool = False
                        ) -> tuple[list[IdentityOutbox] | None, bool, bool]:
            """Closure con backtracking sui referenti alternativi.

            Dipendenze pending eleggibili (prodotto/config/tracking/
            relationship/alias/decisione) entrano nello stesso batch;
            dipendenza ackata coerente è soddisfatta anche con update
            pending. Un referente la cui closure fallisce non avvelena
            gli alternativi validi.
            """
            budget = [256]
            cap_hit = [False]
            closure_for.cap_hit = cap_hit  # type: ignore[attr-defined]

            def solve(queue: list[IdentityOutbox],
                      included: dict[str, IdentityOutbox],
                      included_keys: set[tuple[str, str]],
                      referente_for: set[str],
                      ) -> tuple[list[IdentityOutbox] | None, bool, bool]:
                if budget[0] <= 0:
                    return None, False, True
                if len(included) > MAX_EVENTS or sum(
                        len(row.payload_json or "") + 512
                        for row in included.values()) > MAX_BATCH_BYTES - 4096:
                    cap_hit[0] = True
                    return None, True, False
                budget[0] -= 1
                queue = [e for e in queue if e.event_uuid not in included]
                if not queue:
                    return sorted(included.values(),
                                  key=_counter_key), False, False
                event, rest = queue[0], queue[1:]
                ok, permanent, temporary = eligible_reason(
                    event, barrier_closure=barrier_closure)
                if not ok:
                    return None, permanent, temporary
                included = {**included, event.event_uuid: event}
                included_keys = included_keys | {
                    _entity_key(event.entity_type, event.entity_uuid)}
                referente_for = set(referente_for)
                payload = payloads[event.id]
                if event.entity_type == "alias" and _alias_syncable(payload):
                    referente_for.add(_lower_uuid(payload.get("product_uuid")))
                if event.entity_type == "decision" \
                        and _decision_referente_payload(payload):
                    referente_for.update(
                        _lower_uuid(payload[field])
                        for field in ("product_uuid", "related_product_uuid")
                        if payload.get(field))
                dep_events: list[IdentityOutbox] = []
                for dep in _dependencies(event, payload):
                    if dep in included_keys:
                        continue
                    if _coherent_acked_payload(states.get(dep)) is not None:
                        continue
                    rows = by_entity.get(dep, [])
                    if not rows:
                        return None, True, False
                    dep_event = rows[0]
                    if dep_event.status != "pending":
                        permanent, temporary = blocker_reason(dep_event)
                        return None, permanent, temporary
                    dep_events.append(dep_event)
                needs = sorted(referente_needs(event) - referente_for)
                if needs:
                    need = needs[0]
                    candidates_all = referente_by_product.get(need, [])
                    candidates = [row for row in candidates_all
                                  if eligible(row, barrier_closure=barrier_closure)]
                    candidates.sort(key=lambda row: (
                        0 if row.entity_type == "alias" else 1, row.device_counter))
                    # Bound referente con diversità di firma: decoy con
                    # stessa firma non affamano il candidato valido oltre
                    # i primi 12; cap 24 per tipo, budget closure invariato.
                    def _diverse(rows):
                        groups: dict[str, list] = {}
                        for row in rows:
                            q = payloads[row.id]
                            signature = "|".join(str(q.get(field) or "") for field in (
                                "action", "scope", "supplier_key", "normalized",
                                "supplier_code_normalized",
                                "product_uuid", "related_product_uuid",
                                "source_key"))
                            groups.setdefault(signature, []).append(row)
                        ordered = []
                        round_index = 0
                        while len(ordered) < len(rows):
                            added = False
                            for group in groups.values():
                                if round_index < len(group):
                                    ordered.append(group[round_index])
                                    added = True
                            if not added:
                                break
                            round_index += 1
                        return ordered[:24]
                    eligible_count = len(candidates)
                    candidates = (_diverse([row for row in candidates
                                            if row.entity_type == "alias"])
                                  + _diverse([row for row in candidates
                                              if row.entity_type == "decision"]))
                    referente_truncated = eligible_count > len(candidates)
                    if not candidates:
                        if not candidates_all:
                            return None, True, False
                        reasons = [eligible_reason(
                            row, barrier_closure=barrier_closure)[1:]
                            for row in candidates_all]
                        if any(temporary and not permanent
                               for permanent, temporary in reasons):
                            return None, False, True
                        return None, True, False
                    failures: list[tuple[bool, bool]] = []
                    for referente in candidates:
                        branch_refs = set(referente_for)
                        branch_refs.add(need)
                        ref_payload = payloads[referente.id]
                        for field in ("product_uuid", "related_product_uuid"):
                            if ref_payload.get(field):
                                branch_refs.add(_lower_uuid(ref_payload[field]))
                        # Re-queue event: altri needs (relationship) e
                        # dipendenze vengono risolti nel ramo scelto.
                        branch_included = {k: v for k, v in included.items()
                                           if k != event.event_uuid}
                        branch_keys = included_keys - {
                            _entity_key(event.entity_type, event.entity_uuid)}
                        result, permanent, temporary = solve(
                            [referente, event] + rest + dep_events,
                            branch_included, branch_keys, branch_refs)
                        if result is not None:
                            return result, False, False
                        failures.append((permanent, temporary))
                    if any(temporary and not permanent
                           for permanent, temporary in failures):
                        return None, False, True
                    if referente_truncated:
                        # Cap candidati dichiarato: valido oltre cap non
                        # provato, mai permanent/root-only per truncazione.
                        cap_hit[0] = True
                        return None, False, True
                    return None, True, False
                return solve(rest + dep_events, included, included_keys,
                             referente_for)

            return solve([root], {}, set(), set(acked_referente_products))

        def permanent_blocker(blocker: IdentityOutbox,
                              seen: frozenset[int] = frozenset()) -> bool:
            if blocker.id in seen:
                return False
            seen = seen | {blocker.id}
            if blocker.status in {"conflict", "dead_letter", "suspended"}:
                return True
            if blocker.status != "pending":
                return False
            if actor_mismatch(blocker) or payload_invalid(blocker):
                return True
            if blocker.next_attempt_at and blocker.next_attempt_at > current:
                return False
            earlier_rows = [row for row in by_entity.get(
                _entity_key(blocker.entity_type, blocker.entity_uuid), [])
                if _is_earlier(row, blocker)]
            if earlier_rows:
                return permanent_blocker(earlier_rows[0], seen)
            closure, permanent, _temporary = closure_for(
                blocker, barrier_closure=True)
            return closure is None and permanent

        def root_escape_allowed(root: IdentityOutbox, permanent: bool,
                                *, allow_invalid: bool = False) -> bool:
            """Root-only solo closure permanentemente ineleggibile/cap."""
            if not permanent or root.status not in {"pending", "suspended"}:
                return False
            if root.next_attempt_at and root.next_attempt_at > current:
                return False
            if actor_mismatch(root) or (payload_invalid(root) and not allow_invalid):
                return False
            if root.device_id and root.device_id != device_id:
                return False
            entity_key = _entity_key(root.entity_type, root.entity_uuid)
            earlier = [row for row in by_entity.get(entity_key, [])
                       if _is_earlier(row, root)]
            # Earlier pending permanentemente ineleggibile (actor/invalido/
            # catena permanente) non deve deadlockare la barriera: root-only
            # sicuro, earlier resta bloccato e dichiarato. Backoff/pushing/
            # eleggibile temporaneo invece vieta l'escape.
            if any(row.status == "pushing" or
                   (row.status == "pending" and not permanent_blocker(row))
                   for row in earlier):
                return False
            if root.entity_type == "decision":
                payload = payloads[root.id]
                refs = {_lower_uuid(payload.get("alias_uuid")),
                        _lower_uuid(payload.get("product_uuid")),
                        _lower_uuid(payload.get("related_product_uuid")),
                        str(payload.get("source_key") or "").lower()} - {""}
                if any(ref in earliest_decision_event
                       and _is_earlier(earliest_decision_event[ref], root)
                       and (earliest_decision_event[ref].status == "pushing" or
                            (earliest_decision_event[ref].status == "pending" and
                             not permanent_blocker(earliest_decision_event[ref])))
                       for ref in refs):
                    return False
            return True

        scan_state = {row.id: (row.status, row.shipping_counter,
                               row.attempts, row.next_attempt_at,
                               row.device_counter) for row in all_events}
        selected: list[IdentityOutbox] = []
        selected_uuids: set[str] = set()
        size = 0
        actor_skipped = dependency_skipped = suspended_skipped = 0
        for event in ([barrier_root] if barrier_root is not None else all_events):
            if event.status == "suspended" and barrier_root is not None \
                    and event is barrier_root \
                    and event.last_error_code == "invalid_payload_local":
                if not root_escape_allowed(event, True, allow_invalid=True):
                    summary["unknown_outcome_blocked"] = 1
                    summary["error_code"] = (
                        "barrier_root_actor_mismatch" if actor_mismatch(event)
                        else "barrier_root_backoff" if event.next_attempt_at
                        and event.next_attempt_at > current
                        else "barrier_root_dependency")
                    suspended_skipped += 1
                    continue
                # Escape root-only: envelope esatto al gateway, outcome
                # noto consuma il counter e solleva la barriera.
                event.status = "pending"
                db.commit()
                selected = [event]
                selected_uuids = {event.event_uuid}
                summary["barrier_escape_root_only"] += 1
                break
            if event.status == "suspended":
                suspended_skipped += 1
                if barrier_root is not None and event is barrier_root:
                    summary["unknown_outcome_blocked"] = 1
                    summary["error_code"] = (
                        "barrier_root_suspended"
                        if _is_suspended_code(event.last_error_code)
                        else "barrier_root_invalid")
                continue
            if event.event_uuid in selected_uuids or event.status != "pending":
                continue
            if actor_mismatch(event):
                actor_skipped += 1
                if barrier_root is not None and event is barrier_root:
                    summary["unknown_outcome_blocked"] = 1
                    summary["error_code"] = "barrier_root_actor_mismatch"
                continue
            closure, permanent, _temporary = closure_for(
                event, barrier_closure=barrier_root is not None)
            if closure is None and getattr(closure_for, "cap_hit", [False])[0]:
                summary["skipped_limit"] += 1
            if closure is None:
                if barrier_root is not None and event is barrier_root \
                        and root_escape_allowed(event, permanent):
                    selected = [event]
                    selected_uuids = {event.event_uuid}
                    summary["barrier_escape_root_only"] += 1
                    break
                dependency_skipped += 1
                if barrier_root is not None and event is barrier_root:
                    summary["unknown_outcome_blocked"] = 1
                    summary["error_code"] = (
                        "barrier_root_invalid" if payload_invalid(event)
                        else "barrier_root_backoff" if event.next_attempt_at
                        and event.next_attempt_at > current
                        else "barrier_root_dependency")
                continue
            additions = [row for row in closure if row.event_uuid not in selected_uuids]
            additions_size = sum(len(json.dumps(_event_envelope(db, row, actor),
                                                ensure_ascii=False).encode())
                                 for row in additions)
            if len(additions) > MAX_EVENTS or additions_size > MAX_BATCH_BYTES - 4096:
                summary["skipped_limit"] += 1
                if barrier_root is not None and event is barrier_root \
                        and root_escape_allowed(event, True):
                    selected = [event]
                    selected_uuids = {event.event_uuid}
                    summary["barrier_escape_root_only"] += 1
                    break
                if barrier_root is not None and event is barrier_root:
                    summary["unknown_outcome_blocked"] = 1
                    summary["error_code"] = "barrier_root_limit"
                continue
            if selected and (len(selected) + len(additions) > MAX_EVENTS or
                             size + additions_size > MAX_BATCH_BYTES - 4096):
                continue
            selected.extend(additions)
            selected_uuids.update(row.event_uuid for row in additions)
            size += additions_size
            if len(selected) >= MAX_EVENTS:
                break
        summary["skipped_actor_mismatch"] = max(summary["skipped_actor_mismatch"], actor_skipped)
        summary["skipped_dependency"] = max(summary["skipped_dependency"], dependency_skipped)
        summary["skipped_suspended"] = max(summary["skipped_suspended"], suspended_skipped)
        if not selected:
            break
        if time.monotonic() - push_started > 150:
            summary["blocked"] = True
            summary["error_code"] = "push_deadline_exceeded"
            break
        selected.sort(key=lambda e: (e.shipping_counter is None,
                                     int(e.shipping_counter or 0), e.device_counter))
        claim_token = str(uuid.uuid4())
        envelopes: list[dict[str, Any]] = []
        claimed: list[IdentityOutbox] = []
        claim_lock = identity_write_lock(db, expire=True)
        claim_lock.__enter__()
        db.info["identity_sync_suppress"] = True
        claim_rescan = False
        try:
            if get_sync_mode(db) != "on" or not primary_status(db)["primary_confirmed"] \
                    or get_device_id(db) != device_id:
                summary["blocked"] = True
                summary["error_code"] = "mode_or_primary_changed"
                db.rollback()
                break
            # Write-lock SQLite multi-processo: serializza claim tra processi
            # sullo stesso DB (identity_write_lock è solo in-process).
            db.execute(text("INSERT OR IGNORE INTO settings(key, value) VALUES (:key, '0')"),
                       {"key": SHIPPING_COUNTER_KEY}, execution_options={"autoflush": False})
            db.execute(text("UPDATE settings SET value = value WHERE key = :key"),
                       {"key": SHIPPING_COUNTER_KEY}, execution_options={"autoflush": False})
            # Barriera cross-processo: un pushing altrui non scaduto blocca
            # nuovi claim (single-flight effettivo sul device).
            active_pushing = int(db.scalar(select(func.count()).select_from(IdentityOutbox).where(
                IdentityOutbox.status == "pushing",
                IdentityOutbox.claimed_at > current - timedelta(minutes=15),
                IdentityOutbox.claimed_at
                <= current + _CLAIM_FUTURE_TOLERANCE)) or 0)
            if active_pushing:
                summary["unknown_outcome_blocked"] = active_pushing
                db.rollback()
                break
            # Rivalidazione barriera precomputed dentro write-lock: root
            # assegnato/backoff/earlier apparso tra scan e claim impone
            # rescan, mai primo invio che supera la barriera.
            selected_ids = {e.id for e in selected}
            fresh_unresolved = list(db.scalars(select(IdentityOutbox).where(
                IdentityOutbox.status.in_((
                    "pending", "pushing", "suspended", "conflict", "dead_letter")))
                .order_by(IdentityOutbox.device_counter),
                execution_options={"autoflush": False}))
            stale_selection = False
            for row in fresh_unresolved:
                if row.id in selected_ids:
                    continue
                # Solo cambiamenti tra scan e claim sono stale: assegnati
                # maggiori/earlier permanenti già visti dallo scan sono
                # selezione legittima (escape/barriera già valutati).
                if scan_state.get(row.id) == (row.status, row.shipping_counter,
                                              row.attempts, row.next_attempt_at,
                                              row.device_counter):
                    continue
                if isinstance(row.shipping_counter, int) \
                        and not isinstance(row.shipping_counter, bool) \
                        and row.shipping_counter > 0 \
                        and row.status in {"pending", "pushing", "suspended"}:
                    stale_selection = True
                    break
                for event in selected:
                    if _entity_key(row.entity_type, row.entity_uuid) == \
                            _entity_key(event.entity_type, event.entity_uuid) \
                            and _is_earlier(row, event):
                        stale_selection = True
                        break
                    if event.entity_type == "decision" \
                            and row.entity_type == "decision" \
                            and _is_earlier(row, event):
                        event_payload = payloads.get(event.id) or {}
                        row_payload = _parse_payload(row.payload_json) or {}
                        event_refs = {_lower_uuid(event_payload.get(f)) for f in
                                      ("alias_uuid", "product_uuid",
                                       "related_product_uuid")} | {
                            str(event_payload.get("source_key") or "").lower()}
                        row_refs = {_lower_uuid(row_payload.get(f)) for f in
                                    ("alias_uuid", "product_uuid",
                                     "related_product_uuid")} | {
                            str(row_payload.get("source_key") or "").lower()}
                        if (event_refs - {""}) & (row_refs - {""}):
                            stale_selection = True
                            break
                if stale_selection:
                    break
            if stale_selection:
                db.rollback()
                claim_rescan = True
            invalid_events = []
            for event in ([] if claim_rescan else selected):
                envelope = _event_envelope(db, event, actor)
                oversized = len(json.dumps(
                    envelope, ensure_ascii=False).encode()) > MAX_EVENT_BYTES
                structural = _structural_invalid(event, envelope)
                # Cap dimensione mai bypassato, nemmeno root assegnato o
                # invalido semantico: dead-letter event_too_large stabile,
                # barriera sollevata dallo stato dead, mai spedito.
                invalid = "event_too_large" if oversized else \
                    _envelope_invalid_code(event, envelope) or (
                        "invalid_payload_local" if structural else None)
                # Root semantico invalido assegnato (entro cap): envelope
                # esatto al gateway per consumare counter. Strutturale:
                # 400 senza ledger, chiuso locale suspended/shipping
                # risolto.
                if invalid and (oversized or structural
                                or not (barrier_root is not None
                                        and event is barrier_root
                                        and event.shipping_counter is not None)):
                    invalid_events.append((event, invalid, structural))
            if invalid_events:
                for event, invalid, structural in invalid_events:
                    values: dict[str, Any] = {
                        "status": "suspended" if invalid == "invalid_payload_local"
                        else "dead_letter",
                        "last_error_code": invalid, "next_attempt_at": None,
                        "updated_at": current}
                    if structural and (
                            event.shipping_counter is None
                            or _counter_ok(event.shipping_counter, 1, MAX_SAFE_INTEGER)):
                        values["shipping_counter"] = None
                        values["shipping_actor"] = None
                    updated = db.execute(update(IdentityOutbox).where(
                        IdentityOutbox.id == event.id,
                        IdentityOutbox.status == "pending",
                        IdentityOutbox.payload_hash == event.payload_hash,
                    ).values(**values),
                        execution_options={"autoflush": False}).rowcount
                    if updated and invalid != "invalid_payload_local":
                        summary["dead_letter"] += 1
                    elif updated:
                        summary["skipped_suspended"] += 1
                db.commit()
                continue
            replay_uuids = {e.event_uuid for e in selected
                            if e.attempts or e.shipping_counter is not None}
            unassigned = [] if claim_rescan else [
                e for e in selected if e.shipping_counter is None]
            try:
                reserved = _reserve_shipping_counters(db, len(unassigned))
            except ValueError:
                summary["blocked"] = True
                summary["error_code"] = "counter_setting_invalid"
                db.rollback()
                break
            if any(not _counter_ok(counter, 1, MAX_SAFE_INTEGER)
                   for counter in reserved):
                summary["blocked"] = True
                summary["error_code"] = "counter_setting_invalid"
                db.rollback()
                break
            assigned = {e.id: counter for e, counter in zip(unassigned, reserved)}
            claim_time = now or datetime.now()
            for event in ([] if claim_rescan else selected):
                shipping_counter = event.shipping_counter \
                    if event.shipping_counter is not None else assigned[event.id]
                old_attempts = event.attempts or 0
                updated = db.execute(update(IdentityOutbox).where(
                    IdentityOutbox.id == event.id,
                    IdentityOutbox.event_uuid == event.event_uuid,
                    IdentityOutbox.payload_hash == event.payload_hash,
                    IdentityOutbox.device_counter == event.device_counter,
                    IdentityOutbox.base_revision == event.base_revision,
                    IdentityOutbox.change_type == event.change_type,
                    IdentityOutbox.entity_type == event.entity_type,
                    IdentityOutbox.entity_uuid == event.entity_uuid,
                    IdentityOutbox.status == "pending",
                    IdentityOutbox.attempts == (event.attempts or 0),
                    (IdentityOutbox.last_error_code.is_(None)
                     if event.last_error_code is None
                     else IdentityOutbox.last_error_code == event.last_error_code),
                    (IdentityOutbox.device_id.is_(None)
                     if event.device_id is None
                     else IdentityOutbox.device_id == event.device_id),
                    (IdentityOutbox.shipping_actor.is_(None)
                     if event.shipping_actor is None
                     else IdentityOutbox.shipping_actor == event.shipping_actor),
                    (IdentityOutbox.shipping_counter.is_(None)
                     if event.shipping_counter is None
                     else IdentityOutbox.shipping_counter == event.shipping_counter),
                    (IdentityOutbox.next_attempt_at.is_(None))
                    | (IdentityOutbox.next_attempt_at <= current),
                ).values(status="pushing", claim_token=claim_token, claimed_at=claim_time,
                         shipping_counter=shipping_counter,
                         shipping_actor=_shipping_actor(event) or actor,
                         attempts=IdentityOutbox.attempts + 1, updated_at=claim_time),
                    execution_options={"autoflush": False}).rowcount
                if not updated:
                    db.rollback()
                    claimed = []
                    envelopes = []
                    claim_rescan = True
                    break
                event.shipping_counter = shipping_counter
                event.shipping_actor = _shipping_actor(event) or actor
                event.status = "pushing"
                # Non rileggere attempts dopo update SQL: sarebbe già +1.
                event.attempts = old_attempts + 1
                claimed.append(event)
                envelopes.append(_event_envelope(db, event, actor))
            else:
                if not claim_rescan:
                    db.commit()
        finally:
            db.info.pop("identity_sync_suppress", None)
            claim_lock.__exit__(None, None, None)
        if claim_rescan:
            continue
        if not claimed:
            break
        if not envelopes:
            continue
        try:
            data = await transport("identity_push", {
                "contract_version": CONTRACT, "device_id": device_id,
                "device_secret": device_secret, "events": envelopes,
            })
            results = _validate_push_response(
                data, {e["event_uuid"] for e in envelopes}, envelopes=envelopes,
                replay_uuids=replay_uuids)
        except Exception as exc:  # noqa: BLE001 - retry con backoff, mai perdere eventi
            raw_code = str(exc)[:120] or "gateway_unavailable"
            code = raw_code if _is_known_error_code(raw_code) else "gateway_unavailable"
            result_lock = identity_write_lock(db, expire=True)
            result_lock.__enter__()
            db.info["identity_sync_suppress"] = True
            try:
                for event in claimed:
                    fresh = db.get(IdentityOutbox, event.id)
                    if fresh is None or fresh.status != "pushing" or fresh.claim_token != claim_token \
                            or fresh.payload_hash != event.payload_hash:
                        continue
                    permanent = code in {"identity_sync_not_implemented"}
                    capped = int(fresh.attempts or 0) >= 8 and code in {
                        "batch_too_large", "body_too_large"}
                    fresh.status = "dead_letter" if permanent else \
                        "suspended" if capped else "pending"
                    fresh.claim_token = None
                    fresh.claimed_at = None
                    fresh.next_attempt_at = None if permanent or capped else current + timedelta(
                        seconds=_backoff_seconds(fresh.attempts))
                    fresh.last_error_code = code
                    fresh.updated_at = current
                    summary["dead_letter" if permanent else
                            "skipped_suspended" if capped else "retry_scheduled"] += 1
                _set_setting(db, LAST_PUSH_KEY, json.dumps(
                    {"at": _timestamp(current), "ok": False, "code": code}, sort_keys=True))
                db.commit()
            finally:
                db.info.pop("identity_sync_suppress", None)
                result_lock.__exit__(None, None, None)
            summary["error_code"] = code
            break
        summary["batches"] += 1
        result_lock = identity_write_lock(db, expire=True)
        result_lock.__enter__()
        db.info["identity_sync_suppress"] = True
        try:
            claimed_by_uuid = {e.event_uuid: e for e in claimed}
            for result in results:
                event = db.get(IdentityOutbox, claimed_by_uuid[result["event_uuid"]].id)
                if event is None or event.status != "pushing" or event.claim_token != claim_token \
                        or event.payload_hash != claimed_by_uuid[result["event_uuid"]].payload_hash:
                    continue
                status = result["status"]
                summary[status] += 1
                event.last_error_code = result["code"]
                event.updated_at = current
                event.claim_token = None
                event.claimed_at = None
                if result.get("conflict_id"):
                    event.conflict_id = result["conflict_id"]
                    summary["conflict_opened"] += 1
                if status == "duplicate" and not (
                        _is_int(result.get("seq")) and result["seq"] >= 1
                        and _is_int(result.get("revision")) and result["revision"] >= 1):
                    event.status = "conflict"
                    event.last_error_code = "duplicate_without_revision"
                    event.next_attempt_at = current + timedelta(
                        seconds=_backoff_seconds(event.attempts))
                elif status in {"accepted", "duplicate"}:
                    event.status = "acked"
                    event.central_seq = result["seq"]
                    event.central_revision = result["revision"]
                    event.acked_at = current
                    event.next_attempt_at = None
                    state = _state(db, event.entity_type, event.entity_uuid)
                    if state is None:
                        state = IdentitySyncEntityState(entity_type=event.entity_type, entity_uuid=event.entity_uuid)
                        db.add(state)
                    if int(result["revision"]) >= _bounded_revision(state):
                        changed = (
                            int(result["revision"]) != _bounded_revision(state)
                            or state.payload_hash != event.payload_hash
                            or state.payload_json != event.payload_json
                            or state.status != "acked")
                        state.central_revision = result["revision"]
                        state.last_seq = result["seq"]
                        state.payload_hash = event.payload_hash
                        state.payload_json = event.payload_json
                        state.status = "acked"
                        state.last_error_code = result["code"] if result.get("conflict_id") else None
                        if changed:
                            state.updated_at = current
                    # Cleanup outcome: recoverable più vecchio obsoleto se
                    # un newer della stessa entità è appena stato ackato.
                    for older in list(db.scalars(select(IdentityOutbox).where(
                            IdentityOutbox.entity_type == event.entity_type,
                            func.lower(IdentityOutbox.entity_uuid)
                            == _lower_uuid(event.entity_uuid),
                            IdentityOutbox.device_counter < event.device_counter,
                            IdentityOutbox.status == "conflict"))):
                        if _is_recoverable_code(older.last_error_code):
                            _discard_outbox_event(db, older)
                elif status == "conflict":
                    # Conflict con codice suspended C4: sospeso sticky,
                    # conflict_id conservato per la risoluzione C4.
                    event.status = "suspended" if _is_suspended_code(result["code"]) else "conflict"
                    if _is_int(result.get("recoverable_attempts")):
                        event.attempts = max(int(event.attempts or 0),
                                             int(result["recoverable_attempts"]))
                    retry_after = result.get("retry_after_seconds")
                    event.next_attempt_at = (
                        current + timedelta(seconds=max(
                            _backoff_seconds(event.attempts),
                            int(retry_after) if _is_int(retry_after) else 0))
                        if event.status == "conflict"
                        and _gateway_cap_code(result["code"])
                        and not result.get("recoverable_cap_exceeded")
                        and int(event.attempts or 0) < 8 else None)
                    if event.status == "suspended":
                        summary["skipped_suspended"] += 1
                        event.shipping_counter = None
                        event.shipping_actor = None
                    code = result["code"]
                    if _is_invalid_outcome_code(code) \
                            and not _is_recoverable_code(code) \
                            and not _is_suspended_code(code) \
                            and code not in _RETRYABLE_CODES:
                        # Shape gateway attesa per *_invalid è rejected:
                        # se arriva conflict, stessa chiusura stabile di
                        # rejected (dead-letter, o suspended locale con
                        # shipping risolto), conflict_id conservato,
                        # nessun loop automatico.
                        payload = _parse_payload(event.payload_json)
                        if payload is None or _local_invalid_code(
                                event.entity_type, payload) is not None:
                            event.status = "suspended"
                            event.last_error_code = "invalid_payload_local"
                            event.shipping_counter = None
                            event.shipping_actor = None
                            summary["skipped_suspended"] += 1
                        else:
                            event.status = "dead_letter"
                            event.last_error_code = code
                            summary["dead_letter"] += 1
                        event.next_attempt_at = None
                    _record_conflict_state(db, event, current)
                else:
                    code = result["code"]
                    if _is_suspended_code(code):
                        event.status = "suspended"
                        event.next_attempt_at = None
                        event.shipping_counter = None
                        event.shipping_actor = None
                        summary["skipped_suspended"] += 1
                    elif _is_recoverable_code(code):
                        newer = _newer_outbox_events(db, event)
                        payload = _parse_payload(event.payload_json) or {}
                        if _is_int(result.get("recoverable_attempts")):
                            event.attempts = max(int(event.attempts or 0),
                                                 int(result["recoverable_attempts"]))
                        if any(row.status == "acked" for row in newer):
                            _discard_outbox_event(db, event)
                        elif result.get("recoverable_cap_exceeded") \
                                or int(event.attempts or 0) >= 8:
                            # Cap hard anche su rejected: resta conflict
                            # recoverable, riattivabile solo da evidenza
                            # ackata coerente più nuova in pre-pass.
                            event.status = "conflict"
                            event.next_attempt_at = None
                            event.updated_at = current
                        elif any(row.status in {"pending", "pushing"}
                                 and (row.attempts or row.shipping_counter is not None)
                                 for row in newer) \
                                or not _recoverable_ready(db, event, payload, actor=actor):
                            # Condizione invariata o newer spedito: marker
                            # conflict recoverable, niente loop immediato e
                            # niente mutazione dell'evento spedito più nuovo.
                            event.status = "conflict"
                            event.next_attempt_at = None
                        else:
                            old_attempts = int(event.attempts or 0)
                            _rotate_recoverable(db, event, current)
                            retry_after = result.get("retry_after_seconds")
                            event.next_attempt_at = current + timedelta(seconds=max(
                                _backoff_seconds(old_attempts or 1),
                                int(retry_after) if _is_int(retry_after) else 0))
                            summary["retry_scheduled"] += 1
                    elif code in _RETRYABLE_CODES:
                        event.status = "pending"
                        event.next_attempt_at = current + timedelta(
                            seconds=_backoff_seconds(event.attempts))
                        summary["retry_scheduled"] += 1
                    elif _is_invalid_outcome_code(code):
                        payload = _parse_payload(event.payload_json)
                        if payload is None or _local_invalid_code(
                                event.entity_type, payload) is not None:
                            # Invalido locale: suspended, shipping risolto.
                            event.status = "suspended"
                            event.last_error_code = "invalid_payload_local"
                            event.next_attempt_at = None
                            event.shipping_counter = None
                            event.shipping_actor = None
                            summary["skipped_suspended"] += 1
                        else:
                            # Localmente valido, gateway invalido: dead
                            # stabile col codice gateway, mai loop suspended.
                            event.status = "dead_letter"
                            event.last_error_code = code
                            event.next_attempt_at = None
                            summary["dead_letter"] += 1
                    else:
                        event.status = "dead_letter"
                        event.next_attempt_at = None
                        summary["dead_letter"] += 1
            _set_setting(db, LAST_PUSH_KEY, json.dumps(
                {"at": _timestamp(current),
                 "ok": summary["conflict"] == 0 and summary["rejected"] == 0
                       and summary["conflict_opened"] == 0,
                 **{k: summary[k] for k in ("accepted", "duplicate", "conflict",
                                             "rejected", "conflict_opened")}},
                sort_keys=True))
            db.commit()
        finally:
            db.info.pop("identity_sync_suppress", None)
            result_lock.__exit__(None, None, None)
    remaining = int(db.scalar(select(func.count()).select_from(IdentityOutbox).where(
        IdentityOutbox.status == "pending")) or 0)
    unresolved = int(db.scalar(select(func.count()).select_from(IdentityOutbox).where(
        IdentityOutbox.status.in_(("pending", "pushing", "suspended",
                                  "conflict", "dead_letter")))) or 0)
    summary["remaining_pending"] = remaining
    summary["has_more"] = remaining > 0
    summary["incomplete"] = unresolved > 0 or bool(summary.get("blocked"))
    return {**summary, **sync_diagnostics(db)["central_identity_sync"]}


def _retry_dead_letters_locked(db: Session) -> dict[str, Any]:
    """Rimette in coda dead-letter solo su primario attivo."""
    if get_sync_mode(db) != "on" or not primary_status(db)["primary_confirmed"]:
        return {"requeued": 0, "blocked": True,
                "error_code": "primary_confirmation_required",
                **sync_diagnostics(db)["central_identity_sync"]}
    db.info["identity_sync_suppress"] = True
    try:
        events = [e for e in db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.status == "dead_letter"))
            if not _is_suspended_code(e.last_error_code)
            and e.last_error_code not in {"event_too_large", "invalid_payload_local"}
            and (_parse_payload(e.payload_json) is not None
                 and _local_invalid_code(
                     e.entity_type, _parse_payload(e.payload_json) or {}) is None)]
        requeued = 0
        for event in events:
            newer = _newer_outbox_events(db, event)
            if any(row.status == "acked" for row in newer):
                _discard_outbox_event(db, event)
                continue
            if any(row.status in {"pending", "pushing"}
                   and (row.attempts or row.shipping_counter is not None)
                   for row in newer):
                continue
            requeued += 1
            # Outcome rejected/dead noto: nuovo uuid/counter al claim,
            # mai replay dello stesso esito stabile.
            event.event_uuid = str(uuid.uuid4())
            # device_counter causale conservato: ordine entità stabile;
            # il ledger centrale usa shipping_counter riassegnato al claim.
            event.shipping_counter = None
            event.shipping_actor = None
            event.conflict_id = None
            event.attempts = 0
            event.status = "pending"
            event.next_attempt_at = None
            event.updated_at = datetime.now()
        db.commit()
    finally:
        db.info.pop("identity_sync_suppress", None)
    return {"requeued": requeued, **sync_diagnostics(db)["central_identity_sync"]}


def retry_dead_letters(db: Session) -> dict[str, Any]:
    with identity_write_lock(db, expire=True):
        return _retry_dead_letters_locked(db)


def _pull_diagnostics_block(db: Session) -> dict[str, Any]:
    """Blocco pull C3 per la diagnostica: import pigro (niente cicli)."""
    try:
        from .identity_pull import pull_diagnostics
        return pull_diagnostics(db)
    except Exception:  # noqa: BLE001 - diagnostica mai crasha su tabelle C3 assenti
        return {"cursor": 0, "inbox": {"applied": 0, "duplicate": 0,
                                        "skipped_own": 0, "conflict": 0},
                "uuid_map_entries": 0, "last_pull": None}


def _conflicts_diagnostics_block(db: Session) -> dict[str, Any]:
    """Blocco coda conflitti C4 per la diagnostica: import pigro."""
    try:
        from .identity_conflicts import conflicts_diagnostics
        return conflicts_diagnostics(db)
    except Exception:  # noqa: BLE001 - diagnostica mai crasha su tabelle C4 assenti
        return {"open": 0, "proposed": 0, "resolved": 0, "dismissed": 0,
                "by_type": {}, "last_fetch": None}


def _bootstrap_diagnostics_block(db: Session) -> dict[str, Any]:
    """Blocco bootstrap guidato C5 per la diagnostica: import pigro."""
    try:
        from .identity_bootstrap import bootstrap_diagnostics
        return bootstrap_diagnostics(db)
    except Exception:  # noqa: BLE001 - diagnostica mai crasha su tabelle C5 assenti
        return {"wizard_steps": ["inventory", "shadow_report",
                                  "primary_choice", "backup",
                                  "primary_load", "reconciliation"],
                "last_step": None, "primary_selected": False,
                "primary_choice_automatic": False,
                "backup": {"verified": False, "fresh": False, "at": None,
                           "bytes": None, "sha256": None},
                "load": {"status": "not_started", "total_events": 0,
                         "acked": 0, "pending": 0, "blocked": 0,
                         "conflict": 0, "dead_letter": 0,
                         "resumable": False, "resume_action": ""},
                "proposals": {"proposed": 0, "applied": 0,
                              "rejected": 0, "conflict": 0},
                "uuid_map_entries": 0,
                "gates": {"g2_primary_load": "future_gate",
                          "g3_shadow_other_pcs": "future_gate"}}


def _catalog_diagnostics_block(db: Session) -> dict[str, Any]:
    """Blocco catalogo online C7: default v1 per nome; lo switch a UUID
    avviene solo col setting 'uuid' (gate G5, approvazione Domenico)."""
    try:
        from .central_service import get_central_catalog_uuid_mode
        mode = get_central_catalog_uuid_mode(db)
    except Exception:  # noqa: BLE001 - diagnostica mai crasha
        mode = "name"
    return {"mode": mode, "default": "name",
            "gate_g5_approved": mode == "uuid",
            "active_catalog": "uuid-v2" if mode == "uuid" else "name-v1",
            "shadow_compare_available": True}


def sync_diagnostics(db: Session) -> dict[str, Any]:
    """Diagnostica Salute dati: sola lettura, nessun device creato."""
    mode = get_sync_mode(db)
    counts = {str(status): int(count) for status, count in db.execute(
        select(IdentityOutbox.status, func.count()).group_by(IdentityOutbox.status)).all()}
    def by_entity_for(status: str) -> dict[str, int]:
        out: dict[str, int] = {}
        for entity, count in db.execute(
                select(IdentityOutbox.entity_type, func.count())
                .where(IdentityOutbox.status == status)
                .group_by(IdentityOutbox.entity_type)).all():
            bucket = entity if entity in _KNOWN_ENTITY_TYPES else "unknown"
            out[bucket] = out.get(bucket, 0) + int(count or 0)
        return dict(sorted(out.items()))
    by_entity = by_entity_for("pending")
    suspended_by_entity = by_entity_for("suspended")
    pushing_by_entity = by_entity_for("pushing")
    conflict_by_entity = by_entity_for("conflict")
    dead_by_entity = by_entity_for("dead_letter")
    oldest = oldest_suspended = oldest_pushing = None
    invalid_timestamp = {"pending": 0, "pushing": 0, "suspended": 0}
    acked_conflicts = int(db.scalar(select(func.count()).select_from(IdentityOutbox).where(
        IdentityOutbox.status == "acked", IdentityOutbox.conflict_id.is_not(None))) or 0)
    # C6: conteggio delle asserzioni riga affidabili sincronizzabili
    # (match confirmed/auto_high su prodotto attivo/confermato con hash
    # fattura). La chiave JSON storica ``row_assertions_suspended_until_c6``
    # resta per compatibilità del contratto diagnostico, ma da C6 il
    # conteggio non indica più sospensioni: le asserzioni viaggiano in
    # outbox e il loro stato vive in ``outbox`` per entità.
    row_assertions_suspended = 0
    if mode == "on" and get_product_identity_mode(db) == "on":
        row_assertions_suspended = int(db.scalar(select(func.count()).select_from(InvoiceRowMatch)
            .join(Product, Product.id == InvoiceRowMatch.product_id)
            .join(InvoiceRow, InvoiceRow.id == InvoiceRowMatch.invoice_row_id)
            .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
            .where(InvoiceRowMatch.status.in_(("confirmed", "auto_high")),
                   Product.identity_state == "confirmed", Product.status == "active",
                   Invoice.hash_file.is_not(None))) or 0)
    # JSON legacy non risolto in tabella stabile: dichiarato, non syncato.
    legacy_unresolved: dict[str, int] = {}
    legacy_invalid: dict[str, int] = {}
    for key, model in (("product_configs", ProductConfig), ("product_tracking", ProductTracking)):
        raw_legacy = _setting(db, key)
        try:
            parsed_legacy = json.loads(raw_legacy or "{}")
        except ValueError:
            parsed_legacy = None
        if not isinstance(parsed_legacy, dict):
            legacy_unresolved[key] = 0
            legacy_invalid[key] = 1
            continue
        legacy_keys = {str(k) for k, v in parsed_legacy.items()
                       if isinstance(k, str) and isinstance(v, dict)}
        legacy_invalid[key] = len(parsed_legacy) - len(legacy_keys)
        stable_keys = {str(v) for v in db.scalars(select(model.source_name_legacy)) if v}
        legacy_unresolved[key] = len(legacy_keys - stable_keys)
    raw_groups = _setting(db, "product_groups")
    try:
        groups = json.loads(raw_groups or "[]")
    except ValueError:
        groups = None
    if not isinstance(groups, list):
        legacy_unresolved["product_groups"] = 0
        legacy_invalid["product_groups"] = 1
    else:
        valid_groups = [g for g in groups if isinstance(g, dict)]
        legacy_unresolved["product_groups"] = len(valid_groups)
        legacy_invalid["product_groups"] = len(groups) - len(valid_groups)
    device_mismatch = 0
    current_device = get_device_id(db)
    if current_device:
        device_mismatch = int(db.scalar(select(func.count()).select_from(IdentityOutbox).where(
            IdentityOutbox.device_id.is_not(None),
            IdentityOutbox.device_id != current_device,
            IdentityOutbox.status != "acked")) or 0)
    last_push = None
    raw = _setting(db, LAST_PUSH_KEY)
    parsed_push = _parse_payload(raw) if raw else None
    if parsed_push is not None:
        at = _sanitize_timestamp_value(parsed_push.get("at"))
        count_keys = ("accepted", "duplicate", "conflict", "rejected",
                      "conflict_opened")
        if at is not None and isinstance(parsed_push.get("ok"), bool):
            if "code" in parsed_push:
                # Forma trasporto: ok=false, codice, nessun conteggio.
                if parsed_push["ok"] is False and not any(
                        key in parsed_push for key in count_keys):
                    last_push = {"at": at, "ok": False,
                                 "code": _sanitize_error_code(parsed_push.get("code"))}
            elif all(key in parsed_push and _is_int(parsed_push[key])
                     and parsed_push[key] >= 0 for key in count_keys):
                candidate = {"at": at, "ok": parsed_push["ok"],
                             **{key: int(parsed_push[key]) for key in count_keys}}
                if candidate["conflict_opened"] <= candidate["accepted"] \
                        + candidate["duplicate"] + candidate["conflict"] \
                        and candidate["ok"] == (
                            candidate["conflict"] == 0
                            and candidate["rejected"] == 0
                            and candidate["conflict_opened"] == 0):
                    last_push = candidate
    last_shadow = _sanitize_last_shadow(_setting(db, LAST_SHADOW_KEY))
    errors: dict[str, int] = {}
    for code, count in db.execute(
            select(IdentityOutbox.last_error_code, func.count())
            .where(IdentityOutbox.status.in_(("conflict", "dead_letter", "suspended")))
            .group_by(IdentityOutbox.last_error_code)).all():
        bucket = _sanitize_error_code(code)
        errors[bucket] = errors.get(bucket, 0) + int(count or 0)
    errors = dict(sorted(errors.items()))
    primary = primary_status(db)
    diagnostic_states: dict[tuple[str, str], Any] = {}
    acked_state_incoherent = 0
    for entity_type, entity_uuid, status, central_revision, payload_hash, payload_json in db.execute(select(
            IdentitySyncEntityState.entity_type,
            IdentitySyncEntityState.entity_uuid, IdentitySyncEntityState.status,
            IdentitySyncEntityState.central_revision,
            IdentitySyncEntityState.payload_hash,
            IdentitySyncEntityState.payload_json),
            execution_options={"autoflush": False}).all():
        state = SimpleNamespace(
            entity_type=entity_type, entity_uuid=entity_uuid, status=status,
            central_revision=central_revision, payload_hash=payload_hash,
            payload_json=payload_json)
        # Base dichiarata: righe state grezze, prima del dedup preferito;
        # duplicato incoerente nascosto da coerente resta contato.
        if _acked_state_incoherent(state):
            acked_state_incoherent += 1
        key = _entity_key(entity_type, entity_uuid)
        diagnostic_states[key] = _prefer_state(
            diagnostic_states.get(key), state)
    # Decision ackata legacy senza payload snapshot: uuid/revision
    # bastano per missing-local; payload presente incoerente no.
    acked_decision_uuids = {
        _lower_uuid(state.entity_uuid)
        for state in diagnostic_states.values()
        if state.entity_type == "decision" and state.status == "acked"
        and _counter_ok(state.central_revision, 1, MAX_SAFE_INTEGER)
        and _valid_uuid(_lower_uuid(state.entity_uuid))
        and (not state.payload_json and not state.payload_hash
             or _coherent_acked_payload(state) is not None)}
    local_decision_uuids = {str(v).lower() for v in db.scalars(select(
        ProductMatchDecision.uuid).where(ProductMatchDecision.uuid.is_not(None)))}
    acked_decisions_missing_local = len(acked_decision_uuids - local_decision_uuids)
    # SQLite type affinity: valori testo possono vivere in colonne int.
    # Diagnostica mai crash: metriche shipping validate in Python.
    # Raw: ORM Integer può coercire/nascondere TEXT/REAL corrotti.
    from sqlalchemy import text as _sql_text
    class _Row:
        __slots__ = ("status", "shipping_counter", "attempts", "next_attempt_at",
                     "last_error_code", "created_at", "updated_at", "claimed_at")
        def __init__(self, values):
            (self.status, self.shipping_counter, self.attempts,
             self.next_attempt_at, self.last_error_code, self.created_at,
             self.updated_at, self.claimed_at) = values
    all_outbox_rows = [_Row(tuple(values)) for values in db.execute(_sql_text(
        "SELECT status, shipping_counter, attempts, next_attempt_at, "
        "last_error_code, created_at, updated_at, claimed_at "
        "FROM identity_outbox")).all()]
    def _diag_time(value: Any) -> datetime | None:
        parsed: datetime | None = None
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if parsed is None:
            return None
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        if parsed.year < 2000 or parsed > datetime.now(UTC).replace(tzinfo=None) \
                + timedelta(minutes=5):
            return None
        return parsed
    _oldest_values: dict[str, list[datetime]] = {
        "pending": [], "pushing": [], "suspended": []}
    for row in all_outbox_rows:
        if row.status not in _oldest_values:
            continue
        raw_value = (row.created_at if row.status == "pending"
                     else row.updated_at if row.status == "suspended"
                     else row.claimed_at if row.claimed_at is not None
                     else row.created_at)
        parsed_time = _diag_time(raw_value)
        if parsed_time is None:
            invalid_timestamp[row.status] += 1
        else:
            _oldest_values[row.status].append(parsed_time)
    oldest = min(_oldest_values["pending"], default=None)
    oldest_pushing = min(_oldest_values["pushing"], default=None)
    oldest_suspended = min(_oldest_values["suspended"], default=None)
    def valid_shipping(row) -> bool:
        return _counter_ok(row.shipping_counter, 1, MAX_SAFE_INTEGER)
    unknown_outcome = sum(1 for row in all_outbox_rows if valid_shipping(row)
                          and _counter_ok(row.attempts, 1, MAX_ATTEMPTS)
                          and row.status in {"pending", "pushing", "suspended"})
    assigned_rows = [row for row in all_outbox_rows if valid_shipping(row)
                     and row.status in {"pending", "pushing", "suspended"}]
    assigned_unresolved = len(assigned_rows)
    min_assigned = min((row.shipping_counter for row in assigned_rows),
                       default=None)
    invalid_shipping_counter = sum(
        1 for row in all_outbox_rows if row.status != "acked"
        and row.shipping_counter is not None and not valid_shipping(row))
    shipping_rows = assigned_rows
    shipping_counts: dict[int, int] = {}
    for row in shipping_rows:
        shipping_counts[row.shipping_counter] = \
            shipping_counts.get(row.shipping_counter, 0) + 1
    duplicate_shipping_counter = sum(
        count for count in shipping_counts.values() if count > 1)
    barrier_root_suspended = sum(
        1 for row in shipping_rows if row.status == "suspended")
    recoverable_rows = [row for row in all_outbox_rows
                        if row.status == "conflict"
                        and _is_recoverable_code(row.last_error_code)]
    recoverable_conflict = len(recoverable_rows)
    recoverable_cap = sum(1 for row in recoverable_rows
                          if _counter_ok(row.attempts, 8, MAX_ATTEMPTS))
    def _next_attempt(row) -> datetime | None:
        value = row.next_attempt_at
        if isinstance(value, datetime):
            return value.replace(tzinfo=None)
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(
                    value.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                return None
        return None
    recoverable_backoff = sum(
        1 for row in recoverable_rows
        if (_next_attempt(row) or datetime.min) > datetime.now())
    tombstone_missing = int(db.scalar(select(func.count()).select_from(IdentityOutbox).where(
        IdentityOutbox.status == "suspended",
        IdentityOutbox.last_error_code == "tombstone_payload_missing_local")) or 0)
    # Referente bloccato: prodotti distinti pending/suspended/pushing
    # provisional/legacy (o dipendenti config/tracking/relationship)
    # senza referente ackato coerente né pending syncabile coerente.
    # Actor/device/backoff non considerati nella basis dichiarata.
    referente_products = _acked_referente_products(db) | _pending_referente_products(db)
    local_products = {
        str(uuid_value).lower(): SimpleNamespace(
            uuid=uuid_value, status=status, identity_state=identity_state)
        for uuid_value, status, identity_state in db.execute(select(
            Product.uuid, Product.status, Product.identity_state),
            execution_options={"autoflush": False}).all() if uuid_value}
    acked_provisional_refs = set()
    acked_confirmed_refs = set()
    acked_terminal_refs = set()
    for state in [state for state in diagnostic_states.values()
                  if state.entity_type == "product"]:
        state_payload = _coherent_acked_payload(state)
        if not state_payload:
            continue
        ref = _lower_uuid(state.entity_uuid)
        if _enum_ok(state_payload.get("status"), {"archived", "merged"}):
            acked_terminal_refs.add(ref)
        elif state_payload.get("identity_state") == "confirmed":
            acked_confirmed_refs.add(ref)
        elif _enum_ok(state_payload.get("identity_state"), {"provisional", "legacy"}):
            acked_provisional_refs.add(ref)
    referente_blocked_products = set()
    # Colonne raw: timestamp corrotti in outbox non devono far crashare
    # il processor ORM DateTime durante la diagnostica.
    diagnostic_rows = []
    for values in db.execute(_sql_text(
            "SELECT entity_type, event_uuid, entity_uuid, device_id, "
            "payload_json, payload_hash, device_counter, base_revision, "
            "attempts, shipping_counter, change_type, status, "
            "last_error_code FROM identity_outbox")).all():
        row = SimpleNamespace(
            entity_type=values[0], event_uuid=values[1],
            entity_uuid=values[2], device_id=values[3],
            payload_json=values[4], payload_hash=values[5],
            device_counter=values[6], base_revision=values[7],
            attempts=values[8], shipping_counter=values[9],
            change_type=values[10], status=values[11],
            last_error_code=values[12])
        row.payload = _parse_payload(row.payload_json)
        row.invalid = bool(
            row.payload is None
            or not _enum_ok(row.entity_type, _KNOWN_ENTITY_TYPES)
            or _canonical_uuid(row.event_uuid) is None
            or _canonical_uuid(row.entity_uuid) is None
            or (row.device_id is not None
                and _canonical_uuid(row.device_id) is None)
            or row.payload_hash != _payload_hash(row.payload)
            or not _counter_ok(row.device_counter, 1, MAX_SAFE_INTEGER)
            or not _counter_ok(row.base_revision, 0, MAX_SAFE_INTEGER)
            or not _counter_ok(row.attempts, 0, MAX_ATTEMPTS)
            or (row.shipping_counter is not None
                and not _counter_ok(row.shipping_counter, 1,
                                    MAX_SAFE_INTEGER))
            or row.change_type != _change_type(row.entity_type, row.payload)
            or _local_invalid_code(row.entity_type, row.payload) is not None)
        if not row.invalid:
            try:
                row.invalid = _entity_uuid(
                    row.entity_type, row.payload) != row.entity_uuid
            except Exception:  # noqa: BLE001 - payload incompleto dichiarato
                row.invalid = True
        diagnostic_rows.append(row)
    diagnostic_by_entity: dict[tuple[str, str], list[Any]] = {}
    for row in diagnostic_rows:
        diagnostic_by_entity.setdefault(
            _entity_key(row.entity_type, row.entity_uuid), []).append(row)

    def earlier_permanent_blocker(row: Any) -> bool:
        """Earlier dead/suspended/invalido stessa entità: blocker vero,
        il dipendente successivo non è referente-blocked (over-taint)."""
        for earlier in diagnostic_by_entity.get(
                _entity_key(row.entity_type, row.entity_uuid), []):
            if earlier is row or earlier.status == "acked" \
                    or not _is_earlier(earlier, row):
                continue
            if earlier.invalid or earlier.status in {
                    "dead_letter", "suspended"} or (
                    earlier.status == "conflict"
                    and not _is_recoverable_code(earlier.last_error_code)) \
                    or earlier.status not in {
                        "pending", "pushing", "conflict"}:
                return True
        return False

    for row in diagnostic_rows:
        if row.status not in {"pending", "suspended", "pushing"} \
                or row.invalid or earlier_permanent_blocker(row):
            continue
        entity_type, entity_uuid, payload = (
            row.entity_type, row.entity_uuid, row.payload)
        if _is_tombstone_payload(entity_type, payload):
            continue
        refs: set[str] = set()
        if entity_type == "product" and _enum_ok(payload.get("identity_state"), {"provisional", "legacy"}) \
                and payload.get("status") not in {"archived", "merged"}:
            refs.add(_lower_uuid(entity_uuid))
        elif entity_type in {"config", "tracking"}:
            refs.add(_lower_uuid(payload.get("product_uuid")))
        elif entity_type == "relationship":
            refs.update(_lower_uuid(payload.get(field)) for field in
                        ("source_uuid", "target_uuid"))
        for ref in refs:
            if not _valid_uuid(ref):
                continue
            # Dipendente di prodotto già ackato confirmed/terminale:
            # referente non richiesto anche se locale provisional/assente.
            if entity_type != "product" and (
                    ref in acked_confirmed_refs
                    or ref in acked_terminal_refs):
                continue
            product = local_products.get(ref)
            if entity_type != "product" and product is not None \
                    and product.status in {"archived", "merged"}:
                continue
            if product is not None and product.identity_state == "confirmed" \
                    and ref not in acked_provisional_refs:
                continue
            if ref not in referente_products:
                referente_blocked_products.add(ref)
    referente_blocked = len(referente_blocked_products)
    invalid_payload_events = sum(1 for row in diagnostic_rows if row.invalid)
    unknown_status = sum(
        count for status, count in counts.items()
        if status not in _KNOWN_OUTBOX_STATUSES)
    return {
        "central_identity_sync": {
            "mode": mode,
            "sync_mode_invalid": sync_mode_invalid(db),
            "counter_setting_invalid": any(
                (_setting(db, key) or "")
                and not ((_setting(db, key) or "").isdigit()
                         and int(_setting(db, key) or "0") <= MAX_SAFE_INTEGER)
                for key in (DEVICE_COUNTER_KEY, SHIPPING_COUNTER_KEY)),
            "contract_version": CONTRACT,
            "device_id": primary["device_id"],
            "device_name": (_clean_diagnostic_text(get_device_name(db))
                            if primary["device_id"] else None),
            "primary_confirmed": primary["primary_confirmed"],
            "primary_locally_confirmed": primary["primary_confirmed"],
            "central_primary_verified": primary["central_primary_verified"],
            "central_primary_verified_at": primary["central_primary_verified_at"],
            "device_mismatch_events": device_mismatch,
            "device_secret_configured": bool(get_device_secret(db)),
            "device_identity_model": "owner_actor_plus_device_secret",
            "acked_decisions_missing_local": acked_decisions_missing_local,
            "legacy_unresolved": legacy_unresolved,
            "legacy_invalid": legacy_invalid,
            "central_primary_verified_mismatch": primary.get(
                "central_primary_verified_mismatch", False),
            "legacy_unresolved_basis": {
                "product_configs": "chiavi JSON legacy senza riga stabile",
                "product_tracking": "chiavi JSON legacy senza riga stabile",
                "product_groups": "gruppi legacy totali dichiarati, base diversa",
            },
            "row_assertions_basis": (
                "asserzioni riga affidabili sincronizzabili C6 (match "
                "confirmed/auto_high su prodotto attivo/confermato), "
                "conteggiate solo con sync on e identità prodotti on"
                if mode == "on" and get_product_identity_mode(db) == "on"
                else "non conteggiate: sync o identità prodotti non on"),
            "device_mismatch_basis": "eventi non ackati di altro device; ackati esclusi",
            "primary_device_id": primary["primary_device_id"],
            "activation_blocked": mode == "on" and not primary["primary_confirmed"],
            "preparatory_until": primary["preparatory_until"],
            "economic_effect": "none" if mode != "on" else "push_pull_conflicts_c4",
            "outbox": {
                "pending": counts.get("pending", 0),
                "pushing": counts.get("pushing", 0),
                "suspended": counts.get("suspended", 0),
                "acked": counts.get("acked", 0),
                "acked_with_conflict": acked_conflicts,
                "acked_state_incoherent": acked_state_incoherent,
                "acked_state_incoherent_basis": (
                    "righe state grezze incoerenti prima del dedup per entità; "
                    "status/revision/payload ack-like non coerenti"),
                "conflict": counts.get("conflict", 0),
                "dead_letter": counts.get("dead_letter", 0),
                "pending_by_entity": by_entity,
                "pushing_by_entity": pushing_by_entity,
                "suspended_by_entity": suspended_by_entity,
                "conflict_by_entity": conflict_by_entity,
                "dead_letter_by_entity": dead_by_entity,
                "unknown_outcome_assigned": unknown_outcome,
                "assigned_unresolved": assigned_unresolved,
                "min_assigned_shipping_counter": int(min_assigned) if min_assigned else None,
                "invalid_shipping_counter_events": invalid_shipping_counter,
                "duplicate_shipping_counter_events": duplicate_shipping_counter,
                "barrier_root_suspended": barrier_root_suspended,
                "recoverable_conflict": recoverable_conflict,
                "recoverable_cap": recoverable_cap,
                "recoverable_backoff": recoverable_backoff,
                "tombstone_payload_missing": tombstone_missing,
                "referente_blocked": referente_blocked,
                "referente_blocked_distinct_products": referente_blocked,
                "referente_blocked_basis": (
                    "alias non additivo; prodotti distinti pending/suspended/pushing "
                    "o dipendenti config/tracking/relationship senza referente "
                    "ackato coerente né pending earliest-closure eleggibile; "
                    "tombstone/invalidi esclusi; "
                    "earlier permanente non contato; "
                    "actor/device/backoff e cap candidati push/shadow "
                    "(24/12 per tipo) non considerati"),
                "invalid_payload_events": invalid_payload_events,
                "invalid_payload_events_basis": (
                    "eventi outbox con payload non-dict/invalido, entity/event/device "
                    "UUID non canonici lowercase o entity_uuid incoerente col payload"),
                "unknown_status": unknown_status,
                "oldest_pending_at": _timestamp(oldest),
                "oldest_pushing_at": _timestamp(oldest_pushing),
                "oldest_suspended_at": _timestamp(oldest_suspended),
                "pending_invalid_timestamp_events": invalid_timestamp["pending"],
                "pushing_invalid_timestamp_events": invalid_timestamp["pushing"],
                "suspended_invalid_timestamp_events": invalid_timestamp["suspended"],
                "error_codes": errors,
            },
            "row_assertions_suspended_until_c6": row_assertions_suspended,
            "last_push": last_push,
            "last_shadow": last_shadow,
            "pull_applied": True,
            "pull": _pull_diagnostics_block(db),
            "conflicts": _conflicts_diagnostics_block(db),
            "bootstrap": _bootstrap_diagnostics_block(db),
            "catalog": _catalog_diagnostics_block(db),
            "note": ("Off: legacy, nessuna cattura/invio. Shadow: dry-run senza "
                     "scritture centrali/outbox (solo riepiloghi diagnostici locali). "
                     "On: PC primario confermato per push; pull C3 applica i "
                     "change centrali con cursore e inbox, conflitti fail-closed; "
                     "da C4 i conflitti si risolvono solo da decisione umana "
                     "con anteprima (coda conflitti), fusione assistita e undo "
                     "consapevole; bootstrap guidato C5 con inventario, "
                     "backup verificato, caricamento riprendibile e mappe "
                     "UUID approvate da una persona (gate G2/G3 futuri); "
                     "asserzioni riga C6."),
        }
    }
