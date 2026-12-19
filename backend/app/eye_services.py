import json
import re
import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from rapidfuzz import fuzz
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload
from .auth_models import LocalCredential
from .auth_service import DEFAULT_PIN, set_pin
from .config import settings
from .models import (
    Alert, EmergingTheme, Hotel, Invoice, InvoiceMeta, InvoiceRow, InvoiceRowPolicy,
    Review, ReviewCategory, ReviewTag, RoleExclusion, Room, Supplier, UserProfile,
)
from .normalization import normalize_text
from .review_sync import ensure_review_state

HOTEL_SEEDS = [
    ("gio", "Hotel Giò"),
    ("choco", "Chocohotel"),
    ("brigantino", "Hotel Il Brigantino"),
]
ROLE_SEEDS = [
    ("sviluppatore", "Sviluppatore", "developer", True),
    ("supremo", "Supremo", "supremo", True),
]
REVIEW_CATEGORY_SEEDS = [
    "Camere / Arredi", "Ristorante", "Colazione", "Staff", "Letti", "Pulizia",
    "Altro", "Parcheggio", "Posizione", "Cuscini",
]
ACCOUNTING_EXCLUSION_KEYWORDS = {
    "carburante", "gasolio", "benzina", "diesel", "sconto", "abbuono", "arrotondamento",
    "trasporto", "spese trasporto", "spese bancarie", "bollo", "cauzione", "interessi",
    "contributo conai", "ritenuta", "acconto",
}
CATEGORY_KEYWORDS = {
    "Camere / Arredi": ["camera", "camere", "stanza", "stanze", "albergo", "hotel", "struttura", "strutture", "bagno", "sedia", "sedie", "arredo", "mobili", "mobilio", "armadio", "comodino"],
    "Ristorante": ["ristorante", "cena", "pranzo", "menu", "menù", "cucina", "cocktail"],
    "Colazione": ["colazione", "breakfast", "buffet", "cornetto", "croissant", "caffè", "caffe", "cappuccino", "salato", "frutta"],
    "Staff": ["staff", "personale", "reception", "receptionist", "servizio", "servizi", "massaggio", "massaggi", "gentile", "gentilissimo", "gentilissima", "cordiale", "cordialissimo", "cordialissima", "disponibile", "cortese"],
    "Letti": ["letto", "letti", "materasso", "materassi"],
    "Pulizia": ["pulizia", "pulito", "pulita", "pulitissimo", "pulitissima", "pulitissimi", "pulitissime", "sporco", "sporca", "igiene"],
    "Parcheggio": ["parcheggio", "garage", "posto auto"],
    "Posizione": ["posizione", "zona", "centro", "vicino", "distanza"],
    "Cuscini": ["cuscino", "cuscini"],
}
POSITIVE_WORDS = {"ottimo", "ottima", "ottimi", "ottime", "eccellente", "pulito", "pulita", "pulitissimo", "pulitissima", "pulitissimi", "pulitissime", "gentile", "gentilissimo", "gentilissima", "comodo", "comoda", "confortevole", "confortevoli", "agevole", "agevoli", "funzionale", "funzionali", "spazioso", "spaziosa", "silenzioso", "silenziosa", "buono", "buona", "perfetto", "perfetta", "fantastico", "fantastica", "fantastiche", "super", "ricca", "ricco", "abbondante", "abbondanti", "accettabile", "cordiale", "cordialissimo", "cordialissima", "disponibile", "accogliente", "divina", "bello", "bella", "belle", "bravo", "bravissimi", "onesto", "onestissimo", "ampio", "ampia", "ampi", "ampie", "vicino", "vicina", "vicini", "innovativa", "garantiti", "molta", "molte", "scelta", "varietà", "varieta", "ok"}
NEGATIVE_WORDS = {"pessimo", "pessima", "scarso", "scarsa", "sporco", "sporca", "rigido", "rigida", "rigide", "rumore", "rumoroso", "rumorosa", "rotto", "rotta", "scomodo", "scomoda", "disagio", "disagevole", "cattivo", "cattiva", "odore", "freddo", "caldo", "lento", "lenta", "evitare", "migliorare", "problema", "problemi", "stretto", "stretta", "vecchio", "vecchia", "datato", "datata", "datate", "distante", "lontano", "lontana", "pochi", "poche", "poco", "poca", "limitato", "limitata", "limitate", "deludente", "neo", "vuoto", "vuota", "vuoti", "vuote", "lontani", "lontane"}
# "non è per nulla lontano": la negazione può essere rinforzata (per nulla, affatto, per niente);
# più marcatori nella stessa finestra valgono come una sola negazione, non si annullano a vicenda.
NEGATIONS = {"non", "mai", "nessun", "nessuna", "senza", "nulla", "niente", "affatto", "nemmeno", "neanche", "mica", "privo", "priva"}
NEGATION_WINDOW = 4


