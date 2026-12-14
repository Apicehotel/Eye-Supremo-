import re
from collections import deque
from types import SimpleNamespace
from rapidfuzz import fuzz
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import Session
from .models import Invoice, InvoiceRow, InvoiceRowMatch, InvoiceRowPolicy, Product, Supplier
from .normalization import normalize_text
from .product_identity import get_product_identity_mode
from .product_identity_integration import (
    finite_float,
    identity_search_candidates,
    identity_mode_semantics,
    load_row_identities,
    row_identity_payload,
)
from .eye_services import role_exclusions, row_visible_to_role
from .product_taxonomy import (
    QUESTION_FILLERS,
    extract_product_query,
    product_stem,
    search_terms,
    supplier_breakdown,
)

STOPWORDS = set(QUESTION_FILLERS) | {
    "quanto", "quale", "quali", "cosa", "come", "ho", "hai", "abbiamo", "speso", "pagato",
    "nel", "nella", "negli", "da", "di", "il", "la", "le", "i", "un", "una", "fammi",
    "vedere", "mostra", "per",
}


def _diversify_by_supplier(records: list[dict], *, supplier_key: str = "supplier") -> list[dict]:
    """Interleave per fornitore in O(n), senza pop(0) quadratico."""
    buckets: dict[str, deque] = {}
    order: list[str] = []
    for row in records:
        key = str(row.get(supplier_key) or "—")
        if key not in buckets:
            buckets[key] = deque()
            order.append(key)
        buckets[key].append(row)
    out: list[dict] = []
    remaining = len(records)
    while remaining:
        for key in order:
            bucket = buckets[key]
            if bucket:
                out.append(bucket.popleft())
                remaining -= 1
    return out


IDENTITY_CANDIDATE_LIMIT = 50
IDENTITY_CANDIDATE_ROWS_LIMIT = 1000


def _search_reason(candidate_reason: str, identity: dict, candidate_product_id: int | None = None) -> str:
    """Reason per riga: alias/codice esatti solo se il match è quel prodotto.

    Match confermato/automatico verso un altro prodotto, rifiutato,
    conflitto o ignoto restano dichiarati come tali, mai ``*_exact``.
    """
    state = str(identity.get("state") or "unknown")
    matched_product_id = identity.get("product_id")
    if (
        candidate_product_id is not None
        and matched_product_id is not None
        and int(matched_product_id) != int(candidate_product_id)
        and state in {"confirmed", "auto_high", "suggested"}
    ):
        prefix = (
            "supplier_code" if candidate_reason.startswith("supplier_code")
            else "alias" if candidate_reason.startswith("alias")
            else "canonical_name"
        )
        return f"{prefix}_other_product"
    if candidate_reason.startswith("supplier_code"):
        if state == "confirmed":
            return "supplier_code_exact"
        if state == "auto_high":
            return "supplier_code_auto_high"
        if state == "suggested":
            return "supplier_code_suggested"
        if state in {"rejected", "conflict"}:
            return f"supplier_code_{state}"
        return "supplier_code_unverified"
    if candidate_reason.startswith("alias"):
        if state == "confirmed":
            return candidate_reason
        if state == "auto_high":
            return "alias_auto_high"
        if state == "suggested":
            return "alias_suggested"
        if state in {"rejected", "conflict"}:
            return f"alias_{state}"
        return "alias_unverified"
    if candidate_reason.startswith("canonical_name"):
        if state in {"confirmed", "auto_high"}:
            return candidate_reason
        if state == "suggested":
            return "canonical_name_suggested"
        if state in {"rejected", "conflict"}:
            return f"canonical_name_{state}"
        return "canonical_name_unverified"
    return candidate_reason


