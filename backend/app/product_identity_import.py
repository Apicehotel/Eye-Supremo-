"""Import idempotente delle identità legacy nelle fondazioni Fase 1.

I JSON in ``settings`` restano la fonte compatibile durante la transizione.
Questo import crea/aggiorna prodotti, alias, match e tabelle di configurazione,
ma non fonde prodotti esistenti e non inventa collegamenti ambigui. Con feature
flag ``off`` non riempie ``invoice_rows.product_id`` dove era vuoto, così
ricerca e report non cambiano comportamento visibile.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    AppSetting,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductConfig,
    ProductTracking,
)
from .normalization import normalize_text, parse_pack
from .product_identity import (
    ALGORITHM_VERSION,
    IMPORT_REPORT_KEY,
    MODE_KEY,
    ensure_alias_identity_fields,
    ensure_product_identity_fields,
    get_product_identity_mode,
    record_decision,
    resolve_active_product,
    set_alias_status,
)
from .product_variants import variant_info


def _load_setting(db: Session, key: str, default: Any, errors: list[str]) -> Any:
    setting = db.get(AppSetting, key)
    if setting is None or not setting.value:
        return default
    try:
        return json.loads(setting.value)
    except (TypeError, ValueError):
        errors.append(f"{key}_json_non_leggibile")
        return default


def _canonical_groups(raw: Any, errors: list[str]) -> list[list[str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        errors.append("product_groups_formato_non_valido")
        return []

    parent: dict[str, str] = {}

    def find(name: str) -> str:
        parent.setdefault(name, name)
        if parent[name] != name:
            parent[name] = find(parent[name])
        return parent[name]

    def union(left: str, right: str) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    valid_groups: list[list[str]] = []
    for group in raw:
        if not isinstance(group, (list, tuple)):
            errors.append("product_groups_gruppo_non_valido")
            continue
        names = list(
            dict.fromkeys(
                normalized
                for item in group
                if isinstance(item, str) and (normalized := normalize_text(item))
            )
        )
        if len(names) < 2:
            continue
        valid_groups.append(names)
        for name in names[1:]:
            union(names[0], name)

    merged: dict[str, set[str]] = defaultdict(set)
    for group in valid_groups:
        root = find(group[0])
        merged[root].update(group)
    return sorted((sorted(names) for names in merged.values()), key=lambda names: names[0])


def _infer_product_attributes(product: Product) -> None:
    """Attributi provvisori dal nome canonico; non sovrascrive valori esistenti."""
    info = variant_info(product.nome_canonico or "")
    if not product.gusto and info.get("flavor"):
        product.gusto = str(info["flavor"])[:120]
    if product.contenuto_quantita is None and info.get("content_value") is not None:
        product.contenuto_quantita = Decimal(str(info["content_value"]))
        product.contenuto_unita = str(info.get("content_unit") or "")[:20] or None
    if product.pezzi_confezione is None:
        pack = parse_pack(product.nome_canonico or "")
        if pack.count:
            product.pezzi_confezione = pack.count


def _product_candidates_by_name(db: Session) -> dict[str, set[int]]:
    candidates: dict[str, set[int]] = defaultdict(set)
    for product in db.scalars(select(Product)).all():
        ensure_product_identity_fields(product)
        for name in {product.nome_normalizzato, normalize_text(product.nome_canonico or "")}:
            if name:
                candidates[name].add(product.id)
    for alias in db.scalars(select(ProductAlias)).all():
        ensure_alias_identity_fields(alias)
        if alias.normalized:
            candidates[alias.normalized].add(alias.product_id)
    db.flush()
    return candidates


def _aliases_by_normalized(db: Session) -> dict[str, list[ProductAlias]]:
    aliases: dict[str, list[ProductAlias]] = defaultdict(list)
    for alias in db.scalars(select(ProductAlias).order_by(ProductAlias.id)).all():
        ensure_alias_identity_fields(alias)
        aliases[alias.normalized].append(alias)
    return aliases


def _upsert_match(
    db: Session,
    row: InvoiceRow,
    *,
    product_id: int | None,
    alias_id: int | None,
    status: str,
    method: str,
    evidence: dict[str, Any],
    score: Decimal | None = None,
) -> InvoiceRowMatch:
    match = db.scalar(
        select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
    )
    if match is None:
        match = InvoiceRowMatch(invoice_row_id=row.id)
        db.add(match)
    elif match.method not in {"legacy_group", "legacy_alias", "legacy_unknown"} and match.status in {
        "confirmed",
        "auto_high",
        "rejected",
    }:
        # Una decisione umana/matcher futura prevale sul backfill legacy.
        return match

    changed = (
        match.product_id != product_id
        or match.alias_id != alias_id
        or match.status != status
        or match.method != method
        or match.score != score
    )
    match.product_id = product_id
    match.alias_id = alias_id
    match.status = status
    match.method = method
    match.score = score
    match.algorithm_version = ALGORITHM_VERSION
    match.evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    match.decided_by = "migration"
    match.decided_at = datetime.now()
    if changed and match.id is not None:
        match.version = int(match.version or 1) + 1
        match.updated_at = datetime.now()
    db.flush()
    return match


def _import_groups(
    db: Session,
    groups: list[list[str]],
    *,
    mode: str,
    unresolved: dict[str, list[Any]],
) -> dict[str, int]:
    stats = {
        "groups": len(groups),
        "products_created": 0,
        "products_reused": 0,
        "aliases_created": 0,
        "aliases_updated": 0,
        "rows_matched": 0,
        "rows_product_id_filled": 0,
        "conflicts": 0,
    }
    candidates_by_name = _product_candidates_by_name(db)
    aliases_by_name = _aliases_by_normalized(db)
    grouped_names = {name for group in groups for name in group}

    for names in groups:
        candidate_ids = set().union(*(candidates_by_name.get(name, set()) for name in names))
        active_ids: set[int] = set()
        for candidate_id in candidate_ids:
            candidate = db.get(Product, candidate_id)
            active = resolve_active_product(db, candidate)
            if active is not None and active.status == "active":
                active_ids.add(active.id)
        if len(active_ids) > 1:
            stats["conflicts"] += 1
            unresolved["product_groups"].append(
                {"names": names, "reason": "prodotti_esistenti_distinti", "product_ids": sorted(active_ids)}
            )
            continue

        if active_ids:
            product = db.get(Product, next(iter(active_ids)))
            stats["products_reused"] += 1
        else:
            product = Product(
                nome_canonico=names[0],
                nome_normalizzato=names[0],
                status="active",
                identity_state="legacy",
                source="legacy_group",
            )
            ensure_product_identity_fields(product)
            _infer_product_attributes(product)
            db.add(product)
            db.flush()
            stats["products_created"] += 1
            for name in names:
                candidates_by_name[name].add(product.id)

        ensure_product_identity_fields(product)
        if product.identity_state == "provisional" and product.source == "legacy_group":
            product.identity_state = "legacy"
        _infer_product_attributes(product)

        group_aliases: dict[str, ProductAlias] = {}
        for name in names:
            existing = aliases_by_name.get(name, [])
            same_product = [alias for alias in existing if alias.product_id == product.id]
            other_products = [alias for alias in existing if alias.product_id != product.id]
            if other_products:
                stats["conflicts"] += 1
                unresolved["product_groups"].append(
                    {
                        "names": names,
                        "name": name,
                        "reason": "alias_gia_collegato_altro_prodotto",
                        "product_ids": sorted({alias.product_id for alias in other_products}),
                    }
                )
                continue
            if same_product:
                alias = same_product[0]
                if alias.status == "rejected":
                    stats["conflicts"] += 1
                    unresolved["product_groups"].append(
                        {"names": names, "name": name, "reason": "alias_rifiutato"}
                    )
                    continue
                before = (alias.status, alias.method, alias.scope, alias.confirmed)
                alias.scope = "global"
                alias.supplier_id = None
                alias.method = "legacy_group"
                alias.score = Decimal("1")
                alias.algorithm_version = ALGORITHM_VERSION
                alias.evidence_json = json.dumps(
                    {"source": "settings.product_groups", "group": names},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                alias.decided_by = "migration"
                alias.decided_at = datetime.now()
                set_alias_status(alias, "confirmed")
                if before != (alias.status, alias.method, alias.scope, alias.confirmed):
                    stats["aliases_updated"] += 1
            else:
                alias = ProductAlias(
                    product_id=product.id,
                    descrizione=name,
                    normalized=name,
                    scope="global",
                    status="confirmed",
                    confirmed=True,
                    method="legacy_group",
                    score=Decimal("1"),
                    algorithm_version=ALGORITHM_VERSION,
                    evidence_json=json.dumps(
                        {"source": "settings.product_groups", "group": names},
                        ensure_ascii=False,
                        sort_keys=True,
                    ),
                    decided_by="migration",
                    decided_at=datetime.now(),
                )
                ensure_alias_identity_fields(alias)
                db.add(alias)
                db.flush()
                aliases_by_name[name].append(alias)
                stats["aliases_created"] += 1
            group_aliases[name] = alias

        if not group_aliases:
            continue

        group_hash = hashlib.sha256(
            json.dumps(names, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        record_decision(
            db,
            action="import_legacy_group",
            actor="migration",
            source_key=names[0],
            product_id=product.id,
            after_json=json.dumps({"names": names}, ensure_ascii=False, sort_keys=True),
            evidence_json=json.dumps(
                {"source": "settings.product_groups"}, ensure_ascii=False, sort_keys=True
            ),
            idempotency_key=f"legacy-group:{group_hash}:{product.uuid}",
        )

        rows = db.execute(
            select(InvoiceRow, InvoiceRowPolicy)
            .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
            .where(InvoiceRow.descrizione_normalizzata.in_(list(group_aliases)))
        ).all()
        for row, policy in rows:
            if policy is not None and policy.analysis_status != "product":
                continue
            alias = group_aliases[row.descrizione_normalizzata]
            if row.product_id is None:
                filled = mode != "off"
                if filled:
                    row.product_id = product.id
                    stats["rows_product_id_filled"] += 1
                _upsert_match(
                    db,
                    row,
                    product_id=product.id,
                    alias_id=alias.id,
                    status="confirmed",
                    method="legacy_group",
                    score=Decimal("1"),
                    evidence={
                        "source": "settings.product_groups",
                        "filled_product_id": filled,
                        "mode": mode,
                    },
                )
                stats["rows_matched"] += 1
            elif row.product_id == product.id:
                _upsert_match(
                    db,
                    row,
                    product_id=product.id,
                    alias_id=alias.id,
                    status="confirmed",
                    method="legacy_group",
                    score=Decimal("1"),
                    evidence={"source": "settings.product_groups", "filled_product_id": False},
                )
                stats["rows_matched"] += 1
            else:
                stats["conflicts"] += 1
                _upsert_match(
                    db,
                    row,
                    product_id=row.product_id,
                    alias_id=alias.id,
                    status="conflict",
                    method="legacy_group",
                    evidence={
                        "source": "settings.product_groups",
                        "proposed_product_id": product.id,
                        "existing_product_id": row.product_id,
                    },
                )

    # Dual-write in rimozione: un nome tolto da tutti i gruppi non resta alias
    # confermato legacy. Le decisioni umane/matcher non vengono toccate.
    for alias in db.scalars(
        select(ProductAlias).where(
            ProductAlias.method == "legacy_group", ProductAlias.status == "confirmed"
        )
    ).all():
        if alias.normalized in grouped_names:
            continue
        set_alias_status(alias, "superseded")
        matches = db.scalars(
            select(InvoiceRowMatch).where(
                InvoiceRowMatch.alias_id == alias.id,
                InvoiceRowMatch.method == "legacy_group",
            )
        ).all()
        for match in matches:
            row = db.get(InvoiceRow, match.invoice_row_id)
            evidence = {}
            try:
                evidence = json.loads(match.evidence_json or "{}")
            except (TypeError, ValueError):
                evidence = {}
            if row is not None and evidence.get("filled_product_id") and row.product_id == match.product_id:
                row.product_id = None
            match.product_id = None
            match.status = "unmatched"
            match.evidence_json = json.dumps(
                {**evidence, "superseded_by": "settings.product_groups"},
                ensure_ascii=False,
                sort_keys=True,
            )
            match.updated_at = datetime.now()
            match.version = int(match.version or 1) + 1
    db.flush()
    return stats


def _backfill_legacy_rows(db: Session) -> dict[str, int]:
    stats = {"rows_legacy_unknown": 0, "rows_confirmed_alias": 0}
    aliases_by_name = _aliases_by_normalized(db)
    rows = db.scalars(
        select(InvoiceRow).where(InvoiceRow.product_id.is_not(None)).order_by(InvoiceRow.id)
    ).all()
    for row in rows:
        existing = db.scalar(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
        )
        if existing is not None:
            continue
        exact_aliases = [
            alias
            for alias in aliases_by_name.get(row.descrizione_normalizzata, [])
            if alias.product_id == row.product_id and alias.status == "confirmed"
        ]
        if len(exact_aliases) == 1:
            alias = exact_aliases[0]
            _upsert_match(
                db,
                row,
                product_id=row.product_id,
                alias_id=alias.id,
                status="confirmed",
                method="legacy_alias",
                score=Decimal("1"),
                evidence={"source": "product_aliases", "filled_product_id": False},
            )
            stats["rows_confirmed_alias"] += 1
        else:
            _upsert_match(
                db,
                row,
                product_id=row.product_id,
                alias_id=None,
                status="legacy_unknown",
                method="legacy_unknown",
                evidence={"source": "invoice_rows.product_id", "filled_product_id": False},
            )
            stats["rows_legacy_unknown"] += 1
    return stats


def _resolve_product_by_name(
    db: Session, candidates_by_name: dict[str, set[int]], *names: object
) -> tuple[Product | None, str | None]:
    candidate_ids: set[int] = set()
    for name in names:
        normalized = normalize_text(str(name or ""))
        if normalized:
            candidate_ids.update(candidates_by_name.get(normalized, set()))
    active: dict[int, Product] = {}
    for candidate_id in candidate_ids:
        product = resolve_active_product(db, db.get(Product, candidate_id))
        if product is not None and product.status == "active":
            active[product.id] = product
    if len(active) == 1:
        return next(iter(active.values())), None
    if len(active) > 1:
        return None, "ambiguo"
    return None, "non_trovato"


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result > 0 else None


def _import_configs(
    db: Session,
    raw: Any,
    candidates_by_name: dict[str, set[int]],
    unresolved: dict[str, list[Any]],
    errors: list[str],
) -> dict[str, int]:
    stats = {"total": 0, "resolved": 0, "unresolved": 0}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        errors.append("product_configs_formato_non_valido")
        raw = {}
    stats["total"] = len(raw)
    present_sources: set[str] = set()
    for source_name, value in raw.items():
        source = str(source_name)
        present_sources.add(source)
        if not isinstance(value, dict):
            stats["unresolved"] += 1
            unresolved["product_configs"].append({"source_name": source, "reason": "valore_non_valido"})
            continue
        product, reason = _resolve_product_by_name(
            db, candidates_by_name, source, value.get("configured_name")
        )
        if product is None:
            stats["unresolved"] += 1
            unresolved["product_configs"].append({"source_name": source, "reason": reason})
            continue
        config = db.get(ProductConfig, product.id)
        if config is None:
            config = ProductConfig(product_id=product.id)
            db.add(config)
        config.display_name = str(value.get("configured_name") or "").strip() or None
        config.manufacturer = str(value.get("manufacturer") or "").strip() or None
        config.category = str(value.get("category") or "").strip() or None
        config.subcategory = str(value.get("subcategory") or "").strip() or None
        config.pieces_per_pack = _decimal_or_none(value.get("pieces_per_pack"))
        config.normalization_unit = str(value.get("normalization_unit") or "").strip() or None
        config.source_name_legacy = source
        config.updated_at = datetime.now()
        config.version = int(config.version or 1) + 1 if config.created_at else 1
        stats["resolved"] += 1
    for config in db.scalars(select(ProductConfig)).all():
        if config.source_name_legacy and config.source_name_legacy not in present_sources:
            db.delete(config)
    db.flush()
    return stats


def _import_tracking(
    db: Session,
    raw: Any,
    candidates_by_name: dict[str, set[int]],
    unresolved: dict[str, list[Any]],
    errors: list[str],
) -> dict[str, int]:
    stats = {"total": 0, "resolved": 0, "unresolved": 0}
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        errors.append("product_tracking_formato_non_valido")
        raw = {}
    stats["total"] = len(raw)
    present_sources: set[str] = set()
    for source_name, value in raw.items():
        source = str(source_name)
        present_sources.add(source)
        enabled = bool(value.get("enabled")) if isinstance(value, dict) else bool(value)
        product, reason = _resolve_product_by_name(db, candidates_by_name, source)
        if product is None:
            stats["unresolved"] += 1
            unresolved["product_tracking"].append({"source_name": source, "reason": reason})
            continue
        tracking = db.get(ProductTracking, product.id)
        if tracking is None:
            tracking = ProductTracking(product_id=product.id)
            db.add(tracking)
        tracking.enabled = enabled
        tracking.source_name_legacy = source
        tracking.updated_at = datetime.now()
        tracking.version = int(tracking.version or 1) + 1 if tracking.created_at else 1
        stats["resolved"] += 1
    for tracking in db.scalars(select(ProductTracking)).all():
        if tracking.source_name_legacy and tracking.source_name_legacy not in present_sources:
            db.delete(tracking)
    db.flush()
    return stats


def import_legacy_product_identity(db: Session, *, commit: bool = True) -> dict[str, Any]:
    """Importa gruppi/config/monitoraggio legacy in modo idempotente.

    Il JSON originale non viene riscritto. Il report locale conserva nomi non
    risolti per diagnosi sul PC; la diagnostica Fase 0 ne espone solo conteggi.
    """
    errors: list[str] = []
    unresolved: dict[str, list[Any]] = {
        "product_groups": [],
        "product_configs": [],
        "product_tracking": [],
    }
    if db.get(AppSetting, MODE_KEY) is None:
        db.add(AppSetting(key=MODE_KEY, value="off"))
        db.flush()
    mode = get_product_identity_mode(db)

    # UUID/campi compatibilità anche per righe create prima della migrazione o
    # direttamente nei test con create_all.
    for product in db.scalars(select(Product)).all():
        ensure_product_identity_fields(product)
        _infer_product_attributes(product)
    for alias in db.scalars(select(ProductAlias)).all():
        ensure_alias_identity_fields(alias)
    db.flush()

    groups = _canonical_groups(
        _load_setting(db, "product_groups", [], errors), errors
    )
    group_stats = _import_groups(db, groups, mode=mode, unresolved=unresolved)
    backfill_stats = _backfill_legacy_rows(db)
    candidates_by_name = _product_candidates_by_name(db)
    config_stats = _import_configs(
        db,
        _load_setting(db, "product_configs", {}, errors),
        candidates_by_name,
        unresolved,
        errors,
    )
    tracking_stats = _import_tracking(
        db,
        _load_setting(db, "product_tracking", {}, errors),
        candidates_by_name,
        unresolved,
        errors,
    )

    report: dict[str, Any] = {
        "mode": mode,
        "groups": group_stats,
        "backfill": backfill_stats,
        "configs": config_stats,
        "tracking": tracking_stats,
        "unresolved": unresolved,
        "errors": sorted(set(errors)),
    }
    existing_setting = db.get(AppSetting, IMPORT_REPORT_KEY)
    previous: dict[str, Any] = {}
    if existing_setting and existing_setting.value:
        try:
            parsed = json.loads(existing_setting.value)
            if isinstance(parsed, dict):
                previous = parsed
        except (TypeError, ValueError):
            previous = {}
    previous_without_time = {k: v for k, v in previous.items() if k != "generated_at"}
    if previous_without_time == report and previous.get("generated_at"):
        report = previous
    else:
        report = {"generated_at": datetime.now().isoformat(timespec="seconds"), **report}
        value = json.dumps(report, ensure_ascii=False, sort_keys=True)
        if existing_setting is None:
            db.add(AppSetting(key=IMPORT_REPORT_KEY, value=value))
        else:
            existing_setting.value = value
    if commit:
        db.commit()
    else:
        db.flush()
    return report
