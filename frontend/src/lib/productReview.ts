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
  idempotencyKey: string;
}) {
  return {
    action: input.action,
    expected_version: input.expectedVersion,
    target_product_id: input.targetProductId || undefined,
    snooze_days: input.action === "snooze" ? input.snoozeDays || 30 : undefined,
    reason: input.reason?.trim() || undefined,
    product: input.product,
    idempotency_key: input.idempotencyKey,
  };
}
