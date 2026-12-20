import postgres from "npm:postgres@3.4.7";
import bcrypt from "npm:bcryptjs@2.4.3";
import { IDENTITY_SYNC_ACTIONS, IDENTITY_SYNC_RETRY_AFTER_SECONDS, applyIdentityPush, classifyIdentityDbError, identityRateRetryAfter, identitySyncEnabled, listIdentityConflicts, manageIdentityDevice, pullIdentityChanges, registerIdentityDevice } from "./identity_sync.ts";

const DB_URL = Deno.env.get("SUPABASE_DB_URL")!;
const sql = postgres(DB_URL, { prepare: false, max: 5, idle_timeout: 20, connect_timeout: 5 });
const cors = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "apikey, authorization, content-type",
  "Access-Control-Allow-Methods": "POST, OPTIONS",
};
const json = (body: unknown, status = 200, extraHeaders: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { ...cors, "Content-Type": "application/json", "Cache-Control": "no-store", ...extraHeaders } });
const retryHeaders = (seconds: number) => ({
  "Retry-After": String(Math.max(1, Math.ceil(seconds))),
});
const cleanText = (v: unknown, max = 1000) => String(v ?? "").trim().slice(0, max);
// Destinazione hotel ammessa sul centrale: solo i tre codici degli hotel
// (stesso insieme validato dal backend in central_service). Un valore
// diverso (codice sconosciuto, tipo non stringa, testo sporco) diventa
// null — fattura senza destinazione attribuita — mai un dato sporco in
// colonna e mai un errore che blocchi l'intero upsert della fattura.
const DESTINATION_HOTELS = new Set(["gio", "choco", "brigantino"]);
const validatedDestinationHotel = (v: unknown): string | null => {
  if (typeof v !== "string") return null;
  const code = v.trim().toLowerCase();
  return DESTINATION_HOTELS.has(code) ? code : null;
};
// Username/actor: lunghezza e slice in code point (61 emoji valide).
const sliceCodePoints = (v: string, max: number) => [...v].slice(0, max).join("");
// Cap raw prima del parsing: generoso per gli import legacy (fino a 500
// fatture), ma niente body illimitati in memoria. Le azioni identità hanno
// in più il cap batch stretto del validatore (1 MB + envelope auth).
const MAX_RAW_BODY_BYTES = 16_000_000;
const IDENTITY_MAX_RAW_BYTES = 1_000_000 + 8_192;
async function readRawBody(req: Request): Promise<{ text: string; bytes: number; identityTooLarge?: boolean } | null> {
  const declaredRaw = Number(req.headers.get("content-length") || 0);
  const declared = Number.isFinite(declaredRaw) && declaredRaw > 0 ? declaredRaw : 0;
  if (declared > MAX_RAW_BODY_BYTES) return null;
  if (!req.body) return { text: "", bytes: 0 };
  const reader = req.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  // Sniff action identita una sola volta sul prefisso (max 64 KB): con
  // content-length oltre cap identita si cancella subito dopo il prefisso,
  // senza accumulare fino a 16 MB. Action oltre il prefisso ricade nel
  // cap post-parse (raw.bytes) come prima.
  let sniffed = false;
  let identityBody = false;
  const sniffIdentity = () => {
    sniffed = true;
    const prefixBytes = new Uint8Array(Math.min(total, 65_536));
    let pOff = 0;
    for (const chunk of chunks) {
      const take = Math.min(chunk.byteLength, prefixBytes.byteLength - pOff);
      if (take <= 0) break;
      prefixBytes.set(chunk.slice(0, take), pOff); pOff += take;
    }
    const prefix = new TextDecoder().decode(prefixBytes)
      .replace(/\\u([0-9a-fA-F]{4})/g, (_m, h) => String.fromCharCode(parseInt(h, 16)));
    identityBody = /"action"\s*:\s*"identity_/.test(prefix);
  };
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > MAX_RAW_BODY_BYTES) { await reader.cancel(); return null; }
    chunks.push(value);
    if (!sniffed && (total >= 65_536 || total > IDENTITY_MAX_RAW_BYTES)) {
      sniffIdentity();
    }
    if (identityBody &&
        (declared > IDENTITY_MAX_RAW_BYTES || total > IDENTITY_MAX_RAW_BYTES)) {
      await reader.cancel();
      return { text: "", bytes: total, identityTooLarge: true };
    }
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) { merged.set(chunk, offset); offset += chunk.byteLength; }
  return { text: new TextDecoder().decode(merged), bytes: total };
}
// Rate limit in-memory solo per azioni identità abilitate (flag server
// EYE_IDENTITY_SYNC_ENABLED esattamente "true", trim/case-insensitive):
// identity_shadow_check 120/min, altre azioni identità 60/min per
// IP+username+azione; legacy e flag-off restano esattamente come prima.
const identityRate = new Map<string, { windowStart: number; count: number }>();
let identityInFlight = 0; // max 2: pool condiviso max 5, legacy non affamato
const authFailures = new Map<string, { windowStart: number; count: number }>();
// X-Forwarded-For primo hop: corretto solo se il proxy della piattaforma
// lo imposta/sovrascrive. Senza garanzia di deployment non si passa
// all'ultimo hop ne a header alternativi (spoof/raggruppamento utenti).
function authFailureKey(req: Request, body: any): string {
  const ip = (req.headers.get("x-forwarded-for") || "").split(",")[0].trim() || "unknown";
  const username = typeof body?.username === "string" ? sliceCodePoints(body.username.trim().toLowerCase(), 120) : "";
  return `${ip}|${username}`;
}
function authLockRetryAfter(req: Request, body: any): number {
  const entry = authFailures.get(authFailureKey(req, body));
  if (!entry || entry.count < 10) return 0;
  const remaining = 300_000 - (Date.now() - entry.windowStart);
  return remaining > 0 ? Math.ceil(remaining / 1000) : 0;
}
function recordAuthFailure(req: Request, body: any): void {
  const key = authFailureKey(req, body); const now = Date.now();
  const entry = authFailures.get(key);
  if (!entry || now - entry.windowStart >= 300_000) {
    if (authFailures.size >= 10_000) {
      for (const [k, v] of authFailures) {
        if (now - v.windowStart >= 300_000) authFailures.delete(k);
      }
      if (authFailures.size >= 10_000) {
        const oldest = authFailures.keys().next().value;
        if (oldest) authFailures.delete(oldest);
      }
    }
    authFailures.set(key, { windowStart: now, count: 1 });
  } else entry.count += 1;
}
function identityRateRetryAfterForRequest(req: Request, username: string, action: string): number {
  const ip = (req.headers.get("x-forwarded-for") || "").split(",")[0].trim() || "unknown";
  return identityRateRetryAfter(identityRate, `${ip}|${username}|${action}`, action);
}

