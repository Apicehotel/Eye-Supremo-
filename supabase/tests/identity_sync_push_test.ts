// C2 push gateway su Postgres locale di test: soli dati inventati.
// Ignorato senza EYE_IDENTITY_TEST_DB; mai contro Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import bcrypt from "npm:bcryptjs@2.4.3";
import { applyIdentityPush, identityEventDigests, registerIdentityDevice, rowAssertionEntityUuid } from "../functions/eye-central-gateway/identity_sync.ts";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const uuid = () => crypto.randomUUID();
const hash = () => [...crypto.getRandomValues(new Uint8Array(32))]
  .map((b) => b.toString(16).padStart(2, "0")).join("");

Deno.test({
  name: "identity-sync C2: register, push, duplicate, conflict, shadow rollback",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
    let gateway: Deno.ChildProcess | undefined;
    const device = uuid(), device2 = uuid(), device3 = uuid();
    // Segreti chiaramente finti/di test, forma accettata dal gateway.
    const fakeSecret = (label: string) =>
      `test-only-fake-device-secret-${label}-${"0".repeat(24)}`;
    const deviceSecret = fakeSecret("primary"), device2Secret = fakeSecret("second");
    const device3Secret = fakeSecret("third"), wrongSecret = fakeSecret("wrong");
    const secretByDevice = new Map<string, string>(
      [[device, deviceSecret], [device2, device2Secret], [device3, device3Secret]]);
    const sha256 = async (value: string) => [...new Uint8Array(await crypto.subtle.digest(
      "SHA-256", new TextEncoder().encode(value)))]
      .map((b) => b.toString(16).padStart(2, "0")).join("");
    const product = uuid(), product2 = uuid(), alias = uuid(), alias2 = uuid();
    const decision = uuid(), decision2 = uuid(), configProduct = product;
    const sourceKey = hash();
    const invoiceHash = `hash-inventato-${hash().slice(0, 16)}`;
    let counter = 0;
    const event = (entityType: string, entityUuid: string, payload: Record<string, unknown>,
                   overrides: Record<string, unknown> = {}) => ({
      contract_version: "identity-sync-v1", event_uuid: uuid(), device_id: device,
      device_counter: ++counter, entity_type: entityType, entity_uuid: entityUuid,
      change_type: entityType === "decision" ? "decision" : "upsert",
      base_revision: 0, actor: "admin", occurred_at: "2026-12-15T10:00:00Z",
      payload, ...overrides,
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
        create table if not exists eye_supremo.eye_central_invoices(
          id bigint generated always as identity primary key, source_hash text unique);
        create table if not exists eye_supremo.eye_central_invoice_rows(
          id bigint generated always as identity primary key,
          invoice_id bigint references eye_supremo.eye_central_invoices(id));`);
      const migration = await Deno.readTextFile(
        new URL("../migrations/20261215170000_central_identity_sync_c1.sql", import.meta.url));
      const c2Applied = await sql`
        select to_regclass('eye_supremo.eye_identity_counter_ledger') as reg`;
      if (!c2Applied[0].reg) {
        await sql.unsafe(migration);
        await sql.unsafe(migration);
      }
      const migrationC2 = await Deno.readTextFile(
        new URL("../migrations/20261215220000_central_identity_sync_c2.sql", import.meta.url));
      await sql.unsafe(migrationC2);
      await sql.unsafe(migrationC2);
      await sql.unsafe(`alter table eye_supremo.eye_central_users
        add column if not exists display_name text not null default 'Admin'`);
      await sql`insert into eye_supremo.eye_central_users(username,display_name,pin_hash,role)
        values('admin','Admin',${await bcrypt.hash("654321", 10)},'developer')
        on conflict(username) do update set pin_hash=excluded.pin_hash, role='developer', active=true`;
      const invoice = await sql`
        insert into eye_supremo.eye_central_invoices(source_hash) values(${invoiceHash})
        returning id`;
      await sql`insert into eye_supremo.eye_central_invoice_rows(invoice_id,row_key,row_index)
        values(${invoice[0].id},${`${invoiceHash}:0`},0)`;
      // DB di test ripetibile: il primario di una run precedente non deve
      // bloccare il claim inventato di questa run.
      await sql`update eye_supremo.eye_identity_devices
        set is_primary=false, revoked_at=coalesce(revoked_at, now())
        where is_primary and device_id <> ${device}`;

      gateway = new Deno.Command(Deno.execPath(), {
        args: ["run", "--node-modules-dir=manual", "--allow-env", "--allow-net",
               new URL("../functions/eye-central-gateway/index.ts", import.meta.url).pathname],
        env: { SUPABASE_DB_URL: databaseUrl!, PORT: "18873", EYE_IDENTITY_SYNC_ENABLED: "true" },
        stdout: "null", stderr: "piped",
      }).spawn();
      const request = async (body: Record<string, unknown>) => {
        // Segreto del device noto iniettato salvo override esplicito
        // (device_secret: null = richiesta senza segreto).
        const withSecret = "device_secret" in body || typeof body.device_id !== "string" ||
            !secretByDevice.has(body.device_id)
          ? body : { ...body, device_secret: secretByDevice.get(body.device_id) };
        const response = await fetch("http://127.0.0.1:18873", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ username: "admin", pin: "654321", ...withSecret }),
        });
        return { status: response.status, body: await response.json() };
      };
      let ready = false;
      for (let i = 0; i < 100; i++) {
        try { await request({ action: "unknown" }); ready = true; break; }
        catch { await new Promise((resolve) => setTimeout(resolve, 100)); }
      }
      assert(ready, "Gateway C2 non partito");

      // Register senza segreto (o troppo corto): rifiuto, nessuna riga creata.
      const noSecretDevice = uuid();
      for (const secret of [null, "test-only-short"]) {
        const denied = await request({
          action: "identity_register_device", contract_version: "identity-sync-v1",
          device_id: noSecretDevice, display_name: "PC inventato senza segreto",
          device_secret: secret,
        });
        assert(denied.status === 422 && denied.body.code === "device_secret_required",
               JSON.stringify(denied.body));
      }
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_devices
                         where device_id = ${noSecretDevice}`)[0].n === 0);

      // Legacy unbound (owner/hash mancanti in ogni combinazione): mai
      // auto-claim da register/push/revoke, serve claim manuale fuori banda.
      const legacyDevices: string[] = [];
      for (const [owner, hashValue] of [[null, null], ["admin", null],
                                        [null, await sha256(fakeSecret("legacy"))]] as const) {
        const legacy = uuid(); legacyDevices.push(legacy);
        await sql`insert into eye_supremo.eye_identity_devices(
            device_id, display_name, owner_actor, device_secret_hash)
          values (${legacy}, 'PC legacy inventato', ${owner}, ${hashValue})`;
        const claim = await request({
          action: "identity_register_device", contract_version: "identity-sync-v1",
          device_id: legacy, display_name: "PC legacy inventato",
          device_secret: fakeSecret("legacy-claim"),
        });
        assert(claim.status === 409 &&
               claim.body.code === "device_identity_unbound_requires_manual_claim",
               JSON.stringify(claim.body));
        const legacyRow = (await sql`
          select owner_actor, device_secret_hash from eye_supremo.eye_identity_devices
          where device_id = ${legacy}`)[0];
        assert(legacyRow.owner_actor === owner &&
               legacyRow.device_secret_hash === hashValue, "Legacy unbound modificato dal claim");
      }
      const legacyPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: legacyDevices[1], device_secret: fakeSecret("legacy-claim"),
        events: [{ contract_version: "identity-sync-v1", event_uuid: uuid(),
                   device_id: legacyDevices[1], device_counter: 1,
                   entity_type: "tracking", entity_uuid: product, change_type: "upsert",
                   base_revision: 0, actor: "admin", occurred_at: "2026-12-15T10:00:00Z",
                   payload: { product_uuid: product, enabled: true } }],
      });
      assert(legacyPush.body.rejected === 1 &&
             legacyPush.body.results[0].code === "device_identity_unbound_requires_manual_claim",
             JSON.stringify(legacyPush.body));
      const legacyRevoke = await request({
        action: "identity_revoke_device", contract_version: "identity-sync-v1",
        device_id: legacyDevices[1], device_secret: fakeSecret("legacy-claim"),
        confirm_revoke: true,
      });
      assert(legacyRevoke.status === 409 &&
             legacyRevoke.body.code === "device_identity_unbound_requires_manual_claim",
             JSON.stringify(legacyRevoke.body));

      const registered = await request({
        action: "identity_register_device", contract_version: "identity-sync-v1",
        device_id: device, display_name: "PC inventato", app_version: "2.0.53",
        primary_claim: true,
      });
      assert(registered.status === 200 && registered.body.ok && registered.body.primary,
             JSON.stringify(registered.body));
      assert(!JSON.stringify(registered.body).includes(deviceSecret));
      // Solo hash persistito: hash atteso, plaintext assente da device/audit.
      const boundRow = (await sql`
        select owner_actor, device_secret_hash from eye_supremo.eye_identity_devices
        where device_id = ${device}`)[0];
      assert(boundRow.owner_actor === "admin" &&
             boundRow.device_secret_hash === await sha256(deviceSecret));
      const plaintext = await sql`
        select count(*)::int n from eye_supremo.eye_identity_devices d
        where position(${deviceSecret} in d::text) > 0
        union all
        select count(*)::int from eye_supremo.eye_identity_device_audit a
        where a.device_id = ${device} and position(${deviceSecret} in a::text) > 0`;
      assert(plaintext.every((r: any) => r.n === 0), "Segreto plaintext persistito");
      // Re-register stesso segreto ok; mismatch/senza segreto rifiutati, hash invariato.
      const reregistered = await request({
        action: "identity_register_device", contract_version: "identity-sync-v1",
        device_id: device, display_name: "PC inventato", primary_claim: true,
      });
      assert(reregistered.status === 200 && reregistered.body.primary);
      const mismatch = await request({
        action: "identity_register_device", contract_version: "identity-sync-v1",
        device_id: device, display_name: "PC inventato", device_secret: wrongSecret,
      });
      assert(mismatch.status === 409 && mismatch.body.code === "device_secret_mismatch",
             JSON.stringify(mismatch.body));
      const registerNoSecret = await request({
        action: "identity_register_device", contract_version: "identity-sync-v1",
        device_id: device, display_name: "PC inventato", device_secret: null,
      });
      assert(registerNoSecret.status === 422 &&
             registerNoSecret.body.code === "device_secret_required");
      assert((await sql`select device_secret_hash from eye_supremo.eye_identity_devices
                         where device_id = ${device}`)[0].device_secret_hash ===
             await sha256(deviceSecret), "Hash ruotato da register rifiutato");
      await request({ action: "identity_register_device", contract_version: "identity-sync-v1",
                      device_id: device2, display_name: "PC inventato 2" });

      const productPayload = {
        product_uuid: product, canonical_name: `Prodotto inventato C2 ${product.slice(0, 8)}`,
        normalized_name: `prodotto inventato c2 ${product.slice(0, 8)}`,
        status: "active", identity_state: "confirmed", source: "review_queue",
      };
      const events = [
        event("product", product, productPayload),
        event("alias", alias, {
          alias_uuid: alias, product_uuid: product, scope: "supplier",
          supplier_key: "01234567897", supplier_key_weak: false,
          description: `DESCRIZIONE INVENTATA C2 ${alias.slice(0, 8)}`, normalized: `descrizione inventata c2 ${alias.slice(0, 8)}`,
          supplier_code: `ABC-${alias.slice(0, 8).toUpperCase()}`, supplier_code_normalized: `ABC-${alias.slice(0, 8).toUpperCase()}`,
          status: "confirmed", method: "human", decided_by: "admin",
        }),
        event("config", configProduct, { product_uuid: product, pieces_per_pack: 6, normalization_unit: "pz" }),
        event("decision", decision, {
          decision_uuid: decision, action: "confirm_same", actor: "admin",
          source_key: sourceKey, product_uuid: product, alias_uuid: alias,
          after_summary: { product_uuid: product, status: "confirmed", method: "human" },
          idempotency_key: `decisione-${decision}`,
        }),
        event("row_assertion", rowAssertionEntityUuid(`${invoiceHash}:0`, product, invoiceHash), {
          row_key: `${invoiceHash}:0`, invoice_source_hash: invoiceHash, row_index: 0,
          product_uuid: product, mode: "on", reliable: true, applied: true,
          match_status: "confirmed", match_band: "confirmed", match_method: "human",
          identity_state: "confirmed", product_status: "active",
          contract_version: "product-identity-v1",
        }),
      ];
      // Push con segreto errato/senza segreto: tutto rifiutato, nessun
      // ledger/outcome consumato (gli stessi eventi restano accettabili).
      for (const [secret, code] of [[wrongSecret, "device_secret_mismatch"],
                                    [null, "device_secret_required"]] as const) {
        const denied = await request({
          action: "identity_push", contract_version: "identity-sync-v1",
          device_id: device, device_secret: secret, events,
        });
        assert(denied.body.rejected === events.length &&
               denied.body.results.every((r: any) => r.code === code),
               JSON.stringify(denied.body));
      }
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_counter_ledger
                         where device_id = ${device}`)[0].n === 0);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_event_outcomes
                         where device_id = ${device}`)[0].n === 0);

      const pushed = await request({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events,
      });
      // C6: l'asserzione riga è riattivata — prodotto e riga centrale
      // (row_key seminata nel setup) esistono, quindi viene applicata
      // sulle colonne identità della riga, non più sospesa.
      assert(pushed.body.accepted === 5 && pushed.body.rejected === 0, JSON.stringify(pushed.body));
      assert(pushed.body.results[4].status === "accepted" &&
             pushed.body.results[4].code === "accepted", JSON.stringify(pushed.body.results[4]));
      assert(pushed.body.persisted === true && pushed.body.dry_run === false);
      assert(pushed.body.results.slice(0, 4).every((r: any) => r.seq >= 1 && r.revision === 1));
      const assertedRow = await sql`
        select product_uuid, identity_reliable, identity_revision, match_status
        from eye_supremo.eye_central_invoice_rows where row_key = ${`${invoiceHash}:0`}`;
      assert(assertedRow[0].product_uuid === product &&
             assertedRow[0].identity_reliable === true &&
             Number(assertedRow[0].identity_revision) === 1 &&
             assertedRow[0].match_status === "confirmed",
             `Asserzione C6 non applicata: ${JSON.stringify(assertedRow)}`);
      // Outcome stabili persistiti per accepted e rejected, coerenti con la risposta.
      const outcomes = await sql`
        select event_uuid, status, code, seq, revision
        from eye_supremo.eye_identity_event_outcomes where device_id = ${device}
        order by device_counter`;
      assert(outcomes.length === events.length, JSON.stringify(outcomes));
      outcomes.forEach((row: any, i: number) => {
        assert(row.event_uuid === events[i].event_uuid &&
               row.status === pushed.body.results[i].status &&
               row.code === pushed.body.results[i].code &&
               (row.seq === null || Number(row.seq) === pushed.body.results[i].seq) &&
               (row.revision === null || row.revision === pushed.body.results[i].revision),
               `Outcome incoerente ${i}: ${JSON.stringify(row)}`);
      });

      const replay = await request({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events,
      });
      assert(replay.body.duplicate === 5 && replay.body.rejected === 0, JSON.stringify(replay.body));
      // Replay accepted -> duplicate con stesso seq/revision.
      replay.body.results.forEach((r: any, i: number) => {
        assert(r.status === "duplicate" && r.code === "duplicate_event" &&
               r.seq === pushed.body.results[i].seq &&
               r.revision === pushed.body.results[i].revision,
               JSON.stringify(r));
      });
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_event_outcomes
                         where device_id = ${device}`)[0].n === events.length,
             "Replay ha duplicato outcome");

      // Alias stesso ambito/codice verso altro prodotto: conflitto, no LWW.
      const aliasEvent = events[1] as any;
      const suggestedAlias = uuid();
      const conflictEvents = [
          event("product", product2, {
            product_uuid: product2, canonical_name: `Altro prodotto inventato C2 ${product2.slice(0, 8)}`,
            normalized_name: `altro prodotto inventato c2 ${product2.slice(0, 8)}`,
            status: "active", identity_state: "confirmed",
          }),
          event("alias", alias2, {
            ...aliasEvent.payload, alias_uuid: alias2, product_uuid: product2,
          }),
          // Config divergente da base vecchia: conflitto.
          event("config", product, { product_uuid: product, pieces_per_pack: 12 },
                { base_revision: 0 }),
          // Suggerito: rifiutato dal validatore, batch continua.
          event("alias", suggestedAlias, {
            alias_uuid: suggestedAlias, product_uuid: product, scope: "global",
            description: "SUGGERITA", normalized: "suggerita", status: "suggested",
          }),
        ];
      const conflictPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: conflictEvents,
      });
      assert(conflictPush.body.accepted === 1, JSON.stringify(conflictPush.body));
      assert(conflictPush.body.conflict === 2, JSON.stringify(conflictPush.body));
      assert(conflictPush.body.rejected === 1 &&
             conflictPush.body.results[3].code === "alias_status_not_syncable",
             JSON.stringify(conflictPush.body));
      // Replay conflict/rejected: stesso status, code e conflict_id (outcome
      // stabile, nessun nuovo conflitto aperto); accepted -> duplicate.
      const conflictReplay = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: conflictEvents,
      });
      assert(conflictReplay.body.duplicate === 1 && conflictReplay.body.conflict === 2 &&
             conflictReplay.body.rejected === 1, JSON.stringify(conflictReplay.body));
      conflictReplay.body.results.forEach((r: any, i: number) => {
        const first = conflictPush.body.results[i];
        if (i === 0) assert(r.status === "duplicate" && r.seq === first.seq &&
                            r.revision === first.revision, JSON.stringify(r));
        else assert(r.status === first.status && r.code === first.code &&
                    r.conflict_id === first.conflict_id,
                    `Replay instabile ${i}: ${JSON.stringify({ first, r })}`);
      });
      const centralAlias = await sql`
        select product_uuid from eye_supremo.eye_identity_aliases where alias_uuid = ${alias}`;
      assert(centralAlias[0].product_uuid === product, "Alias centrale sovrascritto (LWW)");

      // Decisione opposta da altro dispositivo: conflitto decision_vs_decision.
      const opposite = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device2,
        events: [event("decision", decision2, {
          decision_uuid: decision2, action: "mark_different", actor: "admin",
          source_key: sourceKey, product_uuid: product,
        }, { device_id: device2 })],
      });
      assert(opposite.body.rejected === 1 &&
             opposite.body.results[0].code === "primary_device_required",
             JSON.stringify(opposite.body));


      // Batch malformato: early-return 400, nessun ledger/apply parziale.
      const malformedProduct = uuid();
      const malformedEvent = event("product", malformedProduct, {
        product_uuid: malformedProduct,
        canonical_name: `Prodotto malformato ${malformedProduct.slice(0, 8)}`,
        normalized_name: `prodotto malformato ${malformedProduct.slice(0, 8)}`,
        status: "active", identity_state: "confirmed",
      });
      const malformed = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [malformedEvent, { ...malformedEvent }],
      });
      assert(malformed.status === 400 && malformed.body.results.length === 0 &&
             malformed.body.persisted === false, JSON.stringify(malformed.body));
      const malformedRows = await sql`
        select count(*)::int n from eye_supremo.eye_identity_products
        where product_uuid = ${malformedProduct}`;
      assert(malformedRows[0].n === 0, "Batch malformato applicato parzialmente");
      const malformedLedger = await sql`
        select count(*)::int n from eye_supremo.eye_identity_counter_ledger
        where device_id = ${device} and device_counter = ${malformedEvent.device_counter}`;
      assert(malformedLedger[0].n === 0, "Batch malformato ha consumato counter");

      // Counter ledger: riuso diverso rifiutato, ledger/outcome invariati.
      const reuseEvent = { ...events[0], event_uuid: uuid() };
      const reuse = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [reuseEvent],
      });
      assert(reuse.body.rejected === 1 &&
             reuse.body.results[0].code === "device_counter_reused",
             JSON.stringify(reuse.body));
      const ledgerFirst = await sql`
        select event_uuid from eye_supremo.eye_identity_counter_ledger
        where device_id = ${device} and device_counter = ${events[0].device_counter}`;
      assert(ledgerFirst[0].event_uuid === events[0].event_uuid);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_event_outcomes
                         where event_uuid = ${reuseEvent.event_uuid}`)[0].n === 0);

      // Alias temporali sequenziali ammessi, sovrapposti in conflitto.
      const temporalProduct = uuid();
      const temporalCreated = await request({ action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("product", temporalProduct, {
          product_uuid: temporalProduct,
          canonical_name: `Prodotto temporale ${temporalProduct.slice(0, 8)}`,
          normalized_name: `prodotto temporale ${temporalProduct.slice(0, 8)}`,
          status: "active", identity_state: "confirmed",
        })] });
      assert(temporalCreated.body.accepted === 1, JSON.stringify(temporalCreated.body));
      // Counter mai usato ma sotto il massimo ledger (gap del batch
      // malformato): non monotono, rifiutato senza consumarlo.
      const gapProduct = uuid();
      const notMonotonic = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("product", gapProduct, {
          product_uuid: gapProduct,
          canonical_name: `Prodotto gap ${gapProduct.slice(0, 8)}`,
          normalized_name: `prodotto gap ${gapProduct.slice(0, 8)}`,
          status: "active", identity_state: "confirmed",
        }, { device_counter: malformedEvent.device_counter })],
      });
      assert(notMonotonic.body.rejected === 1 &&
             notMonotonic.body.results[0].code === "device_counter_not_monotonic",
             JSON.stringify(notMonotonic.body));
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${gapProduct}`)[0].n === 0);
      const temporalBase = {
        scope: "supplier", supplier_key: "01234567897", supplier_key_weak: false,
        description: `TEMPORALE ${temporalProduct.slice(0, 8)}`,
        normalized: `temporale ${temporalProduct.slice(0, 8)}`,
        supplier_code: `TMP-${temporalProduct.slice(0, 8).toUpperCase()}`,
        supplier_code_normalized: `TMP-${temporalProduct.slice(0, 8).toUpperCase()}`,
        status: "confirmed", method: "human", decided_by: "admin",
      };
      const aliasJan = uuid(), aliasFeb = uuid(), aliasOverlap = uuid();
      const temporal = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [
          event("alias", aliasJan, { ...temporalBase, alias_uuid: aliasJan,
            product_uuid: product, valid_from: "2026-01-01", valid_to: "2026-01-31" }),
          event("alias", aliasFeb, { ...temporalBase, alias_uuid: aliasFeb,
            product_uuid: temporalProduct, valid_from: "2026-02-01", valid_to: "2026-02-28" }),
          event("alias", aliasOverlap, { ...temporalBase, alias_uuid: aliasOverlap,
            product_uuid: temporalProduct, valid_from: "2026-01-15", valid_to: "2026-02-15" }),
        ],
      });
      assert(temporal.body.accepted === 2 && temporal.body.conflict === 1,
             JSON.stringify(temporal.body));

      // Relazioni inverse contraddittorie; terminale non blocca nuova confirmed.
      const rel1 = uuid(), relInverse = uuid(), relNew = uuid();
      const relPayload = (id: string, source: string, target: string, status = "confirmed") => ({
        relationship_uuid: id, source_uuid: source, target_uuid: target,
        relation_type: "variant_of", status, method: "human", decided_by: "admin",
      });
      const relPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [
          event("relationship", rel1, relPayload(rel1, product, product2)),
          event("relationship", relInverse, relPayload(relInverse, product2, product)),
        ],
      });
      assert(relPush.body.accepted === 1 && relPush.body.conflict === 1,
             JSON.stringify(relPush.body));
      const relTerminal = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [
          event("relationship", rel1, relPayload(rel1, product, product2, "superseded"),
                { base_revision: 1 }),
          event("relationship", relNew, relPayload(relNew, product, product2)),
        ],
      });
      assert(relTerminal.body.accepted === 2, JSON.stringify(relTerminal.body));

      // Provisional referenziato da alias confirmed ok; da solo conflitto.
      const provisional = uuid(), provisionalAlias = uuid(), orphanProvisional = uuid(), legacyAlias = uuid();
      const provisionalPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [
          event("product", provisional, {
            product_uuid: provisional,
            canonical_name: `Prodotto provvisorio ${provisional.slice(0, 8)}`,
            normalized_name: `prodotto provvisorio ${provisional.slice(0, 8)}`,
            status: "active", identity_state: "provisional",
            referenced_by_confirmed: true,
          }),
          event("alias", provisionalAlias, {
            alias_uuid: provisionalAlias, product_uuid: provisional, scope: "global",
            description: `PROVVISORIO ${provisional.slice(0, 8)}`,
            normalized: `provvisorio ${provisional.slice(0, 8)}`,
            status: "confirmed", method: "human", decided_by: "admin",
          }),
          event("product", orphanProvisional, {
            product_uuid: orphanProvisional,
            canonical_name: `Prodotto orfano ${orphanProvisional.slice(0, 8)}`,
            normalized_name: `prodotto orfano ${orphanProvisional.slice(0, 8)}`,
            status: "active", identity_state: "provisional",
            referenced_by_confirmed: true,
          }),
          // Provenienza legacy senza umano: rifiutata fail-closed.
          event("alias", legacyAlias, {
            alias_uuid: legacyAlias, product_uuid: product, scope: "global",
            description: "LEGACY INVENTATA", normalized: "legacy inventata",
            status: "confirmed", method: "legacy_alias",
          }),
        ],
      });
      assert(provisionalPush.body.accepted === 2 && provisionalPush.body.conflict === 1 &&
             provisionalPush.body.rejected === 1, JSON.stringify(provisionalPush.body));
      assert(provisionalPush.body.results[3].code === "alias_provenance_invalid");
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${orphanProvisional}`)[0].n === 0,
             "Provisional orfano persistito");

      // Gruppo referente atomico: provisional + alias legacy_group e
      // legacy_import accettati insieme nello stesso batch.
      const groupPairs = ["legacy_group", "legacy_import"].map((method) => ({
        method, product: uuid(), alias: uuid(),
      }));
      const groupEvents = groupPairs.flatMap(({ method, product: gp, alias: ga }) => [
        event("product", gp, {
          product_uuid: gp,
          canonical_name: `Prodotto gruppo ${method.replace("_", " ")} ${gp.slice(0, 8)}`,
          normalized_name: `prodotto gruppo ${method.replace("_", " ")} ${gp.slice(0, 8)}`,
          status: "active", identity_state: "provisional",
          referenced_by_confirmed: true, source: "legacy_group",
        }),
        event("alias", ga, {
          alias_uuid: ga, product_uuid: gp, scope: "global",
          description: `GRUPPO ${method.replace("_", " ").toUpperCase()} ${ga.slice(0, 8)}`,
          normalized: `gruppo ${method.replace("_", " ")} ${ga.slice(0, 8)}`,
          status: "confirmed", method, decided_by: "admin",
        }),
      ]);
      const groupPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: groupEvents,
      });
      assert(groupPush.body.accepted === 4, JSON.stringify(groupPush.body));
      for (const { product: gp, alias: ga } of groupPairs) {
        const rows = await sql`
          select (select identity_state from eye_supremo.eye_identity_products
                  where product_uuid = ${gp}) as state,
                 (select product_uuid from eye_supremo.eye_identity_aliases
                  where alias_uuid = ${ga}) as alias_product`;
        assert(rows[0].state === "provisional" && rows[0].alias_product === gp,
               JSON.stringify(rows[0]));
      }

      // Rollback gruppo se alias in conflitto con alias centrale esistente:
      // niente product orfano/alias/change log, outcome coerenti e stabili.
      const rollbackProduct = uuid(), rollbackAlias = uuid();
      const rollbackEvents = [
        event("product", rollbackProduct, {
          product_uuid: rollbackProduct,
          canonical_name: `Prodotto rollback ${rollbackProduct.slice(0, 8)}`,
          normalized_name: `prodotto rollback ${rollbackProduct.slice(0, 8)}`,
          status: "active", identity_state: "provisional",
          referenced_by_confirmed: true,
        }),
        event("alias", rollbackAlias, {
          alias_uuid: rollbackAlias, product_uuid: rollbackProduct, scope: "global",
          description: aliasEvent.payload.description,
          normalized: aliasEvent.payload.normalized,
          status: "confirmed", method: "human", decided_by: "admin",
        }),
      ];
      const rollbackPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: rollbackEvents,
      });
      assert(rollbackPush.body.conflict === 2 && rollbackPush.body.accepted === 0,
             JSON.stringify(rollbackPush.body));
      assert(rollbackPush.body.results[0].code ===
             "product_reference_provenance_unverified" &&
             rollbackPush.body.results[0].conflict_id >= 1);
      const assertGroupRolledBack = async (gp: string, ga: string,
                                           evts: any[], results: any[]) => {
        const rows = await sql`
          select (select count(*)::int from eye_supremo.eye_identity_products
                  where product_uuid = ${gp}) as products,
                 (select count(*)::int from eye_supremo.eye_identity_aliases
                  where alias_uuid = ${ga}) as aliases,
                 (select count(*)::int from eye_supremo.eye_identity_changes
                  where event_uuid in (${evts[0].event_uuid}, ${evts[1].event_uuid})) as changes`;
        assert(rows[0].products === 0 && rows[0].aliases === 0 && rows[0].changes === 0,
               `Gruppo non rollbackato: ${JSON.stringify(rows[0])}`);
        const stored = await sql`
          select event_uuid, status, code, conflict_id
          from eye_supremo.eye_identity_event_outcomes
          where event_uuid in (${evts[0].event_uuid}, ${evts[1].event_uuid})
          order by device_counter`;
        assert(stored.length === 2, JSON.stringify(stored));
        stored.forEach((row: any, i: number) => {
          assert(row.status === results[i].status && row.code === results[i].code &&
                 (row.conflict_id === null ||
                  Number(row.conflict_id) === results[i].conflict_id),
                 `Outcome gruppo incoerente: ${JSON.stringify({ row, result: results[i] })}`);
        });
      };
      await assertGroupRolledBack(rollbackProduct, rollbackAlias,
                                  rollbackEvents, rollbackPush.body.results);
      const rollbackReplay = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: rollbackEvents,
      });
      assert(rollbackReplay.body.conflict === 2, JSON.stringify(rollbackReplay.body));
      rollbackReplay.body.results.forEach((r: any, i: number) => {
        const first = rollbackPush.body.results[i];
        assert(r.status === first.status && r.code === first.code &&
               r.conflict_id === first.conflict_id,
               `Replay rollback instabile: ${JSON.stringify({ first, r })}`);
      });
      await assertGroupRolledBack(rollbackProduct, rollbackAlias,
                                  rollbackEvents, rollbackPush.body.results);

      // C4: il merge non è più sospeso a priori. Un prodotto nato merged
      // viene applicato; l'alias confermato che lo referenzia va in
      // conflitto (target merged) e non viene applicato: niente orfani.
      const rejectedProduct = uuid(), rejectedAlias = uuid();
      const rejectedEvents = [
        event("product", rejectedProduct, {
          product_uuid: rejectedProduct,
          canonical_name: `Prodotto merge ${rejectedProduct.slice(0, 8)}`,
          normalized_name: `prodotto merge ${rejectedProduct.slice(0, 8)}`,
          status: "merged", merged_into_uuid: product,
          identity_state: "provisional", referenced_by_confirmed: true,
        }, { change_type: "merge" }),
        event("alias", rejectedAlias, {
          alias_uuid: rejectedAlias, product_uuid: rejectedProduct, scope: "global",
          description: `MERGE INVENTATA ${rejectedAlias.slice(0, 8)}`,
          normalized: `merge inventata ${rejectedAlias.slice(0, 8)}`,
          status: "confirmed", method: "legacy_group", decided_by: "admin",
        }),
      ];
      const rejectedGroup = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: rejectedEvents,
      });
      assert(rejectedGroup.body.results[0].status === "accepted",
             JSON.stringify(rejectedGroup.body));
      assert(rejectedGroup.body.results[1].status === "conflict" &&
             rejectedGroup.body.results[1].conflict_id >= 1,
             JSON.stringify(rejectedGroup.body));
      const mergeRows = await sql`
        select (select status from eye_supremo.eye_identity_products
                where product_uuid = ${rejectedProduct}) as product_status,
               (select count(*)::int from eye_supremo.eye_identity_aliases
                where alias_uuid = ${rejectedAlias}) as aliases`;
      assert(mergeRows[0].product_status === "merged" &&
             mergeRows[0].aliases === 0,
             `Merge C4 incoerente: ${JSON.stringify(mergeRows[0])}`);

      // Union-find multi-prodotto: decisione referente di due provisional.
      const multiA = uuid(), multiB = uuid(), multiDecision = uuid();
      const multiPush = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [
          event("product", multiA, { product_uuid: multiA,
            canonical_name: `Multi A ${multiA.slice(0, 8)}`, normalized_name: `multi a ${multiA.slice(0, 8)}`,
            status: "active", identity_state: "provisional", referenced_by_confirmed: true }),
          event("product", multiB, { product_uuid: multiB,
            canonical_name: `Multi B ${multiB.slice(0, 8)}`, normalized_name: `multi b ${multiB.slice(0, 8)}`,
            status: "active", identity_state: "provisional", referenced_by_confirmed: true }),
          event("decision", multiDecision, { decision_uuid: multiDecision,
            action: "mark_variants", actor: "admin", product_uuid: multiA,
            related_product_uuid: multiB, source_key: hash(),
            idempotency_key: `multi-${multiDecision.slice(0, 8)}` }),
        ],
      });
      assert(multiPush.body.accepted === 3, JSON.stringify(multiPush.body));

      // Referente separato: conflict recuperabile, stessi eventi con
      // counter nuovi insieme accettati (outcome append-only per tentativo).
      const sepProduct = uuid(), sepAlias = uuid();
      const sepAliasEvent = event("alias", sepAlias, {
        alias_uuid: sepAlias, product_uuid: sepProduct, scope: "global",
        description: `SEPARATO ${sepAlias.slice(0, 8)}`,
        normalized: `separato ${sepAlias.slice(0, 8)}`, status: "confirmed",
        method: "human", decided_by: "admin" });
      const sepFirst = await request({ action: "identity_push",
        contract_version: "identity-sync-v1", device_id: device, events: [sepAliasEvent] });
      assert(sepFirst.body.conflict === 1, JSON.stringify(sepFirst.body));
      const sepProductEvent = event("product", sepProduct, {
        product_uuid: sepProduct, canonical_name: `Separato ${sepProduct.slice(0, 8)}`,
        normalized_name: `separato ${sepProduct.slice(0, 8)}`, status: "active",
        identity_state: "provisional", referenced_by_confirmed: true });
      const sepRetryAlias = { ...sepAliasEvent, device_counter: ++counter };
      const sepTogether = await request({ action: "identity_push",
        contract_version: "identity-sync-v1", device_id: device,
        events: [sepProductEvent, sepRetryAlias] });
      assert(sepTogether.body.accepted === 2, JSON.stringify(sepTogether.body));

      // State-machine: archived/terminale non risorge senza decisione C4.
      const archiveProduct = uuid();
      const archivePayload = (status: string) => ({
        product_uuid: archiveProduct,
        canonical_name: `Prodotto archivio ${archiveProduct.slice(0, 8)}`,
        normalized_name: `prodotto archivio ${archiveProduct.slice(0, 8)}`,
        status, identity_state: "confirmed",
      });
      await request({ action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("product", archiveProduct, archivePayload("active"))] });
      const archived = await request({ action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("product", archiveProduct, archivePayload("archived"),
                       { base_revision: 1, change_type: "archive" })] });
      assert(archived.body.accepted === 1, JSON.stringify(archived.body));
      const resurrect = await request({ action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("product", archiveProduct, archivePayload("active"), { base_revision: 2 })] });
      assert(resurrect.body.conflict === 1 &&
             resurrect.body.results[0].code === "product_unarchive_suspended_until_c4",
             JSON.stringify(resurrect.body));
      const aliasTerminal = await request({ action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("alias", aliasJan, { ...temporalBase, alias_uuid: aliasJan,
          product_uuid: product, status: "superseded",
          valid_from: "2026-01-01", valid_to: "2026-01-31" }, { base_revision: 1 })] });
      assert(aliasTerminal.body.accepted === 1, JSON.stringify(aliasTerminal.body));
      const aliasResurrect = await request({ action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("alias", aliasJan, { ...temporalBase, alias_uuid: aliasJan,
          product_uuid: product, valid_from: "2026-01-01", valid_to: "2026-01-31" },
          { base_revision: 2 })] });
      assert(aliasResurrect.body.conflict === 1 &&
             aliasResurrect.body.results[0].code ===
               "alias_terminal_resurrection_suspended_until_c4",
             JSON.stringify(aliasResurrect.body));


      // --- Verifica successiva: UUID case, gruppo DB error, recoverable,
      // bootstrap seed. IP inventati distinti per non colpire il rate
      // limit per ip|username|action gia esercitato sopra.
      let freshIp = 0;
      const requestFresh = async (body: Record<string, unknown>) => {
        freshIp += 1;
        const deviceId = typeof body.device_id === "string"
          ? body.device_id.toLowerCase() : "";
        const withSecret = "device_secret" in body || !secretByDevice.has(deviceId)
          ? body : { ...body, device_secret: secretByDevice.get(deviceId) };
        const response = await fetch("http://127.0.0.1:18873", {
          method: "POST",
          headers: { "Content-Type": "application/json",
                     "X-Forwarded-For": `10.99.${Math.floor(freshIp / 250)}.${freshIp % 250 + 1}` },
          body: JSON.stringify({ username: "admin", pin: "654321", ...withSecret }),
        });
        return { status: response.status, body: await response.json() };
      };
      const provisionalPair = (label: string, upper: "mixed" | "all") => {
        const gp = uuid(), ga = uuid();
        const pEvent = event("product",
          upper === "all" ? gp.toUpperCase() : gp.toUpperCase(), {
            product_uuid: gp.toUpperCase(),
            canonical_name: `Prodotto ${label} ${gp.slice(0, 8)}`,
            normalized_name: `prodotto ${label} ${gp.slice(0, 8)}`,
            status: "active", identity_state: "provisional",
            referenced_by_confirmed: true,
          });
        (pEvent as any).event_uuid = String(pEvent.event_uuid).toUpperCase();
        (pEvent as any).device_id = device.toUpperCase();
        const aEvent = event("alias", upper === "all" ? ga.toUpperCase() : ga, {
          alias_uuid: ga.toUpperCase(),
          product_uuid: upper === "all" ? gp.toUpperCase() : gp,
          scope: "global", description: `${label.toUpperCase()} ${ga.slice(0, 8)}`,
          normalized: `${label} ${ga.slice(0, 8)}`, status: "confirmed",
          method: "human", decided_by: "admin",
        });
        if (upper === "all") {
          (aEvent as any).event_uuid = String(aEvent.event_uuid).toUpperCase();
          (aEvent as any).device_id = device.toUpperCase();
        }
        return { gp, ga, events: [pEvent, aEvent] };
      };
      for (const [label, upper] of [["misto", "mixed"], ["maiuscolo", "all"]] as const) {
        const pair = provisionalPair(label, upper);
        const pushedUpper = await requestFresh({
          action: "identity_push", contract_version: "identity-sync-v1",
          device_id: device.toUpperCase(), device_secret: deviceSecret,
          events: pair.events,
        });
        assert(pushedUpper.body.accepted === 2, JSON.stringify(pushedUpper.body));
        // event_uuid risposta lowercase anche per input uppercase.
        pushedUpper.body.results.forEach((r: any, i: number) =>
          assert(r.event_uuid ===
                 String(pair.events[i].event_uuid).toLowerCase(),
                 JSON.stringify(r)));
        const rows = await sql`
          select (select identity_state from eye_supremo.eye_identity_products
                  where product_uuid = ${pair.gp}) as state,
                 (select product_uuid from eye_supremo.eye_identity_aliases
                  where alias_uuid = ${pair.ga}) as alias_product`;
        assert(rows[0].state === "provisional" && rows[0].alias_product === pair.gp,
               `Gruppo ${label} non persistito: ${JSON.stringify(rows[0])}`);
      }
      // Config uppercase su prodotto lowercase nello stesso batch.
      const cfgProduct = uuid();
      const cfgPush = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device,
        events: [
          event("product", cfgProduct, {
            product_uuid: cfgProduct,
            canonical_name: `Prodotto config ${cfgProduct.slice(0, 8)}`,
            normalized_name: `prodotto config ${cfgProduct.slice(0, 8)}`,
            status: "active", identity_state: "confirmed",
          }),
          event("config", cfgProduct.toUpperCase(), {
            product_uuid: cfgProduct.toUpperCase(), pieces_per_pack: 4,
            normalization_unit: "pz",
          }),
        ],
      });
      assert(cfgPush.body.accepted === 2, JSON.stringify(cfgPush.body));
      assert(Number((await sql`select pieces_per_pack from eye_supremo.eye_identity_product_configs
                         where product_uuid = ${cfgProduct}`)[0].pieces_per_pack) === 4);

      // C4: decisioni archive con riferimenti mixed-case non sono più
      // sospese: vengono accettate e gli effetti valutati nel merito.
      const suspProduct = uuid(), suspAlias = uuid();
      const suspPush = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device,
        events: [
          event("product", suspProduct, {
            product_uuid: suspProduct,
            canonical_name: `Prodotto sospeso ${suspProduct.slice(0, 8)}`,
            normalized_name: `prodotto sospeso ${suspProduct.slice(0, 8)}`,
            status: "active", identity_state: "confirmed",
          }),
          event("alias", suspAlias, {
            alias_uuid: suspAlias, product_uuid: product, scope: "global",
            description: `SOSPESA ${suspAlias.slice(0, 8)}`,
            normalized: `sospesa ${suspAlias.slice(0, 8)}`, status: "confirmed",
            method: "human", decided_by: "admin",
          }),
          event("decision", uuid(), {
            decision_uuid: uuid(), action: "archive", actor: "admin",
            product_uuid: suspProduct.toUpperCase(),
          }),
          event("decision", uuid(), {
            decision_uuid: uuid(), action: "archive", actor: "admin",
            product_uuid: product, alias_uuid: suspAlias.toUpperCase(),
          }),
        ].map((e) => e.entity_type === "decision"
          ? { ...e, entity_uuid: e.payload.decision_uuid } : e),
      });
      assert(suspPush.body.accepted === 4,
             JSON.stringify(suspPush.body));
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${suspProduct}`)[0].n === 1);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_aliases
                         where alias_uuid = ${suspAlias}`)[0].n === 1);

      // Transfer self con case diverso: rifiutato, primario invariato.
      const selfTransfer = await requestFresh({
        action: "identity_transfer_primary", contract_version: "identity-sync-v1",
        device_id: device, target_device_id: device.toUpperCase(),
        confirm_primary_transfer: true,
      });
      assert(selfTransfer.status === 422 &&
             selfTransfer.body.code === "device_management_invalid",
             JSON.stringify(selfTransfer.body));
      assert((await sql`select is_primary from eye_supremo.eye_identity_devices
                         where device_id = ${device}`)[0].is_primary === true);

      // Bootstrap seed incoerenti outcome/ledger: counterRejected senza
      // insert poison; evento successivo normale accettato.
      const seedProducts = [uuid(), uuid(), uuid(), uuid()];
      const seedEvents = seedProducts.map((sp) => event("product", sp, {
        product_uuid: sp,
        canonical_name: `Prodotto seed ${sp.slice(0, 8)}`,
        normalized_name: `prodotto seed ${sp.slice(0, 8)}`,
        status: "active", identity_state: "confirmed",
      }));
      await sql`insert into eye_supremo.eye_identity_event_outcomes(
          event_uuid, device_id, device_counter, event_hash, content_hash,
          status, code, actor)
        values (${uuid()}, ${device}, ${seedEvents[0].device_counter},
                ${"a".repeat(64)}, ${"b".repeat(64)}, 'rejected',
                'bootstrap_seed', 'admin')`;
      await sql`insert into eye_supremo.eye_identity_counter_ledger(
          device_id, device_counter, event_uuid, event_hash, actor)
        values (${device2}, ${seedEvents[1].device_counter},
                ${seedEvents[1].event_uuid}, ${"c".repeat(64)}, 'admin')`;
      await sql`insert into eye_supremo.eye_identity_event_outcomes(
          event_uuid, device_id, device_counter, event_hash, content_hash,
          status, code, actor)
        values (${seedEvents[2].event_uuid}, ${device2},
                ${seedEvents[2].device_counter}, ${"d".repeat(64)},
                ${"e".repeat(64)}, 'rejected', 'bootstrap_seed', 'admin')`;
      const seedPush = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: seedEvents,
      });
      assert(seedPush.status === 422 &&
             seedPush.body.results.slice(0, 3).every((r: any) =>
               r.status === "rejected" && r.code === "device_counter_reused") &&
             seedPush.body.results[3].status === "accepted",
             JSON.stringify(seedPush.body));
      for (let i = 0; i < 3; i++) {
        assert((await sql`select count(*)::int n from eye_supremo.eye_identity_counter_ledger
                           where device_id = ${device}
                             and device_counter = ${seedEvents[i].device_counter}`)[0].n === 0);
        assert((await sql`select count(*)::int n from eye_supremo.eye_identity_event_outcomes
                           where event_uuid = ${seedEvents[i].event_uuid}
                             and device_id = ${device}`)[0].n === 0);
        assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                           where product_uuid = ${seedProducts[i]}`)[0].n === 0);
      }
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${seedProducts[3]}`)[0].n === 1);

      // Gruppo referente con errore DB per membro (trigger inventato sul
      // solo DB di test): transiente 503 rollback totale; 23505/altro
      // classificati, sentinel rollback, fallback e outcome tutti membri.
      await sql.unsafe(`create or replace function eye_supremo.test_identity_boom()
        returns trigger language plpgsql as $$
        begin raise exception 'test db boom' using errcode = TG_ARGV[0]; end $$;`);
      await sql.unsafe(`do $$ declare r record; begin
        for r in select tgname, relname from pg_trigger t
          join pg_class c on c.oid = t.tgrelid
          join pg_namespace n on n.oid = c.relnamespace
          where n.nspname = 'eye_supremo' and tgname like 'test_identity_%'
        loop execute format('drop trigger if exists %I on eye_supremo.%I', r.tgname, r.relname); end loop;
      end $$;`);
      const boomOn = async (productUuid: string, errcode: string) => {
        await sql.unsafe(
          `create trigger test_identity_boom_${productUuid.slice(0, 8)}
           before insert on eye_supremo.eye_identity_products
           for each row when (new.product_uuid = '${productUuid}'::uuid)
           execute function eye_supremo.test_identity_boom('${errcode}')`);
      };
      const boomOff = async (productUuid: string) => {
        await sql.unsafe(
          `drop trigger if exists test_identity_boom_${productUuid.slice(0, 8)}
           on eye_supremo.eye_identity_products`);
      };
      const groupPair = (label: string) => {
        const gp = uuid(), ga = uuid();
        return { gp, ga, events: [
          event("product", gp, {
            product_uuid: gp,
            canonical_name: `Prodotto ${label} ${gp.slice(0, 8)}`,
            normalized_name: `prodotto ${label} ${gp.slice(0, 8)}`,
            status: "active", identity_state: "provisional",
            referenced_by_confirmed: true,
          }),
          event("alias", ga, {
            alias_uuid: ga, product_uuid: gp, scope: "global",
            description: `${label.toUpperCase()} ${ga.slice(0, 8)}`,
            normalized: `${label} ${ga.slice(0, 8)}`, status: "confirmed",
            method: "human", decided_by: "admin",
          }),
        ] };
      };
      const transientPair = groupPair("transiente");
      await boomOn(transientPair.gp, "40001");
      const transientPush = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: transientPair.events,
      });
      assert(transientPush.status === 503 &&
             transientPush.body.code === "temporarily_unavailable",
             JSON.stringify(transientPush.body));
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${transientPair.gp}`)[0].n === 0);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_event_outcomes
                         where event_uuid in (${transientPair.events[0].event_uuid},
                                               ${transientPair.events[1].event_uuid})`)[0].n === 0);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_counter_ledger
                         where event_uuid in (${transientPair.events[0].event_uuid},
                                               ${transientPair.events[1].event_uuid})`)[0].n === 0);
      await boomOff(transientPair.gp);
      const transientRetry = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: transientPair.events,
      });
      assert(transientRetry.body.accepted === 2, JSON.stringify(transientRetry.body));

      const uniquePair = groupPair("unico");
      const constraintPair = groupPair("vincolo");
      await boomOn(uniquePair.gp, "23505");
      await boomOn(constraintPair.gp, "23514");
      const dbErrorEvents = [...uniquePair.events, ...constraintPair.events];
      const dbErrorPush = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: dbErrorEvents,
      });
      // Nel gruppo il classifier assorbe l'errore DB del product; dopo
      // sentinel rollback il fallback singolo da provenance/referenced
      // (mai orfani, mai 500), outcome per tutti i membri.
      assert(dbErrorPush.status === 422 &&
             dbErrorPush.body.results[0].status === "conflict" &&
             dbErrorPush.body.results[0].code ===
               "product_reference_provenance_unverified" &&
             dbErrorPush.body.results[1].status === "conflict" &&
             dbErrorPush.body.results[1].code === "referenced_product_missing" &&
             dbErrorPush.body.results[2].status === "conflict" &&
             dbErrorPush.body.results[2].code ===
               "product_reference_provenance_unverified" &&
             dbErrorPush.body.results[3].status === "conflict" &&
             dbErrorPush.body.results[3].code === "referenced_product_missing",
             JSON.stringify(dbErrorPush.body));
      for (const pair of [uniquePair, constraintPair]) {
        assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                           where product_uuid = ${pair.gp}`)[0].n === 0);
        assert((await sql`select count(*)::int n from eye_supremo.eye_identity_aliases
                           where alias_uuid = ${pair.ga}`)[0].n === 0);
      }
      const dbOutcomes = await sql`
        select event_uuid, status, code, conflict_id
        from eye_supremo.eye_identity_event_outcomes
        where event_uuid = any(${dbErrorEvents.map((e) => e.event_uuid)}::uuid[])
        order by device_counter`;
      assert(dbOutcomes.length === 4, JSON.stringify(dbOutcomes));
      dbOutcomes.forEach((row: any, i: number) => {
        const result = dbErrorPush.body.results[i];
        assert(row.event_uuid === dbErrorEvents[i].event_uuid &&
               row.status === result.status && row.code === result.code &&
               (row.conflict_id === null ||
                Number(row.conflict_id) === result.conflict_id),
               `Outcome gruppo DB incoerente: ${JSON.stringify({ row, result })}`);
      });
      const dbErrorReplay = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: dbErrorEvents,
      });
      dbErrorReplay.body.results.forEach((r: any, i: number) => {
        const first = dbErrorPush.body.results[i];
        assert(r.status === first.status && r.code === first.code &&
               r.conflict_id === first.conflict_id,
               `Replay gruppo DB instabile: ${JSON.stringify({ first, r })}`);
      });
      await boomOff(uniquePair.gp);
      await boomOff(constraintPair.gp);
      const dbErrorRetry = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device,
        events: dbErrorEvents.map((e) => ({ ...e, device_counter: ++counter })),
      });
      assert(dbErrorRetry.body.accepted === 4, JSON.stringify(dbErrorRetry.body));

      // Singoli DB error: outcome db_unique_conflict/db_constraint:*
      // stabili al replay e recuperabili con counter nuovo.
      const boomAlias = async (aliasUuid: string, errcode: string) => {
        await sql.unsafe(
          `create trigger test_identity_boom_a_${aliasUuid.slice(0, 8)}
           before insert on eye_supremo.eye_identity_aliases
           for each row when (new.alias_uuid = '${aliasUuid}'::uuid)
           execute function eye_supremo.test_identity_boom('${errcode}')`);
      };
      const singleUniqueAlias = uuid(), singleConstraintAlias = uuid();
      const singleDbEvents = [
        event("alias", singleUniqueAlias, {
          alias_uuid: singleUniqueAlias, product_uuid: product, scope: "global",
          description: `DBUNICO ${singleUniqueAlias.slice(0, 8)}`,
          normalized: `dbunico ${singleUniqueAlias.slice(0, 8)}`,
          status: "confirmed", method: "human", decided_by: "admin",
        }),
        event("alias", singleConstraintAlias, {
          alias_uuid: singleConstraintAlias, product_uuid: product, scope: "global",
          description: `DBVINCOLO ${singleConstraintAlias.slice(0, 8)}`,
          normalized: `dbvincolo ${singleConstraintAlias.slice(0, 8)}`,
          status: "confirmed", method: "human", decided_by: "admin",
        }),
      ];
      await boomAlias(singleUniqueAlias, "23505");
      await boomAlias(singleConstraintAlias, "23514");
      const singleDbPush = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: singleDbEvents,
      });
      assert(singleDbPush.status === 422 &&
             singleDbPush.body.results[0].status === "conflict" &&
             singleDbPush.body.results[0].code === "db_unique_conflict" &&
             singleDbPush.body.results[0].conflict_id >= 1 &&
             singleDbPush.body.results[1].status === "rejected" &&
             singleDbPush.body.results[1].code === "db_constraint:23514",
             JSON.stringify(singleDbPush.body));
      const singleDbReplay = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: singleDbEvents,
      });
      singleDbReplay.body.results.forEach((r: any, i: number) => {
        const first = singleDbPush.body.results[i];
        assert(r.status === first.status && r.code === first.code &&
               r.conflict_id === first.conflict_id,
               `Replay DB singolo instabile: ${JSON.stringify({ first, r })}`);
      });
      await sql.unsafe(
        `drop trigger if exists test_identity_boom_a_${singleUniqueAlias.slice(0, 8)}
         on eye_supremo.eye_identity_aliases`);
      await sql.unsafe(
        `drop trigger if exists test_identity_boom_a_${singleConstraintAlias.slice(0, 8)}
         on eye_supremo.eye_identity_aliases`);
      await sql.unsafe(`drop function if exists eye_supremo.test_identity_boom()`);
      const singleDbRetry = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device,
        events: singleDbEvents.map((e) => ({ ...e, device_counter: ++counter })),
      });
      assert(singleDbRetry.body.accepted === 2, JSON.stringify(singleDbRetry.body));

      // Tabella recoverable nuovi codici rappresentativi: primo esito,
      // retry stesso contenuto counter nuovo riapplica (outcome append
      // per tentativo), accettato dove la condizione e correggibile.
      const aliasTerm = uuid(), relTerm = uuid();
      const aliasTermPayload = {
        alias_uuid: aliasTerm, product_uuid: product, scope: "global",
        description: `TERMINALE ${aliasTerm.slice(0, 8)}`,
        normalized: `terminale ${aliasTerm.slice(0, 8)}`, status: "confirmed",
        method: "human", decided_by: "admin",
      };
      const recoverableSetup = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device,
        events: [
          event("alias", aliasTerm, aliasTermPayload),
          event("relationship", relTerm, {
            relationship_uuid: relTerm, source_uuid: product,
            target_uuid: temporalProduct, relation_type: "variant_of",
            status: "confirmed", method: "human", decided_by: "admin",
          }),
        ],
      });
      assert(recoverableSetup.body.accepted === 2,
             JSON.stringify(recoverableSetup.body));
      const provisionalTrack = uuid(), provisionalUpgrade = uuid();
      const mergedSeed = uuid();
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status, identity_state, revision)
        values (${provisionalTrack}, ${`Track seed ${provisionalTrack.slice(0, 8)}`},
                ${`track seed ${provisionalTrack.slice(0, 8)}`}, 'active', 'provisional', 1),
               (${provisionalUpgrade}, ${`Upgrade seed ${provisionalUpgrade.slice(0, 8)}`},
                ${`upgrade seed ${provisionalUpgrade.slice(0, 8)}`}, 'active', 'provisional', 1)`;
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status, merged_into_uuid,
          identity_state, revision)
        values (${mergedSeed}, ${`Merge seed ${mergedSeed.slice(0, 8)}`},
                ${`merge seed ${mergedSeed.slice(0, 8)}`}, 'merged', ${product},
                'confirmed', 1)`;
      const baseUnknownProduct = uuid(), counterReusedProduct = uuid();
      const archiveAlias = uuid();
      const recoverableEvents = [
        event("product", archiveProduct, archivePayload("active"),
              { base_revision: 2 }),
        event("product", mergedSeed, {
          product_uuid: mergedSeed,
          canonical_name: `Merge seed ${mergedSeed.slice(0, 8)}`,
          normalized_name: `merge seed ${mergedSeed.slice(0, 8)}`,
          status: "active", identity_state: "confirmed",
        }, { base_revision: 1 }),
        event("alias", aliasJan, { ...temporalBase, alias_uuid: aliasJan,
          product_uuid: product, valid_from: "2026-01-01", valid_to: "2026-01-31" },
          { base_revision: 2 }),
        event("relationship", rel1, relPayload(rel1, product, product2),
              { base_revision: 2 }),
        event("tracking", provisionalTrack,
              { product_uuid: provisionalTrack, enabled: true }),
        event("product", provisionalUpgrade, {
          product_uuid: provisionalUpgrade,
          canonical_name: `Upgrade seed ${provisionalUpgrade.slice(0, 8)}`,
          normalized_name: `upgrade seed ${provisionalUpgrade.slice(0, 8)}`,
          status: "active", identity_state: "confirmed",
        }, { base_revision: 1 }),
        event("product", baseUnknownProduct, {
          product_uuid: baseUnknownProduct,
          canonical_name: `Base ignota ${baseUnknownProduct.slice(0, 8)}`,
          normalized_name: `base ignota ${baseUnknownProduct.slice(0, 8)}`,
          status: "active", identity_state: "confirmed",
        }, { base_revision: 5 }),
        event("alias", archiveAlias, {
          alias_uuid: archiveAlias, product_uuid: archiveProduct, scope: "global",
          description: `ARCHIVIO ${archiveAlias.slice(0, 8)}`,
          normalized: `archivio ${archiveAlias.slice(0, 8)}`, status: "confirmed",
          method: "human", decided_by: "admin",
        }),
        event("product", counterReusedProduct, {
          product_uuid: counterReusedProduct,
          canonical_name: `Counter riuso ${counterReusedProduct.slice(0, 8)}`,
          normalized_name: `counter riuso ${counterReusedProduct.slice(0, 8)}`,
          status: "active", identity_state: "confirmed",
        }),
        event("alias", aliasTerm,
              { ...aliasTermPayload, status: "superseded" }, { base_revision: 0 }),
        event("relationship", relTerm, {
          relationship_uuid: relTerm, source_uuid: product,
          target_uuid: temporalProduct, relation_type: "variant_of",
          status: "superseded", method: "human", decided_by: "admin",
        }, { base_revision: 0 }),
      ];
      // Change log seed con stesso device+counter di un altro evento:
      // outcome device_counter_reused recuperabile con counter nuovo.
      await sql`insert into eye_supremo.eye_identity_changes(
          event_uuid, entity_type, entity_uuid, revision, change_type, payload,
          actor, device_id, base_revision, device_counter)
        values (${uuid()}, 'product', ${uuid()}, 1, 'upsert', ${sql.json({})},
                'admin', ${device}, 0, ${recoverableEvents[8].device_counter})`;
      const recoverableCodes = [
        "product_unarchive_suspended_until_c4",
        "product_unmerge_suspended_until_c4",
        "alias_terminal_resurrection_suspended_until_c4",
        "relationship_terminal_resurrection_suspended_until_c4",
        "referenced_product_not_confirmed",
        "identity_state_upgrade_without_decision",
        "base_revision_unknown",
        "archive_vs_confirm",
        "device_counter_reused",
        "alias_terminal_without_base_revision",
        "relationship_terminal_without_base_revision",
      ];
      const recoverableFirst = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: recoverableEvents,
      });
      assert(JSON.stringify(recoverableFirst.body.results.map((r: any) => r.code)) ===
             JSON.stringify(recoverableCodes),
             JSON.stringify(recoverableFirst.body));
      const recoverableRetryEvents = recoverableEvents.map((e, i) => ({
        ...e, device_counter: ++counter,
        base_revision: i === 6 ? 0 : i >= 9 ? 1 : e.base_revision,
      }));
      const recoverableRetry = await requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: recoverableRetryEvents,
      });
      const retryCodes = recoverableCodes.map((code, i) =>
        [6, 8, 9, 10].includes(i) ? "accepted" : code);
      assert(JSON.stringify(recoverableRetry.body.results.map((r: any) => r.code)) ===
             JSON.stringify(retryCodes),
             JSON.stringify(recoverableRetry.body));
      const recoverableOutcomes = await sql`
        select event_uuid, count(*)::int as n
        from eye_supremo.eye_identity_event_outcomes
        where event_uuid = any(${recoverableEvents.map((e) => e.event_uuid)}::uuid[])
        group by event_uuid`;
      assert(recoverableOutcomes.length === recoverableEvents.length &&
             recoverableOutcomes.every((r: any) => r.n === 2),
             `Outcome recoverable non append per tentativo: ${JSON.stringify(recoverableOutcomes)}`);

      // Shadow: segreto errato/assente rifiutato; con segreto dry-run con
      // rollback, prodotto/ledger/outcome non persistiti.
      const shadowProduct = uuid();
      const shadowEvent = event("product", shadowProduct, {
        product_uuid: shadowProduct, canonical_name: `Prodotto shadow inventato ${shadowProduct.slice(0, 8)}`,
        normalized_name: `prodotto shadow inventato ${shadowProduct.slice(0, 8)}`,
        status: "active", identity_state: "confirmed",
      });
      for (const [secret, code] of [[wrongSecret, "device_secret_mismatch"],
                                    [null, "device_secret_required"]] as const) {
        const denied = await request({
          action: "identity_shadow_check", contract_version: "identity-sync-v1",
          device_id: device, device_secret: secret, events: [shadowEvent],
        });
        assert(denied.body.rejected === 1 && denied.body.results[0].code === code &&
               denied.body.dry_run === true && denied.body.persisted === false,
               JSON.stringify(denied.body));
      }
      const shadow = await request({
        action: "identity_shadow_check", contract_version: "identity-sync-v1",
        device_id: device, events: [shadowEvent],
      });
      assert(shadow.body.dry_run === true && shadow.body.persisted === false, JSON.stringify(shadow.body));
      assert(shadow.body.accepted === 1);
      const persisted = await sql`
        select count(*)::int n from eye_supremo.eye_identity_products
        where product_uuid = ${shadowProduct}`;
      assert(persisted[0].n === 0, "Shadow ha persistito");
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_event_outcomes
                         where event_uuid = ${shadowEvent.event_uuid}`)[0].n === 0);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_counter_ledger
                         where event_uuid = ${shadowEvent.event_uuid}`)[0].n === 0);
      // Shadow device ignoto con segreto: simulato in transazione, rollback
      // totale (nessuna riga device/prodotto resta).
      const shadowDevice = uuid(), shadowProduct2 = uuid();
      const shadowUnknown = await request({
        action: "identity_shadow_check", contract_version: "identity-sync-v1",
        device_id: shadowDevice, device_secret: fakeSecret("shadow-unknown"),
        events: [{ contract_version: "identity-sync-v1", event_uuid: uuid(),
                   device_id: shadowDevice, device_counter: 1, entity_type: "product",
                   entity_uuid: shadowProduct2, change_type: "upsert", base_revision: 0,
                   actor: "admin", occurred_at: "2026-12-15T10:00:00Z",
                   payload: { product_uuid: shadowProduct2,
                              canonical_name: `Prodotto shadow ignoto ${shadowProduct2.slice(0, 8)}`,
                              normalized_name: `prodotto shadow ignoto ${shadowProduct2.slice(0, 8)}`,
                              status: "active", identity_state: "confirmed" } }],
      });
      assert(shadowUnknown.body.accepted === 1 && shadowUnknown.body.persisted === false,
             JSON.stringify(shadowUnknown.body));
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_devices
                         where device_id = ${shadowDevice}`)[0].n === 0);
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${shadowProduct2}`)[0].n === 0);
      // Shadow legacy unbound: nessun auto-claim nemmeno in dry-run.
      const shadowUnbound = await request({
        action: "identity_shadow_check", contract_version: "identity-sync-v1",
        device_id: legacyDevices[1], device_secret: fakeSecret("legacy-claim"),
        events: [{ contract_version: "identity-sync-v1", event_uuid: uuid(),
                   device_id: legacyDevices[1], device_counter: 1,
                   entity_type: "tracking", entity_uuid: product, change_type: "upsert",
                   base_revision: 0, actor: "admin", occurred_at: "2026-12-15T10:00:00Z",
                   payload: { product_uuid: product, enabled: true } }],
      });
      assert(shadowUnbound.body.rejected === 1 &&
             shadowUnbound.body.results[0].code ===
               "device_identity_unbound_requires_manual_claim",
             JSON.stringify(shadowUnbound.body));

      // Dispositivo revocato: push rifiutato.
      await sql`update eye_supremo.eye_identity_devices set revoked_at = now()
                where device_id = ${device2}`;
      const revoked = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device2,
        events: [event("tracking", product, { product_uuid: product, enabled: true },
                       { device_id: device2 })],
      });
      assert(revoked.body.rejected === 1 && revoked.body.results[0].code === "device_revoked",
             JSON.stringify(revoked.body));


      // Gruppo provisional con referente + config/tracking/relationship:
      // i dipendenti non devono far rollbackare il gruppo.
      const provProduct = uuid(), provAlias = uuid(), provRel = uuid();
      const provGroup = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [
          event("product", provProduct, {
            product_uuid: provProduct,
            canonical_name: `Provvisorio inventato ${provProduct.slice(0, 8)}`,
            normalized_name: `provvisorio inventato ${provProduct.slice(0, 8)}`,
            status: "active", identity_state: "provisional",
            referenced_by_confirmed: true, source: "review_queue" }),
          event("alias", provAlias, {
            alias_uuid: provAlias, product_uuid: provProduct, scope: "global",
            description: `ALIAS PROVVISORIO ${provAlias.slice(0, 8)}`,
            normalized: `alias provvisorio ${provAlias.slice(0, 8)}`,
            status: "confirmed", method: "human", decided_by: "admin" }),
          event("config", provProduct, { product_uuid: provProduct, pieces_per_pack: 3 }),
          event("tracking", provProduct, { product_uuid: provProduct, enabled: true }),
          event("relationship", provRel, {
            relationship_uuid: provRel, source_uuid: provProduct,
            target_uuid: product, relation_type: "variant_of",
            status: "confirmed", method: "human", decided_by: "admin" }),
        ],
      });
      assert(provGroup.body.accepted === 5, JSON.stringify(provGroup.body));

      // Replay esatto con counter nuovo consuma il counter nel ledger:
      // un altro evento non può riusarlo.
      const replayCounter = ++counter;
      const replayNewCounter = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [{ ...events[0], device_counter: replayCounter }],
      });
      assert(replayNewCounter.body.duplicate === 1, JSON.stringify(replayNewCounter.body));
      assert((await sql`select count(*)::int n
        from eye_supremo.eye_identity_counter_ledger
        where device_id = ${device} and device_counter = ${replayCounter}`)[0].n === 1);
      const reuseReplayCounter = await request({
        action: "identity_push", contract_version: "identity-sync-v1", device_id: device,
        events: [event("tracking", product, { product_uuid: product, enabled: false },
                       { device_counter: replayCounter })],
      });
      assert(reuseReplayCounter.body.rejected === 1 &&
             ["device_counter_reused", "device_counter_not_monotonic"]
               .includes(reuseReplayCounter.body.results[0].code), JSON.stringify(reuseReplayCounter.body));


      // --- Verifica C2 403de67: referente centrale, closure backtracking,
      // barriera, replay, recoverable, ack, infra, seed, clash severity. ---
      await sql.unsafe(`do $$ declare r record; begin
        for r in select tgname, relname from pg_trigger t
          join pg_class c on c.oid = t.tgrelid
          join pg_namespace n on n.oid = c.relnamespace
          where n.nspname = 'eye_supremo' and tgname like 'test_identity_%'
        loop execute format('drop trigger if exists %I on eye_supremo.%I', r.tgname, r.relname); end loop;
      end $$;`);
      const pushFresh = (evts: any[]) => requestFresh({
        action: "identity_push", contract_version: "identity-sync-v1",
        device_id: device, events: evts,
      });
      const confirmedPayload = (id: string, label: string) => ({
        product_uuid: id,
        canonical_name: `${label} ${id.slice(0, 8)}`,
        normalized_name: `${label.toLowerCase()} ${id.slice(0, 8)}`,
        status: "active", identity_state: "confirmed",
      });
      const provisionalPayload = (id: string, label: string) => ({
        ...confirmedPayload(id, label), identity_state: "provisional",
        referenced_by_confirmed: true,
      });
      const globalAliasPayload = (id: string, productId: string, label: string,
                                  extra: Record<string, unknown> = {}) => ({
        alias_uuid: id, product_uuid: productId, scope: "global",
        description: `${label.toUpperCase()} ${id.slice(0, 8)}`,
        normalized: `${label.toLowerCase()} ${id.slice(0, 8)}`,
        status: "confirmed", method: "human", decided_by: "admin", ...extra,
      });

      // Referente centrale ackato: config/tracking/relationship separati,
      // replay P+A ackati + config nuova, decision ackata + config.
      const centralProv = uuid(), centralRefAlias = uuid();
      const centralPairEvents = [
        event("product", centralProv, provisionalPayload(centralProv, "Centrale provvisorio")),
        event("alias", centralRefAlias, globalAliasPayload(centralRefAlias, centralProv, "centrale referente")),
      ];
      assert((await pushFresh(centralPairEvents)).body.accepted === 2);
      const centralDependents = await pushFresh([
        event("config", centralProv, { product_uuid: centralProv, pieces_per_pack: 2 }),
        event("tracking", centralProv, { product_uuid: centralProv, enabled: true }),
      ]);
      assert(centralDependents.body.accepted === 2,
             JSON.stringify(centralDependents.body));
      const centralRel = uuid();
      const centralRelPush = await pushFresh([
        event("relationship", centralRel, {
          relationship_uuid: centralRel, source_uuid: centralProv,
          target_uuid: temporalProduct, relation_type: "not_same",
          status: "confirmed", method: "human", decided_by: "admin" }),
      ]);
      assert(centralRelPush.body.accepted === 1, JSON.stringify(centralRelPush.body));
      const replayPairConfig = await pushFresh([
        ...centralPairEvents,
        event("config", centralProv,
          { product_uuid: centralProv, pieces_per_pack: 5 }, { base_revision: 1 }),
      ]);
      assert(replayPairConfig.body.duplicate === 2 &&
             replayPairConfig.body.accepted === 1 &&
             replayPairConfig.body.last_acked_seq >=
               replayPairConfig.body.results[2].seq,
             JSON.stringify(replayPairConfig.body));
      const decisionProv = uuid(), decisionReferente = uuid();
      assert((await pushFresh([
        event("product", decisionProv, provisionalPayload(decisionProv, "Decisione provvisorio")),
        event("decision", decisionReferente, {
          decision_uuid: decisionReferente, action: "confirm_same", actor: "admin",
          product_uuid: decisionProv, source_key: hash(),
          idempotency_key: `referente-${decisionReferente.slice(0, 8)}` }),
      ])).body.accepted === 2);
      assert((await pushFresh([
        event("config", decisionProv, { product_uuid: decisionProv, pieces_per_pack: 7 }),
      ])).body.accepted === 1);
      // Config prima/dopo upgrade: evidenza centrale prima, confirmed dopo;
      // config con counter prima dell'upgrade nello stesso batch.
      const upgradeProv = uuid(), upgradeAlias = uuid();
      assert((await pushFresh([
        event("product", upgradeProv, provisionalPayload(upgradeProv, "Upgrade provvisorio")),
        event("alias", upgradeAlias, globalAliasPayload(upgradeAlias, upgradeProv, "upgrade referente")),
      ])).body.accepted === 2);
      assert((await pushFresh([
        event("config", upgradeProv, { product_uuid: upgradeProv, pieces_per_pack: 1 }),
      ])).body.accepted === 1);
      const configBeforeUpgrade = await pushFresh([
        event("config", upgradeProv,
          { product_uuid: upgradeProv, pieces_per_pack: 2 }, { base_revision: 1 }),
        event("product", upgradeProv,
          { ...confirmedPayload(upgradeProv, "Upgrade provvisorio") },
          { base_revision: 1 }),
      ]);
      assert(configBeforeUpgrade.body.accepted === 2,
             JSON.stringify(configBeforeUpgrade.body));
      assert((await pushFresh([
        event("config", upgradeProv,
          { product_uuid: upgradeProv, pieces_per_pack: 3 }, { base_revision: 2 }),
      ])).body.accepted === 1);
      // Nuovo alias+config senza prodotto: entrambi conflict, niente orfani.
      const missingProduct = uuid(), missingAlias = uuid();
      const missingPush = await pushFresh([
        event("alias", missingAlias, globalAliasPayload(missingAlias, missingProduct, "senza prodotto")),
        event("config", missingProduct, { product_uuid: missingProduct, pieces_per_pack: 1 }),
      ]);
      assert(missingPush.body.conflict === 2 &&
             missingPush.body.results.every((r: any) =>
               r.code === "referenced_product_missing"),
             JSON.stringify(missingPush.body));
      // Evidenza alias temporalmente scaduta non soddisfa config separata.
      const expiredProv = uuid(), expiredAlias = uuid();
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status, identity_state, revision)
        values (${expiredProv}, ${`Scaduto ${expiredProv.slice(0, 8)}`},
                ${`scaduto ${expiredProv.slice(0, 8)}`}, 'active', 'provisional', 1)`;
      await sql`insert into eye_supremo.eye_identity_aliases(
          alias_uuid, product_uuid, scope, description, normalized, status,
          method, decided_by, valid_from, valid_to, revision)
        values (${expiredAlias}, ${expiredProv}, 'global',
                ${`SCADUTO ${expiredAlias.slice(0, 8)}`},
                ${`scaduto ${expiredAlias.slice(0, 8)}`}, 'confirmed',
                'human', 'admin', '2019-01-01', '2020-01-01', 1)`;
      const expiredConfig = await pushFresh([
        event("config", expiredProv, { product_uuid: expiredProv, pieces_per_pack: 1 }),
      ]);
      assert(expiredConfig.body.results[0].code === "referenced_product_not_confirmed",
             JSON.stringify(expiredConfig.body));
      // Decision coherence: alias target diverso o rejected non conferma.
      const incoherentDecision = uuid(), incoherentDecision2 = uuid(), rejectedAliasSeed = uuid();
      await sql`insert into eye_supremo.eye_identity_aliases(
          alias_uuid, product_uuid, scope, description, normalized, status,
          method, decided_by, revision)
        values (${rejectedAliasSeed}, ${product}, 'global',
                ${`RIFIUTATO ${rejectedAliasSeed.slice(0, 8)}`},
                ${`rifiutato ${rejectedAliasSeed.slice(0, 8)}`}, 'rejected',
                'human', 'admin', 1)`;
      const incoherentPush = await pushFresh([
        event("decision", incoherentDecision, {
          decision_uuid: incoherentDecision, action: "confirm_same", actor: "admin",
          product_uuid: product, alias_uuid: centralRefAlias, source_key: hash() }),
        event("decision", incoherentDecision2, {
          decision_uuid: incoherentDecision2, action: "confirm_same", actor: "admin",
          product_uuid: product, alias_uuid: rejectedAliasSeed,
          source_key: hash() }),
      ]);
      assert(incoherentPush.body.results[0].code === "decision_alias_incoherent" &&
             incoherentPush.body.results[1].code === "decision_alias_incoherent",
             JSON.stringify(incoherentPush.body));

      // Closure backtracking: referente clash + alternativo valido +
      // dipendente fallito; core accettato, clash/config conflict separati.
      const btProduct = uuid(), btClashAlias = uuid(), btValidAlias = uuid();
      const btEvents = [
        event("product", btProduct, provisionalPayload(btProduct, "Backtracking provvisorio")),
        event("alias", btClashAlias, {
          alias_uuid: btClashAlias, product_uuid: btProduct, scope: "global",
          description: aliasEvent.payload.description,
          normalized: aliasEvent.payload.normalized,
          status: "confirmed", method: "human", decided_by: "admin" }),
        event("alias", btValidAlias, globalAliasPayload(btValidAlias, btProduct, "backtracking valido")),
        event("config", btProduct, { product_uuid: btProduct, pieces_per_pack: 9 },
              { base_revision: 5 }),
      ];
      const btPush = await pushFresh(btEvents);
      assert(btPush.body.results[0].status === "accepted" &&
             btPush.body.results[1].status === "conflict" &&
             btPush.body.results[2].status === "accepted" &&
             btPush.body.results[3].status === "conflict",
             JSON.stringify(btPush.body));
      // Prodotto senza referente non entra nel core di un altro.
      const coreProduct = uuid(), coreAlias = uuid(), noRefProduct = uuid(), noRefRel = uuid();
      const noRefPush = await pushFresh([
        event("product", coreProduct, provisionalPayload(coreProduct, "Core provvisorio")),
        event("alias", coreAlias, globalAliasPayload(coreAlias, coreProduct, "core referente")),
        event("product", noRefProduct, provisionalPayload(noRefProduct, "Senza referente")),
        event("relationship", noRefRel, {
          relationship_uuid: noRefRel, source_uuid: coreProduct,
          target_uuid: noRefProduct, relation_type: "variant_of",
          status: "confirmed", method: "human", decided_by: "admin" }),
      ]);
      assert(noRefPush.body.results[0].status === "accepted" &&
             noRefPush.body.results[1].status === "accepted" &&
             noRefPush.body.results[2].status === "conflict" &&
             noRefPush.body.results[3].status === "conflict",
             JSON.stringify(noRefPush.body));
      // Alias creato+superseded: terminale bloccato, mai provisional orfano.
      const orphanProduct = uuid(), orphanAlias = uuid();
      const orphanAliasPayload = globalAliasPayload(orphanAlias, orphanProduct, "orfano referente");
      const orphanPush = await pushFresh([
        event("product", orphanProduct, provisionalPayload(orphanProduct, "Orfano provvisorio")),
        event("alias", orphanAlias, orphanAliasPayload),
        event("alias", orphanAlias,
          { ...orphanAliasPayload, status: "superseded" }, { base_revision: 1 }),
      ]);
      assert(orphanPush.body.results[0].status === "accepted" &&
             orphanPush.body.results[1].status === "accepted" &&
             orphanPush.body.results[2].code === "alias_terminal_orphans_provisional",
             JSON.stringify(orphanPush.body));
      assert((await sql`select status from eye_supremo.eye_identity_aliases
                         where alias_uuid = ${orphanAlias}`)[0].status === "confirmed");
      // Retarget con referente alternativo: ammesso.
      const altProduct = uuid(), altAlias1 = uuid(), altAlias2 = uuid();
      const altPayload1 = globalAliasPayload(altAlias1, altProduct, "alternativo uno");
      assert((await pushFresh([
        event("product", altProduct, provisionalPayload(altProduct, "Alternativo provvisorio")),
        event("alias", altAlias1, altPayload1),
        event("alias", altAlias2, globalAliasPayload(altAlias2, altProduct, "alternativo due")),
      ])).body.accepted === 3);
      assert((await pushFresh([
        event("alias", altAlias1, { ...altPayload1, product_uuid: product },
              { base_revision: 1 }),
      ])).body.accepted === 1);

      // Verifica a370a6e: 1 clash tra 11 validi non avvelena il core;
      // ricerca polinomiale, niente backtracking 512 trial.
      const manyProduct = uuid();
      const manyEvents: any[] = [
        event("product", manyProduct,
              provisionalPayload(manyProduct, "Molti referenti"))];
      for (let i = 0; i < 11; i++) {
        const a = uuid();
        manyEvents.push(event("alias", a,
          globalAliasPayload(a, manyProduct, `referente valido ${i}`)));
      }
      const manyClash = uuid();
      manyEvents.push(event("alias", manyClash, {
        alias_uuid: manyClash, product_uuid: manyProduct, scope: "global",
        description: aliasEvent.payload.description,
        normalized: aliasEvent.payload.normalized, status: "confirmed",
        method: "human", decided_by: "admin" }));
      const manyStarted = Date.now();
      const manyPush = await pushFresh(manyEvents);
      assert(Date.now() - manyStarted < 4000,
             `Core referente troppo lento: ${Date.now() - manyStarted}ms`);
      assert(manyPush.body.accepted === 12 && manyPush.body.conflict === 1,
             JSON.stringify(manyPush.body));
      // >12 candidati: due provisional, due referenti validi, 11 clash.
      const pairA = uuid(), pairB = uuid(), pairAliasA = uuid(), pairAliasB = uuid();
      const pairEvents: any[] = [
        event("product", pairA, provisionalPayload(pairA, "Coppia A")),
        event("product", pairB, provisionalPayload(pairB, "Coppia B")),
        event("alias", pairAliasA, globalAliasPayload(pairAliasA, pairA, "coppia referente a")),
        event("alias", pairAliasB, globalAliasPayload(pairAliasB, pairB, "coppia referente b")),
      ];
      for (let i = 0; i < 11; i++) {
        const a = uuid();
        pairEvents.push(event("alias", a, {
          alias_uuid: a, product_uuid: i % 2 ? pairA : pairB, scope: "global",
          description: aliasEvent.payload.description,
          normalized: aliasEvent.payload.normalized, status: "confirmed",
          method: "human", decided_by: "admin" }));
      }
      const pairPush = await pushFresh(pairEvents);
      assert(pairPush.body.results.slice(0, 4)
               .every((r: any) => r.status === "accepted"),
             JSON.stringify(pairPush.body));
      // Archive causale con referente: chiusura terminale pre-C4, poi
      // alias terminale ammesso; archive provisional senza referente ok.
      const archProv = uuid(), archAlias = uuid();
      const archAliasPayload = globalAliasPayload(archAlias, archProv, "archivio referente");
      assert((await pushFresh([
        event("product", archProv, provisionalPayload(archProv, "Archivio provvisorio")),
        event("alias", archAlias, archAliasPayload),
      ])).body.accepted === 2);
      assert((await pushFresh([
        event("product", archProv,
              { ...provisionalPayload(archProv, "Archivio provvisorio"),
                status: "archived" }, { base_revision: 1, change_type: "archive" }),
      ])).body.accepted === 1);
      assert((await pushFresh([
        event("alias", archAlias, { ...archAliasPayload, status: "superseded" },
              { base_revision: 1 }),
      ])).body.accepted === 1);
      const archOrphan = uuid();
      assert((await pushFresh([
        event("product", archOrphan,
              { ...provisionalPayload(archOrphan, "Archivio orfano"),
                status: "archived" }, { change_type: "archive" }),
      ])).body.accepted === 1);
      // Prior seed senza ledger non consumano cap recoverable.
      const seedCapProduct = uuid();
      const seedCapEvent = event("config", seedCapProduct,
                             { product_uuid: seedCapProduct, pieces_per_pack: 3 });
      const seedCapDigests = await identityEventDigests(seedCapEvent as any);
      for (let i = 0; i < 7; i++) {
        await sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, actor)
          values (${seedCapEvent.event_uuid}, ${device}, ${900000 + i},
                  ${seedCapDigests.event}, ${seedCapDigests.content},
                  'conflict', 'referenced_product_missing', 'admin')`;
      }
      const seedCapPush = await pushFresh([seedCapEvent]);
      assert(seedCapPush.body.results[0].recoverable_attempts === 1 &&
             !seedCapPush.body.results[0].recoverable_cap_exceeded,
             JSON.stringify(seedCapPush.body));

      // C4: nessuna barriera undo_of nel batch: config e decisioni sono
      // valutati nel merito e l'undo di una decisione esistente è valido.
      const barrierDecisionEffect = uuid(), undoRoot = uuid();
      const barrierPush = await pushFresh([
        event("config", product, { product_uuid: product, pieces_per_pack: 44 },
              { base_revision: 1 }),
        event("decision", barrierDecisionEffect, {
          decision_uuid: barrierDecisionEffect, action: "confirm_same",
          actor: "admin", product_uuid: product, source_key: hash() }),
        event("decision", undoRoot, {
          decision_uuid: undoRoot, action: "undo", actor: "admin",
          undo_of_uuid: decision }, { change_type: "undo" }),
      ]);
      assert(barrierPush.body.results.every((r: any) => r.status === "accepted"),
             JSON.stringify(barrierPush.body));
      // Barriera conflict_id aperto, poi risolto: niente barriera da risolto.
      const btConflictId = btPush.body.results[1].conflict_id;
      const conflictBarrierDecision = uuid();
      const conflictBarrier = await pushFresh([
        event("config", btProduct, { product_uuid: btProduct, pieces_per_pack: 1 }),
        event("decision", conflictBarrierDecision, {
          decision_uuid: conflictBarrierDecision, action: "resolve_conflict",
          actor: "admin", conflict_id: btConflictId },
          { change_type: "conflict_resolved" }),
      ]);
      // C4: la resolve_conflict su conflitto aperto è accettata e lo
      // risolve a centrale; la config è valutata nel merito.
      assert(conflictBarrier.body.results[0].status === "accepted" &&
             conflictBarrier.body.results[1].status === "accepted",
             JSON.stringify(conflictBarrier.body));
      assert((await sql`select status from eye_supremo.eye_identity_conflicts
                         where conflict_id = ${btConflictId}`)[0].status ===
             "resolved");
      await sql`update eye_supremo.eye_identity_conflicts
                set status = 'resolved', resolved_at = now(), resolved_by = 'admin'
                where conflict_id = ${btConflictId}`;
      const resolvedBarrierDecision = uuid();
      const resolvedBarrier = await pushFresh([
        event("config", btProduct, { product_uuid: btProduct, pieces_per_pack: 1 }),
        event("decision", resolvedBarrierDecision, {
          decision_uuid: resolvedBarrierDecision, action: "resolve_conflict",
          actor: "admin", conflict_id: btConflictId },
          { change_type: "conflict_resolved" }),
      ]);
      // C4: una seconda resolve sullo stesso conflitto già risolto è
      // rifiutata fail-closed (conflict_not_open); config nel merito
      // (contenuto identico alla precedente: duplicate).
      assert(["accepted", "duplicate"].includes(
               resolvedBarrier.body.results[0].status) &&
             resolvedBarrier.body.results[1].code === "conflict_not_open",
             JSON.stringify(resolvedBarrier.body));
      // Root invalido senza dipendenza nota: nessuna barriera. Root
      // counterRejected con dipendenza nota: dipendente bloccato.
      const invalidRoot = uuid();
      const invalidBarrier = await pushFresh([
        event("decision", invalidRoot, {
          decision_uuid: invalidRoot, action: "archive", actor: "admin" }),
        event("config", temporalProduct,
          { product_uuid: temporalProduct, pieces_per_pack: 1 }),
      ]);
      assert(invalidBarrier.body.results[0].code === "decision_product_uuid_required" &&
             invalidBarrier.body.results[1].status === "accepted",
             JSON.stringify(invalidBarrier.body));
      const counterRootDecision = uuid();
      const counterRoot = event("decision", counterRootDecision, {
        decision_uuid: counterRootDecision, action: "archive", actor: "admin",
        product_uuid: cfgProduct });
      const counterBarrier = await pushFresh([
        { ...counterRoot, device_counter: events[0].device_counter },
        event("config", cfgProduct,
          { product_uuid: cfgProduct, pieces_per_pack: 5 }, { base_revision: 1 }),
      ]);
      assert(counterBarrier.body.results[0].status === "rejected" &&
             counterBarrier.body.results[0].code === "device_counter_reused" &&
             // C4: la config non è un effetto della decisione rifiutata:
             // viene valutata nel merito e accettata.
             counterBarrier.body.results[1].status === "accepted",
             JSON.stringify(counterBarrier.body));
      // C4: config indipendente e decisione merge nel merito.
      const mergeRoot = uuid();
      const mergeBarrier = await pushFresh([
        event("config", provProduct,
          { product_uuid: provProduct, pieces_per_pack: 8 }, { base_revision: 1 }),
        event("decision", mergeRoot, {
          decision_uuid: mergeRoot, action: "merge", actor: "admin",
          product_uuid: product, related_product_uuid: product2,
          alias_uuid: provAlias }),
      ]);
      // La config indipendente passa; la decisione merge che cita un
      // alias incoerente coi suoi prodotti resta fail-closed a centrale.
      assert(mergeBarrier.body.results[0].status === "accepted" &&
             mergeBarrier.body.results[1].code === "decision_alias_incoherent",
             JSON.stringify(mergeBarrier.body));

      // Verifica c9b38b7: prototipo action/summary mai accepted/throw.
      for (const action of ["toString", "constructor", "hasOwnProperty", "__proto__"]) {
        const protoDecision = uuid();
        const protoPush = await pushFresh([event("decision", protoDecision, {
          decision_uuid: protoDecision, action, actor: "admin",
          product_uuid: product, source_key: hash() })]);
        assert(protoPush.body.results[0].code === "decision_action_invalid",
               JSON.stringify(protoPush.body));
      }
      for (const summary of [{ toString: "testo libero" }, { constructor: "x" },
                             JSON.parse('{"__proto__":{"x":1}}')]) {
        const protoDecision = uuid();
        const protoPush = await pushFresh([event("decision", protoDecision, {
          decision_uuid: protoDecision, action: "confirm_same", actor: "admin",
          product_uuid: product, source_key: hash(), after_summary: summary })]);
        assert(protoPush.body.results[0].code === "decision_summary_invalid",
               JSON.stringify(protoPush.body));
      }
      // C4: prodotto merged nel merito: merge applicato, config sul
      // prodotto merged in conflitto, config sul target accettata.
      const mergedBarrier = await pushFresh([
        event("product", product, { ...productPayload, status: "merged",
          merged_into_uuid: product2 }, { base_revision: 1, change_type: "merge" }),
        event("config", product, { product_uuid: product, pieces_per_pack: 91 },
              { base_revision: 1 }),
        event("config", product2, { product_uuid: product2, pieces_per_pack: 92 }),
      ]);
      assert(mergedBarrier.body.results?.[0].status === "accepted" &&
             mergedBarrier.body.results?.[1].code === "archive_vs_confirm" &&
             mergedBarrier.body.results?.[2].status === "accepted",
             JSON.stringify(mergedBarrier.body));
      // Ripristino stato per i blocchi successivi: undo con decisione a
      // supporto (unmerge C4) rimette il prodotto attivo.
      const unmergeDecision = uuid();
      const unmergePush = await pushFresh([
        event("decision", unmergeDecision, {
          decision_uuid: unmergeDecision, action: "undo", actor: "admin",
          product_uuid: product, undo_of_uuid: decision },
          { change_type: "undo" }),
        event("product", product, { ...productPayload, status: "active" },
              { base_revision: 2 }),
      ]);
      assert(unmergePush.body.results?.every((r: any) => r.status === "accepted"),
             JSON.stringify(unmergePush.body));
      // Closure chain: merge P->Q, confirm P/R, config R tutti bloccati.
      const chainMerge = uuid(), chainConfirm = uuid();
      const chainBarrier = await pushFresh([
        event("decision", chainMerge, { decision_uuid: chainMerge,
          action: "merge", actor: "admin", product_uuid: product,
          related_product_uuid: product2, source_key: hash() }),
        event("decision", chainConfirm, { decision_uuid: chainConfirm,
          action: "confirm_same", actor: "admin", product_uuid: product,
          related_product_uuid: temporalProduct, source_key: hash() }),
        event("config", temporalProduct,
          { product_uuid: temporalProduct, pieces_per_pack: 93 }),
      ]);
      // C4: le due decisioni sono accettate nel merito; la config con
      // base_revision superata va in conflitto causale, non in barriera.
      assert(chainBarrier.body.results?.[0].status === "accepted" &&
             chainBarrier.body.results?.[1].status === "accepted" &&
             chainBarrier.body.results?.[2].code === "base_revision_divergent",
             JSON.stringify(chainBarrier.body));
      // Undo/resolve target assente: non resolved, config bloccata.
      const undoAbsent = uuid();
      const undoAbsentBarrier = await pushFresh([
        event("decision", undoAbsent, { decision_uuid: undoAbsent,
          action: "undo", actor: "admin", product_uuid: product,
          undo_of_uuid: uuid() }, { change_type: "undo" }),
        event("config", product, { product_uuid: product, pieces_per_pack: 94 },
              { base_revision: 1 }),
      ]);
      // C4: undo con target assente è fail-closed a centrale
      // (decision_reference_missing); la config va nel merito causale.
      assert(undoAbsentBarrier.body.results?.[0].code ===
               "decision_reference_missing" &&
             undoAbsentBarrier.body.results?.[1].code ===
               "base_revision_divergent",
             JSON.stringify(undoAbsentBarrier.body));
      const resolveAbsent = uuid();
      const resolveAbsentBarrier = await pushFresh([
        event("decision", resolveAbsent, { decision_uuid: resolveAbsent,
          action: "resolve_conflict", actor: "admin", product_uuid: product,
          conflict_id: 999999999 }, { change_type: "conflict_resolved" }),
        event("config", product, { product_uuid: product, pieces_per_pack: 95 },
              { base_revision: 1 }),
      ]);
      // C4: resolve su conflitto inesistente è rifiutata fail-closed
      // (conflict_not_open); la config va nel merito causale.
      assert(resolveAbsentBarrier.body.results?.[0].code ===
               "conflict_not_open" &&
             resolveAbsentBarrier.body.results?.[1].code ===
               "base_revision_divergent",
             JSON.stringify(resolveAbsentBarrier.body));
      // C4: la decisione archive è accettata; il suo replay è duplicate
      // stabile e la config nuova va nel merito causale.
      const replayRoot = uuid();
      const replayRootEvent = event("decision", replayRoot, {
        decision_uuid: replayRoot, action: "archive", actor: "admin",
        product_uuid: product, source_key: hash() });
      const replayFirst = await pushFresh([replayRootEvent]);
      assert(replayFirst.body.results[0].status === "accepted",
             JSON.stringify(replayFirst.body));
      const replayBarrier = await pushFresh([
        replayRootEvent,
        event("config", product, { product_uuid: product, pieces_per_pack: 96 },
              { base_revision: 1 }),
      ]);
      assert(replayBarrier.body.results?.[0].status === "duplicate" &&
             replayBarrier.body.results?.[1].code ===
               "base_revision_divergent",
             JSON.stringify(replayBarrier.body));

      // Replay duplicate_content/decision/idempotency stabili.
      // (C4: il contenuto corrente di provProduct è pieces 8, applicato
      // dal blocco merge sopra, non più bloccato come effetto.)
      const duplicateContentEvent = event("config", provProduct,
        { product_uuid: provProduct, pieces_per_pack: 8 });
      const duplicateContent = await pushFresh([duplicateContentEvent]);
      assert(duplicateContent.body.results[0].code === "duplicate_content" &&
             duplicateContent.body.results[0].seq > 0,
             JSON.stringify(duplicateContent.body));
      const duplicateContentReplay = await pushFresh([duplicateContentEvent]);
      assert(duplicateContentReplay.body.results[0].code === "duplicate_content" &&
             duplicateContentReplay.body.results[0].seq ===
               duplicateContent.body.results[0].seq,
             JSON.stringify(duplicateContentReplay.body));
      const idempotencyDecision = uuid();
      const idempotencyEvent = event("decision", idempotencyDecision, {
        ...(events[3] as any).payload, decision_uuid: idempotencyDecision });
      const idempotencyPush = await pushFresh([idempotencyEvent]);
      assert(idempotencyPush.body.results[0].code === "duplicate_idempotency_key",
             JSON.stringify(idempotencyPush.body));
      assert((await pushFresh([idempotencyEvent])).body.results[0].code ===
             "duplicate_idempotency_key");
      // Conflict risolto: replay stesso counter stabile, retry nuovo riapplica.
      const resolvedAlias = uuid();
      const resolvedAliasEvent = event("alias", resolvedAlias, {
        alias_uuid: resolvedAlias, product_uuid: product2, scope: "global",
        description: aliasEvent.payload.description,
        normalized: aliasEvent.payload.normalized,
        status: "confirmed", method: "human", decided_by: "admin" });
      const resolvedFirst = await pushFresh([resolvedAliasEvent]);
      assert(resolvedFirst.body.results[0].status === "conflict" &&
             resolvedFirst.body.results[0].conflict_id > 0,
             JSON.stringify(resolvedFirst.body));
      await sql`update eye_supremo.eye_identity_conflicts
                set status = 'resolved', resolved_at = now(), resolved_by = 'admin'
                where conflict_id = ${resolvedFirst.body.results[0].conflict_id}`;
      const resolvedReplay = await pushFresh([resolvedAliasEvent]);
      assert(resolvedReplay.body.results[0].status === "conflict" &&
             resolvedReplay.body.results[0].conflict_id ===
               resolvedFirst.body.results[0].conflict_id,
             JSON.stringify(resolvedReplay.body));
      assert((await pushFresh([
        event("alias", alias, { ...aliasEvent.payload, status: "superseded" },
              { base_revision: 1 }),
      ])).body.accepted === 1);
      const resolvedRetry = await pushFresh([
        { ...resolvedAliasEvent, device_counter: ++counter }]);
      assert(resolvedRetry.body.accepted === 1, JSON.stringify(resolvedRetry.body));
      // Conflict senza ID (openConflict fail dati): replay stabile, retry con ID.
      await sql.unsafe(`create or replace function eye_supremo.test_identity_boom()
        returns trigger language plpgsql as $$
        begin raise exception 'test db boom' using errcode = TG_ARGV[0]; end $$;`);
      await sql.unsafe(`create trigger test_identity_conflict_noid
        before insert on eye_supremo.eye_identity_conflicts
        for each row when (new.entity_key like '%noid%')
        execute function eye_supremo.test_identity_boom('23514')`);
      const noIdAlias = uuid();
      const noIdEvent = event("alias", noIdAlias, {
        alias_uuid: noIdAlias, product_uuid: product, scope: "global",
        description: `NOID ${btValidAlias.slice(0, 8)}`,
        normalized: `noid ${btValidAlias.slice(0, 8)}`,
        status: "confirmed", method: "human", decided_by: "admin" });
      // Rendi il normalized identico all'alias valido per forzare clash.
      (noIdEvent as any).payload.description =
        `BACKTRACKING VALIDO ${btValidAlias.slice(0, 8)}`;
      (noIdEvent as any).payload.normalized =
        `backtracking valido ${btValidAlias.slice(0, 8)}`;
      await sql.unsafe(`drop trigger if exists test_identity_conflict_noid
        on eye_supremo.eye_identity_conflicts`);
      await sql.unsafe(`create trigger test_identity_conflict_noid
        before insert on eye_supremo.eye_identity_conflicts
        for each row when (new.entity_key like '%backtracking valido%')
        execute function eye_supremo.test_identity_boom('23514')`);
      const noIdFirst = await pushFresh([noIdEvent]);
      assert(noIdFirst.body.results[0].status === "conflict" &&
             !noIdFirst.body.results[0].conflict_id,
             JSON.stringify(noIdFirst.body));
      const noIdReplay = await pushFresh([noIdEvent]);
      assert(noIdReplay.body.results[0].status === "conflict" &&
             !noIdReplay.body.results[0].conflict_id,
             JSON.stringify(noIdReplay.body));
      await sql.unsafe(`drop trigger if exists test_identity_conflict_noid
        on eye_supremo.eye_identity_conflicts`);
      const noIdRetry = await pushFresh([
        { ...noIdEvent, device_counter: ++counter }]);
      assert(noIdRetry.body.results[0].status === "conflict" &&
             noIdRetry.body.results[0].conflict_id > 0,
             JSON.stringify(noIdRetry.body));
      // Challenger evidence count/first/latest sullo stesso conflitto.
      const challengerAlias = uuid();
      const challengerPush = await pushFresh([
        event("alias", challengerAlias, {
          alias_uuid: challengerAlias, product_uuid: product2, scope: "global",
          description: (noIdEvent as any).payload.description,
          normalized: (noIdEvent as any).payload.normalized,
          status: "confirmed", method: "human", decided_by: "admin" }),
      ]);
      assert(challengerPush.body.results[0].conflict_id ===
             noIdRetry.body.results[0].conflict_id,
             JSON.stringify(challengerPush.body));
      const challengerRow = (await sql`
        select challenger from eye_supremo.eye_identity_conflicts
        where conflict_id = ${noIdRetry.body.results[0].conflict_id}`)[0];
      assert(challengerRow.challenger.challenger_count >= 2 &&
             challengerRow.challenger.first_challenger &&
             challengerRow.challenger.latest_challenger &&
             challengerRow.challenger.challengers.length >= 2,
             JSON.stringify(challengerRow.challenger));
      // Replay counter nuovo poi stesso counter; mismatch replay stabile.
      const replayCounter2 = ++counter;
      const replayAgain = { ...events[0], device_counter: replayCounter2 };
      assert((await pushFresh([replayAgain])).body.duplicate === 1);
      assert((await pushFresh([replayAgain])).body.duplicate === 1);
      const mismatchCounter = ++counter;
      const mismatchEvent = { ...events[0], device_counter: mismatchCounter,
        payload: { ...(events[0] as any).payload,
          canonical_name: `Mismatch ${product.slice(0, 8)}`,
          normalized_name: `mismatch ${product.slice(0, 8)}` } };
      assert((await pushFresh([mismatchEvent])).body.results[0].code ===
             "event_uuid_payload_mismatch");
      assert((await pushFresh([mismatchEvent])).body.results[0].code ===
             "event_uuid_payload_mismatch");
      // Hash semantico weak/referenced false-assente nel replay.
      const weakAlias = uuid();
      const weakEvent = event("alias", weakAlias, {
        alias_uuid: weakAlias, product_uuid: product, scope: "supplier",
        supplier_key: "01234567897", supplier_key_weak: false,
        description: `WEAKHASH ${weakAlias.slice(0, 8)}`,
        normalized: `weakhash ${weakAlias.slice(0, 8)}`,
        supplier_code: `WH-${weakAlias.slice(0, 8).toUpperCase()}`,
        supplier_code_normalized: `WH-${weakAlias.slice(0, 8).toUpperCase()}`,
        status: "confirmed", method: "human", decided_by: "admin" });
      assert((await pushFresh([weakEvent])).body.accepted === 1);
      const weakAbsentEvent = { ...weakEvent,
        payload: { ...(weakEvent as any).payload } };
      delete (weakAbsentEvent as any).payload.supplier_key_weak;
      assert((await pushFresh([weakAbsentEvent])).body.duplicate === 1);

      // Recoverable backoff/cap/retry_after.
      const recoverableAlias = uuid(), recoverableMissing = uuid();
      const recoverableEvent = event("alias", recoverableAlias,
        globalAliasPayload(recoverableAlias, recoverableMissing, "recoverable referente"));
      const recoverable1 = await pushFresh([recoverableEvent]);
      assert(recoverable1.body.results[0].recoverable_attempts === 1 &&
             recoverable1.body.results[0].retry_after_seconds === 0,
             JSON.stringify(recoverable1.body));
      const recoverable2 = await pushFresh([
        { ...recoverableEvent, device_counter: ++counter }]);
      assert(recoverable2.body.results[0].recoverable_attempts === 2 &&
             recoverable2.body.results[0].retry_after_seconds === 30,
             JSON.stringify(recoverable2.body));
      const recoverableBackoff = await pushFresh([
        { ...recoverableEvent, device_counter: ++counter }]);
      assert(recoverableBackoff.body.results[0].recoverable_attempts === 2 &&
             recoverableBackoff.body.results[0].retry_after_seconds > 0 &&
             recoverableBackoff.body.retry_after_seconds > 0,
             JSON.stringify(recoverableBackoff.body));
      assert((await sql`select count(*)::int n
        from eye_supremo.eye_identity_event_outcomes
        where event_uuid = ${recoverableEvent.event_uuid}`)[0].n === 2);
      const capAlias = uuid(), capMissing = uuid();
      const capEvent = event("alias", capAlias,
        globalAliasPayload(capAlias, capMissing, "cap referente"));
      for (let attempt = 0; attempt < 8; attempt++) {
        const seeded = { ...capEvent, device_counter: ++counter };
        const digests = await identityEventDigests(seeded as any);
        await sql`insert into eye_supremo.eye_identity_counter_ledger(
            device_id, device_counter, event_uuid, event_hash, actor)
          values (${device}, ${seeded.device_counter}, ${seeded.event_uuid},
                  ${digests.event}, 'admin')`;
        await sql`insert into eye_supremo.eye_identity_event_outcomes(
            event_uuid, device_id, device_counter, event_hash, content_hash,
            status, code, actor)
          values (${seeded.event_uuid}, ${device}, ${seeded.device_counter},
                  ${digests.event}, ${digests.content}, 'conflict',
                  'referenced_product_missing', 'admin')`;
      }
      const capPush = await pushFresh([{ ...capEvent, device_counter: ++counter }]);
      assert(capPush.body.results[0].recoverable_cap_exceeded === true &&
             capPush.body.results[0].recoverable_attempts === 8 &&
             capPush.body.results[0].retry_after_seconds === 3600,
             JSON.stringify(capPush.body));
      // Evidenza pertinente ravvicinata: precondizione ora soddisfatta,
      // retry con counter nuovo applica subito (niente backoff residuo).
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status, identity_state, revision)
        values (${capMissing}, 'Prodotto cap inventato', 'prodotto cap inventato',
                'active', 'confirmed', 1)`;
      const capEvidencePush = await pushFresh([
        { ...capEvent, device_counter: ++counter }]);
      assert(capEvidencePush.body.results[0].status === "accepted" &&
             !capEvidencePush.body.results[0].recoverable_cap_exceeded &&
             !capEvidencePush.body.results[0].retry_after_seconds,
             JSON.stringify(capEvidencePush.body));

      // Duplicate cap globale batch + truncated; ack complete false.
      const duplicateSeedIds = Array.from({ length: 25 }, () => uuid());
      for (const seedId of duplicateSeedIds) {
        await sql`insert into eye_supremo.eye_identity_products(
            product_uuid, canonical_name, normalized_name, status, identity_state, revision)
          values (${seedId}, ${`Duplicato globale ${seedId.slice(0, 8)}`},
                  'duplicato globale verifica', 'active', 'confirmed', 1)`;
      }
      const duplicateA = uuid(), duplicateB = uuid();
      const duplicatePayload = (id: string) => ({
        product_uuid: id, canonical_name: "Duplicato globale verifica",
        normalized_name: "duplicato globale verifica",
        status: "active", identity_state: "confirmed" });
      const duplicateCapPush = await pushFresh([
        event("product", duplicateA, duplicatePayload(duplicateA)),
        event("product", duplicateB, duplicatePayload(duplicateB)),
      ]);
      assert(duplicateCapPush.body.results[0].duplicate_candidate_count === 20 &&
             duplicateCapPush.body.results[0].conflict_id > 0 &&
             duplicateCapPush.body.results[1].duplicate_candidate_count === 0 &&
             duplicateCapPush.body.results[1].duplicate_candidates_truncated === true &&
             duplicateCapPush.body.duplicate_candidates_truncated === true &&
             duplicateCapPush.body.ok === false,
             JSON.stringify(duplicateCapPush.body));
      const duplicateConflicts = await sql`
        select count(*)::int n from eye_supremo.eye_identity_conflicts
        where conflict_type = 'duplicate_product_candidate'
          and (entity_key like ${`%${duplicateA}%`}
               or entity_key like ${`%${duplicateB}%`})`;
      assert(duplicateConflicts[0].n === 20, JSON.stringify(duplicateConflicts));
      // Ack seq precomputed + last_acked_seq risposta; conflict_id blocca ack.
      await sql`update eye_supremo.eye_identity_devices
                set last_acked_seq = 0 where device_id = ${device}`;
      const ackReplay = await pushFresh([events[0]]);
      assert(ackReplay.body.duplicate === 1 &&
             ackReplay.body.last_acked_seq === ackReplay.body.results[0].seq,
             JSON.stringify(ackReplay.body));
      const duplicateC = uuid();
      const ackBlocked = await pushFresh([
        event("product", duplicateC, duplicatePayload(duplicateC))]);
      assert(ackBlocked.body.results[0].conflict_id > 0 &&
             ackBlocked.body.last_acked_seq === ackReplay.body.last_acked_seq,
             JSON.stringify(ackBlocked.body));

      // DB infra classifier: privilegi/schema/unknown 503 senza outcome.
      const infraAlias = uuid();
      const infraEvent = event("alias", infraAlias,
        globalAliasPayload(infraAlias, product, "infra referente"));
      await sql.unsafe(`create trigger test_identity_infra_${infraAlias.slice(0, 8)}
        before insert on eye_supremo.eye_identity_aliases
        for each row when (new.alias_uuid = '${infraAlias}'::uuid)
        execute function eye_supremo.test_identity_boom('42501')`);
      const infraResponse = await fetch("http://127.0.0.1:18873", {
        method: "POST",
        headers: { "Content-Type": "application/json",
                   "X-Forwarded-For": "10.99.250.1" },
        body: JSON.stringify({ username: "admin", pin: "654321",
          action: "identity_push", contract_version: "identity-sync-v1",
          device_id: device, device_secret: deviceSecret, events: [infraEvent] }),
      });
      const infraBody = await infraResponse.json();
      assert(infraResponse.status === 503 &&
             infraBody.code === "temporarily_unavailable" &&
             infraResponse.headers.get("retry-after") === "5",
             JSON.stringify(infraBody));
      assert((await sql`select count(*)::int n
        from eye_supremo.eye_identity_event_outcomes
        where event_uuid = ${infraEvent.event_uuid}`)[0].n === 0);
      assert((await sql`select count(*)::int n
        from eye_supremo.eye_identity_counter_ledger
        where event_uuid = ${infraEvent.event_uuid}`)[0].n === 0);
      await sql.unsafe(`drop trigger if exists test_identity_infra_${infraAlias.slice(0, 8)}
        on eye_supremo.eye_identity_aliases`);
      // Flush outcome inserted count: trigger che salta insert -> rollback 503.
      const flushProduct = uuid();
      const flushEvent = event("product", flushProduct,
        confirmedPayload(flushProduct, "Flush prodotto"));
      await sql.unsafe(`create or replace function eye_supremo.test_identity_skip_outcome()
        returns trigger language plpgsql as $$ begin return null; end $$;`);
      await sql.unsafe(`create trigger test_identity_skip_outcome_trigger
        before insert on eye_supremo.eye_identity_event_outcomes
        for each row when (new.event_uuid = '${flushEvent.event_uuid}'::uuid)
        execute function eye_supremo.test_identity_skip_outcome()`);
      const flushPush = await pushFresh([flushEvent]);
      assert(flushPush.status === 503 &&
             flushPush.body.code === "temporarily_unavailable",
             JSON.stringify(flushPush.body));
      assert((await sql`select count(*)::int n from eye_supremo.eye_identity_products
                         where product_uuid = ${flushProduct}`)[0].n === 0);
      await sql.unsafe(`drop trigger if exists test_identity_skip_outcome_trigger
        on eye_supremo.eye_identity_event_outcomes`);
      await sql.unsafe(`drop function if exists eye_supremo.test_identity_skip_outcome()`);
      await sql.unsafe(`drop function if exists eye_supremo.test_identity_boom()`);

      // Seed coherence outcome/change/conflict/ledger hash/actor.
      const seedAcceptedProduct = uuid();
      const seedAcceptedEvent = event("product", seedAcceptedProduct,
        confirmedPayload(seedAcceptedProduct, "Seed accepted"));
      const seedAcceptedDigests = await identityEventDigests(seedAcceptedEvent as any);
      await sql`insert into eye_supremo.eye_identity_counter_ledger(
          device_id, device_counter, event_uuid, event_hash, actor)
        values (${device}, ${seedAcceptedEvent.device_counter},
                ${seedAcceptedEvent.event_uuid}, ${seedAcceptedDigests.event}, 'admin')`;
      await sql`insert into eye_supremo.eye_identity_event_outcomes(
          event_uuid, device_id, device_counter, event_hash, content_hash,
          status, code, seq, revision, actor)
        values (${seedAcceptedEvent.event_uuid}, ${device},
                ${seedAcceptedEvent.device_counter}, ${seedAcceptedDigests.event},
                ${seedAcceptedDigests.content}, 'accepted', 'accepted',
                ${pushed.body.results[0].seq}, 1, 'admin')`;
      const seedAcceptedPush = await pushFresh([seedAcceptedEvent]);
      assert(seedAcceptedPush.body.results[0].code === "device_counter_reused",
             JSON.stringify(seedAcceptedPush.body));
      const seedLedgerProduct = uuid();
      const seedLedgerEvent = event("product", seedLedgerProduct,
        confirmedPayload(seedLedgerProduct, "Seed ledger"));
      await sql`insert into eye_supremo.eye_identity_counter_ledger(
          device_id, device_counter, event_uuid, event_hash, actor)
        values (${device}, ${seedLedgerEvent.device_counter},
                ${seedLedgerEvent.event_uuid}, ${"f".repeat(64)}, 'admin')`;
      assert((await pushFresh([seedLedgerEvent])).body.results[0].code ===
             "device_counter_reused");
      const seedConflictAlias = uuid();
      const seedConflictEvent = event("alias", seedConflictAlias,
        globalAliasPayload(seedConflictAlias, product, "seed conflitto"));
      const seedConflictDigests = await identityEventDigests(seedConflictEvent as any);
      const seedConflict = await sql`
        insert into eye_supremo.eye_identity_conflicts(
          conflict_type, entity_type, entity_key, incumbent, challenger)
        values ('alias_target_divergent', 'alias',
                ${`seed-unrelated-${seedConflictAlias.slice(0, 8)}`},
                ${sql.json({ alias_uuid: uuid() })},
                ${sql.json({ entity_type: "alias", entity_uuid: uuid(),
                             device_id: device, actor: "admin", payload: {} })})
        returning conflict_id`;
      await sql`insert into eye_supremo.eye_identity_counter_ledger(
          device_id, device_counter, event_uuid, event_hash, actor)
        values (${device}, ${seedConflictEvent.device_counter},
                ${seedConflictEvent.event_uuid}, ${seedConflictDigests.event}, 'admin')`;
      await sql`insert into eye_supremo.eye_identity_event_outcomes(
          event_uuid, device_id, device_counter, event_hash, content_hash,
          status, code, conflict_id, actor)
        values (${seedConflictEvent.event_uuid}, ${device},
                ${seedConflictEvent.device_counter}, ${seedConflictDigests.event},
                ${seedConflictDigests.content}, 'conflict',
                'alias_target_divergent', ${seedConflict[0].conflict_id}, 'admin')`;
      assert((await pushFresh([seedConflictEvent])).body.results[0].code ===
             "device_counter_reused");
      const seedActorProduct = uuid();
      const seedActorEvent = event("product", seedActorProduct,
        confirmedPayload(seedActorProduct, "Seed actor"));
      const seedActorDigests = await identityEventDigests(seedActorEvent as any);
      await sql`insert into eye_supremo.eye_identity_counter_ledger(
          device_id, device_counter, event_uuid, event_hash, actor)
        values (${device}, ${seedActorEvent.device_counter},
                ${seedActorEvent.event_uuid}, ${seedActorDigests.event}, 'altro')`;
      await sql`insert into eye_supremo.eye_identity_event_outcomes(
          event_uuid, device_id, device_counter, event_hash, content_hash,
          status, code, actor)
        values (${seedActorEvent.event_uuid}, ${device},
                ${seedActorEvent.device_counter}, ${seedActorDigests.event},
                ${seedActorDigests.content}, 'rejected', 'bootstrap_seed', 'altro')`;
      assert((await pushFresh([seedActorEvent])).body.results[0].code ===
             "event_uuid_payload_mismatch");

      // Clash severity multi-evidenza alias/relationship.
      const severityA = uuid(), severityB = uuid();
      for (const seedId of [severityA, severityB]) {
        await sql`insert into eye_supremo.eye_identity_products(
            product_uuid, canonical_name, normalized_name, status, identity_state, revision)
          values (${seedId}, ${`Severita ${seedId.slice(0, 8)}`},
                  ${`severita ${seedId.slice(0, 8)}`}, 'active', 'confirmed', 1)`;
        const seedAlias = uuid();
        await sql`insert into eye_supremo.eye_identity_aliases(
            alias_uuid, product_uuid, scope, supplier_key, supplier_key_weak,
            description, normalized, supplier_code, supplier_code_normalized,
            status, method, decided_by, revision)
          values (${seedAlias}, ${seedId}, 'supplier', '01234567897', false,
                  'SEVERITA VERIFICA', 'severita verifica', 'SEV-1', 'SEV-1',
                  'confirmed', 'human', 'admin', 1)`;
      }
      const severityAlias = uuid();
      const severityPush = await pushFresh([
        event("alias", severityAlias, {
          alias_uuid: severityAlias, product_uuid: severityA, scope: "supplier",
          supplier_key: "01234567897", supplier_key_weak: false,
          description: "SEVERITA VERIFICA", normalized: "severita verifica",
          supplier_code: "SEV-1", supplier_code_normalized: "SEV-1",
          status: "confirmed", method: "human", decided_by: "admin" }),
      ]);
      assert(severityPush.body.results[0].code === "alias_target_divergent",
             JSON.stringify(severityPush.body));
      const severityConflict = (await sql`
        select incumbent from eye_supremo.eye_identity_conflicts
        where conflict_id = ${severityPush.body.results[0].conflict_id}`)[0];
      assert(severityConflict.incumbent.clash_count >= 2 &&
             severityConflict.incumbent.severity === "high",
             JSON.stringify(severityConflict.incumbent));
      const severityRelSeed = uuid();
      await sql`insert into eye_supremo.eye_identity_relationships(
          relationship_uuid, source_uuid, target_uuid, relation_type, status,
          method, decided_by, revision)
        values (${severityRelSeed}, ${product2}, ${product}, 'not_same',
                'confirmed', 'human', 'admin', 1)`;
      const severityRel = uuid();
      const severityRelPush = await pushFresh([
        event("relationship", severityRel, {
          relationship_uuid: severityRel, source_uuid: product,
          target_uuid: product2, relation_type: "variant_of",
          status: "confirmed", method: "human", decided_by: "admin" }),
      ]);
      assert(severityRelPush.body.results[0].code === "relationship_contradictory",
             JSON.stringify(severityRelPush.body));

      // --- Regressioni gateway C2: cap evidenza pertinente, closure
      // barriera, selezione referente lineare. Outcome cap seedati con
      // ledger coerente e watermark vecchio (backoff gia' trascorso).
      const seedCap = async (ev: any, code: string,
                             status = "conflict", attempts = 8) => {
        for (let attempt = 0; attempt < attempts; attempt++) {
          const seeded = { ...ev, device_counter: ++counter };
          const digests = await identityEventDigests(seeded as any);
          await sql`insert into eye_supremo.eye_identity_counter_ledger(
              device_id, device_counter, event_uuid, event_hash, actor,
              created_at)
            values (${device}, ${seeded.device_counter}, ${seeded.event_uuid},
                    ${digests.event}, 'admin', now() - interval '2 hours')`;
          await sql`insert into eye_supremo.eye_identity_event_outcomes(
              event_uuid, device_id, device_counter, event_hash, content_hash,
              status, code, actor, created_at)
            values (${seeded.event_uuid}, ${device}, ${seeded.device_counter},
                    ${digests.event}, ${digests.content}, ${status}, ${code},
                    'admin', now() - interval '2 hours')`;
        }
      };
      const seedConfirmedProduct = async (id: string, label: string) => {
        await sql`insert into eye_supremo.eye_identity_products(
            product_uuid, canonical_name, normalized_name, status,
            identity_state, revision)
          values (${id}, ${`${label} ${id.slice(0, 8)}`},
                  ${`${label.toLowerCase()} ${id.slice(0, 8)}`},
                  'active', 'confirmed', 1)`;
      };
      const capRetry = (ev: any) =>
        pushFresh([{ ...ev, device_counter: ++counter }]);
      const assertCap = (push: any, code: string) => {
        assert(push.body.results[0].code === code &&
               push.body.results[0].recoverable_cap_exceeded === true &&
               push.body.results[0].recoverable_attempts === 8,
               JSON.stringify(push.body));
      };

      // Cap referenced_product_missing: prodotto apparso dopo il cap
      // sblocca alias/config/tracking/relationship.
      for (const kind of ["alias", "config", "tracking", "relationship"]) {
        const missingRef = uuid(), entityId = uuid();
        const presentRef = uuid();
        if (kind === "relationship") {
          await seedConfirmedProduct(presentRef, "Cap presente");
        }
        const capEv = kind === "alias"
          ? event("alias", entityId,
                  globalAliasPayload(entityId, missingRef, `cap missing ${kind}`))
          : kind === "config"
          ? event("config", missingRef,
                  { product_uuid: missingRef, pieces_per_pack: 2 })
          : kind === "tracking"
          ? event("tracking", missingRef,
                  { product_uuid: missingRef, enabled: true })
          : event("relationship", entityId, {
              relationship_uuid: entityId, source_uuid: presentRef,
              target_uuid: missingRef, relation_type: "not_same",
              status: "confirmed", method: "human", decided_by: "admin" });
        await seedCap(capEv, "referenced_product_missing");
        assertCap(await capRetry(capEv), "referenced_product_missing");
        await seedConfirmedProduct(missingRef, `Cap apparso ${kind}`);
        const unlocked = await capRetry(capEv);
        assert(unlocked.body.results[0].status === "accepted",
               `${kind}: ${JSON.stringify(unlocked.body)}`);
      }

      // Cap alias_terminal_orphans_provisional: referente alternativo
      // coerente apparso dopo il cap sblocca il terminale.
      const orphanCapProduct = uuid(), orphanCapAlias = uuid(),
        orphanCapAlt = uuid();
      const orphanCapPayload = globalAliasPayload(
        orphanCapAlias, orphanCapProduct, "cap orfano referente");
      assert((await pushFresh([
        event("product", orphanCapProduct,
              provisionalPayload(orphanCapProduct, "Cap orfano provvisorio")),
        event("alias", orphanCapAlias, orphanCapPayload),
      ])).body.accepted === 2);
      const orphanCapEvent = event("alias", orphanCapAlias,
        { ...orphanCapPayload, status: "superseded" }, { base_revision: 1 });
      await seedCap(orphanCapEvent, "alias_terminal_orphans_provisional");
      assertCap(await capRetry(orphanCapEvent),
                "alias_terminal_orphans_provisional");
      assert((await pushFresh([
        event("alias", orphanCapAlt, globalAliasPayload(
          orphanCapAlt, orphanCapProduct, "cap orfano alternativo")),
      ])).body.accepted === 1);
      assert((await capRetry(orphanCapEvent)).body.results[0].status ===
             "accepted");

      // Cap decision_alias_incoherent: alias reso coerente sblocca.
      const incoherentCapProduct = uuid(), incoherentCapAlias = uuid(),
        incoherentCapDecision = uuid();
      await seedConfirmedProduct(incoherentCapProduct, "Cap incoerente");
      await sql`insert into eye_supremo.eye_identity_aliases(
          alias_uuid, product_uuid, scope, description, normalized, status,
          method, decided_by, revision)
        values (${incoherentCapAlias}, ${incoherentCapProduct}, 'global',
                ${`CAP INCOERENTE ${incoherentCapAlias.slice(0, 8)}`},
                ${`cap incoerente ${incoherentCapAlias.slice(0, 8)}`},
                'rejected', 'human', 'admin', 1)`;
      const incoherentCapEvent = event("decision", incoherentCapDecision, {
        decision_uuid: incoherentCapDecision, action: "confirm_same",
        actor: "admin", product_uuid: incoherentCapProduct,
        alias_uuid: incoherentCapAlias, source_key: hash() });
      await seedCap(incoherentCapEvent, "decision_alias_incoherent");
      assertCap(await capRetry(incoherentCapEvent),
                "decision_alias_incoherent");
      await sql`update eye_supremo.eye_identity_aliases
                set status = 'confirmed', updated_at = now()
                where alias_uuid = ${incoherentCapAlias}`;
      assert((await capRetry(incoherentCapEvent)).body.results[0].status ===
             "accepted");

      // Evidenza irrilevante/futura: referente toccato (ora o +1 giorno)
      // non sblocca tracking su provisional archiviato; stato coerente si'.
      const archiveCapProduct = uuid(), archiveCapAlias = uuid();
      const archiveCapPayload = provisionalPayload(
        archiveCapProduct, "Cap archivio provvisorio");
      assert((await pushFresh([
        event("product", archiveCapProduct, archiveCapPayload),
        event("alias", archiveCapAlias, globalAliasPayload(
          archiveCapAlias, archiveCapProduct, "cap archivio referente")),
      ])).body.accepted === 2);
      assert((await pushFresh([
        event("product", archiveCapProduct,
              { ...archiveCapPayload, status: "archived" },
              { base_revision: 1, change_type: "archive" }),
      ])).body.accepted === 1);
      const archiveCapEvent = event("tracking", archiveCapProduct,
        { product_uuid: archiveCapProduct, enabled: true });
      await seedCap(archiveCapEvent, "archive_vs_confirm");
      await sql`update eye_supremo.eye_identity_aliases
                set updated_at = now() where alias_uuid = ${archiveCapAlias}`;
      assertCap(await capRetry(archiveCapEvent), "archive_vs_confirm");
      await sql`update eye_supremo.eye_identity_aliases
                set updated_at = now() + interval '1 day'
                where alias_uuid = ${archiveCapAlias}`;
      assertCap(await capRetry(archiveCapEvent), "archive_vs_confirm");
      await sql`update eye_supremo.eye_identity_products
                set status = 'active', updated_at = now()
                where product_uuid = ${archiveCapProduct}`;
      assert((await capRetry(archiveCapEvent)).body.results[0].status ===
             "accepted");

      // Referente seed senza change log non e' ackato (alias e decisione):
      // config resta cappata finche' il referente non viene registrato.
      const seedRefProduct = uuid(), seedRefAlias = uuid();
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status,
          identity_state, revision)
        values (${seedRefProduct},
                ${`Seed referente ${seedRefProduct.slice(0, 8)}`},
                ${`seed referente ${seedRefProduct.slice(0, 8)}`},
                'active', 'provisional', 1)`;
      const seedRefAliasPayload = globalAliasPayload(
        seedRefAlias, seedRefProduct, "seed referente futuro");
      await sql`insert into eye_supremo.eye_identity_aliases(
          alias_uuid, product_uuid, scope, description, normalized, status,
          method, decided_by, revision, updated_at)
        values (${seedRefAlias}, ${seedRefProduct}, 'global',
                ${seedRefAliasPayload.description},
                ${seedRefAliasPayload.normalized}, 'confirmed', 'human',
                'admin', 1, now() + interval '1 day')`;
      const seedRefConfig = event("config", seedRefProduct,
        { product_uuid: seedRefProduct, pieces_per_pack: 3 });
      await seedCap(seedRefConfig, "referenced_product_not_confirmed");
      assertCap(await capRetry(seedRefConfig),
                "referenced_product_not_confirmed");
      assert((await pushFresh([
        event("alias", seedRefAlias, seedRefAliasPayload),
      ])).body.results[0].code === "accepted_existing_content");
      assert((await capRetry(seedRefConfig)).body.results[0].status ===
             "accepted");
      const seedDecProduct = uuid(), seedDecDecision = uuid();
      const seedDecSource = hash();
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status,
          identity_state, revision)
        values (${seedDecProduct},
                ${`Seed decisione ${seedDecProduct.slice(0, 8)}`},
                ${`seed decisione ${seedDecProduct.slice(0, 8)}`},
                'active', 'provisional', 1)`;
      await sql`insert into eye_supremo.eye_identity_decisions(
          decision_uuid, action, actor, source_key, product_uuid)
        values (${seedDecDecision}, 'confirm_same', 'admin',
                ${seedDecSource}, ${seedDecProduct})`;
      const seedDecConfig = event("config", seedDecProduct,
        { product_uuid: seedDecProduct, pieces_per_pack: 4 });
      await seedCap(seedDecConfig, "referenced_product_not_confirmed");
      assertCap(await capRetry(seedDecConfig),
                "referenced_product_not_confirmed");
      assert((await pushFresh([
        event("decision", seedDecDecision, {
          decision_uuid: seedDecDecision, action: "confirm_same",
          actor: "admin", product_uuid: seedDecProduct,
          source_key: seedDecSource }),
      ])).body.results[0].code === "accepted_existing_content");
      assert((await capRetry(seedDecConfig)).body.results[0].status ===
             "accepted");

      // Undo sospeso: change seed sulla decisione non sblocca il cap.
      const undoCapDecision = uuid();
      const undoCapEvent = event("decision", undoCapDecision, {
        decision_uuid: undoCapDecision, action: "undo", actor: "admin",
        undo_of_uuid: decision }, { change_type: "undo" });
      await seedCap(undoCapEvent, "decision_suspended_until_c4", "rejected");
      await sql`insert into eye_supremo.eye_identity_changes(
          event_uuid, entity_type, entity_uuid, revision, change_type,
          payload, actor, device_id, base_revision, device_counter)
        values (${uuid()}, 'decision', ${undoCapDecision}, 1, 'undo',
                '{}'::jsonb, 'admin', ${device}, 0, 999999001)`;
      assertCap(await capRetry(undoCapEvent), "decision_suspended_until_c4");
      assert((await sql`select count(*)::int n
        from eye_supremo.eye_identity_event_outcomes
        where event_uuid = ${undoCapEvent.event_uuid}`)[0].n === 8);

      // Cap base_revision_unknown: entita' seed apparsa sblocca.
      const baseCapProduct = uuid();
      await seedConfirmedProduct(baseCapProduct, "Cap base");
      const baseCapEvent = event("config", baseCapProduct,
        { product_uuid: baseCapProduct, pieces_per_pack: 3 },
        { base_revision: 1 });
      await seedCap(baseCapEvent, "base_revision_unknown");
      assertCap(await capRetry(baseCapEvent), "base_revision_unknown");
      await sql`insert into eye_supremo.eye_identity_product_configs(
          product_uuid, pieces_per_pack, revision)
        values (${baseCapProduct}, 1, 1)`;
      const baseCapUnlocked = await capRetry(baseCapEvent);
      assert(baseCapUnlocked.body.results[0].status === "accepted" &&
             baseCapUnlocked.body.results[0].revision === 2,
             JSON.stringify(baseCapUnlocked.body));

      // Cap decision_effect: root presente o assente = cap stabile;
      // sblocca solo root presente e provato risolto a centrale.
      const effectCapProduct = uuid();
      await seedConfirmedProduct(effectCapProduct, "Cap effetto");
      const effectCapEvent = event("tracking", effectCapProduct,
        { product_uuid: effectCapProduct, enabled: false });
      await seedCap(effectCapEvent, "decision_effect_suspended_until_c4",
                    "rejected");
      const effectRoot = uuid();
      const effectWithRoot = await pushFresh([
        event("decision", effectRoot, {
          decision_uuid: effectRoot, action: "archive", actor: "admin",
          product_uuid: effectCapProduct }),
        { ...effectCapEvent, device_counter: ++counter },
      ]);
      assert(effectWithRoot.body.results[1]
               .recoverable_cap_exceeded === true &&
             effectWithRoot.body.results[1].code ===
               "decision_effect_suspended_until_c4",
             JSON.stringify(effectWithRoot.body));
      assertCap(await capRetry(effectCapEvent),
                "decision_effect_suspended_until_c4");
      await sql`update eye_supremo.eye_identity_products
                set status = 'archived' where product_uuid = ${effectCapProduct}`;
      const effectResolved = await pushFresh([
        event("decision", effectRoot, {
          decision_uuid: effectRoot, action: "archive", actor: "admin",
          product_uuid: effectCapProduct }),
        { ...effectCapEvent, device_counter: ++counter },
      ]);
      assert(effectResolved.body.results[1].status === "accepted",
             JSON.stringify(effectResolved.body));

      // Cap db_constraint: tocco irrilevante o futuro non sblocca,
      // cambio pertinente nella finestra si', consumato una volta.
      const dbCapProduct = uuid();
      await seedConfirmedProduct(dbCapProduct, "Cap db");
      await sql`update eye_supremo.eye_identity_products
                set updated_at = now() - interval '3 hours'
                where product_uuid = ${dbCapProduct}`;
      const dbCapEvent = event("config", dbCapProduct,
        { product_uuid: dbCapProduct, pieces_per_pack: 7 });
      await seedCap(dbCapEvent, "db_constraint:23514", "rejected");
      await sql`update eye_supremo.eye_identity_products
                set updated_at = now()
                where product_uuid = ${temporalProduct}`;
      assertCap(await capRetry(dbCapEvent), "db_constraint:23514");
      await sql`update eye_supremo.eye_identity_products
                set updated_at = now() + interval '1 day'
                where product_uuid = ${dbCapProduct}`;
      assertCap(await capRetry(dbCapEvent), "db_constraint:23514");
      await sql`update eye_supremo.eye_identity_products
                set updated_at = now() where product_uuid = ${dbCapProduct}`;
      assert((await capRetry(dbCapEvent)).body.results[0].status ===
             "accepted");

      // Outcome seed db_constraint sconosciuto: non replay stabile.
      const unknownDbProduct = uuid();
      await seedConfirmedProduct(unknownDbProduct, "Db sconosciuto");
      const unknownDbEvent = event("config", unknownDbProduct,
        { product_uuid: unknownDbProduct, pieces_per_pack: 1 });
      await seedCap(unknownDbEvent, "db_constraint:99999", "rejected", 1);
      const unknownDbRetry = await capRetry(unknownDbEvent);
      assert(unknownDbRetry.body.results[0].code ===
               "device_counter_reused",
             JSON.stringify(unknownDbRetry.body));

      // Closure barriera: alias A->P, P merged->Q blocca config Q via
      // alias, summary e conflict challenger; indipendente libero.
      const closureQ = uuid(), closureP = uuid(), closureR = uuid(),
        closureS = uuid(), closureX = uuid(), closureA = uuid();
      await seedConfirmedProduct(closureQ, "Closure Q");
      await seedConfirmedProduct(closureR, "Closure R");
      await seedConfirmedProduct(closureS, "Closure S");
      await seedConfirmedProduct(closureX, "Closure X");
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status,
          merged_into_uuid, identity_state, revision)
        values (${closureP}, ${`Closure P ${closureP.slice(0, 8)}`},
                ${`closure p ${closureP.slice(0, 8)}`}, 'merged',
                ${closureQ}, 'confirmed', 1)`;
      await sql`insert into eye_supremo.eye_identity_aliases(
          alias_uuid, product_uuid, scope, description, normalized, status,
          method, decided_by, revision)
        values (${closureA}, ${closureP}, 'global',
                ${`CLOSURE A ${closureA.slice(0, 8)}`},
                ${`closure a ${closureA.slice(0, 8)}`}, 'confirmed',
                'human', 'admin', 1)`;
      const closureRoot1 = uuid();
      const closurePush1 = await pushFresh([
        event("decision", closureRoot1, {
          decision_uuid: closureRoot1, action: "archive", actor: "admin",
          product_uuid: closureR, alias_uuid: closureA }),
        event("config", closureQ, { product_uuid: closureQ, pieces_per_pack: 1 }),
        event("config", closureS, { product_uuid: closureS, pieces_per_pack: 1 }),
      ]);
      // C4: niente barriera closure: la decisione incoerente (alias di
      // un altro prodotto) è in conflitto nel merito, le config passano.
      assert(closurePush1.body.results[0].code ===
               "decision_alias_incoherent" &&
             closurePush1.body.results[1].status === "accepted" &&
             closurePush1.body.results[2].status === "accepted",
             JSON.stringify(closurePush1.body));
      const closureRoot2 = uuid();
      const closurePush2 = await pushFresh([
        event("decision", closureRoot2, {
          decision_uuid: closureRoot2, action: "archive", actor: "admin",
          product_uuid: closureR,
          after_summary: { alias_uuid: closureA } }),
        event("config", closureQ, { product_uuid: closureQ, pieces_per_pack: 2 }),
        event("config", closureS, { product_uuid: closureS, pieces_per_pack: 2 },
              { base_revision: 1 }),
      ]);
      assert(closurePush2.body.results[0].code ===
               "decision_summary_alias_uuid_mismatch" &&
             closurePush2.body.results[1].code ===
               "base_revision_divergent" &&
             closurePush2.body.results[2].status === "accepted",
             JSON.stringify(closurePush2.body));
      const closureConflict = await sql`
        insert into eye_supremo.eye_identity_conflicts(
          conflict_type, entity_type, entity_key, incumbent, challenger)
        values ('config_divergent', 'alias', ${`closure:${closureA}`},
                '{}'::jsonb,
                ${sql.json({ latest: {
                  entity_type: "alias", entity_uuid: closureA,
                  device_id: device, actor: "admin",
                  payload: { alias_uuid: closureA,
                             product_uuid: closureP } } })})
        returning conflict_id`;
      const closureRoot3 = uuid();
      const closurePush3 = await pushFresh([
        event("decision", closureRoot3, {
          decision_uuid: closureRoot3, action: "resolve_conflict",
          actor: "admin", conflict_id: Number(closureConflict[0].conflict_id) },
          { change_type: "conflict_resolved" }),
        event("config", closureQ, { product_uuid: closureQ, pieces_per_pack: 3 }),
        event("config", closureS, { product_uuid: closureS, pieces_per_pack: 3 },
              { base_revision: 2 }),
      ]);
      // C4: la resolve_conflict è accettata e risolve il conflitto;
      // le config sono valutate nel merito causale.
      assert(closurePush3.body.results[0].status === "accepted" &&
             closurePush3.body.results[1].code ===
               "base_revision_divergent" &&
             closurePush3.body.results[2].status === "accepted",
             JSON.stringify(closurePush3.body));
      // Merged root con target payload diverso dal centrale: entrambi
      // i target bloccati.
      const closurePush4 = await pushFresh([
        event("product", closureP, {
          product_uuid: closureP,
          canonical_name: `Closure P ${closureP.slice(0, 8)}`,
          normalized_name: `closure p ${closureP.slice(0, 8)}`,
          status: "merged", merged_into_uuid: closureX,
          identity_state: "confirmed" },
          { base_revision: 1, change_type: "merge" }),
        event("config", closureQ, { product_uuid: closureQ, pieces_per_pack: 4 }),
        event("config", closureX, { product_uuid: closureX, pieces_per_pack: 4 }),
        event("config", closureS, { product_uuid: closureS, pieces_per_pack: 4 },
              { base_revision: 3 }),
      ]);
      // C4: il re-merge del prodotto è applicato nel merito; le config
      // sono valutate causalmente (Q divergente, X e S accettate).
      assert(closurePush4.body.results[0].status === "accepted" &&
             closurePush4.body.results[1].code ===
               "base_revision_divergent" &&
             closurePush4.body.results[2].status === "accepted" &&
             closurePush4.body.results[3].status === "accepted",
             JSON.stringify(closurePush4.body));
      // Root validation-rejected e counterRejected con dipendenza nota.
      const closureRoot5 = uuid();
      const closurePush5 = await pushFresh([
        event("decision", closureRoot5, {
          decision_uuid: closureRoot5, action: "archive", actor: "admin",
          product_uuid: closureR, after_summary: { status: "bogus" } }),
        event("config", closureR, { product_uuid: closureR, pieces_per_pack: 5 }),
        event("config", closureS, { product_uuid: closureS, pieces_per_pack: 5 },
              { base_revision: 4 }),
      ]);
      assert(closurePush5.body.results[0].code === "decision_summary_invalid" &&
             closurePush5.body.results[1].status === "accepted" &&
             closurePush5.body.results[2].status === "accepted",
             JSON.stringify(closurePush5.body));
      const closureRoot6 = uuid();
      const closureCounterRoot = event("decision", closureRoot6, {
        decision_uuid: closureRoot6, action: "archive", actor: "admin",
        product_uuid: closureR });
      const closurePush6 = await pushFresh([
        { ...closureCounterRoot, device_counter: events[0].device_counter },
        event("config", closureR, { product_uuid: closureR, pieces_per_pack: 6 }),
        event("config", closureS, { product_uuid: closureS, pieces_per_pack: 6 },
              { base_revision: 5 }),
      ]);
      assert(closurePush6.body.results[0].status === "rejected" &&
             closurePush6.body.results[1].code ===
               "base_revision_divergent" &&
             closurePush6.body.results[2].status === "accepted",
             JSON.stringify(closurePush6.body));

      // Barriera reverse: retarget alias/relationship dal prodotto root
      // bloccato anche se il payload nuovo punta altrove.
      const reverseRel = uuid();
      await sql`insert into eye_supremo.eye_identity_relationships(
          relationship_uuid, source_uuid, target_uuid, relation_type, status,
          method, decided_by, revision)
        values (${reverseRel}, ${closureP}, ${closureS}, 'variant_of',
                'confirmed', 'human', 'admin', 1)`;
      const reverseRoot = uuid();
      const reversePush = await pushFresh([
        event("decision", reverseRoot, {
          decision_uuid: reverseRoot, action: "archive", actor: "admin",
          product_uuid: closureP }),
        event("alias", closureA, {
          alias_uuid: closureA, product_uuid: closureS, scope: "global",
          description: `CLOSURE A ${closureA.slice(0, 8)}`,
          normalized: `closure a ${closureA.slice(0, 8)}`,
          status: "confirmed", method: "human", decided_by: "admin" },
          { base_revision: 1 }),
        event("relationship", reverseRel, {
          relationship_uuid: reverseRel, source_uuid: closureS,
          target_uuid: closureX, relation_type: "variant_of",
          status: "confirmed", method: "human", decided_by: "admin" },
          { base_revision: 1 }),
      ]);
      // C4: niente barriera reverse: decisione e retarget sono nel merito.
      assert(reversePush.body.results[1].status === "accepted" &&
             reversePush.body.results[2].status === "accepted",
             JSON.stringify(reversePush.body));
      assert((await sql`select product_uuid from eye_supremo.eye_identity_aliases
                         where alias_uuid = ${closureA}`)[0].product_uuid === closureS);

      // Coppia necessaria oltre 12 candidati con decoy: il primo alias
      // valido di A blocca il valido di B (stesso normalized), i decoy
      // di B precedono il suo valido; la coppia A2+B deve essere trovata.
      const pairFixA = uuid(), pairFixB = uuid();
      const pairFixA1 = uuid(), pairFixA2 = uuid(), pairFixBValid = uuid();
      const pairFixEvents: any[] = [
        event("product", pairFixA, provisionalPayload(pairFixA, "Pairfix A")),
        event("product", pairFixB, provisionalPayload(pairFixB, "Pairfix B")),
        event("alias", pairFixA1, {
          alias_uuid: pairFixA1, product_uuid: pairFixA, scope: "global",
          description: `PAIRFIX CONDIVISO ${pairFixA.slice(0, 8)}`,
          normalized: `pairfix condiviso ${pairFixA.slice(0, 8)}`,
          status: "confirmed", method: "human", decided_by: "admin" }),
      ];
      for (let i = 0; i < 4; i++) {
        const decoy = uuid();
        pairFixEvents.push(event("alias", decoy, {
          alias_uuid: decoy, product_uuid: pairFixB, scope: "global",
          description: aliasEvent.payload.description,
          normalized: aliasEvent.payload.normalized, status: "confirmed",
          method: "human", decided_by: "admin" }));
      }
      pairFixEvents.push(event("alias", pairFixBValid, {
        alias_uuid: pairFixBValid, product_uuid: pairFixB, scope: "global",
        description: `PAIRFIX CONDIVISO ${pairFixA.slice(0, 8)}`,
          normalized: `pairfix condiviso ${pairFixA.slice(0, 8)}`,
        status: "confirmed", method: "human", decided_by: "admin" }));
      for (let i = 0; i < 6; i++) {
        const decoy = uuid();
        pairFixEvents.push(event("alias", decoy, {
          alias_uuid: decoy, product_uuid: pairFixA, scope: "global",
          description: aliasEvent.payload.description,
          normalized: aliasEvent.payload.normalized, status: "confirmed",
          method: "human", decided_by: "admin" }));
      }
      const pairFixRel = uuid();
      pairFixEvents.push(
        event("alias", pairFixA2,
              globalAliasPayload(pairFixA2, pairFixA, "pairfix alternativo")),
        event("relationship", pairFixRel, {
          relationship_uuid: pairFixRel, source_uuid: pairFixA,
          target_uuid: pairFixB, relation_type: "variant_of",
          status: "confirmed", method: "human", decided_by: "admin" }));
      const pairFixPush = await pushFresh(pairFixEvents);
      assert(pairFixPush.body.results[0].status === "accepted" &&
             pairFixPush.body.results[1].status === "accepted" &&
             pairFixPush.body.results[2].status === "conflict" &&
             pairFixPush.body.results[7].status === "accepted" &&
             pairFixPush.body.results[14].status === "accepted" &&
             pairFixPush.body.results[15].status === "accepted",
             JSON.stringify(pairFixPush.body));

      // Componente grande: 32 provisional, 64 candidati (decoy+valido),
      // 197 eventi; selezione lineare ben sotto il budget advisory lock.
      const perfProducts: string[] = [];
      const perfEvents: any[] = [];
      for (let i = 0; i < 32; i++) {
        const prod = uuid(), decoy = uuid(), valid = uuid();
        perfProducts.push(prod);
        perfEvents.push(
          event("product", prod, provisionalPayload(prod, `Perf prodotto ${i}`)),
          event("alias", decoy, {
            alias_uuid: decoy, product_uuid: prod, scope: "global",
            description: aliasEvent.payload.description,
            normalized: aliasEvent.payload.normalized, status: "confirmed",
            method: "human", decided_by: "admin" }),
          event("alias", valid,
                globalAliasPayload(valid, prod, `perf referente ${i}`)),
          event("config", prod, { product_uuid: prod, pieces_per_pack: 2 }),
          event("tracking", prod, { product_uuid: prod, enabled: true }));
      }
      for (let i = 0; i < 31; i++) {
        const rel = uuid();
        perfEvents.push(event("relationship", rel, {
          relationship_uuid: rel, source_uuid: perfProducts[i],
          target_uuid: perfProducts[i + 1], relation_type: "variant_of",
          status: "confirmed", method: "human", decided_by: "admin" }));
      }
      for (let i = 0; i < 6; i++) {
        perfEvents.push(event("config", perfProducts[i],
          { product_uuid: perfProducts[i], pieces_per_pack: 9 },
          { base_revision: 1 }));
      }
      assert(perfEvents.length === 197);
      const perfStarted = Date.now();
      const perfPush = await pushFresh(perfEvents);
      const perfElapsed = Date.now() - perfStarted;
      assert(perfPush.body.accepted === 165 && perfPush.body.conflict === 32,
             JSON.stringify(perfPush.body));
      assert(perfElapsed < 3000,
             `Componente grande troppo lenta: ${perfElapsed}ms`);

      // Deadline globale multi-componente: 12 componenti incompleti non
      // sommano il budget per-componente sotto advisory lock; dipendenti
      // scoperti fail-closed in conflitto, nessun provisional orfano.
      const multiEvents: any[] = [];
      for (let i = 0; i < 12; i++) {
        const prod = uuid();
        multiEvents.push(
          event("product", prod, provisionalPayload(prod, `Multi prodotto ${i}`)));
        for (let j = 0; j < 7; j++) {
          const decoy = uuid();
          multiEvents.push(event("alias", decoy, {
            alias_uuid: decoy, product_uuid: prod, scope: "global",
            description: aliasEvent.payload.description,
            normalized: aliasEvent.payload.normalized, status: "confirmed",
            method: "human", decided_by: "admin" }));
        }
        multiEvents.push(
          event("config", prod, { product_uuid: prod, pieces_per_pack: 2 }),
          event("tracking", prod, { product_uuid: prod, enabled: true }));
      }
      const multiStarted = Date.now();
      const multiComponentPush = await pushFresh(multiEvents);
      const multiElapsed = Date.now() - multiStarted;
      assert(multiComponentPush.body.accepted === 0 &&
             multiComponentPush.body.conflict === multiEvents.length,
             JSON.stringify(multiComponentPush.body));
      assert(multiElapsed < 4000,
             `Multi-componente troppo lento: ${multiElapsed}ms`);

      // Revoked primary seed: transfer negato, revoke duplicate normalizza.
      await requestFresh({ action: "identity_register_device",
        contract_version: "identity-sync-v1", device_id: device3,
        display_name: "PC inventato 3" });
      const revokedPrimaryDevice = uuid();
      const revokedPrimarySecret = fakeSecret("revoked-primary");
      secretByDevice.set(revokedPrimaryDevice, revokedPrimarySecret);
      await sql.unsafe(`alter table eye_supremo.eye_identity_devices
        drop constraint if exists eye_identity_devices_revoked_not_primary`);
      await sql`insert into eye_supremo.eye_identity_devices(
          device_id, display_name, owner_actor, device_secret_hash,
          is_primary, revoked_at)
        values (${revokedPrimaryDevice}, 'PC revocato primario', 'admin',
                ${await sha256(revokedPrimarySecret)}, true, now())`;
      const revokedTransfer = await requestFresh({
        action: "identity_transfer_primary", contract_version: "identity-sync-v1",
        device_id: revokedPrimaryDevice, target_device_id: device3,
        confirm_primary_transfer: true,
      });
      assert(revokedTransfer.body.code === "device_revoked",
             JSON.stringify(revokedTransfer.body));
      const revokedNormalize = await requestFresh({
        action: "identity_revoke_device", contract_version: "identity-sync-v1",
        device_id: revokedPrimaryDevice, confirm_revoke: true,
      });
      assert(revokedNormalize.body.ok && revokedNormalize.body.duplicate,
             JSON.stringify(revokedNormalize.body));
      assert((await sql`select is_primary from eye_supremo.eye_identity_devices
                         where device_id = ${revokedPrimaryDevice}`)[0].is_primary === false);
      await sql.unsafe(`alter table eye_supremo.eye_identity_devices
        add constraint eye_identity_devices_revoked_not_primary
        check (revoked_at is null or not is_primary) not valid`);

      // Trasferimento primario + revoca auditati (pre-G1, solo repo/test).
      await request({ action: "identity_register_device", contract_version: "identity-sync-v1",
                      device_id: device3, display_name: "PC inventato 3" });
      // Target legacy unbound: trasferimento rifiutato, primario invariato.
      const transferUnbound = await request({
        action: "identity_transfer_primary", contract_version: "identity-sync-v1",
        device_id: device, target_device_id: legacyDevices[0],
        confirm_primary_transfer: true,
      });
      assert(transferUnbound.status === 409 &&
             transferUnbound.body.code === "device_identity_unbound_requires_manual_claim",
             JSON.stringify(transferUnbound.body));
      // Segreto errato/assente: nessun trasferimento.
      for (const [secret, status, code] of [
          [wrongSecret, 409, "device_secret_mismatch"],
          [null, 422, "device_secret_required"]] as const) {
        const denied = await request({
          action: "identity_transfer_primary", contract_version: "identity-sync-v1",
          device_id: device, target_device_id: device3,
          confirm_primary_transfer: true, device_secret: secret,
        });
        assert(denied.status === status && denied.body.code === code,
               JSON.stringify(denied.body));
      }
      assert((await sql`select is_primary from eye_supremo.eye_identity_devices
                         where device_id = ${device}`)[0].is_primary === true);
      const transferred = await request({
        action: "identity_transfer_primary", contract_version: "identity-sync-v1",
        device_id: device, target_device_id: device3, confirm_primary_transfer: true,
      });
      assert(transferred.status === 200 && transferred.body.target_primary,
             JSON.stringify(transferred.body));
      // Revoca con segreto errato/assente rifiutata; con segreto ok.
      for (const [secret, status, code] of [
          [wrongSecret, 409, "device_secret_mismatch"],
          [null, 422, "device_secret_required"]] as const) {
        const denied = await request({
          action: "identity_revoke_device", contract_version: "identity-sync-v1",
          device_id: device3, confirm_revoke: true, confirm_revoke_primary: true,
          device_secret: secret,
        });
        assert(denied.status === status && denied.body.code === code,
               JSON.stringify(denied.body));
      }
      assert((await sql`select revoked_at from eye_supremo.eye_identity_devices
                         where device_id = ${device3}`)[0].revoked_at === null);
      const revokedPrimary = await request({
        action: "identity_revoke_device", contract_version: "identity-sync-v1",
        device_id: device3, confirm_revoke: true, confirm_revoke_primary: true,
        reason: "test inventato",
      });
      assert(revokedPrimary.status === 200 && revokedPrimary.body.ok,
             JSON.stringify(revokedPrimary.body));
      // Register di device revocato anche col segreto giusto: rifiutato.
      const registerRevoked = await request({
        action: "identity_register_device", contract_version: "identity-sync-v1",
        device_id: device3, display_name: "PC inventato 3",
      });
      assert(registerRevoked.status === 409 &&
             registerRevoked.body.code === "device_revoked",
             JSON.stringify(registerRevoked.body));
      const audit = await sql`
        select action from eye_supremo.eye_identity_device_audit
        where device_id in (${device}, ${device3}) order by audit_id`;
      const actions = audit.map((row: any) => row.action);
      assert(actions.includes("register") && actions.includes("primary_claim") &&
             actions.includes("primary_transfer_out") &&
             actions.includes("primary_transfer_in") && actions.includes("revoke"),
             JSON.stringify(actions));

      // Append-only su righe reali create dal gateway: update/delete
      // bloccati dal guard per outcomes, audit e ledger.
      const mustFail = async (label: string, runQuery: () => Promise<unknown>) => {
        let failed = false;
        try { await runQuery(); } catch { failed = true; }
        assert(failed, label);
      };
      await mustFail("Update outcome reale deve fallire", () =>
        sql`update eye_supremo.eye_identity_event_outcomes set code = 'altro'
            where event_uuid = ${events[0].event_uuid}`);
      await mustFail("Delete outcome reale deve fallire", () =>
        sql`delete from eye_supremo.eye_identity_event_outcomes
            where event_uuid = ${events[0].event_uuid}`);
      await mustFail("Update audit reale deve fallire", () =>
        sql`update eye_supremo.eye_identity_device_audit set actor = 'altro'
            where device_id = ${device}`);
      await mustFail("Delete audit reale deve fallire", () =>
        sql`delete from eye_supremo.eye_identity_device_audit
            where device_id = ${device}`);
      await mustFail("Update ledger reale deve fallire", () =>
        sql`update eye_supremo.eye_identity_counter_ledger set actor = 'altro'
            where device_id = ${device} and device_counter = ${events[0].device_counter}`);
      await mustFail("Delete ledger reale deve fallire", () =>
        sql`delete from eye_supremo.eye_identity_counter_ledger
            where device_id = ${device} and device_counter = ${events[0].device_counter}`);

      // Raw body identità oltre cap: 413 prima di auth/apply, niente persistito.
      const rawResponse = await fetch("http://127.0.0.1:18873", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "identity_push", username: "admin",
                               pin: "654321", padding: "x".repeat(1_100_000) }),
      });
      const rawBody = await rawResponse.json();
      assert(rawResponse.status === 413 && rawBody.code === "batch_too_large" &&
             rawBody.persisted === false, JSON.stringify(rawBody));

      // Auth failure lock: dopo 10 fallimenti stesso ip|username -> 429;
      // altro username non bloccato.
      for (let i = 0; i < 10; i++) {
        const failed = await fetch("http://127.0.0.1:18873", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "unknown", username: "lock-inventato",
                                 pin: "111111" }),
        });
        await failed.arrayBuffer();
        assert(failed.status === 401, `Auth failure ${i}: ${failed.status}`);
      }
      const locked = await fetch("http://127.0.0.1:18873", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "unknown", username: "lock-inventato",
                               pin: "111111" }),
      });
      const lockedBody = await locked.json();
      assert(locked.status === 429 && lockedBody.code === "auth_rate_limited" &&
             Number(locked.headers.get("retry-after")) > 0,
             JSON.stringify(lockedBody));
      const notLocked = await request({ action: "unknown" });
      assert(notLocked.status === 403, JSON.stringify(notLocked.body));
    } finally {
      if (gateway) { try { gateway.kill("SIGTERM"); } catch {} await gateway.output(); }
      try { await sql`select pg_advisory_unlock(153001)`; } catch { /* chiuso */ }
      await sql.end();
    }
  },
});

