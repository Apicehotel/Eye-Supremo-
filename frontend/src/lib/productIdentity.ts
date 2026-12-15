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
  multi_product_reliable?: boolean;
  multi_product_preview?: boolean;
  mixed?: boolean;
  mixed_reliable?: boolean;
  mixed_preview?: boolean;
  needs_review?: boolean;
  needs_review_rows?: number;
  proposed_key?: string | null;
  proposed_keys?: string[];
  proposed_key_mixed?: boolean;
  proposed_product_uuids?: string[];
  canonical_names?: string[];
  label?: string | null;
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
  producer_mode?: string | null;
  consumer_mode_missing?: boolean;
  mode_mixed?: boolean;
  producer_modes?: string[];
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
  identity_alias_conflict: "Conflitto alias identità · da verificare",
  alias_conflict: "Conflitto alias · da verificare",
  identity_ambiguous_name: "Nome canonico ambiguo (omonimi) · da verificare",
  identity_unconfirmed: "Identità non confermata · da verificare",
  identity_preview_not_applied: "Anteprima identità non applicata",
  invalid_status: "Stato identità non valido · da verificare",
  future_and_expired: "Finestra di validità incoerente · da verificare",
  no_review: "Nessuna verifica identità richiesta",
  review: "Identità da verificare",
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
  identity_alias_conflict: "conflitto alias identità",
  alias_conflict: "conflitto alias",
  identity_unconfirmed: "identità non confermata",
  identity_preview_not_applied: "anteprima identità non applicata",
  code_description_product_mismatch: "codice/descrizione non coerenti col prodotto",
  identity_supplier_mismatch: "fornitore non coerente con l’identità",
  identity_non_product_rows: "righe non prodotto",
  invalid_status: "stato identità non valido",
  future_and_expired: "finestra di validità incoerente",
};

const CODE_WORDS: Record<string, string> = {
  identity: "identità", alias: "alias", supplier: "fornitore", code: "codice",
  product: "prodotto", products: "prodotti", canonical: "canonico", name: "nome",
  confirmed: "confermato", suggested: "suggerito", proposed: "proposto",
  auto: "automatico", high: "alta confidenza", medium: "media confidenza",
  low: "bassa confidenza", unknown: "sconosciuto", unmatched: "senza corrispondenza",
  conflict: "conflitto", rejected: "rifiutato", superseded: "sostituito",
  expired: "scaduto", future: "non ancora valido", valid: "valido",
  validity: "validità", provisional: "provvisorio", legacy: "legacy",
  archived: "archiviato", merged: "fuso", mixed: "misto", multiple: "più",
  candidates: "candidati", candidate: "candidato", variant: "variante",
  other: "altro", unit: "unità", incompatible: "incompatibile",
  central: "centrale", unverified: "non verificato", ambiguous: "ambiguo",
  review: "da verificare", preview: "anteprima", reliable: "affidabile",
  applied: "applicato", not: "non", no: "nessuna", rows: "righe",
  row: "riga", empty: "vuota", description: "descrizione",
  non: "non", including: "incluse", excluded: "escluse", only: "solo",
  movements: "movimenti", movement: "movimento", price: "prezzo",
  lines: "righe", line: "riga", invoice: "fattura", number: "numero",
  distinct: "distinti", articles: "articoli", article: "articolo",
  by: "per", internal: "interna", key: "chiave", all: "tutte",
  with: "con", without: "senza", register: "registro", covers: "copre",
  scope: "ambito", fetched: "scaricate", deduped: "deduplicate",
  before: "prima", limit: "limite", returned: "restituita", page: "pagina",
  full: "intera", cache: "cache", online: "online", gateway: "gateway",
  central_online: "centrale online", mismatch: "non coerente",
  invalid: "non valido", status: "stato", and: "e", or: "o",
  first: "prima", token: "parola", exact: "esatto", accounting: "contabili",
  sql: "SQL", prefilter: "pre-filtro", scan: "scansione", truncated: "troncata",
  total: "totale", pool: "pool", after: "dopo", dedupe: "deduplica",
  shape: "forma", grouping: "raggruppamento", source: "sorgente",
  local: "locale", fallback: "fallback", declared: "dichiarato",
  would: "in anteprima", include: "includerebbe", in: "in", on: "attiva",
  be: "sarebbe", basis: "base", counts: "conteggi", items: "voci",
  articles_scope: "ambito articoli",
};

/** Fallback italiano compositivo: mai un codice snake_case grezzo in UI. */
export function italianCodeLabel(code?: string | null, fallback = "valore dichiarato dal backend"): string {
  if (!code) return fallback;
  const text = String(code).trim();
  if (!text) return fallback;
  if (!/^[a-z0-9]+(_[a-z0-9]+)*$/i.test(text)) return text;
  const words = text.toLowerCase().split("_").map((word) => CODE_WORDS[word] || "dichiarato");
  const label = [...new Set(words)].join(" ");
  return label ? label.charAt(0).toUpperCase() + label.slice(1) : fallback;
}

export function identityStateLabel(state?: string | null): string {
  if (!state) return "Identità non disponibile";
  return STATE_LABELS[state] || italianCodeLabel(state, "Stato identità dichiarato dal backend · da verificare");
}

/**
 * Etichetta conteggi per stato nel contesto modalità: auto_high applicato
 * in `on` non è "proposto da verificare"; in shadow è anteprima non
 * applicata; suggested (anche banda auto_high) resta distinto.
 */
export function identityStateCountLabel(state: string, mode?: string | null): string {
  if (state === "auto_high" || state === "proposed_auto_high" || state === "auto_high_proposed") {
    // Stessa etichetta del badge/dettaglio/CSV: in `on` è automatico
    // affidabile (mai "Confermato", mai proposto da verificare).
    if (mode === "on") return "Automatico affidabile";
    if (mode === "shadow") return "Automatico in anteprima · non applicato";
    return "Automatico proposto · da verificare";
  }
  if (state === "suggested_auto_high" || state === "identity_suggested_auto_high") {
    return "Automatico suggerito · da verificare";
  }
  if (state === "suggested" || state === "identity_suggested") return "Suggerito · da verificare";
  if (state === "confirmed" && mode === "shadow") return "Confermato in anteprima · non applicato";
  // Aggregati misti/multi: la modalità decide se sono affidabili o
  // anteprima, anche se lo stato dichiarato è quello dell'altra modalità.
  if (state === "mixed_reliable" || state === "mixed_preview") {
    return mode === "shadow"
      ? "Confermato/automatico in anteprima · non applicato"
      : mode === "on" ? "Confermato/automatico affidabile" : "Identità mista · da verificare";
  }
  if (state === "multi_product_reliable" || state === "multi_product_preview") {
    return mode === "shadow"
      ? "Più prodotti in anteprima · non applicati"
      : mode === "on" ? "Più prodotti affidabili" : "Più prodotti · da verificare";
  }
  return identityStateLabel(state);
}

export function identityStatesCountText(
  states?: Record<string, number> | null,
  mode?: string | null,
): string {
  return Object.entries(states || {})
    .filter(([, count]) => Number(count) > 0)
    .map(([state, count]) => `${identityStateCountLabel(state, mode)} ${count}`)
    .join(" · ");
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

/**
 * Affidabile applicata (generico, non solo contratto centrale):
 * `reliable=true` da solo non basta. Servono modalità `on`, stato match
 * confirmed/auto_high (l'`identity_state=confirmed` del prodotto non è
 * uno stato match), prodotto attivo/confermato se dichiarati e nessun
 * flag esplicito contrario: `applied=false` o `would_include_in_on=false`
 * o una ragione di esclusione dichiarata rendono la riga non inclusa,
 * anche se `reliable` si dichiara vero.
 */
export function isAppliedReliableIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "on" || identity.reliable !== true) return false;
  if (identity.applied === false || identity.would_include_in_on === false) return false;
  if (identity.exclusion_reason) return false;
  if (identity.exclusion_reason) return false;
  if (identity.identity_state && identity.identity_state !== "confirmed") return false;
  if (identity.product_status && identity.product_status !== "active") return false;
  if (identity.archived || identity.identity_archived) return false;
  if (hasSuggestedState(identity)) return false;
  const candidate = identity.candidate_product_uuid;
  if (candidate && identity.product_uuid && candidate !== identity.product_uuid) return false;
  const matchStates = [
    identity.state, identity.status, identity.match_status,
    identity.match_band, identity.band,
  ].filter((value): value is string => Boolean(value));
  if (matchStates.some((state) => isIdentityReviewState(state))) return false;
  return matchStates.includes("confirmed") || matchStates.includes("auto_high");
}

/** Preview shadow coerente: would-include dichiarato e non applicato. */
export function isPreviewWouldIncludeIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "shadow") return false;
  if (identity.reliable === true || identity.applied === true) return false;
  if (identity.would_include_in_on !== true) return false;
  if (identity.exclusion_reason) return false;
  if (hasSuggestedState(identity)) return false;
  const matchStates = [
    identity.state, identity.status, identity.match_status,
    identity.match_band, identity.band,
  ].filter((value): value is string => Boolean(value));
  return matchStates.includes("confirmed") || matchStates.includes("auto_high");
}

function distinctUuids(values?: Array<string | null | undefined>): string[] {
  return [...new Set((values || []).filter((v): v is string => Boolean(v)))];
}

function aggregateStateKeys(identity?: ProductIdentity | null): string[] {
  return Object.entries(identity?.states || {})
    .filter(([, n]) => Number(n) > 0)
    .map(([k]) => k);
}

/**
 * Coerenza stretta aggregato multi-prodotto: flag/stato dichiarato non
 * basta. Servono >1 UUID distinti, stati (se dichiarati) solo
 * confirmed/auto_high (o mixed/multi coerenti), needs_review 0, nessuna
 * esclusione/review aperta, prodotto non archiviato/provvisorio/legacy.
 * Incoerente => non affidabile/preview: label mista e da verificare.
 */
function multiAggregateCoherent(
  identity: ProductIdentity | null | undefined,
  kind: "reliable" | "preview",
): boolean {
  if (!identity) return false;
  if (Number(identity.needs_review_rows || 0) > 0 || identity.needs_review) return false;
  if (Number(identity.excluded_rows || 0) > 0) return false;
  if (identity.open_review_cases) return false;
  if (identity.archived || identity.identity_archived || identity.product_status === "archived") return false;
  if (identity.identity_state === "provisional" || identity.identity_state === "legacy") return false;
  if (hasSuggestedState(identity)) return false;
  const allowed = kind === "reliable"
    ? ["confirmed", "auto_high", "mixed_reliable", "multi_product_reliable"]
    : ["confirmed", "auto_high", "mixed_preview", "multi_product_preview"];
  const keys = aggregateStateKeys(identity);
  if (keys.length && !keys.every((k) => allowed.includes(k))) return false;
  const raw = identityRawStates(identity);
  if (raw.some((state) => isIdentityReviewState(state))) return false;
  return true;
}

export function isMultiProductIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity) return false;
  const raw = identityRawStates(identity);
  if (raw.includes("multi_product_reliable") || raw.includes("multi_product_preview")) return true;
  if (identity.multi_product || identity.multi_product_reliable || identity.multi_product_preview) return true;
  const uuids = distinctUuids([
    ...(identity.product_uuids || []),
    ...(identity.candidate_product_uuids || []),
    ...(identity.proposed_product_uuids || []),
  ]);
  return uuids.length > 1;
}

export function isMultiProductReliable(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "on" || identity.reliable !== true) return false;
  if (identity.applied === false || identity.would_include_in_on === false) return false;
  if (identity.exclusion_reason) return false;
  if (identity.multi_product_preview && !identity.multi_product_reliable) return false;
  const uuids = distinctUuids(identity.product_uuids);
  const declared = identity.multi_product_reliable === true ||
    identityRawStates(identity).includes("multi_product_reliable") ||
    uuids.length > 1;
  if (!declared || uuids.length < 2) return false;
  return multiAggregateCoherent(identity, "reliable");
}

export function isMultiProductPreview(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode !== "shadow" || identity.would_include_in_on !== true) return false;
  if (identity.reliable === true || identity.applied === true) return false;
  if (identity.exclusion_reason) return false;
  if (identity.multi_product_reliable && !identity.multi_product_preview) return false;
  const uuids = distinctUuids([
    ...(identity.candidate_product_uuids || []),
    ...(identity.proposed_product_uuids || []),
    ...(identity.product_uuids || []),
  ]);
  const declared = identity.multi_product_preview === true ||
    identityRawStates(identity).includes("multi_product_preview") ||
    uuids.length > 1;
  if (!declared || uuids.length < 2) return false;
  return multiAggregateCoherent(identity, "preview");
}

/** Aggregato multi dichiarato ma incoerente: misto da verificare. */
export function isIncoherentMultiProduct(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode === "off") return false;
  const declared = identity.multi_product_reliable || identity.multi_product_preview ||
    identityRawStates(identity).some((state) =>
      state === "multi_product_reliable" || state === "multi_product_preview");
  return Boolean(declared) && !isMultiProductReliable(identity) && !isMultiProductPreview(identity);
}

