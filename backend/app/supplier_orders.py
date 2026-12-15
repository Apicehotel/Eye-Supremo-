"""Ordini per fornitore: le stesse viste di un foglio ordini (dettaglio, riepilogo, consegne, prezzi,
registro fatture, verifiche), calcolate dalle righe fattura già presenti in app.

Non si inventa nulla: numero d'ordine, data d'ordine, DDT e codice articolo non sono nei dati importati,
quindi la data di riferimento è quella della fattura e gli articoli si raggruppano per descrizione.
"""
from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation

import asyncio
import re

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from datetime import datetime

from .db_migrations import normalize_supplier_code
from .models import CentralInvoiceCache, Invoice, InvoiceRow, Product, ProductAlias, Supplier, SupplierOrderSheet
from .normalization import fill_normalized_price, normalize_text, normalize_unit
from .product_identity import get_product_identity_mode
from .supplier_order_sheet import (
    HISTORY_DETAIL_DEFAULT_LIMIT,
    LIST_CAP,
    _capped_fields,
    _history_window,
    _pagination_meta,
    sheet_identity_key,
    sheet_internal_key,
    sheet_key_type,
    sheet_original_key,
)
from .product_identity_integration import (
    canonical_uuid,
    finite_float,
    identity_mode_semantics,
    load_row_identities,
    row_identity_payload,
    supplier_occurrence_key,
    validate_central_identity_contract,
)

# Tolleranza per la quadratura (centesimi di arrotondamento tra righe e riepilogo IVA).
_TOLERANCE = 0.05


def _num(value) -> float:
    number = finite_float(value)
    return number if number is not None else 0.0


def _iso(value) -> str | None:
    if not value:
        return None
    text = str(value)[:10]
    try:
        date.fromisoformat(text)
    except ValueError:
        return None
    return text


def _article_key(description: str) -> str:
    return normalize_text(description).strip() or description.strip().lower()


_CENTRAL_BUDGET_SECONDS = 40


def supplier_match_key(name: str) -> str:
    """Nome fornitore confrontabile: stessa chiave delle occorrenze.

    Forma societaria rimossa solo come suffisso («MARR Spa» = «MARR
    S.P.A.», «Rossi e C. S.n.c.» = «Rossi SNC», «Rossi S.S.» = «Rossi
    SS»); token legali a inizio/interno nome restano marchio.
    """
    # «e C.»/«& C.» finale senza forma societaria, o forma societaria
    # prima di «e C.» («Rossi S.r.l. e C.»): stessa chiave di
    # «Rossi e C. S.r.l.». Solo suffisso: «Rossi e C. Alimentari» resta.
    # Nota: supplier_occurrence_key (integrazione) non normalizza ancora
    # queste forme: qui la chiave ordini/fornitore è coerente, la
    # dedupe occorrenze altrove resta da allineare (segnalato).
    cleaned = re.sub(r"\s+(?:e|&)\s*c\.?\s*$", "", name or "", flags=re.IGNORECASE)
    return supplier_occurrence_key(cleaned)


def _row_dict(row, supplier=None, identity: dict | None = None) -> dict:
    result = {
        "original_description": row.descrizione_originale, "normalized_description": row.descrizione_normalizzata,
        "quantity": finite_float(row.quantita) or 0, "original_unit": row.unita_originale, "normalized_unit": row.unita_normalizzata,
        "unit_price": finite_float(row.prezzo_unitario) or 0, "line_total": finite_float(row.totale_riga) or 0,
        "normalized_price": finite_float(row.prezzo_normalizzato),
        "analysis_status": (row.policy.analysis_status if getattr(row, "policy", None) else "product"),
        "supplier_id": supplier.id if supplier else None,
        "supplier_name": supplier.ragione_sociale if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
        "product_id": row.product_id,
        "row_id": row.id,
    }
    if identity is not None:
        result["identity"] = identity
        result["product_uuid"] = identity.get("product_uuid")
    return result


def load_local_invoices(db: Session, supplier_name: str) -> list[dict]:
    """Fatture importate in locale dal fornitore."""
    wanted = supplier_match_key(supplier_name)
    out: list[dict] = []
    ids = [sid for sid, name in db.execute(select(Supplier.id, Supplier.ragione_sociale)).all() if supplier_match_key(name or "") == wanted]
    if not ids:
        return out
    query = select(Invoice).options(selectinload(Invoice.supplier), selectinload(Invoice.rows).selectinload(InvoiceRow.policy)).where(Invoice.supplier_id.in_(ids)).order_by(Invoice.data)
    invoices = db.scalars(query).all()
    mode = get_product_identity_mode(db)
    identities = load_row_identities(db, [r.id for inv in invoices for r in inv.rows]) if mode != "off" else {}
    for inv in invoices:
        rows = []
        for r in inv.rows:
            identity = None
            if mode != "off":
                match, product = identities.get(r.id, (None, None))
                identity = row_identity_payload(mode=mode, row=r, match=match, product=product, supplier=inv.supplier)
            rows.append(_row_dict(r, inv.supplier, identity))
        out.append({
            "source_hash": inv.hash_file, "invoice_number": inv.numero,
            "invoice_date": inv.data.isoformat() if inv.data else None,
            "supplier_id": inv.supplier_id, "supplier_name": inv.supplier.ragione_sociale if inv.supplier else supplier_name,
            "taxable": finite_float(inv.imponibile) or 0, "vat": finite_float(inv.iva) or 0, "total": finite_float(inv.totale) or 0,
            "source_filename": inv.file_originale, "rows": rows, "source": "local",
            # Provenienza impostata solo dal codice locale: mai dal payload.
            "identity_provenance": "local_code",
        })
    return out


def _sanitize_external_rows(rows) -> list[dict]:
    """Righe cache/centrale: via autodichiarazioni di identità locale.

    Resta solo il contratto ``product_identity`` (validato a valle) e i
    campi descrittivi/codice: ``identity``/``identity_source``/UUID
    dichiarati dal payload non sono provenienza e non devono mai essere
    trattati come identità locale autorevole.
    """
    out: list[dict] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        clean = {
            key: value for key, value in row.items()
            if key not in {"identity", "identity_source", "identity_provenance", "product_uuid", "candidate_product_uuid", "canonical_name"}
        }
        out.append(clean)
    return out


