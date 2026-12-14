"""Uso dell'identità prodotto nelle viste quotidiane (Fase 1, PR 4).

Semantica del feature flag, uguale in ricerca/catalogo/report/ordini:

- ``off``: comportamento legacy. Le risposte possono dichiarare solo
  ``identity.mode="off"``; nessun filtro, raggruppamento, ordinamento o
  numero economico dipende dalle nuove tabelle identità.
- ``shadow``: le risposte dichiarano stato/affidabilità prevista ed eventuali
  righe che *verrebbero* escluse in ``on``, ma risultati, raggruppamenti e
  numeri economici restano quelli legacy.
- ``on``: ricerca e catalogo possono usare alias/codici; i confronti
  economici usano solo abbinamenti ``confirmed``/``auto_high`` verso un
  prodotto attivo (o risolto dal successore di un prodotto fuso). Suggeriti,
  ignoti, conflitti e rifiuti sono esclusi dal riepilogo principale e sempre
  dichiarati con righe e spesa. Le varianti restano prodotti distinti.

Il modulo è volutamente di sola lettura, salvo le funzioni esplicite di
configurazione/monitoraggio stabile chiamate dagli endpoint esistenti sotto
il lock identità condiviso.
"""
from __future__ import annotations

import json
import math
import uuid as uuid_module
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from .db_migrations import normalize_supplier_code
from .models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    ProductTracking,
    Supplier,
)
from .normalization import normalize_text
from .product_identity import get_product_identity_mode, resolve_active_product

RELIABLE_MATCH_STATUSES = {"confirmed", "auto_high"}
SUGGESTED_MATCH_STATUSES = {"suggested"}
CENTRAL_IDENTITY_CONTRACT_VERSION = "product-identity-v1"
EXCLUDED_POINTS_LIMIT = 500
_IDENTITY_BATCH_SIZE = 500


def canonical_uuid(value: Any) -> str | None:
    """UUID solo in forma canonica minuscola, senza spazi o varianti."""
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = uuid_module.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    if parsed.int == 0:
        return None
    return value if str(parsed) == value else None


def finite_float(value: Any) -> float | None:
    """Numero finito da JSON/DB: bool, inf e nan non sono prezzi/spese."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def finite_decimal(value: Any) -> Decimal:
    number = finite_float(value)
    return Decimal(str(number)) if number is not None else Decimal("0")


def cap_excluded_points(
    points: list[dict[str, Any]], *, limit: int = EXCLUDED_POINTS_LIMIT
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Cap di presentazione degli esclusi; i totali restano dichiarati a parte."""
    capped = list(points[: max(0, limit)])
    return capped, {
        "excluded_points_total": len(points),
        "excluded_points_returned": len(capped),
        "excluded_points_truncated": len(points) > len(capped),
        "excluded_points_limit": max(0, limit),
    }


