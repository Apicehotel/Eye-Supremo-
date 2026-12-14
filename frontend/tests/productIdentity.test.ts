import assert from "node:assert/strict";
import test from "node:test";
import {
  excludedSummaryText,
  identityModeLabel,
  identityStateLabel,
  identitySummaryText,
  isIdentityToReview,
  stableConfigFor,
  stableTrackingFor,
} from "../src/lib/productIdentity.ts";

test("etichette identità e modalità sono esplicite", () => {
  assert.equal(identityStateLabel("confirmed"), "Confermato");
  assert.equal(identityStateLabel("auto_high"), "Automatico affidabile");
  assert.equal(identityStateLabel("suggested"), "Suggerito · da verificare");
  assert.equal(identityModeLabel("shadow"), "Anteprima identità · numeri invariati");
  assert.equal(identityModeLabel("off"), "Identità disattivata · comportamento legacy");
});

test("riepilogo shadow dichiara esclusioni come anteprima", () => {
  const identity = {
    mode: "shadow",
    included_rows: 3,
    reliable_percent_rows: 60,
    excluded_rows: 2,
    excluded_absolute_spend_eur: 25,
    excluded_are_preview: true,
    excluded: [{ reason: "identity_suggested", rows: 2, absolute_spend_eur: 25 }],
  };
  assert.match(identitySummaryText(identity), /escluderebbe 2 righe/);
  assert.match(excludedSummaryText(identity), /identità suggerita: 2 righe/);
});

test("filtro da verificare include suggeriti/ignoti/conflitti", () => {
  assert.equal(isIdentityToReview({ state: "suggested" }), true);
  assert.equal(isIdentityToReview({ state: "unknown" }), true);
  assert.equal(isIdentityToReview({ state: "conflict" }), true);
  assert.equal(isIdentityToReview({ state: "confirmed" }), false);
  assert.equal(isIdentityToReview({ state: "auto_high" }), false);
  assert.equal(isIdentityToReview(undefined), false);
});

test("configurazione e monitoraggio stabili vincono sul nome legacy", () => {
  const item = { product_uuid: "uuid-inventato", nome_canonico: "Nome nuovo" };
  const configs = {
    "Nome nuovo": { configured_name: "Legacy" },
    "product:uuid-inventato": { configured_name: "Stabile", pieces_per_pack: 24 },
  };
  assert.equal(stableConfigFor(configs, item).configured_name, "Stabile");
  assert.equal(stableTrackingFor({ "product:uuid-inventato": { enabled: true } }, item), true);
  assert.equal(stableTrackingFor({ "Nome nuovo": true }, item), true);
});
