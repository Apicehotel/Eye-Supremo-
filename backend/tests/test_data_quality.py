from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from app.data_quality import build_data_quality_report, data_quality_csv
from app.models import (
    Alert,
    Hotel,
    Invoice,
    InvoiceMeta,
    InvoiceRow,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    Supplier,
)


def _seed(db):
    supplier_a = Supplier(ragione_sociale="Fornitore Inventato A")
    supplier_b = Supplier(ragione_sociale="Fornitore Inventato B")
    product = Product(nome_canonico="Acqua inventata 1 l", marca="Marca Test", unita_base="l")
    orphan_product = Product(nome_canonico="Prodotto mai usato", unita_base="pz")
    db.add_all([supplier_a, supplier_b, product, orphan_product])
    db.flush()
    db.add_all(
        [
            ProductAlias(
                product_id=product.id,
                descrizione="ACQUA TEST LT 1",
                normalized="acqua test lt 1",
                confirmed=True,
            ),
            ProductAlias(
                product_id=product.id,
                descrizione="ACQUA TEST 1000 ML",
                normalized="acqua test 1000 ml",
                confirmed=False,
            ),
        ]
    )

    invoice_1 = Invoice(
        supplier_id=supplier_a.id,
        numero="F1",
        data=date(2026, 1, 10),
        imponibile=Decimal("100"),
        iva=Decimal("10"),
        totale=Decimal("110"),
        hash_file="hash-inventato-uguale",
    )
    invoice_duplicate = Invoice(
        supplier_id=supplier_a.id,
        numero="F1",
        data=date(2026, 1, 10),
        imponibile=Decimal("100"),
        iva=Decimal("10"),
        totale=Decimal("110"),
        hash_file="hash-inventato-uguale",
    )
    invoice_2 = Invoice(
        supplier_id=supplier_b.id,
        numero="F2",
        data=date(2026, 2, 5),
        imponibile=Decimal("50"),
        iva=Decimal("5"),
        totale=Decimal("60"),
        hash_file="hash-inventato-diverso",
    )
    db.add_all([invoice_1, invoice_duplicate, invoice_2])
    db.flush()

    rows = [
        InvoiceRow(
            invoice_id=invoice_1.id,
            product_id=product.id,
            descrizione_originale="ACQUA TEST LT 1",
            descrizione_normalizzata="acqua test lt 1",
            quantita=Decimal("10"),
            unita_originale="l",
            unita_normalizzata="l",
            prezzo_unitario=Decimal("1"),
            totale_riga=Decimal("10"),
            prezzo_normalizzato=Decimal("1"),
            confidence=Decimal("0.95"),
        ),
        InvoiceRow(
            invoice_id=invoice_1.id,
            descrizione_originale="Bicchieri inventati 120 ml CONF.50 pz",
            descrizione_normalizzata="bicchieri inventati 120 ml conf 50 pz",
            quantita=Decimal("1"),
            unita_originale="pz",
            prezzo_unitario=Decimal("5"),
            totale_riga=Decimal("5"),
            confidence=Decimal("0.60"),
        ),
        InvoiceRow(
            invoice_id=invoice_1.id,
            descrizione_originale="Trasporto inventato",
            descrizione_normalizzata="trasporto inventato",
            quantita=Decimal("1"),
            prezzo_unitario=Decimal("15"),
            totale_riga=Decimal("15"),
            confidence=Decimal("1"),
        ),
        InvoiceRow(
            invoice_id=invoice_1.id,
            descrizione_originale="Voce da verificare",
            descrizione_normalizzata="voce da verificare",
            quantita=Decimal("1"),
            prezzo_unitario=Decimal("70"),
            totale_riga=Decimal("70"),
            confidence=Decimal("0.80"),
        ),
        InvoiceRow(
            invoice_id=invoice_2.id,
            descrizione_originale="Prodotto senza policy",
            descrizione_normalizzata="prodotto senza policy",
            quantita=Decimal("4"),
            unita_originale="pz",
            prezzo_unitario=Decimal("10"),
            totale_riga=Decimal("40"),
            confidence=Decimal("0.75"),
        ),
    ]
    db.add_all(rows)
    db.flush()
    db.add_all(
        [
            InvoiceRowPolicy(row_id=rows[0].id, analysis_status="product", manually_reviewed=True),
            InvoiceRowPolicy(row_id=rows[1].id, analysis_status="product"),
            InvoiceRowPolicy(
                row_id=rows[2].id,
                analysis_status="accounting_excluded",
                exclusion_reason="trasporto",
            ),
            InvoiceRowPolicy(
                row_id=rows[3].id,
                analysis_status="review",
                exclusion_reason="classificazione incerta",
            ),
            # rows[4] resta volutamente senza policy: vale come prodotto.
        ]
    )
    hotels = {hotel.code: hotel for hotel in db.scalars(select(Hotel)).all()}
    db.add_all(
        [
            InvoiceMeta(invoice_id=invoice_1.id, hotel_id=hotels["gio"].id, sync_uuid="uuid-test-1"),
            InvoiceMeta(invoice_id=invoice_2.id, hotel_id=hotels["choco"].id, sync_uuid="uuid-test-2"),
            Alert(kind="price_increase", severity="warning", title="Test", description="Test"),
            Alert(
                kind="price_increase",
                severity="high",
                title="Test 2",
                description="Test 2",
                is_read=True,
                resolved=True,
            ),
        ]
    )
    db.commit()
    return invoice_1, invoice_2


