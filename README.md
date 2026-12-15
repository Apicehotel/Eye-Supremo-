# Eye Supremo

Eye Supremo è un applicativo **standalone, local-first e multi-hotel** per analizzare fatture, recensioni, camere, servizi, ranking, storico prezzi e anomalie. Il PC resta pienamente operativo anche senza Internet; Supabase è un ponte opzionale per sincronizzare dati autorizzati tra Hotel Giò, Chocohotel e Hotel Il Brigantino.

## Principi

- **PC = motore principale**: SQLite, import, ricerca, ranking, backup e IA locale.
- **GitHub = codice e versioni**: mai fatture o recensioni reali.
- **Supabase = ponte opzionale**: sync autenticata push/pull, separata dal funzionamento locale.
- **Ollama/Qwen = IA locale**: interpreta dati già recuperati; non rilegge l'intero archivio a ogni domanda.
- **Freeze main**: modifiche generate da agenti solo su branch + PR + revisione umana.
- **Hosting online (opzionale)**: un solo container Docker (`Dockerfile`) con API + frontend e dati nel volume `/data`; vedi [docs/DEPLOY_ONLINE.md](docs/DEPLOY_ONLINE.md). Non sostituisce l'uso locale sul PC.

La sezione **Feedback** consente di descrivere un problema, allegare uno screenshot, salvare la segnalazione localmente ed esportarla in JSON per inviarla allo sviluppatore.

## Stato del progetto

**Versione applicativa:** `2.0.53`

**Novità 2.0.28 → 2.0.53** (le versioni 2.0.28–2.0.36 sono state allineate in un'unica release; poi 2.0.37, 2.0.38, 2.0.39, 2.0.42, 2.0.43, 2.0.44, 2.0.45, 2.0.46, 2.0.47, 2.0.48, 2.0.49, 2.0.50, 2.0.51, 2.0.52 e 2.0.53):

- **Non ancora rilasciato – Integrazione identità prodotti (Fase 1, PR 4):** ricerca per alias/codice fornitore con stato identità, catalogo con alias/codici/affidabilità, report storico identity-first in modalità `on` (solo `confirmed`/`auto_high` e stessa unità; suggeriti/ignoti/unità incompatibili esclusi e dichiarati per righe/spesa), ordini con chiave prodotto/codice fornitore e fallback descrizione, configurazione/monitoraggio stabili per UUID che sopravvivono alla rinomina, diagnostica copertura identità e contratto payload centrale UUID/stato con fallback nome. Semantica flag rigorosa: `off` legacy anche con UUID esplicito/config stabile preesistente, `shadow` sole annotazioni/preview con stessi risultati/raggruppamenti/ordine/numeri di `off` e `reliable=false` (`would_be_reliable` separato), `on` solo identità confermata/automatica affidabile verso prodotto attivo; fallback centrale/cache/A4/acqua non verificato, suggeriti/conflitti/rifiuti/archiviati e più UUID non producono riepiloghi economici fusi, ma esclusioni dichiarate o selettore varianti. UI: configurazione/monitoraggio stabili solo in `on` (`off`/`shadow` nome legacy, UUID non inviato in shadow per config), `suggested` anche con banda `auto_high` è proposta esclusa/da verificare, dettaglio prodotto per UUID/unità senza somme alias/omonimi/unità, filtro ordini “da verificare” anche su Fatture ricevute e rendering a blocchi senza limitare i CSV filtrati. Nessuna fusione automatica, migrazione o scrittura Supabase produzione. Vedi «Identità prodotti» e `docs/CENTRAL_IDENTITY_CONTRACT.md`.
- **Non ancora rilasciato – Residui area B PR #152 (catalogo/config/dettaglio/registro/diagnostica):** omonimi catalogo conteggiati su tutte le voci (UUID, senza UUID, archiviati filtrati) senza attribuzione/fusione per nome; prodotti `provisional`/`legacy` mai affidabili finché non confermati in catalogo, dettaglio e foglio (candidato dichiarato); dettaglio centrale/locale con `history_excluded`/`history_excluded_preview`, motivi, statistiche per unità selezionata/dominante/altre unità, predecessori merged e acquisti a prezzo 0 conteggiati fuori dalle statistiche prezzo; config/monitoraggio stabili solo per nome univoco o UUID esplicito, righe ignote/archiviate senza eredità dell’attivo, shadow solo legacy per nome senza sovrascrivere lo stabile, blocco archiviato su tutti i campi UI e label candidato; registro Fatture ricevute con `auto_high` applicato/proposto distinti, unknown, descrizioni vuote e ambito dichiarati, aggregato `mixed_reliable`; catalogo `GET /products?meta=1` retrocompatibile con totale/limite/fetch centrale (max 2.000) e UI a 200 voci; diagnostica alias per stato/validità, decisioni umane/automatiche/attore ignoto con annullamenti sottoinsieme e anteprima dichiarata in `off`; payload alias/codici cappati e rendering storico a blocchi, focus/label dettaglio. Nessuna release, merge o scrittura Supabase.
- **Non ancora rilasciato – Residui verifica finale PR #152:** contratto `shadow` già applicato (`confirmed`/`auto_high`) è preview `would_include_in_on` in Ask/report/ordini/cache/frontend, mai economico in `shadow` né con consumatore `on` finché non rigenerato; `suggested`/`auto_high` resta proposta esclusa da verificare. Ask `shadow` conserva preview/summary solo-centrale e selettore alias-only; ricerca centrale propaga identità/conteggi reliable/would, online affidabili prima del limit, cache `off`/`shadow` ordine legacy e `on` tier affidabili. Dedupe occorrenze normalizza forma societaria fornitore; registro multi-prodotto affidabile/preview distinto dal misto da verificare; alias globale in conflitto con archiviato/rejected blocca attribuzione catalogo. Ordini/foglio supportano `limit`/`offset` opzionali con totali/troncamento dichiarati (default completo per compatibilità UI), export Excel più veloce e `max_rows_per_sheet` opzionale dichiarato; provenance ordini fail-closed, label/cap ricerca, validatore frontend, metadata catalogo, diagnostica actor, export e accessibilità allineati. Nessuna release, merge o scrittura Supabase produzione.
- **Non ancora rilasciato – Residui riverifica2 PR #152 area A (contratto/catalogo/cache/centrale):** il produttore reale `product-identity-v1` emette `state`, `applied`, `would_include_in_on` ed `exclusion_reason` coerenti: `shadow` confirmed/auto_high è candidato preview would-include mai economico (anche con consumatore `on`), `on` affidabile è preview in `shadow`, `suggested` (anche banda auto_high) è candidato dichiarato escluso; flag/stato/ragione/candidato incoerenti nel validatore sono fail-closed senza UUID economico/candidato. Catalogo: alias globale confermato verso archiviato/altra identità o rejected verso il candidato blocca attribuzione/statistiche anche su voce con UUID attivo diverso e alias solo in `canonical_names` multipli/dedupe; rejected verso altra identità non blocca il pulito. Cache e centrale online: righe trovabili solo da alias/codice/candidato sono fuori da risultati/totali/conteggi legacy in `off` (escluse) e `shadow` (preview separata `identity_preview_*`), in `on` entrano con tier reliable/would-be/other prima di offset/limit; online dichiara offset, scope fetched, `fetched_total/truncated`, totale pool fetched e fornitori uniti per forma societaria. Paginazione catalogo dichiara `has_more_known/unknown`, `next_skip`, oltre-pool e cap pool misto centrale+alias (max 2.000+2.000, `central_total` solo primo termine); pagina oltre fine locale resta locale. Performance catalogo locale 20.000 voci pagina 50: candidati leggeri SQL, match esatto senza ri-estrarre la query, batch identità mirato per id/UUID/nomi e Product completo solo per la pagina (benchmark inventato ~0,6 s con query comune, prima ~8,7 s). Nessuna release, merge o scrittura Supabase.
- **Non ancora rilasciato – Area C riverifica2 PR #152:** storico prezzi ordini cappato di default alle ultime 200 osservazioni/articolo con metadata `history_total/returned/truncated/offset` (`history_limit=None` storico completo esplicito, `history_offset` finestra cronologica); `limit` ordini/foglio restituisce pagina con checks/totali intero pool e aggregati pesanti solo sulla pagina. Forma giuridica fornitore rimossa solo come suffisso (`S.S./SS`, `e C. S.n.c.`) e condivisa da ricerca/report/occorrenze; occorrenza include quantità/prezzo unitario, quindi `2×5` e `1×10` a pari spesa non collassano. Selettore Ask solo `confirmed`/`auto_high` con identità confermata/prodotto attivo, tie unità `max_observations_then_unit_asc`. `suggested` propone `product:<candidato>` in `proposed_key/proposed_keys` senza diventare economico; Excel mostra multi nomi/UUID/candidati, sanitizza caratteri XML illegali mantenendo anti-formula, dichiara troncamento consegne e ambito anche con `max_rows_per_sheet=0`; helper `build_workbook_from_sheet_data` applica `max_rows` prima delle viste pesanti. Diagnostica decisioni normalizza actor trim/case e undo come azione `undo` oppure `undo_of_id`. Limiti residui: scansione leggera intero pool resta per checks/totali/ordinamento; router Excel adotta `build_workbook_from_sheet_data`; normalizzazione actor diretta allineata. Nessuna release, merge o scrittura Supabase.
- **Non ancora rilasciato – Integrazione riverifica2 PR #152:** frontend valida la shape reale del contratto backend (shadow would-include preview, on in shadow preview candidato, suggested escluso, flag incoerenti fail-closed, consumer `off` nessuna identità, DetailPreview con modo consumatore); ricerca online frontend tier reliable/would-be prima di limit/offset sul perimetro dichiarato cap 500, fornitori per forma societaria e scope/troncamento dichiarati; aggregato multi-prodotto frontend strict, label `auto_high` applicato/proposto distinti, metadata catalogo/pool misto e accessibilità omonimi/Escape/label italiane allineati. Ask/report consumano preview alias-only cache/centrale senza cambiare numeri legacy shadow; router Excel usa helper con `max_rows` prima delle viste pesanti; diagnostica actor diretta trim/case e undo coerenti. Limiti: gateway online senza totale/offset server oltre perimetro 500 dichiarato, ordini/foglio scansione leggera intero pool per checks/totali, storico completo esplicito pesante, batch catalogo mirato si fida di nome_normalizzato/exact/lower per omonimi con normalizzazione stale accentata. Nessuna release, merge o scrittura Supabase.
- **Non ancora rilasciato – Coda “Da verificare” identità prodotti (Fase 1, PR 3):** pagina locale da menu, Prodotti e Salute dati, casi per impatto, azioni stesso/varianti/diversi/snooze, assegnazione manuale e creazione prodotto. Anteprima obbligatoria con token legato a payload/caso/modalità/cluster, lock identità condiviso anche col rebuild matcher e con import/salvataggi legacy gruppi/configurazioni/monitoraggio, concorrenza atomica, idempotenza su payload completo, undo a delta con blocco divergenze, provenienza `product_id`/gruppi legacy nelle transizioni shadow/on e ricerca manuale che nasconde prodotti legacy/coda fuori da `on`. In `off` sola lettura; nessuna fusione canonici o scrittura Supabase. Vedi «Identità prodotti».
- **Non ancora rilasciato – Matcher identità prodotti in shadow (Fase 1, PR 2):** cluster deterministici, vincoli duri su gusto/contenuto/confezione/marca/unità/codice, candidati spiegabili con punteggio/margine, casi `product_review_items` e diagnostica aggregata. Con flag `off` non genera nulla; in `shadow` persiste proposte senza riempire `product_id` né cambiare ricerca/report/catalogo/ordini; in `on` applica solo `confirmed`/`auto_high` quasi certi, senza fusioni automatiche. Vedi «Identità prodotti».
- **Non ancora rilasciato – Fondazioni identità prodotti (Fase 1, PR 1):** schema locale additivo con UUID/attributi prodotto, alias con ambito/stato/codice fornitore, match righe, decisioni, relazioni, coda futura e tabelle configurazioni/monitoraggio; import idempotente di gruppi/configurazioni legacy e cattura `CodiceArticolo` XML. Feature flag `product_identity_v1_mode` predefinita `off`: nessuna variazione visibile a ricerca/report e nessuna scrittura Supabase. Vedi «Identità prodotti».
- **Non ancora rilasciato – Diagnostica qualità dati:** nella pagina **Salute dati** una fotografia locale e in sola lettura misura identità prodotti, alias, descrizioni, prezzi normalizzati, policy righe, quadrature, copertura per periodo/fornitore/hotel, alert e duplicati sospetti; export JSON/CSV generati sul PC (vedi «Diagnostica qualità dati»).
- **2.0.43 – Ricerca per materiali, sinonimi e famiglie:** `carta`/`plastica`… trovano i prodotti fatti di quel materiale (non il cibo avvolto), «bombolone choco» = «choco bombolone», `marmellata` copre marm/confet/confettura, varianti ordinate per gusto e grammatura (vedi sezione dedicata). Include il fix del Report storico che non trovava i prodotti.
- **2.0.44 – Report storico, tasto Indietro:** dopo aver scelto una variante dall'elenco prodotti, «Indietro» torna all'elenco (anche a più livelli) invece di svuotare la ricerca; senza elenco precedente azzera la ricerca come prima.
- **2.0.45 – Report storico, scelta della variante:** anche con fatture importate in locale, una ricerca che riguarda gusti o formati diversi (es. «marmellata», «marmellata fragola») mostra prima l'elenco delle varianti (gusto + grammatura) invece di mescolarle in un solo storico; il filtro «carta» lato schermata è stato tolto perché ora decide il backend (un bicchiere di carta è un prodotto di carta).
- **2.0.53 – Ordini veloci:** correzione della 2.0.52 che poteva restare in caricamento per minuti: ora si leggono solo le fatture del fornitore scelto (prima di tutti i fornitori) e lo scarico delle righe mancanti dal centrale ha un tempo massimo (40 s in tutto, 15 s a fattura); le righe già scaricate restano in cache e, se ne mancano, la pagina lo dice («N fatture non hanno ancora le righe») e si completa alla riapertura.
- **2.0.52 – Ordini automatici:** in Ordini i dati non si caricano più: l'app li ricava dalle fatture del fornitore (archivio locale + cache del centrale, senza doppioni; le fatture della cache senza righe si scaricano dal centrale e restano in cache). Il nome del fornitore si confronta senza forma societaria («MARR Spa» = «MARR S.P.A.»). Selettore fornitore con ricerca e suggerimenti (Invio sceglie il primo). Il foglio `.xlsx` resta come opzione facoltativa («Usa un mio foglio ordini») e, se presente, ha la precedenza. Anche i Costi extra leggono fatture locali + cache.
- **2.0.51 – Fattura aperta dallo storico:** il pannello fattura evidenzia (sfondo giallo, grassetto, barra a sinistra) le righe del prodotto che si sta guardando, usando la descrizione reale della riga dello storico (prima si usava il testo di ricerca e spesso non trovava nulla), scorre fino alla prima riga evidenziata e mostra «N righe · M evidenziate»; in alto c'è un campo «Cerca nelle righe della fattura» che filtra per descrizione. Logica in `frontend/src/lib/invoiceRows.ts` (test `tests/invoiceRows.test.ts`).
- **2.0.50 – Prezzi normalizzati online e foglio ordini condiviso:** il catalogo Supabase ha la colonna `price_unit`; `eye_refresh_product_catalog` calcola minimo/media/massimo sulle sole righe normalizzate (se un prodotto ne ha) e l'unità più frequente, altrimenti sul prezzo grezzo senza unità; `eye_central_product_page` la restituisce e la tabella Prodotti (locale e online) mostra «€ / kg», «€ / l», «€ / pz». Il foglio ordini caricato in Ordini viene salvato anche su Supabase (tabella `eye_supplier_order_sheets`, RPC `eye_supplier_sheet_save` / `eye_supplier_sheet_get` con le credenziali dell'app, RLS attiva senza policy) e gli altri PC lo scaricano da soli se è più recente del loro. Se Supabase non risponde il foglio resta comunque salvato in locale (`shared: false` nella risposta di import). Migrazioni: `20261109120000_catalog_price_unit.sql`, `20261109130000_supplier_order_sheets.sql`.
- **2.0.49 – Export Excel degli ordini:** «Scarica Excel» nella pagina Ordini genera un `.xlsx` con le stesse schede del foglio ordini (Dettaglio articoli, Riepilogo, consegne giornaliere con colonna per giorno e riga prezzo, Verifiche, Prezzi da fatture, Fatture ricevute, Controlli XML), con giallo/rosso per data fattura e resi.
- **2.0.48 – Ordini, costi extra e «P.36»:** nuova pagina **Ordini** (foglio ordini del fornitore, vedi «Ordini per fornitore») e sezione **Costi extra** nella scheda fornitore (vedi «Costi extra per fornitore»); inoltre «P.36» = 36 pezzi: il normalizzatore legge anche `P.` seguito da un numero (solo con punto) come numero di pezzi, in Python e nella funzione SQL; `PRZ.14` (porzioni) resta escluso.
- **2.0.47 – Prezzi normalizzati:** un solo normalizzatore (€/kg, €/l, €/pz) per import, report e dati centrali; migrazione locale `2026-11-09-01` che ricalcola le righe già salvate; backfill Supabase eseguito (vedi «Prezzi normalizzati»).
- **2.0.46 – Ricerca più robusta e report unificato:** `/products` interroga il centrale in parallelo (e con i sinonimi anche nella ricerca fatture, dove i primi 12 termini coprono ogni parola), tollera gli errori di battitura («marmelata»), e se il centrale non risponde ripiega sull'archivio locale con la stessa semantica (parole in qualsiasi ordine, sinonimi, famiglie); la lista Prodotti attende 250 ms mentre si digita. Nel Report storico i tre percorsi «centrale» usano un solo costruttore (`report_from_entries`); corretto un 500 dovuto a `_normalization_config` mancante; errori della cache fatture e delle configurazioni ora vanno nei log e, per la cache, in un avviso nel report (`sources.cache_error`).

