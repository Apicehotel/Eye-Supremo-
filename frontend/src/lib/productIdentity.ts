export type IdentityMode = "off" | "shadow" | "on";

export type IdentityExcluded = {
  reason: string;
  rows?: number;
  spend_eur?: number;
  absolute_spend_eur?: number;
};

export type IdentityAlias = {
  alias_uuid?: string | null;
  description?: string;
  scope?: string;
  supplier_name?: string | null;
  supplier_code?: string | null;
  status?: string | null;
  state?: string | null;
  validity_status?: string | null;
  validity_state?: string | null;
  validity?: string | null;
  valid_from?: string | null;
  valid_to?: string | null;
  valid_until?: string | null;
  validity_from?: string | null;
  validity_to?: string | null;
  from_date?: string | null;
  to_date?: string | null;
  starts_at?: string | null;
  ends_at?: string | null;
  effective_from?: string | null;
  effective_to?: string | null;
  expired?: boolean;
  future?: boolean;
  not_yet_valid?: boolean;
};

export type IdentitySupplierCode = {
  code?: string | null;
  supplier_name?: string | null;
  status?: string | null;
  state?: string | null;
  validity_status?: string | null;
  validity_state?: string | null;
  validity?: string | null;
  valid_from?: string | null;
  valid_to?: string | null;
  valid_until?: string | null;
  validity_from?: string | null;
  validity_to?: string | null;
  from_date?: string | null;
  to_date?: string | null;
  starts_at?: string | null;
  ends_at?: string | null;
  effective_from?: string | null;
  effective_to?: string | null;
  expired?: boolean;
  future?: boolean;
  not_yet_valid?: boolean;
};

export type ProductIdentity = {
  mode?: IdentityMode | string;
  state?: string | null;
  identity_state?: string | null;
  status?: string | null;
  band?: string | null;
  match_status?: string | null;
  match_band?: string | null;
  proposed?: boolean;
  product_id?: number | null;
  product_uuid?: string | null;
  candidate_product_uuid?: string | null;
  canonical_name?: string | null;
  candidate_canonical_name?: string | null;
  name_key_unique?: boolean;
  legacy_name_unique?: boolean;
  canonical_name_unique?: boolean;
  name_unique?: boolean;
  product_status?: string | null;
  archived?: boolean;
  identity_archived?: boolean;
  reliable?: boolean | null;
  would_be_reliable?: boolean | null;
  would_include_in_on?: boolean | null;
  applied?: boolean;
  economic_effect?: string;
  description?: string;
  excluded_are_preview?: boolean;
  exclusion_reason?: string | null;
  total_rows?: number;
  included_rows?: number;
  included_absolute_spend_eur?: number;
  confirmed_rows?: number;
  auto_high_rows?: number;
  suggested_rows?: number;
  proposed_rows?: number;
  suggested_auto_high_rows?: number;
  reliable_percent_rows?: number | null;
  reliable_percent_spend?: number | null;
  excluded_rows?: number;
  excluded_absolute_spend_eur?: number;
  excluded?: IdentityExcluded[];
  alias_count?: number;
  confirmed_alias_count?: number;
  suggested_alias_count?: number;
  open_review_cases?: number;
  states?: Record<string, number>;
  supplier_codes?: Array<IdentitySupplierCode | string>;
  product_uuids?: string[];
  candidate_product_uuids?: string[];
  multi_product?: boolean;
  mixed_reliable?: boolean;
  mixed_preview?: boolean;
  needs_review_rows?: number;
  counts?: Record<string, number>;
  ordering?: string;
  identity_candidates_returned?: number;
  identity_candidates_total_in_scan?: number;
  identity_candidate_limit?: number;
  identity_candidates_truncated?: boolean;
  identity_candidate_scan_limit?: number;
  identity_candidate_scan_truncated?: boolean;
  identity_candidate_prefilter?: string;
  identity_candidate_rows_returned?: number;
  identity_candidate_rows_fetched?: number;
  identity_candidate_rows_limit?: number;
  identity_candidate_rows_truncated?: boolean;
  identity_candidate_rows_prefilter?: string;
  aliases?: IdentityAlias[];
  reliability?: ProductIdentity;
  source?: string;
  fallback?: string | boolean | null;
  fallback_unverified?: boolean;
  unverified_fallback?: boolean;
  canonical_name_ambiguous?: boolean;
  search_reason?: string | null;
  supplier_code?: string | null;
  would_include_rows?: number;
  would_exclude_rows?: number;
  coverage_basis?: string;
  decisions?: { total?: number; human?: number; automatic?: number; undo?: number };
};

const STATE_LABELS: Record<string, string> = {
  confirmed: "Confermato",
  // Senza contesto applicato (mode=on + reliable=true) auto_high è solo una
  // proposta automatica: identityStateLabelFor promuove a "affidabile" solo
  // quando l'identità è davvero applicata.
  auto_high: "Automatico proposto · da verificare",
  proposed_auto_high: "Automatico proposto · da verificare",
  auto_high_proposed: "Automatico proposto · da verificare",
  suggested_auto_high: "Automatico suggerito · da verificare",
  identity_suggested_auto_high: "Automatico suggerito · da verificare",
  suggested: "Suggerito · da verificare",
  suggested_high: "Suggerito · da verificare",
  suggested_medium: "Suggerito · da verificare",
  suggested_low: "Suggerito · da verificare",
  identity_proposed: "Proposta identità · da verificare",
  proposed: "Proposta identità · da verificare",
  variant_candidate: "Possibile variante · da verificare",
  conflict: "Conflitto identità · da verificare",
  identity_conflict: "Conflitto identità · da verificare",
  mixed: "Identità mista · da verificare",
  identity_mixed: "Identità mista · da verificare",
  multiple_candidates: "Più candidati identità · da verificare",
  identity_multiple_candidates: "Più candidati identità · da verificare",
  rejected: "Collegamento rifiutato · da verificare",
  identity_rejected: "Collegamento rifiutato · da verificare",
  superseded: "Collegamento sostituito · da verificare",
  identity_superseded: "Collegamento sostituito · da verificare",
  alias_superseded: "Alias sostituito · da verificare",
  expired: "Alias scaduto · da verificare",
  identity_expired: "Identità scaduta · da verificare",
  alias_expired: "Alias scaduto · da verificare",
  future: "Alias non ancora valido · da verificare",
  identity_future: "Identità non ancora valida · da verificare",
  alias_future: "Alias non ancora valido · da verificare",
  not_yet_valid: "Non ancora valido · da verificare",
  identity_not_yet_valid: "Identità non ancora valida · da verificare",
  legacy_unknown: "Legacy non verificato · da verificare",
  unknown: "Senza identità verificata · da verificare",
  unmatched: "Senza identità verificata · da verificare",
  provisional: "Provvisorio · da verificare",
  legacy: "Legacy non confermato · da verificare",
  mixed_reliable: "Confermato/automatico affidabile",
  mixed_preview: "Confermato/automatico in anteprima · non applicato",
  multi_product_reliable: "Più prodotti affidabili",
  multi_product_preview: "Più prodotti in anteprima · non applicati",
  multi_product: "Più prodotti · da verificare",
  active: "Attivo",
  valid: "Valido",
  current: "Validità corrente",
  merged: "Fuso in altro prodotto · da verificare",
  identity_merged: "Fuso in altro prodotto · da verificare",
  archived: "Archiviato · identità non utilizzabile",
  identity_archived: "Archiviato · identità non utilizzabile",
  identity_suggested: "Suggerito · da verificare",
  identity_unknown: "Senza identità verificata · da verificare",
  identity_legacy_unknown: "Legacy non verificato · da verificare",
  central_identity_unverified: "Fallback centrale non verificato · da verificare",
  identity_other_product: "Altro prodotto/variante · da verificare",
  unit_incompatible: "Unità incompatibile · da verificare",
};

const REASON_LABELS: Record<string, string> = {
  identity_suggested: "identità suggerita (proposta esclusa)",
  suggested: "identità suggerita (proposta esclusa)",
  suggested_auto_high: "automatico suggerito (proposta esclusa)",
  identity_suggested_auto_high: "automatico suggerito (proposta esclusa)",
  identity_proposed: "proposta identità esclusa",
  proposed_auto_high: "automatico proposto escluso",
  identity_unknown: "identità ignota",
  unknown: "identità ignota",
  unmatched: "identità ignota",
  identity_legacy_unknown: "legacy non verificato",
  legacy_unknown: "legacy non verificato",
  identity_provisional: "prodotto provvisorio non confermato",
  provisional: "prodotto provvisorio non confermato",
  identity_legacy_not_confirmed: "prodotto legacy non confermato",
  legacy: "prodotto legacy non confermato",
  empty_description: "descrizione vuota",
  analysis_status_not_product: "riga non prodotto",
  identity_conflict: "conflitto identità",
  conflict: "conflitto identità",
  identity_mixed: "identità mista",
  mixed: "identità mista",
  identity_multiple_candidates: "più candidati identità",
  multiple_candidates: "più candidati identità",
  identity_rejected: "collegamento rifiutato",
  rejected: "collegamento rifiutato",
  identity_superseded: "collegamento sostituito",
  superseded: "collegamento sostituito",
  identity_expired: "identità/alias scaduto",
  expired: "alias scaduto",
  alias_expired: "alias scaduto",
  identity_future: "identità/alias non ancora valido",
  future: "alias non ancora valido",
  alias_future: "alias non ancora valido",
  not_yet_valid: "alias non ancora valido",
  identity_not_yet_valid: "identità non ancora valida",
  identity_archived: "prodotto archiviato",
  archived: "prodotto archiviato",
  identity_merged: "prodotto fuso in altro prodotto",
  merged: "prodotto fuso in altro prodotto",
  identity_other_product: "altro prodotto/variante",
  unit_incompatible: "unità incompatibile",
  central_identity_unverified: "fallback centrale per nome non verificato",
  invalid_price: "prezzo non valido",
  identity_ambiguous_name: "nome canonico ambiguo (omonimi)",
  expected_product_uuid_required: "UUID prodotto richiesto per omonimi",
  expected_product_uuid_conflict: "UUID prodotto in conflitto",
  identity_no_product_rows: "nessuna riga prodotto",
};

export function identityStateLabel(state?: string | null): string {
  if (!state) return "Identità non disponibile";
  return STATE_LABELS[state] || state;
}

function identityRawStates(identity?: ProductIdentity | null): string[] {
  if (!identity) return [];
  const own = [
    identity.identity_state,
    identity.state,
    identity.status,
    identity.match_status,
    identity.match_band,
    identity.band,
    identity.exclusion_reason,
  ].filter((value): value is string => Boolean(value));
  if (own.length) return own;
  const reliability = identity.reliability;
  return [
    reliability?.identity_state,
    reliability?.state,
    reliability?.status,
    reliability?.match_status,
    reliability?.match_band,
    reliability?.band,
    reliability?.exclusion_reason,
  ].filter((value): value is string => Boolean(value));
}

