import assert from "node:assert/strict";
import test from "node:test";
import {
  aliasDetailText,
  aliasValidityLabel,
  autocompleteKeyAction,
  buildSupplierDateMatrix,
  canonicalNameAmbiguous,
  excludedSummaryText,
  exportLimitText,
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
  identitySupplierCodesText,
  identityTone,
  invoiceIdentityToReview,
  isIdentityPreview,
  isProposedIdentity,
  isIdentityToReview,
  isIdentityVisible,
  mergeSavedProductConfig,
  mergeSavedProductTracking,
  nextListIndex,
  nextVisibleLimit,
  normalizeUnitLabel,
  orderRowKey,
  productDetailUrl,
  productIdentityPayload,
  selectProductDetail,
  stableConfigFor,
  supplierMatrixKey,
  stableTrackingFor,
  supplierCodeLabel,
  supplierIdentityCheckboxVisible,
  visiblePage,
  groupProductHistoryByUnit,
} from "../src/lib/productIdentity.ts";

test("etichette identità e modalità sono esplicite", () => {
  assert.equal(identityStateLabel("confirmed"), "Confermato");
  assert.equal(identityStateLabel("auto_high"), "Automatico proposto · da verificare");
  assert.equal(identityStateLabelFor({ mode: "on", state: "auto_high", reliable: true }), "Automatico affidabile");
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
  assert.match(excludedSummaryText(identity), /^escluderebbe — identità suggerita \(proposta esclusa\): 1 righe/);
  assert.match(excludedSummaryText(identity), /prodotto archiviato: 1 righe/);
  assert.equal(identityExcludedHeading(identity), "Escluderebbe se l’identità fosse attiva");
  assert.equal(isIdentityPreview(identity), true);
  assert.equal(identityTone({ mode: "shadow", state: "confirmed", reliable: false, would_be_reliable: true }), "warn");
  assert.equal(
    identityReliabilityLabel({ mode: "shadow", reliable: false, would_be_reliable: true, would_include_in_on: true }),
    "sarebbe inclusa se l’identità fosse attiva · ora non applicata, numeri invariati",
  );
  assert.equal(
    identityReliabilityLabel({ mode: "shadow", reliable: false, would_be_reliable: false, would_include_in_on: false }),
    "non applicata · non sarebbe inclusa se l’identità fosse attiva",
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
    "UUID prodotto/candidato dichiarato",
    "Modalità identità",
    "Esclusioni identità (ambito aggregato dichiarato)",
  ]);
  assert.equal(values[1], "Conflitto identità · da verificare");
  assert.equal(values[2], "non applicata · non sarebbe inclusa se l’identità fosse attiva");
  assert.match(values[5], /^ambito aggregato dichiarato — escluderebbe — conflitto identità/);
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
  assert.equal(isIdentityToReview({ mode: "shadow", state: "auto_high", reliable: false, would_be_reliable: true }), true);
  assert.equal(isIdentityToReview({ mode: "on", state: "auto_high", reliable: true }), false);
  assert.equal(isIdentityToReview(undefined), false);
});

test("checkbox identità ordini foglio/fatture, modalità visibile e tab pertinenti", () => {
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "deliveries", mode: "shadow" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "movements", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "summary", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "prices", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "invoices", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "checks", mode: "on" }), false);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: true, tab: "xml", mode: "on" }), false);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: false, tab: "deliveries", mode: "on" }), true);
  assert.equal(supplierIdentityCheckboxVisible({ sheet: false, tab: "invoices", mode: "shadow" }), true);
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
  assert.equal(stableConfigFor(configs, item, "shadow").configured_name, "Legacy");
  assert.equal(stableConfigFor(configs, item, "off").configured_name, "Legacy");
  assert.equal(stableTrackingFor({ "product:uuid-inventato": { enabled: true }, "Nome nuovo": false }, item, "on"), true);
  assert.equal(stableTrackingFor({ "product:uuid-inventato": { enabled: true }, "Nome nuovo": false }, item, "off"), false);
  assert.equal(stableTrackingFor({ "Nome nuovo": true }, item, "shadow"), true);
  assert.equal(stableTrackingFor({ "product:uuid-inventato": { enabled: true }, "Nome nuovo": false }, item, "shadow"), false);
});

