// Stato sincronizzazione centrale identità C2 (Salute dati), shape reale
// backend sync_diagnostics()["central_identity_sync"]: campi obbligatori,
// validator fail-closed anche su chiavi extra sconosciute.
export type IdentitySyncLastShadow = {
  at: string;
  ok: boolean;
  blocked: boolean;
  incomplete: boolean;
  dry_run: boolean;
  persisted: boolean;
  mode: string;
  error_code: string | null;
  events: number;
  events_checked: number;
  batches: number;
  batches_completed: number;
  accepted: number;
  duplicate: number;
  conflict: number;
  conflict_opened: number;
  rejected: number;
  skipped_limit: number;
  skipped_suspended: number;
  skipped_dependency: number;
  skipped_actor_mismatch: number;
  skipped_acked_identical: number;
  codes: Record<string, number>;
} | null;

export type IdentitySyncStatus = {
  mode: string;
  sync_mode_invalid: boolean;
  counter_setting_invalid: boolean;
  contract_version: string;
  device_id: string | null;
  device_name: string | null;
  primary_confirmed: boolean;
  primary_locally_confirmed: boolean;
  central_primary_verified: boolean;
  central_primary_verified_at: string | null;
  central_primary_verified_mismatch: boolean;
  primary_device_id: string | null;
  device_mismatch_events: number;
  device_secret_configured: boolean;
  device_identity_model: string;
  acked_decisions_missing_local: number;
  legacy_unresolved: Record<string, number>;
  legacy_invalid: Record<string, number>;
  legacy_unresolved_basis: Record<string, string>;
  row_assertions_basis: string;
  device_mismatch_basis: string;
  activation_blocked: boolean;
  preparatory_until: string;
  row_assertions_suspended_until_c6: number;
  economic_effect: string;
  outbox: {
    pending: number; pushing: number; suspended: number; acked: number;
    acked_with_conflict: number; acked_state_incoherent: number;
    acked_state_incoherent_basis: string;
    conflict: number; dead_letter: number;
    pending_by_entity: Record<string, number>;
    pushing_by_entity: Record<string, number>;
    suspended_by_entity: Record<string, number>;
    conflict_by_entity: Record<string, number>;
    dead_letter_by_entity: Record<string, number>;
    unknown_outcome_assigned: number;
    assigned_unresolved: number;
    min_assigned_shipping_counter: number | null;
    invalid_shipping_counter_events: number;
    duplicate_shipping_counter_events: number;
    barrier_root_suspended: number;
    recoverable_conflict: number;
    recoverable_cap: number;
    recoverable_backoff: number;
    tombstone_payload_missing: number;
    referente_blocked: number;
    referente_blocked_distinct_products: number;
    referente_blocked_basis: string;
    invalid_payload_events: number;
    invalid_payload_events_basis: string;
    unknown_status: number;
    oldest_pending_at: string | null;
    oldest_pushing_at: string | null;
    oldest_suspended_at: string | null;
    pending_invalid_timestamp_events: number;
    pushing_invalid_timestamp_events: number;
    suspended_invalid_timestamp_events: number;
    error_codes: Record<string, number>;
  };
  last_push: { at: string; ok: boolean; code?: string; accepted?: number;
    duplicate?: number; conflict?: number; rejected?: number;
    conflict_opened?: number } | null;
  last_shadow: IdentitySyncLastShadow;
  pull_applied: boolean;
  pull: {
    cursor: number;
    inbox: { applied: number; duplicate: number; skipped_own: number; conflict: number };
    uuid_map_entries: number;
    last_pull: Record<string, unknown> | null;
  };
  conflicts: {
    open: number; proposed: number; resolved: number; dismissed: number;
    by_type: Record<string, number>;
    last_fetch: Record<string, unknown> | null;
  };
  bootstrap: {
    wizard_steps: string[];
    last_step: Record<string, unknown> | null;
    primary_selected: boolean;
    primary_choice_automatic: boolean;
    backup: { verified: boolean; fresh: boolean; at: string | null;
      bytes: number | null; sha256: string | null };
    load: { status: string; total_events: number; acked: number;
      pending: number; blocked: number; conflict: number;
      dead_letter: number; resumable: boolean; resume_action: string };
    proposals: { proposed: number; applied: number; rejected: number;
      conflict: number };
    uuid_map_entries: number;
    pc_role: { role: string | null; designated: boolean;
      import_allowed: boolean; consultation_only: boolean;
      import_authority: string; import_format: string };
    gates: { g2_primary_load: string; g3_shadow_other_pcs: string };
  };
  catalog: {
    mode: string;
    default: string;
    gate_g5_approved: boolean;
    active_catalog: string;
    shadow_compare_available: boolean;
  };
  note: string;
};

const plain = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value) &&
  (Object.getPrototypeOf(value) === Object.prototype ||
   Object.getPrototypeOf(value) === null);

const count = (value: unknown): number | null =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : null;

const countMap = (value: unknown, positive = false): boolean => plain(value) &&
  Object.keys(value).length <= 512 &&
  Object.values(value).every((v) => count(v) !== null && (!positive || (v as number) > 0));

const ENTITY_KEYS = new Set(["product", "alias", "relationship", "decision", "config", "tracking", "row_assertion", "unknown"]);
const LEGACY_KEYS = new Set(["product_configs", "product_tracking", "product_groups"]);

// Codici sanitizzati backend: vocabolario locale/gateway noto + bucket unknown.
// Un codice arbitrario (o con conteggio 0) rende la shape incoerente.
const EXPECTED_SUSPENDED_CODES = new Set([
  "decision_suspended_until_c4", "merge_suspended_until_c4",
  "decision_effect_suspended_until_c4", "row_assertion_suspended_until_c6",
  "alias_terminal_resurrection_suspended_until_c4",
  "product_unarchive_suspended_until_c4", "product_unmerge_suspended_until_c4",
  "relationship_terminal_resurrection_suspended_until_c4",
  // Varianti sticky C4 senza suffisso (shape backend in parallelo).
  "product_unmerge", "product_unarchive", "alias_terminal_resurrection",
  "relationship_terminal_resurrection",
]);
const KNOWN_CODES = new Set([
  ...EXPECTED_SUSPENDED_CODES,
  "unknown", "unknown_error", "unknown_error_code", "sanitized_unknown",
  "other", "other_error_code",
  "invalid_payload_local", "dependency_missing_local", "dependency_missing_central",
  "tombstone_payload_missing_local", "device_mismatch_local", "provenance_missing_local",
  "referenced_product_missing", "referenced_product_not_confirmed",
  "product_reference_missing", "product_reference_provenance_unverified",
  "decision_reference_missing", "alias_reference_missing",
  "relationship_reference_missing", "config_reference_missing",
  "tracking_reference_missing", "base_revision_divergent", "base_revision_unknown",
  "gateway_unavailable", "gateway_internal_error", "gateway_batch_invalid",
  "identity_rate_limited", "auth_rate_limited", "temporarily_unavailable",
  "identity_sync_disabled", "identity_sync_not_implemented", "contract_unsupported",
  "device_not_registered", "device_revoked", "device_owner_mismatch",
  "device_secret_missing_local", "device_secret_required", "device_secret_mismatch",
  "primary_confirmation_required", "primary_device_required",
  "primary_device_mismatch", "primary_claim_denied", "mode_changed",
  "mode_or_primary_changed", "push_claim_expired", "push_deadline_exceeded", "event_too_large",
  "batch_too_large", "body_too_large", "payload_too_deep", "payload_not_object",
  "accepted", "duplicate", "valid_dry_run", "events_rejected", "device_registered",
  "accepted_existing_content", "accepted_duplicate_candidate", "duplicate_event",
  "duplicate_content", "duplicate_decision", "duplicate_alias_semantic",
  "duplicate_relationship_semantic", "duplicate_product_candidate",
  "duplicate_row_assertion", "duplicate_idempotency_key", "db_unique_conflict",
  "conflict_not_open", "conflict_open_race", "human_review",
  "identity_push_response_invalid", "identity_push_response_not_persisted",
  "identity_push_ack_incoherent", "identity_push_code_incoherent",
  "identity_push_conflict_incoherent", "identity_push_counts_incoherent",
  "identity_push_extra_incoherent", "identity_push_rejected_incoherent",
  "identity_push_results_incoherent", "shadow_device_not_registered_locally",
  "device_identity_unbound_requires_manual_claim",
  "archive_vs_confirm", "terminal_without_base", "db_unique", "db_constraint",
  "identity_state_upgrade_without_decision", "shadow_summary_incoherent",
  "shadow_envelopes_failed", "barrier_root_suspended",
  "barrier_root_actor_mismatch", "barrier_root_invalid",
  "barrier_root_backoff", "barrier_root_dependency", "barrier_root_limit",
  "duplicate_without_revision", "central_seed_incoherent",
  "alias_terminal_orphans_provisional", "decision_alias_incoherent",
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
  "decision_summary_conflict_mismatch",
  "decision_summary_invalid",
  "decision_suspended_until_c4",
  "decision_undo_of_uuid_invalid",
  "decision_undo_target_required",
  "decision_undo_target_unexpected",
  "decision_uuid_invalid",
  "decision_uuid_payload_mismatch",
  "decision_variant_target_invalid",
  "decision_vs_decision",
  "dependency_missing_central",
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
  "product_brand_invalid",
  "product_category_invalid",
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
  "decision_summary_alias_uuid_mismatch",
  "decision_summary_product_uuid_mismatch",
  "decision_summary_related_product_uuid_mismatch",
  "product_base_unit_invalid",
  "product_content_unit_invalid",
  "product_sale_unit_invalid",
  "events_conflict",
  "push_applied",
  "primary_revoke_requires_transfer_or_confirm",
  "primary_transferred",
  "confirm_primary_transfer_required",
  "confirm_revoke_required",
  "device_operation_failed",
  "identity_mode_off",
  "invalid_sync_mode",
]);
const knownCode = (value: unknown): value is string =>
  typeof value === "string" &&
  (   /^db_unique(_conflict)?$/.test(value) ||
   /^db_constraint(:(22001|22003|22007|22008|22P02|23502|23503|23511|23514|23P01))?$/.test(value) ||
   /^gateway_http_(400|401|403|404|405|408|409|410|413|415|422|425|429|500|502|503|504)$/.test(value) ||
   (/^[a-z][a-z0-9_:-]{1,119}$/.test(value) && KNOWN_CODES.has(value)));
const safeMachineCode = (value: unknown): value is string =>
  typeof value === "string" && /^[a-z0-9_:-]{1,120}$/.test(value);
const safeCode = (value: unknown, fallback: string): string =>
  typeof value === "string" && /^[a-z0-9_:-]{1,120}$/.test(value) ? value : fallback;

