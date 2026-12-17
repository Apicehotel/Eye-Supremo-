import assert from "node:assert/strict";
import test from "node:test";
import {
  identitySyncActionAlert, identitySyncActionMessage, identitySyncActionValid,
  identitySyncDateLabel, identitySyncExportReason, identitySyncLastShadowLabel,
  identitySyncModeLabel, identitySyncPrimaryLabel, identitySyncSummaryText,
  identitySyncTone, identitySyncValid, identitySyncWarningReasons,
  type IdentitySyncStatus,
} from "../src/lib/identitySync.ts";

// Shape reale di sync_diagnostics()["central_identity_sync"] (backend C2).
const recentIso = (msAgo: number): string => new Date(Date.now() - msAgo).toISOString();
const RECENT_1H = 60 * 60 * 1000;
const status = (over: Partial<IdentitySyncStatus> = {}): IdentitySyncStatus => ({
  mode: "off",
  sync_mode_invalid: false,
  counter_setting_invalid: false,
  contract_version: "identity-sync-v1",
  device_id: "11111111-1111-4111-8111-111111111111",
  device_name: "PC primario",
  primary_confirmed: false,
  primary_locally_confirmed: false,
  central_primary_verified: false,
  central_primary_verified_at: null,
  central_primary_verified_mismatch: false,
  primary_device_id: null,
  device_mismatch_events: 0,
  device_secret_configured: true,
  device_identity_model: "owner_actor_plus_device_secret",
  acked_decisions_missing_local: 0,
  legacy_unresolved: { product_configs: 0, product_tracking: 0, product_groups: 0 },
  legacy_invalid: { product_configs: 0, product_tracking: 0, product_groups: 0 },
  legacy_unresolved_basis: { product_configs: "chiavi JSON legacy senza riga stabile",
    product_tracking: "chiavi JSON legacy senza riga stabile",
    product_groups: "gruppi legacy totali dichiarati, base diversa" },
  row_assertions_basis: "non conteggiate: sync o identità prodotti non on",
  device_mismatch_basis: "eventi non ackati di altro device; ackati esclusi",
  preparatory_until: "G1",
  note: "Off: legacy, nessuna cattura/invio. Shadow: dry-run senza " +
    "scritture centrali/outbox (solo riepiloghi diagnostici locali). " +
    "On: PC primario confermato per push; pull C3 applica i " +
    "change centrali con cursore e inbox, conflitti fail-closed; " +
    "risoluzione/merge/undo C4, asserzioni riga C6.",
  activation_blocked: false,
  row_assertions_suspended_until_c6: 0,
  economic_effect: "none",
  outbox: {
    pending: 2, pushing: 0, suspended: 1, acked: 3, acked_with_conflict: 0,
    acked_state_incoherent: 0,
    acked_state_incoherent_basis: "righe state grezze incoerenti prima del dedup per entità",
    conflict: 0, dead_letter: 0, pending_by_entity: { product: 2 },
    pushing_by_entity: {}, suspended_by_entity: { decision: 1 },
    conflict_by_entity: {}, dead_letter_by_entity: {},
    unknown_outcome_assigned: 0, assigned_unresolved: 0,
    min_assigned_shipping_counter: null, invalid_shipping_counter_events: 0,
    duplicate_shipping_counter_events: 0, barrier_root_suspended: 0,
    recoverable_conflict: 0, recoverable_cap: 0, recoverable_backoff: 0,
    tombstone_payload_missing: 0, referente_blocked: 0,
    referente_blocked_distinct_products: 0,
    referente_blocked_basis: "alias non additivo; prodotti distinti pending/suspended/pushing " +
      "o dipendenti config/tracking/relationship senza referente " +
      "ackato coerente né pending earliest-closure eleggibile; " +
      "tombstone/invalidi esclusi; " +
      "earlier permanente non contato; " +
      "actor/device/backoff e cap candidati push/shadow " +
      "(24/12 per tipo) non considerati",
    invalid_payload_events: 0,
    invalid_payload_events_basis: "eventi outbox con payload non-dict/invalido, " +
      "entity/event/device UUID non canonici lowercase o entity_uuid " +
      "incoerente col payload",
    unknown_status: 0, pending_invalid_timestamp_events: 0,
    pushing_invalid_timestamp_events: 0, suspended_invalid_timestamp_events: 0,
    oldest_pending_at: recentIso(RECENT_1H),
    oldest_pushing_at: null,
    oldest_suspended_at: recentIso(RECENT_1H),
    error_codes: { decision_suspended_until_c4: 1 },
  },
  last_push: null,
  last_shadow: null,
  pull_applied: true,
  pull: { cursor: 0, inbox: { applied: 0, duplicate: 0, skipped_own: 0, conflict: 0 },
    uuid_map_entries: 0, last_pull: null },
  conflicts: { open: 0, proposed: 0, resolved: 0, dismissed: 0, by_type: {}, last_fetch: null },
  bootstrap: {
    wizard_steps: ["inventory", "shadow_report", "primary_choice", "backup",
      "primary_load", "reconciliation"],
    last_step: null, primary_selected: false, primary_choice_automatic: false,
    backup: { verified: false, fresh: false, at: null, bytes: null, sha256: null },
    load: { status: "not_started", total_events: 0, acked: 0, pending: 0,
      blocked: 0, conflict: 0, dead_letter: 0, resumable: false,
      resume_action: "push C2 idempotente: gli eventi ackati non vengono " +
        "rispediti, i pendenti riprendono dal checkpoint" },
    proposals: { proposed: 0, applied: 0, rejected: 0, conflict: 0 },
    uuid_map_entries: 0,
    pc_role: { role: null, designated: false, import_allowed: true,
      consultation_only: false, import_authority: "administration",
      import_format: "XML FatturaPA" },
    gates: { g2_primary_load: "future_gate", g3_shadow_other_pcs: "future_gate" },
  },
  catalog: {
    mode: "name", default: "name", gate_g5_approved: false,
    active_catalog: "name-v1", shadow_compare_available: true,
  },
  ...over,
});
const onConfirmed = (over: Partial<IdentitySyncStatus> = {}) => status({
  mode: "on", primary_confirmed: true, primary_locally_confirmed: true,
  primary_device_id: "11111111-1111-4111-8111-111111111111", economic_effect: "push_pull_conflicts_c4", ...over,
});

test("sync identità: off legacy e shadow dry-run senza primario", () => {
  assert.equal(identitySyncValid(status()), true);
  assert.match(identitySyncSummaryText(status()), /Nessuna cattura o invio/);
  assert.equal(identitySyncTone(status()), "neutral");
  assert.equal(identitySyncPrimaryLabel(status()), "Non richiesto (sync spenta, legacy)");

  const shadow = status({ mode: "shadow" });
  assert.match(identitySyncSummaryText(shadow), /non scrive sul centrale/);
  assert.equal(identitySyncTone(shadow), "ok");
  assert.deepEqual(identitySyncWarningReasons(shadow), []);
  assert.equal(identitySyncPrimaryLabel(shadow), "Non richiesto per shadow dry-run");
  assert.equal(
    identitySyncPrimaryLabel(status({ mode: "shadow", primary_confirmed: true, primary_locally_confirmed: true, primary_device_id: "11111111-1111-4111-8111-111111111111", central_primary_verified: true, central_primary_verified_at: recentIso(RECENT_1H) })),
    `Verificato sul centrale il ${identitySyncDateLabel(recentIso(RECENT_1H))} (shadow comunque consentito)`);
  assert.equal(identitySyncModeLabel("shadow"), "Sync identità shadow (dry-run, nessuna scrittura)");
  assert.equal(identitySyncModeLabel("off"), "Sync identità spenta (legacy)");
  assert.match(identitySyncModeLabel("bogus"), /non dichiarata/);
  assert.match(identitySyncModeLabel(null), /non dichiarata/);
});

test("sync identità: on primario confermato solo locale vs verificato centrale", () => {
  const local = onConfirmed();
  const text = identitySyncSummaryText(local);
  assert.match(text, /Primario confermato solo localmente, non ancora verificato sul centrale/);
  assert.match(text, /Pull C3 attivo: cursore 0, inbox 0 applicati, 0 conflitti fail-closed/);
  assert.equal(identitySyncPrimaryLabel(local),
    "Confermato solo localmente, non ancora verificato sul centrale");
  assert.equal(identitySyncTone(local), "ok");
  assert.equal(identitySyncModeLabel("on"),
    "Sync identità attiva (push primario + pull C3)");

  const central = onConfirmed({ central_primary_verified: true, central_primary_verified_at: recentIso(RECENT_1H) });
  assert.match(identitySyncSummaryText(central), /Primario verificato sul centrale/);
  assert.doesNotMatch(identitySyncSummaryText(central), /solo localmente/);
  assert.equal(identitySyncPrimaryLabel(central),
    `Confermato localmente e verificato sul centrale il ${identitySyncDateLabel(recentIso(RECENT_1H))}`);
  assert.match(identitySyncSummaryText(central), /Verificato sul centrale il /);
});

