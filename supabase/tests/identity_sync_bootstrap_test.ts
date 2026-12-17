// C5 bootstrap guidato su Postgres locale di test: caricamento primario
// riprendibile e idempotente (simulazione locale, mai produzione).
// Ignorato senza EYE_IDENTITY_TEST_DB.
import postgres from "npm:postgres@3.4.7";
import {
  applyIdentityPush,
  registerIdentityDevice,
} from "../functions/eye-central-gateway/identity_sync.ts";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const uuid = () => crypto.randomUUID();

Deno.test({
  name: "identity-sync C5: caricamento primario in batch, interruzione e ripresa senza duplicati",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153005)`;
    const device = uuid();
    const secret = `test-only-fake-device-secret-c5-${"0".repeat(26)}`;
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
        device_secret: secret, display_name: "PC primario inventato",
        primary_claim: true,
      }, "admin");
      assert(registered.ok === true && registered.primary === true,
             "registrazione primario C5");

      // Snapshot primario simulato: 3 prodotti, caricati in 2 batch.
      const products = [uuid(), uuid(), uuid()];
      const batch1 = [
        event(products[0], productPayload(products[0], "Prodotto inventato uno")),
        event(products[1], productPayload(products[1], "Prodotto inventato due")),
      ];
      const batch2 = [
        event(products[2], productPayload(products[2], "Prodotto inventato tre")),
      ];
      const push = (events: unknown[]) => applyIdentityPush(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret, events,
      }, "admin", undefined, false);

      const first = await push(batch1);
      assert(first.accepted === 2, `batch 1: ${JSON.stringify(first)}`);

      // Interruzione simulata: la ripresa rispedisce lo stesso batch 1
      // (stessi event_uuid) e poi il batch 2. Nessun duplicato centrale.
      const replay = await push(batch1);
      assert(replay.accepted === 0 && replay.duplicate === 2,
             `replay batch 1 idempotente: ${JSON.stringify(replay)}`);
      const second = await push(batch2);
      assert(second.accepted === 1, `batch 2: ${JSON.stringify(second)}`);

      const rows = await sql`
        select count(*)::int as total from eye_supremo.eye_identity_products
        where product_uuid in (${products[0]}, ${products[1]}, ${products[2]})`;
      assert(rows[0].total === 3, "tre prodotti centrali, nessun duplicato");
      const changes = await sql`
        select count(*)::int as total from eye_supremo.eye_identity_changes
        where device_id = ${device}`;
      assert(changes[0].total === 3,
             `change log del run: 3 eventi, non ${changes[0].total}`);
    } finally {
      await sql`select pg_advisory_unlock(153005)`;
      await sql.end();
    }
  },
});
