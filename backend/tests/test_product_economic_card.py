"""Test scheda prodotto economica (slice 5 «Nomi e valori»).

Tutti i dati sono inventati. La scheda aggrega le righe fattura già
collegate al prodotto: fornitori, ultimo prezzo, copertura del prezzo
normalizzato e serie dei soli cambi effettivi. I confronti tra fornitori
avvengono solo dentro gruppi omogenei (stessa unità normalizzata, oppure
stessa unità grezza con confezione nota); il resto è dichiarato non
confrontabile invece di produrre un numero.
"""

from datetime import date
from decimal import Decimal

from app.models import Invoice, InvoiceRow, Product, ProductEntryClassification, Supplier
from app.normalization import normalize_text
from app.product_economic_card import build_product_economic_card
from app.product_entry_classification import set_entry_type_override


def _product(db, name, **kwargs):
    product = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status="active",
        identity_state="confirmed",
        source="manual",
        **kwargs,
    )
    db.add(product)
    db.flush()
    return product


def _supplier(db, name):
    supplier = Supplier(ragione_sociale=name)
    db.add(supplier)
    db.flush()
    return supplier


def _row(db, supplier, product, day, description, raw_price, *, quantity="1",
         raw_unit=None, normalized_price=None, normalized_unit=None, number=None):
    invoice = Invoice(
        supplier_id=supplier.id,
        numero=number or f"INV-{supplier.id}-{day.isoformat()}",
        data=day,
        imponibile=Decimal(raw_price) * Decimal(quantity),
        iva=Decimal("0"),
        totale=Decimal(raw_price) * Decimal(quantity),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product.id,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal(quantity),
        unita_originale=raw_unit,
        unita_normalizzata=normalized_unit,
        prezzo_unitario=Decimal(raw_price),
        prezzo_normalizzato=Decimal(normalized_price) if normalized_price is not None else None,
        totale_riga=Decimal(raw_price) * Decimal(quantity),
        confidence=1,
    )
    db.add(row)
    db.flush()
    return row


def _supplier_block(card, name):
    return next(item for item in card["suppliers"] if item["supplier_name"] == name)


def test_two_suppliers_comparable_normalized_series_and_comparison(db):
    product = _product(db, "Farina inventata per dolci")
    alpha = _supplier(db, "Molino Alfa SRL")
    beta = _supplier(db, "Molino Beta SRL")

    # Alfa: 10 -> (10 ripetuto, non è un cambio) -> 12 (+20%) -> 9 (-25%).
    _row(db, alpha, product, date(2026, 1, 10), "Farina inventata 1 kg", "10",
         raw_unit="KG", normalized_price="10", normalized_unit="kg")
    _row(db, alpha, product, date(2026, 2, 10), "Farina inventata 1 kg", "10",
         raw_unit="KG", normalized_price="10", normalized_unit="kg")
    _row(db, alpha, product, date(2026, 3, 10), "Farina inventata 1 kg", "12",
         raw_unit="KG", normalized_price="12", normalized_unit="kg")
    _row(db, alpha, product, date(2026, 4, 10), "Farina inventata 1 kg", "9",
         raw_unit="KG", normalized_price="9", normalized_unit="kg")
    # Beta: un solo prezzo distinto.
    _row(db, beta, product, date(2026, 1, 20), "Farina inventata 1 kg", "11",
         raw_unit="KG", normalized_price="11", normalized_unit="kg")
    _row(db, beta, product, date(2026, 2, 20), "Farina inventata 1 kg", "11",
         raw_unit="KG", normalized_price="11", normalized_unit="kg")
    db.commit()

    card = build_product_economic_card(db, product.id)
    assert card["available"] is True
    assert card["coverage"]["rows_total"] == 6
    assert card["coverage"]["rows_with_normalized_price"] == 6
    assert card["coverage"]["rows_without_normalized_price"] == 0
    assert card["coverage"]["normalized_coverage_pct"] == 100.0

    alfa = _supplier_block(card, "Molino Alfa SRL")
    assert alfa["latest_price"]["raw_price"] == 9.0
    assert alfa["latest_normalized_price"]["normalized_price"] == 9.0
    assert alfa["latest_normalized_price"]["normalized_unit"] == "kg"
    series = alfa["price_series"]
    assert len(series) == 1 and series[0]["basis"] == "normalized"
    changes = series[0]["price_changes"]
    assert [point["price"] for point in changes] == [10.0, 12.0, 9.0]
    assert changes[0]["change_pct"] is None and changes[0]["trend"] == "initial"
    assert changes[1]["change_pct"] == 20.0 and changes[1]["trend"] == "up"
    assert changes[2]["change_pct"] == -25.0 and changes[2]["trend"] == "down"
    assert series[0]["changes_count"] == 2
    assert series[0]["min_price"] == 9.0 and series[0]["max_price"] == 12.0

    beta = _supplier_block(card, "Molino Beta SRL")
    assert beta["price_series"][0]["changes_count"] == 0

    # Confronto tra fornitori sugli ultimi prezzi normalizzati (kg).
    assert card["comparability"]["status"] == "comparable"
    comparisons = card["comparability"]["comparisons"]
    assert len(comparisons) == 1
    comparison = comparisons[0]
    assert comparison["basis"] == "normalized" and comparison["unit"] == "kg"
    assert comparison["lowest"]["supplier_name"] == "Molino Alfa SRL"
    assert comparison["lowest"]["price"] == 9.0
    assert comparison["highest"]["supplier_name"] == "Molino Beta SRL"
    assert comparison["highest"]["price"] == 11.0
    assert comparison["spread_eur"] == 2.0
    assert comparison["spread_pct"] == 22.22


