import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Clock3,
  History,
  PackagePlus,
  RefreshCw,
  Search,
  ShieldAlert,
  Undo2,
  X,
} from "lucide-react";
import { Empty, Loading, PageHeader, Status } from "../components/UI";
import { euro, eyeApi, shortDate } from "../lib/api";
import {
  decisionPayload,
  identityModeLabel,
  newIdempotencyKey,
  reviewActionLabel,
  reviewQueueQuery,
  type IdentityMode,
  type ReviewAction,
} from "../lib/productReview";
import { useLatestRequest } from "../hooks/useLatestRequest";

type AnyRecord = Record<string, any>;

const caseTypeLabel = (value: string) => ({
  assign_cluster: "Assegnazione",
  variant_or_same: "Variante o stesso prodotto",
  missing_attributes: "Attributi mancanti",
  code_conflict: "Conflitto codice",
  alias_conflict: "Conflitto alias",
}[value] || value);

const bandLabel = (value: string) => ({
  high: "Alta",
  medium: "Media",
  low: "Bassa",
  conflict: "Conflitto",
}[value] || value);

function Attributes({ title, value }: { title: string; value?: AnyRecord }) {
  const rows = [
    ["Marca", value?.brand],
    ["Categoria", value?.category],
    ["Gusto", Array.isArray(value?.flavors) ? value.flavors.join(", ") : value?.flavor],
    [
      "Contenuto",
      value?.content_quantity
        ? `${value.content_quantity} ${value.content_unit || ""}`
        : null,
    ],
    ["Confezione", value?.pack_count ? `${value.pack_count} pz` : null],
    ["Unità", value?.sale_unit],
    ["Codice fornitore", value?.supplier_code],
  ].filter(([, item]) => item);
  return (
    <div className="review-attributes">
      <h4>{title}</h4>
      {rows.length ? (
        <dl>
          {rows.map(([label, item]) => (
            <div key={label}><dt>{label}</dt><dd>{String(item)}</dd></div>
          ))}
        </dl>
      ) : <p>Attributi non rilevati.</p>}
    </div>
  );
}