/**
 * Una proposta (suggested, anche con banda auto_high, oppure auto_high non
 * applicato in `on`) non è mai affidabile. Eccezione preview coerente:
 * shadow confirmed/auto_high would-include è anteprima non applicata, non
 * una proposta esclusa da verificare.
 */
export function isProposedIdentity(identity?: ProductIdentity | null): boolean {
  if (!identity || identity.mode === "off") return false;
  if (isMultiProductReliable(identity) || isMultiProductPreview(identity)) return false;
  if (hasSuggestedState(identity)) return true;
  if (identity.mode === "shadow" && identity.would_include_in_on === true &&
      identity.reliable !== true && hasRawState(identity, ["confirmed", "auto_high"])) {
    return false;
  }
  if (identity.proposed) return true;
  if (hasRawState(identity, ["auto_high"]) && !isAppliedReliableIdentity(identity)) return true;
  const candidate = identity.candidate_product_uuid;
  if (candidate && candidate !== identity.product_uuid && identity.reliable !== true &&
      !(identity.mode === "shadow" && identity.would_include_in_on === true)) return true;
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
  if (isIncoherentMultiProduct(identity)) return "mixed";
  if (identity.identity_state === "provisional") return "provisional";
  if (identity.identity_state === "legacy") return "legacy";
  if (raw.includes("mixed_reliable") || raw.includes("mixed_preview")) {
    // Strict per modalità: affidabile solo in on con reliable, anteprima
    // solo in shadow con would-include; altrimenti mista da verificare.
    if (identity.mode === "on" && identity.reliable === true &&
        identity.applied !== false && identity.would_include_in_on !== false &&
        !identity.exclusion_reason) return "mixed_reliable";
    if (identity.mode === "shadow" && identity.would_include_in_on === true &&
        identity.reliable !== true && identity.applied !== true &&
        !identity.exclusion_reason) return "mixed_preview";
    return "mixed";
  }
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
  if (raw.includes("auto_high") && !isAppliedReliableIdentity(identity)) {
    return identity.mode === "shadow" && identity.would_include_in_on === true
      ? "auto_high"
      : "proposed_auto_high";
  }
  if (raw.includes("central_identity_unverified")) return "central_identity_unverified";
  if (raw.includes("unknown") || raw.includes("unmatched") || raw.includes("identity_unknown")) return "unknown";
  if (raw.includes("legacy_unknown") || raw.includes("identity_legacy_unknown")) return "legacy_unknown";
  if (raw.includes("merged") || raw.includes("identity_merged") || identity.product_status === "merged") return "merged";
  // Lo stato match decide l'etichetta: `identity_state=confirmed` è lo
  // stato del prodotto, non del match. Una riga auto_high reale in `on`
  // (state/match_status/band=auto_high, identity_state=confirmed) è
  // "Automatico affidabile", mai "Confermato".
  return identity.state || identity.status || identity.match_status ||
    identity.band || identity.match_band || identity.identity_state || null;
}