test("sync identità: on senza primary_confirmed dichiara non confermato, non Pull C3", () => {
  const unconfirmed = status({ mode: "on", activation_blocked: true, economic_effect: "push_pull_conflicts_c4" });
  const text = identitySyncSummaryText(unconfirmed);
  assert.match(text, /Attivazione bloccata: conferma PC primario richiesta/);
  assert.doesNotMatch(text, /Pull C3/);
  assert.doesNotMatch(text, /solo localmente/);
  assert.equal(identitySyncPrimaryLabel(unconfirmed), "No — attivazione bloccata, conferma primario richiesta");
  assert.equal(identitySyncTone(unconfirmed), "warn");
});

test("sync identità: activation_blocked dichiarato in summary, label e tone", () => {
  // Shape reale: activation_blocked = mode on && primario non confermato.
  const blocked = status({ mode: "on", activation_blocked: true, economic_effect: "push_pull_conflicts_c4" });
  assert.match(identitySyncSummaryText(blocked),
    /Attivazione bloccata: conferma PC primario richiesta/);
  assert.doesNotMatch(identitySyncSummaryText(blocked), /Pull C3/);
  assert.equal(identitySyncPrimaryLabel(blocked),
    "No — attivazione bloccata, conferma primario richiesta");
  assert.equal(identitySyncTone(blocked), "warn");
});

test("sync identità: conteggi/shape incoerenti fail-closed", () => {
  const incoherent: Array<IdentitySyncStatus | null | undefined> = [
    null, undefined, {}, status({ mode: "bogus" }),
    status({ outbox: { pending: -1 } }),
    status({ outbox: { pending: 0, pushing: 0, suspended: 0, acked: 0,
      acked_with_conflict: 1, conflict: 0, dead_letter: 0 } }), // subset > acked
    status({ outbox: { pending: 1.5, pushing: 0, suspended: 0, acked: 0,
      acked_with_conflict: 0, conflict: 0, dead_letter: 0 } }),
    status({ acked_decisions_missing_local: -1 }),
    status({ device_mismatch_events: 0.5 }),
    status({ legacy_unresolved: { product: -2 } }),
    status({ primary_confirmed: "yes" as unknown as boolean }),
    // I due flag primario locale del backend sono sempre uguali.
    status({ primary_confirmed: true, primary_locally_confirmed: false }),
  ];
  for (const bad of incoherent) {
    assert.equal(identitySyncValid(bad), false, JSON.stringify(bad));
    assert.equal(identitySyncTone(bad), "warn");
    assert.equal(identitySyncPrimaryLabel(bad), "Non dichiarato dal backend");
  }
  assert.match(identitySyncSummaryText(null), /non dichiarato/);
  assert.match(identitySyncSummaryText(status({ outbox: { pending: -1 } })), /incoerenti/);
  // Conflitti/dead-letter/acked-con-conflitto/mismatch: warn anche se validi.
  const zero = { ...status().outbox, pending: 0, pushing: 0, suspended: 0, acked: 1,
    acked_with_conflict: 0, conflict: 0, dead_letter: 0,
    pending_by_entity: {}, pushing_by_entity: {}, suspended_by_entity: {},
    conflict_by_entity: {}, dead_letter_by_entity: {}, unknown_outcome_assigned: 0,
    assigned_unresolved: 0, min_assigned_shipping_counter: null,
    recoverable_conflict: 0, tombstone_payload_missing: 0, referente_blocked: 0,
    referente_blocked_distinct_products: 0,
    oldest_pending_at: null, oldest_suspended_at: null, error_codes: {} };
  assert.equal(identitySyncTone(onConfirmed({ outbox: { ...zero, conflict: 1, conflict_by_entity: { product: 1 }, error_codes: { base_revision_divergent: 1 } } })), "warn");
  assert.equal(identitySyncTone(onConfirmed({ outbox: { ...zero, dead_letter: 1, dead_letter_by_entity: { product: 1 }, error_codes: { base_revision_divergent: 1 } } })), "warn");
  assert.equal(identitySyncTone(onConfirmed({ outbox: { ...zero, acked_with_conflict: 1 } })), "warn");
  assert.equal(identitySyncTone(onConfirmed({ device_mismatch_events: 1 })), "warn");
  // Segreto dispositivo assente: push/shadow bloccati dal backend -> warn, non in off.
  assert.equal(identitySyncTone(status({ mode: "shadow", device_secret_configured: false })), "warn");
  assert.equal(identitySyncTone(onConfirmed({ device_secret_configured: false })), "warn");
  assert.equal(identitySyncTone(status({ device_secret_configured: false })), "neutral");
});

test("sync identità: acked mancanti in locale dichiarati in ogni modalità", () => {
  for (const s of [status({ acked_decisions_missing_local: 2 }),
                   status({ mode: "shadow", acked_decisions_missing_local: 2 }),
                   onConfirmed({ acked_decisions_missing_local: 2 }),
                   status({ mode: "on", activation_blocked: true, economic_effect: "push_pull_conflicts_c4",
                            acked_decisions_missing_local: 2 })]) {
    assert.match(identitySyncSummaryText(s),
      /2 decisioni confermate sul centrale mancano in locale/);
    assert.equal(identitySyncTone(s), "warn");
  }
  assert.doesNotMatch(identitySyncSummaryText(onConfirmed()), /mancano in locale/);
});

test("action message: push shadow dry-run e shadow bloccato", () => {
  const dry = identitySyncActionMessage("push", {
    mode: "shadow", dry_run: true, persisted: false, events: 5, events_checked: 5,
    batches: 2, batches_completed: 2, incomplete: false,
    accepted: 3, duplicate: 1, conflict: 1, conflict_opened: 1, rejected: 0,
    skipped_suspended: 2, skipped_dependency: 1, skipped_actor_mismatch: 1,
    skipped_acked_identical: 0, skipped_limit: 0,
    codes: { valid_dry_run: 3, duplicate_event: 1, base_revision_divergent: 1 },
  });
  assert.match(dry, /Controllo shadow completato con conflitti: controllati 5\/5 eventi, batch completati 2\/2, non controllati 0; 3 accettabili, 1 duplicati/);
  assert.doesNotMatch(dry, /parziale/);
  assert.match(dry, /Nessuna scrittura centrale; seq\/conflict_id shadow sono simulati e rollbackati/);
  // Shape reale shadow senza segreto: dry_run true E blocked true.
  const blockedDry = identitySyncActionMessage("push", {
    mode: "shadow", dry_run: true, persisted: false, pushed: 0, blocked: true,
    error_code: "device_secret_missing_local", events: 0, events_checked: 0,
    batches: 0, batches_completed: 0, incomplete: true, accepted: 0,
    duplicate: 0, conflict: 0, conflict_opened: 0, rejected: 0,
    skipped_suspended: 0, skipped_dependency: 0, skipped_actor_mismatch: 0,
    skipped_acked_identical: 0, skipped_limit: 0, codes: {},
  });
  assert.match(blockedDry, /Controllo shadow parziale bloccato: device_secret_missing_local\./);
  assert.match(blockedDry, /Nessuna scrittura/);
});

