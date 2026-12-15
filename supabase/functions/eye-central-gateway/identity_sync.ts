// Validatore contratto identity-sync-v1 (C1).
// Solo validazione fail-closed: nessuna persistenza, nessuna fusione,
// nessun last-writer-wins. Push/pull applicativi arrivano in C2/C3.
export const IDENTITY_SYNC_CONTRACT = "identity-sync-v1";
export const IDENTITY_SYNC_MAX_EVENTS = 200;
export const IDENTITY_SYNC_MAX_BATCH_BYTES = 1_000_000;
export const IDENTITY_SYNC_MAX_EVENT_BYTES = 8_192;

export type IdentitySyncEventResult = {
  event_uuid: string | null;
  status: "accepted" | "rejected";
  code: string;
  extra_fields_ignored: number;
};

export type IdentitySyncValidation = {
  ok: boolean;
  code: string;
  contract_version: string;
  server_contract_versions: string[];
  dry_run: true;
  persisted: false;
  results: IdentitySyncEventResult[];
  accepted: number;
  rejected: number;
  extra_fields_ignored: number;
};

const ENTITY_TYPES = new Set(["product", "alias", "relationship", "decision", "config", "tracking", "row_assertion"]);
const CHANGE_TYPES: Record<string, Set<string>> = {
  product: new Set(["upsert", "archive", "merge"]),
  alias: new Set(["upsert"]),
  relationship: new Set(["upsert"]),
  decision: new Set(["decision", "undo", "conflict_resolved"]),
  config: new Set(["upsert"]),
  tracking: new Set(["upsert"]),
  row_assertion: new Set(["upsert"]),
};
const ENVELOPE_FIELDS = new Set([
  "contract_version", "event_uuid", "device_id", "device_counter", "entity_type",
  "entity_uuid", "change_type", "base_revision", "actor", "occurred_at", "payload",
]);
const FORBIDDEN_KEYS = new Set([
  "local_authoritative", "supplier_id_local", "local_id", "pin", "token",
  "password", "secret", "service_role", "evidence_json", "evidence",
]);

const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const byteLength = (v: unknown) => new TextEncoder().encode(JSON.stringify(v) ?? "").length;
const isUuid = (v: unknown): v is string =>
  typeof v === "string" &&
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(v) &&
  v !== "00000000-0000-0000-0000-000000000000";
const isInt = (v: unknown, min: number, max: number): v is number =>
  typeof v === "number" && Number.isInteger(v) && v >= min && v <= max;
const isFiniteNumber = (v: unknown, min: number, max: number): v is number =>
  typeof v === "number" && Number.isFinite(v) && v >= min && v <= max;
const isText = (v: unknown, max: number, required = false): boolean =>
  v === null || v === undefined
    ? !required
    : typeof v === "string" && v.trim().length >= (required ? 1 : 0) && v.length <= max;
const isDate = (v: unknown): boolean =>
  v === null || v === undefined ||
  (typeof v === "string" && /^\d{4}-\d{2}-\d{2}$/.test(v) && !Number.isNaN(Date.parse(`${v}T00:00:00Z`)));
const inEnum = (v: unknown, values: string[], required = true): boolean =>
  (v === null || v === undefined) ? !required : typeof v === "string" && values.includes(v);

function forbiddenKey(value: unknown, depth = 0): string | null {
  if (depth > 6) return "payload_too_deep";
  if (Array.isArray(value)) {
    for (const item of value) { const found = forbiddenKey(item, depth + 1); if (found) return found; }
    return null;
  }
  if (!isRecord(value)) return null;
  for (const [key, item] of Object.entries(value)) {
    if (FORBIDDEN_KEYS.has(key)) return `forbidden_field:${key}`;
    if (key === "source" && item === "local") return "forbidden_field:source_local";
    const found = forbiddenKey(item, depth + 1);
    if (found) return found;
  }
  return null;
}

function extraCount(record: Record<string, unknown>, allowed: Set<string>): number {
  return Object.keys(record).filter((key) => !allowed.has(key)).length;
}

function validateSummary(v: unknown): boolean {
  if (v === null || v === undefined) return true;
  if (!isRecord(v) || byteLength(v) > 2_048) return false;
  // Snapshot ridotti: solo scalari o liste brevi di scalari, niente testo libero
  // annidato/descrizioni fattura. Le chiavi vietate sono già intercettate sopra.
  return Object.entries(v).every(([key, item]) =>
    key.length <= 80 &&
    (item === null || ["string", "number", "boolean"].includes(typeof item) ||
      (Array.isArray(item) && item.length <= 20 && item.every((x) => x === null || ["string", "number", "boolean"].includes(typeof x)))) &&
    (typeof item !== "string" || item.length <= 240) &&
    (typeof item !== "number" || Number.isFinite(item))
  );
}

