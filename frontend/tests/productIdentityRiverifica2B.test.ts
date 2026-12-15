import assert from "node:assert/strict";
import test from "node:test";
import {
  catalogPageMetaText,
  centralContractIdentity,
  exclusionReasonLabel,
  identityBadgeText,
  identityDetailText,
  identityScopeLabel,
  identityStateCountLabel,
  identityStateLabel,
  identitySummaryText,
  invoiceIdentityToReview,
  isIdentityToReview,
  isIncoherentMultiProduct,
  isMultiProductPreview,
  isMultiProductReliable,
  isProposedIdentity,
  onlineSearchScopeText,
  productCheckboxLabel,
  productDetailLabel,
  proposedKeyText,
  selectUnitStats,
  shapeOnlineSearchResult,
  supplierOccurrenceKey,
} from "../src/lib/productIdentity.ts";

const UUID_A = "11111111-1111-4111-8111-111111111111";
const UUID_B = "22222222-2222-4222-8222-222222222222";
const UUID_C = "33333333-3333-4333-8333-333333333333";

// Shape REALE completa central_identity_contract (state/exclusion/applied/would_include presenti).
function realShadow(extra: Record<string, unknown> = {}) {
  return {
    contract_version: "product-identity-v1",
    mode: "shadow",
    state: "confirmed",
    exclusion_reason: null,
    applied: false,
    would_include_in_on: true,
    product_uuid: null,
    candidate_product_uuid: UUID_A,
    canonical_name: "descrizione originale inventata",
    candidate_canonical_name: "Prodotto Inventato A",
    fallback_name: "descrizione originale inventata",
    identity_state: "confirmed",
    product_status: "active",
    match_status: "confirmed",
    match_band: "confirmed",
    match_method: "alias_exact",
    match_score: 1,
    reliable: false,
    would_be_reliable: true,
    supplier_id_local: 3,
    supplier_code: "INV1",
    supplier_code_normalized: "inv1",
    ...extra,
  };
}
function realOn(extra: Record<string, unknown> = {}) {
  return realShadow({
    mode: "on",
    applied: true,
    product_uuid: UUID_A,
    candidate_product_uuid: null,
    canonical_name: "Prodotto Inventato A",
    candidate_canonical_name: null,
    reliable: true,
    would_be_reliable: false,
    ...extra,
  });
}

test("1 shape reale shadow confirmed/auto_high: would_be+would_include preview", () => {
  for (const status of ["confirmed", "auto_high"]) {
    const row = { supplier_code: "INV1", product_identity: realShadow({ state: status, match_status: status, match_band: status }) };
    const identity = centralContractIdentity(row, "shadow");
    assert.equal(identity?.reliable, false);
    assert.equal(identity?.applied, false);
    assert.equal(identity?.would_be_reliable, true);
    assert.equal(identity?.would_include_in_on, true);
    assert.equal(identity?.candidate_product_uuid, UUID_A);
    assert.equal(identity?.candidate_canonical_name, "Prodotto Inventato A");
    assert.equal(identity?.product_uuid, null);
    assert.equal(identity?.exclusion_reason, null);
    const badge = identityBadgeText(row, "shadow");
    assert.match(badge, /in anteprima · non applicat/);
    assert.match(badge, /sarebbe inclusa.*ora non applicata, numeri invariati/);
    assert.match(badge, /candidato: Prodotto Inventato A/);
    assert.doesNotMatch(badge, /affidabile e inclusa|canonico:/);
    assert.equal(isIdentityToReview(identity), false);
    assert.equal(isProposedIdentity(identity), false);
  }
});

test("1 shape reale on consumatore shadow: preview candidato; off: nessuna identità", () => {
  const row = { supplier_code: "INV1", product_identity: realOn() };
  const shadow = centralContractIdentity(row, "shadow");
  assert.equal(shadow?.mode, "shadow");
  assert.equal(shadow?.producer_mode, "on");
  assert.equal(shadow?.reliable, false);
  assert.equal(shadow?.applied, false);
  assert.equal(shadow?.would_be_reliable, true);
  assert.equal(shadow?.would_include_in_on, true);
  assert.equal(shadow?.candidate_product_uuid, UUID_A);
  assert.equal(shadow?.candidate_canonical_name, "Prodotto Inventato A");
  assert.equal(shadow?.product_uuid, null);
  assert.doesNotMatch(identityBadgeText(row, "shadow"), /affidabile e inclusa|canonico:/);
  assert.match(identityBadgeText(row, "shadow"), /candidato: Prodotto Inventato A/);
  // on/on resta affidabile; off esplicito nessuna identità/badge
  assert.equal(centralContractIdentity(row, "on")?.reliable, true);
  assert.equal(centralContractIdentity(row, "off"), null);
  assert.equal(identityBadgeText(row, "off"), "");
  assert.equal(identityBadgeText({ identity: { mode: "on", state: "confirmed", reliable: true } }, "off"), "");
  // contratto shadow consumato on: mai economico
  const shadowRow = { product_identity: realShadow() };
  const consumedOn = centralContractIdentity(shadowRow, "on");
  assert.equal(consumedOn?.reliable, false);
  assert.equal(consumedOn?.would_include_in_on, false);
  // Anteprima stale dichiarata come candidato, mai economica/inclusa.
  assert.equal(consumedOn?.candidate_product_uuid, UUID_A);
  assert.equal(consumedOn?.would_be_reliable, true);
  assert.doesNotMatch(identityBadgeText(shadowRow, "on"), /affidabile e inclusa/);
});

