import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import (
    AppSetting,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    Supplier,
)
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_matching import _cluster_key, _row_attributes, rebuild_product_candidates
from app.product_review import ReviewError, apply_decision, create_product, preview_decision, undo_decision


def _supplier(db):
    supplier = Supplier(ragione_sociale="Fornitore Inventato")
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


def _case(db, *, mode="shadow", candidate_name="Succo Marca Test fragola 200 ml"):
    supplier = _supplier(db)
    candidate = _product(
        db,
        candidate_name,
        marca="Marca Test",
        categoria="bevande",
        gusto="fragola",
        contenuto_quantita=Decimal("200"),
        contenuto_unita="ml",
        pezzi_confezione=1,
        unita_vendita="PZ",
    )
    rows = []
    for index, total in enumerate(("30.00", "20.00"), start=1):
        invoice = Invoice(
            supplier_id=supplier.id,
            numero=f"REV-{index}",
            data=date(2026, 1, index),
            imponibile=Decimal(total),
            totale=Decimal(total),
        )
        db.add(invoice)
        db.flush()
        row = InvoiceRow(
            invoice_id=invoice.id,
            descrizione_originale="Succo Marca Test fragola 20 cl",
            descrizione_normalizzata=normalize_text("Succo Marca Test fragola 20 cl"),
            codice_articolo_fornitore="ABC-1",
            codice_articolo_normalizzato="ABC-1",
            quantita=Decimal("1"),
            unita_originale="PZ",
            unita_normalizzata="pz",
            prezzo_unitario=Decimal(total),
            totale_riga=Decimal(total),
            confidence=Decimal("1"),
        )
        db.add(row)
        db.flush()
        rows.append(row)
        db.add(
            InvoiceRowMatch(
                invoice_row_id=row.id,
                product_id=candidate.id,
                status="suggested",
                method="deterministic_text",
                score=Decimal("0.9000"),
                algorithm_version="matcher-v3",
                decided_by="system",
                evidence_json='{"source":"product_matcher"}',
            )
        )
    normalized, attributes = _row_attributes(rows[0])
    source_key = _cluster_key(supplier.id, normalized, attributes)
    alias = ProductAlias(
        product_id=candidate.id,
        supplier_id=supplier.id,
        descrizione=rows[0].descrizione_originale,
        normalized=normalized,
        supplier_code="ABC-1",
        supplier_code_normalized="ABC-1",
        scope="supplier",
        status="suggested",
        confirmed=False,
        method="matcher",
        algorithm_version="matcher-v3",
    )
    db.add(alias)
    item = ProductReviewItem(
        fingerprint=hashlib.sha256(f"{source_key}|{candidate.id}".encode()).hexdigest(),
        case_type="assign_cluster",
        source_key=source_key,
        supplier_id=supplier.id,
        candidate_product_id=candidate.id,
        status="open",
        score=Decimal("0.9000"),
        confidence_band="medium",
        reasons_json=json.dumps(
            {
                "representative_description": rows[0].descrizione_originale,
                "supplier_name": supplier.ragione_sociale,
                "candidate_name": candidate.nome_canonico,
                "row_ids": [row.id for row in rows],
                "source_attributes": attributes.evidence(),
                "candidate_attributes": {"category": "bevande"},
                "explanations": ["Nome e attributi simili."],
            }
        ),
        impact_spend_eur=Decimal("50.00"),
        impact_rows=2,
        impact_suppliers=1,
        priority_score=Decimal("10"),
        algorithm_version="matcher-v3",
    )
    db.add(item)
    set_product_identity_mode(db, mode)
    db.commit()
    return supplier, candidate, rows, alias, item


def _payload(item, action="same", key="review:test-1", **kwargs):
    return {
        "action": action,
        "expected_version": item.version,
        "idempotency_key": key,
        **kwargs,
    }


def test_off_blocks_preview_and_decisions(db):
    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="off")
    with pytest.raises(ReviewError) as preview_error:
        preview_decision(db, item, {"action": "same"})
    assert preview_error.value.code == "identity_mode_off"
    with pytest.raises(ReviewError):
        apply_decision(db, item, _payload(item), actor="sviluppatore")
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 0


