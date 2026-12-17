"""C5 bootstrap guidato: soli dati inventati, nessun centrale/PC reale."""
from __future__ import annotations

import json
import uuid
from datetime import date

import pytest
from sqlalchemy import func, select

from app.data_quality import build_data_quality_report, data_quality_csv
from app.identity_bootstrap import (
    approve_map_proposal,
    bootstrap_diagnostics,
    bootstrap_dry_run,
    build_inventory,
    build_light_inventory,
    complete_normalization,
    create_verified_backup,
    generate_map_proposals,
    get_pc_role,
    list_map_proposals,
    load_checkpoint,
    preview_map_proposal,
    record_inventory,
    reject_map_proposal,
    require_invoice_import_allowed,
    set_pc_role,
    start_primary_load,
)
from app.identity_sync import SYNC_MODE_KEY, _set_setting, get_sync_mode, set_sync_mode
from app.models import (
    IdentityBootstrapMapProposal,
    IdentityBootstrapRun,
    IdentityOutbox,
    IdentityUuidMap,
    Invoice,
    InvoiceRow,
    InvoiceRowMatch,
    Product,
    ProductAlias,
    ProductConfig,
    IdentityConflictItem,
    ProductMatchDecision,
    ProductReviewItem,
    ProductTracking,
    Supplier,
)


def _uuid() -> str:
    return str(uuid.uuid4())


def _product(db, name: str, *, marca=None, gusto=None, quantita=None,
             unita=None) -> Product:
    product = Product(
        nome_canonico=name, nome_normalizzato=name.lower(), status="active",
        identity_state="confirmed", source="review_queue", marca=marca,
        gusto=gusto, contenuto_quantita=quantita, contenuto_unita=unita)
    db.add(product)
    db.flush()
    return product


def _alias(db, product: Product, *, code: str | None = None) -> ProductAlias:
    alias = ProductAlias(
        product_id=product.id, descrizione="Descrizione inventata",
        normalized=product.nome_normalizzato, supplier_code=code,
        supplier_code_normalized=code, scope="global", status="confirmed",
        confirmed=True, method="human", decided_by="utente-inventato")
    db.add(alias)
    db.flush()
    return alias


def _central(uuid_value: str, name: str, *, aliases=None, **attrs):
    return {"product_uuid": uuid_value, "normalized_name": name.lower(),
            "confirmed_aliases": aliases or [], **attrs}


def _enable_primary(db):
    return set_sync_mode(db, "on", confirm_primary=True,
                         actor="utente-inventato", device_name="PC inventato")


def test_inventario_sola_lettura_conteggi_e_impronta(db):
    product = _product(db, "Prodotto inventato")
    _alias(db, product, code="A1")
    supplier = Supplier(ragione_sociale="Fornitore Inventato")
    db.add(supplier)
    db.flush()
    invoice = Invoice(supplier_id=supplier.id, numero="INV-1",
                      data=date(2026, 1, 10), imponibile=10, iva=2, totale=12)
    db.add(invoice)
    db.flush()
    row = InvoiceRow(invoice_id=invoice.id, product_id=product.id,
                     descrizione_originale="Descrizione inventata",
                     descrizione_normalizzata="descrizione inventata",
                     quantita=1, totale_riga=12)
    db.add(row)
    db.flush()
    db.add(InvoiceRowMatch(invoice_row_id=row.id, product_id=product.id,
                           status="confirmed", method="human"))
    db.add(ProductConfig(product_id=product.id, pieces_per_pack=6))
    db.add(ProductTracking(product_id=product.id, enabled=True))
    db.add(ProductMatchDecision(action="assign", actor="utente-inventato",
                                product_id=product.id))
    db.commit()
    before = db.scalar(select(func.count()).select_from(Product))
    inventory = build_inventory(db)
    assert db.scalar(select(func.count()).select_from(Product)) == before
    assert inventory["read_only"] is True
    assert inventory["contains_personal_data"] is False
    assert inventory["products"]["total"] >= 1
    assert inventory["aliases"]["confirmed"] == 1
    assert inventory["decisions"]["human"] >= 1
    assert inventory["configs"] == 1 and inventory["tracking"]["enabled"] == 1
    assert inventory["invoice_rows"]["reliable"] == 1
    assert inventory["invoice_rows"]["coverage_percent"] == 100.0
    # Ruolo fatture dichiarato: importa solo l'amministrazione, in XML
    # FatturaPA; gli altri PC consultano in sola lettura, mai import.
    # Distinto dal primario identità D2 (decisioni) e dalle proposte.
    assert inventory["invoice_source"] == {
        "import_authority": "administration",
        "import_format": "XML FatturaPA",
        "other_pcs": "read_only_consultation",
        "import_by_other_pcs": False,
    }
    assert len(inventory["fingerprint"]) == 64
    assert inventory["primary_choice"]["automatic"] is False
    # Nessun nome/descrizione nell'inventario: solo conteggi e hash.
    assert "Prodotto inventato" not in json.dumps(inventory)
    recorded = record_inventory(db, actor="utente-inventato")
    assert recorded["run_key"]
    assert db.scalar(select(func.count()).select_from(
        IdentityBootstrapRun).where(
            IdentityBootstrapRun.kind == "inventory")) == 1


