import hashlib
import io
import json
import secrets
import zipfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ..config import settings
from ..database import get_db
from ..central_service import central_invoice_upsert
from ..eye_services import apply_row_policies, create_price_alerts, ensure_invoice_metadata
from ..importers import parse_document
from ..models import ImportJob, Invoice, InvoiceRow, Supplier
from ..product_identity import get_product_identity_mode
from ..product_identity_integration import central_identity_contract, load_row_identities
from ..services import audit, build_invoice_payloads, create_invoice, duplicate_candidates

router = APIRouter(prefix="/api/eye/invoices", tags=["Eye Supremo invoices"])


def _require_import_allowed(db: Session) -> None:
    """D10 (roadmap rielaborata): import fatture solo amministrazione.

    Un PC designato ``consultation`` nel wizard bootstrap C5 può solo
    consultare le fatture: anteprima, lotto e conferma rispondono 403
    con codice dichiarato. Senza designazione vale il comportamento
    storico (PC non ancora classificato nel bootstrap).
    """
    from ..identity_bootstrap import require_invoice_import_allowed
    try:
        require_invoice_import_allowed(db)
    except ValueError as error:
        raise HTTPException(403, {
            "code": str(error),
            "message": ("Importazione fatture riservata al PC "
                        "amministrazione; questo PC è in sola "
                        "consultazione."),
        }) from error
ALLOWED = {".xml", ".txt", ".pdf"}
MAX_BATCH_FILES = 100
MAX_BATCH_ZIP_BYTES = 120 * 1024 * 1024
MAX_BATCH_UNCOMPRESSED_BYTES = 200 * 1024 * 1024


def _preview_bytes(filename: str, content: bytes, db: Session) -> dict:
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED:
        raise ValueError("Formato fattura supportato: XML, TXT o PDF")
    max_bytes = settings.max_upload_mb * 1024 * 1024
    if len(content) > max_bytes:
        raise ValueError(f"File troppo grande: massimo {settings.max_upload_mb} MB")
    digest = hashlib.sha256(content).hexdigest()
    safe_name = f"{secrets.token_hex(12)}{suffix}"
    path = settings.data_dir / "uploads" / safe_name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    job = ImportJob(filename=Path(filename).name, stored_path=str(path), file_hash=digest, status="preview")
    db.add(job)
    db.flush()
    try:
        preview = parse_document(path)
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)
        audit(db, "import.error", f"{job.filename}: {exc}", "error")
        raise ValueError(str(exc)) from exc
    matches = duplicate_candidates(db, file_hash=digest)
    preview.update({"job_id": job.id, "file_hash": digest, "filename": job.filename, "duplicate_matches": [i.id for i in matches]})
    job.payload_json = json.dumps(preview, ensure_ascii=False)
    audit(db, "import.preview", f"Anteprima Eye Supremo per {job.filename}")
    return preview


async def _collect_uploads(files: list[UploadFile]) -> tuple[list[tuple[str, bytes]], list[dict]]:
    documents: list[tuple[str, bytes]] = []
    rejected: list[dict] = []
    total_uncompressed = 0
    for upload in files:
        source_name = Path(upload.filename or "documento").name
        suffix = Path(source_name).suffix.lower()
        max_input = max(settings.max_upload_mb * 1024 * 1024, MAX_BATCH_ZIP_BYTES if suffix == ".zip" else 0)
        raw = await upload.read(max_input + 1)
        if len(raw) > max_input:
            limit = f"{MAX_BATCH_ZIP_BYTES // (1024 * 1024)} MB" if suffix == ".zip" else f"{settings.max_upload_mb} MB"
            rejected.append({"filename": source_name, "error": f"File/ZIP troppo grande: massimo {limit}"})
            continue
        if suffix == ".zip":
            try:
                with zipfile.ZipFile(io.BytesIO(raw)) as archive:
                    for member in archive.infolist():
                        if member.is_dir():
                            continue
                        member_name = Path(member.filename).name
                        member_suffix = Path(member_name).suffix.lower()
                        if member_suffix not in ALLOWED:
                            continue
                        if member.flag_bits & 0x1:
                            rejected.append({"filename": member_name, "error": "File ZIP cifrato non supportato"})
                            continue
                        if len(documents) >= MAX_BATCH_FILES:
                            rejected.append({"filename": member_name, "error": f"Limite lotto: {MAX_BATCH_FILES} fatture"})
                            continue
                        if member.file_size > settings.max_upload_mb * 1024 * 1024:
                            rejected.append({"filename": member_name, "error": f"File troppo grande: massimo {settings.max_upload_mb} MB"})
                            continue
                        total_uncompressed += member.file_size
                        if total_uncompressed > MAX_BATCH_UNCOMPRESSED_BYTES:
                            raise ValueError("Contenuto ZIP troppo grande dopo l'estrazione")
                        documents.append((member_name, archive.read(member)))
            except (zipfile.BadZipFile, ValueError) as exc:
                rejected.append({"filename": source_name, "error": str(exc) or "ZIP non valido"})
        elif suffix in ALLOWED:
            if len(documents) >= MAX_BATCH_FILES:
                rejected.append({"filename": source_name, "error": f"Limite lotto: {MAX_BATCH_FILES} fatture"})
            else:
                total_uncompressed += len(raw)
                if total_uncompressed > MAX_BATCH_UNCOMPRESSED_BYTES:
                    rejected.append({"filename": source_name, "error": "Lotto troppo grande"})
                else:
                    documents.append((source_name, raw))
        else:
            rejected.append({"filename": source_name, "error": "Formato supportato: XML, TXT, PDF o ZIP"})
    return documents, rejected