def ensure_fts5(engine) -> bool:
    ddl = [
        "CREATE VIRTUAL TABLE IF NOT EXISTS invoice_rows_fts USING fts5(descrizione_originale, descrizione_normalizzata, content='invoice_rows', content_rowid='id', tokenize='unicode61 remove_diacritics 2', prefix='2 3 4')",
        "CREATE TRIGGER IF NOT EXISTS invoice_rows_ai AFTER INSERT ON invoice_rows BEGIN INSERT INTO invoice_rows_fts(rowid,descrizione_originale,descrizione_normalizzata) VALUES(new.id,new.descrizione_originale,new.descrizione_normalizzata); END",
        "CREATE TRIGGER IF NOT EXISTS invoice_rows_ad AFTER DELETE ON invoice_rows BEGIN INSERT INTO invoice_rows_fts(invoice_rows_fts,rowid,descrizione_originale,descrizione_normalizzata) VALUES('delete',old.id,old.descrizione_originale,old.descrizione_normalizzata); END",
        "CREATE TRIGGER IF NOT EXISTS invoice_rows_au AFTER UPDATE ON invoice_rows BEGIN INSERT INTO invoice_rows_fts(invoice_rows_fts,rowid,descrizione_originale,descrizione_normalizzata) VALUES('delete',old.id,old.descrizione_originale,old.descrizione_normalizzata); INSERT INTO invoice_rows_fts(rowid,descrizione_originale,descrizione_normalizzata) VALUES(new.id,new.descrizione_originale,new.descrizione_normalizzata); END",
        "CREATE VIRTUAL TABLE IF NOT EXISTS reviews_fts USING fts5(text, content='reviews', content_rowid='id', tokenize='unicode61 remove_diacritics 2', prefix='2 3 4')",
        "CREATE TRIGGER IF NOT EXISTS reviews_ai AFTER INSERT ON reviews BEGIN INSERT INTO reviews_fts(rowid,text) VALUES(new.id,new.text); END",
        "CREATE TRIGGER IF NOT EXISTS reviews_ad AFTER DELETE ON reviews BEGIN INSERT INTO reviews_fts(reviews_fts,rowid,text) VALUES('delete',old.id,old.text); END",
        "CREATE TRIGGER IF NOT EXISTS reviews_au AFTER UPDATE ON reviews BEGIN INSERT INTO reviews_fts(reviews_fts,rowid,text) VALUES('delete',old.id,old.text); INSERT INTO reviews_fts(rowid,text) VALUES(new.id,new.text); END",
    ]
    try:
        with engine.begin() as conn:
            for sql in ddl:
                conn.exec_driver_sql(sql)
            conn.exec_driver_sql("INSERT INTO invoice_rows_fts(invoice_rows_fts) VALUES('rebuild')")
            conn.exec_driver_sql("INSERT INTO reviews_fts(reviews_fts) VALUES('rebuild')")
        return True
    except Exception:
        return False


def _clean_query(query: str) -> tuple[str, str | None]:
    """Ritorna (needle prodotto, anno opzionale) per la ricerca su tutto l'indice."""
    year_match = re.search(r"\b(19|20)\d{2}\b", normalize_text(query))
    year = year_match.group(0) if year_match else None
    needle = extract_product_query(query)
    if year and year in needle.split():
        needle = " ".join(t for t in needle.split() if t != year).strip()
    if not needle:
        normalized = normalize_text(query)
        if year:
            normalized = normalized.replace(year, " ")
        terms = [w for w in normalized.split() if w not in STOPWORDS and len(w) >= 3]
        needle = " ".join(terms).strip()
    return needle, year


def _fts_match_expr(needle: str) -> str | None:
    """Espressione FTS: varianti prodotto in OR. Nessun LIMIT implicito."""
    if not needle:
        return None
    variants = [normalize_text(t) for t in search_terms(needle)]
    variants = [v for v in dict.fromkeys(variants + [needle]) if v]
    or_parts: list[str] = []
    for variant in variants:
        tokens = [re.sub(r"[^\w]", "", x) for x in variant.split() if x]
        tokens = [x for x in tokens if x and len(x) > 1]
        if not tokens:
            continue
        and_match = " ".join([f'"{t}"*' for t in tokens])
        or_parts.append(f"({and_match})" if len(tokens) > 1 else and_match)
    if not or_parts:
        return None
    return " OR ".join(or_parts)


