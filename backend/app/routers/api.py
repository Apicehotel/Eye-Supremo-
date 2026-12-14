import asyncio, hashlib, json, logging, secrets
from datetime import date
import sqlite3
from pathlib import Path
from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, selectinload
from ..config import settings
from ..database import get_db
from ..importers import parse_document
from ..models import AppSetting, AuditLog, CentralInvoiceCache, ImportJob, Invoice, InvoiceRow, Product, Supplier
from ..schemas import InvoiceIn, ProductIn, ProductOut, SupplierIn, SupplierOut
from ..services import answer_with_ollama, audit, create_backup, create_invoice, duplicate_candidates, ollama_status, search_records
from ..central_service import central_product_page, central_product_summary
from ..product_recognition import annotate as annotate_recognition, collapse_to_product
from ..product_variants import annotate_variants, sort_variants
from ..product_identity import identity_write_lock, visible_products_clause
from ..product_identity_import import import_legacy_product_identity
from ..product_taxonomy import is_catalog_product, is_product_search_match, merge_product_catalog, search_terms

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
        term = f"%{q}%"
        matching_supplier_ids = select(Invoice.supplier_id).join(InvoiceRow, InvoiceRow.invoice_id == Invoice.id).where(
            or_(InvoiceRow.descrizione_originale.ilike(term), InvoiceRow.descrizione_normalizzata.ilike(term))
        )
        stmt = stmt.where(or_(
            Supplier.ragione_sociale.ilike(term),
            Supplier.partita_iva.ilike(term),
            Supplier.id.in_(matching_supplier_ids),
        ))
    return db.scalars(stmt.order_by(Supplier.ragione_sociale).offset(skip).limit(limit)).all()


@router.post("/suppliers", response_model=SupplierOut)
def add_supplier(payload: SupplierIn, db: Session = Depends(get_db)):
    item = Supplier(**payload.model_dump()); db.add(item); audit(db, "supplier.created", f"Fornitore {item.ragione_sociale} creato"); db.commit(); db.refresh(item); return item


def _typo_match(query: str, name: str) -> bool:
    """Tolleranza agli errori di battitura («marmelata», «bombolne»): ogni parola cercata deve somigliare a una del nome."""
    from rapidfuzz import fuzz

    from ..normalization import normalize_text

    words = [w for w in normalize_text(name).split() if len(w) >= 3]
    tokens = [w for w in normalize_text(query).split() if len(w) >= 4]
    if not tokens or not words:
        return False
    return all(any(fuzz.ratio(token, word) >= 80 or (len(word) > len(token) and fuzz.ratio(token, word[: len(token) + 1]) >= 85) for word in words) for token in tokens)


def _shape(items: list, q: str):
    return _with_variants(annotate_recognition(collapse_to_product(merge_product_catalog(items, collapse_family="acqua" if q.strip().lower() == "acqua" else None), q)))


