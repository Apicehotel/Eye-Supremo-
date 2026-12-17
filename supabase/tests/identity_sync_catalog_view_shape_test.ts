// C7 fix: la migrazione deve applicarsi anche quando la vista di ricerca
// esiste già nella forma produzione pre-C7 (17 colonne, SENZA `row_id`):
// CREATE OR REPLACE VIEW fallisce lì con 42P16, quindi la vista — oggetto
// derivato, nessun dato proprio — viene ricreata con DROP + CREATE e la
// wrapper public dipendente viene ricreata identica.
// Soli dati inventati; ignorato senza EYE_IDENTITY_TEST_DB; mai contro
// Supabase produzione.
import postgres from "npm:postgres@3.4.7";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const USER = "admin-c7view";
const PIN = "654321";
const HASH = "hash-inventato-c7view";
// Colonne della vista pre-C7 in produzione (definizione salvata pre-G1)
// e della wrapper public: stesse 17, stesso ordine.
const LEGACY_COLUMNS = [
  "id", "source_hash", "source_filename", "invoice_number", "invoice_date",
  "taxable", "vat", "total", "currency", "destination_hotel",
  "supplier_name", "original_description", "normalized_description",
  "quantity", "unit_price", "line_total", "analysis_status",
];

Deno.test({
  name: "identity-sync C7 fix: vista pre-C7 senza row_id, wrapper dipendente, ripetibilità",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
    try {
      await sql.unsafe(`
        create schema if not exists extensions;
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
        create table if not exists eye_supremo.eye_central_product_catalog(
          canonical_name text);
        alter table eye_supremo.eye_central_product_catalog
          add column if not exists category text,
          add column if not exists brand text,
          add column if not exists purchases numeric,
          add column if not exists min_price numeric,
          add column if not exists avg_price numeric,
          add column if not exists max_price numeric;
        create table if not exists eye_supremo.eye_central_products(
          id bigint generated always as identity primary key,
          canonical_name text);
      `);
      const sessions = await Deno.readTextFile(
        new URL("../migrations/20261019212228_central_identity_sessions.sql", import.meta.url));
      await sql.unsafe(sessions);
      const c1 = await Deno.readTextFile(
        new URL("../migrations/20261215170000_central_identity_sync_c1.sql", import.meta.url));
      await sql.unsafe(c1);
      const c2 = await Deno.readTextFile(
        new URL("../migrations/20261215220000_central_identity_sync_c2.sql", import.meta.url));
      await sql.unsafe(c2);

      // Seed inventati (ri-eseguibile: pulisci solo i seed di questo test).
      await sql`
        delete from eye_supremo.eye_central_invoice_rows
        where row_key like ${HASH + ":%"}`;
      await sql`
        delete from eye_supremo.eye_central_invoices
        where source_hash = ${HASH}`;
      await sql`
        insert into eye_supremo.eye_central_users(username, display_name, pin_hash, role)
        values(${USER}, 'Admin C7 view', extensions.crypt(${PIN}, extensions.gen_salt('bf')), 'developer')
        on conflict(username) do update
          set pin_hash=excluded.pin_hash, role='developer', active=true`;
      const supplier = await sql`
        insert into eye_supremo.eye_central_suppliers(ragione_sociale, partita_iva)
        values('Fornitore inventato C7 view', '01234567891')
        on conflict(partita_iva) do update set ragione_sociale=excluded.ragione_sociale
        returning id`;
      const invoice = await sql`
        insert into eye_supremo.eye_central_invoices(
          source_hash, source_filename, supplier_id, invoice_number,
          invoice_date, total)
        values(${HASH}, 'inventata-c7view.xml', ${supplier[0].id},
               'C7V-1', '2026-12-02', 60) returning id`;
      const invoiceId = invoice[0].id;
      const rowIds: number[] = [];
      for (const [idx, status] of [[0, "current"], [1, "current"], [2, "superseded"]] as const) {
        const inserted = await sql`
          insert into eye_supremo.eye_central_invoice_rows(
            invoice_id, original_description, normalized_description,
            quantity, line_total, analysis_status, row_status, row_key)
          values(${invoiceId}, 'Riga inventata C7 view', 'riga inventata c7 view',
                 1, 10, 'product', ${status}, ${HASH + ":" + idx})
          returning id`;
        rowIds.push(Number(inserted[0].id));
      }

      // Forma produzione pre-C7: vista a 17 colonne senza row_id e senza
      // filtro row_status (definizione salvata pre-G1), più la wrapper
      // public che la richiama colonna per colonna (dipendente).
      await sql.unsafe(`
        drop view if exists public.eye_central_invoice_search;
        drop view if exists eye_supremo.eye_central_invoice_search;
        create view eye_supremo.eye_central_invoice_search as
        select i.id, i.source_hash, i.source_filename, i.invoice_number,
               i.invoice_date, i.taxable, i.vat, i.total, i.currency,
               i.destination_hotel, s.ragione_sociale as supplier_name,
               r.original_description, r.normalized_description,
               r.quantity, r.unit_price, r.line_total, r.analysis_status
        from eye_supremo.eye_central_invoices i
        join eye_supremo.eye_central_suppliers s on s.id = i.supplier_id
        join eye_supremo.eye_central_invoice_rows r on r.invoice_id = i.id;
        create view public.eye_central_invoice_search as
        select id, source_hash, source_filename, invoice_number, invoice_date,
               taxable, vat, total, currency, destination_hotel, supplier_name,
               original_description, normalized_description, quantity,
               unit_price, line_total, analysis_status
        from eye_supremo.eye_central_invoice_search;
      `);
      const legacyCols = await sql`
        select column_name from information_schema.columns
        where table_schema = 'eye_supremo'
          and table_name = 'eye_central_invoice_search'
        order by ordinal_position`;
      assert(
        JSON.stringify(legacyCols.map((c: any) => c.column_name)) ===
          JSON.stringify(LEGACY_COLUMNS),
        "seed: la vista pre-C7 deve avere le 17 colonne produzione senza row_id: " +
          JSON.stringify(legacyCols));
      const before = await sql`
        select count(*)::int as n from eye_supremo.eye_central_invoice_search
        where source_hash = ${HASH}`;
      assert(before[0].n === 3, "seed: vista pre-C7 senza filtro current vede 3 righe");

      // La migrazione C7 deve applicarsi su questa forma (prima: 42P16).
      const c7 = await Deno.readTextFile(
        new URL("../migrations/20261217120000_central_identity_sync_c7.sql", import.meta.url));
      await sql.unsafe(c7);

      const checkShape = async (label: string) => {
        const cols = await sql`
          select column_name from information_schema.columns
          where table_schema = 'eye_supremo'
            and table_name = 'eye_central_invoice_search'
          order by ordinal_position`;
        const names = cols.map((c: any) => c.column_name);
        assert(names.includes("row_id"), label + ": la vista C7 deve esporre row_id");
        assert(names.length === 21, label + ": la vista C7 ha 21 colonne, viste " + names.length);
        const viewRows = await sql`
          select row_id from eye_supremo.eye_central_invoice_search
          where source_hash = ${HASH} order by row_id`;
        assert(viewRows.length === 2,
          label + ": filtro current, attese 2 righe, viste " + viewRows.length);
        assert(Number(viewRows[0].row_id) === rowIds[0] &&
               Number(viewRows[1].row_id) === rowIds[1],
          label + ": row_id coerenti con le righe current seminate");
        const wrapperCols = await sql`
          select column_name from information_schema.columns
          where table_schema = 'public'
            and table_name = 'eye_central_invoice_search'
          order by ordinal_position`;
        assert(
          JSON.stringify(wrapperCols.map((c: any) => c.column_name)) ===
            JSON.stringify(LEGACY_COLUMNS),
          label + ": la wrapper public deve restare identica (17 colonne): " +
            JSON.stringify(wrapperCols));
        const wrapperRows = await sql`
          select count(*)::int as n from public.eye_central_invoice_search
          where source_hash = ${HASH}`;
        assert(wrapperRows[0].n === 2,
          label + ": la wrapper vede le sole righe current tramite la vista nuova");
        const baseRows = await sql`
          select count(*)::int as n from eye_supremo.eye_central_invoice_rows
          where row_key like ${HASH + ":%"}`;
        assert(baseRows[0].n === 3, label + ": i dati di base restano 3 righe (superseded conservata)");
      };
      await checkShape("dopo C7");

      // Ripetibile: seconda applicazione sulla vista già in forma C7.
      await sql.unsafe(c7);
      await checkShape("dopo seconda C7");
    } finally {
      await sql`select pg_advisory_unlock(153001)`;
      await sql.end();
    }
  },
});