function hasRawState(identity: ProductIdentity | null | undefined, states: string[]): boolean {
  const raw = identityRawStates(identity);
  return states.some((state) => raw.includes(state));
}

function hasSuggestedState(identity?: ProductIdentity | null): boolean {
  return identityRawStates(identity).some(
    (state) =>
      state === "suggested" ||
      state.startsWith("suggested_") ||
      state === "identity_suggested" ||
      state === "identity_suggested_auto_high" ||
      state === "variant_candidate" ||
      state === "provisional" ||
      state === "identity_proposed" ||
      state === "proposed",
  );
}

export function isAppliedReliableIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "on" || identity.reliable !== true) return false;
  if (identity.identity_state && identity.identity_state !== "confirmed") return false;
  if (identity.product_status && identity.product_status !== "active") return false;  if (hasRawState(identity, ["provisional", "legacy"])) return false;
  if (hasSuggestedState(identity)) return false;
  const raw = identityRawStates(identity);
  return raw.includes("confirmed") || raw.includes("auto_high");
}

/** Aggregato registro multi-prodotto: affidabile/preview senza review. */
export function isMultiProductIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity) return false;
  const raw = identityRawStates(identity);
  if (raw.includes("multi_product_reliable") || raw.includes("multi_product_preview")) return true;
  const uuids = new Set([
    ...(identity.product_uuids || []),
    ...(identity.candidate_product_uuids || []),
  ].filter(Boolean));
  return Boolean(identity.multi_product) || uuids.size > 1;
}

export function isMultiProductReliable(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "on" || identity.reliable !== true) return false;
  const raw = identityRawStates(identity);
  if (raw.includes("multi_product_reliable")) return true;
  const states = identity.states || {};
  const stateKeys = Object.entries(states).filter(([, n]) => Number(n) > 0).map(([k]) => k);
  return isMultiProductIdentity(identity) &&
    (stateKeys.length === 0 || stateKeys.every((k) => ["confirmed", "auto_high", "mixed_reliable", "multi_product_reliable"].includes(k))) &&
    !hasSuggestedState(identity) &&
    identity.identity_state !== "provisional" && identity.identity_state !== "legacy";
}

export function isMultiProductPreview(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "shadow" || identity.would_include_in_on !== true) return false;
  if (identity.reliable === true) return false;
  const raw = identityRawStates(identity);
  if (raw.includes("multi_product_preview")) return true;
  const states = identity.states || {};
  const stateKeys = Object.entries(states).filter(([, n]) => Number(n) > 0).map(([k]) => k);
  return isMultiProductIdentity(identity) &&
    (stateKeys.length === 0 || stateKeys.every((k) => ["confirmed", "auto_high", "mixed_preview", "multi_product_preview"].includes(k))) &&
    !hasSuggestedState(identity);
}

/**
 * Una proposta (suggested, anche con banda auto_high, oppure auto_high non
 * applicato in `on`) non è mai affidabile: resta esclusa dai confronti finché
 * non diventa un match applicato confirmed/auto_high in modalità `on`.
 */
export function isProposedIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode === "off") return false;
  if (isMultiProductReliable(identity) || isMultiProductPreview(identity)) return false;
  if (identity.proposed) return true;
  if (hasSuggestedState(identity)) return true;
  if (hasRawState(identity, ["auto_high"]) && !isAppliedReliableIdentity(identity)) return true;
  const candidate = identity.candidate_product_uuid;
  if (candidate && candidate !== identity.product_uuid && identity.reliable !== true) return true;
  return false;
}

export function identityDisplayState(identity?: ProductIdentity | null): string | null {
  if (!identity) return null;
  const raw = identityRawStates(identity);
  if (
    identity.archived ||
    identity.identity_archived ||
    identity.product_status === "archived" ||
    raw.includes("archived") ||
    raw.includes("identity_archived")
  ) {
    return "archived";
  }
  if (isMultiProductReliable(identity)) return "multi_product_reliable";
  if (isMultiProductPreview(identity)) return "multi_product_preview";
  if (raw.includes("multi_product_reliable")) return "multi_product_reliable";
  if (raw.includes("multi_product_preview")) return "multi_product_preview";
  if (identity.identity_state === "provisional") return "provisional";
  if (identity.identity_state === "legacy") return "legacy";
  if (raw.includes("mixed_reliable")) return "mixed_reliable";
  if (raw.includes("mixed_preview")) return "mixed_preview";
  if (raw.includes("mixed") || raw.includes("identity_mixed")) return "mixed";
  if (raw.includes("identity_multiple_candidates") || raw.includes("multiple_candidates")) {
    return "identity_multiple_candidates";
  }
  if (raw.includes("conflict") || raw.includes("identity_conflict")) return "conflict";
  if (raw.includes("rejected") || raw.includes("identity_rejected")) return "rejected";
  if (raw.includes("superseded") || raw.includes("identity_superseded") || raw.includes("alias_superseded")) {
    return "superseded";
  }
  if (raw.includes("expired") || raw.includes("identity_expired") || raw.includes("alias_expired")) return "expired";
  if (
    raw.includes("future") ||
    raw.includes("identity_future") ||
    raw.includes("alias_future") ||
    raw.includes("not_yet_valid") ||
    raw.includes("identity_not_yet_valid")
  ) {
    return "future";
  }
  if (raw.includes("provisional")) return "provisional";
  if (raw.includes("legacy") && !raw.includes("legacy_unknown")) return "legacy";
  if (hasSuggestedState(identity)) {
    return raw.includes("auto_high") || raw.includes("suggested_auto_high") || raw.includes("identity_suggested_auto_high")
      ? "suggested_auto_high"
      : "suggested";
  }
  if (raw.includes("auto_high") && !isAppliedReliableIdentity(identity)) return "proposed_auto_high";
  if (raw.includes("central_identity_unverified")) return "central_identity_unverified";
  if (raw.includes("unknown") || raw.includes("unmatched") || raw.includes("identity_unknown")) return "unknown";
  if (raw.includes("legacy_unknown") || raw.includes("identity_legacy_unknown")) return "legacy_unknown";
  if (raw.includes("merged") || raw.includes("identity_merged") || identity.product_status === "merged") return "merged";
  return identity.identity_state || identity.state || identity.status || identity.match_status || identity.band || identity.match_band || null;
}

export function identityStateLabelFor(identity?: ProductIdentity | null): string {
  const state = identityDisplayState(identity);
  if (state === "auto_high" && isAppliedReliableIdentity(identity)) return "Automatico affidabile";
  return identityStateLabel(state);
}

export function identityModeLabel(mode?: string | null): string {
  if (mode === "on") return "Identità attiva";
  if (mode === "shadow") return "Anteprima identità · numeri invariati";
  if (mode === "off") return "Identità disattivata · comportamento legacy";
  return "Identità non disponibile";
}

export function isIdentityVisible(identity?: ProductIdentity | null): boolean {
  return identity?.mode === "shadow" || identity?.mode === "on";
}

export function isIdentityPreview(identity?: ProductIdentity | null): boolean {
  const reliability = identity?.reliability;
  return identity?.mode === "shadow" || reliability?.mode === "shadow" || Boolean(identity?.excluded_are_preview || reliability?.excluded_are_preview);
}

export function exclusionReasonLabel(reason: string): string {
  return REASON_LABELS[reason] || reason;
}

export function hasUnverifiedFallback(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode === "off") return false;
  const reliability = identity.reliability;
  if (identity.fallback_unverified || identity.unverified_fallback || reliability?.fallback_unverified || reliability?.unverified_fallback) {
    return true;
  }
  if (identity.exclusion_reason === "central_identity_unverified" || reliability?.exclusion_reason === "central_identity_unverified") {
    return true;
  }
  const excluded = reliability?.excluded || identity.excluded || [];
  if (excluded.some((item) => item.reason === "central_identity_unverified")) return true;
  if (identity.source === "central_name" || reliability?.source === "central_name") return true;
  const fallback = identity.fallback ?? reliability?.fallback;
  return fallback === "canonical_name" && identity.reliable !== true && identity.would_be_reliable !== true;
}

const REVIEW_STATES = new Set([
  "suggested",
  "suggested_high",
  "suggested_medium",
  "suggested_low",
  "suggested_auto_high",
  "identity_suggested_auto_high",
  "proposed_auto_high",
  "auto_high_proposed",
  "identity_proposed",
  "proposed",
  "variant_candidate",
  "unknown",
  "unmatched",
  "identity_unknown",
  "conflict",
  "identity_conflict",
  "mixed",
  "identity_mixed",
  "multiple_candidates",
  "identity_multiple_candidates",
  "rejected",
  "identity_rejected",
  "superseded",
  "identity_superseded",
  "alias_superseded",
  "expired",
  "identity_expired",
  "alias_expired",
  "future",
  "identity_future",
  "alias_future",
  "not_yet_valid",
  "identity_not_yet_valid",
  "legacy_unknown",
  "identity_legacy_unknown",
  "provisional",
  "legacy",
  "merged",
  "identity_merged",
  "archived",
  "identity_archived",
  "central_identity_unverified",
  "identity_other_product",
  "unit_incompatible",
]);

export function isIdentityReviewState(state?: string | null): boolean {
  return Boolean(state && REVIEW_STATES.has(state));
}

export function identityTone(identity?: ProductIdentity | null): "ok" | "warn" | "bad" | "neutral" {
  if (!identity || identity.mode === "off") return "neutral";
  const reliability = identity.reliability || identity;
  const state = identityDisplayState(identity);
  if (state === "conflict" || state === "rejected" || state === "archived") return "bad";
  if (isMultiProductReliable(identity)) return "ok";
  if (isMultiProductPreview(identity)) return "warn";
  // suggested/auto_high proposto non è mai "ok": è una proposta da verificare
  // ed esclusa dai confronti finché non è applicata in `on`.
  if (isProposedIdentity(identity) || isIdentityReviewState(state)) return "warn";
  if ((reliability.excluded_rows || 0) > 0 || hasUnverifiedFallback(identity)) return "warn";
  if (state === "confirmed" || state === "auto_high") {
    return identity.mode === "on" && identity.reliable !== false ? "ok" : "warn";
  }
  return identity.mode === "shadow" ? "warn" : "neutral";
}

export function formatEuro(value?: number | null): string {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return Number(value).toLocaleString("it-IT", { style: "currency", currency: "EUR" });
}