@router.get("/products")
async def products(q: str = "", skip: int = 0, limit: int = Query(50, le=200), db: Session = Depends(get_db)):
    # The central catalogue is the source of truth when Supabase is enabled.
    # Do not let an older/local product mirror reintroduce zero-price rows.
    try:
        terms = list(search_terms(q) if q.strip() else (q,))
        if len(q.split()) > 1:
            terms.append(q.split()[0])
        terms = tuple(dict.fromkeys(terms))
        # Tutte le interrogazioni insieme (prima una alla volta: con i sinonimi sono decine).
        pages = list(await asyncio.gather(*(central_product_page(term, limit) for term in terms)))
        for page in pages:
            if page.get("message"):
                log.warning("Catalogo centrale (/products q=%r): %s", q, page["message"])
        central = pages[0] if pages else {"enabled": False, "items": []}
        # Se il centrale è irraggiungibile (tutte le interrogazioni in errore) non è una risposta «nessun prodotto»:
        # si passa all'archivio locale invece di mostrare una lista vuota.
        central_answered = any(not page.get("message") for page in pages)
        if central.get("enabled") and central_answered and (any(page.get("items") for page in pages) or q.strip()):
            merged = {}
            for page in pages:
                for item in page.get("items", []):
                    if item.get("nome_canonico") and is_catalog_product(item["nome_canonico"]) and is_product_search_match(item["nome_canonico"], q):
                        merged[item["nome_canonico"]] = item
            if not merged and len(q.strip()) >= 4:
                # Nessun risultato: forse un errore di battitura. Cerca per prefisso e confronta in modo approssimato.
                for item in (await central_product_page(q.strip()[:3], 2000)).get("items", []):
                    name = item.get("nome_canonico")
                    if name and is_catalog_product(name) and _typo_match(q, name):
                        merged[name] = item
            return _shape(list(merged.values()), q)
    except Exception:  # noqa: BLE001 - si ripiega sull'archivio locale, ma lasciando traccia
        log.warning("Ricerca prodotti centrale fallita (q=%r), uso l'archivio locale", q, exc_info=True)
    stmt = select(Product)
    visible = visible_products_clause(db)
    if visible is not None:
        stmt = stmt.where(visible)
    if q.strip():
        # Stessa semantica della ricerca centrale: sinonimi, parole in qualsiasi ordine, famiglie.
        clauses = [Product.nome_canonico.ilike(f"%{term}%") for term in dict.fromkeys((*search_terms(q), q.strip())) if term]
        stmt = stmt.where(or_(*clauses))
    candidates = db.scalars(stmt.order_by(Product.nome_canonico).limit(2000)).all()
    if q.strip():
        matched = [p for p in candidates if is_product_search_match(p.nome_canonico, q)]
        if not matched and len(q.strip()) >= 4:
            matched = [p for p in db.scalars(select(Product).where(visible).order_by(Product.nome_canonico).limit(20000) if visible is not None else select(Product).order_by(Product.nome_canonico).limit(20000)).all() if _typo_match(q, p.nome_canonico)]
        candidates = matched
    items = candidates[skip: skip + limit]
    result = []
    for p in items:
        if not is_catalog_product(p.nome_canonico):
            continue
        stats = db.execute(select(func.min(InvoiceRow.prezzo_normalizzato), func.max(InvoiceRow.prezzo_normalizzato), func.avg(InvoiceRow.prezzo_normalizzato), func.count(InvoiceRow.id)).where(InvoiceRow.product_id == p.id)).one()
        result.append({**ProductOut.model_validate(p).model_dump(), "min_price": float(stats[0]) if stats[0] else None, "max_price": float(stats[1]) if stats[1] else None, "avg_price": float(stats[2]) if stats[2] else None, "purchases": stats[3]})
    if result:
        return _shape(result, q)
    try:
        central = await central_product_page(q, limit)
        items = [item for item in central.get("items", []) if is_catalog_product(item.get("nome_canonico", ""))]
        return _shape(items, q)
    except Exception:  # noqa: BLE001
        log.warning("Ricerca prodotti: nessuna fonte disponibile (q=%r)", q, exc_info=True)
        return result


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


@router.get("/product-config")
def product_configs(db: Session = Depends(get_db)):
    setting = db.get(AppSetting, "product_configs")
    try:
        value = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


