"""Regressioni area B PR #152: catalogo/config/dettaglio/registro/diagnostica.

Solo dati inventati.
"""
import json
from datetime import date, timedelta
from decimal import Decimal

from app.models import AppSetting, Invoice, InvoiceRow, InvoiceRowMatch, Product, ProductAlias, ProductConfig, ProductTracking, Supplier
from app.normalization import normalize_text
from app.product_identity import set_product_identity_mode
from app.product_identity_integration import (
    config_for_product_or_row,
    identity_coverage_diagnostics,
    product_identity_payloads,
    row_identity_payload,
    stable_product_configs,
    stable_product_tracking,
)
from app.routers import api as api_router
from app.routers import eye as eye_router
from app.supplier_order_sheet import _aggregate_identity, build_sheet_views
from app.supplier_orders import build_supplier_orders, sheet_identity_map

_counter = 0


def _supplier(db, name="Fornitore Area B Inventato"):
    item = Supplier(ragione_sociale=name)
    db.add(item)
    db.flush()
    return item


def _product(db, name, **kwargs):
    item = Product(
        nome_canonico=name,
        nome_normalizzato=normalize_text(name),
        status=kwargs.pop("status", "active"),
        identity_state=kwargs.pop("identity_state", "confirmed"),
        source=kwargs.pop("source", "manual"),
        **kwargs,
    )
    db.add(item)
    db.flush()
    return item


def _row(db, supplier, description, *, product=None, match_status="confirmed", total="10.00", unit="pz"):
    global _counter
    _counter += 1
    invoice = Invoice(
        supplier_id=supplier.id, numero=f"AB-{_counter}", data=date(2026, 1, 10),
        imponibile=Decimal(total), iva=Decimal("0"), totale=Decimal(total),
    )
    db.add(invoice)
    db.flush()
    row = InvoiceRow(
        invoice_id=invoice.id,
        product_id=product.id if product and match_status in {"confirmed", "auto_high"} else None,
        descrizione_originale=description,
        descrizione_normalizzata=normalize_text(description),
        quantita=Decimal("1"), unita_originale=unit, unita_normalizzata=unit.lower(),
        prezzo_unitario=Decimal(total), prezzo_normalizzato=Decimal(total),
        totale_riga=Decimal(total), confidence=Decimal("1"),
    )
    db.add(row)
    db.flush()
    match = None
    if match_status:
        match = InvoiceRowMatch(
            invoice_row_id=row.id, product_id=product.id if product else None,
            status=match_status, method="human", score=Decimal("1"), evidence_json="{}",
        )
        db.add(match)
        db.flush()
    return row, match


def _identity(state, *, mode="on", uuid="11111111-1111-4111-8111-111111111111", reliable=None, would=None):
    reliable_default = mode == "on" and state in {"confirmed", "auto_high"}
    would_default = state in {"confirmed", "auto_high"}
    return {
        "mode": mode, "state": state, "match_status": state, "band": state,
        "reliable": reliable_default if reliable is None else reliable,
        "would_be_reliable": would_default if would is None else would,
        "would_include_in_on": would_default if would is None else would,
        "product_uuid": uuid if state in {"confirmed", "auto_high"} else None,
        "candidate_product_uuid": uuid,
        "canonical_name": "Prodotto Area B" if state in {"confirmed", "auto_high"} else None,
        "candidate_canonical_name": "Prodotto Area B",
        "identity_state": "confirmed", "product_status": "active",
        "supplier_id": 7, "supplier_code": "AB1", "supplier_code_normalized": "AB1",
    }


def _order_row(description, identity=None, *, price=10, status="product"):
    row = {
        "original_description": description, "quantity": 1, "unit_price": price,
        "line_total": price, "original_unit": "PZ", "normalized_unit": "pz",
        "analysis_status": status,
    }
    if identity is not None:
        row["identity"] = identity
    return row


def _invoice(rows, number="1"):
    return {
        "supplier_id": 7, "supplier_name": "Fornitore Area B",
        "invoice_number": number, "invoice_date": "2026-01-10",
        "total": sum(r["line_total"] for r in rows), "rows": rows,
        "source": "local", "identity_provenance": "local_code",
    }


