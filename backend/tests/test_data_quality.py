from datetime import date
from decimal import Decimal

from sqlalchemy import func, select

from app.data_quality import _csv_value, build_data_quality_report, data_quality_csv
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
        "invoices_to_verify": 3,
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
    # Segnali sovrapposti (quadrature + duplicati + senza righe) ma solo
    # 3 fatture distinte: il KPI non deve sommare i segnali.
    assert invoices["attention"]["distinct_invoices_to_verify"] == 3
    assert invoices["attention"]["invoice_quality_invoices"] == 2
    assert invoices["attention"]["suspected_duplicate_invoices"] == 2


def test_data_quality_csv_contains_sections_and_definitions(db):
    _seed(db)
    csv_text = data_quality_csv(build_data_quality_report(db))
    assert csv_text.startswith("\ufeffsezione;metrica;dimensione;valore;unita;note")
    assert "product_identity;rows;without_product_id;2" in csv_text
    # Excel-IT: delimitatore ; e decimali con virgola.
    assert "coverage_by_period;invoice_total_eur;2026-01;220,0;EUR" in csv_text
    assert "suspected_duplicates;groups;same_file_hash;1" in csv_text
    assert "definitions;invoices_to_verify" in csv_text
    assert "normalized_prices;row_confidence_rows;high_0_9_to_1;1" in csv_text
    assert "normalized_prices;rows;stored_negative;0" in csv_text
    assert "invoices_attention;distinct_invoices_to_verify;;3" in csv_text
    assert "invoice_reconciliation;examples_truncated;;false" in csv_text
    assert "suspected_duplicates;examples_truncated;same_file_hash;false" in csv_text
    assert "non dichiar" in csv_text


def test_csv_value_neutralizes_formula_text_but_not_negative_numbers(db):
    for text in ("=2+2", " +cmd", "\t@SUM(A1:A2)", "-testo", "|calc"):
        assert _csv_value(text) == "'" + text
    assert _csv_value(-12.5) == "-12,5"
    assert _csv_value(-3) == -3
    assert _csv_value("Fornitore - test") == "Fornitore - test"

    _seed(db)
    report = build_data_quality_report(db)
    report["coverage"]["by_supplier"][0]["supplier"] = "\t@SUM(A1:A2)"
    report["summary"]["product_spend_eur"] = -12.5
    csv_text = data_quality_csv(report)
    assert "'\t@SUM(A1:A2)" in csv_text
    assert "summary;product_spend_eur;;-12,5;EUR" in csv_text
    assert "'-12,5" not in csv_text


def test_rows_reconciliation_zero_taxable(db):
    supplier = Supplier(ragione_sociale="Fornitore Zero Inventato")
    db.add(supplier)
    db.flush()
    nonzero = Invoice(
        supplier_id=supplier.id, numero="Z1", data=date(2026, 3, 1),
        imponibile=Decimal("0"), iva=Decimal("0"), totale=Decimal("0"),
    )
    zero = Invoice(
        supplier_id=supplier.id, numero="Z2", data=date(2026, 3, 2),
        imponibile=Decimal("0"), iva=Decimal("0"), totale=Decimal("0"),
    )
    db.add_all([nonzero, zero])
    db.flush()
    db.add_all([
        InvoiceRow(
            invoice_id=nonzero.id, descrizione_originale="Riga nonzero",
            descrizione_normalizzata="riga nonzero", totale_riga=Decimal("10"),
        ),
        InvoiceRow(
            invoice_id=zero.id, descrizione_originale="Riga zero",
            descrizione_normalizzata="riga zero", totale_riga=Decimal("0"),
        ),
    ])
    db.commit()

    rows = build_data_quality_report(db)["invoices"]["reconciliation"]["rows"]
    assert rows["checked"] == 2
    assert rows["outside_tolerance"] == 1
    assert rows["within_tolerance"] == 1
    assert rows["insufficient_data"] == 0