def selector_totals(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Totali selettore coerenti: osservazioni, media prezzo e spesa."""
    rows = list(entries)
    prices: list[float] = []
    spend = Decimal("0")
    absolute = Decimal("0")
    for entry in rows:
        price = entry.get("price")
        if price is None:
            price = entry.get("_price")
        price_value = finite_float(price)
        if price_value is not None and price_value > 0:
            prices.append(price_value)
        raw_spend = entry.get("spend_eur")
        if raw_spend is None:
            raw_spend = entry.get("row_total")
        if raw_spend is None:
            raw_spend = entry.get("line_total")
        spend_value = finite_decimal(raw_spend)
        spend += spend_value
        absolute += abs(spend_value)
    return {
        "purchases": len(rows),
        "observations": len(rows),
        "avg_price": round(sum(prices) / len(prices), 4) if prices else None,
        "total_spend_eur": _money(spend),
        "absolute_spend_eur": _money(absolute),
    }

_MODE_SEMANTICS = {
    "off": {
        "mode": "off",
        "economic_effect": "legacy",
        "description": "Identità prodotto disattivata: ricerca, report, catalogo e ordini usano il comportamento legacy.",
    },
    "shadow": {
        "mode": "shadow",
        "economic_effect": "declared_only",
        "description": "Anteprima identità: stato e affidabilità sono dichiarati, ma risultati e numeri economici restano legacy.",
    },
    "on": {
        "mode": "on",
        "economic_effect": "identity_first",
        "description": "Identità attiva: i confronti economici usano solo abbinamenti confermati o automatici ad alta affidabilità; gli altri sono esclusi e dichiarati.",
    },
}


def identity_mode_semantics(mode: str) -> dict[str, str]:
    return dict(_MODE_SEMANTICS.get(mode, _MODE_SEMANTICS["off"]))


def _money(value: Any) -> float:
    number = finite_float(value)
    return round(number, 2) if number is not None else 0.0


def _score(value: Any) -> float | None:
    if value is None:
        return None
    number = finite_float(value)
    return round(number, 4) if number is not None else None


def _evidence(match: InvoiceRowMatch | None) -> dict[str, Any]:
    if match is None or not match.evidence_json:
        return {}
    try:
        parsed = json.loads(match.evidence_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def match_band(match: InvoiceRowMatch | None) -> str:
    """Banda effettiva: in shadow ``auto_high`` vive nelle evidenze."""
    if match is None:
        return "unmatched"
    status = str(match.status or "unmatched")
    if status == "suggested":
        band = str(_evidence(match).get("band") or "")
        if band:
            return band
    return status


def match_reliability(match: InvoiceRowMatch | None) -> str:
    if match is not None and str(match.status or "") == "suggested":
        # Banda auto_high in shadow è proposta, non stato applicato.
        return "suggested"
    band = match_band(match)
    if band == "confirmed":
        return "confirmed"
    if band == "auto_high":
        return "auto_high"
    if band.startswith("suggested") or band == "variant_candidate":
        return "suggested"
    if band in {"conflict", "rejected"}:
        return band
    if band == "legacy_unknown":
        return "legacy_unknown"
    return "unknown"


def is_reliable_match(match: InvoiceRowMatch | None) -> bool:
    return match is not None and str(match.status or "") in RELIABLE_MATCH_STATUSES


def is_proposed_reliable_match(match: InvoiceRowMatch | None) -> bool:
    """Affidabile già applicato oppure ``auto_high`` ancora in shadow."""
    return match_band(match) in RELIABLE_MATCH_STATUSES


def exclusion_reason(match: InvoiceRowMatch | None) -> str:
    reliability = match_reliability(match)
    if reliability == "suggested":
        return "identity_suggested"
    if reliability == "conflict":
        return "identity_conflict"
    if reliability == "rejected":
        return "identity_rejected"
    if reliability == "legacy_unknown":
        return "identity_legacy_unknown"
    if reliability == "archived":
        return "identity_archived"
    return "identity_unknown"


def _product_payload(product: Product | None) -> dict[str, Any] | None:
    if product is None:
        return None
    return {
        "product_id": product.id,
        "product_uuid": product.uuid,
        "canonical_name": product.nome_canonico,
        "product_status": product.status,
        "identity_state": product.identity_state,
        "source": product.source,
        "brand": product.marca,
        "flavor": product.gusto,
        "content_quantity": float(product.contenuto_quantita) if product.contenuto_quantita is not None else None,
        "content_unit": product.contenuto_unita,
        "pack_count": product.pezzi_confezione,
        "sale_unit": product.unita_vendita,
    }


def row_identity_payload(
    *,
    mode: str,
    row: InvoiceRow,
    match: InvoiceRowMatch | None,
    product: Product | None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    """Payload identità di una riga, senza riscrivere la descrizione sorgente."""
    if mode == "off":
        return {"mode": "off", "state": "legacy", "reliable": None, "applied": False}
    reliability = match_reliability(match)
    # Un match senza prodotto risolvibile non è mai affidabile, anche se lo
    # status storico dice confirmed/auto_high.
    product_usable = (
        product is not None
        and product.status == "active"
        and canonical_uuid(product.uuid) is not None
    )
    # ``suggested`` con banda auto_high è solo una proposta: would_be=True,
    # ma would_include resta False finché lo status applicato non cambia.
    applied = bool(is_reliable_match(match) and product_usable)
    reliable = mode == "on" and applied
    proposed = bool(is_proposed_reliable_match(match) and product_usable)
    if reliability in RELIABLE_MATCH_STATUSES and not product_usable:
        reliability = "archived" if product is not None and product.status == "archived" else "unknown"
    return {
        "mode": mode,
        "source": "local_authoritative",
        "state": reliability,
        "band": match_band(match),
        "match_status": match.status if match else "unmatched",
        "match_method": match.method if match else None,
        "match_score": _score(match.score) if match else None,
        "reliable": reliable,
        "would_be_reliable": proposed,
        # Effetto economico: in shadow anche un match confirmed è solo dichiarato.
        "applied": reliable,
        "would_include_in_on": applied,
        "exclusion_reason": None if applied else ("identity_archived" if reliability == "archived" else exclusion_reason(match)),
        "supplier_id": supplier.id if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
        **(_product_payload(product) or {
            "product_id": match.product_id if match else row.product_id,
            "product_uuid": None,
            "canonical_name": None,
            "product_status": None,
            "identity_state": None,
        }),
    }


def validate_central_identity_contract(
    contract: Any, *, expected_product_uuid: str | None = None
) -> dict[str, Any]:
    """Valida un contratto centrale/cache prima di usarlo economicamente.

    Regole strette e coerenti col produttore ``product-identity-v1``:
    affidabile solo ``mode=on`` + match applicato confirmed/auto_high
    (status=banda) + UUID canonico non nil + prodotto attivo con
    ``identity_state=confirmed`` (provisional/legacy mai affidabili) +
    canonico non vuoto + ``supplier_id_local`` intero positivo se presente
    + score finito in [0,1] se presente. ``would_be_reliable`` vale solo
    per shadow confirmed/auto_high applicato o suggested con banda
    auto_high, sempre con candidato attivo confermato; conflict/rejected/
    unknown/suggested ordinario non sono mai would-be. Qualsiasi campo
    incoerente rende la riga non verificata e non espone ``product_uuid``.
    """
    raw = contract if isinstance(contract, dict) else {}
    product_uuid = canonical_uuid(raw.get("product_uuid"))
    candidate_uuid = canonical_uuid(raw.get("candidate_product_uuid"))
    expected_uuid = canonical_uuid(expected_product_uuid) if expected_product_uuid is not None else None
    match_status = raw.get("match_status") if isinstance(raw.get("match_status"), str) else ""
    match_band_value = raw.get("match_band") if isinstance(raw.get("match_band"), str) else ""
    identity_state = raw.get("identity_state") if isinstance(raw.get("identity_state"), str) else ""
    product_status = raw.get("product_status") if isinstance(raw.get("product_status"), str) else ""
    supplier_id = raw.get("supplier_id_local")
    supplier_id_valid = supplier_id is None or (type(supplier_id) is int and supplier_id > 0)
    canonical_name = raw.get("canonical_name") if isinstance(raw.get("canonical_name"), str) else None
    candidate_name = (
        raw.get("candidate_canonical_name")
        if isinstance(raw.get("candidate_canonical_name"), str)
        else None
    )
    score = raw.get("match_score")
    score_valid = score is None or (
        finite_float(score) is not None and 0 <= finite_float(score) <= 1  # type: ignore[operator]
    )
    mode = raw.get("mode") if raw.get("mode") in {"off", "shadow", "on"} else "unknown"
    reliable = bool(
        raw.get("contract_version") == CENTRAL_IDENTITY_CONTRACT_VERSION
        and mode == "on"
        and raw.get("reliable") is True
        and raw.get("would_be_reliable") in (None, True, False)
        and product_uuid is not None
        and (raw.get("candidate_product_uuid") is None or candidate_uuid == product_uuid)
        and match_status in RELIABLE_MATCH_STATUSES
        and match_band_value == match_status
        and identity_state == "confirmed"
        and product_status == "active"
        and bool(canonical_name and canonical_name.strip())
        and supplier_id_valid
        and score_valid
        and (expected_product_uuid is None or (expected_uuid is not None and product_uuid == expected_uuid))
    )
    if product_status == "archived" and match_status in RELIABLE_MATCH_STATUSES:
        state = "archived"
    elif match_status == "suggested" or match_band_value.startswith("suggested"):
        state = "suggested"
    elif match_band_value in RELIABLE_MATCH_STATUSES | {"conflict", "rejected", "legacy_unknown"}:
        state = match_band_value
    elif match_status in {"conflict", "rejected", "legacy_unknown"} and not match_band_value:
        state = match_status
    else:
        state = "unknown"
    would_be_shape = bool(
        (mode == "shadow" and match_status in RELIABLE_MATCH_STATUSES and match_band_value == match_status)
        or (mode in {"shadow", "on"} and match_status == "suggested" and match_band_value == "auto_high")
    )
    would_be = bool(
        not reliable
        and raw.get("contract_version") == CENTRAL_IDENTITY_CONTRACT_VERSION
        and raw.get("reliable") in (None, False)
        and raw.get("would_be_reliable") is True
        and would_be_shape
        and candidate_uuid is not None
        and (raw.get("product_uuid") is None or product_uuid == candidate_uuid)
        and product_status == "active"
        and identity_state == "confirmed"
        and bool(candidate_name and candidate_name.strip())
        and supplier_id_valid
        and score_valid
        and (expected_product_uuid is None or (expected_uuid is not None and candidate_uuid == expected_uuid))
    )
    # Candidato dichiarato (badge) solo per suggested/would-be coerenti:
    # conflict/rejected/unknown non espongono un riferimento economico.
    declared_candidate = candidate_uuid if (
        would_be
        or (
            state == "suggested"
            and candidate_uuid is not None
            and product_status in ("", "active")
            and (candidate_name is None or bool(candidate_name.strip()))
            and supplier_id_valid
            and score_valid
        )
    ) else None
    return {
        "mode": mode,
        "state": state,
        "band": match_band_value or "unknown",
        "match_status": match_status or "unmatched",
        "match_score": finite_float(score) if score_valid else None,
        "reliable": reliable,
        "would_be_reliable": would_be,
        "would_include_in_on": reliable,
        "applied": reliable,
        "exclusion_reason": None if reliable else (
            "identity_archived" if state == "archived" else "central_identity_unverified"
        ),
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": declared_candidate,
        "canonical_name": canonical_name.strip() if reliable and canonical_name else None,
        "candidate_canonical_name": (
            candidate_name.strip() if declared_candidate and candidate_name else None
        ),
        "identity_state": identity_state or None,
        "product_status": product_status or None,
        "supplier_id": supplier_id if supplier_id_valid and type(supplier_id) is int else None,
        "supplier_code": raw.get("supplier_code") if isinstance(raw.get("supplier_code"), str) else None,
        "supplier_code_normalized": (
            raw.get("supplier_code_normalized")
            if isinstance(raw.get("supplier_code_normalized"), str)
            else None
        ),
        "source": "central_contract",
    }

def _chunks(values: list[int], size: int = _IDENTITY_BATCH_SIZE):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _resolve_products_batch(db: Session, products: dict[int, Product]) -> dict[int, Product | None]:
    """Risolve catene merged in batch, senza una query per prodotto."""
    known = dict(products)
    while True:
        missing = sorted({
            int(product.merged_into_id)
            for product in known.values()
            if product.status == "merged" and product.merged_into_id and int(product.merged_into_id) not in known
        })
        if not missing:
            break
        fetched = []
        for chunk in _chunks(missing):
            fetched.extend(db.scalars(select(Product).where(Product.id.in_(chunk))).all())
        if not fetched:
            break
        for product in fetched:
            known[product.id] = product
        if len(fetched) < len(missing):
            break
    resolved: dict[int, Product | None] = {}
    for product_id, product in products.items():
        seen: set[int] = set()
        current: Product | None = product
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen or int(current.merged_into_id) == current.id:
                current = None
                break
            seen.add(current.id)
            current = known.get(int(current.merged_into_id))
        resolved[product_id] = current
    return resolved


def load_row_identities(
    db: Session, row_ids: Iterable[int]
) -> dict[int, tuple[InvoiceRowMatch | None, Product | None]]:
    ids = list(dict.fromkeys(int(row_id) for row_id in row_ids if row_id is not None))
    if not ids:
        return {}
    matches: dict[int, Any] = {}
    for chunk in _chunks(ids):
        for row_id, product_id, status, method, score, evidence_json in db.execute(
            select(
                InvoiceRowMatch.invoice_row_id,
                InvoiceRowMatch.product_id,
                InvoiceRowMatch.status,
                InvoiceRowMatch.method,
                InvoiceRowMatch.score,
                InvoiceRowMatch.evidence_json,
            ).where(InvoiceRowMatch.invoice_row_id.in_(chunk))
        ).all():
            matches[int(row_id)] = SimpleNamespace(
                invoice_row_id=int(row_id), product_id=product_id, status=status,
                method=method, score=score, evidence_json=evidence_json,
            )
    product_ids = sorted({int(match.product_id) for match in matches.values() if match.product_id})
    products: dict[int, Product] = {}
    for chunk in _chunks(product_ids):
        for product in db.scalars(select(Product).where(Product.id.in_(chunk))).all():
            products[product.id] = product
    resolved = _resolve_products_batch(db, products)
    return {
        row_id: (
            matches.get(row_id),
            resolved.get(int(matches[row_id].product_id)) if row_id in matches and matches[row_id].product_id else None,
        )
        for row_id in ids
    }

def reliability_summary(entries: Iterable[dict[str, Any]], *, mode: str) -> dict[str, Any]:
    """Riepilogo righe/spesa incluse ed escluse.

    Ogni entry deve avere ``spend_eur`` e ``identity`` (payload di
    :func:`row_identity_payload`) oppure ``match``. In ``shadow`` gli esclusi
    sono dichiarati come *previsti* e ``applied`` resta falso.
    """
    buckets: dict[str, dict[str, Any]] = {}
    included_rows = 0
    included_spend = Decimal("0")
    total_rows = 0
    total_spend = Decimal("0")
    confirmed_rows = auto_rows = 0
    confirmed_spend = auto_spend = Decimal("0")

    def bucket(reason: str) -> dict[str, Any]:
        return buckets.setdefault(reason, {"reason": reason, "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})

    for entry in entries:
        spend = finite_decimal(entry.get("spend_eur"))
        # Entry aggregata SQL: spend_eur è già il totale del gruppo.
        try:
            rows_count = int(entry.get("rows_count") or 1)
        except (TypeError, ValueError):
            rows_count = 1
        rows_count = max(0, rows_count)
        if rows_count == 0:
            continue
        total_rows += rows_count
        total_spend += abs(spend)
        identity = entry.get("identity") if isinstance(entry.get("identity"), dict) else {}
        match = entry.get("match")
        if match is not None:
            reliability = match_reliability(match)
            product = entry.get("product")
            # suggested con banda auto_high è solo una proposta shadow: non è
            # incluso finché lo status applicato non diventa auto_high.
            # Anche in shadow la preview segue lo status applicato:
            # suggested/auto_high resta escluso finché non viene applicato.
            proposed = bool(
                is_reliable_match(match)
                and product is not None
                and getattr(product, "status", None) == "active"
                and canonical_uuid(getattr(product, "uuid", None)) is not None
            )
            if reliability in RELIABLE_MATCH_STATUSES and not proposed:
                reliability = "archived" if product is not None and getattr(product, "status", None) == "archived" else "unknown"
            reason = "identity_archived" if reliability == "archived" else exclusion_reason(match)
            if match.status == "suggested" and match_band(match) == "auto_high":
                reason = "identity_suggested"
        else:
            reliability = str(identity.get("state") or "unknown")
            match_status = identity.get("match_status")
            proposed = bool(
                identity.get("would_include_in_on") is True
                and reliability in RELIABLE_MATCH_STATUSES
                and canonical_uuid(identity.get("product_uuid") or identity.get("candidate_product_uuid")) is not None
                and identity.get("product_status", "active") == "active"
                and (match_status is None or match_status in RELIABLE_MATCH_STATUSES)
                and (
                    mode != "on"
                    or identity.get("reliable") is True
                    or match_status in RELIABLE_MATCH_STATUSES
                    or "reliable" not in identity
                )
            )
            reason = str(identity.get("exclusion_reason") or "identity_unknown")
        if mode == "off":
            # Legacy: tutto ciò che il vecchio flusso includeva resta incluso.
            included_rows += rows_count
            included_spend += abs(spend)
            continue
        if proposed:
            included_rows += rows_count
            included_spend += abs(spend)
            if reliability == "confirmed":
                confirmed_rows += rows_count
                confirmed_spend += abs(spend)
            elif reliability == "auto_high":
                auto_rows += rows_count
                auto_spend += abs(spend)
        else:
            item = bucket(reason)
            item["rows"] += rows_count
            item["spend_eur"] += spend
            item["absolute_spend_eur"] += abs(spend)

    excluded = [
        {
            "reason": item["reason"],
            "rows": item["rows"],
            "spend_eur": _money(item["spend_eur"]),
            "absolute_spend_eur": _money(item["absolute_spend_eur"]),
        }
        for item in sorted(buckets.values(), key=lambda x: (-x["rows"], x["reason"]))
    ]
    excluded_rows = sum(item["rows"] for item in excluded)
    excluded_spend = sum((Decimal(str(item["absolute_spend_eur"])) for item in excluded), Decimal("0"))

    def pct(part: int | Decimal, total: int | Decimal) -> float:
        return round(float(part) * 100 / float(total), 2) if total else 0.0

    return {
        **identity_mode_semantics(mode),
        "applied": mode == "on",
        "total_rows": total_rows,
        "total_absolute_spend_eur": _money(total_spend),
        "included_rows": included_rows,
        "included_absolute_spend_eur": _money(included_spend),
        "confirmed_rows": confirmed_rows,
        "confirmed_absolute_spend_eur": _money(confirmed_spend),
        "auto_high_rows": auto_rows,
        "auto_high_absolute_spend_eur": _money(auto_spend),
        "reliable_percent_rows": pct(included_rows, total_rows) if mode != "off" else None,
        "reliable_percent_spend": pct(included_spend, total_spend) if mode != "off" else None,
        "confirmed_percent_rows": pct(confirmed_rows, total_rows) if mode != "off" else None,
        "auto_high_percent_rows": pct(auto_rows, total_rows) if mode != "off" else None,
        "excluded_rows": excluded_rows if mode != "off" else 0,
        "excluded_absolute_spend_eur": _money(excluded_spend) if mode != "off" else 0.0,
        "excluded": excluded if mode != "off" else [],
        "excluded_are_preview": mode == "shadow",
    }


def _alias_validity_state(alias: ProductAlias, on_date: date | None = None) -> str:
    if alias.status in {"rejected", "superseded"}:
        return str(alias.status)
    if alias.status not in {"confirmed", "suggested"}:
        return "invalid_status"
    day = on_date or date.today()
    future = alias.valid_from is not None and alias.valid_from > day
    expired = alias.valid_to is not None and alias.valid_to < day
    if future and expired:
        return "future_and_expired"
    if future:
        return "future"
    if expired:
        return "expired"
    return "valid"


def _alias_valid(alias: ProductAlias, on_date: date | None = None) -> bool:
    return _alias_validity_state(alias, on_date) == "valid"


def _alias_payload(alias: ProductAlias, supplier_names: dict[int, str]) -> dict[str, Any]:
    return {
        "alias_id": alias.id,
        "alias_uuid": alias.uuid,
        "description": alias.descrizione,
        "normalized": alias.normalized,
        "scope": alias.scope,
        "supplier_id": alias.supplier_id,
        "supplier_name": supplier_names.get(alias.supplier_id) if alias.supplier_id else None,
        "supplier_code": alias.supplier_code,
        "supplier_code_normalized": alias.supplier_code_normalized,
        "status": alias.status,
        "method": alias.method,
        "score": _score(alias.score),
        "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
        "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
        "valid": _alias_valid(alias),
        "validity_state": _alias_validity_state(alias),
    }


def product_identity_payloads(
    db: Session,
    product_ids: Iterable[int],
    *,
    mode: str | None = None,
    include_aliases: bool = False,
) -> dict[int, dict[str, Any]]:
    """Aggregati identità per prodotto, in poche query (niente N+1)."""
    mode = mode or get_product_identity_mode(db)
    ids = sorted({int(pid) for pid in product_ids if pid is not None})
    if not ids:
        return {}
    if mode == "off":
        return {pid: {"mode": "off", "state": "legacy", "applied": False} for pid in ids}

    products = {
        product.id: product
        for product in db.scalars(select(Product).where(Product.id.in_(ids))).all()
    }
    # I prodotti fusi puntano al successore: gli aggregati economici sono
    # quelli del prodotto attivo, ma l'id richiesto resta la chiave.
    active_by_requested: dict[int, Product | None] = {}
    for pid in ids:
        product = products.get(pid)
        active_by_requested[pid] = resolve_active_product(db, product) if product else None
    active_ids = sorted({p.id for p in active_by_requested.values() if p is not None})
    if not active_ids:
        return {
            pid: {"mode": mode, "state": "unknown", "applied": mode == "on", "product_id": pid}
            for pid in ids
        }

    aliases = db.scalars(
        select(ProductAlias).where(ProductAlias.product_id.in_(active_ids)).order_by(ProductAlias.id)
    ).all()
    supplier_ids = {alias.supplier_id for alias in aliases if alias.supplier_id}
    supplier_names = {
        supplier.id: supplier.ragione_sociale
        for supplier in db.scalars(select(Supplier).where(Supplier.id.in_(supplier_ids or {0}))).all()
    }
    aliases_by_product: dict[int, list[ProductAlias]] = defaultdict(list)
    for alias in aliases:
        aliases_by_product[alias.product_id].append(alias)

    # Includi predecessori fusi e righe legacy con product_id ma senza match:
    # le prime risolvono al successore, le seconde sono ignote, non affidabili.
    # Grafo merged in una query su colonne leggere, niente resolve N+1.
    merged_edges = {
        int(pid): int(target)
        for pid, target in db.execute(
            select(Product.id, Product.merged_into_id).where(
                Product.status == "merged", Product.merged_into_id.is_not(None)
            )
        ).all()
        if target
    }
    def _active_id(pid: int) -> int | None:
        seen: set[int] = set()
        current = pid
        while current in merged_edges and current not in seen:
            seen.add(current)
            current = merged_edges[current]
        return current if current in active_ids else None
    predecessor_to_active = {
        pid: active_id
        for pid in merged_edges
        if (active_id := _active_id(pid)) is not None
    }
    related_ids = sorted(set(active_ids) | set(predecessor_to_active))
    # Aggregato SQL per prodotto/status/banda/segno: niente materializzazione
    # di tutte le righe di un prodotto con token comune.
    band_expr = func.json_extract(InvoiceRowMatch.evidence_json, "$.band")
    sign_expr = case((InvoiceRow.totale_riga >= 0, 1), else_=-1)
    match_rows = db.execute(
        select(
            InvoiceRow.product_id,
            InvoiceRowMatch.product_id,
            InvoiceRowMatch.status,
            band_expr,
            sign_expr,
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0),
        )
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .where(
            or_(InvoiceRow.product_id.in_(related_ids), InvoiceRowMatch.product_id.in_(related_ids)),
            or_(InvoiceRowPolicy.analysis_status.is_(None), InvoiceRowPolicy.analysis_status == "product"),
        )
        .group_by(
            InvoiceRow.product_id,
            InvoiceRowMatch.product_id,
            InvoiceRowMatch.status,
            band_expr,
            sign_expr,
        )
    ).all()
    entries_by_product: dict[int, list[dict[str, Any]]] = defaultdict(list)
    active_products = {p.id: p for p in active_by_requested.values() if p is not None}
    for row_product_id, match_product_id, match_status, band, _sign, rows_count, spend in match_rows:
        raw_product_id = match_product_id or row_product_id
        active_id = predecessor_to_active.get(raw_product_id, raw_product_id)
        if active_id in active_ids:
            match = InvoiceRowMatch(
                invoice_row_id=0, product_id=match_product_id,
                status=match_status or "unmatched",
                evidence_json=json.dumps({"band": band}) if band else "{}",
            ) if match_status else None
            entries_by_product[active_id].append({
                "spend_eur": spend,
                "rows_count": int(rows_count or 0),
                "match": match,
                "product": active_products.get(active_id),
            })

    relationships = db.execute(
        select(ProductRelationship.source_product_id, ProductRelationship.target_product_id, ProductRelationship.relation_type).where(
            or_(
                ProductRelationship.source_product_id.in_(active_ids),
                ProductRelationship.target_product_id.in_(active_ids),
            ),
            ProductRelationship.status == "confirmed",
        )
    ).all()
    relation_counts: dict[int, Counter] = defaultdict(Counter)
    not_same_by_product: dict[int, set[int]] = defaultdict(set)
    for source_id, target_id, relation_type in relationships:
        for pid in {source_id, target_id} & set(active_ids):
            relation_counts[pid][relation_type] += 1
            if relation_type == "not_same":
                not_same_by_product[pid].add(target_id if pid == source_id else source_id)

    review_counts: Counter = Counter()
    review_spend: dict[int, Decimal] = defaultdict(Decimal)
    for candidate_id, related_id, impact in db.execute(
        select(ProductReviewItem.candidate_product_id, ProductReviewItem.related_product_id, ProductReviewItem.impact_spend_eur).where(
            or_(
                ProductReviewItem.candidate_product_id.in_(active_ids),
                ProductReviewItem.related_product_id.in_(active_ids),
            ),
            ProductReviewItem.status.in_(("open", "snoozed")),
        )
    ).all():
        for pid in {candidate_id, related_id} & set(active_ids):
            review_counts[pid] += 1
            review_spend[pid] += Decimal(str(impact or 0))

    configs = {
        config.product_id: config
        for config in db.scalars(select(ProductConfig).where(ProductConfig.product_id.in_(active_ids))).all()
    }
    tracking = {
        item.product_id: item
        for item in db.scalars(select(ProductTracking).where(ProductTracking.product_id.in_(active_ids))).all()
    }

    out: dict[int, dict[str, Any]] = {}
    for requested_id in ids:
        product = active_by_requested.get(requested_id)
        if product is None:
            out[requested_id] = {
                "mode": mode,
                "state": "unknown",
                "applied": mode == "on",
                "product_id": requested_id,
                "product_uuid": None,
            }
            continue
        product_aliases = aliases_by_product.get(product.id, [])
        alias_counts = Counter(alias.status for alias in product_aliases)
        alias_scope_counts = Counter(alias.scope for alias in product_aliases)
        valid_aliases = [alias for alias in product_aliases if _alias_valid(alias)]
        expired_alias_count = sum(1 for alias in product_aliases if alias.valid_to and alias.valid_to < date.today())
        future_alias_count = sum(1 for alias in product_aliases if alias.valid_from and alias.valid_from > date.today())
        codes = [
            {
                "supplier_id": alias.supplier_id,
                "supplier_name": supplier_names.get(alias.supplier_id) if alias.supplier_id else None,
                "code": alias.supplier_code,
                "code_normalized": alias.supplier_code_normalized,
                "status": alias.status,
                "valid": _alias_valid(alias),
                "validity_state": _alias_validity_state(alias),
                "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
                "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
            }
            for alias in product_aliases
            if alias.supplier_code_normalized
        ]
        config = configs.get(product.id)
        tracked = tracking.get(product.id)
        payload = {
            **identity_mode_semantics(mode),
            "applied": mode == "on",
            "state": product.identity_state,
            **(_product_payload(product) or {}),
            "requested_product_id": requested_id,
            "resolved_from_merged": requested_id != product.id,
            "alias_count": len(product_aliases),
            "confirmed_alias_count": int(alias_counts.get("confirmed", 0)),
            "suggested_alias_count": int(alias_counts.get("suggested", 0)),
            "rejected_alias_count": int(alias_counts.get("rejected", 0)),
            "valid_alias_count": len(valid_aliases),
            "expired_alias_count": expired_alias_count,
            "future_alias_count": future_alias_count,
            "valid_confirmed_alias_count": sum(1 for alias in valid_aliases if alias.status == "confirmed"),
            "valid_suggested_alias_count": sum(1 for alias in valid_aliases if alias.status == "suggested"),
            "alias_by_status": dict(alias_counts),
            "alias_by_scope": dict(alias_scope_counts),
            "alias_by_validity_state": dict(Counter(_alias_validity_state(alias) for alias in product_aliases)),
            "invalid_alias_count": len(product_aliases) - len(valid_aliases),
            "supplier_codes": codes,
            "relationships": dict(relation_counts.get(product.id, {})),
            "variant_count": int(relation_counts.get(product.id, {}).get("variant_of", 0)),
            "not_same_count": int(relation_counts.get(product.id, {}).get("not_same", 0)),
            "not_same_product_ids": sorted(not_same_by_product.get(product.id, set())),
            "open_review_cases": int(review_counts.get(product.id, 0)),
            "open_review_spend_eur": _money(review_spend.get(product.id, Decimal("0"))),
            "reliability": reliability_summary(entries_by_product.get(product.id, []), mode=mode),
            "config": config_payload(config, product) if config else None,
            "tracking": tracking_payload(tracked, product) if tracked else None,
        }
        if include_aliases:
            payload["aliases"] = [_alias_payload(alias, supplier_names) for alias in product_aliases]
        out[requested_id] = payload
    return out


def not_same_pairs(db: Session, product_ids: Iterable[int]) -> set[tuple[int, int]]:
    ids = sorted({int(pid) for pid in product_ids if pid is not None})
    if len(ids) < 2:
        return set()
    pairs: set[tuple[int, int]] = set()
    for relation in db.scalars(
        select(ProductRelationship).where(
            ProductRelationship.relation_type == "not_same",
            ProductRelationship.status == "confirmed",
            ProductRelationship.source_product_id.in_(ids),
            ProductRelationship.target_product_id.in_(ids),
        )
    ).all():
        pairs.add(tuple(sorted((relation.source_product_id, relation.target_product_id))))
    # Un alias rifiutato verso un prodotto è memoria negativa per quel nome,
    # non una relazione tra due canonici: non viene trasformato in not_same.
    return pairs


def _query_tokens(query: str) -> list[str]:
    return [token for token in normalize_text(query).split() if token]


def identity_search_candidates(
    db: Session,
    query: str,
    *,
    supplier_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Candidati da nome canonico, alias e codice fornitore.

    Il codice è sempre ambito fornitore: senza ``supplier_id`` lo stesso
    codice di fornitori diversi produce candidati distinti, mai un unico
    prodotto fuso. Gli alias rifiutati/superseded non fanno trovare nulla.
    """
    mode = get_product_identity_mode(db)
    if mode == "off" or not str(query or "").strip():
        return []
    normalized_query = normalize_text(query)
    code_query = normalize_supplier_code(query)
    tokens = _query_tokens(query)
    candidates: dict[tuple[int, int | None, str, int | None], dict[str, Any]] = {}

    def add(product: Product, *, rank: int, reason: str, alias: ProductAlias | None = None, supplier: int | None = None):
        active = resolve_active_product(db, product)
        if active is None or active.status != "active":
            return
        # In shadow i provvisori legacy/coda restano nascosti come in PR 3.
        if mode != "on" and active.source in {"legacy_group", "review_queue"}:
            return
        key = (active.id, supplier, reason, alias.id if alias else None)
        current = candidates.get(key)
        item = {
            "product": active,
            "product_id": active.id,
            "product_uuid": active.uuid,
            "canonical_name": active.nome_canonico,
            "rank": rank,
            "reason": reason,
            "alias": alias,
            "supplier_id": supplier,
            "supplier_code": alias.supplier_code if alias else None,
            "supplier_code_normalized": alias.supplier_code_normalized if alias else None,
            "alias_id": alias.id if alias else None,
            "alias_scope": alias.scope if alias else None,
            "alias_status": alias.status if alias else None,
        }
        if current is None or rank < current["rank"]:
            candidates[key] = item

    # Pre-filtro SQL sul primo token/codice: niente scansione Python di tutto
    # il catalogo a ogni ricerca/report.
    first_token = tokens[0] if tokens else normalized_query
    product_stmt = select(Product).where(Product.status.in_(("active", "merged")))
    if first_token:
        pattern = f"%{first_token}%"
        product_stmt = product_stmt.where(or_(
            Product.nome_normalizzato.ilike(pattern),
            Product.nome_canonico.ilike(pattern),
            Product.marca.ilike(pattern),
        ))
    # Tetto SQL reale anche per token comuni (acqua/olio/carta): gli esatti
    # sono ordinati prima, poi nome stabile; niente materializzazione totale.
    scan_limit = max(200, min(1000, int(limit or 50) * 20))
    product_stmt = product_stmt.order_by(
        case((Product.nome_normalizzato == normalized_query, 0), else_=1),
        Product.nome_normalizzato,
        Product.id,
    ).limit(scan_limit)
    products = db.scalars(product_stmt).all()
    for product in products:
        names = {
            normalize_text(product.nome_canonico or ""),
            product.nome_normalizzato or "",
            normalize_text(product.marca or ""),
        }
        if normalized_query and normalized_query in names:
            add(product, rank=0, reason="canonical_name_exact")
        elif tokens and any(all(token in name.split() for token in tokens) for name in names if name):
            add(product, rank=3, reason="canonical_name_tokens")
        elif normalized_query and any(normalized_query in name for name in names if name):
            add(product, rank=5, reason="canonical_name_partial")

    alias_stmt = select(ProductAlias).where(
        ProductAlias.status.in_(("confirmed", "suggested")),
    )
    alias_clauses = []
    if first_token:
        alias_clauses.append(ProductAlias.normalized.ilike(f"%{first_token}%"))
    if code_query:
        alias_clauses.append(ProductAlias.supplier_code_normalized == code_query)
    if alias_clauses:
        alias_stmt = alias_stmt.where(or_(*alias_clauses))
    alias_stmt = alias_stmt.order_by(
        case(
            (ProductAlias.supplier_code_normalized == code_query, 0) if code_query else (ProductAlias.normalized == normalized_query, 0),
            (ProductAlias.normalized == normalized_query, 1),
            else_=2,
        ),
        ProductAlias.normalized,
        ProductAlias.id,
    ).limit(scan_limit)
    aliases = db.scalars(alias_stmt).all()
    product_by_id = {product.id: product for product in products}
    missing_product_ids = {alias.product_id for alias in aliases} - set(product_by_id)
    if missing_product_ids:
        for product in db.scalars(
            select(Product).where(Product.id.in_(missing_product_ids), Product.status.in_(("active", "merged")))
        ).all():
            product_by_id[product.id] = product
    for alias in aliases:
        if not _alias_valid(alias):
            continue
        product = product_by_id.get(alias.product_id)
        if product is None:
            continue
        confirmed = alias.status == "confirmed"
        if code_query and alias.supplier_code_normalized == code_query:
            if supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=0 if confirmed else 2,
                reason="supplier_code_exact" if confirmed else "supplier_code_suggested",
                alias=alias,
                supplier=alias.supplier_id,
            )
            continue
        if normalized_query and alias.normalized == normalized_query:
            if alias.scope == "supplier" and supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=1 if confirmed else 4,
                reason="alias_exact" if confirmed else "alias_suggested",
                alias=alias,
                supplier=alias.supplier_id if alias.scope == "supplier" else None,
            )
        elif tokens and alias.normalized and all(token in alias.normalized.split() for token in tokens):
            if alias.scope == "supplier" and supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=4 if confirmed else 6,
                reason="alias_tokens" if confirmed else "alias_tokens_suggested",
                alias=alias,
                supplier=alias.supplier_id if alias.scope == "supplier" else None,
            )

    ordered = sorted(
        candidates.values(),
        key=lambda item: (item["rank"], normalize_text(item["canonical_name"]), item["supplier_id"] or 0),
    )
    return ordered[: max(1, limit)]


