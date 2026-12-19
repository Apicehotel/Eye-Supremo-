import assert from "node:assert/strict";
import test from "node:test";
import {
  buildEconomicCardView,
  coverageText,
  economicCardUrl,
  entryTypeLabel,
  formatCardMoney,
  formatChangePct,
  nonComparableReasonLabel,
  trendLabel,
} from "../src/lib/productEconomicCard.ts";

// Soli dati inventati: nessun nome, fornitore o prezzo reale.

const comparableCard = {
  available: true,
  period: { first_date: "2024-01-10", last_date: "2024-03-10" },
  coverage: {
    rows_total: 5,
    priced_rows: 5,
    rows_without_valid_price: 0,
    rows_with_normalized_price: 5,
    rows_without_normalized_price: 0,
    normalized_coverage_pct: 100,
  },
  suppliers: [
    {
      supplier_id: 1,
      supplier_name: "Fornitore Inventato Uno",
      rows_total: 3,
      first_date: "2024-01-10",
      last_date: "2024-03-10",
      latest_price: { raw_price: 9, raw_unit: "pz", currency: "EUR", date: "2024-03-10" },
      latest_normalized_price: { normalized_price: 9, normalized_unit: "kg", currency: "EUR", date: "2024-03-10" },
      coverage: {
        rows_total: 3,
        priced_rows: 3,
        rows_without_valid_price: 0,
        rows_with_normalized_price: 3,
        rows_without_normalized_price: 0,
        normalized_coverage_pct: 100,
      },
      price_series: [
        {
          basis: "normalized",
          currency: "EUR",
          unit: "kg",
          pack: null,
          comparable_across_suppliers: true,
          comparability_reason: null,
          observations: 3,
          changes_count: 2,
          price_changes: [
            { date: "2024-01-10", price: 10, previous_price: null, change_eur: null, change_pct: null, trend: "initial" },
            { date: "2024-02-10", price: 12, previous_price: 10, change_eur: 2, change_pct: 20, trend: "up" },
            { date: "2024-03-10", price: 9, previous_price: 12, change_eur: -3, change_pct: -25, trend: "down" },
          ],
        },
      ],
    },
    {
      supplier_id: 2,
      supplier_name: "Fornitore Inventato Due",
      rows_total: 2,
      first_date: "2024-01-20",
      last_date: "2024-02-20",
      latest_price: { raw_price: 11, raw_unit: "pz", currency: "EUR", date: "2024-02-20" },
      latest_normalized_price: { normalized_price: 11, normalized_unit: "kg", currency: "EUR", date: "2024-02-20" },
      coverage: {
        rows_total: 2,
        priced_rows: 2,
        rows_without_valid_price: 0,
        rows_with_normalized_price: 2,
        rows_without_normalized_price: 0,
        normalized_coverage_pct: 100,
      },
      price_series: [],
    },
  ],
  comparability: {
    status: "comparable",
    comparisons: [
      {
        basis: "normalized",
        currency: "EUR",
        unit: "kg",
        pack: null,
        suppliers: [
          { supplier_id: 1, supplier_name: "Fornitore Inventato Uno", price: 9, date: "2024-03-10" },
          { supplier_id: 2, supplier_name: "Fornitore Inventato Due", price: 11, date: "2024-02-20" },
        ],
        lowest: { supplier_name: "Fornitore Inventato Uno", price: 9 },
        highest: { supplier_name: "Fornitore Inventato Due", price: 11 },
        spread_eur: 2,
        spread_pct: 22.22,
      },
    ],
    non_comparable: [],
  },
  notes: ["Prezzi normalizzati: solo quelli già salvati sulle righe."],
};

test("rotta scheda economica e formattazioni di base", () => {
  assert.equal(economicCardUrl(42), "/products/42/economic-card");
  assert.equal(formatCardMoney(10, "EUR"), "10,00 €");
  assert.equal(formatCardMoney(null, "EUR"), "—");
  assert.equal(formatChangePct(20), "+20,00%");
  assert.equal(formatChangePct(-25), "−25,00%");
  assert.equal(formatChangePct(null), "—");
  assert.equal(trendLabel("up"), "Aumento");
  assert.equal(trendLabel("down"), "Ribasso");
  assert.equal(trendLabel("initial"), "Primo prezzo");
  assert.equal(entryTypeLabel("utenza"), "Utenza");
  assert.equal(entryTypeLabel("spesa_accessoria"), "Spesa accessoria");
});

test("copertura dichiarata: conteggi e percentuale come da servizio", () => {
  assert.equal(
    coverageText({ rows_total: 7, priced_rows: 6, rows_with_normalized_price: 3, rows_without_normalized_price: 3, normalized_coverage_pct: 50 }),
    "Prezzo normalizzato disponibile su 3 di 6 righe con prezzo (50,00%) · 3 senza prezzo normalizzato",
  );
  assert.equal(
    coverageText({ rows_total: 2, priced_rows: 0, rows_with_normalized_price: 0, rows_without_normalized_price: 0, normalized_coverage_pct: null }),
    "Nessuna riga con prezzo valido: la copertura del prezzo normalizzato non è calcolabile.",
  );
  assert.equal(coverageText(null), "Copertura del prezzo normalizzato non dichiarata dalla scheda.");
});

