import assert from "node:assert/strict";
import test from "node:test";
import { csvOf } from "../src/lib/csv.ts";
import {
  catalogPageMetaText,
  centralContractIdentity,
  createEscapeStack,
  excludedPointsMetaText,
  historyDetailMetaText,
  identityReliabilityLabel,
  identitySummaryText,
  isQualifiedWouldIncludeIdentity,
  mergeSupplierOrdersPage,
  onlineCatalogFetchLimit,
  onlineSearchScopeText,
  payloadLimitText,
  productCheckboxLabel,
  proposedKeyText,
  shapeOnlineCatalogPage,
  shapeOnlineInvoicePage,
  shapeOnlineSearchResult,
  supplierOccurrenceKey,
  validatedCanonicalNames,
} from "../src/lib/productIdentity.ts";

const UUID_A = "11111111-1111-4111-8111-111111111111";
const UUID_B = "22222222-2222-4222-8222-222222222222";

// Shape reale central_identity_contract, dati inventati.
function realShadow(extra: Record<string, unknown> = {}) {
  return {
    contract_version: "product-identity-v1", mode: "shadow", state: "confirmed",
    exclusion_reason: null, applied: false, would_include_in_on: true,
    product_uuid: null, candidate_product_uuid: UUID_A,
    canonical_name: "descrizione originale inventata",
    candidate_canonical_name: "Prodotto Inventato A",
    fallback_name: "descrizione originale inventata",
    identity_state: "confirmed", product_status: "active",
    match_status: "confirmed", match_band: "confirmed",
    match_method: "alias_exact", match_score: 1,
    reliable: false, would_be_reliable: true,
    supplier_id_local: 3, supplier_code: "INV1", supplier_code_normalized: "inv1",
    ...extra,
  };
}
function realOn(extra: Record<string, unknown> = {}) {
  return realShadow({
    mode: "on", applied: true, product_uuid: UUID_A,
    candidate_product_uuid: null, canonical_name: "Prodotto Inventato A",
    candidate_canonical_name: null, reliable: true, would_be_reliable: false,
    ...extra,
  });
}
const unknownOn = () => realOn({
  state: "unknown", exclusion_reason: "central_identity_unverified",
  applied: false, would_include_in_on: false, reliable: false,
  match_status: "unmatched", match_band: "unknown",
  product_uuid: null, canonical_name: "descrizione inventata",
});
const row = (supplier: string, contract: any, n: number) => ({
  supplier_name: supplier, original_description: `inventato ${n}`,
  invoice_number: `F${n}`, product_identity: contract,
});

test("BLOCCANTE scope non pertinente non autorizza conteggi wider", () => {
  const fetched = [row("Alfa S.R.L.", realOn(), 1), row("Beta", unknownOn(), 2)];
  for (const scope of ["global", "supplier", "distinct_articles", "supplier_period_loaded", "returned_page"]) {
    const shaped = shapeOnlineSearchResult({
      fetched, limit: 50, offset: 0,
      gateway: {
        total: 900, counts_scope: scope, identity: { mode: "on" },
        reliable_rows: 800,
        suppliers: [{ supplier: "Alfa", rows: 800 }, { supplier: "Beta", rows: 100 }],
        suppliers_reliable: [{ supplier: "Alfa", rows: 800 }],
        supplier_count_all: 2, supplier_count_reliable: 1,
      },
    });
    assert.equal(shaped.reliable_rows, 1, scope);
    assert.equal(shaped.counts_scope, "fetched_cap_before_pagination", scope);
    assert.equal(shaped.metadata_incoherent, true, scope);
    assert.equal(shaped.suppliers.reduce((a: number, s: any) => a + s.rows, 0), 2, scope);
    assert.match(onlineSearchScopeText(shaped), /metadata gateway incoerenti/);
  }
});

