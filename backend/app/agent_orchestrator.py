from __future__ import annotations

import asyncio
import json
import re
from collections import Counter, deque
from dataclasses import dataclass
from typing import Any, Awaitable

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from .central_cache import cached_row_search
from .central_service import central_invoice_search, configured as central_configured
from .database import SessionLocal
from .eye_services import invoice_search_summary, review_rankings
from .model_layers import AiRuntime, generate_with_layers, resolve_ai_runtime
from .models import CentralInvoiceCache, Hotel, Invoice, Review, Room, Supplier
from .product_identity import get_product_identity_mode
from .product_identity_integration import (
    canonical_uuid,
    cap_excluded_points,
    finite_float,
    reliability_summary,
    selector_totals,
    validate_central_identity_contract,
)
from .report_service import _cache_complete, historical_product_report
from .review_cache import cached_review_search
from .product_taxonomy import (
    extract_product_query,
    row_matches_product_query,
    supplier_breakdown,
)
from .search_index import identity_preview_rows, invoice_search

# Limiti snelli per Ask: meno token verso l'LLM. La ricerca SQL/FTS invece
# interroga tutto l'indice (anche 20k+ righe), non solo le ultime fatture.
ASK_ROW_LIMIT = 24  # solo contesto passato all'LLM; la ricerca sotto è senza tetto
ASK_REVIEW_LIMIT = 8
ASK_HISTORY_LIMIT = None  # storico prezzi su tutte le osservazioni
ASK_NUM_PREDICT = 260
ASK_NUM_CTX = 3072
ASK_CACHE_LIMIT = 5000


def _diversify_by_supplier(records: list[dict], *, supplier_key: str = "supplier", limit: int | None = None) -> list[dict]:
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
            if not bucket:
                continue
            out.append(bucket.popleft())
            remaining -= 1
            if limit is not None and len(out) >= limit:
                return out
    return out


@dataclass(frozen=True)
class AgentSpec:
    name: str
    purpose: str
    tools: tuple[str, ...]


AGENTS: dict[str, AgentSpec] = {
    "router": AgentSpec("router", "Capisce il lavoro e sceglie gli specialisti", ("classify_intent",)),
    "products": AgentSpec("products", "Trova prodotti, alias e corrispondenze pulite", ("invoice_search", "historical_product_report")),
    "classifier": AgentSpec("classifier", "Classifica Food & Beverage / Non Food e sottocategorie", ("structured_qwen",)),
    "invoices": AgentSpec("invoices", "Interpreta dati fattura e fornitori", ("invoice_search",)),
    "prices": AgentSpec("prices", "Calcola storico, medie, minimi e variazioni", ("historical_product_report")),
    "reviews": AgentSpec("reviews", "Analizza recensioni, camere, servizi e ranking", ("reviews", "rankings")),
    "verifier": AgentSpec("verifier", "Controlla coerenza, unità e falsi positivi", ("deterministic_checks",)),
    "answer": AgentSpec("answer", "Produce una risposta breve e verificabile", ("structured_qwen",)),
}

# Usiamo radici lessicali, non parole intere, così singolare/plurale e piccole
# variazioni italiane non mandano la domanda allo specialista sbagliato.
PRODUCT_HINTS = ("prodott", "prezz", "cost", "fornitor", "vend", "storic", "fattur", "acquist", "spes")
PRODUCT_SOFT_HINTS = ("meglio", "medi", "minim", "massim", "confront")
REVIEW_HINTS = (
    "recension", "camer", "staff", "pulizi", "colazion", "ristor", "servizi", "ranking",
    "sentiment", "ospit", "booking", "tripadvisor", "google", "rumor", "wifi", "wi-fi",
    "check-in", "checkin", "parchegg", "piscina", "bagno", "letto", "cuscino",
)
CLASSIFY_HINTS = ("categor", "classific", "food", "beverage", "non food", "tipologi")
PRICE_HISTORY_HINTS = ("prezz", "storic", "medi", "minim", "massim", "aument", "confront", "variaz", "meglio", "cost", "quanto")


def _asks_for_max_invoice(question: str) -> bool:
    q = question.lower()
    return "fattur" in q and any(
        phrase in q
        for phrase in (
            "totale più alto",
            "totale piu alto",
            "fattura più alta",
            "fattura piu alta",
            "importo massimo",
            "importo più alto",
            "importo piu alto",
            "più costosa",
            "piu costosa",
        )
    )


def _needs_price_history(question: str) -> bool:
    q = question.lower()
    return any(x in q for x in PRICE_HISTORY_HINTS)


def _is_simple_spend_question(question: str) -> bool:
    """Somme/conteggi chiari: risposta SQLite senza passare da Ollama."""
    q = question.lower()
    spend = any(x in q for x in ("quanto", "spes", "somma", "quante ", "totale speso", "ho speso"))
    complex_ = any(
        x in q
        for x in ("meglio", "confront", "aument", "storic", "classific", "perché", "perche", "analizz", "ranking", "sentiment")
    )
    return spend and not complex_


def _asks_best_supplier(question: str) -> bool:
    q = question.lower()
    return any(
        phrase in q
        for phrase in (
            "vende meglio",
            "vendono meglio",
            "fornitore migliore",
            "miglior fornitore",
            "chi mi vende",
            "chi vende",
            "prezzo migliore",
            "costo minore",
            "più conveniente",
            "piu conveniente",
            "meno caro",
        )
    )


def _max_invoice_context(db: Session) -> dict[str, Any] | None:
    """Return the highest positive invoice across local and central archives."""
    candidates: list[dict[str, Any]] = []
    local = db.execute(
        select(Invoice, Supplier)
        .join(Supplier, Invoice.supplier_id == Supplier.id)
        .where(Invoice.totale >= 0)
        .order_by(desc(Invoice.totale))
        .limit(1)
    ).first()
    if local:
        invoice, supplier = local
        candidates.append({
            "invoice_number": invoice.numero,
            "invoice_date": invoice.data.isoformat() if invoice.data else None,
            "supplier_name": supplier.ragione_sociale,
            "total": float(invoice.totale or 0),
            "taxable": float(invoice.imponibile or 0),
            "vat": float(invoice.iva or 0),
            "source": "local",
        })

    central = db.scalar(
        select(CentralInvoiceCache)
        .where(CentralInvoiceCache.total >= 0)
        .order_by(desc(CentralInvoiceCache.total))
        .limit(1)
    )
    if central:
        try:
            payload = json.loads(central.payload_json or "{}")
        except (TypeError, ValueError):
            payload = {}
        candidates.append({
            "invoice_number": central.invoice_number,
            "invoice_date": central.invoice_date.isoformat() if central.invoice_date else None,
            "supplier_name": central.supplier_name,
            "total": float(central.total or 0),
            "taxable": float(payload.get("taxable") or 0),
            "vat": float(payload.get("vat") or 0),
            "source": "central-cache",
            "source_filename": payload.get("source_filename"),
            "source_hash": central.source_hash,
        })
    return max(candidates, key=lambda item: item["total"]) if candidates else None


def classify_intent(question: str, *, area: str = "all") -> list[str]:
    """Sceglie gli specialisti. `area`: all | invoices | reviews."""
    q = question.lower()
    mode = (area or "all").strip().lower()
    if mode not in {"all", "invoices", "reviews"}:
        mode = "all"

    review_hit = any(x in q for x in REVIEW_HINTS)
    hard_product = any(x in q for x in PRODUCT_HINTS) or any(x in q for x in CLASSIFY_HINTS)
    soft_product = any(x in q for x in PRODUCT_SOFT_HINTS)
    # "camere migliori": review_hit vince su soft product; "vende meglio" resta prodotti.
    product_hit = hard_product or (soft_product and not review_hit)

    agents: list[str] = []
    if mode == "reviews":
        agents.append("reviews")
        if hard_product:
            agents.extend(["products", "prices"])
    elif mode == "invoices":
        # Ask Fatture: solo archivio fatture/prodotti/prezzi, niente rumore recensioni.
        agents.extend(["products", "prices", "invoices"])
        if any(x in q for x in CLASSIFY_HINTS):
            agents.append("classifier")
    else:
        # Ask unificato: consulta pure le recensioni, non solo le fatture.
        if review_hit:
            agents.append("reviews")
        if product_hit:
            agents.extend(["products", "prices"])
        if any(x in q for x in CLASSIFY_HINTS):
            agents.append("classifier")
        if not agents:
            agents.extend(["products", "reviews"])

    ordered: list[str] = []
    for name in agents:
        if name not in ordered:
            ordered.append(name)
    ordered.extend(["verifier", "answer"])
    return ordered


def _is_local_authoritative(row: dict[str, Any], identity: dict[str, Any]) -> bool:
    return bool(
        row.get("source") == "local"
        or row.get("identity_source") == "local_authoritative"
        or identity.get("source") == "local_authoritative"
    )


