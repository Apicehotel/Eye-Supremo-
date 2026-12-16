"""Coda conflitti identità centrale (C4, contratto identity-sync-v1).

Superfici unificate in un'unica coda locale ``identity_conflicts_local``:

- ``central``: conflitti aperti sul registro centrale, letti via gateway
  ``identity_conflicts`` (C4) o arrivati come change ``conflict`` nel pull;
- ``inbox``: change di pull fermati fail-closed come ``conflict`` in C3;
- ``outbox``: eventi di push in ``conflict``/sospesi perché il centrale ha
  rilevato una divergenza (alias verso prodotto diverso, config divergente,
  undo tardivo, decisione contro decisione).

Regole non negoziabili:

- nessuna risoluzione automatica e nessun ultimo-scrittore-vince: ogni
  risoluzione è una decisione umana append-only (``product_match_decisions``)
  preceduta da un'anteprima impatto obbligatoria con token legato allo
  stato corrente della voce (se la voce cambia, il token non vale più);
- D2: solo il PC primario decide. Un PC non primario può solo registrare
  una **proposta** (``status = proposed``), mai applicare la risoluzione;
- flag ``central_identity_sync_mode``: ``off`` = la coda è sola lettura
  locale (nessun contatto col centrale, nessuna risoluzione applicata);
  ``shadow`` = lettura/comparazione e anteprime, nessuna applicazione;
  ``on`` = risoluzioni applicate e sincronizzate come decisioni.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .identity_pull import apply_merge_undo, apply_product_merge
from .identity_sync import (
    CONTRACT,
    _actor,
    _set_setting,
    _setting,
    _valid_uuid,
    get_device_id,
    get_device_secret,
    get_sync_mode,
    primary_status,
)
from .models import (
    IdentityConflictItem,
    IdentityInbox,
    IdentityOutbox,
    Product,
    ProductAlias,
    ProductMatchDecision,
    ProductRelationship,
)

Transport = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

LAST_CONFLICTS_KEY = "central_identity_last_conflicts_fetch"

RESOLUTIONS = {
    "keep_central", "keep_local", "merge_products", "mark_different",
    "archive_product", "unarchive_product", "undo_decision", "dismiss",
}

# Risoluzioni applicabili per sorgente della voce: il resto è fail-closed.
_RESOLUTIONS_BY_SOURCE = {
    "central": {"keep_central", "merge_products", "mark_different",
                "archive_product", "unarchive_product", "undo_decision", "dismiss"},
    "inbox": {"keep_local", "merge_products", "mark_different",
              "archive_product", "unarchive_product", "undo_decision", "dismiss"},
    "outbox": {"keep_central", "keep_local", "dismiss"},
}


def _json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _product_by_uuid(db: Session, value: Any) -> Product | None:
    if not _valid_uuid(value):
        return None
    return db.scalars(select(Product).where(
        func.lower(Product.uuid) == str(value).lower())).first()


# ---------------------------------------------------------------------------
# Materializzazione da inbox/outbox locali

def refresh_local_conflicts(db: Session) -> dict[str, int]:
    """Materializza in coda i conflitti già registrati da push/pull.

    Idempotente per ``conflict_key``: le voci già risolte non riaprono da
    sole; una voce aperta aggiorna solo i riepiloghi contendenti.
    """
    created = 0
    for row in db.scalars(select(IdentityInbox).where(
            IdentityInbox.status == "conflict")).all():
        key = f"inbox:{row.central_seq}"
        item = db.scalars(select(IdentityConflictItem).where(
            IdentityConflictItem.conflict_key == key)).first()
        if item is None:
            db.add(IdentityConflictItem(
                conflict_key=key, source="inbox", central_conflict_id=None,
                conflict_type=str(row.error_code or "pull_conflict")[:60],
                entity_type=row.entity_type,
                entity_key=f"seq:{row.central_seq}",
                entity_uuid=row.entity_uuid,
                incumbent_json=None,
                challenger_json=row.payload_json,
                status="open", created_at=datetime.now(),
                updated_at=datetime.now()))
            created += 1
    for row in db.scalars(select(IdentityOutbox).where(
            IdentityOutbox.status.in_(("conflict", "dead_letter")))).all():
        if row.conflict_id is None and not str(row.last_error_code or "").endswith("until_c4"):
            # Le dead-letter tecniche restano diagnostica push, non coda
            # conflitti, salvo i conflitti dichiarati dal centrale.
            if row.status == "dead_letter" and row.conflict_id is None:
                continue
        key = f"outbox:{row.event_uuid}"
        item = db.scalars(select(IdentityConflictItem).where(
            IdentityConflictItem.conflict_key == key)).first()
        if item is None:
            db.add(IdentityConflictItem(
                conflict_key=key, source="outbox",
                central_conflict_id=row.conflict_id,
                conflict_type=str(row.last_error_code or "push_conflict")[:60],
                entity_type=row.entity_type,
                entity_key=f"event:{row.event_uuid}",
                entity_uuid=row.entity_uuid,
                incumbent_json=None,
                challenger_json=row.payload_json,
                status="open", created_at=datetime.now(),
                updated_at=datetime.now()))
            created += 1
    db.flush()
    return {"created": created}


# ---------------------------------------------------------------------------
# Lettura conflitti centrali via gateway

def _validate_conflicts_response(data: Any) -> list[dict[str, Any]]:
    if not isinstance(data, dict) or data.get("ok") is not True \
            or data.get("contract_version") != CONTRACT \
            or not isinstance(data.get("conflicts"), list) \
            or not isinstance(data.get("has_more"), bool) \
            or not isinstance(data.get("next_after_id"), int):
        raise ValueError("conflicts_response_invalid")
    conflicts = []
    last_id = 0
    for raw in data["conflicts"]:
        if not isinstance(raw, dict) \
                or not isinstance(raw.get("conflict_id"), int) \
                or raw["conflict_id"] <= last_id \
                or raw.get("status") not in {"open", "resolved", "dismissed"} \
                or not isinstance(raw.get("conflict_type"), str) \
                or not isinstance(raw.get("entity_type"), str) \
                or not isinstance(raw.get("entity_key"), str):
            raise ValueError("conflicts_response_invalid")
        last_id = raw["conflict_id"]
        conflicts.append(raw)
    if conflicts and data["next_after_id"] < last_id:
        raise ValueError("conflicts_response_invalid")
    if not conflicts and data["has_more"]:
        raise ValueError("conflicts_response_invalid")
    return conflicts


async def fetch_central_conflicts(db: Session, *, actor: str,
                                  transport: Transport,
                                  max_pages: int = 20) -> dict[str, Any]:
    """Legge i conflitti aperti centrali e li materializza in coda.

    ``off``: nessun contatto. ``shadow``: sola comparazione, persiste solo
    il riepilogo diagnostico. ``on``: voci upsertate in coda locale; una
    voce centrale risolta chiude la copia locale ancora aperta.
    """
    mode = get_sync_mode(db)
    if mode == "off":
        return {"mode": mode, "fetched": 0, "persisted": False,
                "message": "Sincronizzazione identità spenta: nessun contatto col centrale."}
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    device_id = get_device_id(db)
    device_secret = get_device_secret(db)
    if not device_id or not device_secret:
        return {"mode": mode, "fetched": 0, "blocked": True,
                "error_code": "device_secret_missing_local", "persisted": False}
    after_id = 0
    fetched: list[dict[str, Any]] = []
    pages = 0
    while pages < max_pages:
        data = await transport("identity_conflicts", {
            "contract_version": CONTRACT, "device_id": device_id,
            "device_secret": device_secret, "after_id": after_id,
            "limit": 500, "status": "all"})
        page = _validate_conflicts_response(data)
        fetched.extend(page)
        pages += 1
        if not data["has_more"]:
            break
        after_id = data["next_after_id"]
    summary = {"mode": mode, "fetched": len(fetched),
               "open": sum(1 for c in fetched if c["status"] == "open"),
               "at": datetime.now().isoformat(timespec="seconds")}
    _set_setting(db, LAST_CONFLICTS_KEY, json.dumps(summary, sort_keys=True))
    if mode == "shadow":
        db.commit()
        return {**summary, "persisted": False, "dry_run": True}
    for raw in fetched:
        key = f"central:{raw['conflict_id']}"
        item = db.scalars(select(IdentityConflictItem).where(
            IdentityConflictItem.conflict_key == key)).first()
        if item is None:
            item = IdentityConflictItem(
                conflict_key=key, source="central",
                central_conflict_id=raw["conflict_id"],
                conflict_type=str(raw["conflict_type"])[:60],
                entity_type=str(raw["entity_type"])[:30],
                entity_key=str(raw["entity_key"])[:200],
                entity_uuid=None,
                created_at=datetime.now(), updated_at=datetime.now())
            db.add(item)
        if item.status in {"open", "proposed"}:
            item.incumbent_json = json.dumps(raw.get("incumbent"), ensure_ascii=False, sort_keys=True) \
                if raw.get("incumbent") is not None else None
            item.challenger_json = json.dumps(raw.get("challenger"), ensure_ascii=False, sort_keys=True) \
                if raw.get("challenger") is not None else None
            if raw["status"] != "open":
                item.status = "resolved" if raw["status"] == "resolved" else "dismissed"
                item.resolved_at = datetime.now()
                item.resolved_by = raw.get("resolved_by")
            item.updated_at = datetime.now()
    db.commit()
    return {**summary, "persisted": True, "dry_run": False}


# ---------------------------------------------------------------------------
# Coda, anteprima, risoluzione

def serialize_conflict(item: IdentityConflictItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "conflict_key": item.conflict_key,
        "source": item.source,
        "central_conflict_id": item.central_conflict_id,
        "conflict_type": item.conflict_type,
        "entity_type": item.entity_type,
        "entity_key": item.entity_key,
        "entity_uuid": item.entity_uuid,
        "incumbent": _json_loads(item.incumbent_json),
        "challenger": _json_loads(item.challenger_json),
        "status": item.status,
        "resolution": item.resolution,
        "resolution_decision_uuid": item.resolution_decision_uuid,
        "proposal": _json_loads(item.proposal_json),
        "resolutions_available": sorted(
            _RESOLUTIONS_BY_SOURCE.get(item.source, set())),
        "created_at": item.created_at.isoformat(timespec="seconds") if item.created_at else None,
        "resolved_at": item.resolved_at.isoformat(timespec="seconds") if item.resolved_at else None,
        "resolved_by": item.resolved_by,
    }


def list_conflicts(db: Session, *, status: str = "open") -> dict[str, Any]:
    refresh_local_conflicts(db)
    query = select(IdentityConflictItem)
    if status != "all":
        query = query.where(IdentityConflictItem.status == status)
    items = db.scalars(query.order_by(IdentityConflictItem.created_at,
                                      IdentityConflictItem.id)).all()
    counts: dict[str, int] = {}
    for row_status, total in db.execute(
            select(IdentityConflictItem.status, func.count()).group_by(
                IdentityConflictItem.status)).all():
        counts[str(row_status)] = int(total)
    return {"conflicts": [serialize_conflict(item) for item in items],
            "counts": counts,
            "primary": primary_status(db),
            "mode": get_sync_mode(db)}


def _conflict_products(db: Session, item: IdentityConflictItem) -> tuple[Product | None, Product | None]:
    """Prodotti coinvolti (incumbent, challenger) dai riepiloghi dichiarati."""
    incumbent = _json_loads(item.incumbent_json) or {}
    challenger = _json_loads(item.challenger_json) or {}
    def _uuid_of(summary: Any) -> str | None:
        if not isinstance(summary, dict):
            return None
        for key in ("product_uuid", "entity_uuid"):
            if _valid_uuid(summary.get(key)):
                return str(summary[key]).lower()
        payload = summary.get("payload")
        if isinstance(payload, dict) and _valid_uuid(payload.get("product_uuid")):
            return str(payload["product_uuid"]).lower()
        latest = summary.get("latest")
        if isinstance(latest, dict):
            return _uuid_of(latest)
        return None
    incumbent_product = _product_by_uuid(db, _uuid_of(incumbent)) \
        or _product_by_uuid(db, item.entity_uuid)
    challenger_product = _product_by_uuid(db, _uuid_of(challenger))
    if challenger_product is not None and incumbent_product is not None \
            and challenger_product.id == incumbent_product.id:
        challenger_product = None
    return incumbent_product, challenger_product


def _preview_token(item: IdentityConflictItem, resolution: str,
                   params: dict[str, Any]) -> str:
    material = json.dumps({
        "key": item.conflict_key, "status": item.status,
        "incumbent": item.incumbent_json, "challenger": item.challenger_json,
        "resolution": resolution, "params": params,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def preview_resolution(db: Session, item: IdentityConflictItem, resolution: str,
                       params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Anteprima impatto obbligatoria: nessun effetto, solo dichiarazione."""
    params = params or {}
    if resolution not in RESOLUTIONS:
        raise ValueError("resolution_unknown")
    if resolution not in _RESOLUTIONS_BY_SOURCE.get(item.source, set()):
        raise ValueError("resolution_not_available_for_source")
    incumbent, challenger = _conflict_products(db, item)
    impact: dict[str, Any] = {
        "resolution": resolution,
        "automatic": False,
        "last_writer_wins": False,
        "incumbent_product_uuid": str(incumbent.uuid).lower() if incumbent and incumbent.uuid else None,
        "challenger_product_uuid": str(challenger.uuid).lower() if challenger and challenger.uuid else None,
        "aliases_affected": 0, "invoice_rows_affected": 0,
        "notes": [],
    }
    if resolution == "merge_products":
        survivor_uuid = params.get("survivor_uuid")
        survivor = _product_by_uuid(db, survivor_uuid) or incumbent
        absorbed = challenger if survivor is incumbent else incumbent
        if survivor is None or absorbed is None or survivor.id == absorbed.id:
            raise ValueError("merge_products_requires_two_products")
        alias_count = db.scalar(select(func.count()).select_from(ProductAlias).where(
            ProductAlias.product_id == absorbed.id)) or 0
        from .models import InvoiceRow
        row_count = db.scalar(select(func.count()).select_from(InvoiceRow).where(
            InvoiceRow.product_id == absorbed.id)) or 0
        impact.update({
            "survivor_uuid": str(survivor.uuid).lower(),
            "absorbed_uuid": str(absorbed.uuid).lower(),
            "aliases_affected": int(alias_count),
            "invoice_rows_affected": int(row_count),
            "notes": ["Il prodotto assorbito resta visibile come merged.",
                      "L'undo ripristina prodotto e alias; config/tracking e "
                      "righe fattura restano sul sopravvissuto (dichiarato)."],
        })
    elif resolution == "mark_different":
        if incumbent is None or challenger is None:
            raise ValueError("mark_different_requires_two_products")
        impact["notes"] = ["Viene registrata una relazione not_same: i due "
                            "prodotti restano distinti e la proposta di "
                            "duplicato non viene riproposta per questa coppia."]
    elif resolution == "undo_decision":
        # Dichiarazione esplicita per l'UI: target scelto, se esiste e se
        # la conferma consapevole è richiesta (decisioni successive
        # sullo stesso source_key). Senza target l'anteprima resta
        # informativa e la risoluzione fallisce chiusa a valle.
        target_uuid = params.get("decision_uuid")
        target = db.scalars(select(ProductMatchDecision).where(
            func.lower(ProductMatchDecision.uuid) ==
            str(target_uuid or "").lower())).first() \
            if _valid_uuid(target_uuid) else None
        later_count = 0
        if target is not None and target.source_key:
            later_count = int(db.scalar(select(func.count()).select_from(
                ProductMatchDecision).where(
                    ProductMatchDecision.source_key == target.source_key,
                    ProductMatchDecision.created_at > target.created_at,
                    ProductMatchDecision.id != target.id)) or 0)
        impact.update({
            "decision_uuid": str(target.uuid).lower() if target else None,
            "undo_target_found": target is not None,
            "later_decisions_count": later_count,
            "confirm_conscious_required": later_count > 0,
            "confirm_conscious": params.get("confirm_conscious") is True,
        })
        impact["notes"] = ["L'undo è una nuova decisione append-only che "
                            "compensa il target; se esistono decisioni "
                            "successive sullo stesso ambito serve la "
                            "conferma consapevole (confirm_conscious)."]
    elif resolution in {"archive_product", "unarchive_product"}:
        target = _product_by_uuid(db, params.get("product_uuid")) or incumbent
        impact.update({
            "product_uuid": str(target.uuid).lower()
            if target is not None and target.uuid else None,
            "product_status": target.status if target is not None else None,
        })
        impact["notes"] = ["Il prodotto dichiarato in product_uuid è il "
                            "bersaglio dell'operazione; nessun altro "
                            "prodotto coinvolto viene toccato."]
    elif resolution == "keep_central":
        impact["notes"] = ["La conoscenza centrale resta; la versione locale "
                            "divergente non entra nei numeri condivisi."]
    elif resolution == "keep_local":
        impact["notes"] = ["La versione locale resta e il conflitto resta "
                            "dichiarato verso il centrale finché non è "
                            "accettata: nessun effetto economico silenzioso."]
    return {"conflict": serialize_conflict(item), "impact": impact,
            "preview_token": _preview_token(item, resolution, params)}


