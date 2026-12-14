"""Coda decisionale identità prodotti (Fase 1, PR 3).

Le decisioni umane sono transazionali, idempotenti e reversibili. Il
servizio non fonde prodotti canonici: assegna un cluster a un prodotto
esistente/nuovo, registra varianti/diversi oppure rimanda il caso.

Semantica feature flag:
- ``off``: nessuna decisione/undo/creazione è consentita;
- ``shadow``: alias, match confermati, relazioni e cronologia vengono
  registrati, ma ``invoice_rows.product_id`` e i gruppi JSON legacy non
  vengono riempiti/aggiornati, così ricerca/report restano invariati;
- ``on``: le decisioni confermate riempiono anche ``product_id`` (solo
  dove non esiste un collegamento protetto) e aggiornano il dual-write
  ``settings.product_groups``. L'integrazione completa in ricerca/report/
  catalogo/ordini resta la PR 4.
"""
from __future__ import annotations

import json
import uuid
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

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
from .product_identity import (
    ensure_alias_identity_fields,
    ensure_product_identity_fields,
    get_product_identity_mode,
    record_decision,
    resolve_active_product,
    set_product_identity_mode,
)
from .product_matching import _cluster_key, _matcher_filled, _matcher_owned, _row_attributes
from .product_recognition import set_user_groups

REVIEW_ALGORITHM_VERSION = "review-v1"
ACTIONS = {"same", "assign", "create", "variants", "different", "snooze"}
DECISION_ACTIONS = {
    "same": "confirm_same",
    "assign": "assign_cluster",
    "create": "create_product_assign",
    "variants": "mark_variants",
    "different": "mark_different",
    "snooze": "snooze",
}
UNDOABLE_ACTIONS = set(DECISION_ACTIONS.values()) | {"create_product"}


class ReviewError(Exception):
    def __init__(self, status_code: int, code: str, message: str, **details: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value == value.to_integral() else str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(item) for item in value]
    return value