def resolve_identity_products_for_query(
    db: Session, query: str, *, supplier_id: int | None = None
) -> list[dict[str, Any]]:
    """Prodotti risolti in modo forte per il report identity-first.

    Solo nome/alias/codice esatti confermati (o nome canonico esatto) possono
    restringere il report in ``on``. Un suggerimento testuale non basta.
    """
    strong_reasons = {"canonical_name_exact", "alias_exact", "supplier_code_exact"}
    return [
        candidate
        for candidate in identity_search_candidates(db, query, supplier_id=supplier_id, limit=100)
        if candidate["reason"] in strong_reasons
    ]


def config_payload(config: ProductConfig, product: Product | None) -> dict[str, Any]:
    return {
        "product_id": config.product_id,
        "product_uuid": product.uuid if product else None,
        "stable_key": f"product:{product.uuid}" if product and product.uuid else None,
        "source_name": config.source_name_legacy or (product.nome_canonico if product else None),
        "configured_name": config.display_name,
        "manufacturer": config.manufacturer,
        "category": config.category,
        "subcategory": config.subcategory,
        "pieces_per_pack": float(config.pieces_per_pack) if config.pieces_per_pack is not None else None,
        "normalization_unit": config.normalization_unit,
        "version": config.version,
    }


def tracking_payload(tracking: ProductTracking, product: Product | None) -> dict[str, Any]:
    return {
        "product_id": tracking.product_id,
        "product_uuid": product.uuid if product else None,
        "stable_key": f"product:{product.uuid}" if product and product.uuid else None,
        "source_name": tracking.source_name_legacy or (product.nome_canonico if product else None),
        "enabled": bool(tracking.enabled),
        "version": tracking.version,
    }


