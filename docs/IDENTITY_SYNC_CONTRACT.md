# Contratto sincronizzazione centrale identità (`identity-sync-v1`)

Stato: **schema C1, outbox/push C2, pull/applicazione C3, conflitti e
risoluzione C4, bootstrap guidato C5, righe centrali con identità C6 e
catalogo online per UUID C7 preparati nel repository, non applicati a
Supabase produzione e gateway non deployato**.
L'applicazione dello schema e il deploy con azioni abilitate richiedono i
gate G1–G5 con approvazione esplicita.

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
- C1: un solo alias confermato per ambito/fornitore/descrizione normalizzata
  e per fornitore/codice; C2 rende l'unicità **temporale** (alias sequenziali
  non sovrapposti coesistono, sovrapposti in conflitto gateway serializzato)
  e le relazioni terminali non bloccano una nuova confirmed stessa coppia;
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

Azioni riconosciute: `identity_register_device`, `identity_revoke_device`,
`identity_transfer_primary`, `identity_push`, `identity_pull`,
`identity_snapshot`, `identity_conflicts`, `identity_shadow_check`.
Revoca/trasferimento richiedono conferma esplicita e sono auditati in
`eye_identity_device_audit` (register/claim/claim negato/revoca/transfer).
Identità dispositivo = owner actor autenticato + segreto locale casuale:
generato alla prima attivazione shadow/on, mai mostrato/esportato, inviato
solo nell'envelope gateway; centrale conserva solo hash SHA-256. Register,
revoke, transfer, push e shadow richiedono segreto corrispondente; device
legacy senza owner/hash è `device_identity_unbound_requires_manual_claim`
(mai claim automatico), mismatch fail-closed. Revoca/transfer da un PC per
un altro device non è possibile senza il segreto di quel device.

- `EYE_IDENTITY_SYNC_ENABLED` assente o diverso da `true` (default): azioni
  identità rifiutate con lo stesso `403` legacy delle azioni non consentite,
  dopo la stessa autenticazione esistente. Comportamento attuale invariato.
- Flag `true`: `identity_register_device` registra/aggiorna il dispositivo in
  modo idempotente (un dispositivo revocato resta revocato; claim primario
  auditato, primario locale ≠ primario verificato sul centrale finché il
  register non risponde ok),
  `identity_push` applica il batch in modo persistente e
  `identity_shadow_check` esegue la stessa logica in transazione con
  rollback (`dry_run=true`, `persisted=false`, conflitti previsti senza
  persistenza). Da C3 `identity_pull`/`identity_snapshot` leggono il change
  log centrale in sola lettura (vedi sezione C3); da C4
  `identity_conflicts` elenca i conflitti centrali in sola lettura
  (vedi sezione C4).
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
  "device_secret": "<segreto locale, mai in log/export>",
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

## Outbox locale e push C2

C2 è **codice preparatorio**, non attivazione operativa: gate G1 (schema
produzione), scelta/inventario PC primario, pull C3 e risoluzione C4 restano
separati. Flag locale `central_identity_sync_mode`, default `off`:

