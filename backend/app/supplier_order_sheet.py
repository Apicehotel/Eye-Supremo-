"""Foglio ordini del fornitore (formato «Ordini <fornitore> … fatture.xlsx»): lettura e viste.

Il file ha un foglio «Dettaglio articoli» (ordini/consegne), «Prezzi da fatture» (righe dagli XML) e
«Fatture ricevute» (registro). Le altre viste del foglio (riepilogo, consegne giornaliere, verifiche,
controlli XML, schede articolo) sono formule: qui si ricalcolano dagli stessi dati, senza inventare nulla.
"""
from __future__ import annotations

import io
import json
import uuid as _uuid
from collections import defaultdict
from datetime import date, datetime

from .normalization import fill_normalized_price, normalize_text

_TOLERANCE = 0.02  # come il foglio: |imponibile + IVA - totale| <= 0,02


def _d(value) -> str | None:
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str) and len(value) >= 10:
        try:
            return date.fromisoformat(value[:10]).isoformat()
        except ValueError:
            return None
    return None


def _f(value) -> float | None:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and number not in (float("inf"), float("-inf")) else None


def _s(value) -> str:
    return "" if value is None else str(value).strip()


def parse_order_workbook(content: bytes) -> dict:
    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
    needed = ["Dettaglio articoli"]
    missing = [name for name in needed if name not in wb.sheetnames]
    if missing:
        raise ValueError(f"Foglio mancante: {', '.join(missing)}. Atteso il formato «Dettaglio articoli / Prezzi da fatture / Fatture ricevute».")

    movements = []
    for row_no, row in enumerate(wb["Dettaglio articoli"].iter_rows(min_row=2, max_col=10, values_only=True), start=2):
        if not row or not _s(row[0]):
            continue
        movements.append({
            "origin_row": row_no, "article": _s(row[0]), "quantity": _f(row[1]) or 0.0, "unit": _s(row[2]),
            "order_date": _d(row[3]), "code": _s(row[4]), "order_number": _s(row[5]),
            "invoice_number": _s(row[6]), "invoice_date": _d(row[7]),
            "document_type": _s(row[8]) or "Fattura", "note": _s(row[9]),
        })

    prices = []
    if "Prezzi da fatture" in wb.sheetnames:
        for row_no, row in enumerate(wb["Prezzi da fatture"].iter_rows(min_row=6, max_col=16, values_only=True), start=6):
            if not row or not _s(row[1]):
                continue
            prices.append({
                "invoice_date": _d(row[0]), "invoice_number": _s(row[1]), "ddt_date": _d(row[2]), "doc_type": _s(row[3]),
                "code": _s(row[4]), "description": _s(row[5]), "quantity": _f(row[6]) or 0.0, "unit": _s(row[7]),
                "unit_price": _f(row[8]), "line_total": _f(row[9]), "vat_rate": _f(row[10]),
                "origin_row": row[11], "xml_file": _s(row[14]), "invoice_line": row[15],
            })

    invoices = []
    if "Fatture ricevute" in wb.sheetnames:
        for row in wb["Fatture ricevute"].iter_rows(min_row=5, max_col=11, values_only=True):
            if not row or not _s(row[1]):
                continue
            invoices.append({
                "invoice_date": _d(row[0]), "invoice_number": _s(row[1]), "ddt_date": _d(row[2]), "doc_type": _s(row[3]),
                "vat": _f(row[6]) or 0.0, "total": _f(row[7]) or 0.0, "xml_file": _s(row[8]),
            })

    title = ""
    for name in ("Dettaglio articoli",):
        title = name
    return {"movements": movements, "prices": prices, "invoices": invoices, "sheet": title}


def sheet_original_key(item: dict) -> str:
    return str(item.get("code") or item.get("article") or item.get("description") or "")


def sheet_key_type(item: dict) -> str:
    return "code" if str(item.get("code") or "").strip() else "description"


def sheet_internal_key(item: dict) -> str:
    """Chiave interna distinta: un codice ``ABC`` e una descrizione ``ABC``
    senza codice sono articoli diversi anche se la chiave originale coincide."""
    return f"{sheet_key_type(item)}:{sheet_original_key(item)}"


def sheet_identity_key(item: dict) -> str:
    """Chiave mappa identità: interna + descrizione (stesso codice con
    descrizioni diverse può avere evidenze codice/descrizione diverse)."""
    description = normalize_text(str(item.get("article") or item.get("description") or ""))
    return f"{sheet_internal_key(item)}\x1f{description}"


def _identity_lookup(identity_by_key: dict, item: dict) -> dict | None:
    for key in (sheet_identity_key(item), sheet_internal_key(item), sheet_original_key(item)):
        value = identity_by_key.get(key)
        if isinstance(value, dict):
            return _slim_identity(value)
    return None