def seed_eye_supremo(db: Session) -> None:
    for code, name in HOTEL_SEEDS:
        if not db.scalar(select(Hotel).where(Hotel.code == code)):
            db.add(Hotel(code=code, name=name))
    db.flush()
    for username, display, role, can_manage in ROLE_SEEDS:
        if not db.scalar(select(UserProfile).where(UserProfile.username == username)):
            db.add(UserProfile(username=username, display_name=display, role_name=role, can_manage_config=can_manage))
    db.flush()
    # Il seed viene eseguito a ogni avvio: preserva credenziali e sessioni esistenti.
    for user in db.scalars(select(UserProfile)).all():
        user.role_name = "developer" if user.username == "sviluppatore" else "supremo"
        user.can_manage_config = True
        if not settings.central_identity_enabled and db.get(LocalCredential, user.id) is None:
            set_pin(db, user, DEFAULT_PIN)
    for name in REVIEW_CATEGORY_SEEDS:
        if not db.scalar(select(ReviewCategory).where(ReviewCategory.name == name)):
            db.add(ReviewCategory(name=name, auto_learned=False))
    db.commit()


def classify_invoice_row(description: str) -> tuple[str, str | None]:
    text = normalize_text(description)
    for keyword in ACCOUNTING_EXCLUSION_KEYWORDS:
        if keyword in text:
            return "accounting_excluded", keyword
    if len(text) < 2:
        return "review", "descrizione insufficiente"
    return "product", None


def ensure_invoice_metadata(db: Session, invoice: Invoice, hotel_id: int | None = None) -> InvoiceMeta:
    meta = db.get(InvoiceMeta, invoice.id)
    if not meta:
        meta = InvoiceMeta(invoice_id=invoice.id, hotel_id=hotel_id, sync_uuid=str(uuid.uuid4()), sync_status="local")
        db.add(meta)
    elif hotel_id is not None:
        meta.hotel_id = hotel_id
    return meta


def apply_row_policies(db: Session, invoice: Invoice) -> None:
    for row in invoice.rows:
        status, reason = classify_invoice_row(row.descrizione_originale)
        policy = db.get(InvoiceRowPolicy, row.id)
        if not policy:
            db.add(InvoiceRowPolicy(row_id=row.id, analysis_status=status, exclusion_reason=reason))


def role_exclusions(db: Session, role_name: str) -> list[RoleExclusion]:
    # Livelli eliminati: nessun profilo attivo usa più le esclusioni per ruolo.
    return []


def row_visible_to_role(db: Session, role_name: str, row: InvoiceRow, supplier: Supplier | None = None) -> bool:
    policy = row.policy
    if policy and policy.analysis_status == "accounting_excluded":
        return False
    text = normalize_text(row.descrizione_originale)
    product = normalize_text(row.product.nome_canonico) if row.product else ""
    supplier_name = normalize_text(supplier.ragione_sociale) if supplier else ""
    for rule in role_exclusions(db, role_name):
        needle = normalize_text(rule.value)
        if rule.exclusion_type == "keyword" and needle in text:
            return False
        if rule.exclusion_type == "product" and needle in product:
            return False
        if rule.exclusion_type == "supplier" and needle in supplier_name:
            return False
        if rule.exclusion_type == "category" and row.product and normalize_text(row.product.categoria or "") == needle:
            return False
    return True