def test_dry_run_off_bloccato_e_shadow_senza_scritture(db):
    local = _product(db, "Prodotto inventato")
    _alias(db, local, code="A1")
    db.commit()
    central_uuid = _uuid()
    centrals = [_central(central_uuid, "Prodotto inventato", aliases=[
        {"normalized": "prodotto inventato",
         "supplier_code_normalized": "A1"}])]
    off = bootstrap_dry_run(db, centrals, actor="utente-inventato")
    assert off["blocked"] is True and off["persisted"] is False
    _set_setting(db, SYNC_MODE_KEY, "shadow")
    db.commit()
    result = bootstrap_dry_run(db, centrals, actor="utente-inventato")
    assert result["dry_run"] is True and result["persisted"] is False
    assert result["automatic_merge"] is False
    assert result["proposals_by_strength"]["evident"] == 1
    assert result["gates"]["g2_primary_load"] == "future_gate_not_executed"
    # Zero scritture: nessuna proposta/mappa/run persistita dal dry-run.
    assert db.scalar(select(func.count()).select_from(
        IdentityBootstrapMapProposal)) == 0
    assert db.scalar(select(func.count()).select_from(IdentityUuidMap)) == 0
    assert db.scalar(select(func.count()).select_from(
        IdentityBootstrapRun)) == 0


def test_proposte_euristica_conservativa(db):
    local = _product(db, "Prodotto inventato", marca="Marca Inventata",
                     gusto="fragola")
    _alias(db, local)
    db.commit()
    _set_setting(db, SYNC_MODE_KEY, "shadow")
    db.commit()
    # Nome uguale ma attributo in conflitto: nessuna proposta.
    conflict = bootstrap_dry_run(db, [_central(
        _uuid(), "Prodotto inventato", brand="Marca Inventata",
        flavor="limone")], actor="utente-inventato")
    assert conflict["proposals"] == []
    # Solo nome uguale, attributi compatibili: proposta debole dichiarata.
    weak = bootstrap_dry_run(db, [_central(
        _uuid(), "Prodotto inventato", brand="Marca Inventata",
        flavor="fragola")], actor="utente-inventato")
    assert [p["strength"] for p in weak["proposals"]] == ["weak"]


def _generated_proposal(db):
    if get_sync_mode(db) == "off":
        _set_setting(db, SYNC_MODE_KEY, "shadow")
        db.commit()
    local = _product(db, "Prodotto inventato")
    _alias(db, local, code="A1")
    db.commit()
    central_uuid = _uuid()
    centrals = [_central(central_uuid, "Prodotto inventato", aliases=[
        {"normalized": "prodotto inventato",
         "supplier_code_normalized": "A1"}])]
    result = generate_map_proposals(db, centrals, actor="utente-inventato")
    assert result["created"] == 1
    proposal = db.scalars(select(IdentityBootstrapMapProposal)).first()
    return local, central_uuid, proposal


