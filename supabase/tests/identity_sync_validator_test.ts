// Test contratto identity-sync-v1 con soli dati inventati (nessun DB).
import { applyIdentityPush, classifyIdentityDbError, identityEventDigests, identityRateRetryAfter, identitySyncEnabled, rowAssertionEntityUuid, sanitizedIdentityEvent, validateIdentitySyncBatch } from "../functions/eye-central-gateway/identity_sync.ts";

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
  assert(identitySyncEnabled(" True "));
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
      supplier_key: "01234567897", supplier_key_weak: false,
      description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
      supplier_code: "ABC123", supplier_code_normalized: "ABC123",
      status: "confirmed", method: "human", decided_by: "utente-inventato",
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
    alias_uuid: alias, product_uuid: product, scope: "supplier", supplier_key: "01234567897",
    description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
    supplier_code: "abc 123", supplier_code_normalized: "ABC 123", status: "confirmed",
    method: "human", decided_by: "utente-inventato", ...o,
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
    target_uuid: "00000000-0000-4000-8000-0000000000bc", relation_type: "variant_of", status: "superseded", method: "human", decided_by: "utente-inventato" };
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
  for (const action of ["confirm_same", "assign_cluster", "create_product_assign", "mark_different"]) {
    assert(codeOf(event("decision", decision, payload({ action }))) === "valid_dry_run", action);
  }
  // mark_variants richiede due prodotti distinti; le altre azioni un riferimento.
  const related = "00000000-0000-4000-8000-0000000000bc";
  assert(codeOf(event("decision", decision,
    payload({ action: "mark_variants", related_product_uuid: related }))) === "valid_dry_run");
  assert(codeOf(event("decision", decision, payload({ action: "mark_variants" }))) ===
    "decision_variant_target_invalid");
  assert(codeOf(event("decision", decision,
    payload({ action: "mark_variants", related_product_uuid: product }))) ===
    "decision_variant_target_invalid");
  assert(codeOf(event("decision", decision,
    payload({ action: "confirm_same", product_uuid: null }))) === "decision_reference_required");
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


Deno.test("identity-sync C2 revisione: weak derivato, extra sanitizzati, actor/counter/batch", () => {
  const weakBypass = validateIdentitySyncBatch(batch([
    event("alias", alias, {
      alias_uuid: alias, product_uuid: product, scope: "supplier",
      supplier_key: "name:fornitore inventato", supplier_key_weak: false,
      description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
      status: "confirmed", method: "human",
    }),
  ]), "utente-inventato");
  assert(weakBypass.rejected === 1 &&
    weakBypass.results[0].code === "alias_supplier_key_weak_mismatch", JSON.stringify(weakBypass));

  const extra = event("product", product, {
    product_uuid: product, canonical_name: "Prodotto inventato",
    normalized_name: "prodotto inventato", status: "active",
    identity_state: "confirmed", note: "testo libero inventato",
    nested: { customer: "inventato" },
  }, { extra_envelope: "inventato" });
  const sanitized = sanitizedIdentityEvent(extra as any);
  assert(!("note" in (sanitized.payload as any)));
  assert(!("nested" in (sanitized.payload as any)));
  assert(!("extra_envelope" in sanitized));

  const longActor = validateIdentitySyncBatch(batch([
    event("product", product, {
      product_uuid: product, canonical_name: "Prodotto inventato",
      normalized_name: "prodotto inventato", status: "active", identity_state: "confirmed",
    }, { actor: "a".repeat(401) }),
  ]), "a".repeat(401));
  assert(longActor.rejected === 1, JSON.stringify(longActor));

  const first = event("product", product, {
    product_uuid: product, canonical_name: "Prodotto inventato",
    normalized_name: "prodotto inventato", status: "active", identity_state: "confirmed",
  });
  const second = { ...first, event_uuid: "00000000-0000-4000-8000-000000000099" };
  const counters = validateIdentitySyncBatch(batch([first, second]), "utente-inventato");
  assert(counters.results[1].code === "device_counter_not_increasing", JSON.stringify(counters));

  const tooMany = validateIdentitySyncBatch(
    batch(Array.from({ length: 201 }, () => first)), "utente-inventato");
  assert(tooMany.results.length === 201 && tooMany.rejected === 201, JSON.stringify(tooMany.code));
});

