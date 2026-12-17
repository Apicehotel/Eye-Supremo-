// C5 bootstrap guidato: validatore blocco diagnostico, proposte mappa e
// contratto DOM/accessibilità del pannello wizard. Soli dati inventati.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  identityBootstrapBlockValid,
  identityBootstrapProposalsValid,
} from "../src/lib/identitySync.ts";

const UUID_A = "11111111-1111-4111-8111-111111111111";
const UUID_B = "22222222-2222-4222-8222-222222222222";

const block = (over: Record<string, unknown> = {}) => ({
  wizard_steps: ["inventory", "shadow_report", "primary_choice", "backup",
    "primary_load", "reconciliation"],
  last_step: null, primary_selected: false, primary_choice_automatic: false,
  backup: { verified: false, fresh: false, at: null, bytes: null, sha256: null },
  load: { status: "not_started", total_events: 0, acked: 0, pending: 0,
    blocked: 0, conflict: 0, dead_letter: 0, resumable: false,
    resume_action: "push C2 idempotente" },
  proposals: { proposed: 1, applied: 0, rejected: 0, conflict: 0 },
  uuid_map_entries: 0,
  pc_role: { role: null, designated: false, import_allowed: true,
    consultation_only: false, import_authority: "administration",
    import_format: "XML FatturaPA" },
  gates: { g2_primary_load: "future_gate", g3_shadow_other_pcs: "future_gate" },
  ...over,
});

test("bootstrap C5: blocco diagnostico valido e fail-closed", () => {
  assert.equal(identityBootstrapBlockValid(block()), true);
  assert.equal(identityBootstrapBlockValid(block({
    primary_choice_automatic: true })), false);
  assert.equal(identityBootstrapBlockValid(block({
    gates: { g2_primary_load: "executed", g3_shadow_other_pcs: "future_gate" } })), false);
  assert.equal(identityBootstrapBlockValid(block({
    load: { status: "complete", total_events: 3, acked: 2, pending: 1,
      blocked: 0, conflict: 0, dead_letter: 0, resumable: false,
      resume_action: "push C2 idempotente" } })), false);
  assert.equal(identityBootstrapBlockValid(block({
    backup: { verified: true, fresh: true, at: "2026-12-16T10:00:00Z",
      bytes: 1024, sha256: "a".repeat(64) } })), true);
  assert.equal(identityBootstrapBlockValid(block({
    backup: { verified: true, fresh: true, at: null,
      bytes: 1024, sha256: "a".repeat(64) } })), false);
  assert.equal(identityBootstrapBlockValid(block({
    last_step: { step: "inventory", at: "2026-12-16T10:00:00Z" } })), true);
  assert.equal(identityBootstrapBlockValid(block({
    last_step: { step: "auto_merge", at: "2026-12-16T10:00:00Z" } })), false);
});

const proposal = (over: Record<string, unknown> = {}) => ({
  id: 1, proposal_key: `${UUID_A}->${UUID_B}`,
  local_uuid: UUID_A, central_uuid: UUID_B,
  evidence: { signals: ["confirmed_alias_and_supplier_code"], automatic: false },
  strength: "evident", status: "proposed",
  decided_by: null, decision_uuid: null,
  created_at: "2026-12-16T10:00:00Z", decided_at: null,
  ...over,
});

test("bootstrap C5: proposte mappa validate fail-closed", () => {
  assert.equal(identityBootstrapProposalsValid({
    proposals: [proposal()], counts: { proposed: 1 }, mode: "shadow",
    primary: {},
  }), true);
  assert.equal(identityBootstrapProposalsValid({
    proposals: [proposal({ evidence: { automatic: true } })],
    counts: { proposed: 1 }, mode: "shadow", primary: {},
  }), false);
  assert.equal(identityBootstrapProposalsValid({
    proposals: [proposal({ central_uuid: UUID_A })],
    counts: { proposed: 1 }, mode: "shadow", primary: {},
  }), false);
  assert.equal(identityBootstrapProposalsValid({
    proposals: [proposal({ strength: "certain" })],
    counts: { proposed: 1 }, mode: "shadow", primary: {},
  }), false);
});

test("bootstrap C5: contratto DOM/accessibilità del pannello wizard", () => {
  const panel = readFileSync(
    new URL("../src/components/IdentityBootstrapPanel.tsx", import.meta.url),
    "utf8");
  // Titolo collegato, regioni live per esiti e errori, anteprima
  // obbligatoria prima di approvare/rifiutare, gate dichiarati.
  assert.match(panel, /aria-labelledby="identity-bootstrap-title"/);
  assert.match(panel, /aria-live="polite"/);
  assert.match(panel, /aria-live="assertive"/);
  assert.match(panel, /Anteprima impatto \(obbligatoria\)/);
  assert.match(panel, /preview_token: previewState\.token/);
  assert.match(panel, /Gate G2\/G3/);
  assert.match(panel, /non è mai automatica \(D1\)/);
  // Ruoli fatture dichiarati: import XML solo amministrazione, altri PC
  // sola consultazione; distinto dal primario identità D2.
  assert.match(panel, /solo l'amministrazione, in formato XML \(FatturaPA\)/);
  assert.match(panel, /consultano le fatture in sola lettura e non le importano/);
  assert.match(panel, /decisioni di identità \(D2\), non le fatture/);
  assert.match(panel, /identityBootstrapProposalsValid/);
  const health = readFileSync(
    new URL("../src/pages/DataHealth.tsx", import.meta.url), "utf8");
  assert.match(health, /IdentityBootstrapPanel status=\{syncStatus\}/);
});