function validatePayload(entityType: string, entityUuid: string, payload: Record<string, unknown>): string | null {
  const bad = (code: string) => code;
  if (entityType === "product") {
    if (payload.product_uuid !== entityUuid || !isUuid(payload.product_uuid)) return bad("product_uuid_mismatch");
    if (!isText(payload.canonical_name, 500, true) || !isText(payload.normalized_name, 500, true)) return bad("product_name_invalid");
    for (const f of ["category", "subcategory", "brand", "flavor"]) if (!isText(payload[f], 160)) return bad(`product_${f}_invalid`);
    if (!(payload.content_quantity == null || isFiniteNumber(payload.content_quantity, 0.0001, 1_000_000))) return bad("product_content_quantity_invalid");
    if (!(payload.pieces_per_pack == null || isInt(payload.pieces_per_pack, 1, 1_000_000))) return bad("product_pieces_invalid");
    for (const f of ["content_unit", "sale_unit", "base_unit"]) if (!isText(payload[f], 30)) return bad(`product_${f}_invalid`);
    if (!inEnum(payload.status, ["active", "archived", "merged"])) return bad("product_status_invalid");
    // C1 sincronizza solo identità confermata: provisional/legacy restano locali
    // finché una decisione umana non le conferma (fail-closed, niente rumore).
    if (payload.identity_state !== "confirmed") return bad("product_identity_not_confirmed");
    if (payload.status === "merged") {
      if (!isUuid(payload.merged_into_uuid) || payload.merged_into_uuid === entityUuid) return bad("product_merged_into_invalid");
    } else if (payload.merged_into_uuid != null) return bad("product_merged_into_unexpected");
    if (!isText(payload.source, 80)) return bad("product_source_invalid");
    return null;
  }
  if (entityType === "alias") {
    if (payload.alias_uuid !== entityUuid || !isUuid(payload.alias_uuid) || !isUuid(payload.product_uuid)) return bad("alias_uuid_invalid");
    if (!inEnum(payload.scope, ["global", "supplier"])) return bad("alias_scope_invalid");
    if (payload.scope === "supplier" && !isText(payload.supplier_key, 160, true)) return bad("alias_supplier_key_required");
    if (payload.scope === "global" && payload.supplier_key != null) return bad("alias_global_supplier_key_unexpected");
    if (payload.supplier_key_weak !== undefined && typeof payload.supplier_key_weak !== "boolean") return bad("alias_supplier_key_weak_invalid");
    if (!isText(payload.description, 1000, true) || !isText(payload.normalized, 1000, true)) return bad("alias_description_invalid");
    if (!isText(payload.supplier_code, 160) || !isText(payload.supplier_code_normalized, 160)) return bad("alias_supplier_code_invalid");
    // I suggeriti del matcher non si sincronizzano mai.
    if (!inEnum(payload.status, ["confirmed", "rejected", "superseded", "expired"])) return bad("alias_status_not_syncable");
    if (!isText(payload.method, 80) || !isText(payload.decided_by, 120)) return bad("alias_decision_fields_invalid");
    if (payload.decided_at != null && (typeof payload.decided_at !== "string" || Number.isNaN(Date.parse(payload.decided_at)))) return bad("alias_decided_at_invalid");
    if (!isDate(payload.valid_from) || !isDate(payload.valid_to)) return bad("alias_validity_invalid");
    if (typeof payload.valid_from === "string" && typeof payload.valid_to === "string" && payload.valid_from > payload.valid_to) return bad("alias_validity_order_invalid");
    return null;
  }
  if (entityType === "relationship") {
    if (payload.relationship_uuid !== entityUuid || !isUuid(payload.relationship_uuid)) return bad("relationship_uuid_invalid");
    if (!isUuid(payload.source_uuid) || !isUuid(payload.target_uuid) || payload.source_uuid === payload.target_uuid) return bad("relationship_endpoints_invalid");
    if (!inEnum(payload.relation_type, ["variant_of", "not_same"])) return bad("relationship_type_invalid");
    if (!inEnum(payload.status, ["confirmed", "superseded", "expired"])) return bad("relationship_status_not_syncable");
    if (!isText(payload.method, 80) || !isText(payload.decided_by, 120)) return bad("relationship_decision_fields_invalid");
    if (payload.decided_at != null && (typeof payload.decided_at !== "string" || Number.isNaN(Date.parse(payload.decided_at)))) return bad("relationship_decided_at_invalid");
    return null;
  }
  if (entityType === "decision") {
    if (payload.decision_uuid !== entityUuid || !isUuid(payload.decision_uuid)) return bad("decision_uuid_invalid");
    if (!inEnum(payload.action, ["same", "variants", "different", "assign", "create", "undo", "merge", "resolve_conflict", "archive", "unarchive"])) return bad("decision_action_invalid");
    if (!isText(payload.actor, 120, true) || !isText(payload.idempotency_key, 200) || !isText(payload.source_key, 500)) return bad("decision_fields_invalid");
    for (const f of ["product_uuid", "related_product_uuid", "alias_uuid", "undo_of_uuid"]) {
      if (payload[f] != null && !isUuid(payload[f])) return bad(`decision_${f}_invalid`);
    }
    if (payload.action === "undo" && !isUuid(payload.undo_of_uuid)) return bad("decision_undo_target_required");
    if (payload.conflict_id != null && !isInt(payload.conflict_id, 1, Number.MAX_SAFE_INTEGER)) return bad("decision_conflict_id_invalid");
    if (!validateSummary(payload.before_summary) || !validateSummary(payload.after_summary)) return bad("decision_summary_invalid");
    return null;
  }
  if (entityType === "config") {
    if (payload.product_uuid !== entityUuid || !isUuid(payload.product_uuid)) return bad("config_product_uuid_invalid");
    if (!isText(payload.display_name, 500) || !isText(payload.manufacturer, 240)) return bad("config_name_invalid");
    if (!isText(payload.category, 160) || !isText(payload.subcategory, 160) || !isText(payload.normalization_unit, 30)) return bad("config_fields_invalid");
    if (!(payload.pieces_per_pack == null || isFiniteNumber(payload.pieces_per_pack, 0.0001, 1_000_000))) return bad("config_pieces_invalid");
    return null;
  }
  if (entityType === "tracking") {
    if (payload.product_uuid !== entityUuid || !isUuid(payload.product_uuid)) return bad("tracking_product_uuid_invalid");
    if (typeof payload.enabled !== "boolean") return bad("tracking_enabled_invalid");
    return null;
  }
  if (entityType === "row_assertion") {
    if (!isText(payload.row_key, 300, true) || !isUuid(payload.product_uuid)) return bad("row_assertion_key_invalid");
    // Solo identità applicata affidabile: candidato/suggerito/shadow mai persistiti.
    if (payload.mode !== "on" || payload.reliable !== true || payload.applied !== true) return bad("row_assertion_not_reliable_applied");
    if (!inEnum(payload.match_status, ["confirmed", "auto_high"]) || payload.match_band !== payload.match_status) return bad("row_assertion_match_invalid");
    if (payload.identity_state !== "confirmed" || payload.product_status !== "active") return bad("row_assertion_identity_invalid");
    if (payload.candidate_product_uuid != null && payload.candidate_product_uuid !== payload.product_uuid) return bad("row_assertion_candidate_mismatch");
    if (payload.contract_version !== undefined && payload.contract_version !== "product-identity-v1") return bad("row_assertion_contract_invalid");
    if (!isText(payload.match_method, 80) || !isText(payload.supplier_code, 160) || !isText(payload.supplier_code_normalized, 160)) return bad("row_assertion_fields_invalid");
    if (payload.match_score != null && !isFiniteNumber(payload.match_score, 0, 1)) return bad("row_assertion_score_invalid");
    return null;
  }
  return "entity_type_unsupported";
}

