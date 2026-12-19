// Classifiche della Home online (OnlineHome): funzioni pure e testabili che
// trasformano i dati gia' esposti dalle rotte online esistenti in ranking
// dichiarati. Nessuna metrica inventata: ogni numero arriva da un campo
// reale della risposta centrale e la UI dichiara sempre base e limiti.
//
// - Prodotti: la metrica e' `purchases` = numero di righe fattura in cui
//   il prodotto compare (conteggio in eye_refresh_product_catalog); il
//   catalogo non espone quantita' totali ne' spesa per prodotto. La
//   classifica arriva dalla RPC eye_central_product_top_purchases, che
//   ordina per purchases sull'INTERO catalogo lato server (la page
//   alfabetica cap 500 di eye_central_product_page non basta per una Top
//   5 reale). Qui resta solo lo shaping difensivo della risposta; se la
//   RPC non e' ancora applicata sul centrale, la Home dichiara la
//   classifica non attiva e non mostra numeri parziali.
// - Hotel: le fatture centrali portano `destination_hotel`
//   ('gio' | 'choco' | 'brigantino' | null) e `total`. La destinazione e'
//   assegnata nell'app locale e viaggia nel payload di upsert centrale
//   (validata dal gateway); le fatture gia' centrali la ricevono al
//   prossimo re-import dai PC (verifica 2026-12-18: 20.638/20.638 ancora
//   con destinazione NULL), quindi la classifica puo' risultare vuota:
//   in quel caso la UI mostra il totale non attribuito invece di una
//   classifica inventata.

// Filtro «tipo voce» calcolato sul centrale (contratto centrale,
// migrazione 20261219120000): le RPC catalogo e Top acquisti escludono
// dalle superfici prodotto i nomi la cui classe calcolata non e'
// `prodotto` e dichiarano gli esclusi. La UI deve dichiarare che e' una
// classificazione CALCOLATA sul centrale (stesse regole deterministiche
// v3 del classificatore locale), NON le decisioni locali dei PC.
export type EntryTypeFilterLike = {
  enabled?: unknown;
  basis?: unknown;
  pattern_version?: unknown;
  excluded_total?: unknown;
  excluded_by_type?: unknown;
};

const ENTRY_TYPE_LABELS: Record<string, string> = {
  utenza: 'utenze',
  servizio: 'servizi',
  fiscale: 'voci fiscali',
  spesa_accessoria: 'spese accessorie',
  dubbio: 'voci dubbie',
};

/** Testo dichiarativo del filtro tipo voce centrale, o null se assente/non attivo. */
export function entryTypeFilterSummary(filter: EntryTypeFilterLike | null | undefined): string | null {
  if (!filter || typeof filter !== 'object') return null;
  if (filter.enabled !== true || filter.basis !== 'central_calculated') return null;
  const excluded = finiteNumber(filter.excluded_total);
  if (excluded === null || excluded < 0) return null;
  const version = typeof filter.pattern_version === 'string' && filter.pattern_version
    ? filter.pattern_version : 'entry-type-patterns-v3';
  const byType = filter.excluded_by_type && typeof filter.excluded_by_type === 'object'
    ? (filter.excluded_by_type as Record<string, unknown>) : {};
  const parts = Object.keys(ENTRY_TYPE_LABELS)
    .map(key => ({label: ENTRY_TYPE_LABELS[key], n: finiteNumber(byType[key])}))
    .filter(x => x.n !== null && x.n > 0)
    .map(x => `${x.label}: ${x.n}`);
  const detail = parts.length ? ` (${parts.join(', ')})` : '';
  return `Classificazione calcolata sul centrale (${version}): ${excluded} voci non-prodotto escluse da questa superficie${detail}. Non sono le decisioni locali dei PC: le voci restano visibili nella scheda fornitore e nel dettaglio.`;
}

export type CatalogItemLike = {
  nome_canonico?: unknown;
  canonical_name?: unknown;
  name?: unknown;
  purchases?: unknown;
};

export type TopProduct = {name: string; purchases: number};

const finiteNumber = (value: unknown): number | null => {
  const n = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : NaN;
  return Number.isFinite(n) ? n : null;
};

const productName = (item: CatalogItemLike): string => {
  for (const value of [item.nome_canonico, item.canonical_name, item.name]) {
    if (typeof value === 'string' && value.trim()) return value.trim();
  }
  return '';
};

/** Top prodotti per acquisti (righe fattura) nel pool fornito, ordine stabile. */
export function topProductsByPurchases(items: readonly CatalogItemLike[], limit = 5): TopProduct[] {
  const rows: TopProduct[] = [];
  for (const item of items || []) {
    if (!item || typeof item !== 'object') continue;
    const name = productName(item);
    const purchases = finiteNumber(item.purchases);
    if (!name || purchases === null || purchases <= 0) continue;
    rows.push({name, purchases});
  }
  rows.sort((a, b) => b.purchases - a.purchases || a.name.localeCompare(b.name, 'it'));
  return rows.slice(0, Math.max(0, limit));
}

export const HOTEL_LABELS: Record<string, string> = {
  gio: 'Hotel Giò',
  choco: 'Chocohotel',
  brigantino: 'Hotel Il Brigantino',
};

export type InvoiceLike = {total?: unknown; destination_hotel?: unknown};

export type HotelSpendEntry = {code: string | null; label: string; invoices: number; spend: number};

export type HotelSpendSummary = {
  /** Solo hotel con destinazione assegnata, per spesa decrescente (max 3). */
  ranking: HotelSpendEntry[];
  /** Fatture senza destinazione: conteggio e spesa non attribuita. */
  unassigned: HotelSpendEntry;
  assignedInvoices: number;
  totalInvoices: number;
  /** Somma dei totali fattura considerati (attribuiti + non attribuiti). */
  totalSpend: number;
};

/** Spesa per hotel di destinazione dalle fatture fornite (pagine gateway). */
export function hotelSpendRanking(invoices: readonly InvoiceLike[]): HotelSpendSummary {
  const byHotel = new Map<string, HotelSpendEntry>();
  const unassigned: HotelSpendEntry = {code: null, label: 'Senza destinazione', invoices: 0, spend: 0};
  let assignedInvoices = 0;
  let totalSpend = 0;
  for (const invoice of invoices || []) {
    if (!invoice || typeof invoice !== 'object') continue;
    const total = finiteNumber(invoice.total) ?? 0;
    totalSpend += total;
    const code = typeof invoice.destination_hotel === 'string' ? invoice.destination_hotel.trim().toLowerCase() : '';
    if (code && HOTEL_LABELS[code]) {
      const entry = byHotel.get(code) ?? {code, label: HOTEL_LABELS[code], invoices: 0, spend: 0};
      entry.invoices += 1;
      entry.spend += total;
      byHotel.set(code, entry);
      assignedInvoices += 1;
    } else {
      unassigned.invoices += 1;
      unassigned.spend += total;
    }
  }
  const ranking = [...byHotel.values()]
    .sort((a, b) => b.spend - a.spend || b.invoices - a.invoices || a.label.localeCompare(b.label, 'it'))
    .slice(0, 3);
  return {ranking, unassigned, assignedInvoices, totalInvoices: assignedInvoices + unassigned.invoices, totalSpend};
}
