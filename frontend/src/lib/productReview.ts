export type ReviewAction = "same" | "assign" | "create" | "variants" | "different" | "snooze";
export type IdentityMode = "off" | "shadow" | "on";

export const reviewActionLabel = (action: string) => ({
  same: "È lo stesso",
  assign: "Assegna a prodotto scelto",
  create: "Crea nuovo prodotto",
  variants: "Sono varianti",
  different: "Sono diversi",
  snooze: "Decidi più tardi",
  confirm_same: "È lo stesso",
  assign_cluster: "Assegnazione manuale",
  create_product_assign: "Nuovo prodotto e assegnazione",
  create_product: "Nuovo prodotto",
  mark_variants: "Sono varianti",
  mark_different: "Sono diversi",
  undo: "Annullamento",
  set_identity_mode: "Cambio modalità identità",
  auto_assign_cluster: "Assegnazione automatica",
}[action] || action);

export const identityModeLabel = (mode: string) => ({
  off: "Disattivata",
  shadow: "Shadow (decisioni registrate, report invariati)",
  on: "Attiva (decisioni applicate alle righe)",
}[mode] || mode);

export function reviewQueueQuery(filters: {
  status: string;
  caseType?: string;
  band?: string;
  minSpend?: string;
  q?: string;
  category?: string;
  limit?: number;
  offset?: number;
}) {
  const params = new URLSearchParams({
    status: filters.status || "open",
    limit: String(filters.limit || 50),
    offset: String(filters.offset || 0),
  });
  if (filters.caseType) params.set("case_type", filters.caseType);
  if (filters.band) params.set("confidence_band", filters.band);
  if (filters.minSpend) params.set("min_spend_eur", filters.minSpend);
  if (filters.q?.trim()) params.set("q", filters.q.trim());
  if (filters.category?.trim()) params.set("category", filters.category.trim());
  return `/product-identity/review-queue?${params.toString()}`;
}

export function newIdempotencyKey(prefix = "review") {
  const random = globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`;
  return `${prefix}:${random}`.slice(0, 120);
}

export function decisionPayload(input: {
  action: ReviewAction;
  expectedVersion: number;
  targetProductId?: number | null;
  snoozeDays?: number;
  reason?: string;
  product?: Record<string, unknown>;
  previewToken?: string;
  idempotencyKey: string;
}) {
  return {
    action: input.action,
    expected_version: input.expectedVersion,
    // Il prodotto scelto manualmente vale solo per assign: non deve mai
    // trapelare in stesso/varianti/diversi/crea/rimanda.
    target_product_id:
      input.action === "assign" ? input.targetProductId || undefined : undefined,
    snooze_days: input.action === "snooze" ? input.snoozeDays || 30 : undefined,
    reason: input.reason?.trim() || undefined,
    product:
      input.action === "create" || input.action === "variants"
        ? input.product
        : undefined,
    preview_token: input.previewToken || undefined,
    idempotency_key: input.idempotencyKey,
  };
}

export function decisionPayloadSignature(payload: Record<string, unknown>) {
  const normalize = (value: unknown): unknown => {
    if (Array.isArray(value)) return value.map(normalize);
    if (value && typeof value === "object") {
      return Object.fromEntries(
        Object.entries(value as Record<string, unknown>)
          .filter(([, item]) => item !== undefined)
          .sort(([left], [right]) => left.localeCompare(right))
          .map(([key, item]) => [key, normalize(item)]),
      );
    }
    return value;
  };
  return JSON.stringify(normalize(payload));
}

export function reviewCaseActionable(detail: {
  status?: string;
  snoozed_until?: string | null;
} | null | undefined, mode: IdentityMode) {
  if (!detail || mode === "off") return false;
  if (detail.status === "open" || detail.status === "applied") return true;
  if (detail.status !== "snoozed") return false;
  // Un caso rimandato può essere deciso prima della scadenza solo dalla
  // sua scheda esplicita; la scadenza resta mostrata in UI.
  return true;
}

export function reviewPaginationLabel(offset: number, total: number, pageSize = 50) {
  if (!total) return "0 casi";
  const start = Math.min(offset + 1, total);
  const end = Math.min(offset + pageSize, total);
  return `${start}–${Math.max(start, end)} di ${total}`;
}
