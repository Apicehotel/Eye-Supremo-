"""Import idempotente delle identità legacy nelle fondazioni Fase 1.

I JSON in ``settings`` restano la fonte compatibile durante la transizione.
Questo import crea/aggiorna prodotti, alias, match e tabelle di configurazione,
ma non fonde prodotti esistenti e non inventa collegamenti ambigui.

Semantica del feature flag:
- ``off`` e ``shadow`` non riempiono ``invoice_rows.product_id`` e non rendono
  visibili i prodotti provvisori creati dai gruppi legacy;
- solo ``on`` riempie ``product_id`` per i match legacy tracciati;
- tornando a ``off``/``shadow``, i soli ``product_id`` riempiti dalla nuova
  logica (provenienza registrata nel match) vengono azzerati, senza toccare
  collegamenti preesistenti o decisioni umane/matcher.

Un setting legacy presente ma malformato (incluso JSON ``null``) non viene
interpretato come vuoto: la sezione corrispondente viene saltata senza
rimozioni o cancellazioni. I gruppi legacy sono decisioni umane globali:
un alias globale ``legacy_group`` può quindi affiancare, senza mutarlo, un
alias specifico di fornitore; alias rifiutati o fuori validità bloccano
però l'intero gruppo, senza collegamenti parziali.
"""
from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import select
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
    identity_write_lock,
    record_decision,
    resolve_active_product,
    set_alias_status,
)
from .product_variants import variant_info

_FILLED_PROVENANCE = "product_identity_v1"


def _load_setting(
    db: Session, key: str, default: Any, errors: list[str]
) -> tuple[Any, bool]:
    """Restituisce (valore, valido). Assente/vuoto è valido; malformato no."""
    setting = db.get(AppSetting, key)
    if setting is None or setting.value is None or not str(setting.value).strip():
        return default, True
    try:
        parsed = json.loads(setting.value)
    except (TypeError, ValueError):
        errors.append(f"{key}_json_non_leggibile")
        return default, False
    if parsed is None:
        # "null" è JSON valido ma non è un formato valido per questi setting:
        # non deve essere confuso con assenza/vuoto e causare rimozioni.
        errors.append(f"{key}_formato_non_valido")
        return default, False
    return parsed, True