test("suggested con banda auto_high è proposta esclusa, warn e da verificare", () => {
  const proposed = {
    mode: "on",
    state: "suggested",
    band: "auto_high",
    match_status: "suggested",
    match_band: "auto_high",
    reliable: false,
    candidate_product_uuid: "uuid-candidato-inventato",
  };
  assert.equal(isProposedIdentity(proposed), true);
  assert.equal(identityStateLabelFor(proposed), "Automatico suggerito · da verificare");
  assert.equal(identityTone(proposed), "warn");
  assert.equal(isIdentityToReview(proposed), true);
  assert.equal(identityReliabilityLabel(proposed), "proposta esclusa dai confronti affidabili");
  assert.match(identitySummaryText(proposed), /proposta esclusa dai confronti affidabili/);

  const shadowProposed = { ...proposed, mode: "shadow", would_be_reliable: true, would_include_in_on: true };
  assert.equal(identityReliabilityLabel(shadowProposed), "proposta non applicata · esclusa dai confronti affidabili");
  assert.equal(identityTone(shadowProposed), "warn");

  const applied = { mode: "on", state: "auto_high", band: "auto_high", reliable: true };
  assert.equal(isProposedIdentity(applied), false);
  assert.equal(identityStateLabelFor(applied), "Automatico affidabile");
  assert.equal(identityTone(applied), "ok");
  assert.equal(isIdentityToReview(applied), false);
});

test("stati ordini mixed/rejected/superseded/expired/future/multiple sono da verificare", () => {
  for (const state of [
    "mixed",
    "identity_mixed",
    "rejected",
    "identity_rejected",
    "superseded",
    "identity_superseded",
    "expired",
    "identity_expired",
    "future",
    "identity_future",
    "not_yet_valid",
    "identity_multiple_candidates",
  ]) {
    assert.equal(isIdentityToReview({ mode: "on", state }), true, state);
    assert.match(identityStateLabel(state), /da verificare/, state);
    assert.notEqual(identityTone({ mode: "on", state }), "ok", state);
  }
  assert.equal(invoiceIdentityToReview({ identity_states: { mixed: 1 } }, "on"), true);
  assert.equal(invoiceIdentityToReview({ identity_review_rows: 2 }, "shadow"), true);
  assert.equal(invoiceIdentityToReview({ rows: [{ identity: { state: "expired" } }] }, "on"), true);
  assert.equal(invoiceIdentityToReview({ identity: { state: "confirmed", reliable: true } }, "on"), false);
  assert.equal(invoiceIdentityToReview({ identity_states: { mixed: 1 } }, "off"), false);
});

