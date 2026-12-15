import assert from "node:assert/strict";
import test from "node:test";
import {
  catalogPageMetaText, centralContractIdentity, createEscapeStack,
  excludedPointsMetaText, historyDetailMetaText, identityBadgeText,
  identityCanonicalText, identityCsvValues, identityDetailText,
  identityStateLabelFor, identityUuidText, invoiceIdentityToReview,
  isAppliedReliableIdentity, isIdentityToReview, italianCodeLabel,
  mergeSupplierBreakdown, mergeSupplierOrdersPage, payloadLimitText,
  productCheckboxLabel, shapeOnlineInvoicePage, shapeOnlineSearchResult,
  supplierOccurrenceKey, supplierOrdersExportUrl, supplierOrdersPageUrl,
} from "../src/lib/productIdentity.ts";

const UUID = "123e4567-e89b-42d3-a456-426614174000";
const UUID2 = "123e4567-e89b-42d3-a456-426614174001";

/** Shape reale completa row_identity_payload locale, auto_high in on. */
const realLocalAutoHighOn = {
  mode: "on", source: "local_authoritative", state: "auto_high",
  band: "auto_high", match_status: "auto_high", match_method: "code",
  match_score: 0.97, reliable: true, would_be_reliable: true,
  applied: true, would_include_in_on: true, exclusion_reason: null,
  supplier_id: 7, supplier_code: "A1", supplier_code_normalized: "A1",
  product_id: 3, product_uuid: UUID, canonical_name: "Prodotto inventato",
  product_status: "active", identity_state: "confirmed",
};

/** Shape reale completa central_identity_contract. */
const realCentral = (over: any = {}) => ({
  contract_version: "product-identity-v1", mode: "shadow", state: "confirmed",
  product_uuid: null, candidate_product_uuid: UUID,
  canonical_name: "Descrizione originale inventata",
  candidate_canonical_name: "Prodotto inventato", fallback_name: "Descrizione originale inventata",
  identity_state: "confirmed", product_status: "active",
  match_status: "confirmed", match_band: "confirmed", match_method: "code",
  match_score: 1, reliable: false, applied: false, would_be_reliable: true,
  would_include_in_on: true, exclusion_reason: null,
  supplier_id_local: 7, supplier_code: "A1", supplier_code_normalized: "A1",
  ...over,
});
const realCentralOn = (over: any = {}) => realCentral({
  mode: "on", product_uuid: UUID, candidate_product_uuid: null,
  canonical_name: "Prodotto inventato", candidate_canonical_name: null,
  reliable: true, applied: true, would_be_reliable: false, ...over,
});

test("5 auto_high reale on: badge/dettaglio/CSV automatico affidabile, non confermato", () => {
  assert.equal(identityStateLabelFor(realLocalAutoHighOn), "Automatico affidabile");
  assert.match(identityDetailText(realLocalAutoHighOn), /^Automatico affidabile/);
  const row = { article: "Descrizione inventata", canonical_name: "Prodotto inventato", product_uuid: UUID, identity: realLocalAutoHighOn };
  const badge = identityBadgeText(row, "on");
  assert.match(badge, /Automatico affidabile/);
  assert.doesNotMatch(badge, /^Confermato/);
  const csv = identityCsvValues(row, realLocalAutoHighOn);
  assert.match(csv.join(" "), /Automatico affidabile/);
  assert.equal(isAppliedReliableIdentity(realLocalAutoHighOn), true);
});

test("6 validatore centrale: tipi/valori incoerenti fail-closed", () => {
  const cases: any[] = [
    realCentral({ state: 3 }), realCentral({ state: "reliable" }),
    realCentral({ state: "auto_high" }),
    realCentral({ exclusion_reason: 3 }), realCentral({ exclusion_reason: "nope" }),
    realCentral({ exclusion_reason: "identity_suggested" }),
    realCentral({ candidate_product_uuid: null }), // candidate name senza uuid
    realCentral({ candidate_canonical_name: null }),
    realCentral({ product_uuid: UUID2 }),
    realCentral({ match_score: Number.POSITIVE_INFINITY }),
    realCentral({ match_score: "1" }), realCentral({ supplier_id_local: "7" }),
    realCentral({ candidate_product_uuid: "non-uuid" }),
    realCentralOn({ applied: false }), realCentralOn({ would_include_in_on: false }),
    realCentralOn({ reliable: false }),
    realCentral({ reliable: true }), realCentral({ applied: true }),
  ];
  for (const contract of cases) {
    const identity = centralContractIdentity({ product_identity: contract }, "shadow");
    assert.equal(identity?.state, "unknown", JSON.stringify(contract));
    assert.equal(identity?.reliable, false);
    assert.equal(identity?.would_include_in_on, false);
    assert.equal(identity?.candidate_canonical_name ?? null, null);
  }
});