const PAYLOAD_FIELDS: Record<string, Set<string>> = {
  product: new Set(["product_uuid", "canonical_name", "normalized_name", "category", "subcategory", "brand", "flavor", "content_quantity", "content_unit", "pieces_per_pack", "sale_unit", "base_unit", "status", "merged_into_uuid", "identity_state", "source"]),
  alias: new Set(["alias_uuid", "product_uuid", "scope", "supplier_key", "supplier_key_weak", "description", "normalized", "supplier_code", "supplier_code_normalized", "status", "method", "decided_by", "decided_at", "valid_from", "valid_to"]),
  relationship: new Set(["relationship_uuid", "source_uuid", "target_uuid", "relation_type", "status", "method", "decided_by", "decided_at"]),
  decision: new Set(["decision_uuid", "idempotency_key", "action", "actor", "source_key", "product_uuid", "related_product_uuid", "alias_uuid", "before_summary", "after_summary", "undo_of_uuid", "conflict_id"]),
  config: new Set(["product_uuid", "display_name", "manufacturer", "category", "subcategory", "pieces_per_pack", "normalization_unit"]),
  tracking: new Set(["product_uuid", "enabled"]),
  row_assertion: new Set(["row_key", "product_uuid", "mode", "reliable", "applied", "match_status", "match_band", "match_method", "match_score", "identity_state", "product_status", "candidate_product_uuid", "contract_version", "supplier_code", "supplier_code_normalized"]),
};

