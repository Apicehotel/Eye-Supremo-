"""Diagnostica locale e in sola lettura della qualità dei dati Eye Supremo.

Il report fotografa l'archivio SQLite senza correggerlo: non esegue commit,
migrazioni o scritture e non contatta servizi esterni. Le definizioni sono
incluse nella risposta, così numeri ed export restano interpretabili anche
fuori dall'interfaccia.
"""
from __future__ import annotations

import csv
import re
import heapq
import io
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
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


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "|", "%")
_CSV_NUMERIC_STRING = re.compile(r"^[+-]?(?:\d+(?:[.,]\d*)?|[.,]\d+)$")


def _csv_value(value: Any) -> Any:
    """Valore sicuro per Excel-IT: decimali con virgola e niente formule da testo.

    I numeri veri (anche negativi) restano numeri. Solo le stringhe che,
    dopo spazi/tab iniziali, iniziano con un prefisso da formula vengono
    prefissate con apostrofo, che Excel/LibreOffice trattano come testo.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value, "f").replace(".", ",")
    if isinstance(value, float):
        return format(Decimal(str(value)), "f").replace(".", ",")
    if isinstance(value, str):
        # Prefissi invisibili (NBSP, BOM, zero-width, VT/FF, spazi
        # Unicode) non devono nascondere una formula a Excel.
        invisible = (
            " \t\r\n\x0b\x0c\xa0\u1680\u2000\u2001\u2002\u2003"
            "\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u202f"
            "\u205f\u3000\ufeff\u200b\u200c\u200d\u2060\u00ad"
        )
        stripped = value.strip(invisible)
        # Negativi/positivi stringa numerici restano numeri coerenti
        # (decimali con virgola), non testo con apostrofo.
        if _CSV_NUMERIC_STRING.match(stripped):
            return stripped.replace(".", ",").lstrip("+")
        stripped = value.lstrip(invisible)
        if stripped.startswith(_CSV_FORMULA_PREFIXES):
            return "'" + value
    return value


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

    add("report", "generated_at", "", report.get("generated_at"))
    add("report", "duration_ms", "", report.get("duration_ms"), "ms")
    add("report", "read_only", "", report.get("read_only"))
    add("report", "source", "", report.get("source"))
    for key, value in report.get("definitions", {}).items():
        unit = "EUR" if key.endswith("_eur") else ""
        add("definitions", key, "", value, unit)
    for key, value in report["summary"].items():
        add("summary", key, "", value, "EUR" if key.endswith("_eur") else "")

    identity = report["product_identity"]
    for key in ("with_product_id", "without_product_id"):
        item = identity[key]
        for metric in ("rows", "percent_rows", "spend_eur", "absolute_spend_eur", "percent_spend"):
            add("product_identity", metric, key, item[metric], "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
    foundation = report.get("product_identity_foundation", {})
    if foundation:
        add("product_identity_foundation", "mode", "", foundation.get("mode"))
        add("product_identity_foundation", "products_total", "", foundation.get("products", {}).get("total"))
        add("product_identity_foundation", "products_without_uuid", "", foundation.get("products", {}).get("without_uuid"))
        add("product_identity_foundation", "aliases_total", "", foundation.get("aliases", {}).get("total"))
        add("product_identity_foundation", "aliases_with_supplier_code", "", foundation.get("aliases", {}).get("with_supplier_code"))
        add("product_identity_foundation", "invoice_rows_with_supplier_code", "", foundation.get("invoice_rows_with_supplier_code"))
        add("product_identity_foundation", "row_matches_total", "", foundation.get("row_matches", {}).get("total"))
        add("product_identity_foundation", "decisions", "", foundation.get("decisions"))
        add("product_identity_foundation", "configs", "", foundation.get("configs"))
        add("product_identity_foundation", "tracking", "", foundation.get("tracking"))
        for dimension, value in foundation.get("last_import", {}).get("unresolved_counts", {}).items():
            add("product_identity_foundation", "unresolved", dimension, value)
        for error in foundation.get("last_import", {}).get("errors", []):
            add("product_identity_foundation", "import_error", "", error)
    matcher = report.get("product_identity_matcher", {})
    if matcher:
        add("product_identity_matcher", "mode", "", matcher.get("mode"))
        add("product_identity_matcher", "algorithm_version", "", matcher.get("algorithm_version"))
        add("product_identity_matcher", "matcher_aliases_suggested", "", matcher.get("matcher_aliases_suggested"))
        review = matcher.get("review_items", {})
        add("product_identity_matcher", "review_items_total", "", review.get("total"))
        add("product_identity_matcher", "review_items_open_impact_rows", "", review.get("open_impact_rows"))
        add("product_identity_matcher", "review_items_open_impact_spend", "", review.get("open_impact_spend_eur"), "EUR")
        for dimension, value in review.get("by_status", {}).items():
            add("product_identity_matcher", "review_items_by_status", dimension, value)
        for dimension, value in review.get("by_case_type", {}).items():
            add("product_identity_matcher", "review_items_by_case_type", dimension, value)
        for dimension, value in review.get("by_confidence_band", {}).items():
            add("product_identity_matcher", "review_items_by_confidence_band", dimension, value)
        for dimension, item in matcher.get("row_match_coverage", {}).items():
            add("product_identity_matcher", "row_match_coverage_rows", dimension, item.get("rows"))
            add("product_identity_matcher", "row_match_coverage_absolute_spend", dimension, item.get("absolute_spend_eur"), "EUR")
    coverage_identity = report.get("product_identity_coverage", {})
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
        for item in coverage_identity.get("by_state", []):
            dimension = item.get("state")
            for metric in ("rows", "percent_rows", "spend_eur", "absolute_spend_eur", "percent_spend"):
                add("product_identity_coverage", f"by_state_{metric}", dimension, item.get(metric), "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
        for item in coverage_identity.get("excluded", []):
            add("product_identity_coverage", "excluded_rows", item.get("reason"), item.get("rows"))
            add("product_identity_coverage", "excluded_absolute_spend", item.get("reason"), item.get("absolute_spend_eur"), "EUR")
        aliases_identity = coverage_identity.get("aliases", {})
        for metric in (
            "total", "with_supplier_code", "conflicts", "supplier_code_conflicts",
            "rejected_conflicts", "supplier_code_rejected_conflicts",
            "valid", "valid_confirmed", "valid_suggested", "invalid",
            "invalid_status", "expired", "future", "future_and_expired",
            "expired_all_statuses", "future_all_statuses",
            "future_and_expired_all_statuses", "rejected_superseded",
        ):
            add("product_identity_coverage", f"aliases_{metric}", "", aliases_identity.get(metric))
        for dimension, value in aliases_identity.get("by_status", {}).items():
            add("product_identity_coverage", "aliases_by_status", dimension, value)
        for dimension, value in aliases_identity.get("by_scope", {}).items():
            add("product_identity_coverage", "aliases_by_scope", dimension, value)
        for dimension, value in aliases_identity.get("by_validity_state", {}).items():
            add("product_identity_coverage", "aliases_by_validity_state", dimension, value)
        for dimension, value in aliases_identity.get("by_status_and_validity", {}).items():
            add("product_identity_coverage", "aliases_by_status_and_validity", dimension, value)
        decisions_identity = coverage_identity.get("decisions", {})
        for metric in (
            "total", "human", "automatic", "unknown_actor", "undo",
            "undo_automatic", "undo_human_or_unknown", "undo_is_subset",
        ):
            add(
                "product_identity_coverage", f"decisions_{metric}", "",
                decisions_identity.get(metric), "",
                "undo è sottoinsieme di umane/automatiche, non da sommare" if metric.startswith("undo") else "",
            )
        for dimension, value in decisions_identity.get("by_actor", {}).items():
            add("product_identity_coverage", "decisions_by_actor", dimension, value)
        for dimension, value in coverage_identity.get("products", {}).get("by_status", {}).items():
            add("product_identity_coverage", "products_by_status", dimension, value)
        for dimension, value in coverage_identity.get("products", {}).get("by_identity_state", {}).items():
            add("product_identity_coverage", "products_by_identity_state", dimension, value)
        review_identity = coverage_identity.get("review_items", {})
        for metric in ("total", "open_rows", "open_spend_eur"):
            add("product_identity_coverage", f"review_{metric}", "", review_identity.get(metric), "EUR" if metric.endswith("_eur") else "")
        for dimension, value in review_identity.get("by_status", {}).items():
            add("product_identity_coverage", "review_by_status", dimension, value)
        code_coverage = coverage_identity.get("supplier_code_coverage", {})
        for metric in ("rows_with_code", "total_rows", "percent_rows"):
            add("product_identity_coverage", f"supplier_code_{metric}", "", code_coverage.get(metric), "%" if metric.startswith("percent") else "")
    for key, value in report["descriptions"].items():
        add("descriptions", key, "", value)
    for key, value in report["aliases"].items():
        add("aliases", key, "", value, "%" if key.endswith("_percent") else "")

    normalized = report["normalized_prices"]
    for key in ("stored_present", "stored_missing_or_zero", "stored_negative"):
        for metric, value in normalized[key].items():
            add("normalized_prices", metric, key, value, "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
    for item in normalized["by_stored_unit"]:
        add("normalized_prices", "rows_by_stored_unit", item["unit"], item["rows"])
    for item in normalized["recalculated_basis"]:
        add("normalized_prices", "rows_by_recalculated_basis", item["basis"], item["rows"])
    for item in normalized["classification"]:
        dimension = item["classification"]
        add("normalized_prices", "classification_rows", dimension, item["rows"])
        add("normalized_prices", "classification_percent_rows", dimension, item["percent_rows"], "%")
        add("normalized_prices", "classification_absolute_spend", dimension, item["absolute_spend_eur"], "EUR")
        add("normalized_prices", "classification_percent_spend", dimension, item["percent_spend"], "%")

    for item in normalized.get("row_confidence", []):
        add("normalized_prices", "row_confidence_rows", item["band"], item["rows"])
        add("normalized_prices", "row_confidence_percent_rows", item["band"], item["percent_rows"], "%")
    add("normalized_prices", "note", "", normalized.get("note", ""))

    for item in report["row_policies"]["statuses"]:
        dimension = item["status"]
        for metric in ("rows", "percent_rows", "spend_eur", "absolute_spend_eur", "percent_spend", "manually_reviewed_rows"):
            add("row_policies", metric, dimension, item[metric], "%" if metric.startswith("percent") else "EUR" if metric.endswith("_eur") else "")
    for item in report["row_policies"]["reasons"]:
        dimension = f"{item['status']} | {item['reason']}"
        add("row_policies", "reason_rows", dimension, item["rows"])
        add("row_policies", "reason_absolute_spend", dimension, item["absolute_spend_eur"], "EUR")

    invoices = report["invoices"]
    add("invoices", "total_invoices", "", invoices["total_invoices"])
    add("invoices", "without_rows", "", invoices["without_rows"])
    add("invoices", "with_rows", "", invoices["with_rows"])
    attention = invoices.get("attention", {})
    for metric in (
        "distinct_invoices_to_verify",
        "invoice_quality_invoices",
        "suspected_duplicate_invoices",
    ):
        if metric in attention:
            add("invoices_attention", metric, "", attention[metric], "", attention.get("definition", ""))
    add(
        "invoice_reconciliation",
        "examples_truncated",
        "",
        invoices["reconciliation"].get("examples_truncated", False),
    )
    for check, item in invoices["reconciliation"].items():
        if not isinstance(item, dict):
            continue
        for metric, value in item.items():
            add("invoice_reconciliation", metric, check, value, "EUR" if metric.endswith("_eur") else "")
    for item in invoices["reconciliation"]["examples_outside_tolerance"]:
        dimension = f"{item['supplier']} | {item['invoice_number']} | {item['invoice_date']}"
        add("invoice_reconciliation_examples", item["check"], dimension, item["difference_eur"], "EUR", f"invoice_id={item['invoice_id']}; rows={item['rows']}")

    coverage = report["coverage"]
    for section, items, dimension_key in (
        ("coverage_by_year", coverage["by_year"], "year"),
        ("coverage_by_period", coverage["by_period"], "period"),
        ("coverage_by_supplier", coverage["by_supplier"], "supplier"),
        ("coverage_by_hotel_destination", coverage["by_hotel_destination"], "hotel"),
    ):
        for item in items:
            dimension = item[dimension_key]
            for metric, value in item.items():
                if metric == dimension_key:
                    continue
                add(section, metric, dimension, value, "EUR" if metric.endswith("_eur") else "")
    add("coverage", "suppliers_total", "", coverage["suppliers_total"])
    add("coverage", "suppliers_truncated", "", coverage["suppliers_truncated"])

    alerts = report["alerts"]
    for key in ("total", "unread", "unresolved"):
        add("alerts", key, "", alerts[key])
    for item in alerts["groups"]:
        dimension = f"{item['kind']} | {item['severity']} | read={item['is_read']} | resolved={item['resolved']}"
        add("alerts", "group_count", dimension, item["count"])

    duplicates = report["suspected_duplicates"]
    for key in ("same_file_hash", "same_supplier_number_date_total"):
        item = duplicates[key]
        add("suspected_duplicates", "groups", key, item["groups"], "", duplicates["note"])
        add("suspected_duplicates", "invoices_involved", key, item["invoices_involved"], "", duplicates["note"])
        add("suspected_duplicates", "examples_truncated", key, item.get("examples_truncated", False), "", duplicates["note"])
        for example in item["examples"]:
            dimension = f"{example['supplier']} | {example['invoice_number']} | {example['invoice_date']}"
            add("suspected_duplicate_examples", key, dimension, example["total_eur"], "EUR", f"invoice_id={example['invoice_id']}")

    # BOM UTF-8: Excel-IT riconosce accenti e delimitatore ; senza import guidato.
    return "\ufeff" + output.getvalue()
