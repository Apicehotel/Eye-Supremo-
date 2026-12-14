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
from .models import CentralInvoiceCache, Invoice, Product, ProductAlias, Supplier, SupplierOrderSheet
from .normalization import fill_normalized_price, normalize_text
from .product_identity import get_product_identity_mode, resolve_active_product
from .product_identity_integration import (
    identity_mode_semantics,
    load_row_identities,
    reliability_summary,
    row_identity_payload,
)

# Tolleranza per la quadratura (centesimi di arrotondamento tra righe e riepilogo IVA).
_TOLERANCE = 0.05


def _num(value) -> float:
    try:
        return float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError):
        return 0.0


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
        "quantity": float(row.quantita or 0), "original_unit": row.unita_originale, "normalized_unit": row.unita_normalizzata,
        "unit_price": float(row.prezzo_unitario or 0), "line_total": float(row.totale_riga or 0),
        "normalized_price": float(row.prezzo_normalizzato) if row.prezzo_normalizzato is not None else None,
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
    query = select(Invoice).options(selectinload(Invoice.supplier), selectinload(Invoice.rows)).where(Invoice.supplier_id.in_(ids)).order_by(Invoice.data)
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
            "taxable": float(inv.imponibile or 0), "vat": float(inv.iva or 0), "total": float(inv.totale or 0),
            "source_filename": inv.file_originale, "rows": rows, "source": "local",
        })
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
            "total": float(record.total or 0),
            "source_filename": payload.get("source_filename"),
            "supplier_name": record.supplier_name,
            "rows": payload.get("rows") or [],
            "source": "cache",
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
            inv["rows"] = rows
            for field in ("taxable", "vat"):
                if inv.get(field) is None and detail.get(field) is not None:
                    inv[field] = detail[field]
            record = db.get(CentralInvoiceCache, inv["source_hash"])
            if record:
                try:
                    payload = json.loads(record.payload_json or "{}")
                except (TypeError, ValueError):
                    payload = {}
                payload.update({k: v for k, v in detail.items() if k in ("rows", "taxable", "vat")})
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
    if identity:
        return identity
    contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else {}
    code = row.get("supplier_code") or row.get("codice_articolo_fornitore") or contract.get("supplier_code")
    return {
        **identity_mode_semantics(mode),
        "state": contract.get("match_band") or contract.get("match_status") or "unknown",
        "reliable": bool(contract.get("reliable") and contract.get("product_uuid")),
        "would_include_in_on": bool(contract.get("reliable") and contract.get("product_uuid")),
        "exclusion_reason": None if contract.get("reliable") else "central_identity_unverified",
        "product_id": row.get("product_id"),
        "product_uuid": contract.get("product_uuid") or row.get("product_uuid"),
        "canonical_name": contract.get("canonical_name"),
        "supplier_id": invoice.get("supplier_id") or row.get("supplier_id"),
        "supplier_code": code,
        "supplier_code_normalized": row.get("supplier_code_normalized") or contract.get("supplier_code_normalized") or normalize_supplier_code(code),
        "source": invoice.get("source") or "central",
    }


def _order_key(description: str, identity: dict | None, invoice: dict, mode: str) -> tuple[str, str]:
    """Chiave articolo ordini e chiave proposta.

    ``on``: prodotto affidabile, poi codice ambito fornitore, poi descrizione.
    ``shadow/off``: chiave legacy descrizione; la proposta è solo dichiarata.
    """
    legacy = _article_key(description)
    proposed = legacy
    if identity:
        if identity.get("reliable") and identity.get("product_uuid"):
            proposed = f"product:{identity['product_uuid']}"
        elif identity.get("supplier_code_normalized"):
            supplier_key = identity.get("supplier_id") or supplier_match_key(str(invoice.get("supplier_name") or "fornitore"))
            proposed = f"supplier-code:{supplier_key}:{identity['supplier_code_normalized']}"
    return (proposed if mode == "on" else legacy), proposed