async function actor(body: any) {
  if (typeof body?.username !== "string" || [...body.username.trim()].length > 120) return null;
  const username = body.username.trim().toLowerCase();
  const credential = typeof body?.pin === "string" ? body.pin : "";
  if (/^eye1_[a-f0-9]{64}$/.test(credential)) {
    const digest = [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(credential)))].map(x => x.toString(16).padStart(2, "0")).join("");
    const sessions = await sql`
      select u.username,u.role,u.active from eye_supremo.eye_identity_sessions s
      join eye_supremo.eye_central_users u on u.username=s.username
      where s.token_hash=${digest} and u.username=${username} and s.expires_at>now()
        and u.auth_version=s.auth_version and u.active=true and u.role in ('developer','supremo')`;
    return sessions[0] || null;
  }
  const pin = typeof body?.pin === "string" ? cleanText(body.pin, 20) : "";
  if (!username || !/^\d{6,12}$/.test(pin)) return null;
  const rows = await sql`
    select username,pin_hash,role,active
    from eye_supremo.eye_central_users
    where username=${username}
    limit 1
  `;
  const row = rows[0];
  if (!row?.active || !(await bcrypt.compare(pin, row.pin_hash))) return null;
  return row;
}

async function invoicePage(body: any) {
  const limit = Math.max(1, Math.min(Number(body.limit ?? body.p_limit) || 50, 500));
  const offset = Math.max(0, Number(body.offset ?? body.p_offset) || 0);
  const since = body.since ?? body.p_since ?? null;
  const items = since
    ? await sql`
        select i.id,i.source_hash,i.source_filename,i.invoice_number,i.invoice_date,
               i.taxable,i.vat,i.total,i.currency,i.destination_hotel,
               s.ragione_sociale as supplier_name,i.updated_at
        from eye_supremo.eye_central_invoices i
        join eye_supremo.eye_central_suppliers s on s.id=i.supplier_id
        where i.updated_at > ${String(since)}::timestamptz
        order by i.invoice_date desc,i.id
        offset ${offset} limit ${limit}
      `
    : await sql`
        select i.id,i.source_hash,i.source_filename,i.invoice_number,i.invoice_date,
               i.taxable,i.vat,i.total,i.currency,i.destination_hotel,
               s.ragione_sociale as supplier_name,i.updated_at
        from eye_supremo.eye_central_invoices i
        join eye_supremo.eye_central_suppliers s on s.id=i.supplier_id
        order by i.invoice_date desc,i.id
        offset ${offset} limit ${limit}
      `;
  const total = (await sql`select count(*)::int as n from eye_supremo.eye_central_invoices`)[0]?.n ?? 0;
  return { items, offset, limit, total };
}

