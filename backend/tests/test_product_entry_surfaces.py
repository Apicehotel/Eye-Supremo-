"""Test superfici prodotto (slice 3 «Nomi e valori»): tutti i dati sono inventati.

Il filtro tipo voce è dietro flag (default off = equivalenza legacy).
Con il flag on, catalogo e conteggio prodotti escludono le voci la cui
classe effettiva non è «prodotto»; le stesse voci restano visibili nelle
superfici fornitore/fattura, che non sono filtrate.
"""

from datetime import date
from decimal import Decimal

import pytest

from app.dashboard_service import dashboard_snapshot
from app.models import AppSetting, Invoice, InvoiceRow, Product, ProductEntryClassification, Supplier
from app.normalization import normalize_text
from app.product_entry_classification import (
    entry_type_surfaces_meta,
    get_entry_type_surfaces_mode,
    set_entry_type_override,
    set_entry_type_surfaces_mode,
    surface_excluded_product_ids,
)
from app.services import search_records
from app.supplier_orders import known_invoices

PRODUCT_NAME = "Succo inventato alla pera 1 litro"
# Utenza per il classificatore governato, ma catalogabile per l'euristica
# legacy per nome (product_taxonomy.is_catalog_product): è il caso che
# distingue i due filtri e rende osservabile quello nuovo.
UTILITY_NAME = "Tariffa depurazione dimostrativa"


def _product(db, name):
    product = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status="active",
        identity_state="confirmed",
        source="manual",
    )
    db.add(product)
    db.flush()
    return product


def _catalog_names(client, **params):
    response = client.get("/api/products", params={"limit": 200, **params})
    assert response.status_code == 200
    payload = response.json()
    items = payload["items"] if isinstance(payload, dict) else payload
    return [item.get("nome_canonico") for item in items], payload


def test_surfaces_mode_default_off_and_validation(db):
    assert get_entry_type_surfaces_mode(db) == "off"
    assert surface_excluded_product_ids(db) == {}
    with pytest.raises(ValueError):
        set_entry_type_surfaces_mode(db, "shadow")
    assert set_entry_type_surfaces_mode(db, "on") == "on"
    assert get_entry_type_surfaces_mode(db) == "on"


def test_surfaces_off_legacy_equivalence(client, db):
    _product(db, PRODUCT_NAME)
    _product(db, UTILITY_NAME)
    db.commit()

    names, payload = _catalog_names(client, meta=1)
    assert PRODUCT_NAME in names
    assert UTILITY_NAME in names
    assert payload["entry_type_filter"]["enabled"] is False
    assert payload["entry_type_filter"]["excluded_total"] == 0


def test_surfaces_on_excludes_utility_from_catalog_and_counts(client, db):
    product = _product(db, PRODUCT_NAME)
    utility = _product(db, UTILITY_NAME)
    db.commit()

    baseline = dashboard_snapshot(db)["kpis"]["products"]
    set_entry_type_surfaces_mode(db, "on")
    db.commit()

    excluded = surface_excluded_product_ids(db)
    assert excluded == {utility.id: excluded[utility.id]}
    assert excluded[utility.id].value == "utenza"

    names, payload = _catalog_names(client, meta=1)
    assert PRODUCT_NAME in names
    assert UTILITY_NAME not in names
    meta = payload["entry_type_filter"]
    assert meta["enabled"] is True
    assert meta["excluded_by_type"]["utenza"] >= 1
    assert payload["total"] >= 1

    # Il conteggio dashboard scende esattamente delle voci escluse e la
    # cache legacy non lo reinfla anche se contiene un numero più alto.
    db.add(AppSetting(key="dashboard_product_count", value="9999"))
    db.commit()
    filtered = dashboard_snapshot(db)["kpis"]["products"]
    assert baseline - filtered == len(excluded)


def test_override_moves_entries_across_surfaces(client, db):
    product = _product(db, PRODUCT_NAME)
    utility = _product(db, UTILITY_NAME)
    set_entry_type_surfaces_mode(db, "on")
    db.commit()

    names, _payload = _catalog_names(client)
    assert PRODUCT_NAME in names and UTILITY_NAME not in names

    # Decisione umana: la voce da bolletta è in realtà un prodotto.
    set_entry_type_override(db, utility.id, "prodotto", actor="operatore dimostrativo")
    # E il «prodotto» è in realtà un servizio.
    set_entry_type_override(db, product.id, "servizio", actor="operatore dimostrativo")
    db.commit()

    names, _payload = _catalog_names(client)
    assert UTILITY_NAME in names
    assert PRODUCT_NAME not in names


def test_unclassified_product_is_classified_on_the_fly_without_persisting(client, db):
    utility = _product(db, UTILITY_NAME)
    set_entry_type_surfaces_mode(db, "on")
    db.commit()
    assert db.get(ProductEntryClassification, utility.id) is None

    names, _payload = _catalog_names(client)
    assert UTILITY_NAME not in names
    # La lettura delle superfici non scrive classificazioni.
    assert db.get(ProductEntryClassification, utility.id) is None


def test_non_product_stays_visible_in_supplier_surfaces(db):
    supplier = Supplier(ragione_sociale="Acquedotto Dimostrativo SRL")
    db.add(supplier)
    db.flush()
    product = _product(db, PRODUCT_NAME)
    utility = _product(db, UTILITY_NAME)
    invoice = Invoice(
        supplier_id=supplier.id, numero="DIM-1", data=date(2026, 1, 15),
        imponibile=Decimal("110"), iva=Decimal("0"), totale=Decimal("110"),
    )
    db.add(invoice)
    db.flush()
    for linked, description, amount in (
        (product, PRODUCT_NAME, "10"),
        (utility, UTILITY_NAME, "100"),
    ):
        db.add(InvoiceRow(
            invoice_id=invoice.id,
            product_id=linked.id,
            descrizione_originale=description,
            descrizione_normalizzata=normalize_text(description),
            quantita=1,
            unita_normalizzata="pz",
            prezzo_unitario=Decimal(amount),
            totale_riga=Decimal(amount),
            confidence=1,
        ))
    set_entry_type_surfaces_mode(db, "on")
    db.commit()

    # Scheda fornitore: le fatture del fornitore mostrano entrambe le righe,
    # la voce utenza non sparisce né viene nascosta.
    invoices = known_invoices(db, supplier.ragione_sociale)
    descriptions = {
        str(row.get("original_description") or row.get("normalized_description") or "")
        for inv in invoices for row in inv.get("rows") or []
    }
    assert PRODUCT_NAME in descriptions
    assert UTILITY_NAME in descriptions

    # Ricerca righe fattura (consultazione documenti): non filtrata.
    results = search_records(db, "depurazione dimostrativa", 20)
    assert any(r["descrizione"] == UTILITY_NAME for r in results)
