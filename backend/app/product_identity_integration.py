"""Uso dell'identità prodotto nelle viste quotidiane (Fase 1, PR 4).

Semantica del feature flag, uguale in ricerca/catalogo/report/ordini:

- ``off``: comportamento legacy. Le risposte possono dichiarare solo
  ``identity.mode="off"``; nessun filtro, raggruppamento, ordinamento o
  numero economico dipende dalle nuove tabelle identità.
- ``shadow``: le risposte dichiarano stato/affidabilità prevista ed eventuali
  righe che *verrebbero* escluse in ``on``, ma risultati, raggruppamenti e
  numeri economici restano quelli legacy.
- ``on``: ricerca e catalogo possono usare alias/codici; i confronti
  economici usano solo abbinamenti ``confirmed``/``auto_high`` verso un
  prodotto attivo con ``identity_state=confirmed`` (o risolto dal successore
  di un prodotto fuso). Identità ``provisional``/``legacy`` o comunque non
  confermata, suggeriti, ignoti, conflitti e rifiuti sono esclusi dal
  riepilogo principale e sempre dichiarati con righe e spesa. Le varianti
  restano prodotti distinti.

Trust boundary: un payload cache/centrale non può autodichiararsi locale
(``source``/``identity_source``/``identity.source`` sono solo dati). La
provenienza locale autorevole è assegnata dal codice che legge il DB locale
tramite :func:`mark_local_authoritative`; tutto il resto entra nei numeri
solo con un contratto ``product-identity-v1`` validato.

Il modulo è volutamente di sola lettura, salvo le funzioni esplicite di
configurazione/monitoraggio stabile chiamate dagli endpoint esistenti sotto
il lock identità condiviso.
"""
from __future__ import annotations

import json
import math
import uuid as uuid_module
from collections import Counter, defaultdict, deque
from datetime import UTC, date, datetime
from functools import lru_cache
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session

from .db_migrations import normalize_supplier_code
from .models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    ProductTracking,
    Supplier,
)
from .normalization import like_contains_pattern, normalize_text
from .product_identity import get_product_identity_mode, resolve_active_product

RELIABLE_MATCH_STATUSES = {"confirmed", "auto_high"}
SUGGESTED_MATCH_STATUSES = {"suggested"}
CENTRAL_IDENTITY_CONTRACT_VERSION = "product-identity-v1"
EXCLUDED_POINTS_LIMIT = 500
_IDENTITY_BATCH_SIZE = 500


def canonical_uuid(value: Any) -> str | None:
    """UUID solo in forma canonica minuscola, senza spazi o varianti."""
    if not isinstance(value, str) or value != value.strip():
        return None
    try:
        parsed = uuid_module.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None
    if parsed.int == 0:
        return None
    return value if str(parsed) == value else None


CANONICAL_NAMES_LIMIT = 50


def sanitize_canonical_names(
    value: Any, fallback: Any = None, *, limit: int = CANONICAL_NAMES_LIMIT,
) -> list[str]:
    """``canonical_names`` sempre ``list[str]`` pulita e cappata.

    Shape reale centrale/cache può portare stringa singola, dict, numeri
    o ``None``: una stringa è un nome (mai iterata per carattere), gli
    altri tipi non-stringa sono scartati. Dedupe preservando l'ordine,
    fallback in testa se valido.
    """
    names: list[str] = []

    def add(candidate: Any) -> None:
        if isinstance(candidate, str):
            cleaned = candidate.strip()
            if cleaned and cleaned not in names and len(names) < max(0, limit):
                names.append(cleaned)

    add(fallback)
    if isinstance(value, str):
        add(value)
    elif isinstance(value, (list, tuple)):
        for candidate in value:
            add(candidate)
    return names


def finite_float(value: Any) -> float | None:
    """Numero finito da JSON/DB: bool, inf e nan non sono prezzi/spese."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(Decimal(str(value)))
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def finite_decimal(value: Any) -> Decimal:
    number = finite_float(value)
    return Decimal(str(number)) if number is not None else Decimal("0")


class LocalAuthoritativeRow(dict):
    """Riga letta dal DB locale, marcata dal codice (mai da un payload).

    È un ``dict`` normale per JSON/UI, ma il tipo non è producibile da
    ``json.loads`` di cache/centrale: un payload che dichiara
    ``source="local"`` resta un dict semplice e non è autorevole.
    """


def mark_local_authoritative(row: dict[str, Any]) -> LocalAuthoritativeRow:
    """Assegna la provenienza locale; chiamare solo su righe da DB locale."""
    if isinstance(row, LocalAuthoritativeRow):
        return row
    return LocalAuthoritativeRow(row)


def is_local_authoritative_row(row: Any) -> bool:
    return isinstance(row, LocalAuthoritativeRow)


# Stati/ragioni noti: valori fuori insieme sono sanitizzati, mai propagati.
KNOWN_IDENTITY_STATES = {
    "confirmed", "auto_high", "suggested", "conflict", "rejected",
    "legacy_unknown", "archived", "unknown", "provisional", "legacy",
    "mixed", "identity_multiple_candidates", "superseded", "expired",
    "future", "unmatched",
}
KNOWN_EXCLUSION_REASONS = {
    "identity_suggested", "identity_conflict", "identity_rejected",
    "identity_legacy_unknown", "identity_archived", "identity_unknown",
    "identity_provisional", "identity_legacy_not_confirmed", "identity_unconfirmed",
    "identity_multiple_candidates", "identity_other_product",
    "central_identity_unverified", "invalid_price", "unit_incompatible",
}
UNCONFIRMED_IDENTITY_STATES = {"provisional", "legacy"}


def identity_state_reason(state: Any) -> str:
    return {
        "suggested": "identity_suggested",
        "conflict": "identity_conflict",
        "rejected": "identity_rejected",
        "legacy_unknown": "identity_legacy_unknown",
        "archived": "identity_archived",
        "provisional": "identity_provisional",
        "legacy": "identity_legacy_not_confirmed",
        "identity_multiple_candidates": "identity_multiple_candidates",
    }.get(str(state or ""), "identity_unknown")


def sanitized_exclusion_reason(reason: Any, state: Any = None) -> str:
    if isinstance(reason, str) and reason in KNOWN_EXCLUSION_REASONS:
        return reason
    return identity_state_reason(state)


def valid_match_score(value: Any) -> float | None:
    """Score solo numerico JSON/DB in [0,1]: stringhe/bool non sono score."""
    if value is None or isinstance(value, bool) or isinstance(value, str):
        return None
    number = finite_float(value)
    if number is None or not 0 <= number <= 1:
        return None
    return round(number, 4)


def identity_product_usable(product: Any) -> bool:
    """Prodotto economicamente usabile: attivo, UUID canonico, confermato.

    Semantica unica report/ricerca/Ask/centrale: ``identity_state``
    provisional/legacy (o assente/diverso da ``confirmed``) e nome canonico
    vuoto non sono mai affidabili finché l'identità non è confermata.
    """
    if product is None:
        return False
    name = getattr(product, "nome_canonico", None)
    if name is None:
        name = getattr(product, "canonical_name", None)
    return bool(
        getattr(product, "status", None) == "active"
        and getattr(product, "identity_state", None) == "confirmed"
        and canonical_uuid(getattr(product, "uuid", None)) is not None
        and isinstance(name, str) and bool(name.strip())
    )


def identity_dict_reliable_shape(identity: Any, *, mode: str) -> bool:
    """Forma stretta di un dict identità già prodotto/validato localmente.

    Usata da ``reliability_summary`` e dai merge Ask: un dict con stato
    affidabile ma ``identity_state`` provisional/legacy/assente, prodotto
    non attivo, canonico vuoto, UUID bogus/diverso dal candidato, banda o
    match incoerenti, score stringa o flag ``reliable`` incoerente col
    modo consumatore non è incluso.
    """
    if not isinstance(identity, dict) or mode not in {"shadow", "on"}:
        return False
    state = identity.get("state")
    if state not in RELIABLE_MATCH_STATUSES:
        return False
    if identity.get("match_status", state) != state:
        return False
    if identity.get("band", state) != state:
        return False
    if identity.get("identity_state") != "confirmed":
        return False
    if identity.get("product_status") != "active":
        return False
    canonical = identity.get("canonical_name") or identity.get("candidate_canonical_name")
    if not isinstance(canonical, str) or not canonical.strip():
        return False
    product_uuid = canonical_uuid(identity.get("product_uuid"))
    candidate_uuid = canonical_uuid(identity.get("candidate_product_uuid"))
    if identity.get("candidate_product_uuid") is not None and candidate_uuid is None:
        return False
    if identity.get("product_uuid") is not None and product_uuid is None:
        return False
    if product_uuid is not None and candidate_uuid is not None and product_uuid != candidate_uuid:
        return False
    if mode == "on":
        if product_uuid is None or identity.get("reliable") is not True:
            return False
    else:
        if product_uuid is None and candidate_uuid is None:
            return False
        if identity.get("reliable") not in (False, None):
            return False
        if identity.get("would_be_reliable") is not True:
            return False
    if identity.get("would_include_in_on") is not True:
        return False
    if "applied" in identity and identity.get("applied") is not (mode == "on"):
        return False
    if "would_be_reliable" in identity and identity.get("would_be_reliable") is not True:
        return False
    if identity.get("exclusion_reason") is not None:
        return False
    score = identity.get("match_score")
    if score is not None and valid_match_score(score) is None:
        return False
    return True


# Forme societarie: stessa semantica di ``supplier_match_key`` in
# supplier_orders (che delega qui), per evitare l'import circolare
# (supplier_orders importa questo modulo). Le sequenze puntate
# («S.R.L.» -> s r l) valgono solo come sequenza e solo come suffisso:
# un token legale a inizio/interno nome è parte del marchio («SRL Rossi»,
# «Rossi SRL Alimentari») e non viene rimosso.
_LEGAL_TOKEN_SEQUENCES = (
    ("societa", "cooperativa", "sociale"),
    ("s", "c", "a", "r", "l"),
    ("societa", "cooperativa"),
    ("cooperativa", "sociale"),
    ("s", "a", "p", "a"),
    ("s", "r", "l", "s"),
    ("s", "a", "r", "l"),
    ("g", "m", "b", "h"),
    ("coop", "soc"),
    ("soc", "coop"),
    ("s", "r", "l"),
    ("s", "p", "a"),
    ("s", "a", "s"),
    ("s", "n", "c"),
    ("s", "s"),
)
_LEGAL_TOKENS = {
    "srl", "spa", "sas", "snc", "srls", "sapa", "scarl", "ss",
    "unipersonale", "cooperativa",
    # Forme estere frequenti in fattura: solo come suffisso finale.
    "gmbh", "sarl", "eurl", "bv", "nv", "ltd", "limited", "inc",
    "llc", "plc", "oy", "ab", "sa", "sl", "slu",
}


def _legal_suffix_length(tokens: list[str]) -> int:
    """Lunghezza del suffisso legale finale (0 se assente/solo nome)."""
    for sequence in _LEGAL_TOKEN_SEQUENCES:
        size = len(sequence)
        if len(tokens) > size and tuple(tokens[-size:]) == sequence:
            return size
    if len(tokens) > 1 and tokens[-1] in _LEGAL_TOKENS:
        return 1
    return 0


@lru_cache(maxsize=4096)
def _supplier_occurrence_key_cached(name: str) -> str:
    # ß/ẞ: normalize_text la scarterebbe («Weiß» -> «wei»); la forma
    # tedesca equivale a «ss» per dedupe/conteggi fornitore.
    folded = name.replace("ß", "ss").replace("ẞ", "ss")
    normalized = normalize_text(folded)
    tokens = normalized.split()
    if len(tokens) <= 1:
        return normalized
    removed_legal = False
    while len(tokens) > 1:
        size = _legal_suffix_length(tokens)
        if size:
            removed_legal = True
            tokens = tokens[:-size]
            continue
        # «Rossi e C. S.n.c.» / «Rossi & C. SNC»: dopo la forma legale
        # resta «e c»/«c», parte della ragione sociale, non del marchio.
        if removed_legal and len(tokens) > 2 and tokens[-2:] == ["e", "c"]:
            tokens = tokens[:-2]
            continue
        if removed_legal and len(tokens) > 1 and tokens[-1] == "c":
            tokens = tokens[:-1]
            continue
        # «Rossi S.a.s. & C.»: la C segue la forma legale.
        if (
            not removed_legal and len(tokens) > 2 and tokens[-1] == "c"
            and _legal_suffix_length(tokens[:-1])
        ):
            removed_legal = True
            tokens = tokens[:-1]
            continue
        break
    return " ".join(tokens) or normalized


def supplier_occurrence_key(name: Any) -> str:
    """Chiave fornitore senza forma societaria (S.R.L./SRL/S.p.A. uguali).

    Usata da occorrenze, conteggi fornitori e diversificazione: la stessa
    riga locale/cache/centrale con forma legale diversa è una sola
    occorrenza e un solo fornitore. Se il nome è solo forma legale, la
    chiave resta il nome normalizzato (mai vuota per nomi non vuoti).
    """
    return _supplier_occurrence_key_cached(str(name or ""))


def supplier_breakdown_normalized(
    records: Iterable[dict[str, Any]], *, supplier_key: str = "supplier"
) -> list[dict[str, Any]]:
    """Conteggio fornitori unendo varianti di forma societaria.

    Il nome esposto è la prima forma incontrata; le righe si sommano.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for record in records:
        raw = str(record.get(supplier_key) or "—")
        key = supplier_occurrence_key(raw) or "—"
        item = grouped.setdefault(key, {"supplier": raw, "rows": 0})
        item["rows"] += 1
    return sorted(
        grouped.values(), key=lambda item: (-item["rows"], item["supplier"].lower())
    )