def invoice_search(db: Session, query: str, role_name: str = "developer", limit: int | None = None) -> list[dict]:
    """Delega all'indice FTS: ricerca estesa a tutto l'archivio, senza tetti nascosti."""
    from .search_index import invoice_search as fts_invoice_search
    return fts_invoice_search(db, query, role_name=role_name, limit=limit)


def invoice_search_summary(records: list[dict]) -> dict:
    return {
        "rows": len(records),
        "invoices": len({r["invoice_id"] for r in records}),
        "row_total": round(sum(r["row_total"] for r in records), 2),
        "quantity": round(sum(r["quantity"] for r in records), 4),
    }


def classify_review_text(db: Session, text: str, hotel_id: int | None = None) -> list[dict]:
    matches = []
    raw_sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if s.strip()] or [text]
    emoji_context: str | None = None
    for raw_sentence in raw_sentences:
        # A single review sentence can contain independent judgements joined by
        # commas (e.g. "colazione ottima, croissant da migliorare"). Analyse
        # those clauses independently so one positive aspect cannot mask a
        # negative aspect in the same sentence.
        clauses = [s.strip() for s in re.split(r"\s*(?:[,;]|\bma\b|\bperò\b|\bnonostante\b|\btuttavia\b|\bunico\s+neo\b|(?=\bcomunque\b))\s*", raw_sentence, flags=re.I) if s.strip()] or [raw_sentence]
        active_categories: set[str] = set()
        for clause in clauses:
            if re.match(r"comunque\b", clause, re.I):
                emoji_context = None
            sentence = normalize_text(clause)
            tokens = set(re.findall(r"[a-zà-ÿ]+", sentence))
            positive = 0
            negative = 0
            ordered_tokens = re.findall(r"[a-zà-ÿ]+", sentence)
            for index, token in enumerate(ordered_tokens):
                window = ordered_tokens[max(0, index - NEGATION_WINDOW):index]
                inverted = any(negation in window for negation in NEGATIONS)
                if token in POSITIVE_WORDS:
                    negative += 1 if inverted else 0
                    positive += 0 if inverted else 1
                elif token in NEGATIVE_WORDS:
                    positive += 1 if inverted else 0
                    negative += 0 if inverted else 1
            # The meaning belongs to the phrase, not to an isolated token:
            # ``pochi passi`` means close/convenient, while ``pochi`` alone
            # can still indicate scarcity.
            if re.search(r"\bpochi\s+passi\b", sentence):
                negative = max(0, negative - 1)
                positive += 1
            if re.search(r"\bnon\b[^.!?\n]{0,60}\b(?:molti|molte|molto|molta|aveva|avevano|c['’]era|c['’]erano)\b", sentence):
                negative += 1
            if re.search(r"\b(?:al|sotto)\s+di\s+sotto\b|\bsotto\s+le\s+aspettative\b", sentence):
                negative += 1
            if any(symbol in clause for symbol in ("😊", "🙂", "😃")):
                emoji_context = "positive"
                positive += 1
            if any(symbol in clause for symbol in ("☹", "🙁", "😞", "😡")):
                emoji_context = "negative"
                negative += 1
            if emoji_context == "positive" and not positive and not negative:
                positive += 1
            elif emoji_context == "negative" and not positive and not negative:
                negative += 1
            polarity = "negative" if negative > positive else "positive" if positive > negative else "neutral"
            if polarity == "neutral":
                continue
            for category, keywords in CATEGORY_KEYWORDS.items():
                hits = [k for k in keywords if normalize_text(k) in sentence]
                if hits:
                    active_categories.add(category)
                if not hits and category in active_categories:
                    hits = ["contesto"]
                if hits:
                    cat = db.scalar(select(ReviewCategory).where(ReviewCategory.name == category))
                    if cat:
                        matches.append({"category_id": cat.id, "category": cat.name, "polarity": polarity, "confidence": min(1.0, .65 + .08 * len(hits)), "excerpt": clause[:240]})
    # A review can mention the same aspect in several clauses; expose one
    # category/polarity tag per review instead of producing duplicate rows.
    unique: dict[tuple[int, str], dict] = {}
    for match in matches:
        key = (match["category_id"], match["polarity"])
        previous = unique.get(key)
        if previous is None or match["confidence"] > previous["confidence"]:
            unique[key] = match
    return list(unique.values())


