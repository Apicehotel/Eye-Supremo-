// C3 pull/snapshot gateway su Postgres locale di test: soli dati inventati.
// Ignorato senza EYE_IDENTITY_TEST_DB; mai contro Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import {
  applyIdentityPush,
  pullIdentityChanges,
  registerIdentityDevice,
} from "../functions/eye-central-gateway/identity_sync.ts";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const uuid = () => crypto.randomUUID();

Deno.test({
  name: "identity-sync C3: pull paginato, snapshot, segreto e dispositivo",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153001)`;
    const device = uuid();
    const secret = `test-only-fake-device-secret-pull-${"0".repeat(24)}`;
    const wrongSecret = `test-only-fake-device-secret-wrong-${"0".repeat(23)}`;
    let counter = 0;
    const productPayload = (product: string, name: string) => ({
      product_uuid: product, canonical_name: name,
      normalized_name: name.toLowerCase(), brand: "Marca Inventata",
      flavor: "fragola", content_quantity: 100, content_unit: "g",
      base_unit: "g", status: "active", identity_state: "confirmed",
      referenced_by_confirmed: true, source: "review_queue",
    });
    const event = (entityUuid: string, payload: Record<string, unknown>) => ({
      contract_version: "identity-sync-v1", event_uuid: uuid(),
      device_id: device, device_counter: ++counter,
      entity_type: "product", entity_uuid: entityUuid,
      change_type: "upsert", base_revision: 0, actor: "admin",
      occurred_at: "2026-12-16T10:00:00Z", payload,
    });
    try {
      await sql.unsafe(`create schema if not exists extensions;
        create extension if not exists pgcrypto with schema extensions;
        do $$ begin
          if not exists(select 1 from pg_roles where rolname='anon') then create role anon; end if;
          if not exists(select 1 from pg_roles where rolname='authenticated') then create role authenticated; end if;
          if not exists(select 1 from pg_roles where rolname='service_role') then create role service_role; end if;
        end $$;
        create schema if not exists eye_supremo;`);
      const c1 = await Deno.readTextFile(
        new URL("../migrations/20261215170000_central_identity_sync_c1.sql", import.meta.url));
      const applied = await sql`
        select to_regclass('eye_supremo.eye_identity_changes') as reg`;
      if (!applied[0].reg) await sql.unsafe(c1);
      const c2 = await Deno.readTextFile(
        new URL("../migrations/20261215220000_central_identity_sync_c2.sql", import.meta.url));
      await sql.unsafe(c2);
      await sql`update eye_supremo.eye_identity_devices
        set is_primary=false, revoked_at=coalesce(revoked_at, now())
        where is_primary and device_id <> ${device}`;

      const registered = await registerIdentityDevice(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, display_name: "PC inventato",
        primary_claim: true,
      }, "admin");
      assert(registered.ok === true && registered.primary === true, "register primario");

      const productA = uuid(), productB = uuid();
      const pushed = await applyIdentityPush(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret,
        events: [
          event(productA, productPayload(productA, "Prodotto inventato uno")),
          event(productB, productPayload(productB, "Prodotto inventato due")),
        ],
      }, "admin", undefined, false);
      assert(pushed.accepted === 2, `push atteso 2 accettati: ${JSON.stringify(pushed)}`);
      const firstSeq = Math.min(...pushed.results.map((r) => Number(r.seq)));
      const lastSeq = Math.max(...pushed.results.map((r) => Number(r.seq)));

      // Dispositivo ignoto e segreto errato: nessun change esposto.
      const unknown = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: uuid(),
        device_secret: secret, since_seq: 0,
      }, "admin");
      assert(unknown.ok === false && unknown.code === "device_not_registered");
      const wrong = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: wrongSecret, since_seq: 0,
      }, "admin");
      assert(wrong.ok === false && wrong.code === "device_secret_mismatch");
      assert(wrong.changes.length === 0);

      // Paginazione: una pagina alla volta, seq strettamente crescente.
      const page1 = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: firstSeq - 1, limit: 1,
      }, "admin");
      assert(page1.ok && page1.changes.length === 1 && page1.has_more === true);
      assert(page1.changes[0].seq === firstSeq && page1.next_since === firstSeq);
      const page2 = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: page1.next_since, limit: 1,
      }, "admin");
      assert(page2.ok && page2.changes.length === 1);
      assert(page2.changes[0].seq === lastSeq);
      const payload = page2.changes[0].payload as Record<string, unknown>;
      assert(payload.canonical_name === "Prodotto inventato due");

      // Oltre la fine: pagina vuota dichiarata, cursore fermo.
      const empty = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: lastSeq,
      }, "admin");
      assert(empty.ok && empty.changes.length === 0 && empty.has_more === false);
      assert(empty.next_since === lastSeq);

      // Snapshot: tetto dichiarato e coerente col change log.
      const snapshot = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: 0, limit: 500,
      }, "admin", true);
      assert(snapshot.ok && typeof snapshot.snapshot_seq === "number");
      assert(snapshot.snapshot_seq! >= lastSeq);
      assert(snapshot.changes.every((c) => Number(c.seq) <= snapshot.snapshot_seq!));
      assert(snapshot.changes.some((c) => c.seq === firstSeq));

      // Snapshot multipagina ancorato: la seconda pagina col tetto
      // dichiarato dalla prima resta coerente e non supera il tetto.
      const snapPage1 = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: firstSeq - 1, limit: 1,
      }, "admin", true);
      assert(snapPage1.ok && snapPage1.has_more === true);
      assert(typeof snapPage1.snapshot_seq === "number");
      const snapPage2 = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: snapPage1.next_since, limit: 1,
        snapshot_seq: snapPage1.snapshot_seq,
      }, "admin", true);
      assert(snapPage2.ok && snapPage2.snapshot_seq === snapPage1.snapshot_seq);
      assert(snapPage2.changes.every((c) => Number(c.seq) <= snapPage1.snapshot_seq!));

      // Tetto incoerente col since richiesto: rifiutato, nessun change.
      const incoherent = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: lastSeq, limit: 1,
        snapshot_seq: lastSeq - 1,
      }, "admin", true);
      assert(incoherent.ok === false && incoherent.code === "pull_request_invalid");
      assert(incoherent.changes.length === 0);

      // snapshot_seq sul pull incrementale: campo non ammesso.
      const pullWithCeiling = await pullIdentityChanges(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, since_seq: 0, snapshot_seq: lastSeq,
      }, "admin");
      assert(pullWithCeiling.ok === false &&
        pullWithCeiling.code === "pull_request_invalid");
    } finally {
      await sql`select pg_advisory_unlock(153001)`;
      await sql.end();
    }
  },
});