export function identityReliabilityLabel(identity?: ProductIdentity | null): string {
  if (!isIdentityVisible(identity)) return "";
  const wouldInclude = identity?.would_include_in_on ?? identity?.would_be_reliable;
  const displayState = identityDisplayState(identity);
  if (displayState === "provisional" || displayState === "legacy") {
    return "candidato non confermato · escluso dai confronti affidabili finché non confermato";
  }
  const suggested = hasSuggestedState(identity);
  if (isMultiProductReliable(identity)) return "più prodotti affidabili e inclusi";
  if (isMultiProductPreview(identity)) {
    return "più prodotti: sarebbero inclusi se l’identità fosse attiva · ora non applicati, numeri invariati";
  }
  if (identity?.mode === "shadow") {
    // Would-include coerente col badge: mai "affidabile/inclusa" in shadow,
    // mai effetto economico; suggested resta proposta esclusa.
    if (wouldInclude === true && !suggested) {
      return "sarebbe inclusa se l’identità fosse attiva · ora non applicata, numeri invariati";
    }
    if (suggested) return "proposta non applicata · esclusa dai confronti affidabili";
    if (wouldInclude === false) return "non applicata · non sarebbe inclusa se l’identità fosse attiva";
    return "inclusione solo dichiarata in anteprima · non applicata";
  }
  if (suggested || (hasRawState(identity, ["auto_high"]) && identity?.reliable !== true)) {
    return "proposta esclusa dai confronti affidabili";
  }
  if (identity?.reliable === true) return "affidabile e inclusa";
  if (identity?.reliable === false) return "non inclusa nei confronti affidabili";
  return "";
}

export function identityExcludedHeading(identity?: ProductIdentity | null): string {
  return isIdentityPreview(identity)
    ? "Escluderebbe se l’identità fosse attiva"
    : "Escluse dai confronti affidabili";
}

export function identitySummaryText(identity?: ProductIdentity | null): string {
  if (!identity) return "";
  if (identity.mode === "off") return identityModeLabel(identity.mode);
  const reliability = identity.reliability || identity;
  const preview = isIdentityPreview(identity);
  const parts: string[] = [identityModeLabel(identity.mode || reliability.mode)];
  if (isProposedIdentity(identity) && identityDisplayState(identity)) {
    parts.push(`${identityStateLabelFor(identity)} · proposta esclusa dai confronti affidabili`);
  }
  const proposedRows = reliability.suggested_rows ?? reliability.proposed_rows ?? reliability.suggested_auto_high_rows;
  if (proposedRows) {
    parts.push(`${proposedRows} righe suggerite/proposte escluse`);
  }
  if (reliability.included_rows != null) {
    parts.push(
      preview
        ? `includerebbe ${reliability.included_rows} righe se attivata`
        : `${reliability.included_rows} righe affidabili incluse`,
    );
  } else if (identity.would_include_in_on != null || identity.would_be_reliable != null || identity.reliable != null) {
    const label = identityReliabilityLabel(identity);
    if (label) parts.push(label);
  }
  if (reliability.reliable_percent_rows != null) {
    const percent = Number(reliability.reliable_percent_rows).toLocaleString("it-IT", { maximumFractionDigits: 1 });
    parts.push(preview ? `${percent}% righe sarebbero affidabili` : `${percent}% righe affidabili`);
  }
  if (reliability.excluded_rows) {
    parts.push(
      `${preview ? "escluderebbe" : "escluse"} ${reliability.excluded_rows} righe (${formatEuro(reliability.excluded_absolute_spend_eur)})`,
    );
  }
  if (hasUnverifiedFallback(identity)) {
    parts.push(preview ? "fallback non verificato dichiarato" : "attenzione: fallback non verificato");
  }
  if (identity.open_review_cases) {
    parts.push(`${identity.open_review_cases} casi da verificare`);
  }
  return parts.join(" · ");
}

export function excludedSummaryText(identity?: ProductIdentity | null): string {
  if (!identity || identity.mode === "off") return "";
  const reliability = identity.reliability || identity;
  if (!reliability?.excluded?.length) return "";
  const details = reliability.excluded
    .map((item) => `${exclusionReasonLabel(item.reason)}: ${item.rows || 0} righe · ${formatEuro(item.absolute_spend_eur ?? item.spend_eur)}`)
    .join(" · ");
  return `${isIdentityPreview(identity) ? "escluderebbe" : "escluse"} — ${details}`;
}

export function identityStatesToReview(states?: Record<string, number> | null): boolean {
  if (!states) return false;
  return Object.entries(states).some(([state, count]) => Number(count) > 0 && isIdentityReviewState(state));
}

export function isIdentityToReview(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode === "off") return false;
  if (isMultiProductReliable(identity) || isMultiProductPreview(identity)) {
    return Boolean(identity.open_review_cases) || Number(identity.needs_review_rows || 0) > 0;
  }
  // Aggregato registro coerente (anche singolo prodotto): on affidabile o
  // shadow would-include con soli stati confirmed/auto_high non è review.
  const aggregateStates = Object.entries(identity.states || {}).filter(([, n]) => Number(n) > 0).map(([k]) => k);
  if (aggregateStates.length && aggregateStates.every((k) => ["confirmed", "auto_high", "mixed_reliable", "mixed_preview"].includes(k)) &&
      ((identity.mode === "on" && identity.reliable === true) ||
       (identity.mode === "shadow" && identity.would_include_in_on === true && identity.reliable !== true)) &&
      !Number(identity.needs_review_rows || 0)) {
    return Boolean(identity.open_review_cases);
  }
  const reliability = identity.reliability || identity;
  return (
    isIdentityReviewState(identityDisplayState(identity)) ||
    isProposedIdentity(identity) ||
    identityStatesToReview(identity.states) ||
    identityStatesToReview(reliability.states) ||
    Boolean(identity.open_review_cases) ||
    Boolean(reliability.open_review_cases) ||
    (identity.mode === "on" && identity.reliable === false && Boolean(identityDisplayState(identity))) ||
    (reliability.excluded_rows || 0) > 0 ||
    hasUnverifiedFallback(identity)
  );
}

export function exportScopeText(scope: string, filters: Array<string | null | undefined>): string {
  const active = filters.map((filter) => filter?.trim()).filter(Boolean);
  return active.length ? `${scope} · filtri applicati: ${active.join(" · ")}` : `${scope} · nessun filtro applicato`;
}

export function identityCsvHeaders(visible: boolean): string[] {
  return visible
    ? [
        "Prodotto canonico identità",
        "Stato identità",
        "Affidabilità identità",
        "UUID prodotto/candidato dichiarato",
        "Modalità identità",
        "Esclusioni identità (ambito aggregato dichiarato)",
      ]
    : [];
}

export function identityCsvValues(
  item: {
    canonical_name?: string | null;
    candidate_canonical_name?: string | null;
    product_uuid?: string | null;
    candidate_product_uuid?: string | null;
    product_uuids?: string[];
    candidate_product_uuids?: string[];
    identity?: ProductIdentity | null;
  },
  aggregate?: ProductIdentity | null,
  options: { aggregateScope?: string } = {},
): string[] {
  const identity = item.identity;
  if (!isIdentityVisible(identity) && !isIdentityVisible(aggregate)) return [];
  // Header e valori devono restare allineati anche se una riga non porta
  // identità o la porta in `off` mentre l'aggregato è shadow/on.
  if (identity?.mode === "off") return ["", "", "", "", identityModeLabel("off"), ""];
  const mode = identity?.mode || aggregate?.mode || "";
  const effectiveIdentity = identity ? { ...identity, mode: identity.mode || mode } : null;
  const aggregateExcluded = aggregate ? excludedSummaryText(aggregate) : "";
  const itemExcluded = effectiveIdentity ? excludedSummaryText(effectiveIdentity) : "";
  const excluded = aggregateExcluded
    ? `${options.aggregateScope || "ambito aggregato dichiarato"} — ${aggregateExcluded}`
    : itemExcluded
      ? `ambito riga/articolo — ${itemExcluded}`
      : "";
  const multiReliable = effectiveIdentity ? isMultiProductReliable(effectiveIdentity) : false;
  const multiPreview = effectiveIdentity ? isMultiProductPreview(effectiveIdentity) : false;
  const multiUuids = [...new Set([
    ...(item.product_uuids || []), ...(identity?.product_uuids || []),
    ...(item.candidate_product_uuids || []), ...(identity?.candidate_product_uuids || []),
  ].filter(Boolean))];
  const appliedUuid = isAppliedReliableIdentity(effectiveIdentity)
    ? item.product_uuid || identity?.product_uuid || ""
    : "";
  const candidateName = item.candidate_canonical_name || identity?.candidate_canonical_name || "";
  const candidateUuid = item.candidate_product_uuid || identity?.candidate_product_uuid || "";
  const canonical = item.canonical_name || identity?.canonical_name || "";
  return [
    // Candidato sempre dichiarato come tale: mai nella colonna canonico
    // come se fosse già il prodotto applicato. Multi-prodotto dichiarato
    // come aggregato, mai come singolo canonico.
    multiReliable ? `più prodotti affidabili${multiUuids.length ? ` (${multiUuids.length} UUID)` : ""}`
      : multiPreview ? `più prodotti in anteprima, non applicati${multiUuids.length ? ` (${multiUuids.length} UUID candidati)` : ""}`
      : appliedUuid ? canonical : candidateName ? `candidato: ${candidateName}` : canonical ? `dichiarato non applicato: ${canonical}` : "",
    effectiveIdentity ? identityStateLabelFor(effectiveIdentity) : "",
    effectiveIdentity ? identityReliabilityLabel(effectiveIdentity) : "",
    multiReliable && multiUuids.length ? multiUuids.join(", ")
      : multiPreview && multiUuids.length ? `candidati: ${multiUuids.join(", ")}`
      : appliedUuid || (candidateUuid ? `candidato: ${candidateUuid}` : item.product_uuid || identity?.product_uuid ? `dichiarato non applicato: ${item.product_uuid || identity?.product_uuid}` : ""),
    identityModeLabel(mode),
    excluded,
  ];
}

export function supplierIdentityCheckboxVisible(options: {
  sheet?: boolean;
  tab: string;
  mode?: string | null;
}): boolean {
  // Il filtro vale sia per il foglio caricato sia per gli ordini da fatture,
  // inclusa la tab Fatture ricevute.
  return (options.mode === "shadow" || options.mode === "on") &&
    ["deliveries", "movements", "summary", "prices", "invoices"].includes(options.tab);
}

export function nextListIndex(current: number, length: number, key: string): number {
  if (length <= 0) return -1;
  if (key === "Home") return 0;
  if (key === "End") return length - 1;
  if (key === "ArrowDown" || key === "ArrowRight") return current < 0 ? 0 : (current + 1) % length;
  if (key === "ArrowUp" || key === "ArrowLeft") return current < 0 ? length - 1 : (current - 1 + length) % length;
  return current;
}