export function validateIdentitySyncBatch(body: unknown, authenticatedActor: string): IdentitySyncValidation {
  const base = {
    contract_version: IDENTITY_SYNC_CONTRACT,
    server_contract_versions: [IDENTITY_SYNC_CONTRACT],
    dry_run: true as const,
    persisted: false as const,
  };
  const failBatch = (code: string): IdentitySyncValidation => ({
    ...base, ok: false, code, results: [], accepted: 0, rejected: 0, extra_fields_ignored: 0,
  });
  if (!isRecord(body)) return failBatch("batch_not_object");
  if (byteLength(body) > IDENTITY_SYNC_MAX_BATCH_BYTES) return failBatch("batch_too_large");
  if (body.contract_version !== IDENTITY_SYNC_CONTRACT) return failBatch("contract_unsupported");
  if (!isUuid(body.device_id)) return failBatch("device_id_invalid");
  if (!Array.isArray(body.events) || body.events.length < 1 || body.events.length > IDENTITY_SYNC_MAX_EVENTS) {
    return failBatch("events_count_invalid");
  }
  const actor = authenticatedActor.trim().toLowerCase();
  if (!actor) return failBatch("actor_invalid");
  const seenEvents = new Set<string>();
  const results: IdentitySyncEventResult[] = [];
  let extraTotal = 0;
  for (const raw of body.events) {
    const eventUuid = isRecord(raw) && typeof raw.event_uuid === "string" ? raw.event_uuid : null;
    const reject = (code: string, extra = 0) => {
      extraTotal += extra;
      results.push({ event_uuid: eventUuid, status: "rejected", code, extra_fields_ignored: extra });
    };
    if (!isRecord(raw)) { reject("event_not_object"); continue; }
    if (byteLength(raw) > IDENTITY_SYNC_MAX_EVENT_BYTES) { reject("event_too_large"); continue; }
    let extra = extraCount(raw, ENVELOPE_FIELDS);
    if (raw.contract_version !== IDENTITY_SYNC_CONTRACT) { reject("contract_unsupported", extra); continue; }
    if (!isUuid(raw.event_uuid)) { reject("event_uuid_invalid", extra); continue; }
    if (seenEvents.has(raw.event_uuid)) { reject("event_uuid_duplicate_in_batch", extra); continue; }
    seenEvents.add(raw.event_uuid);
    if (raw.device_id !== body.device_id || !isUuid(raw.device_id)) { reject("device_id_mismatch", extra); continue; }
    if (!isInt(raw.device_counter, 1, Number.MAX_SAFE_INTEGER)) { reject("device_counter_invalid", extra); continue; }
    if (typeof raw.entity_type !== "string" || !ENTITY_TYPES.has(raw.entity_type)) { reject("entity_type_unsupported", extra); continue; }
    if (!isUuid(raw.entity_uuid)) { reject("entity_uuid_invalid", extra); continue; }
    if (typeof raw.change_type !== "string" || !CHANGE_TYPES[raw.entity_type].has(raw.change_type)) { reject("change_type_invalid", extra); continue; }
    if (!isInt(raw.base_revision, 0, Number.MAX_SAFE_INTEGER)) { reject("base_revision_invalid", extra); continue; }
    // L'autorità è l'utente autenticato, mai l'actor autodichiarato.
    if (typeof raw.actor !== "string" || raw.actor.trim().toLowerCase() !== actor) { reject("actor_mismatch", extra); continue; }
    if (typeof raw.occurred_at !== "string" || Number.isNaN(Date.parse(raw.occurred_at))) { reject("occurred_at_invalid", extra); continue; }
    if (!isRecord(raw.payload)) { reject("payload_not_object", extra); continue; }
    extra += extraCount(raw.payload, PAYLOAD_FIELDS[raw.entity_type]);
    const forbidden = forbiddenKey(raw.payload);
    if (forbidden) { reject(forbidden, extra); continue; }
    if (raw.entity_type === "decision" && typeof raw.payload.actor === "string" &&
        raw.payload.actor.trim().toLowerCase() !== actor) { reject("actor_mismatch", extra); continue; }
    const payloadError = validatePayload(raw.entity_type, raw.entity_uuid, raw.payload);
    if (payloadError) { reject(payloadError, extra); continue; }
    extraTotal += extra;
    results.push({ event_uuid: raw.event_uuid, status: "accepted", code: "valid_dry_run", extra_fields_ignored: extra });
  }
  const accepted = results.filter((r) => r.status === "accepted").length;
  return {
    ...base,
    ok: accepted === results.length,
    code: accepted === results.length ? "valid_dry_run" : "events_rejected",
    results,
    accepted,
    rejected: results.length - accepted,
    extra_fields_ignored: extraTotal,
  };
}

export const IDENTITY_SYNC_ACTIONS = new Set([
  "identity_register_device", "identity_push", "identity_pull",
  "identity_snapshot", "identity_conflicts", "identity_shadow_check",
]);
export const identitySyncEnabled = (value: string | undefined): boolean => value === "true";