test("action message: push reale, incompleto, bloccato e off", () => {
  const real = identitySyncActionMessage("push", {
    mode: "on", dry_run: false, persisted: true, accepted: 4, duplicate: 1,
    conflict: 1, conflict_opened: 1, rejected: 1, dead_letter: 1,
    retry_scheduled: 2, skipped_suspended: 3, skipped_dependency: 1,
    skipped_actor_mismatch: 1, batches: 2, has_more: false, incomplete: false,
    remaining_pending: 0, dependency_repaired: 0, unknown_outcome_blocked: 0,
    skipped_limit: 0,
  });
  assert.match(real, /Push identità: 4 accettati, 1 duplicati, 1 conflitti/);
  assert.match(real, /1 dead-letter, 2 riprogrammati/);
  assert.doesNotMatch(real, /incompleto/);
  assert.match(identitySyncActionMessage("push", {
    mode: "on", dry_run: false, persisted: true, accepted: 1, duplicate: 0,
    conflict: 0, conflict_opened: 0, rejected: 0, dead_letter: 0,
    retry_scheduled: 0, skipped_suspended: 0, skipped_dependency: 0,
    skipped_actor_mismatch: 0, batches: 1, has_more: true, incomplete: true,
    remaining_pending: 7,
  }), /restano 7 in attesa \(cap, backoff, altro actor o dipendenze/);
  assert.equal(identitySyncActionMessage("push", {
    mode: "on", dry_run: false, persisted: false, pushed: 0, blocked: true,
    error_code: "primary_confirmation_required",
  }), "Push bloccato: primary_confirmation_required. Eventi conservati in outbox.");
  // Shape reale push in off: niente blocked, solo message.
  assert.match(identitySyncActionMessage("push", {
    mode: "off", pushed: 0, dry_run: false, persisted: false,
    message: "Sincronizzazione identità spenta: nessun invio.",
  }), /spenta: nessun invio/);
  // error_code non stringa/sicuro: shape incoerente, mai [object Object].
  assert.match(identitySyncActionMessage("push", {
    mode: "on", dry_run: false, persisted: false, blocked: true, error_code: {},
  }), /non confermata.*incoerente/);
});

test("action message: pull C3 on/shadow/bloccato/off e incoerenze", () => {
  const on = identitySyncActionMessage("pull", {
    mode: "on", dry_run: false, persisted: true, pulled: 5, pages: 1,
    applied: 3, duplicate: 1, skipped_own: 1, conflict: 0, would_apply: 0,
    cursor: 42, incomplete: false,
  });
  assert.match(on, /Pull identità: 3 applicati, 1 duplicati, 1 propri saltati, 0 conflitti/);
  assert.match(on, /cursore a 42/);
  assert.equal(identitySyncActionValid("pull", {
    mode: "on", dry_run: false, persisted: true, pulled: 5, pages: 1,
    applied: 3, duplicate: 1, skipped_own: 1, conflict: 0, would_apply: 0,
    cursor: 42, incomplete: false,
  }), true);
  const shadow = identitySyncActionMessage("pull", {
    mode: "shadow", dry_run: true, persisted: false, pulled: 4, pages: 1,
    applied: 0, duplicate: 1, skipped_own: 0, conflict: 1, would_apply: 2,
    incomplete: true,
  });
  assert.match(shadow, /Confronto pull \(shadow\): 4 change dal centrale, 2 sarebbero applicati, 1 conflitti/);
  assert.match(shadow, /confronto parziale/);
  assert.match(shadow, /Nessuna modifica locale/);
  assert.equal(identitySyncActionMessage("pull", {
    mode: "on", pulled: 0, applied: 0, blocked: true, persisted: false,
    error_code: "device_secret_missing_local",
  }), "Pull bloccato: device_secret_missing_local. Cursore invariato; nessun change applicato in questa pagina.");
  assert.match(identitySyncActionMessage("pull", {
    mode: "off", pulled: 0, applied: 0, dry_run: false, persisted: false,
    message: "Sincronizzazione identità spenta: nessun pull.",
  }), /spenta: nessun pull/);
  // Esiti che non sommano a pulled: shape incoerente.
  assert.equal(identitySyncActionValid("pull", {
    mode: "on", dry_run: false, persisted: true, pulled: 5, pages: 1,
    applied: 1, duplicate: 0, skipped_own: 0, conflict: 0, would_apply: 0,
    cursor: 42, incomplete: false,
  }), false);
  assert.equal(identitySyncActionAlert("pull", {
    mode: "on", dry_run: false, persisted: true, pulled: 1, pages: 1,
    applied: 0, duplicate: 0, skipped_own: 0, conflict: 1, would_apply: 0,
    cursor: 1, incomplete: false,
  }), true);
});

test("status: last_pull tipizzato e coerente", () => {
  const now = new Date().toISOString();
  const withPull = (lastPull: unknown) => status({
    pull: { cursor: 3, inbox: { applied: 1, duplicate: 0, skipped_own: 0, conflict: 0 },
            uuid_map_entries: 0, last_pull: lastPull },
  });
  const valid = {
    at: now, mode: "on", dry_run: false, blocked: false, error_code: null,
    cursor: 3, applied: 2, duplicate: 1, skipped_own: 0, conflict: 0,
    would_apply: 0, pulled: 3, pages: 1, incomplete: false,
  };
  assert.equal(identitySyncValid(withPull(valid)), true);
  // pulled incoerente con gli esiti: stato invalido.
  assert.equal(identitySyncValid(withPull({ ...valid, pulled: 99 })), false);
  // Timestamp non reale e mode ignota: invalidi.
  assert.equal(identitySyncValid(withPull({ ...valid, at: "2026-02-31T10:00:00Z" })), false);
  assert.equal(identitySyncValid(withPull({ ...valid, mode: "boh" })), false);
  // Chiave mancante o tipo sbagliato: invalidi.
  const { pages: _pages, ...missing } = valid;
  assert.equal(identitySyncValid(withPull(missing)), false);
  assert.equal(identitySyncValid(withPull({ ...valid, applied: "2" })), false);
  // Bloccato senza codice noto: invalido.
  assert.equal(identitySyncValid(withPull({ ...valid, blocked: true, error_code: null })), false);
});

test("action message: retry rimesso in coda e bloccato", () => {
  assert.equal(identitySyncActionMessage("retry", { mode: "on", requeued: 3 }),
    "Dead-letter rimesse in coda: 3. Premi Push per inviarle.");
  assert.equal(identitySyncActionMessage("retry", {
    mode: "off", requeued: 0, blocked: true, error_code: "primary_confirmation_required",
  }), "Retry dead-letter bloccato: primary_confirmation_required. Rimesse in coda: 0.");
});

test("action message: cambio modalità on/shadow/off e incoerenze", () => {
  assert.match(identitySyncActionMessage("on", {
    mode: "on", previous_mode: "off", primary_confirmed: true,
    device_id: "11111111-1111-4111-8111-111111111111",
    primary_device_id: "11111111-1111-4111-8111-111111111111",
    activation_blocked: false, snapshot_events_enqueued_or_present: 12,
    snapshot_stale_cancelled: 2, outbox: { suspended: 4 },
  }), /Sync attiva: snapshot accodato o già presente 12 eventi, 2 stale cancellati, 4 sospesi; nessun invio finché non premi Push/);
  // on senza primario confermato è shape incoerente: non confermata.
  assert.match(identitySyncActionMessage("on", {
    mode: "on", primary_confirmed: false, activation_blocked: true,
    snapshot_events_enqueued_or_present: 0, snapshot_stale_cancelled: 0,
  }), /non confermata.*incoerente/);
  assert.match(identitySyncActionMessage("shadow", {
    mode: "shadow", previous_mode: "off", primary_confirmed: false,
    activation_blocked: false,
    snapshot_events_enqueued_or_present: 0, snapshot_stale_cancelled: 0,
  }), /Shadow attivo: attivazione locale registrata; il controllo è dry-run/);
  assert.match(identitySyncActionMessage("off", {
    mode: "off", previous_mode: "shadow", primary_confirmed: false,
    activation_blocked: false,
    snapshot_events_enqueued_or_present: 0, snapshot_stale_cancelled: 0,
  }), /Sync spenta: comportamento legacy, outbox residua in pausa/);
  assert.match(identitySyncActionMessage("on", {
    mode: "shadow", primary_confirmed: false, activation_blocked: false,
    snapshot_events_enqueued_or_present: 0, snapshot_stale_cancelled: 0,
  }), /non confermata.*incoerente/);
  assert.match(identitySyncActionMessage("push", null), /non confermata/);
  assert.match(identitySyncActionMessage("bogus", {}), /non confermata/);
});

test("validator cross-field shape reale e tone problemi dichiarati", () => {
  assert.equal(identitySyncValid({ mode: "on", outbox: { pending: 0 } } as any), false);
  assert.equal(identitySyncValid(onConfirmed({ pull_applied: false })), false);
  assert.equal(identitySyncValid(onConfirmed({ activation_blocked: true })), false);
  assert.equal(identitySyncValid(onConfirmed({
    outbox: { ...onConfirmed().outbox!, pending_by_entity: { product: 999 } } })), false);
  assert.equal(identitySyncTone(onConfirmed({
    legacy_unresolved: { product_configs: 0, product_tracking: 0, product_groups: 2 } })), "warn");
  assert.equal(identitySyncTone(onConfirmed({
    last_push: { at: recentIso(RECENT_1H), ok: false, code: "gateway_unavailable" } })), "warn");
  assert.match(identitySyncActionMessage("push", {
    mode: "on", dry_run: false, persisted: true, accepted: 0, duplicate: 0,
    conflict: 1, conflict_opened: 1, rejected: 0, dead_letter: 0,
    retry_scheduled: 0, skipped_suspended: 0, skipped_dependency: 0,
    skipped_actor_mismatch: 0, batches: 1, has_more: false, incomplete: true,
    remaining_pending: 0, error_code: "gateway_unavailable",
  }), /conflitti aperti \(sottoinsieme\).*errore: gateway_unavailable/);
});

test("sync identità: verified_at shape reale e diagnostica referente/recoverable", () => {
  // Backend: verified_at null oppure timestamp, mai stringa vuota.
  assert.equal(identitySyncValid(status({
    central_primary_verified_at: "" as unknown as null })), false);
  const s = status({ outbox: { ...status().outbox, conflict: 1,
    conflict_by_entity: { product: 1 }, recoverable_conflict: 1,
    tombstone_payload_missing: 1, referente_blocked: 1, referente_blocked_distinct_products: 1,
    error_codes: { referenced_product_missing: 1, decision_suspended_until_c4: 1 } } });
  assert.equal(identitySyncValid(s), true);
  assert.match(identitySyncSummaryText(s), /conflitti recuperabili/);
  assert.match(identitySyncSummaryText(s), /tombstone senza payload/);
  assert.match(identitySyncSummaryText(s), /senza referente/);
  assert.equal(identitySyncTone(s), "warn");
  assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
    assigned_unresolved: 0, min_assigned_shipping_counter: 1 } })), false);
});