test("BLOCCANTE cross-check fetched/breakdown/state: incoerente fallback integrale", () => {
  const fetched = [
    row("Alfa S.R.L.", realOn(), 1),
    row("Alfa SRL", realOn({ product_uuid: UUID_B }), 2),
    row("Beta", unknownOn(), 3),
  ];
  const coherent = shapeOnlineSearchResult({
    fetched, limit: 50, offset: 0,
    gateway: {
      total: 3, counts_scope: "fetched_deduped_before_limit",
      identity: { mode: "on", counts: { confirmed: 2, unknown: 1 } },
      reliable_rows: 2, would_include_rows: 0,
      suppliers: [{ supplier: "Alfa S.p.A.", rows: 2 }, { supplier: "Beta", rows: 1 }],
      suppliers_reliable: [{ supplier: "Alfa", rows: 2 }],
      suppliers_would_include: [],
      supplier_count_all: 2, supplier_count_reliable: 1, supplier_count_would_include: 0,
    },
  });
  assert.equal(coherent.reliable_rows, 2);
  assert.equal(coherent.counts_scope, "fetched_deduped_before_limit");
  assert.equal(coherent.metadata_incoherent, undefined);
  assert.deepEqual(coherent.identity.counts, { confirmed: 2, unknown: 1 });

  const incoherentCases: any[] = [
    // reliable contraddice stati confermati
    { reliable_rows: 1, identity: { mode: "on", counts: { confirmed: 2, unknown: 1 } } },
    // breakdown reliable somma diversa da reliable_rows
    { reliable_rows: 2, suppliers_reliable: [{ supplier: "Alfa", rows: 1 }] },
    // breakdown all sotto il fetched per fornitore
    { suppliers: [{ supplier: "Alfa", rows: 1 }, { supplier: "Beta", rows: 2 }] },
    // state key non pertinente / somma diversa dal perimetro
    { identity: { mode: "on", counts: { confirmed: 2, stato_inventato: 1 } } },
    { identity: { mode: "on", counts: { confirmed: 2 } } },
    // would-include in on / supplier count mismatch / Infinity
    { would_include_rows: 1 },
    { supplier_count_reliable: 5 },
    { reliable_rows: Number.POSITIVE_INFINITY },
    { suppliers: [{ supplier: "Alfa", rows: Number.POSITIVE_INFINITY }] },
  ];
  for (const extra of incoherentCases) {
    const shaped = shapeOnlineSearchResult({
      fetched, limit: 50, offset: 0,
      gateway: {
        total: 3, counts_scope: "fetched_deduped_before_limit",
        identity: { mode: "on" }, ...extra,
      },
    });
    assert.equal(shaped.metadata_incoherent, true, JSON.stringify(extra));
    assert.equal(shaped.reliable_rows, 2, JSON.stringify(extra));
    assert.equal(shaped.would_include_rows, 0, JSON.stringify(extra));
    assert.equal(shaped.counts_scope, "fetched_cap_before_pagination");
    assert.deepEqual(shaped.identity.counts, { confirmed: 2, unknown: 1 });
    assert.equal(shaped.suppliers_reliable[0].rows, 2);
  }
});

test("BLOCCANTE full_cache wider coerente accettato, contraddittorio fallback", () => {
  const fetched = [row("Alfa", realOn(), 1), row("Beta", unknownOn(), 2)];
  const wider = shapeOnlineSearchResult({
    fetched, limit: 50, offset: 0,
    gateway: {
      total: 10, counts_scope: "full_cache",
      identity: { mode: "on", counts: { confirmed: 6, unknown: 4 } },
      reliable_rows: 6,
      suppliers: [{ supplier: "Alfa", rows: 7 }, { supplier: "Beta", rows: 3 }],
      suppliers_reliable: [{ supplier: "Alfa", rows: 6 }],
      supplier_count_all: 2, supplier_count_reliable: 1,
    },
  });
  assert.equal(wider.reliable_rows, 6);
  assert.equal(wider.counts_scope, "full_cache");
  assert.equal(wider.total, 2); // paginazione solo fetched
  assert.equal(wider.total_declared, 10);

  const badWider = shapeOnlineSearchResult({
    fetched, limit: 50, offset: 0,
    gateway: {
      total: 10, counts_scope: "full_cache", identity: { mode: "on" },
      reliable_rows: 6,
      suppliers_reliable: [{ supplier: "Beta", rows: 6 }], // Beta fetched unknown
    },
  });
  assert.equal(badWider.reliable_rows, 1);
  assert.equal(badWider.metadata_incoherent, true);
});

