// C6: upsert fatture centrale senza delete cieco — row_key/fingerprint
// stabili, righe sparite `superseded` mai cancellate, colonne identità
// dal contratto product-identity-v1 validato fail-closed, asserzione
// sospesa se il prodotto non è nel registro centrale.
// Soli dati inventati; ignorato senza EYE_IDENTITY_TEST_DB; mai contro
// Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import bcrypt from "npm:bcryptjs@2.4.3";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const uuid = () => crypto.randomUUID();
const hash = () => [...crypto.getRandomValues(new Uint8Array(32))]
  .map((b) => b.toString(16).padStart(2, "0")).join("");

Deno.test({
  name: "identity-sync C6: upsert righe row_key/fingerprint, superseded, identità validata",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
    let gateway: Deno.ChildProcess | undefined;
    const product = uuid();
    const unknownProduct = uuid();
    const invoiceHash = `hash-inventato-c6-${hash().slice(0, 16)}`;
    const identityFor = (productUuid: string, over: Record<string, unknown> = {}) => ({
      contract_version: "product-identity-v1", mode: "on", reliable: true,
      applied: true, product_uuid: productUuid, identity_state: "confirmed",
      product_status: "active", match_status: "confirmed", match_band: "confirmed",
      match_method: "human", supplier_code: "ABC-C6", supplier_code_normalized: "ABC-C6",
      supplier_id_local: 999999, ...over,
    });
    const row = (desc: string, qty: number, total: number, identity: unknown = null) => ({
      descrizione_originale: desc, descrizione_normalizzata: desc.toLowerCase(),
      quantita: qty, unita_originale: "PZ", unita_normalizzata: "pz",
      prezzo_unitario: qty ? total / qty : 0, totale_riga: total,
      aliquota_iva: 22, prezzo_normalizzato: null, confidence: 1,
      product_identity: identity,
    });
    try {
      await sql.unsafe(`create schema if not exists extensions;
        create extension if not exists pgcrypto with schema extensions;
        do $$ begin
          if not exists(select 1 from pg_roles where rolname='anon') then create role anon; end if;
          if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated; end if;
          if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role; end if;
        end $$;
        create schema if not exists eye_supremo;
        create table if not exists eye_supremo.eye_central_users(
          username text primary key, pin_hash text not null, role text not null,
          active boolean not null default true);
        create table if not exists eye_supremo.eye_central_suppliers(
          id bigint generated always as identity primary key,
          ragione_sociale text not null, partita_iva text unique, codice_fiscale text);
        create table if not exists eye_supremo.eye_central_invoices(
          id bigint generated always as identity primary key,
          source_hash text unique, source_filename text, supplier_id bigint,
          invoice_number text, invoice_date date, taxable numeric, vat numeric,
          total numeric, currency text, destination_hotel text,
          extracted_text text, updated_at timestamptz not null default now());
        create table if not exists eye_supremo.eye_central_invoice_rows(
          id bigint generated always as identity primary key,
          invoice_id bigint references eye_supremo.eye_central_invoices(id),
          original_description text, normalized_description text, quantity numeric,
          original_unit text, normalized_unit text, unit_price numeric,
          line_total numeric, vat_rate numeric, normalized_price numeric,
          confidence numeric, analysis_status text, exclusion_reason text);
        -- Altri test della stessa suite creano versioni minimali di
        -- queste tabelle: completa le colonne che l'upsert usa, in modo
        -- ripetibile e indipendente dall'ordine dei test.
        alter table eye_supremo.eye_central_suppliers
          add column if not exists ragione_sociale text,
          add column if not exists partita_iva text,
          add column if not exists codice_fiscale text;
        alter table eye_supremo.eye_central_invoices
          add column if not exists source_filename text,
          add column if not exists supplier_id bigint,
          add column if not exists invoice_number text,
          add column if not exists invoice_date date,
          add column if not exists taxable numeric,
          add column if not exists vat numeric,
          add column if not exists total numeric,
          add column if not exists currency text,
          add column if not exists destination_hotel text,
          add column if not exists extracted_text text,
          add column if not exists updated_at timestamptz not null default now();
        alter table eye_supremo.eye_central_invoice_rows
          add column if not exists original_description text,
          add column if not exists normalized_description text,
          add column if not exists quantity numeric,
          add column if not exists original_unit text,
          add column if not exists normalized_unit text,
          add column if not exists unit_price numeric,
          add column if not exists line_total numeric,
          add column if not exists vat_rate numeric,
          add column if not exists normalized_price numeric,
          add column if not exists confidence numeric,
          add column if not exists analysis_status text,
          add column if not exists exclusion_reason text`);
      const migrationC1 = await Deno.readTextFile(
        new URL("../migrations/20261215170000_central_identity_sync_c1.sql", import.meta.url));
      await sql.unsafe(migrationC1);
      await sql.unsafe(migrationC1);
      const migrationC2 = await Deno.readTextFile(
        new URL("../migrations/20261215220000_central_identity_sync_c2.sql", import.meta.url));
      await sql.unsafe(migrationC2);
      await sql.unsafe(migrationC2);
      await sql.unsafe(`alter table eye_supremo.eye_central_users
        add column if not exists display_name text not null default 'Admin'`);
      await sql`insert into eye_supremo.eye_central_users(username,display_name,pin_hash,role)
        values('admin','Admin',${await bcrypt.hash("654321", 10)},'developer')
        on conflict(username) do update set pin_hash=excluded.pin_hash, role='developer', active=true`;
      // Prodotto presente nel registro centrale, attivo/confermato.
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status, identity_state, revision)
        values (${product}, 'Prodotto inventato C6', 'prodotto inventato c6',
                'active', 'confirmed', 1)
        on conflict (product_uuid) do nothing`;

      gateway = new Deno.Command(Deno.execPath(), {
        args: ["run", "--node-modules-dir=manual", "--allow-env", "--allow-net",
               new URL("../functions/eye-central-gateway/index.ts", import.meta.url).pathname],
        env: { SUPABASE_DB_URL: databaseUrl!, PORT: "18876", EYE_IDENTITY_SYNC_ENABLED: "true" },
        stdout: "null", stderr: "piped",
      }).spawn();
      const request = async (body: Record<string, unknown>) => {
        const response = await fetch("http://127.0.0.1:18876", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username: "admin", pin: "654321", ...body }),
        });
        return { status: response.status, body: await response.json() };
      };
      let ready = false;
      for (let i = 0; i < 100; i++) {
        try { await request({ action: "unknown" }); ready = true; break; }
        catch { await new Promise((resolve) => setTimeout(resolve, 100)); }
      }
      assert(ready, "Gateway C6 non partito");
      const upsert = (rows: unknown[]) => request({
        action: "upsert_invoice", source_hash: invoiceHash,
        source_filename: "fattura-inventata-c6.xml",
        supplier: { ragione_sociale: "Fornitore Inventato C6 Srl",
                    partita_iva: "01234567897", codice_fiscale: null },
        invoice: { numero: "C6-1", data: "2026-12-01", imponibile: 100, iva: 22, totale: 122 },
        rows,
      });

      // Primo import: riga 0 con identità affidabile (prodotto nel
      // registro), riga 1 senza contratto.
      const first = await upsert([
        row("PRODOTTO INVENTATO C6", 2, 50, identityFor(product)),
        row("ALTRA RIGA INVENTATA", 1, 10),
      ]);
      assert(first.status === 200 && first.body.ok === true, JSON.stringify(first.body));
      assert(first.body.rows === 2 && first.body.rows_with_identity === 1 &&
             first.body.rows_superseded === 0 && first.body.rows_identity_suspended === 0,
             JSON.stringify(first.body));
      let rows = await sql`
        select id, row_key, row_index, row_fingerprint, row_status, product_uuid,
               identity_reliable, identity_revision, supplier_code
        from eye_supremo.eye_central_invoice_rows
        where row_key like ${invoiceHash + ':%'} order by id`;
      assert(rows.length === 2, JSON.stringify(rows));
      assert(rows[0].row_key === `${invoiceHash}:0` && rows[1].row_key === `${invoiceHash}:1`);
      assert(rows.every((r: any) => r.row_fingerprint && r.row_status === "current"));
      assert(rows[0].product_uuid === product && rows[0].identity_reliable === true &&
             Number(rows[0].identity_revision) === 1 && rows[0].supplier_code === "ABC-C6",
             JSON.stringify(rows[0]));
      assert(rows[1].product_uuid === null && rows[1].identity_reliable === false);
      const firstRowId = rows[0].id;
      const secondRowId = rows[1].id;
      const firstFingerprint = rows[0].row_fingerprint;

      // Re-import con una riga in meno: la riga 1 sparisce come
      // `superseded` (mai cancellata), la riga 0 cambia quantità/totale
      // (fingerprint nuova, stessa riga fisica e identità preservata
      // anche senza contratto nel re-import).
      const second = await upsert([
        row("PRODOTTO INVENTATO C6", 3, 75),
      ]);
      assert(second.body.rows_superseded === 1, JSON.stringify(second.body));
      rows = await sql`
        select id, row_key, row_fingerprint, row_status, product_uuid, identity_reliable
        from eye_supremo.eye_central_invoice_rows
        where row_key like ${invoiceHash + ':%'} order by id`;
      assert(rows.length === 2, `Delete cieco o duplicati: ${JSON.stringify(rows)}`);
      const current = rows.filter((r: any) => r.row_status === "current");
      const superseded = rows.filter((r: any) => r.row_status === "superseded");
      assert(current.length === 1 && superseded.length === 1 &&
             superseded[0].row_key === `${invoiceHash}:1`, JSON.stringify(rows));
      const kept = current.find((r: any) => r.row_key === `${invoiceHash}:0`);
      assert(kept, "Riga 0 current assente dopo re-import");
      assert(kept.id === firstRowId && kept.row_fingerprint !== firstFingerprint &&
             kept.product_uuid === product && kept.identity_reliable === true,
             `Identità/fingerprint re-import: ${JSON.stringify(kept)}`);

      // Contratto verso prodotto ignoto: asserzione sospesa dichiarata,
      // nessuna identità inventata, identità precedente preservata.
      // La riga all'indice 1 torna: la superseded viene riattivata
      // (stessa riga fisica), non duplicata.
      const third = await upsert([
        row("PRODOTTO INVENTATO C6", 3, 75, identityFor(unknownProduct)),
        row("RIGA NUOVA INVENTATA", 4, 20),
      ]);
      rows = await sql`
        select id, row_status from eye_supremo.eye_central_invoice_rows
        where row_key = ${`${invoiceHash}:1`}`;
      assert(rows.length === 1 && rows[0].id === secondRowId &&
             rows[0].row_status === "current",
             `Riattivazione superseded: ${JSON.stringify(rows)}`);
      assert(third.body.rows_identity_suspended === 1, JSON.stringify(third.body));
      const afterThird = await sql`
        select product_uuid, identity_reliable from eye_supremo.eye_central_invoice_rows
        where row_key = ${`${invoiceHash}:0`} and row_status = 'current'`;
      assert(afterThird[0].product_uuid === product && afterThird[0].identity_reliable === true,
             JSON.stringify(afterThird));

      // Contratto non affidabile (suggested/shadow): mai persistito.
      const fourth = await upsert([
        row("PRODOTTO INVENTATO C6", 3, 75,
            identityFor(product, { match_status: "suggested", match_band: "auto_high" })),
        row("RIGA NUOVA INVENTATA", 4, 20,
            identityFor(product, { mode: "shadow" })),
      ]);
      assert(fourth.body.rows_with_identity === 1, JSON.stringify(fourth.body));
      const afterFourth = await sql`
        select row_key, product_uuid from eye_supremo.eye_central_invoice_rows
        where row_status = 'current' and row_key like ${invoiceHash + ':%'}
        order by row_key`;
      assert(afterFourth[0].product_uuid === product && afterFourth[1].product_uuid === null,
             JSON.stringify(afterFourth));

      // --- Destinazione hotel: il gateway salva solo i tre codici
      // ammessi (gio/choco/brigantino), normalizzati trim/lowercase;
      // qualsiasi altro valore (sconosciuto, non stringa, assente)
      // diventa NULL dichiarato, mai un dato sporco e mai un errore
      // che blocchi l'upsert. Un re-import aggiorna la destinazione.
      const destOf = (h: string) => sql`
        select destination_hotel from eye_supremo.eye_central_invoices
        where source_hash = ${h}`;
      const upsertDest = (h: string, destination: unknown, include = true) => request({
        action: "upsert_invoice", source_hash: h,
        source_filename: "fattura-inventata-dest.xml",
        supplier: { ragione_sociale: "Fornitore Inventato C6 Srl",
                    partita_iva: "01234567897", codice_fiscale: null },
        invoice: { numero: "DEST-1", data: "2026-12-02", imponibile: 10, iva: 2.2, totale: 12.2 },
        ...(include ? { destination_hotel: destination } : {}),
        rows: [row("RIGA DESTINAZIONE INVENTATA", 1, 5)],
      });
      const destCases: [string, unknown, boolean, string | null][] = [
        ["gio-spazi", " GIO ", true, "gio"],
        ["choco-misto", "Choco", true, "choco"],
        ["brigantino-ok", "brigantino", true, "brigantino"],
        ["sconosciuto", "hotel-sconosciuto", true, null],
        ["non-stringa", 42, true, null],
        ["assente", undefined, false, null],
      ];
      for (const [label, value, include, expected] of destCases) {
        const h = `hash-inventato-dest-${label}-${hash().slice(0, 16)}`;
        const res = await upsertDest(h, value, include);
        assert(res.status === 200 && res.body.ok === true,
               `Destinazione ${label}: ${JSON.stringify(res.body)}`);
        const saved = await destOf(h);
        assert(saved.length === 1 && saved[0].destination_hotel === expected,
               `Destinazione ${label}: atteso ${expected}, salvato ${JSON.stringify(saved)}`);
      }
      // Re-import della stessa fattura: la destinazione si aggiorna;
      // un re-import senza destinazione la riporta a NULL (la colonna
      // segue l'ultimo upsert, come le altre colonne della testata).
      const reHash = `hash-inventato-dest-reimport-${hash().slice(0, 16)}`;
      await upsertDest(reHash, "gio");
      assert((await destOf(reHash))[0].destination_hotel === "gio");
      await upsertDest(reHash, "brigantino");
      assert((await destOf(reHash))[0].destination_hotel === "brigantino");
      await upsertDest(reHash, undefined, false);
      assert((await destOf(reHash))[0].destination_hotel === null);

      // --- Righe legacy pre-C6 (row_key NULL) con indice univoco
      // parziale C1 attivo: l'aggancio per posizione deve avvenire
      // PRIMA dell'upsert keyed, riusando gli id fisici. Regressione:
      // conteggio uguale -> 500/23505; conteggio minore -> duplicati
      // current senza chiave.
      const upsertHash = (h: string, rowsIn: unknown[]) => request({
        action: "upsert_invoice", source_hash: h,
        source_filename: "fattura-inventata-c6-legacy.xml",
        supplier: { ragione_sociale: "Fornitore Inventato C6 Srl",
                    partita_iva: "01234567897", codice_fiscale: null },
        invoice: { numero: "C6-LEG", data: "2026-12-01", imponibile: 100, iva: 22, totale: 122 },
        rows: rowsIn,
      });
      const seedLegacyInvoice = async (h: string, legacyCount: number) => {
        const sup = await sql`
          select id from eye_supremo.eye_central_suppliers
          where partita_iva = '01234567897' limit 1`;
        const inv = await sql`
          insert into eye_supremo.eye_central_invoices(
            source_hash, source_filename, supplier_id, invoice_number,
            invoice_date, taxable, vat, total, currency)
          values (${h}, 'legacy-inventata.xml', ${sup[0].id}, 'LEG-1',
                  '2026-11-01', 10, 2.2, 12.2, 'EUR') returning id`;
        const ids: number[] = [];
        for (let i = 0; i < legacyCount; i++) {
          const r = await sql`
            insert into eye_supremo.eye_central_invoice_rows(
              invoice_id, original_description, normalized_description,
              quantity, unit_price, line_total, analysis_status)
            values (${inv[0].id}, ${"RIGA LEGACY INVENTATA " + i},
                    ${"riga legacy inventata " + i}, 1, 5, 5, 'product')
            returning id`;
          ids.push(Number(r[0].id));
        }
        return { invoiceId: Number(inv[0].id), ids };
      };
      const rowsOf = (invoiceId: number) => sql`
        select id, row_key, row_status from eye_supremo.eye_central_invoice_rows
        where invoice_id = ${invoiceId} order by id`;

      // Conteggio uguale (2 legacy, 2 nuove): niente 23505, id riusati.
      const eqHash = `hash-inventato-c6-legacy-eq-${hash().slice(0, 16)}`;
      const eq = await seedLegacyInvoice(eqHash, 2);
      const eqRes = await upsertHash(eqHash, [
        row("RIGA AGGIORNATA INVENTATA", 1, 7), row("SECONDA RIGA INVENTATA", 2, 9),
      ]);
      assert(eqRes.status === 200 && eqRes.body.ok === true, JSON.stringify(eqRes.body));
      assert(eqRes.body.legacy_rows_keyed === 2 && eqRes.body.legacy_rows_unkeyed === 0 &&
             eqRes.body.legacy_rows_superseded === 0, JSON.stringify(eqRes.body));
      let eqRows = await rowsOf(eq.invoiceId);
      assert(eqRows.length === 2, `Legacy uguale: attese 2 righe, ${JSON.stringify(eqRows)}`);
      assert(eqRows.every((r: any, i: number) => Number(r.id) === eq.ids[i] &&
             r.row_key === `${eqHash}:${i}` && r.row_status === "current"),
             `Legacy uguale: id/chiavi: ${JSON.stringify(eqRows)}`);
      // Replay identico: stabile, nessun duplicato né errore.
      const eqReplay = await upsertHash(eqHash, [
        row("RIGA AGGIORNATA INVENTATA", 1, 7), row("SECONDA RIGA INVENTATA", 2, 9),
      ]);
      assert(eqReplay.status === 200, JSON.stringify(eqReplay.body));
      eqRows = await rowsOf(eq.invoiceId);
      assert(eqRows.length === 2 &&
             eqRows.every((r: any) => r.row_status === "current"),
             `Legacy uguale replay: ${JSON.stringify(eqRows)}`);

      // Conteggio minore (3 legacy, 2 nuove): le prime due agganciate,
      // la terza superseded (mai duplicata current senza chiave).
      const ltHash = `hash-inventato-c6-legacy-lt-${hash().slice(0, 16)}`;
      const lt = await seedLegacyInvoice(ltHash, 3);
      const ltRes = await upsertHash(ltHash, [
        row("RIGA AGGIORNATA INVENTATA", 1, 7), row("SECONDA RIGA INVENTATA", 2, 9),
      ]);
      assert(ltRes.status === 200 && ltRes.body.ok === true, JSON.stringify(ltRes.body));
      assert(ltRes.body.legacy_rows_keyed === 2 && ltRes.body.legacy_rows_superseded === 1 &&
             ltRes.body.legacy_rows_unkeyed === 0, JSON.stringify(ltRes.body));
      const ltRows = await rowsOf(lt.invoiceId);
      assert(ltRows.length === 3, `Legacy minore: attese 3 righe, ${JSON.stringify(ltRows)}`);
      const ltCurrent = ltRows.filter((r: any) => r.row_status === "current");
      const ltSuperseded = ltRows.filter((r: any) => r.row_status === "superseded");
      assert(ltCurrent.length === 2 && ltSuperseded.length === 1 &&
             Number(ltSuperseded[0].id) === lt.ids[2] && ltSuperseded[0].row_key === null &&
             ltCurrent.every((r: any) => r.row_key !== null),
             `Legacy minore: ${JSON.stringify(ltRows)}`);

      // Conteggio maggiore (1 legacy, 3 nuove): la legacy è riusata in
      // posizione 0, le altre due sono inserimenti nuovi keyed.
      const gtHash = `hash-inventato-c6-legacy-gt-${hash().slice(0, 16)}`;
      const gt = await seedLegacyInvoice(gtHash, 1);
      const gtRes = await upsertHash(gtHash, [
        row("RIGA AGGIORNATA INVENTATA", 1, 7), row("SECONDA RIGA INVENTATA", 2, 9),
        row("TERZA RIGA INVENTATA", 1, 3),
      ]);
      assert(gtRes.status === 200 && gtRes.body.ok === true, JSON.stringify(gtRes.body));
      assert(gtRes.body.legacy_rows_keyed === 1 && gtRes.body.legacy_rows_superseded === 0 &&
             gtRes.body.legacy_rows_unkeyed === 0, JSON.stringify(gtRes.body));
      const gtRows = await rowsOf(gt.invoiceId);
      assert(gtRows.length === 3 &&
             gtRows.every((r: any) => r.row_status === "current" && r.row_key !== null) &&
             Number(gtRows.find((r: any) => r.row_key === `${gtHash}:0`)?.id) === gt.ids[0],
             `Legacy maggiore: ${JSON.stringify(gtRows)}`);
    } finally {
      try { gateway?.kill("SIGTERM"); } catch { /* già chiuso */ }
      await sql.end();
    }
  },
});