def _base_stmt():
    """Colonne leggere per token comuni: niente ORM completi per riga."""
    return (
        select(
            InvoiceRow.id, InvoiceRow.invoice_id, InvoiceRow.product_id,
            InvoiceRow.descrizione_originale, InvoiceRow.descrizione_normalizzata,
            InvoiceRow.codice_articolo_fornitore, InvoiceRow.codice_articolo_normalizzato,
            InvoiceRow.quantita, InvoiceRow.prezzo_unitario, InvoiceRow.totale_riga,
            InvoiceRow.prezzo_normalizzato, InvoiceRow.unita_normalizzata,
            Invoice.id, Invoice.numero, Invoice.data,
            Supplier.id, Supplier.ragione_sociale,
            InvoiceRowPolicy.analysis_status,
            Product.id, Product.nome_canonico, Product.categoria,
        )
        .select_from(InvoiceRow)
        .join(Invoice, InvoiceRow.invoice_id == Invoice.id)
        .join(Supplier, Invoice.supplier_id == Supplier.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(Product, Product.id == InvoiceRow.product_id)
    )


def _record_tuple(values):
    (
        row_id, invoice_id, product_id, description, normalized_description,
        supplier_code, supplier_code_normalized, quantity, unit_price, row_total,
        normalized_price, unit, inv_id, invoice_number, invoice_date,
        supplier_id, supplier_name, analysis_status,
        linked_product_id, canonical_name, category,
    ) = values
    row = SimpleNamespace(
        id=row_id, invoice_id=invoice_id, product_id=product_id,
        descrizione_originale=description, descrizione_normalizzata=normalized_description,
        codice_articolo_fornitore=supplier_code,
        codice_articolo_normalizzato=supplier_code_normalized,
        quantita=quantity, prezzo_unitario=unit_price, totale_riga=row_total,
        prezzo_normalizzato=normalized_price, unita_normalizzata=unit,
        policy=SimpleNamespace(analysis_status=analysis_status) if analysis_status is not None else None,
        product=SimpleNamespace(
            id=linked_product_id, nome_canonico=canonical_name, categoria=category
        ) if linked_product_id is not None else None,
    )
    invoice = SimpleNamespace(id=inv_id, numero=invoice_number, data=invoice_date)
    supplier = SimpleNamespace(id=supplier_id, ragione_sociale=supplier_name)
    return row, invoice, supplier


def _serialize_row(row: InvoiceRow, inv: Invoice, supplier: Supplier, identity: dict | None = None) -> dict:
    result = {
        "row_id": row.id,
        "invoice_id": inv.id,
        "invoice": inv.numero,
        "date": inv.data.isoformat(),
        "supplier": supplier.ragione_sociale,
        "description": row.descrizione_originale,
        "quantity": float(row.quantita),
        "unit_price": float(row.prezzo_unitario),
        "row_total": float(row.totale_riga),
        "normalized_price": float(row.prezzo_normalizzato) if row.prezzo_normalizzato is not None else None,
        "unit": row.unita_normalizzata,
        "analysis_status": row.policy.analysis_status if row.policy else "product",
    }
    result["source"] = "local"
    if identity is not None:
        result.update({
            "identity_source": "local_authoritative",
            "supplier_id": supplier.id,
            "supplier_code": row.codice_articolo_fornitore,
            "product_id": identity.get("product_id"),
            "product_uuid": identity.get("product_uuid"),
            "identity": identity,
        })
    return result


def _product_match_clauses(needle: str):
    """Clausole OR: varianti alias + stem substring (minibomboloni), non solo FTS prefix."""
    fields = (
        InvoiceRow.descrizione_originale,
        InvoiceRow.descrizione_normalizzata,
    )
    clauses = []
    for term in search_terms(needle):
        tokens = normalize_text(term).split()
        if not tokens:
            continue
        # Per alias multi-parola («mini bomboloni») basta che i token prodotto
        # compaiano nella descrizione; il fornitore non deve entrarci in AND.
        clauses.append(and_(*[or_(*[field.ilike(f"%{token}%") for field in fields]) for token in tokens]))
    stem = product_stem(needle)
    if stem and len(stem) >= 6:
        # «bombolon» matcha bomboloni/minibomboloni, non bombola/bombole.
        clauses.append(
            or_(
                InvoiceRow.descrizione_originale.ilike(f"%{stem}%"),
                InvoiceRow.descrizione_normalizzata.ilike(f"%{stem}%"),
            )
        )
    if not clauses and needle:
        pattern = f"%{needle}%"
        clauses.append(
            or_(
                InvoiceRow.descrizione_originale.ilike(pattern),
                InvoiceRow.descrizione_normalizzata.ilike(pattern),
                Supplier.ragione_sociale.ilike(pattern),
            )
        )
    return clauses


def _identity_candidate_rows(db: Session, query: str, year: str | None):
    """Righe aggiuntive in modalità on da alias/nome/codice fornitore.

    Ricerca per codice: solo righe con quel codice e ambito fornitore
    dell'alias; una riga rifiutata/conflitto non viene presentata come
    ``supplier_code_exact``. La ragione è calcolata per riga/alias/fornitore,
    non per solo prodotto.
    """
    candidates = identity_search_candidates(db, query, limit=IDENTITY_CANDIDATE_LIMIT)
    if not candidates:
        return [], {}, {
            "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
            "identity_candidates_returned": 0,
            "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
            "identity_candidate_rows_fetched": 0,
            "identity_candidate_rows_truncated": False,
        }
    clauses = []
    for candidate in candidates:
        alias = candidate.get("alias")
        reason = candidate["reason"]
        match_clause = InvoiceRow.id.in_(
            select(InvoiceRowMatch.invoice_row_id).where(
                InvoiceRowMatch.product_id == candidate["product_id"],
                InvoiceRowMatch.status.in_(("confirmed", "auto_high", "suggested", "rejected", "conflict")),
            )
        )
        if reason in {"supplier_code_exact", "supplier_code_suggested"} and alias is not None:
            code_clause = InvoiceRow.codice_articolo_normalizzato == alias.supplier_code_normalized
            if alias.supplier_id:
                clauses.append(and_(Invoice.supplier_id == alias.supplier_id, code_clause))
            else:
                # Codice senza fornitore: serve anche match al prodotto, mai
                # unione libera tra fornitori con lo stesso codice.
                clauses.append(and_(code_clause, match_clause))
            continue
        if alias is not None and alias.scope == "supplier" and alias.supplier_id:
            supplier_clauses = [match_clause]
            if alias.normalized:
                supplier_clauses.append(InvoiceRow.descrizione_normalizzata == alias.normalized)
            clauses.append(and_(Invoice.supplier_id == alias.supplier_id, or_(*supplier_clauses)))
            continue
        clauses.append(match_clause)
        if alias is not None and alias.normalized and alias.scope == "global":
            clauses.append(InvoiceRow.descrizione_normalizzata == alias.normalized)
    stmt = _base_stmt().where(or_(*clauses))
    if year:
        stmt = stmt.where(text("strftime('%Y', invoices.data) = :year")).params(year=year)
    # Tetto reale alle righe aggiunte dall'identità (la ricerca legacy resta
    # quella dichiarata full-archive).
    fetched = db.execute(
        stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())
        .limit(IDENTITY_CANDIDATE_ROWS_LIMIT + 1)
    ).all()
    rows_truncated = len(fetched) > IDENTITY_CANDIDATE_ROWS_LIMIT
    rows = [_record_tuple(values) for values in fetched[:IDENTITY_CANDIDATE_ROWS_LIMIT]]
    matches = {
        match.invoice_row_id: match
        for match in db.scalars(
            select(InvoiceRowMatch).where(
                InvoiceRowMatch.invoice_row_id.in_([row.id for row, _inv, _supplier in rows] or [0])
            )
        ).all()
    }
    reasons: dict[int, dict] = {}
    for row, _inv, supplier in rows:
        match = matches.get(row.id)
        best = None
        for candidate in candidates:
            alias = candidate.get("alias")
            reason = candidate["reason"]
            if reason in {"supplier_code_exact", "supplier_code_suggested"}:
                if alias is None or row.codice_articolo_normalizzato != alias.supplier_code_normalized:
                    continue
                if alias.supplier_id and supplier.id != alias.supplier_id:
                    continue
                if not alias.supplier_id and not (
                    match is not None and match.product_id == candidate["product_id"]
                    and match.status in {"confirmed", "auto_high", "suggested", "rejected", "conflict"}
                ):
                    continue
                # rejected/conflict restano visibili e dichiarati dal reason,
                # mai presentati come supplier_code_exact.
            elif alias is not None and alias.scope == "supplier" and alias.supplier_id:
                if supplier.id != alias.supplier_id:
                    continue
                if not (
                    (match is not None and match.product_id == candidate["product_id"] and match.status in {"confirmed", "auto_high", "suggested", "rejected", "conflict"})
                    or row.descrizione_normalizzata == alias.normalized
                ):
                    continue
            else:
                if not (
                    (match is not None and match.product_id == candidate["product_id"] and match.status in {"confirmed", "auto_high", "suggested", "rejected", "conflict"})
                    or (alias is not None and row.descrizione_normalizzata == alias.normalized)
                    or (alias is None and match is not None and match.product_id == candidate["product_id"])
                ):
                    continue
            if best is None or candidate["rank"] < best["rank"]:
                best = candidate
        if best is not None:
            reasons[row.id] = best
    kept = [(row, inv, supplier) for row, inv, supplier in rows if row.id in reasons]
    return kept, reasons, {
        "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
        "identity_candidates_returned": len(candidates),
        "identity_candidates_truncated": len(candidates) >= IDENTITY_CANDIDATE_LIMIT,
        "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
        "identity_candidate_rows_fetched": len(rows),
        "identity_candidate_rows_returned": len(kept),
        "identity_candidate_rows_truncated": rows_truncated,
    }


