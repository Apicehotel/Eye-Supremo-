"""API identità prodotti e coda “Da verificare” (Fase 1, PR 2–3).

In ``off`` gli endpoint sono in sola lettura. In ``shadow`` le decisioni
umane vengono registrate senza riempire ``product_id``/gruppi legacy; in
``on`` vengono applicate anche alle righe. Ricerca/report/catalogo/ordini
non vengono ancora integrati: è la PR 4.
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from ..auth_service import auth_configured, session_user
from ..database import get_db
from ..models import (
    Invoice,
    InvoiceRow,
    Product,
    ProductMatchDecision,
    ProductReviewItem,
    Supplier,
)
from ..normalization import normalize_text
from ..product_identity import (
    get_product_identity_mode,
    identity_diagnostics,
    visible_products_clause,
)
from ..product_matching import matcher_diagnostics, schedule_rebuild_product_candidates_if_stale
from ..product_review import (
    ReviewError,
    apply_decision,
    create_product,
    preview_decision,
    refresh_groups_cache,
    serialize_decision,
    serialize_decisions,
    set_identity_mode,
    undo_decision,
)
from ..central_service import central_identity_gateway_action
from ..identity_conflicts import (
    fetch_central_conflicts,
    list_conflicts,
    preview_resolution,
    resolve_conflict,
)
from ..identity_bootstrap import (
    approve_map_proposal,
    bootstrap_diagnostics,
    bootstrap_dry_run,
    build_inventory,
    build_light_inventory,
    complete_normalization,
    create_verified_backup,
    generate_map_proposals,
    get_pc_role,
    list_map_proposals,
    load_checkpoint,
    preview_map_proposal,
    record_inventory,
    record_load_push_result,
    reject_map_proposal,
    set_pc_role,
    start_primary_load,
)
from ..identity_pull import pull_identity_sync
from ..models import IdentityBootstrapMapProposal, IdentityConflictItem
from ..identity_sync import deactivate_primary_local, get_device_id, get_device_secret, get_sync_mode, push_identity_sync, retry_dead_letters, set_sync_mode, sync_diagnostics
from ..security import current_role

router = APIRouter(prefix="/api/eye/product-identity", tags=["Eye Supremo"])


def _require_role(role: str) -> None:
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")


def current_actor(
    role: str = Depends(current_role),
    x_eye_user: str = Header(default="", alias="X-Eye-User"),
    x_eye_session: str = Header(default="", alias="X-Eye-Session"),
    db: Session = Depends(get_db),
) -> str:
    """Actor decisionale: sessione reale se auth configurata, altrimenti locale."""
    if auth_configured(db):
        user = session_user(db, x_eye_session or None)
        if user is None:
            raise HTTPException(401, "Sessione non valida")
        _require_role(user.role_name)
        return user.username
    _require_role(role)
    username = re.sub(r"[^a-zA-Z0-9_.-]+", "-", x_eye_user.strip().lower()).strip("-")
    return username[:80] or "locale"


def _review_http(error: ReviewError) -> HTTPException:
    return HTTPException(
        error.status_code,
        {"code": error.code, "message": error.message, **error.details},
    )


def _like_pattern(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _require_payload_fields(payload: dict[str, Any], allowed: set[str]) -> None:
    if set(payload) - allowed:
        raise HTTPException(
            422,
            {"code": "invalid_payload", "message": "Campi non riconosciuti."},
        )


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
    """Copertura identità, coda e modalità operativa corrente."""
    _require_role(role)
    mode = get_product_identity_mode(db)
    now = datetime.now()
    open_clause = or_(
        ProductReviewItem.status == "open",
        and_(
            ProductReviewItem.status == "snoozed",
            ProductReviewItem.snoozed_until.is_not(None),
            ProductReviewItem.snoozed_until <= now,
        ),
    )
    open_count, open_spend = db.execute(
        select(
            func.count(ProductReviewItem.id),
            func.coalesce(func.sum(ProductReviewItem.impact_spend_eur), 0),
        ).where(open_clause)
    ).one()
    snoozed_count = int(
        db.scalar(
            select(func.count(ProductReviewItem.id)).where(
                ProductReviewItem.status == "snoozed",
                or_(
                    ProductReviewItem.snoozed_until.is_(None),
                    ProductReviewItem.snoozed_until > now,
                ),
            )
        )
        or 0
    )
    return {
        "foundation": identity_diagnostics(db),
        "matcher": matcher_diagnostics(db),
        "mode": mode,
        "read_only": mode == "off",
        "decisions_enabled": mode != "off",
        "queue": {
            "open": int(open_count or 0),
            "open_spend_eur": _money(open_spend),
            "snoozed": snoozed_count,
        },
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
    q: str = Query("", max_length=200),
    category: str = Query("", max_length=100),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    """Casi ordinati per impatto; gli snooze scaduti tornano aperti."""
    _require_role(role)
    now = datetime.now()
    if status == "open":
        status_clause = or_(
            ProductReviewItem.status == "open",
            and_(
                ProductReviewItem.status == "snoozed",
                ProductReviewItem.snoozed_until.is_not(None),
                ProductReviewItem.snoozed_until <= now,
            ),
        )
    elif status == "snoozed":
        status_clause = and_(
            ProductReviewItem.status == "snoozed",
            or_(
                ProductReviewItem.snoozed_until.is_(None),
                ProductReviewItem.snoozed_until > now,
            ),
        )
    else:
        status_clause = ProductReviewItem.status == status
    stmt = select(ProductReviewItem).where(status_clause)
    if case_type:
        stmt = stmt.where(ProductReviewItem.case_type == case_type)
    if confidence_band:
        stmt = stmt.where(ProductReviewItem.confidence_band == confidence_band)
    if supplier_id is not None:
        stmt = stmt.where(ProductReviewItem.supplier_id == supplier_id)
    if min_spend_eur is not None:
        stmt = stmt.where(ProductReviewItem.impact_spend_eur >= min_spend_eur)
    if q.strip():
        stmt = stmt.where(
            ProductReviewItem.reasons_json.ilike(
                _like_pattern(q.strip()), escape="\\"
            )
        )
    if category.strip():
        normalized_category = normalize_text(category)
        stmt = stmt.where(
            or_(
                func.json_extract(
                    ProductReviewItem.reasons_json, "$.source_attributes.category"
                )
                == normalized_category,
                func.json_extract(
                    ProductReviewItem.reasons_json, "$.candidate_attributes.category"
                )
                == normalized_category,
            )
        )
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
        "mode": get_product_identity_mode(db),
        "read_only": get_product_identity_mode(db) == "off",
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


@router.post("/review-queue/{case_id}/preview")
def product_identity_preview(
    case_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    item = db.get(ProductReviewItem, case_id)
    if item is None:
        raise HTTPException(404, "Caso identità prodotto non trovato")
    try:
        return preview_decision(db, item, payload)
    except ReviewError as error:
        db.rollback()
        raise _review_http(error) from error


@router.post("/review-queue/{case_id}/decisions")
def product_identity_decide(
    case_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    item = db.get(ProductReviewItem, case_id)
    if item is None:
        raise HTTPException(404, "Caso identità prodotto non trovato")
    try:
        return apply_decision(db, item, payload, actor=actor)
    except ReviewError as error:
        db.rollback()
        refresh_groups_cache(db)
        raise _review_http(error) from error
    except Exception:
        db.rollback()
        refresh_groups_cache(db)
        raise


@router.get("/decisions")
def product_identity_decisions(
    action: str | None = Query(None, max_length=40),
    actor_filter: str | None = Query(None, alias="actor", max_length=80),
    source_key: str | None = Query(None, max_length=300),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    _require_role(role)
    stmt = select(ProductMatchDecision)
    if action:
        stmt = stmt.where(ProductMatchDecision.action == action)
    if actor_filter:
        stmt = stmt.where(ProductMatchDecision.actor == actor_filter)
    if source_key:
        stmt = stmt.where(ProductMatchDecision.source_key == source_key)
    total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    decisions = db.scalars(
        stmt.order_by(ProductMatchDecision.id.desc()).limit(limit).offset(offset)
    ).all()
    return {
        "items": serialize_decisions(db, decisions, include_undoable=True),
        "total": total,
        "limit": limit,
        "offset": offset,
        "mode": get_product_identity_mode(db),
    }


@router.post("/decisions/{decision_id}/undo")
def product_identity_undo(
    decision_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    decision = db.get(ProductMatchDecision, decision_id)
    if decision is None:
        raise HTTPException(404, "Decisione identità prodotto non trovata")
    _require_payload_fields(payload, {"idempotency_key"})
    try:
        return undo_decision(
            db,
            decision,
            actor=actor,
            idempotency_key=payload.get("idempotency_key"),
        )
    except ReviewError as error:
        db.rollback()
        refresh_groups_cache(db)
        raise _review_http(error) from error
    except Exception:
        db.rollback()
        refresh_groups_cache(db)
        raise


@router.get("/products/search")
def product_identity_product_search(
    q: str = Query("", max_length=200),
    limit: int = Query(20, ge=1, le=50),
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    """Ricerca locale prodotti attivi per assegnazione manuale."""
    _require_role(role)
    mode = get_product_identity_mode(db)
    stmt = select(Product).where(
        Product.status == "active", Product.merged_into_id.is_(None)
    )
    visible = visible_products_clause(db)
    if visible is not None:
        stmt = stmt.where(visible)
    normalized = normalize_text(q)
    for token in normalized.split():
        stmt = stmt.where(
            Product.nome_normalizzato.ilike(_like_pattern(token), escape="\\")
        )
    products = db.scalars(
        stmt.order_by(
            (Product.nome_normalizzato == normalized).desc(),
            Product.nome_canonico,
            Product.id,
        ).limit(limit)
    ).all()
    return {
        "items": [
            {
                "id": product.id,
                "uuid": product.uuid,
                "name": product.nome_canonico,
                "brand": product.marca,
                "category": product.categoria,
                "subcategory": product.sottocategoria,
                "flavor": product.gusto,
                "content_quantity": float(product.contenuto_quantita)
                if product.contenuto_quantita is not None
                else None,
                "content_unit": product.contenuto_unita,
                "pack_count": product.pezzi_confezione,
                "identity_state": product.identity_state,
                "source": product.source,
            }
            for product in products
        ],
        "mode": mode,
    }


@router.post("/products")
def product_identity_create_product(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    try:
        return create_product(
            db,
            payload,
            actor=actor,
            idempotency_key=payload.get("idempotency_key"),
        )
    except ReviewError as error:
        db.rollback()
        refresh_groups_cache(db)
        raise _review_http(error) from error
    except Exception:
        db.rollback()
        refresh_groups_cache(db)
        raise


@router.post("/mode")
def product_identity_set_mode(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    _require_payload_fields(payload, {"mode", "idempotency_key"})
    from ..product_identity_import import import_legacy_product_identity

    try:
        # Modalità, sync umana/gruppi e import legacy sono un'unica
        # transazione: se l'import fallisce, il flag non risulta cambiato
        # e la cache gruppi resta allo stato committato.
        result = set_identity_mode(
            db,
            payload.get("mode"),
            actor=actor,
            idempotency_key=payload.get("idempotency_key"),
            before_commit=lambda session: import_legacy_product_identity(
                session, commit=False
            ),
        )
    except ReviewError as error:
        db.rollback()
        refresh_groups_cache(db)
        raise _review_http(error) from error
    except Exception:
        db.rollback()
        refresh_groups_cache(db)
        raise
    scheduled = False
    if result["mode"] != "off":
        scheduled = schedule_rebuild_product_candidates_if_stale()
    return {**result, "rebuild_scheduled": scheduled}


@router.post("/rebuild-candidates")
def product_identity_rebuild_candidates(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    mode = get_product_identity_mode(db)
    if mode == "off":
        raise HTTPException(
            409,
            {
                "code": "identity_mode_off",
                "message": "Attiva shadow oppure on prima di generare candidati.",
                "mode": mode,
            },
        )
    return {
        "mode": mode,
        "scheduled": schedule_rebuild_product_candidates_if_stale(),
        "actor": actor,
    }


@router.get("/sync")
def product_identity_sync_status(role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Stato sync centrale C2 (sola lettura, nessun contatto col centrale)."""
    _require_role(role)
    return sync_diagnostics(db)["central_identity_sync"]


