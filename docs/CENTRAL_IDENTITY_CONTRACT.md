# Contratto payload centrale identità prodotto

Stato: **preparato localmente in Fase 1 PR 4, non applicato a Supabase produzione**.

## Obiettivo

Permettere a una futura PR centrale di persistere l’identità prodotto locale
senza rompere il gateway attuale e senza perdere il fallback per nome. La
descrizione originale della fattura resta immutabile e resta il fallback
operativo finché il centrale non dichiara di aver persistito UUID/stato.

## Dove viene prodotto

Alla conferma di import fattura, `backend/app/routers/invoices_eye.py` costruisce
le righe per `central_invoice_upsert`. Ogni riga mantiene tutti i campi legacy
(`descrizione_originale`, `descrizione_normalizzata`, quantità, unità, prezzi,
totale, IVA, prezzo normalizzato, confidence) e aggiunge:

```json
{
  "codice_articolo_fornitore": "ABC123",
  "codice_articolo_normalizzato": "ABC123",
  "product_identity": {
    "contract_version": "product-identity-v1",
    "mode": "on",
    "product_uuid": "00000000-0000-4000-8000-000000000000",
    "candidate_product_uuid": null,
    "canonical_name": "Prodotto inventato 100 g",
    "candidate_canonical_name": null,
    "fallback_name": "DESCRIZIONE ORIGINALE IN FATTURA",
    "identity_state": "confirmed",
    "match_status": "confirmed",
    "match_band": "confirmed",
    "match_method": "human",
    "match_score": 1.0,
    "reliable": true,
    "supplier_id_local": 123,
    "supplier_code": "ABC123",
    "supplier_code_normalized": "ABC123"
  }
}
```

L’esempio usa solo dati inventati. `supplier_id_local` è l’id SQLite del PC e
non è una chiave centrale: serve solo a diagnosticare l’ambito locale del
codice. Il codice fornitore va sempre interpretato insieme al fornitore della
fattura; codici uguali di fornitori diversi non sono la stessa identità.

## Semantica dei campi

- `contract_version`: versione del contratto, oggi `product-identity-v1`.
- `mode`: modalità locale `off`, `shadow` o `on` al momento dell’invio.
  - `off`: comportamento legacy; `reliable=false` e nessun UUID applicato.
  - `shadow`: stato e preview sono dichiarati con `reliable=false` e
    `would_be_reliable` separato; non hanno cambiato i numeri economici locali.
  - `on`: `reliable=true` solo per match `confirmed`/`auto_high` verso
    prodotto attivo risolto.
- `product_uuid`: UUID stabile solo se identità applicata e affidabile in `on`, altrimenti `null`; è l'unico UUID che una futura PR centrale potrà persistere come identità.
- `candidate_product_uuid`: UUID candidato per suggeriti/conflitti/shadow, mai da persistere come identità confermata.
- `canonical_name`: nome canonico applicato se affidabile in `on`, altrimenti fallback descrizione originale.
- `candidate_canonical_name`: nome canonico candidato quando `product_uuid` è `null`.
- `fallback_name`: descrizione originale della riga; non va riscritta.
- `identity_state`: stato identità del prodotto (`confirmed`, `provisional`,
  `legacy`, oppure `null`).
- `match_status` / `match_band`: stato/banda dell’abbinamento riga
  (`confirmed`, `auto_high`, `suggested`, `conflict`, `rejected`,
  `legacy_unknown`, `unmatched`).
- `match_method`, `match_score`: metodo e punteggio spiegabile del matcher o
  della decisione umana, se presenti.
- `reliable`: `true` solo per identità applicata e affidabile in `on`; sempre `false` in `off`/`shadow` e per suggeriti/conflitti/rifiuti/archiviati/stale.
- `would_be_reliable`: preview separata di ciò che sarebbe affidabile in `on`; non autorizza confronti economici in `shadow`.
- `product_status`: stato del prodotto risolto/candidato (`active`, `archived`, `merged`, oppure `null`); solo `active` può essere affidabile.
- `supplier_code`, `supplier_code_normalized`: codice articolo fornitore
  originale e forma normalizzata derivata.

## Validazione consumatore

Report, Ask, catalogo, dettaglio e ordini accettano un contratto cache/centrale
come affidabile solo se tutte queste condizioni sono vere: `contract_version`
è `product-identity-v1`, `mode="on"`, `reliable=true`, `product_uuid` è una
stringa non vuota, `candidate_product_uuid` è assente o uguale, `match_status`
e `match_band` sono uguali e in {`confirmed`, `auto_high`}, `identity_state`
è coerente e `product_status="active"`. Se è atteso un UUID specifico deve
coincidere. Qualsiasi contratto stale, suggerito, in conflitto, archiviato o
incoerente è non verificato: viene escluso e dichiarato, senza fallback
economico per nome.

## Compatibilità attuale

Il gateway centrale attuale legge i campi noti delle righe e ignora i campi
extra. Quindi:

- il payload è retrocompatibile;
- il centrale continua a usare descrizione/nome come fallback;
- UUID/stato **non** sono ancora persistiti dal centrale;
- report/catalogo online non devono presentare il fallback per nome come
  identità verificata.

## PR centrale futura

Una PR separata, con approvazione esplicita prima di qualsiasi migrazione o
scrittura Supabase produzione, dovrà:

1. aggiungere colonne/tabelle per `product_uuid`, stato match, affidabilità,
   codice fornitore e versione contratto;
2. aggiornare gateway/RPC per persistere e restituire `product_identity`;
3. mantenere `fallback_name`/descrizione originale per righe storiche senza
   UUID;
4. definire deduplica e conflitti quando PC diversi inviano UUID/stati
   diversi per la stessa fattura;
5. aggiornare catalogo/report online per usare solo righe affidabili in
   modalità `on`, dichiarando escluse suggerite/ignote.

Fino ad allora, nessuna parte di questo contratto autorizza migrazioni,
deploy o scritture sul Supabase di produzione.