def register_emerging_theme(db: Session, hotel_id: int | None, name: str) -> EmergingTheme:
    normalized = normalize_text(name)[:120]
    theme = db.scalar(select(EmergingTheme).where(EmergingTheme.hotel_id == hotel_id, EmergingTheme.normalized == normalized))
    if theme:
        theme.occurrences += 1
        theme.last_seen = datetime.now()
        return theme
    theme = EmergingTheme(hotel_id=hotel_id, name=name[:120], normalized=normalized, occurrences=1)
    db.add(theme)
    return theme


def add_review(db: Session, *, hotel_id: int, text: str, review_date: date, rating: Decimal | None = None,
               room_code: str | None = None, source: str | None = None, author: str | None = None,
               raw_file: str | None = None) -> Review:
    room = None
    if room_code:
        room = db.scalar(select(Room).where(Room.hotel_id == hotel_id, Room.code == room_code))
        if not room:
            room = Room(hotel_id=hotel_id, code=room_code); db.add(room); db.flush()
    review = Review(hotel_id=hotel_id, room_id=room.id if room else None, source=source, author=author,
                    rating=rating, date=review_date, text=text, raw_file=raw_file, sync_uuid=str(uuid.uuid4()))
    db.add(review); db.flush(); ensure_review_state(db, review)
    tags = classify_review_text(db, text, hotel_id)
    for tag in tags:
        db.add(ReviewTag(review_id=review.id, category_id=tag["category_id"], polarity=tag["polarity"], confidence=tag["confidence"], excerpt=tag.get("excerpt")))
    # Unknown noun-like tokens become candidates only after recurrence; avoids category explosion.
    known = {normalize_text(x) for values in CATEGORY_KEYWORDS.values() for x in values}
    emerging_tokens = list(dict.fromkeys(
        t for t in normalize_text(text).split()
        if len(t) >= 6 and t not in known
    ))
    for token in emerging_tokens[:8]:
        if token not in POSITIVE_WORDS and token not in NEGATIVE_WORDS:
            register_emerging_theme(db, hotel_id, token)
    db.commit(); db.refresh(review)
    return review


PLAUSIBLE_ROOM_CODE = re.compile(r"\d{3,4}[A-Za-z]?")


def is_plausible_room_code(code: str | None) -> bool:
    """Criterio unico di plausibilità del codice camera (ranking, medie, timeline).

    Le camere degli hotel Apice sono 3–4 cifre con eventuale lettera finale
    (es. 325, 1108A). Codici di 1–2 cifre sono quasi sempre voti letti per
    errore dai digest («Vista dalla camera 10») e i codici non numerici sono
    parole, non camere: entrambi trattati come «senza camera». Specchio di
    `isPlausibleRoomCode` in `frontend/src/lib/roomAverages.ts`.
    """
    return bool(PLAUSIBLE_ROOM_CODE.fullmatch((code or "").strip()))


def normalized_review_rating(rating, source: str | None) -> float | None:
    """Voto riportato sulla scala /10: Google e TripAdvisor (scala /5) valgono ×2,
    Booking e le altre fonti sono già /10. Specchio di `normalizedReviewRating`
    in `frontend/src/lib/reviewRating.ts`."""
    if rating is None:
        return None
    scale = 2 if (source or "").strip().casefold() in {"google", "tripadvisor"} else 1
    return float(rating) * scale