def test_suspected_duplicates_exclude_degenerate_and_normalize_number(db):
    supplier = Supplier(ragione_sociale="Fornitore Duplicati Inventato")
    db.add(supplier)
    db.flush()
    invoices = [
        # Numero vuoto: non è una chiave business affidabile.
        Invoice(supplier_id=supplier.id, numero="   ", data=date(2026, 4, 1), totale=Decimal("10")),
        Invoice(supplier_id=supplier.id, numero="", data=date(2026, 4, 1), totale=Decimal("10")),
        # Totale zero: escluso anche con stesso numero.
        Invoice(supplier_id=supplier.id, numero="ZERO", data=date(2026, 4, 2), totale=Decimal("0")),
        Invoice(supplier_id=supplier.id, numero="zero", data=date(2026, 4, 2), totale=Decimal("0")),
        # Stesso numero dopo trim/whitespace/case: gruppo sospetto vero.
        Invoice(supplier_id=supplier.id, numero=" ab  12 ", data=date(2026, 4, 3), totale=Decimal("25")),
        Invoice(supplier_id=supplier.id, numero="AB\t12", data=date(2026, 4, 3), totale=Decimal("25")),
    ]
    db.add_all(invoices)
    db.commit()

    duplicates = build_data_quality_report(db)["suspected_duplicates"]
    business = duplicates["same_supplier_number_date_total"]
    assert business["groups"] == 1
    assert business["invoices_involved"] == 2
    assert {item["invoice_id"] for item in business["examples"]} == {
        invoices[4].id,
        invoices[5].id,
    }


def test_normalized_price_negative_and_confidence_out_of_range(db):
    supplier = Supplier(ragione_sociale="Fornitore Confini Inventato")
    db.add(supplier)
    db.flush()
    invoice = Invoice(
        supplier_id=supplier.id, numero="C1", data=date(2026, 5, 1),
        imponibile=Decimal("20"), iva=Decimal("0"), totale=Decimal("20"),
    )
    db.add(invoice)
    db.flush()
    db.add_all([
        InvoiceRow(
            invoice_id=invoice.id, descrizione_originale="Negativo",
            descrizione_normalizzata="negativo", totale_riga=Decimal("10"),
            prezzo_normalizzato=Decimal("-1"), unita_normalizzata="kg",
            confidence=Decimal("1.5"),
        ),
        InvoiceRow(
            invoice_id=invoice.id, descrizione_originale="Confidence negativa",
            descrizione_normalizzata="confidence negativa", totale_riga=Decimal("10"),
            confidence=Decimal("-0.1"),
        ),
    ])
    db.commit()

    normalized = build_data_quality_report(db)["normalized_prices"]
    assert normalized["stored_present"]["rows"] == 0
    assert normalized["stored_negative"]["rows"] == 1
    assert normalized["stored_missing_or_zero"]["rows"] == 1
    bands = {item["band"]: item["rows"] for item in normalized["row_confidence"]}
    assert bands["out_of_range"] == 2
    assert bands["missing"] == 0
    assert bands["high_0_9_to_1"] == 0
    assert bands["low_below_0_7"] == 0


def test_supplier_and_example_limits_keep_total_counts(db):
    _seed(db)
    db.add_all([
        Supplier(ragione_sociale=f"Fornitore Limite {index:03d}")
        for index in range(103)
    ])
    supplier = db.scalar(select(Supplier).where(Supplier.ragione_sociale == "Fornitore Inventato A"))
    db.add_all([
        Invoice(
            supplier_id=supplier.id,
            numero=f"LIM-{index}",
            data=date(2026, 6, 1),
            imponibile=Decimal("100"),
            iva=Decimal("0"),
            totale=Decimal("100") + Decimal(index + 1),
        )
        for index in range(25)
    ])
    db.commit()

    report = build_data_quality_report(db)
    assert len(report["coverage"]["by_supplier"]) == 100
    assert report["coverage"]["suppliers_total"] == 105
    assert report["coverage"]["suppliers_truncated"] is True
    reconciliation = report["invoices"]["reconciliation"]
    assert reconciliation["header"]["outside_tolerance"] >= 25
    assert len(reconciliation["examples_outside_tolerance"]) == 20
    assert reconciliation["examples_truncated"] is True
    assert abs(reconciliation["examples_outside_tolerance"][0]["difference_eur"]) == 25.0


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


def _sync_csv_rows(report):
    import csv as _csv
    import io as _io

    text = data_quality_csv(report)
    rows = {}
    for row in _csv.reader(_io.StringIO(text.lstrip("\ufeff")), delimiter=";"):
        if len(row) == 6:
            rows[(row[0], row[1], row[2])] = (row[3], row[5])
    return text, rows


