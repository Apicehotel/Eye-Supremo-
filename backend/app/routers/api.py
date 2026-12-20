import asyncio, hashlib, json, logging, math, secrets
from datetime import date
from types import SimpleNamespace
import sqlite3
from pathlib import Path
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, selectinload
from ..config import settings
from ..database import get_db
from ..importers import parse_document
from ..models import AppSetting, AuditLog, CentralInvoiceCache, ImportJob, Invoice, InvoiceRow, InvoiceRowMatch, Product, ProductAlias, ProductConfig, ProductTracking, Supplier
from ..schemas import InvoiceIn, ProductIn, ProductOut, SupplierIn, SupplierOut
from ..services import answer_with_ollama, audit, build_invoice_payloads, create_backup, create_invoice, duplicate_candidates, ollama_status, search_records
from ..central_service import CENTRAL_CATALOG_RPC_LIMIT, central_product_page, central_product_summary
from ..product_recognition import annotate as annotate_recognition, collapse_to_product
from ..product_variants import annotate_variants, sort_variants
from ..normalization import like_contains_pattern, like_prefix_pattern, normalize_text
from ..product_identity import get_product_identity_mode, identity_write_lock, resolve_active_product, visible_products_clause
from ..product_identity_import import import_legacy_product_identity
from ..product_identity_integration import (
    config_payload,
    global_alias_conflict,
    identity_mode_semantics,
    identity_search_candidates_with_meta,
    load_row_identities,
    not_same_pairs,
    product_identity_payloads,
    resolve_product_reference,
    row_identity_payload,
    sanitize_canonical_names,
    tracking_payload,
)
from ..product_entry_classification import (
    entry_type_surfaces_meta,
    surface_excluded_product_ids,
)
from ..product_economic_card import build_product_economic_card
from ..product_taxonomy import (
    FAMILY_EXCLUDED_TOKENS, MATERIALS, PRODUCT_FAMILY_ALIASES,
    exact_phrases, is_catalog_product, is_non_product_query,
    is_product_search_match, merge_product_catalog, search_terms,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

def _with_variants(items):
    """Aggiunge gusto/grammatura e ordina le varianti di una famiglia (marmellate per gusto e peso)."""
    return sort_variants(annotate_variants(items))



@router.get("/health")
def health():
    """Read-only local readiness check used by the desktop launcher."""
    database = settings.data_dir / "eye-supremo.db"
    db_status = "missing"
    if database.is_file():
        try:
            with sqlite3.connect(database, timeout=2) as connection:
                check = connection.execute("PRAGMA quick_check").fetchone()
            db_status = "ok" if check == ("ok",) else "degraded"
        except sqlite3.Error:
            db_status = "degraded"
    return {"status": "ok" if db_status == "ok" else "degraded", "app": "Eye Supremo", "database": db_status}


@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db)):
    from ..dashboard_service import dashboard_snapshot
    return {**dashboard_snapshot(db), "anomalies": detect_anomalies(db)[:5]}


def serialize_invoice(i):
    return {"id": i.id, "numero": i.numero, "data": i.data.isoformat(), "imponibile": float(i.imponibile), "iva": float(i.iva), "totale": float(i.totale), "valuta": i.valuta, "stato_importazione": i.stato_importazione, "file_originale": i.file_originale, "supplier": {"id": i.supplier.id, "ragione_sociale": i.supplier.ragione_sociale}, "row_count": len(i.rows)}


@router.get("/suppliers")
def suppliers(q: str = "", skip: int = 0, limit: int = Query(50, le=200), db: Session = Depends(get_db)):
    stmt = select(Supplier)
    if q:
        term = like_contains_pattern(q)
        matching_supplier_ids = select(Invoice.supplier_id).join(InvoiceRow, InvoiceRow.invoice_id == Invoice.id).where(
            or_(InvoiceRow.descrizione_originale.ilike(term, escape="\\"), InvoiceRow.descrizione_normalizzata.ilike(term, escape="\\"))
        )
        stmt = stmt.where(or_(
            Supplier.ragione_sociale.ilike(term, escape="\\"),
            Supplier.partita_iva.ilike(term, escape="\\"),
            Supplier.id.in_(matching_supplier_ids),
        ))
    # Envelope con totale reale dichiarato (stessa shape di
    # /central/suppliers): prima la risposta era la sola pagina e il
    # chiamante presentava `limit` (50) come se fosse il totale.
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    items = db.scalars(stmt.order_by(Supplier.ragione_sociale).offset(skip).limit(limit)).all()
    return {"items": [SupplierOut.model_validate(item).model_dump() for item in items],
            "total": total, "skip": skip, "limit": limit}


@router.post("/suppliers", response_model=SupplierOut)
def add_supplier(payload: SupplierIn, db: Session = Depends(get_db)):
    item = Supplier(**payload.model_dump()); db.add(item); audit(db, "supplier.created", f"Fornitore {item.ragione_sociale} creato"); db.commit(); db.refresh(item); return item


def _catalog_match_context(q: str):
    """Contesto match catalogo calcolato una volta per pool/pagina.

    Fast-path esatto: tutti i token query sono parole intere del nome e
    la query non è frase esatta/materiale/famiglia speciale/servizio.
    In quel caso ``is_product_search_match`` è certamente vero (salvo
    esclusioni famiglia, replicate qui); tutto il resto ricade sulla
    tassonomia completa. Evita di ri-estrarre la query 20.000 volte.
    """
    query_norm = normalize_text(q or "").strip()
    tokens = tuple(query_norm.split())
    excluded: list[set[str]] = []
    for family, words in FAMILY_EXCLUDED_TOKENS.items():
        if any(token in family for token in tokens):
            excluded.append({
                word for word in words
                if not any(word[:6] == token[:6] for token in tokens)
            })
    fast = bool(
        tokens
        and not exact_phrases(q or "")
        and not is_non_product_query(query_norm)
        and query_norm not in PRODUCT_FAMILY_ALIASES
        and query_norm not in MATERIALS
        and query_norm != "conf extra"
    )
    return query_norm, tokens, excluded, fast


def _catalog_name_matches(name: str, q: str, *, context=None, normalized_name: str | None = None) -> bool:
    if not str(q or "").strip():
        return True
    query_norm, tokens, excluded, fast = context or _catalog_match_context(q)
    if fast:
        name_tokens = set((normalized_name or normalize_text(name or "")).split())
        if all(token in name_tokens for token in tokens) and not any(
            name_tokens & words for words in excluded
        ):
            return True
    return is_product_search_match(name, q)


def _typo_match(query: str, name: str) -> bool:
    """Tolleranza agli errori di battitura («marmelata», «bombolne»): ogni parola cercata deve somigliare a una del nome."""
    from rapidfuzz import fuzz

    from ..normalization import normalize_text

    words = [w for w in normalize_text(name).split() if len(w) >= 3]
    tokens = [w for w in normalize_text(query).split() if len(w) >= 4]
    if not tokens or not words:
        return False
    return all(any(fuzz.ratio(token, word) >= 80 or (len(word) > len(token) and fuzz.ratio(token, word[: len(token) + 1]) >= 85) for word in words) for token in tokens)


def _shape(items: list, q: str, db: Session | None = None, *, add_alias_candidates: bool = True, alias_limit: int = 50):
    if db is not None and get_product_identity_mode(db) == "on":
        # In on ogni voce è un'identità distinta (UUID, chiave centrale
        # stabile o omonimo senza UUID): il raggruppamento legacy per nome
        # non deve fonderle.
        shaped = []
        for item in items:
            if isinstance(item, dict):
                shaped_items = _with_variants(annotate_recognition(collapse_to_product(merge_product_catalog([dict(item)], collapse_family=None), q)))
                for shaped_item in shaped_items:
                    if isinstance(shaped_item, dict):
                        # Identità on: nome canonico/nomi sorgente/chiave
                        # stabile non vengono riscritti dal riconoscimento.
                        if item.get("nome_canonico"):
                            shaped_item["nome_canonico"] = item["nome_canonico"]
                        names = sanitize_canonical_names(
                            [
                                *sanitize_canonical_names(item.get("canonical_names")),
                                *sanitize_canonical_names(shaped_item.get("canonical_names")),
                            ],
                            item.get("nome_canonico"),
                        )
                        if names:
                            shaped_item["canonical_names"] = names
                        for field in ("catalog_key", "stable_key", "product_uuid", "uuid", "canonical_name_ambiguous", "alias_conflict", "identity_ambiguous", "secondary_name_ambiguous", "_identity_alias_conflict", "_identity_product_id"):
                            if item.get(field) and not shaped_item.get(field):
                                shaped_item[field] = item[field]
                shaped.extend(shaped_items)
            else:
                shaped.append(item)
        return _enrich_catalog_identity(db, shaped, q, add_alias_candidates=add_alias_candidates, alias_limit=alias_limit)
    shaped = _with_variants(annotate_recognition(collapse_to_product(merge_product_catalog(items, collapse_family="acqua" if q.strip().lower() == "acqua" else None), q)))
    if db is None:
        return shaped
    return _enrich_catalog_identity(db, shaped, q, add_alias_candidates=add_alias_candidates, alias_limit=alias_limit)


def _product_rows_by_id(db: Session) -> dict[int, SimpleNamespace]:
    """Prodotti leggeri in una query: risoluzione merged/nomi senza N+1."""
    rows = db.execute(select(
        Product.id, Product.uuid, Product.nome_canonico, Product.nome_normalizzato,
        Product.status, Product.merged_into_id, Product.identity_state, Product.source,
    )).all()
    return {
        int(row.id): SimpleNamespace(
            id=int(row.id), uuid=row.uuid, nome_canonico=row.nome_canonico,
            nome_normalizzato=row.nome_normalizzato, status=row.status,
            merged_into_id=row.merged_into_id, identity_state=row.identity_state,
            source=row.source,
        )
        for row in rows
    }


def _product_rows_targeted(
    db: Session, *, ids=(), uuids=(), normalized_names=(), exact_names=(),
) -> dict[int, SimpleNamespace]:
    """Righe prodotto leggere solo per id/UUID/nomi richiesti (+ merged).

    Il catalogo pagina 50 su 20.000 prodotti non deve materializzare
    tutto il catalogo a ogni batch: gli indici su uuid/nome_normalizzato
    e la chiusura merged a blocchi bastano per attribuzione/conflitti.
    """
    by_id: dict[int, SimpleNamespace] = {}
    columns = (
        Product.id, Product.uuid, Product.nome_canonico, Product.nome_normalizzato,
        Product.status, Product.merged_into_id, Product.identity_state, Product.source,
    )

    def add_rows(rows):
        for row in rows:
            by_id[int(row.id)] = SimpleNamespace(
                id=int(row.id), uuid=row.uuid, nome_canonico=row.nome_canonico,
                nome_normalizzato=row.nome_normalizzato, status=row.status,
                merged_into_id=row.merged_into_id, identity_state=row.identity_state,
                source=row.source,
            )

    def fetch(column, values):
        unique = list(dict.fromkeys(values))
        for index in range(0, len(unique), 500):
            chunk = unique[index:index + 500]
            if chunk:
                add_rows(db.execute(select(*columns).where(column.in_(chunk))).all())

    fetch(Product.id, [int(value) for value in ids if value])
    fetch(Product.uuid, [str(value) for value in uuids if value])
    fetch(Product.nome_normalizzato, [value for value in normalized_names if value])
    fetch(Product.nome_canonico, [value for value in exact_names if value])
    fetch(func.lower(Product.nome_canonico), [value for value in normalized_names if value])
    while True:
        missing = sorted({
            int(product.merged_into_id) for product in by_id.values()
            if product.status == "merged" and product.merged_into_id
            and int(product.merged_into_id) not in by_id
        })
        if not missing:
            break
        before = len(by_id)
        fetch(Product.id, missing)
        if len(by_id) == before:
            break
    return by_id


def _resolve_product_row(product, by_id: dict[int, SimpleNamespace]):
    seen: set[int] = set()
    current = product
    while current is not None and current.status == "merged" and current.merged_into_id:
        if current.id in seen:
            return None
        seen.add(current.id)
        current = by_id.get(int(current.merged_into_id))
    return current


def _predecessor_ids(db: Session, active_id: int) -> set[int]:
    """Predecessori merged (chiusura inversa) in una query leggera."""
    edges = db.execute(
        select(Product.id, Product.merged_into_id).where(
            Product.status == "merged", Product.merged_into_id.is_not(None)
        )
    ).all()
    reverse: dict[int, list[int]] = {}
    for pid, target in edges:
        if target:
            reverse.setdefault(int(target), []).append(int(pid))
    result = {int(active_id)}
    stack = [int(active_id)]
    while stack:
        current = stack.pop()
        for predecessor in reverse.get(current, []):
            if predecessor not in result:
                result.add(predecessor)
                stack.append(predecessor)
    return result


