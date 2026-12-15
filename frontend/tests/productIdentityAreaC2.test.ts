import assert from "node:assert/strict";
import test from "node:test";
import {
  catalogPageMetaText,
  centralContractIdentity,
  fullDayLabel,
  identityBadgeText,
  identityCandidateCapText,
  identityCsvValues,
  identityReliabilityLabel,
  identitySearchCountsText,
  identityStateLabelFor,
  invoiceIdentityToReview,
  isIdentityToReview,
  payloadLimitText,
  productCheckboxLabel,
  searchOrderingLabel,
  searchReasonLabel,
  selectUnitStats,
} from "../src/lib/productIdentity.ts";

const UUID_A = "11111111-1111-4111-8111-111111111111";
const UUID_B = "22222222-2222-4222-8222-222222222222";

function contract(extra: Record<string, unknown> = {}) {
  return {
    contract_version: "product-identity-v1",
    mode: "shadow",
    reliable: false,
    would_be_reliable: true,
    would_include_in_on: true,
    applied: false,
    product_uuid: UUID_A,
    candidate_product_uuid: UUID_A,
    canonical_name: "Prodotto Inventato C",
    candidate_canonical_name: "Prodotto Inventato C",
    identity_state: "confirmed",
    product_status: "active",
    match_status: "confirmed",
    match_band: "confirmed",
    supplier_id_local: 3,
    supplier_code: "INV1",
    supplier_codes: ["INV1"],
    fallback_name: "descrizione inventata",
    match_score: 1,
    ...extra,
  };
}

test("1 shadow would-be: badge would-include coerente, mai economico/incluso", () => {
  const row = { supplier_code: "INV1", product_identity: contract() };
  const identity = centralContractIdentity(row, "shadow");
  assert.equal(identity?.reliable, false);
  assert.equal(identity?.would_be_reliable, true);
  assert.equal(identity?.would_include_in_on, true);
  assert.equal(identity?.applied, false);
  assert.equal(identity?.product_uuid, null);
  assert.equal(identity?.candidate_product_uuid, UUID_A);
  const badge = identityBadgeText(row, "shadow");
  assert.match(badge, /sarebbe inclusa se l’identità fosse attiva · ora non applicata, numeri invariati/);
  assert.match(badge, /candidato: Prodotto Inventato C/);
  assert.doesNotMatch(badge, /affidabile e inclusa|canonico:/);
  // autodichiarazione identity reliable ignorata se c'è il contratto shadow
  const selfDeclared = { ...row, identity: { mode: "on", state: "confirmed", reliable: true } };
  assert.doesNotMatch(identityBadgeText(selfDeclared, "shadow"), /affidabile e inclusa/);
  // suggested auto_high: would-be ma mai would-include
  const suggested = centralContractIdentity({
    product_identity: contract({ state: "suggested", exclusion_reason: "identity_suggested", match_status: "suggested", match_band: "auto_high", would_include_in_on: false }),
  }, "shadow");
  assert.equal(suggested?.would_be_reliable, true);
  assert.equal(suggested?.would_include_in_on, false);
  assert.match(identityReliabilityLabel(suggested), /proposta non applicata · esclusa/);
});

test("validatore shape invalide e legacy allineato backend", () => {
  for (const extra of [
    { fallback_name: ["lista"] },
    { supplier_codes: "INV1" },
    { supplier_codes: [42] },
    { candidate_canonical_name: 42 },
    { canonical_name: 42 },
    { candidate_product_uuid: 42 },
    { reliable: "true" },
    { would_include_in_on: 1 },
    { supplier_code: 42 },
  ]) {
    const identity = centralContractIdentity({ product_identity: contract(extra) }, "shadow");
    assert.equal(identity?.would_be_reliable, false, JSON.stringify(extra));
    assert.equal(identity?.would_include_in_on, false, JSON.stringify(extra));
    assert.equal(identity?.candidate_product_uuid, null, JSON.stringify(extra));
  }
  const legacy = centralContractIdentity({
    product_identity: contract({ mode: "on", state: "legacy", exclusion_reason: "identity_legacy_not_confirmed", reliable: false, would_be_reliable: false, would_include_in_on: false, applied: false, product_uuid: null, candidate_product_uuid: null, candidate_canonical_name: null, identity_state: "legacy" }),
  }, "on");
  assert.equal(legacy?.reliable, false);
  assert.equal(legacy?.state, "legacy");
  assert.equal(legacy?.exclusion_reason, "identity_legacy_not_confirmed");
  assert.equal(legacy?.candidate_product_uuid, null);
  assert.match(identityStateLabelFor(legacy), /Legacy non confermato/);
});

