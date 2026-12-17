"""Diagnostica locale e in sola lettura della qualità dei dati Eye Supremo.

Il report fotografa l'archivio SQLite senza correggerlo: non esegue commit,
migrazioni o scritture e non contatta servizi esterni. Le definizioni sono
incluse nella risposta, così numeri ed export restano interpretabili anche
fuori dall'interfaccia.
"""
from __future__ import annotations

import csv
import json
import math
import re
import unicodedata
import heapq
import io
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from sqlalchemy import and_, case, func, or_, select, tuple_
from sqlalchemy.orm import Session

from .models import (
    Alert,
    Hotel,
    Invoice,
    InvoiceMeta,
    InvoiceRow,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductMatchDecision,
    Supplier,
)
from .normalization import normalize_row_price
from .identity_sync import _is_known_error_code, sync_diagnostics
from .product_identity import identity_diagnostics
from .product_identity_integration import identity_coverage_diagnostics
from .product_matching import matcher_diagnostics

HEADER_TOLERANCE_EUR = Decimal("0.02")
ROWS_TOLERANCE_EUR = Decimal("0.05")
EXAMPLE_LIMIT = 20
SUPPLIER_LIMIT = 100


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value or 0))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")


def _money(value: Any) -> float:
    return round(float(_decimal(value)), 2)


def _percent(part: int | Decimal, total: int | Decimal) -> float:
    if not total:
        return 0.0
    return round(float(Decimal(part) / Decimal(total) * 100), 2)


def _row_policy_join(stmt):
    return stmt.outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)


def _product_row_condition():
    """Coerente con report/ricerca: senza policy la riga è trattata come prodotto."""
    return (InvoiceRowPolicy.analysis_status.is_(None)) | (
        InvoiceRowPolicy.analysis_status == "product"
    )


def _aggregate_rows(db: Session, condition=None) -> dict[str, Any]:
    stmt = _row_policy_join(
        select(
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0),
            func.coalesce(func.sum(func.abs(InvoiceRow.totale_riga)), 0),
        ).select_from(InvoiceRow)
    )
    if condition is not None:
        stmt = stmt.where(condition)
    rows, spend, absolute_spend = db.execute(stmt).one()
    return {
        "rows": int(rows or 0),
        "spend_eur": _money(spend),
        "_absolute_spend": _decimal(absolute_spend),
    }


def _with_shares(item: dict[str, Any], total_rows: int, total_absolute_spend: Decimal) -> dict[str, Any]:
    absolute = item.pop("_absolute_spend", Decimal("0"))
    return {
        **item,
        "percent_rows": _percent(item["rows"], total_rows),
        "percent_spend": _percent(absolute, total_absolute_spend),
        "absolute_spend_eur": _money(absolute),
    }


def _product_identity(db: Session) -> tuple[dict[str, Any], dict[str, Any]]:
    total = _aggregate_rows(db, _product_row_condition())
    with_product = _aggregate_rows(
        db, _product_row_condition() & InvoiceRow.product_id.is_not(None)
    )
    without_product = _aggregate_rows(
        db, _product_row_condition() & InvoiceRow.product_id.is_(None)
    )
    total_absolute = total.pop("_absolute_spend")
    identity = {
        "total_product_rows": total["rows"],
        "total_product_spend_eur": total["spend_eur"],
        "total_product_absolute_spend_eur": _money(total_absolute),
        "with_product_id": _with_shares(with_product, total["rows"], total_absolute),
        "without_product_id": _with_shares(without_product, total["rows"], total_absolute),
    }

    distinct_stmt = _row_policy_join(
        select(
            func.count(func.distinct(InvoiceRow.descrizione_originale)),
            func.count(func.distinct(InvoiceRow.descrizione_normalizzata)),
            func.count(func.distinct(InvoiceRow.product_id)),
        ).select_from(InvoiceRow)
    ).where(_product_row_condition())
    distinct_original, distinct_normalized, referenced_products = db.execute(distinct_stmt).one()
    canonical_products = db.scalar(select(func.count()).select_from(Product)) or 0
    descriptions = {
        "distinct_original_descriptions": int(distinct_original or 0),
        "distinct_normalized_descriptions": int(distinct_normalized or 0),
        "canonical_products": int(canonical_products),
        "canonical_products_referenced_by_product_rows": int(referenced_products or 0),
        "canonical_products_not_referenced_by_product_rows": max(
            int(canonical_products) - int(referenced_products or 0), 0
        ),
    }
    return identity, descriptions


def _aliases(db: Session) -> dict[str, Any]:
    total, confirmed, products_with_aliases = db.execute(
        select(
            func.count(ProductAlias.id),
            # Status è la fonte; bool legacy conta solo se status è rimasto
            # suggested (non sincronizzato), mai per rejected/superseded.
            func.coalesce(func.sum(case((or_(
                ProductAlias.status == "confirmed",
                and_(ProductAlias.confirmed.is_(True), ProductAlias.status == "suggested"),
            ), 1), else_=0)), 0),
            func.count(func.distinct(ProductAlias.product_id)),
        ).select_from(ProductAlias)
    ).one()
    canonical_products = db.scalar(select(func.count()).select_from(Product)) or 0
    total = int(total or 0)
    confirmed = int(confirmed or 0)
    return {
        "total": total,
        "confirmed": confirmed,
        "unconfirmed": total - confirmed,
        "confirmed_percent": _percent(confirmed, total),
        "products_with_aliases": int(products_with_aliases or 0),
        "products_without_aliases": max(int(canonical_products) - int(products_with_aliases or 0), 0),
    }


def _normalized_prices(db: Session) -> dict[str, Any]:
    stmt = _row_policy_join(
        select(
            InvoiceRow.prezzo_unitario,
            InvoiceRow.quantita,
            InvoiceRow.unita_originale,
            InvoiceRow.descrizione_originale,
            InvoiceRow.prezzo_normalizzato,
            InvoiceRow.unita_normalizzata,
            InvoiceRow.totale_riga,
            InvoiceRow.confidence,
        ).select_from(InvoiceRow)
    ).where(_product_row_condition())

    total = present = negative = 0
    total_absolute = present_absolute = negative_absolute = Decimal("0")
    by_unit: Counter[str] = Counter()
    basis_counts: Counter[str] = Counter()
    classification_counts: Counter[str] = Counter()
    classification_spend: defaultdict[str, Decimal] = defaultdict(Decimal)
    confidence_counts: Counter[str] = Counter()

    # yield_per evita di materializzare tutte le righe prodotto in memoria;
    # la scansione resta lineare perché la classificazione usa le regole Python.
    for price, quantity, unit, description, normalized_price, normalized_unit, row_total, confidence in db.execute(stmt).yield_per(1000):
        total += 1
        absolute = abs(_decimal(row_total))
        total_absolute += absolute
        stored_value = _decimal(normalized_price) if normalized_price is not None else Decimal("0")
        if stored_value > 0:
            present += 1
            present_absolute += absolute
            by_unit[normalized_unit or "non indicata"] += 1
        elif stored_value < 0:
            negative += 1
            negative_absolute += absolute

        try:
            result = normalize_row_price(
                _decimal(price), _decimal(quantity), unit, description
            )
        except (InvalidOperation, TypeError, ValueError):
            result = None

        if result is None or result.basis == "raw" or result.price is None:
            basis = "raw"
            classification = "not_comparable"
        elif result.ambiguous:
            basis = result.basis
            classification = "estimated_ambiguous"
        else:
            basis = result.basis
            classification = "comparable_by_current_rules"
        basis_counts[basis] += 1
        classification_counts[classification] += 1
        classification_spend[classification] += absolute

        if confidence is None:
            confidence_counts["missing"] += 1
        else:
            confidence_value = _decimal(confidence)
            if confidence_value < 0 or confidence_value > 1:
                confidence_counts["out_of_range"] += 1
            elif confidence_value >= Decimal("0.9"):
                confidence_counts["high_0_9_to_1"] += 1
            elif confidence_value >= Decimal("0.7"):
                confidence_counts["medium_0_7_to_0_9"] += 1
            else:
                confidence_counts["low_below_0_7"] += 1

    missing = total - present - negative
    missing_absolute = total_absolute - present_absolute - negative_absolute
    return {
        "total_product_rows": total,
        "stored_present": {
            "rows": present,
            "percent_rows": _percent(present, total),
            "absolute_spend_eur": _money(present_absolute),
            "percent_spend": _percent(present_absolute, total_absolute),
        },
        "stored_missing_or_zero": {
            "rows": missing,
            "percent_rows": _percent(missing, total),
            "absolute_spend_eur": _money(missing_absolute),
            "percent_spend": _percent(missing_absolute, total_absolute),
        },
        "stored_negative": {
            "rows": negative,
            "percent_rows": _percent(negative, total),
            "absolute_spend_eur": _money(negative_absolute),
            "percent_spend": _percent(negative_absolute, total_absolute),
        },
        "by_stored_unit": [
            {"unit": unit, "rows": rows, "percent_rows": _percent(rows, present)}
            for unit, rows in sorted(by_unit.items())
        ],
        "recalculated_basis": [
            {"basis": basis, "rows": rows, "percent_rows": _percent(rows, total)}
            for basis, rows in sorted(basis_counts.items())
        ],
        "classification": [
            {
                "classification": name,
                "rows": classification_counts[name],
                "percent_rows": _percent(classification_counts[name], total),
                "absolute_spend_eur": _money(classification_spend[name]),
                "percent_spend": _percent(classification_spend[name], total_absolute),
            }
            for name in (
                "comparable_by_current_rules",
                "estimated_ambiguous",
                "not_comparable",
            )
        ],
        "row_confidence": [
            {
                "band": band,
                "rows": confidence_counts[band],
                "percent_rows": _percent(confidence_counts[band], total),
            }
            for band in (
                "high_0_9_to_1",
                "medium_0_7_to_0_9",
                "low_below_0_7",
                "missing",
                "out_of_range",
            )
        ],
        "note": (
            "La classificazione ricalcola in lettura le regole attuali: "
            "«confrontabile» non significa identità prodotto confermata; "
            "«stimato ambiguo» segnala soprattutto pezzo singolo/confezione non distinguibili."
        ),
    }