def _canonical_uuid(value) -> str | None:
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = _uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    return value if parsed.int and str(parsed) == value else None


def _slim_identity(identity: dict | None) -> dict | None:
    """Identità per il payload viste: niente ``evidence`` duplicata per
    ogni movimento/riepilogo/consegna/prezzo/registro (resta nella mappa
    interna ``sheet_identity_map``). Provisional/legacy e UUID bogus non
    sono mai affidabili/would-be, anche se il dict li dichiara tali."""
    if not isinstance(identity, dict):
        return identity
    slim = {key: value for key, value in identity.items() if key != "evidence"}
    if slim.get("identity_state") in {"provisional", "legacy"} or slim.get("state") in {"provisional", "legacy_unknown"}:
        slim["reliable"] = False
        slim["would_be_reliable"] = False
        slim["would_include_in_on"] = False
        if slim.get("identity_state") == "provisional":
            slim["state"] = "provisional"
        elif slim.get("identity_state") == "legacy":
            slim["state"] = "legacy_unknown"
    if _canonical_uuid(slim.get("product_uuid")) is None:
        if slim.get("reliable") or slim.get("would_be_reliable"):
            slim["reliable"] = False
            slim["would_be_reliable"] = False
            slim["would_include_in_on"] = False
        slim["product_uuid"] = None
    slim["candidate_product_uuid"] = _canonical_uuid(slim.get("candidate_product_uuid"))
    return slim


def _identity_fields(identity: dict | None) -> dict:
    identity = _slim_identity(identity) or {}
    reliable = bool(identity.get("reliable"))
    would_be = bool(identity.get("would_be_reliable"))
    candidate = _canonical_uuid(identity.get("candidate_product_uuid")) or (
        _canonical_uuid(identity.get("product_uuid")) if identity.get("state") == "suggested" else None
    )
    return {
        "canonical_name": identity.get("canonical_name") if (reliable or would_be) else None,
        "candidate_canonical_name": identity.get("candidate_canonical_name"),
        "product_id": identity.get("product_id") if (reliable or would_be) else None,
        "product_uuid": _canonical_uuid(identity.get("product_uuid")) if (reliable or would_be) else None,
        "candidate_product_uuid": candidate,
    }


def _proposed_aggregate(items: list[dict]) -> dict:
    proposed_keys = sorted({str(item.get("proposed_key")) for item in items if item.get("proposed_key")})
    return {
        "proposed_key": proposed_keys[0] if len(proposed_keys) == 1 else None,
        "proposed_keys": proposed_keys,
        "proposed_key_mixed": len(proposed_keys) > 1,
    }


def _aggregate_identity(items: list[dict], identity_mode: str) -> dict | None:
    if identity_mode == "off":
        return None
    identities = [
        item.get("identity") if isinstance(item.get("identity"), dict)
        else {"mode": identity_mode, "state": "unknown", "reliable": False,
              "would_include_in_on": False, "exclusion_reason": "identity_unknown"}
        for item in items
    ]
    if not identities:
        return None
    if len({id(identity) for identity in identities}) == 1 and len(identities) == len(items):
        only = dict(identities[0])
        only.setdefault("states", {str(only.get("state") or "unknown"): len(items)})
        only["needs_review_rows"] = sum(
            1 for identity in identities
            if not (
                (identity_mode == "on" and identity.get("reliable"))
                or (identity_mode == "shadow" and identity.get("would_include_in_on"))
            )
        )
        return only
    states: dict[str, int] = {}
    for identity in identities:
        state = str(identity.get("state") or "unknown")
        states[state] = states.get(state, 0) + 1
    proposed = _proposed_aggregate(items)
    identities = [_slim_identity(identity) or {} for identity in identities]
    reliable_uuids = {
        _canonical_uuid(identity.get("product_uuid")) for identity in identities
        if identity.get("reliable") and _canonical_uuid(identity.get("product_uuid"))
    }
    would_uuids = {
        _canonical_uuid(identity.get("product_uuid")) for identity in identities
        if identity.get("would_be_reliable") and _canonical_uuid(identity.get("product_uuid"))
    }
    candidate_uuids = {
        _canonical_uuid(identity.get("candidate_product_uuid")) for identity in identities
        if _canonical_uuid(identity.get("candidate_product_uuid"))
    }
    needs_review_rows = sum(
        1 for identity in identities
        if not (
            (identity_mode == "on" and identity.get("reliable"))
            or (identity_mode == "shadow" and identity.get("would_include_in_on"))
        )
    )
    if len(identities) == len(items) and all(identity.get("reliable") for identity in identities) and len(reliable_uuids) == 1:
        base = dict(identities[0])
        base.update({
            "state": "mixed_reliable" if len(states) > 1 else next(iter(states)),
            "states": states, "mixed": False, "mixed_reliable": len(states) > 1,
            "needs_review_rows": needs_review_rows, **proposed,
        })
        return base
    if (
        identity_mode == "shadow" and identities
        and all(identity.get("would_include_in_on") for identity in identities)
        and len(would_uuids) == 1 and set(states) <= {"confirmed", "auto_high"}
    ):
        base = dict(identities[0])
        base.update({
            "state": "mixed_preview" if len(states) > 1 else next(iter(states)),
            "states": states, "mixed": False, "reliable": False,
            "needs_review_rows": needs_review_rows, **proposed,
        })
        return base
    if len(states) == 1 and len(candidate_uuids) <= 1 and len(would_uuids) <= 1:
        base = dict(identities[0])
        base.update({"states": states, "mixed": False, "needs_review_rows": needs_review_rows, **proposed})
        return base
    return {
        "mode": identity_mode,
        "state": "mixed",
        "states": states,
        "mixed": True,
        "reliable": False,
        "would_be_reliable": False,
        "would_include_in_on": False,
        "needs_review_rows": needs_review_rows,
        "exclusion_reason": "identity_mixed",
        "product_id": None,
        "product_uuid": None,
        "candidate_product_uuid": next(iter(candidate_uuids)) if len(candidate_uuids) == 1 else None,
        "candidate_product_uuids": sorted(candidate_uuids),
        "canonical_name": None,
        **proposed,
    }