export type StableIdentityItem = {
  product_id?: number | null;
  product_uuid?: string | null;
  uuid?: string | null;
  nome_canonico?: string;
  canonical_name?: string;
  name_key_unique?: boolean;
  legacy_name_unique?: boolean;
  canonical_name_unique?: boolean;
  name_unique?: boolean;
  config_name_unique?: boolean;
  tracking_name_unique?: boolean;
  identity?: ProductIdentity | null;
};

function declaredNameUnique(item: StableIdentityItem, value: any): boolean {
  if (
    item.name_key_unique ||
    item.legacy_name_unique ||
    item.canonical_name_unique ||
    item.name_unique ||
    item.config_name_unique ||
    item.tracking_name_unique ||
    item.identity?.name_key_unique ||
    item.identity?.legacy_name_unique ||
    item.identity?.canonical_name_unique ||
    item.identity?.name_unique
  ) {
    return true;
  }
  if (!value || typeof value !== "object") return false;
  if (
    value.name_key_unique ||
    value.legacy_name_unique ||
    value.canonical_name_unique ||
    value.name_unique ||
    value.config_name_unique ||
    value.tracking_name_unique
  ) {
    return true;
  }
  const uuid = item.product_uuid || item.uuid || item.identity?.product_uuid;
  if (uuid && (value.product_uuid === uuid || value.stable_key === `product:${uuid}`)) return true;
  const productId = item.product_id ?? item.identity?.product_id;
  return productId != null && value.product_id === productId;
}

function conflictingNameValue(item: StableIdentityItem, value: any): boolean {
  if (!value || typeof value !== "object") return false;
  const uuid = item.product_uuid || item.uuid || item.identity?.product_uuid;
  if (value.product_uuid && uuid && value.product_uuid !== uuid) return true;
  if (value.stable_key && uuid && value.stable_key !== `product:${uuid}`) return true;
  const productId = item.product_id ?? item.identity?.product_id;
  return value.product_id != null && productId != null && value.product_id !== productId;
}

/**
 * Configurazione stabile solo in `on`. In `off`/`shadow` (e senza modalità
 * dichiarata) vale solo il nome legacy. In `on`, se manca la chiave stabile,
 * il fallback per nome è usato solo se backend/chiave lo dichiara univoco o
 * lo lega allo stesso UUID/id: mai per omonimi.
 */
export function stableConfigFor(
  configs: Record<string, any>,
  item: StableIdentityItem,
  mode?: string | null,
): any {
  const effectiveMode = mode || item.identity?.mode;
  const name = item.nome_canonico || item.canonical_name;
  // Modalità prima dell'ambiguità: shadow solo nome legacy; off nome
  // legacy prima, poi chiave stabile esplicita.
  if (effectiveMode === "shadow") return name ? configs[name] : undefined;
  if (effectiveMode === "off" && name && configs[name]) return configs[name];
  if ((item as any).canonical_name_ambiguous || item.identity?.canonical_name_ambiguous) {
    const uuid = item.product_uuid || item.uuid || item.identity?.product_uuid;
    return uuid ? configs[`product:${uuid}`] : undefined;
  }
  const uuid = item.product_uuid || item.uuid || item.identity?.product_uuid;
  if (uuid && configs[`product:${uuid}`]) return configs[`product:${uuid}`];
  const legacy = name ? configs[name] : undefined;
  if (!legacy || conflictingNameValue(item, legacy)) return undefined;
  return declaredNameUnique(item, legacy) ? legacy : undefined;
}

export function stableTrackingFor(
  tracking: Record<string, any>,
  item: StableIdentityItem,
  mode?: string | null,
): boolean {
  const effectiveMode = mode || item.identity?.mode;
  const name = item.nome_canonico || item.canonical_name;
  const legacy = name ? tracking[name] : undefined;
  if (effectiveMode === "shadow") {
    return typeof legacy === "boolean" ? legacy : Boolean(legacy?.enabled);
  }
  if (effectiveMode === "off" && legacy !== undefined) {
    return typeof legacy === "boolean" ? legacy : Boolean(legacy?.enabled);
  }
  if ((item as any).canonical_name_ambiguous || item.identity?.canonical_name_ambiguous) {
    const uuid = item.product_uuid || item.uuid || item.identity?.product_uuid;
    const stable = uuid ? tracking[`product:${uuid}`] : undefined;
    return typeof stable === "boolean" ? stable : Boolean(stable?.enabled);
  }
  const uuid = item.product_uuid || item.uuid || item.identity?.product_uuid;
  if (uuid) {
    const stable = tracking[`product:${uuid}`];
    if (typeof stable === "boolean") return stable;
    if (stable && typeof stable === "object") return Boolean(stable.enabled);
  }
  if (legacy === undefined || conflictingNameValue(item, legacy)) return false;
  // Boolean legacy esposto dal backend in `on` solo se nome univoco
  // (omonimi/archiviati potati): è la dichiarazione di unicità.
  if (typeof legacy === "boolean") return legacy;
  if (!declaredNameUnique(item, legacy)) return false;
  return Boolean(legacy?.enabled);
}

export function productIdentityPayload(
  detail: { productId?: number | null; productUuid?: string | null; identity?: ProductIdentity | null },
  mode?: string | null,
): { product_id: number | null; product_uuid: string | null } {
  const effectiveMode = mode || detail.identity?.mode;
  if (effectiveMode !== "on" || isProposedIdentity(detail.identity)) return { product_id: null, product_uuid: null };
  const candidateUuid = detail.identity?.candidate_product_uuid;
  const ownUuid = detail.productUuid || detail.identity?.product_uuid;
  if (candidateUuid && ownUuid && candidateUuid !== ownUuid) return { product_id: null, product_uuid: null };
  return {
    product_id: detail.productId ?? detail.identity?.product_id ?? null,
    product_uuid: detail.productUuid || detail.identity?.product_uuid || null,
  };
}

function savedStableKey(saved: any): string | null {
  if (!saved || typeof saved !== "object") return null;
  if (typeof saved.stable_key === "string" && saved.stable_key) return saved.stable_key;
  return null;
}

function savedNameUnique(saved: any): boolean {
  return Boolean(
    saved &&
      typeof saved === "object" &&
      (saved.name_key_unique ||
        saved.legacy_name_unique ||
        saved.canonical_name_unique ||
        saved.name_unique ||
        saved.config_name_unique ||
        saved.tracking_name_unique),
  );
}

/**
 * Dopo un salvataggio non aggiungere allo stato locale una chiave nome
 * ambigua: con chiave stabile si conserva solo quella (salvo unicità nome
 * dichiarata dal backend), così la config di un omonimo non trapela in
 * sessione sugli altri.
 */
export function mergeSavedProductConfig(
  configs: Record<string, any>,
  sourceName: string,
  saved: any,
  options: { nameAmbiguous?: boolean; mode?: string | null } = {},
): Record<string, any> {
  const next = { ...configs };
  const stableKey = savedStableKey(saved);
  if (stableKey) next[stableKey] = saved;
  if (options.mode === "shadow") {
    // Shadow/off: salvataggio legacy per nome, chiave stabile intatta.
    next[sourceName] = saved;
  } else if (savedNameUnique(saved) || (!stableKey && !options.nameAmbiguous)) {
    next[sourceName] = saved;
  } else {
    delete next[sourceName];
  }
  return next;
}

export function mergeSavedProductTracking(
  tracking: Record<string, any>,
  sourceName: string,
  saved: any,
  enabled: boolean,
  options: { nameAmbiguous?: boolean; mode?: string | null } = {},
): Record<string, any> {
  const next = { ...tracking };
  const stableKey = savedStableKey(saved);
  if (stableKey) next[stableKey] = saved && typeof saved === "object" ? saved : { enabled };
  if (options.mode === "shadow") {
    next[sourceName] = enabled;
  } else if (savedNameUnique(saved) || (!stableKey && !options.nameAmbiguous)) {
    next[sourceName] = enabled;
  } else {
    delete next[sourceName];
  }
  return next;
}

export function canonicalNameAmbiguous(items: any[] | undefined, name: string): boolean {
  if (!items?.length || !name) return false;
  const identities = new Set<string>();
  let matches = 0;
  for (const item of items) {
    const itemName = item?.nome_canonico || item?.canonical_name;
    if (itemName !== name) continue;
    if (item?.canonical_name_ambiguous || item?.identity?.canonical_name_ambiguous) return true;
    matches += 1;
    identities.add(String(item?.catalog_key || item?.stable_key || item?.product_uuid || item?.uuid || item?.identity?.product_uuid || item?.product_id || item?.id || matches));
  }
  return matches > 1 && identities.size > 1;
}

export function catalogRowKey(item: any): string {
  return String(
    item?.catalog_key ||
      item?.stable_key ||
      (item?.product_uuid || item?.uuid ? `uuid:${item.product_uuid || item.uuid}` : "") ||
      item?.product_id ||
      item?.id ||
      `${item?.nome_canonico || item?.canonical_name || ""}|${productUnitOf(item)}`,
  );
}

const SEARCH_REASON_LABELS: Record<string, string> = {
  alias_exact: "alias confermato",
  alias_tokens: "alias confermato (parole)",
  alias_tokens_suggested: "alias suggerito (parole)",
  alias_auto_high: "alias automatico affidabile",
  alias_suggested: "alias suggerito",
  alias_suggested_match_confirmed: "alias suggerito, match confermato",
  alias_suggested_match_auto_high: "alias suggerito, match automatico affidabile",
  alias_confirmed_match_suggested: "alias confermato, match suggerito",
  alias_rejected: "alias rifiutato",
  alias_conflict: "alias in conflitto",
  alias_unverified: "alias non verificato",
  alias_provisional: "alias di prodotto provvisorio non confermato",
  alias_legacy: "alias di prodotto legacy non confermato",
  alias_legacy_unknown: "alias legacy non verificato",
  alias_archived: "alias di prodotto archiviato",
  alias_superseded: "alias sostituito",
  alias_expired: "alias scaduto",
  alias_future: "alias non ancora valido",
  alias_other_product: "alias di altro prodotto",
  supplier_code_exact: "codice fornitore confermato",
  supplier_code_auto_high: "codice fornitore automatico affidabile",
  supplier_code_suggested: "codice fornitore suggerito",
  supplier_code_suggested_match_confirmed: "codice fornitore suggerito, match confermato",
  supplier_code_suggested_match_auto_high: "codice fornitore suggerito, match automatico affidabile",
  supplier_code_confirmed_match_suggested: "codice fornitore confermato, match suggerito",
  supplier_code_rejected: "codice fornitore rifiutato",
  supplier_code_conflict: "codice fornitore in conflitto",
  supplier_code_unverified: "codice fornitore non verificato",
  supplier_code_provisional: "codice di prodotto provvisorio non confermato",
  supplier_code_legacy: "codice di prodotto legacy non confermato",
  supplier_code_legacy_unknown: "codice legacy non verificato",
  supplier_code_archived: "codice di prodotto archiviato",
  supplier_code_superseded: "codice fornitore sostituito",
  supplier_code_expired: "codice fornitore scaduto",
  supplier_code_future: "codice fornitore non ancora valido",
  supplier_code_other_product: "codice di altro prodotto",
  canonical_name_exact: "nome canonico confermato",
  canonical_name_auto_high: "nome canonico automatico affidabile",
  canonical_name_suggested: "nome canonico suggerito",
  canonical_name_provisional: "nome di prodotto provvisorio non confermato",
  canonical_name_legacy: "nome di prodotto legacy non confermato",
  canonical_name_archived: "nome di prodotto archiviato",
  canonical_name_conflict: "nome canonico in conflitto",
  canonical_name_rejected: "nome canonico rifiutato",
  canonical_name_unverified: "nome canonico non verificato",
  canonical_name_other_product: "nome canonico di altro prodotto",
  description_match: "descrizione corrispondente",
};