def _batch_local_products(db: Session, items: list) -> list:
    """Abbina voci catalogo all'identità locale in batch, senza fusioni.

    UUID esplicito vince (archiviato incluso, per escluderlo in on);
    altrimenti solo nome canonico/alias globale confermato univoco.
    """
    if not items:
        return []
    names_needed = {
        normalize_text(str(name))
        for item in items if isinstance(item, dict)
        for name in [item.get("nome_canonico"), *sanitize_canonical_names(item.get("canonical_names"))]
        if name
    }
    raw_names = {
        str(name)
        for item in items if isinstance(item, dict)
        for name in [item.get("nome_canonico"), *sanitize_canonical_names(item.get("canonical_names"))]
        if name
    }
    alias_rows: list[tuple[str, int, str]] = []
    if names_needed:
        today = date.today()
        for normalized, product_id, valid_from, valid_to, status in db.execute(
            select(
                ProductAlias.normalized, ProductAlias.product_id,
                ProductAlias.valid_from, ProductAlias.valid_to, ProductAlias.status,
            )
            .where(
                ProductAlias.normalized.in_(names_needed),
                ProductAlias.scope == "global",
                ProductAlias.supplier_id.is_(None),
                ProductAlias.status.in_(("confirmed", "rejected")),
            )
        ).all():
            if valid_from and valid_from > today:
                continue
            if valid_to and valid_to < today:
                continue
            alias_rows.append((normalized, int(product_id), status))
    by_id = _product_rows_targeted(
        db,
        ids=[
            *(item.get("_identity_product_id") for item in items if isinstance(item, dict)),
            *(product_id for _name, product_id, _status in alias_rows),
        ],
        uuids=[
            item.get("product_uuid") or item.get("uuid")
            for item in items if isinstance(item, dict)
        ],
        normalized_names=names_needed,
        exact_names=raw_names,
    )
    by_uuid = {product.uuid: product for product in by_id.values() if product.uuid}
    canonical_active: dict[str, set[int]] = {}
    canonical_all: dict[str, set[int]] = {}
    for product in by_id.values():
        resolved = _resolve_product_row(product, by_id)
        if resolved is None or resolved.status not in {"active", "archived"}:
            continue
        for name in {product.nome_normalizzato, normalize_text(product.nome_canonico or "")}:
            if not name or name not in names_needed:
                continue
            # Attivi + archiviati: l'archiviato filtrato dal catalogo non
            # sblocca attribuzione/fusione per nome sull'attivo.
            canonical_all.setdefault(name, set()).add(resolved.id)
            if resolved.status == "active" and product.status == "active":
                canonical_active.setdefault(name, set()).add(resolved.id)
    alias_active: dict[str, set[int]] = {}
    alias_confirmed: dict[str, set[int]] = {}
    alias_archived: dict[str, set[int]] = {}
    alias_rejected: dict[str, set[int]] = {}
    for normalized, product_id, status in alias_rows:
        resolved = _resolve_product_row(by_id.get(product_id), by_id)
        if resolved is None:
            continue
        if status == "rejected":
            alias_rejected.setdefault(normalized, set()).add(resolved.id)
            continue
        alias_confirmed.setdefault(normalized, set()).add(resolved.id)
        if resolved.status == "active":
            alias_active.setdefault(normalized, set()).add(resolved.id)
        elif resolved.status == "archived":
            alias_archived.setdefault(normalized, set()).add(resolved.id)

    def alias_conflict(normalized: str, candidate_id: int) -> bool:
        """Conflitto alias globale rispetto a *questa* identità.

        Confermato verso altra identità (archiviata inclusa) o rejected
        verso il candidato stesso bloccano attribuzione/statistiche,
        anche se l'alias è solo uno dei ``canonical_names`` di una voce
        con UUID attivo diverso. Rejected verso altra identità non
        blocca il candidato pulito.
        """
        confirmed = alias_confirmed.get(normalized, set())
        rejected = alias_rejected.get(normalized, set())
        return bool(
            confirmed - {int(candidate_id)}
            or int(candidate_id) in rejected
        )

    def resolve_name(normalized: str):
        if len(canonical_all.get(normalized, set())) > 1:
            return None
        candidates = canonical_active.get(normalized, set())
        if len(candidates) != 1:
            candidates = alias_active.get(normalized, set())
        if len(candidates) != 1:
            return None
        candidate_id = next(iter(candidates))
        if alias_conflict(normalized, candidate_id):
            return None
        return by_id[candidate_id]

    # Conteggio nomi su TUTTE le voci del pool (UUID, senza UUID,
    # archiviate incluse): una voce senza UUID omonima di una con UUID
    # non viene attribuita/fusa per nome, e filtrare l'archiviata dopo
    # questa marcatura non la sblocca.
    pool_name_items: dict[str, set[str]] = {}
    item_names_list: list[set[str]] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            item_names_list.append(set())
            continue
        names = {
            normalize_text(str(name))
            for name in [item.get("nome_canonico"), *sanitize_canonical_names(item.get("canonical_names"))]
            if name
        }
        names.discard("")
        item_names_list.append(names)
        # Duplicati della stessa identità/chiave non sono omonimi.
        pool_key = str(
            item.get("product_uuid") or item.get("uuid")
            or item.get("catalog_key") or item.get("stable_key")
            or item.get("_identity_product_id") or f"index:{index}"
        )
        for name in names:
            pool_name_items.setdefault(name, set()).add(pool_key)

    out = []
    for item, item_names in zip(items, item_names_list):
        if not isinstance(item, dict):
            out.append(None)
            continue
        primary = normalize_text(str(item.get("nome_canonico") or ""))
        explicit = None
        explicit_unknown = False
        if item.get("_identity_product_id"):
            explicit = _resolve_product_row(
                by_id.get(int(item["_identity_product_id"])), by_id
            )
            explicit_unknown = explicit is None
        elif item.get("product_uuid") or item.get("uuid"):
            product = by_uuid.get(str(item.get("product_uuid") or item.get("uuid")))
            explicit = _resolve_product_row(product, by_id) if product is not None else None
            explicit_unknown = explicit is None
        inferred: dict[int, SimpleNamespace] = {}
        primary_candidate = None
        if explicit is None and not explicit_unknown:
            for normalized in item_names:
                if len(pool_name_items.get(normalized, set())) > 1:
                    continue
                product = resolve_name(normalized)
                if product is not None:
                    inferred[product.id] = product
                    if normalized == primary:
                        primary_candidate = product
        identity_id = (
            explicit.id if explicit is not None
            else primary_candidate.id if primary_candidate is not None
            else next(iter(inferred)) if len(inferred) == 1
            else None
        )
        conflict = bool(item.get("_identity_alias_conflict"))
        for normalized in item_names:
            confirmed = alias_confirmed.get(normalized, set())
            rejected = alias_rejected.get(normalized, set())
            if identity_id is not None:
                if alias_conflict(normalized, identity_id):
                    conflict = True
            elif confirmed or (rejected and normalized == primary):
                # Alias globale verso archiviato/altra identità su una
                # voce non attribuibile: dichiarato, mai statistiche.
                conflict = True
        # Nome secondario in canonical_names che è canonico di altra
        # identità (attiva/archiviata) o presente in altra voce del
        # pool: ambiguo anche se il primario è pulito e anche se la
        # voce secondaria è già nel pool (niente dipendenza dal pool).
        secondary_ambiguous = any(
            normalized != primary and (
                len(pool_name_items.get(normalized, set())) > 1
                or bool(canonical_all.get(normalized, set()) - {identity_id})
            )
            for normalized in item_names
        )
        if secondary_ambiguous:
            item["canonical_name_ambiguous"] = True
            item["identity_ambiguous"] = True
            item["secondary_name_ambiguous"] = True
        if conflict:
            item["canonical_name_ambiguous"] = True
            item["alias_conflict"] = True
            item["identity_ambiguous"] = True
        if primary and (
            len(pool_name_items.get(primary, set())) > 1
            or len(canonical_all.get(primary, set())) > 1
        ):
            item["canonical_name_ambiguous"] = True
        if len(inferred) > 1:
            item["canonical_name_ambiguous"] = True
            item["identity_ambiguous"] = True
        if explicit is not None:
            # Archiviato resta per essere filtrato in on; attivo in
            # conflitto alias/secondario perde attribuzione/statistiche.
            out.append(
                None if (conflict or secondary_ambiguous)
                and explicit.status == "active" else explicit
            )
        elif explicit_unknown:
            out.append(None)
        elif item.get("canonical_name_ambiguous") or len(inferred) != 1:
            out.append(None)
        else:
            out.append(next(iter(inferred.values())))
    return out

def _local_product_for_catalog_item(db: Session, item: dict):
    return _batch_local_products(db, [item])[0]


def _central_item_status(item: dict) -> str | None:
    identity = item.get("identity") if isinstance(item.get("identity"), dict) else {}
    for value in (item.get("product_status"), item.get("status"), identity.get("product_status")):
        if value:
            return str(value).strip().lower()
    return None


def _central_catalog_key(item: dict) -> tuple[str, str]:
    """Chiave stabile centrale: UUID, poi id centrale, poi fingerprint dei
    campi distintivi (omonimi senza UUID non si sovrascrivono)."""
    uuid = item.get("product_uuid") or item.get("uuid")
    if uuid:
        return ("uuid", str(uuid))
    for field in ("central_id", "product_id", "id"):
        if item.get(field) not in (None, ""):
            return ("central_id", str(item[field]))
    fingerprint_fields = (
        "nome_canonico", "marca", "gusto", "categoria", "sottocategoria",
        "unita_base", "unita_vendita", "contenuto_quantita", "contenuto_unita",
        "pezzi_confezione", "codice",
    )
    raw = json.dumps(
        {field: item.get(field) for field in fingerprint_fields},
        ensure_ascii=False, sort_keys=True, default=str,
    )
    return ("fingerprint", hashlib.sha256(raw.encode("utf-8")).hexdigest())


def _merge_central_catalog_items(pages: list[dict], q: str, *, typo: bool = False) -> list[dict]:
    """Fonde le pagine sinonimi senza perdere omonimi/nomi canonici.

    Stesso UUID/id centrale: una voce con tutti i ``canonical_names``.
    Senza UUID/id: fingerprint distintivo; ripetizioni identiche nella
    stessa pagina restano voci distinte con occorrenza deterministica,
    mentre la stessa occorrenza in pagine diverse è lo stesso articolo.
    """
    merged: dict[tuple[str, str, int], dict] = {}
    match_context = _catalog_match_context(q)
    for page in pages:
        occurrence: dict[tuple[str, str], int] = {}
        for raw_item in page.get("items", []) or []:
            if not isinstance(raw_item, dict):
                continue
            name = raw_item.get("nome_canonico")
            if not name or not is_catalog_product(name):
                continue
            if typo:
                if not _typo_match(q, name):
                    continue
            elif not _catalog_name_matches(name, q, context=match_context):
                continue
            item = dict(raw_item)
            base_key = _central_catalog_key(item)
            index = occurrence.get(base_key, 0)
            occurrence[base_key] = index + 1
            # UUID/id sono identità: occorrenza irrilevante. Fingerprint:
            # l'occorrenza distingue omonimi indistinguibili nella pagina.
            key = (base_key[0], base_key[1], index if base_key[0] == "fingerprint" else 0)
            names = sanitize_canonical_names(item.get("canonical_names"), name)
            existing = merged.get(key)
            if existing is None:
                item["canonical_names"] = names
                item["catalog_key"] = f"{key[0]}:{key[1]}" + (f"#{key[2]}" if key[0] == "fingerprint" and key[2] else "")
                item["stable_key"] = item["catalog_key"]
                merged[key] = item
            else:
                existing["canonical_names"] = sanitize_canonical_names(
                    [
                        *sanitize_canonical_names(existing.get("canonical_names")),
                        *names,
                    ],
                    existing.get("nome_canonico"),
                )
    return list(merged.values())


def _catalog_sort_key(item: dict, q: str, *, query_normalized: str | None = None) -> tuple:
    name = str(item.get("nome_canonico") or "")
    normalized = item.get("_normalized_name") or normalize_text(name)
    query = query_normalized if query_normalized is not None else normalize_text(q)
    if query and normalized == query:
        rank = 0
    elif query and normalized.startswith(query):
        rank = 1
    elif query and query in normalized:
        rank = 2
    else:
        rank = 3
    if item.get("_identity_search_reason") in {"supplier_code_exact", "alias_exact", "canonical_name_exact"}:
        rank = -1
    stable = str(
        item.get("catalog_key") or item.get("stable_key")
        or item.get("product_uuid") or item.get("uuid")
        or item.get("id") or ""
    )
    return (rank, normalized, stable, tuple(sanitize_canonical_names(item.get("canonical_names"))))


def _alias_catalog_items(
    db: Session, q: str, existing_uuids: set[str], limit: int,
    meta_out: dict | None = None,
) -> list[dict]:
    """Candidati alias/codice da unire al pool prima di skip/limit.

    Alias globale in conflitto (confermato verso altra identità
    archiviata/attiva o rejected verso il candidato) resta dichiarato
    ambiguous e senza attribuzione/statistiche; rejected verso altra
    identità non sblocca omonimie.
    """
    candidates, meta = identity_search_candidates_with_meta(db, q, limit=max(1, limit))
    if meta_out is not None:
        meta_out.update(meta)
    alias_names = {
        candidate["alias"].normalized
        for candidate in candidates
        if candidate.get("alias") is not None and candidate["alias"].normalized
        and candidate["alias"].scope == "global"
        and candidate["alias"].supplier_id is None
    }
    conflict_candidate_ids: set[int] = set()
    if alias_names:
        today = date.today()
        evidence_rows = []
        for normalized, product_id, valid_from, valid_to, status in db.execute(
            select(
                ProductAlias.normalized, ProductAlias.product_id,
                ProductAlias.valid_from, ProductAlias.valid_to, ProductAlias.status,
            ).where(
                ProductAlias.normalized.in_(alias_names),
                ProductAlias.scope == "global",
                ProductAlias.supplier_id.is_(None),
                ProductAlias.status.in_(("confirmed", "rejected")),
            )
        ).all():
            if (valid_from and valid_from > today) or (valid_to and valid_to < today):
                continue
            evidence_rows.append((normalized, int(product_id), status))
        by_id = _product_rows_targeted(
            db, ids=[product_id for _name, product_id, _status in evidence_rows]
        )
        evidence: dict[str, dict[str, set[int]]] = {}
        for normalized, product_id, status in evidence_rows:
            resolved = _resolve_product_row(by_id.get(product_id), by_id)
            if resolved is None:
                continue
            evidence.setdefault(normalized, {"confirmed": set(), "rejected": set()})[status].add(resolved.id)
        for candidate in candidates:
            alias = candidate.get("alias")
            if alias is None or alias.normalized not in evidence:
                continue
            product = candidate["product"]
            confirmed = evidence[alias.normalized]["confirmed"]
            rejected = evidence[alias.normalized]["rejected"]
            # Conflitto per candidato, non per nome: il target confermato
            # pulito non viene bloccato dal candidato diverso omonimo.
            if confirmed - {product.id} or product.id in rejected:
                conflict_candidate_ids.add(product.id)
    items = []
    seen = set(existing_uuids)
    for candidate in candidates:
        product = candidate["product"]
        if product.uuid in seen or product.status != "active":
            continue
        if not is_catalog_product(product.nome_canonico):
            continue
        alias = candidate.get("alias")
        conflict = bool(alias is not None and product.id in conflict_candidate_ids)
        items.append({
            **ProductOut.model_validate(product).model_dump(),
            "nome_canonico": product.nome_canonico,
            "canonical_names": [product.nome_canonico],
            "catalog_key": f"uuid:{product.uuid}",
            "stable_key": f"uuid:{product.uuid}",
            "purchases": 0,
            "min_price": None,
            "max_price": None,
            "avg_price": None,
            "source": "local_identity",
            "_identity_product_id": product.id,
            "_identity_search_reason": candidate["reason"],
            **({
                "_identity_alias_conflict": True,
                "alias_conflict": True,
                "canonical_name_ambiguous": True,
                "identity_ambiguous": True,
            } if conflict else {}),
        })
        seen.add(product.uuid)
    return items