def test_catalog_uuid_and_no_uuid_homonym_no_attribution_archived_filtered(db):
    active = _product(db, "Omonimo Area B")
    archived = _product(db, "Omonimo Area B", status="archived")
    set_product_identity_mode(db, "on")
    db.commit()
    pool = [
        {"nome_canonico": "Omonimo Area B", "product_uuid": active.uuid, "uuid": active.uuid,
         "purchases": 3, "avg_price": 10, "catalog_key": f"uuid:{active.uuid}"},
        {"nome_canonico": "Omonimo Area B", "purchases": 9, "avg_price": 99,
         "catalog_key": "fingerprint:senza-uuid"},
        {"nome_canonico": "Omonimo Area B", "product_uuid": archived.uuid, "uuid": archived.uuid,
         "status": "archived", "purchases": 4, "avg_price": 20,
         "catalog_key": f"uuid:{archived.uuid}"},
    ]
    enriched = api_router._enrich_catalog_identity(
        db, [dict(item) for item in pool], "omonimo area b", add_alias_candidates=False,
    )
    by_key = {item["catalog_key"]: item for item in enriched}
    # Archiviato filtrato in on, ma il suo nome non sblocca la voce senza UUID.
    assert f"uuid:{archived.uuid}" not in by_key
    no_uuid = by_key["fingerprint:senza-uuid"]
    assert no_uuid["canonical_name_ambiguous"] is True
    assert no_uuid.get("product_uuid") in (None, "")
    assert no_uuid["identity"]["product_uuid"] is None
    assert no_uuid["purchases"] == 0
    assert no_uuid["purchases_unverified"] == 9
    with_uuid = by_key[f"uuid:{active.uuid}"]
    assert with_uuid["canonical_name_ambiguous"] is True
    assert with_uuid["product_uuid"] == active.uuid


def test_provisional_legacy_not_reliable_catalog_detail_sheet(db, client):
    supplier = _supplier(db)
    for state in ("provisional", "legacy"):
        product = _product(db, f"Prodotto {state} Area B", identity_state=state)
        row, match = _row(db, supplier, f"Riga {state}", product=product)
        db.add(ProductAlias(
            product_id=product.id, supplier_id=supplier.id,
            descrizione=f"Riga {state}", normalized=normalize_text(f"Riga {state}"),
            supplier_code=f"AB-{state}", supplier_code_normalized=f"AB-{state}".upper(),
            scope="supplier", status="confirmed", confirmed=True,
            method="human", score=Decimal("1"),
        ))
        db.flush()
        payload = row_identity_payload(mode="on", row=row, match=match, product=product, supplier=supplier)
        assert payload["state"] == state
        assert payload["reliable"] is False
        assert payload["would_include_in_on"] is False
        assert payload["product_uuid"] is None
        assert payload["candidate_product_uuid"] == product.uuid
        assert payload["exclusion_reason"] in {"identity_provisional", "identity_legacy", "identity_legacy_not_confirmed"}
        identity = product_identity_payloads(db, [product.id], mode="on")[product.id]
        assert identity["reliable"] is False
        assert identity["identity_confirmed"] is False
        assert identity["candidate_product_uuid"] == product.uuid
        stats = api_router._local_identity_stats(db, [product.id])[product.id]
        assert stats["purchases"] == 0
        assert stats["stats_excluded_reason"] == payload["exclusion_reason"]
    set_product_identity_mode(db, "on")
    db.commit()
    detail = client.get("/api/products", params={"q": "Prodotto provisional Area B"}).json()
    assert detail and detail[0]["purchases"] == 0
    assert detail[0]["identity"]["state"] == "provisional"
    sheet = sheet_identity_map(db, supplier.ragione_sociale, {
        "prices": [{"code": "AB-provisional", "description": "Riga provisional"}],
        "movements": [],
    })
    entry = next(iter(sheet.values()))
    assert entry["state"] == "provisional"
    assert entry["reliable"] is False
    assert entry["product_uuid"] is None
    assert entry["candidate_product_uuid"]


