"""Foglio ordini del fornitore (formato «Ordini <fornitore> … fatture.xlsx»): lettura e viste.

Il file ha un foglio «Dettaglio articoli» (ordini/consegne), «Prezzi da fatture» (righe dagli XML) e
«Fatture ricevute» (registro). Le altre viste del foglio (riepilogo, consegne giornaliere, verifiche,
controlli XML, schede articolo) sono formule: qui si ricalcolano dagli stessi dati, senza inventare nulla.
"""
from __future__ import annotations

import io
import json
import re
import uuid as _uuid
from collections import defaultdict
from datetime import date, datetime

from .normalization import fill_normalized_price, normalize_text

_TOLERANCE = 0.02  # come il foglio: |imponibile + IVA - totale| <= 0,02

# Cap liste payload (identity/descrizioni/codici): oltre, metadata
# ``<campo>_total``/``<campo>_truncated`` dichiarano il totale reale.
LIST_CAP = 50


def _capped(values) -> tuple[list, int, bool]:
    values = list(values)
    return values[:LIST_CAP], len(values), len(values) > LIST_CAP


def _capped_fields(field: str, values) -> dict:
    capped, total, truncated = _capped(values)
    return {field: capped, f"{field}_total": total, f"{field}_truncated": truncated}


def _pagination_meta(limit, offset, totals: dict, returned: dict, scope: str) -> dict:
    # ``limit=0`` dichiara troncamento ma non può avanzare: next_offset
    # resta None (mai offset+0, che farebbe loopare il client) e
    # ``can_progress`` è False finché il limit non torna positivo.
    limit_zero = limit == 0
    sections = {}
    for key, total in totals.items():
        ret = returned.get(key, 0)
        has_more = bool(limit is not None and offset + ret < total)
        sections[key] = {
            "total": total, "returned": ret, "has_more": has_more,
            "next_offset": offset + limit if has_more and not limit_zero else None,
            "offset_beyond_total": bool(offset > 0 and offset >= total),
            "truncated": has_more,
            "limit_zero": limit_zero,
            "can_progress": bool(has_more and not limit_zero),
        }
    has_more = any(section["has_more"] for section in sections.values())
    return {
        "limit": limit, "offset": offset, "totals": totals,
        "returned": returned, "sections": sections,
        "has_more": has_more,
        "next_offset": (
            offset + limit if has_more and limit is not None and not limit_zero
            else None
        ),
        "limit_zero": limit_zero,
        "can_progress": bool(has_more and not limit_zero),
        "offset_beyond_total": bool(
            offset > 0 and totals and offset >= max(totals.values())
        ),
        "offset_beyond_any_total": bool(
            offset > 0 and totals and offset >= min(totals.values())
        ),
        "truncated": has_more, "scope": scope,
    }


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
    # Shape reale shadow/contratto: UUID e canonico possono stare solo
    # nei campi candidato (product_uuid/canonical assenti finché non
    # applicato). Il candidato dichiarato è lo stesso UUID proposto.
    applied_uuid = product_uuid or candidate_uuid
    applied_name = canonical if isinstance(canonical, str) and canonical.strip() else candidate_name
    applied_shape = bool(
        state in {"confirmed", "auto_high"} and shape_ok and applied_uuid
        and isinstance(applied_name, str) and applied_name.strip()
        and slim.get("match_status") in (None, state)
        and band in (None, state)
        and (candidate_uuid is None or product_uuid is None or candidate_uuid == product_uuid)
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
    # UUID would-be/reliable è anche candidato dichiarato (come ordini):
    # mai un UUID slim senza candidato corrispondente.
    if (reliable or would_be) and applied_uuid:
        candidate_uuid = candidate_uuid or applied_uuid
        if not (isinstance(slim.get("candidate_canonical_name"), str)
                and slim["candidate_canonical_name"].strip()):
            slim["candidate_canonical_name"] = applied_name
    slim["candidate_product_uuid"] = candidate_uuid if state in {
        "suggested", "provisional", "legacy", "legacy_unknown",
    } or would_be or reliable else None
    # Proposta qualificata: suggested propone solo con prodotto attivo,
    # identità confermata, UUID canonico e nome candidato. Provisional/
    # legacy/archiviato/senza nome restano candidati da verificare, mai
    # ``proposed_*`` (coerente con ordini/Excel).
    suggested_qualified = bool(
        state == "suggested" and shape_ok and candidate_uuid
        and isinstance(slim.get("candidate_canonical_name"), str)
        and slim["candidate_canonical_name"].strip()
    )
    slim["proposed_product_uuid"] = (
        applied_uuid if (reliable or would_be)
        else candidate_uuid if suggested_qualified else None
    )
    if reliable or (would_be and state in {"confirmed", "auto_high"}):
        slim["product_uuid"] = applied_uuid
        if not (isinstance(slim.get("canonical_name"), str)
                and slim["canonical_name"].strip()):
            slim["canonical_name"] = applied_name
    else:
        slim["product_uuid"] = None
        slim["product_id"] = None
        slim["canonical_name"] = None
        if state not in {"suggested", "provisional", "legacy", "legacy_unknown"}:
            slim["candidate_product_id"] = None
            slim["candidate_canonical_name"] = None
    # proposed_key ricalcolata sempre: una chiave proposta autodichiarata
    # (unknown/conflict/extra) non sopravvive allo slim. Senza proposta
    # qualificata resta None e il chiamante usa la chiave originale.
    proposed_uuid = _canonical_uuid(slim.get("proposed_product_uuid"))
    slim["proposed_key"] = f"product:{proposed_uuid}" if proposed_uuid else None
    if state == "suggested" and not band:
        slim["band"] = "suggested"
    slim.setdefault("label", _IDENTITY_LABELS.get(state, state))
    slim.setdefault("badge", state)
    # Liste/dict extra/aggregate cappati con metadata: niente payload
    # illimitati da campi autodichiarati (aliases, codici, proposte,
    # states/reasons forgiati...). ``states`` noto resta intero perché
    # ha poche chiavi reali; oltre il cap si dichiara il totale.
    for field in list(slim):
        value = slim[field]
        if isinstance(value, list) and len(value) > LIST_CAP:
            capped, total, truncated = _capped(value)
            slim[field] = capped
            slim[f"{field}_total"] = total
            slim[f"{field}_truncated"] = truncated
        elif isinstance(value, dict) and len(value) > LIST_CAP:
            keys = sorted(value, key=lambda k: str(k))[:LIST_CAP]
            slim[field] = {key: value[key] for key in keys}
            slim[f"{field}_total"] = len(value)
            slim[f"{field}_truncated"] = True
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
    # vuote su ogni movimento/riga prezzo del payload. Cappate con
    # metadata; ``canonical_names`` solo multi-prodotto (mai mixed:
    # nomi canonici misti non sono un prodotto canonico).
    if state in {"multi_product_reliable", "multi_product_preview"}:
        for field in ("product_uuids", "proposed_product_uuids", "canonical_names"):
            values = identity.get(field) or []
            if len(values) > 1:
                fields.update(_capped_fields(field, values))
    for field in ("candidate_product_uuids", "candidate_canonical_names"):
        values = identity.get(field) or []
        if len(values) > 1:
            fields.update(_capped_fields(field, values))
    return fields

def _proposed_aggregate(items: list[dict]) -> dict:
    proposed_keys = sorted({str(item.get("proposed_key")) for item in items if item.get("proposed_key")})
    return {
        "proposed_key": proposed_keys[0] if len(proposed_keys) == 1 else None,
        **_capped_fields("proposed_keys", proposed_keys),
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
    _slim_cache: dict[int, dict] = {}
    for raw in raw_identities:
        # Stesso dict identità condiviso da molte righe: slim una volta.
        cached = _slim_cache.get(id(raw))
        if cached is None:
            cached = _slim_identity(raw) or {}
            _slim_cache[id(raw)] = cached
        identity = cached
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
    candidate_names: set[str] = set()
    would_names: set[str] = set()
    needs_review_rows = included_rows = would_rows = 0
    would_be_rows = suggested_rows = other_rows = 0
    for identity in identities:
        state = str(identity.get("state") or "unknown")
        states[state] = states.get(state, 0) + 1
        candidate = _canonical_uuid(identity.get("candidate_product_uuid"))
        if candidate:
            candidate_uuids.add(candidate)
            if identity.get("candidate_canonical_name"):
                candidate_names.add(str(identity["candidate_canonical_name"]))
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
        # Bucket dichiarati a parte: suggested (proposta, anche
        # auto_high would-be) e other (né reliable/would/suggested)
        # non si confondono coi conteggi economici/preview.
        if identity.get("would_be_reliable") or reliable:
            would_be_rows += 1
        if state == "suggested":
            suggested_rows += 1
        elif not reliable and not would:
            other_rows += 1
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
        # Suggested auto_high: would-be aggregato True ma would-include
        # False (proposta esclusa), come negli ordini. Suggested
        # ordinario foglio (banda suggested): would-be False.
        "would_be_reliable": bool(
            all_would or all_reliable
            or (identities and all(
                i.get("would_be_reliable") or i.get("reliable") for i in identities
            ))
        ),
        "would_include_in_on": bool(all_would),
        "total_rows": len(identities),
        "included_rows": included_rows,
        "would_include_rows": would_rows,
        "would_be_rows": would_be_rows,
        "suggested_rows": suggested_rows,
        "other_rows": other_rows,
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
        **_capped_fields(
            "product_uuids", sorted(reliable_uuids) if multi_reliable else []
        ),
        **_capped_fields(
            "proposed_product_uuids", sorted(would_uuids) if multi_preview else []
        ),
        "candidate_product_uuid": next(iter(candidate_uuids)) if len(candidate_uuids) == 1 else None,
        **_capped_fields(
            "candidate_product_uuids",
            sorted(candidate_uuids) if len(candidate_uuids) > 1 else [],
        ),
        "canonical_name": next(iter(canonical_names)) if all_reliable and len(canonical_names) == 1 else (
            base.get("canonical_name") if all_would and len(would_uuids) == 1 and state in {"confirmed", "auto_high", "mixed_preview"} else None
        ),
        **_capped_fields(
            "canonical_names",
            sorted(canonical_names or would_names) if (multi_reliable or multi_preview) else [],
        ),
        **_capped_fields(
            "candidate_canonical_names",
            sorted(candidate_names) if len(candidate_names) > 1 else [],
        ),
        # Proposto aggregato solo se univoco e qualificato dalle righe:
        # mai ereditato dalla prima identità in mixed/multi.
        "proposed_product_uuid": (
            next(iter(would_uuids)) if all_would and len(would_uuids) == 1
            else next(iter(reliable_uuids)) if all_reliable and len(reliable_uuids) == 1
            else base.get("proposed_product_uuid")
            if state == "suggested" and len(candidate_uuids) == 1
            else None
        ),
        **proposed,
    })
    if state in {"mixed", "multi_product_reliable", "multi_product_preview"} or len(candidate_names) != 1:
        base["candidate_canonical_name"] = None
    return base

