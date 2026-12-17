"""Pull identità centrale (C3, contratto identity-sync-v1).

Il PC chiede al gateway ``identity_pull`` (o ``identity_snapshot`` per il
riallineamento) i change centrali con ``seq`` maggiore del cursore locale,
li registra in ``identity_inbox`` e li applica in transazione avanzando il
cursore solo a pagina applicata/registrata per intero.

Semantica flag ``central_identity_sync_mode``:
- ``off``: nessun contatto col centrale, comportamento legacy esatto;
- ``shadow``: pull di sola comparazione — nessuna entità locale cambia,
  solo il riepilogo diagnostico ``last_pull`` viene conservato;
- ``on``: applicazione dei change accettati dal centrale. Il centrale
  accetta push solo dal PC primario (D2/C2), quindi il pull applica
  conoscenza decisa dal primario; le decisioni locali restano catturate
  solo sul primario. Nessuna fusione automatica, nessun LWW: divergenze
  con modifiche locali non ackate, revisioni stantie con contenuto
  diverso, prodotti da ripuntare già presenti e decisioni sospese fino a
  C4 vengono registrati in inbox come ``conflict`` fail-closed e
  l'entità non viene toccata (risoluzione in C4). Da C6 le asserzioni
  riga si applicano ai match locali della riga (fattura per hash,
  posizione per ``row_index``): gli altri PC le ricevono in
  consultazione e non producono asserzioni proprie; prodotto/riga
  mancanti o identità locale affidabile divergente restano ``conflict``.

Replay sicuro: ``event_uuid``/``seq`` già in inbox vengono saltati; il
cursore non avanza mai su una pagina strutturalmente invalida.
"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .identity_sync import (
    CONTRACT,
    MAX_SAFE_INTEGER,
    _actor,
    _bounded_json_value,
    _entity_uuid,
    _is_int,
    _local_invalid_code,
    _payload_hash,
    _sanitize_error_code,
    _sanitize_timestamp_value,
    _set_setting,
    _setting,
    _state,
    _valid_uuid,
    get_device_id,
    get_device_secret,
    get_sync_mode,
    product_payload,
    row_assertion_entity_uuid,
    supplier_key,
)
from .models import (
    IdentityConflictItem,
    IdentityInbox,
    IdentityOutbox,
    IdentitySyncEntityState,
    IdentityUuidMap,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductTracking,
    Supplier,
)
from .normalization import normalize_text
from .product_identity import identity_write_lock

PULL_CURSOR_KEY = "central_identity_pull_cursor"
LAST_PULL_KEY = "central_identity_last_pull"
PULL_LIMIT = 500
_MAX_PULL_PAGES = 20

Transport = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

_CHANGE_TYPES = {
    "product": {"upsert", "archive", "merge"},
    "alias": {"upsert"},
    "relationship": {"upsert"},
    "decision": {"decision", "undo", "conflict_resolved"},
    "config": {"upsert"},
    "tracking": {"upsert"},
    "row_assertion": {"upsert"},
    "conflict": {"conflict_opened", "conflict_resolved"},
}
_SUSPENDED_DECISION_ACTIONS = {"undo", "resolve_conflict", "merge", "archive", "unarchive"}


# ---------------------------------------------------------------------------
# Cursore e mappa UUID

def get_pull_cursor(db: Session) -> int:
    raw = _setting(db, PULL_CURSOR_KEY)
    if raw is None or not str(raw).isdigit():
        return 0
    value = int(raw)
    return value if value <= MAX_SAFE_INTEGER else 0


def _set_pull_cursor(db: Session, value: int) -> None:
    _set_setting(db, PULL_CURSOR_KEY, str(int(value)))


def record_uuid_map(db: Session, local_uuid: Any, central_uuid: Any, *,
                    reason: str = "human_merge", decided_by: str | None = None,
                    device_id: str | None = None) -> IdentityUuidMap | None:
    """Registra una mappa approvata da una persona (mai da euristiche)."""
    if not _valid_uuid(local_uuid) or not _valid_uuid(central_uuid):
        return None
    local_uuid, central_uuid = str(local_uuid).lower(), str(central_uuid).lower()
    if local_uuid == central_uuid or reason not in {
            "human_merge", "bootstrap_match", "duplicate_confirmed"}:
        return None
    existing = db.scalars(select(IdentityUuidMap).where(
        IdentityUuidMap.local_uuid == local_uuid,
        IdentityUuidMap.device_id.is_(device_id) if device_id is None
        else IdentityUuidMap.device_id == device_id)).first()
    if existing is not None:
        return existing if existing.central_uuid == central_uuid else None
    entry = IdentityUuidMap(local_uuid=local_uuid, central_uuid=central_uuid,
                            device_id=device_id, reason=reason,
                            decided_by=_actor(decided_by))
    db.add(entry)
    db.flush()
    return entry


def resolve_uuid(db: Session, value: Any) -> str | None:
    if not _valid_uuid(value):
        return None
    lowered = str(value).lower()
    entry = db.scalars(select(IdentityUuidMap).where(
        IdentityUuidMap.local_uuid == lowered)).first()
    return entry.central_uuid if entry is not None else lowered


def _apply_map_for(db: Session, central_uuid: str) -> str:
    """Ripunta i prodotti locali divergenti verso l'UUID centrale.

    Pre-check atomico: prima si raccolgono tutti i prodotti da ripuntare
    e si verifica che nessun prodotto distinto occupi già l'UUID
    centrale; solo dopo si muta. Un conflict non lascia ripuntamenti
    parziali (e il chiamante fa comunque rollback del savepoint).
    Ritorna ``ok``/``conflict``: se esiste già un prodotto distinto con
    l'UUID centrale non si fonde nulla (C4).
    """
    entries = list(db.scalars(select(IdentityUuidMap).where(
        IdentityUuidMap.central_uuid == central_uuid)))
    locals_found = []
    for entry in entries:
        local = _product_by_uuid(db, entry.local_uuid)
        if local is not None:
            locals_found.append(local)
    target = _product_by_uuid(db, central_uuid)
    if target is not None and all(target.id != local.id for local in locals_found):
        return "conflict"
    for local in locals_found:
        if str(local.uuid).lower() != central_uuid:
            local.uuid = central_uuid
    if locals_found:
        db.flush()
    return "ok"


# ---------------------------------------------------------------------------
# Lookup locali

def _product_by_uuid(db: Session, value: Any) -> Product | None:
    if not _valid_uuid(value):
        return None
    return db.scalars(select(Product).where(
        func.lower(Product.uuid) == str(value).lower())).first()


def _supplier_for_key(db: Session, key: str, *, create: bool) -> Supplier | None:
    for supplier in db.scalars(select(Supplier)).all():
        candidate, _weak = supplier_key(supplier)
        if candidate == key:
            return supplier
    if not create:
        return None
    supplier = Supplier(ragione_sociale=key)
    if key.startswith("name:"):
        supplier.ragione_sociale = key[5:]
    elif len(key) == 11 and key.isdigit():
        supplier.partita_iva = key
    else:
        supplier.codice_fiscale = key
    db.add(supplier)
    db.flush()
    return supplier


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=None) if parsed.tzinfo else parsed


def _parse_date(value: Any):
    parsed = _parse_datetime(value)
    return parsed.date() if parsed is not None else None


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


# ---------------------------------------------------------------------------
# Validazione pagina/change (shape reale del gateway, fail-closed)

def _validate_change(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not _bounded_json_value(raw):
        return None
    allowed = {"seq", "event_uuid", "entity_type", "entity_uuid", "revision",
               "change_type", "payload", "actor", "device_id", "base_revision"}
    if set(raw) - allowed:
        return None
    seq, revision = raw.get("seq"), raw.get("revision")
    if not isinstance(seq, int) or isinstance(seq, bool) or seq < 1 or seq > MAX_SAFE_INTEGER:
        return None
    if not isinstance(revision, int) or isinstance(revision, bool) \
            or revision < 1 or revision > MAX_SAFE_INTEGER:
        return None
    if not _valid_uuid(raw.get("event_uuid")) or not _valid_uuid(raw.get("entity_uuid")):
        return None
    entity_type = raw.get("entity_type")
    if entity_type not in _CHANGE_TYPES:
        return None
    if raw.get("change_type") not in _CHANGE_TYPES[entity_type]:
        return None
    if raw.get("device_id") is not None and not _valid_uuid(raw.get("device_id")):
        return None
    if raw.get("actor") is not None and _actor(raw.get("actor")) != raw.get("actor"):
        return None
    payload = raw.get("payload")
    if isinstance(payload, dict):
        # Shape reale gateway: il payload persistito è sanitizzato e i
        # campi null vengono omessi; la stessa normalizzazione vale qui.
        payload = {key: value for key, value in payload.items() if value is not None}
    if not isinstance(payload, dict) or _local_invalid_code(entity_type, payload) is not None:
        # Le entità conflict viaggiano come riepilogo centrale, non come
        # payload producer: shape minima dichiarata, mai applicate in C3.
        if entity_type != "conflict":
            return None
    try:
        if entity_type == "row_assertion":
            # Binding deterministico come gateway/producer: l'UUID entità
            # deve essere quello derivato da row_key+prodotto+fattura,
            # mai un UUID arbitrario dichiarato dal payload.
            expected = row_assertion_entity_uuid(
                payload["row_key"], payload["product_uuid"],
                payload["invoice_source_hash"])
            if expected != str(raw["entity_uuid"]).lower():
                return None
        elif entity_type != "conflict" \
                and _entity_uuid(entity_type, payload) != str(raw["entity_uuid"]).lower():
            return None
    except (KeyError, TypeError, ValueError):
        return None
    return {
        "seq": seq,
        "event_uuid": str(raw["event_uuid"]).lower(),
        "entity_type": entity_type,
        "entity_uuid": str(raw["entity_uuid"]).lower(),
        "revision": revision,
        "change_type": raw["change_type"],
        "payload": payload,
        "actor": raw.get("actor"),
        "device_id": str(raw["device_id"]).lower() if raw.get("device_id") else None,
        "base_revision": raw.get("base_revision") if isinstance(raw.get("base_revision"), int) else None,
    }


def _validate_pull_response(data: Any, *, since: int, snapshot: bool) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("ok") is not True \
            or data.get("contract_version") != CONTRACT \
            or not isinstance(data.get("changes"), list) \
            or not isinstance(data.get("has_more"), bool):
        raise ValueError("pull_response_invalid")
    next_since = data.get("next_since")
    if not isinstance(next_since, int) or isinstance(next_since, bool) \
            or next_since < since or next_since > MAX_SAFE_INTEGER:
        raise ValueError("pull_response_invalid")
    if snapshot:
        snapshot_seq = data.get("snapshot_seq")
        if not isinstance(snapshot_seq, int) or isinstance(snapshot_seq, bool) \
                or snapshot_seq < next_since or snapshot_seq > MAX_SAFE_INTEGER:
            raise ValueError("pull_response_invalid")
    changes = []
    last_seq = since
    for raw in data["changes"]:
        change = _validate_change(raw)
        if change is None or change["seq"] <= last_seq:
            raise ValueError("pull_response_invalid")
        last_seq = change["seq"]
        changes.append(change)
    if snapshot and last_seq > data["snapshot_seq"]:
        raise ValueError("pull_response_invalid")
    if changes and next_since < last_seq:
        raise ValueError("pull_response_invalid")
    if snapshot and next_since > data["snapshot_seq"]:
        raise ValueError("pull_response_invalid")
    if not changes and data["has_more"]:
        raise ValueError("pull_response_invalid")
    return {"changes": changes, "next_since": next_since,
            "has_more": data["has_more"],
            "snapshot_seq": data.get("snapshot_seq")}


# ---------------------------------------------------------------------------
# Applicazione locale

def _local_unacked_divergent(db: Session, entity_type: str, entity_uuid: str,
                             payload: dict[str, Any]) -> bool:
    digest = _payload_hash(payload)
    rows = db.scalars(select(IdentityOutbox).where(
        IdentityOutbox.entity_type == entity_type,
        func.lower(IdentityOutbox.entity_uuid) == entity_uuid,
        IdentityOutbox.status.in_(("pending", "pushing", "conflict", "dead_letter")))).all()
    return any(row.payload_hash != digest for row in rows)


def _update_state(db: Session, change: dict[str, Any]) -> None:
    state = _state(db, change["entity_type"], change["entity_uuid"])
    payload_json = json.dumps(change["payload"], ensure_ascii=False, sort_keys=True)
    if state is None:
        db.add(IdentitySyncEntityState(
            entity_type=change["entity_type"], entity_uuid=change["entity_uuid"],
            central_revision=change["revision"], last_seq=change["seq"],
            payload_hash=_payload_hash(change["payload"]), payload_json=payload_json,
            status="acked", last_error_code=None, updated_at=datetime.now()))
        return
    state.central_revision = change["revision"]
    state.last_seq = change["seq"]
    state.payload_hash = _payload_hash(change["payload"])
    state.payload_json = payload_json
    state.status = "acked"
    state.last_error_code = None
    state.updated_at = datetime.now()


def _apply_product(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    if _apply_map_for(db, change["entity_uuid"]) == "conflict":
        return "conflict:uuid_map_target_exists"
    product = _product_by_uuid(db, change["entity_uuid"])
    if product is not None:
        current = product_payload(db, product, referenced=True)
        if current is not None and _payload_hash(current) == _payload_hash(payload):
            return "duplicate"
    merged_into = None
    if payload.get("status") == "merged":
        merged_into = _product_by_uuid(db, resolve_uuid(db, payload.get("merged_into_uuid")))
        if merged_into is None:
            return "conflict:dependency_missing"
    if product is None:
        product = Product(uuid=change["entity_uuid"])
        db.add(product)
    product.nome_canonico = payload["canonical_name"]
    product.nome_normalizzato = normalize_text(payload["canonical_name"])
    product.categoria = payload.get("category")
    product.sottocategoria = payload.get("subcategory")
    product.marca = payload.get("brand")
    product.gusto = payload.get("flavor")
    product.contenuto_quantita = _decimal(payload.get("content_quantity"))
    product.contenuto_unita = payload.get("content_unit")
    pieces = payload.get("pieces_per_pack")
    product.pezzi_confezione = int(pieces) if pieces is not None else None
    product.unita_vendita = payload.get("sale_unit")
    product.unita_base = payload.get("base_unit")
    product.status = payload["status"]
    product.merged_into_id = merged_into.id if merged_into is not None else None
    product.identity_state = payload["identity_state"]
    product.source = payload.get("source")
    product.version = change["revision"]
    product.updated_at = datetime.now()
    db.flush()
    return "applied"


def _apply_alias(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    product = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
    if product is None:
        return "conflict:dependency_missing"
    supplier = None
    if payload.get("scope") == "supplier":
        supplier = _supplier_for_key(db, str(payload.get("supplier_key")), create=True)
        if supplier is None:
            return "conflict:dependency_missing"
    alias = db.scalars(select(ProductAlias).where(
        func.lower(ProductAlias.uuid) == change["entity_uuid"])).first()
    if alias is None:
        alias = ProductAlias(uuid=change["entity_uuid"], product_id=product.id)
        db.add(alias)
    alias.product_id = product.id
    alias.supplier_id = supplier.id if supplier is not None else None
    alias.descrizione = payload["description"]
    alias.normalized = normalize_text(payload["description"])
    alias.supplier_code = payload.get("supplier_code")
    alias.supplier_code_normalized = payload.get("supplier_code_normalized")
    alias.scope = payload["scope"]
    alias.status = payload["status"]
    alias.confirmed = payload["status"] == "confirmed"
    alias.method = payload.get("method")
    alias.decided_by = payload.get("decided_by")
    alias.decided_at = _parse_datetime(payload.get("decided_at"))
    alias.valid_from = _parse_date(payload.get("valid_from"))
    alias.valid_to = _parse_date(payload.get("valid_to"))
    alias.version = change["revision"]
    alias.updated_at = datetime.now()
    db.flush()
    return "applied"


def _apply_relationship(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    source = _product_by_uuid(db, resolve_uuid(db, payload.get("source_uuid")))
    target = _product_by_uuid(db, resolve_uuid(db, payload.get("target_uuid")))
    if source is None or target is None:
        return "conflict:dependency_missing"
    rel = db.scalars(select(ProductRelationship).where(
        func.lower(ProductRelationship.uuid) == change["entity_uuid"])).first()
    if rel is None:
        natural = db.scalars(select(ProductRelationship).where(
            ProductRelationship.source_product_id == source.id,
            ProductRelationship.target_product_id == target.id,
            ProductRelationship.relation_type == payload["relation_type"])).first()
        if natural is not None:
            # Stessa relazione naturale ma UUID diverso: due identità
            # divergenti, mai adozione/fusione silenziosa (C4).
            return "conflict:uuid_divergent"
    if rel is None:
        rel = ProductRelationship(uuid=change["entity_uuid"],
                                  source_product_id=source.id,
                                  target_product_id=target.id,
                                  relation_type=payload["relation_type"])
        db.add(rel)
    rel.source_product_id, rel.target_product_id = source.id, target.id
    rel.relation_type = payload["relation_type"]
    rel.status = payload["status"]
    rel.method = payload.get("method")
    rel.decided_by = payload.get("decided_by")
    rel.decided_at = _parse_datetime(payload.get("decided_at"))
    rel.version = change["revision"]
    rel.updated_at = datetime.now()
    db.flush()
    return "applied"


def apply_product_merge(db: Session, absorbed: Product, survivor: Product, *,
                        decided_by: str | None = None) -> dict[str, Any]:
    """Fusione assistita C4: ripuntamento transazionale verso il sopravvissuto.

    Convenzione decisioni ``merge``: ``product_uuid`` = prodotto assorbito,
    ``related_product_uuid`` = sopravvissuto. Nessuna cancellazione:
    l'assorbito resta come ``merged`` con ``merged_into_id`` e la mappa
    UUID viene registrata come ``human_merge``. Ritorna il riepilogo dei
    ripuntamenti (usato negli snapshot before/after per l'undo).
    """
    if absorbed.id == survivor.id:
        return {"merged": False, "reason": "same_product"}
    if absorbed.status == "merged" and absorbed.merged_into_id == survivor.id:
        return {"merged": False, "reason": "already_merged"}
    if absorbed.status == "merged":
        return {"merged": False, "reason": "already_merged_elsewhere"}
    if survivor.status != "active":
        return {"merged": False, "reason": "survivor_not_active"}
    repointed_aliases: list[str] = []
    for alias in db.scalars(select(ProductAlias).where(
            ProductAlias.product_id == absorbed.id)).all():
        alias.product_id = survivor.id
        if alias.uuid:
            repointed_aliases.append(str(alias.uuid).lower())
    rows = db.scalars(select(InvoiceRow).where(
        InvoiceRow.product_id == absorbed.id)).all()
    for row in rows:
        row.product_id = survivor.id
    for rel in db.scalars(select(ProductRelationship).where(
            (ProductRelationship.source_product_id == absorbed.id)
            | (ProductRelationship.target_product_id == absorbed.id))).all():
        source_id = survivor.id if rel.source_product_id == absorbed.id else rel.source_product_id
        target_id = survivor.id if rel.target_product_id == absorbed.id else rel.target_product_id
        if source_id == target_id:
            rel.status = "superseded"
            continue
        duplicate = db.scalars(select(ProductRelationship).where(
            ProductRelationship.source_product_id == source_id,
            ProductRelationship.target_product_id == target_id,
            ProductRelationship.relation_type == rel.relation_type,
            ProductRelationship.id != rel.id)).first()
        if duplicate is not None:
            rel.status = "superseded"
        else:
            rel.source_product_id, rel.target_product_id = source_id, target_id
    config_moved = False
    absorbed_config = db.get(ProductConfig, absorbed.id)
    if absorbed_config is not None and db.get(ProductConfig, survivor.id) is None:
        values = {field: getattr(absorbed_config, field) for field in
                  ("display_name", "manufacturer", "category", "subcategory",
                   "pieces_per_pack", "normalization_unit")}
        db.delete(absorbed_config)
        db.flush()
        db.add(ProductConfig(product_id=survivor.id, **values))
        config_moved = True
    tracking_moved = False
    absorbed_tracking = db.get(ProductTracking, absorbed.id)
    if absorbed_tracking is not None and db.get(ProductTracking, survivor.id) is None:
        survivor_tracking = ProductTracking(
            product_id=survivor.id, enabled=absorbed_tracking.enabled)
        db.add(survivor_tracking)
        tracking_moved = True
    previous_status = absorbed.status
    absorbed.status = "merged"
    absorbed.merged_into_id = survivor.id
    absorbed.updated_at = datetime.now()
    if absorbed.uuid and survivor.uuid:
        record_uuid_map(db, str(absorbed.uuid).lower(), str(survivor.uuid).lower(),
                        reason="human_merge", decided_by=decided_by)
    db.flush()
    return {"merged": True, "previous_status": previous_status,
            "repointed_alias_uuids": repointed_aliases,
            "invoice_rows_repointed": len(rows),
            "config_moved": config_moved, "tracking_moved": tracking_moved}


def apply_merge_undo(db: Session, merge_decision: ProductMatchDecision) -> str:
    """Undo consapevole di una fusione: ripristina l'assorbito e i suoi alias.

    Config/tracking e righe fattura NON tornano indietro (restano sul
    sopravvissuto): è dichiarato nell'anteprima obbligatoria C4, perché le
    righe ripuntate non sono più distinguibili da quelle native.
    """
    if merge_decision.product_id is None:
        return "conflict:dependency_missing"
    absorbed = db.get(Product, merge_decision.product_id)
    if absorbed is None or absorbed.status != "merged":
        return "conflict:dependency_missing"
    before = {}
    after = {}
    try:
        before = json.loads(merge_decision.before_json or "{}")
        after = json.loads(merge_decision.after_json or "{}")
    except (TypeError, ValueError):
        return "conflict:dependency_missing"
    alias_uuids = {str(value).lower() for value in
                   (after.get("repointed_alias_uuids") or []) if isinstance(value, str)}
    for alias in db.scalars(select(ProductAlias).where(
            ProductAlias.product_id == absorbed.merged_into_id)).all():
        if alias.uuid and str(alias.uuid).lower() in alias_uuids:
            alias.product_id = absorbed.id
    absorbed.status = str(before.get("absorbed_status") or "active")
    absorbed.merged_into_id = None
    absorbed.updated_at = datetime.now()
    db.flush()
    return "applied"


def _apply_decision(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    existing = db.scalars(select(ProductMatchDecision).where(
        func.lower(ProductMatchDecision.uuid) == change["entity_uuid"])).first()
    if existing is not None:
        return "duplicate"
    product = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
    related = _product_by_uuid(db, resolve_uuid(db, payload.get("related_product_uuid")))
    alias = None
    if payload.get("alias_uuid"):
        alias = db.scalars(select(ProductAlias).where(
            func.lower(ProductAlias.uuid) == str(payload["alias_uuid"]).lower())).first()
    undo_of = None
    if payload.get("undo_of_uuid"):
        undo_of = db.scalars(select(ProductMatchDecision).where(
            func.lower(ProductMatchDecision.uuid) == str(payload["undo_of_uuid"]).lower())).first()
    # Fail-closed: ogni riferimento dichiarato deve esistere in locale;
    # una decisione orfana (id nulli) non viene mai registrata come
    # applicata — resta conflitto verso C4.
    if (payload.get("product_uuid") and product is None) \
            or (payload.get("related_product_uuid") and related is None) \
            or (payload.get("alias_uuid") and alias is None) \
            or (payload.get("undo_of_uuid") and undo_of is None):
        return "conflict:dependency_missing"
    if product is None and alias is not None:
        product = db.get(Product, alias.product_id)
    decision = ProductMatchDecision(
        uuid=change["entity_uuid"], action=payload["action"],
        actor=payload.get("actor") or change.get("actor") or "system",
        source_key=payload.get("source_key"),
        product_id=product.id if product is not None else None,
        related_product_id=related.id if related is not None else None,
        alias_id=alias.id if alias is not None else None,
        before_json=json.dumps(payload["before_summary"], ensure_ascii=False, sort_keys=True)
        if isinstance(payload.get("before_summary"), dict) else None,
        after_json=json.dumps(payload["after_summary"], ensure_ascii=False, sort_keys=True)
        if isinstance(payload.get("after_summary"), dict) else None,
        idempotency_key=payload.get("idempotency_key"),
        undo_of_id=undo_of.id if undo_of is not None else None,
        created_at=datetime.now())
    db.add(decision)
    db.flush()
    # C4: effetti delle decisioni riattivate, sempre fail-closed. Gli
    # effetti entità (alias/prodotto/config) viaggiano anche come eventi
    # propri; qui si applica solo ciò che è effetto diretto della
    # decisione stessa e non può essere ricostruito dagli eventi entità.
    action = payload.get("action")
    if action == "merge":
        if product is None or related is None:
            return "conflict:dependency_missing"
        outcome = apply_product_merge(db, product, related,
                                      decided_by=payload.get("actor"))
        if not outcome.get("merged") and outcome.get("reason") != "already_merged":
            return f"conflict:{outcome.get('reason') or 'merge_not_applicable'}"
    elif action == "archive":
        if product is None:
            return "conflict:dependency_missing"
        if product.status == "merged":
            return "conflict:product_merged"
        product.status = "archived"
        product.updated_at = datetime.now()
        db.flush()
    elif action == "unarchive":
        if product is None:
            return "conflict:dependency_missing"
        if product.status == "merged":
            return "conflict:product_merged"
        product.status = "active"
        product.updated_at = datetime.now()
        db.flush()
    elif action == "resolve_conflict":
        conflict_id = payload.get("conflict_id")
        if isinstance(conflict_id, int) and not isinstance(conflict_id, bool):
            item = db.scalars(select(IdentityConflictItem).where(
                IdentityConflictItem.central_conflict_id == conflict_id)).first()
            if item is not None and item.status in {"open", "proposed"}:
                item.status = "resolved"
                item.resolution = "resolve_conflict"
                item.resolution_decision_uuid = change["entity_uuid"]
                item.resolved_at = datetime.now()
                item.resolved_by = payload.get("actor")
                item.updated_at = datetime.now()
                db.flush()
    elif action == "undo" and undo_of is not None:
        if undo_of.action == "merge":
            outcome = apply_merge_undo(db, undo_of)
            if outcome != "applied":
                return outcome
        elif undo_of.action in {"archive", "unarchive"} and product is not None:
            if product.status == "merged":
                return "conflict:product_merged"
            product.status = "active" if undo_of.action == "archive" else "archived"
            product.updated_at = datetime.now()
            db.flush()
        elif undo_of.action == "resolve_conflict":
            conflict_id = None
            try:
                summary = json.loads(undo_of.after_json or "{}")
                conflict_id = summary.get("conflict_id") if isinstance(summary, dict) else None
            except (TypeError, ValueError):
                conflict_id = None
            if isinstance(conflict_id, int):
                item = db.scalars(select(IdentityConflictItem).where(
                    IdentityConflictItem.central_conflict_id == conflict_id)).first()
                if item is not None and item.status == "resolved":
                    item.status = "open"
                    item.resolved_at = None
                    item.resolved_by = None
                    item.updated_at = datetime.now()
                    db.flush()
        # Altri target: la decisione di undo è registrata append-only e le
        # compensazioni entità viaggiano come eventi propri (come in locale).
    return "applied"


def _apply_config(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    product = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
    if product is None:
        return "conflict:dependency_missing"
    config = db.get(ProductConfig, product.id)
    if config is None:
        config = ProductConfig(product_id=product.id)
        db.add(config)
    config.display_name = payload.get("display_name")
    config.manufacturer = payload.get("manufacturer")
    config.category = payload.get("category")
    config.subcategory = payload.get("subcategory")
    config.pieces_per_pack = _decimal(payload.get("pieces_per_pack"))
    config.normalization_unit = payload.get("normalization_unit")
    config.version = change["revision"]
    config.updated_at = datetime.now()
    db.flush()
    return "applied"


def _apply_tracking(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    product = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
    if product is None:
        return "conflict:dependency_missing"
    tracking = db.get(ProductTracking, product.id)
    if tracking is None:
        tracking = ProductTracking(product_id=product.id)
        db.add(tracking)
    tracking.enabled = bool(payload.get("enabled"))
    tracking.version = change["revision"]
    tracking.updated_at = datetime.now()
    db.flush()
    return "applied"


def _row_assertion_target(db: Session, change: dict[str, Any]):
    """Risolvi (prodotto, riga, match) locali per un'asserzione C6.

    Ritorna ``(product, row, match, None)`` oppure
    ``(None, None, None, codice_conflitto)``. Sola lettura: usata sia
    dall'applier ``on`` sia dalla classificazione shadow, così i due
    percorsi non divergono mai.
    """
    payload = change["payload"]
    product = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
    if product is None:
        return None, None, None, "dependency_missing"
    if product.status != "active" or product.identity_state != "confirmed":
        return None, None, None, "row_assertion_identity_invalid"
    invoice = db.scalars(select(Invoice).where(
        Invoice.hash_file == payload.get("invoice_source_hash"))).first()
    if invoice is None:
        return None, None, None, "row_assertion_row_not_central"
    rows = list(db.scalars(select(InvoiceRow).where(
        InvoiceRow.invoice_id == invoice.id).order_by(InvoiceRow.id)))
    row_index = payload.get("row_index")
    if not isinstance(row_index, int) or isinstance(row_index, bool) \
            or row_index < 0 or row_index >= len(rows):
        return None, None, None, "row_assertion_row_not_central"
    row = rows[row_index]
    match = db.scalars(select(InvoiceRowMatch).where(
        InvoiceRowMatch.invoice_row_id == row.id)).first()
    if match is not None and match.product_id is not None \
            and match.product_id != product.id \
            and match.status in {"confirmed", "auto_high"}:
        return None, None, None, "row_assertion_divergent"
    return product, row, match, None


def _apply_row_assertion(db: Session, change: dict[str, Any]) -> str:
    payload = change["payload"]
    product, row, match, error = _row_assertion_target(db, change)
    if error is not None:
        return f"conflict:{error}"
    assert product is not None and row is not None
    if match is not None and match.product_id == product.id \
            and match.status == payload.get("match_status"):
        return "duplicate"
    if match is None:
        match = InvoiceRowMatch(invoice_row_id=row.id)
        db.add(match)
    match.product_id = product.id
    match.status = payload["match_status"]
    match.method = payload.get("match_method") or "central_row_assertion"
    match.score = _decimal(payload.get("match_score"))
    match.algorithm_version = payload.get("contract_version")
    match.decided_by = change.get("actor") or "central"
    match.decided_at = datetime.now()
    match.evidence_json = json.dumps({
        "source": "central_pull", "row_key": payload.get("row_key"),
        "entity_uuid": change["entity_uuid"],
        "contract_version": payload.get("contract_version"),
    }, ensure_ascii=False, sort_keys=True)
    match.updated_at = datetime.now()
    match.version = int(match.version or 1) + 1
    db.flush()
    return "applied"


_APPLIERS = {
    "product": _apply_product,
    "alias": _apply_alias,
    "relationship": _apply_relationship,
    "decision": _apply_decision,
    "config": _apply_config,
    "tracking": _apply_tracking,
    "row_assertion": _apply_row_assertion,
}


def _classify_shadow(db: Session, change: dict[str, Any], seen: set[tuple[str, str]]) -> str:
    """Classificazione dry-run: nessuna scrittura su entità locali."""
    entity_type = change["entity_type"]
    if entity_type == "row_assertion":
        # C6: stessa risoluzione dell'applier, sola lettura.
        _, _, _, error = _row_assertion_target(db, change)
        return "conflict" if error is not None else "would_apply"
    if entity_type == "conflict":
        return "conflict"
    if _local_unacked_divergent(db, entity_type, change["entity_uuid"], change["payload"]):
        return "conflict"
    payload = change["payload"]
    if entity_type == "decision":
        # Coerenza shadow/on: riferimenti mancanti sono conflict anche in
        # dry-run, mai would_apply. Da C4 anche undo/resolve/merge/
        # archive/unarchive si classificano nel merito come in ``on``.
        if payload.get("action") == "merge":
            absorbed = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
            survivor = _product_by_uuid(db, resolve_uuid(db, payload.get("related_product_uuid")))
            if absorbed is not None and survivor is not None:
                if absorbed.status == "merged" and absorbed.merged_into_id != survivor.id:
                    return "conflict"
                if survivor.status != "active" and not (
                        absorbed.status == "merged" and absorbed.merged_into_id == survivor.id):
                    return "conflict"
        if payload.get("action") in {"archive", "unarchive"}:
            target = _product_by_uuid(db, resolve_uuid(db, payload.get("product_uuid")))
            if target is not None and target.status == "merged":
                return "conflict"
        for key in ("product_uuid", "related_product_uuid"):
            dep = payload.get(key)
            if dep:
                resolved = resolve_uuid(db, dep)
                if resolved is None or (_product_by_uuid(db, resolved) is None
                                        and ("product", resolved) not in seen):
                    return "conflict"
        if payload.get("alias_uuid"):
            alias_uuid = str(payload["alias_uuid"]).lower()
            if db.scalars(select(ProductAlias).where(
                    func.lower(ProductAlias.uuid) == alias_uuid)).first() is None \
                    and ("alias", alias_uuid) not in seen:
                return "conflict"
        if payload.get("undo_of_uuid"):
            undo_uuid = str(payload["undo_of_uuid"]).lower()
            if db.scalars(select(ProductMatchDecision).where(
                    func.lower(ProductMatchDecision.uuid) == undo_uuid)).first() is None \
                    and ("decision", undo_uuid) not in seen:
                return "conflict"
        return "would_apply"
    deps: list[Any] = []
    if entity_type == "alias":
        deps = [payload.get("product_uuid")]
    elif entity_type == "relationship":
        deps = [payload.get("source_uuid"), payload.get("target_uuid")]
    elif entity_type in {"config", "tracking"}:
        deps = [payload.get("product_uuid")]
    elif entity_type == "product" and payload.get("status") == "merged":
        deps = [payload.get("merged_into_uuid")]
    for dep in deps:
        resolved = resolve_uuid(db, dep)
        if resolved is None:
            return "conflict"
        if _product_by_uuid(db, resolved) is None and ("product", resolved) not in seen:
            return "conflict"
    if entity_type == "relationship":
        source = _product_by_uuid(db, resolve_uuid(db, payload.get("source_uuid")))
        target = _product_by_uuid(db, resolve_uuid(db, payload.get("target_uuid")))
        if source is not None and target is not None:
            natural = db.scalars(select(ProductRelationship).where(
                ProductRelationship.source_product_id == source.id,
                ProductRelationship.target_product_id == target.id,
                ProductRelationship.relation_type == payload["relation_type"])).first()
            if natural is not None and str(natural.uuid).lower() != change["entity_uuid"]:
                return "conflict"
    return "would_apply"


def apply_changes(db: Session, changes: list[dict[str, Any]], *,
                  apply: bool, own_device_id: str | None) -> dict[str, int]:
    """Applica (o classifica in shadow) una pagina già validata.

    Il chiamante possiede la transazione: qui si lavora con savepoint per
    change, così un conflitto su un'entità non avvelena le altre.
    """
    counts = {"applied": 0, "duplicate": 0, "skipped_own": 0, "conflict": 0,
              "would_apply": 0}
    seen: set[tuple[str, str]] = set()
    for change in changes:
        seen.add((change["entity_type"], change["entity_uuid"]))
        if not apply:
            outcome = _classify_shadow(db, change, seen)
            counts["would_apply" if outcome == "would_apply" else "conflict"] += 1
            continue
        existing = db.scalars(select(IdentityInbox).where(
            IdentityInbox.central_seq == change["seq"])).first()
        if existing is not None:
            counts["duplicate"] += 1
            continue
        status, error_code = "applied", None
        if change["device_id"] is not None and own_device_id \
                and change["device_id"] == own_device_id:
            status = "skipped_own"
            counts["skipped_own"] += 1
            _update_state(db, change)
        elif change["entity_type"] == "conflict":
            # C4: il change conflitto non si applica mai da solo, ma entra
            # nella coda conflitti locale come voce aperta risolvibile da
            # una persona (nessuna risoluzione automatica).
            status, error_code = "conflict", "conflict_queued_c4"
            counts["conflict"] += 1
            payload = change["payload"] if isinstance(change["payload"], dict) else {}
            conflict_key = f"central-change:{change['entity_uuid']}"
            if db.scalars(select(IdentityConflictItem).where(
                    IdentityConflictItem.conflict_key == conflict_key)).first() is None:
                db.add(IdentityConflictItem(
                    conflict_key=conflict_key, source="central",
                    central_conflict_id=payload.get("conflict_id")
                    if isinstance(payload.get("conflict_id"), int) else None,
                    conflict_type=str(payload.get("conflict_type") or "central_conflict")[:60],
                    entity_type=str(payload.get("entity_type") or "conflict")[:30],
                    entity_key=str(payload.get("entity_key") or change["entity_uuid"])[:200],
                    entity_uuid=change["entity_uuid"],
                    incumbent_json=json.dumps(payload.get("incumbent"), ensure_ascii=False, sort_keys=True)
                    if payload.get("incumbent") is not None else None,
                    challenger_json=json.dumps(payload.get("challenger"), ensure_ascii=False, sort_keys=True)
                    if payload.get("challenger") is not None else None,
                    status="resolved" if change["change_type"] == "conflict_resolved" else "open",
                    created_at=datetime.now(), updated_at=datetime.now()))
                db.flush()
        else:
            state = _state(db, change["entity_type"], change["entity_uuid"])
            if state is not None and state.last_seq is not None \
                    and state.last_seq >= change["seq"]:
                status = "duplicate"
                counts["duplicate"] += 1
            elif _local_unacked_divergent(db, change["entity_type"],
                                          change["entity_uuid"], change["payload"]):
                status, error_code = "conflict", "local_unacked_divergent"
                counts["conflict"] += 1
            else:
                # Savepoint esplicito: un esito conflict fa rollback di
                # ogni mutazione parziale dell'applier (ripuntamenti
                # mappa, fornitori creati, retarget), mai commit parziale.
                savepoint = db.begin_nested()
                try:
                    outcome = _APPLIERS[change["entity_type"]](db, change)
                except IntegrityError:
                    outcome = "conflict:db_constraint"
                if outcome in {"applied", "duplicate"}:
                    savepoint.commit()
                else:
                    savepoint.rollback()
                if outcome == "applied":
                    _update_state(db, change)
                    counts["applied"] += 1
                elif outcome == "duplicate":
                    _update_state(db, change)
                    status = "duplicate"
                    counts["duplicate"] += 1
                else:
                    status, error_code = "conflict", outcome.split(":", 1)[1]
                    counts["conflict"] += 1
        db.add(IdentityInbox(
            event_uuid=change["event_uuid"], central_seq=change["seq"],
            entity_type=change["entity_type"], entity_uuid=change["entity_uuid"],
            revision=change["revision"], change_type=change["change_type"],
            payload_json=json.dumps(change["payload"], ensure_ascii=False, sort_keys=True),
            actor=change.get("actor"), device_id=change.get("device_id"),
            status=status, error_code=error_code,
            received_at=datetime.now(),
            applied_at=datetime.now() if status in {"applied", "duplicate", "skipped_own"} else None))
        db.flush()
    return counts


# ---------------------------------------------------------------------------
# Pull / snapshot

async def pull_identity_sync(db: Session, *, actor: str, transport: Transport,
                             snapshot: bool = False,
                             max_pages: int = _MAX_PULL_PAGES) -> dict[str, Any]:
    """Pull incrementale (o snapshot) secondo flag; ``off`` non contatta."""
    mode = get_sync_mode(db)
    if mode == "off":
        return {"mode": mode, "pulled": 0, "applied": 0, "dry_run": False,
                "persisted": False,
                "message": "Sincronizzazione identità spenta: nessun pull."}
    actor_error = None
    if _actor(actor) != actor or not actor:
        actor_error = "actor_invalid"
    if actor_error:
        raise ValueError(actor_error)
    device_id = get_device_id(db)
    device_secret = get_device_secret(db)
    if not device_id or not device_secret:
        return {"mode": mode, "pulled": 0, "applied": 0, "blocked": True,
                "error_code": "device_secret_missing_local", "persisted": False}
    apply = mode == "on"
    since = 0 if snapshot else get_pull_cursor(db)
    totals = {"applied": 0, "duplicate": 0, "skipped_own": 0, "conflict": 0,
              "would_apply": 0, "pulled": 0, "pages": 0}
    cursor = since
    action = "identity_snapshot" if snapshot else "identity_pull"
    snapshot_anchor: int | None = None
    last_has_more = False
    while totals["pages"] < max_pages:
        try:
            body: dict[str, Any] = {
                "contract_version": CONTRACT, "device_id": device_id,
                "device_secret": device_secret, "since_seq": cursor,
                "limit": PULL_LIMIT}
            if snapshot and snapshot_anchor is not None:
                # Pagine successive ancorate al tetto dichiarato dalla
                # prima: il gateway non deve ricalcolare un max diverso.
                body["snapshot_seq"] = snapshot_anchor
            data = await transport(action, body)
            page = _validate_pull_response(data, since=cursor, snapshot=snapshot)
            if snapshot:
                if snapshot_anchor is None:
                    snapshot_anchor = page["snapshot_seq"]
                elif page["snapshot_seq"] != snapshot_anchor:
                    raise ValueError("pull_response_invalid")
        except Exception as exc:  # noqa: BLE001 - pagina invalida = cursore fermo
            code = str(exc)[:120] if str(exc) else "gateway_unavailable"
            if code not in {"pull_response_invalid"}:
                code = "gateway_unavailable"
            summary = {"mode": mode, "dry_run": not apply, "blocked": True,
                       "incomplete": True,
                       "error_code": code, "cursor": cursor, **totals}
            _persist_last_pull(db, summary)
            return summary
        with identity_write_lock(db, expire=True):
            db.info["identity_sync_suppress"] = True
            try:
                counts = apply_changes(db, page["changes"], apply=apply,
                                       own_device_id=device_id)
                totals["pulled"] += len(page["changes"])
                for key in counts:
                    totals[key] += counts[key]
                if apply:
                    cursor = page["next_since"]
                    _set_pull_cursor(db, cursor)
                totals["pages"] += 1
                db.commit()
            finally:
                db.info.pop("identity_sync_suppress", None)
        last_has_more = page["has_more"]
        if not page["has_more"]:
            break
        if not apply:
            # Shadow: una sola pagina di comparazione dichiarata parziale.
            break
        cursor = page["next_since"]
    summary = {"mode": mode, "dry_run": not apply, "persisted": apply,
               "cursor": cursor if apply else since,
               "central_seq": cursor if apply else None,
               # Incompleto dichiarato: shadow con altre pagine disponibili
               # o tetto pagine raggiunto con has_more ancora vero.
               "incomplete": bool(last_has_more),
               **totals}
    _persist_last_pull(db, summary)
    return summary


def _persist_last_pull(db: Session, summary: dict[str, Any]) -> None:
    safe = {key: summary.get(key) for key in (
        "mode", "dry_run", "blocked", "error_code", "cursor", "applied",
        "duplicate", "skipped_own", "conflict", "would_apply", "pulled",
        "pages", "incomplete")}
    safe["at"] = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    with identity_write_lock(db, expire=True):
        db.info["identity_sync_suppress"] = True
        try:
            _set_setting(db, LAST_PULL_KEY, json.dumps(safe, sort_keys=True))
            db.commit()
        finally:
            db.info.pop("identity_sync_suppress", None)


_LAST_PULL_COUNT_KEYS = ("applied", "duplicate", "skipped_own", "conflict",
                         "would_apply", "pulled", "pages")


def _sanitize_last_pull(raw: Any) -> dict[str, Any] | None:
    """Valida il riepilogo last_pull persistito: shape/tipi/coerenza.

    Un riepilogo corrotto o incoerente viene scartato (None), mai
    ripubblicato tale e quale nella diagnostica.
    """
    parsed = raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
    if not isinstance(parsed, dict):
        return None
    at = _sanitize_timestamp_value(parsed.get("at"))
    if at is None or parsed.get("mode") not in {"off", "shadow", "on"}:
        return None
    out: dict[str, Any] = {"at": at, "mode": parsed["mode"]}
    for key in ("dry_run", "blocked", "incomplete"):
        value = parsed.get(key)
        if value is not None and not isinstance(value, bool):
            return None
        out[key] = value
    cursor = parsed.get("cursor")
    if cursor is not None and (not _is_int(cursor) or cursor < 0
                               or cursor > MAX_SAFE_INTEGER):
        return None
    out["cursor"] = cursor
    for key in _LAST_PULL_COUNT_KEYS:
        value = parsed.get(key)
        if value is not None and (not _is_int(value) or value < 0
                                  or value > MAX_SAFE_INTEGER):
            return None
        out[key] = value
    code = parsed.get("error_code")
    if code is not None:
        code = _sanitize_error_code(code)
        if not code:
            return None
    if out.get("blocked") and not code:
        return None
    out["error_code"] = code
    outcomes = [out[key] for key in ("applied", "duplicate", "skipped_own",
                                     "conflict", "would_apply")]
    if out.get("pulled") is not None and all(v is not None for v in outcomes):
        if sum(outcomes) != out["pulled"]:
            return None
    if out.get("pages") is not None and out.get("pulled") is not None:
        if (out["pulled"] > 0 and out["pages"] == 0) \
                or (out["pulled"] == 0 and out["pages"] > _MAX_PULL_PAGES):
            return None
    return out


def pull_diagnostics(db: Session) -> dict[str, Any]:
    """Blocco diagnostico pull per Salute dati: sola lettura."""
    counts: dict[str, int] = {}
    for status, count in db.execute(
            select(IdentityInbox.status, func.count())
            .group_by(IdentityInbox.status)).all():
        counts[str(status)] = int(count or 0)
    last_pull = _sanitize_last_pull(_setting(db, LAST_PULL_KEY))
    return {
        "cursor": get_pull_cursor(db),
        "inbox": {
            "applied": counts.get("applied", 0),
            "duplicate": counts.get("duplicate", 0),
            "skipped_own": counts.get("skipped_own", 0),
            "conflict": counts.get("conflict", 0),
        },
        "uuid_map_entries": int(db.scalar(
            select(func.count()).select_from(IdentityUuidMap)) or 0),
        "last_pull": last_pull,
    }
