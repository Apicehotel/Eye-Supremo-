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
    ProductConfig,
    ProductMatchDecision,
    ProductRelationship,
    ProductReviewItem,
    ProductTracking,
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
    values = {
        "nome_canonico": name,
        "nome_normalizzato": normalize_text(name),
        "status": "active",
        "identity_state": "confirmed",
        "source": "manual",
    }
    values.update(kwargs)
    product = Product(**values)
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


def _payload(db, item, action="same", key="review:test-1", **kwargs):
    payload = {
        "action": action,
        "expected_version": item.version,
        "idempotency_key": key,
        **kwargs,
    }
    preview = preview_decision(db, item, payload)
    payload["preview_token"] = preview["preview_token"]
    return payload


def test_off_blocks_preview_and_decisions(db):
    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="off")
    with pytest.raises(ReviewError) as preview_error:
        preview_decision(db, item, {"action": "same"})
    assert preview_error.value.code == "identity_mode_off"
    with pytest.raises(ReviewError):
        apply_decision(db, item, _payload(db, item), actor="sviluppatore")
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
            {**_payload(db, item, key="review:stale"), "expected_version": 99},
            actor="sviluppatore",
        )
    assert version_error.value.code == "version_conflict"
    db.rollback()

    payload = _payload(db, item)
    result = apply_decision(db, item, payload, actor="sviluppatore")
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

    replay = apply_decision(db, item, payload, actor="sviluppatore")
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
    result = apply_decision(db, item, _payload(db, item), actor="supremo")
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
        _payload(db, item, action="variants", product={"name": "Succo Marca Test fragola 20 cl variante"}),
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
        db, item, _payload(db, item, action="different"), actor="sviluppatore"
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
        _payload(db, item, action="snooze", snooze_days=7),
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
        _payload(db, item, action="assign", key="review:assign", target_product_id=manual.id),
        actor="sviluppatore",
    )
    assert result["decision"]["product_id"] == manual.id


def test_create_product_from_queue_and_standalone(db):
    _supplier_obj, _candidate, rows, _alias, item = _case(db, mode="on")
    result = apply_decision(
        db,
        item,
        _payload(
            db,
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
    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="on")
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
            db,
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
        apply_decision(db, item, _payload(db, item), actor="sviluppatore")
    assert conflict.value.code == "alias_conflict"
    db.rollback()
    db.refresh(item)
    assert item.status == "open"
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 0


def test_mode_transition_syncs_human_links_and_api_history_undo(db, client):
    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="shadow")
    preview = client.post(
        f"/api/eye/product-identity/review-queue/{item.id}/preview",
        json={"action": "same", "expected_version": item.version},
    )
    assert preview.status_code == 200
    assert preview.json()["changed_rows"] == 2
    decided = client.post(
        f"/api/eye/product-identity/review-queue/{item.id}/decisions",
        json=_payload(db, item, key="review:api-mode"),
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


def _match_for(db, row):
    return db.scalar(
        select(InvoiceRowMatch).where(InvoiceRowMatch.invoice_row_id == row.id)
    )


def _set_matcher_fill(db, rows, product):
    for row in rows:
        row.product_id = product.id
        match = _match_for(db, row)
        match.product_id = product.id
        match.status = "confirmed"
        match.method = "deterministic_text"
        match.decided_by = "system"
        match.evidence_json = json.dumps(
            {
                "source": "product_matcher",
                "filled_product_id": True,
                "filled_by": "product_identity_v1",
            }
        )
    db.commit()


def test_concurrent_sessions_second_decision_conflicts(db):
    from app.database import SessionLocal

    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="shadow")
    first_payload = _payload(db, item, action="snooze", key="review:race-1", snooze_days=7)
    second_payload = _payload(db, item, action="different", key="review:race-2")
    other = SessionLocal()
    try:
        other_item = other.get(ProductReviewItem, item.id)
        apply_decision(db, item, first_payload, actor="sviluppatore")
        with pytest.raises(ReviewError) as conflict:
            apply_decision(other, other_item, second_payload, actor="supremo")
        assert conflict.value.code == "version_conflict"
        other.rollback()
    finally:
        other.close()
    db.refresh(item)
    assert item.status == "snoozed"