- **Ricerca prodotti deterministica:** nuovo modulo `backend/app/deterministic_product_search.py` con test di regressione. Nel **Report storico** i risultati non pertinenti (es. cercando «carta») sono filtrati da `isUsefulHistoryMatch` in `frontend/src/pages/HistoricalReport.tsx` (2.0.42).
- **Report storico:** mostra ogni osservazione anche se più fatture hanno la stessa data; nuovi filtri **fornitore** e **periodo** con KPI e confronti fornitori ricalcolati; **export CSV** (`eye-storico-prodotti.csv`, separatore `;`, UTF-8 con BOM).
- **Archivio file fatture:** nuova pagina con ricerca locale (numero, fornitore, ecc.) e download dell'XML originale (`/api/eye/invoice-files`); se il file non è sul PC compare «XML non disponibile su questo PC».
- **Recensioni per utente:** permesso `can_view_reviews` (predefinito: sì), gestibile da **Utenti**; chi non lo ha non vede le recensioni né le relative API. Migrazione locale `2026-10-29-01` e migrazione Supabase `20261029095503_add_review_visibility_permission.sql`. Aggiunti anche i filtri camere Jazz & Wine.
- **Aggiornamenti via Supabase:** l'app controlla e scarica l'installer dall'Edge Function `eye-updates` (bucket privato `eye-updates`, serve la sessione centrale, verifica SHA-256). Il tag `v*` fa partire `release-windows.yml`, che compila, fa lo smoke test e pubblica con `scripts/publish_eye_update.py` (ultime 5 versioni conservate). Non si usano più le GitHub Releases.
- **Importatore archivi:** `scripts/import_archives_supabase.py` carica fatture (XML/P7M) e recensioni (MSG) nei bucket privati Supabase; riprendibile, protetto da path traversal, con deduplica per contenuto. Richiede variabili d'ambiente lato server (mai nel repo).
- **Versione online:** Dockerfile unico (API + frontend, vedi [docs/DEPLOY_ONLINE.md](docs/DEPLOY_ONLINE.md)) e frontend Vercel in sola lettura con layout smartphone: dettagli nella sezione «Versione online».
- **CI:** scansione di sicurezza SkillSpector su PR e push (`.github/workflows/skillspector.yml`).

**Novità 2.0.27:** pagina «Salute dati» con conteggi locali, sincronizzati, errori import, recensioni incomplete, ultimi sync e backup; installer Windows più chiaro e con IA locale opzionale.

**Novità 2.0.26:** pulsante «Invia a Supabase» in Recensioni: rimanda al centrale le recensioni salvate solo sul PC (mai sincronizzate), senza doppioni (endpoint `POST /api/eye/reviews/sync/push`). Prima la sync partiva solo al momento del caricamento file.

**Novità 2.0.25:** Media camere interattiva: clic su una riga apre le recensioni di quella camera (voto, data, autore, voti per tag, testo); clic su una media Booking/Google/TripAdvisor mostra solo quella fonte.

**Novità 2.0.24:** pagina Ranking più focalizzata: prima le quattro classifiche (top 5), poi lo storico delle sole camere sotto soglia e le segnalazioni anonime, entrambi richiudibili. Verificati i duplicati: nessun doppione creato dai caricamenti recenti.

**Novità 2.0.23:** l'app installata è una cartella (`EyeSupremo.exe` + file di supporto) invece di un unico `.exe` che si estraeva in Temp: risolve l'errore «Failed to load Python DLL … python312.dll» all'avvio dopo l'installazione. L'installer sostituisce il vecchio `.exe` senza perdere i dati (sono in `%LOCALAPPDATA%\EyeSupremo`).

**Novità 2.0.22:** il pulsante **Carica file** delle Recensioni non è più muto con "Tutti gli hotel" selezionato: spiega di scegliere prima un singolo hotel nelle schede in alto, poi apre la selezione file.

**Novità 2.0.21:** un numero camera è fatto di cifre (es. 325, 4407, 1108A): parole lette per errore dalle vecchie importazioni ("pulita", "super", "ampia", "Superior"…) non compaiono più come camere in Media camere, nello storico e nei ranking; quelle recensioni risultano senza camera. Controllo in `_valid_room` (`backend/app/routers/eye.py`) e in `frontend/src/lib/roomAverages.ts`.

**Novità 2.0.20:** in Media camere i filtri **Zona** (Cantine Wine) e **Pavimento** (moquette) sono nella stessa riga degli altri filtri (ricerca, voto per tag, ordinamento, voti minimi) invece che in alto a destra.

**Novità 2.0.19:** nelle email con più ospiti, un ospite senza numero camera non eredita più la camera salvata sull'intera email (che poteva essere un numero letto male, es. "10" al posto di "325"): resta senza camera invece di sporcare le medie di una camera inesistente.

**Novità 2.0.18:**

- **Voti per tag:** i voti per categoria scritti nei digest (Staff, Pulizia, Comfort, Posizione, Servizi, Qualità/prezzo, Letti, Colazione, Wi-Fi, Vista dalla camera, Camere, Ristorante) sono letti per ogni recensione e mostrati come etichette nelle recensioni e nello storico. In **Media camere** un menu "Voto per tag" cambia le medie da generale al tag scelto, sempre separate per fonte e sulla scala della fonte. Lettura in `extract_category_scores` (`backend/app/review_importers.py`); i voti per tag sono calcolati alla lettura dal testo, quindi valgono anche per le recensioni già archiviate.
- **Date non più lette come voti:** `in 15/10 out 16/10` o `26/10/24` non diventano più "15/10" o "26/10" come voto generale: si legge il voto sulla riga dell'ospite.

**Novità 2.0.17:**

- **Recensioni solo voto:** senza testo scritto dall'ospite contano nelle medie ma non compaiono come righe; un riquadro le riassume per fonte e voto.
- **Recensioni → Media camere:** pagina a sé con la media dei voti per camera, separata per fonte (Booking su 10, Google e TripAdvisor su 5); i voti fuori scala sono ignorati e segnalati.
- **Filtro camere "Cantine Wine":** menu a tendina nelle Recensioni (e in Media camere) per filtrare l'Hotel Giò per zona: 1 Cantine Wine (126–131), 2 Cantine Wine (225–233), 3 Cantine Wine (326–332), 4 Cantine Wine (426–434), oppure tutte le Cantine Wine insieme. Le camere fuori elenco restano visibili solo con "Tutte le camere". Un secondo menu **Pavimento** (indipendente dalla zona) filtra le camere con moquette dell'Hotel Giò: 125, 211, 218, 221, 224, 312, 323, 412 (oppure "Senza moquette"); i due filtri si combinano.
- **Fonte corretta nelle email miste:** la fonte (Booking/Google/TripAdvisor) si decide dai segnali della singola recensione (numero prenotazione, link profilo Google/TripAdvisor, "su Google"), non più dal piè di pagina che cita tutte le piattaforme; le recensioni Google/TripAdvisor in coda a una email Booking vengono separate e il loro voto "N/5" è letto, così Media camere non le conta più come Booking. Codice in `backend/app/review_importers.py`.
- **Parole negative negate:** la negazione ribalta il giudizio anche se rinforzata ("non è per nulla lontano", "buffet non per nulla vuoto", "per niente", "affatto", "nemmeno", "privo di"): più marcatori insieme contano come una sola negazione. Aggiunte come parole negative "vuoto/vuota/vuoti/vuote" e "lontani/lontane". Elenchi e finestra di negazione in `backend/app/eye_services.py` (`NEGATIONS`, `NEGATION_WINDOW`).
- **Importazione recensioni affidabile:** voti con la virgola accettati, un blocco difettoso non ferma il file, recensioni già caricate saltate (con conteggio), voto salvato sempre visibile.
- **Caricamento multiplo senza doppioni:** si possono selezionare molti file insieme (inviati a gruppi di 25, con avanzamento). Lo stesso file scelto due volte viene ignorato; una recensione già presente (testo identico, oppure già contenuta in una vecchia email salvata intera) non viene ricaricata. Alla fine il messaggio indica quante recensioni sono state importate, quante erano già presenti, quanti file ripetuti sono stati ignorati e i primi problemi da verificare. Oltre 200 file per volta il resto non viene elaborato e viene segnalato.

**Novità 2.0.16:** nella sezione Recensioni → Ranking ogni camera mostra l’andamento del voto nel tempo: i periodi positivi restano nello storico, mentre una nuova segnalazione negativa apre un nuovo intervallo con le cause rilevate. Le recensioni con difetti possono inoltre essere sincronizzate nel foglio camere senza sovrascritture o doppioni.

**Novità 2.0.15:** profili centrali condivisi con login personale e accesso offline autorizzato; PIN conservati al riavvio; dashboard unificata senza doppioni e valida anche con sole note di credito; backup SQLite coerente e verificato; ricerche con annullamento delle richieste superate; dipendenze frontend fissate alle versioni del lockfile. La pubblicazione richiede prima l'attivazione descritta in `docs/CENTRAL_IDENTITY.md`.

**Novità 2.0.14:** nella scheda prodotto del catalogo c'è «Pezzi per confezione» (es. 6 per un cartone): il report storico mostra prezzo e quantità al pezzo. Il numero vale per il prodotto ed è salvato in `product_configs` (campo `pieces_per_pack`). **Installer:** il file si chiama `EyeSupremo-Setup-<versione>.exe` (la versione è nel nome, non si sovrascrive nei download); per ogni release aggiornare anche `OutputBaseFilename` in `installer/EyeSupremo.iss`.

**Novità 2.0.13:** il report storico mostra di nuovo il pulsante «fattura N» (apre la fattura con tutte le righe acquistate); ricerca provata su nomi reali delle fatture: «mozzarella» non lascia più passare tutto e il confronto a somiglianza non confonde più crostata/costa, succhi/sacchi, sfoglia/foglia. **Unisci prodotti:** nel catalogo spunta due o più voci e premi «Unisci»: la scelta viene salvata (tabella `settings`, chiave `product_groups`) e vale per catalogo e report storico; «separa» annulla. API: `GET/POST/DELETE /api/eye/product-groups`.

**Novità 2.0.12:** le voci dello stesso prodotto (es. crostata alla marmellata / crostata marmellata / crostate marmellate) si fondono in una sola anche mentre si scrive o con ricerche lunghe.

**Novità 2.0.11:** ricerca a più parole («crostata marmellata»): servono tutte le parole, con plurali e sinonimi, e i prodotti restano insieme in un'unica voce.

**Novità 2.0.10:** ricerca prodotti più precisa (un prodotto = una voce con tutti i produttori), virgolette per la parola esatta (`"olio"`), niente più falsi match (uova/nuova, vino/bovino, olio/gasolio), tovaglioli di carta uniti.

**Novità 2.0.9:** le vecchie variabili d'ambiente PIN/utente centrali vengono ignorate (fine di «Credenziali non valide»), sincronizzazione recensioni corretta, errore credenziali più chiaro.