def _slim_identity(row: dict[str, Any], *, identity_mode: str | None = None) -> dict[str, Any]:
    """Identità compatta per LLM/UI: stato e ragione sempre presenti.

    Economica solo da contratto centrale validato o identità locale
    autorevole (``source=local``/``local_authoritative``): un dict
    ``identity`` cache/centrale confirmed senza contratto, conflict,
    archived o candidato diverso non entra mai nei numeri. In shadow
    reliable economico resta False e vale solo la preview would-be.
    """
    identity = row.get("identity") if isinstance(row.get("identity"), dict) else None
    contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else None
    mode = identity_mode if identity_mode in {"off", "shadow", "on"} else None
    if contract:
        validated = validate_central_identity_contract(contract)
        consumer_mode = mode or (validated["mode"] if validated["mode"] in {"off", "shadow", "on"} else "on")
        verified = bool(validated["reliable"])
        would = bool(validated["would_be_reliable"])
        return {
            "mode": consumer_mode,
            "state": validated["state"],
            "band": validated["band"],
            "match_status": validated["match_status"],
            "reliable": verified if consumer_mode == "on" else False,
            "would_be_reliable": bool(verified or would),
            "would_include_in_on": bool(verified or (consumer_mode == "shadow" and would and validated["state"] in {"confirmed", "auto_high"})),
            "product_uuid": validated["product_uuid"] if consumer_mode == "on" else None,
            "candidate_product_uuid": validated["candidate_product_uuid"] or (validated["product_uuid"] if consumer_mode != "on" else None),
            "canonical_name": validated["canonical_name"] if consumer_mode == "on" else validated["candidate_canonical_name"],
            "exclusion_reason": None if verified else validated["exclusion_reason"],
            "source": "central_contract",
        }
    if identity and _is_local_authoritative(row, identity):
        consumer_mode = mode or (identity.get("mode") if identity.get("mode") in {"off", "shadow", "on"} else "on")
        state = str(identity.get("state") or "unknown")
        match_status = identity.get("match_status")
        product_uuid = canonical_uuid(identity.get("product_uuid"))
        candidate_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
        canonical_name = identity.get("canonical_name")
        applied = bool(
            (identity.get("would_include_in_on") is True or identity.get("reliable") is True)
            and state in {"confirmed", "auto_high"}
            and match_status == state
            and product_uuid is not None
            and (candidate_uuid is None or candidate_uuid == product_uuid)
            and identity.get("product_status") == "active"
            and identity.get("identity_state", "confirmed") == "confirmed"
            and isinstance(canonical_name, str) and bool(canonical_name.strip())
        )
        proposed = bool(
            not applied
            and identity.get("would_be_reliable") is True
            and state == "suggested"
            and identity.get("band") == "auto_high"
            and candidate_uuid is not None
            and identity.get("product_status") == "active"
            and identity.get("identity_state", "confirmed") == "confirmed"
        )
        would_be = bool(applied or proposed)
        reason = identity.get("exclusion_reason")
        if not applied and not reason:
            reason = {
                "suggested": "identity_suggested",
                "conflict": "identity_conflict",
                "rejected": "identity_rejected",
                "legacy_unknown": "identity_legacy_unknown",
                "archived": "identity_archived",
            }.get(state, "identity_unknown")
        return {
            "mode": consumer_mode,
            "state": state,
            "band": identity.get("band"),
            "match_status": match_status,
            "reliable": bool(applied and consumer_mode == "on"),
            "would_be_reliable": would_be,
            "would_include_in_on": applied,
            "product_uuid": product_uuid if applied and consumer_mode == "on" else None,
            "candidate_product_uuid": candidate_uuid or (product_uuid if applied else None),
            "canonical_name": canonical_name if applied or candidate_uuid else None,
            "exclusion_reason": None if applied else reason,
            "source": "local_authoritative",
        }
    consumer_mode = mode or "on"
    if consumer_mode == "off":
        return {
            "mode": "off", "state": "legacy", "band": None, "match_status": None,
            "reliable": None, "would_be_reliable": False, "would_include_in_on": False,
            "product_uuid": None, "candidate_product_uuid": None,
            "canonical_name": None, "exclusion_reason": None,
        }
    # Dict identity non autorevole: stato dichiarato per badge/ragione, ma
    # mai economico e nessun product_uuid esposto.
    declared_state = str((identity or {}).get("state") or "unknown")
    if declared_state not in {"suggested", "conflict", "rejected", "archived", "legacy_unknown"}:
        declared_state = "unknown"
    reason = {
        "suggested": "identity_suggested",
        "conflict": "identity_conflict",
        "rejected": "identity_rejected",
        "archived": "identity_archived",
        "legacy_unknown": "identity_legacy_unknown",
    }.get(declared_state, "central_identity_unverified")
    candidate_uuid = canonical_uuid((identity or {}).get("candidate_product_uuid"))
    return {
        "mode": consumer_mode,
        "state": declared_state,
        "band": (identity or {}).get("band") if declared_state != "unknown" else "unknown",
        "match_status": (identity or {}).get("match_status") or "unmatched",
        "reliable": False,
        "would_be_reliable": False,
        "would_include_in_on": False,
        "product_uuid": None,
        "candidate_product_uuid": candidate_uuid if declared_state == "suggested" else None,
        "canonical_name": None,
        "exclusion_reason": reason,
        "source": "unverified",
    }
def _slim_invoice_rows(rows: list[dict[str, Any]], limit: int = ASK_ROW_LIMIT, *, identity_mode: str | None = None) -> list[dict[str, Any]]:
    slim: list[dict[str, Any]] = []
    for row in rows[:limit]:
        slim.append({
            "invoice": row.get("invoice"),
            "date": row.get("date"),
            "supplier": row.get("supplier"),
            "description": str(row.get("description") or "")[:140],
            "quantity": row.get("quantity"),
            "unit_price": row.get("unit_price"),
            "normalized_price": row.get("normalized_price"),
            "unit": row.get("unit"),
            "row_total": row.get("row_total"),
            "identity": _slim_identity(row, identity_mode=identity_mode),
        })
    return slim