def test_preview_token_binds_payload_mode_and_target_leak(db):
    from app.product_review import set_identity_mode

    _supplier_obj, candidate, _rows, _alias, item = _case(db, mode="shadow")
    preview = preview_decision(
        db, item, {"action": "same", "expected_version": item.version}
    )
    assert preview["mode"] == "shadow"
    assert preview["source_name"]
    assert preview["target_name"] == candidate.nome_canonico
    payload = _payload(db, item, key="review:preview-bind")
    with pytest.raises(ReviewError) as stale:
        apply_decision(db, item, {**payload, "reason": "diversa"}, actor="sviluppatore")
    assert stale.value.code == "stale_preview"
    db.rollback()
    with pytest.raises(ReviewError) as missing:
        apply_decision(
            db,
            item,
            {key: value for key, value in payload.items() if key != "preview_token"},
            actor="sviluppatore",
        )
    assert missing.value.code == "preview_token_required"
    db.rollback()
    with pytest.raises(ReviewError) as leak:
        preview_decision(
            db,
            item,
            {"action": "same", "target_product_id": candidate.id},
        )
    assert leak.value.code == "target_not_allowed"
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:preview-bind")
    with pytest.raises(ReviewError) as mode_stale:
        apply_decision(db, item, payload, actor="sviluppatore")
    assert mode_stale.value.code == "stale_preview"
    db.rollback()


def test_idempotency_payload_conflicts_and_replay_after_undo(db):
    from app.product_review import set_identity_mode

    _supplier_obj, _candidate, _rows, _alias, item = _case(db, mode="shadow")
    payload = _payload(db, item, key="review:idem")
    result = apply_decision(db, item, payload, actor="sviluppatore")
    with pytest.raises(ReviewError) as conflict:
        apply_decision(db, item, {**payload, "reason": "altro"}, actor="sviluppatore")
    assert conflict.value.code == "idempotency_conflict"
    db.rollback()
    decision = db.get(ProductMatchDecision, result["decision"]["id"])
    undo_decision(db, decision, actor="sviluppatore", idempotency_key="undo:idem")
    with pytest.raises(ReviewError) as undone:
        apply_decision(db, item, payload, actor="sviluppatore")
    assert undone.value.code == "idempotency_decision_undone"
    db.rollback()

    created = create_product(
        db, {"name": "Prodotto Idempotenza Uno"}, actor="sviluppatore",
        idempotency_key="create:idem",
    )
    with pytest.raises(ReviewError) as create_conflict:
        create_product(
            db, {"name": "Prodotto Idempotenza Due"}, actor="sviluppatore",
            idempotency_key="create:idem",
        )
    assert create_conflict.value.code == "idempotency_conflict"
    db.rollback()
    create_decision = db.get(ProductMatchDecision, created["decision"]["id"])
    undo_decision(db, create_decision, actor="sviluppatore", idempotency_key="undo:create-idem")
    with pytest.raises(ReviewError) as create_undone:
        create_product(
            db, {"name": "Prodotto Idempotenza Uno"}, actor="sviluppatore",
            idempotency_key="create:idem",
        )
    assert create_undone.value.code == "idempotency_decision_undone"
    db.rollback()

    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:idem")
    with pytest.raises(ReviewError) as mode_conflict:
        set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:idem")
    assert mode_conflict.value.code == "idempotency_conflict"
    db.rollback()


def test_different_preserves_correct_alias_and_then_assign_works(db):
    supplier, candidate, rows, alias, item = _case(db, mode="shadow")
    correct = _product(db, "Succo Corretto Inventato fragola 200 ml")
    correct_alias = ProductAlias(
        product_id=correct.id,
        supplier_id=supplier.id,
        descrizione=rows[0].descrizione_originale,
        normalized=normalize_text(rows[0].descrizione_originale),
        supplier_code="ABC-1",
        supplier_code_normalized="ABC-1",
        scope="supplier",
        status="confirmed",
        confirmed=True,
        method="matcher",
        algorithm_version="matcher-v3",
    )
    db.add(correct_alias)
    db.commit()
    apply_decision(db, item, _payload(db, item, action="different", key="review:diff"), actor="sviluppatore")
    db.refresh(alias)
    db.refresh(correct_alias)
    assert alias.status == "rejected"
    assert correct_alias.status == "confirmed"
    assert correct_alias.method == "matcher"

    db.refresh(item)
    item.candidate_product_id = correct.id
    item.status = "open"
    item.decision_id = None
    item.version += 1
    db.commit()
    result = apply_decision(
        db,
        item,
        _payload(db, item, action="assign", key="review:diff-assign", target_product_id=correct.id),
        actor="sviluppatore",
    )
    assert result["case_status"] == "resolved"
    for row in rows:
        match = _match_for(db, row)
        assert match.status == "confirmed"
        assert match.product_id == correct.id