test("preview shadow centrale: offset paginabile, unsupported dichiarato, supplier counts", () => {
  const previewRows = [1, 2, 3].map((n) => row(`Fornitore ${n}`, realShadow(), n));
  const gateway = {
    identity: { mode: "shadow" },
    identity_preview_results: previewRows,
    identity_preview_total: 3, identity_preview_returned: 3,
    identity_preview_offset: 0, identity_preview_limit: 50,
    identity_preview_suppliers: previewRows.map((r) => ({ supplier: r.supplier_name, rows: 1 })),
    identity_preview_supplier_count: 3,
    identity_preview_suppliers_would_include: previewRows.map((r) => ({ supplier: r.supplier_name, rows: 1 })),
    identity_preview_supplier_count_would_include: 3,
  };
  const page = shapeOnlineSearchResult({
    fetched: [row("Alfa", realShadow(), 9)], gateway,
    limit: 2, offset: 0, identityPreviewOffset: 2, identityPreviewLimit: 2,
  });
  assert.equal(page.identity_preview_offset, 2);
  assert.equal(page.identity_preview_returned, 1);
  assert.equal(page.identity_preview_results[0].invoice_number, "F3");
  assert.equal(page.identity_preview_supplier_count_would_include, 3);
  assert.match(onlineSearchScopeText(page), /anteprima identità separata: 1 di 3/);

  // Backend che ignora l'offset e restituisce solo la prima pagina:
  const unsupported = shapeOnlineSearchResult({
    fetched: [row("Alfa", realShadow(), 9)],
    gateway: {
      identity: { mode: "shadow" },
      identity_preview_results: previewRows.slice(0, 2),
      identity_preview_total: 3, identity_preview_returned: 2,
      identity_preview_offset: 0, identity_preview_limit: 2,
      identity_preview_has_more: true, identity_preview_next_offset: 2,
    },
    limit: 2, offset: 0, identityPreviewOffset: 2, identityPreviewLimit: 2,
  });
  assert.equal(unsupported.identity_preview_offset_supported, false);
  assert.equal(unsupported.identity_preview_offset, 0);
  assert.equal(unsupported.metadata_incoherent, true);
  assert.match(onlineSearchScopeText(unsupported), /offset anteprima richiesto 2 non applicato/);

  // Senza campi preview: derivata dalle would-include fetched, paginabile.
  const derived = shapeOnlineSearchResult({
    fetched: previewRows, gateway: { identity: { mode: "shadow" } },
    limit: 2, offset: 0, identityPreviewOffset: 2, identityPreviewLimit: 2,
  });
  assert.equal(derived.identity_preview_total, 3);
  assert.equal(derived.identity_preview_results[0].invoice_number, "F3");
  assert.equal(derived.supplier_count_would_include, 3);
  assert.equal(derived.would_include_rows, 3);
  assert.equal(derived.reliable_rows, 0);
});