def review_rankings(db: Session, hotel_id: int | None = None, limit: int = 5) -> dict:
    # Formula unica del ranking camere (identica nel motore web `rankings`):
    # rating = media dei voti normalizzati /10 delle recensioni con voto;
    # score = rating × (0,6 + 0,4 × min(1, recensioni/10)).
    # Nessun termine di sentiment: il `sentiment_score` non entra nel ranking.
    # Le camere senza nemmeno un voto NON entrano nel ranking (rating assente,
    # dichiarato `rating: None`): restano conteggiate nelle recensioni.
    room_rows = db.execute(
        select(Room.code, Hotel.name, Review.rating, Review.source)
        .select_from(Review).join(Hotel, Review.hotel_id == Hotel.id).join(Room, Review.room_id == Room.id)
        .where(*( [Review.hotel_id == hotel_id] if hotel_id else [] ))
    ).all()
    rooms: dict[tuple[str, str], dict] = {}
    for code, hotel, raw_rating, source in room_rows:
        if not is_plausible_room_code(code):
            continue
        entry = rooms.setdefault((hotel, code.strip()), {"room": code.strip(), "hotel": hotel, "n": 0, "rated": 0, "sum": 0.0})
        entry["n"] += 1
        normalized = normalized_review_rating(raw_rating, source)
        if normalized is not None:
            entry["rated"] += 1
            entry["sum"] += normalized
    scored_rooms = []
    for entry in rooms.values():
        if not entry["rated"]:
            continue
        rating = entry["sum"] / entry["rated"]
        confidence = min(1.0, entry["n"] / 10)
        score = rating * (0.6 + 0.4 * confidence)
        scored_rooms.append({"room": entry["room"], "hotel": entry["hotel"], "reviews": entry["n"], "rating": round(rating, 2), "score": round(score, 3)})
    scored_rooms.sort(key=lambda x: x["score"], reverse=True)

    service_rows = db.execute(
        select(ReviewCategory.name, ReviewTag.polarity, func.count(ReviewTag.id))
        .select_from(ReviewTag).join(Review, ReviewTag.review_id == Review.id).join(ReviewCategory, ReviewTag.category_id == ReviewCategory.id)
        .where(*( [Review.hotel_id == hotel_id] if hotel_id else [] ))
        .group_by(ReviewCategory.name, ReviewTag.polarity)
    ).all()
    service_counts = defaultdict(lambda: {"positive": 0, "negative": 0})
    for name, polarity, count in service_rows:
        service_counts[name][polarity] += count
    services = []
    for name, counts in service_counts.items():
        total = counts["positive"] + counts["negative"]
        score = (counts["positive"] - counts["negative"]) / total if total else 0
        services.append({"service": name, **counts, "mentions": total, "score": round(score, 3)})
    services.sort(key=lambda x: x["score"], reverse=True)
    return {
        "best_rooms": scored_rooms[:limit],
        "worst_rooms": list(reversed(scored_rooms[-limit:])),
        "best_services": services[:limit],
        "worst_services": list(reversed(services[-limit:])),
    }


ROOM_RANKING_CATEGORIES = {"Camere / Arredi", "Letti", "Pulizia"}


def _room_review_score(review: Review) -> tuple[float | None, int, int]:
    """Normalise one room review to a comparable 0–10 score.

    The guest's score remains the strongest signal.  When room-specific tags
    are available, they temper it so a new negative defect is visible in the
    timeline even if the source score is not yet present.
    """
    tags = [tag for tag in review.tags if tag.category and tag.category.name in ROOM_RANKING_CATEGORIES]
    positive = sum(tag.polarity != "negative" for tag in tags)
    negative = sum(tag.polarity == "negative" for tag in tags)
    source = (review.source or "").strip().casefold()
    score = None
    if review.rating is not None:
        scale = 2 if source in {"google", "tripadvisor"} else 1
        score = float(review.rating) * scale
    if positive or negative:
        tag_score = positive / (positive + negative) * 10
        score = tag_score if score is None else (score * 2 + tag_score) / 3
    return (round(score, 2) if score is not None else None, positive, negative)


