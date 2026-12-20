import json
import re
import hashlib
import secrets
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from fastapi import APIRouter, BackgroundTasks, Depends, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from ..ai_service import eye_ai_answer
from ..config import settings
from ..central_service import central_identity_catalog_compare, central_identity_coverage, central_identity_product_detail, central_identity_product_page, central_invoice_detail, central_invoice_search, central_product_detail, central_supplier_detail, central_supplier_page, configured as central_configured, get_central_catalog_uuid_mode
from ..central_cache import cache_status, cached_row_search, cached_search, refresh_central_cache
from ..central_service import central_review_upsert
from ..local_cache_bootstrap import bootstrap_status, run_local_cache_bootstrap, schedule_bootstrap
from ..review_cache import cached_review_search, refresh_review_cache, review_cache_status
from ..review_sheet_sync import sync_review_defects
from ..review_sync import review_sync_summary, set_review_state
from ..database import SessionLocal, get_db
from ..eye_services import (
    add_review, ensure_invoice_metadata, is_plausible_room_code,
    review_rankings, room_rating_timeline, seed_eye_supremo, classify_review_text,
)
from ..models import (
    Alert, AppSetting, AuditLog, ImportJob, EmergingTheme, Hotel, Invoice, InvoiceMeta, InvoiceRow, InvoiceRowPolicy, Product, Review, ReviewCategory,
    ReviewTag, Room, Supplier, CentralInvoiceCache, CentralReviewCache, RoleExclusion, UserProfile,
)
from ..normalization import escape_like, like_contains_pattern, normalize_text
from ..product_identity import get_product_identity_mode, visible_products_clause
from ..product_identity_integration import (
    central_identity_badge,
    central_search_identity_meta,
    identity_mode_semantics,
    load_row_identities,
    product_identity_payloads,
    resolve_product_reference,
    row_identity_payload,
    finite_float,
    sanitize_canonical_names,
    validate_central_identity_contract,
)
from ..review_importers import (clean_review_text, extract_category_scores, normalized_review_rating,
                                normalized_source, parse_review_document, review_identity, split_review_blocks)
from ..sync_service import push_to_supabase, sync_configuration
from ..services import audit

router = APIRouter(prefix="/api/eye", tags=["Eye Supremo"])


def _valid_room(code: str | None) -> str | None:
    """Criterio unico di plausibilità camera (`is_plausible_room_code`): 3–4 cifre
    con eventuale lettera finale (es. 325, 4407, 1108A). Parole come «pulita» o
    «super» e codici di 1–2 cifre (voti letti per errore) non sono camere:
    la recensione risulta senza camera, come nel motore web."""
    value = (code or "").strip()
    return value if is_plausible_room_code(value) else None


def _review_payload(review: Review, *, review_id=None, text: str | None = None, date_value: str | None = None,
                    room_code: str | None = None, author: str | None = None, source: str | None = None,
                    rating: float | None = None, tags: list[dict] | None = None, inherit_room: bool = True) -> dict:
    return {
        "id": review.id if review_id is None else review_id,
        "hotel": review.hotel.name,
        "hotel_code": review.hotel.code,
        "room": _valid_room(room_code if room_code is not None else (review.room.code if review.room and inherit_room else None)),
        "author": author if author is not None else review.author,
        "source": source if source is not None else review.source,
        "rating": rating if rating is not None else (float(review.rating) if review.rating is not None else None),
        "date": date_value or review.date.isoformat(),
        "text": clean_review_text(text if text is not None else review.text),
        "scores": extract_category_scores(text if text is not None else review.text, source if source is not None else review.source),
        "tags": tags if tags is not None else [{"category": t.category.name, "polarity": t.polarity, "confidence": float(t.confidence)} for t in review.tags],
    }


def _expanded_review_payloads(review: Review) -> list[dict]:
    """Expose legacy digest emails as separate review rows without losing originals."""
    blocks = split_review_blocks(review.text, review.date.isoformat(), review.source or "email", review.author, review.raw_file or "")
    if len(blocks) <= 1:
        block = blocks[0] if blocks else {}
        try:
            block_rating = float(str(block["rating"]).replace(",", ".")) if block.get("rating") is not None else None
        except (TypeError, ValueError):
            block_rating = None
        payload = _review_payload(
            review,
            room_code=block.get("room_code"),
            author=block.get("author"),
            source=block.get("source"),
            rating=block_rating,
            date_value=block.get("date") or review.date.isoformat(),
        )
        # Il voto nel testo ha la precedenza; se manca (recensione già separata) vale quello salvato.
        payload["rating"] = block_rating if block_rating is not None else (float(review.rating) if review.rating is not None else None)
        return [_finalize_review_payload(payload, review.id)]
    expanded = []
    for index, block in enumerate(blocks, start=1):
        try:
            block_rating = float(str(block["rating"]).replace(",", ".")) if block.get("rating") is not None else None
        except (TypeError, ValueError):
            block_rating = None
        payload = _review_payload(
            review,
            review_id=f"{review.id}:part:{index}",
            text=block.get("text") or "",
            date_value=block.get("date") or review.date.isoformat(),
            room_code=block.get("room_code"),
            author=block.get("author"),
            source=block.get("source"),
            rating=block_rating,
            tags=[],
            inherit_room=False,  # la camera salvata sull'intera email non vale per le singole recensioni
        )
        # ``None`` means the individual block has no recognized score; do not
        # inherit the digest-level score from the parent email.
        payload["rating"] = block_rating
        expanded.append(_finalize_review_payload(payload, review.id))
    return expanded


def _finalize_review_payload(payload: dict, raw_review_id: int) -> dict:
    source = normalized_source(payload.get("source"))
    raw_rating = payload.get("rating")
    rating = normalized_review_rating(raw_rating, source)
    payload["source"] = source
    payload["rating"] = rating
    payload["raw_review_id"] = raw_review_id
    payload["normalized_key"] = review_identity(
        hotel_code=payload.get("hotel_code"), review_date=payload.get("date"),
        room_code=payload.get("room"), source=source, rating=rating,
        text=payload.get("text") or "",
    )
    payload["valid"] = bool(clean_review_text(payload.get("text") or "")) and source is not None
    payload["excluded_reason"] = None if payload["valid"] else "testo o fonte non riconosciuti"
    if raw_rating is not None and rating is None:
        payload["valid"] = False
        payload["excluded_reason"] = "voto fuori scala o non leggibile"
    return payload


def _review_stats(db: Session, hotel_code: str | None = None) -> dict:
    stmt = select(Review).options(selectinload(Review.hotel), selectinload(Review.room))
    if hotel_code:
        stmt = stmt.join(Hotel, Review.hotel_id == Hotel.id).where(Hotel.code == hotel_code)
    raw_reviews = db.scalars(stmt).all()
    seen: set[str] = set()
    expanded = normalized = duplicates = excluded = valid_votes = without_room = without_rating = 0
    for review in raw_reviews:
        for payload in _expanded_review_payloads(review):
            expanded += 1
            if not payload.get("valid"):
                excluded += 1
                continue
            key = payload["normalized_key"]
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            normalized += 1
            if payload.get("rating") is not None:
                valid_votes += 1
            else:
                without_rating += 1
            if not payload.get("room"):
                without_room += 1
    return {"raw": len(raw_reviews), "expanded": expanded, "normalized": normalized,
            "valid": normalized, "excluded": excluded, "duplicates": duplicates,
            "valid_votes": valid_votes, "without_room": without_room,
            "without_rating": without_rating}


def current_role(x_eye_role: str = Header(default="developer", alias="X-Eye-Role")) -> str:
    role = x_eye_role.strip().lower()
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Ruolo non valido")
    return role


def current_username(x_eye_user: str = Header(default="", alias="X-Eye-User")) -> str:
    return x_eye_user.strip().lower()


def allowed_hotel_ids(db: Session, role: str, username: str) -> set[int] | None:
    # Permessi unificati: ogni profilo attivo vede tutti gli hotel.
    return None


def hotel_from_code(db: Session, code: str) -> Hotel:
    hotel = db.scalar(select(Hotel).where(Hotel.code == code))
    if not hotel:
        raise HTTPException(404, "Hotel non trovato")
    return hotel


def require_hotel_access(db: Session, hotel: Hotel, role: str, username: str):
    allowed = allowed_hotel_ids(db, role, username)
    if allowed is not None and hotel.id not in allowed:
        raise HTTPException(403, "Hotel non assegnato a questo utente")


