// Test contratto identity-sync-v1 con soli dati inventati (nessun DB).
import { identitySyncEnabled, rowAssertionEntityUuid, validateIdentitySyncBatch } from "../functions/eye-central-gateway/identity_sync.ts";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const device = "00000000-0000-4000-8000-0000000000aa";
const product = "00000000-0000-4000-8000-0000000000bb";
const alias = "00000000-0000-4000-8000-0000000000cc";
let counter = 0;
const event = (entityType: string, entityUuid: string, payload: Record<string, unknown>, overrides: Record<string, unknown> = {}) => ({
  contract_version: "identity-sync-v1",
  event_uuid: `00000000-0000-4000-8000-${String(++counter).padStart(12, "0")}`,
  device_id: device,
  device_counter: counter,
  entity_type: entityType,
  entity_uuid: entityUuid,
  change_type: entityType === "decision" ? "decision" : "upsert",
  base_revision: 0,
  actor: "utente-inventato",
  occurred_at: "2026-12-15T10:00:00Z",
  payload,
  ...overrides,
});
const batch = (events: unknown[]) => ({ contract_version: "identity-sync-v1", device_id: device, events });

Deno.test("identity-sync: flag server spento di default", () => {
  assert(!identitySyncEnabled(undefined));
  assert(!identitySyncEnabled("false"));
  assert(!identitySyncEnabled("1"));
  assert(identitySyncEnabled("true"));
});

Deno.test("identity-sync: shape reale valida in dry-run senza persistenza", () => {
  const result = validateIdentitySyncBatch(batch([
    event("product", product, {
      product_uuid: product, canonical_name: "Prodotto inventato 100 g",
      normalized_name: "prodotto inventato 100 g", flavor: "fragola",
      content_quantity: 100, content_unit: "g", status: "active", identity_state: "confirmed",
    }),
    event("alias", alias, {
      alias_uuid: alias, product_uuid: product, scope: "supplier",
      supplier_key: "00000000000", supplier_key_weak: false,
      description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
      supplier_code: "ABC123", supplier_code_normalized: "ABC123",
      status: "confirmed", method: "human",
    }),
    event("config", product, { product_uuid: product, pieces_per_pack: 6, normalization_unit: "pz" }),
    event("tracking", product, { product_uuid: product, enabled: true }),
    event("row_assertion", rowAssertionEntityUuid("hash-inventato:0", product, "hash-inventato"), {
      row_key: "hash-inventato:0", invoice_source_hash: "hash-inventato", row_index: 0,
      product_uuid: product, mode: "on",
      reliable: true, applied: true, match_status: "auto_high", match_band: "auto_high",
      match_method: "matcher", match_score: 0.98, identity_state: "confirmed",
      product_status: "active", contract_version: "product-identity-v1",
    }),
  ]), "utente-inventato");
  assert(result.ok && result.accepted === 5 && result.rejected === 0, JSON.stringify(result));
  assert(result.dry_run && !result.persisted);
});

Deno.test("identity-sync: suggeriti, candidati e autorità autodichiarata rifiutati", () => {
  const result = validateIdentitySyncBatch(batch([
    event("alias", alias, {
      alias_uuid: alias, product_uuid: product, scope: "global",
      description: "X inventata", normalized: "x inventata", status: "suggested",
    }),
    event("row_assertion", rowAssertionEntityUuid("hash-inventato:1", product, "hash-inventato"), {
      row_key: "hash-inventato:1", invoice_source_hash: "hash-inventato", row_index: 1,
      product_uuid: product, mode: "shadow",
      reliable: false, applied: false, match_status: "suggested", match_band: "auto_high",
      identity_state: "confirmed", product_status: "active",
      candidate_product_uuid: product,
    }),
    event("product", product, {
      product_uuid: product, canonical_name: "Prodotto inventato",
      normalized_name: "prodotto inventato", status: "active",
      identity_state: "confirmed", local_authoritative: true,
    }),
    event("product", product, {
      product_uuid: product, canonical_name: "Prodotto inventato",
      normalized_name: "prodotto inventato", status: "active", identity_state: "provisional",
    }),
  ]), "utente-inventato");
  assert(!result.ok && result.accepted === 0 && result.rejected === 4, JSON.stringify(result));
  assert(result.results[0].code === "alias_status_not_syncable");
  assert(result.results[2].code.startsWith("forbidden_field"));
});

