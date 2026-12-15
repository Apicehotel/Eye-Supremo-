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


def _identity_lookup(identity_by_key: dict, item: dict, cache: dict | None = None) -> dict | None:
    for key in (sheet_identity_key(item), sheet_internal_key(item), sheet_original_key(item)):
        value = identity_by_key.get(key)
        if isinstance(value, dict):
            if cache is not None:
                cached = cache.get(id(value))
                if cached is None:
                    cached = _slim_identity(value)
                    cache[id(value)] = cached
                return cached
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
}


def _slim_identity(identity: dict | None) -> dict | None:
    """Identità per il payload viste: niente ``evidence`` duplicata.

    Fail-closed: provisional/legacy, UUID bogus, shape incompleta
    (stato affidabile senza prodotto attivo/confermato/canonico) e
    producer ``shadow`` non sono mai economici. Would-include solo per
    confermato/auto_high già applicato in preview; suggested auto_high
    è would-be ma resta proposta esclusa da verificare.
    """
    if not isinstance(identity, dict):
        return identity
    slim = {key: value for key, value in identity.items() if key != "evidence"}
    producer_mode = slim.get("producer_mode") or slim.get("mode")
    slim["producer_mode"] = producer_mode
    state = str(slim.get("state") or "unknown")
    band = slim.get("band") or slim.get("match_band")
    product_uuid = _canonical_uuid(slim.get("product_uuid"))
    candidate_uuid = _canonical_uuid(slim.get("candidate_product_uuid")) or (
        product_uuid if state == "suggested" else None
    )
    canonical = slim.get("canonical_name")
    candidate_name = slim.get("candidate_canonical_name") or canonical
    shape_ok = bool(
        slim.get("identity_state") == "confirmed"
        and slim.get("product_status") == "active"
        and not slim.get("conflict")
    )
    applied_shape = bool(
        state in {"confirmed", "auto_high"} and shape_ok and product_uuid
        and isinstance(canonical, str) and canonical.strip()
        and slim.get("match_status") in (None, state)
        and band in (None, state)
    )
    suggested_shape = bool(
        state == "suggested" and band == "auto_high" and shape_ok
        and candidate_uuid
        and isinstance(candidate_name, str) and candidate_name.strip()
    )
    declared = bool(
        slim.get("reliable") is True or slim.get("would_be_reliable") is True
        or slim.get("would_include_in_on") is True
    )
    would_be = bool(declared and (applied_shape or suggested_shape))
    # Sheet map locale producer on + consumatore on decide a valle in
    # _aggregate_identity/build: qui reliable resta solo se producer on.
    reliable = bool(applied_shape and slim.get("reliable") is True and producer_mode == "on")
    if slim.get("identity_state") in {"provisional", "legacy"} or state in {"provisional", "legacy_unknown"}:
        reliable = would_be = False
        if slim.get("identity_state") == "provisional":
            slim["state"] = state = "provisional"
        elif slim.get("identity_state") == "legacy":
            slim["state"] = state = "legacy_unknown"
    slim["reliable"] = reliable
    slim["would_be_reliable"] = would_be
    slim["would_include_in_on"] = bool(
        reliable or (applied_shape and declared)
    )
    slim["applied"] = reliable
    slim["candidate_product_uuid"] = candidate_uuid if state in {
        "suggested", "provisional", "legacy", "legacy_unknown",
    } or would_be else None
    slim["proposed_product_uuid"] = (
        (product_uuid or candidate_uuid) if (reliable or would_be) else slim["candidate_product_uuid"]
    )
    if reliable or (would_be and state in {"confirmed", "auto_high"}):
        slim["product_uuid"] = product_uuid
    else:
        slim["product_uuid"] = None
        slim["product_id"] = None
        slim["canonical_name"] = None
        if state not in {"suggested", "provisional", "legacy", "legacy_unknown"}:
            slim["candidate_product_id"] = None
            slim["candidate_canonical_name"] = None
    slim.setdefault("label", _IDENTITY_LABELS.get(state, state))
    slim.setdefault("badge", state)
    return slim


