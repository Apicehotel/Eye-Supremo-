import re
from rapidfuzz import fuzz
from sqlalchemy import and_, or_, select, text
from sqlalchemy.orm import Session, selectinload
from .models import Invoice, InvoiceRow, InvoiceRowMatch, Supplier
from .normalization import normalize_text
from .product_identity import get_product_identity_mode
from .product_identity_integration import (
    identity_search_candidates,
    identity_mode_semantics,
    load_row_identities,
    row_identity_payload,
)
from .eye_services import row_visible_to_role
from .product_taxonomy import (
    QUESTION_FILLERS,
    diversify_by_supplier,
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
    return (
        select(InvoiceRow, Invoice, Supplier)
        .select_from(InvoiceRow)
        .join(Invoice, InvoiceRow.invoice_id == Invoice.id)
        .join(Supplier, Invoice.supplier_id == Supplier.id)
        .options(selectinload(InvoiceRow.policy), selectinload(InvoiceRow.product))
    )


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
    if identity is not None:
        result.update({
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
    candidates = identity_search_candidates(db, query, limit=50)
    if not candidates:
        return [], {}
    clauses = []
    for candidate in candidates:
        alias = candidate.get("alias")
        reason = candidate["reason"]
        match_clause = InvoiceRow.id.in_(
            select(InvoiceRowMatch.invoice_row_id).where(
                InvoiceRowMatch.product_id == candidate["product_id"],
                InvoiceRowMatch.status.in_(("confirmed", "auto_high", "suggested")),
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
    rows = db.execute(stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc()).limit(1000)).all()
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
                    and match.status in {"confirmed", "auto_high", "suggested"}
                ):
                    continue
                if match is not None and match.status in {"rejected", "conflict"}:
                    continue
            elif alias is not None and alias.scope == "supplier" and alias.supplier_id:
                if supplier.id != alias.supplier_id:
                    continue
                if not (
                    (match is not None and match.product_id == candidate["product_id"] and match.status in {"confirmed", "auto_high", "suggested"})
                    or row.descrizione_normalizzata == alias.normalized
                ):
                    continue
            else:
                if not (
                    (match is not None and match.product_id == candidate["product_id"] and match.status in {"confirmed", "auto_high", "suggested"})
                    or (alias is not None and row.descrizione_normalizzata == alias.normalized)
                    or (alias is None and match is not None and match.product_id == candidate["product_id"])
                ):
                    continue
            if best is None or candidate["rank"] < best["rank"]:
                best = candidate
        if best is not None:
            reasons[row.id] = best
    return [(row, inv, supplier) for row, inv, supplier in rows if row.id in reasons], reasons


def _collect_all_matches(
    db: Session,
    query: str,
    role_name: str = "developer",
) -> list[dict]:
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
        rows = db.execute(stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())).all()
    except Exception:
        # FTS assente/corrotto: riprova solo con ILIKE/stem.
        db.rollback()
        stmt = _base_stmt()
        if product_clauses:
            stmt = stmt.where(or_(*product_clauses))
        if year:
            stmt = stmt.where(text("strftime('%Y', invoices.data) = :year")).params(year=year)
        rows = db.execute(stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())).all()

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
        candidates = db.execute(candidate_stmt).all()
        ranked = [
            (fuzz.WRatio(needle, normalize_text(r.descrizione_originale)), (r, i, s))
            for r, i, s in candidates
        ]
        rows = [x for score, x in sorted(ranked, key=lambda z: z[0], reverse=True) if score >= 55]

    mode = get_product_identity_mode(db)
    candidate_reasons: dict[int, dict] = {}
    if mode == "on":
        identity_rows, candidate_reasons = _identity_candidate_rows(db, query, year)
        seen_row_ids = {row.id for row, _inv, _supplier in rows}
        rows = list(rows) + [item for item in identity_rows if item[0].id not in seen_row_ids]

    identities = load_row_identities(db, [row.id for row, _inv, _supplier in rows]) if mode != "off" else {}
    result: list[dict] = []
    for row, inv, supplier in rows:
        if not row_visible_to_role(db, role_name, row, supplier):
            continue
        identity = None
        if mode != "off":
            match, product = identities.get(row.id, (None, None))
            identity = row_identity_payload(mode=mode, row=row, match=match, product=product, supplier=supplier)
            candidate = candidate_reasons.get(row.id)
            if candidate:
                reason = candidate["reason"]
                if reason == "supplier_code_exact" and identity.get("state") != "confirmed":
                    reason = "supplier_code_unverified"
                identity["search_reason"] = reason
                identity["search_rank"] = candidate["rank"]
        result.append(_serialize_row(row, inv, supplier, identity))
    if mode == "on":
        # Affidabili prima, poi suggeriti, poi ignoti; a parità resta
        # l'ordine legacy per data. Shadow non riordina nulla.
        rank = {"confirmed": 0, "auto_high": 1, "suggested": 2}
        result.sort(key=lambda item: rank.get((item.get("identity") or {}).get("state"), 3))
    # Diversifica: un fornitore con mille bomboloni non occupa tutta la prima pagina.
    return diversify_by_supplier(result, supplier_key="supplier")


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
    from .eye_services import invoice_search_summary

    records = _collect_all_matches(db, query, role_name=role_name)
    offset = max(0, int(offset or 0))
    limit = max(1, int(limit or 50))
    page = records[offset: offset + limit]
    suppliers = supplier_breakdown(records, supplier_key="supplier")
    mode = get_product_identity_mode(db)
    identity_counts: dict[str, int] = {}
    for record in records:
        state = (record.get("identity") or {}).get("state") or "legacy"
        identity_counts[state] = identity_counts.get(state, 0) + 1
    reliable_records = [
        record for record in records
        if (record.get("identity") or {}).get("reliable") is True
    ]
    reliable_ids = {id(record) for record in reliable_records}
    unverified_records = [record for record in records if id(record) not in reliable_ids]
    return {
        "query": query,
        "identity": {**identity_mode_semantics(mode), "counts": identity_counts},
        "summary": invoice_search_summary(reliable_records if mode == "on" else records),
        "summary_all": invoice_search_summary(records),
        "summary_reliable": invoice_search_summary(reliable_records),
        "summary_unverified": invoice_search_summary(unverified_records),
        "suppliers_reliable": supplier_breakdown(reliable_records, supplier_key="supplier"),
        "suppliers_unverified": supplier_breakdown(unverified_records, supplier_key="supplier"),
        "results": page,
        "count": len(page),
        "total": len(records),
        "offset": offset,
        "limit": limit,
        "suppliers": suppliers,
        "supplier_count": len(suppliers),
        "engine": "fts5+rapidfuzz",
        "scope": "full-archive-unlimited",
    }