def _policies(db: Session) -> dict[str, Any]:
    total = _aggregate_rows(db)
    total_absolute = total.pop("_absolute_spend")
    stmt = _row_policy_join(
        select(
            func.coalesce(InvoiceRowPolicy.analysis_status, "missing_policy_effective_product"),
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0),
            func.coalesce(func.sum(func.abs(InvoiceRow.totale_riga)), 0),
            func.coalesce(
                func.sum(case((InvoiceRowPolicy.manually_reviewed.is_(True), 1), else_=0)), 0
            ),
        ).select_from(InvoiceRow)
    ).group_by(InvoiceRowPolicy.analysis_status)
    statuses = []
    for status, rows, spend, absolute, manually_reviewed in db.execute(stmt):
        statuses.append(
            {
                "status": status,
                "rows": int(rows or 0),
                "percent_rows": _percent(int(rows or 0), total["rows"]),
                "spend_eur": _money(spend),
                "absolute_spend_eur": _money(absolute),
                "percent_spend": _percent(_decimal(absolute), total_absolute),
                "manually_reviewed_rows": int(manually_reviewed or 0),
            }
        )

    reason_stmt = (
        select(
            func.coalesce(InvoiceRowPolicy.exclusion_reason, "non indicata"),
            InvoiceRowPolicy.analysis_status,
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(func.abs(InvoiceRow.totale_riga)), 0),
        )
        .select_from(InvoiceRowPolicy)
        .join(InvoiceRow, InvoiceRow.id == InvoiceRowPolicy.row_id)
        .group_by(InvoiceRowPolicy.exclusion_reason, InvoiceRowPolicy.analysis_status)
        .order_by(func.count(InvoiceRow.id).desc())
    )
    reasons = [
        {
            "reason": reason,
            "status": status,
            "rows": int(rows or 0),
            "absolute_spend_eur": _money(absolute),
        }
        for reason, status, rows, absolute in db.execute(reason_stmt)
    ]
    return {
        "total_rows": total["rows"],
        "total_spend_eur": total["spend_eur"],
        "statuses": sorted(statuses, key=lambda item: item["status"]),
        "reasons": reasons[:100],
        "reasons_total": len(reasons),
        "reasons_truncated": len(reasons) > 100,
        "reasons_limit": 100,
    }


def _invoice_quality(db: Session) -> tuple[dict[str, Any], set[int]]:
    row_aggregates = (
        select(
            InvoiceRow.invoice_id.label("invoice_id"),
            func.count(InvoiceRow.id).label("row_count"),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0).label("rows_total"),
        )
        .group_by(InvoiceRow.invoice_id)
        .subquery()
    )
    stmt = (
        select(
            Invoice.id,
            Invoice.numero,
            Invoice.data,
            Invoice.imponibile,
            Invoice.iva,
            Invoice.totale,
            Supplier.ragione_sociale,
            func.coalesce(row_aggregates.c.row_count, 0),
            func.coalesce(row_aggregates.c.rows_total, 0),
        )
        .select_from(Invoice)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .outerjoin(row_aggregates, row_aggregates.c.invoice_id == Invoice.id)
    )

    total = without_rows = 0
    header_checked = header_outside = header_insufficient = 0
    rows_checked = rows_outside = rows_insufficient = 0
    header_abs_total = rows_abs_total = Decimal("0")
    header_max = rows_max = Decimal("0")
    # Heap limitato: conserviamo solo i primi EXAMPLE_LIMIT esempi per
    # differenza assoluta, senza materializzare tutte le anomalie.
    examples_heap: list[tuple[Decimal, int, dict[str, Any]]] = []
    example_sequence = 0
    attention_ids: set[int] = set()

    def add_example(example: dict[str, Any], difference: Decimal) -> None:
        nonlocal example_sequence
        example_sequence += 1
        item = (abs(difference), example_sequence, example)
        if len(examples_heap) < EXAMPLE_LIMIT:
            heapq.heappush(examples_heap, item)
        elif item[0] > examples_heap[0][0]:
            heapq.heapreplace(examples_heap, item)

    for invoice_id, number, invoice_date, taxable, vat, invoice_total, supplier, row_count, rows_total in db.execute(stmt).yield_per(1000):
        total += 1
        row_count = int(row_count or 0)
        if row_count == 0:
            without_rows += 1
            attention_ids.add(int(invoice_id))
        taxable_d, vat_d, total_d, rows_total_d = map(
            _decimal, (taxable, vat, invoice_total, rows_total)
        )

        header_difference = taxable_d + vat_d - total_d
        if taxable_d == 0 and vat_d == 0 and total_d == 0:
            header_insufficient += 1
        else:
            header_checked += 1
            header_abs_total += abs(header_difference)
            header_max = max(header_max, abs(header_difference))
            if abs(header_difference) > HEADER_TOLERANCE_EUR:
                header_outside += 1
                attention_ids.add(int(invoice_id))
                add_example(
                    {
                        "check": "header_taxable_plus_vat_vs_total",
                        "invoice_id": invoice_id,
                        "supplier": supplier,
                        "invoice_number": number,
                        "invoice_date": invoice_date.isoformat() if invoice_date else None,
                        "difference_eur": _money(header_difference),
                        "rows": row_count,
                    },
                    header_difference,
                )

        rows_difference = rows_total_d - taxable_d
        if row_count == 0:
            rows_insufficient += 1
        else:
            rows_checked += 1
            rows_abs_total += abs(rows_difference)
            rows_max = max(rows_max, abs(rows_difference))
            if abs(rows_difference) > ROWS_TOLERANCE_EUR:
                rows_outside += 1
                attention_ids.add(int(invoice_id))
                add_example(
                    {
                        "check": "all_rows_total_vs_taxable",
                        "invoice_id": invoice_id,
                        "supplier": supplier,
                        "invoice_number": number,
                        "invoice_date": invoice_date.isoformat() if invoice_date else None,
                        "difference_eur": _money(rows_difference),
                        "rows": row_count,
                    },
                    rows_difference,
                )

    examples = [
        item[2]
        for item in sorted(examples_heap, key=lambda item: (item[0], item[1]), reverse=True)
    ]
    return ({
        "total_invoices": total,
        "without_rows": without_rows,
        "with_rows": total - without_rows,
        "reconciliation": {
            "header": {
                "definition": "imponibile + IVA - totale fattura",
                "tolerance_eur": float(HEADER_TOLERANCE_EUR),
                "checked": header_checked,
                "within_tolerance": header_checked - header_outside,
                "outside_tolerance": header_outside,
                "insufficient_data": header_insufficient,
                "total_absolute_difference_eur": _money(header_abs_total),
                "max_absolute_difference_eur": _money(header_max),
            },
            "rows": {
                "definition": "somma totale_riga di tutte le righe - imponibile",
                "tolerance_eur": float(ROWS_TOLERANCE_EUR),
                "checked": rows_checked,
                "within_tolerance": rows_checked - rows_outside,
                "outside_tolerance": rows_outside,
                "insufficient_data": rows_insufficient,
                "total_absolute_difference_eur": _money(rows_abs_total),
                "max_absolute_difference_eur": _money(rows_max),
            },
            "examples_outside_tolerance": examples,
            "examples_truncated": (header_outside + rows_outside) > EXAMPLE_LIMIT,
        },
    }, attention_ids)