def test_genera_proposte_idempotente_e_rifiuto_non_riproposto(db):
    _set_setting(db, SYNC_MODE_KEY, "shadow")
    db.commit()
    local, central_uuid, proposal = _generated_proposal(db)
    again = generate_map_proposals(db, [_central(
        central_uuid, "Prodotto inventato", aliases=[
            {"normalized": "prodotto inventato",
             "supplier_code_normalized": "A1"}])], actor="utente-inventato")
    assert again["created"] == 0
    preview = preview_map_proposal(db, proposal)
    # In shadow l'approvazione è bloccata (solo proposta): blocchi dichiarati.
    assert "sync_not_on" in preview["impact"]["blockers"]
    rejected = reject_map_proposal(
        db, proposal, actor="utente-inventato",
        preview_token=preview["preview_token"])
    assert rejected["applied"] is False
    assert proposal.status == "rejected"
    # Coppia rifiutata: mai riproposta.
    result = generate_map_proposals(db, [_central(
        central_uuid, "Prodotto inventato", aliases=[
            {"normalized": "prodotto inventato",
             "supplier_code_normalized": "A1"}])], actor="utente-inventato")
    assert result["computed"] == 0
    assert list_map_proposals(db, status="all")["counts"]["rejected"] == 1


def test_approvazione_richiede_backup_e_applica_mappa(db):
    local, central_uuid, proposal = _generated_proposal(db)
    _enable_primary(db)
    preview = preview_map_proposal(db, proposal)
    assert "bootstrap_backup_required" in preview["impact"]["blockers"]
    with pytest.raises(ValueError, match="bootstrap_backup_required"):
        approve_map_proposal(db, proposal, actor="utente-inventato",
                             preview_token=preview["preview_token"])
    backup = create_verified_backup(db, actor="utente-inventato")
    assert backup["verified"] is True and backup["integrity"] == "ok"
    assert len(backup["sha256"]) == 64
    preview = preview_map_proposal(db, proposal)
    assert preview["impact"]["applicable"] is True
    with pytest.raises(ValueError, match="preview_token"):
        approve_map_proposal(db, proposal, actor="utente-inventato",
                             preview_token="token-non-valido")
    result = approve_map_proposal(db, proposal, actor="utente-inventato",
                                  preview_token=preview["preview_token"])
    assert result["applied"] is True and result["conflict"] is False
    assert str(local.uuid).lower() == central_uuid
    assert db.scalar(select(func.count()).select_from(IdentityUuidMap)) == 1
    decision = db.scalars(select(ProductMatchDecision).where(
        ProductMatchDecision.action == "bootstrap_map_approve")).first()
    assert decision is not None


def test_approvazione_target_occupato_conflitto_senza_ripuntamenti(db):
    local, central_uuid, proposal = _generated_proposal(db)
    target = _product(db, "Prodotto centrale inventato")
    target.uuid = central_uuid
    db.commit()
    _enable_primary(db)
    create_verified_backup(db, actor="utente-inventato")
    preview = preview_map_proposal(db, proposal)
    assert preview["impact"]["target_conflict_if_applied"] is True
    result = approve_map_proposal(db, proposal, actor="utente-inventato",
                                  preview_token=preview["preview_token"])
    assert result["applied"] is False and result["conflict"] is True
    assert proposal.status == "conflict"
    # Nessun ripuntamento parziale: il locale conserva il proprio UUID.
    db.refresh(local)
    assert str(local.uuid).lower() != central_uuid


