import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, Database, Download, HardDrive, RefreshCw } from "lucide-react";
import { euro, eyeApi, eyeBlob } from "../lib/api";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { Empty, Loading, PageHeader, Status } from "../components/UI";
import { IdentityBootstrapPanel } from "../components/IdentityBootstrapPanel";
import { IdentityConflictsPanel } from "../components/IdentityConflictsPanel";
import { aliasValidityLabel, excludedSummaryText, identityExcludedHeading, identityModeLabel, identityStateCountLabel, identityStateLabel, identitySummaryText, identityTone, isIdentityPreview, isIdentityVisible, italianCodeLabel, safeCount, isQualifiedWouldIncludeIdentity } from "../lib/productIdentity";
import { supabaseOnline } from "../lib/supabaseDataService";
import { identitySyncActionAlert, identitySyncActionMessage, identitySyncActionValid, identitySyncDateLabel, identitySyncExportReason, identitySyncInvalidPayloadEvents, identitySyncLastShadowLabel, identitySyncModeLabel, identitySyncPrimaryLabel, identitySyncReferenteBasis, identitySyncReferenteDistinct, identitySyncSummaryText, identitySyncTone, identitySyncValid, type IdentitySyncStatus } from "../lib/identitySync";

type Health = {
  generated_at: string;
  local_records: Record<string, number>;
  synchronized: { total: number; reviews: number; invoices: number };
  sync: { queued: number; conflicts: number; supabase_configured: boolean };
  imports: { errors: number; latest_errors_limit?: number; latest_errors: { message: string; created_at: string | null }[] };
  reviews: { without_room: number; without_rating: number };
  last_sync: { invoices: string | null; reviews: string | null };
  backups: { count: number; latest: { message: string; created_at: string | null }[] };
};

type CountShare = {
  rows: number;
  percent_rows: number;
  spend_eur: number;
  absolute_spend_eur: number;
  percent_spend: number;
};

type DataQuality = {
  generated_at: string;
  duration_ms: number;
  read_only: boolean;
  summary: {
    invoices: number;
    invoice_rows: number;
    product_rows: number;
    product_spend_eur: number;
    suppliers: number;
    canonical_products: number;
    distinct_normalized_descriptions: number;
  };
  product_identity: {
    total_product_rows: number;
    total_product_spend_eur: number;
    with_product_id: CountShare;
    without_product_id: CountShare;
  };
  central_identity_sync?: IdentitySyncStatus;
  product_identity_coverage?: {
    mode: string;
    economic_effect?: string;
    applied?: boolean;
    excluded_are_preview?: boolean;
    fallback?: string | boolean | null;
    fallback_unverified?: boolean;
    unverified_fallback?: boolean;
    source?: string;
    included_rows: number;
    included_absolute_spend_eur: number;
    confirmed_rows: number;
    auto_high_rows: number;
    suggested_rows?: number;
    proposed_rows?: number;
    suggested_auto_high_rows?: number;
    reliable_percent_rows: number | null;
    reliable_percent_spend: number | null;
    excluded_rows: number;
    excluded_absolute_spend_eur: number;
    excluded?: { reason: string; rows: number; absolute_spend_eur: number }[];
    by_state?: { state: string; rows: number; percent_rows: number; absolute_spend_eur: number; percent_spend: number }[];
    aliases?: {
      total: number;
      by_status: Record<string, number>;
      by_scope: Record<string, number>;
      by_validity?: Record<string, number>;
      validity?: Record<string, number>;
      by_validity_status?: Record<string, number>;
      by_validity_state?: Record<string, number>;
      validity_counts?: Record<string, number>;
      by_status_and_validity?: Record<string, number>;
      expired?: number;
      future?: number;
      superseded?: number;
      rejected?: number;
      with_supplier_code: number;
      conflicts: number;
      supplier_code_conflicts: number;
    };
    products?: { total: number; by_status: Record<string, number>; by_identity_state: Record<string, number> };
    review_items?: { total: number; by_status: Record<string, number>; open_rows: number; open_spend_eur: number };
    configs?: number;
    tracking?: number;
    supplier_code_coverage?: { rows_with_code: number; total_rows: number; percent_rows: number };
    would_include_rows?: number;
    would_exclude_rows?: number;
    coverage_basis?: string;
    decisions?: { total: number; human: number; automatic: number; unknown_actor?: number; undo: number; undo_is_subset?: boolean };
  };
  descriptions: {
    distinct_original_descriptions: number;
    distinct_normalized_descriptions: number;
    canonical_products: number;
    canonical_products_referenced_by_product_rows: number;
    canonical_products_not_referenced_by_product_rows: number;
  };
  aliases: {
    total: number;
    confirmed: number;
    unconfirmed: number;
    confirmed_percent: number;
    products_with_aliases: number;
    products_without_aliases: number;
  };
  normalized_prices: {
    total_product_rows: number;
    stored_present: { rows: number; percent_rows: number; absolute_spend_eur: number; percent_spend: number };
    stored_missing_or_zero: { rows: number; percent_rows: number; absolute_spend_eur: number; percent_spend: number };
    stored_negative: { rows: number; percent_rows: number; absolute_spend_eur: number; percent_spend: number };
    by_stored_unit: { unit: string; rows: number; percent_rows: number }[];
    recalculated_basis: { basis: string; rows: number; percent_rows: number }[];
    classification: {
      classification: string;
      rows: number;
      percent_rows: number;
      absolute_spend_eur: number;
      percent_spend: number;
    }[];
    row_confidence: { band: string; rows: number; percent_rows: number }[];
    note: string;
  };
  row_policies: {
    total_rows: number;
    statuses: {
      status: string;
      rows: number;
      percent_rows: number;
      spend_eur: number;
      absolute_spend_eur: number;
      percent_spend: number;
      manually_reviewed_rows: number;
    }[];
    reasons: { reason: string; status: string; rows: number; absolute_spend_eur: number }[];
  };
  invoices: {
    total_invoices: number;
    without_rows: number;
    with_rows: number;
    attention: {
      distinct_invoices_to_verify: number;
      definition: string;
      invoice_quality_invoices: number;
      suspected_duplicate_invoices: number;
    };
    reconciliation: {
      header: Reconciliation;
      rows: Reconciliation;
      examples_outside_tolerance: {
        check: string;
        invoice_id: number;
        supplier: string;
        invoice_number: string;
        invoice_date: string | null;
        difference_eur: number;
        rows: number;
      }[];
      examples_truncated: boolean;
    };
  };
  coverage: {
    by_year: CoverageRow[];
    by_period: (CoverageRow & { period: string })[];
    by_supplier: {
      supplier_id: number;
      supplier: string;
      invoices: number;
      rows: number;
      product_rows: number;
      first_invoice_date: string | null;
      last_invoice_date: string | null;
      product_spend_eur: number;
    }[];
    suppliers_total: number;
    suppliers_truncated: boolean;
    by_hotel_destination: {
      hotel_code: string | null;
      hotel: string;
      invoices: number;
      rows: number;
      product_rows: number;
      product_spend_eur: number;
    }[];
  };
  alerts: {
    total: number;
    unread: number;
    unresolved: number;
    groups: { kind: string; severity: string; is_read: boolean; resolved: boolean; count: number }[];
  };
  suspected_duplicates: {
    note: string;
    same_file_hash: DuplicateGroup;
    same_supplier_number_date_total: DuplicateGroup;
  };
};

type Reconciliation = {
  definition: string;
  tolerance_eur: number;
  checked: number;
  within_tolerance: number;
  outside_tolerance: number;
  insufficient_data: number;
  total_absolute_difference_eur: number;
  max_absolute_difference_eur: number;
};

type CoverageRow = {
  year: number;
  invoices: number;
  rows: number;
  product_rows: number;
  invoice_total_eur: number;
  product_spend_eur: number;
};

type DuplicateGroup = {
  groups: number;
  invoices_involved: number;
  examples: {
    invoice_id: number;
    supplier: string;
    invoice_number: string;
    invoice_date: string | null;
    total_eur: number;
  }[];
  examples_truncated: boolean;
};