export default function ProductReview() {
  const [summary, setSummary] = useState<AnyRecord>();
  const [items, setItems] = useState<AnyRecord[]>();
  const [total, setTotal] = useState(0);
  const [selectedId, setSelectedId] = useState<number>();
  const [detail, setDetail] = useState<AnyRecord>();
  const [history, setHistory] = useState<AnyRecord[]>([]);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("open");
  const [caseType, setCaseType] = useState("");
  const [band, setBand] = useState("");
  const [minSpend, setMinSpend] = useState("");
  const [q, setQ] = useState("");
  const [category, setCategory] = useState("");
  const [offset, setOffset] = useState(0);
  const [action, setAction] = useState<ReviewAction>("same");
  const [preview, setPreview] = useState<AnyRecord>();
  const [previewKey, setPreviewKey] = useState("");
  const [reason, setReason] = useState("");
  const [snoozeDays, setSnoozeDays] = useState(30);
  const [productQuery, setProductQuery] = useState("");
  const [productResults, setProductResults] = useState<AnyRecord[]>([]);
  const [targetProduct, setTargetProduct] = useState<AnyRecord>();
  const [newProductName, setNewProductName] = useState("");
  const [lastDecision, setLastDecision] = useState<AnyRecord>();
  const listRequest = useLatestRequest();
  const detailRequest = useLatestRequest();
  const actionRef = useRef<HTMLDivElement>(null);

  const mode: IdentityMode = summary?.mode || "off";
  const decisionsEnabled = mode !== "off";

  const loadSummary = useCallback(async () => {
    const result = await eyeApi<AnyRecord>("/product-identity/summary");
    setSummary(result);
    return result;
  }, []);

  const loadHistory = useCallback(async () => {
    const result = await eyeApi<AnyRecord>("/product-identity/decisions?limit=30");
    setHistory(result.items || []);
  }, []);

  const loadQueue = useCallback(async () => {
    const request = listRequest.start();
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        reviewQueueQuery({
          status,
          caseType,
          band,
          minSpend,
          q,
          category,
          limit: 50,
          offset,
        }),
        { signal: request.signal },
      );
      if (!request.current()) return;
      setItems(result.items || []);
      setTotal(result.total || 0);
      setSelectedId((current) =>
        result.items?.some((item: AnyRecord) => item.id === current)
          ? current
          : result.items?.[0]?.id,
      );
    } catch (err) {
      if (request.current()) {
        setItems([]);
        setError(err instanceof Error ? err.message : "Coda non disponibile");
      }
    }
  }, [band, caseType, category, listRequest, minSpend, offset, q, status]);

  const loadDetail = useCallback(async (caseId?: number) => {
    if (!caseId) {
      setDetail(undefined);
      return;
    }
    const request = detailRequest.start();
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/review-queue/${caseId}`,
        { signal: request.signal },
      );
      if (!request.current()) return;
      setDetail(result);
      setPreview(undefined);
      setTargetProduct(undefined);
      setProductResults([]);
      setProductQuery("");
      setNewProductName(result.representative_description || "");
      setAction(result.case_type === "variant_or_same" ? "variants" : "same");
    } catch (err) {
      if (request.current()) {
        setError(err instanceof Error ? err.message : "Dettaglio non disponibile");
      }
    }
  }, [detailRequest]);

  const reloadAll = useCallback(async () => {
    await Promise.all([loadSummary(), loadQueue(), loadHistory()]);
  }, [loadHistory, loadQueue, loadSummary]);

  useEffect(() => {
    reloadAll().catch((err) =>
      setError(err instanceof Error ? err.message : "Identità prodotti non disponibile"),
    );
  }, [reloadAll]);

  useEffect(() => {
    loadDetail(selectedId);
  }, [loadDetail, selectedId]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (!items?.length || (event.target as HTMLElement)?.matches("input,textarea,select")) return;
      const index = items.findIndex((item) => item.id === selectedId);
      if (event.key.toLowerCase() === "j" && index < items.length - 1) {
        setSelectedId(items[index + 1].id);
      }
      if (event.key.toLowerCase() === "k" && index > 0) {
        setSelectedId(items[index - 1].id);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [items, selectedId]);

  const currentPayload = useCallback(
    (idempotencyKey: string) =>
      decisionPayload({
        action,
        expectedVersion: detail?.version || 1,
        targetProductId:
          action === "assign" || targetProduct ? targetProduct?.id : undefined,
        snoozeDays,
        reason,
        product:
          action === "create" || action === "variants"
            ? { name: newProductName }
            : undefined,
        idempotencyKey,
      }),
    [action, detail?.version, newProductName, reason, snoozeDays, targetProduct],
  );

  async function changeMode(nextMode: IdentityMode) {
    const messages: Record<IdentityMode, string> = {
      off: "Disattivare l’identità prodotti? Le decisioni restano salvate ma non potrai applicarne di nuove.",
      shadow: "Attivare shadow? I candidati verranno generati e potrai decidere senza cambiare report o product_id.",
      on: "Attivare on? Le decisioni confermate riempiranno product_id e aggiorneranno i gruppi legacy.",
    };
    if (!window.confirm(messages[nextMode])) return;
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>("/product-identity/mode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          mode: nextMode,
          idempotency_key: newIdempotencyKey("mode"),
        }),
      });
      setNotice(
        result.rebuild_scheduled
          ? "Modalità aggiornata: generazione candidati avviata in background."
          : "Modalità aggiornata.",
      );
      await reloadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Cambio modalità non riuscito");
    } finally {
      setBusy(false);
    }
  }

  async function rebuild() {
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>("/product-identity/rebuild-candidates", {
        method: "POST",
      });
      setNotice(
        result.scheduled
          ? "Rigenerazione candidati avviata in background: aggiorna tra poco."
          : "Candidati già aggiornati.",
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Rigenerazione non riuscita");
    } finally {
      setBusy(false);
    }
  }

  async function searchProducts() {
    if (!productQuery.trim()) return;
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/products/search?q=${encodeURIComponent(productQuery)}&limit=20`,
      );
      setProductResults(result.items || []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Ricerca prodotto non riuscita");
    } finally {
      setBusy(false);
    }
  }

  async function showPreview() {
    if (!detail) return;
    if (action === "assign" && !targetProduct) {
      setError("Cerca e seleziona prima il prodotto da assegnare.");
      return;
    }
    const key = newIdempotencyKey("review");
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/review-queue/${detail.id}/preview`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(currentPayload(key)),
        },
      );
      setPreview(result);
      setPreviewKey(key);
      actionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Anteprima non riuscita");
    } finally {
      setBusy(false);
    }
  }

  async function applyPreview() {
    if (!detail || !preview || !previewKey) return;
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/review-queue/${detail.id}/decisions`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(currentPayload(previewKey)),
        },
      );
      setLastDecision(result.decision);
      setNotice(
        `${reviewActionLabel(result.decision.action)} registrato: ${result.decision.summary?.changed_rows ?? preview.changed_rows} righe modificate.`,
      );
      setPreview(undefined);
      setReason("");
      await reloadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Decisione non riuscita");
    } finally {
      setBusy(false);
    }
  }

  async function undo(decision: AnyRecord) {
    if (!window.confirm("Annullare questa decisione e ripristinare lo stato precedente?")) return;
    setBusy(true);
    setError("");
    try {
      await eyeApi(`/product-identity/decisions/${decision.id}/undo`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ idempotency_key: newIdempotencyKey("undo") }),
      });
      setNotice("Decisione annullata e stato precedente ripristinato.");
      if (lastDecision?.id === decision.id) setLastDecision(undefined);
      await reloadAll();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Annullamento non riuscito");
    } finally {
      setBusy(false);
    }
  }

  const selectedIndex = useMemo(
    () => items?.findIndex((item) => item.id === selectedId) ?? -1,
    [items, selectedId],
  );

  return (
    <>
      <PageHeader
        title="Da verificare"
        subtitle="Decisioni identità prodotti ordinate per impatto economico, reversibili e spiegate"
      >
        <div className="review-header-actions">
          <Status tone={mode === "on" ? "ok" : mode === "shadow" ? "warn" : "neutral"}>
            {identityModeLabel(mode)}
          </Status>
          <button className="secondary-btn" onClick={reloadAll} disabled={busy}>
            <RefreshCw size={16} /> Aggiorna
          </button>
        </div>
      </PageHeader>

      {error && <p className="data-quality-error" role="alert">{error}</p>}
      {notice && (
        <div className="review-notice" role="status">
          <span>{notice}</span>
          {lastDecision?.undoable && (
            <button className="secondary-btn" onClick={() => undo(lastDecision)} disabled={busy}>
              <Undo2 size={16} /> Annulla
            </button>
          )}
          <button className="icon-btn" aria-label="Chiudi avviso" onClick={() => setNotice("")}>
            <X size={16} />
          </button>
        </div>
      )}

      <section className="panel review-mode-panel">
        <div>
          <h2>Modalità identità</h2>
          <p>
            {mode === "off" &&
              "La coda è in sola lettura. Attiva shadow per generare candidati e registrare decisioni senza cambiare report."}
            {mode === "shadow" &&
              "Puoi risolvere i casi: alias, relazioni e match confermati vengono salvati, ma product_id e gruppi legacy cambiano solo passando a on."}
            {mode === "on" &&
              "Le decisioni confermate vengono applicate anche a product_id e gruppi legacy. L’integrazione completa in report/catalogo/ordini resta la PR 4."}
          </p>
          <small>
            Casi aperti: <b>{summary?.queue?.open ?? 0}</b> · spesa coinvolta{" "}
            <b>{euro(summary?.queue?.open_spend_eur)}</b> · rimandati{" "}
            <b>{summary?.queue?.snoozed ?? 0}</b>
          </small>
        </div>
        <div className="review-mode-actions">
          {(["off", "shadow", "on"] as IdentityMode[]).map((nextMode) => (
            <button
              key={nextMode}
              className={mode === nextMode ? "primary-btn" : "secondary-btn"}
              disabled={busy || mode === nextMode}
              onClick={() => changeMode(nextMode)}
            >
              {nextMode === "off" ? "Off" : nextMode === "shadow" ? "Shadow" : "On"}
            </button>
          ))}
          <button className="secondary-btn" disabled={busy || !decisionsEnabled} onClick={rebuild}>
            Rigenera candidati
          </button>
        </div>
      </section>

      <section className="panel review-filters" aria-label="Filtri coda">
        <label>Stato
          <select value={status} onChange={(event) => { setStatus(event.target.value); setOffset(0); }}>
            <option value="open">Aperti</option>
            <option value="applied">Applicati automaticamente</option>
            <option value="snoozed">Rimandati</option>
            <option value="resolved">Risolti</option>
            <option value="stale">Superati</option>
          </select>
        </label>
        <label>Tipo
          <select value={caseType} onChange={(event) => { setCaseType(event.target.value); setOffset(0); }}>
            <option value="">Tutti</option>
            <option value="assign_cluster">Assegnazione</option>
            <option value="variant_or_same">Variante o stesso</option>
            <option value="missing_attributes">Attributi mancanti</option>
            <option value="code_conflict">Conflitto codice</option>
            <option value="alias_conflict">Conflitto alias</option>
          </select>
        </label>
        <label>Affidabilità
          <select value={band} onChange={(event) => { setBand(event.target.value); setOffset(0); }}>
            <option value="">Tutte</option>
            <option value="high">Alta</option>
            <option value="medium">Media</option>
            <option value="low">Bassa</option>
            <option value="conflict">Conflitto</option>
          </select>
        </label>
        <label>Spesa minima €
          <input type="number" min="0" value={minSpend} onChange={(event) => { setMinSpend(event.target.value); setOffset(0); }} />
        </label>
        <label>Cerca
          <input value={q} onChange={(event) => { setQ(event.target.value); setOffset(0); }} placeholder="Descrizione, candidato, fornitore" />
        </label>
        <label>Categoria
          <input value={category} onChange={(event) => { setCategory(event.target.value); setOffset(0); }} placeholder="Es. bevande" />
        </label>
      </section>

      {!items ? <Loading /> : (
        <div className="review-layout">
          <section className="panel review-list-panel">
            <div className="panel-title">
              <h2>Casi</h2>
              <span>{total} totali · tasti J/K per navigare</span>
            </div>
            {!items.length ? (
              <Empty
                title="Nessun caso"
                text={mode === "off" ? "Attiva shadow per generare i candidati." : "Nessun caso corrisponde ai filtri."}
              />
            ) : (
              <div className="review-case-list">
                {items.map((item) => (
                  <button
                    key={item.id}
                    className={item.id === selectedId ? "review-case active" : "review-case"}
                    onClick={() => setSelectedId(item.id)}
                    aria-current={item.id === selectedId ? "true" : undefined}
                  >
                    <span className="review-case-top">
                      <b>{item.representative_description || "Descrizione non indicata"}</b>
                      <strong>{euro(item.impact_spend_eur)}</strong>
                    </span>
                    <span>
                      → {item.candidate_name || "nessun candidato"} · {item.supplier_name || "fornitore non indicato"}
                    </span>
                    <span className="review-case-meta">
                      {caseTypeLabel(item.case_type)} · {bandLabel(item.confidence_band)} · {item.impact_rows} righe
                      {item.last_seen_at ? ` · ultimo ${shortDate(item.last_seen_at)}` : ""}
                    </span>
                  </button>
                ))}
              </div>
            )}
            <div className="review-pagination">
              <button className="secondary-btn" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 50))}>
                Precedenti
              </button>
              <span>{total ? `${offset + 1}–${Math.min(offset + 50, total)} di ${total}` : "0 casi"}</span>
              <button className="secondary-btn" disabled={offset + 50 >= total} onClick={() => setOffset(offset + 50)}>
                Successivi
              </button>
            </div>
          </section>

          <section className="panel review-detail-panel">
            {!detail ? (
              <Empty title="Seleziona un caso" text="Il dettaglio mostra evidenze, esempi e azioni disponibili." />
            ) : (
              <>
                <div className="panel-title">
                  <div>
                    <h2>{detail.representative_description}</h2>
                    <p>
                      {detail.supplier_name || "Fornitore non indicato"} · {detail.impact_rows} righe · {euro(detail.impact_spend_eur)}
                    </p>
                  </div>
                  <Status tone={detail.confidence_band === "conflict" ? "warn" : "ok"}>
                    {bandLabel(detail.confidence_band)}
                    {detail.score != null ? ` · ${Math.round(detail.score * 100)}%` : ""}
                  </Status>
                </div>

                <div className="review-compare">
                  <Attributes title="Descrizione sorgente" value={detail.source_attributes} />
                  <div className="review-candidate">
                    <h4>Prodotto candidato</h4>
                    <strong>{detail.candidate_name || "Nessun candidato"}</strong>
                    <Attributes title="Attributi candidato" value={detail.candidate_attributes} />
                  </div>
                </div>

                {!!detail.explanations?.length && (
                  <div className="review-evidence">
                    <h3>Perché è stato proposto</h3>
                    <ul>{detail.explanations.map((text: string) => <li key={text}>{text}</li>)}</ul>
                    {!!detail.equal_attributes?.length && <p><b>Coincidono:</b> {detail.equal_attributes.join(", ")}</p>}
                    {!!detail.missing_attributes?.length && <p><b>Mancano:</b> {detail.missing_attributes.join(", ")}</p>}
                    {!!detail.conflicts?.length && <p><b>Conflitti:</b> {detail.conflicts.join(", ")}</p>}
                    {!!detail.variant_reasons?.length && <p><b>Possibile variante:</b> {detail.variant_reasons.join(", ")}</p>}
                  </div>
                )}

                {!!detail.examples?.length && (
                  <div className="review-examples">
                    <h3>Esempi fattura</h3>
                    <div className="table-wrap">
                      <table>
                        <thead><tr><th>Data</th><th>Fattura</th><th>Descrizione originale</th><th>Codice</th><th>Totale</th></tr></thead>
                        <tbody>
                          {detail.examples.map((example: AnyRecord) => (
                            <tr key={example.row_id}>
                              <td>{example.invoice_date ? shortDate(example.invoice_date) : "—"}</td>
                              <td>{example.invoice_number}</td>
                              <td>{example.description}</td>
                              <td>{example.supplier_code || "—"}</td>
                              <td>{euro(example.row_total_eur)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}

                <div className="review-actions" ref={actionRef}>
                  <h3>Decisione</h3>
                  {!decisionsEnabled && (
                    <p className="review-warning"><ShieldAlert size={16} /> Attiva shadow oppure on per decidere.</p>
                  )}
                  <div className="review-action-buttons" role="group" aria-label="Azioni decisione">
                    {(["same", "variants", "different", "snooze"] as ReviewAction[]).map((nextAction) => (
                      <button
                        key={nextAction}
                        className={action === nextAction ? "primary-btn" : "secondary-btn"}
                        disabled={!decisionsEnabled || busy}
                        onClick={() => { setAction(nextAction); setPreview(undefined); }}
                      >
                        {nextAction === "snooze" && <Clock3 size={16} />}
                        {reviewActionLabel(nextAction)}
                      </button>
                    ))}
                  </div>

                  {action === "snooze" && (
                    <label className="review-field">Rimanda di
                      <select value={snoozeDays} onChange={(event) => setSnoozeDays(Number(event.target.value))}>
                        <option value={7}>7 giorni</option>
                        <option value={30}>30 giorni</option>
                        <option value={90}>90 giorni</option>
                      </select>
                    </label>
                  )}

                  {(action === "create" || action === "variants") && (
                    <label className="review-field">
                      {action === "create" ? "Nome nuovo prodotto" : "Nome prodotto variante"}
                      <input value={newProductName} onChange={(event) => setNewProductName(event.target.value)} />
                    </label>
                  )}

                  <div className="review-manual">
                    <h4>Altre possibilità</h4>
                    <div className="review-search-row">
                      <input
                        value={productQuery}
                        onChange={(event) => setProductQuery(event.target.value)}
                        onKeyDown={(event) => { if (event.key === "Enter") searchProducts(); }}
                        placeholder="Cerca un altro prodotto attivo"
                        aria-label="Cerca un altro prodotto attivo"
                      />
                      <button className="secondary-btn" onClick={searchProducts} disabled={busy || !decisionsEnabled}>
                        <Search size={16} /> Cerca
                      </button>
                      <button
                        className={action === "create" ? "primary-btn" : "secondary-btn"}
                        disabled={busy || !decisionsEnabled}
                        onClick={() => { setAction("create"); setPreview(undefined); }}
                      >
                        <PackagePlus size={16} /> Crea nuovo
                      </button>
                    </div>
                    {!!productResults.length && (
                      <div className="review-product-results">
                        {productResults.map((product) => (
                          <button
                            key={product.id}
                            className={targetProduct?.id === product.id ? "active" : ""}
                            onClick={() => {
                              setTargetProduct(product);
                              setAction("assign");
                              setPreview(undefined);
                            }}
                          >
                            <b>{product.name}</b>
                            <span>
                              {[product.brand, product.flavor, product.content_quantity && `${product.content_quantity} ${product.content_unit || ""}`]
                                .filter(Boolean)
                                .join(" · ")}
                            </span>
                          </button>
                        ))}
                      </div>
                    )}
                    {targetProduct && action === "assign" && (
                      <p>Prodotto scelto: <b>{targetProduct.name}</b></p>
                    )}
                  </div>

                  <label className="review-field">Nota facoltativa
                    <textarea value={reason} onChange={(event) => setReason(event.target.value)} rows={2} />
                  </label>

                  {!preview ? (
                    <button className="primary-btn" onClick={showPreview} disabled={busy || !decisionsEnabled}>
                      Anteprima effetto
                    </button>
                  ) : (
                    <div className="review-preview" role="region" aria-label="Anteprima effetto">
                      <h4>Anteprima: {reviewActionLabel(preview.action)}</h4>
                      <div className="review-preview-grid">
                        <span>Righe coinvolte <b>{preview.affected_rows}</b></span>
                        <span>Spesa coinvolta <b>{euro(preview.affected_spend_eur)}</b></span>
                        <span>Righe modificate <b>{preview.changed_rows}</b></span>
                        <span>Spesa modificata <b>{euro(preview.changed_spend_eur)}</b></span>
                        <span>Righe escluse <b>{preview.excluded_rows}</b></span>
                        <span>Gruppi legacy <b>{preview.legacy_groups_will_update ? "aggiornati" : "invariati"}</b></span>
                      </div>
                      {!!preview.warnings?.length && (
                        <ul className="review-warnings">
                          {preview.warnings.map((warning: string) => <li key={warning}>{warning}</li>)}
                        </ul>
                      )}
                      <div className="review-preview-actions">
                        <button className="primary-btn" onClick={applyPreview} disabled={busy}>
                          <Check size={16} /> Conferma decisione
                        </button>
                        <button className="secondary-btn" onClick={() => setPreview(undefined)} disabled={busy}>
                          Modifica
                        </button>
                      </div>
                    </div>
                  )}
                  {selectedIndex >= 0 && items && (
                    <small>Caso {selectedIndex + 1} di {items.length} in questa pagina.</small>
                  )}
                </div>
              </>
            )}
          </section>
        </div>
      )}

      <section className="panel review-history">
        <div className="panel-title">
          <h2><History size={18} /> Cronologia decisioni</h2>
          <span>Ultime 30</span>
        </div>
        {!history.length ? (
          <p>Nessuna decisione registrata.</p>
        ) : (
          <div className="table-wrap">
            <table>
              <thead><tr><th>Data</th><th>Azione</th><th>Prodotto</th><th>Chi</th><th>Effetto</th><th></th></tr></thead>
              <tbody>
                {history.map((decision) => (
                  <tr key={decision.id}>
                    <td>{decision.created_at ? new Date(decision.created_at).toLocaleString("it-IT") : "—"}</td>
                    <td>{reviewActionLabel(decision.action)}</td>
                    <td>{decision.product_name || decision.summary?.representative_description || "—"}</td>
                    <td>{decision.actor}</td>
                    <td>
                      {decision.summary?.changed_rows != null
                        ? `${decision.summary.changed_rows} righe · ${euro(decision.summary.changed_spend_eur)}`
                        : "—"}
                    </td>
                    <td>
                      {decision.undoable ? (
                        <button className="secondary-btn" onClick={() => undo(decision)} disabled={busy || !decisionsEnabled}>
                          <Undo2 size={15} /> Annulla
                        </button>
                      ) : decision.undo_blocked_by?.length ? (
                        <small>Bloccata da #{decision.undo_blocked_by.join(", #")}</small>
                      ) : null}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </>
  );
}
