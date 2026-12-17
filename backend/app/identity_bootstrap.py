"""Bootstrap guidato sync centrale identità (C5, piano §9/§14).

Wizard in Salute dati, solo codice e simulazioni locali: i gate operativi
G2 (caricamento primario) e G3 (shadow altri PC) restano decisioni future
di Domenico su PC reali. Qui si costruiscono gli strumenti:

- **inventario sola lettura** confrontabile tra PC: soli conteggi e una
  impronta (hash degli UUID/stati, nessun nome o descrizione), così la
  scelta del PC primario (D1) si basa su numeri, non su scelte automatiche;
- **dry-run shadow**: confronto locale vs inventario centrale dichiarato
  (riepiloghi prodotto inventati nei test) che produce il report e le
  proposte mappa *in memoria*, senza persistere nulla;
- **proposte mappa UUID** persistite solo su richiesta esplicita: nascono
  da evidenze dichiarate, diventano mappa solo con anteprima obbligatoria
  e approvazione umana (mai fusione automatica); l'applicazione riusa la
  mappa C3 (``record_uuid_map``/``_apply_map_for``) ed è fail-closed su
  target già occupato da un prodotto distinto (conflitto, C4);
- **caricamento primario riprendibile**: checkpoint su run persistita;
  la ripresa è il push C2 esistente (idempotente per evento), lo stato si
  deriva dall'outbox reale (acked/pending/conflict/dead-letter);
- **backup SQLite verificato** (integrità + hash) obbligatorio prima di
  caricamento primario e applicazione mappe: senza backup recente e
  integro le operazioni applicative sono bloccate e dichiarate.

Flag ``central_identity_sync_mode``: ``off`` = inventario/backup soli
strumenti locali, nessuna proposta né applicazione; ``shadow`` = dry-run
e proposte registrabili, nessuna applicazione; ``on`` + PC primario
confermato (D2) = applicazioni possibili. Nessuna scelta automatica del
primario: l'inventario dichiara solo i criteri D1.

Ruoli distinti e non intercambiabili: l'**amministrazione** è l'unica
che carica le fatture, in formato XML (FatturaPA), ed è la sorgente
delle fatture; gli **altri PC consultano le fatture in sola lettura** e
non le importano. Il **primario identità (D2)** decide sulle identità
prodotti; i PC non primari possono solo proporre (identità) e consultare
(fatture). L'inventario non assume import distribuito su ogni PC.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .identity_pull import _apply_map_for, record_uuid_map
from .identity_sync import (
    _actor,
    _set_setting,
    _setting,
    _valid_uuid,
    get_sync_mode,
    primary_status,
)
from .models import (
    IdentityBootstrapMapProposal,
    IdentityBootstrapRun,
    IdentityConflictItem,
    IdentityOutbox,
    IdentityUuidMap,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    ProductTracking,
    Supplier,
)

LAST_BOOTSTRAP_KEY = "central_identity_last_bootstrap"
BACKUP_KEY = "central_identity_bootstrap_backup"
BACKUP_MAX_AGE_SECONDS = 24 * 3600

# Ruolo del PC rispetto alle fatture (roadmap rielaborata 2026-12-16,
# decisione D10): l'import XML (FatturaPA) è riservato al PC designato
# ``administration``; un PC designato ``consultation`` può solo consultare
# le fatture. Senza designazione il comportamento resta quello storico
# (import consentito) e la diagnostica dichiara ``designated: false``:
# il blocco si attiva con la designazione esplicita nel wizard, mai in
# silenzio a un aggiornamento.
PC_ROLE_KEY = "central_identity_pc_role"
PC_ROLES = ("administration", "consultation")


def get_pc_role(db: Session) -> dict[str, Any]:
    """Ruolo fatture di questo PC: designato o non ancora designato."""
    raw = (_setting(db, PC_ROLE_KEY) or "").strip().lower()
    role = raw if raw in PC_ROLES else None
    return {
        "role": role,
        "designated": role is not None,
        "import_allowed": role != "consultation",
        "consultation_only": role == "consultation",
        "import_authority": "administration",
        "import_format": "XML FatturaPA",
    }


def set_pc_role(db: Session, role: str, *, actor: str) -> dict[str, Any]:
    """Designazione esplicita del ruolo PC (azione umana nel wizard)."""
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    normalized = str(role or "").strip().lower()
    if normalized not in PC_ROLES:
        raise ValueError("pc_role_invalid")
    _set_setting(db, PC_ROLE_KEY, normalized)
    run = IdentityBootstrapRun(
        kind="pc_role", status="completed", actor=actor,
        summary_json=json.dumps({"role": normalized}, sort_keys=True))
    db.add(run)
    db.commit()
    return get_pc_role(db)


def require_invoice_import_allowed(db: Session) -> None:
    """Blocco backend import fatture: solo il PC amministrazione importa.

    Chiamata dagli endpoint di import (anteprima, lotto, conferma): un
    PC in sola consultazione riceve un rifiuto dichiarato, non un
    pulsante nascosto. Le letture/consultazioni non passano di qui.
    """
    if get_pc_role(db)["consultation_only"]:
        raise ValueError("invoice_import_admin_only")

#: Azioni decisione considerate umane ai fini dell'inventario (D1: il
#: primario è il PC con decisioni più curate, non un conteggio cieco).
_HUMAN_ACTORS_EXCLUDED = {"system", "matcher", "auto"}


def _now() -> datetime:
    return datetime.now()


def _stamp() -> str:
    """Timestamp diagnostico UTC con fuso: stessa shape di last_pull C3."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _json_loads(raw: str | None) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None