def _canonical(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _parse_json(value: str | None) -> dict[str, Any]:
    try:
        parsed = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _money(value: Any) -> float:
    return round(float(value or 0), 2)


def _decimal(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _reasons(item: ProductReviewItem) -> dict[str, Any]:
    return _parse_json(item.reasons_json)


def _require_decisions_enabled(db: Session) -> str:
    mode = get_product_identity_mode(db)
    if mode == "off":
        raise ReviewError(
            409,
            "identity_mode_off",
            "Identità prodotti disattivata: attiva shadow oppure on prima di decidere.",
            mode=mode,
        )
    return mode


def _active_product(db: Session, product_id: int | None) -> Product | None:
    if not product_id:
        return None
    product = db.get(Product, int(product_id))
    if product is None:
        return None
    resolved = resolve_active_product(db, product)
    if resolved is None or resolved.status != "active":
        return None
    return resolved


def _product_payload(product: Product | None) -> dict[str, Any] | None:
    if product is None:
        return None
    return {
        "id": product.id,
        "uuid": product.uuid,
        "name": product.nome_canonico,
        "normalized_name": product.nome_normalizzato,
        "brand": product.marca,
        "category": product.categoria,
        "subcategory": product.sottocategoria,
        "flavor": product.gusto,
        "content_quantity": _jsonable(product.contenuto_quantita),
        "content_unit": product.contenuto_unita,
        "pack_count": product.pezzi_confezione,
        "sale_unit": product.unita_vendita or product.unita_base,
        "identity_state": product.identity_state,
        "source": product.source,
        "status": product.status,
        "version": product.version,
    }


class ClusterContext:
    def __init__(self, db: Session, item: ProductReviewItem):
        self.db = db
        self.item = item
        self.reasons = _reasons(item)
        self.rows: list[InvoiceRow] = []
        self.excluded: list[dict[str, Any]] = []
        self.matches: dict[int, InvoiceRowMatch] = {}
        self.dates: dict[int, date] = {}
        self.hotel_ids: set[int] = set()
        self.supplier = db.get(Supplier, item.supplier_id) if item.supplier_id else None
        self._load()

    def _load(self) -> None:
        db, item = self.db, self.item
        stmt = (
            select(InvoiceRow, Invoice, InvoiceRowPolicy)
            .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
            .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
            .order_by(InvoiceRow.id)
        )
        if item.supplier_id:
            stmt = stmt.where(Invoice.supplier_id == item.supplier_id)
        else:
            row_ids = []
            for value in self.reasons.get("row_ids") or []:
                try:
                    row_ids.append(int(value))
                except (TypeError, ValueError):
                    continue
            stmt = stmt.where(InvoiceRow.id.in_(row_ids or [-1]))
        records = db.execute(stmt).all()
        matched: list[tuple[InvoiceRow, Invoice, InvoiceRowPolicy | None, str, Any]] = []
        for row, invoice, policy in records:
            normalized, attributes = _row_attributes(row)
            supplier_id = invoice.supplier_id
            if _cluster_key(supplier_id, normalized, attributes) != item.source_key:
                continue
            matched.append((row, invoice, policy, normalized, attributes))
        if not matched:
            raise ReviewError(
                409,
                "case_stale",
                "Il cluster del caso non è più presente: rigenera i candidati.",
                case_id=item.id,
            )
        row_ids = [row.id for row, *_ in matched]
        self.matches = {
            match.invoice_row_id: match
            for match in db.scalars(
                select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id.in_(row_ids))
            ).all()
        }
        # Hotel coinvolti, se i metadati fattura li dichiarano.
        from .models import InvoiceMeta

        invoice_ids = {invoice.id for _, invoice, *_ in matched}
        self.hotel_ids = {
            int(value)
            for value in db.scalars(
                select(InvoiceMeta.hotel_id).where(
                    InvoiceMeta.invoice_id.in_(invoice_ids),
                    InvoiceMeta.hotel_id.is_not(None),
                )
            ).all()
            if value
        }
        self.normalized = matched[0][3]
        self.attributes = matched[0][4]
        descriptions: Counter[str] = Counter()
        for row, invoice, policy, _normalized, _attributes in matched:
            self.dates[row.id] = invoice.data
            match = self.matches.get(row.id)
            if policy is not None and policy.analysis_status != "product":
                self.excluded.append({"row_id": row.id, "reason": "riga_non_prodotto"})
                continue
            protected = bool(
                (match is not None and not _matcher_owned(match))
                or (row.product_id is not None and not _matcher_filled(match, row))
            )
            if protected:
                self.excluded.append(
                    {
                        "row_id": row.id,
                        "reason": "decisione_o_collegamento_precedente",
                        "product_id": row.product_id or (match.product_id if match else None),
                    }
                )
                continue
            self.rows.append(row)
            descriptions[row.descrizione_originale] += 1
        self.representative = (
            descriptions.most_common(1)[0][0]
            if descriptions
            else str(self.reasons.get("representative_description") or self.normalized)
        )
        self.supplier_code_normalized = self.attributes.supplier_code
        self.supplier_code = next(
            (row.codice_articolo_fornitore for row in self.rows if row.codice_articolo_fornitore),
            None,
        )

    @property
    def row_ids(self) -> list[int]:
        return [row.id for row in self.rows]

    @property
    def spend(self) -> Decimal:
        return sum((abs(_decimal(row.totale_riga) or Decimal("0")) for row in self.rows), Decimal("0"))

    def changed_rows(self, action: str, target_id: int | None, mode: str) -> list[InvoiceRow]:
        if action == "snooze":
            return []
        changed = []
        for row in self.rows:
            match = self.matches.get(row.id)
            if action == "different":
                if (
                    match is None
                    or match.status != "rejected"
                    or match.product_id is not None
                    or (mode == "on" and row.product_id == target_id)
                ):
                    changed.append(row)
            elif action in {"same", "assign", "create", "variants"}:
                # Per create/variants il prodotto sorgente non esiste ancora:
                # tutte le righe eleggibili riceveranno un nuovo match umano.
                if target_id is None:
                    changed.append(row)
                elif (
                    match is None
                    or match.status != "confirmed"
                    or match.product_id != target_id
                    or (mode == "on" and row.product_id != target_id)
                ):
                    changed.append(row)
        return changed


def _load_groups(db: Session) -> tuple[list[list[str]], bool]:
    setting = db.get(AppSetting, "product_groups")
    if setting is None or not str(setting.value or "").strip():
        return [], True
    try:
        parsed = json.loads(setting.value)
    except (TypeError, ValueError):
        return [], False
    if not isinstance(parsed, list) or not all(
        isinstance(group, list) and all(isinstance(name, str) for name in group)
        for group in parsed
    ):
        return [], False
    return [list(group) for group in parsed], True


def _groups_after(
    groups: list[list[str]], action: str, source_name: str, target_name: str | None
) -> list[list[str]]:
    source = normalize_text(source_name)
    target = normalize_text(target_name or "")
    if action in {"same", "assign", "create"} and source and target and source != target:
        joined = {source, target}
        rest = []
        for group in groups:
            if joined & set(group):
                joined |= set(group)
            else:
                rest.append(group)
        return [*rest, sorted(joined)]
    if action in {"variants", "different"} and source and target:
        result = []
        for group in groups:
            if source in group and target in group:
                group = [name for name in group if name != source]
            if len(group) >= 2:
                result.append(group)
        return result
    return groups


def _validate_payload(payload: dict[str, Any]) -> dict[str, Any]:
    action = str(payload.get("action") or "").strip().lower()
    if action not in ACTIONS:
        raise ReviewError(422, "invalid_action", "Azione non valida.")
    target_id = payload.get("target_product_id")
    if target_id is not None:
        try:
            target_id = int(target_id)
        except (TypeError, ValueError):
            raise ReviewError(422, "invalid_target", "Prodotto destinazione non valido.") from None
        if target_id <= 0:
            raise ReviewError(422, "invalid_target", "Prodotto destinazione non valido.")
    snooze_days = payload.get("snooze_days", 30)
    try:
        snooze_days = int(snooze_days)
    except (TypeError, ValueError):
        raise ReviewError(422, "invalid_snooze", "Giorni di rimando non validi.") from None
    if action == "snooze" and not 1 <= snooze_days <= 365:
        raise ReviewError(422, "invalid_snooze", "Il rimando deve essere tra 1 e 365 giorni.")
    product = payload.get("product") if isinstance(payload.get("product"), dict) else {}
    return {
        "action": action,
        "target_product_id": target_id,
        "snooze_days": snooze_days,
        "reason": str(payload.get("reason") or "").strip()[:1000] or None,
        "product": product,
    }


def _target_for(
    db: Session, item: ProductReviewItem, data: dict[str, Any]
) -> Product | None:
    action = data["action"]
    if action in {"create", "snooze"}:
        return None
    target_id = data["target_product_id"] or item.candidate_product_id
    target = _active_product(db, target_id)
    if target is None:
        raise ReviewError(
            422,
            "target_required",
            "Seleziona un prodotto attivo oppure crea un nuovo prodotto.",
        )
    return target


def preview_decision(
    db: Session, item: ProductReviewItem, payload: dict[str, Any]
) -> dict[str, Any]:
    mode = _require_decisions_enabled(db)
    data = _validate_payload(payload)
    action = data["action"]
    cluster = ClusterContext(db, item)
    target = _target_for(db, item, data)
    target_id = target.id if target else None
    changed = cluster.changed_rows(action, target_id, mode)
    groups, groups_valid = _load_groups(db)
    target_name = target.nome_canonico if target else str(data["product"].get("name") or cluster.representative)
    groups_after = _groups_after(groups, action, cluster.normalized, target_name)
    warnings: list[str] = []
    if item.status not in {"open", "applied", "snoozed"}:
        warnings.append("Il caso non è più aperto.")
    if cluster.excluded:
        warnings.append(
            f"{len(cluster.excluded)} righe escluse perché già decise/collegate o non prodotto."
        )
    hard = cluster.reasons.get("hard_conflicts") or []
    if action in {"same", "assign"} and hard:
        warnings.append("Il matcher segnala conflitti duri: la conferma umana li supera esplicitamente.")
    if action == "variants":
        warnings.append("Verrà creato/assegnato un prodotto sorgente distinto e collegato come variante.")
    if mode == "shadow" and action in {"same", "assign", "create", "variants"}:
        warnings.append(
            "In shadow la decisione viene registrata ma product_id e gruppi legacy non cambiano finché non passi a on."
        )
    if not groups_valid:
        warnings.append("Gruppi legacy non leggibili: il dual-write JSON verrà saltato senza cancellarli.")
    dates = [cluster.dates[row.id] for row in cluster.rows if cluster.dates.get(row.id)]
    return {
        "case_id": item.id,
        "case_version": item.version,
        "mode": mode,
        "action": action,
        "representative_description": cluster.representative,
        "normalized": cluster.normalized,
        "supplier_id": item.supplier_id,
        "supplier_name": cluster.supplier.ragione_sociale if cluster.supplier else cluster.reasons.get("supplier_name"),
        "supplier_code": cluster.supplier_code,
        "target_product": _product_payload(target),
        "creates_product": action in {"create", "variants"},
        "affected_rows": len(cluster.rows),
        "affected_spend_eur": _money(cluster.spend),
        "changed_rows": len(changed),
        "changed_spend_eur": _money(
            sum((abs(_decimal(row.totale_riga) or Decimal("0")) for row in changed), Decimal("0"))
        ),
        "excluded_rows": len(cluster.excluded),
        "excluded": cluster.excluded[:50],
        "suppliers": 1 if item.supplier_id else 0,
        "hotels": len(cluster.hotel_ids),
        "first_seen_at": min(dates).isoformat() if dates else None,
        "last_seen_at": max(dates).isoformat() if dates else None,
        "snooze_days": data["snooze_days"] if action == "snooze" else None,
        "legacy_groups_will_update": bool(mode == "on" and groups_valid and groups_after != groups),
        "warnings": warnings,
        "row_ids": cluster.row_ids,
    }


# --- Snapshot / undo -------------------------------------------------------

_ENTITY_FIELDS: dict[str, tuple[type, tuple[str, ...]]] = {
    "products": (
        Product,
        (
            "nome_canonico", "nome_normalizzato", "categoria", "sottocategoria", "marca",
            "gusto", "contenuto_quantita", "contenuto_unita", "pezzi_confezione",
            "unita_vendita", "codice", "unita_base", "status", "merged_into_id",
            "identity_state", "source", "note", "version",
        ),
    ),
    "aliases": (
        ProductAlias,
        (
            "product_id", "supplier_id", "descrizione", "normalized", "supplier_code",
            "supplier_code_normalized", "scope", "status", "confirmed", "method", "score",
            "algorithm_version", "evidence_json", "decided_by", "decided_at", "valid_from",
            "valid_to", "version",
        ),
    ),
    "relationships": (
        ProductRelationship,
        (
            "source_product_id", "target_product_id", "relation_type", "status", "method",
            "score", "evidence_json", "decided_by", "decided_at", "version",
        ),
    ),
    "matches": (
        InvoiceRowMatch,
        (
            "invoice_row_id", "product_id", "alias_id", "status", "method", "score",
            "algorithm_version", "evidence_json", "decided_by", "decided_at", "version",
        ),
    ),
    "review_items": (
        ProductReviewItem,
        (
            "status", "snoozed_until", "decision_id", "version", "impact_spend_eur",
            "impact_rows", "impact_suppliers", "impact_hotels", "last_seen_at",
            "priority_score", "score", "confidence_band", "case_type", "reasons_json",
            "algorithm_version",
        ),
    ),
}


def _entity_snapshot(entity: Any, fields: tuple[str, ...]) -> dict[str, Any]:
    return {"id": entity.id, **{field: _jsonable(getattr(entity, field)) for field in fields}}


def _snapshot(
    db: Session,
    *,
    product_ids: set[int],
    alias_ids: set[int],
    relationship_ids: set[int],
    match_ids: set[int],
    review_ids: set[int],
    row_ids: list[int],
) -> dict[str, Any]:
    ids_by_key = {
        "products": product_ids,
        "aliases": alias_ids,
        "relationships": relationship_ids,
        "matches": match_ids,
        "review_items": review_ids,
    }
    snapshot: dict[str, Any] = {}
    for key, (model, fields) in _ENTITY_FIELDS.items():
        ids = sorted(ids_by_key[key])
        entities = (
            db.scalars(select(model).where(model.id.in_(ids)).order_by(model.id)).all()
            if ids
            else []
        )
        snapshot[key] = [_entity_snapshot(entity, fields) for entity in entities]
    rows = (
        db.execute(
            select(InvoiceRow.id, InvoiceRow.product_id)
            .where(InvoiceRow.id.in_(row_ids))
            .order_by(InvoiceRow.id)
        ).all()
        if row_ids
        else []
    )
    snapshot["invoice_rows"] = [
        {"id": row_id, "product_id": product_id} for row_id, product_id in rows
    ]
    setting = db.get(AppSetting, "product_groups")
    snapshot["settings"] = {
        "product_groups": setting.value if setting else None,
        "product_groups_present": setting is not None,
    }
    return snapshot


def _coerce_field(model: type, field: str, value: Any) -> Any:
    if value is None:
        return None
    column = model.__table__.columns[field]
    type_name = column.type.__class__.__name__.lower()
    if "datetime" in type_name and isinstance(value, str):
        return datetime.fromisoformat(value)
    if type_name == "date" and isinstance(value, str):
        return date.fromisoformat(value)
    if "numeric" in type_name:
        return _decimal(value)
    if "boolean" in type_name:
        return bool(value)
    if "integer" in type_name:
        return int(value)
    return value


def _restore_snapshot(db: Session, before: dict[str, Any], after: dict[str, Any]) -> None:
    # Entità create dalla decisione: non cancellare prodotti/alias/relazioni
    # referenziati dalla cronologia; rendili inattivi. I match creati sono
    # stato corrente e possono essere rimossi.
    for key, (model, fields) in _ENTITY_FIELDS.items():
        before_by_id = {int(item["id"]): item for item in before.get(key) or []}
        after_ids = {int(item["id"]) for item in after.get(key) or []}
        for entity_id in sorted(after_ids - set(before_by_id)):
            entity = db.get(model, entity_id)
            if entity is None:
                continue
            if key == "products":
                entity.status = "archived"
                entity.merged_into_id = None
                entity.identity_state = "provisional"
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
            elif key == "aliases":
                entity.status = "superseded"
                entity.confirmed = False
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
            elif key == "relationships":
                entity.status = "superseded"
                entity.version = int(entity.version or 1) + 1
                entity.updated_at = datetime.now()
            elif key == "matches":
                db.delete(entity)
        for entity_id, values in before_by_id.items():
            entity = db.get(model, entity_id)
            if entity is None:
                continue
            for field in fields:
                if field in values:
                    setattr(entity, field, _coerce_field(model, field, values[field]))
            if hasattr(entity, "updated_at"):
                entity.updated_at = datetime.now()
    db.flush()
    for values in before.get("invoice_rows") or []:
        row = db.get(InvoiceRow, int(values["id"]))
        if row is not None:
            row.product_id = values.get("product_id")
    settings = before.get("settings") or {}
    setting = db.get(AppSetting, "product_groups")
    if settings.get("product_groups_present"):
        if setting is None:
            db.add(AppSetting(key="product_groups", value=settings.get("product_groups")))
        else:
            setting.value = settings.get("product_groups")
    elif setting is not None:
        db.delete(setting)
    db.flush()
    groups, valid = _load_groups(db)
    set_user_groups(groups if valid else [])


def _decision_touched(decision: ProductMatchDecision) -> dict[str, set[int]]:
    after = _parse_json(decision.after_json)
    snapshot = after.get("snapshot") if isinstance(after.get("snapshot"), dict) else {}
    touched: dict[str, set[int]] = {}
    for key in ("products", "aliases", "relationships", "matches", "review_items", "invoice_rows"):
        touched[key] = {
            int(item["id"])
            for item in snapshot.get(key) or []
            if isinstance(item, dict) and item.get("id") is not None
        }
    if decision.product_id:
        touched["products"].add(decision.product_id)
    if decision.related_product_id:
        touched["products"].add(decision.related_product_id)
    if decision.alias_id:
        touched["aliases"].add(decision.alias_id)
    return touched


def _active_decision_ids(db: Session) -> set[int]:
    undone = {
        int(value)
        for value in db.scalars(
            select(ProductMatchDecision.undo_of_id).where(
                ProductMatchDecision.action == "undo",
                ProductMatchDecision.undo_of_id.is_not(None),
            )
        ).all()
        if value
    }
    return {
        int(value)
        for value in db.scalars(select(ProductMatchDecision.id)).all()
        if int(value) not in undone
    }


def _dependency_blockers(
    db: Session, decision: ProductMatchDecision
) -> list[ProductMatchDecision]:
    active = _active_decision_ids(db)
    touched = _decision_touched(decision)
    blockers = []
    later = db.scalars(
        select(ProductMatchDecision)
        .where(ProductMatchDecision.id > decision.id)
        .order_by(ProductMatchDecision.id)
    ).all()
    for other in later:
        if other.id not in active or other.action in {"undo", "set_identity_mode"}:
            continue
        if decision.source_key and other.source_key == decision.source_key:
            blockers.append(other)
            continue
        other_touched = _decision_touched(other)
        if any(touched[key] & other_touched[key] for key in touched):
            blockers.append(other)
    return blockers


def serialize_decision(
    db: Session, decision: ProductMatchDecision, *, include_undoable: bool = False
) -> dict[str, Any]:
    after = _parse_json(decision.after_json)
    summary = after.get("summary") if isinstance(after.get("summary"), dict) else {}
    product = db.get(Product, decision.product_id) if decision.product_id else None
    related = (
        db.get(Product, decision.related_product_id)
        if decision.related_product_id
        else None
    )
    payload = {
        "id": decision.id,
        "uuid": decision.uuid,
        "action": decision.action,
        "actor": decision.actor,
        "reason": decision.reason,
        "source_key": decision.source_key,
        "product_id": decision.product_id,
        "product_name": product.nome_canonico if product else summary.get("product_name"),
        "related_product_id": decision.related_product_id,
        "related_product_name": related.nome_canonico if related else summary.get("related_product_name"),
        "alias_id": decision.alias_id,
        "undo_of_id": decision.undo_of_id,
        "created_at": decision.created_at.isoformat() if decision.created_at else None,
        "summary": summary,
    }
    if include_undoable:
        active = decision.id in _active_decision_ids(db)
        blockers = _dependency_blockers(db, decision) if active else []
        payload["undoable"] = bool(
            active and decision.action in UNDOABLE_ACTIONS and not blockers
        )
        payload["undo_blocked_by"] = [item.id for item in blockers]
    return payload


def _find_alias_conflicts(
    db: Session, cluster: ClusterContext, target: Product
) -> list[ProductAlias]:
    return db.scalars(
        select(ProductAlias).where(
            ProductAlias.normalized == cluster.normalized[:300],
            ProductAlias.scope == "supplier",
            ProductAlias.supplier_id == cluster.item.supplier_id,
            ProductAlias.product_id != target.id,
            ProductAlias.status == "confirmed",
        )
    ).all()


def _upsert_alias(
    db: Session,
    cluster: ClusterContext,
    product: Product,
    *,
    status: str,
    actor: str,
    decision_id: int,
) -> ProductAlias:
    conflicts = _find_alias_conflicts(db, cluster, product)
    human_conflicts = [alias for alias in conflicts if alias.method != "matcher"]
    if status == "confirmed" and human_conflicts:
        raise ReviewError(
            409,
            "alias_conflict",
            "Esiste già un alias umano confermato verso un altro prodotto: annulla o correggi quella decisione.",
            alias_ids=[alias.id for alias in human_conflicts],
        )
    for alias in conflicts:
        if alias.method == "matcher":
            alias.status = "superseded"
            alias.confirmed = False
            alias.version = int(alias.version or 1) + 1
            alias.updated_at = datetime.now()
    code_normalized = cluster.supplier_code_normalized
    alias = db.scalar(
        select(ProductAlias).where(
            ProductAlias.product_id == product.id,
            ProductAlias.normalized == cluster.normalized[:300],
            ProductAlias.scope == "supplier",
            ProductAlias.supplier_id == cluster.item.supplier_id,
            func.coalesce(ProductAlias.supplier_code_normalized, "") == (code_normalized or ""),
        )
    )
    if alias is None:
        alias = ProductAlias(
            uuid=str(uuid.uuid4()),
            product_id=product.id,
            supplier_id=cluster.item.supplier_id,
            descrizione=cluster.representative[:300],
            normalized=cluster.normalized[:300],
            supplier_code=cluster.supplier_code,
            supplier_code_normalized=code_normalized,
            scope="supplier",
            status=status,
            confirmed=status == "confirmed",
            method="human_review",
            score=Decimal("1"),
            algorithm_version=REVIEW_ALGORITHM_VERSION,
            decided_by=actor,
            decided_at=datetime.now(),
        )
        ensure_alias_identity_fields(alias)
        db.add(alias)
        db.flush()
    else:
        alias.descrizione = cluster.representative[:300]
        alias.supplier_code = cluster.supplier_code or alias.supplier_code
        alias.supplier_code_normalized = code_normalized or alias.supplier_code_normalized
        alias.status = status
        alias.confirmed = status == "confirmed"
        alias.method = "human_review"
        alias.score = Decimal("1")
        alias.algorithm_version = REVIEW_ALGORITHM_VERSION
        alias.decided_by = actor
        alias.decided_at = datetime.now()
        alias.valid_from = None
        alias.valid_to = None
        alias.version = int(alias.version or 1) + 1
        alias.updated_at = datetime.now()
    alias.evidence_json = _canonical(
        {
            "source": "human_review",
            "decision_id": decision_id,
            "source_key": cluster.item.source_key,
            "representative_description": cluster.representative,
        }
    )
    return alias


def _create_product_from_cluster(
    db: Session, cluster: ClusterContext, fields: dict[str, Any]
) -> Product:
    attrs = cluster.attributes
    name = str(fields.get("name") or cluster.representative).strip()[:240]
    if not name:
        raise ReviewError(422, "invalid_product", "Il nome del nuovo prodotto è obbligatorio.")
    product = Product(
        uuid=str(uuid.uuid4()),
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        categoria=str(fields.get("category") or attrs.category or "")[:100] or None,
        sottocategoria=str(fields.get("subcategory") or attrs.subcategory or "")[:100] or None,
        marca=str(fields.get("brand") or attrs.brand or "")[:100] or None,
        gusto=str(fields.get("flavor") or " + ".join(attrs.flavors) or "")[:120] or None,
        contenuto_quantita=_decimal(fields.get("content_quantity")) or attrs.content_quantity,
        contenuto_unita=str(fields.get("content_unit") or attrs.content_unit or "")[:20] or None,
        pezzi_confezione=int(fields["pack_count"]) if str(fields.get("pack_count") or "").isdigit() else attrs.pack_count,
        unita_vendita=str(fields.get("sale_unit") or attrs.sale_unit or "")[:30] or None,
        unita_base=str(fields.get("sale_unit") or attrs.sale_unit or "")[:20] or None,
        status="active",
        identity_state="confirmed",
        source="review_queue",
        note=str(fields.get("note") or "")[:1000] or None,
    )
    ensure_product_identity_fields(product)
    db.add(product)
    db.flush()
    return product


def _upsert_relationship(
    db: Session,
    source: Product,
    target: Product,
    *,
    relation_type: str,
    actor: str,
    decision_id: int,
    source_key: str,
) -> ProductRelationship:
    if relation_type in {"not_same", "same_family", "substitute"} and source.id > target.id:
        source, target = target, source
    relationship = db.scalar(
        select(ProductRelationship).where(
            ProductRelationship.source_product_id == source.id,
            ProductRelationship.target_product_id == target.id,
            ProductRelationship.relation_type == relation_type,
        )
    )
    if relationship is None:
        relationship = ProductRelationship(
            uuid=str(uuid.uuid4()),
            source_product_id=source.id,
            target_product_id=target.id,
            relation_type=relation_type,
            status="confirmed",
            method="human_review",
            score=Decimal("1"),
            decided_by=actor,
            decided_at=datetime.now(),
        )
        db.add(relationship)
        db.flush()
    else:
        relationship.status = "confirmed"
        relationship.method = "human_review"
        relationship.score = Decimal("1")
        relationship.decided_by = actor
        relationship.decided_at = datetime.now()
        relationship.version = int(relationship.version or 1) + 1
        relationship.updated_at = datetime.now()
    relationship.evidence_json = _canonical(
        {"source": "human_review", "decision_id": decision_id, "source_key": source_key}
    )
    return relationship


def apply_decision(
    db: Session,
    item: ProductReviewItem,
    payload: dict[str, Any],
    *,
    actor: str,
) -> dict[str, Any]:
    mode = _require_decisions_enabled(db)
    idempotency_key = str(payload.get("idempotency_key") or "").strip()
    if not idempotency_key or len(idempotency_key) > 120:
        raise ReviewError(422, "idempotency_required", "Chiave di idempotenza obbligatoria.")
    data = _validate_payload(payload)
    existing = db.scalar(
        select(ProductMatchDecision).where(
            ProductMatchDecision.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        if (
            existing.source_key != item.source_key
            or existing.action != DECISION_ACTIONS[data["action"]]
            or existing.actor != actor
        ):
            raise ReviewError(
                409,
                "idempotency_conflict",
                "La chiave di idempotenza è già stata usata per un'altra decisione.",
            )
        return {
            "decision": serialize_decision(db, existing, include_undoable=True),
            "idempotent_replay": True,
            "case_id": item.id,
            "case_status": item.status,
            "case_version": item.version,
        }
    expected_version = payload.get("expected_version")
    try:
        expected_version = int(expected_version)
    except (TypeError, ValueError):
        raise ReviewError(422, "expected_version_required", "Versione attesa del caso obbligatoria.") from None
    if expected_version != int(item.version or 1):
        raise ReviewError(
            409,
            "version_conflict",
            "Il caso è cambiato: ricarica la coda prima di decidere.",
            expected_version=expected_version,
            current_version=item.version,
        )
    if item.status not in {"open", "applied", "snoozed"}:
        raise ReviewError(409, "case_not_open", "Il caso non è più aperto.")

    preview = preview_decision(db, item, payload)
    cluster = ClusterContext(db, item)
    target = _target_for(db, item, data)
    action = data["action"]

    related_items = db.scalars(
        select(ProductReviewItem).where(ProductReviewItem.source_key == item.source_key)
    ).all()
    product_ids = {item.candidate_product_id, target.id if target else None}
    product_ids.discard(None)
    alias_ids = {
        alias.id
        for alias in db.scalars(
            select(ProductAlias).where(
                ProductAlias.normalized == cluster.normalized[:300],
                ProductAlias.scope == "supplier",
                ProductAlias.supplier_id == item.supplier_id,
            )
        ).all()
    }
    relationship_ids = {
        rel.id
        for rel in db.scalars(
            select(ProductRelationship).where(
                or_(
                    ProductRelationship.source_product_id.in_(product_ids or {-1}),
                    ProductRelationship.target_product_id.in_(product_ids or {-1}),
                )
            )
        ).all()
    } if product_ids else set()
    before = _snapshot(
        db,
        product_ids={int(value) for value in product_ids},
        alias_ids=alias_ids,
        relationship_ids=relationship_ids,
        match_ids={match.id for match in cluster.matches.values()},
        review_ids={related.id for related in related_items},
        row_ids=cluster.row_ids,
    )
    decision, created = record_decision(
        db,
        action=DECISION_ACTIONS[action],
        actor=actor,
        reason=data["reason"],
        source_key=item.source_key,
        product_id=target.id if target and action != "variants" else None,
        related_product_id=target.id if target and action == "variants" else None,
        before_json=_canonical(before),
        evidence_json=_canonical({"preview": preview, "case_id": item.id}),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
    )
    if not created:  # gara con retry identico
        db.rollback()
        return apply_decision(db, item, payload, actor=actor)

    source_product: Product | None = None
    alias: ProductAlias | None = None
    relationship: ProductRelationship | None = None
    now = datetime.now()
    if action == "snooze":
        item.status = "snoozed"
        item.snoozed_until = now + timedelta(days=data["snooze_days"])
        item.decision_id = decision.id
        item.version = int(item.version or 1) + 1
        item.updated_at = now
    elif action == "different":
        assert target is not None
        alias = _upsert_alias(
            db, cluster, target, status="rejected", actor=actor, decision_id=decision.id
        )
        decision.alias_id = alias.id
        for row in cluster.rows:
            match = cluster.matches.get(row.id)
            if match is None:
                match = InvoiceRowMatch(invoice_row_id=row.id)
                db.add(match)
                cluster.matches[row.id] = match
            match.product_id = None
            match.alias_id = alias.id
            match.status = "rejected"
            match.method = "human_review"
            match.score = Decimal("1")
            match.algorithm_version = REVIEW_ALGORITHM_VERSION
            match.decided_by = actor
            match.decided_at = now
            match.evidence_json = _canonical(
                {
                    "source": "human_review",
                    "decision_id": decision.id,
                    "source_key": item.source_key,
                    "rejected_product_id": target.id,
                    "filled_product_id": False,
                }
            )
            match.version = int(match.version or 1) + 1 if match.id else 1
            match.updated_at = now
            if mode == "on" and row.product_id == target.id:
                row.product_id = None
        item.status = "resolved"
        item.snoozed_until = None
        item.decision_id = decision.id
        item.version = int(item.version or 1) + 1
        item.updated_at = now
    else:
        if action == "create":
            source_product = _create_product_from_cluster(db, cluster, data["product"])
            target = source_product
            decision.product_id = target.id
        elif action == "variants":
            assert target is not None
            source_product = _create_product_from_cluster(db, cluster, data["product"])
            decision.product_id = source_product.id
            decision.related_product_id = target.id
            relationship = _upsert_relationship(
                db,
                source_product,
                target,
                relation_type="variant_of",
                actor=actor,
                decision_id=decision.id,
                source_key=item.source_key,
            )
            target = source_product
        assert target is not None
        if target.identity_state != "confirmed":
            target.identity_state = "confirmed"
            target.version = int(target.version or 1) + 1
            target.updated_at = now
        alias = _upsert_alias(
            db, cluster, target, status="confirmed", actor=actor, decision_id=decision.id
        )
        decision.alias_id = alias.id
        for row in cluster.rows:
            match = cluster.matches.get(row.id)
            if match is None:
                match = InvoiceRowMatch(invoice_row_id=row.id)
                db.add(match)
                cluster.matches[row.id] = match
            filled = bool(mode == "on" and row.product_id != target.id)
            if mode == "on":
                row.product_id = target.id
            match.product_id = target.id
            match.alias_id = alias.id
            match.status = "confirmed"
            match.method = "human_review"
            match.score = Decimal("1")
            match.algorithm_version = REVIEW_ALGORITHM_VERSION
            match.decided_by = actor
            match.decided_at = now
            match.evidence_json = _canonical(
                {
                    "source": "human_review",
                    "decision_id": decision.id,
                    "source_key": item.source_key,
                    "filled_product_id": filled,
                    "filled_by": "human_review" if filled else None,
                    "mode_at_decision": mode,
                }
            )
            match.version = int(match.version or 1) + 1 if match.id else 1
            match.updated_at = now
        for related in related_items:
            if related.status in {"open", "applied", "snoozed"}:
                related.status = "resolved"
                related.snoozed_until = None
                related.decision_id = decision.id
                related.version = int(related.version or 1) + 1
                related.updated_at = now

    if mode == "on" and action != "snooze":
        groups, groups_valid = _load_groups(db)
        if groups_valid:
            target_name = (
                source_product.nome_canonico
                if action == "variants" and source_product
                else target.nome_canonico if target else cluster.representative
            )
            # Per varianti/diversi il confronto legacy è col candidato, non
            # col nuovo prodotto sorgente.
            legacy_target = (
                _active_product(db, decision.related_product_id)
                if action == "variants"
                else target
            )
            groups_after = _groups_after(
                groups,
                action,
                cluster.normalized,
                legacy_target.nome_canonico if legacy_target else target_name,
            )
            if groups_after != groups:
                setting = db.get(AppSetting, "product_groups")
                value = json.dumps(groups_after, ensure_ascii=False)
                if setting is None:
                    db.add(AppSetting(key="product_groups", value=value))
                else:
                    setting.value = value
                set_user_groups(groups_after)

    db.flush()
    after_ids = {
        "product_ids": {int(value) for value in product_ids}
        | ({source_product.id} if source_product else set())
        | ({target.id} if target else set()),
        "alias_ids": alias_ids | ({alias.id} if alias else set()),
        "relationship_ids": relationship_ids | ({relationship.id} if relationship else set()),
        "match_ids": {match.id for match in cluster.matches.values() if match.id},
        "review_ids": {related.id for related in related_items},
    }
    after_snapshot = _snapshot(db, row_ids=cluster.row_ids, **after_ids)
    summary = {
        "action": action,
        "mode": mode,
        "case_id": item.id,
        "representative_description": cluster.representative,
        "product_name": target.nome_canonico if target else None,
        "related_product_name": (
            _active_product(db, decision.related_product_id).nome_canonico
            if decision.related_product_id and _active_product(db, decision.related_product_id)
            else None
        ),
        "affected_rows": preview["affected_rows"],
        "affected_spend_eur": preview["affected_spend_eur"],
        "changed_rows": preview["changed_rows"],
        "changed_spend_eur": preview["changed_spend_eur"],
        "excluded_rows": preview["excluded_rows"],
        "snooze_days": data["snooze_days"] if action == "snooze" else None,
        "snoozed_until": item.snoozed_until.isoformat() if item.snoozed_until else None,
    }
    decision.after_json = _canonical({"summary": summary, "snapshot": after_snapshot})
    db.commit()
    db.refresh(item)
    db.refresh(decision)
    return {
        "decision": serialize_decision(db, decision, include_undoable=True),
        "idempotent_replay": False,
        "case_id": item.id,
        "case_status": item.status,
        "case_version": item.version,
        "preview": preview,
    }


def create_product(
    db: Session, fields: dict[str, Any], *, actor: str, idempotency_key: str
) -> dict[str, Any]:
    mode = _require_decisions_enabled(db)
    if not idempotency_key or len(idempotency_key) > 120:
        raise ReviewError(422, "idempotency_required", "Chiave di idempotenza obbligatoria.")
    existing = db.scalar(
        select(ProductMatchDecision).where(
            ProductMatchDecision.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        if existing.action != "create_product" or existing.actor != actor:
            raise ReviewError(409, "idempotency_conflict", "Chiave già usata per un'altra decisione.")
        product = db.get(Product, existing.product_id) if existing.product_id else None
        return {
            "product": _product_payload(product),
            "decision": serialize_decision(db, existing, include_undoable=True),
            "idempotent_replay": True,
        }
    name = str(fields.get("name") or "").strip()[:240]
    if not name:
        raise ReviewError(422, "invalid_product", "Il nome del prodotto è obbligatorio.")
    before = _snapshot(
        db, product_ids=set(), alias_ids=set(), relationship_ids=set(),
        match_ids=set(), review_ids=set(), row_ids=[],
    )
    decision, _created = record_decision(
        db,
        action="create_product",
        actor=actor,
        before_json=_canonical(before),
        evidence_json=_canonical({"mode": mode}),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
    )
    product = Product(
        uuid=str(uuid.uuid4()),
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        categoria=str(fields.get("category") or "")[:100] or None,
        sottocategoria=str(fields.get("subcategory") or "")[:100] or None,
        marca=str(fields.get("brand") or "")[:100] or None,
        gusto=str(fields.get("flavor") or "")[:120] or None,
        contenuto_quantita=_decimal(fields.get("content_quantity")),
        contenuto_unita=str(fields.get("content_unit") or "")[:20] or None,
        pezzi_confezione=int(fields["pack_count"]) if str(fields.get("pack_count") or "").isdigit() else None,
        unita_vendita=str(fields.get("sale_unit") or "")[:30] or None,
        unita_base=str(fields.get("sale_unit") or "")[:20] or None,
        status="active",
        identity_state="confirmed",
        source="review_queue",
    )
    ensure_product_identity_fields(product)
    db.add(product)
    db.flush()
    decision.product_id = product.id
    after = _snapshot(
        db, product_ids={product.id}, alias_ids=set(), relationship_ids=set(),
        match_ids=set(), review_ids=set(), row_ids=[],
    )
    decision.after_json = _canonical(
        {
            "summary": {"action": "create", "mode": mode, "product_name": product.nome_canonico},
            "snapshot": after,
        }
    )
    db.commit()
    return {
        "product": _product_payload(product),
        "decision": serialize_decision(db, decision, include_undoable=True),
        "idempotent_replay": False,
    }


def undo_decision(
    db: Session, decision: ProductMatchDecision, *, actor: str, idempotency_key: str
) -> dict[str, Any]:
    _require_decisions_enabled(db)
    if not idempotency_key or len(idempotency_key) > 120:
        raise ReviewError(422, "idempotency_required", "Chiave di idempotency obbligatoria.")
    existing = db.scalar(
        select(ProductMatchDecision).where(
            ProductMatchDecision.idempotency_key == idempotency_key
        )
    )
    if existing is not None:
        if existing.action != "undo" or existing.undo_of_id != decision.id or existing.actor != actor:
            raise ReviewError(409, "idempotency_conflict", "Chiave già usata per un'altra decisione.")
        return {
            "decision": serialize_decision(db, existing),
            "undone_decision_id": decision.id,
            "idempotent_replay": True,
        }
    if decision.action not in UNDOABLE_ACTIONS:
        raise ReviewError(409, "not_undoable", "Questa decisione non può essere annullata dalla coda.")
    if decision.id not in _active_decision_ids(db):
        raise ReviewError(409, "already_undone", "La decisione è già stata annullata.")
    blockers = _dependency_blockers(db, decision)
    if blockers:
        raise ReviewError(
            409,
            "undo_blocked_by_dependencies",
            "Annulla prima le decisioni dipendenti, in ordine inverso.",
            blocked_by=[item.id for item in blockers],
        )
    before = _parse_json(decision.before_json)
    after = _parse_json(decision.after_json)
    after_snapshot = after.get("snapshot") if isinstance(after.get("snapshot"), dict) else {}
    if not before or not after_snapshot:
        raise ReviewError(409, "undo_snapshot_missing", "Snapshot di annullamento non disponibile.")
    # Riferimenti creati fuori dalle decisioni (config/monitoraggio) bloccano
    # l'archiviazione di un prodotto creato dalla coda.
    before_product_ids = {int(item["id"]) for item in before.get("products") or []}
    created_product_ids = {
        int(item["id"]) for item in after_snapshot.get("products") or []
    } - before_product_ids
    for product_id in created_product_ids:
        references = 0
        references += int(db.scalar(select(func.count()).select_from(ProductConfig).where(ProductConfig.product_id == product_id)) or 0)
        references += int(db.scalar(select(func.count()).select_from(ProductTracking).where(ProductTracking.product_id == product_id)) or 0)
        if references:
            raise ReviewError(
                409,
                "undo_blocked_by_references",
                "Il prodotto creato ha configurazioni/monitoraggio collegati: rimuovili prima dell'annullamento.",
                product_id=product_id,
            )
    current_snapshot = _snapshot(
        db,
        product_ids={int(item["id"]) for item in after_snapshot.get("products") or []},
        alias_ids={int(item["id"]) for item in after_snapshot.get("aliases") or []},
        relationship_ids={int(item["id"]) for item in after_snapshot.get("relationships") or []},
        match_ids={int(item["id"]) for item in after_snapshot.get("matches") or []},
        review_ids={int(item["id"]) for item in after_snapshot.get("review_items") or []},
        row_ids=[int(item["id"]) for item in after_snapshot.get("invoice_rows") or []],
    )
    undo, _created = record_decision(
        db,
        action="undo",
        actor=actor,
        source_key=decision.source_key,
        product_id=decision.product_id,
        related_product_id=decision.related_product_id,
        alias_id=decision.alias_id,
        before_json=_canonical(current_snapshot),
        evidence_json=_canonical({"undo_of_id": decision.id}),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
        undo_of_id=decision.id,
    )
    _restore_snapshot(db, before, after_snapshot)
    undo.after_json = _canonical(
        {
            "summary": {
                "action": "undo",
                "undone_decision_id": decision.id,
                "product_name": (after.get("summary") or {}).get("product_name"),
            },
            "snapshot": before,
        }
    )
    db.commit()
    return {
        "decision": serialize_decision(db, undo),
        "undone_decision_id": decision.id,
        "idempotent_replay": False,
    }


def sync_human_identity_links(db: Session, mode: str) -> dict[str, int]:
    """Allinea product_id delle decisioni umane al flag, senza toccare preesistenti."""
    filled = cleared = 0
    matches = db.scalars(
        select(InvoiceRowMatch).where(
            InvoiceRowMatch.status == "confirmed",
            InvoiceRowMatch.method == "human_review",
            InvoiceRowMatch.product_id.is_not(None),
        )
    ).all()
    for match in matches:
        row = db.get(InvoiceRow, match.invoice_row_id)
        product = _active_product(db, match.product_id)
        if row is None or product is None:
            continue
        evidence = _parse_json(match.evidence_json)
        if mode == "on":
            if row.product_id is None:
                row.product_id = product.id
                evidence["filled_product_id"] = True
                evidence["filled_by"] = "human_review"
                match.evidence_json = _canonical(evidence)
                match.version = int(match.version or 1) + 1
                match.updated_at = datetime.now()
                filled += 1
        elif (
            row.product_id == product.id
            and evidence.get("filled_product_id")
            and evidence.get("filled_by") == "human_review"
        ):
            row.product_id = None
            evidence["filled_product_id"] = False
            evidence["filled_by"] = None
            match.evidence_json = _canonical(evidence)
            match.version = int(match.version or 1) + 1
            match.updated_at = datetime.now()
            cleared += 1
    return {"filled": filled, "cleared": cleared}


def set_identity_mode(
    db: Session, mode: str, *, actor: str, idempotency_key: str | None = None
) -> dict[str, Any]:
    normalized = str(mode or "").strip().lower()
    if normalized not in {"off", "shadow", "on"}:
        raise ReviewError(422, "invalid_mode", "Modalità identità prodotto non valida.")
    current = get_product_identity_mode(db)
    if idempotency_key:
        existing = db.scalar(
            select(ProductMatchDecision).where(
                ProductMatchDecision.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            summary = (_parse_json(existing.after_json).get("summary") or {})
            if existing.action != "set_identity_mode" or summary.get("mode") != normalized:
                raise ReviewError(409, "idempotency_conflict", "Chiave già usata per un'altra operazione.")
            return {"mode": current, "previous_mode": summary.get("previous_mode"), "idempotent_replay": True}
    if normalized == current:
        return {"mode": current, "previous_mode": current, "idempotent_replay": False}
    set_product_identity_mode(db, normalized)
    sync = sync_human_identity_links(db, normalized)
    # Rollback/fill legacy e gruppi restano gestiti dall'import fondazioni;
    # viene eseguito dal router dopo il commit del cambio modalità.
    decision, _created = record_decision(
        db,
        action="set_identity_mode",
        actor=actor,
        before_json=_canonical({"mode": current}),
        after_json=_canonical(
            {"summary": {"mode": normalized, "previous_mode": current, "sync": sync}}
        ),
        evidence_json=_canonical({"mode": normalized}),
        algorithm_version=REVIEW_ALGORITHM_VERSION,
        idempotency_key=idempotency_key,
    )
    db.commit()
    return {
        "mode": normalized,
        "previous_mode": current,
        "sync": sync,
        "decision_id": decision.id,
        "idempotent_replay": False,
    }
