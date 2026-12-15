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
// Chiavi semantiche mai ammesse in payload/envelope, anche con case o
// separatori diversi (Product_ID, supplier-id, localAuthoritative, ...).
// Gli UUID centrali hanno nomi espliciti *_uuid; conflict_id e
// idempotency_key sono gli unici identificatori non-UUID del contratto.
const FORBIDDEN_NORMALIZED_KEYS = new Set([
  "id", "productid", "supplierid", "aliasid", "decisionid", "invoiceid",
  "rowid", "localid", "supplieridlocal", "localauthoritative",
  "authoritative", "pin", "token", "password", "secret", "servicerole",
  "evidencejson", "evidence", "candidate", "candidateproductuuid",
]);
export const IDENTITY_SYNC_DECISION_ACTIONS: Record<string, string> = {
  // Azioni reali registrate in locale (product_review.py) -> contratto sync.
  confirm_same: "confirm_same",
  assign_cluster: "assign_cluster",
  create_product_assign: "create_product_assign",
  create_product: "create_product",
  mark_variants: "mark_variants",
  mark_different: "mark_different",
  undo: "undo",
  // Azioni future centrali/conflitti, non prodotte dalla coda locale attuale.
  merge: "merge",
  resolve_conflict: "resolve_conflict",
  archive: "archive",
  unarchive: "unarchive",
};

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
const isRealDate = (y: number, m: number, d: number): boolean => {
  if (m < 1 || m > 12 || d < 1 || d > 31) return false;
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
};
const isDate = (v: unknown): boolean => {
  if (v === null || v === undefined) return true;
  if (typeof v !== "string") return false;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v);
  return !!m && isRealDate(+m[1], +m[2], +m[3]);
};
const isTimestamp = (v: unknown): boolean => {
  if (typeof v !== "string") return false;
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$/.exec(v);
  if (!m || !isRealDate(+m[1], +m[2], +m[3])) return false;
  if (+m[4] > 23 || +m[5] > 59 || +m[6] > 59) return false;
  return !Number.isNaN(Date.parse(v));
};
export const normalizeSupplierCode = (v: string): string | null =>
  v.trim().toUpperCase().split(/\s+/).filter(Boolean).join(" ") || null;
// UUID deterministico (formato v5-like, hash FNV-1a 64x2 con seed diversi)
// che lega entity_uuid a row_key+prodotto+fattura: il produttore lo ricalcola
// con questa stessa funzione, il server rifiuta asserzioni non legate.
export function rowAssertionEntityUuid(rowKey: string, productUuid: string, invoiceSourceHash: string): string {
  const input = `identity-sync-v1|row_assertion|${invoiceSourceHash}|${rowKey}|${productUuid}`;
  const hash = (seed: bigint): bigint => {
    let h = seed;
    for (const byte of new TextEncoder().encode(input)) {
      h ^= BigInt(byte);
      h = (h * 0x100000001b3n) & 0xffffffffffffffffn;
    }
    return h;
  };
  const hex = (hash(0xcbf29ce484222325n).toString(16).padStart(16, "0") +
    hash(0x84222325cbf29ce4n).toString(16).padStart(16, "0")).split("");
  hex[12] = "5";
  hex[16] = ((parseInt(hex[16], 16) & 0x3) | 0x8).toString(16);
  const h = hex.join("");
  return `${h.slice(0, 8)}-${h.slice(8, 12)}-${h.slice(12, 16)}-${h.slice(16, 20)}-${h.slice(20)}`;
}
const inEnum = (v: unknown, values: string[], required = true): boolean =>
  (v === null || v === undefined) ? !required : typeof v === "string" && values.includes(v);