def diversify_by_supplier_normalized(
    records: list[dict[str, Any]], *, supplier_key: str = "supplier",
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Interleave per fornitore (forma legale unita) in O(n)."""
    buckets: dict[str, deque] = {}
    order: list[str] = []
    for record in records:
        key = supplier_occurrence_key(record.get(supplier_key)) or "—"
        if key not in buckets:
            buckets[key] = deque()
            order.append(key)
        buckets[key].append(record)
    out: list[dict[str, Any]] = []
    remaining = len(records)
    while remaining and (limit is None or len(out) < limit):
        for key in order:
            bucket = buckets[key]
            if not bucket:
                continue
            out.append(bucket.popleft())
            remaining -= 1
            if limit is not None and len(out) >= limit:
                break
    return out


def occurrence_key(point: dict[str, Any]) -> tuple[Any, ...]:
    """Chiave semantica di occorrenza per dedupe locale/cache/centrale.

    Ignora ``source``/``row_id`` (diversi per copia) e i campi che i
    produttori rappresentano in modo diverso (prezzo normalizzato/config,
    codice presente solo da un lato). Usa fornitore (senza forma legale
    suffisso), fattura, data, descrizione, spesa, quantità originale e
    prezzo unitario originale: 2×5 e 1×10 con la stessa spesa sono
    occorrenze distinte (media diversa), non una copia da collassare.
    ``original_quantity``/``quantity_raw`` vincono sulla quantità
    comparabile convertita; senza prezzo unitario esplicito si usa
    ``price`` (punto report/selettore) così anche lì qty/prezzo
    distinguono. Linee identiche distinte si gestiscono contando le
    occorrenze, non collassandole.
    """
    def _first(keys: tuple[str, ...]) -> float | None:
        for key in keys:
            if point.get(key) is not None:
                value = finite_float(point.get(key))
                return round(value, 6) if value is not None else None
        return None

    spend = _first(("spend_eur", "row_total", "line_total", "totale_riga"))
    quantity = _first((
        "original_quantity", "quantity_raw", "quantity", "quantita",
    ))
    unit_price = _first((
        "unit_price", "prezzo_unitario", "original_unit_price", "price",
    ))
    return (
        supplier_occurrence_key(point.get("supplier") or point.get("supplier_name") or ""),
        normalize_text(str(point.get("invoice") or point.get("invoice_number") or "")),
        str(point.get("date") or point.get("invoice_date") or "")[:10],
        normalize_text(str(point.get("description") or point.get("original_description") or "")),
        spend,
        quantity,
        unit_price,
    )


def cap_excluded_points(
    points: list[dict[str, Any]], *, limit: int = EXCLUDED_POINTS_LIMIT
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Cap di presentazione degli esclusi; i totali restano dichiarati a parte."""
    capped = list(points[: max(0, limit)])
    return capped, {
        "excluded_points_total": len(points),
        "excluded_points_returned": len(capped),
        "excluded_points_truncated": len(points) > len(capped),
        "excluded_points_limit": max(0, limit),
    }


def selector_totals(entries: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Totali selettore coerenti: osservazioni, media prezzo e spesa."""
    rows = []
    prices: list[float] = []
    spend = Decimal("0")
    absolute = Decimal("0")
    for entry in entries:
        price = entry.get("price")
        if price is None:
            price = entry.get("_price")
        price_value = finite_float(price)
        if price_value is None or price_value <= 0:
            continue  # selettore: solo osservazioni con prezzo valido
        rows.append(entry)
        prices.append(price_value)
        raw_spend = entry.get("spend_eur")
        if raw_spend is None:
            raw_spend = entry.get("row_total")
        if raw_spend is None:
            raw_spend = entry.get("line_total")
        spend_value = finite_decimal(raw_spend)
        spend += spend_value
        absolute += abs(spend_value)
    return {
        "purchases": len(rows),
        "observations": len(rows),
        "avg_price": round(sum(prices) / len(prices), 4) if prices else None,
        "total_spend_eur": _money(spend),
        "absolute_spend_eur": _money(absolute),
    }

_MODE_SEMANTICS = {
    "off": {
        "mode": "off",
        "economic_effect": "legacy",
        "description": "Identità prodotto disattivata: ricerca, report, catalogo e ordini usano il comportamento legacy.",
    },
    "shadow": {
        "mode": "shadow",
        "economic_effect": "declared_only",
        "description": "Anteprima identità: stato e affidabilità sono dichiarati, ma risultati e numeri economici restano legacy.",
    },
    "on": {
        "mode": "on",
        "economic_effect": "identity_first",
        "description": "Identità attiva: i confronti economici usano solo abbinamenti confermati o automatici ad alta affidabilità; gli altri sono esclusi e dichiarati.",
    },
}


def identity_mode_semantics(mode: str) -> dict[str, str]:
    return dict(_MODE_SEMANTICS.get(mode, _MODE_SEMANTICS["off"]))


def _money(value: Any) -> float:
    number = finite_float(value)
    return round(number, 2) if number is not None else 0.0


def _score(value: Any) -> float | None:
    return valid_match_score(value)


def _evidence(match: InvoiceRowMatch | None) -> dict[str, Any]:
    if match is None or not match.evidence_json:
        return {}
    try:
        parsed = json.loads(match.evidence_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def match_band(match: InvoiceRowMatch | None) -> str:
    """Banda effettiva: in shadow ``auto_high`` vive nelle evidenze."""
    if match is None:
        return "unmatched"
    status = str(match.status or "unmatched")
    if status == "suggested":
        band = str(_evidence(match).get("band") or "")
        if band:
            return band
    return status


def match_reliability(match: InvoiceRowMatch | None) -> str:
    if match is not None and str(match.status or "") == "suggested":
        # Banda auto_high in shadow è proposta, non stato applicato.
        return "suggested"
    band = match_band(match)
    if band == "confirmed":
        return "confirmed"
    if band == "auto_high":
        return "auto_high"
    if band.startswith("suggested") or band == "variant_candidate":
        return "suggested"
    if band in {"conflict", "rejected"}:
        return band
    if band == "legacy_unknown":
        return "legacy_unknown"
    return "unknown"


def is_reliable_match(match: InvoiceRowMatch | None) -> bool:
    return match is not None and str(match.status or "") in RELIABLE_MATCH_STATUSES


def is_proposed_reliable_match(match: InvoiceRowMatch | None) -> bool:
    """Affidabile già applicato oppure ``auto_high`` ancora in shadow."""
    return match_band(match) in RELIABLE_MATCH_STATUSES


def exclusion_reason(match: InvoiceRowMatch | None, product: Any = None) -> str:
    if product is not None and getattr(product, "status", None) == "archived":
        return "identity_archived"
    if product is not None and getattr(product, "identity_state", None) in UNCONFIRMED_IDENTITY_STATES:
        # Identità non confermata: ragione unica anche con match applicato.
        if match_reliability(match) in RELIABLE_MATCH_STATUSES | {"suggested"}:
            return identity_state_reason(getattr(product, "identity_state", None))
    return identity_state_reason(match_reliability(match))


def _product_payload(product: Product | None) -> dict[str, Any] | None:
    if product is None:
        return None
    return {
        "product_id": product.id,
        "product_uuid": canonical_uuid(product.uuid),
        "canonical_name": product.nome_canonico.strip() if isinstance(product.nome_canonico, str) and product.nome_canonico.strip() else None,
        "product_status": product.status,
        "identity_state": product.identity_state,
        "source": product.source,
        "brand": product.marca,
        "flavor": product.gusto,
        "content_quantity": float(product.contenuto_quantita) if product.contenuto_quantita is not None else None,
        "content_unit": product.contenuto_unita,
        "pack_count": product.pezzi_confezione,
        "sale_unit": product.unita_vendita,
    }


def row_identity_payload(
    *,
    mode: str,
    row: InvoiceRow,
    match: InvoiceRowMatch | None,
    product: Product | None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    """Payload identità di una riga, senza riscrivere la descrizione sorgente."""
    if mode == "off":
        return {"mode": "off", "state": "legacy", "reliable": None, "applied": False}
    reliability = match_reliability(match)
    # Un match senza prodotto risolvibile/confermato non è mai affidabile,
    # anche se lo status storico dice confirmed/auto_high: provisional e
    # legacy restano solo candidati dichiarati finché non confermati.
    identity_state = str(getattr(product, "identity_state", "") or "") or None
    product_active = (
        product is not None
        and product.status == "active"
        and canonical_uuid(product.uuid) is not None
    )
    product_usable = identity_product_usable(product)
    # ``suggested`` con banda auto_high è solo una proposta: would_be=True,
    # ma would_include resta False finché lo status applicato non cambia.
    applied = bool(is_reliable_match(match) and product_usable)
    reliable = mode == "on" and applied
    proposed = bool(is_proposed_reliable_match(match) and product_usable)
    if reliability in RELIABLE_MATCH_STATUSES | {"suggested"} and not product_usable:
        if product is not None and product.status == "archived":
            reliability = "archived"
        elif product is not None and product.identity_state in UNCONFIRMED_IDENTITY_STATES:
            reliability = str(product.identity_state)
        elif reliability in RELIABLE_MATCH_STATUSES:
            reliability = "unknown"
    band = match_band(match)
    if band not in KNOWN_IDENTITY_STATES:
        band = reliability
    product_payload = _product_payload(product) or {
        "product_id": match.product_id if match else row.product_id,
        "product_uuid": None,
        "canonical_name": None,
        "product_status": None,
        "identity_state": None,
    }
    if not applied and not proposed:
        # Candidato distinto dal prodotto applicato: UUID/nome canonico
        # economici restano vuoti, il riferimento è solo dichiarato.
        candidate_uuid = product_payload.get("product_uuid") if product_active else None
        candidate_name = product_payload.get("canonical_name") if product_active else None
        product_payload = {
            **product_payload,
            "product_id": None,
            "product_uuid": None,
            "canonical_name": None,
            "candidate_product_id": product.id if product_active and product else None,
            "candidate_product_uuid": candidate_uuid,
            "candidate_canonical_name": candidate_name,
        }
    else:
        product_payload = {
            **product_payload,
            "candidate_product_id": None,
            "candidate_product_uuid": None,
            "candidate_canonical_name": None,
        }
    return {
        "mode": mode,
        "source": "local_authoritative",
        "state": reliability,
        "band": band,
        "match_status": match.status if match and match.status in KNOWN_IDENTITY_STATES else "unmatched",
        "match_method": match.method if match and isinstance(match.method, str) else None,
        "match_score": _score(match.score) if match else None,
        "reliable": reliable,
        "would_be_reliable": proposed,
        # Effetto economico: in shadow anche un match confirmed è solo dichiarato.
        "applied": reliable,
        "would_include_in_on": applied,
        "exclusion_reason": None if applied else exclusion_reason(match, product),
        "supplier_id": supplier.id if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
        **product_payload,
    }


def validate_central_identity_contract(
    contract: Any, *, expected_product_uuid: str | None = None
) -> dict[str, Any]:
    """Valida un contratto centrale/cache prima di usarlo economicamente.

    Regole strette e coerenti col produttore ``product-identity-v1``:
    affidabile solo ``mode=on`` + match applicato confirmed/auto_high
    (status=banda) + UUID canonico non nil + prodotto attivo con
    ``identity_state=confirmed`` (provisional/legacy mai affidabili) +
    canonico non vuoto + ``supplier_id_local`` intero positivo se presente
    + score numerico (mai stringa/bool) in [0,1] se presente.
    ``would_be_reliable`` vale solo per shadow confirmed/auto_high
    applicato o suggested con banda auto_high, sempre con candidato attivo
    confermato e nome candidato non vuoto; conflict/rejected/unknown/
    suggested ordinario non sono mai would-be. ``would_include_in_on``
    vale per l'affidabile applicato e per lo shadow confirmed/auto_high
    applicato (preview che ``on`` includerebbe), mai per suggested.
    Stato e ragione dichiarati
    seguono match/identità (mai ``confirmed`` da sola banda, mai ragione
    generica per suggested/conflict/rejected/provisional/legacy/archived).
    Qualsiasi campo incoerente rende la riga non verificata e non espone
    ``product_uuid`` economico.
    """
    raw = contract if isinstance(contract, dict) else {}
    product_uuid = canonical_uuid(raw.get("product_uuid"))
    candidate_uuid = canonical_uuid(raw.get("candidate_product_uuid"))
    expected_uuid = canonical_uuid(expected_product_uuid) if expected_product_uuid is not None else None
    match_status = raw.get("match_status") if isinstance(raw.get("match_status"), str) else ""
    match_band_value = raw.get("match_band") if isinstance(raw.get("match_band"), str) else ""
    identity_state = raw.get("identity_state") if isinstance(raw.get("identity_state"), str) else ""
    product_status = raw.get("product_status") if isinstance(raw.get("product_status"), str) else ""
    supplier_id = raw.get("supplier_id_local")
    supplier_id_valid = supplier_id is None or (type(supplier_id) is int and supplier_id > 0)
    canonical_name = raw.get("canonical_name") if isinstance(raw.get("canonical_name"), str) else None
    candidate_name = (
        raw.get("candidate_canonical_name")
        if isinstance(raw.get("candidate_canonical_name"), str)
        else None
    )
    fallback_name = raw.get("fallback_name") if isinstance(raw.get("fallback_name"), str) else None
    # Shape: i campi noti, se presenti, devono avere il tipo del contratto.
    shape_valid = bool(
        (raw.get("fallback_name") is None or fallback_name is not None)
        and (raw.get("match_method") is None or isinstance(raw.get("match_method"), str))
        and (raw.get("supplier_code") is None or isinstance(raw.get("supplier_code"), str))
        and (raw.get("supplier_code_normalized") is None or isinstance(raw.get("supplier_code_normalized"), str))
        and (raw.get("canonical_name") is None or canonical_name is not None)
        and (raw.get("candidate_canonical_name") is None or candidate_name is not None)
        and (raw.get("product_uuid") is None or product_uuid is not None)
        and (raw.get("candidate_product_uuid") is None or candidate_uuid is not None)
        and (raw.get("reliable") is None or type(raw.get("reliable")) is bool)
        and (raw.get("would_be_reliable") is None or type(raw.get("would_be_reliable")) is bool)
        and (raw.get("would_include_in_on") is None or type(raw.get("would_include_in_on")) is bool)
        and (raw.get("applied") is None or type(raw.get("applied")) is bool)
        and (raw.get("state") is None or isinstance(raw.get("state"), str))
        and (raw.get("exclusion_reason") is None or isinstance(raw.get("exclusion_reason"), str))
        and (raw.get("match_status") is None or isinstance(raw.get("match_status"), str))
        and (raw.get("match_band") is None or isinstance(raw.get("match_band"), str))
        and (raw.get("identity_state") is None or isinstance(raw.get("identity_state"), str))
        and (raw.get("product_status") is None or isinstance(raw.get("product_status"), str))
        and (
            raw.get("supplier_codes") is None
            or (
                isinstance(raw.get("supplier_codes"), list)
                and all(isinstance(code, str) for code in raw["supplier_codes"])
            )
        )
    )
    score = raw.get("match_score")
    score_value = valid_match_score(score)
    score_valid = score is None or score_value is not None
    mode = raw.get("mode") if raw.get("mode") in {"off", "shadow", "on"} else "unknown"
    base_valid = bool(
        raw.get("contract_version") == CENTRAL_IDENTITY_CONTRACT_VERSION
        and shape_valid and supplier_id_valid and score_valid
    )
    # Forma economica/preview derivata dai fatti del contratto, prima dei
    # flag dichiarati: i flag presenti devono coincidere esattamente.
    reliable_shape = bool(
        mode == "on"
        and product_uuid is not None
        and (raw.get("candidate_product_uuid") is None or candidate_uuid == product_uuid)
        and match_status in RELIABLE_MATCH_STATUSES
        and match_band_value == match_status
        and identity_state == "confirmed"
        and product_status == "active"
        and bool(canonical_name and canonical_name.strip())
        and (candidate_name is None or bool(candidate_name.strip()))
    )
    # Stato dichiarato: decide lo status applicato, non la sola banda.
    if mode == "off":
        state = "legacy"
    elif product_status == "archived" and match_status in RELIABLE_MATCH_STATUSES | {"suggested"}:
        state = "archived"
    elif identity_state in UNCONFIRMED_IDENTITY_STATES and match_status in RELIABLE_MATCH_STATUSES | {"suggested"}:
        state = identity_state
    elif match_status == "suggested":
        state = "suggested"
    elif match_status in RELIABLE_MATCH_STATUSES and match_band_value == match_status:
        state = match_status
    elif match_status in {"conflict", "rejected", "legacy_unknown"}:
        state = match_status
    else:
        state = "unknown"
    would_be_shape = bool(
        not reliable_shape
        and (
            (mode == "shadow" and match_status in RELIABLE_MATCH_STATUSES and match_band_value == match_status)
            or (mode in {"shadow", "on"} and match_status == "suggested" and match_band_value == "auto_high")
        )
        and candidate_uuid is not None
        and (raw.get("product_uuid") is None or product_uuid == candidate_uuid)
        and product_status == "active"
        and identity_state == "confirmed"
        and bool(candidate_name and candidate_name.strip())
    )
    suggested_candidate_shape = bool(
        state == "suggested"
        and candidate_uuid is not None
        and (raw.get("product_uuid") is None or product_uuid == candidate_uuid)
        and product_status == "active"
        and identity_state == "confirmed"
        and bool(candidate_name and candidate_name.strip())
    )
    expected_would_include = bool(
        reliable_shape
        or (would_be_shape and mode == "shadow" and match_status in RELIABLE_MATCH_STATUSES)
    )
    if expected_would_include or mode == "off":
        expected_reason = None
    elif state in {"suggested", "conflict", "rejected", "legacy_unknown", "archived", "provisional", "legacy"}:
        expected_reason = identity_state_reason(state)
    else:
        expected_reason = "central_identity_unverified"
    # Fail-closed sui flag/stato/ragione/candidato dichiarati: un contratto
    # che si dichiara applied/would-include/reliable in modo incoerente con
    # mode+match+candidato non espone UUID economico né candidato. I campi
    # assenti restano compatibili con i contratti storici, ma non creano
    # affidabilità: reliable/would_be richiedono comunque il flag vero.
    flags_coherent = bool(
        (raw.get("reliable") is None or raw.get("reliable") is reliable_shape)
        and (
            raw.get("would_be_reliable") is None
            or raw.get("would_be_reliable") is would_be_shape
            or (reliable_shape and raw.get("would_be_reliable") is True)
        )
        and (raw.get("would_include_in_on") is None or raw.get("would_include_in_on") is expected_would_include)
        and (raw.get("applied") is None or raw.get("applied") is reliable_shape)
        and (raw.get("state") is None or raw.get("state") == state)
        and ("exclusion_reason" not in raw or raw.get("exclusion_reason") == expected_reason)
        and (
            raw.get("candidate_product_uuid") is None
            or reliable_shape or would_be_shape or suggested_candidate_shape
        )
        and (raw.get("candidate_canonical_name") is None or raw.get("candidate_product_uuid") is not None)
        and (
            raw.get("product_uuid") is None or reliable_shape
            or ((would_be_shape or suggested_candidate_shape) and product_uuid == candidate_uuid)
        )
    )
    contract_valid = bool(base_valid and flags_coherent)
    reliable = bool(
        contract_valid and reliable_shape and raw.get("reliable") is True
        and (expected_product_uuid is None or (expected_uuid is not None and product_uuid == expected_uuid))
    )
    would_be = bool(
        contract_valid and would_be_shape and raw.get("would_be_reliable") is True
        and (expected_product_uuid is None or (expected_uuid is not None and candidate_uuid == expected_uuid))
    )
    # Candidato dichiarato (badge) solo per suggested/would-be coerenti con
    # nome candidato: conflict/rejected/unknown/provisional/legacy/archived
    # non espongono un riferimento economico.
    declared_candidate = candidate_uuid if (
        contract_valid and (would_be or suggested_candidate_shape)
        and (expected_product_uuid is None or (expected_uuid is not None and candidate_uuid == expected_uuid))
    ) else None
    # Preview would-be applicata in shadow: ``on`` la includerebbe, quindi
    # would_include e nessuna ragione di esclusione; resta non economica
    # finché il consumatore è shadow (badge) o il produttore è shadow
    # e il consumatore è on (badge/slim la dichiarano non verificata).
    would_include = bool(
        reliable
        or (would_be and mode == "shadow" and match_status in RELIABLE_MATCH_STATUSES)
    )
    if would_include or mode == "off":
        reason = None
    elif state in {"suggested", "conflict", "rejected", "legacy_unknown", "archived", "provisional", "legacy"}:
        reason = identity_state_reason(state)
    else:
        reason = "central_identity_unverified"
    return {
        "mode": mode,
        "state": state,
        "band": match_band_value if match_band_value in KNOWN_IDENTITY_STATES else "unknown",
        "match_status": match_status if match_status in KNOWN_IDENTITY_STATES else "unmatched",
        "match_method": raw.get("match_method") if isinstance(raw.get("match_method"), str) else None,
        "match_score": score_value if score_valid else None,
        "reliable": reliable,
        "would_be_reliable": would_be,
        "would_include_in_on": would_include,
        "applied": reliable,
        "exclusion_reason": reason,
        "product_uuid": product_uuid if reliable else None,
        "candidate_product_uuid": declared_candidate,
        "canonical_name": canonical_name.strip() if reliable and canonical_name else None,
        "candidate_canonical_name": (
            candidate_name.strip() if declared_candidate and candidate_name else None
        ),
        "identity_state": identity_state if identity_state in KNOWN_IDENTITY_STATES | {"confirmed"} else None,
        "product_status": product_status if product_status in {"active", "archived", "merged"} else None,
        "supplier_id": supplier_id if supplier_id_valid and type(supplier_id) is int else None,
        "supplier_code": raw.get("supplier_code") if isinstance(raw.get("supplier_code"), str) else None,
        "supplier_code_normalized": (
            raw.get("supplier_code_normalized")
            if isinstance(raw.get("supplier_code_normalized"), str)
            else None
        ),
        "source": "central_contract",
    }


def central_identity_badge(
    contract: Any, *, consumer_mode: str, supplier_code: Any = None
) -> dict[str, Any] | None:
    """Badge identità cache/centrale coerente col modo consumatore.

    ``None`` in ``off`` (legacy senza badge). In shadow un contratto
    would-be applicato o affidabile ``on`` è solo preview
    (``would_include_in_on=True``, ``reliable=False``, UUID candidato,
    nessuna ragione). In ``on`` un contratto prodotto in shadow non è
    mai economico: ``would_include_in_on=False`` e ragione
    ``central_identity_unverified``. Suggested/auto_high resta would-be
    dichiarato con ragione ``identity_suggested``.
    """
    if consumer_mode not in {"shadow", "on"}:
        return None
    if not isinstance(contract, dict) or not contract:
        # Fast path ricerca 20k: nessuna prova identità da validare.
        return {
            **identity_mode_semantics(consumer_mode),
            "producer_mode": "unknown",
            "state": "unknown",
            "band": "unknown",
            "match_status": "unmatched",
            "match_method": None,
            "match_score": None,
            "identity_state": None,
            "product_status": None,
            "reliable": False,
            "would_be_reliable": False,
            "would_include_in_on": False,
            "applied": False,
            "product_uuid": None,
            "candidate_product_uuid": None,
            "canonical_name": None,
            "candidate_canonical_name": None,
            "exclusion_reason": "central_identity_unverified",
            "supplier_id": None,
            "supplier_code": (
                supplier_code if isinstance(supplier_code, str) and supplier_code else None
            ),
            "supplier_code_normalized": None,
            "source": "central_contract",
        }
    validated = validate_central_identity_contract(contract)
    verified = bool(validated["reliable"])
    economic = bool(verified and consumer_mode == "on")
    would_include = bool(
        validated["would_include_in_on"]
        and (consumer_mode == "shadow" or verified)
    )
    candidate_uuid = validated["candidate_product_uuid"] or (
        validated["product_uuid"] if would_include and not economic else None
    )
    candidate_name = validated["candidate_canonical_name"] or (
        validated["canonical_name"] if would_include else None
    )
    return {
        **identity_mode_semantics(consumer_mode),
        "producer_mode": validated["mode"],
        "state": validated["state"],
        "band": validated["band"],
        "match_status": validated["match_status"],
        "match_method": validated["match_method"],
        "match_score": validated["match_score"],
        "identity_state": validated["identity_state"],
        "product_status": validated["product_status"],
        "reliable": economic,
        "would_be_reliable": bool(verified or validated["would_be_reliable"]),
        "would_include_in_on": would_include,
        "applied": economic,
        "product_uuid": validated["product_uuid"] if economic else None,
        "candidate_product_uuid": candidate_uuid,
        "canonical_name": (
            validated["canonical_name"] if economic else candidate_name
        ),
        "candidate_canonical_name": candidate_name,
        "exclusion_reason": (
            None if would_include
            else validated["exclusion_reason"] or "central_identity_unverified"
        ),
        "supplier_id": validated["supplier_id"],
        "supplier_code": (
            supplier_code if isinstance(supplier_code, str) and supplier_code
            else validated["supplier_code"]
        ),
        "supplier_code_normalized": validated["supplier_code_normalized"],
        "source": "central_contract",
    }


def central_search_identity_meta(
    items: list[dict[str, Any]], *, consumer_mode: str, counts_basis: str
) -> dict[str, Any]:
    """Conteggi fornitori ricerca centrale su tutto il match set dato.

    ``items`` deve essere l'insieme prima del limit/pagina: i conteggi
    reliable/would-include non dipendono dalla pagina restituita.
    Fornitori uniti per forma societaria.
    """
    # Consumer assente/ignoto: fail-closed, nessun conteggio economico
    # o would-include viene dedotto da badge/contratti autodichiarati.
    consumer_known = consumer_mode in {"off", "shadow", "on"}
    # Un solo passaggio sul match set (ricerca cache fino a 20k righe).
    grouped_all: dict[str, dict[str, Any]] = {}
    grouped_reliable: dict[str, dict[str, Any]] = {}
    grouped_would: dict[str, dict[str, Any]] = {}
    producer_modes: Counter = Counter()
    for item in items:
        raw = str(item.get("supplier_name") or "—")
        key = supplier_occurrence_key(raw) or "—"
        grouped_all.setdefault(key, {"supplier": raw, "rows": 0})["rows"] += 1
        identity = item.get("identity") or {}
        contract = item.get("product_identity") if isinstance(item.get("product_identity"), dict) else {}
        producer_mode = identity.get("producer_mode") or contract.get("mode")
        producer_modes[
            producer_mode if producer_mode in {"off", "shadow", "on"} else "unknown"
        ] += 1
        if consumer_known and identity.get("reliable") is True:
            grouped_reliable.setdefault(
                key, {"supplier": raw, "rows": 0}
            )["rows"] += 1
        if consumer_known and identity.get("would_include_in_on") is True:
            grouped_would.setdefault(
                key, {"supplier": raw, "rows": 0}
            )["rows"] += 1

    def _sorted(grouped: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(
            grouped.values(),
            key=lambda item: (-item["rows"], item["supplier"].lower()),
        )

    suppliers = _sorted(grouped_all)
    suppliers_reliable = _sorted(grouped_reliable)
    suppliers_would = _sorted(grouped_would)
    # Liste cappate per payload: conteggi restano esatti su tutto il set.
    supplier_list_limit = 100
    return {
        "suppliers": suppliers[:supplier_list_limit],
        "suppliers_total": len(suppliers),
        "suppliers_truncated": len(suppliers) > supplier_list_limit,
        "supplier_count": len(suppliers),
        "suppliers_reliable": suppliers_reliable[:supplier_list_limit],
        "suppliers_reliable_total": len(suppliers_reliable),
        "suppliers_reliable_truncated": len(suppliers_reliable) > supplier_list_limit,
        "supplier_count_reliable": len(suppliers_reliable),
        "suppliers_would_include": suppliers_would[:supplier_list_limit],
        "suppliers_would_include_total": len(suppliers_would),
        "suppliers_would_include_truncated": len(suppliers_would) > supplier_list_limit,
        "supplier_count_would_include": len(suppliers_would),
        "supplier_list_limit": supplier_list_limit,
        "counts_basis": counts_basis,
        "identity": {
            **identity_mode_semantics(consumer_mode if consumer_known else "off"),
            **({} if consumer_known else {
                "mode": "unknown",
                "economic_effect": "none_consumer_mode_unknown",
                "consumer_mode_unknown": True,
            }),
            "ordering": (
                "reliable_first_then_supplier_diversified"
                if consumer_mode == "on" else "legacy_supplier_diversified"
            ),
            "ordering_scope": counts_basis,
            "counts_basis": counts_basis,
            # Produttori misti dichiarati: shadow/on/off/unknown nello
            # stesso pool non vengono presentati come un unico modo.
            "producer_modes": dict(sorted(producer_modes.items())),
            "producer_modes_mixed": len([
                mode for mode, count in producer_modes.items() if count
            ]) > 1,
        },
    }

def _chunks(values: list[int], size: int = _IDENTITY_BATCH_SIZE):
    for index in range(0, len(values), size):
        yield values[index:index + size]


def _resolve_products_batch(db: Session, products: dict[int, Product]) -> dict[int, Product | None]:
    """Risolve catene merged in batch, senza una query per prodotto."""
    known = dict(products)
    while True:
        missing = sorted({
            int(product.merged_into_id)
            for product in known.values()
            if product.status == "merged" and product.merged_into_id and int(product.merged_into_id) not in known
        })
        if not missing:
            break
        fetched = []
        for chunk in _chunks(missing):
            fetched.extend(db.scalars(select(Product).where(Product.id.in_(chunk))).all())
        if not fetched:
            break
        for product in fetched:
            known[product.id] = product
        if len(fetched) < len(missing):
            break
    resolved: dict[int, Product | None] = {}
    for product_id, product in products.items():
        seen: set[int] = set()
        current: Product | None = product
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen or int(current.merged_into_id) == current.id:
                current = None
                break
            seen.add(current.id)
            current = known.get(int(current.merged_into_id))
        resolved[product_id] = current
    return resolved


def load_row_identities(
    db: Session, row_ids: Iterable[int]
) -> dict[int, tuple[InvoiceRowMatch | None, Product | None]]:
    ids = list(dict.fromkeys(int(row_id) for row_id in row_ids if row_id is not None))
    if not ids:
        return {}
    matches: dict[int, Any] = {}
    for chunk in _chunks(ids):
        for row_id, product_id, status, method, score, evidence_json in db.execute(
            select(
                InvoiceRowMatch.invoice_row_id,
                InvoiceRowMatch.product_id,
                InvoiceRowMatch.status,
                InvoiceRowMatch.method,
                InvoiceRowMatch.score,
                InvoiceRowMatch.evidence_json,
            ).where(InvoiceRowMatch.invoice_row_id.in_(chunk))
        ).all():
            matches[int(row_id)] = SimpleNamespace(
                invoice_row_id=int(row_id), product_id=product_id, status=status,
                method=method, score=score, evidence_json=evidence_json,
            )
    product_ids = sorted({int(match.product_id) for match in matches.values() if match.product_id})
    products: dict[int, Product] = {}
    for chunk in _chunks(product_ids):
        for product in db.scalars(select(Product).where(Product.id.in_(chunk))).all():
            products[product.id] = product
    resolved = _resolve_products_batch(db, products)
    return {
        row_id: (
            matches.get(row_id),
            resolved.get(int(matches[row_id].product_id)) if row_id in matches and matches[row_id].product_id else None,
        )
        for row_id in ids
    }

def reliability_summary(entries: Iterable[dict[str, Any]], *, mode: str) -> dict[str, Any]:
    """Riepilogo righe/spesa incluse ed escluse.

    Ogni entry deve avere ``spend_eur`` e ``identity`` (payload di
    :func:`row_identity_payload`) oppure ``match``. In ``shadow`` gli esclusi
    sono dichiarati come *previsti* e ``applied`` resta falso.
    """
    buckets: dict[str, dict[str, Any]] = {}
    included_rows = 0
    included_spend = Decimal("0")
    total_rows = 0
    total_spend = Decimal("0")
    confirmed_rows = auto_rows = 0
    confirmed_spend = auto_spend = Decimal("0")

    def bucket(reason: str) -> dict[str, Any]:
        return buckets.setdefault(reason, {"reason": reason, "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})

    for entry in entries:
        spend = finite_decimal(entry.get("spend_eur"))
        # Entry aggregata SQL: spend_eur è già il totale del gruppo.
        raw_rows_count = entry.get("rows_count")
        rows_count = raw_rows_count if type(raw_rows_count) is int else 1
        rows_count = max(0, rows_count)
        if rows_count == 0:
            continue
        total_rows += rows_count
        total_spend += abs(spend)
        identity = entry.get("identity") if isinstance(entry.get("identity"), dict) else {}
        match = entry.get("match")
        if match is not None:
            reliability = match_reliability(match)
            product = entry.get("product")
            # suggested con banda auto_high è solo una proposta shadow: non è
            # incluso finché lo status applicato non diventa auto_high.
            # Provisional/legacy non sono inclusi finché non confermati.
            proposed = bool(
                is_reliable_match(match)
                and identity_product_usable(product)
            )
            if reliability in RELIABLE_MATCH_STATUSES | {"suggested"} and not proposed:
                if product is not None and getattr(product, "status", None) == "archived":
                    reliability = "archived"
                elif product is not None and getattr(product, "identity_state", None) in UNCONFIRMED_IDENTITY_STATES:
                    reliability = str(getattr(product, "identity_state"))
                elif reliability in RELIABLE_MATCH_STATUSES:
                    reliability = "unknown"
            reason = exclusion_reason(match, product)
        else:
            reliability = str(identity.get("state") or "unknown")
            if reliability not in KNOWN_IDENTITY_STATES:
                reliability = "unknown"
            proposed = identity_dict_reliable_shape(identity, mode=mode) if mode in {"shadow", "on"} else False
            if proposed:
                reason = None
            elif identity.get("exclusion_reason") in KNOWN_EXCLUSION_REASONS:
                # Ragione specifica del gate finale (prezzo/unità/multi/
                # altro prodotto) vince sul bucket generico di stato:
                # suggested+invalid_price non è solo identity_suggested.
                reason = str(identity["exclusion_reason"])
            elif reliability in {"suggested", "conflict", "rejected", "legacy_unknown", "archived", "provisional", "legacy"}:
                reason = identity_state_reason(reliability)
            else:
                reason = sanitized_exclusion_reason(identity.get("exclusion_reason"), reliability)
        if mode == "off":
            # Legacy: tutto ciò che il vecchio flusso includeva resta incluso.
            included_rows += rows_count
            included_spend += abs(spend)
            continue
        if proposed:
            included_rows += rows_count
            included_spend += abs(spend)
            if reliability == "confirmed":
                confirmed_rows += rows_count
                confirmed_spend += abs(spend)
            elif reliability == "auto_high":
                auto_rows += rows_count
                auto_spend += abs(spend)
        else:
            item = bucket(reason)
            item["rows"] += rows_count
            item["spend_eur"] += spend
            item["absolute_spend_eur"] += abs(spend)

    excluded = [
        {
            "reason": item["reason"],
            "rows": item["rows"],
            "spend_eur": _money(item["spend_eur"]),
            "absolute_spend_eur": _money(item["absolute_spend_eur"]),
        }
        for item in sorted(buckets.values(), key=lambda x: (-x["rows"], x["reason"]))
    ]
    excluded_rows = sum(item["rows"] for item in excluded)
    excluded_spend = sum((Decimal(str(item["absolute_spend_eur"])) for item in excluded), Decimal("0"))

    def pct(part: int | Decimal, total: int | Decimal) -> float:
        return round(float(part) * 100 / float(total), 2) if total else 0.0

    return {
        **identity_mode_semantics(mode),
        "applied": mode == "on",
        "total_rows": total_rows,
        "total_absolute_spend_eur": _money(total_spend),
        "included_rows": included_rows,
        "included_absolute_spend_eur": _money(included_spend),
        "confirmed_rows": confirmed_rows,
        "confirmed_absolute_spend_eur": _money(confirmed_spend),
        "auto_high_rows": auto_rows,
        "auto_high_absolute_spend_eur": _money(auto_spend),
        "reliable_percent_rows": pct(included_rows, total_rows) if mode != "off" else None,
        "reliable_percent_spend": pct(included_spend, total_spend) if mode != "off" else None,
        "confirmed_percent_rows": pct(confirmed_rows, total_rows) if mode != "off" else None,
        "auto_high_percent_rows": pct(auto_rows, total_rows) if mode != "off" else None,
        "excluded_rows": excluded_rows if mode != "off" else 0,
        "excluded_absolute_spend_eur": _money(excluded_spend) if mode != "off" else 0.0,
        "excluded": excluded if mode != "off" else [],
        "excluded_are_preview": mode == "shadow",
        # total_rows/excluded contano le entry fornite (pre-dedupe
        # occorrenze tra sorgenti); excluded_identity_points del
        # report deduplica le copie e dichiara la propria basis.
        "total_rows_basis": "identity_entries_before_occurrence_dedupe",
        "excluded_rows_basis": "identity_entries_before_occurrence_dedupe",
        "counts_basis": "identity_entries_before_occurrence_dedupe",
    }


def _alias_validity_state(alias: ProductAlias, on_date: date | None = None) -> str:
    if alias.status in {"rejected", "superseded", "expired"}:
        return str(alias.status)
    if alias.status not in {"confirmed", "suggested"}:
        return "invalid_status"
    day = on_date or datetime.now(UTC).date()
    future = alias.valid_from is not None and alias.valid_from > day
    expired = alias.valid_to is not None and alias.valid_to < day
    if future and expired:
        return "future_and_expired"
    if future:
        return "future"
    if expired:
        return "expired"
    return "valid"


def _alias_valid(alias: ProductAlias, on_date: date | None = None) -> bool:
    return _alias_validity_state(alias, on_date) == "valid"


def _alias_payload(alias: ProductAlias, supplier_names: dict[int, str]) -> dict[str, Any]:
    return {
        "alias_id": alias.id,
        "product_id": alias.product_id,
        "alias_uuid": alias.uuid,
        "description": alias.descrizione,
        "normalized": alias.normalized,
        "scope": alias.scope,
        "supplier_id": alias.supplier_id,
        "supplier_name": supplier_names.get(alias.supplier_id) if alias.supplier_id else None,
        "supplier_code": alias.supplier_code,
        "supplier_code_normalized": alias.supplier_code_normalized,
        "status": alias.status,
        "method": alias.method,
        "score": _score(alias.score),
        "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
        "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
        "valid": _alias_valid(alias),
        "validity_state": _alias_validity_state(alias),
    }


def product_identity_payloads(
    db: Session,
    product_ids: Iterable[int],
    *,
    mode: str | None = None,
    include_aliases: bool = False,
) -> dict[int, dict[str, Any]]:
    """Aggregati identità per prodotto, in poche query (niente N+1)."""
    mode = mode or get_product_identity_mode(db)
    ids = sorted({int(pid) for pid in product_ids if pid is not None})
    if not ids:
        return {}
    if mode == "off":
        return {pid: {"mode": "off", "state": "legacy", "applied": False} for pid in ids}

    products = {
        product.id: product
        for product in db.scalars(select(Product).where(Product.id.in_(ids))).all()
    }
    # I prodotti fusi puntano al successore: gli aggregati economici sono
    # quelli del prodotto attivo, ma l'id richiesto resta la chiave.
    active_by_requested: dict[int, Product | None] = {}
    for pid in ids:
        product = products.get(pid)
        active_by_requested[pid] = resolve_active_product(db, product) if product else None
    active_ids = sorted({p.id for p in active_by_requested.values() if p is not None})
    if not active_ids:
        return {
            pid: {"mode": mode, "state": "unknown", "applied": mode == "on", "product_id": pid}
            for pid in ids
        }

    # Includi predecessori fusi e righe legacy con product_id ma senza match:
    # le prime risolvono al successore, le seconde sono ignote, non affidabili.
    # Grafo merged in una query su colonne leggere, niente resolve N+1.
    merged_edges = {
        int(pid): int(target)
        for pid, target in db.execute(
            select(Product.id, Product.merged_into_id).where(
                Product.status == "merged", Product.merged_into_id.is_not(None)
            )
        ).all()
        if target
    }
    def _active_id(pid: int) -> int | None:
        seen: set[int] = set()
        current = pid
        while current in merged_edges and current not in seen:
            seen.add(current)
            current = merged_edges[current]
        return current if current in active_ids else None
    predecessor_to_active = {
        pid: active_id
        for pid in merged_edges
        if (active_id := _active_id(pid)) is not None
    }
    related_ids = sorted(set(active_ids) | set(predecessor_to_active))
    # Alias anche dei predecessori merged: rejected/confirmed verso il
    # predecessore è evidenza sul successore, non sparisce in diagnostica.
    aliases = db.scalars(
        select(ProductAlias).where(ProductAlias.product_id.in_(related_ids)).order_by(ProductAlias.id)
    ).all()
    supplier_ids = {alias.supplier_id for alias in aliases if alias.supplier_id}
    supplier_names = {
        supplier.id: supplier.ragione_sociale
        for supplier in db.scalars(select(Supplier).where(Supplier.id.in_(supplier_ids or {0}))).all()
    }
    aliases_by_product: dict[int, list[ProductAlias]] = defaultdict(list)
    for alias in aliases:
        owner_id = predecessor_to_active.get(alias.product_id, alias.product_id)
        if owner_id in active_ids:
            aliases_by_product[owner_id].append(alias)
    # Aggregato SQL per prodotto/status/banda/segno: niente materializzazione
    # di tutte le righe di un prodotto con token comune.
    band_expr = func.json_extract(InvoiceRowMatch.evidence_json, "$.band")
    sign_expr = case((InvoiceRow.totale_riga >= 0, 1), else_=-1)
    match_rows = db.execute(
        select(
            InvoiceRow.product_id,
            InvoiceRowMatch.product_id,
            InvoiceRowMatch.status,
            band_expr,
            sign_expr,
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0),
        )
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .where(
            or_(InvoiceRow.product_id.in_(related_ids), InvoiceRowMatch.product_id.in_(related_ids)),
            or_(InvoiceRowPolicy.analysis_status.is_(None), InvoiceRowPolicy.analysis_status == "product"),
        )
        .group_by(
            InvoiceRow.product_id,
            InvoiceRowMatch.product_id,
            InvoiceRowMatch.status,
            band_expr,
            sign_expr,
        )
    ).all()
    entries_by_product: dict[int, list[dict[str, Any]]] = defaultdict(list)
    active_products = {p.id: p for p in active_by_requested.values() if p is not None}
    for row_product_id, match_product_id, match_status, band, _sign, rows_count, spend in match_rows:
        raw_product_id = match_product_id or row_product_id
        active_id = predecessor_to_active.get(raw_product_id, raw_product_id)
        if active_id in active_ids:
            match = InvoiceRowMatch(
                invoice_row_id=0, product_id=match_product_id,
                status=match_status or "unmatched",
                evidence_json=json.dumps({"band": band}) if band else "{}",
            ) if match_status else None
            entries_by_product[active_id].append({
                "spend_eur": spend,
                "rows_count": int(rows_count or 0),
                "match": match,
                "product": active_products.get(active_id),
            })

    relationships = db.execute(
        select(ProductRelationship.source_product_id, ProductRelationship.target_product_id, ProductRelationship.relation_type).where(
            or_(
                ProductRelationship.source_product_id.in_(active_ids),
                ProductRelationship.target_product_id.in_(active_ids),
            ),
            ProductRelationship.status == "confirmed",
        )
    ).all()
    relation_counts: dict[int, Counter] = defaultdict(Counter)
    not_same_by_product: dict[int, set[int]] = defaultdict(set)
    for source_id, target_id, relation_type in relationships:
        for pid in {source_id, target_id} & set(active_ids):
            relation_counts[pid][relation_type] += 1
            if relation_type == "not_same":
                not_same_by_product[pid].add(target_id if pid == source_id else source_id)

    review_counts: Counter = Counter()
    review_spend: dict[int, Decimal] = defaultdict(Decimal)
    for candidate_id, related_id, impact in db.execute(
        select(ProductReviewItem.candidate_product_id, ProductReviewItem.related_product_id, ProductReviewItem.impact_spend_eur).where(
            or_(
                ProductReviewItem.candidate_product_id.in_(active_ids),
                ProductReviewItem.related_product_id.in_(active_ids),
            ),
            ProductReviewItem.status.in_(("open", "snoozed")),
        )
    ).all():
        for pid in {candidate_id, related_id} & set(active_ids):
            review_counts[pid] += 1
            review_spend[pid] += Decimal(str(impact or 0))

    configs = {}
    for config in db.scalars(select(ProductConfig).where(ProductConfig.product_id.in_(related_ids))).all():
        owner_id = predecessor_to_active.get(config.product_id, config.product_id)
        if owner_id in active_ids and (owner_id not in configs or config.product_id == owner_id):
            configs[owner_id] = config
    tracking = {}
    for item in db.scalars(select(ProductTracking).where(ProductTracking.product_id.in_(related_ids))).all():
        owner_id = predecessor_to_active.get(item.product_id, item.product_id)
        if owner_id in active_ids and (owner_id not in tracking or item.product_id == owner_id):
            tracking[owner_id] = item

    out: dict[int, dict[str, Any]] = {}
    for requested_id in ids:
        product = active_by_requested.get(requested_id)
        if product is None:
            out[requested_id] = {
                "mode": mode,
                "state": "unknown",
                "applied": mode == "on",
                "product_id": requested_id,
                "product_uuid": None,
            }
            continue
        product_aliases = aliases_by_product.get(product.id, [])
        alias_counts = Counter(alias.status for alias in product_aliases)
        alias_scope_counts = Counter(alias.scope for alias in product_aliases)
        valid_aliases = [alias for alias in product_aliases if _alias_valid(alias)]
        validity_counts = Counter(_alias_validity_state(alias) for alias in product_aliases)
        expired_alias_count = int(validity_counts.get("expired", 0))
        future_alias_count = int(validity_counts.get("future", 0))
        codes = [
            {
                "supplier_id": alias.supplier_id,
                "supplier_name": supplier_names.get(alias.supplier_id) if alias.supplier_id else None,
                "code": alias.supplier_code,
                "code_normalized": alias.supplier_code_normalized,
                "status": alias.status,
                "valid": _alias_valid(alias),
                "validity_state": _alias_validity_state(alias),
                "valid_from": alias.valid_from.isoformat() if alias.valid_from else None,
                "valid_to": alias.valid_to.isoformat() if alias.valid_to else None,
            }
            for alias in product_aliases
            if alias.supplier_code_normalized
        ]
        config = configs.get(product.id)
        tracked = tracking.get(product.id)
        payload = {
            **identity_mode_semantics(mode),
            "applied": mode == "on",
            "state": product.identity_state,
            **(_product_payload(product) or {}),
            "requested_product_id": requested_id,
            "resolved_from_merged": requested_id != product.id,
            "alias_count": len(product_aliases),
            "confirmed_alias_count": int(alias_counts.get("confirmed", 0)),
            "suggested_alias_count": int(alias_counts.get("suggested", 0)),
            "rejected_alias_count": int(alias_counts.get("rejected", 0)),
            "valid_alias_count": len(valid_aliases),
            "expired_alias_count": expired_alias_count,
            "future_alias_count": future_alias_count,
            "valid_confirmed_alias_count": sum(1 for alias in valid_aliases if alias.status == "confirmed"),
            "valid_suggested_alias_count": sum(1 for alias in valid_aliases if alias.status == "suggested"),
            "alias_by_status": dict(alias_counts),
            "alias_by_scope": dict(alias_scope_counts),
            "alias_by_validity_state": dict(validity_counts),
            "future_and_expired_alias_count": int(validity_counts.get("future_and_expired", 0)),
            "invalid_alias_count": len(product_aliases) - len(valid_aliases),
            # Payload catalogo/dettaglio limitato: conteggi completi sopra,
            # elenco codici cappato e dichiarato.
            "supplier_codes": codes[:50],
            "supplier_codes_total": len(codes),
            "supplier_codes_truncated": len(codes) > 50,
            "relationships": dict(relation_counts.get(product.id, {})),
            "variant_count": int(relation_counts.get(product.id, {}).get("variant_of", 0)),
            "not_same_count": int(relation_counts.get(product.id, {}).get("not_same", 0)),
            "not_same_product_ids": sorted(not_same_by_product.get(product.id, set()))[:50],
            "not_same_product_ids_total": len(not_same_by_product.get(product.id, set())),
            "not_same_product_ids_truncated": len(not_same_by_product.get(product.id, set())) > 50,
            "open_review_cases": int(review_counts.get(product.id, 0)),
            "open_review_spend_eur": _money(review_spend.get(product.id, Decimal("0"))),
            "reliability": reliability_summary(entries_by_product.get(product.id, []), mode=mode),
            "config": config_payload(config, product) if config else None,
            "tracking": tracking_payload(tracked, product) if tracked else None,
        }
        identity_confirmed = product.identity_state == "confirmed" and product.status == "active"
        payload.update({
            "identity_confirmed": identity_confirmed,
            "reliable": bool(mode == "on" and identity_confirmed),
            "would_include_in_on": bool(identity_confirmed),
            "candidate_product_id": None if identity_confirmed else product.id,
            "candidate_product_uuid": None if identity_confirmed else product.uuid,
            "candidate_canonical_name": None if identity_confirmed else product.nome_canonico,
            "exclusion_reason": None if identity_confirmed else (
                "identity_archived" if product.status == "archived"
                else "identity_provisional" if product.identity_state == "provisional"
                else "identity_legacy_not_confirmed" if product.identity_state == "legacy"
                else "identity_unknown"
            ),
        })
        if include_aliases:
            payload["aliases"] = [
                {
                    **_alias_payload(alias, supplier_names),
                    "resolved_product_id": product.id,
                    "from_predecessor": alias.product_id != product.id,
                }
                for alias in product_aliases[:200]
            ]
            payload["aliases_total"] = len(product_aliases)
            payload["aliases_truncated"] = len(product_aliases) > 200
        out[requested_id] = payload
    return out


def not_same_pairs(db: Session, product_ids: Iterable[int]) -> set[tuple[int, int]]:
    ids = sorted({int(pid) for pid in product_ids if pid is not None})
    if len(ids) < 2:
        return set()
    pairs: set[tuple[int, int]] = set()
    for relation in db.scalars(
        select(ProductRelationship).where(
            ProductRelationship.relation_type == "not_same",
            ProductRelationship.status == "confirmed",
            ProductRelationship.source_product_id.in_(ids),
            ProductRelationship.target_product_id.in_(ids),
        )
    ).all():
        pairs.add(tuple(sorted((relation.source_product_id, relation.target_product_id))))
    # Un alias rifiutato verso un prodotto è memoria negativa per quel nome,
    # non una relazione tra due canonici: non viene trasformato in not_same.
    return pairs


def _query_tokens(query: str) -> list[str]:
    return [token for token in normalize_text(query).split() if token]


def identity_search_candidates_with_meta(
    db: Session,
    query: str,
    *,
    supplier_id: int | None = None,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Candidati identità + metadati esatti di cap/pre-filtro.

    Il codice è sempre ambito fornitore: senza ``supplier_id`` lo stesso
    codice di fornitori diversi produce candidati distinti, mai un unico
    prodotto fuso. Gli alias rifiutati/superseded/scaduti/futuri non fanno
    trovare nulla e sono esclusi già nel pre-filtro SQL, così non occupano
    il cap di scansione. ``identity_candidates_truncated`` è vero solo se
    i candidati trovati nella scansione superano ``limit`` (esattamente
    ``limit`` non è troncamento); un eventuale troncamento della scansione
    SQL è dichiarato a parte in ``identity_candidate_scan_truncated``.
    """
    limit = max(1, int(limit or 50))
    scan_limit = max(200, min(1000, limit * 20))
    meta: dict[str, Any] = {
        "identity_candidate_limit": limit,
        "identity_candidates_returned": 0,
        "identity_candidates_total_in_scan": 0,
        "identity_candidates_truncated": False,
        "identity_candidate_scan_limit": scan_limit,
        "identity_candidate_scan_truncated": False,
        "identity_candidate_prefilter": "first_token_or_exact_supplier_code",
    }
    mode = get_product_identity_mode(db)
    if mode == "off" or not str(query or "").strip():
        return [], meta
    normalized_query = normalize_text(query)
    code_query = normalize_supplier_code(query)
    tokens = _query_tokens(query)
    candidates: dict[tuple[int, int | None, str, int | None], dict[str, Any]] = {}

    def add(product: Product, *, rank: int, reason: str, alias: ProductAlias | None = None, supplier: int | None = None):
        active = resolve_active_product(db, product)
        if active is None or active.status != "active":
            return
        # In shadow i provvisori legacy/coda restano nascosti come in PR 3.
        if mode != "on" and active.source in {"legacy_group", "review_queue"}:
            return
        key = (active.id, supplier, reason, alias.id if alias else None)
        current = candidates.get(key)
        item = {
            "product": active,
            "product_id": active.id,
            "product_uuid": canonical_uuid(active.uuid),
            "canonical_name": active.nome_canonico,
            "identity_state": active.identity_state,
            "product_status": active.status,
            "rank": rank,
            "reason": reason,
            "alias": alias,
            "supplier_id": supplier,
            "supplier_code": alias.supplier_code if alias else None,
            "supplier_code_normalized": alias.supplier_code_normalized if alias else None,
            "alias_id": alias.id if alias else None,
            "alias_scope": alias.scope if alias else None,
            "alias_status": alias.status if alias else None,
        }
        if current is None or rank < current["rank"]:
            candidates[key] = item

    # Pre-filtro SQL sul primo token/codice: niente scansione Python di tutto
    # il catalogo a ogni ricerca/report.
    first_token = tokens[0] if tokens else normalized_query
    product_stmt = select(Product).where(Product.status.in_(("active", "merged")))
    if first_token:
        pattern = like_contains_pattern(first_token)
        product_stmt = product_stmt.where(or_(
            Product.nome_normalizzato.ilike(pattern, escape="\\"),
            Product.nome_canonico.ilike(pattern, escape="\\"),
            Product.marca.ilike(pattern, escape="\\"),
        ))
    # Tetto SQL reale anche per token comuni (acqua/olio/carta): gli esatti
    # e i confermati sono ordinati prima, poi nome stabile; +1 riga per
    # dichiarare esattamente se la scansione è stata troncata.
    product_stmt = product_stmt.order_by(
        case((Product.nome_normalizzato == normalized_query, 0), else_=1),
        case((Product.identity_state == "confirmed", 0), else_=1),
        Product.nome_normalizzato,
        Product.id,
    ).limit(scan_limit + 1)
    products = db.scalars(product_stmt).all()
    if len(products) > scan_limit:
        meta["identity_candidate_scan_truncated"] = True
        products = products[:scan_limit]
    for product in products:
        names = {
            normalize_text(product.nome_canonico or ""),
            product.nome_normalizzato or "",
            normalize_text(product.marca or ""),
        }
        if normalized_query and normalized_query in names:
            add(product, rank=0, reason="canonical_name_exact")
        elif tokens and any(all(token in name.split() for token in tokens) for name in names if name):
            add(product, rank=3, reason="canonical_name_tokens")
        elif normalized_query and any(normalized_query in name for name in names if name):
            add(product, rank=5, reason="canonical_name_partial")

    today = datetime.now(UTC).date()
    alias_stmt = select(ProductAlias).where(
        ProductAlias.status.in_(("confirmed", "suggested")),
        or_(ProductAlias.valid_from.is_(None), ProductAlias.valid_from <= today),
        or_(ProductAlias.valid_to.is_(None), ProductAlias.valid_to >= today),
    )
    alias_clauses = []
    if first_token:
        alias_clauses.append(ProductAlias.normalized.ilike(like_contains_pattern(first_token), escape="\\"))
    if code_query:
        alias_clauses.append(ProductAlias.supplier_code_normalized == code_query)
    if alias_clauses:
        alias_stmt = alias_stmt.where(or_(*alias_clauses))
    alias_stmt = alias_stmt.order_by(
        case(
            (ProductAlias.supplier_code_normalized == code_query, 0) if code_query else (ProductAlias.normalized == normalized_query, 0),
            (ProductAlias.normalized == normalized_query, 1),
            else_=2,
        ),
        case((ProductAlias.status == "confirmed", 0), else_=1),
        ProductAlias.normalized,
        ProductAlias.id,
    ).limit(scan_limit + 1)
    aliases = db.scalars(alias_stmt).all()
    if len(aliases) > scan_limit:
        meta["identity_candidate_scan_truncated"] = True
        aliases = aliases[:scan_limit]
    product_by_id = {product.id: product for product in products}
    missing_product_ids = {alias.product_id for alias in aliases} - set(product_by_id)
    if missing_product_ids:
        for product in db.scalars(
            select(Product).where(Product.id.in_(missing_product_ids), Product.status.in_(("active", "merged")))
        ).all():
            product_by_id[product.id] = product
    for alias in aliases:
        if not _alias_valid(alias):
            continue
        product = product_by_id.get(alias.product_id)
        if product is None:
            continue
        confirmed = alias.status == "confirmed"
        # Scope/fornitore incoerenti non sono evidenza forte: alias
        # supplier senza supplier_id, globale con supplier_id o scope
        # ignoto non fanno trovare/restringere nulla.
        if alias.scope == "supplier" and not alias.supplier_id:
            continue
        if alias.scope == "global" and alias.supplier_id:
            continue
        if alias.scope not in {"supplier", "global"}:
            continue
        if code_query and alias.supplier_code_normalized == code_query:
            # Codice articolo è sempre ambito fornitore: senza
            # supplier_id sullo stesso codice di fornitori diversi non
            # è un candidato forte né suggerito.
            if not alias.supplier_id:
                continue
            if supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=0 if confirmed else 2,
                reason="supplier_code_exact" if confirmed else "supplier_code_suggested",
                alias=alias,
                supplier=alias.supplier_id,
            )
            continue
        if normalized_query and alias.normalized == normalized_query:
            if alias.scope == "supplier" and supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=1 if confirmed else 4,
                reason="alias_exact" if confirmed else "alias_suggested",
                alias=alias,
                supplier=alias.supplier_id if alias.scope == "supplier" else None,
            )
        elif tokens and alias.normalized and all(token in alias.normalized.split() for token in tokens):
            if alias.scope == "supplier" and supplier_id is not None and alias.supplier_id != supplier_id:
                continue
            add(
                product,
                rank=4 if confirmed else 6,
                reason="alias_tokens" if confirmed else "alias_tokens_suggested",
                alias=alias,
                supplier=alias.supplier_id if alias.scope == "supplier" else None,
            )

    ordered = sorted(
        candidates.values(),
        key=lambda item: (
            item["rank"],
            0 if item.get("identity_state") == "confirmed" else 1,
            normalize_text(item["canonical_name"] or ""),
            item["supplier_id"] or 0,
            item["product_id"],
            item.get("alias_id") or 0,
        ),
    )
    returned = ordered[:limit]
    meta["identity_candidates_returned"] = len(returned)
    meta["identity_candidates_total_in_scan"] = len(ordered)
    meta["identity_candidates_truncated"] = len(ordered) > limit
    return returned, meta