test("6 generico reliable con applied/would falsi non incluso", () => {
  for (const identity of [
    { mode: "on", state: "confirmed", reliable: true, applied: false },
    { mode: "on", state: "auto_high", reliable: true, would_include_in_on: false },
    { mode: "on", state: "confirmed", reliable: true, exclusion_reason: "identity_conflict" },
    { mode: "shadow", state: "confirmed", reliable: true, would_be_reliable: true },
  ]) {
    assert.equal(isAppliedReliableIdentity(identity as any), false);
    assert.equal(isIdentityToReview(identity as any), true);
  }
});

test("consumer assente fail-closed, producer non promosso", () => {
  const row = { description: "Inventata", product_identity: realCentralOn() };
  for (const mode of [undefined, null, "", "auto"]) {
    const identity = centralContractIdentity(row, mode as any);
    assert.equal(identity?.state, "unknown");
    assert.equal(identity?.consumer_mode_missing, true);
    assert.equal(identity?.reliable, false);
  }
  assert.match(identityBadgeText(row), /modalità consumatore non dichiarata/);
  assert.doesNotMatch(identityBadgeText(row), /Prodotto inventato/);
});

test("canonico/UUID suggested e preview qualificati", () => {
  const suggested = {
    mode: "on", state: "suggested_auto_high", band: "auto_high",
    match_status: "suggested", reliable: false, applied: false,
    would_be_reliable: true, would_include_in_on: false,
    exclusion_reason: "identity_suggested",
    candidate_canonical_name: "Candidato inventato", candidate_product_uuid: UUID,
  };
  const item = { canonical_name: "Candidato inventato", product_uuid: UUID };
  assert.match(identityCanonicalText(item, suggested as any), /^candidato:/);
  assert.match(identityUuidText(item, suggested as any), /^UUID candidato/);
  const preview = centralContractIdentity({ product_identity: realCentral() }, "shadow")!;
  assert.match(identityCanonicalText({}, preview), /^candidato:/);
  assert.match(identityUuidText({}, preview), /^UUID candidato/);
});

test("supplier legal frontend=backend casi adiacenti", () => {
  assert.equal(supplierOccurrenceKey("Rossi S.r.l."), supplierOccurrenceKey("ROSSI"));
  assert.equal(supplierOccurrenceKey("Rossi e C. S.n.c."), "rossi");
  assert.equal(supplierOccurrenceKey("Rossi & C. SNC"), "rossi");
  assert.equal(supplierOccurrenceKey("Rossi S.a.s. & C."), "rossi");
  assert.equal(supplierOccurrenceKey("Verdi Società Cooperativa Sociale"), "verdi");
  assert.equal(supplierOccurrenceKey("SRL Rossi"), "srl rossi");
  assert.equal(supplierOccurrenceKey("Rossi SRL Alimentari"), "rossi srl alimentari");
  assert.equal(supplierOccurrenceKey("S.r.l."), "s r l");
  assert.equal(mergeSupplierBreakdown([
    { supplier: "Rossi S.r.l.", rows: 2 }, { supplier: "Rossi", rows: 3 },
  ])?.[0].rows, 5);
  assert.equal(mergeSupplierBreakdown([{ supplier: "Rossi", rows: Number.POSITIVE_INFINITY }]), null);
  assert.equal(mergeSupplierBreakdown([{ supplier: "Rossi", rows: "2" }]), null);
});

test("online: consumer assente legacy/unknown, producer misti dichiarati", () => {
  const items = [
    { description: "A", supplier_name: "Uno", product_identity: realCentralOn() },
    { description: "B", supplier_name: "Due", product_identity: realCentral() },
  ];
  const shaped = shapeOnlineSearchResult({ fetched: items, gateway: { count: 2 }, limit: 50, offset: 0 });
  assert.equal(shaped.identity.consumer_mode_missing, true);
  assert.equal(shaped.identity.mode_mixed, true);
  assert.equal(shaped.reliable_rows, 0);
  assert.equal(shaped.would_include_rows, 0);
  assert.equal(shaped.identity.ordering, "legacy_supplier_diversified");
  assert.ok(shaped.items.every((item: any) => item.identity.state === "unknown"));
});