test("1 suggested/auto_high reale would_be senza include; arricchita coerente ok", () => {
  const suggested = {
    product_identity: realShadow({ state: "suggested", exclusion_reason: "identity_suggested", would_include_in_on: false, match_status: "suggested", match_band: "auto_high" }),
  };
  const identity = centralContractIdentity(suggested, "shadow");
  assert.equal(identity?.would_be_reliable, true);
  assert.equal(identity?.would_include_in_on, false);
  assert.equal(identity?.state, "suggested");
  assert.equal(identity?.exclusion_reason, "identity_suggested");
  assert.equal(isIdentityToReview(identity), true);
  // arricchita area A coerente
  const enriched = centralContractIdentity({
    product_identity: realShadow({ supplier_codes: ["INV1"] }),
  }, "shadow");
  assert.equal(enriched?.would_include_in_on, true);
  const enrichedOn = centralContractIdentity({
    product_identity: realOn({ would_include_in_on: true, applied: true, would_be_reliable: true }),
  }, "shadow");
  assert.equal(enrichedOn?.would_include_in_on, true);
  assert.equal(enrichedOn?.reliable, false);
});

test("1 flag applied/would_include incoerenti fail-closed", () => {
  const cases = [
    realShadow({ would_include_in_on: false }), // would-be preview dichiarato non include
    realShadow({ applied: true }),
    realShadow({ match_status: "suggested", match_band: "auto_high", would_include_in_on: true }),
    realOn({ applied: false }),
    realOn({ would_include_in_on: false }),
    realOn({ reliable: false, would_be_reliable: true }),
  ];
  for (const contract of cases) {
    const identity = centralContractIdentity({ product_identity: contract }, contract.mode);
    assert.equal(identity?.reliable, false, JSON.stringify(contract));
    assert.equal(identity?.would_include_in_on, false, JSON.stringify(contract));
    assert.equal(identity?.candidate_product_uuid, null, JSON.stringify(contract));
    assert.doesNotMatch(identityBadgeText({ product_identity: contract }, contract.mode), /affidabile e inclusa| · sarebbe inclusa/);
  }
});