const number = (value: number) => {
  const parsed = safeCount(value);
  return parsed == null ? "— (conteggio incoerente)" : parsed.toLocaleString("it-IT");
};
const percent = (value: number) =>
  typeof value === "number" && Number.isFinite(value) && value >= 0
    ? `${value.toLocaleString("it-IT", { maximumFractionDigits: 2 })}%`
    : "— (percentuale incoerente)";

const policyLabel = (status: string) => ({
  product: "Prodotto",
  accounting_excluded: "Esclusa dalle analisi",
  review: "Da verificare",
  missing_policy_effective_product: "Senza policy (trattata come prodotto)",
}[status] || italianCodeLabel(status, "stato dichiarato dal backend"));

const classificationLabel = (classification: string) => ({
  comparable_by_current_rules: "Confrontabile con le regole attuali",
  estimated_ambiguous: "Stimato / ambiguo",
  not_comparable: "Non confrontabile",
}[classification] || italianCodeLabel(classification, "classificazione dichiarata dal backend"));

const basisLabel = (basis: string) => ({
  unit: "Unità già kg/l",
  content: "Contenuto in descrizione",
  count: "Numero pezzi",
  raw: "Prezzo grezzo",
}[basis] || italianCodeLabel(basis, "base dichiarata dal backend"));

const confidenceLabel = (band: string) => ({
  high_0_9_to_1: "Alta (0,9–1)",
  medium_0_7_to_0_9: "Media (0,7–0,9)",
  low_below_0_7: "Bassa (<0,7)",
  missing: "Non indicata",
  out_of_range: "Fuori intervallo 0–1",
}[band] || italianCodeLabel(band, "banda dichiarata dal backend"));

// Stati alias/prodotto: etichetta semplice, non identità riga applicata.
const stateCountsText = (counts: Record<string, number> | undefined) =>
  Object.entries(counts || {})
    .map(([state, count]) => `${identityStateLabel(state)} ${number(count)}`)
    .join(" · ") || "—";

const scopeCountsText = (counts: Record<string, number> | undefined) =>
  Object.entries(counts || {})
    .map(([scope, count]) => `${scope === "supplier" ? "fornitore" : scope === "global" ? "globale" : italianCodeLabel(scope, "ambito dichiarato dal backend").toLowerCase()} ${number(count)}`)
    .join(" · ") || "—";

const validityCountsText = (counts: Record<string, number> | undefined) =>
  Object.entries(counts || {})
    .map(([validity, count]) => `${aliasValidityLabel({ validity_state: validity })} ${number(count)}`)
    .join(" · ") || "—";

const statusValidityCountsText = (counts: Record<string, number> | undefined) =>
  Object.entries(counts || {})
    .map(([key, count]) => {
      const separator = Math.max(key.lastIndexOf("|"), key.lastIndexOf(":"));
      const status = separator >= 0 ? key.slice(0, separator) : key;
      const validity = separator >= 0 ? key.slice(separator + 1) : "";
      return `${identityStateLabel(status)} · ${aliasValidityLabel({ validity_state: validity })} ${number(count)}`;
    })
    .join(" · ") || "—";

function when(value: string | null | undefined) {
  if (!value) return "Mai rilevato";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "Data non valida" : date.toLocaleString("it-IT");
}

const syncEntityLabel = (entity: string) => ({
  product: "Prodotto", alias: "Alias", relationship: "Relazione",
  decision: "Decisione", config: "Configurazione", tracking: "Monitoraggio",
  row_assertion: "Asserzione riga", unknown: "Entità sconosciuta",
}[entity] || entity);
const syncEntityCounts = (counts: Record<string, number> | undefined) =>
  Object.entries(counts || {}).map(([k, v]) => `${syncEntityLabel(k)}: ${number(v)}`).join(", ") || "—";
const syncCodeCounts = (counts: Record<string, number> | undefined) =>
  Object.entries(counts || {}).map(([k, v]) => `${k}: ${number(v)}`).join(", ") || "—";

function downloadBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.click();
  URL.revokeObjectURL(url);
}

