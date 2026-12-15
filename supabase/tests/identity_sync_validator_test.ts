// Test contratto identity-sync-v1 con soli dati inventati (nessun DB).
import { identitySyncEnabled, validateIdentitySyncBatch } from "../functions/eye-central-gateway/identity_sync.ts";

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
    event("row_assertion", "00000000-0000-4000-8000-0000000000dd", {
      row_key: "hash-inventato:0", product_uuid: product, mode: "on",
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
    event("row_assertion", "00000000-0000-4000-8000-0000000000dd", {
      row_key: "hash-inventato:1", product_uuid: product, mode: "shadow",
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