def test_shadow_same_preview_idempotency_version_and_undo(db):
    _supplier_obj, candidate, rows, alias, item = _case(db, mode="shadow")
    preview = preview_decision(db, item, {"action": "same"})
    assert preview["affected_rows"] == 2
    assert preview["affected_spend_eur"] == 50.0
    assert preview["changed_rows"] == 2
    assert preview["legacy_groups_will_update"] is False

    with pytest.raises(ReviewError) as version_error:
        apply_decision(
            db,
            item,
            {**_payload(item, key="review:stale"), "expected_version": 99},
            actor="sviluppatore",
        )
    assert version_error.value.code == "version_conflict"
    db.rollback()

    result = apply_decision(db, item, _payload(item), actor="sviluppatore")
    decision_id = result["decision"]["id"]
    assert result["case_status"] == "resolved"
    db.refresh(alias)
    assert alias.status == "confirmed"
    assert alias.method == "human_review"
    for row in rows:
        db.refresh(row)
        match = db.scalar(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
        )
        assert row.product_id is None  # shadow: report/product_id invariati
        assert match.status == "confirmed"
        assert match.product_id == candidate.id
        assert match.decided_by == "sviluppatore"

    replay = apply_decision(db, item, _payload(item), actor="sviluppatore")
    assert replay["idempotent_replay"] is True
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 1

    decision = db.get(ProductMatchDecision, decision_id)
    undo_decision(db, decision, actor="sviluppatore", idempotency_key="undo:test-1")
    db.refresh(item)
    db.refresh(alias)
    assert item.status == "open"
    assert alias.status == "suggested"
    assert alias.method == "matcher"
    for row in rows:
        match = db.scalar(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
        )
        assert match.status == "suggested"
        assert match.method == "deterministic_text"


def test_on_same_fills_rows_and_legacy_groups_then_undo(db):
    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="on")
    db.add(AppSetting(key="product_groups", value=json.dumps([["altro prodotto", "terzo prodotto"]])))
    db.commit()
    preview = preview_decision(db, item, {"action": "same"})
    assert preview["legacy_groups_will_update"] is True
    result = apply_decision(db, item, _payload(item), actor="supremo")
    for row in rows:
        db.refresh(row)
        assert row.product_id == candidate.id
        assert row.descrizione_originale == "Succo Marca Test fragola 20 cl"
    groups = json.loads(db.get(AppSetting, "product_groups").value)
    assert any(
        normalize_text(rows[0].descrizione_originale) in group
        and candidate.nome_normalizzato in group
        for group in groups
    )
    decision = db.get(ProductMatchDecision, result["decision"]["id"])
    undo_decision(db, decision, actor="supremo", idempotency_key="undo:on")
    for row in rows:
        db.refresh(row)
        assert row.product_id is None
    assert json.loads(db.get(AppSetting, "product_groups").value) == [
        ["altro prodotto", "terzo prodotto"]
    ]


def test_variants_creates_distinct_source_product_and_relationship(db):
    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="on")
    preview = preview_decision(db, item, {"action": "variants"})
    assert preview["creates_product"] is True
    result = apply_decision(
        db,
        item,
        _payload(item, action="variants", product={"name": "Succo Marca Test fragola 20 cl variante"}),
        actor="sviluppatore",
    )
    source_id = result["decision"]["product_id"]
    assert source_id != candidate.id
    relationship = db.scalar(select(ProductRelationship))
    assert relationship.relation_type == "variant_of"
    assert relationship.source_product_id == source_id
    assert relationship.target_product_id == candidate.id
    assert relationship.status == "confirmed"
    for row in rows:
        db.refresh(row)
        assert row.product_id == source_id

    decision = db.get(ProductMatchDecision, result["decision"]["id"])
    undo_decision(db, decision, actor="sviluppatore", idempotency_key="undo:variants")
    source = db.get(Product, source_id)
    db.refresh(relationship)
    assert source.status == "archived"
    assert relationship.status == "superseded"
    for row in rows:
        db.refresh(row)
        assert row.product_id is None


def test_different_rejected_alias_prevents_reproposal(db):
    _supplier_obj, candidate, rows, alias, item = _case(db, mode="shadow")
    apply_decision(
        db, item, _payload(item, action="different"), actor="sviluppatore"
    )
    db.refresh(alias)
    db.refresh(item)
    assert alias.status == "rejected"
    assert item.status == "resolved"
    for row in rows:
        match = db.scalar(
            select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
        )
        assert match.status == "rejected"
        assert match.product_id is None
    rebuild_product_candidates(db)
    open_same = db.scalars(
        select(ProductReviewItem).where(
            ProductReviewItem.candidate_product_id == candidate.id,
            ProductReviewItem.status == "open",
        )
    ).all()
    assert open_same == []


def test_snooze_expiry_assign_create_and_api_roles(db, client):
    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="shadow")
    apply_decision(
        db,
        item,
        _payload(item, action="snooze", snooze_days=7),
        actor="sviluppatore",
    )
    response = client.get("/api/eye/product-identity/review-queue?status=open")
    assert response.status_code == 200
    assert response.json()["total"] == 0
    db.refresh(item)
    item.snoozed_until = datetime.now() - timedelta(minutes=1)
    db.commit()
    response = client.get("/api/eye/product-identity/review-queue?status=open")
    assert response.json()["total"] == 1

    invalid = client.get(
        "/api/eye/product-identity/summary",
        headers={"X-Eye-Session": "invalid", "X-Eye-Role": "developer"},
    )
    assert invalid.status_code == 401

    manual = _product(db, "Prodotto Manuale Inventato")
    db.commit()
    db.refresh(item)
    result = apply_decision(
        db,
        item,
        _payload(item, action="assign", key="review:assign", target_product_id=manual.id),
        actor="sviluppatore",
    )
    assert result["decision"]["product_id"] == manual.id


