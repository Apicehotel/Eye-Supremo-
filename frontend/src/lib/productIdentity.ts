export type IdentityMode = "off" | "shadow" | "on";

export type IdentityExcluded = {
  reason: string;
  rows?: number;
  spend_eur?: number;
  absolute_spend_eur?: number;
};

export type ProductIdentity = {
  mode?: IdentityMode | string;
  state?: string | null;
  identity_state?: string | null;
  band?: string | null;
  product_id?: number | null;
  product_uuid?: string | null;
  canonical_name?: string | null;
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
  supplier_codes?: Array<{ code?: string | null; supplier_name?: string | null; status?: string }>;
  aliases?: Array<{
    description?: string;
    scope?: string;
    supplier_name?: string | null;
    supplier_code?: string | null;
    status?: string;
  }>;
  reliability?: ProductIdentity;
  source?: string;
  fallback?: string | boolean | null;
  fallback_unverified?: boolean;
  unverified_fallback?: boolean;
};

const STATE_LABELS: Record<string, string> = {
  confirmed: "Confermato",
  auto_high: "Automatico affidabile",
  suggested: "Suggerito · da verificare",
  suggested_high: "Suggerito · da verificare",
  suggested_medium: "Suggerito · da verificare",
  suggested_low: "Suggerito · da verificare",
  variant_candidate: "Possibile variante · da verificare",
  conflict: "Conflitto identità · da verificare",
  identity_conflict: "Conflitto identità · da verificare",
  rejected: "Collegamento rifiutato",
  legacy_unknown: "Legacy non verificato",
  unknown: "Senza identità verificata",
  unmatched: "Senza identità verificata",
  provisional: "Provvisorio · da verificare",
  legacy: "Legacy",
  active: "Attivo",
  merged: "Fuso in altro prodotto",
  archived: "Archiviato · identità non utilizzabile",
  identity_archived: "Archiviato · identità non utilizzabile",
  identity_suggested: "Suggerito · da verificare",
  identity_unknown: "Senza identità verificata",
  identity_legacy_unknown: "Legacy non verificato",
  identity_rejected: "Collegamento rifiutato",
  central_identity_unverified: "Fallback centrale non verificato",
};

const REASON_LABELS: Record<string, string> = {
  identity_suggested: "identità suggerita",
  identity_unknown: "identità ignota",
  identity_legacy_unknown: "legacy non verificato",
  identity_conflict: "conflitto identità",
  identity_rejected: "collegamento rifiutato",
  identity_archived: "prodotto archiviato",
  archived: "prodotto archiviato",
  identity_other_product: "altro prodotto/variante",
  unit_incompatible: "unità incompatibile",
  central_identity_unverified: "fallback centrale per nome non verificato",
  invalid_price: "prezzo non valido",
};

export function identityStateLabel(state?: string | null): string {
  if (!state) return "Identità non disponibile";
  return STATE_LABELS[state] || state;
}

export function identityDisplayState(identity?: ProductIdentity | null): string | null {
  if (!identity) return null;
  if (
    identity.archived ||
    identity.identity_archived ||
    identity.product_status === "archived" ||
    identity.state === "archived" ||
    identity.state === "identity_archived" ||
    identity.identity_state === "archived" ||
    identity.identity_state === "identity_archived" ||
    identity.exclusion_reason === "identity_archived"
  ) {
    return "archived";
  }
  return identity.identity_state || identity.state || identity.band || null;
}