const CLOCK_SKEW_MS = 5 * 60 * 1000;
const dateMs = (value: unknown): number | null => {
  if (typeof value !== "string" || value.length > 40) return null;
  const m = /^(20\d{2})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$/.exec(value);
  if (!m) return null;
  const [y, mo, d, h, mi, sec] = m.slice(1, 7).map((x) => Number(x ?? 0));
  const dt = new Date(Date.UTC(y, mo - 1, d));
  if (dt.getUTCFullYear() !== y || dt.getUTCMonth() !== mo - 1 ||
      dt.getUTCDate() !== d || h > 23 || mi > 59 || sec > 59) return null;
  if (m[8] !== "Z") {
    const [oh, om] = m[8].slice(1).split(":").map(Number);
    if (oh > 14 || om > 59 || (oh === 14 && om !== 0)) return null;
  }
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? null : ms;
};
// Data presente e non futura (oltre skew): oldest/last_* futuri sono incoerenti.
const validPastDate = (value: unknown): boolean => {
  const ms = dateMs(value);
  return ms !== null && ms <= Date.now() + CLOCK_SKEW_MS;
};
const validUuidOrNull = (v: unknown): boolean =>
  v === null || (typeof v === "string" &&
    /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(v) &&
    !/^0{8}-0{4}-0{4}-0{4}-0{12}$/.test(v));
const mapSum = (v: Record<string, number> | undefined): number =>
  Object.values(v || {}).reduce((a, b) => a + b, 0);
const boundedText = (value: unknown, max: number): boolean =>
  typeof value === "string" && value.trim().length > 0 &&
  [...value].length <= max &&
  !/[\p{Cc}\p{Cf}\u007f-\u009f\ud800-\udfff]/u.test(value) &&
  !/[^\S ]/u.test(value) && !/^[=+\-@|%]/.test(value.trim());

export function identitySyncDateLabel(value?: string | null): string | null {
  if (!value || !validPastDate(value)) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date.toLocaleString("it-IT");
}

export function identitySyncInvalidPayloadEvents(
  status?: IdentitySyncStatus | null): number | null {
  const value = status?.outbox?.invalid_payload_events;
  return value === undefined ? null : count(value);
}

export function identitySyncReferenteDistinct(
  status?: IdentitySyncStatus | null): number | null {
  const value = status?.outbox?.referente_blocked_distinct_products;
  return value === undefined ? null : count(value);
}

export function identitySyncReferenteBasis(
  status?: IdentitySyncStatus | null): string | null {
  const value = status?.outbox?.referente_blocked_basis;
  return boundedText(value, 400) ? value as string : null;
}

// Esito last_shadow: completato con conflitti/rifiuti non è parziale.
export function identitySyncLastShadowLabel(
  shadow?: IdentitySyncLastShadow): string {
  if (!shadow) return "Mai rilevato";
  if (shadow.blocked) {
    return `bloccato${shadow.error_code ? ` (${shadow.error_code})` : ""}`;
  }
  if (shadow.incomplete) return "parziale/incompleto";
  // conflict_opened è sottoinsieme di accepted+duplicate+conflict:
  // non sommarlo ai conflitti (doppio conteggio).
  const conflicts = (shadow.conflict ?? 0) + (shadow.conflict_opened ?? 0) > 0
    ? 1 : 0;
  if (conflicts > 0 && (shadow.rejected ?? 0) > 0) {
    return "completato con conflitti e rifiuti";
  }
  if (conflicts > 0) return "completato con conflitti";
  if ((shadow.rejected ?? 0) > 0) return "completato con rifiuti";
  return "completato";
}

// Export coerente con pannello: stale o shape sync invalida lo bloccano.
export function identitySyncExportReason(
  status?: IdentitySyncStatus | null, stale = false): string {
  if (stale) {
    return "Export bloccato: stato sync potenzialmente stale dopo errore o " +
      "risposta incoerente; aggiorna e verifica prima di esportare.";
  }
  if (!identitySyncValid(status)) {
    return "Export bloccato: stato sync non dichiarato o incoerente; " +
      "aggiorna e verifica prima di esportare.";
  }
  return "";
}

const STATUS_KEYS = new Set([
  "mode", "sync_mode_invalid", "counter_setting_invalid", "contract_version", "device_id", "device_name",
  "primary_confirmed", "primary_locally_confirmed", "central_primary_verified",
  "central_primary_verified_at", "central_primary_verified_mismatch",
  "primary_device_id", "device_mismatch_events", "device_secret_configured",
  "device_identity_model", "acked_decisions_missing_local", "legacy_unresolved",
  "legacy_invalid", "legacy_unresolved_basis", "row_assertions_basis",
  "device_mismatch_basis", "activation_blocked", "preparatory_until",
  "row_assertions_suspended_until_c6", "economic_effect", "outbox", "last_push",
  "last_shadow", "pull_applied", "pull", "conflicts", "bootstrap", "catalog", "note",
]);
const OUTBOX_KEYS = new Set([
  "pending", "pushing", "suspended", "acked", "acked_with_conflict",
  "acked_state_incoherent", "acked_state_incoherent_basis", "conflict",
  "dead_letter", "pending_by_entity", "pushing_by_entity", "suspended_by_entity",
  "conflict_by_entity", "dead_letter_by_entity", "unknown_outcome_assigned",
  "assigned_unresolved", "min_assigned_shipping_counter",
  "invalid_shipping_counter_events", "duplicate_shipping_counter_events",
  "barrier_root_suspended", "recoverable_conflict", "recoverable_cap",
  "recoverable_backoff", "tombstone_payload_missing", "referente_blocked",
  "referente_blocked_distinct_products", "referente_blocked_basis",
  "invalid_payload_events", "invalid_payload_events_basis", "unknown_status",
  "oldest_pending_at", "oldest_pushing_at", "oldest_suspended_at",
  "pending_invalid_timestamp_events", "pushing_invalid_timestamp_events",
  "suspended_invalid_timestamp_events", "error_codes",
]);
const exactKeys = (value: Record<string, unknown>, keys: Set<string>): boolean =>
  Object.keys(value).length === keys.size &&
  Object.keys(value).every((k) => keys.has(k));

const diagnosticCountsValid = (status: IdentitySyncStatus): boolean => {
  const o = status.outbox;
  // State ackati incoerenti: conteggio state, non sottoinsieme outbox
  // (uno state può esistere senza evento outbox corrente).
  if (count(o.acked_state_incoherent) === null ||
      !boundedText(o.acked_state_incoherent_basis, 300)) return false;
  if (count(o.invalid_payload_events) === null ||
      !boundedText(o.invalid_payload_events_basis, 300) ||
      count(o.referente_blocked_distinct_products) === null ||
      !boundedText(o.referente_blocked_basis, 400)) return false;
  // Payload invalidi locali: conteggiati in tutti gli status outbox.
  const totalOutbox = [o.pending, o.pushing, o.suspended, o.acked, o.conflict,
    o.dead_letter, o.unknown_status].reduce<number>((sum, v) => sum + (count(v) ?? 0), 0);
  if (o.invalid_payload_events > totalOutbox) return false;
  // referente_blocked è già il conteggio prodotti distinti (basis backend:
  // pending/suspended/pushing, dipendenti config/tracking/relationship).
  if (o.referente_blocked_distinct_products !== o.referente_blocked) return false;
  const referenteMax = [o.pending_by_entity, o.pushing_by_entity,
    o.suspended_by_entity].reduce((sum, byEntity) => sum +
      (byEntity?.product ?? 0) + (byEntity?.config ?? 0) +
      (byEntity?.tracking ?? 0) + 2 * (byEntity?.relationship ?? 0), 0);
  if (o.referente_blocked > referenteMax) return false;
  // Counter duplicati: somma dei gruppi con stesso counter >0 tra
  // pending/pushing/suspended; mai 1, mai oltre quel sottoinsieme.
  if (count(o.duplicate_shipping_counter_events) === null ||
      o.duplicate_shipping_counter_events === 1 ||
      o.duplicate_shipping_counter_events > o.pending + o.pushing + o.suspended) {
    return false;
  }
  // Counter invalidi (<=0, non ackati): sottoinsieme non-ackati e dei
  // payload invalidi dichiarati.
  const nonAcked = o.pending + o.pushing + o.suspended + o.conflict +
    o.dead_letter + o.unknown_status;
  if (count(o.invalid_shipping_counter_events) === null ||
      o.invalid_shipping_counter_events > nonAcked ||
      o.invalid_shipping_counter_events > o.invalid_payload_events) return false;
  // Radici barriera: sospesi con counter assegnato, sottoinsieme suspended.
  if (count(o.barrier_root_suspended) === null ||
      o.barrier_root_suspended > o.suspended) return false;
  // Cap/backoff: sottoinsiemi (sovrapponibili) dei conflitti recuperabili.
  if (count(o.recoverable_cap) === null || count(o.recoverable_backoff) === null ||
      o.recoverable_cap > o.recoverable_conflict ||
      o.recoverable_backoff > o.recoverable_conflict) return false;
  return true;
};

const LAST_SHADOW_KEYS = new Set([
  "at", "ok", "blocked", "incomplete", "mode", "dry_run", "persisted",
  "error_code", "events", "events_checked", "batches", "batches_completed",
  "accepted", "duplicate", "conflict", "conflict_opened", "rejected",
  "skipped_limit", "skipped_suspended", "skipped_dependency",
  "skipped_actor_mismatch", "skipped_acked_identical", "codes",
]);
const lastShadowValid = (value: unknown): boolean => {
  if (value === null) return true;
  if (!plain(value) || !exactKeys(value, LAST_SHADOW_KEYS)) return false;
  const s = value as Record<string, unknown>;
  if (!validPastDate(s.at)) return false;
  if (["ok", "blocked", "incomplete"].some((k) => typeof s[k] !== "boolean") ||
      s.mode !== "shadow" || s.dry_run !== true || s.persisted !== false) return false;
  if (s.error_code !== null && !knownCode(s.error_code)) return false;
  // Bloccato implica error_code e incomplete (derivato backend).
  if (s.blocked === true && (!knownCode(s.error_code) || s.incomplete !== true)) {
    return false;
  }
  if (s.error_code !== null && s.blocked !== true) return false;
  const numeric = ["events", "events_checked", "batches", "batches_completed",
    "accepted", "duplicate", "conflict", "conflict_opened", "rejected",
    "skipped_limit", "skipped_suspended", "skipped_dependency",
    "skipped_actor_mismatch", "skipped_acked_identical"];
  if (numeric.some((k) => count(s[k]) === null)) return false;
  const n = (k: string) => s[k] as number;
  const outcomes = n("accepted") + n("duplicate") + n("conflict") + n("rejected");
  if (!countMap(s.codes, true) ||
      Object.keys(s.codes as object).some((k) => !knownCode(k)) ||
      ("forbidden_field" in (s.codes as object) &&
       Object.keys(s.codes as object).some((k) =>
         k.startsWith("forbidden_field:"))) ||
      mapSum(s.codes as Record<string, number>) !== outcomes) return false;
  const codes = s.codes as Record<string, number>;
  const acceptedCodes = ["accepted", "valid_dry_run",
    "accepted_existing_content", "accepted_duplicate_candidate"]
    .reduce((sum, k) => sum + (codes[k] ?? 0), 0);
  const duplicateCodes = ["duplicate", "duplicate_event", "duplicate_content",
    "duplicate_decision", "duplicate_row_assertion", "duplicate_idempotency_key"]
    .reduce((sum, k) => sum + (codes[k] ?? 0), 0);
  const conflictCodes = Object.entries(codes)
    .filter(([code]) => /_(divergent|missing|incoherent|semantic)$/.test(code) ||
      ["duplicate_product_candidate", "supplier_key_weak",
       "identity_state_downgrade"].includes(code))
    .reduce((sum, [, value]) => sum + value, 0);
  if (acceptedCodes !== n("accepted") || duplicateCodes !== n("duplicate") ||
      conflictCodes > n("conflict") + n("rejected")) return false;
  // skipped_* snapshot esclusi non sono sottoinsieme di events;
  // solo skipped_limit è candidato non controllato.
  if (n("events_checked") > n("events") ||
      n("skipped_limit") > n("events") - n("events_checked") ||
      n("batches_completed") > n("batches") || n("batches") > 100 || n("batches_completed") > 100 || n("events") > 1_000_000 || n("events_checked") > 20_000 ||
      (n("events") === 0 && (n("batches") !== 0 || n("batches_completed") !== 0)) ||
      (n("events") > 0 && n("batches") === 0) ||
      (n("events_checked") > 0 && n("batches_completed") === 0) ||
      (n("batches_completed") > 0 && n("events_checked") === 0) ||
      outcomes !== n("events_checked") ||
      n("conflict_opened") > n("accepted") + n("duplicate") + n("conflict")) return false;
  const incompleteExpected = Boolean(s.blocked || n("skipped_limit") > 0 ||
    n("events_checked") < n("events") || n("batches_completed") < n("batches"));
  if (s.incomplete !== incompleteExpected) return false;
  if (s.ok !== (!s.blocked && !s.incomplete && !n("conflict") &&
      !n("rejected") && !n("conflict_opened"))) return false;
  return true;
};