const normalizedKey = (key: string): string => key.toLowerCase().replace(/[^a-z0-9]/g, "");
function forbiddenKey(value: unknown, depth = 0): string | null {
  if (depth > 6) return "payload_too_deep";
  if (Array.isArray(value)) {
    for (const item of value) { const found = forbiddenKey(item, depth + 1); if (found) return found; }
    return null;
  }
  if (!isRecord(value)) return null;
  for (const [key, item] of Object.entries(value)) {
    const nk = normalizedKey(key);
    if (
      FORBIDDEN_NORMALIZED_KEYS.has(nk) || nk.includes("override") ||
      nk.includes("authoritative") || nk.startsWith("local") ||
      nk.endsWith("productid") || nk.endsWith("supplierid") ||
      nk.endsWith("aliasid") || nk.endsWith("decisionid") ||
      nk.endsWith("invoiceid") || nk.endsWith("rowid")
    ) return `forbidden_field:${key}`;
    if (nk === "source" && typeof item === "string" && item.trim().toLowerCase() === "local") {
      return "forbidden_field:source_local";
    }
    const found = forbiddenKey(item, depth + 1);
    if (found) return found;
  }
  return null;
}

function extraCount(record: Record<string, unknown>, allowed: Set<string>): number {
  return Object.keys(record).filter((key) => !allowed.has(key)).length;
}

const SUMMARY_FIELDS: Record<string, (v: unknown) => boolean> = {
  product_uuid: (v) => isUuid(v),
  related_product_uuid: (v) => isUuid(v),
  alias_uuid: (v) => isUuid(v),
  status: (v) => inEnum(v, ["active", "archived", "merged", "confirmed", "rejected", "superseded", "expired"]),
  identity_state: (v) => inEnum(v, ["confirmed", "provisional", "legacy"]),
  match_status: (v) => inEnum(v, ["confirmed", "auto_high", "suggested", "conflict", "rejected", "superseded", "expired", "unmatched"]),
  match_band: (v) => inEnum(v, ["confirmed", "auto_high", "suggested_high", "suggested_medium", "suggested_low", "variant_candidate", "conflict", "unmatched"]),
  relation_type: (v) => inEnum(v, ["variant_of", "not_same"]),
  scope: (v) => inEnum(v, ["global", "supplier"]),
  action: (v) => typeof v === "string" && v in IDENTITY_SYNC_DECISION_ACTIONS,
  method: (v) => typeof v === "string" && /^[a-z0-9_:-]{1,80}$/.test(v),
  normalization_unit: (v) => typeof v === "string" && /^[a-z0-9_/-]{1,30}$/i.test(v),
  score: (v) => isFiniteNumber(v, 0, 1),
  revision: (v) => isInt(v, 0, Number.MAX_SAFE_INTEGER),
  base_revision: (v) => isInt(v, 0, Number.MAX_SAFE_INTEGER),
  conflict_id: (v) => isInt(v, 1, Number.MAX_SAFE_INTEGER),
  pieces_per_pack: (v) => isFiniteNumber(v, 0.0001, 1_000_000),
  enabled: (v) => typeof v === "boolean",
};
function validateSummary(v: unknown): boolean {
  if (v === null || v === undefined) return true;
  if (!isRecord(v) || byteLength(v) > 2_048) return false;
  // Allowlist ridotta: solo riferimenti UUID, enum, metodo e numeri.
  // Niente testo libero, descrizioni, nomi o id locali negli snapshot.
  return Object.entries(v).every(([key, item]) =>
    item === null || (key in SUMMARY_FIELDS && SUMMARY_FIELDS[key](item))
  );
}