@router.get("/reviews/stats")
def review_stats(hotel_code: str | None = None, role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    if hotel_code:
        require_hotel_access(db, hotel_from_code(db, hotel_code), role, username)
    return _review_stats(db, hotel_code)


@router.get("/hotels")
def hotels(role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    stmt = select(Hotel).where(Hotel.active.is_(True))
    allowed = allowed_hotel_ids(db, role, username)
    if allowed is not None:
        if not allowed:
            return []
        stmt = stmt.where(Hotel.id.in_(allowed))
    return db.scalars(stmt.order_by(Hotel.name)).all()


@router.get("/users")
def users(role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Profilo non autorizzato")
    return db.scalars(select(UserProfile).order_by(UserProfile.id)).all()


@router.get("/role-exclusions")
def exclusions(role_name: str | None = None, role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        role_name = role
    stmt = select(RoleExclusion)
    if role_name:
        stmt = stmt.where(RoleExclusion.role_name == role_name)
    return db.scalars(stmt.order_by(RoleExclusion.role_name, RoleExclusion.exclusion_type, RoleExclusion.value)).all()


@router.post("/role-exclusions")
def add_exclusion(payload: dict, role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Profilo non autorizzato")
    raise HTTPException(410, "I livelli utente sono stati eliminati: le esclusioni per livello non sono più utilizzate")


@router.post("/ai/ask")
async def ask_eye(payload: dict, role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    question = str(payload.get("question", "")).strip()
    if not question:
        raise HTTPException(422, "Domanda vuota")
    hotel_id = None
    if payload.get("hotel_code"):
        hotel = hotel_from_code(db, str(payload["hotel_code"])); require_hotel_access(db, hotel, role, username); hotel_id = hotel.id
    return await eye_ai_answer(db, question, role_name=role, hotel_id=hotel_id)


@router.post("/invoices/{invoice_id}/hotel/{hotel_code}")
def assign_invoice_hotel(invoice_id: int, hotel_code: str, role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    inv = db.get(Invoice, invoice_id)
    if not inv:
        raise HTTPException(404, "Fattura non trovata")
    hotel = hotel_from_code(db, hotel_code)
    meta = ensure_invoice_metadata(db, inv, hotel.id); db.commit(); db.refresh(meta)
    return {"ok": True, "invoice_id": invoice_id, "destination": hotel.name, "sync_uuid": meta.sync_uuid}


RATING_SCALE = {"booking": 10, "google": 5, "tripadvisor": 5}


def _parse_rating(value, source: str | None) -> Decimal | None:
    """Voto da testo: accetta la virgola decimale e scarta valori illeggibili o fuori scala."""
    if value is None or str(value).strip() == "":
        return None
    try:
        rating = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    scale = RATING_SCALE.get((source or "").strip().lower(), 10)
    return rating if rating.is_finite() and 0 <= rating <= scale else None


def _already_imported(db: Session, hotel_id: int, review_date: date, room_code: str | None, source: str | None, text: str) -> bool:
    """Una recensione identica (hotel, data, camera, fonte e testo) non viene importata due volte."""
    stmt = select(Review.id).where(
        Review.hotel_id == hotel_id, Review.date == review_date, Review.text == text,
        (Review.source == source) if source else Review.source.is_(None),
    )
    if room_code:
        stmt = stmt.join(Room, Review.room_id == Room.id).where(Room.code == room_code)
    else:
        stmt = stmt.where(Review.room_id.is_(None))
    if db.scalar(stmt.limit(1)) is not None:
        return True
    # Le email importate con le versioni vecchie sono salvate intere in un solo record:
    # una recensione già contenuta in un record dello stesso hotel conta come già presente.
    clean = text.strip()
    if len(clean) >= 60:
        contained = select(Review.id).where(Review.hotel_id == hotel_id, Review.text.contains(clean, autoescape=True)).limit(1)
        return db.scalar(contained) is not None
    return False


@router.post("/reviews/import/{hotel_code}")
async def import_reviews(hotel_code: str, files: list[UploadFile] = File(...), role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    hotel = hotel_from_code(db, hotel_code); require_hotel_access(db, hotel, role, username)
    imported, errors, skipped, skipped_files = [], [], 0, 0
    seen_files: set[str] = set()
    existing_keys = {
        payload["normalized_key"]
        for review in db.scalars(select(Review).where(Review.hotel_id == hotel.id)).all()
        for payload in _expanded_review_payloads(review)
        if payload.get("valid")
    }
    if len(files) > 200:
        errors.append({"file": None, "error": f"Caricati al massimo 200 file per volta: {len(files) - 200} non elaborati, ricaricali separatamente"})
    for file in files[:200]:
        suffix = Path(file.filename or "").suffix.lower()
        if suffix not in {".msg", ".eml", ".txt"}:
            errors.append({"file": file.filename, "error": "Formato recensione supportato: MSG, EML o TXT"}); continue
        content = await file.read(settings.max_upload_mb * 1024 * 1024 + 1)
        if len(content) > settings.max_upload_mb * 1024 * 1024:
            errors.append({"file": file.filename, "error": "File troppo grande"}); continue
        digest = hashlib.sha256(content).hexdigest()
        if digest in seen_files:
            skipped_files += 1  # stesso file selezionato due volte nello stesso caricamento
            continue
        seen_files.add(digest)
        safe = settings.data_dir / "reviews" / f"{secrets.token_hex(12)}{suffix}"
        safe.write_bytes(content)
        try:
            parsed_reviews = parse_review_document(safe)
            if not parsed_reviews:
                errors.append({"file": file.filename, "error": "Nessuna recensione riconosciuta nel messaggio"}); continue
            file_count = 0
            for index, parsed in enumerate(parsed_reviews, start=1):
                # Un blocco difettoso non deve far perdere le altre recensioni dello stesso file.
                try:
                    review_date = date.fromisoformat(parsed["date"])
                    rating = _parse_rating(parsed.get("rating"), parsed.get("source"))
                    if parsed.get("rating") and rating is None:
                        errors.append({"file": file.filename, "error": f"Recensione {index}: voto «{parsed['rating']}» non valido, salvata senza voto"})
                    key = review_identity(hotel_code=hotel.code, review_date=review_date.isoformat(),
                                          room_code=parsed.get("room_code"), source=parsed.get("source"),
                                          rating=rating, text=parsed["text"])
                    if key in existing_keys or _already_imported(db, hotel.id, review_date, parsed.get("room_code"), parsed.get("source"), parsed["text"]):
                        skipped += 1
                        continue
                    review = add_review(db, hotel_id=hotel.id, text=parsed["text"], review_date=review_date, rating=rating,
                                        room_code=parsed.get("room_code"), source=parsed.get("source"), author=parsed.get("author"), raw_file=parsed.get("raw_file"))
                    imported.append(review.id); file_count += 1; existing_keys.add(key)
                    sheet_result = await sync_review_defects(db, review)
                    if sheet_result.get("enabled") and not sheet_result.get("sent"):
                        errors.append({"file": file.filename, "error": f"Recensione locale salvata, foglio difetti: {sheet_result.get('message', 'sync non riuscita')}"})
                    if central_configured():
                        try:
                            sync_result = await central_review_upsert({"sync_uuid": review.sync_uuid, "hotel_code": hotel.code, "review_date": review.date.isoformat(), "source": review.source, "author": review.author, "rating": float(review.rating) if review.rating is not None else None, "room_code": parsed.get("room_code"), "text": review.text})
                            if not sync_result.get("synced"):
                                errors.append({"file": file.filename, "review_id": review.id, "error": f"Recensione locale salvata, sync centrale non completato: {sync_result.get('message') or 'Supabase non disponibile; resta in coda locale'}"})
                            else:
                                set_review_state(db, review, "sincronizzato")
                                db.commit()
                        except Exception as sync_exc:
                            errors.append({"file": file.filename, "review_id": review.id, "error": f"Recensione locale salvata, sync centrale: {sync_exc}"})
                except Exception as block_exc:
                    db.rollback()
                    errors.append({"file": file.filename, "error": f"Recensione {index} non importata: {block_exc}"})
        except Exception as exc:
            errors.append({"file": file.filename, "error": str(exc)})
    for error in errors:
        audit(db, "import.error", f"Recensioni {hotel.name}: {error.get('error', 'errore import')}", "error")
    if errors:
        db.commit()
    return {"hotel": hotel.name, "imported": len(imported), "skipped_duplicates": skipped, "skipped_duplicate_files": skipped_files, "review_ids": imported, "errors": errors}


@router.get("/reviews")
def reviews(hotel_code: str | None = None, q: str = "", limit: int | None = Query(None, ge=1), background_tasks: BackgroundTasks = None, role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    stmt = select(Review).options(selectinload(Review.hotel), selectinload(Review.room), selectinload(Review.tags).selectinload(ReviewTag.category))
    if hotel_code:
        hotel = hotel_from_code(db, hotel_code); require_hotel_access(db, hotel, role, username); stmt = stmt.where(Review.hotel_id == hotel.id)
    else:
        allowed = allowed_hotel_ids(db, role, username)
        if allowed is not None:
            if not allowed: return []
            stmt = stmt.where(Review.hotel_id.in_(allowed))
    if q:
        stmt = stmt.where(Review.text.ilike(like_contains_pattern(q), escape="\\"))
    ordered = stmt.order_by(Review.date.desc())
    # Do not apply the database limit before expansion: one legacy email can
    # contain many reviews and would otherwise hide them from the archive.
    items = db.scalars(ordered).unique().all()
    result = []
    seen_expanded: set[str] = set()
    for review in items:
        for payload in _expanded_review_payloads(review):
            # Legacy archives may not have persisted ReviewTag rows yet. Keep
            # the historical view useful by applying the same deterministic
            # classifier to the cleaned review text on read.
            if not payload.get("tags") and payload.get("text"):
                payload["tags"] = [
                    {"category": tag["category"], "polarity": tag["polarity"], "confidence": float(tag["confidence"])}
                    for tag in classify_review_text(db, payload["text"], review.hotel_id)
                ]
            if q:
                haystack = f"{payload['text']} {payload.get('room') or ''} {payload['hotel']}".lower()
                if q.lower() not in haystack:
                    continue
            if not payload.get("valid"):
                continue
            identity = payload["normalized_key"]
            if identity in seen_expanded:
                continue
            seen_expanded.add(identity)
            result.append(payload)
    cached = db.scalars(select(CentralReviewCache)).all()
    fetch_limit = limit if limit is not None else 500
    status = review_cache_status(db)
    # Cache PC first; sync Supabase solo in background. Legacy digest emails
    # are expanded before the limit so individual reviews are not hidden.
    if background_tasks is not None and central_configured():
        background_tasks.add_task(refresh_review_cache)
    if status["count"] and len(result) < fetch_limit:
        local_ids = {r.sync_uuid for r in items if r.sync_uuid}
        allowed_codes = None
        if hotel_code:
            allowed_codes = {hotel_code}
        else:
            allowed = allowed_hotel_ids(db, role, username)
            if allowed is not None:
                allowed_codes = {h.code for h in db.scalars(select(Hotel).where(Hotel.id.in_(allowed))).all()} if allowed else set()
        cached_items = cached_review_search(
            db,
            q,
            hotel_code=hotel_code,
            limit=fetch_limit - len(result),
            exclude_sync_uuids=local_ids,
        )
        for item in cached_items:
            if allowed_codes is not None and item.get("hotel_code") not in allowed_codes:
                continue
            cache_payload = _finalize_review_payload({
                "id": f"cache:{item['sync_uuid']}",
                "hotel": item.get("hotel") or item.get("hotel_code"),
                "hotel_code": item.get("hotel_code"),
                "room": item.get("room"),
                "author": item.get("author"),
                "source": item.get("source"),
                "rating": item.get("rating"),
                "date": item.get("date"),
                "text": item.get("text"),
                "tags": [],
                "origin": "sqlite-cache",
            }, 0)
            if not cache_payload["valid"] or cache_payload["normalized_key"] in seen_expanded:
                continue
            seen_expanded.add(cache_payload["normalized_key"])
            result.append(cache_payload)
    return result[:limit] if limit is not None else result


@router.post("/reviews/sync")
async def reviews_sync(role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}: raise HTTPException(403, "Permesso insufficiente")
    push = {"configured": central_configured(), "attempted": 0, "synced": 0, "errors": []}
    if central_configured():
        reviews = db.scalars(select(Review).options(selectinload(Review.hotel), selectinload(Review.room))).all()
        for review in reviews:
            push["attempted"] += 1
            try:
                result = await central_review_upsert({
                    "sync_uuid": review.sync_uuid,
                    "hotel_code": review.hotel.code,
                    "review_date": review.date.isoformat(),
                    "source": review.source,
                    "author": review.author,
                    "rating": float(review.rating) if review.rating is not None else None,
                    "room_code": review.room.code if review.room else None,
                    "text": review.text,
                })
                if result.get("synced"):
                    push["synced"] += 1
                else:
                    push["errors"].append({"review_id": review.id, "error": result.get("message") or "Supabase centrale non configurato"})
            except Exception as exc:
                push["errors"].append({"review_id": review.id, "error": str(exc)})
    pull = await refresh_review_cache()
    return {"push": push, "pull": pull}


@router.post("/reviews/sync/push")
async def reviews_sync_push(role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}: raise HTTPException(403, "Permesso insufficiente")
    from ..review_cache import push_local_reviews
    result = await push_local_reviews(db)
    if result["pushed"]:
        try: await refresh_review_cache()
        except Exception: pass
    return result


@router.get("/reviews/sync/status")
def reviews_sync_status(role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}: raise HTTPException(403, "Permesso insufficiente")
    summary = review_sync_summary(db)
    db.commit()
    return {"configured": central_configured(), **review_cache_status(db), "review_sync": summary}


@router.get("/data-health")
def data_health(role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Riepilogo leggibile della qualità e della disponibilità dei dati locali."""
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    review_stats = _review_stats(db)
    review_sync = review_sync_summary(db)
    invoice_meta = db.scalars(select(InvoiceMeta)).all()
    invoice_sync_counts = {status: sum(1 for item in invoice_meta if item.sync_status == status)
                           for status in {"local", "inviato", "sincronizzato", "conflitto"}}
    visible_products = visible_products_clause(db)
    products_stmt = select(func.count()).select_from(Product)
    if visible_products is not None:
        products_stmt = products_stmt.where(visible_products)
    hidden_legacy_products = 0
    if visible_products is not None:
        hidden_legacy_products = db.scalar(
            select(func.count()).select_from(Product).where(Product.source == "legacy_group")
        ) or 0
    local = {
        "invoices": db.scalar(select(func.count()).select_from(Invoice)) or 0,
        "invoice_rows": db.scalar(select(func.count()).select_from(InvoiceRow)) or 0,
        "suppliers": db.scalar(select(func.count()).select_from(Supplier)) or 0,
        # Totale visibile coerente con off/shadow; i provvisori legacy
        # nascosti sono dichiarati a parte e non gonfiano il totale.
        "products": db.scalar(products_stmt) or 0,
        "products_legacy_hidden": hidden_legacy_products,
        "reviews_raw": review_stats["raw"],
        "reviews_valid": review_stats["valid"],
    }
    synchronized = (review_sync["counts"].get("sincronizzato", 0) + invoice_sync_counts.get("sincronizzato", 0))
    queued = (review_sync["queue_size"] + invoice_sync_counts.get("local", 0) + invoice_sync_counts.get("inviato", 0))
    conflicts = review_sync["counts"].get("conflitto", 0) + invoice_sync_counts.get("conflitto", 0)
    error_logs = db.scalars(select(AuditLog).where(AuditLog.event_type == "import.error").order_by(AuditLog.created_at.desc()).limit(10)).all()
    # Conteggio REALE degli errori import: prima `errors` era len() degli
    # ultimi 10 log caricati, presentato come totale nel KPI.
    import_error_total = db.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.event_type == "import.error")) or 0
    backup_logs = db.scalars(select(AuditLog).where(AuditLog.event_type == "backup.created").order_by(AuditLog.created_at.desc()).limit(5)).all()
    settings_map = {key: db.get(AppSetting, key) for key in ("central_sync_at", "central_review_sync_at")}
    db.commit()
    return {
        "generated_at": datetime.now().isoformat(),
        "local_records": {**local, "total": local["invoices"] + local["invoice_rows"] + local["suppliers"] + local["products"] + local["reviews_raw"]},
        "synchronized": {"total": synchronized, "reviews": review_sync["counts"].get("sincronizzato", 0), "invoices": invoice_sync_counts.get("sincronizzato", 0)},
        "sync": {"queued": queued, "conflicts": conflicts, "supabase_configured": central_configured(), "reviews": review_sync, "invoices": invoice_sync_counts},
        "imports": {"errors": import_error_total, "latest_errors_limit": 10, "latest_errors": [{"message": item.message, "created_at": item.created_at.isoformat() if item.created_at else None} for item in error_logs]},
        "reviews": {"without_room": review_stats["without_room"], "without_rating": review_stats["without_rating"]},
        "last_sync": {"invoices": settings_map["central_sync_at"].value if settings_map["central_sync_at"] else None, "reviews": settings_map["central_review_sync_at"].value if settings_map["central_review_sync_at"] else None},
        "backups": {"count": len(backup_logs), "latest": [{"message": item.message, "created_at": item.created_at.isoformat() if item.created_at else None} for item in backup_logs]},
    }


@router.get("/rankings")
def rankings(hotel_code: str | None = None, limit: int = Query(5, ge=1, le=25), role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    hotel_id = None
    if hotel_code:
        hotel = hotel_from_code(db, hotel_code); require_hotel_access(db, hotel, role, username); hotel_id = hotel.id
    return review_rankings(db, hotel_id=hotel_id, limit=limit)


@router.get("/rankings/by-hotel")
def rankings_by_hotel(limit: int = Query(5, ge=1, le=25), role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    allowed = allowed_hotel_ids(db, role, username)
    stmt = select(Hotel).where(Hotel.active.is_(True))
    if allowed is not None:
        if not allowed: return {}
        stmt = stmt.where(Hotel.id.in_(allowed))
    result = {}
    for hotel in db.scalars(stmt).all():
        result[hotel.code] = {"hotel": hotel.name, **review_rankings(db, hotel_id=hotel.id, limit=limit)}
    return result


@router.get("/rankings/timeline")
def rankings_timeline(hotel_code: str | None = None, role: str = Depends(current_role), username: str = Depends(current_username), db: Session = Depends(get_db)):
    hotel_id = None
    if hotel_code:
        hotel = hotel_from_code(db, hotel_code); require_hotel_access(db, hotel, role, username); hotel_id = hotel.id
    return {"rooms": room_rating_timeline(db, hotel_id=hotel_id)}


@router.get("/emerging-themes")
def emerging_themes(status: str = "candidate", db: Session = Depends(get_db)):
    stmt = select(EmergingTheme).where(EmergingTheme.status == status).order_by(EmergingTheme.occurrences.desc(), EmergingTheme.last_seen.desc())
    return db.scalars(stmt.limit(200)).all()


@router.post("/emerging-themes/{theme_id}/approve")
def approve_theme(theme_id: int, role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Profilo non autorizzato")
    theme = db.get(EmergingTheme, theme_id)
    if not theme:
        raise HTTPException(404, "Tema non trovato")
    category = db.scalar(select(ReviewCategory).where(ReviewCategory.name == theme.name))
    if not category:
        category = ReviewCategory(name=theme.name, auto_learned=True); db.add(category); db.flush()
    theme.status = "approved"; theme.merged_into_id = category.id; db.commit()
    return {"ok": True, "category_id": category.id, "name": category.name}


@router.get("/alerts")
def alerts(unread_only: bool = False, limit: int = Query(100, le=500), db: Session = Depends(get_db)):
    stmt = select(Alert)
    if unread_only:
        stmt = stmt.where(Alert.is_read.is_(False), Alert.resolved.is_(False))
    items = db.scalars(stmt.order_by(Alert.created_at.desc()).limit(limit)).all()
    if items:
        return items
    # Central imports do not create local Alert rows. Expose a factual,
    # non-actionable notice so the tab reflects the shared archive too.
    central = list(db.scalars(select(CentralInvoiceCache)).all())
    credits = [x for x in central if float(x.total or 0) < 0]
    if credits and not unread_only:
        amount = sum(float(x.total or 0) for x in credits)
        return [{"id": "central-credit-notes", "hotel_id": None, "kind": "accounting", "severity": "info", "title": "Note di accredito escluse dai totali", "description": f"{len(credits)} documenti per {abs(amount):.2f} € sono esclusi dalla spesa.", "is_read": True, "resolved": True, "created_at": max(x.invoice_date for x in credits).isoformat()}]
    return []


@router.post("/alerts/{alert_id}/read")
def mark_alert_read(alert_id: int, db: Session = Depends(get_db)):
    item = db.get(Alert, alert_id)
    if not item:
        raise HTTPException(404, "Alert non trovato")
    item.is_read = True; db.commit(); return {"ok": True}


@router.get("/sync/status")
def sync_status():
    return sync_configuration()


@router.get("/central/status")
def central_status():
    return {"configured": central_configured(), "remote": "Supabase", "dataset": "eye_central_invoice_search"}


@router.get("/central/invoices")
async def central_invoices(q: str = "", limit: int = Query(50, ge=1, le=5000), offset: int = Query(0, ge=0), identity_preview_offset: int = Query(0, ge=0), background_tasks: BackgroundTasks = None, role: str = Depends(current_role)):
    # identity_preview_offset pagina solo la preview shadow, separata
    # da offset/limit principali; conteggi su tutto il pool dichiarato.
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        status = cache_status(db)
        if status["count"]:
            # Cache PC first: più veloce di Supabase; sync solo in background.
            if background_tasks is not None and central_configured():
                background_tasks.add_task(refresh_central_cache)
            if q.strip():
                row_page = cached_row_search(
                    db, q, limit=limit, offset=offset,
                    identity_preview_offset=identity_preview_offset,
                )
                if row_page.get("total") or row_page.get("identity_preview_total"):
                    return {
                        "enabled": True,
                        "local": True,
                        "items": row_page["items"],
                        "count": row_page["count"],
                        "total": row_page["total"],
                        "offset": row_page["offset"],
                        "limit": row_page["limit"],
                        "suppliers": row_page.get("suppliers") or [],
                        "supplier_count": row_page.get("supplier_count") or 0,
                        # Identità/conteggi reliable/would-include su
                        # tutto il match set cache, non solo la pagina.
                        "suppliers_reliable": row_page.get("suppliers_reliable") or [],
                        "supplier_count_reliable": row_page.get("supplier_count_reliable") or 0,
                        "suppliers_would_include": row_page.get("suppliers_would_include") or [],
                        "supplier_count_would_include": row_page.get("supplier_count_would_include") or 0,
                        "identity": row_page.get("identity"),
                        "counts_basis": row_page.get("counts_basis") or (row_page.get("identity") or {}).get("counts_basis"),
                        "identity_preview_results": row_page.get("identity_preview_results") or [],
                        "identity_preview_total": row_page.get("identity_preview_total") or 0,
                        "identity_preview_returned": row_page.get("identity_preview_returned") or 0,
                        "identity_preview_offset": row_page.get("identity_preview_offset", offset),
                        "identity_preview_limit": row_page.get("identity_preview_limit", limit),
                        "identity_preview_has_more": bool(row_page.get("identity_preview_has_more")),
                        "identity_preview_has_more_known": bool(row_page.get("identity_preview_has_more_known")),
                        "identity_preview_has_more_unknown": bool(row_page.get("identity_preview_has_more_unknown")),
                        "identity_preview_next_offset": row_page.get("identity_preview_next_offset"),
                        "identity_preview_offset_beyond_pool": bool(row_page.get("identity_preview_offset_beyond_pool")),
                        "identity_preview_truncated": bool(row_page.get("identity_preview_truncated")),
                        "identity_preview_suppliers": row_page.get("identity_preview_suppliers") or [],
                        "identity_preview_supplier_count": row_page.get("identity_preview_supplier_count") or 0,
                        "identity_preview_suppliers_would_include": row_page.get("identity_preview_suppliers_would_include") or [],
                        "identity_preview_supplier_count_would_include": row_page.get("identity_preview_supplier_count_would_include") or 0,
                        "fetched_total": row_page.get("fetched_total"),
                        "fetched_truncated": bool(row_page.get("fetched_truncated")),
                        "pool_total": row_page.get("pool_total", row_page["total"]),
                        "unlimited": bool(row_page.get("unlimited")),
                        "has_more": bool(row_page.get("has_more")),
                        "has_more_known": bool(row_page.get("has_more_known")),
                        "has_more_unknown": bool(row_page.get("has_more_unknown")),
                        "next_offset": row_page.get("next_offset"),
                        "offset_beyond_pool": bool(row_page.get("offset_beyond_pool")),
                        "source": "sqlite-cache",
                        "scope": row_page.get("scope") or "full-cache",
                        "sync": status,
                    }
                # Cache piena ma 0 match per questa query → prova Supabase
                # (la cache può essere parziale/stale; non bloccare la ricerca).
            else:
                cached = cached_search(
                    db, q, limit, offset,
                    identity_preview_offset=identity_preview_offset,
                )
                return cached | {"source": "sqlite-cache", "sync": status}
    finally:
        db.close()
    # Cache vuota, oppure query senza match in cache: prova Supabase.
    if background_tasks is not None and central_configured():
        background_tasks.add_task(refresh_central_cache)
    central = await central_invoice_search(
        q, limit, offset=offset,
        **({"identity_preview_offset": identity_preview_offset}
           if identity_preview_offset else {}),
    )
    if central.get("items") or central.get("identity_preview_total") or not central.get("message"):
        if not isinstance(central.get("identity"), dict):
            # Compatibilità: risposta centrale senza meta identità.
            # Badge da contratto validato e conteggi dichiarati sulla
            # sola pagina ricevuta (il percorso reale conta prima
            # del limit in central_service).
            db = SessionLocal()
            try:
                mode = get_product_identity_mode(db)
            finally:
                db.close()
            items = []
            for item in central.get("items") or []:
                if not isinstance(item, dict):
                    continue
                copy = dict(item)
                copy.pop("identity", None)
                badge = central_identity_badge(
                    copy.get("product_identity") if isinstance(copy.get("product_identity"), dict) else None,
                    consumer_mode=mode,
                    supplier_code=copy.get("supplier_code") or copy.get("codice_articolo_fornitore"),
                )
                if badge is not None:
                    copy["identity"] = badge
                items.append(copy)
            effective_limit = max(1, min(int(limit or 50), 500))
            raw_count = len(items)
            items = items[:effective_limit]
            producer_total = central.get("total")
            producer_total = producer_total if type(producer_total) is int and producer_total >= 0 else None
            total_incoherent = bool(
                producer_total is not None and producer_total < offset + raw_count
            ) or raw_count > effective_limit
            pool_total = max(producer_total or 0, offset + len(items))
            has_more_known = offset + len(items) < pool_total
            has_more_unknown = bool(
                not has_more_known
                and (central.get("has_more") or central.get("has_more_unknown") or total_incoherent)
            )
            preview_total = central.get("identity_preview_total")
            preview_total = preview_total if type(preview_total) is int and preview_total >= 0 else 0
            preview_results_all = central.get("identity_preview_results") or []
            if not isinstance(preview_results_all, list):
                preview_results_all = []
            # Shape compat senza meta: preview già pagina del produttore
            # oppure pool intero; offset esplicito si applica solo se
            # il pool restituito supera la pagina richiesta.
            if len(preview_results_all) > effective_limit:
                preview_results = preview_results_all[
                    identity_preview_offset:identity_preview_offset + effective_limit
                ]
            else:
                preview_results = preview_results_all[:effective_limit]
            preview_returned = len(preview_results)
            preview_has_more = identity_preview_offset + preview_returned < preview_total
            central = {
                **central,
                "items": items,
                "count": len(items),
                "total": pool_total,
                "offset": offset,
                "pool_total": pool_total,
                "total_is_fetched_pool": True,
                "fetched_total": central.get("fetched_total", raw_count),
                "fetched_truncated": bool(central.get("fetched_truncated") or total_incoherent),
                "fetched_total_incoherent": total_incoherent,
                "fetched_over_cap": raw_count > effective_limit,
                "truncated": bool(central.get("truncated") or central.get("fetched_truncated") or total_incoherent),
                "scope": central.get("scope") or "fetched_pool_page_items_only",
                "has_more": has_more_known,
                "has_more_known": has_more_known,
                "has_more_unknown": has_more_unknown,
                "next_offset": offset + len(items) if has_more_known else None,
                "offset_beyond_pool": bool(offset >= pool_total and (pool_total or offset)),
                "identity_preview_results": preview_results,
                "identity_preview_total": preview_total,
                "identity_preview_returned": preview_returned,
                "identity_preview_offset": identity_preview_offset,
                "identity_preview_limit": effective_limit,
                "identity_preview_has_more": preview_has_more,
                "identity_preview_has_more_known": preview_has_more,
                "identity_preview_has_more_unknown": bool(not preview_has_more and total_incoherent),
                "identity_preview_next_offset": (
                    identity_preview_offset + preview_returned
                    if preview_has_more else None
                ),
                "identity_preview_offset_beyond_pool": bool(
                    identity_preview_offset >= preview_total
                    and (preview_total or identity_preview_offset)
                ),
                "identity_preview_truncated": bool(central.get("identity_preview_truncated") or preview_returned < preview_total),
                "limit": effective_limit,
                "counts_basis": "page_items_only",
                **central_search_identity_meta(
                    items, consumer_mode=mode, counts_basis="page_items_only"
                ),
                **{
                    f"identity_preview_{key}": value
                    for key, value in central_search_identity_meta(
                        [item for item in preview_results_all if isinstance(item, dict)],
                        consumer_mode=mode,
                        counts_basis="identity_preview_page_items_only",
                    ).items()
                    if key in {
                        "suppliers", "supplier_count",
                        "suppliers_would_include",
                        "supplier_count_would_include",
                    }
                },
            }
        return central | {"source": "supabase"}
    db = SessionLocal()
    try:
        cached = cached_search(
            db, q, limit, offset,
            identity_preview_offset=identity_preview_offset,
        )
        return cached | {
            "source": "sqlite-cache-offline", "offline": True,
            "remote_message": central.get("message"),
            "fetch_partial": bool(central.get("fetch_partial")),
            "fetch_failed": bool(central.get("fetch_failed") or central.get("message")),
            "counts_basis": (cached.get("identity") or {}).get("counts_basis"),
        }
    finally:
        db.close()


@router.get("/central/invoices/{source_hash}")
async def central_invoice_detail_route(source_hash: str, role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    try:
        remote = await central_invoice_detail(source_hash)
        if remote and remote.get("invoice_number"):
            return remote
    except Exception:
        pass
    item = db.get(CentralInvoiceCache, source_hash)
    if not item:
        raise HTTPException(404, "Fattura centrale non trovata")
    return json.loads(item.payload_json or "{}")


def _local_invoice_ref(db: Session, invoice: Invoice) -> dict:
    """Fattura locale nello stesso formato del dettaglio centrale (per l'anteprima unica in app)."""
    rows = db.scalars(select(InvoiceRow).where(InvoiceRow.invoice_id == invoice.id).order_by(InvoiceRow.id)).all()
    return {
        "source": "local",
        "id": invoice.id,
        "source_hash": invoice.hash_file,
        "invoice_number": invoice.numero,
        "invoice_date": invoice.data.isoformat(),
        "supplier_name": invoice.supplier.ragione_sociale if invoice.supplier else None,
        "taxable": float(invoice.imponibile or 0),
        "vat": float(invoice.iva or 0),
        "total": float(invoice.totale or 0),
        "currency": invoice.valuta,
        "source_filename": invoice.file_originale,
        "rows": [{
            "original_description": r.descrizione_originale,
            "normalized_description": r.descrizione_normalizzata,
            "quantity": float(r.quantita or 0),
            "original_unit": r.unita_originale,
            "normalized_unit": r.unita_normalizzata,
            "unit_price": float(r.prezzo_unitario or 0),
            "line_total": float(r.totale_riga or 0),
            "normalized_price": float(r.prezzo_normalizzato) if r.prezzo_normalizzato is not None else None,
        } for r in rows],
    }



def _original_xml_path(db: Session, invoice: Invoice) -> Path | None:
    """Only serve imported XML files physically inside this PC's uploads directory."""
    uploads = (settings.data_dir / "uploads").resolve()
    jobs = db.scalars(
        select(ImportJob).where(ImportJob.file_hash == invoice.hash_file)
        .order_by(ImportJob.id.desc())
    ).all() if invoice.hash_file else []
    candidates = [Path(j.stored_path) for j in jobs if j.stored_path]
    if invoice.file_originale:
        candidates.append(uploads / Path(invoice.file_originale).name)
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_relative_to(uploads) and resolved.is_file() and resolved.suffix.lower() == ".xml":
            return resolved
    return None


@router.get("/invoice-files")
async def invoice_files(q: str = "", limit: int = 100, offset: int = 0,
                        role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Search locally indexed invoice originals; never calls AI or a cloud service."""
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    limit = min(200, max(1, limit))
    offset = max(0, offset)
    stmt = select(Invoice).options(selectinload(Invoice.supplier))
    value = q.strip()
    if value:
        from sqlalchemy import or_
        pattern = like_contains_pattern(value)
        matching_ids = select(InvoiceRow.invoice_id).where(InvoiceRow.descrizione_originale.ilike(pattern, escape="\\"))
        supplier_ids = select(Supplier.id).where(Supplier.ragione_sociale.ilike(pattern, escape="\\"))
        stmt = stmt.where(or_(
            Invoice.numero.ilike(pattern, escape="\\"),
            Invoice.file_originale.ilike(pattern, escape="\\"),
            Invoice.supplier_id.in_(supplier_ids), Invoice.id.in_(matching_ids),
        ))
    invoices = db.scalars(stmt.order_by(Invoice.data.desc(), Invoice.id.desc()).offset(offset).limit(limit)).all()
    return {"items": [{
        "id": inv.id, "number": inv.numero, "date": inv.data.isoformat(),
        "supplier": inv.supplier.ragione_sociale if inv.supplier else "",
        "filename": Path(inv.file_originale).name if inv.file_originale else "",
        "available": _original_xml_path(db, inv) is not None,
    } for inv in invoices], "limit": limit, "offset": offset}


@router.get("/invoice-files/{invoice_id}/original")
async def invoice_original_xml(invoice_id: int, role: str = Depends(current_role),
                               db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    invoice = db.get(Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404, "Fattura non trovata")
    original = _original_xml_path(db, invoice)
    if original is None:
        raise HTTPException(404, "XML originale non disponibile su questo PC")
    return FileResponse(original, media_type="application/xml", filename=original.name)

@router.get("/invoice-ref/{ref}")
async def invoice_reference(ref: str, role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Fattura di riferimento di una riga prodotto.

    `ref` e' l'id numerico di una fattura locale oppure lo source_hash centrale. Prova in ordine:
    fattura locale, cache del PC, archivio centrale.
    """
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    ref = ref.strip()
    if ref.isdigit() and len(ref) <= 9:
        invoice = db.scalar(select(Invoice).options(selectinload(Invoice.supplier)).where(Invoice.id == int(ref)))
        if invoice:
            return _local_invoice_ref(db, invoice)
    else:
        invoice = db.scalar(select(Invoice).options(selectinload(Invoice.supplier)).where(Invoice.hash_file == ref))
        if invoice:
            return _local_invoice_ref(db, invoice)
        cached = db.get(CentralInvoiceCache, ref)
        if cached:
            data = json.loads(cached.payload_json or "{}")
            if data.get("rows"):
                return {**data, "source": "cache"}
        try:
            remote = await central_invoice_detail(ref)
            if remote and remote.get("invoice_number"):
                return {**remote, "source": "central"}
        except Exception:  # noqa: BLE001
            pass
        if cached:
            return {**json.loads(cached.payload_json or "{}"), "source": "cache", "rows_available": False}
    raise HTTPException(404, "Fattura di riferimento non trovata")


def _capped_reason_counts(reasons: dict[str, int], limit: int = 50) -> dict[str, int]:
    """Ragioni escluse cappate/sanitizzate: chiavi note o identity_unknown."""
    from ..product_identity_integration import KNOWN_EXCLUSION_REASONS
    cleaned: dict[str, int] = {}
    for reason, count in reasons.items():
        key = reason if reason in KNOWN_EXCLUSION_REASONS | {
            "analysis_status_not_product", "expected_product_uuid_required",
            "expected_product_uuid_conflict",
        } else "identity_unknown"
        cleaned[key] = cleaned.get(key, 0) + int(count or 0)
    return dict(sorted(cleaned.items(), key=lambda item: (-item[1], item[0]))[:limit])


def _fix_history_pagination_metadata(detail: dict, history_limit, history_offset) -> dict:
    """Metadata history coerenti per limit=0 (finestra vuota dichiarata).

    paginate_history_detail (altro modulo) con limit 0 mette offset a
    fine pool e has_more False: qui limit 0 significa nessuna riga
    restituita, totale noto, has_more se esiste history e next_offset
    all'offset richiesto (o 0), mai oltre il totale in silenzio.
    """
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
            "limit": 0,
            "offset": requested_offset,
            "returned": 0,
            "truncated": total > 0,
            "has_more": bool(requested_offset < total),
            "has_more_known": bool(requested_offset < total),
            "has_more_unknown": False,
            "next_offset": None,
            "limit_zero": True,
            "can_progress": False,
            "offset_beyond_total": bool(requested_offset > total),
            "window": "explicit_offset_chronological" if history_offset is not None else "latest",
        })
    main = lists.get("history") or {}
    pagination.update({
        "limit": 0,
        "offset": history_offset,
        "returned": 0,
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


def _validated_history_stats(rows: list[dict]) -> dict:
    """Statistiche solo da righe validate, unità dominante deterministica."""
    by_unit: dict[str, list[float]] = {}
    counts: dict[str, int] = {}
    for row in rows:
        unit = str(row.get("normalized_unit") or row.get("unit") or "pz").strip().lower() or "pz"
        counts[unit] = counts.get(unit, 0) + 1
        price = row.get("normalized_price")
        if price is None:
            price = row.get("unit_price", row.get("price"))
        price_value = finite_float(price)
        if price_value is not None and price_value > 0:
            by_unit.setdefault(unit, []).append(price_value)
    dominant = sorted(counts, key=lambda unit: (-counts[unit], unit))[0] if counts else None
    prices = by_unit.get(dominant, []) if dominant else []
    stats_by_unit = {}
    for unit in sorted(counts):
        unit_prices = by_unit.get(unit, [])
        stats_by_unit[unit] = {
            "purchases": counts[unit],
            # Prezzo 0 conta come acquisto, non nelle statistiche prezzo.
            "priced_purchases": len(unit_prices),
            "min_price": min(unit_prices) if unit_prices else None,
            "max_price": max(unit_prices) if unit_prices else None,
            "avg_price": round(sum(unit_prices) / len(unit_prices), 4) if unit_prices else None,
        }
    ranked_units = sorted(counts, key=lambda unit: (-counts[unit], unit))
    capped_units = ranked_units[:50]
    other_ranked = [unit for unit in ranked_units if unit != dominant]
    return {
        "purchases": counts.get(dominant, 0) if dominant else 0,
        "priced_purchases": len(prices),
        "purchases_all_units": sum(counts.values()),
        "purchases_by_unit": {unit: counts[unit] for unit in capped_units},
        "purchases_by_unit_total": len(counts),
        "purchases_by_unit_truncated": len(counts) > 50,
        "stats_by_unit": {unit: stats_by_unit[unit] for unit in capped_units},
        "stats_by_unit_total": len(stats_by_unit),
        "stats_by_unit_truncated": len(stats_by_unit) > 50,
        "price_unit": dominant,
        "dominant_unit": dominant,
        "other_units": other_ranked[:50],
        "other_units_total": len(other_ranked),
        "other_units_truncated": len(other_ranked) > 50,
        "original_units": capped_units,
        "original_units_total": len(counts),
        "original_units_truncated": len(counts) > 50,
        "quantities_by_unit": {unit: counts[unit] for unit in capped_units},
        "other_units_detail": [
            {"unit": unit, "purchases": counts[unit],
             "priced_purchases": len(by_unit.get(unit, []))}
            for unit in other_ranked[:50]
        ],
        "min_price": min(prices) if prices else None,
        "max_price": max(prices) if prices else None,
        "avg_price": round(sum(prices) / len(prices), 4) if prices else None,
        "stats_source": "validated_history",
    }


# C7: catalogo online v2 per UUID. Rotte affiancate alla v1 per nome:
# servono confronto shadow e, solo se il setting locale è 'uuid' (gate
# G5 approvato da Domenico), la consultazione per UUID come superficie
# attiva. Con il default 'name' la risposta dichiara `serving:
# 'shadow_preview'` e la UI continua a usare la v1.
def _catalog_v2_envelope(db: Session) -> dict:
    mode = get_central_catalog_uuid_mode(db)
    return {
        "catalog_version": "uuid-v2",
        "catalog_mode": mode,
        "gate_g5_approved": mode == "uuid",
        "serving": "uuid" if mode == "uuid" else "shadow_preview",
    }


@router.get("/central/catalog-v2/products")
async def central_catalog_v2_products_route(
    q: str = "",
    limit: int = Query(200, ge=1, le=500),
    offset: int = Query(0, ge=0),
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    page = await central_identity_product_page(q, limit, offset)
    return {**_catalog_v2_envelope(db), **page}


@router.get("/central/catalog-v2/coverage")
async def central_catalog_v2_coverage_route(
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    coverage = await central_identity_coverage()
    return {**_catalog_v2_envelope(db), **coverage}


@router.get("/central/catalog-v2/compare")
async def central_catalog_v2_compare_route(
    q: str = "",
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    compare = await central_identity_catalog_compare(q)
    return {**_catalog_v2_envelope(db), **compare}


@router.get("/central/catalog-v2/products/{product_uuid}")
async def central_catalog_v2_product_detail_route(
    product_uuid: str,
    role: str = Depends(current_role),
    db: Session = Depends(get_db),
):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    detail = await central_identity_product_detail(product_uuid)
    return {**_catalog_v2_envelope(db), **detail}


@router.get("/central/products/{canonical_name:path}")
async def central_product_detail_route(
    canonical_name: str,
    product_uuid: str | None = None,
    expected_product_uuid: str | None = None,
    history_limit: int = Query(500, ge=0, le=20000),
    history_offset: int | None = Query(None, ge=0),
    role: str = Depends(current_role),
):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    requested_uuid = (product_uuid or expected_product_uuid or "").strip() or None
    try:
        detail = await central_product_detail(canonical_name)
        if detail.get("product"):
            db = SessionLocal()
            try:
                mode = get_product_identity_mode(db)
                central_product = dict(detail.get("product") or {})
                central_uuid = central_product.get("product_uuid") or central_product.get("uuid")
                central_status = str(
                    central_product.get("product_status") or central_product.get("status") or ""
                ).strip().lower() or None
                # Prodotto locale: UUID richiesto esplicito oppure nome univoco.
                # UUID predecessore merged risolve al successore: non è un
                # conflitto con UUID successore/centrale successore.
                local_product = None
                local_archived = False
                predecessor_uuids: set[str] = set()
                resolved_from_merged = False
                from ..product_identity import resolve_active_product
                if requested_uuid:
                    candidate = db.scalar(select(Product).where(Product.uuid == requested_uuid))
                    if candidate is not None:
                        resolved = resolve_active_product(db, candidate) or candidate
                        local_archived = resolved.status == "archived"
                        local_product = resolved if resolved.status == "active" else None
                        if candidate.id != resolved.id:
                            resolved_from_merged = True
                            predecessor_uuids.add(str(requested_uuid))
                else:
                    local_product = resolve_product_reference(db, source_name=canonical_name)
                if central_uuid and local_product is not None and str(central_uuid) != local_product.uuid:
                    central_candidate = db.scalar(
                        select(Product).where(Product.uuid == str(central_uuid))
                    )
                    if central_candidate is not None:
                        central_resolved = resolve_active_product(db, central_candidate) or central_candidate
                        if central_resolved.id == local_product.id:
                            predecessor_uuids.add(str(central_uuid))
                            resolved_from_merged = True
                canonical_ambiguous = False
                if local_product is not None:
                    canonical_ambiguous = len(db.scalars(
                        select(Product.id).where(
                            Product.nome_normalizzato == local_product.nome_normalizzato,
                            Product.status.in_(("active", "archived")),
                        )
                    ).all()) > 1
                detail["requested_product_uuid"] = requested_uuid
                detail["resolved_from_merged"] = resolved_from_merged
                detail["predecessor_product_uuids"] = sorted(predecessor_uuids)
                detail["canonical_name_ambiguous"] = canonical_ambiguous
                if local_product is not None and mode != "off":
                    identity = product_identity_payloads(db, [local_product.id], mode=mode, include_aliases=True).get(local_product.id)
                    if isinstance(identity, dict):
                        identity = {**identity, "canonical_name_ambiguous": canonical_ambiguous}
                    detail["identity"] = identity
                    detail["aliases"] = (identity or {}).get("aliases", [])
                    detail["aliases_total"] = (identity or {}).get("aliases_total")
                    detail["aliases_truncated"] = (identity or {}).get("aliases_truncated")
                    detail["product"] = {
                        **central_product,
                        "product_id": local_product.id,
                        "product_uuid": local_product.uuid,
                        "identity_state": local_product.identity_state,
                        "canonical_names": sanitize_canonical_names(
                            [
                                *sanitize_canonical_names(
                                    central_product.get("canonical_names"),
                                    central_product.get("nome_canonico"),
                                ),
                                local_product.nome_canonico,
                            ],
                            local_product.nome_canonico,
                        ),
                    }
                else:
                    detail["identity"] = {
                        **identity_mode_semantics(mode),
                        "applied": mode == "on",
                        "state": "archived" if local_archived or central_status == "archived" else ("unknown" if mode != "off" else "legacy"),
                        "source": "central_name",
                        "fallback": "canonical_name",
                        "product_uuid": central_uuid,
                    }
                    detail["product"] = central_product
                if mode == "off":
                    detail["history_total"] = len(detail.get("history") or [])
                    detail["history_reliable"] = []
                    detail["history_would_include"] = []
                    detail["history_excluded"] = []
                    detail["history_excluded_preview"] = []
                    detail["history_excluded_count"] = 0
                    detail["history_excluded_preview_count"] = 0
                    detail["history_excluded_reasons"] = {}
                    detail["history_excluded_are_preview"] = False
                    detail["stats"] = None
                if mode == "shadow":
                    # Solo annotazioni: history/statistiche legacy invariate,
                    # reliable economico False, would_include = preview on.
                    expected_shadow = (
                        local_product.uuid if local_product
                        else requested_uuid or central_uuid
                    )
                    would_include = []
                    excluded_preview = []
                    for row in detail.get("history") or []:
                        if not isinstance(row, dict):
                            continue
                        validated = validate_central_identity_contract(
                            row.get("product_identity"),
                            expected_product_uuid=expected_shadow,
                        )
                        if not validated["reliable"] and predecessor_uuids:
                            for predecessor_uuid in predecessor_uuids:
                                alt = validate_central_identity_contract(
                                    row.get("product_identity"),
                                    expected_product_uuid=predecessor_uuid,
                                )
                                if alt["reliable"]:
                                    validated = {
                                        **alt, "product_uuid": expected_shadow,
                                        "predecessor_product_uuid": predecessor_uuid,
                                    }
                                    break
                        would = bool(validated["reliable"])
                        exclusion_reason = validated.get("exclusion_reason")
                        if local_archived or central_status == "archived":
                            would = False
                            exclusion_reason = "identity_archived"
                        elif local_product is not None and local_product.identity_state != "confirmed":
                            would = False
                            exclusion_reason = (
                                "identity_provisional" if local_product.identity_state == "provisional"
                                else "identity_legacy_not_confirmed"
                            )
                        elif (row.get("analysis_status") or "product") != "product":
                            would = False
                            exclusion_reason = "analysis_status_not_product"
                        row["identity"] = {
                            **validated,
                            "mode": "shadow",
                            "reliable": False,
                            "applied": False,
                            "would_be_reliable": bool(would or validated["would_be_reliable"]),
                            "would_include_in_on": would,
                            "exclusion_reason": None if would else exclusion_reason,
                            "product_uuid": None,
                            "candidate_product_uuid": validated["candidate_product_uuid"] or validated["product_uuid"],
                        }
                        (would_include if would else excluded_preview).append(row)
                    detail["history_total"] = len(detail.get("history") or [])
                    detail["history_reliable"] = []
                    detail["history_would_include"] = would_include
                    detail["history_excluded"] = []
                    detail["history_excluded_preview"] = excluded_preview
                    detail["history_excluded_count"] = 0
                    detail["history_excluded_preview_count"] = len(excluded_preview)
                    reasons: dict[str, int] = {}
                    for row in excluded_preview:
                        reason = str((row.get("identity") or {}).get("exclusion_reason") or "identity_unknown")
                        reasons[reason] = reasons.get(reason, 0) + 1
                    detail["history_excluded_reasons"] = _capped_reason_counts(reasons)
                    detail["history_excluded_are_preview"] = True
                    detail["stats"] = None
                    detail["stats_preview"] = _validated_history_stats(would_include)
                if mode == "on":
                    # Expected UUID obbligatorio: richiesto, centrale o locale
                    # univoco. Omonimi senza UUID non validano nulla.
                    def normalize_expected(value):
                        if not value:
                            return None
                        value = str(value)
                        if value in predecessor_uuids and local_product is not None:
                            return local_product.uuid
                        return value
                    expected_candidates = {
                        value for value in (
                            normalize_expected(requested_uuid),
                            normalize_expected(central_uuid),
                            local_product.uuid if local_product else None,
                        ) if value
                    }
                    expected_uuid = next(iter(expected_candidates)) if len(expected_candidates) == 1 else None
                    archived = local_archived or central_status == "archived"
                    validated_history = []
                    excluded_history = []
                    for row in detail.get("history") or []:
                        if not isinstance(row, dict):
                            continue
                        validated = validate_central_identity_contract(
                            row.get("product_identity"), expected_product_uuid=expected_uuid
                        )
                        if not validated["reliable"] and expected_uuid and predecessor_uuids:
                            for predecessor_uuid in predecessor_uuids:
                                alt = validate_central_identity_contract(
                                    row.get("product_identity"),
                                    expected_product_uuid=predecessor_uuid,
                                )
                                if alt["reliable"]:
                                    validated = {
                                        **alt, "product_uuid": expected_uuid,
                                        "predecessor_product_uuid": predecessor_uuid,
                                    }
                                    break
                        if expected_uuid is None:
                            validated = {
                                **validated, "reliable": False, "applied": False,
                                "would_include_in_on": False,
                                "exclusion_reason": (
                                    "identity_archived" if archived
                                    else "expected_product_uuid_required"
                                    if not expected_candidates
                                    else "expected_product_uuid_conflict"
                                ),
                            }
                        elif archived:
                            validated = {
                                **validated, "reliable": False, "applied": False,
                                "would_include_in_on": False,
                                "state": "archived", "exclusion_reason": "identity_archived",
                            }
                        elif local_product is not None and local_product.identity_state != "confirmed":
                            validated = {
                                **validated, "reliable": False, "applied": False,
                                "would_include_in_on": False,
                                "state": local_product.identity_state,
                                "identity_state": local_product.identity_state,
                                "exclusion_reason": (
                                    "identity_provisional" if local_product.identity_state == "provisional"
                                    else "identity_legacy_not_confirmed"
                                ),
                            }
                        elif (row.get("analysis_status") or "product") != "product":
                            validated = {
                                **validated, "reliable": False, "applied": False,
                                "would_include_in_on": False,
                                "exclusion_reason": "analysis_status_not_product",
                            }
                        contract_uuid = (row.get("product_identity") or {}).get("product_uuid")
                        if (
                            not validated["reliable"] and expected_uuid and contract_uuid
                            and contract_uuid != expected_uuid
                            and contract_uuid not in predecessor_uuids
                            and (row.get("product_identity") or {}).get("reliable")
                        ):
                            validated = {**validated, "exclusion_reason": "identity_other_product"}
                        item = {**row, "identity": validated}
                        if validated["reliable"]:
                            validated_history.append(item)
                        else:
                            excluded_history.append(item)
                    detail["history_total"] = len(validated_history) + len(excluded_history)
                    detail["history_unverified"] = excluded_history
                    detail["history"] = validated_history
                    detail["history_reliable"] = validated_history
                    detail["history_would_include"] = validated_history
                    detail["history_excluded"] = excluded_history
                    detail["history_excluded_preview"] = []
                    detail["history_excluded_count"] = len(excluded_history)
                    detail["history_excluded_preview_count"] = 0
                    reasons = {}
                    for row in excluded_history:
                        reason = str((row.get("identity") or {}).get("exclusion_reason") or "identity_unknown")
                        reasons[reason] = reasons.get(reason, 0) + 1
                    detail["history_excluded_reasons"] = _capped_reason_counts(reasons)
                    detail["history_excluded_are_preview"] = False
                    product_detail = dict(detail.get("product") or {})
                    for field in ("purchases", "min_price", "max_price", "avg_price"):
                        if field in product_detail:
                            product_detail[f"{field}_unverified"] = product_detail[field]
                    stats = _validated_history_stats(validated_history)
                    product_detail.update(stats)
                    detail["stats"] = stats
                    detail["expected_product_uuid"] = expected_uuid
                    if archived:
                        detail["identity"] = {
                            **(detail.get("identity") or {}),
                            "state": "archived", "archived": True,
                            "exclusion_reason": "identity_archived",
                        }
                    elif expected_uuid is None:
                        detail["identity"] = {
                            **(detail.get("identity") or {}),
                            "state": "unknown",
                            "exclusion_reason": (
                                "expected_product_uuid_required"
                                if not expected_candidates
                                else "expected_product_uuid_conflict"
                            ),
                        }
                    detail["product"] = product_detail
                detail["source"] = "central"
            finally:
                db.close()
            from ..supplier_orders import paginate_history_detail
            return _fix_history_pagination_metadata(
                paginate_history_detail(detail, history_limit, history_offset),
                history_limit, history_offset,
            )
    except HTTPException:
        raise
    except Exception:
        pass
    db = SessionLocal()
    try:
        mode = get_product_identity_mode(db)
        from ..product_identity import resolve_active_product
        product = None
        if requested_uuid:
            candidate = db.scalar(select(Product).where(Product.uuid == requested_uuid))
            if candidate is not None:
                product = resolve_active_product(db, candidate) or candidate
        else:
            candidates = db.scalars(
                select(Product)
                .where(Product.nome_canonico.ilike(escape_like(canonical_name), escape="\\"))
                .order_by(Product.id)
            ).all()
            visible_candidates = [
                candidate
                for candidate in candidates
                if normalize_text(candidate.nome_canonico) == normalize_text(canonical_name)
                and (candidate.source not in {"legacy_group", "review_queue"} or mode == "on")
                and (mode != "on" or candidate.status == "active")
            ]
            product = visible_candidates[0] if len(visible_candidates) == 1 else resolve_product_reference(db, source_name=canonical_name)
            if product is not None and product.source in {"legacy_group", "review_queue"} and mode != "on":
                product = None
        if not product:
            raise HTTPException(404, "Prodotto non trovato nella cache locale")
        # Predecessori merged: history/stats sul successore, in batch.
        edges = db.execute(
            select(Product.id, Product.merged_into_id).where(
                Product.status == "merged", Product.merged_into_id.is_not(None)
            )
        ).all()
        reverse: dict[int, list[int]] = {}
        for pid, target in edges:
            if target:
                reverse.setdefault(int(target), []).append(int(pid))
        related_ids = {product.id}
        stack = [product.id]
        while stack:
            current = stack.pop()
            for predecessor in reverse.get(current, []):
                if predecessor not in related_ids:
                    related_ids.add(predecessor)
                    stack.append(predecessor)
        from ..models import InvoiceRowMatch, InvoiceRowPolicy
        history = db.execute(
            select(InvoiceRow, Invoice, Supplier, InvoiceRowPolicy.analysis_status)
            .select_from(InvoiceRow)
            .join(Invoice, InvoiceRow.invoice_id == Invoice.id)
            .join(Supplier, Invoice.supplier_id == Supplier.id)
            .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
            .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
            .where(InvoiceRow.product_id.in_(related_ids) | InvoiceRowMatch.product_id.in_(related_ids))
            .order_by(Invoice.data, InvoiceRow.id)
        ).all()
        identities = load_row_identities(db, [r.id for r, _i, _s, _a in history]) if mode != "off" else {}
        identity = product_identity_payloads(db, [product.id], mode=mode, include_aliases=True).get(product.id)
        if product.status == "archived" and isinstance(identity, dict):
            identity = {**identity, "state": "archived", "archived": True}
        history_items = []
        seen_rows: set[int] = set()
        for r, i, s, analysis_status in history:
            if r.id in seen_rows:
                continue
            seen_rows.add(r.id)
            item = {"date": i.data.isoformat(), "invoice_date": i.data.isoformat(), "supplier": s.ragione_sociale, "supplier_name": s.ragione_sociale, "supplier_id": s.id, "description": r.descrizione_originale, "supplier_code": r.codice_articolo_fornitore, "quantity": finite_float(r.quantita), "price": finite_float(r.prezzo_unitario), "unit_price": finite_float(r.prezzo_unitario), "normalized_price": finite_float(r.prezzo_normalizzato), "unit": r.unita_normalizzata, "normalized_unit": r.unita_normalizzata, "invoice": i.numero, "invoice_number": i.numero, "invoice_id": i.id, "row_id": r.id, "analysis_status": analysis_status or "product"}
            if mode != "off":
                match, matched_product = identities.get(r.id, (None, None))
                item["identity"] = row_identity_payload(mode=mode, row=r, match=match, product=matched_product, supplier=s)
                if item["analysis_status"] != "product" or product.status == "archived":
                    item["identity"] = {
                        **item["identity"], "reliable": False, "would_include_in_on": False,
                        "exclusion_reason": "identity_archived" if product.status == "archived" else "analysis_status_not_product",
                    }
                elif item["identity"].get("would_include_in_on") and item["identity"].get("product_uuid") != product.uuid:
                    item["identity"] = {
                        **item["identity"], "reliable": False, "would_include_in_on": False,
                        "exclusion_reason": "identity_other_product", "label": "identity_other_product",
                    }
            history_items.append(item)
        history_reliable = [
            item for item in history_items
            if (item.get("identity") or {}).get("reliable") and item.get("analysis_status") == "product"
        ]
        reliable_row_ids = {row["row_id"] for row in history_reliable}
        history_would_include = [
            item for item in history_items
            if (item.get("identity") or {}).get("would_include_in_on")
            and item.get("analysis_status") == "product"
        ]
        would_row_ids = {row["row_id"] for row in history_would_include}
        history_excluded = [
            item for item in history_items
            if mode == "on" and item["row_id"] not in reliable_row_ids
        ]
        history_excluded_preview = [
            item for item in history_items
            if mode == "shadow" and item["row_id"] not in would_row_ids
        ]
        excluded_reasons: dict[str, int] = {}
        for item in history_excluded or history_excluded_preview:
            reason = str((item.get("identity") or {}).get("exclusion_reason") or "identity_unknown")
            excluded_reasons[reason] = excluded_reasons.get(reason, 0) + 1
        canonical_ambiguous = len(db.scalars(
            select(Product.id).where(
                Product.nome_normalizzato == product.nome_normalizzato,
                Product.status.in_(("active", "archived")),
            )
        ).all()) > 1
        if isinstance(identity, dict):
            identity = {**identity, "canonical_name_ambiguous": canonical_ambiguous}
        stats = _validated_history_stats(history_reliable) if mode == "on" else None
        stats_preview = _validated_history_stats(history_would_include) if mode == "shadow" else None
        product_payload = {
            "nome_canonico": product.nome_canonico, "categoria": product.categoria,
            "marca": product.marca, "unita_base": product.unita_base,
            "product_id": product.id, "product_uuid": product.uuid,
            "identity_state": product.identity_state, "status": product.status,
        }
        if stats is not None:
            product_payload.update(stats)
        detail = {
            "offline": True, "source": "local", "identity": identity,
            "aliases": (identity or {}).get("aliases", []),
            "aliases_total": (identity or {}).get("aliases_total"),
            "aliases_truncated": (identity or {}).get("aliases_truncated"),
            "canonical_name_ambiguous": canonical_ambiguous,
            "product_status": product.status,
            "related_product_ids": sorted(related_ids),
            "history_total": len(history_items),
            "history_reliable": history_reliable,
            "history_would_include": history_would_include,
            "history_excluded": history_excluded,
            "history_excluded_preview": history_excluded_preview,
            "history_excluded_count": len(history_excluded),
            "history_excluded_preview_count": len(history_excluded_preview),
            "history_excluded_reasons": _capped_reason_counts(excluded_reasons),
            "history_excluded_are_preview": mode == "shadow",
            "stats": stats,
            "stats_preview": stats_preview,
            "stats_excluded_reason": "identity_archived" if mode == "on" and product.status == "archived" else None,
            "product": product_payload, "history": history_items,
        }
        from ..supplier_orders import paginate_history_detail
        return _fix_history_pagination_metadata(
            paginate_history_detail(detail, history_limit, history_offset),
            history_limit, history_offset,
        )
    finally:
        db.close()


@router.get("/central/suppliers")
async def central_suppliers(q: str = "", limit: int = Query(2000, ge=1, le=2000), role: str = Depends(current_role)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    try:
        page = await central_supplier_page(q, limit)
    except Exception as exc:
        page = {"enabled": False, "items": [], "total": 0, "message": str(exc)}
    if not page.get("items") and (not page.get("enabled") or page.get("message")):
        db = SessionLocal()
        try:
            term = like_contains_pattern(q.strip()) if q.strip() else None
            stmt = select(Supplier).order_by(Supplier.ragione_sociale).limit(limit)
            if term:
                stmt = select(Supplier).where(Supplier.ragione_sociale.ilike(term, escape="\\") | Supplier.partita_iva.ilike(term, escape="\\")).order_by(Supplier.ragione_sociale).limit(limit)
            # Totale reale dichiarato: gli items restano cappati a `limit`,
            # ma il totale non deve sembrare il numero di righe caricate.
            count_stmt = select(func.count()).select_from(Supplier)
            if term:
                count_stmt = count_stmt.where(Supplier.ragione_sociale.ilike(term, escape="\\") | Supplier.partita_iva.ilike(term, escape="\\"))
            local_total = db.scalar(count_stmt) or 0
            local_items = []
            for supplier in db.scalars(stmt).all():
                invoices = db.scalars(select(Invoice).where(Invoice.supplier_id == supplier.id).order_by(Invoice.data.desc())).all()
                # Contratto centrale: total_spent = soli totali positivi,
                # le note di credito stanno in credit_total separato.
                # Prima il fallback sommava tutto, mostrando numeri diversi
                # dal centrale per lo stesso fornitore.
                local_items.append({"id": str(supplier.id), "ragione_sociale": supplier.ragione_sociale, "partita_iva": supplier.partita_iva, "codice_fiscale": supplier.codice_fiscale, "invoice_count": len(invoices), "total_spent": float(sum((i.totale or 0) for i in invoices if (i.totale or 0) >= 0)), "credit_total": float(sum((i.totale or 0) for i in invoices if (i.totale or 0) < 0)), "last_invoice_date": invoices[0].data.isoformat() if invoices else None})
            return {"enabled": False, "local": True, "offline": True, "items": local_items, "total": local_total, "message": page.get("message") or "Supabase non disponibile"}
        finally:
            db.close()
    if not q.strip() or not page.get("enabled"):
        return page

    # Supplier search also covers invoice-line descriptions. This keeps
    # delivery, gifts and other non-product charges out of Products while
    # still making their suppliers discoverable here.
    try:
        invoice_matches = await central_invoice_search(q, min(limit, 500))
        supplier_names = {
            normalize_text(str(item.get("supplier_name") or "")).strip()
            for item in invoice_matches.get("items", [])
            if item.get("supplier_name")
        }
        if supplier_names:
            all_suppliers = page.get("items", [])
            if not all_suppliers or len(all_suppliers) < min(limit, 2000):
                full_page = await central_supplier_page("", min(limit, 2000))
                all_suppliers = full_page.get("items", all_suppliers)
            items = [
                item for item in all_suppliers
                if normalize_text(str(item.get("ragione_sociale") or "")).strip() in supplier_names
            ]
            return {**page, "items": items, "total": len(items)}
    except Exception:
        pass
    return page


# Tetti della RPC centrale eye_central_supplier_detail (SQL): il dettaglio
# mostra al massimo le ultime 100 fatture e le prime 30 voci. Vanno
# DICHIARATI quando l'elenco è al limite, altrimenti il conteggio
# mostrato sembra il totale reale del fornitore.
CENTRAL_SUPPLIER_DETAIL_INVOICE_LIMIT = 100
CENTRAL_SUPPLIER_DETAIL_CATEGORY_LIMIT = 30
_FUEL_DESCRIPTION_RE = re.compile(r"carburant|benzina|diesel|gasolio|metano|gpl", re.I)


def _local_supplier_detail(db: Session, supplier_id: int) -> dict | None:
    """Dettaglio fornitore dall'archivio locale, stessa shape e stesso
    contratto totali della RPC centrale (total_spent = soli positivi,
    credit_total = soli negativi). Serve quando la lista fornitori è
    andata in fallback locale: prima il dettaglio rispondeva 404
    «Fornitore centrale non trovato» per fornitori visibili in elenco."""
    supplier = db.get(Supplier, supplier_id)
    if supplier is None:
        return None
    invoices = db.scalars(
        select(Invoice).options(selectinload(Invoice.meta))
        .where(Invoice.supplier_id == supplier.id).order_by(Invoice.data.desc(), Invoice.numero)
    ).all()
    rows = db.scalars(
        select(InvoiceRow).join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .where(Invoice.supplier_id == supplier.id)
    ).all()
    excluded_row_ids = {
        row_id for row_id, status in db.execute(
            select(InvoiceRowPolicy.row_id, InvoiceRowPolicy.analysis_status)
            .join(InvoiceRow, InvoiceRow.id == InvoiceRowPolicy.row_id)
            .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
            .where(Invoice.supplier_id == supplier.id)
        ).all() if status == "accounting_excluded"
    }
    invoice_numbers = {invoice.id: invoice.numero for invoice in invoices}
    categories: dict[str, dict] = {}
    fuel_total = Decimal("0")
    for row in rows:
        if row.id in excluded_row_ids:
            continue
        description = row.descrizione_normalizzata or row.descrizione_originale or ""
        entry = categories.setdefault(description, {"description": description, "purchases": 0, "total": Decimal("0"), "invoice_numbers": set()})
        entry["purchases"] += 1
        entry["total"] += Decimal(str(row.totale_riga or 0))
        if invoice_numbers.get(row.invoice_id):
            entry["invoice_numbers"].add(invoice_numbers[row.invoice_id])
        if _FUEL_DESCRIPTION_RE.search(description):
            fuel_total += Decimal(str(row.totale_riga or 0))
    category_items = [
        {"description": entry["description"], "purchases": entry["purchases"],
         "total": float(entry["total"]),
         "invoice_references": ", ".join(sorted(entry["invoice_numbers"]))[:180]}
        for entry in sorted(categories.values(), key=lambda item: item["total"], reverse=True)
    ]
    return {
        "enabled": False, "local": True, "offline": True,
        "supplier": {
            "id": str(supplier.id), "ragione_sociale": supplier.ragione_sociale,
            "partita_iva": supplier.partita_iva, "codice_fiscale": supplier.codice_fiscale,
            "indirizzo": supplier.indirizzo, "email": supplier.email, "telefono": supplier.telefono,
            "invoice_count": len(invoices),
            "total_spent": float(sum((i.totale or 0) for i in invoices if (i.totale or 0) >= 0)),
            "credit_total": float(sum((i.totale or 0) for i in invoices if (i.totale or 0) < 0)),
            "last_invoice_date": invoices[0].data.isoformat() if invoices else None,
        },
        "invoices": [
            {"id": invoice.id, "source_hash": invoice.hash_file, "source_filename": invoice.file_originale,
             "invoice_number": invoice.numero, "invoice_date": invoice.data.isoformat(),
             "taxable": float(invoice.imponibile or 0), "vat": float(invoice.iva or 0),
             "total": float(invoice.totale or 0), "currency": invoice.valuta,
             "destination_hotel": invoice.meta.hotel.code if invoice.meta is not None and invoice.meta.hotel is not None else None}
            for invoice in invoices
        ],
        "categories": category_items,
        "fuel_total": float(fuel_total),
        "invoices_limit": None, "invoices_at_limit": False,
        "categories_limit": None, "categories_at_limit": False,
    }


@router.get("/central/suppliers/{supplier_id}")
async def central_supplier_detail_route(supplier_id: str, role: str = Depends(current_role)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    detail: dict = {}
    try:
        detail = await central_supplier_detail(supplier_id)
    except Exception:
        detail = {}
    if detail.get("supplier"):
        invoices = detail.get("invoices") or []
        categories = detail.get("categories") or []
        return {**detail,
                "invoices_limit": CENTRAL_SUPPLIER_DETAIL_INVOICE_LIMIT,
                "invoices_at_limit": len(invoices) >= CENTRAL_SUPPLIER_DETAIL_INVOICE_LIMIT,
                "categories_limit": CENTRAL_SUPPLIER_DETAIL_CATEGORY_LIMIT,
                "categories_at_limit": len(categories) >= CENTRAL_SUPPLIER_DETAIL_CATEGORY_LIMIT}
    # Fallback locale coerente con la lista: se l'id è un fornitore locale
    # (la lista in fallback restituisce id numerici locali), la scheda si
    # apre dall'archivio del PC invece di un 404 fuorviante.
    if supplier_id.isdigit():
        db = SessionLocal()
        try:
            local_detail = _local_supplier_detail(db, int(supplier_id))
        finally:
            db.close()
        if local_detail is not None:
            return local_detail
    raise HTTPException(404, "Fornitore centrale non trovato")


def _utc(value) -> datetime:
    """ISO con fuso (Supabase) o senza (orario locale del PC) → datetime UTC confrontabile."""
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return (moment.astimezone() if moment.tzinfo is None else moment).astimezone(timezone.utc)


async def _shared_sheet(db: Session, supplier: str) -> dict | None:
    """Foglio ordini del fornitore: locale, ma se su Supabase ce n'è uno più recente (caricato da un altro PC) usa quello e lo salva in locale."""
    from .. import central_service
    from ..supplier_orders import sheet_for_supplier, save_sheet, _key
    local = sheet_for_supplier(db, supplier)
    remote = await central_service.central_sheet_get(_key(supplier))
    if remote and (not local or _utc(remote.get("imported_at")) > _utc(local["imported_at"])):
        save_sheet(db, supplier, remote.get("filename"), remote["data"])
        return sheet_for_supplier(db, supplier)
    return local


@router.get("/central/supplier-orders")
async def central_supplier_orders(supplier: str = Query(..., min_length=1), year: int | None = None, limit: int | None = Query(None, ge=0, le=20000), offset: int = Query(0, ge=0), history_limit: int = Query(200, ge=0, le=20000), history_offset: int | None = Query(None, ge=0), role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Ordini del fornitore: dal foglio caricato se c'è, altrimenti dalle fatture in cache del PC."""
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from ..supplier_orders import sheet_identity_map, supplier_orders
    from ..supplier_order_sheet import build_sheet_views
    sheet = await _shared_sheet(db, supplier)
    if sheet:
        return {"supplier": supplier, "filename": sheet["filename"], "imported_at": sheet["imported_at"], **build_sheet_views(sheet["data"], year, identity_by_key=sheet_identity_map(db, supplier, sheet["data"]), identity_mode=get_product_identity_mode(db), limit=limit, offset=offset)}
    return {"supplier": supplier, "source": "invoices", **(await supplier_orders(db, supplier, year, limit=limit, offset=offset, history_limit=history_limit, history_offset=history_offset))}


@router.get("/central/supplier-extras")
def central_supplier_extras(supplier: str = Query(..., min_length=1), role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Costi extra del fornitore (carburante, accise, trasporto, sconti, bollo, CONAI, resi, servizi…) dalla cache PC."""
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from ..supplier_extras import supplier_extras
    return {"supplier": supplier, **supplier_extras(db, supplier)}


@router.post("/central/supplier-orders/import")
async def import_supplier_orders(supplier: str = Query(..., min_length=1), file: UploadFile = File(...), role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from ..supplier_orders import save_sheet
    from ..supplier_order_sheet import parse_order_workbook
    content = await file.read()
    if len(content) > 25 * 1024 * 1024:
        raise HTTPException(413, "File troppo grande (max 25 MB)")
    try:
        data = parse_order_workbook(content)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception:
        raise HTTPException(400, "File non leggibile: serve un .xlsx nel formato «Ordini fornitore».")
    save_sheet(db, supplier, file.filename, data)
    from .. import central_service
    from ..supplier_orders import _key
    shared = await central_service.central_sheet_save(_key(supplier), supplier, file.filename, data)
    return {"ok": True, "shared": shared, "supplier": supplier, "movements": len(data["movements"]), "price_rows": len(data["prices"]), "invoices": len(data["invoices"])}


@router.get("/central/supplier-orders/export")
async def export_supplier_orders(supplier: str = Query(..., min_length=1), year: int | None = None, max_rows_per_sheet: int | None = Query(None, ge=0, le=20000), role: str = Depends(current_role), db: Session = Depends(get_db)):
    """Excel con le stesse schede del foglio ordini caricato per il fornitore."""
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from fastapi.responses import Response
    from ..supplier_orders import sheet_identity_map
    from ..supplier_order_sheet import build_workbook_from_sheet_data
    sheet = await _shared_sheet(db, supplier)
    if not sheet:
        raise HTTPException(404, "Nessun foglio ordini caricato per questo fornitore")
    content = build_workbook_from_sheet_data(sheet["data"], supplier, year=year, identity_by_key=sheet_identity_map(db, supplier, sheet["data"]), identity_mode=get_product_identity_mode(db), max_rows_per_sheet=max_rows_per_sheet)
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", supplier).strip("_") or "fornitore"
    return Response(content, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", headers={"Content-Disposition": f'attachment; filename="Ordini_{safe}.xlsx"'})


@router.get("/central/supplier-orders/article")
async def central_supplier_order_article(supplier: str = Query(..., min_length=1), code: str = Query(..., min_length=1), key_type: str | None = None, unit: str | None = None, history_limit: int = Query(500, ge=0, le=20000), history_offset: int | None = Query(None, ge=0), role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from ..supplier_orders import sheet_identity_map
    from ..supplier_order_sheet import article_page
    sheet = await _shared_sheet(db, supplier)
    if not sheet:
        raise HTTPException(404, "Nessun foglio ordini caricato per questo fornitore")
    if key_type not in (None, "code", "description"):
        raise HTTPException(400, "key_type non valido")
    return article_page(sheet["data"], code, identity_by_key=sheet_identity_map(db, supplier, sheet["data"]), identity_mode=get_product_identity_mode(db), key_type=key_type, unit=unit, history_limit=history_limit, history_offset=history_offset)


@router.get("/central/sync/status")
def central_sync_status(role: str = Depends(current_role)):
    if role not in {"developer", "supremo"}: raise HTTPException(403, "Permesso insufficiente")
    from ..database import SessionLocal
    db = SessionLocal()
    try:
        checkpoint = db.get(AppSetting, "central_sync_at")
        return {"configured": central_configured(), "last_sync_at": checkpoint.value if checkpoint else None, **cache_status(db)}
    finally: db.close()


@router.get("/central/summary")
def central_summary(role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    from ..dashboard_service import dashboard_snapshot
    return {"offline": not central_configured(), **dashboard_snapshot(db), "anomalies": []}


@router.get("/cache/bootstrap/status")
def cache_bootstrap_status(role: str = Depends(current_role), db: Session = Depends(get_db)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    return bootstrap_status(db)


@router.post("/cache/bootstrap")
async def cache_bootstrap(payload: dict | None = None, role: str = Depends(current_role)):
    """Scarica fatture e recensioni nella cache SQLite per uso offline."""
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    body = payload or {}
    background = bool(body.get("background", True))
    full = bool(body.get("full", False))
    if background:
        return schedule_bootstrap(force=True, full=full)
    return await run_local_cache_bootstrap(force=True, full=full)


@router.post("/central/sync")
async def central_sync(role: str = Depends(current_role)):
    if role not in {"developer", "supremo"}: raise HTTPException(403, "Permesso insufficiente")
    return await refresh_central_cache()


@router.post("/sync/push")
async def sync_push(payload: dict, role: str = Depends(current_role)):
    if role not in {"developer", "supremo"}:
        raise HTTPException(403, "Permesso insufficiente")
    return await push_to_supabase(payload)
