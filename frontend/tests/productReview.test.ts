import assert from "node:assert/strict";
import test from "node:test";
import {
  decisionPayload,
  identityModeLabel,
  newIdempotencyKey,
  reviewActionLabel,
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
    idempotency_key: "review:test",
  });
  assert.ok(newIdempotencyKey().length <= 120);
});