def room_rating_timeline(db: Session, hotel_id: int | None = None) -> list[dict]:
    """Return ranking periods that change only when the room's state changes.

    A period starts with the first dated signal and remains valid until the
    day before a material change.  This keeps a past good period visible when
    later negative feedback lowers the current room score.
    """
    rows = db.scalars(
        select(Review)
        .options(selectinload(Review.room), selectinload(Review.hotel), selectinload(Review.tags).selectinload(ReviewTag.category))
        .where(Review.room_id.is_not(None), *([Review.hotel_id == hotel_id] if hotel_id else []))
        .order_by(Review.date, Review.id)
    ).unique().all()
    grouped: dict[tuple[int, int], list[Review]] = defaultdict(list)
    for review in rows:
        if review.room is not None:
            grouped[(review.hotel_id, review.room_id)].append(review)

    result = []
    for _, reviews in grouped.items():
        periods: list[dict] = []
        window: list[float] = []
        for review in reviews:
            score, positive, negative = _room_review_score(review)
            if score is None:
                continue
            window.append(score)
            window = window[-3:]
            # The newest feedback weighs more: a fresh defect must not be
            # hidden by an old favourable stay.
            weights = list(range(1, len(window) + 1))
            dynamic_score = round(sum(value * weight for value, weight in zip(window, weights)) / sum(weights), 2)
            status = "attenzione" if dynamic_score < 6 else "monitorare" if dynamic_score < 7.5 else "ok"
            causes = sorted({tag.category.name for tag in review.tags if tag.polarity == "negative" and tag.category and tag.category.name in ROOM_RANKING_CATEGORIES})
            previous = periods[-1] if periods else None
            changed = previous is None or previous["status"] != status or abs(dynamic_score - previous["score"]) >= 1
            if changed:
                if previous:
                    previous["to"] = (review.date - timedelta(days=1)).isoformat()
                periods.append({
                    "from": review.date.isoformat(), "to": None, "score": dynamic_score,
                    "status": status, "reviews": 1, "positive": positive,
                    "negative": negative, "causes": causes,
                })
            else:
                previous["reviews"] += 1
                previous["positive"] += positive
                previous["negative"] += negative
                previous["causes"] = sorted(set(previous["causes"]) | set(causes))

        if periods:
            room = reviews[0].room
            hotel = reviews[0].hotel
            result.append({
                "hotel": hotel.name, "hotel_code": hotel.code, "room": room.code,
                "current_score": periods[-1]["score"], "current_status": periods[-1]["status"],
                "periods": periods,
            })
    return sorted(result, key=lambda item: (item["current_score"], item["hotel"], item["room"]))


def create_price_alerts(db: Session, invoice: Invoice, threshold_pct: float = 20.0) -> list[Alert]:
    created = []
    for row in invoice.rows:
        if row.policy and row.policy.analysis_status != "product":
            continue
        if not row.descrizione_normalizzata:
            continue
        history = db.scalars(
            select(InvoiceRow).join(Invoice).where(
                InvoiceRow.id != row.id,
                InvoiceRow.descrizione_normalizzata == row.descrizione_normalizzata,
                Invoice.data < invoice.data,
            ).order_by(Invoice.data.desc()).limit(10)
        ).all()
        prices = [float(x.prezzo_normalizzato or x.prezzo_unitario) for x in history if float(x.prezzo_normalizzato or x.prezzo_unitario) > 0]
        current = float(row.prezzo_normalizzato or row.prezzo_unitario)
        if not prices or current <= 0:
            continue
        avg = sum(prices) / len(prices)
        change = ((current - avg) / avg) * 100 if avg else 0
        if change >= threshold_pct:
            meta = db.get(InvoiceMeta, invoice.id)
            alert = Alert(hotel_id=meta.hotel_id if meta else None, kind="price_increase", severity="high" if change >= 35 else "warning",
                          title=f"Aumento prezzo {change:.1f}%", description=f"{row.descrizione_originale}: {current:.2f} contro media {avg:.2f}",
                          entity_type="invoice_row", entity_id=row.id)
            db.add(alert); created.append(alert)
    return created