Deno.test("identity-sync: actor, device, duplicati e limiti fail-closed", () => {
  const validPayload = {
    product_uuid: product, canonical_name: "Prodotto inventato",
    normalized_name: "prodotto inventato", status: "active", identity_state: "confirmed",
  };
  const actorMismatch = validateIdentitySyncBatch(
    batch([event("product", product, validPayload, { actor: "altro-inventato" })]),
    "utente-inventato",
  );
  assert(actorMismatch.results[0].code === "actor_mismatch");
  const dup = event("product", product, validPayload);
  const duplicate = validateIdentitySyncBatch(batch([dup, dup]), "utente-inventato");
  assert(duplicate.accepted === 1 && duplicate.results[1].code === "event_uuid_duplicate_in_batch");
  assert(validateIdentitySyncBatch({ contract_version: "identity-sync-v2", device_id: device, events: [dup] }, "utente-inventato").code === "contract_unsupported");
  assert(validateIdentitySyncBatch(batch(Array.from({ length: 201 }, () => dup)), "utente-inventato").code === "events_count_invalid");
  const tooLarge = validateIdentitySyncBatch(batch([
    event("alias", alias, {
      alias_uuid: alias, product_uuid: product, scope: "global",
      description: "x".repeat(9000), normalized: "x", status: "confirmed",
    }),
  ]), "utente-inventato");
  assert(tooLarge.results[0].code === "event_too_large");
});

const productPayload = (overrides: Record<string, unknown> = {}) => ({
  product_uuid: product, canonical_name: "Prodotto inventato",
  normalized_name: "prodotto inventato", status: "active",
  identity_state: "confirmed", ...overrides,
});
const codeOf = (ev: unknown) =>
  validateIdentitySyncBatch(batch([ev]), "utente-inventato").results[0].code;

Deno.test("identity-sync: chiavi semantiche extra rifiutate case-insensitive", () => {
  for (const extra of [
    { Product_ID: 7 }, { "supplier-id": 7 }, { id: 7 },
    { localAuthoritative: true }, { force_override: true },
    { supplierIdLocal: 7 }, { nested: { ID: 7 } },
  ]) {
    assert(codeOf(event("product", product, productPayload(extra))).startsWith("forbidden_field"), JSON.stringify(extra));
  }
  assert(codeOf(event("product", product, productPayload(), { product_id: 7 })).startsWith("forbidden_field"));
  // Extra innocuo resta ignorato e contato.
  const ok = validateIdentitySyncBatch(batch([event("product", product, productPayload({ nota_breve: "x" }))]), "utente-inventato");
  assert(ok.ok && ok.extra_fields_ignored === 1, JSON.stringify(ok));
});

Deno.test("identity-sync: provisional/legacy solo referenziati, cross-field prodotto", () => {
  assert(codeOf(event("product", product, productPayload({ identity_state: "provisional" }))) === "product_identity_not_confirmed");
  assert(codeOf(event("product", product, productPayload({ identity_state: "legacy", referenced_by_confirmed: true }))) === "valid_dry_run");
  assert(codeOf(event("product", product, productPayload({ status: "archived" }))) === "product_change_status_mismatch");
  assert(codeOf(event("product", product, productPayload({ status: "archived" }), { change_type: "archive" })) === "valid_dry_run");
  const merged = "00000000-0000-4000-8000-0000000000be";
  assert(codeOf(event("product", product, productPayload({ status: "merged", merged_into_uuid: merged }), { change_type: "merge" })) === "valid_dry_run");
  assert(codeOf(event("product", product, productPayload({ status: "merged", merged_into_uuid: merged }))) === "product_change_status_mismatch");
});

Deno.test("identity-sync: alias globale/codice/date/terminali", () => {
  const aliasPayload = (o: Record<string, unknown> = {}) => ({
    alias_uuid: alias, product_uuid: product, scope: "supplier", supplier_key: "00000000000",
    description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
    supplier_code: "abc 123", supplier_code_normalized: "ABC 123", status: "confirmed", ...o,
  });
  assert(codeOf(event("alias", alias, aliasPayload())) === "valid_dry_run");
  assert(codeOf(event("alias", alias, aliasPayload({ scope: "global", supplier_key: null }))) === "alias_global_supplier_code_unexpected");
  assert(codeOf(event("alias", alias, aliasPayload({ supplier_code_normalized: "ABC123" }))) === "alias_supplier_code_normalized_mismatch");
  assert(codeOf(event("alias", alias, aliasPayload({ supplier_code_normalized: null }))) === "alias_supplier_code_pair_invalid");
  assert(codeOf(event("alias", alias, aliasPayload({ valid_from: "2026-02-30" }))) === "alias_validity_invalid");
  assert(codeOf(event("alias", alias, aliasPayload({ decided_at: "2026-02-30T10:00:00Z" }))) === "alias_decided_at_invalid");
  assert(codeOf(event("alias", alias, aliasPayload({ status: "superseded" }))) === "alias_terminal_without_base_revision");
  assert(codeOf(event("alias", alias, aliasPayload({ status: "expired" }), { base_revision: 2 })) === "valid_dry_run");
  const rel = "00000000-0000-4000-8000-0000000000cf";
  const relPayload = { relationship_uuid: rel, source_uuid: product,
    target_uuid: "00000000-0000-4000-8000-0000000000bc", relation_type: "variant_of", status: "superseded" };
  assert(codeOf(event("relationship", rel, relPayload)) === "relationship_terminal_without_base_revision");
  assert(codeOf(event("relationship", rel, relPayload, { base_revision: 1 })) === "valid_dry_run");
});