test("config stabile solo on, fallback nome solo univoco e niente leak omonimi in sessione", () => {
  const homonymA = { product_uuid: "uuid-a-inventato", nome_canonico: "Prodotto omonimo" };
  const homonymB = { product_uuid: "uuid-b-inventato", nome_canonico: "Prodotto omonimo" };
  const configs = { "Prodotto omonimo": { configured_name: "Legacy condivisa" } };
  assert.equal(stableConfigFor(configs, homonymA, "shadow")?.configured_name, "Legacy condivisa");
  assert.equal(stableConfigFor(configs, homonymA, "on"), undefined);
  assert.equal(
    stableConfigFor({ "Prodotto omonimo": { configured_name: "Univoca", name_key_unique: true } }, homonymA, "on")?.configured_name,
    "Univoca",
  );
  assert.equal(
    stableConfigFor(
      { "Prodotto omonimo": { configured_name: "Altro", product_uuid: "uuid-b-inventato", name_key_unique: true } },
      homonymA,
      "on",
    ),
    undefined,
  );
  assert.deepEqual(productIdentityPayload({ productId: 7, productUuid: "uuid-a-inventato", identity: { mode: "shadow" } }), {
    product_id: null,
    product_uuid: null,
  });
  assert.deepEqual(productIdentityPayload({ productId: 7, productUuid: "uuid-a-inventato", identity: { mode: "on" } }), {
    product_id: 7,
    product_uuid: "uuid-a-inventato",
  });

  const saved = { configured_name: "Solo A", stable_key: "product:uuid-a-inventato" };
  const merged = mergeSavedProductConfig(configs, "Prodotto omonimo", saved, { nameAmbiguous: true });
  assert.equal(merged["product:uuid-a-inventato"].configured_name, "Solo A");
  assert.equal(merged["Prodotto omonimo"], undefined);
  assert.equal(stableConfigFor(merged, homonymB, "on"), undefined);

  const tracking = mergeSavedProductTracking(
    { "Prodotto omonimo": true },
    "Prodotto omonimo",
    { enabled: true, stable_key: "product:uuid-a-inventato" },
    true,
    { nameAmbiguous: true },
  );
  assert.equal(tracking["Prodotto omonimo"], undefined);
  assert.equal(stableTrackingFor(tracking, homonymA, "on"), true);
  assert.equal(stableTrackingFor(tracking, homonymB, "on"), false);
  assert.equal(canonicalNameAmbiguous([homonymA, homonymB], "Prodotto omonimo"), true);
});

test("alias e codici mostrano stato, validità e qualifiche expired/rejected", () => {
  assert.equal(
    aliasValidityLabel({ validity_status: "expired", valid_from: "2025-01-01", valid_to: "2025-12-31" }),
    "scaduto · da verificare · valido dal 2025-01-01 al 2025-12-31",
  );
  assert.match(aliasValidityLabel({ validity_status: "future", valid_from: "2027-01-01" }), /non ancora valido/);
  assert.match(
    aliasDetailText({
      description: "Descrizione inventata",
      scope: "supplier",
      supplier_name: "Fornitore inventato",
      status: "rejected",
      validity_status: "expired",
      valid_to: "2025-12-31",
      supplier_code: "ABC123",
    }),
    /Collegamento rifiutato · da verificare.*codice ABC123.*scaduto/,
  );
  assert.match(
    supplierCodeLabel({ code: "XYZ", supplier_name: "Fornitore inventato", status: "superseded", valid_to: "2025-06-30" }),
    /codice XYZ · fornitore Fornitore inventato · Collegamento sostituito · da verificare · valido fino al 2025-06-30/,
  );
  assert.match(
    identitySupplierCodesText({ supplier_codes: [{ code: "OLD", status: "expired" }] }),
    /codice OLD · Alias scaduto · da verificare/,
  );
});

test("dettaglio prodotto seleziona UUID/unità senza sommare omonimi o unità", () => {
  const details = [
    { product: { canonical_name: "Omonimo", product_uuid: "uuid-a", price_unit: "kg" }, history: [{ normalized_unit: "kg" }] },
    { product: { canonical_name: "Omonimo", product_uuid: "uuid-b", price_unit: "pz" }, history: [{ normalized_unit: "pz" }] },
    { product: { canonical_name: "Omonimo", product_uuid: "uuid-a", price_unit: "pz" }, history: [{ normalized_unit: "pz" }] },
  ];
  assert.equal(selectProductDetail(details, { productUuid: "uuid-a", unit: "kg" })?.product.price_unit, "kg");
  assert.equal(selectProductDetail(details, { productUuid: "uuid-assente", unit: "kg" }), undefined);
  assert.equal(selectProductDetail(details, { unit: "kg" })?.product.product_uuid, "uuid-a");
  assert.equal(productDetailUrl("Prodotto inventato", "uuid-a"), "/central/products/Prodotto%20inventato?product_uuid=uuid-a");
  assert.deepEqual(
    groupProductHistoryByUnit([
      { normalized_unit: "kg", normalized_price: 2 },
      { normalized_unit: "pz", normalized_price: 3 },
      { normalized_unit: "kg", normalized_price: 4 },
    ]).map((group) => [group.unit, group.rows.length]),
    [["kg", 2], ["pz", 1]],
  );
});

