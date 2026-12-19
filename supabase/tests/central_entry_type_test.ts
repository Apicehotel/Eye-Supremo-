// Contratto centrale «tipo voce» (variante (a), 2026-12-19): la
// classificazione deterministica pattern v3 viene calcolata SUL CENTRALE
// come vista dichiarata (`basis = 'central_calculated'`), indipendente
// dai gate G2-G5. Questo test prova su PostgreSQL pulito:
// 1) PARITA' SQL <-> Python: la tabella PARITY (nomi inventati, esiti
//    generati dal classificatore locale `product_entry_classifier.py`,
//    pattern entry-type-patterns-v3) deve combaciare esattamente con
//    `eye_supremo.eye_central_entry_type` per classe, regola e pattern.
// 2) La Top acquisti esclude i non-prodotti (una voce fiscale con piu'
//    acquisti di tutti NON e' piu' al n. 1) e dichiara gli esclusi.
// 3) Il catalogo centrale esclude i non-prodotti e dichiara gli esclusi;
//    la RPC singola etichetta senza filtrare.
// Soli dati inventati; ignorato senza EYE_IDENTITY_TEST_DB; mai contro
// Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import bcrypt from "npm:bcryptjs@2.4.3";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");

const PARITY: {name: string; entry_type: string; rule_id: string; matched_pattern: string | null}[] = [
  {
    "name": "",
    "entry_type": "dubbio",
    "rule_id": "uncertain_empty_or_code_only",
    "matched_pattern": null
  },
  {
    "name": "12345",
    "entry_type": "dubbio",
    "rule_id": "uncertain_empty_or_code_only",
    "matched_pattern": null
  },
  {
    "name": "Addebiti vari",
    "entry_type": "dubbio",
    "rule_id": "uncertain_generic_exact",
    "matched_pattern": "addebiti vari"
  },
  {
    "name": "Servizi generici",
    "entry_type": "dubbio",
    "rule_id": "uncertain_generic_exact",
    "matched_pattern": "servizi generici"
  },
  {
    "name": "Altri addebiti e accrediti",
    "entry_type": "dubbio",
    "rule_id": "uncertain_generic_exact",
    "matched_pattern": "altri addebiti e accrediti"
  },
  {
    "name": "Servizio di piatti in ceramica 24 pezzi",
    "entry_type": "prodotto",
    "rule_id": "product_physical_tableware_set",
    "matched_pattern": "servizio di piatti"
  },
  {
    "name": "Servizio da tavola completo",
    "entry_type": "prodotto",
    "rule_id": "product_physical_tableware_set",
    "matched_pattern": "servizio da tavola"
  },
  {
    "name": "Documento integrativo art. 17 inventato",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_document",
    "matched_pattern": "documento integrativo"
  },
  {
    "name": "Autofattura inventata 12",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_document",
    "matched_pattern": "autofattura"
  },
  {
    "name": "Reverse charge inventato",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_document",
    "matched_pattern": "reverse charge"
  },
  {
    "name": "Imposta di bollo",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_charge",
    "matched_pattern": "imposta di bollo"
  },
  {
    "name": "Bollo su fattura",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_charge",
    "matched_pattern": "bollo su fattura"
  },
  {
    "name": "Marca da bollo inventata",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_charge",
    "matched_pattern": "marca da bollo"
  },
  {
    "name": "Imposte inventate varie",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_generic",
    "matched_pattern": "imposte"
  },
  {
    "name": "Imposta",
    "entry_type": "fiscale",
    "rule_id": "fiscal_tax_generic",
    "matched_pattern": "imposta"
  },
  {
    "name": "Spese incasso bancario",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_collection_and_bank_fees",
    "matched_pattern": "spese incasso"
  },
  {
    "name": "Commissioni POS inventate",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_collection_and_bank_fees",
    "matched_pattern": "commissioni pos"
  },
  {
    "name": "Interessi di mora inventati",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_late_payment",
    "matched_pattern": "interessi di mora"
  },
  {
    "name": "Pedaggio autostradale inventato",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_toll",
    "matched_pattern": "pedaggio autostradale"
  },
  {
    "name": "Sconto 5%",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment_head",
    "matched_pattern": "sconto"
  },
  {
    "name": "Sconto in fattura",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "sconto in fattura"
  },
  {
    "name": "Sconti commerciali inventati",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "sconti commerciali"
  },
  {
    "name": "Abbuono",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment_head",
    "matched_pattern": "abbuono"
  },
  {
    "name": "Abbuono commerciale inventato",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "abbuono commerciale"
  },
  {
    "name": "Storno fattura inventata",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "storno fattura"
  },
  {
    "name": "Storno addebito canone",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "storno addebito"
  },
  {
    "name": "Arrotondamento passivo",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "arrotondamento passivo"
  },
  {
    "name": "Arrotondamento attivo inventato",
    "entry_type": "spesa_accessoria",
    "rule_id": "ancillary_price_adjustment",
    "matched_pattern": "arrotondamento attivo"
  },
  {
    "name": "Pomodori pelati scontati 400 g",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Buono sconto regalo inventato",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Detersivo liquido scontato 1 L",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Oneri perequazione inventati",
    "entry_type": "utenza",
    "rule_id": "utility_equalization_and_system_charges",
    "matched_pattern": "oneri perequazione"
  },
  {
    "name": "Materia gas naturale inventata",
    "entry_type": "utenza",
    "rule_id": "utility_energy_and_gas_supply",
    "matched_pattern": "materia gas"
  },
  {
    "name": "Energia attiva F1 inventata",
    "entry_type": "utenza",
    "rule_id": "utility_energy_band",
    "matched_pattern": "f1"
  },
  {
    "name": "Energia elettrica fascia F2 inventata",
    "entry_type": "utenza",
    "rule_id": "utility_energy_band",
    "matched_pattern": "f2"
  },
  {
    "name": "Componente CCR approvvigionamento gas",
    "entry_type": "utenza",
    "rule_id": "utility_gas_component_code",
    "matched_pattern": "ccr"
  },
  {
    "name": "UI1 componente tariffa inventata",
    "entry_type": "utenza",
    "rule_id": "utility_ui_component",
    "matched_pattern": "ui1"
  },
  {
    "name": "UI3 quota inventata",
    "entry_type": "utenza",
    "rule_id": "utility_ui_component",
    "matched_pattern": "ui3"
  },
  {
    "name": "Tariffa depurazione inventata",
    "entry_type": "utenza",
    "rule_id": "utility_water_network",
    "matched_pattern": "tariffa depurazione"
  },
  {
    "name": "Quota fissa acquedotto inventato",
    "entry_type": "utenza",
    "rule_id": "utility_fixed_and_meter_charges",
    "matched_pattern": "quota fissa"
  },
  {
    "name": "Depurazione acque inventata",
    "entry_type": "utenza",
    "rule_id": "utility_network_head",
    "matched_pattern": "depurazione"
  },
  {
    "name": "Benzina super inventata",
    "entry_type": "utenza",
    "rule_id": "utility_fuel_head",
    "matched_pattern": "benzina"
  },
  {
    "name": "Gasolio inventato",
    "entry_type": "utenza",
    "rule_id": "utility_fuel_head",
    "matched_pattern": "gasolio"
  },
  {
    "name": "Gas naturale fornitura inventata",
    "entry_type": "utenza",
    "rule_id": "utility_natural_gas_supply",
    "matched_pattern": "gas naturale"
  },
  {
    "name": "Additivo per benzina inventato",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Tanica benzina vuota inventata",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Canone di noleggio inventato",
    "entry_type": "servizio",
    "rule_id": "service_rental_and_subscription",
    "matched_pattern": "canone di noleggio"
  },
  {
    "name": "Spese di trasporto merci inventate",
    "entry_type": "servizio",
    "rule_id": "service_delivery_and_transport",
    "matched_pattern": "spese di trasporto"
  },
  {
    "name": "Costo consegna inventato",
    "entry_type": "servizio",
    "rule_id": "service_delivery_and_transport",
    "matched_pattern": "costo consegna"
  },
  {
    "name": "Servizio di pulizia inventato",
    "entry_type": "servizio",
    "rule_id": "service_named_work",
    "matched_pattern": "servizio di pulizia"
  },
  {
    "name": "Manutenzione ordinaria inventata",
    "entry_type": "servizio",
    "rule_id": "service_named_work",
    "matched_pattern": "manutenzione ordinaria"
  },
  {
    "name": "Pasti HB hotel inventati",
    "entry_type": "servizio",
    "rule_id": "service_hotel_meals",
    "matched_pattern": "pasti"
  },
  {
    "name": "Autobus GT inventato",
    "entry_type": "servizio",
    "rule_id": "service_head",
    "matched_pattern": "autobus"
  },
  {
    "name": "Canone",
    "entry_type": "servizio",
    "rule_id": "service_head",
    "matched_pattern": "canone"
  },
  {
    "name": "Noleggio inventato",
    "entry_type": "servizio",
    "rule_id": "service_head",
    "matched_pattern": "noleggio"
  },
  {
    "name": "Pomodoro a grappolo inventato",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Nutella inventata 3 kg",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Acqua minerale inventata 50 cl",
    "entry_type": "prodotto",
    "rule_id": "product_no_non_product_pattern",
    "matched_pattern": null
  },
  {
    "name": "Servizio generico",
    "entry_type": "dubbio",
    "rule_id": "uncertain_generic_exact",
    "matched_pattern": "servizio generico"
  }
];