@router.post("/import/preview")
async def import_preview(file: UploadFile = File(...), db: Session = Depends(get_db)):
    _require_import_allowed(db)
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED:
        raise HTTPException(415, "Formato fattura supportato: XML, TXT o PDF")
    content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
    try:
        preview = _preview_bytes(file.filename or "documento", content, db)
        db.commit()
        return preview
    except ValueError as exc:
        db.commit()
        raise HTTPException(422, str(exc)) from exc


@router.post("/import/preview-batch")
async def import_preview_batch(files: list[UploadFile] = File(...), db: Session = Depends(get_db)):
    _require_import_allowed(db)
    if not files:
        raise HTTPException(400, "Seleziona almeno un file")
    documents, rejected = await _collect_uploads(files)
    items: list[dict] = [{"filename": item["filename"], "ok": False, "error": item["error"]} for item in rejected]
    for filename, content in documents:
        try:
            preview = _preview_bytes(filename, content, db)
            items.append({"filename": filename, "ok": True, "preview": preview})
        except ValueError as exc:
            items.append({"filename": filename, "ok": False, "error": str(exc)})
    db.commit()
    ready = sum(1 for item in items if item["ok"])
    failed = len(items) - ready
    return {"total": len(items), "ready": ready, "failed": failed, "limit": MAX_BATCH_FILES, "items": items}


