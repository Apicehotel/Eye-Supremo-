import { useCallback, useEffect, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { eyeApi, eyeBlob, euro, shortDate } from "../../lib/api";
import { Empty, Loading, Status } from "../../components/UI";
import { csvOf } from "../../lib/csv";
import { exportLimitText, exportScopeText, identityCsvHeaders, identityCsvValues, identityModeLabel, identityScopeLabel, identityReliabilityLabel, identityStateLabel, identityStateLabelFor, identitySummaryText, identityTone, invoiceIdentityToReview, isIdentityPreview, isIdentityReviewState, isIdentityToReview, isIdentityVisible, nextListIndex, nextVisibleLimit, orderRowKey, supplierIdentityCheckboxVisible, visiblePage, fullDayLabel, payloadLimitText, supplierCodesInlineText, identityDetailText, identityStateCountLabel, identityStatesCountText, proposedKeyText, isMultiProductPreview, isMultiProductReliable, supplierOrdersPageUrl, supplierOrdersExportUrl, SUPPLIER_ORDERS_PAGE_LIMIT, identityCanonicalText, identityUuidText, registerEscapeHandler, restoreFocus } from "../../lib/productIdentity";
import { supabaseOnline } from "../../lib/supabaseDataService";

type Row = (string | number | null | undefined)[];
type Tab = "deliveries" | "movements" | "summary" | "checks" | "prices" | "invoices" | "xml";
const TABS: [Tab, string][] = [
  ["deliveries", "Consegne giornaliere"], ["movements", "Dettaglio articoli"], ["summary", "Riepilogo per articolo"],
  ["checks", "Verifiche"], ["prices", "Prezzi da fatture"], ["invoices", "Fatture ricevute"], ["xml", "Controlli XML"],
];
const MONTHS = ["GENNAIO", "FEBBRAIO", "MARZO", "APRILE", "MAGGIO", "GIUGNO", "LUGLIO", "AGOSTO", "SETTEMBRE", "OTTOBRE", "NOVEMBRE", "DICEMBRE"];

// CSV ordini/foglio: csvOf neutralizza spazi ASCII, ma NBSP/BOM/ZW/VT/FF
// iniziali prima di un carattere formula possono essere ignorati dai
// fogli di calcolo. Qui si forza a testo con apostrofo, valore invariato
// a parte il prefisso; stringhe numeriche pure restano numeriche.
const CSV_LEADING = /^[ \t\r\n\x0b\x0c\u00a0\u1680\u2000-\u200d\u2060\u202f\u205f\u3000\ufeff]*/;
const CSV_NUMERIC = /^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?$/;
export function csvSafeCell(value: string | number | null | undefined) {
  if (typeof value !== "string") return value;
  const rest = value.replace(CSV_LEADING, "");
  if (/^[\t\r\x0b\x0c]/.test(value)) return `'${value}`;
  if (rest && "=+-@|%".includes(rest[0]) && !CSV_NUMERIC.test(value.trim())) return `'${value}`;
  return value;
}
function download(name: string, rows: Row[]) {
  const safeRows = rows.map((row) => row.map(csvSafeCell));
  const url = URL.createObjectURL(new Blob(["﻿" + csvOf(safeRows)], { type: "text/csv;charset=utf-8" }));
  const a = document.createElement("a"); a.href = url; a.download = name; a.click(); URL.revokeObjectURL(url);
}

// Accumulo pagine multi-vista: l'offset backend è unico per tutte le
// viste, ma ogni vista ha totale/lunghezza propri. Il merge è
// posizionale (overlap = righe già caricate oltre l'offset richiesto):
// una pagina rifetchata non duplica, righe legittime identiche in
// pagine diverse restano. Lo scope accumulato dichiara caricate/totali
// per vista e il prossimo offset backend, non l'ultimo offset grezzo.
export function mergeOrdersPageAccumulated(previous: any, next: any, requestedOffset: number): any {
  if (!previous) return next;
  if (!next) return previous;
  const gaps: string[] = [];
  const mergeList = (view: string, before: any, after: any) => {
    const prev = Array.isArray(before) ? before : [];
    const incoming = Array.isArray(after) ? after : [];
    const total = next?.pagination?.totals?.[view] ?? next?.checks?.pagination?.totals?.[view];
    if (requestedOffset > prev.length && incoming.length && (total == null || prev.length < total)) gaps.push(view);
    const overlap = Math.max(0, prev.length - requestedOffset);
    return [...prev, ...incoming.slice(overlap)];
  };
  const movements = mergeList("movements", previous.movements, next.movements);
  const summary = mergeList("summary", previous.summary, next.summary);
  const prices = mergeList("prices", previous.prices, next.prices);
  const invoices = mergeList("invoices", previous.invoices, next.invoices);
  const xmlChecks = mergeList("xml_checks", previous.xml_checks, next.xml_checks);
  const deliveryRows = mergeList("deliveries", previous.deliveries?.rows, next.deliveries?.rows);
  const verifyRows = mergeList("verify_rows", previous.checks?.verify_rows, next.checks?.verify_rows);
  const loaded: Record<string, number> = {
    movements: movements.length, summary: summary.length, prices: prices.length,
    invoices: invoices.length, xml_checks: xmlChecks.length,
    deliveries: deliveryRows.length, verify_rows: verifyRows.length,
  };
  const backendPagination = next.pagination || next.checks?.pagination || {};
  const totals: Record<string, number> = backendPagination.totals || {};
  const sections: Record<string, any> = {};
  for (const [view, total] of Object.entries(totals)) {
    const returned = loaded[view] ?? 0;
    sections[view] = {
      total, returned,
      has_more: returned < Number(total),
      next_offset: returned < Number(total) ? (backendPagination.next_offset ?? requestedOffset + SUPPLIER_ORDERS_PAGE_LIMIT) : null,
      offset_beyond_total: false,
      truncated: returned < Number(total),
    };
  }
  const hasMore = Object.values(sections).some((section: any) => section.has_more);
  const pagination = {
    ...backendPagination,
    limit: SUPPLIER_ORDERS_PAGE_LIMIT,
    offset: 0,
    totals,
    returned: loaded,
    sections,
    has_more: hasMore,
    next_offset: hasMore ? (backendPagination.next_offset ?? requestedOffset + SUPPLIER_ORDERS_PAGE_LIMIT) : null,
    backend_next_offset: backendPagination.next_offset ?? null,
    accumulated_until_offset: requestedOffset + SUPPLIER_ORDERS_PAGE_LIMIT,
    accumulated: true,
    gap_views: gaps,
    truncated: hasMore,
    scope: "accumulated_pages_checks_full_pool_filter_csv_loaded_rows",
  };
  return {
    ...next,
    movements, summary, prices, invoices,
    xml_checks: xmlChecks,
    deliveries: { ...(next.deliveries || {}), rows: deliveryRows },
    checks: { ...(next.checks || {}), verify_rows: verifyRows, pagination },
    pagination,
  };
}
const qty = (n: number) => Number.isInteger(n) ? String(n) : n.toLocaleString("it-IT", { maximumFractionDigits: 3 });
const day = (iso: string) => shortDate(iso);

export function SupplierOrders({ supplier }: { supplier: string }) {
  const [tab, setTab] = useState<Tab>("deliveries");
  const [year, setYear] = useState<number>();
  const [month, setMonth] = useState<number>(new Date().getMonth());
  const [data, setData] = useState<any>();
  const [error, setError] = useState<string>();
  const [filter, setFilter] = useState("");
  const [onlyIdentityReview, setOnlyIdentityReview] = useState(false);
  const [article, setArticle] = useState<any>();
  const [articleRequest, setArticleRequest] = useState<{ code: string; unit?: string; keyType?: string }>();
  const [articleLoading, setArticleLoading] = useState(false);
  const [visibleLimit, setVisibleLimit] = useState(200);
  const [articleLimit, setArticleLimit] = useState(200);
  const [message, setMessage] = useState("");
  const [nextOffset, setNextOffset] = useState(SUPPLIER_ORDERS_PAGE_LIMIT);
  const [loadingMore, setLoadingMore] = useState(false);
  const [excelMaxRows, setExcelMaxRows] = useState("");
  const input = useRef<HTMLInputElement>(null);
  const articleHeading = useRef<HTMLHeadingElement>(null);
  const articleOpener = useRef<HTMLElement | null>(null);
  const loadToken = useRef(0);
  const loadingMoreRef = useRef(false);
  useEffect(() => { if (article) articleHeading.current?.focus(); }, [article]);
  useEffect(() => {
    if (!article) return;
    return registerEscapeHandler(() => {
      setArticle(undefined);
      window.setTimeout(() => restoreFocus(articleOpener.current, "supplier-orders-tab-deliveries"), 0);
    });
  }, [article]);
  const load = useCallback((signal?: AbortSignal) => {
    if (supabaseOnline) return Promise.resolve();
    const token = ++loadToken.current;
    setError(undefined);
    setNextOffset(SUPPLIER_ORDERS_PAGE_LIMIT);
    // Paginazione backend limit/offset: checks/totali intero pool,
    // viste a pagine da 200 (history prezzi non richiesta: la UI non
    // la mostra, history_limit=0 se il backend lo espone).
    return eyeApi<any>(supplierOrdersPageUrl(supplier, { year, limit: SUPPLIER_ORDERS_PAGE_LIMIT, offset: 0 }), { signal })
      .then((result) => {
        if (loadToken.current !== token) return;
        setData(result);
        const next = result?.pagination?.next_offset ?? result?.checks?.pagination?.next_offset;
        setNextOffset(typeof next === "number" && next > 0 ? next : SUPPLIER_ORDERS_PAGE_LIMIT);
      })
      .catch((e) => { if (!signal?.aborted && loadToken.current === token) setError(String(e?.message || e)); });
  }, [supplier, year]);
  useEffect(() => { const c = new AbortController(); setData(undefined); setArticle(undefined); load(c.signal); return () => c.abort(); }, [load]);
  async function loadMore() {
    if (supabaseOnline || loadingMoreRef.current) return;
    const token = loadToken.current;
    const offset = nextOffset;
    loadingMoreRef.current = true;
    setLoadingMore(true);
    try {
      const result = await eyeApi<any>(supplierOrdersPageUrl(supplier, {
        year: data?.deliveries?.year || year, limit: SUPPLIER_ORDERS_PAGE_LIMIT, offset,
      }));
      if (loadToken.current !== token) return;
      setData((current: any) => mergeOrdersPageAccumulated(current, result, offset));
      const next = result?.pagination?.next_offset ?? result?.checks?.pagination?.next_offset;
      setNextOffset(typeof next === "number" && next > offset ? next : offset + SUPPLIER_ORDERS_PAGE_LIMIT);
      // Rendering resta cappato a blocchi: le righe accumulate si
      // mostrano con «Mostra altre», non tutte in una volta.
    } catch (e: any) {
      if (loadToken.current === token) setMessage(String(e?.message || e));
    } finally {
      loadingMoreRef.current = false;
      if (loadToken.current === token) setLoadingMore(false);
    }
  }

  async function upload(files: FileList | null) {
    if (supabaseOnline) { setMessage("Caricamento foglio ordini non disponibile nella versione online: usa l’app locale."); return; }
    if (!files?.length) return;
    const body = new FormData(); body.append("file", files[0]);
    setMessage("Caricamento…");
    try {
      const r: any = await eyeApi(`/central/supplier-orders/import?supplier=${encodeURIComponent(supplier)}`, { method: "POST", body });
      setMessage(`Foglio caricato: ${r.movements} movimenti, ${r.price_rows} righe prezzo, ${r.invoices} fatture.`);
      setData(undefined); await load();
    } catch (e: any) { setMessage(String(e?.message || e)); }
    finally { if (input.current) input.current.value = ""; }
  }
  async function exportExcel() {
    if (supabaseOnline) { setMessage("Export Excel ordini non disponibile nella versione online: usa l’app locale."); return; }
    try {
      const blob = await eyeBlob(supplierOrdersExportUrl(supplier, {
        year: data?.deliveries?.year,
        maxRowsPerSheet: excelMaxRows ? Number(excelMaxRows) : null,
      }));
      const url = URL.createObjectURL(blob); const a = document.createElement("a");
      a.href = url; a.download = `Ordini_${supplier.replace(/[^A-Za-z0-9._-]+/g, "_")}.xlsx`; a.click(); URL.revokeObjectURL(url);
    } catch (e: any) { setMessage(String(e?.message || e)); }
  }
  async function openArticle(code: string, unit?: string, keyType?: string, historyOffset?: number) {
    if (supabaseOnline) { setMessage("Dettaglio articolo ordini non disponibile nella versione online: usa l’app locale."); return; }
    const active = document.activeElement as HTMLElement | null;
    if (active && active !== document.body && historyOffset == null) articleOpener.current = active;
    setArticleRequest({ code, unit, keyType });
    setArticleLoading(true);
    try {
      setArticleLimit(200);
      // History articolo: default backend ultime 500; offset esplicito
      // cronologico per raggiungere le più vecchie (previous_offset).
      const history = historyOffset == null
        ? "&history_limit=500"
        : `&history_limit=500&history_offset=${Math.max(0, historyOffset)}`;
      setArticle(await eyeApi<any>(`/central/supplier-orders/article?supplier=${encodeURIComponent(supplier)}&code=${encodeURIComponent(code)}${unit ? `&unit=${encodeURIComponent(unit)}` : ""}${keyType ? `&key_type=${encodeURIComponent(keyType)}` : ""}${history}`));
    } catch (e: any) { setMessage(String(e?.message || e)); }
    finally { setArticleLoading(false); }
  }

  const sheet = data?.source === "sheet";
  // Niente spread di tutte le righe a ogni render per trovare la modalità.
  const identityMode = useMemo(() => data?.identity?.mode || data?.checks?.identity?.mode || data?.checks?.identity_mode ||
    [data?.deliveries?.rows, data?.movements, data?.summary, data?.prices, data?.invoices]
      .flatMap((rows: any) => rows?.find((item: any) => item?.identity?.mode)?.identity?.mode || [])
      .find(Boolean), [data]);
  const identityVisible = identityMode === "shadow" || identityMode === "on";
  const aggregateIdentity = data?.checks?.identity
    ? { ...data.checks.identity, mode: data.checks.identity.mode || identityMode }
    : data?.identity;
  const checkboxVisible = supplierIdentityCheckboxVisible({ sheet, tab, mode: identityMode });
  const effectiveOnlyIdentityReview = onlyIdentityReview && checkboxVisible;
  useEffect(() => { setVisibleLimit(200); }, [tab, filter, onlyIdentityReview, month, year, supplier]);
  const needle = filter.trim().toLowerCase();
  const identityBadge = (item: any) => {
    if (!identityVisible || !item?.identity) return null;
    const identity = { ...item.identity, mode: item.identity.mode || identityMode };
    if (!isIdentityVisible(identity)) return null;
    const multi = isMultiProductReliable(identity) || isMultiProductPreview(identity);
    const detail = identityDetailText(identity);
    const proposedKey = proposedKeyText(item);
    const canonicalText = multi ? "" : identityCanonicalText(item, identity);
    return <small className="recognized-tag">{detail}{canonicalText && !canonicalText.endsWith(item.article || "") ? ` · ${canonicalText}` : ""}{item.code ? ` · codice ${item.code}` : ""}{proposedKey && !detail.includes(proposedKey) ? ` · ${proposedKey}` : ""}</small>;
  };
  const days = useMemo(() => {
    const y = data?.deliveries?.year; if (!y) return [] as string[];
    const n = new Date(y, month + 1, 0).getDate();
    return Array.from({ length: n }, (_, i) => `${y}-${String(month + 1).padStart(2, "0")}-${String(i + 1).padStart(2, "0")}`);
  }, [data, month]);
  // Indice di ricerca precalcolato una volta per payload (haystack +
  // flag review): a ogni tasto si filtra solo la tab attiva, senza
  // ricostruire stringhe né riscansionare le altre tab. Export CSV usa
  // le stesse righe filtrate della tab attiva, senza limite rendering.
  const searchIndex = useMemo(() => {
    const entry = (item: any, text: string, review: boolean) => ({
      item,
      haystack: `${text} ${item?.canonical_name || ""} ${item?.code || ""} ${item?.identity?.canonical_name || ""} ${item?.identity?.candidate_canonical_name || ""} ${item?.identity?.state || ""} ${item?.identity?.identity_state || ""} ${(item?.source_descriptions || []).join(" ")} ${Object.keys(item?.identity_states || {}).join(" ")} ${item?.proposed_key || ""} ${(item?.proposed_keys || []).join(" ")} ${item?.identity?.proposed_key || ""} ${(item?.identity?.proposed_keys || []).join(" ")}`.toLowerCase(),
      review,
    });
    const reviewOf = (item: any) => isIdentityToReview(
      item?.identity ? { ...item.identity, mode: item.identity.mode || identityMode } : null,
    );
    // Solo tab attiva: con pagine accumulate non si costruiscono
    // haystack per tutte le viste a ogni caricamento.
    switch (tab) {
      case "deliveries": return { deliveries: (data?.deliveries?.rows || []).map((r: any) => entry(r, r.article || "", reviewOf(r))) };
      case "movements": return { movements: (data?.movements || []).map((m: any) => entry(m, `${m.article || ""} ${m.invoice_number || ""} ${m.code || ""}`, reviewOf(m))) };
      case "summary": return { summary: (data?.summary || []).map((r: any) => entry(r, `${r.article || ""} ${r.code || ""}`, reviewOf(r))) };
      case "prices": return { prices: (data?.prices || []).map((price: any) => entry(price, sheet ? `${price.description || ""} ${price.invoice_number || ""} ${price.code || ""}` : price.article || "", reviewOf(price))) };
      case "invoices": return { invoices: (data?.invoices || []).map((i: any) => entry(i, `${i.invoice_number || ""}`, invoiceIdentityToReview(i, identityMode))) };
      default: return {};
    }
  }, [data, identityMode, sheet, tab]);
  const filteredActive = useMemo(() => {
    const rows = (searchIndex as any)[tab] as Array<{ item: any; haystack: string; review: boolean }> | undefined;
    if (!rows) return [];
    if (!needle && !effectiveOnlyIdentityReview) return rows.map((row) => row.item);
    return rows
      .filter((row) => (!needle || row.haystack.includes(needle)) && (!effectiveOnlyIdentityReview || row.review))
      .map((row) => row.item);
  }, [searchIndex, tab, needle, effectiveOnlyIdentityReview]);
  const filteredDeliveries = tab === "deliveries" ? filteredActive : [];
  const filteredMovements = tab === "movements" ? filteredActive : [];
  const filteredSummary = tab === "summary" ? filteredActive : [];
  const filteredPrices = tab === "prices" ? filteredActive : [];
  const filteredInvoices = tab === "invoices" ? filteredActive : [];
  const accumulatedText = data?.pagination?.accumulated
    ? `pagine accumulate fino a offset ${data.pagination.accumulated_until_offset}: ${Object.entries(data.pagination.totals || {}).map(([view, total]: any) => `${view} ${data.pagination.returned?.[view] ?? 0}/${total}`).join(", ")}${data.pagination.gap_views?.length ? `; viste con salto dichiarato: ${data.pagination.gap_views.join(", ")}` : ""}`
    : `prima pagina backend limit ${SUPPLIER_ORDERS_PAGE_LIMIT}/history prezzi 0`;
  const scopeFor = (scope: string) => exportScopeText(`${scope} · ${accumulatedText} · ${exportLimitText(data)} · CSV sulle righe filtrate delle pagine backend caricate, limite rendering UI non applicato`, [
    filter.trim() ? `testo “${filter.trim()}”` : null,
    effectiveOnlyIdentityReview ? "solo identità da verificare" : null,
  ]);
  // Header e valori derivano dalla stessa modalità/sorgente: non dalla
  // presenza di identity in un'altra tab o in un sottoinsieme filtrato.
  const identityHeadersFor = (_rows?: any[]) => identityCsvHeaders(identityVisible);
  const aggregateScope = filter.trim() || effectiveOnlyIdentityReview
    ? "esclusioni aggregate intero ambito fornitore/periodo caricato, non filtrate dai filtri CSV"
    : "esclusioni aggregate intero ambito esportato";
  const identityValues = (item: any) => identityCsvValues({
    canonical_name: item?.canonical_name,
    candidate_canonical_name: item?.candidate_canonical_name,
    product_uuid: item?.product_uuid,
    candidate_product_uuid: item?.candidate_product_uuid,
    product_uuids: item?.product_uuids || item?.identity?.product_uuids,
    candidate_product_uuids: item?.candidate_product_uuids || item?.identity?.candidate_product_uuids,
    proposed_product_uuids: item?.proposed_product_uuids || item?.identity?.proposed_product_uuids,
    proposed_key: item?.proposed_key || item?.identity?.proposed_key,
    proposed_keys: item?.proposed_keys || item?.identity?.proposed_keys,
    identity: item?.identity ? { ...item.identity, mode: item.identity.mode || identityMode } : identityVisible ? { mode: identityMode } : null,
  }, aggregateIdentity, { aggregateScope });
  const exportDeliveriesCsv = () => {
    const all = [...new Set<string>(filteredDeliveries.flatMap((r: any) => Object.keys(r.days)))].sort();
    const scope = scopeFor(`Consegne giornaliere · anno ${data?.deliveries?.year || ""} · tutti i giorni con consegne nell’anno`);
    const deliveryIdentityHeaders = identityHeadersFor(filteredDeliveries);
    download(`consegne-${data?.deliveries?.year}.csv`, [
      ["Ambito export", "Articolo", "UM", ...deliveryIdentityHeaders, ...all],
      ...filteredDeliveries.flatMap((r: any) => [
        [scope, r.article, r.unit, ...(deliveryIdentityHeaders.length ? identityValues(r) : []), ...all.map((d) => r.days[d] ?? "")],
        [scope, "   ↳ Prezzo unitario", "", ...deliveryIdentityHeaders.map(() => ""), ...all.map((d) => r.prices?.[d] ?? "")],
      ]),
    ]);
  };
  const exportMovementsCsv = () => { const scope = scopeFor("Dettaglio articoli"); const headers = identityHeadersFor(filteredMovements); download("dettaglio-articoli.csv", [
    ["Ambito export", "Articolo", "Quantità", "UM", "Data ordine", "Cod. articolo", "N. ordine", "N. fattura", "Data fattura", "Tipo documento", "Prezzo unit.", ...headers, "Chiave articolo"],
    ...filteredMovements.map((m: any) => [scope, m.article, m.quantity, m.unit, m.order_date ?? (sheet ? "" : m.date), m.code, m.order_number, m.invoice_number, m.invoice_date ?? m.date, m.document_type, m.unit_price, ...(headers.length ? identityValues(m) : []), m.key]),
  ]); };
  const exportSummaryCsv = () => { const scope = scopeFor("Riepilogo per articolo"); const headers = identityHeadersFor(filteredSummary); download("riepilogo-articoli.csv", [
    ["Ambito export", "Articolo", "Cod. articolo", "UM", "Quantità totale (netta)", "di cui resi", "N. righe", "Primo ordine", "Ultimo ordine", ...headers, "Chiave articolo"],
    ...filteredSummary.map((r: any) => [scope, r.article, r.code, r.unit, r.net_quantity, r.credited_quantity, r.rows, r.first_date, r.last_date, ...(headers.length ? identityValues(r) : []), r.key]),
  ]); };
  const exportPricesCsv = () => {
    const scope = scopeFor("Prezzi da fatture"); const headers = identityHeadersFor(filteredPrices);
    if (sheet) {
      download("prezzi-da-fatture.csv", [
        ["Ambito export", "Data fattura", "Numero fattura", "Data DDT", "Tipo doc.", "Codice articolo", "Descrizione", "Quantità (+/-)", "UM", "Prezzo unit. €", "Totale riga (+/-) €", "IVA %", "File XML", "Riga fattura", ...headers],
        ...filteredPrices.map((price: any) => [scope, price.invoice_date, price.invoice_number, price.ddt_date, price.doc_type, price.code, price.description, price.quantity, price.unit, price.unit_price, price.line_total, price.vat_rate, price.xml_file, price.invoice_line, ...(headers.length ? identityValues(price) : [])]),
      ]);
    } else {
      download("prezzi-articoli.csv", [
        ["Ambito export", "Articolo", "Ultima data", "Ultimo prezzo", "Minimo", "Massimo", "Normalizzato", "Unità normalizzata", ...headers, "Chiave articolo"],
        ...filteredPrices.map((price: any) => [scope, price.article, price.last_date, price.last_price, price.min_price, price.max_price, price.last_normalized_price, price.normalized_unit, ...(headers.length ? identityValues(price) : []), price.key]),
      ]);
    }
  };
  const exportInvoicesCsv = () => { const scope = scopeFor("Fatture ricevute"); const headers = identityHeadersFor(filteredInvoices); download("fatture-ricevute.csv", [
    ["Ambito export", "Data fattura", "Numero fattura", "Data DDT", "Tipo", "Righe prodotto", "Imponibile da righe €", "IVA riepilogo €", "Totale fattura €", "XML origine", "Esito quadratura", "Differenza €", ...headers, ...(identityVisible ? ["Identità da verificare", "Righe identità da verificare", "Stati identità fattura", "Ambito identità fattura"] : [])],
    ...filteredInvoices.map((i: any) => [scope, i.invoice_date, i.invoice_number, i.ddt_date, i.doc_type ?? i.type, i.product_rows, i.rows_amount, i.vat, i.total, i.xml_file ?? i.source_filename, i.outcome, i.difference, ...(headers.length ? identityValues(i) : []), ...(identityVisible ? [invoiceIdentityToReview(i, identityMode) ? "sì" : "no", i.identity_review_rows ?? i.identity_to_review_rows ?? "", identityStatesCountText(i.identity_states || i.identity?.states, identityMode), identityScopeLabel(i.identity_scope)] : [])]),
  ]); };
  const exportXmlCsv = () => download("fatture-senza-xml.csv", [
    ["Ambito export", "N. fattura mancante", "Data fattura", "Movimenti", "Note", "XML ricevuto?"],
    ...(data?.xml_checks || []).map((r: any) => [exportScopeText(`Controlli XML · intero controllo caricato · ${exportLimitText(data)}`, []), r.invoice_number, r.invoice_date, r.movements, r.note, "NO"]),
  ]);
  const visibleTabs = TABS.filter(([k]) => sheet || !["xml"].includes(k));
  const panelId = "supplier-orders-panel";
  const onTabKeyDown = (event: KeyboardEvent<HTMLButtonElement>, index: number) => {
    if (!["ArrowRight", "ArrowLeft", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const next = visibleTabs[nextListIndex(index, visibleTabs.length, event.key)];
    if (!next) return;
    setTab(next[0]);
    setArticle(undefined);
    window.setTimeout(() => document.getElementById(`supplier-orders-tab-${next[0]}`)?.focus(), 0);
  };

  const viewTotals: Record<string, number> = data?.pagination?.totals || data?.checks?.pagination?.totals || {};
  const viewLoaded: Record<string, number> = {
    deliveries: data?.deliveries?.rows?.length || 0,
    movements: data?.movements?.length || 0,
    summary: data?.summary?.length || 0,
    prices: data?.prices?.length || 0,
    invoices: data?.invoices?.length || 0,
    verify_rows: data?.checks?.verify_rows?.length || 0,
    xml_checks: data?.xml_checks?.length || 0,
  };
  const renderMore = (total: number, view?: string, limit = visibleLimit, setLimit: (value: number) => void = setVisibleLimit) => {
    const backendTotal = view ? viewTotals[view] : undefined;
    const loaded = view ? viewLoaded[view] : undefined;
    const backendHasMore = Boolean(view && backendTotal != null && loaded != null && loaded < backendTotal);
    if (total > limit) return (
      <p role="status">
        <small>Mostrate {Math.min(limit, total)} di {total} righe filtrate caricate per non appesantire la pagina; CSV include le righe filtrate delle pagine caricate{backendHasMore ? `; backend: caricate ${loaded} di ${backendTotal} in questa vista` : ""}.</small>{" "}
        <button type="button" className="secondary-btn" onClick={() => setLimit(nextVisibleLimit(limit, total))}>Mostra altre {Math.min(200, total - limit)}</button>
      </p>
    );
    if (backendHasMore) return (
      <p role="status">
        <small>Caricate {loaded} di {backendTotal} righe dal backend in questa vista (pagine da {SUPPLIER_ORDERS_PAGE_LIMIT}); filtro e CSV valgono sulle righe caricate, checks/totali sull’intero pool.</small>{" "}
        <button type="button" className="secondary-btn" disabled={loadingMore} onClick={loadMore}>{loadingMore ? "Caricamento…" : "Carica altre righe dal backend"}</button>
      </p>
    );
    return total > 200 ? <p role="status"><small>Mostrate tutte le {total} righe filtrate caricate{backendTotal != null ? ` · totale backend vista ${backendTotal}` : ""}.</small></p> : null;
  };

  const uploader = <div className="button-row">
    <input ref={input} type="file" accept=".xlsx" hidden onChange={(e) => upload(e.target.files)} />
    <button className="secondary-btn" disabled={supabaseOnline} title={supabaseOnline ? "Disponibile solo nell’app locale" : undefined} onClick={() => input.current?.click()}>Usa un mio foglio ordini (.xlsx, facoltativo)</button>
    {data?.source === "sheet" && <><label>Max righe Excel per scheda <select aria-label="Massimo righe Excel per scheda" value={excelMaxRows} onChange={(e) => setExcelMaxRows(e.target.value)}><option value="">Tutte</option><option value="200">200</option><option value="1000">1000</option><option value="5000">5000</option></select></label><button className="secondary-btn" disabled={supabaseOnline} aria-describedby="supplier-orders-excel-scope" onClick={exportExcel}>Scarica Excel ({excelMaxRows ? `max ${excelMaxRows} righe/scheda` : "intero foglio"}, senza filtri)</button><small id="supplier-orders-excel-scope">Excel backend: {excelMaxRows ? `max ${excelMaxRows} righe per scheda (max_rows_per_sheet), troncamento dichiarato nel file` : "intero foglio/anno"}; ignora filtri testo, identità e mese; CSV frontend: righe filtrate delle pagine caricate.</small></>}
    {message && <span role="status">{message}</span>}
  </div>;

  if (supabaseOnline) return <div className="supplier-orders" role="status"><div className="panel-title"><h3>Ordini · {supplier}</h3></div><Empty title="Ordini fornitore non disponibili online" text="Consegne, dettaglio articolo, caricamento foglio ed export ordini richiedono l’app locale." />{message && <p role="status">{message}</p>}</div>;
  if (error) return <><Empty title="Ordini non disponibili" text={error} />{uploader}</>;
  if (!data) return <Loading label="Caricamento ordini fornitore…" />;
  const c = data.checks || {};
  const articleHasIdentity = Boolean(article?.movements?.some((m: any) => m.identity));
  if (!c.movements) return <><Empty title="Nessun ordine per questo fornitore" text="Non risultano fatture di questo fornitore né in archivio né nel centrale. Controlla che l'archivio sia sincronizzato (Impostazioni → Archivio centrale)." />{uploader}</>;

  return (
    <div className="supplier-orders">
      <div className="panel-title"><h3>Ordini · {supplier}</h3></div>
      {uploader}
      {!sheet && c.invoices_without_rows > 0 && <p className="muted" role="status">{c.invoices_without_rows} fatture non hanno ancora le righe scaricate dal centrale: riapri la pagina tra poco per completare i dati.</p>}
      <p className="muted">{sheet ? `Foglio: ${data.filename || "caricato"} · data di riferimento: data ordine; se mancante, data fattura.` : "Calcolato dalle fatture in cache (data fattura). Per numero ordine, DDT e codici carica il foglio ordini."} Payload: {payloadLimitText(data)}; {accumulatedText}; rendering a blocchi da 200 righe, filtro/CSV sulle pagine backend caricate, checks/totali sull’intero pool.</p>
      {(data?.pagination?.has_more || data?.checks?.pagination?.has_more) && <p role="status"><small>Altre righe nel pool in almeno una vista (pagine backend da {SUPPLIER_ORDERS_PAGE_LIMIT}, history prezzi 0): {Object.entries(viewTotals).map(([view, total]) => `${view} ${viewLoaded[view] ?? 0}/${total}`).join(" · ")}.</small>{" "}<button type="button" className="secondary-btn" disabled={loadingMore} onClick={loadMore}>{loadingMore ? "Caricamento…" : "Carica altre righe dal backend (tutte le viste)"}</button></p>}
      <div className="button-row" role="tablist" aria-label="Viste ordini fornitore">
        {visibleTabs.map(([key, label], index) => <button key={key} id={`supplier-orders-tab-${key}`} type="button" role="tab" aria-selected={tab === key} aria-controls={panelId} tabIndex={tab === key ? 0 : -1} className={tab === key ? "primary-btn" : "secondary-btn"} onClick={() => { setTab(key); setArticle(undefined); }} onKeyDown={(event) => onTabKeyDown(event, index)}>{label}</button>)}
      </div>
      <div id={panelId} role="tabpanel" aria-labelledby={`supplier-orders-tab-${tab}`}>
      {identityVisible && <div className="muted" role="status" aria-live="polite"><Status tone={identityTone(aggregateIdentity || { mode: identityMode })}>{identityModeLabel(identityMode)}</Status>{c.identity ? ` ${identitySummaryText(aggregateIdentity)}` : ""}{sheet && c.identity_states ? ` · stati dichiarati: ${identityStatesCountText(c.identity_states, identityMode)}` : ""}{c.identity_scope ? ` · ambito: ${identityScopeLabel(c.identity_scope)}` : ""}{sheet ? " · chiave originale del foglio conservata; aggregazione del foglio non riorganizzata" : ""}</div>}
      {["deliveries", "movements", "summary", "prices", "invoices"].includes(tab) && <><input type="search" aria-label="Filtra ordini per articolo, codice, prodotto o fattura" autoComplete="off" placeholder="Filtra articolo, codice, prodotto o fattura…" value={filter} onChange={(e) => setFilter(e.target.value)} />{checkboxVisible && <> <label><input type="checkbox" checked={onlyIdentityReview} onChange={(e) => setOnlyIdentityReview(e.target.checked)} /> Solo identità da verificare</label></>}{data?.pagination?.truncated && <small role="status"> Filtro sulle pagine backend caricate; usa «Carica altre righe» per estendere il perimetro.</small>}</>}

      {article && <article className="panel detail-panel">
        <div className="panel-title"><h3 ref={articleHeading} tabIndex={-1}>↩ {article.article}</h3><button className="secondary-btn" aria-label={`Chiudi dettaglio articolo ${article.article} e torna alle consegne`} onClick={() => { setArticle(undefined); window.setTimeout(() => restoreFocus(articleOpener.current, "supplier-orders-tab-deliveries"), 0); }}>Torna alle consegne</button></div>
        {article.ambiguous && <p role="status">Chiave articolo ambigua ({(article.candidates || []).join(", ")}): codice e descrizione omonimi non vengono fusi; apri il dettaglio dalla riga con tipo chiave dichiarato.</p>}
        <p><b>Codice:</b> {article.code} · <b>Unità:</b> {article.unit} · <b>Quantità netta:</b> {article.net_quantity == null ? "— (unità miste, vedi sotto)" : qty(article.net_quantity)} · <b>Resi:</b> {article.credited_quantity == null ? "—" : qty(article.credited_quantity)} · <b>Movimenti:</b> {article.movements_total ?? article.history_pagination?.total ?? article.movements.length} totali, {article.movements.length} in questa finestra · <b>Senza data ordine:</b> {article.without_order_date} · <b>Chiave:</b> {article.original_key || article.code} ({article.original_key_type === "code" ? "codice" : "descrizione"})</p>
        {article.mixed_units && article.quantities_by_unit && <p role="status"><small>Unità miste non sommate{identityMode === "on" ? "" : " nel dettaglio (totale legacy dichiarato a parte)"}: {Object.values(article.quantities_by_unit).map((bucket: any) => `${bucket.unit || "unità non dichiarata"}: netta ${qty(bucket.net_quantity)} · resi ${qty(bucket.credited_quantity)} · ${bucket.rows} righe`).join(" · ")}{article.legacy_net_quantity != null && identityMode !== "on" ? ` · totale legacy misto ${qty(article.legacy_net_quantity)}` : ""}</small></p>}
        {identityVisible && article.identity && <p role="status"><b>Identità:</b> {identityDetailText({ ...article.identity, mode: article.identity.mode || identityMode })}{identityCanonicalText(article, { ...article.identity, mode: article.identity.mode || identityMode }) ? ` · ${identityCanonicalText(article, { ...article.identity, mode: article.identity.mode || identityMode })}` : ""}{identityUuidText(article, { ...article.identity, mode: article.identity.mode || identityMode }) ? ` · ${identityUuidText(article, { ...article.identity, mode: article.identity.mode || identityMode })}` : ""}{proposedKeyText(article) && !identityDetailText({ ...article.identity, mode: article.identity.mode || identityMode }).includes(proposedKeyText(article)) ? ` · ${proposedKeyText(article)}` : ""} · chiave originale {article.original_key || article.code || article.article}</p>}
        <p role="status"><small>Movimenti articolo: finestra {article.history_pagination ? `${(article.history_pagination.offset ?? 0) + (article.movements.length ? 1 : 0)}–${(article.history_pagination.offset ?? 0) + article.movements.length} di ${article.history_pagination.total ?? article.movements_total ?? article.movements.length} (limite history ${article.history_pagination.limit ?? 500}${article.history_pagination.truncated ? ", history troncata dal backend: usa Precedenti/Successivi per raggiungerla tutta" : ""})` : `${article.movements.length} caricati`}, rendering a blocchi da 200. Payload dettaglio: {payloadLimitText(article)}.{article.quantities_by_unit_truncated ? ` Bucket unità mostrati ${article.quantities_by_unit_returned} di ${article.quantities_by_unit_total} (totali sull’intero pool).` : ""}</small>{" "}
          {article.history_pagination?.has_previous && articleRequest && <button type="button" className="secondary-btn" disabled={articleLoading} onClick={() => openArticle(articleRequest.code, articleRequest.unit, articleRequest.keyType, article.history_pagination.previous_offset ?? Math.max(0, (article.history_pagination.offset ?? 0) - 500))}>← Movimenti precedenti</button>}{" "}
          {article.history_pagination?.has_more && articleRequest && <button type="button" className="secondary-btn" disabled={articleLoading} onClick={() => openArticle(articleRequest.code, articleRequest.unit, articleRequest.keyType, article.history_pagination.next_offset ?? undefined)}>Movimenti successivi →</button>}
        </p>
        <div className="table-wrap"><table><thead><tr><th scope="col">Data</th><th scope="col">Quantità</th><th scope="col">Prezzo unit.</th><th scope="col">Fattura</th><th scope="col">N. ordine</th>{identityVisible && article.movements.some((m: any) => m.identity) && <th scope="col">Identità</th>}</tr></thead>
          <tbody>{visiblePage(article.movements, articleLimit).map((m: any, i: number) => <tr key={`${orderRowKey(m, article.article)}|${m.invoice_number || ""}|${m.date || ""}|${i}`} style={m.credit ? { background: "#fde2e2" } : m.uses_invoice_date ? { background: "#fff6bf" } : undefined}><td>{m.date ? day(m.date) : "—"}</td><td>{qty(m.quantity)}</td><td>{m.unit_price != null ? euro(m.unit_price) : "—"}</td><td>{m.invoice_number}</td><td>{m.order_number}</td>{identityVisible && articleHasIdentity && <td>{m.identity ? identityDetailText({ ...m.identity, mode: m.identity.mode || identityMode }) : "—"}</td>}</tr>)}</tbody></table></div>
        {renderMore(article.movements.length, undefined, articleLimit, setArticleLimit)}<p><small>Giallo = data fattura (data ordine mancante) · Rosso = nota di credito / reso</small></p>
      </article>}

      {!article && tab === "deliveries" && <>
        <label>Anno consegne <select aria-label="Anno consegne" value={data.deliveries.year ?? ""} onChange={(e) => setYear(Number(e.target.value))}>{data.deliveries.years.map((y: number) => <option key={y} value={y}>{y}</option>)}</select></label>{" "}
        <label>Mese consegne <select aria-label="Mese consegne" value={month} onChange={(e) => setMonth(Number(e.target.value))}>{MONTHS.map((m, i) => <option key={m} value={i}>{m}</option>)}</select></label>
        <button className="secondary-btn" onClick={exportDeliveriesCsv}>Scarica CSV (anno, filtri applicati)</button>
        <p><small>Clicca sull'articolo per il dettaglio. Giallo = data fattura (data ordine mancante) · Rosso = reso. Sotto ogni articolo il prezzo da fattura.</small></p>
        <div className="table-wrap"><table><thead><tr><th scope="col">ARTICOLO / PRODOTTO (sotto: prezzo)</th>{days.map((d) => <th scope="col" key={d} title={fullDayLabel(d)}><span aria-hidden="true">{Number(d.slice(8))}</span><span className="sr-only">{fullDayLabel(d)}</span></th>)}</tr></thead>
          <tbody>{visiblePage(filteredDeliveries, visibleLimit).flatMap((r: any) => [
            <tr key={orderRowKey(r)}><td><button className="link-btn" onClick={() => openArticle(r.original_key || r.code || r.article, undefined, r.original_key_type)} style={{ border: 0, background: "transparent", padding: 0, font: "inherit", textDecoration: "underline", cursor: "pointer" }}>{r.article}</button>{identityBadge(r)}</td>
              {days.map((d) => { const v = r.days[d]; return <td key={d} style={v == null ? undefined : v < 0 ? { background: "#fde2e2" } : (r.invoice_date_days || []).includes(d) ? { background: "#fff6bf" } : undefined}>{v != null ? qty(v) : ""}</td>; })}</tr>,
            <tr key={`${orderRowKey(r)}|price`}><td><small>↳ Prezzo unitario (€/ {r.unit})</small></td>{days.map((d) => <td key={d}><small>{r.prices?.[d] != null ? euro(r.prices[d]) : ""}</small></td>)}</tr>,
          ])}</tbody></table></div>{renderMore(filteredDeliveries.length, "deliveries")}</>}

      {!article && tab === "movements" && <>
        <button className="secondary-btn" onClick={exportMovementsCsv}>Scarica CSV (filtri applicati)</button>
        <div className="table-wrap"><table><thead><tr><th scope="col">Articolo</th><th scope="col">Quantità</th><th scope="col">UM</th><th scope="col">Data ordine</th><th scope="col">Cod. articolo</th><th scope="col">N. ordine</th><th scope="col">N. fattura</th><th scope="col">Data fattura</th><th scope="col">Tipo documento</th><th scope="col">Prezzo unit.</th></tr></thead>
          <tbody>{visiblePage(filteredMovements, visibleLimit).map((m: any, i: number) => <tr key={`${orderRowKey(m)}|${m.invoice_number || ""}|${m.order_date || m.date || ""}|${i}`}><td>{m.article}{identityBadge(m)}</td><td>{qty(m.quantity)}</td><td>{m.unit}</td><td>{m.order_date ? day(m.order_date) : "—"}</td><td>{m.code || "—"}</td><td>{m.order_number || "—"}</td><td>{m.invoice_number}</td><td>{m.invoice_date ? day(m.invoice_date) : m.date ? day(m.date) : "—"}</td><td>{m.document_type}</td><td>{m.unit_price ? euro(m.unit_price) : "—"}</td></tr>)}</tbody></table></div>{renderMore(filteredMovements.length, "movements")}</>}

      {!article && tab === "summary" && <>
        <button className="secondary-btn" onClick={exportSummaryCsv}>Scarica CSV (filtri applicati)</button>
        <div className="table-wrap"><table><thead><tr><th scope="col">Articolo</th><th scope="col">Cod. articolo</th><th scope="col">UM</th><th scope="col">Quantità totale (netta)</th><th scope="col">di cui resi</th><th scope="col">N. righe</th><th scope="col">Primo ordine</th><th scope="col">Ultimo ordine</th></tr></thead>
          <tbody>{visiblePage(filteredSummary, visibleLimit).map((r: any) => <tr key={orderRowKey(r)}><td>{r.article}{identityBadge(r)}</td><td>{r.code || "—"}</td><td>{r.unit}</td><td>{qty(r.net_quantity)}</td><td>{r.credited_quantity ? qty(r.credited_quantity) : "—"}</td><td>{r.rows}</td><td>{r.first_date ? day(r.first_date) : "—"}</td><td>{r.last_date ? day(r.last_date) : "—"}</td></tr>)}</tbody></table></div>{renderMore(filteredSummary.length, "summary")}</>}

      {!article && tab === "checks" && <>
        <div className="kpi-grid">
          <div><span>Articoli distinti (codici)</span><b>{c.distinct_articles}</b></div><div><span>Movimenti</span><b>{c.movements}</b></div>
          <div><span>Date ordine mancanti</span><b>{c.undated_movements}</b></div><div><span>Note di credito</span><b>{c.credit_notes}</b></div>
          {sheet && <><div><span>Fatture XML elaborate</span><b>{c.invoices}</b></div><div><span>Righe prezzo inserite</span><b>{c.price_rows}</b></div></>}
          {identityVisible && c.identity && <><div><span>{isIdentityPreview(aggregateIdentity) ? "Righe che includerebbe se attivata" : "Righe identità affidabile incluse"}</span><b>{c.identity.included_rows ?? "—"}</b></div><div><span>{isIdentityPreview(aggregateIdentity) ? "Righe che escluderebbe se attivata" : "Righe escluse dai confronti affidabili"}</span><b>{c.identity.excluded_rows ?? "—"}</b></div></>}
          {identityVisible && c.identity_states && <><div><span>Articoli {identityStateCountLabel("confirmed", identityMode).toLowerCase()}</span><b>{c.identity_confirmed_articles ?? c.identity_states.confirmed ?? 0}</b></div><div><span>Articoli {identityStateCountLabel("auto_high", identityMode).toLowerCase()}</span><b>{c.identity_states.auto_high ?? 0}</b></div><div><span>Articoli suggeriti · da verificare</span><b>{(c.identity_states.suggested ?? 0) + (c.identity_states.identity_suggested ?? 0)}</b></div><div><span>Articoli automatici suggeriti · da verificare</span><b>{(c.identity_states.suggested_auto_high ?? 0) + (c.identity_states.identity_suggested_auto_high ?? 0)}</b></div>{identityMode === "on" && <div><span>Articoli confermati/automatici affidabili (anche più prodotti)</span><b>{(c.identity_states.mixed_reliable ?? 0) + (c.identity_states.multi_product_reliable ?? 0)}</b></div>}{identityMode === "shadow" && <div><span>Articoli in anteprima non applicati (anche più prodotti)</span><b>{(c.identity_states.mixed_preview ?? 0) + (c.identity_states.multi_product_preview ?? 0)}</b></div>}<div><span>Articoli provvisori/legacy non confermati</span><b>{(c.identity_states.provisional ?? 0) + (c.identity_states.legacy ?? 0)}</b></div><div><span>Articoli identità sconosciuta</span><b>{c.identity_states.unknown ?? 0}</b></div><div><span>Articoli identità mista/conflitto</span><b>{(c.identity_states.mixed ?? 0) + (c.identity_states.identity_mixed ?? 0) + (c.identity_conflict_articles ?? c.identity_states.conflict ?? 0) + (c.identity_states.identity_multiple_candidates ?? 0)}</b></div><div><span>Articoli rifiutati/sostituiti/scaduti/futuri</span><b>{(c.identity_states.rejected ?? 0) + (c.identity_states.superseded ?? 0) + (c.identity_states.expired ?? 0) + (c.identity_states.future ?? 0) + (c.identity_states.not_yet_valid ?? 0)}</b></div><div><span>Articoli archiviati</span><b>{(c.identity_states.archived ?? 0) + (c.identity_states.identity_archived ?? 0)}</b></div><div><span>Articoli da verificare</span><b>{Object.entries(c.identity_states).reduce((total, [state, count]) => total + (isIdentityReviewState(state) || (identityMode === "on" && (state === "mixed_preview" || state === "multi_product_preview")) || (identityMode === "shadow" && (state === "mixed_reliable" || state === "multi_product_reliable")) ? Number(count) || 0 : 0), 0)}</b></div></>}
        </div>
        {identityVisible && <p role="status"><small>Ambito verifiche identità: {c.identity_scope ? identityScopeLabel(c.identity_scope) : "intero ambito fornitore/periodo caricato"}{c.identity_counts_scope || c.counts_scope ? ` · conteggi: ${identityScopeLabel(c.identity_counts_scope || c.counts_scope)}` : ""}{sheet ? " · articoli distinti per chiave interna nei movimenti" : ""}. KPI auto_high: {identityMode === "on" ? "automatici applicati affidabili, non proposti da verificare" : "automatici in anteprima non applicati"}; suggeriti conteggiati a parte.{c.identity_would_include_rows != null ? ` Righe fornitore intero pool: would-include ${c.identity_would_include_rows}, would-be ${c.identity_would_be_rows ?? "—"}, suggerite ${c.identity_suggested_rows ?? "—"}, altre ${c.identity_other_rows ?? "—"}.` : ""}</small></p>}
        <p><small>Criterio: data ordine; in sua assenza, data fattura. I resi (note di credito) sono quantità negative.</small></p>
        {sheet && <div className="table-wrap"><table><thead><tr><th scope="col">Riga origine</th><th scope="col">Codice</th><th scope="col">Articolo</th><th scope="col">Quantità</th><th scope="col">UM</th><th scope="col">Data utilizzata</th><th scope="col">Tipo documento</th><th scope="col">Motivo verifica</th></tr></thead>
          <tbody>{visiblePage(c.verify_rows || [], visibleLimit).map((r: any) => <tr key={`${r.origin_row}|${orderRowKey(r)}`}><td>{r.origin_row}</td><td>{r.code}</td><td>{r.article}</td><td>{qty(r.quantity)}</td><td>{r.unit}</td><td>{r.date_used ? day(r.date_used) : "—"}</td><td>{r.document_type}</td><td>{r.reason}</td></tr>)}</tbody></table></div>}{sheet && renderMore((c.verify_rows || []).length, "verify_rows")}</>}

      {!article && tab === "prices" && (sheet ? <>
        <button className="secondary-btn" onClick={exportPricesCsv}>Scarica CSV (filtri applicati)</button>
        <div className="table-wrap"><table><thead><tr><th scope="col">Data fattura</th><th scope="col">Numero</th><th scope="col">Data DDT</th><th scope="col">Tipo</th><th scope="col">Codice</th><th scope="col">Descrizione</th><th scope="col">Quantità</th><th scope="col">UM</th><th scope="col">Prezzo unit. €</th><th scope="col">Totale riga €</th><th scope="col">IVA %</th></tr></thead>
          <tbody>{visiblePage(filteredPrices, visibleLimit).map((p: any, i: number) => <tr key={`${orderRowKey(p)}|${p.invoice_number || ""}|${p.invoice_date || ""}|${i}`}><td>{p.invoice_date ? day(p.invoice_date) : "—"}</td><td>{p.invoice_number}</td><td>{p.ddt_date ? day(p.ddt_date) : "—"}</td><td>{p.doc_type}</td><td>{p.code}</td><td>{p.description}{identityBadge(p)}</td><td>{qty(p.quantity)}</td><td>{p.unit}</td><td>{p.unit_price != null ? euro(p.unit_price) : "—"}</td><td>{p.line_total != null ? euro(p.line_total) : "—"}</td><td>{p.vat_rate ?? "—"}</td></tr>)}</tbody></table></div>{renderMore(filteredPrices.length, "prices")}</> : <><button className="secondary-btn" onClick={exportPricesCsv}>Scarica CSV (filtri applicati)</button><div className="table-wrap"><table><thead><tr><th scope="col">Articolo</th><th scope="col">Ultima data</th><th scope="col">Ultimo prezzo</th><th scope="col">Minimo</th><th scope="col">Massimo</th><th scope="col">Normalizzato</th></tr></thead>
          <tbody>{visiblePage(filteredPrices, visibleLimit).map((p: any) => <tr key={orderRowKey(p)}><td>{p.article}{identityBadge(p)}{p.history_total != null ? <small className="recognized-tag">history prezzi {p.history_returned ?? p.history?.length ?? 0} di {p.history_total}{p.history_limit != null ? ` (limite ${p.history_limit})` : ""}{p.history_truncated ? ", troncata dal backend (UI chiede history 0; totale dichiarato, finestra raggiungibile via history_offset API)" : ""}{p.history_has_previous ? `, precedenti da offset ${p.history_previous_offset}` : ""}</small> : null}</td><td>{day(p.last_date)}</td><td>{euro(p.last_price)}</td><td>{euro(p.min_price)}</td><td>{euro(p.max_price)}</td><td>{p.last_normalized_price != null ? `${euro(Number(p.last_normalized_price))} / ${p.normalized_unit}` : "—"}</td></tr>)}</tbody></table></div>{renderMore(filteredPrices.length, "prices")}</>)}

      {!article && tab === "invoices" && <>
        <button className="secondary-btn" onClick={exportInvoicesCsv}>Scarica CSV (filtri applicati)</button>
        <div className="table-wrap"><table><thead><tr><th scope="col">Data fattura</th><th scope="col">Numero</th><th scope="col">Data DDT</th><th scope="col">Tipo</th><th scope="col">Righe prodotto</th><th scope="col">Imponibile da righe €</th><th scope="col">IVA €</th><th scope="col">Totale €</th><th scope="col">Esito quadratura</th><th scope="col">Differenza €</th></tr></thead>
          <tbody>{visiblePage(filteredInvoices, visibleLimit).map((i: any, index: number) => <tr key={`${i.invoice_number}-${i.invoice_date}-${i.doc_type ?? i.type ?? ""}-${index}`} style={i.outcome === "VERIFICARE" || i.outcome === "Differenza" ? { background: "#fff6bf" } : undefined}><td>{i.invoice_date ? day(i.invoice_date) : "—"}</td><td>{i.invoice_number}{identityVisible && (i.identity || i.identity_states) ? <small className="recognized-tag">{i.identity ? identityStateLabelFor({ ...i.identity, mode: i.identity.mode || identityMode }) : ""}{(() => { const states = i.identity_states || i.identity?.states || {}; const entries = Object.entries(states).filter(([, n]: any) => Number(n) > 0); return entries.length && !(entries.length === 1 && entries[0][0] === i.identity?.state) ? ` · ${identityStatesCountText(states, identityMode)}` : ""; })()}{(i.identity_review_rows ?? i.identity_to_review_rows) ? ` · ${i.identity_review_rows ?? i.identity_to_review_rows} righe da verificare` : ""}{i.identity && !Object.entries(i.identity_states || i.identity?.states || {}).length ? (() => { const label = identityReliabilityLabel({ ...i.identity, mode: i.identity.mode || identityMode }); return label ? ` · ${label}` : ""; })() : ""}{(() => { const text = identityCanonicalText(i, i.identity ? { ...i.identity, mode: i.identity.mode || identityMode } : null); return text && !/^più prodotti/.test(text) ? ` · ${text}` : ""; })()}{proposedKeyText(i) ? ` · ${proposedKeyText(i)}` : ""}{i.identity_scope ? ` · ambito: ${identityScopeLabel(i.identity_scope)}` : ""}{i.identity_empty_description_rows ? ` · ${i.identity_empty_description_rows} descrizioni vuote` : ""}{i.code || supplierCodesInlineText(i.identity?.supplier_codes) ? ` · codice ${i.code || supplierCodesInlineText(i.identity?.supplier_codes)}` : ""}{invoiceIdentityToReview(i, identityMode) && !(i.identity_review_rows ?? i.identity_to_review_rows) && !/da verificare/.test(i.identity ? identityStateLabelFor({ ...i.identity, mode: i.identity.mode || identityMode }) : "") ? " · da verificare" : ""}</small> : null}</td><td>{i.ddt_date ? day(i.ddt_date) : "—"}</td><td>{i.doc_type ?? i.type}</td><td>{i.product_rows}</td><td>{euro(i.rows_amount)}</td><td>{i.vat != null ? euro(i.vat) : "—"}</td><td>{euro(i.total)}</td><td>{i.outcome}</td><td>{i.difference != null ? euro(i.difference) : "—"}</td></tr>)}</tbody></table></div>{renderMore(filteredInvoices.length, "invoices")}</>}

      {!article && tab === "xml" && <>
        <div className="kpi-grid">
          <div><span>Fatture XML ricevute</span><b>{c.invoices}</b></div><div><span>Righe articoli con prezzo</span><b>{c.price_rows}</b></div>
          <div><span>Movimenti nel dettaglio</span><b>{c.movements}</b></div><div><span>Prezzi ancora mancanti</span><b>{c.missing_prices}</b></div>
          <div><span>Numeri fattura ancora da ricevere</span><b>{c.missing_xml_invoices}</b></div><div><span>Scostamenti quantità / fattura</span><b>{c.quantity_mismatches}</b></div>
        </div>
        <h4>Fatture presenti nel Dettaglio articoli per cui non è ancora stato fornito il file XML</h4>
        <button className="secondary-btn" onClick={exportXmlCsv}>Scarica CSV (intero controllo XML)</button>
        <div className="table-wrap"><table><thead><tr><th scope="col">N. fattura mancante</th><th scope="col">Data fattura</th><th scope="col">Movimenti</th><th scope="col">Note</th><th scope="col">XML ricevuto?</th></tr></thead>
          <tbody>{visiblePage(data.xml_checks || [], visibleLimit).map((r: any, index: number) => <tr key={`${r.invoice_number}-${r.invoice_date || ""}-${index}`}><td>{r.invoice_number}</td><td>{r.invoice_date ? day(r.invoice_date) : "—"}</td><td>{r.movements}</td><td>{r.note}</td><td>NO</td></tr>)}</tbody></table></div>{renderMore((data.xml_checks || []).length, "xml_checks")}</>}
      </div>
    </div>
  );
}