test("2/7 ricerca online: cap 500, tier prima limit+offset, diversificazione, legal form, scope", () => {
  const row = (supplier: string, contract: any, n: number) => ({
    supplier_name: supplier, original_description: `inventato ${n}`,
    invoice_number: `F${n}`, product_identity: contract,
  });
  const unknown = realOn({ mode: "on", state: "unknown", exclusion_reason: "central_identity_unverified", applied: false, would_include_in_on: false, reliable: false, would_be_reliable: false, match_status: "unmatched", match_band: "unknown", product_uuid: null, candidate_product_uuid: null, canonical_name: "desc", candidate_canonical_name: null });
  const fetched = [
    row("Alfa S.R.L.", unknown, 1),
    row("Alfa SRL", unknown, 2),
    row("Beta S.p.A.", realOn(), 3),
    row("Gamma S.a.s. & C.", realOn({ product_uuid: UUID_B }), 4),
    row("Beta SPA", realOn(), 5),
    row("Delta", realOn({ state: "suggested", exclusion_reason: "identity_suggested", applied: false, would_include_in_on: false, match_status: "suggested", match_band: "auto_high", reliable: false, would_be_reliable: true, product_uuid: null, candidate_product_uuid: UUID_C, canonical_name: "desc", candidate_canonical_name: "Prodotto C" }), 6),
  ];
  const page1 = shapeOnlineSearchResult({ fetched, gateway: { identity: { mode: "on" } }, limit: 2, offset: 0 });
  // tier affidabili prima, diversificati Beta/Gamma (non Beta/Beta)
  assert.deepEqual(page1.items.map((i: any) => i.invoice_number), ["F3", "F4"]);
  const page2 = shapeOnlineSearchResult({ fetched, gateway: { identity: { mode: "on" } }, limit: 2, offset: 2 });
  assert.deepEqual(page2.items.map((i: any) => i.invoice_number), ["F5", "F6"]);
  assert.equal(page2.offset, 2);
  assert.equal(page2.fetched_count, 6);
  assert.equal(page2.total, 6);
  assert.equal(page2.fetch_cap, 500);
  assert.equal(page2.counts_scope, "fetched_cap_before_pagination");
  assert.equal(page2.reliable_rows, 3);
  assert.equal(page2.would_include_rows, 0);
  // fornitori uniti per forma societaria
  assert.equal(supplierOccurrenceKey("Alfa S.R.L."), supplierOccurrenceKey("Alfa S.p.A."));
  assert.equal(supplierOccurrenceKey("Gamma S.a.s. & C."), "gamma");
  assert.equal(page1.supplier_count_all, 4);
  assert.equal(page1.suppliers.find((s: any) => s.supplier.startsWith("Alfa"))?.rows, 2);
  assert.match(onlineSearchScopeText(page1), /perimetro scaricato 6 righe \(cap 500\)/);
  assert.match(onlineSearchScopeText(page1), /conteggi: perimetro scaricato/);
  // troncamento cap + totale gateway più ampio consumato ma separato
  const capped = shapeOnlineSearchResult({
    fetched, limit: 2, offset: 4,
    gateway: { total: 900, scope: "central_online_fetched_cap", counts_scope: "fetched_deduped_before_limit", identity: { mode: "on" } },
  });
  assert.equal(capped.total_declared, 900);
  assert.equal(capped.total, 6);
  assert.equal(capped.truncated, true);
  assert.match(onlineSearchScopeText(capped), /totale dichiarato 900.*paginazione solo sul perimetro/);
  assert.match(onlineSearchScopeText(capped), /fetch troncato al cap/);
  // shadow: ordine legacy diversificato, would-include conteggiato preview
  const shadowFetched = [
    row("Alfa S.R.L.", realShadow(), 1),
    row("Alfa SRL", realShadow(), 2),
    row("Beta", { ...unknown, mode: "shadow" }, 3),
  ];
  const shadow = shapeOnlineSearchResult({ fetched: shadowFetched, gateway: { identity: { mode: "shadow" } }, limit: 10, offset: 0 });
  assert.deepEqual(shadow.items.map((i: any) => i.invoice_number), ["F1", "F3", "F2"]);
  assert.equal(shadow.would_include_rows, 2);
  assert.equal(shadow.reliable_rows, 0);
});

test("3 multi strict: incoerente misto/review, coerente reliable/preview", () => {
  const reliable = {
    mode: "on", state: "multi_product_reliable", multi_product_reliable: true,
    reliable: true, applied: true, would_include_in_on: true,
    product_uuids: [UUID_A, UUID_B], states: { confirmed: 2, auto_high: 1 },
    needs_review_rows: 0, excluded_rows: 0,
  };
  assert.equal(isMultiProductReliable(reliable), true);
  assert.equal(isIdentityToReview(reliable), false);
  for (const bad of [
    { ...reliable, states: { confirmed: 2, suggested: 1 } },
    { ...reliable, needs_review_rows: 1 },
    { ...reliable, excluded_rows: 1 },
    { ...reliable, product_uuids: [UUID_A] },
    { ...reliable, applied: false },
  ]) {
    assert.equal(isMultiProductReliable(bad), false);
    assert.equal(isIncoherentMultiProduct(bad), true);
    assert.equal(isIdentityToReview(bad), true);
    assert.match(identityDetailText(bad), /Identità mista/);
    assert.equal(invoiceIdentityToReview({ identity: bad, identity_review_rows: 0 }, "on"), true);
  }
  const preview = {
    mode: "shadow", state: "multi_product_preview", multi_product_preview: true,
    reliable: false, would_include_in_on: true,
    proposed_product_uuids: [UUID_A, UUID_B], states: { confirmed: 1, auto_high: 1 },
    needs_review_rows: 0,
  };
  assert.equal(isMultiProductPreview(preview), true);
  assert.equal(isMultiProductPreview({ ...preview, states: { confirmed: 1, unknown: 1 } }), false);
  assert.equal(isIdentityToReview({ ...preview, needs_review_rows: 2 }), true);
});

test("4 label auto_high applicato/preview e suggested distinto nei conteggi", () => {
  assert.equal(identityStateCountLabel("auto_high", "on"), "Automatico affidabile");
  assert.doesNotMatch(identityStateCountLabel("auto_high", "on"), /proposto da verificare/);
  assert.equal(identityStateCountLabel("auto_high", "shadow"), "Automatico in anteprima · non applicato");
  assert.equal(identityStateCountLabel("suggested_auto_high", "on"), "Automatico suggerito · da verificare");
  assert.equal(identityStateCountLabel("suggested", "on"), "Suggerito · da verificare");
});

