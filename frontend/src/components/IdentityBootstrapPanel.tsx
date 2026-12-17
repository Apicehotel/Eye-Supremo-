import { useCallback, useEffect, useState } from "react";
import { eyeApi } from "../lib/api";
import {
  identityBootstrapProposalsValid,
  type IdentityBootstrapProposal,
  type IdentitySyncStatus,
} from "../lib/identitySync";

// Bootstrap guidato identità (C5): wizard in Salute dati. Inventario in
// sola lettura, backup SQLite verificato, caricamento primario
// riprendibile e proposte di mappa UUID che diventano effettive solo
// con anteprima obbligatoria e approvazione umana. Nessuna fusione
// automatica, nessuna scelta automatica del PC primario (D1): i gate
// operativi G2/G3 restano decisioni future su PC reali.
type ProposalPreview = {
  token: string;
  text: string;
  applicable: boolean;
};

export function IdentityBootstrapPanel({ status }: { status: IdentitySyncStatus }) {
  const bootstrap = status.bootstrap;
  const [proposals, setProposals] = useState<IdentityBootstrapProposal[]>([]);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [alertMessage, setAlertMessage] = useState("");
  const [previewById, setPreviewById] = useState<Record<number, ProposalPreview>>({});

  const loadProposals = useCallback(async () => {
    try {
      const result = await eyeApi<unknown>(
        "/product-identity/sync/bootstrap/proposals?status=proposed");
      if (!identityBootstrapProposalsValid(result)) {
        setAlertMessage("Proposte mappa non dichiarate o incoerenti: approvazioni disabilitate.");
        return;
      }
      setProposals(result.proposals);
    } catch {
      setAlertMessage("Proposte mappa non raggiungibili: usa l'app locale aggiornata.");
    }
  }, []);

  useEffect(() => { void loadProposals(); }, [loadProposals]);

  async function runAction(action: "inventory" | "backup" | "resume") {
    if (busy) return;
    setBusy(true); setMessage(""); setAlertMessage("");
    try {
      if (action === "inventory") {
        await eyeApi("/product-identity/sync/bootstrap/inventory/run", {
          method: "POST", signal: AbortSignal.timeout(60_000),
        });
        setMessage("Inventario registrato: soli conteggi, nessuna scelta automatica del primario.");
      } else if (action === "backup") {
        await eyeApi("/product-identity/sync/bootstrap/backup", {
          method: "POST", signal: AbortSignal.timeout(120_000),
        });
        setMessage("Backup SQLite verificato (integrità e hash) registrato per il bootstrap.");
      } else {
        await eyeApi("/product-identity/sync/bootstrap/load/resume", {
          method: "POST", signal: AbortSignal.timeout(120_000),
        });
        setMessage("Caricamento ripreso dal checkpoint: gli eventi già confermati non vengono rispediti.");
      }
    } catch (e) {
      setAlertMessage(e instanceof Error ? e.message : "Operazione bootstrap non riuscita");
    } finally { setBusy(false); }
  }

  async function preview(item: IdentityBootstrapProposal) {
    setBusy(true); setMessage(""); setAlertMessage("");
    try {
      const result = await eyeApi<{
        preview_token: string;
        impact: { effect: string; applicable: boolean; blockers: string[];
          target_conflict_if_applied: boolean };
      }>(`/product-identity/sync/bootstrap/proposals/${item.id}/preview`, {
        method: "POST", signal: AbortSignal.timeout(60_000),
      });
      setPreviewById((prev) => ({
        ...prev,
        [item.id]: {
          token: result.preview_token,
          applicable: result.impact.applicable,
          text: `Anteprima: ${result.impact.effect}. ` +
            (result.impact.target_conflict_if_applied
              ? "Il prodotto centrale esiste già in locale come prodotto distinto: l'approvazione dichiarerà un conflitto, senza ripuntamenti. "
              : "") +
            (result.impact.blockers.length
              ? `Blocchi: ${result.impact.blockers.join(", ")}.`
              : "Nessun blocco: approvazione possibile."),
        },
      }));
    } catch (e) {
      setAlertMessage(e instanceof Error ? e.message : "Anteprima proposta non riuscita");
    } finally { setBusy(false); }
  }

  async function decide(item: IdentityBootstrapProposal, kind: "approve" | "reject") {
    const previewState = previewById[item.id];
    if (!previewState) return;
    if (kind === "approve" && !previewState.applicable) return;
    if (!window.confirm(kind === "approve"
      ? "Confermi l'approvazione umana di questa mappa UUID? Il prodotto locale verrà ripuntato all'UUID centrale, senza fusioni."
      : "Confermi il rifiuto di questa proposta di mappa? La coppia non verrà riproposta.")) return;
    setBusy(true); setMessage(""); setAlertMessage("");
    try {
      const result = await eyeApi<{ applied: boolean; conflict?: boolean }>(
        `/product-identity/sync/bootstrap/proposals/${item.id}/${kind}`, {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ preview_token: previewState.token }),
          signal: AbortSignal.timeout(60_000),
        });
      setMessage(kind === "reject"
        ? "Proposta rifiutata e registrata come decisione."
        : result.conflict
          ? "Mappa approvata ma in conflitto: nessun ripuntamento, risoluzione nella coda conflitti C4."
          : "Mappa approvata e applicata come decisione umana.");
      setPreviewById((prev) => { const next = { ...prev }; delete next[item.id]; return next; });
      await loadProposals();
    } catch (e) {
      setAlertMessage(e instanceof Error ? e.message : "Decisione sulla proposta non riuscita");
    } finally { setBusy(false); }
  }

  const load = bootstrap.load;
  return (
    <article className="panel" aria-labelledby="identity-bootstrap-title">
      <div className="panel-title">
        <h2 id="identity-bootstrap-title">Bootstrap guidato identità centrale</h2>
        <span>Gate G2/G3: passi futuri su PC reali, qui solo strumenti e simulazioni</span>
      </div>
      <p className="health-note" id="identity-bootstrap-reasons">
        Passi del wizard: inventario, report shadow, scelta del primario, backup,
        caricamento primario, riconciliazione mappe. La scelta del PC primario
        non è mai automatica (D1) e nessuna mappa viene applicata senza
        anteprima e approvazione umana. Ruoli distinti: le fatture le carica
        solo l'amministrazione, in formato XML (FatturaPA), ed è la sorgente;
        gli altri PC consultano le fatture in sola lettura e non le importano.
        Il primario qui riguarda le decisioni di identità (D2), non le fatture.
      </p>
      <dl className="health-grid">
        <div><dt>Primario selezionato</dt><dd>{bootstrap.primary_selected ? "Sì (conferma locale)" : "No — scelta di Domenico dopo l'inventario"}</dd></div>
        <div><dt>Backup verificato</dt><dd>{bootstrap.backup.verified ? `Sì${bootstrap.backup.fresh ? " (recente)" : " (da rifare: non recente)"}` : "No"}</dd></div>
        <div><dt>Caricamento primario</dt><dd>{load.status}: {load.acked}/{load.total_events} eventi confermati, {load.pending} in attesa, {load.blocked} bloccati</dd></div>
        <div><dt>Proposte mappa</dt><dd>{bootstrap.proposals.proposed} proposte · {bootstrap.proposals.applied} applicate · {bootstrap.proposals.rejected} rifiutate · {bootstrap.proposals.conflict} in conflitto</dd></div>
        <div><dt>Mappe UUID registrate</dt><dd>{bootstrap.uuid_map_entries}</dd></div>
        <div><dt>Ruolo PC (fatture)</dt><dd>{bootstrap.pc_role.designated
          ? bootstrap.pc_role.consultation_only
            ? "Sola consultazione: import XML bloccato nel backend, unica scrittura il completamento normalizzazione mancante"
            : "Amministrazione: import XML (FatturaPA) consentito"
          : "Non designato: import consentito come oggi; la designazione nel wizard attiva il blocco sugli altri PC"}</dd></div>
        <div><dt>Catalogo online (C7)</dt><dd>{status.catalog.gate_g5_approved
          ? "UUID v2 attivo (gate G5 approvato)"
          : "Per nome v1 (default): il catalogo UUID v2 è disponibile solo in confronto shadow; lo switch richiede il gate G5"}</dd></div>
      </dl>
      <div className="button-row">
        <button type="button" className="secondary-btn" disabled={busy}
          aria-describedby="identity-bootstrap-reasons"
          onClick={() => void runAction("inventory")}>
          Esegui inventario (sola lettura)
        </button>
        <button type="button" className="secondary-btn" disabled={busy}
          aria-describedby="identity-bootstrap-reasons"
          onClick={() => void runAction("backup")}>
          Crea backup verificato
        </button>
        <button type="button" className="secondary-btn"
          disabled={busy || !load.resumable}
          aria-describedby="identity-bootstrap-reasons"
          onClick={() => void runAction("resume")}>
          Riprendi caricamento primario
        </button>
        <button type="button" className="secondary-btn" disabled={busy}
          aria-describedby="identity-bootstrap-reasons"
          onClick={() => void loadProposals()}>
          Ricarica proposte mappa
        </button>
      </div>
      {proposals.length === 0 ? (
        <p className="health-note" role="status">Nessuna proposta di mappa UUID in attesa.</p>
      ) : (
        <ul className="identity-bootstrap-proposals">
          {proposals.map((item) => {
            const previewState = previewById[item.id];
            return (
              <li key={item.id}>
                <h3>Proposta mappa {item.id} · evidenza {item.strength}</h3>
                <p>Prodotto locale {item.local_uuid} → UUID centrale {item.central_uuid}</p>
                <p>Segnali: {(item.evidence?.signals || []).join(", ") || "—"}</p>
                <div className="button-row">
                  <button type="button" className="secondary-btn" disabled={busy}
                    aria-describedby={`identity-bootstrap-preview-${item.id}`}
                    onClick={() => void preview(item)}>
                    Anteprima impatto (obbligatoria)
                  </button>
                  <button type="button" className="secondary-btn"
                    disabled={busy || !previewState || !previewState.applicable}
                    aria-describedby={`identity-bootstrap-preview-${item.id}`}
                    onClick={() => void decide(item, "approve")}>
                    Approva mappa
                  </button>
                  <button type="button" className="secondary-btn"
                    disabled={busy || !previewState}
                    aria-describedby={`identity-bootstrap-preview-${item.id}`}
                    onClick={() => void decide(item, "reject")}>
                    Rifiuta proposta
                  </button>
                </div>
                <p id={`identity-bootstrap-preview-${item.id}`} role="status" aria-live="polite">
                  {previewState ? previewState.text : "Nessuna anteprima: approvazione e rifiuto restano disabilitati."}
                </p>
              </li>
            );
          })}
        </ul>
      )}
      <p className="health-note" role="status" aria-live="polite">{busy ? "Operazione bootstrap in corso…" : alertMessage ? "" : message}</p>
      <p className="health-note" role="alert" aria-live="assertive">{!busy ? alertMessage : ""}</p>
    </article>
  );
}