def _is_product_row(item: dict) -> bool:
    return (item.get("analysis_status") or "product") == "product"


def _aggregate_state(items: list[dict], identity_mode: str) -> str | None:
    """Stato aggregato leggero per checks, stessa logica di
    ``_aggregate_identity`` senza costruire il dict completo."""
    if identity_mode == "off":
        return None
    if not items:
        return None
    states: dict[str, int] = {}
    reliable_uuids: set[str] = set()
    would_uuids: set[str] = set()
    candidate_uuids: set[str] = set()
    would_rows = 0
    all_reliable_flag = True
    for item in items:
        identity = item.get("identity") if isinstance(item.get("identity"), dict) else {}
        # Identità riga già slim da lookup; ri-slim solo se shape grezza
        # con evidence o senza proposed (aggregati esterni).
        if "evidence" in identity:
            identity = _slim_identity(identity) or {}
        state = str(identity.get("state") or "unknown")
        states[state] = states.get(state, 0) + 1
        candidate = _canonical_uuid(identity.get("candidate_product_uuid"))
        if candidate:
            candidate_uuids.add(candidate)
        reliable = bool(
            identity_mode == "on" and identity.get("reliable")
            and _canonical_uuid(identity.get("product_uuid"))
        )
        if reliable:
            reliable_uuids.add(_canonical_uuid(identity.get("product_uuid")))
        if not (identity_mode == "on" and identity.get("reliable")):
            all_reliable_flag = False
        would = bool(identity.get("would_include_in_on"))
        if identity_mode == "on" and identity.get("producer_mode") == "shadow":
            would = False
        would_uuid = (
            _canonical_uuid(identity.get("proposed_product_uuid"))
            or _canonical_uuid(identity.get("product_uuid")) or candidate
        ) if would else None
        if would and would_uuid:
            would_uuids.add(would_uuid)
            would_rows += 1
    all_reliable = bool(items) and all_reliable_flag and len(reliable_uuids) >= 1
    all_would = bool(items) and would_rows == len(items) and bool(would_uuids)
    if all_reliable and len(reliable_uuids) > 1:
        return "multi_product_reliable"
    if all_reliable and len(reliable_uuids) == 1:
        return "mixed_reliable" if len(states) > 1 else next(iter(states))
    if all_would and len(would_uuids) > 1 and not all_reliable:
        return "multi_product_preview"
    if all_would and len(would_uuids) == 1:
        return "mixed_preview" if len(states) > 1 else next(iter(states))
    if len(states) == 1 and len(candidate_uuids) <= 1 and len(would_uuids) <= 1:
        return next(iter(states))
    return "mixed"


