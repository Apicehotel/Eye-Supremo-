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
from .normalization import like_contains_pattern, normalize_text
from .product_identity_integration import (
    KNOWN_IDENTITY_STATES,
    canonical_uuid,
    cap_excluded_points,
    finite_float,
    identity_dict_reliable_shape,
    identity_search_candidates,
    identity_state_reason,
    is_local_authoritative_row,
    mark_local_authoritative,
    occurrence_key,
    reliability_summary,
    sanitize_canonical_names,
    sanitized_exclusion_reason,
    selector_totals,
    supplier_breakdown_normalized,
    supplier_occurrence_key,
    valid_match_score,
    validate_central_identity_contract,
)
from .report_service import _cache_complete, historical_product_report
from .review_cache import cached_review_search
from .product_taxonomy import (
    extract_product_query,
    row_matches_product_query,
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

UNIT_TIE_BREAK = "max_observations_then_unit_asc"


def _dominant_unit(unit_counts: dict, *, preferred: list[str] | None = None) -> str | None:
    """Unità dominante deterministica: max osservazioni, tie unità asc.

    ``preferred`` (unità preview dichiarata da una sorgente) vale solo
    a parità di conteggio massimo, mai contro un conteggio maggiore.
    """
    if not unit_counts:
        return None
    top = max(unit_counts.values())
    candidates = sorted(unit for unit, count in unit_counts.items() if count == top)
    for unit in preferred or []:
        if unit in candidates:
            return unit
    return candidates[0]


def _selector_identity_ok(match: dict[str, Any], product_uuid: str | None) -> bool:
    """Gate stretto selettore Ask.

    Solo identity presente con state confirmed/auto_high,
    identity_state=confirmed, product_status=active, UUID coerente
    (prodotto o candidato) e flag reliable/would-be/would-include.
    Mixed, senza identity, suggested/provisional/legacy/archived/
    unknown/conflict/rejected non vengono mai forzati a confirmed.
    """
    identity = match.get("identity") if isinstance(match.get("identity"), dict) else None
    if not identity or not product_uuid:
        return False
    if identity.get("state") not in {"confirmed", "auto_high"}:
        return False
    if identity.get("identity_state") != "confirmed":
        return False
    if identity.get("product_status") != "active":
        return False
    state = identity.get("state")
    # Extra presenti ma incoerenti: fail-closed. Campi opzionali assenti
    # (shape selettore storica) restano ammessi.
    for field in ("match_status", "band"):
        if field in identity and identity.get(field) != state:
            return False
    product_identity_uuid = canonical_uuid(identity.get("product_uuid"))
    candidate_identity_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
    if "product_uuid" in identity and identity.get("product_uuid") is not None and product_identity_uuid is None:
        return False
    if "candidate_product_uuid" in identity and identity.get("candidate_product_uuid") is not None and candidate_identity_uuid is None:
        return False
    if (
        product_identity_uuid and candidate_identity_uuid
        and product_identity_uuid != candidate_identity_uuid
    ):
        return False
    uuids = {product_identity_uuid, candidate_identity_uuid} - {None}
    if product_uuid not in uuids:
        return False
    match_name = match.get("canonical_name")
    match_name = match_name.strip() if isinstance(match_name, str) else None
    for field in ("canonical_name", "candidate_canonical_name"):
        if field in identity and identity.get(field) is not None:
            name = identity.get(field)
            if not isinstance(name, str) or not name.strip() or name.strip() != match_name:
                return False
    for field in ("reliable", "would_be_reliable", "would_include_in_on"):
        if field in identity and type(identity.get(field)) is not bool:
            return False
    if not (
        identity.get("reliable") is True
        or identity.get("would_include_in_on") is True
        or identity.get("would_be_reliable") is True
    ):
        return False
    exclusion = identity.get("exclusion_reason", match.get("exclusion_reason"))
    if exclusion not in (None, "identity_multiple_candidates"):
        return False
    if identity.get("would_include_in_on") is True and exclusion is not None:
        return False
    label = match.get("label")
    if label is not None:
        if label not in {
            "identity_preview", "identity_multiple_candidates",
            "identity_selected",
        }:
            return False
        if label == "identity_multiple_candidates" and exclusion != "identity_multiple_candidates":
            return False
        if label in {"identity_preview", "identity_selected"} and exclusion is not None:
            return False
    purchases = match.get("purchases")
    observations = match.get("observations", purchases)
    if type(purchases) is int and type(observations) is int and purchases != observations:
        return False
    total_spend = finite_float(match.get("total_spend_eur"))
    absolute_spend = finite_float(match.get("absolute_spend_eur"))
    if (
        total_spend is not None and absolute_spend is not None
        and absolute_spend + 1e-9 < abs(total_spend)
    ):
        return False
    occurrences = match.get("occurrences")
    if occurrences is not None:
        if isinstance(occurrences, list):
            if type(purchases) is int and len(occurrences) != purchases:
                return False
        elif type(occurrences) is int:
            if type(purchases) is int and occurrences != purchases:
                return False
        else:
            return False
    return True


def _diversify_by_supplier(records: list[dict], *, supplier_key: str = "supplier", limit: int | None = None) -> list[dict]:
    """Interleave per fornitore in O(n), senza pop(0) quadratico."""
    buckets: dict[str, deque] = {}
    order: list[str] = []
    for row in records:
        # Forma societaria unita: S.R.L./SRL/S.p.A. stesso fornitore.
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


def _is_local_authoritative(row: dict[str, Any], identity: dict[str, Any] | None = None) -> bool:
    """Provenienza solo dal tipo assegnato dal codice locale.

    ``source``/``identity_source``/``identity.source`` nel payload sono dati
    autodichiarati cache/centrale e non provano nulla.
    """
    return is_local_authoritative_row(row)


def _slim_identity(row: dict[str, Any], *, identity_mode: str | None = None) -> dict[str, Any]:
    """Identità compatta per LLM/UI: stato e ragione sempre presenti.

    Economica solo da contratto centrale/cache validato oppure riga locale
    autorevole marcata dal codice che ha letto il DB locale. Un dict
    ``identity`` autodichiarato confirmed, provisional/legacy, conflict,
    archived, candidato diverso o UUID bogus non entra mai nei numeri.
    Contratto shadow would-be: preview in shadow, mai economico in on.
    In shadow reliable economico resta False.
    """
    identity = row.get("identity") if isinstance(row.get("identity"), dict) else None
    contract = row.get("product_identity") if isinstance(row.get("product_identity"), dict) else None
    mode = identity_mode if identity_mode in {"off", "shadow", "on"} else None
    if mode is None:
        # Consumer mode assente/ignoto: mai derivarlo dal produttore né
        # default on; identità non economica e nessun candidato esposto.
        return {
            "mode": "unknown", "state": "unknown", "band": "unknown",
            "match_status": "unmatched", "match_score": None,
            "identity_state": None, "product_status": None,
            "reliable": False, "would_be_reliable": False,
            "would_include_in_on": False, "product_uuid": None,
            "candidate_product_uuid": None, "canonical_name": None,
            "candidate_canonical_name": None,
            "exclusion_reason": "central_identity_unverified",
            "source": "unverified", "consumer_mode_unknown": True,
        }
    if mode == "off":
        return {
            "mode": "off", "state": "legacy", "band": None, "match_status": None,
            "match_score": None, "identity_state": None, "product_status": None,
            "reliable": None, "would_be_reliable": False, "would_include_in_on": False,
            "product_uuid": None, "candidate_product_uuid": None,
            "canonical_name": None, "candidate_canonical_name": None,
            "exclusion_reason": None, "source": "legacy",
        }
    if contract:
        validated = validate_central_identity_contract(contract)
        consumer_mode = mode
        verified = bool(validated["reliable"])
        would = bool(validated["would_be_reliable"])
        would_include = bool(
            verified
            or (consumer_mode == "shadow" and would and validated["state"] in {"confirmed", "auto_high"})
        )
        return {
            "mode": consumer_mode,
            "state": validated["state"],
            "band": validated["band"],
            "match_status": validated["match_status"],
            "match_score": validated["match_score"],
            "identity_state": validated["identity_state"],
            "product_status": validated["product_status"],
            "reliable": bool(verified and consumer_mode == "on"),
            "would_be_reliable": bool(verified or would),
            "would_include_in_on": would_include,
            "product_uuid": validated["product_uuid"] if consumer_mode == "on" and verified else None,
            "candidate_product_uuid": (
                validated["candidate_product_uuid"]
                or (validated["product_uuid"] if consumer_mode == "shadow" and verified else None)
            ),
            "canonical_name": (
                validated["canonical_name"] if verified
                else validated["candidate_canonical_name"] or validated["canonical_name"]
            ),
            "candidate_canonical_name": (
                validated["candidate_canonical_name"]
                or (validated["canonical_name"] if would_include else None)
            ),
            # Produttore shadow consumato in on: would-include preview
            # non è economico e la ragione resta dichiarata.
            "exclusion_reason": (
                None if would_include
                else validated["exclusion_reason"] or "central_identity_unverified"
            ),
            "source": "central_contract",
        }
    if identity and _is_local_authoritative(row, identity):
        consumer_mode = mode
        producer_mode = identity.get("mode") if identity.get("mode") in {"shadow", "on"} else None
        raw_state = str(identity.get("state") or "unknown")
        state = raw_state if raw_state in KNOWN_IDENTITY_STATES else "unknown"
        match_status = identity.get("match_status")
        if match_status not in KNOWN_IDENTITY_STATES:
            match_status = "unmatched"
        band = identity.get("band")
        if band not in KNOWN_IDENTITY_STATES:
            band = state if state in {"confirmed", "auto_high"} else (
                "auto_high" if state == "suggested" and identity.get("would_be_reliable") is True
                else "unknown"
            )
        identity_state = identity.get("identity_state")
        if identity_state not in KNOWN_IDENTITY_STATES:
            identity_state = None
        product_status = identity.get("product_status")
        if product_status not in {"active", "archived", "merged"}:
            product_status = None
        product_uuid = canonical_uuid(identity.get("product_uuid"))
        candidate_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
        canonical_name = identity.get("canonical_name")
        canonical_name = canonical_name.strip() if isinstance(canonical_name, str) and canonical_name.strip() else None
        candidate_name = identity.get("candidate_canonical_name")
        candidate_name = candidate_name.strip() if isinstance(candidate_name, str) and candidate_name.strip() else None
        score = identity.get("match_score")
        score_value = valid_match_score(score)
        score_valid = score is None or score_value is not None
        # Provisional/legacy/archived decidono lo stato dichiarato anche
        # con match confirmed/suggested: mai affidabili finché non confermati.
        if product_status == "archived" and state in {"confirmed", "auto_high", "suggested"}:
            state = "archived"
        elif identity_state in {"provisional", "legacy"} and state in {"confirmed", "auto_high", "suggested"}:
            state = str(identity_state)
        applied_shape = bool(
            producer_mode in {"shadow", "on"}
            and identity.get("would_include_in_on") is True
            and identity.get("would_be_reliable") is True
            and identity.get("reliable") is (producer_mode == "on")
            and identity.get("exclusion_reason") is None
            and ("applied" not in identity or identity.get("applied") is (producer_mode == "on"))
            and state in {"confirmed", "auto_high"}
            and match_status == state
            and band == state
            and product_uuid is not None
            and (candidate_uuid is None or candidate_uuid == product_uuid)
            and product_status == "active"
            and identity_state == "confirmed"
            and canonical_name
            and score_valid
        )
        applied = bool(applied_shape and consumer_mode == "on" and producer_mode == "on")
        preview_include = bool(applied_shape and consumer_mode == "shadow")
        proposed_candidate = candidate_uuid or product_uuid
        proposed_name = candidate_name or canonical_name
        proposed = bool(
            not applied_shape
            and producer_mode in {"shadow", "on"}
            and state == "suggested"
            and match_status == "suggested"
            and band in {"suggested", "auto_high"}
            and identity.get("would_be_reliable") is (band == "auto_high")
            and identity.get("reliable") is False
            and identity.get("would_include_in_on") is False
            and identity.get("exclusion_reason") == "identity_suggested"
            and ("applied" not in identity or identity.get("applied") is False)
            and proposed_candidate is not None
            and (candidate_uuid is None or product_uuid is None or candidate_uuid == product_uuid)
            and product_status == "active"
            and identity_state == "confirmed"
            and proposed_name
            and score_valid
        )
        return {
            "mode": consumer_mode,
            "state": state,
            "band": band,
            "match_status": match_status,
            "match_score": score_value if score_valid else None,
            "identity_state": identity_state,
            "product_status": product_status,
            "reliable": applied,
            "would_be_reliable": bool(applied_shape or (proposed and band == "auto_high")),
            "would_include_in_on": bool(applied or preview_include),
            "product_uuid": product_uuid if applied else None,
            "candidate_product_uuid": (
                proposed_candidate if proposed
                else product_uuid if applied_shape and not applied else None
            ),
            "canonical_name": canonical_name if applied_shape else (
                proposed_name if proposed else None
            ),
            "candidate_canonical_name": (
                proposed_name if proposed
                else canonical_name if applied_shape and not applied else None
            ),
            "exclusion_reason": (
                None if applied or preview_include
                else "central_identity_unverified" if applied_shape
                else sanitized_exclusion_reason(
                    identity.get("exclusion_reason"), state
                )
            ),
            "source": "local_authoritative",
        }
    consumer_mode = mode
    # Dict identity non autorevole: stato dichiarato per badge/ragione, ma
    # mai economico e nessun product_uuid/canonico esposto come prova.
    declared_state = str((identity or {}).get("state") or "unknown")
    if declared_state not in {
        "suggested", "conflict", "rejected", "archived", "legacy_unknown",
        "provisional", "legacy",
    }:
        declared_state = "unknown"
    band = (identity or {}).get("band")
    match_status = (identity or {}).get("match_status")
    candidate_uuid = canonical_uuid((identity or {}).get("candidate_product_uuid"))
    candidate_name_raw = (identity or {}).get("candidate_canonical_name")
    candidate_name = (
        candidate_name_raw.strip()
        if isinstance(candidate_name_raw, str) and candidate_name_raw.strip() else None
    )
    identity_state = (identity or {}).get("identity_state")
    product_status = (identity or {}).get("product_status")
    # Suggested qualificato dichiarato: candidato/nome esposti solo con
    # shape completa coerente; extra reliable/applied/would incoerenti
    # azzerano candidato e proposta.
    suggested_qualified = bool(
        declared_state == "suggested"
        and match_status == "suggested"
        and band in {"suggested", "auto_high"}
        and identity_state == "confirmed"
        and product_status == "active"
        and candidate_uuid is not None
        and candidate_name
        and (identity or {}).get("reliable") is False
        and (identity or {}).get("would_be_reliable") is (band == "auto_high")
        and (identity or {}).get("would_include_in_on") is False
        and (identity or {}).get("exclusion_reason") == "identity_suggested"
        and ("applied" not in (identity or {}) or (identity or {}).get("applied") is False)
        and canonical_uuid((identity or {}).get("product_uuid")) is None
    )
    return {
        "mode": consumer_mode,
        "state": declared_state,
        "band": band if band in KNOWN_IDENTITY_STATES else "unknown",
        "match_status": match_status if match_status in KNOWN_IDENTITY_STATES else "unmatched",
        "match_score": None,
        "identity_state": identity_state if identity_state in KNOWN_IDENTITY_STATES else None,
        "product_status": product_status if product_status in {"active", "archived", "merged"} else None,
        "reliable": False,
        "would_be_reliable": bool(suggested_qualified and band == "auto_high"),
        "would_include_in_on": False,
        "product_uuid": None,
        "candidate_product_uuid": candidate_uuid if suggested_qualified else None,
        "canonical_name": candidate_name if suggested_qualified else None,
        "candidate_canonical_name": candidate_name if suggested_qualified else None,
        "exclusion_reason": (
            identity_state_reason(declared_state)
            if declared_state != "unknown" else "central_identity_unverified"
        ),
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


def _slim_selector_matches(report: dict[str, Any]) -> list[dict[str, Any]]:
    """Selettore slim solo con canonico/UUID/media/unità coerenti."""
    matches = []
    for item in (report.get("identity_matches") or report.get("matches") or [])[:12]:
        if not isinstance(item, dict):
            continue
        purchases = item.get("purchases")
        observations = item.get("observations", purchases)
        # Numeri JSON veri: stringhe numeriche/bool non sono medie/spese.
        def _number(value: Any) -> float | None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            return finite_float(value)

        avg_price = _number(item.get("avg_price"))
        total_spend = _number(item.get("total_spend_eur"))
        absolute_spend = _number(item.get("absolute_spend_eur"))
        canonical_name = item.get("canonical_name")
        product_uuid = canonical_uuid(item.get("product_uuid"))
        unit = item.get("unit") or item.get("price_unit") or item.get("unit_label")
        if (
            type(purchases) is not int or purchases <= 0
            or type(observations) is not int or observations <= 0
            or avg_price is None or avg_price <= 0
            or total_spend is None
            or (item.get("absolute_spend_eur") is not None
                and (absolute_spend is None or absolute_spend < 0))
            or not isinstance(canonical_name, str) or not canonical_name.strip()
            or product_uuid is None
            or not isinstance(unit, str) or not unit.strip()
            or not _selector_identity_ok(item, product_uuid)
        ):
            continue
        unit = unit.strip().lower()
        units = item.get("units")
        if isinstance(units, list) and units:
            normalized_units = {
                str(value).strip().lower()
                for value in units if isinstance(value, str) and value.strip()
            }
            if normalized_units != {unit}:
                continue
        label = item.get("label") if item.get("label") in {
            "identity_preview", "identity_multiple_candidates",
            "identity_selected",
        } else None
        exclusion = (
            sanitized_exclusion_reason(item.get("exclusion_reason"))
            if item.get("exclusion_reason") else None
        )
        if label in {"identity_preview", "identity_selected"} and exclusion:
            label = None
        if label == "identity_multiple_candidates" and exclusion != "identity_multiple_candidates":
            label = None
        matches.append({
            "canonical_name": canonical_name.strip(),
            "canonical_names": sanitize_canonical_names(
                item.get("canonical_names"), canonical_name.strip()
            ),
            "product_uuid": product_uuid,
            "purchases": purchases,
            "observations": observations,
            "avg_price": avg_price,
            "unit": unit,
            "price_unit": unit,
            "unit_label": unit,
            "units": [unit],
            "total_spend_eur": total_spend,
            "absolute_spend_eur": absolute_spend,
            "exclusion_reason": exclusion,
            "label": label,
        })
    return matches


def _slim_excluded_points(excluded: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Esclusi slim senza flag autodichiarati incoerenti.

    would_include/reliable solo shape qualificata confirmed/auto_high
    attiva; candidato solo suggested/would-be qualificato; label solo
    coerente con esclusione/would_include.
    """
    out = []
    for point in excluded[:12]:
        if not isinstance(point, dict):
            continue
        identity = point.get("identity") if isinstance(point.get("identity"), dict) else {}
        state = identity.get("state") if identity.get("state") in KNOWN_IDENTITY_STATES else "unknown"
        mode = identity.get("mode") if identity.get("mode") in {"off", "shadow", "on"} else None
        product_uuid = canonical_uuid(identity.get("product_uuid"))
        candidate_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
        exclusion = sanitized_exclusion_reason(identity.get("exclusion_reason"), state)
        qualified = bool(
            state in {"confirmed", "auto_high"}
            and identity.get("identity_state") == "confirmed"
            and identity.get("product_status") == "active"
            and product_uuid is not None
            and (candidate_uuid is None or candidate_uuid == product_uuid)
        )
        would_include = bool(
            qualified and identity.get("would_include_in_on") is True
            and identity.get("exclusion_reason") is None
        )
        reliable = bool(
            qualified and mode == "on" and identity.get("reliable") is True
            and identity.get("exclusion_reason") is None
        )
        suggested_qualified = bool(
            state == "suggested"
            and identity.get("identity_state") == "confirmed"
            and identity.get("product_status") == "active"
            and candidate_uuid is not None
            and identity.get("reliable") is False
            and identity.get("would_include_in_on") is False
            and identity.get("exclusion_reason") == "identity_suggested"
            and identity.get("would_be_reliable") is (identity.get("band") == "auto_high")
            and identity.get("band") in {"suggested", "auto_high"}
        )
        would_be = bool(
            (qualified and identity.get("would_be_reliable") is True)
            or (suggested_qualified and identity.get("band") == "auto_high")
        )
        canonical_name = identity.get("canonical_name")
        candidate_name = identity.get("candidate_canonical_name")
        shown_name = None
        if qualified and isinstance(canonical_name, str) and canonical_name.strip():
            shown_name = canonical_name.strip()
        elif suggested_qualified and isinstance(candidate_name, str) and candidate_name.strip():
            shown_name = candidate_name.strip()
        label = identity.get("label")
        if label in {"identity_preview", "identity_selected"} and not would_include:
            label = None
        elif label == "identity_multiple_candidates" and exclusion != "identity_multiple_candidates":
            label = None
        elif label not in {
            "identity_preview", "identity_selected",
            "identity_multiple_candidates", None,
        }:
            label = exclusion
        out.append({
            "invoice": point.get("invoice"),
            "date": point.get("date"),
            "supplier": point.get("supplier"),
            "description": str(point.get("description") or "")[:140],
            "spend_eur": point.get("spend_eur"),
            "source": point.get("source"),
            "identity": {
                "mode": mode,
                "state": state,
                "reliable": reliable,
                "would_be_reliable": would_be,
                "would_include_in_on": would_include,
                "product_uuid": product_uuid if qualified else None,
                "candidate_product_uuid": (
                    candidate_uuid if suggested_qualified
                    else product_uuid if qualified and not would_include else None
                ),
                "canonical_name": shown_name,
                "candidate_canonical_name": shown_name if suggested_qualified else None,
                "canonical_names": sanitize_canonical_names(
                    identity.get("canonical_names"), shown_name
                ) if shown_name else [],
                "identity_state": identity.get("identity_state") if identity.get("identity_state") in KNOWN_IDENTITY_STATES else None,
                "product_status": identity.get("product_status") if identity.get("product_status") in {"active", "archived", "merged"} else None,
                "exclusion_reason": None if would_include else exclusion,
                "label": label,
            },
        })
    return out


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
    matches = _slim_selector_matches(report)
    raw_matches = report.get("identity_matches") or report.get("matches") or []
    matches_meta = {
        "identity_matches_total": len(raw_matches),
        "identity_matches_returned": len(matches),
        "identity_matches_truncated": len(raw_matches) > len(matches),
        "identity_matches_limit": 12,
        "counts_basis": report.get("counts_basis") or "report_identity_entries_before_occurrence_dedupe",
        "excluded_points_basis": report.get("excluded_points_basis") or "occurrence_deduped_across_sources",
    }
    if not report.get("summary"):
        return {
            "summary": None,
            "identity": report.get("identity"),
            "identity_matches": matches,
            "matches": matches,
            "excluded_identity_points": _slim_excluded_points(excluded),
            **excluded_meta,
            **matches_meta,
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
    summary_unit = (report.get("summary") or {}).get("unit")
    comparable_suppliers = {
        supplier_occurrence_key(block.get("supplier")) or "—"
        for block in (report.get("suppliers") or [])
        if not summary_unit or block.get("unit") == summary_unit
    }
    all_suppliers = {
        supplier_occurrence_key(block.get("supplier")) or "—"
        for block in (report.get("suppliers") or [])
    }
    return {
        "summary": report.get("summary"),
        "suppliers": suppliers,
        "supplier_count": len(comparable_suppliers),
        # Fornitori distinti (forma legale unita), non blocchi unità.
        "supplier_count_all_units": len(all_suppliers),
        "units": (report.get("units") or [])[:50],
        "units_total": report.get("units_total", len(report.get("units") or [])),
        "units_truncated": bool(report.get("units_truncated") or len(report.get("units") or []) > 50),
        "suppliers_total": len(report.get("suppliers") or []),
        "suppliers_returned": len(suppliers),
        "suppliers_truncated": len(report.get("suppliers") or []) > len(suppliers),
        "comparison_note": report.get("comparison_note"),
        "identity": report.get("identity"),
        "identity_matches": matches,
        "matches": matches,
        "excluded_identity_points": _slim_excluded_points(excluded),
        **excluded_meta,
        **matches_meta,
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
            stmt = stmt.where(Review.text.ilike(like_contains_pattern(tokens[-1]), escape="\\"))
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
    """Chiave occorrenza minima locale/cache/centrale.

    Solo fornitore/fattura/data/descrizione/spesa: campi rappresentati
    diversamente dai produttori non duplicano la stessa riga. Linee
    identiche distinte sono gestite contando le occorrenze per sorgente.
    """
    return occurrence_key(row)


def _row_source_category(row: dict[str, Any]) -> str:
    if is_local_authoritative_row(row):
        return "local"
    source = str(row.get("source") or "")
    if source in {"sqlite-cache", "cache"}:
        return "cache"
    if source in {"supabase", "central"}:
        return "central"
    return source or "other"


def _dedupe_rows_occurrences(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Unisce copie locale/cache/centrale a occorrenze.

    Per chiave si conserva il massimo conteggio visto in una singola
    categoria sorgente, preferendo locale autorevole, poi cache, poi
    centrale: la stessa riga da tre sorgenti conta una volta, due linee
    identiche distinte restano due.
    """
    if not rows:
        return []
    keys: list[tuple] = []
    counts: dict[tuple, Counter] = {}
    for index, row in enumerate(rows):
        key = _row_key(row)
        if not key[1] and not key[3]:
            key = ("__unique__", index)
        keys.append(key)
        counts.setdefault(key, Counter())[_row_source_category(row)] += 1
    allowed = {key: max(counter.values()) for key, counter in counts.items()}
    priority = {"local": 0, "cache": 1, "central": 2}
    order = sorted(
        range(len(rows)),
        key=lambda index: (priority.get(_row_source_category(rows[index]), 3), index),
    )
    kept: Counter = Counter()
    keep_indexes: set[int] = set()
    for index in order:
        key = keys[index]
        if kept[key] >= allowed[key]:
            continue
        kept[key] += 1
        keep_indexes.add(index)
    return [row for index, row in enumerate(rows) if index in keep_indexes]


def _map_cache_item(item: dict[str, Any], *, source: str) -> dict[str, Any]:
    """Whitelist cache/centrale: nessuna provenienza autodichiarata.

    ``identity`` resta solo dichiarazione non fidata per badge/ragione;
    economico solo ``product_identity`` validato da ``_slim_identity``.
    """
    contract = item.get("product_identity") if isinstance(item.get("product_identity"), dict) else None
    identity = item.get("identity") if isinstance(item.get("identity"), dict) else None
    supplier_code = item.get("supplier_code") or item.get("codice_articolo_fornitore")
    if not supplier_code and contract:
        codes = contract.get("supplier_codes")
        if isinstance(codes, list):
            supplier_code = next((code for code in codes if isinstance(code, str) and code), None)
    description = item.get("original_description") or item.get("normalized_description")
    if not description and contract:
        description = contract.get("fallback_name") or contract.get("canonical_name") or contract.get("candidate_canonical_name")
    return {
        "row_id": item.get("id"),
        "invoice_id": item.get("source_hash") or item.get("id"),
        "invoice": item.get("invoice_number"),
        "date": item.get("invoice_date"),
        "supplier": item.get("supplier_name"),
        "description": description,
        "quantity": finite_float(item.get("quantity")) or 0,
        "unit_price": finite_float(item.get("unit_price")) or 0,
        "row_total": finite_float(item.get("line_total")) or 0,
        "normalized_price": finite_float(item.get("normalized_price")),
        "unit": item.get("normalized_unit") or item.get("original_unit") or item.get("unit"),
        "analysis_status": item.get("analysis_status") or "product",
        "source": source,
        "supplier_code": supplier_code,
        "identity": identity,
        "product_identity": contract,
    }


def _row_identity_relevant(
    row: dict[str, Any], product_needle: str, *,
    identity_mode: str = "on",
    candidate_uuids: set[str] | None = None,
    candidate_names: set[str] | None = None,
    candidate_codes: set[str] | None = None,
) -> bool:
    """Riga alias-only rilevante per identità/codice/canonico dichiarato."""
    slim = _slim_identity(row, identity_mode=identity_mode)
    uuids = {
        uuid for uuid in (slim.get("product_uuid"), slim.get("candidate_product_uuid"))
        if uuid
    }
    if candidate_uuids and uuids & candidate_uuids:
        return True
    names = {
        normalize_text(str(name or ""))
        for name in (slim.get("canonical_name"), slim.get("candidate_canonical_name"))
        if name
    }
    needle = normalize_text(product_needle)
    if names and (needle in names or (candidate_names and names & candidate_names)):
        return True
    code = str(row.get("supplier_code") or "").strip().upper()
    if code and candidate_codes and code in candidate_codes:
        return True
    return bool(slim.get("would_include_in_on") or slim.get("reliable"))


def _filter_product_rows(
    rows: list[dict[str, Any]], product_needle: str, *,
    identity_mode: str = "on",
    candidate_uuids: set[str] | None = None,
    candidate_names: set[str] | None = None,
    candidate_codes: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Descrizione del prodotto oppure riga alias-only identità rilevante."""
    if not product_needle:
        return rows
    from .product_recognition import compatible, recognize
    from .product_taxonomy import description_matches_product

    wanted = recognize(product_needle)
    out = []
    for row in rows:
        desc = str(row.get("description") or "")
        if (
            row_matches_product_query(desc, product_needle)
            and description_matches_product(desc, product_needle)
            and compatible(wanted, recognize(desc))
        ):
            out.append(row)
            continue
        if _row_identity_relevant(
            row, product_needle, identity_mode=identity_mode,
            candidate_uuids=candidate_uuids, candidate_names=candidate_names,
            candidate_codes=candidate_codes,
        ):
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
    # normalized_price=0/non valido non nasconde unit_price/price validi.
    for key in ("normalized_price", "unit_price", "price"):
        if row.get(key) is not None:
            value = finite_float(row.get(key))
            if value is not None and value > 0:
                return value
    return None

def _excluded_point(row: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    return {
        "row_id": row.get("row_id") or row.get("id"),
        "invoice_id": row.get("invoice_id"),
        "invoice": row.get("invoice"),
        "date": row.get("date"),
        "supplier": row.get("supplier"),
        "description": row.get("description"),
        "quantity": row.get("quantity"),
        "original_quantity": row.get("original_quantity", row.get("quantity")),
        "unit_price": row.get("unit_price"),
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
    rows = _dedupe_rows_occurrences(rows)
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
        if included and not identity.get("canonical_name"):
            identity["canonical_name"] = identity.get("candidate_canonical_name")
        if included and mode == "shadow" and not identity.get("candidate_product_uuid"):
            identity["candidate_product_uuid"] = item.get("declared_uuid")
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

    def selector_matches(pool: list[dict], *, label: str, only_unit: str | None = None) -> list[dict]:
        matches = []
        uuid_values = sorted({item["declared_uuid"] or item["uuid"] for item in pool if item["declared_uuid"] or item["uuid"]})
        for uuid_value in uuid_values:
            for unit_value in sorted({
                item["unit"] for item in pool
                if (item["declared_uuid"] or item["uuid"]) == uuid_value
                and (only_unit is None or item["unit"] == only_unit)
            }):
                values = [
                    item for item in pool
                    if (item["declared_uuid"] or item["uuid"]) == uuid_value
                    and item["unit"] == unit_value and item["price"] is not None
                ]
                totals = selector_totals([
                    {"price": item["price"], "spend_eur": item["spend_eur"]} for item in values
                ])
                if not totals["purchases"] or totals["avg_price"] is None:
                    continue
                identity = dict(values[0]["identity"])
                identity["would_be_reliable"] = True
                identity["would_include_in_on"] = label == "identity_preview"
                identity["exclusion_reason"] = (
                    "identity_multiple_candidates" if label == "identity_multiple_candidates" else None
                )
                identity["label"] = label
                name = (
                    identity.get("canonical_name") or identity.get("candidate_canonical_name")
                )
                if not name or not _selector_identity_ok(
                    {
                        "identity": identity, "canonical_name": name,
                        "label": label,
                        "exclusion_reason": identity["exclusion_reason"],
                        **totals,
                    }, uuid_value
                ):
                    continue
                matches.append({
                    "canonical_name": name,
                    "canonical_names": [name],
                    **totals,
                    "unit": unit_value,
                    "price_unit": unit_value,
                    "units": [unit_value],
                    "unit_label": unit_value,
                    "product_uuid": uuid_value,
                    "identity": identity,
                    "exclusion_reason": identity["exclusion_reason"],
                    "label": label,
                    "occurrences": [
                        {"key": list(_row_key(item["row"])), "price": item["price"],
                         "quantity": item["row"].get("quantity"),
                         "unit_price": item["row"].get("unit_price"),
                         "spend_eur": item["spend_eur"]}
                        for item in values
                    ],
                })
        return matches

    valid = [item for item in prepared if item["price"] is not None]
    if mode == "on":
        reliable_valid = [item for item in valid if item["uuid"]]
        # UUID qualificato solo prezzo0: ambiguità dichiarata.
        uuids = sorted({item["uuid"] for item in prepared if item["uuid"]})
        if len(uuids) > 1:
            matches = selector_matches(reliable_valid, label="identity_multiple_candidates")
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
        preview_pool = [
            item for item in valid
            if item["identity"].get("would_include_in_on") and item["declared_uuid"]
        ]
        preview_uuids = sorted({
            item["declared_uuid"] for item in prepared
            if item["identity"].get("would_include_in_on") and item["declared_uuid"]
        })
        preview_selected = preview_uuids[0] if len(preview_uuids) == 1 else None
        preview_unit = None
        if preview_pool:
            counts = Counter(item["unit"] for item in preview_pool)
            preview_unit = _dominant_unit(counts)
        matches = []
        if mode == "shadow" and preview_pool:
            matches = selector_matches(
                preview_pool,
                label="identity_multiple_candidates" if len(preview_uuids) > 1 else "identity_preview",
                only_unit=preview_unit if len(preview_uuids) == 1 else None,
            )
        entries = []
        excluded = []
        for item in prepared:
            included_preview = bool(
                mode == "shadow" and preview_selected is not None
                and item["identity"].get("would_include_in_on")
                and item["declared_uuid"] == preview_selected
                and item["price"] is not None and item["unit"] == preview_unit
            )
            if included_preview:
                reason = None
            elif item["identity"].get("would_include_in_on") and item["price"] is None:
                reason = "invalid_price"
            elif mode == "shadow" and len(preview_uuids) > 1 and item["identity"].get("would_include_in_on"):
                reason = "identity_multiple_candidates"
            elif mode == "shadow" and item["identity"].get("would_include_in_on"):
                reason = "unit_incompatible"
            elif mode == "on" and item["uuid"] and item["price"] is None:
                reason = "invalid_price"
            else:
                reason = item["identity"].get("exclusion_reason") or "identity_unknown"
            entries.append(entry_for(item, included=included_preview, reason=reason))
            if not included_preview:
                excluded.append(_excluded_point(item["row"], entries[-1]["identity"]))
        identity, capped, meta = finish_identity(
            entries, excluded,
            product_uuid=selected_uuid if mode == "on" else preview_selected,
            label="identity_multiple_candidates" if len(preview_uuids) > 1 and mode == "shadow" else None,
        )
        if identity is not None and mode == "shadow":
            identity["preview_product_uuids"] = preview_uuids
            identity["preview_comparison_unit"] = (
                preview_unit if len(preview_uuids) == 1 else None
            )
            identity["preview_unit_tie_break"] = UNIT_TIE_BREAK
        return {
            "query": product_needle, "summary": None, "suppliers": [], "units": [], "dates": [],
            "identity": identity, "identity_matches": matches, "matches": matches,
            "excluded_identity_points": capped, **meta,
            "comparison_note": (
                "Più prodotti affidabili in preview: scegli la variante prima del confronto."
                if len(preview_uuids) > 1 and mode == "shadow"
                else "Nessuna riga affidabile con prezzo valido per il confronto."
            ),
        }

    unit_counts: dict[str, int] = {}
    for item in comparable_pool:
        unit_counts[item["unit"]] = unit_counts.get(item["unit"], 0) + 1
    dominant_unit = _dominant_unit(unit_counts)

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
        _dominant_unit(preview_unit_counts)
        if preview_unit_counts else dominant_unit
    )
    declared_uuids = sorted({
        item["declared_uuid"] for item in prepared
        if item["identity"].get("would_include_in_on") and item["declared_uuid"]
    })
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
            elif item["identity"].get("would_include_in_on") and item["price"] is None:
                reason = "invalid_price"
            elif len(declared_uuids) > 1 and item["identity"].get("would_include_in_on"):
                reason = "identity_multiple_candidates"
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
            "original_quantity": row.get("original_quantity", row.get("quantity")),
            "unit_price": row.get("unit_price"),
            "unit": item["unit"],
            "spend_eur": item["spend_eur"],
            "source": row.get("source") or "rows",
            "supplier_code": row.get("supplier_code"),
            "identity": entries[item["index"]]["identity"] if mode != "off" else None,
        }
        # Chiave senza forma societaria, nome esposto = prima forma vista.
        supplier_key = supplier_occurrence_key(point["supplier"]) or point["supplier"]
        by_supplier_unit.setdefault((supplier_key, item["unit"]), []).append(point)

    supplier_blocks = []
    for (_supplier_key, unit), points in by_supplier_unit.items():
        name = points[0]["supplier"]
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
        "unit_tie_break": UNIT_TIE_BREAK,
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
        entries, excluded,
        product_uuid=selected_uuid if mode == "on" else shadow_selected_uuid,
        label="identity_multiple_candidates" if mode == "shadow" and len(declared_uuids) > 1 else None,
    )
    matches = []
    if mode == "shadow" and preview_pool:
        matches = selector_matches(
            preview_pool,
            label="identity_multiple_candidates" if len(declared_uuids) > 1 else "identity_preview",
            only_unit=preview_dominant_unit if len(declared_uuids) == 1 else None,
        )
        if identity is not None:
            identity["preview_product_uuids"] = declared_uuids
            identity["preview_comparison_unit"] = (
                preview_dominant_unit if len(declared_uuids) == 1 else None
            )
            identity["preview_unit_tie_break"] = UNIT_TIE_BREAK
    return {
        "query": product_needle,
        "summary": summary,
        "suppliers": supplier_blocks,
        "units": sorted({block["unit"] for block in supplier_blocks})[:50],
        "units_total": len({block["unit"] for block in supplier_blocks}),
        "units_truncated": len({block["unit"] for block in supplier_blocks}) > 50,
        "dates": sorted({point["date"] for point in comparable_points if point.get("date")}),
        "identity": identity,
        "identity_matches": matches,
        "matches": matches,
        "excluded_identity_points": capped,
        **meta,
        "comparison_note": "Confronto costruito da cache/centrale e fatture locali trovate.",
    }



def _point_key(point: dict[str, Any]) -> tuple[Any, ...]:
    """Chiave occorrenza semantica; fallback id solo senza semantica."""
    if point.get("invoice") and point.get("description"):
        return occurrence_key(point)
    source = str(point.get("source") or "local")
    if source in {"sqlite-cache", "supabase", "central"}:
        source = "cache"
    row_id = point.get("row_id")
    if row_id is not None:
        return ("__id__", source, row_id)
    return occurrence_key(point)


def _union_excluded_points(
    sources: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Unione esclusi a occorrenze con totale onesto oltre cap.

    Stesso insieme da due sorgenti: totale comune esatto. Sorgenti
    disgiunte nei punti visibili ma troncate oltre cap: l'overlap oltre
    cap non è deducibile, quindi totale = limite superiore dichiarato.
    """
    per_source: list[dict[tuple, list[dict]]] = []
    totals: list[int] = []
    for source in sources:
        grouped: dict[tuple, list[dict]] = {}
        for point in source.get("excluded_identity_points") or []:
            if isinstance(point, dict):
                grouped.setdefault(_point_key(point), []).append(point)
        per_source.append(grouped)
        total = source.get("excluded_points_total")
        totals.append(total if type(total) is int and total >= 0 else sum(len(v) for v in grouped.values()))
    union: dict[tuple, list[dict]] = {}
    for grouped in per_source:
        for key, points in grouped.items():
            if len(points) > len(union.get(key, [])):
                union[key] = list(points)
    excluded = [point for points in union.values() for point in points]
    capped, meta = cap_excluded_points(excluded)
    visible_counts = [sum(len(v) for v in grouped.values()) for grouped in per_source]
    known_overlap = sum(visible_counts) - len(excluded)
    identical = (
        len(sources) == 2 and totals[0] == totals[1]
        and per_source[0].keys() == per_source[1].keys()
        and all(len(per_source[0][key]) == len(per_source[1][key]) for key in per_source[0])
    )
    truncated = any(total > visible for total, visible in zip(totals, visible_counts))
    if identical:
        total_value = max(totals[0], len(excluded))
        upper_bound = False
    elif truncated and len([total for total in totals if total > 0]) > 1:
        total_value = max(len(excluded), sum(totals) - known_overlap)
        upper_bound = True
    else:
        total_value = max(len(excluded), sum(totals) - known_overlap)
        upper_bound = False
    meta["excluded_points_total"] = total_value
    meta["excluded_points_truncated"] = total_value > len(capped)
    meta["excluded_points_total_is_upper_bound"] = upper_bound
    return capped, meta


def _merged_excluded_total(sources: list[dict[str, Any]], excluded_by_key: dict) -> int:
    return _union_excluded_points(sources)[1]["excluded_points_total"]


def _selector_preview_entry_map(
    sources: list[dict[str, Any]], *, identity_mode: str
) -> dict[tuple, list[dict[str, Any]]]:
    """Entry identity dal selettore preview shadow, a occorrenze.

    Le righe solo-alias/centrale incluse nella preview non sono punti
    fornitore legacy né esclusi: senza queste entry ``included_rows``
    le perdeva nel merge. Singolo UUID: inclusa solo l'unità dominante
    preview (le altre ``unit_incompatible``); multi-UUID: nessuna
    inclusione fusa (``identity_multiple_candidates``). In ``on`` il
    selettore resta escluso dichiarato.
    """
    # Raccolta per sorgente, poi unione a occorrenze (max conteggio).
    per_source: list[dict[tuple, list[dict[str, Any]]]] = []
    preview_uuids: set[str] = set()
    preferred_units: list[str] = []
    for source in sources:
        identity_meta = source.get("identity") if isinstance(source.get("identity"), dict) else {}
        preferred = identity_meta.get("preview_comparison_unit")
        if isinstance(preferred, str) and preferred.strip():
            preferred_units.append(preferred.strip().lower())
        grouped: dict[tuple, list[dict[str, Any]]] = {}
        for match in source.get("identity_matches") or source.get("matches") or []:
            if not isinstance(match, dict):
                continue
            label = match.get("label") or (match.get("identity") or {}).get("label")
            if identity_mode == "shadow" and label not in {
                "identity_preview", "identity_multiple_candidates",
            }:
                continue
            uuid_value = canonical_uuid(match.get("product_uuid"))
            canonical_name = match.get("canonical_name")
            unit_value = match.get("unit") or match.get("price_unit") or match.get("unit_label")
            match_identity = match.get("identity") if isinstance(match.get("identity"), dict) else {}
            state = match_identity.get("state")
            if (
                uuid_value is None
                or type(match.get("purchases")) is not int or match["purchases"] <= 0
                or not isinstance(match.get("avg_price"), (int, float))
                or isinstance(match.get("avg_price"), bool)
                or finite_float(match.get("avg_price")) is None
                or finite_float(match.get("avg_price")) <= 0
                or not isinstance(match.get("total_spend_eur"), (int, float))
                or isinstance(match.get("total_spend_eur"), bool)
                or finite_float(match.get("total_spend_eur")) is None
                or not isinstance(canonical_name, str) or not canonical_name.strip()
                or not isinstance(unit_value, str) or not unit_value.strip()
                or not _selector_identity_ok(match, uuid_value)
            ):
                continue
            unit_value = unit_value.strip().lower()
            preview_uuids.add(uuid_value)
            entry_identity = {
                "mode": identity_mode,
                # Stato reale validato dal gate: mai forzato.
                "state": state,
                "band": match_identity.get("band") or state,
                "match_status": match_identity.get("match_status") or state,
                "match_score": valid_match_score(match_identity.get("match_score")),
                "identity_state": match_identity.get("identity_state"),
                "product_status": match_identity.get("product_status"),
                "reliable": False,
                "would_be_reliable": True,
                "would_include_in_on": False,
                "product_uuid": None,
                "candidate_product_uuid": uuid_value,
                "canonical_name": canonical_name.strip(),
                "candidate_canonical_name": canonical_name.strip(),
                "exclusion_reason": None,
                "source": "identity_selector",
                "_selector_unit": unit_value,
                "_selector_uuid": uuid_value,
            }
            occurrences = match.get("occurrences")
            if isinstance(occurrences, list) and occurrences:
                for occurrence in occurrences:
                    if not isinstance(occurrence, dict):
                        continue
                    price = finite_float(occurrence.get("price"))
                    if price is None or price <= 0:
                        continue
                    key_raw = occurrence.get("key")
                    key = tuple(key_raw) if isinstance(key_raw, list) and key_raw else (
                        "__selector__", uuid_value, unit_value, price,
                        finite_float(occurrence.get("spend_eur")),
                    )
                    grouped.setdefault(key, []).append({
                        "spend_eur": finite_float(occurrence.get("spend_eur")) or 0,
                        "identity": dict(entry_identity),
                    })
            else:
                purchases = match.get("purchases")
                avg_price = finite_float(match.get("avg_price"))
                total_spend = finite_float(match.get("total_spend_eur"))
                if (
                    type(purchases) is not int or purchases <= 0
                    or avg_price is None or avg_price <= 0 or total_spend is None
                ):
                    continue
                key = (
                    "__selector_aggregate__", uuid_value, unit_value,
                    purchases, avg_price, total_spend,
                )
                grouped.setdefault(key, []).append({
                    "spend_eur": total_spend,
                    "rows_count": purchases,
                    "identity": dict(entry_identity),
                })
        per_source.append(grouped)
    union: dict[tuple, list[dict[str, Any]]] = {}
    for grouped in per_source:
        for key, entries in grouped.items():
            if len(entries) > len(union.get(key, [])):
                union[key] = list(entries)
    if not union:
        return {}
    # Unità dominante preview sul pool deduplicato (singolo UUID).
    unit_counts: Counter = Counter()
    for entries in union.values():
        for entry in entries:
            unit_counts[entry["identity"]["_selector_unit"]] += entry.get("rows_count", 1)
    dominant_unit = None
    if len(preview_uuids) == 1 and unit_counts:
        dominant_unit = _dominant_unit(unit_counts)
    for entries in union.values():
        for entry in entries:
            identity = entry["identity"]
            unit_value = identity.pop("_selector_unit")
            identity.pop("_selector_uuid", None)
            included = bool(
                identity_mode == "shadow"
                and len(preview_uuids) == 1
                and unit_value == dominant_unit
            )
            identity["would_include_in_on"] = included
            identity["exclusion_reason"] = (
                None if included
                else "identity_multiple_candidates"
                if len(preview_uuids) > 1 or identity_mode == "on"
                else "unit_incompatible"
            )
    return union


def _merge_selector_entries_into(
    grouped: dict[tuple, list[dict[str, Any]]],
    selector_map: dict[tuple, list[dict[str, Any]]],
) -> dict[tuple, list[dict[str, Any]]]:
    """Fonde entry selettore senza raddoppiare la stessa occorrenza."""
    for key, selector_entries in selector_map.items():
        existing = grouped.get(key, [])
        merged = list(existing)
        for index, selector_entry in enumerate(selector_entries):
            if index < len(merged):
                current_included = bool(
                    merged[index]["identity"].get("would_include_in_on")
                )
                selector_included = bool(
                    selector_entry["identity"].get("would_include_in_on")
                )
                # Il selettore decide inclusione preview/esclusione
                # dichiarata per quella occorrenza; pari esito: resta
                # l'entry già presente (punto fornitore/escluso).
                if current_included != selector_included:
                    merged[index] = selector_entry
            else:
                merged.append(selector_entry)
        grouped[key] = merged
    return grouped


def _union_identity_entries(
    sources: list[dict[str, Any]], *, identity_mode: str, unit: str | None,
) -> list[dict[str, Any]]:
    """Entry identity unite a occorrenze, overlap incluso/escluso gestito."""
    per_source: list[dict[tuple, list[dict]]] = []
    for source in sources:
        grouped: dict[tuple, list[dict]] = {}
        # Punti fornitori (inclusi economici/preview o legacy shadow).
        for block in source.get("suppliers") or []:
            for point in block.get("points") or []:
                identity = point.get("identity") if isinstance(point.get("identity"), dict) else None
                if not identity:
                    continue
                included = bool(
                    block.get("unit") == unit
                    and identity.get("would_include_in_on") is True
                    and identity_dict_reliable_shape(identity, mode=identity_mode)
                )
                entry_identity = dict(identity)
                entry_identity["would_include_in_on"] = included
                entry_identity["exclusion_reason"] = (
                    None if included else sanitized_exclusion_reason(
                        identity.get("exclusion_reason") or (
                            "unit_incompatible" if block.get("unit") != unit else None
                        ), identity.get("state"),
                    )
                )
                if not included and identity_mode == "on":
                    entry_identity["reliable"] = False
                grouped.setdefault(_point_key(point), []).append({
                    "spend_eur": finite_float(point.get("spend_eur")) or 0,
                    "identity": entry_identity,
                })
        # Esclusi: in shadow vincono sul punto legacy per la preview;
        # in on un incluso affidabile vince sull'escluso copia.
        for point in source.get("excluded_identity_points") or []:
            identity = point.get("identity") if isinstance(point.get("identity"), dict) else {}
            key = _point_key(point)
            existing = grouped.get(key, [])
            if identity_mode == "on" and any(
                entry["identity"].get("would_include_in_on") for entry in existing
            ):
                continue
            entry_identity = dict(identity)
            entry_identity["would_include_in_on"] = False
            if identity_mode == "on":
                entry_identity["reliable"] = False
            entry = {
                "spend_eur": finite_float(point.get("spend_eur")) or 0,
                "identity": entry_identity,
            }
            if identity_mode == "shadow" and existing:
                # Sostituisce la prima occorrenza legacy corrispondente.
                grouped[key] = [entry, *existing[1:]]
            else:
                grouped.setdefault(key, []).append(entry)
        per_source.append(grouped)
    union: dict[tuple, list[dict]] = {}
    for grouped in per_source:
        for key, entries in grouped.items():
            current = union.get(key, [])
            if len(entries) > len(current):
                # Preferisci varianti incluse in on / escluse preview shadow.
                merged = list(current)
                for entry in entries[len(current):]:
                    merged.append(entry)
                union[key] = merged
            elif identity_mode == "on":
                for index, entry in enumerate(entries):
                    if entry["identity"].get("would_include_in_on") and not current[index]["identity"].get("would_include_in_on"):
                        current[index] = entry
            elif identity_mode == "shadow":
                for index, entry in enumerate(entries):
                    if not entry["identity"].get("would_include_in_on") and current[index]["identity"].get("would_include_in_on"):
                        # Solo se escluso dichiarato, non semplice legacy.
                        if entry["identity"].get("exclusion_reason"):
                            current[index] = entry
    # Preview solo-alias/centrale: inclusa dal selettore anche se non è
    # un punto fornitore legacy (unità diversa dal summary legacy).
    if identity_mode == "shadow":
        union = _merge_selector_entries_into(
            union, _selector_preview_entry_map(sources, identity_mode=identity_mode)
        )
    return [entry for entries in union.values() for entry in entries]

def _filter_included_selector_excluded(
    capped: list[dict[str, Any]], sources: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Esclusi copia di occorrenze incluse in preview non sono esclusi."""
    selector_map = _selector_preview_entry_map(sources, identity_mode="shadow")
    included_counts: Counter = Counter()
    for key, entries in selector_map.items():
        included_counts[key] = sum(
            1 for entry in entries
            if entry["identity"].get("would_include_in_on")
        )
    out = []
    for point in capped:
        key = _point_key(point)
        if included_counts[key] > 0:
            included_counts[key] -= 1
            continue
        out.append(point)
    return out


def _merge_shadow_preview_into_summary(
    base: dict[str, Any], other: dict[str, Any]
) -> dict[str, Any] | None:
    """Summary legacy di una sorgente + preview solo-alias dell'altra.

    Caso solo-centrale: legacy kg (media 100) in locale e preview pz
    (media 10) solo da cache/centrale alias-only. Il summary legacy
    resta invariato; selettore, ``included_rows`` preview ed esclusi
    sono l'unione a occorrenze delle due sorgenti.
    """
    if not base.get("summary"):
        return None
    sources = [base, other]
    has_preview = bool(
        other.get("identity_matches") or other.get("matches")
        or other.get("excluded_identity_points")
    )
    if not has_preview:
        return None
    unit = (base.get("summary") or {}).get("unit")
    matches: list[dict[str, Any]] = []
    if any(source.get("identity_matches") or source.get("matches") for source in sources):
        merged_preview = _merge_selector_reports(
            base, other, identity_mode="shadow"
        )
        matches = merged_preview.get("identity_matches") or []
    entries = _union_identity_entries(sources, identity_mode="shadow", unit=unit)
    capped, meta = _union_excluded_points(sources)
    before_filter = len(capped)
    capped = _filter_included_selector_excluded(capped, sources)
    meta["excluded_points_total"] = max(
        len(capped), meta["excluded_points_total"] - (before_filter - len(capped))
    )
    meta["excluded_points_returned"] = len(capped)
    meta["excluded_points_truncated"] = meta["excluded_points_total"] > len(capped)
    preview_uuids = sorted({
        match["product_uuid"] for match in matches if match.get("product_uuid")
    })
    identity = {
        **(base.get("identity") or {}),
        **reliability_summary(entries, mode="shadow"),
        "product_uuid": preview_uuids[0] if len(preview_uuids) == 1 else None,
        "preview_product_uuids": preview_uuids,
        "canonical_name": (
            matches[0]["canonical_name"] if len(preview_uuids) == 1 and matches
            else (base.get("identity") or {}).get("canonical_name")
            or (base.get("summary") or {}).get("product")
        ),
        "comparison_unit": unit,
        "preview_comparison_unit": (
            matches[0]["unit"] if len(preview_uuids) == 1 and matches else None
        ),
        "source": "local+cache/central",
        "excluded_points_total": meta["excluded_points_total"],
        "excluded_points_truncated": meta["excluded_points_truncated"],
        "excluded_points_total_is_upper_bound": meta["excluded_points_total_is_upper_bound"],
    }
    if len(preview_uuids) > 1:
        identity["exclusion_reason"] = "identity_multiple_candidates"
        identity["label"] = "identity_multiple_candidates"
    else:
        identity.pop("exclusion_reason", None)
        identity.pop("label", None)
    return {
        **base,
        "identity": identity,
        "identity_matches": matches,
        "matches": matches,
        "excluded_identity_points": capped,
        **meta,
    }


def _merge_ask_reports(report: dict[str, Any], row_report: dict[str, Any], *, identity_mode: str) -> dict[str, Any] | None:
    """Unisce cache/centrale allo storico locale senza perdere fornitori.

    In ``on`` solo stesso UUID affidabile e stessa unità; in off/shadow
    stessa unità legacy. Media/initial/latest/best, identity ed esclusi
    sono ricalcolati dai punti deduplicati.
    """
    if identity_mode == "shadow" and bool(report.get("summary")) != bool(row_report.get("summary")):
        base, other = (
            (report, row_report) if report.get("summary") else (row_report, report)
        )
        return _merge_shadow_preview_into_summary(base, other)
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
            key = (
                supplier_occurrence_key(block.get("supplier")) or "—",
                str(block.get("unit") or "pz").lower(),
            )
            current = blocks.get(key)
            points_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
            semantic_keys: Counter = Counter()
            point_key_counts: Counter = Counter()

            def semantic_key(point: dict[str, Any]) -> tuple[Any, ...] | None:
                if not (point.get("invoice") and point.get("description")):
                    return None
                return occurrence_key({**point, "supplier": block.get("supplier") or point.get("supplier")})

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
                if identity_mode == "on" and block.get("unit") == unit:
                    point_identity = point.get("identity") if isinstance(point.get("identity"), dict) else {}
                    if not identity_dict_reliable_shape(point_identity, mode="on"):
                        continue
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

    # Identity/esclusi: unione a occorrenze, overlap incluso/escluso.
    entries = (
        _union_identity_entries([report, row_report], identity_mode=identity_mode, unit=unit)
        if identity_mode != "off" else []
    )
    capped, meta = _union_excluded_points([report, row_report])
    if identity_mode == "on":
        # Copie incluse finite nella lista esclusi non sono esclusi.
        capped = [
            point for point in capped
            if not (point.get("identity") or {}).get("would_include_in_on")
        ]
        meta["excluded_points_returned"] = len(capped)
    matches = []
    if identity_mode == "shadow":
        # Selector preview unito a occorrenze senza toccare summary legacy.
        preview_sources = [
            source for source in (report, row_report)
            if source.get("identity_matches") or source.get("matches")
        ]
        if preview_sources:
            merged_preview = _merge_selector_reports(
                preview_sources[0],
                preview_sources[1] if len(preview_sources) > 1 else {"identity_matches": [], "excluded_identity_points": []},
                identity_mode="shadow",
            )
            matches = merged_preview.get("identity_matches") or []
        before_filter = len(capped)
        capped = _filter_included_selector_excluded(capped, [report, row_report])
        meta["excluded_points_total"] = max(
            len(capped),
            meta["excluded_points_total"] - (before_filter - len(capped)),
        )
        meta["excluded_points_returned"] = len(capped)
        meta["excluded_points_truncated"] = meta["excluded_points_total"] > len(capped)
    identity = report.get("identity")
    if identity_mode != "off" and entries:
        preview_uuids = sorted({
            match["product_uuid"] for match in matches if match.get("product_uuid")
        })
        identity = {
            **(report.get("identity") or {}),
            **reliability_summary(entries, mode=identity_mode),
            "product_uuid": (
                preview_uuids[0] if identity_mode == "shadow" and len(preview_uuids) == 1
                else None if identity_mode == "shadow" and len(preview_uuids) > 1
                else canonical_uuid((report.get("identity") or {}).get("product_uuid"))
                or canonical_uuid((row_report.get("identity") or {}).get("product_uuid"))
            ),
            "canonical_name": (
                matches[0]["canonical_name"]
                if identity_mode == "shadow" and len(preview_uuids) == 1 and matches
                else (report.get("identity") or {}).get("canonical_name")
                or summary.get("product")
            ),
            "comparison_unit": unit,
            "source": "local+cache/central",
            "excluded_points_total": meta["excluded_points_total"],
            "excluded_points_truncated": meta["excluded_points_truncated"],
            "excluded_points_total_is_upper_bound": meta["excluded_points_total_is_upper_bound"],
        }
        if identity_mode == "shadow":
            identity["preview_product_uuids"] = preview_uuids
            identity["preview_comparison_unit"] = (
                matches[0]["unit"] if len(preview_uuids) == 1 and matches else None
            )
            if len(preview_uuids) > 1:
                identity["exclusion_reason"] = "identity_multiple_candidates"
                identity["label"] = "identity_multiple_candidates"
            else:
                identity.pop("exclusion_reason", None)
                identity.pop("label", None)
    return {
        **report,
        "summary": summary,
        "suppliers": supplier_blocks,
        "dates": sorted({point.get("date") for point in comparable_points if point.get("date")}),
        "units": sorted({block.get("unit") for block in supplier_blocks if block.get("unit")}),
        "identity": identity,
        "identity_matches": matches,
        "matches": matches,
        "excluded_identity_points": capped,
        **meta,
    }



def _merge_selector_reports(
    report: dict[str, Any], row_report: dict[str, Any], *, identity_mode: str = "on",
) -> dict[str, Any]:
    """Unisce selettori multi-UUID/unità a occorrenze, senza match vuoti.

    Match validi solo con UUID canonico, unità singola coerente,
    purchases intero positivo, media finita positiva, canonico non
    vuoto e gate identity stretto (confirmed/auto_high, identity_state
    confirmed, prodotto attivo; mixed/senza identity mai forzati).
    Con ``occurrences`` l'unione è a occorrenze
    (stesso report non raddoppia); senza, match identici deduplicati e
    match diversi sommati solo se non identici (limite dichiarato).
    """
    if identity_mode not in {"shadow", "on"}:
        # Mode esplicitamente assente/invalido: fail-closed, nessun
        # match economico/preview e ragione dichiarata.
        capped, meta = _union_excluded_points([report, row_report])
        entries = [{
            "spend_eur": finite_float(point.get("spend_eur")) or 0,
            "identity": {
                **(point.get("identity") or {}),
                "mode": "unknown", "reliable": False,
                "would_be_reliable": False, "would_include_in_on": False,
                "exclusion_reason": "central_identity_unverified",
            },
        } for point in capped]
        return {
            **report, "summary": None, "suppliers": [], "dates": [],
            "units": [],
            "identity": {
                **reliability_summary(entries, mode="shadow"),
                "mode": "unknown", "consumer_mode_unknown": True,
                "source": "identity_selector", "product_uuid": None,
                "preview_product_uuids": [],
                "preview_comparison_unit": None,
                "exclusion_reason": "central_identity_unverified",
                "label": "central_identity_unverified",
                "excluded_points_total": meta["excluded_points_total"],
                "excluded_points_truncated": meta["excluded_points_truncated"],
                "excluded_points_total_is_upper_bound": meta["excluded_points_total_is_upper_bound"],
                "selector_occurrences_unknown": False,
            },
            "identity_matches": [], "matches": [],
            "excluded_identity_points": capped, **meta,
        }
    mode = identity_mode
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    occurrences_unknown = False
    for source in (report, row_report):
        for match in source.get("identity_matches") or source.get("matches") or []:
            if not isinstance(match, dict):
                continue
            uuid_value = canonical_uuid(match.get("product_uuid"))
            purchases = match.get("purchases")
            avg = finite_float(match.get("avg_price"))
            spend = finite_float(match.get("total_spend_eur"))
            canonical_name = match.get("canonical_name")
            canonical_name = canonical_name.strip() if isinstance(canonical_name, str) and canonical_name.strip() else None
            units = match.get("units")
            unit_value = match.get("unit") or match.get("price_unit") or match.get("unit_label")
            if not isinstance(unit_value, str) or not unit_value.strip():
                continue
            unit_value = unit_value.strip().lower()
            if isinstance(units, list) and units:
                normalized_units = {
                    str(unit).strip().lower() for unit in units if isinstance(unit, str) and unit.strip()
                }
                if normalized_units != {unit_value}:
                    continue
            if (
                uuid_value is None or type(purchases) is not int or purchases <= 0
                or avg is None or avg <= 0 or spend is None or not canonical_name
                or not _selector_identity_ok(match, uuid_value)
            ):
                continue
            grouped.setdefault((uuid_value, unit_value), []).append(match)

    matches = []
    for (uuid_value, unit_value), source_matches in sorted(grouped.items()):
        # Unione occorrenze: massimo conteggio per chiave tra le sorgenti.
        occurrence_groups: dict[tuple, list[dict]] = {}
        has_occurrences = False
        for match in source_matches:
            occurrences = match.get("occurrences")
            if not isinstance(occurrences, list) or not occurrences:
                continue
            has_occurrences = True
            per_match: dict[tuple, list[dict]] = {}
            for occurrence in occurrences:
                if not isinstance(occurrence, dict):
                    continue
                price = finite_float(occurrence.get("price"))
                if price is None or price <= 0:
                    continue
                key_raw = occurrence.get("key")
                key = tuple(key_raw) if isinstance(key_raw, list) else (str(key_raw),)
                per_match.setdefault(key, []).append({
                    "key": list(key), "price": price,
                    "quantity": occurrence.get("quantity"),
                    "unit_price": occurrence.get("unit_price"),
                    "spend_eur": finite_float(occurrence.get("spend_eur")) or 0,
                })
            for key, values in per_match.items():
                if len(values) > len(occurrence_groups.get(key, [])):
                    occurrence_groups[key] = values
        if has_occurrences and occurrence_groups:
            occurrences = [item for values in occurrence_groups.values() for item in values]
            totals = selector_totals(occurrences)
            if not totals["purchases"] or totals["avg_price"] is None:
                continue
        else:
            # Senza occorrenze: identici deduplicati, diversi sommati.
            unique: list[dict] = []
            seen_signatures = set()
            for match in source_matches:
                signature = (
                    match.get("purchases"), finite_float(match.get("avg_price")),
                    finite_float(match.get("total_spend_eur")),
                    match.get("canonical_name"),
                )
                if signature in seen_signatures:
                    continue
                seen_signatures.add(signature)
                unique.append(match)
            if len(unique) > 1:
                occurrences_unknown = True
            purchases = sum(match["purchases"] for match in unique)
            avg = round(
                sum(finite_float(match["avg_price"]) * match["purchases"] for match in unique) / purchases,
                4,
            ) if purchases else None
            if not purchases or avg is None:
                continue
            totals = {
                "purchases": purchases,
                "observations": purchases,
                "avg_price": avg,
                "total_spend_eur": round(sum(finite_float(match["total_spend_eur"]) or 0 for match in unique), 2),
                "absolute_spend_eur": round(sum(abs(finite_float(match["total_spend_eur"]) or 0) for match in unique), 2),
            }
            occurrences = []
        first = source_matches[0]
        identity = dict(first.get("identity") or {})
        label = (
            "identity_multiple_candidates"
            if len({uuid for uuid, _unit in grouped}) > 1 or mode == "on"
            else "identity_preview"
        )
        identity["label"] = label
        identity["exclusion_reason"] = (
            "identity_multiple_candidates" if label == "identity_multiple_candidates" else None
        )
        identity["would_be_reliable"] = True
        identity["would_include_in_on"] = label == "identity_preview"
        matches.append({
            "canonical_name": first.get("canonical_name"),
            "canonical_names": [first.get("canonical_name")],
            **totals,
            "unit": unit_value,
            "price_unit": unit_value,
            "units": [unit_value],
            "unit_label": unit_value,
            "product_uuid": uuid_value,
            "identity": identity,
            "exclusion_reason": identity["exclusion_reason"],
            "label": label,
            "occurrences": occurrences,
        })
    capped, meta = _union_excluded_points([report, row_report])
    if mode == "shadow":
        before_filter = len(capped)
        capped = _filter_included_selector_excluded(capped, [report, row_report])
        meta["excluded_points_total"] = max(
            len(capped),
            meta["excluded_points_total"] - (before_filter - len(capped)),
        )
        meta["excluded_points_returned"] = len(capped)
        meta["excluded_points_truncated"] = meta["excluded_points_total"] > len(capped)
    # included_rows dal selettore preview (solo-alias inclusa), esclusi
    # dichiarati a parte: stessa occorrenza mai contata due volte.
    entry_map: dict[tuple, list[dict[str, Any]]] = {}
    for point in capped:
        entry_map.setdefault(_point_key(point), []).append({
            "spend_eur": finite_float(point.get("spend_eur")) or 0,
            "identity": {
                **(point.get("identity") or {}),
                "would_include_in_on": False,
            },
        })
    entry_map = _merge_selector_entries_into(
        entry_map,
        _selector_preview_entry_map([report, row_report], identity_mode=mode),
    )
    entries = [entry for values in entry_map.values() for entry in values]
    selector_uuids = sorted({uuid for uuid, _unit in grouped})
    # Singolo UUID, più unità: preview unit dominante per purchases
    # (tie unità asc dichiarato), non la prima unità alfabetica.
    preview_unit_counts: Counter = Counter()
    if len(selector_uuids) == 1:
        for match in matches:
            preview_unit_counts[match["unit"]] += match["purchases"]
    preview_unit = _dominant_unit(preview_unit_counts)
    if mode == "shadow" and len(selector_uuids) == 1 and preview_unit:
        # Come report: singolo UUID preview solo unità dominante.
        matches = [match for match in matches if match["unit"] == preview_unit]
    identity = {
        **(report.get("identity") or {}),
        **reliability_summary(entries, mode=mode),
        "source": "identity_selector",
        "product_uuid": (
            selector_uuids[0] if mode == "shadow" and len(selector_uuids) == 1 else None
        ),
        "preview_product_uuids": selector_uuids if mode == "shadow" else [],
        "preview_comparison_unit": (
            preview_unit if mode == "shadow" and len(selector_uuids) == 1 else None
        ),
        "preview_unit_tie_break": UNIT_TIE_BREAK,
        "preview_unit_counts": dict(sorted(preview_unit_counts.items())),
        "exclusion_reason": "identity_multiple_candidates" if len(selector_uuids) > 1 or mode == "on" else None,
        "label": "identity_multiple_candidates" if len(selector_uuids) > 1 or mode == "on" else "identity_preview",
        "excluded_points_total": meta["excluded_points_total"],
        "excluded_points_truncated": meta["excluded_points_truncated"],
        "excluded_points_total_is_upper_bound": meta["excluded_points_total_is_upper_bound"],
        "selector_occurrences_unknown": occurrences_unknown,
    }
    return {
        **report,
        "summary": None if mode == "on" else report.get("summary"),
        "suppliers": [] if mode == "on" else report.get("suppliers") or [],
        "dates": [] if mode == "on" else report.get("dates") or [],
        "units": [] if mode == "on" else report.get("units") or [],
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
        identity_mode = get_product_identity_mode(db)
        # Candidati locali: UUID usabili per alias-only cache/centrale e
        # UUID provisional/legacy che bloccano contratti autodichiarati.
        identity_candidates: list[dict[str, Any]] = []
        if identity_mode != "off":
            try:
                identity_candidates = identity_search_candidates(db, search_query, limit=100)
            except Exception:
                identity_candidates = []
        candidate_uuids = {
            candidate["product_uuid"] for candidate in identity_candidates
            if candidate.get("product_uuid")
            and candidate.get("identity_state") == "confirmed"
            and candidate.get("product_status") == "active"
        }
        candidate_names = {
            normalize_text(candidate.get("canonical_name") or "")
            for candidate in identity_candidates
            if candidate.get("product_uuid") in candidate_uuids
        } - {""}
        candidate_codes = {
            str(candidate.get("supplier_code_normalized") or candidate.get("supplier_code") or "").strip().upper()
            for candidate in identity_candidates
            if candidate.get("product_uuid") in candidate_uuids
        } - {""}
        unusable_candidate_states = {
            candidate["product_uuid"]: candidate.get("identity_state")
            for candidate in identity_candidates
            if candidate.get("product_uuid") and candidate.get("product_uuid") not in candidate_uuids
        }

        def block_unusable_contract(row: dict[str, Any]) -> dict[str, Any]:
            slim = _slim_identity(row, identity_mode=identity_mode)
            declared = slim.get("product_uuid") or slim.get("candidate_product_uuid")
            if declared in unusable_candidate_states:
                state = unusable_candidate_states[declared]
                row = {**row, "product_identity": None, "identity": {
                    "state": state if state in {"provisional", "legacy"} else "unknown",
                    "identity_state": state,
                    "exclusion_reason": identity_state_reason(state),
                }}
            return row

        def filter_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return _filter_product_rows(
                rows, product_needle, identity_mode=identity_mode,
                candidate_uuids=candidate_uuids, candidate_names=candidate_names,
                candidate_codes=candidate_codes,
            )

        # 1) Archivio locale (FTS/ILIKE) su tutto l'indice. La provenienza
        # autorevole è assegnata qui dal codice, mai dal payload.
        all_rows = [
            mark_local_authoritative(row)
            for row in invoice_search(db, search_query, role_name=role_name, limit=None)
        ]
        # Dedupe a occorrenze: N linee identiche locali assorbono N copie
        # cache/centrale, la (N+1)-esima resta come linea distinta.
        seen_keys: Counter = Counter(_row_key(r) for r in all_rows)

        # 2) Sempre unisci la cache PC, con tetto dichiarato.
        cached_page = cached_row_search(db, search_query, limit=ASK_CACHE_LIMIT)
        cached_items = cached_page.get("items") if isinstance(cached_page, dict) else cached_page
        external_preview_rows: list[dict[str, Any]] = []
        if identity_mode == "shadow" and isinstance(cached_page, dict):
            external_preview_rows.extend(
                {**block_unusable_contract(_map_cache_item(item, source="sqlite-cache")), "preview_only": True}
                for item in cached_page.get("identity_preview_results") or []
            )
        cache_total = cached_page.get("total") if isinstance(cached_page, dict) else None
        cache_truncated = bool(isinstance(cache_total, int) and cache_total > len(cached_items or []))
        for item in cached_items or []:
            mapped = block_unusable_contract(_map_cache_item(item, source="sqlite-cache"))
            key = _row_key(mapped)
            if seen_keys[key] > 0:
                seen_keys[key] -= 1
                continue
            all_rows.append(mapped)

        # 3) Se ancora vuoto dopo il filtro prodotto: stessa fonte delle Liste → Supabase.
        sources = {"local", "sqlite-cache"}
        central_error = None
        central_truncated = False
        filtered = filter_rows(all_rows)
        # Anche con qualche riga locale: se la cache PC non è verificata completa, integra dalla centrale
        # (altrimenti un prodotto presente solo su Supabase risulta con 1 fornitore o nessuno).
        if central_configured() and (not filtered or _cache_complete(db) is not True):
            try:
                central = await asyncio.wait_for(central_invoice_search(search_query, limit=500), timeout=25)
            except Exception as exc:  # noqa: BLE001
                central = {"items": [], "message": str(exc) or exc.__class__.__name__}
            if central.get("message") and not central.get("items"):
                central_error = str(central["message"])
            # Perimetro centrale parziale dichiarato dalla ricerca stessa:
            # va propagato alla verifica, non perso per strada.
            central_truncated = bool(central.get("fetched_truncated") or central.get("truncated"))
            central_seen: Counter = Counter(_row_key(r) for r in all_rows)
            if identity_mode == "shadow":
                external_preview_rows.extend(
                    {**block_unusable_contract(_map_cache_item(item, source="supabase")), "preview_only": True}
                    for item in central.get("identity_preview_results") or []
                )
            for item in central.get("items") or []:
                mapped = block_unusable_contract(_map_cache_item(item, source="supabase"))
                key = _row_key(mapped)
                if central_seen[key] > 0:
                    central_seen[key] -= 1
                    continue
                all_rows.append(mapped)
                sources.add("supabase")
            filtered = filter_rows(all_rows)
        all_rows = filtered
        if identity_mode == "shadow":
            # Righe solo-alias cache/centrale: preview, fuori dai numeri legacy.
            for row in all_rows:
                if not row_matches_product_query(str(row.get("description") or ""), product_needle):
                    row["preview_only"] = True
        # Preview shadow: righe trovabili solo tramite alias/codice entrano
        # solo nella preview would_include, mai in righe/summary legacy.
        preview_rows: list[dict[str, Any]] = []
        preview_meta: dict[str, Any] = {}
        if identity_mode == "shadow":
            try:
                preview_rows, preview_meta = identity_preview_rows(db, search_query, role_name=role_name)
            except Exception:
                preview_rows, preview_meta = [], {}
            preview_rows = [
                *[mark_local_authoritative({**row, "preview_only": True}) for row in preview_rows],
                *external_preview_rows,
            ]
            known_counts: Counter = Counter(_row_key(row) for row in all_rows)
            deduped_preview = []
            for row in preview_rows:
                key = _row_key(row)
                if known_counts[key] > 0:
                    known_counts[key] -= 1
                    continue
                deduped_preview.append(row)
            preview_rows = deduped_preview
        # Reliable economico solo in on. In shadow confirmed/cache-on sono
        # would-be dichiarati, ma restano unverified per i numeri economici.
        legacy_rows = [row for row in all_rows if not row.get("preview_only")]
        reliable_rows = [
            row for row in all_rows
            if _row_identity_reliable(row, identity_mode=identity_mode)
        ]
        reliable_ids = {id(row) for row in reliable_rows}
        unverified_rows = [row for row in legacy_rows if id(row) not in reliable_ids]
        identity_rows = _dedupe_rows_occurrences([*all_rows, *preview_rows])
        would_be_rows = [
            row for row in identity_rows
            if _row_declared_identity(row, identity_mode=identity_mode).get("would_be_reliable")
        ]
        would_include_rows = [
            row for row in identity_rows
            if _row_declared_identity(row, identity_mode=identity_mode).get("would_include_in_on")
        ]
        rows = _diversify_by_supplier(all_rows, supplier_key="supplier", limit=ASK_ROW_LIMIT)
        suppliers = supplier_breakdown_normalized(
            reliable_rows if identity_mode == "on" else legacy_rows, supplier_key="supplier"
        )
        suppliers_all = supplier_breakdown_normalized(legacy_rows, supplier_key="supplier")
        suppliers_reliable = supplier_breakdown_normalized(reliable_rows, supplier_key="supplier")
        suppliers_unverified = supplier_breakdown_normalized(unverified_rows, supplier_key="supplier")

        report = None
        # Per OGNI prodotto trovato: confronta i fornitori su tutto il match set
        # (locale + cache + centrale), non solo per «chi vende meglio» / bomboloni.
        wants_compare = bool(product_needle) and (
            bool(all_rows or preview_rows)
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
            elif identity_mode == "shadow" and report and row_report:
                # Unione summary legacy + preview solo-alias/centrale:
                # anche se una sorgente ha solo preview (summary None)
                # o solo legacy, selettore/included_rows non si perdono.
                merged_shadow = _merge_ask_reports(
                    report, row_report, identity_mode="shadow"
                )
                if merged_shadow is not None:
                    report = merged_shadow
                elif (
                    not report.get("summary") and not row_report.get("summary")
                    and (report.get("identity_matches") or row_report.get("identity_matches"))
                ):
                    report = _merge_selector_reports(report, row_report, identity_mode="shadow")
                elif row_report.get("summary") and (
                    report.get("identity_matches") or report.get("matches")
                    or report.get("excluded_identity_points")
                ):
                    # Unità legacy diverse: summary dalle righe unite,
                    # preview/esclusi locali uniti senza fonderli.
                    report = _merge_shadow_preview_into_summary(
                        row_report, report
                    ) or row_report
                elif row_report.get("summary") and not report.get("summary"):
                    report = row_report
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
            "invoice_summary": invoice_search_summary(reliable_rows if identity_mode == "on" else legacy_rows),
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
                "preview_only_rows": len(preview_rows) + sum(1 for row in all_rows if row.get("preview_only")),
                "preview_meta": preview_meta,
            },
            "cache_total": cache_total,
            "cache_limit": ASK_CACHE_LIMIT,
            "cache_loaded": len(cached_items or []),
            "cache_truncated": cache_truncated,
            "central_truncated": central_truncated,
            "match_total": len(reliable_rows) if identity_mode == "on" else len(legacy_rows),
            "match_total_all": len(legacy_rows),
            "suppliers": suppliers,
            "suppliers_unverified": suppliers_unverified,
            "supplier_count": len(suppliers),
            "supplier_count_all": len(suppliers_all),
            "supplier_count_reliable": len(suppliers_reliable),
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
    if context.get("cache_truncated"):
        # Perimetro parziale: i numeri sono calcolati solo sulle righe
        # caricate. Senza questo avviso la verifica dava ok e la risposta
        # usciva con confidenza alta su dati incompleti.
        cache_total = context.get("cache_total")
        cache_loaded = context.get("cache_loaded")
        if isinstance(cache_total, int) and isinstance(cache_loaded, int):
            warnings.append(
                f"Perimetro parziale: la cache del PC ha {cache_total} corrispondenze ma ne sono state "
                f"caricate {cache_loaded} (limite {context.get('cache_limit') or ASK_CACHE_LIMIT}): "
                "i numeri possono essere incompleti."
            )
        else:
            warnings.append("Perimetro parziale: la cache del PC non è stata caricata per intero, i numeri possono essere incompleti.")
    if context.get("central_truncated"):
        warnings.append("Perimetro parziale: la ricerca nell'archivio centrale è stata troncata, i numeri possono essere incompleti.")
    identity = hist.get("identity") or {}
    mode = identity.get("mode") or (context.get("identity_totals") or {}).get("mode")
    excluded_total = hist.get("excluded_points_total") or identity.get("excluded_points_total") or 0
    if mode == "on" and excluded_total:
        warnings.append(
            f"{excluded_total} righe escluse dai numeri affidabili per identità non confermata, "
            "suggerita, provisional/legacy, altro prodotto o unità incompatibile."
        )
    if mode == "shadow":
        warnings.append(
            "Modalità shadow: numeri economici legacy; would_be/would_include è solo preview non applicata."
        )
    matches = hist.get("identity_matches") or hist.get("matches") or []
    if len({match.get("product_uuid") for match in matches if match.get("product_uuid")}) > 1:
        warnings.append("Più varianti affidabili/preview: scegliere la variante, non mediare UUID o unità diverse.")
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
            # Anche il percorso «fattura più alta» rispetta la verifica:
            # con avvisi (es. perimetro parziale) la confidenza scende.
            "confidence": "high" if verification.get("ok", True) else "medium",
        }

    summary = context.get("invoice_summary") or {}
    rows = context.get("invoice_rows") or []
    reviews = context.get("reviews") or []
    hist = context.get("historical_product") or {}
    hist_summary = hist.get("summary") if isinstance(hist, dict) else None
    product_label = context.get("product_query") or (hist_summary or {}).get("product") or "il prodotto richiesto"

    hist_matches = hist.get("identity_matches") or hist.get("matches") or []
    hist_identity = hist.get("identity") or {}
    if (
        len({m.get("product_uuid") for m in hist_matches if m.get("product_uuid")}) > 1
        and not hist_summary
    ):
        variants = "; ".join(
            f"{m.get('canonical_name') or product_label} "
            f"(media € {float(m.get('avg_price') or 0):.4f}/{m.get('unit') or m.get('price_unit') or 'pz'}, "
            f"{m.get('purchases') or 0} acquisti)"
            for m in hist_matches[:8]
        )
        shadow_note = (
            " È una preview shadow non applicata: i numeri legacy restano quelli economici."
            if hist_identity.get("mode") == "shadow" else ""
        )
        return {
            "answer": (
                f"Per {product_label} ci sono più varianti affidabili: {variants}. "
                f"Scegli la variante prima del confronto; non medio UUID o unità diverse.{shadow_note}"
            ),
            "facts": [f"{len(hist_matches)} varianti da scegliere"],
            "confidence": "high" if verification.get("ok", True) else "medium",
        }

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
        if hist_identity.get("mode") == "shadow":
            others_text += (
                " Numeri legacy shadow: la preview identità would_include non è applicata"
                + (
                    " e contiene più varianti da scegliere."
                    if len({m.get("product_uuid") for m in hist_matches if m.get("product_uuid")}) > 1
                    else "."
                )
            )
        elif hist.get("excluded_points_total"):
            others_text += (
                f" {hist['excluded_points_total']} righe escluse dai numeri affidabili "
                "per identità/unità non confermata."
            )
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
        "Prezzi solo su unità confrontabili: mai mediare unità diverse. "
        "Identità prodotti: in mode=on sono economici solo identity.reliable=true e i punti inclusi; "
        "esclusi, unverified, suggested, provisional, legacy, archived, conflict, rejected, "
        "altro prodotto e identity_multiple_candidates non entrano nei confronti economici, "
        "citali solo come esclusi se presenti. "
        "In mode=shadow would_be_reliable/would_include_in_on e identity_matches sono preview "
        "non applicata: i numeri economici restano summary/suppliers legacy. "
        "Se identity_matches contiene più product_uuid o unità, chiedi di scegliere la variante "
        "e non mediare UUID/unità. "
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
        "central_truncated": context.get("central_truncated", False),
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
            # Il modello non può dichiarare «high» quando la verifica ha
            # avvisi (es. perimetro parziale): tetto a medium.
            "confidence": "medium" if structured.get("confidence") == "high" and not verification.get("ok", True) else structured.get("confidence", "medium"),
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