test("catalogo online skip fetch, overcap, totale malformato, central_total base", () => {
  assert.equal(onlineCatalogFetchLimit(50, 450), 500);
  assert.equal(onlineCatalogFetchLimit(50, 10), 60);
  const items = Array.from({ length: 60 }, (_, i) => ({ nome_canonico: `Inventato ${i}` }));
  const shaped = shapeOnlineCatalogPage({ items, total: 900 }, { limit: 50, skip: 10 });
  assert.equal(shaped.items.length, 50);
  assert.equal(shaped.items[0].nome_canonico, "Inventato 10");
  assert.equal(shaped.central_total, 900);
  assert.equal(shaped.central_total_basis, "online_rpc_total");
  assert.match(catalogPageMetaText(shaped, 50, 1, 50, { loaded: shaped.loaded }),
    /totale centrale dichiarato 900 \(base: totale RPC online dichiarato\)/);

  const overcap = shapeOnlineCatalogPage(
    { items: Array.from({ length: 700 }, (_, i) => ({ nome_canonico: `I${i}` })), total: "900" },
    { limit: 50, skip: 480 },
  );
  assert.equal(overcap.loaded, 500);
  assert.equal(overcap.items.length, 20);
  assert.equal(overcap.central_total, null);
  assert.equal(overcap.central_total_basis, "online_total_malformed");
  assert.equal(overcap.metadata_incoherent, true);
  assert.equal(overcap.pagination_capped, true);
  assert.equal(overcap.max_reachable, 500);
  assert.doesNotMatch(JSON.stringify(overcap), /Infinity/);

  const malformed = shapeOnlineCatalogPage(
    { items: [{ nome_canonico: "A" }], total: Number.POSITIVE_INFINITY },
    { limit: 50, skip: 0 },
  );
  assert.equal(malformed.central_total, null);
  assert.equal(malformed.metadata_incoherent, true);
  assert.match(catalogPageMetaText(malformed, 1, 1, 50, { loaded: 1 }), /metadata incoerenti/);
});

test("label would-include locale solo stati qualificati", () => {
  for (const state of ["unknown", "conflict", "rejected", "archived", "provisional", "legacy"]) {
    const identity: any = { mode: "shadow", state, would_include_in_on: true, would_be_reliable: true, reliable: false };
    assert.equal(isQualifiedWouldIncludeIdentity(identity), false, state);
    assert.doesNotMatch(identityReliabilityLabel(identity), /^sarebbe inclusa/, state);
  }
  for (const state of ["confirmed", "auto_high"]) {
    const identity: any = { mode: "shadow", state, would_include_in_on: true, reliable: false };
    assert.equal(isQualifiedWouldIncludeIdentity(identity), true, state);
    assert.match(identityReliabilityLabel(identity), /sarebbe inclusa/);
  }
  assert.match(
    identitySummaryText({ mode: "shadow", state: "unknown", would_include_rows: 4, reliable: false } as any),
    /stato non qualificato/,
  );
});

