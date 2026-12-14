import assert from "node:assert/strict";
import test from "node:test";
import {
  excludedSummaryText,
  exportScopeText,
  hasUnverifiedFallback,
  identityCsvHeaders,
  identityCsvValues,
  identityExcludedHeading,
  identityModeLabel,
  identityReliabilityLabel,
  identityStateLabel,
  identityStateLabelFor,
  identitySummaryText,
  identityTone,
  isIdentityPreview,
  isIdentityToReview,
  isIdentityVisible,
  nextListIndex,
  stableConfigFor,
  stableTrackingFor,
  supplierIdentityCheckboxVisible,
} from "../src/lib/productIdentity.ts";

test("etichette identità e modalità sono esplicite", () => {
  assert.equal(identityStateLabel("confirmed"), "Confermato");
  assert.equal(identityStateLabel("auto_high"), "Automatico affidabile");
  assert.equal(identityStateLabel("suggested"), "Suggerito · da verificare");
  assert.equal(identityStateLabel("conflict"), "Conflitto identità · da verificare");
  assert.equal(identityStateLabel("archived"), "Archiviato · identità non utilizzabile");
  assert.equal(identityStateLabel("identity_archived"), "Archiviato · identità non utilizzabile");
  assert.equal(identityStateLabelFor({ state: "confirmed", product_status: "archived" }), "Archiviato · identità non utilizzabile");
  assert.equal(identityModeLabel("shadow"), "Anteprima identità · numeri invariati");
  assert.equal(identityModeLabel("off"), "Identità disattivata · comportamento legacy");
});

test("riepilogo shadow usa includerebbe/escluderebbe e reliable resta non applicato", () => {
  const identity = {
    mode: "shadow",
    reliable: false,
    included_rows: 3,
    reliable_percent_rows: 60,
    excluded_rows: 2,
    excluded_absolute_spend_eur: 25,
    excluded_are_preview: true,
    excluded: [
      { reason: "identity_suggested", rows: 1, absolute_spend_eur: 10 },
      { reason: "identity_archived", rows: 1, absolute_spend_eur: 15 },
    ],
  };
  const summary = identitySummaryText(identity);
  assert.match(summary, /includerebbe 3 righe se attivata/);
  assert.match(summary, /60% righe sarebbero affidabili/);
  assert.match(summary, /escluderebbe 2 righe/);
  assert.doesNotMatch(summary, /righe affidabili incluse|escluse 2 righe/);
  assert.match(excludedSummaryText(identity), /^escluderebbe — identità suggerita: 1 righe/);
  assert.match(excludedSummaryText(identity), /prodotto archiviato: 1 righe/);
  assert.equal(identityExcludedHeading(identity), "Escluderebbe se l’identità fosse attiva");
  assert.equal(isIdentityPreview(identity), true);
  assert.equal(identityTone({ mode: "shadow", state: "confirmed", reliable: false, would_be_reliable: true }), "warn");
  assert.equal(
    identityReliabilityLabel({ mode: "shadow", reliable: false, would_be_reliable: true, would_include_in_on: true }),
    "sarebbe inclusa se l’identità fosse attiva",
  );
  assert.equal(
    identityReliabilityLabel({ mode: "shadow", reliable: false, would_be_reliable: false, would_include_in_on: false }),
    "non sarebbe inclusa se l’identità fosse attiva",
  );
});

test("on dichiara incluse/escluse e tono warn con esclusioni o fallback non verificato", () => {
  const clean = { mode: "on", state: "auto_high", reliable: true, included_rows: 4, excluded_rows: 0 };
  assert.match(identitySummaryText(clean), /4 righe affidabili incluse/);
  assert.equal(identityTone(clean), "ok");
  assert.equal(identityReliabilityLabel(clean), "affidabile e inclusa");

  const withExclusions = {
    mode: "on",
    state: "confirmed",
    reliable: true,
    included_rows: 4,
    excluded_rows: 1,
    excluded_absolute_spend_eur: 12,
    excluded: [{ reason: "identity_conflict", rows: 1, absolute_spend_eur: 12 }],
  };
  assert.match(identitySummaryText(withExclusions), /escluse 1 righe/);
  assert.match(excludedSummaryText(withExclusions), /^escluse — conflitto identità/);
  assert.equal(identityTone(withExclusions), "warn");

  const fallback = {
    mode: "on",
    state: "unknown",
    reliable: false,
    source: "central_name",
    fallback: "canonical_name",
    excluded_rows: 1,
    excluded: [{ reason: "central_identity_unverified", rows: 1, absolute_spend_eur: 7 }],
  };
  assert.equal(hasUnverifiedFallback(fallback), true);
  assert.match(identitySummaryText(fallback), /attenzione: fallback non verificato/);
  assert.equal(identityTone(fallback), "warn");
});