Deno.test({
  name: "centrale tipo voce: parita SQL/Python v3 e superfici prodotto filtrate con esclusi dichiarati",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153019)`;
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
        -- Nella suite condivisa la tabella puo' gia' esistere creata dai
        -- test precedenti (catalogo C7 / top purchases) SENZA la colonna
        -- id: la shape reale di produzione ce l'ha (eye_refresh_product_
        -- catalog la inserisce come md5(canonical_name) e la RPC product
        -- page la seleziona), quindi va aggiunta in modo ripetibile.
        alter table eye_supremo.eye_central_product_catalog
          add column if not exists id text;`);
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
        new URL("../migrations/20261219120000_central_entry_type.sql", import.meta.url));
      await sql.unsafe(migration);
      await sql.unsafe(migration); // ripetibile

      // 1) Parita' SQL <-> Python su tutto il campione.
      for (const row of PARITY) {
        const got = (await sql`
          select eye_supremo.eye_central_entry_type(${row.name}) as result`)[0].result;
        assert(got.entry_type === row.entry_type,
          `Classe ${JSON.stringify(row.name)}: atteso ${row.entry_type}, ottenuto ${got.entry_type} (${got.rule_id})`);
        assert(got.rule_id === row.rule_id,
          `Regola ${JSON.stringify(row.name)}: attesa ${row.rule_id}, ottenuta ${got.rule_id}`);
        assert((got.matched_pattern ?? null) === row.matched_pattern,
          `Pattern ${JSON.stringify(row.name)}: atteso ${row.matched_pattern}, ottenuto ${got.matched_pattern}`);
        assert(got.pattern_version === "entry-type-patterns-v3" && got.basis === "central_calculated",
          `Versione/basis dichiarate: ${JSON.stringify(got)}`);
      }

      // 2)+3) Superfici: la voce fiscale ha piu' acquisti di tutti.
      await sql`delete from eye_supremo.eye_central_product_catalog`;
      await sql`insert into eye_supremo.eye_central_product_catalog(id, canonical_name, purchases, min_price, avg_price, max_price, price_unit) values
        ('a','DOCUMENTO INTEGRATIVO ART 17 INVENTATO', 900, 1, 1, 1, '€/pz'),
        ('b','POMODORO A GRAPPOLO INVENTATO', 800, 2, 2, 2, '€/kg'),
        ('c','TARIFFA DEPURAZIONE INVENTATA', 700, 3, 3, 3, '€/pz'),
        ('d','SCONTO IN FATTURA INVENTATO', 600, 4, 4, 4, '€/pz'),
        ('e','RICOTTA MISTA INVENTATA', 500, 5, 5, 5, '€/kg'),
        ('f','PRODOTTO MAI COMPRATO INVENTATO', 0, null, null, null, null)`;

      const top = (await sql`
        select public.eye_central_product_top_purchases('admin', '654321', 5) as result`)[0].result;
      assert(top.items.map((x: any) => x.nome_canonico).join("|") ===
        "POMODORO A GRAPPOLO INVENTATO|RICOTTA MISTA INVENTATA",
        `Top solo prodotti: ${JSON.stringify(top.items)}`);
      assert(top.total === 6 && top.ranked === 2, `Totali dichiarati: ${JSON.stringify(top)}`);
      assert(top.entry_type_filter?.enabled === true &&
             top.entry_type_filter?.basis === "central_calculated" &&
             top.entry_type_filter?.pattern_version === "entry-type-patterns-v3" &&
             top.entry_type_filter?.excluded_total === 3 &&
             top.entry_type_filter?.excluded_by_type?.fiscale === 1 &&
             top.entry_type_filter?.excluded_by_type?.utenza === 1 &&
             top.entry_type_filter?.excluded_by_type?.spesa_accessoria === 1,
             `Esclusi dichiarati Top: ${JSON.stringify(top.entry_type_filter)}`);
      assert(top.items[0].tipo_voce === "prodotto" && top.items[0].tipo_voce_basis === "central_calculated",
        `Tipo voce sugli item: ${JSON.stringify(top.items[0])}`);

      const page = (await sql`
        select public.eye_central_product_page('admin', '654321', '', 200) as result`)[0].result;
      assert(page.total === 3, `Catalogo solo prodotti: ${JSON.stringify(page)}`);
      assert(page.items.every((x: any) => x.tipo_voce === "prodotto"), JSON.stringify(page.items));
      assert(page.entry_type_filter?.excluded_total === 3 &&
             page.entry_type_filter?.excluded_by_type?.fiscale === 1,
             `Esclusi dichiarati catalogo: ${JSON.stringify(page.entry_type_filter)}`);

      // La RPC singola etichetta anche i non-prodotti (nessun filtro).
      const single = (await sql`
        select public.eye_central_entry_type('admin', '654321', 'Tariffa depurazione inventata') as result`)[0].result;
      assert(single.entry_type === "utenza" && single.basis === "central_calculated",
        `Etichetta singola: ${JSON.stringify(single)}`);

      // Credenziali non valide: eccezione, nessun dato.
      let raised = false;
      try {
        await sql`select public.eye_central_product_top_purchases('admin', '000000', 5) as result`;
      } catch { raised = true; }
      assert(raised, "Credenziali non valide devono sollevare eccezione");

      // Grant: niente EXECUTE da PUBLIC, execute ad anon/authenticated.
      const grants = (await sql`
        select has_function_privilege('anon', 'public.eye_central_entry_type(text,text,text)', 'EXECUTE') as anon_ok,
               has_function_privilege('public', 'public.eye_central_entry_type(text,text,text)', 'EXECUTE') as public_ok`)[0];
      assert(grants.anon_ok === true && grants.public_ok === false, JSON.stringify(grants));
    } finally {
      await sql`select pg_advisory_unlock(153019)`;
      await sql.end();
    }
  },
});