def identity_search_candidates(
    db: Session,
    query: str,
    *,
    supplier_id: int | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    return identity_search_candidates_with_meta(
        db, query, supplier_id=supplier_id, limit=limit
    )[0]


def resolve_identity_products_for_query(
    db: Session, query: str, *, supplier_id: int | None = None
) -> list[dict[str, Any]]:
    """Prodotti risolti in modo forte per il report identity-first.

    Solo nome/alias/codice esatti confermati (o nome canonico esatto) possono
    restringere il report in ``on``. Un suggerimento testuale non basta.
    """
    strong_reasons = {"canonical_name_exact", "alias_exact", "supplier_code_exact"}
    return [
        candidate
        for candidate in identity_search_candidates(db, query, supplier_id=supplier_id, limit=100)
        if candidate["reason"] in strong_reasons
    ]


def config_payload(config: ProductConfig, product: Product | None) -> dict[str, Any]:
    return {
        "product_id": config.product_id,
        "product_uuid": product.uuid if product else None,
        "stable_key": f"product:{product.uuid}" if product and product.uuid else None,
        "source_name": config.source_name_legacy or (product.nome_canonico if product else None),
        "configured_name": config.display_name,
        "manufacturer": config.manufacturer,
        "category": config.category,
        "subcategory": config.subcategory,
        "pieces_per_pack": float(config.pieces_per_pack) if config.pieces_per_pack is not None else None,
        "normalization_unit": config.normalization_unit,
        "version": config.version,
    }


def tracking_payload(tracking: ProductTracking, product: Product | None) -> dict[str, Any]:
    return {
        "product_id": tracking.product_id,
        "product_uuid": product.uuid if product else None,
        "stable_key": f"product:{product.uuid}" if product and product.uuid else None,
        "source_name": tracking.source_name_legacy or (product.nome_canonico if product else None),
        "enabled": bool(tracking.enabled),
        "version": tracking.version,
    }


def global_alias_conflict(
    db: Session, normalized_name: str, candidate_id: int | None = None
) -> bool:
    """Conflitto alias globale come nel catalogo, per config/tracking.

    Confermato valido verso altra identità (archiviata inclusa, dopo
    risoluzione predecessore merged -> successore) o rejected valido
    verso il candidato blocca l'attribuzione per nome. Rejected verso
    altra identità non blocca il candidato pulito. Senza candidato,
    alias confermati verso più identità, verso un archiviato o insieme
    a un rejected sulla stessa identità sono ambigui.
    """
    normalized = normalize_text(normalized_name or "")
    if not normalized:
        return False
    today = datetime.now(UTC).date()
    confirmed: set[int] = set()
    confirmed_archived: set[int] = set()
    rejected: set[int] = set()
    for alias in db.scalars(
        select(ProductAlias).where(
            ProductAlias.normalized == normalized,
            ProductAlias.scope == "global",
            ProductAlias.supplier_id.is_(None),
            ProductAlias.status.in_(("confirmed", "rejected")),
        )
    ).all():
        if (alias.valid_from and alias.valid_from > today) or (
            alias.valid_to and alias.valid_to < today
        ):
            continue
        candidate = db.get(Product, alias.product_id)
        resolved = resolve_active_product(db, candidate) if candidate else None
        if resolved is None:
            continue
        if alias.status == "rejected":
            rejected.add(resolved.id)
        elif resolved.status == "archived":
            confirmed.add(resolved.id)
            confirmed_archived.add(resolved.id)
        elif resolved.status == "active":
            confirmed.add(resolved.id)
    if candidate_id is not None:
        return bool(confirmed - {int(candidate_id)} or int(candidate_id) in rejected)
    return bool(
        len(confirmed) > 1
        or confirmed_archived
        or (confirmed & rejected)
    )


def resolve_product_reference(
    db: Session,
    *,
    product_id: Any = None,
    product_uuid: Any = None,
    source_name: str | None = None,
) -> Product | None:
    """Risoluzione stabile prima, nome legacy solo come fallback univoco.

    Riferimenti espliciti incoerenti o di tipo sbagliato sono respinti:
    UUID bogus non ricade su ID/nome, UUID A + ID B non sceglie A, bool/float
    non diventano ID 1.
    """
    product: Product | None = None
    by_uuid: Product | None = None
    by_id: Product | None = None
    if product_uuid not in (None, ""):
        if canonical_uuid(product_uuid) is None:
            return None
        by_uuid = db.scalar(select(Product).where(Product.uuid == product_uuid))
        if by_uuid is None:
            return None
    if product_id not in (None, ""):
        if isinstance(product_id, bool) or not isinstance(product_id, int):
            # Le query HTTP arrivano già int; JSON float/stringhe non sono ID.
            if not (isinstance(product_id, str) and product_id.strip().isdigit()):
                return None
            product_id = int(product_id.strip())
        by_id = db.get(Product, int(product_id))
        if by_id is None:
            return None
    if by_uuid is not None and by_id is not None:
        active_uuid = resolve_active_product(db, by_uuid)
        active_id = resolve_active_product(db, by_id)
        if active_uuid is None or active_id is None or active_uuid.id != active_id.id:
            return None
    product = by_uuid or by_id
    if product is not None and source_name:
        normalized_source = normalize_text(str(source_name))
        active = resolve_active_product(db, product)
        coherent_names = {
            normalize_text(product.nome_canonico or ""),
            product.nome_normalizzato or "",
        }
        if active is not None:
            coherent_names.add(normalize_text(active.nome_canonico or ""))
            coherent_names.add(active.nome_normalizzato or "")
            for legacy_source in db.scalars(
                select(ProductConfig.source_name_legacy).where(ProductConfig.product_id == active.id)
            ).all():
                if legacy_source:
                    coherent_names.add(normalize_text(legacy_source))
            for legacy_source in db.scalars(
                select(ProductTracking.source_name_legacy).where(ProductTracking.product_id == active.id)
            ).all():
                if legacy_source:
                    coherent_names.add(normalize_text(legacy_source))
            for alias in db.scalars(
                select(ProductAlias).where(
                    ProductAlias.product_id == active.id,
                    ProductAlias.normalized == normalized_source,
                    ProductAlias.status == "confirmed",
                )
            ).all():
                if _alias_valid(alias):
                    coherent_names.add(alias.normalized)
        if normalized_source not in coherent_names:
            return None
        if active is not None and global_alias_conflict(
            db, normalized_source, active.id
        ):
            # Nome sorgente con alias globale verso altra identità/
            # archiviato o rejected verso questo prodotto: come nel
            # catalogo, il riferimento esplicito non sblocca quel nome.
            return None
    if product is None and source_name:
        normalized = normalize_text(source_name)
        candidates: dict[int, Product] = {}
        exact_products = db.scalars(
            select(Product).where(
                Product.status.in_(("active", "merged", "archived")),
                or_(
                    Product.nome_normalizzato == normalized,
                    func.lower(Product.nome_canonico) == source_name.strip().lower(),
                ),
            )
        ).all()
        distinct_exact: set[tuple[str, int]] = set()
        for candidate in exact_products:
            names = {candidate.nome_normalizzato or "", normalize_text(candidate.nome_canonico or "")}
            if normalized not in names:
                continue
            active = resolve_active_product(db, candidate)
            if candidate.status == "archived" or (active is not None and active.status == "archived"):
                distinct_exact.add(("archived", candidate.id))
            elif active is not None and active.status == "active":
                candidates[active.id] = active
                distinct_exact.add(("active", active.id))
        if len(distinct_exact) > 1:
            # Omonimo attivo+archiviato (o più attivi): il solo nome è
            # ambiguo, mai scrivere/leggere sull'attivo per conto
            # dell'archiviato. Serve riferimento UUID/id univoco.
            return None
        if len(candidates) != 1:
            # Alias globale confermato univoco come secondo fallback.
            alias_products: dict[int, Product] = {}
            for alias in db.scalars(
                select(ProductAlias).where(
                    ProductAlias.normalized == normalized,
                    ProductAlias.scope == "global",
                    ProductAlias.supplier_id.is_(None),
                    ProductAlias.status == "confirmed",
                )
            ).all():
                if not _alias_valid(alias):
                    continue
                candidate = db.get(Product, alias.product_id)
                active = resolve_active_product(db, candidate) if candidate else None
                if active is not None and active.status == "active":
                    alias_products[active.id] = active
            candidates = alias_products
        if len(candidates) == 1:
            candidate = next(iter(candidates.values()))
            if global_alias_conflict(db, normalized, candidate.id):
                # Alias globale confermato verso archiviato/altra
                # identità o rejected verso il candidato: fail-closed
                # anche se il nome canonico/alias attivo è univoco.
                return None
            product = candidate
    if product is None:
        return None
    active = resolve_active_product(db, product)
    return active if active is not None and active.status == "active" else None


class _ConfigDict(dict):
    """Dict config con indice normalizzato precalcolato (niente scan per riga).

    ``normalized_index`` vale ``None`` quando esistono solo varianti
    normalizzate ambigue: in quel caso il fallback prudente è nessuna
    config. Una chiave legacy esatta, invece, vince sempre sulle varianti.
    """

    normalized_index: dict[str, dict[str, Any] | None]
    stable_included: bool = False


def _legacy_json_setting(db: Session, key: str) -> dict[str, Any]:
    setting = db.get(AppSetting, key)
    try:
        value = json.loads(setting.value) if setting and setting.value else {}
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _product_name_index(db: Session) -> dict[str, Any]:
    """Indice leggero prodotti per config/tracking stabili.

    I conteggi nome includono attivi E archiviati (identità risolte dai
    predecessori merged): un archiviato omonimo filtrato dal catalogo non
    sblocca mai il fallback per nome sull'attivo.
    """
    rows = db.execute(
        select(
            Product.id, Product.uuid, Product.nome_canonico, Product.status,
            Product.merged_into_id, Product.identity_state,
        )
    ).all()
    by_id = {
        int(pid): SimpleNamespace(
            id=int(pid), uuid=uuid_value, nome_canonico=name, status=status,
            merged_into_id=merged_into_id, identity_state=identity_state,
        )
        for pid, uuid_value, name, status, merged_into_id, identity_state in rows
    }

    def resolved(product):
        seen: set[int] = set()
        current = product
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen:
                return None
            seen.add(current.id)
            current = by_id.get(int(current.merged_into_id))
        return current

    active_by_id: dict[int, Any] = {}
    resolved_by_id: dict[int, Any] = {}
    resolved_by_uuid: dict[str, Any] = {}
    name_products: dict[str, dict[int, Any]] = defaultdict(dict)
    for product in by_id.values():
        target = resolved(product)
        if target is None:
            continue
        resolved_by_id[product.id] = target
        if product.uuid:
            resolved_by_uuid[str(product.uuid)] = target
        if target.status == "active":
            active_by_id[product.id] = target
        if target.status in {"active", "archived"}:
            normalized = normalize_text(target.nome_canonico or "")
            if normalized:
                name_products[normalized][target.id] = target
    canonical_counts = Counter({
        name: len(products) for name, products in name_products.items()
    })
    return {
        "active_by_id": active_by_id,
        "resolved_by_id": resolved_by_id,
        "resolved_by_uuid": resolved_by_uuid,
        "name_products": dict(name_products),
        "canonical_counts": canonical_counts,
    }


def _active_product_map(db: Session) -> tuple[dict[int, Any], Counter]:
    index = _product_name_index(db)
    return index["active_by_id"], index["canonical_counts"]


def _explicit_legacy_owner(value: Any, index: dict[str, Any]):
    """(ha_riferimento_esplicito, prodotto_risolto_o_None)."""
    if not isinstance(value, dict):
        return False, None
    explicit_uuid = value.get("product_uuid")
    explicit_id = value.get("product_id")
    if explicit_uuid not in (None, ""):
        return True, index["resolved_by_uuid"].get(str(explicit_uuid))
    if explicit_id not in (None, ""):
        if isinstance(explicit_id, bool) or not isinstance(explicit_id, int):
            return True, None
        return True, index["resolved_by_id"].get(int(explicit_id))
    return False, None


def _normalized_key_index(out: dict[str, Any]) -> dict[str, set[str]]:
    index: dict[str, set[str]] = defaultdict(set)
    for key in out:
        if not str(key).startswith("product:"):
            index[normalize_text(str(key))].add(str(key))
    return index


def _pop_normalized_keys(out: dict[str, Any], index: dict[str, set[str]], normalized: str) -> None:
    for key in index.pop(normalized, set()):
        out.pop(key, None)


def _global_alias_conflict_checker(db: Session, index: dict[str, Any]):
    """Checker batch conflitti alias globale (una query per snapshot).

    Stessa semantica di :func:`global_alias_conflict`: confermato valido
    verso altra identità (archiviata inclusa, predecessore risolto) o
    rejected valido verso il candidato blocca la chiave-nome; senza
    candidato, confermati multipli/archiviati o confermato+rejected
    sulla stessa identità sono ambigui. La chiave stabile UUID resta.
    """
    today = datetime.now(UTC).date()
    confirmed: dict[str, set[int]] = defaultdict(set)
    confirmed_archived: dict[str, set[int]] = defaultdict(set)
    rejected: dict[str, set[int]] = defaultdict(set)
    for normalized, product_id, status, valid_from, valid_to in db.execute(
        select(
            ProductAlias.normalized, ProductAlias.product_id,
            ProductAlias.status, ProductAlias.valid_from, ProductAlias.valid_to,
        ).where(
            ProductAlias.scope == "global",
            ProductAlias.supplier_id.is_(None),
            ProductAlias.status.in_(("confirmed", "rejected")),
        )
    ).all():
        if (valid_from and valid_from > today) or (valid_to and valid_to < today):
            continue
        owner = index["resolved_by_id"].get(int(product_id))
        if owner is None:
            continue
        if status == "rejected":
            rejected[normalized].add(owner.id)
        elif owner.status == "archived":
            confirmed[normalized].add(owner.id)
            confirmed_archived[normalized].add(owner.id)
        elif owner.status == "active":
            confirmed[normalized].add(owner.id)

    def conflict(normalized: str, candidate_id: int | None = None) -> bool:
        if not normalized:
            return False
        if candidate_id is not None:
            return bool(
                confirmed.get(normalized, set()) - {int(candidate_id)}
                or int(candidate_id) in rejected.get(normalized, set())
            )
        return bool(
            len(confirmed.get(normalized, set())) > 1
            or confirmed_archived.get(normalized)
            or (confirmed.get(normalized, set()) & rejected.get(normalized, set()))
        )

    def any_valid(normalized: str) -> bool:
        """Nome già legato a un'identità da alias valido confirmed/rejected."""
        return bool(confirmed.get(normalized) or rejected.get(normalized))

    conflict.any_valid = any_valid  # type: ignore[attr-defined]
    return conflict


def stable_product_configs(db: Session, *, include_stable: bool = True) -> dict[str, dict[str, Any]]:
    """Config JSON legacy + chiavi stabili ``product:<uuid>`` dalla tabella.

    Con ``include_stable=False`` (off/shadow nei calcoli economici) resta solo
    il JSON legacy. Il successore ha priorità sul predecessore; nomi duplicati
    non espongono chiave-nome ambigua e vecchie chiavi dopo rinomina sono rimosse.
    """
    configs = _legacy_json_setting(db, "product_configs")
    out = _ConfigDict({str(key): value for key, value in configs.items() if isinstance(value, dict)})
    out.stable_included = bool(include_stable)
    if include_stable:
        index = _product_name_index(db)
        active_by_id, canonical_counts = index["active_by_id"], index["canonical_counts"]
        alias_conflict = _global_alias_conflict_checker(db, index)
        # Fallback legacy per nome solo se univoco su attivi+archiviati
        # e senza alias globale in conflitto: UUID stabile resta, la
        # chiave-nome/name_key_unique sotto conflitto non si espone.
        # Riga con riferimento esplicito ignoto/archiviato/incoerente: mai
        # eredità sull'attivo omonimo.
        for key in list(out):
            value = out[key]
            if key.startswith("product:"):
                owner = index["resolved_by_uuid"].get(key.removeprefix("product:"))
                if owner is None or owner.status != "active":
                    out.pop(key, None)
                else:
                    canonical_normalized = normalize_text(owner.nome_canonico or "")
                    annotated = dict(value)
                    annotated.update({
                        "product_id": owner.id, "product_uuid": owner.uuid,
                        "stable_key": f"product:{owner.uuid}",
                        "name_key_unique": bool(
                            canonical_counts.get(canonical_normalized, 0) == 1
                            and not alias_conflict(canonical_normalized, owner.id)
                        ),
                    })
                    out[key] = annotated
                continue
            normalized_key = normalize_text(key)
            has_explicit, owner = _explicit_legacy_owner(value, index)
            if has_explicit:
                if (
                    owner is None or owner.status != "active"
                    or normalized_key != normalize_text(owner.nome_canonico or "")
                    or set(index["name_products"].get(normalized_key, {})) != {owner.id}
                ):
                    out.pop(key, None)
                    continue
            else:
                candidates = index["name_products"].get(normalized_key, {})
                if len(candidates) > 1:
                    out.pop(key, None)
                    continue
                if len(candidates) == 1:
                    owner = next(iter(candidates.values()))
                    if owner.status != "active":
                        out.pop(key, None)
                        continue
                else:
                    owner = None
            annotated = dict(value)
            if owner is not None:
                name_usable = not alias_conflict(normalized_key, owner.id)
                annotated.update({
                    "product_id": owner.id, "product_uuid": owner.uuid,
                    "name_key_unique": name_usable, "name_fallback": "legacy_unique",
                })
                if name_usable:
                    out[key] = annotated
                else:
                    out.pop(key, None)
                stable_key = f"product:{owner.uuid}" if owner.uuid else None
                if stable_key and stable_key not in out:
                    out[stable_key] = annotated
            elif alias_conflict(normalized_key) or alias_conflict.any_valid(normalized_key):
                # Legacy dichiarato sotto alias globale valido/ambiguo:
                # il nome è legato a un'identità, nessuna chiave-nome
                # legacy utilizzabile in on/preview.
                out.pop(key, None)
            else:
                annotated.update({"name_key_unique": False, "name_fallback": "legacy_declared"})
                out[key] = annotated
        rows = []
        for config in db.scalars(select(ProductConfig)).all():
            product = active_by_id.get(config.product_id)
            if product is None or canonical_uuid(product.uuid) is None:
                continue
            rows.append((config.product_id != product.id, config, product))
        key_index = _normalized_key_index(out)
        for _is_predecessor, config, product in sorted(rows, key=lambda item: not item[0]):
            payload = config_payload(config, product)
            payload["product_id"] = product.id
            canonical_normalized = normalize_text(product.nome_canonico or "")
            payload["name_key_unique"] = bool(
                canonical_counts.get(canonical_normalized, 0) == 1
                and not alias_conflict(canonical_normalized, product.id)
            )
            out[payload["stable_key"]] = payload
            source = config.source_name_legacy
            if source and normalize_text(source) != canonical_normalized:
                _pop_normalized_keys(out, key_index, normalize_text(source))
            if payload["name_key_unique"]:
                out[product.nome_canonico] = payload
                key_index[canonical_normalized] = {product.nome_canonico}
            else:
                _pop_normalized_keys(out, key_index, canonical_normalized)
    out.normalized_index = {}
    for key, value in out.items():
        if key.startswith("product:") or not isinstance(value, dict):
            continue
        normalized = normalize_text(key)
        if normalized in out.normalized_index and out.normalized_index[normalized] is not value:
            # Solo varianti ambigue: nessuna config normalizzata. La chiave
            # esatta resta in ``out`` e viene cercata prima dell'indice.
            out.normalized_index[normalized] = None
        elif normalized not in out.normalized_index:
            out.normalized_index[normalized] = value
    return out


def stable_product_tracking(db: Session, *, include_stable: bool = True) -> dict[str, Any]:
    out: dict[str, Any] = dict(_legacy_json_setting(db, "product_tracking"))
    if not include_stable:
        return out
    index = _product_name_index(db)
    active_by_id, canonical_counts = index["active_by_id"], index["canonical_counts"]
    alias_conflict = _global_alias_conflict_checker(db, index)
    for key in list(out):
        value = out[key]
        key = str(key)
        enabled = bool(value.get("enabled")) if isinstance(value, dict) else bool(value)
        if key.startswith("product:"):
            owner = index["resolved_by_uuid"].get(key.removeprefix("product:"))
            if owner is None or owner.status != "active":
                out.pop(key, None)
            elif isinstance(value, dict):
                canonical_normalized = normalize_text(owner.nome_canonico or "")
                out[key] = {
                    **value, "product_id": owner.id, "product_uuid": owner.uuid,
                    "stable_key": f"product:{owner.uuid}",
                    "name_key_unique": bool(
                        canonical_counts.get(canonical_normalized, 0) == 1
                        and not alias_conflict(canonical_normalized, owner.id)
                    ),
                }
            continue
        normalized_key = normalize_text(key)
        has_explicit, owner = _explicit_legacy_owner(value, index)
        if has_explicit:
            if (
                owner is None or owner.status != "active"
                or normalized_key != normalize_text(owner.nome_canonico or "")
                or set(index["name_products"].get(normalized_key, {})) != {owner.id}
            ):
                out.pop(key, None)
            elif alias_conflict(normalized_key, owner.id):
                out.pop(key, None)
                if enabled and owner.uuid:
                    out.setdefault(f"product:{owner.uuid}", {
                        "enabled": True, "product_id": owner.id,
                        "product_uuid": owner.uuid,
                        "stable_key": f"product:{owner.uuid}",
                        "source_name": key, "name_fallback": "legacy_unique",
                        "name_key_unique": False,
                    })
            continue
        candidates = index["name_products"].get(normalized_key, {})
        if len(candidates) > 1:
            out.pop(key, None)
        elif len(candidates) == 1 and next(iter(candidates.values())).status != "active":
            out.pop(key, None)
        elif len(candidates) == 1:
            owner = next(iter(candidates.values()))
            if alias_conflict(normalized_key, owner.id):
                out.pop(key, None)
                if enabled and owner.uuid:
                    out.setdefault(f"product:{owner.uuid}", {
                        "enabled": True, "product_id": owner.id,
                        "product_uuid": owner.uuid,
                        "stable_key": f"product:{owner.uuid}",
                        "source_name": key, "name_fallback": "legacy_unique",
                        "name_key_unique": False,
                    })
        elif alias_conflict(normalized_key) or alias_conflict.any_valid(normalized_key):
            out.pop(key, None)
    rows = []
    for item in db.scalars(select(ProductTracking)).all():
        product = active_by_id.get(item.product_id)
        if product is None or canonical_uuid(product.uuid) is None:
            continue
        rows.append((item.product_id != product.id, item, product))
    key_index = _normalized_key_index(out)
    for _is_predecessor, item, product in sorted(rows, key=lambda item: not item[0]):
        payload = tracking_payload(item, product)
        payload["product_id"] = product.id
        canonical_normalized = normalize_text(product.nome_canonico or "")
        payload["name_key_unique"] = bool(
            canonical_counts.get(canonical_normalized, 0) == 1
            and not alias_conflict(canonical_normalized, product.id)
        )
        out[payload["stable_key"]] = payload
        source = item.source_name_legacy
        if source and normalize_text(source) != canonical_normalized:
            _pop_normalized_keys(out, key_index, normalize_text(source))
        if payload["name_key_unique"]:
            if item.enabled:
                out[product.nome_canonico] = True
                key_index[canonical_normalized] = {product.nome_canonico}
            else:
                _pop_normalized_keys(out, key_index, canonical_normalized)
        else:
            _pop_normalized_keys(out, key_index, canonical_normalized)
    return out


def config_for_product_or_row(
    db: Session | None,
    configs: dict[str, Any],
    *,
    product: Product | None,
    description: str | None = None,
    allow_stable: bool = True,
) -> dict[str, Any] | None:
    """Config stabile per prodotto, poi fallback JSON legacy per nome.

    Se il prodotto è noto non si ricade sulla config di un altro prodotto;
    in off/shadow (``allow_stable=False``) vale solo il JSON legacy. Nel
    legacy la chiave esatta vince sulle varianti normalizzate; se esistono
    solo varianti ambigue, prudentemente non viene scelta nessuna config.
    """
    if product is not None and allow_stable:
        active = resolve_active_product(db, product) if db is not None else product
        active = active or product
        stable_key = f"product:{active.uuid}" if canonical_uuid(active.uuid) else None
        if stable_key and isinstance(configs.get(stable_key), dict):
            return configs[stable_key]
        if not getattr(configs, "stable_included", False) and db is not None:
            config = db.get(ProductConfig, active.id)
            if config is not None:
                return config_payload(config, active)
        # Fallback legacy in `on`: solo chiave nome/descrizione univoca o
        # dichiarata. Lo snapshot stable_included è già potato da omonimi
        # attivi/archiviati e riferimenti ignoti; un dict manuale viene
        # verificato sul DB una volta per chiamata.
        for name in dict.fromkeys(
            value for value in (active.nome_canonico, description) if value
        ):
            value = configs.get(name)
            if not isinstance(value, dict):
                index = getattr(configs, "normalized_index", None)
                if isinstance(index, dict):
                    value = index.get(normalize_text(name))
            if not isinstance(value, dict):
                continue
            if value.get("product_uuid") and str(value["product_uuid"]) != str(active.uuid):
                continue
            if value.get("product_id") is not None and value.get("product_id") != active.id:
                continue
            if getattr(configs, "stable_included", False):
                # Snapshot già potato da omonimi e alias globali in
                # conflitto: la chiave-nome rimasta è utilizzabile.
                return value
            if db is None:
                # Senza DB solo riferimento esplicito coerente, mai
                # name_key_unique/name_fallback autodichiarati.
                if value.get("product_uuid") == active.uuid or value.get("product_id") == active.id:
                    return value
                continue
            # Dict manuale: verifica reale su DB. Nome canonico o
            # descrizione con alias globale in conflitto, omonimi
            # attivo/archiviato o canonico di altro prodotto: rifiutato
            # anche con riferimento esplicito (resta solo UUID stabile).
            normalized_name = normalize_text(name)
            if global_alias_conflict(db, normalized_name, active.id):
                continue
            index = _product_name_index(db)
            candidates = set(index["name_products"].get(normalized_name, {}))
            if candidates == {active.id}:
                return {**value, "name_key_unique": True, "name_fallback": "legacy_unique"}
            if not candidates and normalized_name != normalize_text(active.nome_canonico or ""):
                return {**value, "name_key_unique": False, "name_fallback": "legacy_declared"}
        return None
    names: list[str] = []
    if product is not None and product.nome_canonico:
        names.append(product.nome_canonico)
    if description:
        names.append(description)
    # 1) Chiave legacy esatta del nome canonico, come nel comportamento
    # pre-identità; poi descrizione esatta. Entrambe vincono sulle varianti
    # normalizzate ambigue.
    exact_names = names
    for name in dict.fromkeys(exact_names):
        value = configs.get(name)
        if isinstance(value, dict):
            return value
    # 2) Variante normalizzata solo se univoca.
    index = getattr(configs, "normalized_index", None)
    for name in names:
        normalized = normalize_text(name)
        if isinstance(index, dict):
            value = index.get(normalized)
            if isinstance(value, dict):
                return value
            continue
        candidates: list[dict[str, Any]] = []
        for source_name, config in configs.items():
            if str(source_name).startswith("product:"):
                continue
            if isinstance(config, dict) and normalize_text(str(source_name)) == normalized:
                if all(config is not existing for existing in candidates):
                    candidates.append(config)
        if len(candidates) == 1:
            return candidates[0]
    return None

def central_identity_contract(
    *,
    mode: str,
    row: InvoiceRow,
    match: InvoiceRowMatch | None,
    product: Product | None,
    supplier: Supplier | None = None,
) -> dict[str, Any]:
    """Contratto payload centrale retrocompatibile.

    Il gateway attuale ignora i campi extra e continua a usare
    ``descrizione_originale``/nome come fallback. Nessuna migrazione Supabase
    viene applicata in PR 4: UUID/stato sono preparati per la PR centrale.
    """
    payload = row_identity_payload(mode=mode, row=row, match=match, product=product, supplier=supplier)
    applied = bool(
        mode == "on" and payload.get("reliable")
        and canonical_uuid(payload.get("product_uuid"))
        and payload.get("identity_state") == "confirmed"
        and str(payload.get("canonical_name") or "").strip()
    )
    candidate_name = (
        payload.get("candidate_canonical_name") or payload.get("canonical_name")
    )
    # Candidato dichiarato solo dove il validatore lo accetta: shadow con
    # match applicato affidabile (preview) o suggested verso prodotto
    # attivo confermato. Conflict/rejected/provisional/legacy/archived/
    # unknown non espongono candidato nel contratto reale.
    candidate_allowed = bool(
        not applied
        and payload.get("product_status") == "active"
        and payload.get("identity_state") == "confirmed"
        and str(candidate_name or "").strip()
        and (
            (mode == "shadow" and payload.get("state") in RELIABLE_MATCH_STATUSES)
            or payload.get("state") == "suggested"
        )
    )
    candidate_uuid = (
        canonical_uuid(payload.get("candidate_product_uuid") or payload.get("product_uuid"))
        if candidate_allowed else None
    )
    if candidate_uuid is None:
        candidate_name = None
    would_be = bool(
        candidate_uuid
        and payload.get("would_be_reliable")
        and (
            (mode == "shadow" and payload.get("state") in RELIABLE_MATCH_STATUSES)
            or (payload.get("match_status") == "suggested" and payload.get("band") == "auto_high")
        )
    )
    would_include = bool(
        applied
        or (would_be and mode == "shadow" and payload.get("state") in RELIABLE_MATCH_STATUSES)
    )
    state = payload.get("state") or ("legacy" if mode == "off" else "unknown")
    if would_include or mode == "off":
        exclusion_reason = None
    elif state in {"suggested", "conflict", "rejected", "legacy_unknown", "archived", "provisional", "legacy"}:
        exclusion_reason = identity_state_reason(state)
    else:
        exclusion_reason = "central_identity_unverified"
    return {
        "contract_version": CENTRAL_IDENTITY_CONTRACT_VERSION,
        "mode": mode,
        "state": state,
        # Solo identità applicata e affidabile in `on` può diventare chiave
        # centrale; suggeriti/shadow restano candidati dichiarati a parte.
        "product_uuid": payload.get("product_uuid") if applied else None,
        "candidate_product_uuid": candidate_uuid,
        "canonical_name": payload.get("canonical_name") if applied else row.descrizione_originale,
        "candidate_canonical_name": candidate_name,
        "fallback_name": row.descrizione_originale,
        "identity_state": payload.get("identity_state"),
        "product_status": payload.get("product_status"),
        "match_status": payload.get("match_status") or "unmatched",
        "match_band": payload.get("band") or "unmatched",
        "match_method": payload.get("match_method"),
        "match_score": payload.get("match_score"),
        "reliable": bool(applied),
        "applied": bool(applied),
        "would_be_reliable": would_be,
        "would_include_in_on": would_include,
        "exclusion_reason": exclusion_reason,
        "supplier_id_local": supplier.id if supplier else None,
        "supplier_code": row.codice_articolo_fornitore,
        "supplier_code_normalized": row.codice_articolo_normalizzato,
    }


def identity_coverage_diagnostics(db: Session) -> dict[str, Any]:
    """Copertura identità per Fase 0 con aggregati SQL (niente ORM totale)."""
    mode = get_product_identity_mode(db)
    today = datetime.now(UTC).date()
    product_condition = or_(
        InvoiceRowPolicy.analysis_status.is_(None),
        InvoiceRowPolicy.analysis_status == "product",
    )
    band_expr = func.json_extract(InvoiceRowMatch.evidence_json, "$.band")
    grouped = db.execute(
        select(
            InvoiceRowMatch.status,
            band_expr,
            InvoiceRowMatch.product_id,
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(InvoiceRow.totale_riga), 0),
            func.coalesce(func.sum(func.abs(InvoiceRow.totale_riga)), 0),
            func.sum(case((InvoiceRow.codice_articolo_normalizzato.is_not(None), 1), else_=0)),
        )
        .select_from(InvoiceRow)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .where(product_condition)
        .group_by(InvoiceRowMatch.status, band_expr, InvoiceRowMatch.product_id)
    ).all()
    # Predecessore merged -> successore attivo, con sole colonne leggere.
    product_map = {
        int(pid): SimpleNamespace(
            id=int(pid), uuid=uuid_value, status=status,
            merged_into_id=merged_into_id, identity_state=identity_state,
            nome_canonico=canonical_name,
        )
        for pid, uuid_value, status, merged_into_id, identity_state, canonical_name in db.execute(
            select(
                Product.id, Product.uuid, Product.status,
                Product.merged_into_id, Product.identity_state,
                Product.nome_canonico,
            )
        ).all()
    }

    def resolved_product(product_id):
        seen = set()
        current = product_map.get(int(product_id)) if product_id else None
        while current is not None and current.status == "merged" and current.merged_into_id:
            if current.id in seen or int(current.merged_into_id) == current.id:
                return None
            seen.add(current.id)
            current = product_map.get(int(current.merged_into_id))
        return current

    entries: list[dict[str, Any]] = []
    by_state: dict[str, dict[str, Any]] = {}
    total_rows = 0
    rows_with_code = 0
    for status, band, match_product_id, count, spend, abs_spend, code_count in grouped:
        resolved = resolved_product(match_product_id)
        product_status = resolved.status if resolved else None
        product_uuid = resolved.uuid if resolved else None
        count = int(count or 0)
        total_rows += count
        rows_with_code += int(code_count or 0)
        status = str(status or "unmatched")
        band = str(band or status)
        if status == "confirmed":
            state = "confirmed"
        elif status == "auto_high":
            state = "auto_high"
        elif status == "suggested" or band.startswith("suggested") or band == "variant_candidate":
            state = "suggested"
        elif status in {"conflict", "rejected", "legacy_unknown"}:
            state = status
        else:
            state = "unknown"
        identity_state = str(getattr(resolved, "identity_state", "") or "") or None
        usable = (
            product_status == "active" and identity_state == "confirmed"
            and canonical_uuid(product_uuid) is not None
            # Canonico vuoto: stessa semantica identity_product_usable,
            # mai incluso nella fotografia would-include.
            and isinstance(getattr(resolved, "nome_canonico", None), str)
            and bool(resolved.nome_canonico.strip())
        )
        if state in RELIABLE_MATCH_STATUSES | {"suggested"} and not usable:
            if product_status == "archived":
                state = "archived"
            elif product_status == "active" and identity_state in {"provisional", "legacy"}:
                state = identity_state
            elif state in RELIABLE_MATCH_STATUSES:
                state = "unknown"
        # Fotografia "se fosse on": suggested/auto_high in shadow non è incluso.
        included = bool(status in RELIABLE_MATCH_STATUSES and usable)
        reason = None
        if not included:
            reason = {
                "suggested": "identity_suggested",
                "conflict": "identity_conflict",
                "rejected": "identity_rejected",
                "legacy_unknown": "identity_legacy_unknown",
                "archived": "identity_archived",
                "provisional": "identity_provisional",
                "legacy": "identity_legacy_not_confirmed",
            }.get(state, "identity_unknown")
        # Aggregati SQL già risolti verso il successore attivo.
        entries.append({
            "state": state, "rows": count, "spend": Decimal(str(spend or 0)),
            "abs_spend": Decimal(str(abs_spend or 0)), "included": included, "reason": reason,
        })
        item = by_state.setdefault(state, {"state": state, "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})
        item["rows"] += count
        item["spend_eur"] += Decimal(str(spend or 0))
        item["absolute_spend_eur"] += Decimal(str(abs_spend or 0))

    included_rows = sum(item["rows"] for item in entries if item["included"])
    included_spend = sum((item["abs_spend"] for item in entries if item["included"]), Decimal("0"))
    total_abs = sum((item["abs_spend"] for item in entries), Decimal("0"))
    confirmed = [item for item in entries if item["included"] and item["state"] == "confirmed"]
    auto = [item for item in entries if item["included"] and item["state"] == "auto_high"]
    excluded_buckets: dict[str, dict[str, Any]] = {}
    for item in entries:
        if item["included"]:
            continue
        bucket = excluded_buckets.setdefault(item["reason"], {"reason": item["reason"], "rows": 0, "spend_eur": Decimal("0"), "absolute_spend_eur": Decimal("0")})
        bucket["rows"] += item["rows"]
        bucket["spend_eur"] += item["spend"]
        bucket["absolute_spend_eur"] += item["abs_spend"]
    excluded = [
        {"reason": b["reason"], "rows": b["rows"], "spend_eur": _money(b["spend_eur"]), "absolute_spend_eur": _money(b["absolute_spend_eur"])}
        for b in sorted(excluded_buckets.values(), key=lambda x: (-x["rows"], x["reason"]))
    ]

    def pct(part: Any, total: Any) -> float:
        return round(float(part) * 100 / float(total), 2) if total else 0.0

    suggested_rows = sum(
        item["rows"] for item in entries if item["state"] == "suggested"
    )
    preview_excluded_rows = sum(item["rows"] for item in excluded)
    preview_excluded_spend = _money(
        sum((Decimal(str(item["absolute_spend_eur"])) for item in excluded), Decimal("0"))
    )
    coverage = {
        **identity_mode_semantics(mode),
        "applied": mode == "on",
        "total_rows": total_rows,
        "total_absolute_spend_eur": _money(total_abs),
        # off/shadow: included/excluded sono la preview would_include
        # dichiarata (excluded_are_preview); in off i numeri economici
        # legacy includono tutto, esposti a parte come legacy_*.
        "included_rows": included_rows,
        "included_absolute_spend_eur": _money(included_spend),
        "legacy_included_rows": total_rows if mode == "off" else None,
        "legacy_included_absolute_spend_eur": _money(total_abs) if mode == "off" else None,
        "would_include_rows": included_rows,
        "would_include_absolute_spend_eur": _money(included_spend),
        "would_exclude_rows": preview_excluded_rows,
        "would_exclude_absolute_spend_eur": preview_excluded_spend,
        "confirmed_rows": sum(item["rows"] for item in confirmed),
        "confirmed_absolute_spend_eur": _money(sum((item["abs_spend"] for item in confirmed), Decimal("0"))),
        "auto_high_rows": sum(item["rows"] for item in auto),
        "auto_high_absolute_spend_eur": _money(sum((item["abs_spend"] for item in auto), Decimal("0"))),
        "suggested_rows": suggested_rows,
        "proposed_rows": suggested_rows,
        "reliable_percent_rows": pct(included_rows, total_rows),
        "reliable_percent_spend": pct(included_spend, total_abs),
        "confirmed_percent_rows": pct(sum(item["rows"] for item in confirmed), total_rows),
        "auto_high_percent_rows": pct(sum(item["rows"] for item in auto), total_rows),
        "excluded_rows": preview_excluded_rows,
        "excluded_absolute_spend_eur": preview_excluded_spend,
        "excluded": excluded,
        "preview_excluded": excluded,
        # In off/shadow è una fotografia prevista, non un'esclusione applicata.
        "excluded_are_preview": mode != "on",
        "coverage_basis": (
            "preview_would_include_in_on_legacy_applied" if mode == "off"
            else "would_include_in_on" if mode == "shadow" else "included_in_on"
        ),
    }
    by_state_list = [
        {
            "state": item["state"], "rows": item["rows"],
            "percent_rows": pct(item["rows"], total_rows),
            "spend_eur": _money(item["spend_eur"]),
            "absolute_spend_eur": _money(item["absolute_spend_eur"]),
            "percent_spend": pct(item["absolute_spend_eur"], total_abs),
        }
        for item in sorted(by_state.values(), key=lambda x: (-x["rows"], x["state"]))
    ]

    alias_by_status = {
        str(status): int(count)
        for status, count in db.execute(select(ProductAlias.status, func.count()).group_by(ProductAlias.status)).all()
    }
    alias_by_scope = {
        str(scope): int(count)
        for scope, count in db.execute(select(ProductAlias.scope, func.count()).group_by(ProductAlias.scope)).all()
    }
    alias_total = sum(alias_by_status.values())
    date_valid = and_(
        or_(ProductAlias.valid_from.is_(None), ProductAlias.valid_from <= today),
        or_(ProductAlias.valid_to.is_(None), ProductAlias.valid_to >= today),
    )
    alias_validity_row = db.execute(
        select(
            func.coalesce(func.sum(case((ProductAlias.supplier_code_normalized.is_not(None), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
                ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
            ), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.status.in_(("confirmed", "suggested")), date_valid), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.status == "confirmed", date_valid), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(ProductAlias.status == "suggested", date_valid), 1), else_=0)), 0),
            func.coalesce(func.sum(case((ProductAlias.status.in_(("rejected", "superseded")), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.status.in_(("confirmed", "suggested")),
                ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
            ), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.status.in_(("confirmed", "suggested")),
                ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
            ), 1), else_=0)), 0),
            func.coalesce(func.sum(case((and_(
                ProductAlias.status.in_(("confirmed", "suggested")),
                ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
                ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
            ), 1), else_=0)), 0),
        ).select_from(ProductAlias)
    ).one()
    (
        alias_with_code, alias_expired_all, alias_future_all, alias_future_and_expired_all,
        alias_valid, alias_valid_confirmed, alias_valid_suggested, alias_rejected_superseded,
        eligible_expired, eligible_future, eligible_future_and_expired,
    ) = [int(value or 0) for value in alias_validity_row]
    alias_invalid_status = alias_total - sum(
        int(alias_by_status.get(status, 0))
        for status in ("confirmed", "suggested", "rejected", "superseded", "expired")
    )
    # Aggregato SQL per stato/validità: niente materializzazione di tutti
    # gli alias in Python per la diagnostica.
    validity_expr = case(
        (ProductAlias.status == "rejected", "rejected"),
        (ProductAlias.status == "superseded", "superseded"),
        (ProductAlias.status == "expired", "expired"),
        (ProductAlias.status.notin_(("confirmed", "suggested")), "invalid_status"),
        (and_(
            ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today,
            ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today,
        ), "future_and_expired"),
        (and_(ProductAlias.valid_from.is_not(None), ProductAlias.valid_from > today), "future"),
        (and_(ProductAlias.valid_to.is_not(None), ProductAlias.valid_to < today), "expired"),
        else_="valid",
    )
    alias_by_status_and_validity = {
        f"{alias_status}|{validity}": int(count)
        for alias_status, validity, count in db.execute(
            select(ProductAlias.status, validity_expr, func.count())
            .group_by(ProductAlias.status, validity_expr)
        ).all()
    }
    alias_by_validity_state = {
        "valid": alias_valid,
        "expired": eligible_expired - eligible_future_and_expired,
        "future": eligible_future - eligible_future_and_expired,
        "future_and_expired": eligible_future_and_expired,
        "rejected": int(alias_by_status.get("rejected", 0)),
        "superseded": int(alias_by_status.get("superseded", 0)),
        "expired_status": int(alias_by_status.get("expired", 0)),
    }
    # Stati non ammessi e date valide non devono sparire dal totale.
    accounted = sum(alias_by_validity_state.values())
    if alias_total > accounted:
        alias_by_validity_state["invalid_status"] = alias_total - accounted
    valid_alias = and_(
        ProductAlias.status == "confirmed",
        or_(ProductAlias.valid_from.is_(None), ProductAlias.valid_from <= today),
        or_(ProductAlias.valid_to.is_(None), ProductAlias.valid_to >= today),
    )
    # Conflitti su identità risolta: alias verso predecessore merged e
    # verso il suo successore sono la stessa identità, non un conflitto;
    # predecessore di un successore + altro attivo resta conflitto.
    alias_groups: dict[tuple, set[int]] = defaultdict(set)
    code_groups: dict[tuple, set[int]] = defaultdict(set)
    rejected_alias_groups: dict[tuple, set[int]] = defaultdict(set)
    rejected_code_groups: dict[tuple, set[int]] = defaultdict(set)
    # Rejected valido verso predecessore/successore: stessa identità
    # risolta del confirmed, quindi conflitto diagnostico dichiarato.
    rejected_alias = and_(
        ProductAlias.status == "rejected",
        or_(ProductAlias.valid_from.is_(None), ProductAlias.valid_from <= today),
        or_(ProductAlias.valid_to.is_(None), ProductAlias.valid_to >= today),
    )
    for scope, supplier_id, normalized, code, alias_product_id, status in db.execute(
        select(
            ProductAlias.scope, ProductAlias.supplier_id,
            ProductAlias.normalized, ProductAlias.supplier_code_normalized,
            ProductAlias.product_id, ProductAlias.status,
        ).where(or_(valid_alias, rejected_alias)).distinct()
    ).all():
        resolved = resolved_product(alias_product_id)
        resolved_id = resolved.id if resolved is not None else int(alias_product_id)
        if status == "rejected":
            rejected_alias_groups[(scope, supplier_id, normalized)].add(resolved_id)
            if supplier_id is not None and code:
                rejected_code_groups[(supplier_id, code)].add(resolved_id)
            continue
        alias_groups[(scope, supplier_id, normalized)].add(resolved_id)
        if supplier_id is not None and code:
            code_groups[(supplier_id, code)].add(resolved_id)
    alias_rejected_conflicts = sum(
        1 for key, ids in alias_groups.items()
        if ids & rejected_alias_groups.get(key, set())
    )
    code_rejected_conflicts = sum(
        1 for key, ids in code_groups.items()
        if ids & rejected_code_groups.get(key, set())
    )
    alias_conflicts = sum(1 for ids in alias_groups.values() if len(ids) > 1) + alias_rejected_conflicts
    code_conflicts = sum(1 for ids in code_groups.values() if len(ids) > 1) + code_rejected_conflicts

    products_by_status = {
        str(status): int(count)
        for status, count in db.execute(select(Product.status, func.count()).group_by(Product.status)).all()
    }
    products_by_identity = {
        str(state): int(count)
        for state, count in db.execute(select(Product.identity_state, func.count()).group_by(Product.identity_state)).all()
    }
    review_by_status = {
        str(status): int(count)
        for status, count in db.execute(select(ProductReviewItem.status, func.count()).group_by(ProductReviewItem.status)).all()
    }
    open_review = db.execute(
        select(
            func.coalesce(func.sum(ProductReviewItem.impact_rows), 0),
            func.coalesce(func.sum(ProductReviewItem.impact_spend_eur), 0),
        ).where(ProductReviewItem.status.in_(("open", "snoozed")))
    ).one()
    # Actor normalizzati trim/case anche nella funzione diretta:
    # System/AI/matcher/agent/unknown non sono mai umani. Undo è
    # action undo (trim/case) oppure undo_of_id presente, come wrapper.
    _automatic_actors = {"system", "migration", "matcher", "auto", "automatic"}
    _unknown_actors = {
        "", "non_indicato", "non indicato", "unknown", "sconosciuto",
        "ai", "agent", "n/a", "none", "null",
    }
    def _normalized_actor(value) -> str:
        folded = str(value or "").strip().casefold()
        return "non_indicato" if folded in {"", "non indicato"} else folded
    decisions_by_actor: dict[str, int] = {}
    decisions_undo = 0
    decisions_undo_automatic = 0
    for actor, action, undo_of_id, count in db.execute(
        select(
            ProductMatchDecision.actor, ProductMatchDecision.action,
            ProductMatchDecision.undo_of_id, func.count(),
        ).group_by(
            ProductMatchDecision.actor, ProductMatchDecision.action,
            ProductMatchDecision.undo_of_id,
        )
    ).all():
        normalized = _normalized_actor(actor)
        count = int(count or 0)
        decisions_by_actor[normalized] = decisions_by_actor.get(normalized, 0) + count
        if str(action or "").strip().casefold() == "undo" or undo_of_id is not None:
            decisions_undo += count
            if normalized in _automatic_actors:
                decisions_undo_automatic += count
    decisions_by_actor = dict(sorted(decisions_by_actor.items()))
    decisions_total = sum(decisions_by_actor.values())
    decisions_automatic = sum(
        decisions_by_actor.get(actor, 0) for actor in _automatic_actors
    )
    decisions_unknown_actor = sum(
        count for actor, count in decisions_by_actor.items()
        if actor in _unknown_actors or actor == "non_indicato"
    )
    decisions_human = decisions_total - decisions_automatic - decisions_unknown_actor
    config_count = int(db.scalar(select(func.count()).select_from(ProductConfig)) or 0)
    tracking_count = int(db.scalar(select(func.count()).select_from(ProductTracking)) or 0)

    return {
        **coverage,
        "by_state": by_state_list,
        "aliases": {
            "total": alias_total,
            "by_status": alias_by_status,
            "by_scope": alias_by_scope,
            "with_supplier_code": alias_with_code,
            # Date su tutti gli stati: future_and_expired è incluso sia in
            # expired sia in future (sovrapposizione dichiarata); la
            # partizione senza doppi conteggi è by_validity_state.
            "expired": alias_expired_all,
            "future": alias_future_all,
            "future_and_expired": alias_future_and_expired_all,
            "expired_confirmed_suggested": alias_by_validity_state.get("expired", 0),
            "future_confirmed_suggested": alias_by_validity_state.get("future", 0),
            "future_and_expired_confirmed_suggested": eligible_future_and_expired,
            "expired_all_statuses": alias_expired_all,
            "future_all_statuses": alias_future_all,
            "future_and_expired_all_statuses": alias_future_and_expired_all,
            "rejected_superseded": alias_rejected_superseded,
            "valid": alias_valid,
            "valid_confirmed": alias_valid_confirmed,
            "valid_suggested": alias_valid_suggested,
            "invalid_status": alias_invalid_status,
            "invalid": alias_total - alias_valid,
            "by_validity_state": alias_by_validity_state,
            "by_status_and_validity": alias_by_status_and_validity,
            "conflicts": alias_conflicts,
            "rejected_conflicts": alias_rejected_conflicts,
            "supplier_code_conflicts": code_conflicts,
            "supplier_code_rejected_conflicts": code_rejected_conflicts,
        },
        "products": {
            "total": sum(products_by_status.values()),
            "by_status": products_by_status,
            "by_identity_state": products_by_identity,
            "empty_canonical_name": sum(
                1 for product in product_map.values()
                if not (
                    isinstance(product.nome_canonico, str)
                    and product.nome_canonico.strip()
                )
            ),
            "empty_canonical_name_active_confirmed": sum(
                1 for product in product_map.values()
                if product.status == "active"
                and product.identity_state == "confirmed"
                and not (
                    isinstance(product.nome_canonico, str)
                    and product.nome_canonico.strip()
                )
            ),
        },
        "review_items": {
            "total": sum(review_by_status.values()),
            "by_status": review_by_status,
            "open_rows": int(open_review[0] or 0),
            "open_spend_eur": _money(open_review[1]),
        },
        "decisions": {
            "total": decisions_total,
            "human": decisions_human,
            "automatic": decisions_automatic,
            "unknown_actor": decisions_unknown_actor,
            "by_actor": decisions_by_actor,
            # Undo è un sottoinsieme di umane/automatiche, non un terzo
            # gruppo da sommare al totale.
            "undo": decisions_undo,
            "undo_automatic": decisions_undo_automatic,
            "undo_human_or_unknown": decisions_undo - decisions_undo_automatic,
            "undo_is_subset": True,
            "actor_normalization": "trim_casefold_known_non_human",
            "undo_definition": "action_undo_trim_case_or_undo_of_id_present",
        },
        "configs": config_count,
        "tracking": tracking_count,
        "supplier_code_coverage": {
            "rows_with_code": rows_with_code,
            "total_rows": total_rows,
            "percent_rows": pct(rows_with_code, total_rows),
        },
    }