const shadowResult = (over: Record<string, unknown> = {}) => ({
  mode: "shadow", dry_run: true, persisted: false, events: 10,
  events_checked: 10, batches: 3, batches_completed: 3, incomplete: false,
  accepted: 6, duplicate: 2, conflict: 1, conflict_opened: 1, rejected: 1,
  skipped_suspended: 0, skipped_dependency: 0, skipped_actor_mismatch: 0,
  skipped_acked_identical: 0, skipped_limit: 0,
  codes: { valid_dry_run: 6, duplicate_event: 2,
    base_revision_divergent: 1, product_name_invalid: 1 },
  ...over,
});
const pushResult = (over: Record<string, unknown> = {}) => ({
  mode: "on", dry_run: false, persisted: true, accepted: 2, duplicate: 1,
  conflict: 0, conflict_opened: 0, rejected: 0, dead_letter: 0,
  retry_scheduled: 0, skipped_suspended: 0, skipped_dependency: 0,
  skipped_actor_mismatch: 0, batches: 1, has_more: false, incomplete: false,
  remaining_pending: 0, ...over,
});

test("shadow parziale: blocked/mode_changed/skipped_limit dichiarati, nessuna scrittura", () => {
  const blocked = shadowResult({ mode: "off", blocked: true, error_code: "mode_changed",
    events_checked: 4, batches_completed: 1, incomplete: true,
    accepted: 3, duplicate: 1, conflict: 0, conflict_opened: 0, rejected: 0,
    codes: { valid_dry_run: 3, duplicate_event: 1 } });
  assert.equal(identitySyncActionValid("push", blocked), true);
  assert.equal(identitySyncActionAlert("push", blocked), true);
  const blockedText = identitySyncActionMessage("push", blocked);
  assert.match(blockedText, /Controllo shadow parziale bloccato: mode_changed/);
  assert.match(blockedText, /controllati 4\/10 eventi, batch completati 1\/3, non controllati 6/);
  assert.match(blockedText, /codici parziali: valid_dry_run:3, duplicate_event:1/);
  assert.match(blockedText, /Nessuna scrittura centrale/);

  const limited = shadowResult({ events_checked: 8, incomplete: true,
    accepted: 5, duplicate: 1, conflict: 1, rejected: 1, skipped_limit: 2,
    codes: { valid_dry_run: 5, duplicate_event: 1,
      base_revision_divergent: 1, product_name_invalid: 1 } });
  assert.equal(identitySyncActionValid("push", limited), true);
  const limitedText = identitySyncActionMessage("push", limited);
  assert.match(limitedText, /Controllo shadow parziale:/);
  assert.match(limitedText, /controllati 8\/10 eventi.*non controllati 2/);
  assert.match(limitedText, /2 oltre limite batch/);
  assert.match(limitedText, /Nessuna scrittura centrale/);

  // Producer shadow emette sempre totali/incomplete/codes: senza è incoerente.
  const legacy = shadowResult();
  delete (legacy as any).events_checked;
  delete (legacy as any).batches_completed;
  delete (legacy as any).incomplete;
  assert.equal(identitySyncActionValid("push", legacy), false);
});

test("action validator fail-closed: tabella shape/mode/booleani/somme/bounds", () => {
  const invalid: Array<[string, unknown]> = [
    ["push", shadowResult({ dry_run: "true" })],
    ["push", shadowResult({ persisted: true })],
    ["push", shadowResult({ blocked: "no" })],
    ["push", shadowResult({ mode: "bogus" })],
    ["push", shadowResult({ accepted: -1 })],
    ["push", shadowResult({ accepted: 1.5 })],
    ["push", shadowResult({ codes: [] })],
    ["push", shadowResult({ codes: { valid_dry_run: 0 } })],
    // Somma esiti incoerente con eventi/controllati.
    ["push", shadowResult({ accepted: 7 })],
    ["push", shadowResult({ events_checked: 9 })],
    ["push", shadowResult({ batches_completed: 4 })],
    ["push", shadowResult({ conflict_opened: 10 })],
    ["push", shadowResult({ incomplete: true })],
    ["push", shadowResult({ skipped_limit: 2 })],
    ["push", pushResult({ has_more: true })],
    ["push", pushResult({ conflict_opened: 4 })],
    ["push", pushResult({ events: 99 })],
    ["push", pushResult({ dry_run: true })],
    ["retry", { mode: "on", requeued: -1 }],
    ["retry", { mode: "shadow", requeued: 1 }],
    ["retry", { mode: "off", requeued: 2, blocked: true, error_code: "x" }],
    ["on", { mode: "shadow", primary_confirmed: true, activation_blocked: false,
      snapshot_events_enqueued_or_present: 0, snapshot_stale_cancelled: 0 }],
    ["shadow", { mode: "shadow", primary_confirmed: false, activation_blocked: false,
      snapshot_events_enqueued_or_present: 1, snapshot_stale_cancelled: 0 }],
    ["bogus", pushResult()],
    ["push", null], ["push", []], ["push", {}],
  ];
  for (const [kind, result] of invalid) {
    assert.equal(identitySyncActionValid(kind, result), false,
      `${kind} ${JSON.stringify(result)}`);
    assert.match(identitySyncActionMessage(kind, result), /non confermata.*incoerente/);
    assert.equal(identitySyncActionAlert(kind, result), true);
  }
  assert.equal(identitySyncActionValid("push", pushResult()), true);
  // Backend: incomplete = eventi non risolti o bloccato, anche has_more=false.
  assert.equal(identitySyncActionValid("push",
    pushResult({ incomplete: true })), true);
  assert.match(identitySyncActionMessage("push", pushResult({ incomplete: true })),
    /Push incompleto: restano eventi outbox non risolti/);
  assert.equal(identitySyncActionValid("push", pushResult({
    blocked: true, incomplete: true,
    error_code: "mode_or_primary_changed" })), true);
  assert.equal(identitySyncActionValid("push", pushResult({
    blocked: true, error_code: "mode_or_primary_changed" })), false);
  assert.equal(identitySyncActionAlert("push", pushResult()), false);
});

test("validator status: buchi oldest/min/device/verified/basis/note/last_push/codici", () => {
  const future = new Date(Date.now() + 48 * 60 * 60 * 1000).toISOString();
  const invalid: IdentitySyncStatus[] = [
    status({ outbox: { ...status().outbox, oldest_pending_at: null } }),
    status({ outbox: { ...status().outbox, oldest_pending_at: future } }),
    status({ outbox: { ...status().outbox, pending: 0, pending_by_entity: {},
      referente_blocked: 0 } }), // oldest presente senza pending
    status({ outbox: { ...status().outbox, assigned_unresolved: 1,
      min_assigned_shipping_counter: 0 } }),
    status({ device_id: null }), // device_name senza id
    status({ central_primary_verified_at: recentIso(RECENT_1H) }),
    status({ legacy_unresolved_basis: { product_configs: 1 } as any }),
    status({ row_assertions_basis: { x: 1 } as any }),
    status({ device_mismatch_basis: "x".repeat(301) }),
    status({ note: "x".repeat(501) }),
    onConfirmed({ last_push: { at: recentIso(RECENT_1H), ok: true, conflict: 1 } }),
    onConfirmed({ last_push: { at: recentIso(RECENT_1H), ok: true, rejected: 1 } }),
    onConfirmed({ last_push: { at: future, ok: true } }),
    status({ outbox: { ...status().outbox,
      error_codes: { decision_suspended_until_c4: 0 } } }),
    status({ outbox: { ...status().outbox, pending_by_entity: { product: 0, alias: 2 } } }),
  ];
  for (const bad of invalid) {
    assert.equal(identitySyncValid(bad), false, JSON.stringify(bad));
  }
  // Bucket sanitizzato unknown accettato.
  assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
    error_codes: { unknown_error_code: 1 } } })), true);
});

