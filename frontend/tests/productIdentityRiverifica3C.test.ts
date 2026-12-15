import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

// Area C riverifica 3: le pagine ordini sono componenti TSX (non
// importabili da node --test), quindi si verificano le garanzie nel
// sorgente di proprietà più il contratto URL/CSV delle lib esistenti.
const orders = readFileSync(
  new URL("../src/pages/lists/SupplierOrders.tsx", import.meta.url),
  "utf8",
);
const suppliers = readFileSync(
  new URL("../src/pages/lists/Suppliers.tsx", import.meta.url),
  "utf8",
);

test("merge pagine accumulato posizionale senza duplicati, scope dichiarato", () => {
  assert.match(orders, /mergeOrdersPageAccumulated/);
  // Overlap posizionale: pagina rifetchata non duplica, duplicati
  // legittimi identici in pagine diverse restano.
  assert.match(orders, /const overlap = Math\.max\(0, prev\.length - requestedOffset\)/);
  assert.match(orders, /incoming\.slice\(overlap\)/);
  assert.match(orders, /accumulated_until_offset/);
  assert.match(orders, /gap_views/);
  assert.match(orders, /accumulated_pages_checks_full_pool_filter_csv_loaded_rows/);
  assert.match(orders, /pagine accumulate fino a offset/);
  // Niente merge cieco della lib condivisa in questa pagina.
  assert.doesNotMatch(orders, /mergeSupplierOrdersPage\(current/);
});

test("paginazione multi-vista raggiungibile da ogni tab, rendering cappato", () => {
  assert.match(orders, /Carica altre righe dal backend \(tutte le viste\)/);
  assert.match(orders, /Altre righe nel pool in almeno una vista/);
  assert.match(orders, /history prezzi 0/);
  // loadMore non gonfia il rendering con tutte le righe accumulate.
  assert.doesNotMatch(orders, /setVisibleLimit\(\(value\) => value \+ SUPPLIER_ORDERS_PAGE_LIMIT\)/);
  assert.match(orders, /loadingMoreRef/);
  // Indice ricerca solo tab attiva.
  assert.match(orders, /Solo tab attiva/);
});

test("history articolo oltre 500 raggiungibile e dichiarata", () => {
  assert.match(orders, /history_limit=500&history_offset=/);
  assert.match(orders, /Movimenti precedenti/);
  assert.match(orders, /Movimenti successivi/);
  assert.match(orders, /previous_offset/);
  assert.match(orders, /movements_total/);
  assert.match(orders, /history troncata dal backend/);
  assert.match(orders, /quantities_by_unit_truncated/);
  assert.match(orders, /article\.ambiguous/);
});

test("CSV ordini neutralizza NBSP/BOM/ZW/VT/FF prima di formula", () => {
  assert.match(orders, /csvSafeCell/);
  assert.match(orders, /\\x0b\\x0c\\u00a0/);
  assert.match(orders, /\\u2000-\\u200d\\u2060/);
  assert.match(orders, /\\ufeff/);
  assert.match(orders, /rows\.map\(\(row\) => row\.map\(csvSafeCell\)\)/);
  // Numeriche pure restano numeriche.
  assert.match(orders, /CSV_NUMERIC\.test\(value\.trim\(\)\)/);
});

test("conteggi preview fornitore e scope export accumulato", () => {
  assert.match(orders, /identity_would_include_rows/);
  assert.match(orders, /identity_suggested_rows/);
  assert.match(orders, /identity_other_rows/);
  assert.match(orders, /CSV sulle righe filtrate delle pagine backend caricate/);
});

test("Suppliers: rendering cappato, sort memoizzato, limite 2000 dichiarato", () => {
  assert.match(suppliers, /detail\.invoices\.slice\(0, detailInvoiceLimit\)/);
  assert.match(suppliers, /invoiceDetail\.rows\.slice\(0, invoiceRowLimit\)/);
  assert.match(suppliers, /detail\.categories\.slice\(0, categoryLimit\)/);
  assert.match(suppliers, /const sortedItems = useMemo/);
  assert.match(suppliers, /primi 2000 fornitori \(limite backend dichiarato\)/);
  assert.match(suppliers, /Tie deterministico per id/);
});
