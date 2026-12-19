/**
 * Scheda prodotto economica (slice 6 «Nomi e valori») — logica di
 * presentazione pura per la rotta locale `GET /api/products/{id}/economic-card`
 * (slice 5). Qui non si calcola nessun numero economico nuovo: si traducono
 * in testi leggibili i valori che il servizio ha già dichiarato, compresi
 * i limiti (copertura del normalizzato, gruppi non confrontabili con il
 * loro motivo, voci valore senza scheda). Nessun dato viene inventato:
 * ciò che la scheda non dichiara resta «—» o un messaggio esplicito.
 */

export interface EconomicCoverage {
  rows_total?: number | null;
  priced_rows?: number | null;
  rows_without_valid_price?: number | null;
  rows_with_normalized_price?: number | null;
  rows_without_normalized_price?: number | null;
  normalized_coverage_pct?: number | null;
}

export interface EconomicPriceChange {
  date?: string | null;
  price?: number | null;
  previous_price?: number | null;
  change_eur?: number | null;
  change_pct?: number | null;
  trend?: string | null;
}

export interface EconomicSeries {
  basis?: string | null;
  currency?: string | null;
  unit?: string | null;
  pack?: { label?: string | null } | null;
  comparable_across_suppliers?: boolean | null;
  comparability_reason?: string | null;
  observations?: number | null;
  price_changes?: EconomicPriceChange[] | null;
  changes_count?: number | null;
}

export interface EconomicSupplier {
  supplier_id?: number | null;
  supplier_name?: string | null;
  rows_total?: number | null;
  first_date?: string | null;
  last_date?: string | null;
  latest_price?: {
    raw_price?: number | null;
    raw_unit?: string | null;
    currency?: string | null;
    date?: string | null;
  } | null;
  latest_normalized_price?: {
    normalized_price?: number | null;
    normalized_unit?: string | null;
    currency?: string | null;
    date?: string | null;
  } | null;
  coverage?: EconomicCoverage | null;
  price_series?: EconomicSeries[] | null;
}

export interface EconomicComparisonGroup {
  basis?: string | null;
  currency?: string | null;
  unit?: string | null;
  pack?: { label?: string | null } | null;
  suppliers?: Array<{
    supplier_id?: number | null;
    supplier_name?: string | null;
    price?: number | null;
    date?: string | null;
  }> | null;
  lowest?: { supplier_name?: string | null; price?: number | null } | null;
  highest?: { supplier_name?: string | null; price?: number | null } | null;
  spread_eur?: number | null;
  spread_pct?: number | null;
  reason?: string | null;
  comparability_reason?: string | null;
}

export interface EconomicCard {
  available?: boolean | null;
  reason?: string | null;
  message?: string | null;
  entry_type?: { entry_type?: string | null } | null;
  period?: { first_date?: string | null; last_date?: string | null } | null;
  coverage?: EconomicCoverage | null;
  suppliers?: EconomicSupplier[] | null;
  comparability?: {
    status?: string | null;
    comparisons?: EconomicComparisonGroup[] | null;
    non_comparable?: EconomicComparisonGroup[] | null;
  } | null;
  notes?: string[] | null;
}