def test_central_detail_excluded_units_predecessor_zero_price(client, db, monkeypatch):
    successor = _product(db, "Successore Centrale Area B")
    predecessor = _product(
        db, "Predecessore Centrale Area B", status="merged", merged_into_id=successor.id,
    )
    set_product_identity_mode(db, "on")
    db.commit()

    def contract(uuid_value):
        return {
            "contract_version": "product-identity-v1", "mode": "on", "reliable": True,
            "would_be_reliable": True, "match_status": "confirmed", "match_band": "confirmed",
            "identity_state": "confirmed", "product_status": "active",
            "product_uuid": uuid_value, "candidate_product_uuid": uuid_value,
            "canonical_name": "Successore Centrale Area B",
            "candidate_canonical_name": "Successore Centrale Area B",
        }

    async def detail(name):
        return {
            "product": {"nome_canonico": name, "purchases": 99, "avg_price": 999},
            "history": [
                {"description": "Predecessore zero", "normalized_price": 0, "unit": "pz",
                 "product_identity": contract(predecessor.uuid)},
                {"description": "Successore pz", "normalized_price": 10, "unit": "pz",
                 "product_identity": contract(successor.uuid)},
                {"description": "Successore ct", "normalized_price": 30, "unit": "ct",
                 "product_identity": contract(successor.uuid)},
                {"description": "Altro", "normalized_price": 100, "unit": "pz",
                 "product_identity": contract("33333333-3333-4333-8333-333333333333")},
            ],
        }

    monkeypatch.setattr(eye_router, "central_product_detail", detail)
    result = client.get(
        "/api/eye/central/products/Successore Centrale Area B",
        params={"product_uuid": predecessor.uuid},
    ).json()
    assert result["requested_product_uuid"] == predecessor.uuid
    assert result["resolved_from_merged"] is True
    assert predecessor.uuid in result["predecessor_product_uuids"]
    assert result["history_total"] == 4
    assert len(result["history_reliable"]) == 3
    assert result["history_excluded_count"] == 1
    assert result["history_excluded"][0]["description"] == "Altro"
    assert result["history_excluded_reasons"] == {"identity_other_product": 1}
    stats = result["stats"]
    assert stats["purchases"] == 2  # dominante pz, include prezzo 0
    assert stats["priced_purchases"] == 1
    assert stats["avg_price"] == 10
    assert stats["dominant_unit"] == "pz"
    assert stats["other_units"] == ["ct"]
    assert stats["other_units_detail"] == [{"unit": "ct", "purchases": 1, "priced_purchases": 1}]
    assert stats["stats_by_unit"]["ct"]["avg_price"] == 30


def test_config_tracking_unknown_archived_no_inheritance_shadow_legacy_on_fallback(client, db):
    active = _product(db, "Config Area B")
    archived = _product(db, "Config Area B", status="archived")
    unique = _product(db, "Config Unica Area B")
    db.add(AppSetting(key="product_configs", value=json.dumps({
        "Config Area B": {"configured_name": "Legacy ambiguo"},
        "Config Unica Area B": {"configured_name": "Legacy unico", "manufacturer": "Marca"},
        "product:00000000-0000-4000-8000-000000000099": {"configured_name": "Ignoto"},
        f"product:{archived.uuid}": {"configured_name": "Archiviato"},
    })))
    db.add(AppSetting(key="product_tracking", value=json.dumps({
        "Config Area B": True, "Config Unica Area B": True,
        f"product:{archived.uuid}": {"enabled": True, "source_name": "Config Area B"},
    })))
    set_product_identity_mode(db, "on")
    db.commit()
    configs = stable_product_configs(db)
    assert "Config Area B" not in configs
    assert f"product:{archived.uuid}" not in configs
    assert configs["Config Unica Area B"]["name_key_unique"] is True
    assert config_for_product_or_row(db, configs, product=unique)["configured_name"] == "Legacy unico"
    tracking = stable_product_tracking(db)
    assert "Config Area B" not in tracking
    assert f"product:{archived.uuid}" not in tracking

    # Shadow: lettura/scrittura solo legacy nome, stabile intatta.
    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow_configs = client.get("/api/product-config").json()
    assert shadow_configs["Config Area B"]["configured_name"] == "Legacy ambiguo"
    assert not any(key.startswith("product:") for key in shadow_configs)
    blocked = client.put("/api/product-config", json={
        "source_name": "Config Area B", "product_uuid": active.uuid,
        "configured_name": "Non deve passare",
    })
    assert blocked.status_code == 400
    saved = client.put("/api/product-config", json={
        "source_name": "Config Unica Area B", "product_uuid": unique.uuid,
        "configured_name": "Shadow legacy",
    })
    assert saved.status_code == 200
    assert saved.json()["name_fallback"] == "legacy_name"
    db.expire_all()
    assert db.get(ProductConfig, unique.id) is None
    stored = json.loads(db.get(AppSetting, "product_configs").value)
    assert stored["Config Unica Area B"]["configured_name"] == "Shadow legacy"
    assert f"product:{unique.uuid}" not in stored

    # On: UUID univoco sblocca omonimo; productId archiviato no.
    set_product_identity_mode(db, "on")
    db.commit()
    ok = client.put("/api/product-config", json={
        "source_name": "Config Area B", "product_uuid": active.uuid,
        "configured_name": "Attivo stabile",
    })
    assert ok.status_code == 200
    bad = client.put("/api/product-config", json={
        "source_name": "Config Area B", "product_id": archived.id,
        "configured_name": "Archiviato",
    })
    assert bad.status_code == 400
    assert db.get(ProductConfig, archived.id) is None