export type IdentityConflictItem = {
  id: number;
  conflict_key: string;
  source: string;
  central_conflict_id: number | null;
  conflict_type: string;
  entity_type: string;
  entity_key: string;
  entity_uuid: string | null;
  incumbent: unknown;
  challenger: unknown;
  status: string;
  resolution: string | null;
  resolution_decision_uuid: string | null;
  proposal: unknown;
  resolutions_available: string[];
  created_at: string | null;
  resolved_at: string | null;
  resolved_by: string | null;
};

const CONFLICT_RESOLUTIONS = new Set([
  "keep_central", "keep_local", "merge_products", "mark_different",
  "archive_product", "unarchive_product", "undo_decision", "dismiss",
]);

export type IdentityConflictResolutionChoices = {
  survivor_uuid?: string;
  decision_uuid?: string;
  product_uuid?: string;
  confirm_conscious?: boolean;
};

// Parametri di risoluzione C4 che il backend si aspetta nel corpo di
// preview/resolve (router product_identity_eye): la preview lega il token
// anche a questi valori, quindi pannello, anteprima e conferma devono
// costruire il corpo con la stessa funzione.
export type IdentityConflictResolutionParams = IdentityConflictResolutionChoices;

const CONFLICT_UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;
const NIL_UUID = "00000000-0000-0000-0000-000000000000";
const validConflictUuid = (value: unknown): value is string =>
  typeof value === "string" && CONFLICT_UUID_RE.test(value) &&
  value.toLowerCase() !== NIL_UUID;

const pushUuid = (out: string[], seen: Set<string>, value: unknown) => {
  if (!validConflictUuid(value)) return;
  const uuid = value.toLowerCase();
  if (!seen.has(uuid)) { seen.add(uuid); out.push(uuid); }
};

// Raccoglie UUID dai riepiloghi contendenti (incumbent/challenger),
// annidati in payload/latest: prima le chiavi dirette dell'oggetto, poi
// i sotto-oggetti. Le chiavi prodotto e decisione sono vocabolari
// separati: un merged_into o un alias non diventano mai candidati.
const collectSummaryUuids = (
  value: unknown, keys: string[], out: string[], seen: Set<string>,
  depth = 0,
) => {
  if (depth > 6 || value === null || typeof value !== "object") return;
  if (Array.isArray(value)) {
    value.slice(0, 50).forEach((entry) =>
      collectSummaryUuids(entry, keys, out, seen, depth + 1));
    return;
  }
  const record = value as Record<string, unknown>;
  for (const key of keys) pushUuid(out, seen, record[key]);
  for (const entry of Object.values(record)) {
    if (entry !== null && typeof entry === "object") {
      collectSummaryUuids(entry, keys, out, seen, depth + 1);
    }
  }
};

const PRODUCT_SUMMARY_KEYS = [
  "product_uuid", "related_product_uuid", "source_uuid", "target_uuid",
  "entity_uuid",
];
const DECISION_SUMMARY_KEYS = ["undo_of_uuid", "decision_uuid"];

// Prodotti coinvolti nel conflitto, in ordine dichiarato (incumbent,
// poi challenger): candidati per survivor (merge) e target (archive).
export function identityConflictProductUuids(
  item: IdentityConflictItem): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  if (item.entity_type === "product") pushUuid(out, seen, item.entity_uuid);
  collectSummaryUuids(item.incumbent, PRODUCT_SUMMARY_KEYS, out, seen);
  collectSummaryUuids(item.challenger, PRODUCT_SUMMARY_KEYS, out, seen);
  return out;
}

// Decisioni annullabili dichiarate dal conflitto: la voce stessa se è
// una decisione, il target di un undo contendente, poi le decisioni
// citate nei riepiloghi. È la scelta che l'UI offre per undo_decision.
export function identityConflictDecisionUuids(
  item: IdentityConflictItem): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  if (item.entity_type === "decision") {
    pushUuid(out, seen, item.entity_uuid);
    const fromKey = /(?:^|:)decision:([0-9a-f-]{36})/i.exec(item.entity_key || "");
    if (fromKey) pushUuid(out, seen, fromKey[1]);
  }
  collectSummaryUuids(item.incumbent, DECISION_SUMMARY_KEYS, out, seen);
  collectSummaryUuids(item.challenger, DECISION_SUMMARY_KEYS, out, seen);
  return out;
}

// Corpo parametri per preview/resolve: solo i campi pertinenti alla
// risoluzione scelta, mai valori di un'altra risoluzione rimasti in UI.
export function identityConflictResolutionParams(
  item: IdentityConflictItem, resolution: string,
  choices: IdentityConflictResolutionChoices): IdentityConflictResolutionParams {
  const params: IdentityConflictResolutionParams = {};
  if (resolution === "merge_products") {
    const survivor = choices.survivor_uuid ||
      identityConflictProductUuids(item)[0];
    if (validConflictUuid(survivor)) params.survivor_uuid = survivor.toLowerCase();
  } else if (resolution === "undo_decision") {
    const decision = choices.decision_uuid ||
      identityConflictDecisionUuids(item)[0];
    if (validConflictUuid(decision)) params.decision_uuid = decision.toLowerCase();
    params.confirm_conscious = choices.confirm_conscious === true;
  } else if (resolution === "archive_product" ||
             resolution === "unarchive_product") {
    const product = choices.product_uuid ||
      identityConflictProductUuids(item)[0];
    if (validConflictUuid(product)) params.product_uuid = product.toLowerCase();
  }
  return params;
}

// L'anteprima è richiedibile solo se i parametri pertinenti sono
// completi: merge richiede due prodotti distinti e un sopravvissuto tra
// essi, undo una decisione valida, archive/unarchive un prodotto.
export function identityConflictParamsReady(
  item: IdentityConflictItem, resolution: string,
  choices: IdentityConflictResolutionChoices): boolean {
  const params = identityConflictResolutionParams(item, resolution, choices);
  if (resolution === "merge_products") {
    const products = identityConflictProductUuids(item);
    return products.length >= 2 && !!params.survivor_uuid &&
      products.includes(params.survivor_uuid);
  }
  if (resolution === "undo_decision") return !!params.decision_uuid;
  if (resolution === "archive_product" || resolution === "unarchive_product") {
    return !!params.product_uuid &&
      identityConflictProductUuids(item).includes(params.product_uuid);
  }
  return !!resolution;
}

// L'anteprima backend dichiara se l'undo richiede la conferma
// consapevole (decisioni successive sullo stesso ambito): senza, la
// conferma resta disabilitata finché l'operatore non la seleziona e
// ripete l'anteprima coi parametri definitivi.
export function identityConflictConsciousRequired(
  impact?: Record<string, unknown> | null): boolean {
  return impact?.confirm_conscious_required === true;
}

export function identityConflictResolutionLabel(value: string): string {
  const labels: Record<string, string> = {
    keep_central: "Mantieni la versione centrale",
    keep_local: "Mantieni la versione locale (dichiarata)",
    merge_products: "Fusione assistita dei due prodotti",
    mark_different: "Sono prodotti diversi (not_same)",
    archive_product: "Archivia il prodotto",
    unarchive_product: "Riattiva il prodotto",
    undo_decision: "Undo consapevole della decisione",
    dismiss: "Ignora e chiudi il conflitto",
  };
  return labels[value] || value;
}

// Shape reale della coda conflitti C4 (GET /sync/conflicts): fail-closed,
// mai fidarsi di conteggi o risoluzioni non dichiarate dal backend.
export function identityConflictsQueueValid(value: unknown):
    value is { conflicts: IdentityConflictItem[]; counts: Record<string, number>;
               primary: Record<string, unknown>; mode: string } {
  if (!plain(value) || !Array.isArray(value.conflicts) ||
      !countMap(value.counts) || !plain(value.primary) ||
      !["off", "shadow", "on"].includes(String(value.mode))) return false;
  return value.conflicts.every((item) => plain(item) &&
    count(item.id) !== null &&
    typeof item.conflict_key === "string" && item.conflict_key.length > 0 &&
    ["central", "inbox", "outbox"].includes(String(item.source)) &&
    (item.central_conflict_id === null || count(item.central_conflict_id) !== null) &&
    typeof item.conflict_type === "string" && item.conflict_type.length > 0 &&
    typeof item.entity_key === "string" && item.entity_key.length > 0 &&
    ["open", "proposed", "resolved", "dismissed"].includes(String(item.status)) &&
    Array.isArray(item.resolutions_available) &&
    item.resolutions_available.every((r) => CONFLICT_RESOLUTIONS.has(String(r))));
}

// Blocco bootstrap guidato C5: shape reale fail-closed. La scelta del
// primario non è mai automatica; i gate G2/G3 restano futuri e dichiarati.
export const BOOTSTRAP_WIZARD_STEPS = [
  "inventory", "shadow_report", "primary_choice", "backup",
  "primary_load", "reconciliation",
] as const;
const BOOTSTRAP_LOAD_STATUSES = new Set([
  "not_started", "started", "in_progress", "blocked", "complete",
]);

