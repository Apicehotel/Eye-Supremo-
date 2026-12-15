"""Fondazioni identità prodotti (Fase 1, PR 1).

Questo modulo non contiene il matcher della PR 2 e non cambia ricerca/report:
gestisce feature flag, campi di compatibilità, risoluzione sicura dei prodotti
fusi e una diagnostica aggregata delle nuove strutture locali.
"""
from __future__ import annotations

import json
import threading
import uuid
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .db_migrations import normalize_supplier_code
from .models import (
    AppSetting,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    ProductTracking,
)
from .normalization import normalize_text

MODE_KEY = "product_identity_v1_mode"
IMPORT_REPORT_KEY = "product_identity_import_report"
VALID_MODES = ("off", "shadow", "on")
ALGORITHM_VERSION = "foundation-v1"
_IDENTITY_WRITE_LOCK = threading.RLock()
_IDENTITY_WRITE_STATE = threading.local()


@contextmanager
def identity_write_lock(db: Session | None = None, *, expire: bool = False):
    """Serializza tutte le scritture identità nel processo locale.

    Matcher, decisioni umane, undo, cambio modalità, import legacy e
    salvataggi gruppi/configurazioni/monitoraggio condividono lo stesso lock:
    un rebuild non può quindi caricare uno snapshot, lasciare passare una
    scrittura umana e poi sovrascriverla con bulk update vecchi.

    ``expire`` scarta solo gli oggetti puliti caricati prima dell'attesa,
    così chi entra dopo il lock rilegge modalità/versioni/stati committati
    senza perdere eventuali modifiche locali non ancora committate. Le
    acquisizioni annidate nello stesso thread (per esempio import legacy
    dentro il cambio modalità) non scadono nulla: devono vedere la modalità
    e la sincronizzazione già preparate nella stessa transazione.
    """

    depth = int(getattr(_IDENTITY_WRITE_STATE, "depth", 0) or 0)
    if depth:
        _IDENTITY_WRITE_STATE.depth = depth + 1
        try:
            yield
        finally:
            _IDENTITY_WRITE_STATE.depth = depth
        return

    with _IDENTITY_WRITE_LOCK:
        _IDENTITY_WRITE_STATE.depth = 1
        try:
            if expire and db is not None:
                dirty_or_deleted = set(db.dirty) | set(db.deleted)
                for instance in list(db.identity_map.values()):
                    if instance not in dirty_or_deleted:
                        db.expire(instance)
            yield
        finally:
            _IDENTITY_WRITE_STATE.depth = 0

__all__ = [
    "ALGORITHM_VERSION",
    "IMPORT_REPORT_KEY",
    "MODE_KEY",
    "VALID_MODES",
    "ensure_alias_identity_fields",
    "ensure_product_identity_fields",
    "get_product_identity_mode",
    "identity_diagnostics",
    "identity_write_lock",
    "normalize_supplier_code",
    "record_decision",
    "resolve_active_product",
    "set_alias_status",
    "set_product_identity_mode",
    "visible_products_clause",
]


def get_product_identity_mode(db: Session) -> str:
    setting = db.get(AppSetting, MODE_KEY)
    mode = str(setting.value if setting else "off").strip().lower()
    return mode if mode in VALID_MODES else "off"


def set_product_identity_mode(db: Session, mode: str) -> str:
    normalized = str(mode or "").strip().lower()
    if normalized not in VALID_MODES:
        raise ValueError(f"Modalità identità prodotto non valida: {mode!r}")
    setting = db.get(AppSetting, MODE_KEY)
    if setting is None:
        db.add(AppSetting(key=MODE_KEY, value=normalized))
    else:
        setting.value = normalized
    return normalized


def ensure_product_identity_fields(product: Product) -> Product:
    if not product.uuid:
        product.uuid = str(uuid.uuid4())
    if not product.nome_normalizzato:
        product.nome_normalizzato = normalize_text(product.nome_canonico or "")
    if not product.status:
        product.status = "active"
    if not product.identity_state:
        product.identity_state = "provisional"
    if not product.source:
        product.source = "legacy_product"
    if product.version is None:
        product.version = 1
    now = datetime.now()
    if product.created_at is None:
        product.created_at = now
    if product.updated_at is None:
        product.updated_at = now
    return product


def ensure_alias_identity_fields(alias: ProductAlias) -> ProductAlias:
    if not alias.uuid:
        alias.uuid = str(uuid.uuid4())
    if not alias.scope:
        alias.scope = "supplier" if alias.supplier_id else "global"
    if not alias.status:
        alias.status = "confirmed" if alias.confirmed else "suggested"
    # ``confirmed`` resta il campo letto da Fase 0 e dalle versioni precedenti.
    alias.confirmed = alias.status == "confirmed"
    if alias.supplier_code:
        alias.supplier_code_normalized = normalize_supplier_code(alias.supplier_code)
    if alias.version is None:
        alias.version = 1
    now = datetime.now()
    if alias.created_at is None:
        alias.created_at = now
    if alias.updated_at is None:
        alias.updated_at = now
    return alias


def set_alias_status(alias: ProductAlias, status: str) -> ProductAlias:
    if status not in {"suggested", "confirmed", "rejected", "superseded"}:
        raise ValueError(f"Stato alias non valido: {status!r}")
    ensure_alias_identity_fields(alias)
    if alias.status == status and alias.confirmed == (status == "confirmed"):
        return alias
    alias.status = status
    alias.confirmed = status == "confirmed"
    alias.updated_at = datetime.now()
    alias.version = int(alias.version or 1) + 1
    return alias