def test_register_auto_high_unknown_empty_scope_mixed_aggregate():
    rows = [
        _order_row("Confermato", _identity("confirmed")),
        _order_row("Automatico", _identity("auto_high")),
        _order_row("", _identity("confirmed")),
        _order_row("Servizio", status="service"),
    ]
    on = build_supplier_orders([_invoice(rows)], identity_mode="on")
    register = on["invoices"][0]
    assert register["identity"]["state"] == "mixed"
    assert register["identity_states"]["unknown"] == 1
    assert register["identity_empty_description_rows"] == 1
    assert register["identity_non_product_rows"] == 1
    assert register["identity_product_rows"] == 3
    assert "including_empty_description" in register["identity_scope"]
    assert register["identity_review_rows"] == 1  # solo descrizione vuota
    assert on["checks"]["identity_scope"].startswith("movements_with_description")

    mixed_reliable = build_supplier_orders(
        [_invoice(rows[:2])], identity_mode="on",
    )["invoices"][0]
    assert mixed_reliable["identity"]["state"] == "mixed_reliable"
    assert mixed_reliable["identity_review_rows"] == 0
    assert mixed_reliable["identity_to_review"] is False

    shadow_rows = [
        {**row, "identity": {**row["identity"], "mode": "shadow", "reliable": False}}
        for row in rows[:2]
    ]
    shadow = build_supplier_orders([_invoice(shadow_rows)], identity_mode="shadow")["invoices"][0]
    assert shadow["identity"]["state"] == "mixed_preview"
    assert shadow["identity_review_rows"] == 0

    proposed = _identity("auto_high", mode="shadow", reliable=False, would=False)
    proposed["state"] = "suggested_auto_high"
    review = build_supplier_orders(
        [_invoice([_order_row("Proposto", proposed), _order_row("Ignoto", _identity("unknown", mode="shadow", reliable=False, would=False))])],
        identity_mode="shadow",
    )["invoices"][0]
    assert review["identity_review_rows"] == 2

    empty = build_supplier_orders([_invoice([])], identity_mode="on")["invoices"][0]
    assert empty["identity_states"] == {"unknown": 1}
    assert empty["identity_to_review"] is True

    aggregate = _aggregate_identity(
        [{"identity": _identity("confirmed")}, {"identity": None}], "on",
    )
    assert aggregate["state"] == "mixed"
    assert aggregate["states"] == {"confirmed": 1, "unknown": 1}
    assert aggregate["needs_review_rows"] == 1


def test_sheet_register_unknown_scope_and_checks():
    data = {
        "movements": [{
            "invoice_number": "S1", "invoice_date": "2026-01-10", "order_date": "2026-01-10", "code": "AB1",
            "description": "Articolo Foglio Area B", "article": "Articolo Foglio Area B", "document_type": "Fattura", "quantity": 1, "unit": "PZ",
            "unit_price": 10, "line_total": 10, "vat_rate": 22,
        }],
        "prices": [{
            "invoice_number": "S1", "invoice_date": "2026-01-10", "order_date": "2026-01-10", "code": "AB1",
            "description": "Articolo Foglio Area B", "article": "Articolo Foglio Area B", "document_type": "Fattura", "quantity": 1, "unit": "PZ",
            "unit_price": 10, "line_total": 10, "vat_rate": 22,
        }],
        "invoices": [{
            "invoice_date": "2026-01-10", "invoice_number": "S1", "vat": 0,
            "total": 10, "xml_file": "inventata.xml",
        }, {
            "invoice_date": "2026-01-10", "invoice_number": "S2", "vat": 0,
            "total": 0, "xml_file": "inventata.xml",
        }],
    }
    views = build_sheet_views(data, identity_by_key={}, identity_mode="on")
    by_number = {row["invoice_number"]: row for row in views["invoices"]}
    assert by_number["S1"]["identity_states"] == {"unknown": 1}
    assert by_number["S2"]["identity_states"] == {"unknown": 1}
    assert by_number["S2"]["identity_to_review"] is True
    assert "movements_not_included" in by_number["S1"]["identity_scope"]
    assert views["checks"]["identity_states"]["unknown"] >= 1
    assert views["checks"]["identity_register_review_invoices"] == 2