def build_sheet_views(
    data: dict, year: int | None = None, identity_by_key: dict | None = None,
    identity_mode: str = "off", *, limit: int | None = None, offset: int = 0,
) -> dict:
    """Viste foglio; ``limit``/``offset`` paginano dopo ordinamento.

    Totali/troncamento in ``pagination``, checks sull'intero pool.
    Con ``limit`` aggregati identity, giorni consegne, righe prezzo/
    verifica e campi identity movimento sono costruiti solo per la
    pagina: resta scansione leggera pool per totali/checks/sort
    (limite residuo dichiarato in ``pagination.scope``).
    """
    identity_by_key = identity_by_key or {}
    # Consumatore assente/invalido: fail-closed legacy, mai inferito
    # dal producer nella mappa identità.
    if identity_mode not in {"off", "shadow", "on"}:
        identity_mode = "off"
    offset = max(0, int(offset or 0))
    limit = max(0, int(limit)) if limit is not None else None
    _lookup_cache: dict[int, dict] = {}
    _lookup_by_key: dict[str, dict | None] = {}
    def lookup(item):
        # Off legacy: nessuna identità da cercare/slimmare per riga.
        if identity_mode == "off":
            return None
        # Cache per chiave identità: migliaia di righe dello stesso
        # articolo non ricalcolano normalize/lookup a ogni occorrenza.
        cache_key = sheet_identity_key(item)
        if cache_key not in _lookup_by_key:
            _lookup_by_key[cache_key] = _identity_lookup(
                identity_by_key, item, _lookup_cache
            )
        return _lookup_by_key[cache_key]
    # analysis_status != product è escluso sempre, anche off/shadow.
    movements = [m for m in (data.get("movements") or []) if _is_product_row(m)]
    # Prezzi foglio in ordine deterministico dichiarato (data, numero,
    # codice, descrizione, riga origine): la paginazione a offset è
    # stabile anche se l'ordine d'ingresso del foglio cambia, i tie
    # non dipendono dalla posizione casuale nel payload salvato.
    prices = sorted(
        (p for p in (data.get("prices") or []) if _is_product_row(p)),
        key=lambda p: (
            p.get("invoice_date") or "", str(p.get("invoice_number") or ""),
            str(p.get("code") or ""), str(p.get("description") or "").lower(),
            p.get("origin_row") if isinstance(p.get("origin_row"), (int, float)) else 0,
            p.get("invoice_line") if isinstance(p.get("invoice_line"), (int, float)) else 0,
        ),
    )
    registry = data.get("invoices") or []

    price_by_key: dict[tuple[str, str], dict] = {}
    for p in prices:
        price_by_key.setdefault((p["code"], p["invoice_number"]), p)

    rows = []
    _normalized_cache: dict[tuple, dict] = {}
    for m in movements:
        used = m["order_date"] or m["invoice_date"]
        price = price_by_key.get((m["code"], m["invoice_number"]))
        unit_price = price["unit_price"] if price else None
        if unit_price:
            normalized_key = (m["article"], m["unit"], unit_price, m["quantity"])
            if normalized_key not in _normalized_cache:
                _normalized_cache[normalized_key] = fill_normalized_price({
                    "unit_price": unit_price, "quantity": m["quantity"], "original_unit": m["unit"], "original_description": m["article"],
                })
            normalized = _normalized_cache[normalized_key]
        else:
            normalized = {}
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
            "identity": identity,
        })

    def enrich_movement(row: dict) -> dict:
        if "canonical_name" not in row:
            row.update(_identity_fields(row.get("identity")))
        return row

    # Riepilogo per articolo: descrittori leggeri, aggregato in pagina.
    by_code: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        # Unità vuota con normalizzata KG = KG esplicito (come ordini).
        unit_key = (
            normalize_text(str(r["unit"] or ""))
            or str(r.get("normalized_unit") or "").strip().lower()
        ) if identity_mode == "on" else ""
        r["group_unit"] = unit_key
        r["group_key"] = f"{r['internal_key']}|unit:{unit_key}" if identity_mode == "on" else r["internal_key"]
        by_code[(r["internal_key"], unit_key)].append(r)
    summary_descriptors = []
    for (internal_key, unit_key), items in by_code.items():
        first_date = last_date = None
        net_quantity = credited_quantity = 0.0
        units: set[str] = set()
        for i in items:
            net_quantity += i["quantity"]
            if i["quantity"] < 0:
                credited_quantity += i["quantity"]
            if i["unit"]:
                units.add(i["unit"])
            if i["order_date"]:
                first_date = i["order_date"] if first_date is None or i["order_date"] < first_date else first_date
                last_date = i["order_date"] if last_date is None or i["order_date"] > last_date else last_date
        summary_descriptors.append({
            "internal_key": internal_key, "unit_key": unit_key, "items": items,
            "article": items[0]["article"], "units": sorted(units),
            "net_quantity": net_quantity, "credited_quantity": credited_quantity,
            "first_date": first_date, "last_date": last_date,
        })
    summary_descriptors.sort(
        key=lambda d: (d["article"].lower(), d["internal_key"], d["unit_key"])
    )

    def enrich_summary(d: dict) -> dict:
        items = d["items"]
        identity = _aggregate_identity(items, identity_mode)
        return {
            "code": items[0]["code"], "article": d["article"],
            **_capped_fields(
                "source_descriptions", sorted({i["article"] for i in items})
            ),
            "unit": items[0]["unit"] if identity_mode != "on" else ", ".join(d["units"][:LIST_CAP]) + (f" … (+{len(d['units']) - LIST_CAP})" if len(d["units"]) > LIST_CAP else ""),
            "original_unit": d["units"][0] if len(d["units"]) == 1 else None,
            **_capped_fields("original_units", d["units"]),
            "key": items[0]["original_key"], "original_key": items[0]["original_key"],
            "original_key_type": items[0]["original_key_type"],
            "internal_key": d["internal_key"],
            "stable_key": items[0]["original_key"], "group_key": items[0]["group_key"],
            "group_unit": d["unit_key"],
            **_proposed_aggregate(items),
            **_identity_fields(identity),
            "identity": identity,
            "net_quantity": round(d["net_quantity"], 4),
            # Segno coerente ordini/foglio: resi negativi, abs a parte.
            "credited_quantity": round(d["credited_quantity"], 4),
            "credited_quantity_abs": round(abs(d["credited_quantity"]), 4),
            "rows": len(items),
            "first_date": d["first_date"], "last_date": d["last_date"],
        }

    # Consegne: descrittori per gruppo/anno, giorni solo in pagina.
    years = sorted({int(r["date"][:4]) for r in rows if r["date"]})
    chosen = year if year in years else (years[-1] if years else None)
    delivery_descriptors: dict[tuple[str, str], dict] = {}
    if chosen is not None:
        for r in rows:
            if not r["date"] or int(r["date"][:4]) != chosen:
                continue
            grid_key = (r["internal_key"], r.get("group_unit") or "")
            if grid_key not in delivery_descriptors:
                delivery_descriptors[grid_key] = {
                    "grid_key": grid_key, "first": r,
                    "article": r["article"], "internal_key": r["internal_key"],
                    "unit_key": r.get("group_unit") or "",
                }
    delivery_list = sorted(
        delivery_descriptors.values(),
        key=lambda d: (d["article"].lower(), d["internal_key"], d["unit_key"]),
    )

    def enrich_delivery(d: dict) -> dict:
        first = d["first"]
        items = [
            r for r in by_code[d["grid_key"]]
            if r["date"] and chosen is not None and int(r["date"][:4]) == chosen
        ]
        identity = _aggregate_identity(items, identity_mode)
        days: dict[str, float] = {}
        day_prices: dict[str, float] = {}
        invoice_date_days_set: set[str] = set()
        for r in items:
            days[r["date"]] = round(days.get(r["date"], 0) + r["quantity"], 4)
            if r["unit_price"] is not None:
                day_prices[r["date"]] = r["unit_price"]
            if r["uses_invoice_date"]:
                invoice_date_days_set.add(r["date"])
        return {
            "code": first["code"], "article": first["article"], "unit": first["unit"],
            "days": days, "prices": day_prices,
            "invoice_date_days": sorted(invoice_date_days_set),
            "key": first["original_key"], "original_key": first["original_key"],
            "original_key_type": first["original_key_type"],
            "internal_key": first["internal_key"],
            "stable_key": first["original_key"], "group_key": first["group_key"],
            "group_unit": d["unit_key"],
            **_proposed_aggregate(items),
            **_identity_fields(identity),
            "identity": identity,
            **_capped_fields(
                "source_descriptions", sorted({i["article"] for i in items})
            ),
        }

    # Registro fatture: review leggera per checks, aggregato in pagina.
    lines_by_invoice: dict[str, list[dict]] = defaultdict(list)
    for p in prices:
        lines_by_invoice[p["invoice_number"]].append(p)

    def _review_count(identities: list[dict | None]) -> int:
        if identity_mode == "off":
            return 0
        if not identities:
            return 1
        count = 0
        for identity in identities:
            identity = identity or {}
            reliable = bool(
                identity_mode == "on" and identity.get("reliable")
                and _canonical_uuid(identity.get("product_uuid"))
            )
            would = bool(identity.get("would_include_in_on"))
            if identity_mode == "on" and identity.get("producer_mode") == "shadow":
                would = False
            if not (reliable or (identity_mode == "shadow" and would)):
                count += 1
        return count

    invoice_descriptors = []
    for inv in registry:
        lines = lines_by_invoice.get(inv["invoice_number"], [])
        amount = round(sum(l["line_total"] or 0 for l in lines), 2)
        diff = round(amount + inv["vat"] - inv["total"], 2)
        review_rows = _review_count([lookup(line) for line in lines])
        invoice_descriptors.append({
            "inv": inv, "lines": lines, "amount": amount, "diff": diff,
            "review_rows": review_rows,
            "outcome": "OK" if abs(diff) <= _TOLERANCE else "VERIFICARE",
        })
    invoice_descriptors.sort(
        key=lambda d: (d["inv"]["invoice_date"] or "", d["inv"]["invoice_number"])
    )

    def enrich_invoice(d: dict) -> dict:
        inv, lines = d["inv"], d["lines"]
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
        review_rows = d["review_rows"]
        return {
            **inv, "product_rows": len(lines), "rows_amount": d["amount"],
            "difference": d["diff"],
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
            "outcome": d["outcome"],
        }

    # Controlli XML / scostamenti: conteggi leggeri sull'intero pool.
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

    qty_by_key: dict[tuple[str, str], float] = defaultdict(float)
    for r in rows:
        qty_by_key[(r["code"], r["invoice_number"])] += r["quantity"]
    price_qty: dict[tuple[str, str], float] = defaultdict(float)
    for p in prices:
        price_qty[(p["code"], p["invoice_number"])] += p["quantity"]
    mismatches = sum(
        1 for key, q in price_qty.items()
        if key in qty_by_key and abs(qty_by_key[key] - q) > 1e-6
    )

    undated_count = sum(1 for r in rows if r["uses_invoice_date"])
    verify_source = sorted(
        (r for r in rows if r["uses_invoice_date"] or r["credit"]),
        key=lambda r: (r["date"] or "", r["origin_row"]),
    )

    def enrich_verify(r: dict) -> dict:
        fields = _identity_fields(r.get("identity"))
        return {
            "origin_row": r["origin_row"], "code": r["code"], "article": r["article"],
            "quantity": r["quantity"], "unit": r["unit"],
            "date_used": r["date"], "document_type": r["document_type"],
            "reason": " / ".join(x for x in ("Senza data ordine" if r["uses_invoice_date"] else "", "Nota di credito" if r["credit"] else "") if x),
            "identity": r.get("identity"),
            "canonical_name": fields.get("canonical_name"),
            "candidate_canonical_name": fields.get("candidate_canonical_name"),
            "product_uuid": fields.get("product_uuid"),
            "candidate_product_uuid": fields.get("candidate_product_uuid"),
        }

    def enrich_price(price: dict) -> dict:
        original_key = sheet_original_key(price)
        identity = lookup(price)
        return {
            **price,
            "key": original_key,
            "original_key": original_key,
            "original_key_type": sheet_key_type(price),
            "internal_key": sheet_internal_key(price),
            "stable_key": original_key,
            "proposed_key": (identity or {}).get("proposed_key") or original_key,
            **_identity_fields(identity),
            "identity": identity,
        }

    # Conteggi identità per articolo distinto: stato leggero esatto.
    rows_by_article: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        rows_by_article[r["internal_key"]].append(r)
    identity_states: dict[str, int] = {}
    if identity_mode != "off":
        for items in rows_by_article.values():
            state = _aggregate_state(items, identity_mode) or "unknown"
            identity_states[state] = identity_states.get(state, 0) + 1
    checks = {
        "distinct_articles": len(rows_by_article),
        "distinct_article_units": len(by_code), "movements": len(rows),
        "undated_movements": undated_count,
        "credit_notes": sum(1 for r in rows if r["document_type"].lower().startswith("nota")),
        "invoices": len(invoice_descriptors), "price_rows": len(prices),
        "invoices_balanced": sum(1 for d in invoice_descriptors if d["outcome"] == "OK"),
        "invoices_with_difference": sum(1 for d in invoice_descriptors if d["outcome"] != "OK"),
        "missing_prices": len(rows) - len(prices),
        "missing_xml_invoices": len(missing_rows),
        "quantity_mismatches": mismatches,
        "not_available": [],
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
            1 for d in invoice_descriptors
            if identity_mode != "off" and d["review_rows"]
        ),
        "identity_legacy_unknown_articles": identity_states.get("legacy_unknown", identity_states.get("legacy", 0)),
    }
    # Tie deterministici dichiarati: stessa data/articolo ordinati per
    # chiave interna, fattura, codice e riga origine (pagine stabili).
    rows.sort(key=lambda r: (
        r["date"] or "", r["article"].lower(), r["internal_key"],
        str(r.get("invoice_number") or ""), str(r.get("code") or ""),
        r.get("origin_row") if isinstance(r.get("origin_row"), (int, float)) else 0,
    ))
    totals = {
        "movements": len(rows), "summary": len(summary_descriptors),
        "deliveries": len(delivery_list), "prices": len(prices),
        "invoices": len(invoice_descriptors), "xml_checks": len(missing_rows),
        "verify_rows": len(verify_source),
    }

    def page(values):
        return values[offset:offset + limit] if limit is not None else values

    paged = {
        "movements": [enrich_movement(r) for r in page(rows)],
        "summary": [enrich_summary(d) for d in page(summary_descriptors)],
        "deliveries": [enrich_delivery(d) for d in page(delivery_list)],
        "prices": [enrich_price(p) for p in page(prices)],
        "invoices": [enrich_invoice(d) for d in page(invoice_descriptors)],
        "xml_checks": page(missing_rows),
        "verify_rows": [enrich_verify(r) for r in page(verify_source)],
    }
    pagination = _pagination_meta(
        limit, offset, totals,
        {key: len(values) for key, values in paged.items()},
        "full_pool" if limit is None
        else "page_after_sort_checks_full_pool_aggregates_deferred_to_page",
    )
    pagination["sort"] = {
        "movements": "date,article,internal_key,invoice_number,code,origin_row",
        "summary": "article,internal_key,group_unit",
        "deliveries": "article,internal_key,group_unit",
        "prices": "invoice_date,invoice_number,code,description,origin_row,invoice_line",
        "invoices": "invoice_date,invoice_number",
        "xml_checks": "invoice_date,invoice_number",
        "verify_rows": "date,origin_row",
        "default_limit": None,
        "ui_limit": 200,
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
HISTORY_DETAIL_DEFAULT_LIMIT = 500


def _history_window(items: list, limit, offset) -> tuple[list, dict]:
    """Finestra history: default ultime ``limit``, offset esplicito
    cronologico. Totali sempre sull'intero pool."""
    total = len(items)
    if limit is None:
        start = max(0, int(offset or 0))
        window = items[start:]
        meta_limit = None
    else:
        meta_limit = max(0, int(limit))
        if offset is None:
            start = max(0, total - meta_limit)
            window = items[start:]
        else:
            start = max(0, int(offset))
            window = items[start:start + meta_limit]
    has_more = bool(start + len(window) < total)
    limit_zero = meta_limit == 0
    # Finestra precedente raggiungibile (history oltre il default):
    # offset cronologico della pagina prima, None se già all'inizio o
    # se limit=0 non può avanzare in nessuna direzione.
    has_previous = bool(start > 0 and not limit_zero)
    return window, {
        "limit": meta_limit, "offset": start, "total": total,
        "returned": len(window), "truncated": len(window) < total,
        "has_more": has_more,
        "next_offset": (
            start + len(window) if has_more and not limit_zero else None
        ),
        "has_previous": has_previous,
        "previous_offset": (
            max(0, start - meta_limit) if has_previous and meta_limit else None
        ),
        "limit_zero": limit_zero,
        "can_progress": bool((has_more or has_previous) and not limit_zero),
        # limit=0/latest: start=total è la fine dichiarata, non oltre.
        "offset_beyond_total": bool(
            start > 0 and start >= total and not (limit_zero and offset is None)
        ),
        "window": "explicit_offset_chronological" if offset is not None
        else "latest" if limit is not None else "full",
    }


def article_page(data: dict, code: str, identity_by_key: dict | None = None, identity_mode: str = "off",
                 *, key_type: str | None = None, unit: str | None = None,
                 history_limit: int | None = HISTORY_DETAIL_DEFAULT_LIMIT,
                 history_offset: int | None = None) -> dict:
    if identity_mode not in {"off", "shadow", "on"}:
        identity_mode = "off"
    # Filtra i movimenti dell'articolo prima delle viste: niente
    # costruzione pesante dell'intero foglio per un dettaglio.
    # Solo chiave originale interna: product:<uuid> non ri-aggrega chiavi
    # foglio diverse; codice e descrizione omonimi non si fondono.
    matching = [
        m for m in (data.get("movements") or [])
        if _is_product_row(m) and sheet_original_key(m) == code
        and (key_type is None or sheet_key_type(m) == key_type)
    ]
    candidates = sorted({sheet_internal_key(m) for m in matching})
    if len(candidates) > 1:
        return {
            "code": code, "ambiguous": True, "candidates": candidates,
            "candidate_key_types": sorted({candidate.split(":", 1)[0] for candidate in candidates}),
            "movements": [], "net_quantity": None, "credited_quantity": None,
            "history_pagination": _history_window([], history_limit, history_offset)[1],
        }
    prices = [
        price for price in (data.get("prices") or [])
        if _is_product_row(price)
        and (price.get("code"), price.get("invoice_number"))
        in {(m.get("code"), m.get("invoice_number")) for m in matching}
    ]
    views = build_sheet_views(
        {"movements": matching, "prices": prices, "invoices": []},
        identity_by_key=identity_by_key, identity_mode=identity_mode,
    )
    def _unit_matches(item) -> bool:
        if unit is None:
            return True
        wanted = normalize_text(unit)
        actual = normalize_text(str(item["unit"] or "")) or str(
            item.get("normalized_unit") or ""
        ).strip().lower()
        return actual == wanted
    items = [m for m in views["movements"] if _unit_matches(m)]
    if not items:
        return {
            "code": code, "movements": [],
            "history_pagination": _history_window([], history_limit, history_offset)[1],
        }
    identity = _aggregate_identity(items, identity_mode)
    quantities_by_unit: dict[str, dict] = {}
    for item in items:
        unit_key = normalize_text(str(item["unit"] or "")) or str(
            item.get("normalized_unit") or ""
        ).strip().lower()
        bucket = quantities_by_unit.setdefault(unit_key, {
            "unit": item["unit"] or item.get("normalized_unit") or "",
            "net_quantity": 0.0, "credited_quantity": 0.0,
            "credited_quantity_abs": 0.0, "rows": 0,
        })
        bucket["net_quantity"] = round(bucket["net_quantity"] + item["quantity"], 4)
        if item["quantity"] < 0:
            bucket["credited_quantity"] = round(bucket["credited_quantity"] + item["quantity"], 4)
            bucket["credited_quantity_abs"] = round(abs(bucket["credited_quantity"]), 4)
        bucket["rows"] += 1
    mixed_units = unit is None and len(quantities_by_unit) > 1
    credited = round(sum(i["quantity"] for i in items if i["quantity"] < 0), 4)
    window, history_pagination = _history_window(items, history_limit, history_offset)
    # Bucket quantità per unità cappati in payload (totali netti/resi
    # restano sull'intero pool): oltre LIST_CAP unità distinte si
    # dichiarano total/truncated, ordine deterministico per unità.
    quantities_total = len(quantities_by_unit)
    if quantities_total > LIST_CAP:
        quantities_by_unit = {
            key: quantities_by_unit[key]
            for key in sorted(quantities_by_unit)[:LIST_CAP]
        }
    return {
        "code": items[0]["code"], "article": items[0]["article"], "unit": items[0]["unit"],
        "key": items[0].get("key"), "original_key": items[0].get("original_key"),
        "original_key_type": items[0].get("original_key_type"),
        "internal_key": items[0].get("internal_key"),
        "stable_key": items[0].get("stable_key"),
        **_proposed_aggregate(items),
        **_identity_fields(identity),
        "identity": identity,
        "movements": window,
        "movements_total": len(items),
        "history_total": len(items),
        "history_pagination": history_pagination,
        "mixed_units": mixed_units,
        "quantities_by_unit": quantities_by_unit,
        "quantities_by_unit_total": quantities_total,
        "quantities_by_unit_returned": len(quantities_by_unit),
        "quantities_by_unit_truncated": quantities_total > len(quantities_by_unit),
        "net_quantity": None if (mixed_units and identity_mode == "on") else round(sum(i["quantity"] for i in items), 4),
        "legacy_net_quantity": round(sum(i["quantity"] for i in items), 4) if mixed_units else None,
        "credited_quantity": None if (mixed_units and identity_mode == "on") else credited,
        "credited_quantity_abs": None if (mixed_units and identity_mode == "on") else round(abs(credited), 4),
        "without_order_date": sum(1 for i in items if i["uses_invoice_date"]),
    }


def dumps(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


_XML_ILLEGAL_RE = re.compile(
    "[^\x09\x0a\x0d\x20-\ud7ff\ue000-\ufffd]"
)


def _xml_safe(value):
    """Rimuove caratteri illegali XML 1.0 da una cella stringa.

    Controlli (tranne tab/newline/CR), surrogati e U+FFFE/U+FFFF
    farebbero fallire openpyxl in salvataggio: vanno tolti da tutte
    le celle, titoli inclusi. Numeri/date invariati.
    """
    if isinstance(value, str):
        return _XML_ILLEGAL_RE.sub("", value)
    return value


def build_workbook(views: dict, supplier: str, *, max_rows_per_sheet: int | None = None) -> bytes:
    """Excel con le stesse schede del foglio ordini.

    Export completo di default. ``max_rows_per_sheet`` opzionale limita
    ogni scheda (dettaglio/riepilogo/consegne/verifiche/prezzi/registro/
    controlli XML) prima di costruire le righe e lo dichiara in ambito
    export, riga ambito consegne e scheda «Ambito export» (visibile
    anche con ``max_rows_per_sheet=0``: sole intestazioni + ambito).
    Se ``views`` è già paginata, i totali in ambito sono quelli di
    ``views["pagination"]["totals"]``. Sanitizzazione anti-formula e
    caratteri XML illegali in scrittura su tutte le celle; consegne
    sparse: solo i giorni con valori creano celle.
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

    _pagination = views.get("pagination") if isinstance(views.get("pagination"), dict) else {}
    _totals = _pagination.get("totals") if isinstance(_pagination.get("totals"), dict) else {}
    _offset = int(_pagination.get("offset") or 0)

    def total_for(key: str, rows) -> int:
        total = _totals.get(key)
        return int(total) if isinstance(total, int) and total >= 0 else len(rows)

    def returned_for(rows) -> int:
        return min(len(rows), limit) if limit is not None else len(rows)

    def scope_label(scope: str, key: str, rows) -> str:
        total = total_for(key, rows)
        returned = returned_for(rows)
        if returned < total:
            if _offset:
                return (
                    f"{scope} ({returned} di {total} righe, pagina export "
                    f"dichiarata offset {_offset})"
                )
            return f"{scope} (prime {returned} di {total} righe, limite export dichiarato)"
        return scope

    _row_counts: dict[int, int] = {}
    _truncated_cells = [0]
    _CELL_LIMIT = 32767
    # Spazi Unicode (NBSP inclusa) prima di un carattere formula:
    # alcuni fogli li ignorano, la cella va forzata a testo comunque.
    _LEADING_SPACE = " \t\r\n\x0b\x0c\u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u200b\u200c\u200d\u2060\u202f\u205f\u3000\ufeff"

    def cell_safe(value):
        value = _xml_safe(value)
        if isinstance(value, str) and len(value) > _CELL_LIMIT:
            # Excel tronca a 32767 in silenzio: tronchiamo noi con
            # dichiarazione in cella e conteggio in «Ambito export».
            marker = f"…[troncato Excel: {len(value)} caratteri totali, limite 32767]"
            _truncated_cells[0] += 1
            return value[:_CELL_LIMIT - len(marker)] + marker
        return value

    def formula_like(value: str) -> bool:
        stripped = value.lstrip(_LEADING_SPACE)
        return bool(
            value[:1] in {"\t", "\r", "\x0b", "\x0c"}
            or (stripped and stripped[0] in "=+-@|%")
        )

    def safe_append(ws, row, *, fill=None):
        row = [cell_safe(value) for value in row]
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
            if formula_like(value):
                cell = ws.cell(row_no, idx)
                cell.data_type = "s"
                cell.quotePrefix = True
        return row_no

    def set_cell(ws, row_no, col_no, value, *, font=None, fill=None):
        value = cell_safe(value)
        cell = ws.cell(row_no, col_no, value)
        if font is not None:
            cell.font = font
        if fill is not None:
            cell.fill = fill
        if isinstance(value, str) and value and formula_like(value):
            cell.data_type = "s"
            cell.quotePrefix = True
        return cell

    def sheet(title, header, rows, first=False, preamble=None, row_fills=None):
        ws = wb.active if first else wb.create_sheet()
        ws.title = _xml_safe(title)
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
    if identity_mode not in {"off", "shadow", "on"}:
        identity_mode = "off"
    mode_label = {"off": "legacy (identità non applicata)", "shadow": "anteprima identità", "on": "identità attiva"}[identity_mode]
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
        # Top-level presente ma azzerato (provisional/mixed/multi) vince
        # sul singolo: canonico/UUID non si riesumano dal dict identità.
        # Le liste multi (nomi/UUID/candidati) si mostrano tutte.
        def top(field):
            return item[field] if field in item else identity.get(field)

        def joined(single, *list_fields):
            values: list[str] = []
            declared_total = 0
            for field in list_fields:
                raw = top(field)
                if isinstance(raw, list):
                    values.extend(str(v) for v in raw if v)
                    total = top(f"{field}_total")
                    if isinstance(total, int) and total > len(raw):
                        declared_total += total - len(raw)
            if single:
                values.append(str(single))
            unique = list(dict.fromkeys(values))
            if not unique:
                return None
            shown = unique[:LIST_CAP]
            hidden = len(unique) - len(shown) + declared_total
            text = "; ".join(shown)
            if hidden:
                text += f"; … (+{hidden} altri, totale {len(unique) + declared_total})"
            return text

        canonical = top("canonical_name")
        candidate_name = top("candidate_canonical_name")
        product_uuid = top("product_uuid")
        candidate_uuid = top("candidate_product_uuid")
        # Canonico/UUID prodotto solo se qualificati: suggested/mixed/
        # provisional/legacy/unknown mostrano solo il candidato, nelle
        # colonne candidato. Liste nomi/UUID solo multi-prodotto.
        qualified = state in {
            "confirmed", "auto_high", "mixed_reliable", "mixed_preview",
            "multi_product_reliable", "multi_product_preview",
        }
        multi = state in {"multi_product_reliable", "multi_product_preview"}
        if not qualified:
            canonical = None
            product_uuid = None
        canonical_cell = joined(
            canonical, *(("canonical_names",) if multi else ())
        )
        candidate_name_cell = joined(candidate_name, "candidate_canonical_names")
        product_uuid_cell = joined(
            product_uuid,
            *(("product_uuids", "proposed_product_uuids") if multi else ()),
        ) if qualified else None
        candidate_uuid_cell = joined(candidate_uuid, "candidate_product_uuids")
        reliable = identity.get("reliable")
        would = identity.get("would_include_in_on")
        reliable_label = (
            "non applicata (legacy)" if identity_mode == "off"
            else "sì" if reliable
            else "anteprima: sarebbe inclusa" if would
            else "no"
        )
        key = (
            state, reliable_label, canonical_cell, candidate_name_cell,
            product_uuid_cell, candidate_uuid_cell, scope,
        )
        cached = _identity_cells_cache.get(key)
        if cached is None:
            cached = [
                mode_label, state_labels.get(state, state), reliable_label,
                canonical_cell, candidate_name_cell,
                product_uuid_cell, candidate_uuid_cell, scope,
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
          [[m["article"], m["quantity"], m["unit"], m.get("order_date"), m.get("code"), m.get("order_number"), m["invoice_number"], m.get("invoice_date") or m.get("date"), m["document_type"], m.get("note"), *identity_cells(m, scope_label("tutte le righe dettaglio", "movements", mv))] for m in limited(mv)], first=True)
    summary = views["summary"]
    sheet("Riepilogo per articolo",
          ["Articolo (Descrizione)", "Cod. articolo", "UM", "Quantità totale (netta)", "di cui resi (note di credito)", "N. righe", "Primo ordine", "Ultimo ordine", *identity_header],
          [[r["article"], r.get("code"), r["unit"], r["net_quantity"], r["credited_quantity"], r["rows"], r["first_date"], r["last_date"], *identity_cells(r, scope_label("tutti gli articoli riepilogo", "summary", summary))] for r in limited(summary)])

    deliveries = views["deliveries"]
    year = deliveries.get("year")
    ws = wb.create_sheet("consegne giornaliere")
    safe_append(ws, [f"CONSEGNE GIORNALIERE {supplier} | ANNO {year}"])
    ws["A1"].font = title_font
    safe_append(ws, ["Data di riferimento: data ordine; se mancante, data fattura (giallo). Resi: quantità negative (rosso)."])
    # Ambito/troncamento consegne sempre visibile, anche max_rows=0
    # o anno assente: articoli esportati su totale dichiarato.
    safe_append(ws, [scope_label(
        "Ambito export consegne giornaliere (articoli)",
        "deliveries", deliveries.get("rows") or [],
    )])
    if year:
        days = [date(year, 1, 1) + timedelta(days=i) for i in range((date(year + 1, 1, 1) - date(year, 1, 1)).days)]
        safe_append(ws, ["ARTICOLO / PRODOTTO (sotto: prezzo)"] + days)
        for cell in ws[4]:
            cell.font = bold
        for cell in ws[4][1:]:
            cell.number_format = "dd/mm"
        day_index = {d.isoformat(): idx for idx, d in enumerate(days, 2)}
        for r in limited(deliveries["rows"]):
            cells = identity_cells(r, "")
            label = r["article"] + f" — {cells[1]}"
            for prefix, value in (
                ("canonico", cells[3]), ("candidato", cells[4]),
                ("UUID", cells[5]), ("UUID candidato", cells[6]),
            ):
                if value:
                    label += f" · {prefix}: {value}"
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
        [[r["origin_row"], r["code"], r["article"], r["quantity"], r["unit"], r["date_used"], r["document_type"], r["reason"], *identity_cells(r, scope_label("righe da verificare", "verify_rows", verify))] for r in limited(verify)],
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
          [[p.get("invoice_date"), p.get("invoice_number"), p.get("ddt_date"), p.get("doc_type"), p.get("code"), p.get("description"), p.get("quantity"), p.get("unit"), p.get("unit_price"), p.get("line_total"), p.get("vat_rate"), p.get("xml_file"), p.get("invoice_line"), *identity_cells(p, scope_label("tutte le righe prezzo", "prices", prices))] for p in limited(prices)])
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
          [[i.get("invoice_date"), i.get("invoice_number"), i.get("ddt_date"), i.get("doc_type"), i.get("product_rows"), i.get("rows_amount"), i.get("vat"), i.get("total"), i.get("xml_file"), i.get("outcome"), i.get("difference"), *identity_cells(i, scope_label("registro fatture, righe prezzo per numero fattura", "invoices", invoices)), i.get("identity_review_rows"), states_label(i), "da verificare" if i.get("identity_to_review") else "ok"] for i in invoice_rows],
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

    # Ambito export: totale/restituite/troncamento per scheda, visibile
    # anche con max_rows_per_sheet=0 (nessuna riga dati nelle schede).
    _sections = [
        ("Dettaglio articoli", "movements", mv),
        ("Riepilogo per articolo", "summary", summary),
        ("consegne giornaliere (articoli)", "deliveries", deliveries.get("rows") or []),
        ("Verifiche", "verify_rows", verify),
        ("Prezzi da fatture", "prices", prices),
        ("Fatture ricevute", "invoices", invoices),
        ("Controlli XML", "xml_checks", xml_checks),
    ]
    if _truncated_cells[0] or any(returned_for(rows) < total_for(key, rows) for _, key, rows in _sections):
        sheet(
            "Ambito export",
            ["Scheda", "Righe totali", "Righe esportate", "Troncato",
             "Limite max righe per scheda", "Ambito"],
            [[
                name, total_for(key, rows), returned_for(rows),
                "sì" if returned_for(rows) < total_for(key, rows) else "no",
                limit if limit is not None else "nessuno",
                scope_label(name, key, rows),
            ] for name, key, rows in _sections] + (
                [["Celle troncate (limite Excel 32767 caratteri)",
                  _truncated_cells[0], _truncated_cells[0], "sì",
                  "32767 caratteri/cella",
                  "Testo troncato con dichiarazione in cella"]]
                if _truncated_cells[0] else []
            ),
            preamble=[
                [f"AMBITO EXPORT | ORDINI {supplier}"],
                ["max_rows_per_sheet=0 esporta sole intestazioni e questo ambito."],
                [],
            ],
        )

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_workbook_from_sheet_data(
    data: dict, supplier: str, *, year: int | None = None,
    identity_by_key: dict | None = None, identity_mode: str = "off",
    max_rows_per_sheet: int | None = None,
) -> bytes:
    """Excel applicando ``max_rows_per_sheet`` prima delle viste pesanti.

    Le viste sono paginate a ``max_rows_per_sheet`` (aggregati/giorni/
    righe prezzo solo per la pagina, checks/totali sull'intero pool),
    poi il workbook dichiara totali/troncamento da ``pagination``.
    """
    views = build_sheet_views(
        data, year, identity_by_key=identity_by_key,
        identity_mode=identity_mode,
        limit=max_rows_per_sheet, offset=0,
    )
    return build_workbook(
        views, supplier, max_rows_per_sheet=max_rows_per_sheet
    )