def _local_identity_stats(db: Session, product_ids: list[int]) -> dict[int, dict]:
    """Statistiche on aggregate in batch per prodotto attivo, predecessori
    inclusi, unità separate. Archiviati: nessuna statistica economica."""
    requested = sorted({int(pid) for pid in product_ids if pid})
    if not requested:
        return {}
    product_meta = {
        int(pid): (status, identity_state)
        for pid, status, identity_state in db.execute(
            select(Product.id, Product.status, Product.identity_state)
            .where(Product.id.in_(requested))
        ).all()
    }
    statuses = {pid: meta[0] for pid, meta in product_meta.items()}
    # Provisional/legacy: nessuna statistica affidabile finché non
    # confermato, anche con match confirmed/auto_high.
    active_requested = [
        pid for pid in requested
        if product_meta.get(pid) == ("active", "confirmed")
    ]
    edges = {
        int(pid): int(target)
        for pid, target in db.execute(
            select(Product.id, Product.merged_into_id).where(
                Product.status == "merged", Product.merged_into_id.is_not(None)
            )
        ).all() if target
    }
    def active_id(pid: int) -> int | None:
        seen = set(); current = pid
        while current in edges and current not in seen:
            seen.add(current); current = edges[current]
        return current if current in active_requested else None
    related = {pid: active for pid in edges if (active := active_id(pid)) is not None}
    related_ids = sorted(set(active_requested) | set(related))
    by_product: dict[int, dict[str, dict]] = {}
    if related_ids:
        from ..models import InvoiceRowPolicy
        rows = db.execute(
            select(
                InvoiceRowMatch.product_id,
                InvoiceRow.unita_normalizzata,
                func.count(InvoiceRow.id),
                func.min(case((InvoiceRow.prezzo_normalizzato > 0, InvoiceRow.prezzo_normalizzato))),
                func.max(case((InvoiceRow.prezzo_normalizzato > 0, InvoiceRow.prezzo_normalizzato))),
                func.avg(case((InvoiceRow.prezzo_normalizzato > 0, InvoiceRow.prezzo_normalizzato))),
                func.coalesce(func.sum(case((InvoiceRow.prezzo_normalizzato > 0, 1), else_=0)), 0),
            )
            .join(InvoiceRow, InvoiceRow.id == InvoiceRowMatch.invoice_row_id)
            .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
            .where(
                InvoiceRowMatch.product_id.in_(related_ids),
                InvoiceRowMatch.status.in_(("confirmed", "auto_high")),
                or_(InvoiceRowPolicy.analysis_status.is_(None), InvoiceRowPolicy.analysis_status == "product"),
            )
            .group_by(InvoiceRowMatch.product_id, InvoiceRow.unita_normalizzata)
        ).all()
        for raw_id, unit, count, min_price, max_price, avg_price, priced_count in rows:
            active = related.get(raw_id, raw_id)
            if active not in active_requested:
                continue
            unit_key = str(unit or "pz").lower()
            bucket = by_product.setdefault(active, {}).setdefault(unit_key, {
                "purchases": 0, "priced_purchases": 0,
                "min_price": None, "max_price": None, "_avg_sum": 0.0,
            })
            count = int(count or 0)
            priced_count = int(priced_count or 0)
            # Acquisti = tutte le righe affidabili (prezzo 0 incluso);
            # min/media/max solo prezzi normalizzati > 0.
            bucket["purchases"] += count
            bucket["priced_purchases"] += priced_count
            bucket["_avg_sum"] += float(avg_price or 0) * priced_count
            if min_price is not None:
                bucket["min_price"] = float(min_price) if bucket["min_price"] is None else min(bucket["min_price"], float(min_price))
            if max_price is not None:
                bucket["max_price"] = float(max_price) if bucket["max_price"] is None else max(bucket["max_price"], float(max_price))
    out = {}
    for pid in requested:
        units = by_product.get(pid, {}) if pid in active_requested else {}
        for bucket in units.values():
            bucket["avg_price"] = (
                round(bucket.pop("_avg_sum") / bucket["priced_purchases"], 4)
                if bucket["priced_purchases"] else None
            )
        # Tie unità dominante: scelta deterministica alfabetica, ma
        # dichiarata (dominant_units/tie) coerente catalogo/dettaglio.
        ranked_units = sorted(units, key=lambda unit: (-units[unit]["purchases"], unit))
        dominant = ranked_units[0] if ranked_units else None
        dominant_units = [
            unit for unit in ranked_units
            if dominant and units[unit]["purchases"] == units[dominant]["purchases"]
        ]
        stats = units.get(dominant, {}) if dominant else {}
        capped_units = ranked_units[:50]
        out[pid] = {
            "purchases": int(stats.get("purchases") or 0),
            "purchases_all_units": sum(bucket["purchases"] for bucket in units.values()),
            "purchases_by_unit": {unit: units[unit]["purchases"] for unit in capped_units},
            "purchases_by_unit_total": len(units),
            "purchases_by_unit_truncated": len(units) > 50,
            "original_units": capped_units,
            "original_units_total": len(units),
            "original_units_truncated": len(units) > 50,
            "quantities_by_unit": {unit: units[unit]["purchases"] for unit in capped_units},
            "price_unit": dominant,
            "dominant_unit": dominant,
            "dominant_units": dominant_units[:50],
            "dominant_units_total": len(dominant_units),
            "dominant_units_truncated": len(dominant_units) > 50,
            "dominant_unit_tie": len(dominant_units) > 1,
            "min_price": stats.get("min_price"),
            "max_price": stats.get("max_price"),
            "avg_price": stats.get("avg_price"),
            "stats_by_unit": {unit: units[unit] for unit in capped_units},
            "stats_by_unit_total": len(units),
            "stats_by_unit_truncated": len(units) > 50,
            "priced_purchases": int(stats.get("priced_purchases") or 0),
            "stats_excluded_reason": None if pid in active_requested else (
                "identity_archived" if statuses.get(pid) == "archived"
                else "identity_provisional" if product_meta.get(pid, (None, None))[1] == "provisional"
                else "identity_legacy_not_confirmed" if product_meta.get(pid, (None, None))[1] == "legacy"
                else "product_not_active"
            ),
        }
    return out


def _dedupe_catalog_pool(db: Session, pool: list[dict]) -> list[dict]:
    """Dedupe prima di ordinamento/paginazione.

    Stessa identità risolta (UUID esplicito, alias locale o nome univoco
    non ambiguo) = una voce con tutti i nomi; omonimi centrali senza UUID
    restano distinti per ``catalog_key`` e non si fondono via nome locale.
    """
    if not pool:
        return pool
    # Marca ambiguità sull'intero pool, non solo sulla pagina (una sola
    # batch: niente doppia scansione prodotti/alias).
    products = _batch_local_products(db, pool)
    deduped: dict[str, dict] = {}
    order: list[str] = []
    for item, product in zip(pool, products):
        # UUID risolto/esplicito dedupa anche se il nome è ambiguo; senza
        # UUID l'omonimo resta distinto per catalog_key, mai fuso per nome.
        if product is not None and product.uuid:
            key = f"uuid:{product.uuid}"
        elif item.get("product_uuid") or item.get("uuid"):
            key = f"uuid:{item.get('product_uuid') or item.get('uuid')}"
        else:
            key = f"catalog:{item.get('catalog_key') or item.get('stable_key') or id(item)}"
        existing = deduped.get(key)
        if existing is None:
            deduped[key] = item
            order.append(key)
            continue
        names = sanitize_canonical_names(
            [
                *sanitize_canonical_names(existing.get("canonical_names")),
                *sanitize_canonical_names(item.get("canonical_names")),
            ],
            existing.get("nome_canonico") or item.get("nome_canonico"),
        )
        existing["canonical_names"] = names
        for flag in ("_identity_alias_conflict", "alias_conflict", "canonical_name_ambiguous", "identity_ambiguous", "secondary_name_ambiguous"):
            if item.get(flag):
                existing[flag] = True
        # Preferisci la voce alias/codice (search_reason) come rappresentante.
        if item.get("_identity_search_reason") and not existing.get("_identity_search_reason"):
            merged_names = list(names)
            item["canonical_names"] = merged_names
            deduped[key] = item
    return [deduped[key] for key in order]


def _enrich_catalog_identity(db: Session, items: list, q: str, *, add_alias_candidates: bool = True, alias_limit: int = 50) -> list:
    mode = get_product_identity_mode(db)
    if mode == "off":
        for item in items:
            if isinstance(item, dict):
                item["identity"] = {"mode": "off", "state": "legacy", "applied": False}
                item.setdefault("source", "legacy")
        return items

    # In on alias/codice possono far trovare un prodotto locale anche se il
    # catalogo centrale per nome non lo restituisce. In shadow no: i
    # risultati restano quelli legacy, solo annotati.
    if mode == "on" and q.strip() and add_alias_candidates:
        existing_uuids = {str(item.get("uuid") or item.get("product_uuid") or "") for item in items if isinstance(item, dict)}
        items = [*items, *_alias_catalog_items(db, q, existing_uuids, alias_limit)]

    product_by_item = _batch_local_products(db, items)
    # Archiviato (locale per UUID o dichiarato dal centrale) in on: escluso
    # dal catalogo economico, nessuna statistica.
    kept_items: list = []
    kept_products: list = []
    for item, product in zip(items, product_by_item):
        if mode == "on" and isinstance(item, dict):
            if _central_item_status(item) == "archived" or (product is not None and product.status == "archived"):
                continue
        kept_items.append(item)
        kept_products.append(product)
    items, product_by_item = kept_items, kept_products

    active_ids = [product.id for product in product_by_item if product is not None and product.status == "active"]
    payloads = product_identity_payloads(db, active_ids, mode=mode, include_aliases=False)
    forbidden = not_same_pairs(db, active_ids) if mode == "on" else set()
    local_stats = _local_identity_stats(db, active_ids) if mode == "on" else {}
    for item, product in zip(items, product_by_item):
        if not isinstance(item, dict):
            continue
        item.setdefault("source", "central_or_local_name")
        search_reason = item.pop("_identity_search_reason", None)
        item.pop("_identity_product_id", None)
        if product is None or product.status != "active":
            central_uuid = item.get("product_uuid") or item.get("uuid")
            archived = (product is not None and product.status == "archived") or _central_item_status(item) == "archived"
            item["identity"] = {
                **identity_mode_semantics(mode),
                "applied": mode == "on",
                "state": (
                    "archived" if archived
                    else "conflict" if item.get("alias_conflict")
                    else "unknown"
                ),
                "label": (
                    "Conflitto alias globale · da verificare"
                    if item.get("alias_conflict") else None
                ),
                "badge": "conflict" if item.get("alias_conflict") else None,
                "ambiguous": bool(item.get("canonical_name_ambiguous") or item.get("alias_conflict")),
                "alias_conflict": bool(item.get("alias_conflict")),
                "secondary_name_ambiguous": bool(item.get("secondary_name_ambiguous")),
                "product_id": product.id if archived else None,
                "product_uuid": central_uuid if archived else None,
                "candidate_product_uuid": None if archived else central_uuid,
                "reliable": False,
                "would_include_in_on": False,
                "fallback": "canonical_name",
                "reliability": None,
                "canonical_name_ambiguous": bool(item.get("canonical_name_ambiguous")),
                "exclusion_reason": (
                    "identity_archived" if archived
                    else "identity_alias_conflict" if item.get("alias_conflict")
                    else "identity_ambiguous_name" if item.get("canonical_name_ambiguous")
                    else "identity_unknown"
                ),
            }
            if not archived and central_uuid:
                item["candidate_product_uuid"] = central_uuid
                item["product_uuid"] = None
                item["uuid"] = None
            if search_reason:
                item["identity"]["search_reason"] = search_reason
            if mode == "on":
                item["purchases_unverified"] = item.get("purchases")
                item["min_price_unverified"] = item.get("min_price")
                item["max_price_unverified"] = item.get("max_price")
                item["avg_price_unverified"] = item.get("avg_price")
                item["purchases"] = 0
                item["min_price"] = item["max_price"] = item["avg_price"] = None
                item["stats_source"] = (
                    "identity_alias_conflict_excluded" if item.get("alias_conflict")
                    else "central_unverified_excluded"
                )
            continue
        identity = dict(payloads.get(product.id) or {})
        if search_reason:
            identity["search_reason"] = search_reason
        identity["canonical_name_ambiguous"] = bool(item.get("canonical_name_ambiguous"))
        item["identity"] = identity
        item["product_id"] = product.id
        item["product_uuid"] = product.uuid
        item["uuid"] = product.uuid
        item["candidate_product_uuid"] = identity.get("candidate_product_uuid")
        item["identity_state"] = product.identity_state
        item["aliases"] = identity.get("aliases", [])
        item["supplier_codes"] = identity.get("supplier_codes", [])
        item["supplier_codes_total"] = identity.get("supplier_codes_total")
        item["supplier_codes_truncated"] = identity.get("supplier_codes_truncated")
        if mode == "on":
            item["purchases_central_unverified"] = item.get("purchases")
            item["avg_price_central_unverified"] = item.get("avg_price")
            item.update(local_stats.get(product.id, {}))
            item["stats_source"] = (
                "local_identity" if product.identity_state == "confirmed"
                else "identity_not_confirmed_excluded"
            )
        if forbidden:
            item["identity"]["not_same_product_ids"] = sorted(
                other for pair in forbidden if product.id in pair for other in pair if other != product.id
            )
    if mode == "on":
        by_uuid: dict[str, dict] = {}
        seen_catalog_keys: set[str] = set()
        deduped = []
        for item in items:
            catalog_key = item.get("catalog_key") if isinstance(item, dict) else None
            if catalog_key and catalog_key in seen_catalog_keys:
                continue
            if catalog_key:
                seen_catalog_keys.add(str(catalog_key))
            uuid = item.get("product_uuid") if isinstance(item, dict) else None
            if uuid and uuid in by_uuid:
                # Stesso UUID da nomi canonici diversi: conserva tutti i nomi.
                existing = by_uuid[uuid]
                names = sanitize_canonical_names(
                    [
                        *sanitize_canonical_names(existing.get("canonical_names")),
                        *sanitize_canonical_names(item.get("canonical_names")),
                    ],
                    existing.get("nome_canonico") or item.get("nome_canonico"),
                )
                existing["canonical_names"] = names
                for flag in ("alias_conflict", "canonical_name_ambiguous", "identity_ambiguous", "secondary_name_ambiguous"):
                    if item.get(flag):
                        existing[flag] = True
                continue
            if uuid:
                by_uuid[uuid] = item
            deduped.append(item)
        items = deduped
    return items