test("CSV allineato, chiavi ordini con unità, limiti e paginazione leggera", () => {
  const aggregate = { mode: "on", excluded: [{ reason: "identity_mixed", rows: 1, absolute_spend_eur: 5 }] };
  const values = identityCsvValues({ identity: { mode: "off", state: "legacy" } }, aggregate);
  assert.equal(values.length, identityCsvHeaders(true).length);
  assert.equal(values[4], "Identità disattivata · comportamento legacy");
  const filteredValues = identityCsvValues(
    { canonical_name: "Inventato", identity: { mode: "on", state: "mixed", reliable: false } },
    aggregate,
    { aggregateScope: "esclusioni aggregate intero ambito, non filtrate" },
  );
  assert.match(filteredValues[5], /non filtrate — escluse — identità mista/);
  assert.notEqual(
    orderRowKey({ key: "articolo", code: "ABC", unit: "kg" }),
    orderRowKey({ key: "articolo", code: "ABC", unit: "pz" }),
  );
  assert.deepEqual(visiblePage([1, 2, 3], 2), [1, 2]);
  assert.equal(nextVisibleLimit(200, 450), 400);
  assert.match(exportLimitText({ truncated: true, limit: 1000 }), /troncato.*limite backend 1000|limite backend 1000.*troncato/);
  assert.match(exportLimitText({}), /nessun limite frontend/);
});

test("matrice storico precalcolata e Home/End autocomplete solo a lista aperta", () => {
  const suppliers = [
    {
      supplier_id: 1,
      supplier: "Fornitore inventato",
      unit: "kg",
      points: [
        { date: "2026-01-01", price: 2 },
        { date: "2026-01-01", price: 3 },
        { date: "2026-02-01", price: 4 },
      ],
    },
  ];
  const matrix = buildSupplierDateMatrix(suppliers);
  assert.equal(matrix.get(supplierMatrixKey(suppliers[0]))?.get("2026-01-01")?.length, 2);
  assert.equal(matrix.get(supplierMatrixKey(suppliers[0]))?.get("2026-03-01"), undefined);

  assert.deepEqual(autocompleteKeyAction({ key: "Home", visible: false, length: 3, activeIndex: 1 }), {
    handled: false,
    nextIndex: 1,
  });
  assert.deepEqual(autocompleteKeyAction({ key: "End", visible: false, length: 3, activeIndex: 1 }), {
    handled: false,
    nextIndex: 1,
  });
  assert.deepEqual(autocompleteKeyAction({ key: "End", visible: true, length: 3, activeIndex: 0 }), {
    handled: true,
    nextIndex: 2,
    open: true,
  });
});

test("UUID candidato proposto non viene inviato per config e unità prezzo sono normalizzate", () => {
  assert.deepEqual(
    productIdentityPayload({
      productId: 9,
      productUuid: "uuid-candidato-inventato",
      identity: { mode: "on", state: "suggested", band: "auto_high", reliable: false },
    }),
    { product_id: null, product_uuid: null },
  );
  assert.equal(normalizeUnitLabel("€/kg"), "kg");
  assert.equal(normalizeUnitLabel(" kg "), "kg");
});

import { catalogRowKey, configSaveBlockedReason, identityBadgeText, searchReasonLabel } from "../src/lib/productIdentity.ts";
import { csvOf } from "../src/lib/csv.ts";