- `off`: nessuna cattura/push; legacy esatto.
- `shadow`: snapshot stabile in dry-run con device locale esistente e actor
  corrente; decisioni altro actor, eventi sospesi e dipendenti di esclusi
  esclusi e contati; oltre 200 eventi batch dependency/clash-aware con
  contesto minimo union-find (dipendenze + un referente per provisional,
  referente condiviso marca tutti i prodotti referenziati), mai oltre
  200 eventi/1 MB per batch; risposta validata, nessuna scrittura centrale
  (l'attivazione shadow registra solo mode/device/segreto locali).
- `on`: richiede conferma esplicita che questo è il PC primario a ogni
  attivazione. Un setting legacy `on` senza conferma è bloccato in
  cattura/push e dichiarato in diagnostica. Snapshot stabile senza suggeriti
  e senza asserzioni riga; cattura transazionale prodotti, alias/relazioni
  stabili, decisioni, config/monitoraggio condivisi da tabella stabile (JSON legacy non risolto escluso finché import non lo risolve). Supplier rename/P.IVA,
  bulk matcher, invoice/row/mode e config/tracking reassign invalidano o
  riasseriscono le superfici interessate. Terminale mai visto dal centrale
  (pending mai tentato) viene **cancellato**, mai superseded con
  `base_revision=0`; terminali ackati/tentati diventano superseded/disabled/
  null accodati. Entità ackate cancellate/declassate in `off` producono
  tombstone/downgrade riasserito da ultimo payload ackato alla riattivazione;
  pending stale mai tentati vengono cancellati e contati.
- Resolve/merge/undo, i loro **effetti** nella stessa transazione/snapshot e
  prodotto `merged` erano **sospesi fino C4** (riattivati in C4);
  le asserzioni riga erano **sospese/non pushate fino C6** e sono
  riattivate in C6 (vedi sezione C6). Retry dead-letter non sblocca
  gli esiti sospesi storici.
- Chiave fornitore forte solo P.IVA/CF con checksum valido; altrimenti nome
  canonico senza forma societaria (incluse `S.r.l.s.`/`S.a.p.a.`/
  cooperativa sociale/`e C.`, `ß`→`ss`), `supplier_key_weak=true` derivato
  dalla forma; nomi troppo lunghi non vengono troncati in chiave collidente
  (alias sospeso locale). VAT estera non verificata resta weak per nome.
  Gateway rifiuta mismatch weak e alias confirmed weak va in conflitto, mai
  accettato come autorità centrale. Alias/relazioni confirmed/rejected senza
  provenienza umana/legacy-group dichiarata sono sospesi locali e rifiutati
  dal gateway (fail-closed); `provisional`/`legacy` solo se referenziati da
  alias/decisione confermata verificabile, mai per autodichiarazione.
  Prodotto provisional/legacy e alias/decisione referente syncabile viaggiano
  come closure atomica nello stesso batch (locale, shadow e gateway
  union-find su tutti i riferimenti, anche multi-prodotto/gruppi
  sovrapposti): closure non eleggibile o oltre cap/byte = intero root
  deferito, mai prodotto senza referente (eccezione barriera sotto); UUID
  uppercase normalizzati lowercase in closure/sospensioni gateway e chiavi
  locali legacy, mentre outbox locale non canonico è sospeso invalido; referente già ackato centrale
  soddisfa il prodotto. Se il referente o il prodotto va in
  conflitto/rifiuto, il gruppo rollbacka senza prodotto orfano (un prodotto
  già centrale resta duplicate); alias debole/non syncabile non è referente
  e resta sospeso.
- Payload/envelope extra innocui contati ma persistiti solo in allowlist
  sanitizzata in change log/conflitti/pull futuro.
- Push: scan completo senza starvation oltre 400 decisioni altro actor;
  dipendenze ackate e senza eventi pendenti (mancanti riparate da tabella
  stabile o dipendenti sospesi dichiarati); stessa entità/decisione causale
  in backoff/conflict/dead/suspended blocca successivi; massimo un evento
  per entità per batch. `device_counter` locale è solo ordine causale di
  enqueue: il counter spedito (`shipping_counter`, unico, nullable) viene
  assegnato al primo claim nell'ordine di spedizione e persistito prima del
  transport, così eventi saltati (altro actor/backoff/dipendenze) non
  consumano counter del ledger. Claim atomico tutto-o-niente `pushing`
  hash-bound (payload/counter/base/change) con token/scadenza e lock
  identità su mode/push/retry; mode/primario/device ricontrollati a ogni
  batch e dentro il claim. Evento assegnato con esito ignoto (pushing
  attivo o retry dopo transport failure) fa da barriera: nessun primo invio
  nuovo lo supera, il retry riusa stesso uuid/counter. Eventi mai tentati
  di altro device vengono riassegnati al device corrente allo snapshot;
  tentati di altro device restano sospesi e lo snapshot crea evento corrente.
  Register valida owner/revoca/primario unico; push reale solo primario,
  shadow dry-run anche non primario. Batch malformato/strutturale:
  early-return HTTP 400, nessun esito per evento, nessun ledger/apply
  parziale. Counter ledger centrale monotono sul counter di spedizione:
  replay esatto duplicate, riuso diverso/non monotonia rifiutati, anche
  conflict/rejected consumano il counter. Esiti in
  `eye_identity_event_outcomes` append-only per tentativo (PK
  event_uuid+counter): replay esatto accepted → duplicate stessa
  seq/revision, conflict/rejected → stesso status/code/conflict_id; outcome
  noto recuperabile con counter nuovo viene riapplicato per: referente/
  dipendenza mancante o non confermata, sospesi C4/C6 inclusi unmerge/
  unarchive/resurrezioni terminali/effetto decisione, upgrade identità senza
  decisione, base_revision sconosciuta/terminale senza base, archive vs
  confirm, db_unique/db_constraint, device_counter_reused. Divergenti
  semantici/duplicate/contraddittori/cicli/decision_vs_decision/
  base_revision_divergent restano conflitti C4, non recoverable automatici.
  Localmente i recoverable condizionali ruotano solo quando la condizione è
  cambiata; rebase su newer solo se mai spedito, mai mutando base di un
  envelope già spedito. Gruppo referente con errore DB: savepoint per membro,
  transienti 503 rollback, unique/constraint outcome stabili e fallback
  singolo senza orfani/poison batch; seed outcome/ledger incoerenti sono
  counter_reused senza insert. Localmente, e localmente suspended/dead-letter
  riattivati ruotano uuid con shipping/actor da riassegnare ma conservano il
  counter causale, così l'ordine della stessa entità non si inverte.
  Errori DB transienti (lock/statement timeout, deadlock, serializzazione,
  connessione) rollbackano l'intero batch senza outcome stabile e tornano
  503 `temporarily_unavailable` retryable. Actor >120, batch >200 e HTTP
  400/413/501 sono permanenti o dead-letter; 403/409/422/429/5xx restano
  retryable secondo codice.
- Gateway: timeout statement 15s/lock 5s impostati prima dell'advisory lock
  unico (shadow e reale stesso lock), concorrenza identità max 2 richieste
  (oltre: 429 `identity_rate_limited`, nessuna persistenza) per non saturare
  il pool condiviso max 5 e affamare le azioni legacy. Ordine dipendenze,
  duplicate alias/relazione semantici e relazioni
  inverse/contraddittorie in conflitto, duplicate product anche su update e
  multipli con `accepted + conflict_id` visibile localmente
  (`acked_with_conflict`, batch non ok). Multi-challenger conserva ultimi 20.
  Unique DB diventa conflitto, non dead-letter. `last_acked_seq` avanza solo
  con batch interamente accepted/duplicate.
- Transfer/revoke gateway riusciti azzerano localmente mode/primario/verifica
  centrale (niente capture o diagnostica stale); register con
  mismatch/revoca azzera la verifica centrale stale.
- Barriera ledger: il minimo `shipping_counter` assegnato non risolto
  (anche pending mai ritentato) blocca assegnati maggiori e primi invii;
  solo la sua closure semantica può partire, in ordine shipping, entro cap
  200 eventi/1 MB con margine envelope: dipendenza già ackata centrale è
  soddisfatta anche con update pendente, dipendenza/referente pendente
  eleggibile entra nella closure. Se la closure è permanentemente
  ineleggibile (cross-actor, earlier conflict/dead/suspended/invalido) o
  oltre cap, escape root-only con envelope esatto per risolvere l'esito
  ignoto (duplicate o conflict recoverable), mai per solo backoff temporaneo. `shipping_actor` persistito al
  claim: replay solo stesso actor/uuid/counter. Register reclama il
  primario solo dopo conferma esplicita non ancora verificata; push
  successivi verificano senza reclaim. Shadow post-push salta ackati
  identici (restano referenti disponibili), counter simulati sopra il
  massimo shipping locale noto; summary shadow dichiara events_checked/
  batches_completed/incomplete e last_shadow locale sanitizzato se parziale
  o bloccato, UI mostra denominatori e codici parziali. UUID normalizzati lowercase gateway/router, date/offset
  fail-closed, flag server solo `true` (trim/case-insensitive), rate limit
  per IP+utente+azione, cap body identità su prefisso streaming 64 KB
  con escape unicode decodificati. Claim multi-processo serializzato da
  write-lock SQLite sul setting shipping dentro la transazione di claim;
  lock identità in-process da solo non è multi-processo.
- Diagnostica JSON/CSV/UI dalla stessa shape backend: primario locale vs
  verificato centrale con data/blocco, pending/pushing/suspended/conflict/
  dead separati per entità, acked e acked-with-conflict (sottoinsieme),
  unknown-outcome assegnati (sottoinsieme pending+pushing), codici errore
  (base conflict+dead+suspended), device mismatch e legacy non risolto con
  basi dichiarate per chiave, segreto configurato (mai valore), decisioni
  ackate mancanti, asserzioni riga C6 con base, oldest pending/pushing/suspended,
  last_push/last_shadow sanitizzati (timestamp vuoto/incoerente = null),
  assegnati non risolti e minimo shipping, conflitti recuperabili,
  tombstone senza payload, payload invalidi/non-oggetto e prodotti
  provisional senza referente distinti (sottoinsiemi/basi/actor dichiarati;
  referente ackato solo da azioni confermanti), shape legacy sanitizzata con
  bucket unknown preservando somme,
  pull C3 non applicato. UI valida shape status e risultati azione fail-closed
  (campi/enum/cross-field/somme mappe/esiti), tone warn per problemi
  dichiarati (sospesi attesi C4/C6 e pending in off da soli non sono warn;
  pushing vecchio sì), messaggi con basi/sottoinsiemi e motivi pulsanti
  visibili associati, focus ripristinato, alert per bloccato/errore; CSV
  elenca le stesse metriche con note di base, missing distinto da zero,
  guard su shape parziali e hardening formule Cf/bidi/NUL. Nessun test
  DOM/browser dedicato DataHealth.

Performance dichiarata: snapshot/push locale preload e cache; gateway batch
max 200 serializzato da advisory lock, pre-pass outcome/ledger bulk e clash
con filtri/limit SQL, duplicate product cap 20 dichiarato, pool
gateway max 5 con concorrenza identità max 2, timeout statement/lock
15s/5s prima dell'advisory lock e transport locale
connect/read/write/pool 5/20/10/5s, indici C2 su primario/counter/supplier/
decisioni/conflitti/change/audit/ledger. Benchmark locale con 2.000 prodotti
inventati nel test di regressione; nessun benchmark produzione.

## Pull, inbox e applicazione C3

C3 è **codice preparatorio**, non attivazione operativa: gate G1–G5,
bootstrap guidato C5 e risoluzione conflitti C4 restano separati.
Stesso flag locale `central_identity_sync_mode` (default `off`):

- `off`: il pull non contatta il centrale; comportamento legacy esatto.
- `shadow`: il pull classifica i change centrali in dry-run
  (`would_apply`/conflitti) senza modificare entità, cursore o mappa;
  persiste solo il riepilogo dell'ultima lettura nella diagnostica.
- `on`: applica pagina per pagina (max 500 change, max 20 pagine per
  chiamata) in transazioni locali con savepoint per change. Il cursore
  incrementale (`central_identity_pull_cursor`, seq centrale) avanza solo
  sulle pagine interamente registrate in inbox; una pagina con shape o
  seq non coerenti blocca il pull senza avanzare (`pull_response_invalid`).

Gateway: `identity_pull`/`identity_snapshot` richiedono dispositivo
registrato non revocato, owner = actor autenticato e segreto
corrispondente (stessi codici `device_*` del push). Lo snapshot dichiara
un tetto `snapshot_seq` (max seq alla prima pagina o valore fornito) e
restituisce solo change entro il tetto; il pull incrementale non ha
tetto. Il client ancora lo snapshot: rimanda il tetto ricevuto nelle
pagine successive e blocca (`pull_response_invalid`) pagine con tetto
diverso o change oltre il tetto; il gateway rifiuta
`snapshot_seq < since_seq` e `snapshot_seq` sul pull incrementale. La
risposta contiene solo change sanitizzati del change log
append-only; l'unica scrittura centrale è `last_pull_at` del
dispositivo.

Inbox locale (`identity_inbox`, migrazione additiva `2026-12-16-01`):
ogni change ricevuto è registrato una sola volta per `event_uuid` e
`central_seq` con esito `applied`/`duplicate`/`skipped_own`/`conflict` e
codice dichiarato. Il replay di una pagina è idempotente: nessuna
entità viene creata due volte. Gli eventi del proprio dispositivo sono
`skipped_own` (già presenti localmente) e aggiornano lo stato di
sincronizzazione.

Applicazione per entità (payload validato con le stesse regole del
producer C2, fail-closed): prodotti, alias (ambito globale o fornitore
risolto dalla chiave centrale; fornitore ignoto = placeholder creato,
mai match per nome), relazioni, decisioni umane append-only,
config/tracking **condivisi per prodotto tra tutti gli hotel** (D3).
Le decisioni con azione sospesa fino a C4 (`undo`, `resolve_conflict`,
`merge`, `archive`, `unarchive`) non sono applicate: diventano
conflitti dichiarati. Nessuna fusione automatica, nessun
ultimo-scrittore-vince: divergenza con outbox locale non confermata,
dipendenza mancante, prodotto locale divergente o change `conflict`
restano in inbox come `conflict` fail-closed verso C4. In particolare
le decisioni con dipendenze dichiarate ma assenti in locale (prodotto,
prodotto correlato, alias o `undo_of`) sono `conflict` con codice
`dependency_missing` e non vengono registrate come applicate; se
manca il prodotto ma l'alias esiste, il prodotto è risolto dall'alias.
Una relazione la cui chiave naturale esiste già con un UUID diverso è
`conflict` con codice `uuid_divergent`, mai adottata in silenzio. La
classificazione `shadow` coincide con `on` per decisioni sospese,
dipendenze mancanti e UUID divergenti, e il riepilogo dichiara
`incomplete` quando restano pagine da leggere.

Mappa UUID (`identity_uuid_map`): il ripuntamento locale→centrale è
registrato solo per ragioni umane dichiarate (`human_merge`,
`bootstrap_match`, `duplicate_confirmed`), mai da euristiche. Se un
prodotto distinto esiste già con l'UUID centrale, il ripuntamento è un
conflitto: nessuna fusione. L'applicazione è atomica per change: il
savepoint è confermato solo per esiti `applied`/`duplicate` e annullato
per ogni `conflict`, quindi un ripuntamento seguito da un conflitto
nello stesso change non lascia mutazioni committate. La cattura outbox
è soppressa durante l'applicazione, quindi i change ricevuti non
rimbalzano in push.

Asserzioni riga (`row_assertion`): in C3 erano sospese, da C6 si
applicano ai match locali (sezione C6); i change
`conflict` fino a C4 erano registrati in inbox come conflitti
dichiarati, mai applicati. L'`entity_uuid` di un'asserzione riga deve
essere il binding deterministico
`row_assertion_entity_uuid(row_key, product_uuid, invoice_source_hash)`
(la stessa derivazione del gateway): un UUID arbitrario rende la
pagina invalida. Diagnostica Salute dati: blocco `pull` con
cursore, conteggi inbox per esito, voci mappa UUID e riepilogo ultima
lettura validato per tipi e coerenza interna (scartato se incoerente);
CSV con righe `pull_cursor`, `pull_inbox`, `uuid_map_entries`.

## Conflitti e risoluzione C4

C4 è **codice preparatorio**, non attivazione operativa: gate G1–G5 e
catalogo UUID C7 restano separati. Nessun
automatismo e nessun ultimo-scrittore-vince: ogni risoluzione è una
decisione umana append-only.

- Gateway: `identity_conflicts` non è più `501`: elenca i conflitti
  centrali in sola lettura con la stessa autenticazione dispositivo del
  pull (registrato, non revocato, owner e segreto corrispondenti),
  paginazione per `conflict_id` (max 500) e filtro per stato.
- Riattivazione fail-closed (locale e gateway): decisioni `undo`,
  `resolve_conflict`, `merge`, `archive`, `unarchive` e prodotti
  `merged` non sono più sospesi a priori. Restano: barriera effetti
  finché la decisione non è ackata (un'entità è effetto solo se il suo
  evento è causale-successivo alla decisione, per `device_counter`);
  gateway che ricontrolla per ogni decisione referente, conflitto
  aperto per `resolve_conflict` (`conflict_not_open`), undo tardivo
  (`undo_vs_later_decision`), decisioni opposte (`decision_vs_decision`)
  e coerenza alias; resurrezioni terminali (prodotto archiviato/fuso,
  alias/relationship superseded/expired) ammesse solo con decisione
  centrale a supporto (`unarchive`/`undo`), altrimenti restano i
  conflitti storici `*_suspended_until_c4`. Le azioni confermanti non
  possono referenziare prodotti non attivi (`archive_vs_confirm`).
  Asserzioni riga: sospese in C4, riattivate in C6 (sezione C6).
- Locale: coda `identity_conflicts_local` alimentata da inbox `conflict`
  (in `on` il change in conflitto si materializza come voce aperta),
  esiti outbox in conflitto/dead-letter con `conflict_id` centrale e
  lettura centrale esplicita (`POST /sync/conflicts/fetch`): `off` non
  contatta il centrale, `shadow` registra solo un riepilogo
  diagnostico senza persistere voci, `on` inserisce/aggiorna le voci e
  chiude le copie locali di conflitti risolti a centrale.
- Risoluzione umana: anteprima impatto obbligatoria
  (`POST /sync/conflicts/{id}/preview`) con token legato allo stato
  corrente della voce, della risoluzione e dei parametri: token
  stantio = rifiuto. Risoluzioni per sorgente dichiarate: fusione
  assistita (`merge_products`, solo conflitti prodotto), `mark_different`
  (relazione `not_same`), `undo_decision` (con conferma consapevole
  obbligatoria se esistono decisioni successive sullo stesso
  `source_key`), `archive_product`/`unarchive_product`,
  `keep_central`/`keep_local`/`dismiss` come decisione append-only
  `resolve_conflict`. I parametri pertinenti alla risoluzione viaggiano
  nel corpo di anteprima e risoluzione e sono legati al token:
  `survivor_uuid` (sopravvissuto scelto per `merge_products`),
  `product_uuid` (bersaglio di `archive_product`/`unarchive_product`),
  `decision_uuid` + `confirm_conscious` per `undo_decision`;
  l'anteprima dell'undo dichiara target, decisioni successive e se la
  conferma consapevole è richiesta, quella di archive/unarchive il
  prodotto bersaglio e il suo stato. Il pannello UI li fa scegliere
  all'operatore e li invia identici alle due chiamate: cambiare un
  parametro invalida l'anteprima. D2: solo il PC primario in `on` applica; primario
  in `shadow` o PC non primario registrano solo una **proposta**
  (`status=proposed`), mai un'applicazione; `off` è sola lettura.
  `resolve_conflict` senza `conflict_id` centrale resta record locale
  non sincronizzabile (dichiarato, mai inviato come decisione centrale).
- Fusione assistita: ripuntamento transazionale di alias, righe
  fattura e relazioni (dedupe per chiave), config/tracking spostati
  solo se il sopravvissuto non li ha, assorbito `merged` con
  `merged_into_id` e mappa UUID `human_merge`. Undo della fusione:
  ripristina assorbito e i suoi alias dagli snapshot della decisione;
  config/tracking e righe fattura **non** tornano indietro (dichiarato
  in anteprima e nella decisione).
- Pull: le decisioni riattivate si applicano nel merito (merge con
  ripuntamento, archive/unarchive, resolve che chiude la voce locale,
  undo di merge/archive/resolve); i change `conflict` in `on` entrano
  in coda locale con codice `conflict_queued_c4`.
- UI Salute dati: pannello coda conflitti con sorgente/stato, select
  etichettata per risoluzione, anteprima obbligatoria prima della
  conferma, regioni `aria-live` per anteprima ed esito, D2 dichiarato;
  diagnostica con blocco `conflicts` (conteggi per stato/sorgente,
  proposte, ultima lettura centrale) in JSON/CSV/UI stessa shape.
  Test DOM/accessibilità D7: validatore fail-closed della coda e
  contratto sul componente (etichette, live region, anteprima).

## Bootstrap guidato C5

C5 è **codice preparatorio**, non attivazione operativa: i gate G2
(caricamento primario) e G3 (shadow altri PC) restano passi futuri su
PC reali con approvazione esplicita; qui solo strumenti locali, test e
simulazioni su gateway/Postgres locale. Il gateway TypeScript non
cambia in C5: inventario, backup, proposte e checkpoint sono locali;
il caricamento usa il push C2 esistente.

- Ruoli fatture (regola dichiarata, distinta dalle identità):
  le fatture le carica **solo l'amministrazione**, in formato
  **XML (FatturaPA)**, ed è la sorgente delle fatture; gli altri PC
  **consultano le fatture in sola lettura** e non importano nulla.
  Questo ruolo non coincide col primario identità D2 (che decide sulle
  identità prodotti) e la consultazione fatture è distinta dalle
  proposte identità D2 dei PC non primari. L'inventario dichiara il
  ruolo nel blocco `invoice_source` e **non assume import distribuito**:
  la copertura righe conta le righe presenti localmente, da qualunque
  canale legittimo arrivino.
- Inventario (`backend/app/identity_bootstrap.py`): sola lettura, soli
  conteggi (prodotti per stato/stato identità, alias confermati e
  rifiutati, decisioni umane, relazioni, config, tracking, fornitori,
  copertura righe con base dichiarata) più impronta SHA-256 degli
  UUID/stato: confrontabile tra PC senza nomi né dati personali.
  Registrato come run dichiarata (`identity_bootstrap_runs`). D1: lo
  strumento serve a **scegliere** il PC primario; la scelta non è mai
  automatica (`primary_choice.automatic: false` dichiarato ovunque).
- Report shadow/bootstrap dry-run (`POST /sync/bootstrap/dry-run`):
  in `off` è bloccato e dichiarato, senza scritture; in `shadow`/`on`
  calcola inventario e conteggio proposte in memoria
  (`dry_run: true`, `persisted: false`), senza persistere proposte,
  mappe o run oltre l'inventario dichiarato.
- Backup verificato: prima di applicazioni bootstrap (approvazione
  mappa, avvio caricamento) serve un backup SQLite creato con la
  backup API, `PRAGMA integrity_check` = `ok`, hash SHA-256 e
  dimensione registrati; validità dichiarata 24 ore
  (`bootstrap_backup_required` altrimenti). Il percorso del file non
  è esposto in diagnostica; DB in memoria = backup non disponibile,
  dichiarato. L'esito è nel blocco diagnostico `bootstrap`.
- Caricamento primario riprendibile: lo snapshot C2 alimenta l'outbox;
  il checkpoint è **derivato** dallo stato reale dell'outbox
  (totali/confermati/in attesa/bloccati, `resumable` e azione di
  ripresa dichiarati), mai un contatore separato che può divergere.
  `start` richiede sync `on`, primario confermato e backup fresco e
  registra/riprende la stessa run (idempotente); `resume` rilancia il
  push C2 esistente: eventi già confermati non vengono rispediti,
  duplicati centrali restano `duplicate` (verificato nella
  simulazione Deno/Postgres: batch, interruzione, replay, ripresa).
- Riconciliazione mappe UUID: proposte locali
  (`identity_bootstrap_map_proposals`) da evidenze conservative —
  alias confermato condiviso (+ codice fornitore = `evident`), alias
  solo o nome+codice = `candidate`, solo nome = `weak` — con
  attributi in conflitto esplicito (marca/gusto/unità/quantità) che
  escludono la proposta; coppie già mappate o con proposta chiusa non
  vengono riproposte. Generazione idempotente; in `off` rifiutata.
  Anteprima obbligatoria con token legato a stato/proposta
  (`preview_token` stantio = rifiuto) che dichiara blocchi e conflitto
  bersaglio. Approvazione umana: richiede sync `on`, primario
  confermato e backup fresco; registra la mappa con ragione
  `bootstrap_match` e la applica con la stessa macchina C3
  (`_apply_map_for`): bersaglio già presente come prodotto distinto =
  proposta `conflict`, nessun ripuntamento parziale, risoluzione
  demandata alla coda C4. Rifiuto = decisione append-only e proposta
  chiusa. Mai fusione automatica.
- Wizard Salute dati: blocco diagnostico `bootstrap` (passi wizard,
  ultimo passo, primario selezionato mai automatico, backup, checkpoint
  caricamento, conteggi proposte, voci mappa, gate dichiarati
  `future_gate`) in JSON/CSV/UI stessa shape reale, validatore
  frontend fail-closed e pannello accessibile con regioni `aria-live`:
  inventario, backup, ripresa caricamento e proposte con anteprima
  obbligatoria prima di approvare/rifiutare.

## Righe centrali con identità C6

- **Chiave e impronta**: ogni riga centrale ha `row_key` stabile
  `source_hash:indice` (posizione per id locale, stessa formula
  dell'asserzione) e `row_fingerprint` (hash di descrizione originale
  normalizzata + quantità + totale riga, calcolato dal gateway sui
  valori salvati): un re-import con righe riordinate o modificate si
  riconosce senza perdere la storia.
- **Sorgente unica**: `row_key`/fingerprint e le asserzioni nascono
  all'import XML dell'**amministrazione** (roadmap rielaborata D10);
  gli altri PC non producono righe né asserzioni proprie, le ricevono
  via pull e le applicano ai match locali in consultazione.
- **Upsert senza delete cieco**: l'azione gateway `upsert_invoice`
  aggiorna/inserisce per `row_key` sulle righe `current`; le righe
  sparite diventano `superseded` (mai cancellate: possono avere
  asserzioni), quelle che tornano vengono riattivate sulla stessa riga
  fisica. Le righe legacy senza `row_key` vengono agganciate per
  posizione (id crescente) **prima** dell'upsert keyed, riusando le
  righe fisiche: le prime N ricevono la `row_key` posizionale e sono
  aggiornate in place; le eccedenti rispetto al nuovo import (o quelle
  la cui posizione è già occupata da una riga keyed `current`)
  diventano `superseded`, mai cancellate. Agganciarle dopo l'upsert
  violerebbe l'indice univoco parziale C1 (conteggio uguale) o
  lascerebbe duplicati `current` (conteggio minore). Esito
  dichiarato: `rows`, `rows_superseded`, `rows_with_identity`,
  `rows_identity_suspended`, `legacy_rows_keyed`,
  `legacy_rows_superseded`, `legacy_rows_unkeyed` (sempre 0 con
  l'aggancio anticipato: ogni legacy è agganciata o superseded).
- **Identità da contratto validato**: le colonne identità della riga
  vengono scritte solo da un `product_identity` (`product-identity-v1`)
  valido fail-closed — mode `on`, reliable/applied, banda/stato
  `confirmed`/`auto_high` coerenti, prodotto attivo e
  `identity_state=confirmed` — **e** presente nel registro centrale
  attivo/confermato; in caso contrario l'asserzione resta sospesa
  (riga senza identità affidabile, mai prodotti canonici impliciti da
  una riga). Un re-import senza contratto valido non azzera mai
  un'identità affidabile già presente. Il gateway non legge mai
  `supplier_id_local`: l'autorità fornitore è la chiave centrale
  (partita IVA/codice fiscale). Descrizioni originali immutate.
- **Asserzioni riattivate**: l'evento `row_assertion` non è più sospeso
  (il codice storico `row_assertion_suspended_until_c6` resta nel
  vocabolario solo per i replay degli esiti C2–C5). Locale: cattura
  transazionale su match affidabili (before_flush, hook bulk matcher
  `capture_row_assertions`, snapshot di attivazione per ultimi dopo
  prodotti/decisioni) e dipendenza push dal prodotto. Gateway: prodotto
  non centrale, riga centrale assente/senza `row_key` o identità
  affidabile divergente a parità di `row_key` = conflitto
  `row_assertion_divergent` verso la coda C4 (mai LWW); stessa identità
  = `duplicate_row_assertion`/replay `duplicate_event` (coerenza replay:
  l'esistenza centrale di un'asserzione è il suo change nel log).
  Pull: prodotto mancante = `dependency_missing`, prodotto
  archiviato/provvisorio/legacy = `row_assertion_identity_invalid`,
  fattura/riga assente = `row_assertion_row_not_central`, match locale
  affidabile divergente = `row_assertion_divergent` senza
  sovrascrittura; shadow classifica con la stessa risoluzione
  (would_apply/conflict), nessuna scrittura.
- **Interazione normalizzazione C5**: le asserzioni portano solo
  identità di riga; i valori di normalizzazione (pezzi/contenuto) non
  viaggiano nelle righe ma come config condivisa C2/C5, e una config
  divergente resta conflitto `config_divergent` C4 — un completamento
  di normalizzazione non cambia mai l'identità di una riga né la sua
  descrizione originale.
- **Diagnostica**: la chiave storica `row_assertions_suspended_until_c6`
  resta nel contratto diagnostico ma da C6 conta le asserzioni riga
  affidabili sincronizzabili (base dichiarata in
  `row_assertions_basis`); lo stato di viaggio vive nell'outbox per
  entità. Etichetta UI aggiornata («Asserzioni riga affidabili (C6)»).
- **Limiti dichiarati**: le superfici legacy di consultazione centrale
  (RPC dettaglio e vista di ricerca) non filtrano ancora
  `row_status='current'`: le righe `superseded` restano conservate e
  riferibili, il loro consumo economico è C7. Nessun test su Supabase
  produzione, gateway deployato o PC reali.

## Catalogo online per UUID C7

- **Catalogo v2 derivato**: `eye_identity_product_catalog` (creato in
  C1) è popolato da `eye_identity_refresh_catalog()` — eseguibile solo
  da `service_role`/connessione server, anche via azione gateway
  `identity_catalog_refresh` dietro flag server — da registro identità
  + righe `current`: solo prodotti attivi e `identity_state=confirmed`,
  statistiche affidabili solo da righe `identity_reliable`. Il refresh
  è una rigenerazione completa dichiarata (conteggi restituiti), mai
  una fonte di verità.
- **Esclusi dichiarati con motivo**: una riga `current` è esclusa dal
  consumo v2 con motivo macchina da
  `eye_identity_row_exclusion_reason`: `missing_identity` (nessun
  product_uuid), `product_not_active_or_confirmed` (prodotto assente,
  non attivo o non confermato), `identity_not_reliable` (asserzione
  presente ma non affidabile). Le righe `superseded` non sono escluse:
  sono fuori per stato, conteggiate a parte nella coverage.
- **RPC di lettura v2** (stesso pattern credenziali delle RPC v1,
  `SECURITY DEFINER`, execute solo via credenziale applicativa):
  `eye_identity_product_page` (omonimi distinti per UUID, ordine
  `canonical_name, product_uuid`, totale reale, `limit` cappato a 500
  dichiarato, `offset`, `has_more`/`truncated` coerenti),
  `eye_identity_product_detail` (prodotto, alias confermati,
  config/tracking, history solo da righe `current` affidabili con
  totale e troncamento dichiarati, righe escluse con motivo),
  `eye_identity_coverage` (current/superseded/reliable/excluded con
  motivi e somme che devono quadrare) e
  `eye_identity_catalog_compare` (confronto shadow v1/v2 con stessi
  filtri: totali per versione, omonimi spezzati in v2, nomi solo in v1
  o solo in v2, divergenze come codici macchina).
- **Superfici di consultazione filtrate**: la vista
  `eye_central_invoice_search` entra nelle migrazioni del repo e
  filtra `row_status='current'`; le RPC v1 `eye_central_invoice_detail`
  e la history di `eye_central_product_detail` mostrano solo righe
  `current` (firma e risultato invariati). Le `superseded` restano
  conservate e riferibili, mai nel consumo economico.
- **Gate G5 (switch UI)**: il default resta il catalogo per nome v1.
  Il backend espone le letture v2 su rotte affiancate
  `/central/catalog-v2/*` con envelope dichiarato (`catalog_mode`,
  `gate_g5_approved`, `serving: 'shadow_preview'|'uuid'`) e le rotte
  online frontend `/central/catalog-v2/*` rispondono sempre
  `serving: 'shadow_preview'`: lo switch diventa effettivo solo con il
  setting locale `central_catalog_uuid_mode='uuid'`, che è la
  registrazione dell'approvazione del gate G5 di Domenico dopo un
  periodo di sync stabile. Diagnostica Salute dati: blocco `catalog`
  (mode, default `name`, gate approvato, catalogo attivo, confronto
  shadow disponibile) validato fail-closed lato frontend.
- **Validazione consumer fail-closed**: il backend valida le risposte
  RPC v2 (UUID canonici, totale coerente con offset/pagina, `has_more`
  coerente, somme esclusioni della coverage che quadrano, UUID del
  dettaglio uguale al richiesto); shape incoerente = v2 non disponibile
  dichiarato, mai numeri inventati o fallback silenzioso a identità
  non verificate.
- **Limiti dichiarati**: nessun test su Supabase produzione, gateway
  deployato, PC reali o DOM/browser reale; il refresh è manuale via
  gateway (nessuna schedulazione automatica in C7); le RPC v1 per nome
  restano disponibili e invariate nella firma.

## Test C1/C2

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
- `supabase/tests/identity_sync_push_test.ts`: su Postgres locale di test
  register idempotente, referente multi-prodotto union-find, referente
  separato recuperato con counter nuovo (outcome append-only per tentativo),
  push shape reale
  prodotto/alias/config/decisione/asserzione riga, replay duplicate,
  alias divergente e config da base vecchia in conflitto senza LWW,
  suggerito rifiutato con batch che continua, decisione opposta di altro
  dispositivo in conflitto, shadow con rollback senza persistenza,
  dispositivo revocato rifiutato. UUID/codici univoci per run: ripetibile
  sullo stesso DB.
- `backend/tests/test_central_identity_sync_c2.py`: off senza cattura,
  snapshot stabile senza id locali/testo libero, coalescing e rollback
  transazionale, ack/conflict/dead-letter, backoff e ripresa, risposta
  incoerente senza ack, decisione di altro actor pending, shadow senza
  scritture locali, asserzione riga solo affidabile in `on`, chiave
  fornitore debole, diagnostica Salute dati, API sync e migrazione locale
  additiva ripetibile con backup.
- `supabase/tests/identity_sync_pull_test.ts`: su Postgres locale di test
  pull paginato con cursore, snapshot con tetto coerente, snapshot
  multipagina ancorato al tetto della prima pagina, tetto incoerente col
  `since` rifiutato, `snapshot_seq` sul pull incrementale rifiutato,
  dispositivo ignoto/revocato/segreto errato, flag spento legacy.
- `backend/tests/test_central_identity_sync_c3.py` e
  `test_central_identity_sync_c3_verifica.py`: off/shadow/on, replay,
  snapshot ancorato e bloccante su tetto cambiato o change oltre tetto,
  mappa UUID atomica (rollback su conflict, pre-check multi-prodotto),
  decisioni `dependency_missing` e prodotto risolto dall'alias, relazione
  `uuid_divergent`, shadow `incomplete` e classificazioni coerenti con
  `on`, binding UUID asserzione riga valido/arbitrario, `last_pull`
  validato, diagnostica e migrazione idempotente.
- CI `central-identity`: `deno check` gateway e il comando esistente su
  `supabase/tests/identity_integration_test.ts`, che importa e registra anche
  i test C1/C2 qui sopra (schema/push ignorati senza database locale di test).
- `backend/tests/test_central_identity_sync_c2_review.py`: primario/blocco,
  weak checksum, sospesi C4/C6, duplicate candidate visibile, >400 actor,
  dipendenze, supplier/config reassign, terminali snapshot e benchmark
  2.000 prodotti inventati.
- `backend/tests/test_central_identity_sync_c2_riverifica.py`: terminale
  pre-push cancellato, off→on stale/tombstone/downgrade, effetti undo
  sospesi, shadow >200 dependency-aware, summary shape reale product_review,
  provenienza/range fail-closed, weak forme legali/unicode, counter floor/
  device mismatch, dipendenza mancante riparata.
- `backend/tests/test_central_identity_sync_c2_finale.py`: ciclo shadow
  prodotto/referente, segreto locale (generazione/retention/non esposizione/
  blocco se mancante), referente alias/decisione al cap, acked mancanti,
  errori register/revoke/transfer e mapping router.
- `backend/tests/test_central_identity_sync_c2_verifica.py`: counter di
  spedizione assegnato al claim (altro actor/retry stabile/barriera esito
  ignoto), referente multi-prodotto e ackato, effetto undo sticky da
  snapshot, shadow catena union-find entro cap 200, dead-letter retry come
  nuovo evento, deactivate primario locale, device cambiato recuperato.
- `backend/tests/test_central_identity_sync_c2_verifica2.py`: barriera
  minimo shipping/actor spedizione, shadow post-push ackati identici e
  offset counter, tombstone senza payload, timestamp vuoti, rotazione
  recoverable con ordine entità, register claim solo post-conferma,
  shadow parziale, closure oltre cap, ack revision non avanzata.
- `backend/tests/test_central_identity_sync_c2_verifica3.py`: deadlock
  barriera×dipendenza/referente ruotato cross-actor e cap, recoverable base
  mutata/sticky C4/condizionali, UUID uppercase legacy, diagnostica crash/
  shape/referente/CSV e shadow parziale/last_shadow.
- `frontend/tests/identitySync.test.ts`: validator shape reale/cross-field e
  risultati azione, shadow parziale con denominatori, summary/tone (sospesi
  attesi/off/pushing), messaggi con basi/sottoinsiemi/codici e risposta
  vuota/incoerente non confermata.
- `supabase/tests/fixtures/producer_snapshot_events.json`: envelope generati
  dal producer backend su dati inventati (segreto chiaramente finto, coppia
  provisional+referente), validati dal gateway (shape reale producer→gateway).

Limiti dichiarati: nessun test su Supabase produzione, gateway deployato, PC
reale o DOM/browser DataHealth; pull/applicazione locale C3 e risoluzione
conflitti C4 non ancora
implementati (i conflitti C2 sono registrati e dichiarati, non risolubili da
UI); asserzioni riga C6 sospese; catalogo online resta per nome dichiarato
non verificato finché C7/G5.


## Verifica C2 117fbd8

- Barriera: escape root-only ammesso se earlier pending è permanentemente ineleggibile (actor diverso, payload invalido, dipendenza permanente); vietato per backoff, pushing o eleggibilità temporanea.
- Ledger: replay esatto o mismatch `event_uuid` con counter nuovo consuma quel counter; riuso successivo respinto.
- Recoverable loop-prone (`identity_state_upgrade_without_decision`, referenced missing/not-confirmed, db recoverable, counter reused): attempts preservati in rotazione, backoff esplicito, cap 8 tentativi; upgrade ruota prima solo con evidenza referente ackata più recente.
- Shadow: representative clash alias scelto tra overlap reali di validità e scope/codice; relazioni per categoria/direzione; duplicati prodotto per attributi completi; decisioni per `source_key` e `idempotency_key`.
- Gruppo provisional: config, tracking e relationship verso provisional sono accettati solo se il prodotto è referenziato da alias/decisione confermata nello stesso gruppo o già ackato; senza referente restano conflict recoverable.
- Diagnostica: entity/status `unknown`, invalid in tutti gli status, codici macchina sicuri fuori vocabolario dichiarati come warning, shadow bloccato `mode_changed`, `legacy_invalid`, counter spedizione invalido, `last_shadow`/`last_push` sanitizzati e verified primario solo coerente. CSV distingue missing da zero. Seed outcome accepted senza change/seq/revision coerenti o conflict non aperto non produce ack; outcome esatto device corrente prevale su outcome altro device. Upgrade evidence include related_product_uuid e mark_variants; db_constraint recoverable solo 23502/23503/23514/23P01.

## Verifica C2 403de67

- Gruppo provisional locale/shadow/gateway: config, tracking e relationship
  viaggiano con prodotto provisional e referente alias/decisione nello stesso
  batch; referente già ackato coerente (payload completo, hash, provenienza,
  validità temporale) soddisfa anche se assente localmente. Closure con
  backtracking: referente alternativo valido non è avvelenato da referente
  clash/ineleggibile o dipendente fallito; verifica finale referente prima
  del commit gruppo, mai provisional orfano se alias referente viene
  superseded/retarget nello stesso batch.
- Barriera: root sospeso con shipping assegnato ed envelope conservato blocca
  indipendenti ed è dichiarato `barrier_root_suspended`; gateway propaga
  barriera sospesa da undo_of/conflict_id/merge/alias al prodotto e blocca
  decisioni effetto, senza barriera da eventi invalidi/counterRejected.
- Replay: duplicate senza seq/revision su replay già tentato diventa marker
  locale `duplicate_without_revision` senza invalidare altri risultati;
  conflict senza conflict_id è outcome noto; gateway replay
  duplicate_content/decision/idempotency, conflict senza ID/risolto e
  replay-del-replay non diventano counter_reused permanente.
- Recoverable: cap/backoff per tutti i codici, evidenza solo referente/state
  ackato coerente non futuro; cap superabile una volta con evidenza nuova,
  gateway retry_after/cap tentativi ed evidenza challenger con conteggio.
- DB infra gateway: classificatore condiviso; solo vincoli dati producono
  outcome evento, infra/schema/privilegi/unknown = 503 senza outcome con
  Retry-After; commit ambiguo dichiarato outcome_unknown.
- Diagnostica/CSV/UI: shipping assigned/unknown/min solo counter >0,
  invalid/duplicate/barrier/recoverable cap-backoff separati,
  `sync_mode_invalid`, `counter_setting_invalid`,
  `central_primary_verified_mismatch` per qualsiasi evidenza verified
  incoerente, referente basis pending/suspended/pushing + dipendenti,
  last_shadow strict speculare validator UI, CSV missing≠zero anche mappe
  vuote con totale positivo e tipi invalidi.

## Verifica C2 a370a6e

- Barriera: root `suspended` con shipping assegnato blocca indipendenti
  anche se già tentato (esito centrale potenzialmente ignoto); summary con
  `barrier_root_suspended`/`barrier_root_actor_mismatch`/
  `barrier_root_invalid`/`barrier_root_backoff`/`barrier_root_dependency`/
  `barrier_root_limit`. Diagnostica shipping raw-safe: testo/reali/zero/
  negativi invalidi dichiarati, mai crash né assegnati.
- Referente gateway: ricerca polinomiale cancellazione iterativa + greedy
  (max 96 trial), 1 clash tra 10-12 validi non avvelena il core, coppie
  >12 conservate; decisione referente include alias citato nel core.
  Locale/shadow: closure config/tracking/relationship richiede referente
  anche con prodotto provisional ackato; shadow minimal con potatura,
  provisional attivo senza referente mai inviato da solo.
- Recoverable: cap 8 anche su outcome `rejected`, attempts gateway solo
  da prior coerenti con ledger, evidenza solo ackata coerente
  (payload/hash/stato/provenienza, timestamp non futuro oltre skew),
  conditional-ready non bypassa backoff, retry clampato 0-3600 anche con
  prior futuro, cap superabile con evidenza ackata nuova.
- Archive pre-C4: archive causale con `base_revision` coerente è chiusura
  terminale anche con referente alias/decisione (evidenza storica);
  dopo archive l'alias terminale è ammesso. Archive provisional senza
  referente ammesso. Divergenza concorrente resta `base_revision_divergent`.
- `last_shadow`: skipped snapshot esclusi non sono sottoinsieme di
  `events` (solo `skipped_limit` lo è); invarianti batch/conflict_opened/
  codici per status/error_code solo se blocked, speculari backend/UI.
- Prior/seed gateway: prior altro device non avvelena, settled cross-device
  duplicate, outcome code allowlist per status, seed accepted senza
  entità/change non ackato, referente seed riverificato con validatore
  producer, classificatore DB senza prefisso `23`.
- Mode setting canonico esatto (`" ON "` = off + invalido), counter
  setting oltre 2^53-1 invalido fail-closed, classificatori
  recoverable/suspended/sticky exact, CSV mappe/summary tipizzati
  (invalido = missing), validator UI device_mismatch/action matrix.

## Verifica C2 c9b38b7

- Invalid/dead-letter: payload localmente invalido = suspended
  `invalid_payload_local` con shipping risolto; gateway `*_invalid` su
  payload localmente valido = dead-letter col codice gateway conservato,
  mai loop di rispedizione. Invalido strutturale (UUID/entity/hash) chiuso
  localmente suspended, indipendenti procedono; batch invalid non è più
  dead-letter generico.
- Barriera: root escape con stessi gate actor/device/backoff/earlier;
  claim rivalida barriera/eleggibilità sotto write-lock e rescanna se la
  selezione è stale. Gateway: root prodotto merged, root precomputed
  sospeso C4 (replay/backoff/cap) e closure su tutti i riferimenti evento/
  summary fanno barriera intra-batch; undo/resolve con target assente non
  sono resolved.
- Recoverable: evidenza cap solo pertinente al codice, ackata coerente con
  hash esatto, non futura, più nuova dell'outcome e consumata una volta
  (watermark locale `recoverable_evidence_at`; gateway: evidenza centrale
  successiva all'ultimo outcome). Referente pending bypassa backoff solo
  se syncabile/confermante, coerente, device compatibile e backoff scaduto.
- Diagnostica/CSV/UI: referente relationship conta 2 prodotti (bound shape
  reale), primario ID uguali senza conferma by/at = non confermato,
  oldest con timestamp invalidi contati per status
  (`*_invalid_timestamp_events`, oldest solo da timestamp validi),
  assigned/min su pending+pushing+suspended, last_push con
  `conflict_opened` persistito e shape strict, last_shadow
  `conflict_opened <= accepted+duplicate+conflict` e codici
  accepted/duplicate esatti, validator azioni mode_changed/device canonico
  (UUID v1-v5 variante 89ab), CSV cross-field incoerente = missing
  dichiarato, mai zero.
- Gateway validator: chiavi prototipo (`toString`, `constructor`,
  `__proto__`) in action/summary rifiutate senza throw né persistenza;
  replay outcome codici permanenti/conflict completi e metadata
  recoverable su replay esatto senza incrementare attempts.

## Verifica C2 2fc003f

- Root strutturale locale: UUID/entity/hash/change_type/counter corrotti
  (anche raw SQLite testo/reali/negativi) chiudono suspended
  `invalid_payload_local` dichiarato, mai riattivati pending né spediti;
  shipping risolto solo dall'owner (cross-actor resta barriera finché
  l'owner chiude senza spedire), shipping_counter corrotto conservato come
  evidenza e non barriera assegnata. Evento oltre 8192 byte: dead-letter
  `event_too_large` stabile al claim, mai spedito. Claim `pushing` con
  `claimed_at` futuro oltre skew 5 minuti (o non parsabile) recuperato come
  scaduto dichiarato. Conflict `*_invalid` = dead-letter stabile come
  rejected (payload locale invalido = suspended locale).
- Referente pending bypassa backoff recoverable solo se eleggibile in
  closure (earlier/actor/change_type/counter/device/backoff/envelope);
  referente ineleggibile non ruota né ack da solo il dipendente.
- Gateway cap recoverable: sblocco solo se la precondizione del codice è
  ora soddisfatta (riferimenti presenti per `referenced_product_missing` e
  affini, referente alternativo/terminale per orfani provisional, alias
  coerente per decisione-alias, entità presente per base seed) o, per db
  recoverable, entità pertinente cambiata nella finestra
  (ultimo tentativo, ora DB + 5s]; evidenza irrilevante/futura non sblocca,
  tentativo sbloccato la consuma. Codici sospesi C4/C6 e counter riusato:
  nessuna evidenza centrale sblocca il cap. Referente seed senza change
  log coerente non è ackato; outcome seed con SQLSTATE sconosciuto è
  incoerente (`device_counter_reused`), non replay stabile.
- Barriera gateway: closure bulk alias→prodotto→`merged_into` a catena,
  decisione→riferimenti, summary alias/prodotto, incumbent/challenger
  conflitto; target merged payload e centrale entrambi conservati; root
  sospeso rifiutato per counter/validazione con dipendenza nota blocca i
  dipendenti intra-batch, indipendenti liberi.
- Selezione referente gateway lineare in savepoint (candidato applicato al
  massimo una volta per passaggio), rappresentanti per need ordinati per
  diversità (coppia necessaria >12 con decoy), budget tentativi adattivo e
  deadline selezione sotto advisory lock; copertura parziale fail-closed.
- Diagnostica referente: tombstone superseded/expired/archived/merged e
  config/tracking/relationship di prodotto ackato confirmed coerente non
  contano come bloccati. CSV: solo valori validati/coerenti esportati,
  missing/incoerente = cella vuota con nota (mai 0/false inventati),
  timestamp corrotti/futuri vuoti, codici fuori vocabolario non esportati,
  last_push/last_shadow incoerenti vuoti in blocco. Validator azioni:
  `mode_changed` solo push verso off/shadow.

## Verifica C2 8de7ab3

- `shipping_actor` è normalizzato (strip/NFC/casefold, blank = nessun owner)
  in ogni confronto root/claim/barriera: root strutturale con owner blank o
  stesso actor in forma non canonica chiude suspended e risolve shipping;
  owner diverso resta barriera finché non chiude lui.
- Referente decision/alias bypassa il backoff recoverable solo se tutta la
  closure è eleggibile: dipendenze `related_product_uuid`/`alias_uuid`
  dead-letter, suspended o in backoff rendono il referente ineleggibile e
  il prodotto resta in conflict/backoff, mai ackato da solo.
- Cap recoverable locale: evidenza pertinente ackata nello stesso
  batch/timestamp dell'outcome cap sblocca una volta
  (`evidence_at >= updated_at`); watermark consumato strettamente precedente
  impedisce il riuso. Gateway: evidenza cap pertinente applica subito,
  senza rinvio dal backoff residuo.
- Tombstone config all-null e tracking `enabled=false` sono esenti dal
  requisito referente in locale, diagnostica e gateway (come alias/
  relationship terminali), se il prodotto esiste localmente.
- Timestamp/attempts raw corrotti in outbox/state non crashano push né
  diagnostica: sanitizzazione raw pre-pass sotto write-lock, evento tentato
  corrotto chiuso suspended `invalid_payload_local` dichiarato con shipping
  risolto solo owner/blank, `next_attempt_at` corrotto clampato a +1h,
  attempts corrotti marker strutturale stabile.
- Validator frontend shape reali: `mode_changed` dry-run bloccato con
  destinazione off/shadow/on; `mode_or_primary_changed` pre-summary
  (`persisted=false,pushed=0`) e summary persistito con mode corrente
  off/shadow/on sovrascritto dalla diagnostica; messaggi mai "sync spenta"
  o "nessuna scrittura" per push bloccato/persistito.
- Diagnostica referente: ref inventate/non-UUID ed entity mismatch contano
  come payload invalidi, non come referente bloccato. CSV/frontend/backend
  condividono vocabolario codici producer per prefisso: suffisso generico
  non rende noto un codice (`banana_invalid`, `db_unique:banana`,
  `gateway_http_599` fuori vocabolario/non esportati; SQLSTATE e status
  HTTP producer reali noti).
- Gateway selezione referente: deadline globale multi-componente sotto
  advisory lock oltre al budget per-componente; oltre il globale copertura
  parziale fail-closed, dipendenti scoperti in conflitto recoverable senza
  `applyOne`, nessun provisional orfano.
- Precedenza deterministica: envelope oltre 8192 byte mai tentato/assegnato
  = dead-letter `event_too_large` anche se strutturalmente invalido;
  tentato/assegnato strutturalmente corrotto resta suspended dichiarato.
  Conflict/rejected `invalid` e `*_invalid_*` (es. `config_invalid_extra`)
  chiudono come `*_invalid`: dead-letter se payload locale valido,
  suspended locale se invalido, mai loop.
- Timestamp producer diagnostici (`last_push`, `last_shadow`, oldest,
  verified) futuri oltre skew 5 minuti sono invalidi in backend, frontend
  e CSV; `decided_at` payload mantiene tolleranza gateway separata.

## Verifica C2 bc80c84

- Actor con caratteri di controllo/Cf non è identità valida: root con
  `shipping_actor` contenente NUL/zero-width non deadlocka la barriera e
  push actor corrotto non viene spedito. `shipping_actor` senza
  `shipping_counter` assegnato è prenotazione owner: solo lui può
  claimare, envelope mai con actor diverso dall'autenticato.
- Referente decision: dipendenza `related_product_uuid` in conflict
  recoverable/backoff o pushing rende il referente ineleggibile per il
  bypass backoff; solo il prodotto root in conflict recoverable ruota
  nella stessa closure.
- Diagnostica: `acked_decisions_missing_local` conta solo state decision
  ackati coerenti (status/revisione/payload/hash/UUID); referente pending
  con dipendenza permanente non è disponibile e il prodotto resta
  dichiarato `referente_blocked`.
- Tombstone config/tracking esente referente solo con prodotto già ackato
  centrale; prodotto provisional locale senza state ackato sospende
  `dependency_missing_local` dichiarato, mai pending per sempre.
- Gateway barriera reverse: retarget alias/relationship dal prodotto root
  sospeso è bloccato usando i riferimenti centrali correnti, anche se il
  payload nuovo punta altrove. Deadline selezione referente con fetta equa
  del budget globale per componente; replay cap `retry_after_seconds`
  decade col tempo trascorso; sola riga config/tracking/relationship senza
  prodotto referente non sblocca il cap.
- Vocabolario codici producer esatto backend/frontend/CSV: prefisso noto
  con suffisso inventato (`product_banana_invalid`) è `unknown`/incoerente,
  mai esportato come codice noto. Validator frontend:
  `mode_or_primary_changed` persistito richiede `blocked=true`.
- Raw outbox: status sconosciuto e attempts enormi chiudono suspended
  `invalid_payload_local` stabile; candidati referente locali con diversità
  di firma (cap 24/tipo) contro decoy oltre i primi 12.

## Verifica C2 6d372e2

- Actor canonica unica locale/gateway: `strip().lower()`, niente
  casefold/NFC (`ß` non equivale a `ss`, `ß×61` valido, nessuna
  collisione `ß×60`/`s×120`); lunghezze in code point anche gateway
  (61 emoji valide). Actor >120, formula o controllo/Cf non è identità:
  `shipping_actor` invalido non crea owner né deadlocka indipendenti,
  `set_sync_mode` valida come push, envelope valida actor e bound
  counter/base max-safe, `_text_ok` replica `isText` gateway
  (`decided_by="=admin"` invalido locale, non dead-letter).
- State ackato usato solo se coerente (`_coherent_acked_payload`,
  revision max-safe): esenzione tombstone, soppressione enqueue,
  snapshot, repair e referente non si accontentano di `revision > 0`.
  Tombstone con state incoerente suspended dichiarato
  `dependency_missing_local`, mai pending muto; outcome conflict non
  sovrascrive lo snapshot ackato coerente (evidenza cap preservata,
  ruota una volta). Diagnostica nuova metrica
  `acked_state_incoherent` in JSON/UI/CSV.
- `referente_blocked` replica eleggibilità earliest closure: earliest
  dipendenza dead/suspended/invalida/attempts enormi blocca dichiarato,
  referente dietro earlier eleggibile è disponibile, dependent con
  earlier permanente stessa entità non è over-taint referente.
  Attempts bound 1.000.000 in diagnostica/referente/cap.
- Gateway barriera reverse completa: closure segue anche
  `merged_into` all'indietro (catene 1-3 anelli) e prodotto→alias;
  retarget alias/relationship, decision alias-only, alias terminale e
  tombstone su prodotto merged verso root sospeso bloccati, incluso
  cap `decision_effect`. Deadline: slice riservata anche ai dipendenti
  coperti (deferiti recoverable oltre slice, componenti successive non
  affamate). Decoy firme distinte >12: pre-screen isolamento esclude
  infeasible per clash/provenienza, coppia valida trovata.
- Vocabolario outcome gateway allowlist esatta status×codice (niente
  suffissi inventati replayati); `dependency_missing_central`, codici
  template validator e `forbidden_field:*` normalizzato coerenti
  backend/frontend/CSV. `last_acked_seq` clampato al max seq reale;
  evidence referente/change paginata con bound dichiarati
  1000/2000/1000 e filtro revision. Replay cap `retry_after` dal più
  recente outcome matching, outcome futuro oltre skew incoerente, cap
  `decision_effect` con root risolto non resta chiuso,
  `device_counter_reused` retry dichiarato 30s.
## Verifica C2 8599822

- Payload corrotto fail-closed prima di hash/serializzazione/digest:
  surrogate lone, depth/nodi/stringhe oltre bound, cicli e huge sono
  invalidi locali o `payload_too_deep`/`event_too_large` gateway, mai
  crash. Payload locale allowlist per entità e summary decision mirror
  gateway: extra innocui/forbidden non diventano evidence ackata né
  hash divergente; extra summary decision conteggiati una volta nel
  risultato e nel totale batch, response extra bound/coerente.
- Actor/decided_by/owner/auth: solo forma canonica esatta producer
  `strip().lower()` già applicata, 1..120 code point, niente Cc/Cf
  (C1 incluso), surrogate, formula o non-stringa coercita. Vale per
  alias/relationship in ogni status, decision actor, envelope,
  provenienza, `aliasSyncable`, evidence centrale SQL+revalidazione,
  register/revoke/transfer/push owner. Username/PIN gateway strict
  stringa. Testo libero producer rifiuta C1/surrogate; `_clean`/CSV
  rimuovono Cf/surrogate prima del controllo formula.
- `acked_state_incoherent`: base dichiarata righe state grezze prima
  del dedup per entità (`acked_state_incoherent_basis` JSON/UI/CSV);
  duplicato incoerente nascosto da state coerente, status
  `ACKED`/`acked `/sconosciuto con payload e revision
  testo/float/negativa/bool/oltre max-safe sono contati. Evidence
  referente ackata solo da state preferito per entità: terminale
  preferito cancella referente precedente.
- Referente cap dichiarato: firma alias senza `alias_uuid` (diversità
  reale), cap push 24/tipo e shadow 12/tipo; truncazione candidati
  eleggibili = `skipped_limit`/temporaneo, mai permanent o escape
  root-only. Basis diagnostica dichiara cap non considerato.
- Cap `decision_effect_suspended_until_c4`: root assente dal batch
  non è evidenza e non sblocca; sblocca solo root presente nel batch
  e provato risolto a centrale, senza root non risolto che copra i
  riferimenti. Locale resta fail-closed al cap senza loop.
- Deadline pre-screen gateway: riserva 40% tentativi e finestra a
  selectCore; budget/deadline controllati e tentativi conteggiati per
  prodotto need, supporto e candidato; slice componente dinamica sul
  tempo globale residuo/componenti rimaste anti-starvation. Singolo
  `applyOne` resta soft-deadline dichiarato.
- Doppio conteggio: `conflict_opened` e recoverable/cap/backoff
  dichiarati sottoinsiemi in UI; label last_shadow non somma
  `conflict + conflict_opened`. Validator frontend basis bounded
  senza Cc/Cf/C1/surrogate.

## Verifica C2 1c705ed

- Enum payload non-stringa (`[]`/`{}`) fail-closed locale senza crash
  diagnostica; JSON locale/gateway response rifiuta chiavi duplicate e
  costanti non finite, DAG condiviso bounded accettato, cicli respinti.
- Cap 200: bound nodi per evento, non batch; 200 eventi validi con extra
  bounded non diventano `payload_too_deep` permanente. Codici batch-level
  sono retryable locali, mai dead-letter per-evento. Body gateway
  null/non-oggetto = 400; duplicate top-level anche con escape Unicode e
  whitespace arbitrario respinte.
- Evidenza cap consumata una volta tramite fingerprint
  revision/hash/stato/change (`recoverable_evidence_key` locale,
  `cap_evidence_key` outcome centrale): duplicate ack/touch/precondizione
  stantia non riaprono il cap. Referente centrale richiede change +
  outcome + ledger coerenti, device con hash segreto e non revocato al
  tempo del change; ramo decisione riverifica alias completo e undo
  provenuto. Alias validità UTC, anni 1900-2100, stato `expired`
  terminale dichiarato.
- Deadline: push locale non inizia nuovi batch oltre 150s
  (`push_deadline_exceeded`); gateway deferisce oltre 12s e applica
  statement timeout residuo per evento, closure cappata fail-closed.
- Summary after ghost respinto, riferimenti summary verificati esistenti
  in apply; extra failBatch/normale coerenti e bound totale 200.000;
  forbidden code sanitizzato. Outcome seed entity×codice e duplicate
  change actor/device/counter verificati.
- Clean Cf/Cs/NBSP, actor/testo senza spazi Unicode non canonici, CSV
  frontend/backend parity NBSP numerico/testo, Cf e formula fullwidth.
  Basis referente reale entro cap condiviso 400 JSON/UI/CSV; validator
  frontend ghost mode/row-assertions/codici/timestamp/map cardinality e
  verified oltre 30 giorni dichiarato da riverificare.
## Verifica C2 4c20549

- Payload corrotti con valori unhashable in enum, marker, `row_key`/hash e
  dipendenze sono fail-closed senza eccezioni che blocchino cattura,
  diagnostica o push; tipo entità/UUID mancanti non creano eventi.
- Il vocabolario outcome è mirror esatto gateway per status: unità prodotto,
  mismatch summary UUID, `duplicate_product_candidate`, codici recoverable /
  suspended / invalid segmentati e cap gateway con SQLSTATE dati riconosciuti.
  La risposta push accetta la shape reale (`server_contract_versions`,
  `last_acked_seq`, duplicate candidates) e rifiuta code/top-level/extra
  incoerenti; l'extra per risultato è cappato a 1.000 e il totale è
  proporzionato ai risultati.
- `payload_too_deep` per-evento è deterministico e chiude in dead-letter;
  a livello batch il gateway lo intercetta prima della transazione, senza
  ledger/outcome parziali. Il retry da eccezione trasporto per batch/body
  troppo grandi è bounded; la deadline locale di 150 secondi è ricontrollata
  dopo la selezione e prima del claim.
- Seed device legacy non canonico non viene sovrascritto se esiste qualunque
  evidenza in state, counter, segreto o last_push. Timestamp, CSV e frontend
  condividono forma reale, fraction 1–6 e offset massimo 14:00; `%` è
  prefisso formula su producer, gateway e diagnostica. UUID del contratto
  sono v1–v5 lowercase canonici lato producer e gateway.
- Frontend: fixture diagnostiche relative al momento del test, date
  impossibili respinte, totali shadow distinti dagli eventi controllati
  (cap 20.000) e risposte azione con diagnostica parziale senza contratto
  rifiutate.