async function reviewPage(body: any) {
  const limit = Math.max(1, Math.min(Number(body.limit ?? body.p_limit) || 200, 500));
  const offset = Math.max(0, Number(body.offset ?? body.p_offset) || 0);
  const since = body.since ?? body.p_since ?? null;
  const items = since
    ? await sql`
        select sync_uuid,hotel_code,review_date,source,author,rating,room_code,text,updated_at
        from eye_supremo.eye_central_reviews
        where updated_at > ${String(since)}::timestamptz
        order by review_date desc,sync_uuid
        offset ${offset} limit ${limit}
      `
    : await sql`
        select sync_uuid,hotel_code,review_date,source,author,rating,room_code,text,updated_at
        from eye_supremo.eye_central_reviews
        order by review_date desc,sync_uuid
        offset ${offset} limit ${limit}
      `;
  const total = (await sql`select count(*)::int as n from eye_supremo.eye_central_reviews`)[0]?.n ?? 0;
  return { items, offset, limit, total };
}

async function search(body: any) {
  const q = cleanText(body.query, 160);
  // Wildcard LIKE neutralizzate: `%`/`_` nel testo cercato sono letterali,
  // non pattern (stessa regola delle ricerche locali).
  const qLike = q.replace(/\\/g, "\\\\").replace(/%/g, "\\%").replace(/_/g, "\\_");
  const limit = Math.max(1, Math.min(Number(body.limit) || 50, 500));
  const items = q
    ? await sql`
        select *
        from eye_supremo.eye_central_invoice_search
        where supplier_name ilike ${"%" + qLike + "%"}
           or original_description ilike ${"%" + qLike + "%"}
           or normalized_description ilike ${"%" + qLike + "%"}
           or invoice_number ilike ${"%" + qLike + "%"}
        order by invoice_date desc
        limit ${limit}
      `
    : await sql`
        select * from eye_supremo.eye_central_invoice_search
        order by invoice_date desc limit ${limit}
      `;
  return { items, count: items.length };
}

// C6: impronta stabile della riga (descrizione originale normalizzata +
// quantità + totale riga): rileva re-import con righe riordinate o
// modificate a parità di row_key. Stessa formula per ogni re-import,
// calcolata qui dal gateway sui valori effettivamente salvati.
async function rowFingerprint(normalizedDescription: string, quantity: number, lineTotal: number): Promise<string> {
  const input = `row-fingerprint-v1|${normalizedDescription}|${quantity}|${lineTotal}`;
  return [...new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(input)))]
    .map((x) => x.toString(16).padStart(2, "0")).join("");
}

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// C6: identità riga dal contratto product-identity-v1, fail-closed come
// il validatore locale/gateway sync: solo identità applicata affidabile
// in `on` (confirmed/auto_high, banda coerente, prodotto attivo e
// identity_state confirmed). Candidati/suggeriti/shadow/provvisori/
// archiviati/conflict non vengono mai persistiti come identità.
// L'id locale del fornitore (supplier_id_local) non viene mai letto:
// l'autorità è la chiave fornitore centrale (partita IVA/codice fiscale).
interface ValidatedRowIdentity {
  product_uuid: string;
  identity_state: string;
  match_status: string;
  match_band: string;
  match_method: string | null;
  supplier_code: string | null;
  supplier_code_normalized: string | null;
}