export function identityStateLabelFor(identity?: ProductIdentity | null): string {
  const state = identityDisplayState(identity);
  if (state === "auto_high" && isAppliedReliableIdentity(identity)) return "Automatico affidabile";
  if (state === "auto_high" && identity?.mode === "shadow" && identity.would_include_in_on === true) {
    return "Automatico in anteprima · non applicato";
  }
  if (state === "confirmed" && identity?.mode === "shadow" && identity.would_include_in_on === true) {
    return "Confermato in anteprima · non applicato";
  }
  if ((state === "confirmed" || state === "auto_high") && identity?.producer_mode === "shadow" &&
      identity?.mode === "on" && identity.reliable !== true) {
    return state === "auto_high"
      ? "Automatico in anteprima · non applicato"
      : "Confermato in anteprima · non applicato";
  }
  // Confermato dichiarato ma non incluso (reliable/applied/would falsi o
  // esclusione dichiarata): mai un "Confermato" nudo che sembra applicato.
  // Aggregato catalogo/prodotto confermato in on/shadow coerente escluso:
  // lì reliable/would sono veri per costruzione backend.
  if (state === "confirmed" && identity &&
      (identity.applied === false || identity.would_include_in_on === false ||
       identity.exclusion_reason ||
       (identity.mode === "on" && identity.reliable === false) ||
       (identity.mode === "shadow" && identity.would_include_in_on !== true &&
        identity.reliable !== true && identity.producer_mode !== "on"))) {
    return "Confermato dichiarato · non incluso · da verificare";
  }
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
  if (!reason) return "motivo di esclusione dichiarato dal backend";
  return REASON_LABELS[reason] || italianCodeLabel(reason, "motivo di esclusione dichiarato dal backend").toLowerCase();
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

const KNOWN_NON_REVIEW_STATES = new Set([
  "confirmed", "auto_high", "mixed_reliable", "mixed_preview",
  "multi_product_reliable", "multi_product_preview",
  "active", "valid", "current", "no_review",
]);

export function isIdentityReviewState(state?: string | null): boolean {
  if (!state) return false;
  if (REVIEW_STATES.has(state)) return true;
  // Stato ignoto/non previsto dal contratto: fail-closed, da verificare
  // (mai trattato come affidabile o neutro solo perché sconosciuto).
  return !KNOWN_NON_REVIEW_STATES.has(state) && !(state in STATE_LABELS);
}

export function identityTone(identity?: ProductIdentity | null): "ok" | "warn" | "bad" | "neutral" {
  if (!identity || identity.mode === "off") return "neutral";
  const reliability = identity.reliability || identity;
  const state = identityDisplayState(identity);
  if (state === "conflict" || state === "rejected" || state === "archived") return "bad";
  if (isMultiProductReliable(identity)) return "ok";
  if (isMultiProductPreview(identity)) return "warn";
  if (isIncoherentMultiProduct(identity)) return "warn";
  // suggested/auto_high proposto non è mai "ok": è una proposta da verificare
  // ed esclusa dai confronti finché non è applicata in `on`.
  if (isProposedIdentity(identity) || isIdentityReviewState(state)) return "warn";
  if ((reliability.excluded_rows || 0) > 0 || hasUnverifiedFallback(identity)) return "warn";
  if (state === "mixed_reliable") return "ok";
  if (state === "confirmed" || state === "auto_high") {
    return isAppliedReliableIdentity(identity) ? "ok" : "warn";
  }
  if (state && isIdentityReviewState(state)) return "warn";
  return identity.mode === "shadow" ? "warn" : "neutral";
}

export function formatEuro(value?: number | null): string {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  return Number(value).toLocaleString("it-IT", { style: "currency", currency: "EUR" });
}

export function identityReliabilityLabel(identity?: ProductIdentity | null): string {
  if (!isIdentityVisible(identity)) return "";
  // would_be da solo non è would-include: serve il flag esplicito.
  // Suggested would_be mai include; flag assente = non inclusa.
  const wouldInclude = identity?.would_include_in_on;
  const displayState = identityDisplayState(identity);
  if (displayState === "provisional" || displayState === "legacy") {
    return "candidato non confermato · escluso dai confronti affidabili finché non confermato";
  }
  const suggested = hasSuggestedState(identity);
  if (isIncoherentMultiProduct(identity)) return "aggregato più prodotti incoerente · identità mista da verificare";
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
  if (suggested || (hasRawState(identity, ["auto_high"]) && !isAppliedReliableIdentity(identity))) {
    return "proposta esclusa dai confronti affidabili";
  }
  if (identity?.reliable === true &&
      (identity.applied === false || identity.would_include_in_on === false || identity.exclusion_reason)) {
    return "dichiarata affidabile ma non applicata/inclusa · da verificare";
  }
  if (isAppliedReliableIdentity(identity) || displayState === "mixed_reliable") {
    return "affidabile e inclusa";
  }
  if (identity?.reliable === true) return "dichiarata affidabile ma non inclusa · da verificare";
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
  if (identity.mode === "off") {
    // Off legacy: solo se il payload dichiara una preview would-include
    // (diagnostica) la si dichiara come tale, numeri legacy invariati.
    const previewParts: string[] = [identityModeLabel(identity.mode)];
    if (identity.would_include_rows != null && Number.isFinite(Number(identity.would_include_rows))) {
      previewParts.push(`anteprima dichiarata: includerebbe ${identity.would_include_rows} righe se attivata, numeri legacy invariati`);
    }
    if (identity.would_exclude_rows) {
      previewParts.push(`escluderebbe ${identity.would_exclude_rows} righe se attivata`);
    }
    return previewParts.join(" · ");
  }
  const reliability = identity.reliability || identity;
  const preview = isIdentityPreview(identity);
  const parts: string[] = [identityModeLabel(identity.mode || reliability.mode)];
  const proposed = isProposedIdentity(identity) && identityDisplayState(identity);
  if (proposed) {
    parts.push(`${identityStateLabelFor(identity)} · proposta esclusa dai confronti affidabili`);
  }
  const proposedRows = reliability.suggested_rows ?? reliability.proposed_rows ?? reliability.suggested_auto_high_rows;
  if (proposedRows) {
    parts.push(`${proposedRows} righe suggerite/proposte escluse`);
  }
  const includedRows = preview
    ? reliability.would_include_rows ?? reliability.included_rows
    : reliability.included_rows;
  if (includedRows != null && Number.isFinite(Number(includedRows))) {
    parts.push(
      preview
        ? `includerebbe ${includedRows} righe se attivata`
        : `${includedRows} righe affidabili incluse`,
    );
  } else if (identity.would_include_in_on != null || identity.would_be_reliable != null || identity.reliable != null) {
    const label = identityReliabilityLabel(identity);
    // Niente duplicazione suggested/proposta: già detta sopra.
    if (label && !proposed) parts.push(label);
  }
  if (reliability.reliable_percent_rows != null && Number.isFinite(Number(reliability.reliable_percent_rows))) {
    const percent = Number(reliability.reliable_percent_rows).toLocaleString("it-IT", { maximumFractionDigits: 1 });
    parts.push(preview ? `${percent}% righe sarebbero affidabili` : `${percent}% righe affidabili`);
  }
  const excludedRows = preview
    ? reliability.would_exclude_rows ?? reliability.excluded_rows
    : reliability.excluded_rows;
  if (excludedRows && Number.isFinite(Number(excludedRows))) {
    parts.push(
      `${preview ? "escluderebbe" : "escluse"} ${excludedRows} righe (${formatEuro(reliability.excluded_absolute_spend_eur)})`,
    );
  }
  if (hasUnverifiedFallback(identity)) {
    parts.push(preview ? "fallback non verificato dichiarato" : "attenzione: fallback non verificato");
  }
  if (identity.open_review_cases) {
    parts.push(`${identity.open_review_cases} casi da verificare`);
  }
  const proposedKey = proposedKeyText(identity);
  if (proposedKey) parts.push(proposedKey);
  return parts.join(" · ");
}

/** proposed_key/proposed_keys backend, se presenti, dichiarati in UI. */
export function proposedKeyText(source: any): string {
  if (!source || typeof source !== "object") return "";
  const identity = source.identity && typeof source.identity === "object" ? source.identity : {};
  const keys = [...new Set([
    ...(Array.isArray(source.proposed_keys) ? source.proposed_keys : []),
    ...(Array.isArray(identity.proposed_keys) ? identity.proposed_keys : []),
    source.proposed_key,
    identity.proposed_key,
  ].filter((key): key is string => typeof key === "string" && Boolean(key.trim())))];
  if (!keys.length) return "";
  const mixed = source.proposed_key_mixed || identity.proposed_key_mixed || keys.length > 1;
  return mixed
    ? `chiavi proposte miste: ${keys.join(", ")}`
    : `chiave proposta: ${keys[0]}`;
}

/**
 * Testo dettaglio identità senza duplicazioni: stato una volta,
 * affidabilità una volta (suggested non ripetuto in tre forme).
 */
export function identityDetailText(identity?: ProductIdentity | null): string {
  if (!isIdentityVisible(identity)) return "";
  const parts = [identityStateLabelFor(identity)];
  const reliability = identityReliabilityLabel(identity);
  const stateText = parts[0].toLowerCase();
  if (reliability && !stateText.includes(reliability.toLowerCase())) parts.push(reliability);
  const proposedKey = proposedKeyText(identity);
  if (proposedKey) parts.push(proposedKey);
  return parts.filter(Boolean).join(" · ");
}

export function excludedSummaryText(identity?: ProductIdentity | null): string {
  if (!identity) return "";
  if (identity.mode === "off" && !identity.excluded_are_preview && !identity.reliability?.excluded_are_preview) return "";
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
  // Modalità consumatore assente/non valida con identità dichiarata:
  // fail-closed, da verificare (mai affidabile/preview per deduzione).
  if (identity.mode !== "shadow" && identity.mode !== "on") return true;
  if (isIncoherentMultiProduct(identity)) return true;
  if (isMultiProductReliable(identity) || isMultiProductPreview(identity)) {
    return Boolean(identity.open_review_cases) || Number(identity.needs_review_rows || 0) > 0;
  }
  // Singolo shadow confirmed/auto_high would-include coerente: preview,
  // non review (salvo esclusioni/casi aperti dichiarati).
  if (identity.mode === "shadow" && identity.would_include_in_on === true &&
      identity.reliable !== true && hasRawState(identity, ["confirmed", "auto_high"]) &&
      !hasSuggestedState(identity) && !Number(identity.needs_review_rows || 0) &&
      !Number((identity.reliability || identity).excluded_rows || 0)) {
    return Boolean(identity.open_review_cases);
  }
  // Aggregato registro coerente (anche singolo prodotto): on affidabile o
  // shadow would-include con soli stati confirmed/auto_high non è review.
  const aggregateStates = Object.entries(identity.states || {}).filter(([, n]) => Number(n) > 0).map(([k]) => k);
  const allowedAggregate = identity.mode === "on"
    ? ["confirmed", "auto_high", "mixed_reliable", "multi_product_reliable"]
    : ["confirmed", "auto_high", "mixed_preview", "multi_product_preview"];
  if (aggregateStates.length && aggregateStates.every((k) => allowedAggregate.includes(k)) &&
      ((identity.mode === "on" && identity.reliable === true &&
        identity.applied !== false && identity.would_include_in_on !== false) ||
       (identity.mode === "shadow" && identity.would_include_in_on === true &&
        identity.reliable !== true && identity.applied !== true)) &&
      !identity.exclusion_reason &&
      !Number(identity.needs_review_rows || 0) &&
      !Number((identity.reliability || identity).excluded_rows || 0)) {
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
    // reliable dichiarato ma applied/would falsi o esclusione: incoerente.
    (identity.reliable === true &&
      (identity.applied === false || identity.would_include_in_on === false || Boolean(identity.exclusion_reason))) ||
    // Positivo in shadow senza would-include esplicito: non è preview.
    (identity.mode === "shadow" && identity.would_include_in_on !== true &&
      ["confirmed", "auto_high", "mixed_reliable", "mixed_preview",
       "multi_product_reliable", "multi_product_preview"].includes(identityDisplayState(identity) || "")) ||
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

/**
 * Canonico/UUID sempre qualificati in UI/CSV: applicato affidabile =
 * canonico/UUID; suggested/preview = candidato; altro dichiarato =
 * non applicato. Mai un canonico/UUID nudo per una proposta.
 */
export function identityCanonicalText(item: any, identity?: ProductIdentity | null): string {
  const effective = identity || item?.identity || null;
  if (effective && isMultiProductReliable(effective)) return "più prodotti affidabili";
  if (effective && isMultiProductPreview(effective)) return "più prodotti in anteprima, non applicati";
  if (effective && isIncoherentMultiProduct(effective)) return "più prodotti dichiarati, aggregato incoerente da verificare";
  const canonical = item?.canonical_name || effective?.canonical_name || "";
  const candidate = item?.candidate_canonical_name || effective?.candidate_canonical_name || "";
  const applied = Boolean(effective &&
    (isAppliedReliableIdentity(effective) || identityDisplayState(effective) === "mixed_reliable"));
  if (applied && canonical) return `canonico: ${canonical}`;
  if (candidate) return `candidato: ${candidate}`;
  if (canonical && effective && isPreviewWouldIncludeIdentity(effective)) return `candidato: ${canonical}`;
  if (canonical) return `dichiarato non applicato: ${canonical}`;
  return "";
}

export function identityUuidText(item: any, identity?: ProductIdentity | null): string {
  const effective = identity || item?.identity || null;
  const uuids = [...new Set([
    ...(item?.product_uuids || []), ...(effective?.product_uuids || []),
    ...(item?.candidate_product_uuids || []), ...(effective?.candidate_product_uuids || []),
    ...(item?.proposed_product_uuids || []), ...(effective?.proposed_product_uuids || []),
  ].filter(Boolean))];
  if (effective && isMultiProductReliable(effective)) {
    return uuids.length ? `UUID ${uuids.join(", ")}` : "";
  }
  if (effective && isMultiProductPreview(effective)) {
    return uuids.length ? `UUID candidati ${uuids.join(", ")}` : "";
  }
  const productUuid = item?.product_uuid || item?.uuid || effective?.product_uuid || "";
  const candidateUuid = item?.candidate_product_uuid || effective?.candidate_product_uuid || "";
  const applied = Boolean(effective &&
    (isAppliedReliableIdentity(effective) || identityDisplayState(effective) === "mixed_reliable"));
  if (applied && productUuid) return `UUID ${productUuid}`;
  if (candidateUuid) return `UUID candidato ${candidateUuid}`;
  if (productUuid && effective && isPreviewWouldIncludeIdentity(effective)) {
    return `UUID candidato ${productUuid}`;
  }
  if (productUuid) return `UUID dichiarato non applicato ${productUuid}`;
  return "";
}

export function identityCsvValues(
  item: {
    canonical_name?: string | null;
    candidate_canonical_name?: string | null;
    product_uuid?: string | null;
    candidate_product_uuid?: string | null;
    product_uuids?: string[];
    candidate_product_uuids?: string[];
    proposed_product_uuids?: string[];
    proposed_key?: string | null;
    proposed_keys?: string[];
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
    ...(item.proposed_product_uuids || []), ...(identity?.proposed_product_uuids || []),
  ].filter(Boolean))];
  const canonicalText = identityCanonicalText(item, effectiveIdentity);
  const uuidText = identityUuidText(item, effectiveIdentity);
  return [
    // Candidato sempre dichiarato come tale: mai nella colonna canonico
    // come se fosse già il prodotto applicato. Multi-prodotto dichiarato
    // come aggregato, mai come singolo canonico. Applicato: nome nudo
    // (l'intestazione dichiara già "Prodotto canonico identità").
    multiReliable ? `più prodotti affidabili${multiUuids.length ? ` (${multiUuids.length} UUID)` : ""}`
      : multiPreview ? `più prodotti in anteprima, non applicati${multiUuids.length ? ` (${multiUuids.length} UUID candidati)` : ""}`
      : canonicalText.replace(/^canonico: /, ""),
    effectiveIdentity ? [identityStateLabelFor(effectiveIdentity), proposedKeyText(item) || proposedKeyText(effectiveIdentity)].filter(Boolean).join(" · ") : "",
    effectiveIdentity ? identityReliabilityLabel(effectiveIdentity) : "",
    multiReliable && multiUuids.length ? multiUuids.join(", ")
      : multiPreview && multiUuids.length ? `candidati: ${multiUuids.join(", ")}`
      : uuidText.replace(/^UUID candidato /, "candidato: ")
          .replace(/^UUID dichiarato non applicato /, "dichiarato non applicato: ")
          .replace(/^UUID /, ""),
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
 * UI con le stesse regole strette del backend
 * (`validate_central_identity_contract` + badge consumatore).
 *
 * Shape REALE del produttore (`central_identity_contract`): `state`,
 * `exclusion_reason`, `applied`, `would_include_in_on` sempre presenti;
 * in shadow confirmed/auto_high `product_uuid=null`, candidato UUID+nome
 * presenti, `canonical_name` = descrizione fallback, `reliable=false`,
 * `would_be_reliable=true`, `would_include_in_on=true`,
 * `exclusion_reason=null`. In on applicato candidato assente,
 * `product_uuid`+`canonical_name` reali, `reliable/applied/
 * would_include_in_on=true`, `would_be_reliable=false`. Suggested
 * banda auto_high: candidato presente, would_be=true, would_include=
 * false, ragione `identity_suggested`. Conflict/rejected/provisional/
 * legacy/archived/unknown: nessun candidato.
 *
 * Fail-closed su tipi/valori di `state`/`exclusion_reason`, flag
 * reliable/applied/would_be/would_include incoerenti col derivato,
 * nome candidato senza UUID candidato, UUID candidato/prodotto fuori
 * dalle forme ammesse: mai reliable/would-include/candidato.
 *
 * Consumatore: `off` esplicito => nessuna identità; `shadow` converte un
 * contratto on affidabile in preview candidato would-include (mai
 * reliable/applied); `on` non rende economico un contratto shadow.
 * Modalità consumatore assente/non valida => fail-closed sconosciuta:
 * il modo produttore da solo non dichiara l'effetto economico.
 */
export function centralContractIdentity(row: any, currentMode?: string | null): ProductIdentity | null {
  if (currentMode === "off") return null;
  const contract = row?.product_identity;
  if (!contract || typeof contract !== "object" || Array.isArray(contract)) return null;
  const producerMode = ["off", "shadow", "on"].includes(contract.mode) ? contract.mode : null;
  const consumerMode = currentMode === "shadow" || currentMode === "on" ? currentMode : null;
  const unknownIdentity = (producer: string | null): ProductIdentity => ({
    mode: consumerMode || undefined,
    producer_mode: producer || "unknown",
    consumer_mode_missing: !consumerMode || undefined,
    state: "unknown",
    reliable: false, would_be_reliable: false, would_include_in_on: false,
    applied: false, economic_effect: "none", product_uuid: null,
    candidate_product_uuid: null, canonical_name: null,
    candidate_canonical_name: null,
    exclusion_reason: "central_identity_unverified", source: "central_contract",
  });
  if (!consumerMode) return unknownIdentity(producerMode);
  if (!producerMode || producerMode === "off") return unknownIdentity(producerMode);
  const productUuid = canonicalUuid(contract.product_uuid);
  const candidateUuid = canonicalUuid(contract.candidate_product_uuid);
  const isStr = (v: unknown) => v == null || typeof v === "string";
  const isBool = (v: unknown) => v == null || typeof v === "boolean";
  const KNOWN_MATCH = ["confirmed", "auto_high", "suggested", "conflict", "rejected", "legacy_unknown", "unmatched"];
  const KNOWN_BAND = [...KNOWN_MATCH, "suggested_high", "suggested_medium", "suggested_low",
    "variant_candidate", "unknown", "provisional", "legacy", "archived"];
  const shapeValid = Boolean(
    isStr(contract.contract_version) && isStr(contract.state) &&
    isStr(contract.exclusion_reason) &&
    isStr(contract.match_status) && isStr(contract.match_band) &&
    isStr(contract.identity_state) && isStr(contract.product_status) &&
    isStr(contract.match_method) &&
    isStr(contract.supplier_code) && isStr(contract.supplier_code_normalized) &&
    isStr(contract.canonical_name) && isStr(contract.candidate_canonical_name) &&
    isStr(contract.fallback_name) &&
    (contract.product_uuid == null || productUuid) &&
    (contract.candidate_product_uuid == null || candidateUuid) &&
    isBool(contract.reliable) && isBool(contract.would_be_reliable) &&
    isBool(contract.would_include_in_on) && isBool(contract.applied) &&
    (contract.match_status == null || KNOWN_MATCH.includes(contract.match_status)) &&
    (contract.match_band == null || KNOWN_BAND.includes(contract.match_band)) &&
    (contract.identity_state == null ||
      ["confirmed", "provisional", "legacy"].includes(contract.identity_state)) &&
    (contract.product_status == null ||
      ["active", "archived", "merged"].includes(contract.product_status)) &&
    (contract.supplier_codes == null ||
      (Array.isArray(contract.supplier_codes) &&
        contract.supplier_codes.every((code: unknown) =>
          typeof code === "string" && Boolean(code.trim())))),
  );
  const matchStatus = typeof contract.match_status === "string" ? contract.match_status : "";
  const matchBand = typeof contract.match_band === "string" ? contract.match_band : "";
  const supplierId = contract.supplier_id_local;
  const supplierValid = supplierId == null || (Number.isInteger(supplierId) && supplierId > 0);
  const score = contract.match_score;
  const scoreValid = score == null ||
    (typeof score === "number" && Number.isFinite(score) && score >= 0 && score <= 1);
  const canonical = typeof contract.canonical_name === "string" ? contract.canonical_name.trim() : "";
  const candidateName = typeof contract.candidate_canonical_name === "string"
    ? contract.candidate_canonical_name.trim() : "";
  const baseValid = Boolean(
    contract.contract_version === "product-identity-v1" && shapeValid && supplierValid && scoreValid,
  );
  const appliedShape = ["confirmed", "auto_high"].includes(matchStatus) && matchBand === matchStatus;
  const suggestedShape = matchStatus === "suggested";
  const coherentProduct = Boolean(
    contract.product_status === "active" && contract.identity_state === "confirmed",
  );
  const reliableShape = Boolean(
    producerMode === "on" && appliedShape && coherentProduct &&
    productUuid && canonical &&
    (contract.candidate_product_uuid == null || candidateUuid === productUuid) &&
    (contract.candidate_canonical_name == null || candidateName),
  );
  const wouldBeShape = Boolean(
    !reliableShape &&
    ((producerMode === "shadow" && appliedShape) ||
      (suggestedShape && matchBand === "auto_high")) &&
    candidateUuid &&
    (contract.product_uuid == null || productUuid === candidateUuid) &&
    coherentProduct && candidateName,
  );
  const suggestedCandidateShape = Boolean(
    suggestedShape && candidateUuid &&
    (contract.product_uuid == null || productUuid === candidateUuid) &&
    coherentProduct && candidateName,
  );
  const derivedState = contract.product_status === "archived" && (appliedShape || suggestedShape)
    ? "archived"
    : (contract.identity_state === "provisional" || contract.identity_state === "legacy") &&
        (appliedShape || suggestedShape)
      ? contract.identity_state
      : suggestedShape ? "suggested"
      : appliedShape ? matchStatus
      : ["conflict", "rejected", "legacy_unknown"].includes(matchStatus) ? matchStatus
      : "unknown";
  const expectedWouldInclude = Boolean(
    reliableShape || (wouldBeShape && producerMode === "shadow" && appliedShape),
  );
  const reasonForState = (state: string): string | null =>
    state === "suggested" ? "identity_suggested"
    : state === "provisional" ? "identity_provisional"
    : state === "legacy" ? "identity_legacy_not_confirmed"
    : state === "archived" ? "identity_archived"
    : state === "conflict" ? "identity_conflict"
    : state === "rejected" ? "identity_rejected"
    : state === "legacy_unknown" ? "identity_legacy_unknown"
    : "central_identity_unverified";
  const expectedReason = expectedWouldInclude ? null : reasonForState(derivedState);
  // Flag/stato/ragione/candidato dichiarati devono coincidere col
  // derivato: qualsiasi incoerenza è fail-closed totale.
  const flagsCoherent = Boolean(
    (contract.reliable == null || contract.reliable === reliableShape) &&
    (contract.would_be_reliable == null ||
      contract.would_be_reliable === wouldBeShape ||
      (reliableShape && contract.would_be_reliable === true)) &&
    (contract.would_include_in_on == null ||
      contract.would_include_in_on === expectedWouldInclude) &&
    (contract.applied == null || contract.applied === reliableShape) &&
    (contract.state == null || contract.state === derivedState) &&
    (!("exclusion_reason" in contract) || contract.exclusion_reason === expectedReason) &&
    (contract.candidate_product_uuid == null ||
      reliableShape || wouldBeShape || suggestedCandidateShape) &&
    // Nome candidato senza UUID candidato: incoerente, mai dichiarato.
    (contract.candidate_canonical_name == null ||
      contract.candidate_product_uuid != null) &&
    (contract.product_uuid == null || reliableShape ||
      ((wouldBeShape || suggestedCandidateShape) && productUuid === candidateUuid)),
  );
  const contractValid = baseValid && flagsCoherent;
  const producerReliable = Boolean(contractValid && reliableShape && contract.reliable === true);
  const producerWouldBe = Boolean(contractValid && wouldBeShape && contract.would_be_reliable === true);
  const producerWouldInclude = Boolean(
    producerReliable || (producerWouldBe && producerMode === "shadow" && appliedShape),
  );
  const reliable = Boolean(producerReliable && consumerMode === "on");
  const previewWouldInclude = Boolean(consumerMode === "shadow" && producerWouldInclude);
  const wouldInclude = reliable || previewWouldInclude;
  const suggestedWouldBe = Boolean(producerWouldBe && suggestedShape);
  const stalePreview = Boolean(
    consumerMode === "on" && producerWouldBe && appliedShape,
  );
  const wouldBe = Boolean(reliable || previewWouldInclude || suggestedWouldBe || stalePreview);
  // Stato positivo solo se davvero affidabile/preview/anteprima stale
  // dichiarata: altrimenti sconosciuto da verificare, mai "Confermato".
  const state = ["confirmed", "auto_high"].includes(derivedState) &&
      !(reliable || previewWouldInclude || stalePreview)
    ? "unknown"
    : derivedState;
  const declaredCandidate = !reliable && contractValid &&
      (previewWouldInclude || suggestedWouldBe || stalePreview ||
        (suggestedCandidateShape && state === "suggested"))
    ? (candidateUuid || productUuid)
    : null;
  const declaredCandidateName = declaredCandidate
    ? (candidateUuid ? candidateName : canonical) || null
    : null;
  return {
    mode: consumerMode,
    producer_mode: producerMode,
    state,
    identity_state: typeof contract.identity_state === "string" ? contract.identity_state : null,
    match_status: matchStatus || null,
    match_band: matchBand || null,
    reliable,
    would_be_reliable: wouldBe,
    would_include_in_on: wouldInclude,
    applied: reliable,
    economic_effect: reliable ? "applied" : "none",
    product_status: typeof contract.product_status === "string" ? contract.product_status : null,
    product_uuid: reliable ? productUuid : null,
    candidate_product_uuid: declaredCandidate,
    canonical_name: reliable ? canonical : null,
    candidate_canonical_name: declaredCandidateName,
    supplier_code: typeof contract.supplier_code === "string" ? contract.supplier_code : null,
    supplier_codes: contractValid && Array.isArray(contract.supplier_codes)
      ? contract.supplier_codes : undefined,
    exclusion_reason: wouldInclude ? null : reasonForState(state),
    source: "central_contract",
  };
}

export function identityBadgeText(row: any, mode?: string | null): string {
  // Consumatore off esplicito: nessun badge, mai "affidabile e inclusa".
  if (mode === "off") return "";
  // Con contratto centrale presente decide il validatore UI, mai un
  // `identity` autodichiarato dalla riga/cache.
  const hasContract = Boolean(row?.product_identity);
  const contractIdentity = hasContract ? centralContractIdentity(row, mode) : null;
  const code = row?.supplier_code || row?.codice_articolo_fornitore ||
    contractIdentity?.supplier_code || row?.identity?.supplier_code;
  if (hasContract && contractIdentity?.consumer_mode_missing) {
    return [
      "Senza identità verificata · da verificare",
      "modalità consumatore non dichiarata",
      code ? `codice ${code}` : "",
      proposedKeyText(row),
    ].filter(Boolean).join(" · ");
  }
  const effectiveMode = mode || contractIdentity?.mode || row?.identity?.mode;
  if (effectiveMode !== "shadow" && effectiveMode !== "on") {
    // Identità dichiarata senza modalità consumatore valida: fail-closed.
    if (hasContract || row?.identity) {
      return [
        "Senza identità verificata · da verificare",
        "modalità consumatore non dichiarata",
        code ? `codice ${code}` : "",
        proposedKeyText(row),
      ].filter(Boolean).join(" · ");
    }
    return "";
  }
  const identity = contractIdentity || (hasContract
    ? { mode: effectiveMode, state: "unknown", exclusion_reason: "central_identity_unverified" }
    : row?.identity);
  if (!identity) return "Senza identità verificata · da verificare";
  const effectiveIdentity = { ...identity, mode: effectiveMode };
  const parts = [identityStateLabelFor(effectiveIdentity)];
  const reliability = identityReliabilityLabel(effectiveIdentity);
  if (reliability) parts.push(reliability);
  if (code) parts.push(`codice ${code}`);
  // Dal contratto solo nomi validati; il canonical_name di riga può
  // essere la descrizione fallback e non va dichiarato come canonico.
  const canonicalText = hasContract
    ? identityCanonicalText(
        { canonical_name: identity.canonical_name, candidate_canonical_name: identity.candidate_canonical_name },
        effectiveIdentity,
      )
    : identityCanonicalText(row, effectiveIdentity);
  if (canonicalText) parts.push(canonicalText);
  const proposedKey = proposedKeyText(row) || proposedKeyText(identity);
  if (proposedKey) parts.push(proposedKey);
  let reason = searchReasonLabel(row?.search_reason || identity.search_reason);
  const suggested = hasSuggestedState(effectiveIdentity);
  // Motivo "affidabile" solo se applicato/preview: altrimenti dichiarato.
  if (reason && /affidabile/.test(reason) &&
      !isAppliedReliableIdentity(effectiveIdentity) &&
      !isPreviewWouldIncludeIdentity(effectiveIdentity)) {
    reason = reason.replace(/affidabile/g, "dichiarato · da verificare");
  }
  if (reason && !(suggested && /suggerit/.test(reason))) parts.push(reason);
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
    returned_page: "solo pagina restituita",
    page_items_only: "solo voci della pagina restituita",
    fetched_deduped_before_limit: "perimetro scaricato e deduplicato prima del limite di pagina",
    fetched_before_limit: "perimetro scaricato prima del limite di pagina",
    fetched_cap_before_pagination: "perimetro scaricato con cap prima della paginazione",
    full_cache: "intera cache locale",
    "full-cache": "intera cache locale",
    central_online_page_cap: "centrale online, perimetro con cap dichiarato",
    "central-online-page-cap": "centrale online, perimetro con cap dichiarato",
    central_online_fetched_cap: "centrale online, perimetro scaricato con cap dichiarato",
    supplier_period_loaded: "intero ambito fornitore/periodo caricato",
    distinct_articles: "articoli distinti",
    supplier: "ambito fornitore",
    global: "globale",
  };
  return scope ? labels[scope] || italianCodeLabel(scope, "ambito dichiarato dal backend").toLowerCase() : "";
}

/** Etichetta sorgente catalogo/ricerca, pool misto incluso. */
export function catalogSourceLabel(meta: any): string {
  const sources = meta?.pool_sources || meta?.sources;
  const one = (source: string) => ({
    central: "centrale",
    central_fallback: "centrale (fallback)",
    local: "archivio locale",
    mixed: "pool misto locale+centrale",
    "supabase-online": "centrale online",
    supabase: "centrale online",
    "sqlite-cache": "cache locale del centrale",
  } as Record<string, string>)[source] || italianCodeLabel(source, "sorgente dichiarata dal backend").toLowerCase();
  if (Array.isArray(sources) && sources.length) {
    return [...new Set(sources.map((source: any) => one(String(source))))].join(" + ");
  }
  return meta?.source ? one(String(meta.source)) : "";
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
  dominantUnitDeclaredMismatch?: boolean;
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
  const declaredRaw = stats.dominant_unit || detail?.dominant_unit || null;
  // Dominante dichiarata fuori dalle unità note: ignorata. Se è nota ma
  // non è la più acquistata, resta dichiarata ma segnalata incoerente;
  // a pari acquisti la scelta è deterministica (nome asc) e dichiarata.
  const declaredDominant = declaredRaw && units.includes(declaredRaw) ? declaredRaw : null;
  const topPurchases = rankedUnits.length ? Number(byUnit[rankedUnits[0]]?.purchases || 0) : 0;
  const tiedUnits = topPurchases > 0
    ? rankedUnits.filter((u) => Number(byUnit[u]?.purchases || 0) === topPurchases)
    : [];
  const dominantUnit = declaredDominant || rankedUnits[0] || null;
  const dominantUnitTied = tiedUnits.length > 1 && Boolean(dominantUnit && tiedUnits.includes(dominantUnit));
  const dominantUnitDeclaredMismatch = Boolean(
    declaredDominant && topPurchases > 0 &&
    Number(byUnit[declaredDominant]?.purchases || 0) < topPurchases,
  );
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
      dominantUnitDeclaredMismatch,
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
      dominantUnitDeclaredMismatch,
      otherUnits,
    };
  }
  return { unit, purchases: 0, pricedPurchases: 0, minPrice: null, maxPrice: null, avgPrice: null, dominantUnit, dominantUnitTied, tiedUnits: dominantUnitTied ? tiedUnits : [], dominantUnitDeclaredMismatch, otherUnits };
}