def load_cached_invoices(db: Session, supplier_name: str) -> list[dict]:
    """Fatture (con righe, se scaricate) del fornitore dalla cache locale del centrale."""
    wanted = supplier_match_key(supplier_name)
    invoices: list[dict] = []
    names = db.execute(select(CentralInvoiceCache.supplier_name).distinct()).scalars().all()
    matching = [n for n in names if supplier_match_key(n or "") == wanted]
    if not matching:
        return invoices
    query = select(CentralInvoiceCache).where(CentralInvoiceCache.supplier_name.in_(matching)).order_by(CentralInvoiceCache.invoice_date)
    for record in db.scalars(query).all():
        try:
            payload = json.loads(record.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        invoices.append({
            "source_hash": record.source_hash,
            "invoice_number": record.invoice_number,
            "invoice_date": record.invoice_date.isoformat() if record.invoice_date else None,
            "taxable": payload.get("taxable"),
            "vat": payload.get("vat"),
            "total": finite_float(record.total) or 0,
            "source_filename": payload.get("source_filename"),
            "supplier_name": record.supplier_name,
            "rows": _sanitize_external_rows(payload.get("rows") or []),
            "source": "cache",
            "identity_provenance": "cache_contract",
        })
    return invoices


def known_invoices(db: Session, supplier_name: str) -> list[dict]:
    """Fatture locali + cache del centrale, senza doppioni (a parità di fattura vince la copia con le righe)."""
    merged: dict[tuple, dict] = {}
    for inv in load_local_invoices(db, supplier_name) + load_cached_invoices(db, supplier_name):
        key = (inv.get("invoice_number") or "", (inv.get("invoice_date") or "")[:10])
        old = merged.get(key)
        if old is None or (not old.get("rows") and inv.get("rows")):
            merged[key] = inv
    return list(merged.values())


async def collect_invoices(db: Session, supplier_name: str) -> list[dict]:
    """Tutte le fatture del fornitore, senza caricare nulla: archivio locale + cache del centrale, senza doppioni;
    le fatture della cache senza righe vengono scaricate dal centrale (e salvate nella cache per le volte dopo)."""
    from . import central_service
    merged = {(i.get("invoice_number") or "", (i.get("invoice_date") or "")[:10]): i for i in known_invoices(db, supplier_name)}
    missing = [inv for inv in merged.values() if not inv.get("rows") and inv.get("source_hash")]
    if missing and central_service.configured():
        gate = asyncio.Semaphore(8)

        async def fill(inv: dict) -> None:
            async with gate:
                try:
                    detail = await asyncio.wait_for(central_service.central_invoice_detail(inv["source_hash"]), timeout=15)
                except Exception:  # noqa: BLE001 - la fattura resta senza righe, il resto funziona
                    return
            rows = (detail or {}).get("rows") or []
            if not rows:
                return
            inv["rows"] = _sanitize_external_rows(rows)
            inv["identity_provenance"] = "central_contract"
            for field in ("taxable", "vat"):
                if inv.get(field) is None and detail.get(field) is not None:
                    inv[field] = detail[field]
            record = db.get(CentralInvoiceCache, inv["source_hash"])
            if record:
                try:
                    payload = json.loads(record.payload_json or "{}")
                except (TypeError, ValueError):
                    payload = {}
                payload.update({k: (_sanitize_external_rows(v) if k == "rows" else v) for k, v in detail.items() if k in ("rows", "taxable", "vat")})
                record.payload_json = json.dumps(payload, default=str)

        # Tempo massimo: le righe non scaricate ora si completano alla prossima apertura (restano in cache).
        tasks = [asyncio.ensure_future(fill(inv)) for inv in missing]
        _, pending = await asyncio.wait(tasks, timeout=_CENTRAL_BUDGET_SECONDS)
        for task in pending:
            task.cancel()
        db.commit()
    return sorted(merged.values(), key=lambda i: (i.get("invoice_date") or "", i.get("invoice_number") or ""))


def _order_identity(row: dict, invoice: dict, mode: str) -> dict | None:
    if mode == "off":
        return None
    identity = row.get("identity") if isinstance(row.get("identity"), dict) else None
    contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else {}
    code = row.get("supplier_code") or row.get("codice_articolo_fornitore") or contract.get("supplier_code")
    # Chiave fornitore stabile: l'id locale (locale o supplier_id_local del
    # contratto cache) vince sul nome, che può cambiare forma/denominazione.
    local_supplier_id = invoice.get("supplier_id") or row.get("supplier_id")
    identity_supplier_id = (identity or {}).get("supplier_id") or contract.get("supplier_id_local")
    supplier_id = local_supplier_id if local_supplier_id is not None else identity_supplier_id
    supplier_id_conflict = bool(
        local_supplier_id is not None and identity_supplier_id is not None
        and str(local_supplier_id) != str(identity_supplier_id)
    )
    # Trust boundary: la provenienza è solo quella impostata dal codice
    # che ha caricato la fattura (``identity_provenance``/``source`` della
    # fattura). ``identity_source``/``identity.source`` autodichiarati in
    # una riga cache/centrale non valgono nulla: quelle righe passano solo
    # dal validatore del contratto centrale.
    provenance = invoice.get("identity_provenance")
    # Fail-closed: ``source="local"`` o provenienza assente in un dict sono
    # autodichiarazioni, non provenienza. Solo il loader locale imposta
    # ``local_code``; tutto il resto passa dal contratto centrale validato.
    local_authoritative = provenance == "local_code"
    if identity and local_authoritative and identity.get("mode") in {"shadow", "on"}:
        # Identità locale autorevole: dict cache/centrale senza contratto
        # non è mai economico. Servono UUID canonico, prodotto attivo e
        # ``identity_state=confirmed`` esplicito: provisional/legacy (o
        # stato identità assente) non sono mai affidabili/would-be finché
        # il prodotto non è confermato. Un UUID bogus non crea mai un
        # gruppo economico né un candidato raggruppabile.
        product_uuid = canonical_uuid(identity.get("product_uuid"))
        candidate_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
        identity_state = identity.get("identity_state")
        state = str(identity.get("state") or "unknown")
        canonical_name = identity.get("canonical_name")
        candidate_name = identity.get("candidate_canonical_name") or canonical_name
        producer_mode = identity.get("mode")
        band = identity.get("band") or identity.get("match_band")
        flags_shape = all(
            identity.get(field) in (None, True, False)
            for field in ("reliable", "would_be_reliable", "would_include_in_on")
        )
        score = identity.get("match_score")
        score_shape = score is None or (
            isinstance(score, (int, float)) and not isinstance(score, bool)
            and score == score and 0 <= float(score) <= 1
        )
        applied_shape = bool(
            state in {"confirmed", "auto_high"}
            and identity.get("match_status") == state
            and band in (None, state)
            and identity.get("product_status") == "active"
            and identity_state == "confirmed"
            and product_uuid is not None
            and (candidate_uuid is None or candidate_uuid == product_uuid)
            and isinstance(canonical_name, str) and bool(canonical_name.strip())
            and flags_shape and score_shape
            and not supplier_id_conflict
        )
        suggested_shape = bool(
            state == "suggested"
            and identity.get("match_status") in (None, "suggested")
            and band == "auto_high"
            and identity.get("product_status") == "active"
            and identity_state == "confirmed"
            and candidate_uuid is not None
            and (product_uuid is None or product_uuid == candidate_uuid)
            and isinstance(candidate_name, str) and bool(candidate_name.strip())
            and flags_shape and score_shape
            and not supplier_id_conflict
        )
        declared = bool(
            identity.get("reliable") is True
            or identity.get("would_be_reliable") is True
            or identity.get("would_include_in_on") is True
        )
        # Producer shadow = preview: mai economico, nemmeno se il
        # consumatore è già ``on`` (contratto stale da rigenerare).
        reliable = bool(
            mode == "on" and producer_mode == "on" and applied_shape
            and identity.get("reliable") is True
        )
        would_be = bool(declared and (applied_shape or suggested_shape))
        # Would-include solo per identità già applicata (confirmed/
        # auto_high) in preview shadow, o già reliable in on. Suggested
        # auto_high è would-be ma resta proposta esclusa da verificare;
        # producer shadow consumato in on non è includibile finché non
        # viene rigenerato/applicato.
        would_include = bool(
            reliable or (mode == "shadow" and applied_shape and declared)
        )
        if identity_state in {"provisional", "legacy"} and state in {"confirmed", "auto_high", "suggested"}:
            state = "provisional" if identity_state == "provisional" else "legacy"
        result = {
            **{k: v for k, v in identity.items() if k != "evidence"},
            "mode": mode,
            "producer_mode": producer_mode,
            "state": state,
            "band": band or state,
            "identity_state": identity_state,
            "reliable": reliable,
            "would_be_reliable": would_be,
            "would_include_in_on": would_include,
            "applied": reliable,
            "exclusion_reason": (
                None if reliable or (mode == "shadow" and would_include)
                else "identity_suggested_auto_high" if suggested_shape and would_be
                else "identity_preview_not_applied" if would_be
                else "identity_provisional" if identity_state == "provisional"
                else "identity_legacy_not_confirmed" if identity_state == "legacy"
                else identity.get("exclusion_reason") or f"identity_{state}"
            ),
            "product_uuid": product_uuid,
            "candidate_product_uuid": candidate_uuid,
            "canonical_name": canonical_name.strip() if isinstance(canonical_name, str) and canonical_name.strip() else None,
            "candidate_canonical_name": candidate_name.strip() if isinstance(candidate_name, str) and candidate_name.strip() else None,
            "supplier_id": supplier_id,
            "supplier_code": identity.get("supplier_code") or code,
            "supplier_code_normalized": identity.get("supplier_code_normalized") or row.get("supplier_code_normalized") or normalize_supplier_code(code),
            "source": "local_authoritative",
        }
    else:
        validated = validate_central_identity_contract(contract)
        contract_reliable = bool(validated["reliable"])
        producer_mode = validated.get("mode")
        would_be = bool(contract_reliable or validated["would_be_reliable"])
        result = {
            **identity_mode_semantics(mode),
            **validated,
            "mode": mode,
            "producer_mode": producer_mode,
            # Producer shadow = would-be preview: would_include vero, mai
            # economico in shadow né in on. Economico solo contratto
            # producer on validato + consumatore on.
            "reliable": bool(contract_reliable and mode == "on" and producer_mode == "on"),
            "would_be_reliable": would_be,
            "would_include_in_on": bool(
                validated["would_include_in_on"]
                and (mode == "shadow" or contract_reliable)
            ),
            "applied": bool(contract_reliable and mode == "on" and producer_mode == "on"),
            "exclusion_reason": (
                None if (contract_reliable and mode == "on")
                or (mode == "shadow" and validated["would_include_in_on"])
                else "identity_suggested_auto_high"
                if would_be and validated.get("state") == "suggested"
                else "central_identity_unverified"
                if producer_mode == "shadow" and mode == "on" and would_be
                else "identity_preview_not_applied" if would_be
                else "identity_provenance_missing"
                if identity and not contract
                else validated.get("exclusion_reason")
            ),
            "product_id": row.get("product_id") if contract_reliable and mode == "on" else None,
            "candidate_product_id": contract.get("candidate_product_id") if type(contract.get("candidate_product_id")) is int and contract["candidate_product_id"] > 0 else None,
            "supplier_id": supplier_id,
            "supplier_name": invoice.get("supplier_name"),
            "supplier_code": code,
            "supplier_code_normalized": row.get("supplier_code_normalized") or validated.get("supplier_code_normalized") or normalize_supplier_code(code),
            "source": invoice.get("source") or "central",
        }
        if contract.get("identity_state") in {"provisional", "legacy"}:
            result["state"] = "provisional" if contract["identity_state"] == "provisional" else "legacy"
            result["reliable"] = False
            result["would_be_reliable"] = False
            result["would_include_in_on"] = False
            result["product_uuid"] = None
            result["canonical_name"] = None
            result["exclusion_reason"] = (
                "identity_provisional" if contract["identity_state"] == "provisional"
                else "identity_legacy_not_confirmed"
            )
        if supplier_id_conflict:
            result["reliable"] = False
            result["would_be_reliable"] = False
            result["would_include_in_on"] = False
            result["product_uuid"] = None
            result["product_id"] = None
            result["canonical_name"] = None
    if supplier_id_conflict:
        result["supplier_id_conflict"] = True
        result["exclusion_reason"] = "identity_supplier_mismatch"
    # Candidato e prodotto affidabile sono campi distinti: un suggerito
    # would-be propone ``product:<candidate>`` ma non espone
    # product_uuid/product_id/canonico come se fosse già applicato.
    state = str(result.get("state") or "unknown")
    raw_uuid = canonical_uuid(result.get("product_uuid"))
    would_be = bool(result.get("would_be_reliable"))
    reliable = bool(result.get("reliable"))
    applied_preview = bool(would_be and state in {"confirmed", "auto_high"})
    candidate_uuid = canonical_uuid(result.get("candidate_product_uuid")) or (
        raw_uuid if state == "suggested" or applied_preview else None
    )
    if state not in {"suggested", "provisional", "legacy"} and not (reliable or applied_preview):
        candidate_uuid = None
        result["candidate_product_id"] = None
        result["candidate_canonical_name"] = None
    result["candidate_product_uuid"] = candidate_uuid
    # Proposta suggested qualificata (come foglio/Excel): prodotto
    # attivo, identità confermata, UUID canonico, nome candidato.
    # Archiviato/provisional/senza nome: candidato da verificare, mai
    # ``proposed_*`` né proposed_key product:<uuid>.
    suggested_qualified = bool(
        state == "suggested" and candidate_uuid
        and result.get("identity_state") == "confirmed"
        and result.get("product_status") == "active"
        and isinstance(result.get("candidate_canonical_name"), str)
        and result["candidate_canonical_name"].strip()
        and not result.get("conflict")
    )
    result["proposed_product_uuid"] = (
        (raw_uuid or candidate_uuid) if (reliable or would_be)
        else candidate_uuid if suggested_qualified else None
    )
    if reliable:
        result["product_uuid"] = raw_uuid
    else:
        # Preview/suggested: UUID e canonico solo come candidato/
        # proposto, mai come prodotto già applicato.
        result["candidate_product_id"] = result.get("candidate_product_id") or result.get("product_id")
        result["candidate_canonical_name"] = (
            result.get("candidate_canonical_name") or result.get("canonical_name")
        )
        result["product_uuid"] = None
        result["product_id"] = None
        result["canonical_name"] = None
    result["needs_review"] = bool(
        mode != "off"
        and not reliable
        and not (mode == "shadow" and result.get("would_include_in_on"))
    )
    # Liste/dict extra autodichiarati cappati con metadata (payload).
    for field in list(result):
        value = result[field]
        if isinstance(value, list) and len(value) > LIST_CAP:
            result.update(_capped_fields(field, value))
        elif isinstance(value, dict) and len(value) > LIST_CAP:
            keys = sorted(value, key=lambda k: str(k))[:LIST_CAP]
            result[field] = {key: value[key] for key in keys}
            result[f"{field}_total"] = len(value)
            result[f"{field}_truncated"] = True
    return result


def _supplier_key(identity: dict | None, invoice: dict) -> str:
    supplier_id = (identity or {}).get("supplier_id")
    if supplier_id is None:
        supplier_id = invoice.get("supplier_id")
    if supplier_id is not None and str(supplier_id) != "":
        return f"id:{supplier_id}"
    supplier_name = invoice.get("supplier_name") or (identity or {}).get("supplier_name")
    return supplier_match_key(str(supplier_name)) if supplier_name else "fornitore"


def _order_key(description: str, identity: dict | None, invoice: dict, mode: str, legacy: str | None = None) -> tuple[str, str]:
    """Chiave articolo ordini e chiave proposta.

    ``on``: solo il prodotto affidabile fonde descrizioni diverse. Un
    suggerito raggruppa solo a parità di candidato + fornitore/codice;
    ignoti, legacy_unknown, superseded, rifiutati, conflitti e archiviati
    non vengono mai fusi dal codice fornitore. Would-be shadow e
    suggested con candidato: ``proposed_key=product:<uuid>`` dichiarato
    (stessa forma in ordini e foglio, anche suggested non auto_high),
    chiave effettiva mai economica finché non reliable. Suggested resta
    proposta da verificare. ``shadow/off``: chiave legacy.
    """
    legacy = legacy if legacy is not None else _article_key(description)
    if not identity:
        return legacy, legacy
    state = str(identity.get("state") or "unknown")
    reliable_uuid = canonical_uuid(identity.get("product_uuid")) if identity.get("reliable") else None
    # Solo proposta qualificata dichiarata da _order_identity: il
    # candidato grezzo non diventa proposed_key in automatico.
    proposed_uuid = canonical_uuid(identity.get("proposed_product_uuid"))
    if reliable_uuid:
        return f"product:{reliable_uuid}", f"product:{reliable_uuid}"
    applied_preview = bool(
        identity.get("would_be_reliable") and state in {"confirmed", "auto_high"}
    )
    if (identity.get("would_include_in_on") or applied_preview) and proposed_uuid:
        proposed = f"product:{proposed_uuid}"
        if mode != "on":
            return legacy, proposed
        if state == "suggested":
            candidate = proposed_uuid
            if identity.get("supplier_code_normalized"):
                actual = (
                    f"supplier-code:{_supplier_key(identity, invoice)}:"
                    f"{identity['supplier_code_normalized']}:suggested:{candidate}"
                )
            else:
                actual = f"{legacy}:suggested:{candidate}"
            return actual, proposed
        # Applicato solo in preview (producer shadow): separato per
        # descrizione/stato, nessuna fusione economica in on.
        return f"{legacy}:{state}:{proposed_uuid}", proposed
    if state == "suggested":
        candidate = canonical_uuid(identity.get("candidate_product_uuid"))
        if candidate and identity.get("supplier_code_normalized"):
            actual = (
                f"supplier-code:{_supplier_key(identity, invoice)}:"
                f"{identity['supplier_code_normalized']}:suggested:{candidate}"
            )
        elif candidate:
            actual = f"{legacy}:suggested:{candidate}"
        elif identity.get("supplier_code_normalized"):
            actual = (
                f"supplier-code:{_supplier_key(identity, invoice)}:"
                f"{identity['supplier_code_normalized']}:suggested:{legacy}"
            )
        else:
            actual = f"{legacy}:suggested"
        proposed = f"product:{proposed_uuid}" if proposed_uuid else actual
        return (actual if mode == "on" else legacy), proposed
    # Unknown/altri stati non affidabili: stessa descrizione con codici
    # fornitore diversi (o codice vs senza codice) sono articoli
    # distinti in ``on``; il codice da solo non fonde descrizioni
    # diverse (la descrizione resta nella chiave).
    code = identity.get("supplier_code_normalized")
    code_part = (
        f"code:{_supplier_key(identity, invoice)}:{code}" if code else "nocode"
    )
    actual = (
        f"{legacy}:{state}:{canonical_uuid(identity.get('candidate_product_uuid')) or ''}:{code_part}"
    )
    return (actual if mode == "on" else legacy), actual

_IDENTITY_LABELS = {
    "confirmed": "Confermato",
    "auto_high": "Automatico affidabile",
    "suggested": "Suggerito · da verificare",
    "unknown": "Senza identità verificata · da verificare",
    "mixed": "Identità mista · da verificare",
    "mixed_reliable": "Confermato/automatico affidabile",
    "mixed_preview": "Confermato/automatico in anteprima · non applicato",
    "multi_product_reliable": "Più prodotti affidabili",
    "multi_product_preview": "Più prodotti in anteprima · non applicati",
    "provisional": "Provvisorio · da verificare",
    "legacy": "Legacy non confermato · da verificare",
    "legacy_unknown": "Legacy non verificato · da verificare",
    "conflict": "Conflitto identità · da verificare",
    "rejected": "Collegamento rifiutato · da verificare",
    "archived": "Archiviato · identità non utilizzabile",
    "superseded": "Collegamento sostituito · da verificare",
    "expired": "Alias scaduto · da verificare",
    "future": "Alias non ancora valido · da verificare",
    "other": "Altra identità · da verificare",
}


def _group_identity(items: list[dict], mode: str) -> dict | None:
    if mode == "off":
        return None
    states: dict[str, int] = {}
    uuids: set[str] = set()
    would_uuids: set[str] = set()
    canonical_names: set[str] = set()
    candidate_canonical_names: set[str] = set()
    would_canonical_names: set[str] = set()
    product_ids: set = set()
    candidate_uuids: set[str] = set()
    identity_states: set[str] = set()
    supplier_codes: set[str] = set()
    proposed_keys_set: set[str] = set()
    proposed_uuids: set[str] = set()
    total_spend = included_spend = would_spend = 0.0
    would_be_spend = suggested_spend = other_spend = 0.0
    included_rows = would_rows = confirmed_rows = auto_rows = 0
    would_be_rows = suggested_rows = other_rows = 0
    confirmed_spend = auto_spend = 0.0
    excluded: dict[str, dict] = {}
    needs_review_rows = 0
    all_reliable = bool(items)
    all_would = bool(items)
    all_would_be = bool(items)
    # UUID canonici memoizzati: stessi UUID ripetuti su migliaia di
    # righe non vanno ri-parsati (dedupe esclusi/aggregati lineare).
    _uuid_cache: dict = {}
    def cu(value):
        if value not in _uuid_cache:
            _uuid_cache[value] = canonical_uuid(value)
        return _uuid_cache[value]
    for item in items:
        identity = item.get("identity") or {}
        state = str(identity.get("state") or "unknown")
        # Stati forgiati/ignoti in un unico bucket ``other``: il dict
        # states non cresce col pool e suggested resta distinto.
        counted_state = state if state in _IDENTITY_LABELS or state in {
            "not_yet_valid", "identity_mixed", "identity_suggested",
        } else "other"
        states[counted_state] = states.get(counted_state, 0) + 1
        if identity.get("identity_state"):
            identity_states.add(str(identity["identity_state"]))
        if item.get("code"):
            supplier_codes.add(str(item["code"]))
        if item.get("proposed_key"):
            proposed_keys_set.add(str(item["proposed_key"]))
        proposed_uuid = cu(identity.get("proposed_product_uuid"))
        if proposed_uuid:
            proposed_uuids.add(proposed_uuid)
        candidate_uuid = cu(identity.get("candidate_product_uuid"))
        if candidate_uuid:
            candidate_uuids.add(candidate_uuid)
            if identity.get("candidate_canonical_name"):
                candidate_canonical_names.add(str(identity["candidate_canonical_name"]))
        spend = abs(_num(item.get("line_total")))
        total_spend += spend
        reliable = bool(
            identity.get("reliable") and state in {"confirmed", "auto_high"}
            and cu(identity.get("product_uuid"))
        )
        would = bool(identity.get("would_include_in_on"))
        would_uuid = (
            cu(identity.get("proposed_product_uuid"))
            or cu(identity.get("product_uuid"))
            or candidate_uuid
        ) if would else None
        if would and would_uuid:
            would_uuids.add(would_uuid)
            name = identity.get("canonical_name") or identity.get("candidate_canonical_name")
            if name:
                would_canonical_names.add(str(name))
        else:
            would = False
            all_would = False
        if not identity.get("would_be_reliable"):
            all_would_be = False
        if reliable:
            uuids.add(cu(identity.get("product_uuid")))
            if identity.get("canonical_name"):
                canonical_names.add(str(identity["canonical_name"]))
            if identity.get("product_id"):
                product_ids.add(identity["product_id"])
        else:
            all_reliable = False
        if would:
            would_rows += 1
            would_spend += spend
        if identity.get("would_be_reliable") or reliable:
            would_be_rows += 1
            would_be_spend += spend
        if state == "suggested":
            suggested_rows += 1
            suggested_spend += spend
        elif not reliable and not would:
            other_rows += 1
            other_spend += spend
        # Incluse economiche in on; in shadow le would-include sono
        # l'anteprima coerente di ciò che entrerebbe in on.
        included = reliable if mode == "on" else would
        if included:
            included_rows += 1
            included_spend += spend
            band = str(identity.get("band") or state)
            if state == "confirmed":
                confirmed_rows += 1
                confirmed_spend += spend
            elif state == "auto_high" or band == "auto_high":
                auto_rows += 1
                auto_spend += spend
        else:
            reason = str(identity.get("exclusion_reason") or f"identity_{state}")
            bucket = excluded.setdefault(
                reason, {"reason": reason, "rows": 0, "spend_eur": 0.0, "absolute_spend_eur": 0.0}
            )
            bucket["rows"] += 1
            bucket["spend_eur"] += _num(item.get("line_total"))
            bucket["absolute_spend_eur"] += spend
        if not (reliable or (mode == "shadow" and would)):
            needs_review_rows += 1
    multi_reliable = bool(mode == "on" and all_reliable and len(uuids) > 1)
    reliable_coherent = bool(all_reliable and len(uuids) == 1)
    multi_preview = bool(all_would and len(would_uuids) > 1 and not all_reliable)
    would_coherent = bool(all_would and len(would_uuids) == 1)
    if multi_reliable:
        state, mixed = "multi_product_reliable", False
    elif reliable_coherent:
        state = "mixed_reliable" if len(states) > 1 else next(iter(states))
        mixed = False
    elif multi_preview:
        state, mixed = "multi_product_preview", False
    elif would_coherent and (mode == "shadow" or not all_reliable):
        # Stesso prodotto would-include: preview coerente. Suggested non
        # è would-include e resta da verificare.
        state = "mixed_preview" if len(states) > 1 else next(iter(states))
        mixed = False
    else:
        mixed = len(states) > 1 or len(uuids) > 1 or len(would_uuids) > 1
        state = "mixed" if mixed else next(iter(states), "unknown")
    proposed_keys = sorted(proposed_keys_set)
    # Ragioni esclusione cappate: le più frequenti restano, il resto
    # confluisce in un bucket ``other`` con righe/spesa sommate, così
    # i totali esclusi restano esatti senza payload O(pool).
    excluded_sorted = sorted(
        excluded.values(), key=lambda b: (-b["rows"], b["reason"])
    )
    excluded_reasons_total = len(excluded_sorted)
    if excluded_reasons_total > LIST_CAP:
        kept, rest = excluded_sorted[:LIST_CAP - 1], excluded_sorted[LIST_CAP - 1:]
        excluded_sorted = kept + [{
            "reason": "other",
            "rows": sum(b["rows"] for b in rest),
            "spend_eur": sum(b["spend_eur"] for b in rest),
            "absolute_spend_eur": sum(b["absolute_spend_eur"] for b in rest),
            "reasons_merged": len(rest),
        }]
    excluded_list = [
        {**bucket, "spend_eur": round(bucket["spend_eur"], 2),
         "absolute_spend_eur": round(bucket["absolute_spend_eur"], 2)}
        for bucket in excluded_sorted
    ]
    def pct(part, total):
        return round(part * 100 / total, 2) if total else 0.0
    label = _IDENTITY_LABELS.get(state, state)
    semantics = identity_mode_semantics(mode)
    return {
        "mode": semantics.get("mode", mode),
        "economic_effect": semantics.get("economic_effect"),
        "applied": mode == "on" and all_reliable,
        "total_rows": len(items),
        "total_absolute_spend_eur": round(total_spend, 2),
        "included_rows": included_rows,
        "included_absolute_spend_eur": round(included_spend, 2),
        "would_include_rows": would_rows,
        "would_include_absolute_spend_eur": round(would_spend, 2),
        "would_be_rows": would_be_rows,
        "would_be_absolute_spend_eur": round(would_be_spend, 2),
        "suggested_rows": suggested_rows,
        "suggested_absolute_spend_eur": round(suggested_spend, 2),
        "other_rows": other_rows,
        "other_absolute_spend_eur": round(other_spend, 2),
        "confirmed_rows": confirmed_rows,
        "confirmed_absolute_spend_eur": round(confirmed_spend, 2),
        "auto_high_rows": auto_rows,
        "auto_high_absolute_spend_eur": round(auto_spend, 2),
        "reliable_percent_rows": pct(included_rows, len(items)),
        "reliable_percent_spend": pct(included_spend, total_spend),
        "confirmed_percent_rows": pct(confirmed_rows, len(items)),
        "auto_high_percent_rows": pct(auto_rows, len(items)),
        "excluded_rows": len(items) - included_rows,
        "excluded_absolute_spend_eur": round(total_spend - included_spend, 2),
        "excluded": excluded_list,
        "excluded_reasons_total": excluded_reasons_total,
        "excluded_reasons_returned": len(excluded_list),
        "excluded_reasons_truncated": excluded_reasons_total > len(excluded_list),
        "excluded_are_preview": mode == "shadow",
        "state": state,
        "states": states,
        "label": label,
        "badge": state,
        "mixed": mixed,
        "mixed_reliable": bool(reliable_coherent and len(states) > 1),
        "mixed_preview": bool(would_coherent and len(states) > 1 and not all_reliable),
        "multi_product": bool(multi_reliable or multi_preview),
        "multi_product_reliable": multi_reliable,
        "multi_product_preview": multi_preview,
        "reliable": bool(all_reliable and uuids),
        "would_be_reliable": bool(all_would_be or all_reliable),
        "would_include_in_on": bool(all_would and would_uuids),
        "needs_review_rows": needs_review_rows,
        "needs_review": bool(needs_review_rows),
        "identity_review_filter": "review" if needs_review_rows else "no_review",
        "product_id": next(iter(product_ids)) if len(product_ids) == 1 and reliable_coherent else None,
        "product_uuid": next(iter(uuids)) if reliable_coherent else None,
        **_capped_fields("product_uuids", sorted(uuids) if multi_reliable else []),
        **_capped_fields(
            "proposed_product_uuids", sorted(would_uuids) if multi_preview else []
        ),
        "candidate_product_uuid": next(iter(candidate_uuids)) if len(candidate_uuids) == 1 else None,
        **_capped_fields(
            "candidate_product_uuids",
            sorted(candidate_uuids) if len(candidate_uuids) > 1 else [],
        ),
        "canonical_name": next(iter(canonical_names)) if len(canonical_names) == 1 and reliable_coherent else None,
        **_capped_fields(
            "canonical_names",
            sorted(canonical_names or would_canonical_names) if (multi_reliable or multi_preview) else [],
        ),
        "candidate_canonical_name": (
            next(iter(candidate_canonical_names))
            if len(candidate_canonical_names) == 1 else None
        ),
        **_capped_fields(
            "candidate_canonical_names",
            sorted(candidate_canonical_names)
            if len(candidate_canonical_names) > 1 else [],
        ),
        "identity_state": next(iter(identity_states)) if len(identity_states) == 1 else None,
        **_capped_fields("supplier_codes", sorted(supplier_codes)),
        "proposed_key": proposed_keys[0] if len(proposed_keys) == 1 else None,
        "proposed_product_uuid": (
            next(iter(proposed_uuids)) if len(proposed_uuids) == 1 else None
        ),
        # Lista cappata con metadata total/truncated (come top-level).
        **_capped_fields("proposed_keys", proposed_keys),
        "proposed_key_mixed": len(proposed_keys) > 1,
    }

def _proposed_aggregate(items: list[dict]) -> dict:
    proposed_keys = sorted({str(item.get("proposed_key")) for item in items if item.get("proposed_key")})
    return {
        "proposed_key": proposed_keys[0] if len(proposed_keys) == 1 else None,
        **_capped_fields("proposed_keys", proposed_keys),
        "proposed_key_mixed": len(proposed_keys) > 1,
    }


def _unit_group_key(movement: dict) -> str:
    """Unità originale + dimensione normalizzata: CT e PZ non si sommano
    mai in ``on``; locale/cache con stessa unità originale coincidono anche
    se una copia non ha ``normalized_unit``."""
    original = normalize_text(str(movement.get("unit") or "")) or str(movement.get("unit") or "").strip().lower()
    if original:
        dimension, _factor = normalize_unit(str(movement.get("unit") or ""))
        return f"{original}|{dimension or original}"
    normalized = str(movement.get("normalized_unit") or "").strip().lower()
    # Unità originale vuota ma normalizzata KG/PZ/L: stesso gruppo
    # dell'unità esplicita equivalente, non un gruppo separato.
    return f"{normalized}|{normalized}" if normalized else "|"


PRICE_HISTORY_DEFAULT_LIMIT = 200


def build_supplier_orders(
    invoices: list[dict], year: int | None = None, identity_mode: str | None = None,
    *, limit: int | None = None, offset: int = 0,
    history_limit: int | None = PRICE_HISTORY_DEFAULT_LIMIT,
    history_offset: int | None = None,
) -> dict:
    """Viste ordini con paginazione opzionale e history prezzi cappata.

    ``limit``/``offset`` paginano movimenti/riepilogo/prezzi/registro/
    consegne dopo ordinamento; totali/troncamento in ``pagination`` e
    ``checks`` sull'intero pool. Con ``limit`` gli aggregati pesanti
    (identity di gruppo/registro, descrizioni sorgente, giorni consegne,
    history) sono costruiti solo per la pagina restituita: resta una
    scansione leggera dell'intero pool per totali/checks/ordinamento
    (limite residuo dichiarato in ``pagination.scope``).

    History prezzi: default ultime ``PRICE_HISTORY_DEFAULT_LIMIT``
    osservazioni per articolo in ordine cronologico, con
    ``history_total/returned/truncated/limit/offset`` per riga prezzo;
    ``history_limit=None`` = completa esplicita, ``0`` = nessuna,
    ``history_offset`` intero = finestra cronologica da quell'indice.
    """
    # Consumatore assente/invalido: fail-closed legacy. Il mode del
    # producer nelle righe non diventa mai mode consumatore.
    mode = identity_mode if identity_mode in {"off", "shadow", "on"} else "off"
    offset = max(0, int(offset or 0))
    limit = max(0, int(limit)) if limit is not None else None
    history_limit = (
        max(0, int(history_limit)) if history_limit is not None else None
    )
    history_offset = (
        max(0, int(history_offset)) if history_offset is not None else None
    )
    article_key_cache: dict[str, str] = {}
    identity_cache: dict[tuple, dict | None] = {}
    normalized_cache: dict[tuple, tuple] = {}
    movements: list[dict] = []
    register: list[dict] = []
    for invoice in invoices:
        rows = invoice.get("rows") or []
        total = _num(invoice.get("total"))
        credit_note = total < 0 or any(_num(r.get("quantity")) < 0 for r in rows)
        product_rows = 0
        rows_amount = 0.0
        invoice_movements: list[dict] = []
        register_items: list[dict] = []
        empty_description_rows = 0
        non_product_rows = 0
        for row in rows:
            # analysis_status è una policy di analisi, non identità: escluso
            # sempre, anche off/shadow (comportamento legacy).
            if (row.get("analysis_status") or "product") != "product":
                non_product_rows += 1
                continue
            product_rows += 1
            line_total = _num(row.get("line_total"))
            rows_amount += line_total
            description = str(row.get("original_description") or row.get("normalized_description") or "").strip()
            if not description:
                # Descrizione vuota: fuori dai movimenti, ma nel registro
                # identità come unknown dichiarato (scope completo).
                empty_description_rows += 1
                register_items.append({
                    "line_total": line_total,
                    "identity": {
                        **identity_mode_semantics(mode),
                        "state": "unknown", "reliable": False,
                        "would_be_reliable": False, "would_include_in_on": False,
                        "exclusion_reason": "empty_description",
                    } if mode != "off" else None,
                })
                continue
            quantity = _num(row.get("quantity"))
            if credit_note and quantity > 0 and total < 0:
                quantity = -quantity
            # Normalizzazione prezzo memoizzata sugli input esatti:
            # righe ripetute dello stesso articolo non riparsano pack/
            # unità a ogni occorrenza (costruzione resta O(pool) per
            # totali/checks, ma con costante ridotta).
            normalized_key = (
                description, row.get("original_unit"), row.get("unit_price"),
                row.get("quantity"), row.get("normalized_price"),
                row.get("normalized_unit"),
            )
            try:
                hash(normalized_key)
            except TypeError:
                normalized_key = tuple(repr(v) for v in normalized_key)
            if normalized_key not in normalized_cache:
                filled = fill_normalized_price({
                    "unit_price": row.get("unit_price"), "quantity": row.get("quantity"),
                    "original_unit": row.get("original_unit"), "original_description": description,
                    "normalized_price": row.get("normalized_price"), "normalized_unit": row.get("normalized_unit"),
                })
                normalized_cache[normalized_key] = (
                    filled.get("normalized_price"), filled.get("normalized_unit"),
                )
            item = {
                "normalized_price": normalized_cache[normalized_key][0],
                "normalized_unit": normalized_cache[normalized_key][1],
            }
            if mode == "off":
                identity = None
            else:
                raw_identity = row.get("identity") if isinstance(row.get("identity"), dict) else {}
                raw_contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else {}
                def _freeze(raw):
                    if "evidence" in raw:
                        return tuple(
                            (k, v) for k, v in raw.items() if k != "evidence"
                        )
                    return tuple(raw.items())
                cache_key = (
                    invoice.get("identity_provenance"), invoice.get("source"),
                    invoice.get("supplier_id"), invoice.get("supplier_name"),
                    row.get("supplier_id"), row.get("supplier_code"),
                    row.get("codice_articolo_fornitore"), row.get("supplier_code_normalized"),
                    row.get("product_id"),
                    _freeze(raw_identity), _freeze(raw_contract),
                )
                try:
                    hash(cache_key)
                except TypeError:
                    cache_key = (
                        cache_key[:9],
                        tuple(sorted((k, repr(v)) for k, v in raw_identity.items() if k != "evidence")),
                        tuple(sorted((k, repr(v)) for k, v in raw_contract.items())),
                    )
                if cache_key not in identity_cache:
                    identity_cache[cache_key] = _order_identity(row, invoice, mode)
                identity = identity_cache[cache_key]
            legacy_key = article_key_cache.get(description)
            if legacy_key is None:
                legacy_key = _article_key(description)
                article_key_cache[description] = legacy_key
            key, proposed_key = _order_key(description, identity, invoice, mode, legacy=legacy_key)
            code = (identity or {}).get("supplier_code") or row.get("supplier_code") or row.get("codice_articolo_fornitore")
            movement = {
                "article": description,
                "canonical_name": (identity or {}).get("canonical_name"),
                "code": code,
                "supplier_code": code,
                "supplier_id": (identity or {}).get("supplier_id") if identity else (invoice.get("supplier_id") or row.get("supplier_id")),
                "key": key,
                "stable_key": key,
                "proposed_key": proposed_key,
                "legacy_key": legacy_key,
                "product_id": (identity or {}).get("product_id") if mode != "off" else row.get("product_id"),
                "product_uuid": (identity or {}).get("product_uuid") if mode != "off" else row.get("product_uuid"),
                "candidate_product_uuid": (identity or {}).get("candidate_product_uuid"),
                "candidate_canonical_name": (identity or {}).get("candidate_canonical_name"),
                "identity": identity,
                "quantity": quantity,
                "unit": row.get("original_unit") or "",
                "date": _iso(invoice.get("invoice_date")),
                "invoice_number": invoice.get("invoice_number"),
                "document_type": "Nota di credito" if credit_note else "Fattura",
                "unit_price": _num(row.get("unit_price")),
                "line_total": line_total,
                "normalized_price": item.get("normalized_price"),
                "normalized_unit": item.get("normalized_unit"),
            }
            movements.append(movement)
            invoice_movements.append(movement)
            register_items.append(movement)
        taxable = invoice.get("taxable")
        vat = invoice.get("vat")
        difference = None
        outcome = "Dati insufficienti"
        if taxable is not None and product_rows:
            difference = round(rows_amount - _num(taxable), 2)
            outcome = "Quadra" if abs(difference) <= _TOLERANCE else "Differenza"
        # Registro: review leggera per checks sull'intero pool; identity
        # aggregata completa solo per le fatture nella pagina restituita.
        if mode == "off":
            review_rows = 0
        elif not register_items:
            review_rows = 1
        else:
            review_rows = 0
            for _item in register_items:
                _identity = _item.get("identity") or {}
                _reliable = bool(
                    _identity.get("reliable")
                    and _identity.get("state") in {"confirmed", "auto_high"}
                    and canonical_uuid(_identity.get("product_uuid"))
                )
                if not (_reliable or (mode == "shadow" and _identity.get("would_include_in_on"))):
                    review_rows += 1
        register.append({
            "_register_items": register_items,
            "identity_review_rows": review_rows,
            "identity_to_review_rows": review_rows,
            "identity_to_review": bool(mode != "off" and review_rows),
            "identity_review_filter": (
                "review" if mode != "off" and review_rows else "no_review"
            ),
            "identity_scope": "all_product_rows_in_invoice_including_empty_description_non_product_excluded",
            "identity_product_rows": product_rows,
            "identity_empty_description_rows": empty_description_rows,
            "identity_non_product_rows": non_product_rows,
            "invoice_date": _iso(invoice.get("invoice_date")),
            "invoice_number": invoice.get("invoice_number"),
            "type": "Nota di credito" if credit_note else "Fattura",
            "product_rows": product_rows,
            "rows_amount": round(rows_amount, 2),
            "taxable": None if taxable is None else round(_num(taxable), 2),
            "vat": None if vat is None else round(_num(vat), 2),
            "total": round(total, 2),
            "outcome": outcome,
            "difference": difference,
            "source_filename": invoice.get("source_filename"),
        })

    # Riepilogo per articolo. Off/shadow: raggruppamento legacy per sola
    # descrizione (unità anche diverse sommate come prima, solo annotazioni).
    # On: chiave identità + unità originale/normalizzata, così CT e PZ (o
    # kg/g) non sommano quantità e prezzi incompatibili.
    groups: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for m in movements:
        unit_key = _unit_group_key(m) if mode == "on" else ""
        m["group_unit"] = unit_key
        m["group_key"] = f"{m['key']}|unit:{unit_key}" if mode == "on" else m["key"]
        groups[(m["key"], unit_key)].append(m)

    _group_identity_cache: dict[tuple[str, str], dict | None] = {}

    def group_identity(group_key: tuple[str, str]) -> dict | None:
        if group_key not in _group_identity_cache:
            _group_identity_cache[group_key] = _group_identity(groups[group_key], mode)
        return _group_identity_cache[group_key]

    # Descrittori leggeri per ordinamento/totali: niente identity di
    # gruppo, descrizioni sorgente ordinate o history fuori pagina.
    descriptors: list[dict] = []
    for (key, unit_key), items in groups.items():
        units: set[str] = set()
        normalized_units: set = set()
        canonical_names: set[str] = set()
        first_date = last_date = None
        net_quantity = credited_quantity = 0.0
        dated_count = 0
        last_dated: dict | None = None
        min_price = max_price = None
        for m in items:
            if m["unit"]:
                units.add(m["unit"])
            normalized_units.add(m.get("normalized_unit"))
            net_quantity += m["quantity"]
            if m["quantity"] < 0:
                credited_quantity += m["quantity"]
            if m["date"]:
                first_date = m["date"] if first_date is None or m["date"] < first_date else first_date
                last_date = m["date"] if last_date is None or m["date"] > last_date else last_date
                if m["unit_price"] > 0:
                    dated_count += 1
                    min_price = m["unit_price"] if min_price is None or m["unit_price"] < min_price else min_price
                    max_price = m["unit_price"] if max_price is None or m["unit_price"] > max_price else max_price
                    # A parità di data vince l'ultima in ordine movimenti,
                    # come sorted(dated)[-1] stabile.
                    if last_dated is None or m["date"] >= last_dated["date"]:
                        last_dated = m
            identity = m.get("identity") or {}
            if (
                identity.get("reliable")
                and identity.get("state") in {"confirmed", "auto_high"}
                and identity.get("canonical_name")
            ):
                canonical_names.add(str(identity["canonical_name"]))
        canonical_single = next(iter(canonical_names)) if len(canonical_names) == 1 else None
        name = (
            canonical_single
            if mode == "on" and key.startswith("product:") and canonical_single
            else items[0]["article"]
        )
        descriptors.append({
            "key": key, "unit_key": unit_key, "items": items, "name": name,
            "units": sorted(units), "normalized_units": normalized_units,
            "first_date": first_date, "last_date": last_date,
            "net_quantity": net_quantity, "credited_quantity": credited_quantity,
            "dated_count": dated_count, "last_dated": last_dated,
            "min_price": min_price, "max_price": max_price,
        })
    descriptors.sort(key=lambda d: (d["name"].lower(), d["key"], d["unit_key"]))
    price_descriptors = [d for d in descriptors if d["dated_count"]]

    def _identity_top(identity: dict | None) -> dict:
        identity = identity or {}
        top = {
            "canonical_name": identity.get("canonical_name"),
            "candidate_canonical_name": identity.get("candidate_canonical_name"),
            "product_id": identity.get("product_id"),
            "product_uuid": identity.get("product_uuid"),
            "candidate_product_uuid": identity.get("candidate_product_uuid"),
        }
        for field in (
            "product_uuids", "proposed_product_uuids",
            "candidate_product_uuids", "canonical_names",
            "candidate_canonical_names",
        ):
            values = identity.get(field) or []
            if len(values) > 1:
                top.update(_capped_fields(field, values))
                # Totale reale dall'aggregato se già cappato a monte.
                total = identity.get(f"{field}_total")
                if isinstance(total, int) and total > len(values):
                    top[f"{field}_total"] = total
                    top[f"{field}_truncated"] = True
        return top

    def _descriptor_lists(d: dict) -> tuple[list, list]:
        # Descrizioni/codici sorgente calcolati una volta per gruppo e
        # riusati da riepilogo/prezzi/consegne (niente 3 scansioni).
        if "_source_descriptions" not in d:
            d["_source_descriptions"] = sorted({m["article"] for m in d["items"]})
            d["_supplier_codes"] = sorted(
                {m.get("code") for m in d["items"] if m.get("code")}
            )
        return d["_source_descriptions"], d["_supplier_codes"]

    def _unit_label(units: list) -> str:
        label = ", ".join(units[:LIST_CAP])
        if len(units) > LIST_CAP:
            label += f" … (+{len(units) - LIST_CAP})"
        return label

    def enrich_summary(d: dict) -> dict:
        items = d["items"]
        identity = group_identity((d["key"], d["unit_key"]))
        source_descriptions, supplier_codes = _descriptor_lists(d)
        return {
            "article": d["name"],
            **_identity_top(identity),
            **_capped_fields("source_descriptions", source_descriptions),
            "code": supplier_codes[0] if supplier_codes else None,
            **_capped_fields("supplier_codes", supplier_codes),
            "key": d["key"], "stable_key": d["key"],
            "group_key": items[0].get("group_key"),
            **_proposed_aggregate(items),
            "identity": identity,
            "unit": _unit_label(d["units"]),
            "original_unit": d["units"][0] if len(d["units"]) == 1 else None,
            **_capped_fields("original_units", d["units"]),
            "normalized_unit": (
                items[0].get("normalized_unit")
                if len(d["normalized_units"]) == 1 else None
            ),
            "group_unit": d["unit_key"],
            "net_quantity": round(d["net_quantity"], 4),
            "credited_quantity": round(d["credited_quantity"], 4),
            "credited_quantity_abs": round(abs(d["credited_quantity"]), 4),
            "rows": len(items),
            "first_date": d["first_date"], "last_date": d["last_date"],
        }

    def enrich_price(d: dict) -> dict:
        items = d["items"]
        identity = group_identity((d["key"], d["unit_key"]))
        source_descriptions, supplier_codes = _descriptor_lists(d)
        total_history = d["dated_count"]
        if history_limit == 0:
            # UI limit200/history0: nessuna history richiesta, niente
            # sort delle osservazioni; totali/metadata restano esatti.
            start = history_offset if history_offset is not None else total_history
            window = []
        else:
            dated = sorted(
                (m for m in items if m["date"] and m["unit_price"] > 0),
                key=lambda m: (
                    m["date"], str(m.get("invoice_number") or ""),
                    str(m.get("code") or ""), m["unit_price"],
                ),
            )
            if history_limit is None:
                start = history_offset or 0
                window = dated[start:]
            elif history_offset is not None:
                start = history_offset
                window = dated[start:start + history_limit]
            else:
                # Default: ultime N osservazioni, ordine cronologico.
                start = max(0, total_history - history_limit)
                window = dated[start:]
        last = d["last_dated"]
        return {
            "article": d["name"],
            **_identity_top(identity),
            **_capped_fields("source_descriptions", source_descriptions),
            "code": supplier_codes[0] if supplier_codes else None,
            **_capped_fields("supplier_codes", supplier_codes),
            "key": d["key"], "stable_key": d["key"],
            "group_key": items[0].get("group_key"),
            **_proposed_aggregate(items),
            "identity": identity,
            "unit": _unit_label(d["units"]),
            **_capped_fields("original_units", d["units"]),
            "group_unit": d["unit_key"],
            "rows": total_history,
            "last_date": last["date"], "last_price": last["unit_price"],
            "min_price": d["min_price"], "max_price": d["max_price"],
            "last_normalized_price": last["normalized_price"],
            "normalized_unit": last["normalized_unit"],
            "history": [
                {"date": m["date"], "price": m["unit_price"],
                 "invoice_number": m["invoice_number"]}
                for m in window
            ],
            "history_total": total_history,
            "history_returned": len(window),
            "history_truncated": len(window) < total_history,
            "history_limit": history_limit,
            "history_offset": start,
            "history_has_more": bool(start + len(window) < total_history),
            "history_next_offset": (
                start + len(window)
                if start + len(window) < total_history and history_limit != 0
                else None
            ),
            "history_has_previous": bool(start > 0 and history_limit != 0),
            "history_previous_offset": (
                max(0, start - history_limit)
                if start > 0 and history_limit else None
            ),
            "history_limit_zero": history_limit == 0,
            "history_offset_beyond_total": bool(
                start > 0 and start >= total_history
                and not (history_limit == 0 and history_offset is None)
            ),
        }

    # Consegne giornaliere: descrittori leggeri, giorni solo in pagina.
    years = sorted({int(m["date"][:4]) for m in movements if m["date"]})
    chosen = year if year in years else (years[-1] if years else None)
    delivery_descriptors: dict[tuple[str, str], dict] = {}
    if chosen is not None:
        descriptor_by_group = {(d["key"], d["unit_key"]): d for d in descriptors}
        for m in movements:
            if not m["date"] or int(m["date"][:4]) != chosen:
                continue
            group_key = (m["key"], m.get("group_unit") or "")
            if group_key in delivery_descriptors:
                continue
            d = descriptor_by_group[group_key]
            # On prodotto: canonico; off/shadow: prima descrizione anno.
            display_name = d["name"] if mode == "on" and m["key"].startswith("product:") else m["article"]
            delivery_descriptors[group_key] = {
                "group_key_tuple": group_key, "descriptor": d,
                "name": display_name, "unit": m["unit"],
            }
    delivery_list = sorted(
        delivery_descriptors.values(),
        key=lambda d: (d["name"].lower(), d["descriptor"]["key"], d["descriptor"]["unit_key"]),
    )

    def enrich_delivery(dd: dict) -> dict:
        d = dd["descriptor"]
        items = d["items"]
        identity = group_identity(dd["group_key_tuple"])
        days: dict[str, float] = {}
        for m in items:
            if m["date"] and chosen is not None and int(m["date"][:4]) == chosen:
                days[m["date"]] = round(days.get(m["date"], 0) + m["quantity"], 4)
        return {
            "article": dd["name"],
            **_identity_top(identity),
            **_capped_fields(
                "source_descriptions", _descriptor_lists(d)[0]
            ),
            "code": next((m.get("code") for m in items if m.get("code")), None),
            "key": d["key"], "stable_key": d["key"],
            "group_key": items[0].get("group_key"),
            **_proposed_aggregate(items),
            "identity": identity,
            "unit": dd["unit"], "group_unit": d["unit_key"], "days": days,
        }

    def enrich_register(row: dict) -> dict:
        items = row.pop("_register_items")
        register_identity = _group_identity(items, mode) if items else None
        if mode == "off":
            register_identity = {**identity_mode_semantics(mode), "applied": False, "state": "legacy", "states": {}}
        elif register_identity is None:
            register_identity = {
                **identity_mode_semantics(mode), "applied": mode == "on",
                "state": "unknown", "states": {}, "reliable": False,
                "exclusion_reason": "identity_no_product_rows",
            }
        identity_states = dict(register_identity.get("states") or {})
        if mode != "off" and not items:
            identity_states = {"unknown": 1}
            register_identity = {**register_identity, "states": identity_states}
        return {
            "identity": register_identity,
            "identity_states": identity_states,
            "identity_label": register_identity.get("label"),
            "identity_badge": register_identity.get("badge") or register_identity.get("state"),
            **row,
        }

    # Tie deterministici dichiarati (pagine stabili): data, articolo,
    # chiave, fattura, codice, unità, quantità, prezzo.
    movements.sort(key=lambda m: (
        m["date"] or "", m["article"].lower(), m["key"],
        str(m.get("invoice_number") or ""), str(m.get("code") or ""),
        str(m.get("unit") or ""), m["quantity"], m["unit_price"],
    ))
    undated = sum(1 for m in movements if not m["date"])
    checks_identity = _group_identity(movements, mode)
    checks = {
        "distinct_articles": len({key for key, _unit in groups}),
        "distinct_article_units": len(groups),
        "movements": len(movements),
        "invoices": len(register),
        "credit_notes": sum(1 for r in register if r["type"] == "Nota di credito"),
        "undated_movements": undated,
        "invoices_without_rows": sum(1 for i in invoices if not (i.get("rows") or [])),
        "invoices_balanced": sum(1 for r in register if r["outcome"] == "Quadra"),
        "invoices_with_difference": sum(1 for r in register if r["outcome"] == "Differenza"),
        "invoices_without_data": sum(1 for r in register if r["outcome"] == "Dati insufficienti"),
        "not_available": ["numero ordine", "data ordine", "DDT", "controlli XML"] + ([] if any(m.get("code") for m in movements) else ["codice articolo"]),
        "identity": checks_identity,
        # Conteggi preview fornitore (righe, non articoli): would-include
        # shadow distinto da suggested/other, intero pool anche paginato.
        "identity_row_states": (checks_identity or {}).get("states", {}),
        "identity_would_include_rows": (checks_identity or {}).get("would_include_rows", 0),
        "identity_would_be_rows": (checks_identity or {}).get("would_be_rows", 0),
        "identity_suggested_rows": (checks_identity or {}).get("suggested_rows", 0),
        "identity_other_rows": (checks_identity or {}).get("other_rows", 0),
        "identity_counts_scope": "supplier_movements_full_pool_rows",
        "identity_scope": "movements_with_description_only_register_covers_all_product_rows",
        "identity_register_review_invoices": sum(
            1 for row in register if row.get("identity_to_review")
        ),
        "identity_mode": mode,
    }
    register.sort(key=lambda r: (
        r["invoice_date"] or "", r["invoice_number"] or "",
        r["type"], r["total"], r["product_rows"],
    ))
    totals = {
        "movements": len(movements), "summary": len(descriptors),
        "deliveries": len(delivery_list), "prices": len(price_descriptors),
        "invoices": len(register),
    }

    def page(rows):
        return rows[offset:offset + limit] if limit is not None else rows

    paged_movements = page(movements)
    paged_summary = [enrich_summary(d) for d in page(descriptors)]
    paged_deliveries = [enrich_delivery(d) for d in page(delivery_list)]
    paged_prices = [enrich_price(d) for d in page(price_descriptors)]
    paged_register = [enrich_register(r) for r in page(register)]
    paged = {
        "movements": paged_movements, "summary": paged_summary,
        "deliveries": paged_deliveries, "prices": paged_prices,
        "invoices": paged_register,
    }
    pagination = _pagination_meta(
        limit, offset, totals,
        {key: len(rows) for key, rows in paged.items()},
        "full_pool" if limit is None
        else "page_after_sort_checks_full_pool_aggregates_deferred_to_page",
    )
    pagination["price_history"] = {
        "limit": history_limit,
        "offset": history_offset,
        "default_limit": PRICE_HISTORY_DEFAULT_LIMIT,
        "window": (
            "explicit_offset_chronological" if history_offset is not None
            else "latest" if history_limit is not None else "full"
        ),
        "truncated": any(p["history_truncated"] for p in paged_prices),
        "has_more": any(p["history_has_more"] for p in paged_prices),
        "has_previous": any(p["history_has_previous"] for p in paged_prices),
        "limit_zero": history_limit == 0,
        "can_progress": bool(history_limit),
        "offset_beyond_total": bool(
            paged_prices and all(
                p["history_offset_beyond_total"] for p in paged_prices
            )
        ),
    }
    pagination["sort"] = {
        "movements": "date,article,key,invoice_number,code,unit,quantity,unit_price",
        "summary": "article,key,group_unit",
        "deliveries": "article,key,group_unit",
        "prices": "article,key,group_unit;history:date,invoice_number,code,unit_price",
        "invoices": "invoice_date,invoice_number,type,total,product_rows",
        "default_limit": None,
        "ui_limit": 200,
        "ui_history_limit": 0,
        "construction_scope": (
            "full_pool_scan_for_totals_checks_sort;page_only_aggregates"
            if limit is not None else "full_pool"
        ),
    }
    checks["pagination"] = pagination
    return {
        "movements": paged_movements,
        "summary": paged_summary,
        "deliveries": {"year": chosen, "years": years, "rows": paged_deliveries},
        "prices": paged_prices,
        "invoices": paged_register,
        "checks": checks,
        "pagination": pagination,
        "identity": {**identity_mode_semantics(mode), "applied": mode == "on"},
    }

async def supplier_orders(
    db: Session, supplier_name: str, year: int | None = None,
    *, limit: int | None = None, offset: int = 0,
    history_limit: int | None = PRICE_HISTORY_DEFAULT_LIMIT,
    history_offset: int | None = None,
) -> dict:
    return build_supplier_orders(
        await collect_invoices(db, supplier_name), year,
        identity_mode=get_product_identity_mode(db), limit=limit, offset=offset,
        history_limit=history_limit, history_offset=history_offset,
    )


_HISTORY_DETAIL_FIELDS = (
    "history", "history_reliable", "history_would_include",
    "history_excluded", "history_excluded_preview", "history_unverified",
)


def paginate_history_detail(
    detail: dict, history_limit: int | None = HISTORY_DETAIL_DEFAULT_LIMIT,
    history_offset: int | None = None,
) -> dict:
    """Cappa le liste history di un dettaglio prodotto (locale/centrale).

    Ogni lista duplicata (history/reliable/would/excluded/...) riceve la
    stessa finestra: default ultime ``history_limit``, offset esplicito
    cronologico. Totali/conteggi/ragioni/statistiche restano quelli
    dell'intero pool, calcolati dal chiamante prima del cap.
    ``history_pagination`` dichiara total/returned/truncated/has_more/
    next_offset/offset_beyond_total per lista.
    """
    lists: dict[str, dict] = {}
    for field in _HISTORY_DETAIL_FIELDS:
        values = detail.get(field)
        if isinstance(values, list):
            window, meta = _history_window(values, history_limit, history_offset)
            detail[field] = window
            lists[field] = meta
    main = lists.get("history") or {}
    detail["history_pagination"] = {
        "limit": history_limit,
        "offset": history_offset,
        "default_limit": HISTORY_DETAIL_DEFAULT_LIMIT,
        "window": main.get("window"),
        "total": main.get("total", detail.get("history_total")),
        "returned": main.get("returned"),
        "truncated": any(meta["truncated"] for meta in lists.values()),
        "has_more": any(meta["has_more"] for meta in lists.values()),
        "next_offset": main.get("next_offset"),
        "has_previous": any(meta["has_previous"] for meta in lists.values()),
        "previous_offset": main.get("previous_offset"),
        "limit_zero": history_limit == 0,
        "can_progress": bool(history_limit),
        "offset_beyond_total": bool(
            lists and all(meta["offset_beyond_total"] for meta in lists.values())
        ),
        "lists": lists,
        "scope": "totals_counts_stats_full_pool_lists_windowed",
    }
    return detail


def sheet_identity_map(db: Session, supplier_name: str, data: dict) -> dict[str, dict]:
    """Collega codice/descrizione del foglio all'identità locale.

    Evidenze codice e descrizione devono concordare: prodotti diversi, o
    evidenze negative/scadute/future/archiviate accanto a una confermata,
    sono un conflitto dichiarato e mai affidabili in silenzio. Un alias con
    codice e ``supplier_id`` nullo è trattato come globale e dichiarato;
    alias di altro fornitore sono esclusi. Le chiavi della mappa sono
    interne (codice/descrizione + descrizione); la chiave originale resta
    come alias di compatibilità solo se non ambigua.
    """
    mode = get_product_identity_mode(db)
    if mode == "off":
        return {}
    wanted = supplier_match_key(supplier_name)
    supplier_ids = {
        sid for sid, name in db.execute(select(Supplier.id, Supplier.ragione_sociale)).all()
        if supplier_match_key(name or "") == wanted
    }
    items = [
        item for item in [*(data.get("movements") or []), *(data.get("prices") or [])]
        if (item.get("analysis_status") or "product") == "product"
    ]
    # Articoli distinti per chiave identità, in ordine deterministico.
    distinct: dict[str, dict] = {}
    for item in items:
        if sheet_original_key(item):
            distinct.setdefault(sheet_identity_key(item), item)
    if not distinct:
        return {}
    codes = {normalize_supplier_code(item.get("code")) for item in distinct.values()}
    codes.discard(None)
    descriptions = {
        normalize_text(str(item.get("article") or item.get("description") or ""))
        for item in distinct.values()
    }
    descriptions.discard("")
    aliases = db.scalars(
        select(ProductAlias).where(
            ProductAlias.status.in_(("confirmed", "suggested", "rejected", "superseded")),
            ProductAlias.supplier_code_normalized.in_(codes or {""})
            | ProductAlias.normalized.in_(descriptions or {""}),
        ).order_by(ProductAlias.id)
    ).all()
    # Prodotti + catene merged in batch (niente resolve N+1 per alias).
    product_ids = {alias.product_id for alias in aliases}
    products = {
        product.id: product
        for product in db.scalars(select(Product).where(Product.id.in_(product_ids or {0}))).all()
    }
    merged_edges = {
        int(pid): int(target)
        for pid, target in db.execute(
            select(Product.id, Product.merged_into_id).where(
                Product.status == "merged", Product.merged_into_id.is_not(None)
            )
        ).all() if target
    }
    missing_ids = {target for target in merged_edges.values()} - set(products)
    if missing_ids:
        for product in db.scalars(select(Product).where(Product.id.in_(missing_ids))).all():
            products[product.id] = product

    def resolved_product(product_id: int | None) -> Product | None:
        seen: set[int] = set()
        current = products.get(product_id) if product_id else None
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen:
                return None
            seen.add(current.id)
            current = products.get(current.merged_into_id)
        return current

    by_code: dict[str, list[ProductAlias]] = defaultdict(list)
    by_description: dict[str, list[ProductAlias]] = defaultdict(list)
    for alias in aliases:
        if alias.supplier_code_normalized:
            by_code[alias.supplier_code_normalized].append(alias)
        if alias.normalized:
            by_description[alias.normalized].append(alias)

    today = date.today()

    def validity(alias: ProductAlias) -> str:
        if alias.valid_to and alias.valid_to < today:
            return "expired"
        if alias.valid_from and alias.valid_from > today:
            return "future"
        return "valid"

    def effective_scope(alias: ProductAlias) -> str | None:
        """Ambito coerente: supplier_id nullo = globale dichiarato; altro
        fornitore = escluso; fornitore del foglio = supplier."""
        if alias.supplier_id is None:
            return "global"
        if alias.supplier_id in supplier_ids:
            return "supplier"
        return None

    out: dict[str, dict] = {}
    legacy_candidates: dict[str, list[str]] = defaultdict(list)
    for identity_key in sorted(distinct):
        item = distinct[identity_key]
        original_key = sheet_original_key(item)
        internal_key = sheet_internal_key(item)
        legacy_candidates[original_key].append(identity_key)
        code = normalize_supplier_code(item.get("code"))
        description = normalize_text(str(item.get("article") or item.get("description") or ""))
        # Evidenze deduplicate per alias, con lato codice/descrizione.
        evidence: dict[int, dict] = {}
        for side, alias_list in (
            ("code", by_code.get(code or "", []) if code else []),
            ("description", by_description.get(description, []) if description else []),
        ):
            for alias in alias_list:
                scope = effective_scope(alias)
                if scope is None:
                    continue
                entry = evidence.setdefault(alias.id, {
                    "alias": alias, "sides": set(), "scope": scope,
                    "scope_declared": alias.scope,
                    "scope_mismatch": bool(alias.scope and alias.scope != scope),
                    "product": resolved_product(alias.product_id),
                    "validity": validity(alias),
                })
                entry["sides"].add(side)
        entries = sorted(evidence.values(), key=lambda entry: entry["alias"].id or 0)

        def entry_state(entry: dict) -> str:
            alias = entry["alias"]
            product = entry["product"]
            if product is not None and product.status == "archived":
                return "archived"
            if entry["validity"] != "valid":
                return entry["validity"]
            if alias.status in {"rejected", "superseded"}:
                return alias.status
            # Provisional/legacy: mai affidabili finché non confermati;
            # UUID non canonico: mai gruppo economico.
            if product is not None and product.status == "active" and alias.status in {"confirmed", "suggested"}:
                if canonical_uuid(product.uuid) is None:
                    return "unknown"
                if product.identity_state in {"provisional", "legacy"}:
                    return str(product.identity_state)
                if product.identity_state != "confirmed":
                    return "unknown"
            if alias.status == "confirmed" and product is not None and product.status == "active":
                return "confirmed"
            if alias.status == "suggested" and product is not None and product.status == "active":
                return "suggested"
            return "unknown"

        for entry in entries:
            entry["state"] = entry_state(entry)
            entry["product_id"] = entry["product"].id if entry["product"] else entry["alias"].product_id

        product_ids_seen = {entry["product_id"] for entry in entries if entry["product_id"]}
        reliable_entries = [entry for entry in entries if entry["state"] == "confirmed"]
        negative_entries = [
            entry for entry in entries
            if entry["state"] in {"rejected", "superseded", "expired", "future", "archived"}
        ]
        conflict_reasons: list[str] = []
        if len(product_ids_seen) > 1:
            conflict_reasons.append("code_description_product_mismatch")
        if reliable_entries and negative_entries:
            conflict_reasons.append("negative_evidence_alongside_confirmed")
        if len({entry["product_id"] for entry in reliable_entries}) > 1:
            conflict_reasons.append("multiple_confirmed_products")
        conflict = bool(conflict_reasons)

        # Alias rappresentativo deterministico: confermato, suggerito, poi
        # stati negativi; codice prima della descrizione a parità.
        rank = {"confirmed": 0, "suggested": 1, "provisional": 2, "legacy": 2, "archived": 3, "expired": 4, "future": 5, "rejected": 6, "superseded": 7, "unknown": 8}
        entries_sorted = sorted(
            entries,
            key=lambda entry: (
                rank.get(entry["state"], 7),
                0 if "code" in entry["sides"] else 1,
                entry["alias"].id or 0,
            ),
        )
        chosen = entries_sorted[0] if entries_sorted else None
        if conflict:
            state = "conflict"
        elif chosen is not None:
            state = chosen["state"]
        else:
            state = "unknown"
        confirmed = state == "confirmed" and not conflict
        product = chosen["product"] if chosen else None
        alias = chosen["alias"] if chosen else None
        candidate = product if state in {"suggested", "provisional", "legacy"} and not conflict else None
        evidence_summary = [
            {
                "side": sorted(entry["sides"]),
                "state": entry["state"],
                "alias_status": entry["alias"].status,
                "alias_validity": entry["validity"],
                "alias_scope": entry["scope"],
                "alias_scope_declared": entry["scope_declared"],
                "scope_mismatch": entry["scope_mismatch"],
                "supplier_id": entry["alias"].supplier_id,
                "product_id": entry["product_id"],
                "product_uuid": canonical_uuid(entry["product"].uuid) if entry["product"] else None,
                "product_status": entry["product"].status if entry["product"] else None,
            }
            for entry in entries
        ]
        out[identity_key] = {
            **identity_mode_semantics(mode),
            "mode": mode,
            "producer_mode": mode,
            "state": state,
            # Alias foglio suggerito non è matcher auto_high: banda
            # dichiarata ``suggested``, would_be resta False (proposta
            # da verificare), come un suggested ordinario negli ordini.
            "band": state if state in {"confirmed", "suggested"} else None,
            "match_status": state if state in {"confirmed", "suggested"} else None,
            "label": _IDENTITY_LABELS.get(state, state),
            "badge": state,
            "reliable": confirmed if mode == "on" else False,
            "would_be_reliable": confirmed,
            "would_include_in_on": confirmed,
            "applied": bool(confirmed and mode == "on"),
            "needs_review": bool(not confirmed),
            "exclusion_reason": (
                None if confirmed and mode == "on"
                else None if confirmed and mode == "shadow"
                else f"identity_{state}"
            ),
            "conflict": conflict,
            "conflict_reasons": conflict_reasons,
            "evidence": evidence_summary,
            "product_id": product.id if confirmed and product else None,
            "product_uuid": canonical_uuid(product.uuid) if confirmed and product else None,
            # Candidato coerente con ordini: anche il confermato/would-be
            # espone lo stesso UUID come candidato dichiarato.
            "candidate_product_id": (candidate.id if candidate else product.id if confirmed and product else None),
            "candidate_product_uuid": canonical_uuid(candidate.uuid) if candidate else (
                canonical_uuid(product.uuid) if confirmed and product else None
            ),
            "canonical_name": product.nome_canonico if confirmed and product else None,
            "candidate_canonical_name": candidate.nome_canonico if candidate else (
                product.nome_canonico if confirmed and product else None
            ),
            "identity_state": product.identity_state if product and not conflict else None,
            "product_status": product.status if product and not conflict else None,
            "alias_status": alias.status if alias else None,
            "alias_validity": chosen["validity"] if chosen else None,
            "alias_uuid": alias.uuid if alias else None,
            "alias_scope": chosen["scope"] if chosen else None,
            "alias_scope_declared": chosen["scope_declared"] if chosen else None,
            "scope_mismatch": chosen["scope_mismatch"] if chosen else False,
            "matched_by": sorted(chosen["sides"]) if chosen else [],
            "supplier_id": alias.supplier_id if alias else None,
            "supplier_code": item.get("code") or (alias.supplier_code if alias else None),
            "original_key": original_key,
            "original_key_type": sheet_key_type(item),
            "internal_key": internal_key,
            "identity_key": identity_key,
            # Suggested con candidato utilizzabile: stessa proposed_key
            # degli ordini (proposta, mai chiave effettiva/economica).
            "proposed_key": (
                f"product:{canonical_uuid(product.uuid)}"
                if confirmed and product and canonical_uuid(product.uuid)
                else f"product:{canonical_uuid(candidate.uuid)}"
                if state == "suggested" and candidate and canonical_uuid(candidate.uuid)
                else original_key
            ),
        }
    # Compatibilità: chiave originale solo se univoca (mai in collisione).
    for original_key, keys in legacy_candidates.items():
        if len(keys) == 1 and original_key not in out:
            out[original_key] = out[keys[0]]
    return out


def _key(supplier_name: str) -> str:
    return normalize_text(supplier_name).strip()[:180]


def sheet_for_supplier(db: Session, supplier_name: str) -> dict | None:
    record = db.get(SupplierOrderSheet, _key(supplier_name))
    if not record:
        return None
    return {"data": json.loads(record.payload_json), "filename": record.filename, "imported_at": record.imported_at.isoformat()}


def save_sheet(db: Session, supplier_name: str, filename: str | None, data: dict) -> None:
    record = db.get(SupplierOrderSheet, _key(supplier_name))
    payload = json.dumps(data, ensure_ascii=False)
    if record:
        record.supplier_name, record.filename, record.payload_json, record.imported_at = supplier_name, filename, payload, datetime.now()
    else:
        db.add(SupplierOrderSheet(supplier_key=_key(supplier_name), supplier_name=supplier_name, filename=filename, payload_json=payload))
    db.commit()