Deno.test("identity-sync: decisioni reali, snapshot allowlist, undo/resolve", () => {
  const decision = "00000000-0000-4000-8000-0000000000d1";
  const payload = (o: Record<string, unknown> = {}) => ({
    decision_uuid: decision, action: "create_product", actor: "utente-inventato",
    product_uuid: product, source_key: "a".repeat(64),
    after_summary: { product_uuid: product, status: "active", identity_state: "confirmed", method: "human" },
    ...o,
  });
  assert(codeOf(event("decision", decision, payload())) === "valid_dry_run");
  for (const action of ["confirm_same", "assign_cluster", "create_product_assign", "mark_variants", "mark_different"]) {
    assert(codeOf(event("decision", decision, payload({ action }))) === "valid_dry_run", action);
  }
  assert(codeOf(event("decision", decision, payload({ action: "create" }))) === "decision_action_invalid");
  assert(codeOf(event("decision", decision, payload({ after_summary: { note: "testo libero inventato" } }))) === "decision_summary_invalid");
  assert(codeOf(event("decision", decision, payload({ after_summary: { product_id: 7 } }))).startsWith("forbidden_field"));
  assert(codeOf(event("decision", decision, payload({ source_key: "supplier:7|name:descrizione inventata" }))) === "decision_source_key_not_hashed");
  const undoOf = "00000000-0000-4000-8000-0000000000d2";
  assert(codeOf(event("decision", decision, payload({ action: "undo", undo_of_uuid: undoOf }))) === "decision_change_type_mismatch");
  assert(codeOf(event("decision", decision, payload({ action: "undo", undo_of_uuid: undoOf }), { change_type: "undo" })) === "valid_dry_run");
  assert(codeOf(event("decision", decision, payload({ action: "resolve_conflict" }), { change_type: "conflict_resolved" })) === "decision_conflict_id_required");
  assert(codeOf(event("decision", decision, payload({ action: "resolve_conflict", conflict_id: 3 }), { change_type: "conflict_resolved" })) === "valid_dry_run");
  assert(codeOf(event("decision", decision, payload({ conflict_id: 3 }))) === "decision_conflict_id_unexpected");
});

Deno.test("identity-sync: asserzione riga legata e contratto obbligatorio, byte reali", () => {
  const rowPayload = (o: Record<string, unknown> = {}) => ({
    row_key: "hash-inventato:0", invoice_source_hash: "hash-inventato", row_index: 0,
    product_uuid: product, mode: "on", reliable: true, applied: true,
    match_status: "confirmed", match_band: "confirmed", identity_state: "confirmed",
    product_status: "active", contract_version: "product-identity-v1", ...o,
  });
  const entity = rowAssertionEntityUuid("hash-inventato:0", product, "hash-inventato");
  assert(codeOf(event("row_assertion", entity, rowPayload())) === "valid_dry_run");
  assert(codeOf(event("row_assertion", "00000000-0000-4000-8000-0000000000dd", rowPayload())) === "row_assertion_entity_uuid_mismatch");
  assert(codeOf(event("row_assertion", entity, rowPayload({ row_key: "hash-inventato:9" }))) === "row_assertion_row_key_mismatch");
  const noContract = rowPayload(); delete (noContract as any).contract_version;
  assert(codeOf(event("row_assertion", entity, noContract)) === "row_assertion_contract_invalid");
  const ev = event("product", product, productPayload());
  assert(validateIdentitySyncBatch(batch([ev]), "utente-inventato", 1_008_193).code === "batch_too_large");
  assert(validateIdentitySyncBatch(batch([ev]), "utente-inventato", 1_008_192).ok);
  assert(codeOf(event("product", product, productPayload(), { occurred_at: "2026-02-30T10:00:00Z" })) === "occurred_at_invalid");
});
