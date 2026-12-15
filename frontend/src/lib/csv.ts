/** CSV con «;» e BOM (Excel italiano), formule neutralizzate. */
const NUMERIC_STRING = /^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)(?:[eE][+-]?\d+)?$/;

export function csvCell(value: string | number | null | undefined): string {
  if (value == null) return "";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "";
  let text = String(value);
  // Una stringa puramente numerica (anche negativa, es. "-12,50" da un
  // payload JSON) è un numero per Excel, non una formula: resta numerica
  // senza apostrofo. "-2+3", "=cmd", " +cmd", "@SUM…", tab/CR iniziali
  // sono invece formule/DDE e vengono neutralizzati come testo.
  const trimmed = text.trim();
  if (!NUMERIC_STRING.test(trimmed) && /^[ \t\r\n]*[=+\-@|%]/.test(text)) text = `'${text}`;
  else if (/^[\t\r]/.test(text)) text = `'${text}`;
  return /[";\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function csvOf(rows: (string | number | null | undefined)[][]): string {
  return rows.map((r) => r.map(csvCell).join(";")).join("\n");
}
