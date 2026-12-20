import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

// Guardia per lo slice «sistemazione UI/layout» (feat/ui-layout): i fix
// sono di sola presentazione, quindi il test verifica che lo strato di
// consolidamento resti in styles.css e che le tabelle della Scheda
// economica dichiarino i data-label necessari alla vista a schede su
// telefono (senza, la prima cella — nome fornitore — veniva nascosta).
const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
const economicCard = readFileSync(
  new URL("../src/components/ProductEconomicCard.tsx", import.meta.url),
  "utf8",
);

test("styles.css contiene lo strato finale di consolidamento UI/layout", () => {
  assert.ok(css.includes("Sistemazione UI/layout (feat/ui-layout)"));
  // Lo strato deve stare in fondo: le regole storiche duplicate restano
  // legacy sopra di esso e non devono essere spostate sotto.
  const marker = css.indexOf("Sistemazione UI/layout (feat/ui-layout)");
  assert.ok(css.indexOf(".loading::before", marker) > marker);
  assert.ok(css.indexOf("button:focus-visible", marker) > marker);
});

test("scheda economica: tutte le celle dati hanno data-label per la vista mobile a schede", () => {
  assert.ok(economicCard.includes('<td data-label="Fornitore">'));
  assert.ok(economicCard.includes('<td data-label="Acquisti">'));
  assert.ok(economicCard.includes('<td data-label="Data">'));
  assert.ok(economicCard.includes('<td data-label="Prezzo">'));
  assert.ok(economicCard.includes('<td data-label="Variazione">'));
});