def _identity_fields(identity: dict | None) -> dict:
    if isinstance(identity, dict) and identity.get("state") in {
        "mixed", "mixed_reliable", "mixed_preview",
        "multi_product_reliable", "multi_product_preview",
    }:
        # Aggregato già normalizzato: non ri-validarlo come riga singola.
        identity = dict(identity)
    else:
        identity = _slim_identity(identity) or {}
    reliable = bool(identity.get("reliable"))
    would_be = bool(identity.get("would_be_reliable"))
    state = str(identity.get("state") or "unknown")
    candidate = _canonical_uuid(identity.get("candidate_product_uuid"))
    # Top-level azzerati per provisional/legacy/suggested/mixed/multi:
    # canonico/UUID economici non si riesumano dal dict identità.
    economic = bool((reliable or would_be) and state in {
        "confirmed", "auto_high", "mixed_reliable", "mixed_preview",
    })
    fields = {
        "canonical_name": identity.get("canonical_name") if economic else None,
        "candidate_canonical_name": identity.get("candidate_canonical_name"),
        "product_id": identity.get("product_id") if economic else None,
        "product_uuid": _canonical_uuid(identity.get("product_uuid")) if economic else None,
        "candidate_product_uuid": candidate,
    }
    # Liste multi-prodotto solo quando servono: niente duplicazioni
    # vuote su ogni movimento/riga prezzo del payload.
    if identity.get("multi_product") or len(identity.get("product_uuids") or []) > 1:
        fields["product_uuids"] = identity.get("product_uuids") or []
        fields["proposed_product_uuids"] = identity.get("proposed_product_uuids") or []
        fields["canonical_names"] = identity.get("canonical_names") or []
    return fields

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
    raw_identities = [
        item.get("identity") if isinstance(item.get("identity"), dict)
        else {"mode": identity_mode, "state": "unknown", "reliable": False,
              "would_include_in_on": False, "exclusion_reason": "identity_unknown"}
        for item in items
    ]
    if not raw_identities:
        return None
    identities = []
    for raw in raw_identities:
        identity = _slim_identity(raw) or {}
        # Consumatore shadow: mai economico. Consumatore on con producer
        # shadow: preview dichiarata, mai reliable.
        if identity_mode == "shadow":
            identity = {**identity, "reliable": False, "applied": False}
        elif identity_mode == "on" and identity.get("producer_mode") == "shadow":
            # Producer shadow consumato in on: preview stale, mai
            # would-include/economica finché non rigenerata.
            identity = {**identity, "reliable": False, "applied": False,
                        "would_include_in_on": False}
        identities.append(identity)
    states: dict[str, int] = {}
    reliable_uuids: set[str] = set()
    would_uuids: set[str] = set()
    candidate_uuids: set[str] = set()
    canonical_names: set[str] = set()
    would_names: set[str] = set()
    needs_review_rows = included_rows = would_rows = 0
    for identity in identities:
        state = str(identity.get("state") or "unknown")
        states[state] = states.get(state, 0) + 1
        candidate = _canonical_uuid(identity.get("candidate_product_uuid"))
        if candidate:
            candidate_uuids.add(candidate)
        reliable = bool(
            identity_mode == "on" and identity.get("reliable")
            and _canonical_uuid(identity.get("product_uuid"))
        )
        would = bool(identity.get("would_include_in_on"))
        would_uuid = (
            _canonical_uuid(identity.get("proposed_product_uuid"))
            or _canonical_uuid(identity.get("product_uuid")) or candidate
        ) if would else None
        if would and would_uuid:
            would_uuids.add(would_uuid)
            would_rows += 1
            name = identity.get("canonical_name") or identity.get("candidate_canonical_name")
            if name:
                would_names.add(str(name))
        else:
            would = False
        if reliable:
            reliable_uuids.add(_canonical_uuid(identity.get("product_uuid")))
            if identity.get("canonical_name"):
                canonical_names.add(str(identity["canonical_name"]))
        included = reliable if identity_mode == "on" else would
        included_rows += int(included)
        if not (reliable or (identity_mode == "shadow" and would)):
            needs_review_rows += 1
    proposed = _proposed_aggregate(items)
    all_reliable = bool(identities) and all(
        identity_mode == "on" and identity.get("reliable") for identity in identities
    ) and len(reliable_uuids) >= 1
    all_would = bool(identities) and would_rows == len(identities) and bool(would_uuids)
    multi_reliable = bool(all_reliable and len(reliable_uuids) > 1)
    multi_preview = bool(all_would and len(would_uuids) > 1 and not all_reliable)
    if multi_reliable:
        state, mixed = "multi_product_reliable", False
    elif all_reliable and len(reliable_uuids) == 1:
        state = "mixed_reliable" if len(states) > 1 else next(iter(states))
        mixed = False
    elif multi_preview:
        state, mixed = "multi_product_preview", False
    elif all_would and len(would_uuids) == 1:
        state = "mixed_preview" if len(states) > 1 else next(iter(states))
        mixed = False
    elif len(states) == 1 and len(candidate_uuids) <= 1 and len(would_uuids) <= 1:
        state, mixed = next(iter(states)), False
    else:
        state, mixed = "mixed", True
    base = dict(identities[0]) if state not in {"mixed", "multi_product_reliable", "multi_product_preview"} else {}
    label = _IDENTITY_LABELS.get(state, state)
    base.update({
        "mode": identity_mode,
        "producer_mode": identities[0].get("producer_mode") if len({i.get("producer_mode") for i in identities}) == 1 else None,
        "applied": bool(identity_mode == "on" and all_reliable),
        "state": state,
        "states": states,
        "label": label,
        "badge": state,
        "mixed": mixed,
        "mixed_reliable": bool(all_reliable and len(reliable_uuids) == 1 and len(states) > 1),
        "mixed_preview": bool(all_would and len(would_uuids) == 1 and len(states) > 1 and not all_reliable),
        "multi_product": bool(multi_reliable or multi_preview),
        "multi_product_reliable": multi_reliable,
        "multi_product_preview": multi_preview,
        "reliable": bool(all_reliable),
        "would_be_reliable": bool(all_would or all_reliable),
        "would_include_in_on": bool(all_would),
        "total_rows": len(identities),
        "included_rows": included_rows,
        "would_include_rows": would_rows,
        "excluded_rows": len(identities) - included_rows,
        "excluded_are_preview": identity_mode == "shadow",
        "needs_review_rows": needs_review_rows,
        "needs_review": bool(needs_review_rows),
        "identity_review_filter": "review" if needs_review_rows else "no_review",
        "exclusion_reason": (
            None if all_reliable or (identity_mode == "shadow" and all_would)
            else "identity_mixed" if state == "mixed"
            else base.get("exclusion_reason") or f"identity_{state}"
        ),
        "product_id": base.get("product_id") if all_reliable and len(reliable_uuids) == 1 else None,
        "product_uuid": next(iter(reliable_uuids)) if all_reliable and len(reliable_uuids) == 1 else (
            base.get("product_uuid") if all_would and len(would_uuids) == 1 and state in {"confirmed", "auto_high", "mixed_preview"} else None
        ),
        "product_uuids": sorted(reliable_uuids) if multi_reliable else [],
        "proposed_product_uuids": sorted(would_uuids) if multi_preview else [],
        "candidate_product_uuid": next(iter(candidate_uuids)) if len(candidate_uuids) == 1 else None,
        "candidate_product_uuids": sorted(candidate_uuids) if len(candidate_uuids) > 1 else [],
        "canonical_name": next(iter(canonical_names)) if all_reliable and len(canonical_names) == 1 else (
            base.get("canonical_name") if all_would and len(would_uuids) == 1 and state in {"confirmed", "auto_high", "mixed_preview"} else None
        ),
        "canonical_names": sorted(canonical_names or would_names) if (multi_reliable or multi_preview) else [],
        **proposed,
    })
    if state in {"mixed", "multi_product_reliable", "multi_product_preview"}:
        base["candidate_canonical_name"] = None
    return base