def test_catalog_pagination_meta_local_shadow_off_and_central_fetch(client, db, monkeypatch):
    for index in range(5):
        _product(db, f"Pagina Area B {index}")
    set_product_identity_mode(db, "shadow")
    db.commit()
    shadow = client.get("/api/products", params={"q": "Pagina Area B", "limit": 2, "meta": 1}).json()
    assert shadow["mode"] == "shadow"
    assert shadow["returned"] == 2
    assert shadow["limit"] == 2
    assert shadow["total"] >= 2
    assert shadow["total_basis"] == "pool_before_legacy_page_grouping"
    legacy_list = client.get("/api/products", params={"q": "Pagina Area B", "limit": 2}).json()
    assert isinstance(legacy_list, list)

    set_product_identity_mode(db, "off")
    db.commit()
    off = client.get("/api/products", params={"q": "Pagina Area B", "limit": 2, "meta": 1}).json()
    assert off["mode"] == "off"
    assert off["returned"] == 2

    async def central_page(q, limit):
        return {
            "enabled": True, "total": 2500,
            "items": [{
                "nome_canonico": f"Centrale Area B {index}", "purchases": 1,
                "avg_price": 10, "catalog_key": f"centrale:{index}",
            } for index in range(limit)],
        }

    monkeypatch.setattr(api_router, "central_product_page", central_page)
    central = client.get("/api/products", params={"q": "Centrale Area B", "limit": 2, "meta": 1}).json()
    assert central["source"] == "central"
    assert 200 <= central["fetch_limit"] <= 2000
    assert central["fetch_truncated"] is True
    assert central["central_total"] == 2500
    assert central["returned"] == 2


def test_diagnostics_alias_decisions_off_preview(db):
    product = _product(db, "Diagnostica Area B", identity_state="provisional")
    today = date.today()
    aliases = [
        ("confirmed", None, None), ("confirmed", None, today - timedelta(days=1)),
        ("suggested", today + timedelta(days=1), None),
        ("suggested", today + timedelta(days=2), today - timedelta(days=2)),
        ("rejected", None, today - timedelta(days=1)),
        ("superseded", None, None), ("stato-inventato", None, None),
    ]
    for index, (status, valid_from, valid_to) in enumerate(aliases):
        db.add(ProductAlias(
            product_id=product.id, descrizione=f"Alias {index}",
            normalized=f"alias {index}", scope="global", status=status,
            confirmed=status == "confirmed", method="human",
            score=Decimal("1"), valid_from=valid_from, valid_to=valid_to,
        ))
    from app.models import ProductMatchDecision as ProductIdentityDecision
    for actor, action in (("domenico", "confirm"), ("matcher", "auto_confirm"), ("", "confirm"), ("matcher", "undo")):
        db.add(ProductIdentityDecision(
            product_id=product.id, action=action, actor=actor,
            evidence_json="{}", before_json="{}", after_json="{}",
        ))
    set_product_identity_mode(db, "off")
    db.commit()
    diagnostics = identity_coverage_diagnostics(db)
    assert diagnostics["mode"] == "off"
    assert diagnostics["applied"] is False
    assert diagnostics["excluded_are_preview"] is True
    alias_counts = diagnostics["aliases"]
    assert alias_counts["expired"] == 3  # tutti gli stati, incluso futuro+scaduto
    assert alias_counts["future"] == 2
    assert alias_counts["future_and_expired"] == 1
    assert alias_counts["expired_all_statuses"] == 3
    assert alias_counts["expired_confirmed_suggested"] == 1
    assert alias_counts["future_confirmed_suggested"] == 1
    assert alias_counts["invalid_status"] == 1
    assert alias_counts["rejected_superseded"] == 2
    decisions = diagnostics["decisions"]
    assert decisions["total"] == 4
    assert decisions["human"] == 1
    assert decisions["automatic"] == 2
    assert decisions["unknown_actor"] == 1
    assert decisions["undo"] == 1
    assert decisions["undo_is_subset"] is True


def test_payload_caps_reasonable(db):
    product = _product(db, "Payload Area B")
    for index in range(60):
        db.add(ProductAlias(
            product_id=product.id, descrizione=f"Alias payload {index}",
            normalized=f"alias payload {index}", scope="global", status="confirmed",
            confirmed=True, method="human", score=Decimal("1"),
            supplier_code=f"PL{index}", supplier_code_normalized=f"PL{index}",
        ))
    db.commit()
    identity = product_identity_payloads(db, [product.id], mode="on", include_aliases=True)[product.id]
    assert identity["supplier_codes_total"] == 60
    assert len(identity["supplier_codes"]) == 50
    assert identity["supplier_codes_truncated"] is True
    assert identity["aliases_total"] == 60
    assert len(identity["aliases"]) <= 200
