"""Uso dell'identità prodotto nelle viste quotidiane (Fase 1, PR 4).

Semantica del feature flag, uguale in ricerca/catalogo/report/ordini:

- ``off``: comportamento legacy. Le risposte possono dichiarare solo
  ``identity.mode="off"``; nessun filtro, raggruppamento, ordinamento o
  numero economico dipende dalle nuove tabelle identità.
- ``shadow``: le risposte dichiarano stato/affidabilità prevista ed eventuali
  righe che *verrebbero* escluse in ``on``, ma risultati, raggruppamenti e
  numeri economici restano quelli legacy.
- ``on``: ricerca e catalogo possono usare alias/codici; i confronti
  economici usano solo abbinamenti ``confirmed``/``auto_high`` verso un
  prodotto attivo (o risolto dal successore di un prodotto fuso). Suggeriti,
  ignoti, conflitti e rifiuti sono esclusi dal riepilogo principale e sempre
  dichiarati con righe e spesa. Le varianti restano prodotti distinti.

Il modulo è volutamente di sola lettura, salvo le funzioni esplicite di
configurazione/monitoraggio stabile chiamate dagli endpoint esistenti sotto
il lock identità condiviso.
"""
from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from .db_migrations import normalize_supplier_code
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
from .product_identity import get_product_identity_mode, resolve_active_product

RELIABLE_MATCH_STATUSES = {"confirmed", "auto_high"}
SUGGESTED_MATCH_STATUSES = {"suggested"}
CENTRAL_IDENTITY_CONTRACT_VERSION = "product-identity-v1"

_MODE_SEMANTICS = {
    "off": {
        "mode": "off",
        "economic_effect": "legacy",
        "description": "Identità prodotto disattivata: ricerca, report, catalogo e ordini usano il comportamento legacy.",
    },
    "shadow": {
        "mode": "shadow",
        "economic_effect": "declared_only",
        "description": "Anteprima identità: stato e affidabilità sono dichiarati, ma risultati e numeri economici restano legacy.",
    },
    "on": {
        "mode": "on",
        "economic_effect": "identity_first",
        "description": "Identità attiva: i confronti economici usano solo abbinamenti confermati o automatici ad alta affidabilità; gli altri sono esclusi e dichiarati.",
    },
}


def identity_mode_semantics(mode: str) -> dict[str, str]:
    return dict(_MODE_SEMANTICS.get(mode, _MODE_SEMANTICS["off"]))


def _money(value: Any) -> float:
    try:
        return round(float(Decimal(str(value or 0))), 2)
    except (InvalidOperation, TypeError, ValueError):
        return 0.0


def _score(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value), 4)
    except (TypeError, ValueError):
        return None


