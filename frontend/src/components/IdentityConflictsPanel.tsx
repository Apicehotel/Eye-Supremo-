import { useCallback, useEffect, useState } from "react";
import { eyeApi } from "../lib/api";
import {
  identityConflictConsciousRequired,
  identityConflictDecisionUuids,
  identityConflictParamsReady,
  identityConflictProductUuids,
  identityConflictResolutionLabel,
  identityConflictResolutionParams,
  identityConflictsQueueValid,
  type IdentityConflictItem,
  type IdentityConflictResolutionChoices,
} from "../lib/identitySync";

// Coda conflitti identità (C4): risoluzione solo umana, con anteprima
// impatto obbligatoria prima del pulsante di conferma. Nessuna azione
// automatica: il pannello mostra cosa dice il centrale e cosa dice
// questo PC, e la risoluzione viaggia come decisione append-only.
// I parametri che il backend lega al token di anteprima (survivor per
// la fusione, decisione per l'undo, prodotto per archive/unarchive,
// conferma consapevole per l'undo tardivo) si scelgono qui e vengono
// inviati identici a preview e resolve: cambiare un parametro
// invalida l'anteprima già fatta.
type ConflictChoices = {
  survivorUuid: string;
  decisionUuid: string;
  productUuid: string;
  confirmConscious: boolean;
};

type PreviewState = {
  token: string;
  text: string;
  impact: Record<string, unknown>;
  paramsKey: string;
};

const emptyChoices: ConflictChoices = {
  survivorUuid: "", decisionUuid: "", productUuid: "",
  confirmConscious: false,
};