def test_missing_normalized_and_unknown_pack_are_not_compared(db):
    product = _product(db, "Dolce inventato in confezione")
    alpha = _supplier(db, "Dolciaria Alfa SRL")
    beta = _supplier(db, "Dolciaria Beta SRL")

    # Alfa: prezzo per cartone senza contenuto/pezzi noti e senza
    # normalizzato salvato: la serie interna si vede, il confronto no.
    _row(db, alpha, product, date(2026, 1, 5), "Dolce inventato in confezione", "20",
         raw_unit="CT")
    _row(db, alpha, product, date(2026, 3, 5), "Dolce inventato in confezione", "25",
         raw_unit="CT")
    # Beta: prezzo al pezzo, unità diversa: mai mescolato col cartone.
    _row(db, beta, product, date(2026, 2, 5), "Dolce inventato singolo", "1.5",
         raw_unit="PZ")
    db.commit()

    card = build_product_economic_card(db, product.id)
    assert card["available"] is True
    assert card["coverage"]["rows_with_normalized_price"] == 0
    assert card["coverage"]["rows_without_normalized_price"] == 3
    assert card["coverage"]["normalized_coverage_pct"] == 0.0

    alfa = _supplier_block(card, "Dolciaria Alfa SRL")
    assert alfa["latest_normalized_price"] is None
    raw_series = alfa["price_series"]
    assert len(raw_series) == 1 and raw_series[0]["basis"] == "raw"
    assert [point["price"] for point in raw_series[0]["price_changes"]] == [20.0, 25.0]
    assert raw_series[0]["price_changes"][1]["change_pct"] == 25.0
    assert raw_series[0]["comparable_across_suppliers"] is False
    assert raw_series[0]["comparability_reason"] == "normalized_price_missing_pack_unknown"

    assert card["comparability"]["status"] == "not_comparable"
    assert card["comparability"]["comparisons"] == []
    reasons = {item["reason"] for item in card["comparability"]["non_comparable"]}
    assert "normalized_price_missing_pack_unknown" in reasons