def test_zero_eligible_rows_never_mutates_or_closes(db):
    _supplier_obj, _candidate, rows, _alias, item = _case(db, mode="on")
    protected = _product(db, "Prodotto Preesistente Inventato")
    for row in rows:
        row.product_id = protected.id
    db.commit()
    with pytest.raises(ReviewError) as error:
        preview_decision(db, item, {"action": "same", "expected_version": item.version})
    assert error.value.code == "no_eligible_rows"
    with pytest.raises(ReviewError) as snooze_error:
        preview_decision(
            db,
            item,
            {"action": "snooze", "snooze_days": 7, "expected_version": item.version},
        )
    assert snooze_error.value.code == "no_eligible_rows"
    db.refresh(item)
    assert item.status == "open"
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 0


def test_undo_blocks_divergence_but_preserves_untouched_fields(db):
    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="on")
    result = apply_decision(db, item, _payload(db, item, key="review:undo-div"), actor="sviluppatore")
    decision = db.get(ProductMatchDecision, result["decision"]["id"])
    candidate.nome_canonico = "Nome Rinominato Inventato"
    db.commit()
    undo_decision(db, decision, actor="sviluppatore", idempotency_key="undo:untouched")
    db.refresh(candidate)
    assert candidate.nome_canonico == "Nome Rinominato Inventato"

    db.refresh(item)
    result = apply_decision(db, item, _payload(db, item, key="review:undo-div-2"), actor="sviluppatore")
    decision = db.get(ProductMatchDecision, result["decision"]["id"])
    other = _product(db, "Altro Collegamento Inventato")
    rows[0].product_id = other.id
    db.commit()
    with pytest.raises(ReviewError) as divergence:
        undo_decision(db, decision, actor="sviluppatore", idempotency_key="undo:divergence")
    assert divergence.value.code == "undo_state_changed"
    db.rollback()
    db.refresh(rows[0])
    assert rows[0].product_id == other.id


def test_undo_created_product_with_external_reference_blocks(db):
    from app.models import ProductConfig

    _case(db, mode="shadow")
    created = create_product(
        db, {"name": "Prodotto Riferito Inventato"}, actor="sviluppatore",
        idempotency_key="create:referenced",
    )
    db.add(ProductConfig(product_id=created["product"]["id"], display_name="Inventato"))
    db.commit()
    decision = db.get(ProductMatchDecision, created["decision"]["id"])
    with pytest.raises(ReviewError) as blocked:
        undo_decision(db, decision, actor="sviluppatore", idempotency_key="undo:referenced")
    assert blocked.value.code in {"undo_blocked_by_references", "undo_blocked_by_dependencies"}
    db.rollback()


def test_mode_transitions_sync_groups_and_preserve_manual(db):
    from app.product_review import set_identity_mode

    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="shadow")
    db.add(AppSetting(key="product_groups", value=json.dumps([["manuale uno", "manuale due"]])))
    db.commit()
    apply_decision(db, item, _payload(db, item, key="review:groups"), actor="sviluppatore")
    assert json.loads(db.get(AppSetting, "product_groups").value) == [["manuale uno", "manuale due"]]
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:groups-on")
    for row in rows:
        db.refresh(row)
        assert row.product_id == candidate.id
    groups = json.loads(db.get(AppSetting, "product_groups").value)
    assert ["manuale uno", "manuale due"] in groups
    assert any(candidate.nome_normalizzato in group for group in groups)
    groups.append(["indipendente uno", "indipendente due"])
    db.get(AppSetting, "product_groups").value = json.dumps(groups)
    db.commit()
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:groups-shadow")
    for row in rows:
        db.refresh(row)
        assert row.product_id is None
    groups = json.loads(db.get(AppSetting, "product_groups").value)
    assert ["manuale uno", "manuale due"] in groups
    assert ["indipendente uno", "indipendente due"] in groups
    assert not any(candidate.nome_normalizzato in group for group in groups)


def test_manual_search_hides_legacy_and_review_products_in_shadow(db, client):
    from app.product_review import set_identity_mode

    _case(db, mode="shadow")
    legacy = _product(db, "Ricerca Visibilita Legacy", source="legacy_group")
    review = _product(db, "Ricerca Visibilita Review", source="review_queue")
    manual = _product(db, "Ricerca Visibilita Manuale", source="manual")
    db.commit()
    response = client.get("/api/eye/product-identity/products/search", params={"q": "ricerca visibilita"})
    ids = {item["id"] for item in response.json()["items"]}
    assert manual.id in ids
    assert legacy.id not in ids and review.id not in ids
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:search-on")
    response = client.get("/api/eye/product-identity/products/search", params={"q": "ricerca visibilita"})
    ids = {item["id"] for item in response.json()["items"]}
    assert {legacy.id, review.id, manual.id} <= ids