export function searchReasonLabel(reason?: string | null): string {
  if (!reason) return "";
  if (SEARCH_REASON_LABELS[reason]) return SEARCH_REASON_LABELS[reason];
  // Fallback compositivo italiano per combinazioni prefisso/stato non
  // elencate: mai il codice grezzo come etichetta.
  const prefixes: Array<[string, string]> = [
    ["supplier_code_", "codice fornitore"],
    ["canonical_name_", "nome canonico"],
    ["alias_", "alias"],
  ];
  const suffixes: Record<string, string> = {
    suggested_match_confirmed: "suggerito, match confermato",
    suggested_match_auto_high: "suggerito, match automatico affidabile",
    confirmed_match_suggested: "confermato, match suggerito",
    exact: "confermato", tokens: "confermato (parole)",
    auto_high: "automatico affidabile", suggested: "suggerito",
    rejected: "rifiutato", conflict: "in conflitto",
    provisional: "di prodotto provvisorio non confermato",
    legacy: "di prodotto legacy non confermato",
    legacy_unknown: "legacy non verificato",
    archived: "di prodotto archiviato", superseded: "sostituito",
    expired: "scaduto", future: "non ancora valido",
    unverified: "non verificato", other_product: "di altro prodotto",
    unknown: "non verificato",
  };
  for (const [prefix, label] of prefixes) {
    if (reason.startsWith(prefix)) {
      const suffix = suffixes[reason.slice(prefix.length)];
      if (suffix) return `${label} ${suffix}`;
    }
  }
  return "motivo di ricerca dichiarato dal backend";
}

const CANONICAL_UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

function canonicalUuid(value: unknown): string | null {
  return typeof value === "string" && CANONICAL_UUID.test(value) && !/^0{8}-0{4}-0{4}-0{4}-0{12}$/.test(value)
    ? value
    : null;
}

/**
 * Identità da contratto centrale/cache (`product_identity`), validata in
 * UI con le stesse regole strette del backend: affidabile solo contratto
 * v1 mode=on, match applicato confirmed/auto_high (status=banda), UUID
 * canonico, prodotto attivo con identity_state=confirmed, canonico non
 * vuoto, supplier_id_local positivo e score in [0,1]. Provisional/legacy,
 * UUID bogus o autodichiarazioni restano dichiarati non verificati.
 * Serve anche online, dove non c'è la risposta locale con la modalità:
 * la modalità si ricava dal contratto stesso.
 */
export function centralContractIdentity(row: any, currentMode?: string | null): ProductIdentity | null {
  const contract = row?.product_identity;
  if (!contract || typeof contract !== "object" || Array.isArray(contract)) return null;
  const mode = ["off", "shadow", "on"].includes(contract.mode) ? contract.mode : null;
  if (!mode) return null;
  if (mode === "off") return { mode: "off", state: "legacy", reliable: null, would_include_in_on: false };
  const productUuid = canonicalUuid(contract.product_uuid);
  const candidateUuid = canonicalUuid(contract.candidate_product_uuid);
  const isStr = (v: unknown) => v == null || typeof v === "string";
  const isBool = (v: unknown) => v == null || typeof v === "boolean";
  // Shape allineata al validatore backend: campi noti con tipo sbagliato
  // (fallback_name lista, supplier_codes stringa, candidato canonico
  // numerico, UUID numerico, flag non booleani…) invalidano il contratto:
  // mai affidabile/would-be, mai candidato economico dichiarato.
  const shapeValid = Boolean(
    isStr(contract.contract_version) && isStr(contract.match_status) &&
    isStr(contract.match_band) && isStr(contract.identity_state) &&
    isStr(contract.product_status) && isStr(contract.match_method) &&
    isStr(contract.supplier_code) && isStr(contract.supplier_code_normalized) &&
    isStr(contract.canonical_name) && isStr(contract.candidate_canonical_name) &&
    isStr(contract.fallback_name) &&
    (contract.product_uuid == null || productUuid) &&
    (contract.candidate_product_uuid == null || candidateUuid) &&
    isBool(contract.reliable) && isBool(contract.would_be_reliable) &&
    isBool(contract.would_include_in_on) && isBool(contract.applied) &&
    (contract.supplier_codes == null ||
      (Array.isArray(contract.supplier_codes) &&
        contract.supplier_codes.every((code: unknown) => typeof code === "string"))),
  );
  const matchStatus = typeof contract.match_status === "string" ? contract.match_status : "";
  const matchBand = typeof contract.match_band === "string" ? contract.match_band : "";
  const supplierId = contract.supplier_id_local;
  const supplierValid = supplierId == null || (Number.isInteger(supplierId) && supplierId > 0);
  const score = contract.match_score;
  const scoreValid = score == null || (typeof score === "number" && Number.isFinite(score) && score >= 0 && score <= 1);
  const canonical = typeof contract.canonical_name === "string" ? contract.canonical_name.trim() : "";
  const candidateName = typeof contract.candidate_canonical_name === "string" ? contract.candidate_canonical_name.trim() : "";
  const contractValid = Boolean(
    contract.contract_version === "product-identity-v1" && shapeValid && supplierValid && scoreValid,
  );
  const effectiveMode = currentMode === "shadow" || currentMode === "on" ? currentMode : mode;
  const appliedShape = ["confirmed", "auto_high"].includes(matchStatus) && matchBand === matchStatus;
  const coherentProduct = Boolean(
    contract.product_status === "active" && contract.identity_state === "confirmed",
  );
  // Economico solo on+on applicato: shadow (contratto o modalità locale)
  // non è mai reliable/applied, anche se il contratto si dichiara tale.
  const reliable = Boolean(
    contractValid && mode === "on" && effectiveMode === "on" &&
    contract.reliable === true && contract.applied !== false && productUuid &&
    (contract.candidate_product_uuid == null || candidateUuid === productUuid) &&
    appliedShape && coherentProduct && canonical &&
    (contract.candidate_canonical_name == null || candidateName),
  );
  // Would-be/would-include shadow: match applicato confirmed/auto_high
  // dichiarato would_be_reliable + would_include_in_on=true dal backend,
  // candidato attivo confermato. Suggested (anche banda auto_high) resta
  // proposta esclusa: would_include mai true per suggested.
  const shadowPreview = effectiveMode === "shadow";
  const wouldBe = Boolean(
    !reliable && contractValid &&
    (contract.reliable !== true || (mode === "on" && shadowPreview)) &&
    (contract.would_be_reliable === true ||
      (mode === "on" && shadowPreview && contract.reliable === true)) &&
    (contract.applied !== true || (mode === "on" && shadowPreview)) &&
    appliedShape && candidateUuid &&
    (contract.product_uuid == null || productUuid === candidateUuid) &&
    coherentProduct && candidateName &&
    (mode === "shadow" || (mode === "on" && shadowPreview && contract.reliable === true)),
  );
  const wouldInclude = Boolean(
    reliable ||
    (shadowPreview && wouldBe &&
      (contract.would_include_in_on === true || mode === "on")),
  );
  const suggestedWouldBe = Boolean(
    !reliable && contractValid && contract.reliable !== true &&
    contract.would_be_reliable === true && matchStatus === "suggested" &&
    matchBand === "auto_high" && candidateUuid && coherentProduct && candidateName &&
    (contract.product_uuid == null || productUuid === candidateUuid),
  );
  // Stato dichiarato come backend: archived > provisional/legacy (solo con
  // match applicato/suggested) > suggested > applicato > conflict/rejected.
  const state = contract.product_status === "archived" && (appliedShape || matchStatus === "suggested")
    ? "archived"
    : (contract.identity_state === "provisional" || contract.identity_state === "legacy") &&
        (appliedShape || matchStatus === "suggested")
      ? contract.identity_state
      : matchStatus === "suggested" ? "suggested"
      : appliedShape ? matchStatus
      : ["conflict", "rejected", "legacy_unknown"].includes(matchStatus) ? matchStatus
      : "unknown";
  const declaredCandidate = wouldBe || suggestedWouldBe ||
    (state === "suggested" && contractValid && candidateUuid && coherentProduct &&
      candidateName && (contract.product_uuid == null || productUuid === candidateUuid))
    ? candidateUuid
    : null;
  const reason = reliable ? null
    : state === "suggested" ? "identity_suggested"
    : state === "provisional" ? "identity_provisional"
    : state === "legacy" ? "identity_legacy_not_confirmed"
    : state === "archived" ? "identity_archived"
    : state === "conflict" ? "identity_conflict"
    : state === "rejected" ? "identity_rejected"
    : state === "legacy_unknown" ? "identity_legacy_unknown"
    : "central_identity_unverified";
  return {
    mode: effectiveMode,
    state,
    identity_state: typeof contract.identity_state === "string" ? contract.identity_state : null,
    match_status: matchStatus || null,
    match_band: matchBand || null,
    reliable: effectiveMode === "on" ? reliable : false,
    would_be_reliable: reliable || wouldBe || suggestedWouldBe,
    would_include_in_on: wouldInclude,
    applied: reliable,
    economic_effect: reliable ? "applied" : "none",
    product_status: typeof contract.product_status === "string" ? contract.product_status : null,
    product_uuid: reliable ? productUuid : null,
    candidate_product_uuid: declaredCandidate,
    canonical_name: reliable ? canonical : null,
    candidate_canonical_name: declaredCandidate ? candidateName || null : null,
    supplier_code: typeof contract.supplier_code === "string" ? contract.supplier_code : null,
    supplier_codes: Array.isArray(contract.supplier_codes) ? contract.supplier_codes : undefined,
    exclusion_reason: reason,
    source: "central_contract",
  };
}