def _coherent_sync_report():
    """Shape reale central_identity_sync con dati inventati coerenti."""
    device = "11111111-1111-4111-8111-111111111111"
    return {
        "generated_at": "2026-12-15T10:00:00+00:00",
        "duration_ms": 12.5,
        "read_only": True,
        "source": "SQLite locale Eye Supremo",
        "central_identity_sync": {
            "mode": "on", "sync_mode_invalid": False,
            "counter_setting_invalid": False,
            "contract_version": "identity-sync-v1",
            "device_id": device, "device_name": "PC primario inventato",
            "primary_confirmed": True, "primary_locally_confirmed": True,
            "central_primary_verified": True,
            "central_primary_verified_at": "2026-12-15T10:00:00Z",
            "central_primary_verified_mismatch": False,
            "primary_device_id": device, "device_mismatch_events": 0,
            "device_secret_configured": True,
            "device_identity_model": "owner_actor_plus_device_secret",
            "acked_decisions_missing_local": 0,
            "legacy_unresolved": {"product_configs": 0, "product_tracking": 0,
                                  "product_groups": 0},
            "legacy_invalid": {"product_configs": 0, "product_tracking": 0,
                               "product_groups": 0},
            "legacy_unresolved_basis": {
                "product_configs": "base inventata",
                "product_tracking": "base inventata",
                "product_groups": "base inventata"},
            "row_assertions_basis": "base inventata",
            "device_mismatch_basis": "base inventata",
            "activation_blocked": False, "preparatory_until": "G1_C3_C4",
            "row_assertions_suspended_until_c6": 0,
            "economic_effect": "push_only_no_pull_c3",
            "outbox": {
                "pending": 1, "pushing": 0, "suspended": 1, "acked": 2,
                "acked_with_conflict": 1, "conflict": 1, "dead_letter": 0,
                "pending_by_entity": {"relationship": 1},
                "pushing_by_entity": {},
                "suspended_by_entity": {"decision": 1},
                "conflict_by_entity": {"product": 1},
                "dead_letter_by_entity": {},
                "unknown_outcome_assigned": 1, "assigned_unresolved": 1,
                "min_assigned_shipping_counter": 7,
                "invalid_shipping_counter_events": 0,
                "duplicate_shipping_counter_events": 0,
                "barrier_root_suspended": 1, "recoverable_conflict": 1,
                "recoverable_cap": 0, "recoverable_backoff": 1,
                "tombstone_payload_missing": 0,
                # Bound relationship: 1 evento, 2 prodotti distinti.
                "referente_blocked": 2, "referente_blocked_distinct_products": 2,
                "referente_blocked_basis": "base referente inventata",
                "invalid_payload_events": 0,
                "invalid_payload_events_basis": "base invalid inventata",
                "unknown_status": 0,
                "oldest_pending_at": "2026-12-15T10:00:00Z",
                "oldest_pushing_at": None,
                "oldest_suspended_at": "2026-12-15T10:00:00Z",
                "pending_invalid_timestamp_events": 0,
                "pushing_invalid_timestamp_events": 0,
                "suspended_invalid_timestamp_events": 0,
                "error_codes": {"base_revision_divergent": 1,
                                "decision_suspended_until_c4": 1},
            },
            "last_push": {"at": "2026-12-15T10:00:00Z", "ok": False,
                          "accepted": 1, "duplicate": 0, "conflict": 1,
                          "rejected": 0, "conflict_opened": 1},
            "last_shadow": {
                "at": "2026-12-15T10:00:00Z", "ok": False, "blocked": False,
                "incomplete": False, "mode": "shadow", "dry_run": True,
                "persisted": False, "error_code": None, "events": 5,
                "events_checked": 5, "batches": 2, "batches_completed": 2,
                "accepted": 3, "duplicate": 1, "conflict": 1,
                "conflict_opened": 1, "rejected": 0, "skipped_limit": 0,
                "skipped_suspended": 1, "skipped_dependency": 0,
                "skipped_actor_mismatch": 0, "skipped_acked_identical": 0,
                "codes": {"valid_dry_run": 3, "duplicate_event": 1,
                          "base_revision_divergent": 1}},
            "pull_applied": False, "note": "nota inventata",
        },
    }


