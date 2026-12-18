"""Persistenza e governo del tipo voce di un prodotto (slice 2 «Nomi e valori»).

Lo slice 1 ha introdotto il classificatore deterministico
(:mod:`app.product_entry_classifier`): dato un nome, dice se la voce è un
prodotto da catalogo o un valore da scheda fornitore (utenza, servizio,
fiscale, spesa accessoria, dubbio). Questo modulo rende quell'esito un dato
governato, senza collegarlo ancora a catalogo, ricerca, report o UI:

- la classe **automatica** è persistita per prodotto insieme a regola,
  pattern corrispondente, versione dei pattern e nome sorgente da cui è
  stata calcolata: è sempre riproducibile e i ricalcoli la aggiornano;
- la **decisione umana** (override) è un campo separato, attribuito
  (attore, data, motivo) e registrato in un log append-only; prevale
  sempre sulla classe automatica e nessun ricalcolo la tocca;
- rimuovere l'override ripristina la classe automatica corrente;
- la classe **effettiva** è l'override se presente, altrimenti l'automatica.

Slice 3 — superfici prodotto. Questo modulo espone anche il filtro con cui
le superfici *prodotto* locali (catalogo ``/products`` e conteggio prodotti
della dashboard) escludono le voci la cui classe effettiva non è
``prodotto``:

- il filtro è dietro il flag ``product_entry_surfaces_mode`` (AppSetting,
  default ``off`` = equivalenza legacy completa: nessuna superficie cambia);
  con ``on`` le superfici collegate escludono utenze, servizi, fiscali,
  spese accessorie e dubbi secondo la classe effettiva governata qui;
- i prodotti senza riga persistita vengono classificati **al volo** con lo
  stesso classificatore deterministico (esito identico alla classe
  automatica che verrebbe persistita, ma senza scrivere nulla): la lettura
  delle superfici non persiste classificazioni;
- le superfici fornitore/fattura (scheda fornitore, costi extra, righe
  fattura, ricerca righe) **non** sono filtrate: le voci non-prodotto
  restano lì visibili e distinte, come da piano. Il filtro cambia solo
  *dove* una voce compare, non cancella né nasconde dati.

Scelta di contenitore: tabella dedicata ``product_entry_classifications``
(non un'estensione di ``product_configs``), perché la configurazione
prodotto — nome mostrato, categoria merceologica, normalizzazione — è un
dato diverso, con un ciclo di vita diverso: qui il ricalcolo automatico
deve poter aggiornare il proprio esito senza mai rischiare di sovrascrivere
né la configurazione né le decisioni umane. Tipo voce, identità canonica e
categoria merceologica restano tre concetti separati.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    AppSetting,
    Product,
    ProductEntryClassification,
    ProductEntryClassificationDecision,
)
from .product_entry_classifier import (
    ENTRY_TYPE_PATTERN_VERSION,
    EntryClassification,
    EntryType,
    classify_entry_name,
)

__all__ = [
    "EffectiveEntryClassification",
    "SURFACES_MODE_KEY",
    "SURFACES_MODES",
    "classification_summary",
    "effective_entry_type",
    "effective_entry_types",
    "entry_type_surfaces_enabled",
    "entry_type_surfaces_meta",
    "get_entry_classification",
    "get_entry_type_surfaces_mode",
    "refresh_all_classifications",
    "refresh_classification",
    "remove_entry_type_override",
    "set_entry_type_override",
    "set_entry_type_surfaces_mode",
    "surface_excluded_product_ids",
]


@dataclass(frozen=True)
class EffectiveEntryClassification:
    """Classe effettiva di un prodotto, con la sua provenienza."""

    product_id: int
    entry_type: EntryType
    source: str  # "override" | "automatic"
    automatic: EntryClassification
    pattern_version: str
    override_entry_type: EntryType | None = None
    override_by: str | None = None
    override_reason: str | None = None
    override_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "product_id": self.product_id,
            "entry_type": self.entry_type.value,
            "source": self.source,
            "automatic": self.automatic.to_dict(),
            "pattern_version": self.pattern_version,
            "override": (
                {
                    "entry_type": self.override_entry_type.value,
                    "by": self.override_by,
                    "reason": self.override_reason,
                    "at": self.override_at.isoformat(timespec="seconds") if self.override_at else None,
                }
                if self.override_entry_type is not None
                else None
            ),
        }


def _parse_entry_type(value: str | None) -> EntryType | None:
    if value is None:
        return None
    try:
        return EntryType(str(value))
    except ValueError:
        return None


def _require_entry_type(value: EntryType | str) -> EntryType:
    if isinstance(value, EntryType):
        return value
    parsed = _parse_entry_type(str(value))
    if parsed is None:
        raise ValueError(f"Tipo voce non valido: {value!r}")
    return parsed


def _require_actor(actor: str | None) -> str:
    cleaned = " ".join(str(actor or "").split())
    if not cleaned:
        raise ValueError("L'override richiede un attore esplicito")
    return cleaned[:80]


def _stored_automatic(row: ProductEntryClassification) -> EntryClassification:
    return EntryClassification(
        original_name=row.source_name,
        normalized_name=row.source_name,
        entry_type=_parse_entry_type(row.auto_entry_type) or EntryType.UNCERTAIN,
        rule_id=row.auto_rule_id,
        matched_pattern=row.auto_matched_pattern,
        pattern_version=row.pattern_version,
    )


def refresh_classification(db: Session, product: Product) -> ProductEntryClassification:
    """Ricalcola e persiste la sola classe automatica di un prodotto.

    Aggiorna ``auto_*``, versione pattern, nome sorgente e data di calcolo.
    Non tocca mai i campi ``override_*``: una decisione umana esistente
    resta in vigore e continua a prevalere.
    """
    result = classify_entry_name(product.nome_canonico)
    row = db.get(ProductEntryClassification, product.id)
    now = datetime.now()
    if row is None:
        row = ProductEntryClassification(
            product_id=product.id,
            auto_entry_type=result.entry_type.value,
            auto_rule_id=result.rule_id,
            auto_matched_pattern=result.matched_pattern,
            pattern_version=result.pattern_version,
            source_name=product.nome_canonico,
            computed_at=now,
        )
        db.add(row)
    else:
        row.auto_entry_type = result.entry_type.value
        row.auto_rule_id = result.rule_id
        row.auto_matched_pattern = result.matched_pattern
        row.pattern_version = result.pattern_version
        row.source_name = product.nome_canonico
        row.computed_at = now
        row.version = int(row.version or 1) + 1
    db.flush()
    return row


def refresh_all_classifications(
    db: Session,
    *,
    stale_only: bool = True,
) -> dict[str, Any]:
    """Ricalcola in blocco le classi automatiche dei prodotti attivi.

    Con ``stale_only`` (default) ricalcola solo le righe mancanti o non più
    coerenti con nome canonico/versione pattern correnti. Gli override
    umani non vengono mai modificati. Restituisce i conteggi per classe
    automatica risultante e il numero di prodotti esaminati/ricalcolati.
    """
    products = db.scalars(
        select(Product).where(Product.status == "active").order_by(Product.id)
    ).all()
    existing = {
        row.product_id: row
        for row in db.scalars(select(ProductEntryClassification)).all()
    }
    counts: dict[str, int] = {entry_type.value: 0 for entry_type in EntryType}
    refreshed = 0
    for product in products:
        row = existing.get(product.id)
        stale = (
            row is None
            or row.pattern_version != ENTRY_TYPE_PATTERN_VERSION
            or row.source_name != product.nome_canonico
        )
        if stale_only and not stale and row is not None:
            counts[row.auto_entry_type] = counts.get(row.auto_entry_type, 0) + 1
            continue
        row = refresh_classification(db, product)
        existing[product.id] = row
        refreshed += 1
        counts[row.auto_entry_type] = counts.get(row.auto_entry_type, 0) + 1
    db.flush()
    return {"products": len(products), "refreshed": refreshed, "automatic_counts": counts}


def get_entry_classification(
    db: Session,
    product_id: int,
    *,
    create: bool = True,
) -> EffectiveEntryClassification | None:
    """Classe effettiva di un prodotto: override se presente, altrimenti automatica.

    Se la riga persistita manca e ``create`` è vero, la classe automatica
    viene calcolata e persistita al volo (solo la parte automatica).
    """
    product = db.get(Product, product_id)
    if product is None:
        return None
    row = db.get(ProductEntryClassification, product_id)
    if row is None:
        if not create:
            automatic = classify_entry_name(product.nome_canonico)
            return EffectiveEntryClassification(
                product_id=product.id,
                entry_type=automatic.entry_type,
                source="automatic",
                automatic=automatic,
                pattern_version=automatic.pattern_version,
            )
        row = refresh_classification(db, product)
    override = _parse_entry_type(row.override_entry_type)
    automatic = _stored_automatic(row)
    return EffectiveEntryClassification(
        product_id=product.id,
        entry_type=override if override is not None else automatic.entry_type,
        source="override" if override is not None else "automatic",
        automatic=automatic,
        pattern_version=row.pattern_version,
        override_entry_type=override,
        override_by=row.override_by if override is not None else None,
        override_reason=row.override_reason if override is not None else None,
        override_at=row.override_at if override is not None else None,
    )


def effective_entry_type(db: Session, product_id: int) -> EntryType | None:
    """Scorciatoia: solo la classe effettiva (``None`` se il prodotto non esiste)."""
    effective = get_entry_classification(db, product_id)
    return effective.entry_type if effective is not None else None


def set_entry_type_override(
    db: Session,
    product_id: int,
    entry_type: EntryType | str,
    *,
    actor: str,
    reason: str | None = None,
) -> EffectiveEntryClassification:
    """Imposta la decisione umana sul tipo voce di un prodotto.

    La decisione è attribuita (attore obbligatorio), motivata se richiesto e
    registrata nel log append-only. Da questo momento prevale su qualsiasi
    ricalcolo automatico, finché non viene rimossa.
    """
    product = db.get(Product, product_id)
    if product is None:
        raise ValueError(f"Prodotto inesistente: {product_id}")
    target = _require_entry_type(entry_type)
    decided_by = _require_actor(actor)
    row = db.get(ProductEntryClassification, product_id)
    if row is None:
        row = refresh_classification(db, product)
    before = row.override_entry_type
    now = datetime.now()
    row.override_entry_type = target.value
    row.override_by = decided_by
    row.override_reason = (reason or "").strip() or None
    row.override_at = now
    row.version = int(row.version or 1) + 1
    db.add(
        ProductEntryClassificationDecision(
            product_id=product.id,
            action="set_override",
            actor=decided_by,
            reason=row.override_reason,
            before_override=before,
            after_override=target.value,
        )
    )
    db.flush()
    effective = get_entry_classification(db, product_id)
    assert effective is not None  # il prodotto esiste: verificato sopra
    return effective


def remove_entry_type_override(
    db: Session,
    product_id: int,
    *,
    actor: str,
    reason: str | None = None,
) -> EffectiveEntryClassification:
    """Rimuove la decisione umana: torna in vigore la classe automatica corrente.

    La rimozione è a sua volta una decisione attribuita e registrata.
    Se non c'è nessun override, non cambia nulla e non scrive nel log.
    """
    product = db.get(Product, product_id)
    if product is None:
        raise ValueError(f"Prodotto inesistente: {product_id}")
    decided_by = _require_actor(actor)
    row = db.get(ProductEntryClassification, product_id)
    if row is None:
        row = refresh_classification(db, product)
    if row.override_entry_type is not None:
        before = row.override_entry_type
        row.override_entry_type = None
        row.override_by = None
        row.override_reason = None
        row.override_at = None
        row.version = int(row.version or 1) + 1
        db.add(
            ProductEntryClassificationDecision(
                product_id=product.id,
                action="remove_override",
                actor=decided_by,
                reason=(reason or "").strip() or None,
                before_override=before,
                after_override=None,
            )
        )
        db.flush()
    effective = get_entry_classification(db, product_id)
    assert effective is not None
    return effective


def classification_summary(db: Session) -> dict[str, Any]:
    """Conteggi aggregati per classe effettiva e automatica (sola lettura).

    Conta solo le classificazioni già persistite: nessun ricalcolo e
    nessuna scrittura. Utile per la diagnostica degli slice successivi.
    """
    rows = db.scalars(select(ProductEntryClassification)).all()
    automatic: dict[str, int] = {entry_type.value: 0 for entry_type in EntryType}
    effective: dict[str, int] = {entry_type.value: 0 for entry_type in EntryType}
    overrides = 0
    for row in rows:
        auto = _parse_entry_type(row.auto_entry_type)
        if auto is not None:
            automatic[auto.value] += 1
        override = _parse_entry_type(row.override_entry_type)
        if override is not None:
            overrides += 1
        current = override if override is not None else auto
        if current is not None:
            effective[current.value] += 1
    return {
        "classified_products": len(rows),
        "automatic_counts": automatic,
        "effective_counts": effective,
        "overrides": overrides,
        "pattern_version": ENTRY_TYPE_PATTERN_VERSION,
    }


# ---------------------------------------------------------------------------
# Slice 3: filtro delle superfici prodotto locali.
# ---------------------------------------------------------------------------

SURFACES_MODE_KEY = "product_entry_surfaces_mode"
SURFACES_MODES = ("off", "on")


def get_entry_type_surfaces_mode(db: Session) -> str:
    """Modalità del filtro superfici: ``off`` (default, legacy) oppure ``on``."""
    setting = db.get(AppSetting, SURFACES_MODE_KEY)
    mode = str(setting.value if setting else "off").strip().lower()
    return mode if mode in SURFACES_MODES else "off"


def set_entry_type_surfaces_mode(db: Session, mode: str) -> str:
    normalized = str(mode or "").strip().lower()
    if normalized not in SURFACES_MODES:
        raise ValueError(f"Modalità superfici tipo voce non valida: {mode!r}")
    setting = db.get(AppSetting, SURFACES_MODE_KEY)
    if setting is None:
        db.add(AppSetting(key=SURFACES_MODE_KEY, value=normalized))
    else:
        setting.value = normalized
    db.flush()
    return normalized


def entry_type_surfaces_enabled(db: Session) -> bool:
    return get_entry_type_surfaces_mode(db) == "on"


def effective_entry_types(db: Session) -> dict[int, EntryType]:
    """Classe effettiva di tutti i prodotti attivi, in blocco.

    Per ogni prodotto attivo: override persistito se presente, altrimenti
    classe automatica persistita, altrimenti classificatore deterministico
    applicato al volo sul nome canonico (**senza persistere nulla**).
    L'esito al volo coincide con la classe automatica che
    :func:`refresh_classification` persisterebbe per lo stesso nome.
    """
    products = db.execute(
        select(Product.id, Product.nome_canonico).where(Product.status == "active")
    ).all()
    rows = {
        row.product_id: row
        for row in db.scalars(select(ProductEntryClassification)).all()
    }
    result: dict[int, EntryType] = {}
    for product_id, name in products:
        row = rows.get(product_id)
        if row is not None:
            override = _parse_entry_type(row.override_entry_type)
            if override is not None:
                result[product_id] = override
                continue
            automatic = _parse_entry_type(row.auto_entry_type)
            if automatic is not None:
                result[product_id] = automatic
                continue
        result[product_id] = classify_entry_name(name or "").entry_type
    return result


def surface_excluded_product_ids(db: Session) -> dict[int, EntryType]:
    """Prodotti esclusi dalle superfici prodotto: ``{id: classe effettiva}``.

    Insieme vuoto quando il filtro è ``off`` (equivalenza legacy). Con il
    filtro ``on`` contiene ogni prodotto attivo la cui classe effettiva non
    è ``prodotto`` — incluse le voci ``dubbio``, che non sono classificate
    in modo affidabile come prodotti e quindi non entrano nelle superfici
    prodotto finché una decisione umana o un pattern migliore non le
    riclassifica.
    """
    if not entry_type_surfaces_enabled(db):
        return {}
    return {
        product_id: entry_type
        for product_id, entry_type in effective_entry_types(db).items()
        if entry_type is not EntryType.PRODUCT
    }


def entry_type_surfaces_meta(db: Session) -> dict[str, Any]:
    """Metadati dichiarati del filtro per le risposte delle superfici.

    Dice se il filtro è attivo, quanti prodotti esclude e per classe, così
    un conteggio o un elenco ridotto non sembra mai un dato perso.
    """
    enabled = entry_type_surfaces_enabled(db)
    excluded = surface_excluded_product_ids(db) if enabled else {}
    by_type: dict[str, int] = {entry_type.value: 0 for entry_type in EntryType}
    for entry_type in excluded.values():
        by_type[entry_type.value] += 1
    return {
        "enabled": enabled,
        "mode": get_entry_type_surfaces_mode(db),
        "excluded_total": len(excluded),
        "excluded_by_type": by_type,
        "pattern_version": ENTRY_TYPE_PATTERN_VERSION,
        "basis": (
            "effective_entry_type_not_product"
            if enabled
            else "filter_off_legacy_equivalence"
        ),
    }
