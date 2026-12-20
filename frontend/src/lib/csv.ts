/** CSV con «;» e BOM (Excel italiano), formule neutralizzate. */
const NUMERIC_STRING = /^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?$/;
// Prefissi che Excel/fogli possono ignorare prima di una formula:
// spazi, tab/CR/LF, VT/FF, NBSP e altri spazi Unicode, BOM e
// caratteri zero-width (ZWSP/ZWNJ/ZWJ/word joiner).
const FORMULA_PREFIX = /^[ \t\r\n\v\f\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\p{Cf}]*[=+\-@|%\uff1d\uff0b\uff0d\uff20\uff5c\uff05]/u;

export function csvCell(value: string | number | null | undefined): string {
  if (value == null) return "";
  // Anche i numeri JS usano la virgola decimale italiana, come le stringhe
  // numeriche qui sotto: prima uscivano col punto ("12.5") e in Excel
  // italiano venivano letti come testo o date.
  if (typeof value === "number") return Number.isFinite(value) ? String(value).replace(".", ",") : "";
  let text = String(value);
  // Una stringa puramente numerica (anche negativa, es. "-12,50" da un
  // payload JSON) è un numero per Excel, non una formula: resta numerica
  // senza apostrofo. "-2+3", "=cmd", " +cmd", "@SUM…", tab/CR/NBSP/BOM/
  // zero-width/VT iniziali sono invece formule/DDE e vengono
  // neutralizzati come testo.
  text = text.replace(/\p{Cf}/gu, "");
  const trimmed = text
    .replace(/^[\s\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+/, "")
    .replace(/[\s\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]+$/, "");
  if (NUMERIC_STRING.test(trimmed)) text = trimmed.replace(".", ",");
  else if (FORMULA_PREFIX.test(text)) text = `'${text}`;
  return /[";\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function csvOf(rows: (string | number | null | undefined)[][]): string {
  return rows.map((r) => r.map(csvCell).join(";")).join("\n");
}