test("validator status: nuovi campi invalid/oldest_pushing/last_shadow/referente", () => {
  const withNew = status({ mode: "shadow",
    last_shadow: { at: recentIso(RECENT_1H), ok: false, blocked: true,
      incomplete: true, dry_run: true, persisted: false, mode: "shadow",
      error_code: "mode_changed", events: 10, events_checked: 4,
      batches: 3, batches_completed: 1, accepted: 3, duplicate: 1,
      conflict: 0, conflict_opened: 0, rejected: 0, skipped_limit: 6, skipped_suspended: 0, skipped_dependency: 0, skipped_actor_mismatch: 0, skipped_acked_identical: 0,
      codes: { valid_dry_run: 3, duplicate_event: 1 } },
    outbox: { ...status().outbox, pushing: 1, pushing_by_entity: { product: 1 },
      oldest_pushing_at: recentIso(RECENT_1H), invalid_payload_events: 1,
      referente_blocked: 1, referente_blocked_distinct_products: 1 } });
  assert.equal(identitySyncValid(withNew), true);
  assert.match(identitySyncSummaryText(withNew), /Eventi con payload\/UUID invalido: 1/);
  assert.match(identitySyncSummaryText(withNew), /controllati 4\/10 eventi, batch 1\/3/);
  assert.match(identitySyncSummaryText(withNew), /Base referente:/);
  assert.equal(identitySyncTone(withNew), "warn");

  const invalidNew: IdentitySyncStatus[] = [
    status({ outbox: { ...status().outbox, invalid_payload_events: 99 } }),
    // Duplicato top-level non è shape reale: chiave extra sconosciuta.
    { ...status(), invalid_payload_events: 1 } as unknown as IdentitySyncStatus,
    status({ outbox: { ...status().outbox, pushing: 1,
      pushing_by_entity: { product: 1 }, oldest_pushing_at: null } }),
    status({ outbox: { ...status().outbox, oldest_pushing_at: recentIso(RECENT_1H) } }),
    status({ outbox: { ...status().outbox,
      referente_blocked_distinct_products: 1 } }), // != referente_blocked=0
    status({ outbox: { ...status().outbox,
      referente_blocked_basis: 42 as any } }),
    status({ last_shadow: { dry_run: false } }),
    status({ last_shadow: { persisted: true } }),
    status({ last_shadow: { events: 2, events_checked: 3 } }),
    status({ last_shadow: { batches: 1, batches_completed: 2 } }),
    status({ last_shadow: { codes: { codice_sconosciuto_xyz: 1 } } }),
    status({ last_shadow: "ieri" as any }),
  ];
  for (const bad of invalidNew) {
    assert.equal(identitySyncValid(bad), false, JSON.stringify(bad));
  }
  // last_shadow null è shape reale (mai rilevato); assente no.
  assert.equal(identitySyncValid(status({ last_shadow: null })), true);
  const { last_shadow: _omitted, ...withoutShadow } = status();
  assert.equal(identitySyncValid(withoutShadow as IdentitySyncStatus), false);
});

test("tone: sospesi attesi C4/C6 e pending off non warn perpetuo; pushing vecchio warn", () => {
  const old = new Date(Date.now() - 7 * 24 * 60 * 60 * 1000).toISOString();
  const expectedCodes = ["decision_suspended_until_c4", "merge_suspended_until_c4",
    "decision_effect_suspended_until_c4", "row_assertion_suspended_until_c6",
    "alias_terminal_resurrection_suspended_until_c4",
    "product_unarchive_suspended_until_c4", "product_unmerge_suspended_until_c4",
    "relationship_terminal_resurrection_suspended_until_c4",
    "product_unmerge", "product_unarchive", "alias_terminal_resurrection",
    "relationship_terminal_resurrection"];
  for (const code of expectedCodes) {
    const s = onConfirmed({ outbox: { ...onConfirmed().outbox, pending: 0,
      pending_by_entity: {}, oldest_pending_at: null, suspended: 1,
      suspended_by_entity: { decision: 1 }, oldest_suspended_at: old,
      error_codes: { [code]: 1 } } });
    assert.equal(identitySyncValid(s), true, code);
    assert.equal(identitySyncTone(s), "ok", code);
    assert.deepEqual(identitySyncWarningReasons(s), [], code);
  }
  // Pending vecchio in off: pausa legacy, non stale warn.
  const offOld = status({ outbox: { ...status().outbox, oldest_pending_at: old,
    oldest_suspended_at: old } });
  assert.equal(identitySyncTone(offOld), "neutral");
  // Pending vecchio in shadow/on: warn con motivo esplicito e data localizzata.
  const shadowOld = status({ mode: "shadow",
    outbox: { ...status().outbox, oldest_pending_at: old } });
  assert.equal(identitySyncTone(shadowOld), "warn");
  assert.match(identitySyncSummaryText(shadowOld), /Da verificare: in attesa più vecchio del/);
  assert.doesNotMatch(identitySyncSummaryText(shadowOld), /T\d{2}:\d{2}/);
  // Pushing vecchio (>1h): warn; pushing recente: ok.
  const pushingOld = onConfirmed({ outbox: { ...onConfirmed().outbox, pending: 0,
    pending_by_entity: {}, oldest_pending_at: null, suspended: 0,
    suspended_by_entity: {}, oldest_suspended_at: null, error_codes: {},
    pushing: 1, pushing_by_entity: { product: 1 }, oldest_pushing_at: old } });
  assert.equal(identitySyncTone(pushingOld), "warn");
  assert.match(identitySyncSummaryText(pushingOld), /invio in corso dal/);
  const pushingFresh = onConfirmed({ outbox: { ...pushingOld.outbox,
    oldest_pushing_at: new Date(Date.now() - 5 * 60 * 1000).toISOString() } });
  assert.equal(identitySyncTone(pushingFresh), "ok");
  // Sospeso non atteso: warn esplicito.
  const unexpected = onConfirmed({ outbox: { ...onConfirmed().outbox, pending: 0,
    pending_by_entity: {}, oldest_pending_at: null,
    error_codes: { invalid_payload_local: 1 } } });
  assert.equal(identitySyncTone(unexpected), "warn");
  assert.match(identitySyncSummaryText(unexpected), /sospesi non attesi C4\/C6/);
});

test("shape reali invalid/unknown/codici/shadow mode_changed", () => {
  const base = status();
  const unknown = status({ outbox: { ...base.outbox, pending: 3,
    pending_by_entity: { product: 2, unknown: 1 }, unknown_status: 2,
    invalid_payload_events: 3, suspended: 1,
    error_codes: { unknown: 1 } } });
  assert.equal(identitySyncValid(unknown), true);
  assert.equal(identitySyncTone(unknown), "warn");
  assert.match(identitySyncWarningReasons(unknown).join(";"), /stato sconosciuto/);
  const changed = { mode: "off", dry_run: true, persisted: false, blocked: true,
    error_code: "mode_changed", events: 2, events_checked: 1, batches: 2,
    batches_completed: 1, accepted: 1, duplicate: 0, conflict: 0,
    conflict_opened: 0, rejected: 0, skipped_limit: 0, incomplete: true,
    skipped_suspended: 0, skipped_dependency: 0, skipped_actor_mismatch: 0,
    skipped_acked_identical: 0, codes: { accepted: 1 } };
  assert.equal(identitySyncActionValid("push", changed), true);
  assert.match(identitySyncActionMessage("push", changed), /shadow parziale bloccato: mode_changed/);
});

test("C2 bloccanti: sync_mode_invalid e mismatch verified obbligatori/UI", () => {
  const invalidMode = status({ sync_mode_invalid: true });
  assert.equal(identitySyncValid(invalidMode), true);
  assert.equal(identitySyncTone(invalidMode), "warn");
  assert.match(identitySyncSummaryText(invalidMode),
    /Configurazione modalità sync invalida: modalità effettiva dichiarata off/);
  assert.match(identitySyncWarningReasons(invalidMode).join(";"),
    /configurazione modalità sync invalida/);
  // Mismatch vero per evidenza verified incoerente di qualsiasi device:
  // valido anche senza primario confermato, ma warn e dichiarato.
  const mismatch = status({ central_primary_verified_mismatch: true });
  assert.equal(identitySyncValid(mismatch), true);
  assert.equal(identitySyncTone(mismatch), "warn");
  assert.match(identitySyncPrimaryLabel(mismatch),
    /evidenza verified centrale incoerente/);
  assert.match(identitySyncSummaryText(mismatch),
    /Evidenza verified centrale incoerente/);
  const mismatchOn = onConfirmed({ central_primary_verified_mismatch: true });
  assert.equal(identitySyncValid(mismatchOn), true);
  assert.match(identitySyncPrimaryLabel(mismatchOn),
    /solo localmente.*evidenza verified centrale incoerente/);
  const missing = (key: string) => {
    const copy: Record<string, unknown> = { ...status() };
    delete copy[key];
    return copy as unknown as IdentitySyncStatus;
  };
  for (const bad of [
    missing("sync_mode_invalid"),
    missing("central_primary_verified_mismatch"),
    status({ sync_mode_invalid: "yes" as unknown as boolean }),
    status({ central_primary_verified_mismatch: 1 as unknown as boolean }),
    // Mismatch incompatibile con verified/verified_at coerenti.
    onConfirmed({ central_primary_verified: true,
      central_primary_verified_at: recentIso(RECENT_1H),
      central_primary_verified_mismatch: true }),
    status({ central_primary_verified_mismatch: true,
      central_primary_verified_at: recentIso(RECENT_1H) }),
    // Chiavi extra sconosciute top-level/outbox/last_push.
    { ...status(), campo_sconosciuto: 1 } as unknown as IdentitySyncStatus,
    status({ outbox: { ...status().outbox, campo_sconosciuto: 1 } as any }),
    onConfirmed({ last_push: { at: recentIso(RECENT_1H), ok: true,
      campo_sconosciuto: 1 } as any }),
    onConfirmed({ last_push: { at: recentIso(RECENT_1H), ok: true,
      conflict_opened: 1 } }),
  ]) {
    assert.equal(identitySyncValid(bad), false, JSON.stringify(bad));
    assert.equal(identitySyncTone(bad), "warn");
  }
});

