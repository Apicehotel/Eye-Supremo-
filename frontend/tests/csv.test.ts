import test from "node:test";
import assert from "node:assert/strict";
import { csvOf } from "../src/lib/csv.ts";

test("csvOf quotes separators, quotes and newlines", () => {
  assert.equal(csvOf([["a;b", 'x"y', 3, null]]), '"a;b";"x""y";3;');
});

test("csvOf NBSP/Cf/fullwidth parity", () => {
  assert.equal(csvOf([["\u00a0-12,50"]]), "-12,50");
  assert.equal(csvOf([["\u00a0testo"]]), "\u00a0testo");
  assert.equal(csvOf([["\u00ad=cmd"]]), "'=cmd");
  assert.equal(csvOf([["\u2064=cmd"]]), "'=cmd");
  assert.equal(csvOf([["＝cmd"]]), "'＝cmd");
});