def test_alias_conflict_code_and_validity(db):
    supplier, _candidate, rows, _alias, item = _case(db, mode="shadow")
    other = _product(db, "Alias Conflitto Inventato")
    alias = ProductAlias(
        product_id=other.id,
        supplier_id=supplier.id,
        descrizione=rows[0].descrizione_originale,
        normalized=normalize_text(rows[0].descrizione_originale),
        supplier_code="VECCHIO",
        supplier_code_normalized="VECCHIO",
        scope="supplier",
        status="confirmed",
        confirmed=True,
        method="human",
    )
    db.add(alias)
    db.commit()
    # Codice cambiato: il vecchio alias non blocca.
    assert preview_decision(db, item, {"action": "same"})["affected_rows"] == 2
    alias.supplier_code = "ABC-1"
    alias.supplier_code_normalized = "ABC-1"
    alias.valid_to = date(2025, 12, 31)
    db.commit()
    # Scaduto rispetto alle fatture: non blocca.
    assert preview_decision(db, item, {"action": "same"})["affected_rows"] == 2
    alias.valid_from = date(2026, 1, 2)
    alias.valid_to = None
    db.commit()
    with pytest.raises(ReviewError) as conflict:
        preview_decision(db, item, {"action": "same"})
    assert conflict.value.code == "alias_conflict"


def test_strict_validation_rejects_bool_float_and_bad_product_fields(db):
    from app.product_review import set_identity_mode

    _supplier_obj, candidate, _rows, _alias, item = _case(db, mode="shadow")
    bad_payloads = [
        {"action": "assign", "target_product_id": True},
        {"action": "assign", "target_product_id": 1.9},
        {"action": "same", "expected_version": True},
        {"action": "same", "expected_version": 1.9},
        {"action": "snooze", "snooze_days": True},
        {"action": "create", "product": {"name": 123}},
        {"action": "create", "product": {"name": "X", "unknown": 1}},
        {"action": "create", "product": {"name": "X", "content_quantity": -1}},
        {"action": "create", "product": {"name": "X", "content_quantity": 0}},
        {"action": "create", "product": {"name": "X", "content_quantity": 1_000_001}},
        {"action": "create", "product": {"name": "X", "content_quantity": 1e308}},
        {"action": "create", "product": {"name": "X", "content_quantity": float("nan")}},
        {"action": "create", "product": {"name": "X", "content_quantity": float("inf")}},
        {"action": "create", "product": {"name": "X", "pack_count": True}},
        {"action": "create", "product": {"name": "X", "pack_count": 1.5}},
    ]
    for payload in bad_payloads:
        with pytest.raises(ReviewError) as error:
            preview_decision(db, item, payload)
        assert error.value.status_code == 422
        db.rollback()
    with pytest.raises(ReviewError):
        apply_decision(
            db, item,
            {"action": "same", "expected_version": item.version, "idempotency_key": {"bad": 1}},
            actor="sviluppatore",
        )
    db.rollback()
    with pytest.raises(ReviewError):
        set_identity_mode(db, ["on"], actor="sviluppatore")
    db.rollback()
    assert candidate.id


def test_target_visibility_merged_and_archived_rejected(db):
    _supplier_obj, candidate, _rows, _alias, item = _case(db, mode="shadow")
    hidden = _product(db, "Target Nascosto Inventato", source="review_queue")
    db.commit()
    with pytest.raises(ReviewError) as invisible:
        preview_decision(db, item, {"action": "assign", "target_product_id": hidden.id})
    assert invisible.value.code == "target_not_visible"
    merged = _product(db, "Target Fuso Inventato", status="merged", merged_into_id=candidate.id)
    archived = _product(db, "Target Archiviato Inventato", status="archived")
    db.commit()
    for target in (merged, archived):
        with pytest.raises(ReviewError) as inactive:
            preview_decision(db, item, {"action": "assign", "target_product_id": target.id})
        assert inactive.value.code == "target_not_active"