// Verifica 6d372e2: barriera reverse merged_into a catena, actor Unicode,
// deadline slice dipendenti/singoli, decoy firme distinte, vocabolario
// outcome esatto, ack/seed evidence, attempts/cap/replay. Dati inventati,
// DB locale effimero ricreato da zero (drop schema eye_supremo).
Deno.test({
  name: "identity-sync C2 verifica 6d372e2: barriera, deadline, decoy, codici, ack, cap",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
    const device = uuid();
    const secret = `test-only-fake-device-secret-verifica-${"0".repeat(24)}`;
    let counter = 0;
    let seedCounter = 900000;
    const seedDevice = uuid();
    const ev = (entityType: string, entityUuid: string,
                payload: Record<string, unknown>,
                overrides: Record<string, unknown> = {}) => ({
      contract_version: "identity-sync-v1", event_uuid: uuid(),
      device_id: device, device_counter: ++counter,
      entity_type: entityType, entity_uuid: entityUuid,
      change_type: entityType === "decision" ? "decision" : "upsert",
      base_revision: 0, actor: "admin",
      occurred_at: "2026-12-15T10:00:00Z", payload, ...overrides,
    });
    const push = async (events: any[]) => {
      const r: any = await applyIdentityPush(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, events,
      }, "admin");
      return r;
    };
    const codes = (r: any) => r.results.map((x: any) => `${x.status}:${x.code}`);
    const seedProduct = async (id: string, label: string, status = "active",
                               mergedInto: string | null = null,
                               identity = "confirmed") => {
      await sql`insert into eye_supremo.eye_identity_products(
          product_uuid, canonical_name, normalized_name, status,
          merged_into_uuid, identity_state, revision)
        values (${id}, ${`Verifica ${label} ${id.slice(0, 8)}`},
                ${`verifica ${label.toLowerCase()} ${id.slice(0, 8)}`},
                ${status}, ${mergedInto}, ${identity}, 1)`;
    };
    const seedAlias = async (id: string, productId: string, label: string) => {
      const payload = {
        alias_uuid: id, product_uuid: productId, scope: "global",
        description: `VERIFICA ${label} ${id.slice(0, 8)}`,
        normalized: `verifica ${label.toLowerCase()} ${id.slice(0, 8)}`,
        status: "confirmed", method: "human", decided_by: "admin",
      };
      await sql`insert into eye_supremo.eye_identity_aliases(
          alias_uuid, product_uuid, scope, description, normalized, status,
          method, decided_by, revision)
        values (${id}, ${productId}, 'global', ${payload.description},
                ${payload.normalized}, 'confirmed', 'human', 'admin', 1)`;
      return payload;
    };
    const seedChange = async (type: string, id: string, revision: number,
                              payload: Record<string, unknown>) => {
      // Provenance completa come un ack reale: change + ledger + outcome
      // accepted coerenti su event/device/counter/seq/revision/actor.
      const eventUuid = uuid(), seedCounterValue = ++seedCounter;
      const eventHash = hash(), contentHash = hash();
      // Device seed separato: i counter seed non rompono la monotonicita'
      // del device principale del test.
      await sql`insert into eye_supremo.eye_identity_devices(
          device_id, display_name, owner_actor, device_secret_hash)
        values (${seedDevice}, 'PC seed inventato', 'admin', ${hash()})
        on conflict (device_id) do nothing`;
      const change = (await sql`insert into eye_supremo.eye_identity_changes(
          event_uuid, entity_type, entity_uuid, revision, change_type,
          payload, actor, device_id, base_revision, device_counter)
        values (${eventUuid}, ${type}, ${id}, ${revision},
                ${type === "decision" ? "decision" : "upsert"},
                ${sql.json(payload as any)}, 'admin', ${seedDevice},
                ${revision - 1}, ${seedCounterValue})
        returning seq`)[0];
      await sql`insert into eye_supremo.eye_identity_counter_ledger
          (device_id, device_counter, event_uuid, event_hash, actor)
        values (${seedDevice}, ${seedCounterValue}, ${eventUuid},
                ${eventHash}, 'admin')`;
      await sql`insert into eye_supremo.eye_identity_event_outcomes
          (event_uuid, device_id, device_counter, event_hash, content_hash,
           status, code, seq, revision, actor)
        values (${eventUuid}, ${seedDevice}, ${seedCounterValue}, ${eventHash},
                ${contentHash}, 'accepted', 'accepted', ${change.seq},
                ${revision}, 'admin')`;
    };
    const seedOutcomes = async (event: any, n: number, status: string,
                                code: string, ageSql: string) => {
      const digests = await identityEventDigests(event);
      for (let k = 0; k < n; k++) {
        const c = k === 0 ? event.device_counter : ++counter;
        await sql`insert into eye_supremo.eye_identity_counter_ledger
            (device_id, device_counter, event_uuid, event_hash, actor)
          values (${device}, ${c}, ${event.event_uuid}, ${digests.event},
                  'admin')`;
        await sql.unsafe(`insert into eye_supremo.eye_identity_event_outcomes
            (event_uuid, device_id, device_counter, event_hash, content_hash,
             status, code, actor, created_at)
          values ($1,$2,$3,$4,$5,$6,$7,'admin', ${ageSql})`,
          [event.event_uuid, device, c, digests.event, digests.content,
           status, code]);
      }
    };
    const provPayload = (id: string, label: string) => ({
      product_uuid: id, canonical_name: `Verifica ${label} ${id.slice(0, 8)}`,
      normalized_name: `verifica ${label.toLowerCase()} ${id.slice(0, 8)}`,
      status: "active", identity_state: "provisional",
      referenced_by_confirmed: true,
    });
    const aliasPayload = (id: string, productId: string, desc: string) => ({
      alias_uuid: id, product_uuid: productId, scope: "global",
      description: desc, normalized: desc.toLowerCase(),
      status: "confirmed", method: "human", decided_by: "admin",
    });
    try {
      await sql.unsafe(`drop schema if exists eye_supremo cascade;
        create schema if not exists extensions;
        create extension if not exists pgcrypto with schema extensions;
        do $$ begin
          if not exists(select 1 from pg_roles where rolname='anon') then create role anon; end if;
          if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated; end if;
          if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role; end if;
        end $$;
        create schema if not exists eye_supremo;
        create table eye_supremo.eye_central_users(username text primary key,
          pin_hash text not null, role text not null,
          active boolean not null default true);
        create table eye_supremo.eye_central_invoices(
          id bigint generated always as identity primary key,
          source_hash text unique);
        create table eye_supremo.eye_central_invoice_rows(
          id bigint generated always as identity primary key,
          invoice_id bigint references eye_supremo.eye_central_invoices(id));`);
      for (const f of ["20261215170000_central_identity_sync_c1.sql",
                       "20261215220000_central_identity_sync_c2.sql"]) {
        const m = await Deno.readTextFile(
          new URL(`../migrations/${f}`, import.meta.url));
        await sql.unsafe(m); await sql.unsafe(m);
      }
      const registered: any = await registerIdentityDevice(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        display_name: "PC verifica inventato", device_secret: secret,
        primary_claim: true,
      }, "admin");
      assert(registered.ok && registered.primary, JSON.stringify(registered));

      // Owner/display_name 61 emoji: code point, non UTF-16.
      const emojiDevice = uuid();
      const emojiRegistered: any = await registerIdentityDevice(sql, {
        contract_version: "identity-sync-v1", device_id: emojiDevice,
        display_name: "😀".repeat(61),
        device_secret: `test-only-fake-device-secret-emoji-${"0".repeat(24)}`,
      }, "😀".repeat(61));
      assert(emojiRegistered.ok, JSON.stringify(emojiRegistered));
      assert([...emojiRegistered.display_name].length === 61,
        JSON.stringify(emojiRegistered));

      // 1. Barriera reverse: catene merged_into 1-3 anelli, alias e
      // relationship centrali su C retarget a D bloccati; indipendente libero.
      for (const hops of [1, 2, 3]) {
        const B = uuid(), D = uuid(), S = uuid(), I = uuid();
        await seedProduct(B, `catena${hops} B`);
        await seedProduct(D, `catena${hops} D`);
        await seedProduct(S, `catena${hops} S`);
        await seedProduct(I, `catena${hops} I`);
        const chain: string[] = [];
        for (let i = 0; i < hops; i++) chain.push(uuid());
        let next: string = B;
        for (let i = hops - 1; i >= 0; i--) {
          await seedProduct(chain[i], `catena${hops} C${i}`, "merged", next);
          next = chain[i];
        }
        const alias = uuid(), rel = uuid();
        const ap = await seedAlias(alias, chain[0], `catena${hops} alias`);
        await sql`insert into eye_supremo.eye_identity_relationships(
            relationship_uuid, source_uuid, target_uuid, relation_type,
            status, method, decided_by, revision)
          values (${rel}, ${chain[0]}, ${S}, 'variant_of', 'confirmed',
                  'human', 'admin', 1)`;
        const root = uuid();
        const r = await push([
          ev("decision", root, { decision_uuid: root, action: "archive",
                                 actor: "admin", product_uuid: B }),
          ev("alias", alias, { ...ap, product_uuid: D }, { base_revision: 1 }),
          ev("relationship", rel, { relationship_uuid: rel, source_uuid: D,
            target_uuid: S, relation_type: "variant_of", status: "confirmed",
            method: "human", decided_by: "admin" }, { base_revision: 1 }),
          ev("config", I, { product_uuid: I, pieces_per_pack: 2 }),
        ]);
        // C4: la barriera reverse pre-C4 è sollevata: la decisione di
        // archive è accettata e alias/relationship sono rivalutati nel
        // merito (retarget umano esplicito), indipendente libero.
        assert(JSON.stringify(codes(r)) === JSON.stringify([
          "accepted:accepted",
          "accepted:accepted",
          "accepted:accepted",
          "accepted:accepted"]), `catena${hops} ${JSON.stringify(codes(r))}`);
        const aliasNow = (await sql`select product_uuid from
          eye_supremo.eye_identity_aliases where alias_uuid = ${alias}`)[0];
        assert(aliasNow.product_uuid === D, "Alias catena non retargetato");
      }
      // C4: confirm_same alias-only, alias superseded retarget e
      // tombstone config/tracking su C non sono più bloccati dalla
      // closure reverse: decisioni accettate, effetti nel merito.
      {
        const B = uuid(), C = uuid(), D = uuid(), alias = uuid();
        await seedProduct(B, "deconly B"); await seedProduct(D, "deconly D");
        await seedProduct(C, "deconly C", "merged", B);
        const ap = await seedAlias(alias, C, "deconly alias");
        await sql`insert into eye_supremo.eye_identity_product_configs(
            product_uuid, pieces_per_pack, revision) values (${C}, 5, 1)`;
        await sql`insert into eye_supremo.eye_identity_product_tracking(
            product_uuid, enabled, revision) values (${C}, true, 1)`;
        const root = uuid(), dec = uuid();
        const r = await push([
          ev("decision", root, { decision_uuid: root, action: "archive",
                                 actor: "admin", product_uuid: B }),
          ev("decision", dec, { decision_uuid: dec, action: "confirm_same",
                                actor: "admin", alias_uuid: alias }),
          ev("alias", alias, { ...ap, product_uuid: D, status: "superseded" },
             { base_revision: 1 }),
          ev("config", C, { product_uuid: C }, { base_revision: 1 }),
          ev("tracking", C, { product_uuid: C, enabled: false },
             { base_revision: 1 }),
        ]);
        assert(codes(r).every((c: string) => c === "accepted:accepted"),
          JSON.stringify(codes(r)));
      }
      {
        const B = uuid(), X = uuid(), D = uuid(), C = uuid(), alias = uuid();
        await seedProduct(B, "merge B"); await seedProduct(X, "merge X");
        await seedProduct(D, "merge D");
        await seedProduct(C, "merge C", "merged", B);
        const ap = await seedAlias(alias, C, "merge alias");
        const root = uuid();
        const r = await push([
          ev("decision", root, { decision_uuid: root, action: "merge",
            actor: "admin", product_uuid: B, related_product_uuid: X }),
          ev("alias", alias, { ...ap, product_uuid: D }, { base_revision: 1 }),
        ]);
        // C4: decisione merge accettata, retarget alias nel merito.
        assert(codes(r)[1] === "accepted:accepted",
          JSON.stringify(codes(r)));
        const B2 = uuid(), X2 = uuid(), D2 = uuid(), C2 = uuid(), alias2 = uuid();
        await seedProduct(B2, "proot B"); await seedProduct(X2, "proot X");
        await seedProduct(D2, "proot D");
        await seedProduct(C2, "proot C", "merged", B2);
        const ap2 = await seedAlias(alias2, C2, "proot alias");
        const r2 = await push([
          ev("product", B2, { product_uuid: B2,
            canonical_name: `Verifica proot B ${B2.slice(0, 8)}`,
            normalized_name: `verifica proot b ${B2.slice(0, 8)}`,
            status: "merged", merged_into_uuid: X2,
            identity_state: "confirmed" },
            { base_revision: 1, change_type: "merge" }),
          ev("alias", alias2, { ...ap2, product_uuid: D2 },
             { base_revision: 1 }),
        ]);
        // C4: prodotto merged accettato, retarget alias nel merito.
        assert(codes(r2)[1] === "accepted:accepted",
          JSON.stringify(codes(r2)));
      }
      // Cap8 decision_effect con root a catena: resta chiuso, alias fermo.
      {
        const B = uuid(), D = uuid(), C = uuid(), alias = uuid();
        await seedProduct(B, "capcat B"); await seedProduct(D, "capcat D");
        await seedProduct(C, "capcat C", "merged", B);
        const ap = await seedAlias(alias, C, "capcat alias");
        const event = ev("alias", alias, { ...ap, product_uuid: D },
                         { base_revision: 1 });
        await seedOutcomes(event, 8, "rejected",
          "decision_effect_suspended_until_c4", "now() - interval '2 hours'");
        const root = uuid();
        const r = await push([
          ev("decision", root, { decision_uuid: root, action: "archive",
                                 actor: "admin", product_uuid: B }),
          { ...event, device_counter: ++counter },
        ]);
        assert(r.results[1].recoverable_cap_exceeded === true &&
               r.results[1].code === "decision_effect_suspended_until_c4",
          JSON.stringify(r.results));
        const aliasNow = (await sql`select product_uuid from
          eye_supremo.eye_identity_aliases where alias_uuid = ${alias}`)[0];
        assert(aliasNow.product_uuid === C, "Alias cap catena spostato");
      }
      // Fan-out: 300 alias centrali su B, root archive, indipendente libero.
      {
        const B = uuid(), I = uuid();
        await seedProduct(B, "fanout B"); await seedProduct(I, "fanout I");
        for (let i = 0; i < 300; i++) {
          await seedAlias(uuid(), B, `fanout ${i}`);
        }
        const root = uuid();
        const started = Date.now();
        const r = await push([
          ev("decision", root, { decision_uuid: root, action: "archive",
                                 actor: "admin", product_uuid: B }),
          ev("config", I, { product_uuid: I, pieces_per_pack: 3 }),
        ]);
        assert(codes(r)[1] === "accepted:accepted" &&
               Date.now() - started < 3000,
          `fanout ${JSON.stringify(codes(r))} ${Date.now() - started}ms`);
      }

      // 6. Ack clamp: seed 999999 -> max seq change reale.
      {
        const prod = uuid(); await seedProduct(prod, "ackseed");
        await sql`update eye_supremo.eye_identity_devices
                   set last_acked_seq = 999999 where device_id = ${device}`;
        const r = await push([
          ev("config", prod, { product_uuid: prod, pieces_per_pack: 1 })]);
        assert(r.results[0].status === "accepted" &&
               r.last_acked_seq === r.results[0].seq,
          JSON.stringify(r));
      }
      // Evidence referente alias oltre 25 invalidi / decisione oltre 201
      // incoerenti / change matching oltre 20 di altre revisioni.
      {
        const prod = uuid();
        await seedProduct(prod, "refalias", "active", null, "provisional");
        for (let i = 0; i < 25; i++) {
          const a = uuid();
          const payload = { alias_uuid: a, product_uuid: prod,
            scope: "supplier", supplier_key: "123",
            supplier_key_weak: false,
            description: `INVALIDO ${i} ${a.slice(0, 8)}`,
            normalized: `invalido ${i} ${a.slice(0, 8)}`,
            supplier_code: `INV${i}`, supplier_code_normalized: `INV${i}`,
            status: "confirmed", method: "human", decided_by: "admin" };
          await sql`insert into eye_supremo.eye_identity_aliases(alias_uuid,
              product_uuid, scope, supplier_key, supplier_key_weak,
              description, normalized, supplier_code,
              supplier_code_normalized, status, method, decided_by, revision)
            values (${a}, ${prod}, 'supplier', '123', false,
                    ${payload.description}, ${payload.normalized},
                    ${payload.supplier_code},
                    ${payload.supplier_code_normalized},
                    'confirmed', 'human', 'admin', 1)`;
          await seedChange("alias", a, 1, payload);
        }
        const valid = uuid();
        const vp = { alias_uuid: valid, product_uuid: prod, scope: "global",
          description: `VALIDO REF ${valid.slice(0, 8)}`,
          normalized: `valido ref ${valid.slice(0, 8)}`, status: "confirmed",
          method: "human", decided_by: "admin" };
        await sql`insert into eye_supremo.eye_identity_aliases(alias_uuid,
            product_uuid, scope, description, normalized, status, method,
            decided_by, revision)
          values (${valid}, ${prod}, 'global', ${vp.description},
                  ${vp.normalized}, 'confirmed', 'human', 'admin', 1)`;
        await seedChange("alias", valid, 1, vp);
        const r = await push([
          ev("config", prod, { product_uuid: prod, pieces_per_pack: 2 })]);
        assert(codes(r)[0] === "accepted:accepted",
          `refalias ${JSON.stringify(codes(r))}`);
      }
      {
        const prod = uuid(), other = uuid(), otherAlias = uuid();
        await seedProduct(prod, "refdec", "active", null, "provisional");
        await seedProduct(other, "refdec other");
        await seedAlias(otherAlias, other, "refdec altro");
        const validDec = uuid();
        const vdp = { decision_uuid: validDec, action: "confirm_same",
          actor: "admin", product_uuid: prod };
        await sql`insert into eye_supremo.eye_identity_decisions(
            decision_uuid, action, actor, device_id, product_uuid, created_at)
          values (${validDec}, 'confirm_same', 'admin', ${seedDevice}, ${prod},
                  now() - interval '2 days')`;
        await seedChange("decision", validDec, 1, vdp);
        for (let i = 0; i < 201; i++) {
          const d = uuid();
          const dp = { decision_uuid: d, action: "confirm_same",
            actor: "admin", product_uuid: prod, alias_uuid: otherAlias };
          await sql`insert into eye_supremo.eye_identity_decisions(
              decision_uuid, action, actor, device_id, product_uuid,
              alias_uuid, created_at)
            values (${d}, 'confirm_same', 'admin', ${seedDevice}, ${prod},
                    ${otherAlias}, now() - interval '1 hour')`;
          await seedChange("decision", d, 1, dp);
        }
        const r = await push([
          ev("config", prod, { product_uuid: prod, pieces_per_pack: 3 })]);
        assert(codes(r)[0] === "accepted:accepted",
          `refdec ${JSON.stringify(codes(r))}`);
      }
      {
        const prod = uuid(); await seedProduct(prod, "seedchange");
        await sql`insert into eye_supremo.eye_identity_product_configs(
            product_uuid, pieces_per_pack, revision) values (${prod}, 5, 1)`;
        await seedChange("config", prod, 1,
          { product_uuid: prod, pieces_per_pack: 5 });
        for (let i = 0; i < 21; i++) {
          await seedChange("config", prod, 2 + i,
            { product_uuid: prod, pieces_per_pack: 6 });
        }
        const r = await push([
          ev("config", prod, { product_uuid: prod, pieces_per_pack: 5 },
             { base_revision: 1 })]);
        assert(codes(r)[0] === "duplicate:duplicate_content",
          `seedchange ${JSON.stringify(codes(r))}`);
      }

      // 5. Vocabolario outcome esatto: codici inventati/combo mai emesse
      // fail-closed device_counter_reused, nessun replay inventato.
      {
        const prod = uuid(); await seedProduct(prod, "codici");
        let pieces = 10;
        for (const [status, code] of [
          ["conflict", "invented_missing"],
          ["rejected", "invented_invalid"],
          ["rejected", "forbidden_field:product_id"],
          ["conflict", "alias_uuid_invalid"],
          ["rejected", "alias_target_divergent"],
          ["conflict", "row_assertion_row_not_central"],
        ] as const) {
          const event = ev("config", prod,
            { product_uuid: prod, pieces_per_pack: pieces++ });
          await seedOutcomes(event, 1, status, code,
            "now() - interval '2 hours'");
          const exact = await push([event]);
          const retry = await push([{ ...event, device_counter: ++counter }]);
          assert(codes(exact)[0] === "rejected:device_counter_reused" &&
                 codes(retry)[0] === "rejected:device_counter_reused" &&
                 exact.results[0].retry_after_seconds >= 30,
            `${status}/${code} exact=${JSON.stringify(codes(exact))} ` +
            `retry=${JSON.stringify(codes(retry))}`);
        }
        // Template validator e conflict reale restano coerenti/replay.
        const templateEvent = ev("config", prod,
          { product_uuid: prod, pieces_per_pack: pieces++ });
        await seedOutcomes(templateEvent, 1, "rejected",
          "config_name_invalid", "now() - interval '2 hours'");
        const templateReplay = await push([templateEvent]);
        assert(codes(templateReplay)[0] ===
          "rejected:config_name_invalid",
          JSON.stringify(codes(templateReplay)));
        const conflictEvent = ev("config", prod,
          { product_uuid: prod, pieces_per_pack: pieces++ });
        await seedOutcomes(conflictEvent, 1, "conflict",
          "config_reference_missing", "now() - interval '2 hours'");
        const conflictReplay = await push([conflictEvent]);
        assert(codes(conflictReplay)[0] === "conflict:config_reference_missing",
          JSON.stringify(codes(conflictReplay)));
      }

      // 7. Attempts/cap/replay: exact vecchio retry dal recente, futuro
      // incoerente, counter reused retry dichiarato, cap root risolto.
      {
        const prod = uuid(); await seedProduct(prod, "exactold");
        const event = ev("config", prod,
          { product_uuid: prod, pieces_per_pack: 1 });
        const digests = await identityEventDigests(event);
        for (let k = 0; k < 8; k++) {
          const c = k === 0 ? event.device_counter : ++counter;
          await sql`insert into eye_supremo.eye_identity_counter_ledger
              (device_id, device_counter, event_uuid, event_hash, actor)
            values (${device}, ${c}, ${event.event_uuid}, ${digests.event},
                    'admin')`;
          await sql.unsafe(`insert into eye_supremo.eye_identity_event_outcomes
              (event_uuid, device_id, device_counter, event_hash,
               content_hash, status, code, actor, created_at)
            values ($1,$2,$3,$4,$5,'rejected',
                    'decision_effect_suspended_until_c4','admin',
                    ${k === 0 ? "now() - interval '2 hours'" : "now()"})`,
            [event.event_uuid, device, c, digests.event, digests.content]);
        }
        const exact = await push([event]);
        assert(exact.results[0].recoverable_attempts === 8 &&
               exact.results[0].recoverable_cap_exceeded === true &&
               exact.results[0].retry_after_seconds >= 3500,
          `exactold ${JSON.stringify(exact.results)}`);
      }
      {
        const prod = uuid(); await seedProduct(prod, "future");
        const event = ev("config", prod,
          { product_uuid: prod, pieces_per_pack: 2 });
        await seedOutcomes(event, 8, "rejected",
          "decision_effect_suspended_until_c4", "now() + interval '1 day'");
        const exact = await push([event]);
        const retry = await push([{ ...event, device_counter: ++counter }]);
        assert(codes(exact)[0] === "rejected:device_counter_reused" &&
               codes(retry)[0] === "rejected:device_counter_reused",
          `future ${JSON.stringify(codes(exact))} ${JSON.stringify(codes(retry))}`);
      }
      {
        const prod = uuid(); await seedProduct(prod, "counterreuse");
        const first = ev("config", prod,
          { product_uuid: prod, pieces_per_pack: 3 });
        assert(codes(await push([first]))[0] === "accepted:accepted");
        const reused = { ...ev("config", prod,
          { product_uuid: prod, pieces_per_pack: 4 }),
          device_counter: first.device_counter };
        for (let i = 0; i < 3; i++) {
          const r = await push([reused]);
          assert(codes(r)[0] === "rejected:device_counter_reused" &&
                 r.results[0].retry_after_seconds >= 30,
            `counterreuse ${JSON.stringify(r.results)}`);
        }
      }
      {
        const prod = uuid();
        await seedProduct(prod, "resolvedroot", "archived");
        const event = ev("tracking", prod,
          { product_uuid: prod, enabled: false });
        await seedOutcomes(event, 8, "rejected",
          "decision_effect_suspended_until_c4", "now() - interval '2 hours'");
        const root = uuid();
        const r = await push([
          ev("decision", root, { decision_uuid: root, action: "archive",
                                 actor: "admin", product_uuid: prod }),
          { ...event, device_counter: ++counter },
        ]);
        assert(codes(r)[1] === "accepted:accepted",
          `cap resolved root ${JSON.stringify(codes(r))}`);
      }
      {
        // Root assente dal batch non è evidenza: cap resta chiuso.
        const prod = uuid();
        await seedProduct(prod, "absentroot", "archived");
        const event = ev("tracking", prod,
          { product_uuid: prod, enabled: false });
        await seedOutcomes(event, 8, "rejected",
          "decision_effect_suspended_until_c4", "now() - interval '2 hours'");
        const r = await push([{ ...event, device_counter: ++counter }]);
        assert(codes(r)[0] ===
                 "rejected:decision_effect_suspended_until_c4" &&
               r.results[0].recoverable_cap_exceeded === true,
          `cap absent root ${JSON.stringify(r.results)}`);
      }
      {
        // Evidence seed decided_by Cf/formula/C1: mai referente centrale.
        for (const decidedBy of ["system\u200b", "\u200b=2+2", "admin\u0085"]) {
          const prod = uuid(), aliasId = uuid();
          await seedProduct(prod, "evidenza cf", "active", null, "provisional");
          const payload = {
            alias_uuid: aliasId, product_uuid: prod, scope: "global",
            description: `EVIDENZA INVENTATA ${aliasId.slice(0, 8)}`,
            normalized: `evidenza inventata ${aliasId.slice(0, 8)}`,
            status: "confirmed", method: "human", decided_by: decidedBy,
          };
          await sql`insert into eye_supremo.eye_identity_aliases(
              alias_uuid, product_uuid, scope, description, normalized,
              status, method, decided_by, revision)
            values (${aliasId}, ${prod}, 'global', ${payload.description},
                    ${payload.normalized}, 'confirmed', 'human',
                    ${decidedBy}, 1)`;
          await seedChange("alias", aliasId, 1, payload);
          const r = await push([
            ev("product", prod, provPayload(prod, "evidenza cf")),
            ev("config", prod, { product_uuid: prod, pieces_per_pack: 2 }),
          ]);
          assert(codes(r).every((c: string) => c.startsWith("conflict:")),
            `evidence decided_by ${JSON.stringify(decidedBy)} ${JSON.stringify(codes(r))}`);
        }
      }

      // 4. Decoy firme distinte 25/lato: coppia valida trovata.
      {
        const decoys = 25;
        const A = uuid(), B = uuid(), A1 = uuid(), A2 = uuid(), BV = uuid();
        const shared = `CONDIVISO VALIDO ${A.slice(0, 8)}`;
        const events: any[] = [
          ev("product", A, provPayload(A, "decoy A")),
          ev("product", B, provPayload(B, "decoy B")),
          ev("alias", A1, aliasPayload(A1, A, shared)),
        ];
        const exactDecoys: string[] = [];
        for (const side of ["A", "B"]) {
          for (let i = 0; i < decoys; i++) {
            const desc = `DECOY ESATTO ${side} ${i}`;
            exactDecoys.push(desc);
            const cp = uuid(), ca = uuid();
            await seedProduct(cp, `decoy esatto ${side}${i}`);
            await sql`insert into eye_supremo.eye_identity_aliases(
                alias_uuid, product_uuid, scope, description, normalized,
                status, method, decided_by, revision)
              values (${ca}, ${cp}, 'global', ${desc},
                      ${desc.toLowerCase()}, 'confirmed', 'human', 'admin', 1)`;
          }
        }
        for (let i = 0; i < decoys; i++) {
          const d = uuid();
          events.push(ev("alias", d, aliasPayload(d, B, `DECOY ESATTO B ${i}`)));
        }
        const bvIndex = events.length;
        events.push(ev("alias", BV, aliasPayload(BV, B, shared)));
        for (let i = 0; i < decoys; i++) {
          const d = uuid();
          events.push(ev("alias", d, aliasPayload(d, A, `DECOY ESATTO A ${i}`)));
        }
        const a2Index = events.length;
        events.push(ev("alias", A2,
          aliasPayload(A2, A, `ALT VALIDO ${A2.slice(0, 8)}`)));
        const rel = uuid();
        const relIndex = events.length;
        events.push(ev("relationship", rel, { relationship_uuid: rel,
          source_uuid: A, target_uuid: B, relation_type: "variant_of",
          status: "confirmed", method: "human", decided_by: "admin" }));
        const started = Date.now();
        const r = await push(events);
        const elapsed = Date.now() - started;
        assert(codes(r)[0] === "accepted:accepted" &&
               codes(r)[1] === "accepted:accepted" &&
               codes(r)[bvIndex] === "accepted:accepted" &&
               codes(r)[a2Index] === "accepted:accepted" &&
               codes(r)[relIndex] === "accepted:accepted" &&
               codes(r)[2].startsWith("conflict:") && elapsed < 4000,
          `decoy25 ${elapsed}ms ${JSON.stringify(codes(r))}`);
      }

      // 3. Deadline: prima componente 90 config lenti coperti non
      // affama 11 componenti valide; singoli lenti tra componenti idem.
      await sql.unsafe(`create or replace function eye_supremo.probe_sleep()
        returns trigger language plpgsql as $$
        begin if new.pieces_per_pack >= 100 then perform pg_sleep(0.03); end if;
              return new; end $$;
        create trigger probe_sleep_cfg before insert or update
          on eye_supremo.eye_identity_product_configs
          for each row execute function eye_supremo.probe_sleep();`);
      try {
        const events: any[] = [];
        const P1 = uuid(), A1 = uuid();
        events.push(ev("product", P1, provPayload(P1, "slowfirst")),
          ev("alias", A1, aliasPayload(A1, P1, `SLOWFIRST ${A1.slice(0, 8)}`)));
        for (let i = 0; i < 90; i++) {
          events.push(ev("config", P1,
            { product_uuid: P1, pieces_per_pack: 100 + i },
            { base_revision: i }));
        }
        const validStarts: number[] = [];
        for (let c = 0; c < 11; c++) {
          const prod = uuid(), a = uuid();
          validStarts.push(events.length);
          events.push(ev("product", prod, provPayload(prod, `valid${c}`)),
            ev("alias", a, aliasPayload(a, prod, `VALIDO ${c} ${a.slice(0, 8)}`)),
            ev("config", prod, { product_uuid: prod, pieces_per_pack: 2 }));
        }
        const started = Date.now();
        const r = await push(events);
        const elapsed = Date.now() - started;
        assert(elapsed < 5000, `deadline elapsed ${elapsed}ms`);
        assert(codes(r)[0] === "accepted:accepted" &&
               codes(r)[1] === "accepted:accepted",
          JSON.stringify(codes(r).slice(0, 4)));
        const deferred = r.results.slice(2, 92).filter((x: any) =>
          x.code === "dependency_missing_central").length;
        assert(deferred > 50, `deferred config ${deferred}`);
        for (const start of validStarts) {
          assert(codes(r).slice(start, start + 3).every((c: string) =>
            c === "accepted:accepted"),
            `valid component ${start} ${JSON.stringify(codes(r).slice(start, start + 3))}`);
        }
        // Singoli lenti tra componenti.
        const compEvents = (label: string) => {
          const prod = uuid(), a = uuid();
          return [
            ev("product", prod, provPayload(prod, label)),
            ev("alias", a, aliasPayload(a, prod,
              `${label.toUpperCase()} ${a.slice(0, 8)}`)),
            ev("config", prod, { product_uuid: prod, pieces_per_pack: 2 }),
          ];
        };
        const singletonEvents = async (label: string, n: number) => {
          const list: any[] = [];
          for (let i = 0; i < n; i++) {
            const prod = uuid();
            await seedProduct(prod, `${label} ${i}`);
            list.push(ev("config", prod,
              { product_uuid: prod, pieces_per_pack: 100 + i }));
          }
          return list;
        };
        const mixed: any[] = [...compEvents("mixeduno")];
        mixed.push(...await singletonEvents("singolo uno", 40));
        const comp2Start = mixed.length;
        mixed.push(...compEvents("mixeddue"));
        mixed.push(...await singletonEvents("singolo due", 40));
        const comp3Start = mixed.length;
        mixed.push(...compEvents("mixedtre"));
        const mixedStarted = Date.now();
        const mixedResult = await push(mixed);
        const mixedElapsed = Date.now() - mixedStarted;
        assert(mixedElapsed < 5000, `mixed elapsed ${mixedElapsed}ms`);
        assert(codes(mixedResult).slice(comp2Start, comp2Start + 3)
                 .every((c: string) => c === "accepted:accepted") &&
               codes(mixedResult).slice(comp3Start, comp3Start + 3)
                 .every((c: string) => c === "accepted:accepted"),
          `mixed components ${JSON.stringify(codes(mixedResult))}`);
        const singletonDeferred = mixedResult.results.filter((x: any) =>
          x.code === "dependency_missing_central").length;
        assert(singletonDeferred > 0,
          `singleton deferred ${singletonDeferred}`);
      } finally {
        await sql.unsafe(`drop trigger if exists probe_sleep_cfg
          on eye_supremo.eye_identity_product_configs;
          drop function if exists eye_supremo.probe_sleep();`);
      }
    } finally {
      try { await sql`select pg_advisory_unlock(153001)`; } catch { /* chiuso */ }
      await sql.end();
    }
  },
});
