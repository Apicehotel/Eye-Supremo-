import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  identityConflictConsciousRequired,
  identityConflictDecisionUuids,
  identityConflictParamsReady,
  identityConflictProductUuids,
  identityConflictResolutionLabel,
  identityConflictResolutionParams,
  identityConflictsQueueValid,
  identitySyncValid,
  type IdentityConflictItem,
} from "../src/lib/identitySync.ts";

// C4: shape reale della coda conflitti e contratto DOM/accessibilità del
// pannello (D7). Il runner frontend non trasforma JSX: come gli altri
// test di accessibilità del repo, il DOM viene verificato sul markup
// sorgente del componente (label associate, regioni live, descrizioni).

const item = (over: Partial<IdentityConflictItem> = {}): IdentityConflictItem => ({
  id: 1, conflict_key: "central:41", source: "central", central_conflict_id: 41,
  conflict_type: "duplicate_product_candidate", entity_type: "product",
  entity_key: "product:inventato", entity_uuid: null, incumbent: null,
  challenger: null, status: "open", resolution: null,
  resolution_decision_uuid: null, proposal: null,
  resolutions_available: ["merge_products", "mark_different", "dismiss"],
  created_at: "2026-12-16T10:00:00", resolved_at: null, resolved_by: null,
  ...over,
});

const queue = (over: Record<string, unknown> = {}) => ({
  conflicts: [item()], counts: { open: 1 },
  primary: { primary_confirmed: true }, mode: "on", ...over,
});

test("coda conflitti C4: shape reale accettata, incoerenze rifiutate", () => {
  assert.equal(identityConflictsQueueValid(queue()), true);
  assert.equal(identityConflictsQueueValid(queue({ mode: "auto" })), false);
  assert.equal(identityConflictsQueueValid(queue({ counts: { open: -1 } })), false);
  assert.equal(identityConflictsQueueValid(queue({
    conflicts: [item({ source: "matcher" })] })), false);
  assert.equal(identityConflictsQueueValid(queue({
    conflicts: [item({ resolutions_available: ["auto_merge"] })] })), false);
  assert.equal(identityConflictsQueueValid(queue({
    conflicts: [item({ status: "auto_resolved" })] })), false);
  assert.equal(identityConflictsQueueValid(null), false);
});

test("coda conflitti C4: etichette risoluzioni umane, mai automatiche", () => {
  assert.match(identityConflictResolutionLabel("merge_products"), /Fusione assistita/);
  assert.match(identityConflictResolutionLabel("mark_different"), /diversi/);
  assert.match(identityConflictResolutionLabel("undo_decision"), /Undo consapevole/);
});

const PRODUCT_A = "11111111-1111-4111-8111-111111111111";
const PRODUCT_B = "22222222-2222-4222-8222-222222222222";
const DECISION_A = "33333333-3333-4333-8333-333333333333";

test("parametri risoluzione C4: candidati dai riepiloghi contendenti", () => {
  const mergeItem = item({
    entity_type: "product", entity_uuid: PRODUCT_A,
    incumbent: { product_uuid: PRODUCT_A },
    challenger: { payload: { product_uuid: PRODUCT_B } },
  });
  assert.deepEqual(identityConflictProductUuids(mergeItem), [PRODUCT_A, PRODUCT_B]);
  const undoItem = item({
    conflict_type: "undo_vs_later_decision", entity_type: "decision",
    entity_key: `decision:${DECISION_A}`, entity_uuid: DECISION_A,
    incumbent: null, challenger: { decision_uuid: DECISION_A },
  });
  assert.deepEqual(identityConflictDecisionUuids(undoItem), [DECISION_A]);
  // Un undo contendente dichiara il target in undo_of_uuid, non se stesso.
  const challengerUndo = item({
    entity_type: "decision", entity_uuid: null,
    challenger: { payload: { decision_uuid: PRODUCT_B, undo_of_uuid: DECISION_A } },
  });
  assert.deepEqual(identityConflictDecisionUuids(challengerUndo), [DECISION_A, PRODUCT_B]);
});