def _is_product_row(item: dict) -> bool:
    return (item.get("analysis_status") or "product") == "product"


def build_sheet_views(data: dict, year: int | None = None, identity_by_key: dict | None = None, identity_mode: str = "off") -> dict:
    identity_by_key = identity_by_key or {}
    # analysis_status != product è escluso sempre, anche off/shadow.
    movements = [m for m in (data.get("movements") or []) if _is_product_row(m)]
    prices = [p for p in (data.get("prices") or []) if _is_product_row(p)]
    registry = data.get("invoices") or []

    price_by_key: dict[tuple[str, str], dict] = {}
    for p in prices:
        price_by_key.setdefault((p["code"], p["invoice_number"]), p)
    prices_by_code: dict[str, list[dict]] = defaultdict(list)
    for p in prices:
        prices_by_code[p["code"]].append(p)

    rows = []
    for m in movements:
        used = m["order_date"] or m["invoice_date"]
        price = price_by_key.get((m["code"], m["invoice_number"]))
        unit_price = price["unit_price"] if price else None
        normalized = fill_normalized_price({
            "unit_price": unit_price, "quantity": m["quantity"], "original_unit": m["unit"], "original_description": m["article"],
        }) if unit_price else {}
        credit = m["document_type"].lower().startswith("nota") or m["quantity"] < 0
        original_key = sheet_original_key(m)
        internal_key = sheet_internal_key(m)
        identity = _identity_lookup(identity_by_key, m)
        rows.append({
            **m, "date": used, "uses_invoice_date": not m["order_date"], "credit": credit,
            "unit_price": unit_price, "price_from_xml": price is not None,
            "normalized_price": normalized.get("normalized_price"), "normalized_unit": normalized.get("normalized_unit"),
            "key": original_key,
            "original_key": original_key,
            "original_key_type": sheet_key_type(m),
            "internal_key": internal_key,
            "stable_key": original_key,
            "proposed_key": (identity or {}).get("proposed_key") or original_key,
            **_identity_fields(identity),
            "identity": identity,
        })

    # Riepilogo per articolo. Off/shadow: raggruppamento legacy per chiave
    # originale (con chiave interna distinta per collisioni codice/
    # descrizione), senza separazione per unità. On: unità separata.
    by_code: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        unit_key = normalize_text(str(r["unit"] or "")) if identity_mode == "on" else ""
        r["group_unit"] = unit_key
        r["group_key"] = f"{r['internal_key']}|unit:{unit_key}" if identity_mode == "on" else r["internal_key"]
        by_code[(r["internal_key"], unit_key)].append(r)
    summary = []
    for (internal_key, unit_key), items in by_code.items():
        order_dates = sorted(i["order_date"] for i in items if i["order_date"])
        identity = _aggregate_identity(items, identity_mode)
        summary.append({
            "code": items[0]["code"], "article": items[0]["article"],
            "source_descriptions": sorted({i["article"] for i in items}),
            "unit": items[0]["unit"] if identity_mode != "on" else ", ".join(sorted({i["unit"] for i in items if i["unit"]})),
            "key": items[0]["original_key"], "original_key": items[0]["original_key"],
            "original_key_type": items[0]["original_key_type"], "internal_key": internal_key,
            "stable_key": items[0]["original_key"], "group_key": items[0]["group_key"],
            "group_unit": unit_key,
            **_proposed_aggregate(items),
            **_identity_fields(identity),
            "identity": identity,
            "net_quantity": round(sum(i["quantity"] for i in items), 4),
            "credited_quantity": round(sum(i["quantity"] for i in items if i["quantity"] < 0), 4),
            "rows": len(items),
            "first_date": order_dates[0] if order_dates else None, "last_date": order_dates[-1] if order_dates else None,
        })
    summary.sort(key=lambda r: (r["article"].lower(), r["internal_key"], r.get("group_unit") or ""))

    # Consegne giornaliere: articolo × giorno (data ordine, altrimenti fattura) con riga prezzo.
    years = sorted({int(r["date"][:4]) for r in rows if r["date"]})
    chosen = year if year in years else (years[-1] if years else None)
    grid: dict[tuple[str, str], dict] = {}
    for r in rows:
        if not r["date"] or chosen is None or int(r["date"][:4]) != chosen:
            continue
        grid_key = (r["internal_key"], r.get("group_unit") or "")
        entry = grid.setdefault(grid_key, {
            "code": r["code"], "article": r["article"], "unit": r["unit"], "days": {}, "prices": {}, "invoice_date_days": [],
            "key": r["original_key"], "original_key": r["original_key"],
            "original_key_type": r["original_key_type"], "internal_key": r["internal_key"],
            "stable_key": r["original_key"], "group_key": r["group_key"], "group_unit": r.get("group_unit") or "",
            "_items": [],
        })
        entry["_items"].append(r)
        entry["days"][r["date"]] = round(entry["days"].get(r["date"], 0) + r["quantity"], 4)
        if r["unit_price"] is not None:
            entry["prices"][r["date"]] = r["unit_price"]
        if r["uses_invoice_date"] and r["date"] not in entry["invoice_date_days"]:
            entry["invoice_date_days"].append(r["date"])
    delivery_rows = []
    for entry in grid.values():
        items = entry.pop("_items")
        identity = _aggregate_identity(items, identity_mode)
        entry.update({
            **_proposed_aggregate(items),
            **_identity_fields(identity),
            "identity": identity,
            "source_descriptions": sorted({i["article"] for i in items}),
        })
        delivery_rows.append(entry)
    delivery_rows.sort(key=lambda r: (r["article"].lower(), r["internal_key"], r.get("group_unit") or ""))

    # Registro fatture con quadratura come il foglio.
    lines_by_invoice: dict[str, list[dict]] = defaultdict(list)
    for p in prices:
        lines_by_invoice[p["invoice_number"]].append(p)
    invoice_rows = []
    for inv in registry:
        lines = lines_by_invoice.get(inv["invoice_number"], [])
        amount = round(sum(l["line_total"] or 0 for l in lines), 2)
        diff = round(amount + inv["vat"] - inv["total"], 2)
        line_items = [
            {**line, "identity": _identity_lookup(identity_by_key, line),
             "proposed_key": (_identity_lookup(identity_by_key, line) or {}).get("proposed_key")}
            for line in lines
        ]
        register_identity = _aggregate_identity(line_items, identity_mode) if line_items else None
        if identity_mode == "off":
            register_identity = {"mode": "off", "applied": False, "state": "legacy", "states": {}}
        elif register_identity is None:
            register_identity = {
                "mode": identity_mode, "applied": identity_mode == "on",
                "state": "unknown", "states": {}, "reliable": False,
                "exclusion_reason": "identity_no_price_rows",
            }
        else:
            register_identity = {**register_identity, "mode": identity_mode, "applied": identity_mode == "on"}
            if not register_identity.get("states"):
                state = str(register_identity.get("state") or "unknown")
                register_identity["states"] = {state: len(line_items)}
        identity_states = dict(register_identity.get("states") or {})
        if identity_mode != "off" and not line_items:
            identity_states = {"unknown": 1}
            register_identity = {**register_identity, "states": identity_states}
        review_rows = int(register_identity.get("needs_review_rows") or 0) if identity_mode != "off" else 0
        if identity_mode != "off" and not line_items:
            review_rows = 1
        invoice_rows.append({**inv, "product_rows": len(lines), "rows_amount": amount, "difference": diff,
                             "identity": register_identity,
                             "identity_states": identity_states,
                             "identity_review_rows": review_rows,
                             "identity_to_review_rows": review_rows,
                             "identity_to_review": bool(identity_mode != "off" and review_rows),
                             "identity_scope": "price_lines_by_invoice_number_movements_not_included",
                             "identity_product_rows": len(lines),
                             "identity_empty_description_rows": sum(
                                 1 for line in lines
                                 if not str(line.get("description") or line.get("article") or "").strip()
                             ),
                             **_identity_fields(register_identity),
                             "outcome": "OK" if abs(diff) <= _TOLERANCE else "VERIFICARE"})
    invoice_rows.sort(key=lambda r: (r["invoice_date"] or "", r["invoice_number"]))

    # Controlli XML: fatture dei movimenti senza XML ricevuto.
    have_xml = {i["invoice_number"] for i in registry}
    missing: dict[str, dict] = {}
    for r in rows:
        if not r["invoice_number"] or r["invoice_number"] in have_xml:
            continue
        e = missing.setdefault(r["invoice_number"], {"invoice_number": r["invoice_number"], "invoice_date": r["invoice_date"], "movements": 0, "note": "", "xml_received": False})
        e["movements"] += 1
        if r["credit"]:
            e["note"] = "Include nota di credito"
    missing_rows = sorted(missing.values(), key=lambda r: (r["invoice_date"] or "", r["invoice_number"]))

    # Scostamenti: righe prezzo il cui movimento (codice + fattura) ha quantità diversa.
    qty_by_key: dict[tuple[str, str], float] = defaultdict(float)
    for r in rows:
        qty_by_key[(r["code"], r["invoice_number"])] += r["quantity"]
    mismatches = 0
    price_qty: dict[tuple[str, str], float] = defaultdict(float)
    for p in prices:
        price_qty[(p["code"], p["invoice_number"])] += p["quantity"]
    for key, q in price_qty.items():
        if key in qty_by_key and abs(qty_by_key[key] - q) > 1e-6:
            mismatches += 1

    undated = [r for r in rows if r["uses_invoice_date"]]
    verify_rows = [{
        "origin_row": r["origin_row"], "code": r["code"], "article": r["article"], "quantity": r["quantity"], "unit": r["unit"],
        "date_used": r["date"], "document_type": r["document_type"],
        "reason": " / ".join(x for x in ("Senza data ordine" if r["uses_invoice_date"] else "", "Nota di credito" if r["credit"] else "") if x),
        "identity": r.get("identity"),
        "canonical_name": r.get("canonical_name"),
        "candidate_canonical_name": r.get("candidate_canonical_name"),
        "product_uuid": r.get("product_uuid"),
        "candidate_product_uuid": r.get("candidate_product_uuid"),
    } for r in rows if r["uses_invoice_date"] or r["credit"]]
    verify_rows.sort(key=lambda r: (r["date_used"] or "", r["origin_row"]))

    price_rows = []
    for price in prices:
        original_key = sheet_original_key(price)
        identity = _identity_lookup(identity_by_key, price)
        price_rows.append({
            **price,
            "key": original_key,
            "original_key": original_key,
            "original_key_type": sheet_key_type(price),
            "internal_key": sheet_internal_key(price),
            "stable_key": original_key,
            "proposed_key": (identity or {}).get("proposed_key") or original_key,
            **_identity_fields(identity),
            "identity": identity,
        })
    # Conteggi identità per articolo distinto (chiave interna), non per
    # entry della mappa (che distingue anche descrizione/unità).
    identity_by_article: dict[str, dict | None] = {}
    rows_by_article: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        rows_by_article[r["internal_key"]].append(r)
    for internal_key, items in rows_by_article.items():
        identity_by_article[internal_key] = _aggregate_identity(items, identity_mode)
    identity_states: dict[str, int] = {}
    for identity in identity_by_article.values():
        if identity is None:
            if identity_mode == "off":
                continue
            state = "unknown"
        else:
            state = identity.get("state") or "unknown"
        identity_states[state] = identity_states.get(state, 0) + 1
    checks = {
        "distinct_articles": len(rows_by_article),
        "distinct_article_units": len(by_code), "movements": len(rows), "undated_movements": len(undated),
        "credit_notes": sum(1 for r in rows if r["document_type"].lower().startswith("nota")),
        "invoices": len(invoice_rows), "price_rows": len(prices),
        "invoices_balanced": sum(1 for r in invoice_rows if r["outcome"] == "OK"),
        "invoices_with_difference": sum(1 for r in invoice_rows if r["outcome"] != "OK"),
        "missing_prices": len(rows) - len(prices),
        "missing_xml_invoices": len(missing_rows),
        "quantity_mismatches": mismatches,
        "not_available": [],
        "verify_rows": verify_rows,
        "identity_mode": identity_mode,
        "identity_states": identity_states,
        "identity_confirmed_articles": identity_states.get("confirmed", 0),
        "identity_suggested_articles": identity_states.get("suggested", 0),
        "identity_unknown_articles": identity_states.get("unknown", 0),
        "identity_conflict_articles": identity_states.get("conflict", 0),
        "identity_rejected_articles": identity_states.get("rejected", 0),
        "identity_superseded_articles": identity_states.get("superseded", 0),
        "identity_archived_articles": identity_states.get("archived", 0),
        "identity_expired_articles": identity_states.get("expired", 0),
        "identity_future_articles": identity_states.get("future", 0),
        "identity_mixed_articles": identity_states.get("mixed", 0),
        "identity_provisional_articles": identity_states.get("provisional", 0),
        "identity_legacy_articles": identity_states.get("legacy", 0),
        "identity_scope": "distinct_articles_by_internal_key_movements",
        "identity_register_review_invoices": sum(
            1 for row in invoice_rows if row.get("identity_to_review")
        ),        "identity_legacy_unknown_articles": identity_states.get("legacy_unknown", identity_states.get("legacy", 0)),
    }
    rows.sort(key=lambda r: (r["date"] or "", r["article"].lower(), r["internal_key"]))
    return {
        "source": "sheet", "movements": rows, "summary": summary,
        "deliveries": {"year": chosen, "years": years, "rows": delivery_rows},
        "prices": price_rows, "invoices": invoice_rows, "xml_checks": missing_rows, "checks": checks,
        "identity": {"mode": identity_mode, "applied": identity_mode == "on", "states": identity_states},
    }