export function catalogPageMetaText(
  meta: any,
  returned: number,
  page = 1,
  pageSize = 50,
  options: { loaded?: number } = {},
): string {
  const safeReturned = finiteCount(returned) ?? 0;
  const safePage = Math.max(1, finiteCount(page) || 1);
  const safePageSize = Math.max(1, finiteCount(pageSize) || 50);
  if (!meta || finiteCount(meta.total) == null) {
    return `${safeReturned} prodotti caricati${meta && meta.total != null ? " (metadata totale incoerenti)" : ""}`;
  }
  const poolTotal = finiteCount(meta.pool_total) ?? finiteCount(meta.total) ?? 0;
  const fetchTruncated = meta.fetch_truncated === true;
  const aliasTruncated = Boolean(
    meta.alias_candidates_truncated === true ||
    meta.alias_candidate_meta?.identity_candidates_truncated === true ||
    meta.alias_candidate_meta?.identity_candidate_scan_truncated === true,
  );
  const truncated = Boolean(fetchTruncated || aliasTruncated ||
    meta.truncated === true || meta.pool_truncated === true || meta.total_truncated === true);
  const loaded = finiteCount(options.loaded) ?? finiteCount(meta.returned) ?? safeReturned;
  const start = safeReturned ? (safePage - 1) * safePageSize + 1 : 0;
  const end = safeReturned ? (safePage - 1) * safePageSize + safeReturned : 0;
  const beyondPool = Boolean(
    meta.beyond_pool === true || (safeReturned && start > poolTotal && poolTotal > 0) ||
    (!safeReturned && poolTotal > 0 && (safePage - 1) * safePageSize >= poolTotal),
  );
  // `total` è il pool noto/deduplicato, non l'archivio: con troncamento è
  // un minimo dichiarato. Pagina oltre il pool: dichiarato, non inventato.
  let text: string;
  if (!safeReturned) {
    text = poolTotal
      ? `Nessun prodotto in questa pagina${beyondPool ? " (oltre il pool)" : ""} · pool noto ${truncated ? "almeno " : ""}${poolTotal}`
      : "Nessun prodotto nel pool";
  } else if (start > poolTotal && poolTotal > 0) {
    text = `Prodotti ${start}–${end} oltre il pool noto di ${poolTotal} (metadata incoerenti, voci caricate ${loaded})`;
  } else {
    text = truncated
      ? `Prodotti ${start}–${end} di almeno ${poolTotal} nel pool caricato`
      : `Prodotti ${start}–${end} di ${poolTotal} nel pool`;
  }
  const source = catalogSourceLabel(meta);
  if (source) text += ` · sorgente ${source}`;
  const centralTotal = finiteCount(meta.central_total);
  if (centralTotal != null && centralTotal !== poolTotal) {
    text += centralTotal < poolTotal
      ? ` · totale centrale dichiarato ${centralTotal} (inferiore al pool: metadata incoerenti)`
      : ` · totale centrale dichiarato ${centralTotal}`;
  } else if (meta.central_total != null && centralTotal == null) {
    text += " · totale centrale dichiarato incoerente";
  }
  if (fetchTruncated) {
    const fetchLimit = finiteCount(meta.fetch_limit);
    text += ` · fetch centrale troncato${fetchLimit ? ` a ${fetchLimit}` : ""}: altri prodotti oltre il pool, restringi la ricerca`;
  }
  if (aliasTruncated) {
    text += " · candidati alias troncati: pool alias incompleto, restringi la ricerca";
  }
  const nextOffset = finiteCount(meta.next_offset);
  if (meta.has_more === true && !beyondPool) {
    text += ` · altre voci nel pool caricato${nextOffset != null ? ` (prossimo offset ${nextOffset})` : ""}`;
  } else if (meta.has_more === true && beyondPool) {
    text += " · has_more dichiarato oltre il pool: metadata incoerenti";
  }
  const maxReachable = finiteCount(meta.max_reachable);
  if (meta.pagination_capped === true || maxReachable) {
    text += ` · paginazione centrale cappata${maxReachable ? ` a ${maxReachable} voci raggiungibili` : ""}`;
  }
  if (meta.total_basis === "pool_before_legacy_page_grouping") {
    text += " · totale pool prima del raggruppamento legacy: la pagina può mostrare meno voci";
  } else if (meta.total_basis === "pool_after_dedupe_before_page_shape") {
    text += " · totale pool dopo deduplica, prima della forma pagina";
  } else if (meta.total_basis === "online_page_only") {
    text += " · totale archivio non dichiarato online";
  } else if (typeof meta.total_basis === "string" && meta.total_basis) {
    text += ` · base totale: ${italianCodeLabel(meta.total_basis).toLowerCase()}`;
  }
  const limit = finiteCount(meta.limit);
  if (limit != null) {
    const backendReturned = finiteCount(meta.returned);
    text += ` · voci caricate ${loaded} (limite richiesta ${limit}${backendReturned != null && backendReturned !== loaded ? `, restituite backend ${backendReturned}` : ""})`;
  }
  if (loaded > poolTotal && poolTotal > 0 && !truncated) {
    text += " · voci caricate oltre il totale pool: metadata incoerenti";
  }
  return text;
}

