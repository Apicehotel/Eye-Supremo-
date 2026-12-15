import { useEffect, useMemo, useRef, useState } from "react";
import { FileText } from "lucide-react";
import { eyeApi, euro, shortDate } from "../lib/api";
import { filterRows, isHighlighted } from "../lib/invoiceRows";
import { registerEscapeHandler } from "../lib/productIdentity";

export type InvoiceRefTarget = { id: string; highlight?: string };

/** Pulsante standard "Apri fattura" da mettere in ogni riga prodotto. */
export function OpenInvoiceButton({ id, highlight, onOpen, label, context }: { id?: string | number | null; highlight?: string; onOpen: (t: InvoiceRefTarget) => void; label?: string; context?: string }) {
  if (id === undefined || id === null || id === "") return <span className="muted" title="Riferimento fattura non disponibile">—</span>;
  return (
    <button
      type="button"
      className="secondary-btn open-invoice-btn"
      title="Apri la fattura di riferimento"
      aria-label={[label ? `Apri fattura ${label}` : "Apri la fattura di riferimento", context, highlight ? `riga ${highlight}` : ""].filter(Boolean).join(", ")}
      onClick={(event) => { event.stopPropagation(); onOpen({ id: String(id), highlight }); }}
    >
      <FileText size={14} /> Apri
    </button>
  );
}

