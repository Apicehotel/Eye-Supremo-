// Contratto identity-sync-v1: validazione fail-closed C1 + push C2.
// Nessuna fusione automatica, nessun last-writer-wins; pull C3, resolve C4.
export const IDENTITY_SYNC_CONTRACT = "identity-sync-v1";
export const IDENTITY_SYNC_MAX_EVENTS = 200;
export const IDENTITY_SYNC_MAX_BATCH_BYTES = 1_000_000;
export const IDENTITY_SYNC_MAX_EVENT_BYTES = 8_192;
// Cap dichiarato anti-esplosione globale per push (non per prodotto): al
// massimo 20 proposte duplicate_product aperte in un batch; oltre il cap la
// risposta dichiara duplicate_candidates_truncated, senza aprire conflitti.
export const IDENTITY_SYNC_MAX_DUPLICATE_CANDIDATES = 20;
// Recoverable: massimo 8 riapplicazioni gateway per event_uuid+contenuto;
// backoff esponenziale dal secondo tentativo, dichiarato retry_after_seconds.
export const IDENTITY_SYNC_MAX_RECOVERABLE_ATTEMPTS = 8;
export const IDENTITY_SYNC_RETRY_AFTER_SECONDS = 5;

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
const byteLength = (v: unknown): number => {
  try { return new TextEncoder().encode(JSON.stringify(v) ?? "").length; }
  catch { return Number.MAX_SAFE_INTEGER; }
};
const hasLoneSurrogate = (v: string): boolean => {
  for (let i = 0; i < v.length; i++) {
    const code = v.charCodeAt(i);
    if (code >= 0xd800 && code <= 0xdbff) {
      const next = v.charCodeAt(i + 1);
      if (!(next >= 0xdc00 && next <= 0xdfff)) return true;
      i++;
    } else if (code >= 0xdc00 && code <= 0xdfff) return true;
  }
  return false;
};
// Struttura JSON bounded iterativa: surrogate/deep/huge/cicli fail-closed
// prima di JSON.stringify, forbidden scan ricorsivo o digest.
const boundedStructure = (
  value: unknown, maxDepth: number, maxNodes: number,
  maxString = 1_000_000,
): boolean => {
  const stack: Array<[unknown, number, boolean]> = [[value, 0, false]];
  const path = new Set<object>();
  let nodes = 0;
  while (stack.length) {
    const [item, depth, exiting] = stack.pop()!;
    if (exiting) { path.delete(item as object); continue; }
    nodes += 1;
    if (nodes > maxNodes || depth > maxDepth) return false;
    if (typeof item === "string") {
      if (item.length > maxString || hasLoneSurrogate(item)) return false;
    } else if (Array.isArray(item) || isRecord(item)) {
      if (path.has(item)) return false;
      path.add(item);
      stack.push([item, depth, true]);
      if (Array.isArray(item)) {
        for (const child of item) stack.push([child, depth + 1, false]);
      } else {
        for (const [key, child] of Object.entries(item)) {
          if (key.length > 256 || hasLoneSurrogate(key)) return false;
          stack.push([child, depth + 1, false]);
        }
      }
    } else if (item !== null && typeof item !== "boolean" &&
               typeof item !== "number") return false;
    else if (typeof item === "number" && !Number.isFinite(item)) return false;
  }
  return true;
};
const isUuid = (v: unknown): v is string =>
  typeof v === "string" &&
  /^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i.test(v) &&
  v.toLowerCase() !== "00000000-0000-0000-0000-000000000000" &&
  v.toLowerCase() !== "ffffffff-ffff-ffff-ffff-ffffffffffff";
const lowerUuid = (v: unknown): unknown =>
  typeof v === "string" && isUuid(v) ? v.toLowerCase() : v;
const isInt = (v: unknown, min: number, max: number): v is number =>
  typeof v === "number" && Number.isInteger(v) && v >= min && v <= max;
const isFiniteNumber = (v: unknown, min: number, max: number): v is number =>
  typeof v === "number" && Number.isFinite(v) && v >= min && v <= max &&
  Math.abs(v * 10000 - Math.round(v * 10000)) < 1e-6;
// Lunghezze testo in code point, come producer Python (len) e
// char_length Postgres: 61 emoji = 61, non 122 unita' UTF-16.
const codePointLength = (v: string): number => [...v].length;
const sliceCodePoints = (v: string, max: number): string =>
  [...v].slice(0, max).join("");
const isText = (v: unknown, max: number, required = false): boolean =>
  v === null || v === undefined
    ? !required
    : typeof v === "string" && v.trim().length >= (required ? 1 : 0) &&
      codePointLength(v) <= max &&
      !/[\x00-\x1f\x7f-\x9f\p{Cf}]/u.test(v) &&
      !/[^\S ]/u.test(v) && !hasLoneSurrogate(v) &&
      !/^[=+\-@|%]/.test(v.trim());
// Actor canonica unica producer/gateway: trim+lower, 1..120 code point,
// niente Cc/Cf (C1 incluso), surrogate o prefisso formula. Non-stringa
// non viene mai coercita a identità.
const canonicalActor = (v: unknown): string | null => {
  if (typeof v !== "string" || hasLoneSurrogate(v)) return null;
  const actor = v.trim().toLowerCase();
  if (!actor || codePointLength(actor) > 120 || /^[=+\-@|%]/.test(actor) ||
      /[\p{Cc}\p{Cf}]/u.test(actor) || /[^\S ]/u.test(actor)) return null;
  return actor;
};
const isCanonicalActorField = (v: unknown, required = false): boolean =>
  v === null || v === undefined ? !required : canonicalActor(v) === v;
const isMethod = (v: unknown): boolean =>
  v === null || v === undefined ||
  (typeof v === "string" && /^[a-z0-9_:-]{1,80}$/.test(v));
const isRealDate = (y: number, m: number, d: number): boolean => {
  if (m < 1 || m > 12 || d < 1 || d > 31) return false;
  const dt = new Date(Date.UTC(y, m - 1, d));
  return dt.getUTCFullYear() === y && dt.getUTCMonth() === m - 1 && dt.getUTCDate() === d;
};
const isDate = (v: unknown): boolean => {
  if (v === null || v === undefined) return true;
  if (typeof v !== "string") return false;
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v);
  return !!m && +m[1] >= 1900 && +m[1] <= 2100 && isRealDate(+m[1], +m[2], +m[3]);
};
const isTimestamp = (v: unknown): boolean => {
  if (typeof v !== "string") return false;
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$/.exec(v);
  if (!m || +m[1] < 2000 || +m[1] > 2100 || !isRealDate(+m[1], +m[2], +m[3])) return false;
  if (+m[4] > 23 || +m[5] > 59 || +m[6] > 59) return false;
  if (m[8] !== "Z") {
    const [oh, om] = m[8].slice(1).split(":").map(Number);
    if (oh > 14 || om > 59 || (oh === 14 && om !== 0)) return false;
  }
  const parsed = Date.parse(v);
  return !Number.isNaN(parsed) && parsed >= Date.UTC(2000, 0, 1) &&
    parsed <= Date.now() + 24 * 60 * 60 * 1000;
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
    // Prefissi legittimi non autoritativi: locale/locality/localization
    // non sono id locali ne' autorita' locale autodichiarata.
    if (["locale", "locality", "localization", "localizationunit",
         "localtime", "legacygroup", "legacyimport"].includes(nk)) {
      const found = forbiddenKey(item, depth + 1);
      if (found) return found;
      continue;
    }
    if (
      FORBIDDEN_NORMALIZED_KEYS.has(nk) || nk.includes("override") ||
      nk.includes("authoritative") || nk.startsWith("local") ||
      nk.endsWith("productid") || nk.endsWith("supplierid") ||
      nk.endsWith("aliasid") || nk.endsWith("decisionid") ||
      nk.endsWith("invoiceid") || nk.endsWith("rowid")
    ) {
      let safeKey = key.toLowerCase().replace(/[^a-z0-9_]/g, "_").slice(0, 80);
      if (!/^[a-z]/.test(safeKey)) safeKey = `field_${safeKey}`.slice(0, 80);
      return `forbidden_field:${safeKey}`;
    }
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
  status: (v) => inEnum(v, ["active", "archived", "merged", "confirmed", "rejected", "superseded", "expired", "suggested"]),
  identity_state: (v) => inEnum(v, ["confirmed", "provisional", "legacy"]),
  match_status: (v) => inEnum(v, ["confirmed", "auto_high", "suggested", "conflict", "rejected", "superseded", "expired", "unmatched"]),
  match_band: (v) => inEnum(v, ["confirmed", "auto_high", "suggested_high", "suggested_medium", "suggested_low", "variant_candidate", "conflict", "unmatched"]),
  relation_type: (v) => inEnum(v, ["variant_of", "not_same"]),
  scope: (v) => inEnum(v, ["global", "supplier"]),
  action: (v) => typeof v === "string" && Object.hasOwn(IDENTITY_SYNC_DECISION_ACTIONS, v),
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
    Object.hasOwn(SUMMARY_FIELDS, key) && (item === null || SUMMARY_FIELDS[key](item))
  );
}