Deno.test("identity-sync: alias referente legacy_group/legacy_import, non legacy_alias", () => {
  const aliasPayload = (method: string) => ({
    alias_uuid: alias, product_uuid: product, scope: "global",
    description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
    status: "confirmed", method, decided_by: "utente-inventato",
  });
  for (const method of ["human", "human_review", "review_queue", "legacy_group", "legacy_import"]) {
    assert(codeOf(event("alias", alias, aliasPayload(method))) === "valid_dry_run", method);
  }
  for (const method of ["legacy_alias", "matcher", "system", "unknown"]) {
    assert(codeOf(event("alias", alias, aliasPayload(method))) === "alias_provenance_invalid", method);
  }
  // device_secret di envelope: ammesso, non conta come extra, mai negli eventi sanitizzati.
  const withSecret = validateIdentitySyncBatch(
    { ...batch([event("product", product, productPayload())]),
      device_secret: "test-only-fake-device-secret-validator-000000000000" },
    "utente-inventato");
  assert(withSecret.ok && withSecret.extra_fields_ignored === 0, JSON.stringify(withSecret));
});

Deno.test("identity-sync: fixture shape reale producer backend valida", async () => {
  const fixture = JSON.parse(await Deno.readTextFile(
    new URL("./fixtures/producer_snapshot_events.json", import.meta.url)));
  // Segreto chiaramente finto/di test, forma accettata dal gateway (43-128).
  assert(/^test-only-/.test(fixture.device_secret) &&
         /^[A-Za-z0-9_-]{43,128}$/.test(fixture.device_secret));
  const provisional = fixture.events.find((e: any) =>
    e.entity_type === "product" && e.payload.identity_state === "provisional");
  assert(provisional?.payload.referenced_by_confirmed === true);
  const referente = fixture.events.find((e: any) =>
    e.entity_type === "alias" && e.payload.product_uuid === provisional.entity_uuid);
  assert(referente?.payload.status === "confirmed" &&
         referente.payload.method === "legacy_group", JSON.stringify(referente));
  const result = validateIdentitySyncBatch(fixture, "admin");
  assert(result.ok && result.accepted === fixture.events.length,
         JSON.stringify(result));
});

Deno.test("identity-sync verifica2: UUID uppercase normalizzati e date offset", () => {
  const upper = event("product", product.toUpperCase(), productPayload({
    product_uuid: product.toUpperCase(),
  }));
  upper.event_uuid = String(upper.event_uuid).toUpperCase();
  upper.device_id = device.toUpperCase();
  const body = batch([upper]);
  body.device_id = device.toUpperCase();
  const upperResult = validateIdentitySyncBatch(body, "utente-inventato");
  assert(upperResult.ok);
  // event_uuid in risposta sempre lowercase, anche se inviato uppercase.
  assert(upperResult.results[0].event_uuid ===
         String(upper.event_uuid).toLowerCase(),
         JSON.stringify(upperResult.results[0]));
  const clean = sanitizedIdentityEvent(upper);
  assert(clean.entity_uuid === product);
  assert((clean.payload as Record<string, unknown>).product_uuid === product);
  const badDate = event("product", product, productPayload());
  badDate.occurred_at = "2026-12-16T10:00:00+99:99";
  assert(validateIdentitySyncBatch(batch([badDate]), "utente-inventato")
    .results[0].code === "occurred_at_invalid");
});


