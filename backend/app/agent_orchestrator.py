from __future__ import annotations

import asyncio
import json
import re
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
from .product_identity_integration import reliability_summary, validate_central_identity_contract
from .report_service import _cache_complete, historical_product_report
from .review_cache import cached_review_search
from .product_taxonomy import (
    diversify_by_supplier,
    extract_product_query,
    row_matches_product_query,
    supplier_breakdown,
)
from .search_index import invoice_search

# Limiti snelli per Ask: meno token verso l'LLM. La ricerca SQL/FTS invece
# interroga tutto l'indice (anche 20k+ righe), non solo le ultime fatture.
ASK_ROW_LIMIT = 24  # solo contesto passato all'LLM; la ricerca sotto è senza tetto
ASK_REVIEW_LIMIT = 8
ASK_HISTORY_LIMIT = None  # storico prezzi su tutte le osservazioni
ASK_NUM_PREDICT = 260
ASK_NUM_CTX = 3072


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


def _slim_identity(row: dict[str, Any]) -> dict[str, Any] | None:
    identity = row.get("identity") if isinstance(row.get("identity"), dict) else None
    contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else None
    if contract:
        validated = validate_central_identity_contract(contract)
        return {
            "state": validated["state"], "reliable": validated["reliable"],
            "product_uuid": validated["product_uuid"],
            "candidate_product_uuid": validated["candidate_product_uuid"],
            "exclusion_reason": validated["exclusion_reason"],
        }
    if not identity:
        return None
    return {
        "mode": identity.get("mode"), "state": identity.get("state"),
        "reliable": identity.get("reliable"),
        "would_be_reliable": identity.get("would_be_reliable"),
        "product_uuid": identity.get("product_uuid"),
        "canonical_name": identity.get("canonical_name"),
        "exclusion_reason": identity.get("exclusion_reason"),
    }


def _slim_invoice_rows(rows: list[dict[str, Any]], limit: int = ASK_ROW_LIMIT) -> list[dict[str, Any]]:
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
            "identity": _slim_identity(row),
        })
    return slim


def _slim_historical(report: dict[str, Any] | None) -> dict[str, Any] | None:
    if not report:
        return None
    if not report.get("summary"):
        return {
            "summary": None,
            "identity": report.get("identity"),
            "identity_matches": [
                {
                    "canonical_name": item.get("canonical_name"),
                    "product_uuid": item.get("product_uuid"),
                    "purchases": item.get("purchases"),
                }
                for item in (report.get("identity_matches") or report.get("matches") or [])[:12]
            ],
            "excluded_identity_points": (report.get("excluded_identity_points") or [])[:12],
            "comparison_note": report.get("comparison_note"),
        }
    suppliers = []
    # Fino a 12 fornitori: Ask non deve collassare su un solo vendor dominante.
    for block in (report.get("suppliers") or [])[:12]:
        suppliers.append({
            "supplier": block.get("supplier"),
            "unit": block.get("unit"),
            "average_price": block.get("average_price"),
            "best_price": block.get("best_price"),
            "latest_price": block.get("latest_price"),
            "latest_date": block.get("latest_date"),
            "observations": block.get("observations"),
        })
    return {
        "summary": report.get("summary"),
        "suppliers": suppliers,
        "supplier_count": len(report.get("suppliers") or []),
        "units": report.get("units") or [],
        "comparison_note": report.get("comparison_note"),
        "identity": report.get("identity"),
        "excluded_identity_points": (report.get("excluded_identity_points") or [])[:12],
    }


def _compact_for_llm(context: dict[str, Any]) -> dict[str, Any]:
    """Contesto ridotto: meno token → generazione molto più veloce."""
    compact: dict[str, Any] = {}
    if context.get("invoice_summary"):
        compact["invoice_summary"] = context["invoice_summary"]
    if context.get("identity_totals"):
        compact["identity_totals"] = context["identity_totals"]
    if context.get("invoice_summary_unverified"):
        compact["invoice_summary_unverified"] = context["invoice_summary_unverified"]
    if context.get("invoice_rows"):
        compact["invoice_rows"] = _slim_invoice_rows(context["invoice_rows"])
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


