import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import {
  decisionPayload,
  decisionPayloadSignature,
  identityModeLabel,
  newIdempotencyKey,
  reviewActionLabel,
  reviewCaseActionable,
  reviewPaginationLabel,
  reviewQueueQuery,
} from "../src/lib/productReview.ts";

test("etichette azioni e modalità identità sono in italiano", () => {
  assert.equal(reviewActionLabel("same"), "È lo stesso");
  assert.equal(reviewActionLabel("mark_variants"), "Sono varianti");
  assert.match(identityModeLabel("shadow"), /report invariati/);
});

test("query coda include solo filtri valorizzati", () => {
  const query = reviewQueueQuery({
    status: "open",
    caseType: "variant_or_same",
    band: "conflict",
    minSpend: "100",
    q: "succo",
    category: "bevande",
  });
  assert.match(query, /status=open/);
  assert.match(query, /case_type=variant_or_same/);
  assert.match(query, /confidence_band=conflict/);
  assert.match(query, /min_spend_eur=100/);
  assert.match(query, /q=succo/);
  assert.match(query, /category=bevande/);
});

test("payload decisione conserva versione e idempotenza", () => {
  const payload = decisionPayload({
    action: "snooze",
    expectedVersion: 3,
    snoozeDays: 7,
    reason: "  controllo  ",
    idempotencyKey: "review:test",
  });
  assert.deepEqual(payload, {
    action: "snooze",
    expected_version: 3,
    target_product_id: undefined,
    snooze_days: 7,
    reason: "controllo",
    product: undefined,
    preview_token: undefined,
    idempotency_key: "review:test",
  });
  assert.ok(newIdempotencyKey().length <= 120);
});

test("target manuale e prodotto non trapelano nelle altre azioni", () => {
  for (const action of ["same", "variants", "different", "create", "snooze"] as const) {
    const payload = decisionPayload({
      action,
      expectedVersion: 2,
      targetProductId: 99,
      snoozeDays: 7,
      product: { name: "Inventato" },
      previewToken: "token",
      idempotencyKey: "review:leak",
    });
    assert.equal(payload.target_product_id, undefined);
    assert.equal(payload.preview_token, "token");
    if (action !== "create" && action !== "variants") {
      assert.equal(payload.product, undefined);
    }
    if (action !== "snooze") assert.equal(payload.snooze_days, undefined);
  }
  assert.equal(
    decisionPayload({
      action: "assign",
      expectedVersion: 2,
      targetProductId: 99,
      idempotencyKey: "review:assign",
    }).target_product_id,
    99,
  );
});

test("signature payload, stati azionabili e paginazione", () => {
  assert.equal(
    decisionPayloadSignature({ b: 2, a: { d: 4, c: 3 } }),
    decisionPayloadSignature({ a: { c: 3, d: 4 }, b: 2 }),
  );
  assert.notEqual(
    decisionPayloadSignature({ reason: "uno" }),
    decisionPayloadSignature({ reason: "due" }),
  );
  assert.equal(reviewCaseActionable({ status: "open" }, "shadow"), true);
  assert.equal(reviewCaseActionable({ status: "resolved" }, "shadow"), false);
  assert.equal(reviewCaseActionable({ status: "stale" }, "on"), false);
  assert.equal(reviewCaseActionable({ status: "open" }, "off"), false);
  assert.equal(reviewPaginationLabel(50, 50), "50–50 di 50");
  assert.equal(reviewPaginationLabel(0, 0), "0 casi");
});

test("anteprima mostra modalità, sorgente, destinazione e snooze", () => {
  const source = readFileSync(
    new URL("../src/pages/ProductReview.tsx", import.meta.url),
    "utf8",
  );
  assert.match(source, /preview\.mode/);
  assert.match(source, /preview\.source_name/);
  assert.match(source, /preview\.new_product_name/);
  assert.match(source, /preview\.target_name/);
  assert.match(source, /preview\.snooze_days/);
  assert.match(source, /product-review-preview-actions/);
  assert.doesNotMatch(source, /pproduct-review-actions/);
});
