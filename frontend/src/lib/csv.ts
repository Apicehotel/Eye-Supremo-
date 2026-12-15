/** CSV con «;» e BOM (Excel italiano), formule neutralizzate. */
const NUMERIC_STRING = /^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?$/;
// Prefissi che Excel/fogli possono ignorare prima di una formula:
// spazi, tab/CR/LF, VT/FF, NBSP e altri spazi Unicode, BOM e
// caratteri zero-width (ZWSP/ZWNJ/ZWJ/word joiner).
const FORMULA_PREFIX = /^[ \t\r\n\v\f\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff\u200b\u200c\u200d\u2060]*[=+\-@|%]/;
const INVISIBLE_PREFIX = /^[\t\r\v\f\u00a0\ufeff\u200b\u200c\u200d\u2060]/;

export function csvCell(value: string | number | null | undefined): string {
  if (value == null) return "";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "";
  let text = String(value);
  // Una stringa puramente numerica (anche negativa, es. "-12,50" da un
  // payload JSON) è un numero per Excel, non una formula: resta numerica
  // senza apostrofo. "-2+3", "=cmd", " +cmd", "@SUM…", tab/CR/NBSP/BOM/
  // zero-width/VT iniziali sono invece formule/DDE e vengono
  // neutralizzati come testo.
  const trimmed = text
    .replace(/^[\s\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000\ufeff\u200b\u200c\u200d\u2060]+/, "")
    .trim();
  if (!NUMERIC_STRING.test(trimmed) && FORMULA_PREFIX.test(text)) text = `'${text}`;
  else if (INVISIBLE_PREFIX.test(text)) text = `'${text}`;
  return /[";\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function csvOf(rows: (string | number | null | undefined)[][]): string {
  return rows.map((r) => r.map(csvCell).join(";")).join("\n");
}