def test_data_quality_report_is_complete_and_read_only(db):
    _seed(db)
    before = {
        model.__tablename__: db.scalar(select(func.count()).select_from(model))
        for model in (Invoice, InvoiceRow, Product, ProductAlias, Alert)
    }

    report = build_data_quality_report(db)

    after = {
        model.__tablename__: db.scalar(select(func.count()).select_from(model))
        for model in (Invoice, InvoiceRow, Product, ProductAlias, Alert)
    }
    assert before == after
    assert report["read_only"] is True
    assert report["duration_ms"] >= 0
    assert report["summary"] == {
        "invoices": 3,
        "invoice_rows": 5,
        "product_rows": 3,
        "product_spend_eur": 55.0,
        "suppliers": 2,
        "canonical_products": 2,
        "distinct_normalized_descriptions": 3,
    }

    identity = report["product_identity"]
    assert identity["with_product_id"]["rows"] == 1
    assert identity["with_product_id"]["spend_eur"] == 10.0
    assert identity["without_product_id"]["rows"] == 2
    assert identity["without_product_id"]["percent_rows"] == 66.67
    assert report["descriptions"]["canonical_products_not_referenced_by_product_rows"] == 1
    assert report["aliases"] == {
        "total": 2,
        "confirmed": 1,
        "unconfirmed": 1,
        "confirmed_percent": 50.0,
        "products_with_aliases": 1,
        "products_without_aliases": 1,
    }

    normalized = report["normalized_prices"]
    assert normalized["stored_present"]["rows"] == 1
    assert normalized["stored_missing_or_zero"]["rows"] == 2
    classifications = {item["classification"]: item["rows"] for item in normalized["classification"]}
    assert classifications["comparable_by_current_rules"] >= 1
    assert classifications["estimated_ambiguous"] == 1

    policies = {item["status"]: item for item in report["row_policies"]["statuses"]}
    assert policies["product"]["rows"] == 2
    assert policies["missing_policy_effective_product"]["rows"] == 1
    assert policies["accounting_excluded"]["rows"] == 1
    assert policies["review"]["rows"] == 1
    assert {item["reason"] for item in report["row_policies"]["reasons"]} >= {
        "trasporto",
        "classificazione incerta",
    }

    invoices = report["invoices"]
    assert invoices["without_rows"] == 1
    assert invoices["reconciliation"]["header"]["outside_tolerance"] == 1
    assert invoices["reconciliation"]["rows"]["outside_tolerance"] == 1
    assert invoices["reconciliation"]["rows"]["insufficient_data"] == 1

    periods = {item["period"]: item for item in report["coverage"]["by_period"]}
    # Il totale gennaio non deve essere moltiplicato per le 4 righe della fattura.
    assert periods["2026-01"]["invoices"] == 2
    assert periods["2026-01"]["invoice_total_eur"] == 220.0
    assert periods["2026-01"]["product_spend_eur"] == 15.0
    assert periods["2026-02"]["product_rows"] == 1
    hotels = {item["hotel_code"]: item for item in report["coverage"]["by_hotel_destination"]}
    assert hotels["gio"]["product_spend_eur"] == 15.0
    assert hotels["choco"]["product_spend_eur"] == 40.0
    assert hotels[None]["invoices"] == 1

    assert report["alerts"]["total"] == 2
    assert report["alerts"]["unread"] == 1
    assert report["alerts"]["unresolved"] == 1
    assert report["suspected_duplicates"]["same_file_hash"]["groups"] == 1
    assert report["suspected_duplicates"]["same_supplier_number_date_total"]["groups"] == 1


def test_data_quality_csv_contains_sections_and_definitions(db):
    _seed(db)
    csv_text = data_quality_csv(build_data_quality_report(db))
    assert csv_text.startswith("sezione;metrica;dimensione;valore;unita;note")
    assert "product_identity;rows;without_product_id;2" in csv_text
    assert "coverage_by_period;invoice_total_eur;2026-01;220.0;EUR" in csv_text
    assert "suspected_duplicates;groups;same_file_hash;1" in csv_text
    assert "non dichiar" in csv_text


def test_data_quality_endpoints_and_exports(client, db):
    _seed(db)

    response = client.get("/api/eye/data-quality")
    assert response.status_code == 200
    assert response.json()["summary"]["product_rows"] == 3

    json_export = client.get("/api/eye/data-quality/export", params={"format": "json"})
    assert json_export.status_code == 200
    assert "attachment" in json_export.headers["content-disposition"]
    assert json_export.json()["read_only"] is True

    csv_export = client.get("/api/eye/data-quality/export", params={"format": "csv"})
    assert csv_export.status_code == 200
    assert csv_export.headers["content-type"].startswith("text/csv")
    assert "product_identity;rows;with_product_id;1" in csv_export.text

    invalid = client.get("/api/eye/data-quality/export", params={"format": "xlsx"})
    assert invalid.status_code == 422
