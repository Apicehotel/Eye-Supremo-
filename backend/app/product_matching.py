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
import math
import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

from rapidfuzz import fuzz
from sqlalchemy import func, select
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
from .normalization import normalize_text, normalize_unit, parse_pack
from .product_identity import (
    ensure_alias_identity_fields,
    ensure_product_identity_fields,
    get_product_identity_mode,
    record_decision,
    resolve_active_product,
    set_alias_status,
)
from .product_recognition import name_signature, recognize
from .product_variants import flavors

ALGORITHM_VERSION = "matcher-v1"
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
    "matcher_diagnostics",
    "rebuild_product_candidates",
    "rebuild_product_candidates_if_stale",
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
    "classico", "classica", "extra", "premium", "professionale",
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
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True)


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
        return "conteggio"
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
        }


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
    recognition = recognize(text)
    signature = name_signature(text)
    tokens = frozenset(
        token
        for token in signature
        if token not in _UNIT_TOKENS and not token.isdigit()
    )

    flavor_values = list(flavors(text))
    if flavor:
        for item in re.split(r"\s*\+\s*|,|;", str(flavor)):
            item = normalize_text(item)
            if item and item not in flavor_values:
                flavor_values.append(item)

    pack = parse_pack(text)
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
        len(meaningful) < 2 and not (brand or recognition.get("brand") or code or ean)
    )
    return ProductAttributes(
        description=text,
        normalized=normalized,
        signature=signature,
        tokens=tokens,
        brand=normalize_text(brand or recognition.get("brand") or "") or None,
        category=normalize_text(category or recognition.get("category") or "") or None,
        subcategory=normalize_text(subcategory or recognition.get("subcategory") or "") or None,
        flavors=tuple(flavor_values),
        content_quantity=final_quantity,
        content_unit=final_unit,
        pack_count=int(final_pack) if final_pack else None,
        sale_unit=normalized_sale_unit,
        supplier_code=code,
        ean=ean,
        discriminants=frozenset(discriminants),
        generic=generic,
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

    @property
    def classification(self) -> str:
        return self.band

    def evidence(self, cluster: SourceCluster, *, mode: str, applied: bool) -> dict[str, Any]:
        return {
            "source": "product_matcher",
            "algorithm_version": ALGORITHM_VERSION,
            "mode": mode,
            "applied": applied,
            "filled_product_id": applied,
            "filled_by": "product_identity_v1" if applied else None,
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
        ensure_alias_identity_fields(alias)

    equal: list[str] = []
    missing: list[str] = []
    conflicts: list[str] = []
    hard: list[str] = []
    variants: list[str] = []
    explanations: list[str] = []

    exact_aliases = [
        alias
        for alias in alias_list
        if alias.normalized == source.normalized and _alias_scope_applies(alias, cluster.supplier_id)
    ]
    code_aliases = [
        alias
        for alias in alias_list
        if source.supplier_code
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
    if rejected or relationship_status == "not_same":
        return Candidate(
            product=product,
            attributes=candidate_attributes,
            score=Decimal("0"),
            band="blocked",
            method="rejected_alias" if rejected else "not_same",
            alias=rejected[0] if rejected else None,
            explanations=["Decisione o rifiuto esistente: candidato non riproposto."],
            conflicts=["decisione_esistente"],
            hard_conflicts=["decisione_esistente"],
            blocked=True,
        )

    confirmed_code = [
        alias for alias in code_aliases if alias.status == "confirmed" and _alias_valid_on(alias)
    ]
    confirmed_exact = [
        alias for alias in exact_aliases if alias.status == "confirmed" and _alias_valid_on(alias)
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
        if alias.status == "superseded"
        or (alias.status == "confirmed" and not _alias_valid_on(alias))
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
            and _alias_valid_on(alias)
            for alias in alias_list
        )
    )

    exact_name = source.normalized == candidate_attributes.normalized or bool(exact_aliases)
    signature_equal = bool(source.signature) and source.signature == candidate_attributes.signature
    token_union = source.tokens | candidate_attributes.tokens
    token_jaccard = (
        Decimal(len(source.tokens & candidate_attributes.tokens)) / Decimal(len(token_union))
        if token_union
        else Decimal("0")
    )
    fuzzy = Decimal(str(fuzz.token_set_ratio(source.normalized, candidate_attributes.normalized))) / Decimal("100")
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
    elif source.flavors or candidate_attributes.flavors:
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
    elif source_brand or candidate_brand:
        missing.append("marca")

    if source.category and candidate_attributes.category:
        if source.category == candidate_attributes.category and (
            not source.subcategory
            or not candidate_attributes.subcategory
            or source.subcategory == candidate_attributes.subcategory
        ):
            score += Decimal("0.03")
            equal.append("categoria")
        else:
            conflicts.append("categoria_diversa")
    elif source.category or candidate_attributes.category:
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
    elif source.pack_count or candidate_attributes.pack_count:
        missing.append("confezione")

    source_dimension = _unit_dimension(source.sale_unit)
    candidate_dimension = _unit_dimension(candidate_attributes.sale_unit)
    unit_equal = bool(
        source.sale_unit
        and candidate_attributes.sale_unit
        and source_dimension == candidate_dimension
    )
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

    method = "deterministic_text"
    alias: ProductAlias | None = None
    confirmed = False
    if confirmed_code:
        alias = confirmed_code[0]
        method = "supplier_code_confirmed"
        confirmed = True
        equal.append("codice_fornitore")
        explanations.insert(0, "Stesso codice articolo confermato per questo fornitore.")
        score = Decimal("1")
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

    caps: list[Decimal] = []
    if "gusto" in missing:
        caps.append(Decimal("0.89"))
        explanations.append("Gusto mancante in una delle due descrizioni.")
    if "contenuto" in missing:
        caps.append(Decimal("0.89"))
        explanations.append("Contenuto mancante in una delle due descrizioni.")
    if "marca" in missing:
        caps.append(Decimal("0.94"))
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
        explanations.append("Alias scaduto o superseded: non risolve l'identità.")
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


def _protected_match(match: InvoiceRowMatch | None, row: InvoiceRow) -> bool:
    """Match che il matcher non può riscrivere.

    Il matcher può aggiornare solo le proprie proposte/stati automatici.
    Conferme/rifiuti umani o legacy, ``legacy_unknown`` e ``product_id``
    preesistenti senza provenienza matcher restano intatti.
    """
    if match is None:
        return row.product_id is not None
    if match.algorithm_version == ALGORITHM_VERSION and match.method in {
        "deterministic_text", "supplier_code_confirmed",
        "supplier_alias_confirmed", "global_alias_confirmed", "ean_exact",
        "alias_suggested", "alias_not_active", "matcher_unmatched",
        "matcher_conflict", "matcher_variant",
    }:
        return False
    if match.status in {"confirmed", "rejected", "legacy_unknown"}:
        return True
    if match.status == "auto_high":
        return True
    if row.product_id is not None and match.status not in {"suggested", "unmatched"}:
        return True
    return False


def _load_clusters(
    db: Session,
    *,
    row_ids: Iterable[int] | None = None,
    invoice_ids: Iterable[int] | None = None,
) -> tuple[list[SourceCluster], dict[int, InvoiceRowMatch], int]:
    stmt = (
        select(InvoiceRow, Invoice, Supplier, InvoiceRowPolicy, InvoiceMeta)
        .join(Invoice, Invoice.id == InvoiceRow.invoice_id)
        .join(Supplier, Supplier.id == Invoice.supplier_id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(InvoiceMeta, InvoiceMeta.invoice_id == Invoice.id)
        .order_by(InvoiceRow.id)
    )
    if row_ids is not None:
        ids = list(dict.fromkeys(int(item) for item in row_ids))
        if not ids:
            return [], {}, 0
        stmt = stmt.where(InvoiceRow.id.in_(ids))
    if invoice_ids is not None:
        ids = list(dict.fromkeys(int(item) for item in invoice_ids))
        if not ids:
            return [], {}, 0
        stmt = stmt.where(Invoice.id.in_(ids))

    records = db.execute(stmt).all()
    matches = {
        match.invoice_row_id: match
        for match in db.scalars(
            select(InvoiceRowMatch).where(
                InvoiceRowMatch.invoice_row_id.in_(
                    [row.id for row, *_rest in records] or [0]
                )
            )
        ).all()
    }
    clusters: dict[str, SourceCluster] = {}
    protected_rows = 0
    for row, invoice, supplier, policy, meta in records:
        if policy is not None and policy.analysis_status != "product":
            continue
        if _protected_match(matches.get(row.id), row):
            protected_rows += 1
            continue
        normalized = row.descrizione_normalizzata or normalize_text(row.descrizione_originale)
        attributes = extract_attributes(
            row.descrizione_originale,
            sale_unit=row.unita_originale or row.unita_normalizzata,
            supplier_code=row.codice_articolo_fornitore,
        )
        # La descrizione normalizzata salvata è la chiave storica; gli
        # attributi restano calcolati dall'originale immutabile.
        if attributes.normalized != normalized:
            attributes = extract_attributes(
                normalized,
                sale_unit=row.unita_originale or row.unita_normalizzata,
                supplier_code=row.codice_articolo_fornitore,
            )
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
    return list(clusters.values()), matches, protected_rows


class _CandidateIndex:
    """Blocchi deterministici: niente confronti quadratici cluster×prodotti."""

    def __init__(
        self,
        products: list[Product],
        aliases_by_product: dict[int, list[ProductAlias]],
    ) -> None:
        self.products = {product.id: product for product in products}
        self.attributes = {product.id: _product_attributes(product) for product in products}
        self.aliases_by_product = aliases_by_product
        self.by_exact: dict[str, set[int]] = defaultdict(set)
        self.by_signature: dict[frozenset[str], set[int]] = defaultdict(set)
        self.by_token: dict[str, set[int]] = defaultdict(set)
        self.by_supplier_code: dict[tuple[int, str], set[int]] = defaultdict(set)
        self.by_ean: dict[str, set[int]] = defaultdict(set)
        self.by_brand_category: dict[tuple[str, str], set[int]] = defaultdict(set)
        self.by_content_token: dict[tuple[str, str, str], set[int]] = defaultdict(set)

        for product in products:
            attrs = self.attributes[product.id]
            names = {attrs.normalized}
            signatures = {attrs.signature}
            tokens = set(attrs.tokens)
            for alias in aliases_by_product.get(product.id, []):
                ensure_alias_identity_fields(alias)
                if alias.status == "superseded":
                    continue
                if alias.normalized:
                    names.add(alias.normalized)
                    alias_attrs = extract_attributes(alias.descrizione or alias.normalized)
                    signatures.add(alias_attrs.signature)
                    tokens.update(alias_attrs.tokens)
                if alias.scope == "supplier" and alias.supplier_id and alias.supplier_code_normalized:
                    self.by_supplier_code[(alias.supplier_id, alias.supplier_code_normalized)].add(product.id)
                alias_ean = _valid_gtin(alias.supplier_code)
                if alias_ean:
                    self.by_ean[alias_ean].add(product.id)
            for name in names:
                if name:
                    self.by_exact[name].add(product.id)
            for signature in signatures:
                if signature:
                    self.by_signature[signature].add(product.id)
            for token in tokens:
                if len(token) >= 3 and token not in _GENERIC_TOKENS:
                    self.by_token[token].add(product.id)
            if attrs.ean:
                self.by_ean[attrs.ean].add(product.id)
            if attrs.brand and attrs.category:
                self.by_brand_category[(attrs.brand, attrs.category)].add(product.id)
            if attrs.content_quantity is not None and attrs.content_unit:
                content_key = format(attrs.content_quantity.normalize(), "f")
                for token in tokens:
                    if len(token) >= 3:
                        self.by_content_token[(content_key, attrs.content_unit, token)].add(product.id)

        # Token troppo frequenti non sono blocchi utili; restano exact,
        # signature, codice, marca/categoria e contenuto+token.
        token_limit = max(50, int(len(products) * 0.05))
        self.rare_tokens = {
            token for token, ids in self.by_token.items() if len(ids) <= token_limit
        }

    def candidate_ids(self, cluster: SourceCluster) -> list[int]:
        source = cluster.attributes
        ranked: dict[int, int] = {}

        def add(ids: Iterable[int], priority: int) -> None:
            for product_id in ids:
                ranked[product_id] = min(ranked.get(product_id, priority), priority)

        if source.supplier_code:
            add(self.by_supplier_code.get((cluster.supplier_id, source.supplier_code), ()), 0)
        if source.ean:
            add(self.by_ean.get(source.ean, ()), 1)
        add(self.by_exact.get(source.normalized, ()), 2)
        add(self.by_signature.get(source.signature, ()), 3)
        if source.brand and source.category:
            add(self.by_brand_category.get((source.brand, source.category), ()), 4)
        if source.content_quantity is not None and source.content_unit:
            content_key = format(source.content_quantity.normalize(), "f")
            for token in source.tokens:
                add(
                    self.by_content_token.get((content_key, source.content_unit, token), ()),
                    5,
                )
        for token in source.tokens:
            if token in self.rare_tokens:
                add(self.by_token.get(token, ()), 6)
        return [
            product_id
            for product_id, _priority in sorted(
                ranked.items(), key=lambda item: (item[1], item[0])
            )[:MAX_CANDIDATES_PER_CLUSTER]
        ]


def _apply_margin(candidates: list[Candidate]) -> list[Candidate]:
    """Ordina, calcola margine e impedisce auto_high ambigui."""
    usable = [candidate for candidate in candidates if not candidate.blocked]
    usable.sort(key=lambda item: (-item.score, item.product.id))
    if not usable:
        return []
    top = usable[0]
    second = usable[1] if len(usable) > 1 else None
    top.second_product_id = second.product.id if second else None
    top.second_score = second.score if second else None
    top.margin = _score(top.score - second.score) if second else Decimal("1.0000")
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
    elif top.band == "auto_high":
        # Auto_high solo quasi certo: attributi discriminanti completi,
        # nessun conflitto e margine netto. Fuzzy da solo non basta.
        incomplete = bool(
            {"gusto", "contenuto", "marca", "confezione"} & set(top.missing_attributes)
        )
        if incomplete or top.conflicts or (top.margin is not None and top.margin < AUTO_HIGH_MARGIN):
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


def _upsert_review_item(
    db: Session,
    cluster: SourceCluster,
    candidate: Candidate,
    *,
    mode: str,
    existing_by_fingerprint: dict[str, ProductReviewItem],
) -> tuple[ProductReviewItem, bool]:
    case_type = _case_type(candidate)
    fingerprint_raw = "|".join(
        [
            ALGORITHM_VERSION,
            cluster.source_key,
            str(candidate.product.id),
            case_type,
        ]
    )
    fingerprint = hashlib.sha256(fingerprint_raw.encode("utf-8")).hexdigest()
    reasons = {
        **candidate.evidence(cluster, mode=mode, applied=False),
        "representative_description": cluster.representative_description,
        "supplier_name": cluster.supplier_name,
        "candidate_name": candidate.product.nome_canonico,
        "row_ids": cluster.row_ids[:20],
        "row_ids_total": cluster.impact_rows,
    }
    reasons_json = _canonical_json(reasons)
    item = existing_by_fingerprint.get(fingerprint)
    is_new = item is None
    if is_new:
        item = ProductReviewItem(
            fingerprint=fingerprint,
            case_type=case_type,
            source_key=cluster.source_key,
            supplier_id=cluster.supplier_id,
            candidate_product_id=candidate.product.id,
            related_product_id=candidate.second_product_id,
            status="open",
            algorithm_version=ALGORITHM_VERSION,
        )
        db.add(item)
        existing_by_fingerprint[fingerprint] = item
    elif item.status in {"resolved", "dismissed", "snoozed"}:
        # Una decisione/rimando umano sopravvive alla rigenerazione.
        return item, False

    values = {
        "case_type": case_type,
        "source_key": cluster.source_key,
        "supplier_id": cluster.supplier_id,
        "candidate_product_id": candidate.product.id,
        "related_product_id": candidate.second_product_id,
        "status": "open",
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
    if changed:
        for key, value in values.items():
            setattr(item, key, value)
        item.updated_at = datetime.now()
        if not is_new:
            item.version = int(item.version or 1) + 1
    return item, changed


def _upsert_suggested_alias(
    db: Session,
    cluster: SourceCluster,
    candidate: Candidate,
    aliases: list[ProductAlias],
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
    existing = [
        alias
        for alias in aliases
        if alias.product_id == candidate.product.id
        and alias.normalized == cluster.normalized
        and alias.scope == "supplier"
        and alias.supplier_id == cluster.supplier_id
        and (alias.supplier_code_normalized or None) == (cluster.supplier_code or None)
    ]
    if existing:
        alias = existing[0]
        if alias.method != "matcher" or alias.status != "suggested":
            return alias
    else:
        # Se esiste già un alias globale/umano per lo stesso nome, non
        # allargare né duplicare silenziosamente l'identità.
        if any(
            alias.product_id == candidate.product.id
            and alias.normalized == cluster.normalized
            and alias.status in {"confirmed", "rejected"}
            for alias in aliases
        ):
            return candidate.alias
        alias = ProductAlias(
            uuid=str(uuid.uuid4()),
            product_id=candidate.product.id,
            supplier_id=cluster.supplier_id,
            descrizione=cluster.representative_description[:300],
            normalized=cluster.normalized[:300],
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
        db.flush()
        aliases.append(alias)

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
    aliases: list[ProductAlias],
    cluster: SourceCluster,
    candidate: Candidate | None,
) -> int:
    changed = 0
    for alias in aliases:
        if (
            alias.method == "matcher"
            and alias.status == "suggested"
            and alias.scope == "supplier"
            and alias.supplier_id == cluster.supplier_id
            and alias.normalized == cluster.normalized
            and (candidate is None or alias.product_id != candidate.product.id)
        ):
            set_alias_status(alias, "superseded")
            changed += 1
    return changed


def _upsert_row_match(
    db: Session,
    row: InvoiceRow,
    cluster: SourceCluster,
    candidate: Candidate | None,
    *,
    mode: str,
    existing: InvoiceRowMatch | None,
    alias: ProductAlias | None,
) -> tuple[InvoiceRowMatch, bool, bool]:
    applied = bool(
        mode == "on"
        and candidate is not None
        and candidate.band in {"confirmed", "auto_high"}
        and not candidate.hard_conflicts
    )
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
            # In shadow anche confirmed/auto_high restano proposte.
            status = "suggested"
        method = candidate.method
        if candidate.band == "conflict":
            method = "matcher_conflict"
        elif candidate.band == "variant_candidate":
            method = "matcher_variant"
        product_id = candidate.product.id if candidate.band != "unmatched" else None
        score = candidate.score
        evidence = candidate.evidence(cluster, mode=mode, applied=applied)

    evidence_json = _canonical_json(evidence)
    match = existing
    is_new = match is None
    if is_new:
        match = InvoiceRowMatch(invoice_row_id=row.id)
        db.add(match)
    values = {
        "product_id": product_id,
        "alias_id": alias.id if alias else None,
        "status": status,
        "method": method,
        "score": score,
        "algorithm_version": ALGORITHM_VERSION,
        "evidence_json": evidence_json,
        "decided_by": "system",
    }
    changed = is_new or any(getattr(match, key) != value for key, value in values.items())
    filled = False
    if applied and row.product_id is None:
        row.product_id = product_id
        filled = True
        changed = True
    elif not applied and mode != "on":
        # Rollback è gestito dall'import legacy per i riempimenti tracciati;
        # qui non si azzera mai un product_id preesistente.
        pass
    if changed:
        for key, value in values.items():
            setattr(match, key, value)
        match.decided_at = datetime.now()
        match.updated_at = datetime.now()
        if not is_new:
            match.version = int(match.version or 1) + 1
    return match, changed, filled


def _input_signature(db: Session) -> str:
    parts: list[str] = [ALGORITHM_VERSION]
    for model in (InvoiceRow, Product, ProductAlias, InvoiceRowMatch):
        count, max_id, version_sum = db.execute(
            select(
                func.count(model.id),
                func.coalesce(func.max(model.id), 0),
                func.coalesce(func.sum(model.version), 0)
                if hasattr(model, "version")
                else func.coalesce(func.max(model.id), 0),
            ).select_from(model)
        ).one()
        parts.append(f"{model.__tablename__}:{count}:{max_id}:{version_sum}")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def rebuild_product_candidates(
    db: Session,
    *,
    row_ids: Iterable[int] | None = None,
    invoice_ids: Iterable[int] | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Genera candidati shadow/on in modo deterministico e idempotente.

    Con flag ``off`` non scrive nulla. Una rigenerazione completa marca
    ``stale`` i casi matcher aperti non più generati; una rigenerazione
    incrementale per righe/fatture non tocca gli altri casi.
    """
    mode = get_product_identity_mode(db)
    full = row_ids is None and invoice_ids is None
    report: dict[str, Any] = {
        "mode": mode,
        "algorithm_version": ALGORITHM_VERSION,
        "full": full,
        "skipped": mode == "off",
        "clusters": 0,
        "rows_evaluated": 0,
        "protected_rows": 0,
        "candidates": {},
        "review_items_created_or_updated": 0,
        "review_items_stale": 0,
        "row_matches_created_or_updated": 0,
        "product_ids_filled": 0,
        "aliases_superseded": 0,
    }
    if mode == "off":
        return report

    clusters, matches, protected_rows = _load_clusters(
        db, row_ids=row_ids, invoice_ids=invoice_ids
    )
    report["clusters"] = len(clusters)
    report["rows_evaluated"] = sum(cluster.impact_rows for cluster in clusters)
    report["protected_rows"] = protected_rows

    products = [
        product
        for product in db.scalars(select(Product).order_by(Product.id)).all()
        if (active := resolve_active_product(db, product)) is not None
        and active.id == product.id
        and product.status == "active"
    ]
    aliases = db.scalars(select(ProductAlias).order_by(ProductAlias.id)).all()
    aliases_by_product: dict[int, list[ProductAlias]] = defaultdict(list)
    for alias in aliases:
        ensure_alias_identity_fields(alias)
        aliases_by_product[alias.product_id].append(alias)
    relationships = db.scalars(select(ProductRelationship)).all()
    not_same_pairs = {
        frozenset((item.source_product_id, item.target_product_id))
        for item in relationships
        if item.relation_type == "not_same" and item.status == "confirmed"
    }
    index = _CandidateIndex(products, aliases_by_product)
    review_items = db.scalars(select(ProductReviewItem)).all()
    review_by_fingerprint = {item.fingerprint: item for item in review_items}
    seen_fingerprints: set[str] = set()
    band_counts: Counter[str] = Counter()

    for cluster in clusters:
        evaluated: list[Candidate] = []
        for product_id in index.candidate_ids(cluster):
            product = index.products[product_id]
            # Una relazione not_same riguarda due prodotti canonici; per un
            # cluster sorgente blocca solo se una riga protetta lo collegava
            # già a un prodotto, caso escluso a monte. Qui resta memoria
            # negativa tramite alias rejected.
            _ = not_same_pairs
            evaluated.append(
                evaluate_candidate(
                    cluster,
                    product,
                    index.attributes[product_id],
                    aliases_by_product.get(product_id, []),
                )
            )
        candidates = _apply_margin(evaluated)
        candidate = candidates[0] if candidates else None
        if candidate is not None and candidate.band == "unmatched" and not (
            candidate.conflicts or candidate.score >= Decimal("0.50")
        ):
            candidate = None
        band = candidate.band if candidate else "unmatched"
        band_counts[band] += 1

        alias = None
        if candidate is not None:
            alias = _upsert_suggested_alias(db, cluster, candidate, aliases, mode=mode)
            if alias is not None and alias not in aliases_by_product[candidate.product.id]:
                aliases_by_product[candidate.product.id].append(alias)
            if candidate.band in {
                "confirmed", "auto_high", "suggested_high", "suggested_medium",
                "suggested_low", "variant_candidate", "conflict",
            }:
                item, changed = _upsert_review_item(
                    db,
                    cluster,
                    candidate,
                    mode=mode,
                    existing_by_fingerprint=review_by_fingerprint,
                )
                seen_fingerprints.add(item.fingerprint)
                if changed:
                    report["review_items_created_or_updated"] += 1
        report["aliases_superseded"] += _supersede_stale_matcher_aliases(
            aliases,
            cluster,
            candidate if candidate and candidate.band != "unmatched" else None,
        )

        applied_cluster = bool(
            mode == "on" and candidate and candidate.band in {"confirmed", "auto_high"}
        )
        if applied_cluster and candidate.band == "auto_high":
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
            _match, changed, filled = _upsert_row_match(
                db,
                row,
                cluster,
                candidate,
                mode=mode,
                existing=matches.get(row.id),
                alias=alias,
            )
            if changed:
                report["row_matches_created_or_updated"] += 1
            if filled:
                report["product_ids_filled"] += 1

    if full:
        for item in review_items:
            if (
                item.algorithm_version == ALGORITHM_VERSION
                and item.status == "open"
                and item.fingerprint not in seen_fingerprints
            ):
                item.status = "stale"
                item.updated_at = datetime.now()
                item.version = int(item.version or 1) + 1
                report["review_items_stale"] += 1

    report["candidates"] = dict(sorted(band_counts.items()))
    report["generated_at"] = datetime.now().isoformat(timespec="seconds")
    report["input_signature"] = _input_signature(db)
    setting = db.get(AppSetting, MATCHER_REPORT_KEY)
    report_json = _canonical_json(report)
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
    """Rigenerazione completa all'avvio solo se input/versione sono cambiati."""
    mode = get_product_identity_mode(db)
    if mode == "off":
        return {"mode": mode, "skipped": True, "algorithm_version": ALGORITHM_VERSION}
    setting = db.get(AppSetting, MATCHER_REPORT_KEY)
    previous: dict[str, Any] = {}
    if setting and setting.value:
        try:
            parsed = json.loads(setting.value)
            if isinstance(parsed, dict):
                previous = parsed
        except (TypeError, ValueError):
            previous = {}
    if (
        previous.get("algorithm_version") == ALGORITHM_VERSION
        and previous.get("mode") == mode
        and previous.get("input_signature") == _input_signature(db)
    ):
        return {**previous, "skipped": True, "stale_check": "unchanged"}
    return rebuild_product_candidates(db)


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
