# Contratto sincronizzazione centrale identità (`identity-sync-v1`)

Stato C1: **schema e validatore preparati nel repository, non applicati a
Supabase produzione e gateway non deployato**. L'applicazione dello schema e il
deploy con azioni abilitate richiedono il gate G1 con approvazione esplicita.

## Principi

- Local-first: il PC resta operativo offline; il centrale è registro di
  convergenza delle sole identità stabili.
- Si sincronizzano prodotti confermati (e `provisional`/`legacy` solo se
  referenziati da alias/decisione confermata, con
  `referenced_by_confirmed=true`), alias `confirmed`/`rejected` (stati
  terminali `superseded`/`expired` solo come transizione con
  `base_revision > 0`), relazioni confermate (terminali idem), decisioni
  umane, configurazione/monitoraggio condivisi e asserzioni riga affidabili
  applicate.
- I candidati `suggested` del matcher restano locali e vengono rifiutati dal
  validatore. Candidato shadow/suggerito non è mai identità persistita.
- Nessuna fusione automatica e nessun last-writer-wins: divergenze note
  violano vincoli o diventano conflitti espliciti nelle PR successive.
- Decisioni umane e change log sono append-only; undo è una nuova decisione.
- Snooze e coda «Da verificare» restano locali per PC. Solo il PC primario
  decide; gli altri propongono (bootstrap/attivazione nelle PR successive).

## Schema C1

Migrazione additiva ripetibile
`supabase/migrations/20261215170000_central_identity_sync_c1.sql`:

- tabelle `eye_supremo.eye_identity_devices`, `_products`, `_aliases`,
  `_relationships`, `_decisions`, `_product_configs`, `_product_tracking`,
  `_changes`, `_conflicts`, `_uuid_map`, `_product_catalog`;
- prodotti chiave UUID: omonimi con stesso nome normalizzato restano distinti;
- un solo alias confermato per ambito/fornitore/descrizione normalizzata e per
  fornitore/codice normalizzato (indici univoci parziali);
- colonne additive su `eye_central_invoice_rows`: `row_key`, `row_index`,
  `row_fingerprint`, codice fornitore, `product_uuid`, stato/banda/metodo,
  `identity_reliable`, versione contratto, revisione e `row_status`;
- RLS attiva, nessuna policy `anon`/`authenticated`, revoche esplicite da
  `PUBLIC`/`anon`/`authenticated`/`service_role` (tabelle e sequenze) prima
  dei grant minimi solo `service_role` se il ruolo esiste; decisioni/change
  log append-only con grant solo `SELECT`/`INSERT` e guard trigger che
  blocca `UPDATE`/`DELETE` anche bypassando il gateway;
- vincoli DB cross-field allineati al validatore: alias globale senza codice
  fornitore, coppia codice/normalizzata coerente (trim/case/spazi), terminali
  solo con `revision > 1`, decisioni con azioni reali, undo/resolve coerenti,
  `source_key` solo hash SHA-256 e snapshot in allowlist senza testo libero;
- catalogo v2 solo tabella derivata vuota: popolamento e switch UI online sono
  C7/gate G5, dopo un periodo di sync stabile.

La migrazione non cancella né riscrive tabelle esistenti. Rollback applicativo:
flag server spento. Eventuale rollback schema distruttivo è possibile solo
prima dell'attivazione e con decisione separata.

## Gateway e flag server

Azioni riconosciute: `identity_register_device`, `identity_push`,
`identity_pull`, `identity_snapshot`, `identity_conflicts`,
`identity_shadow_check`.

- `EYE_IDENTITY_SYNC_ENABLED` assente o diverso da `true` (default): azioni
  identità rifiutate con lo stesso `403` legacy delle azioni non consentite,
  dopo la stessa autenticazione esistente. Comportamento attuale invariato.
- Flag `true`: in C1 solo `identity_shadow_check` è operativo e **valida in
  dry-run senza persistere nulla** (`dry_run=true`, `persisted=false`).
  Le altre azioni rispondono `501 identity_sync_not_implemented` senza
  scritture: push/pull/snapshot/conflitti arrivano in C2–C4.
- Body raw cappato in streaming prima del parsing (16 MB generoso per gli
  import legacy; azioni identità abilitate max 1 MB batch + 8 KB envelope
  auth, byte reali misurati sul body ricevuto) e rate limit in-memory solo
  per azioni identità a flag acceso (shadow 60/min, altre 30/min per
  utente): legacy e flag-off invariati.
- Ruoli ammessi: `developer`/`supremo`, come le scritture gateway esistenti.
  L'`actor` autorevole è l'utente autenticato; actor payload diverso = rifiuto.

## Envelope e limiti