test("online: tier on, shadow legacy, breakdown/ordering/scope incoerenti ignorati", () => {
  const items = [
    { description: "Suggerita", supplier_name: "Uno", product_identity: realCentral({
      state: "suggested", match_status: "suggested", match_band: "auto_high",
      would_include_in_on: false, exclusion_reason: "identity_suggested",
    }) },
    { description: "Affidabile", supplier_name: "Due", product_identity: realCentralOn() },
  ];
  const on = shapeOnlineSearchResult({
    fetched: items,
    gateway: { count: 2, identity: { mode: "on" }, ordering: "legacy_supplier_diversified",
      counts_scope: "global", scope: "inventato", suppliers_reliable: [{ supplier: "Due", rows: 99 }] },
    limit: 50, offset: 0,
  });
  assert.equal(on.items[0].description, "Affidabile");
  assert.equal(on.reliable_rows, 1);
  assert.equal(on.metadata_incoherent, true);
  assert.notEqual(on.suppliers_reliable?.[0]?.rows, 99);
  const shadow = shapeOnlineSearchResult({
    fetched: [
      { description: "Preview", supplier_name: "Uno", product_identity: realCentral() },
      { description: "Altra", supplier_name: "Due", product_identity: realCentral() },
    ], gateway: { count: 2, identity: { mode: "shadow" }, ordering: "reliable_first" },
    limit: 50, offset: 0,
  });
  assert.equal(shadow.identity.ordering, "legacy_supplier_diversified");
  assert.equal(shadow.would_include_rows, 2);
  assert.equal(shadow.reliable_rows, 0);
  assert.equal(shadow.metadata_incoherent, true);
});

test("online fetched>cap, totale<fetched, Infinity, has_more/next/beyond", () => {
  const items = Array.from({ length: 5 }, (_, i) => ({ description: `Riga ${i}`, supplier_name: "Uno" }));
  const shaped = shapeOnlineSearchResult({
    fetched: items, gateway: { count: 5, total: 2, identity: { mode: "off" } },
    limit: 2, offset: 0, fetchCap: 3,
  });
  assert.equal(shaped.fetched_returned, 5);
  assert.equal(shaped.fetched_count, 3);
  assert.equal(shaped.total_declared, 3);
  assert.equal(shaped.metadata_incoherent, true);
  assert.equal(shaped.has_more, true);
  assert.equal(shaped.next_offset, 2);
  const beyond = shapeOnlineSearchResult({
    fetched: items, gateway: { count: Number.POSITIVE_INFINITY, total: "9" },
    limit: 2, offset: 10, fetchCap: 3,
  });
  assert.equal(beyond.beyond_pool, true);
  assert.equal(beyond.has_more, false);
  assert.equal(beyond.next_offset, null);
  assert.doesNotMatch(JSON.stringify(beyond), /Infinity/);
});