def test_caricamento_checkpoint_e_start_fail_closed(db):
    assert load_checkpoint(db)["status"] == "not_started"
    with pytest.raises(ValueError, match="bootstrap_load_requires_sync_on"):
        start_primary_load(db, actor="utente-inventato")
    _enable_primary(db)
    with pytest.raises(ValueError, match="bootstrap_backup_required"):
        start_primary_load(db, actor="utente-inventato")
    create_verified_backup(db, actor="utente-inventato")
    db.add(IdentityOutbox(
        event_uuid=_uuid(), device_counter=1, entity_type="product",
        entity_uuid=_uuid(), change_type="upsert", base_revision=0,
        payload_json="{}", payload_hash="x" * 64, status="acked"))
    db.add(IdentityOutbox(
        event_uuid=_uuid(), device_counter=2, entity_type="product",
        entity_uuid=_uuid(), change_type="upsert", base_revision=0,
        payload_json="{}", payload_hash="y" * 64, status="pending"))
    db.commit()
    started = start_primary_load(db, actor="utente-inventato")
    assert started["status"] == "in_progress"
    assert started["checkpoint"]["acked"] == 1
    assert started["checkpoint"]["resumable"] is True
    assert started["gate_state"] == "future_gate_not_executed_here"
    # Ripresa idempotente: stesso run, nessun duplicato.
    resumed = start_primary_load(db, actor="utente-inventato")
    assert resumed["run_key"] == started["run_key"]


def test_diagnostica_wizard_e_csv(db):
    _set_setting(db, SYNC_MODE_KEY, "shadow")
    db.commit()
    _generated_proposal(db)
    diag = bootstrap_diagnostics(db)
    assert diag["primary_choice_automatic"] is False
    assert diag["proposals"]["proposed"] == 1
    assert diag["gates"] == {"g2_primary_load": "future_gate",
                             "g3_shadow_other_pcs": "future_gate"}
    report = build_data_quality_report(db)
    assert report["central_identity_sync"]["bootstrap"]["proposals"]["proposed"] == 1
    csv_text = data_quality_csv(report)
    assert "bootstrap_proposals" in csv_text
    assert "bootstrap_load_status" in csv_text


# ---------------------------------------------------------------------------
# Ruolo PC (D10), blocco import e normalizzazione (roadmap rielaborata)


def test_ruolo_pc_default_non_designato_import_consentito(db):
    role = get_pc_role(db)
    assert role["designated"] is False
    assert role["role"] is None
    assert role["import_allowed"] is True
    assert role["consultation_only"] is False
    assert role["import_authority"] == "administration"
    assert role["import_format"] == "XML FatturaPA"
    # Nessuna designazione: nessun blocco silenzioso.
    require_invoice_import_allowed(db)


def test_ruolo_pc_consultation_blocca_import_amministrazione_no(db):
    role = set_pc_role(db, "consultation", actor="utente-inventato")
    assert role["consultation_only"] is True
    assert role["import_allowed"] is False
    runs = db.scalars(select(IdentityBootstrapRun).where(
        IdentityBootstrapRun.kind == "pc_role")).all()
    assert len(runs) == 1
    assert json.loads(runs[0].summary_json)["role"] == "consultation"
    with pytest.raises(ValueError, match="invoice_import_admin_only"):
        require_invoice_import_allowed(db)
    role = set_pc_role(db, "administration", actor="utente-inventato")
    assert role["import_allowed"] is True
    require_invoice_import_allowed(db)


def test_ruolo_pc_invalido_e_attore_invalido(db):
    with pytest.raises(ValueError, match="pc_role_invalid"):
        set_pc_role(db, "magazzino", actor="utente-inventato")
    with pytest.raises(ValueError, match="actor_invalid"):
        set_pc_role(db, "consultation", actor="")
    assert get_pc_role(db)["designated"] is False