export function identityStateLabelFor(identity?: ProductIdentity | null): string {
  return identityStateLabel(identityDisplayState(identity));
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

export function identityTone(identity?: ProductIdentity | null): "ok" | "warn" | "bad" | "neutral" {
  if (!identity || identity.mode === "off") return "neutral";
  const reliability = identity.reliability || identity;
  const state = identityDisplayState(identity);
  if (state === "conflict" || state === "identity_conflict" || state === "rejected" || state === "archived") return "bad";
  if ((reliability.excluded_rows || 0) > 0 || hasUnverifiedFallback(identity)) return "warn";
  if (
    state === "suggested" ||
    state?.startsWith("suggested") ||
    state === "unknown" ||
    state === "unmatched" ||
    state === "legacy_unknown" ||
    state === "provisional" ||
    state === "variant_candidate"
  ) {
    return "warn";
  }
  if (state === "confirmed" || state === "auto_high") return identity.mode === "on" ? "ok" : "warn";
  return identity.mode === "shadow" ? "warn" : "neutral";
}

export function formatEuro(value?: number | null): string {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return Number(value).toLocaleString("it-IT", { style: "currency", currency: "EUR" });
}

export function identityReliabilityLabel(identity?: ProductIdentity | null): string {
  if (!isIdentityVisible(identity)) return "";
  const wouldInclude = identity?.would_include_in_on ?? identity?.would_be_reliable;
  if (identity?.mode === "shadow") {
    if (wouldInclude === true) return "sarebbe inclusa se l’identità fosse attiva";
    if (wouldInclude === false) return "non sarebbe inclusa se l’identità fosse attiva";
    return "inclusione solo dichiarata in anteprima";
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

export function isIdentityToReview(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode === "off") return false;
  const state = identityDisplayState(identity);
  return [
    "suggested",
    "suggested_high",
    "suggested_medium",
    "suggested_low",
    "variant_candidate",
    "unknown",
    "unmatched",
    "conflict",
    "identity_conflict",
    "legacy_unknown",
    "provisional",
    "archived",
    "identity_archived",
    "central_identity_unverified",
  ].includes(String(state || "")) || hasUnverifiedFallback(identity);
}

export function exportScopeText(scope: string, filters: Array<string | null | undefined>): string {
  const active = filters.map((filter) => filter?.trim()).filter(Boolean);
  return active.length ? `${scope} · filtri applicati: ${active.join(" · ")}` : `${scope} · nessun filtro applicato`;
}

export function identityCsvHeaders(visible: boolean): string[] {
  return visible
    ? ["Prodotto canonico identità", "Stato identità", "Affidabilità identità", "UUID prodotto", "Modalità identità", "Esclusioni identità"]
    : [];
}

export function identityCsvValues(
  item: { canonical_name?: string | null; product_uuid?: string | null; identity?: ProductIdentity | null },
  aggregate?: ProductIdentity | null,
): string[] {
  const identity = item.identity;
  if (!isIdentityVisible(identity) && !isIdentityVisible(aggregate)) return [];
  const mode = identity?.mode || aggregate?.mode || "";
  return [
    item.canonical_name || identity?.canonical_name || "",
    identity ? identityStateLabelFor(identity) : "",
    identity ? identityReliabilityLabel({ ...identity, mode: identity.mode || mode }) : "",
    item.product_uuid || identity?.product_uuid || "",
    identityModeLabel(mode),
    excludedSummaryText(aggregate || identity),
  ];
}

export function supplierIdentityCheckboxVisible(options: {
  sheet: boolean;
  tab: string;
  mode?: string | null;
}): boolean {
  return options.sheet && (options.mode === "shadow" || options.mode === "on") &&
    ["deliveries", "movements", "summary", "prices"].includes(options.tab);
}

export function nextListIndex(current: number, length: number, key: string): number {
  if (length <= 0) return -1;
  if (key === "Home") return 0;
  if (key === "End") return length - 1;
  if (key === "ArrowDown" || key === "ArrowRight") return current < 0 ? 0 : (current + 1) % length;
  if (key === "ArrowUp" || key === "ArrowLeft") return current < 0 ? length - 1 : (current - 1 + length) % length;
  return current;
}

export function stableConfigFor(
  configs: Record<string, any>,
  item: { product_uuid?: string | null; uuid?: string | null; nome_canonico?: string; canonical_name?: string },
  mode?: string | null,
): any {
  const uuid = item.product_uuid || item.uuid;
  if (mode !== "off" && uuid && configs[`product:${uuid}`]) return configs[`product:${uuid}`];
  const name = item.nome_canonico || item.canonical_name;
  return name ? configs[name] : undefined;
}

export function stableTrackingFor(
  tracking: Record<string, any>,
  item: { product_uuid?: string | null; uuid?: string | null; nome_canonico?: string; canonical_name?: string },
  mode?: string | null,
): boolean {
  const uuid = item.product_uuid || item.uuid;
  if (mode !== "off" && uuid) {
    const stable = tracking[`product:${uuid}`];
    if (typeof stable === "boolean") return stable;
    if (stable && typeof stable === "object") return Boolean(stable.enabled);
  }
  const name = item.nome_canonico || item.canonical_name;
  const legacy = name ? tracking[name] : undefined;
  return typeof legacy === "boolean" ? legacy : Boolean(legacy?.enabled);
}
