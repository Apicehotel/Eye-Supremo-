import json
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, select

from app.data_quality import build_data_quality_report, data_quality_csv
from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductMatchDecision,
    ProductReviewItem,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_import import import_legacy_product_identity
from app.product_matching import (
    ALGORITHM_VERSION,
    extract_attributes,
    rebuild_product_candidates,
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


def _row(db, supplier, description, *, code=None, total="20.00", product_id=None, unit="PZ"):
    invoice = Invoice(
        supplier_id=supplier.id,
        numero=f"TEST-{supplier.id}-{abs(hash((description, code, total))) % 100000}",
        data=date(2026, 1, 10),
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
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml")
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
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    row = _row(db, supplier, "Succo Marca Test fragola 200 ml")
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
        valid_to=date.today() - timedelta(days=1),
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
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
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
                    "descrizione_originale": "Succo Marca Test fragola 200 ml",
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


def test_read_only_api_and_diagnostics(db, client):
    supplier = _supplier(db)
    _product(
        db,
        "Succo Marca Test fragola 200 ml",
        marca="Marca Test",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
    )
    _row(db, supplier, "Succo Marca Test fragola 200 ml", total="50.00")
    set_product_identity_mode(db, "shadow")
    db.commit()
    rebuild_product_candidates(db)

    summary = client.get("/api/eye/product-identity/summary")
    assert summary.status_code == 200
    assert summary.json()["matcher"]["mode"] == "shadow"
    assert summary.json()["matcher"]["review_items"]["open_impact_rows"] == 1
    assert summary.json()["decisions_enabled"] is False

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
    assert detail.json()["examples"][0]["description"] == "Succo Marca Test fragola 200 ml"
    assert client.get("/api/eye/product-identity/review-queue/999999").status_code == 404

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
