// Versione online (sola lettura): il frontend parla direttamente con le Edge Functions
// Supabase `eye-identity` e `eye-central-gateway`, senza backend FastAPI.
// Implementa la stessa interfaccia `DataService` e restituisce oggetti Response, cosi'
// le pagine esistenti non cambiano. Endpoint non coperti rispondono 404 "non disponibile online".
import type { ApiArea, DataService } from "./dataService.ts";
import { HOTELS } from "./reviewLexicon.ts";
import * as reviewsEngine from "./reviewsEngine.ts";
import { ONLINE_SEARCH_FETCH_CAP, onlineCatalogFetchLimit, shapeOnlineCatalogPage, shapeOnlineInvoicePage, shapeOnlineSearchResult } from "./productIdentity.ts";

const env = (import.meta as ImportMeta & { env?: Record<string, string | undefined> }).env || {};
const baseUrl = String(env.VITE_SUPABASE_URL || "").replace(/\/+$/, "");
const publishableKey = String(env.VITE_SUPABASE_PUBLISHABLE_KEY || "");

export const supabaseOnline = env.VITE_EYE_BACKEND === "supabase" && Boolean(baseUrl && publishableKey);

const reply = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const unavailable = () => reply({ detail: "Funzione non disponibile nella versione online" }, 404);

const storedUser = (): { username?: string; can_view_reviews?: boolean } | null => {
  try { return JSON.parse(localStorage.getItem("eye-supremo.user") || "null"); } catch { return null; }
};
const token = () => localStorage.getItem("eye-supremo.session") || "";

async function call(fn: "eye-identity" | "eye-central-gateway", body: object, bearer?: string) {
  const headers: Record<string, string> = { "Content-Type": "application/json", apikey: publishableKey };
  if (bearer) headers.Authorization = `Bearer ${bearer}`;
  try {
    const res = await fetch(`${baseUrl}/functions/v1/${fn}`, { method: "POST", headers, body: JSON.stringify(body) });
    const data = await res.json().catch(() => ({}));
    return { status: res.status, data: data as any };
  } catch {
    return { status: 503, data: { error: "Servizio non raggiungibile" } };
  }
}