export function identityBootstrapBlockValid(
    value: unknown, status?: IdentitySyncStatus | null): boolean {
  if (!plain(value) || !exactKeys(value, new Set([
        "wizard_steps", "last_step", "primary_selected",
        "primary_choice_automatic", "backup", "load", "proposals",
        "uuid_map_entries", "pc_role", "gates"]))) return false;
  const wizardSteps = value.wizard_steps as unknown;
  if (!Array.isArray(wizardSteps) ||
      wizardSteps.length !== BOOTSTRAP_WIZARD_STEPS.length ||
      !BOOTSTRAP_WIZARD_STEPS.every((s, i) => wizardSteps[i] === s)) return false;
  if (value.primary_choice_automatic !== false) return false;
  if (typeof value.primary_selected !== "boolean") return false;
  void status;
  if (!(value.last_step === null || (plain(value.last_step) &&
      BOOTSTRAP_WIZARD_STEPS.includes(
        value.last_step.step as typeof BOOTSTRAP_WIZARD_STEPS[number]) &&
      dateMs(value.last_step.at) !== null))) return false;
  const backup = value.backup;
  if (!plain(backup) || !exactKeys(backup, new Set(
        ["verified", "fresh", "at", "bytes", "sha256"]))) return false;
  if (typeof backup.verified !== "boolean" || typeof backup.fresh !== "boolean") return false;
  if (backup.verified) {
    if (count(backup.bytes) === null || (backup.bytes as number) <= 0 ||
        typeof backup.sha256 !== "string" ||
        !/^[0-9a-f]{64}$/.test(backup.sha256) ||
        dateMs(backup.at) === null) return false;
  } else if (backup.bytes !== null || backup.sha256 !== null ||
             backup.at !== null || backup.fresh) return false;
  const load = value.load;
  if (!plain(load) || !exactKeys(load, new Set([
        "status", "total_events", "acked", "pending", "blocked",
        "conflict", "dead_letter", "resumable", "resume_action"]))) return false;
  if (!BOOTSTRAP_LOAD_STATUSES.has(String(load.status))) return false;
  if (!(["total_events", "acked", "pending", "blocked", "conflict",
         "dead_letter"] as const).every((k) => count(load[k]) !== null)) return false;
  if ((load.conflict as number) + (load.dead_letter as number) !== load.blocked) return false;
  if ((load.acked as number) + (load.pending as number) +
      (load.blocked as number) !== load.total_events) return false;
  const expectedLoadStatus = (load.total_events as number) === 0 ? "not_started"
    : (load.blocked as number) > 0 ? "blocked"
    : (load.pending as number) > 0 ? "in_progress" : "complete";
  if (load.status !== expectedLoadStatus && load.status !== "started") return false;
  if (typeof load.resumable !== "boolean" ||
      load.resumable !== (expectedLoadStatus === "in_progress" ||
                          expectedLoadStatus === "blocked")) return false;
  if (!boundedText(load.resume_action, 300)) return false;
  const proposals = value.proposals;
  if (!plain(proposals) || !exactKeys(proposals, new Set(
        ["proposed", "applied", "rejected", "conflict"])) ||
      !Object.values(proposals).every((v) => count(v) !== null)) return false;
  if (count(value.uuid_map_entries) === null) return false;
  const pcRole = value.pc_role;
  if (!plain(pcRole) || !exactKeys(pcRole, new Set(
        ["role", "designated", "import_allowed", "consultation_only",
         "import_authority", "import_format"]))) return false;
  if (!(pcRole.role === null || pcRole.role === "administration" ||
        pcRole.role === "consultation")) return false;
  if (pcRole.designated !== (pcRole.role !== null)) return false;
  if (pcRole.import_allowed !== (pcRole.role !== "consultation")) return false;
  if (pcRole.consultation_only !== (pcRole.role === "consultation")) return false;
  if (pcRole.import_authority !== "administration" ||
      pcRole.import_format !== "XML FatturaPA") return false;
  const gates = value.gates;
  if (!plain(gates) || !exactKeys(gates, new Set(
        ["g2_primary_load", "g3_shadow_other_pcs"])) ||
      gates.g2_primary_load !== "future_gate" ||
      gates.g3_shadow_other_pcs !== "future_gate") return false;
  return true;
}

// Blocco catalogo online C7: shape reale fail-closed. Il default è la
// v1 per nome; 'uuid' è coerente solo con gate G5 approvato e catalogo
// attivo uuid-v2, mai il contrario.
export function identityCatalogBlockValid(value: unknown): boolean {
  if (!plain(value) || !exactKeys(value, new Set([
        "mode", "default", "gate_g5_approved", "active_catalog",
        "shadow_compare_available"]))) return false;
  if (value.default !== "name") return false;
  if (!["name", "uuid"].includes(String(value.mode))) return false;
  if (typeof value.gate_g5_approved !== "boolean" ||
      typeof value.shadow_compare_available !== "boolean") return false;
  if (value.shadow_compare_available !== true) return false;
  if (value.gate_g5_approved !== (value.mode === "uuid")) return false;
  if (value.active_catalog !==
      (value.mode === "uuid" ? "uuid-v2" : "name-v1")) return false;
  return true;
}

export type IdentityBootstrapProposal = {
  id: number;
  proposal_key: string;
  local_uuid: string;
  central_uuid: string;
  evidence: { signals?: string[]; automatic?: boolean } | null;
  strength: string;
  status: string;
  decided_by: string | null;
  decision_uuid: string | null;
};

// Shape reale della coda proposte mappa C5: mai fidarsi di proposte con
// evidenza automatica o UUID non validi.
export function identityBootstrapProposalsValid(value: unknown):
    value is { proposals: IdentityBootstrapProposal[];
               counts: Record<string, number>; mode: string } {
  if (!plain(value) || !Array.isArray(value.proposals) ||
      !countMap(value.counts) ||
      !["off", "shadow", "on"].includes(String(value.mode))) return false;
  return value.proposals.every((item) => plain(item) &&
    count(item.id) !== null &&
    validUuidOrNull(item.local_uuid) === true &&
    validUuidOrNull(item.central_uuid) === true &&
    item.local_uuid !== item.central_uuid &&
    ["evident", "candidate", "weak"].includes(String(item.strength)) &&
    ["proposed", "applied", "rejected", "conflict"].includes(String(item.status)) &&
    !(plain(item.evidence) && item.evidence.automatic === true));
}