def test_inventario_leggero_altri_pc(db):
    product = _product(db, "Scatola inventata")
    db.add(ProductConfig(product_id=product.id))
    db.add(ProductReviewItem(
        fingerprint="f" * 64, case_type="alias_candidate",
        source_key="inventata:1", status="open"))
    db.commit()
    light = build_light_inventory(db)
    assert light["scope"] == "light_other_pc"
    assert light["read_only"] is True
    assert light["normalization"]["configs"] == 1
    assert light["normalization"]["products_missing_pieces"] == 1
    assert light["normalization"]["products_missing_content"] == 1
    assert light["identity_proposals"]["review_open"] == 1
    assert light["invoice_source"]["import_by_other_pcs"] is False
    assert light["invoice_source"]["other_pcs"] == "read_only_consultation"


def test_normalizzazione_completa_solo_mancanti_con_attribuzione(db):
    product = _product(db, "Scatola da cento")
    db.commit()
    result = complete_normalization(
        db, product_uuid=str(product.uuid), pieces_per_pack=10,
        normalization_unit="pezzo", actor="utente-inventato")
    assert result["status"] == "completed"
    assert result["applied"] == ["pieces_per_pack", "normalization_unit"]
    config = db.get(ProductConfig, product.id)
    assert float(config.pieces_per_pack) == 10
    assert config.normalization_unit == "pezzo"
    runs = db.scalars(select(IdentityBootstrapRun).where(
        IdentityBootstrapRun.kind == "normalization")).all()
    assert len(runs) == 1 and runs[0].status == "completed"
    # Secondo giro con gli stessi valori: niente da completare.
    again = complete_normalization(
        db, product_uuid=str(product.uuid), pieces_per_pack=10,
        actor="utente-inventato")
    assert again["status"] == "already_complete"


def test_normalizzazione_valore_diverso_conflitto_no_sovrascrittura(db):
    product = _product(db, "Scatola divergente")
    db.add(ProductConfig(product_id=product.id, pieces_per_pack=6))
    db.commit()
    result = complete_normalization(
        db, product_uuid=str(product.uuid), pieces_per_pack=12,
        actor="utente-inventato")
    assert result["status"] == "conflict"
    assert result["divergent"]["pieces_per_pack"] == {
        "current": 6.0, "proposed": 12.0}
    config = db.get(ProductConfig, product.id)
    assert float(config.pieces_per_pack) == 6  # invariato
    item = db.scalars(select(IdentityConflictItem).where(
        IdentityConflictItem.conflict_type == "config_divergent")).first()
    assert item is not None and item.status == "open"
    # Ripetere la proposta riusa lo stesso conflitto, non ne crea altri.
    complete_normalization(
        db, product_uuid=str(product.uuid), pieces_per_pack=12,
        actor="utente-inventato")
    items = db.scalars(select(IdentityConflictItem).where(
        IdentityConflictItem.conflict_type == "config_divergent")).all()
    assert len(items) == 1


def test_normalizzazione_errori_fail_closed(db):
    product = _product(db, "Prodotto archiviato", )
    product.status = "archived"
    db.commit()
    with pytest.raises(ValueError, match="product_not_active"):
        complete_normalization(
            db, product_uuid=str(product.uuid), pieces_per_pack=4,
            actor="utente-inventato")
    active = _product(db, "Prodotto attivo")
    db.commit()
    with pytest.raises(ValueError, match="normalization_empty"):
        complete_normalization(
            db, product_uuid=str(active.uuid), actor="utente-inventato")
    with pytest.raises(ValueError, match="pieces_per_pack_invalid"):
        complete_normalization(
            db, product_uuid=str(active.uuid), pieces_per_pack=-2,
            actor="utente-inventato")
    with pytest.raises(ValueError, match="content_unit_required"):
        complete_normalization(
            db, product_uuid=str(active.uuid), content_quantity=500,
            actor="utente-inventato")
    with pytest.raises(ValueError, match="product_uuid_invalid"):
        complete_normalization(
            db, product_uuid="non-un-uuid", pieces_per_pack=4,
            actor="utente-inventato")
    with pytest.raises(ValueError, match="product_not_found"):
        complete_normalization(
            db, product_uuid=_uuid(), pieces_per_pack=4,
            actor="utente-inventato")