test("residui finali: validity_state, catalog_key, badge, config bloccata, CSV formule", () => {
  assert.match(aliasValidityLabel({ validity_state: "future_and_expired" }), /incoerente/);
  assert.match(aliasValidityLabel({ validity_state: "invalid_status" }), /non valido/);
  assert.match(aliasValidityLabel({ validity_state: "rejected" }), /rifiutato/);
  assert.equal(catalogRowKey({ catalog_key: "fingerprint:a", nome_canonico: "Omonimo" }), "fingerprint:a");
  assert.notEqual(
    catalogRowKey({ catalog_key: "fingerprint:a", nome_canonico: "Omonimo" }),
    catalogRowKey({ catalog_key: "fingerprint:b", nome_canonico: "Omonimo" }),
  );
  assert.equal(searchReasonLabel("supplier_code_other_product"), "codice di altro prodotto");
  assert.match(
    identityBadgeText({ supplier_code: "X1", search_reason: "alias_other_product", identity: { mode: "on", state: "confirmed", reliable: false, canonical_name: "Altro" } }, "on"),
    /codice X1.*alias di altro prodotto/,
  );
  assert.match(configSaveBlockedReason({ identity: { state: "archived" } }), /archiviato/);
  assert.match(
    configSaveBlockedReason({ sourceName: "Omonimo", canonical_name_ambiguous: true }),
    /ambiguo/,
  );
  // "-5" stringa puramente numerica resta numero; le formule sono testo.
  assert.equal(csvOf([["=2+2", " +cmd", "-5", "@SUM(A1)", -5, "testo;con;separatori"]]),
    "'=2+2;' +cmd;-5;'@SUM(A1);-5;\"testo;con;separatori\"");
});

import {
  catalogPageMetaText,
  configCandidateLabel,
  identityScopeLabel,
  selectUnitStats,
} from "../src/lib/productIdentity.ts";

test("area B: mode prima ambiguità, shadow legacy, merge non sovrascrive stabile", () => {
  const item = {
    nome_canonico: "Omonimo Area B", product_uuid: "uuid-a",
    canonical_name_ambiguous: true, identity: { mode: "shadow" },
  };
  const configs = {
    "Omonimo Area B": { configured_name: "Legacy" },
    "product:uuid-a": { configured_name: "Stabile" },
  };
  assert.equal(stableConfigFor(configs, item, "shadow")?.configured_name, "Legacy");
  assert.equal(stableConfigFor(configs, item, "off")?.configured_name, "Legacy");
  assert.equal(stableConfigFor(configs, item, "on")?.configured_name, "Stabile");
  const tracking = { "Omonimo Area B": true, "product:uuid-a": { enabled: false } };
  assert.equal(stableTrackingFor(tracking, item, "shadow"), true);
  assert.equal(stableTrackingFor(tracking, item, "on"), false);
  const merged = mergeSavedProductConfig(
    configs, "Omonimo Area B", { configured_name: "Shadow salvata" },
    { nameAmbiguous: true, mode: "shadow" },
  );
  assert.equal(merged["Omonimo Area B"].configured_name, "Shadow salvata");
  assert.equal(merged["product:uuid-a"].configured_name, "Stabile");
  const mergedTracking = mergeSavedProductTracking(
    tracking, "Omonimo Area B", { enabled: false }, false,
    { nameAmbiguous: true, mode: "shadow" },
  );
  assert.equal(mergedTracking["Omonimo Area B"], false);
  assert.deepEqual(mergedTracking["product:uuid-a"], { enabled: false });
});

