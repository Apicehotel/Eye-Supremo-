import json
import time
from datetime import date
from decimal import Decimal

from sqlalchemy import func, insert, select

from app.data_quality import build_data_quality_report, data_quality_csv
from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    Hotel,
    InvoiceMeta,
    InvoiceRowMatch,
    InvoiceRowPolicy,
    Product,
    ProductAlias,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_import import import_legacy_product_identity
from app.product_matching import (
    ALGORITHM_VERSION,
    _input_signature,
    extract_attributes,
    rebuild_product_candidates,
    rebuild_product_candidates_if_stale,
)
from app.schemas import InvoiceIn
from app.services import create_invoice


def _supplier(db, name="Fornitore Inventato"):
    supplier = Supplier(ragione_sociale=name)
    db.add(supplier)
    db.flush()
    return supplier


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


def _row(db, supplier, description, *, code=None, total="20.00", product_id=None, unit="PZ", invoice_date=date(2026, 1, 10)):
    invoice = Invoice(
        supplier_id=supplier.id,
        numero=f"TEST-{supplier.id}-{abs(hash((description, code, total, invoice_date, product_id, unit))) % 1000000}",
        data=invoice_date,
        imponibile=Decimal(total),
        iva=Decimal("0"),
        totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product_id,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        codice_articolo_fornitore=code,
        codice_articolo_normalizzato=code.upper() if code else None,
        quantita=Decimal("1"),
        unita_originale=unit,
        unita_normalizzata="pz",
        prezzo_unitario=Decimal(total),
        totale_riga=Decimal(total),
        confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    return row


def _alias(db, product, description, **kwargs):
    alias = ProductAlias(
        product_id=product.id,
        descrizione=description,
        normalized=normalize_text(description),
        scope=kwargs.pop("scope", "global"),
        status=kwargs.pop("status", "confirmed"),
        confirmed=kwargs.pop("confirmed", True),
        method=kwargs.pop("method", "human"),
        **kwargs,
    )
    db.add(alias)
    db.flush()
    return alias


def _match(db, row):
    return db.scalar(
        select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
    )


def _evidence(match):
    return json.loads(match.evidence_json or "{}")


def test_extract_attributes_normalizes_content_flavor_pack_and_ean():
    attrs = extract_attributes(
        "Succo inventato fragola 20 cl x 12",
        brand="Marca Test",
        product_code="4006381333931",
    )
    assert attrs.brand == "marca test"
    assert attrs.flavors == ("fragola",)
    assert attrs.content_quantity == Decimal("200")
    assert attrs.content_unit == "ml"
    assert attrs.pack_count == 12
    assert attrs.ean == "4006381333931"


def test_off_generates_nothing_and_shadow_auto_high_does_not_fill_product_id(db):
    supplier = _supplier(db)
    product = _product(
        db,
        "Succo Marca Test fragola 200 ml x 1",
        marca="Marca Test",
        categoria="Bevande",
        sottocategoria="Succhi",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=1,
        unita_vendita="PZ",
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    db.commit()

    off = rebuild_product_candidates(db)
    assert off["skipped"] is True
    assert db.scalar(select(func.count()).select_from(InvoiceRowMatch)) == 0
    assert db.scalar(select(func.count()).select_from(ProductReviewItem)) == 0

    set_product_identity_mode(db, "shadow")
    db.commit()
    report = rebuild_product_candidates(db)
    db.refresh(row)
    match = _match(db, row)
    assert report["candidates"] == {"auto_high": 1}
    assert row.product_id is None
    assert match.status == "suggested"  # proposta shadow, non applicazione
    assert match.product_id == product.id
    assert match.algorithm_version == ALGORITHM_VERSION
    evidence = _evidence(match)
    assert evidence["band"] == "auto_high"
    assert evidence["applied"] is False
    assert evidence["explanations"]
    item = db.scalar(select(ProductReviewItem))
    assert item.candidate_product_id == product.id
    assert item.confidence_band == "high"
    assert item.impact_rows == 1

    # Idempotenza: nessun churn di versioni su match/caso/alias suggerito.
    versions = (
        match.version,
        item.version,
        db.scalar(
            select(ProductAlias.version).where(ProductAlias.method == "matcher")
        ),
    )
    second = rebuild_product_candidates(db)
    db.refresh(match)
    db.refresh(item)
    assert second["row_matches_created_or_updated"] == 0
    assert second["review_items_created_or_updated"] == 0
    assert (
        match.version,
        item.version,
        db.scalar(
            select(ProductAlias.version).where(ProductAlias.method == "matcher")
        ),
    ) == versions


def test_on_applies_auto_high_with_provenance_and_shadow_rollback(db):
    supplier = _supplier(db)
    product = _product(
        db,
        "Succo Marca Test fragola 200 ml x 1",
        marca="Marca Test",
        categoria="Bevande",
        sottocategoria="Succhi",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=1,
        unita_vendita="PZ",
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    set_product_identity_mode(db, "on")
    db.commit()

    report = rebuild_product_candidates(db)
    db.refresh(row)
    match = _match(db, row)
    assert report["product_ids_filled"] == 1
    assert row.product_id == product.id
    assert match.status == "auto_high"
    assert _evidence(match)["filled_by"] == "product_identity_v1"
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 1

    set_product_identity_mode(db, "shadow")
    db.commit()
    import_legacy_product_identity(db)  # rollback tracciato esistente
    rebuild_product_candidates(db)
    db.refresh(row)
    db.refresh(match)
    assert row.product_id is None
    assert match.status == "suggested"
    assert _evidence(match)["band"] == "auto_high"


def test_flavor_content_pack_and_brand_differences_are_variants_not_same(db):
    supplier = _supplier(db)
    _product(
        db,
        "Marmellata Marca Test albicocca 650 g",
        marca="Marca Test",
        gusto="albicocca",
        contenuto_quantita=Decimal("650"),
        contenuto_unita="g",
    )
    _product(
        db,
        "Succo Marca Test fragola 200 ml x 12",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=12,
    )
    _product(
        db,
        "Succo Altra Marca fragola 200 ml",
        marca="Altra Marca",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    rows = [
        _row(db, supplier, "Marmellata Marca Test fragola 650 g"),
        _row(db, supplier, "Marmellata Marca Test albicocca 25 g"),
        _row(db, supplier, "Succo Marca Test fragola 200 ml x 24"),
        _row(db, supplier, "Succo Marca Test fragola 200 ml"),
    ]
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    for row in rows[:3]:
        db.refresh(row)
        match = _match(db, row)
        assert row.product_id is None
        assert match.status in {"suggested", "conflict", "unmatched"}
        assert _evidence(match)["band"] in {"variant_candidate", "conflict"}
        assert _evidence(match)["hard_conflicts"]
    # Confezione assente nella sorgente: solo suggerimento, mai automatismo.
    db.refresh(rows[3])
    assert rows[3].product_id is None
    assert _evidence(_match(db, rows[3]))["band"] in {
        "suggested_medium", "variant_candidate", "conflict"
    }


def test_supplier_code_confirmed_shadow_and_divergent_attributes_conflict(db):
    supplier = _supplier(db)
    other = _supplier(db, "Altro Fornitore Inventato")
    product = _product(
        db,
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    _alias(
        db,
        product,
        "Succo Marca Test fragola 200 ml",
        scope="supplier",
        supplier_id=supplier.id,
        supplier_code="ABC-1",
        supplier_code_normalized="ABC-1",
    )
    same = _row(db, supplier, "Bevanda test fragola 200 ml", code="ABC-1")
    divergent = _row(db, supplier, "Bevanda test albicocca 500 ml", code="ABC-1")
    other_supplier = _row(db, other, "Bevanda test fragola 200 ml", code="ABC-1")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)

    assert _evidence(_match(db, same))["band"] == "confirmed"
    assert _match(db, same).status == "suggested"
    assert same.product_id is None
    assert _evidence(_match(db, divergent))["band"] == "conflict"
    assert _match(db, divergent).status == "conflict"
    # Stesso codice, altro fornitore: non è prova sufficiente.
    assert _evidence(_match(db, other_supplier))["band"] != "confirmed"
    assert "codice_altro_fornitore_non_prova" in _evidence(
        _match(db, other_supplier)
    )["conflicts"]


def test_rejected_expired_and_supplier_scoped_aliases_are_preserved(db):
    supplier = _supplier(db)
    other = _supplier(db, "Altro Fornitore Inventato")
    rejected_product = _product(db, "Succo rifiutato fragola 200 ml")
    _alias(
        db,
        rejected_product,
        "Succo rifiutato fragola 200 ml",
        status="rejected",
        confirmed=False,
    )
    expired_product = _product(db, "Succo scaduto fragola 200 ml")
    _alias(
        db,
        expired_product,
        "Succo scaduto fragola 200 ml",
        valid_to=date(2025, 12, 31),  # scaduto prima della fattura 2026-01-10
    )
    scoped_product = _product(db, "Succo ambito fragola 200 ml")
    _alias(
        db,
        scoped_product,
        "Succo ambito fragola 200 ml",
        scope="supplier",
        supplier_id=supplier.id,
    )
    rows = [
        _row(db, supplier, "Succo rifiutato fragola 200 ml"),
        _row(db, supplier, "Succo scaduto fragola 200 ml"),
        _row(db, supplier, "Succo ambito fragola 200 ml"),
        _row(db, other, "Succo ambito fragola 200 ml"),
    ]
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)

    assert _match(db, rows[0]).status == "unmatched"
    assert _match(db, rows[0]).product_id is None
    assert _evidence(_match(db, rows[1]))["band"] != "confirmed"
    assert rows[1].product_id is None
    assert _evidence(_match(db, rows[2]))["band"] == "confirmed"
    assert rows[2].product_id == scoped_product.id
    assert _evidence(_match(db, rows[3]))["band"] != "confirmed"
    assert rows[3].product_id is None


def test_missing_attributes_and_close_second_candidate_block_auto_high(db):
    supplier = _supplier(db)
    _product(
        db,
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    missing = _row(db, supplier, "Succo Marca Test 200 ml")
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    assert missing.product_id is None
    assert _evidence(_match(db, missing))["band"] in {
        "suggested_high", "suggested_medium", "suggested_low"
    }
    assert "gusto" in _evidence(_match(db, missing))["missing_attributes"]

    # Due prodotti quasi identici: margine insufficiente, niente automatismo.
    _product(
        db,
        "Bevanda Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    _product(
        db,
        "Bevanda Marca Test fragola 200 ml speciale",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    ambiguous = _row(db, supplier, "Bevanda Marca Test fragola 200 ml")
    db.commit()
    rebuild_product_candidates(db, row_ids=[ambiguous.id])
    evidence = _evidence(_match(db, ambiguous))
    assert ambiguous.product_id is None
    assert evidence["band"] != "auto_high"
    assert evidence["second_product_id"] is not None
    assert Decimal(evidence["margin"]) < Decimal("0.08")


def test_existing_human_decision_and_product_id_are_not_overwritten(db):
    supplier = _supplier(db)
    candidate = _product(db, "Succo Marca Test fragola 200 ml", marca="Marca Test")
    chosen = _product(db, "Prodotto scelto a mano")
    row = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml",
        product_id=chosen.id,
    )
    db.add(
        InvoiceRowMatch(
            invoice_row_id=row.id,
            product_id=chosen.id,
            status="confirmed",
            method="human",
            decided_by="utente-test",
            evidence_json=json.dumps({"source": "human"}),
        )
    )
    rejected_row = _row(db, supplier, "Succo Marca Test fragola 200 ml")
    db.add(
        InvoiceRowMatch(
            invoice_row_id=rejected_row.id,
            product_id=None,
            status="rejected",
            method="human",
            decided_by="utente-test",
            evidence_json=json.dumps({"source": "human"}),
        )
    )
    set_product_identity_mode(db, "on")
    db.commit()
    report = rebuild_product_candidates(db)
    db.refresh(row)
    assert report["protected_rows"] == 2
    assert row.product_id == chosen.id
    assert _match(db, row).method == "human"
    assert _match(db, rejected_row).status == "rejected"
    assert candidate.id != row.product_id


def test_create_invoice_shadow_generates_candidate_without_product_id(db):
    supplier = _supplier(db)
    _product(
        db,
        "Succo Marca Test fragola 200 ml x 1",
        marca="Marca Test",
        categoria="Bevande",
        sottocategoria="Succhi",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=1,
        unita_vendita="PZ",
    )
    set_product_identity_mode(db, "shadow")
    db.commit()
    invoice = create_invoice(
        db,
        InvoiceIn(
            supplier_id=supplier.id,
            numero="TEST-SHADOW",
            data=date(2026, 1, 10),
            imponibile=Decimal("20"),
            iva=Decimal("0"),
            totale=Decimal("20"),
            rows=[
                {
                    "descrizione_originale": "Succo Marca Test fragola 200 ml x 1",
                    "quantita": Decimal("1"),
                    "unita_originale": "PZ",
                    "prezzo_unitario": Decimal("20"),
                    "totale_riga": Decimal("20"),
                }
            ],
        ),
    )
    row = db.scalar(select(InvoiceRow).where(InvoiceRow.invoice_id == invoice.id))
    assert row.product_id is None
    assert _match(db, row).status == "suggested"
    assert _evidence(_match(db, row))["band"] == "auto_high"


def test_review_api_and_diagnostics(db, client):
    supplier = _supplier(db)
    _product(
        db,
        "Succo Marca Test fragola 200 ml x 1",
        marca="Marca Test",
        categoria="Bevande",
        sottocategoria="Succhi",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=1,
        unita_vendita="PZ",
    )
    _row(db, supplier, "Succo Marca Test fragola 200 ml x 1", total="50.00")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)

    summary = client.get("/api/eye/product-identity/summary")
    assert summary.status_code == 200
    assert summary.json()["matcher"]["mode"] == "shadow"
    assert summary.json()["matcher"]["review_items"]["open_impact_rows"] == 1
    assert summary.json()["decisions_enabled"] is True

    queue = client.get(
        "/api/eye/product-identity/review-queue",
        params={"limit": 10, "offset": 0, "confidence_band": "high"},
    )
    assert queue.status_code == 200
    payload = queue.json()
    assert payload["total"] == 1
    assert payload["items"][0]["explanations"]
    case_id = payload["items"][0]["id"]
    detail = client.get(f"/api/eye/product-identity/review-queue/{case_id}")
    assert detail.status_code == 200
    assert detail.json()["examples"][0]["description"] == "Succo Marca Test fragola 200 ml x 1"
    assert client.get("/api/eye/product-identity/review-queue/999999").status_code == 404
    assert client.get(
        "/api/eye/product-identity/review-queue",
        params={"case_type": "non_valido"},
    ).status_code == 422

    report = build_data_quality_report(db)
    assert report["product_identity_matcher"]["review_items"]["total"] == 1
    assert "product_identity_matcher" in data_quality_csv(report)


def test_generic_name_and_incompatible_unit_never_auto_high(db):
    supplier = _supplier(db)
    _product(db, "Prodotto generico", unita_vendita="l")
    generic = _row(db, supplier, "Prodotto generico", unit="KG")
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    assert generic.product_id is None
    assert _evidence(_match(db, generic))["band"] != "auto_high"
    assert "nome_generico" in _evidence(_match(db, generic))["conflicts"]


def test_snoozed_review_item_survives_regeneration_and_stale_full_rebuild(db):
    supplier = _supplier(db)
    _product(
        db,
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    item = db.scalar(select(ProductReviewItem))
    item.status = "snoozed"
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(item)
    assert item.status == "snoozed"

    # Se la sorgente non è più eleggibile, un caso aperto diventa stale;
    # quello rimandato resta invece memoria umana.
    item.status = "open"
    match = _match(db, row)
    match.status = "rejected"
    match.method = "human"
    match.decided_by = "utente-test"
    match.algorithm_version = None
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(item)
    assert item.status == "stale"


def test_candidate_generation_is_blocked_and_capped_on_simulated_archive(db):
    supplier = _supplier(db)
    for index in range(300):
        _product(db, f"Prodotto simulato numero {index} fragola 200 ml")
    _row(db, supplier, "Prodotto simulato numero 299 fragola 200 ml")
    set_product_identity_mode(db, "shadow")
    db.commit()
    report = rebuild_product_candidates(db)
    assert report["clusters"] == 1
    assert report["rows_evaluated"] == 1
    assert db.scalar(select(func.count()).select_from(ProductReviewItem)) == 1


def _complete_product(db, name="Succo Marca Test fragola 200 ml x 1", **kwargs):
    values = {
        "marca": "Marca Test",
        "categoria": "Bevande",
        "sottocategoria": "Succhi",
        "gusto": "fragola",
        "contenuto_quantita": Decimal("200"),
        "contenuto_unita": "ml",
        "pezzi_confezione": 1,
        "unita_vendita": "PZ",
    }
    values.update(kwargs)
    return _product(db, name, **values)


def test_preexisting_product_id_and_human_states_survive_on_shadow_rollback(db):
    supplier = _supplier(db)
    candidate = _complete_product(db)
    chosen = _product(db, "Prodotto scelto a mano")
    rows = []
    for index, status in enumerate(
        ["suggested", "conflict", "unmatched", "confirmed", "rejected"]
    ):
        row = _row(
            db,
            supplier,
            "Succo Marca Test fragola 200 ml x 1",
            total=f"{10 + index}.00",
            product_id=candidate.id if index % 2 == 0 else chosen.id,
        )
        db.add(
            InvoiceRowMatch(
                invoice_row_id=row.id,
                product_id=candidate.id if index % 2 == 0 else chosen.id,
                status=status,
                method="human",
                decided_by="utente-test",
                evidence_json=json.dumps({"source": "human"}),
            )
        )
        rows.append(row)
    set_product_identity_mode(db, "on")
    db.commit()
    report = rebuild_product_candidates(db)
    assert report["protected_rows"] == len(rows)
    assert report["product_ids_filled"] == 0
    for index, row in enumerate(rows):
        db.refresh(row)
        assert row.product_id == (candidate.id if index % 2 == 0 else chosen.id)
        assert _match(db, row).method == "human"

    set_product_identity_mode(db, "shadow")
    db.commit()
    import_legacy_product_identity(db)
    rebuild_product_candidates(db)
    for index, row in enumerate(rows):
        db.refresh(row)
        assert row.product_id == (candidate.id if index % 2 == 0 else chosen.id)
        assert _evidence(_match(db, row)).get("filled_product_id") is not True


def test_incremental_rebuild_expands_complete_cluster_and_preserves_full_signature(db):
    supplier = _supplier(db)
    _complete_product(db)
    rows = [
        _row(
            db,
            supplier,
            "Succo Marca Test fragola 200 ml x 1",
            total="10.00",
            invoice_date=date(2026, 1, index + 1),
        )
        for index in range(5)
    ]
    set_product_identity_mode(db, "shadow")
    db.commit()
    full = rebuild_product_candidates(db)
    item = db.scalar(select(ProductReviewItem))
    assert (item.impact_rows, item.impact_spend_eur) == (5, Decimal("50.00"))

    new_row = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml x 1",
        total="7.00",
        invoice_date=date(2026, 2, 1),
    )
    db.commit()
    incremental = rebuild_product_candidates(db, invoice_ids=[new_row.invoice_id])
    db.refresh(item)
    assert incremental["signature_scope"] == "incremental"
    assert incremental["input_signature"] is None
    assert incremental["full_input_signature"] == full["input_signature"]
    assert incremental["rows_evaluated"] == 6
    assert (item.impact_rows, item.impact_spend_eur) == (6, Decimal("57.00"))
    reasons = json.loads(item.reasons_json)
    assert reasons["row_ids_total"] == 6
    assert reasons["row_ids"][0] == new_row.id
    stored = json.loads(db.get(AppSetting, "product_matcher_report").value)
    assert stored["input_signature"] == full["input_signature"]
    assert stored["last_incremental"]["rows_evaluated"] == 6
    assert rows[0].id in reasons["row_ids"]


def test_stale_signature_is_stable_and_detects_relevant_changes(db):
    supplier = _supplier(db)
    other = _supplier(db, "Altro Fornitore Inventato")
    product = _complete_product(db)
    alias = _alias(db, product, "Alias inventato")
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    skipped = rebuild_product_candidates_if_stale(db)
    assert skipped["skipped"] is True
    assert skipped["stale_check"] == "unchanged"

    baseline = _input_signature(db, mode="shadow")
    mutations = [
        lambda: setattr(row, "descrizione_originale", "Descrizione cambiata"),
        lambda: setattr(row, "codice_articolo_fornitore", "NUOVO"),
        lambda: setattr(row, "totale_riga", Decimal("99.00")),
        lambda: setattr(row, "product_id", product.id),
        lambda: setattr(product, "gusto", "albicocca"),
        lambda: setattr(alias, "status", "rejected"),
        lambda: setattr(alias, "valid_to", date(2025, 1, 1)),
    ]
    for mutate in mutations:
        mutate()
        db.flush()
        assert _input_signature(db, mode="shadow") != baseline
        db.rollback()

    invoice = db.get(Invoice, row.invoice_id)
    invoice.data = date(2026, 3, 1)
    db.flush()
    assert _input_signature(db, mode="shadow") != baseline
    db.rollback()
    invoice = db.get(Invoice, row.invoice_id)
    invoice.supplier_id = other.id
    db.flush()
    assert _input_signature(db, mode="shadow") != baseline
    db.rollback()

    db.add(InvoiceRowPolicy(row_id=row.id, analysis_status="excluded"))
    db.flush()
    assert _input_signature(db, mode="shadow") != baseline
    db.rollback()

    hotel = Hotel(code="TEST", name="Hotel Inventato")
    db.add(hotel)
    db.flush()
    db.add(
        InvoiceMeta(
            invoice_id=row.invoice_id,
            hotel_id=hotel.id,
            sync_uuid="00000000-0000-4000-8000-000000000001",
        )
    )
    db.flush()
    assert _input_signature(db, mode="shadow") != baseline
    db.rollback()

    other_product = _product(db, "Altro prodotto inventato")
    db.add(
        ProductRelationship(
            source_product_id=product.id,
            target_product_id=other_product.id,
            relation_type="not_same",
            status="confirmed",
            method="human",
        )
    )
    db.flush()
    assert _input_signature(db, mode="shadow") != baseline
    db.rollback()


def test_alias_validity_uses_invoice_dates_and_partial_cluster_conflicts(db):
    supplier = _supplier(db)
    future_product = _product(db, "Succo futuro fragola 200 ml")
    _alias(
        db,
        future_product,
        "Succo futuro fragola 200 ml",
        scope="supplier",
        supplier_id=supplier.id,
        valid_from=date(2026, 6, 1),
    )
    historical_product = _product(db, "Succo storico fragola 200 ml")
    _alias(
        db,
        historical_product,
        "Succo storico fragola 200 ml",
        scope="supplier",
        supplier_id=supplier.id,
        valid_from=date(2025, 1, 1),
        valid_to=date(2026, 1, 31),
    )
    partial_product = _product(db, "Succo parziale fragola 200 ml")
    _alias(
        db,
        partial_product,
        "Succo parziale fragola 200 ml",
        scope="supplier",
        supplier_id=supplier.id,
        valid_from=date(2026, 6, 1),
    )
    future = _row(db, supplier, "Succo futuro fragola 200 ml")
    historical = _row(db, supplier, "Succo storico fragola 200 ml")
    partial_rows = [
        _row(
            db,
            supplier,
            "Succo parziale fragola 200 ml",
            total="11.00",
            invoice_date=date(2026, 1, 10),
        ),
        _row(
            db,
            supplier,
            "Succo parziale fragola 200 ml",
            total="12.00",
            invoice_date=date(2026, 7, 10),
        ),
    ]
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    assert _evidence(_match(db, future))["band"] != "confirmed"
    assert future.product_id is None
    assert _evidence(_match(db, historical))["band"] == "confirmed"
    assert historical.product_id == historical_product.id
    for row in partial_rows:
        db.refresh(row)
        assert row.product_id is None
        evidence = _evidence(_match(db, row))
        assert evidence["band"] == "conflict"
        assert "alias_validita_parziale" in evidence["hard_conflicts"]


def test_confirmed_supplier_code_with_divergent_description_is_conflict(db):
    supplier = _supplier(db)
    product = _complete_product(db)
    _alias(
        db,
        product,
        "Succo Marca Test fragola 200 ml x 1",
        scope="supplier",
        supplier_id=supplier.id,
        supplier_code="ABC1",
        supplier_code_normalized="ABC1",
    )
    row = _row(
        db,
        supplier,
        "Detersivo pavimenti professionale",
        code="ABC1",
    )
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(row)
    evidence = _evidence(_match(db, row))
    assert row.product_id is None
    assert evidence["band"] == "conflict"
    assert "codice_descrizione_divergente" in evidence["hard_conflicts"]


def test_snoozed_or_resolved_case_survives_case_type_change(db):
    supplier = _supplier(db)
    _complete_product(db)
    _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    item = db.scalar(select(ProductReviewItem))
    item.status = "snoozed"
    item.case_type = "missing_attributes"
    item.fingerprint = "f" * 64
    item.algorithm_version = "matcher-v1"
    db.commit()
    rebuild_product_candidates(db)
    items = db.scalars(select(ProductReviewItem)).all()
    assert len(items) == 1
    assert items[0].status == "snoozed"

    items[0].status = "resolved"
    items[0].case_type = "code_conflict"
    db.commit()
    rebuild_product_candidates(db)
    items = db.scalars(select(ProductReviewItem)).all()
    assert len(items) == 1
    assert items[0].status == "resolved"


def test_auto_high_requires_complete_attributes_and_exact_sale_unit(db):
    supplier = _supplier(db)
    _product(
        db,
        "Prodotto EAN inventato 200 ml",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        codice="4006381333931",
    )
    ean_row = _row(db, supplier, "Prodotto EAN inventato 200 ml 4006381333931")
    _complete_product(
        db,
        "Succo Marca Test fragola 200 ml x 1 confezione",
        unita_vendita="confezione",
    )
    unit_row = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml x 1 confezione",
        unit="PZ",
    )
    _complete_product(db, "Bevanda Marca Test fragola 200 ml x 1")
    discriminant_row = _row(
        db,
        supplier,
        "Bevanda Marca Test fragola 200 ml x 1 speciale",
    )
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    for row in (ean_row, unit_row, discriminant_row):
        db.refresh(row)
        assert row.product_id is None
        assert _evidence(_match(db, row))["band"] != "auto_high"
    assert "unita_vendita_incompatibile" in _evidence(_match(db, unit_row))[
        "hard_conflicts"
    ]
    assert "discriminanti" in _evidence(_match(db, discriminant_row))[
        "missing_attributes"
    ]


def test_not_same_and_stale_suggested_alias_and_applied_review_item(db):
    supplier = _supplier(db)
    first = _complete_product(db)
    second = _complete_product(db, "Succo Marca Test fragola 200 ml x 1 bis")
    db.add(
        ProductRelationship(
            source_product_id=first.id,
            target_product_id=second.id,
            relation_type="not_same",
            status="confirmed",
            method="human",
        )
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    evidence = _evidence(_match(db, row))
    assert evidence["band"] == "conflict"
    assert "relazione_not_same" in evidence["hard_conflicts"]

    # Alias matcher suggerito: se il candidato diventa variante/conflitto,
    # l'alias non resta attivo come proposta.
    db.delete(db.scalar(select(ProductRelationship)))
    second.nome_canonico = "Prodotto completamente diverso"
    second.nome_normalizzato = normalize_text(second.nome_canonico)
    db.commit()
    rebuild_product_candidates(db)
    matcher_alias = db.scalar(
        select(ProductAlias).where(ProductAlias.method == "matcher")
    )
    assert matcher_alias is not None
    assert matcher_alias.status == "suggested"
    first.gusto = "albicocca"
    first.nome_canonico = "Succo Marca Test albicocca 200 ml x 1"
    first.nome_normalizzato = normalize_text(first.nome_canonico)
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(matcher_alias)
    assert matcher_alias.status == "superseded"
    assert _evidence(_match(db, row))["band"] in {"conflict", "variant_candidate"}

    # Caso applicato in on: non è aperto; in shadow si riapre.
    first.gusto = "fragola"
    first.nome_canonico = "Succo Marca Test fragola 200 ml x 1"
    first.nome_normalizzato = normalize_text(first.nome_canonico)
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    item = db.scalar(
        select(ProductReviewItem).where(
            ProductReviewItem.candidate_product_id == first.id
        )
    )
    assert item.status == "applied"
    set_product_identity_mode(db, "shadow")
    db.commit()
    import_legacy_product_identity(db)
    rebuild_product_candidates(db)
    db.refresh(item)
    assert item.status == "open"


def test_candidate_cap_is_declared_and_blocks_auto_high(db):
    supplier = _supplier(db)
    for _index in range(60):
        _complete_product(db)
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    set_product_identity_mode(db, "on")
    db.commit()
    report = rebuild_product_candidates(db)
    evidence = _evidence(_match(db, row))
    assert report["candidates_truncated_clusters"] >= 1
    assert evidence["candidates_truncated"] is True
    assert evidence["band"] != "auto_high"
    assert row.product_id is None


def test_simulated_large_archive_performance_is_bounded(db):
    supplier = _supplier(db)
    product_count = 2000
    cluster_count = 200
    db.execute(
        insert(Product),
        [
            {
                "id": index + 1,
                "uuid": f"00000000-0000-4000-8000-{index + 1:012d}",
                "nome_canonico": f"Prodotto inventato {index} fragola 200 ml",
                "nome_normalizzato": normalize_text(
                    f"Prodotto inventato {index} fragola 200 ml"
                ),
                "marca": "Marca Test",
                "gusto": "fragola",
                "contenuto_quantita": Decimal("200"),
                "contenuto_unita": "ml",
                "status": "active",
                "identity_state": "confirmed",
                "source": "manual",
                "version": 1,
            }
            for index in range(product_count)
        ],
    )
    db.execute(
        insert(Invoice),
        [
            {
                "id": index + 1,
                "supplier_id": supplier.id,
                "numero": f"PERF-{index}",
                "data": date(2026, 1, 10),
                "imponibile": Decimal("10"),
                "iva": Decimal("0"),
                "totale": Decimal("10"),
            }
            for index in range(cluster_count)
        ],
    )
    db.execute(
        insert(InvoiceRow),
        [
            {
                "id": index + 1,
                "invoice_id": index + 1,
                "descrizione_originale": f"Prodotto inventato {index} fragola 200 ml",
                "descrizione_normalizzata": normalize_text(
                    f"Prodotto inventato {index} fragola 200 ml"
                ),
                "quantita": Decimal("1"),
                "unita_originale": "PZ",
                "unita_normalizzata": "pz",
                "prezzo_unitario": Decimal("10"),
                "totale_riga": Decimal("10"),
                "confidence": Decimal("1"),
            }
            for index in range(cluster_count)
        ],
    )
    set_product_identity_mode(db, "shadow")
    db.commit()

    started = time.perf_counter()
    report = rebuild_product_candidates(db)
    full_elapsed = time.perf_counter() - started
    assert report["clusters"] == cluster_count
    # Soglia larga anti-regressione quadratica, non benchmark fragile.
    assert full_elapsed < 10
    # Ranking: l'esatto vince sul quasi uguale con id minore anche con
    # score cappato uguale; la seconda full diretta non crea churn.
    matches = db.scalars(
        select(InvoiceRowMatch).order_by(InvoiceRowMatch.invoice_row_id)
    ).all()
    assert [match.product_id for match in matches] == list(
        range(1, cluster_count + 1)
    )
    versions = (
        [match.version for match in matches],
        [
            item.version
            for item in db.scalars(
                select(ProductReviewItem).order_by(ProductReviewItem.id)
            ).all()
        ],
        [
            alias.version
            for alias in db.scalars(
                select(ProductAlias)
                .where(ProductAlias.method == "matcher")
                .order_by(ProductAlias.id)
            ).all()
        ],
    )
    rebuild_product_candidates(db)
    db.expire_all()
    assert versions == (
        [
            match.version
            for match in db.scalars(
                select(InvoiceRowMatch).order_by(InvoiceRowMatch.invoice_row_id)
            ).all()
        ],
        [
            item.version
            for item in db.scalars(
                select(ProductReviewItem).order_by(ProductReviewItem.id)
            ).all()
        ],
        [
            alias.version
            for alias in db.scalars(
                select(ProductAlias)
                .where(ProductAlias.method == "matcher")
                .order_by(ProductAlias.id)
            ).all()
        ],
    )

    new_row = _row(
        db,
        supplier,
        "Prodotto inventato 0 fragola 200 ml",
        total="7.00",
        invoice_date=date(2026, 2, 1),
    )
    db.commit()
    started = time.perf_counter()
    incremental = rebuild_product_candidates(db, invoice_ids=[new_row.invoice_id])
    incremental_elapsed = time.perf_counter() - started
    assert incremental["rows_evaluated"] == 2
    assert incremental_elapsed < 2


def test_truncated_candidates_block_confirmed_alias_and_code(db):
    supplier = _supplier(db)
    exact_products = [_complete_product(db) for _ in range(51)]
    _alias(db, exact_products[0], "Succo Marca Test fragola 200 ml x 1")
    _alias(db, exact_products[-1], "Succo Marca Test fragola 200 ml x 1")
    exact_row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")

    code_products = [
        _product(db, f"Detersivo inventato {index} professionale")
        for index in range(51)
    ]
    for index, product in enumerate(code_products):
        confirmed = index in {0, len(code_products) - 1}
        _alias(
            db,
            product,
            product.nome_canonico,
            scope="supplier",
            supplier_id=supplier.id,
            supplier_code="ABC1",
            supplier_code_normalized="ABC1",
            status="confirmed" if confirmed else "suggested",
            confirmed=confirmed,
        )
    code_row = _row(
        db,
        supplier,
        code_products[0].nome_canonico,
        code="ABC1",
    )
    set_product_identity_mode(db, "on")
    db.commit()
    report = rebuild_product_candidates(db)
    assert report["candidates_truncated_clusters"] == 2
    for row in (exact_row, code_row):
        db.refresh(row)
        evidence = _evidence(_match(db, row))
        assert row.product_id is None
        assert evidence["band"] == "conflict"
        assert evidence["candidates_truncated"] is True
        assert "candidati_troncati" in evidence["hard_conflicts"]


def test_ranking_confirmed_and_exact_beat_capped_near_equal(db):
    supplier = _supplier(db)
    near = _product(
        db,
        "Prodotto inventato 0 fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    exact = _product(
        db,
        "Prodotto inventato 1 fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    exact_row = _row(db, supplier, "Prodotto inventato 1 fragola 200 ml")

    exact_complete = _complete_product(db)
    confirmed = _complete_product(
        db, "Succo Marca Test fragola 200 ml x 1 bis"
    )
    _alias(db, confirmed, "Succo Marca Test fragola 200 ml x 1")
    confirmed_row = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml x 1",
        total="21.00",
    )
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    assert _match(db, exact_row).product_id == exact.id
    assert _match(db, exact_row).product_id != near.id
    db.refresh(confirmed_row)
    assert confirmed_row.product_id == confirmed.id
    assert confirmed_row.product_id != exact_complete.id
    assert _evidence(_match(db, confirmed_row))["band"] == "confirmed"
    assert "filled_now" not in _evidence(_match(db, confirmed_row))


def test_extra_semantic_tokens_block_auto_high(db):
    supplier = _supplier(db)
    _complete_product(db)
    rows = []
    for index, word in enumerate(
        [
            "decaffeinato",
            "surgelato",
            "affumicato",
            "piccante",
            "stagionato",
            "congelato",
            "aromatizzato",
            "dolce",
        ]
    ):
        rows.append(
            _row(
                db,
                supplier,
                f"Succo Marca Test fragola {word} 200 ml x 1",
                total=f"{30 + index}.00",
            )
        )
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    for row in rows:
        db.refresh(row)
        evidence = _evidence(_match(db, row))
        assert row.product_id is None
        assert evidence["band"] != "auto_high"
        assert evidence["unmatched_tokens"]
        assert "token_significativi_diversi" in evidence["conflicts"]


def test_incremental_legacy_normalization_stale_and_duplicate_cases(db):
    supplier = _supplier(db)
    product = _complete_product(db)
    rows = [
        _row(
            db,
            supplier,
            "Succo Marca Test fragola 200 ml x 1",
            total="10.00",
            invoice_date=date(2026, 1, index + 1),
        )
        for index in range(5)
    ]
    for index, row in enumerate(rows):
        row.descrizione_normalizzata = "" if index < 3 else "versione vecchia"
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    item = db.scalar(select(ProductReviewItem))
    assert (item.impact_rows, item.impact_spend_eur) == (5, Decimal("50.00"))

    new_row = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml x 1",
        total="7.00",
        invoice_date=date(2026, 2, 1),
    )
    db.commit()
    incremental = rebuild_product_candidates(db, invoice_ids=[new_row.invoice_id])
    db.refresh(item)
    assert incremental["rows_evaluated"] == 6
    assert (item.impact_rows, item.impact_spend_eur) == (6, Decimal("57.00"))

    # Duplicato open accanto a un caso snoozed: viene riconciliato stale.
    item.status = "snoozed"
    duplicate = ProductReviewItem(
        fingerprint="d" * 64,
        case_type=item.case_type,
        source_key=item.source_key,
        supplier_id=item.supplier_id,
        candidate_product_id=item.candidate_product_id,
        status="open",
        impact_rows=999,
        impact_spend_eur=Decimal("999.00"),
        algorithm_version=ALGORITHM_VERSION,
    )
    db.add(duplicate)
    db.commit()
    another = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml x 1",
        total="8.00",
        invoice_date=date(2026, 2, 2),
    )
    db.commit()
    rebuild_product_candidates(db, invoice_ids=[another.invoice_id])
    db.refresh(item)
    db.refresh(duplicate)
    assert item.status == "snoozed"
    assert duplicate.status == "stale"

    # Candidato sparito: anche l'incrementale chiude il vecchio caso.
    item.status = "open"
    product.status = "inactive"
    db.commit()
    last = _row(
        db,
        supplier,
        "Succo Marca Test fragola 200 ml x 1",
        total="9.00",
        invoice_date=date(2026, 2, 3),
    )
    db.commit()
    rebuild_product_candidates(db, invoice_ids=[last.invoice_id])
    db.refresh(item)
    assert item.status == "stale"
    assert _evidence(_match(db, last))["band"] == "unmatched"


def test_not_same_beyond_second_candidate_and_legacy_row_ids_api(db, client):
    supplier = _supplier(db)
    top = _complete_product(db)
    _complete_product(db, "Succo Marca Test fragola 200 ml x 1 bis")
    third = _complete_product(db, "Succo Marca Test fragola 200 ml x 1 tris")
    db.add(
        ProductRelationship(
            source_product_id=top.id,
            target_product_id=third.id,
            relation_type="not_same",
            status="confirmed",
            method="human",
        )
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml x 1")
    set_product_identity_mode(db, "on")
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(row)
    evidence = _evidence(_match(db, row))
    assert row.product_id is None
    assert evidence["band"] == "conflict"
    assert "relazione_not_same" in evidence["hard_conflicts"]

    item = db.scalar(select(ProductReviewItem))
    reasons = json.loads(item.reasons_json)
    reasons["row_ids"] = ["non-numerico", None, row.id, {"id": row.id}, True]
    item.reasons_json = json.dumps(reasons)
    db.commit()
    detail = client.get(f"/api/eye/product-identity/review-queue/{item.id}")
    assert detail.status_code == 200
    assert [example["row_id"] for example in detail.json()["examples"]] == [row.id]


def test_import_during_full_rebuild_is_queued_not_blocked(db, monkeypatch):
    import threading

    from app import product_matching
    from app.database import SessionLocal

    supplier = _supplier(db)
    _complete_product(db)
    set_product_identity_mode(db, "shadow")
    db.commit()

    entered = threading.Event()
    release = threading.Event()

    original_locked = product_matching._rebuild_product_candidates_locked

    def fake_full(_db, **kwargs):
        if kwargs.get("invoice_ids") is not None:
            return original_locked(_db, **kwargs)
        entered.set()
        assert release.wait(timeout=10)
        return {"full": True, "queued": False}

    monkeypatch.setattr(
        product_matching, "_rebuild_product_candidates_locked", fake_full
    )
    full_db = SessionLocal()
    thread = threading.Thread(
        target=lambda: product_matching.rebuild_product_candidates(full_db),
        daemon=True,
    )
    thread.start()
    try:
        assert entered.wait(timeout=5)
        started = time.perf_counter()
        invoice = create_invoice(
            db,
            InvoiceIn(
                supplier_id=supplier.id,
                numero="TEST-QUEUED",
                data=date(2026, 1, 10),
                imponibile=Decimal("20"),
                iva=Decimal("0"),
                totale=Decimal("20"),
                rows=[
                    {
                        "descrizione_originale": "Succo Marca Test fragola 200 ml x 1",
                        "quantita": Decimal("1"),
                        "unita_originale": "PZ",
                        "prezzo_unitario": Decimal("20"),
                        "totale_riga": Decimal("20"),
                    }
                ],
            ),
        )
        elapsed = time.perf_counter() - started
        assert elapsed < 2
        row = db.scalar(
            select(InvoiceRow).where(InvoiceRow.invoice_id == invoice.id)
        )
        assert _match(db, row) is None
    finally:
        release.set()
        thread.join(timeout=5)
        full_db.close()

    # Il worker drena la coda dopo il full e genera il candidato.
    deadline = time.perf_counter() + 5
    match = None
    while time.perf_counter() < deadline:
        db.expire_all()
        match = _match(db, row)
        if match is not None:
            break
        time.sleep(0.05)
    assert match is not None
    assert _evidence(match)["band"] == "auto_high"


def test_snooze_updates_impact_transfers_candidate_and_expires(db):
    from datetime import datetime, timedelta

    supplier = _supplier(db)
    candidate = _complete_product(db)
    _row(db, supplier, "Succo Marca Test fragola 200 ml x 1", total="20.00")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    item = db.scalar(select(ProductReviewItem))
    until = datetime.now() + timedelta(days=30)
    item.status = "snoozed"
    item.snoozed_until = until
    db.commit()
    _row(
        db, supplier, "Succo Marca Test fragola 200 ml x 1",
        total="7.00", invoice_date=date(2026, 2, 1),
    )
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(item)
    assert item.status == "snoozed"
    assert item.snoozed_until == until
    assert item.impact_rows == 2
    assert item.impact_spend_eur == Decimal("27.00")

    candidate.status = "inactive"
    replacement = _complete_product(db)
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(item)
    assert item.candidate_product_id == replacement.id
    assert item.status == "snoozed"
    assert item.snoozed_until == until
    assert db.scalars(
        select(ProductReviewItem).where(ProductReviewItem.status == "open")
    ).all() == []

    item.snoozed_until = datetime.now() - timedelta(minutes=1)
    db.commit()
    rebuild_product_candidates(db)
    db.refresh(item)
    assert item.status == "open"
    assert item.snoozed_until is None


def test_matcher_alias_keeps_normalized_beyond_300_chars(db):
    supplier = _supplier(db)
    long_name = "Prodotto inventato " + ("parola " * 60) + "fragola 200 ml"
    _complete_product(db, long_name)
    _row(db, supplier, long_name)
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)
    alias = db.scalar(
        select(ProductAlias).where(ProductAlias.method == "matcher")
    )
    assert alias is not None
    assert alias.normalized == normalize_text(long_name)
    assert len(alias.normalized) > 300