def _collect_all_matches_with_meta(
    db: Session,
    query: str,
    role_name: str = "developer",
) -> tuple[list[dict], dict]:
    """Restituisce TUTTE le righe pertinenti nell'archivio. Nessun tetto artificiale."""
    needle, year = _clean_query(query)
    stmt = _base_stmt()
    match = _fts_match_expr(needle)
    product_clauses = _product_match_clauses(needle) if needle else []
    filters = []
    fts_clause = None
    if match:
        fts_clause = text(
            "invoice_rows.id IN ("
            "SELECT rowid FROM invoice_rows_fts "
            "WHERE invoice_rows_fts MATCH :fts_match"
            ")"
        )
        filters.append(fts_clause)
    filters.extend(product_clauses)
    if filters:
        # FTS OR ILIKE/stem: così «minibomboloni» non resta fuori dal prefix FTS.
        stmt = stmt.where(or_(*filters))
    if fts_clause is not None and match:
        stmt = stmt.params(fts_match=match)
    if year:
        stmt = stmt.where(text("strftime('%Y', invoices.data) = :year")).params(year=year)

    # Nessun .limit(): tutte le fatture/righe che matchano.
    try:
        rows = [_record_tuple(values) for values in db.execute(
            stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())
        ).all()]
    except Exception:
        # FTS assente/corrotto: riprova solo con ILIKE/stem.
        db.rollback()
        stmt = _base_stmt()
        if product_clauses:
            stmt = stmt.where(or_(*product_clauses))
        if year:
            stmt = stmt.where(text("strftime('%Y', invoices.data) = :year")).params(year=year)
        rows = [_record_tuple(values) for values in db.execute(
            stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())
        ).all()]

    if needle and not rows:
        # Fallback fuzzy su TUTTE le righe che contengono almeno un token prodotto.
        tokens = [t for t in normalize_text(needle).split() if len(t) >= 3]
        stem = product_stem(needle)
        candidate_stmt = _base_stmt().order_by(Invoice.data.desc(), InvoiceRow.id.desc())
        fuzzy_bits = []
        if tokens:
            fuzzy_bits.append(
                or_(*[
                    or_(
                        InvoiceRow.descrizione_originale.ilike(f"%{t}%"),
                        InvoiceRow.descrizione_normalizzata.ilike(f"%{t}%"),
                    )
                    for t in tokens
                ])
            )
        if stem and len(stem) >= 6:
            fuzzy_bits.append(
                or_(
                    InvoiceRow.descrizione_originale.ilike(f"%{stem}%"),
                    InvoiceRow.descrizione_normalizzata.ilike(f"%{stem}%"),
                )
            )
        if fuzzy_bits:
            candidate_stmt = candidate_stmt.where(or_(*fuzzy_bits))
        if year:
            candidate_stmt = candidate_stmt.where(text("strftime('%Y', invoices.data) = :year")).params(year=year)
        candidates = [_record_tuple(values) for values in db.execute(candidate_stmt).all()]
        ranked = [
            (fuzz.WRatio(needle, normalize_text(r.descrizione_originale)), (r, i, s))
            for r, i, s in candidates
        ]
        rows = [x for score, x in sorted(ranked, key=lambda z: z[0], reverse=True) if score >= 55]

    mode = get_product_identity_mode(db)
    candidate_reasons: dict[int, dict] = {}
    identity_meta = {
        "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
        "identity_candidates_returned": 0,
        "identity_candidates_truncated": False,
        "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
        "identity_candidate_rows_fetched": 0,
        "identity_candidate_rows_returned": 0,
        "identity_candidate_rows_truncated": False,
        "identity_rows_added": 0,
    }
    if mode == "on":
        identity_rows, candidate_reasons, identity_meta = _identity_candidate_rows(db, query, year)
        seen_row_ids = {row.id for row, _inv, _supplier in rows}
        added = [item for item in identity_rows if item[0].id not in seen_row_ids]
        identity_meta["identity_rows_added"] = len(added)
        rows = list(rows) + added

    identities = load_row_identities(db, [row.id for row, _inv, _supplier in rows]) if mode != "off" else {}
    has_role_rules = bool(role_exclusions(db, role_name))
    identity_cache: dict[tuple, dict] = {}
    result: list[dict] = []
    for row, inv, supplier in rows:
        if has_role_rules:
            if not row_visible_to_role(db, role_name, row, supplier):
                continue
        elif row.policy and row.policy.analysis_status == "accounting_excluded":
            continue
        identity = None
        if mode != "off":
            match, product = identities.get(row.id, (None, None))
            identity_key = (
                match.status if match else None, match.method if match else None,
                str(match.score) if match else None, match.evidence_json if match else None,
                match.product_id if match else None,
                product.id if product else None, supplier.id,
                row.codice_articolo_fornitore, row.codice_articolo_normalizzato,
                row.product_id,
            )
            template = identity_cache.get(identity_key)
            if template is None:
                template = row_identity_payload(
                    mode=mode, row=row, match=match, product=product, supplier=supplier
                )
                identity_cache[identity_key] = template
            identity = dict(template)
            candidate = candidate_reasons.get(row.id)
            if candidate:
                identity["search_reason"] = _search_reason(candidate["reason"], identity, candidate.get("product_id"))
                identity["candidate_product_id"] = candidate.get("product_id")
                identity["search_rank"] = candidate["rank"]
        result.append(_serialize_row(row, inv, supplier, identity))
    if mode == "on":
        # Affidabili prima, poi suggeriti, poi ignoti; a parità resta
        # l'ordine legacy per data. Shadow non riordina nulla.
        rank = {"confirmed": 0, "auto_high": 1, "suggested": 2}
        result.sort(key=lambda item: rank.get((item.get("identity") or {}).get("state"), 3))
    # Diversifica: un fornitore con mille bomboloni non occupa tutta la prima pagina.
    return _diversify_by_supplier(result, supplier_key="supplier"), identity_meta


