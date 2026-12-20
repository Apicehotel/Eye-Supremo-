import re
from collections import deque
from types import SimpleNamespace
from rapidfuzz import fuzz
from sqlalchemy import and_, case, or_, select, text
from sqlalchemy.orm import Session, aliased
from .models import Invoice, InvoiceRow, InvoiceRowMatch, InvoiceRowPolicy, Product, Supplier
from .normalization import MIN_SEARCH_QUERY_LENGTH, like_contains_pattern, normalize_text
from .product_identity import get_product_identity_mode
from .product_identity_integration import (
    finite_float,
    identity_search_candidates_with_meta,
    identity_mode_semantics,
    load_row_identities,
    mark_local_authoritative,
    row_identity_payload,
    supplier_occurrence_key,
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
    """Interleave per fornitore in O(n), senza pop(0) quadratico.

    Chiave senza forma societaria suffisso: «Rossi SNC» e «Rossi e C.
    S.n.c.» sono lo stesso blocco, non due fornitori diversificati.
    """
    buckets: dict[str, deque] = {}
    order: list[str] = []
    for row in records:
        key = supplier_occurrence_key(row.get(supplier_key)) or "—"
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


def _search_reason(
    candidate_reason: str,
    identity: dict,
    candidate_product_id: int | None = None,
    candidate_alias_status: str | None = None,
) -> str:
    """Reason per riga: alias/codice esatti solo se tutto è confermato.

    Le due dimensioni restano distinte: alias/codice suggerito con match
    confermato è ``*_suggested_match_confirmed`` (mai ``*_exact``), alias/
    codice confermato con match suggerito è
    ``*_confirmed_match_suggested``. Altro prodotto, rifiutato, conflitto,
    provisional/legacy/archived e ignoto restano dichiarati come tali.
    """
    state = str(identity.get("state") or "unknown")
    prefix = (
        "supplier_code" if candidate_reason.startswith("supplier_code")
        else "alias" if candidate_reason.startswith("alias")
        else "canonical_name"
    )
    matched_product_id = identity.get("product_id")
    if (
        candidate_product_id is not None
        and matched_product_id is not None
        and int(matched_product_id) != int(candidate_product_id)
        and state in {"confirmed", "auto_high", "suggested", "provisional", "legacy", "archived"}
    ):
        return f"{prefix}_other_product"
    if state in {"rejected", "conflict", "archived", "provisional", "legacy"}:
        return f"{prefix}_{state}"
    candidate_suggested = bool(
        candidate_alias_status == "suggested"
        or candidate_reason.endswith("_suggested")
    )
    candidate_confirmed = bool(
        candidate_alias_status == "confirmed"
        or candidate_reason in {"alias_exact", "alias_tokens", "supplier_code_exact"}
    )
    if state == "suggested":
        if candidate_confirmed and prefix != "canonical_name":
            return f"{prefix}_confirmed_match_suggested"
        return f"{prefix}_suggested"
    if state in {"confirmed", "auto_high"}:
        if candidate_suggested and prefix != "canonical_name":
            return f"{prefix}_suggested_match_{state}"
        if prefix == "supplier_code":
            return "supplier_code_exact" if state == "confirmed" else "supplier_code_auto_high"
        if prefix == "alias":
            return candidate_reason if state == "confirmed" else "alias_auto_high"
        return candidate_reason
    return f"{prefix}_unverified"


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
            # Solo dichiarazione per UI: la provenienza autorevole è il
            # tipo assegnato qui dal codice locale, non questa stringa.
            "identity_source": "local_authoritative",
            "supplier_id": supplier.id,
            "supplier_code": row.codice_articolo_fornitore,
            "product_id": identity.get("product_id"),
            "product_uuid": identity.get("product_uuid"),
            "identity": identity,
        })
    return mark_local_authoritative(result)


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
        clauses.append(and_(*[or_(*[field.ilike(like_contains_pattern(token), escape="\\") for field in fields]) for token in tokens]))
    stem = product_stem(needle)
    if stem and len(stem) >= 6:
        # «bombolon» matcha bomboloni/minibomboloni, non bombola/bombole.
        clauses.append(
            or_(
                InvoiceRow.descrizione_originale.ilike(like_contains_pattern(stem), escape="\\"),
                InvoiceRow.descrizione_normalizzata.ilike(like_contains_pattern(stem), escape="\\"),
            )
        )
    if not clauses and needle:
        pattern = like_contains_pattern(needle)
        clauses.append(
            or_(
                InvoiceRow.descrizione_originale.ilike(pattern, escape="\\"),
                InvoiceRow.descrizione_normalizzata.ilike(pattern, escape="\\"),
                Supplier.ragione_sociale.ilike(pattern, escape="\\"),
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
    candidates, candidate_meta = identity_search_candidates_with_meta(
        db, query, limit=IDENTITY_CANDIDATE_LIMIT
    )
    base_meta = {
        **candidate_meta,
        "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
        "identity_candidate_rows_fetched": 0,
        "identity_candidate_rows_returned": 0,
        "identity_candidate_rows_truncated": False,
        "identity_candidate_rows_prefilter": "accounting_excluded_sql",
    }
    if not candidates:
        return [], {}, base_meta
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
    matched_product = aliased(Product)
    stmt = (
        _base_stmt()
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(matched_product, matched_product.id == InvoiceRowMatch.product_id)
        .where(or_(*clauses))
        # Pre-filtro policy prima del cap: righe escluse contabili non
        # occupano il tetto e non falsano i metadati.
        .where(or_(
            InvoiceRowPolicy.analysis_status.is_(None),
            InvoiceRowPolicy.analysis_status != "accounting_excluded",
        ))
    )
    if year:
        stmt = stmt.where(text("strftime('%Y', invoices.data) = :year")).params(year=year)
    # Tetto reale alle righe aggiunte dall'identità (la ricerca legacy resta
    # quella dichiarata full-archive). Prima del cap: affidabili confermate,
    # poi auto_high, suggerite e resto; a parità data desc. Così il cap non
    # espelle righe affidabili vecchie a favore di suggerite recenti.
    reliable_order = case(
        (and_(
            InvoiceRowMatch.status == "confirmed",
            matched_product.status == "active",
            matched_product.identity_state == "confirmed",
        ), 0),
        (and_(
            InvoiceRowMatch.status == "auto_high",
            matched_product.status == "active",
            matched_product.identity_state == "confirmed",
        ), 1),
        (InvoiceRowMatch.status == "suggested", 2),
        else_=3,
    )
    fetched = db.execute(
        stmt.order_by(reliable_order, Invoice.data.desc(), InvoiceRow.id.desc())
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
        **base_meta,
        "identity_candidate_rows_fetched": len(rows),
        "identity_candidate_rows_returned": len(kept),
        "identity_candidate_rows_truncated": rows_truncated,
    }


def _query_meaningless(query: str) -> bool:
    """Query «vuota di fatto»: testo presente ma senza un termine utile.

    Spazi soli o singola lettera: senza questa guardia la ricerca non
    applica filtri e restituisce l'intero archivio con i totali completi,
    presentandolo come esito della ricerca. Una query con anno resta
    legittima (archivio per anno); una query assente resta «nessun filtro»
    per gli elenchi che la usano così.
    """
    if not query:
        return False
    if "%" in query or "_" in query:
        # Wildcard presenti: è una ricerca letterale, non una query corta.
        return False
    needle, year = _clean_query(query)
    if year:
        return False
    effective = needle.replace('"', " ").strip()
    return len(effective) < MIN_SEARCH_QUERY_LENGTH


def _collect_all_matches_with_meta(
    db: Session,
    query: str,
    role_name: str = "developer",
) -> tuple[list[dict], dict]:
    """Restituisce TUTTE le righe pertinenti nell'archivio. Nessun tetto artificiale."""
    if _query_meaningless(query):
        # Perimetro vuoto dichiarato: mai l'intero archivio come «risultato».
        return [], {
            "query_too_short": True,
            "min_query_length": MIN_SEARCH_QUERY_LENGTH,
            "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
            "identity_candidates_returned": 0,
            "identity_candidates_total_in_scan": 0,
            "identity_candidates_truncated": False,
            "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
            "identity_candidate_rows_fetched": 0,
            "identity_candidate_rows_returned": 0,
            "identity_candidate_rows_truncated": False,
            "identity_candidate_rows_prefilter": "accounting_excluded_sql",
            "identity_rows_added": 0,
        }
    needle, year = _clean_query(query)
    stmt = _base_stmt()
    # Query con wildcard LIKE (% o _): ricerca LETTERALE sulla descrizione
    # originale. La normalizzazione le distruggerebbe (100% -> «100» con
    # match prefisso anche su 1000; A_B -> token «a»+«b» che matchano
    # quasi tutto): qui il testo cercato è esattamente quello digitato,
    # con escape LIKE, e niente FTS/fuzzy/candidati identità.
    literal_query = query.strip() if ("%" in query or "_" in query) else None
    if literal_query:
        pattern = like_contains_pattern(literal_query)
        stmt = stmt.where(or_(
            InvoiceRow.descrizione_originale.ilike(pattern, escape="\\"),
            InvoiceRow.descrizione_normalizzata.ilike(pattern, escape="\\"),
            Supplier.ragione_sociale.ilike(pattern, escape="\\"),
        ))
        rows = [_record_tuple(values) for values in db.execute(
            stmt.order_by(Invoice.data.desc(), InvoiceRow.id.desc())
        ).all()]
        mode = get_product_identity_mode(db)
        identities = load_row_identities(db, [row.id for row, _inv, _supplier in rows]) if mode != "off" else {}
        has_role_rules = bool(role_exclusions(db, role_name))
        result = []
        for row, inv, supplier in rows:
            if has_role_rules:
                if not row_visible_to_role(db, role_name, row, supplier):
                    continue
            elif row.policy and row.policy.analysis_status == "accounting_excluded":
                continue
            identity = None
            if mode != "off":
                match_obj, product = identities.get(row.id, (None, None))
                identity = row_identity_payload(
                    mode=mode, row=row, match=match_obj, product=product, supplier=supplier
                )
            result.append(_serialize_row(row, inv, supplier, identity))
        return _diversify_by_supplier(result, supplier_key="supplier"), {
            "literal_query": True,
            "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
            "identity_candidates_returned": 0,
            "identity_candidates_total_in_scan": 0,
            "identity_candidates_truncated": False,
            "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
            "identity_candidate_rows_fetched": 0,
            "identity_candidate_rows_returned": 0,
            "identity_candidate_rows_truncated": False,
            "identity_candidate_rows_prefilter": "accounting_excluded_sql",
            "identity_rows_added": 0,
        }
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
                        InvoiceRow.descrizione_originale.ilike(like_contains_pattern(t), escape="\\"),
                        InvoiceRow.descrizione_normalizzata.ilike(like_contains_pattern(t), escape="\\"),
                    )
                    for t in tokens
                ])
            )
        if stem and len(stem) >= 6:
            fuzzy_bits.append(
                or_(
                    InvoiceRow.descrizione_originale.ilike(like_contains_pattern(stem), escape="\\"),
                    InvoiceRow.descrizione_normalizzata.ilike(like_contains_pattern(stem), escape="\\"),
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
        "identity_candidates_total_in_scan": 0,
        "identity_candidates_truncated": False,
        "identity_candidate_scan_limit": max(200, min(1000, IDENTITY_CANDIDATE_LIMIT * 20)),
        "identity_candidate_scan_truncated": False,
        "identity_candidate_prefilter": "first_token_or_exact_supplier_code",
        "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
        "identity_candidate_rows_fetched": 0,
        "identity_candidate_rows_returned": 0,
        "identity_candidate_rows_truncated": False,
        "identity_candidate_rows_prefilter": "accounting_excluded_sql",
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
                identity["search_reason"] = _search_reason(
                    candidate["reason"], identity, candidate.get("product_id"),
                    candidate.get("alias_status"),
                )
                identity["candidate_product_id"] = candidate.get("product_id")
                identity["candidate_alias_status"] = candidate.get("alias_status")
                identity["search_rank"] = candidate["rank"]
        result.append(_serialize_row(row, inv, supplier, identity))
    if mode == "on":
        # Affidabili prima anche dopo la diversificazione per fornitore e
        # la paginazione: si diversifica dentro ciascun tier, mai tra tier.
        # Un fornitore con sole righe ignote non precede affidabili altrui.
        rank = {"confirmed": 0, "auto_high": 1, "suggested": 2}
        tiers: dict[int, list[dict]] = {}
        for item in result:
            tier = rank.get((item.get("identity") or {}).get("state"), 3)
            # Stato affidabile ma flag non affidabile (forma incoerente):
            # mai nel tier economico.
            if tier < 2 and (item.get("identity") or {}).get("reliable") is not True:
                tier = 3
            tiers.setdefault(tier, []).append(item)
        ordered: list[dict] = []
        for tier in sorted(tiers):
            ordered.extend(_diversify_by_supplier(tiers[tier], supplier_key="supplier"))
        return ordered, identity_meta
    # Diversifica legacy: un fornitore dominante non occupa tutta la pagina.
    return _diversify_by_supplier(result, supplier_key="supplier"), identity_meta


def _collect_all_matches(db: Session, query: str, role_name: str = "developer") -> list[dict]:
    return _collect_all_matches_with_meta(db, query, role_name=role_name)[0]


def identity_preview_rows(db: Session, query: str, role_name: str = "developer") -> tuple[list[dict], dict]:
    """Righe trovabili solo da alias/codice per la preview shadow di Ask.

    Non entrano nei risultati/numeri legacy shadow: servono solo a
    dichiarare cosa includerebbe ``on``. In off/on restituisce vuoto
    (in on sono già nella ricerca normale).
    """
    if _query_meaningless(query):
        return [], {"query_too_short": True}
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
            identity["search_reason"] = _search_reason(
                candidate["reason"], identity, candidate.get("product_id"),
                candidate.get("alias_status"),
            )
            identity["candidate_product_id"] = candidate.get("product_id")
            identity["candidate_alias_status"] = candidate.get("alias_status")
            identity["search_rank"] = candidate["rank"]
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
    limit: int | None = 50,
    offset: int = 0,
    identity_preview_offset: int = 0,
) -> dict:
    """Cerca su tutto l'archivio; paginazione solo per la risposta UI.

    ``limit=None/0`` = unlimited dal offset. Preview shadow paginata
    a parte con ``identity_preview_offset``; conteggi su tutto il set.
    """
    records, identity_meta = _collect_all_matches_with_meta(db, query, role_name=role_name)
    offset = max(0, int(offset or 0))
    preview_offset = max(0, int(identity_preview_offset or 0))
    unlimited = limit is None or int(limit) <= 0
    page_size = None if unlimited else max(1, int(limit))
    page = records[offset:] if unlimited else records[offset: offset + page_size]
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
            # Conteggi/blocchi per fornitore senza forma legale suffisso;
            # nome esposto = prima forma incontrata nel bucket.
            skey = supplier_occurrence_key(supplier) or "—"
            entry = bucket["suppliers"].setdefault(
                skey, {"supplier": supplier, "rows": 0}
            )
            entry["rows"] += 1

    def summary(bucket: dict) -> dict:
        return {
            "rows": bucket["rows"],
            "invoices": len(bucket["invoices"]),
            "row_total": round(bucket["row_total"], 2),
            "quantity": round(bucket["quantity"], 4),
        }

    def breakdown(bucket: dict) -> list[dict]:
        return sorted(
            (dict(entry) for entry in bucket["suppliers"].values()),
            key=lambda entry: (-entry["rows"], entry["supplier"].lower()),
        )[:100]

    def breakdown_count(bucket: dict) -> int:
        return len(bucket["suppliers"])

    suppliers = breakdown(totals["all"])
    suppliers_reliable = breakdown(totals["reliable"])
    # Shadow: ambito preview dichiarato e incluso a parte. Le righe
    # trovabili solo da alias/codice non entrano in results/total/summary
    # legacy, ma sono restituite come preview con totali would-include
    # coerenti con ``on`` (legacy would-include + preview alias-only).
    preview_records: list[dict] = []
    preview_meta: dict = {}
    if mode == "shadow":
        preview_all, preview_meta = identity_preview_rows(db, query, role_name=role_name)
        known_ids = {record.get("row_id") for record in records}
        preview_records = [r for r in preview_all if r.get("row_id") not in known_ids]
        identity_meta = {**identity_meta, **preview_meta, "identity_rows_added": 0}
    preview_would_include = [
        r for r in preview_records if (r.get("identity") or {}).get("would_include_in_on")
    ]
    preview_would_be = [
        r for r in preview_records if (r.get("identity") or {}).get("would_be_reliable")
    ]

    def preview_breakdown(extra: list[dict]) -> list[dict]:
        grouped: dict[str, dict] = {}
        for record in extra:
            supplier = str(record.get("supplier") or "—")
            key = supplier_occurrence_key(supplier) or "—"
            grouped.setdefault(key, {"supplier": supplier, "rows": 0})["rows"] += 1
        return sorted(
            grouped.values(),
            key=lambda entry: (-entry["rows"], entry["supplier"].lower()),
        )[:100]

    def merged_breakdown(bucket_name: str, extra: list[dict]) -> list[dict]:
        grouped: dict[str, dict] = {}
        for entry in breakdown(totals[bucket_name]):
            key = supplier_occurrence_key(entry["supplier"]) or "—"
            grouped[key] = dict(entry)
        for entry in preview_breakdown(extra):
            key = supplier_occurrence_key(entry["supplier"]) or "—"
            if key in grouped:
                grouped[key]["rows"] += entry["rows"]
            else:
                grouped[key] = dict(entry)
        return sorted(
            grouped.values(),
            key=lambda entry: (-entry["rows"], entry["supplier"].lower()),
        )[:100]

    def preview_summary(bucket_name: str, extra: list[dict]) -> dict:
        base = summary(totals[bucket_name])
        return {
            "rows": base["rows"] + len(extra),
            "invoices": len(totals[bucket_name]["invoices"] | {r.get("invoice_id") for r in extra}),
            "row_total": round(base["row_total"] + sum(finite_float(r.get("row_total")) or 0 for r in extra), 2),
            "quantity": round(base["quantity"] + sum(finite_float(r.get("quantity")) or 0 for r in extra), 4),
        }

    return {
        "query": query,
        "query_too_short": bool(identity_meta.get("query_too_short")),
        "identity": {
            **identity_mode_semantics(mode),
            "counts": identity_counts,
            "counts_basis": "full_archive_match_set_plus_identity_preview_union_top_level_preview_separate_fields",
            "search_reason_counts": dict(sorted(
                search_reason_counts.items(), key=lambda item: (-item[1], item[0])
            )[:50]),
            "search_reason_counts_total": len(search_reason_counts),
            "search_reason_counts_truncated": len(search_reason_counts) > 50,
            **identity_meta,
            "ordering": (
                "reliable_tiers_first_diversified_by_supplier_within_tier"
                if mode == "on" else "legacy_date_diversified_by_supplier"
            ),
            "summary_scope": (
                "summary=solo righe affidabili; summary_all=tutte; "
                "summary_unverified=non verificate; supplier_count=affidabili"
                if mode == "on" else
                "summary/results/total=tutte le righe legacy; "
                "identity_preview_results=righe solo alias/codice fuori dai "
                "numeri legacy; summary_would_include_preview=legacy "
                "would-include + preview alias-only"
                if mode == "shadow" else "summary=tutte le righe legacy"
            ),
            "preview_scope": (
                "alias_code_only_preview_outside_legacy_results"
                if mode == "shadow" else None
            ),
            "preview_total": len(preview_records) if mode == "shadow" else 0,
            "preview_would_include_rows": len(preview_would_include),
            "preview_would_be_rows": len(preview_would_be),
        },
        "summary": {
            **summary(totals["reliable"] if mode == "on" else totals["all"]),
            "supplier_count": breakdown_count(totals["reliable"]) if mode == "on" else breakdown_count(totals["all"]),
        },
        "summary_all": summary(totals["all"]),
        "summary_reliable": summary(totals["reliable"]),
        "summary_unverified": summary(totals["unverified"]),
        "summary_would_be_reliable": preview_summary("would_be", preview_would_be),
        "summary_would_include": preview_summary("would_include", preview_would_include),
        "summary_would_include_preview": preview_summary("would_include", preview_would_include),
        "summary_would_be_reliable_preview": preview_summary("would_be", preview_would_be),
        "identity_preview_results": (
            preview_records[preview_offset:] if unlimited
            else preview_records[preview_offset:preview_offset + page_size]
        ),
        "identity_preview_total": len(preview_records),
        "identity_preview_returned": (
            len(preview_records[preview_offset:]) if unlimited
            else len(preview_records[preview_offset:preview_offset + page_size])
        ),
        "identity_preview_offset": preview_offset,
        "identity_preview_limit": page_size,
        "identity_preview_has_more": bool(
            preview_offset + (
                len(preview_records[preview_offset:]) if unlimited
                else len(preview_records[preview_offset:preview_offset + page_size])
            ) < len(preview_records)
        ),
        "identity_preview_has_more_known": bool(
            preview_offset + (
                len(preview_records[preview_offset:]) if unlimited
                else len(preview_records[preview_offset:preview_offset + page_size])
            ) < len(preview_records)
        ),
        "identity_preview_has_more_unknown": bool(
            not (
                preview_offset + (
                    len(preview_records[preview_offset:]) if unlimited
                    else len(preview_records[preview_offset:preview_offset + page_size])
                ) < len(preview_records)
            )
            and (
                identity_meta.get("identity_candidate_rows_truncated")
                or identity_meta.get("identity_candidates_truncated")
                or identity_meta.get("identity_candidate_scan_truncated")
            )
        ),
        "identity_preview_next_offset": (
            preview_offset + len(preview_records[preview_offset:preview_offset + page_size])
            if not unlimited
            and preview_offset + len(preview_records[preview_offset:preview_offset + page_size]) < len(preview_records)
            else None
        ),
        "identity_preview_offset_beyond_pool": bool(
            preview_offset >= len(preview_records)
            and (preview_records or preview_offset)
        ),
        "identity_preview_truncated": bool(
            (not unlimited and len(preview_records) > preview_offset + page_size)
            or identity_meta.get("identity_candidate_rows_truncated")
            or identity_meta.get("identity_candidates_truncated")
            or identity_meta.get("identity_candidate_scan_truncated")
        ),
        "identity_preview_suppliers_would_include": preview_breakdown(preview_would_include),
        "identity_preview_supplier_count_would_include": len({
            supplier_occurrence_key(r.get("supplier")) or "—"
            for r in preview_would_include
        }),
        "identity_preview_suppliers_would_be_reliable": preview_breakdown(preview_would_be),
        "identity_preview_supplier_count_would_be_reliable": len({
            supplier_occurrence_key(r.get("supplier")) or "—"
            for r in preview_would_be
        }),
        "suppliers_would_include_preview": merged_breakdown("would_include", preview_would_include),
        "suppliers_would_be_reliable_preview": merged_breakdown("would_be", preview_would_be),
        "suppliers_reliable": suppliers_reliable,
        "suppliers_unverified": breakdown(totals["unverified"]),
        # Compatibilità: top-level would-* = unione legacy+preview
        # (come summary_would_include); campi identity_preview_* e
        # *_preview dichiarano separatamente preview/unione.
        "suppliers_would_be_reliable": merged_breakdown("would_be", preview_would_be),
        "suppliers_would_include": merged_breakdown("would_include", preview_would_include),
        "preview_only_rows": len(preview_records),
        "results": page,
        "count": len(page),
        "total": len(records),
        "pool_total": len(records),
        "offset": offset,
        "limit": page_size,
        "unlimited": unlimited,
        "has_more": bool(offset + len(page) < len(records)),
        "has_more_known": bool(offset + len(page) < len(records)),
        # Cap candidati/righe identità esattamente raggiunto e oltre:
        # a fine pool noto resta incertezza dichiarata, non has_more.
        "has_more_unknown": bool(
            offset + len(page) >= len(records)
            and (
                identity_meta.get("identity_candidate_rows_truncated")
                or identity_meta.get("identity_candidates_truncated")
                or identity_meta.get("identity_candidate_scan_truncated")
            )
        ),
        "next_offset": offset + len(page) if offset + len(page) < len(records) else None,
        "offset_beyond_pool": bool(offset >= len(records) and (records or offset)),
        "truncated": bool(
            identity_meta.get("identity_candidate_rows_truncated")
            or identity_meta.get("identity_candidates_truncated")
            or identity_meta.get("identity_candidate_scan_truncated")
        ),
        "counts_basis": "full_archive_match_set_plus_identity_preview_union_top_level_preview_separate_fields",
        "suppliers": suppliers,
        "suppliers_total": breakdown_count(totals["all"]),
        "suppliers_truncated": breakdown_count(totals["all"]) > 100,
        # In ``on`` il conteggio principale segue summary affidabile.
        "supplier_count": breakdown_count(totals["reliable"]) if mode == "on" else breakdown_count(totals["all"]),
        "supplier_count_all": breakdown_count(totals["all"]),
        "supplier_count_reliable": breakdown_count(totals["reliable"]),
        "supplier_count_unverified": breakdown_count(totals["unverified"]),
        "supplier_count_would_be_reliable": len(set(totals["would_be"]["suppliers"]) | {supplier_occurrence_key(r.get("supplier")) or "—" for r in preview_would_be}),
        "supplier_count_would_include": len(set(totals["would_include"]["suppliers"]) | {supplier_occurrence_key(r.get("supplier")) or "—" for r in preview_would_include}),
        "supplier_count_would_be_reliable_preview": len(set(totals["would_be"]["suppliers"]) | {supplier_occurrence_key(r.get("supplier")) or "—" for r in preview_would_be}),
        "supplier_count_would_include_preview": len(set(totals["would_include"]["suppliers"]) | {supplier_occurrence_key(r.get("supplier")) or "—" for r in preview_would_include}),
        "engine": "fts5+rapidfuzz",
        "scope": "full-archive-unlimited-legacy-plus-identity-candidate-caps-declared",
        "identity_candidate_limit": IDENTITY_CANDIDATE_LIMIT,
        "identity_candidate_rows_limit": IDENTITY_CANDIDATE_ROWS_LIMIT,
    }