function productReferenceParts(item: any): string[] {
  const parts: string[] = [];
  const unit = productUnitOf(item);
  if (unit) parts.push(`unità ${unit}`);
  if (item?.categoria) parts.push(`categoria ${item.categoria}`);
  const brand = item?.marca || item?.recognition?.brand;
  if (brand) parts.push(`marca ${brand}`);
  const status = item?.status || item?.product_status || item?.identity?.product_status;
  if (status && status !== "active") parts.push(`stato ${identityStateLabel(status).toLowerCase()}`);
  if (item?.identity && isIdentityVisible(item.identity)) {
    parts.push(identityStateLabelFor(item.identity).toLowerCase());
  }
  // UUID completo: il suffisso può collidere tra omonimi.
  const productUuid = item?.product_uuid || item?.uuid || item?.identity?.product_uuid;
  const candidateUuid = item?.candidate_product_uuid || item?.identity?.candidate_product_uuid;
  if (productUuid) parts.push(`UUID ${productUuid}`);
  else if (candidateUuid) parts.push(`UUID candidato ${candidateUuid}`);
  else if (item?.product_id || item?.id) parts.push(`riferimento ${item.product_id || item.id}`);
  const proposedKey = proposedKeyText(item);
  if (proposedKey) parts.push(proposedKey);
  const codes = supplierCodesInlineText(item?.supplier_codes || item?.identity?.supplier_codes) ||
    item?.supplier_code || item?.code || "";
  if (codes) parts.push(`codice fornitore ${codes}`);
  if (finiteCount(item?.purchases) != null) parts.push(`${item.purchases} acquisti`);
  if (Array.isArray(item?.canonical_names) && item.canonical_names.length > 1) {
    parts.push(`nomi uniti ${item.canonical_names.join(", ")}`);
  }
  return parts;
}

export function productCheckboxLabel(item: any): string {
  const name = item?.nome_canonico || item?.canonical_name || "prodotto";
  return [`Seleziona ${name} per unire`, ...productReferenceParts(item)].join(", ");
}

/** Aria-label dettaglio: omonimi distinguibili per unità e UUID completo. */
export function productDetailLabel(item: any, displayName?: string | null): string {
  const name = displayName || item?.nome_canonico || item?.canonical_name || "prodotto";
  return [`Apri dettaglio ${name}`, ...productReferenceParts(item)].join(", ");
}

const DAY_MONTHS = ["gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno", "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"];
export function fullDayLabel(iso: string): string {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(iso || ""));
  if (!match) return String(iso || "");
  const month = DAY_MONTHS[Number(match[2]) - 1];
  return month ? `${Number(match[3])} ${month} ${match[1]}` : String(iso);
}


export const ONLINE_SEARCH_FETCH_CAP = 500;

// Stessa semantica backend (`supplier_occurrence_key`): forma legale
// solo come suffisso finale; un token legale a inizio/interno nome è
// parte del marchio ("SRL Rossi", "Rossi SRL Alimentari" restano).
const LEGAL_TOKEN_SEQUENCES = [
  ["societa", "cooperativa", "sociale"], ["s", "c", "a", "r", "l"],
  ["societa", "cooperativa"], ["cooperativa", "sociale"],
  ["s", "a", "p", "a"], ["s", "r", "l", "s"], ["coop", "soc"], ["soc", "coop"],
  ["s", "r", "l"], ["s", "p", "a"], ["s", "a", "s"], ["s", "n", "c"], ["s", "s"],
];
const LEGAL_TOKENS = new Set([
  "srl", "spa", "sas", "snc", "srls", "sapa", "scarl", "ss",
  "unipersonale", "cooperativa",
]);

function normalizeSupplierText(name: unknown): string {
  return String(name || "")
    .normalize("NFKD").replace(/[\u0300-\u036f]/g, "")
    .toLowerCase().replace(/[^a-z0-9]+/g, " ").trim().replace(/\s+/g, " ");
}

function legalSuffixLength(tokens: string[]): number {
  for (const sequence of LEGAL_TOKEN_SEQUENCES) {
    const size = sequence.length;
    if (tokens.length > size &&
        sequence.every((token, offset) => tokens[tokens.length - size + offset] === token)) {
      return size;
    }
  }
  return tokens.length > 1 && LEGAL_TOKENS.has(tokens[tokens.length - 1]) ? 1 : 0;
}

/**
 * Chiave fornitore senza forma societaria, stessa semantica backend:
 * "Alfa S.R.L." = "Alfa SRL" = "Alfa S.p.A."; "Rossi e C. S.n.c." e
 * "Rossi S.a.s. & C." perdono anche la C; solo forma legale = nome
 * normalizzato (mai vuota per nomi non vuoti).
 */
const supplierKeyCache = new Map<string, string>();
export function supplierOccurrenceKey(name: unknown): string {
  const raw = String(name || "");
  const cached = supplierKeyCache.get(raw);
  if (cached !== undefined) return cached;
  const result = supplierOccurrenceKeyUncached(raw);
  if (supplierKeyCache.size > 4096) supplierKeyCache.clear();
  supplierKeyCache.set(raw, result);
  return result;
}

function supplierOccurrenceKeyUncached(name: unknown): string {
  const normalized = normalizeSupplierText(name);
  let tokens = normalized ? normalized.split(" ") : [];
  if (tokens.length <= 1) return normalized;
  let removedLegal = false;
  while (tokens.length > 1) {
    const size = legalSuffixLength(tokens);
    if (size) {
      removedLegal = true;
      tokens = tokens.slice(0, -size);
      continue;
    }
    if (removedLegal && tokens.length > 2 &&
        tokens[tokens.length - 2] === "e" && tokens[tokens.length - 1] === "c") {
      tokens = tokens.slice(0, -2);
      continue;
    }
    if (removedLegal && tokens.length > 1 && tokens[tokens.length - 1] === "c") {
      tokens = tokens.slice(0, -1);
      continue;
    }
    if (!removedLegal && tokens.length > 2 && tokens[tokens.length - 1] === "c" &&
        legalSuffixLength(tokens.slice(0, -1))) {
      removedLegal = true;
      tokens = tokens.slice(0, -1);
      continue;
    }
    break;
  }
  return tokens.join(" ") || normalized;
}

export type SupplierBreakdownEntry = { supplier: string; rows: number };

export function supplierBreakdownNormalized(
  rows: any[],
  supplierKey = "supplier_name",
): SupplierBreakdownEntry[] {
  const grouped = new Map<string, SupplierBreakdownEntry>();
  for (const row of rows || []) {
    const raw = String(row?.[supplierKey] || row?.supplier || "—");
    const key = supplierOccurrenceKey(raw) || "—";
    const entry = grouped.get(key) || { supplier: raw, rows: 0 };
    entry.rows += 1;
    grouped.set(key, entry);
  }
  return [...grouped.values()].sort((a, b) =>
    b.rows - a.rows || a.supplier.toLowerCase().localeCompare(b.supplier.toLowerCase()));
}

/** Unisce una breakdown gateway/backend per forma societaria. */
export function mergeSupplierBreakdown(list: any): SupplierBreakdownEntry[] | null {
  if (!Array.isArray(list)) return null;
  const grouped = new Map<string, SupplierBreakdownEntry>();
  for (const entry of list) {
    if (!entry || typeof entry !== "object") return null;
    const rawValue = entry.supplier ?? entry.supplier_name;
    if (rawValue != null && typeof rawValue !== "string") return null;
    const raw = String(rawValue || "—").trim() || "—";
    const rowsValue = entry.rows ?? entry.count;
    // Conteggio gateway non intero/negativo/Infinity: breakdown intera
    // inaffidabile, il chiamante ricade sul perimetro scaricato.
    if (typeof rowsValue !== "number" || !Number.isInteger(rowsValue) || rowsValue < 0) {
      return null;
    }
    const key = supplierOccurrenceKey(raw) || "—";
    const merged = grouped.get(key) || { supplier: raw, rows: 0 };
    merged.rows += rowsValue;
    grouped.set(key, merged);
  }
  return [...grouped.values()].sort((a, b) =>
    b.rows - a.rows || a.supplier.toLowerCase().localeCompare(b.supplier.toLowerCase()));
}

/** Interleave per fornitore (forma legale unita), ordine base stabile. */
export function diversifyBySupplierNormalized<T = any>(rows: T[], supplierKey = "supplier_name"): T[] {
  const buckets = new Map<string, T[]>();
  const order: string[] = [];
  for (const row of rows || []) {
    const key = supplierOccurrenceKey((row as any)?.[supplierKey] || (row as any)?.supplier) || "—";
    if (!buckets.has(key)) { buckets.set(key, []); order.push(key); }
    buckets.get(key)!.push(row);
  }
  const out: T[] = [];
  const positions = new Map<string, number>();
  let remaining = (rows || []).length;
  while (remaining > 0) {
    for (const key of order) {
      const bucket = buckets.get(key)!;
      const position = positions.get(key) || 0;
      if (position >= bucket.length) continue;
      out.push(bucket[position]);
      positions.set(key, position + 1);
      remaining -= 1;
    }
  }
  return out;
}

function onlineTier(identity: ProductIdentity | null | undefined): number {
  if (identity?.reliable === true) return 0;
  if (identity?.would_be_reliable === true || identity?.would_include_in_on === true) return 1;
  return 2;
}

/**
 * Ordine ricerca online dichiarato: in `on` tier affidabili prima,
 * would-be secondo, diversificazione fornitori dentro ogni tier; in
 * shadow/off ordine legacy diversificato senza tier identità (shadow è
 * solo preview, numeri/ordine legacy invariati), come backend centrale.
 */
export function orderOnlineSearchEntries<T extends { item: any; identity: ProductIdentity | null }>(
  entries: T[],
  mode?: string | null,
): T[] {
  if (mode !== "on") {
    const diversified = diversifyBySupplierNormalized(entries.map((entry) => entry.item));
    const queues = new Map<any, T[]>();
    for (const entry of entries) {
      const queue = queues.get(entry.item) || [];
      queue.push(entry); queues.set(entry.item, queue);
    }
    const used = new Map<any, number>(); return diversified.map((item) => { const queue = queues.get(item)!; const index = used.get(item) || 0; used.set(item, index + 1); return queue[index]; });
  }
  const ordered: T[] = [];
  for (const tier of [0, 1, 2]) {
    const inTier = entries.filter((entry) => onlineTier(entry.identity) === tier);
    const diversified = diversifyBySupplierNormalized(inTier.map((entry) => entry.item));
    const queues = new Map<any, T[]>();
    for (const entry of inTier) {
      const queue = queues.get(entry.item) || [];
      queue.push(entry); queues.set(entry.item, queue);
    }
    const used = new Map<any, number>(); ordered.push(...diversified.map((item) => { const queue = queues.get(item)!; const index = used.get(item) || 0; used.set(item, index + 1); return queue[index]; }));
  }
  return ordered;
}

