"""API sola lettura candidati identità prodotti (Fase 1, PR 2).

La generazione avviene in shadow all'avvio/import; questi endpoint non
applicano decisioni e non modificano ricerca, report, catalogo o ordini.
La coda decisionale con azioni/undo resta la PR 3.
"""
from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import Invoice, InvoiceRow, Product, ProductReviewItem, Supplier
from ..product_identity import identity_diagnostics
from ..product_matching import matcher_diagnostics
from .eye import current_role

router = APIRouter(prefix="/api/eye/product-identity", tags=["Eye Supremo"])


def _require_role(role: str) -> None:
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")


def _money(value: Any) -> float:
    return round(float(value or 0), 2)


def _reasons(item: ProductReviewItem) -> dict[str, Any]:
    try:
        parsed = json.loads(item.reasons_json or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _serialize_item(
    db: Session,
    item: ProductReviewItem,
    *,
    detail: bool = False,
    candidate: Product | None = None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    reasons = _reasons(item)
    if candidate is None and item.candidate_product_id:
        candidate = db.get(Product, item.candidate_product_id)
    if supplier is None and item.supplier_id:
        supplier = db.get(Supplier, item.supplier_id)
    payload: dict[str, Any] = {
        "id": item.id,
        "fingerprint": item.fingerprint,
        "case_type": item.case_type,
        "status": item.status,
        "score": float(item.score) if item.score is not None else None,
        "confidence_band": item.confidence_band,
        "band": reasons.get("band"),
        "method": reasons.get("method"),
        "margin": reasons.get("margin"),
        "second_product_id": item.related_product_id,
        "second_score": reasons.get("second_score"),
        "supplier_id": item.supplier_id,
        "supplier_name": supplier.ragione_sociale if supplier else reasons.get("supplier_name"),
        "candidate_product_id": item.candidate_product_id,
        "candidate_product_uuid": candidate.uuid if candidate else None,
        "candidate_name": candidate.nome_canonico if candidate else reasons.get("candidate_name"),
        "representative_description": reasons.get("representative_description"),
        "explanations": reasons.get("explanations") or [],
        "equal_attributes": reasons.get("equal_attributes") or [],
        "missing_attributes": reasons.get("missing_attributes") or [],
        "conflicts": reasons.get("conflicts") or [],
        "hard_conflicts": reasons.get("hard_conflicts") or [],
        "variant_reasons": reasons.get("variant_reasons") or [],
        "impact_spend_eur": _money(item.impact_spend_eur),
        "impact_rows": item.impact_rows,
        "impact_suppliers": item.impact_suppliers,
        "impact_hotels": item.impact_hotels,
        "last_seen_at": item.last_seen_at.isoformat() if item.last_seen_at else None,
        "priority_score": float(item.priority_score or 0),
        "snoozed_until": item.snoozed_until.isoformat() if item.snoozed_until else None,
        "algorithm_version": item.algorithm_version,
        "version": item.version,
    }
    if detail:
        payload["source_key"] = item.source_key
        payload["source_attributes"] = reasons.get("source_attributes") or {}
        payload["candidate_attributes"] = reasons.get("candidate_attributes") or {}
        row_ids = []
        for row_id in reasons.get("row_ids") or []:
            if isinstance(row_id, bool):
                continue
            try:
                parsed = int(row_id)
            except (TypeError, ValueError):
                continue
            if parsed > 0 and parsed not in row_ids:
                row_ids.append(parsed)
            if len(row_ids) >= 20:
                break
        examples = []
        if row_ids:
            records = db.execute(
                select(InvoiceRow, Invoice)
                .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
                .where(InvoiceRow.id.in_(row_ids))
                .order_by(Invoice.data.desc(), InvoiceRow.id.desc())
            ).all()
            examples = [
                {
                    "row_id": row.id,
                    "invoice_id": invoice.id,
                    "invoice_number": invoice.numero,
                    "invoice_date": invoice.data.isoformat() if invoice.data else None,
                    "description": row.descrizione_originale,
                    "supplier_code": row.codice_articolo_fornitore,
                    "quantity": float(row.quantita or 0),
                    "unit": row.unita_originale,
                    "row_total_eur": _money(row.totale_riga),
                    "product_id": row.product_id,
                }
                for row, invoice in records
            ]
        payload["examples"] = examples
        payload["examples_total_rows"] = reasons.get("row_ids_total", item.impact_rows)
    return payload


@router.get("/summary")
def product_identity_summary(
    role: str = Depends(current_role), db: Session = Depends(get_db)
):
    """Copertura identità e candidati shadow, senza effetti economici."""
    _require_role(role)
    return {
        "foundation": identity_diagnostics(db),
        "matcher": matcher_diagnostics(db),
        "read_only": True,
        "decisions_enabled": False,
    }


@router.get("/review-queue")
def product_identity_review_queue(
    status: str = Query("open", pattern="^(open|applied|snoozed|resolved|dismissed|stale)$"),
    case_type: str | None = Query(
        None,
        pattern="^(assign_cluster|variant_or_same|missing_attributes|code_conflict|alias_conflict)$",
    ),
    confidence_band: str | None = Query(None, pattern="^(high|medium|low|conflict)$"),
    supplier_id: int | None = Query(None),
    min_spend_eur: Decimal | None = Query(None, ge=0),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    """Casi candidati ordinati per impatto; nessuna azione in PR 2."""
    _require_role(role)
    stmt = select(ProductReviewItem).where(ProductReviewItem.status == status)
    if case_type:
        stmt = stmt.where(ProductReviewItem.case_type == case_type)
    if confidence_band:
        stmt = stmt.where(ProductReviewItem.confidence_band == confidence_band)
    if supplier_id is not None:
        stmt = stmt.where(ProductReviewItem.supplier_id == supplier_id)
    if min_spend_eur is not None:
        stmt = stmt.where(ProductReviewItem.impact_spend_eur >= min_spend_eur)
    total = int(
        db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    )
    items = db.scalars(
        stmt.order_by(
            ProductReviewItem.priority_score.desc(),
            ProductReviewItem.impact_spend_eur.desc(),
            ProductReviewItem.id,
        )
        .limit(limit)
        .offset(offset)
    ).all()
    candidate_ids = {
        item.candidate_product_id for item in items if item.candidate_product_id
    }
    supplier_ids = {item.supplier_id for item in items if item.supplier_id}
    candidates = {
        product.id: product
        for product in db.scalars(
            select(Product).where(Product.id.in_(candidate_ids))
        ).all()
    } if candidate_ids else {}
    suppliers = {
        supplier.id: supplier
        for supplier in db.scalars(
            select(Supplier).where(Supplier.id.in_(supplier_ids))
        ).all()
    } if supplier_ids else {}
    return {
        "items": [
            _serialize_item(
                db,
                item,
                candidate=candidates.get(item.candidate_product_id),
                supplier=suppliers.get(item.supplier_id),
            )
            for item in items
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
        "read_only": True,
    }


@router.get("/review-queue/{case_id}")
def product_identity_review_case(
    case_id: int,
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    _require_role(role)
    item = db.get(ProductReviewItem, case_id)
    if item is None:
        raise HTTPException(404, "Caso identità prodotto non trovato")
    return _serialize_item(db, item, detail=True)