test("C2 bloccanti: shipping duplicate/invalid, barrier, recoverable cap/backoff", () => {
  const withOutbox = (over: Record<string, unknown>) =>
    status({ outbox: { ...status().outbox, ...over } });
  const dup = withOutbox({ duplicate_shipping_counter_events: 2 });
  assert.equal(identitySyncValid(dup), true);
  assert.equal(identitySyncTone(dup), "warn");
  assert.match(identitySyncSummaryText(dup), /Counter di spedizione duplicati: 2 eventi/);
  const barrier = withOutbox({ barrier_root_suspended: 1 });
  assert.equal(identitySyncValid(barrier), true);
  assert.match(identitySyncSummaryText(barrier), /Radici barriera sospese: 1/);
  const recoverable = withOutbox({ conflict: 2,
    conflict_by_entity: { product: 2 }, recoverable_conflict: 2,
    recoverable_cap: 1, recoverable_backoff: 2,
    error_codes: { referenced_product_missing: 2,
      decision_suspended_until_c4: 1 } });
  assert.equal(identitySyncValid(recoverable), true);
  assert.match(identitySyncSummaryText(recoverable),
    /Conflitti recuperabili: 2 \(cap tentativi 1, in backoff 2\)/);
  assert.match(identitySyncWarningReasons(recoverable).join(";"),
    /cap tentativi.*in backoff/);
  const invalidShipping = withOutbox({ invalid_payload_events: 1,
    invalid_shipping_counter_events: 1 });
  assert.equal(identitySyncValid(invalidShipping), true);
  assert.match(identitySyncSummaryText(invalidShipping),
    /Counter di spedizione invalidi: 1 eventi/);
  for (const bad of [
    withOutbox({ duplicate_shipping_counter_events: 1 }), // gruppo minimo 2
    withOutbox({ duplicate_shipping_counter_events: 4 }), // > pending+pushing+suspended
    withOutbox({ duplicate_shipping_counter_events: -2 }),
    withOutbox({ invalid_shipping_counter_events: 1 }), // > invalid_payload=0
    withOutbox({ invalid_payload_events: 99,
      invalid_shipping_counter_events: 99 }), // > non-ackati e totale
    withOutbox({ barrier_root_suspended: 2 }), // > suspended=1
    withOutbox({ recoverable_cap: 1 }), // > recoverable_conflict=0
    withOutbox({ recoverable_backoff: 1 }),
    withOutbox({ conflict: 1, conflict_by_entity: { product: 1 },
      recoverable_conflict: 1, recoverable_cap: 2,
      error_codes: { referenced_product_missing: 1,
        decision_suspended_until_c4: 1 } }),
  ]) {
    assert.equal(identitySyncValid(bad), false, JSON.stringify(bad.outbox));
  }
  const missingOutbox = (key: string) => {
    const outbox: Record<string, unknown> = { ...status().outbox };
    delete outbox[key];
    return status({ outbox: outbox as IdentitySyncStatus["outbox"] });
  };
  for (const key of ["duplicate_shipping_counter_events",
      "barrier_root_suspended", "recoverable_cap", "recoverable_backoff"]) {
    assert.equal(identitySyncValid(missingOutbox(key)), false, key);
  }
});

test("C2 bloccanti: referente pending/suspended/pushing e dipendenti", () => {
  // Referente può superare pending: conta anche suspended/pushing.
  const s = status({ mode: "shadow", outbox: { ...status().outbox,
    pending: 0, pending_by_entity: {}, oldest_pending_at: null,
    pushing: 1, pushing_by_entity: { relationship: 1 },
    oldest_pushing_at: recentIso(RECENT_1H),
    referente_blocked: 2, referente_blocked_distinct_products: 2 } });
  assert.equal(identitySyncValid(s), true);
  assert.match(identitySyncSummaryText(s),
    /2 prodotti distinti senza referente \(pending\/suspended\/pushing provisional\/legacy o dipendenti config\/tracking\/relationship; actor\/device\/backoff non considerati\)/);
  assert.match(identitySyncSummaryText(s),
    /Base referente: alias non additivo; prodotti distinti pending\/suspended\/pushing/);
  assert.match(identitySyncWarningReasons(s).join(";"),
    /prodotti distinti senza referente \(pending\/suspended\/pushing/);
  assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
    referente_blocked: 4, referente_blocked_distinct_products: 4 } })), false);
});

const lastShadow = (over: Record<string, unknown> = {}) => ({
  at: recentIso(RECENT_1H), ok: true, blocked: false, incomplete: false,
  mode: "shadow", dry_run: true, persisted: false, error_code: null,
  events: 5, events_checked: 5, batches: 2, batches_completed: 2,
  accepted: 3, duplicate: 1, conflict: 1, conflict_opened: 1, rejected: 0,
  skipped_limit: 0, skipped_suspended: 1, skipped_dependency: 0,
  skipped_actor_mismatch: 0, skipped_acked_identical: 0,
  codes: { valid_dry_run: 3, duplicate_event: 1, base_revision_divergent: 1 },
  ...over,
});

test("C2 bloccanti: last_shadow strict e completato con conflitti non parziale", () => {
  const conflict = status({ mode: "shadow",
    last_shadow: lastShadow({ ok: false }) as any });
  assert.equal(identitySyncValid(conflict), true);
  assert.equal(identitySyncLastShadowLabel(conflict.last_shadow),
    "completato con conflitti");
  assert.equal(identitySyncTone(conflict), "warn");
  const text = identitySyncSummaryText(conflict);
  assert.match(text, /Ultimo controllo shadow del .*completato con conflitti, controllati 5\/5 eventi, batch 2\/2; 3 accettabili, 1 duplicati, 1 conflitti, 1 conflitti aperti \(sottoinsieme\), 0 rifiutati; saltati: limite 0, sospesi 1/);
  assert.doesNotMatch(text, /parziale\/incompleto/);
  assert.match(identitySyncWarningReasons(conflict).join(";"),
    /ultimo controllo shadow completato con conflitti/);
  const clean = status({ mode: "shadow", last_shadow: lastShadow({
    conflict: 0, conflict_opened: 0, accepted: 4,
    codes: { valid_dry_run: 4, duplicate_event: 1 } }) as any });
  assert.equal(identitySyncValid(clean), true);
  assert.equal(identitySyncLastShadowLabel(clean.last_shadow), "completato");
  assert.equal(identitySyncValid(status({ mode: "shadow", last_shadow: lastShadow({
    ok: false, accepted: 0, duplicate: 5, conflict: 0, conflict_opened: 1,
    codes: { duplicate_event: 5 } }) as any })), true);
  const blocked = status({ mode: "shadow", last_shadow: lastShadow({
    ok: false, blocked: true, incomplete: true, error_code: "mode_changed",
    events_checked: 4, batches_completed: 1, accepted: 3, conflict: 0,
    conflict_opened: 0, skipped_limit: 1,
    codes: { valid_dry_run: 3, duplicate_event: 1 } }) as any });
  assert.equal(identitySyncValid(blocked), true);
  assert.match(identitySyncSummaryText(blocked), /bloccato \(mode_changed\)/);
  for (const badShadow of [
    lastShadow({ ok: false, blocked: true, incomplete: true }), // no error_code
    lastShadow({ ok: false, blocked: true, error_code: "mode_changed" }), // incomplete false
    lastShadow({ ok: false, events_checked: 4 }), // outcomes != checked
    lastShadow({ ok: false, skipped_limit: 1 }), // checked+limit > events
    lastShadow({ ok: false, batches: 0, batches_completed: 0 }),
    lastShadow({ ok: false, error_code: "gateway_unavailable" }),
    lastShadow({ ok: false, conflict_opened: 6 }), // > outcomes
    lastShadow({ ok: false, incomplete: true }), // incomplete non derivato
    lastShadow({ ok: true }), // ok con conflitti aperti
    lastShadow({ ok: false, codes: { valid_dry_run: 4 } }), // codes != outcomes
    lastShadow({ ok: false, campo_sconosciuto: 1 }),
    lastShadow({ ok: false, dry_run: false }),
    lastShadow({ ok: false, persisted: true }),
  ]) {
    assert.equal(identitySyncValid(status({
      last_shadow: badShadow as any })), false, JSON.stringify(badShadow));
  }
});

