# Contratto payload centrale identità prodotto

Stato: **preparato localmente in Fase 1 PR 4, non applicato a Supabase produzione**. C1 aggiunge schema/validatore sync nel repo (`docs/IDENTITY_SYNC_CONTRACT.md`), sempre senza applicazione o deploy produzione.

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
    "state": "confirmed",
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
    "applied": true,
    "would_be_reliable": false,
    "would_include_in_on": true,
    "exclusion_reason": null,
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
    L'eventuale UUID è solo candidato (`candidate_product_uuid`), mai identità
    applicata o chiave stabile da persistere/usare per configurazioni.
  - `on`: `reliable=true` solo per match applicati `confirmed`/`auto_high`
    verso prodotto attivo risolto. Un match `suggested` con banda `auto_high`
    resta una proposta esclusa: banda alta non basta a renderlo affidabile.
- `product_uuid`: UUID stabile solo se identità applicata e affidabile in `on`, altrimenti `null`; è l'unico UUID che una futura PR centrale potrà persistere come identità.
- `candidate_product_uuid`: UUID candidato solo per shadow con match applicato `confirmed`/`auto_high` (preview) o `suggested` verso prodotto attivo confermato; conflict/rejected/provisional/legacy/archived/unknown non espongono candidato nel contratto reale. Mai da persistere come identità confermata e mai da usare per confronti economici, configurazioni stabili o aggregazioni. Se differisce da `product_uuid`, il contratto non è affidabile.
- `canonical_name`: nome canonico applicato se affidabile in `on`, altrimenti fallback descrizione originale.
- `candidate_canonical_name`: nome canonico candidato quando `product_uuid` è `null`.
- `fallback_name`: descrizione originale della riga; non va riscritta.
- `identity_state`: stato identità del prodotto (`confirmed`, `provisional`,
  `legacy`, oppure `null`).
- `match_status` / `match_band`: stato/banda dell’abbinamento riga
  (`confirmed`, `auto_high`, `suggested`, `conflict`, `mixed`, `rejected`,
  `superseded`, `expired`, `future`, `identity_multiple_candidates`,
  `legacy_unknown`, `unmatched`). `match_status="suggested"` con
  `match_band="auto_high"` è una proposta da verificare ed esclusa, non un
  match applicato.
- `match_method`, `match_score`: metodo e punteggio spiegabile del matcher o
  della decisione umana, se presenti.
- `reliable`: `true` solo per identità applicata e affidabile in `on`; sempre `false` in `off`/`shadow` e per suggeriti (anche banda `auto_high`), proposte non applicate, identità miste/più candidati, conflitti, rifiuti, sostituiti, scaduti/futuri, archiviati/stale.
- `state`: stato derivato dal match applicato/identità (`legacy` in `off`, `suggested` anche con banda auto_high, `provisional`/`legacy`/`archived` quando il prodotto non è usabile); se presente deve coincidere con quello derivato dal validatore.
- `applied`: `true` solo per identità affidabile applicata in `on`; in `shadow`/`off`/suggested è sempre `false`.
- `would_include_in_on`: `true` per affidabile applicato `on` e per shadow `confirmed`/`auto_high` applicato (preview che `on` includerebbe); sempre `false` per `suggested`, anche banda auto_high.
- `exclusion_reason`: `null` se `would_include_in_on` o `off`; altrimenti ragione specifica (`identity_suggested`, `identity_conflict`, `identity_rejected`, `identity_provisional`, `identity_legacy_not_confirmed`, `identity_archived`, `central_identity_unverified`).
- `would_be_reliable`: preview separata solo per shadow `confirmed`/`auto_high` applicato o `suggested` con banda auto_high verso candidato attivo confermato; non autorizza confronti economici in `shadow` e per suggested resta escluso da would-include.
- `product_status`: stato del prodotto risolto/candidato (`active`, `archived`, `merged`, oppure `null`); solo `active` può essere affidabile.
- `supplier_code`, `supplier_code_normalized`: codice articolo fornitore
  originale e forma normalizzata derivata.

## Validazione consumatore

Report, Ask, catalogo, dettaglio e ordini accettano un contratto cache/centrale
come affidabile solo se tutte queste condizioni sono vere: `contract_version`
è `product-identity-v1`, `mode="on"`, `reliable=true`, `product_uuid` è un UUID canonico
non nil e `canonical_name` è non vuoto, `candidate_product_uuid` è assente o uguale, `match_status`
e `match_band` sono uguali e in {`confirmed`, `auto_high`}, `identity_state`
è esattamente `confirmed` (mai `suggested`, `provisional`, `legacy`,
`rejected`, `superseded`, `expired`, `future`, `mixed`,
`identity_multiple_candidates`, `archived` o `merged`) e
`product_status="active"`. Se è atteso un UUID specifico deve coincidere; il
codice fornitore, se usato come prova, deve appartenere allo stesso fornitore
della riga; `supplier_id_local`, se presente, deve essere un intero positivo
(non booleano) e `match_score`, se presente, un numero finito tra 0 e 1.
`would_be_reliable` è accettato solo per forme preview coerenti: `shadow`
con match applicato `confirmed`/`auto_high`, oppure `suggested` con banda
`auto_high` in `shadow`/`on`, sempre verso candidato attivo con
`identity_state="confirmed"` e nome candidato non vuoto; conflitto, rifiuto,
ignoto, suggerito ordinario, `provisional`/`legacy` e archiviato non sono
would-include e non espongono un candidato economico. Semantica consumatore:
contratto `shadow` would-be `confirmed`/`auto_high` è preview
`would_include_in_on` solo per un consumatore `shadow`, mai economico per un
consumatore `on`; contratto `on` affidabile è economico in `on` e preview in
`shadow` (`reliable=false`); `suggested`/`auto_high` would-be non è mai
would-include. Il validatore è fail-closed su flag dichiarati incoerenti (`reliable`/`applied`/`would_include_in_on`/`would_be_reliable`/`state`/`exclusion_reason`/candidato presenti devono coincidere con la forma derivata da mode+match+candidato; campi assenti restano compatibili ma non creano affidabilità), shape dei campi noti, score numerico
(mai stringa/bool, finito in [0,1]), UUID canonici non nil, stato/ragione
dichiarati dal match applicato e dall'identità (mai `confirmed` dalla sola
banda; ragioni specifiche per suggested/conflict/rejected/provisional/legacy/
archived). Un semplice dizionario `identity` senza contratto validato, o un
payload che si autodichiara `source="local"`/`local_authoritative`, non è mai
prova economica per Ask, report o ordini: la provenienza locale autorevole è
assegnata solo dal codice che legge il DB locale. Qualsiasi contratto `off`,
stale, suggerito (incluso `suggested`/`auto_high`) ai fini economici, proposto
non applicato, misto, con più candidati, in conflitto, rifiutato, sostituito,
scaduto/futuro, archiviato, `provisional`/`legacy` o incoerente è non
verificato economico: viene escluso e dichiarato, senza fallback economico
per nome e senza usare `candidate_product_uuid`/`candidate_canonical_name`
come identità applicata.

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