export function identitySyncValid(status?: IdentitySyncStatus | null): boolean {
  if (!plain(status) || !exactKeys(status, STATUS_KEYS) ||
      !["off", "shadow", "on"].includes(status.mode || "")) return false;
  // Shape reale backend C2: campi obbligatori, fail-closed.
  if (status.contract_version !== "identity-sync-v1" ||
      status.device_identity_model !== "owner_actor_plus_device_secret" ||
      status.preparatory_until !== "G1" || status.pull_applied !== true ||
      !boundedText(status.note, 500) ||
      !validUuidOrNull(status.device_id) || !validUuidOrNull(status.primary_device_id) ||
      !(status.device_name === null ||
        (status.device_id !== null && boundedText(status.device_name, 120)))) return false;
  // Nome senza device_id è incoerente. verified_at è valorizzato solo con
  // verified coerente; mismatch (evidenza verified incoerente, qualsiasi
  // device) implica verified=false e verified_at=null.
  const verifiedAt = status.central_primary_verified_at;
  if (!(verifiedAt === null || validPastDate(verifiedAt))) return false;
  if (![status.sync_mode_invalid, status.counter_setting_invalid, status.primary_confirmed,
        status.primary_locally_confirmed, status.central_primary_verified,
        status.central_primary_verified_mismatch, status.activation_blocked,
        status.device_secret_configured].every((v) => typeof v === "boolean")) return false;
  if (status.central_primary_verified !== Boolean(verifiedAt)) return false;
  if (status.central_primary_verified_mismatch &&
      (status.central_primary_verified || verifiedAt !== null)) return false;
  if (status.primary_confirmed !== status.primary_locally_confirmed) return false;
  const primaryMatches = Boolean(status.device_id && status.primary_device_id &&
    status.device_id === status.primary_device_id);
  if (status.primary_confirmed && !primaryMatches) return false;
  if (status.activation_blocked !== (status.mode === "on" && !status.primary_confirmed)) return false;
  if (status.central_primary_verified && !status.primary_confirmed) return false;
  if (status.sync_mode_invalid && status.mode !== "off") return false;
  if (status.mode !== "on" && status.row_assertions_suspended_until_c6 !== 0) return false;
  if (status.economic_effect !== (status.mode === "on" ? "push_pull_conflicts_c4" : "none")) return false;
  // Basi dichiarate: tipi e cap, mai oggetti/numeri spacciati per testo.
  if (!boundedText(status.row_assertions_basis, 300) ||
      !boundedText(status.device_mismatch_basis, 300) ||
      !plain(status.legacy_unresolved_basis) ||
      Object.keys(status.legacy_unresolved_basis)
        .some((k) => !LEGACY_KEYS.has(k)) ||
      ![...LEGACY_KEYS].every((k) =>
        boundedText(status.legacy_unresolved_basis?.[k], 300))) return false;
  const o = status.outbox;
  if (!plain(o) || !exactKeys(o, OUTBOX_KEYS)) return false;
  const cf = status.conflicts;
  if (!plain(cf) || !exactKeys(cf, new Set(["open", "proposed", "resolved", "dismissed", "by_type", "last_fetch"]))) return false;
  if (!(["open", "proposed", "resolved", "dismissed"] as const).every((k) => count(cf[k]) !== null)) return false;
  if (!countMap(cf.by_type)) return false;
  if (!(cf.last_fetch === null || (plain(cf.last_fetch) &&
      count(cf.last_fetch.fetched) !== null && count(cf.last_fetch.open) !== null &&
      ["off", "shadow", "on"].includes(String(cf.last_fetch.mode))))) return false;
  if (!identityBootstrapBlockValid(status.bootstrap, status)) return false;
  if (!identityCatalogBlockValid(status.catalog)) return false;
  const pl = status.pull;
  if (!plain(pl) || !exactKeys(pl, new Set(["cursor", "inbox", "uuid_map_entries", "last_pull"]))) return false;
  if (count(pl.cursor) === null || count(pl.uuid_map_entries) === null) return false;
  if (!plain(pl.inbox) || !exactKeys(pl.inbox, new Set(["applied", "duplicate", "skipped_own", "conflict"])) ||
      !Object.values(pl.inbox).every((v) => count(v) !== null)) return false;
  if (!(pl.last_pull === null || (plain(pl.last_pull) && (() => {
      // last_pull validato per tipi e coerenza, non solo per chiavi:
      // timestamp reale, mode nota, booleani/count/cursore tipizzati,
      // codice noto se presente, esiti che sommano a pulled.
      const lp = pl.last_pull as Record<string, unknown>;
      if (!exactKeys(lp, new Set(["at", "mode", "dry_run", "blocked", "error_code", "cursor", "applied", "duplicate", "skipped_own", "conflict", "would_apply", "pulled", "pages", "incomplete"]))) return false;
      if (dateMs(lp.at) === null || !["off", "shadow", "on"].includes(lp.mode as string)) return false;
      if (!["dry_run", "blocked", "incomplete"].every((k) => lp[k] === null || typeof lp[k] === "boolean")) return false;
      if (!(lp.error_code === null || knownCode(lp.error_code))) return false;
      if (lp.blocked === true && !knownCode(lp.error_code)) return false;
      const counts = ["cursor", "applied", "duplicate", "skipped_own", "conflict", "would_apply", "pulled", "pages"];
      if (!counts.every((k) => lp[k] === null || count(lp[k]) !== null)) return false;
      const outcomes = ["applied", "duplicate", "skipped_own", "conflict", "would_apply"];
      if (lp.pulled !== null && outcomes.every((k) => lp[k] !== null) &&
          outcomes.reduce((sum, k) => sum + (lp[k] as number), 0) !== lp.pulled) return false;
      if (lp.pulled !== null && lp.pages !== null &&
          ((lp.pulled as number) > 0 && lp.pages === 0)) return false;
      return true;
    })()))) return false;
  if (count(o.unknown_status) === null) return false;
  const values = [o.pending, o.pushing, o.suspended, o.acked, o.acked_with_conflict,
    o.conflict, o.dead_letter].map(count);
  if (!values.every((v) => v !== null) || (values[4] ?? 0) > (values[3] ?? 0)) return false;
  if (![status.acked_decisions_missing_local, status.device_mismatch_events,
        status.row_assertions_suspended_until_c6, o.unknown_outcome_assigned]
        .every((v) => count(v) !== null)) return false;
  if ((o.unknown_outcome_assigned ?? 0) >
      (o.pending ?? 0) + (o.pushing ?? 0) + (o.suspended ?? 0)) return false;
  if (status.device_id === null && status.device_mismatch_events !== 0) return false;
  if (status.device_mismatch_events > (o.pending ?? 0) + (o.pushing ?? 0) +
      (o.suspended ?? 0) + (o.conflict ?? 0) + (o.dead_letter ?? 0) +
      (o.unknown_status ?? 0)) return false;
  if (![o.assigned_unresolved, o.recoverable_conflict, o.tombstone_payload_missing,
        o.referente_blocked].every((v) => count(v) !== null)) return false;
  if ((o.assigned_unresolved ?? 0) < (o.unknown_outcome_assigned ?? 0) ||
      (o.assigned_unresolved ?? 0) >
        (o.pending ?? 0) + (o.pushing ?? 0) + (o.suspended ?? 0) ||
      (o.recoverable_conflict ?? 0) > (o.conflict ?? 0) ||
      (o.tombstone_payload_missing ?? 0) > (o.suspended ?? 0)) return false;
  // Counter di shipping assegnati partono da 1: min 0 è incoerente.
  if ((o.assigned_unresolved === 0) !== (o.min_assigned_shipping_counter === null) ||
      (o.min_assigned_shipping_counter !== null &&
       (count(o.min_assigned_shipping_counter) === null ||
        (o.min_assigned_shipping_counter as number) < 1))) return false;
  const entityMaps: Array<[Record<string, number> | undefined, number]> = [
    [o.pending_by_entity, o.pending ?? -1], [o.pushing_by_entity, o.pushing ?? -1],
    [o.suspended_by_entity, o.suspended ?? -1], [o.conflict_by_entity, o.conflict ?? -1],
    [o.dead_letter_by_entity, o.dead_letter ?? -1],
  ];
  for (const [map, total] of entityMaps) {
    if (!countMap(map, true) || Object.keys(map as object).some((k) => !ENTITY_KEYS.has(k)) ||
        mapSum(map) !== total) return false;
  }
  if (!countMap(o.error_codes, true) ||
      Object.keys(o.error_codes as object).some((k) => !knownCode(k)) ||
      ("forbidden_field" in (o.error_codes as object) &&
       Object.keys(o.error_codes as object).some((k) =>
         k.startsWith("forbidden_field:"))) ||
      mapSum(o.error_codes) !== (o.conflict ?? 0) + (o.dead_letter ?? 0) + (o.suspended ?? 0)) {
    return false;
  }
  if (!countMap(status.legacy_invalid) ||
      Object.keys(status.legacy_invalid as object).some((k) => !LEGACY_KEYS.has(k)) ||
      ![...LEGACY_KEYS].every((k) => count(status.legacy_invalid?.[k]) !== null)) return false;
  if (!countMap(status.legacy_unresolved) ||
      Object.keys(status.legacy_unresolved as object).some((k) => !LEGACY_KEYS.has(k)) ||
      ![...LEGACY_KEYS].every((k) => count(status.legacy_unresolved?.[k]) !== null)) return false;
  // Oldest coerente col conteggio: null con eventi presenti, presente/futuro
  // senza eventi, sono entrambi incoerenti.
  const oldestRules: Array<[number, string | null, number]> = [
    [o.pending, o.oldest_pending_at, o.pending_invalid_timestamp_events],
    [o.suspended, o.oldest_suspended_at, o.suspended_invalid_timestamp_events],
    [o.pushing, o.oldest_pushing_at, o.pushing_invalid_timestamp_events],
  ];
  for (const [total, oldest, invalidTs] of oldestRules) {
    if (count(invalidTs) === null || invalidTs > total) return false;
    if (total === 0) {
      if (oldest !== null || invalidTs !== 0) return false;
    } else if (invalidTs === total) {
      if (oldest !== null) return false;
    } else if (!validPastDate(oldest)) return false;
  }
  if (!diagnosticCountsValid(status) || !lastShadowValid(status.last_shadow)) {
    return false;
  }
  const lp = status.last_push;
  if (lp !== null) {
    const lastPushKeys = new Set(["at", "ok", "code", "accepted", "duplicate",
      "conflict", "rejected", "conflict_opened"]);
    if (!plain(lp) || !("at" in lp) || !("ok" in lp) ||
        Object.keys(lp).some((k) => !lastPushKeys.has(k)) ||
        !validPastDate(lp.at) || typeof lp.ok !== "boolean") return false;
    if (lp.code !== undefined) {
      // Forma trasporto: ok=false, codice, nessun conteggio.
      if (!knownCode(lp.code) || lp.ok !== false ||
          [lp.accepted, lp.duplicate, lp.conflict, lp.rejected,
           lp.conflict_opened].some((v) => v !== undefined)) return false;
    } else {
      if (![lp.accepted, lp.duplicate, lp.conflict, lp.rejected,
            lp.conflict_opened].every((v) => count(v) !== null)) return false;
      if ((lp.conflict_opened ?? 0) > (lp.accepted ?? 0) +
          (lp.duplicate ?? 0) + (lp.conflict ?? 0)) return false;
      if (lp.ok !== ((lp.conflict ?? 0) === 0 && (lp.rejected ?? 0) === 0 &&
          (lp.conflict_opened ?? 0) === 0)) return false;
    }
  }
  return true;
}

export function identitySyncModeLabel(mode?: string | null): string {
  return ({
    off: "Sync identità spenta (legacy)",
    shadow: "Sync identità shadow (dry-run, nessuna scrittura)",
    on: "Sync identità attiva (push primario + pull C3)",
  } as Record<string, string>)[mode || ""] || "Sync identità: modalità non dichiarata";
}

export function identitySyncPrimaryLabel(status?: IdentitySyncStatus | null): string {
  if (!identitySyncValid(status)) return "Non dichiarato dal backend";
  const verifiedAt = identitySyncDateLabel(status!.central_primary_verified_at);
  const mismatchNote = status!.central_primary_verified_mismatch
    ? "; evidenza verified centrale incoerente da verificare" : "";
  if (status!.mode === "off") {
    return `Non richiesto (sync spenta, legacy)${mismatchNote}`;
  }
  if (status!.mode === "shadow") return status!.central_primary_verified
    ? `Verificato sul centrale${verifiedAt ? ` il ${verifiedAt}` : ""} (shadow comunque consentito)`
    : `Non richiesto per shadow dry-run${mismatchNote}`;
  if (status!.activation_blocked) {
    return `No — attivazione bloccata, conferma primario richiesta${mismatchNote}`;
  }
  if (!status!.primary_confirmed) return `Non confermato localmente${mismatchNote}`;
  return status!.central_primary_verified
    ? `Confermato localmente e verificato sul centrale${verifiedAt ? ` il ${verifiedAt}` : ""}`
    : `Confermato solo localmente, non ancora verificato sul centrale${mismatchNote}`;
}

const DAY_MS = 24 * 60 * 60 * 1000;
const PUSHING_STALE_MS = 60 * 60 * 1000;
const ageMs = (value?: string | null): number | null => {
  const ms = dateMs(value);
  return ms === null ? null : Date.now() - ms;
};

// Motivi espliciti del tone warn: sospesi attesi C4/C6 e pending in off non
// sono warning perpetui; pushing vecchio e invalid payload sì.
export function identitySyncWarningReasons(status?: IdentitySyncStatus | null): string[] {
  if (!identitySyncValid(status)) return ["stato sync non dichiarato o incoerente"];
  const o = status!.outbox!;
  const reasons: string[] = [];
  if (status!.sync_mode_invalid) {
    reasons.push(`configurazione modalità sync invalida (modalità effettiva dichiarata: ${status!.mode})`);
  }
  if (status!.counter_setting_invalid) {
    reasons.push("configurazione counter sync invalida");
  }
  if (status!.central_primary_verified &&
      (ageMs(status!.central_primary_verified_at) ?? 0) > 30 * DAY_MS) {
    reasons.push("evidenza verifica primario centrale più vecchia di 30 giorni: riverificare");
  }
  if (status!.central_primary_verified_mismatch) {
    reasons.push("evidenza verified centrale incoerente: verifica primario centrale non valida");
  }
  if (status!.activation_blocked || (status!.mode === "on" && !status!.primary_confirmed)) {
    reasons.push("attivazione bloccata: PC primario non confermato");
  }
  if (status!.mode !== "off" && status!.device_secret_configured === false) {
    reasons.push("segreto dispositivo assente: push e controllo shadow bloccati");
  }
  if ((o.conflict ?? 0) > 0) reasons.push(`${o.conflict} conflitti outbox`);
  if ((status!.pull?.inbox?.conflict ?? 0) > 0) {
    reasons.push(`${status!.pull.inbox.conflict} conflitti pull fail-closed (risoluzione C4)`);
  }
  if ((o.dead_letter ?? 0) > 0) reasons.push(`${o.dead_letter} dead-letter`);
  if ((o.acked_with_conflict ?? 0) > 0) {
    reasons.push(`${o.acked_with_conflict} accettati con conflitto aperto`);
  }
  if ((o.acked_state_incoherent ?? 0) > 0) {
    reasons.push(`${o.acked_state_incoherent} righe state ackate incoerenti da verificare (base righe grezze)`);
  }
  if ((o.unknown_outcome_assigned ?? 0) > 0) {
    reasons.push(`${o.unknown_outcome_assigned} con esito ignoto assegnato da riprovare`);
  }
  if ((o.recoverable_conflict ?? 0) > 0) {
    reasons.push(`${o.recoverable_conflict} conflitti recuperabili (sottoinsieme dei conflitti)`);
  }
  if ((o.recoverable_cap ?? 0) > 0) {
    reasons.push(`${o.recoverable_cap} conflitti recuperabili al cap tentativi (sottoinsieme dei recuperabili)`);
  }
  if ((o.recoverable_backoff ?? 0) > 0) {
    reasons.push(`${o.recoverable_backoff} conflitti recuperabili in backoff (sottoinsieme dei recuperabili)`);
  }
  if ((o.barrier_root_suspended ?? 0) > 0) {
    reasons.push(`${o.barrier_root_suspended} radici barriera sospese con counter assegnato`);
  }
  if ((o.tombstone_payload_missing ?? 0) > 0) {
    reasons.push(`${o.tombstone_payload_missing} tombstone senza payload ricostruibile`);
  }
  if ((o.referente_blocked ?? 0) > 0) {
    reasons.push(`${o.referente_blocked} prodotti distinti senza referente ` +
      "(pending/suspended/pushing provisional/legacy o dipendenti " +
      "config/tracking/relationship)");
  }
  if ((o.unknown_status ?? 0) > 0) {
    reasons.push(`${o.unknown_status} eventi outbox con stato sconosciuto`);
  }
  const unknownCodes = Object.keys(o.error_codes || {}).filter((code) => !knownCode(code));
  if (unknownCodes.length) reasons.push(`codici errore fuori vocabolario noto: ${unknownCodes.join(", ")}`);
  const invalid = identitySyncInvalidPayloadEvents(status);
  if (invalid !== null && invalid > 0) {
    reasons.push(`${invalid} eventi outbox con payload/UUID locale invalido`);
  }
  const expectedSuspended = Object.entries(o.error_codes || {})
    .filter(([code]) => EXPECTED_SUSPENDED_CODES.has(code) ||
      /_suspended_until_(c4|c6)$/.test(code))
    .reduce((sum, [, n]) => sum + n, 0);
  if ((o.suspended ?? 0) > expectedSuspended) {
    reasons.push(`${(o.suspended ?? 0) - expectedSuspended} sospesi non attesi C4/C6`);
  }
  const legacyTotal = mapSum(status!.legacy_unresolved);
  if (status!.mode !== "off" && legacyTotal > 0) {
    reasons.push(`legacy non risolto dichiarato: ${legacyTotal}`);
  }
  const legacyInvalidTotal = mapSum(status!.legacy_invalid);
  if (legacyInvalidTotal > 0) {
    reasons.push(`legacy invalido/corrotto dichiarato: ${legacyInvalidTotal}`);
  }
  const invalidTs = (o.pending_invalid_timestamp_events ?? 0) +
    (o.pushing_invalid_timestamp_events ?? 0) +
    (o.suspended_invalid_timestamp_events ?? 0);
  if (invalidTs > 0) {
    reasons.push(`${invalidTs} eventi outbox con timestamp oldest invalido/futuro/nullo`);
  }
  if ((o.invalid_shipping_counter_events ?? 0) > 0) {
    reasons.push(`${o.invalid_shipping_counter_events} eventi con counter di spedizione invalido`);
  }
  if ((o.duplicate_shipping_counter_events ?? 0) > 0) {
    reasons.push(`${o.duplicate_shipping_counter_events} eventi con counter di spedizione duplicato`);
  }
  if (status!.mode !== "off" && (ageMs(o.oldest_pending_at) ?? 0) > DAY_MS) {
    reasons.push(`in attesa più vecchio del ${identitySyncDateLabel(o.oldest_pending_at)}`);
  }
  if ((o.pushing ?? 0) > 0 && (ageMs(o.oldest_pushing_at) ?? 0) > PUSHING_STALE_MS) {
    reasons.push(`invio in corso dal ${identitySyncDateLabel(o.oldest_pushing_at)}`);
  }
  if (status!.last_push?.ok === false) reasons.push("ultimo push non riuscito");
  const shadow = status!.last_shadow;
  if (shadow && (shadow.blocked || shadow.incomplete || shadow.ok === false)) {
    reasons.push(`ultimo controllo shadow ${identitySyncLastShadowLabel(shadow)}`);
  }
  if ((status!.device_mismatch_events ?? 0) > 0) {
    reasons.push(`${status!.device_mismatch_events} eventi di altro dispositivo`);
  }
  if ((status!.acked_decisions_missing_local ?? 0) > 0) {
    reasons.push(`${status!.acked_decisions_missing_local} decisioni confermate sul centrale mancano in locale`);
  }
  return reasons;
}