test("C2 bloccanti: export stale/invalid bloccato, diagnostica azione extra", () => {
  assert.equal(identitySyncExportReason(status(), false), "");
  assert.match(identitySyncExportReason(status(), true),
    /Export bloccato: stato sync potenzialmente stale/);
  assert.match(identitySyncExportReason(null, false),
    /Export bloccato: stato sync non dichiarato o incoerente/);
  assert.match(identitySyncExportReason(status({ sync_mode_invalid: true }), false), /^$/);
  // Diagnostica incorporata reale + campi azione noti: nessuna nota incoerente.
  const embedded = { ...onConfirmed(), ...pushResult() };
  assert.equal(identitySyncActionValid("push", embedded), true);
  assert.doesNotMatch(identitySyncActionMessage("push", embedded),
    /Diagnostica incorporata incoerente/);
  // Extra sconosciuto in risposta azione: fail-closed.
  assert.equal(identitySyncActionValid("push",
    { ...embedded, campo_sconosciuto: 1 }), false);
  // Diagnostica incorporata incoerente dichiarata, azione già registrata.
  const staleEmbedded = { ...embedded,
    outbox: { ...embedded.outbox, referente_blocked: 99,
      referente_blocked_distinct_products: 99 } };
  assert.match(identitySyncActionMessage("push", staleEmbedded),
    /Diagnostica incorporata incoerente da verificare \(azione già registrata\)/);
  // Shadow azione completato con conflitti: alert, mai parziale.
  const shadowConflict = shadowResult();
  assert.equal(identitySyncActionAlert("push", shadowConflict), true);
  assert.match(identitySyncActionMessage("push", shadowConflict),
    /Controllo shadow completato con conflitti e rifiuti:/);
});

test("C2 verifica a370a6e: skipped snapshot, device mismatch, action matrix", () => {
  const postPush = status({ mode: "shadow", last_shadow: lastShadow({
    ok: true, events: 1, events_checked: 1, batches: 1, batches_completed: 1,
    accepted: 1, duplicate: 0, conflict: 0, conflict_opened: 0,
    skipped_suspended: 3, skipped_acked_identical: 7,
    codes: { valid_dry_run: 1 } }) as any });
  assert.equal(identitySyncValid(postPush), true);
  assert.equal(identitySyncValid(status({ device_mismatch_events: 99 })), false);
  assert.equal(identitySyncActionValid("push", {
    ...pushResult(), batches: 0 }), false);
  assert.equal(identitySyncActionValid("push", {
    mode: "off", dry_run: false, persisted: false, pushed: 0,
    error_code: "gateway_unavailable" }), false);
  assert.equal(identitySyncActionValid("retry", {
    mode: "on", requeued: 1, previous_mode: "shadow" }), false);
});

test("C2 verifica c9b38b7: relationship/primario/oldest/assigned/mode_changed/device", () => {
  const rel = status({ outbox: { ...status().outbox, pending: 1,
    pending_by_entity: { relationship: 1 }, pushing: 0, suspended: 0,
    suspended_by_entity: {}, oldest_suspended_at: null,
    referente_blocked: 2, referente_blocked_distinct_products: 2,
    error_codes: {} } });
  assert.equal(identitySyncValid(rel), true);
  assert.equal(identitySyncValid(status({ outbox: { ...rel.outbox,
    referente_blocked: 3, referente_blocked_distinct_products: 3 } })), false);
  const unconfirmedSame = status({ mode: "on", activation_blocked: true,
    primary_device_id: "11111111-1111-4111-8111-111111111111",
    economic_effect: "push_pull_conflicts_c4" });
  assert.equal(identitySyncValid(unconfirmedSame), true);
  assert.equal(identitySyncTone(unconfirmedSame), "warn");
  const invalidTs = status({ outbox: { ...status().outbox,
    oldest_pending_at: null, pending_invalid_timestamp_events: 2 } });
  assert.equal(identitySyncValid(invalidTs), true);
  assert.match(identitySyncWarningReasons(invalidTs).join(";"), /timestamp oldest invalido/);
  assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
    assigned_unresolved: 1, min_assigned_shipping_counter: null } })), false);
  assert.equal(identitySyncValid(status({
    device_id: "11111111-1111-7111-8111-111111111111" })), false);
  assert.equal(identitySyncActionValid("push", {
    mode: "shadow", dry_run: true, persisted: false, blocked: true,
    error_code: "mode_changed" }), false);
  assert.equal(identitySyncActionValid("push", {
    ...pushResult(), device_id: "11111111-1111-7111-8111-111111111111" }), false);
  assert.equal(identitySyncActionValid("push", {
    ...pushResult(), codes: { accepted: 99 } }), false);
});

test("C2 verifica 8de7ab3: mode_changed verso off/shadow/on, mai retry", () => {
  const changed = (mode: string) => shadowResult({ mode, blocked: true,
    error_code: "mode_changed", events_checked: 4, batches_completed: 1,
    incomplete: true, accepted: 3, duplicate: 1, conflict: 0,
    conflict_opened: 0, rejected: 0, skipped_limit: 6,
    codes: { valid_dry_run: 3, duplicate_event: 1 } });
  // Shape reali: push shadow interrotto, destinazione off/shadow/on
  // (mode corrente producer dopo il cambio concorrente).
  for (const mode of ["off", "shadow", "on"]) {
    assert.equal(identitySyncActionValid("push", changed(mode)), true, mode);
    assert.match(identitySyncActionMessage("push", changed(mode)),
      /shadow parziale bloccato: mode_changed/);
  }
  // Impossibili: altri kind, mode_changed come reason, dry/persisted falsi.
  assert.equal(identitySyncActionValid("push",
    { ...changed("on"), dry_run: false }), false);
  assert.equal(identitySyncActionValid("push",
    { ...changed("on"), persisted: true }), false);
  for (const kind of ["retry", "on", "shadow", "off"]) {
    assert.equal(identitySyncActionValid(kind, changed("off")), false, kind);
    assert.equal(identitySyncActionValid(kind,
      { mode: "off", requeued: 0, blocked: true, error_code: "mode_changed" }),
      false, kind);
  }
  assert.equal(identitySyncActionValid("push",
    { ...changed("off"), error_code: undefined, reason: "mode_changed" }), false);
  assert.equal(identitySyncActionValid("retry",
    { mode: "off", requeued: 0, blocked: true, reason: "mode_changed" }), false);
  // Retry backend: bloccato solo primary_confirmation_required, successo
  // solo on (primario confermato se dichiarato).
  for (const mode of ["off", "shadow"]) {
    assert.equal(identitySyncActionValid("retry", { mode, requeued: 0,
      blocked: true, error_code: "primary_confirmation_required" }), true, mode);
  }
  assert.equal(identitySyncActionValid("retry", { mode: "on", requeued: 0,
    blocked: true, error_code: "primary_confirmation_required",
    primary_confirmed: false }), true);
  assert.equal(identitySyncActionValid("retry", { mode: "on", requeued: 0,
    blocked: true, error_code: "primary_confirmation_required",
    primary_confirmed: true,
    device_id: "11111111-1111-4111-8111-111111111111",
    primary_device_id: "11111111-1111-4111-8111-111111111111" }), false);
  assert.equal(identitySyncActionValid("retry", { mode: "off", requeued: 0,
    blocked: true, error_code: "gateway_unavailable" }), false);
  assert.equal(identitySyncActionValid("retry",
    { mode: "on", requeued: 2, primary_confirmed: true,
      device_id: "11111111-1111-4111-8111-111111111111",
      primary_device_id: "11111111-1111-4111-8111-111111111111" }), true);
  assert.equal(identitySyncActionValid("retry",
    { mode: "on", requeued: 2, primary_confirmed: false }), false);
});

test("C2 residui: diagnostica reale referente/assigned/min/last_shadow accettata", () => {
  // Relationship: 1 evento pending, bound 2 prodotti distinti referente.
  const rel = status({ outbox: { ...status().outbox, pending: 1,
    pending_by_entity: { relationship: 1 }, suspended: 0,
    suspended_by_entity: {}, oldest_suspended_at: null, error_codes: {},
    referente_blocked: 2, referente_blocked_distinct_products: 2,
    assigned_unresolved: 1, unknown_outcome_assigned: 1,
    min_assigned_shipping_counter: 7 },
    last_shadow: lastShadow({ ok: false }) as any });
  assert.equal(identitySyncValid(rel), true);
  assert.equal(identitySyncValid(status({ outbox: { ...rel.outbox,
    assigned_unresolved: 0, unknown_outcome_assigned: 0,
    min_assigned_shipping_counter: null } })), true);
  // Primario stesso device ma non confermato: shape reale, warn dichiarato.
  const unconfirmed = status({ mode: "on", activation_blocked: true,
    primary_device_id: "11111111-1111-4111-8111-111111111111",
    economic_effect: "push_pull_conflicts_c4" });
  assert.equal(identitySyncValid(unconfirmed), true);
  assert.equal(identitySyncTone(unconfirmed), "warn");
});

