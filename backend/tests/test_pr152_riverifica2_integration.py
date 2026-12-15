"""Integrazione aree A/B/C riverifica2 PR #152. Solo dati inventati."""
from app import central_cache
from app.models import ProductMatchDecision
from app.product_identity_integration import identity_coverage_diagnostics
from app.report_service import _cache_observations


def test_diagnostics_actor_direct_trim_case_and_undo(db):
    rows = [
        (" System ", "confirm", None),
        ("AI", "confirm", None),
        (" matcher ", " Undo ", None),
        ("unknown", "confirm", None),
        ("Domenico", "confirm", None),
    ]
    decisions = []
    for actor, action, undo_of_id in rows:
        decision = ProductMatchDecision(
            action=action, actor=actor, undo_of_id=undo_of_id,
            evidence_json="{}", before_json="{}", after_json="{}",
        )
        db.add(decision)
        decisions.append(decision)
    db.flush()
    db.add(ProductMatchDecision(
        action="confirm", actor="domenico", undo_of_id=decisions[0].id,
        evidence_json="{}", before_json="{}", after_json="{}",
    ))
    db.commit()

    decisions_out = identity_coverage_diagnostics(db)["decisions"]
    assert decisions_out["total"] == 6
    assert decisions_out["automatic"] == 2
    assert decisions_out["unknown_actor"] == 2
    assert decisions_out["human"] == 2
    assert decisions_out["undo"] == 2
    assert decisions_out["undo_automatic"] == 1
    assert decisions_out["by_actor"]["system"] == 1
    assert decisions_out["actor_normalization"] == "trim_casefold_known_non_human"
    assert decisions_out["undo_definition"] == "action_undo_trim_case_or_undo_of_id_present"


def test_report_cache_observations_consumes_shadow_preview(db, monkeypatch):
    def fake_cached_row_search(_db, _query, *, limit):
        item = {
            "id": "preview-1", "source_hash": "preview-1",
            "supplier_name": "Fornitore Inventato Srl",
            "invoice_number": "F1", "invoice_date": "2026-01-01",
            "original_description": "XYZ SOLO",
            "normalized_price": 10, "normalized_unit": "pz",
            "quantity": 1, "unit_price": 10, "line_total": 10,
            "product_identity": {"canonical_name": "Prodotto Inventato"},
        }
        return {
            "items": [], "total": 0,
            "identity_preview_results": [item],
            "identity_preview_total": 1,
            "identity_preview_truncated": False,
        }

    monkeypatch.setattr(central_cache, "cached_row_search", fake_cached_row_search)
    rows, error, meta = _cache_observations(db, "Prodotto Inventato")
    assert error is None
    assert len(rows) == 1
    assert rows[0]["description"] == "XYZ SOLO"
    assert rows[0]["description_matches"] is False
    assert meta["cache_preview_returned"] == 1
    assert meta["cache_total"] == 0