test("pagination metadata catalogo/payload Infinity e ordini totals", () => {
  const catalog = catalogPageMetaText(
    { total: Number.POSITIVE_INFINITY, returned: 2, has_more: true, next_offset: 200 },
    2, 1, 200, { loaded: 200 },
  );
  assert.doesNotMatch(catalog, /Infinity/);
  assert.match(catalog, /metadata totale incoerenti/);
  const payload = payloadLimitText({
    pagination: {
      limit: 200, offset: 0, truncated: true,
      scope: "page_after_sort_checks_full_pool_aggregates_deferred_to_page",
      totals: { movements: 500, summary: Number.POSITIVE_INFINITY },
      returned: { movements: 200, summary: 200 },
      price_history: { limit: 0, truncated: false },
    },
    checks: { total: 500 },
  });
  assert.match(payload, /movimenti 200 di 500/);
  assert.match(payload, /checks\/totali sull'intero pool/);
  assert.doesNotMatch(payload, /Infinity/);
});

test("ordini URL paginazione/Excel e merge pagine preserva checks/totali", () => {
  assert.match(supplierOrdersPageUrl("Fornitore Inventato", { year: 2026, offset: 200 }),
    /limit=200&offset=200&history_limit=0/);
  assert.match(supplierOrdersExportUrl("Fornitore Inventato", { maxRowsPerSheet: 1000 }),
    /max_rows_per_sheet=1000/);
  assert.doesNotMatch(supplierOrdersExportUrl("Fornitore Inventato", {}), /max_rows/);
  const merged = mergeSupplierOrdersPage(
    { movements: [1], summary: [1], prices: [], invoices: [], deliveries: { rows: [1] },
      checks: { total: 9, verify_rows: [1] }, pagination: { totals: { movements: 9 } } },
    { movements: [2], summary: [2], prices: [], invoices: [], deliveries: { rows: [2] },
      checks: { total: 9, verify_rows: [2] }, pagination: { totals: { movements: 9 }, offset: 200 } },
  );
  assert.deepEqual(merged.movements, [1, 2]);
  assert.deepEqual(merged.checks.verify_rows, [1, 2]);
  assert.equal(merged.checks.total, 9);
  assert.equal(merged.pagination.totals.movements, 9);
});

test("history/excluded metadata e cap dichiarati", () => {
  assert.match(historyDetailMetaText({
    history: [1, 2], history_total: 9, history_truncated: true,
    aliases: [1], aliases_total: 4, aliases_truncated: true,
    identity: { supplier_codes: [1], supplier_codes_total: 3, supplier_codes_truncated: true },
  }), /storico backend: 2 righe restituite di 9.*alias: 1 restituiti di 4.*codici fornitore: 1 restituiti di 3/);
  assert.match(excludedPointsMetaText({
    excluded_identity_points: [1], excluded_points_total: 8,
    excluded_points_truncated: true, excluded_points_limit: 1,
  }), /punti esclusi dichiarati 1 di 8 \(cap 1\)/);
});

test("Escape stack solo top-level e unregister", () => {
  const stack = createEscapeStack();
  const calls: string[] = [];
  const offDetail = stack.register(() => calls.push("detail"));
  const offModal = stack.register(() => calls.push("modal"));
  assert.equal(stack.handleEscape(), true);
  assert.deepEqual(calls, ["modal"]);
  offModal();
  assert.equal(stack.handleEscape(), true);
  assert.deepEqual(calls, ["modal", "detail"]);
  offDetail();
  assert.equal(stack.handleEscape(), false);
});

test("fallback italiani, stato ignoto review, aria omonimi, multi shadow registro", () => {
  assert.doesNotMatch(italianCodeLabel("some_new_code"), /_/);
  assert.equal(isIdentityToReview({ mode: "on", state: "stato_nuovo" } as any), true);
  const label = productCheckboxLabel({
    canonical_name: "Omonimo inventato", product_uuid: UUID, unit: "kg",
    supplier_codes: [{ supplier_name: "Fornitore Inventato", supplier_code: "A1" }],
    identity: { mode: "on", state: "confirmed", reliable: true, applied: true },
  });
  assert.match(label, /kg/);
  assert.match(label, /A1/);
  assert.match(label, new RegExp(UUID));
  const coherent = {
    identity: { mode: "shadow", state: "multi_product_preview", would_include_in_on: true,
      would_be_reliable: true, reliable: false, applied: false,
      candidate_product_uuids: [UUID, UUID2] },
    identity_states: { multi_product_preview: 2 },
  };
  assert.equal(invoiceIdentityToReview(coherent, "shadow"), false);
  assert.equal(invoiceIdentityToReview(coherent, "on"), true);
  assert.equal(invoiceIdentityToReview({ identity_states: { multi_product_preview: 2 } }, "shadow"), true);
});

test("online invoice page metadata sanificati e consumer assente", () => {
  const page = shapeOnlineInvoicePage(
    { items: [{ invoice_number: "1" }], total: Number.POSITIVE_INFINITY,
      reliable_rows: 4, suppliers_reliable: [{ supplier: "Uno", rows: 4 }] },
    { limit: 50, offset: 0 },
  );
  assert.equal(page.identity.consumer_mode_missing, true);
  assert.equal(page.reliable_rows, undefined);
  assert.equal(page.suppliers_reliable, undefined);
  assert.equal(page.total, 1);
  assert.equal(page.has_more, false);
  assert.equal(page.next_offset, null);
});