test("vista pronta: fornitori, serie con aumenti/ribassi e confronto", () => {
  const view = buildEconomicCardView(comparableCard as any);
  assert.equal(view.kind, "ready");
  if (view.kind !== "ready") return;
  assert.equal(view.suppliers.length, 2);
  assert.equal(view.suppliers[0].name, "Fornitore Inventato Uno");
  assert.equal(view.suppliers[0].latestRawText, "9,00 € / pz");
  assert.equal(view.suppliers[0].latestNormalizedText, "9,00 € / kg");
  assert.match(view.periodText || "", /2024-01-10/);
  const series = view.suppliers[0].series[0];
  assert.equal(series.basisLabel, "Prezzo normalizzato");
  assert.equal(series.comparableAcrossSuppliers, true);
  assert.equal(series.reasonText, null);
  assert.deepEqual(
    series.changes.map((change) => [change.trendLabel, change.changeText]),
    [
      ["Primo prezzo", "—"],
      ["Aumento", "+20,00% (2,00 €)"],
      ["Ribasso", "−25,00% (-3,00 €)"],
    ],
  );
  assert.equal(view.comparisons.length, 1);
  assert.match(view.comparisons[0].lowestText, /Fornitore Inventato Uno/);
  assert.match(view.comparisons[0].spreadText, /Differenza 2,00 € \(\+22,22%\)/);
  assert.equal(view.nonComparable.length, 0);
});

test("gruppi non confrontabili: solo il motivo in linguaggio semplice, nessun numero fuso", () => {
  const card = {
    ...comparableCard,
    comparability: {
      status: "not_comparable",
      comparisons: [],
      non_comparable: [
        {
          basis: "raw",
          currency: "EUR",
          unit: "ct",
          pack: null,
          suppliers: [{ supplier_id: 1, supplier_name: "Fornitore Inventato Uno", price: 12, date: "2024-01-10" }],
          reason: "normalized_price_missing_pack_unknown",
        },
        {
          basis: "raw",
          currency: "EUR",
          unit: "pz",
          pack: null,
          suppliers: [{ supplier_id: 2, supplier_name: "Fornitore Inventato Due", price: 0.5, date: "2024-01-11" }],
          reason: "single_supplier_in_group",
        },
      ],
    },
  };
  const view = buildEconomicCardView(card as any);
  assert.equal(view.kind, "ready");
  if (view.kind !== "ready") return;
  assert.equal(view.comparisons.length, 0);
  assert.equal(view.nonComparable.length, 2);
  assert.match(view.nonComparable[0].reasonText, /confezione non nota/);
  assert.match(view.nonComparable[1].reasonText, /Un solo fornitore/);
  // Il motivo non deve contenere prezzi fusi o inventati.
  assert.doesNotMatch(view.nonComparable[0].reasonText, /€/);
  assert.equal(
    nonComparableReasonLabel("normalized_price_missing_pack_unknown"),
    "Prezzo normalizzato assente e confezione non nota: i prezzi grezzi di unità o confezioni diverse non sono confrontabili.",
  );
});

test("voce valore: available false senza nessun numero economico", () => {
  const view = buildEconomicCardView({
    available: false,
    reason: "entry_type_not_product",
    message: "Questa voce non è un prodotto.",
    entry_type: { entry_type: "utenza" },
    suppliers: [],
    comparability: { status: "not_available", comparisons: [], groups: [], non_comparable: [] },
  } as any);
  assert.equal(view.kind, "unavailable");
  if (view.kind !== "unavailable") return;
  assert.equal(view.entryTypeLabel, "Utenza");
  assert.match(view.unavailableText, /scheda del fornitore/);
  assert.doesNotMatch(view.unavailableText, /€|prezzo normalizzato disponibile/i);
  assert.equal("suppliers" in view, false);
});

test("prodotto non attivo e prodotto senza righe: stati onesti distinti", () => {
  const inactive = buildEconomicCardView({
    available: false,
    reason: "product_not_active",
    message: "La scheda economica richiede un prodotto attivo.",
    suppliers: [],
  } as any);
  assert.equal(inactive.kind, "unavailable");
  if (inactive.kind === "unavailable") assert.match(inactive.unavailableText, /prodotto attivo/);

  const empty = buildEconomicCardView({
    available: true,
    coverage: { rows_total: 0, priced_rows: 0, rows_with_normalized_price: 0, rows_without_normalized_price: 0, normalized_coverage_pct: null },
    suppliers: [],
    comparability: { status: "no_price_data", comparisons: [], non_comparable: [] },
  } as any);
  assert.equal(empty.kind, "empty");

  const malformed = buildEconomicCardView(null);
  assert.equal(malformed.kind, "unavailable");
});
