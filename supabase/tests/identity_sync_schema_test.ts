// Eseguire solo contro il database di test locale, mai contro Supabase produzione.
import postgres from "npm:postgres@3.4.7";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const TABLES = [
  "eye_identity_aliases", "eye_identity_changes", "eye_identity_conflicts",
  "eye_identity_decisions", "eye_identity_devices",
  "eye_identity_product_catalog", "eye_identity_product_configs",
  "eye_identity_product_tracking", "eye_identity_products",
  "eye_identity_relationships", "eye_identity_uuid_map",
];
Deno.test({ name: "identity-sync C1: schema additivo ripetibile, RLS e vincoli", ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false, fn: async () => {
  const parsed = new URL(databaseUrl!);
  assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname), "Sono consentiti solo database locali di test");
  assert(parsed.pathname === "/eye_identity_test", "Usare il database eye_identity_test");
  const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
  // Serializza con il test di integrazione importato nello stesso processo:
  // stesso DB, ruoli/tabelle condivisi, niente race su setup/migrazioni.
  await sql`select pg_advisory_lock(153001)`;
  try {
    await sql.unsafe(`
      create schema if not exists extensions;
      create extension if not exists pgcrypto with schema extensions;
      do $$ begin
        begin create role anon; exception when duplicate_object then null; end;
        begin create role authenticated; exception when duplicate_object then null; end;
        begin create role service_role; exception when duplicate_object then null; end;
      end $$;
      create schema if not exists eye_supremo;
      create table if not exists eye_supremo.eye_central_invoice_rows (
        id uuid primary key default gen_random_uuid(),
        invoice_id uuid not null,
        original_description text not null default 'Riga inventata',
        normalized_description text,
        quantity numeric, original_unit text, normalized_unit text,
        unit_price numeric, line_total numeric, vat_rate numeric,
        normalized_price numeric, confidence numeric,
        analysis_status text, exclusion_reason text
      );`);
    const migration = await Deno.readTextFile(
      new URL("../migrations/20261215170000_central_identity_sync_c1.sql", import.meta.url),
    );
    await sql.unsafe(migration);
    await sql.unsafe(migration); // Ripetibile sullo schema già aggiornato.
    const sourceKeyCheck = await sql`
      select pg_get_constraintdef(oid) as definition from pg_constraint
      where conname = 'eye_identity_decisions_source_key_check'
        and conrelid = 'eye_supremo.eye_identity_decisions'::regclass`;
    assert(sourceKeyCheck.length === 1 && sourceKeyCheck[0].definition.includes("[a-f0-9]{64}"),
      `Vincolo source_key hashato assente o errato: ${sourceKeyCheck[0]?.definition ?? "nessuno"}`);

    // Elenco esatto C1: le tabelle sessioni/limiti del test di integrazione
    // condividono il prefisso e non devono alterare questo conteggio.
    const tables = await sql`
      select relname, relrowsecurity from pg_class c
      join pg_namespace n on n.oid = c.relnamespace
      where n.nspname = 'eye_supremo' and relkind = 'r' and relname in ${sql(TABLES)}
      order by relname`;
    assert(tables.length === 11, `Tabelle identità attese 11, trovate ${tables.length}`);
    assert(tables.every((t: any) => t.relrowsecurity), "RLS deve essere attiva su tutte le tabelle identità");

    // Privilegi completi: public/anon/authenticated niente, service_role
    // minimo (append-only senza update/delete, delete/truncate mai).
    for (const table of TABLES) {
      for (const role of ["public", "anon", "authenticated"]) {
        const rows = await sql`
          select has_table_privilege(${role}, ${"eye_supremo." + table}, 'SELECT') as s,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'INSERT') as i,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'UPDATE') as u,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'DELETE') as d`;
        assert(!rows[0].s && !rows[0].i && !rows[0].u && !rows[0].d, `${role} non deve avere privilegi su ${table}`);
      }
      const svc = await sql`
        select has_table_privilege('service_role', ${"eye_supremo." + table}, 'SELECT') as s,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'INSERT') as i,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'UPDATE') as u,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'DELETE') as d,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'TRUNCATE') as t`;
      const appendOnly = table === "eye_identity_decisions" || table === "eye_identity_changes";
      assert(svc[0].s && svc[0].i && !svc[0].d && !svc[0].t, `service_role minimo su ${table}`);
      assert(svc[0].u === !appendOnly, `service_role update su ${table}: atteso ${!appendOnly}`);
    }
    for (const sequence of ["eye_identity_changes_seq_seq", "eye_identity_conflicts_conflict_id_seq"]) {
      for (const role of ["public", "anon", "authenticated"]) {
        const rows = await sql`
          select has_sequence_privilege(${role}, ${"eye_supremo." + sequence}, 'USAGE') as u,
                 has_sequence_privilege(${role}, ${"eye_supremo." + sequence}, 'SELECT') as s,
                 has_sequence_privilege(${role}, ${"eye_supremo." + sequence}, 'UPDATE') as up`;
        assert(!rows[0].u && !rows[0].s && !rows[0].up, `${role} non deve usare ${sequence}`);
      }
      const svc = await sql`
        select has_sequence_privilege('service_role', ${"eye_supremo." + sequence}, 'USAGE') as u,
               has_sequence_privilege('service_role', ${"eye_supremo." + sequence}, 'SELECT') as s,
               has_sequence_privilege('service_role', ${"eye_supremo." + sequence}, 'UPDATE') as up`;
      assert(svc[0].u && svc[0].s && !svc[0].up, `service_role sequenza ${sequence}`);
    }

    // UUID univoci per run: test ripetibile sullo stesso DB senza cleanup
    // distruttivo (decisioni/change log sono append-only anche nei test).
    const run = crypto.randomUUID().slice(0, 8);
    const device = crypto.randomUUID();
    const productA = crypto.randomUUID();
    const productB = crypto.randomUUID(); // omonimo distinto
    const aliasA = crypto.randomUUID();
    await sql`insert into eye_supremo.eye_identity_devices(device_id, display_name)
      values (${device}, 'PC inventato')`;
    // Omonimi con UUID diversi restano distinti: nessuna fusione per nome.
    await sql`insert into eye_supremo.eye_identity_products(product_uuid, canonical_name, normalized_name, identity_state)
      values (${productA}, ${"Prodotto inventato " + run}, ${"prodotto inventato " + run}, 'confirmed'),
             (${productB}, ${"Prodotto inventato " + run}, ${"prodotto inventato " + run}, 'confirmed')`;
    await sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, status)
      values (${aliasA}, ${productA}, 'global', ${"Alias inventato " + run}, ${"alias inventato " + run}, 'confirmed')`;
    const mustFail = async (label: string, runQuery: () => Promise<unknown>) => {
      let failed = false;
      try { await runQuery(); } catch { failed = true; }
      assert(failed, label);
    };
    await mustFail("Alias confermato divergente deve violare l'indice univoco, non sovrascrivere", () =>
      sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, status)
        values (${crypto.randomUUID()}, ${productB}, 'global', ${"Alias inventato " + run}, ${"alias inventato " + run}, 'confirmed')`);
    await mustFail("Alias globale con codice fornitore deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, supplier_code, supplier_code_normalized, status)
        values (${crypto.randomUUID()}, ${productA}, 'global', ${"Altro alias " + run}, ${"altro alias " + run}, 'ABC123', 'ABC123', 'confirmed')`);
    await mustFail("Codice normalizzato incoerente deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, supplier_key, description, normalized, supplier_code, supplier_code_normalized, status)
        values (${crypto.randomUUID()}, ${productA}, 'supplier', '00000000000', ${"Alias codice " + run}, ${"alias codice " + run}, 'abc 123', 'ABC123', 'confirmed')`);
    await mustFail("Alias terminale a revisione 1 deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, status)
        values (${crypto.randomUUID()}, ${productA}, 'global', ${"Alias terminale " + run}, ${"alias terminale " + run}, 'superseded')`);

    // Decisioni reali + append-only guard + snapshot allowlist.
    const decision = crypto.randomUUID();
    await sql`insert into eye_supremo.eye_identity_decisions(
        decision_uuid, action, actor, device_id, source_key, product_uuid, after_summary)
      values (${decision}, 'create_product', 'utente-inventato', ${device},
              ${"a".repeat(64)}, ${productA},
              ${sql.json({ status: "active", identity_state: "confirmed", method: "human" })})`;
    await mustFail("Update decisione deve essere bloccato dal guard append-only", () =>
      sql`update eye_supremo.eye_identity_decisions set actor = 'altro' where decision_uuid = ${decision}`);
    await mustFail("Delete decisione deve essere bloccato dal guard append-only", () =>
      sql`delete from eye_supremo.eye_identity_decisions where decision_uuid = ${decision}`);
    await mustFail("Snapshot con testo libero deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_decisions(decision_uuid, action, actor, product_uuid, after_summary)
        values (${crypto.randomUUID()}, 'create_product', 'utente-inventato', ${productA},
                ${sql.json({ note: "testo libero inventato" })})`);
    await mustFail("source_key non hashato deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_decisions(decision_uuid, action, actor, source_key, product_uuid)
        values (${crypto.randomUUID()}, 'create_product', 'utente-inventato', 'supplier:7|name:x', ${productA})`);
    await mustFail("Undo senza target deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_decisions(decision_uuid, action, actor)
        values (${crypto.randomUUID()}, 'undo', 'utente-inventato')`);

    const change = crypto.randomUUID();
    await sql`insert into eye_supremo.eye_identity_changes(
        event_uuid, entity_type, entity_uuid, revision, change_type, payload, actor, device_id)
      values (${change}, 'decision', ${decision}, 1, 'decision',
              ${sql.json({ action: "create_product" })}, 'utente-inventato', ${device})`;
    await mustFail("Update change log deve essere bloccato dal guard append-only", () =>
      sql`update eye_supremo.eye_identity_changes set actor = 'altro' where event_uuid = ${change}`);
    await mustFail("Delete change log deve essere bloccato dal guard append-only", () =>
      sql`delete from eye_supremo.eye_identity_changes where event_uuid = ${change}`);

    const columns = await sql`
      select column_name from information_schema.columns
      where table_schema = 'eye_supremo' and table_name = 'eye_central_invoice_rows'
        and column_name in ('row_key','product_uuid','identity_reliable','identity_contract_version','row_status')`;
    assert(columns.length === 5, "Colonne identità riga mancanti");
  } finally {
    try { await sql`select pg_advisory_unlock(153001)`; } catch { /* connessione chiusa */ }
    await sql.end();
  }
}});
