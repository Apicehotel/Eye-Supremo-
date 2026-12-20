"""Matcher deterministico identità prodotti (Fase 1, PR 2).

Il matcher lavora su cluster di righe fattura e prodotti canonici già
esistenti. Non crea né fonde prodotti, non riscrive descrizioni e non usa
prezzo o LLM come prova di identità.

Semantica del feature flag ``product_identity_v1_mode``:

- ``off``: nessuna generazione e nessuna scrittura del matcher;
- ``shadow``: candidati, alias suggeriti, match proposti e casi
  ``product_review_items`` vengono persistiti, ma
  ``invoice_rows.product_id`` non viene riempito e ricerca/report/catalogo/
  ordini non cambiano;
- ``on``: solo candidati ``confirmed`` (alias/codice già confermati) o
  ``auto_high`` quasi certi possono riempire ``product_id``, con provenienza
  registrata per il rollback tramite flag. I suggeriti restano proposte.

Decisioni umane, rifiuti, alias scaduti/superseded e collegamenti
preesistenti non vengono scavalcati. Gusto, contenuto, confezione, marca,
unità o discriminanti diversi impediscono l'automatismo come stesso
prodotto e producono, quando la base è simile, un candidato variante.
"""
from __future__ import annotations

import hashlib
import json
import threading
import math
import re
import uuid
from collections import Counter, defaultdict
from functools import lru_cache
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace
from typing import Any, Iterable

from rapidfuzz import fuzz
from sqlalchemy import func, insert, or_, select, update
from sqlalchemy.orm import Session

from .db_migrations import normalize_supplier_code
from .models import (
    AppSetting,
    Invoice,
    InvoiceMeta,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductRelationship,
    ProductReviewItem,
    Supplier,
)
from .normalization import like_contains_pattern, normalize_text, normalize_unit, parse_pack
from .product_identity import (
    ensure_alias_identity_fields,
    ensure_product_identity_fields,
    get_product_identity_mode,
    identity_write_lock,
    record_decision,
    set_alias_status,
)
from .product_name_proposals import (
    CanonicalNameProposal,
    PackFormat,
    build_canonical_name_proposal,
    extract_pack_format,
    gtin_evidence,
)
from .product_recognition import name_signature, recognize
from .product_variants import flavors

ALGORITHM_VERSION = "matcher-v3"
_MATCHER_ALGORITHM_VERSIONS = {"matcher-v1", "matcher-v2", ALGORITHM_VERSION}
_MATCHER_METHODS = {
    "deterministic_text", "supplier_code_confirmed",
    "supplier_alias_confirmed", "global_alias_confirmed", "ean_exact",
    "alias_suggested", "alias_not_active", "matcher_unmatched",
    "matcher_conflict", "matcher_variant",
}
_REBUILD_LOCK = threading.RLock()
_FULL_REBUILD_COUNT = 0
_FULL_REBUILD_COUNT_LOCK = threading.Lock()
_FULL_REBUILD_DONE = threading.Event()
_FULL_REBUILD_DONE.set()
_PENDING_INVOICE_IDS: set[int] = set()
_PENDING_LOCK = threading.Lock()
_PENDING_WORKER_RUNNING = threading.Event()
MATCHER_REPORT_KEY = "product_matcher_report"
MAX_CANDIDATES_PER_CLUSTER = 50
AUTO_HIGH_SCORE = Decimal("0.9600")
AUTO_HIGH_MARGIN = Decimal("0.0800")

__all__ = [
    "ALGORITHM_VERSION",
    "MATCHER_REPORT_KEY",
    "Candidate",
    "ProductAttributes",
    "SourceCluster",
    "evaluate_candidate",
    "extract_attributes",
    "full_rebuild_running",
    "matcher_diagnostics",
    "queue_incremental_rebuild",
    "rebuild_product_candidates",
    "rebuild_product_candidates_if_stale",
    "schedule_rebuild_product_candidates_if_stale",
]

_GENERIC_TOKENS = {
    "prodotto", "articolo", "vario", "varie", "assortito", "assortita",
    "generico", "generica", "confezione", "conf", "pezzo", "pezzi", "pz",
    "unita", "unità", "formato", "tipo", "qualita", "qualità",
}
_UNIT_TOKENS = {
    "kg", "g", "gr", "grammi", "l", "lt", "litri", "ml", "cl", "dl",
    "pz", "pezzi", "pcs", "conf", "confezione", "ct", "cf", "sc", "x",
}
_DISCRIMINANT_WORDS = {
    # Materiali, colori e linee: se entrambi presenti e diversi non è
    # prudente trattare i due nomi come stesso articolo acquistabile.
    "carta", "plastica", "vetro", "acciaio", "inox", "alluminio", "legno",
    "ceramica", "porcellana", "silicone", "cotone", "microfibra",
    "bianco", "bianca", "nero", "nera", "rosso", "rossa", "blu", "verde",
    "giallo", "gialla", "trasparente", "naturale", "frizzante", "gassata",
    "integrale", "biologico", "biologica", "light", "zero", "senza",
    "classico", "classica", "extra", "premium", "professionale", "speciale",
}
_CONTENT_TOLERANCE = Decimal("0.005")


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


def _score(value: Decimal | float | int) -> Decimal:
    result = Decimal(str(value))
    if result < 0:
        result = Decimal("0")
    if result > 1:
        result = Decimal("1")
    return result.quantize(Decimal("0.0001"))


def _jsonable(value: Any) -> Any:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value else "0"
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (set, frozenset, tuple)):
        return sorted(_jsonable(item) for item in value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        default=_jsonable,
    )


def _content_in_canonical_unit(
    quantity: Decimal | None, unit: str | None
) -> tuple[Decimal | None, str | None]:
    """Contenuto in g/ml/pz; kg e l restano confrontabili con g e ml."""
    if quantity is None or quantity <= 0 or not unit:
        return None, None
    normalized_unit = normalize_text(str(unit)).replace(" ", "")
    factors: dict[str, tuple[Decimal, str]] = {
        "g": (Decimal("1"), "g"), "gr": (Decimal("1"), "g"),
        "grammo": (Decimal("1"), "g"), "grammi": (Decimal("1"), "g"),
        "kg": (Decimal("1000"), "g"), "hg": (Decimal("100"), "g"),
        "ml": (Decimal("1"), "ml"), "cl": (Decimal("10"), "ml"),
        "dl": (Decimal("100"), "ml"), "l": (Decimal("1000"), "ml"),
        "lt": (Decimal("1000"), "ml"), "litro": (Decimal("1000"), "ml"),
        "litri": (Decimal("1000"), "ml"),
        "pz": (Decimal("1"), "pz"), "pezzo": (Decimal("1"), "pz"),
        "pezzi": (Decimal("1"), "pz"), "pcs": (Decimal("1"), "pz"),
    }
    factor = factors.get(normalized_unit)
    if factor is None:
        return None, None
    return quantity * factor[0], factor[1]


def _unit_dimension(unit: str | None) -> str | None:
    if not unit:
        return None
    normalized, _factor = normalize_unit(unit)
    if normalized == "kg":
        return "massa"
    if normalized == "l":
        return "volume"
    if normalized in {"pz", "confezione", "scatola", "rotolo", "paio"}:
        # Pezzo e confezione non sono la stessa unità di vendita: il prezzo
        # e l'identità acquistabile cambiano anche a parità di contenuto.
        return f"conteggio:{normalized}"
    if normalized == "m":
        return "lunghezza"
    if normalized == "m²":
        return "superficie"
    if normalized == "m³":
        return "volume_solido"
    return normalized