export function identitySyncSummaryText(status?: IdentitySyncStatus | null): string {
  if (!status || !["off", "shadow", "on"].includes(status.mode || "")) {
    return "Stato sincronizzazione identità non dichiarato dal backend.";
  }
  if (!identitySyncValid(status)) {
    return `${identitySyncModeLabel(status.mode)} · conteggi outbox incoerenti, da verificare.`;
  }
  const o = status.outbox!;
  const base = `${identitySyncModeLabel(status.mode)} · outbox: ${o.pending} in attesa, ` +
    `${o.pushing} in invio, ${o.suspended} sospesi, ${o.acked} confermati ` +
    `(${o.acked_with_conflict} con conflitto aperto), ${o.conflict} conflitti, ${o.dead_letter} dead-letter.`;
  const invalid = identitySyncInvalidPayloadEvents(status);
  const referenteDistinct = identitySyncReferenteDistinct(status);
  const referenteBasis = identitySyncReferenteBasis(status);
  const oldestPending = identitySyncDateLabel(o.oldest_pending_at);
  const oldestPushing = identitySyncDateLabel(o.oldest_pushing_at);
  const oldestSuspended = identitySyncDateLabel(o.oldest_suspended_at);
  const shadow = status.last_shadow;
  const shadowAt = shadow ? identitySyncDateLabel(shadow.at) : null;
  const verifiedAt = identitySyncDateLabel(status.central_primary_verified_at);
  const extraNote =
    (status.sync_mode_invalid
      ? ` Configurazione modalità sync invalida: modalità effettiva dichiarata ${status.mode}.` : "") +
    (status.central_primary_verified_mismatch
      ? " Evidenza verified centrale incoerente: verifica primario centrale non valida." : "") +
    (status.central_primary_verified && verifiedAt
      ? ` Verificato sul centrale il ${verifiedAt}.` : "") +
    ((o.assigned_unresolved ?? 0) > 0
      ? ` Assegnati non risolti: ${o.assigned_unresolved} (counter minimo ${o.min_assigned_shipping_counter}).` : "") +
    (invalid !== null && invalid > 0
      ? ` Eventi con payload/UUID invalido: ${invalid}.` : "") +
    (referenteBasis ? ` Base referente: ${referenteBasis}.` : "") +
    (referenteDistinct !== null && (o.referente_blocked ?? 0) > 0
      ? ` Referente: ${referenteDistinct} prodotti distinti senza referente ` +
        "(pending/suspended/pushing provisional/legacy o dipendenti " +
        "config/tracking/relationship; actor/device/backoff non considerati)." : "") +
    ((o.duplicate_shipping_counter_events ?? 0) > 0
      ? ` Counter di spedizione duplicati: ${o.duplicate_shipping_counter_events} eventi.` : "") +
    ((o.invalid_shipping_counter_events ?? 0) > 0
      ? ` Counter di spedizione invalidi: ${o.invalid_shipping_counter_events} eventi.` : "") +
    ((o.barrier_root_suspended ?? 0) > 0
      ? ` Radici barriera sospese: ${o.barrier_root_suspended}.` : "") +
    ((o.recoverable_conflict ?? 0) > 0
      ? ` Conflitti recuperabili: ${o.recoverable_conflict} ` +
        `(cap tentativi ${o.recoverable_cap}, in backoff ${o.recoverable_backoff}).` : "") +
    ((status.row_assertions_suspended_until_c6 ?? 0) > 0
      ? ` Asserzioni riga affidabili sincronizzabili (C6): ${status.row_assertions_suspended_until_c6}.` : "") +
    (status.last_push ? ` Ultimo push ${status.last_push.ok ? "riuscito" : "non riuscito"}${status.last_push.code ? ` (${status.last_push.code})` : ""}.` : "") +
    (shadow ? ` Ultimo controllo shadow${shadowAt ? ` del ${shadowAt}` : ""}: ` +
      `${identitySyncLastShadowLabel(shadow)}, controllati ` +
      `${shadow.events_checked}/${shadow.events} eventi, batch ` +
      `${shadow.batches_completed}/${shadow.batches}; ${shadow.accepted} accettabili, ` +
      `${shadow.duplicate} duplicati, ${shadow.conflict} conflitti, ` +
      `${shadow.conflict_opened} conflitti aperti (sottoinsieme), ${shadow.rejected} rifiutati; ` +
      `saltati: limite ${shadow.skipped_limit}, sospesi ${shadow.skipped_suspended}, ` +
      `dipendenze ${shadow.skipped_dependency}, actor diversi ` +
      `${shadow.skipped_actor_mismatch}, già ackati identici ` +
      `${shadow.skipped_acked_identical}.` : "") +
    (oldestPending ? ` In attesa più vecchio: ${oldestPending}.` : "") +
    (oldestPushing ? ` In invio più vecchio: ${oldestPushing}.` : "") +
    (oldestSuspended ? ` Sospeso più vecchio: ${oldestSuspended}.` : "");
  const reasons = identitySyncWarningReasons(status);
  const reasonsNote = reasons.length ? ` Da verificare: ${reasons.join("; ")}.` : "";
  if (status.mode === "off") return `${base} Nessuna cattura o invio; outbox residua in pausa e riconciliata alla riattivazione.${extraNote}${reasonsNote}`;
  if (status.mode === "shadow") return `${base} Il controllo shadow non scrive sul centrale né applica pull.${extraNote}${reasonsNote}`;
  if (status.activation_blocked) return `${base} Attivazione bloccata: conferma PC primario richiesta.${extraNote}${reasonsNote}`;
  if (!status.primary_confirmed) return `${base} PC primario non confermato localmente.${extraNote}${reasonsNote}`;
  const primaryNote = status.central_primary_verified
    ? "Primario verificato sul centrale."
    : "Primario confermato solo localmente, non ancora verificato sul centrale.";
  return `${base} ${primaryNote} Pull C3 attivo: cursore ${status.pull.cursor}, inbox ${status.pull.inbox.applied} applicati, ${status.pull.inbox.conflict} conflitti fail-closed. Risoluzione conflitti C4 da decisione umana; bootstrap guidato C5 con mappe solo approvate (gate G2/G3 futuri); asserzioni riga C6 non attive.${extraNote}${reasonsNote}`;
}

export function identitySyncTone(status?: IdentitySyncStatus | null): "ok" | "warn" | "neutral" {
  if (!identitySyncValid(status)) return "warn";
  if (identitySyncWarningReasons(status).length) return "warn";
  return status!.mode === "off" ? "neutral" : "ok";
}

// --- Risposte azione: validator fail-closed per kind -----------------------
const ACTION_KINDS = new Set(["push", "retry", "pull", "on", "shadow", "off"]);
const ACTION_COUNTS = [
  "pushed", "events", "events_checked", "batches", "batches_completed",
  "accepted", "duplicate", "conflict", "conflict_opened", "rejected",
  "dead_letter", "retry_scheduled", "skipped_suspended", "skipped_dependency",
  "skipped_actor_mismatch", "skipped_acked_identical", "skipped_limit",
  "dependency_repaired", "unknown_outcome_blocked", "remaining_pending",
  "requeued", "snapshot_events_enqueued_or_present", "snapshot_stale_cancelled",
  "barrier_escape_root_only",
  // Esiti pull C3.
  "applied", "pulled", "pages", "cursor", "central_seq", "would_apply",
  "skipped_own",
];
const ACTION_BOOLEANS = ["dry_run", "persisted", "blocked", "has_more",
  "incomplete", "primary_confirmed", "activation_blocked"];
const outcomesOf = (r: Record<string, unknown>): number =>
  ["accepted", "duplicate", "conflict", "rejected"]
    .reduce((sum, k) => sum + (count(r[k]) ?? 0), 0);