function validatePayload(entityType: string, entityUuid: string, changeType: string, baseRevision: number, payload: Record<string, unknown>): string | null {
  const bad = (code: string) => code;
  if (entityType === "product") {
    if (payload.product_uuid !== entityUuid || !isUuid(payload.product_uuid)) return bad("product_uuid_mismatch");
    if (!isText(payload.canonical_name, 500, true) || !isText(payload.normalized_name, 500, true)) return bad("product_name_invalid");
    for (const f of ["category", "subcategory", "brand", "flavor"]) if (!isText(payload[f], 160)) return bad(`product_${f}_invalid`);
    if (!(payload.content_quantity == null || isFiniteNumber(payload.content_quantity, 0.0001, 1_000_000))) return bad("product_content_quantity_invalid");
    if (!(payload.pieces_per_pack == null || isInt(payload.pieces_per_pack, 1, 1_000_000))) return bad("product_pieces_invalid");
    for (const f of ["content_unit", "sale_unit", "base_unit"]) if (!isText(payload[f], 30)) return bad(`product_${f}_invalid`);
    if (!inEnum(payload.status, ["active", "archived", "merged"])) return bad("product_status_invalid");
    if (!inEnum(payload.identity_state, ["confirmed", "provisional", "legacy"])) return bad("product_identity_state_invalid");
    // provisional/legacy viaggiano solo come prodotti referenziati da
    // alias/decisione confermata (piano §5.1): senza riferimento restano locali.
    if (payload.identity_state !== "confirmed" && payload.referenced_by_confirmed !== true) {
      return bad("product_identity_not_confirmed");
    }
    if (payload.referenced_by_confirmed !== undefined && typeof payload.referenced_by_confirmed !== "boolean") {
      return bad("product_referenced_by_confirmed_invalid");
    }
    // change_type e status devono coincidere: niente archive/merge impliciti.
    const expectedStatus = changeType === "archive" ? "archived" : changeType === "merge" ? "merged" : "active";
    if (payload.status !== expectedStatus) return bad("product_change_status_mismatch");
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
    if (payload.scope === "global" && (payload.supplier_code != null || payload.supplier_code_normalized != null)) {
      return bad("alias_global_supplier_code_unexpected");
    }
    if ((payload.supplier_code == null) !== (payload.supplier_code_normalized == null)) {
      return bad("alias_supplier_code_pair_invalid");
    }
    if (typeof payload.supplier_code === "string" &&
        normalizeSupplierCode(payload.supplier_code) !== payload.supplier_code_normalized) {
      return bad("alias_supplier_code_normalized_mismatch");
    }
    // I suggeriti del matcher non si sincronizzano mai.
    if (!inEnum(payload.status, ["confirmed", "rejected", "superseded", "expired"])) return bad("alias_status_not_syncable");
    // Stato terminale solo come transizione di un alias già centrale
    // (base_revision > 0), mai come creazione diretta superseded/expired.
    if ((payload.status === "superseded" || payload.status === "expired") && baseRevision < 1) {
      return bad("alias_terminal_without_base_revision");
    }
    if (!isText(payload.method, 80) || !isText(payload.decided_by, 120)) return bad("alias_decision_fields_invalid");
    if (payload.decided_at != null && !isTimestamp(payload.decided_at)) return bad("alias_decided_at_invalid");
    if (!isDate(payload.valid_from) || !isDate(payload.valid_to)) return bad("alias_validity_invalid");
    if (typeof payload.valid_from === "string" && typeof payload.valid_to === "string" && payload.valid_from > payload.valid_to) return bad("alias_validity_order_invalid");
    return null;
  }
  if (entityType === "relationship") {
    if (payload.relationship_uuid !== entityUuid || !isUuid(payload.relationship_uuid)) return bad("relationship_uuid_invalid");
    if (!isUuid(payload.source_uuid) || !isUuid(payload.target_uuid) || payload.source_uuid === payload.target_uuid) return bad("relationship_endpoints_invalid");
    if (!inEnum(payload.relation_type, ["variant_of", "not_same"])) return bad("relationship_type_invalid");
    if (!inEnum(payload.status, ["confirmed", "superseded", "expired"])) return bad("relationship_status_not_syncable");
    if ((payload.status === "superseded" || payload.status === "expired") && baseRevision < 1) {
      return bad("relationship_terminal_without_base_revision");
    }
    if (!isText(payload.method, 80) || !isText(payload.decided_by, 120)) return bad("relationship_decision_fields_invalid");
    if (payload.decided_at != null && !isTimestamp(payload.decided_at)) return bad("relationship_decided_at_invalid");
    return null;
  }
  if (entityType === "decision") {
    if (payload.decision_uuid !== entityUuid || !isUuid(payload.decision_uuid)) return bad("decision_uuid_invalid");
    if (typeof payload.action !== "string" || !(payload.action in IDENTITY_SYNC_DECISION_ACTIONS)) return bad("decision_action_invalid");
    if (!isText(payload.actor, 120, true)) return bad("decision_fields_invalid");
    if (payload.idempotency_key != null &&
        (typeof payload.idempotency_key !== "string" || !/^[A-Za-z0-9:_-]{1,200}$/.test(payload.idempotency_key))) {
      return bad("decision_idempotency_key_invalid");
    }
    // source_key locale contiene id fornitore e descrizione: viaggia solo il suo hash.
    if (payload.source_key != null &&
        (typeof payload.source_key !== "string" || !/^[a-f0-9]{64}$/.test(payload.source_key))) {
      return bad("decision_source_key_not_hashed");
    }
    for (const f of ["product_uuid", "related_product_uuid", "alias_uuid", "undo_of_uuid"]) {
      if (payload[f] != null && !isUuid(payload[f])) return bad(`decision_${f}_invalid`);
    }
    if (payload.conflict_id != null && !isInt(payload.conflict_id, 1, Number.MAX_SAFE_INTEGER)) return bad("decision_conflict_id_invalid");
    // change_type coerente con l'azione: undo/resolve hanno envelope propri.
    const expectedChange = payload.action === "undo" ? "undo"
      : payload.action === "resolve_conflict" ? "conflict_resolved" : "decision";
    if (changeType !== expectedChange) return bad("decision_change_type_mismatch");
    if (payload.action === "undo") {
      if (!isUuid(payload.undo_of_uuid) || payload.undo_of_uuid === entityUuid) return bad("decision_undo_target_required");
    } else if (payload.undo_of_uuid != null) return bad("decision_undo_target_unexpected");
    if (payload.action === "resolve_conflict") {
      if (!isInt(payload.conflict_id, 1, Number.MAX_SAFE_INTEGER)) return bad("decision_conflict_id_required");
    } else if (payload.conflict_id != null) return bad("decision_conflict_id_unexpected");
    if (["create_product", "create_product_assign", "archive", "unarchive", "merge"].includes(payload.action) &&
        !isUuid(payload.product_uuid)) return bad("decision_product_uuid_required");
    if (payload.action === "merge" &&
        (!isUuid(payload.related_product_uuid) || payload.related_product_uuid === payload.product_uuid)) {
      return bad("decision_merge_target_invalid");
    }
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
    if (!isUuid(payload.product_uuid)) return bad("row_assertion_key_invalid");
    if (typeof payload.invoice_source_hash !== "string" ||
        !/^[A-Za-z0-9:_-]{8,200}$/.test(payload.invoice_source_hash)) return bad("row_assertion_invoice_hash_invalid");
    if (!isInt(payload.row_index, 0, 100_000)) return bad("row_assertion_row_index_invalid");
    if (payload.row_key !== `${payload.invoice_source_hash}:${payload.row_index}`) return bad("row_assertion_row_key_mismatch");
    if (entityUuid !== rowAssertionEntityUuid(payload.row_key, payload.product_uuid, payload.invoice_source_hash)) {
      return bad("row_assertion_entity_uuid_mismatch");
    }
    // Solo identità applicata affidabile: candidato/suggerito/shadow mai persistiti.
    if (payload.mode !== "on" || payload.reliable !== true || payload.applied !== true) return bad("row_assertion_not_reliable_applied");
    if (!inEnum(payload.match_status, ["confirmed", "auto_high"]) || payload.match_band !== payload.match_status) return bad("row_assertion_match_invalid");
    if (payload.identity_state !== "confirmed" || payload.product_status !== "active") return bad("row_assertion_identity_invalid");
    if (payload.contract_version !== "product-identity-v1") return bad("row_assertion_contract_invalid");
    if (!isText(payload.match_method, 80) || !isText(payload.supplier_code, 160) || !isText(payload.supplier_code_normalized, 160)) return bad("row_assertion_fields_invalid");
    if ((payload.supplier_code == null) !== (payload.supplier_code_normalized == null)) return bad("row_assertion_supplier_code_pair_invalid");
    if (typeof payload.supplier_code === "string" &&
        normalizeSupplierCode(payload.supplier_code) !== payload.supplier_code_normalized) {
      return bad("row_assertion_supplier_code_normalized_mismatch");
    }
    if (payload.match_score != null && !isFiniteNumber(payload.match_score, 0, 1)) return bad("row_assertion_score_invalid");
    return null;
  }
  return "entity_type_unsupported";
}