def test_create_product_from_queue_and_standalone(db):
    _supplier_obj, _candidate, rows, _alias, item = _case(db, mode="on")
    result = apply_decision(
        db,
        item,
        _payload(
            item,
            action="create",
            product={"name": "Succo Nuovo Inventato fragola 200 ml"},
        ),
        actor="sviluppatore",
    )
    created_id = result["decision"]["product_id"]
    assert db.get(Product, created_id).source == "review_queue"
    for row in rows:
        db.refresh(row)
        assert row.product_id == created_id

    standalone = create_product(
        db,
        {"name": "Prodotto Standalone Inventato"},
        actor="sviluppatore",
        idempotency_key="create:standalone",
    )
    replay = create_product(
        db,
        {"name": "Prodotto Standalone Inventato"},
        actor="sviluppatore",
        idempotency_key="create:standalone",
    )
    assert standalone["product"]["id"] == replay["product"]["id"]
    assert replay["idempotent_replay"] is True


def test_undo_blocked_by_dependent_decision(db):
    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="shadow")
    created = create_product(
        db,
        {"name": "Prodotto Dipendente Inventato"},
        actor="sviluppatore",
        idempotency_key="create:dependent",
    )
    apply_decision(
        db,
        item,
        _payload(
            item,
            action="assign",
            key="review:dependent",
            target_product_id=created["product"]["id"],
        ),
        actor="sviluppatore",
    )
    create_decision = db.get(ProductMatchDecision, created["decision"]["id"])
    with pytest.raises(ReviewError) as blocked:
        undo_decision(
            db,
            create_decision,
            actor="sviluppatore",
            idempotency_key="undo:dependent-create",
        )
    assert blocked.value.code == "undo_blocked_by_dependencies"
    db.rollback()


def test_human_alias_conflict_rolls_back_decision(db):
    supplier, _candidate, rows, _alias, item = _case(db, mode="shadow")
    other = _product(db, "Altro Prodotto Inventato")
    db.add(
        ProductAlias(
            product_id=other.id,
            supplier_id=supplier.id,
            descrizione=rows[0].descrizione_originale,
            normalized=normalize_text(rows[0].descrizione_originale),
            supplier_code="ABC-1",
            supplier_code_normalized="ABC-1",
            scope="supplier",
            status="confirmed",
            confirmed=True,
            method="human",
        )
    )
    db.commit()
    with pytest.raises(ReviewError) as conflict:
        apply_decision(db, item, _payload(item), actor="sviluppatore")
    assert conflict.value.code == "alias_conflict"
    db.rollback()
    db.refresh(item)
    assert item.status == "open"
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 0


def test_mode_transition_syncs_human_links_and_api_history_undo(db, client):
    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="shadow")
    preview = client.post(
        f"/api/eye/product-identity/review-queue/{item.id}/preview",
        json={"action": "same"},
    )
    assert preview.status_code == 200
    assert preview.json()["changed_rows"] == 2
    decided = client.post(
        f"/api/eye/product-identity/review-queue/{item.id}/decisions",
        json=_payload(item, key="review:api-mode"),
    )
    assert decided.status_code == 200
    decision_id = decided.json()["decision"]["id"]
    for row in rows:
        db.refresh(row)
        assert row.product_id is None

    history = client.get("/api/eye/product-identity/decisions?limit=10")
    assert history.status_code == 200
    assert history.json()["items"][0]["id"] == decision_id
    assert history.json()["items"][0]["undoable"] is True

    # Il cambio modalità via API schedula il rebuild in background; nei test
    # verifichiamo la sincronizzazione sincrona dei collegamenti umani.
    from app.product_review import set_identity_mode

    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:on")
    for row in rows:
        db.refresh(row)
        assert row.product_id == candidate.id
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:shadow")
    for row in rows:
        db.refresh(row)
        assert row.product_id is None

    search = client.get(
        "/api/eye/product-identity/products/search",
        params={"q": "succo fragola"},
    )
    assert search.status_code == 200
    assert any(product["id"] == candidate.id for product in search.json()["items"])

    undone = client.post(
        f"/api/eye/product-identity/decisions/{decision_id}/undo",
        json={"idempotency_key": "undo:api-mode"},
    )
    assert undone.status_code == 200
    db.refresh(item)
    assert item.status == "open"