@router.post("/sync/mode")
def product_identity_sync_set_mode(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Flag sync off/shadow/on; ``on`` accoda lo snapshot, non invia nulla."""
    _require_payload_fields(payload, {"mode", "device_name", "confirm_primary"})
    try:
        return set_sync_mode(db, payload.get("mode"), actor=actor,
                             device_name=payload.get("device_name"),
                             confirm_primary=payload.get("confirm_primary") is True)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": "invalid_sync_mode", "message": str(error)}) from error


@router.post("/sync/push")
async def product_identity_sync_push(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Shadow = dry-run senza scritture; on = push batch con ack per evento."""
    try:
        return await push_identity_sync(
            db, actor=actor, transport=central_identity_gateway_action)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error), "message": "Push identità non valido."}) from error
    except RuntimeError as error:
        db.rollback()
        raw_code = str(error)
        code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) \
            else "gateway_unavailable"
        raise HTTPException(503, {"code": code,
                                  "message": "Centrale identità non disponibile: eventi conservati in outbox."}) from error


@router.post("/sync/pull")
async def product_identity_sync_pull(
    payload: dict[str, Any] = Body(default={}),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Pull C3: shadow = comparazione senza modifiche; on = applica e avanza il cursore."""
    _require_payload_fields(payload, {"snapshot"})
    try:
        return await pull_identity_sync(
            db, actor=actor, transport=central_identity_gateway_action,
            snapshot=payload.get("snapshot") is True)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error), "message": "Pull identità non valido."}) from error
    except RuntimeError as error:
        db.rollback()
        raw_code = str(error)
        code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) \
            else "gateway_unavailable"
        raise HTTPException(503, {"code": code,
                                  "message": "Centrale identità non disponibile: cursore invariato."}) from error


@router.get("/sync/conflicts")
def product_identity_sync_conflicts(
    status: str = Query(default="open"),
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    """Coda conflitti C4: sola lettura locale, nessun contatto col centrale."""
    _require_role(role)
    if status not in {"open", "proposed", "resolved", "dismissed", "all"}:
        raise HTTPException(422, {"code": "invalid_conflict_status"})
    return list_conflicts(db, status=status)


@router.post("/sync/conflicts/fetch")
async def product_identity_sync_conflicts_fetch(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Legge i conflitti centrali via gateway e li materializza in coda."""
    try:
        return await fetch_central_conflicts(
            db, actor=actor, transport=central_identity_gateway_action)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error), "message": "Lettura conflitti non valida."}) from error
    except RuntimeError as error:
        db.rollback()
        raw_code = str(error)
        code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) \
            else "gateway_unavailable"
        raise HTTPException(503, {"code": code,
                                  "message": "Centrale identità non disponibile: coda locale invariata."}) from error