def _group_identity(items: list[dict], mode: str) -> dict | None:
    if mode == "off":
        return None
    entries = [{"spend_eur": item.get("line_total") or 0, "identity": item.get("identity") or {}} for item in items]
    first = next((item.get("identity") for item in items if item.get("identity")), {}) or {}
    states: dict[str, int] = {}
    for item in items:
        state = (item.get("identity") or {}).get("state") or "unknown"
        states[state] = states.get(state, 0) + 1
    return {
        **reliability_summary(entries, mode=mode),
        "state": first.get("state") or "unknown",
        "states": states,
        "product_id": first.get("product_id"),
        "product_uuid": first.get("product_uuid"),
        "canonical_name": first.get("canonical_name"),
        "identity_state": first.get("identity_state"),
        "supplier_codes": sorted({item.get("code") for item in items if item.get("code")}),
        "source_descriptions": sorted({item.get("article") for item in items if item.get("article")}),
    }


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
        for row in rows:
            if (row.get("analysis_status") or "product") != "product":
                continue
            product_rows += 1
            line_total = _num(row.get("line_total"))
            rows_amount += line_total
            description = str(row.get("original_description") or row.get("normalized_description") or "").strip()
            if not description:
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
            movements.append({
                "article": description,
                "canonical_name": (identity or {}).get("canonical_name"),
                "code": code,
                "supplier_code": code,
                "supplier_id": invoice.get("supplier_id") or row.get("supplier_id"),
                "key": key,
                "stable_key": key,
                "proposed_key": proposed_key,
                "legacy_key": _article_key(description),
                "product_id": (identity or {}).get("product_id") or row.get("product_id"),
                "product_uuid": (identity or {}).get("product_uuid") or row.get("product_uuid"),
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
            })
        taxable = invoice.get("taxable")
        vat = invoice.get("vat")
        difference = None
        outcome = "Dati insufficienti"
        if taxable is not None and product_rows:
            difference = round(rows_amount - _num(taxable), 2)
            outcome = "Quadra" if abs(difference) <= _TOLERANCE else "Differenza"
        register.append({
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

    # Riepilogo per articolo.
    groups: dict[str, list[dict]] = defaultdict(list)
    for m in movements:
        groups[m["key"]].append(m)
    summary = []
    prices = []
    for key, items in groups.items():
        dates = sorted(m["date"] for m in items if m["date"])
        credits = sum(-m["quantity"] for m in items if m["quantity"] < 0)
        units = sorted({m["unit"] for m in items if m["unit"]})
        group_identity = _group_identity(items, mode)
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
            "proposed_key": items[0].get("proposed_key"),
            "product_id": (group_identity or {}).get("product_id"),
            "product_uuid": (group_identity or {}).get("product_uuid"),
            "identity": group_identity,
            "unit": ", ".join(units),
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
                "key": key, "stable_key": key, "proposed_key": items[0].get("proposed_key"),
                "product_id": (group_identity or {}).get("product_id"),
                "product_uuid": (group_identity or {}).get("product_uuid"),
                "identity": group_identity,
                "unit": ", ".join(units), "rows": len(dated),
                "last_date": last["date"], "last_price": last["unit_price"],
                "min_price": min(unit_prices), "max_price": max(unit_prices),
                "last_normalized_price": last["normalized_price"], "normalized_unit": last["normalized_unit"],
                "history": [{"date": m["date"], "price": m["unit_price"], "invoice_number": m["invoice_number"]} for m in dated],
            })
    summary.sort(key=lambda r: r["article"].lower())
    prices.sort(key=lambda r: r["article"].lower())

    # Consegne giornaliere: articolo × giorno, per anno.
    years = sorted({int(m["date"][:4]) for m in movements if m["date"]})
    chosen = year if year in years else (years[-1] if years else None)
    deliveries: dict[str, dict] = {}
    for m in movements:
        if not m["date"] or chosen is None or int(m["date"][:4]) != chosen:
            continue
        group_items = groups[m["key"]]
        group_identity = _group_identity(group_items, mode)
        display_name = (group_identity or {}).get("canonical_name") if mode == "on" and m["key"].startswith("product:") else m["article"]
        entry = deliveries.setdefault(m["key"], {
            "article": display_name or m["article"],
            "canonical_name": (group_identity or {}).get("canonical_name"),
            "source_descriptions": sorted({item["article"] for item in group_items}),
            "code": next((item.get("code") for item in group_items if item.get("code")), None),
            "key": m["key"], "stable_key": m["key"], "proposed_key": m.get("proposed_key"),
            "product_id": (group_identity or {}).get("product_id"),
            "product_uuid": (group_identity or {}).get("product_uuid"),
            "identity": group_identity,
            "unit": m["unit"], "days": {},
        })
        entry["days"][m["date"]] = round(entry["days"].get(m["date"], 0) + m["quantity"], 4)
    delivery_rows = sorted(deliveries.values(), key=lambda r: r["article"].lower())

    movements.sort(key=lambda m: (m["date"] or "", m["article"].lower()))
    undated = sum(1 for m in movements if not m["date"])
    checks = {
        "distinct_articles": len(groups),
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

    Solo alias dello stesso fornitore (codice) o alias globale confermato
    (descrizione) possono dare un collegamento confermato. Un alias suggerito
    resta dichiarato come suggerito e non ri-aggrega il foglio.
    """
    mode = get_product_identity_mode(db)
    if mode == "off":
        return {}
    wanted = supplier_match_key(supplier_name)
    supplier_ids = [
        sid for sid, name in db.execute(select(Supplier.id, Supplier.ragione_sociale)).all()
        if supplier_match_key(name or "") == wanted
    ]
    movements = data.get("movements") or []
    prices = data.get("prices") or []
    keys = {
        str(item.get("code") or item.get("article") or item.get("description") or "")
        for item in [*movements, *prices]
    }
    keys.discard("")
    if not keys:
        return {}
    codes = {normalize_supplier_code(item.get("code")) for item in [*movements, *prices]}
    codes.discard(None)
    descriptions = {
        normalize_text(str(item.get("article") or item.get("description") or ""))
        for item in [*movements, *prices]
    }
    descriptions.discard("")
    aliases = db.scalars(
        select(ProductAlias).where(
            ProductAlias.status.in_(("confirmed", "suggested")),
            ProductAlias.supplier_code_normalized.in_(codes or {""})
            | ProductAlias.normalized.in_(descriptions or {""}),
        )
    ).all()
    products = {
        product.id: product
        for product in db.scalars(
            select(Product).where(Product.id.in_({alias.product_id for alias in aliases} or {0}))
        ).all()
    }
    out: dict[str, dict] = {}
    for item in [*movements, *prices]:
        original_key = str(item.get("code") or item.get("article") or item.get("description") or "")
        if not original_key or original_key in out:
            continue
        code = normalize_supplier_code(item.get("code"))
        description = normalize_text(str(item.get("article") or item.get("description") or ""))
        matches: list[tuple[int, ProductAlias]] = []
        for alias in aliases:
            if code and alias.supplier_code_normalized == code and alias.supplier_id in supplier_ids:
                matches.append((0 if alias.status == "confirmed" else 2, alias))
            elif description and alias.normalized == description and (
                alias.scope == "global" or alias.supplier_id in supplier_ids
            ):
                matches.append((1 if alias.status == "confirmed" else 3, alias))
        if not matches:
            out[original_key] = {
                **identity_mode_semantics(mode),
                "state": "unknown",
                "reliable": False,
                "would_include_in_on": False,
                "exclusion_reason": "identity_unknown",
                "product_id": None,
                "product_uuid": None,
                "canonical_name": None,
                "supplier_code": item.get("code") or None,
                "original_key": original_key,
            }
            continue
        matches.sort(key=lambda pair: pair[0])
        best_rank = matches[0][0]
        best_products = {
            resolve_active_product(db, products.get(alias.product_id)).id
            for rank, alias in matches
            if rank == best_rank and products.get(alias.product_id) is not None and resolve_active_product(db, products.get(alias.product_id)) is not None
        }
        alias = matches[0][1]
        product = resolve_active_product(db, products.get(alias.product_id)) if products.get(alias.product_id) else None
        conflict = len(best_products) > 1
        confirmed = alias.status == "confirmed" and not conflict and product is not None and product.status == "active"
        out[original_key] = {
            **identity_mode_semantics(mode),
            "state": "conflict" if conflict else ("confirmed" if confirmed else "suggested"),
            "reliable": confirmed,
            "would_include_in_on": confirmed,
            "exclusion_reason": None if confirmed else ("identity_conflict" if conflict else "identity_suggested"),
            "product_id": product.id if product and not conflict else None,
            "product_uuid": product.uuid if product and not conflict else None,
            "canonical_name": product.nome_canonico if product and not conflict else None,
            "identity_state": product.identity_state if product and not conflict else None,
            "alias_status": alias.status,
            "alias_uuid": alias.uuid,
            "supplier_id": alias.supplier_id,
            "supplier_code": item.get("code") or alias.supplier_code,
            "original_key": original_key,
            "proposed_key": f"product:{product.uuid}" if confirmed and product and product.uuid else original_key,
        }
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