def test_csv_sync_shape_reale_coerente_esportata():
    _text, rows = _sync_csv_rows(_coherent_sync_report())
    sync = "central_identity_sync"
    assert rows[("report", "generated_at", "")][0] == "2026-12-15T10:00:00+00:00"
    assert rows[(sync, "mode", "")][0] == "on"
    assert rows[(sync, "primary_confirmed", "")][0] == "true"
    assert rows[(sync, "central_primary_verified_at", "")][0] == "2026-12-15T10:00:00Z"
    assert rows[(sync, "pull_applied", "")][0] == "false"
    assert rows[(sync, "outbox_referente_blocked", "")][0] == "2"
    assert rows[(sync, "outbox_assigned_unresolved", "")][0] == "1"
    assert rows[(sync, "outbox_min_assigned_shipping_counter", "")][0] == "7"
    assert rows[(sync, "outbox_error_codes", "base_revision_divergent")][0] == "1"
    assert rows[(sync, "oldest_pending_at", "")][0] == "2026-12-15T10:00:00Z"
    assert rows[(sync, "last_push_conflict_opened", "")][0] == "1"
    assert rows[(sync, "last_shadow_events_checked", "")][0] == "5"
    assert rows[(sync, "last_shadow_codes", "valid_dry_run")][0] == "3"


def test_csv_sync_missing_incoerenti_timestamp_codici_non_esportati():
    import copy

    sync = "central_identity_sync"

    def mutated(mutator):
        report = copy.deepcopy(_coherent_sync_report())
        mutator(report, report["central_identity_sync"],
                report["central_identity_sync"]["outbox"])
        return _sync_csv_rows(report)

    # Missing != 0/false: campi rimossi o tipo sbagliato restano vuoti.
    _text, rows = mutated(lambda r, s, o: (
        s.pop("pull_applied"), s.pop("primary_confirmed"),
        s.update(read_only=0), o.pop("pending"),
        o.update(error_codes={}), r.update(generated_at="ieri",
                                           duration_ms="x", read_only=0)))
    assert rows[(sync, "pull_applied", "")][0] == ""
    assert rows[(sync, "primary_confirmed", "")][0] == ""
    assert rows[(sync, "outbox_pending", "")][0] == ""
    assert rows[(sync, "outbox_error_codes", "")][0] == ""  # mai 0 inventato
    assert rows[("report", "generated_at", "")][0] == ""
    assert rows[("report", "duration_ms", "")][0] == ""
    assert rows[("report", "read_only", "")][0] == ""

    # Timestamp corrotti/futuri e cross-field incoerenti: vuoti con nota.
    cases = [
        (lambda r, s, o: s.update(central_primary_verified_at="ieri"),
         "central_primary_verified_at"),
        (lambda r, s, o: s.update(central_primary_verified_mismatch=True),
         "central_primary_verified"),
        (lambda r, s, o: s.update(
            primary_device_id="22222222-2222-4222-8222-222222222222"),
         "primary_confirmed"),
        (lambda r, s, o: s.update(activation_blocked=True), "activation_blocked"),
        (lambda r, s, o: s.update(economic_effect="none"), "economic_effect"),
        (lambda r, s, o: s.update(mode="bogus"), "mode"),
        (lambda r, s, o: o.update(acked_with_conflict=99),
         "outbox_acked_with_conflict"),
        (lambda r, s, o: o.update(referente_blocked=3,
                                  referente_blocked_distinct_products=3),
         "outbox_referente_blocked"),
        (lambda r, s, o: o.update(assigned_unresolved=0,
                                  unknown_outcome_assigned=0),
         "outbox_min_assigned_shipping_counter"),
        (lambda r, s, o: o.update(min_assigned_shipping_counter=None),
         "outbox_assigned_unresolved"),
        (lambda r, s, o: o.update(duplicate_shipping_counter_events=1),
         "outbox_duplicate_shipping_counter_events"),
        (lambda r, s, o: o.update(recoverable_cap=2), "outbox_recoverable_cap"),
        (lambda r, s, o: o.update(invalid_payload_events=99),
         "outbox_invalid_payload_events"),
        (lambda r, s, o: o.update(oldest_pending_at="ieri"), "oldest_pending_at"),
        (lambda r, s, o: o.update(pending_by_entity={"product": 9}),
         "outbox_pending_by_entity"),
        (lambda r, s, o: o.update(error_codes={"CODICE INVENTATO!": 2}),
         "outbox_error_codes"),
        (lambda r, s, o: o.update(error_codes={"codice_inventato": 2}),
         "outbox_error_codes"),
        (lambda r, s, o: s["last_push"].update(at="ieri"), "last_push_at"),
        (lambda r, s, o: s.update(last_push={
            "at": "2026-12-15T10:00:00Z", "ok": False, "code": "CODICE!"}),
         "last_push_code"),
    ]
    for mutator, metric in cases:
        text, rows = mutated(mutator)
        value, note = rows[(sync, metric, "")]
        assert value == "", (metric, value)
        assert "non zero" in note or metric in {
            "economic_effect", "oldest_pending_at"}, (metric, note)
        assert "ieri" not in text and "CODICE" not in text

    # last_shadow incoerente: intero blocco vuoto, codici inventati assenti.
    for shadow_over in (
            {"at": "ieri"}, {"mode": "on"}, {"dry_run": False},
            {"persisted": True}, {"ok": True}, {"events_checked": 4},
            {"error_code": "CODICE INVENTATO!"},
            {"blocked": True, "incomplete": True,
             "error_code": "codice_inventato"},
            {"codes": {"codice_inventato": 5}},
            {"codes": {"valid_dry_run": 3, "duplicate_event": 1,
                       "codice_inventato": 1}}):
        text, rows = mutated(
            lambda r, s, o, over=shadow_over: s["last_shadow"].update(over))
        for metric in ("last_shadow_at", "last_shadow_ok", "last_shadow_mode",
                       "last_shadow_events", "last_shadow_codes"):
            assert rows[(sync, metric, "")][0] == "", (shadow_over, metric)
        assert "codice_inventato" not in text and "ieri" not in text

    # Escaping formula mantenuto sui testi validati.
    text, _rows = mutated(lambda r, s, o: s.update(note="=2+2 inventato"))
    assert "'=2+2 inventato" in text