def _is_product_row(item: dict) -> bool:
    return (item.get("analysis_status") or "product") == "product"


def build_sheet_views(
    data: dict, year: int | None = None, identity_by_key: dict | None = None,
    identity_mode: str = "off", *, limit: int | None = None, offset: int = 0,
) -> dict:
    """Viste foglio complete di default; ``limit``/``offset`` opzionali
    paginano dopo ordinamento con totali/troncamento in ``pagination``."""
    identity_by_key = identity_by_key or {}
    offset = max(0, int(offset or 0))
    limit = max(0, int(limit)) if limit is not None else None
    _lookup_cache: dict[int, dict] = {}
    def lookup(item):
        return _identity_lookup(identity_by_key, item, _lookup_cache)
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
        identity = lookup(m)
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
        line_items = []
        for line in lines:
            line_identity = lookup(line)
            line_items.append({
                **line, "identity": line_identity,
                "proposed_key": (line_identity or {}).get("proposed_key") or sheet_original_key(line),
            })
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
                             "identity_label": register_identity.get("label"),
                             "identity_badge": register_identity.get("badge") or register_identity.get("state"),
                             "identity_review_filter": "review" if identity_mode != "off" and review_rows else "no_review",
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
        identity = lookup(price)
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
        "identity_mixed_reliable_articles": identity_states.get("mixed_reliable", 0),
        "identity_mixed_preview_articles": identity_states.get("mixed_preview", 0),
        "identity_multi_product_reliable_articles": identity_states.get("multi_product_reliable", 0),
        "identity_multi_product_preview_articles": identity_states.get("multi_product_preview", 0),
        "identity_provisional_articles": identity_states.get("provisional", 0),
        "identity_legacy_articles": identity_states.get("legacy", 0),
        "identity_scope": "distinct_articles_by_internal_key_movements",
        "identity_register_review_invoices": sum(
            1 for row in invoice_rows if row.get("identity_to_review")
        ),        "identity_legacy_unknown_articles": identity_states.get("legacy_unknown", identity_states.get("legacy", 0)),
    }
    rows.sort(key=lambda r: (r["date"] or "", r["article"].lower(), r["internal_key"]))
    totals = {
        "movements": len(rows), "summary": len(summary),
        "deliveries": len(delivery_rows), "prices": len(price_rows),
        "invoices": len(invoice_rows), "xml_checks": len(missing_rows),
        "verify_rows": len(verify_rows),
    }
    def page(values):
        return values[offset:offset + limit] if limit is not None else values
    paged = {
        "movements": page(rows), "summary": page(summary),
        "deliveries": page(delivery_rows), "prices": page(price_rows),
        "invoices": page(invoice_rows), "xml_checks": page(missing_rows),
        "verify_rows": page(verify_rows),
    }
    pagination = {
        "limit": limit, "offset": offset, "totals": totals,
        "returned": {key: len(values) for key, values in paged.items()},
        "truncated": bool(limit is not None and any(
            offset + len(paged[key]) < totals[key] for key in totals
        )),
        "scope": "full_pool" if limit is None else "page_after_sort_checks_full_pool",
    }
    checks = {**checks, "verify_rows": paged["verify_rows"], "pagination": pagination}
    return {
        "source": "sheet", "movements": paged["movements"], "summary": paged["summary"],
        "deliveries": {"year": chosen, "years": years, "rows": paged["deliveries"]},
        "prices": paged["prices"], "invoices": paged["invoices"],
        "xml_checks": paged["xml_checks"], "checks": checks,
        "pagination": pagination,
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


def build_workbook(views: dict, supplier: str, *, max_rows_per_sheet: int | None = None) -> bytes:
    """Excel con le stesse schede del foglio ordini.

    Export completo di default. ``max_rows_per_sheet`` opzionale limita
    dettaglio/prezzi/registro/verifiche e lo dichiara nell'ambito export.
    Sanitizzazione anti-formula in scrittura (niente scansione finale di
    tutte le celle) e consegne sparse: solo i giorni con valori creano
    celle, non 365 celle vuote per articolo.
    """
    from datetime import timedelta
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    yellow = PatternFill("solid", fgColor="FFF2A8")
    red = PatternFill("solid", fgColor="F8C9C9")
    bold = Font(bold=True)
    title_font = Font(bold=True, size=13)
    wb = openpyxl.Workbook()
    limit = max(0, int(max_rows_per_sheet)) if max_rows_per_sheet is not None else None

    def limited(rows):
        return rows[:limit] if limit is not None else rows

    def scope_label(scope: str, total: int) -> str:
        if limit is not None and total > limit:
            return f"{scope} (prime {limit} di {total} righe, limite export dichiarato)"
        return scope

    _row_counts: dict[int, int] = {}

    def safe_append(ws, row, *, fill=None):
        # Niente ws.max_row per riga: openpyxl lo ricalcola su tutte le
        # celle (O(n^2) su export grandi).
        ws.append(row)
        row_no = _row_counts.get(id(ws), 0) + 1
        _row_counts[id(ws)] = row_no
        # Solo le celle appena scritte: testo formula/DDE forzato a testo
        # con quotePrefix, valore mostrato invariato. Numeri veri restano
        # numerici; stringhe numeriche negative restano testo dichiarato
        # solo se non sono numeri (es. "-2+3" è formula-like).
        for idx, value in enumerate(row, 1):
            if fill is not None:
                ws.cell(row_no, idx).fill = fill
            if not isinstance(value, str) or not value:
                continue
            stripped = value.lstrip(" \t\r\n")
            if value[0] in "\t\r" or (stripped and stripped[0] in "=+-@|%"):
                cell = ws.cell(row_no, idx)
                cell.data_type = "s"
                cell.quotePrefix = True
        return row_no

    def set_cell(ws, row_no, col_no, value, *, font=None, fill=None):
        cell = ws.cell(row_no, col_no, value)
        if font is not None:
            cell.font = font
        if fill is not None:
            cell.fill = fill
        if isinstance(value, str) and value:
            stripped = value.lstrip(" \t\r\n")
            if value[0] in "\t\r" or (stripped and stripped[0] in "=+-@|%"):
                cell.data_type = "s"
                cell.quotePrefix = True
        return cell

    def sheet(title, header, rows, first=False, preamble=None, row_fills=None):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        for line in preamble or []:
            safe_append(ws, line)
        header_row = _row_counts.get(id(ws), 0) + 1
        safe_append(ws, header)
        for cell in ws[header_row]:
            cell.font = bold
        for index, row in enumerate(rows):
            fill = row_fills[index] if row_fills else None
            safe_append(ws, row, fill=fill)
        ws.freeze_panes = f"A{header_row + 1}"
        for i, h in enumerate(header, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, min(48, len(str(h)) + 4))
        return ws

    identity_mode = str((views.get("identity") or {}).get("mode") or "off")
    mode_label = {"off": "legacy (identità non applicata)", "shadow": "anteprima identità", "on": "identità attiva"}.get(identity_mode, identity_mode)
    state_labels = {
        "confirmed": "confermato", "auto_high": "automatico affidabile",
        "suggested": "suggerito da verificare", "unknown": "ignoto",
        "conflict": "conflitto", "rejected": "rifiutato", "archived": "archiviato",
        "mixed": "misto da verificare", "mixed_reliable": "confermato/automatico affidabile",
        "mixed_preview": "confermato/automatico in anteprima · non applicato",
        "multi_product_reliable": "più prodotti affidabili",
        "multi_product_preview": "più prodotti in anteprima · non applicati",
        "legacy": "legacy", "legacy_unknown": "legacy ignoto",
        "superseded": "sostituito", "expired": "scaduto", "future": "futuro",
        "provisional": "provvisorio da verificare",
    }
    _identity_cells_cache: dict[tuple, list] = {}

    def identity_cells(item: dict, scope: str) -> list:
        identity = item.get("identity") if isinstance(item.get("identity"), dict) else {}
        state = str(identity.get("state") or ("legacy" if identity_mode == "off" else "unknown"))
        # Top-level presente ma azzerato (provisional/mixed/multi) vince:
        # canonico/UUID non si riesumano dal dict identità.
        def top(field):
            return item[field] if field in item else identity.get(field)
        canonical = top("canonical_name")
        candidate_name = top("candidate_canonical_name")
        product_uuid = top("product_uuid")
        candidate_uuid = top("candidate_product_uuid")
        if state in {"provisional", "legacy", "legacy_unknown", "mixed",
                     "multi_product_reliable", "multi_product_preview"}:
            canonical = None
            product_uuid = None
        reliable = identity.get("reliable")
        would = identity.get("would_include_in_on")
        reliable_label = (
            "non applicata (legacy)" if identity_mode == "off"
            else "sì" if reliable
            else "anteprima: sarebbe inclusa" if would
            else "no"
        )
        key = (state, reliable_label, canonical, candidate_name, product_uuid, candidate_uuid, scope)
        cached = _identity_cells_cache.get(key)
        if cached is None:
            cached = [
                mode_label, state_labels.get(state, state), reliable_label,
                canonical, candidate_name, product_uuid, candidate_uuid, scope,
            ]
            _identity_cells_cache[key] = cached
        return cached

    identity_header = [
        "Modalità identità", "Stato identità", "Affidabile", "Prodotto canonico",
        "Prodotto candidato", "UUID prodotto", "UUID candidato", "Ambito export",
    ]

    mv = views["movements"]
    sheet("Dettaglio articoli",
          ["Articolo (Descrizione)", "Quantità", "UM", "Data ordine", "Cod. articolo", "N. ordine", "N. fattura", "Data fattura", "Tipo documento", "Note", *identity_header],
          [[m["article"], m["quantity"], m["unit"], m.get("order_date"), m.get("code"), m.get("order_number"), m["invoice_number"], m.get("invoice_date") or m.get("date"), m["document_type"], m.get("note"), *identity_cells(m, scope_label("tutte le righe dettaglio", len(mv)))] for m in limited(mv)], first=True)
    summary = views["summary"]
    sheet("Riepilogo per articolo",
          ["Articolo (Descrizione)", "Cod. articolo", "UM", "Quantità totale (netta)", "di cui resi (note di credito)", "N. righe", "Primo ordine", "Ultimo ordine", *identity_header],
          [[r["article"], r.get("code"), r["unit"], r["net_quantity"], r["credited_quantity"], r["rows"], r["first_date"], r["last_date"], *identity_cells(r, scope_label("tutti gli articoli riepilogo", len(summary)))] for r in limited(summary)])

    deliveries = views["deliveries"]
    year = deliveries.get("year")
    ws = wb.create_sheet("consegne giornaliere")
    safe_append(ws, [f"CONSEGNE GIORNALIERE {supplier} | ANNO {year}"])
    ws["A1"].font = title_font
    safe_append(ws, ["Data di riferimento: data ordine; se mancante, data fattura (giallo). Resi: quantità negative (rosso)."])
    safe_append(ws, [])
    if year:
        days = [date(year, 1, 1) + timedelta(days=i) for i in range((date(year + 1, 1, 1) - date(year, 1, 1)).days)]
        safe_append(ws, ["ARTICOLO / PRODOTTO (sotto: prezzo)"] + days)
        for cell in ws[4]:
            cell.font = bold
        for cell in ws[4][1:]:
            cell.number_format = "dd/mm"
        day_index = {d.isoformat(): idx for idx, d in enumerate(days, 2)}
        for r in limited(deliveries["rows"]):
            label = r["article"] + f" — {identity_cells(r, '')[1]}" + (f" · {r.get('canonical_name')}" if r.get("canonical_name") else "")
            row_no = safe_append(ws, [label])
            invoice_days = set(r.get("invoice_date_days") or [])
            for day, value in (r.get("days") or {}).items():
                idx = day_index.get(day)
                if idx is None or value is None:
                    continue
                fill = red if value < 0 else yellow if day in invoice_days else None
                set_cell(ws, row_no, idx, value, fill=fill)
            price_row = safe_append(ws, [f"   ↳ Prezzo unitario (€/ {r['unit']})"])
            for day, value in (r.get("prices") or {}).items():
                idx = day_index.get(day)
                if idx is not None and value is not None:
                    set_cell(ws, price_row, idx, value)
        ws.freeze_panes = "B5"
        ws.column_dimensions["A"].width = 42

    c = views["checks"]
    verify = c.get("verify_rows", [])
    ws = sheet(
        "Verifiche",
        ["Riga origine", "Codice", "Articolo", "Quantità", "UM", "Data utilizzata", "Tipo documento", "Motivo verifica", *identity_header],
        [[r["origin_row"], r["code"], r["article"], r["quantity"], r["unit"], r["date_used"], r["document_type"], r["reason"], *identity_cells(r, scope_label("righe da verificare", len(verify)))] for r in limited(verify)],
        preamble=[
            [f"VERIFICHE DATI | ORDINI {supplier}"],
            ["Articoli distinti", c["distinct_articles"], "Movimenti", c["movements"],
             "Date ordine mancanti", c["undated_movements"], "Note di credito", c["credit_notes"]],
            ["Criterio: data ordine; in sua assenza, data fattura. I resi (note di credito) sono quantità negative."],
            [],
        ],
    )
    ws["A1"].font = title_font
    ws.freeze_panes = "A6"

    prices = views["prices"]
    sheet("Prezzi da fatture",
          ["Data fattura", "Numero fattura", "Data DDT", "Tipo doc.", "Codice articolo", "Descrizione", "Quantità (+/-)", "UM", "Prezzo unit. €", "Totale riga (+/-) €", "IVA %", "File XML", "Riga fattura", *identity_header],
          [[p.get("invoice_date"), p.get("invoice_number"), p.get("ddt_date"), p.get("doc_type"), p.get("code"), p.get("description"), p.get("quantity"), p.get("unit"), p.get("unit_price"), p.get("line_total"), p.get("vat_rate"), p.get("xml_file"), p.get("invoice_line"), *identity_cells(p, scope_label("tutte le righe prezzo", len(prices)))] for p in limited(prices)])
    invoices = views["invoices"]
    states_cache: dict[tuple, str] = {}
    def states_label(item):
        key = tuple(sorted((item.get("identity_states") or {}).items()))
        if key not in states_cache:
            states_cache[key] = ", ".join(
                f"{state_labels.get(k, k)}: {v}" for k, v in key
            )
        return states_cache[key]
    invoice_rows = limited(invoices)
    sheet("Fatture ricevute",
          ["Data fattura", "Numero fattura", "Data DDT", "Tipo", "Righe prodotto", "Imponibile da righe €", "IVA riepilogo €", "Totale fattura €", "XML origine", "Esito quadratura", "Differenza €", *identity_header, "Righe identità da verificare", "Stati identità", "Filtro identità"],
          [[i.get("invoice_date"), i.get("invoice_number"), i.get("ddt_date"), i.get("doc_type"), i.get("product_rows"), i.get("rows_amount"), i.get("vat"), i.get("total"), i.get("xml_file"), i.get("outcome"), i.get("difference"), *identity_cells(i, scope_label("registro fatture, righe prezzo per numero fattura", len(invoices))), i.get("identity_review_rows"), states_label(i), "da verificare" if i.get("identity_to_review") else "ok"] for i in invoice_rows],
          row_fills=[yellow if i["outcome"] == "VERIFICARE" else None for i in invoice_rows])
    xml_checks = views.get("xml_checks", [])
    preamble = [[f"STATO COMPLETAMENTO | PREZZI {supplier}"]]
    for label, key in [("Fatture XML ricevute", "invoices"), ("Righe articoli con prezzo", "price_rows"), ("Movimenti nel dettaglio", "movements"),
                       ("Prezzi ancora mancanti", "missing_prices"), ("Numeri fattura ancora da ricevere", "missing_xml_invoices"),
                       ("Scostamenti quantità / fattura", "quantity_mismatches")]:
        preamble.append([label, c[key]])
    preamble.append([])
    ws = sheet("Controlli XML", ["N. fattura mancante", "Data fattura", "Movimenti", "Note", "XML ricevuto?"],
               [[r["invoice_number"], r["invoice_date"], r["movements"], r["note"], "NO"] for r in limited(xml_checks)],
               preamble=preamble)
    ws["A1"].font = title_font
    ws.freeze_panes = "A10"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