def _slim_historical(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not report:
        return None
    excluded = report.get("excluded_identity_points") or []
    excluded_meta = {
        "excluded_points_total": report.get("excluded_points_total", len(excluded)),
        "excluded_points_returned": min(len(excluded), 12),
        "excluded_points_truncated": bool(
            report.get("excluded_points_truncated") or len(excluded) > 12
        ),
    }
    if not report.get("summary"):
        return {
            "summary": None,
            "identity": report.get("identity"),
            "identity_matches": [
                {
                    "canonical_name": item.get("canonical_name"),
                    "product_uuid": item.get("product_uuid"),
                    "purchases": item.get("purchases"),
                    "observations": item.get("observations", item.get("purchases")),
                    "avg_price": item.get("avg_price"),
                    "unit": item.get("unit") or item.get("price_unit"),
                    "price_unit": item.get("price_unit") or item.get("unit"),
                    "total_spend_eur": item.get("total_spend_eur"),
                    "absolute_spend_eur": item.get("absolute_spend_eur"),
                    "exclusion_reason": item.get("exclusion_reason"),
                    "label": item.get("label"),
                }
                for item in (report.get("identity_matches") or report.get("matches") or [])[:12]
            ],
            "excluded_identity_points": excluded[:12],
            **excluded_meta,
            "comparison_note": report.get("comparison_note"),
        }
    suppliers = []
    # Fino a 12 fornitori: Ask non deve collassare su un solo vendor dominante.
    for block in (report.get("suppliers") or [])[:12]:
        suppliers.append({
            "supplier": block.get("supplier"),
            "unit": block.get("unit"),
            "initial_price": block.get("initial_price"),
            "initial_date": block.get("initial_date"),
            "average_price": block.get("average_price"),
            "best_price": block.get("best_price"),
            "latest_price": block.get("latest_price"),
            "latest_date": block.get("latest_date"),
            "observations": block.get("observations"),
            "total_spend_eur": block.get("total_spend_eur"),
        })
    return {
        "summary": report.get("summary"),
        "suppliers": suppliers,
        "supplier_count": len(report.get("suppliers") or []),
        "units": report.get("units") or [],
        "comparison_note": report.get("comparison_note"),
        "identity": report.get("identity"),
        "excluded_identity_points": excluded[:12],
        **excluded_meta,
    }


def _compact_for_llm(context: dict[str, Any]) -> dict[str, Any]:
    """Contesto ridotto: meno token → generazione molto più veloce."""
    compact: dict[str, Any] = {}
    identity_mode = (context.get("identity_totals") or {}).get("mode")
    if context.get("invoice_summary"):
        compact["invoice_summary"] = context["invoice_summary"]
    if context.get("identity_totals"):
        compact["identity_totals"] = context["identity_totals"]
    if context.get("invoice_summary_unverified"):
        compact["invoice_summary_unverified"] = context["invoice_summary_unverified"]
    if context.get("invoice_rows"):
        compact["invoice_rows"] = _slim_invoice_rows(context["invoice_rows"], identity_mode=identity_mode)
    if context.get("suppliers"):
        compact["suppliers"] = (context.get("suppliers") or [])[:12]
        compact["supplier_count"] = context.get("supplier_count") or len(context.get("suppliers") or [])
    hist = _slim_historical(context.get("historical_product"))
    if hist:
        compact["historical_product"] = hist
    if context.get("max_invoice"):
        compact["max_invoice"] = context["max_invoice"]
    if context.get("reviews"):
        compact["reviews"] = [
            {
                "hotel": r.get("hotel"),
                "room": r.get("room"),
                "date": r.get("date"),
                "rating": r.get("rating"),
                "text": str(r.get("text") or "")[:220],
                "source": r.get("source"),
            }
            for r in (context.get("reviews") or [])[:ASK_REVIEW_LIMIT]
        ]
    if context.get("rankings"):
        compact["rankings"] = context["rankings"]
    if context.get("verification"):
        compact["verification"] = context["verification"]
    return compact


def _review_context(question: str, hotel_id: int | None = None) -> dict[str, Any]:
    db = SessionLocal()
    try:
        stmt = select(Review, Hotel, Room).join(Hotel, Review.hotel_id == Hotel.id).outerjoin(Room, Review.room_id == Room.id)
        if hotel_id:
            stmt = stmt.where(Review.hotel_id == hotel_id)
        tokens = [x for x in re.findall(r"\w+", question.lower()) if len(x) >= 4]
        if tokens:
            stmt = stmt.where(Review.text.ilike(f"%{tokens[-1]}%"))
        rows = db.execute(stmt.order_by(Review.date.desc()).limit(ASK_REVIEW_LIMIT)).all()
        reviews = [{
            "review_id": r.id,
            "hotel": h.name,
            "room": room.code if room else None,
            "date": r.date.isoformat(),
            "rating": float(r.rating) if r.rating is not None else None,
            "text": r.text[:280],
            "source": r.source,
            "source_origin": "local",
        } for r, h, room in rows]
        # Cache PC prima di Supabase: integra recensioni già sincronizzate in SQLite.
        if len(reviews) < ASK_REVIEW_LIMIT:
            seen = {str(r.sync_uuid) for r, _, _ in rows if getattr(r, "sync_uuid", None)}
            cached = cached_review_search(
                db,
                question,
                hotel_id=hotel_id,
                limit=ASK_REVIEW_LIMIT - len(reviews),
                exclude_sync_uuids=seen,
            )
            for item in cached:
                reviews.append({
                    "review_id": item["review_id"],
                    "hotel": item.get("hotel"),
                    "room": item.get("room"),
                    "date": item.get("date"),
                    "rating": item.get("rating"),
                    "text": item.get("text"),
                    "source": item.get("source"),
                    "source_origin": "sqlite-cache",
                })
        return {
            "reviews": reviews[:ASK_REVIEW_LIMIT],
            "rankings": review_rankings(db, hotel_id=hotel_id, limit=5),
        }
    finally:
        db.close()


def _row_key(row: dict[str, Any]) -> tuple[Any, ...]:
    """Chiave semantica dedupe locale/cache/centrale.

    Include quantità/prezzo/totale/codice/unità: linee diverse con stessa
    fattura/descrizione/data non collassano. Linee davvero identiche sono
    gestite a occorrenze in ``_product_context``.
    """
    return (
        str(row.get("supplier") or "").strip().lower(),
        str(row.get("invoice") or ""),
        str(row.get("date") or "")[:10],
        str(row.get("description") or "").strip().lower(),
        finite_float(row.get("quantity")),
        str(row.get("unit") or "").lower(),
        finite_float(row.get("unit_price")),
        finite_float(row.get("row_total") if row.get("row_total") is not None else row.get("line_total")),
        str(row.get("supplier_code") or ""),
    )


def _map_cache_item(item: dict[str, Any], *, source: str) -> dict[str, Any]:
    return {
        "row_id": item.get("id"),
        "invoice_id": item.get("source_hash") or item.get("id"),
        "invoice": item.get("invoice_number"),
        "date": item.get("invoice_date"),
        "supplier": item.get("supplier_name"),
        "description": item.get("original_description") or item.get("normalized_description"),
        "quantity": finite_float(item.get("quantity")) or 0,
        "unit_price": finite_float(item.get("unit_price")) or 0,
        "row_total": finite_float(item.get("line_total")) or 0,
        "normalized_price": finite_float(item.get("normalized_price")),
        "unit": item.get("normalized_unit") or item.get("original_unit") or item.get("unit"),
        "analysis_status": item.get("analysis_status") or "product",
        "source": source,
        "supplier_code": item.get("supplier_code") or item.get("codice_articolo_fornitore"),
        "identity": item.get("identity"),
        "product_identity": item.get("product_identity"),
    }


def _filter_product_rows(rows: list[dict[str, Any]], product_needle: str) -> list[dict[str, Any]]:
    """Tiene solo righe la cui DESCRIZIONE è il prodotto cercato (non il nome del fornitore) e di famiglia compatibile."""
    if not product_needle:
        return rows
    from .product_recognition import compatible, recognize
    from .product_taxonomy import description_matches_product

    wanted = recognize(product_needle)
    out = []
    for row in rows:
        desc = str(row.get("description") or "")
        if not row_matches_product_query(desc, product_needle) or not description_matches_product(desc, product_needle):
            continue
        if not compatible(wanted, recognize(desc)):
            continue
        out.append(row)
    return out


def _row_identity_uuid(row: dict[str, Any], *, identity_mode: str = "on") -> str | None:
    """UUID economico solo in ``on`` da contratto validato/locale autorevole."""
    if identity_mode != "on":
        return None
    slim = _slim_identity(row, identity_mode="on")
    return slim["product_uuid"] if slim.get("reliable") else None

def _row_identity_reliable(row: dict[str, Any], *, identity_mode: str = "on") -> bool:
    return _row_identity_uuid(row, identity_mode=identity_mode) is not None


def _row_declared_identity(row: dict[str, Any], *, identity_mode: str) -> dict[str, Any]:
    return _slim_identity(row, identity_mode=identity_mode)


def _row_spend(row: dict[str, Any]) -> float:
    for key in ("row_total", "line_total", "spend_eur", "totale_riga"):
        if row.get(key) is not None:
            value = finite_float(row.get(key))
            return value if value is not None else 0.0
    return (finite_float(row.get("quantity")) or 0) * (finite_float(row.get("unit_price")) or 0)


def _row_price(row: dict[str, Any]) -> float | None:
    for key in ("normalized_price", "unit_price", "price"):
        if row.get(key) is not None:
            value = finite_float(row.get(key))
            return value if value is not None and value > 0 else None
    return None

def _excluded_point(row: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    return {
        "row_id": row.get("row_id") or row.get("id"),
        "invoice_id": row.get("invoice_id"),
        "invoice": row.get("invoice"),
        "date": row.get("date"),
        "supplier": row.get("supplier"),
        "description": row.get("description"),
        "spend_eur": _row_spend(row),
        "source": row.get("source"),
        "identity": identity,
    }


def _report_from_rows(rows: list[dict[str, Any]], product_needle: str, *, identity_mode: str = "off") -> dict[str, Any] | None:
    """Storico fornitori da righe locali/cache/centrali.

    Ordine dei gate in ``on``: prima UUID affidabile (selettore multi-UUID
    anche con unità diverse), poi unità dominante. ``suggested``/auto_high
    non applicato, ignoti e contratti non validati sono esclusi e dichiarati;
    un prezzo invalido non ribattezza la ragione identità.
    In shadow i numeri restano legacy e l'identità è preview would-be.
    """
    mode = identity_mode if identity_mode in {"off", "shadow", "on"} else "off"
    prepared: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        identity = _row_declared_identity(row, identity_mode=mode)
        prepared.append({
            "row": row,
            "index": index,
            "price": _row_price(row),
            "spend_eur": _row_spend(row),
            "unit": str(row.get("unit") or "pz").lower(),
            "identity": identity,
            "uuid": _row_identity_uuid(row, identity_mode=mode),
            "declared_uuid": (
                identity.get("product_uuid") or identity.get("candidate_product_uuid")
                if identity.get("would_include_in_on")
                else None
            ),
            "preview_only": bool(row.get("preview_only")),
        })

    def entry_for(item: dict[str, Any], *, included: bool, reason: str | None) -> dict[str, Any]:
        identity = dict(item["identity"])
        identity["would_include_in_on"] = bool(included)
        identity["exclusion_reason"] = None if included else reason
        # reliability_summary richiede UUID canonico per gli inclusi; per gli
        # esclusi conserva stato/reason senza esporre un riferimento economico.
        if not included and mode == "on":
            identity["reliable"] = False
        return {"spend_eur": item["spend_eur"], "identity": identity, "row_id": item["row"].get("row_id")}

    def finish_identity(entries: list[dict], excluded: list[dict], *, product_uuid: str | None, label: str | None = None) -> tuple[dict | None, list[dict], dict]:
        if mode == "off":
            return None, [], cap_excluded_points([])[1]
        capped, meta = cap_excluded_points(excluded)
        identity = {
            **reliability_summary(entries, mode=mode),
            "product_uuid": product_uuid,
            "source": "rows",
        }
        if label:
            identity["exclusion_reason"] = label
            identity["label"] = label
        return identity, capped, meta

    valid = [item for item in prepared if item["price"] is not None]
    if mode == "on":
        reliable_valid = [item for item in valid if item["uuid"]]
        uuids = sorted({item["uuid"] for item in reliable_valid})
        if len(uuids) > 1:
            matches = []
            for uuid_value in uuids:
                for unit_value in sorted({item["unit"] for item in reliable_valid if item["uuid"] == uuid_value}):
                    values = [
                        item for item in reliable_valid
                        if item["uuid"] == uuid_value and item["unit"] == unit_value
                    ]
                    identity = dict(values[0]["identity"])
                    identity["exclusion_reason"] = "identity_multiple_candidates"
                    identity["label"] = "identity_multiple_candidates"
                    matches.append({
                        "canonical_name": identity.get("canonical_name") or values[0]["row"].get("description") or product_needle,
                        "canonical_names": [identity.get("canonical_name") or values[0]["row"].get("description") or product_needle],
                        **selector_totals([
                            {"price": item["price"], "spend_eur": item["spend_eur"]} for item in values
                        ]),
                        "unit": unit_value,
                        "price_unit": unit_value,
                        "units": [unit_value],
                        "product_uuid": uuid_value,
                        "identity": identity,
                        "exclusion_reason": "identity_multiple_candidates",
                        "label": "identity_multiple_candidates",
                    })
            entries = []
            excluded = []
            for item in prepared:
                if item["uuid"] and item["price"] is not None:
                    reason = "identity_multiple_candidates"
                elif item["uuid"]:
                    reason = "invalid_price"
                else:
                    reason = item["identity"].get("exclusion_reason") or "central_identity_unverified"
                entries.append(entry_for(item, included=False, reason=reason))
                excluded.append(_excluded_point(item["row"], entries[-1]["identity"]))
            identity, capped, meta = finish_identity(
                entries, excluded, product_uuid=None, label="identity_multiple_candidates"
            )
            return {
                "query": product_needle, "summary": None, "suppliers": [], "units": [], "dates": [],
                "identity": identity,
                "identity_matches": matches, "matches": matches,
                "excluded_identity_points": capped, **meta,
                "comparison_note": "Più prodotti affidabili: scegli la variante prima del confronto.",
            }
        selected_uuid = uuids[0] if uuids else None
        comparable_pool = reliable_valid
    else:
        selected_uuid = None
        comparable_pool = [item for item in valid if not item["preview_only"]]

    if not comparable_pool:
        if mode == "off":
            return None
        entries = []
        excluded = []
        for item in prepared:
            if mode == "on" and item["uuid"] and item["price"] is None:
                reason = "invalid_price"
            elif mode == "shadow" and item["identity"].get("would_include_in_on") and item["price"] is None:
                reason = "invalid_price"
            else:
                reason = item["identity"].get("exclusion_reason") or "identity_unknown"
            included_preview = bool(
                mode == "shadow" and item["identity"].get("would_include_in_on")
                and item["price"] is not None
            )
            entries.append(entry_for(item, included=included_preview, reason=None if included_preview else reason))
            if included_preview:
                continue
            excluded.append(_excluded_point(item["row"], entries[-1]["identity"]))
        identity, capped, meta = finish_identity(entries, excluded, product_uuid=selected_uuid)
        return {
            "query": product_needle, "summary": None, "suppliers": [], "units": [], "dates": [],
            "identity": identity, "identity_matches": [], "matches": [],
            "excluded_identity_points": capped, **meta,
            "comparison_note": "Nessuna riga affidabile con prezzo valido per il confronto.",
        }

    unit_counts: dict[str, int] = {}
    for item in comparable_pool:
        unit_counts[item["unit"]] = unit_counts.get(item["unit"], 0) + 1
    dominant_unit = max(unit_counts, key=lambda unit: unit_counts[unit])

    # Punti economici: on=solo affidabili stessa unità; off/shadow=legacy
    # (mai righe preview-only solo-alias nei numeri legacy shadow).
    economic = [
        item for item in valid
        if not item["preview_only"]
        and (mode != "on" or (item["uuid"] == selected_uuid and item["unit"] == dominant_unit))
    ]
    # Preview shadow prevede on: pool affidabile dichiarato (incluse
    # solo-alias), unità dominante su quel pool, non sul legacy.
    preview_pool = [
        item for item in valid
        if item["identity"].get("would_include_in_on") and item["declared_uuid"]
    ]
    preview_unit_counts: dict[str, int] = {}
    for item in preview_pool:
        preview_unit_counts[item["unit"]] = preview_unit_counts.get(item["unit"], 0) + 1
    preview_dominant_unit = (
        max(preview_unit_counts, key=lambda unit: preview_unit_counts[unit])
        if preview_unit_counts else dominant_unit
    )
    declared_uuids = sorted({item["declared_uuid"] for item in preview_pool})
    shadow_selected_uuid = declared_uuids[0] if len(declared_uuids) == 1 else None
    entries = []
    excluded = []
    for item in prepared:
        if mode == "on":
            included = bool(item["uuid"] == selected_uuid and item["price"] is not None and item["unit"] == dominant_unit)
            if included:
                reason = None
            elif item["uuid"] and item["price"] is None:
                reason = "invalid_price"
            elif item["uuid"]:
                reason = "unit_incompatible"
            else:
                reason = item["identity"].get("exclusion_reason") or "central_identity_unverified"
        elif mode == "shadow":
            included = bool(
                item["identity"].get("would_include_in_on")
                and item["price"] is not None
                and item["unit"] == preview_dominant_unit
                and shadow_selected_uuid is not None
                and item["declared_uuid"] == shadow_selected_uuid
            )
            if included:
                reason = None
            elif len(declared_uuids) > 1 and item["identity"].get("would_include_in_on"):
                reason = "identity_multiple_candidates"
            elif item["identity"].get("would_include_in_on") and item["price"] is None:
                reason = "invalid_price"
            elif item["identity"].get("would_include_in_on"):
                reason = "unit_incompatible"
            else:
                reason = item["identity"].get("exclusion_reason") or "identity_unknown"
        else:
            included = item["price"] is not None
            reason = None if included else "invalid_price"
        entries.append(entry_for(item, included=included, reason=reason))
        if mode != "off" and not included:
            excluded.append(_excluded_point(item["row"], entries[-1]["identity"]))

    by_supplier_unit: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in economic:
        row = item["row"]
        point = {
            "row_id": row.get("row_id") or row.get("id"),
            "invoice_id": row.get("invoice_id"),
            "invoice": row.get("invoice"),
            "date": str(row.get("date") or "")[:10],
            "supplier": str(row.get("supplier") or "—"),
            "description": row.get("description"),
            "price": item["price"],
            "quantity": row.get("quantity"),
            "unit": item["unit"],
            "spend_eur": item["spend_eur"],
            "source": row.get("source") or "rows",
            "supplier_code": row.get("supplier_code"),
            "identity": entries[item["index"]]["identity"] if mode != "off" else None,
        }
        by_supplier_unit.setdefault((point["supplier"], item["unit"]), []).append(point)

    supplier_blocks = []
    for (name, unit), points in by_supplier_unit.items():
        points.sort(key=lambda point: (str(point.get("date") or ""), str(point.get("row_id") or "")))
        previous = None
        for point in points:
            delta = None if previous is None else round(point["price"] - previous, 4)
            point["delta"] = delta
            point["delta_pct"] = None if previous in (None, 0) else round(delta / previous * 100, 2)
            point["trend"] = "initial" if previous is None else ("up" if delta > 0 else "down" if delta < 0 else "same")
            previous = point["price"]
        prices = [point["price"] for point in points]
        best = min(points, key=lambda point: point["price"])
        supplier_blocks.append({
            "supplier": name,
            "unit": unit,
            "comparable": unit == dominant_unit,
            "initial_price": prices[0],
            "initial_date": points[0]["date"],
            "average_price": round(sum(prices) / len(prices), 4),
            "best_price": best["price"],
            "best_date": best.get("date"),
            "latest_price": points[-1]["price"],
            "latest_date": points[-1].get("date"),
            "observations": len(points),
            "total_spend_eur": round(sum(point["spend_eur"] for point in points), 2),
            "absolute_spend_eur": round(sum(abs(point["spend_eur"]) for point in points), 2),
            "points": points,
        })
    supplier_blocks.sort(key=lambda block: (block["unit"] != dominant_unit, block["average_price"], block["supplier"].lower()))
    comparable_blocks = [block for block in supplier_blocks if block["unit"] == dominant_unit]
    comparable_points = [point for block in comparable_blocks for point in block["points"]]
    best_supplier = min(comparable_blocks, key=lambda block: block["average_price"])
    dated_all = sorted(comparable_points, key=lambda point: str(point.get("date") or ""))
    best_point = min(comparable_points, key=lambda point: point["price"])
    summary = {
        "product": product_needle or "prodotto",
        "unit": dominant_unit,
        "initial_price": dated_all[0]["price"],
        "initial_date": dated_all[0].get("date"),
        "average_price": round(sum(point["price"] for point in comparable_points) / len(comparable_points), 4),
        "best_price": best_point["price"],
        "best_date": best_point.get("date"),
        "latest_price": dated_all[-1]["price"],
        "latest_date": dated_all[-1].get("date"),
        "best_supplier": best_supplier["supplier"],
        "best_supplier_average": best_supplier["average_price"],
        "best_supplier_observations": best_supplier["observations"],
    }
    identity, capped, meta = finish_identity(
        entries, excluded, product_uuid=selected_uuid if mode == "on" else shadow_selected_uuid
    )
    return {
        "query": product_needle,
        "summary": summary,
        "suppliers": supplier_blocks,
        "units": sorted({block["unit"] for block in supplier_blocks}),
        "dates": sorted({point["date"] for point in comparable_points if point.get("date")}),
        "identity": identity,
        "identity_matches": [],
        "excluded_identity_points": capped,
        **meta,
        "comparison_note": "Confronto costruito da cache/centrale e fatture locali trovate.",
    }



def _point_key(point: dict[str, Any]) -> tuple[Any, ...]:
    source = str(point.get("source") or "local")
    if source in {"sqlite-cache", "supabase", "central"}:
        source = "cache"
    row_id = point.get("row_id")
    if row_id is not None:
        return (source, row_id)
    return (
        source,
        str(point.get("supplier") or "").strip().lower(),
        str(point.get("invoice") or ""),
        str(point.get("date") or "")[:10],
        str(point.get("description") or "").strip().lower(),
        finite_float(point.get("price")),
        finite_float(point.get("spend_eur")),
        finite_float(point.get("quantity")),
        str(point.get("supplier_code") or ""),
        str(point.get("unit") or "").lower(),
    )


def _merged_excluded_total(sources: list[dict[str, Any]], excluded_by_key: dict) -> int:
    """Totale esclusi reale oltre il cap, senza sottostimare con max().

    Punti cappati deduplicati per chiave; la parte oltre cap di ciascuna
    sorgente si somma. Se due sorgenti hanno stessi punti cappati e stesso
    totale sono lo stesso insieme (locale vs righe) e vale il totale comune.
    """
    totals = [int(source.get("excluded_points_total") or 0) for source in sources]
    capped_sets = [
        {_point_key(point) for point in source.get("excluded_identity_points") or []}
        for source in sources
    ]
    if len(sources) == 2 and totals[0] == totals[1] and capped_sets[0] == capped_sets[1]:
        return max(totals[0], len(excluded_by_key))
    beyond = sum(
        max(0, total - len(source.get("excluded_identity_points") or []))
        for source, total in zip(sources, totals)
    )
    return len(excluded_by_key) + beyond


def _merge_ask_reports(report: dict[str, Any], row_report: dict[str, Any], *, identity_mode: str) -> dict[str, Any] | None:
    """Unisce cache/centrale allo storico locale senza perdere fornitori.

    In ``on`` solo stesso UUID affidabile e stessa unità; in off/shadow
    stessa unità legacy. Media/initial/latest/best, identity ed esclusi
    sono ricalcolati dai punti deduplicati.
    """
    if not report.get("summary") or not row_report.get("summary"):
        return None
    unit = (report.get("summary") or {}).get("unit")
    if unit != (row_report.get("summary") or {}).get("unit"):
        return None
    if identity_mode == "on":
        report_uuid = (report.get("identity") or {}).get("product_uuid")
        row_uuid = (row_report.get("identity") or {}).get("product_uuid")
        if not report_uuid or report_uuid != row_uuid:
            return None

    blocks: dict[tuple[str, str], dict[str, Any]] = {}
    for source_report in (report, row_report):
        for block in source_report.get("suppliers") or []:
            key = (str(block.get("supplier") or "—").strip().lower(), str(block.get("unit") or "pz").lower())
            current = blocks.get(key)
            points_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
            semantic_keys: Counter = Counter()
            point_key_counts: Counter = Counter()

            def semantic_key(point: dict[str, Any]) -> tuple[Any, ...] | None:
                if not (point.get("invoice") and point.get("date") and point.get("description")):
                    return None
                return (
                    str(block.get("supplier") or point.get("supplier") or "").strip().lower(),
                    str(point.get("invoice") or ""),
                    str(point.get("date") or ""),
                    str(point.get("description") or "").strip().lower(),
                    finite_float(point.get("price")),
                    finite_float(point.get("spend_eur")),
                    finite_float(point.get("quantity")),
                    str(point.get("supplier_code") or ""),
                    str(block.get("unit") or point.get("unit") or "").lower(),
                )

            # Occorrenze: linee identiche distinte restano distinte; la
            # stessa riga locale/cache si deduplica fino al conteggio noto.
            existing_points = list((current or {}).get("points") or [])
            for existing in existing_points:
                points_by_key.setdefault(_point_key(existing), []).append(existing)  # type: ignore[arg-type]
                semantic = semantic_key(existing)
                if semantic:
                    semantic_keys[semantic] += 1
            merged_points = list(existing_points)
            for point in block.get("points") or []:
                merged_point = {**point, "supplier": block.get("supplier"), "unit": block.get("unit")}
                semantic = semantic_key(merged_point)
                if semantic and semantic_keys[semantic] > 0:
                    semantic_keys[semantic] -= 1
                    continue
                merged_points.append(merged_point)
                if semantic:
                    semantic_keys[semantic] += 1
            points = sorted(
                merged_points,
                key=lambda point: (str(point.get("date") or ""), str(point.get("row_id") or "")),
            )
            if points:
                prices = [finite_float(point["price"]) or 0 for point in points]
                best = min(points, key=lambda point: finite_float(point["price"]) or 0)
                merged_block = {
                    **(current or {}),
                    **block,
                    "supplier": (current or block).get("supplier"),
                    "unit": block.get("unit"),
                    "initial_price": prices[0],
                    "initial_date": points[0].get("date"),
                    "average_price": round(sum(prices) / len(prices), 4),
                    "best_price": best["price"],
                    "best_date": best.get("date"),
                    "latest_price": prices[-1],
                    "latest_date": points[-1].get("date"),
                    "observations": len(points),
                    "total_spend_eur": round(sum(finite_float(point.get("spend_eur")) or 0 for point in points), 2),
                    "absolute_spend_eur": round(sum(abs(finite_float(point.get("spend_eur")) or 0) for point in points), 2),
                    "points": points,
                }
            elif current:
                # Fallback statistiche se un blocco non porta punti.
                total_obs = int(current.get("observations") or 0) + int(block.get("observations") or 0)
                weighted = (
                    float(current.get("average_price") or 0) * int(current.get("observations") or 0)
                    + float(block.get("average_price") or 0) * int(block.get("observations") or 0)
                ) / total_obs if total_obs else 0
                initial = min(
                    [current, block], key=lambda item: str(item.get("initial_date") or "9999")
                )
                latest = max(
                    [current, block], key=lambda item: str(item.get("latest_date") or "")
                )
                best = min([current, block], key=lambda item: float(item.get("best_price") or 0))
                merged_block = {
                    **current,
                    "initial_price": initial.get("initial_price"),
                    "initial_date": initial.get("initial_date"),
                    "average_price": round(weighted, 4),
                    "best_price": best.get("best_price"),
                    "best_date": best.get("best_date"),
                    "latest_price": latest.get("latest_price"),
                    "latest_date": latest.get("latest_date"),
                    "observations": total_obs,
                    "total_spend_eur": round(float(current.get("total_spend_eur") or 0) + float(block.get("total_spend_eur") or 0), 2),
                    "absolute_spend_eur": round(float(current.get("absolute_spend_eur") or 0) + float(block.get("absolute_spend_eur") or 0), 2),
                    "points": [],
                }
            else:
                merged_block = dict(block)
            blocks[key] = merged_block

    supplier_blocks = sorted(
        blocks.values(),
        key=lambda block: (block.get("unit") != unit, float(block.get("average_price") or 0), str(block.get("supplier") or "").lower()),
    )
    for block in supplier_blocks:
        block["comparable"] = block.get("unit") == unit
    comparable = [block for block in supplier_blocks if block.get("unit") == unit]
    comparable_points = [point for block in comparable for point in block.get("points") or []]
    if comparable_points:
        dated = sorted(comparable_points, key=lambda point: (str(point.get("date") or ""), str(point.get("row_id") or "")))
        best_point = min(comparable_points, key=lambda point: float(point["price"]))
        average = round(sum(float(point["price"]) for point in comparable_points) / len(comparable_points), 4)
        initial_price, initial_date = dated[0]["price"], dated[0].get("date")
        latest_price, latest_date = dated[-1]["price"], dated[-1].get("date")
        best_price, best_date = best_point["price"], best_point.get("date")
    else:
        total_obs = sum(int(block.get("observations") or 0) for block in comparable)
        average = round(
            sum(float(block.get("average_price") or 0) * int(block.get("observations") or 0) for block in comparable) / total_obs,
            4,
        ) if total_obs else 0
        initial_block = min(comparable, key=lambda block: str(block.get("initial_date") or "9999"))
        latest_block = max(comparable, key=lambda block: str(block.get("latest_date") or ""))
        best_block = min(comparable, key=lambda block: float(block.get("best_price") or 0))
        initial_price, initial_date = initial_block.get("initial_price"), initial_block.get("initial_date")
        latest_price, latest_date = latest_block.get("latest_price"), latest_block.get("latest_date")
        best_price, best_date = best_block.get("best_price"), best_block.get("best_date")
    best_supplier = min(comparable, key=lambda block: float(block.get("average_price") or 0))
    summary = {
        **(report.get("summary") or {}),
        "unit": unit,
        "initial_price": initial_price,
        "initial_date": initial_date,
        "average_price": average,
        "best_price": best_price,
        "best_date": best_date,
        "latest_price": latest_price,
        "latest_date": latest_date,
        "best_supplier": best_supplier.get("supplier"),
        "best_supplier_average": best_supplier.get("average_price"),
        "best_supplier_observations": best_supplier.get("observations"),
    }

    # Identity/esclusi: unione deduplicata di punti inclusi ed esclusi.
    entries_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    excluded_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    if identity_mode != "off":
        for source_report in (report, row_report):
            for block in source_report.get("suppliers") or []:
                for point in block.get("points") or []:
                    identity = point.get("identity") if isinstance(point.get("identity"), dict) else None
                    if not identity:
                        continue
                    included = bool(
                        block.get("unit") == unit
                        and identity.get("would_include_in_on")
                    )
                    entry_identity = dict(identity)
                    entry_identity["would_include_in_on"] = included
                    if not included and not entry_identity.get("exclusion_reason"):
                        entry_identity["exclusion_reason"] = "unit_incompatible"
                    entries_by_key[_point_key(point)] = {
                        "spend_eur": point.get("spend_eur") or 0,
                        "identity": entry_identity,
                    }
            for point in source_report.get("excluded_identity_points") or []:
                key = _point_key(point)
                excluded_by_key.setdefault(key, point)
                identity = point.get("identity") if isinstance(point.get("identity"), dict) else {}
                # In shadow un escluso preview può essere anche punto legacy:
                # la sua identity esclusa vince per il conteggio preview.
                if identity_mode == "shadow" or key not in entries_by_key:
                    entry_identity = dict(identity)
                    entry_identity["would_include_in_on"] = False
                    entries_by_key[key] = {
                        "spend_eur": point.get("spend_eur") or 0,
                        "identity": entry_identity,
                    }
        if identity_mode == "on":
            for key in list(excluded_by_key):
                entry = entries_by_key.get(key)
                if entry and entry["identity"].get("would_include_in_on"):
                    excluded_by_key.pop(key, None)
    excluded = list(excluded_by_key.values())
    capped, meta = cap_excluded_points(excluded)
    # I totali esclusi dei report sorgente possono superare i punti cappati.
    source_excluded_total = _merged_excluded_total([report, row_report], excluded_by_key)
    if source_excluded_total > meta["excluded_points_total"]:
        meta["excluded_points_total"] = source_excluded_total
        meta["excluded_points_truncated"] = source_excluded_total > len(capped)
    identity = report.get("identity")
    if identity_mode != "off" and entries_by_key:
        identity = {
            **(report.get("identity") or {}),
            **reliability_summary(entries_by_key.values(), mode=identity_mode),
            "product_uuid": (report.get("identity") or {}).get("product_uuid") or (row_report.get("identity") or {}).get("product_uuid"),
            "canonical_name": (report.get("identity") or {}).get("canonical_name") or summary.get("product"),
            "comparison_unit": unit,
            "source": "local+cache/central",
            "excluded_points_total": meta["excluded_points_total"],
            "excluded_points_truncated": meta["excluded_points_truncated"],
        }
    return {
        **report,
        "summary": summary,
        "suppliers": supplier_blocks,
        "dates": sorted({point.get("date") for point in comparable_points if point.get("date")}),
        "units": sorted({block.get("unit") for block in supplier_blocks if block.get("unit")}),
        "identity": identity,
        "excluded_identity_points": capped,
        **meta,
    }



def _merge_selector_reports(report: dict[str, Any], row_report: dict[str, Any]) -> dict[str, Any]:
    """Unisce due selettori multi-UUID senza perdere candidati/esclusi."""
    matches_by_uuid: dict[tuple[str, str], dict[str, Any]] = {}
    for source in (report, row_report):
        for match in source.get("identity_matches") or source.get("matches") or []:
            uuid_value = match.get("product_uuid")
            if not uuid_value:
                continue
            unit_value = str(match.get("unit") or match.get("price_unit") or (match.get("units") or ["pz"])[0]).lower()
            current = matches_by_uuid.get((uuid_value, unit_value))
            if current is None:
                matches_by_uuid[(uuid_value, unit_value)] = {
                    **match,
                    "unit": unit_value,
                    "price_unit": unit_value,
                    "exclusion_reason": "identity_multiple_candidates",
                    "label": "identity_multiple_candidates",
                }
                continue
            purchases = int(current.get("purchases") or 0) + int(match.get("purchases") or 0)
            avg = None
            if purchases and current.get("avg_price") is not None and match.get("avg_price") is not None:
                avg = round(
                    (
                        (finite_float(current["avg_price"]) or 0) * int(current.get("purchases") or 0)
                        + (finite_float(match["avg_price"]) or 0) * int(match.get("purchases") or 0)
                    ) / purchases,
                    4,
                )
            current.update({
                "purchases": purchases,
                "observations": purchases,
                "avg_price": avg,
                "total_spend_eur": round((finite_float(current.get("total_spend_eur")) or 0) + (finite_float(match.get("total_spend_eur")) or 0), 2),
                "absolute_spend_eur": round((finite_float(current.get("absolute_spend_eur")) or 0) + (finite_float(match.get("absolute_spend_eur")) or 0), 2),
                "unit": unit_value, "price_unit": unit_value, "units": [unit_value],
            })
    excluded_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    for source in (report, row_report):
        for point in source.get("excluded_identity_points") or []:
            excluded_by_key.setdefault(_point_key(point), point)
    excluded = list(excluded_by_key.values())
    capped, meta = cap_excluded_points(excluded)
    source_total = _merged_excluded_total([report, row_report], excluded_by_key)
    if source_total > meta["excluded_points_total"]:
        meta["excluded_points_total"] = source_total
        meta["excluded_points_truncated"] = source_total > len(capped)
    entries = [
        {
            "spend_eur": point.get("spend_eur") or 0,
            "identity": {
                **(point.get("identity") or {}),
                "would_include_in_on": False,
            },
        }
        for point in excluded
    ]
    identity = {
        **(report.get("identity") or {}),
        **reliability_summary(entries, mode="on"),
        "source": "identity_selector",
        "product_uuid": None,
        "exclusion_reason": "identity_multiple_candidates",
        "label": "identity_multiple_candidates",
        "excluded_points_total": meta["excluded_points_total"],
        "excluded_points_truncated": meta["excluded_points_truncated"],
    }
    matches = list(matches_by_uuid.values())
    return {
        **report,
        "summary": None,
        "suppliers": [],
        "dates": [],
        "units": [],
        "identity": identity,
        "identity_matches": matches,
        "matches": matches,
        "excluded_identity_points": capped,
        **meta,
    }


async def _product_context(question: str, role_name: str) -> dict[str, Any]:
    db = SessionLocal()
    try:
        max_invoice = _max_invoice_context(db) if _asks_for_max_invoice(question) else None
        # Domande "fattura più alta": basta la query dedicata, niente ricerca/report pesanti.
        if max_invoice and _asks_for_max_invoice(question):
            return {"max_invoice": max_invoice, "invoice_rows": [], "invoice_summary": invoice_search_summary([])}

        product_needle = extract_product_query(question)
        search_query = product_needle or question

        # 1) Archivio locale (FTS/ILIKE) su tutto l'indice.
        all_rows = invoice_search(db, search_query, role_name=role_name, limit=None)
        # Dedupe a occorrenze: N linee identiche locali assorbono N copie
        # cache/centrale, la (N+1)-esima resta come linea distinta.
        seen_keys: Counter = Counter(_row_key(r) for r in all_rows)

        # 2) Sempre unisci la cache PC, con tetto dichiarato.
        cached_page = cached_row_search(db, search_query, limit=ASK_CACHE_LIMIT)
        cached_items = cached_page.get("items") if isinstance(cached_page, dict) else cached_page
        cache_total = cached_page.get("total") if isinstance(cached_page, dict) else None
        cache_truncated = bool(isinstance(cache_total, int) and cache_total > len(cached_items or []))
        for item in cached_items or []:
            mapped = _map_cache_item(item, source="sqlite-cache")
            key = _row_key(mapped)
            if seen_keys[key] > 0:
                seen_keys[key] -= 1
                continue
            all_rows.append(mapped)

        # 3) Se ancora vuoto dopo il filtro prodotto: stessa fonte delle Liste → Supabase.
        sources = {"local", "sqlite-cache"}
        central_error = None
        filtered = _filter_product_rows(all_rows, product_needle)
        # Anche con qualche riga locale: se la cache PC non è verificata completa, integra dalla centrale
        # (altrimenti un prodotto presente solo su Supabase risulta con 1 fornitore o nessuno).
        if central_configured() and (not filtered or _cache_complete(db) is not True):
            try:
                central = await asyncio.wait_for(central_invoice_search(search_query, limit=500), timeout=25)
            except Exception as exc:  # noqa: BLE001
                central = {"items": [], "message": str(exc) or exc.__class__.__name__}
            if central.get("message") and not central.get("items"):
                central_error = str(central["message"])
            central_seen: Counter = Counter(_row_key(r) for r in all_rows)
            for item in central.get("items") or []:
                mapped = _map_cache_item(item, source="supabase")
                key = _row_key(mapped)
                if central_seen[key] > 0:
                    central_seen[key] -= 1
                    continue
                all_rows.append(mapped)
                sources.add("supabase")
            filtered = _filter_product_rows(all_rows, product_needle)
        all_rows = filtered
        identity_mode = get_product_identity_mode(db)
        # Preview shadow: righe trovabili solo tramite alias/codice entrano
        # solo nella preview would_include, mai in righe/summary legacy.
        preview_rows: list[dict[str, Any]] = []
        preview_meta: dict[str, Any] = {}
        if identity_mode == "shadow":
            try:
                preview_rows, preview_meta = identity_preview_rows(db, search_query, role_name=role_name)
            except Exception:
                preview_rows, preview_meta = [], {}
            known_row_ids = {row.get("row_id") for row in all_rows if row.get("source") == "local"}
            preview_rows = [row for row in preview_rows if row.get("row_id") not in known_row_ids]
        # Reliable economico solo in on. In shadow confirmed/cache-on sono
        # would-be dichiarati, ma restano unverified per i numeri economici.
        reliable_rows = [
            row for row in all_rows
            if _row_identity_reliable(row, identity_mode=identity_mode)
        ]
        reliable_ids = {id(row) for row in reliable_rows}
        unverified_rows = [row for row in all_rows if id(row) not in reliable_ids]
        would_be_rows = [
            row for row in [*all_rows, *preview_rows]
            if _row_declared_identity(row, identity_mode=identity_mode).get("would_be_reliable")
        ]
        would_include_rows = [
            row for row in [*all_rows, *preview_rows]
            if _row_declared_identity(row, identity_mode=identity_mode).get("would_include_in_on")
        ]
        rows = _diversify_by_supplier(all_rows, supplier_key="supplier", limit=ASK_ROW_LIMIT)
        suppliers = supplier_breakdown(
            reliable_rows if identity_mode == "on" else all_rows, supplier_key="supplier"
        )
        suppliers_unverified = supplier_breakdown(unverified_rows, supplier_key="supplier")

        report = None
        # Per OGNI prodotto trovato: confronta i fornitori su tutto il match set
        # (locale + cache + centrale), non solo per «chi vende meglio» / bomboloni.
        wants_compare = bool(product_needle) and (
            bool(all_rows)
            or _needs_price_history(question)
            or _asks_best_supplier(question)
        )
        if wants_compare:
            try:
                report = historical_product_report(db, search_query, limit=ASK_HISTORY_LIMIT)
            except Exception:
                report = None
            row_report = _report_from_rows([*all_rows, *preview_rows], product_needle, identity_mode=identity_mode) if (all_rows or preview_rows) else None
            if (
                identity_mode == "on"
                and report and not report.get("summary")
                and len(report.get("identity_matches") or []) > 1
                and row_report and len(row_report.get("identity_matches") or []) > 1
            ):
                report = _merge_selector_reports(report, row_report)
            elif not (report and report.get("summary")):
                # Un report locale vuoto per esclusioni/selettore non viene
                # sostituito da un altro prodotto cache/centrale.
                report_identity = (report or {}).get("identity") or {}
                if identity_mode == "on" and report and (
                    report.get("identity_matches") or report.get("excluded_identity_points")
                ):
                    pass
                elif identity_mode == "on" and report_identity.get("product_uuid") and (
                    not row_report
                    or (row_report.get("identity") or {}).get("product_uuid") != report_identity.get("product_uuid")
                ):
                    pass
                else:
                    report = row_report or report
            elif row_report and identity_mode == "on" and len(row_report.get("identity_matches") or []) > 1:
                # Cache/centrale rivela un secondo UUID: selettore, non media.
                report = row_report
            elif row_report and row_report.get("summary"):
                merged = _merge_ask_reports(report, row_report, identity_mode=identity_mode)
                if merged is not None:
                    report = merged
        return {
            "invoice_rows": rows,
            "invoice_summary": invoice_search_summary(reliable_rows if identity_mode == "on" else all_rows),
            "invoice_summary_unverified": invoice_search_summary(unverified_rows),
            "identity_totals": {
                "mode": identity_mode,
                "reliable_rows": len(reliable_rows),
                "unverified_rows": len(unverified_rows),
                "reliable_spend_eur": round(sum(_row_spend(row) for row in reliable_rows), 2),
                "unverified_spend_eur": round(sum(_row_spend(row) for row in unverified_rows), 2),
                "would_be_reliable_rows": len(would_be_rows),
                "would_be_reliable_spend_eur": round(sum(_row_spend(row) for row in would_be_rows), 2),
                "would_include_rows": len(would_include_rows),
                "would_include_spend_eur": round(sum(_row_spend(row) for row in would_include_rows), 2),
                "preview_only_rows": len(preview_rows),
                "preview_meta": preview_meta,
            },
            "cache_total": cache_total,
            "cache_limit": ASK_CACHE_LIMIT,
            "cache_truncated": cache_truncated,
            "match_total": len(reliable_rows) if identity_mode == "on" else len(all_rows),
            "match_total_all": len(all_rows),
            "suppliers": suppliers,
            "suppliers_unverified": suppliers_unverified,
            "supplier_count": len(suppliers),
            "historical_product": report,
            "product_query": product_needle or None,
            "data_sources": sorted(sources),
            "central_error": central_error,
            **({"max_invoice": max_invoice} if max_invoice else {}),
        }
    finally:
        db.close()


def _verify(context: dict[str, Any]) -> dict[str, Any]:
    warnings: list[str] = []
    hist = context.get("historical_product") or {}
    units = {str(x.get("unit")) for x in hist.get("timeline", []) if x.get("unit")}
    if not units:
        units = {str(x.get("unit")) for x in (hist.get("suppliers") or []) if x.get("unit")}
    if len(units) > 1:
        warnings.append("Sono presenti unità diverse: confrontare solo prezzi normalizzati compatibili.")
    rows = context.get("invoice_rows") or []
    if rows:
        terms = {str(r.get("description", "")).lower() for r in rows}
        if any("bombola" in t for t in terms) and any("bombolone" in t for t in terms):
            warnings.append("Rilevata possibile collisione bombola/bombolone: risultati da tenere separati.")
    if context.get("central_error"):
        warnings.append(f"Archivio centrale non interrogabile ({context['central_error']}): risultati solo dalla cache del PC.")
    return {"ok": not warnings, "warnings": warnings}


ANSWER_SCHEMA = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "facts": {"type": "array", "items": {"type": "string"}, "maxItems": 5},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
    },
    "required": ["answer", "facts", "confidence"],
}


