import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Download, ChevronRight, Bell, Search } from "lucide-react";
import { api, eyeApi, euro, shortDate } from "../../lib/api";
import { InvoiceViewer, OpenInvoiceButton, type InvoiceRefTarget } from "../../components/InvoiceRef";
import {
  Empty,
  Loading,
  PageHeader,
  SearchBox,
  Status,
} from "../../components/UI";
import { Page } from "../../components/Shell";
import {useLatestRequest} from "../../hooks/useLatestRequest";
import { HistoricalReportPage } from "../HistoricalReport";

import {SortHeader, ariaSort, compareValues, sortIndicator, type SortDirection, type SortKey} from "./TableSort";
import {identityBadgeText, identityCandidateCapText, identitySearchCountsText, onlineSearchScopeText, searchOrderingLabel, registerEscapeHandler, safeCount} from "../../lib/productIdentity";
import { supabaseOnline } from "../../lib/supabaseDataService";
function DetailPreview({ detail, loading, onClose, consumerMode }: { detail: any; loading: boolean; onClose: () => void; consumerMode?: string | null }) {
  const closeRef = useRef<HTMLButtonElement>(null);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const [rowLimit, setRowLimit] = useState(200);
  useEffect(() => { setRowLimit(200); }, [detail?.invoice_number, detail?.source_hash]);
  useEffect(() => { if (detail || loading) closeRef.current?.focus(); }, [detail, loading]);
  useEffect(() => {
    if (!detail && !loading) return;
    // Registrazione stabile: re-render non sposta il livello sopra
    // un dialog nested aperto dopo (Escape chiude solo il top).
    return registerEscapeHandler(() => onCloseRef.current());
  }, [detail, loading]);
  if (!detail && !loading) return null;
  return (
    <article className="panel detail-panel detail-preview-panel" role="region" aria-labelledby="invoice-preview-heading">
      <div className="panel-title"><h2 id="invoice-preview-heading">Anteprima · Fattura {detail?.invoice_number || ""}</h2><button ref={closeRef} type="button" className="secondary-btn preview-close" aria-label={`Chiudi anteprima fattura ${detail?.invoice_number || ""}${detail?.supplier_name ? `, fornitore ${detail.supplier_name}` : ""}${detail?.invoice_date ? `, data ${detail.invoice_date}` : ""}`} title="Chiudi anteprima" onClick={onClose}>×</button></div>
      {loading && !detail ? <Loading label="Carico anteprima fattura…" /> : detail?.error ? <Empty title="Dettaglio non disponibile" text={detail.error} /> : detail ? <>
        <p><b>Fornitore:</b> {detail.supplier_name || "—"} · <b>Data:</b> {detail.invoice_date || "—"} · <b>Totale:</b> {euro(Number(detail.total))}</p>
        {detail.rows?.length ? <div className="table-wrap"><table><caption className="sr-only">Righe della fattura in anteprima</caption><thead><tr><th scope="col">Descrizione</th><th scope="col">Quantità</th><th scope="col">Prezzo unit.</th><th scope="col">Prezzo normalizzato</th><th scope="col">Totale riga</th></tr></thead><tbody>{detail.rows.slice(0, rowLimit).map((row: any, i: number) => { const normalized = row.normalized_price != null ? Number(row.normalized_price) : Number(row.quantity) > 0 && row.line_total != null ? Number(row.line_total) / Number(row.quantity) : null; const unit = row.normalized_unit || row.original_unit || "unità"; const badge = identityBadgeText(row, consumerMode || detail.identity?.mode); return <tr key={`${row.original_description}-${i}`}><td>{row.original_description || row.normalized_description || "—"}{badge && <small className="recognized-tag">{badge}</small>}</td><td>{row.quantity ?? "—"} {row.original_unit || row.normalized_unit || ""}</td><td>{row.unit_price != null ? euro(Number(row.unit_price)) : "—"}</td><td>{normalized != null && Number.isFinite(normalized) ? `${euro(normalized)} / ${unit}` : "Non disponibile"}</td><td>{row.line_total != null ? euro(Number(row.line_total)) : "—"}</td></tr>; })}</tbody></table>{detail.rows.length > rowLimit && <button type="button" className="secondary-btn" aria-label={`Mostra altre righe fattura, ${detail.rows.length - rowLimit} restanti`} onClick={() => setRowLimit((value) => value + 200)}>Mostra altre righe ({detail.rows.length - rowLimit} restanti)</button>}</div> : <p>Nessuna riga prodotto disponibile.</p>}
      </> : null}
    </article>
  );
}

function SupplierBreakdownLine({ label, list }: { label: string; list: any[] | undefined }) {
  if (!list?.length) return null;
  const shown = list.slice(0, 8);
  return (
    <p className="muted" style={{ margin: "0 0 12px", fontSize: 13 }}>
      {label}: {shown.map((entry: any) => `${entry.supplier} (${safeCount(entry.rows) ?? "?"})`).join(" · ")}
      {list.length > shown.length ? ` · +${list.length - shown.length} altri` : ""}
    </p>
  );
}