def _valid_gtin(value: str | None) -> str | None:
    """GTIN-8/12/13/14 con checksum valido; altri codici non sono EAN."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) not in {8, 12, 13, 14} or len(set(digits)) == 1:
        return None
    total = 0
    for index, char in enumerate(reversed(digits[:-1])):
        total += int(char) * (3 if index % 2 == 0 else 1)
    check = (10 - total % 10) % 10
    return digits if check == int(digits[-1]) else None


@dataclass(frozen=True)
class ProductAttributes:
    description: str
    normalized: str
    signature: frozenset[str]
    tokens: frozenset[str]
    brand: str | None = None
    category: str | None = None
    subcategory: str | None = None
    flavors: tuple[str, ...] = ()
    content_quantity: Decimal | None = None  # g, ml oppure pz
    content_unit: str | None = None
    pack_count: int | None = None
    sale_unit: str | None = None
    supplier_code: str | None = None
    ean: str | None = None
    discriminants: frozenset[str] = frozenset()
    generic: bool = False
    # Slice «Nomi e valori»: formato con evidenza testuale, evidenza GTIN
    # forte e nome canonico PROPOSTO (mai applicato in automatico). Sono
    # evidenze aggiuntive: non cambiano score, soglie o decisioni del matcher.
    pack_format: PackFormat | None = None
    ean_evidence: tuple[dict, ...] = ()
    canonical_name_proposal: CanonicalNameProposal | None = None

    def evidence(self) -> dict[str, Any]:
        return {
            "normalized": self.normalized,
            "brand": self.brand,
            "category": self.category,
            "subcategory": self.subcategory,
            "flavors": list(self.flavors),
            "content_quantity": _jsonable(self.content_quantity),
            "content_unit": self.content_unit,
            "pack_count": self.pack_count,
            "sale_unit": self.sale_unit,
            "supplier_code": self.supplier_code,
            "ean": self.ean,
            "discriminants": sorted(self.discriminants),
            "generic": self.generic,
            "pack_format": (
                self.pack_format.as_dict() if self.pack_format is not None else None
            ),
            "ean_evidence": list(self.ean_evidence),
            "canonical_name_proposal": (
                self.canonical_name_proposal.as_dict()
                if self.canonical_name_proposal is not None
                else None
            ),
        }


@lru_cache(maxsize=32768)
def _recognition_fields(text: str) -> tuple[str | None, str | None, str | None]:
    recognition = recognize(text)
    return (
        recognition.get("brand"),
        recognition.get("category"),
        recognition.get("subcategory"),
    )


@lru_cache(maxsize=32768)
def _name_signature_cached(text: str) -> frozenset[str]:
    return name_signature(text)


@lru_cache(maxsize=32768)
def _flavors_cached(text: str) -> tuple[str, ...]:
    return tuple(flavors(text))


@lru_cache(maxsize=32768)
def _parse_pack_cached(text: str):
    return parse_pack(text)


@lru_cache(maxsize=32768)
def extract_attributes(
    description: str,
    *,
    brand: str | None = None,
    category: str | None = None,
    subcategory: str | None = None,
    flavor: str | None = None,
    content_quantity: Decimal | None = None,
    content_unit: str | None = None,
    pack_count: int | None = None,
    sale_unit: str | None = None,
    supplier_code: str | None = None,
    product_code: str | None = None,
) -> ProductAttributes:
    """Attributi deterministici da descrizione e campi strutturati.

    I campi strutturati del prodotto prevalgono sull'inferenza dal nome;
    l'assenza resta assenza e non viene trattata come uguaglianza.
    """
    text = str(description or "")
    normalized = normalize_text(text)
    if brand and category and subcategory:
        recognized_brand = recognized_category = recognized_subcategory = None
    else:
        recognized_brand, recognized_category, recognized_subcategory = (
            _recognition_fields(text)
        )
    signature = _name_signature_cached(text)
    tokens = frozenset(
        token
        for token in signature
        if token not in _UNIT_TOKENS and not token.isdigit()
    )

    flavor_values = list(_flavors_cached(text))
    if flavor:
        for item in re.split(r"\s*\+\s*|,|;", str(flavor)):
            item = normalize_text(item)
            if item and item not in flavor_values:
                flavor_values.append(item)

    pack = _parse_pack_cached(text)
    inferred_quantity: Decimal | None = None
    inferred_unit: str | None = None
    if pack.content_in_base is not None and pack.content_base in {"kg", "l"}:
        inferred_quantity = pack.content_in_base * Decimal("1000")
        inferred_unit = "g" if pack.content_base == "kg" else "ml"
    structured_quantity, structured_unit = _content_in_canonical_unit(
        _decimal(content_quantity), content_unit
    )
    final_quantity = structured_quantity if structured_quantity is not None else inferred_quantity
    final_unit = structured_unit if structured_unit is not None else inferred_unit

    final_pack = pack_count if pack_count and pack_count > 0 else pack.count
    normalized_sale_unit, _ = normalize_unit(sale_unit) if sale_unit else (None, Decimal("1"))
    code = normalize_supplier_code(supplier_code) if supplier_code else None
    ean = _valid_gtin(product_code) or _valid_gtin(supplier_code)
    if ean is None:
        # Un GTIN scritto nella descrizione è evidenza solo con checksum
        # valido; numeri articolo ordinari restano discriminanti testuali.
        for token in re.findall(r"(?<!\d)\d{8,14}(?!\d)", text):
            ean = _valid_gtin(token)
            if ean:
                break

    discriminants: set[str] = set()
    for token in normalized.split():
        if token in _DISCRIMINANT_WORDS:
            discriminants.add(token)
        elif any(char.isdigit() for char in token) and token not in _UNIT_TOKENS:
            # Misure/modelli come 2v, a4, 10x20; contenuto e conteggio puri
            # sono già attributi separati e non vanno duplicati qui.
            if not re.fullmatch(r"\d+(?:kg|g|gr|l|lt|ml|cl|dl|pz|pcs)?", token):
                discriminants.add(token)

    meaningful = {
        token
        for token in normalized.split()
        if token not in _GENERIC_TOKENS
        and token not in _UNIT_TOKENS
        and not token.isdigit()
    }
    generic = not meaningful or (
        len(meaningful) < 2 and not (brand or recognized_brand or code or ean)
    )
    final_brand = normalize_text(brand or recognized_brand or "") or None
    # Evidenze «Nomi e valori»: formato dal nome con porzione di testo,
    # GTIN valido come evidenza forte e nome canonico solo PROPOSTO.
    # Nessuna di queste tre cose modifica attributi, score o decisioni.
    name_pack_format = extract_pack_format(text, pack=pack)
    name_gtin = gtin_evidence(
        text, product_code=product_code, supplier_code=supplier_code
    )
    name_proposal = build_canonical_name_proposal(
        text,
        brand=final_brand,
        pack_format=name_pack_format,
        gtin=name_gtin,
    )
    return ProductAttributes(
        description=text,
        normalized=normalized,
        signature=signature,
        tokens=tokens,
        brand=final_brand,
        category=normalize_text(category or recognized_category or "") or None,
        subcategory=normalize_text(subcategory or recognized_subcategory or "") or None,
        flavors=tuple(flavor_values),
        content_quantity=final_quantity,
        content_unit=final_unit,
        pack_count=int(final_pack) if final_pack else None,
        sale_unit=normalized_sale_unit,
        supplier_code=code,
        ean=ean,
        discriminants=frozenset(discriminants),
        generic=generic,
        pack_format=name_pack_format,
        ean_evidence=name_gtin,
        canonical_name_proposal=name_proposal,
    )


@dataclass
class SourceCluster:
    source_key: str
    supplier_id: int
    supplier_name: str
    normalized: str
    representative_description: str
    attributes: ProductAttributes
    rows: list[InvoiceRow] = field(default_factory=list)
    row_dates: dict[int, date] = field(default_factory=dict)
    hotel_ids: set[int] = field(default_factory=set)
    descriptions: Counter[str] = field(default_factory=Counter)
    supplier_code: str | None = None

    @property
    def row_ids(self) -> list[int]:
        return [row.id for row in self.rows]

    @property
    def impact_rows(self) -> int:
        return len(self.rows)

    @property
    def impact_spend(self) -> Decimal:
        return sum((abs(_decimal(row.totale_riga) or Decimal("0")) for row in self.rows), Decimal("0"))

    @property
    def last_seen(self) -> date | None:
        return max(self.row_dates.values(), default=None)

    @property
    def dates(self) -> tuple[date, ...]:
        return tuple(sorted(set(self.row_dates.values())))

    @property
    def recent_row_ids(self) -> list[int]:
        return [
            row.id
            for row in sorted(
                self.rows,
                key=lambda item: (self.row_dates.get(item.id) or date.min, item.id),
                reverse=True,
            )[:20]
        ]


@dataclass
class Candidate:
    product: Product
    attributes: ProductAttributes
    score: Decimal
    band: str
    method: str
    alias: ProductAlias | None = None
    explanations: list[str] = field(default_factory=list)
    equal_attributes: list[str] = field(default_factory=list)
    missing_attributes: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    hard_conflicts: list[str] = field(default_factory=list)
    variant_reasons: list[str] = field(default_factory=list)
    margin: Decimal | None = None
    second_product_id: int | None = None
    second_score: Decimal | None = None
    blocked: bool = False
    candidates_truncated: bool = False
    # Segnali di ranking separati dallo score cappato: un confermato o un
    # esatto non deve perdere contro un quasi uguale solo perché i tetti
    # per attributi mancanti appiattiscono i punteggi.
    confirmed_rank: int = 0
    exact_rank: int = 0
    textual_score: Decimal = Decimal("0")
    unmatched_tokens: tuple[str, ...] = ()

    @property
    def classification(self) -> str:
        return self.band

    def evidence(
        self,
        cluster: SourceCluster,
        *,
        mode: str,
        applied: bool,
        filled_product_id: bool = False,
        filled_now: bool = False,
    ) -> dict[str, Any]:
        return {
            "source": "product_matcher",
            "algorithm_version": ALGORITHM_VERSION,
            "mode": mode,
            "applied": applied,
            # Provenienza rollback: vera solo se questa logica ha davvero
            # riempito la riga (ora o in una generazione precedente).
            "filled_product_id": filled_product_id,
            # filled_now è volutamente non persistito: cambierebbe alla
            # seconda generazione e romperebbe l'idempotenza delle evidenze.
            "filled_by": "product_identity_v1" if filled_product_id else None,
            "candidates_truncated": self.candidates_truncated,
            "ranking": {
                "confirmed": self.confirmed_rank,
                "exact": self.exact_rank,
                "textual_score": _jsonable(self.textual_score),
            },
            "unmatched_tokens": list(self.unmatched_tokens),
            "source_key": cluster.source_key,
            "supplier_id": cluster.supplier_id,
            "candidate_product_id": self.product.id,
            "candidate_product_uuid": self.product.uuid,
            "alias_id": self.alias.id if self.alias else None,
            "method": self.method,
            "score": _jsonable(self.score),
            "band": self.band,
            "margin": _jsonable(self.margin),
            "second_product_id": self.second_product_id,
            "second_score": _jsonable(self.second_score),
            "explanations": self.explanations,
            "equal_attributes": self.equal_attributes,
            "missing_attributes": self.missing_attributes,
            "conflicts": self.conflicts,
            "hard_conflicts": self.hard_conflicts,
            "variant_reasons": self.variant_reasons,
            "source_attributes": cluster.attributes.evidence(),
            "candidate_attributes": self.attributes.evidence(),
        }


def _alias_valid_on(alias: ProductAlias, on_date: date | None = None) -> bool:
    day = on_date or date.today()
    if alias.valid_from and alias.valid_from > day:
        return False
    if alias.valid_to and alias.valid_to < day:
        return False
    return True


def _alias_validity_for_cluster(
    alias: ProductAlias, cluster: SourceCluster
) -> str:
    """all/partial/none rispetto alle date fattura del cluster."""
    dates = cluster.dates
    if not dates:
        return "all" if _alias_valid_on(alias) else "none"
    valid = [_alias_valid_on(alias, day) for day in dates]
    if all(valid):
        return "all"
    if any(valid):
        return "partial"
    return "none"


def _alias_scope_applies(alias: ProductAlias, supplier_id: int) -> bool:
    if alias.scope == "global":
        return alias.supplier_id is None
    if alias.scope == "supplier":
        return alias.supplier_id == supplier_id
    return False


def _content_relation(
    source: ProductAttributes, candidate: ProductAttributes
) -> tuple[str, str | None]:
    if source.content_quantity is None or candidate.content_quantity is None:
        return "missing", None
    if source.content_unit != candidate.content_unit:
        return "conflict", "unita_contenuto_diversa"
    difference = abs(source.content_quantity - candidate.content_quantity)
    scale = max(source.content_quantity, candidate.content_quantity)
    if scale and difference / scale <= _CONTENT_TOLERANCE:
        return "equal", None
    return "conflict", "contenuto_diverso"


def _meaningful_tokens(attributes: ProductAttributes) -> frozenset[str]:
    """Token semantici della firma, senza unità/numeri/generici.

    Contenuto, confezione e unità sono attributi separati; tutto il resto
    (decaffeinato, surgelato, affumicato, ...) può cambiare il prodotto
    acquistabile anche se non è nella lista dei discriminanti noti.
    """
    return frozenset(
        token
        for token in attributes.signature
        if token not in _GENERIC_TOKENS
        and token not in _UNIT_TOKENS
        and not token.isdigit()
        and not re.fullmatch(r"\d+(?:kg|g|gr|l|lt|ml|cl|dl|pz|pcs)?", token)
    )


def _explained_tokens(
    source: ProductAttributes, candidate: ProductAttributes
) -> frozenset[str]:
    """Token già spiegati da attributi strutturati uguali.

    Se la marca è strutturata sul candidato ma testuale nella sorgente (o
    viceversa), la differenza di firma non è un token semantico extra.
    """
    explained: set[str] = set()
    pairs = [
        (source.brand, candidate.brand),
        (source.category, candidate.category),
        (source.subcategory, candidate.subcategory),
    ]
    if source.flavors and set(source.flavors) == set(candidate.flavors):
        pairs.extend((flavor, flavor) for flavor in source.flavors)
    for left, right in pairs:
        if left and right and left == right:
            explained.update(_name_signature_cached(left))
    return frozenset(explained)


def evaluate_candidate(
    cluster: SourceCluster,
    product: Product,
    candidate_attributes: ProductAttributes,
    aliases: Iterable[ProductAlias],
    *,
    relationship_status: str | None = None,
) -> Candidate:
    """Valuta un prodotto candidato con vincoli duri e punteggio spiegabile."""
    source = cluster.attributes
    alias_list = list(aliases)
    for alias in alias_list:
        if not alias.uuid or not alias.scope or not alias.status:
            ensure_alias_identity_fields(alias)

    equal: list[str] = []
    missing: list[str] = []
    conflicts: list[str] = []
    hard: list[str] = []
    variants: list[str] = []
    explanations: list[str] = []

    # Un alias suggerito dal matcher stesso non è evidenza indipendente:
    # non deve rafforzare il candidato (anche se sbagliato) alla
    # rigenerazione successiva né cambiare evidenze/versioni.
    exact_aliases = [
        alias
        for alias in alias_list
        if alias.method != "matcher"
        and alias.normalized == source.normalized
        and _alias_scope_applies(alias, cluster.supplier_id)
    ]
    code_aliases = [
        alias
        for alias in alias_list
        if alias.method != "matcher"
        and source.supplier_code
        and alias.supplier_code_normalized == source.supplier_code
        and alias.scope == "supplier"
        and alias.supplier_id == cluster.supplier_id
    ]
    rejected = [
        alias
        for alias in alias_list
        if alias.status == "rejected"
        and _alias_scope_applies(alias, cluster.supplier_id)
        and (
            alias.normalized == source.normalized
            or (
                source.supplier_code
                and alias.scope == "supplier"
                and alias.supplier_code_normalized == source.supplier_code
            )
        )
    ]
    rejected_all = [
        alias for alias in rejected
        if _alias_validity_for_cluster(alias, cluster) == "all"
    ]
    rejected_partial = [
        alias for alias in rejected
        if _alias_validity_for_cluster(alias, cluster) == "partial"
    ]
    if rejected_all or relationship_status == "not_same":
        return Candidate(
            product=product,
            attributes=candidate_attributes,
            score=Decimal("0"),
            band="blocked",
            method="rejected_alias" if rejected_all else "not_same",
            alias=rejected_all[0] if rejected_all else None,
            explanations=["Decisione o rifiuto esistente: candidato non riproposto."],
            conflicts=["decisione_esistente"],
            hard_conflicts=["decisione_esistente"],
            blocked=True,
        )

    confirmed_code = [
        alias for alias in code_aliases
        if alias.status == "confirmed"
        and _alias_validity_for_cluster(alias, cluster) == "all"
    ]
    confirmed_exact = [
        alias for alias in exact_aliases
        if alias.status == "confirmed"
        and _alias_validity_for_cluster(alias, cluster) == "all"
    ]
    partial_confirmed = [
        alias for alias in code_aliases + exact_aliases
        if alias.status == "confirmed"
        and _alias_validity_for_cluster(alias, cluster) == "partial"
    ]
    # L'alias suggerito creato dal matcher stesso non è evidenza indipendente
    # e non deve degradare il candidato alla riesecuzione (idempotenza).
    suggested_exact = [
        alias
        for alias in exact_aliases
        if alias.status == "suggested" and alias.method != "matcher"
    ]
    expired_or_superseded = [
        alias
        for alias in exact_aliases + code_aliases
        if (alias.status == "superseded" and alias.method != "matcher")
        or (
            alias.status == "confirmed"
            and _alias_validity_for_cluster(alias, cluster) == "none"
        )
    ]
    other_supplier_code = bool(
        source.supplier_code
        and any(
            alias.supplier_code_normalized == source.supplier_code
            and alias.scope == "supplier"
            and alias.supplier_id != cluster.supplier_id
            for alias in alias_list
        )
    )
    different_supplier_code = bool(
        source.supplier_code
        and any(
            alias.scope == "supplier"
            and alias.supplier_id == cluster.supplier_id
            and alias.supplier_code_normalized
            and alias.supplier_code_normalized != source.supplier_code
            and alias.status == "confirmed"
            and _alias_validity_for_cluster(alias, cluster) != "none"
            for alias in alias_list
        )
    )

    canonical_exact = source.normalized == candidate_attributes.normalized
    exact_name = canonical_exact or bool(exact_aliases)
    signature_equal = bool(source.signature) and source.signature == candidate_attributes.signature
    exact_rank = (
        3 if canonical_exact else 2 if exact_aliases else 1 if signature_equal else 0
    )
    token_union = source.tokens | candidate_attributes.tokens
    token_jaccard = (
        Decimal(len(source.tokens & candidate_attributes.tokens)) / Decimal(len(token_union))
        if token_union
        else Decimal("0")
    )
    fuzzy = (
        Decimal("1")
        if exact_name or signature_equal
        else Decimal(str(fuzz.token_set_ratio(source.normalized, candidate_attributes.normalized))) / Decimal("100")
    )
    # Un alias esatto è evidenza testuale anche se il nome canonico differisce.
    if exact_aliases:
        fuzzy = max(fuzzy, Decimal("1"))
        token_jaccard = max(token_jaccard, Decimal("1"))

    # Evidenza testuale complessiva (max 0,70): esatto/firma/fuzzy sono
    # viste sovrapposte dello stesso nome, non prove indipendenti da sommare
    # in modo da rendere irraggiungibile ogni candidato non esatto.
    if exact_name:
        textual = Decimal("1")
        equal.append("descrizione_normalizzata")
        explanations.append("Descrizione normalizzata o alias esatto.")
    elif signature_equal:
        textual = Decimal("0.95")
        equal.append("firma_nome")
    else:
        textual = (Decimal("0.55") * token_jaccard) + (Decimal("0.45") * fuzzy)
    score = Decimal("0.70") * textual
    unmatched_tokens = tuple(
        sorted(
            (
                _meaningful_tokens(source)
                ^ _meaningful_tokens(candidate_attributes)
            )
            - _explained_tokens(source, candidate_attributes)
        )
    )
    if unmatched_tokens:
        conflicts.append("token_significativi_diversi")
        explanations.append(
            "Token significativi non spiegati dagli attributi: "
            + ", ".join(unmatched_tokens)
            + "."
        )
    elif _meaningful_tokens(source) or _meaningful_tokens(candidate_attributes):
        equal.append("token_significativi")

    if source.flavors and candidate_attributes.flavors:
        if set(source.flavors) == set(candidate_attributes.flavors):
            score += Decimal("0.10")
            equal.append("gusto")
            explanations.append(f"Gusto coincidente: {', '.join(source.flavors)}.")
        else:
            conflicts.append("gusto_diverso")
            hard.append("gusto_diverso")
            variants.append("gusto_diverso")
            explanations.append("Base simile ma gusto diverso: variante, non stesso prodotto.")
    else:
        missing.append("gusto")

    content_relation, content_conflict = _content_relation(source, candidate_attributes)
    if content_relation == "equal":
        score += Decimal("0.10")
        equal.append("contenuto")
        explanations.append(
            f"Contenuto coincidente: {source.content_quantity:g} {source.content_unit}."
        )
    elif content_relation == "conflict":
        conflicts.append(content_conflict or "contenuto_diverso")
        hard.append(content_conflict or "contenuto_diverso")
        variants.append(content_conflict or "contenuto_diverso")
        explanations.append("Contenuto o unità di contenuto diversi: variante, non stesso prodotto.")
    else:
        missing.append("contenuto")

    # La marca strutturata del candidato può essere presente testualmente
    # nella descrizione sorgente anche se il dizionario marche non la conosce.
    source_brand = source.brand
    candidate_brand = candidate_attributes.brand
    if not source_brand and candidate_brand and set(candidate_brand.split()) <= set(
        source.normalized.split()
    ):
        source_brand = candidate_brand
    if not candidate_brand and source_brand and set(source_brand.split()) <= set(
        candidate_attributes.normalized.split()
    ):
        candidate_brand = source_brand
    if source_brand and candidate_brand:
        if source_brand == candidate_brand:
            score += Decimal("0.05")
            equal.append("marca")
            explanations.append(f"Marca coincidente: {source_brand}.")
        else:
            conflicts.append("marca_diversa")
            hard.append("marca_diversa")
            variants.append("marca_diversa")
            explanations.append("Marca diversa: non viene unito automaticamente.")
    else:
        missing.append("marca")

    if source.category and candidate_attributes.category:
        if source.category == candidate_attributes.category and (
            not source.subcategory
            or not candidate_attributes.subcategory
            or source.subcategory == candidate_attributes.subcategory
        ):
            score += Decimal("0.03")
            equal.append("categoria")
            if not source.subcategory or not candidate_attributes.subcategory:
                missing.append("sottocategoria")
        else:
            conflicts.append("categoria_diversa")
    else:
        missing.append("categoria")

    pack_equal = False
    if source.pack_count and candidate_attributes.pack_count:
        if source.pack_count == candidate_attributes.pack_count:
            pack_equal = True
            equal.append("confezione")
        else:
            conflicts.append("confezione_diversa")
            hard.append("confezione_diversa")
            variants.append("confezione_diversa")
            explanations.append("Numero di pezzi della confezione diverso.")
    else:
        missing.append("confezione")

    source_dimension = _unit_dimension(source.sale_unit)
    candidate_dimension = _unit_dimension(candidate_attributes.sale_unit)
    unit_equal = bool(
        source.sale_unit
        and candidate_attributes.sale_unit
        and source.sale_unit == candidate_attributes.sale_unit
    )
    if not source.sale_unit or not candidate_attributes.sale_unit:
        missing.append("unita_vendita")
    if source_dimension and candidate_dimension and source_dimension != candidate_dimension:
        conflicts.append("unita_vendita_incompatibile")
        hard.append("unita_vendita_incompatibile")
        variants.append("unita_vendita_incompatibile")
        explanations.append("Unità di vendita incompatibili.")
    if pack_equal or unit_equal:
        score += Decimal("0.02")
        if unit_equal and "unita_vendita" not in equal:
            equal.append("unita_vendita")

    if source.discriminants and candidate_attributes.discriminants:
        if source.discriminants == candidate_attributes.discriminants:
            equal.append("discriminanti")
        else:
            conflicts.append("discriminanti_diversi")
            hard.append("discriminanti_diversi")
            variants.append("discriminanti_diversi")
            explanations.append("Misura, materiale, colore o linea discriminanti diversi.")
    elif source.discriminants or candidate_attributes.discriminants:
        missing.append("discriminanti")

    if rejected_partial:
        conflicts.append("rifiuto_validita_parziale")
        hard.append("rifiuto_validita_parziale")
        explanations.append(
            "Rifiuto valido solo per parte delle date fattura: conflitto esplicito."
        )
    if partial_confirmed and not (confirmed_code or confirmed_exact):
        conflicts.append("alias_validita_parziale")
        hard.append("alias_validita_parziale")
        explanations.append(
            "Alias confermato valido solo per parte delle date fattura: "
            "nessun collegamento automatico del cluster."
        )

    method = "deterministic_text"
    alias: ProductAlias | None = None
    confirmed = False
    confirmed_rank = (
        3 if confirmed_code else 2 if confirmed_exact else 1 if partial_confirmed else 0
    )
    if confirmed_code:
        alias = confirmed_code[0]
        method = "supplier_code_confirmed"
        confirmed = True
        equal.append("codice_fornitore")
        explanations.insert(0, "Stesso codice articolo confermato per questo fornitore.")
        score = Decimal("1")
        alias_attrs = extract_attributes(alias.descrizione or alias.normalized)
        alias_union = source.tokens | alias_attrs.tokens
        alias_jaccard = (
            Decimal(len(source.tokens & alias_attrs.tokens)) / Decimal(len(alias_union))
            if alias_union else Decimal("0")
        )
        category_compatible = bool(
            source.category
            and candidate_attributes.category
            and source.category == candidate_attributes.category
        )
        textual_compatible = bool(
            exact_aliases
            or token_jaccard >= Decimal("0.34")
            or alias_jaccard >= Decimal("0.34")
            or fuzzy >= Decimal("0.65")
            or (category_compatible and source.tokens & candidate_attributes.tokens)
        )
        if not textual_compatible:
            conflicts.append("codice_descrizione_divergente")
            hard.append("codice_descrizione_divergente")
            explanations.append(
                "Codice confermato ma descrizione/categoria divergenti: "
                "possibile riuso codice, conflitto da verificare."
            )
            score = Decimal("0.74")
    elif confirmed_exact:
        # Alias fornitore prima dell'alias globale.
        alias = sorted(
            confirmed_exact,
            key=lambda item: (0 if item.scope == "supplier" else 1, item.id or 0),
        )[0]
        method = "supplier_alias_confirmed" if alias.scope == "supplier" else "global_alias_confirmed"
        confirmed = True
        equal.append("alias_confermato")
        explanations.insert(0, "Alias confermato con ambito compatibile.")
        score = Decimal("0.99")
    elif partial_confirmed:
        alias = partial_confirmed[0]
        method = (
            "supplier_code_confirmed"
            if alias in code_aliases else "supplier_alias_confirmed"
            if alias.scope == "supplier" else "global_alias_confirmed"
        )
        score = min(score, Decimal("0.89"))
    elif source.ean and candidate_attributes.ean and source.ean == candidate_attributes.ean:
        method = "ean_exact"
        equal.append("ean")
        explanations.insert(0, "Stesso EAN/GTIN valido.")
        score = max(score, Decimal("0.98"))
    elif exact_aliases:
        non_matcher_aliases = [
            item for item in exact_aliases if item.method != "matcher"
        ]
        alias = non_matcher_aliases[0] if non_matcher_aliases else None
        method = "alias_suggested" if suggested_exact else "alias_not_active"
        if alias is None:
            method = "deterministic_text"

    if rejected_partial:
        conflicts.append("rifiuto_validita_parziale")
        hard.append("rifiuto_validita_parziale")
        explanations.append(
            "Rifiuto valido solo per parte delle date fattura: conflitto esplicito."
        )
    if partial_confirmed and not (confirmed_code or confirmed_exact):
        conflicts.append("alias_validita_parziale")
        hard.append("alias_validita_parziale")
        explanations.append(
            "Alias confermato valido solo per parte delle date fattura: "
            "nessun collegamento automatico del cluster."
        )

    caps: list[Decimal] = []
    if "gusto" in missing:
        caps.append(Decimal("0.89"))
        explanations.append("Gusto mancante in una delle due descrizioni.")
    if "contenuto" in missing:
        caps.append(Decimal("0.89"))
        explanations.append("Contenuto mancante in una delle due descrizioni.")
    if "marca" in missing:
        caps.append(Decimal("0.94"))
    if "categoria" in missing or "sottocategoria" in missing:
        caps.append(Decimal("0.94"))
    if "unita_vendita" in missing:
        caps.append(Decimal("0.89"))
    if "discriminanti" in missing:
        caps.append(Decimal("0.91"))
        explanations.append("Discriminanti presenti solo in una descrizione.")
    if unmatched_tokens:
        # La lista dei discriminanti noti non basta per auto_high: una
        # parola semantica extra/mancante resta una proposta da verificare.
        caps.append(Decimal("0.91"))
    if "confezione" in missing:
        caps.append(Decimal("0.89"))
        explanations.append("Confezione mancante in una delle due descrizioni.")
    if "marca_diversa" in conflicts:
        caps.append(Decimal("0.74"))
    if different_supplier_code and not confirmed:
        caps.append(Decimal("0.69"))
        conflicts.append("codice_fornitore_diverso")
        explanations.append("Per questo fornitore il candidato ha un codice articolo diverso.")
    if other_supplier_code and not confirmed_code:
        conflicts.append("codice_altro_fornitore_non_prova")
        explanations.append("Lo stesso codice di un altro fornitore non prova l'identità.")
    if suggested_exact and not confirmed:
        caps.append(Decimal("0.91"))
        conflicts.append("alias_solo_suggerito")
    if expired_or_superseded and not confirmed:
        caps.append(Decimal("0.89"))
        conflicts.append("alias_scaduto_o_superseded")
        explanations.append(
            "Alias non valido alle date fattura o superseded: non risolve l'identità."
        )
    if source.generic or candidate_attributes.generic:
        caps.append(Decimal("0.79"))
        conflicts.append("nome_generico")
        explanations.append("Nome troppo generico per un automatismo.")
    if caps and not confirmed:
        score = min(score, min(caps))
    score = _score(score)

    if hard:
        # Evidenza forte in direzioni opposte = conflitto; base simile con
        # attributo discriminante diverso = variante.
        if confirmed or score >= Decimal("0.85") or exact_name:
            band = "conflict"
        elif score >= Decimal("0.55") or token_jaccard >= Decimal("0.50"):
            band = "variant_candidate"
        else:
            band = "unmatched"
    elif confirmed:
        band = "confirmed"
    elif score >= AUTO_HIGH_SCORE:
        # Il margine viene applicato dopo il confronto con il secondo.
        band = "auto_high"
    elif score >= Decimal("0.92"):
        band = "suggested_high"
    elif score >= Decimal("0.85"):
        band = "suggested_medium"
    elif score >= Decimal("0.75"):
        band = "suggested_low"
    else:
        band = "unmatched"

    if not explanations:
        explanations.append("Similarità deterministica insufficiente o attributi incompleti.")
    return Candidate(
        product=product,
        attributes=candidate_attributes,
        score=score,
        band=band,
        method=method,
        alias=alias,
        explanations=list(dict.fromkeys(explanations)),
        equal_attributes=list(dict.fromkeys(equal)),
        missing_attributes=list(dict.fromkeys(missing)),
        conflicts=list(dict.fromkeys(conflicts)),
        hard_conflicts=list(dict.fromkeys(hard)),
        variant_reasons=list(dict.fromkeys(variants)),
        confirmed_rank=confirmed_rank,
        exact_rank=exact_rank,
        textual_score=_score(textual),
        unmatched_tokens=unmatched_tokens,
    )


def _product_attributes(product: Product) -> ProductAttributes:
    ensure_product_identity_fields(product)
    return extract_attributes(
        product.nome_canonico or "",
        brand=product.marca,
        category=product.categoria,
        subcategory=product.sottocategoria,
        flavor=product.gusto,
        content_quantity=_decimal(product.contenuto_quantita),
        content_unit=product.contenuto_unita,
        pack_count=product.pezzi_confezione,
        sale_unit=product.unita_vendita or product.unita_base,
        product_code=product.codice,
    )


def _cluster_key(
    supplier_id: int, normalized: str, attributes: ProductAttributes
) -> str:
    parts = [
        f"supplier:{supplier_id}",
        f"code:{attributes.supplier_code or ''}",
        f"name:{normalized}",
        f"flavor:{'+'.join(attributes.flavors)}",
        f"content:{_jsonable(attributes.content_quantity)}:{attributes.content_unit or ''}",
        f"pack:{attributes.pack_count or ''}",
        f"brand:{attributes.brand or ''}",
        f"unit:{_unit_dimension(attributes.sale_unit) or ''}",
    ]
    raw = "|".join(parts)
    # source_key resta leggibile ma limitato; l'hash evita collisioni da
    # troncamento su descrizioni molto lunghe.
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return f"{raw[:240]}|#{digest}"[:300]


def _match_evidence(match: InvoiceRowMatch | None) -> dict[str, Any]:
    if match is None or not match.evidence_json:
        return {}
    try:
        parsed = json.loads(match.evidence_json)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _matcher_owned(match: InvoiceRowMatch | None) -> bool:
    return bool(
        match is not None
        and match.algorithm_version in _MATCHER_ALGORITHM_VERSIONS
        and match.method in _MATCHER_METHODS
        and match.decided_by in {None, "system"}
    )


def _matcher_filled(match: InvoiceRowMatch | None, row: InvoiceRow) -> bool:
    if not _matcher_owned(match) or row.product_id is None:
        return False
    evidence = _match_evidence(match)
    return bool(
        match.product_id == row.product_id
        and evidence.get("filled_product_id")
        and evidence.get("filled_by") == "product_identity_v1"
    )


def _protected_match(match: InvoiceRowMatch | None, row: InvoiceRow) -> bool:
    """Match che il matcher non può riscrivere.

    Qualunque decisione non generata dal matcher è memoria umana/legacy,
    indipendentemente dallo stato. Un ``product_id`` preesistente è
    protetto salvo che sia esattamente il riempimento tracciato del
    matcher, nel qual caso il matcher può aggiornarlo o rollbackarlo.
    """
    if match is not None and not _matcher_owned(match):
        return True
    if row.product_id is not None and not _matcher_filled(match, row):
        return True
    return False


def _cluster_records_query():
    # Colonne leggere invece di entità ORM complete: su cluster con decine
    # di migliaia di righe duplicate il caricamento ORM dominava i tempi.
    return (
        select(
            InvoiceRow.id,
            InvoiceRow.invoice_id,
            InvoiceRow.product_id,
            InvoiceRow.descrizione_originale,
            InvoiceRow.descrizione_normalizzata,
            InvoiceRow.codice_articolo_fornitore,
            InvoiceRow.unita_originale,
            InvoiceRow.unita_normalizzata,
            InvoiceRow.totale_riga,
            Invoice.supplier_id,
            Invoice.data,
            Supplier.ragione_sociale,
            InvoiceRowPolicy.analysis_status,
            InvoiceMeta.hotel_id,
        )
        .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(InvoiceMeta, InvoiceMeta.invoice_id == Invoice.id)
        .order_by(InvoiceRow.id)
    )


def _record_objects(record):
    (
        row_id,
        invoice_id,
        product_id,
        description,
        normalized,
        supplier_code,
        unit_original,
        unit_normalized,
        row_total,
        supplier_id,
        invoice_date,
        supplier_name,
        policy_status,
        hotel_id,
    ) = record
    row = SimpleNamespace(
        id=row_id,
        invoice_id=invoice_id,
        product_id=product_id,
        descrizione_originale=description,
        descrizione_normalizzata=normalized,
        codice_articolo_fornitore=supplier_code,
        unita_originale=unit_original,
        unita_normalizzata=unit_normalized,
        totale_riga=row_total,
    )
    invoice = SimpleNamespace(id=invoice_id, supplier_id=supplier_id, data=invoice_date)
    supplier = SimpleNamespace(id=supplier_id, ragione_sociale=supplier_name)
    policy = (
        SimpleNamespace(analysis_status=policy_status)
        if policy_status is not None
        else None
    )
    meta = SimpleNamespace(hotel_id=hotel_id) if hotel_id is not None else None
    return row, invoice, supplier, policy, meta


def _load_matches(db: Session, row_ids: list[int]) -> dict[int, Any]:
    if not row_ids:
        return {}
    records = db.execute(
        select(
            InvoiceRowMatch.id,
            InvoiceRowMatch.invoice_row_id,
            InvoiceRowMatch.product_id,
            InvoiceRowMatch.alias_id,
            InvoiceRowMatch.status,
            InvoiceRowMatch.method,
            InvoiceRowMatch.score,
            InvoiceRowMatch.algorithm_version,
            InvoiceRowMatch.evidence_json,
            InvoiceRowMatch.decided_by,
            InvoiceRowMatch.version,
        ).where(InvoiceRowMatch.invoice_row_id.in_(row_ids))
    ).all()
    return {
        record.invoice_row_id: SimpleNamespace(**record._mapping)
        for record in records
    }


def _row_attributes(row) -> tuple[str, ProductAttributes]:
    # La chiave cluster usa sempre la normalizzazione corrente della
    # descrizione grezza: una descrizione_normalizzata vuota o prodotta da
    # una versione diversa non deve spezzare lo storico dello stesso cluster.
    normalized = normalize_text(row.descrizione_originale) or (
        row.descrizione_normalizzata or ""
    )
    attributes = extract_attributes(
        row.descrizione_originale or normalized,
        sale_unit=row.unita_originale or row.unita_normalizzata,
        supplier_code=row.codice_articolo_fornitore,
    )
    return normalized, attributes


def _load_clusters(
    db: Session,
    *,
    row_ids: Iterable[int] | None = None,
    invoice_ids: Iterable[int] | None = None,
) -> tuple[list[SourceCluster], dict[int, Any], int, set[str]]:
    incremental = row_ids is not None or invoice_ids is not None
    stmt = _cluster_records_query()
    if row_ids is not None:
        ids = list(dict.fromkeys(int(item) for item in row_ids))
        if not ids:
            return [], {}, 0, set()
        stmt = stmt.where(InvoiceRow.id.in_(ids))
    if invoice_ids is not None:
        ids = list(dict.fromkeys(int(item) for item in invoice_ids))
        if not ids:
            return [], {}, 0, set()
        stmt = stmt.where(Invoice.id.in_(ids))

    seed_records = [_record_objects(record) for record in db.execute(stmt).all()]
    seed_source_keys: set[str] = set()
    if incremental and seed_records:
        seed_keys: set[str] = set()
        seed_suppliers: set[int] = set()
        seed_normalized: set[str] = set()
        seed_matches = _load_matches(
            db, [row.id for row, *_rest in seed_records]
        )
        for row, _invoice, supplier, policy, _meta in seed_records:
            normalized, attributes = _row_attributes(row)
            key = _cluster_key(supplier.id, normalized, attributes)
            # Anche righe protette/escluse identificano casi matcher da
            # chiudere come stale se il cluster non viene più generato.
            seed_source_keys.add(key)
            if policy is not None and policy.analysis_status != "product":
                continue
            if _protected_match(seed_matches.get(row.id), row):
                continue
            seed_keys.add(key)
            seed_suppliers.add(supplier.id)
            seed_normalized.add(normalized)
        if seed_keys:
            # Espansione storica: la descrizione_normalizzata salvata può
            # essere vuota o di una versione diversa. Scansiona solo id e
            # descrizioni del fornitore, ricalcola la normalizzazione e
            # carica per intero solo le righe dello stesso cluster.
            expanded_ids: list[int] = []
            description_stmt = (
                select(
                    InvoiceRow.id,
                    InvoiceRow.descrizione_originale,
                    InvoiceRow.descrizione_normalizzata,
                )
                .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
                .where(Invoice.supplier_id.in_(seed_suppliers))
                .order_by(InvoiceRow.id)
            )
            for row_id, raw, stored in db.execute(description_stmt).yield_per(1000):
                normalized = normalize_text(raw) or (stored or "")
                if normalized in seed_normalized:
                    expanded_ids.append(int(row_id))
            expanded = [
                _record_objects(record)
                for record in db.execute(
                    _cluster_records_query().where(
                        InvoiceRow.id.in_(expanded_ids)
                    )
                ).all()
            ] if expanded_ids else []
            records = []
            for record in expanded:
                row, _invoice, supplier, policy, _meta = record
                if policy is not None and policy.analysis_status != "product":
                    continue
                normalized, attributes = _row_attributes(row)
                if _cluster_key(supplier.id, normalized, attributes) in seed_keys:
                    records.append(record)
        else:
            records = seed_records
    else:
        records = seed_records

    matches = _load_matches(db, [row.id for row, *_rest in records])
    clusters: dict[str, SourceCluster] = {}
    protected_rows = 0
    for row, invoice, supplier, policy, meta in records:
        if policy is not None and policy.analysis_status != "product":
            continue
        if _protected_match(matches.get(row.id), row):
            protected_rows += 1
            continue
        normalized, attributes = _row_attributes(row)
        key = _cluster_key(supplier.id, normalized, attributes)
        cluster = clusters.get(key)
        if cluster is None:
            cluster = SourceCluster(
                source_key=key,
                supplier_id=supplier.id,
                supplier_name=supplier.ragione_sociale,
                normalized=normalized,
                representative_description=row.descrizione_originale,
                attributes=attributes,
                supplier_code=attributes.supplier_code,
            )
            clusters[key] = cluster
        cluster.rows.append(row)
        cluster.row_dates[row.id] = invoice.data
        cluster.descriptions[row.descrizione_originale] += 1
        if meta is not None and meta.hotel_id:
            cluster.hotel_ids.add(meta.hotel_id)
    for cluster in clusters.values():
        cluster.representative_description = cluster.descriptions.most_common(1)[0][0]
    return list(clusters.values()), matches, protected_rows, seed_source_keys


class _CandidateIndex:
    """Blocchi deterministici: niente confronti quadratici cluster×prodotti.

    I blocchi sono liste ordinate. Blocchi enormi (token comuni in un
    catalogo omogeneo) vengono letti solo per una fetta deterministica e
    segnalati come troncati: il margine non può allora produrre auto_high.
    """

    _BLOCK_SLICE = 50

    def __init__(
        self,
        products: list[Product],
        aliases_by_product: dict[int, list[ProductAlias]],
    ) -> None:
        self.products = {product.id: product for product in products}
        self.attributes = {product.id: _product_attributes(product) for product in products}
        self.aliases_by_product = aliases_by_product
        exact: dict[str, set[int]] = defaultdict(set)
        signature: dict[frozenset[str], set[int]] = defaultdict(set)
        signature_token: dict[str, set[int]] = defaultdict(set)
        token: dict[str, set[int]] = defaultdict(set)
        supplier_code: dict[tuple[int, str], set[int]] = defaultdict(set)
        ean: dict[str, set[int]] = defaultdict(set)
        brand_category: dict[tuple[str, str], set[int]] = defaultdict(set)
        content_token: dict[tuple[str, str, str], set[int]] = defaultdict(set)

        for product in products:
            attrs = self.attributes[product.id]
            names = {attrs.normalized}
            signatures = {attrs.signature}
            tokens = set(attrs.tokens)
            signature_tokens = set(attrs.signature)
            for alias in aliases_by_product.get(product.id, []):
                ensure_alias_identity_fields(alias)
                if alias.status == "superseded" or alias.method == "matcher":
                    # Le proposte matcher non generano né rafforzano candidati.
                    continue
                if alias.normalized:
                    names.add(alias.normalized)
                    if alias.normalized != attrs.normalized:
                        alias_attrs = extract_attributes(alias.normalized)
                        signatures.add(alias_attrs.signature)
                        tokens.update(alias_attrs.tokens)
                        signature_tokens.update(alias_attrs.signature)
                if alias.scope == "supplier" and alias.supplier_id and alias.supplier_code_normalized:
                    supplier_code[(alias.supplier_id, alias.supplier_code_normalized)].add(product.id)
                alias_ean = _valid_gtin(alias.supplier_code)
                if alias_ean:
                    ean[alias_ean].add(product.id)
            for name in names:
                if name:
                    exact[name].add(product.id)
            for item_signature in signatures:
                if item_signature:
                    signature[item_signature].add(product.id)
            for item_token in signature_tokens:
                if len(item_token) >= 2:
                    signature_token[item_token].add(product.id)
            for item_token in tokens:
                if len(item_token) >= 3 and item_token not in _GENERIC_TOKENS:
                    token[item_token].add(product.id)
            if attrs.ean:
                ean[attrs.ean].add(product.id)
            if attrs.brand and attrs.category:
                brand_category[(attrs.brand, attrs.category)].add(product.id)
            if attrs.content_quantity is not None and attrs.content_unit:
                content_key = format(attrs.content_quantity.normalize(), "f")
                for item_token in tokens:
                    if len(item_token) >= 3:
                        content_token[(content_key, attrs.content_unit, item_token)].add(product.id)

        def sorted_blocks(blocks):
            return {key: sorted(ids) for key, ids in blocks.items()}

        self.by_exact = sorted_blocks(exact)
        self.by_signature = sorted_blocks(signature)
        self.by_signature_token = sorted_blocks(signature_token)
        self.by_token = sorted_blocks(token)
        self.by_supplier_code = sorted_blocks(supplier_code)
        self.by_ean = sorted_blocks(ean)
        self.by_brand_category = sorted_blocks(brand_category)
        self.by_content_token = sorted_blocks(content_token)

    def candidate_ids(self, cluster: SourceCluster) -> tuple[list[int], bool]:
        source = cluster.attributes
        ranked: dict[int, int] = {}
        truncated = False

        def add(ids: list[int] | tuple[int, ...], priority: int) -> None:
            nonlocal truncated
            if len(ids) > self._BLOCK_SLICE:
                truncated = True
                ids = ids[: self._BLOCK_SLICE]
            for product_id in ids:
                if ranked.get(product_id, priority) > priority:
                    ranked[product_id] = priority
                elif product_id not in ranked:
                    ranked[product_id] = priority

        if source.supplier_code:
            add(self.by_supplier_code.get((cluster.supplier_id, source.supplier_code), ()), 0)
        if source.ean:
            add(self.by_ean.get(source.ean, ()), 1)
        add(self.by_exact.get(source.normalized, ()), 2)
        add(self.by_signature.get(source.signature, ()), 3)
        # Token di firma più rari prima: numeri/modelli discriminano anche
        # quando tutti gli altri token sono comuni a migliaia di prodotti.
        signature_blocks = sorted(
            (
                (len(self.by_signature_token.get(item, ())), item)
                for item in source.signature
                if item in self.by_signature_token
            )
        )
        for _size, item in signature_blocks[:3]:
            add(self.by_signature_token[item], 4)
        if source.brand and source.category:
            add(self.by_brand_category.get((source.brand, source.category), ()), 5)
        if source.content_quantity is not None and source.content_unit:
            content_key = format(source.content_quantity.normalize(), "f")
            content_blocks = sorted(
                (
                    (
                        len(self.by_content_token.get((content_key, source.content_unit, item), ())),
                        item,
                    )
                    for item in source.tokens
                    if (content_key, source.content_unit, item) in self.by_content_token
                )
            )
            for _size, item in content_blocks[:2]:
                add(
                    self.by_content_token[(content_key, source.content_unit, item)],
                    6,
                )
        token_blocks = sorted(
            (
                (len(self.by_token[item]), item)
                for item in source.tokens
                if item in self.by_token
            )
        )
        for _size, item in token_blocks[:2]:
            add(self.by_token[item], 7)
        ordered = [
            product_id
            for product_id, _priority in sorted(
                ranked.items(), key=lambda item: (item[1], item[0])
            )
        ]
        if len(ordered) > MAX_CANDIDATES_PER_CLUSTER:
            truncated = True
        return ordered[:MAX_CANDIDATES_PER_CLUSTER], truncated


def _apply_margin(
    candidates: list[Candidate],
    *,
    truncated: bool = False,
    not_same_pairs: set[frozenset[int]] | None = None,
) -> list[Candidate]:
    """Ordina, calcola margine e impedisce auto_high ambigui."""
    usable = [candidate for candidate in candidates if not candidate.blocked]
    # Ranking deterministico: confermato/codice, esatto/firma, similarità
    # testuale non cappata, score cappato, id. Lo score da solo farebbe
    # vincere un quasi uguale con id minore contro l'esatto.
    usable.sort(
        key=lambda item: (
            -item.confirmed_rank,
            -item.exact_rank,
            -item.textual_score,
            -item.score,
            item.product.id,
        )
    )
    if not usable:
        return []
    for candidate in usable:
        candidate.candidates_truncated = truncated
        if truncated and "candidati_troncati" not in candidate.conflicts:
            candidate.conflicts.append("candidati_troncati")
    top = usable[0]
    second = usable[1] if len(usable) > 1 else None
    top.second_product_id = second.product.id if second else None
    top.second_score = second.score if second else None
    if second:
        # Margine prudente: conta anche la vicinanza testuale non cappata.
        top.margin = _score(
            min(
                top.score - second.score,
                top.textual_score - second.textual_score,
            )
        )
    else:
        top.margin = Decimal("1.0000")
    if second is not None:
        second.second_product_id = top.product.id
        second.second_score = top.score
        second.margin = _score(second.score - top.score)

    confirmed = [candidate for candidate in usable if candidate.band == "confirmed"]
    if len(confirmed) > 1:
        for candidate in confirmed:
            candidate.band = "conflict"
            candidate.conflicts.append("piu_alias_confermati")
            candidate.hard_conflicts.append("piu_alias_confermati")
            candidate.explanations.append(
                "Più prodotti hanno alias/codici confermati per questa sorgente."
            )
    elif truncated and confirmed:
        # Oltre il cap potrebbe esserci un secondo alias/codice confermato:
        # senza ricerca esaustiva il confermato visto non viene applicato.
        candidate = confirmed[0]
        candidate.band = "conflict"
        candidate.hard_conflicts.append("candidati_troncati")
        candidate.explanations.append(
            "Candidati troncati: un secondo alias/codice confermato oltre "
            "il limite non può essere escluso."
        )
    if not_same_pairs:
        for other in usable[1:]:
            pair = frozenset((top.product.id, other.product.id))
            if pair in not_same_pairs and (
                top.band in {"confirmed", "auto_high"}
                or other.band in {"confirmed", "auto_high"}
                or other.score >= Decimal("0.75")
            ):
                top.band = "conflict"
                if "relazione_not_same" not in top.conflicts:
                    top.conflicts.append("relazione_not_same")
                if "relazione_not_same" not in top.hard_conflicts:
                    top.hard_conflicts.append("relazione_not_same")
                top.explanations.append(
                    "Relazione not_same confermata con un candidato plausibile."
                )
                break
    if top.band == "auto_high":
        # Auto_high solo quasi certo: attributi discriminanti completi,
        # nessun conflitto e margine netto. Fuzzy da solo non basta.
        incomplete = bool(
            {
                "gusto", "contenuto", "marca", "categoria", "sottocategoria",
                "confezione", "unita_vendita", "discriminanti",
            }
            & set(top.missing_attributes)
        )
        if (
            incomplete
            or truncated
            or top.conflicts
            or (top.margin is not None and top.margin < AUTO_HIGH_MARGIN)
        ):
            top.band = "suggested_high"
            if top.margin is not None and top.margin < AUTO_HIGH_MARGIN:
                top.conflicts.append("secondo_candidato_vicino")
                top.explanations.append(
                    "Secondo candidato troppo vicino per un collegamento automatico."
                )
            if incomplete:
                top.explanations.append(
                    "Attributi discriminanti incompleti: proposta da verificare."
                )
            if truncated:
                top.explanations.append(
                    "Candidati troncati dal limite di blocco: margine non certo."
                )
    return usable


def _priority_score(cluster: SourceCluster, candidate: Candidate | None) -> Decimal:
    spend = float(cluster.impact_spend)
    score = math.log1p(spend) * 50 + math.log1p(cluster.impact_rows) * 10
    score += 3  # un fornitore per cluster
    score += len(cluster.hotel_ids) * 3
    if cluster.last_seen:
        age_days = max((date.today() - cluster.last_seen).days, 0)
        if age_days <= 365:
            score += 10 * (1 - age_days / 365)
    if candidate is not None:
        if candidate.band in {"conflict", "variant_candidate"}:
            score += 25
        elif candidate.band in {"suggested_high", "auto_high", "confirmed"}:
            score += 15
        elif candidate.band.startswith("suggested"):
            score += 8
    return Decimal(str(round(score, 4)))


def _case_type(candidate: Candidate) -> str:
    if candidate.band == "variant_candidate":
        return "variant_or_same"
    if candidate.band == "conflict":
        if "codice_fornitore_diverso" in candidate.conflicts or candidate.method == "supplier_code_confirmed":
            return "code_conflict"
        if "piu_alias_confermati" in candidate.conflicts:
            return "alias_conflict"
        return "variant_or_same" if candidate.variant_reasons else "alias_conflict"
    if candidate.missing_attributes:
        return "missing_attributes"
    return "assign_cluster"


def _confidence_band(candidate: Candidate) -> str:
    if candidate.band in {"confirmed", "auto_high", "suggested_high"}:
        return "high"
    if candidate.band == "suggested_medium":
        return "medium"
    if candidate.band in {"conflict", "variant_candidate"}:
        return "conflict"
    return "low"


def _review_fingerprint(cluster: SourceCluster, candidate: Candidate) -> str:
    # Identità stabile del caso: sorgente+candidato. case_type e versione
    # algoritmo sono classificazioni transitorie e non devono aggirare
    # snooze/risoluzione umani.
    raw = "|".join([cluster.source_key, str(candidate.product.id)])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _upsert_review_item(
    db: Session,
    cluster: SourceCluster,
    candidate: Candidate,
    *,
    mode: str,
    existing_by_identity: dict[tuple[str, int], ProductReviewItem],
    existing_by_fingerprint: dict[str, ProductReviewItem],
    existing_snoozed_by_source: dict[str, ProductReviewItem] | None = None,
) -> tuple[ProductReviewItem, bool]:
    case_type = _case_type(candidate)
    fingerprint = _review_fingerprint(cluster, candidate)
    applied = bool(
        mode == "on" and candidate.band in {"confirmed", "auto_high"}
    )
    reasons = {
        **candidate.evidence(cluster, mode=mode, applied=applied),
        "representative_description": cluster.representative_description,
        "supplier_name": cluster.supplier_name,
        "candidate_name": candidate.product.nome_canonico,
        "row_ids": cluster.recent_row_ids,
        "row_ids_total": cluster.impact_rows,
    }
    reasons_json = _canonical_json(reasons)
    item = existing_by_identity.get((cluster.source_key, candidate.product.id))
    if item is None:
        item = existing_by_fingerprint.get(fingerprint)
    if item is not None and item.status in {"resolved", "dismissed"}:
        # Una decisione umana sopravvive a rigenerazione e a cambi di
        # case_type/versione algoritmo.
        return item, False
    snoozed_keeper = (
        existing_snoozed_by_source.get(cluster.source_key)
        if existing_snoozed_by_source is not None
        else None
    )
    duplicate_to_stale: ProductReviewItem | None = None
    if snoozed_keeper is not None and snoozed_keeper is not item:
        # Lo snooze è del cluster, non del singolo candidato: se il matcher
        # cambia candidato, il keeper rimandato viene trasferito invece di
        # creare un caso aperto immediato che aggira il rimando.
        if item is not None and item.status in {"open", "applied", "stale"}:
            duplicate_to_stale = item
        item = snoozed_keeper
    is_new = item is None
    if is_new:
        item = ProductReviewItem(
            fingerprint=fingerprint,
            case_type=case_type,
            source_key=cluster.source_key,
            supplier_id=cluster.supplier_id,
            candidate_product_id=candidate.product.id,
            related_product_id=candidate.second_product_id,
            status="applied" if applied else "open",
            algorithm_version=ALGORITHM_VERSION,
        )
        db.add(item)
    # Rimuovi identità vecchie del keeper trasferito dalle mappe.
    for identity, mapped in list(existing_by_identity.items()):
        if mapped is item and identity != (cluster.source_key, candidate.product.id):
            del existing_by_identity[identity]
    for mapped_fingerprint, mapped in list(existing_by_fingerprint.items()):
        if mapped is item and mapped_fingerprint != fingerprint:
            del existing_by_fingerprint[mapped_fingerprint]
    existing_by_identity[(cluster.source_key, candidate.product.id)] = item
    existing_by_fingerprint[fingerprint] = item
    now = datetime.now()
    snooze_active = bool(
        item.status == "snoozed"
        and (item.snoozed_until is None or item.snoozed_until > now)
    )
    snooze_expired = bool(item.status == "snoozed" and not snooze_active)

    values = {
        "fingerprint": fingerprint,
        "case_type": case_type,
        "source_key": cluster.source_key,
        "supplier_id": cluster.supplier_id,
        "candidate_product_id": candidate.product.id,
        "related_product_id": candidate.second_product_id,
        # Applicato in on non è un caso aperto da verificare; tornando in
        # shadow lo stesso caso sistema si riapre come proposta. Uno snooze
        # attivo resta snoozed ma impatto/reasons vengono aggiornati; uno
        # scaduto si riapre.
        "status": "snoozed" if snooze_active else "applied" if applied else "open",
        "score": candidate.score,
        "confidence_band": _confidence_band(candidate),
        "reasons_json": reasons_json,
        "impact_spend_eur": cluster.impact_spend.quantize(Decimal("0.01")),
        "impact_rows": cluster.impact_rows,
        "impact_suppliers": 1,
        "impact_hotels": len(cluster.hotel_ids),
        "last_seen_at": (
            datetime.combine(cluster.last_seen, datetime.min.time())
            if cluster.last_seen
            else None
        ),
        "priority_score": _priority_score(cluster, candidate),
        "algorithm_version": ALGORITHM_VERSION,
    }
    changed = is_new or any(getattr(item, key) != value for key, value in values.items())
    if snooze_expired:
        changed = True
    if duplicate_to_stale is not None and duplicate_to_stale.status != "stale":
        duplicate_to_stale.status = "stale"
        duplicate_to_stale.snoozed_until = None
        duplicate_to_stale.updated_at = now
        duplicate_to_stale.version = int(duplicate_to_stale.version or 1) + 1
        changed = True
    if changed:
        for key, value in values.items():
            setattr(item, key, value)
        if snooze_expired:
            item.snoozed_until = None
            item.decision_id = None
        item.updated_at = now
        if not is_new:
            item.version = int(item.version or 1) + 1
    if existing_snoozed_by_source is not None:
        if item.status == "snoozed":
            existing_snoozed_by_source[cluster.source_key] = item
        else:
            existing_snoozed_by_source.pop(cluster.source_key, None)
    return item, changed


def _alias_identity_key(alias: ProductAlias) -> tuple[int, str, str, int | None, str | None]:
    return (
        alias.product_id,
        alias.normalized,
        alias.scope,
        alias.supplier_id,
        alias.supplier_code_normalized or None,
    )


def _upsert_suggested_alias(
    db: Session,
    cluster: SourceCluster,
    candidate: Candidate,
    aliases_by_identity: dict[tuple[int, str, str, int | None, str | None], ProductAlias],
    aliases_by_product_name: dict[tuple[int, str], list[ProductAlias]],
    *,
    mode: str,
) -> ProductAlias | None:
    """Alias suggerito supplier-scoped; mai appropriazione di alias esistenti."""
    if candidate.band not in {
        "confirmed", "auto_high", "suggested_high", "suggested_medium", "suggested_low"
    }:
        return candidate.alias
    if candidate.alias is not None and candidate.alias.status == "confirmed":
        return candidate.alias
    key = (
        candidate.product.id,
        cluster.normalized,
        "supplier",
        cluster.supplier_id,
        cluster.supplier_code or None,
    )
    alias = aliases_by_identity.get(key)
    if alias is not None:
        if alias.method == "matcher" and alias.status == "superseded":
            # Il candidato è tornato valido: riattiva la proposta matcher
            # invece di lasciarla superseded o crearne una duplicata.
            alias.status = "suggested"
            alias.confirmed = False
        elif alias.method != "matcher" or alias.status != "suggested":
            return alias
    else:
        # Se esiste già un alias globale/umano per lo stesso nome, non
        # allargare né duplicare silenziosamente l'identità.
        if any(
            item.status in {"confirmed", "rejected"}
            for item in aliases_by_product_name.get(
                (candidate.product.id, cluster.normalized), []
            )
        ):
            return candidate.alias
        alias = ProductAlias(
            uuid=str(uuid.uuid4()),
            product_id=candidate.product.id,
            supplier_id=cluster.supplier_id,
            descrizione=cluster.representative_description,
            normalized=cluster.normalized,
            supplier_code=cluster.rows[0].codice_articolo_fornitore if cluster.rows else None,
            supplier_code_normalized=cluster.supplier_code,
            scope="supplier",
            status="suggested",
            confirmed=False,
            method="matcher",
            algorithm_version=ALGORITHM_VERSION,
        )
        ensure_alias_identity_fields(alias)
        db.add(alias)
        aliases_by_identity[key] = alias
        aliases_by_product_name.setdefault(
            (candidate.product.id, cluster.normalized), []
        ).append(alias)

    evidence_json = _canonical_json(candidate.evidence(cluster, mode=mode, applied=False))
    changed = (
        alias.score != candidate.score
        or alias.evidence_json != evidence_json
        or alias.algorithm_version != ALGORITHM_VERSION
    )
    if changed:
        alias.score = candidate.score
        alias.evidence_json = evidence_json
        alias.algorithm_version = ALGORITHM_VERSION
        alias.updated_at = datetime.now()
        alias.version = int(alias.version or 1) + 1
    return alias


def _supersede_stale_matcher_aliases(
    matcher_aliases_by_source: dict[tuple[int, str], list[ProductAlias]],
    cluster: SourceCluster,
    candidate: Candidate | None,
) -> int:
    keep_product_id = (
        candidate.product.id
        if candidate is not None
        and candidate.band in {
            "confirmed", "auto_high", "suggested_high", "suggested_medium",
            "suggested_low",
        }
        else None
    )
    changed = 0
    for alias in matcher_aliases_by_source.get(
        (cluster.supplier_id, cluster.normalized), []
    ):
        if (
            alias.method == "matcher"
            and alias.status == "suggested"
            and alias.scope == "supplier"
            and alias.product_id != keep_product_id
        ):
            set_alias_status(alias, "superseded")
            changed += 1
    return changed


def _row_match_values(
    row: InvoiceRow,
    cluster: SourceCluster,
    candidate: Candidate | None,
    *,
    mode: str,
    existing: InvoiceRowMatch | None,
    alias: ProductAlias | None,
) -> tuple[dict[str, Any], bool, bool]:
    """Valori match + (changed_product_id, filled_now).

    ``filled_product_id`` in evidenza è provenienza di rollback e viene
    impostata solo se il matcher riempie ora la riga o l'aveva già
    riempita in precedenza. Un product_id preesistente non entra mai qui:
    le righe protette sono escluse dal cluster.
    """
    previously_filled = _matcher_filled(existing, row)
    can_apply = bool(
        mode == "on"
        and candidate is not None
        and candidate.band in {"confirmed", "auto_high"}
        and not candidate.hard_conflicts
    )
    filled_now = False
    product_id_changed = False
    if can_apply and candidate is not None:
        if row.product_id is None:
            row.product_id = candidate.product.id
            filled_now = True
            product_id_changed = True
        elif row.product_id != candidate.product.id and previously_filled:
            # Solo un precedente riempimento matcher può essere corretto.
            row.product_id = candidate.product.id
            filled_now = True
            product_id_changed = True
        applied = row.product_id == candidate.product.id
        filled_product_id = bool(applied and (previously_filled or filled_now))
    else:
        applied = False
        filled_product_id = False
        if previously_filled:
            # Shadow o candidato non più applicabile: rollback del solo
            # riempimento tracciato matcher.
            row.product_id = None
            product_id_changed = True

    if candidate is None:
        status = "unmatched"
        method = "matcher_unmatched"
        product_id = None
        score = None
        evidence = {
            "source": "product_matcher",
            "algorithm_version": ALGORITHM_VERSION,
            "mode": mode,
            "applied": False,
            "filled_product_id": False,
            "filled_by": None,
            "source_key": cluster.source_key,
            "band": "unmatched",
            "explanations": ["Nessun candidato deterministico sufficiente."],
            "source_attributes": cluster.attributes.evidence(),
        }
    else:
        if applied:
            status = candidate.band
        elif candidate.band == "conflict":
            status = "conflict"
        elif candidate.band == "variant_candidate":
            status = "suggested"
        elif candidate.band == "unmatched":
            status = "unmatched"
        else:
            status = "suggested"
        method = candidate.method
        if candidate.band == "conflict":
            method = "matcher_conflict"
        elif candidate.band == "variant_candidate":
            method = "matcher_variant"
        product_id = candidate.product.id if candidate.band != "unmatched" else None
        score = candidate.score
        evidence = candidate.evidence(
            cluster,
            mode=mode,
            applied=applied,
            filled_product_id=filled_product_id,
            filled_now=filled_now,
        )

    values = {
        "product_id": product_id,
        "alias_id": alias.id if alias else None,
        "status": status,
        "method": method,
        "score": score,
        "algorithm_version": ALGORITHM_VERSION,
        "evidence_json": _canonical_json(evidence),
        "decided_by": "system",
    }
    return values, product_id_changed, filled_now


def _input_signature(db: Session, *, mode: str) -> str:
    """Hash degli input che possono cambiare candidati/priorità.

    Include contenuti (non solo conteggi/versioni), date fattura, hotel,
    policy, attributi, validità alias, relazioni, decisioni umane,
    impostazioni legacy rilevanti, modalità e data corrente. Esclude gli
    output derivati del matcher (match/alias suggeriti/casi aperti e
    riempimenti tracciati): così può essere calcolata sullo snapshot di
    lettura prima della scrittura e resta stabile dopo il rebuild. Se un
    input cambia durante il rebuild, la firma salvata è quella vecchia e
    il controllo successivo rileva la differenza.
    """
    digest = hashlib.sha256()
    digest.update(ALGORITHM_VERSION.encode())
    digest.update(b"|mode=")
    digest.update(mode.encode())
    digest.update(b"|date=")
    digest.update(date.today().isoformat().encode())

    queries = [
        (
            "suppliers",
            select(Supplier.id, Supplier.ragione_sociale).order_by(Supplier.id),
        ),
        (
            "invoices",
            select(Invoice.id, Invoice.supplier_id, Invoice.data).order_by(Invoice.id),
        ),
        (
            "invoice_meta",
            select(InvoiceMeta.invoice_id, InvoiceMeta.hotel_id).order_by(
                InvoiceMeta.invoice_id
            ),
        ),
        (
            "rows",
            select(
                InvoiceRow.id,
                InvoiceRow.invoice_id,
                InvoiceRow.product_id,
                InvoiceRow.descrizione_originale,
                InvoiceRow.descrizione_normalizzata,
                InvoiceRow.codice_articolo_fornitore,
                InvoiceRow.codice_articolo_normalizzato,
                InvoiceRow.quantita,
                InvoiceRow.unita_originale,
                InvoiceRow.unita_normalizzata,
                InvoiceRow.totale_riga,
                InvoiceRowMatch.product_id,
                InvoiceRowMatch.method,
                InvoiceRowMatch.algorithm_version,
                InvoiceRowMatch.decided_by,
                InvoiceRowMatch.evidence_json,
            )
            .outerjoin(
                InvoiceRowMatch,
                InvoiceRowMatch.invoice_row_id == InvoiceRow.id,
            )
            .order_by(InvoiceRow.id),
        ),
        (
            "policies",
            select(
                InvoiceRowPolicy.row_id,
                InvoiceRowPolicy.analysis_status,
                InvoiceRowPolicy.exclusion_reason,
                InvoiceRowPolicy.manually_reviewed,
            ).order_by(InvoiceRowPolicy.row_id),
        ),
        (
            "products",
            select(
                Product.id,
                Product.nome_canonico,
                Product.nome_normalizzato,
                Product.categoria,
                Product.sottocategoria,
                Product.marca,
                Product.gusto,
                Product.contenuto_quantita,
                Product.contenuto_unita,
                Product.pezzi_confezione,
                Product.unita_vendita,
                Product.codice,
                Product.unita_base,
                Product.status,
                Product.merged_into_id,
            ).order_by(Product.id),
        ),
        (
            "aliases",
            select(
                ProductAlias.id,
                ProductAlias.product_id,
                ProductAlias.supplier_id,
                ProductAlias.descrizione,
                ProductAlias.normalized,
                ProductAlias.supplier_code,
                ProductAlias.supplier_code_normalized,
                ProductAlias.scope,
                ProductAlias.status,
                ProductAlias.confirmed,
                ProductAlias.method,
                ProductAlias.valid_from,
                ProductAlias.valid_to,
            )
            .where(
                or_(
                    ProductAlias.method.is_(None),
                    ProductAlias.method != "matcher",
                )
            )
            .order_by(ProductAlias.id),
        ),
        (
            "relationships",
            select(
                ProductRelationship.id,
                ProductRelationship.source_product_id,
                ProductRelationship.target_product_id,
                ProductRelationship.relation_type,
                ProductRelationship.status,
                ProductRelationship.method,
                ProductRelationship.decided_by,
            ).order_by(ProductRelationship.id),
        ),
        (
            "matches",
            select(
                InvoiceRowMatch.id,
                InvoiceRowMatch.invoice_row_id,
                InvoiceRowMatch.product_id,
                InvoiceRowMatch.alias_id,
                InvoiceRowMatch.status,
                InvoiceRowMatch.method,
                InvoiceRowMatch.algorithm_version,
                InvoiceRowMatch.evidence_json,
                InvoiceRowMatch.decided_by,
            )
            .where(
                or_(
                    InvoiceRowMatch.algorithm_version.is_(None),
                    InvoiceRowMatch.algorithm_version.notin_(
                        _MATCHER_ALGORITHM_VERSIONS
                    ),
                    InvoiceRowMatch.method.is_(None),
                    InvoiceRowMatch.method.notin_(_MATCHER_METHODS),
                    InvoiceRowMatch.decided_by.is_not(None)
                    & (InvoiceRowMatch.decided_by != "system"),
                )
            )
            .order_by(InvoiceRowMatch.id),
        ),
        (
            "review_items",
            select(
                ProductReviewItem.id,
                ProductReviewItem.source_key,
                ProductReviewItem.supplier_id,
                ProductReviewItem.candidate_product_id,
                ProductReviewItem.status,
                ProductReviewItem.snoozed_until,
                ProductReviewItem.decision_id,
            )
            .where(
                ProductReviewItem.status.in_(
                    ["snoozed", "resolved", "dismissed"]
                )
            )
            .order_by(ProductReviewItem.id),
        ),
        (
            "settings",
            select(AppSetting.key, AppSetting.value)
            .where(
                AppSetting.key.in_(
                    [
                        "product_groups",
                        "product_configs",
                        "product_tracking",
                        "product_identity_v1_mode",
                    ]
                )
            )
            .order_by(AppSetting.key),
        ),
    ]
    for label, stmt in queries:
        digest.update(b"\n[")
        digest.update(label.encode())
        digest.update(b"]")
        for record in db.execute(stmt).yield_per(1000):
            values = tuple(record)
            if label == "rows":
                # Ultime cinque colonne: match collegato. Un riempimento
                # tracciato del matcher è output derivato, non input.
                (
                    match_product_id,
                    match_method,
                    match_algorithm,
                    match_decided_by,
                    match_evidence,
                ) = values[-5:]
                evidence = {}
                if match_evidence:
                    try:
                        parsed = json.loads(match_evidence)
                    except (TypeError, ValueError):
                        parsed = {}
                    evidence = parsed if isinstance(parsed, dict) else {}
                matcher_filled = bool(
                    values[2] is not None
                    and values[2] == match_product_id
                    and match_algorithm in _MATCHER_ALGORITHM_VERSIONS
                    and match_method in _MATCHER_METHODS
                    and match_decided_by in {None, "system"}
                    and evidence.get("filled_product_id")
                    and evidence.get("filled_by") == "product_identity_v1"
                )
                values = values[:2] + (None if matcher_filled else values[2],) + values[3:-5]
            elif label == "aliases":
                # Normalizza i default identità che il rebuild può
                # materializzare, per non auto-invalidare la firma.
                values = list(values)
                if not values[7]:  # scope
                    values[7] = "supplier" if values[2] else "global"
                if not values[8]:  # status
                    values[8] = "confirmed" if values[9] else "suggested"
                values = tuple(values)
            # repr di tupla è deterministico per tipi SQLite/SQLAlchemy
            # (str/int/Decimal/date/bool/None) e molto più veloce di una
            # serializzazione campo per campo su archivi grandi.
            digest.update(repr(values).encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


def _active_product_clause():
    return (Product.status == "active") & (Product.merged_into_id.is_(None))


def _non_matcher_alias_clause():
    return or_(ProductAlias.method.is_(None), ProductAlias.method != "matcher")


def _targeted_candidate_ids(
    db: Session, cluster: SourceCluster
) -> tuple[list[int], bool]:
    """Candidati incrementali via query indicizzate/mirate.

    Evita di costruire l'indice completo (estrazione attributi di tutto il
    catalogo) a ogni import fattura. Blocchi token enormi vengono tagliati
    deterministicamente e segnalati come troncati.
    """
    source = cluster.attributes
    ranked: dict[int, int] = {}
    truncated = False

    def add(ids: Iterable[int], priority: int) -> None:
        nonlocal truncated
        ordered = sorted(set(int(item) for item in ids))
        if len(ordered) > _CandidateIndex._BLOCK_SLICE:
            truncated = True
            ordered = ordered[: _CandidateIndex._BLOCK_SLICE]
        for product_id in ordered:
            if product_id not in ranked or priority < ranked[product_id]:
                ranked[product_id] = priority

    def product_ids(stmt) -> list[int]:
        return list(db.scalars(stmt.limit(_CandidateIndex._BLOCK_SLICE + 1)).all())

    if source.supplier_code:
        add(
            product_ids(
                select(ProductAlias.product_id)
                .join(Product, Product.id == ProductAlias.product_id)
                .where(
                    _active_product_clause(),
                    ProductAlias.scope == "supplier",
                    ProductAlias.supplier_id == cluster.supplier_id,
                    ProductAlias.supplier_code_normalized == source.supplier_code,
                    ProductAlias.status != "superseded",
                    _non_matcher_alias_clause(),
                )
            ),
            0,
        )
    if source.ean:
        add(
            product_ids(
                select(Product.id).where(
                    _active_product_clause(), Product.codice == source.ean
                )
            ),
            1,
        )
        add(
            product_ids(
                select(ProductAlias.product_id)
                .join(Product, Product.id == ProductAlias.product_id)
                .where(
                    _active_product_clause(),
                    ProductAlias.supplier_code == source.ean,
                    ProductAlias.status != "superseded",
                    _non_matcher_alias_clause(),
                )
            ),
            1,
        )
    add(
        product_ids(
            select(Product.id).where(
                _active_product_clause(),
                Product.nome_normalizzato == source.normalized,
            )
        ),
        2,
    )
    add(
        product_ids(
            select(ProductAlias.product_id)
            .join(Product, Product.id == ProductAlias.product_id)
            .where(
                _active_product_clause(),
                ProductAlias.normalized == source.normalized,
                ProductAlias.status != "superseded",
                _non_matcher_alias_clause(),
            )
        ),
        2,
    )
    if source.brand and source.category:
        brand_token = source.brand.split()[0]
        add(
            product_ids(
                select(Product.id).where(
                    _active_product_clause(),
                    func.lower(Product.marca).like(like_contains_pattern(brand_token), escape="\\"),
                    func.lower(Product.categoria).like(
                        like_contains_pattern(source.category.split()[0]), escape="\\"
                    ),
                )
            ),
            5,
        )

    token_blocks: list[tuple[int, str, list[int]]] = []
    for token in source.signature:
        if len(token) < 2:
            continue
        pattern = like_contains_pattern(token)
        ids = product_ids(
            select(Product.id).where(
                _active_product_clause(),
                Product.nome_normalizzato.like(pattern, escape="\\"),
            )
        )
        alias_ids = product_ids(
            select(ProductAlias.product_id)
            .join(Product, Product.id == ProductAlias.product_id)
            .where(
                _active_product_clause(),
                ProductAlias.normalized.like(pattern, escape="\\"),
                ProductAlias.status != "superseded",
                _non_matcher_alias_clause(),
            )
        )
        combined = sorted(set(ids) | set(alias_ids))
        token_blocks.append((len(combined), token, combined))
    for _size, _token, ids in sorted(token_blocks)[:3]:
        add(ids, 4)

    ordered = [
        product_id
        for product_id, _priority in sorted(
            ranked.items(), key=lambda item: (item[1], item[0])
        )
    ]
    if len(ordered) > MAX_CANDIDATES_PER_CLUSTER:
        truncated = True
    return ordered[:MAX_CANDIDATES_PER_CLUSTER], truncated


def _previous_matcher_report(db: Session) -> dict[str, Any]:
    setting = db.get(AppSetting, MATCHER_REPORT_KEY)
    if setting and setting.value:
        try:
            parsed = json.loads(setting.value)
        except (TypeError, ValueError):
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def full_rebuild_running() -> bool:
    with _FULL_REBUILD_COUNT_LOCK:
        return _FULL_REBUILD_COUNT > 0


def queue_incremental_rebuild(invoice_ids: Iterable[int]) -> bool:
    """Accoda/coalesce import arrivati durante un rebuild completo.

    L'import non aspetta l'intero full: un worker attende la fine e poi
    processa tutti gli invoice accodati in un unico incrementale.
    """
    ids = {int(item) for item in invoice_ids}
    if not ids:
        return False
    with _PENDING_LOCK:
        _PENDING_INVOICE_IDS.update(ids)
        if _PENDING_WORKER_RUNNING.is_set():
            return True
        _PENDING_WORKER_RUNNING.set()

    def _drain() -> None:
        while True:
            _FULL_REBUILD_DONE.wait()
            with _PENDING_LOCK:
                pending = sorted(_PENDING_INVOICE_IDS)
                _PENDING_INVOICE_IDS.clear()
                if not pending:
                    _PENDING_WORKER_RUNNING.clear()
                    return
            try:
                from .database import SessionLocal

                db = SessionLocal()
                try:
                    rebuild_product_candidates(db, invoice_ids=pending)
                except Exception:  # noqa: BLE001
                    db.rollback()
                    import logging

                    logging.getLogger(__name__).exception(
                        "Matcher identità prodotti: incrementale accodato non completato"
                    )
                finally:
                    db.close()
            except Exception:  # noqa: BLE001
                import logging

                logging.getLogger(__name__).exception(
                    "Matcher identità prodotti: worker incrementale non completato"
                )

    threading.Thread(
        target=_drain, name="eye-product-matcher-incremental", daemon=True
    ).start()
    return True


def rebuild_product_candidates(
    db: Session,
    *,
    row_ids: Iterable[int] | None = None,
    invoice_ids: Iterable[int] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Genera candidati shadow/on in modo deterministico e idempotente."""
    full = row_ids is None and invoice_ids is None
    if not full and commit and invoice_ids is not None and full_rebuild_running():
        # Import durante il full: accoda/coalesce invece di aspettare il
        # lock per l'intera generazione completa.
        queue_incremental_rebuild(invoice_ids)
        return {
            "mode": get_product_identity_mode(db),
            "algorithm_version": ALGORITHM_VERSION,
            "full": False,
            "skipped": False,
            "queued": True,
            "signature_scope": "incremental",
        }
    if full:
        global _FULL_REBUILD_COUNT
        with _FULL_REBUILD_COUNT_LOCK:
            _FULL_REBUILD_COUNT += 1
            _FULL_REBUILD_DONE.clear()
    try:
        # Stesso lock di decisioni/undo/modalità: il rebuild carica,
        # valuta e committa a blocchi senza finestre in cui una decisione
        # umana possa essere applicata e poi sovrascritta dallo snapshot
        # matcher. L'import incrementale durante un full resta accodato
        # sopra, prima di qualunque attesa sul lock.
        with identity_write_lock(db, expire=True), _REBUILD_LOCK:
            return _rebuild_product_candidates_locked(
                db, row_ids=row_ids, invoice_ids=invoice_ids, commit=commit
            )
    finally:
        if full:
            with _FULL_REBUILD_COUNT_LOCK:
                _FULL_REBUILD_COUNT -= 1
                if _FULL_REBUILD_COUNT == 0:
                    _FULL_REBUILD_DONE.set()


