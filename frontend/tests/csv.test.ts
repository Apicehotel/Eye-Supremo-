import test from "node:test";
import assert from "node:assert/strict";
import { csvOf } from "../src/lib/csv.ts";

test("csvOf quotes separators, quotes and newlines", () => {
  assert.equal(csvOf([["a;b", 'x"y', 3, null]]), '"a;b";"x""y";3;');
});

test("csvOf numeric JS values use the Italian decimal comma like numeric strings", () => {
  // Regressione audit 2026-12-20 (bug 2): i numeri JS uscivano col punto
  // ("12.5") mentre le stringhe numeriche con la virgola; percorsi reali:
  // Costi extra fornitore (c.total numerico) ed export ordini.
  assert.equal(csvOf([[12.5, "12.5", 1234.56, "1234.56"]]), "12,5;12,5;1234,56;1234,56");
  assert.equal(csvOf([[-0.5, 3, 2026]]), "-0,5;3;2026");
  assert.equal(csvOf([[Number.NaN, Number.POSITIVE_INFINITY]]), ";");
  // Testi con numeri e date restano invariati.
  assert.equal(csvOf([["ordine 12.5 del 2026-01-05"]]), "ordine 12.5 del 2026-01-05");
});

test("csvOf NBSP/Cf/fullwidth parity", () => {
  assert.equal(csvOf([["\u00a0-12,50"]]), "-12,50");
  assert.equal(csvOf([["\u00a0testo"]]), "\u00a0testo");
  assert.equal(csvOf([["\u00ad=cmd"]]), "'=cmd");
  assert.equal(csvOf([["\u2064=cmd"]]), "'=cmd");
  assert.equal(csvOf([["＝cmd"]]), "'＝cmd");
});
