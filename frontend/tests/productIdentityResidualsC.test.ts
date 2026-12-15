import assert from "node:assert/strict";
import test from "node:test";
import { csvOf } from "../src/lib/csv.ts";
import {
  centralContractIdentity,
  identityBadgeText,
  identityCsvValues,
  identityReliabilityLabel,
  identityStateLabelFor,
  isAppliedReliableIdentity,
  isIdentityToReview,
} from "../src/lib/productIdentity.ts";

const UUID_A = "11111111-1111-4111-8111-111111111111";

function contract(extra: Record<string, unknown> = {}) {
  return {
    contract_version: "product-identity-v1",
    mode: "on",
    reliable: true,
    would_be_reliable: true,
    would_include_in_on: true,
    product_uuid: UUID_A,
    candidate_product_uuid: UUID_A,
    canonical_name: "Prodotto C Inventato",
    candidate_canonical_name: "Prodotto C Inventato",
    identity_state: "confirmed",
    product_status: "active",
    match_status: "confirmed",
    match_band: "confirmed",
    supplier_id_local: 7,
    supplier_code: "C1",
    match_score: 1,
    ...extra,
  };
}

test("CSV: negativi stringa numerici restano numeri, formule neutralizzate", () => {
  assert.equal(
    csvOf([["-5", "-12,50", "+3", "-2+3", "=2+2", " +cmd", "@SUM(A1)", "\t=cmd", -5, "testo"]]),
    "-5;-12,50;+3;'-2+3;'=2+2;' +cmd;'@SUM(A1);'\t=cmd;-5;testo",
  );
});

test("UI provisional/legacy mai affidabile anche se dichiarato reliable", () => {
  for (const identityState of ["provisional", "legacy"]) {
    const identity = {
      mode: "on", state: "confirmed", match_status: "confirmed",
      reliable: true, would_be_reliable: true, would_include_in_on: true,
      identity_state: identityState, product_uuid: UUID_A,
      canonical_name: "Prodotto C Inventato",
    };
    assert.equal(isAppliedReliableIdentity(identity), false);
    assert.match(identityReliabilityLabel(identity), /non confermato · escluso/);
    assert.equal(isIdentityToReview(identity), true);
  }
  assert.equal(
    identityStateLabelFor({ mode: "on", state: "confirmed", identity_state: "provisional" }),
    "Provvisorio · da verificare",
  );
});

test("badge centrale online/query dal contratto validato, consumatore esplicito", () => {
  const row = { supplier_code: "C1", product_identity: contract() };
  assert.match(identityBadgeText(row, "on"), /Confermato · affidabile e inclusa · codice C1 · canonico: Prodotto C Inventato/);
  assert.equal(centralContractIdentity(row, "on")?.reliable, true);

  const provisional = { supplier_code: "C1", product_identity: contract({ state: "provisional", exclusion_reason: "identity_provisional", reliable: false, would_be_reliable: false, would_include_in_on: false, applied: false, product_uuid: null, candidate_product_uuid: null, candidate_canonical_name: null, identity_state: "provisional" }) };
  assert.equal(centralContractIdentity(provisional, "on")?.reliable, false);
  assert.match(identityBadgeText(provisional, "on"), /Provvisorio · da verificare/);
  assert.doesNotMatch(identityBadgeText(provisional, "on"), /affidabile e inclusa/);

  const bogus = { product_identity: contract({ product_uuid: "uuid-bogus", candidate_product_uuid: "uuid-bogus" }) };
  assert.equal(centralContractIdentity(bogus, "on")?.reliable, false);
  assert.doesNotMatch(identityBadgeText(bogus, "on"), /affidabile e inclusa/);

  assert.doesNotMatch(identityBadgeText(row, "shadow"), /affidabile e inclusa/);
  const selfDeclared = { identity: undefined, product_identity: { mode: "on", state: "confirmed", reliable: true } };
  assert.doesNotMatch(identityBadgeText(selfDeclared, "on"), /affidabile e inclusa/);
});

test("CSV candidato dichiarato come candidato, non canonico applicato", () => {
  const values = identityCsvValues(
    {
      candidate_canonical_name: "Candidato C Inventato",
      candidate_product_uuid: UUID_A,
      identity: { mode: "on", state: "suggested", reliable: false, candidate_product_uuid: UUID_A },
    },
    { mode: "on" },
  );
  assert.equal(values[0], "candidato: Candidato C Inventato");
  assert.equal(values[3], `candidato: ${UUID_A}`);
});