/** Anteprima della fattura di riferimento (locale, cache o archivio centrale) con la riga cercata evidenziata. */
export function InvoiceViewer({ target, onClose }: { target?: InvoiceRefTarget; onClose: () => void }) {
  const [data, setData] = useState<any>();
  const [error, setError] = useState<string>();
  const [filter, setFilter] = useState("");
  const [rowLimit, setRowLimit] = useState(200);
  const onCloseRef = useRef(onClose);
  onCloseRef.current = onClose;
  const firstHit = useRef<HTMLTableRowElement | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);
  const dialogRef = useRef<HTMLElement | null>(null);
  const openerRef = useRef<HTMLElement | null>(null);
  useEffect(() => {
    setFilter("");
    setRowLimit(200);
    setData(undefined);
    setError(undefined);
    if (!target) return;
    let alive = true;
    eyeApi<any>(`/invoice-ref/${encodeURIComponent(target.id)}`)
      .then((value) => { if (alive) setData(value); })
      .catch(() => { if (alive) setError("Fattura non trovata né in locale né in archivio centrale."); });
    return () => { alive = false; };
  }, [target?.id]);
  useEffect(() => {
    if (!target) return;
    const active = document.activeElement as HTMLElement | null;
    if (active && active !== document.body && !dialogRef.current?.contains(active)) {
      openerRef.current = active;
    }
    closeRef.current?.focus();
  }, [target?.id]);
  useEffect(() => {
    if (target) return;
    const opener = openerRef.current;
    if (opener?.isConnected) opener.focus();
    openerRef.current = null;
  }, [target]);
  useEffect(() => {
    if (!target) return;
    // Registrazione stabile per target: re-render/onClose inline non
    // sposta questo dialog sopra livelli nested aperti dopo.
    return registerEscapeHandler(() => onCloseRef.current());
  }, [target]);
  useEffect(() => {
    if (!target) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== "Tab" || !dialogRef.current) return;
      const focusable = [...dialogRef.current.querySelectorAll<HTMLElement>(
        'button, input, select, textarea, a[href], [tabindex]:not([tabindex="-1"])',
      )].filter((el) => !el.hasAttribute("disabled") && el.offsetParent !== null);
      if (!focusable.length) return;
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) {
        event.preventDefault(); last.focus();
      } else if (!event.shiftKey && document.activeElement === last) {
        event.preventDefault(); first.focus();
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [target]);
  const needle = (target?.highlight || "").trim().toLowerCase();
  const isHit = (row: any) => isHighlighted(row, target?.highlight);
  const query = filter.trim().toLowerCase();
  const rows: any[] = useMemo(() => filterRows(data?.rows || [], filter), [data, filter]);
  const hits = useMemo(() => (data?.rows || []).filter(isHit).length, [data, needle]);
  useEffect(() => { firstHit.current?.scrollIntoView({ block: "center" }); }, [data, needle]);
  if (!target) return null;
  let hitMarked = false;
  const sourceLabel = data?.source === "local" ? "archivio locale" : data?.source === "cache" ? "cache del PC" : data?.source === "central" ? "archivio centrale" : "";
  return (
    <>
      <div className="invoice-ref-backdrop" onClick={onClose} />
      <article ref={dialogRef} className="panel detail-panel detail-preview-panel invoice-ref-panel" role="dialog" aria-modal="true" aria-labelledby="invoice-ref-heading">
        <div className="panel-title">
          <h2 id="invoice-ref-heading">Fattura {data?.invoice_number || ""}</h2>
          <button ref={closeRef} className="secondary-btn preview-close" aria-label={`Chiudi fattura ${data?.invoice_number || ""}${data?.supplier_name ? `, fornitore ${data.supplier_name}` : ""}${data?.invoice_date ? `, data ${data.invoice_date}` : ""}`} title="Chiudi" onClick={onClose}>×</button>
        </div>
        {error ? <p role="alert">{error}</p> : !data ? <p className="muted" role="status" aria-live="polite" aria-busy="true">Carico la fattura…</p> : (
          <>
            <p>
              <b>Fornitore:</b> {data.supplier_name || "—"} · <b>Data:</b> {data.invoice_date ? shortDate(data.invoice_date) : "—"} · <b>Totale:</b> {euro(Number(data.total || 0))}
              {data.taxable != null ? <> · <b>Imponibile:</b> {euro(Number(data.taxable))}</> : null}
              {sourceLabel ? <span className="muted"> · fonte: {sourceLabel}</span> : null}
            </p>
            {data.rows?.length ? (
              <>
              <div className="invoice-ref-search">
                <input type="search" value={filter} onChange={(event) => setFilter(event.target.value)} onKeyDown={(event) => { if (event.key === "Escape" && filter) { event.preventDefault(); setFilter(""); } }} placeholder="Cerca nelle righe della fattura…" aria-label="Cerca nelle righe della fattura" />
                <span className="muted" role="status">{query ? `${rows.length} di ${data.rows.length} righe` : `${data.rows.length} righe`}{hits ? ` · ${hits} evidenziat${hits === 1 ? "a" : "e"}` : ""}</span>
              </div>
              <div className="table-wrap">
                <table>
                  <thead><tr><th scope="col">Descrizione</th><th scope="col">Quantità</th><th scope="col">Prezzo unit.</th><th scope="col">Totale riga</th></tr></thead>
                  <tbody>
                    {rows.slice(0, rowLimit).map((row: any, i: number) => {
                      const hit = isHit(row);
                      const ref = hit && !hitMarked ? ((hitMarked = true), firstHit) : undefined;
                      return (
                      <tr key={i} ref={ref} className={hit ? "invoice-ref-hit" : undefined}>
                        <td>{isHit(row) ? <b>{row.original_description || row.normalized_description}</b> : (row.original_description || row.normalized_description || "—")}</td>
                        <td>{row.quantity ?? "—"} {row.original_unit || row.normalized_unit || ""}</td>
                        <td>{row.unit_price != null ? euro(Number(row.unit_price)) : "—"}</td>
                        <td>{row.line_total != null ? euro(Number(row.line_total)) : "—"}</td>
                      </tr>
                    ); })}
                  </tbody>
                </table>
                {rows.length > rowLimit && <button type="button" className="secondary-btn" aria-label={`Mostra altre righe fattura, ${rows.length - rowLimit} restanti`} onClick={() => setRowLimit((value) => value + 200)}>Mostra altre righe ({rows.length - rowLimit} restanti)</button>}
              </div>
              </>
            ) : <p className="muted">Righe della fattura non disponibili offline: riprova con la connessione attiva.</p>}
          </>
        )}
      </article>
    </>
  );
}