Deno.test("identity-sync verifica C2: UUID v1-v5, prefissi legittimi, summary cross-check, classifier/hash", async () => {
  for (const version of [6, 7, 8]) {
    const uuidV = `00000000-0000-${version}000-8000-0000000000bb`;
    assert(codeOf(event("product", uuidV, productPayload({ product_uuid: uuidV }))) ===
      "entity_uuid_invalid", `UUID v${version}`);
  }
  assert(codeOf(event("product", "00000000-0000-9000-8000-0000000000bb",
    productPayload({ product_uuid: "00000000-0000-9000-8000-0000000000bb" }))) ===
    "entity_uuid_invalid");
  // Extra legittimi locale/localization non sono autorita' locale.
  assert(codeOf(event("product", product,
    productPayload({ locale: "it-IT", localization_unit: "pz" }))) === "valid_dry_run");
  assert(codeOf(event("product", product,
    productPayload({ local_authoritative: true }))).startsWith("forbidden_field"));
  const decision = "00000000-0000-4000-8000-0000000000d1";
  const decisionPayload = (o: Record<string, unknown> = {}) => ({
    decision_uuid: decision, action: "confirm_same", actor: "utente-inventato",
    product_uuid: product, alias_uuid: alias,
    after_summary: { product_uuid: product, alias_uuid: alias,
                     action: "confirm_same", status: "confirmed" },
    ...o,
  });
  assert(codeOf(event("decision", decision, decisionPayload())) === "valid_dry_run");
  assert(codeOf(event("decision", decision, decisionPayload({
    after_summary: { product_uuid: "00000000-0000-4000-8000-0000000000bc" },
  }))) === "decision_summary_product_uuid_mismatch");
  assert(codeOf(event("decision", decision, decisionPayload({
    after_summary: { action: "mark_different" },
  }))) === "decision_summary_action_mismatch");
  // Before summary puo' riferire il prodotto precedente (retarget legittimo).
  assert(codeOf(event("decision", decision, decisionPayload({
    before_summary: { product_uuid: "00000000-0000-4000-8000-0000000000bc" },
  }))) === "valid_dry_run");
  // Classifier DB condiviso: solo veri vincoli dati sono outcome stabili.
  for (const code of ["23502", "23503", "23505", "23514", "23P01"]) {
    assert(classifyIdentityDbError({ code }) === "data_constraint", code);
  }
  for (const code of ["42501", "42P01", "42703", "42883", "40001", "40P01",
                      "55P03", "57014", "08006", "53300", "XX000", undefined]) {
    assert(classifyIdentityDbError({ code }) === "temporarily_unavailable",
           String(code));
  }
  assert(classifyIdentityDbError({ code: "outcome_unknown" }) === "outcome_unknown");
  // Hash semantico: weak false/assente e referenced true/assente uguali.
  const aliasEvent = (weak: boolean | undefined) => event("alias", alias, {
    alias_uuid: alias, product_uuid: product, scope: "supplier",
    supplier_key: "01234567897", ...(weak === undefined ? {} : { supplier_key_weak: weak }),
    description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
    status: "confirmed", method: "human", decided_by: "utente-inventato",
  });
  const weakBase = aliasEvent(false) as any;
  const weakFalse = await identityEventDigests(weakBase);
  const weakAbsentEvent = aliasEvent(undefined) as any;
  const weakAbsent = await identityEventDigests(
    { ...weakAbsentEvent, event_uuid: weakBase.event_uuid,
      device_counter: weakBase.device_counter });
  assert(weakFalse.content === weakAbsent.content);
  const referenced = event("product", product,
    productPayload({ referenced_by_confirmed: true }));
  const unreferenced = { ...event("product", product, productPayload()),
    event_uuid: (referenced as any).event_uuid,
    device_counter: (referenced as any).device_counter };
  assert((await identityEventDigests(referenced as any)).content ===
         (await identityEventDigests(unreferenced as any)).content);
});


Deno.test("identity-sync verifica C2: rate 120/60, Retry-After calcolato, evict oldest", () => {
  const now = 1_800_000_000_000;
  const entries = new Map<string, { windowStart: number; count: number }>();
  for (let i = 0; i < 60; i++) {
    assert(identityRateRetryAfter(entries, "ip|admin|identity_push",
      "identity_push", now) === 0);
  }
  assert(identityRateRetryAfter(entries, "ip|admin|identity_push",
    "identity_push", now) === 60);
  for (let i = 0; i < 120; i++) {
    assert(identityRateRetryAfter(entries, "ip|admin|identity_shadow_check",
      "identity_shadow_check", now) === 0);
  }
  assert(identityRateRetryAfter(entries, "ip|admin|identity_shadow_check",
    "identity_shadow_check", now) === 60);
  const full = new Map<string, { windowStart: number; count: number }>();
  for (let i = 0; i < 10_000; i++) {
    full.set(`old-${i}`, { windowStart: now - 1000 + i, count: 1 });
  }
  assert(identityRateRetryAfter(full, "new-key", "identity_push", now) === 0);
  assert(full.size === 10_000 && !full.has("old-0") && full.has("new-key"));
});