def _coverage(db: Session) -> dict[str, Any]:
    product_spend = func.coalesce(
        func.sum(case((_product_row_condition(), InvoiceRow.totale_riga), else_=0)), 0
    )
    product_rows = func.coalesce(
        func.sum(case((_product_row_condition(), 1), else_=0)), 0
    )

    # Fatture e righe si aggregano separatamente: unirle prima del SUM
    # moltiplicherebbe il totale fattura per il numero delle sue righe.
    invoice_period_stmt = select(
        func.extract("year", Invoice.data),
        func.extract("month", Invoice.data),
        func.count(Invoice.id),
        func.coalesce(func.sum(Invoice.totale), 0),
    ).group_by(func.extract("year", Invoice.data), func.extract("month", Invoice.data))
    invoice_periods = {
        (int(year), int(month)): (int(invoices or 0), invoice_total)
        for year, month, invoices, invoice_total in db.execute(invoice_period_stmt)
        if year is not None and month is not None
    }
    row_period_stmt = (
        select(
            func.extract("year", Invoice.data),
            func.extract("month", Invoice.data),
            func.count(InvoiceRow.id),
            product_rows,
            product_spend,
        )
        .select_from(Invoice)
        .join(InvoiceRow, InvoiceRow.invoice_id == Invoice.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .group_by(func.extract("year", Invoice.data), func.extract("month", Invoice.data))
    )
    row_periods = {
        (int(year), int(month)): (rows, p_rows, p_spend)
        for year, month, rows, p_rows, p_spend in db.execute(row_period_stmt)
        if year is not None and month is not None
    }
    by_period = []
    by_year_map: dict[int, dict[str, Any]] = {}
    for year, month in sorted(set(invoice_periods) | set(row_periods)):
        invoices, invoice_total = invoice_periods.get((year, month), (0, 0))
        rows, p_rows, p_spend = row_periods.get((year, month), (0, 0, 0))
        if year is None or month is None:
            continue
        item = {
            "period": f"{int(year):04d}-{int(month):02d}",
            "year": int(year),
            "month": int(month),
            "invoices": int(invoices or 0),
            "rows": int(rows or 0),
            "product_rows": int(p_rows or 0),
            "invoice_total_eur": _money(invoice_total),
            "product_spend_eur": _money(p_spend),
        }
        by_period.append(item)
        yearly = by_year_map.setdefault(
            int(year),
            {
                "year": int(year),
                "invoices": 0,
                "rows": 0,
                "product_rows": 0,
                "invoice_total_eur": 0.0,
                "product_spend_eur": 0.0,
            },
        )
        for key in ("invoices", "rows", "product_rows"):
            yearly[key] += item[key]
        yearly["invoice_total_eur"] = round(yearly["invoice_total_eur"] + item["invoice_total_eur"], 2)
        yearly["product_spend_eur"] = round(yearly["product_spend_eur"] + item["product_spend_eur"], 2)

    supplier_stmt = (
        select(
            Supplier.id,
            Supplier.ragione_sociale,
            func.count(func.distinct(Invoice.id)),
            func.count(InvoiceRow.id),
            product_rows,
            func.min(Invoice.data),
            func.max(Invoice.data),
            product_spend,
        )
        .select_from(Supplier)
        .outerjoin(Invoice, Invoice.supplier_id == Supplier.id)
        .outerjoin(InvoiceRow, InvoiceRow.invoice_id == Invoice.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .group_by(Supplier.id, Supplier.ragione_sociale)
        .order_by(func.abs(product_spend).desc(), Supplier.ragione_sociale)
        .limit(SUPPLIER_LIMIT)
    )
    suppliers_total = int(db.scalar(select(func.count()).select_from(Supplier)) or 0)
    suppliers = [
        {
            "supplier_id": supplier_id,
            "supplier": supplier,
            "invoices": int(invoices or 0),
            "rows": int(rows or 0),
            "product_rows": int(p_rows or 0),
            "first_invoice_date": first_date.isoformat() if first_date else None,
            "last_invoice_date": last_date.isoformat() if last_date else None,
            "product_spend_eur": _money(p_spend),
        }
        for supplier_id, supplier, invoices, rows, p_rows, first_date, last_date, p_spend in db.execute(supplier_stmt)
    ]

    hotel_stmt = (
        select(
            Hotel.code,
            Hotel.name,
            func.count(func.distinct(Invoice.id)),
            func.count(InvoiceRow.id),
            product_rows,
            product_spend,
        )
        .select_from(Invoice)
        .outerjoin(InvoiceMeta, InvoiceMeta.invoice_id == Invoice.id)
        .outerjoin(Hotel, Hotel.id == InvoiceMeta.hotel_id)
        .outerjoin(InvoiceRow, InvoiceRow.invoice_id == Invoice.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .group_by(Hotel.code, Hotel.name)
        .order_by(func.abs(product_spend).desc())
    )
    by_hotel = [
        {
            "hotel_code": code,
            "hotel": name or "Non assegnata / archivio unico",
            "invoices": int(invoices or 0),
            "rows": int(rows or 0),
            "product_rows": int(p_rows or 0),
            "product_spend_eur": _money(p_spend),
        }
        for code, name, invoices, rows, p_rows, p_spend in db.execute(hotel_stmt)
    ]

    return {
        "by_year": [by_year_map[year] for year in sorted(by_year_map)],
        "by_period": by_period,
        "by_supplier": suppliers,
        "suppliers_total": suppliers_total,
        "suppliers_truncated": suppliers_total > SUPPLIER_LIMIT,
        "by_hotel_destination": by_hotel,
    }


def _alerts(db: Session) -> dict[str, Any]:
    stmt = select(
        Alert.kind,
        Alert.severity,
        Alert.is_read,
        Alert.resolved,
        func.count(Alert.id),
    ).group_by(Alert.kind, Alert.severity, Alert.is_read, Alert.resolved)
    groups = []
    total = unread = unresolved = 0
    for kind, severity, is_read, resolved, count in db.execute(stmt):
        count = int(count or 0)
        total += count
        unread += 0 if is_read else count
        unresolved += 0 if resolved else count
        groups.append(
            {
                "kind": kind,
                "severity": severity,
                "is_read": bool(is_read),
                "resolved": bool(resolved),
                "count": count,
            }
        )
    return {
        "total": total,
        "unread": unread,
        "unresolved": unresolved,
        "groups": sorted(groups, key=lambda item: (-item["count"], item["kind"], item["severity"])),
    }


def _duplicate_examples(db: Session, invoice_ids: Iterable[int]) -> list[dict[str, Any]]:
    ids = list(invoice_ids)[:EXAMPLE_LIMIT]
    if not ids:
        return []
    stmt = (
        select(Invoice.id, Supplier.ragione_sociale, Invoice.numero, Invoice.data, Invoice.totale)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .where(Invoice.id.in_(ids))
        .order_by(Invoice.data, Invoice.id)
    )
    return [
        {
            "invoice_id": invoice_id,
            "supplier": supplier,
            "invoice_number": number,
            "invoice_date": invoice_date.isoformat() if invoice_date else None,
            "total_eur": _money(total),
        }
        for invoice_id, supplier, number, invoice_date, total in db.execute(stmt)
    ]


def _normalized_invoice_number():
    """Chiave SQLite per numero fattura: trim, whitespace interno e case.

    SQLite non ha una regex portabile nelle query SQLAlchemy usate qui:
    convertiamo tab/newline in spazi e collassiamo le sequenze di spazi con
    replace ripetuti (sufficienti per numeri fattura reali), poi upper().
    """
    expr = Invoice.numero
    for char in ("\t", "\r", "\n"):
        expr = func.replace(expr, char, " ")
    for _ in range(5):
        expr = func.replace(expr, "  ", " ")
    return func.upper(func.trim(expr))


def _duplicate_stats(db: Session, grouped_keys) -> tuple[int, int]:
    """Conteggi gruppi/fatture aggregati in SQL, senza materializzare le chiavi."""
    subquery = grouped_keys.subquery()
    groups, invoices = db.execute(
        select(
            func.count(),
            func.coalesce(func.sum(subquery.c.invoice_count), 0),
        ).select_from(subquery)
    ).one()
    return int(groups or 0), int(invoices or 0)


def _suspected_duplicates(db: Session) -> tuple[dict[str, Any], set[int]]:
    normalized_hash = func.trim(Invoice.hash_file)
    hash_keys = (
        select(normalized_hash.label("hash_file"), func.count(Invoice.id).label("invoice_count"))
        .where(Invoice.hash_file.is_not(None), normalized_hash != "")
        .group_by(normalized_hash)
        .having(func.count(Invoice.id) > 1)
    )
    hash_groups, hash_invoices = _duplicate_stats(db, hash_keys)
    hash_key_values = hash_keys.with_only_columns(normalized_hash)
    hash_ids = [
        int(invoice_id)
        for invoice_id in db.scalars(
            select(Invoice.id)
            .where(normalized_hash.in_(hash_key_values))
            .order_by(Invoice.data, Invoice.id)
        )
    ]

    normalized_number = _normalized_invoice_number()
    business_columns = (
        Invoice.supplier_id,
        normalized_number,
        Invoice.data,
        Invoice.totale,
    )
    business_filter = (
        Invoice.numero.is_not(None),
        normalized_number != "",
        Invoice.totale.is_not(None),
        Invoice.totale != 0,
    )
    business_keys = (
        select(
            Invoice.supplier_id.label("supplier_id"),
            normalized_number.label("numero_normalizzato"),
            Invoice.data.label("data"),
            Invoice.totale.label("totale"),
            func.count(Invoice.id).label("invoice_count"),
        )
        .where(*business_filter)
        .group_by(*business_columns)
        .having(func.count(Invoice.id) > 1)
    )
    business_groups, business_invoices = _duplicate_stats(db, business_keys)
    business_key_values = business_keys.with_only_columns(*business_columns)
    business_ids = [
        int(invoice_id)
        for invoice_id in db.scalars(
            select(Invoice.id)
            .where(*business_filter, tuple_(*business_columns).in_(business_key_values))
            .order_by(Invoice.data, Invoice.id)
        )
    ]

    # Gli ID coinvolti servono solo per l'unione distinta del KPI: sono interi,
    # mentre gruppi e conteggi restano aggregati in SQL e gli esempi sono
    # limitati da _duplicate_examples.
    return ({
        "note": "Gruppi sospetti da verificare: la diagnostica non dichiara che siano duplicati certi.",
        "same_file_hash": {
            "groups": hash_groups,
            "invoices_involved": hash_invoices,
            "examples": _duplicate_examples(db, hash_ids),
            "examples_truncated": len(hash_ids) > EXAMPLE_LIMIT,
        },
        "same_supplier_number_date_total": {
            "groups": business_groups,
            "invoices_involved": business_invoices,
            "examples": _duplicate_examples(db, business_ids),
            "examples_truncated": len(business_ids) > EXAMPLE_LIMIT,
        },
    }, set(hash_ids) | set(business_ids))


_AUTOMATIC_ACTORS = {"system", "migration", "matcher", "auto", "automatic"}
_UNKNOWN_ACTORS = {
    "", "non_indicato", "non indicato", "unknown", "sconosciuto",
    "ai", "agent", "n/a", "none", "null",
}


def _normalize_actor(value: Any) -> str:
    """Actor trim/case: System/AI/matcher non sono umani."""
    actor = str(value or "").strip()
    folded = actor.casefold()
    if folded in _AUTOMATIC_ACTORS or folded in _UNKNOWN_ACTORS:
        return "non_indicato" if folded in {"", "non indicato"} else folded
    return folded


def _normalized_decisions(db: Session, coverage: dict[str, Any]) -> dict[str, Any]:
    """Ricalcola decisioni da DB con actor normalizzati (trim/case).

    Undo coerente con la definizione raw: ``action`` undo (trim/case)
    oppure ``undo_of_id`` presente, anche con action diversa. Actor
    automatici/ignoti noti (System/AI/matcher/agent/unknown, qualsiasi
    case/spazi) non sono mai umani.
    """
    by_actor: dict[str, int] = {}
    total = undo = undo_automatic = 0
    for actor, action, undo_of_id, count in db.execute(
        select(
            ProductMatchDecision.actor, ProductMatchDecision.action,
            ProductMatchDecision.undo_of_id, func.count(),
        ).group_by(
            ProductMatchDecision.actor, ProductMatchDecision.action,
            ProductMatchDecision.undo_of_id,
        )
    ).all():
        normalized = _normalize_actor(actor)
        count = int(count or 0)
        by_actor[normalized] = by_actor.get(normalized, 0) + count
        total += count
        if str(action or "").strip().casefold() == "undo" or undo_of_id is not None:
            undo += count
            if normalized in _AUTOMATIC_ACTORS:
                undo_automatic += count
    automatic = sum(by_actor.get(actor, 0) for actor in _AUTOMATIC_ACTORS)
    unknown = sum(
        count for actor, count in by_actor.items()
        if actor in _UNKNOWN_ACTORS or actor == "non_indicato"
    )
    decisions = dict(coverage.get("decisions") or {})
    decisions.update({
        "total": total,
        "human": total - automatic - unknown,
        "automatic": automatic,
        "unknown_actor": unknown,
        "undo": undo,
        "undo_automatic": undo_automatic,
        "undo_human_or_unknown": undo - undo_automatic,
        "undo_is_subset": True,
        "by_actor": dict(sorted(by_actor.items())),
        "actor_normalization": "trim_casefold_known_non_human",
        "undo_definition": "action_undo_trim_case_or_undo_of_id_present",
    })
    return {**coverage, "decisions": decisions}


def build_data_quality_report(db: Session) -> dict[str, Any]:
    """Costruisce la fotografia completa senza modificare il database."""
    started = time.perf_counter()
    identity, descriptions = _product_identity(db)
    invoices, invoice_attention_ids = _invoice_quality(db)
    duplicates, duplicate_attention_ids = _suspected_duplicates(db)
    invoices_to_verify = len(invoice_attention_ids | duplicate_attention_ids)
    invoices["attention"] = {
        "distinct_invoices_to_verify": invoices_to_verify,
        "definition": (
            "fatture distinte nell'unione di quadrature fuori tolleranza, "
            "fatture senza righe e fatture coinvolte in duplicati sospetti"
        ),
        "invoice_quality_invoices": len(invoice_attention_ids),
        "suspected_duplicate_invoices": len(duplicate_attention_ids),
    }
    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "read_only": True,
        "source": "SQLite locale Eye Supremo",
        "definitions": {
            "product_row": "analysis_status='product' oppure policy assente, come in ricerca e report esistenti",
            "spend_percent": "quota sul valore assoluto di totale_riga, per non annullare note di credito e resi",
            "header_reconciliation_tolerance_eur": float(HEADER_TOLERANCE_EUR),
            "rows_reconciliation_tolerance_eur": float(ROWS_TOLERANCE_EUR),
            "suspected_duplicates": (
                "segnalazioni da verificare, non duplicati certi; la chiave fornitore/numero/data/totale "
                "esclude numero vuoto e totale zero e normalizza spazi e maiuscole/minuscole del numero"
            ),
            "invoices_to_verify": invoices["attention"]["definition"],
            "stored_normalized_price": "presente solo se positivo; negativo conteggiato separatamente",
            "row_confidence": "bande 0..1, con missing e out_of_range esplicite",
            "product_identity_foundation": (
                "strutture Fase 1 locali; con flag off non cambiano ricerca/report, "
                "i non risolti legacy sono esposti solo come conteggi"
            ),
            "product_identity_matcher": (
                "candidati deterministici Fase 1 PR 2; in shadow sono proposte "
                "spiegabili senza riempimento product_id né effetti economici"
            ),
            "central_identity_sync": (
                "Sincronizzazione centrale identità C2: modo off/shadow/on, "
                "outbox pendenti/ack/conflitti/dead-letter. Off legacy, "
                "shadow dry-run senza scritture, on solo push (pull C3). "
                "Bootstrap guidato C5: inventario sola lettura, backup "
                "verificato, caricamento primario riprendibile e mappe "
                "UUID solo con approvazione umana; gate G2/G3 futuri."
            ),
            "product_identity_coverage": (
                "Fase 1 PR 4: off=comportamento legacy; shadow=affidabilità ed esclusioni "
                "dichiarate senza cambiare numeri economici; on=confronti solo confirmed/auto_high "
                "e stessa unità, suggeriti/ignoti esclusi e dichiarati per righe e spesa"
            ),
        },
        "summary": {
            "invoices": db.scalar(select(func.count()).select_from(Invoice)) or 0,
            "invoice_rows": db.scalar(select(func.count()).select_from(InvoiceRow)) or 0,
            "product_rows": identity["total_product_rows"],
            "product_spend_eur": identity["total_product_spend_eur"],
            "suppliers": db.scalar(select(func.count()).select_from(Supplier)) or 0,
            "canonical_products": descriptions["canonical_products"],
            "distinct_normalized_descriptions": descriptions["distinct_normalized_descriptions"],
            "invoices_to_verify": invoices_to_verify,
        },
        "product_identity": identity,
        "product_identity_foundation": identity_diagnostics(db),
        "product_identity_matcher": matcher_diagnostics(db),
        **sync_diagnostics(db),
        "product_identity_coverage": _normalized_decisions(
            db, identity_coverage_diagnostics(db)
        ),
        "descriptions": descriptions,
        "aliases": _aliases(db),
        "normalized_prices": _normalized_prices(db),
        "row_policies": _policies(db),
        "invoices": invoices,
        "coverage": _coverage(db),
        "alerts": _alerts(db),
        "suspected_duplicates": duplicates,
    }
    report["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
    return report


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "|", "%", "＝", "＋", "－", "＠", "｜", "％")
_CSV_NUMERIC_STRING = re.compile(r"^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)$")


def _csv_value(value: Any) -> Any:
    """Valore sicuro per Excel-IT: decimali con virgola e niente formule.

    Rimuove NUL/controlli e caratteri format Cf (bidi, zero-width, BOM)
    prima del controllo formula: non devono nascondere un prefisso a Excel.
    I numeri veri restano numeri; missing resta vuoto, mai zero inventato.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f").replace(".", ",") if value.is_finite() else ""
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return format(Decimal(str(value)), "f").replace(".", ",")
    if isinstance(value, (dict, list, tuple, set)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True,
                           default=str)
    if isinstance(value, str):
        cleaned = "".join(
            char for char in value
            if unicodedata.category(char) not in {"Cf", "Cs"}
            and (char == "\t" or not (ord(char) < 32 or 127 <= ord(char) <= 159)))
        invisible = (
            " \t\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
            "\u2007\u2008\u2009\u200a\u202f\u205f\u3000")
        stripped = cleaned.strip(invisible)
        if _CSV_NUMERIC_STRING.match(stripped):
            return stripped.replace(".", ",").lstrip("+")
        if cleaned.lstrip(invisible).startswith(_CSV_FORMULA_PREFIXES):
            return "'" + cleaned
        return cleaned
    return value


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []

def _csv_count(value: Any, *, positive: bool = False) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) \
            or value > 9007199254740991:
        return None
    return value if value > 0 or (not positive and value >= 0) else None


def _csv_money(value: Any) -> Any:
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    return value


def _csv_bool(value: Any) -> bool | None:
    """Bool dichiarato: 0/1/stringhe sono missing, mai false inventato."""
    return value if isinstance(value, bool) else None


def _csv_bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        return None
    if any(unicodedata.category(char) in {"Cf", "Cs"}
           or (ord(char) < 32 and char != "\t") or 127 <= ord(char) <= 159
           for char in value):
        return None
    return value


_CSV_TIMESTAMP = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?(Z|[+-]\d{2}:\d{2})$")
_CSV_UUID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_CSV_MACHINE_CODE = re.compile(r"^[a-z0-9_:-]{1,120}$")


def _csv_timestamp(value: Any) -> str | None:
    """Timestamp ISO con timezone, non corrotto e non futuro (mirror backend)."""
    if not isinstance(value, str) or not _CSV_TIMESTAMP.match(value):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if not (2000 <= parsed.year <= 2100):
        return None
    if parsed.astimezone(timezone.utc) > datetime.now(timezone.utc) + timedelta(minutes=5):
        return None
    return value


def _csv_uuid(value: Any) -> str | None:
    if not isinstance(value, str) or not _CSV_UUID.match(value):
        return None
    return None if set(value.replace("-", "")) == {"0"} else value


def _csv_machine_code(value: Any) -> str | None:
    return value if isinstance(value, str) and _CSV_MACHINE_CODE.match(value) else None


# Codici outcome/errori noti producer locale/gateway: vocabolario per
# prefisso entità/superficie condiviso col backend. Un suffisso generico
# non rende noto un codice inventato (banana_invalid, db_unique:banana,
# gateway_http_599 non sono valori validati da esportare).
def _csv_known_code(value: Any) -> str | None:
    code = _csv_machine_code(value)
    if code is None or not _is_known_error_code(code):
        return None
    # Stesso pattern backend/frontend: forbidden_field:<campo> è
    # esportato nel bucket unico forbidden_field.
    if code.startswith("forbidden_field:"):
        return "forbidden_field"
    return code

def data_quality_csv(report: dict[str, Any]) -> str:
    """Appiattisce il report in righe CSV stabili e leggibili in Excel."""
    output = io.StringIO(newline="")
    writer = csv.writer(output, delimiter=";")
    writer.writerow(["sezione", "metrica", "dimensione", "valore", "unita", "note"])

    def add(section: str, metric: str, dimension: Any, value: Any, unit: str = "", note: str = ""):
        writer.writerow([
            _csv_value(section),
            _csv_value(metric),
            _csv_value(dimension),
            _csv_value(value),
            _csv_value(unit),
            _csv_value(note),
        ])

    report = _as_dict(report)
    duration = report.get("duration_ms")
    add("report", "generated_at", "", _csv_timestamp(report.get("generated_at")))
    add("report", "duration_ms", "",
        duration if isinstance(duration, (int, float))
        and not isinstance(duration, bool) and math.isfinite(duration)
        and duration >= 0 else None, "ms")
    add("report", "read_only", "", _csv_bool(report.get("read_only")))
    add("report", "source", "", _csv_bounded_text(report.get("source"), 200))
    for key, value in _as_dict(report.get("definitions")).items():
        key = str(key)
        unit = "EUR" if key.endswith("_eur") else ""
        add("definitions", key, "", value, unit)
    summary = _as_dict(report.get("summary"))
    for key in ("invoices", "invoice_rows", "product_rows", "suppliers",
                "canonical_products", "distinct_normalized_descriptions",
                "invoices_to_verify"):
        add("summary", key, "", _csv_count(summary.get(key)))
    add("summary", "product_spend_eur", "",
        _csv_money(summary.get("product_spend_eur")), "EUR")

    identity = _as_dict(report.get("product_identity"))
    for key in ("with_product_id", "without_product_id"):
        item = _as_dict(identity.get(key))
        for metric in ("rows", "percent_rows", "spend_eur", "absolute_spend_eur", "percent_spend"):
            add("product_identity", metric, key, item.get(metric), "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
    foundation = _as_dict(report.get("product_identity_foundation"))
    if foundation:
        add("product_identity_foundation", "mode", "", foundation.get("mode"))
        add("product_identity_foundation", "products_total", "", _as_dict(foundation.get("products")).get("total"))
        add("product_identity_foundation", "products_without_uuid", "", _as_dict(foundation.get("products")).get("without_uuid"))
        add("product_identity_foundation", "aliases_total", "", _as_dict(foundation.get("aliases")).get("total"))
        add("product_identity_foundation", "aliases_with_supplier_code", "", _as_dict(foundation.get("aliases")).get("with_supplier_code"))
        add("product_identity_foundation", "invoice_rows_with_supplier_code", "", foundation.get("invoice_rows_with_supplier_code"))
        add("product_identity_foundation", "row_matches_total", "", _as_dict(foundation.get("row_matches")).get("total"))
        add("product_identity_foundation", "decisions", "", foundation.get("decisions"))
        add("product_identity_foundation", "configs", "", foundation.get("configs"))
        add("product_identity_foundation", "tracking", "", foundation.get("tracking"))
        last_import = _as_dict(foundation.get("last_import"))
        for dimension, value in _as_dict(last_import.get("unresolved_counts")).items():
            add("product_identity_foundation", "unresolved", dimension, value)
        for error in _as_list(last_import.get("errors")):
            add("product_identity_foundation", "import_error", "", error)
    matcher = _as_dict(report.get("product_identity_matcher"))
    if matcher:
        add("product_identity_matcher", "mode", "", matcher.get("mode"))
        add("product_identity_matcher", "algorithm_version", "", matcher.get("algorithm_version"))
        add("product_identity_matcher", "matcher_aliases_suggested", "", matcher.get("matcher_aliases_suggested"))
        review = _as_dict(matcher.get("review_items"))
        add("product_identity_matcher", "review_items_total", "", review.get("total"))
        add("product_identity_matcher", "review_items_open_impact_rows", "", review.get("open_impact_rows"))
        add("product_identity_matcher", "review_items_open_impact_spend", "", review.get("open_impact_spend_eur"), "EUR")
        for dimension, value in _as_dict(review.get("by_status")).items():
            add("product_identity_matcher", "review_items_by_status", dimension, value)
        for dimension, value in _as_dict(review.get("by_case_type")).items():
            add("product_identity_matcher", "review_items_by_case_type", dimension, value)
        for dimension, value in _as_dict(review.get("by_confidence_band")).items():
            add("product_identity_matcher", "review_items_by_confidence_band", dimension, value)
        for dimension, raw_item in _as_dict(matcher.get("row_match_coverage")).items():
            item = _as_dict(raw_item)
            add("product_identity_matcher", "row_match_coverage_rows", dimension, item.get("rows"))
            add("product_identity_matcher", "row_match_coverage_absolute_spend", dimension, item.get("absolute_spend_eur"), "EUR")
    sync_identity = _as_dict(report.get("central_identity_sync"))
    outbox = _as_dict(sync_identity.get("outbox"))
    # Validazione granulare mirror del contratto backend/frontend: si
    # esporta solo ciò che è validato e coerente cross-field. Missing o
    # incoerente = cella vuota con nota esplicita, mai 0/false inventati.
    sync_mode = sync_identity.get("mode")
    sync_mode = sync_mode if sync_mode in {"off", "shadow", "on"} else None
    device_id = _csv_uuid(sync_identity.get("device_id"))
    primary_device_id = _csv_uuid(sync_identity.get("primary_device_id"))
    primary_raw = _csv_bool(sync_identity.get("primary_confirmed"))
    primary_local_raw = _csv_bool(sync_identity.get("primary_locally_confirmed"))
    primary_coherent = primary_raw is not None and primary_raw == primary_local_raw \
        and (not primary_raw or (device_id is not None
                                 and device_id == primary_device_id))
    primary_confirmed = primary_raw if primary_coherent else None
    verified_raw = _csv_bool(sync_identity.get("central_primary_verified"))
    mismatch_raw = _csv_bool(sync_identity.get("central_primary_verified_mismatch"))
    verified_at_raw = sync_identity.get("central_primary_verified_at")
    verified_at = _csv_timestamp(verified_at_raw)
    verified_coherent = verified_raw is not None and mismatch_raw is not None and (
        (verified_raw and verified_at is not None and not mismatch_raw
         and primary_confirmed is True)
        or (not verified_raw and verified_at_raw is None))
    sync_mode_invalid = _csv_bool(sync_identity.get("sync_mode_invalid"))
    if sync_mode_invalid and sync_mode != "off":
        sync_mode_invalid = None
    counter_invalid = _csv_bool(sync_identity.get("counter_setting_invalid"))
    activation_raw = _csv_bool(sync_identity.get("activation_blocked"))
    activation_blocked = activation_raw if (
        activation_raw is not None and sync_mode is not None
        and primary_confirmed is not None
        and activation_raw == (sync_mode == "on" and not primary_confirmed)) else None
    economic_raw = sync_identity.get("economic_effect")
    economic_effect = economic_raw if sync_mode is not None and economic_raw == (
        "push_pull_conflicts_c4" if sync_mode == "on" else "none") else None

    outbox_metrics = ("pending", "pushing", "suspended", "acked",
                      "acked_with_conflict", "acked_state_incoherent",
                      "conflict", "dead_letter",
                      "unknown_outcome_assigned", "assigned_unresolved",
                      "min_assigned_shipping_counter",
                      "invalid_shipping_counter_events",
                      "duplicate_shipping_counter_events",
                      "barrier_root_suspended", "recoverable_conflict",
                      "recoverable_cap", "recoverable_backoff",
                      "tombstone_payload_missing", "referente_blocked",
                      "referente_blocked_distinct_products",
                      "invalid_payload_events", "unknown_status",
                      "pending_invalid_timestamp_events",
                      "pushing_invalid_timestamp_events",
                      "suspended_invalid_timestamp_events")
    counts = {metric: _csv_count(outbox.get(metric)) for metric in outbox_metrics}
    min_counter_raw = outbox.get("min_assigned_shipping_counter")
    counts["min_assigned_shipping_counter"] = min_counter_raw if (
        isinstance(min_counter_raw, int) and not isinstance(min_counter_raw, bool)
        and min_counter_raw > 0) else None

    def _sum_counts(*metrics: str) -> int | None:
        values = [counts[metric] for metric in metrics]
        return None if any(value is None for value in values) else sum(values)

    incoherent_counts: set[str] = set()

    def _bound(metric: str, limit: int | None) -> None:
        # Sottoinsieme con totale mancante/incoerente: non verificabile.
        if counts[metric] is not None and (limit is None or counts[metric] > limit):
            incoherent_counts.add(metric)

    _bound("acked_with_conflict", counts["acked"])
    _bound("unknown_outcome_assigned", _sum_counts("pending", "pushing", "suspended"))
    _bound("assigned_unresolved", _sum_counts("pending", "pushing", "suspended"))
    if counts["assigned_unresolved"] is not None \
            and counts["unknown_outcome_assigned"] is not None \
            and counts["assigned_unresolved"] < counts["unknown_outcome_assigned"]:
        incoherent_counts.add("assigned_unresolved")
    assigned_coherent = counts["assigned_unresolved"] is not None \
        and "assigned_unresolved" not in incoherent_counts and (
            (counts["assigned_unresolved"] == 0 and min_counter_raw is None)
            or (counts["assigned_unresolved"] > 0
                and counts["min_assigned_shipping_counter"] is not None))
    if not assigned_coherent:
        incoherent_counts.update({"assigned_unresolved", "min_assigned_shipping_counter"})
    _bound("barrier_root_suspended", counts["suspended"])
    _bound("recoverable_conflict", counts["conflict"])
    _bound("recoverable_cap", counts["recoverable_conflict"])
    _bound("recoverable_backoff", counts["recoverable_conflict"])
    _bound("tombstone_payload_missing", counts["suspended"])
    _bound("invalid_payload_events", _sum_counts(
        "pending", "pushing", "suspended", "acked", "conflict", "dead_letter",
        "unknown_status"))
    non_acked = _sum_counts("pending", "pushing", "suspended", "conflict",
                            "dead_letter", "unknown_status")
    _bound("invalid_shipping_counter_events", non_acked)
    _bound("invalid_shipping_counter_events", counts["invalid_payload_events"])
    if counts["duplicate_shipping_counter_events"] == 1:
        incoherent_counts.add("duplicate_shipping_counter_events")
    _bound("duplicate_shipping_counter_events",
           _sum_counts("pending", "pushing", "suspended"))
    for status in ("pending", "pushing", "suspended"):
        _bound(f"{status}_invalid_timestamp_events", counts[status])

    entity_keys = {"product", "alias", "relationship", "decision", "config",
                   "tracking", "row_assertion", "unknown"}
    by_entity_valid: dict[str, dict[str, int] | None] = {}
    for status in ("pending", "pushing", "suspended", "conflict", "dead_letter"):
        raw_map = outbox.get(f"{status}_by_entity")
        valid_map = raw_map if isinstance(raw_map, dict) \
            and set(raw_map) <= entity_keys \
            and all(_csv_count(value, positive=True) is not None
                    for value in raw_map.values()) \
            and counts[status] is not None \
            and sum(raw_map.values()) == counts[status] else None
        by_entity_valid[status] = valid_map
    referente_bound = None
    if all(by_entity_valid[status] is not None
           for status in ("pending", "pushing", "suspended")):
        referente_bound = sum(
            (by_entity_valid[status].get("product", 0)
             + by_entity_valid[status].get("config", 0)
             + by_entity_valid[status].get("tracking", 0)
             + 2 * by_entity_valid[status].get("relationship", 0))
            for status in ("pending", "pushing", "suspended"))
    referente_coherent = counts["referente_blocked"] is not None \
        and counts["referente_blocked"] == counts["referente_blocked_distinct_products"] \
        and referente_bound is not None \
        and counts["referente_blocked"] <= referente_bound
    if not referente_coherent:
        incoherent_counts.update(
            {"referente_blocked", "referente_blocked_distinct_products"})

    device_mismatch = _csv_count(sync_identity.get("device_mismatch_events"))
    if device_mismatch is not None and (
            (device_id is None and device_mismatch != 0)
            or non_acked is None or device_mismatch > non_acked):
        device_mismatch = None
    row_assertions = _csv_count(sync_identity.get("row_assertions_suspended_until_c6"))
    if row_assertions and sync_mode != "on":
        row_assertions = None

    def _basis_note(value: Any, fallback: str) -> str:
        text = _csv_bounded_text(value, 400)
        return text if text is not None else fallback

    # Sezione sempre dichiarata: missing = vuoto, mai zero inventato.
    add("central_identity_sync", "mode", "", sync_mode,
        note="off legacy; shadow dry-run; on solo primario" if sync_mode
        else "dato mancante/incoerente mode, non zero")
    contract = sync_identity.get("contract_version")
    add("central_identity_sync", "contract_version", "",
        contract if contract == "identity-sync-v1" else None)
    add("central_identity_sync", "device_id", "", device_id,
        note="device che ha prodotto export")
    device_name = _csv_bounded_text(sync_identity.get("device_name"), 120) \
        if device_id is not None else None
    add("central_identity_sync", "device_name", "", device_name)
    add("central_identity_sync", "primary_device_id", "", primary_device_id)
    add("central_identity_sync", "primary_confirmed", "", primary_confirmed,
        note="conferma locale: device_id = primary_device_id e conferma by/at valida; by/at non esportati"
        if primary_coherent else "dato incoerente/mancante primary_confirmed, non zero")
    add("central_identity_sync", "primary_locally_confirmed", "",
        primary_local_raw if primary_coherent else None,
        note="stessa base di primary_confirmed" if primary_coherent
        else "dato incoerente/mancante primary_confirmed, non zero")
    verified_note = "verifica centrale registrata localmente" if verified_coherent \
        else "dato incoerente/mancante verified, non zero"
    add("central_identity_sync", "central_primary_verified", "",
        verified_raw if verified_coherent else None, note=verified_note)
    add("central_identity_sync", "central_primary_verified_at", "",
        verified_at if verified_coherent else None, note=verified_note)
    add("central_identity_sync", "central_primary_verified_mismatch", "",
        mismatch_raw if verified_coherent else None,
        note="evidenza verified incoerente; missing non zero" if verified_coherent
        else "dato incoerente/mancante verified, non zero")
    add("central_identity_sync", "sync_mode_invalid", "", sync_mode_invalid,
        note="setting mode non valido letto off; missing non zero")
    add("central_identity_sync", "counter_setting_invalid", "", counter_invalid,
        note="setting counter non numerico; missing non zero")
    add("central_identity_sync", "device_mismatch_events", "", device_mismatch,
        note=_basis_note(sync_identity.get("device_mismatch_basis"),
                         "eventi non ackati altro device"))
    add("central_identity_sync", "device_secret_configured", "",
        _csv_bool(sync_identity.get("device_secret_configured")),
        note="valore mai esportato")
    identity_model = sync_identity.get("device_identity_model")
    add("central_identity_sync", "device_identity_model", "",
        identity_model if identity_model == "owner_actor_plus_device_secret" else None)
    add("central_identity_sync", "acked_decisions_missing_local", "",
        _csv_count(sync_identity.get("acked_decisions_missing_local")))
    legacy_basis = _as_dict(sync_identity.get("legacy_unresolved_basis"))
    legacy_unresolved = sync_identity.get("legacy_unresolved")
    if not isinstance(legacy_unresolved, dict):
        add("central_identity_sync", "legacy_unresolved", "", None,
            note="dato mancante/non valido, non zero")
    else:
        for key in ("product_configs", "product_tracking", "product_groups"):
            add("central_identity_sync", "legacy_unresolved", key,
                _csv_count(legacy_unresolved.get(key)),
                note=_basis_note(legacy_basis.get(key),
                                 "dato mancante/non valido, non zero"))
    legacy_invalid = sync_identity.get("legacy_invalid")
    for key in ("product_configs", "product_tracking", "product_groups"):
        add("central_identity_sync", "legacy_invalid", key,
            _csv_count(legacy_invalid.get(key))
            if isinstance(legacy_invalid, dict) else None,
            note="JSON legacy corrotto/non valido dichiarato, non zero")
    add("central_identity_sync", "activation_blocked", "", activation_blocked,
        note="true solo se mode on e primario non confermato"
        if activation_blocked is not None
        else "dato incoerente/mancante activation_blocked, non zero")
    add("central_identity_sync", "row_assertions_suspended_until_c6", "",
        row_assertions,
        note=_basis_note(sync_identity.get("row_assertions_basis"), ""))
    add("central_identity_sync", "economic_effect", "", economic_effect)
    preparatory = sync_identity.get("preparatory_until")
    add("central_identity_sync", "preparatory_until", "",
        preparatory if preparatory == "G1" else None)
    pull_applied = sync_identity.get("pull_applied")
    add("central_identity_sync", "pull_applied", "",
        True if pull_applied is True else None,
        note="C3: pull applicato con cursore e inbox" if pull_applied is True
        else "dato incoerente/mancante pull_applied, non zero")
    pull_block = sync_identity.get("pull")
    pull_inbox = pull_block.get("inbox") if isinstance(pull_block, dict) else None
    add("central_identity_sync", "pull_cursor", "",
        _csv_count(pull_block.get("cursor")) if isinstance(pull_block, dict) else None)
    for metric in ("applied", "duplicate", "skipped_own", "conflict"):
        add("central_identity_sync", "pull_inbox", metric,
            _csv_count(pull_inbox.get(metric)) if isinstance(pull_inbox, dict) else None,
            note="change centrali registrati in inbox C3; conflict = fail-closed, risoluzione C4"
            if metric == "conflict" else None)
    add("central_identity_sync", "uuid_map_entries", "",
        _csv_count(pull_block.get("uuid_map_entries")) if isinstance(pull_block, dict) else None)
    conflicts_block = sync_identity.get("conflicts")
    for metric in ("open", "proposed", "resolved", "dismissed"):
        add("central_identity_sync", "conflicts", metric,
            _csv_count(conflicts_block.get(metric)) if isinstance(conflicts_block, dict) else None,
            note="coda conflitti C4: risoluzione solo umana con anteprima, mai automatica"
            if metric == "open" else None)
    bootstrap_block = sync_identity.get("bootstrap")
    bootstrap_load = bootstrap_block.get("load") if isinstance(bootstrap_block, dict) else None
    bootstrap_backup = bootstrap_block.get("backup") if isinstance(bootstrap_block, dict) else None
    bootstrap_proposals = bootstrap_block.get("proposals") if isinstance(bootstrap_block, dict) else None
    add("central_identity_sync", "bootstrap_primary_selected", "",
        bootstrap_block.get("primary_selected") if isinstance(bootstrap_block, dict) else None,
        note="bootstrap C5: scelta primario mai automatica (D1)")
    add("central_identity_sync", "bootstrap_backup_verified", "",
        bootstrap_backup.get("verified") if isinstance(bootstrap_backup, dict) else None,
        note="backup SQLite verificato (integrità) richiesto prima di caricamento/mappe C5")
    add("central_identity_sync", "bootstrap_load_status", "",
        _csv_bounded_text(bootstrap_load.get("status"), 40)
        if isinstance(bootstrap_load, dict) else None,
        note="caricamento primario riprendibile da checkpoint outbox C2; gate G2 futuro")
    for metric in ("total_events", "acked", "pending", "blocked"):
        add("central_identity_sync", "bootstrap_load", metric,
            _csv_count(bootstrap_load.get(metric)) if isinstance(bootstrap_load, dict) else None)
    for metric in ("proposed", "applied", "rejected", "conflict"):
        add("central_identity_sync", "bootstrap_proposals", metric,
            _csv_count(bootstrap_proposals.get(metric)) if isinstance(bootstrap_proposals, dict) else None,
            note="mappe UUID C5: solo proposte con anteprima e approvazione umana, mai fusioni automatiche"
            if metric == "proposed" else None)
    add("central_identity_sync", "note", "",
        _csv_bounded_text(sync_identity.get("note"), 500))
    for metric in outbox_metrics:
        note = ("sottoinsieme di acked" if metric == "acked_with_conflict" else
                _basis_note(outbox.get("acked_state_incoherent_basis"),
                            "righe state grezze ack-like incoerenti; non sottoinsieme outbox")
                if metric == "acked_state_incoherent" else
                "sottoinsieme pending+pushing+suspended con counter assegnato esito ignoto"
                if metric == "unknown_outcome_assigned"
                else "sottoinsieme pending+pushing+suspended con shipping assegnato; minimo fa barriera"
                if metric in {"assigned_unresolved", "min_assigned_shipping_counter"}
                else "sottoinsieme conflict recuperabile controparte mancante"
                if metric == "recoverable_conflict"
                else "sottoinsieme suspended tombstone senza payload"
                if metric == "tombstone_payload_missing"
                else _basis_note(outbox.get("referente_blocked_basis"),
                                 "prodotti distinti senza referente")
                if metric in {"referente_blocked",
                              "referente_blocked_distinct_products"}
                else _basis_note(outbox.get("invalid_payload_events_basis"),
                                 "eventi con payload/UUID locale invalido")
                if metric == "invalid_payload_events"
                else "stati outbox non noti" if metric == "unknown_status"
                else "conteggio outbox per stato")
        metric_value = counts[metric]
        if metric in incoherent_counts:
            metric_value = None
            note = f"dato incoerente {metric}, non zero"
        elif metric == "min_assigned_shipping_counter" \
                and counts["assigned_unresolved"] == 0:
            metric_value = None  # null dichiarato: nessun counter assegnato
        add("central_identity_sync", f"outbox_{metric}", "", metric_value, note=note)
    for status in ("pending", "pushing", "suspended", "conflict", "dead_letter"):
        valid_map = by_entity_valid[status]
        if valid_map is None:
            add("central_identity_sync", f"outbox_{status}_by_entity", "", None,
                note=f"dato mancante/incoerente, non zero; sottoinsieme di outbox_{status}")
        elif not valid_map:
            add("central_identity_sync", f"outbox_{status}_by_entity", "", 0,
                note=f"sottoinsieme di outbox_{status}; mappa vuota con totale zero dichiarato")
        else:
            for entity in sorted(valid_map):
                add("central_identity_sync", f"outbox_{status}_by_entity", entity,
                    valid_map[entity], note=f"sottoinsieme di outbox_{status}")
    error_codes_raw = outbox.get("error_codes")
    error_total = _sum_counts("conflict", "dead_letter", "suspended")
    error_codes = None
    if isinstance(error_codes_raw, dict) and error_total is not None \
            and all(_csv_known_code(code) is not None
                    and _csv_count(value, positive=True) is not None
                    for code, value in error_codes_raw.items()) \
            and sum(error_codes_raw.values()) == error_total:
        error_codes = {}
        for code, value in error_codes_raw.items():
            bucket = _csv_known_code(code)
            error_codes[bucket] = error_codes.get(bucket, 0) + value
    if error_codes is None:
        add("central_identity_sync", "outbox_error_codes", "", None,
            note="dato mancante/incoerente, non zero; base conflict+dead_letter+suspended")
    elif not error_codes:
        add("central_identity_sync", "outbox_error_codes", "", 0,
            note="base conflict+dead_letter+suspended; mappa vuota con totale zero dichiarato")
    else:
        for code in sorted(error_codes):
            add("central_identity_sync", "outbox_error_codes", code,
                error_codes[code], note="base conflict+dead_letter+suspended")
    for status in ("pending", "pushing", "suspended"):
        total = counts[status]
        invalid_ts = counts[f"{status}_invalid_timestamp_events"]
        oldest_value = _csv_timestamp(outbox.get(f"oldest_{status}_at"))
        oldest_raw = outbox.get(f"oldest_{status}_at")
        coherent = total is not None and invalid_ts is not None \
            and f"{status}_invalid_timestamp_events" not in incoherent_counts and (
                (total == 0 and oldest_raw is None and invalid_ts == 0)
                or (total > 0 and invalid_ts == total and oldest_raw is None)
                or (total > 0 and invalid_ts < total and oldest_value is not None))
        add("central_identity_sync", f"oldest_{status}_at", "",
            oldest_value if coherent else None,
            note=("oldest valido; null con invalid=total significa nessun "
                  "timestamp valido dichiarato" if coherent
                  else "dato incoerente oldest/invalid timestamp, non zero"))
    last_push = sync_identity.get("last_push")
    if not isinstance(last_push, dict):
        add("central_identity_sync", "last_push_at", "", None,
            note="ultimo push mancante/non valido, non zero")
    else:
        push_count_keys = ("accepted", "duplicate", "conflict", "rejected",
                           "conflict_opened")
        push_counts = {key: _csv_count(last_push.get(key)) for key in push_count_keys}
        push_keys_ok = set(last_push) <= {"at", "ok", "code", *push_count_keys}
        if "code" in last_push:
            push_coherent = push_keys_ok \
                and _csv_timestamp(last_push.get("at")) is not None \
                and last_push.get("ok") is False \
                and _csv_known_code(last_push.get("code")) is not None \
                and not any(key in last_push for key in push_count_keys)
        else:
            push_coherent = push_keys_ok \
                and _csv_timestamp(last_push.get("at")) is not None \
                and isinstance(last_push.get("ok"), bool) \
                and all(value is not None for value in push_counts.values()) \
                and push_counts["conflict_opened"] <= push_counts["accepted"] \
                + push_counts["duplicate"] + push_counts["conflict"] \
                and last_push.get("ok") == (
                    push_counts["conflict"] == 0 and push_counts["rejected"] == 0
                    and push_counts["conflict_opened"] == 0)
        for key in ("at", "ok", "code", *push_count_keys):
            value = last_push.get(key) if push_coherent else None
            if key in push_count_keys:
                value = _csv_count(value)
            elif key == "at":
                value = _csv_timestamp(value)
            elif key == "code":
                value = _csv_known_code(value)
            elif key == "ok" and not isinstance(value, bool):
                value = None
            add("central_identity_sync", f"last_push_{key}", "", value,
                note=("ultimo push registrato localmente; missing non zero"
                      if push_coherent else "dato incoerente last_push, non zero"))
    last_shadow = sync_identity.get("last_shadow")
    if not isinstance(last_shadow, dict):
        add("central_identity_sync", "last_shadow_at", "", None,
            note="ultimo shadow mancante/non valido, non zero")
        add("central_identity_sync", "last_shadow_codes", "", None,
            note="ultimo shadow mancante/non valido, non zero")
    else:
        shadow_count_keys = ("accepted", "duplicate", "conflict", "rejected",
                             "events", "events_checked", "batches",
                             "batches_completed", "skipped_suspended",
                             "skipped_actor_mismatch", "skipped_dependency",
                             "skipped_acked_identical", "skipped_limit",
                             "conflict_opened")
        shadow_counts = {key: _csv_count(last_shadow.get(key))
                         for key in shadow_count_keys}
        shadow_codes_raw_input = last_shadow.get("codes")
        shadow_codes_raw = None
        if isinstance(shadow_codes_raw_input, dict) and all(
                _csv_known_code(code) is not None
                and _csv_count(value, positive=True) is not None
                for code, value in shadow_codes_raw_input.items()):
            shadow_codes_raw = {}
            for code, value in shadow_codes_raw_input.items():
                bucket = _csv_known_code(code)
                shadow_codes_raw[bucket] = shadow_codes_raw.get(bucket, 0) + value
        shadow_error = last_shadow.get("error_code")
        outcomes = sum(shadow_counts[key] or 0 for key in
                       ("accepted", "duplicate", "conflict", "rejected"))
        codes_ok = isinstance(shadow_codes_raw, dict) and all(
            _csv_known_code(code) is not None
            and _csv_count(value, positive=True) is not None
            for code, value in shadow_codes_raw.items()) \
            and sum(shadow_codes_raw.values()) == outcomes
        if codes_ok:
            accepted_codes = sum(shadow_codes_raw.get(code, 0) for code in (
                "accepted", "valid_dry_run", "accepted_existing_content",
                "accepted_duplicate_candidate"))
            duplicate_codes = sum(shadow_codes_raw.get(code, 0) for code in (
                "duplicate", "duplicate_event", "duplicate_content",
                "duplicate_decision", "duplicate_row_assertion",
                "duplicate_idempotency_key"))
            conflict_codes = sum(
                value for code, value in shadow_codes_raw.items()
                if code.endswith(("_divergent", "_missing", "_incoherent",
                                  "_semantic"))
                or code in {"duplicate_product_candidate", "supplier_key_weak",
                            "identity_state_downgrade"})
            codes_ok = accepted_codes == shadow_counts["accepted"] \
                and duplicate_codes == shadow_counts["duplicate"] \
                and conflict_codes <= (shadow_counts["conflict"] or 0) \
                + (shadow_counts["rejected"] or 0)
        shadow_coherent = codes_ok \
            and set(last_shadow) == {"at", "ok", "blocked", "incomplete", "mode",
                                     "dry_run", "persisted", "error_code",
                                     "codes", *shadow_count_keys} \
            and _csv_timestamp(last_shadow.get("at")) is not None \
            and all(isinstance(last_shadow.get(key), bool)
                    for key in ("ok", "blocked", "incomplete")) \
            and last_shadow.get("mode") == "shadow" \
            and last_shadow.get("dry_run") is True \
            and last_shadow.get("persisted") is False \
            and all(value is not None for value in shadow_counts.values()) \
            and (shadow_error is None
                 or _csv_known_code(shadow_error) is not None) \
            and (not last_shadow["blocked"] or shadow_error is not None) \
            and (shadow_error is None or last_shadow["blocked"]) \
            and outcomes == shadow_counts["events_checked"] \
            and shadow_counts["events_checked"] <= shadow_counts["events"] \
            and shadow_counts["skipped_limit"] <= shadow_counts["events"] \
            - shadow_counts["events_checked"] \
            and shadow_counts["batches_completed"] <= shadow_counts["batches"] \
            and shadow_counts["batches"] <= 100 \
            and (shadow_counts["events"] > 0) == (shadow_counts["batches"] > 0) \
            and ((shadow_counts["events_checked"] > 0)
                 == (shadow_counts["batches_completed"] > 0)) \
            and shadow_counts["conflict_opened"] <= shadow_counts["accepted"] \
            + shadow_counts["duplicate"] + shadow_counts["conflict"] \
            and last_shadow["incomplete"] == bool(
                last_shadow["blocked"] or shadow_counts["skipped_limit"]
                or shadow_counts["events_checked"] < shadow_counts["events"]
                or shadow_counts["batches_completed"] < shadow_counts["batches"]) \
            and last_shadow["ok"] == (
                not last_shadow["blocked"] and not last_shadow["incomplete"]
                and not shadow_counts["conflict"]
                and not shadow_counts["rejected"]
                and not shadow_counts["conflict_opened"])
        for key in ("at", "ok", "blocked", "incomplete", "mode", "dry_run",
                    "persisted", "error_code", "accepted", "duplicate",
                    "conflict", "rejected", "events", "events_checked", "batches",
                    "batches_completed", "skipped_suspended", "skipped_actor_mismatch",
                    "skipped_dependency", "skipped_acked_identical", "skipped_limit",
                    "conflict_opened"):
            value = last_shadow.get(key) if shadow_coherent else None
            if key in shadow_count_keys:
                value = _csv_count(value)
            elif key == "at":
                value = _csv_timestamp(value)
            elif key == "error_code":
                value = _csv_known_code(value)
            elif key in {"ok", "blocked", "incomplete", "dry_run", "persisted"} \
                    and not isinstance(value, bool):
                value = None
            add("central_identity_sync", f"last_shadow_{key}", "", value,
                note=("ultimo shadow dry-run registrato localmente; missing non zero"
                      if shadow_coherent else "dato incoerente last_shadow, non zero"))
        if not shadow_coherent:
            add("central_identity_sync", "last_shadow_codes", "", None,
                note="dato incoerente last_shadow, non zero")
        elif not shadow_codes_raw:
            add("central_identity_sync", "last_shadow_codes", "", 0,
                note="codici outcome ultimo shadow; mappa vuota con outcome zero dichiarato")
        else:
            for code in sorted(shadow_codes_raw):
                add("central_identity_sync", "last_shadow_codes", code,
                    shadow_codes_raw[code], note="codici outcome ultimo shadow")
    coverage_identity = _as_dict(report.get("product_identity_coverage"))
    if coverage_identity:
        coverage_mode = coverage_identity.get("mode")
        coverage_note = (
            "anteprima se identità attivata; numeri economici legacy invariati"
            if coverage_mode == "off"
            else "anteprima shadow; numeri economici legacy invariati"
            if coverage_mode == "shadow"
            else "identità attiva applicata"
        )
        for metric in (
            "mode", "economic_effect", "applied", "total_rows", "total_absolute_spend_eur",
            "included_rows", "included_absolute_spend_eur", "confirmed_rows", "auto_high_rows",
            "suggested_rows", "proposed_rows",
            "would_include_rows", "would_include_absolute_spend_eur",
            "would_exclude_rows", "would_exclude_absolute_spend_eur",
            "legacy_included_rows", "legacy_included_absolute_spend_eur",
            "coverage_basis", "excluded_are_preview",
            "reliable_percent_rows", "reliable_percent_spend", "excluded_rows",
            "excluded_absolute_spend_eur", "configs", "tracking",
        ):
            add(
                "product_identity_coverage", metric, "", coverage_identity.get(metric),
                "%" if "percent" in metric else "EUR" if metric.endswith("_eur") else "",
                coverage_note if metric.startswith(("included", "excluded", "confirmed", "auto_high", "reliable")) else "",
            )
        for raw_item in _as_list(coverage_identity.get("by_state")):
            item = _as_dict(raw_item)
            dimension = item.get("state")
            for metric in ("rows", "percent_rows", "spend_eur", "absolute_spend_eur", "percent_spend"):
                add("product_identity_coverage", f"by_state_{metric}", dimension, item.get(metric), "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
        for raw_item in _as_list(coverage_identity.get("excluded")):
            item = _as_dict(raw_item)
            add("product_identity_coverage", "excluded_rows", item.get("reason"), item.get("rows"))
            add("product_identity_coverage", "excluded_absolute_spend", item.get("reason"), item.get("absolute_spend_eur"), "EUR")
        aliases_identity = _as_dict(coverage_identity.get("aliases"))
        for metric in (
            "total", "with_supplier_code", "conflicts", "supplier_code_conflicts",
            "rejected_conflicts", "supplier_code_rejected_conflicts",
            "valid", "valid_confirmed", "valid_suggested", "invalid",
            "invalid_status", "expired", "future", "future_and_expired",
            "expired_all_statuses", "future_all_statuses",
            "future_and_expired_all_statuses", "rejected_superseded",
        ):
            add("product_identity_coverage", f"aliases_{metric}", "", aliases_identity.get(metric))
        for dimension, value in _as_dict(aliases_identity.get("by_status")).items():
            add("product_identity_coverage", "aliases_by_status", dimension, value)
        for dimension, value in _as_dict(aliases_identity.get("by_scope")).items():
            add("product_identity_coverage", "aliases_by_scope", dimension, value)
        for dimension, value in _as_dict(aliases_identity.get("by_validity_state")).items():
            add("product_identity_coverage", "aliases_by_validity_state", dimension, value)
        for dimension, value in _as_dict(aliases_identity.get("by_status_and_validity")).items():
            add("product_identity_coverage", "aliases_by_status_and_validity", dimension, value)
        decisions_identity = _as_dict(coverage_identity.get("decisions"))
        for metric in (
            "total", "human", "automatic", "unknown_actor", "undo",
            "undo_automatic", "undo_human_or_unknown", "undo_is_subset",
        ):
            add(
                "product_identity_coverage", f"decisions_{metric}", "",
                decisions_identity.get(metric), "",
                "undo è sottoinsieme di umane/automatiche, non da sommare" if metric.startswith("undo") else "",
            )
        for dimension, value in _as_dict(decisions_identity.get("by_actor")).items():
            add("product_identity_coverage", "decisions_by_actor", dimension, value)
        for dimension, value in _as_dict(_as_dict(coverage_identity.get("products")).get("by_status")).items():
            add("product_identity_coverage", "products_by_status", dimension, value)
        for dimension, value in _as_dict(_as_dict(coverage_identity.get("products")).get("by_identity_state")).items():
            add("product_identity_coverage", "products_by_identity_state", dimension, value)
        review_identity = _as_dict(coverage_identity.get("review_items"))
        for metric in ("total", "open_rows", "open_spend_eur"):
            add("product_identity_coverage", f"review_{metric}", "", review_identity.get(metric), "EUR" if metric.endswith("_eur") else "")
        for dimension, value in _as_dict(review_identity.get("by_status")).items():
            add("product_identity_coverage", "review_by_status", dimension, value)
        code_coverage = _as_dict(coverage_identity.get("supplier_code_coverage"))
        for metric in ("rows_with_code", "total_rows", "percent_rows"):
            add("product_identity_coverage", f"supplier_code_{metric}", "", code_coverage.get(metric), "%" if metric.startswith("percent") else "")
    for key, value in _as_dict(report.get("descriptions")).items():
        add("descriptions", key, "", value)
    for key, value in _as_dict(report.get("aliases")).items():
        key = str(key)
        add("aliases", key, "", value, "%" if key.endswith("_percent") else "")

    normalized = _as_dict(report.get("normalized_prices"))
    for key in ("stored_present", "stored_missing_or_zero", "stored_negative"):
        for metric, value in _as_dict(normalized.get(key)).items():
            metric = str(metric)
            add("normalized_prices", metric, key, value, "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
    for raw_item in _as_list(normalized.get("by_stored_unit")):
        item = _as_dict(raw_item)
        add("normalized_prices", "rows_by_stored_unit", item.get("unit"), item.get("rows"))
    for raw_item in _as_list(normalized.get("recalculated_basis")):
        item = _as_dict(raw_item)
        add("normalized_prices", "rows_by_recalculated_basis", item.get("basis"), item.get("rows"))
    for raw_item in _as_list(normalized.get("classification")):
        item = _as_dict(raw_item)
        dimension = item.get("classification")
        add("normalized_prices", "classification_rows", dimension, item.get("rows"))
        add("normalized_prices", "classification_percent_rows", dimension, item.get("percent_rows"), "%")
        add("normalized_prices", "classification_absolute_spend", dimension, item.get("absolute_spend_eur"), "EUR")
        add("normalized_prices", "classification_percent_spend", dimension, item.get("percent_spend"), "%")

    for raw_item in _as_list(normalized.get("row_confidence")):
        item = _as_dict(raw_item)
        add("normalized_prices", "row_confidence_rows", item.get("band"), item.get("rows"))
        add("normalized_prices", "row_confidence_percent_rows", item.get("band"), item.get("percent_rows"), "%")
    add("normalized_prices", "note", "", normalized.get("note"))

    row_policies = _as_dict(report.get("row_policies"))
    for raw_item in _as_list(row_policies.get("statuses")):
        item = _as_dict(raw_item)
        dimension = item.get("status")
        for metric in ("rows", "percent_rows", "spend_eur", "absolute_spend_eur", "percent_spend", "manually_reviewed_rows"):
            add("row_policies", metric, dimension, item.get(metric), "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
    for raw_item in _as_list(row_policies.get("reasons")):
        item = _as_dict(raw_item)
        dimension = f"{item.get('status')} | {item.get('reason')}"
        add("row_policies", "reason_rows", dimension, item.get("rows"))
        add("row_policies", "reason_absolute_spend", dimension, item.get("absolute_spend_eur"), "EUR")

    invoices = _as_dict(report.get("invoices"))
    add("invoices", "total_invoices", "", invoices.get("total_invoices"))
    add("invoices", "without_rows", "", invoices.get("without_rows"))
    add("invoices", "with_rows", "", invoices.get("with_rows"))
    attention = _as_dict(invoices.get("attention"))
    for metric in (
        "distinct_invoices_to_verify",
        "invoice_quality_invoices",
        "suspected_duplicate_invoices",
    ):
        if metric in attention:
            add("invoices_attention", metric, "", attention.get(metric), "",
                attention.get("definition") if isinstance(attention.get("definition"), str) else "")
    add(
        "invoice_reconciliation",
        "examples_truncated",
        "",
        _as_dict(invoices.get("reconciliation")).get("examples_truncated"),
    )
    reconciliation = _as_dict(invoices.get("reconciliation"))
    for check, item in reconciliation.items():
        if not isinstance(item, dict):
            continue
        for metric, value in item.items():
            metric = str(metric)
            add("invoice_reconciliation", metric, check, value, "EUR" if metric.endswith("_eur") else "")
    for raw_item in _as_list(reconciliation.get("examples_outside_tolerance")):
        item = _as_dict(raw_item)
        dimension = f"{item.get('supplier')} | {item.get('invoice_number')} | {item.get('invoice_date')}"
        add("invoice_reconciliation_examples", item.get("check"), dimension, item.get("difference_eur"), "EUR", f"invoice_id={item.get('invoice_id')}; rows={item.get('rows')}")

    coverage = _as_dict(report.get("coverage"))
    for section, items, dimension_key in (
        ("coverage_by_year", _as_list(coverage.get("by_year")), "year"),
        ("coverage_by_period", _as_list(coverage.get("by_period")), "period"),
        ("coverage_by_supplier", _as_list(coverage.get("by_supplier")), "supplier"),
        ("coverage_by_hotel_destination", _as_list(coverage.get("by_hotel_destination")), "hotel"),
    ):
        for raw_item in items:
            item = _as_dict(raw_item)
            dimension = item.get(dimension_key)
            for metric, value in item.items():
                metric = str(metric)
                if metric == dimension_key:
                    continue
                add(section, metric, dimension, value, "EUR" if metric.endswith("_eur") else "")
    add("coverage", "suppliers_total", "", coverage.get("suppliers_total"))
    add("coverage", "suppliers_truncated", "", coverage.get("suppliers_truncated"))

    alerts = _as_dict(report.get("alerts"))
    for key in ("total", "unread", "unresolved"):
        add("alerts", key, "", alerts.get(key))
    for raw_item in _as_list(alerts.get("groups")):
        item = _as_dict(raw_item)
        dimension = f"{item.get('kind')} | {item.get('severity')} | read={item.get('is_read')} | resolved={item.get('resolved')}"
        add("alerts", "group_count", dimension, item.get("count"))

    duplicates = _as_dict(report.get("suspected_duplicates"))
    duplicate_note = duplicates.get("note") if isinstance(duplicates.get("note"), str) else ""
    for key in ("same_file_hash", "same_supplier_number_date_total"):
        item = _as_dict(duplicates.get(key))
        add("suspected_duplicates", "groups", key, item.get("groups"), "", duplicate_note)
        add("suspected_duplicates", "invoices_involved", key, item.get("invoices_involved"), "", duplicate_note)
        add("suspected_duplicates", "examples_truncated", key, item.get("examples_truncated"), "", duplicate_note)
        for raw_example in _as_list(item.get("examples")):
            example = _as_dict(raw_example)
            dimension = f"{example.get('supplier')} | {example.get('invoice_number')} | {example.get('invoice_date')}"
            add("suspected_duplicate_examples", key, dimension, example.get("total_eur"), "EUR", f"invoice_id={example.get('invoice_id')}")

    # BOM UTF-8: Excel-IT riconosce accenti e delimitatore ; senza import guidato.
    return "\ufeff" + output.getvalue()
