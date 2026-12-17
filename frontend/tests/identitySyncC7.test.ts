// C7 catalogo online per UUID: validatore blocco diagnostico `catalog`
// e contratto sorgente delle rotte online v2. Soli dati inventati.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { identityCatalogBlockValid } from "../src/lib/identitySync.ts";

const block = (over: Record<string, unknown> = {}) => ({
  mode: "name", default: "name", gate_g5_approved: false,
  active_catalog: "name-v1", shadow_compare_available: true,
  ...over,
});

test("catalogo C7: default v1 per nome, switch solo con gate G5", () => {
  assert.equal(identityCatalogBlockValid(block()), true);
  assert.equal(identityCatalogBlockValid(block({
    mode: "uuid", gate_g5_approved: true, active_catalog: "uuid-v2",
  })), true);
  // UUID attivo senza gate approvato: incoerente, rifiutato.
  assert.equal(identityCatalogBlockValid(block({
    mode: "uuid", active_catalog: "uuid-v2",
  })), false);
  // Gate approvato ma catalogo attivo ancora v1: incoerente.
  assert.equal(identityCatalogBlockValid(block({
    gate_g5_approved: true,
  })), false);
  assert.equal(identityCatalogBlockValid(block({
    default: "uuid",
  })), false);
  assert.equal(identityCatalogBlockValid(block({
    shadow_compare_available: false,
  })), false);
  assert.equal(identityCatalogBlockValid(block({
    mode: "inventato",
  })), false);
  assert.equal(identityCatalogBlockValid(null), false);
});

test("catalogo C7: rotte online v2 affiancate, v1 resta predefinita", () => {
  const service = readFileSync(
    new URL("../src/lib/supabaseDataService.ts", import.meta.url), "utf8");
  assert.match(service, /eye_identity_product_page/);
  assert.match(service, /eye_identity_product_detail/);
  assert.match(service, /eye_identity_coverage/);
  assert.match(service, /eye_identity_catalog_compare/);
  assert.match(service, /"uuid-v2", serving: "shadow_preview"/);
  // La rotta v1 per nome resta presente e invariata.
  assert.match(service, /eye_central_product_detail/);
  const panel = readFileSync(
    new URL("../src/components/IdentityBootstrapPanel.tsx", import.meta.url), "utf8");
  assert.match(panel, /Catalogo online \(C7\)/);
  assert.match(panel, /gate G5/);
});