def article_page(data: dict, code: str, identity_by_key: dict | None = None, identity_mode: str = "off",
                 *, key_type: str | None = None, unit: str | None = None) -> dict:
    views = build_sheet_views(data, identity_by_key=identity_by_key, identity_mode=identity_mode)
    # Solo chiave originale interna: product:<uuid> non ri-aggrega chiavi
    # foglio diverse; codice e descrizione omonimi non si fondono.
    candidates = sorted({
        m["internal_key"] for m in views["movements"]
        if m["original_key"] == code and (key_type is None or m["original_key_type"] == key_type)
    })
    if len(candidates) > 1:
        return {
            "code": code, "ambiguous": True, "candidates": candidates,
            "candidate_key_types": sorted({candidate.split(":", 1)[0] for candidate in candidates}),
            "movements": [], "net_quantity": None, "credited_quantity": None,
        }
    items = [
        m for m in views["movements"]
        if m["original_key"] == code and (key_type is None or m["original_key_type"] == key_type)
        and (unit is None or normalize_text(str(m["unit"] or "")) == normalize_text(unit))
    ]
    if not items:
        return {"code": code, "movements": []}
    identity = _aggregate_identity(items, identity_mode)
    quantities_by_unit: dict[str, dict] = {}
    for item in items:
        unit_key = normalize_text(str(item["unit"] or ""))
        bucket = quantities_by_unit.setdefault(unit_key, {
            "unit": item["unit"], "net_quantity": 0.0, "credited_quantity": 0.0, "rows": 0,
        })
        bucket["net_quantity"] = round(bucket["net_quantity"] + item["quantity"], 4)
        if item["quantity"] < 0:
            bucket["credited_quantity"] = round(bucket["credited_quantity"] + item["quantity"], 4)
        bucket["rows"] += 1
    mixed_units = unit is None and len(quantities_by_unit) > 1
    return {
        "code": items[0]["code"], "article": items[0]["article"], "unit": items[0]["unit"],
        "key": items[0].get("key"), "original_key": items[0].get("original_key"),
        "original_key_type": items[0].get("original_key_type"),
        "internal_key": items[0].get("internal_key"),
        "stable_key": items[0].get("stable_key"),
        **_proposed_aggregate(items),
        **_identity_fields(identity),
        "identity": identity,
        "movements": items,
        "mixed_units": mixed_units,
        "quantities_by_unit": quantities_by_unit,
        "net_quantity": None if (mixed_units and identity_mode == "on") else round(sum(i["quantity"] for i in items), 4),
        "legacy_net_quantity": round(sum(i["quantity"] for i in items), 4) if mixed_units else None,
        "credited_quantity": None if (mixed_units and identity_mode == "on") else round(sum(i["quantity"] for i in items if i["quantity"] < 0), 4),
        "without_order_date": sum(1 for i in items if i["uses_invoice_date"]),
    }