export function identityBadgeText(row: any, mode?: string | null): string {
  // Con contratto centrale presente decide il validatore UI, mai un
  // `identity` autodichiarato dalla riga/cache.
  const contractIdentity = row?.product_identity ? centralContractIdentity(row, mode) : null;
  const effectiveMode = mode || contractIdentity?.mode || row?.identity?.mode;
  if (effectiveMode !== "shadow" && effectiveMode !== "on") return "";
  const identity = contractIdentity || (row?.product_identity
    ? { mode: effectiveMode, state: "unknown", exclusion_reason: "central_identity_unverified" }
    : row?.identity);
  if (!identity) return "Senza identità verificata · da verificare";
  const parts = [identityStateLabelFor({ ...identity, mode: identity.mode || effectiveMode })];
  const reliability = identityReliabilityLabel({ ...identity, mode: identity.mode || effectiveMode });
  if (reliability) parts.push(reliability);
  const code = row?.supplier_code || row?.codice_articolo_fornitore || identity.supplier_code;
  if (code) parts.push(`codice ${code}`);
  const canonical = isAppliedReliableIdentity({ ...identity, mode: identity.mode || effectiveMode })
    ? identity.canonical_name || row?.canonical_name
    : null;
  const candidate = identity.candidate_canonical_name;
  if (canonical) parts.push(`canonico: ${canonical}`);
  else if (candidate) parts.push(`candidato: ${candidate}`);
  const reason = searchReasonLabel(row?.search_reason || identity.search_reason);
  if (reason) parts.push(reason);
  return parts.filter(Boolean).join(" · ");
}

export function configCandidateLabel(detail: any): string {
  const identity = detail?.identity || {};
  const state = identityDisplayState({ ...identity, mode: identity.mode || detail?.mode });
  const candidate = identity.candidate_canonical_name || detail?.candidate_canonical_name;
  const name = candidate || detail?.product?.nome_canonico || detail?.sourceName || "";
  if (state === "provisional") return `Candidato provvisorio non confermato: ${name}`;
  if (state === "legacy" || identity.identity_state === "legacy") return `Candidato legacy non confermato: ${name}`;
  if (identity.identity_state === "provisional") return `Candidato provvisorio non confermato: ${name}`;
  if (state === "suggested" || state === "suggested_auto_high") return `Candidato suggerito da verificare: ${name}`;
  if (candidate) return `Candidato: ${candidate}`;
  return "";
}

function isArchivedDetail(detail: any, items?: any[]): boolean {
  const identity = detail?.identity || {};
  const statuses = [
    detail?.product?.status, detail?.product_status, detail?.status,
    identity.product_status, identity.status,
  ];
  if (statuses.some((status) => status === "archived" || status === "merged")) return true;
  if (detail?.archived || detail?.product?.archived || identity.archived || identity.state === "archived") return true;
  // productId archiviato non sblocca: se l'item noto è archiviato, blocca.
  const item = (items || []).find((row: any) =>
    (detail?.productId && (row?.product_id === detail.productId || row?.id === detail.productId)) ||
    (detail?.productUuid && (row?.product_uuid === detail.productUuid || row?.uuid === detail.productUuid)),
  );
  return Boolean(item && (item.status === "archived" || item.product_status === "archived" || item.archived || item.identity?.state === "archived"));
}

export function configSaveBlockedReason(detail: any, items?: any[], mode?: string | null): string {
  const identity = detail?.identity;
  if (isArchivedDetail(detail, items)) {
    return "Prodotto archiviato: configurazione/monitoraggio non modificabili da questa riga.";
  }
  const effectiveMode = mode || detail?.mode || identity?.mode;
  const ambiguous =
    detail?.canonical_name_ambiguous ||
    identity?.canonical_name_ambiguous ||
    (detail?.sourceName ? canonicalNameAmbiguous(items, detail.sourceName) : false);
  const hasReference = Boolean(detail?.productUuid || detail?.productId || identity?.product_uuid);
  if (ambiguous && effectiveMode === "shadow") {
    return "Nome canonico ambiguo (omonimi attivo/archiviato): in shadow il salvataggio legacy per nome è bloccato.";
  }
  if (ambiguous && !hasReference) {
    return "Nome canonico ambiguo (omonimi attivo/archiviato): serve un riferimento univoco, salvataggio bloccato.";
  }
  const state = identityDisplayState({ ...identity, mode: identity?.mode || effectiveMode });
  if ((state === "suggested" || state === "suggested_auto_high") && effectiveMode === "on") {
    return "Candidato suggerito da verificare: configurazione/monitoraggio bloccati finché non confermato.";
  }
  return "";
}

export function identityScopeLabel(scope?: string | null): string {
  const labels: Record<string, string> = {
    all_product_rows_in_invoice_including_empty_description_non_product_excluded:
      "tutte le righe prodotto della fattura, incluse descrizioni vuote; righe non-prodotto escluse",
    product_rows_with_description_in_movements: "righe prodotto con descrizione nei movimenti",
    movements_with_description_only_register_covers_all_product_rows:
      "movimenti con descrizione; il registro copre tutte le righe prodotto",
    price_lines_by_invoice_number_movements_not_included:
      "righe prezzo per numero fattura; movimenti non inclusi",
    price_lines_by_invoice_number: "righe prezzo per numero fattura",
    distinct_articles_by_internal_key_movements: "articoli distinti per chiave interna nei movimenti",
  };
  return scope ? labels[scope] || scope : "";
}

export interface UnitStats {
  unit: string;
  purchases: number;
  pricedPurchases: number;
  minPrice: number | null;
  maxPrice: number | null;
  avgPrice: number | null;
  dominantUnit: string | null;
  dominantUnitTied: boolean;
  tiedUnits: string[];
  otherUnits: Array<{ unit: string; purchases: number }>;
}

export function selectUnitStats(detail: any, selectedUnit?: string | null, historyGroups?: Array<{ unit: string; rows: any[] }>): UnitStats {
  const stats = detail?.stats_preview || detail?.stats || detail?.product || detail || {};
  const byUnit = stats.stats_by_unit || detail?.stats_by_unit || {};
  const units = Object.keys(byUnit);
  // Pareggio unità: scelta deterministica (acquisti desc, nome asc) e
  // pareggio dichiarato, mai dominante "a caso" dall'ordine chiavi.
  const rankedUnits = [...units].sort((a, b) =>
    Number(byUnit[b]?.purchases || 0) - Number(byUnit[a]?.purchases || 0) || a.localeCompare(b));
  const declaredDominant = stats.dominant_unit || detail?.dominant_unit || null;
  const dominantUnit = declaredDominant || rankedUnits[0] || null;
  const topPurchases = rankedUnits.length ? Number(byUnit[rankedUnits[0]]?.purchases || 0) : 0;
  const tiedUnits = topPurchases > 0
    ? rankedUnits.filter((u) => Number(byUnit[u]?.purchases || 0) === topPurchases)
    : [];
  const dominantUnitTied = tiedUnits.length > 1 && (!declaredDominant || tiedUnits.includes(declaredDominant));
  const unit = selectedUnit || dominantUnit || "";
  const selected = byUnit[unit];
  const group = (historyGroups || []).find((entry) => entry.unit === unit);
  const groupPrices = (group?.rows || []).map((row: any) => Number(row.normalized_price ?? row.unit_price ?? row.price)).filter((price: number) => Number.isFinite(price) && price > 0);
  const otherUnits = units
    .filter((entry) => entry !== unit)
    .map((entry) => ({ unit: entry, purchases: Number(byUnit[entry]?.purchases || 0) }))
    .sort((a, b) => b.purchases - a.purchases || a.unit.localeCompare(b.unit));
  if (selected) {
    return {
      unit,
      purchases: Number(selected.purchases || 0),
      pricedPurchases: Number(selected.priced_purchases ?? selected.purchases ?? 0),
      minPrice: selected.min_price ?? null,
      maxPrice: selected.max_price ?? null,
      avgPrice: selected.avg_price ?? null,
      dominantUnit,
      dominantUnitTied,
      tiedUnits: dominantUnitTied ? tiedUnits : [],
      otherUnits,
    };
  }
  if (group) {
    return {
      unit,
      purchases: group.rows.length,
      pricedPurchases: groupPrices.length,
      minPrice: groupPrices.length ? Math.min(...groupPrices) : null,
      maxPrice: groupPrices.length ? Math.max(...groupPrices) : null,
      avgPrice: groupPrices.length ? groupPrices.reduce((sum: number, price: number) => sum + price, 0) / groupPrices.length : null,
      dominantUnit,
      dominantUnitTied,
      tiedUnits: dominantUnitTied ? tiedUnits : [],
      otherUnits,
    };
  }
  return { unit, purchases: 0, pricedPurchases: 0, minPrice: null, maxPrice: null, avgPrice: null, dominantUnit, dominantUnitTied, tiedUnits: dominantUnitTied ? tiedUnits : [], otherUnits };
}

export function catalogPageMetaText(meta: any, returned: number, page = 1, pageSize = 50): string {
  if (!meta || typeof meta.total !== "number") return `${returned} prodotti caricati`;
  const start = returned ? (page - 1) * pageSize + 1 : 0;
  const end = returned ? (page - 1) * pageSize + returned : 0;
  const poolTotal = meta.pool_total ?? meta.total;
  const truncated = Boolean(meta.fetch_truncated || meta.truncated || meta.pool_truncated);
  // `total` è il pool caricato/deduplicato, non necessariamente l'archivio:
  // con fetch troncato è un minimo dichiarato, mai un totale esatto.
  let text = truncated
    ? `Prodotti ${start}–${end} di almeno ${poolTotal} nel pool caricato`
    : `Prodotti ${start}–${end} di ${poolTotal} nel pool`;
  if (typeof meta.central_total === "number" && meta.central_total !== poolTotal) {
    text += ` · totale centrale dichiarato ${meta.central_total}`;
  }
  if (truncated) {
    text += ` · fetch centrale troncato${meta.fetch_limit ? ` a ${meta.fetch_limit}` : ""}: altri prodotti oltre il pool, restringi la ricerca`;
  } else if (meta.has_more) text += " · altre voci nel pool caricato";
  if (meta.total_basis === "pool_before_legacy_page_grouping") {
    text += " · totale pool prima del raggruppamento legacy: la pagina può mostrare meno voci";
  } else if (meta.total_basis === "pool_after_dedupe_before_page_shape") {
    text += " · totale pool dopo deduplica, prima della forma pagina";
  } else if (meta.total_basis === "online_page_only") {
    text += " · totale archivio non dichiarato online";
  } else if (meta.total_basis) {
    text += " · base totale pool dichiarata dal backend";
  }
  if (typeof meta.limit === "number" && typeof meta.returned === "number") {
    text += ` · caricate ${meta.returned} voci (limite richiesta ${meta.limit})`;
  }
  return text;
}