def _collect_all_matches(db: Session, query: str, role_name: str = "developer") -> list[dict]:
    return _collect_all_matches_with_meta(db, query, role_name=role_name)[0]


def identity_preview_rows(db: Session, query: str, role_name: str = "developer") -> tuple[list[dict], dict]:
    """Righe trovabili solo da alias/codice per la preview shadow di Ask.

    Non entrano nei risultati/numeri legacy shadow: servono solo a
    dichiarare cosa includerebbe ``on``. In off/on restituisce vuoto
    (in on sono già nella ricerca normale).
    """
    mode = get_product_identity_mode(db)
    if mode != "shadow":
        return [], {}
    _needle, year = _clean_query(query)
    rows, reasons, meta = _identity_candidate_rows(db, query, year)
    identities = load_row_identities(db, [row.id for row, _inv, _supplier in rows])
    has_role_rules = bool(role_exclusions(db, role_name))
    out = []
    for row, inv, supplier in rows:
        if has_role_rules:
            if not row_visible_to_role(db, role_name, row, supplier):
                continue
        elif row.policy and row.policy.analysis_status == "accounting_excluded":
            continue
        match, product = identities.get(row.id, (None, None))
        identity = row_identity_payload(mode=mode, row=row, match=match, product=product, supplier=supplier)
        candidate = reasons.get(row.id)
        if candidate:
            identity["search_reason"] = _search_reason(candidate["reason"], identity, candidate.get("product_id"))
            identity["candidate_product_id"] = candidate.get("product_id")
        item = _serialize_row(row, inv, supplier, identity)
        item["preview_only"] = True
        out.append(item)
    return out, meta