def resolve_product_reference(
    db: Session,
    *,
    product_id: Any = None,
    product_uuid: Any = None,
    source_name: str | None = None,
) -> Product | None:
    """Risoluzione stabile prima, nome legacy solo come fallback univoco.

    Riferimenti espliciti incoerenti o di tipo sbagliato sono respinti:
    UUID bogus non ricade su ID/nome, UUID A + ID B non sceglie A, bool/float
    non diventano ID 1.
    """
    product: Product | None = None
    by_uuid: Product | None = None
    by_id: Product | None = None
    if product_uuid not in (None, ""):
        if not isinstance(product_uuid, str) or not product_uuid.strip():
            return None
        by_uuid = db.scalar(select(Product).where(Product.uuid == product_uuid.strip()))
        if by_uuid is None:
            return None
    if product_id not in (None, ""):
        if isinstance(product_id, bool) or not isinstance(product_id, int):
            # Le query HTTP arrivano già int; JSON float/stringhe non sono ID.
            if not (isinstance(product_id, str) and product_id.strip().isdigit()):
                return None
            product_id = int(product_id.strip())
        by_id = db.get(Product, int(product_id))
        if by_id is None:
            return None
    if by_uuid is not None and by_id is not None:
        active_uuid = resolve_active_product(db, by_uuid)
        active_id = resolve_active_product(db, by_id)
        if active_uuid is None or active_id is None or active_uuid.id != active_id.id:
            return None
    product = by_uuid or by_id
    if product is not None and source_name:
        normalized_source = normalize_text(str(source_name))
        active = resolve_active_product(db, product)
        coherent_names = {
            normalize_text(product.nome_canonico or ""),
            product.nome_normalizzato or "",
        }
        if active is not None:
            coherent_names.add(normalize_text(active.nome_canonico or ""))
            coherent_names.add(active.nome_normalizzato or "")
            for legacy_source in db.scalars(
                select(ProductConfig.source_name_legacy).where(ProductConfig.product_id == active.id)
            ).all():
                if legacy_source:
                    coherent_names.add(normalize_text(legacy_source))
            for legacy_source in db.scalars(
                select(ProductTracking.source_name_legacy).where(ProductTracking.product_id == active.id)
            ).all():
                if legacy_source:
                    coherent_names.add(normalize_text(legacy_source))
            for alias in db.scalars(
                select(ProductAlias).where(
                    ProductAlias.product_id == active.id,
                    ProductAlias.normalized == normalized_source,
                    ProductAlias.status == "confirmed",
                )
            ).all():
                if _alias_valid(alias):
                    coherent_names.add(alias.normalized)
        if normalized_source not in coherent_names:
            return None
    if product is None and source_name:
        normalized = normalize_text(source_name)
        candidates: dict[int, Product] = {}
        exact_products = db.scalars(
            select(Product).where(
                Product.status.in_(("active", "merged", "archived")),
                or_(
                    Product.nome_normalizzato == normalized,
                    func.lower(Product.nome_canonico) == source_name.strip().lower(),
                ),
            )
        ).all()
        distinct_exact: set[tuple[str, int]] = set()
        for candidate in exact_products:
            names = {candidate.nome_normalizzato or "", normalize_text(candidate.nome_canonico or "")}
            if normalized not in names:
                continue
            active = resolve_active_product(db, candidate)
            if candidate.status == "archived" or (active is not None and active.status == "archived"):
                distinct_exact.add(("archived", candidate.id))
            elif active is not None and active.status == "active":
                candidates[active.id] = active
                distinct_exact.add(("active", active.id))
        if len(distinct_exact) > 1:
            # Omonimo attivo+archiviato (o più attivi): il solo nome è
            # ambiguo, mai scrivere/leggere sull'attivo per conto
            # dell'archiviato. Serve riferimento UUID/id univoco.
            return None
        if len(candidates) != 1:
            # Alias globale confermato univoco come secondo fallback.
            alias_products: dict[int, Product] = {}
            for alias in db.scalars(
                select(ProductAlias).where(
                    ProductAlias.normalized == normalized,
                    ProductAlias.scope == "global",
                    ProductAlias.status == "confirmed",
                )
            ).all():
                if not _alias_valid(alias):
                    continue
                candidate = db.get(Product, alias.product_id)
                active = resolve_active_product(db, candidate) if candidate else None
                if active is not None and active.status == "active":
                    alias_products[active.id] = active
            candidates = alias_products
        if len(candidates) == 1:
            product = next(iter(candidates.values()))
    if product is None:
        return None
    active = resolve_active_product(db, product)
    return active if active is not None and active.status == "active" else None