def _deterministic_answer(
    question: str,
    context: dict[str, Any],
    verification: dict[str, Any],
) -> dict[str, Any] | None:
    """Risposte fattuali immediate senza Ollama (PC ufficio / latenza bassa)."""
    max_invoice = context.get("max_invoice")
    if max_invoice and _asks_for_max_invoice(question):
        return {
            "answer": (
                f"La fattura con il totale più alto è la n. {max_invoice['invoice_number']} "
                f"di {max_invoice['supplier_name']}, del {max_invoice['invoice_date']}, "
                f"per € {max_invoice['total']:.2f}."
            ),
            "facts": [
                f"Fattura {max_invoice['invoice_number']}",
                f"Fornitore {max_invoice['supplier_name']}",
                f"Totale € {max_invoice['total']:.2f}",
            ],
            "confidence": "high",
        }

    summary = context.get("invoice_summary") or {}
    rows = context.get("invoice_rows") or []
    reviews = context.get("reviews") or []
    hist = context.get("historical_product") or {}
    hist_summary = hist.get("summary") if isinstance(hist, dict) else None
    product_label = context.get("product_query") or (hist_summary or {}).get("product") or "il prodotto richiesto"

    if not rows and not reviews and not hist_summary and not max_invoice:
        return {
            "answer": (
                f"Non ho trovato righe pertinenti per «{product_label}» nell'archivio locale "
                "(ricerca su tutto l'indice fatture). Verifica import/cache o prova un altro nome prodotto."
            ),
            "facts": [],
            "confidence": "high" if verification.get("ok", True) else "medium",
        }

    # Confronto fornitori per QUALSIASI prodotto (non solo bomboloni / «chi vende meglio»).
    if hist_summary and (
        _asks_best_supplier(question)
        or _needs_price_history(question)
        or (product_label and rows and (hist.get("suppliers") or context.get("suppliers")))
    ):
        unit = hist_summary.get("unit") or "pz"
        supplier_blocks = [
            b for b in (hist.get("suppliers") or [])
            if (b.get("unit") or unit) == unit
        ]
        if not supplier_blocks:
            # Fallback: costruisci elenco dai conteggi riga.
            supplier_blocks = [
                {
                    "supplier": s.get("supplier"),
                    "average_price": None,
                    "observations": s.get("rows"),
                    "unit": unit,
                }
                for s in (context.get("suppliers") or [])
                if s.get("supplier")
            ]
        others = []
        for b in supplier_blocks:
            if not b.get("supplier") or b.get("supplier") == hist_summary.get("best_supplier"):
                continue
            if b.get("average_price") is not None:
                others.append(
                    f"{b.get('supplier')} (media € {float(b.get('average_price') or 0):.4f}/{unit}, "
                    f"{b.get('observations') or 0} oss.)"
                )
            else:
                others.append(f"{b.get('supplier')} ({b.get('observations') or 0} righe)")
        others = others[:8]
        others_text = (" Altri fornitori nello stesso archivio: " + "; ".join(others) + ".") if others else ""
        match_total = context.get("match_total") or summary.get("rows") or len(rows)
        return {
            "answer": (
                f"Per {hist_summary.get('product') or product_label} ho confrontato "
                f"{match_total} {'riga prodotto' if match_total == 1 else 'righe prodotto'} tra "
                f"{(len(supplier_blocks) or context.get('supplier_count') or 1)} {'fornitore' if (len(supplier_blocks) or context.get('supplier_count') or 1) == 1 else 'fornitori'}. "
                f"Il più conveniente è {hist_summary['best_supplier']} "
                f"(media € {float(hist_summary['best_supplier_average']):.4f}/{unit} "
                f"su {hist_summary['best_supplier_observations']} osservazioni; "
                f"miglior prezzo puntuale € {float(hist_summary['best_price']):.4f}/{unit} "
                f"il {hist_summary.get('best_date') or 'n/d'})."
                f"{others_text}"
            ),
            "facts": [
                f"Fornitore migliore {hist_summary['best_supplier']}",
                f"Media € {float(hist_summary['best_supplier_average']):.4f}/{unit}",
                f"Miglior prezzo € {float(hist_summary['best_price']):.4f}/{unit}",
                f"{hist_summary['best_supplier_observations']} osservazioni",
                f"{match_total} righe prodotto",
                *([f"{len(supplier_blocks)} fornitori confrontati"] if len(supplier_blocks) > 1 else []),
            ],
            "confidence": "high" if verification.get("ok", True) else "medium",
        }

    # Solo spese/conteggi espliciti: niente LLM se il summary basta.
    if (
        _is_simple_spend_question(question)
        and rows
        and summary.get("rows")
        and not hist_summary
        and not reviews
    ):
        return {
            "answer": (
                f"Ho trovato {summary['rows']} righe pertinenti in {summary['invoices']} fatture, "
                f"per € {summary['row_total']:.2f} sulle sole righe trovate."
            ),
            "facts": [
                f"{summary['rows']} righe",
                f"{summary['invoices']} fatture",
                f"Totale righe € {summary['row_total']:.2f}",
            ],
            "confidence": "high" if verification.get("ok", True) else "medium",
        }
    return None