@router.put("/product-config")
def update_product_config(payload: dict, db: Session = Depends(get_db)):
    source_name = str(payload.get("source_name") or "").strip()
    configured_name = str(payload.get("configured_name") or "").strip()
    manufacturer = str(payload.get("manufacturer") or "").strip()
    category = str(payload.get("category") or "").strip()
    subcategory = str(payload.get("subcategory") or "").strip()
    if len(source_name) < 2 or len(configured_name) < 2:
        raise HTTPException(400, "Nome prodotto e nome configurato sono obbligatori")
    # Read-modify-write JSON + dual-write identità sono un'unica sezione
    # critica: un rebuild o un altro salvataggio non possono interleave.
    with identity_write_lock(db, expire=True):
        setting = db.get(AppSetting, "product_configs")
        try:
            configs = json.loads(setting.value) if setting and setting.value else {}
        except (TypeError, ValueError):
            configs = {}
        if not isinstance(configs, dict):
            configs = {}
        config = {"configured_name": configured_name, "manufacturer": manufacturer or None}
        if "category" in payload:
            config["category"] = category or None
        if "subcategory" in payload:
            config["subcategory"] = subcategory or None
        if "pieces_per_pack" in payload:
            try:
                pieces = float(payload.get("pieces_per_pack") or 0)
            except (TypeError, ValueError):
                raise HTTPException(400, "Pezzi per confezione non valido")
            config["pieces_per_pack"] = pieces if pieces > 0 else None
        elif isinstance(configs.get(source_name), dict) and configs[source_name].get("pieces_per_pack"):
            config["pieces_per_pack"] = configs[source_name]["pieces_per_pack"]
        configs[source_name] = config
        db.merge(AppSetting(key="product_configs", value=json.dumps(configs, ensure_ascii=False)))
        audit(db, "product.configured", f"Configurato prodotto {source_name} come {configured_name}")
        db.commit()
        try:
            import_legacy_product_identity(db)
        except Exception:  # noqa: BLE001 - il JSON resta la fonte compatibile
            db.rollback()
            log.exception("Dual-write identità prodotto per product_configs non riuscito")
        return configs[source_name]


@router.get("/product-tracking")
def product_tracking(db: Session = Depends(get_db)):
    setting = db.get(AppSetting, "product_tracking")
    try:
        value = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


@router.put("/product-tracking")
def update_product_tracking(payload: dict, db: Session = Depends(get_db)):
    source_name = str(payload.get("source_name") or "").strip()
    if len(source_name) < 2:
        raise HTTPException(400, "Nome prodotto obbligatorio")
    with identity_write_lock(db, expire=True):
        setting = db.get(AppSetting, "product_tracking")
        try:
            tracking = json.loads(setting.value) if setting and setting.value else {}
        except (TypeError, ValueError):
            tracking = {}
        if not isinstance(tracking, dict):
            tracking = {}
        enabled = bool(payload.get("enabled"))
        if enabled:
            tracking[source_name] = True
        else:
            tracking.pop(source_name, None)
        db.merge(AppSetting(key="product_tracking", value=json.dumps(tracking, ensure_ascii=False)))
        audit(db, "product.tracking_updated", f"Monitoraggio prezzo {'attivato' if enabled else 'disattivato'} per {source_name}")
        db.commit()
        try:
            import_legacy_product_identity(db)
        except Exception:  # noqa: BLE001 - il JSON resta la fonte compatibile
            db.rollback()
            log.exception("Dual-write identità prodotto per product_tracking non riuscito")
        return {"source_name": source_name, "enabled": enabled}


@router.get("/products/{product_id}")
def product_detail(product_id: int, db: Session = Depends(get_db)):
    product = db.get(Product, product_id)
    if not product: raise HTTPException(404, "Prodotto non trovato")
    history = db.execute(select(InvoiceRow, Invoice, Supplier).select_from(InvoiceRow).join(Invoice, InvoiceRow.invoice_id == Invoice.id).join(Supplier, Invoice.supplier_id == Supplier.id).where(InvoiceRow.product_id == product_id).order_by(Invoice.data)).all()
    return {"product": ProductOut.model_validate(product), "history": [{"date": i.data, "supplier": s.ragione_sociale, "quantity": r.quantita, "price": r.prezzo_unitario, "normalized_price": r.prezzo_normalizzato, "unit": r.unita_normalizzata, "invoice": i.numero, "invoice_id": i.id} for r, i, s in history]}