def test_raw_prices_comparable_only_with_same_unit_and_known_pack(db):
    product = _product(db, "Bevanda inventata frizzante")
    alpha = _supplier(db, "Bevande Alfa SRL")
    beta = _supplier(db, "Bevande Beta SRL")
    gamma = _supplier(db, "Bevande Gamma SRL")

    # Stesso cartone noto (24 x 33 cl), prezzi grezzi senza normalizzato.
    _row(db, alpha, product, date(2026, 1, 8), "Bevanda inventata 33 cl x24", "12",
         raw_unit="CT")
    _row(db, beta, product, date(2026, 1, 9), "Bevanda inventata 33 cl x24", "10",
         raw_unit="CT")
    # Lattina singola: unità diversa, resta fuori dal confronto.
    _row(db, gamma, product, date(2026, 1, 10), "Bevanda inventata lattina 33 cl", "0.6",
         raw_unit="PZ")
    db.commit()

    card = build_product_economic_card(db, product.id)
    comparisons = card["comparability"]["comparisons"]
    assert len(comparisons) == 1
    comparison = comparisons[0]
    assert comparison["basis"] == "raw"
    assert comparison["pack"]["status"] == "estratto"
    assert comparison["pack"]["pack_count"] == 24
    assert {item["supplier_name"] for item in comparison["suppliers"]} == {
        "Bevande Alfa SRL", "Bevande Beta SRL",
    }
    assert comparison["lowest"]["price"] == 10.0
    assert comparison["highest"]["price"] == 12.0
    assert comparison["spread_pct"] == 20.0
    # Gamma è in un gruppo da solo: dichiarato, non confrontato.
    gamma_reasons = {
        item["reason"]
        for item in card["comparability"]["non_comparable"]
        if any(s["supplier_name"] == "Bevande Gamma SRL" for s in item["suppliers"])
    }
    assert gamma_reasons == {"single_supplier_in_group"}


def test_single_supplier_product(db):
    product = _product(db, "Miele inventato")
    alpha = _supplier(db, "Apicoltura Alfa SRL")
    _row(db, alpha, product, date(2026, 1, 12), "Miele inventato 500 g", "8",
         raw_unit="PZ", normalized_price="16", normalized_unit="kg")
    _row(db, alpha, product, date(2026, 5, 12), "Miele inventato 500 g", "10",
         raw_unit="PZ", normalized_price="20", normalized_unit="kg")
    db.commit()

    card = build_product_economic_card(db, product.id)
    assert card["available"] is True
    assert len(card["suppliers"]) == 1
    assert card["comparability"]["status"] == "single_supplier"
    assert card["comparability"]["comparisons"] == []
    changes = card["suppliers"][0]["price_series"][0]["price_changes"]
    assert [point["price"] for point in changes] == [16.0, 20.0]
    assert changes[1]["change_pct"] == 25.0


def test_non_product_entry_has_no_economic_card(db):
    utility = _product(db, "Tariffa depurazione dimostrativa")
    supplier = _supplier(db, "Acquedotto Dimostrativo SRL")
    _row(db, supplier, utility, date(2026, 1, 15), "Tariffa depurazione dimostrativa", "100",
         raw_unit="PZ")
    db.commit()

    card = build_product_economic_card(db, utility.id)
    assert card["available"] is False
    assert card["reason"] == "entry_type_not_product"
    assert card["entry_type"]["entry_type"] == "utenza"
    assert card["suppliers"] == []

    # Decisione umana: la voce è in realtà un prodotto -> scheda attiva.
    set_entry_type_override(db, utility.id, "prodotto", actor="operatore dimostrativo")
    db.commit()
    card = build_product_economic_card(db, utility.id)
    assert card["available"] is True
    assert len(card["suppliers"]) == 1


def test_route_and_no_classification_writes(client, db):
    product = _product(db, "Olio inventato")
    supplier = _supplier(db, "Frantoio Dimostrativo SRL")
    _row(db, supplier, product, date(2026, 2, 1), "Olio inventato 1 litro", "7",
         raw_unit="PZ", normalized_price="7", normalized_unit="l")
    db.commit()
    assert db.get(ProductEntryClassification, product.id) is None

    response = client.get(f"/api/products/{product.id}/economic-card")
    assert response.status_code == 200
    payload = response.json()
    assert payload["available"] is True
    assert payload["product"]["nome_canonico"] == "Olio inventato"
    assert payload["suppliers"][0]["latest_price"]["raw_price"] == 7.0
    # La lettura della scheda non persiste classificazioni.
    assert db.get(ProductEntryClassification, product.id) is None

    missing = client.get("/api/products/999999/economic-card")
    assert missing.status_code == 404
