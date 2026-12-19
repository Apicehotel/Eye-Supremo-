// Classifica completa prodotti piu' comprati (Home online): la nuova RPC
// eye_central_product_top_purchases ordina per `purchases` decrescente
// sull'INTERO catalogo centrale. Il test semina un catalogo inventato con
// piu' di 500 prodotti in cui i veri primi stanno oltre la posizione 500
// in ordine alfabetico (il pool che eye_central_product_page restituisce
// online): la classifica deve comunque trovarli, perche' l'ordinamento
// avviene lato server.
// Soli dati inventati; ignorato senza EYE_IDENTITY_TEST_DB; mai contro
// Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import bcrypt from "npm:bcryptjs@2.4.3";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");

Deno.test({
  name: "prodotti top purchases: classifica completa lato server oltre il pool alfabetico di 500",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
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
        -- Shape del catalogo centrale usata da questa RPC (la chiave e'
        -- canonical_name); la tabella reale di produzione ha anche la
        -- colonna id text (md5 del nome, da eye_refresh_product_catalog),
        -- che questa RPC non usa. Nella suite condivisa la tabella puo'
        -- esistere gia' con queste colonne dai test precedenti.
        create table if not exists eye_supremo.eye_central_product_catalog(
          canonical_name text primary key,
          category text, brand text, purchases bigint not null default 0,
          min_price numeric(14,4), avg_price numeric(14,4), max_price numeric(14,4),
          price_unit text, updated_at timestamptz not null default now());
        alter table eye_supremo.eye_central_product_catalog
          add column if not exists category text,
          add column if not exists brand text,
          add column if not exists purchases numeric,
          add column if not exists min_price numeric,
          add column if not exists avg_price numeric,
          add column if not exists max_price numeric,
          add column if not exists price_unit text`);
      // Prerequisito della migrazione sessioni (20261019212228): qui basta
      // il ramo PIN di eye_credentials_valid, con la stessa firma e la
      // stessa semantica (utente attivo, ruolo developer/supremo, PIN
      // verificato con crypt). La versione completa con token di sessione
      // e' coperta dal test di integrazione identita'.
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

      const migration = await Deno.readTextFile(
        new URL("../migrations/20261218120000_central_product_top_purchases.sql", import.meta.url));
      await sql.unsafe(migration);
      await sql.unsafe(migration); // ripetibile

      // Catalogo inventato: 600 prodotti "AAA ..." con pochi acquisti
      // (riempiono le prime 500 posizioni alfabetiche), poi i veri primi
      // con nomi in fondo all'alfabeto, invisibili a una Top 5 calcolata
      // sul pool alfabetico di eye_central_product_page.
      await sql`delete from eye_supremo.eye_central_product_catalog`;
      const filler = Array.from({ length: 600 }, (_, i) => ({
        canonical_name: `AAA PRODOTTO INVENTATO ${String(i).padStart(3, "0")}`,
        purchases: (i % 7) + 1,
      }));
      for (let i = 0; i < filler.length; i += 100) {
        await sql`insert into eye_supremo.eye_central_product_catalog ${sql(filler.slice(i, i + 100))}`;
      }
      await sql`insert into eye_supremo.eye_central_product_catalog(canonical_name, purchases, min_price, avg_price, max_price, price_unit) values
        ('ZZZ PRODOTTO TOP INVENTATO', 900, 1.5, 2.0, 2.5, '€/pz'),
        ('ZZY SECONDO INVENTATO', 800, 3.0, 3.5, 4.0, '€/pz'),
        ('ZZX TERZO INVENTATO', 700, 5.0, 5.5, 6.0, '€/kg'),
        ('ZZW QUARTO INVENTATO', 600, 7.0, 7.5, 8.0, '€/pz'),
        ('ZZV QUINTO INVENTATO', 500, 9.0, 9.5, 10.0, '€/pz'),
        ('ZZU MAI COMPRATO INVENTATO', 0, null, null, null, null)`;

      const top = (await sql`
        select public.eye_central_product_top_purchases('admin', '654321', 5) as result`)[0].result;
      assert(top.total === 606, `Totale catalogo dichiarato: ${JSON.stringify(top)}`);
      assert(top.ranked === 605, `Prodotti con acquisti dichiarati: ${JSON.stringify(top)}`);
      assert(Array.isArray(top.items) && top.items.length === 5, JSON.stringify(top));
      assert(top.items.map((x: any) => x.nome_canonico).join("|") ===
        "ZZZ PRODOTTO TOP INVENTATO|ZZY SECONDO INVENTATO|ZZX TERZO INVENTATO|ZZW QUARTO INVENTATO|ZZV QUINTO INVENTATO",
        `Classifica completa oltre il pool alfabetico: ${JSON.stringify(top.items)}`);
      assert(top.items.map((x: any) => Number(x.purchases)).join(",") === "900,800,700,600,500");
      assert(top.items[0].price_unit === "€/pz" && Number(top.items[0].avg_price) === 2,
        `Prezzi esposti: ${JSON.stringify(top.items[0])}`);

      // Limite dichiarato e clampato (max 100), default 5.
      const limited = (await sql`
        select public.eye_central_product_top_purchases('admin', '654321', 2) as result`)[0].result;
      assert(limited.items.length === 2, JSON.stringify(limited));
      const clamped = (await sql`
        select public.eye_central_product_top_purchases('admin', '654321', 1000) as result`)[0].result;
      assert(clamped.items.length === 100, `Clamp limite a 100: ${clamped.items.length}`);

      // Credenziali non valide: eccezione dichiarata, nessun dato.
      let raised = false;
      try {
        await sql`select public.eye_central_product_top_purchases('admin', '000000', 5) as result`;
      } catch { raised = true; }
      assert(raised, "Credenziali non valide devono sollevare eccezione");

      // Grant: niente EXECUTE ereditato da PUBLIC, execute ad anon/authenticated.
      const grants = (await sql`
        select has_function_privilege('anon', 'public.eye_central_product_top_purchases(text,text,integer)', 'EXECUTE') as anon_ok,
               has_function_privilege('public', 'public.eye_central_product_top_purchases(text,text,integer)', 'EXECUTE') as public_ok`)[0];
      assert(grants.anon_ok === true && grants.public_ok === false, JSON.stringify(grants));
    } finally {
      await sql`select pg_advisory_unlock(153001)`;
      await sql.end();
    }
  },
});