/** Preview shadow centrale/locale: pagina separata, numeri legacy invariati. */
function IdentityPreviewSection({ source, consumerMode, onOffset, onOpenDetail }: {
  source: any;
  consumerMode?: string | null;
  onOffset: (offset: number) => void;
  onOpenDetail: (id: string) => void;
}) {
  const total = safeCount(source?.identity_preview_total);
  const results = Array.isArray(source?.identity_preview_results)
    ? source.identity_preview_results : [];
  if (consumerMode !== "shadow" || total == null || (total === 0 && !results.length)) return null;
  const offset = safeCount(source.identity_preview_offset) ?? 0;
  const returned = safeCount(source.identity_preview_returned) ?? results.length;
  const nextOffset = safeCount(source.identity_preview_next_offset);
  const hasMore = source.identity_preview_has_more === true ||
    (nextOffset != null && offset + returned < total);
  const unsupported = source.identity_preview_offset_supported === false;
  return (
    <section className="panel list-panel" aria-label="Anteprima identità separata">
      <div className="panel-title">
        <h2>Anteprima identità (shadow, non applicata)</h2>
        <Status tone="warn">
          {returned} di {total} righe would-include · offset {offset}
          {source.identity_preview_supplier_count_would_include != null
            ? ` · ${safeCount(source.identity_preview_supplier_count_would_include) ?? "?"} fornitori would-include` : ""}
          {source.identity_preview_truncated ? " · anteprima paginata/troncata separatamente" : ""}
        </Status>
      </div>
      <p className="muted" role="status" style={{ margin: "0 0 12px", fontSize: 13 }}>
        Righe che sarebbero incluse se l’identità fosse attiva: risultati e totali legacy sopra restano invariati.
        {unsupported ? ` Offset anteprima richiesto ${safeCount(source.identity_preview_offset_requested) ?? "?"} non applicato dal backend/gateway: mostrata la pagina restituita (offset ${offset}).` : ""}
        {source.identity_preview_metadata_incoherent ? " Metadata anteprima incoerenti: breakdown ricalcolati sulla pagina restituita." : ""}
        {source.identity_preview_offset_beyond_pool ? " Offset anteprima oltre il pool preview." : ""}
      </p>
      <SupplierBreakdownLine label="Fornitori anteprima" list={source.identity_preview_suppliers} />
      <SupplierBreakdownLine label="Fornitori would-include in anteprima (non applicati)" list={source.identity_preview_suppliers_would_include} />
      {results.length ? (
        <div className="table-wrap">
          <table>
            <caption className="sr-only">Righe anteprima identità would-include, non applicate</caption>
            <thead><tr><th scope="col">Descrizione</th><th scope="col">Data</th><th scope="col">Fornitore</th><th scope="col">Fattura</th><th scope="col">Quantità</th><th scope="col">Prezzo</th><th scope="col">Totale</th><th scope="col">Dettaglio</th></tr></thead>
            <tbody>
              {results.map((r: any, i: number) => {
                const badge = identityBadgeText(r, consumerMode);
                return (
                  <tr key={`preview-${r.id || r.source_hash || i}-${i}`}>
                    <td data-label="Descrizione"><b>{r.original_description || r.description || "—"}</b>{badge && <small className="recognized-tag">{badge}</small>}</td>
                    <td data-label="Data">{shortDate(r.invoice_date || r.date)}</td>
                    <td data-label="Fornitore">{r.supplier_name || r.supplier}</td>
                    <td data-label="Fattura">{r.invoice_number || r.invoice}</td>
                    <td data-label="Quantità">{r.quantity}</td>
                    <td data-label="Prezzo">{euro(Number(r.unit_price))}</td>
                    <td data-label="Totale"><b>{euro(Number(r.line_total ?? r.row_total))}</b></td>
                    <td>{(r.source_hash || r.id) && <button type="button" className="secondary-btn" aria-label={`Anteprima fattura ${r.invoice_number || r.invoice || ""} da anteprima identità`} onClick={() => onOpenDetail(String(r.source_hash || r.id))}>Anteprima</button>}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : <Empty title="Nessuna riga anteprima in questa pagina" text="L’offset anteprima è oltre le righe restituite o il pool preview è vuoto." />}
      <div className="pagination" aria-label="Paginazione anteprima identità">
        <span>Anteprima offset {offset} · {returned} di {total}</span>
        <button type="button" disabled={offset === 0 || unsupported} onClick={() => onOffset(Math.max(0, offset - Math.max(1, returned || 1)))}>← Anteprima precedenti</button>
        <button type="button" disabled={!hasMore || nextOffset == null || unsupported} onClick={() => nextOffset != null && onOffset(nextOffset)}>Anteprima successive →</button>
      </div>
    </section>
  );
}


export function Invoices() {
  const requests = useLatestRequest();
  const detailRequests = useLatestRequest();
  const [items, setItems] = useState<any[]>(),
    [live, setLive] = useState<any>(),
    [remote, setRemote] = useState<any>(),
    [q, setQState] = useState(""),
    [page, setPage] = useState(0),
    [previewOffset, setPreviewOffset] = useState(0),
    [pageSize, setPageSize] = useState(50),
    [detail, setDetail] = useState<any>(),
    [detailLoading, setDetailLoading] = useState(false),
    [searching, setSearching] = useState(false),
    [invoiceRef, setInvoiceRef] = useState<InvoiceRefTarget>(),
    // Ordinamenti separati per tabella: ordinare una tabella non deve
    // riordinare (né dichiarare aria-sort su) le altre.
    [liveSort, setLiveSort] = useState<{key: SortKey; direction: SortDirection}>({key: "backend", direction: "desc"}),
    [remoteSort, setRemoteSort] = useState<{key: SortKey; direction: SortDirection}>({key: "backend", direction: "desc"}),
    [localSort, setLocalSort] = useState<{key: SortKey; direction: SortDirection}>({key: "backend", direction: "desc"});
  const setQ = (value: string) => {
    setPage(0);
    setPreviewOffset(0);
    setQState(value);
    setDetail(undefined);
  };
  const changePageSize = (value: number) => {
    setPage(0);
    setPreviewOffset(0);
    setPageSize(value);
    setDetail(undefined);
  };
  const detailOpenerRef = useRef<HTMLElement | null>(null);
  async function openDetail(sourceHash: string) {
    const active = document.activeElement as HTMLElement | null;
    if (active && active !== document.body) detailOpenerRef.current = active;
    const request = detailRequests.start();
    setDetailLoading(true);
    try {
      const result = await eyeApi<any>(`/central/invoices/${encodeURIComponent(sourceHash)}`, {signal:request.signal});
      if(request.current())setDetail(result);
    } catch {if(request.current())setDetail({error:"Dettaglio non disponibile"});}
    finally { if(request.current())setDetailLoading(false); }
  }
  const closeDetail = useCallback(() => {
    detailRequests.cancel(); setDetailLoading(false); setDetail(undefined);
    const opener = detailOpenerRef.current;
    if (opener?.isConnected) window.setTimeout(() => opener.focus(), 0);
  }, [detailRequests]);
  useEffect(() => {
    const request = requests.start();
    setSearching(true);
    const t = setTimeout(() => {
      const options = {signal: request.signal};
      const offset = page * pageSize;
      const local = q.trim()
        ? eyeApi<any>(`/search/live?q=${encodeURIComponent(q)}&limit=${pageSize}&offset=${offset}&identity_preview_offset=${previewOffset}`, options)
        : api<any[]>(`/invoices?skip=${offset}&limit=${pageSize}`, options);
      const central = eyeApi<any>(`/central/invoices?q=${encodeURIComponent(q)}&limit=${pageSize}&offset=${offset}&identity_preview_offset=${previewOffset}`, options);
      void Promise.allSettled([local, central]).then(([localResult, centralResult]) => {
        if (!request.current()) return;
        if (q.trim()) setLive(localResult.status === 'fulfilled' ? localResult.value : undefined);
        else {setLive(undefined); setItems(localResult.status === 'fulfilled' ? localResult.value : []);}
        setRemote(centralResult.status === 'fulfilled' ? centralResult.value : undefined);
        setSearching(false);
      });
    }, 180);
    return () => {clearTimeout(t); requests.cancel();};
  }, [q, page, pageSize, previewOffset, requests]);
  const searchTotal = Math.max(safeCount(live?.total) ?? 0, safeCount(remote?.total) ?? 0);
  const remoteTotal = safeCount(remote?.total) ?? 0;
  const centralHasRows = Boolean(
    remote?.items?.some((r: any) => r.original_description != null),
  );
  const makeToggleSort = (setter: typeof setLiveSort) => (key: SortKey) => setter((current) => current.key === key ? {key, direction: current.direction === "asc" ? "desc" : "asc"} : {key, direction: key === "data" ? "desc" : "asc"});
  const toggleLiveSort = makeToggleSort(setLiveSort);
  const toggleRemoteSort = makeToggleSort(setRemoteSort);
  const toggleLocalSort = makeToggleSort(setLocalSort);
  const sortedLocalItems = useMemo(() => [...(items || [])].sort((a, b) => compareValues(
    localSort.key === "fornitore" ? a.supplier?.ragione_sociale : a[localSort.key],
    localSort.key === "fornitore" ? b.supplier?.ragione_sociale : b[localSort.key],
    localSort.direction,
  )), [items, localSort]);
  const sortedRemoteItems = useMemo(() => remoteSort.key === "backend" ? [...(remote?.items || [])] : [...(remote?.items || [])].sort((a, b) => compareValues(
    remoteSort.key === "data" ? a.invoice_date : remoteSort.key === "fornitore" ? a.supplier_name : remoteSort.key === "totale" ? (a.total ?? a.line_total) : remoteSort.key === "imponibile" ? a.taxable : remoteSort.key === "iva" ? a.vat : remoteSort.key === "numero" ? a.invoice_number : remoteSort.key === "prezzo" ? a.unit_price : a.original_description,
    remoteSort.key === "data" ? b.invoice_date : remoteSort.key === "fornitore" ? b.supplier_name : remoteSort.key === "totale" ? (b.total ?? b.line_total) : remoteSort.key === "imponibile" ? b.taxable : remoteSort.key === "iva" ? b.vat : remoteSort.key === "numero" ? b.invoice_number : remoteSort.key === "prezzo" ? b.unit_price : b.original_description,
    remoteSort.direction,
  )), [remote?.items, remoteSort]);
  const sortedLiveItems = useMemo(() => liveSort.key === "backend" ? [...(live?.results || [])] : [...(live?.results || [])].sort((a, b) => compareValues(
    liveSort.key === "data" ? a.date : liveSort.key === "fornitore" ? a.supplier : liveSort.key === "totale" ? a.row_total : liveSort.key === "prezzo" ? a.unit_price : liveSort.key === "numero" ? a.invoice : a.description,
    liveSort.key === "data" ? b.date : liveSort.key === "fornitore" ? b.supplier : liveSort.key === "totale" ? b.row_total : liveSort.key === "prezzo" ? b.unit_price : liveSort.key === "numero" ? b.invoice : b.description,
    liveSort.direction,
  )), [live?.results, liveSort]);
  return (
    <>
      <InvoiceViewer target={invoiceRef} onClose={() => setInvoiceRef(undefined)} />
      <PageHeader
        title="Fatture"
        subtitle="Ricerca estesa a tutte le fatture dell’archivio — nessun tetto nascosto"
      >
        <div className="list-header-controls"><div className="list-header-main">
          <SearchBox
            value={q}
            onChange={setQ}
            placeholder="Cerca fattura, fornitore…"
            label="Cerca fattura, fornitore o prodotto"
          />
          <label className="page-size-control" style={{ height: 42, display: "flex", alignItems: "center", gap: 7, border: "1px solid #ccd5e0", background: "#fff", borderRadius: 8, padding: "0 10px", color: "var(--muted)", fontSize: 12, whiteSpace: "nowrap" }}>
            <span>Mostra per pagina</span>
            <select value={pageSize} onChange={(e) => changePageSize(Number(e.target.value))} style={{ border: 0, outline: 0, background: "transparent", color: "#1b2738", fontWeight: 600, cursor: "pointer" }}>
              <option value={50}>50</option>
              <option value={100}>100</option>
              <option value={150}>150</option>
            </select>
          </label>
          {(q.trim() ? searchTotal : remoteTotal) > pageSize && <div className="pagination header-pagination" aria-label="Paginazione fatture">
            <span>{page * pageSize + 1}–{Math.min((page + 1) * pageSize, q.trim() ? searchTotal : remoteTotal)} di {remote?.truncated ? "almeno " : ""}{q.trim() ? searchTotal : remoteTotal}{remote?.truncated ? " (perimetro centrale online con cap dichiarato)" : ""}</span>
            <button disabled={page === 0} onClick={() => setPage(page - 1)}>← Precedenti</button>
            <button disabled={(page + 1) * pageSize >= (q.trim() ? searchTotal : remoteTotal)} onClick={() => setPage(page + 1)}>Successivi →</button>
          </div>}
        </div>
        </div>
      </PageHeader>
      {searching && <p role="status" aria-live="polite" aria-busy="true"><Loading label="Ricerca fatture in corso…" /></p>}
      {q.trim() ? (
        <>
          {!supabaseOnline && <section className="panel list-panel">
            <div className="panel-title">
              <h2>
                <Search size={18} /> Ricerca locale (archivio completo, senza limite)
              </h2>
              {live?.summary && (
                <Status tone="ok">
                  {(live.total ?? live.summary.rows)} risultati in archivio
                  {live.identity?.mode === "on"
                    ? ` · totale affidabile ${euro(live.summary.row_total)} · tutte le righe ${euro(live.summary_all?.row_total)} · non verificate ${euro(live.summary_unverified?.row_total)}`
                    : live.identity?.mode === "shadow"
                      ? ` · totale legacy ${euro(live.summary.row_total)} · anteprima includerebbe ${euro(live.summary_would_include?.row_total)}`
                      : ` · totale legacy ${euro(live.summary.row_total)}`}
                  {live.identity?.mode === "on" && live.supplier_count_reliable != null
                    ? ` · ${live.supplier_count_reliable} fornitori affidabili${live.supplier_count_all != null ? ` su ${live.supplier_count_all} fornitori complessivi` : ""}`
                    : live.identity?.mode === "shadow" && live.supplier_count_would_include != null
                      ? ` · ${live.supplier_count_all ?? live.supplier_count ?? 0} fornitori legacy · anteprima includerebbe ${live.supplier_count_would_include} fornitori (non applicati)${live.preview_only_rows ? ` (${live.preview_only_rows} righe solo alias/codice, fuori dai risultati legacy)` : ""}`
                      : live.supplier_count != null ? ` · ${live.supplier_count} fornitori` : ""}
                </Status>
              )}
            </div>
            <p className="muted" role="status" aria-live="polite" style={{ margin: "0 0 12px", fontSize: 13 }}>
              Ordinamento: {searchOrderingLabel(live)}; cliccare una colonna ordina solo la pagina mostrata.
              {live?.identity?.mode && live.identity.mode !== "off" ? ` Ambito identità: ${live.identity.mode === "shadow" ? "risultati e totali legacy invariati; anteprima would-include separata, incluse righe trovabili solo da alias/codice" : "solo righe affidabili nei totali affidabili dichiarati"}. ${identityCandidateCapText(live)}` : ""}
              {identitySearchCountsText(live) ? ` Conteggi: ${identitySearchCountsText(live)}.` : ""}
            </p>
            <SupplierBreakdownLine label={live?.identity?.mode === "on" ? "Fornitori affidabili" : live?.identity?.mode === "shadow" ? "Fornitori (ambito legacy)" : "Fornitori"} list={live?.identity?.mode === "on" ? live.suppliers_reliable : live?.suppliers} />
            {live?.identity?.mode === "shadow" && <SupplierBreakdownLine label="Fornitori would-include in anteprima (non applicati)" list={live.suppliers_would_include} />}
            {!live ? (
              <Loading />
            ) : live.results?.length ? (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th scope="col" aria-sort={ariaSort(liveSort, "descrizione")}><SortHeader label="Descrizione" sort={liveSort} sortKey="descrizione" onSort={toggleLiveSort} /></th>
                      <th scope="col" aria-sort={ariaSort(liveSort, "data")}><SortHeader label="Data" sort={liveSort} sortKey="data" onSort={toggleLiveSort} /></th>
                      <th scope="col" aria-sort={ariaSort(liveSort, "fornitore")}><SortHeader label="Fornitore" sort={liveSort} sortKey="fornitore" onSort={toggleLiveSort} /></th>
                      <th scope="col" aria-sort={ariaSort(liveSort, "numero")}><SortHeader label="Fattura" sort={liveSort} sortKey="numero" onSort={toggleLiveSort} /></th>
                      <th scope="col">Quantità</th>
                      <th scope="col" aria-sort={ariaSort(liveSort, "prezzo")}><SortHeader label="Prezzo unit." sort={liveSort} sortKey="prezzo" onSort={toggleLiveSort} /></th>
                      <th scope="col" aria-sort={ariaSort(liveSort, "totale")}><SortHeader label="Totale riga" sort={liveSort} sortKey="totale" onSort={toggleLiveSort} /></th>
                      <th scope="col">Fattura</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sortedLiveItems.map((r: any) => { const badge = identityBadgeText(r, live?.identity?.mode); return (
                      <tr key={r.row_id}>
                        <td>
                          <b>{r.description}</b>
                          {badge && <small className="recognized-tag">{badge}</small>}
                        </td>
                        <td>{shortDate(r.date)}</td>
                        <td>{r.supplier}</td>
                        <td>{r.invoice}</td>
                        <td>
                          {r.quantity} {r.unit || ""}
                        </td>
                        <td>{euro(r.unit_price)}</td>
                        <td>
                          <b>{euro(r.row_total)}</b>
                        </td>
                        <td><OpenInvoiceButton id={r.invoice_id} highlight={q} onOpen={setInvoiceRef} label={r.invoice} context={[r.supplier ? `fornitore ${r.supplier}` : "", r.date ? `data ${r.date}` : "", r.description || ""].filter(Boolean).join(", ")} /></td>
                      </tr>
                    ); })}
                  </tbody>
                </table>
              </div>
            ) : (
              <Empty
                title="Nessun risultato locale"
                text="La ricerca interroga tutto l’indice fatture (FTS). Prova un altro nome prodotto o verifica import/cache."
              />
            )}
          </section>}
          <section className="panel list-panel">
            <div className="panel-title">
              <h2>Risultati cache / centrale</h2>
              {remote?.total != null ? (
                <Status tone="ok">
                  {supabaseOnline ? `${remote.fetched_count ?? remote.total} righe nel perimetro scaricato${remote.total_declared != null && remote.total_declared !== (remote.fetched_count ?? remote.total) ? ` · totale dichiarato ${remote.total_declared}` : ""}${remote.truncated ? ` (cap fetch ${remote.fetch_cap ?? remote.fetch_limit ?? 500}, altri possibili oltre il perimetro)` : ""}` : `${remote.truncated ? "almeno " : ""}${remote.total} risultati${remote.truncated ? ` (pagina centrale online max ${remote.limit ?? pageSize}, totale archivio non dichiarato)` : ""}`}
                  {remote.identity?.mode === "on" && remote.supplier_count_reliable != null
                    ? ` · ${remote.supplier_count_reliable} fornitori affidabili${supabaseOnline ? " nel perimetro scaricato" : ""}${remote.supplier_count_all != null ? ` su ${remote.supplier_count_all} fornitori complessivi` : ""}`
                    : remote.identity?.mode === "shadow" && remote.supplier_count_would_include != null
                      ? ` · ${remote.supplier_count_all ?? remote.supplier_count ?? 0} fornitori legacy${supabaseOnline ? " nel perimetro scaricato" : ""} · anteprima includerebbe ${remote.supplier_count_would_include} fornitori (non applicati)`
                      : remote.supplier_count != null ? ` · ${remote.supplier_count} fornitori${supabaseOnline ? " nel perimetro scaricato" : ""}` : ""}
                </Status>
              ) : remote?.count != null ? (
                <Status tone="ok">{remote.count} righe</Status>
              ) : null}
            </div>
            <p className="muted" role="status" style={{ margin: "0 0 12px", fontSize: 13 }}>
              Ambito centrale: {supabaseOnline ? "online, sola lettura; badge identità dal contratto centrale validato in UI, senza risposta locale" : remote?.source === "sqlite-cache" ? "cache locale del centrale (intera cache scaricata)" : "archivio centrale Supabase"}; ordinamento {searchOrderingLabel(remote)}; cliccare una colonna ordina solo la pagina mostrata. Usa «Anteprima» da tastiera per il dettaglio riga.
              {identitySearchCountsText(remote) ? ` Conteggi identità: ${identitySearchCountsText(remote)}.` : ""}{onlineSearchScopeText(remote) ? ` Scope conteggi/gateway: ${onlineSearchScopeText(remote)}.` : ""}
              {identityCandidateCapText(remote) ? ` ${identityCandidateCapText(remote)}` : ""}
            </p>
            <SupplierBreakdownLine label={remote?.identity?.mode === "on" ? "Fornitori affidabili (ambito centrale)" : remote?.identity?.mode === "shadow" ? "Fornitori legacy (ambito centrale)" : "Fornitori (ambito centrale)"} list={remote?.identity?.mode === "on" && remote.suppliers_reliable?.length ? remote.suppliers_reliable : remote?.suppliers} />
            {remote?.identity?.mode === "shadow" && <SupplierBreakdownLine label="Fornitori would-include in anteprima (non applicati)" list={remote.suppliers_would_include} />}
            {remote?.items?.length ? (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th scope="col" aria-sort={ariaSort(remoteSort, "descrizione")}><SortHeader label="Descrizione" sort={remoteSort} sortKey="descrizione" onSort={toggleRemoteSort} /></th>
                      <th scope="col" aria-sort={ariaSort(remoteSort, "data")}><SortHeader label="Data" sort={remoteSort} sortKey="data" onSort={toggleRemoteSort} /></th>
                      <th scope="col" aria-sort={ariaSort(remoteSort, "fornitore")}><SortHeader label="Fornitore" sort={remoteSort} sortKey="fornitore" onSort={toggleRemoteSort} /></th>
                      <th scope="col" aria-sort={ariaSort(remoteSort, "numero")}><SortHeader label="Fattura" sort={remoteSort} sortKey="numero" onSort={toggleRemoteSort} /></th>
                      <th scope="col">Quantità</th>
                      <th scope="col" aria-sort={ariaSort(remoteSort, "prezzo")}><SortHeader label="Prezzo" sort={remoteSort} sortKey="prezzo" onSort={toggleRemoteSort} /></th>
                      <th scope="col" aria-sort={ariaSort(remoteSort, "totale")}><SortHeader label="Totale" sort={remoteSort} sortKey="totale" onSort={toggleRemoteSort} /></th><th scope="col">Fattura</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sortedRemoteItems.map((r: any, i: number) => { const badge = identityBadgeText(r, remote?.identity?.mode || live?.identity?.mode); return (
                      <tr key={`${r.id}-${r.original_description}-${i}`} onClick={() => openDetail(r.source_hash || r.id)} style={{ cursor: "pointer" }}>
                        <td data-label="Descrizione">
                          <b>{r.original_description}</b>
                          {badge && <small className="recognized-tag">{badge}</small>}
                          <button type="button" className="secondary-btn" aria-label={`Anteprima fattura ${r.invoice_number || ""}, fornitore ${r.supplier_name || "non dichiarato"}, ${r.original_description || ""}${r.quantity != null ? `, quantità ${r.quantity}` : ""}${r.normalized_unit || r.original_unit ? ` ${r.normalized_unit || r.original_unit}` : ""}`} onClick={(event) => { event.stopPropagation(); openDetail(r.source_hash || r.id); }}>Anteprima</button>
                        </td>
                        <td data-label="Data">{shortDate(r.invoice_date)}</td>
                        <td data-label="Fornitore">{r.supplier_name}</td>
                        <td data-label="Fattura">{r.invoice_number}</td>
                        <td data-label="Quantità">{r.quantity}</td>
                        <td data-label="Prezzo">{euro(Number(r.unit_price))}</td>
                        <td data-label="Totale">
                          <b>{euro(Number(r.line_total))}</b>
                        </td><td><OpenInvoiceButton id={r.source_hash || r.id} highlight={q} onOpen={setInvoiceRef} label={r.invoice_number} context={[r.supplier_name ? `fornitore ${r.supplier_name}` : "", r.invoice_date ? `data ${r.invoice_date}` : "", r.original_description || ""].filter(Boolean).join(", ")} /></td>
                      </tr>
                    ); })}
                  </tbody>
                </table>
              </div>
            ) : (
              <Empty
                title="Archivio centrale non disponibile"
                text={
                  remote?.message ||
                  "Configura la sessione Supabase per visualizzare i dati remoti."
                }
              />
            )}
          </section>
          <IdentityPreviewSection source={(safeCount(remote?.identity_preview_total) ?? 0) > 0 ? remote : live} consumerMode={remote?.identity?.mode || live?.identity?.mode} onOffset={setPreviewOffset} onOpenDetail={openDetail} />
          <DetailPreview detail={detail} loading={detailLoading} onClose={closeDetail} consumerMode={remote?.identity?.mode || live?.identity?.mode} />
        </>
      ) : (
        <>
          {(!items || items.length > 0 || !remote?.items?.length) && <section className="panel list-panel">
            {!items ? (
              <Loading />
            ) : items.length ? (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      <th scope="col" aria-sort={ariaSort(localSort, "numero")}><SortHeader label="Numero" sort={localSort} sortKey="numero" onSort={toggleLocalSort} /></th>
                      <th scope="col" aria-sort={ariaSort(localSort, "data")}><SortHeader label="Data" sort={localSort} sortKey="data" onSort={toggleLocalSort} /></th>
                      <th scope="col" aria-sort={ariaSort(localSort, "fornitore")}><SortHeader label="Fornitore" sort={localSort} sortKey="fornitore" onSort={toggleLocalSort} /></th>
                      <th scope="col">Prodotti</th>
                      <th scope="col" aria-sort={ariaSort(localSort, "imponibile")}><SortHeader label="Imponibile" sort={localSort} sortKey="imponibile" onSort={toggleLocalSort} /></th>
                      <th scope="col" aria-sort={ariaSort(localSort, "iva")}><SortHeader label="IVA" sort={localSort} sortKey="iva" onSort={toggleLocalSort} /></th>
                      <th scope="col" aria-sort={ariaSort(localSort, "totale")}><SortHeader label="Totale" sort={localSort} sortKey="totale" onSort={toggleLocalSort} /></th>
                      <th scope="col">Stato</th>
                    </tr>
                  </thead>
                  <tbody>
                    {sortedLocalItems.map((i) => (
                      <tr key={i.id}>
                        <td>
                          <b>{i.numero}</b>
                        </td>
                        <td>{shortDate(i.data)}</td>
                        <td>{i.supplier.ragione_sociale}</td>
                        <td>{i.row_count}</td>
                        <td>{euro(i.imponibile)}</td>
                        <td>{euro(i.iva)}</td>
                        <td>
                          <b>{euro(i.totale)}</b>
                        </td>
                        <td>
                          <Status>{i.stato_importazione}</Status>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <Empty />
            )}
          </section>}
          <section className="panel list-panel">
            <div className="panel-title">
              <h2>{supabaseOnline ? "Ultime fatture" : "Archivio centrale Supabase"}</h2>
              {remote?.count != null && (
                <Status tone="ok">
                  {remote.total ?? remote.count} fatture totali · pagina {page + 1}
                </Status>
              )}
            </div>
            {remote?.items?.length ? (
              <div className="table-wrap">
                {centralHasRows ? (
                  <table>
                    <thead>
                      <tr>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "descrizione")}><SortHeader label="Descrizione" sort={remoteSort} sortKey="descrizione" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "data")}><SortHeader label="Data" sort={remoteSort} sortKey="data" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "fornitore")}><SortHeader label="Fornitore" sort={remoteSort} sortKey="fornitore" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "numero")}><SortHeader label="Fattura" sort={remoteSort} sortKey="numero" onSort={toggleRemoteSort} /></th>
                        <th scope="col">Quantità</th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "prezzo")}><SortHeader label="Prezzo" sort={remoteSort} sortKey="prezzo" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "totale")}><SortHeader label="Totale" sort={remoteSort} sortKey="totale" onSort={toggleRemoteSort} /></th><th scope="col">Fattura</th>
                      </tr>
                    </thead>
                    <tbody>
                      {sortedRemoteItems.map((r: any, i: number) => { const badge = identityBadgeText(r, remote?.identity?.mode || live?.identity?.mode); return (
                        <tr key={`${r.id}-${r.original_description}-${i}`} onClick={() => openDetail(r.source_hash || r.id)} style={{ cursor: "pointer" }}>
                          <td data-label="Descrizione">
                            <b>{r.original_description}</b>
                            {badge && <small className="recognized-tag">{badge}</small>}
                            <button type="button" className="secondary-btn" aria-label={`Anteprima fattura ${r.invoice_number || ""}, fornitore ${r.supplier_name || "non dichiarato"}, ${r.original_description || ""}${r.quantity != null ? `, quantità ${r.quantity}` : ""}${r.normalized_unit || r.original_unit ? ` ${r.normalized_unit || r.original_unit}` : ""}`} onClick={(event) => { event.stopPropagation(); openDetail(r.source_hash || r.id); }}>Anteprima</button>
                          </td>
                          <td data-label="Data">{shortDate(r.invoice_date)}</td>
                          <td data-label="Fornitore">{r.supplier_name}</td>
                          <td data-label="Fattura">{r.invoice_number}</td>
                          <td data-label="Quantità">{r.quantity}</td>
                          <td data-label="Prezzo">{euro(Number(r.unit_price))}</td>
                          <td data-label="Totale">
                            <b>{euro(Number(r.line_total))}</b>
                          </td><td><OpenInvoiceButton id={r.source_hash || r.id} highlight={q} onOpen={setInvoiceRef} label={r.invoice_number} context={[r.supplier_name ? `fornitore ${r.supplier_name}` : "", r.invoice_date ? `data ${r.invoice_date}` : "", r.original_description || ""].filter(Boolean).join(", ")} /></td>
                        </tr>
                      ); })}
                    </tbody>
                  </table>
                ) : (
                  <table>
                    <thead>
                      <tr>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "numero")}><SortHeader label="Numero" sort={remoteSort} sortKey="numero" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "data")}><SortHeader label="Data" sort={remoteSort} sortKey="data" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "fornitore")}><SortHeader label="Fornitore" sort={remoteSort} sortKey="fornitore" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "imponibile")}><SortHeader label="Imponibile" sort={remoteSort} sortKey="imponibile" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "iva")}><SortHeader label="IVA" sort={remoteSort} sortKey="iva" onSort={toggleRemoteSort} /></th>
                        <th scope="col" aria-sort={ariaSort(remoteSort, "totale")}><SortHeader label="Totale" sort={remoteSort} sortKey="totale" onSort={toggleRemoteSort} /></th>
                      </tr>
                    </thead>
                    <tbody>
                        {sortedRemoteItems.map((r: any) => (
                        <tr key={r.id} onClick={() => openDetail(r.source_hash || r.id)} style={{ cursor: "pointer" }}>
                          <td data-label="Fattura n.">
                            <b>{r.invoice_number}</b>{" "}
                            <button type="button" className="secondary-btn" aria-label={`Anteprima fattura ${r.invoice_number || ""}`} onClick={(event) => { event.stopPropagation(); openDetail(r.source_hash || r.id); }}>Anteprima</button>
                          </td>
                          <td data-label="Data">{shortDate(r.invoice_date)}</td>
                          <td data-label="Fornitore">{r.supplier_name}</td>
                          <td data-label="Imponibile">{euro(Number(r.taxable))}</td>
                          <td data-label="IVA">{euro(Number(r.vat))}</td>
                          <td data-label="Totale">
                            <b>{euro(Number(r.total))}</b>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
                <DetailPreview detail={detail} loading={detailLoading} onClose={closeDetail} consumerMode={remote?.identity?.mode || live?.identity?.mode} />
              </div>
            ) : (
              <Empty
                title="Archivio centrale non disponibile"
                text={
                  remote?.message ||
                  "Configura la sessione Supabase per visualizzare i dati remoti."
                }
              />
            )}
          </section>
        </>
      )}
    </>
  );
}
