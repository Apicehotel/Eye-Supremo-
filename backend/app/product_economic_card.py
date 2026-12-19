"""Scheda prodotto economica locale (slice 5 «Nomi e valori»).

Risponde, per un singolo prodotto locale, a tre domande: chi lo vende,
a quanto lo vende adesso e come è cambiato il prezzo nel tempo. È un
servizio di sola lettura costruito sulle righe fattura già collegate al
prodotto (``InvoiceRow.product_id`` oppure match identità affidabile):
non importa dati, non ricalcola identità e non scrive classificazioni.

Onestà dei confronti, in codice e non solo a parole:

- il prezzo normalizzato è quello **già salvato** sulla riga
  (``prezzo_normalizzato``/``unita_normalizzata``); se manca, la scheda
  lo dichiara nella copertura e non inventa nessun contenuto confezione;
- le serie dei cambi prezzo sono costruite solo dentro gruppi
  confrontabili: stessa valuta e stessa unità normalizzata, oppure —
  per le righe senza normalizzato — stessa unità grezza e, quando
  l'unità è una confezione, stessa confezione **nota** (contenuto e/o
  pezzi letti dalla descrizione della riga o dai dati strutturati del
  prodotto). Unità diverse (lattina contro cartone) non vengono mai
  mescolate in un confronto: finiscono tra i gruppi non confrontabili,
  con il motivo dichiarato;
- dentro una serie entrano solo i **cambi effettivi**: osservazioni
  consecutive allo stesso prezzo non sono un cambio; ogni cambio porta
  variazione assoluta e percentuale rispetto al prezzo distinto
  precedente della stessa serie;
- la scheda esiste solo per i prodotti la cui classe **effettiva**
  (slice 2: decisione umana, altrimenti automatica) è ``prodotto``.
  Le voci valore (utenze, servizi, fiscali, spese accessorie, dubbi)
  restano nella scheda fornitore: qui la scheda risponde «non
  disponibile» con la classe e il motivo, senza numeri economici.

La destinazione hotel non entra in questa scheda: il perimetro è il
prodotto locale e le sue righe; le superfici centrali/online restano
fuori (contratto centrale separato).
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .models import (
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductConfig,
    Supplier,
)
from .normalization import normalize_unit
from .product_entry_classification import get_entry_classification
from .product_entry_classifier import EntryType
from .product_identity import resolve_active_product
from .product_name_proposals import extract_pack_format

__all__ = ["build_product_economic_card"]

_RELIABLE_MATCH_STATUSES = ("confirmed", "auto_high")
# Unità il cui prezzo grezzo è già «per unità di misura»: la confezione
# non cambia il significato del prezzo e non serve a confrontarlo.
_BASE_RAW_UNITS = {"kg", "l", "pz", "m", "m²", "m³", "paio"}
_PRICE_QUANTUM = Decimal("0.0001")
_PCT_QUANTUM = Decimal("0.01")


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - dato sporco = assente, mai un crash
        return None


def _money(value: Decimal | None) -> float | None:
    if value is None:
        return None
    return float(value.quantize(_PRICE_QUANTUM, rounding=ROUND_HALF_UP))


def _pct(delta: Decimal, previous: Decimal) -> float | None:
    if previous == 0:
        return None
    return float((delta / previous * 100).quantize(_PCT_QUANTUM, rounding=ROUND_HALF_UP))


def _price_key(value: Decimal) -> Decimal:
    return value.quantize(_PRICE_QUANTUM, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class _PackSignature:
    """Confezione nota di una riga: contenuto (kg/l) e/o pezzi per confezione."""

    content_quantity: Decimal | None = None  # in kg oppure l
    content_unit: str | None = None  # «kg» oppure «l»
    pack_count: int | None = None
    source: str | None = None

    @property
    def known(self) -> bool:
        return self.content_quantity is not None or self.pack_count is not None

    @property
    def status(self) -> str:
        if self.content_quantity is not None and self.pack_count is not None:
            return "estratto"
        if self.known:
            return "parziale"
        return "mancante"

    def key(self) -> tuple:
        return (
            str(self.content_quantity) if self.content_quantity is not None else None,
            self.content_unit,
            self.pack_count,
        )

    def label(self) -> str | None:
        parts: list[str] = []
        if self.content_quantity is not None and self.content_unit:
            quantity = self.content_quantity
            if quantity < 1:
                scaled = quantity * 1000
                unit = "g" if self.content_unit == "kg" else "ml"
                parts.append(f"{format(scaled.normalize(), 'f')} {unit}")
            else:
                parts.append(f"{format(quantity.normalize(), 'f')} {self.content_unit}")
        if self.pack_count is not None:
            parts.append(f"×{self.pack_count}" if parts else f"{self.pack_count} pz")
        return " ".join(parts) or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "content_quantity": _money(self.content_quantity),
            "content_unit": self.content_unit,
            "pack_count": self.pack_count,
            "label": self.label(),
            "source": self.source,
        }


def _product_pack_parts(db: Session, product: Product) -> tuple[Decimal | None, str | None, int | None]:
    """Contenuto/pezzi noti dai dati strutturati del prodotto (mai inventati)."""
    content_quantity: Decimal | None = None
    content_unit: str | None = None
    if product.contenuto_quantita is not None and product.contenuto_unita:
        base, factor = normalize_unit(product.contenuto_unita)
        quantity = _decimal(product.contenuto_quantita)
        if quantity is not None and base in {"kg", "l"} and factor:
            content_quantity = quantity * factor
            content_unit = base
    pack_count: int | None = None
    if product.pezzi_confezione:
        pack_count = int(product.pezzi_confezione)
    if pack_count is None and content_quantity is None and product.contenuto_quantita is not None:
        base, _factor = normalize_unit(product.contenuto_unita)
        quantity = _decimal(product.contenuto_quantita)
        if base == "pz" and quantity is not None and quantity == quantity.to_integral_value():
            pack_count = int(quantity)
    if pack_count is None:
        config = db.get(ProductConfig, product.id)
        if config is not None and config.pieces_per_pack is not None:
            pieces = _decimal(config.pieces_per_pack)
            if pieces is not None and pieces == pieces.to_integral_value() and pieces > 0:
                pack_count = int(pieces)
    return content_quantity, content_unit, pack_count


def _row_pack_signature(
    row: InvoiceRow,
    product_parts: tuple[Decimal | None, str | None, int | None],
) -> _PackSignature:
    """Firma confezione della riga: descrizione prima, prodotto come riserva.

    La descrizione della singola riga vince perché è l'evidenza della
    vendita concreta; i dati strutturati del prodotto completano solo
    ciò che la riga non dichiara.
    """
    pack_format = extract_pack_format(row.descrizione_originale)
    content_quantity: Decimal | None = None
    content_unit: str | None = None
    if pack_format.content_quantity is not None and pack_format.content_unit:
        # extract_pack_format rende g/ml: si torna alla base kg/l.
        content_quantity = pack_format.content_quantity / Decimal("1000")
        content_unit = "kg" if pack_format.content_unit == "g" else "l"
    pack_count = pack_format.pack_count
    sources: list[str] = []
    if content_quantity is not None or pack_count is not None:
        sources.append("descrizione")
    product_quantity, product_unit, product_count = product_parts
    if content_quantity is None and product_quantity is not None:
        content_quantity, content_unit = product_quantity, product_unit
        sources.append("prodotto")
    if pack_count is None and product_count is not None:
        pack_count = product_count
        sources.append("prodotto")
    return _PackSignature(
        content_quantity=content_quantity,
        content_unit=content_unit,
        pack_count=pack_count,
        source="+".join(sources) or None,
    )


def _raw_unit_key(row: InvoiceRow) -> tuple[str | None, str | None]:
    """Unità grezza della riga: (chiave di gruppo, etichetta mostrata).

    Le sinonime di «pezzo» sono unificate (``pz``); peso/volume restano
    letterali (``g`` ≠ ``kg``): convertire un prezzo grezzo senza una
    normalizzazione salvata mescolerebbe basi diverse.
    """
    raw = row.unita_originale or row.unita_normalizzata
    if raw is None or not str(raw).strip():
        return None, None
    label = str(raw).strip()
    literal = label.lower().rstrip(".")
    base, _factor = normalize_unit(label)
    if base == "pz":
        return "pz", label
    return literal, label


def _related_product_ids(db: Session, active_id: int) -> set[int]:
    """Prodotto attivo + predecessori merged (stessa chiusura del dettaglio)."""
    edges = db.execute(
        select(Product.id, Product.merged_into_id).where(
            Product.status == "merged", Product.merged_into_id.is_not(None)
        )
    ).all()
    reverse: dict[int, list[int]] = {}
    for pid, target in edges:
        if target:
            reverse.setdefault(int(target), []).append(int(pid))
    result = {int(active_id)}
    stack = [int(active_id)]
    while stack:
        current = stack.pop()
        for predecessor in reverse.get(current, []):
            if predecessor not in result:
                result.add(predecessor)
                stack.append(predecessor)
    return result


@dataclass
class _Observation:
    row: InvoiceRow
    invoice: Invoice
    supplier: Supplier
    currency: str
    raw_price: Decimal
    raw_unit_key: str | None
    raw_unit_label: str | None
    normalized_price: Decimal | None
    normalized_unit: str | None
    pack: _PackSignature

    @property
    def has_usable_normalized(self) -> bool:
        return (
            self.normalized_price is not None
            and self.normalized_price > 0
            and bool(self.normalized_unit)
        )

    def sort_key(self) -> tuple:
        return (self.invoice.data, self.invoice.id, self.row.id)


def _group_key(observation: _Observation, *, basis: str) -> tuple:
    if basis == "normalized":
        return ("normalized", observation.currency, str(observation.normalized_unit).lower())
    base, _factor = normalize_unit(observation.raw_unit_label)
    signature_relevant = base not in _BASE_RAW_UNITS
    pack_key = observation.pack.key() if signature_relevant else (None, None, None)
    return ("raw", observation.currency, observation.raw_unit_key, pack_key)


def _group_comparable(observation: _Observation, *, basis: str) -> tuple[bool, str | None]:
    """Il gruppo di questa osservazione può confrontare fornitori diversi?"""
    if basis == "normalized":
        return True, None
    if observation.raw_unit_key is None:
        return False, "raw_unit_missing"
    base, _factor = normalize_unit(observation.raw_unit_label)
    if base in _BASE_RAW_UNITS:
        return True, None
    if observation.pack.known:
        return True, None
    return False, "normalized_price_missing_pack_unknown"


def _series_for_group(
    observations: list[_Observation],
    *,
    basis: str,
) -> dict[str, Any]:
    """Serie dei soli cambi effettivi dentro un gruppo confrontabile."""
    ordered = sorted(observations, key=lambda item: item.sort_key())
    comparable, reason = _group_comparable(ordered[0], basis=basis)
    changes: list[dict[str, Any]] = []
    previous_price: Decimal | None = None
    for observation in ordered:
        price = observation.normalized_price if basis == "normalized" else observation.raw_price
        assert price is not None  # i gruppi normalizzati contengono solo righe utilizzabili
        if previous_price is not None and _price_key(price) == _price_key(previous_price):
            continue
        delta = None if previous_price is None else price - previous_price
        changes.append(
            {
                "date": observation.invoice.data.isoformat(),
                "price": _money(price),
                "previous_price": _money(previous_price),
                "change_eur": _money(delta) if delta is not None else None,
                "change_pct": _pct(delta, previous_price) if delta is not None and previous_price is not None else None,
                "trend": (
                    "initial" if delta is None
                    else "up" if delta > 0
                    else "down" if delta < 0
                    else "same"
                ),
                "invoice_number": observation.invoice.numero,
                "invoice_id": observation.invoice.id,
                "row_id": observation.row.id,
                "description": observation.row.descrizione_originale,
            }
        )
        previous_price = price
    prices = [
        observation.normalized_price if basis == "normalized" else observation.raw_price
        for observation in ordered
    ]
    unit = (
        str(ordered[0].normalized_unit).lower()
        if basis == "normalized"
        else ordered[0].raw_unit_label
    )
    return {
        "basis": basis,
        "currency": ordered[0].currency,
        "unit": unit,
        "pack": ordered[0].pack.to_dict() if basis == "raw" else None,
        "comparable_across_suppliers": comparable,
        "comparability_reason": reason,
        "observations": len(ordered),
        "price_changes": changes,
        "changes_count": max(0, len(changes) - 1),
        "min_price": _money(min(prices)) if prices else None,
        "max_price": _money(max(prices)) if prices else None,
        "latest_price": changes[-1]["price"] if changes else None,
    }


def _coverage(observations: list[_Observation], rows_total: int, unpriced: int) -> dict[str, Any]:
    priced = len(observations)
    with_normalized = sum(1 for item in observations if item.has_usable_normalized)
    return {
        "rows_total": rows_total,
        "priced_rows": priced,
        "rows_without_valid_price": unpriced,
        "rows_with_normalized_price": with_normalized,
        "rows_without_normalized_price": priced - with_normalized,
        "normalized_coverage_pct": (
            float((Decimal(with_normalized) / Decimal(priced) * 100).quantize(_PCT_QUANTUM, rounding=ROUND_HALF_UP))
            if priced
            else None
        ),
        "basis": "righe con prezzo unitario grezzo > 0; normalizzato utilizzabile = prezzo normalizzato salvato > 0 con unità",
    }


def _price_payload(observation: _Observation) -> dict[str, Any]:
    return {
        "date": observation.invoice.data.isoformat(),
        "raw_price": _money(observation.raw_price),
        "raw_unit": observation.raw_unit_label,
        "currency": observation.currency,
        "normalized_price": _money(observation.normalized_price) if observation.has_usable_normalized else None,
        "normalized_unit": observation.normalized_unit if observation.has_usable_normalized else None,
        "invoice_number": observation.invoice.numero,
        "invoice_id": observation.invoice.id,
        "row_id": observation.row.id,
        "description": observation.row.descrizione_originale,
    }


def build_product_economic_card(db: Session, product_id: int) -> dict[str, Any] | None:
    """Scheda economica locale di un prodotto; ``None`` se non esiste.

    Sola lettura: la classificazione è letta senza persistere nulla
    (``create=False``) e nessuna riga viene modificata.
    """
    product = db.get(Product, product_id)
    if product is None:
        return None
    active = resolve_active_product(db, product) or product

    product_payload = {
        "id": active.id,
        "uuid": active.uuid,
        "nome_canonico": active.nome_canonico,
        "nome_normalizzato": active.nome_normalizzato,
        "categoria": active.categoria,
        "marca": active.marca,
        "gusto": active.gusto,
        "contenuto_quantita": _money(_decimal(active.contenuto_quantita)),
        "contenuto_unita": active.contenuto_unita,
        "pezzi_confezione": active.pezzi_confezione,
        "unita_vendita": active.unita_vendita,
        "unita_base": active.unita_base,
        "status": active.status,
        "identity_state": active.identity_state,
        "requested_product_id": product_id,
        "resolved_from_merged": product.id != active.id,
    }

    if active.status != "active":
        return {
            "available": False,
            "reason": "product_not_active",
            "message": "La scheda economica richiede un prodotto attivo.",
            "product": product_payload,
            "suppliers": [],
            "comparability": {"status": "not_available", "comparisons": [], "groups": [], "non_comparable": []},
        }

    classification = get_entry_classification(db, active.id, create=False)
    entry_payload = classification.to_dict() if classification is not None else None
    if classification is None or classification.entry_type is not EntryType.PRODUCT:
        return {
            "available": False,
            "reason": "entry_type_not_product",
            "message": (
                "Questa voce non è un prodotto: resta visibile nella scheda "
                "del fornitore che la emette, non nella scheda prodotto."
            ),
            "product": product_payload,
            "entry_type": entry_payload,
            "suppliers": [],
            "comparability": {"status": "not_available", "comparisons": [], "groups": [], "non_comparable": []},
        }

    related_ids = _related_product_ids(db, active.id)
    rows = db.execute(
        select(
            InvoiceRow,
            Invoice,
            Supplier,
            InvoiceRowMatch.status,
            InvoiceRowMatch.product_id,
        )
        .select_from(InvoiceRow)
        .join(Invoice, InvoiceRow.invoice_id == Invoice.id)
        .join(Supplier, Invoice.supplier_id == Supplier.id)
        .outerjoin(InvoiceRowPolicy, InvoiceRowPolicy.row_id == InvoiceRow.id)
        .outerjoin(InvoiceRowMatch, InvoiceRowMatch.invoice_row_id == InvoiceRow.id)
        .where(
            or_(
                InvoiceRow.product_id.in_(related_ids),
                InvoiceRowMatch.product_id.in_(related_ids),
            ),
            or_(
                InvoiceRowPolicy.analysis_status.is_(None),
                InvoiceRowPolicy.analysis_status == "product",
            ),
        )
        .order_by(Invoice.data, Invoice.id, InvoiceRow.id)
    ).all()

    product_parts = _product_pack_parts(db, active)
    observations_by_supplier: dict[int, list[_Observation]] = defaultdict(list)
    supplier_by_id: dict[int, Supplier] = {}
    supplier_rows_total: dict[int, int] = defaultdict(int)
    supplier_unpriced_rows: dict[int, int] = defaultdict(int)
    supplier_dates: dict[int, list[Any]] = defaultdict(list)
    rows_total = 0
    unpriced_rows = 0
    all_dates: list[Any] = []
    spend_by_supplier: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: Decimal("0")))
    quantities_by_supplier: dict[int, dict[str, Decimal]] = defaultdict(lambda: defaultdict(lambda: Decimal("0")))
    seen_row_ids: set[int] = set()
    for row, invoice, supplier, match_status, match_product_id in rows:
        if row.id in seen_row_ids:
            continue
        direct = row.product_id in related_ids
        match_reliable = (
            match_product_id in related_ids and match_status in _RELIABLE_MATCH_STATUSES
        )
        if (
            match_product_id is not None
            and match_status in _RELIABLE_MATCH_STATUSES
            and match_product_id not in related_ids
        ):
            # Un match affidabile verso un altro prodotto vince sul
            # collegamento diretto stantio: la riga non è di questo prodotto.
            continue
        if not direct and not match_reliable:
            continue
        seen_row_ids.add(row.id)
        rows_total += 1
        supplier_rows_total[supplier.id] += 1
        supplier_dates[supplier.id].append(invoice.data)
        all_dates.append(invoice.data)
        supplier_by_id[supplier.id] = supplier
        currency = str(invoice.valuta or "EUR").upper()
        spend_by_supplier[supplier.id][currency] += _decimal(row.totale_riga) or Decimal("0")
        raw_price = _decimal(row.prezzo_unitario)
        if raw_price is None or raw_price <= 0:
            unpriced_rows += 1
            supplier_unpriced_rows[supplier.id] += 1
            continue
        raw_unit_key, raw_unit_label = _raw_unit_key(row)
        if raw_unit_label is not None:
            quantity = _decimal(row.quantita) or Decimal("0")
            quantities_by_supplier[supplier.id][raw_unit_label] += quantity
        observations_by_supplier[supplier.id].append(
            _Observation(
                row=row,
                invoice=invoice,
                supplier=supplier,
                currency=currency,
                raw_price=raw_price,
                raw_unit_key=raw_unit_key,
                raw_unit_label=raw_unit_label,
                normalized_price=_decimal(row.prezzo_normalizzato),
                normalized_unit=(
                    str(row.unita_normalizzata).strip().lower()
                    if row.unita_normalizzata and str(row.unita_normalizzata).strip()
                    else None
                ),
                pack=_row_pack_signature(row, product_parts),
            )
        )

    suppliers_payload: list[dict[str, Any]] = []
    # Gruppi di confronto tra fornitori: ultimo prezzo per fornitore
    # dentro ogni gruppo confrontabile.
    comparison_groups: dict[tuple, dict[str, Any]] = {}
    for supplier_id in sorted(supplier_by_id, key=lambda sid: (supplier_by_id[sid].ragione_sociale.lower(), sid)):
        supplier = supplier_by_id[supplier_id]
        observations = sorted(
            observations_by_supplier.get(supplier_id, []),
            key=lambda item: item.sort_key(),
        )
        series: list[dict[str, Any]] = []
        grouped: dict[tuple, list[_Observation]] = defaultdict(list)
        for observation in observations:
            if observation.has_usable_normalized:
                grouped[_group_key(observation, basis="normalized")].append(observation)
            else:
                grouped[_group_key(observation, basis="raw")].append(observation)
        for key in sorted(grouped, key=lambda item: (item[0] != "normalized", str(item))):
            basis = str(key[0])
            group_series = _series_for_group(grouped[key], basis=basis)
            series.append(group_series)
            group = comparison_groups.setdefault(
                key,
                {
                    "basis": basis,
                    "currency": grouped[key][0].currency,
                    "unit": group_series["unit"],
                    "pack": group_series["pack"],
                    "comparable_across_suppliers": group_series["comparable_across_suppliers"],
                    "comparability_reason": group_series["comparability_reason"],
                    "latest_by_supplier": {},
                },
            )
            latest = grouped[key][-1]
            group["latest_by_supplier"][supplier_id] = {
                "supplier_id": supplier_id,
                "supplier_name": supplier.ragione_sociale,
                "price": group_series["latest_price"],
                "date": latest.invoice.data.isoformat(),
                "invoice_number": latest.invoice.numero,
                "invoice_id": latest.invoice.id,
                "row_id": latest.row.id,
            }
        latest_price = _price_payload(observations[-1]) if observations else None
        normalized_observations = [item for item in observations if item.has_usable_normalized]
        suppliers_payload.append(
            {
                "supplier_id": supplier_id,
                "supplier_name": supplier.ragione_sociale,
                "rows_total": supplier_rows_total[supplier_id],
                "coverage": _coverage(
                    observations,
                    supplier_rows_total[supplier_id],
                    supplier_unpriced_rows[supplier_id],
                ),
                "first_date": min(supplier_dates[supplier_id], default=None),
                "last_date": max(supplier_dates[supplier_id], default=None),
                "latest_price": latest_price,
                "latest_normalized_price": (
                    {
                        "date": normalized_observations[-1].invoice.data.isoformat(),
                        "normalized_price": _money(normalized_observations[-1].normalized_price),
                        "normalized_unit": normalized_observations[-1].normalized_unit,
                        "currency": normalized_observations[-1].currency,
                        "invoice_number": normalized_observations[-1].invoice.numero,
                        "invoice_id": normalized_observations[-1].invoice.id,
                        "row_id": normalized_observations[-1].row.id,
                    }
                    if normalized_observations
                    else None
                ),
                "quantities_by_unit": [
                    {"unit": unit, "quantity": _money(quantity)}
                    for unit, quantity in sorted(quantities_by_supplier.get(supplier_id, {}).items())
                ],
                "spend_by_currency": {
                    currency: _money(amount)
                    for currency, amount in sorted(spend_by_supplier.get(supplier_id, {}).items())
                },
                "price_series": series,
            }
        )

    comparisons: list[dict[str, Any]] = []
    groups_payload: list[dict[str, Any]] = []
    non_comparable: list[dict[str, Any]] = []
    for key in sorted(comparison_groups, key=lambda item: (item[0] != "normalized", str(item))):
        group = comparison_groups[key]
        latest_list = sorted(
            group["latest_by_supplier"].values(),
            key=lambda item: (item["price"], item["supplier_name"].lower()),
        )
        group_payload = {
            "basis": group["basis"],
            "currency": group["currency"],
            "unit": group["unit"],
            "pack": group["pack"],
            "comparable_across_suppliers": group["comparable_across_suppliers"],
            "comparability_reason": group["comparability_reason"],
            "suppliers": latest_list,
        }
        groups_payload.append(group_payload)
        if not group["comparable_across_suppliers"]:
            non_comparable.append({**group_payload, "reason": group["comparability_reason"]})
            continue
        if len(latest_list) < 2:
            non_comparable.append({**group_payload, "reason": "single_supplier_in_group"})
            continue
        lowest = latest_list[0]
        highest = latest_list[-1]
        spread = Decimal(str(highest["price"])) - Decimal(str(lowest["price"]))
        comparisons.append(
            {
                **group_payload,
                "lowest": lowest,
                "highest": highest,
                "spread_eur": _money(spread),
                "spread_pct": _pct(spread, Decimal(str(lowest["price"]))),
                "basis_note": (
                    "Ultimo prezzo per fornitore nella stessa unità normalizzata"
                    if group["basis"] == "normalized"
                    else "Ultimo prezzo grezzo per fornitore con stessa unità e confezione nota"
                ),
            }
        )

    if not suppliers_payload:
        comparability_status = "no_price_data"
    elif len(suppliers_payload) == 1:
        comparability_status = "single_supplier"
    elif comparisons:
        comparability_status = "comparable"
    else:
        comparability_status = "not_comparable"

    all_observations = [
        observation
        for supplier_id in observations_by_supplier
        for observation in observations_by_supplier[supplier_id]
    ]
    return {
        "available": True,
        "product": product_payload,
        "entry_type": entry_payload,
        "related_product_ids": sorted(related_ids),
        "period": {
            "first_date": min(all_dates).isoformat() if all_dates else None,
            "last_date": max(all_dates).isoformat() if all_dates else None,
        },
        "coverage": _coverage(all_observations, rows_total, unpriced_rows),
        "suppliers": [
            {
                **supplier,
                "first_date": supplier["first_date"].isoformat() if supplier["first_date"] else None,
                "last_date": supplier["last_date"].isoformat() if supplier["last_date"] else None,
            }
            for supplier in suppliers_payload
        ],
        "comparability": {
            "status": comparability_status,
            "comparisons": comparisons,
            "groups": groups_payload,
            "non_comparable": non_comparable,
            "basis": (
                "Confronti solo tra ultimi prezzi dello stesso gruppo: stessa valuta e "
                "stessa unità normalizzata, oppure stessa unità grezza con confezione nota. "
                "Gruppi con un solo fornitore o con confezione ignota sono dichiarati non confrontabili."
            ),
        },
        "notes": [
            "Prezzi normalizzati: solo quelli già salvati sulle righe; nessun contenuto confezione viene inventato.",
            "Serie prezzi: solo cambi effettivi, calcolati dentro gruppi confrontabili omogenei.",
            "Perimetro locale: righe fattura collegate al prodotto (collegamento diretto o match identità affidabile); superfici centrali/online fuori perimetro.",
        ],
        "source": "local_invoice_rows",
    }