@router.post("/import/{job_id}/confirm")
async def import_confirm(job_id: int, payload: dict | None = None, force: bool = False, db: Session = Depends(get_db)):
    _require_import_allowed(db)
    job = db.get(ImportJob, job_id)
    if not job or not job.payload_json:
        raise HTTPException(404, "Anteprima non trovata")
    if job.status == "completed":
        raise HTTPException(409, "Importazione già confermata")
    preview = json.loads(job.payload_json)
    if payload:
        preview["supplier"].update(payload.get("supplier", {}))
        preview["invoice"].update(payload.get("invoice", {}))
        if payload.get("rows") is not None:
            preview["rows"] = payload["rows"]
    # Un file può contenere più documenti FatturaPA (più Body, testata
    # condivisa): la preview li dichiara in `documents` e la conferma li
    # importa TUTTI come fatture distinte. Preview senza `documents`
    # (PDF/TXT/legacy) = un solo documento dai campi top-level. Le
    # modifiche da payload valgono per il primo documento (quello in
    # anteprima). source_hash centrale: il primo documento usa l'hash del
    # file (comportamento storico), i successivi un suffisso `#docN`,
    # così gli upsert centrali non si sovrascrivono e le row_key restano
    # uniche (stessa formula source_hash:posizione).
    documents = preview.get("documents") or [
        {"supplier": preview["supplier"], "invoice": preview["invoice"], "rows": preview.get("rows", [])}
    ]
    if payload:
        documents[0] = {"supplier": preview["supplier"], "invoice": preview["invoice"], "rows": preview.get("rows", [])}
    # Validazione completa PRIMA di creare fornitore/fatture: dati
    # corretti a mano invalidi → 422 comprensibile e nessun record
    # parziale (prima la costruzione esplodeva in 500 dopo aver già
    # creato il fornitore).
    try:
        invoice_payloads = build_invoice_payloads(
            documents, supplier_id=0, file_originale=job.filename,
            hash_file=job.file_hash, testo_estratto=preview.get("extracted_text"),
        )
    except ValueError as exc:
        db.rollback()
        raise HTTPException(422, str(exc)) from exc
    supplier_data = preview["supplier"]
    supplier = db.scalar(select(Supplier).where(Supplier.partita_iva == supplier_data.get("partita_iva"))) if supplier_data.get("partita_iva") else None
    if not supplier:
        supplier = db.scalar(select(Supplier).where(Supplier.ragione_sociale == supplier_data["ragione_sociale"]))
    if not supplier:
        supplier = Supplier(**{k: v for k, v in supplier_data.items() if k in {"ragione_sociale", "partita_iva", "codice_fiscale", "indirizzo", "email", "telefono", "note"}})
        db.add(supplier)
        db.flush()
    for candidate in invoice_payloads:
        candidate.supplier_id = supplier.id
    if not force:
        # Controlli duplicato PRIMA di creare qualsiasi fattura: hash del
        # file già importato oppure identità (numero/data/fornitore/
        # totale) di un documento già presente in archivio.
        hash_matches = duplicate_candidates(db, file_hash=job.file_hash)
        if hash_matches:
            raise HTTPException(409, {"message": "Possibile duplicato", "matches": [x.id for x in hash_matches]})
        for candidate in invoice_payloads:
            identity_matches = duplicate_candidates(db, numero=candidate.numero, data=candidate.data, supplier_id=supplier.id, totale=candidate.totale)
            if identity_matches:
                raise HTTPException(409, {"message": "Possibile duplicato", "matches": [x.id for x in identity_matches]})
    results = []
    for doc_index, invoice_payload in enumerate(invoice_payloads):
        doc_source_hash = job.file_hash if doc_index == 0 else f"{job.file_hash}#doc{doc_index + 1}"
        invoice = create_invoice(db, invoice_payload)
        invoice = db.scalar(select(Invoice).options(selectinload(Invoice.rows)).where(Invoice.id == invoice.id))
        ensure_invoice_metadata(db, invoice, None)
        apply_row_policies(db, invoice)
        job.status = "completed"
        db.commit()
        invoice = db.scalar(select(Invoice).options(selectinload(Invoice.rows).selectinload(InvoiceRow.policy)).where(Invoice.id == invoice.id))
        alerts = create_price_alerts(db, invoice)
        audit(db, "import.completed", f"Importata fattura {invoice.numero} nell'archivio centrale Apice", entity_type="invoice", entity_id=invoice.id)
        db.commit()
        identity_mode = get_product_identity_mode(db)
        row_identities = load_row_identities(db, [r.id for r in invoice.rows])
        central_rows = []
        # Ordine deterministico per id locale: lo stesso usato da
        # row_assertion_payload per row_index/row_key.
        for row_index, r in enumerate(sorted(invoice.rows, key=lambda item: item.id)):
            match, product = row_identities.get(r.id, (None, None))
            central_rows.append({
                # C6: chiave stabile della riga centrale, stessa formula
                # dell'asserzione riga (source_hash:posizione per id locale).
                # Questo è l'unico punto di import XML (amministrazione):
                # gli altri PC non producono righe né asserzioni proprie.
                "row_key": f"{doc_source_hash}:{row_index}",
                "row_index": row_index,
                "descrizione_originale": r.descrizione_originale,
                "descrizione_normalizzata": r.descrizione_normalizzata,
                "quantita": str(r.quantita),
                "unita_originale": r.unita_originale,
                "unita_normalizzata": r.unita_normalizzata,
                "prezzo_unitario": str(r.prezzo_unitario),
                "totale_riga": str(r.totale_riga),
                "aliquota_iva": str(r.aliquota_iva) if r.aliquota_iva is not None else None,
                "prezzo_normalizzato": str(r.prezzo_normalizzato) if r.prezzo_normalizzato is not None else None,
                "confidence": float(r.confidence),
                "codice_articolo_fornitore": r.codice_articolo_fornitore,
                "codice_articolo_normalizzato": r.codice_articolo_normalizzato,
                # Contratto product-identity-v1: da C6 il gateway valida il
                # contratto fail-closed e persiste UUID/stato sulle colonne
                # identità della riga centrale (solo identità applicata
                # affidabile in `on` e prodotto presente nel registro
                # centrale); in caso contrario la riga resta senza identità
                # affidabile e l'asserzione viaggia come evento separato.
                "product_identity": central_identity_contract(
                    mode=identity_mode, row=r, match=match, product=product, supplier=supplier
                ),
            })
        # Destinazione dall'InvoiceMeta locale: all'import e' in genere non
        # ancora assegnata (None) e viene scelta dopo da /invoice-destinations;
        # a ogni (re-)upsert il valore corrente viene inviato e il gateway
        # aggiorna la riga centrale esistente (on conflict su source_hash).
        destination_hotel = (
            invoice.meta.hotel.code
            if invoice.meta is not None and invoice.meta.hotel is not None
            else None
        )
        central = await central_invoice_upsert(source_hash=doc_source_hash, source_filename=job.filename,
            supplier={"ragione_sociale": supplier.ragione_sociale, "partita_iva": supplier.partita_iva, "codice_fiscale": supplier.codice_fiscale},
            invoice={"numero": invoice.numero, "data": invoice.data.isoformat(), "imponibile": str(invoice.imponibile), "iva": str(invoice.iva), "totale": str(invoice.totale), "valuta": invoice.valuta},
            rows=central_rows,
            destination_hotel=destination_hotel)
        results.append({"invoice_id": invoice.id, "alerts_created": len(alerts), "central_sync": central})
    first = results[0]
    return {"ok": True, "invoice_id": first["invoice_id"], "invoice_ids": [r["invoice_id"] for r in results], "documents_imported": len(results), "alerts_created": sum(r["alerts_created"] for r in results), "central_sync": first["central_sync"]}
