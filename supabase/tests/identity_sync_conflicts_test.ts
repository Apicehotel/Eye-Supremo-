// C4 conflitti gateway su Postgres locale di test: soli dati inventati.
// Ignorato senza EYE_IDENTITY_TEST_DB; mai contro Supabase produzione.
import postgres from "npm:postgres@3.4.7";
import {
  applyIdentityPush,
  listIdentityConflicts,
  registerIdentityDevice,
} from "../functions/eye-central-gateway/identity_sync.ts";

function assert(condition: unknown, message = "Assertion failed"): asserts condition {
  if (!condition) throw new Error(message);
}
const databaseUrl = Deno.env.get("EYE_IDENTITY_TEST_DB");
const uuid = () => crypto.randomUUID();

Deno.test({
  name: "identity-sync C4: elenco conflitti, resolve e merge non più sospesi",
  ignore: !databaseUrl, sanitizeOps: false, sanitizeResources: false,
  fn: async () => {
    const parsed = new URL(databaseUrl!);
    assert(["localhost", "127.0.0.1", "[::1]"].includes(parsed.hostname));
    assert(parsed.pathname === "/eye_identity_test");
    const sql = postgres(databaseUrl!, { prepare: false, max: 1, onnotice: () => {} });
    await sql`select pg_advisory_lock(153004)`;
    const device = uuid();
    const secret = `test-only-fake-device-secret-c4-${"0".repeat(26)}`;
    const wrongSecret = `test-only-fake-device-secret-bad-${"0".repeat(25)}`;
    let counter = 0;
    const productPayload = (product: string, name: string) => ({
      product_uuid: product, canonical_name: name,
      normalized_name: name.toLowerCase(), brand: "Marca Inventata",
      flavor: "fragola", content_quantity: 100, content_unit: "g",
      base_unit: "g", status: "active", identity_state: "confirmed",
      referenced_by_confirmed: true, source: "review_queue",
    });
    const event = (entityType: string, entityUuid: string,
                   payload: Record<string, unknown>,
                   over: Record<string, unknown> = {}) => ({
      contract_version: "identity-sync-v1", event_uuid: uuid(),
      device_id: device, device_counter: ++counter,
      entity_type: entityType, entity_uuid: entityUuid,
      change_type: "upsert", base_revision: 0, actor: "admin",
      occurred_at: "2026-12-16T10:00:00Z", payload, ...over,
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
        device_secret: secret, display_name: "PC inventato C4",
        primary_claim: true,
      }, "admin");
      assert(registered.ok === true && registered.primary === true, "register primario");

      const productA = uuid(), productB = uuid();
      const pushed = await applyIdentityPush(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret,
        events: [
          event("product", productA, productPayload(productA, "Prodotto inventato uno")),
          event("product", productB, productPayload(productB, "Prodotto inventato due")),
        ],
      }, "admin", undefined, false);
      assert(pushed.accepted === 2, `push prodotti: ${JSON.stringify(pushed)}`);

      // Conflitto centrale inventato, come lo crea il push divergente.
      const inserted = await sql`
        insert into eye_supremo.eye_identity_conflicts(
          conflict_type, entity_type, entity_key, incumbent, challenger)
        values ('duplicate_product_candidate', 'product',
                ${`product:${productA}`},
                ${sql.json({ product_uuid: productA })},
                ${sql.json({ product_uuid: productB })})
        returning conflict_id`;
      const conflictId = Number(inserted[0].conflict_id);
      assert(conflictId > 0);

      const listed = await listIdentityConflicts(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret,
      }, "admin");
      // Il DB di test è condiviso tra suite: si cerca il proprio conflitto.
      const mine = listed.conflicts.find((c) => c.conflict_id === conflictId);
      assert(listed.ok === true && mine !== undefined && mine.status === "open",
             `elenco conflitti: ${JSON.stringify(listed.conflicts.map((c) => c.conflict_id))}`);

      const wrong = await listIdentityConflicts(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: wrongSecret,
      }, "admin");
      assert(wrong.ok === false && wrong.code === "device_secret_mismatch",
             `segreto errato: ${JSON.stringify(wrong)}`);
      const unknown = await listIdentityConflicts(sql, {
        contract_version: "identity-sync-v1", device_id: uuid(),
        device_secret: secret,
      }, "admin");
      assert(unknown.ok === false && unknown.code === "device_not_registered",
             `dispositivo ignoto: ${JSON.stringify(unknown)}`);

      // Risoluzione umana: decisione resolve_conflict accettata (non più
      // decision_suspended_until_c4) e conflitto chiuso a centrale.
      const decision = uuid();
      const resolved = await applyIdentityPush(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret,
        events: [event("decision", decision, {
          decision_uuid: decision, action: "resolve_conflict", actor: "admin",
          product_uuid: productA, related_product_uuid: productB,
          conflict_id: conflictId,
          after_summary: { conflict_id: conflictId },
        }, { change_type: "conflict_resolved" })],
      }, "admin", undefined, false);
      assert(resolved.results[0].status === "accepted",
             `resolve_conflict: ${JSON.stringify(resolved)}`);
      const afterResolve = await sql`
        select status, resolution_decision_uuid
        from eye_supremo.eye_identity_conflicts where conflict_id = ${conflictId}`;
      assert(afterResolve[0].status === "resolved" &&
             afterResolve[0].resolution_decision_uuid === decision,
             "conflitto risolto a centrale");
      const openList = await listIdentityConflicts(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret,
      }, "admin");
      assert(openList.conflicts.every((c) => c.conflict_id !== conflictId),
             "il conflitto risolto non è più tra gli aperti");

      // Fusione assistita: decisione merge + prodotto merged accettati.
      const mergeDecision = uuid();
      const merged = await applyIdentityPush(sql, {
        contract_version: "identity-sync-v1", device_id: device,
        device_secret: secret,
        events: [
          event("decision", mergeDecision, {
            decision_uuid: mergeDecision, action: "merge", actor: "admin",
            product_uuid: productB, related_product_uuid: productA,
          }, { change_type: "decision" }),
          event("product", productB, {
            ...productPayload(productB, "Prodotto inventato due"),
            status: "merged", merged_into_uuid: productA,
          }, { change_type: "merge", base_revision: 1 }),
        ],
      }, "admin", undefined, false);
      assert(merged.results.every((r) => r.status === "accepted"),
             `merge C4: ${JSON.stringify(merged)}`);
      const productRow = await sql`
        select status, merged_into_uuid from eye_supremo.eye_identity_products
        where product_uuid = ${productB}`;
      assert(productRow[0].status === "merged" &&
             productRow[0].merged_into_uuid === productA,
             "prodotto assorbito merged a centrale");
    } finally {
      await sql`select pg_advisory_unlock(153004)`;
      await sql.end();
    }
  },
});
