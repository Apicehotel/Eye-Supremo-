import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {entryTypeFilterSummary, hotelSpendRanking, topProductsByPurchases} from '../src/lib/homeRankings.ts';

test('top 5 prodotti: ordina per acquisti (righe fattura) decrescenti, pari merito per nome', () => {
  const items = [
    {nome_canonico: 'zucchero', purchases: 12},
    {nome_canonico: 'latte', purchases: 40},
    {nome_canonico: 'caffe', purchases: 40},
    {nome_canonico: 'te', purchases: 3},
    {nome_canonico: 'olio', purchases: 25},
    {nome_canonico: 'sale', purchases: 9},
    {nome_canonico: 'pane', purchases: 31},
  ];
  const top = topProductsByPurchases(items, 5);
  assert.deepEqual(top.map(p => p.name), ['caffe', 'latte', 'pane', 'olio', 'zucchero']);
  assert.deepEqual(top.map(p => p.purchases), [40, 40, 31, 25, 12]);
});

test('top 5 prodotti: accetta canonical_name/name e scarta righe senza acquisti validi', () => {
  const top = topProductsByPurchases([
    {canonical_name: 'pasta', purchases: '7'},
    {name: 'riso', purchases: 5},
    {nome_canonico: 'senza acquisti', purchases: 0},
    {nome_canonico: 'dato sporco', purchases: 'n/d'},
    {purchases: 99},
    null,
    'non oggetto',
  ], 5);
  assert.deepEqual(top, [{name: 'pasta', purchases: 7}, {name: 'riso', purchases: 5}]);
});

test('spesa per hotel: aggrega totali per destinazione, ordina per spesa, max 3', () => {
  const summary = hotelSpendRanking([
    {total: 100, destination_hotel: 'gio'},
    {total: 250.5, destination_hotel: 'gio'},
    {total: 900, destination_hotel: 'choco'},
    {total: 50, destination_hotel: 'brigantino'},
    {total: 10, destination_hotel: null},
    {total: 5, destination_hotel: ''},
  ]);
  assert.deepEqual(summary.ranking.map(h => h.label), ['Chocohotel', 'Hotel Giò', 'Hotel Il Brigantino']);
  assert.deepEqual(summary.ranking.map(h => h.spend), [900, 350.5, 50]);
  assert.deepEqual(summary.ranking.map(h => h.invoices), [1, 2, 1]);
  assert.equal(summary.unassigned.invoices, 2);
  assert.equal(summary.unassigned.spend, 15);
  assert.equal(summary.assignedInvoices, 4);
  assert.equal(summary.totalInvoices, 6);
  assert.equal(summary.totalSpend, 1315.5);
});

test('spesa per hotel: nessuna destinazione assegnata = classifica vuota, tutto non attribuito', () => {
  // Forma reale del centrale al 2026-12-18: destination_hotel NULL ovunque.
  const summary = hotelSpendRanking([
    {total: 1000, destination_hotel: null},
    {total: 2000, destination_hotel: null},
  ]);
  assert.deepEqual(summary.ranking, []);
  assert.equal(summary.unassigned.invoices, 2);
  assert.equal(summary.unassigned.spend, 3000);
  assert.equal(summary.assignedInvoices, 0);
});

test('spesa per hotel: codici sconosciuti o sporchi contano come senza destinazione', () => {
  const summary = hotelSpendRanking([
    {total: 10, destination_hotel: 'altro-hotel'},
    {total: 20, destination_hotel: 42},
    {total: '30', destination_hotel: 'GIO'},
  ]);
  assert.equal(summary.ranking.length, 1);
  assert.equal(summary.ranking[0].code, 'gio');
  assert.equal(summary.unassigned.invoices, 2);
  assert.equal(summary.totalSpend, 60);
});

test('home: il conteggio prodotti usa api() area core e central_total, mai eyeApi', () => {
  const source = readFileSync(new URL('../src/components/OnlineHome.tsx', import.meta.url), 'utf8');
  assert.match(source, /api<CatalogPage>\('\/products\?limit=1&meta=1'\)/);
  assert.match(source, /central_total/);
  assert.doesNotMatch(source, /eyeApi<[^>]*>\('\/products/);
  assert.doesNotMatch(source, /eyeApi<unknown\[\]>\('\/products\?limit=500'\)/);
});

test('home: le sezioni classifiche dichiarano metrica e limiti in UI', () => {
  const source = readFileSync(new URL('../src/components/OnlineHome.tsx', import.meta.url), 'utf8');
  assert.match(source, /Prodotti più comprati/);
  assert.match(source, /Top 5 per numero di acquisti \(righe in fattura\) su tutto il catalogo centrale/);
  assert.match(source, /La classifica completa non è ancora attiva sul centrale/);
  assert.match(source, /Nessuna classifica parziale viene presentata come completa/);
  assert.doesNotMatch(source, /la centrale non restituisce la classifica completa/);
  assert.match(source, /Hotel che ha speso di più/);
  assert.match(source, /Nessuna fattura centrale riporta la destinazione/);
  assert.match(source, /le fatture già sul centrale la riceveranno alla prossima sincronizzazione dai PC/);
});

test('home: la top 5 usa la rotta core /products/top-purchases verso la RPC dedicata', () => {
  const home = readFileSync(new URL('../src/components/OnlineHome.tsx', import.meta.url), 'utf8');
  assert.match(home, /api<TopPurchasesPage>\('\/products\/top-purchases\?limit=5'\)/);
  assert.doesNotMatch(home, /\/products\?limit=500/);
  const service = readFileSync(new URL('../src/lib/supabaseDataService.ts', import.meta.url), 'utf8');
  assert.match(service, /route === "\/products\/top-purchases"/);
  assert.match(service, /rpc\("eye_central_product_top_purchases", \{ p_limit: limit \}\)/);
});

test('filtro tipo voce centrale: riassunto dichiarativo con esclusi per classe', () => {
  const summary = entryTypeFilterSummary({
    enabled: true, basis: 'central_calculated', pattern_version: 'entry-type-patterns-v3',
    excluded_total: 4, excluded_by_type: {fiscale: 1, utenza: 2, spesa_accessoria: 1, prodotto: 9},
  });
  assert.ok(summary);
  assert.match(summary!, /Classificazione calcolata sul centrale \(entry-type-patterns-v3\)/);
  assert.match(summary!, /4 voci non-prodotto escluse/);
  assert.match(summary!, /voci fiscali: 1/);
  assert.match(summary!, /utenze: 2/);
  assert.match(summary!, /spese accessorie: 1/);
  assert.doesNotMatch(summary!, /prodotto: 9/);
  assert.match(summary!, /Non sono le decisioni locali dei PC/);
});

test('filtro tipo voce centrale: assente, disattivo o di altra basis = nessun riassunto', () => {
  assert.equal(entryTypeFilterSummary(null), null);
  assert.equal(entryTypeFilterSummary(undefined), null);
  assert.equal(entryTypeFilterSummary({enabled: false, basis: 'central_calculated', excluded_total: 3}), null);
  assert.equal(entryTypeFilterSummary({enabled: true, basis: 'local_decisions', excluded_total: 3}), null);
  assert.equal(entryTypeFilterSummary({enabled: true, basis: 'central_calculated', excluded_total: -1}), null);
  assert.equal(entryTypeFilterSummary({enabled: true, basis: 'central_calculated'}), null);
});