@router.get("/invoices")
def invoices(q: str = "", year: int | None = None, supplier_id: int | None = None, skip: int = 0, limit: int = Query(50, le=200), db: Session = Depends(get_db)):
    stmt = select(Invoice).options(selectinload(Invoice.supplier), selectinload(Invoice.rows))
    if q: stmt = stmt.join(Supplier).where((Invoice.numero.ilike(f"%{q}%")) | (Supplier.ragione_sociale.ilike(f"%{q}%")))
    if year: stmt = stmt.where(func.strftime("%Y", Invoice.data) == str(year))
    if supplier_id: stmt = stmt.where(Invoice.supplier_id == supplier_id)
    return [serialize_invoice(i) for i in db.scalars(stmt.order_by(Invoice.data.desc()).offset(skip).limit(limit)).unique().all()]


@router.post("/invoices")
def add_invoice(payload: InvoiceIn, force: bool = False, db: Session = Depends(get_db)):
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
    job = db.get(ImportJob, job_id)
    if not job or not job.payload_json: raise HTTPException(404, "Anteprima non trovata")
    if job.status == "completed": raise HTTPException(409, "Importazione già confermata")
    preview = json.loads(job.payload_json)
    if payload:
        preview["supplier"].update(payload.get("supplier", {})); preview["invoice"].update(payload.get("invoice", {}))
        if payload.get("rows") is not None: preview["rows"] = payload["rows"]
    supplier_data = preview["supplier"]
    supplier = None
    if supplier_data.get("partita_iva"):
        supplier = db.scalar(select(Supplier).where(Supplier.partita_iva == supplier_data["partita_iva"]))
    if not supplier:
        supplier = db.scalar(select(Supplier).where(Supplier.ragione_sociale == supplier_data["ragione_sociale"]))
    if not supplier:
        supplier = Supplier(**{k:v for k,v in supplier_data.items() if k in {"ragione_sociale","partita_iva","codice_fiscale","indirizzo","email","telefono","note"}}); db.add(supplier); db.flush()
    invoice_data = preview["invoice"]
    invoice_payload = InvoiceIn(supplier_id=supplier.id, numero=invoice_data["numero"], data=invoice_data["data"], imponibile=invoice_data["imponibile"], iva=invoice_data["iva"], totale=invoice_data["totale"], valuta=invoice_data.get("valuta", "EUR"), file_originale=job.filename, hash_file=job.file_hash, testo_estratto=preview.get("extracted_text"), rows=preview.get("rows", []))
    matches = duplicate_candidates(db, job.file_hash, invoice_payload.numero, invoice_payload.data, supplier.id, invoice_payload.totale)
    if matches and not force: raise HTTPException(409, {"message":"Possibile duplicato","matches":[x.id for x in matches]})
    invoice = create_invoice(db, invoice_payload); job.status = "completed"; audit(db, "import.completed", f"Importata fattura {invoice.numero}", entity_type="invoice", entity_id=invoice.id); db.commit()
    return {"ok": True, "invoice_id": invoice.id}


@router.get("/search")
def search(q: str, limit: int = Query(20, le=100), db: Session = Depends(get_db)): return {"query": q, "results": search_records(db, q, limit)}


@router.post("/ai/ask")
async def ask(payload: dict, db: Session = Depends(get_db)):
    question = str(payload.get("question", "")).strip()
    if not question: raise HTTPException(422, "Domanda vuota")
    records = search_records(db, question, 20)
    return await answer_with_ollama(question, records, db)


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
    rows = db.execute(select(func.strftime("%Y-%m", Invoice.data), func.sum(Invoice.totale)).group_by(func.strftime("%Y-%m", Invoice.data))).all()
    body = "mese;totale\n" + "\n".join(f"{m};{float(v):.2f}" for m, v in rows)
    return Response(body, media_type="text/csv", headers={"Content-Disposition": "attachment; filename=spesa-mensile.csv"})