async def _qwen_structured(
    question: str,
    context: dict[str, Any],
    runtime: AiRuntime,
    *,
    area: str = "all",
) -> dict[str, Any]:
    compact = _compact_for_llm(context)
    if area == "invoices":
        scope = (
            "Ambito: solo fatture, prodotti, fornitori e prezzi. "
            "Ignora recensioni. Cita numeri, fornitori e date dal contesto. "
        )
    elif area == "reviews":
        scope = "Ambito: solo recensioni, camere, servizi e ranking. "
    else:
        scope = "Puoi usare sia fatture/prodotti sia recensioni/ranking se presenti. "
    prompt = (
        "Sei l'agente risposta di Eye Supremo. Usa solo il contesto fornito. "
        "Non inventare dati assenti dal contesto. Italiano, massimo 5 frasi. "
        f"{scope}"
        "Confronta tutte le righe prodotto trovate tra i fornitori; non limitarti a un solo vendor. "
        "Se ci sono più fornitori o varianti (mini, formati, marche), elencarli. "
        "Prezzi solo su unità confrontabili. "
        "Se i dati non bastano, dillo esplicitamente e abbassa confidence a low.\n"
        f"DOMANDA: {question}\nCONTESTO: {json.dumps(compact, ensure_ascii=False, default=str)}"
    )
    # Ask Fatture: mirror veloce (llama) poi scala a Qwen 8B se la risposta è vuota o low.
    return await generate_with_layers(
        prompt=prompt,
        runtime=runtime,
        response_format=ANSWER_SCHEMA,
        temperature=0.0,
        num_predict=ASK_NUM_PREDICT,
        num_ctx=ASK_NUM_CTX,
        request_timeout=45.0,
        escalate_on_low_confidence=True,
    )