export function IdentityConflictsPanel({ mode }: { mode: string }) {
  const [items, setItems] = useState<IdentityConflictItem[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [alertMessage, setAlertMessage] = useState("");
  const [resolutionById, setResolutionById] = useState<Record<number, string>>({});
  const [choicesById, setChoicesById] = useState<Record<number, ConflictChoices>>({});
  const [previewById, setPreviewById] = useState<Record<number, PreviewState>>({});

  const load = useCallback(async () => {
    try {
      const result = await eyeApi<unknown>("/product-identity/sync/conflicts?status=open");
      if (!identityConflictsQueueValid(result)) {
        setAlertMessage("Coda conflitti non dichiarata o incoerente: risoluzioni disabilitate.");
        return;
      }
      setItems(result.conflicts);
      setCounts(result.counts);
    } catch {
      setAlertMessage("Coda conflitti non raggiungibile: usa l'app locale aggiornata.");
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  function choicesFor(item: IdentityConflictItem): ConflictChoices {
    return choicesById[item.id] || emptyChoices;
  }

  // Scelte effettive: il valore esplicito dell'operatore, altrimenti il
  // primo candidato dichiarato dal conflitto (prodotto incumbent per
  // fusione/archiviazione, decisione della voce per l'undo).
  function effectiveChoices(item: IdentityConflictItem): IdentityConflictResolutionChoices {
    const choices = choicesFor(item);
    return {
      survivor_uuid: choices.survivorUuid ||
        identityConflictProductUuids(item)[0] || "",
      decision_uuid: choices.decisionUuid ||
        identityConflictDecisionUuids(item)[0] || "",
      product_uuid: choices.productUuid ||
        identityConflictProductUuids(item)[0] || "",
      confirm_conscious: choices.confirmConscious,
    };
  }

  function paramsFor(item: IdentityConflictItem, resolution: string) {
    return identityConflictResolutionParams(
      item, resolution, effectiveChoices(item));
  }

  function updateChoices(item: IdentityConflictItem,
                         patch: Partial<ConflictChoices>) {
    setChoicesById((prev) => ({
      ...prev, [item.id]: { ...choicesFor(item), ...patch },
    }));
    // Ogni cambio di parametro rende stantia l'anteprima: va rifatta.
    setPreviewById((prev) => {
      const next = { ...prev }; delete next[item.id]; return next;
    });
  }

  async function fetchCentral() {
    if (busy) return;
    setBusy(true); setMessage(""); setAlertMessage("");
    try {
      await eyeApi("/product-identity/sync/conflicts/fetch", {
        method: "POST", signal: AbortSignal.timeout(120_000),
      });
      setMessage("Conflitti centrali aggiornati nella coda locale.");
      await load();
    } catch (e) {
      setAlertMessage(e instanceof Error ? e.message : "Lettura conflitti centrali non riuscita");
    } finally { setBusy(false); }
  }

  async function preview(item: IdentityConflictItem) {
    const resolution = resolutionById[item.id] || item.resolutions_available[0] || "";
    if (!resolution) return;
    const params = paramsFor(item, resolution);
    if (!identityConflictParamsReady(item, resolution, effectiveChoices(item))) {
      setAlertMessage("Parametri della risoluzione incompleti: scegli i valori richiesti prima dell'anteprima.");
      return;
    }
    setBusy(true); setMessage(""); setAlertMessage("");
    try {
      const result = await eyeApi<{ preview_token: string; impact: Record<string, unknown> }>(
        `/product-identity/sync/conflicts/${item.id}/preview`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ resolution, ...params }),
          signal: AbortSignal.timeout(60_000),
        });
      const notes = Array.isArray(result.impact?.notes) ? result.impact.notes.join(" ") : "";
      const target = result.impact?.survivor_uuid
        ? `Sopravvissuto scelto: ${String(result.impact.survivor_uuid)}. ` +
          `Prodotto assorbito: ${String(result.impact.absorbed_uuid ?? "")}. `
        : result.impact?.decision_uuid
          ? `Decisione da annullare: ${String(result.impact.decision_uuid)}. ` +
            (identityConflictConsciousRequired(result.impact)
              ? "Esistono decisioni successive: serve la conferma consapevole. "
              : "Nessuna decisione successiva: conferma consapevole non richiesta. ")
          : result.impact?.product_uuid
            ? `Prodotto bersaglio: ${String(result.impact.product_uuid)}. `
            : "";
      setPreviewById((prev) => ({
        ...prev,
        [item.id]: {
          token: result.preview_token,
          impact: result.impact || {},
          paramsKey: JSON.stringify({ resolution, ...params }),
          text: `Anteprima: ${identityConflictResolutionLabel(resolution)}. ${target}` +
            `Alias coinvolti: ${String(result.impact?.aliases_affected ?? 0)}, ` +
            `righe fattura coinvolte: ${String(result.impact?.invoice_rows_affected ?? 0)}. ${notes}`,
        },
      }));
    } catch (e) {
      setAlertMessage(e instanceof Error ? e.message : "Anteprima non riuscita");
    } finally { setBusy(false); }
  }

  async function resolve(item: IdentityConflictItem) {
    const resolution = resolutionById[item.id] || item.resolutions_available[0] || "";
    const previewState = previewById[item.id];
    if (!resolution || !previewState) return;
    // Gli stessi parametri dell'anteprima: se differiscono, il token
    // backend è stantio e la conferma non parte nemmeno.
    const params = paramsFor(item, resolution);
    if (previewState.paramsKey !== JSON.stringify({ resolution, ...params })) return;
    if (resolution === "undo_decision" &&
        identityConflictConsciousRequired(previewState.impact) &&
        params.confirm_conscious !== true) return;
    if (!window.confirm("Confermi la risoluzione umana di questo conflitto? " +
      "Viene registrata come decisione e può essere annullata con un undo consapevole.")) return;
    setBusy(true); setMessage(""); setAlertMessage("");
    try {
      const result = await eyeApi<{ applied: boolean; proposed: boolean }>(
        `/product-identity/sync/conflicts/${item.id}/resolve`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ resolution, preview_token: previewState.token, ...params }),
          signal: AbortSignal.timeout(60_000),
        });
      setMessage(result.applied
        ? "Conflitto risolto e registrato come decisione."
        : "Proposta registrata: solo il PC primario può decidere (D2).");
      setPreviewById((prev) => { const next = { ...prev }; delete next[item.id]; return next; });
      await load();
    } catch (e) {
      setAlertMessage(e instanceof Error ? e.message : "Risoluzione non riuscita");
    } finally { setBusy(false); }
  }

  return (
    <article className="panel" aria-labelledby="identity-conflicts-title">
      <div className="panel-title">
        <h2 id="identity-conflicts-title">Conflitti identità centrale</h2>
        <span>{counts.open ?? 0} aperti · {counts.proposed ?? 0} proposti · {counts.resolved ?? 0} risolti</span>
      </div>
      <p className="health-note" id="identity-conflicts-reasons">
        Nessuna risoluzione automatica e nessun ultimo-scrittore-vince: scegli una
        risoluzione, guarda l'anteprima impatto e poi conferma. In modalità {mode} le
        proposte dei PC non primari restano proposte (D2).
      </p>
      <div className="button-row">
        <button type="button" className="secondary-btn" disabled={busy}
          aria-describedby="identity-conflicts-reasons" onClick={() => void fetchCentral()}>
          Aggiorna conflitti dal centrale
        </button>
        <button type="button" className="secondary-btn" disabled={busy}
          aria-describedby="identity-conflicts-reasons" onClick={() => void load()}>
          Ricarica coda locale
        </button>
      </div>
      {items.length === 0 ? (
        <p className="health-note" role="status">Nessun conflitto aperto nella coda locale.</p>
      ) : (
        <ul className="identity-conflicts-list">
          {items.map((item) => {
            const resolution = resolutionById[item.id] || item.resolutions_available[0] || "";
            const previewState = previewById[item.id];
            const choices = choicesFor(item);
            const effective = effectiveChoices(item);
            const params = paramsFor(item, resolution);
            const paramsKey = JSON.stringify({ resolution, ...params });
            const previewCurrent = !!previewState && previewState.paramsKey === paramsKey;
            const consciousGate = resolution === "undo_decision" && previewCurrent &&
              identityConflictConsciousRequired(previewState.impact) &&
              params.confirm_conscious !== true;
            const products = identityConflictProductUuids(item);
            const decisions = identityConflictDecisionUuids(item);
            const paramsReady = identityConflictParamsReady(
              item, resolution, effective);
            return (
              <li key={item.id}>
                <h3>{item.conflict_type} · {item.entity_type}</h3>
                <p>Chiave: {item.entity_key} · Origine: {item.source}
                  {item.central_conflict_id ? ` · Conflitto centrale ${item.central_conflict_id}` : ""}</p>
                <label htmlFor={`identity-conflict-resolution-${item.id}`}>
                  Risoluzione per il conflitto {item.id}
                </label>
                <select id={`identity-conflict-resolution-${item.id}`} value={resolution}
                  disabled={busy || item.resolutions_available.length === 0}
                  onChange={(e) => {
                    setResolutionById((prev) => ({ ...prev, [item.id]: e.target.value }));
                    setPreviewById((prev) => { const next = { ...prev }; delete next[item.id]; return next; });
                  }}>
                  {item.resolutions_available.map((value) => (
                    <option key={value} value={value}>{identityConflictResolutionLabel(value)}</option>
                  ))}
                </select>
                {resolution === "merge_products" && (
                  <>
                    <label htmlFor={`identity-conflict-survivor-${item.id}`}>
                      Prodotto sopravvissuto per il conflitto {item.id}
                    </label>
                    <select id={`identity-conflict-survivor-${item.id}`}
                      value={effective.survivor_uuid || ""}
                      disabled={busy || products.length < 2}
                      aria-describedby={`identity-conflict-params-${item.id}`}
                      onChange={(e) => updateChoices(item, { survivorUuid: e.target.value })}>
                      {products.map((uuid) => (
                        <option key={uuid} value={uuid}>Prodotto {uuid}</option>
                      ))}
                    </select>
                  </>
                )}
                {(resolution === "archive_product" || resolution === "unarchive_product") && (
                  <>
                    <label htmlFor={`identity-conflict-product-${item.id}`}>
                      Prodotto bersaglio per il conflitto {item.id}
                    </label>
                    <select id={`identity-conflict-product-${item.id}`}
                      value={effective.product_uuid || ""}
                      disabled={busy || products.length === 0}
                      aria-describedby={`identity-conflict-params-${item.id}`}
                      onChange={(e) => updateChoices(item, { productUuid: e.target.value })}>
                      {products.map((uuid) => (
                        <option key={uuid} value={uuid}>Prodotto {uuid}</option>
                      ))}
                    </select>
                  </>
                )}
                {resolution === "undo_decision" && (
                  <>
                    <label htmlFor={`identity-conflict-decision-${item.id}`}>
                      Decisione da annullare per il conflitto {item.id}
                    </label>
                    {decisions.length > 0 ? (
                      <select id={`identity-conflict-decision-${item.id}`}
                        value={effective.decision_uuid || ""}
                        disabled={busy}
                        aria-describedby={`identity-conflict-params-${item.id}`}
                        onChange={(e) => updateChoices(item, { decisionUuid: e.target.value })}>
                        {decisions.map((uuid) => (
                          <option key={uuid} value={uuid}>Decisione {uuid}</option>
                        ))}
                      </select>
                    ) : (
                      <input id={`identity-conflict-decision-${item.id}`}
                        type="text" value={choices.decisionUuid}
                        disabled={busy} placeholder="UUID della decisione"
                        aria-describedby={`identity-conflict-params-${item.id}`}
                        onChange={(e) => updateChoices(item, { decisionUuid: e.target.value.trim() })} />
                    )}
                    <input id={`identity-conflict-conscious-${item.id}`}
                      type="checkbox" checked={choices.confirmConscious}
                      disabled={busy}
                      aria-describedby={`identity-conflict-params-${item.id}`}
                      onChange={(e) => updateChoices(item, { confirmConscious: e.target.checked })} />
                    <label htmlFor={`identity-conflict-conscious-${item.id}`}>
                      Conferma consapevole dell'undo per il conflitto {item.id}
                    </label>
                  </>
                )}
                <p className="health-note" id={`identity-conflict-params-${item.id}`}>
                  {resolution === "merge_products" && products.length < 2
                    ? "Fusione non completabile da qui: il conflitto non dichiara due prodotti distinti."
                    : resolution === "undo_decision"
                      ? "Scegli la decisione da annullare; se l'anteprima dichiara decisioni successive sullo stesso ambito, seleziona la conferma consapevole e ripeti l'anteprima prima di confermare."
                      : resolution === "archive_product" || resolution === "unarchive_product"
                        ? "Scegli il prodotto bersaglio: viene inviato come product_uuid all'anteprima e alla risoluzione."
                        : "Questa risoluzione non richiede parametri aggiuntivi."}
                </p>
                <div className="button-row">
                  <button type="button" className="secondary-btn"
                    disabled={busy || !resolution || !paramsReady}
                    aria-describedby={`identity-conflict-preview-${item.id}`}
                    onClick={() => void preview(item)}>
                    Anteprima impatto (obbligatoria)
                  </button>
                  <button type="button" className="secondary-btn"
                    disabled={busy || !previewCurrent || consciousGate}
                    aria-describedby={`identity-conflict-preview-${item.id}`}
                    onClick={() => void resolve(item)}>
                    Conferma risoluzione
                  </button>
                </div>
                <p id={`identity-conflict-preview-${item.id}`} role="status" aria-live="polite">
                  {previewCurrent ? previewState.text : "Nessuna anteprima: la conferma resta disabilitata."}
                </p>
              </li>
            );
          })}
        </ul>
      )}
      <p className="health-note" role="status" aria-live="polite">{busy ? "Operazione conflitti in corso…" : alertMessage ? "" : message}</p>
      <p className="health-note" role="alert" aria-live="assertive">{!busy ? alertMessage : ""}</p>
    </article>
  );
}
