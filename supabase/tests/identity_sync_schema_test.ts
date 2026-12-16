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
        id bigint generated always as identity primary key,
        invoice_id bigint not null,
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
    // Runner reale applica ogni migrazione una volta in ordine: su DB già
    // C2 non si riapplica C1 (ricreerebbe gli unique pre-temporali).
    const c2Applied = await sql`
      select to_regclass('eye_supremo.eye_identity_counter_ledger') as reg`;
    if (!c2Applied[0].reg) {
      await sql.unsafe(migration);
      await sql.unsafe(migration); // Ripetibile sullo schema già aggiornato.
    }
    const migrationC2 = await Deno.readTextFile(
      new URL("../migrations/20261215220000_central_identity_sync_c2.sql", import.meta.url),
    );
    await sql.unsafe(migrationC2);
    await sql.unsafe(migrationC2);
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
    // C2: unicità temporale imposta dal gateway serializzato, non più da
    // unique DB (alias sequenziali non sovrapposti devono coesistere).
    await sql`insert into eye_supremo.eye_identity_aliases(alias_uuid, product_uuid, scope, description, normalized, status, valid_from, valid_to)
      values (${crypto.randomUUID()}, ${productB}, 'global', ${"Alias inventato " + run}, ${"alias inventato " + run}, 'confirmed', '2027-01-01', '2027-01-31')`;
    for (const table of ["eye_identity_device_audit", "eye_identity_counter_ledger",
                         "eye_identity_event_outcomes"]) {
      const rows = await sql`
        select relrowsecurity from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'eye_supremo' and relname = ${table}`;
      assert(rows.length === 1 && rows[0].relrowsecurity, `RLS ${table}`);
      for (const role of ["public", "anon", "authenticated"]) {
        const priv = await sql`
          select has_table_privilege(${role}, ${"eye_supremo." + table}, 'SELECT') as s,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'INSERT') as i,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'UPDATE') as u,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'DELETE') as d,
                 has_table_privilege(${role}, ${"eye_supremo." + table}, 'TRUNCATE') as t`;
        assert(!priv[0].s && !priv[0].i && !priv[0].u && !priv[0].d && !priv[0].t,
               `${role} non deve avere privilegi su ${table}`);
      }
      const svc = await sql`
        select has_table_privilege('service_role', ${"eye_supremo." + table}, 'SELECT') as s,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'INSERT') as i,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'UPDATE') as u,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'DELETE') as d,
               has_table_privilege('service_role', ${"eye_supremo." + table}, 'TRUNCATE') as t`;
      assert(svc[0].s && svc[0].i && !svc[0].u && !svc[0].d && !svc[0].t,
             `service_role append-only ${table}`);
    }
    // Sequenza audit e guard append-only: solo service_role usage/select.
    for (const role of ["public", "anon", "authenticated"]) {
      const seq = await sql`
        select has_sequence_privilege(${role},
                 'eye_supremo.eye_identity_device_audit_audit_id_seq', 'USAGE') as u,
               has_sequence_privilege(${role},
                 'eye_supremo.eye_identity_device_audit_audit_id_seq', 'SELECT') as s,
               has_sequence_privilege(${role},
                 'eye_supremo.eye_identity_device_audit_audit_id_seq', 'UPDATE') as up,
               has_function_privilege(${role},
                 'eye_supremo.eye_identity_append_only_guard()', 'EXECUTE') as f`;
      assert(!seq[0].u && !seq[0].s && !seq[0].up && !seq[0].f,
             `${role} non deve usare sequenza/guard audit`);
    }
    const svcSeq = await sql`
      select has_sequence_privilege('service_role',
               'eye_supremo.eye_identity_device_audit_audit_id_seq', 'USAGE') as u,
             has_sequence_privilege('service_role',
               'eye_supremo.eye_identity_device_audit_audit_id_seq', 'SELECT') as s,
             has_sequence_privilege('service_role',
               'eye_supremo.eye_identity_device_audit_audit_id_seq', 'UPDATE') as up`;
    assert(svcSeq[0].u && svcSeq[0].s && !svcSeq[0].up, "service_role sequenza audit");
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

    // C2 append-only completo: audit, ledger counter, esiti evento.
    // Solo hash del segreto dispositivo: plaintext/short rifiutati dal check.
    await mustFail("device_secret_hash non-hash deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_devices(device_id, display_name, device_secret_hash)
        values (${crypto.randomUUID()}, 'PC inventato', 'test-only-plaintext-secret')`);
    const boundDevice = crypto.randomUUID();
    await sql`insert into eye_supremo.eye_identity_devices(
        device_id, display_name, owner_actor, device_secret_hash)
      values (${boundDevice}, 'PC inventato bound', 'utente-inventato', ${"b".repeat(64)})`;
    const audit = await sql`insert into eye_supremo.eye_identity_device_audit(
        device_id, action, actor) values (${boundDevice}, 'register', 'utente-inventato')
      returning audit_id`;
    await mustFail("Update audit deve essere bloccato dal guard append-only", () =>
      sql`update eye_supremo.eye_identity_device_audit set actor = 'altro'
          where audit_id = ${audit[0].audit_id}`);
    await mustFail("Delete audit deve essere bloccato dal guard append-only", () =>
      sql`delete from eye_supremo.eye_identity_device_audit
          where audit_id = ${audit[0].audit_id}`);
    const ledgerEvent = crypto.randomUUID();
    await sql`insert into eye_supremo.eye_identity_counter_ledger(
        device_id, device_counter, event_uuid, event_hash, actor)
      values (${boundDevice}, 1, ${ledgerEvent}, ${"c".repeat(64)}, 'utente-inventato')`;
    await mustFail("Update ledger deve essere bloccato dal guard append-only", () =>
      sql`update eye_supremo.eye_identity_counter_ledger set actor = 'altro'
          where device_id = ${boundDevice} and device_counter = 1`);
    await mustFail("Delete ledger deve essere bloccato dal guard append-only", () =>
      sql`delete from eye_supremo.eye_identity_counter_ledger
          where device_id = ${boundDevice} and device_counter = 1`);
    await mustFail("Ledger counter duplicato deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_counter_ledger(
            device_id, device_counter, event_uuid, event_hash, actor)
          values (${boundDevice}, 1, ${crypto.randomUUID()}, ${"d".repeat(64)}, 'utente-inventato')`);
    await sql`insert into eye_supremo.eye_identity_counter_ledger(
        device_id, device_counter, event_uuid, event_hash, actor)
      values (${boundDevice}, 2, ${ledgerEvent}, ${"c".repeat(64)}, 'utente-inventato')`;
    await sql`insert into eye_supremo.eye_identity_event_outcomes(
        event_uuid, device_id, device_counter, event_hash, content_hash,
        status, code, seq, revision, actor)
      values (${ledgerEvent}, ${boundDevice}, 1, ${"c".repeat(64)}, ${"e".repeat(64)},
              'accepted', 'accepted', 1, 1, 'utente-inventato')`;
    await mustFail("Update outcome deve essere bloccato dal guard append-only", () =>
      sql`update eye_supremo.eye_identity_event_outcomes set code = 'altro'
          where event_uuid = ${ledgerEvent}`);
    await mustFail("Delete outcome deve essere bloccato dal guard append-only", () =>
      sql`delete from eye_supremo.eye_identity_event_outcomes
          where event_uuid = ${ledgerEvent}`);
    await mustFail("Outcome counter duplicato deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, actor)
          values (${crypto.randomUUID()}, ${boundDevice}, 1, ${"c".repeat(64)},
                  ${"e".repeat(64)}, 'rejected', 'x', 'utente-inventato')`);
    await mustFail("Outcome status ignoto deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, actor)
          values (${crypto.randomUUID()}, ${boundDevice}, 2, ${"c".repeat(64)},
                  ${"e".repeat(64)}, 'inventato', 'x', 'utente-inventato')`);

    // Indici ridondanti C2 assenti (PK/unique/normalized+code coprono).
    const redundant = await sql`
      select indexname from pg_indexes
      where schemaname = 'eye_supremo' and indexname in (
        'eye_identity_aliases_supplier_status_idx',
        'eye_identity_aliases_confirmed_scope_idx',
        'eye_identity_changes_device_actor_idx',
        'eye_identity_counter_ledger_device_counter_idx',
        'eye_identity_event_outcomes_device_counter_idx',
        'eye_identity_decisions_source_idx')`;
    assert(redundant.length === 0,
           `Indici ridondanti presenti: ${JSON.stringify(redundant)}`);
    // Outcome seq/revision solo positivi o null (check NOT VALID imposto
    // sui nuovi insert).
    await mustFail("Outcome seq zero deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, seq, revision, actor)
          values (${crypto.randomUUID()}, ${boundDevice}, 3, ${"c".repeat(64)},
                  ${"e".repeat(64)}, 'accepted', 'accepted', 0, 1, 'utente-inventato')`);
    await mustFail("Outcome revision zero deve essere rifiutata", () =>
      sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, seq, revision, actor)
          values (${crypto.randomUUID()}, ${boundDevice}, 4, ${"c".repeat(64)},
                  ${"e".repeat(64)}, 'accepted', 'accepted', 1, 0, 'utente-inventato')`);
    await sql`insert into eye_supremo.eye_identity_event_outcomes(
        event_uuid, device_id, device_counter, event_hash, content_hash,
        status, code, seq, revision, actor)
      values (${crypto.randomUUID()}, ${boundDevice}, 5, ${"c".repeat(64)},
              ${"e".repeat(64)}, 'rejected', 'x', null, null, 'utente-inventato')`;

    // Verifica C2: outcome coherence/revoked-primary NOT VALID imposti sui
    // nuovi insert, indici evidence/recoverable presenti.
    await mustFail("Outcome accepted senza seq deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, actor)
          values (${crypto.randomUUID()}, ${boundDevice}, 6, ${"c".repeat(64)},
                  ${"e".repeat(64)}, 'accepted', 'accepted', 'utente-inventato')`);
    await mustFail("Outcome conflict con seq deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, seq, actor)
          values (${crypto.randomUUID()}, ${boundDevice}, 7, ${"c".repeat(64)},
                  ${"e".repeat(64)}, 'conflict', 'alias_target_divergent', 1,
                  'utente-inventato')`);
    await mustFail("Device revoked primary deve essere rifiutato", () =>
      sql`insert into eye_supremo.eye_identity_devices(
            device_id, display_name, is_primary, revoked_at)
          values (${crypto.randomUUID()}, 'PC revocato inventato', true, now())`);
    const evidenceIndexes = await sql`
      select indexname from pg_indexes
      where schemaname = 'eye_supremo' and indexname in (
        'eye_identity_aliases_referente_evidence_idx',
        'eye_identity_decisions_alias_idx',
        'eye_identity_event_outcomes_recoverable_idx',
        'eye_identity_conflicts_entity_status_idx')`;
    assert(evidenceIndexes.length === 4,
           `Indici evidence mancanti: ${JSON.stringify(evidenceIndexes)}`);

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