**Novità 2.0.8:** fattura di riferimento apribile su ogni ricerca prodotto, report storico con tutti i fornitori, ricerca per parte di parola («bombo» trova «bombolino»), riconoscimento prodotti con Open Food Facts (alimentari e non), Ask Fatture completo con integrazione dalla centrale.

**Novità 2.0.7:** stato cache offline a colpo d’occhio (chip + scheda Dashboard, verifica completezza e ripresa automatica), errori Supabase con il motivo del server.
**Branch principale:** `main` (modifiche solo via branch + PR)
**Ultimo aggiornamento:** 9 novembre 2026

### Completato

- archivio locale fatture con import XML FatturaPA, anteprima, duplicati, imponibile, IVA e totale;
- ricerca fatture, prodotti e fornitori con filtri e ordinamento per data, prezzo, fornitore, imponibile e totale;
- catalogo prodotti, classificazione conservativa e storico prezzi per fornitore;
- report storico con confronto prezzi, produttore/marca, unità normalizzate e stampa/PDF;
- recensioni separate per hotel, import MSG/EML/TXT, ranking, temi e alert;
- dashboard, report, destinazione fattura, backup, audit log e sincronizzazione centrale opzionale;
- login personale centrale con PIN e autorizzazione offline sul PC;
- tutti i profili condividono gli stessi permessi operativi; gestione utenti e PIN dall'area Sistema;
- Eye AI locale con Qwen/Ollama, agenti interni e fallback deterministico;
- GitHub Actions per test, build Windows e pubblicazione dell'installer su Supabase;
- controllo aggiornamenti da **Sistema → Aggiornamenti**, confronto con l'ultima versione pubblicata su Supabase e download dell'installer con verifica SHA-256;
- modalità offline: ricerche, dashboard e dettagli usano SQLite/cache locale quando Supabase o Internet non sono disponibili;
- ricerca dello storico prodotti con suggerimenti, selezione delle varianti e layout responsive a due colonne;
- gestione corretta degli errori Supabase: se il catalogo centrale non è raggiungibile, la schermata resta utilizzabile senza errore 500;
- parsing XML FatturaPA dei riepiloghi fiscali tramite `DatiRiepilogo`, con imponibile, IVA e totale coerenti;
- import PDF/TXT più affidabile e somma delle spese calcolata sulle righe pertinenti;
- profili centrali personali con cache del verificatore solo dopo un login online riuscito; modalità precedente disponibile esplicitamente per compatibilità.

### Verificato

- backend: `336 passed` (9 novembre 2026, include i test dei prezzi normalizzati);
- frontend: `npm test` 23 test passati e build Vite riuscita (verifiche del 30 ottobre 2026 sulla `2.0.44`);
- ricerca reale verificata con prodotti `pago` e `limoncello`;
- RPC Supabase del catalogo centrale verificata con risposta dati;
- build Windows locale pronta tramite `scripts\\build_windows.ps1`;
- `EyeSupremo.exe` come app a finestra nativa (WebView2), senza aprire il browser.

### Da completare

- il tag `v2.0.43` non è stato creato (il proxy della sandbox blocca i tag): l'installer viene comunque pubblicato dal workflow su push a `main` quando cambia `installer/EyeSupremo.iss`;
- sicurezza accessi: limitare i tentativi di login locale (oggi il blocco «Troppi tentativi» esiste solo nel percorso centrale);
- verificare su PC pulito: installazione, doppio clic → finestra app (non browser), primo login, import XML e aggiornamento;
- eventuali aggiornamenti futuri: firma digitale dell'installer e installazione automatica opzionale dopo conferma.

GitHub conserva codice e versioni, non fatture o recensioni reali. L'app controlla gli aggiornamenti su Supabase con la sessione centrale e scarica l'installer solo dopo richiesta dell'utente; l'installazione resta manuale e confermata.

## Hotel preconfigurati

- `gio` — Hotel Giò
- `choco` — Chocohotel
- `brigantino` — Hotel Il Brigantino

## Accesso e permessi

I profili sono condivisi su Supabase e usano username e PIN personali. Il primo
accesso su ogni PC richiede Internet; dopo la verifica l'accesso offline è
consentito per 7 giorni senza rinnovo automatico. Creazione utenti, cambio PIN e
disattivazione avvengono nel centrale e richiedono Internet. Il riavvio del PC
conserva il PIN scelto; nessun verificatore degli altri utenti viene scaricato.

Gli utenti `developer` e `supremo` mantengono gli stessi permessi operativi. Per le
recensioni ogni profilo vede tutti gli hotel, ma la visibilità delle recensioni si può
disattivare per singolo utente (permesso `can_view_reviews`, da **Utenti**); le fatture
restano nell'archivio unico Apice. Gli account precedentemente creati solo sul PC vanno registrati nel centrale.

**Attivazione:** prima di aggiornare i PC applicare la migrazione e distribuire le
funzioni descritte in [docs/CENTRAL_IDENTITY.md](docs/CENTRAL_IDENTITY.md). La modalità
locale precedente resta configurabile esplicitamente; la nuova autenticazione non
usa credenziali centrali condivise. README, docs e commit non devono contenere
credenziali reali o token.

## Fatture: archivio unico Apice

Import principale: **XML FatturaPA, TXT e PDF**.

Pipeline:

1. hash SHA-256 e controllo duplicati;
2. parsing e anteprima;
3. conferma esplicita;
   nella schermata lotto è possibile confermare una singola fattura oppure tutte le fatture pronte;
4. classificazione righe;
5. voci contabili non utili all'analisi restano nella fattura ma vengono escluse dalla ricerca prodotto;
6. indicizzazione FTS5;
7. confronto prezzi e creazione alert quando applicabile.

La sezione **Destinazione fattura** è separata dall'import: una fattura resta dell'archivio centrale Apice e può essere marcata facoltativamente come `Generale / Apice`, `Hotel Giò`, `Chocohotel` o `Hotel Il Brigantino` per filtri e analisi.

Le domande di spesa sommano **le righe pertinenti**, non il totale completo delle fatture che le contengono.

## Report storico prodotto

Il modulo **Report storico** riprende la logica dell'Excel operativo e la rende automatica.

Ricerca:

`Prodotto → Produttore/Marca → Fornitore → date → prezzi`

In alto mostra subito:

- prezzo iniziale + data;
- prezzo medio;
- miglior prezzo + data;
- ultimo prezzo + data;
- fornitore mediamente più conveniente.

Per ogni fornitore vengono calcolati prezzo iniziale, medio, migliore e ultimo. Ogni nuovo prezzo è confrontato con il precedente con indicazione `↑`, `↓` o `=` e variazione in euro/%.

I confronti non mescolano unità incompatibili: Eye Supremo confronta i fornitori usando la stessa unità normalizzata (`€/kg`, `€/L`, `€/pz`, ecc.).

### Costi extra per fornitore

Nella **scheda fornitore** (Fornitori → fornitore) la sezione **«Costi extra»** raggruppa le righe fattura che non sono prodotti, per sapere quanto costano: **carburante, accise, trasporto/consegna, sconti/omaggi/abbuoni, bollo, cauzioni/imballi/CONAI, resi/storni, servizi/canoni/utenze, riferimenti documento, importi negativi (acconti, arrotondamenti) e righe a 0 €**. Per ogni categoria: righe, fatture, importo e le voci principali; in alto il confronto tra prodotti ed extra, e «Scarica CSV». Classificazione per **parole chiave sulla descrizione**, in ordine di priorità (`backend/app/supplier_extras.py`): è una stima di lettura, **non cambia** le descrizioni né lo stato delle righe (sul centrale restano tutte `product`; escluderle dal catalogo è un passo a parte). Dati dalla cache PC; API `GET /api/eye/central/supplier-extras?supplier=`. Frontend: `frontend/src/pages/lists/SupplierExtras.tsx`. Test: `backend/tests/test_supplier_extras.py`.

### Ordini per fornitore