def test_matcher_fill_provenance_adopted_and_different_clears_third(db):
    from app.product_review import set_identity_mode

    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="on")
    _set_matcher_fill(db, rows, candidate)
    apply_decision(db, item, _payload(db, item, key="review:adopt"), actor="sviluppatore")
    for row in rows:
        evidence = json.loads(_match_for(db, row).evidence_json)
        assert evidence["filled_by"] == "human_review"
        assert evidence["previous_filled_by"] == "product_identity_v1"
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:adopt-shadow")
    for row in rows:
        db.refresh(row)
        assert row.product_id is None

    # Nuovo caso: matcher riempie verso P1, utente dice diversi dal candidato P2.
    _supplier2, candidate2, rows2, _alias2, item2 = _case(db, mode="on")
    third = _product(db, "Terzo Matcher Inventato")
    db.commit()
    _set_matcher_fill(db, rows2, third)
    apply_decision(db, item2, _payload(db, item2, action="different", key="review:diff-third"), actor="sviluppatore")
    for row in rows2:
        db.refresh(row)
        assert row.product_id is None
        assert _match_for(db, row).status == "rejected"
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:diff-shadow")
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:diff-on")
    for row in rows2:
        db.refresh(row)
        assert row.product_id is None


def test_mode_before_commit_failure_is_atomic_and_cache_unchanged(db):
    from app.product_identity import get_product_identity_mode
    from app.product_recognition import get_user_groups, set_user_groups
    from app.product_review import set_identity_mode

    _case(db, mode="shadow")
    db.add(AppSetting(key="product_groups", value=json.dumps([["cache uno", "cache due"]])))
    db.commit()
    set_user_groups([["cache uno", "cache due"]])

    def failing_import(session):
        setting = session.get(AppSetting, "product_groups")
        setting.value = json.dumps([["non committato uno", "non committato due"]])
        session.flush()
        raise RuntimeError("import inventato fallito")

    with pytest.raises(RuntimeError):
        set_identity_mode(
            db, "on", actor="sviluppatore", idempotency_key="mode:atomic",
            before_commit=failing_import,
        )
    db.rollback()
    assert get_product_identity_mode(db) == "shadow"
    assert json.loads(db.get(AppSetting, "product_groups").value) == [["cache uno", "cache due"]]
    assert get_user_groups() == [["cache uno", "cache due"]]


def test_review_alias_keeps_normalized_beyond_300_chars(db):
    supplier, _candidate, rows, alias, item = _case(db, mode="shadow")
    long_description = "Prodotto inventato " + ("parola " * 60) + "finale unico"
    normalized = normalize_text(long_description)
    assert len(normalized) > 300
    for row in rows:
        row.descrizione_originale = long_description
        row.descrizione_normalizzata = normalized
    _normalized, attributes = _row_attributes(rows[0])
    item.source_key = _cluster_key(supplier.id, _normalized, attributes)
    reasons = json.loads(item.reasons_json)
    reasons["representative_description"] = long_description
    reasons["source_attributes"] = attributes.evidence()
    item.reasons_json = json.dumps(reasons)
    alias.normalized = normalized
    alias.descrizione = long_description
    db.commit()
    apply_decision(db, item, _payload(db, item, key="review:long-alias"), actor="sviluppatore")
    db.refresh(alias)
    assert alias.normalized == normalized
    assert len(alias.normalized) > 300


def test_preview_and_history_performance_invented(db):
    import time

    from sqlalchemy import insert

    from app.product_review import serialize_decisions

    supplier, _candidate, _rows, _alias, item = _case(db, mode="shadow")
    invoice = Invoice(
        supplier_id=supplier.id, numero="PERF-1", data=date(2026, 2, 1),
        imponibile=Decimal("1"), totale=Decimal("1"),
    )
    db.add(invoice)
    db.flush()
    db.execute(
        insert(InvoiceRow),
        [
            {
                "invoice_id": invoice.id,
                "descrizione_originale": f"Prodotto performance inventato {index}",
                "descrizione_normalizzata": f"prodotto performance inventato {index}",
                "quantita": Decimal("1"),
                "unita_originale": "PZ",
                "unita_normalizzata": "pz",
                "prezzo_unitario": Decimal("1"),
                "totale_riga": Decimal("1"),
                "confidence": Decimal("1"),
            }
            for index in range(20000)
        ],
    )
    db.commit()
    started = time.perf_counter()
    preview = preview_decision(db, item, {"action": "same", "expected_version": item.version})
    preview_seconds = time.perf_counter() - started
    assert preview["affected_rows"] == 2
    assert preview_seconds < 2.0

    db.execute(
        insert(ProductMatchDecision),
        [
            {
                "uuid": f"00000000-0000-4000-8000-{index:012d}",
                "action": "confirm_same",
                "actor": "inventato",
                "source_key": f"source-{index}",
                "evidence_json": json.dumps({"touched": {"products": [index], "legacy_names": [f"nome {index}"]}}),
                "after_json": json.dumps({"summary": {"action": "same"}}),
                "idempotency_key": f"perf:{index}",
            }
            for index in range(5000)
        ],
    )
    db.commit()
    decisions = db.scalars(
        select(ProductMatchDecision).order_by(ProductMatchDecision.id.desc()).limit(30)
    ).all()
    started = time.perf_counter()
    serialized = serialize_decisions(db, decisions, include_undoable=True)
    history_seconds = time.perf_counter() - started
    assert len(serialized) == 30
    assert history_seconds < 2.0