const PAYLOAD_FIELDS: Record<string, Set<string>> = {
  product: new Set(["product_uuid", "canonical_name", "normalized_name", "category", "subcategory", "brand", "flavor", "content_quantity", "content_unit", "pieces_per_pack", "sale_unit", "base_unit", "status", "merged_into_uuid", "identity_state", "referenced_by_confirmed", "source"]),
  alias: new Set(["alias_uuid", "product_uuid", "scope", "supplier_key", "supplier_key_weak", "description", "normalized", "supplier_code", "supplier_code_normalized", "status", "method", "decided_by", "decided_at", "valid_from", "valid_to"]),
  relationship: new Set(["relationship_uuid", "source_uuid", "target_uuid", "relation_type", "status", "method", "decided_by", "decided_at"]),
  decision: new Set(["decision_uuid", "idempotency_key", "action", "actor", "source_key", "product_uuid", "related_product_uuid", "alias_uuid", "before_summary", "after_summary", "undo_of_uuid", "conflict_id"]),
  config: new Set(["product_uuid", "display_name", "manufacturer", "category", "subcategory", "pieces_per_pack", "normalization_unit"]),
  tracking: new Set(["product_uuid", "enabled"]),
  row_assertion: new Set(["row_key", "invoice_source_hash", "row_index", "product_uuid", "mode", "reliable", "applied", "match_status", "match_band", "match_method", "match_score", "identity_state", "product_status", "contract_version", "supplier_code", "supplier_code_normalized"]),
};