export function canonicalIdentityText(v: string): string {
  // Speculare a normalize_text producer: NFKD, solo ASCII, lower, spazi.
  return v.normalize("NFKD").replace(/[^\x00-\x7F]/g, "").toLowerCase()
    .replace(/[^a-z0-9]+/g, " ").trim().replace(/\s+/g, " ");
}
function validPartitaIva(v: string): boolean {
  if (!/^\d{11}$/.test(v) || v === "00000000000") return false;
  let total = 0;
  for (let i = 0; i < 10; i++) {
    let d = Number(v[i]);
    if (i % 2) { d *= 2; if (d > 9) d -= 9; }
    total += d;
  }
  return (10 - total % 10) % 10 === Number(v[10]);
}
function validCodiceFiscale(v: string): boolean {
  if (/^\d{11}$/.test(v)) return validPartitaIva(v);
  if (!/^[A-Z]{6}\d{2}[A-EHLMPRST]\d{2}[A-Z]\d{3}[A-Z]$/.test(v)) return false;
  const odd: Record<string, number> = {};
  "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ".split("").forEach((c, i) => {
    odd[c] = [1,0,5,7,9,13,15,17,19,21,2,4,18,20,11,3,6,8,12,14,16,10,22,25,24,23][i];
  });
  let total = 0;
  for (let i = 0; i < 15; i++) {
    const c = v[i];
    total += i % 2 === 0 ? odd[c] : (/\d/.test(c) ? Number(c) : c.charCodeAt(0) - 65);
  }
  return String.fromCharCode(65 + total % 26) === v[15];
}
export function validStrongSupplierKey(v: string): boolean {
  return validPartitaIva(v) || validCodiceFiscale(v);
}
function validatePayload(entityType: string, entityUuidRaw: string, changeType: string, baseRevision: number, payloadRaw: Record<string, unknown>): string | null {
  const bad = (code: string) => code;
  const entityUuid = entityUuidRaw.toLowerCase();
  const payload = Object.fromEntries(Object.entries(payloadRaw).map(([k, v]) =>
    [k, k.endsWith("_uuid") ? lowerUuid(v) : v]));
  if (entityType === "product") {
    if (payload.product_uuid !== entityUuid || !isUuid(payload.product_uuid)) return bad("product_uuid_mismatch");
    if (!isText(payload.canonical_name, 500, true) || !isText(payload.normalized_name, 500, true)) return bad("product_name_invalid");
    if (payload.normalized_name !== canonicalIdentityText(String(payload.canonical_name))) return bad("product_normalized_name_not_canonical");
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
    if (!isText(payload.source, 80) || payload.source === "local") return bad("product_source_invalid");
    if (payload.identity_state === "confirmed" && payload.source != null &&
        !["review_queue", "human_review", "legacy_product", "legacy_group"].includes(String(payload.source))) {
      return bad("product_source_provenance_invalid");
    }
    return null;
  }
  if (entityType === "alias") {
    if (payload.alias_uuid !== entityUuid || !isUuid(payload.alias_uuid) || !isUuid(payload.product_uuid)) return bad("alias_uuid_invalid");
    if (!inEnum(payload.scope, ["global", "supplier"])) return bad("alias_scope_invalid");
    if (payload.scope === "supplier" && !isText(payload.supplier_key, 160, true)) return bad("alias_supplier_key_required");
    if (payload.scope === "global" && payload.supplier_key != null) return bad("alias_global_supplier_key_unexpected");
    if (payload.supplier_key_weak !== undefined && typeof payload.supplier_key_weak !== "boolean") return bad("alias_supplier_key_weak_invalid");
    // Weak è derivato dalla forma canonica, mai autodichiarato: name: è
    // debole, P.IVA/CF con checksum valido è forte, altro è rifiutato.
    if (payload.scope === "global" && payload.supplier_key_weak === true) return bad("alias_global_supplier_key_weak_invalid");
    if (payload.scope === "supplier") {
      const key = String(payload.supplier_key);
      const weak = key.startsWith("name:");
      if (weak) {
        const name = key.slice(5);
        const legal = new Set(["srl", "spa", "snc", "sas", "ss", "scarl", "coop", "ltd", "gmbh", "bv", "sa", "sarl", "srls", "sapa", "unipersonale", "cooperativa", "eurl", "nv", "limited", "inc", "llc", "plc", "oy", "ab", "sl", "slu"]);
        const tokens = name.split(" ");
        if (!name || name !== canonicalIdentityText(name) || legal.has(tokens[tokens.length - 1]) ||
            name.endsWith(" soc coop") || name.endsWith(" cooperativa sociale") ||
            name.endsWith(" e c")) return bad("alias_supplier_key_not_canonical");
      }
      if (!weak && !validStrongSupplierKey(key)) return bad("alias_supplier_key_strong_invalid");
      if ((payload.supplier_key_weak ?? false) !== weak) return bad("alias_supplier_key_weak_mismatch");
    }
    if (!isText(payload.description, 1000, true) || !isText(payload.normalized, 1000, true)) return bad("alias_description_invalid");
    if (payload.normalized !== canonicalIdentityText(String(payload.description))) return bad("alias_normalized_not_canonical");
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
    if (!isMethod(payload.method) || !isCanonicalActorField(payload.decided_by)) return bad("alias_decision_fields_invalid");
    if (["confirmed", "rejected"].includes(String(payload.status)) &&
        (!isCanonicalActorField(payload.decided_by, true) ||
         ["system", "matcher", "unknown"].includes(String(payload.decided_by)) ||
         !["human", "human_review", "review_queue", "legacy_group", "legacy_import"].includes(String(payload.method ?? "")))) {
      return bad("alias_provenance_invalid");
    }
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
    if (!isMethod(payload.method) || !isCanonicalActorField(payload.decided_by)) return bad("relationship_decision_fields_invalid");
    if (payload.status === "confirmed" &&
        (!isCanonicalActorField(payload.decided_by, true) ||
         ["system", "matcher", "unknown"].includes(String(payload.decided_by)) ||
         !["human", "human_review", "review_queue", "legacy_group", "legacy_import"].includes(String(payload.method ?? "")))) {
      return bad("relationship_provenance_invalid");
    }
    if (payload.decided_at != null && !isTimestamp(payload.decided_at)) return bad("relationship_decided_at_invalid");
    return null;
  }
  if (entityType === "decision") {
    if (payload.decision_uuid !== entityUuid || !isUuid(payload.decision_uuid)) return bad("decision_uuid_invalid");
    if (typeof payload.action !== "string" || !Object.hasOwn(IDENTITY_SYNC_DECISION_ACTIONS, payload.action)) return bad("decision_action_invalid");
    if (!isCanonicalActorField(payload.actor, true) ||
        ["system", "matcher", "unknown"].includes(String(payload.actor))) {
      return bad("decision_fields_invalid");
    }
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
    if (["confirm_same", "assign_cluster", "create_product_assign", "mark_different"].includes(payload.action) &&
        !isUuid(payload.product_uuid) && !isUuid(payload.alias_uuid)) return bad("decision_reference_required");
    if (payload.action === "mark_variants" &&
        (!isUuid(payload.product_uuid) || !isUuid(payload.related_product_uuid) ||
         payload.product_uuid === payload.related_product_uuid)) return bad("decision_variant_target_invalid");
    if (!validateSummary(payload.before_summary) || !validateSummary(payload.after_summary)) return bad("decision_summary_invalid");
    // Cross-check summary senza rompere retarget legittimi: before puo'
    // riferire il prodotto precedente; after/action/conflict devono invece
    // coincidere coi riferimenti dichiarati nella decisione, se presenti.
    for (const summary of [payload.before_summary, payload.after_summary]) {
      if (isRecord(summary)) {
        if (summary.action != null && summary.action !== payload.action) return bad("decision_summary_action_mismatch");
        if (summary.conflict_id != null && summary.conflict_id !== payload.conflict_id) return bad("decision_summary_conflict_mismatch");
        if (summary === payload.after_summary) {
          for (const field of ["product_uuid", "related_product_uuid", "alias_uuid"] as const) {
            const ref = summary[field];
            if (ref != null && ![payload.product_uuid,
                payload.related_product_uuid, payload.alias_uuid]
                .some((candidate) => candidate != null &&
                  String(candidate).toLowerCase() === String(ref).toLowerCase())) {
              return bad(`decision_summary_${field}_mismatch`);
            }
          }
        }
      }
    }
    if (isRecord(payload.after_summary)) {
      for (const field of ["product_uuid", "related_product_uuid"] as const) {
        const summaryRef = payload.after_summary[field];
        if (summaryRef != null && payload[field] != null &&
            String(summaryRef).toLowerCase() !== String(payload[field]).toLowerCase()) {
          return bad(`decision_summary_${field}_mismatch`);
        }
      }
    }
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
    if (!isMethod(payload.match_method) || !isText(payload.supplier_code, 160) || !isText(payload.supplier_code_normalized, 160)) return bad("row_assertion_fields_invalid");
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

export function sanitizedIdentityEvent(event: Record<string, unknown>): Record<string, unknown> {
  const entityType = String(event.entity_type);
  const allowed = Object.hasOwn(PAYLOAD_FIELDS, entityType)
    ? PAYLOAD_FIELDS[entityType] : new Set<string>();
  const payload = isRecord(event.payload)
    ? Object.fromEntries(Object.entries(event.payload)
        .filter(([key, value]) => allowed.has(key) && value !== null)
        .map(([key, value]) => [key, key.endsWith("_uuid") ? lowerUuid(value) : value]))
    : {};
  if (isRecord(payload.before_summary)) {
    payload.before_summary = Object.fromEntries(
      Object.entries(payload.before_summary).filter(([key, value]) => Object.hasOwn(SUMMARY_FIELDS, key) && value !== null)
        .map(([key, value]) => [key, key.endsWith("_uuid") ? lowerUuid(value) : value]));
  }
  if (isRecord(payload.after_summary)) {
    payload.after_summary = Object.fromEntries(
      Object.entries(payload.after_summary).filter(([key, value]) => Object.hasOwn(SUMMARY_FIELDS, key) && value !== null)
        .map(([key, value]) => [key, key.endsWith("_uuid") ? lowerUuid(value) : value]));
  }
  return {
    contract_version: event.contract_version, event_uuid: lowerUuid(event.event_uuid),
    device_id: lowerUuid(event.device_id), device_counter: event.device_counter,
    entity_type: event.entity_type, entity_uuid: lowerUuid(event.entity_uuid),
    change_type: event.change_type, base_revision: event.base_revision,
    actor: canonicalActor(event.actor) ?? event.actor,
    occurred_at: event.occurred_at, payload,
  };
}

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
  const eventExtra = (event: unknown): number => {
    if (!isRecord(event)) return 0;
    let extra = extraCount(event, ENVELOPE_FIELDS);
    if (isRecord(event.payload)) {
      extra += typeof event.entity_type === "string" &&
          ENTITY_TYPES.has(event.entity_type)
        ? extraCount(event.payload, PAYLOAD_FIELDS[event.entity_type])
        : Object.keys(event.payload).length;
      if (event.entity_type === "decision") {
        for (const summary of [event.payload.before_summary,
                               event.payload.after_summary]) {
          if (isRecord(summary)) extra += Object.keys(summary).filter(
            (key) => !Object.hasOwn(SUMMARY_FIELDS, key)).length;
        }
      }
    }
    return extra;
  };
  const failBatch = (code: string): IdentitySyncValidation => {
    const events = isRecord(body) && Array.isArray(body.events) ? body.events : [];
    const bodyExtra = isRecord(body) ? Object.keys(body).filter((key) =>
      !["contract_version", "device_id", "device_secret", "events",
        "action", "username", "pin"].includes(key)).length : 0;
    const results = events.map((event: unknown) => {
      const extra = eventExtra(event);
      return {
        event_uuid: isRecord(event) && typeof event.event_uuid === "string"
          ? event.event_uuid.toLowerCase() : null,
        status: "rejected" as const, code, extra_fields_ignored: extra,
      };
    });
    return {
      ...base, ok: false, code, results, accepted: 0,
      rejected: results.length,
      extra_fields_ignored: bodyExtra +
        results.reduce((sum, r) => sum + r.extra_fields_ignored, 0),
    };
  };
  if (!isRecord(body)) return failBatch("batch_not_object");
  if (Array.isArray(body.events) &&
      (body.events.length < 1 || body.events.length > IDENTITY_SYNC_MAX_EVENTS)) {
    return failBatch("events_count_invalid");
  }
  if (!boundedStructure({ ...body, events: [] }, 8, 20_000)) {
    return failBatch("payload_too_deep");
  }
  const bodyForbidden = forbiddenKey(Object.fromEntries(
    Object.entries(body).filter(([key]) =>
      !["events", "action", "username", "pin", "device_secret"].includes(key))));
  if (bodyForbidden) return failBatch(bodyForbidden);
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
  const actor = canonicalActor(authenticatedActor);
  if (!actor) return failBatch("actor_invalid");
  const seenEvents = new Set<string>();
  let lastCounter = 0;
  const results: IdentitySyncEventResult[] = [];
  let extraTotal = Object.keys(body).filter((key) =>
    !["contract_version", "device_id", "device_secret", "events", "action", "username", "pin"].includes(key)).length;
  for (const raw of body.events) {
    const eventUuid = isRecord(raw) && typeof raw.event_uuid === "string"
      ? raw.event_uuid.toLowerCase() : null;
    const reject = (code: string, extra = 0) => {
      extraTotal += extra;
      results.push({ event_uuid: eventUuid, status: "rejected", code, extra_fields_ignored: extra });
    };
    if (!isRecord(raw)) { reject("event_not_object"); continue; }
    if (!boundedStructure(raw, 6, 512)) {
      reject("payload_too_deep"); continue;
    }
    if (byteLength(raw) > IDENTITY_SYNC_MAX_EVENT_BYTES) { reject("event_too_large"); continue; }
    const extra = eventExtra(raw);
    if (raw.contract_version !== IDENTITY_SYNC_CONTRACT) { reject("contract_unsupported", extra); continue; }
    if (!isUuid(raw.event_uuid)) { reject("event_uuid_invalid", extra); continue; }
    if (seenEvents.has(String(raw.event_uuid).toLowerCase())) { reject("event_uuid_duplicate_in_batch", extra); continue; }
    seenEvents.add(String(raw.event_uuid).toLowerCase());
    if (!isUuid(raw.device_id) || String(raw.device_id).toLowerCase() !== String(body.device_id).toLowerCase()) { reject("device_id_mismatch", extra); continue; }
    if (!isInt(raw.device_counter, 1, Number.MAX_SAFE_INTEGER)) { reject("device_counter_invalid", extra); continue; }
    if (raw.device_counter <= lastCounter) { reject("device_counter_not_increasing", extra); continue; }
    lastCounter = raw.device_counter;
    if (typeof raw.entity_type !== "string" || !ENTITY_TYPES.has(raw.entity_type)) { reject("entity_type_unsupported", extra); continue; }
    if (!isUuid(raw.entity_uuid)) { reject("entity_uuid_invalid", extra); continue; }
    if (typeof raw.change_type !== "string" || !CHANGE_TYPES[raw.entity_type].has(raw.change_type)) { reject("change_type_invalid", extra); continue; }
    if (!isInt(raw.base_revision, 0, Number.MAX_SAFE_INTEGER)) { reject("base_revision_invalid", extra); continue; }
    // L'autorità è l'utente autenticato, mai l'actor autodichiarato:
    // envelope solo forma canonica esatta producer.
    if (!isCanonicalActorField(raw.actor, true) || raw.actor !== actor) { reject("actor_mismatch", extra); continue; }
    if (!isTimestamp(raw.occurred_at)) { reject("occurred_at_invalid", extra); continue; }
    if (!isRecord(raw.payload)) { reject("payload_not_object", extra); continue; }
    const { payload: _payload, ...envelope } = raw;
    const forbidden = forbiddenKey(envelope) ?? forbiddenKey(raw.payload);
    if (forbidden) { reject(forbidden, extra); continue; }
    if (raw.entity_type === "decision" && raw.payload.actor !== actor) {
      reject("actor_mismatch", extra); continue;
    }
    const payloadError = validatePayload(raw.entity_type, raw.entity_uuid, raw.change_type, raw.base_revision, raw.payload);
    if (payloadError) { reject(payloadError, extra); continue; }
    extraTotal += extra;
    results.push({ event_uuid: eventUuid, status: "accepted", code: "valid_dry_run", extra_fields_ignored: extra });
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
  "identity_register_device", "identity_revoke_device",
  "identity_transfer_primary", "identity_push", "identity_pull",
  "identity_snapshot", "identity_conflicts", "identity_shadow_check",
  "identity_catalog_refresh",
]);
export type IdentityRateEntry = { windowStart: number; count: number };
// Rate identità dichiarato: shadow 120/min, altre azioni 60/min.
// Mappa piena: purge scaduti poi evict oldest, mai blocco permanente nuovi.
export function identityRateRetryAfter(
  entries: Map<string, IdentityRateEntry>, key: string, action: string,
  now = Date.now(),
): number {
  const limit = action === "identity_shadow_check" ? 120 : 60;
  const entry = entries.get(key);
  if (!entry || now - entry.windowStart >= 60_000) {
    if (entries.size >= 10_000) {
      for (const [k, v] of entries) {
        if (now - v.windowStart >= 60_000) entries.delete(k);
      }
      if (entries.size >= 10_000) {
        let oldestKey: string | undefined;
        let oldestStart = Number.POSITIVE_INFINITY;
        for (const [k, v] of entries) {
          if (v.windowStart < oldestStart) {
            oldestStart = v.windowStart;
            oldestKey = k;
          }
        }
        if (oldestKey) entries.delete(oldestKey);
      }
    }
    entries.set(key, { windowStart: now, count: 1 });
    return 0;
  }
  entry.count += 1;
  return entry.count > limit
    ? Math.max(1, Math.ceil((60_000 - (now - entry.windowStart)) / 1000))
    : 0;
}
export const identitySyncEnabled = (value: string | undefined): boolean =>
  String(value ?? "").trim().toLowerCase() === "true";

// ---------------------------------------------------------------------------
// C2: push persistente + registrazione dispositivo.
// Una transazione per batch, savepoint per evento, esito per evento.
// Nessuna fusione automatica/LWW: divergenze -> conflitto aperto esplicito,
// ambito fail-closed finché C4 non fornisce risoluzione UI. Il pull è C3.
// ---------------------------------------------------------------------------
export type IdentityPushResult = {
  event_uuid: string | null;
  status: "accepted" | "duplicate" | "conflict" | "rejected";
  code: string;
  seq?: number;
  revision?: number;
  conflict_id?: number;
  retry_after_seconds?: number;
  recoverable_attempts?: number;
  recoverable_cap_exceeded?: boolean;
  duplicate_candidate_count?: number;
  duplicate_candidates_truncated?: boolean;
  extra_fields_ignored: number;
};
export type IdentityPushResponse = {
  ok: boolean;
  code: string;
  contract_version: string;
  server_contract_versions: string[];
  dry_run: boolean;
  persisted: boolean;
  results: IdentityPushResult[];
  accepted: number;
  duplicate: number;
  conflict: number;
  rejected: number;
  extra_fields_ignored: number;
  last_acked_seq: number;
  retry_after_seconds?: number;
  duplicate_candidates_truncated?: boolean;
};

// Classificatore DB condiviso gateway/index: solo veri vincoli sui dati
// producono outcome stabile; infra/schema/privilegi/sconosciuti sono 503
// senza outcome. outcome_unknown e' riservato al commit ambiguo.
export type IdentityDbErrorClass =
  "data_constraint" | "temporarily_unavailable" | "outcome_unknown";
export class IdentityGatewayUnavailableError extends Error {
  code: string;
  constructor(code: "temporarily_unavailable" | "outcome_unknown") {
    super(code);
    this.name = "IdentityGatewayUnavailableError";
    this.code = code;
  }
}
const IDENTITY_DATA_CONSTRAINT_CODES = new Set([
  "23502", "23503", "23505", "23511", "23514", "23P01",
  "22001", "22003", "22007", "22008", "22P02",
]);
export function classifyIdentityDbError(error: unknown): IdentityDbErrorClass {
  const code = String((error as any)?.code || "");
  if (code === "outcome_unknown" ||
      error instanceof IdentityGatewayUnavailableError &&
      error.code === "outcome_unknown") return "outcome_unknown";
  if (IDENTITY_DATA_CONSTRAINT_CODES.has(code)) {
    return "data_constraint";
  }
  // 08 connessione, 40 rollback/serializzazione, 42 schema/privilegi,
  // 53 risorse, 55 lock, 57/58 sistema, XX interno e ogni errore senza
  // codice DB riconosciuto: mai outcome stabile, retry 503.
  return "temporarily_unavailable";
}
export const isIdentityDataConstraint = (error: unknown): boolean =>
  classifyIdentityDbError(error) === "data_constraint";

// Vocabolario outcome esatto status x codice: solo codici che il gateway
// registra davvero come outcome in C2. Niente regex di suffisso: un seed
// invented_missing/invented_invalid/forbidden_field:* o una combo mai
// emessa (alias_uuid_invalid come conflict) e' incoerente fail-closed.
// I template validator sono espansi nelle forme esatte emesse.
const OUTCOME_ACCEPTED_CODES = new Set([
  "accepted", "accepted_existing_content", "accepted_duplicate_candidate",
]);
const OUTCOME_DUPLICATE_CODES = new Set([
  "duplicate_event", "duplicate_content", "duplicate_decision",
  "duplicate_idempotency_key",
]);
const OUTCOME_CONFLICT_CODES = new Set([
  "alias_target_divergent", "duplicate_alias_semantic",
  "relationship_contradictory", "duplicate_relationship_semantic",
  "relationship_variant_cycle", "decision_idempotency_divergent",
  "decision_reference_missing", "decision_alias_incoherent",
  "decision_vs_decision", "undo_vs_later_decision", "archive_vs_confirm",
  "referenced_product_missing", "referenced_product_not_confirmed",
  "product_reference_provenance_unverified", "central_seed_incoherent",
  "base_revision_divergent", "base_revision_unknown",
  "identity_state_downgrade", "identity_state_upgrade_without_decision",
  "product_unmerge_suspended_until_c4",
  "product_unarchive_suspended_until_c4",
  "alias_terminal_resurrection_suspended_until_c4",
  "relationship_terminal_resurrection_suspended_until_c4",
  "alias_terminal_orphans_provisional", "supplier_key_weak",
  "db_unique_conflict", "dependency_missing_central",
  // Vocabolario recoverable condiviso producer/gateway (cap evidence
  // dedicata): missing specifici come conflict, mai come rejected.
  "duplicate_product_candidate",
  "alias_reference_missing", "relationship_reference_missing",
  "config_reference_missing", "tracking_reference_missing",
  "product_reference_missing",
]);
const OUTCOME_REJECTED_CODES = new Set([
  "event_too_large", "payload_too_deep",
  "row_assertion_suspended_until_c6", "decision_suspended_until_c4",
  "merge_suspended_until_c4", "decision_effect_suspended_until_c4",
  "device_counter_reused", "event_uuid_payload_mismatch",
  "decision_uuid_payload_mismatch", "conflict_not_open",
  // Validator payload (forme template espanse).
  "product_uuid_mismatch", "product_name_invalid",
  "product_normalized_name_not_canonical", "product_category_invalid",
  "product_subcategory_invalid", "product_brand_invalid",
  "product_flavor_invalid", "product_content_quantity_invalid",
  "product_pieces_invalid", "product_content_unit_invalid",
  "product_sale_unit_invalid", "product_base_unit_invalid",
  "product_status_invalid", "product_identity_state_invalid",
  "product_identity_not_confirmed",
  "product_referenced_by_confirmed_invalid",
  "product_change_status_mismatch", "product_merged_into_invalid",
  "product_merged_into_unexpected", "product_source_invalid",
  "product_source_provenance_invalid",
  "alias_uuid_invalid", "alias_scope_invalid",
  "alias_supplier_key_required", "alias_global_supplier_key_unexpected",
  "alias_supplier_key_weak_invalid",
  "alias_global_supplier_key_weak_invalid",
  "alias_supplier_key_not_canonical", "alias_supplier_key_strong_invalid",
  "alias_supplier_key_weak_mismatch", "alias_description_invalid",
  "alias_normalized_not_canonical", "alias_supplier_code_invalid",
  "alias_global_supplier_code_unexpected", "alias_supplier_code_pair_invalid",
  "alias_supplier_code_normalized_mismatch", "alias_status_not_syncable",
  "alias_terminal_without_base_revision", "alias_decision_fields_invalid",
  "alias_provenance_invalid", "alias_decided_at_invalid",
  "alias_validity_invalid", "alias_validity_order_invalid",
  "relationship_uuid_invalid", "relationship_endpoints_invalid",
  "relationship_type_invalid", "relationship_status_not_syncable",
  "relationship_terminal_without_base_revision",
  "relationship_decision_fields_invalid", "relationship_provenance_invalid",
  "relationship_decided_at_invalid",
  "decision_uuid_invalid", "decision_action_invalid",
  "decision_fields_invalid", "decision_idempotency_key_invalid",
  "decision_source_key_not_hashed", "decision_product_uuid_invalid",
  "decision_related_product_uuid_invalid", "decision_alias_uuid_invalid",
  "decision_undo_of_uuid_invalid", "decision_conflict_id_invalid",
  "decision_change_type_mismatch", "decision_undo_target_required",
  "decision_undo_target_unexpected", "decision_conflict_id_required",
  "decision_conflict_id_unexpected", "decision_product_uuid_required",
  "decision_merge_target_invalid", "decision_reference_required",
  "decision_variant_target_invalid", "decision_summary_invalid",
  "decision_summary_action_mismatch", "decision_summary_conflict_mismatch",
  "decision_summary_alias_mismatch", "decision_summary_alias_uuid_mismatch",
  "decision_summary_product_uuid_mismatch",
  "decision_summary_related_product_uuid_mismatch",
  "config_product_uuid_invalid", "config_name_invalid",
  "config_fields_invalid", "config_pieces_invalid",
  "tracking_product_uuid_invalid", "tracking_enabled_invalid",
  "row_assertion_key_invalid", "row_assertion_invoice_hash_invalid",
  "row_assertion_row_index_invalid", "row_assertion_row_key_mismatch",
  "row_assertion_entity_uuid_mismatch", "row_assertion_not_reliable_applied",
  "row_assertion_match_invalid", "row_assertion_identity_invalid",
  "row_assertion_contract_invalid", "row_assertion_fields_invalid",
  "row_assertion_supplier_code_pair_invalid",
  "row_assertion_supplier_code_normalized_mismatch",
  "row_assertion_score_invalid",
]);

type Sql = any;
const num = (v: unknown): number | null => v == null ? null : Number(v);
const txt = (v: unknown): string | null => v == null ? null : String(v);
const iso = (v: unknown): string | null => {
  if (v == null) return null;
  const d = v instanceof Date ? v : new Date(String(v));
  return Number.isNaN(d.getTime()) ? String(v) : d.toISOString().replace(/\.\d{3}Z$/, "Z");
};
const dateOnly = (v: unknown): string | null => v == null ? null : iso(v)?.slice(0, 10) ?? null;
async function sha256Hex(value: string): Promise<string> {
  return [...new Uint8Array(await crypto.subtle.digest(
    "SHA-256", new TextEncoder().encode(value)))]
    .map((byte) => byte.toString(16).padStart(2, "0")).join("");
}
function canonical(value: unknown): string {
  if (!boundedStructure(value, 8, 512)) return '"\u0000unbounded"';
  if (Array.isArray(value)) return `[${value.map(canonical).join(",")}]`;
  if (isRecord(value)) {
    return `{${Object.keys(value).sort().map((k) => `${JSON.stringify(k)}:${canonical(value[k] ?? null)}`).join(",")}}`;
  }
  return JSON.stringify(value ?? null);
}
// Confronto contenuto: campi assenti = null, numeri come numeri.
function samePayload(
  a: Record<string, unknown>, b: Record<string, unknown>,
  ignoreKeys: string[] = [],
): boolean {
  if (!boundedStructure(a, 6, 512) || !boundedStructure(b, 6, 512)) return false;
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  // Hash/confronto semantico: referenced_by_confirmed e' asserzione di
  // provenienza, supplier_key_weak false e assente sono lo stesso fatto.
  keys.delete("referenced_by_confirmed");
  for (const key of ignoreKeys) keys.delete(key);
  const normValue = (k: string, v: unknown): unknown => {
    if (k === "supplier_key_weak") return Boolean(v);
    if (k.endsWith("_uuid") && typeof v === "string") return v.toLowerCase();
    if ((k === "decided_at" || k === "occurred_at") && typeof v === "string") {
      return iso(v) ?? v;
    }
    if (isRecord(v)) {
      return Object.fromEntries(Object.entries(v)
        .filter(([, item]) => item !== null)
        .map(([key, item]) => [key, normValue(key, item)]));
    }
    return v ?? null;
  };
  const norm = (o: Record<string, unknown>) => Object.fromEntries([...keys].map((k) => [
    k, normValue(k, o[k]),
  ]));
  return canonical(norm(a)) === canonical(norm(b));
}
export function semanticIdentityEvent(
  event: Record<string, unknown>,
): Record<string, unknown> {
  const clean = sanitizedIdentityEvent(event);
  const payload = { ...(clean.payload as Record<string, unknown>) };
  delete payload.referenced_by_confirmed;
  if (clean.entity_type === "alias") {
    payload.supplier_key_weak = Boolean(payload.supplier_key_weak);
  }
  if (typeof payload.decided_at === "string") {
    payload.decided_at = iso(payload.decided_at) ?? payload.decided_at;
  }
  return { ...clean, payload };
}

function currentPayload(entityType: string, row: Record<string, unknown>): Record<string, unknown> {
  if (entityType === "product") return {
    product_uuid: lowerUuid(row.product_uuid), canonical_name: row.canonical_name,
    normalized_name: row.normalized_name, category: row.category, subcategory: row.subcategory,
    brand: row.brand, flavor: row.flavor, content_quantity: num(row.content_quantity),
    content_unit: row.content_unit, pieces_per_pack: num(row.pieces_per_pack),
    sale_unit: row.sale_unit, base_unit: row.base_unit, status: row.status,
    merged_into_uuid: lowerUuid(row.merged_into_uuid), identity_state: row.identity_state,
    referenced_by_confirmed: row.identity_state === "confirmed" ? true : undefined,
    source: row.source,
  };
  if (entityType === "alias") return {
    alias_uuid: lowerUuid(row.alias_uuid), product_uuid: lowerUuid(row.product_uuid), scope: row.scope,
    supplier_key: row.supplier_key, supplier_key_weak: row.supplier_key_weak ?? false,
    description: row.description, normalized: row.normalized,
    supplier_code: row.supplier_code, supplier_code_normalized: row.supplier_code_normalized,
    status: row.status, method: row.method, decided_by: row.decided_by,
    decided_at: iso(row.decided_at), valid_from: dateOnly(row.valid_from), valid_to: dateOnly(row.valid_to),
  };
  if (entityType === "relationship") return {
    relationship_uuid: lowerUuid(row.relationship_uuid), source_uuid: lowerUuid(row.source_uuid),
    target_uuid: lowerUuid(row.target_uuid), relation_type: row.relation_type, status: row.status,
    method: row.method, decided_by: row.decided_by, decided_at: iso(row.decided_at),
  };
  if (entityType === "config") return {
    product_uuid: lowerUuid(row.product_uuid), display_name: row.display_name,
    manufacturer: row.manufacturer, category: row.category, subcategory: row.subcategory,
    pieces_per_pack: num(row.pieces_per_pack), normalization_unit: row.normalization_unit,
  };
  if (entityType === "tracking") return { product_uuid: lowerUuid(row.product_uuid), enabled: row.enabled };
  return {};
}

async function openConflict(
  tx: Sql, conflictType: string, entityType: string, entityKey: string,
  incumbent: Record<string, unknown>, challenger: Record<string, unknown>,
): Promise<number> {
  let key = entityKey;
  if (key.length > 900) {
    const digest = [...new Uint8Array(await crypto.subtle.digest(
      "SHA-256", new TextEncoder().encode(key)))]
      .map((b) => b.toString(16).padStart(2, "0")).join("");
    key = `${key.slice(0, 830)}:${digest}`;
  }
  const nowIso = new Date().toISOString();
  const initialChallenger = {
    latest: challenger, challengers: [challenger],
    challenger_count: 1, first_challenger: challenger,
    latest_challenger: challenger,
    first_seen_at: nowIso, latest_seen_at: nowIso,
  };
  const inserted = await tx`
    insert into eye_supremo.eye_identity_conflicts
      (conflict_type, entity_type, entity_key, incumbent, challenger)
    values (${conflictType}, ${entityType}, ${key},
            ${tx.json(incumbent)}, ${tx.json(initialChallenger)})
    on conflict (conflict_type, entity_key) where status = 'open' do nothing
    returning conflict_id`;
  if (inserted[0]) return Number(inserted[0].conflict_id);
  const existing = await tx`
    select conflict_id, incumbent, challenger from eye_supremo.eye_identity_conflicts
    where conflict_type = ${conflictType} and entity_key = ${key}
      and status = 'open' limit 1 for update`;
  if (!existing[0]) throw new Error("conflict_open_race");
  const prior = existing[0].challenger as Record<string, unknown>;
  const priorList = Array.isArray(prior.challengers)
    ? prior.challengers
    : [isRecord(prior.latest) ? prior.latest : prior];
  const firstChallenger = isRecord(prior.first_challenger)
    ? prior.first_challenger : priorList[0] ?? challenger;
  const priorCount = Number(prior.challenger_count) > 0
    ? Number(prior.challenger_count) : priorList.length;
  // Evidence completa nei conteggi/first/latest; lista challenger cappata
  // agli ultimi 20 per non far esplodere il JSON del conflitto.
  const challengerEvidence = {
    latest: challenger,
    challengers: [...priorList, challenger].slice(-20),
    challenger_count: priorCount + 1,
    first_challenger: firstChallenger,
    latest_challenger: challenger,
    first_seen_at: typeof prior.first_seen_at === "string"
      ? prior.first_seen_at : nowIso,
    latest_seen_at: nowIso,
  };
  const priorIncumbent = existing[0].incumbent as Record<string, unknown>;
  const incumbentEvidence = canonical(priorIncumbent) === canonical(incumbent)
    ? priorIncumbent
    : { ...priorIncumbent, latest_incumbent: incumbent,
        incumbent_count: (Number(priorIncumbent.incumbent_count) > 0
          ? Number(priorIncumbent.incumbent_count) : 1) + 1 };
  await tx`
    update eye_supremo.eye_identity_conflicts
    set challenger = ${tx.json(challengerEvidence)},
        incumbent = ${tx.json(incumbentEvidence)}
    where conflict_id = ${existing[0].conflict_id} and status = 'open'`;
  return Number(existing[0].conflict_id);
}

// Apertura conflitto protetta: errore dati -> conflitto senza id ma loggato
// (solo codici/tipi, mai payload/segreti) e recuperabile; infra/schema/
// privilegi/sconosciuto -> 503 senza outcome stabile.
async function openConflictSafe(
  baseTx: Sql, type: string, entityType: string, entityKey: string,
  incumbent: Record<string, unknown>, challenger: Record<string, unknown>,
): Promise<number | undefined> {
  try {
    return await baseTx.savepoint((sp: Sql) =>
      openConflict(sp, type, entityType, entityKey, incumbent, challenger));
  } catch (error) {
    if (!isIdentityDataConstraint(error)) {
      throw new IdentityGatewayUnavailableError(
        classifyIdentityDbError(error) === "outcome_unknown"
          ? "outcome_unknown" : "temporarily_unavailable");
    }
    console.error("eye_identity_conflict_open_failed", {
      code: String((error as any)?.code || "data_constraint"),
      conflict_type: type, entity_type: entityType,
    });
    return undefined;
  }
}

const REFERENTE_METHODS = [
  "human", "human_review", "review_queue", "legacy_group", "legacy_import",
];
const REFERENTE_ACTIONS = [
  "confirm_same", "assign_cluster", "create_product_assign",
  "create_product", "mark_variants",
];
// Referente centrale gia' ackato: alias confirmed forte, provenienza umana/
// legacy, temporalmente valido oggi; oppure decisione confermante coerente
// (alias target/stato, summary, non annullata da undo). Una riga seed senza
// change log coerente NON e' ackata e non conta come referente: l'evidenza
// deve essere stata registrata dal gateway (change con revisione/payload
// coerenti con la riga centrale corrente).
async function centralReferenteEvidence(
  tx: Sql, productUuid: string, excludeAliasUuid?: string,
  since?: Date | null, until?: Date | null,
): Promise<boolean> {
  const today = new Date().toISOString().slice(0, 10);
  // Paging con bound dichiarato (alias 1000, decisioni 2000) e filtri
  // SQL di coerenza: righe seed invalide/incoerenti non nascondono il
  // referente valido oltre un limit arbitrario senza order.
  for (let offset = 0; offset < 1000; offset += 100) {
    const aliases = await tx`
      select a.*, c.payload as change_payload,
             c.actor as change_actor, c.device_id as change_device_id,
             c.event_uuid as change_event_uuid, c.seq as change_seq,
             c.revision as change_revision, c.change_type,
             c.base_revision as change_base_revision,
             c.device_counter as change_device_counter,
             c.created_at as change_created_at,
             dev.owner_actor as change_owner, dev.device_secret_hash,
             dev.revoked_at
      from eye_supremo.eye_identity_aliases a
      join lateral (
        select payload, actor, device_id, event_uuid, seq, revision,
               change_type, base_revision, device_counter, created_at
        from eye_supremo.eye_identity_changes
        where entity_type = 'alias' and entity_uuid = a.alias_uuid
          and revision = a.revision
        order by seq desc limit 1) c on true
      join eye_supremo.eye_identity_devices dev
        on dev.device_id = c.device_id
      join eye_supremo.eye_identity_event_outcomes o
        on o.event_uuid = c.event_uuid and o.device_id = c.device_id
       and o.device_counter = c.device_counter and o.seq = c.seq
       and o.revision = c.revision and o.actor = c.actor
       and o.status in ('accepted', 'duplicate')
      join eye_supremo.eye_identity_counter_ledger l
        on l.device_id = c.device_id and l.device_counter = c.device_counter
       and l.event_uuid = c.event_uuid and l.event_hash = o.event_hash
       and l.actor = c.actor
      where a.product_uuid = ${productUuid} and a.status = 'confirmed'
        and coalesce(a.supplier_key_weak, false) = false
        and a.method = any(${REFERENTE_METHODS})
        and a.decided_by is not null
        and char_length(a.decided_by) between 1 and 120
        and a.decided_by = lower(btrim(a.decided_by))
        and a.decided_by not in ('system', 'matcher', 'unknown')
        and a.decided_by !~ '^[=+\-@|]'
        and a.decided_by !~ '[[:cntrl:]\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]'
        and (a.valid_from is null or a.valid_from <= ${today}::date)
        and (a.valid_to is null or a.valid_to >= ${today}::date)
        and ((a.scope = 'global' and a.supplier_key is null
              and a.supplier_code is null
              and a.supplier_code_normalized is null)
             or (a.scope = 'supplier'
                 and (a.supplier_key ~ '^[0-9]{11}$'
                      or a.supplier_key ~
                         '^[A-Z]{6}[0-9]{2}[A-EHLMPRST][0-9]{2}[A-Z][0-9]{3}[A-Z]$')
                 and ((a.supplier_code is null)
                      = (a.supplier_code_normalized is null))))
        and (${excludeAliasUuid ?? null}::uuid is null
             or a.alias_uuid <> ${excludeAliasUuid ?? null}::uuid)
        and (${since ?? null}::timestamptz is null
             or a.updated_at > ${since ?? null}::timestamptz)
        and (${until ?? null}::timestamptz is null
             or a.updated_at <= ${until ?? null}::timestamptz)
      order by a.alias_uuid limit 100 offset ${offset}`;
    for (const alias of aliases) {
      // Seed referente riverificato con lo stesso validatore producer:
      // supplier_key name:/weak autodichiarato/scope/codice incoerenti no.
      if (isCanonicalActorField(alias.change_actor, true) &&
          alias.change_owner === alias.change_actor &&
          alias.device_secret_hash &&
          (!alias.revoked_at ||
           new Date(alias.change_created_at) <= new Date(alias.revoked_at)) &&
          alias.change_type === "upsert" &&
          Number(alias.change_revision) === Number(alias.revision) &&
          Number(alias.change_base_revision) === Number(alias.revision) - 1 &&
          !validatePayload("alias", String(alias.alias_uuid), "upsert", 1,
          currentPayload("alias", alias)) &&
          isRecord(alias.change_payload) &&
          samePayload(alias.change_payload, currentPayload("alias", alias))) {
        return true;
      }
    }
    if (aliases.length < 100) break;
  }
  for (let offset = 0; offset < 2000; offset += 200) {
    const decisions = await tx`
      select d.*, a.product_uuid as alias_product_uuid,
             a.status as alias_status, coalesce(a.supplier_key_weak, false) as alias_weak,
             a.valid_from, a.valid_to, to_jsonb(a) as alias_row,
             c.payload as change_payload,
             c.actor as change_actor, c.device_id as change_device_id,
             c.event_uuid as change_event_uuid, c.seq as change_seq,
             c.revision as change_revision, c.change_type,
             c.base_revision as change_base_revision,
             c.device_counter as change_device_counter,
             c.created_at as change_created_at,
             dev.owner_actor as change_owner, dev.device_secret_hash,
             dev.revoked_at
      from eye_supremo.eye_identity_decisions d
      join lateral (
        select payload, actor, device_id, event_uuid, seq, revision,
               change_type, base_revision, device_counter, created_at
        from eye_supremo.eye_identity_changes
        where entity_type = 'decision' and entity_uuid = d.decision_uuid
          and revision = 1
        order by seq desc limit 1) c on true
      join eye_supremo.eye_identity_devices dev
        on dev.device_id = c.device_id
      join eye_supremo.eye_identity_event_outcomes o
        on o.event_uuid = c.event_uuid and o.device_id = c.device_id
       and o.device_counter = c.device_counter and o.seq = c.seq
       and o.revision = c.revision and o.actor = c.actor
       and o.status in ('accepted', 'duplicate')
      join eye_supremo.eye_identity_counter_ledger l
        on l.device_id = c.device_id and l.device_counter = c.device_counter
       and l.event_uuid = c.event_uuid and l.event_hash = o.event_hash
       and l.actor = c.actor
      left join eye_supremo.eye_identity_aliases a on a.alias_uuid = d.alias_uuid
      where (d.product_uuid = ${productUuid}
             or d.related_product_uuid = ${productUuid})
        and d.action = any(${REFERENTE_ACTIONS})
        and char_length(d.actor) between 1 and 120
        and d.actor = lower(btrim(d.actor))
        and d.actor not in ('system', 'matcher', 'unknown')
        and d.actor !~ '^[=+\-@|]'
        and d.actor !~ '[[:cntrl:]\u200b-\u200f\u202a-\u202e\u2060-\u2064\ufeff]'
        and not exists (select 1 from eye_supremo.eye_identity_decisions u
                        join eye_supremo.eye_identity_changes uc
                          on uc.entity_type = 'decision'
                         and uc.entity_uuid = u.decision_uuid
                         and uc.change_type = 'undo' and uc.revision = 1
                        join eye_supremo.eye_identity_devices udev
                          on udev.device_id = uc.device_id
                         and udev.owner_actor = uc.actor
                         and udev.device_secret_hash is not null
                         and (udev.revoked_at is null
                              or uc.created_at <= udev.revoked_at)
                        join eye_supremo.eye_identity_event_outcomes uo
                          on uo.event_uuid = uc.event_uuid
                         and uo.device_id = uc.device_id
                         and uo.device_counter = uc.device_counter
                         and uo.seq = uc.seq and uo.revision = uc.revision
                         and uo.actor = uc.actor
                         and uo.status in ('accepted', 'duplicate')
                        where u.undo_of_uuid = d.decision_uuid
                          and u.action = 'undo')
        and (d.alias_uuid is null
             or (a.alias_uuid is not null
                 and (a.product_uuid = d.product_uuid
                      or a.product_uuid = d.related_product_uuid)
                 and a.status = 'confirmed'
                 and coalesce(a.supplier_key_weak, false) = false
                 and (a.valid_from is null or a.valid_from <= ${today}::date)
                 and (a.valid_to is null or a.valid_to >= ${today}::date)
                 and (${excludeAliasUuid ?? null}::uuid is null
                      or d.alias_uuid <> ${excludeAliasUuid ?? null}::uuid)))
        and (${since ?? null}::timestamptz is null
             or d.created_at > ${since ?? null}::timestamptz)
        and (${until ?? null}::timestamptz is null
             or d.created_at <= ${until ?? null}::timestamptz)
      order by d.created_at desc, d.decision_uuid
      limit 200 offset ${offset}`;
    for (const decision of decisions) {
      if (decision.alias_uuid) {
        const aliasPayload = decision.alias_row
          ? currentPayload("alias", decision.alias_row) : null;
        if (!aliasPayload || validatePayload(
              "alias", String(decision.alias_uuid), "upsert", 1,
              aliasPayload) || !decision.alias_product_uuid ||
            ![decision.product_uuid, decision.related_product_uuid]
              .includes(decision.alias_product_uuid) ||
            decision.alias_status !== "confirmed" || decision.alias_weak ||
            (decision.valid_from && dateOnly(decision.valid_from)! > today) ||
            (decision.valid_to && dateOnly(decision.valid_to)! < today) ||
            (excludeAliasUuid && decision.alias_uuid === excludeAliasUuid)) {
          continue;
        }
      }
      const decisionPayload = {
        decision_uuid: lowerUuid(decision.decision_uuid),
        idempotency_key: decision.idempotency_key, action: decision.action,
        actor: decision.actor, source_key: decision.source_key,
        product_uuid: lowerUuid(decision.product_uuid),
        related_product_uuid: lowerUuid(decision.related_product_uuid),
        alias_uuid: lowerUuid(decision.alias_uuid),
        before_summary: decision.before_summary,
        after_summary: decision.after_summary,
        undo_of_uuid: lowerUuid(decision.undo_of_uuid),
        conflict_id: decision.conflict_id == null ? null : Number(decision.conflict_id),
      };
      if (validatePayload("decision", String(decision.decision_uuid),
          "decision", 0, decisionPayload)) continue;
      if (!isCanonicalActorField(decision.change_actor, true) ||
          decision.change_owner !== decision.change_actor ||
          !decision.device_secret_hash ||
          (decision.revoked_at &&
           new Date(decision.change_created_at) > new Date(decision.revoked_at)) ||
          decision.change_type !== "decision" ||
          Number(decision.change_revision) !== 1 ||
          Number(decision.change_base_revision) !== 0 ||
          decision.change_actor !== decision.actor ||
          (decision.device_id != null &&
           String(decision.change_device_id) !== String(decision.device_id)) ||
          !isRecord(decision.change_payload) ||
          !samePayload(decision.change_payload, decisionPayload)) continue;
      return true;
    }
    if (decisions.length < 200) break;
  }
  return false;
}

async function recordChange(
  tx: Sql, event: Record<string, unknown>, revision: number, actor: string,
): Promise<number> {
  const rows = await tx`
    insert into eye_supremo.eye_identity_changes
      (event_uuid, entity_type, entity_uuid, revision, change_type, payload, actor, device_id, base_revision, device_counter)
    values (${event.event_uuid}, ${event.entity_type}, ${event.entity_uuid}, ${revision},
            ${event.change_type}, ${tx.json(event.payload as Record<string, unknown>)}, ${actor},
            ${event.device_id}, ${event.base_revision}, ${event.device_counter})
    returning seq`;
  return Number(rows[0].seq);
}

async function latestChange(tx: Sql, entityType: string, entityUuid: string) {
  const rows = await tx`
    select seq, revision, payload from eye_supremo.eye_identity_changes
    where entity_type = ${entityType} and entity_uuid = ${entityUuid}
    order by seq desc limit 1`;
  return rows[0] ?? null;
}

const conflictResult = async (
  tx: Sql, event: Record<string, unknown>, extra: number, type: string,
  entityKey: string, incumbent: Record<string, unknown>, code: string,
): Promise<IdentityPushResult> => {
  const conflictId = await openConflictSafe(
    tx, type, String(event.entity_type), entityKey, incumbent, event);
  return {
    event_uuid: String(event.event_uuid), status: "conflict", code,
    ...(conflictId ? { conflict_id: conflictId } : {}),
    extra_fields_ignored: extra,
  };
};
export type IdentityDuplicateBudget = {
  remaining: number; truncated: boolean; opened: number;
};

async function applyEvent(
  tx: Sql, rawEvent: Record<string, unknown>, actor: string, extra: number,
  batchReferencedProducts: Set<string> = new Set(),
  duplicateBudget: IdentityDuplicateBudget = {
    remaining: IDENTITY_SYNC_MAX_DUPLICATE_CANDIDATES, truncated: false, opened: 0,
  },
  // Copertura core valida come referente alternativo solo dentro il core
  // atomico; un dipendente terminale non puo' usare la copertura del
  // prodotto che sta lasciando orfano.
  orphanReferencedProducts: Set<string> = batchReferencedProducts,
): Promise<IdentityPushResult> {
  const event = sanitizedIdentityEvent(rawEvent);
  const entityType = String(event.entity_type);
  const entityUuid = String(event.entity_uuid);
  const payload = event.payload as Record<string, unknown>;
  const baseRevision = Number(event.base_revision);
  const accepted = async (
    revision: number, code = "accepted", conflictId?: number,
    fields: Partial<IdentityPushResult> = {},
  ): Promise<IdentityPushResult> => ({
    event_uuid: String(event.event_uuid), status: "accepted", code,
    seq: await recordChange(tx, event, revision, actor), revision,
    ...(conflictId ? { conflict_id: conflictId } : {}), ...fields,
    extra_fields_ignored: extra,
  });
  const duplicate = (
    seq: number, revision: number, code = "duplicate",
    fields: Partial<IdentityPushResult> = {},
  ): IdentityPushResult => ({
    event_uuid: String(event.event_uuid), status: "duplicate", code, seq, revision,
    ...fields, extra_fields_ignored: extra,
  });
  const rejected = (code: string): IdentityPushResult => ({
    event_uuid: String(event.event_uuid), status: "rejected", code, extra_fields_ignored: extra,
  });

  // Idempotenza evento: replay identico = duplicate, payload diverso con
  // stesso event_uuid = rifiuto permanente (mai riscrivere la storia).
  // C6: le asserzioni riga sono riattivate — il blocco row_assertion sotto
  // applica solo identità affidabili su righe centrali esistenti con
  // row_key; prodotto non centrale, riga non centrale o identità affidabile
  // divergente diventano conflitto (mai identità inventata, mai LWW).
  // Il codice storico row_assertion_suspended_until_c6 resta nel
  // vocabolario outcome solo per i replay degli esiti C2–C5.
  // C4: decisioni undo/resolve_conflict/merge/archive/unarchive e prodotti
  // merged non sono più rifiutati a priori. Restano fail-closed: sotto, la
  // decisione resolve_conflict richiede un conflitto aperto, l'undo tardivo
  // diventa conflitto undo_vs_later_decision, le decisioni opposte umane
  // diventano decision_vs_decision e un prodotto merged richiede un
  // merged_into_uuid valido e presente (controlli dipendenze sotto).
  const counterPrior = await tx`
    select event_uuid from eye_supremo.eye_identity_changes
    where device_id = ${event.device_id} and device_counter = ${event.device_counter}
      and event_uuid <> ${event.event_uuid} limit 1`;
  if (counterPrior[0]) return rejected("device_counter_reused");
  const prior = await tx`
    select seq, revision, entity_type, entity_uuid, payload, actor, device_id,
           change_type, base_revision, device_counter
    from eye_supremo.eye_identity_changes where event_uuid = ${event.event_uuid} limit 1`;
  if (prior[0]) {
    if (prior[0].entity_type === entityType && prior[0].entity_uuid === entityUuid &&
        prior[0].actor === actor && prior[0].device_id === event.device_id &&
        prior[0].change_type === event.change_type &&
        Number(prior[0].base_revision) === baseRevision &&
        Number(prior[0].device_counter) === Number(event.device_counter) &&
        samePayload(prior[0].payload, payload)) {
      return duplicate(Number(prior[0].seq), Number(prior[0].revision), "duplicate_event");
    }
    return rejected("event_uuid_payload_mismatch");
  }

  if (entityType === "decision") {
    const decisionRowPayload = (row: Record<string, unknown>) => ({
      decision_uuid: lowerUuid(row.decision_uuid),
      idempotency_key: row.idempotency_key, action: row.action,
      actor: row.actor, source_key: row.source_key,
      product_uuid: lowerUuid(row.product_uuid),
      related_product_uuid: lowerUuid(row.related_product_uuid),
      alias_uuid: lowerUuid(row.alias_uuid),
      before_summary: row.before_summary, after_summary: row.after_summary,
      undo_of_uuid: lowerUuid(row.undo_of_uuid),
      conflict_id: row.conflict_id == null ? null : Number(row.conflict_id),
    });
    if (payload.idempotency_key) {
      const byKey = await tx`
        select * from eye_supremo.eye_identity_decisions
        where idempotency_key = ${payload.idempotency_key} limit 1`;
      if (byKey[0]) {
        const change = await latestChange(tx, "decision", byKey[0].decision_uuid);
        // Idempotency semantica: decision_uuid diverso e' atteso, tutto il
        // resto (azione/actor/riferimenti/summary/source) deve coincidere.
        const coherent = samePayload(decisionRowPayload(byKey[0]), payload,
                                     ["decision_uuid"]) &&
          (!change || samePayload(change.payload, payload, ["decision_uuid"]));
        if (coherent && change) {
          return duplicate(Number(change.seq), Number(change.revision),
                           "duplicate_idempotency_key");
        }
        if (coherent && !change) {
          // Seed decisione senza change log: registra asserzione, niente
          // ack inventato senza seq/revision verificabili.
          return await accepted(1, "accepted_existing_content");
        }
        return await conflictResult(tx, event, extra, "decision_vs_decision",
          `idempotency:${payload.idempotency_key}`, { decision_uuid: byKey[0].decision_uuid, action: byKey[0].action },
          "decision_idempotency_divergent");
      }
    }
    const existingDecision = await tx`
      select * from eye_supremo.eye_identity_decisions
      where decision_uuid = ${entityUuid} limit 1`;
    if (existingDecision[0]) {
      const change = await latestChange(tx, "decision", entityUuid);
      const coherent = samePayload(decisionRowPayload(existingDecision[0]), payload) &&
        (!change || samePayload(change.payload, payload));
      if (coherent && change) {
        return duplicate(Number(change.seq), Number(change.revision), "duplicate_decision");
      }
      if (coherent && !change) return await accepted(1, "accepted_existing_content");
      return rejected("decision_uuid_payload_mismatch");
    }
    // Riferimenti devono esistere: niente prodotti/alias impliciti.
    for (const [field, table, column] of [
      ["product_uuid", "eye_identity_products", "product_uuid"],
      ["related_product_uuid", "eye_identity_products", "product_uuid"],
      ["alias_uuid", "eye_identity_aliases", "alias_uuid"],
      ["undo_of_uuid", "eye_identity_decisions", "decision_uuid"],
    ] as const) {
      const ref = payload[field];
      if (ref) {
        const found = await tx.unsafe(
          `select 1 from eye_supremo.${table} where ${column} = $1 limit 1`, [ref]);
        if (!found[0]) {
          return await conflictResult(tx, event, extra, "decision_vs_decision",
            `decision_ref:${entityUuid}:${field}`, { missing_reference: field },
            "decision_reference_missing");
        }
      }
    }
    for (const summary of [payload.before_summary, payload.after_summary]) {
      if (!isRecord(summary)) continue;
      for (const [field, table, column] of [
        ["product_uuid", "eye_identity_products", "product_uuid"],
        ["related_product_uuid", "eye_identity_products", "product_uuid"],
        ["alias_uuid", "eye_identity_aliases", "alias_uuid"],
      ] as const) {
        const ref = summary[field];
        if (typeof ref === "string") {
          const found = await tx.unsafe(
            `select 1 from eye_supremo.${table} where ${column} = $1 limit 1`,
            [ref.toLowerCase()]);
          if (!found[0]) {
            return await conflictResult(tx, event, extra, "decision_vs_decision",
              `decision_summary_ref:${entityUuid}:${field}`,
              { missing_reference: field }, "decision_reference_missing");
          }
        }
      }
    }
    // Coerenza decisione: alias target/stato/temporalita' e prodotti non
    // archiviati/fusi per azioni confermanti. Provisional e' ammesso come
    // referente; alias rejected/terminale/weak non conferma identita'.
    if (payload.alias_uuid) {
      const aliasRow = (await tx`
        select product_uuid, status, supplier_key_weak, valid_from, valid_to
        from eye_supremo.eye_identity_aliases
        where alias_uuid = ${payload.alias_uuid} limit 1`)[0];
      const today = new Date().toISOString().slice(0, 10);
      const targetMismatch = aliasRow &&
        ((payload.product_uuid && aliasRow.product_uuid !== payload.product_uuid &&
          aliasRow.product_uuid !== payload.related_product_uuid) ||
         (!payload.product_uuid && !payload.related_product_uuid &&
          ["confirm_same", "assign_cluster", "create_product_assign"]
            .includes(String(payload.action)) && false));
      const confirming = ["confirm_same", "assign_cluster",
        "create_product_assign", "create_product", "mark_variants"]
        .includes(String(payload.action));
      const aliasIncoherent = !aliasRow || targetMismatch ||
        (confirming && (aliasRow.status !== "confirmed" ||
          aliasRow.supplier_key_weak ||
          (aliasRow.valid_from && dateOnly(aliasRow.valid_from)! > today) ||
          (aliasRow.valid_to && dateOnly(aliasRow.valid_to)! < today))) ||
        (payload.action === "mark_different" &&
          ["superseded", "expired"].includes(String(aliasRow?.status)));
      if (aliasIncoherent) {
        return await conflictResult(tx, event, extra, "decision_vs_decision",
          `decision_alias:${entityUuid}`,
          { alias_uuid: payload.alias_uuid,
            alias_product_uuid: aliasRow?.product_uuid ?? null,
            alias_status: aliasRow?.status ?? null },
          "decision_alias_incoherent");
      }
    }
    // C4: il divieto di referenziare prodotti non attivi vale solo per
    // le azioni confermanti. archive/unarchive/merge/undo/resolve devono
    // poter referenziare prodotti archiviati/fusi: sono le azioni che
    // creano o rimuovono quegli stati (prima erano sospese, il divieto
    // assoluto non era mai emerso).
    const confirmingProductActions = ["confirm_same", "assign_cluster",
      "create_product_assign", "create_product", "mark_variants"];
    if (confirmingProductActions.includes(String(payload.action))) {
      for (const field of ["product_uuid", "related_product_uuid"] as const) {
        if (!payload[field]) continue;
        const productRow = (await tx`
          select status, identity_state from eye_supremo.eye_identity_products
          where product_uuid = ${payload[field]} limit 1`)[0];
        if (productRow && productRow.status !== "active") {
          return await conflictResult(tx, event, extra, "archive_vs_confirm",
            `decision_product:${entityUuid}:${field}`,
            { product_uuid: payload[field], product_status: productRow.status,
              identity_state: productRow.identity_state },
            "archive_vs_confirm");
        }
      }
    }
    if (payload.action === "resolve_conflict") {
      const conflict = await tx`
        select status from eye_supremo.eye_identity_conflicts where conflict_id = ${payload.conflict_id} limit 1`;
      if (!conflict[0] || conflict[0].status !== "open") return rejected("conflict_not_open");
    }
    // Decisione umana opposta da altro dispositivo sullo stesso ambito.
    if (payload.source_key && payload.action !== "undo") {
      const opposites: Record<string, string[]> = {
        confirm_same: ["mark_different", "mark_variants"],
        assign_cluster: ["mark_different"],
        create_product_assign: ["mark_different"],
        mark_different: ["confirm_same", "assign_cluster", "create_product_assign"],
        mark_variants: ["confirm_same"],
      };
      const opposite = opposites[String(payload.action)] ?? [];
      if (opposite.length) {
        const rows = await tx`
          select d.decision_uuid, d.action, d.device_id from eye_supremo.eye_identity_decisions d
          where d.source_key = ${payload.source_key} and d.action = any(${opposite})
            and d.device_id is distinct from ${event.device_id}
            and not exists (select 1 from eye_supremo.eye_identity_decisions u
                            where u.undo_of_uuid = d.decision_uuid)
          order by d.created_at desc limit 1`;
        if (rows[0]) {
          return await conflictResult(tx, event, extra, "decision_vs_decision",
            `source:${payload.source_key}`,
            { decision_uuid: rows[0].decision_uuid, action: rows[0].action },
            "decision_vs_decision");
        }
      }
    }
    if (payload.action === "undo") {
      const target = await tx`
        select source_key, device_id, created_at from eye_supremo.eye_identity_decisions
        where decision_uuid = ${payload.undo_of_uuid} limit 1`;
      if (target[0]?.source_key) {
        const later = await tx`
          select decision_uuid, action from eye_supremo.eye_identity_decisions
          where source_key = ${target[0].source_key}
            and created_at > ${target[0].created_at}
            and decision_uuid <> ${payload.undo_of_uuid}
            and device_id is distinct from ${event.device_id}
          order by created_at desc limit 1`;
        if (later[0]) {
          return await conflictResult(tx, event, extra, "undo_vs_later_decision",
            `undo:${payload.undo_of_uuid}`,
            { decision_uuid: later[0].decision_uuid, action: later[0].action },
            "undo_vs_later_decision");
        }
      }
    }
    await tx`
      insert into eye_supremo.eye_identity_decisions
        (decision_uuid, idempotency_key, action, actor, device_id, source_key,
         product_uuid, related_product_uuid, alias_uuid, before_summary,
         after_summary, undo_of_uuid, conflict_id)
      values (${entityUuid}, ${payload.idempotency_key ?? null}, ${payload.action},
              ${actor}, ${event.device_id}, ${payload.source_key ?? null},
              ${payload.product_uuid ?? null}, ${payload.related_product_uuid ?? null},
              ${payload.alias_uuid ?? null},
              ${payload.before_summary ? tx.json(payload.before_summary) : null},
              ${payload.after_summary ? tx.json(payload.after_summary) : null},
              ${payload.undo_of_uuid ?? null}, ${payload.conflict_id ?? null})`;
    if (payload.action === "resolve_conflict") {
      await tx`
        update eye_supremo.eye_identity_conflicts
        set status = 'resolved', resolution_decision_uuid = ${entityUuid},
            resolved_at = now(), resolved_by = ${actor}
        where conflict_id = ${payload.conflict_id} and status = 'open'`;
    }
    return await accepted(1);
  }

  if (entityType === "row_assertion") {
    const product = await tx`
      select status, identity_state from eye_supremo.eye_identity_products
      where product_uuid = ${payload.product_uuid} limit 1`;
    if (!product[0] || product[0].status !== "active" || product[0].identity_state !== "confirmed") {
      return await conflictResult(tx, event, extra, "row_assertion_divergent",
        `row:${payload.row_key}`, { product_uuid: payload.product_uuid, central_product: product[0] ?? null },
        "row_assertion_product_not_central");
    }
    const rows = await tx`
      select r.id, r.product_uuid, r.identity_reliable, r.identity_revision, r.match_status
      from eye_supremo.eye_central_invoice_rows r
      join eye_supremo.eye_central_invoices i on i.id = r.invoice_id
      where i.source_hash = ${payload.invoice_source_hash}
        and r.row_key = ${payload.row_key} and r.row_status = 'current'
      limit 1`;
    if (!rows[0]) {
      // Riga centrale assente o senza row_key (C6): asserzione sospesa come
      // conflitto, mai identità inventata su una riga non ritrovata.
      return await conflictResult(tx, event, extra, "row_assertion_divergent",
        `row:${payload.row_key}`, { row_key: payload.row_key }, "row_assertion_row_not_central");
    }
    const row = rows[0];
    if (row.identity_reliable && row.product_uuid && row.product_uuid !== payload.product_uuid) {
      return await conflictResult(tx, event, extra, "row_assertion_divergent",
        `row:${payload.row_key}`,
        { product_uuid: row.product_uuid, match_status: row.match_status },
        "row_assertion_divergent");
    }
    if (row.identity_reliable && row.product_uuid === payload.product_uuid &&
        row.match_status === payload.match_status) {
      const change = await latestChange(tx, "row_assertion", entityUuid);
      if (change) return duplicate(Number(change.seq), Number(change.revision), "duplicate_row_assertion");
    }
    const revision = Number(row.identity_revision ?? 0) + 1;
    await tx`
      update eye_supremo.eye_central_invoice_rows set
        product_uuid = ${payload.product_uuid}, identity_state = 'confirmed',
        match_status = ${payload.match_status}, match_band = ${payload.match_band},
        match_method = ${payload.match_method ?? null}, identity_reliable = true,
        identity_contract_version = 'product-identity-v1',
        supplier_code = ${payload.supplier_code ?? null},
        supplier_code_normalized = ${payload.supplier_code_normalized ?? null},
        row_index = ${payload.row_index}, identity_revision = ${revision}
      where id = ${row.id}`;
    return await accepted(revision);
  }

  // Entità con revisione: product/alias/relationship/config/tracking.
  const tableByType: Record<string, { table: string; key: string }> = {
    product: { table: "eye_identity_products", key: "product_uuid" },
    alias: { table: "eye_identity_aliases", key: "alias_uuid" },
    relationship: { table: "eye_identity_relationships", key: "relationship_uuid" },
    config: { table: "eye_identity_product_configs", key: "product_uuid" },
    tracking: { table: "eye_identity_product_tracking", key: "product_uuid" },
  };
  const { table, key } = tableByType[entityType];
  const existingRows = await tx.unsafe(
    `select * from eye_supremo.${table} where ${key} = $1 for update`, [entityUuid]);
  const existing = existingRows[0] as Record<string, unknown> | undefined;

  // Dipendenze prodotto: mai creare impliciti da alias/config/relazioni.
  const productRefs: string[] = entityType === "alias" || entityType === "config" || entityType === "tracking"
    ? [String(payload.product_uuid)]
    : entityType === "relationship"
    ? [String(payload.source_uuid), String(payload.target_uuid)]
    : payload.merged_into_uuid ? [String(payload.merged_into_uuid)] : [];
  for (const ref of productRefs) {
    const found = await tx`
      select status, identity_state from eye_supremo.eye_identity_products
      where product_uuid = ${ref} limit 1`;
    if (!found[0]) {
      const type = entityType === "alias" ? "alias_target_divergent"
        : entityType === "relationship" ? "duplicate_product_candidate" : "config_divergent";
      return await conflictResult(tx, event, extra, type,
        `${entityType}:${entityUuid}:missing_product`, { missing_product_uuid: ref },
        "referenced_product_missing");
    }
    // Alias confermato può referenziare provisional/legacy (identità resta
    // non confermata a valle), mai archived/merged. Terminali/tombstone
    // verso archived sono invece la chiusura causale corretta.
    const tombstone = (entityType === "alias" && ["superseded", "expired", "rejected"].includes(String(payload.status))) ||
      (entityType === "relationship" && ["superseded", "expired"].includes(String(payload.status))) ||
      (entityType === "config" && ["display_name", "manufacturer", "category", "subcategory", "pieces_per_pack", "normalization_unit"]
        .every((k) => payload[k] == null)) ||
      (entityType === "tracking" && payload.enabled === false);
    if (found[0].status !== "active" && !tombstone) {
      return await conflictResult(tx, event, extra, "archive_vs_confirm",
        `${entityType}:${entityUuid}`, { product_uuid: ref, product_status: found[0].status,
          identity_state: found[0].identity_state }, "archive_vs_confirm");
    }
    if (found[0].identity_state !== "confirmed" &&
        !(entityType === "alias" && payload.status === "confirmed" &&
          payload.supplier_key_weak !== true) &&
        !batchReferencedProducts.has(ref) && !tombstone &&
        // Referente centrale ackato coerente/temporalmente valido soddisfa
        // config/tracking/relationship separati e replay P+A+config.
        !(await centralReferenteEvidence(tx, ref))) {
      return await conflictResult(tx, event, extra, "archive_vs_confirm",
        `${entityType}:${entityUuid}`, { product_uuid: ref, product_status: found[0].status,
          identity_state: found[0].identity_state }, "referenced_product_not_confirmed");
    }
  }

  if (entityType === "product" && payload.identity_state !== "confirmed" &&
      payload.status === "active" &&
      !batchReferencedProducts.has(entityUuid) &&
      !(existing && await centralReferenteEvidence(tx, entityUuid))) {
    return await conflictResult(tx, event, extra, "config_divergent",
      `product:${entityUuid}`, { identity_state: payload.identity_state },
      "product_reference_provenance_unverified");
  }
  if (existing) {
    const current = currentPayload(entityType, existing);
    const revision = Number(existing.revision ?? 1);
    if (samePayload(current, payload)) {
      // Change coerente filtrata per revisione riga, paging bound
      // dichiarato 1000: change recenti di altre revisioni non
      // nascondono quella matching oltre un limit arbitrario.
      let change: any = null;
      for (let offset = 0; offset < 1000 && !change; offset += 100) {
        const changes = await tx`
          select seq, revision, payload from eye_supremo.eye_identity_changes
          where entity_type = ${entityType} and entity_uuid = ${entityUuid}
            and revision = ${revision}
          order by seq desc limit 100 offset ${offset}`;
        change = changes.find((row: any) =>
          samePayload(row.payload, payload)) ?? null;
        if (changes.length < 100) break;
      }
      if (change) {
        return duplicate(Number(change.seq), Number(change.revision),
                         "duplicate_content");
      }
      const anyChange = await tx`
        select 1 as found from eye_supremo.eye_identity_changes
        where entity_type = ${entityType} and entity_uuid = ${entityUuid}
        limit 1`;
      if (anyChange.length) {
        // Seed incoerente: contenuto centrale senza change coerente per
        // revisione/payload, niente ack duplicate con seq altrui.
        return await conflictResult(tx, event, extra, "config_divergent",
          `${entityType}:${entityUuid}`, { ...current, revision },
          "central_seed_incoherent");
      }
      // Riga preesistente senza change log (bootstrap manuale): registra
      // l'asserzione identica senza cambiare revisione/contenuto.
      return await accepted(revision, "accepted_existing_content");
    }
    if (baseRevision !== revision) {
      const type = entityType === "alias" && current.product_uuid !== payload.product_uuid
        ? "alias_target_divergent"
        : entityType === "product" && current.status !== payload.status
        ? "archive_vs_confirm" : "config_divergent";
      return await conflictResult(tx, event, extra, type,
        `${entityType}:${entityUuid}`, { ...current, revision },
        "base_revision_divergent");
    }
  } else if (baseRevision > 0) {
    return await conflictResult(tx, event, extra, "config_divergent",
      `${entityType}:${entityUuid}`, { missing_entity: entityUuid },
      "base_revision_unknown");
  }

  if (entityType === "product" && existing) {
    const current = currentPayload(entityType, existing);
    if (current.identity_state === "confirmed" && payload.identity_state !== "confirmed") {
      return await conflictResult(tx, event, extra, "config_divergent",
        `product:${entityUuid}`, { ...current, revision: Number(existing.revision ?? 1) },
        "identity_state_downgrade");
    }
    // C4: unmerge/unarchive non sono più sospesi a priori, ma restano
    // fail-closed: serve una decisione centrale a supporto (unarchive o
    // undo per l'archiviazione, undo per la fusione), già registrata o
    // applicata prima nello stesso batch; senza, il conflitto resta
    // quello storico *_suspended_until_c4.
    if (current.status === "archived" && payload.status === "active") {
      const support = await tx`
        select 1 from eye_supremo.eye_identity_decisions
        where product_uuid = ${entityUuid}
          and action in ('unarchive', 'undo') limit 1`;
      if (!support[0]) {
        return await conflictResult(tx, event, extra, "archive_vs_confirm",
          `product:${entityUuid}`, { ...current, revision: Number(existing.revision ?? 1) },
          "product_unarchive_suspended_until_c4");
      }
    }
    if (current.status === "merged" && payload.status !== "merged") {
      const support = await tx`
        select 1 from eye_supremo.eye_identity_decisions
        where product_uuid = ${entityUuid} and action = 'undo' limit 1`;
      if (!support[0]) {
        return await conflictResult(tx, event, extra, "archive_vs_confirm",
          `product:${entityUuid}`, { ...current, revision: Number(existing.revision ?? 1) },
          "product_unmerge_suspended_until_c4");
      }
    }
    if (current.identity_state !== "confirmed" && payload.identity_state === "confirmed") {
      if (!batchReferencedProducts.has(entityUuid) &&
          !(await centralReferenteEvidence(tx, entityUuid))) {
        return await conflictResult(tx, event, extra, "config_divergent",
          `product:${entityUuid}`, { ...current, revision: Number(existing.revision ?? 1) },
          "identity_state_upgrade_without_decision");
      }
    }
    // Semantica pre-C4: archive causale (base_revision già verificata)
    // è chiusura terminale anche con referente alias/decisione, che
    // resta evidenza storica. Divergenza concorrente = base divergente.
  }

  // C4: la resurrezione di alias/relationship terminali (undo umano)
  // non è più sospesa a priori, ma richiede una decisione undo centrale
  // a supporto (alias_uuid per gli alias; prodotto sorgente/target per
  // le relationship); senza, resta il conflitto storico.
  if (existing && ["alias", "relationship"].includes(entityType)) {
    const current = currentPayload(entityType, existing);
    if (["superseded", "expired"].includes(String(current.status)) &&
        payload.status === "confirmed") {
      const support = entityType === "alias"
        ? await tx`
            select 1 from eye_supremo.eye_identity_decisions
            where alias_uuid = ${entityUuid} and action = 'undo' limit 1`
        : await tx`
            select 1 from eye_supremo.eye_identity_decisions
            where action = 'undo' and (product_uuid = ${payload.source_uuid}
              or product_uuid = ${payload.target_uuid}
              or related_product_uuid = ${payload.source_uuid}
              or related_product_uuid = ${payload.target_uuid}) limit 1`;
      if (!support[0]) {
        return await conflictResult(tx, event, extra, "config_divergent",
          `${entityType}:${entityUuid}`, { ...current, revision: Number(existing.revision ?? 1) },
          `${entityType}_terminal_resurrection_suspended_until_c4`);
      }
    }
  }
  // Verifica finale referente: alias creato poi superseded/expired/
  // rejected o retargetato non lascia mai un provisional/legacy orfano.
  // Se un referente alternativo centrale/batch e' gia' presente, passa.
  if (entityType === "alias" && existing) {
    const current = currentPayload(entityType, existing);
    const removesEvidence = current.status === "confirmed" &&
      (payload.status !== "confirmed" ||
       current.product_uuid !== payload.product_uuid ||
       payload.supplier_key_weak === true);
    if (removesEvidence && typeof current.product_uuid === "string") {
      const oldProduct = (await tx`
        select status, identity_state from eye_supremo.eye_identity_products
        where product_uuid = ${current.product_uuid} limit 1`)[0];
      if (oldProduct?.status === "active" &&
          oldProduct.identity_state !== "confirmed" &&
          !orphanReferencedProducts.has(String(current.product_uuid)) &&
          !(await centralReferenteEvidence(
            tx, String(current.product_uuid), entityUuid))) {
        return await conflictResult(tx, event, extra, "config_divergent",
          `alias:${entityUuid}`,
          { alias_uuid: entityUuid, product_uuid: current.product_uuid,
            identity_state: oldProduct.identity_state },
          "alias_terminal_orphans_provisional");
      }
    }
  }
  // Alias confermato divergente per ambito/codice (indice univoco C1).
  if (entityType === "alias" && payload.status === "confirmed") {
    if (payload.supplier_key_weak === true) {
      return await conflictResult(tx, event, extra, "supplier_key_weak",
        `supplier_key:${payload.supplier_key}`,
        { supplier_key: payload.supplier_key, weak: true },
        "supplier_key_weak");
    }
    // Clash multi-evidenza: valuta fino a 20 candidati e sceglie la
    // severita' massima (target divergente > duplicato semantico).
    const clashes = await tx`
      select alias_uuid, product_uuid, revision, scope, supplier_key, normalized,
             supplier_code_normalized, valid_from, valid_to
      from eye_supremo.eye_identity_aliases
      where status = 'confirmed' and alias_uuid <> ${entityUuid}
        and (
          (scope = ${payload.scope}
            and coalesce(supplier_key, '') = coalesce(${payload.supplier_key ?? null}, '')
            and normalized = ${payload.normalized})
          or (scope = 'supplier' and ${payload.scope} = 'supplier'
              and supplier_key = ${payload.supplier_key ?? null}
              and supplier_code_normalized is not null
              and supplier_code_normalized = ${payload.supplier_code_normalized ?? null})
          or (normalized = ${payload.normalized}
              and (scope = 'global' or ${payload.scope} = 'global'))
        )
        and (valid_to is null or ${payload.valid_from ?? null}::date is null
             or valid_to >= ${payload.valid_from ?? null}::date)
        and (${payload.valid_to ?? null}::date is null or valid_from is null
             or ${payload.valid_to ?? null}::date >= valid_from)
      order by (product_uuid <> ${payload.product_uuid}) desc, alias_uuid limit 20`;
    const aliasClashEvidence: Record<string, unknown>[] = [];
    for (const clash of clashes) {
      const sameScope = clash.scope === payload.scope &&
        (clash.supplier_key ?? null) === (payload.supplier_key ?? null) &&
        clash.normalized === payload.normalized;
      const sameCode = clash.scope === "supplier" && payload.scope === "supplier" &&
        clash.supplier_key === payload.supplier_key &&
        clash.supplier_code_normalized != null &&
        clash.supplier_code_normalized === payload.supplier_code_normalized;
      const globalVsSupplier = clash.normalized === payload.normalized &&
        (clash.scope === "global" || payload.scope === "global");
      if (!sameScope && !sameCode && !globalVsSupplier) continue;
      const overlap = !(clash.valid_to && payload.valid_from && dateOnly(clash.valid_to)! < String(payload.valid_from)) &&
        !(payload.valid_to && clash.valid_from && String(payload.valid_to) < dateOnly(clash.valid_from)!);
      if (!overlap) continue;
      aliasClashEvidence.push({
        alias_uuid: clash.alias_uuid, product_uuid: clash.product_uuid,
        scope: clash.scope, supplier_key: clash.supplier_key,
        normalized: clash.normalized,
        supplier_code_normalized: clash.supplier_code_normalized,
        severity: clash.product_uuid === payload.product_uuid ? "low" : "high",
      });
    }
    if (aliasClashEvidence.length) {
      const primary = aliasClashEvidence.find((row) => row.severity === "high") ??
        aliasClashEvidence[0];
      return await conflictResult(tx, event, extra, "alias_target_divergent",
        `alias_scope:${payload.scope}:${payload.supplier_key ?? ""}:${payload.normalized}`,
        { ...primary, clash_count: aliasClashEvidence.length,
          clashes: aliasClashEvidence },
        primary.severity === "high"
          ? "alias_target_divergent" : "duplicate_alias_semantic");
    }
  }
  if (entityType === "relationship" && payload.status === "confirmed") {
    // Solo confirmed vs confirmed; multi-evidenza, contraddittorio vince
    // sul duplicato semantico nella scelta del codice/severita'.
    const clashes = await tx`
      select relationship_uuid, source_uuid, target_uuid, relation_type, status, revision
      from eye_supremo.eye_identity_relationships
      where relationship_uuid <> ${entityUuid} and status = 'confirmed'
        and ((source_uuid = ${payload.source_uuid} and target_uuid = ${payload.target_uuid})
          or (source_uuid = ${payload.target_uuid} and target_uuid = ${payload.source_uuid}))
      order by relationship_uuid limit 20`;
    const relationshipClashEvidence: Record<string, unknown>[] = [];
    for (const clash of clashes) {
      // Terminale esistente non blocca una nuova confermata; terminale in
      // arrivo su UUID diverso non chiude la relazione altrui.
      if (clash.status !== "confirmed" || payload.status !== "confirmed") continue;
      const sameDirection = clash.source_uuid === payload.source_uuid &&
        clash.target_uuid === payload.target_uuid;
      const inverseVariant = !sameDirection && clash.relation_type === "variant_of" &&
        payload.relation_type === "variant_of";
      const semanticDuplicate = clash.relation_type === payload.relation_type &&
        (sameDirection || payload.relation_type === "not_same");
      const contradictory = clash.relation_type !== payload.relation_type || inverseVariant;
      if (!semanticDuplicate && !contradictory) continue;
      relationshipClashEvidence.push({
        relationship_uuid: clash.relationship_uuid,
        source_uuid: clash.source_uuid, target_uuid: clash.target_uuid,
        relation_type: clash.relation_type, status: clash.status,
        severity: contradictory ? "high" : "low",
      });
    }
    if (relationshipClashEvidence.length) {
      const primary = relationshipClashEvidence.find(
        (row) => row.severity === "high") ?? relationshipClashEvidence[0];
      return await conflictResult(tx, event, extra, "duplicate_product_candidate",
        `relationship:${[payload.source_uuid, payload.target_uuid].sort().join(":")}`,
        { ...primary, clash_count: relationshipClashEvidence.length,
          clashes: relationshipClashEvidence },
        primary.severity === "high"
          ? "relationship_contradictory" : "duplicate_relationship_semantic");
    }
    if (payload.relation_type === "variant_of" && payload.status === "confirmed") {
      const cycle = await tx`
        with recursive reach(uuid) as (
          select ${payload.target_uuid}::uuid
          union
          select r.target_uuid from eye_supremo.eye_identity_relationships r
          join reach on r.source_uuid = reach.uuid
          where r.status = 'confirmed' and r.relation_type = 'variant_of'
            and r.relationship_uuid <> ${entityUuid}
        ) select 1 from reach where uuid = ${payload.source_uuid} limit 1`;
      if (cycle[0]) {
        return await conflictResult(tx, event, extra, "duplicate_product_candidate",
          `relationship:${[payload.source_uuid, payload.target_uuid].sort().join(":")}`,
          { source_uuid: payload.source_uuid, target_uuid: payload.target_uuid },
          "relationship_variant_cycle");
      }
    }
  }

  const revision = existing ? Number(existing.revision ?? 1) + 1 : 1;
  if (entityType === "product") {
    await tx`
      insert into eye_supremo.eye_identity_products
        (product_uuid, canonical_name, normalized_name, category, subcategory, brand,
         flavor, content_quantity, content_unit, pieces_per_pack, sale_unit, base_unit,
         status, merged_into_uuid, identity_state, source, revision,
         created_by_device, updated_by_device, updated_by_user)
      values (${entityUuid}, ${payload.canonical_name}, ${payload.normalized_name},
              ${payload.category ?? null}, ${payload.subcategory ?? null}, ${payload.brand ?? null},
              ${payload.flavor ?? null}, ${payload.content_quantity ?? null},
              ${payload.content_unit ?? null}, ${payload.pieces_per_pack ?? null},
              ${payload.sale_unit ?? null}, ${payload.base_unit ?? null}, ${payload.status},
              ${payload.merged_into_uuid ?? null}, ${payload.identity_state},
              ${payload.source ?? null}, ${revision}, ${event.device_id},
              ${event.device_id}, ${actor})
      on conflict (product_uuid) do update set
        canonical_name = excluded.canonical_name, normalized_name = excluded.normalized_name,
        category = excluded.category, subcategory = excluded.subcategory,
        brand = excluded.brand, flavor = excluded.flavor,
        content_quantity = excluded.content_quantity, content_unit = excluded.content_unit,
        pieces_per_pack = excluded.pieces_per_pack, sale_unit = excluded.sale_unit,
        base_unit = excluded.base_unit, status = excluded.status,
        merged_into_uuid = excluded.merged_into_uuid, identity_state = excluded.identity_state,
        source = excluded.source, revision = excluded.revision,
        updated_by_device = excluded.updated_by_device,
        updated_by_user = excluded.updated_by_user, updated_at = now()`;
    // Duplicato probabile: prodotto accettato distinto, proposta visibile.
    if (payload.status === "active") {
      const duplicates = await tx`
        select product_uuid, canonical_name, normalized_name, category, subcategory,
               brand, flavor, content_quantity, content_unit, pieces_per_pack,
               sale_unit, base_unit
        from eye_supremo.eye_identity_products
        where product_uuid <> ${entityUuid} and status = 'active'
          and normalized_name = ${payload.normalized_name}
          and coalesce(flavor, '') = coalesce(${payload.flavor ?? null}, '')
          and coalesce(content_unit, '') = coalesce(${payload.content_unit ?? null}, '')
          and coalesce(content_quantity, -1) = coalesce(${payload.content_quantity ?? null}, -1)
          and coalesce(brand, '') = coalesce(${payload.brand ?? null}, '')
          and coalesce(category, '') = coalesce(${payload.category ?? null}, '')
          and coalesce(subcategory, '') = coalesce(${payload.subcategory ?? null}, '')
          and coalesce(pieces_per_pack, -1) = coalesce(${payload.pieces_per_pack ?? null}, -1)
          and coalesce(sale_unit, '') = coalesce(${payload.sale_unit ?? null}, '')
          and coalesce(base_unit, '') = coalesce(${payload.base_unit ?? null}, '')
        order by product_uuid
        limit ${Math.max(0, duplicateBudget.remaining) + 1}`;
      if (duplicates.length) {
        const truncated = duplicates.length > duplicateBudget.remaining;
        if (truncated) duplicateBudget.truncated = true;
        let firstConflict = 0;
        let openedHere = 0;
        for (const dup of duplicates.slice(0, Math.max(0, duplicateBudget.remaining))) {
          const conflictId = await openConflictSafe(
            tx, "duplicate_product_candidate", "product",
            `duplicate:${[entityUuid, dup.product_uuid].sort().join(":")}`,
            { product_uuid: dup.product_uuid, canonical_name: dup.canonical_name,
              normalized_name: dup.normalized_name }, event);
          duplicateBudget.remaining -= 1;
          duplicateBudget.opened += 1;
          openedHere += 1;
          if (!firstConflict && conflictId) firstConflict = conflictId;
          if (!conflictId) duplicateBudget.truncated = true;
        }
        return await accepted(
          revision, "accepted_duplicate_candidate",
          firstConflict || undefined,
          { duplicate_candidate_count: openedHere,
            duplicate_candidates_truncated:
              truncated || duplicateBudget.truncated });
      }
    }
  } else if (entityType === "alias") {
    await tx`
      insert into eye_supremo.eye_identity_aliases
        (alias_uuid, product_uuid, scope, supplier_key, supplier_key_weak, description,
         normalized, supplier_code, supplier_code_normalized, status, method,
         decided_by, decided_at, valid_from, valid_to, revision,
         created_by_device, updated_by_device)
      values (${entityUuid}, ${payload.product_uuid}, ${payload.scope},
              ${payload.supplier_key ?? null}, ${payload.supplier_key_weak ?? false},
              ${payload.description}, ${payload.normalized},
              ${payload.supplier_code ?? null}, ${payload.supplier_code_normalized ?? null},
              ${payload.status}, ${payload.method ?? null}, ${payload.decided_by ?? null},
              ${payload.decided_at ?? null}, ${payload.valid_from ?? null},
              ${payload.valid_to ?? null}, ${revision}, ${event.device_id}, ${event.device_id})
      on conflict (alias_uuid) do update set
        product_uuid = excluded.product_uuid, scope = excluded.scope,
        supplier_key = excluded.supplier_key, supplier_key_weak = excluded.supplier_key_weak,
        description = excluded.description, normalized = excluded.normalized,
        supplier_code = excluded.supplier_code,
        supplier_code_normalized = excluded.supplier_code_normalized,
        status = excluded.status, method = excluded.method,
        decided_by = excluded.decided_by, decided_at = excluded.decided_at,
        valid_from = excluded.valid_from, valid_to = excluded.valid_to,
        revision = excluded.revision, updated_by_device = excluded.updated_by_device,
        updated_at = now()`;
  } else if (entityType === "relationship") {
    await tx`
      insert into eye_supremo.eye_identity_relationships
        (relationship_uuid, source_uuid, target_uuid, relation_type, status,
         method, decided_by, decided_at, revision)
      values (${entityUuid}, ${payload.source_uuid}, ${payload.target_uuid},
              ${payload.relation_type}, ${payload.status}, ${payload.method ?? null},
              ${payload.decided_by ?? null}, ${payload.decided_at ?? null}, ${revision})
      on conflict (relationship_uuid) do update set
        source_uuid = excluded.source_uuid, target_uuid = excluded.target_uuid,
        relation_type = excluded.relation_type, status = excluded.status,
        method = excluded.method, decided_by = excluded.decided_by,
        decided_at = excluded.decided_at, revision = excluded.revision,
        updated_at = now()`;
  } else if (entityType === "config") {
    await tx`
      insert into eye_supremo.eye_identity_product_configs
        (product_uuid, display_name, manufacturer, category, subcategory,
         pieces_per_pack, normalization_unit, revision, updated_by_device, updated_by_user)
      values (${entityUuid}, ${payload.display_name ?? null}, ${payload.manufacturer ?? null},
              ${payload.category ?? null}, ${payload.subcategory ?? null},
              ${payload.pieces_per_pack ?? null}, ${payload.normalization_unit ?? null},
              ${revision}, ${event.device_id}, ${actor})
      on conflict (product_uuid) do update set
        display_name = excluded.display_name, manufacturer = excluded.manufacturer,
        category = excluded.category, subcategory = excluded.subcategory,
        pieces_per_pack = excluded.pieces_per_pack,
        normalization_unit = excluded.normalization_unit, revision = excluded.revision,
        updated_by_device = excluded.updated_by_device,
        updated_by_user = excluded.updated_by_user, updated_at = now()`;
  } else if (entityType === "tracking") {
    await tx`
      insert into eye_supremo.eye_identity_product_tracking
        (product_uuid, enabled, revision, updated_by_device, updated_by_user)
      values (${entityUuid}, ${payload.enabled}, ${revision}, ${event.device_id}, ${actor})
      on conflict (product_uuid) do update set
        enabled = excluded.enabled, revision = excluded.revision,
        updated_by_device = excluded.updated_by_device,
        updated_by_user = excluded.updated_by_user, updated_at = now()`;
  }
  return await accepted(revision);
}

async function deviceSecretHash(body: Record<string, unknown>): Promise<string | null> {
  const secret = body.device_secret;
  if (typeof secret !== "string" || !/^[A-Za-z0-9_-]{43,128}$/.test(secret)) return null;
  return [...new Uint8Array(await crypto.subtle.digest(
    "SHA-256", new TextEncoder().encode(secret)))]
    .map((b) => b.toString(16).padStart(2, "0")).join("");
}
function secretMatches(stored: unknown, provided: string | null): boolean {
  if (typeof stored !== "string" || !provided || stored.length !== provided.length) return false;
  let diff = 0;
  for (let i = 0; i < stored.length; i++) diff |= stored.charCodeAt(i) ^ provided.charCodeAt(i);
  return diff === 0;
}

async function auditDevice(tx: Sql, deviceId: string, action: string, actor: string,
                           relatedDeviceId: string | null = null,
                           detail: Record<string, unknown> = {}): Promise<void> {
  await tx`
    insert into eye_supremo.eye_identity_device_audit
      (device_id, action, actor, related_device_id, detail)
    values (${deviceId}, ${action}, ${actor}, ${relatedDeviceId}, ${tx.json(detail)})`;
}

export async function registerIdentityDevice(
  sql: Sql, body: unknown, actor = "",
): Promise<Record<string, unknown>> {
  const owner = canonicalActor(actor) ?? "";
  if (!isRecord(body) || !boundedStructure(body, 6, 512) ||
      Object.keys(body).some((key) => !["contract_version", "device_id",
        "device_secret", "display_name", "app_version", "primary_claim",
        "action", "username", "pin"].includes(key)) ||
      body.contract_version !== IDENTITY_SYNC_CONTRACT ||
      !isUuid(body.device_id) || !owner ||
      (body.primary_claim !== undefined && typeof body.primary_claim !== "boolean") ||
      (body.display_name !== undefined && !isText(body.display_name, 120, true)) ||
      (body.app_version !== undefined && !isText(body.app_version, 64))) {
    return { ok: false, code: "device_registration_invalid", contract_version: IDENTITY_SYNC_CONTRACT, persisted: false };
  }
  const secretHash = await deviceSecretHash(body);
  if (!secretHash) {
    return { ok: false, code: "device_secret_required", contract_version: IDENTITY_SYNC_CONTRACT, persisted: false };
  }
  const input: Record<string, unknown> = { ...body, device_id: String(body.device_id).toLowerCase() };
  const displayName = typeof input.display_name === "string"
    ? sliceCodePoints(input.display_name.trim(), 120) : "PC Eye Supremo";
  const primaryClaim = input.primary_claim === true;
  const run = async (tx: Sql): Promise<Record<string, unknown>> => {
    await tx.unsafe("set local statement_timeout = '15s'");
    await tx.unsafe("set local lock_timeout = '5s'");
    await tx`select pg_advisory_xact_lock(153002)`;
    const existing = (await tx`
      select device_id, display_name, revoked_at, last_acked_seq, is_primary, owner_actor, device_secret_hash
      from eye_supremo.eye_identity_devices where device_id = ${input.device_id}
      limit 1 for update`)[0];
    if (existing?.revoked_at) {
      return { ok: false, code: "device_revoked", contract_version: IDENTITY_SYNC_CONTRACT,
               persisted: false, device_id: input.device_id, primary: false };
    }
    if (existing && (!existing.owner_actor || !existing.device_secret_hash)) {
      return { ok: false, code: "device_identity_unbound_requires_manual_claim",
               contract_version: IDENTITY_SYNC_CONTRACT, persisted: false,
               device_id: input.device_id, primary: false };
    }
    if (existing?.owner_actor && existing.owner_actor !== owner) {
      return { ok: false, code: "device_owner_mismatch", contract_version: IDENTITY_SYNC_CONTRACT,
               persisted: false, device_id: input.device_id, primary: false };
    }
    if (existing && !secretMatches(existing.device_secret_hash, secretHash)) {
      return { ok: false, code: "device_secret_mismatch", contract_version: IDENTITY_SYNC_CONTRACT,
               persisted: false, device_id: input.device_id, primary: false };
    }
    if (primaryClaim) {
      const primary = (await tx`
        select device_id from eye_supremo.eye_identity_devices
        where is_primary and revoked_at is null limit 1 for update`)[0];
      if (primary && primary.device_id !== input.device_id) {
        await auditDevice(tx, existing ? String(input.device_id) : primary.device_id,
                          "primary_claim_denied", owner,
                          existing ? primary.device_id : null,
                          { reason: "primary_device_mismatch",
                            attempted_device_id: String(input.device_id) });
        return { ok: false, code: "primary_device_mismatch", contract_version: IDENTITY_SYNC_CONTRACT,
                 persisted: false, device_id: input.device_id, primary: false };
      }
    }
    const rows = await tx`
      insert into eye_supremo.eye_identity_devices
        (device_id, display_name, app_version, contract_version, owner_actor,
         device_secret_hash, is_primary, primary_claimed_at, primary_claimed_by)
      values (${input.device_id}, ${displayName},
              ${typeof input.app_version === "string" ? input.app_version.slice(0, 64) : null},
              ${IDENTITY_SYNC_CONTRACT}, ${owner}, ${secretHash}, ${primaryClaim},
              ${primaryClaim ? new Date() : null}, ${primaryClaim ? owner : null})
      on conflict (device_id) do update set
        display_name = excluded.display_name,
        app_version = coalesce(excluded.app_version, eye_supremo.eye_identity_devices.app_version),
        contract_version = excluded.contract_version,
        owner_actor = eye_supremo.eye_identity_devices.owner_actor,
        device_secret_hash = eye_supremo.eye_identity_devices.device_secret_hash,
        is_primary = eye_supremo.eye_identity_devices.is_primary or excluded.is_primary,
        primary_claimed_at = case
          when excluded.is_primary and not eye_supremo.eye_identity_devices.is_primary
          then excluded.primary_claimed_at
          else eye_supremo.eye_identity_devices.primary_claimed_at end,
        primary_claimed_by = case
          when excluded.is_primary and not eye_supremo.eye_identity_devices.is_primary
          then excluded.primary_claimed_by
          else eye_supremo.eye_identity_devices.primary_claimed_by end
      returning device_id, display_name, revoked_at, last_acked_seq, is_primary, owner_actor`;
    const row = rows[0];
    if (!existing) {
      await auditDevice(tx, String(input.device_id), "register", owner, null,
                        { primary_claim: primaryClaim });
    }
    if (primaryClaim && !existing?.is_primary) {
      await auditDevice(tx, String(input.device_id), "primary_claim", owner);
    }
    const maxChangeSeq = Number((await tx`
      select coalesce(max(seq), 0)::bigint as max_seq
      from eye_supremo.eye_identity_changes`)[0]?.max_seq ?? 0);
    const lastAckedSeq = Math.min(
      Number(row.last_acked_seq ?? 0), maxChangeSeq);
    if (lastAckedSeq !== Number(row.last_acked_seq ?? 0)) {
      await tx`
        update eye_supremo.eye_identity_devices
        set last_acked_seq = ${lastAckedSeq}
        where device_id = ${input.device_id}`;
    }
    return {
      ok: true, code: "device_registered", contract_version: IDENTITY_SYNC_CONTRACT,
      persisted: true, device_id: row.device_id, display_name: row.display_name,
      primary: Boolean(row.is_primary), owner_actor: row.owner_actor,
      last_acked_seq: lastAckedSeq,
    };
  };
  return await beginIdentityTransaction(sql, run);
}

export async function manageIdentityDevice(
  sql: Sql, body: unknown, actor = "", action = "",
): Promise<Record<string, unknown>> {
  const owner = canonicalActor(actor) ?? "";
  if (!isRecord(body) || !boundedStructure(body, 6, 512) ||
      Object.keys(body).some((key) => !["contract_version", "device_id",
        "device_secret", "target_device_id", "confirm_primary_transfer",
        "confirm_revoke", "confirm_revoke_primary", "reason", "action", "username", "pin"].includes(key)) ||
      body.contract_version !== IDENTITY_SYNC_CONTRACT ||
      !isUuid(body.device_id) || !owner ||
      !["identity_revoke_device", "identity_transfer_primary"].includes(action) ||
      (action === "identity_transfer_primary" &&
        (!isUuid(body.target_device_id) ||
         // Self-transfer anche con case diverso dello stesso UUID.
         String(body.target_device_id).toLowerCase() ===
           String(body.device_id).toLowerCase() ||
         body.confirm_primary_transfer !== true)) ||
      (action === "identity_revoke_device" && body.confirm_revoke !== true) ||
      (body.reason !== undefined && !isText(body.reason, 240))) {
    return { ok: false, code: "device_management_invalid",
             contract_version: IDENTITY_SYNC_CONTRACT, persisted: false };
  }
  const secretHash = await deviceSecretHash(body);
  if (!secretHash) return { ok: false, code: "device_secret_required",
    contract_version: IDENTITY_SYNC_CONTRACT, persisted: false };
  const input: Record<string, unknown> = { ...body, device_id: String(body.device_id).toLowerCase(),
           ...(typeof body.target_device_id === "string"
             ? { target_device_id: String(body.target_device_id).toLowerCase() } : {}) };
  const run = async (tx: Sql): Promise<Record<string, unknown>> => {
    await tx.unsafe("set local statement_timeout = '15s'");
    await tx.unsafe("set local lock_timeout = '5s'");
    await tx`select pg_advisory_xact_lock(153002)`;
    const device = (await tx`
      select device_id, revoked_at, is_primary, owner_actor, device_secret_hash
      from eye_supremo.eye_identity_devices where device_id = ${input.device_id}
      limit 1 for update`)[0];
    if (!device) return { ok: false, code: "device_not_registered",
      contract_version: IDENTITY_SYNC_CONTRACT, persisted: false, device_id: input.device_id };
    if (!device.owner_actor || !device.device_secret_hash) {
      return { ok: false, code: "device_identity_unbound_requires_manual_claim",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false, device_id: input.device_id };
    }
    if (device.owner_actor !== owner) {
      return { ok: false, code: "device_owner_mismatch",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false, device_id: input.device_id };
    }
    if (!secretMatches(device.device_secret_hash, secretHash)) {
      return { ok: false, code: "device_secret_mismatch",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false, device_id: input.device_id };
    }
    if (action === "identity_revoke_device") {
      if (device.revoked_at) {
        // Seed incoerente revoked+primary: normalizza, mai primario revocato.
        if (device.is_primary) {
          await tx`
            update eye_supremo.eye_identity_devices set is_primary = false
            where device_id = ${input.device_id}`;
          await auditDevice(tx, String(input.device_id), "revoke", owner, null,
                            { was_primary: true, normalized_revoked_primary: true });
        }
        return { ok: true, code: "device_revoked", contract_version: IDENTITY_SYNC_CONTRACT,
                 persisted: true, device_id: input.device_id, primary: false, duplicate: true };
      }
      if (device.is_primary && input.confirm_revoke_primary !== true) {
        return { ok: false, code: "primary_revoke_requires_transfer_or_confirm",
          contract_version: IDENTITY_SYNC_CONTRACT, persisted: false, device_id: input.device_id };
      }
      await tx`
        update eye_supremo.eye_identity_devices
        set revoked_at = now(), revoked_by = ${owner},
            revoke_reason = ${typeof input.reason === "string" ? input.reason.slice(0, 240) : null},
            is_primary = false
        where device_id = ${input.device_id}`;
      await auditDevice(tx, String(input.device_id), "revoke", owner, null,
                        { was_primary: Boolean(device.is_primary),
                          reason: typeof input.reason === "string" ? input.reason.slice(0, 240) : null });
      return { ok: true, code: "device_revoked", contract_version: IDENTITY_SYNC_CONTRACT,
               persisted: true, device_id: input.device_id, primary: false };
    }
    if (device.revoked_at) {
      return { ok: false, code: "device_revoked",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false,
        device_id: input.device_id, target_device_id: input.target_device_id };
    }
    const target = (await tx`
      select device_id, revoked_at, is_primary, owner_actor, device_secret_hash
      from eye_supremo.eye_identity_devices where device_id = ${input.target_device_id}
      limit 1 for update`)[0];
    if (!target || target.revoked_at) {
      return { ok: false, code: target ? "device_revoked" : "device_not_registered",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false,
        device_id: input.device_id, target_device_id: input.target_device_id };
    }
    if (!target.owner_actor || !target.device_secret_hash) {
      return { ok: false, code: "device_identity_unbound_requires_manual_claim",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false,
        device_id: input.device_id, target_device_id: input.target_device_id };
    }
    if (target.owner_actor !== owner) {
      return { ok: false, code: "device_owner_mismatch",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false,
        device_id: input.device_id, target_device_id: input.target_device_id };
    }
    if (!device.is_primary) {
      return { ok: false, code: "primary_device_required",
        contract_version: IDENTITY_SYNC_CONTRACT, persisted: false,
        device_id: input.device_id, target_device_id: input.target_device_id };
    }
    await tx`
      update eye_supremo.eye_identity_devices set is_primary = false
      where device_id = ${input.device_id}`;
    await tx`
      update eye_supremo.eye_identity_devices
      set is_primary = true, primary_claimed_at = now(), primary_claimed_by = ${owner},
          owner_actor = owner_actor
      where device_id = ${input.target_device_id}`;
    await auditDevice(tx, String(input.device_id), "primary_transfer_out", owner,
                      String(input.target_device_id));
    await auditDevice(tx, String(input.target_device_id), "primary_transfer_in", owner,
                      String(input.device_id));
    return { ok: true, code: "primary_transferred", contract_version: IDENTITY_SYNC_CONTRACT,
             persisted: true, device_id: input.device_id,
             target_device_id: input.target_device_id, primary: false, target_primary: true };
  };
  return await beginIdentityTransaction(sql, run);
}

export async function identityEventDigests(
  event: Record<string, unknown>,
): Promise<{ event: string; content: string; legacyEvent: string; legacyContent: string }> {
  const digestOf = async (value: unknown) => [...new Uint8Array(
    await crypto.subtle.digest("SHA-256", new TextEncoder().encode(canonical(value))))]
    .map((b) => b.toString(16).padStart(2, "0")).join("");
  const clean = sanitizedIdentityEvent(event);
  const semantic = semanticIdentityEvent(event);
  const contentOf = (value: Record<string, unknown>) => {
    const content = { ...value };
    delete content.device_counter;
    delete content.occurred_at;
    delete content.base_revision;
    return content;
  };
  return {
    event: await digestOf(semantic),
    content: await digestOf(contentOf(semantic)),
    legacyEvent: await digestOf(clean),
    legacyContent: await digestOf(contentOf(clean)),
  };
}

async function beginIdentityTransaction<T>(
  sql: Sql, run: (tx: Sql) => Promise<T>,
): Promise<T> {
  let runCompleted = false;
  try {
    return await sql.begin(async (tx: Sql) => {
      const out = await run(tx);
      runCompleted = true;
      return out;
    });
  } catch (error) {
    // Errore dopo il completamento di run = fase commit: l'esito puo'
    // essere gia' persistito, mai dichiararlo semplicemente fallito.
    if (runCompleted && !(error instanceof IdentityGatewayUnavailableError)) {
      throw new IdentityGatewayUnavailableError("outcome_unknown");
    }
    throw error;
  }
}

export async function applyIdentityPush(
  sql: Sql, body: unknown, actor: string, rawBytes?: number, dryRun = false,
): Promise<IdentityPushResponse> {
  const validation = validateIdentitySyncBatch(body, actor, rawBytes);
  const base: IdentityPushResponse = {
    ok: false, code: validation.code, contract_version: IDENTITY_SYNC_CONTRACT,
    server_contract_versions: [IDENTITY_SYNC_CONTRACT], dry_run: dryRun,
    persisted: !dryRun, results: [], accepted: 0, duplicate: 0, conflict: 0,
    rejected: 0, extra_fields_ignored: validation.extra_fields_ignored,
    last_acked_seq: 0,
  };
  const batchCodes = new Set(["batch_not_object", "batch_too_large", "contract_unsupported",
    "device_id_invalid", "events_count_invalid", "actor_invalid", "payload_too_deep"]);
  const structuralCodes = new Set(["event_not_object", "contract_unsupported",
    "event_uuid_invalid", "event_uuid_duplicate_in_batch", "device_id_mismatch",
    "device_counter_invalid", "device_counter_not_increasing", "entity_type_unsupported",
    "entity_uuid_invalid", "change_type_invalid", "base_revision_invalid",
    "actor_mismatch", "occurred_at_invalid", "payload_not_object"]);
  const structural = validation.results.find((r) =>
    structuralCodes.has(r.code) || r.code.startsWith("forbidden_field:"));
  if (!isRecord(body) || !Array.isArray(body.events) ||
      validation.results.length !== body.events.length ||
      batchCodes.has(validation.code) || structural) {
    return { ...base, code: structural?.code ?? validation.code, persisted: false,
             results: [], rejected: Array.isArray((body as any)?.events) ? (body as any).events.length : 0 };
  }
  const events = body.events as Record<string, unknown>[];
  const cleanEvents = events.map((event) => sanitizedIdentityEvent(event));
  const input: Record<string, unknown> = { ...body, device_id: String(body.device_id).toLowerCase() };
  const secretHash = await deviceSecretHash(body);
  type PushRun = {
    results: IdentityPushResult[]; lastAckedSeq: number;
    duplicateTruncated: boolean;
  };
  const run = async (tx: Sql): Promise<PushRun> => {
    await tx.unsafe("set local statement_timeout = '15s'");
    await tx.unsafe("set local lock_timeout = '5s'");
    await tx`select pg_advisory_xact_lock(153002)`;
    const pushStartedAt = Date.now();
    let device = (await tx`
      select device_id, revoked_at, is_primary, owner_actor, device_secret_hash,
             last_acked_seq
      from eye_supremo.eye_identity_devices
      where device_id = ${input.device_id} limit 1 for update`)[0];
    if (!device && dryRun && secretHash) {
      await tx`
        insert into eye_supremo.eye_identity_devices
          (device_id, display_name, contract_version, owner_actor, device_secret_hash)
        values (${input.device_id}, 'PC Eye Supremo (shadow)', ${IDENTITY_SYNC_CONTRACT},
                ${canonicalActor(actor) ?? ""}, ${secretHash})
        on conflict (device_id) do nothing`;
      device = (await tx`
        select device_id, revoked_at, is_primary, owner_actor, device_secret_hash,
               last_acked_seq
        from eye_supremo.eye_identity_devices
        where device_id = ${input.device_id} limit 1 for update`)[0];
    }
    const results: IdentityPushResult[] = new Array(cleanEvents.length);
    let maxSeq = 0;
    const actorNorm = canonicalActor(actor) ?? "";
    const secretOk = Boolean(device && secretMatches(device.device_secret_hash, secretHash));
    const authorized = Boolean(device && !device.revoked_at && secretOk &&
      device.owner_actor === actorNorm && (dryRun || device.is_primary));
    const unauthorizedCode = !secretHash ? "device_secret_required"
      : !device ? "device_not_registered"
      : device.revoked_at ? "device_revoked"
      : !device.owner_actor || !device.device_secret_hash ? "device_identity_unbound_requires_manual_claim"
      : device.owner_actor !== actorNorm ? "device_owner_mismatch"
      : !secretOk ? "device_secret_mismatch" : "primary_device_required";
    const aliasSyncable = (payload: Record<string, unknown>) => {
      const today = new Date().toISOString().slice(0, 10);
      return payload.status === "confirmed" &&
        payload.supplier_key_weak !== true &&
        REFERENTE_METHODS.includes(String(payload.method)) &&
        isCanonicalActorField(payload.decided_by, true) &&
        !["system", "matcher", "unknown"].includes(String(payload.decided_by)) &&
        (!payload.valid_from || String(payload.valid_from) <= today) &&
        (!payload.valid_to || String(payload.valid_to) >= today);
    };
    const counterRejected = new Map<number, string>();
    const precomputed = new Map<number, IdentityPushResult>();
    const digests = new Map<number, Awaited<ReturnType<typeof identityEventDigests>>>();
    const priorRecoverableAttempts = new Map<number, number>();
    const recoverableCodes = new Set([
      "referenced_product_missing", "product_reference_provenance_unverified",
      "decision_reference_missing", "alias_reference_missing",
      "relationship_reference_missing", "config_reference_missing",
      "tracking_reference_missing", "dependency_missing_central",
      "product_reference_missing", "decision_suspended_until_c4",
      "merge_suspended_until_c4", "row_assertion_suspended_until_c6",
      "decision_effect_suspended_until_c4",
      "product_unmerge_suspended_until_c4",
      "product_unarchive_suspended_until_c4",
      "alias_terminal_resurrection_suspended_until_c4",
      "relationship_terminal_resurrection_suspended_until_c4",
      "referenced_product_not_confirmed",
      "identity_state_upgrade_without_decision",
      "base_revision_unknown", "archive_vs_confirm",
      "db_unique_conflict", "device_counter_reused",
      "alias_terminal_without_base_revision",
      "relationship_terminal_without_base_revision",
      "alias_terminal_orphans_provisional", "decision_alias_incoherent",
      "central_seed_incoherent",
    ]);
    const isRecoverableCode = (code: string) =>
      recoverableCodes.has(code) ||
      ["db_constraint:22001", "db_constraint:22003", "db_constraint:22007",
       "db_constraint:22008", "db_constraint:22P02", "db_constraint:23502",
       "db_constraint:23503", "db_constraint:23511", "db_constraint:23514",
       "db_constraint:23P01"].includes(code);
    const decorateRecoverable = (
      i: number, result: IdentityPushResult,
    ): IdentityPushResult => {
      if (!isRecoverableCode(result.code) ||
          (result.status !== "conflict" && result.status !== "rejected")) {
        return result;
      }
      const attempts = (priorRecoverableAttempts.get(i) ?? 0) + 1;
      const capExceeded = attempts >= IDENTITY_SYNC_MAX_RECOVERABLE_ATTEMPTS;
      return {
        ...result, recoverable_attempts: attempts,
        // Counter collision: outcome non registrabile (unique device+
        // counter occupato), retry dichiarato >0 allineato al backoff
        // minimo producer (30s), mai loop stretto a retry 0.
        retry_after_seconds: capExceeded ? 3600
          : result.code === "device_counter_reused"
          ? Math.max(30, attempts <= 1 ? 0
              : Math.min(3600, 15 * 2 ** (attempts - 1)))
          : attempts <= 1 ? 0
          : Math.min(3600, 15 * 2 ** (attempts - 1)),
        ...(capExceeded ? { recoverable_cap_exceeded: true } : {}),
      };
    };
    // Timestamp dell'evidenza che ha sbloccato il cap: l'outcome del
    // tentativo consuma l'evidenza (watermark >= evidenza, una volta sola).
    const capEvidenceAt = new Map<number, Date>();
    const capEvidenceKey = new Map<number, string>();

    // Riferimenti di un evento: entita', payload e summary decisionali.
    const eventRefs = (i: number): string[] => {
      const event = cleanEvents[i];
      const payload = event.payload as Record<string, unknown>;
      const summaryRefs: unknown[] = [];
      for (const summary of [payload.before_summary, payload.after_summary]) {
        if (isRecord(summary)) {
          summaryRefs.push(summary.product_uuid, summary.related_product_uuid,
            summary.alias_uuid);
        }
      }
      return [event.entity_uuid, payload.product_uuid,
        payload.related_product_uuid, payload.alias_uuid, payload.source_uuid,
        payload.target_uuid, payload.merged_into_uuid, payload.undo_of_uuid,
        ...summaryRefs]
        .filter((v): v is string => typeof v === "string")
        .map((v) => v.toLowerCase());
    };
    // Riferimenti centrali correnti per evento batch: retarget alias/
    // relationship dal prodotto root deve entrare nella barriera anche
    // se il payload nuovo punta altrove (closure reverse).
    let centralEventRefsCache: Map<number, string[]> | null = null;
    const centralEventRefs = async (): Promise<Map<number, string[]>> => {
      if (centralEventRefsCache) return centralEventRefsCache;
      const map = new Map<number, string[]>();
      const byType = (type: string) => cleanEvents
        .map((event, i) => ({ event, i }))
        .filter(({ event }) => event.entity_type === type &&
          isUuid(String(event.entity_uuid)));
      const aliasEvents = byType("alias");
      if (aliasEvents.length) {
        const rows = await tx`
          select alias_uuid, product_uuid from eye_supremo.eye_identity_aliases
          where alias_uuid = any(${aliasEvents.map(({ event }) => String(event.entity_uuid))}::uuid[])`;
        const byUuid = new Map<string, string>(rows.map((row: any) =>
          [String(row.alias_uuid), String(row.product_uuid)]));
        for (const { event, i } of aliasEvents) {
          const ref = byUuid.get(String(event.entity_uuid).toLowerCase());
          if (ref) map.set(i, [ref.toLowerCase()]);
        }
      }
      const relationshipEvents = byType("relationship");
      if (relationshipEvents.length) {
        const rows = await tx`
          select relationship_uuid, source_uuid, target_uuid
          from eye_supremo.eye_identity_relationships
          where relationship_uuid = any(${relationshipEvents.map(({ event }) => String(event.entity_uuid))}::uuid[])`;
        const byUuid = new Map<string, string[]>(rows.map((row: any) =>
          [String(row.relationship_uuid),
           [String(row.source_uuid), String(row.target_uuid)]]));
        for (const { event, i } of relationshipEvents) {
          const refs = byUuid.get(String(event.entity_uuid).toLowerCase());
          if (refs) map.set(i, refs.map((ref) => ref.toLowerCase()));
        }
      }
      const productEvents = byType("product");
      if (productEvents.length) {
        const rows = await tx`
          select product_uuid, merged_into_uuid
          from eye_supremo.eye_identity_products
          where product_uuid = any(${productEvents.map(({ event }) => String(event.entity_uuid))}::uuid[])`;
        const byUuid = new Map<string, unknown>(rows.map((row: any) =>
          [String(row.product_uuid), row.merged_into_uuid]));
        for (const { event, i } of productEvents) {
          const ref = byUuid.get(String(event.entity_uuid).toLowerCase());
          if (typeof ref === "string") map.set(i, [ref.toLowerCase()]);
        }
      }
      centralEventRefsCache = map;
      return map;
    };
    // Closure completa alias->prodotto->merged_into (batch E centrale:
    // target payload e target centrale divergenti restano entrambi),
    // decisione->riferimenti, prodotto->merged_into a catena. Query bulk
    // per frontiera, cache degli UUID gia' espansi.
    const batchAliasProducts = new Map<string, string[]>();
    const batchProductMerged = new Map<string, string[]>();
    const batchDecisionRefs = new Map<string, string[]>();
    cleanEvents.forEach((event, i) => {
      const payload = event.payload as Record<string, unknown>;
      const entityUuid = String(event.entity_uuid).toLowerCase();
      if (event.entity_type === "alias" &&
          typeof payload.product_uuid === "string") {
        batchAliasProducts.set(entityUuid,
          [...(batchAliasProducts.get(entityUuid) ?? []),
           payload.product_uuid.toLowerCase()]);
      }
      if (event.entity_type === "product" &&
          typeof payload.merged_into_uuid === "string") {
        batchProductMerged.set(entityUuid,
          [...(batchProductMerged.get(entityUuid) ?? []),
           payload.merged_into_uuid.toLowerCase()]);
      }
      if (event.entity_type === "decision") {
        batchDecisionRefs.set(entityUuid,
          [...(batchDecisionRefs.get(entityUuid) ?? []), ...eventRefs(i)]);
      }
    });
    type Closure = {
      refs: Set<string>;
      addSeeds: (seeds: string[]) => Promise<void>;
    };
    const newClosure = (): Closure => {
      const refs = new Set<string>();
      const expanded = new Set<string>();
      const addSeeds = async (seeds: string[]): Promise<void> => {
        let frontier = [...new Set(seeds.map((s) => s.toLowerCase()))]
          .filter((s) => isUuid(s) && !expanded.has(s));
        for (const seed of seeds) refs.add(seed.toLowerCase());
        while (frontier.length) {
          if (refs.size > 5_000 || expanded.size > 5_000) {
            throw new IdentityGatewayUnavailableError("temporarily_unavailable");
          }
          for (const uuid of frontier) expanded.add(uuid);
          const discovered: string[] = [];
          const discover = (value: unknown) => {
            if (typeof value === "string" && isUuid(value)) {
              const uuid = value.toLowerCase();
              if (!refs.has(uuid)) { refs.add(uuid); }
              if (!expanded.has(uuid)) discovered.push(uuid);
            }
          };
          for (const uuid of frontier) {
            for (const ref of batchAliasProducts.get(uuid) ?? []) discover(ref);
            for (const ref of batchProductMerged.get(uuid) ?? []) discover(ref);
            for (const ref of batchDecisionRefs.get(uuid) ?? []) discover(ref);
          }
          const aliasRows = await tx`
            select alias_uuid, product_uuid
            from eye_supremo.eye_identity_aliases
            where alias_uuid = any(${frontier}::uuid[]) limit 5001`;
          const productRows = await tx`
            select product_uuid, merged_into_uuid
            from eye_supremo.eye_identity_products
            where product_uuid = any(${frontier}::uuid[]) limit 5001`;
          const decisionRows = await tx`
            select decision_uuid, product_uuid, related_product_uuid,
                   alias_uuid, undo_of_uuid
            from eye_supremo.eye_identity_decisions
            where decision_uuid = any(${frontier}::uuid[]) limit 5001`;
          // Inversi bulk (indici merged_into / aliases product): root B
          // copre la catena C->...->B e gli alias centrali su ogni anello,
          // anche se il payload dipendente retargeta altrove. Fan-out
          // limitato agli alias/figli merged reali della frontiera.
          const mergedChildRows = await tx`
            select product_uuid from eye_supremo.eye_identity_products
            where merged_into_uuid = any(${frontier}::uuid[]) limit 5001`;
          const aliasOnProductRows = await tx`
            select alias_uuid from eye_supremo.eye_identity_aliases
            where product_uuid = any(${frontier}::uuid[]) limit 5001`;
          for (const row of aliasRows) discover(row.product_uuid);
          for (const row of productRows) discover(row.merged_into_uuid);
          for (const row of mergedChildRows) discover(row.product_uuid);
          for (const row of aliasOnProductRows) discover(row.alias_uuid);
          for (const row of decisionRows) {
            discover(row.product_uuid);
            discover(row.related_product_uuid);
            discover(row.alias_uuid);
            discover(row.undo_of_uuid);
          }
          frontier = [...new Set(discovered)].filter((s) => !expanded.has(s));
        }
      };
      return { refs, addSeeds };
    };
    // Closure approssimata (sovra-insieme) dei root sospesi del batch:
    // serve al cap decision_effect per sapere se il root e' ancora presente.
    let batchRootClosure: Closure | null = null;
    let batchResolvedRootClosure: Closure | null = null;
    const suspendedRootClosure = async (): Promise<{
      unresolved: Set<string>; resolved: Set<string>;
    }> => {
      if (!batchRootClosure) {
        batchRootClosure = newClosure();
        batchResolvedRootClosure = newClosure();
        const rootIndicesCap: number[] = [];
        cleanEvents.forEach((event, i) => {
          const payload = event.payload as Record<string, unknown>;
          if ((event.entity_type === "decision" &&
               ["undo", "resolve_conflict", "merge", "archive", "unarchive"]
                 .includes(String(payload.action))) ||
              (event.entity_type === "product" && payload.status === "merged")) {
            rootIndicesCap.push(i);
          }
        });
        // Root gia' risolto a centrale (stessa logica barriera) non
        // tiene chiuso il cap decision_effect.
        const productUuids = [...new Set(rootIndicesCap.flatMap((i) => {
          const payload = cleanEvents[i].payload as Record<string, unknown>;
          return [cleanEvents[i].entity_uuid, payload.product_uuid]
            .filter((v): v is string => typeof v === "string" && isUuid(v));
        }))];
        const productRows = productUuids.length ? await tx`
          select product_uuid, status, merged_into_uuid
          from eye_supremo.eye_identity_products
          where product_uuid = any(${productUuids}::uuid[])` : [];
        const productByUuid = new Map<string, any>(
          productRows.map((row: any) => [String(row.product_uuid), row]));
        const conflictIds = [...new Set(rootIndicesCap
          .map((i) => (cleanEvents[i].payload as any).conflict_id)
          .filter((v: unknown) => typeof v === "number"))];
        const conflictRows = conflictIds.length ? await tx`
          select conflict_id, status from eye_supremo.eye_identity_conflicts
          where conflict_id = any(${conflictIds}::bigint[])` : [];
        const conflictByIdCap = new Map<number, any>(
          conflictRows.map((row: any) => [Number(row.conflict_id), row]));
        const undoTargets = [...new Set(rootIndicesCap
          .map((i) => (cleanEvents[i].payload as any).undo_of_uuid)
          .filter((v: unknown): v is string =>
            typeof v === "string" && isUuid(v)))];
        const undoneRows = undoTargets.length ? await tx`
          select undo_of_uuid from eye_supremo.eye_identity_decisions
          where undo_of_uuid = any(${undoTargets}::uuid[])` : [];
        const undoneTargets = new Set<string>(
          undoneRows.map((row: any) => String(row.undo_of_uuid)));
        const decisionRows = undoTargets.length ? await tx`
          select decision_uuid from eye_supremo.eye_identity_decisions
          where decision_uuid = any(${undoTargets}::uuid[])` : [];
        const centralDecisions = new Set<string>(
          decisionRows.map((row: any) => String(row.decision_uuid)));
        const seeds: string[] = [];
        const resolvedSeeds: string[] = [];
        for (const i of rootIndicesCap) {
          const event = cleanEvents[i];
          const payload = event.payload as Record<string, unknown>;
          let resolved = false;
          if (event.entity_type === "product" && payload.status === "merged") {
            const product = productByUuid.get(String(event.entity_uuid));
            if (product?.status === "merged" &&
                product.merged_into_uuid === payload.merged_into_uuid) {
              resolved = true;
            }
          }
          if (payload.action === "resolve_conflict") {
            const conflict = conflictByIdCap.get(Number(payload.conflict_id));
            if (conflict && conflict.status !== "open") resolved = true;
          }
          if (payload.action === "undo" &&
              typeof payload.undo_of_uuid === "string" &&
              centralDecisions.has(payload.undo_of_uuid.toLowerCase()) &&
              undoneTargets.has(payload.undo_of_uuid.toLowerCase())) {
            resolved = true;
          }
          if (["merge", "archive", "unarchive"].includes(String(payload.action)) &&
              typeof payload.product_uuid === "string") {
            const product = productByUuid.get(payload.product_uuid.toLowerCase());
            if (product && ((payload.action === "archive" &&
                              product.status === "archived") ||
                (payload.action === "unarchive" && product.status === "active") ||
                (payload.action === "merge" && product.status === "merged" &&
                 product.merged_into_uuid === payload.related_product_uuid))) {
              resolved = true;
            }
          }
          if (!resolved) seeds.push(...eventRefs(i));
          else resolvedSeeds.push(...eventRefs(i));
        }
        await batchRootClosure.addSeeds(seeds);
        await batchResolvedRootClosure!.addSeeds(resolvedSeeds);
      }
      return { unresolved: batchRootClosure.refs,
               resolved: batchResolvedRootClosure!.refs };
    };

    if (authorized) {
      const eventUuids = cleanEvents.map((e) => String(e.event_uuid));
      const counters = cleanEvents.map((e) => Number(e.device_counter));
      const maxRow = (await tx`
        select coalesce(max(device_counter), 0)::bigint as max_counter
        from eye_supremo.eye_identity_counter_ledger
        where device_id = ${input.device_id}`)[0];
      let priorMax = Number(maxRow?.max_counter ?? 0);
      const priorOutcomeRows = await tx`
        select * from eye_supremo.eye_identity_event_outcomes
        where event_uuid = any(${eventUuids}::uuid[])
        order by event_uuid, device_counter desc`;
      const priorOutcomesByEvent = new Map<string, any[]>();
      for (const row of priorOutcomeRows) {
        const key = String(row.event_uuid);
        priorOutcomesByEvent.set(key, [...(priorOutcomesByEvent.get(key) ?? []), row]);
      }
      const outcomeSeqs = priorOutcomeRows
        .map((row: any) => Number(row.seq)).filter((seq: number) => seq > 0);
      const priorChangeRows = await tx`
        select * from eye_supremo.eye_identity_changes
        where event_uuid = any(${eventUuids}::uuid[])
           or seq = any(${outcomeSeqs}::bigint[])`;
      const changeBySeq = new Map<number, any>(
        priorChangeRows.map((row: any) => [Number(row.seq), row]));
      const priorConflictRows = await tx`
        select * from eye_supremo.eye_identity_conflicts
        where conflict_id in (select conflict_id
          from eye_supremo.eye_identity_event_outcomes
          where event_uuid = any(${eventUuids}::uuid[])
            and conflict_id is not null)`;
      const conflictById = new Map<number, any>(
        priorConflictRows.map((row: any) => [Number(row.conflict_id), row]));
      const outcomeCollisions = await tx`
        select * from eye_supremo.eye_identity_event_outcomes
        where device_counter = any(${counters}::bigint[])
          and (device_id = ${input.device_id}
               or event_uuid = any(${eventUuids}::uuid[]))`;
      const ledgerCollisions = await tx`
        select * from eye_supremo.eye_identity_counter_ledger
        where device_counter = any(${counters}::bigint[])
          and (device_id = ${input.device_id}
               or event_uuid = any(${eventUuids}::uuid[]))`;
      const ledgerByEvent = await tx`
        select * from eye_supremo.eye_identity_counter_ledger
        where event_uuid = any(${eventUuids}::uuid[])`;
      const entityKeys = new Set<string>();
      for (const [type, table, key] of [
        ["product", "eye_identity_products", "product_uuid"],
        ["alias", "eye_identity_aliases", "alias_uuid"],
        ["relationship", "eye_identity_relationships", "relationship_uuid"],
        ["config", "eye_identity_product_configs", "product_uuid"],
        ["tracking", "eye_identity_product_tracking", "product_uuid"],
        ["decision", "eye_identity_decisions", "decision_uuid"],
      ] as const) {
        const uuids = cleanEvents.filter((e) => e.entity_type === type)
          .map((e) => String(e.entity_uuid));
        if (!uuids.length) continue;
        const rows = await tx.unsafe(
          `select ${key} as entity_uuid from eye_supremo.${table} where ${key} = any($1::uuid[])`,
          [uuids]);
        for (const row of rows) entityKeys.add(`${type}:${row.entity_uuid}`);
      }
      // C6: l'entità row_assertion non vive in una tabella registro: la
      // sua esistenza centrale è il change log stesso (l'asserzione è
      // applicata sulle colonne identità della riga fattura).
      const rowAssertionUuids = cleanEvents
        .filter((e) => e.entity_type === "row_assertion")
        .map((e) => String(e.entity_uuid));
      if (rowAssertionUuids.length) {
        const changeRows = await tx`
          select distinct entity_uuid from eye_supremo.eye_identity_changes
          where entity_type = 'row_assertion'
            and entity_uuid = any(${rowAssertionUuids}::uuid[])`;
        for (const row of changeRows) entityKeys.add(`row_assertion:${row.entity_uuid}`);
      }
      const byCounter = (rows: any[]) => {
        const map = new Map<number, any[]>();
        for (const row of rows) {
          const key = Number(row.device_counter);
          map.set(key, [...(map.get(key) ?? []), row]);
        }
        return map;
      };
      const outcomeByCounter = byCounter(outcomeCollisions);
      const ledgerByCounter = byCounter(ledgerCollisions);
      await Promise.all(cleanEvents.map(async (clean, i) => {
        digests.set(i, await identityEventDigests(clean));
      }));
      const challengerEvents = (conflict: any): Record<string, unknown>[] => {
        const challenger = conflict?.challenger;
        if (!isRecord(challenger)) return [];
        const list = Array.isArray(challenger.challengers)
          ? challenger.challengers : [];
        return [challenger.latest, challenger.first_challenger,
                challenger.latest_challenger, ...list, challenger]
          .filter(isRecord);
      };
      const challengerMatches = (conflict: any, clean: Record<string, unknown>) =>
        challengerEvents(conflict).some((challenger) =>
          challenger.entity_type === clean.entity_type &&
          String(challenger.entity_uuid).toLowerCase() ===
            String(clean.entity_uuid).toLowerCase() &&
          String(challenger.device_id).toLowerCase() ===
            String(clean.device_id).toLowerCase() &&
          challenger.actor === actorNorm &&
          isRecord(challenger.payload) &&
          samePayload(challenger.payload, clean.payload as Record<string, unknown>,
                      ["decision_uuid"]));
      const challengerEvicted = (conflict: any, clean: Record<string, unknown>) =>
        Number(conflict?.challenger?.challenger_count) > 20 &&
        (conflict.entity_type === clean.entity_type ||
         conflict.conflict_type === "duplicate_product_candidate");
      const outcomeCoherent = (outcome: any, i: number): boolean => {
        const clean = cleanEvents[i];
        const digest = digests.get(i)!;
        if (outcome.actor !== actorNorm ||
            ![digest.content, digest.legacyContent].includes(outcome.content_hash)) {
          return false;
        }
        const ledger = ledgerByEvent.find((row: any) =>
          row.device_id === outcome.device_id &&
          Number(row.device_counter) === Number(outcome.device_counter) &&
          row.event_uuid === outcome.event_uuid);
        if (!ledger || ledger.event_hash !== outcome.event_hash ||
            ledger.actor !== outcome.actor) return false;
        // created_at futuro oltre skew (5 min, come producer): outcome
        // incoerente, retry_after non resta congelato nel futuro.
        const outcomeAt = new Date(outcome.created_at).getTime();
        if (Number.isNaN(outcomeAt) || outcomeAt > Date.now() + 300_000) {
          return false;
        }
        const seq = Number(outcome.seq), revision = Number(outcome.revision);
        const conflictId = Number(outcome.conflict_id);
        const conflict = conflictId > 0 ? conflictById.get(conflictId) : null;
        const change = seq > 0 ? changeBySeq.get(seq) : null;
        const codeEntityOk = (() => {
          const code = String(outcome.code);
          if (code.startsWith("alias_") || code === "duplicate_alias_semantic") {
            return clean.entity_type === "alias";
          }
          if (code.startsWith("product_") || code.startsWith("duplicate_product")) {
            return clean.entity_type === "product";
          }
          if (code === "decision_effect_suspended_until_c4") return true;
          if (code.startsWith("decision_") || code === "duplicate_decision" ||
              code === "duplicate_idempotency_key") {
            return clean.entity_type === "decision";
          }
          if (code.startsWith("relationship_") ||
              code === "duplicate_relationship_semantic") {
            return clean.entity_type === "relationship";
          }
          if (code.startsWith("config_")) return clean.entity_type === "config";
          if (code.startsWith("tracking_")) return clean.entity_type === "tracking";
          if (code.startsWith("row_assertion_")) {
            return clean.entity_type === "row_assertion";
          }
          return true;
        })();
        if (!codeEntityOk) return false;
        const changeCoherent = Boolean(change &&
          change.entity_type === clean.entity_type &&
          (change.entity_uuid === clean.entity_uuid ||
           outcome.code === "duplicate_idempotency_key") &&
          Number(change.revision) === revision &&
          isRecord(change.payload) &&
          samePayload(change.payload, clean.payload as Record<string, unknown>,
                      ["decision_uuid"]));
        if (outcome.status === "accepted") {
          if (!OUTCOME_ACCEPTED_CODES.has(String(outcome.code)) ||
              !(seq > 0) || !(revision > 0) || !changeCoherent ||
              !entityKeys.has(`${clean.entity_type}:${clean.entity_uuid}`) ||
              change.event_uuid !== clean.event_uuid ||
              change.actor !== actorNorm || change.device_id !== outcome.device_id ||
              Number(change.device_counter) !== Number(outcome.device_counter)) {
            return false;
          }
          // duplicate_candidate senza conflict_id = cap globale/openConflict
          // fail dichiarato truncated: replay duplicate resta coerente.
          return outcome.code === "accepted_duplicate_candidate"
            ? outcome.conflict_id == null ||
              Boolean(conflict && (challengerMatches(conflict, clean) ||
                challengerEvicted(conflict, clean)))
            : outcome.conflict_id == null;
        }
        if (outcome.status === "duplicate") {
          if (!OUTCOME_DUPLICATE_CODES.has(String(outcome.code)) ||
              !(seq > 0) || !(revision > 0) || !changeCoherent) return false;
          if (outcome.code !== "duplicate_idempotency_key" &&
              change.entity_uuid !== clean.entity_uuid) return false;
          // Duplicate: la change e' quella dell'evento originale gia'
          // accettato (device/counter propri, anche altro PC), non
          // dell'evento duplicato; coerenza su entita'/payload/revision
          // sopra, mai ack con seq di contenuto diverso.
          if (!isCanonicalActorField(change.actor, true) ||
              !isUuid(String(change.device_id)) ||
              !(Number(change.device_counter) > 0)) {
            return false;
          }
          return outcome.conflict_id == null ||
            Boolean(conflict && (challengerMatches(conflict, clean) ||
              challengerEvicted(conflict, clean)));
        }
        if (outcome.status === "conflict") {
          const code = String(outcome.code);
          const knownConflict = OUTCOME_CONFLICT_CODES.has(code);
          if (!knownConflict || outcome.seq != null || outcome.revision != null) return false;
          // Conflict senza ID = openConflict fallita (loggata): outcome
          // coerente e recuperabile con counter nuovo, replay stabile.
          if (outcome.conflict_id == null) return true;
          return Boolean(conflict &&
            (conflict.entity_type === clean.entity_type ||
             conflict.conflict_type === "duplicate_product_candidate") &&
            (challengerMatches(conflict, clean) ||
             challengerEvicted(conflict, clean)));
        }
        if (outcome.status === "rejected") {
          const code = String(outcome.code);
          // db_constraint solo per SQLSTATE dati riconosciuti: un codice
          // sconosciuto (es. seed 99999) non e' outcome stabile coerente,
          // mai replay non-recoverable permanente (fail-closed a monte).
          // db_constraint solo SQLSTATE dati riconosciuti e mai 23505
          // (quello e' db_unique_conflict conflict): seed sconosciuto
          // non e' outcome stabile coerente.
          const knownRejected = OUTCOME_REJECTED_CODES.has(code) ||
            (code.startsWith("db_constraint:") &&
             code !== "db_constraint:23505" &&
             IDENTITY_DATA_CONSTRAINT_CODES.has(code.slice("db_constraint:".length)));
          return knownRejected && outcome.seq == null &&
            outcome.revision == null && outcome.conflict_id == null;
        }
        return false;
      };
      const replayResult = (i: number, outcome: any): IdentityPushResult => {
        const positive = (v: unknown) => v != null && Number(v) > 0 ? Number(v) : undefined;
        const seq = positive(outcome.seq), revision = positive(outcome.revision);
        const conflictId = positive(outcome.conflict_id);
        return {
          event_uuid: String(cleanEvents[i].event_uuid),
          status: outcome.status === "accepted" ? "duplicate" : outcome.status,
          code: outcome.status === "accepted" ? "duplicate_event" : outcome.code,
          ...(seq ? { seq } : {}), ...(revision ? { revision } : {}),
          ...(conflictId ? { conflict_id: conflictId } : {}),
          extra_fields_ignored: validation.results[i].extra_fields_ignored,
        };
      };
      const mismatchResult = (i: number): IdentityPushResult => ({
        event_uuid: String(cleanEvents[i].event_uuid), status: "rejected",
        code: "event_uuid_payload_mismatch",
        extra_fields_ignored: validation.results[i].extra_fields_ignored,
      });
      const ledgerEligible: number[] = [];
      const sortedIndices = cleanEvents.map((_, index) => index).sort((a, b) =>
        Number(cleanEvents[a].device_counter) - Number(cleanEvents[b].device_counter));
      for (const i of sortedIndices) {
        const clean = cleanEvents[i];
        const counter = Number(clean.device_counter);
        const digest = digests.get(i)!;
        const contentMatches = (row: any) =>
          [digest.content, digest.legacyContent].includes(row.content_hash);
        const eventHashMatches = (row: any) =>
          [digest.event, digest.legacyEvent].includes(row.event_hash);
        const outcomeRows = (outcomeByCounter.get(counter) ?? []).filter((r: any) =>
          r.device_id === input.device_id || r.event_uuid === clean.event_uuid);
        const ledgerRows = (ledgerByCounter.get(counter) ?? []).filter((r: any) =>
          r.device_id === input.device_id || r.event_uuid === clean.event_uuid);
        const exactOutcome = outcomeRows.find((r: any) =>
          r.device_id === input.device_id && r.event_uuid === clean.event_uuid);
        const exactLedger = ledgerRows.find((r: any) =>
          r.device_id === input.device_id && r.event_uuid === clean.event_uuid);
        const otherCollision =
          outcomeRows.some((r: any) => r !== exactOutcome) ||
          ledgerRows.some((r: any) => r !== exactLedger);
        if (otherCollision) {
          counterRejected.set(i, "device_counter_reused");
          continue;
        }
        const priorCandidates = priorOutcomesByEvent.get(String(clean.event_uuid)) ?? [];
        const matchingPriors = priorCandidates.filter((r: any) =>
          r.actor === actorNorm && contentMatches(r));
        // Prior di altro device non avvelena il device corrente fuori
        // exact counter; mismatch rilevante solo stesso device.
        const mismatchedPrior = priorCandidates.some((r: any) =>
          r.device_id === input.device_id &&
          (r.actor !== actorNorm || !contentMatches(r)));
        const recoverableOutcome = (outcome: any) => {
          if (isRecoverableCode(String(outcome.code))) return true;
          if (outcome.status === "conflict" && outcome.conflict_id == null) return true;
          const conflict = outcome.conflict_id == null
            ? null : conflictById.get(Number(outcome.conflict_id));
          return Boolean(conflict && conflict.status !== "open");
        };
        const coherentRecoverablePriors = matchingPriors.filter((r: any) =>
          outcomeCoherent(r, i) && recoverableOutcome(r));
        const attempts = coherentRecoverablePriors.length;
        priorRecoverableAttempts.set(i, attempts);
        // Backoff dal tentativo matching piu' recente, non dall'exact
        // replay di un tentativo vecchio.
        const latestRecoverableAt = coherentRecoverablePriors.reduce(
          (max: number, r: any) => Math.max(max,
            new Date(r.created_at).getTime() || 0), 0);
        const elapsedSinceLatest = () => latestRecoverableAt
          ? Math.max(0, (Date.now() - latestRecoverableAt) / 1000) : 0;
        if (exactOutcome) {
          if (!contentMatches(exactOutcome) || exactOutcome.actor !== actorNorm ||
              !eventHashMatches(exactOutcome)) {
            precomputed.set(i, mismatchResult(i));
          } else if (!outcomeCoherent(exactOutcome, i)) {
            counterRejected.set(i, "device_counter_reused");
          } else {
            const replay = replayResult(i, exactOutcome);
            if (recoverableOutcome(exactOutcome)) {
              const exactAttempts = Math.max(1, attempts);
              const capExceeded = exactAttempts >=
                IDENTITY_SYNC_MAX_RECOVERABLE_ATTEMPTS;
              const delaySeconds = exactAttempts <= 1 ? 0
                : Math.min(3600, 15 * 2 ** (exactAttempts - 1));
              const elapsed = elapsedSinceLatest();
              precomputed.set(i, { ...replay,
                recoverable_attempts: exactAttempts,
                retry_after_seconds: Math.max(0, Math.ceil(
                  (capExceeded ? 3600 : delaySeconds) - elapsed)),
                ...(capExceeded ? { recoverable_cap_exceeded: true } : {}) });
            } else {
              precomputed.set(i, replay);
            }
          }
          continue;
        }
        if (exactLedger) {
          // Replay con counter nuovo gia' consumato: stesso counter di nuovo
          // deve ridare duplicate/conflict/mismatch, non counter_reused.
          if (exactLedger.actor !== actorNorm || !eventHashMatches(exactLedger)) {
            counterRejected.set(i, "device_counter_reused");
            continue;
          }
          const prior = matchingPriors.find((r: any) => outcomeCoherent(r, i)) ??
            matchingPriors[0];
          if (mismatchedPrior || !prior) {
            precomputed.set(i, mismatchResult(i));
          } else if (!outcomeCoherent(prior, i)) {
            counterRejected.set(i, "device_counter_reused");
          } else {
            const replay = replayResult(i, prior);
            if (recoverableOutcome(prior) &&
                attempts >= IDENTITY_SYNC_MAX_RECOVERABLE_ATTEMPTS) {
              const elapsed = elapsedSinceLatest();
              precomputed.set(i, { ...replay, recoverable_attempts: attempts,
                retry_after_seconds: Math.max(0, Math.ceil(3600 - elapsed)),
                recoverable_cap_exceeded: true });
            } else if (recoverableOutcome(prior) && attempts >= 2) {
              const delaySeconds = Math.min(3600, 15 * 2 ** (attempts - 1));
              const elapsed = elapsedSinceLatest();
              precomputed.set(i, { ...replay, recoverable_attempts: attempts,
                ...(elapsed < delaySeconds
                  ? { retry_after_seconds: Math.min(3600,
                      Math.ceil(delaySeconds - elapsed)) }
                  : {}) });
            } else {
              precomputed.set(i, replay);
            }
          }
          continue;
        }
        const consumeReplayCounter = () => {
          if (counter > priorMax) {
            ledgerEligible.push(i);
            priorMax = counter;
          }
        };
        if (mismatchedPrior) {
          if (counter <= priorMax) {
            counterRejected.set(i, "device_counter_not_monotonic");
          } else {
            precomputed.set(i, mismatchResult(i));
            consumeReplayCounter();
          }
          continue;
        }
        if (matchingPriors.length) {
          const coherentPriors = matchingPriors.filter((r: any) => outcomeCoherent(r, i));
          if (!coherentPriors.length) {
            counterRejected.set(i, "device_counter_reused");
            continue;
          }
          const settled = coherentPriors.find((r: any) => !recoverableOutcome(r));
          const latest = coherentPriors[0];
          if (settled) {
            if (counter <= priorMax) {
              counterRejected.set(i, "device_counter_not_monotonic");
            } else {
              precomputed.set(i, replayResult(i, settled));
              consumeReplayCounter();
            }
            continue;
          }
          if (counter <= Number(latest.device_counter) || counter <= priorMax) {
            counterRejected.set(i, "device_counter_not_monotonic");
            continue;
          }
          let capEvidence = false;
          if (attempts >= IDENTITY_SYNC_MAX_RECOVERABLE_ATTEMPTS) {
            // Evidenza pertinente al codice, mai un semplice "tocco":
            // o lo stato centrale ora soddisfa la precondizione fallita
            // (il codice non puo' ricorrere: evidenza consumata dal
            // tentativo), o un'entita' pertinente e' cambiata nella
            // finestra (watermark ultimo tentativo, ora DB + 5s]: niente
            // evidenza futura/irrilevante che riapplica all'infinito.
            const q = clean.payload as Record<string, unknown>;
            const code = String(latest.code);
            const watermark = latestRecoverableAt
              ? new Date(latestRecoverableAt) : null;
            const dbNow = new Date((await tx`select now() as at`)[0].at);
            const windowEnd = new Date(dbNow.getTime() + 5_000);
            const tables: Record<string, [string, string, string]> = {
              product: ["eye_identity_products", "product_uuid", "updated_at"],
              alias: ["eye_identity_aliases", "alias_uuid", "updated_at"],
              relationship: ["eye_identity_relationships", "relationship_uuid", "updated_at"],
              config: ["eye_identity_product_configs", "product_uuid", "updated_at"],
              tracking: ["eye_identity_product_tracking", "product_uuid", "updated_at"],
              decision: ["eye_identity_decisions", "decision_uuid", "created_at"],
            };
            const rowCache = new Map<string, any>();
            const rowOf = async (type: string, uuid: unknown) => {
              if (typeof uuid !== "string" || !tables[type]) return null;
              const key = `${type}:${uuid.toLowerCase()}`;
              if (!rowCache.has(key)) {
                const [table, column] = tables[type];
                rowCache.set(key, (await tx.unsafe(
                  `select * from eye_supremo.${table} where ${column} = $1 limit 1`,
                  [uuid.toLowerCase()]))[0] ?? null);
              }
              return rowCache.get(key);
            };
            const productRefs: string[] = clean.entity_type === "alias" ||
                clean.entity_type === "config" || clean.entity_type === "tracking"
              ? [String(q.product_uuid)]
              : clean.entity_type === "relationship"
              ? [String(q.source_uuid), String(q.target_uuid)]
              : clean.entity_type === "decision"
              ? [q.product_uuid, q.related_product_uuid]
                  .filter((v): v is string => typeof v === "string")
              : clean.entity_type === "product" && q.merged_into_uuid
              ? [String(q.merged_into_uuid)] : [];
            const tombstone =
              (clean.entity_type === "alias" &&
                ["superseded", "expired", "rejected"].includes(String(q.status))) ||
              (clean.entity_type === "relationship" &&
                ["superseded", "expired"].includes(String(q.status))) ||
              (clean.entity_type === "config" &&
                ["display_name", "manufacturer", "category", "subcategory",
                 "pieces_per_pack", "normalization_unit"]
                  .every((k) => q[k] == null)) ||
              (clean.entity_type === "tracking" && q.enabled === false);
            const aliasExempt = clean.entity_type === "alias" &&
              q.status === "confirmed" && q.supplier_key_weak !== true;
            const productSatisfies = async (ref: string): Promise<boolean> => {
              const row = await rowOf("product", ref);
              if (!row) return false;
              if (row.status !== "active") return tombstone;
              return row.identity_state === "confirmed" || tombstone ||
                aliasExempt || await centralReferenteEvidence(tx, ref);
            };
            const allProductsSatisfy = async (): Promise<boolean> => {
              for (const ref of productRefs) {
                if (!await productSatisfies(ref)) return false;
              }
              return productRefs.length > 0;
            };
            const allRefsPresent = async (): Promise<boolean> => {
              for (const ref of productRefs) {
                if (!await rowOf("product", ref)) return false;
              }
              // alias_uuid/undo_of_uuid sono riferimenti solo se diversi
              // dall'entita' stessa (alias che si crea non e' un riferimento).
              const aliasRef = typeof q.alias_uuid === "string" &&
                  q.alias_uuid !== clean.entity_uuid ? q.alias_uuid : null;
              const undoRef = typeof q.undo_of_uuid === "string" &&
                  q.undo_of_uuid !== clean.entity_uuid ? q.undo_of_uuid : null;
              if (aliasRef && !await rowOf("alias", aliasRef)) return false;
              if (undoRef && !await rowOf("decision", undoRef)) return false;
              return productRefs.length > 0 || Boolean(aliasRef || undoRef);
            };
            const windowEvidence = async (
              refs: Array<[string, unknown]>,
            ): Promise<boolean> => {
              if (!watermark) return false;
              for (const [type, uuid] of refs) {
                const row = await rowOf(type, uuid);
                const at = row?.[tables[type][2]];
                if (!at) continue;
                const when = new Date(at);
                if (when > watermark && when <= windowEnd) {
                  capEvidenceAt.set(i, when);
                  return true;
                }
              }
              return false;
            };
            const pertinentRefs: Array<[string, unknown]> = [
              [String(clean.entity_type), clean.entity_uuid],
              ...productRefs.map((ref): [string, unknown] => ["product", ref]),
              ...(typeof q.alias_uuid === "string"
                ? [["alias", q.alias_uuid] as [string, unknown]] : []),
              ...(typeof q.undo_of_uuid === "string"
                ? [["decision", q.undo_of_uuid] as [string, unknown]] : []),
            ];
            if (code === "dependency_missing_central") {
              // Deferral da slice deadline: sblocca se i riferimenti
              // sono presenti; prodotto senza riferimenti non ha
              // dipendenza da attendere (retry in batch piu' leggero).
              capEvidence = await allRefsPresent() ||
                clean.entity_type === "product";
            } else if (["referenced_product_missing", "product_reference_missing",
                 "decision_reference_missing"].includes(code)) {
              // Prodotto/referente apparso dopo il cap: presente ora.
              capEvidence = await allRefsPresent();
            } else if (code === "alias_reference_missing") {
              capEvidence = Boolean(await rowOf("alias", q.alias_uuid));
            } else if (["relationship_reference_missing",
                        "config_reference_missing",
                        "tracking_reference_missing"].includes(code)) {
              // Sola riga entità senza prodotto referente: tentativo
              // futile, non evidenza pertinente.
              capEvidence = await allRefsPresent();
            } else if (["referenced_product_not_confirmed",
                        "product_reference_provenance_unverified"].includes(code)) {
              capEvidence = clean.entity_type === "product"
                ? await productSatisfies(String(clean.entity_uuid))
                : await allProductsSatisfy();
            } else if (code === "identity_state_upgrade_without_decision") {
              const row = await rowOf("product", clean.entity_uuid);
              capEvidence = Boolean(row && row.status === "active" &&
                (row.identity_state === "confirmed" ||
                 await centralReferenteEvidence(
                   tx, String(clean.entity_uuid))));
            } else if (code === "archive_vs_confirm") {
              if (clean.entity_type === "decision") {
                capEvidence = productRefs.length > 0;
                for (const ref of productRefs) {
                  const row = await rowOf("product", ref);
                  if (!row || row.status !== "active") capEvidence = false;
                }
              } else if (clean.entity_type === "product" && !productRefs.length) {
                const row = await rowOf("product", clean.entity_uuid);
                capEvidence = Boolean(row && row.status === q.status &&
                  (q.status !== "merged" ||
                   row.merged_into_uuid === q.merged_into_uuid));
              } else {
                capEvidence = await allProductsSatisfy();
              }
            } else if (code === "alias_terminal_orphans_provisional") {
              const aliasRow = await rowOf("alias", clean.entity_uuid);
              if (!aliasRow || aliasRow.status !== "confirmed" ||
                  (q.status === "confirmed" &&
                   aliasRow.product_uuid === q.product_uuid &&
                   q.supplier_key_weak !== true)) {
                capEvidence = true;
              } else {
                const oldProduct = await rowOf("product", aliasRow.product_uuid);
                capEvidence = !oldProduct ||
                  oldProduct.status !== "active" ||
                  oldProduct.identity_state === "confirmed" ||
                  await centralReferenteEvidence(
                    tx, String(aliasRow.product_uuid),
                    String(clean.entity_uuid));
              }
            } else if (code === "decision_alias_incoherent") {
              const aliasRow = await rowOf("alias", q.alias_uuid);
              if (aliasRow) {
                const today = new Date().toISOString().slice(0, 10);
                const confirming = ["confirm_same", "assign_cluster",
                  "create_product_assign", "create_product", "mark_variants"]
                  .includes(String(q.action));
                const targetOk = (!q.product_uuid && !q.related_product_uuid) ||
                  aliasRow.product_uuid === q.product_uuid ||
                  aliasRow.product_uuid === q.related_product_uuid;
                capEvidence = targetOk &&
                  (!confirming || (aliasRow.status === "confirmed" &&
                    !aliasRow.supplier_key_weak &&
                    (!aliasRow.valid_from ||
                     dateOnly(aliasRow.valid_from)! <= today) &&
                    (!aliasRow.valid_to ||
                     dateOnly(aliasRow.valid_to)! >= today))) &&
                  (q.action !== "mark_different" ||
                   !["superseded", "expired"].includes(String(aliasRow.status)));
              }
            } else if (code === "base_revision_unknown") {
              // Entita' seed/apparsa dopo il cap: presente ora, anche
              // senza change log; assente = cap stabile dichiarato.
              capEvidence = Boolean(await rowOf(
                String(clean.entity_type), clean.entity_uuid));
            } else if (code === "central_seed_incoherent") {
              const row = await rowOf(String(clean.entity_type),
                                      clean.entity_uuid);
              if (!row) capEvidence = true;
              else {
                const current = currentPayload(
                  String(clean.entity_type), row);
                if (!samePayload(current, q)) capEvidence = true;
                else {
                  // Change coerente filtrata per revisione riga, paging
                  // bound dichiarato 1000: change recenti di altre
                  // revisioni non nascondono quella matching.
                  let changeFound = false;
                  for (let offset = 0; offset < 1000 && !changeFound;
                       offset += 100) {
                    const changes = await tx`
                      select revision, payload
                      from eye_supremo.eye_identity_changes
                      where entity_type = ${clean.entity_type}
                        and entity_uuid = ${clean.entity_uuid}
                        and revision = ${Number(row.revision ?? 1)}
                      order by seq desc limit 100 offset ${offset}`;
                    changeFound = changes.some((change: any) =>
                      isRecord(change.payload) &&
                      samePayload(change.payload, q));
                    if (changes.length < 100) break;
                  }
                  capEvidence = changeFound ||
                    await windowEvidence(
                      [[String(clean.entity_type), clean.entity_uuid]]);
                }
              }
            } else if (code === "alias_terminal_resurrection_suspended_until_c4" ||
                       code === "relationship_terminal_resurrection_suspended_until_c4") {
              const row = await rowOf(String(clean.entity_type),
                                      clean.entity_uuid);
              capEvidence = !row ||
                !["superseded", "expired"].includes(String(row.status)) ||
                samePayload(currentPayload(String(clean.entity_type), row), q);
            } else if (code === "product_unmerge_suspended_until_c4" ||
                       code === "product_unarchive_suspended_until_c4") {
              const row = await rowOf("product", clean.entity_uuid);
              capEvidence = !row || row.status === "active" ||
                samePayload(currentPayload("product", row), q);
            } else if (code === "decision_effect_suspended_until_c4") {
              // Root assente dal batch NON è evidenza: sblocca solo se
              // un root presente è provato risolto a centrale e nessun
              // root non risolto copre i riferimenti del dipendente.
              const closure = await suspendedRootClosure();
              const reverseRefs = (await centralEventRefs()).get(i) ?? [];
              const refs = [...eventRefs(i), ...reverseRefs];
              capEvidence = refs.some((ref) => closure.resolved.has(ref)) &&
                !refs.some((ref) => closure.unresolved.has(ref));
            } else if (code === "db_unique_conflict" ||
                       code.startsWith("db_constraint:")) {
              capEvidence = (code === "db_constraint:23503" &&
                             await allRefsPresent()) ||
                await windowEvidence(pertinentRefs);
            }
            // Codici sospesi C4/C6, counter reused e terminal-without-base:
            // nessuna evidenza centrale li sblocca (cap stabile fail-closed,
            // un change seed sull'entita' stessa non conta).
            if (capEvidence) {
              const pertinentUuids = [...new Set(pertinentRefs
                .map(([, uuid]) => typeof uuid === "string"
                  ? uuid.toLowerCase() : null)
                .filter((uuid): uuid is string => Boolean(uuid)))];
              const changeRows = pertinentUuids.length ? await tx`
                select entity_type, entity_uuid, revision, payload
                from eye_supremo.eye_identity_changes
                where entity_uuid = any(${pertinentUuids}::uuid[])
                   or payload->>'product_uuid' = any(${pertinentUuids})
                   or payload->>'related_product_uuid' = any(${pertinentUuids})
                order by seq desc limit 200` : [];
              const rowState: unknown[] = [];
              for (const [type, uuid] of pertinentRefs) {
                const row = await rowOf(type, uuid);
                rowState.push(row ? [type, uuid, row.revision ?? null,
                  row.status ?? null, row.identity_state ?? null,
                  row.product_uuid ?? null, row.merged_into_uuid ?? null]
                  : [type, uuid, null]);
              }
              const evidenceKey = await sha256Hex(JSON.stringify(
                [code, rowState, changeRows]));
              if (matchingPriors.some((prior: any) =>
                    prior.cap_evidence_key === evidenceKey)) {
                capEvidence = false;
              } else {
                capEvidenceKey.set(i, evidenceKey);
                if (!capEvidenceAt.has(i)) {
                  capEvidenceAt.set(i, new Date(Math.min(
                    dbNow.getTime(), Date.now())));
                }
              }
            }
          }
          if (attempts >= IDENTITY_SYNC_MAX_RECOVERABLE_ATTEMPTS && !capEvidence) {
            const capElapsed = elapsedSinceLatest();
            precomputed.set(i, {
              ...replayResult(i, latest),
              recoverable_attempts: attempts,
              retry_after_seconds: Math.max(0, Math.ceil(3600 - capElapsed)),
              recoverable_cap_exceeded: true,
            });
            consumeReplayCounter();
            continue;
          }
          // Evidenza cap pertinente/precondizione ora soddisfatta: il
          // tentativo sbloccato applica subito, non resta rinviato dal
          // backoff residuo (altrimenti lo sblocco non è mai consumato).
          if (attempts >= 2 && !capEvidence) {
            const delaySeconds = Math.min(3600, 15 * 2 ** (attempts - 1));
            const elapsed = latestRecoverableAt
              ? elapsedSinceLatest() : delaySeconds;
            if (elapsed < delaySeconds) {
              precomputed.set(i, {
                ...replayResult(i, latest),
                recoverable_attempts: attempts,
                retry_after_seconds: Math.min(3600,
                  Math.ceil(delaySeconds - elapsed)),
              });
              consumeReplayCounter();
              continue;
            }
          }
          ledgerEligible.push(i);
          priorMax = Math.max(priorMax, counter);
          continue;
        }
        if (counter <= priorMax) {
          counterRejected.set(i, "device_counter_not_monotonic");
          continue;
        }
        ledgerEligible.push(i);
        priorMax = Math.max(priorMax, counter);
      }
      if (ledgerEligible.length) {
        const values = ledgerEligible.map((_, k) =>
          `($${k * 5 + 1},$${k * 5 + 2},$${k * 5 + 3},$${k * 5 + 4},$${k * 5 + 5})`).join(",");
        const params = ledgerEligible.flatMap((i) => [
          input.device_id, Number(cleanEvents[i].device_counter),
          cleanEvents[i].event_uuid, digests.get(i)!.event, actorNorm]);
        const inserted = await tx.unsafe(
          `insert into eye_supremo.eye_identity_counter_ledger
             (device_id, device_counter, event_uuid, event_hash, actor)
           values ${values} on conflict do nothing
           returning device_counter`, params);
        if (inserted.length !== ledgerEligible.length) {
          throw new IdentityGatewayUnavailableError("temporarily_unavailable");
        }
      }
    }

    const pendingOutcomes: { i: number; result: IdentityPushResult }[] = [];
    const recordOutcome = (i: number, result: IdentityPushResult) => {
      if (!authorized || precomputed.has(i) || counterRejected.has(i)) return;
      if (!digests.has(i)) return;
      pendingOutcomes.push({ i, result });
    };
    const flushOutcomes = async () => {
      if (!pendingOutcomes.length) return;
      const values = pendingOutcomes.map((_, k) =>
        `($${k * 13 + 1},$${k * 13 + 2},$${k * 13 + 3},$${k * 13 + 4},$${k * 13 + 5},` +
        `$${k * 13 + 6},$${k * 13 + 7},$${k * 13 + 8},$${k * 13 + 9},$${k * 13 + 10},` +
        `$${k * 13 + 11},coalesce($${k * 13 + 12}::timestamptz, now()),$${k * 13 + 13})`).join(",");
      const positiveOrNull = (v: number | undefined) => v != null && v > 0 ? v : null;
      const params = pendingOutcomes.flatMap(({ i, result }) => [
        cleanEvents[i].event_uuid, input.device_id,
        Number(cleanEvents[i].device_counter), digests.get(i)!.event,
        digests.get(i)!.content, result.status, result.code,
        positiveOrNull(result.seq), positiveOrNull(result.revision),
        positiveOrNull(result.conflict_id), actorNorm,
        // Watermark tentativo >= evidenza cap consumata (una volta sola).
        capEvidenceAt.get(i)?.toISOString() ?? null,
        capEvidenceKey.get(i) ?? null]);
      const inserted = await tx.unsafe(
        `insert into eye_supremo.eye_identity_event_outcomes
           (event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, seq, revision, conflict_id, actor, created_at,
            cap_evidence_key)
         values ${values} on conflict do nothing
         returning event_uuid, device_counter`, params);
      if (inserted.length !== pendingOutcomes.length) {
        throw new IdentityGatewayUnavailableError("temporarily_unavailable");
      }
    };

    // Barriera root sospeso: root non risolti (anche rifiutati per
    // counter/validazione, se la dipendenza e' nota dai riferimenti)
    // bloccano i dipendenti nella closure completa alias->prodotto->
    // merged_into, summary e conflict challenger inclusi; gli
    // indipendenti non sono bloccati. Root gia' risolto a centrale o
    // replay settled non fa barriera.
    const rootIndices = new Set<number>();
    const blockedIndices = new Set<number>();
    if (authorized) {
      const suspendedCodes = new Set([
        "decision_suspended_until_c4", "merge_suspended_until_c4",
        "row_assertion_suspended_until_c6",
        "decision_effect_suspended_until_c4",
        "product_unmerge_suspended_until_c4",
        "product_unarchive_suspended_until_c4",
        "alias_terminal_resurrection_suspended_until_c4",
        "relationship_terminal_resurrection_suspended_until_c4"]);
      const rootCandidates: number[] = [];
      cleanEvents.forEach((event, i) => {
        const payload = event.payload as Record<string, unknown>;
        const precomputedRoot = precomputed.has(i) &&
          suspendedCodes.has(String(precomputed.get(i)?.code));
        // C4: le decisioni undo/resolve/merge/archive/unarchive e i
        // prodotti merged non sono più root sospesi a priori: vengono
        // valutati nel merito (accepted/conflict/rejected) e solo gli
        // esiti sospesi precomputati (C6, resurrezioni terminali) restano
        // barriera per i dipendenti dello stesso batch.
        const decisionRoot = false;
        const mergedRoot = false;
        if (!precomputedRoot && !decisionRoot && !mergedRoot) return;
        // Replay settled (duplicate/accepted) senza rifiuto counter/
        // validazione: effetto gia' deciso, nessuna barriera.
        if (precomputed.has(i) && !precomputedRoot &&
            !counterRejected.has(i) &&
            validation.results[i].status !== "rejected") return;
        rootCandidates.push(i);
      });
      if (rootCandidates.length) {
        // Lookup bulk per i controlli "gia' risolto".
        const productUuids = [...new Set(rootCandidates.flatMap((i) => {
          const payload = cleanEvents[i].payload as Record<string, unknown>;
          return [cleanEvents[i].entity_uuid, payload.product_uuid]
            .filter((v): v is string => typeof v === "string" && isUuid(v));
        }))];
        const productRows = productUuids.length ? await tx`
          select product_uuid, status, merged_into_uuid
          from eye_supremo.eye_identity_products
          where product_uuid = any(${productUuids}::uuid[])` : [];
        const productByUuid = new Map<string, any>(
          productRows.map((row: any) => [String(row.product_uuid), row]));
        const conflictIds = [...new Set(rootCandidates
          .map((i) => (cleanEvents[i].payload as any).conflict_id)
          .filter((v: unknown) => typeof v === "number"))];
        const conflictRows = conflictIds.length ? await tx`
          select * from eye_supremo.eye_identity_conflicts
          where conflict_id = any(${conflictIds}::bigint[])` : [];
        const conflictByIdRoot = new Map<number, any>(
          conflictRows.map((row: any) => [Number(row.conflict_id), row]));
        const undoTargets = [...new Set(rootCandidates
          .map((i) => (cleanEvents[i].payload as any).undo_of_uuid)
          .filter((v: unknown): v is string =>
            typeof v === "string" && isUuid(v)))];
        const undoneRows = undoTargets.length ? await tx`
          select undo_of_uuid from eye_supremo.eye_identity_decisions
          where undo_of_uuid = any(${undoTargets}::uuid[])` : [];
        const undoneTargets = new Set<string>(
          undoneRows.map((row: any) => String(row.undo_of_uuid)));
        const decisionRows = undoTargets.length ? await tx`
          select decision_uuid from eye_supremo.eye_identity_decisions
          where decision_uuid = any(${undoTargets}::uuid[])` : [];
        const centralDecisions = new Set<string>(
          decisionRows.map((row: any) => String(row.decision_uuid)));

        const closure = newClosure();
        const seeds: string[] = [];
        const resolvedSeeds: string[] = [];
        for (const i of rootCandidates) {
          const event = cleanEvents[i];
          const payload = event.payload as Record<string, unknown>;
          let resolved = false;
          const rootSeeds: string[] = [];
          if (event.entity_type === "product" && payload.status === "merged") {
            const product = productByUuid.get(String(event.entity_uuid));
            if (product?.status === "merged" &&
                product.merged_into_uuid === payload.merged_into_uuid) {
              resolved = true;
            }
          }
          if (payload.action === "resolve_conflict") {
            const conflict = conflictByIdRoot.get(Number(payload.conflict_id));
            if (conflict && conflict.status !== "open") resolved = true;
            else if (conflict) {
              // Challenger/incumbent/summary: ogni UUID entra nella
              // closure (alias->prodotto->merged_into inclusi).
              const text = `${conflict.entity_key} ` +
                `${JSON.stringify(conflict.incumbent)} ` +
                `${JSON.stringify(conflict.challenger)}`;
              for (const match of text.matchAll(
                /[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}/gi)) {
                rootSeeds.push(match[0].toLowerCase());
              }
            }
          }
          if (payload.action === "undo" &&
              typeof payload.undo_of_uuid === "string" &&
              centralDecisions.has(payload.undo_of_uuid.toLowerCase()) &&
              undoneTargets.has(payload.undo_of_uuid.toLowerCase())) {
            resolved = true;
          }
          if (["merge", "archive", "unarchive"].includes(String(payload.action)) &&
              typeof payload.product_uuid === "string") {
            const product = productByUuid.get(payload.product_uuid.toLowerCase());
            if (product && ((payload.action === "archive" &&
                              product.status === "archived") ||
                (payload.action === "unarchive" && product.status === "active") ||
                (payload.action === "merge" && product.status === "merged" &&
                 product.merged_into_uuid === payload.related_product_uuid))) {
              resolved = true;
            }
          }
          if (resolved) continue;
          rootIndices.add(i);
          seeds.push(...rootSeeds, ...eventRefs(i));
        }
        await closure.addSeeds(seeds);
        const reverseRefsByEvent = await centralEventRefs();
        // Propagazione: dipendente bloccato aggiunge i suoi riferimenti
        // alla closure (catena alias/prodotto/merged/summary completa).
        let changed = true;
        while (changed) {
          changed = false;
          const newSeeds: string[] = [];
          for (let i = 0; i < cleanEvents.length; i++) {
            if (rootIndices.has(i) || blockedIndices.has(i) ||
                precomputed.has(i) || counterRejected.has(i) ||
                validation.results[i].status === "rejected") continue;
            const refs = [...eventRefs(i),
              ...(reverseRefsByEvent.get(i) ?? [])];
            if (refs.some((ref) => closure.refs.has(ref))) {
              blockedIndices.add(i);
              newSeeds.push(...refs);
              changed = true;
            }
          }
          if (newSeeds.length) await closure.addSeeds(newSeeds);
        }
      }
    }

    const duplicateBudget: IdentityDuplicateBudget = {
      remaining: IDENTITY_SYNC_MAX_DUPLICATE_CANDIDATES,
      truncated: false, opened: 0,
    };
    const applyOne = async (
      i: number, referenced: Set<string>, baseTx: Sql = tx,
      budget: IdentityDuplicateBudget = duplicateBudget,
      orphanReferenced: Set<string> = referenced,
    ): Promise<IdentityPushResult> => {
      if (Date.now() - pushStartedAt > 12_000) {
        return decorateRecoverable(i, {
          event_uuid: String(cleanEvents[i].event_uuid), status: "conflict",
          code: "dependency_missing_central",
          extra_fields_ignored: validation.results[i].extra_fields_ignored,
        });
      }
      try {
        const remainingMs = Math.max(250, Math.min(3_000,
          15_000 - (Date.now() - pushStartedAt)));
        await baseTx.unsafe(
          `set local statement_timeout = '${remainingMs}ms'`);
        const result = await baseTx.savepoint((sp: Sql) =>
          applyEvent(sp, cleanEvents[i], actorNorm,
                     validation.results[i].extra_fields_ignored, referenced,
                     budget, orphanReferenced));
        return decorateRecoverable(i, result);
      } catch (error) {
        if (String((error as any)?.code || "") === "57014") {
          return decorateRecoverable(i, {
            event_uuid: String(cleanEvents[i].event_uuid), status: "conflict",
            code: "dependency_missing_central",
            extra_fields_ignored: validation.results[i].extra_fields_ignored,
          });
        }
        if (!isIdentityDataConstraint(error)) {
          throw new IdentityGatewayUnavailableError(
            classifyIdentityDbError(error) === "outcome_unknown"
              ? "outcome_unknown" : "temporarily_unavailable");
        }
        const dbCode = String((error as any)?.code || "unknown");
        if (dbCode === "23505") {
          const conflictId = await openConflictSafe(baseTx, "config_divergent",
            String(cleanEvents[i].entity_type),
            `${cleanEvents[i].entity_type}:${cleanEvents[i].entity_uuid}:unique`,
            { db_constraint: dbCode }, cleanEvents[i]);
          return decorateRecoverable(i, {
            event_uuid: String(cleanEvents[i].event_uuid), status: "conflict",
            code: "db_unique_conflict",
            ...(conflictId ? { conflict_id: conflictId } : {}),
            extra_fields_ignored: validation.results[i].extra_fields_ignored,
          });
        }
        return decorateRecoverable(i, {
          event_uuid: String(cleanEvents[i].event_uuid), status: "rejected",
          code: `db_constraint:${dbCode}`,
          extra_fields_ignored: validation.results[i].extra_fields_ignored,
        });
      }
    };

    // Componenti referente: core backtracking su sottoinsiemi referente,
    // dipendenti dopo il core senza avvelenarlo.
    const byEntity = new Map<string, number[]>();
    cleanEvents.forEach((e, i) => {
      const key = `${e.entity_type}:${e.entity_uuid}`;
      byEntity.set(key, [...(byEntity.get(key) ?? []), i]);
    });
    type Component = { members: number[]; needs: string[] };
    const components = new Map<number, Component>();
    const componentOf = new Map<number, number>();
    if (authorized) {
      const eligibleIndex = (j: number) => !precomputed.has(j) &&
        !counterRejected.has(j) && !rootIndices.has(j) &&
        !blockedIndices.has(j) && validation.results[j].status !== "rejected";
      const parent = cleanEvents.map((_, i) => i);
      const find = (x: number): number => parent[x] === x ? x : (parent[x] = find(parent[x]));
      const union = (a: number, b: number) => { parent[find(a)] = find(b); };
      cleanEvents.forEach((event, i) => {
        if (!eligibleIndex(i)) return;
        const q = event.payload as Record<string, unknown>;
        const refs: string[] = [`${event.entity_type}:${event.entity_uuid}`];
        if (event.entity_type === "alias" || event.entity_type === "config" ||
            event.entity_type === "tracking" || event.entity_type === "row_assertion") {
          if (q.product_uuid) refs.push(`product:${q.product_uuid}`);
        } else if (event.entity_type === "relationship") {
          if (q.source_uuid) refs.push(`product:${q.source_uuid}`);
          if (q.target_uuid) refs.push(`product:${q.target_uuid}`);
        } else if (event.entity_type === "decision") {
          if (q.alias_uuid) refs.push(`alias:${q.alias_uuid}`);
          if (q.product_uuid) refs.push(`product:${q.product_uuid}`);
          if (q.related_product_uuid) refs.push(`product:${q.related_product_uuid}`);
        } else if (event.entity_type === "product" && q.merged_into_uuid) {
          refs.push(`product:${q.merged_into_uuid}`);
        }
        for (const ref of refs) {
          for (const j of byEntity.get(ref) ?? []) if (eligibleIndex(j)) union(i, j);
        }
      });
      const grouped = new Map<number, number[]>();
      cleanEvents.forEach((_, i) => {
        if (!eligibleIndex(i)) return;
        const root = find(i);
        grouped.set(root, [...(grouped.get(root) ?? []), i]);
      });
      const groupedProductUuids = [...new Set(
        [...grouped.values()].flat()
          .filter((i) => cleanEvents[i].entity_type === "product")
          .map((i) => String(cleanEvents[i].entity_uuid)))];
      const existingStates = new Map<string, string>();
      if (groupedProductUuids.length) {
        const rows = await tx`
          select product_uuid, identity_state
          from eye_supremo.eye_identity_products
          where product_uuid = any(${groupedProductUuids}::uuid[])`;
        for (const row of rows) {
          existingStates.set(String(row.product_uuid),
                             String(row.identity_state));
        }
      }
      for (const members of grouped.values()) {
        if (members.length < 2) continue;
        const needs: string[] = [];
        for (const i of members) {
          const event = cleanEvents[i];
          const payload = event.payload as Record<string, unknown>;
          if (event.entity_type !== "product") continue;
          const existingState = existingStates.get(String(event.entity_uuid));
          if (payload.identity_state !== "confirmed" ||
              (existingState && existingState !== "confirmed")) {
            if (!needs.includes(String(event.entity_uuid))) {
              needs.push(String(event.entity_uuid));
            }
          }
        }
        if (!needs.length) continue;
        const leader = Math.min(...members);
        components.set(leader, { members, needs });
        for (const j of members) componentOf.set(j, leader);
      }
    }

    // Deadline globale selezione referente sotto advisory lock: il budget
    // per-componente da solo sommava 12 componenti incompleti oltre il
    // lock_timeout concorrente. Oltre il globale, copertura parziale
    // fail-closed (dipendenti in conflitto, mai accept sbagliato).
    let referenteGlobalDeadline: number | null = null;
    let referenteGlobalStart: number | null = null;
    let componentsProcessed = 0;
    const processComponent = async (component: Component): Promise<void> => {
      if (referenteGlobalDeadline === null) {
        referenteGlobalStart = Date.now();
        referenteGlobalDeadline = referenteGlobalStart + 2_500;
      }
      // Fetta equa dinamica: tempo globale residuo diviso tra componenti
      // rimaste (questa inclusa); uno sforamento precoce non lascia la
      // componente successiva con slice gia' nel passato.
      const totalComponents = Math.max(1, components.size);
      const remainingComponents = Math.max(1,
        totalComponents - componentsProcessed);
      const nowAtComponent = Date.now();
      const globalDeadline = referenteGlobalDeadline ?? nowAtComponent + 2_500;
      const sliceDeadline = Math.min(globalDeadline,
        nowAtComponent + Math.max(50,
          Math.ceil(Math.max(0, globalDeadline - nowAtComponent) /
                    remainingComponents)));
      componentsProcessed += 1;
      const { members, needs } = component;
      const needsSet = new Set(needs);
      const memberSet = new Set(members);
      const referenteCandidates = members.filter((j) => {
        const event = cleanEvents[j];
        const q = event.payload as Record<string, unknown>;
        if (event.entity_type === "alias") {
          return aliasSyncable(q) && needsSet.has(String(q.product_uuid));
        }
        return event.entity_type === "decision" &&
          REFERENTE_ACTIONS.includes(String(q.action)) &&
          (needsSet.has(String(q.product_uuid)) ||
           needsSet.has(String(q.related_product_uuid)));
      }).sort((a, b) =>
        Number(cleanEvents[a].device_counter) - Number(cleanEvents[b].device_counter));
      const candidateNeeds = (j: number): string[] => {
        const q = cleanEvents[j].payload as Record<string, unknown>;
        return [q.product_uuid, q.related_product_uuid]
          .filter((v): v is string => typeof v === "string" && needsSet.has(v));
      };
      const coveredBy = (chosen: number[]): Set<string> => {
        const covered = new Set<string>();
        for (const j of chosen) {
          for (const need of candidateNeeds(j)) covered.add(need);
        }
        return covered;
      };
      const coreIndicesFor = (chosen: number[], covered: Set<string>): number[] => {
        const core = new Set<number>(chosen);
        for (const j of members) {
          const event = cleanEvents[j];
          if (event.entity_type === "product" && covered.has(String(event.entity_uuid))) {
            core.add(j);
          }
        }
        // Supporto: alias della decisione referente e prodotti confirmed
        // referenziati non ancora centrali entrano nel core; provisional
        // senza referente non entra mai nel core di un altro prodotto.
        for (const j of chosen) {
          const q = cleanEvents[j].payload as Record<string, unknown>;
          if (cleanEvents[j].entity_type === "decision" &&
              typeof q.alias_uuid === "string") {
            for (const k of byEntity.get(`alias:${q.alias_uuid}`) ?? []) {
              if (memberSet.has(k)) core.add(k);
            }
          }
          for (const field of ["product_uuid", "related_product_uuid"]) {
            const ref = q[field];
            if (typeof ref !== "string" || covered.has(ref)) continue;
            for (const k of byEntity.get(`product:${ref}`) ?? []) {
              if (memberSet.has(k) &&
                  (cleanEvents[k].payload as any).identity_state === "confirmed") {
                core.add(k);
              }
            }
          }
        }
        const rank = (j: number) => cleanEvents[j].entity_type === "product" ? 0
          : cleanEvents[j].entity_type === "alias" ? 1 : 2;
        return [...core].sort((a, b) => rank(a) - rank(b) ||
          Number(cleanEvents[a].device_counter) - Number(cleanEvents[b].device_counter));
      };
      const supportFor = (candidate: number): number[] =>
        coreIndicesFor([candidate], coveredBy([candidate]))
          .filter((j) => j !== candidate &&
            !(cleanEvents[j].entity_type === "product" &&
              needsSet.has(String(cleanEvents[j].entity_uuid))));
      // Selezione lineare, non quadratica: un passaggio applica ogni
      // candidato al massimo una volta in savepoint (fallito = rollback
      // del solo candidato), i prodotti need una volta; il core scelto
      // viene poi applicato una volta sola. Budget tentativi/tempo sotto
      // advisory lock: oltre il budget si dichiara il sottoinsieme
      // coperto e il resto fallisce chiuso come dipendente (conflitto,
      // mai accept sbagliato).
      type Selection = {
        chosen: number[]; covered: Set<string>;
        committedResults?: Map<number, IdentityPushResult>;
      };
      let attemptsUsed = 0;
      const attemptBudget = Math.min(640,
        Math.max(192, 10 * referenteCandidates.length + 4 * needs.length));
      const deadline = Math.min(Date.now() + 1_100, sliceDeadline,
        referenteGlobalDeadline ?? Date.now() + 1_100);
      const budgetLeft = () => attemptsUsed < attemptBudget &&
        Date.now() < deadline;
      // Riserva selectCore: pre-screen usa al massimo 40% tentativi e
      // 40% finestra componente; decoy non possono affamare la selezione.
      const prescreenAttemptBudget = Math.floor(attemptBudget * 0.4);
      const prescreenDeadline = Date.now() +
        Math.max(0, Math.floor((deadline - Date.now()) * 0.4));
      const prescreenBudgetLeft = () =>
        attemptsUsed < prescreenAttemptBudget &&
        Date.now() < prescreenDeadline;
      // Pre-screen decoy con firme distinte (>12 candidati): candidato
      // provato in isolamento (need in savepoint, supporto incluso) e
      // scartato dai pool solo se fallisce da solo per clash centrale/
      // provenienza. Fallimenti di interazione (base revision, missing,
      // orfano, seed) restano candidati. Budget/deadline invariati:
      // ogni pre-screen consuma un tentativo. Escluso dal pool non e'
      // rifiutato: resta dipendente applicato dopo il core.
      let activeCandidates = referenteCandidates;
      if (referenteCandidates.length > 12 && prescreenBudgetLeft()) {
        const prescreenExcludeCodes = new Set([
          "alias_target_divergent", "duplicate_alias_semantic",
          "supplier_key_weak", "decision_alias_incoherent",
          "decision_vs_decision", "undo_vs_later_decision",
          "archive_vs_confirm", "referenced_product_not_confirmed",
          "product_reference_provenance_unverified",
          "identity_state_downgrade", "db_unique_conflict",
        ]);
        const excluded = new Set<number>();
        const budgetClone = { ...duplicateBudget };
        const sentinel = new Error("identity_prescreen_rollback");
        try {
          await tx.savepoint(async (sp: Sql) => {
            const failedNeedsPre = new Set<string>();
            for (const need of needs) {
              const productEvents = members.filter((j) =>
                cleanEvents[j].entity_type === "product" &&
                String(cleanEvents[j].entity_uuid) === need)
                .sort((a, b) => Number(cleanEvents[a].device_counter) -
                                Number(cleanEvents[b].device_counter));
              for (const j of productEvents) {
                if (!prescreenBudgetLeft()) {
                  failedNeedsPre.add(need);
                  break;
                }
                attemptsUsed += 1;
                const result = await applyOne(j, needsSet, sp, budgetClone);
                if (result.status === "conflict" ||
                    result.status === "rejected") {
                  failedNeedsPre.add(need);
                  break;
                }
              }
            }
            for (const candidate of referenteCandidates) {
              if (!prescreenBudgetLeft()) break;
              if (candidateNeeds(candidate).every((need) =>
                    failedNeedsPre.has(need))) continue;
              const inner = new Error("identity_prescreen_candidate");
              let supportFailed = false;
              const candidateHolder: { result: IdentityPushResult | null } =
                { result: null };
              try {
                await sp.savepoint(async (innerSp: Sql) => {
                  for (const j of supportFor(candidate)) {
                    if (!prescreenBudgetLeft()) throw inner;
                    attemptsUsed += 1;
                    const result = await applyOne(
                      j, needsSet, innerSp, budgetClone);
                    if (result.status === "conflict" ||
                        result.status === "rejected") {
                      supportFailed = true;
                      throw inner;
                    }
                  }
                  if (!prescreenBudgetLeft()) throw inner;
                  attemptsUsed += 1;
                  candidateHolder.result = await applyOne(
                    candidate, needsSet, innerSp, budgetClone);
                  throw inner;
                });
              } catch (error) {
                if (error !== inner) throw error;
              }
              if (!supportFailed && candidateHolder.result &&
                  (candidateHolder.result.status === "conflict" ||
                   candidateHolder.result.status === "rejected") &&
                  prescreenExcludeCodes.has(candidateHolder.result.code)) {
                excluded.add(candidate);
              }
            }
            throw sentinel;
          });
        } catch (error) {
          if (error !== sentinel) throw error;
        }
        if (excluded.size) {
          activeCandidates = referenteCandidates.filter((j) =>
            !excluded.has(j));
        }
      }
      const selectCore = async (seed: number[] = []): Promise<Selection> => {
        const chosen: number[] = [];
        let covered = new Set<string>();
        const coveredByTrial = new Set<string>();
        const applied = new Set<number>();
        const failedNeeds = new Set<string>();
        const budgetClone = { ...duplicateBudget };
        let committed = false;
        const sentinel = new Error("identity_core_trial_rollback");
        const appliedResults = new Map<number, IdentityPushResult>();
        const tryApply = async (
          sp: Sql, indices: number[], referenced: Set<string>,
        ): Promise<boolean> => {
          const inner = new Error("identity_candidate_rollback");
          const localResults = new Map<number, IdentityPushResult>();
          try {
            await sp.savepoint(async (innerSp: Sql) => {
              for (const j of indices) {
                if (!budgetLeft()) throw inner;
                attemptsUsed += 1;
                const result = await applyOne(j, referenced, innerSp, budgetClone);
                if (result.status === "conflict" ||
                    result.status === "rejected") throw inner;
                localResults.set(j, result);
              }
            });
            for (const [j, result] of localResults) {
              appliedResults.set(j, result);
            }
            return true;
          } catch (error) {
            if (error !== inner) throw error;
            return false;
          }
        };
        try {
          await tx.savepoint(async (sp: Sql) => {
            for (const need of needs) {
              const productEvents = members.filter((j) =>
                cleanEvents[j].entity_type === "product" &&
                String(cleanEvents[j].entity_uuid) === need)
                .sort((a, b) => Number(cleanEvents[a].device_counter) -
                                Number(cleanEvents[b].device_counter));
              for (const j of productEvents) {
                if (!budgetLeft()) { failedNeeds.add(need); break; }
                if (!await tryApply(sp, [j], needsSet)) {
                  failedNeeds.add(need);
                  break;
                }
                applied.add(j);
              }
            }
            const pool = new Set(activeCandidates.filter((j) =>
              candidateNeeds(j).some((need) => !failedNeeds.has(need))));
            const seedQueue = [...seed];
            while (covered.size < needs.length - failedNeeds.size &&
                   pool.size && budgetLeft()) {
              let pick: number | undefined;
              while (seedQueue.length) {
                const seeded = seedQueue.shift()!;
                if (pool.has(seeded) &&
                    candidateNeeds(seeded).some((need) =>
                      !covered.has(need) && !failedNeeds.has(need))) {
                  pick = seeded;
                  break;
                }
              }
              if (pick === undefined) {
                let bestGain = 0;
                for (const j of pool) {
                  const gain = candidateNeeds(j).filter((need) =>
                    !covered.has(need) && !failedNeeds.has(need)).length;
                  if (gain > bestGain) { bestGain = gain; pick = j; }
                }
                if (!bestGain || pick === undefined) break;
              }
              pool.delete(pick);
              const support = supportFor(pick).filter((j) => !applied.has(j));
              if (!await tryApply(sp, [...support, pick], needsSet)) continue;
              for (const j of support) applied.add(j);
              applied.add(pick);
              chosen.push(pick);
              for (const need of candidateNeeds(pick)) {
                if (!failedNeeds.has(need)) {
                  covered.add(need);
                  // Candidato (alias o decisione) accettato nel trial:
                  // evidenza in-flight dello stesso batch, outcome/ledger
                  // vengono flushati a fine push; il controllo seed con
                  // join outcome/ledger vale per righe preesistenti.
                  coveredByTrial.add(need);
                }
              }
              // Alias di supporto syncabile: referente anche del suo
              // prodotto need, che entra nella copertura del core.
              for (const j of support) {
                const q = cleanEvents[j].payload as Record<string, unknown>;
                if (cleanEvents[j].entity_type === "alias" &&
                    aliasSyncable(q) && needsSet.has(String(q.product_uuid)) &&
                    !failedNeeds.has(String(q.product_uuid))) {
                  covered.add(String(q.product_uuid));
                  coveredByTrial.add(String(q.product_uuid));
                }
              }
            }
            // Verifica referente reale e potatura: need non verificato o
            // supporto alias verso need non coperto non entra nel core.
            const verified = new Set<string>();
            for (const need of covered) {
              if (!budgetLeft()) break;
              // Referente accettato nel trial = evidenza in-flight
              // (change log nel savepoint, outcome a fine batch).
              if (coveredByTrial.has(need)) { verified.add(need); continue; }
              const product = (await sp`
                select status, identity_state
                from eye_supremo.eye_identity_products
                where product_uuid = ${need} limit 1`)[0];
              if (product?.status === "active" &&
                  (product.identity_state === "confirmed" ||
                   await centralReferenteEvidence(sp, need))) {
                verified.add(need);
              }
            }
            covered = verified;
            let pruned = true;
            while (pruned) {
              pruned = false;
              for (const j of [...chosen]) {
                const supportAliasNeeds = supportFor(j)
                  .filter((k) => cleanEvents[k].entity_type === "alias")
                  .map((k) => String(
                    (cleanEvents[k].payload as any).product_uuid));
                const orphanSupport = supportAliasNeeds.some((need) =>
                  needsSet.has(need) && !covered.has(need));
                if (orphanSupport ||
                    !candidateNeeds(j).some((need) => covered.has(need))) {
                  chosen.splice(chosen.indexOf(j), 1);
                  pruned = true;
                }
              }
              const stillCovered = new Set<string>();
              for (const j of chosen) {
                for (const need of candidateNeeds(j)) {
                  if (covered.has(need)) stillCovered.add(need);
                }
                for (const k of supportFor(j)) {
                  const q = cleanEvents[k].payload as Record<string, unknown>;
                  if (cleanEvents[k].entity_type === "alias" &&
                      aliasSyncable(q) &&
                      covered.has(String(q.product_uuid))) {
                    stillCovered.add(String(q.product_uuid));
                  }
                }
              }
              if (stillCovered.size !== covered.size) {
                covered = stillCovered;
                pruned = true;
              }
            }
            // Copertura completa: il trial e' gia' il core atomico,
            // committalo senza riapplicarlo. Copertura parziale: rollback
            // (prodotti need scoperti non devono restare orfani).
            if (covered.size < needs.length) throw sentinel;
            committed = true;
          });
        } catch (error) {
          if (error !== sentinel) throw error;
        }
        if (committed) {
          Object.assign(duplicateBudget, budgetClone);
          return { chosen, covered, committedResults: appliedResults };
        }
        return { chosen, covered };
      };
      const selectionScore = (selection: Selection) =>
        selection.covered.size * 1000 + selection.chosen.length;
      let best = await selectCore();
      if (best.covered.size < needs.length && budgetLeft()) {
        // Rappresentanti per need con diversita' di firma (non i primi 4):
        // seed singolo per ogni rappresentante, need scoperti prima, poi
        // coppie rappresentative; budget/tempo mantengono il limite.
        const signature = (j: number): string => {
          const q = cleanEvents[j].payload as Record<string, unknown>;
          return cleanEvents[j].entity_type === "alias"
            ? `alias|${q.scope}|${q.supplier_key ?? ""}|${q.normalized}|` +
              `${q.supplier_code_normalized ?? ""}`
            : `decision|${q.action}|${q.source_key ?? ""}|` +
              `${q.alias_uuid ?? ""}|${q.product_uuid ?? ""}|` +
              `${q.related_product_uuid ?? ""}`;
        };
        const representativesFor = (need: string): number[] => {
          const groups = new Map<string, number[]>();
          for (const j of activeCandidates) {
            if (!candidateNeeds(j).includes(need)) continue;
            const key = signature(j);
            groups.set(key, [...(groups.get(key) ?? []), j]);
          }
          const ordered: number[] = [];
          let round = 0;
          let added = true;
          while (added) {
            added = false;
            for (const group of groups.values()) {
              if (group[round] !== undefined) {
                ordered.push(group[round]);
                added = true;
              }
            }
            round += 1;
          }
          return ordered;
        };
        const uncovered = needs.filter((need) => !best.covered.has(need));
        const seedOrder: number[] = [];
        const repsByNeed = new Map(needs.map((need) =>
          [need, representativesFor(need)]));
        for (const need of [...uncovered,
                            ...needs.filter((n) => best.covered.has(n))]) {
          for (const j of repsByNeed.get(need) ?? []) {
            if (!seedOrder.includes(j)) seedOrder.push(j);
          }
        }
        for (const seedCandidate of seedOrder) {
          if (!budgetLeft() || best.covered.size >= needs.length) break;
          const selection = await selectCore([seedCandidate]);
          if (selectionScore(selection) > selectionScore(best)) best = selection;
        }
        if (best.covered.size < needs.length && needs.length > 1) {
          const uncoveredNow = needs.filter((need) => !best.covered.has(need));
          const otherNeeds = needs.filter((need) => best.covered.has(need));
          pairSeeds: for (const needA of uncoveredNow) {
            for (const needB of otherNeeds.length ? otherNeeds : uncoveredNow) {
              if (needA === needB) continue;
              const repsA = repsByNeed.get(needA) ?? [];
              const repsB = repsByNeed.get(needB) ?? [];
              for (let k = 0; k < Math.max(repsA.length, repsB.length); k++) {
                if (!budgetLeft() || best.covered.size >= needs.length) {
                  break pairSeeds;
                }
                const pair = [repsA[k % Math.max(1, repsA.length)],
                              repsB[k % Math.max(1, repsB.length)]]
                  .filter((j): j is number => j !== undefined);
                if (pair.length < 2 || pair[0] === pair[1]) continue;
                const selection = await selectCore(pair);
                if (selectionScore(selection) > selectionScore(best)) {
                  best = selection;
                }
              }
            }
          }
        }
      }
      const doneHere = new Set<number>();
      let coreAppliedCovered = new Set<string>();
      if (best.committedResults) {
        for (const [j, result] of best.committedResults) {
          results[j] = result;
          doneHere.add(j);
        }
        coreAppliedCovered = best.covered;
      } else if (best.chosen.length && best.covered.size) {
        const core = coreIndicesFor(best.chosen, best.covered);
        const sentinel = new Error("identity_core_rollback");
        let coreResults: IdentityPushResult[] = [];
        const budgetBefore = { ...duplicateBudget };
        try {
          await tx.savepoint(async (sp: Sql) => {
            for (const j of core) {
              if (Date.now() >= sliceDeadline) throw sentinel;
              coreResults.push(await applyOne(j, best.covered, sp));
            }
            // Referente gia' verificato in selezione sullo stesso core:
            // qui basta che ogni evento core sia accepted/duplicate.
            if (coreResults.some((r) => r.status === "conflict" ||
                                        r.status === "rejected")) {
              throw sentinel;
            }
          });
          core.forEach((j, k) => {
            results[j] = coreResults[k];
            doneHere.add(j);
          });
          coreAppliedCovered = best.covered;
        } catch (error) {
          if (error !== sentinel) throw error;
          Object.assign(duplicateBudget, budgetBefore);
        }
      }
      const dependentRank = (j: number) => {
        const event = cleanEvents[j];
        const q = event.payload as Record<string, unknown>;
        if (event.entity_type === "product") return 0;
        if (event.entity_type === "alias") {
          return Number(event.base_revision) > 0 || q.status !== "confirmed" ? 5 : 1;
        }
        if (event.entity_type === "decision") return 2;
        if (event.entity_type === "relationship") return 3;
        return 4;
      };
      const dependents = members.filter((j) => !doneHere.has(j)).sort((a, b) =>
        dependentRank(a) - dependentRank(b) ||
        Number(cleanEvents[a].device_counter) - Number(cleanEvents[b].device_counter));
      let deferLatch = false;
      for (const j of dependents) {
        const event = cleanEvents[j];
        const q = event.payload as Record<string, unknown>;
        const uncovered = needs.filter((need) => !coreAppliedCovered.has(need));
        const tombstone =
          (event.entity_type === "alias" &&
            ["superseded", "expired", "rejected"].includes(String(q.status))) ||
          (event.entity_type === "relationship" &&
            ["superseded", "expired"].includes(String(q.status))) ||
          (event.entity_type === "config" &&
            ["display_name", "manufacturer", "category", "subcategory",
             "pieces_per_pack", "normalization_unit"]
              .every((k) => q[k] == null)) ||
          (event.entity_type === "tracking" && q.enabled === false);
        const aliasExempt = event.entity_type === "alias" &&
          q.status === "confirmed" && q.supplier_key_weak !== true;
        const refs = event.entity_type === "product"
          ? [String(event.entity_uuid)]
          : event.entity_type === "relationship"
          ? [String(q.source_uuid), String(q.target_uuid)]
          : event.entity_type === "decision"
          ? [q.product_uuid, q.related_product_uuid]
              .filter((v): v is string => typeof v === "string")
          : [String(q.product_uuid)];
        const uncoveredSpecific = uncovered.length && !tombstone &&
          !aliasExempt && refs.some((ref) => uncovered.includes(ref));
        // Slice riservata anche ai dipendenti coperti: oltre la fetta
        // del componente, dipendenti lenti non affamano i componenti
        // successivi (lock bounded); deferiti come conflitto
        // recoverable, latch per non applicare fuori ordine catene
        // base_revision. Need scoperto oltre deadline selezione:
        // codice specifico fail-closed come prima.
        if (deferLatch || Date.now() >= sliceDeadline) {
          deferLatch = true;
          results[j] = decorateRecoverable(j, {
            event_uuid: String(event.event_uuid), status: "conflict",
            code: uncoveredSpecific
              ? (event.entity_type === "product"
                  ? "product_reference_provenance_unverified"
                  : "referenced_product_not_confirmed")
              : "dependency_missing_central",
            extra_fields_ignored: validation.results[j].extra_fields_ignored,
          });
          doneHere.add(j);
          continue;
        }
        if (uncoveredSpecific && Date.now() >= deadline) {
          results[j] = decorateRecoverable(j, {
            event_uuid: String(event.event_uuid), status: "conflict",
            code: event.entity_type === "product"
              ? "product_reference_provenance_unverified"
              : "referenced_product_not_confirmed",
            extra_fields_ignored: validation.results[j].extra_fields_ignored,
          });
          doneHere.add(j);
          continue;
        }
        // Dipendente fallito non avvelena il core gia' applicato; la
        // copertura core soddisfa la provenienza dei suoi prodotti.
        results[j] = await applyOne(j, coreAppliedCovered, tx,
          duplicateBudget, new Set());
        doneHere.add(j);
      }
      for (const j of members) {
        recordOutcome(j, results[j]);
        if (results[j].seq) maxSeq = Math.max(maxSeq, results[j].seq!);
      }
    };

    const order = cleanEvents.map((event, index) => ({ event, index })).sort((a, b) =>
      Number(a.event.device_counter ?? 0) - Number(b.event.device_counter ?? 0));
    const done = new Set<number>();
    let singletonDeferLatch = false;
    for (const { index: i } of order) {
      if (done.has(i)) continue;
      const checked = validation.results[i];
      if (precomputed.has(i)) {
        results[i] = precomputed.get(i)!;
        if (results[i].seq) maxSeq = Math.max(maxSeq, results[i].seq!);
        done.add(i);
        continue;
      }
      if (counterRejected.has(i)) {
        results[i] = decorateRecoverable(i, {
          event_uuid: checked.event_uuid, status: "rejected",
          code: counterRejected.get(i)!,
          extra_fields_ignored: checked.extra_fields_ignored });
        done.add(i);
        continue;
      }
      if (blockedIndices.has(i)) {
        results[i] = decorateRecoverable(i, {
          event_uuid: checked.event_uuid, status: "rejected",
          code: "decision_effect_suspended_until_c4",
          extra_fields_ignored: checked.extra_fields_ignored,
        });
        recordOutcome(i, results[i]);
        done.add(i);
        continue;
      }
      if (checked.status === "rejected") {
        results[i] = decorateRecoverable(i, {
          event_uuid: checked.event_uuid, status: "rejected",
          code: checked.code, extra_fields_ignored: checked.extra_fields_ignored,
        });
        recordOutcome(i, results[i]);
        done.add(i);
        continue;
      }
      if (!authorized) {
        results[i] = { event_uuid: checked.event_uuid, status: "rejected",
          code: unauthorizedCode, extra_fields_ignored: checked.extra_fields_ignored };
        done.add(i);
        continue;
      }
      const leader = componentOf.get(i);
      if (leader !== undefined && components.has(leader) &&
          ![...components.get(leader)!.members].some((j) => done.has(j))) {
        const component = components.get(leader)!;
        await processComponent(component);
        for (const j of component.members) done.add(j);
        singletonDeferLatch = false;
        continue;
      }
      // Singoli lenti tra componenti: oltre la fetta dell'ultimo
      // componente processato (o oltre il globale dopo l'ultimo),
      // deferiti recoverable invece di affamare i componenti restanti.
      if (components.size > 0 && componentsProcessed === 0 &&
          (singletonDeferLatch || Date.now() >= pushStartedAt + 2_000)) {
        // Singoli lenti prima del primo componente: oltre 2s dal lock
        // deferiti, i componenti mantengono la loro fetta globale.
        singletonDeferLatch = true;
        results[i] = decorateRecoverable(i, {
          event_uuid: checked.event_uuid, status: "conflict",
          code: "dependency_missing_central",
          extra_fields_ignored: checked.extra_fields_ignored,
        });
        recordOutcome(i, results[i]);
        done.add(i);
        continue;
      }
      if (referenteGlobalStart !== null && componentsProcessed > 0) {
        const boundary = referenteGlobalStart + Math.ceil(
          2_500 * componentsProcessed / Math.max(1, components.size));
        if (singletonDeferLatch || Date.now() >= boundary) {
          singletonDeferLatch = true;
          results[i] = decorateRecoverable(i, {
            event_uuid: checked.event_uuid, status: "conflict",
            code: "dependency_missing_central",
            extra_fields_ignored: checked.extra_fields_ignored,
          });
          recordOutcome(i, results[i]);
          done.add(i);
          continue;
        }
      }
      results[i] = await applyOne(i, new Set());
      recordOutcome(i, results[i]);
      if (results[i].seq) maxSeq = Math.max(maxSeq, results[i].seq!);
      done.add(i);
    }
    await flushOutcomes();
    // Seed last_acked oltre ogni change reale: clamp a max seq change,
    // mai ack inventato verso il producer.
    const maxChangeSeq = Number((await tx`
      select coalesce(max(seq), 0)::bigint as max_seq
      from eye_supremo.eye_identity_changes`)[0]?.max_seq ?? 0);
    const existingAck = Math.min(
      Number(device?.last_acked_seq ?? 0), maxChangeSeq);
    const complete = Boolean(device && authorized && !dryRun &&
      results.every((r) => (r.status === "accepted" || r.status === "duplicate") &&
        !r.conflict_id && !r.duplicate_candidates_truncated) &&
      !duplicateBudget.truncated);
    let lastAckedSeq = existingAck;
    if (device && authorized && !dryRun) {
      lastAckedSeq = complete ? Math.max(existingAck, maxSeq) : existingAck;
      await tx`
        update eye_supremo.eye_identity_devices
        set last_push_at = now(), last_acked_seq = ${lastAckedSeq}
        where device_id = ${input.device_id}`;
    }
    return { results, lastAckedSeq, duplicateTruncated: duplicateBudget.truncated };
  };
  let pushRun: PushRun;
  if (dryRun) {
    const sentinel = new Error("identity_shadow_rollback");
    try {
      pushRun = await sql.begin(async (tx: Sql) => {
        const out = await run(tx);
        (sentinel as any).out = out;
        throw sentinel;
      });
    } catch (error) {
      if (error !== sentinel) throw error;
      pushRun = (sentinel as any).out;
    }
  } else {
    pushRun = await beginIdentityTransaction(sql, run);
  }
  const results = pushRun.results;
  const counts = { accepted: 0, duplicate: 0, conflict: 0, rejected: 0 };
  for (const result of results) counts[result.status] += 1;
  const retryAfter = Math.max(0, ...results.map((r) => r.retry_after_seconds ?? 0));
  return {
    ...base,
    ok: counts.rejected === 0 && counts.conflict === 0 &&
      !results.some((r) => r.conflict_id || r.duplicate_candidates_truncated) &&
      !pushRun.duplicateTruncated,
    code: counts.conflict || results.some((r) => r.conflict_id) ||
        pushRun.duplicateTruncated
      ? "events_conflict" : counts.rejected ? "events_rejected" : "push_applied",
    results, ...counts, last_acked_seq: pushRun.lastAckedSeq,
    ...(retryAfter > 0 ? { retry_after_seconds: retryAfter } : {}),
    ...(pushRun.duplicateTruncated
      ? { duplicate_candidates_truncated: true } : {}),
  };
}

// ---------------------------------------------------------------------------
// C3: pull incrementale e snapshot dal change log centrale.
//
// Lettura autenticata come le altre azioni identità: sessione valida
// (controllata in index.ts) + dispositivo registrato, non revocato, con
// segreto corrispondente e owner = actor della sessione. Nessuna
// scrittura oltre a last_pull_at del dispositivo. Paginazione dichiarata:
// max 500 change per risposta, next_since/has_more sempre presenti;
// snapshot dichiara snapshot_seq (max seq al momento della lettura) e le
// pagine successive restano ancorate a quel tetto.

export type IdentityPullResponse = {
  ok: boolean; code: string; contract_version: string;
  server_contract_versions: string[]; persisted: false;
  changes: Record<string, unknown>[]; next_since: number; has_more: boolean;
  snapshot_seq?: number;
};

export type IdentityConflictsResponse = {
  ok: boolean; code: string; contract_version: string;
  server_contract_versions: string[]; persisted: false;
  conflicts: Record<string, unknown>[]; next_after_id: number;
  has_more: boolean;
};

const PULL_MAX_LIMIT = 500;

export async function pullIdentityChanges(
  sql: Sql, body: unknown, actor: string, snapshot = false,
): Promise<IdentityPullResponse> {
  const base: IdentityPullResponse = {
    ok: false, code: "pull_invalid", contract_version: IDENTITY_SYNC_CONTRACT,
    server_contract_versions: [IDENTITY_SYNC_CONTRACT], persisted: false,
    changes: [], next_since: 0, has_more: false,
  };
  const owner = canonicalActor(actor) ?? "";
  if (!isRecord(body) || !boundedStructure(body, 6, 512) ||
      Object.keys(body).some((key) => !["contract_version", "device_id",
        "device_secret", "since_seq", "limit", "snapshot_seq",
        "action", "username", "pin"].includes(key)) ||
      body.contract_version !== IDENTITY_SYNC_CONTRACT ||
      !isUuid(body.device_id) || !owner ||
      !isInt(body.since_seq, 0, 9007199254740991) ||
      (body.limit !== undefined && !isInt(body.limit, 1, PULL_MAX_LIMIT)) ||
      (body.snapshot_seq !== undefined &&
        !isInt(body.snapshot_seq, 0, 9007199254740991)) ||
      // Tetto snapshot incoerente col punto di partenza: mai pagine
      // ancorate a un snapshot_seq minore del since richiesto.
      (!snapshot && body.snapshot_seq !== undefined) ||
      (snapshot && body.snapshot_seq !== undefined &&
        isInt(body.since_seq, 0, 9007199254740991) &&
        Number(body.snapshot_seq) < Number(body.since_seq))) {
    return { ...base, code: "pull_request_invalid" };
  }
  const deviceId = String(body.device_id).toLowerCase();
  const since = Number(body.since_seq);
  const rawLimit: unknown = body.limit;
  const limit = rawLimit === undefined ? PULL_MAX_LIMIT : Number(rawLimit);
  const secretHash = await deviceSecretHash(body);
  if (!secretHash) return { ...base, code: "device_secret_required", next_since: since };
  const run = async (tx: Sql): Promise<IdentityPullResponse> => {
    await tx.unsafe("set local statement_timeout = '15s'");
    await tx.unsafe("set local lock_timeout = '5s'");
    const device = (await tx`
      select device_id, revoked_at, owner_actor, device_secret_hash
      from eye_supremo.eye_identity_devices where device_id = ${deviceId}
      limit 1`)[0];
    if (!device) return { ...base, code: "device_not_registered", next_since: since };
    if (device.revoked_at) return { ...base, code: "device_revoked", next_since: since };
    if (device.owner_actor !== owner) {
      return { ...base, code: "device_owner_mismatch", next_since: since };
    }
    if (!secretMatches(device.device_secret_hash, secretHash)) {
      return { ...base, code: "device_secret_mismatch", next_since: since };
    }
    let ceiling: number;
    if (snapshot && body.snapshot_seq === undefined) {
      ceiling = Number((await tx`
        select coalesce(max(seq), 0)::bigint as max_seq
        from eye_supremo.eye_identity_changes`)[0]?.max_seq ?? 0);
    } else if (snapshot) {
      ceiling = Number(body.snapshot_seq);
    } else {
      ceiling = Number.MAX_SAFE_INTEGER;
    }
    const rows = await tx`
      select seq, event_uuid, entity_type, entity_uuid, revision,
             change_type, payload, actor, device_id, base_revision
      from eye_supremo.eye_identity_changes
      where seq > ${since} and seq <= ${ceiling}
      order by seq asc limit ${limit + 1}`;
    const hasMore = rows.length > limit;
    const page = hasMore ? rows.slice(0, limit) : rows;
    const changes = page.map((row: Record<string, unknown>) => ({
      seq: Number(row.seq), event_uuid: String(row.event_uuid).toLowerCase(),
      entity_type: String(row.entity_type),
      entity_uuid: String(row.entity_uuid).toLowerCase(),
      revision: Number(row.revision), change_type: String(row.change_type),
      payload: row.payload, actor: row.actor ?? null,
      device_id: row.device_id ? String(row.device_id).toLowerCase() : null,
      base_revision: row.base_revision == null ? null : Number(row.base_revision),
    }));
    const nextSince = changes.length ? changes[changes.length - 1].seq : since;
    await tx`
      update eye_supremo.eye_identity_devices
      set last_pull_at = now() where device_id = ${deviceId}`;
    return {
      ...base, ok: true, code: snapshot ? "snapshot_ok" : "pull_ok",
      changes, next_since: nextSince, has_more: hasMore,
      ...(snapshot ? { snapshot_seq: ceiling } : {}),
    };
  };
  return await beginIdentityTransaction(sql, run);
}

// C4: elenco conflitti centrali (sola lettura). Stessa autenticazione
// dispositivo del pull: registrato, non revocato, owner = actor della
// sessione, segreto corrispondente. Paginazione per conflict_id
// crescente, max 500; la risoluzione non avviene qui: viaggia come
// decisione umana resolve_conflict nel push (append-only).
export async function listIdentityConflicts(
  sql: Sql, body: unknown, actor: string,
): Promise<IdentityConflictsResponse> {
  const base: IdentityConflictsResponse = {
    ok: false, code: "conflicts_invalid", contract_version: IDENTITY_SYNC_CONTRACT,
    server_contract_versions: [IDENTITY_SYNC_CONTRACT], persisted: false,
    conflicts: [], next_after_id: 0, has_more: false,
  };
  const owner = canonicalActor(actor) ?? "";
  if (!isRecord(body) || !boundedStructure(body, 6, 512) ||
      Object.keys(body).some((key) => !["contract_version", "device_id",
        "device_secret", "after_id", "limit", "status",
        "action", "username", "pin"].includes(key)) ||
      body.contract_version !== IDENTITY_SYNC_CONTRACT ||
      !isUuid(body.device_id) || !owner ||
      (body.after_id !== undefined && !isInt(body.after_id, 0, 9007199254740991)) ||
      (body.limit !== undefined && !isInt(body.limit, 1, PULL_MAX_LIMIT)) ||
      (body.status !== undefined &&
        !["open", "resolved", "dismissed", "all"].includes(String(body.status)))) {
    return { ...base, code: "conflicts_request_invalid" };
  }
  const deviceId = String(body.device_id).toLowerCase();
  const afterId = body.after_id === undefined ? 0 : Number(body.after_id);
  const limit = body.limit === undefined ? PULL_MAX_LIMIT : Number(body.limit);
  const status = body.status === undefined ? "open" : String(body.status);
  const secretHash = await deviceSecretHash(body);
  if (!secretHash) return { ...base, code: "device_secret_required", next_after_id: afterId };
  const run = async (tx: Sql): Promise<IdentityConflictsResponse> => {
    await tx.unsafe("set local statement_timeout = '15s'");
    await tx.unsafe("set local lock_timeout = '5s'");
    const device = (await tx`
      select device_id, revoked_at, owner_actor, device_secret_hash
      from eye_supremo.eye_identity_devices where device_id = ${deviceId}
      limit 1`)[0];
    if (!device) return { ...base, code: "device_not_registered", next_after_id: afterId };
    if (device.revoked_at) return { ...base, code: "device_revoked", next_after_id: afterId };
    if (device.owner_actor !== owner) {
      return { ...base, code: "device_owner_mismatch", next_after_id: afterId };
    }
    if (!secretMatches(device.device_secret_hash, secretHash)) {
      return { ...base, code: "device_secret_mismatch", next_after_id: afterId };
    }
    const rows = status === "all"
      ? await tx`
        select conflict_id, conflict_type, entity_type, entity_key,
               incumbent, challenger, status, resolution_decision_uuid,
               created_at, resolved_at, resolved_by
        from eye_supremo.eye_identity_conflicts
        where conflict_id > ${afterId}
        order by conflict_id asc limit ${limit + 1}`
      : await tx`
        select conflict_id, conflict_type, entity_type, entity_key,
               incumbent, challenger, status, resolution_decision_uuid,
               created_at, resolved_at, resolved_by
        from eye_supremo.eye_identity_conflicts
        where conflict_id > ${afterId} and status = ${status}
        order by conflict_id asc limit ${limit + 1}`;
    const hasMore = rows.length > limit;
    const page = hasMore ? rows.slice(0, limit) : rows;
    const conflicts = page.map((row: Record<string, unknown>) => ({
      conflict_id: Number(row.conflict_id),
      conflict_type: String(row.conflict_type),
      entity_type: String(row.entity_type),
      entity_key: String(row.entity_key),
      incumbent: row.incumbent ?? null,
      challenger: row.challenger ?? null,
      status: String(row.status),
      resolution_decision_uuid: row.resolution_decision_uuid
        ? String(row.resolution_decision_uuid).toLowerCase() : null,
      created_at: row.created_at ? new Date(row.created_at as string).toISOString() : null,
      resolved_at: row.resolved_at ? new Date(row.resolved_at as string).toISOString() : null,
      resolved_by: row.resolved_by ?? null,
    }));
    return {
      ...base, ok: true, code: "conflicts_ok", conflicts,
      next_after_id: conflicts.length ? conflicts[conflicts.length - 1].conflict_id : afterId,
      has_more: hasMore,
    };
  };
  return await beginIdentityTransaction(sql, run);
}