def _public_context(context: dict[str, Any]) -> dict[str, Any]:
    """Payload UI leggero: niente timeline storiche enormi."""
    identity_mode = (context.get("identity_totals") or {}).get("mode")
    public = {
        "invoice_summary": context.get("invoice_summary"),
        "invoice_summary_unverified": context.get("invoice_summary_unverified"),
        "identity_totals": context.get("identity_totals"),
        "cache_truncated": context.get("cache_truncated", False),
        "invoice_rows": _slim_invoice_rows(
            context.get("invoice_rows") or [], identity_mode=identity_mode
        ),
        "verification": context.get("verification"),
    }
    if context.get("suppliers"):
        public["suppliers"] = (context.get("suppliers") or [])[:12]
        public["supplier_count"] = context.get("supplier_count") or len(context.get("suppliers") or [])
    if context.get("match_total") is not None:
        public["match_total"] = context["match_total"]
    if context.get("max_invoice"):
        public["max_invoice"] = context["max_invoice"]
    if context.get("reviews"):
        public["reviews"] = context["reviews"][:ASK_REVIEW_LIMIT]
    if context.get("rankings"):
        public["rankings"] = context["rankings"]
    hist = _slim_historical(context.get("historical_product"))
    if hist:
        public["historical_product"] = hist
    return public