Dal menu **Ordini** si cerca il fornitore (suggerimenti mentre scrivi) e i dati compaiono da soli; le stesse schede sono anche in **Fornitori → scheda fornitore → «Ordini»** (non disponibili nella versione online, servono il backend locale; il foglio caricato è condiviso tra i PC via Supabase). Le schede, come il foglio ordini: **Consegne giornaliere** (articolo × giorno, scelta di anno e mese, riga «↳ Prezzo unitario» sotto ogni articolo, giallo = data fattura perché manca la data ordine, rosso = reso; clic sull'articolo apre la sua scheda con tutti i movimenti), **Dettaglio articoli**, **Riepilogo per articolo** (per codice: quantità netta, resi, righe, primo/ultimo ordine), **Verifiche** (articoli distinti, movimenti, date ordine mancanti, note di credito, elenco dei movimenti da controllare), **Prezzi da fatture**, **Fatture ricevute** (registro con quadratura `imponibile da righe + IVA − totale`, OK se ≤ 0,02 €) e **Controlli XML** (fatture presenti nel dettaglio senza XML ricevuto, prezzi mancanti, scostamenti di quantità). Ogni scheda ha «Scarica CSV» (`;`, apribile in Excel) con ambito/filtri dichiarati e tutte le righe filtrate caricate; il rendering UI mostra blocchi da 200 righe con “Mostra altre”, senza limitare il CSV. In modalità identità `shadow`/`on` il filtro “Solo identità da verificare” è disponibile e applicato a consegne, dettaglio, riepilogo, prezzi e fatture ricevute (anche ordini da fatture, non solo foglio).

I dati si ricavano **da soli dalle fatture del fornitore** (archivio locale + cache del centrale + righe scaricate dal centrale se mancano; `collect_invoices` in `backend/app/supplier_orders.py`): non va caricato nulla. Numero ordine, data ordine, DDT e codice articolo non sono nelle fatture importate, quindi la data di riferimento è quella della fattura e gli articoli si raggruppano per descrizione. In alternativa si può caricare un foglio ordini del fornitore con «Usa un mio foglio ordini (.xlsx, facoltativo)»: l'app legge i fogli `Dettaglio articoli`, `Prezzi da fatture` e `Fatture ricevute`, **ricalcola** le altre viste e, se presente, ha la precedenza sui dati da fatture.

Backend: `backend/app/supplier_order_sheet.py` (lettura e viste, richiede `openpyxl`), `backend/app/supplier_orders.py` (versione da fatture e archivio dei fogli); API `GET /api/eye/central/supplier-orders?supplier=&year=`, `POST /api/eye/central/supplier-orders/import?supplier=` (multipart `file`, max 25 MB), `GET /api/eye/central/supplier-orders/article?supplier=&code=`. Frontend: `frontend/src/pages/lists/SupplierOrders.tsx`. Test con file e dati inventati (il foglio reale contiene fatture vere e non va nel repository): `backend/tests/test_supplier_order_sheet.py`, `test_supplier_orders.py`. **Esporta in Excel** con «Scarica Excel» (`GET /api/eye/central/supplier-orders/export?supplier=&year=`): export backend dell’intero foglio/anno, valori già calcolati, non formule, senza i fogli per articolo e ignorando filtri frontend di testo, identità e mese (la scheda articolo è nell'app); i CSV frontend invece rispettano i filtri applicabili e dichiarano se le esclusioni identità aggregate sono riferite all’intero ambito non filtrato. Non ancora: lettura di ordine/DDT/codice direttamente dall'XML delle fatture.

### Prezzi normalizzati (€/kg, €/l, €/pz)

Il confronto tra fornitori vale solo se i prezzi hanno la stessa unità. `backend/app/normalization.py` (`normalize_row_price`) calcola il prezzo confrontabile di ogni riga; le descrizioni originali non vengono mai modificate.

- **Unità della riga già kg/l** (`KG`, `K.`, `LT`, `LIT`…): il prezzo è già per kg/l, la descrizione non conta.
- **Prezzo a pezzo o a confezione** (`PZ`, `N.`, `CT`, `CARTONI`, `CF`, `SC`, `BT`… o nessuna unità): si divide per il contenuto letto nella descrizione, moltiplicato per i pezzi della confezione. Formati letti: `500G`, `1,5 KG`, `KG.1.2`, `LT.4`, `ML.310`, `G1000 X12`, `CL.20 X 24`, `24X50CL`, `GR.45 PZ.80`, `PZ 48 GR 12`, `16 PZ 200 G`, `125gX20`.
- **Solo numero di pezzi** (`50PZ`, `PZ.100`) su una confezione: €/pz. Su una riga già «a pezzo» il prezzo resta invariato.
- **Unità di misura come parole intere**: `MORETTI 66CL` non contiene «etti», `dal 06.06.2025` non contiene litri; `PANCARRE 285G 16 FETTE` ha 285 g, non 16 g; un numero davanti all'unità è un codice articolo se l'unità è seguita dal suo numero (`603 LT 1`, `6317 GR.50`).
- **Pezzo singolo o confezione?** Con `32GX32` venduto a quantità 32 il prezzo è del singolo; negli altri casi con pezzi nella descrizione il prezzo è della confezione (`ambiguous = True` nel risultato). Se come confezione verrebbe sotto 0,25 €/kg o €/l ma come singolo è credibile, vale il singolo.
- **Nessun numero inventato**: nessun contenuto affidabile, unità estranea (ore, mc, kWh, metri), prezzo ≤ 0, cartone con un peso minuscolo e nessun numero di pezzi (es. `GR.25`) o risultato sopra 500 €/kg: il prezzo resta quello grezzo (`basis = raw`).
- **Limite noto**: la normalizzazione non conosce la categoria. Per articoli non alimentari con una capacità nel nome (es. «calici CL.36») calcola comunque €/l; il confronto resta coerente tra righe dello stesso prodotto. `75x12` o `33 x24` senza unità (acqua, bibite) non sono letti.

Dove si applica: all'import (`services.create_invoice`); migrazione locale `2026-11-09-01` che ricalcola `unita_normalizzata`/`prezzo_normalizzato` di tutte le righe già salvate (con backup SQLite automatico); in lettura per i dati centrali, perché **Supabase non conserva il prezzo normalizzato** (`normalized_price`/`normalized_unit` sono vuoti sulle righe importate): `fill_normalized_price` lo completa in cache locale (`central_cache.py`), ricerca fatture centrale (`central_service.py`) e storico prodotto (`routers/reports_eye.py`, usando il nome canonico della riga). **Supabase (9 nov 2026, su richiesta esplicita):** le funzioni `eye_supremo.eye_normalize_price` / `eye_unit_base_factor` / `eye_valid_count` (migrazione `supabase/migrations/20261109070000_central_normalized_prices.sql`, replica del parser Python: **tenere allineate le due**) hanno riempito `normalized_unit`/`normalized_price` su 82.068 righe centrali su 167.283 (≈49%; le altre restano sul prezzo grezzo perché nulla di affidabile è leggibile), poi è stato rigenerato il catalogo con `eye_refresh_product_catalog()`, quindi medie/min/max del catalogo centrale ora usano il prezzo normalizzato dove disponibile. Le descrizioni originali non sono toccate. Backup dei valori precedenti (tutti vuoti) in `eye_supremo.eye_central_invoice_rows_backup_20261109`; rollback: `update ... set normalized_unit=b.normalized_unit, normalized_price=b.normalized_price from backup b where b.id=r.id`. Unità frazionarie (g, ml, cl…) con prezzo > 500 €/kg|l restano grezze. Le righe nuove o modificate vengono normalizzate in automatico dal trigger `eye_central_rows_normalize` (BEFORE INSERT/UPDATE, solo se `normalized_price` è NULL e `analysis_status='product'`); `fill_normalized_price` in lettura resta come rete di sicurezza. Per disattivarlo: `drop trigger eye_central_rows_normalize on eye_supremo.eye_central_invoice_rows;`. Il **catalogo centrale** (`eye_refresh_product_catalog`) esclude carburante, accise, trasporto, sconti/omaggi, bollo, cauzioni/imballi, storni e le righe con totale ≤ 0 (note di credito): da 26.409 a 25.847 voci, nessun prezzo negativo; la definizione precedente è in `eye_supremo.eye_refresh_product_catalog_def_backup_20261109`. Le righe restano tutte `product` e invariate (le voci extra si leggono per fornitore in «Costi extra»). Non ancora coperta: la versione online (Vercel), che calcola nel browser. Test: `backend/tests/test_price_normalization.py` (descrizioni inventate, non fatture reali).

### Stampa

Il report ha un layout dedicato **A4 orizzontale**. Quando le date diventano troppe vengono suddivise in più pagine; su **ogni pagina** vengono ripetuti prodotto, produttore/marca e fornitore, così ogni prezzo mantiene sempre il proprio riferimento. La UI espone `Stampa / PDF` e genera pagine compatte pensate per la stampa, non una semplice schermata web ridotta.

## Ricerca veloce

La ricerca parte mentre si digita:

1. **SQLite FTS5** con prefix index;
2. SQL filtrato;
3. **RapidFuzz** come fallback;
4. Qwen solo per interpretazione finale.

L'evoluzione prevista per l'archivio massivo usa prodotto canonico, alias/anti-alias, classificazione `Food & Beverage` / `Non Food`, vector search locale e Qwen solo sui casi ambigui. Similarità testuale non equivale a equivalenza semantica: per esempio `bombolone` e `bombola` devono restare separati.

## Recensioni

Le recensioni sono divise per hotel. Prima si seleziona **Giò / Choco / Brigantino**, poi si caricano i file: tutte le recensioni estratte ereditano l'hotel scelto.

Formati supportati:

- **Outlook `.msg`**;
- EML;
- TXT.

Un singolo `.msg` può contenere **più recensioni**: il parser separa i blocchi, prova a riconoscere Booking/Google/TripAdvisor, camera, data, voto e testo, e crea più record dallo stesso messaggio. Messaggi che non sembrano recensioni vengono segnalati invece di essere importati alla cieca.

**Importazione affidabile:** i voti con la virgola (`8,0`, `7,5`) sono accettati; un voto fuori scala (oltre 10 per Booking, oltre 5 per Google e TripAdvisor) viene scartato e la recensione è salvata senza voto, con avviso; un blocco difettoso non ferma le altre recensioni dello stesso file; una recensione identica (hotel, data, camera, fonte e testo) già presente non viene importata di nuovo e l'interfaccia indica quante sono state saltate. Il voto salvato resta visibile anche quando il testo non lo contiene.

**Recensioni solo voto:** una recensione senza testo scritto dall'ospite (solo il punteggio) conta nelle medie, nei voti per fonte e nei ranking, ma non viene mostrata come riga nell'archivio, nello storico e nelle segnalazioni anonime. Al suo posto compare un riquadro «Recensioni solo voto» con una voce per fonte e voto (es. «5 ★ su 10 · Booking · 3 recensioni»).

**Media camere:** nel menu Recensioni la voce **Media camere** è una pagina a sé con la media dei voti di ogni camera, **separata per fonte** e senza mescolare le scale: Booking su 10, Google e TripAdvisor su 5 (recensioni solo voto incluse). Per ogni fonte mostra media, numero di voti e minimo–massimo; in alto la media generale per fonte. Si filtra per hotel, si cerca per camera/hotel e si ordina per numero camera, media di una fonte o numero di voti. I voti fuori scala (es. 26 su Booking, causato da un giorno di calendario letto come voto) sono ignorati e segnalati con un avviso. Il calcolo è in `frontend/src/lib/roomAverages.ts` (test in `frontend/tests/roomAverages.test.ts`). **Filtro zona:** i gruppi "1/2/3/4 Cantine Wine" dell'Hotel Giò sono definiti in `frontend/src/lib/roomGroups.ts` (test in `frontend/tests/roomGroups.test.ts`); per cambiare i numeri di camera (zone e moquette) basta modificare quel file.

**Rilascio automatico dell'installer:** quando su `main` viene unita una modifica a `installer/EyeSupremo.iss` con una `AppVersion` non ancora pubblicata, il workflow *Publish Eye Supremo Windows Release* costruisce e pubblica da solo `EyeSupremo-Setup-<versione>.exe` nella GitHub Release `v<versione>`. Se quella versione esiste già non rifà la build. Resta avviabile a mano (Actions → Run workflow) o con un tag `v*`. Per rilasciare basta portare a `main` la nuova versione (package.json, backend, `installer/EyeSupremo.iss`, `docs/RELEASE_x_y_z.md`).

## Eye AI e agenti interni

Eye AI usa **Qwen 3 8B** tramite Ollama con un orchestratore locale. La UI principale chiama `/api/eye/agents/ask`; l'orchestratore decide quali specialisti servono e restituisce anche il piano eseguito.

Agenti interni:

- `router` — comprende l'intento;
- `products` — ricerca prodotto, alias e storico;
- `classifier` — classifica Food & Beverage / Non Food e sottocategorie;
- `invoices` — dati fattura e fornitore;
- `prices` — storico, medie, minimi e variazioni;
- `reviews` — recensioni, camere, servizi e ranking;
- `verifier` — controlla unità incompatibili e falsi positivi;
- `answer` — genera la risposta finale breve e verificabile.

Gli specialisti che leggono il database possono lavorare in parallelo, ma **ognuno apre una propria sessione SQLAlchemy/SQLite**: non condividono la stessa sessione tra thread. Somme, medie, ranking e confronti restano deterministici; Qwen viene usato soprattutto per interpretazione e sintesi.

La chiamata Ollama usa **structured output JSON Schema** (`answer`, `facts`, `confidence`). Se Ollama non è disponibile, l'orchestratore ricade sul motore deterministico locale. L'endpoint `/api/eye/agents/registry` espone il registro degli agenti e dei tool consentiti.

Durante l'installazione Windows lo script incluso installa Ollama se necessario e scarica automaticamente i modelli. Sono necessari Internet e spazio disco locale; i modelli non vengono committati nel repository né incorporati nell'EXE per le loro dimensioni.

### Layer mirror IA (PC ufficio)

Eye Supremo non forza un unico modello pesante. Usa un **layer mirror** sobrio:

1. **Deterministico** — SQLite calcola e recupera i dati;
2. **Veloce** (`llama3.2:3b`) — sintesi di default, adatta ai PC ufficio;
3. **Qualità** (`qwen3:8b`) — escalation solo se il veloce fallisce o ha confidenza bassa.

Policy di default: `fast_first`. In Impostazioni → IA locale si può scegliere anche `fast_only` o `quality`.

**Ricerca fatture:** estesa a **tutte** le righe prodotto dell’archivio locale e della cache — nessun tetto nascosto e **nessun prodotto speciale**. Ogni descrizione riga (limoncello, carta igienica, detergenti, bomboloni, …) è cercabile con varianti/composti; i fornitori sono diversificati in pagina. `limit`/`offset` paginano solo la UI; `total`, totali economici e conteggio fornitori coprono l’intero match set.

**Ask Fatture:** usa solo l’archivio fatture (`area=invoices`). Estrae il prodotto dalla domanda e cerca **tutte** le righe prodotto su locale + cache (+ Supabase se serve); confronta i fornitori su tutto il match set, non solo il vendor più frequente. Allo LLM arrivano ~24 righe diversificate; summary e storico usano tutti i match. Domande tipo fattura più alta / spese semplici restano deterministiche; altrimenti `llama3.2:3b` con escalation a `qwen3:8b`.

**Fattura di riferimento su ogni ricerca prodotto:** ogni riga prodotto (Fatture → risultati locali e cache/centrale, Prodotti → storico acquisti, Ask Fatture → «Dati fatture verificati») ha il pulsante **Apri** che mostra la fattura completa in un pannello laterale, con la riga cercata evidenziata e la fonte (archivio locale, cache del PC, archivio centrale). Backend: `GET /api/eye/invoice-ref/{ref}` dove `ref` è l’id fattura locale o lo `source_hash` centrale; ordine di ricerca: locale → cache PC → Supabase. Se la fattura non è disponibile (né locale né in cache né online) il pannello lo dice chiaramente.

**Report storico completo (tutti i fornitori):** il report storico unisce le fatture importate in locale **e** quelle scaricate nella cache del PC (archivio centrale), senza doppioni (stessa fattura riconosciuta per hash o per fornitore+numero+data). Cercando ad esempio «bomboloni» compaiono tutti i fornitori che li hanno venduti, con prezzi confrontati sulla stessa unità. Ogni acquisto nella matrice ha il link «fattura N» che apre la fattura di riferimento. Se la cache è incompleta il report lo segnala. L’API `GET /api/eye/reports/history-product` include `sources` (righe locali/cache, numero fornitori, `cache_complete`).

**Ricerca per parte di parola:** dal filtro nomi prodotto (elenco Prodotti, suggerimenti e report storico da archivio centrale) una parte di parola di almeno 4 caratteri trova le parole più lunghe: «bombo» trova «bombolino» e «minibombolini», «limon» trova «limoncello». Sotto i 4 caratteri la ricerca resta rigida. Corretto anche un crash del filtro su «carta igienica».

**Cache PC prima di Supabase:** Ask e le liste leggono la cache SQLite locale per **fatture** (`central_invoice_cache`) e **recensioni** (`central_review_cache`). Supabase interviene solo se la cache è vuota; l’aggiornamento resta in background.

**Bootstrap dopo il login online:** dopo la verifica personale (con cache vuota o incompleta) Eye Supremo scarica in background fatture e recensioni da Supabase nella cache del PC. Poi offline consulta solo quella cache. Manuale: Impostazioni → Sincronizzazione → *Scarica tutto per offline*.

**Stato cache a colpo d’occhio:** nella barra laterale c’è un indicatore (verde = completa, ambra = in corso/non verificata/parziale, rosso = errore o vuota) e nella Dashboard una scheda con barra di avanzamento («X di Y fatture · mancano N»). Il download confronta le fatture locali con il totale centrale: se mancano record (o il fallback ha scaricato solo le prime 500) la cache è marcata *incompleta*, non viene salvato il checkpoint e al prossimo avvio il download riprende da solo. Pulsante *Completa download* per forzarlo. Gli errori di Supabase mostrano il motivo restituito dal server (es. `Supabase 400 su eye_central_invoice_page: Credenziali non valide`) invece del solo «400 Bad Request». API: `GET /cache/bootstrap/status` → `health`, `headline`, `progress`, `invoices{local,remote_total,percent,missing}`, `ready_offline`.

Modelli inclusi nel completamento automatico:

```text
llama3.2:3b          # layer veloce (mirror)
qwen3:8b             # layer qualità
qwen3-embedding:0.6b
```

Il file `scarica-modelli-ia.bat` resta disponibile nella cartella dell'app per ripetere o completare il download dei modelli.

## Alert

Il dominio supporta alert persistenti per prezzo/anomalie. La pipeline fatture può generare alert quando il prezzo corrente supera in modo rilevante lo storico. Le righe contabili escluse non generano alert prodotto.

## Diagnostica qualità dati

La pagina **Salute dati** include una diagnostica locale e in sola lettura (`GET /api/eye/data-quality`, export `GET /api/eye/data-quality/export?format=json|csv`). Non corregge i dati, non esegue migrazioni, non sincronizza e non contatta servizi esterni; JSON e CSV vengono generati sul PC e scaricati dall'utente.

Misura righe prodotto con/senza `product_id` e spesa coinvolta, alias per stato/ambito/validità (inclusi scaduti, futuri, sostituiti, rifiutati, identità mista e più candidati), descrizioni distinte e prodotti canonici, prezzi normalizzati salvati (presente solo se positivo; negativo conteggiato a parte) e classificazione ricalcolata con le regole attuali (confrontabile, stimato/ambiguo o non confrontabile), confidence delle righe con bande esplicite per valori mancanti o fuori 0–1, policy delle righe e motivazioni, fatture senza righe, quadrature testata/righe, copertura per anno/mese, fornitore e destinazione hotel, alert per tipo/stato e gruppi di duplicati soltanto sospetti. Il KPI «Fatture da verificare» conta fatture distinte nell'unione di quadrature fuori tolleranza, fatture senza righe e duplicati sospetti, senza sommare segnali sovrapposti. Una riga senza policy è trattata come prodotto, coerentemente con ricerca e report; le percentuali di spesa usano il valore assoluto di `totale_riga`. Tolleranze di quadratura: 0,02 € per imponibile + IVA contro totale, 0,05 € per somma di tutte le righe contro imponibile (imponibile zero con righe nonzero è fuori tolleranza se la differenza supera 0,05 €). La chiave duplicati fornitore/numero/data/totale esclude numero vuoto e totale zero e normalizza spazi e maiuscole/minuscole del numero. In pagina l'elenco fornitori è limitato ai primi 20 e l'export ai primi 100 per spesa prodotto assoluta, con indicazione esplicita se troncato; anche esempi di quadrature e duplicati sono limitati con flag di troncamento, mentre i conteggi restano completi. Il CSV è pensato per Excel italiano (BOM UTF-8, delimitatore `;`, decimali con virgola) e neutralizza come testo le celle che potrebbero essere interpretate come formule, senza alterare i numeri negativi veri. La classificazione dei prezzi ricalcola ancora le regole su tutte le righe prodotto a ogni apertura/export: è una scansione locale lineare, senza cache, per mantenere il report sempre fresco.

## Identità prodotti

La Fase 1 introduce fondazioni locali, matcher in shadow, coda decisionale “Da verificare” e, con la PR 4, l’integrazione dell’identità in ricerca, storico, catalogo, ordini, configurazione/monitoraggio e diagnostica. Le migrazioni SQLite `2026-12-13-01`/`-02` sono additive, transazionali e idempotenti (la `-02` sostituisce il vecchio vincolo alias con unicità per ambito/fornitore/codice, anche su database che hanno già applicato la `-01`): usano il backup pre-migrazione verificato esistente, aggiunge UUID e attributi strutturati a `products`, ambito/stato/metodo/punteggio/evidenze/codice fornitore a `product_aliases`, codice articolo alle righe fattura e le tabelle `invoice_row_matches`, `product_match_decisions`, `product_relationships`, `product_review_items`, `product_configs` e `product_tracking`. Descrizioni originali, totali e spesa non vengono riscritti; nessuna fusione automatica di prodotti è eseguita.

All'avvio, `product_groups`, `product_configs` e `product_tracking` in `settings` vengono importati in modo idempotente nelle nuove tabelle. I JSON restano leggibili e sono ancora la fonte compatibile: le modifiche da API gruppi/configurazioni/monitoraggio fanno dual-write nelle tabelle identità sotto lo stesso lock identità del rebuild matcher/decisioni/modalità (read-modify-write JSON, cache gruppi e import legacy serializzati; import annidato nel cambio modalità senza scartare la transazione in corso), mentre conflitti e nomi non risolti vengono registrati nel report locale `product_identity_import_report` senza inventare collegamenti. Un JSON legacy presente ma malformato (incluso `null`) viene saltato senza applicare rimozioni o cancellazioni; all'avvio un `product_groups` malformato non impedisce import di configurazioni/monitoraggio e rollback. Alias umani o specifici di un fornitore non vengono appropriati dall'import gruppi: i gruppi legacy sono decisioni umane globali, quindi possono creare un alias globale separato e dichiarato nelle evidenze affiancando quello fornitore preservato. Alias rifiutati, suggeriti, superseded o fuori validità non risolvono l'identità; un alias rifiutato o legacy fuori validità blocca l'intero gruppo senza collegamenti parziali né riattivazioni. La diagnostica Salute dati ne espone solo conteggi aggregati. Le righe già collegate ricevono un match `legacy_unknown`, oppure `confirmed` solo se un alias confermato esatto, di ambito compatibile con il fornitore della fattura e valido alla sua data, giustifica quel collegamento; i gruppi legacy creano alias confermati e match tracciati.

L'impostazione locale `product_identity_v1_mode` accetta `off`, `shadow` e `on` e parte da `off`. Con `off` il comportamento è legacy e l'import non riempie `invoice_rows.product_id` dove era vuoto; in `shadow` stato, alias, affidabilità ed esclusioni previste sono dichiarati in API/UI ma risultati, raggruppamenti e numeri economici restano legacy e `product_id` non viene riempito; i prodotti provvisori creati dai gruppi legacy e quelli creati dalla coda restano nascosti fuori dalla coda in `off`/`shadow`; solo `on` riempie i collegamenti tracciati e usa identità `confirmed`/`auto_high` nei confronti, senza mai scavalcare match umani/matcher rifiutati o verso un altro prodotto. Il rollback applicativo consiste nel riportare il flag a `off` (o `shadow`): vengono azzerati solo i `product_id` riempiti dalla nuova logica con provenienza registrata, senza toccare collegamenti preesistenti o decisioni, e schema e decisioni restano inattivi. Le nuove importazioni XML FatturaPA conservano il codice articolo fornitore da uno o più `CodiceArticolo`, preferendo tipi articolo/fornitore/interno ed escludendo EAN/GTIN, insieme alla forma normalizzata derivata sempre dal codice sorgente per confronti futuri. La sincronizzazione identità su Supabase resta separata: la PR 4 prepara solo il contratto payload locale, senza migrazioni o applicazioni sul centrale.

Il matcher deterministico `matcher-v3` (`backend/app/product_matching.py`) raggruppa le righe prodotto in cluster per fornitore, codice articolo se presente, descrizione normalizzata e attributi discriminanti; genera candidati solo da blocchi indicizzati (codice fornitore, EAN/GTIN valido, descrizione/firma esatta, marca+categoria, contenuto+token, token rari, massimo 50 candidati per cluster, con pre-filtro ai 15 più promettenti e troncamento dichiarato nell’evidenza) senza confronti quadratici. Estrae marca, categoria, gusto, contenuto in g/ml/pz, pezzi confezione, unità di vendita, codice fornitore, EAN e discriminanti (misura/materiale/colore/linea) riusando normalizzazione, riconoscimento e varianti esistenti. Il punteggio è deterministico e spiegabile (evidenza testuale, gusto, contenuto, marca, categoria, confezione/unità), con tetti per attributi mancanti, token significativi extra/mancanti non spiegati dagli attributi (per esempio decaffeinato o surgelato), alias solo suggeriti/scaduti, codice diverso, marca diversa o nome generico. Il ranking usa prima confermato/codice, poi esatto/firma, similarità testuale non cappata e solo dopo lo score cappato: un quasi uguale non vince sull’esatto o sul confermato per id minore, e gli alias suggeriti dal matcher non rafforzano il candidato alla rigenerazione successiva. Bande: `confirmed` solo per alias/codice già confermati e validi con ambito compatibile e senza troncamento candidati (oltre il limite potrebbe esserci un secondo confermato, quindi diventa conflitto senza collegamento); `auto_high` solo con punteggio almeno 0,96, attributi discriminanti completi in entrambe le descrizioni (gusto, contenuto, marca, categoria/sottocategoria, confezione e unità di vendita esatta; pezzo e confezione sono unità diverse), nessun conflitto/troncamento e margine almeno 0,08 sul secondo candidato; poi `suggested_high/medium/low`, `variant_candidate`, `conflict` e `unmatched`. Gusto, contenuto, confezione, marca, unità o discriminanti diversi sono vincoli duri: non producono lo stesso prodotto automatico, ma variante/conflitto. Lo stesso codice di un altro fornitore non prova l'identità; codice confermato dello stesso fornitore con attributi o descrizione/categoria semanticamente divergenti diventa conflitto, proteggendo dal riuso codice. La validità degli alias è valutata alle date delle fatture del cluster: un alias futuro non conferma il passato, uno scaduto oggi ma valido allora è riconosciuto e una validità parziale su più periodi diventa conflitto esplicito senza collegamento automatico. Alias rifiutati non vengono riproposti, alias suggeriti/scaduti/superseded non risolvono, alias fornitore restano l'ambito predefinito per le nuove proposte e decisioni umane di qualunque stato o `product_id` preesistenti non vengono sovrascritti; la provenienza di rollback è registrata solo quando il matcher riempie davvero la riga. Relazioni `not_same` confermate tra il migliore e qualunque altro candidato plausibile producono conflitto e alias matcher suggeriti vengono superseded se il candidato diventa variante/conflitto. Non vengono creati o fusi prodotti canonici e il prezzo non è usato come prova.

Con flag `off` il matcher non scrive nulla. In `shadow`, all'avvio in background (solo se la firma completa degli input è cambiata) e dopo l'import di nuove fatture genera candidati, alias suggeriti supplier-scoped, match proposti e casi `product_review_items` ordinati per impatto, ma non riempie `invoice_rows.product_id` e non cambia ricerca, storico, catalogo, ordini o dati economici. In `on`, solo `confirmed`/`auto_high` senza conflitti riempiono `product_id` con provenienza `product_identity_v1` per il rollback tramite flag; i suggeriti restano proposte e nessuna fusione automatica di prodotti canonici viene eseguita. La rigenerazione è idempotente: fingerprint caso stabili per sorgente+candidato indipendentemente da `case_type`/versione, nessun churn di versioni se nulla cambia, casi rimandati/risolti preservati e casi aperti/applicati non più generati marcati `stale` nelle rigenerazioni complete e, per le sorgenti seme, anche nell’incrementale; duplicati preesistenti stessa sorgente+candidato vengono riconciliati mantenendo l’identità umana rimandata/risolta. L’incrementale da import espande le nuove righe all’intero cluster storico ricalcolando la normalizzazione dalla descrizione grezza (anche se quella salvata è vuota o di una versione diversa; impatto/spesa/esempi completi), usa query mirate sui candidati invece di indicizzare tutto il catalogo e non dichiara aggiornato l’intero database: la firma completa precedente resta quella confrontata all’avvio. La firma è calcolata sullo snapshot di lettura prima della scrittura, escludendo gli output derivati del matcher, e l’applicazione avviene con commit a blocchi; un import arrivato durante il rebuild completo in background viene accodato/coalescato e processato dopo, senza bloccare la registrazione della fattura. Rebuild matcher, decisioni, undo, cambio modalità, import legacy e salvataggi gruppi/configurazioni/monitoraggio (inclusa creazione prodotto legacy) condividono lo stesso lock identità nel processo e ricaricano lo stato pulito dopo l'attesa: una decisione o un gruppo legacy salvato mentre un rebuild è in corso aspetta la fine del rebuild (e la decisione deve ricaricare l'anteprima se caso/match sono cambiati) invece di essere sovrascritto dai bulk update matcher; le acquisizioni annidate, come import legacy dentro il cambio modalità, non scadono/scartano modifiche non ancora committate. Casi `confirmed`/`auto_high` applicati in `on` hanno stato `applied`, non aperto, e si riaprono come proposte in `shadow`. API per profili `developer`/`supremo`: `GET /api/eye/product-identity/summary`, `GET /api/eye/product-identity/review-queue` (filtri stato/tipo/banda/fornitore/spesa/testo/categoria, paginazione limitata) e `GET /api/eye/product-identity/review-queue/{case_id}` con evidenze ed esempi fattura. La diagnostica Salute dati/CSV espone aggregati matcher: modalità, versione, casi per stato/tipo/banda, impatto aperto e copertura righe/spesa per stato match.

La coda **Da verificare** (Fase 1, PR 3, `backend/app/product_review.py` e `frontend/src/pages/ProductReview.tsx`) è raggiungibile dal menu locale, da Prodotti e da Salute dati, con badge dei casi aperti aggiornato anche dopo decisioni/cambio modalità; nella versione online il pulsante Prodotti è disabilitato come “solo locale” e la pagina locale non viene renderizzata. Mostra casi ordinati per impatto, filtri con debounce per testo/categoria/spesa, dettaglio affiancato sorgente/candidato, stato/scadenza snooze, attributi, spiegazioni, conflitti ed esempi fattura con conteggio mostrati/totali. Le azioni sono “È lo stesso”, “Sono varianti”, “Sono diversi” e “Decidi più tardi” (7/30/90 giorni), più ricerca/assegnazione manuale a un prodotto attivo e creazione di un nuovo prodotto canonico dalla coda. Senza candidato, stesso/varianti/diversi sono disabilitati; casi risolti/stale/dismissed sono in sola lettura, mentre un caso rimandato mostra la scadenza e può essere deciso esplicitamente prima dalla sua scheda. “Varianti” crea/assegna un prodotto sorgente distinto e una relazione `variant_of`, senza mescolare gli storici; “diversi” registra un alias rifiutato supplier-scoped, non supersede alias confermati verso altri prodotti e non impedisce una successiva assegnazione esplicita al prodotto corretto; nessuna azione fonde automaticamente o esplicitamente due prodotti canonici esistenti (una futura fusione canonici richiede anteprima dedicata). Lo snooze è del cluster: un solo keeper resta rimandato, il matcher aggiorna impatto/reasons preservando la scadenza, trasferisce il keeper se cambia candidato invece di aprire subito un nuovo caso e riapre il caso alla scadenza; con zero righe prodotto eleggibili anche lo snooze è bloccato e non nasconde un caso stale.

Prima dell’applicazione il backend calcola un’anteprima obbligatoria con modalità, sorgente, destinazione/nuovo prodotto, giorni snooze, righe/spesa coinvolte e modificate, righe escluse, avvisi ed effetto sui gruppi legacy. L’anteprima restituisce un token fingerprint legato a caso/versione, payload esatto, modalità, cluster/righe/match, alias rilevanti, target e gruppi: modificare azione, target, nota, nome, snooze, caso o modalità invalida l’anteprima in UI e il backend rifiuta token stale/diversi con `stale_preview`. Il prodotto scelto manualmente è ammesso solo per assegnazione esplicita e non trapela in stesso/varianti/diversi/crea/rimanda. Preview e apply segnalano subito alias umani confermati in conflitto, target non attivo/fuso/archiviato o nascosto, e zero righe eleggibili: in quest’ultimo caso nessuna identità viene modificata e il caso non viene chiuso. I conflitti alias rispettano ambito, codice fornitore e validità alle date fattura (vecchio codice solo supplier-scoped o alias scaduto non bloccano; un alias globale esatto confermato blocca anche con vecchio codice; validità parziale blocca). Validazione stretta rifiuta booleani/float per id, versioni, snooze e pezzi, contenuto zero/negativo/oltre 1.000.000/NaN/infinito/non numerico, campi prodotto sconosciuti/non stringa e chiavi idempotenza non stringa. Descrizioni/normalizzazioni alias sono conservate complete anche oltre 300 caratteri.

Ogni decisione richiede actor da sessione quando l’auth è configurata (altrimenti actor locale esplicito), ruolo `developer`/`supremo`, `expected_version`, token anteprima e chiave di idempotenza. Le scritture identità (matcher, decisioni, undo, modalità, import legacy e salvataggi gruppi/configurazioni/monitoraggio) sono serializzate con lo stesso lock nel processo, ricaricano lo stato da DB e usano claim atomico `WHERE version/status`: una seconda sessione con versione vecchia riceve conflitto senza sovrascrivere. L’idempotenza confronta il fingerprint completo di decisioni, creazione prodotto, cambio modalità e undo: stessa chiave con payload diverso è conflitto, replay solo se identico, replay di una decisione annullata richiede una nuova chiave e gare con la stessa chiave non duplicano né sovrascrivono. Cronologia/undo usano touched/delta reali e indici batch (niente scansione quadratica degli snapshot): l’undo ripristina solo i campi cambiati dalla decisione, preserva modifiche successive non toccate e gruppi indipendenti, e blocca con `undo_state_changed` se campi toccati, gruppi legacy o riferimenti esterni al prodotto creato sono divergenti; dipendenze attive vanno annullate in ordine inverso.

Con flag `off` coda/cronologia sono in sola lettura e preview/decisioni/undo/creazione sono bloccati. In `shadow` le decisioni umane registrano alias/match, relazioni e cronologia, ma non riempiono `invoice_rows.product_id`, non aggiornano `product_groups` e i prodotti `legacy_group`/`review_queue` restano nascosti fuori coda, inclusa la ricerca manuale: ricerca/report/catalogo/ordini non cambiano. Passando a `on`, la sincronizzazione applica decisioni umane confermate a `product_id` e gruppi legacy con provenienza per decisione; tornando a `shadow`/`off` rimuove solo effetti tracciati, preservando gruppi manuali/preesistenti/indipendenti e collegamenti preesistenti. Se il matcher aveva già riempito righe, la conferma umana adotta la provenienza così il rollback shadow/off le azzera; “diversi” in `on` azzera anche un riempimento verso un terzo prodotto; in `shadow` registra il riempimento originario come pending e solo il passaggio a `on` lo azzera una volta, senza cancellare ricollegamenti successivi né ripristinare collegamenti rifiutati. Cambio modalità, sincronizzazione umana/gruppi e import legacy avvengono in un’unica transazione: se l’import fallisce il flag non cambia e la cache gruppi resta allo stato committato (aggiornata solo dopo commit). Il rebuild candidati resta in background/idempotente. Endpoint aggiuntivi: `POST .../review-queue/{case_id}/preview`, `POST .../review-queue/{case_id}/decisions`, `GET .../decisions`, `POST .../decisions/{decision_id}/undo`, `GET .../products/search`, `POST .../products`, `POST .../mode`, `POST .../rebuild-candidates`. Descrizioni originali invariate, nessun dato reale nei test e nessuna scrittura Supabase. L’integrazione identità in ricerca/report/catalogo/ordini è descritta sotto (PR 4).

### Integrazione PR 4: ricerca, catalogo, report, ordini

La PR 4 (`backend/app/product_identity_integration.py`) definisce una semantica unica del flag per tutte le viste:

- **`off`**: comportamento legacy. Ricerca, catalogo, report e ordini non usano alias/codici/stato identità, UUID esplicito, configurazione stabile preesistente o policy identità per filtrare, raggruppare, ordinare o calcolare numeri; le risposte possono dichiarare solo `identity.mode="off"`.
- **`shadow`**: anteprima dichiarativa. API e UI mostrano stato identità, alias, codici, `would_be_reliable`/`would_include_in_on` e righe/spesa che verrebbero escluse in `on`, ma risultati, raggruppamenti, ordine, chiavi ordini, configurazione/monitoraggio per nome legacy e numeri economici restano esattamente quelli legacy/`off`; `reliable` è sempre `false`, l’UUID candidato non viene inviato per salvare configurazione/monitoraggio e una proposta `suggested` (anche con banda `auto_high`) resta esclusa/da verificare. La preview è coerente con `on`: righe solo alias/codice e contratti cache/centrale `shadow` would-be `confirmed`/`auto_high` entrano solo in campi preview/selettore dichiarati, mai nei numeri legacy; più UUID/unità restano un selettore preview separato per UUID e unità.
- **`on`**: identità attiva. Ricerca e catalogo possono trovare prodotti tramite nome canonico, alias confermati/suggeriti etichettati e codice fornitore; i confronti economici usano solo match applicati `confirmed`/`auto_high` verso prodotto attivo con `identity_state="confirmed"` (i prodotti fusi risolvono al successore, gli archiviati non sono identità affidabile). Identità `provisional`/`legacy` non è mai affidabile finché non confermata, anche con match `confirmed`: stato/ragione dichiarati sono `provisional`/`legacy`. `suggested` con banda `auto_high` e `auto_high` non applicato sono proposte escluse con etichetta/tono da verificare, non affidabili; suggeriti, ignoti, legacy non verificati, identità miste, più candidati, conflitti, rifiuti, sostituiti, scaduti/futuri e unità incompatibili sono esclusi dal riepilogo principale e sempre dichiarati con righe e spesa. Gusto/formato/marca diversi e relazioni `not_same` restano separati; nessuna fusione automatica di prodotti canonici.

**Ricerca fatture** (`GET /api/eye/search/live`): in `shadow` annota le righe legacy con `identity`, codice fornitore e UUID senza cambiare insieme/ordine/numeri; le righe trovabili solo da alias/codice sono restituite a parte in `identity_preview_results` con totali preview dichiarati (`identity_preview_total`, `summary_would_include_preview`), fuori da `results`/`total`/`summary` legacy. In `on` aggiunge righe pertinenti da alias/nome/codice e ordina per tier affidabili prima (`confirmed`, poi `auto_high`, poi suggerite/ignote), diversificando per fornitore solo dentro ciascun tier così pagina e diversificazione non espellono gli affidabili; `supplier_count` segue i fornitori affidabili (`supplier_count_all`/`supplier_count_reliable` dichiarati a parte). Etichette `search_reason` distinguono alias/codice suggerito o confermato e match suggerito/confermato (es. `alias_suggested_match_confirmed`, `alias_confirmed_match_suggested`), oltre a provisional/legacy/archiviato/altro prodotto. Cap candidati/righe identità e pre-filtri SQL (alias scaduti/futuri, righe contabili escluse) hanno metadati esatti: esattamente al cap non è troncamento, troncamento scansione dichiarato a parte. Un codice fornitore trova solo righe dello stesso fornitore dell’alias: codici uguali di fornitori diversi non vengono uniti. Alias rifiutati/superseded non fanno trovare righe.

**Catalogo Prodotti** (`GET /api/products`, dettaglio locale e centrale per nome): ogni voce può portare `identity` con UUID, stato prodotto/identità, alias confermati/suggeriti, codici fornitore, casi aperti, relazioni varianti/`not_same`, configurazione/monitoraggio stabili e affidabilità righe/spesa. In `on` le statistiche economiche locali usano solo righe affidabili e gli UUID locali distinti non vengono ri-fusi dal raggruppamento per nome; in `shadow` le statistiche restano legacy e l’affidabilità è un’anteprima. Se il centrale risponde per nome, in `on` possono essere aggiunti prodotti locali trovati da alias/codice; una voce centrale senza identità locale univoca è dichiarata `unknown`/fallback nome, non affidabile. Il dettaglio frontend passa `product_uuid` quando disponibile, seleziona un solo prodotto per UUID/unità e non somma alias, omonimi o unità diverse: storico e medie sono separati per unità, alias mostrano stato/validità e codici fornitore sono qualificati con fornitore/stato/validità (per esempio scaduto o rifiutato). Online, senza backend locale, l’assenza del badge significa identità non disponibile, non affidabilità zero.

**Report storico** (`GET /api/eye/reports/history-product?q=&product_uuid=`): suggerimenti e selettore varianti passano l’UUID stabile quando disponibile; una query che risolve in modo forte nome/alias/codice confermato seleziona quel prodotto; più prodotti/varianti risolti restano nel selettore separato. In `on` punti e riepilogo principale includono solo righe locali `confirmed`/`auto_high` e l’unità dominante compatibile; righe suggerite/ignote/conflitto/altro prodotto/unità incompatibile sono in `identity.excluded` ed `excluded_identity_points` con righe/spesa. Righe cache/centrale entrano nel confronto `on` solo con contratto `product-identity-v1` validato (modalità `on`, banda/stato `confirmed`/`auto_high`, UUID canonico coerente, prodotto attivo e identità confermata; un contratto `shadow` would-be non è economico in `on`); senza contratto verificato sono dichiarate con ragione specifica o `central_identity_unverified`, escluse con righe/spesa e non sostituiscono un riepilogo locale affidabile né creano un riepilogo economico non verificato. Un contratto cache/centrale verso un prodotto locale `provisional`/`legacy` resta bloccato/escluso. UUID esplicito inesistente/archiviato/bogus è terminale, senza fallback per nome/centrale; più UUID affidabili aprono il selettore senza fusione, separato per UUID e unità con acquisti/spesa/media non vuoti. In `shadow` punti e riepilogo restano legacy, mentre preview/selettore includono anche righe solo alias/codice/cache e contratti `shadow` would-be coerenti con `on`; l’affidabilità è riferita all’intero report, non ai filtri UI. CSV e stampa riportano stato/UUID o candidato dichiarato/esclusi, con ambito filtri e affidabilità/esclusioni aggregate riferite all’intero report; la matrice frontend precalcola la mappa fornitore×data e l’autocomplete intercetta Home/End solo con lista aperta. Anche il percorso Ask/agenti che costruisce uno storico alternativo da righe locali/cache/centrale applica in `on` lo stesso gate affidabile e unità dominante.

**Ordini fornitore**: da fatture, in `on` la chiave articolo è `product:<uuid>` solo se il match è affidabile; suggeriti/rifiuti/conflitti/archiviati con lo stesso codice fornitore non vengono fusi dal codice e restano separati per stato/candidato/descrizione, con gruppo `mixed`, conteggi da verificare e quantità/prezzi separati per unità. La chiave fornitore è stabile tra locale e cache usando nome normalizzato e `supplier_id_local` del contratto. In `shadow` la chiave resta la descrizione legacy e `proposed_key` dichiara la chiave futura; in `off` resta il comportamento precedente, incluse le righe service secondo policy legacy. Movimenti, consegne, riepilogo, prezzi, fatture ricevute e verifiche espongono codice, descrizioni sorgente, prodotto/UUID, stato e conteggi suggeriti/ignoti/misti/rifiutati/sostituiti/scaduti/futuri, con filtro UI “Solo identità da verificare” applicato a consegne, dettaglio, riepilogo, prezzi e fatture. Le chiavi React includono l’unità; il rendering è a blocchi da 200 righe, mentre i CSV frontend esportano tutte le righe filtrate caricate con header/valori dalla stessa sorgente e ambito aggregato dichiarato. Dal foglio `.xlsx`, codice/descrizione vengono collegati solo ad alias dello stesso fornitore o alias globale confermato e valido; alias scaduti/futuri, conflitti codice/descrizione, rifiutati/superseded e prodotti archiviati sono distinti e non affidabili. La chiave originale del foglio resta la chiave di viste/export e dettaglio articolo: `product:<uuid>` non ri-aggrega chiavi foglio diverse né riscrive i dati sorgente.

**Configurazione e monitoraggio**: `GET/PUT /api/product-config` e `/api/product-tracking` accettano `product_id`/`product_uuid` oltre a `source_name`. Le risposte includono chiavi legacy per nome e chiavi stabili `product:<uuid>`; salvataggio e import legacy riconoscono la chiave stabile senza conflitti col nome corrente/legacy. Rinominare `nome_canonico` non scollega configurazione, pezzi per confezione o monitoraggio. PUT parziali preservano i campi assenti e incrementano la versione una sola volta; riferimenti UUID/id incoerenti, tipi errati e `source_name` incompatibile sono respinti; successore fuso ha priorità sul predecessore, omonimi non ereditano configurazioni altrui e vecchie chiavi nome non restano ambigue. In `off`/`shadow` report e UI usano solo la configurazione legacy per nome/descrizione e non inviano UUID/id per config/monitoraggio; la stabile vale solo in `on`. In `on`, senza chiave stabile il fallback per nome è usato solo se backend/chiave lo dichiara univoco o legato allo stesso UUID/id; dopo il salvataggio una chiave nome ambigua non viene aggiunta allo stato locale, così la configurazione di un omonimo non trapela sugli altri in sessione. Quando l’auth è configurata, PUT config/monitoraggio richiedono ruolo `developer`/`supremo`; GET/PUT seguono la policy di sessione/ruolo configurata dal backend.

**Diagnostica**: Salute dati e export JSON/CSV includono `product_identity_coverage`: modalità/effetto economico e semantica preview in `off`/`shadow`, righe/spesa confermate, `auto_high`, suggerite (un suggerito con banda `auto_high` non è incluso), ignote, legacy, conflitti, rifiuti, archiviati/altro prodotto, copertura affidabile solo verso prodotto attivo, alias per stato/ambito/validità, conflitti alias/codice, prodotti per stato, coda aperta/rimandata, decisioni, configurazioni/monitoraggio e copertura codice articolo. Sono aggregati SQL locali senza descrizioni reali negli export. Export Excel ordini e Salute dati generati dal backend restano sull’intero ambito senza filtri frontend, dichiarato in UI (Salute dati: fornitori fino a 100 ed esempi limitati/troncati segnalati, conteggi completi); CSV/stampa frontend dichiarano ambito/limiti sorgente e rispettano i filtri applicabili, senza che il limite di rendering riduca l’export.

**Contratto centrale**: alla conferma import, ogni riga del payload centrale include `codice_articolo_fornitore`, forma normalizzata e oggetto versionato `product_identity` (`product-identity-v1`) con UUID applicato solo se affidabile in `on` (candidato suggerito/shadow in `candidate_product_uuid`), nome canonico/fallback descrizione originale, `product_status`, stato identità, stato/banda/metodo/score match, `reliable` solo in `on` affidabile, `would_be_reliable` separato per preview e codice fornitore. I consumatori validano versione, modalità, banda/stato, coerenza UUID/candidato e prodotto attivo prima di usare il contratto. Il gateway attuale ignora i campi extra e continua a usare descrizione/nome: nessuna migrazione, deploy o scrittura Supabase produzione viene applicata in PR 4. Schema e limiti in `docs/CENTRAL_IDENTITY_CONTRACT.md`; la persistenza centrale richiede una PR separata con approvazione esplicita.


**Correzioni verifica finale PR 4:** Ask/agenti accettano come identità economica solo un contratto centrale/cache validato oppure una riga locale autorevole marcata dal codice che ha letto il DB locale: stringhe nel payload come `source="local"`, `identity_source="local_authoritative"` o `identity.source="local_authoritative"` sono autodichiarazioni cache/centrale e non provano nulla. Un semplice dizionario `identity` dichiarato `confirmed`, UUID bogus/non canonico, score stringa, stato/banda/ragione/canonico incoerenti, candidato diverso, conflitto, rifiuto, prodotto archiviato o identità `provisional`/`legacy` restano dichiarati ma non entrano in contesto economico, medie, inclusi o riepiloghi. In `shadow` la preview prevede `on` anche per righe trovabili solo tramite alias/codice locale/cache/centrale e contratti `shadow` would-be (dichiarate `preview_only`, fuori dai numeri legacy), con selettore preview multi-UUID/unità e unità dominante sul pool preview; risultati e numeri legacy shadow restano invariati. I selettori multi-UUID sono separati per UUID **e unità**, limitati a perimetro query e prezzo valido finito, senza match vuoti: niente medie kg/pz né affidabilità dell'intero prodotto fuori query. Merge Ask/report/cache/centrale deduplicano a occorrenze semantiche (stessa riga da più sorgenti conta una volta, linee identiche distinte restano per conteggio); oltre il cap esclusi con overlap non deducibile il totale è dichiarato come limite superiore (`excluded_points_total_is_upper_bound`). Il prompt Ask usa solo `identity.reliable=true` in `on` per i confronti economici, cita esclusi/unverified/suggested/provisional/legacy come esclusi, tratta shadow would-be come preview non applicata e chiede di scegliere la variante con più UUID/unità. Report e ricerca dichiarano codice/alias di altro prodotto, ignoto, rifiutato e conflitto con etichette dedicate (`supplier_code_other_product`, `alias_other_product`), mai come match esatto del prodotto cercato. Gli omonimi centrali senza UUID restano voci distinte tramite `catalog_key` (fingerprint stabile), senza attribuzione di identità/statistiche locali per solo nome, con deduplica prima di ordinamento/paginazione e `catalog_key` come chiave UI/selezione. Il dettaglio locale in `on` usa `history_reliable` (altro prodotto/archiviato esclusi e dichiarati) con statistiche coerenti. Configurazione/monitoraggio con nome canonico ambiguo (attivo+archiviato o più omonimi) richiedono riferimento univoco: UI blocca il salvataggio e backend risponde 400 dichiarato, nessuna scrittura sull'attivo da una riga archiviata/ambigua. Il registro **Fatture ricevute** (ordini da fatture e foglio) espone `identity`, `identity_states`, `identity_review_rows` e ambito, così filtro/badge/CSV funzionano in `shadow`/`on` e restano legacy in `off`. La ricerca fatture mostra badge stato/codice/canonico in `shadow`/`on`, totali euro con ambito dichiarato (affidabile/tutte/non verificate in `on`; legacy e preview in `shadow`), ordinamento dichiarato (affidabili prima poi data diversificata per fornitore in `on`; data diversificata legacy/shadow; ordinamento colonne solo sulla pagina mostrata) e cap candidati identità 50 / righe identità 1.000 esposti in risposta e UI con segnalazione del limite raggiunto. Prezzi/spese booleani, infiniti o NaN sono esclusi/dichiarati; il validatore contratto rifiuta UUID nil, canonico vuoto, `supplier_id_local` non positivo, score non finito/fuori 0–1 e `identity_state` diverso da `confirmed` per l'affidabile, con `would_be_reliable` solo per forme preview coerenti. L'export Excel ordini include colonne identità in italiano (modalità, stato, affidabile, canonico/candidato, UUID, ambito) nelle schede pertinenti; i CSV neutralizzano le formule anche con spazi iniziali; tabelle con `aria-sort`, caricamento con live region e niente interattivi annidati in `role="button"`. Limiti residui: ricerca full-archive per i totali con record leggeri, report locale oltre 25.000 righe e cache oltre 5.000 troncati e dichiarati, catalogo centrale massimo 2.000 voci senza offset remoto, export backend Excel/Salute dati sull'intero ambito dichiarato, registro foglio aggregato per numero fattura (numeri duplicati con date diverse possono aggregare insieme), accessibilità senza test DOM/browser dedicato, persistenza centrale Supabase in PR separata.
**Correzioni residui PR #152 area C (ordini/foglio/ricerca/Excel):** negli ordini la provenienza identità è solo quella impostata dal codice che carica la fattura (`identity_provenance=local_code` locale; cache/centrale `cache_contract`/`central_contract`): righe cache/centrale che si autodichiarano `local_authoritative` vengono ripulite e passano solo dal validatore del contratto `product-identity-v1`, un UUID non canonico non crea mai gruppo economico né candidato raggruppabile e prodotti `provisional`/`legacy` (o senza `identity_state=confirmed` esplicito) non sono mai affidabili/would-be in ordini, foglio, ricerca e UI finché non confermati. L'export Excel ordini neutralizza come testo (quotePrefix, valore mostrato invariato) ogni cella formula/DDE di tutte le schede — articolo, codice, ordine, fattura, descrizione, note, titoli — mentre i numeri veri restano numerici; i CSV frontend lasciano numeriche le stringhe puramente numeriche anche negative (`-12,50`) e neutralizzano formule come `-2+3`. Ricerca fatture: in `on` gli affidabili precedono davvero gli altri (diversificazione fornitori dentro ogni tier, anche cache centrale), in `shadow` risultati/totali restano legacy e l'anteprima would-include include separatamente le righe trovabili solo da alias/codice (`preview_only_rows`, fuori dai legacy); cap esatti dichiarati in risposta e UI — candidati identità max 50 e righe identità max 1.000, con restituiti e flag troncato esatti (esattamente al cap = non troncato) — e conteggi fornitori per ambito (`supplier_count_reliable`/`supplier_count_would_include`, liste affidabili in `on`). Badge centrale anche online/senza risposta locale: codice e contratto conservati nella cache, identità validata in UI con le stesse regole strette (provisional/legacy/UUID bogus mai affidabili, candidato dichiarato come candidato anche in CSV); la ricerca centrale online dichiara il cap pagina (`truncated`, totale solo restituito, fornitori della pagina). Stampa storico con troncamenti backend dichiarati nell'intestazione stampata e date a blocchi da 14; rendering ordini memoizzato e payload foglio senza `evidence` duplicata per riga; accessibilità: label ricerca, ordinamenti separati per tabella con `aria-sort`, loading/anteprime con live region, focus ed Escape, anteprima centrale da tastiera, autocomplete con opzioni `role=option` e stato annunciato, ambito Excel/CSV dichiarato.

**Correzioni verifica finale PR 4:** Ask/agenti accettano come identità economica solo un contratto centrale/cache validato oppure l'identità locale autorevole (`source="local"`/`identity_source="local_authoritative"`): un semplice dizionario `identity` dichiarato `confirmed`, un candidato diverso, conflitto, rifiuto o prodotto archiviato restano dichiarati ma non entrano in contesto, medie, inclusi/esclusi o riepiloghi. In `shadow` la preview prevede `on` anche per righe trovabili solo tramite alias/codice (dichiarate `preview_only`, fuori dai numeri legacy) e calcola l'unità dominante sul pool preview affidabile; risultati e numeri legacy shadow restano invariati. I selettori multi-UUID sono separati per UUID **e unità**, limitati a perimetro query e prezzo valido finito: niente medie kg/pz né affidabilità dell'intero prodotto fuori query. Report e ricerca dichiarano codice/alias di altro prodotto, ignoto, rifiutato e conflitto con etichette dedicate (`supplier_code_other_product`, `alias_other_product`), mai come match esatto del prodotto cercato. Gli omonimi centrali senza UUID restano voci distinte tramite `catalog_key` (fingerprint stabile), senza attribuzione di identità/statistiche locali per solo nome, con deduplica prima di ordinamento/paginazione e `catalog_key` come chiave UI/selezione. Il dettaglio locale in `on` usa `history_reliable` (altro prodotto/archiviato esclusi e dichiarati) con statistiche coerenti. Configurazione/monitoraggio con nome canonico ambiguo (attivo+archiviato o più omonimi) richiedono riferimento univoco: UI blocca il salvataggio e backend risponde 400 dichiarato, nessuna scrittura sull'attivo da una riga archiviata/ambigua. Il registro **Fatture ricevute** (ordini da fatture e foglio) espone `identity`, `identity_states`, `identity_review_rows` e ambito, così filtro/badge/CSV funzionano in `shadow`/`on` e restano legacy in `off`. La ricerca fatture mostra badge stato/codice/canonico in `shadow`/`on`, totali euro con ambito dichiarato (affidabile/tutte/non verificate in `on`; legacy e preview in `shadow`), ordinamento dichiarato (affidabili prima poi data diversificata per fornitore in `on`; data diversificata legacy/shadow; ordinamento colonne solo sulla pagina mostrata) e cap candidati identità 50 / righe identità 1.000 esposti in risposta e UI con segnalazione del limite raggiunto. Prezzi/spese booleani, infiniti o NaN sono esclusi/dichiarati; il validatore contratto rifiuta UUID nil, canonico vuoto, `supplier_id_local` non positivo, score non finito/fuori 0–1 e `identity_state` diverso da `confirmed` per l'affidabile, con `would_be_reliable` solo per forme preview coerenti. L'export Excel ordini include colonne identità in italiano (modalità, stato, affidabile, canonico/candidato, UUID, ambito) nelle schede pertinenti; i CSV neutralizzano le formule anche con spazi iniziali; tabelle con `aria-sort`, caricamento con live region e niente interattivi annidati in `role="button"`. Limiti residui: ricerca full-archive per i totali con record leggeri, report locale oltre 25.000 righe e cache oltre 5.000 troncati e dichiarati, catalogo centrale massimo 2.000 voci senza offset remoto, export backend Excel/Salute dati sull'intero ambito dichiarato, registro foglio aggregato per numero fattura (numeri duplicati con date diverse possono aggregare insieme), accessibilità senza test DOM/browser dedicato, persistenza centrale Supabase in PR separata.

## Spazio dati separato

Eye Supremo condivide temporaneamente l'infrastruttura Supabase di MultiHotel per evitare un secondo progetto/costo, ma ha un confine applicativo dedicato: schema logico `eye_supremo` + bucket privato `eye-invoices`. Le tabelle legacy `public.eye_central_*` restano disponibili durante il cutover per non rompere installazioni esistenti. HotelGio è fuori scope e non viene modificato. Vedi [docs/SUPABASE_SPACE.md](docs/SUPABASE_SPACE.md).

## Ponte Supabase

Sul progetto **Apice MultiHotel** sono presenti:

- `eye_sync_memberships`
- `eye_sync_objects`
- Edge Function `eye-supremo-sync`
- tabelle centrali `eye_central_invoices`, `eye_central_invoice_rows`, `eye_central_suppliers`;
- funzione SQL `eye_central_invoice_page` per lettura autenticata paginata;
- cache SQLite locale `central_invoice_cache`, usata per elenco fatture veloce;
- la prima apertura su un PC vuoto avvia automaticamente la replica in background;
- la ricerca di prodotto/famiglia usa ancora l'indice centrale quando la cache non contiene le righe.
- recensioni: `eye_central_reviews`, upsert autenticato all'importazione e pull nella cache `central_review_cache`;
- endpoint diagnostici: `/api/eye/central/sync/status` e `/api/eye/reviews/sync/status`.

L'Edge Function richiede JWT valido. `developer` e `supremo` possono essere configurati per lettura globale; gli altri utenti ricevono solo gli hotel autorizzati dalla membership server-side.

Variabili locali in `.env.example`:

```text
EYESUPREMO_SYNC_ENABLED=false
EYESUPREMO_SUPABASE_URL=
EYESUPREMO_SUPABASE_PUBLISHABLE_KEY=
EYESUPREMO_SUPABASE_ACCESS_TOKEN=
```

La replica centrale usa il token personale ottenuto dal login online; nessun PIN centrale condiviso viene usato nella nuova modalità. L'app continua a funzionare offline sui dati già replicati; il percorso legacy JWT resta opzionale per gli oggetti multi-hotel.

## Versione online (sola lettura, Vercel + Supabase)

Il frontend puo' essere pubblicato su **Vercel** (progetto `eye-supremo`, Root Directory `frontend`) e parlare direttamente con le Edge Functions Supabase `eye-identity` (login) e `eye-central-gateway` (dati), senza backend FastAPI. Si attiva con le variabili di build `VITE_EYE_BACKEND=supabase`, `VITE_SUPABASE_URL` e `VITE_SUPABASE_PUBLISHABLE_KEY` (chiave pubblicabile, non segreta). Codice: `frontend/src/lib/supabaseDataService.ts`.

- **Disponibile**: login con profilo centrale (sessione 12 h) e elenco/ricerca fatture.
- **Anche online (sola lettura)**: dettaglio fattura, fornitori (elenco e scheda), prodotti (elenco e storico prezzi). Il frontend chiama direttamente le funzioni RPC di Supabase `eye_central_invoice_detail`, `eye_central_supplier_page`/`_detail`, `eye_central_product_page`/`_detail` con il token di sessione (nessuna nuova Edge Function). L'elenco prodotti online e' il catalogo centrale grezzo: le regole del backend Python (unione nomi, riconoscimento Open Food Facts, filtri) restano solo sul PC; unione/configurazione prodotti non sono disponibili online.
- **Utenti (online)**: pagina "Utenti" nel menu (profili centrali): crea utente, cambia PIN, disattiva/riattiva, tramite le azioni `list_users`/`create_user`/`set_pin`/`set_active` di `eye-identity`. Gli id numerici della UI sono l'ordine dell'elenco. Cambiare il PIN o disattivare un profilo revoca le sue sessioni (se e' il proprio, serve un nuovo accesso); l'ultimo profilo attivo non si puo' disattivare.
- **Recensioni (online)**: le recensioni centrali (`eye_central_review_page`, poche migliaia) si scaricano una volta per sessione e si calcolano nel browser con `frontend/src/lib/reviewsEngine.ts`, porta TypeScript di `review_importers.py` (pulizia testo, fonte/voto, identita') e `eye_services.py` (classificazione, ranking camere/servizi, andamento camere); il lessico e' in `reviewLexicon.ts` (generato da `eye_services.py`: **tenere allineati**). Come la cache del PC, non separa le email-digest in piu' recensioni (`split_review_blocks` non portato). Import file e invio a Supabase non sono disponibili online.
- **Non ancora online**: report storico prodotto, destinazione fattura, dashboard, report, storico, categorie, alert, salute dati, archivio file, import fatture, Ollama/IA.
- **Profili nel login**: online l'elenco dei profili (`supremo`, `sviluppatore`) e' fisso in `supabaseDataService.ts` e compare come suggerimenti e pulsanti sotto il nome utente; vanno aggiornati se si creano altri profili centrali.
- **Smartphone**: nella versione online il menu mostra solo Fatture; sotto i 760 px le tabelle con `data-label` diventano schede (CSS in fondo a `styles.css`), campi a 16 px (niente zoom su iOS), aree sicure (notch) e `manifest.webmanifest` per "Aggiungi a Home". Per avere le schede su una nuova tabella basta mettere `data-label` sulle `td`.
- **Navigazione smartphone (online)**: in testata c'e' l'interruttore **Fatture | Recensioni** (`.top-switch` in `Shell.tsx`); cambiando area si apre la **Home** (`OnlineHome.tsx`, pagina `home`): 4 riquadri a forme tonde/blob con i numeri chiave (Fatture: fatture, fornitori, prodotti, utenti; Recensioni: recensioni valide, voto medio, camera top, camera da migliorare), ognuno apre la sezione. La barra in basso e il Menu cambiano con l'area: Fatture = Home, Fatture, Fornitori, Prodotti, Menu (Utenti, Esci); Recensioni = Home, Panoramica, Ranking, Recensioni, Menu (Media camere, anonime, Ranking anonime, Storico). Online sono nascoste le voci non disponibili (Analisi IA, Recensioni online, Feedback, Impostazioni). Sottotitoli, selettore "Mostra" e selettore area della sidebar nascosti; ricerca fissa in alto. Testato a 320, 390 e 430 px.
- **Login**: i campi hanno `name`/`autocomplete` standard, quindi il gestore password del browser/telefono compila nome utente e PIN; l'ultimo nome utente usato viene ricordato sul dispositivo (mai il PIN). Su Chrome usa anche la Credential Management API (salva dopo l'accesso, precompila all'apertura) perche' il login non ricarica la pagina.
- **Sicurezza**: prima di esporre fatture reali, cambiare il PIN predefinito del profilo centrale (`EYESUPREMO_CENTRAL_USERNAME_OVERRIDE` / `EYESUPREMO_CENTRAL_PIN_OVERRIDE`).

## Avvio sviluppo

Requisiti: Python 3.11+ e Node 22.12+.

```powershell
setup.bat
start.bat
```

API locale compatibile: `http://127.0.0.1:8000/api/docs`. Il frontend usa la facciata versionata `/api/v1` per impostazione predefinita; in futuro può puntare a un servizio remoto impostando `VITE_EYE_API_URL` e `VITE_EYE_API_PREFIX` senza modificare il codice React.
UI dev: `http://127.0.0.1:5173`

## Installer Windows (app nativa)

Il PC finale **non deve avere Python o Node**. L'eseguibile è un'**app Windows a finestra** (WebView2), non una pagina aperta nel browser.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\build_windows.ps1
```

Lo script compila React, crea la cartella `dist/EyeSupremo/` (con `EyeSupremo.exe`) con PyInstaller (`--onedir --windowed` + pywebview) e incorpora la UI. Si usa la modalità cartella e non il file unico (`--onefile`) perché quest'ultimo si estrae in `%TEMP%` a ogni avvio e, se l'antivirus o Windows blocca l'estrazione, compare l'errore «Failed to load Python DLL … python312.dll». `installer/EyeSupremo.iss` con Inno Setup 6 produce `release/EyeSupremo-Setup.exe`.

- Doppio clic su Eye Supremo → si apre **solo la finestra dell'app** (icona taskbar, senza barra indirizzi).
- Nessuna console CMD e nessun Chrome/Edge con URL `http://127.0.0.1:8765`.
- Serve il runtime **Microsoft Edge WebView2** (già presente su Windows 10/11 aggiornati).
- I dati restano in `%LOCALAPPDATA%\EyeSupremo`, separati dall'eseguibile.

`start.bat` resta solo per lo sviluppo (Vite + browser).

## Lavoro con più agenti (Claude, Cursor, GPT)

Le regole condivise sono in `AGENTS.md` (richiamato da `CLAUDE.md` e da `.cursor/rules/`): un ramo per agente, PR piccole, nessun segreto,
test prima di ogni PR, procedura di rilascio. Lo stato del lavoro e i passaggi di consegna si annotano in `docs/HANDOFF.md`.

## Test e CI

```powershell
cd backend
pytest -q
cd ..\frontend
npm ci
npm run build
```

La PR esegue automaticamente backend test + frontend test + frontend build, la scansione SkillSpector e la pipeline Windows genera l'installer (nome file `EyeSupremo-Setup-<versione>.exe`, versione da tenere allineata in `frontend/package.json`, `backend/app/main.py`, `backend/app/update_service.py` e `installer/EyeSupremo.iss`).

## Sicurezza

- dati reali locali per default;
- autenticazione locale con PIN e sessione (PIN con hash PBKDF2-SHA256, mai salvato in chiaro);
- ruolo ricavato dalla sessione, non accettato liberamente dal browser dopo la configurazione;
- hotel delle recensioni limitato ai permessi utente;
- agenti con strumenti dichiarati e limitati;
- sessioni database isolate per worker concorrente;
- Qwen non modifica direttamente fatture o prodotti;
- upload con limiti e nomi generati;
- hash duplicati;
- audit log;
- sync remota centrale con sessione personale revocabile e paginazione;
- nessun token reale committato.

## Limitazioni note

- i prezzi normalizzati dei dati centrali si calcolano in lettura e sono stime quando `ambiguous` è vero (pezzo singolo o confezione non distinguibile dalla descrizione); vedi «Prezzi normalizzati»;
- il parser `.msg` usa euristiche sui digest reali e va affinato progressivamente sui formati di posta che incontriamo;
- le recensioni importate con le versioni fino alla 2.0.16 possono essere salvate come intera email in un unico record, con camera e voto sbagliati (es. un giorno della data letto come voto): le medie per camera ne risentono finché quei record non vengono reimportati o corretti;
- il primo popolamento della cache può richiedere alcuni minuti; le aperture successive leggono SQLite;
- `qwen3-embedding:0.6b` è predisposto, mentre FTS5 + RapidFuzz sono ancora il motore di retrieval attivo; la ricerca vettoriale/canonicalizzazione massiva sarà il passo successivo quando verrà caricato l'archivio delle fatture.


## Riconoscimento prodotti (Open Food Facts)

Ogni prodotto in elenco e nella selezione del report storico mostra categoria, marca e provenienza riconosciute dalla descrizione di fattura. Il riconoscimento è **locale e offline**: usa un dizionario di categorie in italiano ricavato dalla tassonomia di [Open Food Facts](https://it.openfoodfacts.org/) (licenza ODbL, © contributori Open Food Facts), integrato con marche e voci non alimentari (energia, lavanderia, imposte…) tipiche delle fatture.

- Dizionario: `backend/app/data/off_categories_it.json`, rigenerabile con `python scripts/build_off_categories.py`.
- Nessuna chiamata all'API di Open Food Facts a runtime (limiti di richieste e uso offline).
- Marche e famiglie si estendono in `backend/app/product_recognition.py` (`BRANDS`, `NON_FOOD`, `EXTRA_FOODS`).
- Prodotti **non alimentari**: oltre alle famiglie manuali (imposte, energia, lavanderia…), le righe senza esito alimentare usano le tassonomie Open Products Facts e Open Beauty Facts (`backend/app/data/off_nonfood_it.json`, rigenerabile con `python scripts/build_nonfood_categories.py`) e mostrano famiglia e sottocategoria (es. «Pulizia e igiene › Shampoo»). Le voci contabili restano manuali.

### Ask Fatture: integrazione dalla centrale
Se la cache PC non è verificata completa, Ask integra sempre i risultati locali con una ricerca su Supabase (timeout 25 s), così un prodotto presente solo nell'archivio centrale mostra tutti i fornitori e non una riga sola.

### Credenziali centrali e variabili d'ambiente (modalità precedente)

Queste variabili sono usate soltanto con `EYESUPREMO_CENTRAL_IDENTITY_ENABLED=false`. Nella modalità centrale personale si usa il login, senza override condivisi.
Le vecchie variabili Windows `EYESUPREMO_CENTRAL_USERNAME` e `EYESUPREMO_CENTRAL_PIN` vengono ignorate (causavano «Credenziali non valide» dopo il ripristino del PIN predefinito). Per cambiare le credenziali centrali si usano `EYESUPREMO_CENTRAL_USERNAME_OVERRIDE` e `EYESUPREMO_CENTRAL_PIN_OVERRIDE`.
La sincronizzazione recensioni non invia più un checkpoint vuoto come data (errore «invalid input syntax for type timestamp»), e l'errore «Credenziali non valide» indica l'utente, senza esporre PIN o token.

### Ask Fatture: pertinenza dei risultati
Ask tiene solo le righe la cui **descrizione** è il prodotto cercato (non il nome del fornitore) e di famiglia compatibile, usando il riconoscimento prodotti: autofatture/voci contabili e accessori (es. «molla portacarta igienica») non finiscono più nel confronto prezzi. Se l'archivio centrale non risponde, Ask lo segnala con il motivo invece di mostrare un risultato parziale senza avvisi.

### Sinonimi di prodotto
La ricerca tratta «marmellata», «confettura» e la sigla «MARM.» come lo stesso prodotto (le righe di dolci pronti come «crostata alla marmellata» e gli accessori come dispenser o dosatori restano fuori dal confronto prezzi). Nuovi sinonimi si aggiungono in `PRODUCT_FAMILY_ALIASES` (`backend/app/product_taxonomy.py`).

### Un prodotto, più produttori
Cercando un prodotto (es. «crostata», «marmellata») l'elenco e la scelta del report storico mostrano **una sola voce** con tutti i nomi e produttori trovati, così il confronto prezzi per fornitore è unico. Le ricerche dove la misura conta (acqua, carta igienica, A4, lampadine) continuano a proporre le varianti da scegliere. Logica in `collapse_to_product` (`backend/app/product_recognition.py`).

### Simulazione su dati reali (ricerca prodotti)

Verificati banane, birra, caffè, latte, mozzarella, pomodori, prosciutto, uova, yogurt: ogni prodotto resta una sola voce con tutti i produttori. Correzioni: la ricerca per parte di parola scatta in mezzo alla parola solo da 6 caratteri (così «uova» non trova «nuova»), parole di confezione (sgrassato, vassoio, busta) non escludono più un alimento, e «MOZZ.» è riconosciuto come mozzarella.

### Ricerca esatta con le virgolette

Scrivendo la parola tra virgolette (`"olio"`, anche in Ask: «chi mi vende "olio"?») la ricerca trova solo la **parola intera**: niente parti di parola, sinonimi o correzioni (`"olio"` non trova «gasolio»). Senza virgolette resta la ricerca flessibile. In più: «vino» non trova più «bovino/ovino», «olio» non trova «gasolio» (le parole corte contano solo a inizio parola) e i tovaglioli di carta sono «Monouso e tavola» e si uniscono in un solo prodotto, distinti dal servizio di lavanderia.

### Ricerca a più parole («crostata marmellata»)

Con due o più parole la ricerca richiede **tutte** le parole (plurali e sinonimi inclusi: crostata≈crostate, marmellata≈marm≈confettura) e non si riduce più al solo sinonimo «marmellata». Così «crostata marmellata» riunisce in un solo prodotto crostata/crostate alla marmellata/crostate marmellate e non mostra più confetture, cornetti o dosatori. Una parola sola funziona come prima.

### Ricerca incompleta o lunga («crost», «crostate marmellate crostata»)

Mentre si scrive, o con 3+ parole, il testo non basta a capire il prodotto: la famiglia viene dedotta dalle voci trovate. Se almeno due voci (e metà del totale) sono nella stessa famiglia (es. «Crostate») si fondono in una sola, senza toccare le voci non imparentate. Funziona offline, senza Ollama: l'IA locale resta per la risposta di Ask, il raggruppamento dei nomi è deterministico (più veloce e ripetibile).

### Nomi equivalenti fusi anche nell'elenco catalogo

Anche senza ricerca (elenco catalogo, suggerimenti) le voci che sono lo stesso prodotto scritto in modo diverso diventano **una sola riga** con tutti i produttori: «crostata marmellata», «crostate alla marmellata», «crostate alle marmellate», «crostate marmellate». Si confrontano le parole utili senza articoli/preposizioni e senza desinenza (plurale/femminile), con «marm» = marmellata. Formati e misure restano nell'impronta (acqua 75x12 ≠ acqua 100x12) e si fondono solo voci della stessa famiglia riconosciuta. I nomi originali restano in `canonical_names` per storico e confronto fornitori.


### Materiali, sinonimi e famiglie (carta, plastica, marmellata…)

- **Materiali** (`carta`, `cartone`, `plastica`, `vetro`, `alluminio`, `legno`): la ricerca restituisce i prodotti *fatti* di quel materiale (carta igienica, bicchieri di carta, shopper, posate in plastica). Cibo e bevande solo *avvolti* o confezionati nel materiale («capocollo in carta», «caramelle in plastica») e i contributi CONAI restano esclusi. Un bicchiere di carta è quindi un prodotto di carta.
- **Parole in qualsiasi ordine e sinonimi**: «bombolone choco» e «choco bombolone» trovano gli stessi prodotti; `choco`, `cioccolato`, `ciocc`… e `bombolone`, `bomboloni`, `bombolino`… sono equivalenti. Le abbreviazioni dei fornitori (`marm`, `confet`, `ciocc`) valgono solo come parola intera (non `marm` ≠ marmo).
- **Famiglie**: «marmellata» trova anche `marm.`, `confettura`, `confet`, `conf extra`, ma non crostate, marmo o confetti.
- **Gusto e grammatura**: le varianti di una famiglia sono etichettate con gusto (arancia, fragola, frutti di bosco…) e contenuto della singola unità (`25gx100` = 25 g) e ordinate per gusto e poi grammatura (`backend/app/product_variants.py`). Le descrizioni originali non vengono mai modificate.

### Report storico: ricerca per marca e nome canonico

La ricerca del report storico trova una riga anche quando la parola cercata è nella **marca** o nel **nome canonico** del prodotto collegato, non solo nella descrizione scritta dal fornitore (es. «pago» trova «SUCCO ACE 200ML» se il prodotto è «Succo Pago Ace», marca Pago). Il controllo anti-collisione (`_row_matches_search` in `backend/app/report_service.py`) accetta la riga se la descrizione originale, quella normalizzata oppure marca + nome canonico corrispondono alla ricerca; le righe senza alcun legame con il prodotto cercato restano escluse. Test: `backend/tests/test_report_brand_and_canonical_match.py`.
