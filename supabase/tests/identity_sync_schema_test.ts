// Eseguire solo contro il database di test locale, mai contro Supabase produzione.
import postgres from "npm:postgres@3.4.7";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
Deno.test({ name: "identity-sync C1: schema additivo ripetibile, RLS e vincoli", ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false, fn: async () => {
  const parsed = new URL(databaseUrl!);
  assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname), "Sono consentiti solo database locali di test");
  assert(parsed.pathname === "/eye_identity_test", "Usare il database eye_identity_test");
  const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
  try {
    await sql.unsafe(`
      do $$ begin
        begin create role anon; exception when duplicate_object then null; end;
        begin create role authenticated; exception when duplicate_object then null; end;
        begin create role service_role; exception when duplicate_object then null; end;
      end $$;
      create schema if not exists eye_supremo;
      create table if not exists eye_supremo.eye_central_invoice_rows (
        id uuid primary key default gen_random_uuid(),
        invoice_id uuid not null,
        original_description text not null default 'Riga inventata'
      );`);
    const migration = await Deno.readTextFile(
      new URL("../migrations/20261215170000_central_identity_sync_c1.sql", import.meta.url),
    );
    await sql.unsafe(migration);
    await sql.unsafe(migration); // Ripetibile sullo schema già aggiornato.

    // Elenco esatto C1: le tabelle sessioni/limiti del test di integrazione
    // condividono il prefisso e non devono alterare questo conteggio.
    const tables = await sql`
      select relname, relrowsecurity from pg_class c
      join pg_namespace n on n.oid = c.relnamespace
      where n.nspname = 'eye_supremo' and relkind = 'r' and relname in (
        'eye_identity_aliases', 'eye_identity_changes', 'eye_identity_conflicts',
        'eye_identity_decisions', 'eye_identity_devices',
        'eye_identity_product_catalog', 'eye_identity_product_configs',
        'eye_identity_product_tracking', 'eye_identity_products',
        'eye_identity_relationships', 'eye_identity_uuid_map')
      order by relname`;
    assert(tables.length === 11, `Tabelle identità attese 11, trovate ${tables.length}`);
    assert(tables.every((t: any) => t.relrowsecurity), "RLS deve essere attiva su tutte le tabelle identità");
    const privileges = await sql`
      select has_table_privilege('anon','eye_supremo.eye_identity_products','SELECT') as anon_select,
             has_table_privilege('authenticated','eye_supremo.eye_identity_aliases','INSERT') as auth_insert,
             has_table_privilege('service_role','eye_supremo.eye_identity_products','INSERT') as service_insert,
             has_table_privilege('service_role','eye_supremo.eye_identity_decisions','UPDATE') as decisions_update,
             has_table_privilege('service_role','eye_supremo.eye_identity_changes','DELETE') as changes_delete`;
    assert(!privileges[0].anon_select && !privileges[0].auth_insert);
    assert(privileges[0].service_insert && !privileges[0].decisions_update && !privileges[0].changes_delete);

    const device = "00000000-0000-4000-8000-0000000000aa";
    const productA = "00000000-0000-4000-8000-0000000000bb";
    const productB = "00000000-0000-4000-8000-0000000000bc"; // omonimo distinto
    await sql`insert into eye_supremo.eye_identity_devices(device_id, display_name)
      values (${device}, 'PC inventato') on conflict (device_id) do nothing`;
    // Omonimi con UUID diversi restano distinti: nessuna fusione per nome.
    await sql`insert into eye_supremo.eye_identity_products(product_uuid, canonical_name, normalized_name, identity_state)
      values (${productA}, 'Prodotto inventato', 'prodotto inventato', 'confirmed'),
             (${productB}, 'Prodotto inventato', 'prodotto inventato', 'confirmed')
      on conflict (product_uuid) do nothing`;
    await sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, status)
      values ('00000000-0000-4000-8000-0000000000cc', ${productA}, 'global', 'Alias inventato', 'alias inventato', 'confirmed')
      on conflict (alias_uuid) do nothing`;
    let conflict = false;
    try {
      await sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, status)
        values ('00000000-0000-4000-8000-0000000000cd', ${productB}, 'global', 'Alias inventato', 'alias inventato', 'confirmed')`;
    } catch { conflict = true; }
    assert(conflict, "Alias confermato divergente deve violare l'indice univoco, non sovrascrivere");

    const columns = await sql`
      select column_name from information_schema.columns
      where table_schema = 'eye_supremo' and table_name = 'eye_central_invoice_rows'
        and column_name in ('row_key','product_uuid','identity_reliable','identity_contract_version','row_status')`;
    assert(columns.length === 5, "Colonne identità riga mancanti");
  } finally {
    await sql.end();
  }
}});