test("CSV NBSP/BOM/zero-width/VT neutralizzati, numerici restano", () => {
  const csv = csvOf([[
    "\u00a0=cmd", "\ufeff=cmd", "\u200b+cmd", "\v=cmd", "\f@SUM(A1)",
    "\u200d-cmd", "-12,50", "testo",
  ]]);
  for (const cell of csv.split(";").slice(0, 6)) assert.match(cell, /^'/, JSON.stringify(cell));
  assert.equal(csv.split(";")[6], "-12,50");
});

test("canonical_names list[str] validation e contratto", () => {
  assert.deepEqual(validatedCanonicalNames([" A ", "B", "A"]), ["A", "B"]);
  assert.equal(validatedCanonicalNames("AB"), null);
  assert.equal(validatedCanonicalNames(["A", 3]), null);
  assert.equal(validatedCanonicalNames(["A", ""]), null);
  assert.match(productCheckboxLabel({ nome_canonico: "A", canonical_names: "AB" }),
    /nomi uniti dichiarati incoerenti/);
  const bad = centralContractIdentity(
    { product_identity: realShadow({ canonical_names: "Prodotto" }) }, "shadow");
  assert.equal(bad?.state, "unknown");
  assert.equal(bad?.would_include_in_on, false);
  const good = centralContractIdentity(
    { product_identity: realShadow({ canonical_names: ["Prodotto Inventato A"] }) }, "shadow");
  assert.equal(good?.would_include_in_on, true);
  assert.deepEqual(good?.canonical_names, ["Prodotto Inventato A"]);
});

test("fatture online overcap e conteggi Infinity/mismatch", () => {
  const page = shapeOnlineInvoicePage({
    items: [{ invoice_number: "1" }, { invoice_number: "2" }, { invoice_number: "3" }],
    total: 3, count: 3, identity: { mode: "on" },
    reliable_rows: Number.POSITIVE_INFINITY,
    suppliers_reliable: [{ supplier: "Alfa", rows: Number.POSITIVE_INFINITY }],
    supplier_count_reliable: 9,
  }, { limit: 2, offset: 0 });
  assert.equal(page.items.length, 2);
  assert.equal(page.fetched_returned, 3);
  assert.equal(page.reliable_rows, undefined);
  assert.equal(page.suppliers_reliable, undefined);
  assert.equal(page.metadata_incoherent, true);
  assert.doesNotMatch(JSON.stringify(page), /Infinity/);
});

test("legal ß e legature fornitore", () => {
  assert.equal(supplierOccurrenceKey("Straße S.R.L."), supplierOccurrenceKey("STRASSE"));
  assert.equal(supplierOccurrenceKey("Æsop S.p.A."), "aesop");
});

test("metadata limit0/history/next e merge pagine scope accumulato", () => {
  assert.match(payloadLimitText({
    pagination: { limit: 0, offset: 0, has_more: true, next_offset: 0,
      price_history: { limit: 0, truncated: false } },
  }), /limite backend 0.*history prezzi: limite 0.*metadata incoerenti/);
  assert.match(historyDetailMetaText({
    history: [], history_total: 900, history_returned: 0, history_limit: 500,
    history_truncated: true, history_has_more: true, history_next_offset: 500,
  }), /0 righe restituite di 900.*prossimo offset 500/);
  assert.match(historyDetailMetaText({ history: [], history_limit: 0 }),
    /limite 0 \(history non richiesta/);
  assert.match(excludedPointsMetaText({
    excluded_identity_points: [], excluded_points_total: 9,
    excluded_points_limit: 0,
  }), /cap 0/);
  const merged = mergeSupplierOrdersPage(
    { movements: [1], summary: [], prices: [], invoices: [],
      deliveries: { rows: [] }, checks: { verify_rows: [1], total: 9 },
      pagination: { totals: { movements: 9 }, offset: 0 },
      counts_scope: "returned_page", reliable_rows: 1,
      identity: { mode: "on", counts: { confirmed: 1 }, counts_scope: "returned_page" },
      suppliers_reliable: [{ supplier: "Alfa S.R.L.", rows: 1 }] },
    { movements: [2], summary: [], prices: [], invoices: [],
      deliveries: { rows: [] }, checks: { verify_rows: [2], total: 9 },
      pagination: { totals: { movements: 9 }, offset: 200, has_more: false },
      counts_scope: "returned_page", reliable_rows: 2,
      identity: { mode: "on", counts: { confirmed: 2, unknown: 1 }, counts_scope: "returned_page" },
      suppliers_reliable: [{ supplier: "Alfa", rows: 2 }] },
  );
  assert.equal(merged.accumulated_scope, "loaded_pages");
  assert.equal(merged.loaded_pages, 2);
  assert.equal(merged.reliable_rows, 3);
  assert.deepEqual(merged.identity.counts, { confirmed: 3, unknown: 1 });
  assert.equal(merged.suppliers_reliable[0].rows, 3);
  assert.equal(merged.pagination.returned.movements, 2);
  assert.match(payloadLimitText(merged), /ambito accumulato: 2 pagine/);
});

test("Escape nested dedupe e proposed slim", () => {
  const stack = createEscapeStack();
  const calls: string[] = [];
  const detail = () => calls.push("detail");
  stack.register(detail);
  stack.register(detail); // re-render: una sola voce
  stack.register(() => calls.push("modal"));
  assert.equal(stack.size, 2);
  stack.handleEscape();
  assert.deepEqual(calls, ["modal"]);
  stack.handleEscape();
  assert.deepEqual(calls, ["modal", "detail"]);

  const keys = Array.from({ length: 9 }, (_, i) => `chiave-inventata-${i}`);
  const text = proposedKeyText({ proposed_keys: keys });
  assert.match(text, /\+4 altre chiavi proposte/);
  assert.doesNotMatch(text, /chiave-inventata-8/);
  assert.match(proposedKeyText({ proposed_keys: ["ok", 3] }), /incoerenti/);
});