def dumps(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


def build_workbook(views: dict, supplier: str) -> bytes:
    """Excel con le stesse schede del foglio ordini (valori già calcolati; giallo = data fattura, rosso = reso)."""
    from datetime import timedelta
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    yellow = PatternFill("solid", fgColor="FFF2A8")
    red = PatternFill("solid", fgColor="F8C9C9")
    bold = Font(bold=True)
    wb = openpyxl.Workbook()

    def sheet(title: str, header: list[str], rows: list[list], first=False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        ws.append(header)
        for cell in ws[1]:
            cell.font = bold
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "A2"
        for i, h in enumerate(header, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, min(48, len(str(h)) + 4))
        return ws

    identity_mode = str((views.get("identity") or {}).get("mode") or "off")
    mode_label = {"off": "legacy (identità non applicata)", "shadow": "anteprima identità", "on": "identità attiva"}.get(identity_mode, identity_mode)
    state_labels = {
        "confirmed": "confermato", "auto_high": "automatico affidabile",
        "suggested": "suggerito da verificare", "unknown": "ignoto",
        "conflict": "conflitto", "rejected": "rifiutato", "archived": "archiviato",
        "mixed": "misto da verificare", "mixed_reliable": "confermato/automatico",
        "legacy": "legacy", "legacy_unknown": "legacy ignoto",
        "superseded": "sostituito", "expired": "scaduto", "future": "futuro",
        "provisional": "provvisorio da verificare",
    }

    def identity_cells(item: dict, scope: str) -> list:
        identity = item.get("identity") if isinstance(item.get("identity"), dict) else {}
        state = str(identity.get("state") or ("legacy" if identity_mode == "off" else "unknown"))
        reliable = identity.get("reliable")
        reliable_label = (
            "non applicata (legacy)" if identity_mode == "off"
            else "sì" if reliable else "no"
        )
        return [
            mode_label,
            state_labels.get(state, state),
            reliable_label,
            item.get("canonical_name") or identity.get("canonical_name"),
            item.get("candidate_canonical_name") or identity.get("candidate_canonical_name"),
            item.get("product_uuid") or identity.get("product_uuid"),
            item.get("candidate_product_uuid") or identity.get("candidate_product_uuid"),
            scope,
        ]

    identity_header = [
        "Modalità identità", "Stato identità", "Affidabile", "Prodotto canonico",
        "Prodotto candidato", "UUID prodotto", "UUID candidato", "Ambito export",
    ]

    mv = views["movements"]
    sheet("Dettaglio articoli",
          ["Articolo (Descrizione)", "Quantità", "UM", "Data ordine", "Cod. articolo", "N. ordine", "N. fattura", "Data fattura", "Tipo documento", "Note", *identity_header],
          [[m["article"], m["quantity"], m["unit"], m.get("order_date"), m.get("code"), m.get("order_number"), m["invoice_number"], m.get("invoice_date") or m.get("date"), m["document_type"], m.get("note"), *identity_cells(m, "tutte le righe dettaglio")] for m in mv], first=True)
    sheet("Riepilogo per articolo",
          ["Articolo (Descrizione)", "Cod. articolo", "UM", "Quantità totale (netta)", "di cui resi (note di credito)", "N. righe", "Primo ordine", "Ultimo ordine", *identity_header],
          [[r["article"], r.get("code"), r["unit"], r["net_quantity"], r["credited_quantity"], r["rows"], r["first_date"], r["last_date"], *identity_cells(r, "tutti gli articoli riepilogo")] for r in views["summary"]])

    # Consegne giornaliere: una colonna per giorno dell'anno, sotto ogni articolo la riga del prezzo.
    deliveries = views["deliveries"]
    year = deliveries.get("year")
    ws = wb.create_sheet("consegne giornaliere")
    ws.append([f"CONSEGNE GIORNALIERE {supplier} | ANNO {year}"])
    ws["A1"].font = Font(bold=True, size=13)
    ws.append(["Data di riferimento: data ordine; se mancante, data fattura (giallo). Resi: quantità negative (rosso)."])
    ws.append([])
    if year:
        days = [date(year, 1, 1) + timedelta(days=i) for i in range((date(year + 1, 1, 1) - date(year, 1, 1)).days)]
        ws.append(["ARTICOLO / PRODOTTO (sotto: prezzo)"] + [d for d in days])
        for c in ws[4]:
            c.font = bold
        for cell in ws[4][1:]:
            cell.number_format = "dd/mm"
        iso = [d.isoformat() for d in days]
        for r in deliveries["rows"]:
            ws.append([r["article"] + (f" — {identity_cells(r, '')[1]}" + (f" · {r.get('canonical_name')}" if r.get("canonical_name") else ""))] + [r["days"].get(d) for d in iso])
            row_no = ws.max_row
            for idx, d in enumerate(iso, 2):
                v = r["days"].get(d)
                if v is None:
                    continue
                if v < 0:
                    ws.cell(row_no, idx).fill = red
                elif d in (r.get("invoice_date_days") or []):
                    ws.cell(row_no, idx).fill = yellow
            ws.append([f"   ↳ Prezzo unitario (€/ {r['unit']})"] + [r.get("prices", {}).get(d) for d in iso])
        ws.freeze_panes = "B5"
        ws.column_dimensions["A"].width = 42

    c = views["checks"]
    ws = sheet("Verifiche", ["Riga origine", "Codice", "Articolo", "Quantità", "UM", "Data utilizzata", "Tipo documento", "Motivo verifica", *identity_header],
               [[r["origin_row"], r["code"], r["article"], r["quantity"], r["unit"], r["date_used"], r["document_type"], r["reason"], *identity_cells(r, "righe da verificare")] for r in c.get("verify_rows", [])])
    ws.insert_rows(1, 4)
    ws["A1"] = f"VERIFICHE DATI | ORDINI {supplier}"; ws["A1"].font = Font(bold=True, size=13)
    ws["A2"] = "Articoli distinti"; ws["B2"] = c["distinct_articles"]; ws["C2"] = "Movimenti"; ws["D2"] = c["movements"]
    ws["E2"] = "Date ordine mancanti"; ws["F2"] = c["undated_movements"]; ws["G2"] = "Note di credito"; ws["H2"] = c["credit_notes"]
    ws["A3"] = "Criterio: data ordine; in sua assenza, data fattura. I resi (note di credito) sono quantità negative."
    ws.freeze_panes = "A6"

    sheet("Prezzi da fatture",
          ["Data fattura", "Numero fattura", "Data DDT", "Tipo doc.", "Codice articolo", "Descrizione", "Quantità (+/-)", "UM", "Prezzo unit. €", "Totale riga (+/-) €", "IVA %", "File XML", "Riga fattura", *identity_header],
          [[p["invoice_date"], p["invoice_number"], p["ddt_date"], p["doc_type"], p["code"], p["description"], p["quantity"], p["unit"], p["unit_price"], p["line_total"], p["vat_rate"], p["xml_file"], p["invoice_line"], *identity_cells(p, "tutte le righe prezzo")] for p in views["prices"]])
    ws = sheet("Fatture ricevute",
               ["Data fattura", "Numero fattura", "Data DDT", "Tipo", "Righe prodotto", "Imponibile da righe €", "IVA riepilogo €", "Totale fattura €", "XML origine", "Esito quadratura", "Differenza €", *identity_header, "Righe identità da verificare", "Stati identità"],
               [[i["invoice_date"], i["invoice_number"], i["ddt_date"], i["doc_type"], i["product_rows"], i["rows_amount"], i["vat"], i["total"], i["xml_file"], i["outcome"], i["difference"], *identity_cells(i, "registro fatture, righe prezzo per numero fattura"), i.get("identity_review_rows"), ", ".join(f"{state_labels.get(k, k)}: {v}" for k, v in (i.get("identity_states") or {}).items())] for i in views["invoices"]])
    for row in ws.iter_rows(min_row=2):
        if row[9].value == "VERIFICARE":
            for cell in row:
                cell.fill = yellow
    ws = sheet("Controlli XML", ["N. fattura mancante", "Data fattura", "Movimenti", "Note", "XML ricevuto?"],
               [[r["invoice_number"], r["invoice_date"], r["movements"], r["note"], "NO"] for r in views.get("xml_checks", [])])
    ws.insert_rows(1, 8)
    ws["A1"] = f"STATO COMPLETAMENTO | PREZZI {supplier}"; ws["A1"].font = Font(bold=True, size=13)
    for i, (label, key) in enumerate([("Fatture XML ricevute", "invoices"), ("Righe articoli con prezzo", "price_rows"), ("Movimenti nel dettaglio", "movements"),
                                      ("Prezzi ancora mancanti", "missing_prices"), ("Numeri fattura ancora da ricevere", "missing_xml_invoices"),
                                      ("Scostamenti quantità / fattura", "quantity_mismatches")], start=2):
        ws.cell(i, 1, label); ws.cell(i, 2, c[key])
    ws.freeze_panes = "A10"

    # Formula injection: ogni cella testo di ogni scheda (articolo, codice,
    # ordine, fattura, descrizione, note, titoli con fornitore, identità)
    # che Excel/LibreOffice leggerebbe come formula/DDE viene forzata a
    # testo con quotePrefix, senza alterare il valore mostrato. I numeri
    # veri (int/float/date) restano numerici.
    for ws in wb.worksheets:
        for row in ws.iter_rows():
            for cell in row:
                value = cell.value
                if not isinstance(value, str) or not value:
                    continue
                stripped = value.lstrip(" \t\r\n")
                if value[0] in "\t\r" or (stripped and stripped[0] in "=+-@|%"):
                    cell.data_type = "s"
                    cell.quotePrefix = True

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