test("5 catalogo metadata truncated/fetch/pool misto/total e tie unità", () => {
  const aliasOnly = catalogPageMetaText(
    { total: 10, pool_total: 10, returned: 10, limit: 200, fetch_truncated: false, alias_candidates_truncated: true, source: "central" },
    10, 1, 50, { loaded: 10 },
  );
  assert.match(aliasOnly, /candidati alias troncati/);
  assert.doesNotMatch(aliasOnly, /fetch centrale troncato/);
  const mixed = catalogPageMetaText(
    { total: 250, pool_total: 250, central_total: 900, returned: 200, limit: 200, fetch_limit: 200, fetch_truncated: true, source: "mixed", pool_sources: ["local", "central"], total_basis: "pool_after_dedupe_before_page_shape", pagination_capped: true, max_reachable: 2000 },
    50, 1, 50, { loaded: 200 },
  );
  assert.match(mixed, /di almeno 250 nel pool/);
  assert.match(mixed, /sorgente archivio locale \+ centrale/);
  assert.match(mixed, /totale centrale dichiarato 900/);
  assert.match(mixed, /fetch centrale troncato a 200/);
  assert.match(mixed, /paginazione centrale cappata a 2000/);
  assert.match(mixed, /voci caricate 200 \(limite richiesta 200\)/);
  const beyond = catalogPageMetaText({ total: 10, pool_total: 10, returned: 0, limit: 200 }, 0, 3, 50, { loaded: 10 });
  assert.match(beyond, /Nessun prodotto in questa pagina \(oltre il pool\) · pool noto 10/);
  const tie = selectUnitStats({ stats_by_unit: { pz: { purchases: 2 }, ct: { purchases: 2 } }, dominant_unit: "pz" }, "pz", []);
  assert.equal(tie.dominantUnitTied, true);
  assert.deepEqual(tie.tiedUnits, ["ct", "pz"]);
  const mismatch = selectUnitStats({ stats_by_unit: { pz: { purchases: 1 }, ct: { purchases: 5 } }, dominant_unit: "pz" }, "pz", []);
  assert.equal(mismatch.dominantUnitDeclaredMismatch, true);
  const bogus = selectUnitStats({ stats_by_unit: { ct: { purchases: 5 } }, dominant_unit: "pz" }, null, []);
  assert.equal(bogus.dominantUnit, "ct");
});

test("6 a11y label omonimi UUID completo, fallback italiani, dedupe suggested, proposed_key", () => {
  const a = { nome_canonico: "Omonimo Inventato", price_unit: "pz", product_uuid: UUID_A, identity: { mode: "on", state: "confirmed" } };
  const b = { nome_canonico: "Omonimo Inventato", price_unit: "pz", product_uuid: UUID_B, identity: { mode: "on", state: "confirmed" } };
  assert.notEqual(productDetailLabel(a), productDetailLabel(b));
  assert.match(productDetailLabel(a), new RegExp(`unità pz.*UUID ${UUID_A}`));
  assert.notEqual(productCheckboxLabel(a), productCheckboxLabel(b));
  assert.match(productCheckboxLabel(b), new RegExp(UUID_B));
  // fallback mai snake_case grezzo
  for (const label of [
    identityStateLabel("identity_qualcosa_nuova"),
    identityScopeLabel("scope_nuovo_backend"),
    exclusionReasonLabel("motivo_nuovo_backend"),
  ]) assert.doesNotMatch(label, /_/);
  assert.match(identityScopeLabel("fetched_deduped_before_limit"), /perimetro scaricato/);
  // suggested detto una volta nel dettaglio/summary
  const suggested = { mode: "on", state: "suggested", band: "auto_high", reliable: false, would_be_reliable: true, would_include_in_on: false };
  const detail = identityDetailText(suggested);
  assert.equal((detail.match(/suggerit/gi) || []).length, 1);
  const summary = identitySummaryText(suggested);
  assert.equal((summary.match(/proposta esclusa/g) || []).length, 1);
  assert.equal(proposedKeyText({ proposed_key: "chiave-inventata" }), "chiave proposta: chiave-inventata");
  assert.match(proposedKeyText({ identity: { proposed_keys: ["a-inventata", "b-inventata"], proposed_key_mixed: true } }), /chiavi proposte miste: a-inventata, b-inventata/);
  assert.match(identityBadgeText({ proposed_key: "chiave-inventata", identity: { mode: "on", state: "suggested", reliable: false } }, "on"), /chiave proposta: chiave-inventata/);
});
