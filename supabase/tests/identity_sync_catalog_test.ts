// C7: catalogo online per UUID — refresh derivato da registro identità e
// righe `current`, RPC page/detail/coverage/compare con esclusi
// dichiarati, superfici di consultazione che filtrano le `superseded`.
// Soli dati inventati; ignorato senza EYE_IDENTITY_TEST_DB; mai contro
// Supabase produzione.
import postgres from "npm:postgres@3.4.7";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const A = "11111111-1111-4111-8111-111111111111";
const B = "22222222-2222-4222-8222-222222222222";
const C = "33333333-3333-4333-8333-333333333333";
const USER = "admin-c7";
const PIN = "654321";

Deno.test({
  name: "identity-sync C7: catalogo UUID, esclusi dichiarati, superseded fuori dalle consultazioni",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
    let gateway: Deno.ChildProcess | undefined;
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
        -- Stessa shape attesa dal test di integrazione (prima colonna
        -- canonical_name: insert posizionali legacy); le colonne che il
        -- confronto C7 usa vengono aggiunte in modo ripetibile.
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
      const c7 = await Deno.readTextFile(
        new URL("../migrations/20261217120000_central_identity_sync_c7.sql", import.meta.url));
      await sql.unsafe(c7);
      await sql.unsafe(c7); // Ripetibile.

      // DB condiviso con gli altri test della suite e rieseguibile:
      // rimuovi solo i seed inventati di questo test prima di ricrearli.
      await sql`
        delete from eye_supremo.eye_central_invoice_rows
        where row_key like 'hash-inventato-c7:%'`;
      await sql`
        delete from eye_supremo.eye_central_invoices
        where source_hash = 'hash-inventato-c7'`;
      await sql`
        delete from eye_supremo.eye_identity_product_catalog
        where product_uuid in (${A}, ${B}, ${C})`;
      await sql`
        delete from eye_supremo.eye_identity_products
        where product_uuid in (${A}, ${B}, ${C})`;
      await sql`
        delete from eye_supremo.eye_central_product_catalog
        where canonical_name in ('Prodotto inventato A', 'Solo V1 inventato')`;
      await sql`
        insert into eye_supremo.eye_central_users(username, display_name, pin_hash, role)
        values(${USER}, 'Admin C7', extensions.crypt(${PIN}, extensions.gen_salt('bf')), 'developer')
        on conflict(username) do update
          set pin_hash=excluded.pin_hash, role='developer', active=true`;
      const supplier = await sql`
        insert into eye_supremo.eye_central_suppliers(ragione_sociale, partita_iva)
        values('Fornitore inventato C7', '01234567890') returning id`;
      const invoice = await sql`
        insert into eye_supremo.eye_central_invoices(
          source_hash, source_filename, supplier_id, invoice_number,
          invoice_date, total)
        values('hash-inventato-c7', 'inventata-c7.xml', ${supplier[0].id},
               'C7-1', '2026-12-01', 360) returning id`;
      const invoiceId = invoice[0].id;
      // Coverage prima dei seed riga: il DB è condiviso con gli altri
      // test, quindi le asserzioni sulla coverage sono sui delta.
      const coverageBefore = await sql`
        select public.eye_identity_coverage(${USER}, ${PIN}) as r`;
      const cov0 = coverageBefore[0].r;
      // Omonimi distinti: stesso nome canonico, UUID diversi (A e B);
      // C provvisorio, mai in catalogo v2.
      await sql`
        insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status, identity_state)
        values
          (${A}, 'Prodotto inventato A', 'prodotto inventato a', 'active', 'confirmed'),
          (${B}, 'Prodotto inventato A', 'prodotto inventato a', 'active', 'confirmed'),
          (${C}, 'Prodotto inventato C', 'prodotto inventato c', 'active', 'provisional')
        on conflict(product_uuid) do nothing`;
      const row = async (uuid: string | null, reliable: boolean,
                         status: string, total: number, key: string) => {
        await sql`
          insert into eye_supremo.eye_central_invoice_rows(
            invoice_id, original_description, normalized_description,
            quantity, line_total, analysis_status, product_uuid,
            identity_reliable, row_status, row_key)
          values(${invoiceId}, 'Riga inventata C7', 'riga inventata c7',
                 1, ${total}, 'product', ${uuid}, ${reliable}, ${status}, ${key})`;
      };
      await row(A, true, "current", 50, "hash-inventato-c7:0");
      await row(A, true, "current", 70, "hash-inventato-c7:1");
      await row(A, false, "current", 30, "hash-inventato-c7:2");
      await row(A, true, "superseded", 999, "hash-inventato-c7:3");
      await row(B, true, "current", 40, "hash-inventato-c7:4");
      await row(null, false, "current", 20, "hash-inventato-c7:5");
      await row(C, true, "current", 60, "hash-inventato-c7:6");
      await sql`
        insert into eye_supremo.eye_central_product_catalog(
          canonical_name, category, brand, purchases)
        values('Prodotto inventato A', 'Inventata', null, 3),
              ('Solo V1 inventato', 'Inventata', null, 1)
        on conflict do nothing`;

      // Refresh diretto (funzione) e via gateway (azione identità).
      const refreshed = await sql`
        select eye_supremo.eye_identity_refresh_catalog() as result`;
      assert(refreshed[0].result.products >= 2, JSON.stringify(refreshed[0].result));

      const catalog = await sql`
        select product_uuid, reliable_rows, excluded_rows, reliable_spend
        from eye_supremo.eye_identity_product_catalog
        where product_uuid in (${A}, ${B}) order by product_uuid`;
      assert(catalog.length === 2, JSON.stringify(catalog));
      const catA = catalog.find((r: any) => r.product_uuid === A)!;
      const catB = catalog.find((r: any) => r.product_uuid === B)!;
      assert(Number(catA.reliable_rows) === 2 && Number(catA.excluded_rows) === 1 &&
             Number(catA.reliable_spend) === 120, JSON.stringify(catA));
      assert(Number(catB.reliable_rows) === 1 && Number(catB.excluded_rows) === 0);

      // Page: omonimi distinti, totale reale, paginazione coerente
      // (query sul nome inventato: totale scoped, DB condiviso).
      const page1 = await sql`
        select public.eye_identity_product_page(${USER}, ${PIN}, 'Prodotto inventato A', 1, 0) as r`;
      assert(page1[0].r.total === 2 && page1[0].r.items.length === 1 &&
             page1[0].r.has_more === true, JSON.stringify(page1[0].r));
      const page2 = await sql`
        select public.eye_identity_product_page(${USER}, ${PIN}, 'Prodotto inventato A', 1, 1) as r`;
      assert(page2[0].r.items.length === 1 && page2[0].r.has_more === false);
      assert(page1[0].r.items[0].product_uuid !== page2[0].r.items[0].product_uuid);
      assert(page1[0].r.items[0].canonical_name === "Prodotto inventato A" &&
             page2[0].r.items[0].canonical_name === "Prodotto inventato A");

      // Dettaglio A: history solo current affidabili (superseded fuori),
      // esclusa dichiarata con motivo.
      const detail = await sql`
        select public.eye_identity_product_detail(${USER}, ${PIN}, ${A}) as r`;
      assert(detail[0].r.history_total === 2, JSON.stringify(detail[0].r));
      assert(detail[0].r.excluded_total === 1 &&
             detail[0].r.excluded_rows[0].exclusion_reason === "identity_not_reliable",
             JSON.stringify(detail[0].r.excluded_rows));

      // Coverage: delta esatti sui seed di questo test, somme coerenti,
      // superseded a parte.
      const coverage = await sql`
        select public.eye_identity_coverage(${USER}, ${PIN}) as r`;
      const cov = coverage[0].r;
      assert(cov.current_rows - cov0.current_rows === 6 &&
             cov.superseded_rows - cov0.superseded_rows === 1 &&
             cov.reliable_rows - cov0.reliable_rows === 3 &&
             cov.excluded_rows - cov0.excluded_rows === 3 &&
             cov.excluded_missing_identity - cov0.excluded_missing_identity === 1 &&
             cov.excluded_identity_not_reliable - cov0.excluded_identity_not_reliable === 1 &&
             cov.excluded_product_not_active_or_confirmed -
               cov0.excluded_product_not_active_or_confirmed === 1,
             JSON.stringify({ cov, cov0 }));
      assert(Number(cov.reliable_spend) - Number(cov0.reliable_spend) === 160,
             JSON.stringify({ cov, cov0 }));

      // Confronto shadow v1/v2 scoped per query: divergenze spiegate.
      const compare = await sql`
        select public.eye_identity_catalog_compare(${USER}, ${PIN}, 'Prodotto inventato A') as r`;
      const cmp = compare[0].r;
      assert(cmp.v1.total === 1 && cmp.v2.total === 2, JSON.stringify(cmp));
      assert(cmp.homonyms.length === 1 &&
             cmp.homonyms[0].canonical_name === "Prodotto inventato A" &&
             Number(cmp.homonyms[0].uuid_count) === 2, JSON.stringify(cmp.homonyms));
      assert(cmp.divergences.includes("homonyms_split_in_v2"),
             JSON.stringify(cmp.divergences));
      const compareV1Only = await sql`
        select public.eye_identity_catalog_compare(${USER}, ${PIN}, 'Solo V1 inventato') as r`;
      assert(compareV1Only[0].r.v1.total === 1 && compareV1Only[0].r.v2.total === 0 &&
             compareV1Only[0].r.names_only_in_v1.includes("Solo V1 inventato") &&
             compareV1Only[0].r.divergences.includes(
               "names_without_reliable_identity_in_v2"),
             JSON.stringify(compareV1Only[0].r));

      // Superfici di consultazione: vista ricerca e dettaglio fattura
      // non mostrano la riga superseded (999).
      const searchRows = await sql`
        select line_total from eye_supremo.eye_central_invoice_search
        where id = ${invoiceId}`;
      assert(searchRows.length === 6 &&
             !searchRows.some((r: any) => Number(r.line_total) === 999),
             JSON.stringify(searchRows));
      const invoiceDetail = await sql`
        select public.eye_central_invoice_detail(${USER}, ${PIN}, 'hash-inventato-c7') as r`;
      assert(invoiceDetail[0].r.rows.length === 6 &&
             !invoiceDetail[0].r.rows.some((r: any) => Number(r.line_total) === 999),
             JSON.stringify(invoiceDetail[0].r.rows?.length));

      // Credenziali errate: fail-closed.
      let rejected = false;
      try {
        await sql`select public.eye_identity_coverage(${USER}, '000000') as r`;
      } catch { rejected = true; }
      assert(rejected, "coverage con PIN errato deve fallire");

      // Gateway: refresh come azione identità dietro flag server.
      gateway = new Deno.Command(Deno.execPath(), {
        args: ["run", "-A", "--node-modules-dir=auto",
               new URL("../functions/eye-central-gateway/index.ts", import.meta.url).pathname],
        env: { SUPABASE_DB_URL: databaseUrl!, PORT: "18877",
               EYE_IDENTITY_SYNC_ENABLED: "true" },
        stdout: "null", stderr: "null",
      }).spawn();
      let refreshBody: any = null;
      for (let attempt = 0; attempt < 50 && !refreshBody; attempt++) {
        try {
          const res = await fetch("http://127.0.0.1:18877/", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ action: "identity_catalog_refresh",
                                   username: USER, pin: PIN }),
          });
          refreshBody = await res.json();
          if (!refreshBody?.ok) { refreshBody = null; await new Promise(r => setTimeout(r, 200)); }
        } catch { await new Promise(r => setTimeout(r, 200)); }
      }
      assert(refreshBody?.ok === true && refreshBody.products >= 2,
             JSON.stringify(refreshBody));
    } finally {
      gateway?.kill();
      await sql.end();
    }
  },
});
