import { Fragment, useEffect, useMemo, useRef, useState } from "react";
import { Download, ChevronRight, Bell, Search } from "lucide-react";
import { api, eyeApi, euro, shortDate } from "../../lib/api";
import { InvoiceViewer, OpenInvoiceButton, type InvoiceRefTarget } from "../../components/InvoiceRef";
import { ProductEconomicCardSection } from "../../components/ProductEconomicCard";
import {
  Empty,
  Loading,
  PageHeader,
  SearchBox,
  Status,
} from "../../components/UI";
import { Page } from "../../components/Shell";
import {useLatestRequest} from "../../hooks/useLatestRequest";
import { supabaseOnline } from "../../lib/supabaseDataService";
import { HistoricalReportPage } from "../HistoricalReport";

import {aliasDetailText, canonicalNameAmbiguous, catalogRowKey, configSaveBlockedReason, excludedSummaryText, groupProductHistoryByUnit, historyUnitOf, normalizeUnitLabel, identityModeLabel, identityReliabilityLabel, identityStateLabelFor, identitySummaryText, identitySupplierCodesText, identityTone, isIdentityVisible, mergeSavedProductConfig, mergeSavedProductTracking, productDetailUrl, productIdentityPayload, productUnitOf, selectProductDetail, stableConfigFor, stableTrackingFor, catalogPageMetaText, configCandidateLabel, exclusionReasonLabel, selectUnitStats, productCheckboxLabel, productDetailLabel, identityDetailText, proposedKeyText, registerEscapeHandler, restoreFocus, historyDetailMetaText, identityUuidText, identityCanonicalText, validatedCanonicalNames, safeCount} from "../../lib/productIdentity";
import {SortHeader, ariaSort, compareValues, sortIndicator, type SortDirection, type SortKey} from "./TableSort";
export function Products({go}:{go?:(page:Page)=>void}={}) {
  const [items, setItems] = useState<any[]>(),
    [configs, setConfigs] = useState<Record<string, any>>({}),
    [tracking, setTracking] = useState<Record<string, any>>({}),
    [q, setQ] = useState(""),
    [pageSize, setPageSize] = useState(50),
    [page, setPage] = useState(0),
    [sort, setSort] = useState<{key: SortKey; direction: SortDirection}>({key: "nome_canonico", direction: "asc"}),
    [detail, setDetail] = useState<any>(),
    [invoiceRef, setInvoiceRef] = useState<InvoiceRefTarget>(),
    [configuredName, setConfiguredName] = useState(""),
    [manufacturer, setManufacturer] = useState(""),
    [piecesPerPack, setPiecesPerPack] = useState(""),
    [configSaved, setConfigSaved] = useState(false),
    [tracked, setTracked] = useState(false),
    [actionMessage, setActionMessage] = useState(""),
    [catalogMeta, setCatalogMeta] = useState<any>(),
    [historyLimits, setHistoryLimits] = useState<Record<string, number>>({}),
    [aliasLimit, setAliasLimit] = useState(50);
  const detailHeadingRef = useRef<HTMLHeadingElement>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  const productsRequest = useLatestRequest();
  const [selected, setSelected] = useState<Record<string, string[]>>({}),
    [reloadTick, setReloadTick] = useState(0);
  const selectedKeys = Object.keys(selected);
  const productsIdentityMode = items?.find((item) => item.identity?.mode)?.identity?.mode;
  async function mergeSelected() {
    if (supabaseOnline) { setActionMessage("Unione prodotti non disponibile nella versione online: usa l’app locale."); return; }
    try {
      const names = selectedKeys.flatMap((k) => selected[k]);
      await eyeApi("/product-groups", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ names }) });
      setSelected({});
      setActionMessage("");
      setReloadTick((t) => t + 1);
    } catch (e: any) { setActionMessage(e?.message || "Unione prodotti non riuscita"); }
  }
  async function splitItem(p: any) {
    if (supabaseOnline) { setActionMessage("Separazione prodotti non disponibile nella versione online: usa l’app locale."); return; }
    try {
      for (const n of validatedCanonicalNames(p.canonical_names) || []) await eyeApi(`/product-groups?name=${encodeURIComponent(n)}`, { method: "DELETE" });
      setActionMessage("");
      setReloadTick((t) => t + 1);
    } catch (e: any) { setActionMessage(e?.message || "Separazione prodotti non riuscita"); }
  }
  useEffect(() => {
    if (supabaseOnline) { setConfigs({}); setTracking({}); return; }
    api<Record<string, any>>("/product-config").then(setConfigs).catch(() => setConfigs({}));
    api<Record<string, any>>("/product-tracking").then(setTracking).catch(() => setTracking({}));
  }, []);
  useEffect(() => {
    setPage(0);
    // Attesa breve mentre si digita: una richiesta per parola, non una per lettera.
    const timer = window.setTimeout(() => {
      const request = productsRequest.start();
      setItems(undefined);
      api<any>(`/products?q=${encodeURIComponent(q)}&limit=200&meta=1`, {signal:request.signal}).then((result) => {
        if (!request.current()) return;
        if (Array.isArray(result)) { setItems(result); setCatalogMeta(undefined); }
        else { setItems(result.items || []); setCatalogMeta(result); }
      }).catch(() => {
        if (request.current()) { setItems([]); setCatalogMeta(undefined); }
      });
    }, q.trim() ? 250 : 0);
    return () => { window.clearTimeout(timer); productsRequest.cancel(); };
  }, [q, reloadTick, productsRequest]);
  const totalItems = items?.length || 0;
  const toggleSort = (key: SortKey) => setSort((current) => current.key === key ? {key, direction: current.direction === "asc" ? "desc" : "asc"} : {key, direction: "asc"});
  const sortedItems = useMemo(() => [...(items || [])].sort((a, b) => compareValues(a[sort.key], b[sort.key], sort.direction)), [items, sort]);
  const visibleItems = sortedItems.slice(page * pageSize, (page + 1) * pageSize);
  useEffect(() => {
    if (detail && !detail.error) detailHeadingRef.current?.focus();
  }, [detail]);
  useEffect(() => {
    if (!detail) return;
    return registerEscapeHandler(() => {
      setDetail(undefined);
      window.setTimeout(() => restoreFocus(openerRef.current), 0);
    });
  }, [detail]);
  async function openDetail(name: string, _aliases: string[] = [name], item?: any) {
    openerRef.current = document.activeElement as HTMLElement | null;
    setHistoryLimits({}); setAliasLimit(50);
    try {
      const requestedUuid = item?.product_uuid || item?.uuid || item?.identity?.product_uuid || item?.identity?.candidate_product_uuid;
      const selectedUnit = productUnitOf(item);
      // Un solo dettaglio per UUID/unità: mai sommare alias, omonimi o unità.
      const response = await eyeApi<any>(productDetailUrl(name, requestedUuid));
      const candidates = Array.isArray(response)
        ? response
        : Array.isArray(response?.details)
          ? response.details
          : Array.isArray(response?.products) && response.products.some((entry: any) => entry?.product || entry?.history)
            ? response.products
            : Array.isArray(response?.variants)
              ? response.variants
              : [response];
      let selected = selectProductDetail(candidates, { productUuid: requestedUuid, unit: selectedUnit });
      if (!selected && candidates.length === 1) {
        const only = candidates[0];
        const onlyUuid = only?.product_uuid || only?.uuid || only?.identity?.product_uuid || only?.product?.product_uuid || only?.product?.uuid;
        // Il backend ha già filtrato per product_uuid: accetta il singolo
        // dettaglio solo se non dichiara un UUID diverso.
        if (!requestedUuid || !onlyUuid || onlyUuid === requestedUuid) selected = only;
      }
      if (!selected) throw new Error("Dettaglio prodotto ambiguo o non disponibile per UUID/unità");
      const product = selected.product || selected;
      if (!product) throw new Error("Dettaglio prodotto non disponibile");
      const identity = selected.identity || item?.identity;
      const productId = item?.product_id || item?.identity?.product_id || selected.product_id || product.product_id;
      const productUuid = requestedUuid || selected.product_uuid || selected.uuid || identity?.product_uuid || product.product_uuid || product.uuid;
      const allHistory = selected.history || [];
      const mode = identity?.mode || item?.identity?.mode;
      const reliableHistory = Array.isArray(selected.history_reliable)
        ? selected.history_reliable
        : allHistory.filter((row: any) => row?.identity?.reliable && (row?.analysis_status || "product") === "product");
      const baseHistory = mode === "on" ? reliableHistory : allHistory;
      const history = selectedUnit ? baseHistory.filter((row: any) => normalizeUnitLabel(historyUnitOf(row)) === normalizeUnitLabel(selectedUnit)) : baseHistory;
      const historyGroups = groupProductHistoryByUnit(history);
      const aliases = selected.aliases || identity?.aliases || item?.aliases || [];
      setDetail({
        ...selected,
        product: { ...product, canonical_name: product.canonical_name || name },
        history,
        historyGroups,
        excludedHistoryRows: Math.max(0, allHistory.length - history.length),
        historyExcludedIdentity: selected.history_excluded_count ?? (Array.isArray(selected.history_excluded) ? selected.history_excluded.length : Math.max(0, allHistory.length - baseHistory.length)),
        historyExcludedPreview: selected.history_excluded_preview_count ?? (Array.isArray(selected.history_excluded_preview) ? selected.history_excluded_preview.length : 0),
        historyExcludedReasons: selected.history_excluded_reasons || {},
        historyExcludedArePreview: Boolean(selected.history_excluded_are_preview),
        unitExcludedRows: Math.max(0, baseHistory.length - history.length),
        history_total: selected.history_total,
        history_returned: selected.history_returned,
        history_limit: selected.history_limit,
        history_offset: selected.history_offset,
        history_next_offset: selected.history_next_offset,
        history_has_more: selected.history_has_more,
        history_has_more_unknown: selected.history_has_more_unknown,
        history_truncated: selected.history_truncated,
        aliases_total: selected.aliases_total ?? identity?.aliases_total,
        aliases_limit: selected.aliases_limit ?? identity?.aliases_limit,
        aliases_next_offset: selected.aliases_next_offset ?? identity?.aliases_next_offset,
        aliases_truncated: selected.aliases_truncated ?? identity?.aliases_truncated,
        stats: selected.stats,
        stats_preview: selected.stats_preview,
        mode,
        product_status: selected.product_status || item?.product_status || item?.status || product.status,
        status: item?.status || product.status,
        archived: item?.archived || product.archived,
        canonical_name_ambiguous: selected.canonical_name_ambiguous || item?.canonical_name_ambiguous || identity?.canonical_name_ambiguous,
        selectedUnit,
        sourceName: name,
        identity,
        aliases,
        productId,
        productUuid,
      });
      const configUuid = item?.product_uuid || item?.uuid || item?.identity?.product_uuid || product.product_uuid || product.uuid;
      const configItem = { ...item, product_id: productId, product_uuid: configUuid, nome_canonico: name, identity };
      const config = stableConfigFor(configs, configItem, identity?.mode);
      setConfiguredName(config?.configured_name || name);
      setManufacturer(config?.manufacturer || product.brand || product.marca || "");
      setPiecesPerPack(config?.pieces_per_pack ? String(config.pieces_per_pack) : "");
      setTracked(stableTrackingFor(tracking, configItem, identity?.mode));
      setConfigSaved(false);
    } catch {
      setDetail({ error: "Dettaglio prodotto non disponibile" });
    }
  }
  async function saveProductConfig() {
    if (!detail?.sourceName || !configuredName.trim()) return;
    const blocked = configSaveBlockedReason(detail, items, detail.identity?.mode);
    if (blocked) { setActionMessage(blocked); return; }
    if (supabaseOnline) { setActionMessage("Configurazione prodotto non modificabile nella versione online: usa l’app locale."); return; }
    try {
      const identityPayload = productIdentityPayload(detail);
      const saved = await api<any>("/product-config", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source_name: detail.sourceName, ...identityPayload, configured_name: configuredName.trim(), manufacturer: manufacturer.trim(), pieces_per_pack: Number(piecesPerPack.replace(",", ".")) || null }) });
      setConfigs(current => mergeSavedProductConfig(current, detail.sourceName, saved, { nameAmbiguous: detail.canonical_name_ambiguous || canonicalNameAmbiguous(items, detail.sourceName), mode: detail.identity?.mode }));
      setConfigSaved(true);
      setActionMessage("");
    } catch (e: any) { setConfigSaved(false); setActionMessage(e?.message || "Configurazione prodotto non salvata"); }
  }
  async function saveTracking(enabled: boolean) {
    if (!detail?.sourceName) return;
    const blocked = configSaveBlockedReason(detail, items, detail.identity?.mode);
    if (blocked) { setActionMessage(blocked); return; }
    if (supabaseOnline) { setActionMessage("Monitoraggio prodotto non modificabile nella versione online: usa l’app locale."); return; }
    try {
      const identityPayload = productIdentityPayload(detail);
      const saved: any = await api("/product-tracking", { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ source_name: detail.sourceName, ...identityPayload, enabled }) });
      setTracked(enabled);
      setTracking(current => mergeSavedProductTracking(current, detail.sourceName, saved, enabled, { nameAmbiguous: detail.canonical_name_ambiguous || canonicalNameAmbiguous(items, detail.sourceName), mode: detail.identity?.mode }));
      setActionMessage("");
    } catch (e: any) { setActionMessage(e?.message || "Monitoraggio prodotto non salvato"); }
  }
  const configBlocked = detail && !detail.error ? configSaveBlockedReason(detail, items, detail.identity?.mode) : "";
  return (
    <>
      <InvoiceViewer target={invoiceRef} onClose={() => setInvoiceRef(undefined)} />
      <PageHeader
        title="Prodotti"
        subtitle="Prodotti canonici, prezzi e storico"
      >
        <div className="list-header-controls"><div className="list-header-main">
          <SearchBox value={q} onChange={setQ} placeholder="Nome, marca o codice…" />{go&&productsIdentityMode!=="off"&&<button className="secondary-btn" disabled={supabaseOnline} title={supabaseOnline?"Disponibile solo nell’app locale":""} onClick={()=>go("product-review")}>Da verificare{supabaseOnline?" (solo locale)":""}</button>}
          <label className="page-size-control"><span>Mostra</span><select value={pageSize} onChange={(event) => { setPageSize(Number(event.target.value)); setPage(0); }}><option value={50}>50</option><option value={100}>100</option><option value={150}>150</option></select></label>
        </div><div className="pagination header-pagination" aria-label="Paginazione prodotti"><span>{catalogMeta ? catalogPageMetaText(catalogMeta, visibleItems.length, page + 1, pageSize, { loaded: totalItems }) : totalItems ? `${page * pageSize + 1}–${Math.min((page + 1) * pageSize, totalItems)} di ${totalItems}` : "Nessun prodotto"}{catalogMeta && ((safeCount(catalogMeta.pool_total ?? catalogMeta.total) ?? 0) > totalItems || catalogMeta.fetch_truncated || catalogMeta.alias_candidates_truncated || catalogMeta.has_more_unknown || catalogMeta.pagination_capped || catalogMeta.metadata_incoherent) ? " · paginazione solo sulle voci caricate, restringi la ricerca per le altre" : ""}</span><button disabled={page === 0} onClick={() => setPage((value) => value - 1)}>← Precedenti</button><button disabled={(page + 1) * pageSize >= totalItems} onClick={() => setPage((value) => value + 1)}>Successivi →</button></div></div>
      </PageHeader>
      <section className="panel list-panel">
        {actionMessage && <div role="status" style={{ padding: "8px 12px" }}>{actionMessage}</div>}
        {selectedKeys.length >= 2 && (
          <div className="screen-only" style={{ padding: "8px 12px" }}>
            <button type="button" disabled={supabaseOnline} title={supabaseOnline ? "Disponibile solo nell’app locale" : undefined} onClick={mergeSelected}>Unisci {selectedKeys.length} selezionati in un solo prodotto</button>{" "}
            <button type="button" onClick={() => setSelected({})}>Annulla</button>
          </div>
        )}
        {!items ? (
          <Loading />
        ) : items.length ? (
          <div className="table-wrap">
            <table>
              <thead>
                    <tr>
                      <th scope="col" title="Seleziona più voci per unirle"></th>
                      <th scope="col" aria-sort={ariaSort(sort, "nome_canonico")}><SortHeader label="Nome canonico" sort={sort} sortKey="nome_canonico" onSort={toggleSort} /></th>
                  <th scope="col">Categoria</th>
                  <th scope="col">Marca</th>
                      <th scope="col" aria-sort={ariaSort(sort, "purchases")}><SortHeader label="Acquisti" sort={sort} sortKey="purchases" onSort={toggleSort} /></th>
                      <th scope="col" aria-sort={ariaSort(sort, "min_price")}><SortHeader label="Minimo" sort={sort} sortKey="min_price" onSort={toggleSort} /></th>
                      <th scope="col" aria-sort={ariaSort(sort, "avg_price")}><SortHeader label="Media" sort={sort} sortKey="avg_price" onSort={toggleSort} /></th>
                      <th scope="col" aria-sort={ariaSort(sort, "max_price")}><SortHeader label="Massimo" sort={sort} sortKey="max_price" onSort={toggleSort} /></th>
                </tr>
              </thead>
              <tbody>
                {visibleItems.map((p) => { const config = stableConfigFor(configs, p, p.identity?.mode); const identity = p.identity; const configured = config?.configured_name; const rowKey = catalogRowKey(p); return (
                  <tr key={rowKey} onClick={() => openDetail(p.nome_canonico, validatedCanonicalNames(p.canonical_names) || [p.nome_canonico], p)} style={{ cursor: "pointer" }}>
                    <td onClick={(e) => e.stopPropagation()}>
                      <input type="checkbox" disabled={supabaseOnline} title={supabaseOnline ? "Unione disponibile solo nell’app locale" : undefined} aria-label={productCheckboxLabel(p)} checked={rowKey in selected} onChange={(e) => setSelected((cur) => { const next = { ...cur }; if (e.target.checked) next[rowKey] = validatedCanonicalNames(p.canonical_names) || [p.nome_canonico]; else delete next[rowKey]; return next; })} />
                    </td>
                    <td>
                      <button type="button" className="link-button" aria-label={productDetailLabel(p, configured || p.nome_canonico)} onClick={(e) => { e.stopPropagation(); void openDetail(p.nome_canonico, validatedCanonicalNames(p.canonical_names) || [p.nome_canonico], p); }}><b>{configured || p.nome_canonico}</b></button>
                      {configured && configured !== p.nome_canonico && <small className="recognized-tag">canonico: {p.nome_canonico}</small>}
                      {isIdentityVisible(identity) && <small className="recognized-tag">{identityDetailText(identity)} · {identityModeLabel(identity.mode)}{identity.alias_count != null ? ` · ${identity.alias_count} alias (${identity.confirmed_alias_count || 0} confermati)` : ""}{identitySupplierCodesText(identity) ? ` · ${identitySupplierCodesText(identity)}` : ""}{proposedKeyText(p) && !identityDetailText(identity).includes(proposedKeyText(p)) ? ` · ${proposedKeyText(p)}` : ""}</small>}
                      {isIdentityVisible(identity) && identity?.reliability && <small className="recognized-tag">{identitySummaryText(identity)}</small>}
                      {p.user_group && <small className="recognized-tag" onClick={(e) => e.stopPropagation()}> {validatedCanonicalNames(p.canonical_names) == null ? "nomi uniti dichiarati incoerenti" : `${(validatedCanonicalNames(p.canonical_names) || []).length} nomi uniti`} <button type="button" disabled={supabaseOnline || validatedCanonicalNames(p.canonical_names) == null} title={supabaseOnline ? "Disponibile solo nell’app locale" : undefined} onClick={() => splitItem(p)}>separa</button></small>}
                    </td>
                    <td data-label="Categoria">{p.categoria || "—"}</td>
                    <td data-label="Marca">{config?.manufacturer || p.marca || p.recognition?.brand || "—"}{p.recognition?.category && <small className="recognized-tag" title="Riconosciuto da Open Food Facts">{[p.recognition.category, p.recognition.subcategory].filter(Boolean).join(" › ")}</small>}</td>
                    <td data-label="Acquisti">{p.purchases}{p.purchases_by_unit && Object.entries(p.purchases_by_unit).filter(([unit]) => unit !== p.price_unit).length ? <small className="recognized-tag">altre unità: {Object.entries(p.purchases_by_unit).filter(([unit]) => unit !== p.price_unit).map(([unit, count]: any) => `${unit} ${count}`).join(" · ")}</small> : null}</td>
                    <td data-label="Minimo">{p.min_price ? euro(p.min_price) + (p.price_unit ? ` / ${p.price_unit}` : "") : "—"}</td>
                    <td data-label="Media">{p.avg_price ? euro(p.avg_price) + (p.price_unit ? ` / ${p.price_unit}` : "") : "—"}</td>
                    <td data-label="Massimo">{p.max_price ? euro(p.max_price) + (p.price_unit ? ` / ${p.price_unit}` : "") : "—"}</td>
                  </tr>
                ); })}
              </tbody>
            </table>
          </div>
        ) : (
          <Empty
            title="Nessun prodotto canonico"
            text="I prodotti possono essere creati e collegati alle righe fattura."
          />
        )}
      </section>
      {detail && (
        <article className="panel detail-panel detail-preview-panel" role="region" aria-labelledby="product-detail-heading">
          {detail.error ? <div role="alert"><Empty title="Dettaglio prodotto non disponibile" text={detail.error} /></div> : <>
            <div className="panel-title"><h2 id="product-detail-heading" ref={detailHeadingRef} tabIndex={-1}>Anteprima · {detail.product?.canonical_name || "Dettaglio prodotto"}{detail.selectedUnit ? ` · ${detail.selectedUnit}` : ""}</h2><button className="secondary-btn preview-close" aria-label={`Chiudi dettaglio ${detail.product?.canonical_name || "prodotto"}${detail.selectedUnit ? `, unità ${detail.selectedUnit}` : ""}${identityUuidText(detail, detail.identity) ? `, ${identityUuidText(detail, detail.identity)}` : ""}`} title="Chiudi anteprima" onClick={() => { setDetail(undefined); window.setTimeout(() => restoreFocus(openerRef.current), 0); }}>×</button></div>
            {isIdentityVisible(detail.identity) && <div className="product-config" role="status" aria-live="polite"><h3>Identità prodotto</h3><p><Status tone={identityTone(detail.identity)}>{identityStateLabelFor(detail.identity)}</Status> {identitySummaryText(detail.identity)}{identityUuidText(detail, detail.identity) ? ` · ${identityUuidText(detail, detail.identity)}` : ""}{identityCanonicalText(detail, detail.identity) && detail.identity?.candidate_canonical_name ? ` · ${identityCanonicalText(detail, detail.identity)}` : ""}{detail.selectedUnit ? ` · unità ${detail.selectedUnit}` : ""}</p>{excludedSummaryText(detail.identity) && <p><small>{excludedSummaryText(detail.identity)}</small></p>}{identitySupplierCodesText(detail.identity) && <p><small>{identitySupplierCodesText(detail.identity)}</small></p>}{detail.aliases?.length ? <><ul>{detail.aliases.slice(0, aliasLimit).map((alias: any, index: number) => <li key={alias.alias_uuid || `${alias.description}-${alias.scope}-${alias.supplier_name || ""}-${index}`}>{aliasDetailText(alias)}</li>)}</ul>{detail.aliases.length > aliasLimit && <button type="button" className="secondary-btn" aria-label={`Mostra altri alias, ${detail.aliases.length - aliasLimit} restanti`} onClick={() => setAliasLimit((value) => value + 50)}>Mostra altri alias ({detail.aliases.length - aliasLimit} restanti)</button>}</> : <p><small>Nessun alias locale dichiarato; fallback per nome canonico non verificato.</small></p>}</div>}
            {historyDetailMetaText(detail) && <p role="status"><small>{historyDetailMetaText(detail)} · rendering storico a blocchi da 200 righe per unità; righe oltre il limite backend dichiarate sopra se non raggiungibili.</small></p>}
            <div className="product-config"><h3>Configurazione prodotto</h3>{configCandidateLabel(detail) && <p role="status"><small>{configCandidateLabel(detail)} · non affidabile finché non confermato</small></p>}{supabaseOnline && <p role="status"><small>Versione online in sola lettura: configurazione e monitoraggio si modificano nell’app locale.</small></p>}<div className="product-config-grid"><label>Nome visualizzato<input aria-label={`Nome visualizzato per ${detail.sourceName}`} aria-describedby={configBlocked ? "product-config-blocked" : undefined} disabled={supabaseOnline || Boolean(configBlocked)} value={configuredName} onChange={e => setConfiguredName(e.target.value)} /></label><label>Produttore<input aria-label={`Produttore per ${detail.sourceName}`} aria-describedby={configBlocked ? "product-config-blocked" : undefined} disabled={supabaseOnline || Boolean(configBlocked)} value={manufacturer} onChange={e => setManufacturer(e.target.value)} placeholder="Produttore / marca" /></label><label>Pezzi per confezione<input aria-label={`Pezzi per confezione per ${detail.sourceName}`} aria-describedby={configBlocked ? "product-config-blocked" : undefined} disabled={supabaseOnline || Boolean(configBlocked)} inputMode="decimal" value={piecesPerPack} onChange={e => setPiecesPerPack(e.target.value)} placeholder="es. 6 (per cartone)" title="Quanti pezzi contiene ogni unità acquistata: il report calcola il prezzo al pezzo" /></label></div>{configBlocked && <p id="product-config-blocked" role="status"><small>{configBlocked}</small></p>}<button className="primary-btn" aria-label={`Salva configurazione per ${detail.sourceName}`} onClick={saveProductConfig} disabled={supabaseOnline || !configuredName.trim() || Boolean(configBlocked)}>Salva configurazione</button>{configSaved && <span className="success" role="status">Configurazione salvata</span>}<label className="product-track-toggle"><input type="checkbox" aria-label={`Monitora ${detail.sourceName}`} aria-describedby={configBlocked ? "product-config-blocked" : undefined} disabled={supabaseOnline || Boolean(configBlocked)} checked={tracked} onChange={e => saveTracking(e.target.checked)} /> Monitora questo prodotto e segnala variazioni di prezzo</label></div>
            <ProductEconomicCardSection productId={detail.productId ?? detail.product?.product_id ?? detail.product?.id ?? null} />
            {(() => { const unitStats = selectUnitStats(detail, detail.selectedUnit, detail.historyGroups); return <p role="status"><b>Unità selezionata {unitStats.unit || "—"}:</b> {unitStats.purchases} acquisti ({unitStats.pricedPurchases} con prezzo) · <b>Prezzo medio:</b> {unitStats.avgPrice != null ? `${euro(Number(unitStats.avgPrice))} / ${unitStats.unit}` : "—"}{unitStats.dominantUnit ? unitStats.dominantUnitTied ? ` · unità a pari acquisti: ${unitStats.tiedUnits.join(", ")} (dominante dichiarata/scelta deterministica ${unitStats.dominantUnit})` : unitStats.dominantUnitDeclaredMismatch ? ` · unità dominante dichiarata ${unitStats.dominantUnit} (non la più acquistata: verificare)` : ` · unità dominante ${unitStats.dominantUnit}` : ""}{unitStats.otherUnits.length ? ` · altre unità: ${unitStats.otherUnits.map((entry) => `${entry.unit} ${entry.purchases}`).join(" · ")}` : ""}{detail.identity?.mode === "on" ? " · solo storico affidabile" : detail.identity?.mode === "shadow" ? " · anteprima shadow, storico legacy invariato" : ""}</p>; })()}
            {detail.identity?.mode === "on" && detail.historyExcludedIdentity ? <p role="status"><small>{detail.historyExcludedIdentity} righe escluse per identità{Object.keys(detail.historyExcludedReasons || {}).length ? `: ${Object.entries(detail.historyExcludedReasons).map(([reason, count]: any) => `${exclusionReasonLabel(reason)} ${count}`).join(" · ")}` : ""}.</small></p> : null}
            {detail.identity?.mode === "shadow" && detail.historyExcludedPreview ? <p role="status"><small>Anteprima shadow: {detail.historyExcludedPreview} righe sarebbero escluse se l’identità fosse attiva{Object.keys(detail.historyExcludedReasons || {}).length ? `: ${Object.entries(detail.historyExcludedReasons).map(([reason, count]: any) => `${exclusionReasonLabel(reason)} ${count}`).join(" · ")}` : ""}; storico legacy invariato.</small></p> : null}
            {detail.unitExcludedRows ? <p role="status"><small>{detail.unitExcludedRows} righe di altre unità non mostrate in questo dettaglio{detail.selectedUnit ? ` ${detail.selectedUnit}` : ""}.</small></p> : null}
            {detail.historyGroups?.length ? detail.historyGroups.map((group: any) => {
              const showIdentity = isIdentityVisible(detail.identity) || group.rows.some((h: any) => isIdentityVisible(h.identity));
              const historyLimit = historyLimits[group.unit] || 200;
              const normalized = group.rows.map((h: any) => Number(h.normalized_price)).filter((value: number) => Number.isFinite(value) && value > 0);
              const average = normalized.length ? normalized.reduce((sum: number, value: number) => sum + value, 0) / normalized.length : null;
              return <section key={group.unit} aria-label={`Storico unità ${group.unit}`}>
                <h3>Unità {group.unit} · {group.rows.length} acquisti{average != null ? ` · media normalizzata ${euro(average)} / ${group.unit}` : ""}</h3>
                <div className="table-wrap"><table aria-label={`Storico acquisti ${detail.product?.canonical_name || ""} unità ${group.unit}`}><caption>Storico acquisti unità {group.unit}</caption><thead><tr><th scope="col">Data</th><th scope="col">Fattura</th><th scope="col">Fornitore</th><th scope="col">Quantità</th><th scope="col">Prezzo unit.</th><th scope="col">Prezzo normalizzato</th><th scope="col">Totale</th><th scope="col">Codice</th>{showIdentity && <th scope="col">Identità</th>}<th scope="col">Fattura</th></tr></thead><tbody>{group.rows.slice(0, historyLimit).map((h: any, i: number) => { const rowIdentity = h.identity ? { ...h.identity, mode: h.identity.mode || detail.identity?.mode } : null; return <tr key={`${h.source_hash || h.invoice_number || i}-${group.unit}-${i}`}><td>{shortDate(h.invoice_date)}</td><td>{h.invoice_number}</td><td>{h.supplier_name}</td><td>{h.quantity ?? "—"} {h.original_unit || h.normalized_unit || ""}</td><td>{h.unit_price != null ? euro(Number(h.unit_price)) : "—"}</td><td>{h.normalized_price != null ? `${euro(Number(h.normalized_price))} / ${h.normalized_unit || h.original_unit || "unità"}` : "—"}</td><td>{h.line_total != null ? euro(Number(h.line_total)) : "—"}</td><td>{h.supplier_code || "—"}</td>{showIdentity && <td>{isIdentityVisible(rowIdentity) ? identityDetailText(rowIdentity) : "—"}</td>}<td><OpenInvoiceButton id={h.source_hash} highlight={detail.product?.canonical_name} onOpen={setInvoiceRef} label={h.invoice_number} context={[h.supplier_name ? `fornitore ${h.supplier_name}` : "", h.invoice_date ? `data ${h.invoice_date}` : "", group.unit ? `unità ${group.unit}` : ""].filter(Boolean).join(", ")} /></td></tr>; })}</tbody></table></div>
                {group.rows.length > historyLimit && <button type="button" className="secondary-btn" aria-label={`Mostra altre righe storico ${detail.product?.canonical_name || "prodotto"} unità ${group.unit}, ${group.rows.length - historyLimit} restanti`} onClick={() => setHistoryLimits((current) => ({ ...current, [group.unit]: (current[group.unit] || 200) + 200 }))}>Mostra altre righe ({group.rows.length - historyLimit} restanti)</button>}
              </section>;
            }) : <p>Nessun acquisto collegato{detail.selectedUnit ? ` per l’unità ${detail.selectedUnit}` : ""}.</p>}
          </>}
        </article>
      )}
    </>
  );
}