class _ConfigDict(dict):
    """Dict config con indice normalizzato precalcolato (niente scan per riga).

    ``normalized_index`` vale ``None`` quando esistono solo varianti
    normalizzate ambigue: in quel caso il fallback prudente è nessuna
    config. Una chiave legacy esatta, invece, vince sempre sulle varianti.
    """

    normalized_index: dict[str, dict[str, Any] | None]
    stable_included: bool = False


def _legacy_json_setting(db: Session, key: str) -> dict[str, Any]:
    setting = db.get(AppSetting, key)
    try:
        value = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _active_product_map(db: Session) -> tuple[dict[int, Any], Counter]:
    # Solo colonne leggere: il catalogo può essere grande e qui servono
    # id/uuid/nome/stato per risolvere predecessori e chiavi stabili.
    rows = db.execute(
        select(Product.id, Product.uuid, Product.nome_canonico, Product.status, Product.merged_into_id)
        .where(Product.status.in_(("active", "merged")))
    ).all()
    by_id = {
        int(pid): SimpleNamespace(
            id=int(pid), uuid=uuid_value, nome_canonico=name, status=status,
            merged_into_id=merged_into_id,
        )
        for pid, uuid_value, name, status, merged_into_id in rows
    }
    active_by_id: dict[int, Any] = {}
    for product in by_id.values():
        seen: set[int] = set()
        current = product
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen:
                current = None
                break
            seen.add(current.id)
            current = by_id.get(int(current.merged_into_id))
        if current is not None and current.status == "active":
            active_by_id[product.id] = current
    canonical_counts = Counter(
        normalize_text(product.nome_canonico or "")
        for product in by_id.values() if product.status == "active"
    )
    return active_by_id, canonical_counts