// Funzioni RPC di Supabase (schema public): stesse usate dal backend locale, accettano il token di sessione.
async function rpc(name: string, args: object): Promise<Response> {
  try {
    const res = await fetch(`${baseUrl}/rest/v1/rpc/${name}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", apikey: publishableKey },
      body: JSON.stringify({ p_username: storedUser()?.username || "", p_pin: token(), ...args }),
    });
    const data = await res.json().catch(() => ({}));
    if (res.ok) return reply(data);
    const message = String(data?.message || "");
    if (/credenziali/i.test(message)) return reply({ detail: "Sessione scaduta" }, 401);
    return reply({ detail: message || "Operazione non riuscita" }, res.status);
  } catch {
    return reply({ detail: "Servizio non raggiungibile" }, 503);
  }
}
const withEnabled = async (r: Response) => (r.ok ? reply({ enabled: true, ...(await r.json()) }) : r);

const gateway = (body: object) => call("eye-central-gateway", { username: storedUser()?.username || "", pin: token(), ...body });
const failure = (r: { status: number; data: any }) => reply({ detail: r.data?.error || "Operazione non riuscita" }, r.status === 200 ? 500 : r.status);

// ---- Recensioni: scaricate una volta per sessione (poche migliaia) e calcolate nel browser ----
let reviewsCache: Promise<reviewsEngine.Processed> | null = null;
async function loadReviews(): Promise<reviewsEngine.Processed | Response> {
  if (!reviewsCache) {
    reviewsCache = (async () => {
      const all: reviewsEngine.CentralReview[] = [];
      let centralTotal = 0;
      // Limite di lettura dichiarato: al massimo 20.000 recensioni per sessione.
      // Se il centrale ne ha di più, le statistiche lo dichiarano (`truncated`)
      // invece di perdere in silenzio le più vecchie.
      for (let offset = 0; offset < 20000; offset += 500) {
        const r = await rpc("eye_central_review_page", { p_offset: offset, p_limit: 500, p_since: null });
        if (!r.ok) throw r;
        const data = await r.json();
        centralTotal = Number(data.total ?? 0);
        all.push(...(data.items || []));
        if (!(data.items || []).length || all.length >= centralTotal) break;
      }
      const processed = reviewsEngine.process(all);
      processed.stats.truncated = centralTotal > all.length ? 1 : 0;
      if (centralTotal) processed.stats.central_total = centralTotal;
      return processed;
    })();
  }
  try { return await reviewsCache; } catch (e) { reviewsCache = null; return e instanceof Response ? e : reply({ detail: "Recensioni non disponibili" }, 503); }
}

async function reviewsRequest(route: string, url: URL): Promise<Response> {
  if (storedUser()?.can_view_reviews === false) return reply({ detail: "Accesso alle recensioni non autorizzato" }, 403);
  const loaded = await loadReviews();
  if (loaded instanceof Response) return loaded;
  const hotel = url.searchParams.get("hotel_code");
  const scoped = reviewsEngine.forHotel(loaded.valid, hotel);
  if (route === "/hotels") return reply(HOTELS.map((h, i) => ({ id: i + 1, code: h.code, name: h.name, active: true })));
  if (route === "/reviews") {
    const q = (url.searchParams.get("q") || "").trim().toLowerCase();
    const items = q ? scoped.filter((r) => `${r.text} ${r.room || ""} ${r.hotel}`.toLowerCase().includes(q)) : scoped;
    return reply(items);
  }
  if (route === "/reviews/stats") {
    if (!hotel) return reply(loaded.stats);
    const raw = reviewsEngine.forHotel(loaded.all, hotel);
    const valid = reviewsEngine.forHotel(loaded.valid, hotel);
    return reply({ raw: raw.length, expanded: raw.length, normalized: valid.length, valid: valid.length, excluded: raw.filter((r) => !r.valid).length, valid_votes: valid.filter((r) => r.rating !== null).length, without_room: valid.filter((r) => !r.room).length, without_rating: valid.filter((r) => r.rating === null).length, duplicates: raw.filter((r) => r.valid).length - valid.length, truncated: loaded.stats.truncated || 0, central_total: loaded.stats.central_total || raw.length });
  }
  if (route === "/rankings") return reply(reviewsEngine.rankings(scoped, Number(url.searchParams.get("limit")) || 5));
  if (route === "/rankings/timeline") return reply({ rooms: reviewsEngine.roomTimeline(scoped) });
  return unavailable();
}

// ---- Gestione utenti centrali (eye-identity: list_users / create_user / set_pin / set_active) ----
// La UI lavora con id numerici: online li ricaviamo dall'ordine dell'elenco e li risolviamo in username.
let userIds: string[] = [];
const idOf = (username: string) => userIds.indexOf(username) + 1;
const asUser = (u: any) => ({ id: idOf(u.username), username: u.username, display_name: u.display_name, role_name: u.role, active: u.active, can_view_reviews: u.can_view_reviews !== false, pin_configured: true, central: true });

async function listUsers() {
  const r = await call("eye-identity", { action: "list_users" }, token());
  if (r.status === 200) userIds = (r.data.users || []).map((u: any) => u.username);
  return r;
}

async function usersRequest(route: string, method: string, options?: RequestInit): Promise<Response> {
  const body = options?.body ? JSON.parse(String(options.body)) : {};
  const fail = (r: { status: number; data: any }) => reply({ detail: r.data?.error || "Operazione non riuscita" }, r.status);
  if (route === "/auth/users" && method === "GET") {
    const r = await listUsers();
    return r.status === 200 ? reply((r.data.users || []).map(asUser)) : fail(r);
  }
  if (route === "/auth/users" && method === "POST") {
    const r = await call("eye-identity", { action: "create_user", username: body.username, display_name: body.display_name, pin: body.pin, can_view_reviews: body.can_view_reviews }, token());
    if (r.status !== 200) return fail(r);
    await listUsers();
    return reply(asUser(r.data.user));
  }
  const m = route.match(/^\/auth\/users\/(\d+)(\/pin)?$/);
  if (!m) return unavailable();
  const id = Number(m[1]);
  if (!userIds[id - 1]) await listUsers();
  const username = userIds[id - 1];
  if (!username) return reply({ detail: "Utente non trovato" }, 404);
  const self = storedUser()?.username === username;
  if (m[2] && method === "PUT") {
    const r = await call("eye-identity", { action: "set_pin", username, pin: body.pin }, token());
    return r.status === 200 ? reply({ ok: true, user_id: id, reauthenticate: self }) : fail(r);
  }
  if (!m[2] && method === "PATCH") {
    if (self && body.active === false) return reply({ detail: "Non puoi disattivare l'utente attualmente collegato" }, 400);
    const changingReviews = typeof body.can_view_reviews === "boolean";
    const r = await call("eye-identity", changingReviews
      ? { action: "set_reviews_access", username, can_view_reviews: body.can_view_reviews }
      : { action: "set_active", username, active: body.active }, token());
    return r.status === 200 ? reply({ id, active: r.data.user.active, can_view_reviews: r.data.user.can_view_reviews !== false }) : fail(r);
  }
  return unavailable();
}

async function eyeRequest(path: string, options?: RequestInit): Promise<Response> {
  const url = new URL(path, "http://x");
  const route = url.pathname.replace(/\/+$/, "");
  const method = (options?.method || "GET").toUpperCase();

  if (route === "/auth/status") return reply({ configured: true, bootstrap_required: false, central: true });
  if (route === "/auth/login-options") return reply([
    { username: "supremo", display_name: "Supremo", role_name: "supremo" },
    { username: "sviluppatore", display_name: "Sviluppatore", role_name: "developer" },
  ]);
  if (route === "/auth/login" && method === "POST") {
    const body = JSON.parse(String(options?.body || "{}"));
    const r = await call("eye-identity", { action: "login", username: body.username, pin: body.pin });
    if (r.status !== 200) return reply({ detail: r.data?.error || "Accesso non riuscito" }, r.status);
    const u = r.data.user;
    return reply({ session: r.data.token, user: { id: 0, username: u.username, display_name: u.display_name, role_name: u.role, can_view_reviews: u.can_view_reviews !== false } });
  }
  if (route === "/auth/me") {
    const r = await call("eye-identity", { action: "me" }, token());
    return r.status === 200 ? reply({ offline: false, can_view_reviews: r.data.user?.can_view_reviews !== false }) : reply({ detail: "Sessione non valida" }, 401);
  }
  if (route === "/auth/logout" && method === "POST") {
    await call("eye-identity", { action: "logout" }, token());
    return reply({ ok: true });
  }

  if (route === "/auth/users" || route.startsWith("/auth/users/")) return usersRequest(route, method, options);
  if (method !== "GET") return unavailable();
  if (["/hotels", "/reviews", "/reviews/stats", "/rankings", "/rankings/timeline"].includes(route)) return reviewsRequest(route, url);

  const detail = (prefix: string) => (route.startsWith(prefix) ? decodeURIComponent(route.slice(prefix.length)) : "");
  const invoiceHash = detail("/central/invoices/") || detail("/invoice-ref/");
  if (invoiceHash) {
    const r = await rpc("eye_central_invoice_detail", { p_source_hash: invoiceHash });
    if (!r.ok) return r;
    const data = await r.json();
    return data?.invoice_number ? reply({ ...data, source: "central" }) : reply({ detail: "Fattura non trovata" }, 404);
  }
  if (route === "/central/suppliers") {
    return withEnabled(await rpc("eye_central_supplier_page", { p_query: url.searchParams.get("q") || "", p_limit: Number(url.searchParams.get("limit")) || 2000 }));
  }
  const supplierId = detail("/central/suppliers/");
  if (supplierId) {
    const r = await rpc("eye_central_supplier_detail", { p_supplier_id: supplierId });
    if (!r.ok) return r;
    const data = await r.json();
    // Tetti della RPC dichiarati: max 100 fatture e 30 voci; la UI li
    // segnala quando l'elenco è al limite, invece di presentarli come totali.
    return data?.supplier ? reply({ ...data, invoices_limit: 100, invoices_at_limit: (data.invoices || []).length >= 100, categories_limit: 30, categories_at_limit: (data.categories || []).length >= 30 }) : reply({ detail: "Fornitore non trovato" }, 404);
  }
  const productName = detail("/central/products/");
  if (productName) {
    const r = await rpc("eye_central_product_detail", { p_canonical_name: productName });
    if (!r.ok) return r;
    const data = await r.json();
    return data?.product ? reply(data) : reply({ detail: "Prodotto non trovato" }, 404);
  }
  // C7: catalogo v2 per UUID, superficie affiancata e mai predefinita.
  // La UI usa la v1 per nome finché il gate G5 non approva lo switch;
  // queste rotte servono al confronto shadow e alla consultazione per
  // UUID quando il gate sarà approvato. Shape validata fail-closed:
  // totale incoerente con la pagina = risposta rifiutata.
  if (route === "/central/catalog-v2/products") {
    const limit = Math.min(Math.max(Number(url.searchParams.get("limit")) || 200, 1), 500);
    const offset = Math.max(Number(url.searchParams.get("offset")) || 0, 0);
    const r = await rpc("eye_identity_product_page", {
      p_query: url.searchParams.get("q") || "", p_limit: limit, p_offset: offset,
    });
    if (!r.ok) return r;
    const data = await r.json();
    const items = Array.isArray(data?.items) ? data.items : null;
    const total = typeof data?.total === "number" ? data.total : null;
    if (!items || total === null || total < 0 || items.length > limit ||
        offset + items.length > total ||
        items.some((item: any) => typeof item?.product_uuid !== "string" ||
          !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(item.product_uuid))) {
      return reply({ detail: "Catalogo UUID non disponibile o incoerente" }, 502);
    }
    return reply({
      items, total, limit, offset, rpc_limit: 500,
      has_more: offset + items.length < total,
      truncated: offset + items.length < total,
      catalog_version: "uuid-v2", serving: "shadow_preview",
    });
  }
  if (route === "/central/catalog-v2/coverage") {
    const r = await rpc("eye_identity_coverage", {});
    if (!r.ok) return r;
    const data = await r.json();
    return data?.catalog_version === "uuid-v2"
      ? reply({ ...data, serving: "shadow_preview" })
      : reply({ detail: "Coverage UUID non disponibile" }, 502);
  }
  if (route === "/central/catalog-v2/compare") {
    const r = await rpc("eye_identity_catalog_compare", { p_query: url.searchParams.get("q") || "" });
    if (!r.ok) return r;
    const data = await r.json();
    return typeof data?.v1?.total === "number" && typeof data?.v2?.total === "number" &&
        Array.isArray(data?.divergences)
      ? reply({ ...data, serving: "shadow_preview" })
      : reply({ detail: "Confronto catalogo non disponibile" }, 502);
  }
  const productUuid = detail("/central/catalog-v2/products/");
  if (productUuid) {
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(productUuid)) {
      return reply({ detail: "UUID prodotto non valido" }, 400);
    }
    const r = await rpc("eye_identity_product_detail", { p_product_uuid: productUuid });
    if (!r.ok) return r;
    const data = await r.json();
    return data?.product ? reply({ ...data, serving: "shadow_preview" })
      : reply({ detail: "Prodotto non trovato" }, 404);
  }

  if (route === "/central/invoices") {
    const q = (url.searchParams.get("q") || "").trim();
    const limit = Number(url.searchParams.get("limit")) || 50;
    const offset = Number(url.searchParams.get("offset")) || 0;
    if (q) {
      // Perimetro sufficiente dichiarato: si scarica fino al cap gateway
      // (500), poi tier/diversificazione e limit+offset reali in UI.
      // identity_preview_offset è inoltrato al gateway (se lo supporta)
      // e comunque applicato/dichiarato nello shaping preview separata.
      const previewOffset = Math.max(0, Number(url.searchParams.get("identity_preview_offset")) || 0);
      const r = await gateway({
        action: "search_invoices", query: q, limit: ONLINE_SEARCH_FETCH_CAP,
        identity_preview_offset: previewOffset,
        identity_preview_limit: limit,
      });
      if (r.status !== 200) return failure(r);
      return reply(shapeOnlineSearchResult({
        fetched: r.data.items || [],
        gateway: r.data,
        limit,
        offset,
        fetchCap: ONLINE_SEARCH_FETCH_CAP,
        identityPreviewOffset: previewOffset,
        identityPreviewLimit: limit,
      }));
    }
    const r = await gateway({ action: "invoice_page", limit, offset });
    if (r.status !== 200) return failure(r);
    return reply(shapeOnlineInvoicePage(r.data, { limit, offset }));
  }
  return unavailable();
}

// Area "core": elenchi che il backend locale arricchisce con regole Python; online arriva il catalogo grezzo.
async function coreRequest(path: string, options?: RequestInit): Promise<Response> {
  const url = new URL(path, "http://x");
  const route = url.pathname.replace(/\/+$/, "");
  if ((options?.method || "GET").toUpperCase() !== "GET") return unavailable();
  if (route === "/products/top-purchases") {
    // Classifica completa dei prodotti piu' comprati: la RPC ordina per
    // purchases sull'intero catalogo centrale (la page alfabetica cap 500
    // non basta per una Top 5 reale). Shape validata fail-closed; se la
    // RPC non e' ancora applicata sul centrale la rotta propaga l'errore
    // e la Home dichiara la classifica non attiva, senza numeri parziali.
    const rawLimit = Number(url.searchParams.get("limit"));
    const limit = Number.isInteger(rawLimit) && rawLimit > 0 ? Math.min(rawLimit, 100) : 5;
    const r = await rpc("eye_central_product_top_purchases", { p_limit: limit });
    if (!r.ok) return r;
    const data = await r.json();
    const items = Array.isArray(data?.items) ? data.items : null;
    const total = typeof data?.total === "number" ? data.total : null;
    const ranked = typeof data?.ranked === "number" ? data.ranked : null;
    if (!items || total === null || ranked === null || total < 0 || ranked < 0 ||
        ranked > total || items.length > limit ||
        items.some((item: any) => typeof item?.nome_canonico !== "string" ||
          typeof item?.purchases !== "number")) {
      return reply({ detail: "Classifica prodotti non disponibile o incoerente" }, 502);
    }
    // Filtro tipo voce centrale (migrazione 20261219120000): se la RPC lo
    // dichiara, lo si propaga alla Home che lo mostra come classificazione
    // calcolata sul centrale; se assente (RPC precedente) resta null e la
    // Home non dichiara nessun filtro.
    const etf = (data as any)?.entry_type_filter;
    const entryTypeFilter = etf && typeof etf === 'object' &&
      etf.enabled === true && etf.basis === 'central_calculated' &&
      typeof etf.excluded_total === 'number' && etf.excluded_total >= 0
      ? etf : null;
    return reply({ items, total, ranked, limit, entry_type_filter: entryTypeFilter });
  }
  if (route === "/products") {
    const rawLimit = Number(url.searchParams.get("limit"));
    const limit = Number.isInteger(rawLimit) && rawLimit > 0
      ? Math.min(rawLimit, 500) : 200;
    const rawSkip = Number(url.searchParams.get("skip"));
    const skip = Number.isInteger(rawSkip) && rawSkip > 0 ? rawSkip : 0;
    // Skip raggiungibile: fetch skip+limit entro il cap 500, poi slice
    // nello shaping (overcap/totale malformato dichiarati lì).
    const fetchLimit = onlineCatalogFetchLimit(limit, skip);
    const r = await rpc("eye_central_product_page", { p_query: url.searchParams.get("q") || "", p_limit: fetchLimit });
    if (!r.ok) return r;
    const data = await r.json();
    const shaped = shapeOnlineCatalogPage(data, { limit, skip });
    if (!url.searchParams.get("meta")) return reply(shaped.items);
    return reply(shaped);
  }
  if (route === "/product-config" || route === "/product-tracking") return reply({});
  return unavailable();
}

export const supabaseDataService: DataService = {
  async request<T>(area: ApiArea, path: string, options?: RequestInit) {
    const response = await supabaseDataService.raw(area, path, options);
    if (!response.ok) throw response;
    return response.json() as Promise<T>;
  },
  raw: async (area, path, options) => (area === "eye" ? eyeRequest(path, options) : coreRequest(path, options)),
};