function shadowTotalsValid(r: Record<string, unknown>, blocked: boolean): boolean {
  const core = ["events", "batches", "accepted", "duplicate", "conflict",
    "conflict_opened", "rejected", "skipped_limit", "events_checked",
    "batches_completed", "skipped_suspended", "skipped_dependency",
    "skipped_actor_mismatch", "skipped_acked_identical"];
  // Producer shadow emette sempre totali/incomplete/codes, anche bloccato.
  if (!core.every((k) => count(r[k]) !== null) ||
      typeof r.incomplete !== "boolean" || r.codes === undefined) return false;
  const events = r.events as number;
  const outcomes = outcomesOf(r);
  const skippedLimit = r.skipped_limit as number;
  const checked = count(r.events_checked);
  if ((r.conflict_opened as number) > (r.accepted as number) +
      (r.duplicate as number) + (r.conflict as number)) {
    return false;
  }
  if (mapSum(r.codes as Record<string, number>) !== outcomes) return false;
  const codes = r.codes as Record<string, number>;
  const acceptedCodes = ["accepted", "valid_dry_run",
    "accepted_existing_content", "accepted_duplicate_candidate"]
    .reduce((sum, k) => sum + (codes[k] ?? 0), 0);
  const duplicateCodes = ["duplicate", "duplicate_event", "duplicate_content",
    "duplicate_decision", "duplicate_row_assertion", "duplicate_idempotency_key"]
    .reduce((sum, k) => sum + (codes[k] ?? 0), 0);
  if (acceptedCodes !== (r.accepted as number) ||
      duplicateCodes !== (r.duplicate as number)) return false;
  if (checked !== null && checked > events) return false;
  // Backend: events_checked = esiti (accepted+duplicate+conflict+rejected).
  if (checked !== null && outcomes !== checked) return false;
  if (blocked && r.incomplete !== true) return false;
  if (!blocked && outcomes + skippedLimit !== events && outcomes !== events &&
      !(checked !== null && outcomes + skippedLimit === checked && checked === events)) {
    return false;
  }
  if (blocked && outcomes + skippedLimit > events) return false;
  const batches = r.batches as number;
  const completed = count(r.batches_completed);
  if (completed !== null && completed > batches) return false;
  if (batches > 100 || (completed ?? 0) > 100 || events > 1_000_000 || outcomes > 20_000) return false;
  if (outcomes > 0 && batches === 0) return false;
  if (completed === 0 && outcomes > 0) return false;
  const partial = blocked || skippedLimit > 0 ||
    (checked !== null && checked < events) ||
    (completed !== null && completed < batches) ||
    outcomes + skippedLimit < events;
  if (r.incomplete !== partial) return false;
  return true;
}

function pushSummaryValid(r: Record<string, unknown>): boolean {
  const core = ["accepted", "duplicate", "conflict", "conflict_opened",
    "rejected", "dead_letter", "retry_scheduled", "skipped_suspended",
    "skipped_dependency", "skipped_actor_mismatch", "batches",
    "remaining_pending"];
  if (!core.every((k) => count(r[k]) !== null) ||
      typeof r.has_more !== "boolean" || typeof r.incomplete !== "boolean") {
    return false;
  }
  if ((r.conflict_opened as number) > (r.accepted as number) +
      (r.duplicate as number) + (r.conflict as number)) return false;
  if (outcomesOf(r) > 0 && (r.batches as number) === 0) return false;
  if (r.error_code === "mode_or_primary_changed" && r.blocked !== true) {
    return false;
  }
  if (r.error_code !== undefined && r.blocked !== true &&
      r.incomplete !== true) return false;
  if (r.has_more !== ((r.remaining_pending as number) > 0)) return false;
  if (r.blocked === true && !knownCode(r.error_code)) return false;
  if (r.has_more === true && r.incomplete !== true) return false;
  if (r.blocked === true && r.incomplete !== true) return false;
  const events = count(r.events);
  const checked = count(r.events_checked);
  const outcomes = outcomesOf(r);
  if (checked !== null && events !== null && checked > events) return false;
  if (checked !== null && outcomes !== checked &&
      outcomes + (count(r.skipped_limit) ?? 0) !== checked) return false;
  if (events !== null && checked === null && outcomes !== events &&
      outcomes + (count(r.skipped_limit) ?? 0) !== events) return false;
  if (count(r.batches_completed) !== null &&
      (r.batches_completed as number) > (r.batches as number)) return false;
  return true;
}

export function identitySyncActionValid(kind: string, result: unknown): boolean {
  if (!ACTION_KINDS.has(kind) || !plain(result) ||
      Object.keys(result).length === 0) return false;
  const r = result;
  // Chiavi extra sconosciute: né diagnostica shape reale né azione nota.
  const actionKeys = new Set([...STATUS_KEYS, ...ACTION_COUNTS, ...ACTION_BOOLEANS,
    "previous_mode", "error_code", "reason", "message", "codes", "retry_after_seconds"]);
  if (Object.keys(r).some((k) => !actionKeys.has(k))) return false;
  if (ACTION_COUNTS.some((k) => r[k] !== undefined && count(r[k]) === null)) return false;
  if (ACTION_BOOLEANS.some((k) => r[k] !== undefined && typeof r[k] !== "boolean")) {
    return false;
  }
  if (r.mode !== undefined && !["off", "shadow", "on"].includes(r.mode as string)) {
    return false;
  }
  if (r.previous_mode !== undefined &&
      !["off", "shadow", "on"].includes(r.previous_mode as string)) return false;
  if (r.error_code !== undefined && !knownCode(r.error_code)) return false;
  if (r.reason !== undefined && !knownCode(r.reason)) return false;
  // mode_changed nasce solo dal push shadow interrotto dal cambio modalità;
  // destinazione off/shadow/on (mode corrente producer), mai retry/cambio
  // modalità, mai come reason (il backend non emette reason).
  if (r.error_code === "mode_changed" || r.reason === "mode_changed") {
    if (kind !== "push" || r.error_code !== "mode_changed") return false;
  }
  if (r.message !== undefined && !boundedText(r.message, 500)) return false;
  if (r.codes !== undefined &&
      (!countMap(r.codes, true) ||
       Object.keys(r.codes as object).some((k) => !knownCode(k)) ||
       ("forbidden_field" in (r.codes as object) &&
        Object.keys(r.codes as object).some((k) =>
          k.startsWith("forbidden_field:"))))) return false;
  if (r.retry_after_seconds !== undefined &&
      (count(r.retry_after_seconds) === null ||
       (r.retry_after_seconds as number) > 3600)) return false;
  if ((r.device_id !== undefined && !validUuidOrNull(r.device_id)) ||
      (r.primary_device_id !== undefined &&
       !validUuidOrNull(r.primary_device_id))) return false;
  if (r.primary_confirmed === true &&
      !(r.device_id && r.primary_device_id &&
        r.device_id === r.primary_device_id)) return false;
  // Diagnostica incorporata validata separatamente dall'esito azione:
  // un'azione committata non diventa "non confermata" per diagnostica stale.
  if (r.contract_version !== undefined && r.mode !== undefined &&
      !["off", "shadow", "on"].includes(r.mode as string)) return false;
  if (r.contract_version === undefined) {
    const statusOnly = [...STATUS_KEYS].filter((k) => ![
      "mode", "device_id", "primary_device_id", "primary_confirmed",
      "activation_blocked", "outbox"].includes(k));
    if (statusOnly.some((k) => r[k] !== undefined)) return false;
  }
  if (r.outbox !== undefined && r.contract_version === undefined) {
    if (!plain(r.outbox)) return false;
    const o = r.outbox as Record<string, unknown>;
    if (Object.keys(o).some((k) => !["suspended", "dead_letter"].includes(k))) {
      return false;
    }
    const numeric = ["pending", "pushing", "suspended", "acked",
      "acked_with_conflict", "conflict", "dead_letter"];
    if (numeric.some((k) => o[k] !== undefined && count(o[k]) === null)) return false;
  }

  if (kind === "push" || kind === "retry" || kind === "pull") {
    if (r.previous_mode !== undefined) return false;
  } else if (r.previous_mode === undefined || r.error_code !== undefined) {
    return false;
  }
  if (kind === "push") {
    if (r.mode === undefined || typeof r.dry_run !== "boolean" ||
        typeof r.persisted !== "boolean") return false;
    if (r.error_code === "mode_changed") {
      return r.dry_run === true && r.persisted === false &&
        r.blocked === true && shadowTotalsValid(r, true);
    }
    // Bloccato pre-summary (primario/register/mode_or_primary_changed):
    // mode è quello corrente off/shadow/on, nessun conteggio summary.
    if (r.dry_run === false && r.persisted === false && r.blocked === true) {
      const core = ["accepted", "duplicate", "conflict", "conflict_opened",
        "rejected", "dead_letter", "retry_scheduled", "batches",
        "remaining_pending", "events", "events_checked", "batches_completed"];
      return Boolean(knownCode(r.error_code)) && r.codes === undefined &&
        (r.pushed === undefined || r.pushed === 0) &&
        core.every((k) => r[k] === undefined) &&
        r.has_more === undefined && r.incomplete === undefined;
    }
    // Summary persistito prima del ramo off: mode corrente può essere
    // off/shadow dopo cambio concorrente durante il push.
    if (r.dry_run === false && r.persisted === true) {
      if (r.codes !== undefined || r.pushed !== undefined ||
          r.events !== undefined || r.events_checked !== undefined ||
          r.batches_completed !== undefined) return false;
      return pushSummaryValid(r);
    }
    if (r.mode === "off") {
      return r.dry_run === false && r.persisted === false && r.blocked !== true &&
        r.error_code === undefined && r.codes === undefined &&
        ["accepted", "duplicate", "conflict", "rejected", "events"]
          .every((k) => r[k] === undefined || r[k] === 0) &&
        (r.pushed === undefined || r.pushed === 0);
    }
    if (r.dry_run === true) {
      if (r.mode !== "shadow" || r.persisted !== false) return false;
      if (r.blocked === true && !knownCode(r.error_code)) return false;
      if (r.blocked !== true && r.error_code !== undefined) return false;
      return shadowTotalsValid(r, r.blocked === true);
    }
    return false;
  }

  if (kind === "retry") {
    // Backend retry: successo solo mode on senza error_code; bloccato solo
    // primary_confirmation_required (mode off/shadow o on non confermato).
    if (count(r.requeued) === null || r.mode === undefined ||
        r.codes !== undefined || r.reason !== undefined ||
        ACTION_COUNTS.some((k) => k !== "requeued" && r[k] !== undefined) ||
        r.dry_run !== undefined || r.persisted !== undefined ||
        r.has_more !== undefined || r.incomplete !== undefined) return false;
    if (r.blocked === true) {
      return r.requeued === 0 &&
        r.error_code === "primary_confirmation_required" &&
        !(r.mode === "on" && r.primary_confirmed === true);
    }
    return r.mode === "on" && r.error_code === undefined &&
      r.primary_confirmed !== false;
  }

  if (kind === "pull") {
    // Backend pull C3: off = nessun contatto; bloccato pre-lettura =
    // solo conteggi zero e codice noto; summary shadow/on = esiti che
    // sommano esattamente a pulled, pagine coerenti col totale.
    if (r.mode === undefined || r.codes !== undefined ||
        r.reason !== undefined) return false;
    if (r.mode === "off") {
      return r.blocked !== true && r.error_code === undefined &&
        (r.pulled === undefined || r.pulled === 0) &&
        (r.applied === undefined || r.applied === 0);
    }
    if (r.blocked === true) {
      if (!knownCode(r.error_code)) return false;
      if (r.pages === undefined) {
        // Bloccato prima della lettura (dispositivo/segreto locale).
        return r.pulled === 0 && r.applied === 0 && r.persisted === false;
      }
      return r.incomplete === true;
    }
    if (r.error_code !== undefined) return false;
    const outcomes = ["applied", "duplicate", "skipped_own", "conflict",
      "would_apply"].reduce((sum, k) => sum + (count(r[k]) ?? -1), 0);
    if (count(r.pulled) === null || count(r.pages) === null ||
        outcomes !== r.pulled) return false;
    if ((r.pulled as number) > 0 && (r.pages as number) === 0) return false;
    if (r.mode === "shadow") {
      return r.dry_run === true && r.persisted === false &&
        (r.applied === undefined || r.applied === 0);
    }
    if (r.mode === "on") {
      return r.dry_run === false && r.persisted === true &&
        (r.would_apply === undefined || r.would_apply === 0) &&
        count(r.cursor) !== null;
    }
    return false;
  }

  // Cambio modalità: mode deve coincidere con la richiesta.
  if (r.codes !== undefined ||
      ACTION_COUNTS.some((k) => !["snapshot_events_enqueued_or_present",
        "snapshot_stale_cancelled"].includes(k) && r[k] !== undefined)) return false;
  if (r.mode !== kind || typeof r.primary_confirmed !== "boolean" ||
      typeof r.activation_blocked !== "boolean" ||
      count(r.snapshot_events_enqueued_or_present) === null ||
      count(r.snapshot_stale_cancelled) === null) return false;
  if (kind === "on") {
    return r.primary_confirmed === true && r.activation_blocked === false;
  }
  return r.activation_blocked === false &&
    r.snapshot_events_enqueued_or_present === 0 &&
    r.snapshot_stale_cancelled === 0;
}

