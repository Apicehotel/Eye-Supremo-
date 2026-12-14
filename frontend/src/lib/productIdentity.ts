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
  product_id?: number | null;
  product_uuid?: string | null;
  canonical_name?: string | null;
  reliable?: boolean | null;
  applied?: boolean;
  excluded_are_preview?: boolean;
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
  fallback?: string;
};

const STATE_LABELS: Record<string, string> = {
  confirmed: "Confermato",
  auto_high: "Automatico affidabile",
  suggested: "Suggerito · da verificare",
  suggested_high: "Suggerito · da verificare",
  suggested_medium: "Suggerito · da verificare",
  suggested_low: "Suggerito · da verificare",
  variant_candidate: "Possibile variante",
  conflict: "Conflitto identità",
  rejected: "Collegamento rifiutato",
  legacy_unknown: "Legacy non verificato",
  unknown: "Senza identità verificata",
  unmatched: "Senza identità verificata",
  provisional: "Provvisorio",
  legacy: "Legacy",
  active: "Attivo",
  merged: "Fuso in altro prodotto",
  archived: "Archiviato",
};

const REASON_LABELS: Record<string, string> = {
  identity_suggested: "identità suggerita",
  identity_unknown: "identità ignota",
  identity_legacy_unknown: "legacy non verificato",
  identity_conflict: "conflitto identità",
  identity_rejected: "collegamento rifiutato",
  identity_other_product: "altro prodotto/variante",
  unit_incompatible: "unità incompatibile",
  central_identity_unverified: "centrale per nome non verificato",
  invalid_price: "prezzo non valido",
};

export function identityStateLabel(state?: string | null): string {
  if (!state) return "Identità non disponibile";
  return STATE_LABELS[state] || state;
}

export function identityModeLabel(mode?: string | null): string {
  if (mode === "on") return "Identità attiva";
  if (mode === "shadow") return "Anteprima identità · numeri invariati";
  if (mode === "off") return "Identità disattivata · comportamento legacy";
  return "Identità non disponibile";
}

export function exclusionReasonLabel(reason: string): string {
  return REASON_LABELS[reason] || reason;
}

export function identityTone(identity?: ProductIdentity | null): "ok" | "warn" | "bad" | "neutral" {
  const state = identity?.state || identity?.identity_state;
  if (state === "confirmed" || state === "auto_high") return "ok";
  if (state === "conflict" || state === "rejected") return "bad";
  if (state === "suggested" || state === "unknown" || state === "legacy_unknown" || state === "provisional") return "warn";
  return "neutral";
}

export function formatEuro(value?: number | null): string {
  if (value == null || Number.isNaN(Number(value))) return "—";
  return Number(value).toLocaleString("it-IT", { style: "currency", currency: "EUR" });
}

export function identitySummaryText(identity?: ProductIdentity | null): string {
  if (!identity) return "";
  const reliability = identity.reliability || identity;
  const parts: string[] = [identityModeLabel(identity.mode)];
  if (reliability.included_rows != null) {
    parts.push(`${reliability.included_rows} righe affidabili`);
  }
  if (reliability.reliable_percent_rows != null) {
    parts.push(`${Number(reliability.reliable_percent_rows).toLocaleString("it-IT", { maximumFractionDigits: 1 })}% righe`);
  }
  if (reliability.excluded_rows) {
    const preview = identity.mode === "shadow" || reliability.excluded_are_preview;
    parts.push(
      `${preview ? "escluderebbe" : "escluse"} ${reliability.excluded_rows} righe (${formatEuro(reliability.excluded_absolute_spend_eur)})`,
    );
  }
  if (identity.open_review_cases) {
    parts.push(`${identity.open_review_cases} casi da verificare`);
  }
  return parts.join(" · ");
}

export function excludedSummaryText(identity?: ProductIdentity | null): string {
  const reliability = identity?.reliability || identity;
  if (!reliability?.excluded?.length) return "";
  return reliability.excluded
    .map((item) => `${exclusionReasonLabel(item.reason)}: ${item.rows || 0} righe · ${formatEuro(item.absolute_spend_eur ?? item.spend_eur)}`)
    .join(" · ");
}

export function isIdentityToReview(identity?: ProductIdentity | null): boolean {
  if (!identity) return false;
  const state = identity.state || identity.identity_state;
  return ["suggested", "unknown", "unmatched", "conflict", "legacy_unknown", "provisional"].includes(String(state || ""));
}

export function stableConfigFor(
  configs: Record<string, any>,
  item: { product_uuid?: string | null; uuid?: string | null; nome_canonico?: string; canonical_name?: string },
): any {
  const uuid = item.product_uuid || item.uuid;
  if (uuid && configs[`product:${uuid}`]) return configs[`product:${uuid}`];
  const name = item.nome_canonico || item.canonical_name;
  return name ? configs[name] : undefined;
}

export function stableTrackingFor(
  tracking: Record<string, any>,
  item: { product_uuid?: string | null; uuid?: string | null; nome_canonico?: string; canonical_name?: string },
): boolean {
  const uuid = item.product_uuid || item.uuid;
  if (uuid) {
    const stable = tracking[`product:${uuid}`];
    if (typeof stable === "boolean") return stable;
    if (stable && typeof stable === "object") return Boolean(stable.enabled);
  }
  const name = item.nome_canonico || item.canonical_name;
  const legacy = name ? tracking[name] : undefined;
  return typeof legacy === "boolean" ? legacy : Boolean(legacy?.enabled);
}