```json
{
  "contract_version": "identity-sync-v1",
  "device_id": "00000000-0000-4000-8000-0000000000aa",
  "events": [{
    "contract_version": "identity-sync-v1",
    "event_uuid": "00000000-0000-4000-8000-000000000001",
    "device_id": "00000000-0000-4000-8000-0000000000aa",
    "device_counter": 1,
    "entity_type": "alias",
    "entity_uuid": "00000000-0000-4000-8000-0000000000cc",
    "change_type": "upsert",
    "base_revision": 0,
    "actor": "utente-inventato",
    "occurred_at": "2026-12-15T10:00:00Z",
    "payload": { "stato": "completo post-modifica" }
  }]
}
```

Esempio con soli dati inventati. Limiti validatore: max 200 eventi, max
1.000.000 byte per batch, max 8.192 byte per evento. Payload = stato completo,
non diff. `occurred_at` è diagnostico; l'ordine condiviso futuro è la sequenza
centrale, mai l'orologio del PC. `base_revision` è obbligatoria (0 creazione).

Validazione fail-closed: UUID canonici non nil, enum chiuse, numeri finiti nei
range, stringhe con lunghezze massime, date/timestamp reali di calendario
(`2026-02-30` rifiutato), UUID entità coerente col payload, alias supplier con
chiave fornitore centrale (mai id locale), alias globale senza codice
fornitore e coppia codice/normalizzata coerente, prodotto confermato o
`provisional`/`legacy` referenziato, `change_type` coerente con status
prodotto (`archive`/`merge`/`upsert`) e con azione decisione
(`undo`/`resolve_conflict` con target/`conflict_id` obbligatori, assenti
altrove), relazione tra UUID diversi, snapshot decisione in allowlist ridotta
(solo UUID/enum/metodo/numeri, niente testo libero/nomi/id locali),
`source_key` decisione solo come hash SHA-256 della chiave locale (che
contiene id fornitore e descrizione), asserzione riga solo `mode=on`,
`reliable=true`, `applied=true`, match `confirmed`/`auto_high` con banda
uguale, identità confermata, prodotto attivo, `contract_version`
`product-identity-v1` obbligatoria, `row_key = invoice_source_hash:row_index`
ed `entity_uuid` deterministico derivato da riga+prodotto+fattura
(`rowAssertionEntityUuid`). Azioni decisione = nomi reali locali
(`confirm_same`, `assign_cluster`, `create_product_assign`, `create_product`,
`mark_variants`, `mark_different`, `undo`) più future centrali (`merge`,
`resolve_conflict`, `archive`, `unarchive`); snooze/set-mode/import legacy
restano locali. Campi semantici extra rifiutano l'evento anche con case o
separatori diversi (`Product_ID`, `supplier-id`, `id`, `*override`,
`localAuthoritative`, `supplier_id_local`, `source="local"`,
segreti/evidenze/candidati). Campi extra innocui sono ignorati e contati in
`extra_fields_ignored`; contratto diverso da `identity-sync-v1` è rifiutato con
`contract_unsupported` e risposta `server_contract_versions`.

Esito dry-run per evento: `accepted` con codice `valid_dry_run`, oppure
`rejected` con codice motivo. Accettato in C1 significa solo «shape valida»:
non è ack centrale, non assegna sequenza/revisione e non rende l'identità
condivisa.

## Test C1

- `supabase/tests/identity_sync_validator_test.ts`: shape reale valida,
  suggeriti/candidati/autorità autodichiarata rifiutati, actor/device/duplicati/
  limiti fail-closed, flag spento di default, chiavi semantiche extra
  case-insensitive, provisional/legacy referenziati, cross-field
  prodotto/decisione, alias globale/codice/date reali/terminali, azioni reali
  incluso `create_product`, snapshot allowlist, asserzione riga legata e
  byte reali.
- `supabase/tests/identity_sync_schema_test.ts`: su Postgres locale di test
  (`eye_identity_test`) migrazione applicata due volte, RLS e privilegi
  completi di tutte le tabelle/sequenze, omonimi distinti, alias divergente/
  globale-codice/normalizzata/terminale bloccati, decisioni reali, guard
  append-only, snapshot/source-key vincolati, colonne riga presenti. UUID
  univoci per run e advisory lock condiviso col test di integrazione:
  ripetibile sullo stesso DB e serializzato nello stesso processo CI.
- CI `central-identity`: `deno check` gateway e il comando esistente su
  `supabase/tests/identity_integration_test.ts`, che importa e registra anche
  i due test C1 qui sopra (schema ignorato senza database locale di test).

Limiti dichiarati: nessun test su Supabase produzione, gateway deployato o PC
reale; nessuna outbox/pull/conflitti applicativi in C1; catalogo online resta
per nome dichiarato non verificato finché C7/G5.