def _row_key(row: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(row.get("invoice") or ""),
        str(row.get("description") or "")[:80],
        str(row.get("date") or ""),
    )


def _map_cache_item(item: dict[str, Any], *, source: str) -> dict[str, Any]:
    return {
        "row_id": item.get("id"),
        "invoice_id": item.get("source_hash") or item.get("id"),
        "invoice": item.get("invoice_number"),
        "date": item.get("invoice_date"),
        "supplier": item.get("supplier_name"),
        "description": item.get("original_description") or item.get("normalized_description"),
        "quantity": float(item.get("quantity") or 0),
        "unit_price": float(item.get("unit_price") or 0),
        "row_total": float(item.get("line_total") or 0),
        "normalized_price": float(item["normalized_price"]) if item.get("normalized_price") is not None else None,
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


def _row_identity_uuid(row: dict[str, Any]) -> str | None:
    identity = row.get("identity") if isinstance(row.get("identity"), dict) else {}
    if (
        identity.get("mode") == "on"
        and identity.get("reliable") is True
        and identity.get("state") in {"confirmed", "auto_high"}
        and identity.get("product_status", "active") == "active"
        and isinstance(identity.get("product_uuid"), str)
        and identity.get("product_uuid")
    ):
        return identity["product_uuid"]
    contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else {}
    validated = validate_central_identity_contract(contract)
    return validated["product_uuid"] if validated["reliable"] else None


def _row_identity_reliable(row: dict[str, Any]) -> bool:
    return _row_identity_uuid(row) is not None


def _report_from_rows(rows: list[dict[str, Any]], product_needle: str, *, identity_mode: str = "off") -> dict[str, Any] | None:
    """Storico fornitori costruito dalle righe trovate (cache/centrale), non solo da InvoiceRow locali.

    In modalità identità ``on`` questo percorso alternativo non deve aggirare
    il gate del report storico: entrano solo righe locali affidabili o righe
    cache/centrali con contratto identità affidabile.
    """
    original_rows = list(rows)
    original_index = {id(row): index for index, row in enumerate(original_rows)}
    if identity_mode == "on":
        rows = [row for row in rows if _row_identity_reliable(row)]
    priced: list[dict[str, Any]] = []
    for row in rows:
        row = {**row, "_source_index": original_index.get(id(row))}
        price = row.get("normalized_price")
        if price is None:
            price = row.get("unit_price")
        try:
            price_f = float(price or 0)
        except (TypeError, ValueError):
            continue
        if price_f <= 0:
            continue
        priced.append({**row, "_price": price_f})
    if not priced:
        return None
    if identity_mode == "on":
        unit_counts: dict[str, int] = {}
        for row in priced:
            unit = str(row.get("unit") or "pz").lower()
            unit_counts[unit] = unit_counts.get(unit, 0) + 1
        dominant_unit = max(unit_counts, key=lambda unit: unit_counts[unit])
        priced = [row for row in priced if str(row.get("unit") or "pz").lower() == dominant_unit]

    if identity_mode == "on":
        uuids = {_row_identity_uuid(row) for row in priced}
        uuids.discard(None)
        if len(uuids) > 1:
            matches = []
            for uuid_value in sorted(uuids):
                values = [row for row in priced if _row_identity_uuid(row) == uuid_value]
                identity = _slim_identity(values[0]) or {}
                matches.append({
                    "canonical_name": identity.get("canonical_name") or values[0].get("description") or product_needle,
                    "canonical_names": [identity.get("canonical_name") or values[0].get("description") or product_needle],
                    "purchases": len(values),
                    "avg_price": round(sum(row["_price"] for row in values) / len(values), 4),
                    "product_uuid": uuid_value,
                    "identity": identity,
                })
            entries = []
            excluded = []
            for row in original_rows:
                reliable = _row_identity_reliable(row)
                entries.append({
                    "spend_eur": row.get("row_total") or row.get("line_total") or 0,
                    "identity": {
                        "state": (_slim_identity(row) or {}).get("state") or "unknown",
                        "product_uuid": _row_identity_uuid(row),
                        "product_status": "active",
                        "would_include_in_on": False,
                        "exclusion_reason": "identity_multiple_candidates" if reliable else "central_identity_unverified",
                    },
                })
                excluded.append({**row, "identity": _slim_identity(row)})
            return {
                "query": product_needle, "summary": None, "suppliers": [], "units": [],
                "identity": {**reliability_summary(entries, mode="on"), "source": "identity_selector"},
                "identity_matches": matches, "matches": matches,
                "excluded_identity_points": excluded,
                "comparison_note": "Più prodotti affidabili: scegli la variante prima del confronto.",
            }
    by_supplier: dict[str, list[dict[str, Any]]] = {}
    for row in priced:
        key = str(row.get("supplier") or "—")
        by_supplier.setdefault(key, []).append(row)

    supplier_blocks = []
    for name, points in by_supplier.items():
        prices = [p["_price"] for p in points]
        dated = sorted(points, key=lambda p: str(p.get("date") or ""))
        best = min(points, key=lambda p: p["_price"])
        supplier_blocks.append({
            "supplier": name,
            "unit": next((p.get("unit") for p in points if p.get("unit")), "pz") or "pz",
            "average_price": round(sum(prices) / len(prices), 4),
            "best_price": best["_price"],
            "best_date": best.get("date"),
            "latest_price": dated[-1]["_price"],
            "latest_date": dated[-1].get("date"),
            "observations": len(points),
        })
    supplier_blocks.sort(key=lambda b: (b["average_price"], b["supplier"].lower()))
    best_supplier = supplier_blocks[0]
    all_prices = [p["_price"] for p in priced]
    dated_all = sorted(priced, key=lambda p: str(p.get("date") or ""))
    best_point = min(priced, key=lambda p: p["_price"])
    summary = {
        "product": product_needle or "prodotto",
        "unit": best_supplier["unit"],
        "average_price": round(sum(all_prices) / len(all_prices), 4),
        "best_price": best_point["_price"],
        "best_date": best_point.get("date"),
        "latest_price": dated_all[-1]["_price"],
        "latest_date": dated_all[-1].get("date"),
        "best_supplier": best_supplier["supplier"],
        "best_supplier_average": best_supplier["average_price"],
        "best_supplier_observations": best_supplier["observations"],
    }
    identity = None
    excluded = []
    if identity_mode == "on":
        uuid_value = next(iter({_row_identity_uuid(row) for row in priced if _row_identity_uuid(row)}), None)
        entries = []
        priced_indexes = {row.get("_source_index") for row in priced}
        for index, row in enumerate(original_rows):
            reliable = _row_identity_reliable(row) and _row_identity_uuid(row) == uuid_value
            in_priced = index in priced_indexes
            entries.append({
                "spend_eur": row.get("row_total") or row.get("line_total") or 0,
                "identity": {
                    "state": (_slim_identity(row) or {}).get("state") or "unknown",
                    "product_uuid": _row_identity_uuid(row),
                    "product_status": "active",
                    "would_include_in_on": bool(reliable and in_priced),
                    "exclusion_reason": None if reliable and in_priced else (
                        "unit_incompatible" if reliable else "central_identity_unverified"
                    ),
                },
            })
            if not (reliable and in_priced):
                excluded.append({**row, "identity": _slim_identity(row)})
        identity = {
            **reliability_summary(entries, mode="on"),
            "product_uuid": uuid_value, "source": "rows",
        }
    return {
        "query": product_needle,
        "summary": summary,
        "suppliers": supplier_blocks,
        "units": sorted({b["unit"] for b in supplier_blocks}),
        "identity": identity,
        "excluded_identity_points": excluded,
        "comparison_note": "Confronto costruito da cache/centrale e fatture locali trovate.",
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
        seen_keys = {_row_key(r) for r in all_rows}

        # 2) Sempre unisci la cache PC (non solo se i locali sono pochi).
        cached_page = cached_row_search(db, search_query, limit=None)
        cached_items = cached_page.get("items") if isinstance(cached_page, dict) else cached_page
        for item in cached_items or []:
            mapped = _map_cache_item(item, source="sqlite-cache")
            key = _row_key(mapped)
            if key in seen_keys:
                continue
            all_rows.append(mapped)
            seen_keys.add(key)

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
            for item in central.get("items") or []:
                mapped = _map_cache_item(item, source="supabase")
                key = _row_key(mapped)
                if key in seen_keys:
                    continue
                all_rows.append(mapped)
                seen_keys.add(key)
                sources.add("supabase")
            filtered = _filter_product_rows(all_rows, product_needle)
        all_rows = filtered
        # Contesto LLM: sample diversificato per fornitore (non solo il più frequente).
        identity_mode = get_product_identity_mode(db)
        reliable_rows = [row for row in all_rows if _row_identity_reliable(row)]
        unverified_rows = [row for row in all_rows if not _row_identity_reliable(row)]
        rows = diversify_by_supplier(all_rows, supplier_key="supplier", limit=ASK_ROW_LIMIT)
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
            row_report = _report_from_rows(all_rows, product_needle, identity_mode=identity_mode) if all_rows else None
            if not (report and report.get("summary")):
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
            elif row_report and row_report.get("suppliers") and (
                identity_mode != "on"
                or (
                    (row_report.get("identity") or {}).get("product_uuid")
                    and (row_report.get("identity") or {}).get("product_uuid") == ((report.get("identity") or {}).get("product_uuid"))
                    and (row_report.get("summary") or {}).get("unit") == (report.get("summary") or {}).get("unit")
                )
            ):
                # Unisci fornitori presenti solo in cache/centrale.
                known = {str(b.get("supplier")) for b in (report.get("suppliers") or [])}
                merged = list(report.get("suppliers") or [])
                for block in row_report["suppliers"]:
                    if block.get("supplier") not in known and (
                        identity_mode != "on" or block.get("unit") == (report.get("summary") or {}).get("unit")
                    ):
                        merged.append(block)
                merged.sort(key=lambda b: (float(b.get("average_price") or 0), str(b.get("supplier") or "").lower()))
                report = {**report, "suppliers": merged}
                if report.get("summary") and merged:
                    best = merged[0]
                    report["summary"] = {
                        **report["summary"],
                        "best_supplier": best.get("supplier"),
                        "best_supplier_average": best.get("average_price"),
                        "best_supplier_observations": best.get("observations"),
                        "best_price": best.get("best_price"),
                        "best_date": best.get("best_date"),
                    }
        return {
            "invoice_rows": rows,
            "invoice_summary": invoice_search_summary(reliable_rows if identity_mode == "on" else all_rows),
            "invoice_summary_unverified": invoice_search_summary(unverified_rows),
            "identity_totals": {
                "mode": identity_mode,
                "reliable_rows": len(reliable_rows),
                "unverified_rows": len(unverified_rows),
                "reliable_spend_eur": round(sum(float(row.get("row_total") or row.get("line_total") or 0) for row in reliable_rows), 2),
                "unverified_spend_eur": round(sum(float(row.get("row_total") or row.get("line_total") or 0) for row in unverified_rows), 2),
            },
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
    public = {
        "invoice_summary": context.get("invoice_summary"),
        "invoice_rows": _slim_invoice_rows(context.get("invoice_rows") or []),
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