// true = messaggio da annunciare con role="alert" (bloccato/errore/incoerente).
export function identitySyncActionAlert(kind: string, result: unknown): boolean {
  if (!identitySyncActionValid(kind, result)) return true;
  const r = result as Record<string, unknown>;
  return r.blocked === true || r.incomplete === true ||
    (kind === "pull" && (count(r.conflict) ?? 0) > 0) ||
    (kind === "push" && (r.mode === "shadow" || r.dry_run === true) &&
     ((count(r.skipped_limit) ?? 0) > 0 || (count(r.conflict) ?? 0) > 0 ||
      (count(r.conflict_opened) ?? 0) > 0 || (count(r.rejected) ?? 0) > 0)) ||
    (kind === "push" && r.error_code !== undefined);
}

const n = (v: unknown) => count(v) ?? 0;
const codesText = (codes: unknown): string =>
  plain(codes) && Object.keys(codes).length
    ? Object.entries(codes).map(([k, v]) => `${safeCode(k, "codice")}:${n(v)}`).join(", ")
    : "";

export function identitySyncActionMessage(kind: string, result: any): string {
  if (!identitySyncActionValid(kind, result)) {
    return "Operazione sync identità non confermata: risposta backend incoerente " +
      "(shape, modalità o conteggi non coerenti). Aggiorna lo stato prima di altre azioni.";
  }
  const r = result as Record<string, any>;
  // Diagnostica incorporata: valida solo le chiavi shape reale, separando
  // i campi azione noti; extra sconosciuti già respinti dal validator azione.
  const embedded = Object.fromEntries(
    Object.entries(r).filter(([k]) => STATUS_KEYS.has(k)));
  const diagnosticsNote = r.contract_version !== undefined &&
    !identitySyncValid(embedded as IdentitySyncStatus)
    ? " Diagnostica incorporata incoerente da verificare (azione già registrata)." : "";
  if (kind === "push" && r.mode === "off" && r.dry_run !== true &&
      r.blocked !== true && r.error_code === undefined) {
    return "Sync identità spenta: nessun invio, eventi conservati in outbox." + diagnosticsNote;
  }
  if (kind === "push" && r.dry_run === true) {
    const hasTotals = r.events !== undefined;
    const outcomes = outcomesOf(r);
    // Senza events_checked, controllati = esiti; oltre limite non è controllato.
    const checked = count(r.events_checked) ?? outcomes;
    const unchecked = hasTotals ? Math.max(0, n(r.events) - checked) : 0;
    const partial = r.blocked === true || r.incomplete === true ||
      n(r.skipped_limit) > 0 || unchecked > 0 ||
      (count(r.batches_completed) !== null &&
       (r.batches_completed as number) < n(r.batches));
    const batchText = count(r.batches_completed) !== null
      ? `batch completati ${r.batches_completed}/${n(r.batches)}`
      : `batch totali ${n(r.batches)} (completati non dichiarati)`;
    const detail = hasTotals
      ? `controllati ${checked}/${n(r.events)} eventi, ${batchText}, ` +
        `non controllati ${unchecked}; ${n(r.accepted)} accettabili, ` +
        `${n(r.duplicate)} duplicati, ${n(r.conflict)} conflitti previsti, ` +
        `${n(r.conflict_opened)} conflitti aperti (sottoinsieme di accettati/conflitti), ` +
        `${n(r.rejected)} rifiutati, ${n(r.skipped_suspended)} sospesi, ` +
        `${n(r.skipped_dependency)} dipendenze saltate, ` +
        `${n(r.skipped_actor_mismatch)} actor diversi, ` +
        `${n(r.skipped_acked_identical)} già ackati identici, ` +
        `${n(r.skipped_limit)} oltre limite batch` +
        `${codesText(r.codes) ? `; codici${partial ? " parziali" : ""}: ${codesText(r.codes)}` : ""}. `
      : "";
    if (r.blocked === true) {
      const code = safeCode(r.error_code, "bloccato");
      return `Controllo shadow ${partial && hasTotals ? "parziale " : ""}bloccato: ${code}. ` +
        `${detail}Nessuna scrittura centrale; seq/conflict_id shadow sono simulati e rollbackati.${diagnosticsNote}`;
    }
    const conflictNote = !partial &&
      (n(r.conflict) + n(r.conflict_opened) > 0 || n(r.rejected) > 0)
      ? n(r.conflict) + n(r.conflict_opened) > 0 && n(r.rejected) > 0
        ? " completato con conflitti e rifiuti"
        : n(r.conflict) + n(r.conflict_opened) > 0
          ? " completato con conflitti" : " completato con rifiuti" : "";
    return `Controllo shadow${partial ? " parziale" : conflictNote}: ${detail}` +
      `Nessuna scrittura centrale; seq/conflict_id shadow sono simulati e rollbackati.${diagnosticsNote}`;
  }
  if (kind === "push") {
    if (r.blocked === true && r.persisted === false) {
      return `Push bloccato: ${safeCode(r.error_code, "primario non confermato")}. ` +
        `Eventi conservati in outbox.${diagnosticsNote}`;
    }
    const partialNote = r.blocked === true
      ? ` Push interrotto/bloccato: ${safeCode(r.error_code, "mode_or_primary_changed")}.`
      : r.incomplete === true
        ? " Push incompleto: restano eventi outbox non risolti." : "";
    return `Push identità: ${n(r.accepted)} accettati, ${n(r.duplicate)} duplicati, ` +
      `${n(r.conflict)} conflitti, ${n(r.conflict_opened)} conflitti aperti (sottoinsieme), ` +
      `${n(r.rejected)} rifiutati, ${n(r.dead_letter)} dead-letter, ` +
      `${n(r.retry_scheduled)} riprogrammati, ${n(r.skipped_suspended)} sospesi, ` +
      `${n(r.skipped_dependency)} dipendenze saltate, ${n(r.skipped_actor_mismatch)} actor diversi, ` +
      `${count(r.batches_completed) !== null
        ? `batch completati ${r.batches_completed}/${n(r.batches)}`
        : `${n(r.batches)} batch`}` +
      `${r.has_more ? `; restano ${n(r.remaining_pending)} in attesa (cap, backoff, altro actor o dipendenze: non tutti riprovabili subito)` : ""}` +
      `${r.error_code && r.blocked !== true ? `; errore: ${safeCode(r.error_code, "gateway_unavailable")}` : ""}` +
      `${n(r.dependency_repaired) ? `; dipendenze riparate: ${n(r.dependency_repaired)}` : ""}` +
      `${n(r.unknown_outcome_blocked) ? `; bloccati da esito ignoto assegnato: ${n(r.unknown_outcome_blocked)}` : ""}` +
      `${n(r.skipped_limit) ? `; closure oltre limite batch deferite: ${n(r.skipped_limit)}` : ""}` +
      `${n(r.barrier_escape_root_only) ? `; radici barriera escape: ${n(r.barrier_escape_root_only)}` : ""}.` +
      partialNote + diagnosticsNote;
  }
  if (kind === "pull") {
    if (r.mode === "off") {
      return "Sync identità spenta: nessun pull, nessun contatto col centrale." + diagnosticsNote;
    }
    if (r.blocked === true) {
      return `Pull bloccato: ${safeCode(r.error_code, "centrale non disponibile")}. ` +
        `Cursore invariato; nessun change applicato in questa pagina.${diagnosticsNote}`;
    }
    if (r.mode === "shadow") {
      return `Confronto pull (shadow): ${n(r.pulled)} change dal centrale, ` +
        `${n(r.would_apply)} sarebbero applicati, ${n(r.conflict)} conflitti, ` +
        `${n(r.duplicate)} duplicati, ${n(r.skipped_own)} propri` +
        `${r.incomplete === true ? "; confronto parziale (altre pagine disponibili)" : ""}. ` +
        `Nessuna modifica locale, cursore invariato.${diagnosticsNote}`;
    }
    return `Pull identità: ${n(r.applied)} applicati, ${n(r.duplicate)} duplicati, ` +
      `${n(r.skipped_own)} propri saltati, ${n(r.conflict)} conflitti fail-closed (risoluzione C4); ` +
      `cursore a ${n(r.cursor)}${r.incomplete === true ? "; pull incompleto, altre pagine restano da leggere" : ""}.` +
      diagnosticsNote;
  }
  if (kind === "retry") {
    return (r.blocked === true
      ? `Retry dead-letter bloccato: ${safeCode(r.error_code ?? r.reason, "sync non attiva sul primario")}. Rimesse in coda: ${n(r.requeued)}.`
      : `Dead-letter rimesse in coda: ${n(r.requeued)}${n(r.outbox?.dead_letter) ? `; restano ${n(r.outbox.dead_letter)} dead-letter non riprovabili o sospese` : ""}. Premi Push per inviarle.`) +
      diagnosticsNote;
  }
  if (kind === "on") {
    return `Sync attiva: snapshot accodato o già presente ${n(r.snapshot_events_enqueued_or_present)} eventi, ` +
      `${n(r.snapshot_stale_cancelled)} stale cancellati, ${n(r.outbox?.suspended)} sospesi; nessun invio finché non premi Push.${diagnosticsNote}`;
  }
  if (kind === "shadow") {
    return "Shadow attivo: attivazione locale registrata; il controllo è dry-run senza scrittura centrale." +
      diagnosticsNote;
  }
  return "Sync spenta: comportamento legacy, outbox residua in pausa." + diagnosticsNote;
}