def _conflict_item_or_404(db: Session, item_id: int) -> IdentityConflictItem:
    item = db.get(IdentityConflictItem, item_id)
    if item is None:
        raise HTTPException(404, {"code": "conflict_not_found"})
    return item


@router.post("/sync/conflicts/{item_id}/preview")
def product_identity_sync_conflict_preview(
    item_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Anteprima impatto obbligatoria prima di qualunque risoluzione C4."""
    _require_payload_fields(payload, {"resolution", "survivor_uuid", "decision_uuid", "confirm_conscious", "product_uuid"})
    item = _conflict_item_or_404(db, item_id)
    params = {key: payload[key] for key in
              ("survivor_uuid", "decision_uuid", "confirm_conscious", "product_uuid") if key in payload}
    try:
        return preview_resolution(db, item, str(payload.get("resolution") or ""), params)
    except ValueError as error:
        raise HTTPException(422, {"code": str(error),
                                  "message": "Anteprima risoluzione non valida."}) from error


@router.post("/sync/conflicts/{item_id}/resolve")
def product_identity_sync_conflict_resolve(
    item_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Risoluzione umana C4: mai automatica, D2 solo primario decide."""
    _require_payload_fields(payload, {"resolution", "preview_token", "survivor_uuid",
                                      "decision_uuid", "confirm_conscious", "product_uuid"})
    item = _conflict_item_or_404(db, item_id)
    params = {key: payload[key] for key in
              ("survivor_uuid", "decision_uuid", "confirm_conscious", "product_uuid") if key in payload}
    try:
        return resolve_conflict(db, item, str(payload.get("resolution") or ""),
                                actor=actor,
                                preview_token=str(payload.get("preview_token") or ""),
                                params=params)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Risoluzione conflitto non valida."}) from error


@router.get("/sync/bootstrap")
def product_identity_bootstrap_status(
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    """Wizard bootstrap C5: stato diagnostico, sola lettura locale."""
    _require_role(role)
    return bootstrap_diagnostics(db)


@router.get("/sync/bootstrap/inventory")
def product_identity_bootstrap_inventory(
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    """Inventario sola lettura confrontabile (D1, nessuna scelta)."""
    _require_role(role)
    return build_inventory(db)


@router.get("/sync/bootstrap/light-inventory")
def product_identity_bootstrap_light_inventory(
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    """Inventario leggero altri PC: config normalizzazione + proposte."""
    _require_role(role)
    return build_light_inventory(db)


@router.get("/sync/bootstrap/pc-role")
def product_identity_bootstrap_pc_role(
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    """Ruolo fatture del PC (D10): designato o non ancora designato."""
    _require_role(role)
    return get_pc_role(db)


@router.post("/sync/bootstrap/pc-role")
def product_identity_bootstrap_pc_role_set(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Designazione esplicita: administration importa XML, consultation no."""
    _require_payload_fields(payload, {"role"})
    try:
        return set_pc_role(db, payload.get("role"), actor=actor)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Ruolo PC non valido."}) from error


@router.post("/sync/bootstrap/normalization")
def product_identity_bootstrap_normalization(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Unica scrittura altri PC: completa normalizzazione mancante.

    Valore esistente diverso = conflitto C4, mai sovrascrittura.
    """
    _require_payload_fields(payload, {"product_uuid", "pieces_per_pack",
                                      "content_quantity", "content_unit",
                                      "normalization_unit"})
    try:
        return complete_normalization(
            db, product_uuid=payload.get("product_uuid"),
            pieces_per_pack=payload.get("pieces_per_pack"),
            content_quantity=payload.get("content_quantity"),
            content_unit=payload.get("content_unit"),
            normalization_unit=payload.get("normalization_unit"),
            actor=actor)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Completamento normalizzazione non valido."}) from error


@router.post("/sync/bootstrap/inventory/run")
def product_identity_bootstrap_inventory_run(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Esegue l'inventario e ne registra il riepilogo nel wizard."""
    try:
        return record_inventory(db, actor=actor)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Inventario bootstrap non valido."}) from error


@router.post("/sync/bootstrap/backup")
def product_identity_bootstrap_backup(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Backup SQLite verificato (integrità + hash) prima dei passi C5."""
    result = create_verified_backup(db, actor=actor)
    if result.get("blocked"):
        raise HTTPException(409, {"code": result.get("error_code"),
                                  "message": "Backup bootstrap non riuscito."})
    return result


@router.post("/sync/bootstrap/dry-run")
def product_identity_bootstrap_dry_run(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Dry-run shadow: report e proposte in memoria, zero scritture."""
    _require_payload_fields(payload, {"central_products"})
    try:
        return bootstrap_dry_run(db, payload.get("central_products"), actor=actor)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Dry-run bootstrap non valido."}) from error


@router.post("/sync/bootstrap/proposals/generate")
def product_identity_bootstrap_proposals_generate(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Persiste le proposte mappa (coda locale): nessuna applicazione."""
    _require_payload_fields(payload, {"central_products"})
    try:
        return generate_map_proposals(db, payload.get("central_products"), actor=actor)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Generazione proposte bootstrap non valida."}) from error


@router.get("/sync/bootstrap/proposals")
def product_identity_bootstrap_proposals(
    status: str = Query(default="proposed"),
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    _require_role(role)
    if status not in {"proposed", "applied", "rejected", "conflict", "all"}:
        raise HTTPException(422, {"code": "invalid_proposal_status"})
    return list_map_proposals(db, status=status)


def _proposal_or_404(db: Session, item_id: int) -> IdentityBootstrapMapProposal:
    item = db.get(IdentityBootstrapMapProposal, item_id)
    if item is None:
        raise HTTPException(404, {"code": "bootstrap_proposal_not_found"})
    return item


@router.post("/sync/bootstrap/proposals/{item_id}/preview")
def product_identity_bootstrap_proposal_preview(
    item_id: int,
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Anteprima obbligatoria prima di approvare/rifiutare una mappa."""
    return preview_map_proposal(db, _proposal_or_404(db, item_id))


@router.post("/sync/bootstrap/proposals/{item_id}/approve")
def product_identity_bootstrap_proposal_approve(
    item_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Approvazione umana mappa UUID: mai automatica, backup richiesto."""
    _require_payload_fields(payload, {"preview_token"})
    try:
        return approve_map_proposal(
            db, _proposal_or_404(db, item_id), actor=actor,
            preview_token=str(payload.get("preview_token") or ""))
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Approvazione mappa bootstrap non valida."}) from error


@router.post("/sync/bootstrap/proposals/{item_id}/reject")
def product_identity_bootstrap_proposal_reject(
    item_id: int,
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    _require_payload_fields(payload, {"preview_token"})
    try:
        return reject_map_proposal(
            db, _proposal_or_404(db, item_id), actor=actor,
            preview_token=str(payload.get("preview_token") or ""))
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Rifiuto mappa bootstrap non valido."}) from error


@router.post("/sync/bootstrap/load/start")
def product_identity_bootstrap_load_start(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Apre/riprende il run di caricamento primario (checkpoint, G2 futuro)."""
    try:
        return start_primary_load(db, actor=actor)
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error),
                                  "message": "Caricamento primario non avviabile."}) from error


@router.get("/sync/bootstrap/load")
def product_identity_bootstrap_load_status(
    role: str = Depends(current_role), db: Session = Depends(get_db),
):
    _require_role(role)
    return load_checkpoint(db)


@router.post("/sync/bootstrap/load/resume")
async def product_identity_bootstrap_load_resume(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Ripresa caricamento: push C2 idempotente + checkpoint aggiornato."""
    try:
        start_primary_load(db, actor=actor)
        result = await push_identity_sync(
            db, actor=actor, transport=central_identity_gateway_action)
        return {"push": result, **record_load_push_result(db, result)}
    except ValueError as error:
        db.rollback()
        raise HTTPException(422, {"code": str(error), "message": "Ripresa caricamento non valida."}) from error
    except RuntimeError as error:
        db.rollback()
        raw_code = str(error)
        code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) \
            else "gateway_unavailable"
        raise HTTPException(503, {"code": code,
                                  "message": "Centrale identità non disponibile: checkpoint invariato, ripresa possibile."}) from error


@router.post("/sync/retry-dead-letter")
def product_identity_sync_retry_dead_letter(
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Rimette esplicitamente in coda le dead-letter (conflitti esclusi)."""
    return retry_dead_letters(db)


def _local_device_secret(db: Session, device_id: Any) -> str:
    """Segreto solo per il device locale: mai accoppiato a un altro device_id.

    Il gateway richiede il segreto del device su cui si agisce; questo PC
    conosce solo il proprio. Senza segreto locale l'operazione è bloccata
    qui, senza contattare il centrale con un segreto nullo o altrui.
    """
    if not isinstance(device_id, str) or device_id != get_device_id(db):
        raise HTTPException(409, {"code": "device_mismatch_local",
            "message": "Operazione possibile solo sul dispositivo locale."})
    secret = get_device_secret(db)
    if not secret:
        raise HTTPException(409, {"code": "device_secret_missing_local",
            "message": "Segreto dispositivo locale assente: riattiva shadow/on."})
    return secret


async def _device_gateway(action: str, payload: dict[str, Any]) -> dict:
    try:
        result = await central_identity_gateway_action(action, payload)
    except RuntimeError as error:
        raw_code = str(error)
        code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) \
            else "device_operation_failed"
        conflict = {"device_revoked", "device_owner_mismatch", "primary_device_mismatch",
                    "primary_device_required", "primary_revoke_requires_transfer_or_confirm",
                    "device_secret_mismatch", "device_identity_unbound_requires_manual_claim"}
        status = 409 if code in conflict else 503 if code in {
            "gateway_unavailable", "identity_sync_disabled", "identity_rate_limited",
            "identity_sync_not_implemented"} or code.startswith("gateway_http_") else 422
        raise HTTPException(status, {"code": code,
            "message": "Operazione dispositivo identità non riuscita."}) from error
    if not isinstance(result, dict) or result.get("ok") is not True:
        raw_code = str((result or {}).get("code") or "")
        code = raw_code if re.fullmatch(r"[a-z0-9_:-]{1,120}", raw_code) \
            else "device_operation_failed"
        raise HTTPException(409, {"code": code,
            "message": "Operazione dispositivo identità non riuscita."})
    return result


@router.post("/sync/device/revoke")
async def product_identity_sync_revoke_device(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Revoca auditata gateway; richiede conferma esplicita."""
    _require_payload_fields(payload, {"device_id", "confirm_revoke", "confirm_revoke_primary", "reason"})
    device_id = payload.get("device_id") or get_device_id(db)
    if isinstance(device_id, str):
        device_id = device_id.strip().lower()
    if payload.get("confirm_revoke") is not True or not device_id:
        raise HTTPException(422, {"code": "confirm_revoke_required"})
    result = await _device_gateway("identity_revoke_device", {
        "contract_version": "identity-sync-v1", "device_id": device_id,
        "device_secret": _local_device_secret(db, device_id),
        "confirm_revoke": True,
        "confirm_revoke_primary": payload.get("confirm_revoke_primary") is True,
        "reason": payload.get("reason"),
    })
    return {**result, **deactivate_primary_local(db)}


@router.post("/sync/device/transfer-primary")
async def product_identity_sync_transfer_primary(
    payload: dict[str, Any] = Body(...),
    actor: str = Depends(current_actor),
    db: Session = Depends(get_db),
):
    """Trasferimento primario auditato gateway; conferma esplicita."""
    _require_payload_fields(payload, {"target_device_id", "confirm_primary_transfer"})
    device_id = get_device_id(db)
    if payload.get("confirm_primary_transfer") is not True or not device_id \
            or not payload.get("target_device_id"):
        raise HTTPException(422, {"code": "confirm_primary_transfer_required"})
    result = await _device_gateway("identity_transfer_primary", {
        "contract_version": "identity-sync-v1", "device_id": device_id,
        "device_secret": _local_device_secret(db, device_id),
        "target_device_id": str(payload["target_device_id"]).strip().lower(),
        "confirm_primary_transfer": True,
    })
    return {**result, **deactivate_primary_local(db)}