def _normalized_key_index(out: dict[str, Any]) -> dict[str, set[str]]:
    index: dict[str, set[str]] = defaultdict(set)
    for key in out:
        if not str(key).startswith("product:"):
            index[normalize_text(str(key))].add(str(key))
    return index


def _pop_normalized_keys(out: dict[str, Any], index: dict[str, set[str]], normalized: str) -> None:
    for key in index.pop(normalized, set()):
        out.pop(key, None)


def stable_product_configs(db: Session, *, include_stable: bool = True) -> dict[str, dict[str, Any]]:
    """Config JSON legacy + chiavi stabili ``product:<uuid>`` dalla tabella.

    Con ``include_stable=False`` (off/shadow nei calcoli economici) resta solo
    il JSON legacy. Il successore ha priorità sul predecessore; nomi duplicati
    non espongono chiave-nome ambigua e vecchie chiavi dopo rinomina sono rimosse.
    """
    configs = _legacy_json_setting(db, "product_configs")
    out = _ConfigDict({str(key): value for key, value in configs.items() if isinstance(value, dict)})
    out.stable_included = bool(include_stable)
    if include_stable:
        active_by_id, canonical_counts = _active_product_map(db)
        rows = []
        for config in db.scalars(select(ProductConfig)).all():
            product = active_by_id.get(config.product_id)
            if product is None or canonical_uuid(product.uuid) is None:
                continue
            rows.append((config.product_id != product.id, config, product))
        key_index = _normalized_key_index(out)
        for _is_predecessor, config, product in sorted(rows, key=lambda item: not item[0]):
            payload = config_payload(config, product)
            payload["product_id"] = product.id
            out[payload["stable_key"]] = payload
            canonical_normalized = normalize_text(product.nome_canonico or "")
            source = config.source_name_legacy
            if source and normalize_text(source) != canonical_normalized:
                _pop_normalized_keys(out, key_index, normalize_text(source))
            if canonical_counts.get(canonical_normalized, 0) == 1:
                out[product.nome_canonico] = payload
                key_index[canonical_normalized] = {product.nome_canonico}
            else:
                _pop_normalized_keys(out, key_index, canonical_normalized)
    out.normalized_index = {}
    for key, value in out.items():
        if key.startswith("product:") or not isinstance(value, dict):
            continue
        normalized = normalize_text(key)
        if normalized in out.normalized_index and out.normalized_index[normalized] is not value:
            # Solo varianti ambigue: nessuna config normalizzata. La chiave
            # esatta resta in ``out`` e viene cercata prima dell'indice.
            out.normalized_index[normalized] = None
        elif normalized not in out.normalized_index:
            out.normalized_index[normalized] = value
    return out