def test_global_confirmed_alias_old_code_still_conflicts(db):
    _supplier_obj, _candidate, rows, _alias, item = _case(db, mode="shadow")
    other = _product(db, "Alias Globale Inventato")
    db.add(
        ProductAlias(
            product_id=other.id,
            supplier_id=None,
            descrizione=rows[0].descrizione_originale,
            normalized=normalize_text(rows[0].descrizione_originale),
            supplier_code="VECCHIO",
            supplier_code_normalized="VECCHIO",
            scope="global",
            status="confirmed",
            confirmed=True,
            method="human",
        )
    )
    db.commit()
    with pytest.raises(ReviewError) as conflict:
        preview_decision(db, item, {"action": "same", "expected_version": item.version})
    assert conflict.value.code == "alias_conflict"
    assert db.scalar(select(func.count()).select_from(ProductMatchDecision)) == 0


def test_rejected_sync_only_clears_original_pending_fill_in_on(db):
    from app.product_review import set_identity_mode

    # Rifiuto applicato in on: un ricollegamento successivo non viene
    # cancellato da sync shadow/on per uguaglianza col vecchio prodotto.
    _supplier_obj, _candidate, rows, _alias, item = _case(db, mode="on")
    third = _product(db, "Terzo Ricollegato Inventato")
    db.commit()
    _set_matcher_fill(db, rows, third)
    apply_decision(
        db, item, _payload(db, item, action="different", key="review:reject-relink"),
        actor="sviluppatore",
    )
    for row in rows:
        db.refresh(row)
        assert row.product_id is None
        row.product_id = third.id
    db.commit()
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:relink-shadow")
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:relink-on")
    for row in rows:
        db.refresh(row)
        assert row.product_id == third.id

    # Rifiuto in shadow: il riempimento tracker resta finché non si passa
    # a on; sync shadow/off non lo azzera. Il pending viene consumato una
    # sola volta, quindi anche qui un ricollegamento successivo resta.
    _supplier2, _candidate2, rows2, _alias2, item2 = _case(db, mode="shadow")
    third2 = _product(db, "Terzo Pending Inventato")
    db.commit()
    _set_matcher_fill(db, rows2, third2)
    apply_decision(
        db, item2, _payload(db, item2, action="different", key="review:reject-pending"),
        actor="sviluppatore",
    )
    for row in rows2:
        db.refresh(row)
        assert row.product_id == third2.id
        evidence = json.loads(_match_for(db, row).evidence_json)
        assert evidence["pending_clear_product_id"] == third2.id
        assert evidence["cleared_product_id"] is False
        # Simula evidenza precedente al campo pending: deve restare
        # interpretabile senza cancellare in shadow/off.
        evidence.pop("pending_clear_product_id")
        _match_for(db, row).evidence_json = json.dumps(evidence)
    db.commit()
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:pending-shadow")
    set_identity_mode(db, "off", actor="sviluppatore", idempotency_key="mode:pending-off")
    for row in rows2:
        db.refresh(row)
        assert row.product_id == third2.id
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:pending-on")
    for row in rows2:
        db.refresh(row)
        assert row.product_id is None
        evidence = json.loads(_match_for(db, row).evidence_json)
        assert evidence["pending_clear_product_id"] is None
        assert evidence["cleared_product_id"] is True
        row.product_id = third2.id
    db.commit()
    set_identity_mode(db, "shadow", actor="sviluppatore", idempotency_key="mode:pending-relink-shadow")
    set_identity_mode(db, "on", actor="sviluppatore", idempotency_key="mode:pending-relink-on")
    for row in rows2:
        db.refresh(row)
        assert row.product_id == third2.id