async def run_orchestrated_query(
    db: Session,
    question: str,
    role_name: str = "developer",
    hotel_id: int | None = None,
    *,
    area: str = "all",
) -> dict[str, Any]:
    # Runtime IA letto subito: i worker paralleli aprono sessioni SQLite separate.
    runtime = resolve_ai_runtime(db)
    del db
    plan = classify_intent(question, area=area)
    context: dict[str, Any] = {"ask_area": area}
    workers: list[Awaitable[tuple[str, dict[str, Any]]]] = []

    async def product_worker():
        return "product", await _product_context(question, role_name)

    async def review_worker():
        return "review", await asyncio.to_thread(_review_context, question, hotel_id)

    if any(a in plan for a in ("products", "prices", "invoices", "classifier")):
        workers.append(product_worker())
    if "reviews" in plan:
        workers.append(review_worker())

    if workers:
        for _, payload in await asyncio.gather(*workers):
            context.update(payload)

    verification = _verify(context)
    context["verification"] = verification

    deterministic = _deterministic_answer(question, context, verification)
    if deterministic:
        return {
            "mode": "orchestrated-deterministic",
            "plan": plan,
            "agents": [{"name": name, "purpose": AGENTS[name].purpose} for name in plan],
            "answer": deterministic["answer"],
            "facts": deterministic.get("facts", []),
            "confidence": deterministic.get("confidence", "high"),
            "verification": verification,
            "context": _public_context(context),
            "ai_layer": "deterministic",
            "ai_model": None,
            "ai_policy": runtime.policy,
        }

    try:
        structured = await _qwen_structured(question, context, runtime, area=area)
        answer = str(structured.get("answer", "")).strip()
        if not answer:
            raise ValueError("Risposta vuota")
        return {
            "mode": "orchestrated-ollama",
            "plan": plan,
            "agents": [{"name": name, "purpose": AGENTS[name].purpose} for name in plan],
            "answer": answer,
            "facts": structured.get("facts", []),
            "confidence": structured.get("confidence", "medium"),
            "verification": verification,
            "context": _public_context(context),
            "ai_layer": structured.get("_layer"),
            "ai_model": structured.get("_model"),
            "ai_policy": runtime.policy,
        }
    except Exception as exc:
        summary = context.get("invoice_summary") or {"rows": 0, "invoices": 0, "row_total": 0}
        detail = str(exc).lower()
        ollama_hint = any(
            token in detail
            for token in ("modello", "ollama", "connect", "timeout", "11434", "nessun modello")
        )
        if summary.get("rows"):
            answer = (
                f"Ho trovato {summary['rows']} righe pertinenti in {summary['invoices']} fatture, "
                f"per € {summary['row_total']:.2f}."
            )
            if ollama_hint:
                answer += (
                    " L'IA locale (Ollama/Qwen) non ha risposto: verifica che Ollama sia avviato "
                    "e che i modelli siano installati con scarica-modelli-ia.bat "
                    "(llama3.2:3b + qwen3:8b)."
                )
        elif context.get("reviews"):
            answer = f"Ho trovato {len(context['reviews'])} recensioni pertinenti nell'archivio locale."
        elif ollama_hint:
            answer = (
                "Ollama non è disponibile o mancano i modelli IA. "
                "Avvia Ollama e lancia scarica-modelli-ia.bat "
                "(llama3.2:3b veloce, qwen3:8b qualità). "
                "Senza modelli restano solo le risposte deterministiche su SQLite."
            )
        else:
            answer = "Non ho trovato dati pertinenti nell'archivio locale."
        return {
            "mode": "orchestrated-deterministic",
            "plan": plan,
            "agents": [{"name": name, "purpose": AGENTS[name].purpose} for name in plan],
            "answer": answer,
            "facts": [],
            "confidence": "medium" if ollama_hint else ("high" if verification["ok"] else "medium"),
            "verification": verification,
            "context": _public_context(context),
            "ai_layer": "deterministic",
            "ai_model": None,
            "ai_policy": runtime.policy,
            "ai_error": str(exc)[:240] if ollama_hint else None,
        }