def _evidence(match: InvoiceRowMatch | None) -> dict[str, Any]:
    if match is None or not match.evidence_json:
        return {}
    try:
        parsed = json.loads(match.evidence_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def match_band(match: InvoiceRowMatch | None) -> str:
    """Banda effettiva: in shadow ``auto_high`` vive nelle evidenze."""
    if match is None:
        return "unmatched"
    status = str(match.status or "unmatched")
    if status == "suggested":
        band = str(_evidence(match).get("band") or "")
        if band:
            return band
    return status


def match_reliability(match: InvoiceRowMatch | None) -> str:
    band = match_band(match)
    if band == "confirmed":
        return "confirmed"
    if band == "auto_high":
        return "auto_high"
    if band.startswith("suggested") or band == "variant_candidate":
        return "suggested"
    if band in {"conflict", "rejected"}:
        return band
    if band == "legacy_unknown":
        return "legacy_unknown"
    return "unknown"


def is_reliable_match(match: InvoiceRowMatch | None) -> bool:
    return match is not None and str(match.status or "") in RELIABLE_MATCH_STATUSES


def is_proposed_reliable_match(match: InvoiceRowMatch | None) -> bool:
    """Affidabile già applicato oppure ``auto_high`` ancora in shadow."""
    return match_reliability(match) in RELIABLE_MATCH_STATUSES


def exclusion_reason(match: InvoiceRowMatch | None) -> str:
    reliability = match_reliability(match)
    if reliability == "suggested":
        return "identity_suggested"
    if reliability == "conflict":
        return "identity_conflict"
    if reliability == "rejected":
        return "identity_rejected"
    if reliability == "legacy_unknown":
        return "identity_legacy_unknown"
    if reliability == "archived":
        return "identity_archived"
    return "identity_unknown"


def _product_payload(product: Product | None) -> dict[str, Any] | None:
    if product is None:
        return None
    return {
        "product_id": product.id,
        "product_uuid": product.uuid,
        "canonical_name": product.nome_canonico,
        "product_status": product.status,
        "identity_state": product.identity_state,
        "source": product.source,
        "brand": product.marca,
        "flavor": product.gusto,
        "content_quantity": float(product.contenuto_quantita) if product.contenuto_quantita is not None else None,
        "content_unit": product.contenuto_unita,
        "pack_count": product.pezzi_confezione,
        "sale_unit": product.unita_vendita,
    }


def row_identity_payload(
    *,
    mode: str,
    row: InvoiceRow,
    match: InvoiceRowMatch | None,
    product: Product | None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    """Payload identità di una riga, senza riscrivere la descrizione sorgente."""
    if mode == "off":
        return {"mode": "off", "state": "legacy", "reliable": None, "applied": False}
    reliability = match_reliability(match)
    product_usable = product is None or product.status == "active"
    reliable = is_reliable_match(match) and product_usable
    proposed = is_proposed_reliable_match(match) and product_usable
    if not product_usable and reliability in RELIABLE_MATCH_STATUSES:
        reliability = "archived" if product is not None and product.status == "archived" else "unknown"
    return {
        "mode": mode,
        "state": reliability,
        "band": match_band(match),
        "match_status": match.status if match else "unmatched",
        "match_method": match.method if match else None,
        "match_score": _score(match.score) if match else None,
        "reliable": reliable if mode == "on" else proposed,
        "applied": reliable and mode == "on",
        "would_include_in_on": proposed,
        "exclusion_reason": None if proposed else ("identity_archived" if reliability == "archived" else exclusion_reason(match)),
        "supplier_id": supplier.id if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
        **(_product_payload(product) or {
            "product_id": match.product_id if match else row.product_id,
            "product_uuid": None,
            "canonical_name": None,
            "product_status": None,
            "identity_state": None,
        }),
    }


def load_row_identities(
    db: Session, row_ids: Iterable[int]
) -> dict[int, tuple[InvoiceRowMatch | None, Product | None]]:
    ids = [int(row_id) for row_id in row_ids if row_id is not None]
    if not ids:
        return {}
    matches = {
        match.invoice_row_id: match
        for match in db.scalars(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id.in_(ids))
        ).all()
    }
    product_ids = {
        int(match.product_id) for match in matches.values() if match.product_id
    }
    products = {
        product.id: product
        for product in db.scalars(select(Product).where(Product.id.in_(product_ids or {0}))).all()
    }
    resolved: dict[int, Product | None] = {}
    out: dict[int, tuple[InvoiceRowMatch | None, Product | None]] = {}
    for row_id in ids:
        match = matches.get(row_id)
        product = products.get(match.product_id) if match and match.product_id else None
        if product is not None and product.id not in resolved:
            resolved[product.id] = resolve_active_product(db, product)
        out[row_id] = (match, resolved.get(product.id) if product else None)
    return out


def reliability_summary(entries: Iterable[dict[str, Any]], *, mode: str) -> dict[str, Any]:
    """Riepilogo righe/spesa incluse ed escluse.

    Ogni entry deve avere ``spend_eur`` e ``identity`` (payload di
    :func:`row_identity_payload`) oppure ``match``. In ``shadow`` gli esclusi
    sono dichiarati come *previsti* e ``applied`` resta falso.
    """
    buckets: dict[str, dict[str, Any]] = {}
    included_rows = 0
    included_spend = Decimal("0")
    total_rows = 0
    total_spend = Decimal("0")
    confirmed_rows = auto_rows = 0
    confirmed_spend = auto_spend = Decimal("0")

    def bucket(reason: str) -> dict[str, Any]:
        return buckets.setdefault(reason, {"reason": reason, "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})

    for entry in entries:
        spend = Decimal(str(entry.get("spend_eur") or 0))
        total_rows += 1
        total_spend += abs(spend)
        identity = entry.get("identity") if isinstance(entry.get("identity"), dict) else {}
        match = entry.get("match")
        if match is not None:
            reliability = match_reliability(match)
            proposed = is_proposed_reliable_match(match)
            reason = exclusion_reason(match)
        else:
            reliability = str(identity.get("state") or "unknown")
            proposed = bool(identity.get("would_include_in_on", identity.get("reliable")))
            reason = str(identity.get("exclusion_reason") or "identity_unknown")
        if mode == "off":
            # Legacy: tutto ciò che il vecchio flusso includeva resta incluso.
            included_rows += 1
            included_spend += abs(spend)
            continue
        if proposed:
            included_rows += 1
            included_spend += abs(spend)
            if reliability == "confirmed":
                confirmed_rows += 1
                confirmed_spend += abs(spend)
            elif reliability == "auto_high":
                auto_rows += 1
                auto_spend += abs(spend)
        else:
            item = bucket(reason)
            item["rows"] += 1
            item["spend_eur"] += spend
            item["absolute_spend_eur"] += abs(spend)

    excluded = [
        {
            "reason": item["reason"],
            "rows": item["rows"],
            "spend_eur": _money(item["spend_eur"]),
            "absolute_spend_eur": _money(item["absolute_spend_eur"]),
        }
        for item in sorted(buckets.values(), key=lambda x: (-x["rows"], x["reason"]))
    ]
    excluded_rows = sum(item["rows"] for item in excluded)
    excluded_spend = sum((Decimal(str(item["absolute_spend_eur"])) for item in excluded), Decimal("0"))

    def pct(part: int | Decimal, total: int | Decimal) -> float:
        return round(float(part) * 100 / float(total), 2) if total else 0.0

    return {
        **identity_mode_semantics(mode),
        "applied": mode == "on",
        "total_rows": total_rows,
        "total_absolute_spend_eur": _money(total_spend),
        "included_rows": included_rows,
        "included_absolute_spend_eur": _money(included_spend),
        "confirmed_rows": confirmed_rows,
        "confirmed_absolute_spend_eur": _money(confirmed_spend),
        "auto_high_rows": auto_rows,
        "auto_high_absolute_spend_eur": _money(auto_spend),
        "reliable_percent_rows": pct(included_rows, total_rows) if mode != "off" else None,
        "reliable_percent_spend": pct(included_spend, total_spend) if mode != "off" else None,
        "confirmed_percent_rows": pct(confirmed_rows, total_rows) if mode != "off" else None,
        "auto_high_percent_rows": pct(auto_rows, total_rows) if mode != "off" else None,
        "excluded_rows": excluded_rows if mode != "off" else 0,
        "excluded_absolute_spend_eur": _money(excluded_spend) if mode != "off" else 0.0,
        "excluded": excluded if mode != "off" else [],
        "excluded_are_preview": mode == "shadow",
    }


def _alias_valid(alias: ProductAlias, on_date: date | None = None) -> bool:
    day = on_date or date.today()
    return (alias.valid_from is None or alias.valid_from <= day) and (
        alias.valid_to is None or alias.valid_to >= day
    )


def _alias_payload(alias: ProductAlias, supplier_names: dict[int, str]) -> dict[str, Any]:
    return {
        "alias_id": alias.id,
        "alias_uuid": alias.uuid,
        "description": alias.descrizione,
        "normalized": alias.normalized,
        "scope": alias.scope,
        "supplier_id": alias.supplier_id,
        "supplier_name": supplier_names.get(alias.supplier_id) if alias.supplier_id else None,
        "supplier_code": alias.supplier_code,
        "supplier_code_normalized": alias.supplier_code_normalized,
        "status": alias.status,
        "method": alias.method,
        "score": _score(alias.score),
        "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
        "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
    }


def product_identity_payloads(
    db: Session,
    product_ids: Iterable[int],
    *,
    mode: str | None = None,
    include_aliases: bool = False,
) -> dict[int, dict[str, Any]]:
    """Aggregati identità per prodotto, in poche query (niente N+1)."""
    mode = mode or get_product_identity_mode(db)
    ids = sorted({int(pid) for pid in product_ids if pid is not None})
    if not ids:
        return {}
    if mode == "off":
        return {pid: {"mode": "off", "state": "legacy", "applied": False} for pid in ids}

    products = {
        product.id: product
        for product in db.scalars(select(Product).where(Product.id.in_(ids))).all()
    }
    # I prodotti fusi puntano al successore: gli aggregati economici sono
    # quelli del prodotto attivo, ma l'id richiesto resta la chiave.
    active_by_requested: dict[int, Product | None] = {}
    for pid in ids:
        product = products.get(pid)
        active_by_requested[pid] = resolve_active_product(db, product) if product else None
    active_ids = sorted({p.id for p in active_by_requested.values() if p is not None})
    if not active_ids:
        return {
            pid: {"mode": mode, "state": "unknown", "applied": mode == "on", "product_id": pid}
            for pid in ids
        }

    aliases = db.scalars(
        select(ProductAlias).where(ProductAlias.product_id.in_(active_ids)).order_by(ProductAlias.id)
    ).all()
    supplier_ids = {alias.supplier_id for alias in aliases if alias.supplier_id}
    supplier_names = {
        supplier.id: supplier.ragione_sociale
        for supplier in db.scalars(select(Supplier).where(Supplier.id.in_(supplier_ids or {0}))).all()
    }
    aliases_by_product: dict[int, list[ProductAlias]] = defaultdict(list)
    for alias in aliases:
        aliases_by_product[alias.product_id].append(alias)

    # Includi predecessori fusi e righe legacy con product_id ma senza match:
    # le prime risolvono al successore, le seconde sono ignote, non affidabili.
    predecessor_to_active: dict[int, int] = {}
    for merged in db.scalars(select(Product).where(Product.status == "merged")).all():
        active = resolve_active_product(db, merged)
        if active is not None and active.id in active_ids:
            predecessor_to_active[merged.id] = active.id
    related_ids = sorted(set(active_ids) | set(predecessor_to_active))
    match_rows = db.execute(
        select(InvoiceRow, InvoiceRowMatch)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .where(or_(InvoiceRow.product_id.in_(related_ids), InvoiceRowMatch.product_id.in_(related_ids)))
    ).all()
    entries_by_product: dict[int, list[dict[str, Any]]] = defaultdict(list)
    seen_rows: set[int] = set()
    for row, match in match_rows:
        if row.id in seen_rows:
            continue
        seen_rows.add(row.id)
        raw_product_id = match.product_id if match and match.product_id else row.product_id
        active_id = predecessor_to_active.get(raw_product_id, raw_product_id)
        if active_id in active_ids:
            entries_by_product[active_id].append({"spend_eur": row.totale_riga, "match": match})

    relationships = db.scalars(
        select(ProductRelationship).where(
            or_(
                ProductRelationship.source_product_id.in_(active_ids),
                ProductRelationship.target_product_id.in_(active_ids),
            ),
            ProductRelationship.status == "confirmed",
        )
    ).all()
    relation_counts: dict[int, Counter] = defaultdict(Counter)
    for relation in relationships:
        for pid in {relation.source_product_id, relation.target_product_id} & set(active_ids):
            relation_counts[pid][relation.relation_type] += 1

    review_counts: Counter = Counter()
    review_spend: dict[int, Decimal] = defaultdict(Decimal)
    for item in db.scalars(
        select(ProductReviewItem).where(
            or_(
                ProductReviewItem.candidate_product_id.in_(active_ids),
                ProductReviewItem.related_product_id.in_(active_ids),
            ),
            ProductReviewItem.status.in_(("open", "snoozed")),
        )
    ).all():
        for pid in {item.candidate_product_id, item.related_product_id} & set(active_ids):
            review_counts[pid] += 1
            review_spend[pid] += Decimal(str(item.impact_spend_eur or 0))

    configs = {
        config.product_id: config
        for config in db.scalars(select(ProductConfig).where(ProductConfig.product_id.in_(active_ids))).all()
    }
    tracking = {
        item.product_id: item
        for item in db.scalars(select(ProductTracking).where(ProductTracking.product_id.in_(active_ids))).all()
    }

    out: dict[int, dict[str, Any]] = {}
    for requested_id in ids:
        product = active_by_requested.get(requested_id)
        if product is None:
            out[requested_id] = {
                "mode": mode,
                "state": "unknown",
                "applied": mode == "on",
                "product_id": requested_id,
                "product_uuid": None,
            }
            continue
        product_aliases = aliases_by_product.get(product.id, [])
        alias_counts = Counter(alias.status for alias in product_aliases)
        alias_scope_counts = Counter(alias.scope for alias in product_aliases)
        codes = [
            {
                "supplier_id": alias.supplier_id,
                "supplier_name": supplier_names.get(alias.supplier_id) if alias.supplier_id else None,
                "code": alias.supplier_code,
                "code_normalized": alias.supplier_code_normalized,
                "status": alias.status,
            }
            for alias in product_aliases
            if alias.supplier_code_normalized
        ]
        config = configs.get(product.id)
        tracked = tracking.get(product.id)
        payload = {
            **identity_mode_semantics(mode),
            "applied": mode == "on",
            "state": product.identity_state,
            **(_product_payload(product) or {}),
            "requested_product_id": requested_id,
            "resolved_from_merged": requested_id != product.id,
            "alias_count": len(product_aliases),
            "confirmed_alias_count": int(alias_counts.get("confirmed", 0)),
            "suggested_alias_count": int(alias_counts.get("suggested", 0)),
            "rejected_alias_count": int(alias_counts.get("rejected", 0)),
            "alias_by_status": dict(alias_counts),
            "alias_by_scope": dict(alias_scope_counts),
            "supplier_codes": codes,
            "relationships": dict(relation_counts.get(product.id, {})),
            "variant_count": int(relation_counts.get(product.id, {}).get("variant_of", 0)),
            "not_same_count": int(relation_counts.get(product.id, {}).get("not_same", 0)),
            "open_review_cases": int(review_counts.get(product.id, 0)),
            "open_review_spend_eur": _money(review_spend.get(product.id, Decimal("0"))),
            "reliability": reliability_summary(entries_by_product.get(product.id, []), mode=mode),
            "config": config_payload(config, product) if config else None,
            "tracking": tracking_payload(tracked, product) if tracked else None,
        }
        if include_aliases:
            payload["aliases"] = [_alias_payload(alias, supplier_names) for alias in product_aliases]
        out[requested_id] = payload
    return out


def not_same_pairs(db: Session, product_ids: Iterable[int]) -> set[tuple[int, int]]:
    ids = sorted({int(pid) for pid in product_ids if pid is not None})
    if len(ids) < 2:
        return set()
    pairs: set[tuple[int, int]] = set()
    for relation in db.scalars(
        select(ProductRelationship).where(
            ProductRelationship.relation_type == "not_same",
            ProductRelationship.status == "confirmed",
            ProductRelationship.source_product_id.in_(ids),
            ProductRelationship.target_product_id.in_(ids),
        )
    ).all():
        pairs.add(tuple(sorted((relation.source_product_id, relation.target_product_id))))
    # Un alias rifiutato verso un prodotto è memoria negativa per quel nome,
    # non una relazione tra due canonici: non viene trasformato in not_same.
    return pairs


def _query_tokens(query: str) -> list[str]:
    return [token for token in normalize_text(query).split() if token]


def identity_search_candidates(
    db: Session,
    query: str,
    *,
    supplier_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Candidati da nome canonico, alias e codice fornitore.

    Il codice è sempre ambito fornitore: senza ``supplier_id`` lo stesso
    codice di fornitori diversi produce candidati distinti, mai un unico
    prodotto fuso. Gli alias rifiutati/superseded non fanno trovare nulla.
    """
    mode = get_product_identity_mode(db)
    if mode == "off" or not str(query or "").strip():
        return []
    normalized_query = normalize_text(query)
    code_query = normalize_supplier_code(query)
    tokens = _query_tokens(query)
    candidates: dict[tuple[int, int | None, str], dict[str, Any]] = {}

    def add(product: Product, *, rank: int, reason: str, alias: ProductAlias | None = None, supplier: int | None = None):
        active = resolve_active_product(db, product)
        if active is None or active.status != "active":
            return
        # In shadow i provvisori legacy/coda restano nascosti come in PR 3.
        if mode != "on" and active.source in {"legacy_group", "review_queue"}:
            return
        key = (active.id, supplier, reason)
        current = candidates.get(key)
        item = {
            "product": active,
            "product_id": active.id,
            "product_uuid": active.uuid,
            "canonical_name": active.nome_canonico,
            "rank": rank,
            "reason": reason,
            "alias": alias,
            "supplier_id": supplier,
            "supplier_code": alias.supplier_code if alias else None,
            "alias_status": alias.status if alias else None,
        }
        if current is None or rank < current["rank"]:
            candidates[key] = item

    # Pre-filtro SQL sul primo token/codice: niente scansione Python di tutto
    # il catalogo a ogni ricerca/report.
    first_token = tokens[0] if tokens else normalized_query
    product_stmt = select(Product).where(Product.status.in_(("active", "merged")))
    if first_token:
        pattern = f"%{first_token}%"
        product_stmt = product_stmt.where(or_(
            Product.nome_normalizzato.ilike(pattern),
            Product.nome_canonico.ilike(pattern),
            Product.marca.ilike(pattern),
        ))
    products = db.scalars(product_stmt).all()
    for product in products:
        names = {
            normalize_text(product.nome_canonico or ""),
            product.nome_normalizzato or "",
            normalize_text(product.marca or ""),
        }
        if normalized_query and normalized_query in names:
            add(product, rank=0, reason="canonical_name_exact")
        elif tokens and any(all(token in name.split() for token in tokens) for name in names if name):
            add(product, rank=3, reason="canonical_name_tokens")
        elif normalized_query and any(normalized_query in name for name in names if name):
            add(product, rank=5, reason="canonical_name_partial")

    alias_stmt = select(ProductAlias).where(
        ProductAlias.status.in_(("confirmed", "suggested")),
    )
    alias_clauses = []
    if first_token:
        alias_clauses.append(ProductAlias.normalized.ilike(f"%{first_token}%"))
    if code_query:
        alias_clauses.append(ProductAlias.supplier_code_normalized == code_query)
    if alias_clauses:
        alias_stmt = alias_stmt.where(or_(*alias_clauses))
    aliases = db.scalars(alias_stmt).all()
    product_by_id = {product.id: product for product in products}
    missing_product_ids = {alias.product_id for alias in aliases} - set(product_by_id)
    if missing_product_ids:
        for product in db.scalars(
            select(Product).where(Product.id.in_(missing_product_ids), Product.status.in_(("active", "merged")))
        ).all():
            product_by_id[product.id] = product
    for alias in aliases:
        if not _alias_valid(alias):
            continue
        product = product_by_id.get(alias.product_id)
        if product is None:
            continue
        confirmed = alias.status == "confirmed"
        if code_query and alias.supplier_code_normalized == code_query:
            if supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=0 if confirmed else 2,
                reason="supplier_code_exact" if confirmed else "supplier_code_suggested",
                alias=alias,
                supplier=alias.supplier_id,
            )
            continue
        if normalized_query and alias.normalized == normalized_query:
            if alias.scope == "supplier" and supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=1 if confirmed else 4,
                reason="alias_exact" if confirmed else "alias_suggested",
                alias=alias,
                supplier=alias.supplier_id if alias.scope == "supplier" else None,
            )
        elif tokens and alias.normalized and all(token in alias.normalized.split() for token in tokens):
            if alias.scope == "supplier" and supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=4 if confirmed else 6,
                reason="alias_tokens" if confirmed else "alias_tokens_suggested",
                alias=alias,
                supplier=alias.supplier_id if alias.scope == "supplier" else None,
            )

    ordered = sorted(
        candidates.values(),
        key=lambda item: (item["rank"], normalize_text(item["canonical_name"]), item["supplier_id"] or 0),
    )
    return ordered[: max(1, limit)]


def resolve_identity_products_for_query(
    db: Session, query: str, *, supplier_id: int | None = None
) -> list[dict[str, Any]]:
    """Prodotti risolti in modo forte per il report identity-first.

    Solo nome/alias/codice esatti confermati (o nome canonico esatto) possono
    restringere il report in ``on``. Un suggerimento testuale non basta.
    """
    strong_reasons = {"canonical_name_exact", "alias_exact", "supplier_code_exact"}
    return [
        candidate
        for candidate in identity_search_candidates(db, query, supplier_id=supplier_id, limit=100)
        if candidate["reason"] in strong_reasons
    ]


def config_payload(config: ProductConfig, product: Product | None) -> dict[str, Any]:
    return {
        "product_id": config.product_id,
        "product_uuid": product.uuid if product else None,
        "stable_key": f"product:{product.uuid}" if product and product.uuid else None,
        "source_name": config.source_name_legacy or (product.nome_canonico if product else None),
        "configured_name": config.display_name,
        "manufacturer": config.manufacturer,
        "category": config.category,
        "subcategory": config.subcategory,
        "pieces_per_pack": float(config.pieces_per_pack) if config.pieces_per_pack is not None else None,
        "normalization_unit": config.normalization_unit,
        "version": config.version,
    }


def tracking_payload(tracking: ProductTracking, product: Product | None) -> dict[str, Any]:
    return {
        "product_id": tracking.product_id,
        "product_uuid": product.uuid if product else None,
        "stable_key": f"product:{product.uuid}" if product and product.uuid else None,
        "source_name": tracking.source_name_legacy or (product.nome_canonico if product else None),
        "enabled": bool(tracking.enabled),
        "version": tracking.version,
    }


def resolve_product_reference(
    db: Session,
    *,
    product_id: Any = None,
    product_uuid: Any = None,
    source_name: str | None = None,
) -> Product | None:
    """Risoluzione stabile prima, nome legacy solo come fallback univoco."""
    product: Product | None = None
    if product_uuid:
        product = db.scalar(select(Product).where(Product.uuid == str(product_uuid)))
    if product is None and product_id not in (None, ""):
        try:
            product = db.get(Product, int(product_id))
        except (TypeError, ValueError):
            product = None
    if product is None and source_name:
        normalized = normalize_text(source_name)
        candidates: dict[int, Product] = {}
        exact_products = db.scalars(
            select(Product).where(
                Product.status.in_(("active", "merged")),
                or_(
                    Product.nome_normalizzato == normalized,
                    func.lower(Product.nome_canonico) == source_name.strip().lower(),
                ),
            )
        ).all()
        for candidate in exact_products:
            names = {candidate.nome_normalizzato or "", normalize_text(candidate.nome_canonico or "")}
            if normalized in names:
                active = resolve_active_product(db, candidate)
                if active is not None and active.status == "active":
                    candidates[active.id] = active
        if len(candidates) != 1:
            # Alias globale confermato univoco come secondo fallback.
            alias_products: dict[int, Product] = {}
            for alias in db.scalars(
                select(ProductAlias).where(
                    ProductAlias.normalized == normalized,
                    ProductAlias.scope == "global",
                    ProductAlias.status == "confirmed",
                )
            ).all():
                if not _alias_valid(alias):
                    continue
                candidate = db.get(Product, alias.product_id)
                active = resolve_active_product(db, candidate) if candidate else None
                if active is not None and active.status == "active":
                    alias_products[active.id] = active
            candidates = alias_products
        if len(candidates) == 1:
            product = next(iter(candidates.values()))
    if product is None:
        return None
    active = resolve_active_product(db, product)
    return active if active is not None and active.status == "active" else None


def stable_product_configs(db: Session) -> dict[str, dict[str, Any]]:
    """Config JSON legacy + chiavi stabili ``product:<uuid>`` dalla tabella."""
    setting = db.get(AppSetting, "product_configs")
    try:
        configs = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        configs = {}
    if not isinstance(configs, dict):
        configs = {}
    out: dict[str, dict[str, Any]] = {
        str(key): value for key, value in configs.items() if isinstance(value, dict)
    }
    for config in db.scalars(select(ProductConfig)).all():
        product = resolve_active_product(db, db.get(Product, config.product_id))
        if product is None or not product.uuid:
            continue
        payload = config_payload(config, product)
        out[payload["stable_key"]] = payload
        # Anche il nome corrente punta alla config stabile: dopo una rinomina
        # la UI/report non devono dipendere dal vecchio source_name.
        out.setdefault(product.nome_canonico, payload)
    return out


def stable_product_tracking(db: Session) -> dict[str, Any]:
    setting = db.get(AppSetting, "product_tracking")
    try:
        tracking = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        tracking = {}
    if not isinstance(tracking, dict):
        tracking = {}
    out: dict[str, Any] = dict(tracking)
    for item in db.scalars(select(ProductTracking)).all():
        product = resolve_active_product(db, db.get(Product, item.product_id))
        if product is None or not product.uuid:
            continue
        payload = tracking_payload(item, product)
        out[payload["stable_key"]] = payload
        if item.enabled:
            out[product.nome_canonico] = True
        elif out.get(product.nome_canonico) is True and item.source_name_legacy == product.nome_canonico:
            out.pop(product.nome_canonico, None)
    return out


def config_for_product_or_row(
    db: Session,
    configs: dict[str, Any],
    *,
    product: Product | None,
    description: str | None = None,
) -> dict[str, Any] | None:
    """Config stabile per prodotto, poi fallback JSON legacy per nome."""
    if product is not None:
        active = resolve_active_product(db, product) or product
        config = db.get(ProductConfig, active.id)
        if config is not None:
            return config_payload(config, active)
        for key in (f"product:{active.uuid}" if active.uuid else None, active.nome_canonico):
            if key and isinstance(configs.get(key), dict):
                return configs[key]
    if description:
        normalized = normalize_text(description)
        for source_name, config in configs.items():
            if str(source_name).startswith("product:"):
                continue
            if isinstance(config, dict) and normalize_text(str(source_name)) == normalized:
                return config
    return None


def central_identity_contract(
    *,
    mode: str,
    row: InvoiceRow,
    match: InvoiceRowMatch | None,
    product: Product | None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    """Contratto payload centrale retrocompatibile.

    Il gateway attuale ignora i campi extra e continua a usare
    ``descrizione_originale``/nome come fallback. Nessuna migrazione Supabase
    viene applicata in PR 4: UUID/stato sono preparati per la PR centrale.
    """
    payload = row_identity_payload(mode=mode, row=row, match=match, product=product, supplier=supplier)
    applied = bool(mode == "on" and payload.get("reliable") and payload.get("product_uuid"))
    return {
        "contract_version": CENTRAL_IDENTITY_CONTRACT_VERSION,
        "mode": mode,
        # Solo identità applicata e affidabile in `on` può diventare chiave
        # centrale; suggeriti/shadow restano candidati dichiarati a parte.
        "product_uuid": payload.get("product_uuid") if applied else None,
        "candidate_product_uuid": None if applied else payload.get("product_uuid"),
        "canonical_name": payload.get("canonical_name") if applied else row.descrizione_originale,
        "candidate_canonical_name": None if applied else payload.get("canonical_name"),
        "fallback_name": row.descrizione_originale,
        "identity_state": payload.get("identity_state"),
        "match_status": payload.get("match_status"),
        "match_band": payload.get("band"),
        "match_method": payload.get("match_method"),
        "match_score": payload.get("match_score"),
        "reliable": payload.get("reliable"),
        "supplier_id_local": supplier.id if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
    }


def identity_coverage_diagnostics(db: Session) -> dict[str, Any]:
    """Copertura identità per Fase 0: righe/spesa, alias, coda, conflitti."""
    mode = get_product_identity_mode(db)
    product_condition = or_(
        InvoiceRowPolicy.analysis_status.is_(None),
        InvoiceRowPolicy.analysis_status == "product",
    )
    rows = db.execute(
        select(InvoiceRow, InvoiceRowMatch)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .where(product_condition)
    ).all()
    entries = [
        {"spend_eur": row.totale_riga, "match": match}
        for row, match in rows
    ]
    # In diagnostica la copertura va mostrata anche in off/shadow: è una
    # fotografia, non un effetto economico. Per i conteggi usa la semantica
    # "on" ma dichiara la modalità reale.
    coverage = reliability_summary(entries, mode="on")
    coverage["mode"] = mode
    coverage["applied"] = mode == "on"
    coverage["economic_effect"] = identity_mode_semantics(mode)["economic_effect"]
    coverage["description"] = identity_mode_semantics(mode)["description"]

    by_state: dict[str, dict[str, Any]] = {}
    for row, match in rows:
        state = match_reliability(match)
        item = by_state.setdefault(state, {"state": state, "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})
        item["rows"] += 1
        item["spend_eur"] += Decimal(str(row.totale_riga or 0))
        item["absolute_spend_eur"] += abs(Decimal(str(row.totale_riga or 0)))
    total_rows = len(rows)
    total_abs = sum((item["absolute_spend_eur"] for item in by_state.values()), Decimal("0"))
    by_state_list = []
    for item in sorted(by_state.values(), key=lambda x: (-x["rows"], x["state"])):
        by_state_list.append({
            "state": item["state"],
            "rows": item["rows"],
            "percent_rows": round(item["rows"] * 100 / total_rows, 2) if total_rows else 0.0,
            "spend_eur": _money(item["spend_eur"]),
            "absolute_spend_eur": _money(item["absolute_spend_eur"]),
            "percent_spend": round(float(item["absolute_spend_eur"]) * 100 / float(total_abs), 2) if total_abs else 0.0,
        })

    aliases = db.scalars(select(ProductAlias)).all()
    alias_by_status = Counter(alias.status for alias in aliases)
    alias_by_scope = Counter(alias.scope for alias in aliases)
    # Conflitti: stessa chiave attiva confermata verso prodotti diversi, e
    # stesso codice fornitore confermato verso prodotti diversi.
    name_claims: dict[tuple[str, int | None, str], set[int]] = defaultdict(set)
    code_claims: dict[tuple[int, str], set[int]] = defaultdict(set)
    for alias in aliases:
        if alias.status != "confirmed" or not _alias_valid(alias):
            continue
        name_claims[(alias.scope, alias.supplier_id, alias.normalized)].add(alias.product_id)
        if alias.supplier_id and alias.supplier_code_normalized:
            code_claims[(alias.supplier_id, alias.supplier_code_normalized)].add(alias.product_id)
    alias_conflicts = sum(1 for products in name_claims.values() if len(products) > 1)
    code_conflicts = sum(1 for products in code_claims.values() if len(products) > 1)

    products = db.scalars(select(Product)).all()
    review_items = db.scalars(select(ProductReviewItem)).all()
    decisions = db.scalars(select(ProductMatchDecision)).all()
    config_count = int(db.scalar(select(func.count()).select_from(ProductConfig)) or 0)
    tracking_count = int(db.scalar(select(func.count()).select_from(ProductTracking)) or 0)
    rows_with_code = sum(1 for row, _match in rows if row.codice_articolo_normalizzato)

    return {
        **coverage,
        "by_state": by_state_list,
        "aliases": {
            "total": len(aliases),
            "by_status": dict(alias_by_status),
            "by_scope": dict(alias_by_scope),
            "with_supplier_code": sum(1 for alias in aliases if alias.supplier_code_normalized),
            "conflicts": alias_conflicts,
            "supplier_code_conflicts": code_conflicts,
        },
        "products": {
            "total": len(products),
            "by_status": dict(Counter(product.status for product in products)),
            "by_identity_state": dict(Counter(product.identity_state for product in products)),
        },
        "review_items": {
            "total": len(review_items),
            "by_status": dict(Counter(item.status for item in review_items)),
            "open_rows": sum(item.impact_rows or 0 for item in review_items if item.status in {"open", "snoozed"}),
            "open_spend_eur": _money(sum((Decimal(str(item.impact_spend_eur or 0)) for item in review_items if item.status in {"open", "snoozed"}), Decimal("0"))),
        },
        "decisions": {
            "total": len(decisions),
            "human": sum(1 for item in decisions if item.actor not in {"system", "migration"}),
            "automatic": sum(1 for item in decisions if item.actor in {"system", "migration"}),
            "undo": sum(1 for item in decisions if item.action == "undo" or item.undo_of_id),
        },
        "configs": config_count,
        "tracking": tracking_count,
        "supplier_code_coverage": {
            "rows_with_code": rows_with_code,
            "total_rows": total_rows,
            "percent_rows": round(rows_with_code * 100 / total_rows, 2) if total_rows else 0.0,
        },
    }