test("off è legacy: niente identità visibile, colonne CSV o riepilogo esclusioni", () => {
  const off = { mode: "off", state: "legacy", reliable: null, excluded_rows: 0, excluded: [] };
  assert.equal(isIdentityVisible(off), false);
  assert.equal(identitySummaryText(off), "Identità disattivata · comportamento legacy");
  assert.equal(excludedSummaryText(off), "");
  assert.equal(identityReliabilityLabel(off), "");
  assert.deepEqual(identityCsvHeaders(false), []);
  assert.deepEqual(identityCsvValues({ canonical_name: "Inventato", identity: off }, off), []);
  assert.equal(isIdentityToReview({ mode: "off", state: "unknown" }), false);
});

test("CSV identità dichiara stato, affidabilità shadow e ambito/filtri", () => {
  const aggregate = {
    mode: "shadow",
    excluded_are_preview: true,
    excluded: [{ reason: "identity_conflict", rows: 1, absolute_spend_eur: 3 }],
  };
  const values = identityCsvValues(
    {
      canonical_name: "Prodotto inventato",
      product_uuid: "uuid-inventato",
      identity: { mode: "shadow", state: "conflict", reliable: false, would_include_in_on: false },
    },
    aggregate,
  );
  assert.deepEqual(identityCsvHeaders(true), [
    "Prodotto canonico identità",
    "Stato identità",
    "Affidabilità identità",
    "UUID prodotto",
    "Modalità identità",
    "Esclusioni identità",
  ]);
  assert.equal(values[1], "Conflitto identità · da verificare");
  assert.equal(values[2], "non sarebbe inclusa se l’identità fosse attiva");
  assert.match(values[5], /^escluderebbe — conflitto identità/);
  assert.equal(
    exportScopeText("Consegne anno 2026", ["testo “inventato”", "solo identità da verificare"]),
    "Consegne anno 2026 · filtri applicati: testo “inventato” · solo identità da verificare",
  );
  assert.equal(exportScopeText("Controlli XML", []), "Controlli XML · nessun filtro applicato");
});

test("filtro da verificare include suggeriti/ignoti/conflitti/archiviati, non affidabili", () => {
  assert.equal(isIdentityToReview({ mode: "on", state: "suggested" }), true);
  assert.equal(isIdentityToReview({ mode: "shadow", state: "unknown" }), true);
  assert.equal(isIdentityToReview({ mode: "on", state: "conflict" }), true);
  assert.equal(isIdentityToReview({ mode: "on", state: "archived" }), true);
  assert.equal(isIdentityToReview({ mode: "on", state: "identity_archived" }), true);
  assert.equal(isIdentityToReview({ mode: "on", state: "confirmed" }), false);
  assert.equal(isIdentityToReview({ mode: "shadow", state: "auto_high", reliable: false, would_be_reliable: true }), false);
  assert.equal(isIdentityToReview(undefined), false);
});

test("checkbox identità ordini solo foglio, modalità visibile e tab pertinenti", () => {
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "deliveries", mode: "shadow" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "movements", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "summary", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "prices", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "invoices", mode: "on" }), false);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "checks", mode: "on" }), false);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "xml", mode: "on" }), false);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: false, tab: "deliveries", mode: "on" }), false);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "deliveries", mode: "off" }), false);
});

test("navigazione tastiera liste/tab con wrap, Home ed End", () => {
  assert.equal(nextListIndex(-1, 3, "ArrowDown"), 0);
  assert.equal(nextListIndex(2, 3, "ArrowDown"), 0);
  assert.equal(nextListIndex(-1, 3, "ArrowUp"), 2);
  assert.equal(nextListIndex(0, 3, "ArrowLeft"), 2);
  assert.equal(nextListIndex(1, 3, "Home"), 0);
  assert.equal(nextListIndex(1, 3, "End"), 2);
  assert.equal(nextListIndex(0, 0, "ArrowDown"), -1);
});

test("configurazione e monitoraggio stabili vincono sul nome legacy, ma off resta legacy", () => {
  const item = { product_uuid: "uuid-inventato", nome_canonico: "Nome nuovo" };
  const configs = {
    "Nome nuovo": { configured_name: "Legacy" },
    "product:uuid-inventato": { configured_name: "Stabile", pieces_per_pack: 24 },
  };
  assert.equal(stableConfigFor(configs, item, "on").configured_name, "Stabile");
  assert.equal(stableConfigFor(configs, item, "shadow").configured_name, "Stabile");
  assert.equal(stableConfigFor(configs, item, "off").configured_name, "Legacy");
  assert.equal(stableTrackingFor({ "product:uuid-inventato": { enabled: true }, "Nome nuovo": false }, item, "on"), true);
  assert.equal(stableTrackingFor({ "product:uuid-inventato": { enabled: true }, "Nome nuovo": false }, item, "off"), false);
  assert.equal(stableTrackingFor({ "Nome nuovo": true }, item), true);
});
