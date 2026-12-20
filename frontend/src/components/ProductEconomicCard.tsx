import { useEffect, useState } from "react";
import { api, shortDate } from "../lib/api";
import { supabaseOnline } from "../lib/supabaseDataService";
import { useLatestRequest } from "../hooks/useLatestRequest";
import { Loading } from "./UI";
import {
  buildEconomicCardView,
  economicCardUrl,
  type EconomicCard,
} from "../lib/productEconomicCard";

type CardState =
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ready"; card: EconomicCard };

/**
 * Sezione «Scheda economica» del dettaglio prodotto (slice 6 «Nomi e
 * valori»): consuma la rotta locale `GET /api/products/{id}/economic-card`
 * (slice 5) e mostra fornitori, serie dei cambi prezzo e copertura del
 * normalizzato. Stati onesti: caricamento, errore (rete o rotta assente
 * nelle versioni precedenti), voce valore senza numeri economici e
 * prodotto senza righe collegate. Nessun dato viene inventato.
 */
export function ProductEconomicCardSection({ productId }: { productId?: number | null }) {
  const [state, setState] = useState<CardState>({ status: "loading" });
  const request = useLatestRequest();

  useEffect(() => {
    if (supabaseOnline || productId == null) return;
    const current = request.start();
    setState({ status: "loading" });
    api<EconomicCard>(economicCardUrl(productId), { signal: current.signal })
      .then((card) => {
        if (current.current()) setState({ status: "ready", card });
      })
      .catch((error: any) => {
        if (!current.current()) return;
        if (error?.name === "AbortError") return;
        setState({
          status: "error",
          message: error?.message || "Scheda economica non disponibile.",
        });
      });
    return () => request.cancel();
  }, [productId, request]);

  return (
    <section className="product-config" aria-label="Scheda economica prodotto">
      <h3>Scheda economica</h3>
      {supabaseOnline ? (
        <p role="status">
          <small>Scheda economica disponibile solo nell’app locale: la versione online non ha la rotta locale dei prezzi.</small>
        </p>
      ) : productId == null ? (
        <p role="status">
          <small>Scheda economica non disponibile: questo dettaglio non dichiara l’identificativo locale del prodotto.</small>
        </p>
      ) : state.status === "loading" ? (
        <Loading label="Caricamento scheda economica…" />
      ) : state.status === "error" ? (
        <p role="alert">
          <small>
            Scheda economica non disponibile: {state.message} Se stai usando una versione precedente
            dell’app, la scheda potrebbe non essere ancora presente.
          </small>
        </p>
      ) : (
        <EconomicCardBody card={state.card} />
      )}
    </section>
  );
}

function EconomicCardBody({ card }: { card: EconomicCard }) {
  const view = buildEconomicCardView(card);
  if (view.kind === "unavailable") {
    return (
      <p role="status">
        {view.entryTypeLabel ? <><b>Voce a valore · {view.entryTypeLabel}.</b>{" "}</> : null}
        {view.unavailableText}
      </p>
    );
  }
  if (view.kind === "empty") {
    return (
      <>
        <p role="status">Nessun acquisto collegato a questo prodotto: la scheda economica non ha dati da mostrare.</p>
        <p><small>{view.coverageText}</small></p>
      </>
    );
  }
  return (
    <>
      <p role="status">
        {view.periodText ? <>{view.periodText} · </> : null}
        <small>{view.coverageText}</small>
      </p>
      <div className="table-wrap">
        <table aria-label="Fornitori della scheda economica">
          <caption>Fornitori e ultimi prezzi</caption>
          <thead>
            <tr>
              <th scope="col">Fornitore</th>
              <th scope="col">Acquisti</th>
              <th scope="col">Ultimo prezzo</th>
              <th scope="col">Ultimo prezzo normalizzato</th>
            </tr>
          </thead>
          <tbody>
            {view.suppliers.map((supplier) => (
              <tr key={supplier.supplierId ?? supplier.name}>
                <td data-label="Fornitore">
                  <b>{supplier.name}</b>
                  {supplier.periodText ? <small className="recognized-tag">{supplier.periodText}</small> : null}
                  <small className="recognized-tag">{supplier.coverageText}</small>
                </td>
                <td data-label="Acquisti">{supplier.rowsTotal}</td>
                <td data-label="Ultimo prezzo">{supplier.latestRawText}</td>
                <td data-label="Ultimo prezzo normalizzato">{supplier.latestNormalizedText}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {view.suppliers.map((supplier) => (
        <div key={`series-${supplier.supplierId ?? supplier.name}`}>
          {supplier.series.map((series) => (
            <section key={series.key} aria-label={`Serie prezzi ${supplier.name} ${series.basisLabel}`}>
              <h4>
                {supplier.name} · {series.basisLabel}
                {series.unit ? ` · ${series.unit}` : ""}
                {series.packLabel ? ` · confezione ${series.packLabel}` : ""}
              </h4>
              {series.reasonText ? (
                <p role="status"><small>Non confrontabile con gli altri fornitori: {series.reasonText}</small></p>
              ) : null}
              {series.changes.length ? (
                <div className="table-wrap">
                  <table aria-label={`Cambi di prezzo ${supplier.name} ${series.basisLabel}`}>
                    <caption>Cambi di prezzo (solo cambi effettivi)</caption>
                    <thead>
                      <tr>
                        <th scope="col">Data</th>
                        <th scope="col">Prezzo</th>
                        <th scope="col">Variazione</th>
                      </tr>
                    </thead>
                    <tbody>
                      {series.changes.map((change, index) => (
                        <tr key={`${change.date || "senza-data"}-${index}`}>
                          <td data-label="Data">{change.date ? shortDate(change.date) : "—"}</td>
                          <td data-label="Prezzo">{change.priceText}</td>
                          <td data-label="Variazione">{change.trendLabel}{change.changeText !== "—" ? ` · ${change.changeText}` : ""}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <p><small>Nessun cambio di prezzo registrato in questo gruppo.</small></p>
              )}
            </section>
          ))}
        </div>
      ))}
      {view.comparisons.length ? (
        <>
          <h4>Confronti tra fornitori (ultimo prezzo, stesso gruppo)</h4>
          <ul>
            {view.comparisons.map((comparison) => (
              <li key={comparison.key}>
                {comparison.groupLabel}: più basso {comparison.lowestText} · più alto {comparison.highestText} · {comparison.spreadText}
              </li>
            ))}
          </ul>
        </>
      ) : null}
      {view.nonComparable.length ? (
        <>
          <h4>Prezzi non confrontabili</h4>
          <ul>
            {view.nonComparable.map((group) => (
              <li key={group.key}>{group.groupLabel}: {group.reasonText}</li>
            ))}
          </ul>
        </>
      ) : null}
      {view.notes.length ? (
        <p><small>{view.notes.join(" ")}</small></p>
      ) : null}
    </>
  );
}
