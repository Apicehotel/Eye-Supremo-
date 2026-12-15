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
from .supplier_order_sheet import sheet_identity_key, sheet_internal_key, sheet_key_type, sheet_original_key
from .product_identity_integration import (
    canonical_uuid,
    finite_float,
    identity_mode_semantics,
    load_row_identities,
    reliability_summary,
    row_identity_payload,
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
_LEGAL = {"spa", "srl", "snc", "sas", "srls", "sapa", "scarl", "unipersonale", "s", "p", "a", "r", "l", "c", "n"}


def supplier_match_key(name: str) -> str:
    """Nome fornitore confrontabile: senza maiuscole, punteggiatura e forma societaria («MARR Spa» = «MARR S.P.A.»)."""
    words = [w for w in normalize_text(name or "").split() if w not in _LEGAL]
    return " ".join(words)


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
    local_authoritative = bool(
        provenance == "local_code"
        or (provenance is None and invoice.get("source") in (None, "local"))
    )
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
        applied_shape = bool(
            state in {"confirmed", "auto_high"}
            and identity.get("match_status") == state
            and identity.get("product_status") == "active"
            and identity_state == "confirmed"
            and product_uuid is not None
            and isinstance(canonical_name, str) and bool(canonical_name.strip())
            and not supplier_id_conflict
        )
        suggested_shape = bool(
            state == "suggested"
            and (identity.get("band") == "auto_high" or identity.get("match_band") == "auto_high")
            and identity.get("product_status") == "active"
            and identity_state == "confirmed"
            and candidate_uuid is not None
            and isinstance(candidate_name, str) and bool(candidate_name.strip())
            and not supplier_id_conflict
        )
        declared = bool(
            identity.get("reliable") is True
            or identity.get("would_be_reliable") is True
            or identity.get("would_include_in_on") is True
        )
        reliable = bool(mode == "on" and applied_shape and identity.get("reliable") is True)
        would_be = bool(declared and (applied_shape or suggested_shape))
        would_include = bool(applied_shape and declared)
        if identity_state in {"provisional", "legacy"} and state in {"confirmed", "auto_high", "suggested"}:
            state = "provisional" if identity_state == "provisional" else "legacy"
        result = {
            **identity,
            "state": state,
            "identity_state": identity_state,
            "reliable": reliable,
            "would_be_reliable": would_be,
            "would_include_in_on": would_include,
            "exclusion_reason": identity.get("exclusion_reason") if (reliable or would_include) else (
                "identity_provisional" if identity_state == "provisional"
                else "identity_legacy_not_confirmed" if identity_state == "legacy"
                else identity.get("exclusion_reason") or f"identity_{state}"
            ),
            "product_uuid": product_uuid,
            "candidate_product_uuid": candidate_uuid,
            "canonical_name": canonical_name.strip() if isinstance(canonical_name, str) and canonical_name.strip() else None,
            "candidate_canonical_name": candidate_name.strip() if isinstance(candidate_name, str) and candidate_name.strip() else None,
            "supplier_id": supplier_id,
            "supplier_name": invoice.get("supplier_name") or identity.get("supplier_name"),
            "supplier_code": identity.get("supplier_code") or code,
            "supplier_code_normalized": identity.get("supplier_code_normalized") or row.get("supplier_code_normalized") or normalize_supplier_code(code),
            "source": "local_authoritative",
        }
    else:
        validated = validate_central_identity_contract(contract)
        contract_reliable = bool(validated["reliable"])
        result = {
            **identity_mode_semantics(mode),
            **validated,
            # In shadow un contratto affidabile/would-be è solo preview
            # dichiarata; in on vale solo il contratto mode=on validato.
            "reliable": contract_reliable if mode == "on" else False,
            "would_be_reliable": bool(contract_reliable or validated["would_be_reliable"]),
            "would_include_in_on": bool(contract_reliable or (mode == "shadow" and validated["would_include_in_on"])),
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
    # Candidato e prodotto affidabile sono campi distinti: un suggerito non
    # deve esporre product_uuid/product_id come se fosse già applicato.
    state = str(result.get("state") or "unknown")
    raw_uuid = canonical_uuid(result.get("product_uuid"))
    candidate_uuid = canonical_uuid(result.get("candidate_product_uuid")) or (raw_uuid if state == "suggested" else None)
    would_be = bool(result.get("would_be_reliable"))
    result["candidate_product_uuid"] = candidate_uuid
    result["proposed_product_uuid"] = raw_uuid if (result.get("reliable") or would_be) else candidate_uuid
    if result.get("reliable") or would_be:
        result["product_uuid"] = raw_uuid
    if not (result.get("reliable") or would_be):
        if state == "suggested":
            result["candidate_product_id"] = result.get("candidate_product_id") or result.get("product_id")
            result["candidate_canonical_name"] = result.get("candidate_canonical_name") or result.get("canonical_name")
        result["product_uuid"] = None
        result["product_id"] = None
        result["canonical_name"] = None
    return result


def _supplier_key(identity: dict | None, invoice: dict) -> str:
    supplier_id = (identity or {}).get("supplier_id")
    if supplier_id is None:
        supplier_id = invoice.get("supplier_id")
    if supplier_id is not None and str(supplier_id) != "":
        return f"id:{supplier_id}"
    supplier_name = invoice.get("supplier_name") or (identity or {}).get("supplier_name")
    return supplier_match_key(str(supplier_name)) if supplier_name else "fornitore"


def _order_key(description: str, identity: dict | None, invoice: dict, mode: str) -> tuple[str, str]:
    """Chiave articolo ordini e chiave proposta.

    ``on``: solo il prodotto affidabile fonde descrizioni diverse. Un
    suggerito raggruppa solo a parità di candidato + fornitore/codice;
    ignoti, legacy_unknown, superseded, rifiutati, conflitti e archiviati
    non vengono mai fusi dal codice fornitore (restano per descrizione,
    separati per stato/candidato). ``shadow/off``: chiave legacy
    descrizione; la proposta è solo dichiarata.
    """
    legacy = _article_key(description)
    proposed = legacy
    if identity:
        state = str(identity.get("state") or "unknown")
        reliable_uuid = canonical_uuid(identity.get("product_uuid")) if identity.get("reliable") else None
        proposed_uuid = canonical_uuid(identity.get("proposed_product_uuid")) or canonical_uuid(identity.get("product_uuid"))
        if reliable_uuid:
            proposed = f"product:{reliable_uuid}"
        elif mode == "shadow" and identity.get("would_be_reliable") and proposed_uuid:
            proposed = f"product:{proposed_uuid}"
        elif state == "suggested":
            candidate = canonical_uuid(identity.get("candidate_product_uuid")) or proposed_uuid
            if candidate and identity.get("supplier_code_normalized"):
                proposed = (
                    f"supplier-code:{_supplier_key(identity, invoice)}:"
                    f"{identity['supplier_code_normalized']}:suggested:{candidate}"
                )
            elif candidate:
                proposed = f"{legacy}:suggested:{candidate}"
            elif identity.get("supplier_code_normalized"):
                # Senza candidato il codice non fonde descrizioni diverse:
                # ambito fornitore/codice + descrizione legacy.
                proposed = (
                    f"supplier-code:{_supplier_key(identity, invoice)}:"
                    f"{identity['supplier_code_normalized']}:suggested:{legacy}"
                )
            else:
                proposed = f"{legacy}:suggested"
        elif state in {"confirmed", "auto_high"} and mode == "shadow" and proposed_uuid:
            proposed = f"product:{proposed_uuid}"
        elif state != "unknown" or identity.get("candidate_product_uuid"):
            # unknown/legacy_unknown/superseded/rejected/conflict/archived e
            # confermati non applicabili (archiviato/senza UUID): niente
            # fusione per codice, separazione per stato/candidato.
            proposed = f"{legacy}:{state}:{canonical_uuid(identity.get('candidate_product_uuid')) or proposed_uuid or ''}"
        else:
            proposed = f"{legacy}:unknown"
    return (proposed if mode == "on" else legacy), proposed


def _group_identity(items: list[dict], mode: str) -> dict | None:
    if mode == "off":
        return None
    entries = [{"spend_eur": item.get("line_total") or 0, "identity": item.get("identity") or {}} for item in items]
    states: dict[str, int] = {}
    uuids = set()
    canonical_names = set()
    product_ids = set()
    candidate_uuids = set()
    all_reliable = bool(items)
    for item in items:
        identity = item.get("identity") or {}
        state = identity.get("state") or "unknown"
        states[state] = states.get(state, 0) + 1
        candidate_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
        if candidate_uuid:
            candidate_uuids.add(candidate_uuid)
        product_uuid = canonical_uuid(identity.get("product_uuid"))
        if identity.get("reliable") and product_uuid and state in {"confirmed", "auto_high"}:
            uuids.add(product_uuid)
            if identity.get("canonical_name"):
                canonical_names.add(identity["canonical_name"])
            if identity.get("product_id"):
                product_ids.add(identity["product_id"])
        else:
            all_reliable = False
    # confirmed + auto_high sullo stesso UUID è affidabile coerente, non
    # "mixed" con UUID azzerato. In shadow è preview coerente dichiarata.
    reliable_coherent = bool(all_reliable and len(uuids) == 1)
    would_uuids = {
        (item.get("identity") or {}).get("product_uuid")
        or (item.get("identity") or {}).get("candidate_product_uuid")
        for item in items
        if (item.get("identity") or {}).get("would_include_in_on")
    }
    would_coherent = bool(
        items and len(would_uuids) == 1
        and all((item.get("identity") or {}).get("would_include_in_on") for item in items)
    )
    if reliable_coherent:
        state = "mixed_reliable" if len(states) > 1 else next(iter(states))
        mixed = False
    elif mode == "shadow" and would_coherent:
        state = "mixed_preview" if len(states) > 1 else next(iter(states))
        mixed = False
    else:
        mixed = len(states) > 1 or len(uuids) > 1
        state = "mixed" if mixed else (next(iter(states), "unknown"))
    proposed_keys = sorted({str(item.get("proposed_key")) for item in items if item.get("proposed_key")})
    return {
        **reliability_summary(entries, mode=mode),
        "state": state,
        "states": states,
        "mixed": mixed,
        "mixed_reliable": bool(reliable_coherent and len(states) > 1),
        "reliable": reliable_coherent,
        "would_be_reliable": bool(items) and all((item.get("identity") or {}).get("would_be_reliable") for item in items),
        "would_include_in_on": would_coherent,
        # auto_high applicato in on / preview coerente in shadow non è da
        # verificare; auto_high proposto/suggerito e unknown sì.
        "needs_review_rows": sum(
            1 for item in items
            if not (
                (mode == "on" and (item.get("identity") or {}).get("reliable"))
                or (mode == "shadow" and (item.get("identity") or {}).get("would_include_in_on"))
            )
        ),
        "product_id": next(iter(product_ids)) if len(product_ids) == 1 and reliable_coherent else None,
        "product_uuid": next(iter(uuids)) if reliable_coherent else None,
        "candidate_product_uuid": next(iter(candidate_uuids)) if len(candidate_uuids) == 1 else None,
        "candidate_product_uuids": sorted(candidate_uuids),
        "canonical_name": next(iter(canonical_names)) if len(canonical_names) == 1 and reliable_coherent else None,
        "identity_state": (
            next(iter(identity_states)) if len(identity_states := {
                (item.get("identity") or {}).get("identity_state")
                for item in items if (item.get("identity") or {}).get("identity_state")
            }) == 1 else None
        ),
        "supplier_codes": sorted({item.get("code") for item in items if item.get("code")}),
        "source_descriptions": sorted({item.get("article") for item in items if item.get("article")}),
        "proposed_key": proposed_keys[0] if len(proposed_keys) == 1 else None,
        "proposed_keys": proposed_keys,
        "proposed_key_mixed": len(proposed_keys) > 1,
    }


def _proposed_aggregate(items: list[dict]) -> dict:
    proposed_keys = sorted({str(item.get("proposed_key")) for item in items if item.get("proposed_key")})
    return {
        "proposed_key": proposed_keys[0] if len(proposed_keys) == 1 else None,
        "proposed_keys": proposed_keys,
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
    return f"|{normalized}"


def build_supplier_orders(invoices: list[dict], year: int | None = None, identity_mode: str | None = None) -> dict:
    if identity_mode is None:
        identity_mode = next(
            (
                (row.get("identity") or {}).get("mode")
                for invoice in invoices for row in (invoice.get("rows") or [])
                if isinstance(row.get("identity"), dict) and (row.get("identity") or {}).get("mode")
            ),
            "off",
        )
    mode = identity_mode if identity_mode in {"off", "shadow", "on"} else "off"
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
            item = fill_normalized_price({
                "unit_price": row.get("unit_price"), "quantity": row.get("quantity"),
                "original_unit": row.get("original_unit"), "original_description": description,
                "normalized_price": row.get("normalized_price"), "normalized_unit": row.get("normalized_unit"),
            })
            identity = _order_identity(row, invoice, mode)
            key, proposed_key = _order_key(description, identity, invoice, mode)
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
                "legacy_key": _article_key(description),
                "product_id": (identity or {}).get("product_id") if mode != "off" else row.get("product_id"),
                "product_uuid": (identity or {}).get("product_uuid") if mode != "off" else row.get("product_uuid"),
                "candidate_product_uuid": (identity or {}).get("candidate_product_uuid"),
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
        register_identity = _group_identity(register_items, mode) if register_items else None
        if mode == "off":
            register_identity = {**identity_mode_semantics(mode), "applied": False, "state": "legacy", "states": {}}
        elif register_identity is None:
            register_identity = {
                **identity_mode_semantics(mode), "applied": mode == "on",
                "state": "unknown", "states": {}, "reliable": False,
                "exclusion_reason": "identity_no_product_rows",
            }
        identity_states = dict(register_identity.get("states") or {})
        if mode != "off" and not register_items:
            identity_states = {"unknown": 1}
            register_identity = {**register_identity, "states": identity_states}
        review_rows = int(register_identity.get("needs_review_rows") or 0)
        if mode != "off" and not register_items:
            review_rows = 1
        register.append({
            "identity": register_identity,
            "identity_states": identity_states,
            "identity_review_rows": review_rows,
            "identity_to_review_rows": review_rows,
            "identity_to_review": bool(mode != "off" and review_rows),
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
    group_identities = {group_key: _group_identity(items, mode) for group_key, items in groups.items()}
    summary = []
    prices = []
    for (key, unit_key), items in groups.items():
        dates = sorted(m["date"] for m in items if m["date"])
        credits = sum(-m["quantity"] for m in items if m["quantity"] < 0)
        units = sorted({m["unit"] for m in items if m["unit"]})
        group_identity = group_identities[(key, unit_key)]
        name = (group_identity or {}).get("canonical_name") if mode == "on" and key.startswith("product:") else items[0]["article"]
        name = name or items[0]["article"]
        summary.append({
            "article": name,
            "canonical_name": (group_identity or {}).get("canonical_name"),
            "source_descriptions": sorted({m["article"] for m in items}),
            "code": next((m.get("code") for m in items if m.get("code")), None),
            "supplier_codes": sorted({m.get("code") for m in items if m.get("code")}),
            "key": key,
            "stable_key": key,
            "group_key": items[0].get("group_key"),
            **_proposed_aggregate(items),
            "product_id": (group_identity or {}).get("product_id"),
            "product_uuid": (group_identity or {}).get("product_uuid"),
            "candidate_product_uuid": (group_identity or {}).get("candidate_product_uuid"),
            "identity": group_identity,
            "unit": ", ".join(units),
            "original_unit": units[0] if len(units) == 1 else None,
            "original_units": units,
            "normalized_unit": items[0].get("normalized_unit") if len({m.get("normalized_unit") for m in items}) == 1 else None,
            "group_unit": unit_key,
            "net_quantity": round(sum(m["quantity"] for m in items), 4),
            "credited_quantity": round(credits, 4),
            "rows": len(items), "first_date": dates[0] if dates else None, "last_date": dates[-1] if dates else None,
        })
        dated = sorted((m for m in items if m["date"] and m["unit_price"] > 0), key=lambda m: m["date"])
        if dated:
            unit_prices = [m["unit_price"] for m in dated]
            last = dated[-1]
            prices.append({
                "article": name,
                "canonical_name": (group_identity or {}).get("canonical_name"),
                "source_descriptions": sorted({m["article"] for m in items}),
                "code": next((m.get("code") for m in items if m.get("code")), None),
                "key": key, "stable_key": key, "group_key": items[0].get("group_key"),
                **_proposed_aggregate(items),
                "product_id": (group_identity or {}).get("product_id"),
                "product_uuid": (group_identity or {}).get("product_uuid"),
                "candidate_product_uuid": (group_identity or {}).get("candidate_product_uuid"),
                "identity": group_identity,
                "unit": ", ".join(units), "original_units": units, "group_unit": unit_key,
                "rows": len(dated),
                "last_date": last["date"], "last_price": last["unit_price"],
                "min_price": min(unit_prices), "max_price": max(unit_prices),
                "last_normalized_price": last["normalized_price"], "normalized_unit": last["normalized_unit"],
                "history": [{"date": m["date"], "price": m["unit_price"], "invoice_number": m["invoice_number"]} for m in dated],
            })
    summary.sort(key=lambda r: (r["article"].lower(), r["key"], r.get("group_unit") or ""))
    prices.sort(key=lambda r: (r["article"].lower(), r["key"], r.get("group_unit") or ""))

    # Consegne giornaliere: articolo × giorno, per anno.
    years = sorted({int(m["date"][:4]) for m in movements if m["date"]})
    chosen = year if year in years else (years[-1] if years else None)
    deliveries: dict[str, dict] = {}
    for m in movements:
        if not m["date"] or chosen is None or int(m["date"][:4]) != chosen:
            continue
        group_key = (m["key"], m.get("group_unit") or "")
        group_items = groups[group_key]
        group_identity = group_identities[group_key]
        display_name = (group_identity or {}).get("canonical_name") if mode == "on" and m["key"].startswith("product:") else m["article"]
        entry = deliveries.setdefault(group_key, {
            "article": display_name or m["article"],
            "canonical_name": (group_identity or {}).get("canonical_name"),
            "source_descriptions": sorted({item["article"] for item in group_items}),
            "code": next((item.get("code") for item in group_items if item.get("code")), None),
            "key": m["key"], "stable_key": m["key"], "group_key": m.get("group_key"),
            **_proposed_aggregate(group_items),
            "product_id": (group_identity or {}).get("product_id"),
            "product_uuid": (group_identity or {}).get("product_uuid"),
            "candidate_product_uuid": (group_identity or {}).get("candidate_product_uuid"),
            "identity": group_identity,
            # On: unità originale del gruppo; off/shadow: prima unità legacy.
            "unit": m["unit"], "group_unit": m.get("group_unit") or "", "days": {},
        })
        entry["days"][m["date"]] = round(entry["days"].get(m["date"], 0) + m["quantity"], 4)
    delivery_rows = sorted(deliveries.values(), key=lambda r: (r["article"].lower(), r["key"], r.get("group_unit") or ""))

    movements.sort(key=lambda m: (m["date"] or "", m["article"].lower()))
    undated = sum(1 for m in movements if not m["date"])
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
        "identity": _group_identity(movements, mode),
        "identity_scope": "movements_with_description_only_register_covers_all_product_rows",
        "identity_register_review_invoices": sum(
            1 for row in register if row.get("identity_to_review")
        ),
        "identity_mode": mode,
    }
    register.sort(key=lambda r: (r["invoice_date"] or "", r["invoice_number"] or ""))
    return {
        "movements": movements,
        "summary": summary,
        "deliveries": {"year": chosen, "years": years, "rows": delivery_rows},
        "prices": prices,
        "invoices": register,
        "checks": checks,
        "identity": {**identity_mode_semantics(mode), "applied": mode == "on"},
    }


async def supplier_orders(db: Session, supplier_name: str, year: int | None = None) -> dict:
    return build_supplier_orders(await collect_invoices(db, supplier_name), year, identity_mode=get_product_identity_mode(db))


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
            "state": state,
            "reliable": confirmed if mode == "on" else False,
            "would_be_reliable": confirmed,
            "would_include_in_on": confirmed,
            "exclusion_reason": None if confirmed else f"identity_{state}",
            "conflict": conflict,
            "conflict_reasons": conflict_reasons,
            "evidence": evidence_summary,
            "product_id": product.id if confirmed and product else None,
            "product_uuid": canonical_uuid(product.uuid) if confirmed and product else None,
            "candidate_product_id": candidate.id if candidate else None,
            "candidate_product_uuid": canonical_uuid(candidate.uuid) if candidate else None,
            "canonical_name": product.nome_canonico if confirmed and product else None,
            "candidate_canonical_name": candidate.nome_canonico if candidate else None,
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
            "proposed_key": f"product:{canonical_uuid(product.uuid)}" if confirmed and product and canonical_uuid(product.uuid) else original_key,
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