export function productCheckboxLabel(item: any): string {
  const name = item?.nome_canonico || item?.canonical_name || "prodotto";
  const parts = [`Seleziona ${name} per unire`];
  const unit = productUnitOf(item);
  if (unit) parts.push(`unità ${unit}`);
  if (item?.categoria) parts.push(`categoria ${item.categoria}`);
  const brand = item?.marca || item?.recognition?.brand;
  if (brand) parts.push(`marca ${brand}`);
  const status = item?.status || item?.product_status || item?.identity?.product_status;
  if (status && status !== "active") parts.push(`stato ${status === "archived" ? "archiviato" : status}`);
  if (item?.identity && isIdentityVisible(item.identity)) {
    parts.push(identityStateLabelFor(item.identity).toLowerCase());
  }
  const uuid = item?.product_uuid || item?.uuid || item?.identity?.product_uuid || item?.identity?.candidate_product_uuid;
  if (uuid) parts.push(`riferimento ${String(uuid).slice(-6)}`);
  else if (item?.product_id || item?.id) parts.push(`riferimento ${item.product_id || item.id}`);
  return parts.join(", ");
}

const DAY_MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"];
export function fullDayLabel(iso: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ""));
  if (!match) return String(iso || "");
  const month = DAY_MONTHS[Number(match[2]) - 1];
  return month ? `${Number(match[3])} ${month} ${match[1]}` : String(iso);
}

export function searchOrderingLabel(source: any): string {
  const ordering = source?.ordering || source?.identity?.ordering;
  const mode = source?.mode || source?.identity?.mode;
  if (ordering === "reliable_tiers_first_diversified_by_supplier_within_tier" ||
      ordering === "reliable_first_then_supplier_diversified" ||
      ordering === "reliable_tiers_first") {
    return "affidabili prima per tier, diversificazione fornitori dentro ogni tier (backend)";
  }
  if (ordering === "legacy_date_diversified_by_supplier" || ordering === "legacy_supplier_diversified") {
    return "legacy: data diversificata per fornitore (backend)";
  }
  if (ordering) return "ordinamento dichiarato dal backend";
  if (mode === "on") return "affidabili prima per tier, diversificazione fornitori dentro ogni tier (backend)";
  if (mode === "shadow") return "legacy invariato: data diversificata per fornitore (backend); anteprima separata";
  if (mode === "off") return "legacy: data diversificata per fornitore (backend)";
  return "ordinamento backend non dichiarato";
}

export function identityCandidateCapText(source: any): string {
  const identity = source?.identity || source || {};
  const get = (key: string) => source?.[key] ?? identity[key];
  const parts: string[] = [];
  const candidatesReturned = get("identity_candidates_returned");
  const candidatesLimit = get("identity_candidate_limit");
  if (candidatesReturned != null || candidatesLimit != null) {
    const totalInScan = get("identity_candidates_total_in_scan");
    parts.push(
      `candidati identità ${candidatesReturned ?? "?"}${totalInScan != null ? ` di ${totalInScan} nella scansione` : ""} (max ${candidatesLimit ?? "non dichiarato"}${get("identity_candidates_truncated") ? ", troncati: altri oltre il cap" : ", non troncati"})`,
    );
  }
  const scanLimit = get("identity_candidate_scan_limit");
  if (scanLimit != null || get("identity_candidate_scan_truncated") != null) {
    parts.push(
      `scansione candidati max ${scanLimit ?? "non dichiarato"}${get("identity_candidate_scan_truncated") ? " (troncata: scansione incompleta)" : " (non troncata)"}`,
    );
  }
  const rowsReturned = get("identity_candidate_rows_returned");
  const rowsLimit = get("identity_candidate_rows_limit");
  if (rowsReturned != null || rowsLimit != null) {
    const fetched = get("identity_candidate_rows_fetched");
    parts.push(
      `righe identità restituite ${rowsReturned ?? "?"}${fetched != null ? ` (lette ${fetched})` : ""} (max ${rowsLimit ?? "non dichiarato"}${get("identity_candidate_rows_truncated") ? ", troncate: altre oltre il cap" : ", non troncate"})`,
    );
  }
  const prefilter = get("identity_candidate_prefilter");
  if (prefilter) {
    parts.push(prefilter === "first_token_or_exact_supplier_code"
      ? "pre-filtro candidati: prima parola o codice fornitore esatto"
      : "pre-filtro candidati dichiarato dal backend");
  }
  const rowsPrefilter = get("identity_candidate_rows_prefilter");
  if (rowsPrefilter) {
    parts.push(rowsPrefilter === "accounting_excluded_sql"
      ? "pre-filtro righe: esclusioni contabili in SQL"
      : "pre-filtro righe dichiarato dal backend");
  }
  return parts.length ? `Cap identità backend: ${parts.join("; ")}.` : "";
}

/**
 * Conteggi ricerca identità senza chiamare "totale" un conteggio affidabile
 * o would-include. Usa solo campi propagati dal backend/online.
 */
export function identitySearchCountsText(payload: any, options: { pageScope?: boolean } = {}): string {
  if (!payload) return "";
  const identity = payload.identity || {};
  const mode = identity.mode || payload.mode;
  if (mode !== "shadow" && mode !== "on") return "";
  const scope = options.pageScope || payload.counts_scope === "returned_page" || identity.counts_scope === "returned_page"
    ? " nella pagina restituita" : "";
  const parts: string[] = [];
  const counts = identity.counts || payload.identity_counts;
  if (counts && typeof counts === "object") {
    const entries = Object.entries(counts).filter(([, n]) => Number(n) > 0);
    if (entries.length) {
      parts.push(`stati identità${scope}: ${entries.map(([state, n]) => `${identityStateLabel(state)} ${n}`).join(" · ")}`);
    }
  }
  const reliableRows = payload.reliable_rows ?? payload.summary_reliable?.rows ??
    (mode === "on" ? payload.summary?.rows : undefined);
  if (mode === "on" && reliableRows != null) parts.push(`${reliableRows} righe affidabili${scope}`);
  const wouldRows = payload.would_include_rows ?? payload.summary_would_include?.rows ??
    payload.preview_would_include_rows ?? identity.preview_would_include_rows;
  if (mode === "shadow" && wouldRows != null) {
    parts.push(`${wouldRows} righe sarebbero incluse in anteprima${scope} (non applicate)`);
  }
  const supplierAll = payload.supplier_count_all ?? (mode === "on" ? undefined : payload.supplier_count);
  const supplierReliable = payload.supplier_count_reliable;
  const supplierWould = payload.supplier_count_would_include;
  if (mode === "on" && supplierReliable != null) {
    parts.push(`${supplierReliable} fornitori affidabili${scope}${supplierAll != null ? ` su ${supplierAll} fornitori complessivi` : ""}`);
  } else if (mode === "shadow" && supplierWould != null) {
    parts.push(`${supplierAll ?? payload.supplier_count ?? "?"} fornitori legacy${scope}; in anteprima sarebbero ${supplierWould} fornitori (non applicati)`);
  } else if (supplierAll != null) {
    parts.push(`${supplierAll} fornitori${scope}`);
  }
  return parts.join(" · ");
}

export function supplierCodesInlineText(codes: any): string {
  if (!codes) return "";
  const list = Array.isArray(codes) ? codes : [codes];
  return list.map((entry: any) => typeof entry === "string" ? entry : entry?.code || "").filter(Boolean).join(", ");
}

function validityRangeText(value: IdentityAlias | IdentitySupplierCode): string {
  const from = value.valid_from || value.validity_from || value.from_date || value.starts_at || value.effective_from;
  const to = value.valid_to || value.valid_until || value.validity_to || value.to_date || value.ends_at || value.effective_to;
  if (from && to) return `valido dal ${from} al ${to}`;
  if (from) return `valido dal ${from}`;
  if (to) return `valido fino al ${to}`;
  return "";
}

export function aliasValidityLabel(alias: IdentityAlias | IdentitySupplierCode): string {
  const validity = alias.validity_state || alias.validity_status || alias.validity;
  const range = validityRangeText(alias);
  let state = "";
  if (validity === "future_and_expired") {
    state = "finestra di validità incoerente (futuro e scaduto) · da verificare";
  } else if (validity === "rejected") {
    state = "rifiutato · da verificare";
  } else if (validity === "invalid_status") {
    state = "stato alias non valido · da verificare";
  } else if (alias.expired || validity === "expired" || alias.status === "expired" || alias.state === "expired") {
    state = "scaduto · da verificare";
  } else if (
    alias.future ||
    alias.not_yet_valid ||
    validity === "future" ||
    validity === "not_yet_valid" ||
    alias.status === "future" ||
    alias.state === "future"
  ) {
    state = "non ancora valido · da verificare";
  } else if (validity === "superseded" || alias.status === "superseded" || alias.state === "superseded") {
    state = "sostituito · da verificare";
  } else if (validity === "valid" || validity === "current") {
    state = "validità corrente";
  }
  if (state && range) return `${state} · ${range}`;
  return state || range || "validità non dichiarata";
}

export function aliasStatusLabel(alias: IdentityAlias): string {
  const status = alias.status || alias.state;
  const validity = aliasValidityLabel(alias);
  const statusText = status ? identityStateLabel(status) : "Stato non dichiarato";
  // Se lo stato è già expired/future/superseded, la validità lo ripete:
  // mantieni una sola qualifica, più l'intervallo se presente.
  if (status && ["expired", "future", "not_yet_valid", "superseded"].includes(status)) {
    const range = validityRangeText(alias);
    return range ? `${statusText} · ${range}` : statusText;
  }
  return `${statusText} · ${validity}`;
}

export function supplierCodeLabel(entry: IdentitySupplierCode | string): string {
  if (typeof entry === "string") return entry;
  if (!entry?.code) return "";
  const parts = [`codice ${entry.code}`];
  if (entry.supplier_name) parts.push(`fornitore ${entry.supplier_name}`);
  const status = entry.status || entry.state;
  if (status) parts.push(identityStateLabel(status));
  const validity = aliasValidityLabel(entry);
  if (validity && !(status && ["expired", "future", "not_yet_valid", "superseded"].includes(status))) {
    parts.push(validity);
  } else if (status && ["expired", "future", "not_yet_valid", "superseded"].includes(status)) {
    const range = validityRangeText(entry);
    if (range) parts.push(range);
  }
  return parts.join(" · ");
}

export function identitySupplierCodesText(identity?: ProductIdentity | null): string {
  return (identity?.supplier_codes || []).map(supplierCodeLabel).filter(Boolean).join("; ");
}