Deno.test("identity-sync verifica 6d372e2: actor Unicode code point e spazi raw", () => {
  const emoji61 = "😀".repeat(61);
  const aliasPayload = (decidedBy: string) => ({
    alias_uuid: alias, product_uuid: product, scope: "global",
    description: "PROBE UNICODE", normalized: "probe unicode",
    status: "confirmed", method: "human", decided_by: decidedBy,
  });
  // 61 emoji = 61 code point (122 UTF-16): auth, envelope e decided_by ok.
  const emojiBatch = validateIdentitySyncBatch(batch([
    event("alias", alias, aliasPayload(emoji61), { actor: emoji61 }),
  ]), emoji61);
  assert(emojiBatch.ok, JSON.stringify(emojiBatch));
  // decided_by 121 code point rifiutato, 120 emoji ok.
  assert(validateIdentitySyncBatch(batch([
    event("alias", alias, aliasPayload("😀".repeat(120))),
  ]), "utente-inventato").ok);
  assert(!validateIdentitySyncBatch(batch([
    event("alias", alias, aliasPayload("😀".repeat(121))),
  ]), "utente-inventato").ok);
  // Envelope actor solo forma canonica producer: spazi/case raw rifiutati.
  const spaced = validateIdentitySyncBatch(batch([
    event("tracking", product, { product_uuid: product, enabled: true },
      { actor: `  Utente-Inventato${" ".repeat(140)}` }),
  ]), "utente-inventato");
  assert(!spaced.ok && spaced.results[0].code === "actor_mismatch", JSON.stringify(spaced));
  // Decision payload actor idem: solo canonico esatto.
  const decision = "00000000-0000-4000-8000-0000000000dd";
  const spacedDecision = validateIdentitySyncBatch(batch([
    event("decision", decision, {
      decision_uuid: decision, action: "confirm_same",
      actor: `utente-inventato${" ".repeat(140)}`, product_uuid: product,
    }),
  ]), "utente-inventato");
  assert(!spacedDecision.ok, JSON.stringify(spacedDecision));
  // Niente casefold: ß non equivale a ss.
  const sharpS = validateIdentitySyncBatch(batch([
    event("tracking", product, { product_uuid: product, enabled: true },
      { actor: "ss".repeat(10) }),
  ]), "ß".repeat(10));
  assert(!sharpS.ok && sharpS.results[0].code === "actor_mismatch",
    JSON.stringify(sharpS));
});

Deno.test("identity-sync verifica 8599822: surrogate/deep/huge e decided_by canonico", () => {
  const aliasPayload = (o: Record<string, unknown> = {}) => ({
    alias_uuid: alias, product_uuid: product, scope: "global",
    description: "DESCRIZIONE INVENTATA", normalized: "descrizione inventata",
    status: "confirmed", method: "human", decided_by: "utente-inventato", ...o,
  });
  for (const bad of ["system\u200b", "\u200b=2+2", "admin\u0085",
                     "admin\ud800", "=admin", "UTENTE-INVENTATO",
                     " utente-inventato ", 123, true]) {
    const expected = typeof bad === "string" && bad.includes("\ud800")
      ? "payload_too_deep" : "alias_decision_fields_invalid";
    assert(codeOf(event("alias", alias, aliasPayload({ decided_by: bad }))) ===
      expected, String(bad));
    assert(codeOf(event("alias", alias,
      aliasPayload({ status: "superseded", decided_by: bad }),
      { base_revision: 1 })) === expected, String(bad));
  }
  assert(codeOf(event("product", product,
    productPayload({ canonical_name: "Prodotto\ud800" }))) === "payload_too_deep");
  let deep: Record<string, unknown> = { x: 1 };
  for (let i = 0; i < 20; i++) deep = { nested: deep };
  assert(codeOf(event("product", product, productPayload({ extra: deep }))) ===
    "payload_too_deep");
  assert(codeOf(event("product", product,
    productPayload({ extra: "a".repeat(100_000) }))) === "event_too_large");
  // Actor autenticato/envelope non-stringa o Cf: mai coercito a identità.
  assert(validateIdentitySyncBatch(batch([
    event("product", product, productPayload()),
  ]), 123 as unknown as string).code === "actor_invalid");
  assert(validateIdentitySyncBatch(batch([
    event("product", product, productPayload()),
  ]), "utente\u200b").code === "actor_invalid");
  assert(codeOf(event("product", product, productPayload(),
    { actor: 123 })) === "actor_mismatch");
  // Extra summary decision conteggiati una volta nel risultato e nel totale.
  const decision = "00000000-0000-4000-8000-0000000000de";
  const extra = validateIdentitySyncBatch(batch([
    event("decision", decision, {
      decision_uuid: decision, action: "create_product",
      actor: "utente-inventato", product_uuid: product,
      source_key: "a".repeat(64),
      after_summary: { product_uuid: product, status: "active",
        identity_state: "confirmed", method: "human", note: "inventata" },
    }),
  ]), "utente-inventato");
  assert(extra.results[0].extra_fields_ignored === 1 &&
    extra.extra_fields_ignored === 1, JSON.stringify(extra));
  const bodyEvidence = validateIdentitySyncBatch({
    ...batch([event("product", product, productPayload({ nota: "x" }))]),
    evidence: { nota: "x" }, nota: "x",
  }, "utente-inventato");
  assert(!bodyEvidence.ok &&
    bodyEvidence.code === "forbidden_field:evidence" &&
    bodyEvidence.extra_fields_ignored === 3, JSON.stringify(bodyEvidence));
});