def test_csv_codici_inventati_suffisso_e_last_push_futuro_non_esportati():
    import copy
    from datetime import datetime, timedelta, timezone

    sync = "central_identity_sync"
    invented = ["banana_invalid", "db_unique:banana", "db_constraint:banana",
                "db_constraint:99999", "gateway_http_599"]
    for code in invented:
        report = copy.deepcopy(_coherent_sync_report())
        report[sync]["outbox"]["error_codes"] = {code: 1}
        text, rows = _sync_csv_rows(report)
        assert rows[(sync, "outbox_error_codes", "")][0] == "", code
        assert code not in text, code

        report = copy.deepcopy(_coherent_sync_report())
        report[sync]["last_push"] = {
            "at": "2026-12-15T10:00:00Z", "ok": False, "code": code}
        text, rows = _sync_csv_rows(report)
        assert rows[(sync, "last_push_code", "")][0] == "", code
        assert code not in text, code

        report = copy.deepcopy(_coherent_sync_report())
        report[sync]["last_shadow"]["codes"] = {code: 5}
        text, rows = _sync_csv_rows(report)
        assert rows[(sync, "last_shadow_codes", "")][0] == "", code
        assert code not in text, code

    # Codici producer reali restano esportati.
    for code in ["product_name_invalid", "decision_source_key_not_hashed",
                 "base_revision_divergent", "db_unique_conflict",
                 "db_constraint:23514", "db_constraint:22001",
                 "gateway_http_503", "gateway_http_404", "gateway_http_409"]:
        report = copy.deepcopy(_coherent_sync_report())
        report[sync]["outbox"]["error_codes"] = {code: 2}
        _text, rows = _sync_csv_rows(report)
        assert rows[(sync, "outbox_error_codes", code)][0] == "2", code

    # last_push +12h: intero blocco vuoto, mai zero inventato.
    report = copy.deepcopy(_coherent_sync_report())
    future = datetime.now(timezone.utc) + timedelta(hours=12)
    report[sync]["last_push"]["at"] = future.isoformat().replace("+00:00", "Z")
    _text, rows = _sync_csv_rows(report)
    assert rows[(sync, "last_push_at", "")][0] == ""
    assert rows[(sync, "last_push_ok", "")][0] == ""