def _counts(db: Session, column: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    for value, total in db.execute(
            select(column, func.count()).group_by(column)).all():
        out[str(value)] = int(total)
    return dict(sorted(out.items()))


# ---------------------------------------------------------------------------
# Inventario sola lettura (D1: criteri dichiarati, nessuna scelta)

def build_inventory(db: Session) -> dict[str, Any]:
    """Fotografia confrontabile del PC: soli conteggi + impronta UUID.

    Non scrive nulla e non espone nomi, descrizioni o testi liberi: due
    inventari si confrontano per conteggi e ``fingerprint``.
    """
    products_by_status = _counts(db, Product.status)
    products_by_identity = _counts(db, Product.identity_state)
    aliases_by_status = _counts(db, ProductAlias.status)
    decisions_total = int(db.scalar(
        select(func.count()).select_from(ProductMatchDecision)) or 0)
    human_decisions = int(db.scalar(
        select(func.count()).select_from(ProductMatchDecision).where(
            func.lower(ProductMatchDecision.actor).notin_(
                _HUMAN_ACTORS_EXCLUDED))) or 0)
    rows_total = int(db.scalar(
        select(func.count()).select_from(InvoiceRow)) or 0)
    rows_with_product = int(db.scalar(
        select(func.count()).select_from(InvoiceRow).where(
            InvoiceRow.product_id.is_not(None))) or 0)
    reliable_rows = int(db.scalar(
        select(func.count()).select_from(InvoiceRowMatch)
        .join(Product, Product.id == InvoiceRowMatch.product_id)
        .where(InvoiceRowMatch.status.in_(("confirmed", "auto_high")),
               Product.status == "active",
               Product.identity_state == "confirmed")) or 0)
    fingerprint_rows = db.execute(
        select(Product.uuid, Product.status, Product.identity_state)
        .order_by(Product.uuid)).all()
    fingerprint = hashlib.sha256(json.dumps(
        [[str(u).lower(), str(s), str(i)] for u, s, i in fingerprint_rows],
        separators=(",", ":")).encode("utf-8")).hexdigest()
    primary = primary_status(db)
    inventory = {
        "generated_at": _stamp(),
        "read_only": True,
        "contains_personal_data": False,
        "products": {
            "total": sum(products_by_status.values()),
            "by_status": products_by_status,
            "by_identity_state": products_by_identity,
        },
        "aliases": {
            "total": sum(aliases_by_status.values()),
            "by_status": aliases_by_status,
            "confirmed": aliases_by_status.get("confirmed", 0),
            "rejected": aliases_by_status.get("rejected", 0),
        },
        "decisions": {"total": decisions_total, "human": human_decisions},
        "relationships": _counts(db, ProductRelationship.status),
        "configs": int(db.scalar(
            select(func.count()).select_from(ProductConfig)) or 0),
        "tracking": {
            "total": int(db.scalar(
                select(func.count()).select_from(ProductTracking)) or 0),
            "enabled": int(db.scalar(
                select(func.count()).select_from(ProductTracking).where(
                    ProductTracking.enabled.is_(True))) or 0),
        },
        "suppliers": int(db.scalar(
            select(func.count()).select_from(Supplier)) or 0),
        "invoice_rows": {
            "total": rows_total,
            "with_product": rows_with_product,
            "reliable": reliable_rows,
            "coverage_basis": (
                "righe con match confirmed/auto_high verso prodotto attivo "
                "confermato / righe totali"),
            "coverage_percent": (
                round(100.0 * reliable_rows / rows_total, 2)
                if rows_total else None),
        },
        # Ruolo fatture dichiarato (regola di Domenico): le fatture le
        # carica SOLO l'amministrazione, in XML (FatturaPA), ed è la
        # sorgente; gli altri PC le consultano in sola lettura e non
        # importano nulla. La copertura qui sopra conta le righe
        # presenti localmente, da qualunque canale legittimo arrivino:
        # non implica import distribuito. Ruolo distinto dal primario
        # identità D2, che riguarda le decisioni di identità, non le
        # fatture; la consultazione fatture è distinta anche dalle
        # proposte identità che i PC non primari possono fare (D2).
        "invoice_source": {
            "import_authority": "administration",
            "import_format": "XML FatturaPA",
            "other_pcs": "read_only_consultation",
            "import_by_other_pcs": False,
        },
        "sync": {
            "mode": get_sync_mode(db),
            "device_registered": primary["device_id"] is not None,
            "primary_confirmed": primary["primary_confirmed"],
            "central_primary_verified": primary["central_primary_verified"],
            "outbox": _counts(db, IdentityOutbox.status),
            "uuid_map_entries": int(db.scalar(
                select(func.count()).select_from(IdentityUuidMap)) or 0),
        },
        "fingerprint": fingerprint,
        "primary_choice": {
            "automatic": False,
            "criteria": (
                "D1: archivio e decisioni umane più curati; l'inventario "
                "dichiara i conteggi, la scelta resta di Domenico"),
        },
    }
    return inventory


def record_inventory(db: Session, *, actor: str) -> dict[str, Any]:
    """Esegue l'inventario e ne conserva il riepilogo diagnostico."""
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    inventory = build_inventory(db)
    run = IdentityBootstrapRun(
        kind="inventory", status="completed", actor=actor,
        summary_json=json.dumps(inventory, ensure_ascii=False, sort_keys=True))
    db.add(run)
    _set_setting(db, LAST_BOOTSTRAP_KEY, json.dumps({
        "step": "inventory", "at": inventory["generated_at"],
        "fingerprint": inventory["fingerprint"],
        "products": inventory["products"]["total"],
        "human_decisions": inventory["decisions"]["human"],
    }, sort_keys=True))
    db.commit()
    return {"run_key": str(run.run_key), **inventory}


# ---------------------------------------------------------------------------
# Inventario leggero (altri PC) e completamento normalizzazione


def build_light_inventory(db: Session) -> dict[str, Any]:
    """Inventario leggero per i PC non amministrazione (roadmap §C5.3).

    Solo ciò che non deve andare perso di un PC secondario: le config di
    normalizzazione già inserite localmente e le proposte identità in
    sospeso. Niente archivio fatture: le fatture arrivano
    dall'amministrazione e si consultano, non si inventariano qui.
    """
    active = select(Product).where(Product.status == "active")
    missing_pieces = int(db.scalar(
        select(func.count()).select_from(Product)
        .outerjoin(ProductConfig, ProductConfig.product_id == Product.id)
        .where(Product.status == "active",
               ProductConfig.pieces_per_pack.is_(None))) or 0)
    missing_content = int(db.scalar(
        select(func.count()).select_from(Product).where(
            Product.status == "active",
            Product.contenuto_quantita.is_(None))) or 0)
    missing_any = int(db.scalar(
        select(func.count()).select_from(Product)
        .outerjoin(ProductConfig, ProductConfig.product_id == Product.id)
        .where(Product.status == "active",
               ProductConfig.pieces_per_pack.is_(None),
               Product.contenuto_quantita.is_(None))) or 0)
    del active
    return {
        "generated_at": _stamp(),
        "read_only": True,
        "contains_personal_data": False,
        "scope": "light_other_pc",
        "pc_role": get_pc_role(db),
        "normalization": {
            "configs": int(db.scalar(
                select(func.count()).select_from(ProductConfig)) or 0),
            "products_missing_pieces": missing_pieces,
            "products_missing_content": missing_content,
            "products_missing_normalization": missing_any,
        },
        "identity_proposals": {
            "review_open": int(db.scalar(
                select(func.count()).select_from(ProductReviewItem).where(
                    ProductReviewItem.status == "open")) or 0),
            "conflicts_proposed": int(db.scalar(
                select(func.count()).select_from(IdentityConflictItem).where(
                    IdentityConflictItem.status == "proposed")) or 0),
        },
        "invoice_source": {
            "import_authority": "administration",
            "import_format": "XML FatturaPA",
            "other_pcs": "read_only_consultation",
            "import_by_other_pcs": False,
        },
    }


def complete_normalization(db: Session, *, product_uuid: str,
                           pieces_per_pack: Any = None,
                           content_quantity: Any = None,
                           content_unit: str | None = None,
                           normalization_unit: str | None = None,
                           actor: str) -> dict[str, Any]:
    """Unica scrittura consentita agli altri PC (roadmap rielaborata).

    Completa SOLO dati di normalizzazione mancanti (pezzi per confezione,
    quantità/unità di contenuto, unità di normalizzazione) di un prodotto
    attivo, con attribuzione (attore + timestamp) e cattura sync C2 come
    config condivisa (D3). Se un valore esiste già ed è diverso NON viene
    sovrascritto: nasce un conflitto ``config_divergent`` nella coda C4
    (o viene riusato quello già aperto) e nulla cambia. Le descrizioni
    originali delle fatture non vengono mai toccate.
    """
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    if not _valid_uuid(product_uuid):
        raise ValueError("product_uuid_invalid")
    product = db.scalars(select(Product).where(
        func.lower(Product.uuid) == str(product_uuid).lower())).first()
    if product is None:
        raise ValueError("product_not_found")
    if product.status != "active":
        raise ValueError("product_not_active")

    def _number(value: Any, code: str) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError(code)
        try:
            number = float(value)
        except (TypeError, ValueError):
            raise ValueError(code) from None
        if number != number or number in (float("inf"), float("-inf")) \
                or number <= 0:
            raise ValueError(code)
        return number

    pieces = _number(pieces_per_pack, "pieces_per_pack_invalid")
    quantity = _number(content_quantity, "content_quantity_invalid")
    unit = str(content_unit or "").strip() or None
    norm_unit = str(normalization_unit or "").strip() or None
    if quantity is not None and unit is None and not product.contenuto_unita:
        raise ValueError("content_unit_required")
    if pieces is None and quantity is None and norm_unit is None:
        raise ValueError("normalization_empty")

    config = db.get(ProductConfig, product.id)
    current = {
        "pieces_per_pack": (float(config.pieces_per_pack)
                            if config is not None
                            and config.pieces_per_pack is not None else None),
        "content_quantity": (float(product.contenuto_quantita)
                             if product.contenuto_quantita is not None
                             else None),
        "content_unit": product.contenuto_unita,
        "normalization_unit": (config.normalization_unit
                               if config is not None else None),
    }
    proposed = {
        "pieces_per_pack": pieces,
        "content_quantity": quantity,
        "content_unit": unit,
        "normalization_unit": norm_unit,
    }
    divergent = {
        field: {"current": current[field], "proposed": proposed[field]}
        for field in proposed
        if proposed[field] is not None and current[field] is not None
        and proposed[field] != current[field]
    }
    if divergent:
        key = f"normalization:{str(product.uuid).lower()}"
        item = db.scalars(select(IdentityConflictItem).where(
            IdentityConflictItem.conflict_key == key)).first()
        if item is None:
            item = IdentityConflictItem(
                conflict_key=key, source="local",
                conflict_type="config_divergent", entity_type="config",
                entity_key=f"product:{str(product.uuid).lower()}",
                entity_uuid=str(product.uuid).lower(),
                incumbent_json=json.dumps(
                    {"values": current}, sort_keys=True),
                challenger_json=json.dumps(
                    {"values": proposed, "actor": actor}, sort_keys=True),
                status="open")
            db.add(item)
            db.flush()
        run = IdentityBootstrapRun(
            kind="normalization", status="conflict", actor=actor,
            summary_json=json.dumps(
                {"product_uuid": str(product.uuid).lower(),
                 "divergent": sorted(divergent)}, sort_keys=True))
        db.add(run)
        db.commit()
        return {"status": "conflict", "applied": [],
                "divergent": divergent,
                "conflict_key": key,
                "conflict_id": item.id,
                "product_uuid": str(product.uuid).lower(),
                "note": ("valore esistente diverso: nessuna sovrascrittura; "
                         "conflitto config_divergent in coda C4")}

    applied: list[str] = []
    if pieces is not None and current["pieces_per_pack"] is None:
        if config is None:
            config = ProductConfig(product_id=product.id)
            db.add(config)
        config.pieces_per_pack = pieces
        applied.append("pieces_per_pack")
    if norm_unit is not None and current["normalization_unit"] is None:
        if config is None:
            config = ProductConfig(product_id=product.id)
            db.add(config)
        config.normalization_unit = norm_unit
        applied.append("normalization_unit")
    if quantity is not None and current["content_quantity"] is None:
        from decimal import Decimal
        product.contenuto_quantita = Decimal(str(quantity))
        applied.append("content_quantity")
    if unit is not None and current["content_unit"] is None:
        product.contenuto_unita = unit
        applied.append("content_unit")
    if config is not None and applied:
        config.version = int(config.version or 0) + 1
    run = IdentityBootstrapRun(
        kind="normalization", status="completed", actor=actor,
        summary_json=json.dumps(
            {"product_uuid": str(product.uuid).lower(),
             "applied": applied, "at": _stamp()}, sort_keys=True))
    db.add(run)
    db.commit()
    return {"status": "completed" if applied else "already_complete",
            "applied": applied, "divergent": {},
            "product_uuid": str(product.uuid).lower(),
            "actor": actor,
            "note": ("completamento attribuito; la config è catturata "
                     "dalla sync C2 come config condivisa (D3)")}


# ---------------------------------------------------------------------------
# Backup SQLite verificato

def _database_path(db: Session) -> Path | None:
    bind = db.get_bind()
    url = getattr(bind, "url", None)
    if url is None or url.get_backend_name() != "sqlite" or not url.database \
            or url.database == ":memory:":
        return None
    return Path(url.database).resolve()


def create_verified_backup(db: Session, *, actor: str) -> dict[str, Any]:
    """Copia SQLite via backup API + integrity_check + hash, dichiarata.

    Il percorso del file resta locale e non viene esposto nel riepilogo
    diagnostico (solo esito, dimensione e impronta).
    """
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    path = _database_path(db)
    if path is None or not path.exists():
        return {"verified": False, "blocked": True,
                "error_code": "bootstrap_backup_unavailable_memory_db"}
    from .config import settings
    target_dir = settings.data_dir / "backups" / "bootstrap"
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    target = target_dir / f"bootstrap-{stamp}-{path.stem}.db"
    source = sqlite3.connect(path)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
        integrity = destination.execute("PRAGMA integrity_check").fetchone()
    finally:
        destination.close()
        source.close()
    if integrity != ("ok",):
        target.unlink(missing_ok=True)
        return {"verified": False, "blocked": True,
                "error_code": "bootstrap_backup_integrity_failed"}
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    record = {"verified": True, "at": _stamp(),
              "bytes": target.stat().st_size, "sha256": digest,
              "integrity": "ok", "actor": actor}
    _set_setting(db, BACKUP_KEY, json.dumps(record, sort_keys=True))
    run = IdentityBootstrapRun(
        kind="backup", status="completed", actor=actor,
        summary_json=json.dumps(record, sort_keys=True))
    db.add(run)
    db.commit()
    return {**record, "run_key": str(run.run_key)}


def backup_status(db: Session) -> dict[str, Any]:
    raw = _json_loads(_setting(db, BACKUP_KEY))
    if not isinstance(raw, dict) or raw.get("verified") is not True \
            or raw.get("integrity") != "ok" \
            or not isinstance(raw.get("bytes"), int) or raw["bytes"] <= 0 \
            or not isinstance(raw.get("sha256"), str) \
            or len(raw["sha256"]) != 64:
        return {"verified": False, "fresh": False, "at": None,
                "bytes": None, "sha256": None}
    at = raw.get("at")
    fresh = False
    if isinstance(at, str):
        try:
            parsed = datetime.fromisoformat(at.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            age = (datetime.now(timezone.utc) - parsed).total_seconds()
            fresh = 0 <= age <= BACKUP_MAX_AGE_SECONDS
        except ValueError:
            fresh = False
    return {"verified": True, "fresh": fresh,
            "at": at if isinstance(at, str) else None,
            "bytes": raw["bytes"], "sha256": raw["sha256"]}


def _require_fresh_backup(db: Session) -> None:
    status = backup_status(db)
    if not status["verified"] or not status["fresh"]:
        raise ValueError("bootstrap_backup_required")


# ---------------------------------------------------------------------------
# Dry-run shadow e proposte mappa UUID

def _attrs_compatible(local: Product, central: dict[str, Any]) -> bool:
    """Attributi dichiarati compatibili: nessun conflitto esplicito."""
    for local_value, key in ((local.marca, "brand"), (local.gusto, "flavor"),
                             (local.contenuto_unita, "content_unit")):
        central_value = central.get(key)
        if local_value and isinstance(central_value, str) and central_value \
                and str(local_value).strip().lower() != central_value.strip().lower():
            return False
    if local.contenuto_quantita is not None \
            and isinstance(central.get("content_quantity"), (int, float)):
        if float(local.contenuto_quantita) != float(central["content_quantity"]):
            return False
    return True


def _validate_central_products(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or len(raw) > 5000:
        raise ValueError("central_products_invalid")
    products = []
    for item in raw:
        if not isinstance(item, dict) or not _valid_uuid(item.get("product_uuid")) \
                or not isinstance(item.get("normalized_name"), str) \
                or not item["normalized_name"].strip():
            raise ValueError("central_products_invalid")
        aliases = item.get("confirmed_aliases") or []
        if not isinstance(aliases, list) or len(aliases) > 200:
            raise ValueError("central_products_invalid")
        clean_aliases = []
        for alias in aliases:
            if not isinstance(alias, dict) \
                    or not isinstance(alias.get("normalized"), str):
                raise ValueError("central_products_invalid")
            clean_aliases.append({
                "normalized": alias["normalized"].strip().lower(),
                "supplier_code_normalized": (
                    str(alias["supplier_code_normalized"]).strip().upper()
                    if isinstance(alias.get("supplier_code_normalized"), str)
                    and alias["supplier_code_normalized"].strip() else None),
            })
        products.append({
            "product_uuid": str(item["product_uuid"]).lower(),
            "normalized_name": item["normalized_name"].strip().lower(),
            "brand": item.get("brand"), "flavor": item.get("flavor"),
            "content_quantity": item.get("content_quantity"),
            "content_unit": item.get("content_unit"),
            "confirmed_aliases": clean_aliases,
        })
    return products


def _propose_for(db: Session, local: Product,
                 central: dict[str, Any]) -> dict[str, Any] | None:
    """Evidenza per una coppia locale/centrale; None = nessuna proposta."""
    local_uuid = str(local.uuid).lower()
    central_uuid = central["product_uuid"]
    if local_uuid == central_uuid or local.status == "merged":
        return None
    # Coppia già decisa: mappa esistente o proposta chiusa non si ripropone.
    if db.scalars(select(IdentityUuidMap).where(
            IdentityUuidMap.local_uuid == local_uuid,
            IdentityUuidMap.central_uuid == central_uuid)).first():
        return None
    existing = db.scalars(select(IdentityBootstrapMapProposal).where(
        IdentityBootstrapMapProposal.local_uuid == local_uuid,
        IdentityBootstrapMapProposal.central_uuid == central_uuid)).first()
    if existing is not None and existing.status != "proposed":
        return None
    local_aliases = db.scalars(select(ProductAlias).where(
        ProductAlias.product_id == local.id,
        ProductAlias.status == "confirmed")).all()
    central_alias_keys = {
        (a["normalized"], a["supplier_code_normalized"])
        for a in central["confirmed_aliases"]}
    shared_alias = False
    shared_code = False
    for alias in local_aliases:
        normalized = (alias.normalized or "").strip().lower()
        code = (alias.supplier_code_normalized or "").strip().upper() or None
        if any(normalized == key[0] for key in central_alias_keys):
            shared_alias = True
        if code and any(code == key[1] for key in central_alias_keys if key[1]):
            shared_code = True
    same_name = (local.nome_normalizzato or "").strip().lower() == \
        central["normalized_name"]
    compatible = _attrs_compatible(local, central)
    if not compatible:
        return None
    if shared_alias and shared_code:
        strength, evidence = "evident", ["confirmed_alias_and_supplier_code"]
    elif shared_alias and same_name:
        strength, evidence = "evident", ["confirmed_alias_and_name"]
    elif shared_alias or (same_name and shared_code):
        strength, evidence = "candidate", (
            ["confirmed_alias"] if shared_alias else ["name_and_supplier_code"])
    elif same_name:
        strength, evidence = "weak", ["normalized_name_only"]
    else:
        return None
    return {"local_uuid": local_uuid, "central_uuid": central_uuid,
            "strength": strength,
            "evidence": {"signals": evidence, "automatic": False,
                         "attrs_compatible": True,
                         "same_normalized_name": same_name}}


def compute_map_proposals(db: Session,
                          central_products: Any) -> list[dict[str, Any]]:
    """Proposte in memoria: nessuna scrittura (cuore del dry-run)."""
    centrals = _validate_central_products(central_products)
    by_uuid = {c["product_uuid"]: c for c in centrals}
    proposals: list[dict[str, Any]] = []
    for local in db.scalars(select(Product).where(
            Product.status != "merged")).all():
        if not local.uuid:
            continue
        candidates = []
        if str(local.uuid).lower() not in by_uuid:
            candidates = centrals
        for central in candidates:
            proposal = _propose_for(db, local, central)
            if proposal is not None:
                proposals.append(proposal)
    return sorted(proposals,
                  key=lambda p: (p["local_uuid"], p["central_uuid"]))


def bootstrap_dry_run(db: Session, central_products: Any, *,
                      actor: str) -> dict[str, Any]:
    """Report shadow/bootstrap: confronto dichiarato, zero scritture.

    Non persiste proposte, mappe o riepiloghi: il riepilogo ritornato è
    l'unico esito. Le proposte diventano righe solo con
    ``generate_map_proposals`` esplicito.
    """
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    mode = get_sync_mode(db)
    if mode == "off":
        return {"mode": mode, "blocked": True,
                "error_code": "bootstrap_requires_shadow_or_on",
                "persisted": False, "proposals": []}
    inventory = build_inventory(db)
    centrals = _validate_central_products(central_products)
    proposals = compute_map_proposals(db, centrals)
    known = sum(1 for p in db.scalars(select(Product)).all()
                if p.uuid and str(p.uuid).lower()
                in {c["product_uuid"] for c in centrals})
    return {
        "mode": mode, "dry_run": True, "persisted": False,
        "automatic_merge": False, "automatic_primary_choice": False,
        "local_products": inventory["products"]["total"],
        "central_products": len(centrals),
        "already_known_uuid": known,
        "proposals": proposals,
        "proposals_by_strength": {
            strength: sum(1 for p in proposals if p["strength"] == strength)
            for strength in ("evident", "candidate", "weak")},
        "gates": {"g2_primary_load": "future_gate_not_executed",
                  "g3_shadow_other_pcs": "future_gate_not_executed"},
    }


def generate_map_proposals(db: Session, central_products: Any, *,
                           actor: str) -> dict[str, Any]:
    """Persiste le proposte calcolate (coda locale, nessuna applicazione)."""
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    mode = get_sync_mode(db)
    if mode == "off":
        raise ValueError("bootstrap_requires_shadow_or_on")
    proposals = compute_map_proposals(db, central_products)
    created = 0
    for proposal in proposals:
        key = f"{proposal['local_uuid']}->{proposal['central_uuid']}"
        existing = db.scalars(select(IdentityBootstrapMapProposal).where(
            IdentityBootstrapMapProposal.proposal_key == key)).first()
        if existing is not None:
            continue
        db.add(IdentityBootstrapMapProposal(
            proposal_key=key, local_uuid=proposal["local_uuid"],
            central_uuid=proposal["central_uuid"],
            evidence_json=json.dumps(proposal["evidence"], sort_keys=True),
            strength=proposal["strength"], status="proposed"))
        created += 1
    run = IdentityBootstrapRun(
        kind="reconcile", status="completed", actor=actor,
        summary_json=json.dumps({"proposals_created": created,
                                 "proposals_total_computed": len(proposals)},
                                sort_keys=True))
    db.add(run)
    _set_setting(db, LAST_BOOTSTRAP_KEY, json.dumps({
        "step": "reconcile", "at": _stamp(),
        "proposals_created": created}, sort_keys=True))
    db.commit()
    return {"created": created, "computed": len(proposals),
            "run_key": str(run.run_key), "persisted": True,
            "automatic_merge": False}


def serialize_proposal(item: IdentityBootstrapMapProposal) -> dict[str, Any]:
    return {
        "id": item.id, "proposal_key": item.proposal_key,
        "local_uuid": item.local_uuid, "central_uuid": item.central_uuid,
        "evidence": _json_loads(item.evidence_json),
        "strength": item.strength, "status": item.status,
        "decided_by": item.decided_by, "decision_uuid": item.decision_uuid,
        "created_at": item.created_at.isoformat(timespec="seconds")
        if item.created_at else None,
        "decided_at": item.decided_at.isoformat(timespec="seconds")
        if item.decided_at else None,
    }


def list_map_proposals(db: Session, *, status: str = "proposed") -> dict[str, Any]:
    query = select(IdentityBootstrapMapProposal)
    if status != "all":
        query = query.where(IdentityBootstrapMapProposal.status == status)
    items = db.scalars(query.order_by(
        IdentityBootstrapMapProposal.created_at,
        IdentityBootstrapMapProposal.id)).all()
    counts: dict[str, int] = {}
    for row_status, total in db.execute(
            select(IdentityBootstrapMapProposal.status, func.count())
            .group_by(IdentityBootstrapMapProposal.status)).all():
        counts[str(row_status)] = int(total)
    return {"proposals": [serialize_proposal(i) for i in items],
            "counts": counts, "mode": get_sync_mode(db),
            "primary": primary_status(db)}


def _proposal_token(item: IdentityBootstrapMapProposal) -> str:
    material = json.dumps({
        "key": item.proposal_key, "status": item.status,
        "local": item.local_uuid, "central": item.central_uuid,
        "evidence": item.evidence_json,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def preview_map_proposal(db: Session,
                         item: IdentityBootstrapMapProposal) -> dict[str, Any]:
    """Anteprima obbligatoria: dichiara effetto e blocchi, non applica."""
    local = db.scalars(select(Product).where(
        func.lower(Product.uuid) == item.local_uuid)).first()
    target = db.scalars(select(Product).where(
        func.lower(Product.uuid) == item.central_uuid)).first()
    mode = get_sync_mode(db)
    primary = primary_status(db)
    backup = backup_status(db)
    blockers: list[str] = []
    if item.status != "proposed":
        blockers.append("proposal_not_open")
    if mode != "on":
        blockers.append("sync_not_on")
    if not primary["primary_confirmed"]:
        blockers.append("primary_not_confirmed")
    if not (backup["verified"] and backup["fresh"]):
        blockers.append("bootstrap_backup_required")
    if local is None:
        blockers.append("local_product_missing")
    return {
        "proposal": serialize_proposal(item),
        "impact": {
            "automatic": False, "merge": False,
            "effect": ("il prodotto locale viene ripuntato all'UUID "
                       "centrale via mappa C3; nessun altro prodotto "
                       "viene fuso o cancellato"),
            "local_product_uuid": item.local_uuid,
            "central_uuid": item.central_uuid,
            "target_already_present_locally": target is not None,
            "target_conflict_if_applied": bool(
                target is not None and local is not None
                and target.id != local.id),
            "blockers": blockers,
            "applicable": not blockers,
        },
        "preview_token": _proposal_token(item),
    }


def _record_map_decision(db: Session, *, action: str, actor: str,
                         item: IdentityBootstrapMapProposal,
                         local: Product | None) -> ProductMatchDecision:
    decision = ProductMatchDecision(
        action=action, actor=actor,
        source_key=f"bootstrap:{item.proposal_key}",
        product_id=local.id if local is not None else None,
        before_json=json.dumps({"status": "proposed"}, sort_keys=True),
        after_json=json.dumps({
            "local_uuid": item.local_uuid, "central_uuid": item.central_uuid,
            "strength": item.strength}, sort_keys=True),
        idempotency_key=f"c5:{item.proposal_key}:{action}",
        created_at=_now())
    db.add(decision)
    db.flush()
    return decision


def approve_map_proposal(db: Session, item: IdentityBootstrapMapProposal, *,
                         actor: str, preview_token: str) -> dict[str, Any]:
    """Approvazione umana: registra la mappa e la applica via C3.

    Fail-closed: anteprima valida, sync ``on``, primario confermato (D2),
    backup verificato fresco. Se il target è già occupato da un prodotto
    distinto, la proposta va in ``conflict`` senza ripuntamenti parziali
    (la risoluzione resta alla coda C4).
    """
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    if item.status != "proposed":
        raise ValueError("proposal_not_open")
    preview = preview_map_proposal(db, item)
    if preview_token != preview["preview_token"]:
        raise ValueError("preview_token_invalid_or_stale")
    if preview["impact"]["blockers"]:
        raise ValueError(preview["impact"]["blockers"][0])
    local = db.scalars(select(Product).where(
        func.lower(Product.uuid) == item.local_uuid)).first()
    entry = record_uuid_map(
        db, item.local_uuid, item.central_uuid,
        reason="bootstrap_match", decided_by=actor,
        device_id=primary_status(db)["device_id"])
    if entry is None:
        raise ValueError("uuid_map_not_recordable")
    savepoint = db.begin_nested()
    outcome = _apply_map_for(db, item.central_uuid)
    if outcome != "ok":
        savepoint.rollback()
        # La mappa registrata resta come evidenza approvata, ma non viene
        # applicata: la proposta è un conflitto dichiarato verso C4.
        item.status = "conflict"
        item.decided_by = actor
        item.decided_at = _now()
        item.updated_at = _now()
        db.commit()
        return {"proposal": serialize_proposal(item), "applied": False,
                "conflict": True, "error_code": "uuid_map_target_exists"}
    savepoint.commit()
    decision = _record_map_decision(
        db, action="bootstrap_map_approve", actor=actor, item=item, local=local)
    item.status = "applied"
    item.decided_by = actor
    item.decision_uuid = str(decision.uuid).lower() if decision.uuid else None
    item.decided_at = _now()
    item.updated_at = _now()
    db.commit()
    return {"proposal": serialize_proposal(item), "applied": True,
            "conflict": False, "decision_uuid": item.decision_uuid}


def reject_map_proposal(db: Session, item: IdentityBootstrapMapProposal, *,
                        actor: str, preview_token: str) -> dict[str, Any]:
    """Rifiuto umano append-only: la coppia non viene riproposta."""
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    if item.status != "proposed":
        raise ValueError("proposal_not_open")
    if preview_token != _proposal_token(item):
        raise ValueError("preview_token_invalid_or_stale")
    if get_sync_mode(db) == "off":
        raise ValueError("sync_off_read_only")
    local = db.scalars(select(Product).where(
        func.lower(Product.uuid) == item.local_uuid)).first()
    decision = _record_map_decision(
        db, action="bootstrap_map_reject", actor=actor, item=item, local=local)
    item.status = "rejected"
    item.decided_by = actor
    item.decision_uuid = str(decision.uuid).lower() if decision.uuid else None
    item.decided_at = _now()
    item.updated_at = _now()
    db.commit()
    return {"proposal": serialize_proposal(item), "applied": False,
            "decision_uuid": item.decision_uuid}


# ---------------------------------------------------------------------------
# Caricamento primario riprendibile (checkpoint su outbox reale C2)

def load_checkpoint(db: Session) -> dict[str, Any]:
    counts = _counts(db, IdentityOutbox.status)
    total = sum(counts.values())
    acked = counts.get("acked", 0)
    pending = counts.get("pending", 0) + counts.get("pushing", 0) \
        + counts.get("suspended", 0)
    blocked = counts.get("conflict", 0) + counts.get("dead_letter", 0)
    if total == 0:
        status = "not_started"
    elif blocked:
        status = "blocked"
    elif pending:
        status = "in_progress"
    else:
        status = "complete"
    return {"status": status, "total_events": total, "acked": acked,
            "pending": pending, "blocked": blocked,
            "conflict": counts.get("conflict", 0),
            "dead_letter": counts.get("dead_letter", 0),
            "resumable": status in {"in_progress", "blocked"},
            "resume_action": ("push C2 idempotente: gli eventi ackati non "
                              "vengono rispediti, i pendenti riprendono "
                              "dal checkpoint")}


def start_primary_load(db: Session, *, actor: str) -> dict[str, Any]:
    """Apre (o riprende) il run di caricamento: nessun invio qui.

    L'invio resta il push C2; questo passo dichiara i prerequisiti
    (primario confermato D2, backup verificato) e fissa il checkpoint.
    """
    if _actor(actor) != actor or not actor:
        raise ValueError("actor_invalid")
    if get_sync_mode(db) != "on":
        raise ValueError("bootstrap_load_requires_sync_on")
    if not primary_status(db)["primary_confirmed"]:
        raise ValueError("primary_not_confirmed")
    _require_fresh_backup(db)
    run = db.scalars(select(IdentityBootstrapRun).where(
        IdentityBootstrapRun.kind == "primary_load",
        IdentityBootstrapRun.status.in_(("started", "in_progress", "blocked"))
    ).order_by(IdentityBootstrapRun.id.desc())).first()
    checkpoint = load_checkpoint(db)
    if run is None:
        run = IdentityBootstrapRun(kind="primary_load", actor=actor)
        db.add(run)
    run.status = checkpoint["status"] if checkpoint["status"] != "not_started" \
        else "started"
    run.actor = actor
    run.checkpoint_json = json.dumps(checkpoint, sort_keys=True)
    run.summary_json = json.dumps(
        {"gate": "G2", "gate_state": "future_gate_not_executed_here"},
        sort_keys=True)
    run.updated_at = _now()
    _set_setting(db, LAST_BOOTSTRAP_KEY, json.dumps({
        "step": "primary_load", "at": _stamp(),
        "status": run.status}, sort_keys=True))
    db.commit()
    return {"run_key": str(run.run_key), "status": run.status,
            "checkpoint": checkpoint,
            "gate": "G2", "gate_state": "future_gate_not_executed_here"}


def record_load_push_result(db: Session, result: dict[str, Any]) -> dict[str, Any]:
    """Aggiorna il checkpoint del run dopo un push C2 (ripresa inclusa)."""
    run = db.scalars(select(IdentityBootstrapRun).where(
        IdentityBootstrapRun.kind == "primary_load",
        IdentityBootstrapRun.status.in_(("started", "in_progress", "blocked"))
    ).order_by(IdentityBootstrapRun.id.desc())).first()
    checkpoint = load_checkpoint(db)
    if run is None:
        return {"run_key": None, "checkpoint": checkpoint}
    run.status = checkpoint["status"]
    run.checkpoint_json = json.dumps({
        **checkpoint,
        "last_push": {key: result.get(key) for key in
                      ("accepted", "duplicate", "conflict", "rejected")
                      if isinstance(result.get(key), int)},
    }, sort_keys=True)
    run.updated_at = _now()
    db.commit()
    return {"run_key": str(run.run_key), "status": run.status,
            "checkpoint": checkpoint}


# ---------------------------------------------------------------------------
# Stato wizard / diagnostica

def bootstrap_diagnostics(db: Session) -> dict[str, Any]:
    """Blocco ``bootstrap`` per Salute dati: shape reale, soli riepiloghi."""
    proposal_counts: dict[str, int] = {}
    for status, total in db.execute(
            select(IdentityBootstrapMapProposal.status, func.count())
            .group_by(IdentityBootstrapMapProposal.status)).all():
        proposal_counts[str(status)] = int(total)
    last = _json_loads(_setting(db, LAST_BOOTSTRAP_KEY))
    if not isinstance(last, dict) or not isinstance(last.get("step"), str):
        last = None
    return {
        "wizard_steps": ["inventory", "shadow_report", "primary_choice",
                         "backup", "primary_load", "reconciliation"],
        "last_step": last,
        "primary_selected": bool(primary_status(db)["primary_confirmed"]),
        "primary_choice_automatic": False,
        "backup": backup_status(db),
        "load": load_checkpoint(db),
        "proposals": {
            "proposed": proposal_counts.get("proposed", 0),
            "applied": proposal_counts.get("applied", 0),
            "rejected": proposal_counts.get("rejected", 0),
            "conflict": proposal_counts.get("conflict", 0),
        },
        "uuid_map_entries": int(db.scalar(
            select(func.count()).select_from(IdentityUuidMap)) or 0),
        "pc_role": get_pc_role(db),
        "gates": {"g2_primary_load": "future_gate",
                  "g3_shadow_other_pcs": "future_gate"},
    }