test("C2 verifica 8de7ab3: mode_or_primary_changed shape reali A/B", () => {
  for (const mode of ["off", "shadow", "on"]) {
    // A pre-summary: nessun conteggio core, pushed 0.
    const pre = { mode, dry_run: false, persisted: false, pushed: 0,
      blocked: true, error_code: "mode_or_primary_changed" };
    assert.equal(identitySyncActionValid("push", pre), true, `A ${mode}`);
    assert.match(identitySyncActionMessage("push", pre),
      /Push bloccato: mode_or_primary_changed/);
    assert.doesNotMatch(identitySyncActionMessage("push", pre),
      /Sync spenta|Nessuna scrittura centrale/);
    // B summary persistito: diagnostica sovrascrive mode corrente.
    const summary = pushResult({ mode, blocked: true, incomplete: true,
      error_code: "mode_or_primary_changed" });
    assert.equal(identitySyncActionValid("push", summary), true, `B ${mode}`);
    assert.match(identitySyncActionMessage("push", summary),
      /Push interrotto\/bloccato: mode_or_primary_changed/);
    assert.doesNotMatch(identitySyncActionMessage("push", summary),
      /Sync spenta|Nessuna scrittura centrale/);
  }
  // Negativi producer-impossibili.
  assert.equal(identitySyncActionValid("push", { mode: "off",
    dry_run: false, persisted: false, pushed: 1, blocked: true,
    error_code: "mode_or_primary_changed" }), false);
  assert.equal(identitySyncActionValid("push", { mode: "shadow",
    dry_run: false, persisted: false, pushed: 0, blocked: true,
    error_code: "mode_or_primary_changed", accepted: 1 }), false);
  assert.equal(identitySyncActionValid("push", pushResult({ mode: "off",
    blocked: true, incomplete: false,
    error_code: "mode_or_primary_changed" })), false);
  assert.equal(identitySyncActionValid("push", pushResult({ mode: "shadow",
    blocked: true, incomplete: true, has_more: true,
    error_code: "mode_or_primary_changed" })), false);
  assert.equal(identitySyncActionValid("push", pushResult({ mode: "shadow",
    blocked: true, incomplete: true, codes: { accepted: 2 },
    error_code: "mode_or_primary_changed" })), false);
  // Codici inventati con suffisso/pattern noto non sono noti; reali sì.
  for (const code of ["banana_invalid", "db_unique:banana",
      "db_constraint:banana", "db_constraint:99999", "gateway_http_599"]) {
    const st = status({ outbox: { ...status().outbox,
      error_codes: { [code]: 1 } } });
    // Producer sanitizza a unknown: codice inventato = shape incoerente.
    assert.equal(identitySyncValid(st), false, code);
  }
  for (const code of ["product_name_invalid",
      "decision_source_key_not_hashed", "base_revision_divergent",
      "db_unique_conflict", "db_constraint:23514", "db_constraint:22001",
      "gateway_http_503", "gateway_http_404", "gateway_http_409"]) {
    const st = status({ outbox: { ...status().outbox,
      error_codes: { [code]: 1 } } });
    assert.equal(identitySyncValid(st), true, code);
    assert.doesNotMatch(identitySyncWarningReasons(st).join(";"),
      /fuori vocabolario/, code);
  }
  // last_push futuro +12h invalido (skew producer 5 minuti), +2m ok.
  const plus12h = new Date(Date.now() + 12 * 60 * 60 * 1000).toISOString();
  const plus2m = new Date(Date.now() + 2 * 60 * 1000).toISOString();
  assert.equal(identitySyncValid(onConfirmed({
    last_push: { at: plus12h, ok: true, accepted: 1, duplicate: 0, conflict: 0, rejected: 0, conflict_opened: 0 } })), false);
  assert.equal(identitySyncValid(onConfirmed({
    last_push: { at: plus2m, ok: true, accepted: 1, duplicate: 0, conflict: 0, rejected: 0, conflict_opened: 0 } })), true);
});

test("C2 verifica bc80c84: codici esatti e mode_or_primary_changed bloccato", () => {
  assert.equal(identitySyncActionValid("push", pushResult({
    blocked: false, incomplete: true,
    error_code: "mode_or_primary_changed" })), false);
  const invented = status({ outbox: { ...status().outbox,
    error_codes: { product_banana_invalid: 1 } } });
  assert.equal(identitySyncValid(invented), false);
});

test("validator status: acked_state_incoherent e codici template/forbidden", () => {
  const incoherent = status({ outbox: { ...status().outbox,
    acked_state_incoherent: 2 } });
  assert.equal(identitySyncValid(incoherent), true);
  assert.equal(identitySyncTone(incoherent), "warn");
  assert.match(identitySyncSummaryText(incoherent),
    /2 righe state ackate incoerenti/);
  const { acked_state_incoherent: _omitted, ...withoutMetric } =
    status().outbox;
  assert.equal(identitySyncValid(status({
    outbox: withoutMetric as IdentitySyncStatus["outbox"] })), false);
  assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
    acked_state_incoherent: -1 } })), false);
  // Codici template gateway noti; backend diagnostica normalizza
  // forbidden_field:<campo> nel bucket forbidden_field.
  for (const code of ["dependency_missing_central",
      "product_category_invalid", "product_subcategory_invalid",
      "product_brand_invalid", "product_flavor_invalid",
      "decision_product_uuid_invalid",
      "decision_related_product_uuid_invalid",
      "decision_alias_uuid_invalid", "decision_undo_of_uuid_invalid",
      "forbidden_field"]) {
    assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
      error_codes: { [code]: 1 } } })), true, code);
  }
});

test("C2 verifica 8599822: basis bounded e conflict_opened sottoinsieme", () => {
  for (const basis of ["righe\u200bstate", "righe\u0085state",
                       "righe\ud800state"]) {
    assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
      acked_state_incoherent_basis: basis } })), false, basis);
  }
  const shadow = lastShadow({ ok: false });
  assert.equal(identitySyncLastShadowLabel(shadow as never),
    "completato con conflitti");
  const text = identitySyncSummaryText(status({ mode: "shadow",
    last_shadow: shadow as never }));
  assert.match(text, /conflitti aperti \(sottoinsieme\)/);
});

test("bucket forbidden e template insieme incoerenti", () => {
  assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
    suspended: 2, suspended_by_entity: { alias: 2 },
    error_codes: { forbidden_field: 1, "forbidden_field:pin": 1 },
  } })), false);
});

test("sync identità: ghost mode/row/code/timestamp respinti", () => {
  assert.equal(identitySyncValid(status({ sync_mode_invalid: true, mode: "on",
    primary_confirmed: true, primary_locally_confirmed: true,
    primary_device_id: "11111111-1111-4111-8111-111111111111",
    economic_effect: "push_pull_conflicts_c4" })), false);
  assert.equal(identitySyncValid(status({
    row_assertions_suspended_until_c6: 5 })), false);
  assert.equal(identitySyncValid(status({ last_push: {
    at: recentIso(RECENT_1H), ok: false, code: "banana_invalid" } })), false);
  assert.equal(identitySyncValid(status({ central_primary_verified: true,
    central_primary_verified_at: "1999-01-01T00:00" })), false);
  assert.equal(identitySyncActionValid("retry", { mode: "off", requeued: 0,
    blocked: true, error_code: "primary_confirmation_required",
    accepted: 999 }), false);
});


test("C2 verifica14: codici template, date reali e azioni parziali", () => {
  for (const code of ["product_content_unit_invalid", "product_sale_unit_invalid",
      "product_base_unit_invalid", "decision_summary_product_uuid_mismatch",
      "decision_summary_related_product_uuid_mismatch",
      "decision_summary_alias_uuid_mismatch", "events_conflict", "push_applied"]) {
    assert.equal(identitySyncValid(status({ outbox: { ...status().outbox,
      error_codes: { [code]: 1 } } })), true, code);
  }
  for (const at of ["2026-02-31T10:00:00Z", "2025-02-29T10:00:00Z",
      "2026-12-15T24:00:00Z", "2026-12-15T10:00:00+15:00",
      "2026-12-15T10:00:00+14:01"]) {
    assert.equal(identitySyncDateLabel(at), null, at);
    assert.equal(identitySyncValid(status({ last_push: {
      at, ok: false, code: "gateway_unavailable" } })), false, at);
  }
  assert.notEqual(identitySyncDateLabel("2024-02-29T10:00:00+14:00"), null);
  assert.equal(identitySyncActionValid("push", {
    mode: "off", dry_run: false, persisted: false, blocked: true,
    error_code: "primary_confirmation_required", note: "extra parziale",
  }), false);
});