def _rebuild_product_candidates_locked(
    db: Session,
    *,
    row_ids: Iterable[int] | None = None,
    invoice_ids: Iterable[int] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    mode = get_product_identity_mode(db)
    full = row_ids is None and invoice_ids is None
    previous = _previous_matcher_report(db)
    report: dict[str, Any] = {
        "mode": mode,
        "algorithm_version": ALGORITHM_VERSION,
        "full": full,
        "skipped": mode == "off",
        "clusters": 0,
        "rows_evaluated": 0,
        "protected_rows": 0,
        "candidates": {},
        "candidates_truncated_clusters": 0,
        "review_items_created_or_updated": 0,
        "review_items_stale": 0,
        "row_matches_created_or_updated": 0,
        "product_ids_filled": 0,
        "aliases_superseded": 0,
        "input_signature": None,
        "signature_scope": "full" if full else "incremental",
    }
    if mode == "off":
        return report

    # Firma sullo snapshot di lettura, prima di qualunque scrittura: non
    # tiene il write lock SQLite durante la scansione completa.
    full_input_signature = _input_signature(db, mode=mode) if full else None
    clusters, matches, protected_rows, seed_source_keys = _load_clusters(
        db, row_ids=row_ids, invoice_ids=invoice_ids
    )
    report["clusters"] = len(clusters)
    report["rows_evaluated"] = sum(cluster.impact_rows for cluster in clusters)
    report["protected_rows"] = protected_rows

    candidate_ids_by_cluster: dict[str, tuple[list[int], bool]] = {}
    if full:
        products = db.scalars(
            select(Product).where(_active_product_clause()).order_by(Product.id)
        ).all()
        aliases = db.scalars(select(ProductAlias).order_by(ProductAlias.id)).all()
        aliases_by_product: dict[int, list[ProductAlias]] = defaultdict(list)
        for alias in aliases:
            ensure_alias_identity_fields(alias)
            aliases_by_product[alias.product_id].append(alias)
        index = _CandidateIndex(products, aliases_by_product)
        products_by_id = index.products
        attributes_by_id = index.attributes
        for cluster in clusters:
            candidate_ids_by_cluster[cluster.source_key] = index.candidate_ids(cluster)
        relationships = db.scalars(
            select(ProductRelationship).where(
                ProductRelationship.relation_type == "not_same",
                ProductRelationship.status == "confirmed",
            )
        ).all()
        review_items = db.scalars(select(ProductReviewItem)).all()
    else:
        for cluster in clusters:
            candidate_ids_by_cluster[cluster.source_key] = _targeted_candidate_ids(
                db, cluster
            )
        candidate_product_ids = {
            product_id
            for ids, _truncated in candidate_ids_by_cluster.values()
            for product_id in ids
        }
        products = (
            db.scalars(
                select(Product)
                .where(
                    _active_product_clause(),
                    Product.id.in_(candidate_product_ids),
                )
                .order_by(Product.id)
            ).all()
            if candidate_product_ids
            else []
        )
        products_by_id = {product.id: product for product in products}
        attributes_by_id = {
            product.id: _product_attributes(product) for product in products
        }
        cluster_normalized = {cluster.normalized for cluster in clusters}
        cluster_suppliers = {cluster.supplier_id for cluster in clusters}
        alias_clauses = []
        if candidate_product_ids:
            alias_clauses.append(ProductAlias.product_id.in_(candidate_product_ids))
        if cluster_normalized:
            alias_clauses.append(
                (ProductAlias.normalized.in_(cluster_normalized))
                & (ProductAlias.supplier_id.in_(cluster_suppliers))
                & (ProductAlias.method == "matcher")
            )
        aliases = (
            db.scalars(
                select(ProductAlias)
                .where(or_(*alias_clauses))
                .order_by(ProductAlias.id)
            ).all()
            if alias_clauses
            else []
        )
        aliases_by_product = defaultdict(list)
        for alias in aliases:
            ensure_alias_identity_fields(alias)
            aliases_by_product[alias.product_id].append(alias)
        relationships = (
            db.scalars(
                select(ProductRelationship).where(
                    ProductRelationship.relation_type == "not_same",
                    ProductRelationship.status == "confirmed",
                    ProductRelationship.source_product_id.in_(candidate_product_ids),
                    ProductRelationship.target_product_id.in_(candidate_product_ids),
                )
            ).all()
            if candidate_product_ids
            else []
        )
        review_source_keys = seed_source_keys | {
            cluster.source_key for cluster in clusters
        }
        review_items = (
            db.scalars(
                select(ProductReviewItem).where(
                    ProductReviewItem.source_key.in_(review_source_keys)
                )
            ).all()
            if review_source_keys
            else []
        )

    not_same_pairs = {
        frozenset((item.source_product_id, item.target_product_id))
        for item in relationships
    }
    aliases_by_identity = {_alias_identity_key(alias): alias for alias in aliases}
    aliases_by_product_name: dict[tuple[int, str], list[ProductAlias]] = defaultdict(list)
    matcher_aliases_by_source: dict[tuple[int, str], list[ProductAlias]] = defaultdict(list)
    for alias in aliases:
        aliases_by_product_name[(alias.product_id, alias.normalized)].append(alias)
        if (
            alias.method == "matcher"
            and alias.scope == "supplier"
            and alias.supplier_id is not None
        ):
            matcher_aliases_by_source[(alias.supplier_id, alias.normalized)].append(alias)

    # Riconcilia duplicati preesistenti stessa sorgente+candidato: resta
    # l'identità umana (risolta/rimandata), gli open/applied duplicati
    # diventano stale invece di restare aperti con impatto arbitrario.
    review_groups: dict[tuple[str, int], list[ProductReviewItem]] = defaultdict(list)
    for item in review_items:
        if item.candidate_product_id is not None:
            review_groups[(item.source_key, item.candidate_product_id)].append(item)

    def _review_keeper_key(item: ProductReviewItem):
        status_rank = {
            "resolved": 0,
            "dismissed": 0,
            "snoozed": 1,
            "applied": 2,
            "open": 3,
            "stale": 4,
        }.get(item.status, 5)
        snoozed_until = item.snoozed_until or datetime.min
        return (status_rank, -snoozed_until.toordinal(), item.id)

    review_by_identity: dict[tuple[str, int], ProductReviewItem] = {}
    for identity, items in review_groups.items():
        keeper = sorted(items, key=_review_keeper_key)[0]
        review_by_identity[identity] = keeper
        for duplicate in items:
            if duplicate is not keeper and duplicate.status in {"open", "applied"}:
                duplicate.status = "stale"
                duplicate.updated_at = datetime.now()
                duplicate.version = int(duplicate.version or 1) + 1
                report["review_items_stale"] += 1
    review_by_fingerprint = {
        item.fingerprint: item
        for item in review_by_identity.values()
        if item.fingerprint
    }
    snoozed_by_source: dict[str, ProductReviewItem] = {}
    for item in review_items:
        if item.status != "snoozed":
            continue
        current = snoozed_by_source.get(item.source_key)
        if current is None or (
            (item.snoozed_until or datetime.min, item.id)
            > (current.snoozed_until or datetime.min, current.id)
        ):
            snoozed_by_source[item.source_key] = item
    seen_identities: set[tuple[str, int]] = set()
    band_counts: Counter[str] = Counter()
    evaluated_clusters: list[tuple[SourceCluster, Candidate | None, ProductAlias | None]] = []

    with db.no_autoflush:
        for cluster in clusters:
            candidate_ids, truncated = candidate_ids_by_cluster[cluster.source_key]
            if len(candidate_ids) > 15:
                # Pre-filtro economico: valuta in dettaglio solo i 15 più
                # promettenti; il taglio è dichiarato e blocca automatismi.
                def _cheap_key(product_id: int):
                    attrs = attributes_by_id[product_id]
                    aliases = [
                        alias
                        for alias in aliases_by_product.get(product_id, [])
                        if alias.method != "matcher"
                    ]
                    confirmed_code = any(
                        alias.status == "confirmed"
                        and cluster.supplier_code
                        and alias.scope == "supplier"
                        and alias.supplier_id == cluster.supplier_id
                        and alias.supplier_code_normalized == cluster.supplier_code
                        for alias in aliases
                    )
                    confirmed_exact = any(
                        alias.status == "confirmed"
                        and alias.normalized == cluster.normalized
                        and _alias_scope_applies(alias, cluster.supplier_id)
                        for alias in aliases
                    )
                    exact_rank = (
                        3
                        if attrs.normalized == cluster.normalized
                        else 2
                        if any(
                            alias.normalized == cluster.normalized
                            for alias in aliases
                        )
                        else 1
                        if attrs.signature == cluster.attributes.signature
                        else 0
                    )
                    union = cluster.attributes.tokens | attrs.tokens
                    overlap = (
                        Decimal(len(cluster.attributes.tokens & attrs.tokens))
                        / Decimal(len(union))
                        if union else Decimal("0")
                    )
                    return (
                        -(3 if confirmed_code else 2 if confirmed_exact else 0),
                        -exact_rank,
                        -overlap,
                        product_id,
                    )

                candidate_ids = sorted(candidate_ids, key=_cheap_key)[:15]
                truncated = True
            if truncated:
                report["candidates_truncated_clusters"] += 1
            evaluated = [
                evaluate_candidate(
                    cluster,
                    products_by_id[product_id],
                    attributes_by_id[product_id],
                    aliases_by_product.get(product_id, []),
                )
                for product_id in candidate_ids
                if product_id in products_by_id
            ]
            candidates = _apply_margin(
                evaluated, truncated=truncated, not_same_pairs=not_same_pairs
            )
            candidate = candidates[0] if candidates else None
            if candidate is not None and candidate.band == "unmatched" and not (
                candidate.conflicts or candidate.score >= Decimal("0.50")
            ):
                candidate = None
            band = candidate.band if candidate else "unmatched"
            band_counts[band] += 1

            alias = None
            if candidate is not None:
                alias = _upsert_suggested_alias(
                    db,
                    cluster,
                    candidate,
                    aliases_by_identity,
                    aliases_by_product_name,
                    mode=mode,
                )
                if alias is not None and alias not in aliases_by_product[candidate.product.id]:
                    aliases_by_product[candidate.product.id].append(alias)
                    if alias.method == "matcher" and alias.supplier_id is not None:
                        matcher_aliases_by_source[
                            (alias.supplier_id, alias.normalized)
                        ].append(alias)
                if candidate.band in {
                    "confirmed", "auto_high", "suggested_high", "suggested_medium",
                    "suggested_low", "variant_candidate", "conflict",
                }:
                    item, changed = _upsert_review_item(
                        db,
                        cluster,
                        candidate,
                        mode=mode,
                        existing_by_identity=review_by_identity,
                        existing_by_fingerprint=review_by_fingerprint,
                        existing_snoozed_by_source=snoozed_by_source,
                    )
                    seen_identities.add((item.source_key, item.candidate_product_id))
                    if changed:
                        report["review_items_created_or_updated"] += 1
            report["aliases_superseded"] += _supersede_stale_matcher_aliases(
                matcher_aliases_by_source, cluster, candidate
            )
            evaluated_clusters.append((cluster, candidate, alias))

        # Full: tutti i casi non rigenerati sono stale. Incrementale: solo
        # i casi delle sorgenti seme valutate (candidato sparito/unmatched,
        # cambiato, protetto o escluso), senza toccare il resto della coda.
        for item in review_items:
            if (
                item.algorithm_version in _MATCHER_ALGORITHM_VERSIONS
                and item.status in {"open", "applied"}
                and (full or item.source_key in seed_source_keys)
                and (
                    item.candidate_product_id is None
                    or (item.source_key, item.candidate_product_id)
                    not in seen_identities
                )
            ):
                item.status = "stale"
                item.updated_at = datetime.now()
                item.version = int(item.version or 1) + 1
                report["review_items_stale"] += 1

    # Un solo flush assegna gli id di alias/review nuovi prima dei match.
    # Commit immediato: rilascia il write lock SQLite prima della fase
    # match, così altri scrittori non aspettano l'intero rebuild.
    db.flush()
    if commit:
        db.commit()

    match_inserts: list[dict[str, Any]] = []
    match_updates: list[dict[str, Any]] = []
    changed_match_row_ids: list[int] = []
    row_product_updates: dict[int | None, list[int]] = defaultdict(list)
    now = datetime.now()
    for cluster, candidate, alias in evaluated_clusters:
        applied_cluster = bool(
            mode == "on" and candidate and candidate.band in {"confirmed", "auto_high"}
        )
        if applied_cluster and candidate is not None and candidate.band == "auto_high":
            record_decision(
                db,
                action="auto_assign_cluster",
                actor="system",
                source_key=cluster.source_key,
                product_id=candidate.product.id,
                alias_id=alias.id if alias else None,
                after_json=_canonical_json(
                    {"row_ids": cluster.row_ids, "band": candidate.band}
                ),
                evidence_json=_canonical_json(
                    candidate.evidence(cluster, mode=mode, applied=True)
                ),
                algorithm_version=ALGORITHM_VERSION,
                idempotency_key=(
                    f"matcher:{ALGORITHM_VERSION}:"
                    f"{hashlib.sha256(cluster.source_key.encode()).hexdigest()}:"
                    f"{candidate.product.id}:{candidate.score}"
                ),
            )
        for row in cluster.rows:
            existing = matches.get(row.id)
            values, product_id_changed, filled = _row_match_values(
                row,
                cluster,
                candidate,
                mode=mode,
                existing=existing,
                alias=alias,
            )
            if filled:
                report["product_ids_filled"] += 1
            if product_id_changed:
                row_product_updates[row.product_id].append(row.id)
            if existing is None:
                match_inserts.append(
                    {
                        "invoice_row_id": row.id,
                        **values,
                        "decided_at": now,
                        "created_at": now,
                        "updated_at": now,
                        "version": 1,
                    }
                )
                changed_match_row_ids.append(row.id)
                report["row_matches_created_or_updated"] += 1
            elif product_id_changed or any(
                getattr(existing, key) != value for key, value in values.items()
            ):
                match_updates.append(
                    {
                        "id": existing.id,
                        **values,
                        "decided_at": now,
                        "updated_at": now,
                        "version": int(existing.version or 1) + 1,
                    }
                )
                changed_match_row_ids.append(row.id)
                report["row_matches_created_or_updated"] += 1

    # Commit a blocchi: il write lock SQLite viene rilasciato tra un
    # blocco e l'altro. Un'interruzione lascia stato parziale ma
    # idempotente: la firma/report finali non vengono salvati e il
    # controllo stale rigenera.
    if changed_match_row_ids:
        # Core bulk bypassa before_flush: si invalidano le asserzioni
        # pendenti delle righe toccate prima dei commit chunk; dopo i
        # chunk, capture_row_assertions accoda lo stato finale (C6).
        from .identity_sync import capture_matcher_bulk
        capture_matcher_bulk(db, changed_match_row_ids)
        db.flush()
    for target_product_id, changed_row_ids in row_product_updates.items():
        for start in range(0, len(changed_row_ids), 1000):
            db.execute(
                update(InvoiceRow)
                .where(
                    InvoiceRow.id.in_(changed_row_ids[start : start + 1000])
                )
                .values(product_id=target_product_id)
            )
            if commit:
                db.commit()
    for start in range(0, len(match_inserts), 1000):
        db.execute(insert(InvoiceRowMatch), match_inserts[start : start + 1000])
        if commit:
            db.commit()
    for start in range(0, len(match_updates), 1000):
        db.execute(update(InvoiceRowMatch), match_updates[start : start + 1000])
        if commit:
            db.commit()
    if changed_match_row_ids:
        # C6: asserzioni riga dallo stato finale dei match appena
        # scritti (solo affidabili; gli altri PC non producono
        # asserzioni proprie, le ricevono via pull).
        from .identity_sync import capture_row_assertions
        capture_row_assertions(db, changed_match_row_ids)
        db.flush()

    report["candidates"] = dict(sorted(band_counts.items()))
    report["generated_at"] = datetime.now().isoformat(timespec="seconds")
    db.flush()
    if full:
        report["input_signature"] = full_input_signature
        stored_report = {**report, "last_incremental": previous.get("last_incremental")}
    else:
        # Un incrementale non dichiara aggiornato l'intero database: la
        # firma completa precedente resta quella da confrontare all'avvio.
        report["full_input_signature"] = previous.get("input_signature")
        if previous.get("input_signature"):
            stored_report = {**previous, "last_incremental": report}
        else:
            stored_report = {
                "mode": mode,
                "algorithm_version": ALGORITHM_VERSION,
                "full": False,
                "input_signature": None,
                "last_incremental": report,
            }
    setting = db.get(AppSetting, MATCHER_REPORT_KEY)
    report_json = _canonical_json(stored_report)
    if setting is None:
        db.add(AppSetting(key=MATCHER_REPORT_KEY, value=report_json))
    elif setting.value != report_json:
        setting.value = report_json
    if commit:
        db.commit()
    else:
        db.flush()
    return report


def rebuild_product_candidates_if_stale(db: Session) -> dict[str, Any]:
    """Rigenerazione completa solo se input/versione sono cambiati."""
    mode = get_product_identity_mode(db)
    if mode == "off":
        return {"mode": mode, "skipped": True, "algorithm_version": ALGORITHM_VERSION}
    previous = _previous_matcher_report(db)
    if (
        previous.get("algorithm_version") == ALGORITHM_VERSION
        and previous.get("mode") == mode
        and previous.get("input_signature")
        and previous.get("input_signature") == _input_signature(db, mode=mode)
    ):
        # La firma è calcolata fuori dal lock per non bloccare le decisioni
        # durante la scansione. Prima di dichiarare "unchanged" rivalida
        # modalità/report sotto lock: un cambio modalità avvenuto nel
        # frattempo non deve far perdere il rebuild schedulato.
        with identity_write_lock(db, expire=True):
            current_mode = get_product_identity_mode(db)
            current_previous = _previous_matcher_report(db)
            if current_mode == mode and current_previous == previous:
                return {**previous, "skipped": True, "stale_check": "unchanged"}
    return rebuild_product_candidates(db)


_SCHEDULED_REBUILD = threading.Event()


def schedule_rebuild_product_candidates_if_stale() -> bool:
    """Avvia il rebuild completo fuori dal percorso sincrono di startup."""
    if _SCHEDULED_REBUILD.is_set():
        return False
    _SCHEDULED_REBUILD.set()

    def _run() -> None:
        try:
            from .database import SessionLocal

            db = SessionLocal()
            try:
                rebuild_product_candidates_if_stale(db)
            except Exception:  # noqa: BLE001
                db.rollback()
                import logging

                logging.getLogger(__name__).exception(
                    "Matcher identità prodotti: rebuild avvio non completato"
                )
            finally:
                db.close()
        finally:
            _SCHEDULED_REBUILD.clear()

    threading.Thread(
        target=_run, name="eye-product-matcher-rebuild", daemon=True
    ).start()
    return True


def matcher_diagnostics(db: Session) -> dict[str, Any]:
    """Aggregati shadow/on senza descrizioni: copertura, bande e impatto."""
    mode = get_product_identity_mode(db)
    report: dict[str, Any] = {}
    setting = db.get(AppSetting, MATCHER_REPORT_KEY)
    if setting and setting.value:
        try:
            parsed = json.loads(setting.value)
            if isinstance(parsed, dict):
                report = parsed
        except (TypeError, ValueError):
            report = {}

    def counts(column, where=None) -> dict[str, int]:
        stmt = select(column, func.count()).group_by(column)
        if where is not None:
            stmt = stmt.where(where)
        return {
            str(key or "non_indicato"): int(count or 0)
            for key, count in db.execute(stmt).all()
        }

    open_items = ProductReviewItem.status == "open"
    open_rows, open_spend = db.execute(
        select(
            func.coalesce(func.sum(ProductReviewItem.impact_rows), 0),
            func.coalesce(func.sum(ProductReviewItem.impact_spend_eur), 0),
        ).where(open_items)
    ).one()

    # Copertura righe prodotto per stato match; righe senza match separate.
    coverage_stmt = (
        select(
            func.coalesce(InvoiceRowMatch.status, "without_match"),
            func.count(InvoiceRow.id),
            func.coalesce(func.sum(func.abs(InvoiceRow.totale_riga)), 0),
        )
        .select_from(InvoiceRow)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(
            InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id
        )
        .where(
            (InvoiceRowPolicy.analysis_status.is_(None))
            | (InvoiceRowPolicy.analysis_status == "product")
        )
        .group_by(InvoiceRowMatch.status)
    )
    coverage = {
        str(status): {
            "rows": int(rows or 0),
            "absolute_spend_eur": round(float(spend or 0), 2),
        }
        for status, rows, spend in db.execute(coverage_stmt).all()
    }
    return {
        "mode": mode,
        "algorithm_version": ALGORITHM_VERSION,
        "last_rebuild": {
            key: report.get(key)
            for key in (
                "generated_at", "clusters", "rows_evaluated", "protected_rows",
                "candidates", "product_ids_filled",
            )
        },
        "last_incremental": report.get("last_incremental"),
        "review_items": {
            "total": int(db.scalar(select(func.count()).select_from(ProductReviewItem)) or 0),
            "by_status": counts(ProductReviewItem.status),
            "by_case_type": counts(ProductReviewItem.case_type, open_items),
            "by_confidence_band": counts(ProductReviewItem.confidence_band, open_items),
            "open_impact_rows": int(open_rows or 0),
            "open_impact_spend_eur": round(float(open_spend or 0), 2),
        },
        "row_match_coverage": coverage,
        "matcher_aliases_suggested": int(
            db.scalar(
                select(func.count())
                .select_from(ProductAlias)
                .where(
                    ProductAlias.method == "matcher",
                    ProductAlias.status == "suggested",
                )
            )
            or 0
        ),
    }