export function aliasDetailText(alias: IdentityAlias): string {
  const parts = [alias.description || "Alias senza descrizione"];
  parts.push(alias.scope === "supplier" ? `fornitore ${alias.supplier_name || "non dichiarato"}` : "globale");
  parts.push(aliasStatusLabel(alias));
  if (alias.supplier_code) {
    parts.push(
      supplierCodeLabel({
        code: alias.supplier_code,
        supplier_name: alias.scope === "supplier" ? alias.supplier_name : null,
        status: alias.status,
        state: alias.state,
        validity_status: alias.validity_status,
        validity_state: alias.validity_state,
        validity: alias.validity,
        valid_from: alias.valid_from,
        valid_to: alias.valid_to,
        valid_until: alias.valid_until,
        validity_from: alias.validity_from,
        validity_to: alias.validity_to,
        from_date: alias.from_date,
        to_date: alias.to_date,
        starts_at: alias.starts_at,
        ends_at: alias.ends_at,
        effective_from: alias.effective_from,
        effective_to: alias.effective_to,
        expired: alias.expired,
        future: alias.future,
        not_yet_valid: alias.not_yet_valid,
      }),
    );
  }
  return parts.join(" · ");
}

export function productUnitOf(item: any): string {
  return String(
    item?.price_unit || item?.unit || item?.unita_base || item?.normalized_unit || item?.base_unit || item?.identity?.unit || "",
  );
}

export function normalizeUnitLabel(unit?: string | null): string {
  return String(unit || "").trim().toLowerCase().replace(/^€\s*\/\s*/, "").replace(/\s+/g, "");
}

export function historyUnitOf(row: any): string {
  return String(row?.normalized_unit || row?.price_unit || row?.unit || row?.original_unit || "");
}

export function groupProductHistoryByUnit<T = any>(history: T[] | undefined): Array<{ unit: string; rows: T[] }> {
  const groups = new Map<string, T[]>();
  for (const row of history || []) {
    const unit = historyUnitOf(row) || "unità non dichiarata";
    const rows = groups.get(unit) || [];
    rows.push(row);
    groups.set(unit, rows);
  }
  return [...groups.entries()].map(([unit, rows]) => ({ unit, rows }));
}

export function productDetailUrl(name: string, productUuid?: string | null): string {
  return `/central/products/${encodeURIComponent(name)}${productUuid ? `?product_uuid=${encodeURIComponent(productUuid)}` : ""}`;
}

function detailProductUuid(detail: any): string {
  return String(
    detail?.product_uuid ||
      detail?.uuid ||
      detail?.identity?.product_uuid ||
      detail?.product?.product_uuid ||
      detail?.product?.uuid ||
      "",
  );
}

function detailUnit(detail: any): string {
  return productUnitOf(detail?.product || detail) || productUnitOf(detail);
}

/**
 * Seleziona un solo dettaglio: UUID esatto se disponibile, altrimenti unità
 * esatta solo se univoca. Non somma mai alias, omonimi o unità diverse.
 */
export function selectProductDetail<T = any>(
  details: T[] | undefined,
  options: { productUuid?: string | null; unit?: string | null } = {},
): T | undefined {
  const candidates = (details || []).filter(Boolean);
  if (!candidates.length) return undefined;
  if (options.productUuid) {
    const exact = candidates.filter((detail: any) => detailProductUuid(detail) === options.productUuid);
    if (!exact.length) return undefined;
    if (options.unit) {
      const byUnit = exact.filter((detail: any) => normalizeUnitLabel(detailUnit(detail)) === normalizeUnitLabel(options.unit));
      if (byUnit.length === 1) return byUnit[0];
      if (byUnit.length > 1) return undefined;
    }
    return exact.length === 1 ? exact[0] : undefined;
  }
  if (options.unit) {
    const byUnit = candidates.filter((detail: any) => normalizeUnitLabel(detailUnit(detail)) === normalizeUnitLabel(options.unit));
    if (byUnit.length === 1) return byUnit[0];
    if (byUnit.length > 1) return undefined;
  }
  return candidates.length === 1 ? candidates[0] : undefined;
}

export function invoiceIdentityToReview(invoice: any, mode?: string | null): boolean {
  if (!invoice || mode === "off") return false;
  const effectiveMode = mode || invoice.identity?.mode;
  if (effectiveMode !== "shadow" && effectiveMode !== "on") return false;
  const registerIdentity = invoice.identity ? { ...invoice.identity, mode: invoice.identity.mode || effectiveMode } : null;
  const reviewRowsDeclared = Number(invoice.identity_review_rows ?? invoice.identity_to_review_rows ?? registerIdentity?.needs_review_rows ?? 0);
  if (!reviewRowsDeclared && registerIdentity &&
      (isMultiProductReliable(registerIdentity) || isMultiProductPreview(registerIdentity) ||
       (registerIdentity.state === "mixed_reliable" && registerIdentity.reliable) ||
       (registerIdentity.state === "mixed_preview" && registerIdentity.would_include_in_on))) {
    return false;
  }
  if (invoice.identity && isIdentityToReview({ ...invoice.identity, mode: invoice.identity.mode || effectiveMode })) {
    return true;
  }
  const stateCounts = invoice.identity_states || invoice.identity_state_counts;
  if (stateCounts && typeof stateCounts === "object") {
    for (const [state, count] of Object.entries(stateCounts)) {
      if (!Number(count)) continue;
      if (["mixed_reliable", "mixed_preview", "multi_product_reliable", "multi_product_preview", "confirmed"].includes(state)) continue;
      if (state === "auto_high") {
        // Applicato affidabile in on / would-include shadow coerente: no.
        // Shadow proposto senza would-include: da verificare.
        if (!((effectiveMode === "on" && invoice.identity?.reliable) ||
              (effectiveMode === "shadow" && invoice.identity?.would_include_in_on))) return true;
        continue;
      }
      if (identityStatesToReview({ [state]: Number(count) })) return true;
      if (["unknown", "provisional", "legacy", "mixed", "archived"].includes(state)) return true;
    }
  }
  const counts = [
    invoice.identity_review_rows,
    invoice.identity_to_review_rows,
    invoice.review_identity_rows,
    invoice.identity_review_count,
    invoice.identity_excluded_rows,
    invoice.excluded_identity_rows,
  ];
  if (counts.some((count) => Number(count) > 0)) return true;
  if (invoice.has_identity_to_review || invoice.identity_to_review || invoice.identity_review) return true;
  const nested = invoice.rows || invoice.items || invoice.products || invoice.movements || invoice.lines || [];
  return Array.isArray(nested) && nested.some((row: any) =>
    row?.identity ? isIdentityToReview({ ...row.identity, mode: row.identity.mode || effectiveMode }) : false,
  );
}

export function orderRowKey(item: any, fallback = ""): string {
  const base =
    item?.key ||
    item?.original_key ||
    item?.product_uuid ||
    item?.identity?.product_uuid ||
    item?.code ||
    item?.article ||
    item?.description ||
    item?.canonical_name ||
    fallback;
  const unit = item?.unit || item?.um || item?.normalized_unit || item?.price_unit || "";
  const code = item?.code || "";
  return [base, code, unit].filter(Boolean).join("|");
}

export function visiblePage<T>(rows: T[], limit: number): T[] {
  return rows.slice(0, Math.max(0, limit));
}

export function nextVisibleLimit(current: number, total: number, step = 200): number {
  return Math.min(total, current + step);
}

export function payloadLimitText(source: any): string {
  if (!source || typeof source !== "object") return "";
  const pagination = source.pagination || source.page_info || source.meta?.pagination;
  const limits = source.limits || source.meta?.limits;
  const truncated = Boolean(
    source.truncated || source.is_truncated || source.rows_truncated ||
    source.suppliers_truncated || source.checks?.truncated ||
    source.checks?.rows_truncated || pagination?.truncated ||
    pagination?.has_more || source.has_more || limits?.truncated,
  );
  const limit = source.limit ?? source.row_limit ?? source.max_rows ??
    source.checks?.limit ?? source.checks?.row_limit ??
    pagination?.limit ?? pagination?.page_size ?? limits?.limit ?? limits?.max_rows;
  const total = source.total_rows ?? source.total ?? pagination?.total ?? pagination?.total_rows ?? limits?.total;
  const returned = source.returned_rows ?? source.returned ?? pagination?.returned ?? pagination?.count;
  if (truncated || pagination || limits || limit != null) {
    const bits = [
      returned != null && total != null ? `caricate ${returned} di ${total} righe` : null,
      limit != null ? `limite backend ${limit}` : null,
      truncated ? "payload troncato/paginato dal backend: export limitato alle righe caricate" : "limite backend dichiarato",
    ].filter(Boolean);
    return bits.join(", ");
  }
  return "backend senza paginazione/limiti dichiarati: intero ambito caricato";
}

export function exportLimitText(source: any): string {
  const text = payloadLimitText(source);
  if (/troncato|paginato/.test(text)) return `dati sorgente ${text}`;
  if (/limite backend/.test(text)) return text;
  return "nessun limite frontend: export di tutte le righe filtrate caricate (backend senza paginazione dichiarata)";
}

export function supplierMatrixKey(supplier: { supplier_id?: number | string; supplier?: string; unit?: string }): string {
  return `${supplier.supplier_id ?? supplier.supplier ?? ""}|${supplier.unit || ""}`;
}

export function buildSupplierDateMatrix<T extends { date: string }>(
  suppliers: Array<{ supplier_id?: number | string; supplier?: string; unit?: string; points: T[] }>,
): Map<string, Map<string, T[]>> {
  const matrix = new Map<string, Map<string, T[]>>();
  for (const supplier of suppliers) {
    const byDate = new Map<string, T[]>();
    for (const point of supplier.points) {
      const points = byDate.get(point.date) || [];
      points.push(point);
      byDate.set(point.date, points);
    }
    matrix.set(supplierMatrixKey(supplier), byDate);
  }
  return matrix;
}

export function autocompleteKeyAction(options: {
  key: string;
  visible: boolean;
  length: number;
  activeIndex: number;
}): { handled: boolean; nextIndex: number; open?: boolean } {
  const { key, visible, length, activeIndex } = options;
  // Home/End muovono il cursore nel campo se la lista è chiusa: intercettarle
  // solo quando la listbox è aperta.
  if ((key === "Home" || key === "End") && !visible) return { handled: false, nextIndex: activeIndex };
  if (["ArrowDown", "ArrowUp", "Home", "End"].includes(key) && length > 0) {
    return { handled: true, nextIndex: nextListIndex(activeIndex, length, key), open: true };
  }
  return { handled: false, nextIndex: activeIndex };
}