const finiteCount = (value: unknown): number | null =>
  typeof value === "number" && Number.isInteger(value) && value >= 0 ? value : null;

const KNOWN_COUNTS_SCOPES = new Set([
  "returned_page", "page_items_only", "fetched_cap_before_pagination",
  "fetched_deduped_before_limit", "fetched_before_limit", "full_cache",
  "central_online_page_cap", "central_online_fetched_cap",
  "supplier_period_loaded", "distinct_articles", "supplier", "global",
]);

/**
 * Shaping ricerca online su perimetro scaricato dichiarato (cap 500):
 * valida contratti col modo consumatore gateway (assente = fail-closed
 * sconosciuto, ordine legacy, nessun reliable/would), ordina per
 * tier/diversificazione in `on` PRIMA di limit+offset reali, conteggi
 * sul perimetro scaricato (scope gateway più ampio solo se coerente),
 * fornitori uniti per forma societaria, fetched vs totale dichiarato
 * distinti e sanificati (fetched>cap tagliato al cap, totale<fetched
 * dichiarato incoerente).
 */
export function shapeOnlineSearchResult(options: {
  fetched: any[];
  gateway?: any;
  limit: number;
  offset: number;
  fetchCap?: number;
}): any {
  const gateway = options.gateway || {};
  const fetchCap = Math.max(1, Math.min(
    finiteCount(options.fetchCap) || ONLINE_SEARCH_FETCH_CAP, ONLINE_SEARCH_FETCH_CAP));
  const limit = Math.max(1, finiteCount(options.limit) || 50);
  const offset = finiteCount(options.offset) ?? 0;
  const returnedRows = (options.fetched || []).filter(
    (item) => item && typeof item === "object");
  const fetchedReturned = returnedRows.length;
  const fetched = returnedRows.slice(0, fetchCap);
  const fetchedCount = fetched.length;
  let metadataIncoherent = fetchedReturned > fetchCap;
  const gatewayMode = ["off", "shadow", "on"].includes(gateway.identity?.mode)
    ? gateway.identity.mode
    : ["off", "shadow", "on"].includes(gateway.mode) ? gateway.mode : null;
  const producerModes = [...new Set(
    fetched.map((item) => item.product_identity?.mode)
      .filter((mode) => ["off", "shadow", "on"].includes(mode)),
  )].sort();
  const modeMixed = producerModes.length > 1;
  const mode = gatewayMode || undefined;
  const entries = fetched.map((item) => ({
    item,
    identity: item.product_identity
      ? centralContractIdentity(item, gatewayMode || undefined)
      : mode === "off"
        ? null
        : {
            mode, state: "unknown", reliable: false, would_be_reliable: false,
            would_include_in_on: false, applied: false,
            consumer_mode_missing: !mode || undefined,
            exclusion_reason: "central_identity_unverified",
            source: "central_contract",
          } as ProductIdentity,
  }));
  const ordered = orderOnlineSearchEntries(entries, mode);
  const pageEntries = ordered.slice(offset, offset + limit);
  const items = pageEntries.map(({ item, identity }) =>
    identity ? { ...item, identity } : { ...item });
  const reliableEntries = entries.filter((entry) => entry.identity?.reliable === true);
  const wouldEntries = entries.filter((entry) =>
    entry.identity?.would_include_in_on === true && entry.identity?.reliable !== true);
  const stateCounts: Record<string, number> = {};
  for (const entry of entries) {
    if (entry.identity?.state) {
      stateCounts[entry.identity.state] = (stateCounts[entry.identity.state] || 0) + 1;
    }
  }
  const totalDeclaredRaw = finiteCount(gateway.total_declared) ?? finiteCount(gateway.total);
  if ((gateway.total != null && finiteCount(gateway.total) == null) ||
      (gateway.total_declared != null && finiteCount(gateway.total_declared) == null)) {
    metadataIncoherent = true;
  }
  let totalDeclared = totalDeclaredRaw ?? fetchedCount;
  if (totalDeclared < fetchedCount) {
    // Totale dichiarato inferiore allo scaricato: incoerente, mai usato
    // per troncare conteggi/paginazione sotto il perimetro reale.
    metadataIncoherent = true;
    totalDeclared = fetchedCount;
  }
  const bound = Math.max(totalDeclared, fetchedCount);
  const gatewayScopeRaw = typeof gateway.counts_scope === "string" ? gateway.counts_scope
    : typeof gateway.identity?.counts_scope === "string" ? gateway.identity.counts_scope
    : typeof gateway.scope === "string" ? gateway.scope : null;
  const gatewayScope = gatewayScopeRaw && KNOWN_COUNTS_SCOPES.has(gatewayScopeRaw)
    ? gatewayScopeRaw : null;
  if (gatewayScopeRaw && !gatewayScope) metadataIncoherent = true;
  const broaderScope = Boolean(gatewayScope &&
    !["returned_page", "page_items_only"].includes(gatewayScope));
  // Conteggi/breakdown gateway più ampi accettati solo se coerenti con
  // modalità, totale e perimetro; altrimenti ricaduta sul fetched.
  const gatewayCount = (value: unknown): number | null => {
    const count = finiteCount(value);
    if (value != null && count == null) metadataIncoherent = true;
    return broaderScope && count != null && count <= bound ? count : null;
  };
  let gatewayReliable = gatewayCount(gateway.reliable_rows);
  let gatewayWould = gatewayCount(gateway.would_include_rows);
  if (mode !== "on" && gatewayReliable) { gatewayReliable = null; metadataIncoherent = true; }
  if (mode === "off" && gatewayWould) { gatewayWould = null; metadataIncoherent = true; }
  if (!mode && (gatewayReliable || gatewayWould)) {
    gatewayReliable = null; gatewayWould = null; metadataIncoherent = true;
  }
  if (gatewayReliable != null && gatewayWould != null &&
      gatewayReliable + gatewayWould > bound) {
    gatewayReliable = null; gatewayWould = null; metadataIncoherent = true;
  }
  let gatewayStateCounts: Record<string, number> | null = null;
  const rawCounts = gateway.identity?.counts;
  if (broaderScope && rawCounts && typeof rawCounts === "object" && !Array.isArray(rawCounts)) {
    const entriesCounts = Object.entries(rawCounts);
    const sum = entriesCounts.reduce(
      (total, [, n]) => total + (finiteCount(n) ?? Number.NaN), 0);
    if (entriesCounts.every(([, n]) => finiteCount(n) != null) && sum <= bound && mode) {
      gatewayStateCounts = Object.fromEntries(
        entriesCounts.filter(([, n]) => Number(n) > 0)) as Record<string, number>;
    } else {
      metadataIncoherent = true;
    }
  }
  const breakdownSum = (list: SupplierBreakdownEntry[] | null) =>
    list ? list.reduce((total, entry) => total + entry.rows, 0) : null;
  const gatewayBreakdown = (
    list: unknown, expectedRows: number | null, allRows = false,
  ): SupplierBreakdownEntry[] | null => {
    if (!broaderScope || list == null) return null;
    const merged = mergeSupplierBreakdown(list);
    if (!merged) { metadataIncoherent = true; return null; }
    const sum = breakdownSum(merged) ?? 0;
    if (sum > bound || (expectedRows != null && sum !== expectedRows) ||
        (allRows && sum < fetchedCount)) {
      metadataIncoherent = true;
      return null;
    }
    return merged;
  };
  const gatewaySuppliers = gatewayBreakdown(gateway.suppliers, null, true);
  const suppliers = gatewaySuppliers || supplierBreakdownNormalized(fetched);
  const suppliersReliable = mode === "on"
    ? gatewayBreakdown(gateway.suppliers_reliable, gatewayReliable) ||
      supplierBreakdownNormalized(reliableEntries.map((entry) => entry.item))
    : [];
  const suppliersWould = mode === "shadow"
    ? gatewayBreakdown(gateway.suppliers_would_include, gatewayWould) ||
      supplierBreakdownNormalized(wouldEntries.map((entry) => entry.item))
    : [];
  if (gateway.supplier_count_all != null &&
      finiteCount(gateway.supplier_count_all) !== suppliers.length &&
      broaderScope) {
    metadataIncoherent = true;
  }
  const fetchTruncated = Boolean(
    fetchedReturned > fetchCap ||
    totalDeclared > fetchedCount ||
    ((gateway.fetch_truncated === true || gateway.truncated === true) &&
      fetchedCount >= fetchCap),
  );
  const derivedOrdering = mode === "on"
    ? "reliable_tiers_first_diversified_by_supplier_within_tier"
    : "legacy_supplier_diversified";
  const declaredOrdering = typeof gateway.identity?.ordering === "string"
    ? gateway.identity.ordering
    : typeof gateway.ordering === "string" ? gateway.ordering : null;
  const orderingCoherent = !declaredOrdering || declaredOrdering === derivedOrdering ||
    (mode === "on" && ["reliable_first_then_supplier_diversified", "reliable_tiers_first"]
      .includes(declaredOrdering)) ||
    (mode !== "on" && declaredOrdering === "legacy_date_diversified_by_supplier");
  if (!orderingCoherent) metadataIncoherent = true;
  const ordering = orderingCoherent && declaredOrdering ? declaredOrdering : derivedOrdering;
  const usedBroader = Boolean(
    gatewayReliable != null || gatewayWould != null || gatewayStateCounts ||
    Boolean(gatewaySuppliers),
  );
  const countsScope = broaderScope && usedBroader
    ? gatewayScope
    : "fetched_cap_before_pagination";
  const hasMore = offset + items.length < fetchedCount;
  return {
    enabled: true,
    items,
    count: items.length,
    returned: items.length,
    // total = perimetro raggiungibile con paginazione; il totale
    // dichiarato gateway (se più ampio) resta separato.
    total: fetchedCount,
    total_declared: totalDeclared,
    fetched_count: fetchedCount,
    fetched: fetchedCount,
    fetched_returned: fetchedReturned,
    fetch_limit: fetchCap,
    fetch_cap: fetchCap,
    fetch_truncated: fetchTruncated,
    truncated: fetchTruncated,
    has_more: hasMore,
    next_offset: hasMore ? offset + limit : null,
    beyond_pool: fetchedCount > 0 && offset >= fetchedCount,
    offset,
    limit,
    source: "supabase",
    scope: typeof gateway.scope === "string" && KNOWN_COUNTS_SCOPES.has(gateway.scope)
      ? gateway.scope : "central_online_fetched_cap",
    counts_scope: countsScope,
    metadata_incoherent: metadataIncoherent || undefined,
    suppliers,
    supplier_count: suppliers.length,
    supplier_count_all: suppliers.length,
    suppliers_reliable: suppliersReliable,
    supplier_count_reliable: suppliersReliable.length,
    suppliers_would_include: suppliersWould,
    supplier_count_would_include: suppliersWould.length,
    reliable_rows: gatewayReliable ?? reliableEntries.length,
    would_include_rows: gatewayWould ?? wouldEntries.length,
    identity: {
      mode,
      producer_modes: producerModes,
      mode_mixed: modeMixed || undefined,
      consumer_mode_missing: !mode || undefined,
      ordering,
      ordering_declared: declaredOrdering || undefined,
      counts: gatewayStateCounts || stateCounts,
      counts_scope: countsScope,
    },
  };
}