test("3/ bassi ricerca: conteggi affidabili non totali, cap scan/pre-filtri, ordinamento", () => {
  const on = {
    total: 10, supplier_count: 2, supplier_count_all: 5, supplier_count_reliable: 2,
    summary: { rows: 4 }, summary_reliable: { rows: 4 },
    identity: { mode: "on", ordering: "reliable_tiers_first_diversified_by_supplier_within_tier", counts: { confirmed: 4, unknown: 6 } },
  };
  const text = identitySearchCountsText(on);
  assert.match(text, /4 righe affidabili/);
  assert.match(text, /2 fornitori affidabili su 5 fornitori complessivi/);
  assert.doesNotMatch(text, /totali/);
  assert.match(searchOrderingLabel(on), /affidabili prima per tier/);
  assert.match(searchOrderingLabel({ identity: { mode: "shadow" } }), /legacy invariato/);
  assert.match(searchOrderingLabel({ identity: { mode: "off" } }), /^legacy:/);
  const cap = identityCandidateCapText({
    identity: {
      identity_candidates_returned: 50, identity_candidates_total_in_scan: 80,
      identity_candidate_limit: 50, identity_candidates_truncated: true,
      identity_candidate_scan_limit: 1000, identity_candidate_scan_truncated: true,
      identity_candidate_prefilter: "first_token_or_exact_supplier_code",
      identity_candidate_rows_returned: 900, identity_candidate_rows_fetched: 1000,
      identity_candidate_rows_limit: 1000, identity_candidate_rows_truncated: true,
      identity_candidate_rows_prefilter: "accounting_excluded_sql",
    },
  });
  assert.match(cap, /candidati identità 50 di 80.*troncati/);
  assert.match(cap, /scansione candidati max 1000 \(troncata/);
  assert.match(cap, /pre-filtro candidati: prima parola o codice fornitore esatto/);
  assert.match(cap, /pre-filtro righe: esclusioni contabili in SQL/);
  const shadow = identitySearchCountsText({
    supplier_count: 5, supplier_count_would_include: 2, summary_would_include: { rows: 3 },
    identity: { mode: "shadow" },
  });
  assert.match(shadow, /3 righe sarebbero incluse in anteprima.*non applicate/);
  assert.match(shadow, /5 fornitori legacy; in anteprima sarebbero 2 fornitori \(non applicati\)/);
});

test("label italiane ragioni ricerca composte", () => {
  assert.equal(searchReasonLabel("alias_suggested_match_confirmed"), "alias suggerito, match confermato");
  assert.equal(searchReasonLabel("supplier_code_confirmed_match_suggested"), "codice fornitore confermato, match suggerito");
  assert.equal(searchReasonLabel("alias_tokens"), "alias confermato (parole)");
  assert.equal(searchReasonLabel("alias_provisional"), "alias di prodotto provvisorio non confermato");
  assert.equal(searchReasonLabel("supplier_code_legacy"), "codice di prodotto legacy non confermato");
  assert.equal(searchReasonLabel("alias_archived"), "alias di prodotto archiviato");
  assert.doesNotMatch(searchReasonLabel("alias_future"), /alias_future/);
});

test("5 registro multi-prodotto affidabile/preview non da verificare, label/filtro/CSV", () => {
  const reliable = {
    mode: "on", state: "multi_product_reliable", reliable: true,
    product_uuids: [UUID_A, UUID_B], states: { confirmed: 2, auto_high: 1 },
    needs_review_rows: 0,
  };
  assert.equal(identityStateLabelFor(reliable), "Più prodotti affidabili");
  assert.equal(identityReliabilityLabel(reliable), "più prodotti affidabili e inclusi");
  assert.equal(isIdentityToReview(reliable), false);
  assert.equal(invoiceIdentityToReview(
    { identity: reliable, identity_states: { confirmed: 2, auto_high: 1 }, identity_review_rows: 0 }, "on",
  ), false);
  const csv = identityCsvValues({ identity: reliable, product_uuids: [UUID_A, UUID_B] }, { mode: "on" });
  assert.match(csv[0], /più prodotti affidabili \(2 UUID\)/);
  assert.equal(csv[3], `${UUID_A}, ${UUID_B}`);

  const preview = {
    mode: "shadow", state: "multi_product_preview", reliable: false,
    would_include_in_on: true, candidate_product_uuids: [UUID_A, UUID_B],
    states: { confirmed: 1, auto_high: 1 }, needs_review_rows: 0,
  };
  assert.equal(identityStateLabelFor(preview), "Più prodotti in anteprima · non applicati");
  assert.match(identityReliabilityLabel(preview), /sarebbero inclusi.*non applicati, numeri invariati/);
  assert.equal(invoiceIdentityToReview(
    { identity: preview, identity_states: { confirmed: 1, auto_high: 1 }, identity_review_rows: 0 }, "shadow",
  ), false);
  const csvPreview = identityCsvValues(
    { identity: preview, candidate_product_uuids: [UUID_A, UUID_B] }, { mode: "shadow" },
  );
  assert.match(csvPreview[0], /più prodotti in anteprima, non applicati/);
  assert.match(csvPreview[3], /^candidati: /);

  // generico reliable multi-UUID senza stato dedicato
  const generic = { ...reliable, state: "mixed" };
  assert.equal(isIdentityToReview(generic), false);
  assert.equal(invoiceIdentityToReview({ identity: generic, identity_review_rows: 0 }, "on"), false);
  // ma review dichiarata resta review
  assert.equal(invoiceIdentityToReview({ identity: reliable, identity_review_rows: 1 }, "on"), true);
});

test("7 limiti payload generici o assenti dichiarati", () => {
  assert.match(payloadLimitText({}), /senza paginazione\/limiti dichiarati/);
  assert.match(
    payloadLimitText({ pagination: { limit: 500, total: 900, returned: 500, truncated: true } }),
    /caricate 500 di 900 righe.*limite backend 500.*troncato/,
  );
  assert.match(payloadLimitText({ limits: { max_rows: 100 } }), /limite backend 100/);
});

test("catalogo pool/troncamento e unità tie deterministica dichiarata", () => {
  const meta = catalogPageMetaText(
    { total: 250, pool_total: 250, central_total: 900, fetch_limit: 200, fetch_truncated: true, returned: 200, limit: 200, total_basis: "pool_after_dedupe_before_page_shape" },
    50, 1, 50,
  );
  assert.match(meta, /di almeno 250 nel pool caricato/);
  assert.match(meta, /totale centrale dichiarato 900/);
  assert.match(meta, /fetch centrale troncato a 200/);
  assert.match(meta, /voci caricate 200 \(limite richiesta 200\)/);
  const stats = selectUnitStats({
    stats_by_unit: {
      pz: { purchases: 2, min_price: 1, max_price: 2, avg_price: 1.5 },
      ct: { purchases: 2, min_price: 10, max_price: 12, avg_price: 11 },
    },
  }, "pz", []);
  assert.equal(stats.dominantUnit, "ct");
  assert.equal(stats.dominantUnitTied, true);
  assert.deepEqual(stats.tiedUnits, ["ct", "pz"]);
});

test("accessibilità label checkbox omonimi e giorno completo", () => {
  const a = productCheckboxLabel({
    nome_canonico: "Prodotto Omonimo Inventato", price_unit: "pz", categoria: "Inventata",
    product_uuid: UUID_A, identity: { mode: "on", state: "confirmed" },
  });
  const b = productCheckboxLabel({
    nome_canonico: "Prodotto Omonimo Inventato", price_unit: "ct", categoria: "Inventata",
    product_uuid: UUID_B, identity: { mode: "on", state: "confirmed" },
  });
  assert.notEqual(a, b);
  assert.match(a, /unità pz.*UUID 11111111-1111-4111-8111-111111111111/);
  assert.match(b, /unità ct.*UUID 22222222-2222-4222-8222-222222222222/);
  assert.equal(fullDayLabel("2026-01-05"), "5 gennaio 2026");
});
