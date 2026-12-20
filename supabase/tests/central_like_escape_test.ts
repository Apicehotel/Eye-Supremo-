// Audit giro 3 (2026-12-20): wildcard LIKE neutralizzate nelle RPC di
// ricerca centrale (migrazione 20261220120000). `%` e `_` nel testo
// cercato sono LETTERALI: «100%» non deve prendere «1000», «A_B» non
// deve prendere «AXB» ne' perdere la riga vera, «%» da solo non deve
// restituire tutto il catalogo. Soli dati inventati; ignorato senza
// EYE_IDENTITY_TEST_DB; mai contro Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import bcrypt from "npm:bcryptjs@2.4.3";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");

Deno.test({
  name: "centrale like escape: product_page e supplier_page trattano % e _ come letterali",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153020)`;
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
        create table if not exists eye_supremo.eye_central_product_catalog(
          id text, canonical_name text primary key,
          category text, brand text, purchases bigint not null default 0,
          min_price numeric(14,4), avg_price numeric(14,4), max_price numeric(14,4),
          price_unit text, updated_at timestamptz not null default now());
        alter table eye_supremo.eye_central_product_catalog
          add column if not exists id text;
        create table if not exists eye_supremo.eye_central_suppliers(
          id bigint generated always as identity primary key,
          ragione_sociale text not null, partita_iva text unique, codice_fiscale text);
        create table if not exists eye_supremo.eye_central_invoices(
          id bigint generated always as identity primary key,
          source_hash text unique, source_filename text, supplier_id bigint,
          invoice_number text, invoice_date date, taxable numeric, vat numeric,
          total numeric, currency text, destination_hotel text,
          extracted_text text, updated_at timestamptz not null default now());`);
      await sql.unsafe(`
        create or replace function eye_supremo.eye_credentials_valid(p_username text, p_credential text)
        returns boolean language plpgsql stable security invoker set search_path='' as $$
        begin
          if p_credential !~ '^[0-9]{6,12}$' then return false; end if;
          return exists(select 1 from eye_supremo.eye_central_users u
            where u.username=p_username and u.active and u.role in ('developer','supremo')
              and u.pin_hash=extensions.crypt(p_credential,u.pin_hash));
        end; $$;
        revoke all on function eye_supremo.eye_credentials_valid(text,text) from public, anon, authenticated`);
      await sql`insert into eye_supremo.eye_central_users(username,pin_hash,role)
        values('admin',${await bcrypt.hash("654321", 10)},'developer')
        on conflict(username) do update set pin_hash=excluded.pin_hash, role='developer', active=true`;

      const entryType = await Deno.readTextFile(
        new URL("../migrations/20261219120000_central_entry_type.sql", import.meta.url));
      await sql.unsafe(entryType);
      const migration = await Deno.readTextFile(
        new URL("../migrations/20261220120000_central_like_escape.sql", import.meta.url));
      await sql.unsafe(migration);
      await sql.unsafe(migration); // ripetibile

      await sql`delete from eye_supremo.eye_central_product_catalog`;
      await sql`insert into eye_supremo.eye_central_product_catalog(id, canonical_name, purchases) values
        ('a','POMODORO 100% INVENTATO', 10),
        ('b','POMODORO 1000 INVENTATO', 20),
        ('c','PASSATA A_B INVENTATA', 30),
        ('d','PASSATA AXB INVENTATA', 40),
        ('e','POMODORO SEMPLICE INVENTATO', 50)`;
      const total = async (q: string) =>
        (await sql`select public.eye_central_product_page('admin','654321',${q},200) as r`)[0].r.total;
      assert(await total("") === 5, "catalogo completo senza query");
      assert(await total("100%") === 1, `100% letterale: ${await total("100%")}`);
      assert(await total("A_B") === 1, `A_B letterale: ${await total("A_B")}`);
      assert(await total("%") === 1, `% letterale: ${await total("%")}`);
      assert(await total("POMODORO") === 3, "ricerca normale invariata");

      await sql`delete from eye_supremo.eye_central_suppliers`;
      await sql`insert into eye_supremo.eye_central_suppliers(ragione_sociale, partita_iva) values
        ('Sconto % Forniture', '01111111111'),
        ('Sconto X Forniture', '02222222222'),
        ('Codice A_B S.r.l.', '03333333333'),
        ('Codice AXB S.r.l.', '04444444444')
        on conflict (partita_iva) do nothing`;
      const sTotal = async (q: string) =>
        (await sql`select public.eye_central_supplier_page('admin','654321',${q},200) as r`)[0].r.total;
      assert(await sTotal("") === 4, "fornitori completi senza query");
      assert(await sTotal("%") === 1, `% fornitori letterale: ${await sTotal("%")}`);
      assert(await sTotal("A_B") === 1, `A_B fornitori letterale: ${await sTotal("A_B")}`);
    } finally {
      await sql`select pg_advisory_unlock(153020)`;
      await sql.end();
    }
  },
});
