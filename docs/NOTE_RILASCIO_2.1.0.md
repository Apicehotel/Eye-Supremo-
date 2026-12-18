# Eye Supremo 2.1.0 — Note di rilascio

Release di assestamento: porta sui PC tutto il lavoro fatto dopo la 2.0.53
(Fase 0, Fase 1 «identità prodotti» e sincronizzazione centrale C1–C7).
**All'avvio non cambia nulla nel comportamento quotidiano**: le novità sono
presenti ma spente di default, e si attivano solo con i gate approvati uno
alla volta.

## Cosa cambia per gli hotel

- **Pagina Salute dati più ricca**: nuova diagnostica sulla qualità dei dati
  locali (conteggi, copertura, export) per capire a che punto è l'archivio di
  ogni PC prima di qualsiasi attivazione.
- **Identità dei prodotti (dietro interruttore, spento)**: l'app ora sa
  riconoscere che «crostata marmellata» e «crostata alla marmellata» possono
  essere lo stesso prodotto, distinguendo gusti, formati e marche diversi.
  C'è una coda **«Da verificare»** dove una persona decide i casi dubbi:
  nessuna fusione automatica, le descrizioni originali delle fatture non
  vengono mai toccate. Finché l'interruttore resta spento, ricerca, report,
  catalogo e ordini funzionano esattamente come nella 2.0.53.
- **Preparazione alla sincronizzazione tra PC (spenta)**: è presente
  l'infrastruttura per condividere tra i PC le identità dei prodotti decise
  dalle persone (non i suggerimenti automatici), con ruoli chiari: solo
  l'amministrazione carica le fatture XML; gli altri PC consultano e possono
  solo completare un dato di normalizzazione mancante (es. quanti pezzi ci
  sono in una scatola). Niente parte da solo: prima serve l'inventario dei PC
  e la scelta del PC primario (gate G2).
- **Catalogo online**: resta quello per nome, come oggi. La versione per
  codice univoco (UUID) è pronta ma si attiva solo alla fine, con il gate G5.

## Cosa resta spento di default

| Funzione | Stato all'avvio |
|---|---|
| Identità prodotti (`product_identity_v1_mode`) | `off` — comportamento 2.0.53 |
| Sincronizzazione centrale (`central_identity_sync_mode`) | `off` — nessun contatto col centrale |
| Catalogo online | per nome (v1); UUID solo dopo gate G5 |
| Gateway identity-sync su Supabase | non deployato; flag server spento |

## Aggiornamento dei PC

- L'installer si installa sopra la versione precedente: i dati locali
  (database SQLite in `%LOCALAPPDATA%\EyeSupremo`) restano al loro posto.
- Al primo avvio la 2.1.0 applica le nuove migrazioni locali: sono **solo
  aggiunte** (nuove tabelle e colonne per identità e sincronizzazione, nessun
  dato esistente viene cancellato o riscritto). Prima di applicarle, l'app
  crea automaticamente un backup del database; in caso di errore l'intera
  migrazione viene annullata e l'app continua con la struttura precedente.
- Come sempre, è prudente fare una copia del database prima di aggiornare i
  PC con gli archivi più importanti.

## Stato dei gate (per Domenico)

- **G1 (schema centrale)** — fatto il 17 dicembre 2026: schema C1/C2/C7
  applicato a Supabase produzione, con la variante approvata per la vista di
  ricerca. Gateway **non** deployato, flag spento.
- **G2 (inventario e caricamento primario)** — prossimo passo: inventario in
  sola lettura dei PC e scelta del primario. Vedi
  `~/workspace/projects/eye-supremo/G2_INVENTARIO_E_CARICAMENTO.md` (fuori dal repo).
- **G3/G4/G5** — shadow sugli altri PC, attivazione sync, catalogo UUID:
  ciascuno richiede approvazione separata.
