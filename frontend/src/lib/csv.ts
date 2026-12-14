/** CSV con «;» e BOM (Excel italiano), formule neutralizzate. */
export function csvCell(value: string | number | null | undefined): string {
  if (value == null) return "";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "";
  let text = String(value);
  // Stringhe che Excel/LibreOffice leggerebbero come formula: apostrofo
  // iniziale (testo). I numeri negativi veri restano numeri (sopra).
  if (/^[ \t]*[=+\-@|]/.test(text)) text = `'${text}`;
  return /[";\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text;
}

export function csvOf(rows: (string | number | null | undefined)[][]): string {
  return rows.map((r) => r.map(csvCell).join(";")).join("\n");
}