Deno.test("identity-sync: cap200 extra bounded, summary ghost, sanitized proto", () => {
  counter = 1000;
  const events = Array.from({ length: 200 }, (_, i) => event(
    "tracking", product, { product_uuid: product, enabled: true,
      extra: Array.from({ length: 90 }, () => i) }));
  const result = validateIdentitySyncBatch(batch(events), "utente-inventato");
  assert(result.ok && result.accepted === 200, JSON.stringify(result).slice(0, 500));
  const decision = "00000000-0000-4000-8000-0000000000d9";
  const ghost = "00000000-0000-4000-8000-0000000000e9";
  assert(codeOf(event("decision", decision, {
    decision_uuid: decision, action: "confirm_same",
    actor: "utente-inventato", alias_uuid: alias,
    after_summary: { product_uuid: ghost },
  })).startsWith("decision_summary_"));
  assert(sanitizedIdentityEvent({ entity_type: "__proto__",
    payload: { x: 1 } }).payload !== undefined);
  assert(codeOf(event("product", product, productPayload({
    canonical_name: "Prodotto\u00a0inventato",
    normalized_name: "prodotto inventato" }))) === "product_name_invalid");
});


Deno.test("identity-sync verifica14: forbidden canonico, summary alias e formula %", () => {
  assert(codeOf(event("product", product, productPayload({ "local-id": 7 }))) ===
    "forbidden_field:local_id");
  assert(codeOf(event("product", product, productPayload({ "_local_id": 7 }))) ===
    "forbidden_field:field__local_id");
  assert(codeOf(event("product", product, productPayload({ canonical_name: "%Prodotto" }))) ===
    "product_name_invalid");
  const decision = "00000000-0000-4000-8000-0000000000d7";
  assert(codeOf(event("decision", decision, {
    decision_uuid: decision, action: "confirm_same", actor: "utente-inventato",
    product_uuid: product, alias_uuid: alias,
    after_summary: { product_uuid: product,
      alias_uuid: "00000000-0000-4000-8000-0000000000e7" },
  })) === "decision_summary_alias_uuid_mismatch");
});


Deno.test("identity-sync verifica14: batch payload_too_deep early-return senza transazione", async () => {
  let deep: Record<string, unknown> = { x: 1 };
  for (let i = 0; i < 20; i++) deep = { nested: deep };
  const body = { ...batch([event("product", product, productPayload())]), nota: deep };
  let touched = false;
  const sql = (() => { touched = true; throw new Error("sql non atteso"); }) as never;
  const result = await applyIdentityPush(sql, body, "utente-inventato");
  assert(result.code === "payload_too_deep" && !result.persisted &&
    result.results.length === 0 && !touched, JSON.stringify(result));
});