function validatedRowIdentity(pi: any): ValidatedRowIdentity | null {
  if (!pi || typeof pi !== "object") return null;
  if (pi.contract_version !== "product-identity-v1") return null;
  if (pi.mode !== "on" || pi.reliable !== true || pi.applied !== true) return null;
  if (typeof pi.product_uuid !== "string" || !UUID_RE.test(pi.product_uuid)) return null;
  if (!["confirmed", "auto_high"].includes(pi.match_status) || pi.match_band !== pi.match_status) return null;
  if (pi.identity_state !== "confirmed" || pi.product_status !== "active") return null;
  return {
    product_uuid: pi.product_uuid.toLowerCase(),
    identity_state: "confirmed",
    match_status: pi.match_status,
    match_band: pi.match_band,
    match_method: typeof pi.match_method === "string" ? pi.match_method.slice(0, 80) : null,
    supplier_code: typeof pi.supplier_code === "string" ? pi.supplier_code.slice(0, 160) : null,
    supplier_code_normalized: typeof pi.supplier_code_normalized === "string"
      ? pi.supplier_code_normalized.slice(0, 160) : null,
  };
}

async function upsertInvoice(body: any) {
  const p = body.invoice || {}, s = body.supplier || {};
  return await sql.begin(async (tx) => {
    const supplierRows = await tx`
      insert into eye_supremo.eye_central_suppliers(ragione_sociale,partita_iva,codice_fiscale)
      values(
        ${cleanText(s.ragione_sociale,240) || "Fornitore non specificato"},
        ${cleanText(s.partita_iva,32) || null},
        ${cleanText(s.codice_fiscale,32) || null}
      )
      on conflict(partita_iva) do update
      set ragione_sociale=excluded.ragione_sociale,
          codice_fiscale=coalesce(excluded.codice_fiscale,eye_supremo.eye_central_suppliers.codice_fiscale)
      returning id
    `;
    const supplierId = supplierRows[0].id;
    const sourceHash = cleanText(body.source_hash,128);
    const invoiceRows = await tx`
      insert into eye_supremo.eye_central_invoices(
        source_hash,source_filename,supplier_id,invoice_number,invoice_date,
        taxable,vat,total,currency,destination_hotel,extracted_text
      ) values(
        ${sourceHash},
        ${cleanText(body.source_filename,260) || "documento"},
        ${supplierId},
        ${cleanText(p.numero,120) || "N/D"},
        ${p.data || null},
        ${Number(p.imponibile || 0)},${Number(p.iva || 0)},${Number(p.totale || 0)},
        ${cleanText(p.valuta,8) || "EUR"},${validatedDestinationHotel(body.destination_hotel)},${body.extracted_text || null}
      )
      on conflict(source_hash) do update set
        source_filename=excluded.source_filename,supplier_id=excluded.supplier_id,
        invoice_number=excluded.invoice_number,invoice_date=excluded.invoice_date,
        taxable=excluded.taxable,vat=excluded.vat,total=excluded.total,currency=excluded.currency,
        destination_hotel=excluded.destination_hotel,extracted_text=excluded.extracted_text,updated_at=now()
      returning id
    `;
    const invoiceId = invoiceRows[0].id;
    // C6: niente più delete cieco delle righe. Ogni riga ha row_key
    // stabile `source_hash:indice` (prodotta all'import XML
    // dell'amministrazione, unica sorgente delle fatture) e fingerprint:
    // upsert per row_key sulle righe `current`, righe sparite marcate
    // `superseded` (mai cancellate: possono avere asserzioni identità),
    // righe tornate `current` riattivate. Le colonne identità esistenti
    // non vengono mai azzerate da un re-import senza contratto valido:
    // un'identità affidabile già presente resta finché un'asserzione
    // (push C6) o un nuovo contratto affidabile non la aggiorna.
    const rows = Array.isArray(body.rows) ? body.rows : [];
    const seenKeys: string[] = [];
    let rowsSuperseded = 0, rowsWithIdentity = 0, rowsIdentitySuspended = 0;
    // Righe legacy senza row_key (create prima di C6): aggancio per
    // posizione PRIMA dell'upsert keyed, in ordine di id crescente,
    // riusando le righe fisiche. Le prime N ricevono la row_key
    // posizionale e vengono aggiornate in place dal loop qui sotto;
    // le eccedenti rispetto al nuovo import diventano `superseded`
    // (mai cancellate). Farlo dopo l'upsert violerebbe l'indice
    // univoco parziale C1 sulle righe current (conteggio uguale:
    // chiave già inserita dal loop) o lascerebbe le legacy come
    // duplicati `current` senza chiave (conteggio minore). Se una
    // riga keyed `current` occupa già quella posizione, la legacy è
    // un duplicato e diventa `superseded`.
    const legacyRows = await tx`
      select id from eye_supremo.eye_central_invoice_rows
      where invoice_id = ${invoiceId} and row_status = 'current' and row_key is null
      order by id`;
    let legacyRowsKeyed = 0, legacyRowsSuperseded = 0;
    for (let index = 0; index < legacyRows.length; index++) {
      const legacyId = legacyRows[index].id;
      let keyed = false;
      if (index < rows.length) {
        const clash = await tx`
          select id from eye_supremo.eye_central_invoice_rows
          where invoice_id = ${invoiceId} and row_status = 'current'
            and row_key = ${`${sourceHash}:${index}`} and id <> ${legacyId}
          limit 1`;
        if (!clash[0]) {
          await tx`
            update eye_supremo.eye_central_invoice_rows set
              row_key = ${`${sourceHash}:${index}`}, row_index = ${index}
            where id = ${legacyId}`;
          keyed = true;
          legacyRowsKeyed++;
        }
      }
      if (!keyed) {
        await tx`
          update eye_supremo.eye_central_invoice_rows set row_status = 'superseded'
          where id = ${legacyId}`;
        legacyRowsSuperseded++;
        rowsSuperseded++;
      }
    }
    for (let index = 0; index < rows.length; index++) {
      const r = rows[index] || {};
      const status = ["product","accounting_excluded","review"].includes(r.analysis_status) ? r.analysis_status : "product";
      const rowKey = `${sourceHash}:${index}`;
      seenKeys.push(rowKey);
      const quantity = Number(r.quantita || 1);
      const lineTotal = Number(r.totale_riga || 0);
      const normalizedDescription = cleanText(r.descrizione_normalizzata || r.descrizione_originale,500) || "riga";
      const fingerprint = await rowFingerprint(normalizedDescription, quantity, lineTotal);
      const identity = validatedRowIdentity(r.product_identity);
      let identityToWrite = identity;
      if (identity) {
        // Mai creare prodotti canonici impliciti da una riga: se il
        // prodotto non è nel registro centrale attivo/confermato,
        // l'asserzione resta sospesa (riga salvata senza identità
        // affidabile) e viaggerà come evento row_assertion in push.
        const central = await tx`
          select status, identity_state from eye_supremo.eye_identity_products
          where product_uuid = ${identity.product_uuid} limit 1`;
        if (!central[0] || central[0].status !== "active" || central[0].identity_state !== "confirmed") {
          identityToWrite = null;
          rowsIdentitySuspended++;
        }
      }
      const existing = await tx`
        select id, product_uuid, identity_reliable, row_status from eye_supremo.eye_central_invoice_rows
        where invoice_id = ${invoiceId} and row_key = ${rowKey}
        order by (row_status = 'current') desc, id limit 1`;
      if (existing[0]) {
        const keepIdentity = !identityToWrite && existing[0].identity_reliable;
        await tx`
          update eye_supremo.eye_central_invoice_rows set
            row_status = 'current',
            original_description = ${cleanText(r.descrizione_originale,500) || "Riga"},
            normalized_description = ${normalizedDescription},
            quantity = ${quantity}, original_unit = ${cleanText(r.unita_originale,30) || null},
            normalized_unit = ${cleanText(r.unita_normalizzata,30) || null},
            unit_price = ${Number(r.prezzo_unitario || 0)}, line_total = ${lineTotal},
            vat_rate = ${r.aliquota_iva == null ? null : Number(r.aliquota_iva)},
            normalized_price = ${r.prezzo_normalizzato == null ? null : Number(r.prezzo_normalizzato)},
            confidence = ${Number(r.confidence ?? 1)}, analysis_status = ${status},
            exclusion_reason = ${cleanText(r.motivo_esclusione,240) || null},
            row_index = ${index}, row_fingerprint = ${fingerprint}
            ${identityToWrite ? tx`
              , product_uuid = ${identityToWrite.product_uuid},
              identity_state = ${identityToWrite.identity_state},
              match_status = ${identityToWrite.match_status},
              match_band = ${identityToWrite.match_band},
              match_method = ${identityToWrite.match_method},
              identity_reliable = true,
              identity_contract_version = 'product-identity-v1',
              supplier_code = ${identityToWrite.supplier_code},
              supplier_code_normalized = ${identityToWrite.supplier_code_normalized},
              identity_revision = identity_revision + 1` : tx``}
          where id = ${existing[0].id}`;
        if (identityToWrite || keepIdentity) rowsWithIdentity++;
      } else {
        await tx`
          insert into eye_supremo.eye_central_invoice_rows(
            invoice_id,original_description,normalized_description,quantity,original_unit,
            normalized_unit,unit_price,line_total,vat_rate,normalized_price,confidence,
            analysis_status,exclusion_reason,row_key,row_index,row_fingerprint,row_status,
            product_uuid,identity_state,match_status,match_band,match_method,
            identity_reliable,identity_contract_version,supplier_code,supplier_code_normalized,
            identity_revision
          ) values(
            ${invoiceId},
            ${cleanText(r.descrizione_originale,500) || "Riga"},
            ${normalizedDescription},
            ${quantity},${cleanText(r.unita_originale,30) || null},
            ${cleanText(r.unita_normalizzata,30) || null},${Number(r.prezzo_unitario || 0)},
            ${lineTotal},${r.aliquota_iva == null ? null : Number(r.aliquota_iva)},
            ${r.prezzo_normalizzato == null ? null : Number(r.prezzo_normalizzato)},
            ${Number(r.confidence ?? 1)},${status},${cleanText(r.motivo_esclusione,240) || null},
            ${rowKey},${index},${fingerprint},'current',
            ${identityToWrite ? identityToWrite.product_uuid : null},
            ${identityToWrite ? identityToWrite.identity_state : null},
            ${identityToWrite ? identityToWrite.match_status : null},
            ${identityToWrite ? identityToWrite.match_band : null},
            ${identityToWrite ? identityToWrite.match_method : null},
            ${identityToWrite ? true : false},
            ${identityToWrite ? "product-identity-v1" : null},
            ${identityToWrite ? identityToWrite.supplier_code : null},
            ${identityToWrite ? identityToWrite.supplier_code_normalized : null},
            ${identityToWrite ? 1 : 0}
          )`;
        if (identityToWrite) rowsWithIdentity++;
      }
    }
    // Righe `current` non più presenti nel nuovo import: superseded,
    // mai cancellate (storico e asserzioni restano riferibili).
    const superseded = await tx`
      update eye_supremo.eye_central_invoice_rows set row_status = 'superseded'
      where invoice_id = ${invoiceId} and row_status = 'current'
        and row_key is not null and not (row_key = any(${seenKeys}))
      returning id`;
    rowsSuperseded += superseded.length;
    return { id: invoiceId, rows: rows.length, rows_superseded: rowsSuperseded,
             rows_with_identity: rowsWithIdentity,
             rows_identity_suspended: rowsIdentitySuspended,
             legacy_rows_keyed: legacyRowsKeyed,
             legacy_rows_superseded: legacyRowsSuperseded,
             legacy_rows_unkeyed: legacyRows.length - legacyRowsKeyed - legacyRowsSuperseded };
  });
}