def visible_products_clause(db: Session):
    """Prodotti identità non ancora attivi: visibili solo con flag ``on``.

    I prodotti preesistenti (``legacy_product``/manuali) restano sempre
    visibili; i provvisori ``legacy_group`` e i prodotti creati dalla coda
    ``review_queue`` sono nascosti in ``off`` e ``shadow``, così ricerca,
    fallback centrale e conteggi non cambiano prima dell'attivazione.
    """
    if get_product_identity_mode(db) == "on":
        return None
    return or_(
        Product.source.is_(None),
        Product.source.notin_(("legacy_group", "review_queue")),
    )


def resolve_active_product(db: Session, product: Product | None) -> Product | None:
    """Segue ``merged_into_id`` senza fidarsi di catene cicliche o incomplete."""
    seen: set[int] = set()
    current = product
    while current is not None and current.status == "merged" and current.merged_into_id:
        if current.id in seen or current.merged_into_id == current.id:
            return None
        seen.add(current.id)
        current = db.get(Product, current.merged_into_id)
    return current


def record_decision(
    db: Session,
    *,
    action: str,
    actor: str = "system",
    idempotency_key: str | None = None,
    **fields: Any,
) -> tuple[ProductMatchDecision, bool]:
    """Registra una decisione append-only, riusandola in caso di retry."""
    if idempotency_key:
        existing = db.scalar(
            select(ProductMatchDecision).where(
                ProductMatchDecision.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            return existing, False
    decision = ProductMatchDecision(
        uuid=str(uuid.uuid4()),
        action=action,
        actor=actor,
        idempotency_key=idempotency_key,
        algorithm_version=fields.pop("algorithm_version", ALGORITHM_VERSION),
        **fields,
    )
    db.add(decision)
    db.flush()
    return decision, True


def _counts(db: Session, column) -> dict[str, int]:
    rows = db.execute(select(column, func.count()).group_by(column)).all()
    return {str(key or "non_indicato"): int(count or 0) for key, count in rows}


def identity_diagnostics(db: Session) -> dict[str, Any]:
    """Fotografia aggregata, senza nomi/descrizioni, delle fondazioni identità."""
    report: dict[str, Any] = {}
    setting = db.get(AppSetting, IMPORT_REPORT_KEY)
    if setting and setting.value:
        try:
            parsed = json.loads(setting.value)
            if isinstance(parsed, dict):
                report = parsed
        except (TypeError, ValueError):
            report = {"errors": ["report_import_non_leggibile"]}

    unresolved = report.get("unresolved") if isinstance(report.get("unresolved"), dict) else {}
    unresolved_counts = {
        str(key): len(value) if isinstance(value, list) else int(value or 0)
        for key, value in unresolved.items()
    }
    errors = report.get("errors") if isinstance(report.get("errors"), list) else []
    return {
        "mode": get_product_identity_mode(db),
        "products": {
            "total": int(db.scalar(select(func.count()).select_from(Product)) or 0),
            "by_status": _counts(db, Product.status),
            "by_identity_state": _counts(db, Product.identity_state),
            "without_uuid": int(
                db.scalar(
                    select(func.count()).select_from(Product).where(
                        (Product.uuid.is_(None)) | (Product.uuid == "")
                    )
                )
                or 0
            ),
            "empty_canonical_name": int(
                db.scalar(
                    select(func.count()).select_from(Product).where(
                        (Product.nome_canonico.is_(None))
                        | (func.trim(Product.nome_canonico) == "")
                    )
                )
                or 0
            ),
        },
        "aliases": {
            "total": int(db.scalar(select(func.count()).select_from(ProductAlias)) or 0),
            "by_status": _counts(db, ProductAlias.status),
            "by_scope": _counts(db, ProductAlias.scope),
            "with_supplier_code": int(
                db.scalar(
                    select(func.count())
                    .select_from(ProductAlias)
                    .where(ProductAlias.supplier_code_normalized.is_not(None))
                )
                or 0
            ),
        },
        "invoice_rows_with_supplier_code": int(
            db.scalar(
                select(func.count())
                .select_from(InvoiceRow)
                .where(InvoiceRow.codice_articolo_normalizzato.is_not(None))
            )
            or 0
        ),
        "row_matches": {
            "total": int(db.scalar(select(func.count()).select_from(InvoiceRowMatch)) or 0),
            "by_status": _counts(db, InvoiceRowMatch.status),
        },
        "decisions": int(
            db.scalar(select(func.count()).select_from(ProductMatchDecision)) or 0
        ),
        "relationships": {
            "total": int(
                db.scalar(select(func.count()).select_from(ProductRelationship)) or 0
            ),
            "by_status": _counts(db, ProductRelationship.status),
        },
        "review_items": {
            "total": int(db.scalar(select(func.count()).select_from(ProductReviewItem)) or 0),
            "by_status": _counts(db, ProductReviewItem.status),
        },
        "configs": int(db.scalar(select(func.count()).select_from(ProductConfig)) or 0),
        "tracking": int(db.scalar(select(func.count()).select_from(ProductTracking)) or 0),
        "last_import": {
            "generated_at": report.get("generated_at"),
            "groups": report.get("groups", {}),
            "configs": report.get("configs", {}),
            "tracking": report.get("tracking", {}),
            "unresolved_counts": unresolved_counts,
            "errors": [str(error) for error in errors],
        },
    }
