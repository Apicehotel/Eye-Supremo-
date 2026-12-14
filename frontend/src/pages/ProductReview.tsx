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
  decisionPayloadSignature,
  identityModeLabel,
  newIdempotencyKey,
  reviewActionLabel,
  reviewCaseActionable,
  reviewPaginationLabel,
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
    <div className="product-review-attributes">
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
  const [previewPayload, setPreviewPayload] = useState<AnyRecord>();
  const [previewCaseId, setPreviewCaseId] = useState<number>();
  const [staleData, setStaleData] = useState(false);
  const [debouncedQ, setDebouncedQ] = useState("");
  const [debouncedCategory, setDebouncedCategory] = useState("");
  const [debouncedMinSpend, setDebouncedMinSpend] = useState("");
  const [reason, setReason] = useState("");
  const [snoozeDays, setSnoozeDays] = useState(30);
  const [productQuery, setProductQuery] = useState("");
  const [productResults, setProductResults] = useState<AnyRecord[]>([]);
  const [targetProduct, setTargetProduct] = useState<AnyRecord>();
  const [newProductName, setNewProductName] = useState("");
  const [lastDecision, setLastDecision] = useState<AnyRecord>();
  const listRequest = useLatestRequest();
  const detailRequest = useLatestRequest();
  const previewRequest = useLatestRequest();
  const searchRequest = useLatestRequest();
  const undoKeys = useRef(new Map<number, string>());
  const selectedIdRef = useRef<number | undefined>(undefined);
  selectedIdRef.current = selectedId;
  const actionRef = useRef<HTMLDivElement>(null);

  const mode: IdentityMode = summary?.mode || "off";
  const decisionsEnabled = mode !== "off" && !staleData;
  const caseActionable = reviewCaseActionable(detail, mode) && !staleData;
  const invalidatePreview = useCallback(() => {
    previewRequest.cancel();
    setPreview(undefined);
    setPreviewPayload(undefined);
    setPreviewCaseId(undefined);
  }, [previewRequest]);
  const notifyReviewChanged = useCallback(() => {
    window.dispatchEvent(new CustomEvent("eye-product-review-changed"));
  }, []);

  const loadSummary = useCallback(async () => {
    const result = await eyeApi<AnyRecord>("/product-identity/summary");
    setSummary(result);
    return result;
  }, []);

  const loadHistory = useCallback(async () => {
    const result = await eyeApi<AnyRecord>("/product-identity/decisions?limit=30");
    setHistory(result.items || []);
  }, []);

  const loadQueue = useCallback(async (preferredId?: number) => {
    const request = listRequest.start();
    try {
      const result = await eyeApi<AnyRecord>(
        reviewQueueQuery({
          status,
          caseType,
          band,
          minSpend: debouncedMinSpend,
          q: debouncedQ,
          category: debouncedCategory,
          limit: 50,
          offset,
        }),
        { signal: request.signal },
      );
      if (!request.current()) return undefined;
      const nextItems: AnyRecord[] = result.items || [];
      const nextSelected =
        nextItems.find((item) => item.id === preferredId)?.id ??
        nextItems.find((item) => item.id === selectedIdRef.current)?.id ??
        nextItems[0]?.id;
      setItems(nextItems);
      setTotal(result.total || 0);
      setSelectedId(nextSelected);
      setStaleData(false);
      return { items: nextItems, total: result.total || 0, selectedId: nextSelected };
    } catch (err) {
      if (request.current()) {
        // I dati vecchi restano visibili ma non azionabili finché un
        // ricaricamento non riesce.
        setStaleData(true);
        setError(err instanceof Error ? err.message : "Coda non disponibile");
      }
      return undefined;
    }
  }, [band, caseType, debouncedCategory, debouncedMinSpend, debouncedQ, listRequest, offset, status]);

  const loadDetail = useCallback(async (caseId?: number) => {
    if (!caseId) {
      setDetail(undefined);
      invalidatePreview();
      return undefined;
    }
    const request = detailRequest.start();
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/review-queue/${caseId}`,
        { signal: request.signal },
      );
      if (!request.current()) return undefined;
      setDetail(result);
      invalidatePreview();
      setTargetProduct(undefined);
      setProductResults([]);
      setProductQuery("");
      setReason("");
      setNewProductName(result.representative_description || "");
      setAction(
        !result.candidate_product_id
          ? "assign"
          : result.case_type === "variant_or_same"
            ? "variants"
            : "same",
      );
      setStaleData(false);
      return result;
    } catch (err) {
      if (request.current()) {
        setStaleData(true);
        setError(err instanceof Error ? err.message : "Dettaglio non disponibile");
      }
      return undefined;
    }
  }, [detailRequest, invalidatePreview]);

  const reloadAll = useCallback(async (preferredId?: number) => {
    try {
      const [, queue] = await Promise.all([
        loadSummary(),
        loadQueue(preferredId),
        loadHistory(),
      ]);
      if (!queue) return false;
      await loadDetail(queue.selectedId);
      notifyReviewChanged();
      return true;
    } catch (err) {
      setStaleData(true);
      setError(err instanceof Error ? err.message : "Identità prodotti non disponibile");
      return false;
    }
  }, [loadDetail, loadHistory, loadQueue, loadSummary, notifyReviewChanged]);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQ(q);
      setDebouncedCategory(category);
      setDebouncedMinSpend(minSpend);
    }, 250);
    return () => window.clearTimeout(timer);
  }, [category, minSpend, q]);

  useEffect(() => {
    reloadAll();
    // Solo montaggio: filtri/selezione hanno effetti dedicati sotto.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    loadQueue();
  }, [loadQueue]);

  useEffect(() => {
    if (selectedId && detail?.id !== selectedId) loadDetail(selectedId);
  }, [detail?.id, loadDetail, selectedId]);

  useEffect(() => {
    if (total > 0 && offset >= total) {
      setOffset(Math.max(0, Math.floor((total - 1) / 50) * 50));
    }
  }, [offset, total]);

  const selectCase = useCallback((caseId?: number, focus = false) => {
    invalidatePreview();
    setTargetProduct(undefined);
    setProductResults([]);
    setProductQuery("");
    setSelectedId(caseId);
    if (caseId && focus) {
      window.requestAnimationFrame(() => {
        const element = document.querySelector<HTMLElement>(
          `[data-product-review-case-id="${caseId}"]`,
        );
        element?.scrollIntoView({ behavior: "smooth", block: "nearest" });
        element?.focus();
      });
    }
  }, [invalidatePreview]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      const target = event.target as HTMLElement | null;
      if (target?.matches("input,textarea,select") || target?.isContentEditable) return;
      if (!items?.length) return;
      const index = items.findIndex((item) => item.id === selectedId);
      if (event.key.toLowerCase() === "j" && index < items.length - 1) {
        selectCase(items[index + 1].id, true);
      }
      if (event.key.toLowerCase() === "k" && index > 0) {
        selectCase(items[index - 1].id, true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [items, selectCase, selectedId]);

  const chooseAction = useCallback((nextAction: ReviewAction) => {
    invalidatePreview();
    setAction(nextAction);
    if (nextAction !== "assign") {
      setTargetProduct(undefined);
      setProductResults([]);
    }
  }, [invalidatePreview]);

  const currentPayload = useCallback(
    (idempotencyKey: string) =>
      decisionPayload({
        action,
        expectedVersion: detail?.version || 1,
        targetProductId: action === "assign" ? targetProduct?.id : undefined,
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
  const currentPayloadRef = useRef(currentPayload);
  currentPayloadRef.current = currentPayload;

  // Qualsiasi modifica a payload/caso/modalità invalida l'anteprima: la
  // conferma può applicare solo il payload esatto già mostrato.
  useEffect(() => {
    invalidatePreview();
  }, [action, detail?.id, detail?.version, invalidatePreview, mode, newProductName, reason, snoozeDays, targetProduct?.id]);

  async function changeMode(nextMode: IdentityMode) {
    const messages: Record<IdentityMode, string> = {
      off: "Disattivare l’identità prodotti? Le decisioni restano salvate ma non potrai applicarne di nuove.",
      shadow: "Attivare shadow? I candidati verranno generati e potrai decidere senza cambiare report o product_id.",
      on: "Attivare on? Le decisioni confermate riempiranno product_id e aggiorneranno i gruppi legacy.",
    };
    if (!window.confirm(messages[nextMode])) return;
    invalidatePreview();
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
      const reloaded = await reloadAll(selectedId);
      setNotice(
        result.rebuild_scheduled
          ? "Modalità aggiornata: generazione candidati avviata in background."
          : "Modalità aggiornata.",
      );
      if (!reloaded) {
        setError("Modalità aggiornata, ma ricaricamento non riuscito: dati mostrati non azionabili.");
      }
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
    const query = productQuery.trim();
    if (!query) return;
    const request = searchRequest.start();
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/products/search?q=${encodeURIComponent(query)}&limit=20`,
        { signal: request.signal },
      );
      if (!request.current()) return;
      setProductResults(result.items || []);
    } catch (err) {
      if (request.current()) {
        setError(err instanceof Error ? err.message : "Ricerca prodotto non riuscita");
      }
    } finally {
      if (request.current()) setBusy(false);
    }
  }

  async function showPreview() {
    if (!detail || !caseActionable) return;
    if (action === "assign" && !targetProduct) {
      setError("Cerca e seleziona prima il prodotto da assegnare.");
      return;
    }
    if (["same", "variants", "different"].includes(action) && !detail.candidate_product_id) {
      setError("Questo caso non ha un candidato: assegna manualmente o crea un prodotto.");
      return;
    }
    const caseId = detail.id;
    const payload = currentPayload(newIdempotencyKey("review"));
    const signature = decisionPayloadSignature(payload);
    const request = previewRequest.start();
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/review-queue/${caseId}/preview`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
          signal: request.signal,
        },
      );
      if (!request.current()) return;
      if (
        selectedIdRef.current !== caseId ||
        decisionPayloadSignature(currentPayloadRef.current(payload.idempotency_key)) !== signature
      ) {
        return;
      }
      setPreview(result);
      setPreviewPayload({ ...payload, preview_token: result.preview_token });
      setPreviewCaseId(caseId);
      actionRef.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } catch (err) {
      if (request.current()) {
        invalidatePreview();
        setError(err instanceof Error ? err.message : "Anteprima non riuscita");
      }
    } finally {
      if (request.current()) setBusy(false);
    }
  }

  async function applyPreview() {
    if (!detail || !preview || !previewPayload || previewCaseId !== detail.id) return;
    if (
      decisionPayloadSignature(currentPayload(previewPayload.idempotency_key)) !==
      decisionPayloadSignature({ ...previewPayload, preview_token: undefined })
    ) {
      invalidatePreview();
      setError("Il payload è cambiato dopo l'anteprima: rigenerala prima di confermare.");
      return;
    }
    const payload = previewPayload;
    const caseId = detail.id;
    setBusy(true);
    setError("");
    try {
      const result = await eyeApi<AnyRecord>(
        `/product-identity/review-queue/${caseId}/decisions`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload),
        },
      );
      setLastDecision(result.decision);
      invalidatePreview();
      setReason("");
      const reloaded = await reloadAll();
      setNotice(
        `${reviewActionLabel(result.decision.action)} registrato: ${result.decision.summary?.changed_rows ?? preview.changed_rows} righe modificate.`,
      );
      if (!reloaded) {
        setError("Decisione registrata, ma ricaricamento non riuscito: dati mostrati non azionabili.");
      }
    } catch (err) {
      invalidatePreview();
      setError(err instanceof Error ? err.message : "Decisione non riuscita");
      await reloadAll(caseId);
    } finally {
      setBusy(false);
    }
  }

  async function undo(decision: AnyRecord) {
    if (!decisionsEnabled) return;
    if (!window.confirm("Annullare questa decisione e ripristinare lo stato precedente?")) return;
    const key = undoKeys.current.get(decision.id) || newIdempotencyKey("undo");
    undoKeys.current.set(decision.id, key);
    setBusy(true);
    setError("");
    try {
      await eyeApi(`/product-identity/decisions/${decision.id}/undo`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ idempotency_key: key }),
      });
      undoKeys.current.delete(decision.id);
      if (lastDecision?.id === decision.id) setLastDecision(undefined);
      invalidatePreview();
      const reloaded = await reloadAll(selectedId);
      setNotice("Decisione annullata e stato precedente ripristinato.");
      if (!reloaded) {
        setError("Annullamento registrato, ma ricaricamento non riuscito: dati mostrati non azionabili.");
      }
    } catch (err) {
      // La chiave resta stabile: un retry dopo commit non crea un secondo undo.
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
        <div className="product-review-header-actions">
          <Status tone={mode === "on" ? "ok" : mode === "shadow" ? "warn" : "neutral"}>
            {identityModeLabel(mode)}
          </Status>
          <button className="secondary-btn" onClick={() => reloadAll(selectedId)} disabled={busy}>
            <RefreshCw size={16} /> Aggiorna
          </button>
        </div>
      </PageHeader>

      {error && <p className="data-quality-error" role="alert">{error}</p>}
      {staleData && <p className="product-review-warning" role="alert"><ShieldAlert size={16} /> Dati non aggiornati: azioni disabilitate finché il ricaricamento non riesce.</p>}
      {notice && (
        <div className="product-review-notice" role="status">
          <span>{notice}</span>
          {lastDecision?.undoable && (
            <button className="secondary-btn" onClick={() => undo(lastDecision)} disabled={busy || !decisionsEnabled}>
              <Undo2 size={16} /> Annulla
            </button>
          )}
          <button className="icon-btn" aria-label="Chiudi avviso" onClick={() => setNotice("")}>
            <X size={16} />
          </button>
        </div>
      )}

      <section className="panel product-review-mode-panel">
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
        <div className="product-review-mode-actions">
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

      <section className="panel product-review-filters" aria-label="Filtri coda">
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
        <div className="product-review-layout">
          <section className="panel product-review-list-panel">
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
              <div className="product-review-case-list">
                {items.map((item) => (
                  <button
                    key={item.id}
                    data-product-review-case-id={item.id}
                    className={item.id === selectedId ? "product-review-case active" : "product-review-case"}
                    onClick={() => selectCase(item.id)}
                    aria-current={item.id === selectedId ? "true" : undefined}
                  >
                    <span className="product-review-case-top">
                      <b>{item.representative_description || "Descrizione non indicata"}</b>
                      <strong>{euro(item.impact_spend_eur)}</strong>
                    </span>
                    <span>
                      → {item.candidate_name || "nessun candidato"} · {item.supplier_name || "fornitore non indicato"}
                    </span>
                    <span className="product-review-case-meta">
                      {caseTypeLabel(item.case_type)} · {bandLabel(item.confidence_band)} · {item.impact_rows} righe
                      {item.last_seen_at ? ` · ultimo ${shortDate(item.last_seen_at)}` : ""}
                    </span>
                  </button>
                ))}
              </div>
            )}
            <div className="product-review-pagination">
              <button className="secondary-btn" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 50))}>
                Precedenti
              </button>
              <span>{reviewPaginationLabel(offset, total)}</span>
              <button className="secondary-btn" disabled={offset + 50 >= total} onClick={() => setOffset(offset + 50)}>
                Successivi
              </button>
            </div>
          </section>

          <section className="panel product-review-detail-panel">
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
                    <p>
                      Stato: <b>{detail.status}</b>
                      {detail.snoozed_until ? ` · rimandato fino al ${new Date(detail.snoozed_until).toLocaleString("it-IT")} (puoi decidere ora da questa scheda)` : ""}
                      {!caseActionable && decisionsEnabled ? " · azioni non disponibili per questo stato" : ""}
                    </p>
                  </div>
                  <Status tone={detail.confidence_band === "conflict" ? "warn" : "ok"}>
                    {bandLabel(detail.confidence_band)}
                    {detail.score != null ? ` · ${Math.round(detail.score * 100)}%` : ""}
                  </Status>
                </div>

                <div className="product-review-compare">
                  <Attributes title="Descrizione sorgente" value={detail.source_attributes} />
                  <div className="product-review-candidate">
                    <h4>Prodotto candidato</h4>
                    <strong>{detail.candidate_name || "Nessun candidato"}</strong>
                    <Attributes title="Attributi candidato" value={detail.candidate_attributes} />
                  </div>
                </div>

                {!!detail.explanations?.length && (
                  <div className="product-review-evidence">
                    <h3>Perché è stato proposto</h3>
                    <ul>{detail.explanations.map((text: string) => <li key={text}>{text}</li>)}</ul>
                    {!!detail.equal_attributes?.length && <p><b>Coincidono:</b> {detail.equal_attributes.join(", ")}</p>}
                    {!!detail.missing_attributes?.length && <p><b>Mancano:</b> {detail.missing_attributes.join(", ")}</p>}
                    {!!detail.conflicts?.length && <p><b>Conflitti:</b> {detail.conflicts.join(", ")}</p>}
                    {!!detail.variant_reasons?.length && <p><b>Possibile variante:</b> {detail.variant_reasons.join(", ")}</p>}
                  </div>
                )}

                {!!detail.examples?.length && (
                  <div className="product-review-examples">
                    <h3>Esempi fattura</h3>
                    <p>Mostrati {detail.examples.length} di {detail.examples_total_rows ?? detail.examples.length} righe.</p>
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

                <div className="product-review-actions" ref={actionRef}>
                  <h3>Decisione</h3>
                  {!decisionsEnabled && (
                    <p className="product-review-warning"><ShieldAlert size={16} /> Attiva shadow oppure on per decidere.</p>
                  )}
                  <div className="product-review-action-buttons" role="group" aria-label="Azioni decisione">
                    {(["same", "variants", "different", "snooze"] as ReviewAction[]).map((nextAction) => (
                      <button
                        key={nextAction}
                        className={action === nextAction ? "primary-btn" : "secondary-btn"}
                        disabled={!caseActionable || busy || (["same", "variants", "different"].includes(nextAction) && !detail.candidate_product_id)}
                        onClick={() => chooseAction(nextAction)}
                      >
                        {nextAction === "snooze" && <Clock3 size={16} />}
                        {reviewActionLabel(nextAction)}
                      </button>
                    ))}
                  </div>

                  {action === "snooze" && (
                    <label className="product-review-field">Rimanda di
                      <select value={snoozeDays} disabled={!caseActionable || busy} onChange={(event) => { invalidatePreview(); setSnoozeDays(Number(event.target.value)); }}>
                        <option value={7}>7 giorni</option>
                        <option value={30}>30 giorni</option>
                        <option value={90}>90 giorni</option>
                      </select>
                    </label>
                  )}

                  {(action === "create" || action === "variants") && (
                    <label className="product-review-field">
                      {action === "create" ? "Nome nuovo prodotto" : "Nome prodotto variante"}
                      <input value={newProductName} disabled={!caseActionable || busy} onChange={(event) => { invalidatePreview(); setNewProductName(event.target.value); }} />
                    </label>
                  )}

                  <div className="product-review-manual">
                    <h4>Altre possibilità</h4>
                    <div className="product-review-search-row">
                      <input
                        value={productQuery}
                        disabled={!caseActionable || busy}
                        onChange={(event) => {
                          invalidatePreview();
                          setProductQuery(event.target.value);
                          setProductResults([]);
                          setTargetProduct(undefined);
                        }}
                        onKeyDown={(event) => { if (event.key === "Enter") searchProducts(); }}
                        placeholder="Cerca un altro prodotto attivo"
                        aria-label="Cerca un altro prodotto attivo"
                      />
                      <button className="secondary-btn" onClick={searchProducts} disabled={busy || !caseActionable}>
                        <Search size={16} /> Cerca
                      </button>
                      <button
                        className={action === "create" ? "primary-btn" : "secondary-btn"}
                        disabled={busy || !caseActionable}
                        onClick={() => chooseAction("create")}
                      >
                        <PackagePlus size={16} /> Crea nuovo
                      </button>
                    </div>
                    {!!productResults.length && (
                      <div className="product-review-product-results">
                        {productResults.map((product) => (
                          <button
                            key={product.id}
                            className={targetProduct?.id === product.id ? "active" : ""}
                            disabled={busy || !caseActionable}
                            onClick={() => {
                              invalidatePreview();
                              setTargetProduct(product);
                              setAction("assign");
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

                  <label className="product-review-field">Nota facoltativa
                    <textarea value={reason} disabled={!caseActionable || busy} onChange={(event) => { invalidatePreview(); setReason(event.target.value); }} rows={2} />
                  </label>

                  {!preview ? (
                    <button className="primary-btn" onClick={showPreview} disabled={busy || !caseActionable || (action === "assign" && !targetProduct)}>
                      Anteprima effetto
                    </button>
                  ) : (
                    <div className="product-review-preview" role="region" aria-label="Anteprima effetto">
                      <h4>Anteprima: {reviewActionLabel(preview.action)}</h4>
                      <div className="product-review-preview-grid">
                        <span>Modalità <b>{preview.mode}</b></span>
                        <span>Sorgente <b>{preview.source_name || preview.representative_description || "—"}</b></span>
                        <span>
                          {preview.creates_product ? "Nuovo prodotto" : preview.action === "different" ? "Candidato rifiutato" : "Destinazione"}
                          <b>{preview.new_product_name || preview.target_name || preview.target_product?.name || "—"}</b>
                        </span>
                        {preview.action === "snooze" && (
                          <span>Rimando <b>{preview.snooze_days} giorni</b></span>
                        )}
                        <span>Righe coinvolte <b>{preview.affected_rows}</b></span>
                        <span>Spesa coinvolta <b>{euro(preview.affected_spend_eur)}</b></span>
                        <span>Righe modificate <b>{preview.changed_rows}</b></span>
                        <span>Spesa modificata <b>{euro(preview.changed_spend_eur)}</b></span>
                        <span>Righe escluse <b>{preview.excluded_rows}</b></span>
                        <span>Gruppi legacy <b>{preview.legacy_groups_will_update ? "aggiornati" : "invariati"}</b></span>
                      </div>
                      {!!preview.warnings?.length && (
                        <ul className="product-review-warnings">
                          {preview.warnings.map((warning: string) => <li key={warning}>{warning}</li>)}
                        </ul>
                      )}
                      <div className="product-review-preview-actions">
                        <button className="primary-btn" onClick={applyPreview} disabled={busy || !caseActionable}>
                          <Check size={16} /> Conferma decisione
                        </button>
                        <button className="secondary-btn" onClick={invalidatePreview} disabled={busy}>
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

      <section className="panel product-review-history">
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