Deno.serve({port: Number(Deno.env.get("PORT") || 8000)}, async (req) => {
  if (req.method === "OPTIONS") return new Response("ok", { headers: cors });
  if (req.method !== "POST") return json({ error: "Metodo non consentito" }, 405);
  let actionForError = "";
  try {
    const raw = await readRawBody(req);
    if (!raw) return json({ error: "Corpo richiesta troppo grande", code: "body_too_large" }, 413);
    if (raw.identityTooLarge) return json({ error: "Batch identità troppo grande", code: "batch_too_large", persisted: false }, 413);
    let body: any;
    try { body = JSON.parse(raw.text); }
    catch { return json({ error: "JSON non valido", code: "json_invalid" }, 400); }
    if (!body || typeof body !== "object" || Array.isArray(body)) {
      return json({ error: "JSON non valido", code: "json_invalid" }, 400);
    }
    const action = typeof body.action === "string" ? body.action : "";
    actionForError = action;
    // Chiavi sensibili duplicate al top-level: JSON.parse terrebbe
    // l'ultima; fail-closed prima di auth. Scan con profondita/stringhe:
    // chiavi annidate (es. payload decision action) non contano.
    {
      const seen = new Set<string>();
      let depth = 0, inString = false, escaped = false, token = "";
      let duplicate = false;
      for (let i = 0; i < raw.text.length && !duplicate; i++) {
        const ch = raw.text[i];
        if (inString) {
          if (escaped) { token += "\\" + ch; escaped = false; }
          else if (ch === "\\") escaped = true;
          else if (ch === '"') {
            inString = false;
            let j = i + 1;
            while (j < raw.text.length && /\s/.test(raw.text[j])) j++;
            if (depth === 1 && raw.text[j] === ":") {
              let key = token;
              try { key = JSON.parse(`"${token}"`); } catch { duplicate = true; }
              if (seen.has(key)) duplicate = true;
              seen.add(key);
            }
            token = "";
          } else token += ch;
        } else if (ch === '"') { inString = true; token = ""; }
        else if (ch === "{" || ch === "[") depth++;
        else if (ch === "}" || ch === "]") depth--;
      }
      if (duplicate) {
        return json({ error: "JSON non valido", code: "json_invalid" }, 400);
      }
    }
    if (IDENTITY_SYNC_ACTIONS.has(action) &&
        raw.bytes > IDENTITY_MAX_RAW_BYTES) {
      return json({ error: "Batch identità troppo grande", code: "batch_too_large", persisted: false }, 413);
    }
    const authRetryAfter = authLockRetryAfter(req, body);
    if (authRetryAfter > 0) {
      return json({ error: "Troppi tentativi di accesso, riprova tra qualche minuto", code: "auth_rate_limited", retry_after_seconds: authRetryAfter }, 429, retryHeaders(authRetryAfter));
    }
    // Rate identità pre-auth solo a flag acceso: flag off resta legacy.
    const identityRetryAfter = IDENTITY_SYNC_ACTIONS.has(action) &&
        identitySyncEnabled(Deno.env.get("EYE_IDENTITY_SYNC_ENABLED"))
      ? identityRateRetryAfterForRequest(req, typeof body.username === "string" ? sliceCodePoints(body.username.trim().toLowerCase(), 120) : "", action)
      : 0;
    if (identityRetryAfter > 0) {
      return json({ error: "Troppe richieste identità, riprova tra poco", code: "identity_rate_limited", persisted: false, retry_after_seconds: identityRetryAfter }, 429, retryHeaders(identityRetryAfter));
    }
    const a = await actor(body);
    if (!a) {
      recordAuthFailure(req, body);
      return json({ error: "Credenziali centrali non valide" }, 401);
    }
    authFailures.delete(authFailureKey(req, body));
    if (IDENTITY_SYNC_ACTIONS.has(action)) {
      // Flag server spento di default = comportamento legacy esatto (403).
      // C2: register/push persistenti e shadow dry-run con rollback;
      // C3: pull/snapshot in sola lettura; C4: identity_conflicts in sola
      // lettura e decisioni di risoluzione/fusione riattivate nel push.
      if (!identitySyncEnabled(Deno.env.get("EYE_IDENTITY_SYNC_ENABLED")) || !["developer","supremo"].includes(a.role)) {
        return json({ error: "Azione non consentita" }, 403);
      }
      if (identityInFlight >= 2) {
        return json({ error: "Troppe richieste identità concorrenti, riprova tra poco", code: "identity_rate_limited", persisted: false, retry_after_seconds: 2 }, 429, retryHeaders(2));
      }
      identityInFlight += 1;
      try {
      if (raw.bytes > IDENTITY_MAX_RAW_BYTES) {
        return json({ error: "Batch identità troppo grande", code: "batch_too_large", persisted: false }, 413);
      }
      if (action === "identity_register_device") {
        const registered = await registerIdentityDevice(sql, body, typeof a.username === "string" ? a.username : "");
        return json(registered, registered.ok ? 200
          : ["device_revoked", "device_owner_mismatch", "primary_device_mismatch", "device_secret_mismatch", "device_identity_unbound_requires_manual_claim"].includes(String(registered.code))
          ? 409 : 422);
      }
      if (action === "identity_revoke_device" || action === "identity_transfer_primary") {
        const managed = await manageIdentityDevice(sql, body, typeof a.username === "string" ? a.username : "", action);
        return json(managed, managed.ok ? 200
          : ["device_revoked", "device_owner_mismatch", "primary_device_required",
             "primary_revoke_requires_transfer_or_confirm", "device_secret_mismatch",
             "device_identity_unbound_requires_manual_claim"].includes(String(managed.code))
          ? 409 : 422);
      }
      if (action === "identity_conflicts") {
        // C4: elenco conflitti in sola lettura; risoluzione via push.
        const listed = await listIdentityConflicts(
          sql, body, typeof a.username === "string" ? a.username : "");
        return json(listed, listed.ok ? 200
          : ["device_revoked", "device_owner_mismatch", "device_secret_mismatch"].includes(String(listed.code))
          ? 409 : 422);
      }
      if (action === "identity_pull" || action === "identity_snapshot") {
        const pulled = await pullIdentityChanges(
          sql, body, typeof a.username === "string" ? a.username : "",
          action === "identity_snapshot");
        return json(pulled, pulled.ok ? 200
          : ["device_revoked", "device_owner_mismatch", "device_secret_mismatch"].includes(String(pulled.code))
          ? 409 : 422);
      }
      if (action === "identity_catalog_refresh") {
        // C7: refresh del catalogo v2 derivato (sola rigenerazione da
        // registro identità + righe current). Nessuno switch UI: il
        // passaggio della UI online a UUID resta il gate G5.
        const refreshed = await sql`
          select eye_supremo.eye_identity_refresh_catalog() as result`;
        return json({ ok: true, catalog_version: "uuid-v2",
                      ...(refreshed[0]?.result || {}) });
      }
      if (action === "identity_shadow_check" || action === "identity_push") {
        const result = await applyIdentityPush(
          sql, body, typeof a.username === "string" ? a.username : "", raw.bytes,
          action === "identity_shadow_check");
        // Batch malformato early-return: 400, nessun esito per evento.
        return json(result, result.ok ? 200 : result.results.length === 0 ? 400 : 422,
          result.retry_after_seconds ? retryHeaders(result.retry_after_seconds) : {});
      }
      return json({ error: "Sincronizzazione identità non ancora implementata", code: "identity_sync_not_implemented", persisted: false }, 501);
      } finally { identityInFlight -= 1; }
    }
    if (action === "invoice_page") return json({ ok: true, ...(await invoicePage(body)) });
    if (action === "review_page") return json({ ok: true, ...(await reviewPage(body)) });
    if (action === "search_invoices") return json({ ok: true, ...(await search(body)) });
    if (action === "upsert_invoice" && ["developer","supremo"].includes(a.role)) return json({ ok: true, ...(await upsertInvoice(body)) });
    if (action === "upsert_invoices" && ["developer","supremo"].includes(a.role)) {
      const invoices = Array.isArray(body.invoices) ? body.invoices.slice(0,500) : [];
      let imported = 0; const errors:any[] = [];
      for (const item of invoices) {
        try { await upsertInvoice(item); imported++; }
        catch (e) { errors.push({ source_filename:item?.source_filename || "documento", error:e instanceof Error ? e.message : "Errore" }); }
      }
      return json({ ok:true, imported, errors });
    }
    return json({ error: "Azione non consentita" }, 403);
  } catch (e) {
    const dbCode = String((e as any)?.code || "");
    if (!IDENTITY_SYNC_ACTIONS.has(actionForError)) {
      if (["55P03", "57014", "40P01", "40001", "08000", "08003", "08006", "53300", "57P03"].includes(dbCode)) {
        return json({ error: "Centrale temporaneamente non disponibile, riprova", code: "temporarily_unavailable", persisted: false }, 503);
      }
      console.error("eye-central-gateway failed", { code: dbCode || "internal" });
      return json({ error: "Errore remoto", code: "gateway_internal_error" }, 500);
    }
    const errorClass = classifyIdentityDbError(e);
    if (errorClass === "outcome_unknown") {
      return json({ error: "Esito centrale ignoto, riprova con lo stesso counter", code: "outcome_unknown", persisted: false, outcome_unknown: true, retry_after_seconds: IDENTITY_SYNC_RETRY_AFTER_SECONDS }, 503, retryHeaders(IDENTITY_SYNC_RETRY_AFTER_SECONDS));
    }
    if (errorClass === "temporarily_unavailable") {
      // Infra/schema/privilegi/sconosciuto: 503 senza outcome stabile.
      console.error("eye-central-gateway temporarily unavailable", { code: dbCode || "internal" });
      return json({ error: "Centrale temporaneamente non disponibile, riprova", code: "temporarily_unavailable", persisted: false, retry_after_seconds: IDENTITY_SYNC_RETRY_AFTER_SECONDS }, 503, retryHeaders(IDENTITY_SYNC_RETRY_AFTER_SECONDS));
    }
    // Solo veri vincoli dati arrivano qui fuori dal push per-evento.
    console.error("eye-central-gateway data constraint", { code: dbCode });
    return json({ error: "Vincolo dati centrale", code: dbCode === "23505" ? "db_unique_conflict" : `db_constraint:${dbCode}`, persisted: false }, dbCode === "23505" ? 409 : 422);
  }
});