export function validateIdentitySyncBatch(
  body: unknown,
  authenticatedActor: string,
  rawRequestBytes?: number,
): IdentitySyncValidation {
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
  // Byte reali del body ricevuto se il gateway li fornisce: includono
  // envelope auth/azione, quindi margine dichiarato di 8 KB sul cap batch.
  // Senza raw: byte UTF-8 della serializzazione canonica del batch.
  const batchBytes = rawRequestBytes === undefined
    ? byteLength(body)
    : Math.max(0, rawRequestBytes - 8_192);
  if (batchBytes > IDENTITY_SYNC_MAX_BATCH_BYTES) return failBatch("batch_too_large");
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
    if (!isTimestamp(raw.occurred_at)) { reject("occurred_at_invalid", extra); continue; }
    if (!isRecord(raw.payload)) { reject("payload_not_object", extra); continue; }
    extra += extraCount(raw.payload, PAYLOAD_FIELDS[raw.entity_type]);
    const { payload: _payload, ...envelope } = raw;
    const forbidden = forbiddenKey(envelope) ?? forbiddenKey(raw.payload);
    if (forbidden) { reject(forbidden, extra); continue; }
    if (raw.entity_type === "decision" && typeof raw.payload.actor === "string" &&
        raw.payload.actor.trim().toLowerCase() !== actor) { reject("actor_mismatch", extra); continue; }
    const payloadError = validatePayload(raw.entity_type, raw.entity_uuid, raw.change_type, raw.base_revision, raw.payload);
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