@router.get("/products")
async def products(
    q: str = "", skip: int = 0, limit: int = Query(50, le=200),
    meta: bool = False, db: Session = Depends(get_db),
):
    skip = max(0, int(skip or 0))
    limit = max(1, int(limit or 50))
    mode = get_product_identity_mode(db)
    # Slice 3 «Nomi e valori»: filtro tipo voce sulle superfici prodotto.
    # Vuoto con flag off (default) = equivalenza legacy; con flag on
    # contiene gli id prodotto la cui classe effettiva non è «prodotto».
    entry_exclusions = surface_excluded_product_ids(db)
    entry_filter_meta = entry_type_surfaces_meta(db)

    fetch_limit_requested = min(2000, max(skip + limit, 200))
    # RPC catalogo repo cappata a 500/termine: pool raggiungibile e
    # metadata dichiarano 500, non i 2000 richiesti.
    fetch_limit = min(fetch_limit_requested, CENTRAL_CATALOG_RPC_LIMIT)
    alias_fetch_limit = min(2000, max(100, skip + limit))

    def wrap(
        items, *, total, source, fetch_truncated=False, central_total=None,
        alias_meta=None, fetch_terms=1, central_meta=None,
    ):
        if not meta:
            return items
        alias_meta = alias_meta or {}
        alias_truncated = bool(
            alias_meta.get("identity_candidates_truncated")
            or alias_meta.get("identity_candidate_scan_truncated")
        )
        central_meta = central_meta or {}
        fetch_partial = bool(central_meta.get("fetch_partial"))
        fetch_failed = bool(central_meta.get("fetch_failed"))
        truncated = bool(fetch_truncated or alias_truncated or fetch_partial or fetch_failed)
        total = int(total)
        returned = len(items)
        # Lo shaping legacy può raggruppare la pagina: il pool consumato
        # è limit (o il resto del pool), non solo le voci restituite.
        consumed = max(returned, min(limit, max(total - skip, 0)))
        has_more_known = skip + consumed < total
        # Oltre la fine del pool noto: has_more è falso; se il fetch era
        # troncato resta solo l'incertezza dichiarata, non un invito a
        # paginare all'infinito sulla stessa fonte cappata.
        has_more_unknown = bool(truncated and not has_more_known)
        max_reachable = (
            fetch_limit * max(1, int(fetch_terms or 1))
            + (alias_fetch_limit if mode == "on" and q.strip() else 0)
            if source.startswith("central") else None
        )
        return {
            "items": items,
            # total = pool noto dopo dedupe/filtri, non necessariamente
            # totale remoto: troncamento dichiarato a parte.
            "total": total,
            "pool_total": total,
            "returned": returned,
            "skip": skip,
            "limit": limit,
            "page_start": skip + 1 if consumed else None,
            "page_end": skip + consumed if consumed else None,
            "pool_consumed": consumed,
            "offset_beyond_pool": bool(skip >= total and (total or skip)),
            "mode": mode,
            # Filtro tipo voce (slice 3): attivo/esclusi dichiarati, così
            # un totale ridotto non sembra mai un dato perso.
            "entry_type_filter": entry_filter_meta,
            "source": source,
            # Il centrale non ha offset remoto: pool cappato per termine,
            # più candidati alias locali cappati a parte (pool misto).
            "fetch_limit": fetch_limit,
            "fetch_limit_per_term": fetch_limit,
            "fetch_limit_requested": fetch_limit_requested,
            "central_rpc_limit": CENTRAL_CATALOG_RPC_LIMIT,
            "fetch_terms": (
                max(1, int(fetch_terms or 1))
                if source.startswith("central") or fetch_partial or fetch_failed
                else 0
            ),
            "central_terms": central_meta.get("terms"),
            "fetch_partial": fetch_partial,
            "fetch_failed": fetch_failed,
            "fetch_failed_terms": int(central_meta.get("fetch_failed_terms") or 0),
            "message": central_meta.get("message"),
            "central_message": central_meta.get("message"),
            "central_total_unknown": bool(
                central_total is None and (fetch_partial or fetch_failed)
            ),
            "central_total_coherent": bool(
                central_total is None
                or central_total >= int(central_meta.get("central_fetched") or 0)
            ),
            "alias_fetch_limit": alias_fetch_limit if mode == "on" and q.strip() else None,
            "fetch_truncated": bool(fetch_truncated),
            "alias_candidates_truncated": alias_truncated,
            "alias_candidate_meta": alias_meta or None,
            "truncated": truncated,
            "total_truncated": truncated,
            "total_is_pool": True,
            "central_total": central_total,
            "central_total_basis": central_meta.get("basis"),
            "total_basis": (
                "pool_after_dedupe_before_page_shape" if mode == "on"
                else "pool_before_legacy_page_grouping"
            ),
            # has_more include incertezza da troncamento solo dentro
            # il pool noto; oltre il pool resta has_more_unknown.
            "has_more": bool(
                has_more_known
                or (has_more_unknown and consumed > 0 and skip < total)
            ),
            "has_more_known": has_more_known,
            "has_more_unknown": has_more_unknown,
            "next_skip": skip + consumed if has_more_known else None,
            "pagination_capped": bool(
                source.startswith("central")
                and (truncated or skip + limit > (max_reachable or 0))
            ),
            "max_reachable": max_reachable,
            "reachable_total": min(total, max_reachable) if max_reachable else total,
        }

    def page_meta(term_list, page_list):
        term_meta = []
        totals = []
        incoherent = False
        truncated_any = False
        failed_terms = 0
        messages = []
        central_fetched = 0
        for term, page in zip(term_list, page_list):
            page = page if isinstance(page, dict) else {}
            raw_items = page.get("items") or []
            raw_fetched = len(raw_items) if isinstance(raw_items, list) else 0
            central_fetched += min(raw_fetched, fetch_limit)
            # Errore RPC: message/fetch_failed con enabled True. Centrale
            # non configurato (enabled False) non è un fallimento fetch.
            page_failed = bool(
                page.get("fetch_failed")
                or (page.get("enabled") and page.get("message"))
            )
            if page_failed:
                failed_terms += 1
                if page.get("message"):
                    messages.append(str(page["message"]))
            page_total = page.get("total")
            page_total = page_total if type(page_total) is int and page_total >= 0 else None
            if page_failed:
                page_total = None
            over_cap = raw_fetched > fetch_limit or bool(page.get("fetched_over_cap"))
            page_incoherent = bool(page.get("total_incoherent")) or (
                page_total is not None and page_total < raw_fetched
            )
            page_truncated = bool(
                page_failed or over_cap or page_incoherent
                or page.get("fetch_truncated") or page.get("truncated")
                or (page_total is not None and page_total > raw_fetched)
                or (page_total is None and raw_fetched >= fetch_limit)
            )
            incoherent = incoherent or page_incoherent
            truncated_any = truncated_any or page_truncated
            if page_total is not None and not page_incoherent and not page_failed:
                totals.append(page_total)
            term_meta.append({
                "term": term,
                "fetched": min(raw_fetched, fetch_limit),
                "fetched_raw": raw_fetched,
                "total": None if page_incoherent or page_failed else page_total,
                "truncated": page_truncated,
                "over_cap": over_cap,
                "total_incoherent": page_incoherent,
                "error": page_failed,
                "message": str(page["message"]) if page_failed and page.get("message") else None,
            })
        fetch_failed = bool(term_list) and failed_terms == len(term_list)
        fetch_partial = bool(failed_terms and not fetch_failed)
        message = None
        if fetch_failed:
            message = messages[0] if messages else "Catalogo centrale non disponibile"
        elif fetch_partial:
            message = (
                "Catalogo centrale parziale: alcuni termini non hanno "
                "risposto, totale centrale ignoto"
            )
        base_meta = {
            "terms": term_meta,
            "fetch_partial": fetch_partial,
            "fetch_failed": fetch_failed,
            "fetch_failed_terms": failed_terms,
            "message": message,
            "central_fetched": central_fetched,
        }
        if failed_terms:
            # Termine fallito: central_total ignoto, mai max degli altri.
            return True, None, {
                **base_meta,
                "basis": "term_failed_total_unknown_not_merged_pool",
            }
        if incoherent:
            return truncated_any, None, {
                **base_meta, "basis": "term_total_incoherent_not_merged_pool",
            }
        if not totals:
            return truncated_any, None, {**base_meta, "basis": None}
        if len(term_list) == 1:
            return truncated_any, totals[0], {
                **base_meta, "basis": "single_term_total",
            }
        return truncated_any, max(totals), {
            **base_meta,
            "basis": "max_term_total_not_merged_pool",
        }

    def capped_pages(page_list):
        return [
            {**page, "items": (page.get("items") or [])[:fetch_limit]}
            if isinstance(page, dict) else page
            for page in page_list
        ]

    central_failure_meta: dict | None = None
    central_failure_terms = 1
    # Paginazione stabile: filtro + candidati alias + ordinamento
    # deterministico prima di skip/limit.
    # Margine per filtri (archiviati/catalogo) prima di skip/limit.
    try:
        terms = list(search_terms(q) if q.strip() else (q,))
        if len(q.split()) > 1:
            terms.append(q.split()[0])
        terms = tuple(dict.fromkeys(terms))
        pages = list(await asyncio.gather(*(central_product_page(term, fetch_limit) for term in terms)))

        for page in pages:
            if page.get("message"):
                log.warning("Catalogo centrale (/products q=%r): %s", q, page["message"])
        central = pages[0] if pages else {"enabled": False, "items": []}
        _ft, _ct, _cm = page_meta(terms, pages)
        if _cm.get("fetch_failed"):
            central_failure_meta = _cm
            central_failure_terms = len(terms)
        central_answered = any(
            page.get("enabled") and not page.get("message")
            and not page.get("fetch_failed")
            for page in pages
        )
        if central.get("enabled") and central_answered and (any(page.get("items") for page in pages) or q.strip()):
            fetch_truncated, central_total, central_meta = page_meta(terms, pages)
            fetch_terms = len(terms)
            pool = _merge_central_catalog_items(capped_pages(pages), q)
            if not pool and len(q.strip()) >= 4:
                original_central_meta = central_meta
                typo_page = await central_product_page(q.strip()[:3], fetch_limit)
                fetch_truncated, central_total, central_meta = page_meta(
                    (q.strip()[:3],), [typo_page],
                )
                if central_meta.get("fetch_failed"):
                    # Termini originali hanno risposto vuoti: typo
                    # fallito è partial, non all-fail.
                    central_meta = {
                        **central_meta,
                        "fetch_failed": False,
                        "fetch_partial": True,
                        "message": (
                            "Catalogo centrale parziale: ricerca typo "
                            "non riuscita, totale centrale ignoto"
                        ),
                    }
                    fetch_truncated = True
                    central_total = None
                elif original_central_meta.get("fetch_partial"):
                    central_meta = {
                        **central_meta,
                        "fetch_partial": True,
                        "fetch_failed_terms": int(
                            original_central_meta.get("fetch_failed_terms") or 0
                        ),
                        "message": original_central_meta.get("message"),
                        "basis": "term_failed_total_unknown_not_merged_pool",
                    }
                    fetch_truncated = True
                    central_total = None
                fetch_terms = 1
                pool = _merge_central_catalog_items(
                    capped_pages([typo_page]), q, typo=True,
                )
            archived_names: set[str] = set()
            if mode == "on":
                # Marcatura omonimi su tutto il pool PRIMA di filtrare gli
                # archiviati: il filtro non sblocca attribuzione per nome.
                local_products = _batch_local_products(db, pool)
                kept_pool = []
                for item, product in zip(pool, local_products):
                    if _central_item_status(item) == "archived" or (
                        product is not None and product.status == "archived"
                    ):
                        archived_names.add(normalize_text(str(item.get("nome_canonico") or "")))
                        continue
                    kept_pool.append(item)
                pool = kept_pool
            alias_meta = {}
            if mode == "on" and q.strip():
                existing_uuids = {str(item.get("uuid") or item.get("product_uuid") or "") for item in pool}
                alias_items = _alias_catalog_items(
                    db, q, existing_uuids, alias_fetch_limit, meta_out=alias_meta,
                )
                for item in alias_items:
                    if normalize_text(str(item.get("nome_canonico") or "")) in archived_names:
                        item["canonical_name_ambiguous"] = True
                pool = [*pool, *alias_items]
            pool = _dedupe_catalog_pool(db, pool)
            if entry_exclusions:
                # Voci centrali agganciate a un prodotto locale governato
                # come non-prodotto: fuori dal catalogo. Le voci senza
                # prodotto locale restano (superficie centrale, non
                # governata dal filtro locale: limite dichiarato).
                local_products = _batch_local_products(db, pool)
                pool = [
                    item for item, product in zip(pool, local_products)
                    if product is None or product.id not in entry_exclusions
                ]
            query_normalized = normalize_text(q)
            pool.sort(key=lambda item: _catalog_sort_key(item, q, query_normalized=query_normalized))
            page_items = pool[skip:skip + limit]
            shaped = _shape(page_items, q, db, add_alias_candidates=False)
            return wrap(
                shaped, total=len(pool),
                source="central_partial" if central_meta.get("fetch_partial") else "central",
                fetch_truncated=fetch_truncated, central_total=central_total,
                alias_meta=alias_meta, fetch_terms=fetch_terms,
                central_meta=central_meta,
            )
    except Exception as exc:  # noqa: BLE001 - si ripiega sull'archivio locale, ma lasciando traccia
        log.warning("Ricerca prodotti centrale fallita (q=%r), uso l'archivio locale", q, exc_info=True)
        if central_failure_meta is None:
            central_failure_meta = {
                "terms": [], "fetch_partial": False, "fetch_failed": True,
                "fetch_failed_terms": 1,
                "message": f"Catalogo centrale non disponibile: {exc}",
                "basis": "term_failed_total_unknown_not_merged_pool",
                "central_fetched": 0,
            }
    # Candidati locali leggeri (colonne indicizzate) per filtro/conteggio/
    # ordinamento su 20k voci; il Product completo si carica solo per la
    # pagina restituita. Niente tetto arbitrario prima del totale: il
    # pre-filtro SQL + match esatto/tassonomia determinano il pool.
    light_columns = (
        Product.id, Product.uuid, Product.nome_canonico,
        Product.nome_normalizzato, Product.status, Product.identity_state,
        Product.source,
    )

    def light_products(stmt):
        return [
            SimpleNamespace(
                id=int(row.id), uuid=row.uuid, nome_canonico=row.nome_canonico,
                nome_normalizzato=row.nome_normalizzato, status=row.status,
                identity_state=row.identity_state, source=row.source,
            )
            for row in db.execute(
                stmt.order_by(Product.nome_normalizzato, Product.nome_canonico, Product.id)
            ).all()
        ]

    stmt = select(*light_columns)
    if mode == "on":
        stmt = stmt.where(Product.status == "active")
    visible = visible_products_clause(db)
    if visible is not None:
        stmt = stmt.where(visible)
    if q.strip():
        clauses = [
            or_(
                Product.nome_canonico.ilike(like_prefix_pattern(term), escape="\\"),
                Product.nome_normalizzato.ilike(like_prefix_pattern(normalize_text(term)), escape="\\"),
            )
            for term in dict.fromkeys((*search_terms(q), q.strip())) if term
        ]
        stmt = stmt.where(or_(*clauses))
    candidates = light_products(stmt)
    alias_candidate_ids: set[int] = set()
    alias_meta = {}
    if q.strip():
        match_context = _catalog_match_context(q)
        matched = [
            p for p in candidates
            if _catalog_name_matches(
                p.nome_canonico, q, context=match_context,
                normalized_name=p.nome_normalizzato,
            )
        ]
        if mode == "on":
            seen = {p.id for p in matched}
            alias_candidates, alias_meta = identity_search_candidates_with_meta(
                db, q, limit=alias_fetch_limit,
            )
            for candidate in alias_candidates:
                product = candidate["product"]
                if product.status == "active":
                    alias_candidate_ids.add(product.id)
                if product.id not in seen and product.status == "active":
                    matched.append(SimpleNamespace(
                        id=product.id, uuid=product.uuid,
                        nome_canonico=product.nome_canonico,
                        nome_normalizzato=product.nome_normalizzato,
                        status=product.status,
                        identity_state=product.identity_state,
                        source=product.source,
                    ))
                    seen.add(product.id)
        if not matched and len(q.strip()) >= 4:
            typo_stmt = select(*light_columns)
            if visible is not None:
                typo_stmt = typo_stmt.where(visible)
            if mode == "on":
                typo_stmt = typo_stmt.where(Product.status == "active")
            matched = [
                p for p in light_products(typo_stmt)
                if _typo_match(q, p.nome_canonico)
            ]
        candidates = matched
    candidates = [p for p in candidates if is_catalog_product(p.nome_canonico)]
    if entry_exclusions:
        candidates = [p for p in candidates if p.id not in entry_exclusions]
    query_normalized = normalize_text(q)
    candidates.sort(key=lambda p: (
        0 if p.id in alias_candidate_ids else 1,
        *_catalog_sort_key(
            {
                "nome_canonico": p.nome_canonico,
                "_normalized_name": p.nome_normalizzato or normalize_text(p.nome_canonico or ""),
                "catalog_key": f"uuid:{p.uuid}",
                "canonical_names": [p.nome_canonico],
            },
            q, query_normalized=query_normalized,
        ),
    ))
    page_candidates = candidates[skip:skip + limit]
    full_by_id = {
        product.id: product
        for product in db.scalars(
            select(Product).where(Product.id.in_([p.id for p in page_candidates] or [0]))
        ).all()
    }
    items = [full_by_id[p.id] for p in page_candidates if p.id in full_by_id]
    result = []
    if mode == "on":
        stats_by_product = _local_identity_stats(db, [p.id for p in items])
        for p in items:
            result.append({
                **ProductOut.model_validate(p).model_dump(), "source": "local",
                "canonical_names": [p.nome_canonico],
                "catalog_key": f"uuid:{p.uuid}", "stable_key": f"uuid:{p.uuid}",
                **stats_by_product.get(p.id, {}),
            })
    else:
        legacy_stats = {
            int(pid): (min_price, max_price, avg_price, count)
            for pid, min_price, max_price, avg_price, count in db.execute(
                select(
                    InvoiceRow.product_id,
                    func.min(InvoiceRow.prezzo_normalizzato),
                    func.max(InvoiceRow.prezzo_normalizzato),
                    func.avg(InvoiceRow.prezzo_normalizzato),
                    func.count(InvoiceRow.id),
                ).where(InvoiceRow.product_id.in_([p.id for p in items] or [0])).group_by(InvoiceRow.product_id)
            ).all() if pid
        }
        for p in items:
            stats = legacy_stats.get(p.id, (None, None, None, 0))
            result.append({
                **ProductOut.model_validate(p).model_dump(), "source": "local",
                "canonical_names": [p.nome_canonico],
                "catalog_key": f"uuid:{p.uuid}", "stable_key": f"uuid:{p.uuid}",
                "min_price": float(stats[0]) if stats[0] else None,
                "max_price": float(stats[1]) if stats[1] else None,
                "avg_price": float(stats[2]) if stats[2] else None,
                "purchases": stats[3],
            })
    if candidates:
        # Anche pagina oltre la fine: fonte/totale restano locali, niente
        # salto incoerente al centrale solo perché skip è oltre il pool.
        shaped = _shape(result, q, db, add_alias_candidates=False) if result else []
        return wrap(
            shaped, total=len(candidates),
            source="local_central_unavailable" if central_failure_meta else "local",
            fetch_truncated=bool(central_failure_meta),
            central_total=None, alias_meta=alias_meta,
            fetch_terms=central_failure_terms,
            central_meta=central_failure_meta,
        )
    if central_failure_meta:
        return wrap(
            [], total=0, source="central_unavailable",
            fetch_truncated=True, central_total=None,
            alias_meta=alias_meta, fetch_terms=central_failure_terms,
            central_meta=central_failure_meta,
        )
    try:
        central = await central_product_page(q, fetch_limit)
        fetch_truncated, central_total, central_meta = page_meta((q,), [central])
        central_capped = capped_pages([central])[0]
        pool = _merge_central_catalog_items([central_capped], q) if q.strip() else _merge_central_catalog_items(
            [{"items": [
                item for item in central_capped.get("items", [])
                if isinstance(item, dict) and is_catalog_product(item.get("nome_canonico", ""))
            ]}], ""
        )
        if mode == "on":
            local_products = _batch_local_products(db, pool)
            pool = [
                item for item, product in zip(pool, local_products)
                if _central_item_status(item) != "archived"
                and not (product is not None and product.status == "archived")
            ]
        pool = _dedupe_catalog_pool(db, pool)
        if entry_exclusions:
            local_products = _batch_local_products(db, pool)
            pool = [
                item for item, product in zip(pool, local_products)
                if product is None or product.id not in entry_exclusions
            ]
        pool.sort(key=lambda item: _catalog_sort_key(item, q, query_normalized=normalize_text(q)))
        shaped = _shape(pool[skip:skip + limit], q, db, add_alias_candidates=False)
        return wrap(
            shaped, total=len(pool),
            source=(
                "central_unavailable" if central_meta.get("fetch_failed")
                else "central_partial" if central_meta.get("fetch_partial")
                else "central_fallback" if central.get("enabled")
                else "local"
            ),
            fetch_truncated=fetch_truncated,
            central_total=central_total, fetch_terms=1,
            central_meta=central_meta,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Ricerca prodotti: nessuna fonte disponibile (q=%r)", q, exc_info=True)
        return wrap(
            result, total=len(candidates), source="central_unavailable",
            fetch_truncated=True, central_total=None, alias_meta=alias_meta,
            fetch_terms=1,
            central_meta={
                "terms": [], "fetch_partial": False, "fetch_failed": True,
                "fetch_failed_terms": 1,
                "message": f"Catalogo centrale non disponibile: {exc}",
                "basis": "term_failed_total_unknown_not_merged_pool",
                "central_fetched": 0,
            },
        )


@router.post("/products", response_model=ProductOut)
def add_product(payload: ProductIn, db: Session = Depends(get_db)):
    # Anche la creazione legacy è una scrittura identità: non deve entrare
    # nello snapshot di un rebuild matcher già in corso.
    with identity_write_lock(db, expire=True):
        item = Product(**payload.model_dump())
        db.add(item)
        audit(db, "product.created", f"Prodotto {item.nome_canonico} creato")
        db.commit()
        db.refresh(item)
        return item


def _legacy_setting_dict(db: Session, key: str) -> dict:
    setting = db.get(AppSetting, key)
    try:
        value = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _expected_version(payload: dict) -> int | None:
    for field in ("expected_version", "version"):
        if field in payload and payload[field] is not None:
            value = payload[field]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise HTTPException(400, "Versione attesa non valida")
            return value
    return None


def _check_expected_version(payload: dict, current_version: int) -> None:
    expected = _expected_version(payload)
    if expected is not None and expected != int(current_version or 0):
        raise HTTPException(409, {
            "message": "Versione non aggiornata: ricarica prima di salvare",
            "current_version": int(current_version or 0),
            "expected_version": expected,
        })


def _canonical_name_counts(by_id: dict[int, SimpleNamespace]) -> tuple[dict[str, set[int]], dict[str, set[int]]]:
    active: dict[str, set[int]] = {}
    all_products: dict[str, set[int]] = {}
    for product in by_id.values():
        normalized = normalize_text(product.nome_canonico or "")
        if not normalized:
            continue
        if product.status in {"active", "archived"}:
            all_products.setdefault(normalized, set()).add(product.id)
        if product.status == "active":
            active.setdefault(normalized, set()).add(product.id)
    return active, all_products


def _name_key_is_unambiguous(product, active_names: dict, all_names: dict) -> bool:
    normalized = normalize_text(product.nome_canonico or "")
    return (
        active_names.get(normalized) == {product.id}
        and all_names.get(normalized) == {product.id}
    )


def _name_key_usable(db: Session, product, active_names: dict, all_names: dict) -> bool:
    """Chiave nome esponibile: canonico univoco e nessun alias globale
    in conflitto (altra identità/archiviato/rejected verso il prodotto)."""
    return _name_key_is_unambiguous(product, active_names, all_names) and not global_alias_conflict(
        db, normalize_text(product.nome_canonico or ""), product.id,
    )


def _sanitize_config_payload(payload: dict) -> dict:
    pieces = payload.get("pieces_per_pack")
    if pieces is not None:
        try:
            value = float(pieces)
        except (TypeError, ValueError):
            value = math.nan
        payload["pieces_per_pack"] = value if math.isfinite(value) and value > 0 else None
    return payload


def _stable_configs_local(db: Session) -> dict[str, dict]:
    """Config stabili batch senza leak omonimi/archiviati.

    La tabella è autorevole quando esiste (JSON stale non riesuma campi
    azzerati); il fallback nome legacy vale solo se univoco e dichiarato.
    """
    by_id = _product_rows_by_id(db)
    by_uuid = {product.uuid: product for product in by_id.values() if product.uuid}
    active_names, all_names = _canonical_name_counts(by_id)
    # Config DB: successore vince sul predecessore.
    db_configs: dict[int, tuple[ProductConfig, SimpleNamespace, bool]] = {}
    for config in db.scalars(select(ProductConfig).order_by(ProductConfig.product_id)).all():
        owner = _resolve_product_row(by_id.get(config.product_id), by_id)
        if owner is None or owner.status != "active" or not owner.uuid:
            continue
        is_predecessor = config.product_id != owner.id
        current = db_configs.get(owner.id)
        if current is None or (current[2] and not is_predecessor):
            db_configs[owner.id] = (config, owner, is_predecessor)

    out: dict[str, dict] = {}
    legacy = _legacy_setting_dict(db, "product_configs")
    for key, value in legacy.items():
        if not isinstance(value, dict):
            continue
        key = str(key)
        if key.startswith("product:"):
            owner = _resolve_product_row(by_uuid.get(key.removeprefix("product:")), by_id)
            if owner is None or owner.status != "active":
                continue
            db_entry = db_configs.get(owner.id)
            json_version = value.get("version") if isinstance(value.get("version"), int) else None
            if db_entry is not None and not (json_version is not None and json_version > int(db_entry[0].version or 0)):
                continue
            payload = _sanitize_config_payload(dict(value))
            payload.update({
                "product_id": owner.id, "product_uuid": owner.uuid,
                "stable_key": f"product:{owner.uuid}",
                "name_fallback": "legacy_stable_json",
            })
            out[payload["stable_key"]] = payload
            continue
        explicit_uuid = value.get("product_uuid")
        explicit_id = value.get("product_id")
        owner = None
        if explicit_uuid:
            owner = _resolve_product_row(by_uuid.get(str(explicit_uuid)), by_id)
        elif isinstance(explicit_id, int) and not isinstance(explicit_id, bool):
            owner = _resolve_product_row(by_id.get(explicit_id), by_id)
        if (explicit_uuid or explicit_id not in (None, "")) and owner is None:
            # Riferimento esplicito ignoto: mai eredità per nome sull'attivo.
            continue
        normalized_key = normalize_text(key)
        if owner is not None:
            # Chiave nome esplicita di un altro prodotto/archiviato: niente leak.
            if owner.status != "active" or normalized_key != normalize_text(owner.nome_canonico or ""):
                continue
            if owner.id in db_configs:
                continue
            if not _name_key_is_unambiguous(owner, active_names, all_names):
                continue
            payload = _sanitize_config_payload(dict(value))
            name_usable = _name_key_usable(db, owner, active_names, all_names)
            payload.update({
                "product_id": owner.id, "product_uuid": owner.uuid,
                "stable_key": f"product:{owner.uuid}",
                "name_fallback": "legacy_unique", "name_key_unique": name_usable,
            })
            if name_usable:
                out[key] = payload
            out[payload["stable_key"]] = payload
            continue
        candidates = active_names.get(normalized_key, set())
        if not all_names.get(normalized_key):
            if global_alias_conflict(db, normalized_key):
                continue
            # Config legacy per descrizione sorgente, nessun prodotto
            # canonico omonimo: resta dichiarata come legacy.
            payload = _sanitize_config_payload(dict(value))
            payload.update({
                "name_fallback": "legacy_declared",
                "version": value.get("version") if isinstance(value.get("version"), int) else 0,
            })
            out[key] = payload
            continue
        if len(candidates) != 1 or len(all_names.get(normalized_key, set())) != 1:
            # Omonimi attivi/archiviati: fallback nome ambiguo, non esposto.
            continue
        owner = by_id[next(iter(candidates))]
        if owner.id in db_configs:
            continue
        payload = _sanitize_config_payload(dict(value))
        name_usable = _name_key_usable(db, owner, active_names, all_names)
        payload.update({
            "product_id": owner.id, "product_uuid": owner.uuid,
            "stable_key": f"product:{owner.uuid}",
            "name_fallback": "legacy_unique", "name_key_unique": name_usable,
            "version": value.get("version") if isinstance(value.get("version"), int) else 0,
        })
        if name_usable:
            out[key] = payload
        out[payload["stable_key"]] = payload

    for config, owner, _is_predecessor in db_configs.values():
        payload = config_payload(config, owner)
        payload["product_id"] = owner.id
        payload["identity_state"] = owner.identity_state
        payload["name_key_unique"] = _name_key_usable(db, owner, active_names, all_names)
        out[payload["stable_key"]] = payload
        if payload["name_key_unique"]:
            out[owner.nome_canonico] = payload
    return out


def _stable_tracking_local(db: Session) -> dict:
    by_id = _product_rows_by_id(db)
    by_uuid = {product.uuid: product for product in by_id.values() if product.uuid}
    active_names, all_names = _canonical_name_counts(by_id)
    db_tracking: dict[int, tuple[ProductTracking, SimpleNamespace, bool]] = {}
    for item in db.scalars(select(ProductTracking).order_by(ProductTracking.product_id)).all():
        owner = _resolve_product_row(by_id.get(item.product_id), by_id)
        if owner is None or owner.status != "active" or not owner.uuid:
            continue
        is_predecessor = item.product_id != owner.id
        current = db_tracking.get(owner.id)
        if current is None or (current[2] and not is_predecessor):
            db_tracking[owner.id] = (item, owner, is_predecessor)

    out: dict = {}
    legacy = _legacy_setting_dict(db, "product_tracking")
    for key, value in legacy.items():
        key = str(key)
        enabled = bool(value.get("enabled")) if isinstance(value, dict) else bool(value)
        if key.startswith("product:"):
            owner = _resolve_product_row(by_uuid.get(key.removeprefix("product:")), by_id)
            if owner is None or owner.status != "active":
                continue
            db_entry = db_tracking.get(owner.id)
            json_version = value.get("version") if isinstance(value, dict) and isinstance(value.get("version"), int) else None
            if db_entry is not None and not (json_version is not None and json_version > int(db_entry[0].version or 0)):
                continue
            payload = _sanitize_config_payload(dict(value)) if isinstance(value, dict) else {}
            payload.update({
                "enabled": enabled, "product_id": owner.id,
                "product_uuid": owner.uuid, "stable_key": f"product:{owner.uuid}",
                "name_fallback": "legacy_stable_json",
            })
            out[payload["stable_key"]] = payload
            continue
        explicit_uuid = value.get("product_uuid") if isinstance(value, dict) else None
        explicit_id = value.get("product_id") if isinstance(value, dict) else None
        owner = None
        if explicit_uuid:
            owner = _resolve_product_row(by_uuid.get(str(explicit_uuid)), by_id)
        elif isinstance(explicit_id, int) and not isinstance(explicit_id, bool):
            owner = _resolve_product_row(by_id.get(explicit_id), by_id)
        if (explicit_uuid or explicit_id not in (None, "")) and owner is None:
            continue
        normalized_key = normalize_text(key)
        if owner is not None:
            if owner.status != "active" or normalized_key != normalize_text(owner.nome_canonico or ""):
                continue
            if owner.id in db_tracking or not _name_key_is_unambiguous(owner, active_names, all_names):
                continue
        else:
            candidates = active_names.get(normalized_key, set())
            if len(candidates) != 1 or len(all_names.get(normalized_key, set())) != 1:
                # Nome legacy senza prodotto univoco: resta dichiarato solo
                # se non corrisponde ad alcun prodotto (compatibilità).
                if (
                    not all_names.get(normalized_key) and enabled
                    and not global_alias_conflict(db, normalized_key)
                ):
                    out[key] = True
                continue
            owner = by_id[next(iter(candidates))]
            if owner.id in db_tracking:
                continue
        if enabled:
            name_usable = _name_key_usable(db, owner, active_names, all_names)
            if name_usable:
                out[key] = True
            out[f"product:{owner.uuid}"] = {
                "enabled": True, "product_id": owner.id, "product_uuid": owner.uuid,
                "stable_key": f"product:{owner.uuid}", "source_name": key,
                "name_fallback": "legacy_unique", "name_key_unique": name_usable,
                "version": value.get("version") if isinstance(value, dict) and isinstance(value.get("version"), int) else 0,
            }
    for item, owner, _is_predecessor in db_tracking.values():
        payload = tracking_payload(item, owner)
        payload["product_id"] = owner.id
        payload["identity_state"] = owner.identity_state
        payload["name_key_unique"] = _name_key_usable(db, owner, active_names, all_names)
        out[payload["stable_key"]] = payload
        if payload["name_key_unique"]:
            if item.enabled:
                out[owner.nome_canonico] = True
            else:
                out.pop(owner.nome_canonico, None)
    return out


def _cleanup_product_json_keys(configs: dict, db: Session, product, source_name: str, old_source: str | None = None) -> None:
    """Rimuove chiavi JSON stale dello stesso prodotto, senza toccare omonimi."""
    by_id = _product_rows_by_id(db)
    active_names, all_names = _canonical_name_counts(by_id)
    owner_row = by_id.get(product.id)
    unambiguous = bool(owner_row and _name_key_usable(db, owner_row, active_names, all_names))
    own_names = {
        normalize_text(name) for name in (product.nome_canonico, source_name, old_source) if name
    }
    for key in list(configs):
        value = configs.get(key)
        explicit_uuid = value.get("product_uuid") if isinstance(value, dict) else None
        explicit_id = value.get("product_id") if isinstance(value, dict) else None
        if key == f"product:{product.uuid}" or explicit_uuid == product.uuid or explicit_id == product.id:
            configs.pop(key, None)
        elif normalize_text(str(key)) in own_names and (
            unambiguous
            or normalize_text(str(key)) == normalize_text(old_source or "")
            or (isinstance(value, dict) and normalize_text(str(value.get("source_name") or "")) in own_names and explicit_uuid)
        ):
            configs.pop(key, None)


def _reject_ambiguous_source_name(db: Session, source_name: str, product, mode: str = "on") -> None:
    """Nome canonico con più identità (attivo+archiviato/omonimi).

    In ``on``/``off`` un riferimento univoco sblocca la scrittura stabile.
    In ``shadow`` la scrittura è per nome legacy: l'ambiguità blocca anche
    con riferimento, per non attribuire la config agli omonimi.
    Nome solo archiviato: sempre bloccato.
    """
    if not source_name:
        return
    by_id = _product_rows_by_id(db)
    active_names, all_names = _canonical_name_counts(by_id)
    normalized = normalize_text(source_name)
    all_ids = all_names.get(normalized, set())
    if all_ids and not active_names.get(normalized):
        raise HTTPException(400, "Prodotto archiviato: configurazione/monitoraggio non modificabili")
    if len(all_ids) > 1 and (mode == "shadow" or product is None):
        raise HTTPException(
            400,
            "Nome prodotto ambiguo (omonimi attivo/archiviato): serve riferimento univoco product_uuid/product_id",
        )
    if global_alias_conflict(
        db, normalized, product.id if product is not None else None,
    ):
        raise HTTPException(
            400,
            "Nome prodotto con alias globale in conflitto: serve nome sorgente pulito e riferimento univoco",
        )


def _legacy_configs_view(db: Session) -> dict:
    """Shadow: solo chiavi nome legacy, nessuna chiave stabile."""
    return {
        str(key): value
        for key, value in _legacy_setting_dict(db, "product_configs").items()
        if not str(key).startswith("product:") and isinstance(value, dict)
    }


def _legacy_tracking_view(db: Session) -> dict:
    out = {}
    for key, value in _legacy_setting_dict(db, "product_tracking").items():
        if str(key).startswith("product:"):
            continue
        enabled = bool(value.get("enabled")) if isinstance(value, dict) else bool(value)
        if enabled:
            out[str(key)] = True
    return out


@router.get("/product-config")
def product_configs(db: Session = Depends(get_db)):
    if get_product_identity_mode(db) == "shadow":
        return _legacy_configs_view(db)
    # Chiavi legacy per nome solo se univoche + chiavi stabili product:<uuid>.
    return _stable_configs_local(db)


@router.put("/product-config")
def update_product_config(payload: dict, db: Session = Depends(get_db)):
    for field in ("source_name", "configured_name", "manufacturer", "category", "subcategory", "normalization_unit"):
        if field in payload and payload[field] is not None and not isinstance(payload[field], str):
            raise HTTPException(400, f"Campo {field} non valido")
    _expected_version(payload)
    mode = get_product_identity_mode(db)
    source_name = str(payload.get("source_name") or "").strip()
    product = resolve_product_reference(
        db,
        product_id=payload.get("product_id"),
        product_uuid=payload.get("product_uuid"),
        source_name=source_name or None,
    )
    if (payload.get("product_id") not in (None, "") or payload.get("product_uuid") not in (None, "")) and product is None:
        raise HTTPException(400, "Riferimento prodotto non valido o incoerente")
    if product is not None:
        source_name = source_name or product.nome_canonico
    _reject_ambiguous_source_name(db, source_name, product, mode)
    if len(source_name) < 2:
        raise HTTPException(400, "Nome prodotto obbligatorio")
    with identity_write_lock(db, expire=True):
        if product is not None:
            product = resolve_product_reference(db, product_id=product.id, product_uuid=product.uuid)
            if product is None:
                raise HTTPException(400, "Riferimento prodotto non valido o incoerente")
        configs = _legacy_setting_dict(db, "product_configs")
        # Shadow: scrittura solo legacy per nome; tabella e chiave
        # stabile esistenti non vengono sovrascritte né ripulite.
        stable_product = product if mode != "shadow" else None
        record_existing = db.get(ProductConfig, stable_product.id) if stable_product is not None else None
        legacy_existing = configs.get(f"product:{stable_product.uuid}") if stable_product is not None else configs.get(source_name)
        if not isinstance(legacy_existing, dict):
            legacy_existing = configs.get(source_name) if isinstance(configs.get(source_name), dict) else {}
        current_version = (
            int(record_existing.version or 0) if record_existing is not None
            else int(legacy_existing.get("version") or 0) if isinstance(legacy_existing.get("version"), int)
            else 0
        )
        _check_expected_version(payload, current_version)
        # Tabella autorevole: JSON stale non riesuma campi azzerati.
        if record_existing is not None:
            existing = {
                "configured_name": record_existing.display_name,
                "manufacturer": record_existing.manufacturer,
                "category": record_existing.category,
                "subcategory": record_existing.subcategory,
                "pieces_per_pack": float(record_existing.pieces_per_pack) if record_existing.pieces_per_pack is not None else None,
                "normalization_unit": record_existing.normalization_unit,
            }
            old_source = record_existing.source_name_legacy
        else:
            existing = dict(legacy_existing)
            old_source = existing.get("source_name")
        config = {
            "configured_name": existing.get("configured_name") or (product.nome_canonico if product else source_name),
            "manufacturer": existing.get("manufacturer"),
            "category": existing.get("category"),
            "subcategory": existing.get("subcategory"),
            "pieces_per_pack": existing.get("pieces_per_pack"),
            "normalization_unit": existing.get("normalization_unit"),
        }
        for field in ("configured_name", "manufacturer", "category", "subcategory", "normalization_unit"):
            if field in payload:
                config[field] = str(payload.get(field) or "").strip() or None
        if not config.get("configured_name") or len(str(config["configured_name"])) < 2:
            raise HTTPException(400, "Nome configurato obbligatorio")
        if "pieces_per_pack" in payload:
            raw_pieces = payload.get("pieces_per_pack")
            if raw_pieces is None:
                config["pieces_per_pack"] = None
            else:
                if isinstance(raw_pieces, bool):
                    raise HTTPException(400, "Pezzi per confezione non valido")
                try:
                    pieces = float(raw_pieces)
                except (TypeError, ValueError):
                    raise HTTPException(400, "Pezzi per confezione non valido")
                if not math.isfinite(pieces) or pieces <= 0:
                    raise HTTPException(400, "Pezzi per confezione non valido")
                config["pieces_per_pack"] = pieces
        elif config.get("pieces_per_pack") is not None:
            try:
                existing_pieces = float(config["pieces_per_pack"])
            except (TypeError, ValueError):
                existing_pieces = math.nan
            config["pieces_per_pack"] = existing_pieces if math.isfinite(existing_pieces) and existing_pieces > 0 else None
        config = {key: value for key, value in config.items() if value is not None}
        new_version = current_version + 1
        if stable_product is not None and stable_product.uuid:
            product = stable_product
            _cleanup_product_json_keys(configs, db, product, source_name, old_source)
            stable_key = f"product:{product.uuid}"
            stored = {
                **config, "product_id": product.id, "product_uuid": product.uuid,
                "source_name": source_name, "version": new_version,
            }
            configs[stable_key] = stored
            by_id = _product_rows_by_id(db)
            active_names, all_names = _canonical_name_counts(by_id)
            owner_row = by_id.get(product.id)
            if owner_row and _name_key_usable(db, owner_row, active_names, all_names):
                configs[product.nome_canonico] = stored
            record = record_existing or ProductConfig(product_id=product.id)
            if record_existing is None:
                db.add(record)
            record.display_name = config.get("configured_name")
            record.manufacturer = config.get("manufacturer")
            record.category = config.get("category")
            record.subcategory = config.get("subcategory")
            from decimal import Decimal
            record.pieces_per_pack = Decimal(str(config["pieces_per_pack"])) if config.get("pieces_per_pack") is not None else None
            record.normalization_unit = config.get("normalization_unit")
            record.source_name_legacy = source_name
            record.version = new_version
        else:
            stored = {**config, "source_name": source_name, "version": new_version}
            configs[source_name] = stored
        db.merge(AppSetting(key="product_configs", value=json.dumps(configs, ensure_ascii=False)))
        audit(db, "product.configured", f"Configurato prodotto {source_name} come {config.get('configured_name')}")
        db.commit()
        if mode != "shadow":
            try:
                import_legacy_product_identity(db)
            except Exception:  # noqa: BLE001 - il JSON resta la fonte compatibile
                db.rollback()
                log.exception("Dual-write identità prodotto per product_configs non riuscito")
            if product is not None:
                record = db.get(ProductConfig, product.id)
                if record is not None:
                    by_id = _product_rows_by_id(db)
                    active_names, all_names = _canonical_name_counts(by_id)
                    owner_row = by_id.get(product.id)
                    return {
                        **config, **config_payload(record, product),
                        "identity_state": product.identity_state,
                        "identity_confirmed": product.identity_state == "confirmed",
                        "name_key_unique": bool(
                            owner_row and _name_key_usable(db, owner_row, active_names, all_names)
                        ),
                    }
        if mode == "off":
            return config
        return {
            **config, "source_name": source_name, "version": new_version,
            "name_fallback": "legacy_name", "mode": mode,
        }


@router.get("/product-tracking")
def product_tracking(db: Session = Depends(get_db)):
    if get_product_identity_mode(db) == "shadow":
        return _legacy_tracking_view(db)
    return _stable_tracking_local(db)


@router.put("/product-tracking")
def update_product_tracking(payload: dict, db: Session = Depends(get_db)):
    if "source_name" in payload and payload["source_name"] is not None and not isinstance(payload["source_name"], str):
        raise HTTPException(400, "Campo source_name non valido")
    if "enabled" in payload and payload["enabled"] is not None and not isinstance(payload["enabled"], bool):
        raise HTTPException(400, "Campo enabled non valido")
    _expected_version(payload)
    mode = get_product_identity_mode(db)
    source_name = str(payload.get("source_name") or "").strip()
    product = resolve_product_reference(
        db,
        product_id=payload.get("product_id"),
        product_uuid=payload.get("product_uuid"),
        source_name=source_name or None,
    )
    if (payload.get("product_id") not in (None, "") or payload.get("product_uuid") not in (None, "")) and product is None:
        raise HTTPException(400, "Riferimento prodotto non valido o incoerente")
    if product is not None:
        source_name = source_name or product.nome_canonico
    _reject_ambiguous_source_name(db, source_name, product, mode)
    if len(source_name) < 2:
        raise HTTPException(400, "Nome prodotto obbligatorio")
    with identity_write_lock(db, expire=True):
        if product is not None:
            product = resolve_product_reference(db, product_id=product.id, product_uuid=product.uuid)
            if product is None:
                raise HTTPException(400, "Riferimento prodotto non valido o incoerente")
        tracking = _legacy_setting_dict(db, "product_tracking")
        stable_product = product if mode != "shadow" else None
        record_existing = db.get(ProductTracking, stable_product.id) if stable_product is not None else None
        legacy_existing = tracking.get(f"product:{stable_product.uuid}") if stable_product is not None else tracking.get(source_name)
        if legacy_existing is None and stable_product is not None:
            legacy_existing = tracking.get(source_name)
        legacy_version = (
            int(legacy_existing.get("version") or 0)
            if isinstance(legacy_existing, dict) and isinstance(legacy_existing.get("version"), int)
            else 0
        )
        current_version = int(record_existing.version or 0) if record_existing is not None else legacy_version
        _check_expected_version(payload, current_version)
        # Partial senza enabled: preserva lo stato esistente.
        if "enabled" in payload and payload["enabled"] is not None:
            enabled = bool(payload["enabled"])
        elif record_existing is not None:
            enabled = bool(record_existing.enabled)
        elif isinstance(legacy_existing, dict):
            enabled = bool(legacy_existing.get("enabled"))
        elif legacy_existing is not None:
            enabled = bool(legacy_existing)
        else:
            enabled = False
        new_version = current_version + 1
        old_source = record_existing.source_name_legacy if record_existing is not None else None
        if stable_product is not None and stable_product.uuid:
            product = stable_product
            _cleanup_product_json_keys(tracking, db, product, source_name, old_source)
            stable_key = f"product:{product.uuid}"
            tracking[stable_key] = {
                "enabled": enabled,
                "product_id": product.id,
                "product_uuid": product.uuid,
                "source_name": source_name,
                "version": new_version,
            }
            by_id = _product_rows_by_id(db)
            active_names, all_names = _canonical_name_counts(by_id)
            owner_row = by_id.get(product.id)
            if enabled and owner_row and _name_key_usable(db, owner_row, active_names, all_names):
                tracking[product.nome_canonico] = True
            record = record_existing or ProductTracking(product_id=product.id)
            if record_existing is None:
                db.add(record)
            record.enabled = enabled
            record.source_name_legacy = source_name
            record.version = new_version
        else:
            tracking[source_name] = {
                "enabled": enabled, "source_name": source_name, "version": new_version,
            }
        db.merge(AppSetting(key="product_tracking", value=json.dumps(tracking, ensure_ascii=False)))
        audit(db, "product.tracking_updated", f"Monitoraggio prezzo {'attivato' if enabled else 'disattivato'} per {source_name}")
        db.commit()
        if mode != "shadow":
            try:
                import_legacy_product_identity(db)
            except Exception:  # noqa: BLE001 - il JSON resta la fonte compatibile
                db.rollback()
                log.exception("Dual-write identità prodotto per product_tracking non riuscito")
            if product is not None:
                record = db.get(ProductTracking, product.id)
                if record is not None:
                    by_id = _product_rows_by_id(db)
                    active_names, all_names = _canonical_name_counts(by_id)
                    owner_row = by_id.get(product.id)
                    return {
                        **tracking_payload(record, product),
                        "identity_state": product.identity_state,
                        "identity_confirmed": product.identity_state == "confirmed",
                        "name_key_unique": bool(
                            owner_row and _name_key_usable(db, owner_row, active_names, all_names)
                        ),
                    }
        if mode == "off":
            return {"source_name": source_name, "enabled": enabled}
        return {
            "source_name": source_name, "enabled": enabled,
            "version": new_version, "name_fallback": "legacy_name", "mode": mode,
        }


def _fix_history_pagination_metadata(detail: dict, history_limit, history_offset) -> dict:
    """limit=0: finestra vuota, totale noto, next all'offset richiesto."""
    pagination = detail.get("history_pagination")
    if not isinstance(pagination, dict) or history_limit != 0:
        return detail
    requested_offset = max(0, int(history_offset or 0))
    lists = pagination.get("lists") if isinstance(pagination.get("lists"), dict) else {}
    for meta in lists.values():
        if not isinstance(meta, dict):
            continue
        total = meta.get("total") if type(meta.get("total")) is int else 0
        meta.update({
            "limit": 0, "offset": requested_offset, "returned": 0,
            "truncated": total > 0,
            "has_more": bool(requested_offset < total),
            "has_more_known": bool(requested_offset < total),
            "has_more_unknown": False,
            "next_offset": None,
            "limit_zero": True,
            "can_progress": False,
            "offset_beyond_total": bool(
                requested_offset > total
            ),
        })
    main = lists.get("history") or {}
    pagination.update({
        "limit": 0, "offset": history_offset, "returned": 0,
        "truncated": any(
            bool(meta.get("truncated")) for meta in lists.values()
            if isinstance(meta, dict)
        ),
        "has_more": bool(main.get("has_more")),
        "has_more_known": bool(main.get("has_more")),
        "has_more_unknown": False,
        "next_offset": None,
        "limit_zero": True,
        "can_progress": False,
        "offset_beyond_total": bool(main.get("offset_beyond_total")),
    })
    return detail


@router.get("/products/{product_id}")
def product_detail(product_id: int, history_limit: int = Query(500, ge=0, le=20000), history_offset: int | None = Query(None, ge=0), db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if not product: raise HTTPException(404, "Prodotto non trovato")
    active = resolve_active_product(db, product) or product
    mode = get_product_identity_mode(db)
    # Predecessori merged inclusi: history e stats coerenti sul successore.
    related_ids = _predecessor_ids(db, active.id) | {product_id, active.id}
    from ..models import InvoiceRowPolicy
    history = db.execute(
        select(InvoiceRow, Invoice, Supplier, InvoiceRowPolicy.analysis_status)
        .select_from(InvoiceRow)
        .join(Invoice, InvoiceRow.invoice_id == Invoice.id)
        .join(Supplier, Invoice.supplier_id == Supplier.id)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .where(or_(InvoiceRow.product_id.in_(related_ids), InvoiceRowMatch.product_id.in_(related_ids)))
        .order_by(Invoice.data, InvoiceRow.id)
    ).all()
    identities = load_row_identities(db, [r.id for r, _i, _s, _a in history]) if mode != "off" else {}
    history_items = []
    seen_rows = set()
    for r, i, s, analysis_status in history:
        if r.id in seen_rows:
            continue
        seen_rows.add(r.id)
        item = {"date": i.data, "invoice_date": i.data, "supplier": s.ragione_sociale, "supplier_name": s.ragione_sociale, "supplier_id": s.id, "description": r.descrizione_originale, "supplier_code": r.codice_articolo_fornitore, "quantity": r.quantita, "price": r.prezzo_unitario, "unit_price": r.prezzo_unitario, "normalized_price": r.prezzo_normalizzato, "unit": r.unita_normalizzata, "normalized_unit": r.unita_normalizzata, "invoice": i.numero, "invoice_number": i.numero, "invoice_id": i.id, "row_id": r.id, "analysis_status": analysis_status or "product"}
        if mode != "off":
            match, matched_product = identities.get(r.id, (None, None))
            item["identity"] = row_identity_payload(mode=mode, row=r, match=match, product=matched_product, supplier=s)
            if item["analysis_status"] != "product":
                item["identity"] = {**item["identity"], "reliable": False, "would_include_in_on": False, "exclusion_reason": "analysis_status_not_product"}
            elif (
                item["identity"].get("would_include_in_on")
                and item["identity"].get("product_uuid") != active.uuid
            ):
                item["identity"] = {**item["identity"], "reliable": False, "would_include_in_on": False, "exclusion_reason": "identity_other_product", "label": "identity_other_product"}
            if active.status == "archived":
                item["identity"] = {**item["identity"], "reliable": False, "would_include_in_on": False, "exclusion_reason": "identity_archived", "state": "archived"}
        history_items.append(item)
    identity = product_identity_payloads(db, [active.id], mode=mode, include_aliases=True).get(active.id)
    if active.status == "archived" and isinstance(identity, dict):
        identity = {**identity, "state": "archived", "archived": True}
    by_id = _product_rows_by_id(db)
    active_names, all_names = _canonical_name_counts(by_id)
    canonical_ambiguous = len(all_names.get(normalize_text(active.nome_canonico or ""), set())) > 1
    if isinstance(identity, dict):
        identity = {**identity, "canonical_name_ambiguous": canonical_ambiguous}
    stats = _local_identity_stats(db, [active.id]).get(active.id) if mode == "on" else None
    stats_preview = _local_identity_stats(db, [active.id]).get(active.id) if mode == "shadow" else None
    history_reliable = [
        item for item in history_items
        if (item.get("identity") or {}).get("reliable") and item.get("analysis_status") == "product"
    ]
    history_would_include = [
        item for item in history_items
        if (item.get("identity") or {}).get("would_include_in_on")
        and item.get("analysis_status") == "product"
    ]
    reliable_ids = {item["row_id"] for item in history_reliable}
    would_ids = {item["row_id"] for item in history_would_include}
    history_excluded = [
        item for item in history_items
        if mode == "on" and item["row_id"] not in reliable_ids
    ]
    history_excluded_preview = [
        item for item in history_items
        if mode == "shadow" and item["row_id"] not in would_ids
    ]
    excluded_reasons: dict[str, int] = {}
    for item in history_excluded or history_excluded_preview:
        reason = str((item.get("identity") or {}).get("exclusion_reason") or "identity_unknown")
        excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
    from ..supplier_orders import paginate_history_detail
    return _fix_history_pagination_metadata(paginate_history_detail({
        "product": ProductOut.model_validate(active),
        "product_status": active.status,
        "canonical_name_ambiguous": canonical_ambiguous,
        "requested_product_id": product_id,
        "requested_status": product.status,
        "resolved_from_merged": product.id != active.id,
        "related_product_ids": sorted(related_ids),
        "identity": identity,
        "aliases": (identity or {}).get("aliases", []),
        "aliases_total": (identity or {}).get("aliases_total"),
        "aliases_truncated": (identity or {}).get("aliases_truncated"),
        "history": history_items,
        "history_total": len(history_items),
        "history_reliable": history_reliable,
        "history_would_include": history_would_include,
        "history_excluded": history_excluded,
        "history_excluded_preview": history_excluded_preview,
        "history_excluded_count": len(history_excluded),
        "history_excluded_preview_count": len(history_excluded_preview),
        "history_excluded_reasons": dict(sorted(
            excluded_reasons.items(), key=lambda item: (-item[1], item[0])
        )[:50]),
        "history_excluded_are_preview": mode == "shadow",
        "stats": stats,
        "stats_preview": stats_preview,
        "stats_excluded_reason": (stats or {}).get("stats_excluded_reason") if mode == "on" else None,
    }, history_limit, history_offset), history_limit, history_offset)


@router.get("/products/{product_id}/economic-card")
def product_economic_card(product_id: int, db: Session = Depends(get_db)):
    """Scheda prodotto economica locale (slice 5 «Nomi e valori»).

    Sola lettura: fornitori, ultimo prezzo, copertura del prezzo
    normalizzato e serie dei soli cambi prezzo, con confronti solo tra
    gruppi omogenei dichiarati. Per le voci non-prodotto risponde
    ``available: false`` con il motivo (restano nella scheda fornitore).
    """
    card = build_product_economic_card(db, product_id)
    if card is None:
        raise HTTPException(404, "Prodotto non trovato")
    return card


@router.get("/invoices")
def invoices(q: str = "", year: int | None = None, supplier_id: int | None = None, skip: int = 0, limit: int = Query(50, le=200), db: Session = Depends(get_db)):
    stmt = select(Invoice).options(selectinload(Invoice.supplier), selectinload(Invoice.rows))
    if q: stmt = stmt.join(Supplier).where((Invoice.numero.ilike(like_contains_pattern(q), escape="\\")) | (Supplier.ragione_sociale.ilike(like_contains_pattern(q), escape="\\")))
    if year: stmt = stmt.where(func.strftime("%Y", Invoice.data) == str(year))
    if supplier_id: stmt = stmt.where(Invoice.supplier_id == supplier_id)
    return [serialize_invoice(i) for i in db.scalars(stmt.order_by(Invoice.data.desc()).offset(skip).limit(limit)).unique().all()]



def _require_invoice_import_allowed(db: Session) -> None:
    """D10: import/creazione fatture solo sul PC amministrazione.

    Un PC designato ``consultation`` (wizard bootstrap C5) riceve 403
    dichiarato su import XML e creazione manuale; la consultazione
    resta libera. Senza designazione vale il comportamento storico.
    """
    from ..identity_bootstrap import require_invoice_import_allowed
    try:
        require_invoice_import_allowed(db)
    except ValueError as error:
        raise HTTPException(403, {"code": str(error), "message": "Importazione fatture riservata al PC amministrazione; questo PC è in sola consultazione."}) from error

@router.post("/invoices")
def add_invoice(payload: InvoiceIn, force: bool = False, db: Session = Depends(get_db)):
    _require_invoice_import_allowed(db)
    if db.get(Supplier, payload.supplier_id) is None:
        raise HTTPException(422, "Fornitore inesistente: controlla il fornitore selezionato")
    duplicates = duplicate_candidates(db, payload.hash_file, payload.numero, payload.data, payload.supplier_id, payload.totale)
    if duplicates and not force: raise HTTPException(409, {"message": "Possibile duplicato", "matches": [x.id for x in duplicates]})
    return {"id": create_invoice(db, payload).id}


@router.get("/invoices/{invoice_id}")
def invoice_detail(invoice_id: int, db: Session = Depends(get_db)):
    inv = db.scalar(select(Invoice).options(selectinload(Invoice.supplier), selectinload(Invoice.rows).selectinload(InvoiceRow.product)).where(Invoice.id == invoice_id))
    if not inv: raise HTTPException(404, "Fattura non trovata")
    return {**serialize_invoice(inv), "testo_estratto": inv.testo_estratto, "rows": [{"id": r.id, "descrizione_originale": r.descrizione_originale, "descrizione_normalizzata": r.descrizione_normalizzata, "codice_articolo_fornitore": r.codice_articolo_fornitore, "codice_articolo_normalizzato": r.codice_articolo_normalizzato, "product": r.product.nome_canonico if r.product else None, "quantita": float(r.quantita), "unita_originale": r.unita_originale, "unita_normalizzata": r.unita_normalizzata, "prezzo_unitario": float(r.prezzo_unitario), "prezzo_normalizzato": float(r.prezzo_normalizzato) if r.prezzo_normalizzato else None, "totale_riga": float(r.totale_riga), "aliquota_iva": float(r.aliquota_iva) if r.aliquota_iva else None, "confidence": float(r.confidence)} for r in inv.rows]}


ALLOWED = {".pdf", ".xml", ".jpg", ".jpeg", ".png", ".csv"}


@router.post("/imports/preview")
async def import_preview(file: UploadFile = File(...), db: Session = Depends(get_db)):
    _require_invoice_import_allowed(db)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED: raise HTTPException(415, "Formato file non supportato")
    content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    if len(content) > settings.max_upload_mb * 1024 * 1024: raise HTTPException(413, "File troppo grande")
    digest = hashlib.sha256(content).hexdigest(); safe_name = f"{secrets.token_hex(12)}{suffix}"
    path = settings.data_dir / "uploads" / safe_name; path.write_bytes(content)
    job = ImportJob(filename=Path(file.filename or "documento").name, stored_path=str(path), file_hash=digest, status="preview")
    db.add(job); db.flush()
    try: preview = parse_document(path)
    except Exception as exc:
        job.status = "error"; job.error = str(exc); audit(db, "import.error", str(exc), "error"); db.commit(); raise HTTPException(422, str(exc))
    matches = duplicate_candidates(db, file_hash=digest)
    preview.update({"job_id": job.id, "file_hash": digest, "stored_path": str(path), "duplicate_matches": [i.id for i in matches]})
    job.payload_json = json.dumps(preview, ensure_ascii=False); audit(db, "import.preview", f"Anteprima creata per {job.filename}"); db.commit(); return preview


@router.post("/imports/{job_id}/confirm")
def import_confirm(job_id: int, payload: dict | None = None, force: bool = False, db: Session = Depends(get_db)):
    _require_invoice_import_allowed(db)
    job = db.get(ImportJob, job_id)
    if not job or not job.payload_json: raise HTTPException(404, "Anteprima non trovata")
    if job.status == "completed": raise HTTPException(409, "Importazione già confermata")
    preview = json.loads(job.payload_json)
    if payload:
        preview["supplier"].update(payload.get("supplier", {})); preview["invoice"].update(payload.get("invoice", {}))
        if payload.get("rows") is not None: preview["rows"] = payload["rows"]
    # File multi-documento FatturaPA: la preview dichiara tutti i documenti
    # in `documents` e la conferma li importa tutti come fatture distinte
    # (le modifiche da payload valgono per il primo, quello in anteprima).
    documents = preview.get("documents") or [{"supplier": preview["supplier"], "invoice": preview["invoice"], "rows": preview.get("rows", [])}]
    if payload:
        documents[0] = {"supplier": preview["supplier"], "invoice": preview["invoice"], "rows": preview.get("rows", [])}
    # Validazione completa PRIMA di creare fornitore/fatture: dati corretti
    # a mano invalidi → 422 comprensibile e nessun record parziale (prima
    # la costruzione esplodeva in 500 dopo aver già creato il fornitore).
    try:
        invoice_payloads = build_invoice_payloads(
            documents, supplier_id=0, file_originale=job.filename,
            hash_file=job.file_hash, testo_estratto=preview.get("extracted_text"),
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    supplier_data = preview["supplier"]
    supplier = None
    if supplier_data.get("partita_iva"):
        supplier = db.scalar(select(Supplier).where(Supplier.partita_iva == supplier_data["partita_iva"]))
    if not supplier:
        supplier = db.scalar(select(Supplier).where(Supplier.ragione_sociale == supplier_data["ragione_sociale"]))
    if not supplier:
        supplier = Supplier(**{k:v for k,v in supplier_data.items() if k in {"ragione_sociale","partita_iva","codice_fiscale","indirizzo","email","telefono","note"}}); db.add(supplier); db.flush()
    for candidate in invoice_payloads:
        candidate.supplier_id = supplier.id
    if not force:
        # Duplicati controllati PRIMA di creare qualsiasi fattura.
        hash_matches = duplicate_candidates(db, file_hash=job.file_hash)
        if hash_matches: raise HTTPException(409, {"message":"Possibile duplicato","matches":[x.id for x in hash_matches]})
        for candidate in invoice_payloads:
            identity_matches = duplicate_candidates(db, numero=candidate.numero, data=candidate.data, supplier_id=supplier.id, totale=candidate.totale)
            if identity_matches: raise HTTPException(409, {"message":"Possibile duplicato","matches":[x.id for x in identity_matches]})
    invoice_ids = []
    for candidate in invoice_payloads:
        invoice = create_invoice(db, candidate); invoice_ids.append(invoice.id)
        audit(db, "import.completed", f"Importata fattura {invoice.numero}", entity_type="invoice", entity_id=invoice.id)
    job.status = "completed"; db.commit()
    return {"ok": True, "invoice_id": invoice_ids[0], "invoice_ids": invoice_ids, "documents_imported": len(invoice_ids)}


@router.get("/search")
def search(q: str, limit: int = Query(20, le=100), db: Session = Depends(get_db)): return {"query": q, "results": search_records(db, q, limit)}


@router.post("/ai/ask")
async def ask(payload: dict, db: Session = Depends(get_db)):
    question = str(payload.get("question", "")).strip()
    if not question: raise HTTPException(422, "Domanda vuota")
    # Sonda a 21: se il perimetro supera le 20 righe mostrate, il
    # troncamento va dichiarato (prima era silenzioso, contratto Ask #172).
    records = search_records(db, question, 21)
    truncated = len(records) > 20
    return await answer_with_ollama(question, records[:20], db, truncated=truncated)


@router.get("/ollama/status")
async def ollama(db: Session = Depends(get_db)):
    return await ollama_status(db)


def detect_anomalies(db: Session):
    anomalies = []
    for inv in db.scalars(select(Invoice).options(selectinload(Invoice.rows), selectinload(Invoice.supplier)).order_by(Invoice.data.desc()).limit(200)).all():
        row_total = sum(float(r.totale_riga) for r in inv.rows)
        if inv.rows and abs(row_total - float(inv.imponibile)) > .05:
            anomalies.append({"id": f"total-{inv.id}", "severity": "high", "title": "Totale righe incoerente", "description": f"Fattura {inv.numero}: righe € {row_total:.2f}, imponibile € {float(inv.imponibile):.2f}", "invoice_id": inv.id})
        for r in inv.rows:
            if float(r.confidence) < .6: anomalies.append({"id": f"confidence-{r.id}", "severity": "medium", "title": "Campo da verificare", "description": r.descrizione_originale, "invoice_id": inv.id})
    return anomalies


@router.get("/anomalies")
def anomalies(db: Session = Depends(get_db)): return detect_anomalies(db)


@router.get("/history")
async def history(db: Session = Depends(get_db)):
    # The central cache is the shared source of truth used by Dashboard and
    # the invoice archive. Keep Storico consistent with it as well.
    central = list(db.scalars(select(CentralInvoiceCache)).all())
    if central:
        grouped: dict[str, dict] = {}
        for record in central:
            total = float(record.total or 0)
            if total < 0:  # credit notes are not spend
                continue
            year = record.invoice_date.strftime("%Y")
            item = grouped.setdefault(year, {"year": year, "invoices": 0, "total": 0.0, "suppliers": set()})
            item["invoices"] += 1
            item["total"] += total
            item["suppliers"].add(record.supplier_name)
        return [{**item, "total": round(item["total"], 2), "suppliers": len(item["suppliers"])} for item in sorted(grouped.values(), key=lambda x: x["year"], reverse=True)]
    rows = db.execute(select(func.strftime("%Y", Invoice.data), func.count(Invoice.id), func.sum(Invoice.totale), func.count(func.distinct(Invoice.supplier_id))).where(Invoice.totale >= 0).group_by(func.strftime("%Y", Invoice.data)).order_by(func.strftime("%Y", Invoice.data).desc())).all()
    return [{"year": y, "invoices": c, "total": float(t or 0), "suppliers": s} for y, c, t, s in rows]


@router.get("/logs")
def logs(limit: int = Query(100, le=500), db: Session = Depends(get_db)): return db.scalars(select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)).all()


@router.get("/logs/launcher")
def launcher_logs(limit: int = Query(200, le=1000)):
    """Tail del log desktop, senza esporre il percorso interno all'interfaccia."""
    path = settings.data_dir / "logs" / "launcher.log"
    if not path.exists():
        return {"available": False, "lines": []}
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"available": True, "lines": lines[-limit:]}


@router.get("/settings")
def get_settings(db: Session = Depends(get_db)):
    stored = {x.key: x.value for x in db.scalars(select(AppSetting)).all()}
    return {
        "ollama_url": stored.get("ollama_url", settings.ollama_url),
        "chat_model_fast": stored.get("chat_model_fast", settings.chat_model_fast),
        "chat_model": stored.get("chat_model", settings.chat_model),
        "embedding_model": stored.get("embedding_model", settings.embedding_model),
        "ai_layer_policy": stored.get("ai_layer_policy", settings.ai_layer_policy),
        "max_upload_mb": settings.max_upload_mb,
    }


@router.put("/settings")
def put_settings(payload: dict, db: Session = Depends(get_db)):
    allowed = {"ollama_url", "chat_model_fast", "chat_model", "embedding_model", "ai_layer_policy", "theme"}
    for key, value in payload.items():
        if key in allowed:
            if key == "ai_layer_policy" and str(value) not in {"fast_first", "fast_only", "quality"}:
                raise HTTPException(422, "Policy IA non valida")
            db.merge(AppSetting(key=key, value=str(value)))
    audit(db, "settings.updated", "Impostazioni aggiornate"); db.commit(); return {"ok": True}


@router.post("/backups")
def backup(db: Session = Depends(get_db)):
    path = create_backup(); audit(db, "backup.created", f"Backup creato: {path.name}"); db.commit(); return {"filename": path.name, "path": str(path)}


@router.get("/backups/{filename}")
def download_backup(filename: str):
    safe = Path(filename).name; path = settings.data_dir / "backups" / safe
    if not path.exists(): raise HTTPException(404, "Backup non trovato")
    return FileResponse(path, filename=safe)


@router.get("/reports/spending.csv")
def spending_csv(db: Session = Depends(get_db)):
    from fastapi.responses import Response
    # Totali fattura mensili: identità prodotto non li filtra in nessun
    # modo (off/shadow/on stesso numero), dichiarato nelle colonne.
    mode = get_product_identity_mode(db)
    rows = db.execute(
        select(func.strftime("%Y-%m", Invoice.data), func.sum(Invoice.totale))
        .group_by(func.strftime("%Y-%m", Invoice.data))
        .order_by(func.strftime("%Y-%m", Invoice.data))
    ).all()
    body = "mese;totale;identity_mode;identity_basis\n" + "\n".join(
        f"{m};{float(v or 0):.2f};{mode};invoice_totals_not_identity_filtered"
        for m, v in rows
    )
    return Response(body, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=spesa-mensile.csv"})