def stable_product_tracking(db: Session, *, include_stable: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = dict(_legacy_json_setting(db, "product_tracking"))
    if not include_stable:
        return out
    active_by_id, canonical_counts = _active_product_map(db)
    rows = []
    for item in db.scalars(select(ProductTracking)).all():
        product = active_by_id.get(item.product_id)
        if product is None or canonical_uuid(product.uuid) is None:
            continue
        rows.append((item.product_id != product.id, item, product))
    key_index = _normalized_key_index(out)
    for _is_predecessor, item, product in sorted(rows, key=lambda item: not item[0]):
        payload = tracking_payload(item, product)
        payload["product_id"] = product.id
        out[payload["stable_key"]] = payload
        canonical_normalized = normalize_text(product.nome_canonico or "")
        source = item.source_name_legacy
        if source and normalize_text(source) != canonical_normalized:
            _pop_normalized_keys(out, key_index, normalize_text(source))
        if canonical_counts.get(canonical_normalized, 0) == 1:
            if item.enabled:
                out[product.nome_canonico] = True
                key_index[canonical_normalized] = {product.nome_canonico}
            else:
                _pop_normalized_keys(out, key_index, canonical_normalized)
        else:
            _pop_normalized_keys(out, key_index, canonical_normalized)
    return out


def config_for_product_or_row(
    db: Session | None,
    configs: dict[str, Any],
    *,
    product: Product | None,
    description: str | None = None,
    allow_stable: bool = True,
) -> dict[str, Any] | None:
    """Config stabile per prodotto, poi fallback JSON legacy per nome.

    Se il prodotto è noto non si ricade sulla config di un altro prodotto;
    in off/shadow (``allow_stable=False``) vale solo il JSON legacy. Nel
    legacy la chiave esatta vince sulle varianti normalizzate; se esistono
    solo varianti ambigue, prudentemente non viene scelta nessuna config.
    """
    if product is not None and allow_stable:
        active = resolve_active_product(db, product) if db is not None else product
        active = active or product
        stable_key = f"product:{active.uuid}" if canonical_uuid(active.uuid) else None
        if stable_key and isinstance(configs.get(stable_key), dict):
            return configs[stable_key]
        if getattr(configs, "stable_included", False):
            # Snapshot stabile già completo: niente query per riga.
            return None
        if db is not None:
            config = db.get(ProductConfig, active.id)
            if config is not None:
                return config_payload(config, active)
        return None
    names: list[str] = []
    if product is not None and product.nome_canonico:
        names.append(product.nome_canonico)
    if description:
        names.append(description)
    # 1) Chiave legacy esatta del nome canonico, come nel comportamento
    # pre-identità; poi descrizione esatta. Entrambe vincono sulle varianti
    # normalizzate ambigue.
    exact_names = names
    for name in dict.fromkeys(exact_names):
        value = configs.get(name)
        if isinstance(value, dict):
            return value
    # 2) Variante normalizzata solo se univoca.
    index = getattr(configs, "normalized_index", None)
    for name in names:
        normalized = normalize_text(name)
        if isinstance(index, dict):
            value = index.get(normalized)
            if isinstance(value, dict):
                return value
            continue
        candidates: list[dict[str, Any]] = []
        for source_name, config in configs.items():
            if str(source_name).startswith("product:"):
                continue
            if isinstance(config, dict) and normalize_text(str(source_name)) == normalized:
                if all(config is not existing for existing in candidates):
                    candidates.append(config)
        if len(candidates) == 1:
            return candidates[0]
    return None

def central_identity_contract(
    *,
    mode: str,
    row: InvoiceRow,
    match: InvoiceRowMatch | None,
    product: Product | None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    """Contratto payload centrale retrocompatibile.

    Il gateway attuale ignora i campi extra e continua a usare
    ``descrizione_originale``/nome come fallback. Nessuna migrazione Supabase
    viene applicata in PR 4: UUID/stato sono preparati per la PR centrale.
    """
    payload = row_identity_payload(mode=mode, row=row, match=match, product=product, supplier=supplier)
    applied = bool(
        mode == "on" and payload.get("reliable")
        and canonical_uuid(payload.get("product_uuid"))
        and payload.get("identity_state") == "confirmed"
        and str(payload.get("canonical_name") or "").strip()
    )
    candidate_uuid = (
        canonical_uuid(payload.get("product_uuid"))
        if not applied and payload.get("product_status") == "active"
        else None
    )
    return {
        "contract_version": CENTRAL_IDENTITY_CONTRACT_VERSION,
        "mode": mode,
        # Solo identità applicata e affidabile in `on` può diventare chiave
        # centrale; suggeriti/shadow restano candidati dichiarati a parte.
        "product_uuid": payload.get("product_uuid") if applied else None,
        "candidate_product_uuid": candidate_uuid,
        "canonical_name": payload.get("canonical_name") if applied else row.descrizione_originale,
        "candidate_canonical_name": payload.get("canonical_name") if candidate_uuid else None,
        "fallback_name": row.descrizione_originale,
        "identity_state": payload.get("identity_state"),
        "product_status": payload.get("product_status"),
        "match_status": payload.get("match_status"),
        "match_band": payload.get("band"),
        "match_method": payload.get("match_method"),
        "match_score": payload.get("match_score"),
        "reliable": bool(applied),
        # would-be coerente col validatore: solo shadow applicato o
        # suggested/auto_high verso prodotto attivo confermato.
        "would_be_reliable": bool(
            not applied
            and payload.get("would_be_reliable")
            and payload.get("identity_state") == "confirmed"
            and payload.get("product_status") == "active"
            and str(payload.get("canonical_name") or "").strip()
            and (
                (mode == "shadow" and payload.get("state") in RELIABLE_MATCH_STATUSES)
                or (payload.get("match_status") == "suggested" and payload.get("band") == "auto_high")
            )
        ),
        "supplier_id_local": supplier.id if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
    }


def identity_coverage_diagnostics(db: Session) -> dict[str, Any]:
    """Copertura identità per Fase 0 con aggregati SQL (niente ORM totale)."""
    mode = get_product_identity_mode(db)
    today = date.today()
    product_condition = or_(
        InvoiceRowPolicy.analysis_status.is_(None),
        InvoiceRowPolicy.analysis_status == "product",
    )
    band_expr = func.json_extract(InvoiceRowMatch.evidence_json, "$.band")
    grouped = db.execute(
        select(
            InvoiceRowMatch.status,
            band_expr,
            InvoiceRowMatch.product_id,
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0),
            func.coalesce(func.sum(func.abs(InvoiceRow.totale_riga)), 0),
            func.sum(case((InvoiceRow.codice_articolo_normalizzato.is_not(None), 1), else_=0)),
        )
        .select_from(InvoiceRow)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .where(product_condition)
        .group_by(InvoiceRowMatch.status, band_expr, InvoiceRowMatch.product_id)
    ).all()
    # Predecessore merged -> successore attivo, con sole colonne leggere.
    product_map = {
        int(pid): SimpleNamespace(id=int(pid), uuid=uuid_value, status=status, merged_into_id=merged_into_id)
        for pid, uuid_value, status, merged_into_id in db.execute(
            select(Product.id, Product.uuid, Product.status, Product.merged_into_id)
        ).all()
    }

    def resolved_product(product_id):
        seen = set()
        current = product_map.get(int(product_id)) if product_id else None
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen or int(current.merged_into_id) == current.id:
                return None
            seen.add(current.id)
            current = product_map.get(int(current.merged_into_id))
        return current

    entries: list[dict[str, Any]] = []
    by_state: dict[str, dict[str, Any]] = {}
    total_rows = 0
    rows_with_code = 0
    for status, band, match_product_id, count, spend, abs_spend, code_count in grouped:
        resolved = resolved_product(match_product_id)
        product_status = resolved.status if resolved else None
        product_uuid = resolved.uuid if resolved else None
        count = int(count or 0)
        total_rows += count
        rows_with_code += int(code_count or 0)
        status = str(status or "unmatched")
        band = str(band or status)
        if status == "confirmed":
            state = "confirmed"
        elif status == "auto_high":
            state = "auto_high"
        elif status == "suggested" or band.startswith("suggested") or band == "variant_candidate":
            state = "suggested"
        elif status in {"conflict", "rejected", "legacy_unknown"}:
            state = status
        else:
            state = "unknown"
        usable = product_status == "active" and canonical_uuid(product_uuid) is not None
        if state in RELIABLE_MATCH_STATUSES and not usable:
            state = "archived" if product_status == "archived" else "unknown"
        # Fotografia "se fosse on": suggested/auto_high in shadow non è incluso.
        included = bool(status in RELIABLE_MATCH_STATUSES and usable)
        reason = None
        if not included:
            reason = {
                "suggested": "identity_suggested",
                "conflict": "identity_conflict",
                "rejected": "identity_rejected",
                "legacy_unknown": "identity_legacy_unknown",
                "archived": "identity_archived",
            }.get(state, "identity_unknown")
        # Aggregati SQL già risolti verso il successore attivo.
        entries.append({
            "state": state, "rows": count, "spend": Decimal(str(spend or 0)),
            "abs_spend": Decimal(str(abs_spend or 0)), "included": included, "reason": reason,
        })
        item = by_state.setdefault(state, {"state": state, "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})
        item["rows"] += count
        item["spend_eur"] += Decimal(str(spend or 0))
        item["absolute_spend_eur"] += Decimal(str(abs_spend or 0))

    included_rows = sum(item["rows"] for item in entries if item["included"])
    included_spend = sum((item["abs_spend"] for item in entries if item["included"]), Decimal("0"))
    total_abs = sum((item["abs_spend"] for item in entries), Decimal("0"))
    confirmed = [item for item in entries if item["included"] and item["state"] == "confirmed"]
    auto = [item for item in entries if item["included"] and item["state"] == "auto_high"]
    excluded_buckets: dict[str, dict[str, Any]] = {}
    for item in entries:
        if item["included"]:
            continue
        bucket = excluded_buckets.setdefault(item["reason"], {"reason": item["reason"], "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})
        bucket["rows"] += item["rows"]
        bucket["spend_eur"] += item["spend"]
        bucket["absolute_spend_eur"] += item["abs_spend"]
    excluded = [
        {"reason": b["reason"], "rows": b["rows"], "spend_eur": _money(b["spend_eur"]), "absolute_spend_eur": _money(b["absolute_spend_eur"])}
        for b in sorted(excluded_buckets.values(), key=lambda x: (-x["rows"], x["reason"]))
    ]

    def pct(part: Any, total: Any) -> float:
        return round(float(part) * 100 / float(total), 2) if total else 0.0

    suggested_rows = sum(
        item["rows"] for item in entries if item["state"] == "suggested"
    )
    preview_excluded_rows = sum(item["rows"] for item in excluded)
    preview_excluded_spend = _money(
        sum((Decimal(str(item["absolute_spend_eur"])) for item in excluded), Decimal("0"))
    )
    coverage = {
        **identity_mode_semantics(mode),
        "applied": mode == "on",
        "total_rows": total_rows,
        "total_absolute_spend_eur": _money(total_abs),
        # off/shadow: included/excluded sono la preview would_include
        # dichiarata (excluded_are_preview); in off i numeri economici
        # legacy includono tutto, esposti a parte come legacy_*.
        "included_rows": included_rows,
        "included_absolute_spend_eur": _money(included_spend),
        "legacy_included_rows": total_rows if mode == "off" else None,
        "legacy_included_absolute_spend_eur": _money(total_abs) if mode == "off" else None,
        "would_include_rows": included_rows,
        "would_include_absolute_spend_eur": _money(included_spend),
        "would_exclude_rows": preview_excluded_rows,
        "would_exclude_absolute_spend_eur": preview_excluded_spend,
        "confirmed_rows": sum(item["rows"] for item in confirmed),
        "confirmed_absolute_spend_eur": _money(sum((item["abs_spend"] for item in confirmed), Decimal("0"))),
        "auto_high_rows": sum(item["rows"] for item in auto),
        "auto_high_absolute_spend_eur": _money(sum((item["abs_spend"] for item in auto), Decimal("0"))),
        "suggested_rows": suggested_rows,
        "proposed_rows": suggested_rows,
        "reliable_percent_rows": pct(included_rows, total_rows),
        "reliable_percent_spend": pct(included_spend, total_abs),
        "confirmed_percent_rows": pct(sum(item["rows"] for item in confirmed), total_rows),
        "auto_high_percent_rows": pct(sum(item["rows"] for item in auto), total_rows),
        "excluded_rows": preview_excluded_rows,
        "excluded_absolute_spend_eur": preview_excluded_spend,
        "excluded": excluded,
        "preview_excluded": excluded,
        # In off/shadow è una fotografia prevista, non un'esclusione applicata.
        "excluded_are_preview": mode != "on",
        "coverage_basis": (
            "preview_would_include_in_on_legacy_applied" if mode == "off"
            else "would_include_in_on" if mode == "shadow" else "included_in_on"
        ),
    }
    by_state_list = [
        {
            "state": item["state"], "rows": item["rows"],
            "percent_rows": pct(item["rows"], total_rows),
            "spend_eur": _money(item["spend_eur"]),
            "absolute_spend_eur": _money(item["absolute_spend_eur"]),
            "percent_spend": pct(item["absolute_spend_eur"], total_abs),
        }
        for item in sorted(by_state.values(), key=lambda x: (-x["rows"], x["state"]))
    ]

    alias_by_status = {
        str(status): int(count)
        for status, count in db.execute(select(ProductAlias.status, func.count()).group_by(ProductAlias.status)).all()
    }
    alias_by_scope = {
        str(scope): int(count)
        for scope, count in db.execute(select(ProductAlias.scope, func.count()).group_by(ProductAlias.scope)).all()
    }
    alias_total = sum(alias_by_status.values())
    date_valid = and_(
        or_(ProductAlias.valid_from.is_(None), ProductAlias.valid_from <= today),
        or_(ProductAlias.valid_to.is_(None), ProductAlias.valid_to >= today),
    )
    alias_validity_row = db.execute(
        select(
            func.coalesce(func.sum(case((ProductAlias.supplier_code_normalized.is_not(None), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
                ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
            ), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.status.in_(("confirmed", "suggested")), date_valid), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.status == "confirmed", date_valid), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.status == "suggested", date_valid), 1), else_=0)), 0),
            func.coalesce(func.sum(case((ProductAlias.status.in_(("rejected", "superseded")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.status.in_(("confirmed", "suggested")),
                ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
            ), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.status.in_(("confirmed", "suggested")),
                ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
            ), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.status.in_(("confirmed", "suggested")),
                ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
                ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
            ), 1), else_=0)), 0),
        ).select_from(ProductAlias)
    ).one()
    (
        alias_with_code, alias_expired, alias_future, alias_future_and_expired,
        alias_valid, alias_valid_confirmed, alias_valid_suggested, alias_invalid_status,
        eligible_expired, eligible_future, eligible_future_and_expired,
    ) = [int(value or 0) for value in alias_validity_row]
    alias_by_status_and_validity: dict[str, int] = {}
    for alias_status, valid_from, valid_to in db.execute(
        select(ProductAlias.status, ProductAlias.valid_from, ProductAlias.valid_to)
    ).all():
        probe = SimpleNamespace(status=alias_status, valid_from=valid_from, valid_to=valid_to)
        key = f"{alias_status}|{_alias_validity_state(probe, today)}"  # type: ignore[arg-type]
        alias_by_status_and_validity[key] = alias_by_status_and_validity.get(key, 0) + 1
    alias_by_validity_state = {
        "valid": alias_valid,
        "expired": eligible_expired - eligible_future_and_expired,
        "future": eligible_future - eligible_future_and_expired,
        "future_and_expired": eligible_future_and_expired,
        "rejected": int(alias_by_status.get("rejected", 0)),
        "superseded": int(alias_by_status.get("superseded", 0)),
    }
    # Stati non ammessi e date valide non devono sparire dal totale.
    accounted = sum(alias_by_validity_state.values())
    if alias_total > accounted:
        alias_by_validity_state["invalid_status"] = alias_total - accounted
    valid_alias = and_(
        ProductAlias.status == "confirmed",
        or_(ProductAlias.valid_from.is_(None), ProductAlias.valid_from <= today),
        or_(ProductAlias.valid_to.is_(None), ProductAlias.valid_to >= today),
    )
    alias_conflicts = int(db.scalar(
        select(func.count()).select_from(
            select(ProductAlias.scope, ProductAlias.supplier_id, ProductAlias.normalized)
            .where(valid_alias)
            .group_by(ProductAlias.scope, ProductAlias.supplier_id, ProductAlias.normalized)
            .having(func.count(func.distinct(ProductAlias.product_id)) > 1)
            .subquery()
        )
    ) or 0)
    code_conflicts = int(db.scalar(
        select(func.count()).select_from(
            select(ProductAlias.supplier_id, ProductAlias.supplier_code_normalized)
            .where(valid_alias, ProductAlias.supplier_id.is_not(None), ProductAlias.supplier_code_normalized.is_not(None))
            .group_by(ProductAlias.supplier_id, ProductAlias.supplier_code_normalized)
            .having(func.count(func.distinct(ProductAlias.product_id)) > 1)
            .subquery()
        )
    ) or 0)

    products_by_status = {
        str(status): int(count)
        for status, count in db.execute(select(Product.status, func.count()).group_by(Product.status)).all()
    }
    products_by_identity = {
        str(state): int(count)
        for state, count in db.execute(select(Product.identity_state, func.count()).group_by(Product.identity_state)).all()
    }
    review_by_status = {
        str(status): int(count)
        for status, count in db.execute(select(ProductReviewItem.status, func.count()).group_by(ProductReviewItem.status)).all()
    }
    open_review = db.execute(
        select(
            func.coalesce(func.sum(ProductReviewItem.impact_rows), 0),
            func.coalesce(func.sum(ProductReviewItem.impact_spend_eur), 0),
        ).where(ProductReviewItem.status.in_(("open", "snoozed")))
    ).one()
    decisions_total = int(db.scalar(select(func.count()).select_from(ProductMatchDecision)) or 0)
    decisions_automatic = int(db.scalar(
        select(func.count()).select_from(ProductMatchDecision).where(ProductMatchDecision.actor.in_(("system", "migration")))
    ) or 0)
    decisions_undo = int(db.scalar(
        select(func.count()).select_from(ProductMatchDecision).where(
            or_(ProductMatchDecision.action == "undo", ProductMatchDecision.undo_of_id.is_not(None))
        )
    ) or 0)
    config_count = int(db.scalar(select(func.count()).select_from(ProductConfig)) or 0)
    tracking_count = int(db.scalar(select(func.count()).select_from(ProductTracking)) or 0)

    return {
        **coverage,
        "by_state": by_state_list,
        "aliases": {
            "total": alias_total,
            "by_status": alias_by_status,
            "by_scope": alias_by_scope,
            "with_supplier_code": alias_with_code,
            "expired": alias_expired,
            "future": alias_future,
            "future_and_expired": alias_future_and_expired,
            "valid": alias_valid,
            "valid_confirmed": alias_valid_confirmed,
            "valid_suggested": alias_valid_suggested,
            "invalid_status": alias_invalid_status,
            "invalid": alias_total - alias_valid,
            "by_validity_state": alias_by_validity_state,
            "by_status_and_validity": alias_by_status_and_validity,
            "conflicts": alias_conflicts,
            "supplier_code_conflicts": code_conflicts,
        },
        "products": {
            "total": sum(products_by_status.values()),
            "by_status": products_by_status,
            "by_identity_state": products_by_identity,
        },
        "review_items": {
            "total": sum(review_by_status.values()),
            "by_status": review_by_status,
            "open_rows": int(open_review[0] or 0),
            "open_spend_eur": _money(open_review[1]),
        },
        "decisions": {
            "total": decisions_total,
            "human": decisions_total - decisions_automatic,
            "automatic": decisions_automatic,
            "undo": decisions_undo,
        },
        "configs": config_count,
        "tracking": tracking_count,
        "supplier_code_coverage": {
            "rows_with_code": rows_with_code,
            "total_rows": total_rows,
            "percent_rows": pct(rows_with_code, total_rows),
        },
    }