def invoice_search(
    db: Session,
    query: str,
    role_name: str = "developer",
    limit: int | None = None,
) -> list[dict]:
    """Ricerca estesa a tutto l'archivio. `limit` è solo un taglio opzionale in coda."""
    records = _collect_all_matches(db, query, role_name=role_name)
    if limit is None or limit <= 0:
        return records
    return records[:limit]


def invoice_search_page(
    db: Session,
    query: str,
    role_name: str = "developer",
    *,
    limit: int = 50,
    offset: int = 0,
) -> dict:
    """Cerca su tutto l'archivio; paginazione solo per la risposta UI."""
    records, identity_meta = _collect_all_matches_with_meta(db, query, role_name=role_name)
    offset = max(0, int(offset or 0))
    limit = max(1, int(limit or 50))
    page = records[offset: offset + limit]
    mode = get_product_identity_mode(db)

    # Una sola passata per summary/supplier/counts su token comuni.
    def aggregate() -> dict:
        return {"rows": 0, "invoices": set(), "row_total": 0.0, "quantity": 0.0, "suppliers": {}}

    totals = {
        "all": aggregate(),
        "reliable": aggregate(),
        "unverified": aggregate(),
        "would_be": aggregate(),
        "would_include": aggregate(),
    }
    identity_counts: dict[str, int] = {}
    search_reason_counts: dict[str, int] = {}
    for record in records:
        identity = record.get("identity") or {}
        state = identity.get("state") or "legacy"
        identity_counts[state] = identity_counts.get(state, 0) + 1
        reason = identity.get("search_reason")
        if reason:
            search_reason_counts[reason] = search_reason_counts.get(reason, 0) + 1
        buckets = ["all", "reliable" if identity.get("reliable") is True else "unverified"]
        if identity.get("would_be_reliable"):
            buckets.append("would_be")
        if identity.get("would_include_in_on"):
            buckets.append("would_include")
        for bucket_name in buckets:
            bucket = totals[bucket_name]
            bucket["rows"] += 1
            bucket["invoices"].add(record.get("invoice_id"))
            bucket["row_total"] += finite_float(record.get("row_total")) or 0
            bucket["quantity"] += finite_float(record.get("quantity")) or 0
            supplier = str(record.get("supplier") or "—")
            bucket["suppliers"][supplier] = bucket["suppliers"].get(supplier, 0) + 1

    def summary(bucket: dict) -> dict:
        return {
            "rows": bucket["rows"],
            "invoices": len(bucket["invoices"]),
            "row_total": round(bucket["row_total"], 2),
            "quantity": round(bucket["quantity"], 4),
        }

    def breakdown(bucket: dict) -> list[dict]:
        return [
            {"supplier": name, "rows": count}
            for name, count in sorted(bucket["suppliers"].items(), key=lambda item: (-item[1], item[0].lower()))
        ]

    suppliers = breakdown(totals["all"])
    return {
        "query": query,
        "identity": {
            **identity_mode_semantics(mode),
            "counts": identity_counts,
            "search_reason_counts": search_reason_counts,
            **identity_meta,
            "ordering": (
                "reliable_first_then_date_diversified_by_supplier"
                if mode == "on" else "legacy_date_diversified_by_supplier"
            ),
            "summary_scope": (
                "summary=solo righe affidabili; summary_all=tutte; "
                "summary_unverified=non verificate"
                if mode == "on" else
                "summary=tutte le righe legacy; would_include=preview shadow"
                if mode == "shadow" else "summary=tutte le righe legacy"
            ),
        },
        "summary": summary(totals["reliable"] if mode == "on" else totals["all"]),
        "summary_all": summary(totals["all"]),
        "summary_reliable": summary(totals["reliable"]),
        "summary_unverified": summary(totals["unverified"]),
        "summary_would_be_reliable": summary(totals["would_be"]),
        "summary_would_include": summary(totals["would_include"]),
        "suppliers_reliable": breakdown(totals["reliable"]),
        "suppliers_unverified": breakdown(totals["unverified"]),
        "suppliers_would_be_reliable": breakdown(totals["would_be"]),
        "results": page,
        "count": len(page),
        "total": len(records),
        "offset": offset,
        "limit": limit,
        "suppliers": suppliers,
        "supplier_count": len(suppliers),
        "engine": "fts5+rapidfuzz",
        "scope": "full-archive-unlimited-legacy-plus-identity-candidate-caps-declared",
        "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
        "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
    }