def _canonical_groups(raw: Any, errors: list[str]) -> tuple[list[list[str]], bool]:
    if not isinstance(raw, list):
        errors.append("product_groups_formato_non_valido")
        return [], False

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
        if not isinstance(group, (list, tuple)) or any(
            not isinstance(item, str) for item in group
        ):
            # Formato strutturalmente invalido: non applicare rimozioni parziali.
            errors.append("product_groups_gruppo_non_valido")
            return [], False
        names = list(
            dict.fromkeys(
                normalized
                for item in group
                if (normalized := normalize_text(item))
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
    return (
        sorted((sorted(names) for names in merged.values()), key=lambda names: names[0]),
        True,
    )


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


def _alias_valid_on(alias: ProductAlias, on_date: date | None = None) -> bool:
    day = on_date or date.today()
    if alias.valid_from and alias.valid_from > day:
        return False
    if alias.valid_to and alias.valid_to < day:
        return False
    return True


def _alias_resolves(
    alias: ProductAlias,
    *,
    supplier_id: int | None = None,
    on_date: date | None = None,
    allow_supplier_scope: bool = False,
) -> bool:
    """Solo alias confermati, validi e di ambito compatibile risolvono identità."""
    ensure_alias_identity_fields(alias)
    if alias.status != "confirmed" or not _alias_valid_on(alias, on_date):
        return False
    if alias.scope == "global":
        return alias.supplier_id is None
    if alias.scope == "supplier":
        if supplier_id is not None:
            return alias.supplier_id == supplier_id
        return allow_supplier_scope and alias.supplier_id is not None
    return False


def _product_candidates_by_name(
    products: list[Product],
    aliases: list[ProductAlias],
    *,
    allow_supplier_scope: bool = False,
) -> dict[str, set[int]]:
    candidates: dict[str, set[int]] = defaultdict(set)
    rejected_global = {
        (alias.product_id, alias.normalized)
        for alias in aliases
        if alias.scope == "global" and alias.status == "rejected" and alias.normalized
    }
    for product in products:
        ensure_product_identity_fields(product)
        for name in {product.nome_normalizzato, normalize_text(product.nome_canonico or "")}:
            if name and (product.id, name) not in rejected_global:
                candidates[name].add(product.id)
    for alias in aliases:
        if alias.normalized and _alias_resolves(
            alias, allow_supplier_scope=allow_supplier_scope
        ):
            candidates[alias.normalized].add(alias.product_id)
    return candidates


def _aliases_by_normalized(
    aliases: list[ProductAlias],
) -> dict[str, list[ProductAlias]]:
    by_name: dict[str, list[ProductAlias]] = defaultdict(list)
    for alias in sorted(aliases, key=lambda item: item.id or 0):
        ensure_alias_identity_fields(alias)
        by_name[alias.normalized].append(alias)
    return by_name


def _group_blockers(
    names: list[str], aliases_by_name: dict[str, list[ProductAlias]]
) -> list[dict[str, Any]]:
    """Memoria negativa/scadenza: blocca l'intero gruppo, niente parziali."""
    blockers: list[dict[str, Any]] = []
    for name in names:
        for alias in aliases_by_name.get(name, []):
            ensure_alias_identity_fields(alias)
            if alias.status == "rejected":
                reason = "alias_rifiutato"
            elif not _alias_valid_on(alias) and alias.status != "superseded" and (
                alias.method == "legacy_group" or alias.scope == "global"
            ):
                reason = "alias_fuori_validita"
            else:
                continue
            blockers.append(
                {
                    "names": names,
                    "name": name,
                    "reason": reason,
                    "alias_id": alias.id,
                    "product_id": alias.product_id,
                }
            )
    return blockers


def _protected_existing_match(match: InvoiceRowMatch | None) -> bool:
    """Decisioni umane/matcher che l'import legacy non deve scavalcare."""
    return bool(
        match
        and match.method not in {"legacy_group", "legacy_alias", "legacy_unknown"}
        and match.status in {"confirmed", "auto_high", "rejected"}
    )


def _evidence(match: InvoiceRowMatch | None) -> dict[str, Any]:
    if match is None:
        return {}
    try:
        parsed = json.loads(match.evidence_json or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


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
    existing: InvoiceRowMatch | None = None,
) -> InvoiceRowMatch:
    match = existing
    if match is None:
        match = db.scalar(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
        )
    if match is None:
        match = InvoiceRowMatch(invoice_row_id=row.id)
        db.add(match)
    elif _protected_existing_match(match):
        # Una decisione umana/matcher futura prevale sul backfill legacy.
        return match

    evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
    changed = (
        match.product_id != product_id
        or match.alias_id != alias_id
        or match.status != status
        or match.method != method
        or match.score != score
        or match.evidence_json != evidence_json
        or match.algorithm_version != ALGORITHM_VERSION
    )
    if not changed:
        return match
    is_new = match.id is None
    match.product_id = product_id
    match.alias_id = alias_id
    match.status = status
    match.method = method
    match.score = score
    match.algorithm_version = ALGORITHM_VERSION
    match.evidence_json = evidence_json
    match.decided_by = "migration"
    match.decided_at = datetime.now()
    if not is_new:
        match.version = int(match.version or 1) + 1
        match.updated_at = datetime.now()
    return match


def _rollback_filled_product_ids(db: Session) -> int:
    """Azzera solo i product_id riempiti dalla nuova identità (provenienza)."""
    rolled_back = 0
    matches = db.scalars(
        select(InvoiceRowMatch).where(InvoiceRowMatch.product_id.is_not(None))
    ).all()
    rows_by_id = {
        row.id: row
        for row in db.scalars(
            select(InvoiceRow).where(
                InvoiceRow.id.in_([match.invoice_row_id for match in matches] or [0])
            )
        ).all()
    }
    for match in matches:
        evidence = _evidence(match)
        filled_by_identity = bool(evidence.get("filled_product_id")) and (
            evidence.get("filled_by") == _FILLED_PROVENANCE
            or match.method in {"legacy_group", "legacy_alias"}
        )
        if not filled_by_identity:
            continue
        row = rows_by_id.get(match.invoice_row_id)
        if row is None or row.product_id != match.product_id:
            continue
        row.product_id = None
        evidence = {
            **evidence,
            "filled_product_id": False,
            "rolled_back_by": "product_identity_mode_not_on",
        }
        match.evidence_json = json.dumps(evidence, ensure_ascii=False, sort_keys=True)
        match.updated_at = datetime.now()
        match.version = int(match.version or 1) + 1
        rolled_back += 1
    return rolled_back


def _import_groups(
    db: Session,
    groups: list[list[str]],
    *,
    mode: str,
    unresolved: dict[str, list[Any]],
    products: list[Product],
    aliases: list[ProductAlias],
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
    # Per i gruppi legacy un alias fornitore confermato può identificare il
    # prodotto; rejected/suggested/superseded/non validi non risolvono mai.
    candidates_by_name = _product_candidates_by_name(
        products, aliases, allow_supplier_scope=True
    )
    aliases_by_name = _aliases_by_normalized(aliases)
    grouped_names = {name for group in groups for name in group}
    products_by_id = {product.id: product for product in products if product.id}

    for names in groups:
        blockers = _group_blockers(names, aliases_by_name)
        if blockers:
            stats["conflicts"] += len(blockers)
            unresolved["product_groups"].extend(blockers)
            continue
        candidate_ids = set().union(*(candidates_by_name.get(name, set()) for name in names))
        active_ids: set[int] = set()
        archived_ids: set[int] = set()
        for candidate_id in candidate_ids:
            candidate = products_by_id.get(candidate_id) or db.get(Product, candidate_id)
            active = resolve_active_product(db, candidate)
            if active is not None and active.status == "active":
                active_ids.add(active.id)
            elif active is not None and active.status == "archived":
                archived_ids.add(active.id)
        if archived_ids:
            # Omonimo archiviato: il gruppo legacy non viene ereditato
            # dall'attivo né riesumato creando un duplicato.
            stats["conflicts"] += 1
            unresolved["product_groups"].append(
                {"names": names, "reason": "omonimo_archiviato", "product_ids": sorted(archived_ids | active_ids)}
            )
            continue
        if len(active_ids) > 1:
            stats["conflicts"] += 1
            unresolved["product_groups"].append(
                {"names": names, "reason": "prodotti_esistenti_distinti", "product_ids": sorted(active_ids)}
            )
            continue

        if active_ids:
            product = products_by_id.get(next(iter(active_ids))) or db.get(Product, next(iter(active_ids)))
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
            products.append(product)
            products_by_id[product.id] = product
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
            # Un alias confermato di un altro prodotto è un conflitto reale;
            # rejected/suggested/superseded di altri prodotti non bloccano.
            other_confirmed = [
                alias
                for alias in existing
                if alias.product_id != product.id
                and _alias_resolves(alias, allow_supplier_scope=True)
            ]
            if other_confirmed:
                stats["conflicts"] += 1
                unresolved["product_groups"].append(
                    {
                        "names": names,
                        "name": name,
                        "reason": "alias_gia_collegato_altro_prodotto",
                        "product_ids": sorted({alias.product_id for alias in other_confirmed}),
                    }
                )
                continue

            owned = [
                alias
                for alias in same_product
                if alias.method == "legacy_group"
                and alias.scope == "global"
                and alias.supplier_id is None
            ]
            if owned:
                alias = owned[0]
                if alias.status == "rejected":
                    stats["conflicts"] += 1
                    unresolved["product_groups"].append(
                        {"names": names, "name": name, "reason": "alias_rifiutato"}
                    )
                    continue
                before = (alias.status, alias.confirmed, alias.score)
                alias.score = Decimal("1")
                alias.algorithm_version = ALGORITHM_VERSION
                evidence_json = json.dumps(
                    {"source": "settings.product_groups", "group": names},
                    ensure_ascii=False,
                    sort_keys=True,
                )
                if alias.evidence_json != evidence_json:
                    alias.evidence_json = evidence_json
                    alias.decided_by = "migration"
                    alias.decided_at = datetime.now()
                set_alias_status(alias, "confirmed")
                if before != (alias.status, alias.confirmed, alias.score):
                    stats["aliases_updated"] += 1
                group_aliases[name] = alias
                continue

            # Alias preesistenti non legacy_group non vengono mai appropriati.
            global_existing = [
                alias
                for alias in same_product
                if alias.scope == "global" and alias.supplier_id is None
            ]
            if global_existing:
                usable = [
                    alias for alias in global_existing if _alias_resolves(alias)
                ]
                if usable:
                    # Alias umano/globale già confermato: usalo senza mutarlo.
                    group_aliases[name] = usable[0]
                else:
                    stats["conflicts"] += 1
                    unresolved["product_groups"].append(
                        {
                            "names": names,
                            "name": name,
                            "reason": "alias_globale_esistente_non_confermato",
                        }
                    )
                continue
            if any(alias.status == "rejected" for alias in same_product):
                # Memoria negativa supplier-scoped: non creare un globale che
                # la contraddica silenziosamente.
                stats["conflicts"] += 1
                unresolved["product_groups"].append(
                    {"names": names, "name": name, "reason": "alias_rifiutato"}
                )
                continue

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
                    {
                        "source": "settings.product_groups",
                        "group": names,
                        "legacy_group_scope": "global_human_decision",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
                decided_by="migration",
                decided_at=datetime.now(),
            )
            ensure_alias_identity_fields(alias)
            db.add(alias)
            db.flush()
            aliases.append(alias)
            aliases_by_name[name].append(alias)
            candidates_by_name[name].add(product.id)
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
        existing_matches = {
            match.invoice_row_id: match
            for match in db.scalars(
                select(InvoiceRowMatch).where(
                    InvoiceRowMatch.invoice_row_id.in_(
                        [row.id for row, _policy in rows] or [0]
                    )
                )
            ).all()
        }
        for row, policy in rows:
            if policy is not None and policy.analysis_status != "product":
                continue
            alias = group_aliases[row.descrizione_normalizzata]
            existing_match = existing_matches.get(row.id)
            previously_filled = bool(
                existing_match
                and _evidence(existing_match).get("filled_product_id")
                and row.product_id == product.id
            )
            if _protected_existing_match(existing_match):
                if existing_match.status == "rejected" or existing_match.product_id != product.id:
                    stats["conflicts"] += 1
                    unresolved["product_groups"].append(
                        {
                            "names": names,
                            "name": row.descrizione_normalizzata,
                            "row_id": row.id,
                            "reason": "decisione_esistente_incompatibile",
                            "existing_status": existing_match.status,
                            "existing_product_id": existing_match.product_id,
                            "proposed_product_id": product.id,
                        }
                    )
                    continue
                # Decisione già verso questo prodotto: allinea solo la riga
                # vuota in modalità on, senza riscrivere il match/rollback.
                if row.product_id is None and mode == "on":
                    row.product_id = product.id
                    stats["rows_product_id_filled"] += 1
                if row.product_id == product.id:
                    stats["rows_matched"] += 1
                continue
            if row.product_id is None:
                filled = mode == "on"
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
                        "filled_by": _FILLED_PROVENANCE if filled else None,
                        "mode": mode,
                    },
                    existing=existing_match,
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
                    evidence={
                        "source": "settings.product_groups",
                        "filled_product_id": previously_filled,
                        "filled_by": _FILLED_PROVENANCE if previously_filled else None,
                        "mode": mode,
                    },
                    existing=existing_match,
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
                        "filled_product_id": False,
                    },
                    existing=existing_match,
                )

    # Rimozione dual-write: solo alias creati da questo import (legacy_group)
    # vengono superseded; alias umani/supplier preesistenti restano intatti.
    removed_aliases = [
        alias for alias in aliases
        if alias.method == "legacy_group"
        and alias.status == "confirmed"
        and alias.normalized not in grouped_names
    ]
    removed_matches = db.scalars(
        select(InvoiceRowMatch).where(
            InvoiceRowMatch.alias_id.in_([alias.id for alias in removed_aliases] or [0]),
            InvoiceRowMatch.method == "legacy_group",
        )
    ).all() if removed_aliases else []
    removed_rows = {
        row.id: row
        for row in db.scalars(
            select(InvoiceRow).where(
                InvoiceRow.id.in_([match.invoice_row_id for match in removed_matches] or [0])
            )
        ).all()
    } if removed_matches else {}
    matches_by_alias: dict[int, list[InvoiceRowMatch]] = defaultdict(list)
    for match in removed_matches:
        matches_by_alias[match.alias_id].append(match)
    for alias in removed_aliases:
        set_alias_status(alias, "superseded")
        for match in matches_by_alias.get(alias.id, []):
            row = removed_rows.get(match.invoice_row_id)
            evidence = _evidence(match)
            if row is not None and evidence.get("filled_product_id") and row.product_id == match.product_id:
                row.product_id = None
            match.product_id = None
            match.status = "unmatched"
            match.evidence_json = json.dumps(
                {
                    **evidence,
                    "filled_product_id": False,
                    "superseded_by": "settings.product_groups",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            match.updated_at = datetime.now()
            match.version = int(match.version or 1) + 1
    return stats


def _backfill_legacy_rows(
    db: Session, aliases: list[ProductAlias]
) -> dict[str, int]:
    stats = {"rows_legacy_unknown": 0, "rows_confirmed_alias": 0}
    aliases_by_name = _aliases_by_normalized(aliases)
    rows = db.execute(
        select(InvoiceRow, Invoice)
        .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .where(InvoiceRow.product_id.is_not(None))
        .order_by(InvoiceRow.id)
    ).all()
    existing_matches = {
        match.invoice_row_id: match
        for match in db.scalars(
            select(InvoiceRowMatch).where(
                InvoiceRowMatch.invoice_row_id.in_(
                    [row.id for row, _invoice in rows] or [0]
                )
            )
        ).all()
    }
    for row, invoice in rows:
        if row.id in existing_matches:
            continue
        exact_aliases = [
            alias
            for alias in aliases_by_name.get(row.descrizione_normalizzata, [])
            if alias.product_id == row.product_id
            and _alias_resolves(
                alias, supplier_id=invoice.supplier_id, on_date=invoice.data
            )
        ]
        if exact_aliases:
            # Preferisci alias dello stesso fornitore, poi codice coincidente.
            exact_aliases.sort(
                key=lambda alias: (
                    0 if alias.scope == "supplier" else 1,
                    0
                    if row.codice_articolo_normalizzato
                    and alias.supplier_code_normalized
                    == row.codice_articolo_normalizzato
                    else 1,
                    alias.id or 0,
                )
            )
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
                existing=None,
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
                existing=None,
            )
            stats["rows_legacy_unknown"] += 1
    return stats


def _resolve_from_map(product: Product | None, by_id: dict[int, Product] | None) -> Product | None:
    if product is None or by_id is None:
        return product
    seen: set[int] = set()
    current: Product | None = product
    while current is not None and current.status == "merged" and current.merged_into_id:
        if current.id in seen:
            return None
        seen.add(current.id)
        current = by_id.get(current.merged_into_id)
    return current


def _resolve_product_by_name(
    db: Session,
    candidates_by_name: dict[str, set[int]],
    *names: object,
    by_id: dict[int, Product] | None = None,
) -> tuple[Product | None, str | None]:
    candidate_ids: set[int] = set()
    for name in names:
        normalized = normalize_text(str(name or ""))
        if normalized:
            candidate_ids.update(candidates_by_name.get(normalized, set()))
    active: dict[int, Product] = {}
    archived: dict[int, Product] = {}
    for candidate_id in candidate_ids:
        raw = by_id.get(candidate_id) if by_id is not None else db.get(Product, candidate_id)
        product = _resolve_from_map(raw, by_id) if by_id is not None else resolve_active_product(db, raw)
        if product is not None and product.status == "active":
            active[product.id] = product
        elif product is not None and product.status == "archived":
            archived[product.id] = product
    if archived:
        # Dopo l'archiviazione un omonimo attivo non eredita config/
        # tracking legacy per solo nome.
        return None, "ambiguo_archiviato" if active else "archiviato"
    if len(active) == 1:
        return next(iter(active.values())), None
    if len(active) > 1:
        return None, "ambiguo"
    return None, "non_trovato"


def _resolve_stable_product_key(
    db: Session,
    source: str,
    *,
    by_id: dict[int, Product] | None = None,
    by_uuid: dict[str, Product] | None = None,
) -> Product | None:
    if not source.startswith("product:"):
        return None
    uuid = source.removeprefix("product:")
    product = by_uuid.get(uuid) if by_uuid is not None else db.scalar(select(Product).where(Product.uuid == uuid))
    active = _resolve_from_map(product, by_id) if by_id is not None else (
        resolve_active_product(db, product) if product else None
    )
    return active if active is not None and active.status == "active" else None


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() and result > 0 else None


def _json_version(value: Any) -> int | None:
    if isinstance(value, dict) and isinstance(value.get("version"), int) and not isinstance(value.get("version"), bool):
        return int(value["version"])
    return None


def _import_configs(
    db: Session,
    raw: Any,
    candidates_by_name: dict[str, set[int]],
    unresolved: dict[str, list[Any]],
    errors: list[str],
    *,
    products_by_id: dict[int, Product] | None = None,
) -> dict[str, Any]:
    stats: dict[str, Any] = {"total": 0, "resolved": 0, "unresolved": 0}
    if products_by_id is None:
        products_by_id = {product.id: product for product in db.scalars(select(Product)).all()}
    products_by_uuid = {product.uuid: product for product in products_by_id.values() if product.uuid}
    existing_configs = {config.product_id: config for config in db.scalars(select(ProductConfig)).all()}
    if not isinstance(raw, dict):
        errors.append("product_configs_formato_non_valido")
        return {**stats, "skipped": True}
    stats["total"] = len(raw)
    present_sources = {str(source_name) for source_name in raw}

    # Prima risolvi tutto: più sorgenti sullo stesso prodotto sono un
    # conflitto esplicito, mai una sovrascrittura silenziosa.
    resolutions: dict[str, tuple[Product | None, str | None, Any]] = {}
    claims: dict[int, list[str]] = defaultdict(list)
    for source_name, value in raw.items():
        source = str(source_name)
        if not isinstance(value, dict):
            resolutions[source] = (None, "valore_non_valido", value)
            continue
        # Chiave stabile product:<uuid> (PR 4) oppure source_name legacy:
        # configured_name resta un'etichetta, non identità.
        product = _resolve_stable_product_key(db, source, by_id=products_by_id, by_uuid=products_by_uuid)
        reason = None if product is not None else "non_trovato"
        if product is None and not source.startswith("product:"):
            product, reason = _resolve_product_by_name(db, candidates_by_name, source, by_id=products_by_id)
        resolutions[source] = (product, reason, value)
        if product is not None:
            claims[product.id].append(source)

    stable_claims = {
        product.id: source
        for source, (product, _reason, _value) in resolutions.items()
        if product is not None and source.startswith("product:")
    }
    for source, (product, reason, value) in resolutions.items():
        if product is None:
            stats["unresolved"] += 1
            unresolved["product_configs"].append({"source_name": source, "reason": reason})
            continue
        if product.id in stable_claims and source != stable_claims[product.id]:
            # Stessa configurazione dichiarata anche col nome legacy/corrente:
            # vince la chiave stabile, senza conflitto né doppia scrittura.
            continue
        if len(claims[product.id]) > 1 and product.id not in stable_claims:
            stats["unresolved"] += 1
            unresolved["product_configs"].append(
                {"source_name": source, "reason": "prodotto_gia_configurato_da_altra_sorgente"}
            )
            continue
        config = existing_configs.get(product.id)
        json_version = _json_version(value)
        if config is not None and json_version is not None and json_version < int(config.version or 0):
            # JSON stale: non riesuma campi azzerati da un salvataggio newer.
            stats["stale_skipped"] = stats.get("stale_skipped", 0) + 1
            stats["unresolved"] += 1
            unresolved["product_configs"].append({"source_name": source, "reason": "versione_json_obsoleta"})
            continue
        is_new = config is None
        if is_new:
            config = ProductConfig(product_id=product.id)
            db.add(config)
            existing_configs[product.id] = config
        new_values = {
            "display_name": str(value.get("configured_name") or "").strip() or None,
            "manufacturer": str(value.get("manufacturer") or "").strip() or None,
            "category": str(value.get("category") or "").strip() or None,
            "subcategory": str(value.get("subcategory") or "").strip() or None,
            "pieces_per_pack": _decimal_or_none(value.get("pieces_per_pack")),
            "normalization_unit": str(value.get("normalization_unit") or "").strip() or None,
            "source_name_legacy": str(value.get("source_name") or source) if source.startswith("product:") else source,
        }
        changed = is_new or any(
            getattr(config, field) != new_value
            for field, new_value in new_values.items()
        )
        if changed:
            for field, new_value in new_values.items():
                setattr(config, field, new_value)
            config.updated_at = datetime.now()
            config.version = (
                json_version if json_version is not None and json_version > int(config.version or 0)
                else 1 if is_new else int(config.version or 1) + 1
            )
        elif json_version is not None and json_version > int(config.version or 0):
            config.version = json_version
        stats["resolved"] += 1
    for config in list(existing_configs.values()):
        product = products_by_id.get(config.product_id)
        stable_key = f"product:{product.uuid}" if product and product.uuid else None
        if stable_key and stable_key in present_sources:
            continue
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
    *,
    products_by_id: dict[int, Product] | None = None,
) -> dict[str, Any]:
    stats: dict[str, Any] = {"total": 0, "resolved": 0, "unresolved": 0}
    if products_by_id is None:
        products_by_id = {product.id: product for product in db.scalars(select(Product)).all()}
    products_by_uuid = {product.uuid: product for product in products_by_id.values() if product.uuid}
    existing_tracking = {item.product_id: item for item in db.scalars(select(ProductTracking)).all()}
    if not isinstance(raw, dict):
        errors.append("product_tracking_formato_non_valido")
        return {**stats, "skipped": True}
    stats["total"] = len(raw)
    present_sources = {str(source_name) for source_name in raw}

    resolutions: dict[str, tuple[Product | None, str | None, bool]] = {}
    claims: dict[int, list[str]] = defaultdict(list)
    for source_name, value in raw.items():
        source = str(source_name)
        enabled = bool(value.get("enabled")) if isinstance(value, dict) else bool(value)
        legacy_source = str(value.get("source_name") or source) if isinstance(value, dict) and source.startswith("product:") else source
        product = _resolve_stable_product_key(db, source, by_id=products_by_id, by_uuid=products_by_uuid)
        reason = None if product is not None else "non_trovato"
        if product is None and not source.startswith("product:"):
            product, reason = _resolve_product_by_name(db, candidates_by_name, source, by_id=products_by_id)
        resolutions[source] = (product, reason, (enabled, legacy_source, _json_version(value)))
        if product is not None:
            claims[product.id].append(source)

    stable_claims = {
        product.id: source
        for source, (product, _reason, _enabled) in resolutions.items()
        if product is not None and source.startswith("product:")
    }
    for source, (product, reason, enabled_and_source) in resolutions.items():
        enabled, legacy_source, json_version = enabled_and_source
        if product is None:
            stats["unresolved"] += 1
            unresolved["product_tracking"].append({"source_name": source, "reason": reason})
            continue
        if product.id in stable_claims and source != stable_claims[product.id]:
            continue
        if len(claims[product.id]) > 1 and product.id not in stable_claims:
            stats["unresolved"] += 1
            unresolved["product_tracking"].append(
                {"source_name": source, "reason": "prodotto_gia_monitorato_da_altra_sorgente"}
            )
            continue
        tracking = existing_tracking.get(product.id)
        if tracking is not None and json_version is not None and json_version < int(tracking.version or 0):
            stats["stale_skipped"] = stats.get("stale_skipped", 0) + 1
            stats["unresolved"] += 1
            unresolved["product_tracking"].append({"source_name": source, "reason": "versione_json_obsoleta"})
            continue
        is_new = tracking is None
        if is_new:
            tracking = ProductTracking(product_id=product.id)
            db.add(tracking)
            existing_tracking[product.id] = tracking
        changed = (
            is_new
            or tracking.enabled != enabled
            or tracking.source_name_legacy != legacy_source
        )
        if changed:
            tracking.enabled = enabled
            tracking.source_name_legacy = legacy_source
            tracking.updated_at = datetime.now()
            tracking.version = (
                json_version if json_version is not None and json_version > int(tracking.version or 0)
                else 1 if is_new else int(tracking.version or 1) + 1
            )
        elif json_version is not None and json_version > int(tracking.version or 0):
            tracking.version = json_version
        stats["resolved"] += 1
    for tracking in list(existing_tracking.values()):
        product = products_by_id.get(tracking.product_id)
        stable_key = f"product:{product.uuid}" if product and product.uuid else None
        if stable_key and stable_key in present_sources:
            continue
        if tracking.source_name_legacy and tracking.source_name_legacy not in present_sources:
            db.delete(tracking)
    db.flush()
    return stats