def test_rebuild_serializes_decision_undo_and_mode(db, monkeypatch):
    import threading

    from app import product_matching
    from app.database import SessionLocal
    from app.product_review import set_identity_mode

    _supplier_obj, candidate, rows, _alias, item = _case(db, mode="shadow")
    original_locked = product_matching._rebuild_product_candidates_locked

    class SuspendedRebuild:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.armed = True

        def rearm(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.armed = True

        def __call__(self, session, **kwargs):
            if self.armed:
                self.armed = False
                self.entered.set()
                assert self.release.wait(timeout=10)
            return original_locked(session, **kwargs)

    suspended = SuspendedRebuild()
    monkeypatch.setattr(
        product_matching, "_rebuild_product_candidates_locked", suspended
    )

    def run_suspended_rebuild(action):
        rebuild_db = SessionLocal()
        rebuild_thread = threading.Thread(
            target=lambda: product_matching.rebuild_product_candidates(rebuild_db),
            daemon=True,
        )
        outcome = {}
        done = threading.Event()

        def run_action():
            try:
                outcome["result"] = action()
            except Exception as exc:  # noqa: BLE001 - asserito sotto
                outcome["error"] = exc
            finally:
                done.set()

        action_thread = threading.Thread(target=run_action, daemon=True)
        rebuild_thread.start()
        try:
            assert suspended.entered.wait(timeout=5)
            action_thread.start()
            # Decisione/undo/modalità aspettano il lock identità condiviso:
            # non possono applicarsi dentro lo snapshot del rebuild.
            assert not done.wait(timeout=0.25)
        finally:
            suspended.release.set()
            rebuild_thread.join(timeout=10)
            action_thread.join(timeout=10)
            rebuild_db.close()
        assert not rebuild_thread.is_alive()
        assert not action_thread.is_alive()
        db.expire_all()
        return outcome

    payload = _payload(db, item, key="review:during-rebuild")
    item_id = item.id

    def decide():
        session = SessionLocal()
        try:
            return apply_decision(
                session,
                session.get(ProductReviewItem, item_id),
                payload,
                actor="sviluppatore",
            )
        finally:
            session.close()

    outcome = run_suspended_rebuild(decide)
    # Il rebuild ha aggiornato caso/match: la preview pre-rebuild è stale,
    # ma nessuna decisione umana è stata applicata e poi sovrascritta.
    assert isinstance(outcome.get("error"), ReviewError)
    assert outcome["error"].code in {"stale_preview", "version_conflict"}
    item = db.get(ProductReviewItem, item_id)
    assert item.status == "open"
    for row in rows:
        assert _match_for(db, row).status == "suggested"

    result = apply_decision(
        db, item, _payload(db, item, key="review:after-rebuild"), actor="sviluppatore"
    )
    decision_id = result["decision"]["id"]
    for row in rows:
        assert _match_for(db, row).status == "confirmed"

    suspended.rearm()

    def undo():
        session = SessionLocal()
        try:
            return undo_decision(
                session,
                session.get(ProductMatchDecision, decision_id),
                actor="sviluppatore",
                idempotency_key="undo:during-rebuild",
            )
        finally:
            session.close()

    outcome = run_suspended_rebuild(undo)
    assert "error" not in outcome, outcome.get("error")
    item = db.get(ProductReviewItem, item_id)
    assert item.status == "open"
    for row in rows:
        assert _match_for(db, row).status == "suggested"

    result = apply_decision(
        db, item, _payload(db, item, key="review:before-mode-rebuild"),
        actor="sviluppatore",
    )
    assert result["case_status"] == "resolved"
    suspended.rearm()

    def change_mode():
        session = SessionLocal()
        try:
            return set_identity_mode(
                session,
                "on",
                actor="sviluppatore",
                idempotency_key="mode:during-rebuild",
            )
        finally:
            session.close()

    outcome = run_suspended_rebuild(change_mode)
    assert "error" not in outcome, outcome.get("error")
    assert outcome["result"]["mode"] == "on"
    for row in rows:
        db.refresh(row)
        assert row.product_id == candidate.id
        assert _match_for(db, row).status == "confirmed"


def test_rebuild_serializes_legacy_import_groups_config_tracking_and_product(db, monkeypatch):
    import threading

    from app import product_matching
    from app.database import SessionLocal
    from app.product_identity_import import import_legacy_product_identity
    from app.product_review import set_identity_mode
    from app.routers.api import add_product, update_product_config, update_product_tracking
    from app.routers.reports_eye import merge_product_names
    from app.schemas import ProductIn

    _supplier_obj, candidate, rows, _alias, _item = _case(db, mode="shadow")
    candidate_id = candidate.id
    candidate_name = candidate.nome_canonico
    original_locked = product_matching._rebuild_product_candidates_locked

    class SuspendedRebuild:
        def __init__(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.armed = True

        def rearm(self):
            self.entered = threading.Event()
            self.release = threading.Event()
            self.armed = True

        def __call__(self, session, **kwargs):
            if self.armed:
                self.armed = False
                self.entered.set()
                assert self.release.wait(timeout=10)
            return original_locked(session, **kwargs)

    suspended = SuspendedRebuild()
    monkeypatch.setattr(
        product_matching, "_rebuild_product_candidates_locked", suspended
    )

    def run_suspended_rebuild(action):
        rebuild_db = SessionLocal()
        rebuild_thread = threading.Thread(
            target=lambda: product_matching.rebuild_product_candidates(rebuild_db),
            daemon=True,
        )
        outcome = {}
        done = threading.Event()

        def run_action():
            try:
                outcome["result"] = action()
            except Exception as exc:  # noqa: BLE001 - asserito sotto
                outcome["error"] = exc
            finally:
                done.set()

        action_thread = threading.Thread(target=run_action, daemon=True)
        rebuild_thread.start()
        try:
            assert suspended.entered.wait(timeout=5)
            action_thread.start()
            # Salvataggi legacy/import aspettano il lock identità: non
            # possono applicarsi dentro lo snapshot del rebuild.
            assert not done.wait(timeout=0.25)
        finally:
            suspended.release.set()
            rebuild_thread.join(timeout=10)
            action_thread.join(timeout=10)
            rebuild_db.close()
        assert not rebuild_thread.is_alive()
        assert not action_thread.is_alive()
        db.expire_all()
        return outcome

    def save_config_tracking_and_product():
        session = SessionLocal()
        try:
            config = update_product_config(
                {
                    "source_name": candidate_name,
                    "configured_name": candidate_name,
                    "manufacturer": "Marca Test",
                },
                session,
            )
            tracking = update_product_tracking(
                {"source_name": candidate_name, "enabled": True}, session
            )
            product = add_product(
                ProductIn(nome_canonico="Prodotto Inventato Legacy 100 g"), session
            )
            return config, tracking, product.id
        finally:
            session.close()

    outcome = run_suspended_rebuild(save_config_tracking_and_product)
    assert "error" not in outcome, outcome.get("error")
    # Shadow: salvataggio solo legacy per nome, stabile non sovrascritto/creato.
    assert db.get(ProductConfig, candidate_id) is None
    assert db.get(ProductTracking, candidate_id) is None
    assert outcome["result"][0]["name_fallback"] == "legacy_name"
    assert outcome["result"][1]["name_fallback"] == "legacy_name"
    assert db.get(Product, outcome["result"][2]) is not None

    suspended.rearm()

    def merge_group():
        session = SessionLocal()
        try:
            return merge_product_names(
                {
                    "names": [
                        "Succo Marca Test fragola 20 cl",
                        candidate_name,
                    ]
                },
                session,
            )
        finally:
            session.close()

    outcome = run_suspended_rebuild(merge_group)
    assert "error" not in outcome, outcome.get("error")
    for row in rows:
        match = _match_for(db, row)
        assert match.status == "confirmed"
        assert match.method == "legacy_group"
        assert match.product_id == candidate_id

    suspended.rearm()

    def direct_import():
        session = SessionLocal()
        try:
            return import_legacy_product_identity(session)
        finally:
            session.close()

    outcome = run_suspended_rebuild(direct_import)
    assert "error" not in outcome, outcome.get("error")
    for row in rows:
        match = _match_for(db, row)
        assert match.status == "confirmed"
        assert match.method == "legacy_group"

    # Import annidato nel cambio modalità: l'acquisizione rientrante non
    # deve scadere/scartare modalità e sync non ancora committate.
    result = set_identity_mode(
        db,
        "on",
        actor="sviluppatore",
        idempotency_key="mode:legacy-import-nested",
        before_commit=lambda session: import_legacy_product_identity(
            session, commit=False
        ),
    )
    assert result["mode"] == "on"
    assert result["import"]["mode"] == "on"
    for row in rows:
        db.refresh(row)
        assert row.product_id == candidate_id
        assert _match_for(db, row).status == "confirmed"