export default function DataHealth({go}:{go?:(page:any)=>void}={}) {
  const [data, setData] = useState<Health>();
  const [quality, setQuality] = useState<DataQuality>();
  const [error, setError] = useState("");
  const [qualityError, setQualityError] = useState("");
  const [busy, setBusy] = useState(false);
  const [exporting, setExporting] = useState<"json" | "csv" | "">("");
  const [syncBusy, setSyncBusy] = useState(false);
  const [syncMessage, setSyncMessage] = useState("");
  const [syncMessageAlert, setSyncMessageAlert] = useState(false);
  const [syncStale, setSyncStale] = useState(false);
  const requests = useLatestRequest();

  async function load(clearSyncStale = false) {
    if (supabaseOnline) return;
    const request = requests.start();
    setBusy(true);
    try {
      const [healthResult, qualityResult] = await Promise.allSettled([
        eyeApi<Health>("/data-health", { signal: request.signal }),
        eyeApi<DataQuality>("/data-quality", { signal: request.signal }),
      ]);
      // Una risposta vecchia non deve sovrascrivere refresh più recenti.
      if (!request.current()) return;
      if (healthResult.status === "fulfilled") {
        setData(healthResult.value);
        setError("");
      } else {
        // Conserva l'ultimo dato valido: l'errore viene mostrato come stale.
        setError(healthResult.reason instanceof Error ? healthResult.reason.message : "Salute dati non disponibile");
      }
      if (qualityResult.status === "fulfilled") {
        setQuality(qualityResult.value);
        setQualityError("");
        // Stale si azzera solo con shape sync valida: una risposta incoerente
        // non deve riabilitare le azioni.
        if (clearSyncStale && identitySyncValid(qualityResult.value.central_identity_sync)) {
          setSyncStale(false);
        }
      } else {
        // Non cancellare l'ultimo report valido se il refresh fallisce.
        setQualityError(
          qualityResult.reason instanceof Error
            ? qualityResult.reason.message
            : "Diagnostica qualità dati non disponibile",
        );
      }
    } finally {
      if (request.current()) setBusy(false);
    }
  }

  async function exportQuality(format: "json" | "csv") {
    if (supabaseOnline) { setQualityError("Export qualità dati non disponibile nella versione online: usa l’app locale."); return; }
    const exportReason = identitySyncExportReason(quality?.central_identity_sync, syncStale);
    if (exportReason) { setQualityError(exportReason); return; }
    setExporting(format);
    setQualityError("");
    try {
      const blob = await eyeBlob(`/data-quality/export?format=${format}`,
        { signal: AbortSignal.timeout(60_000) });
      downloadBlob(blob, `eye-supremo-qualita-dati.${format}`);
    } catch (e) {
      setQualityError(e instanceof Error ? e.message : "Export non riuscito");
    } finally {
      setExporting("");
    }
  }

  async function identitySyncAction(kind: "shadow" | "on" | "off" | "push" | "retry" | "pull") {
    if (syncBusy || busy) return;
    if ((kind === "shadow" || kind === "off") && quality?.central_identity_sync?.mode === "on" &&
        !window.confirm(kind === "shadow"
          ? "Passare da on a shadow? La cattura/push si ferma; outbox resta in pausa."
          : "Spegnere la sync identità? Outbox resta in pausa, comportamento legacy.")) return;
    if (kind === "on" && !window.confirm(
      "Confermi che questo è il PC primario Eye Supremo? Snapshot in outbox, " +
      "nessun invio finché non premi Push; il Pull C3 applica i change " +
      "centrali solo quando lo premi. Da C4 i conflitti si risolvono solo " +
      "dalla coda conflitti, con anteprima obbligatoria; le asserzioni " +
      "riga C6 restano non attive.")) return;
    const invokingId = document.activeElement instanceof HTMLElement
      ? document.activeElement.id : "";
    setSyncBusy(true); setSyncMessage(""); setSyncMessageAlert(false);
    try {
      let result: any;
      if (kind === "pull") {
        result = await eyeApi("/product-identity/sync/pull", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
          signal: AbortSignal.timeout(180_000) });
      } else if (kind === "push") {
        result = await eyeApi("/product-identity/sync/push",
          { method: "POST", signal: AbortSignal.timeout(180_000) });
      } else if (kind === "retry") {
        result = await eyeApi("/product-identity/sync/retry-dead-letter",
          { method: "POST", signal: AbortSignal.timeout(60_000) });
      } else {
        result = await eyeApi("/product-identity/sync/mode", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ mode: kind, confirm_primary: kind === "on" }),
          signal: AbortSignal.timeout(60_000),
        });
      }
      const valid = identitySyncActionValid(kind, result);
      setSyncMessage(identitySyncActionMessage(kind, result));
      setSyncMessageAlert(identitySyncActionAlert(kind, result));
      if (valid) {
        await load(true);
      } else {
        // Risposta incoerente: non azzerare stale, azioni restano bloccate
        // (tranne spegnimento) finché un refresh valido non lo conferma.
        setSyncStale(true);
        await load();
      }
    } catch (e) {
      setSyncMessage(e instanceof Error && e.name === "TimeoutError"
        ? "Operazione sync identità oltre il tempo massimo: verifica lo stato prima di riprovare."
        : e instanceof Error ? e.message : "Operazione sync identità non riuscita");
      setSyncMessageAlert(true);
      setSyncStale(true);
      await load();
    } finally {
      setSyncBusy(false);
      // Ripristina il focus sul pulsante invocante (disabilitato durante
      // l'azione); se ora è disabilitato, sul messaggio esito.
      window.setTimeout(() => {
        const invoking = invokingId ? document.getElementById(invokingId) : null;
        if (invoking instanceof HTMLButtonElement && !invoking.disabled) {
          invoking.focus();
        } else {
          document.getElementById("identity-sync-message")?.focus();
        }
      }, 0);
    }
  }

  useEffect(() => { load(); }, []);
  if (supabaseOnline) {
    return <><PageHeader title="Salute dati" subtitle="Controllo trasparente dell’archivio locale, degli import e della sincronizzazione" /><section className="panel" role="status"><Empty title="Salute dati non disponibile online" text="Diagnostica ed export leggono l’archivio locale: apri Eye Supremo sul PC locale." /></section></>;
  }
  if (error && !data) {
    return <section className="panel" role="alert"><p>{error}</p><button className="primary-btn" onClick={() => load(true)}>Riprova</button></section>;
  }
  if (!data) return <Loading />;

  const local = data.local_records;
  const reconciliationOutside = quality
    ? quality.invoices.reconciliation.header.outside_tolerance +
      quality.invoices.reconciliation.rows.outside_tolerance
    : 0;
  const duplicateGroups = quality
    ? quality.suspected_duplicates.same_file_hash.groups +
      quality.suspected_duplicates.same_supplier_number_date_total.groups
    : 0;
  const coverage = quality?.product_identity_coverage;
  const coverageVisible = isIdentityVisible(coverage as any);
  const coverageOff = coverage?.mode === "off";
  const coveragePreview = coverage?.mode === "shadow" && isIdentityPreview(coverage as any);
  const coverageQualified = Boolean(coveragePreview && coverage &&
    isQualifiedWouldIncludeIdentity(coverage as any) &&
    (coverage.would_include_rows == null ||
      safeCount(coverage.confirmed_rows) == null ||
      safeCount(coverage.auto_high_rows) == null ||
      safeCount(coverage.would_include_rows) ===
        Number(coverage.confirmed_rows) + Number(coverage.auto_high_rows)));
  const coverageScopeText = coverage
    ? `Ambito conteggi identità: intero archivio locale (stesso ambito export), non pagina/filtri. ${coverageOff ? "Modalità off: anteprima diagnostica dichiarata, numeri economici legacy invariati." : coveragePreview ? coverageQualified ? "Shadow: would-include qualificato confirmed/auto_high, non applicato." : "Shadow: would-include dichiarato ma non qualificato/coerente, da verificare e non applicato." : "Modalità attiva: solo confirmed/auto_high applicati sono inclusi."}`
    : "";

  const syncStatus = quality?.central_identity_sync;
  const syncValid = identitySyncValid(syncStatus);
  const syncExportReason = quality
    ? identitySyncExportReason(syncStatus, syncStale) : "";
  const syncOutbox = syncStatus?.outbox;
  const syncCommonReason = syncBusy || busy
    ? "Operazione o aggiornamento in corso: attendi la fine."
    : syncStale ? "Stato potenzialmente stale: aggiorna prima di altre azioni." : "";
  const syncPushReason = syncCommonReason ||
    (syncStatus?.mode === "off" ? "Sync spenta: attiva shadow o on prima del push."
      : syncStatus?.device_secret_configured === false
        ? "Segreto dispositivo assente: riattiva shadow/on per generarlo."
        : syncStatus?.mode === "on" && !syncStatus?.primary_confirmed
          ? "Push disponibile solo sul PC primario confermato."
          : !syncStatus?.device_id ? "Dispositivo locale non registrato: riattiva shadow/on." : "");
  const syncRetryReason = syncCommonReason ||
    (syncStatus?.mode !== "on" ? "Retry disponibile solo in modalità on."
      : !syncStatus?.primary_confirmed
        ? "Retry disponibile solo sul PC primario confermato."
        : !(syncOutbox?.dead_letter) ? "Nessuna dead-letter da riprovare." : "");
  const syncPullReason = syncCommonReason ||
    (syncStatus?.mode === "off" ? "Sync spenta: attiva shadow o on prima del pull."
      : syncStatus?.device_secret_configured === false
        ? "Segreto dispositivo assente: riattiva shadow/on per generarlo."
        : !syncStatus?.device_id ? "Dispositivo locale non registrato: riattiva shadow/on." : "");
  const syncOffReason = syncBusy
    ? "Operazione sync in corso: attendi la fine."
    : syncStatus?.mode === "off" ? "Sync già spenta." : "";

  return <>
    <PageHeader title="Salute dati" subtitle="Controllo trasparente dell’archivio locale, degli import e della sincronizzazione">
      <button className="secondary-btn" onClick={() => load(true)} disabled={busy || syncBusy}><RefreshCw size={15} />{busy ? "Aggiornamento…" : "Aggiorna"}</button>
    </PageHeader>
    {error && <p className="data-quality-error" role="alert">Aggiornamento Salute dati non riuscito: mostro gli ultimi dati validi. {error}</p>}

    <section className="data-health-grid">
      <article className="kpi"><Database /><div><span>Record locali</span><strong>{number(local.total)}</strong><small>fatture, righe, prodotti, fornitori e recensioni valide</small></div></article>
      <article className="kpi"><CheckCircle2 /><div><span>Record sincronizzati</span><strong>{number(data.synchronized.total)}</strong><small>{data.synchronized.reviews} recensioni · {data.synchronized.invoices} fatture</small></div></article>
      <article className="kpi"><HardDrive /><div><span>Coda locale</span><strong>{data.sync.queued}</strong><small>{data.sync.supabase_configured ? "in attesa o da verificare" : "Supabase non indispensabile"}</small></div></article>
      <article className="kpi"><AlertTriangle /><div><span>Errori import / conflitti</span><strong>{data.imports.errors} / {data.sync.conflicts}</strong><small>richiedono controllo</small></div></article>
    </section>

    <section className="panel data-quality-panel">
      <div className="panel-title data-quality-title">
        <div>
          <h2>Diagnostica qualità dati</h2>
          <p className="health-note">
            Fotografia in sola lettura dell’archivio locale. Non corregge, non sincronizza e non invia dati all’esterno.
            {quality && <> Generata il {when(quality.generated_at)} in {number(Math.round(quality.duration_ms))} ms.</>}
            {" "}Export rigenera una nuova fotografia backend (può differire dal pannello se i dati cambiano nel frattempo). Ambito export JSON/CSV backend: intero archivio locale, senza filtri frontend; conteggi identità aggregati sullo stesso intero ambito. Limiti dichiarati: fornitori fino a 100 ed esempi limitati/troncati segnalati, conteggi completi.
            {syncExportReason && <>{" "}<span id="identity-sync-export-reason">{syncExportReason}</span></>}
          </p>
        </div>
        <div className="button-row">
          <button className="secondary-btn" disabled={!quality || Boolean(exporting) || syncBusy || Boolean(syncExportReason)} aria-describedby={syncExportReason ? "identity-sync-export-reason" : undefined} onClick={() => exportQuality("json")}>
            <Download size={15} />{exporting === "json" ? "Preparazione…" : "Export JSON"}
          </button>
          <button className="secondary-btn" disabled={!quality || Boolean(exporting) || syncBusy || Boolean(syncExportReason)} aria-describedby={syncExportReason ? "identity-sync-export-reason" : undefined} onClick={() => exportQuality("csv")}>
            <Download size={15} />{exporting === "csv" ? "Preparazione…" : "Export CSV"}
          </button>
        </div>
      </div>

      {qualityError && <p className="data-quality-error" role="alert">{qualityError}</p>}
      {!quality && !qualityError && <Loading />}
      {quality && <>
        <section className="data-health-grid data-quality-kpis">
          <article className="kpi"><div><span>{coverageVisible ? (coveragePreview ? coverageQualified ? "Identità che sarebbe affidabile" : "Anteprima identità dichiarata · da verificare" : "Identità affidabile inclusa") : "Righe con product_id · legacy"}</span><strong>{coverageVisible && coverage?.reliable_percent_rows != null ? percent(coverage.reliable_percent_rows) : percent(quality.product_identity.with_product_id.percent_rows)}</strong><small>{coverageVisible && coverage ? `${coveragePreview ? coverageQualified ? "includerebbe" : "would-include dichiarato" : "incluse"} ${number(coveragePreview ? coverage.would_include_rows ?? coverage.included_rows : coverage.included_rows)} righe confermate/automatiche ${coveragePreview ? "in anteprima, non applicate" : "applicate"} · suggerite/proposte escluse · ${euro(coverage.included_absolute_spend_eur)} · ${identityModeLabel(coverage.mode)}` : `${number(quality.product_identity.with_product_id.rows)} su ${number(quality.product_identity.total_product_rows)} righe · comportamento legacy`}</small></div></article>
          <article className="kpi"><div><span>Senza product_id</span><strong>{number(quality.product_identity.without_product_id.rows)}</strong><small>{percent(quality.product_identity.without_product_id.percent_rows)} delle righe · {euro(quality.product_identity.without_product_id.spend_eur)}</small></div></article>
          <article className="kpi"><div><span>Prezzo normalizzato presente</span><strong>{percent(quality.normalized_prices.stored_present.percent_rows)}</strong><small>{number(quality.normalized_prices.stored_present.rows)} righe · mancano {number(quality.normalized_prices.stored_missing_or_zero.rows)}</small></div></article>
          <article className="kpi"><div><span>Fatture da verificare</span><strong>{number(quality.invoices.attention.distinct_invoices_to_verify)}</strong><small>fatture distinte, senza doppi conteggi · dettaglio segnali: {number(reconciliationOutside)} quadrature fuori tolleranza · {number(duplicateGroups)} gruppi duplicati sospetti · {number(quality.invoices.without_rows)} senza righe</small></div></article>
        </section>

        <section className="dashboard-grid data-health-columns">
          <article className="panel">
            <div className="panel-title"><h2>Identità prodotti</h2>{go&&coverageVisible&&<button className="secondary-btn" onClick={()=>go("product-review")}>Apri Da verificare</button>}<Status tone={coverageVisible ? identityTone(coverage as any) : "ok"}>{coverage ? identityModeLabel(coverage.mode) : `${percent(quality.product_identity.with_product_id.percent_rows)} collegato`}</Status></div>{(coverageVisible || coverageOff) && <p className="health-note" role="status" aria-live="polite">{coverageScopeText} {identitySummaryText(coverage as any)}{excludedSummaryText(coverage as any) ? ` · ${excludedSummaryText(coverage as any)}` : ""}</p>}
            <div className="health-list">
              <div><span>Righe prodotto</span><b>{number(quality.product_identity.total_product_rows)}</b></div>
              <div><span>Spesa righe prodotto</span><b>{euro(quality.product_identity.total_product_spend_eur)}</b></div>
              <div><span>Descrizioni originali distinte</span><b>{number(quality.descriptions.distinct_original_descriptions)}</b></div>
              <div><span>Descrizioni normalizzate distinte</span><b>{number(quality.descriptions.distinct_normalized_descriptions)}</b></div>
              <div><span>Prodotti canonici</span><b>{number(quality.descriptions.canonical_products)}</b></div>
              <div><span>Canonici citati dalle righe</span><b>{number(quality.descriptions.canonical_products_referenced_by_product_rows)}</b></div>
              <div><span>Canonici non citati</span><b>{number(quality.descriptions.canonical_products_not_referenced_by_product_rows)}</b></div>
              <div><span>Alias confermati / totali</span><b>{number(quality.aliases.confirmed)} / {number(quality.aliases.total)}</b></div>
              <div><span>Alias non confermati</span><b>{number(quality.aliases.unconfirmed)}</b></div>
              <div><span>Prodotti senza alias</span><b>{number(quality.aliases.products_without_aliases)}</b></div>
              {(coverageVisible || coverageOff) && quality.product_identity_coverage && <>
                <div><span>{coverageOff ? "Righe confermate in anteprima dichiarata (off, non applicate)" : coveragePreview ? coverageQualified ? "Righe confermate che includerebbe" : "Righe confermate dichiarate in anteprima · da verificare" : "Righe confermate incluse"}</span><b>{number(quality.product_identity_coverage.confirmed_rows)}</b></div>
                <div><span>{coverageOff ? "Righe automatiche in anteprima dichiarata (off, non applicate)" : coveragePreview ? coverageQualified ? "Righe automatiche che includerebbe (non applicate)" : "Righe automatiche dichiarate in anteprima · da verificare" : "Righe automatiche applicate incluse"}</span><b>{number(quality.product_identity_coverage.auto_high_rows)}</b></div>
                {(coverage?.suggested_rows ?? coverage?.proposed_rows ?? coverage?.suggested_auto_high_rows) != null && <div><span>Righe suggerite/proposte escluse</span><b>{number(coverage?.suggested_rows ?? coverage?.proposed_rows ?? coverage?.suggested_auto_high_rows ?? 0)}</b></div>}
                {(coveragePreview || coverageOff) && coverage?.would_include_rows != null && <div><span>{coverageQualified || coverageOff ? "Righe che includerebbe se attivata (would-include, non applicate)" : "Righe would-include dichiarate ma non qualificate (non applicate)"}</span><b>{number(coverage.would_include_rows)}</b></div>}
                {(coveragePreview || coverageOff) && coverage?.would_exclude_rows != null && <div><span>Righe che escluderebbe se attivata (non applicate)</span><b>{number(coverage.would_exclude_rows)}</b></div>}
                <div><span>{identityExcludedHeading(coverage as any)}</span><b>{number(coveragePreview ? quality.product_identity_coverage.would_exclude_rows ?? quality.product_identity_coverage.excluded_rows : quality.product_identity_coverage.excluded_rows)} · {euro(quality.product_identity_coverage.excluded_absolute_spend_eur)}</b></div>
                {coverage?.coverage_basis && <div><span>Base copertura identità</span><b>{coverage.coverage_basis === "would_include_in_on" ? "anteprima would-include, numeri legacy invariati" : coverage.coverage_basis === "included_in_on" ? "incluse in modalità attiva" : coverage.coverage_basis === "preview_would_include_in_on_legacy_applied" ? "anteprima would-include dichiarata, numeri legacy applicati" : italianCodeLabel(coverage.coverage_basis, "base dichiarata dal backend").toLowerCase()}</b></div>}
                {(quality.product_identity_coverage.by_state || []).map(item => <div key={item.state}><span>{identityStateCountLabel(item.state, coverage?.mode)} · intero archivio</span><b>{number(item.rows)} righe · {percent(item.percent_rows)} · {euro(item.absolute_spend_eur)}</b></div>)}
                {excludedSummaryText(quality.product_identity_coverage as any) && <div><span>{coveragePreview ? "Motivi per cui escluderebbe" : "Motivi esclusione"}</span><b>{excludedSummaryText(quality.product_identity_coverage as any)}</b></div>}
                <div><span>Alias per ambito</span><b>{scopeCountsText(quality.product_identity_coverage.aliases?.by_scope)}</b></div>
                <div><span>Alias per stato</span><b>{stateCountsText(quality.product_identity_coverage.aliases?.by_status)}</b></div>
                <div><span>Alias per validità</span><b>{validityCountsText(quality.product_identity_coverage.aliases?.by_validity || quality.product_identity_coverage.aliases?.validity || quality.product_identity_coverage.aliases?.by_validity_status || quality.product_identity_coverage.aliases?.by_validity_state || quality.product_identity_coverage.aliases?.validity_counts)}</b></div>
                {quality.product_identity_coverage.aliases?.by_status_and_validity && <div><span>Alias per stato e validità</span><b>{statusValidityCountsText(quality.product_identity_coverage.aliases.by_status_and_validity)}</b></div>}
                {(quality.product_identity_coverage.aliases?.expired != null || quality.product_identity_coverage.aliases?.future != null || quality.product_identity_coverage.aliases?.superseded != null || quality.product_identity_coverage.aliases?.rejected != null) && <div><span>Alias scaduti/futuri/futuro+scaduto (tutti gli stati, sovrapposizione inclusa); sostituiti/rifiutati</span><b>{number(quality.product_identity_coverage.aliases?.expired || 0)} / {number(quality.product_identity_coverage.aliases?.future || 0)} / {number((quality.product_identity_coverage.aliases as any)?.future_and_expired || 0)}; {number(quality.product_identity_coverage.aliases?.superseded || 0)} / {number(quality.product_identity_coverage.aliases?.rejected || 0)}</b></div>}
                <div><span>Conflitti alias / codice fornitore</span><b>{number(quality.product_identity_coverage.aliases?.conflicts || 0)} / {number(quality.product_identity_coverage.aliases?.supplier_code_conflicts || 0)}</b></div>
                <div><span>Copertura codice articolo</span><b>{percent(quality.product_identity_coverage.supplier_code_coverage?.percent_rows || 0)} · {number(quality.product_identity_coverage.supplier_code_coverage?.rows_with_code || 0)} righe</b></div>
                <div><span>Casi Da verificare aperti/rimandati</span><b>{number((quality.product_identity_coverage.review_items?.by_status.open || 0) + (quality.product_identity_coverage.review_items?.by_status.snoozed || 0))} · {euro(quality.product_identity_coverage.review_items?.open_spend_eur || 0)}</b></div>
                {quality.product_identity_coverage.decisions && <div><span>Decisioni identità (umane/automatiche/attore ignoto; annullamenti sottoinsieme incluso)</span><b>{number(quality.product_identity_coverage.decisions.total)} ({number(quality.product_identity_coverage.decisions.human)}/{number(quality.product_identity_coverage.decisions.automatic)}/{number(quality.product_identity_coverage.decisions.unknown_actor || 0)}; annullamenti {number(quality.product_identity_coverage.decisions.undo)})</b></div>}
                <div><span>Configurazioni / monitoraggio stabili</span><b>{number(quality.product_identity_coverage.configs || 0)} / {number(quality.product_identity_coverage.tracking || 0)}</b></div>
                {quality.product_identity_coverage.products?.by_identity_state && <div><span>Prodotti per stato identità</span><b>{stateCountsText(quality.product_identity_coverage.products.by_identity_state)}</b></div>}
                {quality.product_identity_coverage.products?.by_status && <div><span>Prodotti per stato archivio</span><b>{stateCountsText(quality.product_identity_coverage.products.by_status)}</b></div>}
              </>}
            </div>
          </article>


          <article className="panel">
            <div className="panel-title"><h2>Sincronizzazione identità</h2>
              <Status tone={identitySyncTone(syncStatus)}>
                {identitySyncModeLabel(syncStatus?.mode)}{identitySyncTone(syncStatus) === "warn" ? " — da verificare" : ""}
              </Status>
            </div>
            <p className="health-note">
              {identitySyncSummaryText(syncStatus)}
              {syncValid && syncStatus?.device_name ? ` Dispositivo: ${syncStatus.device_name}.` : ""}
              {syncValid && syncStatus?.last_push?.at && identitySyncDateLabel(syncStatus.last_push.at)
                ? ` Ultimo push: ${identitySyncDateLabel(syncStatus.last_push.at)}.` : ""}
              {" "}Diagnostica generata: {when(quality.generated_at)}.
              {syncStale ? " Stato potenzialmente stale dopo errore o risposta incoerente: aggiorna prima di altre azioni." : ""}
            </p>
            {syncValid ? <>
            <dl className="health-list">
              <div><dt>PC primario</dt><dd>{identitySyncPrimaryLabel(syncStatus)}</dd></div>
              <div><dt>Modalità configurata</dt><dd>{syncStatus?.sync_mode_invalid ? `Invalida (modalità effettiva dichiarata: ${syncStatus.mode})` : "Valida"}</dd></div>
              <div><dt>Verificato sul centrale il</dt><dd>{identitySyncDateLabel(syncStatus?.central_primary_verified_at) || "—"}</dd></div>
              <div><dt>Evidenza verified centrale incoerente</dt><dd>{syncStatus?.central_primary_verified_mismatch ? "Sì — verifica primario centrale non valida" : "No"}</dd></div>
              <div><dt>Dispositivo</dt><dd>{syncStatus?.device_name || "Non dichiarato"}</dd></div>
              <div><dt>Segreto dispositivo locale</dt><dd>{syncStatus?.device_secret_configured ? "Configurato (valore mai mostrato)" : "Non configurato"}</dd></div>
              <div><dt>Outbox in attesa</dt><dd>{number(syncOutbox?.pending || 0)}</dd></div>
              <div><dt>Outbox in invio</dt><dd>{number(syncOutbox?.pushing || 0)}</dd></div>
              <div><dt>Outbox sospesi</dt><dd>{number(syncOutbox?.suspended || 0)}</dd></div>
              <div><dt>Outbox confermati</dt><dd>{number(syncOutbox?.acked || 0)}</dd></div>
              <div><dt>Confermati con conflitto aperto</dt><dd>{number(syncOutbox?.acked_with_conflict || 0)}</dd></div>
              <div><dt>Righe state ackate incoerenti</dt><dd>{number(syncOutbox?.acked_state_incoherent || 0)}</dd></div>
              <div><dt>Base state incoerenti</dt><dd>{syncOutbox?.acked_state_incoherent_basis || "—"}</dd></div>
              <div><dt>Conflitti</dt><dd>{number(syncOutbox?.conflict || 0)}</dd></div>
              <div><dt>Dead-letter</dt><dd>{number(syncOutbox?.dead_letter || 0)}</dd></div>
              <div><dt>Stato outbox sconosciuto</dt><dd>{number(syncOutbox?.unknown_status || 0)}</dd></div>
              <div><dt>In attesa per entità</dt><dd>{syncEntityCounts(syncOutbox?.pending_by_entity)}</dd></div>
              <div><dt>In invio per entità</dt><dd>{syncEntityCounts(syncOutbox?.pushing_by_entity)}</dd></div>
              <div><dt>Sospesi per entità</dt><dd>{syncEntityCounts(syncOutbox?.suspended_by_entity)}</dd></div>
              <div><dt>Conflitti per entità</dt><dd>{syncEntityCounts(syncOutbox?.conflict_by_entity)}</dd></div>
              <div><dt>Dead-letter per entità</dt><dd>{syncEntityCounts(syncOutbox?.dead_letter_by_entity)}</dd></div>
              <div><dt>Codici errore outbox</dt><dd>{syncCodeCounts(syncOutbox?.error_codes)}</dd></div>
              <div><dt>Assegnati non risolti</dt><dd>{number(syncOutbox?.assigned_unresolved || 0)}</dd></div>
              <div><dt>Counter minimo assegnato</dt><dd>{syncOutbox?.min_assigned_shipping_counter == null ? "—" : number(syncOutbox.min_assigned_shipping_counter)}</dd></div>
              <div><dt>Esito ignoto assegnato</dt><dd>{number(syncOutbox?.unknown_outcome_assigned || 0)}</dd></div>
              <div><dt>Conflitti recuperabili</dt><dd>{number(syncOutbox?.recoverable_conflict || 0)}</dd></div>
              <div><dt>Recuperabili al cap tentativi</dt><dd>{number(syncOutbox?.recoverable_cap || 0)}</dd></div>
              <div><dt>Recuperabili in backoff</dt><dd>{number(syncOutbox?.recoverable_backoff || 0)}</dd></div>
              <div><dt>Radici barriera sospese</dt><dd>{number(syncOutbox?.barrier_root_suspended || 0)}</dd></div>
              <div><dt>Tombstone senza payload</dt><dd>{number(syncOutbox?.tombstone_payload_missing || 0)}</dd></div>
              <div><dt>Prodotti distinti senza referente</dt><dd>{number(identitySyncReferenteDistinct(syncStatus) || 0)}</dd></div>
              <div><dt>Base conteggio referente</dt><dd>{identitySyncReferenteBasis(syncStatus) || "—"}</dd></div>
              <div><dt>Eventi con payload/UUID invalido</dt><dd>{number(identitySyncInvalidPayloadEvents(syncStatus) || 0)}</dd></div>
              <div><dt>Base payload invalidi</dt><dd>{syncOutbox?.invalid_payload_events_basis || "—"}</dd></div>
              <div><dt>Base asserzioni riga</dt><dd>{syncStatus?.row_assertions_basis || "—"}</dd></div>
              <div><dt>Base eventi altro dispositivo</dt><dd>{syncStatus?.device_mismatch_basis || "—"}</dd></div>
              <div><dt>Basi legacy non risolto</dt><dd>{syncStatus ? `configurazioni: ${syncStatus.legacy_unresolved_basis.product_configs}; monitoraggio: ${syncStatus.legacy_unresolved_basis.product_tracking}; gruppi: ${syncStatus.legacy_unresolved_basis.product_groups}` : "—"}</dd></div>
              <div><dt>In attesa più vecchio</dt><dd>{identitySyncDateLabel(syncOutbox?.oldest_pending_at) || "—"}</dd></div>
              {syncOutbox?.oldest_pushing_at !== undefined &&
                <div><dt>In invio più vecchio</dt><dd>{identitySyncDateLabel(syncOutbox.oldest_pushing_at) || "—"}</dd></div>}
              <div><dt>Sospeso più vecchio</dt><dd>{identitySyncDateLabel(syncOutbox?.oldest_suspended_at) || "—"}</dd></div>
              <div><dt>Eventi di altro dispositivo</dt><dd>{number(syncStatus?.device_mismatch_events || 0)}</dd></div>
              <div><dt>Legacy configurazioni non risolte</dt><dd>{number(syncStatus?.legacy_unresolved?.product_configs || 0)}</dd></div>
              <div><dt>Legacy monitoraggio non risolto</dt><dd>{number(syncStatus?.legacy_unresolved?.product_tracking || 0)}</dd></div>
              <div><dt>Legacy gruppi totali dichiarati</dt><dd>{number(syncStatus?.legacy_unresolved?.product_groups || 0)}</dd></div>
              <div><dt>Legacy configurazioni invalide</dt><dd>{number(syncStatus?.legacy_invalid?.product_configs || 0)}</dd></div>
              <div><dt>Legacy monitoraggio invalido</dt><dd>{number(syncStatus?.legacy_invalid?.product_tracking || 0)}</dd></div>
              <div><dt>Legacy gruppi invalidi</dt><dd>{number(syncStatus?.legacy_invalid?.product_groups || 0)}</dd></div>
              <div><dt>Counter spedizione invalidi</dt><dd>{number(syncOutbox?.invalid_shipping_counter_events || 0)}</dd></div>
              <div><dt>Counter spedizione duplicati</dt><dd>{number(syncOutbox?.duplicate_shipping_counter_events || 0)}</dd></div>
              <div><dt>Decisioni confermate mancanti in locale</dt><dd>{number(syncStatus?.acked_decisions_missing_local || 0)}</dd></div>
              <div><dt>Asserzioni riga affidabili (C6)</dt><dd>{number(syncStatus?.row_assertions_suspended_until_c6 || 0)}</dd></div>
              <div><dt>Ultimo push</dt><dd>{syncStatus?.last_push
                ? `${identitySyncDateLabel(syncStatus.last_push.at) || "data non dichiarata"} · ${syncStatus.last_push.ok ? "riuscito" : "non riuscito"}${syncStatus.last_push.code ? ` (${syncStatus.last_push.code})` : ""}`
                : "Mai rilevato"}</dd></div>
              <div><dt>Ultimo controllo shadow</dt><dd>{syncStatus?.last_shadow
                ? `${identitySyncDateLabel(syncStatus.last_shadow.at) || "data non dichiarata"} · ${identitySyncLastShadowLabel(syncStatus.last_shadow)} · controllati ${syncStatus.last_shadow.events_checked}/${syncStatus.last_shadow.events} eventi · batch ${syncStatus.last_shadow.batches_completed}/${syncStatus.last_shadow.batches} · accettabili ${syncStatus.last_shadow.accepted}, duplicati ${syncStatus.last_shadow.duplicate}, conflitti ${syncStatus.last_shadow.conflict}, conflitti aperti (sottoinsieme) ${syncStatus.last_shadow.conflict_opened}, rifiutati ${syncStatus.last_shadow.rejected} · saltati limite ${syncStatus.last_shadow.skipped_limit}, sospesi ${syncStatus.last_shadow.skipped_suspended}, dipendenze ${syncStatus.last_shadow.skipped_dependency}, actor diversi ${syncStatus.last_shadow.skipped_actor_mismatch}, già ackati identici ${syncStatus.last_shadow.skipped_acked_identical} · dry-run, nessuna scrittura centrale`
                : "Mai rilevato"}</dd></div>
              {syncStatus?.last_shadow &&
                <div><dt>Codici ultimo controllo shadow</dt><dd>{syncCodeCounts(syncStatus.last_shadow.codes)}</dd></div>}
              <div><dt>Cursore pull C3</dt><dd>{number(syncStatus?.pull?.cursor || 0)}</dd></div>
              <div><dt>Inbox pull (applicati/duplicati/propri/conflitti)</dt><dd>{number(syncStatus?.pull?.inbox?.applied || 0)} / {number(syncStatus?.pull?.inbox?.duplicate || 0)} / {number(syncStatus?.pull?.inbox?.skipped_own || 0)} / {number(syncStatus?.pull?.inbox?.conflict || 0)}</dd></div>
              <div><dt>Mappa UUID pull</dt><dd>{number(syncStatus?.pull?.uuid_map_entries || 0)} voci</dd></div>
              <div><dt>Ultimo pull</dt><dd>{syncStatus?.pull?.last_pull
                ? `${identitySyncDateLabel(syncStatus.pull.last_pull.at as string) || "data non dichiarata"} · ${syncStatus.pull.last_pull.mode} · letti ${number((syncStatus.pull.last_pull.pulled as number) || 0)}, applicati ${number((syncStatus.pull.last_pull.applied as number) || 0)}, conflitti ${number((syncStatus.pull.last_pull.conflict as number) || 0)}${syncStatus.pull.last_pull.incomplete ? " · incompleto" : ""}${syncStatus.pull.last_pull.blocked ? ` · bloccato (${syncStatus.pull.last_pull.error_code || "codice non dichiarato"})` : ""}`
                : "Mai rilevato"}</dd></div>
            </dl>
            <p className="health-note" id="identity-sync-action-reasons">Push richiede shadow oppure on sul PC primario confermato e segreto dispositivo. Pull richiede shadow (solo confronto) oppure on (applica e avanza il cursore) e segreto dispositivo. Retry richiede on, primario e dead-letter. Passare a shadow/off ferma cattura e push.</p>
            <div className="button-row" aria-busy={syncBusy} aria-describedby="identity-sync-action-reasons">
              <span className="identity-sync-action">
                <button id="identity-sync-shadow" className="secondary-btn" disabled={Boolean(syncCommonReason)}
                  aria-describedby={syncCommonReason ? "identity-sync-shadow-reason" : undefined}
                  onClick={() => identitySyncAction("shadow")}>{syncStatus?.mode === "on" ? "Passa a shadow" : "Attiva shadow"}</button>
                {syncCommonReason && <small id="identity-sync-shadow-reason">{syncCommonReason}</small>}
              </span>
              <span className="identity-sync-action">
                <button id="identity-sync-on" className="secondary-btn" disabled={Boolean(syncCommonReason)}
                  aria-describedby={syncCommonReason ? "identity-sync-on-reason" : undefined}
                  onClick={() => identitySyncAction("on")}>Conferma primario e attiva outbox</button>
                {syncCommonReason && <small id="identity-sync-on-reason">{syncCommonReason}</small>}
              </span>
              <span className="identity-sync-action">
                <button id="identity-sync-push" className="secondary-btn" disabled={Boolean(syncPushReason)}
                  aria-describedby={syncPushReason ? "identity-sync-push-reason" : undefined}
                  onClick={() => identitySyncAction("push")}>{syncStatus?.mode === "shadow" ? "Controlla shadow" : "Push identità"}</button>
                {syncPushReason && <small id="identity-sync-push-reason">{syncPushReason}</small>}
              </span>
              <span className="identity-sync-action">
                <button id="identity-sync-pull" className="secondary-btn" disabled={Boolean(syncPullReason)}
                  aria-describedby={syncPullReason ? "identity-sync-pull-reason" : undefined}
                  onClick={() => identitySyncAction("pull")}>{syncStatus?.mode === "shadow" ? "Confronta pull" : "Pull dal centrale"}</button>
                {syncPullReason && <small id="identity-sync-pull-reason">{syncPullReason}</small>}
              </span>
              <span className="identity-sync-action">
                <button id="identity-sync-retry" className="secondary-btn" disabled={Boolean(syncRetryReason)}
                  aria-describedby={syncRetryReason ? "identity-sync-retry-reason" : undefined}
                  onClick={() => identitySyncAction("retry")}>Riprova dead-letter</button>
                {syncRetryReason && <small id="identity-sync-retry-reason">{syncRetryReason}</small>}
              </span>
              <span className="identity-sync-action">
                <button id="identity-sync-off" className="secondary-btn" disabled={Boolean(syncOffReason)}
                  aria-describedby={syncOffReason ? "identity-sync-off-reason" : undefined}
                  onClick={() => identitySyncAction("off")}>Spegni sync</button>
                {syncOffReason && <small id="identity-sync-off-reason">{syncOffReason}</small>}
              </span>
            </div>
            </> : <><p className="health-note" role="alert">Stato sync non dichiarato o conteggi incoerenti: azioni disabilitate finché il backend non restituisce la shape completa. Puoi comunque spegnere la sync.</p>
            <div className="button-row"><span className="identity-sync-action">
              <button id="identity-sync-off" className="secondary-btn" disabled={syncBusy || busy || syncStatus?.mode === "off"}
                aria-describedby={syncBusy || busy || syncStatus?.mode === "off" ? "identity-sync-off-reason" : undefined}
                onClick={() => identitySyncAction("off")}>Spegni sync</button>
              {(syncBusy || busy || syncStatus?.mode === "off") && <small id="identity-sync-off-reason">{syncStatus?.mode === "off" ? "Sync già spenta." : "Operazione o aggiornamento in corso: attendi la fine."}</small>}
            </span></div></>}
            <p className="health-note" id="identity-sync-message" tabIndex={-1}
              role="status" aria-live="polite">
              {syncBusy ? "Operazione sync identità in corso…" :
                syncMessageAlert ? "" : syncMessage}
            </p>
            <p className="health-note" role="alert" aria-live="assertive">
              {!syncBusy && syncMessageAlert ? syncMessage : ""}
            </p>
          </article>

          <IdentityConflictsPanel mode={syncStatus?.mode || "off"} />

          {syncValid && syncStatus ? <IdentityBootstrapPanel status={syncStatus} /> : null}

          <article className="panel">
            <div className="panel-title"><h2>Prezzi normalizzati</h2><Status tone={quality.normalized_prices.stored_missing_or_zero.rows ? "warn" : "ok"}>{percent(quality.normalized_prices.stored_present.percent_rows)} presente</Status></div>
            <div className="table-wrap data-quality-table-wrap" tabIndex={0} role="region" aria-label="Tabella Salute dati scorrevole">
              <table className="data-quality-table">
                <thead><tr><th scope="col">Classificazione ricalcolata</th><th scope="col">Righe</th><th scope="col">Quota</th><th scope="col">Spesa assoluta</th></tr></thead>
                <tbody>
                  {quality.normalized_prices.classification.map(item => (
                    <tr key={item.classification}>
                      <td>{classificationLabel(item.classification)}</td>
                      <td>{number(item.rows)}</td>
                      <td>{percent(item.percent_rows)}</td>
                      <td>{euro(item.absolute_spend_eur)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="health-note">{quality.normalized_prices.note}</p>
            <p className="health-note">
              Basi: {quality.normalized_prices.recalculated_basis.map(item => `${basisLabel(item.basis)} ${number(item.rows)}`).join(" · ") || "nessuna"}.
              Unità salvate: {quality.normalized_prices.by_stored_unit.map(item => `${item.unit} ${number(item.rows)}`).join(" · ") || "nessuna"}.
            </p>
            <p className="health-note">
              Prezzi normalizzati negativi: {number(quality.normalized_prices.stored_negative.rows)} righe.
              Confidence righe: {quality.normalized_prices.row_confidence.map(item => `${confidenceLabel(item.band)} ${number(item.rows)}`).join(" · ")}.
            </p>
          </article>
        </section>

        <section className="dashboard-grid data-health-columns">
          <article className="panel">
            <div className="panel-title"><h2>Policy delle righe</h2><span>{number(quality.row_policies.total_rows)} righe</span></div>
            <div className="table-wrap data-quality-table-wrap" tabIndex={0} role="region" aria-label="Tabella Salute dati scorrevole">
              <table className="data-quality-table">
                <thead><tr><th scope="col">Stato</th><th scope="col">Righe</th><th scope="col">Quota</th><th scope="col">Spesa</th><th scope="col">Revisionate</th></tr></thead>
                <tbody>
                  {quality.row_policies.statuses.map(item => (
                    <tr key={item.status}>
                      <td>{policyLabel(item.status)}</td>
                      <td>{number(item.rows)}</td>
                      <td>{percent(item.percent_rows)}</td>
                      <td>{euro(item.spend_eur)}</td>
                      <td>{number(item.manually_reviewed_rows)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {quality.row_policies.reasons.length > 0 && <p className="health-note">
              Motivazioni: {quality.row_policies.reasons.slice(0, 8).map(item => `${item.reason} (${number(item.rows)})`).join(" · ")}
              {quality.row_policies.reasons.length > 8 ? " · altre nell’export" : ""}
            </p>}
          </article>

          <article className="panel">
            <div className="panel-title"><h2>Fatture, alert e duplicati sospetti</h2><Status tone={reconciliationOutside || duplicateGroups ? "warn" : "ok"}>{reconciliationOutside || duplicateGroups ? "Da verificare" : "Nessun segnale"}</Status></div>
            <div className="health-list">
              <div><span>Fatture totali / senza righe</span><b>{number(quality.invoices.total_invoices)} / {number(quality.invoices.without_rows)}</b></div>
              <div><span>Quadratura testata fuori tolleranza</span><b>{number(quality.invoices.reconciliation.header.outside_tolerance)} su {number(quality.invoices.reconciliation.header.checked)}</b></div>
              <div><span>Quadratura righe fuori tolleranza</span><b>{number(quality.invoices.reconciliation.rows.outside_tolerance)} su {number(quality.invoices.reconciliation.rows.checked)}</b></div>
              <div><span>Alert non letti / non risolti</span><b>{number(quality.alerts.unread)} / {number(quality.alerts.unresolved)}</b></div>
              <div><span>Stesso hash file</span><b>{number(quality.suspected_duplicates.same_file_hash.groups)} gruppi</b></div>
              <div><span>Stesso fornitore, numero, data e totale</span><b>{number(quality.suspected_duplicates.same_supplier_number_date_total.groups)} gruppi</b></div>
            </div>
            <p className="health-note">
              Tolleranze: testata {euro(quality.invoices.reconciliation.header.tolerance_eur)}, righe {euro(quality.invoices.reconciliation.rows.tolerance_eur)}.
              {" "}{quality.suspected_duplicates.note}
            </p>
            {quality.invoices.reconciliation.examples_outside_tolerance.length > 0 && (
              <div className="table-wrap data-quality-table-wrap" tabIndex={0} role="region" aria-label="Tabella Salute dati scorrevole">
                <table className="data-quality-table">
                  <thead><tr><th scope="col">Esempio fuori tolleranza</th><th scope="col">Data</th><th scope="col">Differenza</th></tr></thead>
                  <tbody>
                    {quality.invoices.reconciliation.examples_outside_tolerance.slice(0, 8).map((item, index) => (
                      <tr key={`${item.check}-${item.invoice_id}-${index}`}>
                        <td>{item.supplier} · {item.invoice_number}</td>
                        <td>{item.invoice_date || "—"}</td>
                        <td>{euro(item.difference_eur)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </article>
        </section>

        <section className="dashboard-grid data-health-columns">
          <article className="panel">
            <div className="panel-title"><h2>Copertura per periodo</h2><span>{number(quality.coverage.by_period.length)} mesi</span></div>
            <div className="table-wrap data-quality-table-wrap data-quality-scroll" tabIndex={0} role="region" aria-label="Tabella Salute dati scorrevole">
              <table className="data-quality-table">
                <thead><tr><th scope="col">Periodo</th><th scope="col">Fatture</th><th scope="col">Righe prodotto</th><th scope="col">Totale fatture</th><th scope="col">Spesa prodotto</th></tr></thead>
                <tbody>
                  {[...quality.coverage.by_period].reverse().slice(0, 24).map(item => (
                    <tr key={item.period}>
                      <td>{item.period}</td>
                      <td>{number(item.invoices)}</td>
                      <td>{number(item.product_rows)}</td>
                      <td>{euro(item.invoice_total_eur)}</td>
                      <td>{euro(item.product_spend_eur)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            {quality.coverage.by_period.length > 24 && <p className="health-note">In pagina gli ultimi 24 mesi; l’export contiene tutto lo storico.</p>}
          </article>

          <article className="panel">
            <div className="panel-title"><h2>Destinazione hotel</h2><span>Archivio unico Apice</span></div>
            <div className="table-wrap data-quality-table-wrap" tabIndex={0} role="region" aria-label="Tabella Salute dati scorrevole">
              <table className="data-quality-table">
                <thead><tr><th scope="col">Destinazione</th><th scope="col">Fatture</th><th scope="col">Righe prodotto</th><th scope="col">Spesa prodotto</th></tr></thead>
                <tbody>
                  {quality.coverage.by_hotel_destination.map(item => (
                    <tr key={item.hotel_code || "unassigned"}>
                      <td>{item.hotel}</td>
                      <td>{number(item.invoices)}</td>
                      <td>{number(item.product_rows)}</td>
                      <td>{euro(item.product_spend_eur)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <p className="health-note">La destinazione è facoltativa: le fatture non assegnate restano nell’archivio unico.</p>
          </article>
        </section>

        <section className="panel">
          <div className="panel-title">
            <h2>Copertura fornitori</h2>
            <span>{number(Math.min(20, quality.coverage.by_supplier.length))} di {number(quality.coverage.suppliers_total)} in pagina</span>
          </div>
          <div className="table-wrap data-quality-table-wrap data-quality-scroll" tabIndex={0} role="region" aria-label="Tabella Salute dati scorrevole">
            <table className="data-quality-table">
              <thead><tr><th scope="col">Fornitore</th><th scope="col">Fatture</th><th scope="col">Righe prodotto</th><th scope="col">Prima fattura</th><th scope="col">Ultima fattura</th><th scope="col">Spesa prodotto</th></tr></thead>
              <tbody>
                {quality.coverage.by_supplier.slice(0, 20).map(item => (
                  <tr key={item.supplier_id}>
                    <td>{item.supplier}</td>
                    <td>{number(item.invoices)}</td>
                    <td>{number(item.product_rows)}</td>
                    <td>{item.first_invoice_date || "—"}</td>
                    <td>{item.last_invoice_date || "—"}</td>
                    <td>{euro(item.product_spend_eur)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <p className="health-note">
            Ordinati per spesa prodotto assoluta. L’export contiene fino a 100 fornitori
            {quality.coverage.suppliers_truncated ? " e segnala che l’elenco è troncato" : ""}.
          </p>
        </section>
      </>}
    </section>

    <section className="dashboard-grid data-health-columns">
      <article className="panel"><div className="panel-title"><h2>Archivio locale</h2><Status tone="ok">Fonte PC</Status></div><div className="health-list"><div><span>Fatture</span><b>{local.invoices}</b></div><div><span>Righe fattura</span><b>{local.invoice_rows}</b></div><div><span>Prodotti</span><b>{local.products}</b></div><div><span>Fornitori</span><b>{local.suppliers}</b></div><div><span>Recensioni grezze</span><b>{local.reviews_raw}</b></div><div><span>Recensioni valide</span><b>{local.reviews_valid}</b></div></div></article>
      <article className="panel"><div className="panel-title"><h2>Recensioni da completare</h2><Status tone={data.reviews.without_room || data.reviews.without_rating ? "warn" : "ok"}>{data.reviews.without_room || data.reviews.without_rating ? "Da verificare" : "Completo"}</Status></div><div className="health-list"><div><span>Senza camera</span><b>{data.reviews.without_room}</b></div><div><span>Senza voto</span><b>{data.reviews.without_rating}</b></div></div><p className="health-note">Questi record restano disponibili, ma sono esclusi solo dalle analisi che richiedono quel campo.</p></article>
    </section>
    <section className="dashboard-grid data-health-columns">
      <article className="panel"><div className="panel-title"><h2>Ultimi sync</h2><Status tone={data.sync.supabase_configured ? "ok" : "warn"}>{data.sync.supabase_configured ? "Supabase attivo" : "Solo locale"}</Status></div><div className="health-list"><div><span>Fatture</span><b>{when(data.last_sync.invoices)}</b></div><div><span>Recensioni</span><b>{when(data.last_sync.reviews)}</b></div></div></article>
      <article className="panel"><div className="panel-title"><h2>Ultimi backup</h2><HardDrive size={18} /></div>{data.backups.latest.length ? <div className="health-events">{data.backups.latest.map((item, index) => <div key={`${item.created_at}-${index}`}><b>{when(item.created_at)}</b><span>{item.message}</span></div>)}</div> : <Empty title="Nessun backup registrato" text="Crea il primo backup dalla sezione Impostazioni." />}</article>
    </section>
    <section className="panel"><div className="panel-title"><h2>Errori import recenti{data.imports.errors > data.imports.latest_errors.length ? ` (ultimi ${data.imports.latest_errors.length} di ${data.imports.errors})` : ""}</h2><Status tone={data.imports.errors ? "warn" : "ok"}>{data.imports.errors}</Status></div>{data.imports.latest_errors.length ? <div className="health-events">{data.imports.latest_errors.map((item, index) => <div key={`${item.created_at}-${index}`}><b>{when(item.created_at)}</b><span>{item.message}</span></div>)}</div> : <Empty title="Nessun errore recente" text="Gli import registrati risultano completati." />}</section>
  </>;
}