def import_legacy_product_identity(db: Session, *, commit: bool = True) -> dict[str, Any]:
    """Importa gruppi/config/monitoraggio legacy in modo idempotente.

    L'intero import è serializzato col lock identità condiviso: se un
    rebuild matcher è in corso, aspetta e poi applica gruppi/config/
    monitoraggio sullo stato finale, invece di essere sovrascritto dai bulk
    update dello snapshot matcher. Nel cambio modalità l'acquisizione è
    annidata e non scarta modalità/sync non ancora committate.

    Il JSON originale non viene riscritto. Il report locale conserva nomi non
    risolti per diagnosi sul PC; la diagnostica Fase 0 ne espone solo conteggi.
    Sezioni JSON malformate vengono saltate senza applicare rimozioni.
    """
    with identity_write_lock(db, expire=True):
        return _import_legacy_product_identity_locked(db, commit=commit)


def _import_legacy_product_identity_locked(
    db: Session, *, commit: bool = True
) -> dict[str, Any]:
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

    rolled_back = _rollback_filled_product_ids(db) if mode != "on" else 0

    products = db.scalars(select(Product)).all()
    aliases = db.scalars(select(ProductAlias)).all()
    for product in products:
        ensure_product_identity_fields(product)
        _infer_product_attributes(product)
    for alias in aliases:
        ensure_alias_identity_fields(alias)
    db.flush()

    raw_groups, groups_valid = _load_setting(db, "product_groups", [], errors)
    if groups_valid:
        groups, groups_valid = _canonical_groups(raw_groups, errors)
    else:
        groups = []
    if groups_valid:
        group_stats: dict[str, Any] = _import_groups(
            db,
            groups,
            mode=mode,
            unresolved=unresolved,
            products=products,
            aliases=aliases,
        )
    else:
        group_stats = {
            "groups": 0,
            "products_created": 0,
            "products_reused": 0,
            "aliases_created": 0,
            "aliases_updated": 0,
            "rows_matched": 0,
            "rows_product_id_filled": 0,
            "conflicts": 0,
            "skipped": True,
        }
    backfill_stats = _backfill_legacy_rows(db, aliases)
    # Configurazioni/monitoraggio non hanno contesto fornitore: risolvono
    # solo nome canonico o alias globale confermato e valido.
    candidates_by_name = _product_candidates_by_name(products, aliases)

    raw_configs, configs_valid = _load_setting(db, "product_configs", {}, errors)
    if configs_valid:
        config_stats = _import_configs(
            db, raw_configs, candidates_by_name, unresolved, errors,
            products_by_id={product.id: product for product in products if product.id},
        )
    else:
        config_stats = {"total": 0, "resolved": 0, "unresolved": 0, "skipped": True}

    raw_tracking, tracking_valid = _load_setting(db, "product_tracking", {}, errors)
    if tracking_valid:
        tracking_stats = _import_tracking(
            db, raw_tracking, candidates_by_name, unresolved, errors,
            products_by_id={product.id: product for product in products if product.id},
        )
    else:
        tracking_stats = {"total": 0, "resolved": 0, "unresolved": 0, "skipped": True}

    report: dict[str, Any] = {
        "mode": mode,
        "rolled_back_product_ids": rolled_back,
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