test("area B: archiviato tutti i campi, productId non sblocca, label candidato", () => {
  for (const detail of [
    { product: { status: "archived" } },
    { product_status: "archived" },
    { status: "archived" },
    { archived: true },
    { identity: { product_status: "archived" } },
    { identity: { archived: true } },
  ]) {
    assert.match(configSaveBlockedReason(detail, [], "on"), /archiviato/);
  }
  assert.match(
    configSaveBlockedReason(
      { sourceName: "Omonimo", productId: 9, productUuid: "uuid-archiviato" },
      [{ product_id: 9, product_uuid: "uuid-archiviato", status: "archived" }],
      "on",
    ),
    /archiviato/,
  );
  assert.match(
    configSaveBlockedReason(
      { sourceName: "Omonimo", canonical_name_ambiguous: true, productUuid: "uuid-a" },
      [], "shadow",
    ),
    /shadow/,
  );
  assert.equal(
    configSaveBlockedReason(
      { sourceName: "Omonimo", canonical_name_ambiguous: true, productUuid: "uuid-a" },
      [], "on",
    ),
    "",
  );
  assert.match(
    configCandidateLabel({ identity: { mode: "on", state: "provisional", candidate_canonical_name: "Candidato B" } }),
    /provvisorio non confermato: Candidato B/,
  );
  assert.match(
    configCandidateLabel({ identity: { mode: "on", state: "legacy", identity_state: "legacy", candidate_canonical_name: "Legacy B" } }),
    /legacy non confermato/,
  );
  assert.match(
    identityBadgeText({ identity: { mode: "on", state: "provisional", reliable: false, candidate_canonical_name: "Candidato B" } }, "on"),
    /candidato: Candidato B/,
  );
});

test("area B: registro mixed/auto_high/unknown/provisional/scope", () => {
  assert.equal(identityStateLabel("mixed_reliable"), "Confermato/automatico affidabile");
  assert.equal(invoiceIdentityToReview({
    identity: { mode: "on", state: "mixed_reliable", reliable: true },
    identity_states: { confirmed: 1, auto_high: 1 }, identity_review_rows: 0,
  }, "on"), false);
  assert.equal(invoiceIdentityToReview({
    identity: { mode: "on", state: "auto_high", reliable: true },
    identity_states: { auto_high: 1 }, identity_review_rows: 0,
  }, "on"), false);
  assert.equal(invoiceIdentityToReview({
    identity: { mode: "shadow", state: "suggested_auto_high", reliable: false },
    identity_states: { auto_high: 1 }, identity_review_rows: 1,
  }, "shadow"), true);
  assert.equal(invoiceIdentityToReview({
    identity: { mode: "on", state: "mixed", reliable: false },
    identity_states: { unknown: 1, provisional: 1, legacy: 1 },
    identity_review_rows: 3, identity_empty_description_rows: 1,
  }, "on"), true);
  assert.match(
    identityScopeLabel("all_product_rows_in_invoice_including_empty_description_non_product_excluded"),
    /incluse descrizioni vuote/,
  );
});

test("area B: statistiche unità selezionata/dominante/altre e meta catalogo", () => {
  const detail = {
    stats: {
      dominant_unit: "pz",
      stats_by_unit: {
        pz: { purchases: 2, priced_purchases: 1, min_price: 10, max_price: 10, avg_price: 10 },
        ct: { purchases: 1, priced_purchases: 1, min_price: 30, max_price: 30, avg_price: 30 },
      },
    },
  };
  const selected = selectUnitStats(detail, "ct", []);
  assert.equal(selected.purchases, 1);
  assert.equal(selected.avgPrice, 30);
  assert.equal(selected.dominantUnit, "pz");
  assert.deepEqual(selected.otherUnits, [{ unit: "pz", purchases: 2 }]);
  const absent = selectUnitStats(detail, "kg", []);
  assert.equal(absent.purchases, 0);
  assert.equal(absent.avgPrice, null);
  assert.match(
    catalogPageMetaText({ total: 2500, fetch_limit: 200, fetch_truncated: true, has_more: true }, 50, 1, 50),
    /di almeno 2500 nel pool caricato.*fetch centrale troncato a 200/,
  );
});
