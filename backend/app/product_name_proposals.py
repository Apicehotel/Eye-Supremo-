"""Slice «Nomi e valori» — formato/confezione, nome canonico proposto, EAN.

Tre strumenti deterministici e spiegabili, costruiti sopra la normalizzazione
e il matcher di Fase 1 (``product_matching``), senza nessun nuovo sistema di
identità:

1. ``extract_pack_format``: legge formato/confezione dal nome con le stesse
   regole di ``normalization.parse_pack`` e aggiunge l'**evidenza testuale**
   (la porzione esatta di descrizione da cui il valore viene). Se il nome non
   contiene un dato, il dato resta **mancante**: non viene mai inventato (il
   completamento manuale dei soli valori mancanti è la regola approvata).
2. ``build_canonical_name_proposal``: costruisce un **nome canonico proposto**
   con una regola dichiarata e versionata. È solo una proposta: vive nelle
   evidenze del matcher (alias suggeriti e casi «Da verificare») e non viene
   **mai applicata in automatico** a un'identità confermata, né fonde prodotti.
   Gusto, formato, confezione, provenienza e codici tariffa (UI1/UI2/UI3,
   fasce F1/F2/F3, calibri/modelli) restano tratti distintivi.
3. ``gtin_evidence``: un GTIN con checksum valido è **evidenza forte**
   sull'identità/alias (fonte dichiarata: descrizione, codice prodotto o
   codice fornitore). Un codice che sembra un EAN ma ha checksum errato non è
   evidenza: resta un codice fornitore ordinario. Anche con GTIN valido,
   questo slice non fonde nulla da solo.

Le descrizioni originali delle fatture non vengono mai modificate.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal

from .normalization import (
    _COUNT_PZ_AFTER,
    _COUNT_PZ_BEFORE,
    _NUM_THEN_UNIT,
    _UNIT_THEN_NUM,
    _to_decimal,
    normalize_text,
    normalize_unit,
    parse_pack,
)
from .product_recognition import ABBREVIATIONS, STOPWORDS

PACK_FORMAT_RULE_VERSION = "pack-format-v1"
CANONICAL_NAME_RULE_VERSION = "canonical-name-v1"

# Abbreviazioni da listino che non aggiungono identità al nome (analisi nomi
# 2026-12-18): provenienza generica, materiali/imballi e forme corte. Sono
# rimosse solo dalla PROPOSTA; la scrittura sorgente resta alias ricercabile.
_LISTINO_TOKENS = {
    "prov", "buc", "pla", "scc", "prt", "ser", "ls", "vr", "nat", "pet",
    "edge",
}

# Parole-unità e marcatori di formato: non fanno parte del nucleo del nome.
_FORMAT_WORDS = {
    "kg", "g", "gr", "hg", "l", "lt", "ml", "cl", "dl",
    "pz", "pezzi", "pcs", "p", "conf", "confezione", "x", "cm", "mm",
}

# Numero+unità («33cl», «1kg», «320pz»): è formato, non nome.
_FORMAT_TOKEN_RE = re.compile(r"^\d+(?:kg|g|gr|hg|l|lt|ml|cl|dl|pz|pcs)$")
# Costruzioni «24x33» / «x24» / «24x»: pezzi×formato o solo confezione.
_X_TOKEN_RE = re.compile(r"^(?:\d+x\d+|x\d+|\d+x)$")
# Formato incollato in un solo token: «g3000», «g3000x2», «x320p», «lt1».
_GLUED_FORMAT_TOKEN_RE = re.compile(
    r"^(?:(?:kg|gr|g|hg|lt|l|ml|cl|dl)\d+(?:x\d+)?|x\d+(?:pz|p)?)$"
)
# Codici da listino senza significato nel nome: numerici lunghi (≥5 cifre),
# lettera + ≥3 cifre («a513»), ≥3 cifre + lettera. NON sono codici i token
# misti corti («3chic», «2v», «a4», «ui1», «f1»): restano distintivi.
_CODE_TOKEN_RE = re.compile(r"^(?:\d{5,}|[a-z]\d{3,}|\d{3,}[a-z])$")

# Confezione dichiarata a parole senza «pz»/«x»: «confezione da 12»,
# «cartone 24 bottiglie». Il numero NON deve essere seguito da un'unità di
# peso/volume («scatola 500 g» è un contenuto, non un conteggio).
_PACK_WORD_RE = re.compile(
    r"\b(?:confezione|conf|cartone|cartoni|cassa|scatola|pacco|fardello)\b"
    r"\.?\s*(?:da\s+)?(?P<n>\d{1,5})(?![0-9])"
    r"(?!\s*(?:kg|gr|g|hg|ml|cl|dl|lt|l)\b)",
    re.IGNORECASE,
)
# «X24» isolato senza contenuto vicino: conta solo se la «x» non è preceduta
# da una cifra (dimensioni «10x20» non sono una confezione) e non è una
# misura in cm/mm.
_PACK_X_STANDALONE_RE = re.compile(
    r"(?<![0-9A-Za-z])[x×]\s*(?P<n>\d{1,5})(?![0-9])(?!\s*(?:cm|mm)\b)",
    re.IGNORECASE,
)
_X_LEFT_RE = re.compile(r"(?P<n>\d{1,6})\s*[x×]", re.IGNORECASE)
_X_RIGHT_RE = re.compile(r"[x×]\s*(?P<n>\d{1,6})(?![0-9])", re.IGNORECASE)


def valid_gtin(value: object) -> str | None:
    """GTIN-8/12/13/14 con checksum valido; altri codici non sono EAN.

    Stessa regola del matcher di Fase 1 (``product_matching._valid_gtin``).
    """
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) not in {8, 12, 13, 14} or len(set(digits)) == 1:
        return None
    total = 0
    for index, char in enumerate(reversed(digits[:-1])):
        total += int(char) * (3 if index % 2 == 0 else 1)
    check = (10 - total % 10) % 10
    return digits if check == int(digits[-1]) else None


def gtin_evidence(
    description: str | None,
    *,
    product_code: str | None = None,
    supplier_code: str | None = None,
) -> tuple[dict, ...]:
    """Evidenze GTIN forti: solo checksum valido, con fonte dichiarata."""
    found: list[dict] = []
    seen: set[str] = set()
    for source, raw in (
        ("codice_prodotto", product_code),
        ("codice_fornitore", supplier_code),
    ):
        value = valid_gtin(raw)
        if value and value not in seen:
            seen.add(value)
            found.append(
                {
                    "value": value,
                    "source": source,
                    "text": str(raw),
                    "checksum_valid": True,
                    "strength": "forte",
                }
            )
    for token in re.findall(r"(?<!\d)\d{8,14}(?!\d)", str(description or "")):
        value = valid_gtin(token)
        if value and value not in seen:
            seen.add(value)
            found.append(
                {
                    "value": value,
                    "source": "descrizione",
                    "text": token,
                    "checksum_valid": True,
                    "strength": "forte",
                }
            )
    return tuple(found)


def _decimal_text(value: Decimal | None) -> str | None:
    if value is None:
        return None
    return format(value.normalize(), "f") if value else "0"


@dataclass(frozen=True)
class PackFormat:
    """Formato/confezione letto dal nome, con evidenza testuale.

    ``content_*`` è il contenuto di una singola unità (g/ml canonici);
    ``pack_count`` è il numero di pezzi della confezione. Sono due dati
    distinti: «24x33 cl» è 24 pezzi da 330 ml, non un contenuto da 24.
    Stato per campo: ``estratto`` (con evidenza) o ``mancante`` (mai
    inventato).
    """

    content_quantity: Decimal | None = None  # g oppure ml
    content_unit: str | None = None  # «g» oppure «ml»
    content_evidence: str | None = None
    pack_count: int | None = None
    pack_evidence: str | None = None
    rule_version: str = PACK_FORMAT_RULE_VERSION

    @property
    def content_status(self) -> str:
        return "estratto" if self.content_quantity is not None else "mancante"

    @property
    def pack_status(self) -> str:
        return "estratto" if self.pack_count is not None else "mancante"

    @property
    def status(self) -> str:
        if self.content_quantity is not None and self.pack_count is not None:
            return "estratto"
        if self.content_quantity is not None or self.pack_count is not None:
            return "parziale"
        return "mancante"

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "content_quantity": _decimal_text(self.content_quantity),
            "content_unit": self.content_unit,
            "content_status": self.content_status,
            "content_evidence": self.content_evidence,
            "pack_count": self.pack_count,
            "pack_status": self.pack_status,
            "pack_evidence": self.pack_evidence,
            "rule_version": self.rule_version,
            "source": "descrizione",
        }


def _content_evidence(text: str, pack) -> str | None:
    """Porzione esatta di testo da cui ``parse_pack`` ha letto il contenuto."""
    if pack.content_qty is None or pack.content_base is None:
        return None
    for pattern in (_NUM_THEN_UNIT, _UNIT_THEN_NUM):
        for match in pattern.finditer(text):
            quantity = _to_decimal(match.group("qty"))
            base, _factor = normalize_unit(match.group("unit"))
            if quantity == pack.content_qty and base == pack.content_base:
                return match.group(0).strip()
    return None


def _count_evidence(text: str, count: int) -> str | None:
    """Porzione esatta di testo da cui ``parse_pack`` ha letto i pezzi."""
    candidates: list[tuple[int, str]] = []
    for pattern in (_COUNT_PZ_BEFORE, _COUNT_PZ_AFTER):
        for match in pattern.finditer(text):
            if int(match.group("n")) == count:
                candidates.append((match.start(), match.group(0).strip()))
    for pattern in (_X_LEFT_RE, _X_RIGHT_RE):
        for match in pattern.finditer(text):
            if int(match.group("n")) == count:
                candidates.append((match.start(), match.group(0).strip()))
    if not candidates:
        return None
    return min(candidates)[1]


def _supplemental_pack(text: str) -> tuple[int | None, str | None]:
    """Confezione dichiarata che ``parse_pack`` non copre (parole/«x» sola)."""
    match = _PACK_WORD_RE.search(text)
    if match:
        return int(match.group("n")), match.group(0).strip()
    match = _PACK_X_STANDALONE_RE.search(text)
    if match:
        return int(match.group("n")), match.group(0).strip()
    return None, None


def extract_pack_format(description: str | None, *, pack=None) -> PackFormat:
    """Estrazione deterministica del formato dal nome, con evidenze.

    I valori vengono da ``normalization.parse_pack`` (stessa semantica del
    prezzo normalizzato); qui si aggiungono solo evidenza testuale e i due
    casi dichiarati di confezione a parole/isolata. Nessun valore inventato:
    ciò che non è nel nome resta ``mancante``.
    """
    text = str(description or "")
    info = pack if pack is not None else parse_pack(text)
    content_quantity: Decimal | None = None
    content_unit: str | None = None
    content_evidence: str | None = None
    if info.content_in_base is not None and info.content_base in {"kg", "l"}:
        content_quantity = info.content_in_base * Decimal("1000")
        content_unit = "g" if info.content_base == "kg" else "ml"
        content_evidence = _content_evidence(text, info)
    pack_count = info.count
    pack_evidence = _count_evidence(text, pack_count) if pack_count else None
    if pack_count is None:
        pack_count, pack_evidence = _supplemental_pack(text)
    return PackFormat(
        content_quantity=content_quantity,
        content_unit=content_unit,
        content_evidence=content_evidence,
        pack_count=pack_count,
        pack_evidence=pack_evidence,
    )


def _format_quantity(quantity: Decimal, unit: str) -> str:
    """Resa dichiarata del contenuto: kg/l da 1000 in su, altrimenti g/ml."""
    if quantity >= 1000:
        scaled = quantity / Decimal("1000")
        rendered = format(scaled.normalize(), "f").replace(".", ",")
        return f"{rendered} {'kg' if unit == 'g' else 'l'}"
    return f"{format(quantity.normalize(), 'f')} {unit}"


def format_suffix(pack_format: PackFormat) -> str:
    """Suffisso formato della proposta: contenuto, poi «×N» se confezione."""
    parts: list[str] = []
    if pack_format.content_quantity is not None and pack_format.content_unit:
        parts.append(
            _format_quantity(pack_format.content_quantity, pack_format.content_unit)
        )
    if pack_format.pack_count is not None:
        if pack_format.content_quantity is not None:
            parts.append(f"×{pack_format.pack_count}")
        else:
            parts.append(f"{pack_format.pack_count} pz")
    return " ".join(parts)


@dataclass(frozen=True)
class CanonicalNameProposal:
    """Nome canonico PROPOSTO: mai applicato in automatico, mai una fusione."""

    name: str | None
    status: str  # «proposta» oppure «non_proponibile»
    rule_version: str = CANONICAL_NAME_RULE_VERSION
    automatic_application: bool = False
    pack_format: PackFormat = field(default_factory=PackFormat)
    gtin: tuple[dict, ...] = ()
    removed_codes: tuple[str, ...] = ()
    removed_listino: tuple[str, ...] = ()
    removed_format_tokens: tuple[str, ...] = ()
    removed_stopwords: tuple[str, ...] = ()

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status,
            "rule_version": self.rule_version,
            "automatic_application": self.automatic_application,
            "pack_format": self.pack_format.as_dict(),
            "gtin_evidence": list(self.gtin),
            "removed": {
                "codes": list(self.removed_codes),
                "listino_abbreviations": list(self.removed_listino),
                "format_tokens": list(self.removed_format_tokens),
                "stopwords": list(self.removed_stopwords),
            },
        }


def build_canonical_name_proposal(
    description: str | None,
    *,
    brand: str | None = None,
    pack_format: PackFormat | None = None,
    gtin: tuple[dict, ...] | None = None,
) -> CanonicalNameProposal:
    """Proposta di nome canonico con regola dichiarata ``canonical-name-v1``.

    Regola: dal nome normalizzato si tolgono codici (GTIN validi, codici
    numerici ≥5 cifre, codici lettera+cifre), abbreviazioni da listino e
    token di formato; le abbreviazioni note vengono espanse; la marca nota
    va in testa e i suoi token non si ripetono nel nucleo; in coda va il
    formato estratto (contenuto e
    confezione). L'ordine delle parole residue è quello sorgente, senza
    duplicati. La proposta è stabile e idempotente: applicarla al suo
    stesso esito restituisce lo stesso nome.
    """
    text = str(description or "")
    fmt = pack_format if pack_format is not None else extract_pack_format(text)
    ean_values = {item["value"] for item in (gtin or ())}
    core: list[str] = []
    codes: list[str] = []
    listino: list[str] = []
    format_tokens: list[str] = []
    stopwords: list[str] = []
    for token in normalize_text(text).split():
        if token in ean_values:
            codes.append(token)
        elif token in STOPWORDS:
            stopwords.append(token)
        elif (
            token in _FORMAT_WORDS
            or _FORMAT_TOKEN_RE.match(token)
            or _X_TOKEN_RE.match(token)
            or _GLUED_FORMAT_TOKEN_RE.match(token)
        ):
            format_tokens.append(token)
        elif _CODE_TOKEN_RE.match(token):
            codes.append(token)
        elif token.isdigit():
            # Numeri puri residui: conteggi o calibri già estratti come
            # attributi; nel nucleo del nome proposto non restano.
            format_tokens.append(token)
        elif token in _LISTINO_TOKENS:
            listino.append(token)
        else:
            expanded = ABBREVIATIONS.get(token, token)
            if expanded not in core:
                core.append(expanded)
    if brand:
        brand_tokens = [
            ABBREVIATIONS.get(token, token)
            for token in normalize_text(brand).split()
        ]
        if brand_tokens:
            # Marca in testa alla proposta; i suoi token non si ripetono
            # nel nucleo (che li contenga già o no, l'esito è lo stesso).
            core = brand_tokens + [
                token for token in core if token not in brand_tokens
            ]
    suffix = format_suffix(fmt)
    if not core:
        return CanonicalNameProposal(
            name=None,
            status="non_proponibile",
            pack_format=fmt,
            gtin=tuple(gtin or ()),
            removed_codes=tuple(codes),
            removed_listino=tuple(listino),
            removed_format_tokens=tuple(format_tokens),
            removed_stopwords=tuple(stopwords),
        )
    name = " ".join(core + ([suffix] if suffix else []))
    return CanonicalNameProposal(
        name=name,
        status="proposta",
        pack_format=fmt,
        gtin=tuple(gtin or ()),
        removed_codes=tuple(codes),
        removed_listino=tuple(listino),
        removed_format_tokens=tuple(format_tokens),
        removed_stopwords=tuple(stopwords),
    )