/** Scope/troncamento ricerca online: fetched vs totale dichiarato. */
export function onlineSearchScopeText(payload: any): string {
  if (!payload) return "";
  const fetched = finiteCount(payload.fetched_count) ?? finiteCount(payload.fetched);
  const fetchedReturned = finiteCount(payload.fetched_returned);
  const totalDeclared = finiteCount(payload.total_declared) ?? finiteCount(payload.total);
  const cap = finiteCount(payload.fetch_cap) ?? finiteCount(payload.fetch_limit);
  const parts: string[] = [];
  if (fetched != null) {
    parts.push(`perimetro scaricato ${fetched} righe${cap ? ` (cap ${cap})` : ""}`);
  }
  if (fetchedReturned != null && fetched != null && fetchedReturned > fetched) {
    parts.push(`gateway ha restituito ${fetchedReturned} righe oltre il cap: perimetro tagliato a ${fetched}`);
  }
  if (totalDeclared != null && fetched != null && totalDeclared > fetched) {
    parts.push(`totale dichiarato ${totalDeclared}: paginazione solo sul perimetro scaricato`);
  } else if (totalDeclared != null && fetched != null && totalDeclared < fetched) {
    parts.push(`totale dichiarato ${totalDeclared} inferiore al perimetro scaricato ${fetched}: metadata incoerenti`);
  } else if (payload.truncated || payload.fetch_truncated) {
    parts.push("totale archivio non dichiarato oltre il cap");
  }
  if (payload.truncated || payload.fetch_truncated) {
    parts.push("fetch troncato al cap: possono esserci altri risultati oltre il perimetro, restringi la ricerca");
  }
  if (payload.metadata_incoherent) {
    parts.push("metadata gateway incoerenti: conteggi ricalcolati sul perimetro scaricato");
  }
  if (payload.identity?.consumer_mode_missing) {
    parts.push("modalità consumatore non dichiarata dal gateway: identità non verificata, ordine legacy");
  }
  if (payload.identity?.mode_mixed) {
    parts.push(`produttori identità misti (${(payload.identity.producer_modes || []).join("/")})`);
  }
  const countsScope = payload.counts_scope || payload.identity?.counts_scope;
  if (countsScope) parts.push(`conteggi: ${identityScopeLabel(countsScope)}`);
  if (payload.scope) parts.push(`ambito: ${identityScopeLabel(payload.scope)}`);
  const offset = finiteCount(payload.offset);
  const limit = finiteCount(payload.limit);
  if (offset != null && limit != null) {
    parts.push(`pagina offset ${offset}, limite ${limit}`);
  }
  if (payload.beyond_pool) parts.push("pagina oltre il perimetro scaricato");
  else if (payload.has_more && finiteCount(payload.next_offset) != null) {
    parts.push(`altre righe nel perimetro (prossimo offset ${payload.next_offset})`);
  }
  return parts.join(" · ");
}

export function searchOrderingLabel(source: any): string {
  const ordering = source?.ordering || source?.identity?.ordering;
  const mode = source?.mode || source?.identity?.mode;
  const reliableOrdering = ordering === "reliable_tiers_first_diversified_by_supplier_within_tier" ||
    ordering === "reliable_first_then_supplier_diversified" ||
    ordering === "reliable_tiers_first";
  const legacyOrdering = ordering === "legacy_date_diversified_by_supplier" ||
    ordering === "legacy_supplier_diversified";
  if (reliableOrdering) {
    return mode === "on"
      ? "affidabili prima per tier, diversificazione fornitori dentro ogni tier"
      : "legacy invariato: data diversificata per fornitore (ordinamento affidabili dichiarato incoerente con la modalità, ignorato)";
  }
  if (legacyOrdering) {
    return mode === "shadow"
      ? "legacy invariato: data diversificata per fornitore; anteprima separata"
      : "legacy: data diversificata per fornitore";
  }
  if (ordering) return "ordinamento dichiarato dal backend";
  if (mode === "on") return "affidabili prima per tier, diversificazione fornitori dentro ogni tier";
  if (mode === "shadow") return "legacy invariato: data diversificata per fornitore; anteprima separata";
  if (mode === "off") return "legacy: data diversificata per fornitore";
  return "legacy: data diversificata per fornitore (modalità consumatore non dichiarata)";
}