test("parametri risoluzione C4: corpo preview/resolve per risoluzione", () => {
  const mergeItem = item({
    entity_type: "product", entity_uuid: PRODUCT_A,
    incumbent: { product_uuid: PRODUCT_A },
    challenger: { product_uuid: PRODUCT_B },
  });
  // Default: primo prodotto dichiarato (incumbent); scelta esplicita vince.
  assert.deepEqual(identityConflictResolutionParams(mergeItem, "merge_products", {}),
    { survivor_uuid: PRODUCT_A });
  assert.deepEqual(identityConflictResolutionParams(
    mergeItem, "merge_products", { survivor_uuid: PRODUCT_B }),
    { survivor_uuid: PRODUCT_B });
  assert.equal(identityConflictParamsReady(mergeItem, "merge_products", {}), true);
  assert.equal(identityConflictParamsReady(
    item({ incumbent: { product_uuid: PRODUCT_A }, challenger: null }),
    "merge_products", {}), false);
  // Archive/unarchive inviano product_uuid, mai parametri di altre scelte.
  assert.deepEqual(identityConflictResolutionParams(
    mergeItem, "archive_product", { product_uuid: PRODUCT_B, survivor_uuid: PRODUCT_A }),
    { product_uuid: PRODUCT_B });
  assert.equal(identityConflictParamsReady(mergeItem, "unarchive_product", {}), true);
  // Undo: decision_uuid scelta e confirm_conscious sempre dichiarati.
  const undoItem = item({
    conflict_type: "undo_vs_later_decision", entity_type: "decision",
    entity_key: `decision:${DECISION_A}`, entity_uuid: DECISION_A,
  });
  assert.deepEqual(identityConflictResolutionParams(undoItem, "undo_decision", {}),
    { decision_uuid: DECISION_A, confirm_conscious: false });
  assert.deepEqual(identityConflictResolutionParams(
    undoItem, "undo_decision", { confirm_conscious: true }),
    { decision_uuid: DECISION_A, confirm_conscious: true });
  assert.equal(identityConflictParamsReady(undoItem, "undo_decision", {}), true);
  assert.equal(identityConflictParamsReady(
    item({ entity_type: "decision", entity_uuid: null }), "undo_decision", {}), false);
  // Risoluzioni senza parametri: corpo vuoto, nessun residuo da altre scelte.
  assert.deepEqual(identityConflictResolutionParams(
    mergeItem, "keep_central", { survivor_uuid: PRODUCT_B }), {});
  // Gate conferma consapevole guidato dall'anteprima backend.
  assert.equal(identityConflictConsciousRequired({ confirm_conscious_required: true }), true);
  assert.equal(identityConflictConsciousRequired({ confirm_conscious_required: false }), false);
  assert.equal(identityConflictConsciousRequired(null), false);
});

test("pannello conflitti C4: contratto DOM/accessibilità (D7)", () => {
  const source = readFileSync(
    new URL("../src/components/IdentityConflictsPanel.tsx", import.meta.url), "utf8");
  // Titolo associato alla regione del pannello.
  assert.match(source, /aria-labelledby="identity-conflicts-title"/);
  assert.match(source, /<h2 id="identity-conflicts-title">/);
  // Select con label esplicita associata per id, per ogni conflitto.
  assert.match(source, /<label htmlFor=\{`identity-conflict-resolution-\$\{item\.id\}`\}>/);
  assert.match(source, /<select id=\{`identity-conflict-resolution-\$\{item\.id\}`\}/);
  // Anteprima obbligatoria: conferma disabilitata senza anteprima
  // corrente (stessi parametri) e regione live che la annuncia.
  assert.match(source, /Anteprima impatto \(obbligatoria\)/);
  assert.match(source, /disabled=\{busy \|\| !previewCurrent \|\| consciousGate\}/);
  assert.match(source, /role="status" aria-live="polite"/);
  assert.match(source, /role="alert" aria-live="assertive"/);
  // Parametri per risoluzione: select etichettate per sopravvissuto,
  // prodotto bersaglio e decisione da annullare, checkbox etichettata
  // per la conferma consapevole dell'undo.
  assert.match(source, /<label htmlFor=\{`identity-conflict-survivor-\$\{item\.id\}`\}>/);
  assert.match(source, /<select id=\{`identity-conflict-survivor-\$\{item\.id\}`\}/);
  assert.match(source, /<label htmlFor=\{`identity-conflict-product-\$\{item\.id\}`\}>/);
  assert.match(source, /<select id=\{`identity-conflict-product-\$\{item\.id\}`\}/);
  assert.match(source, /<label htmlFor=\{`identity-conflict-decision-\$\{item\.id\}`\}>/);
  assert.match(source, /<label htmlFor=\{`identity-conflict-conscious-\$\{item\.id\}`\}>/);
  assert.match(source, /type="checkbox" checked=\{choices\.confirmConscious\}/);
  // Preview e resolve inviano gli stessi parametri scelti: il corpo è
  // costruito da identityConflictResolutionParams in entrambi i casi e
  // la conferma è vincolata alla paramsKey dell'anteprima.
  assert.match(source, /identityConflictResolutionParams/);
  assert.match(source, /body: JSON\.stringify\(\{ resolution, \.\.\.params \}\)/);
  assert.match(source, /body: JSON\.stringify\(\{ resolution, preview_token: previewState\.token, \.\.\.params \}\)/);
  assert.match(source, /previewState\.paramsKey !== JSON\.stringify\(\{ resolution, \.\.\.params \}\)/);
  // Pulsanti descritti dalle ragioni del pannello.
  assert.match(source, /aria-describedby="identity-conflicts-reasons"/);
  // Nessuna risoluzione automatica dichiarata nel testo del pannello.
  assert.match(source, /Nessuna risoluzione automatica/);
});

test("stato sync C4: blocco conflicts validato nella shape diagnostica", () => {
  const source = readFileSync(
    new URL("../src/lib/identitySync.ts", import.meta.url), "utf8");
  assert.match(source, /"conflicts"/);
  assert.equal(typeof identitySyncValid, "function");
});