def _record_decision(db: Session, *, action: str, actor: str,
                     item: IdentityConflictItem,
                     product: Product | None = None,
                     related: Product | None = None,
                     before: dict[str, Any] | None = None,
                     after: dict[str, Any] | None = None,
                     undo_of: ProductMatchDecision | None = None) -> ProductMatchDecision:
    decision = ProductMatchDecision(
        action=action, actor=actor,
        source_key=f"conflict:{item.conflict_key}",
        product_id=product.id if product is not None else None,
        related_product_id=related.id if related is not None else None,
        before_json=json.dumps(before, ensure_ascii=False, sort_keys=True) if before else None,
        after_json=json.dumps(after, ensure_ascii=False, sort_keys=True) if after else None,
        idempotency_key=f"c4:{item.conflict_key}:{action}:{item.resolution_decision_uuid or ''}",
        undo_of_id=undo_of.id if undo_of is not None else None,
        created_at=datetime.now())
    db.add(decision)
    db.flush()
    return decision


def resolve_conflict(db: Session, item: IdentityConflictItem, resolution: str,
                     *, actor: str, preview_token: str,
                     params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Applica (o propone, se non primario) una risoluzione umana.

    Fail-closed: serve anteprima valida, flag ``on`` per applicare, e il
    primario per decidere (D2). I PC non primari registrano solo proposte.
    """
    params = params or {}
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    if item.status not in {"open", "proposed"}:
        raise ValueError("conflict_not_open")
    preview = preview_resolution(db, item, resolution, params)
    if preview_token != preview["preview_token"]:
        raise ValueError("preview_token_invalid_or_stale")
    mode = get_sync_mode(db)
    if mode == "off":
        raise ValueError("sync_off_read_only")
    primary = primary_status(db)
    is_primary = bool(primary.get("primary_confirmed"))
    if mode == "shadow" or not is_primary:
        item.status = "proposed"
        item.proposal_json = json.dumps({
            "resolution": resolution, "params": params, "actor": actor,
            "at": datetime.now().isoformat(timespec="seconds"),
            "reason": "shadow_dry_run" if mode == "shadow" else "not_primary_proposes",
        }, ensure_ascii=False, sort_keys=True)
        item.updated_at = datetime.now()
        db.commit()
        return {"conflict": serialize_conflict(item), "applied": False,
                "proposed": True, "mode": mode}
    incumbent, challenger = _conflict_products(db, item)
    decision: ProductMatchDecision | None = None
    if resolution == "merge_products":
        survivor_uuid = params.get("survivor_uuid")
        survivor = _product_by_uuid(db, survivor_uuid) or incumbent
        absorbed = challenger if survivor is incumbent else incumbent
        if survivor is None or absorbed is None:
            raise ValueError("merge_products_requires_two_products")
        outcome = apply_product_merge(db, absorbed, survivor, decided_by=actor)
        if not outcome.get("merged"):
            raise ValueError(f"merge_not_applicable:{outcome.get('reason')}")
        decision = _record_decision(
            db, action="merge", actor=actor, item=item,
            product=absorbed, related=survivor,
            before={"absorbed_status": outcome["previous_status"],
                    "absorbed_uuid": str(absorbed.uuid).lower()},
            after={"survivor_uuid": str(survivor.uuid).lower(),
                   "repointed_alias_uuids": outcome["repointed_alias_uuids"],
                   "invoice_rows_repointed": outcome["invoice_rows_repointed"]})
    elif resolution == "mark_different":
        if incumbent is None or challenger is None:
            raise ValueError("mark_different_requires_two_products")
        existing = db.scalars(select(ProductRelationship).where(
            ProductRelationship.source_product_id == incumbent.id,
            ProductRelationship.target_product_id == challenger.id,
            ProductRelationship.relation_type == "not_same")).first()
        if existing is None:
            db.add(ProductRelationship(
                source_product_id=incumbent.id, target_product_id=challenger.id,
                relation_type="not_same", status="confirmed", method="human",
                decided_by=actor, decided_at=datetime.now()))
            db.flush()
        decision = _record_decision(
            db, action="mark_different", actor=actor, item=item,
            product=incumbent, related=challenger,
            after={"status": "confirmed"})
    elif resolution == "undo_decision":
        target_uuid = params.get("decision_uuid")
        target = db.scalars(select(ProductMatchDecision).where(
            func.lower(ProductMatchDecision.uuid) == str(target_uuid or "").lower())).first()
        if target is None:
            raise ValueError("undo_target_missing")
        later = db.scalars(select(ProductMatchDecision).where(
            ProductMatchDecision.source_key == target.source_key,
            ProductMatchDecision.created_at > target.created_at,
            ProductMatchDecision.id != target.id)).first() \
            if target.source_key else None
        if later is not None and params.get("confirm_conscious") is not True:
            raise ValueError("undo_vs_later_decision_requires_conscious_confirm")
        if target.action == "merge":
            outcome = apply_merge_undo(db, target)
            if outcome != "applied":
                raise ValueError(outcome)
        decision = _record_decision(
            db, action="undo", actor=actor, item=item,
            product=db.get(Product, target.product_id) if target.product_id else None,
            related=db.get(Product, target.related_product_id) if target.related_product_id else None,
            after={"undone_decision_uuid": str(target.uuid).lower(),
                   "conscious": params.get("confirm_conscious") is True},
            undo_of=target)
    elif resolution in {"archive_product", "unarchive_product"}:
        target = _product_by_uuid(db, params.get("product_uuid")) or incumbent
        if target is None:
            raise ValueError("archive_target_missing")
        if target.status == "merged":
            raise ValueError("product_merged")
        previous = target.status
        target.status = "archived" if resolution == "archive_product" else "active"
        target.updated_at = datetime.now()
        db.flush()
        decision = _record_decision(
            db, action="archive" if resolution == "archive_product" else "unarchive",
            actor=actor, item=item, product=target,
            before={"status": previous}, after={"status": target.status})
    else:
        # keep_central / keep_local / dismiss: decisione append-only di
        # risoluzione conflitto; per i conflitti centrali porta il
        # conflict_id e viaggia in push come resolve_conflict (gateway).
        decision = _record_decision(
            db, action="resolve_conflict", actor=actor, item=item,
            product=incumbent, related=challenger,
            after={"resolution": resolution,
                   "conflict_id": item.central_conflict_id})
    item.status = "resolved"
    item.resolution = resolution
    item.resolution_decision_uuid = str(decision.uuid).lower() if decision and decision.uuid else None
    item.resolved_at = datetime.now()
    item.resolved_by = actor
    item.updated_at = datetime.now()
    db.commit()
    return {"conflict": serialize_conflict(item), "applied": True,
            "proposed": False, "mode": mode,
            "decision_uuid": item.resolution_decision_uuid}


def conflicts_diagnostics(db: Session) -> dict[str, Any]:
    """Blocco diagnostico coda conflitti per Salute dati (shape reale)."""
    refresh_local_conflicts(db)
    counts: dict[str, int] = {}
    by_type: dict[str, int] = {}
    for status, total in db.execute(
            select(IdentityConflictItem.status, func.count()).group_by(
                IdentityConflictItem.status)).all():
        counts[str(status)] = int(total)
    for conflict_type, total in db.execute(
            select(IdentityConflictItem.conflict_type, func.count()).where(
                IdentityConflictItem.status == "open").group_by(
                IdentityConflictItem.conflict_type)).all():
        by_type[str(conflict_type)] = int(total)
    last_fetch = None
    raw = _setting(db, LAST_CONFLICTS_KEY)
    if raw:
        parsed = _json_loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("fetched"), int) \
                and isinstance(parsed.get("open"), int):
            last_fetch = parsed
    return {"open": counts.get("open", 0),
            "proposed": counts.get("proposed", 0),
            "resolved": counts.get("resolved", 0),
            "dismissed": counts.get("dismissed", 0),
            "by_type": by_type,
            "last_fetch": last_fetch}