export function identityCandidateCapText(source: any): string {
  const identity = source?.identity || source || {};
  const get = (key: string) => source?.[key] ?? identity[key];
  const count = (key: string) => finiteCount(get(key));
  const parts: string[] = [];
  const candidatesReturned = count("identity_candidates_returned");
  const candidatesLimit = count("identity_candidate_limit");
  if (get("identity_candidates_returned") != null || get("identity_candidate_limit") != null) {
    const totalInScan = count("identity_candidates_total_in_scan");
    const incoherent = candidatesReturned != null && candidatesLimit != null &&
      candidatesReturned > candidatesLimit;
    parts.push(
      `candidati identità ${candidatesReturned ?? "non dichiarato"}${totalInScan != null ? ` di ${totalInScan} nella scansione` : ""} (max ${candidatesLimit ?? "non dichiarato"}${get("identity_candidates_truncated") ? ", troncati: altri oltre il cap" : ", non troncati"}${incoherent ? ", metadata incoerenti" : ""})`,
    );
  }
  const scanLimit = count("identity_candidate_scan_limit");
  if (get("identity_candidate_scan_limit") != null || get("identity_candidate_scan_truncated") != null) {
    parts.push(
      `scansione candidati max ${scanLimit ?? "non dichiarato"}${get("identity_candidate_scan_truncated") ? " (troncata: scansione incompleta)" : " (non troncata)"}`,
    );
  }
  const rowsReturned = count("identity_candidate_rows_returned");
  const rowsLimit = count("identity_candidate_rows_limit");
  if (get("identity_candidate_rows_returned") != null || get("identity_candidate_rows_limit") != null) {
    const fetched = count("identity_candidate_rows_fetched");
    const incoherent = rowsReturned != null && rowsLimit != null && rowsReturned > rowsLimit;
    parts.push(
      `righe identità restituite ${rowsReturned ?? "non dichiarato"}${fetched != null ? ` (lette ${fetched})` : ""} (max ${rowsLimit ?? "non dichiarato"}${get("identity_candidate_rows_truncated") ? ", troncate: altre oltre il cap" : ", non troncate"}${incoherent ? ", metadata incoerenti" : ""})`,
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
 * o would-include. Usa solo campi propagati dal backend/online, sanificati.
 */
export function identitySearchCountsText(payload: any, options: { pageScope?: boolean } = {}): string {
  if (!payload) return "";
  const identity = payload.identity || {};
  const mode = identity.mode || payload.mode;
  const countsScope = payload.counts_scope || identity.counts_scope;
  const scope = options.pageScope || countsScope === "returned_page" || countsScope === "page_items_only"
    ? " nella pagina restituita"
    : countsScope === "fetched_cap_before_pagination" || countsScope === "fetched_deduped_before_limit"
      ? " nel perimetro scaricato prima della paginazione"
      : countsScope ? ` (${identityScopeLabel(countsScope)})` : "";
  if (mode !== "shadow" && mode !== "on") {
    if (identity.consumer_mode_missing || identity.mode_mixed) {
      const counts = identity.counts || payload.identity_counts;
      const unknown = counts && typeof counts === "object" ? finiteCount(counts.unknown) : null;
      return [
        "modalità consumatore non dichiarata: identità non verificata",
        unknown != null ? `${unknown} righe senza identità verificata${scope}` : "",
        identity.mode_mixed
          ? `produttori misti (${(identity.producer_modes || []).join("/")})` : "",
      ].filter(Boolean).join(" · ");
    }
    return "";
  }
  const parts: string[] = [];
  const counts = identity.counts || payload.identity_counts;
  if (counts && typeof counts === "object") {
    const entries = Object.entries(counts)
      .filter(([, n]) => finiteCount(n) != null && Number(n) > 0);
    if (entries.length) {
      parts.push(`stati identità${scope}: ${entries.map(([state, n]) => `${identityStateCountLabel(state, mode)} ${n}`).join(" · ")}`);
    }
  }
  const reliableRows = finiteCount(payload.reliable_rows) ??
    finiteCount(payload.summary_reliable?.rows) ??
    (mode === "on" ? finiteCount(payload.summary?.rows) : null);
  if (mode === "on" && reliableRows != null) parts.push(`${reliableRows} righe affidabili${scope}`);
  const wouldRows = finiteCount(payload.would_include_rows) ??
    finiteCount(payload.summary_would_include?.rows) ??
    finiteCount(payload.preview_would_include_rows) ??
    finiteCount(identity.preview_would_include_rows);
  if (mode === "shadow" && wouldRows != null) {
    parts.push(`${wouldRows} righe sarebbero incluse in anteprima${scope} (non applicate)`);
  }
  const supplierAll = finiteCount(payload.supplier_count_all) ??
    (mode === "on" ? null : finiteCount(payload.supplier_count));
  const supplierReliable = finiteCount(payload.supplier_count_reliable);
  const supplierWould = finiteCount(payload.supplier_count_would_include);
  if (mode === "on" && supplierReliable != null) {
    parts.push(`${supplierReliable} fornitori affidabili${scope}${supplierAll != null ? ` su ${supplierAll} fornitori complessivi` : ""}`);
  } else if (mode === "shadow" && supplierWould != null) {
    parts.push(`${supplierAll ?? finiteCount(payload.supplier_count) ?? "?"} fornitori legacy${scope}; in anteprima sarebbero ${supplierWould} fornitori (non applicati)`);
  } else if (supplierAll != null) {
    parts.push(`${supplierAll} fornitori${scope}`);
  }
  if (identity.mode_mixed) {
    parts.push(`produttori identità misti (${(identity.producer_modes || []).join("/")}), convertiti per modalità consumatore`);
  }
  return parts.join(" · ");
}

export function supplierCodesInlineText(codes: any): string {
  if (!codes) return "";
  const list = Array.isArray(codes) ? codes : [codes];
  return list.map((entry: any) => {
    if (typeof entry === "string") return entry;
    const code = entry?.code || entry?.supplier_code || "";
    const supplier = entry?.supplier_name || entry?.supplier || "";
    return supplier && code ? `${supplier}: ${code}` : code;
  }).filter(Boolean).join(", ");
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
      ((effectiveMode === "on" && isMultiProductReliable(registerIdentity)) ||
       (effectiveMode === "shadow" && isMultiProductPreview(registerIdentity)) ||
       (effectiveMode === "on" && registerIdentity.state === "mixed_reliable" && registerIdentity.reliable) ||
       (effectiveMode === "shadow" && registerIdentity.state === "mixed_preview" && registerIdentity.would_include_in_on))) {
    return false;
  }
  if (invoice.identity && isIdentityToReview({ ...invoice.identity, mode: invoice.identity.mode || effectiveMode })) {
    return true;
  }
  const stateCounts = invoice.identity_states || invoice.identity_state_counts;
  if (stateCounts && typeof stateCounts === "object") {
    for (const [state, count] of Object.entries(stateCounts)) {
      if (!Number(count)) continue;
      if (state === "multi_product_reliable" || state === "multi_product_preview") {
        // Solo aggregato coerente strict (modalità giusta inclusa) non è
        // review: conteggio multi senza identity verificabile, o con
        // modalità opposta, è da verificare.
        const coherent = state === "multi_product_reliable"
          ? Boolean(effectiveMode === "on" && registerIdentity && isMultiProductReliable(registerIdentity))
          : Boolean(effectiveMode === "shadow" && registerIdentity && isMultiProductPreview(registerIdentity));
        if (!coherent) return true;
        continue;
      }
      if (state === "mixed_reliable") {
        if (!(effectiveMode === "on" && invoice.identity?.reliable)) return true;
        continue;
      }
      if (state === "mixed_preview") {
        if (!(effectiveMode === "shadow" && invoice.identity?.would_include_in_on)) return true;
        continue;
      }
      if (state === "confirmed") continue;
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

const ORDERS_VIEW_LABELS: Record<string, string> = {
  movements: "movimenti", summary: "riepilogo", deliveries: "consegne",
  prices: "prezzi", invoices: "fatture", xml_checks: "controlli XML",
  verify_rows: "verifiche",
};

/**
 * Metadata paginazione/limiti sanificati (Infinity/stringhe/negativi
 * dichiarati incoerenti, mai stampati): totali per vista ordini,
 * has_more/next_offset/beyond, troncamento e ambito checks intero pool.
 */
export function payloadLimitText(source: any): string {
  if (!source || typeof source !== "object") return "";
  const pagination = source.pagination || source.page_info || source.meta?.pagination ||
    source.checks?.pagination;
  const limits = source.limits || source.meta?.limits;
  const incoherent: string[] = [];
  const count = (value: unknown, label: string): number | null => {
    if (value == null) return null;
    const parsed = finiteCount(value);
    if (parsed == null) incoherent.push(label);
    return parsed;
  };
  const truncated = Boolean(
    source.truncated === true || source.is_truncated === true ||
    source.rows_truncated === true || source.suppliers_truncated === true ||
    source.checks?.truncated === true || source.checks?.rows_truncated === true ||
    pagination?.truncated === true || limits?.truncated === true,
  );
  const limit = count(
    source.limit ?? source.row_limit ?? source.max_rows ??
    source.checks?.limit ?? source.checks?.row_limit ??
    pagination?.limit ?? pagination?.page_size ?? limits?.limit ?? limits?.max_rows,
    "limite",
  );
  const offset = count(pagination?.offset ?? source.offset, "offset");
  const totals = pagination?.totals && typeof pagination.totals === "object"
    ? pagination.totals : null;
  const returnedByView = pagination?.returned && typeof pagination.returned === "object"
    ? pagination.returned : null;
  const viewBits: string[] = [];
  let viewsTruncated = false;
  let viewsBeyond = false;
  if (totals) {
    for (const [view, totalValue] of Object.entries(totals)) {
      const total = count(totalValue, `totale ${view}`);
      const returned = returnedByView ? count(returnedByView[view], `restituite ${view}`) : null;
      if (total == null) continue;
      const label = ORDERS_VIEW_LABELS[view] || italianCodeLabel(view).toLowerCase();
      if (returned != null) {
        viewBits.push(`${label} ${returned} di ${total}`);
        if ((offset ?? 0) + returned < total) viewsTruncated = true;
        if (total > 0 && (offset ?? 0) >= total) viewsBeyond = true;
        if (returned > total) incoherent.push(`restituite ${view} oltre il totale`);
      } else {
        viewBits.push(`${label} totale ${total}`);
      }
    }
  }
  const total = count(
    source.total_rows ?? source.total ?? pagination?.total ??
    pagination?.total_rows ?? limits?.total, "totale",
  );
  const returned = count(
    source.returned_rows ??
    (typeof source.returned === "number" ? source.returned : undefined) ??
    (typeof pagination?.returned === "number" ? pagination.returned : undefined) ??
    pagination?.count, "restituite",
  );
  const hasMore = pagination?.has_more === true || source.has_more === true ||
    viewsTruncated;
  const nextOffset = count(pagination?.next_offset ?? source.next_offset, "prossimo offset");
  const beyond = pagination?.beyond_pool === true || source.beyond_pool === true ||
    viewsBeyond ||
    Boolean(total != null && total > 0 && offset != null && offset >= total);
  if (truncated || pagination || limits || limit != null || viewBits.length) {
    const bits = [
      viewBits.length ? `viste caricate: ${viewBits.join(" · ")}` : null,
      !viewBits.length && returned != null && total != null
        ? `caricate ${returned} di ${total} righe` : null,
      limit != null ? `limite backend ${limit} per vista` : null,
      offset != null && offset > 0 ? `offset ${offset}` : null,
      beyond ? "pagina oltre il pool dichiarato" : null,
      hasMore && !beyond
        ? `altre righe nel pool${nextOffset != null ? ` (prossimo offset ${nextOffset})` : ""}`
        : null,
      hasMore && beyond ? "has_more dichiarato oltre il pool: metadata incoerenti" : null,
      truncated || viewsTruncated
        ? "payload troncato/paginato dal backend: export limitato alle righe caricate"
        : "limite backend dichiarato",
      pagination?.scope === "page_after_sort_checks_full_pool_aggregates_deferred_to_page"
        ? "checks/totali sull'intero pool, aggregati solo per la pagina"
        : typeof pagination?.scope === "string" && pagination.scope !== "full_pool"
          ? `ambito paginazione: ${italianCodeLabel(pagination.scope).toLowerCase()}`
          : null,
      pagination?.price_history
        ? `history prezzi: limite ${count(pagination.price_history.limit, "history_limit") ?? "non dichiarato"} per articolo${pagination.price_history.truncated === true ? ", troncata per alcuni articoli" : ""}`
        : null,
      incoherent.length ? `metadata incoerenti (${[...new Set(incoherent)].join(", ")})` : null,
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

export const SUPPLIER_ORDERS_PAGE_LIMIT = 200;

/** URL pagina ordini/foglio: paginazione backend esistente limit/offset. */
export function supplierOrdersPageUrl(
  supplier: string,
  options: { year?: number | null; limit?: number; offset?: number; historyLimit?: number } = {},
): string {
  const limit = Math.max(0, finiteCount(options.limit) ?? SUPPLIER_ORDERS_PAGE_LIMIT);
  const offset = finiteCount(options.offset) ?? 0;
  const historyLimit = finiteCount(options.historyLimit) ?? 0;
  const year = finiteCount(options.year);
  return `/central/supplier-orders?supplier=${encodeURIComponent(supplier)}` +
    `${year ? `&year=${year}` : ""}&limit=${limit}&offset=${offset}` +
    // La UI ordini non mostra la history prezzi per articolo: 0 evita
    // payload pesanti se il backend espone history_limit (ignorato
    // senza danno dalle route che non lo dichiarano ancora).
    `&history_limit=${historyLimit}`;
}

/** URL Excel foglio: max_rows_per_sheet solo se scelto esplicitamente. */
export function supplierOrdersExportUrl(
  supplier: string,
  options: { year?: number | null; maxRowsPerSheet?: number | null } = {},
): string {
  const year = finiteCount(options.year);
  const maxRows = finiteCount(options.maxRowsPerSheet);
  return `/central/supplier-orders/export?supplier=${encodeURIComponent(supplier)}` +
    `${year ? `&year=${year}` : ""}` +
    `${maxRows != null ? `&max_rows_per_sheet=${maxRows}` : ""}`;
}

/**
 * Accumula una pagina ordini successiva senza perdere checks/totali:
 * liste viste concatenate, checks/pagination dell'ultima risposta
 * (intero pool), verify_rows/xml_checks concatenati.
 */
export function mergeSupplierOrdersPage(previous: any, next: any): any {
  if (!previous) return next;
  if (!next) return previous;
  const concat = (a: any, b: any) => [...(Array.isArray(a) ? a : []), ...(Array.isArray(b) ? b : [])];
  return {
    ...next,
    movements: concat(previous.movements, next.movements),
    summary: concat(previous.summary, next.summary),
    prices: concat(previous.prices, next.prices),
    invoices: concat(previous.invoices, next.invoices),
    xml_checks: concat(previous.xml_checks, next.xml_checks),
    deliveries: {
      ...(next.deliveries || {}),
      rows: concat(previous.deliveries?.rows, next.deliveries?.rows),
    },
    checks: {
      ...(next.checks || {}),
      verify_rows: concat(previous.checks?.verify_rows, next.checks?.verify_rows),
    },
  };
}

/** Metadata history dettaglio/report se il payload li espone. */
export function historyDetailMetaText(detail: any): string {
  if (!detail || typeof detail !== "object") return "";
  const parts: string[] = [];
  const total = finiteCount(detail.history_total);
  const returned = finiteCount(detail.history_returned) ??
    (Array.isArray(detail.history) ? detail.history.length : null);
  const limit = finiteCount(detail.history_limit);
  if (total != null || returned != null || limit != null || detail.history_truncated != null) {
    parts.push(
      `storico backend: ${returned ?? "non dichiarato"} righe restituite` +
      `${total != null ? ` di ${total}` : ""}` +
      `${limit != null ? ` (limite ${limit})` : ""}` +
      `${detail.history_truncated === true ? ", troncato dal backend" : ""}` +
      `${total != null && returned != null && returned > total ? ", metadata incoerenti" : ""}`,
    );
  }
  const aliasesTotal = finiteCount(detail.aliases_total ?? detail.identity?.aliases_total);
  const aliasesReturned = Array.isArray(detail.aliases) ? detail.aliases.length : null;
  if (aliasesTotal != null || detail.aliases_truncated === true ||
      detail.identity?.aliases_truncated === true) {
    parts.push(
      `alias: ${aliasesReturned ?? "non dichiarato"} restituiti` +
      `${aliasesTotal != null ? ` di ${aliasesTotal}` : ""}` +
      `${detail.aliases_truncated === true || detail.identity?.aliases_truncated === true
        ? ", elenco troncato dal backend (conteggi completi a parte)" : ""}`,
    );
  }
  const codesTotal = finiteCount(detail.identity?.supplier_codes_total);
  if (codesTotal != null || detail.identity?.supplier_codes_truncated === true) {
    const codesReturned = Array.isArray(detail.identity?.supplier_codes)
      ? detail.identity.supplier_codes.length : null;
    parts.push(
      `codici fornitore: ${codesReturned ?? "non dichiarato"} restituiti` +
      `${codesTotal != null ? ` di ${codesTotal}` : ""}` +
      `${detail.identity?.supplier_codes_truncated === true ? ", elenco troncato" : ""}`,
    );
  }
  return parts.join(" · ");
}

export function excludedPointsMetaText(payload: any): string {
  if (!payload || typeof payload !== "object") return "";
  const total = finiteCount(payload.excluded_points_total);
  const returned = finiteCount(payload.excluded_points_returned) ??
    (Array.isArray(payload.excluded_identity_points)
      ? payload.excluded_identity_points.length : null);
  const limit = finiteCount(payload.excluded_points_limit);
  if (total == null && returned == null && limit == null &&
      payload.excluded_points_truncated == null) return "";
  return `punti esclusi dichiarati ${returned ?? "non dichiarato"} di ${total ?? "non dichiarato"}` +
    `${limit != null ? ` (cap ${limit})` : ""}` +
    `${payload.excluded_points_truncated === true ? ", elenco troncato dal backend" : ""}` +
    `${total != null && returned != null && returned > total ? ", metadata incoerenti" : ""}`;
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


/**
 * Pila Escape top-level: un solo handler (l'ultimo registrato, cioè
 * l'ultimo livello aperto: modale fattura > dettaglio > articolo)
 * chiude a ogni Escape; gli altri livelli restano aperti e il focus
 * torna all'opener del livello chiuso.
 */
export type EscapeHandler = () => void;

export function createEscapeStack() {
  const stack: Array<{ id: number; handler: EscapeHandler }> = [];
  let nextId = 1;
  return {
    register(handler: EscapeHandler): () => void {
      const id = nextId++;
      stack.push({ id, handler });
      return () => {
        const index = stack.findIndex((entry) => entry.id === id);
        if (index >= 0) stack.splice(index, 1);
      };
    },
    handleEscape(): boolean {
      const top = stack[stack.length - 1];
      if (!top) return false;
      top.handler();
      return true;
    },
    get size() { return stack.length; },
  };
}

const globalEscapeStack = createEscapeStack();
let escapeListenerInstalled = false;

export function registerEscapeHandler(handler: EscapeHandler): () => void {
  if (typeof window !== "undefined" && !escapeListenerInstalled) {
    escapeListenerInstalled = true;
    window.addEventListener("keydown", (event) => {
      if (event.key !== "Escape" || event.defaultPrevented) return;
      // Campi di ricerca/autocomplete gestiscono Escape localmente
      // (chiusura lista/filtro) prima dei livelli dettaglio.
      const target = event.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" ||
          target.tagName === "SELECT") &&
          target.getAttribute("role") === "combobox") return;
      if (globalEscapeStack.handleEscape()) event.preventDefault();
    });
  }
  return globalEscapeStack.register(handler);
}

/** Focus all'opener se ancora nel DOM, altrimenti al fallback. */
export function restoreFocus(
  opener: HTMLElement | null | undefined,
  fallbackId?: string,
): void {
  const target = opener?.isConnected
    ? opener
    : fallbackId && typeof document !== "undefined"
      ? document.getElementById(fallbackId)
      : null;
  target?.focus();
}


/** Shaping pagina fatture online: metadata sanificati, consumer fail-closed. */
export function shapeOnlineInvoicePage(gateway: any, options: { limit: number; offset: number }): any {
  const data = gateway || {};
  const items = Array.isArray(data.items) ? data.items : [];
  const limit = Math.max(1, finiteCount(options.limit) || 50);
  const offset = finiteCount(options.offset) ?? 0;
  const totalDeclaredRaw = finiteCount(data.total_declared) ?? finiteCount(data.total);
  let metadataIncoherent = Boolean(
    (data.total != null && finiteCount(data.total) == null) ||
    (data.total_declared != null && finiteCount(data.total_declared) == null) ||
    (totalDeclaredRaw != null && totalDeclaredRaw < offset + items.length),
  );
  const total = Math.max(totalDeclaredRaw ?? offset + items.length, offset + items.length);
  const mode = ["off", "shadow", "on"].includes(data.identity?.mode)
    ? data.identity.mode
    : ["off", "shadow", "on"].includes(data.mode) ? data.mode : undefined;
  const suppliers = mergeSupplierBreakdown(data.suppliers) || undefined;
  if (data.suppliers != null && !suppliers) metadataIncoherent = true;
  const suppliersReliable = mode === "on"
    ? mergeSupplierBreakdown(data.suppliers_reliable) || undefined : undefined;
  const suppliersWould = mode === "shadow"
    ? mergeSupplierBreakdown(data.suppliers_would_include) || undefined : undefined;
  const hasMore = offset + items.length < total;
  return {
    enabled: true,
    items,
    count: items.length,
    returned: items.length,
    total,
    total_declared: total,
    fetched_count: items.length,
    fetch_truncated: data.fetch_truncated === true || data.truncated === true || undefined,
    truncated: data.truncated === true || data.fetch_truncated === true || undefined,
    has_more: hasMore,
    next_offset: hasMore ? offset + limit : null,
    beyond_pool: total > 0 && offset >= total,
    offset,
    limit,
    source: "supabase",
    scope: typeof data.scope === "string" && KNOWN_COUNTS_SCOPES.has(data.scope)
      ? data.scope : "central_online_page_cap",
    counts_scope: typeof data.counts_scope === "string" && KNOWN_COUNTS_SCOPES.has(data.counts_scope)
      ? data.counts_scope : undefined,
    metadata_incoherent: metadataIncoherent || undefined,
    identity: mode
      ? { ...(data.identity || {}), mode }
      : { consumer_mode_missing: true },
    suppliers,
    supplier_count: suppliers?.length,
    supplier_count_all: suppliers?.length,
    suppliers_reliable: suppliersReliable,
    supplier_count_reliable: suppliersReliable?.length,
    suppliers_would_include: suppliersWould,
    supplier_count_would_include: suppliersWould?.length,
    reliable_rows: mode === "on" ? finiteCount(data.reliable_rows) ?? undefined : undefined,
    would_include_rows: mode === "shadow"
      ? finiteCount(data.would_include_rows) ?? undefined : undefined,
  };
}