const numberIt = new Intl.NumberFormat("it-IT", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

export function economicCardUrl(productId: number): string {
  return `/products/${productId}/economic-card`;
}

/** Prezzo con valuta dichiarata dalla scheda; mai una valuta presunta diversa. */
export function formatCardMoney(value: number | null | undefined, currency?: string | null): string {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  const code = String(currency || "EUR").toUpperCase();
  try {
    return new Intl.NumberFormat("it-IT", { style: "currency", currency: code }).format(Number(value));
  } catch {
    return `${numberIt.format(Number(value))} ${code}`;
  }
}

/** Variazione percentuale con segno esplicito: «+20,00%», «−25,00%». */
export function formatChangePct(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  const formatted = numberIt.format(Math.abs(Number(value)));
  if (Number(value) > 0) return `+${formatted}%`;
  if (Number(value) < 0) return `−${formatted}%`;
  return `${formatted}%`;
}

export function trendLabel(trend: string | null | undefined): string {
  switch (trend) {
    case "up": return "Aumento";
    case "down": return "Ribasso";
    case "initial": return "Primo prezzo";
    case "same": return "Invariato";
    default: return "Variazione";
  }
}

/** Etichetta leggibile della classe effettiva (slice 2) di una voce. */
export function entryTypeLabel(value: string | null | undefined): string {
  switch (value) {
    case "prodotto": return "Prodotto";
    case "utenza": return "Utenza";
    case "servizio": return "Servizio";
    case "fiscale": return "Voce fiscale";
    case "spesa_accessoria": return "Spesa accessoria";
    case "dubbio": return "Tipo non certo";
    default: return value ? String(value) : "Tipo non dichiarato";
  }
}

/**
 * Motivo di non confrontabilità in linguaggio semplice. I gruppi non
 * confrontabili non producono mai un numero fuso: si mostra solo il motivo.
 */
export function nonComparableReasonLabel(reason: string | null | undefined): string {
  switch (reason) {
    case "normalized_price_missing_pack_unknown":
      return "Prezzo normalizzato assente e confezione non nota: i prezzi grezzi di unità o confezioni diverse non sono confrontabili.";
    case "single_supplier_in_group":
      return "Un solo fornitore in questo gruppo: nessun confronto tra fornitori è possibile.";
    case "raw_unit_missing":
      return "Unità di vendita assente sulle righe: il confronto non è possibile.";
    default:
      return "Gruppo non confrontabile con gli altri prezzi dichiarati.";
  }
}

export function basisLabel(basis: string | null | undefined): string {
  return basis === "normalized" ? "Prezzo normalizzato" : "Prezzo grezzo";
}

/** Copertura del prezzo normalizzato, dichiarata così come la calcola il servizio. */
export function coverageText(coverage: EconomicCoverage | null | undefined): string {
  if (!coverage) return "Copertura del prezzo normalizzato non dichiarata dalla scheda.";
  const priced = coverage.priced_rows ?? 0;
  if (!priced) return "Nessuna riga con prezzo valido: la copertura del prezzo normalizzato non è calcolabile.";
  const withNormalized = coverage.rows_with_normalized_price ?? 0;
  const withoutNormalized = coverage.rows_without_normalized_price ?? Math.max(0, priced - withNormalized);
  const pct = coverage.normalized_coverage_pct;
  const pctText = pct != null && Number.isFinite(Number(pct)) ? ` (${numberIt.format(Number(pct))}%)` : "";
  return `Prezzo normalizzato disponibile su ${withNormalized} di ${priced} righe con prezzo${pctText} · ${withoutNormalized} senza prezzo normalizzato`;
}

export interface EconomicChangeView {
  date: string | null;
  priceText: string;
  changeText: string;
  trendLabel: string;
  trend: string | null;
}

export interface EconomicSeriesView {
  key: string;
  basisLabel: string;
  unit: string | null;
  currency: string | null;
  packLabel: string | null;
  comparableAcrossSuppliers: boolean;
  reasonText: string | null;
  changes: EconomicChangeView[];
}

export interface EconomicSupplierView {
  supplierId: number | null;
  name: string;
  rowsTotal: number;
  periodText: string | null;
  latestRawText: string;
  latestNormalizedText: string;
  coverageText: string;
  series: EconomicSeriesView[];
}

export interface EconomicComparisonView {
  key: string;
  groupLabel: string;
  lowestText: string;
  highestText: string;
  spreadText: string;
}

export interface EconomicNonComparableView {
  key: string;
  groupLabel: string;
  reasonText: string;
}

export type EconomicCardView =
  | { kind: "unavailable"; unavailableText: string; entryTypeLabel: string | null }
  | { kind: "empty"; coverageText: string }
  | {
      kind: "ready";
      coverageText: string;
      periodText: string | null;
      suppliers: EconomicSupplierView[];
      comparisons: EconomicComparisonView[];
      nonComparable: EconomicNonComparableView[];
      notes: string[];
    };

function groupLabel(group: EconomicComparisonGroup, index: number): string {
  const parts = [basisLabel(group.basis)];
  if (group.unit) parts.push(`unità ${group.unit}`);
  if (group.pack?.label) parts.push(`confezione ${group.pack.label}`);
  if (group.currency) parts.push(group.currency);
  const count = Array.isArray(group.suppliers) ? group.suppliers.length : 0;
  if (count) parts.push(count === 1 ? "1 fornitore" : `${count} fornitori`);
  return parts.join(" · ") || `Gruppo ${index + 1}`;
}

function seriesView(series: EconomicSeries, supplierIndex: number, seriesIndex: number): EconomicSeriesView {
  const currency = series.currency || "EUR";
  const changes = (Array.isArray(series.price_changes) ? series.price_changes : []).map((change) => ({
    date: change.date || null,
    priceText: `${formatCardMoney(change.price, currency)}${series.unit ? ` / ${series.unit}` : ""}`,
    changeText: change.trend === "initial" || (change.change_pct == null && change.change_eur == null)
      ? "—"
      : `${formatChangePct(change.change_pct)}${change.change_eur != null ? ` (${formatCardMoney(change.change_eur, currency)})` : ""}`,
    trendLabel: trendLabel(change.trend),
    trend: change.trend || null,
  }));
  const comparable = series.comparable_across_suppliers !== false;
  return {
    key: `s${supplierIndex}-${seriesIndex}`,
    basisLabel: basisLabel(series.basis),
    unit: series.unit || null,
    currency: series.currency || null,
    packLabel: series.pack?.label || null,
    comparableAcrossSuppliers: comparable,
    reasonText: comparable ? null : nonComparableReasonLabel(series.comparability_reason),
    changes,
  };
}

function supplierView(supplier: EconomicSupplier, index: number): EconomicSupplierView {
  const latest = supplier.latest_price;
  const latestNormalized = supplier.latest_normalized_price;
  const periodText = supplier.first_date || supplier.last_date
    ? `dal ${supplier.first_date || "—"} al ${supplier.last_date || "—"}`
    : null;
  return {
    supplierId: supplier.supplier_id ?? null,
    name: supplier.supplier_name || "Fornitore senza nome dichiarato",
    rowsTotal: supplier.rows_total ?? 0,
    periodText,
    latestRawText: latest
      ? `${formatCardMoney(latest.raw_price, latest.currency)}${latest.raw_unit ? ` / ${latest.raw_unit}` : ""}`
      : "—",
    latestNormalizedText: latestNormalized
      ? `${formatCardMoney(latestNormalized.normalized_price, latestNormalized.currency)}${latestNormalized.normalized_unit ? ` / ${latestNormalized.normalized_unit}` : ""}`
      : "Non disponibile",
    coverageText: coverageText(supplier.coverage),
    series: (Array.isArray(supplier.price_series) ? supplier.price_series : []).map((series, seriesIndex) => seriesView(series, index, seriesIndex)),
  };
}

/**
 * Traduce la risposta della rotta nella vista della sezione. Le voci
 * valore (`available: false` per tipo voce) non espongono nessun numero
 * economico: solo l'indicazione della classe e dove vive la voce.
 */
export function buildEconomicCardView(card: EconomicCard | null | undefined): EconomicCardView {
  if (!card || typeof card !== "object") {
    return { kind: "unavailable", unavailableText: "Scheda economica non disponibile.", entryTypeLabel: null };
  }
  if (card.available === false) {
    const typeLabel = card.entry_type?.entry_type ? entryTypeLabel(card.entry_type.entry_type) : null;
    if (card.reason === "entry_type_not_product") {
      return {
        kind: "unavailable",
        entryTypeLabel: typeLabel,
        unavailableText: `Questa voce è classificata come ${typeLabel ? typeLabel.toLowerCase() : "voce a valore"}: non è un prodotto e resta visibile nella scheda del fornitore che la emette. Qui non sono mostrati numeri economici.`,
      };
    }
    return {
      kind: "unavailable",
      entryTypeLabel: typeLabel,
      unavailableText: card.message || "Scheda economica non disponibile per questa voce.",
    };
  }
  const suppliers = (Array.isArray(card.suppliers) ? card.suppliers : []).map(supplierView);
  const coverage = coverageText(card.coverage);
  if (!suppliers.length || !(card.coverage?.rows_total ?? 0)) {
    return { kind: "empty", coverageText: coverage };
  }
  const comparisons = (card.comparability?.comparisons || []).map((group, index) => ({
    key: `cmp-${index}`,
    groupLabel: groupLabel(group, index),
    lowestText: group.lowest ? `${group.lowest.supplier_name || "Fornitore"}: ${formatCardMoney(group.lowest.price, group.currency)}` : "—",
    highestText: group.highest ? `${group.highest.supplier_name || "Fornitore"}: ${formatCardMoney(group.highest.price, group.currency)}` : "—",
    spreadText: `Differenza ${formatCardMoney(group.spread_eur, group.currency)}${group.spread_pct != null ? ` (${formatChangePct(group.spread_pct)})` : ""}`,
  }));
  const nonComparable = (card.comparability?.non_comparable || []).map((group, index) => ({
    key: `nc-${index}`,
    groupLabel: groupLabel(group, index),
    reasonText: nonComparableReasonLabel(group.reason || group.comparability_reason),
  }));
  const periodText = card.period?.first_date || card.period?.last_date
    ? `Acquisti dal ${card.period?.first_date || "—"} al ${card.period?.last_date || "—"}`
    : null;
  return {
    kind: "ready",
    coverageText: coverage,
    periodText,
    suppliers,
    comparisons,
    nonComparable,
    notes: Array.isArray(card.notes) ? card.notes.filter((note) => typeof note === "string" && note.trim()) : [],
  };
}
