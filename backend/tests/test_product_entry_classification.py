"""Test persistenza/governo tipo voce (slice 2): tutti i dati sono inventati."""

import sqlite3

import pytest
from sqlalchemy import create_engine, select

from app.models import (
    Product,
    ProductEntryClassification,
    ProductEntryClassificationDecision,
)
from app.product_entry_classification import (
    classification_summary,
    effective_entry_type,
    get_entry_classification,
    refresh_all_classifications,
    refresh_classification,
    remove_entry_type_override,
    set_entry_type_override,
)
from app.product_entry_classifier import ENTRY_TYPE_PATTERN_VERSION, EntryType


def _product(db, name):
    product = Product(nome_canonico=name, nome_normalizzato=name.lower(), status="active")
    db.add(product)
    db.commit()
    db.refresh(product)
    return product


def test_automatic_classification_is_persisted_with_evidence(db):
    product = _product(db, "Quota fissa acquedotto dimostrativo")
    effective = get_entry_classification(db, product.id)
    assert effective is not None
    assert effective.entry_type is EntryType.UTILITY
    assert effective.source == "automatic"
    row = db.get(ProductEntryClassification, product.id)
    assert row is not None
    assert row.auto_entry_type == "utenza"
    assert row.auto_rule_id
    assert row.pattern_version == ENTRY_TYPE_PATTERN_VERSION
    assert row.source_name == product.nome_canonico
    assert row.override_entry_type is None


def test_override_prevails_and_survives_recalculation(db):
    product = _product(db, "Quota fissa acquedotto dimostrativo")
    decided = set_entry_type_override(
        db, product.id, EntryType.PRODUCT, actor="operatore dimostrativo", reason="Voce dimostrativa da catalogo"
    )
    db.commit()
    assert decided.entry_type is EntryType.PRODUCT
    assert decided.source == "override"
    assert decided.override_by == "operatore dimostrativo"

    # Il ricalcolo aggiorna la parte automatica ma non tocca l'override.
    refresh_classification(db, product)
    db.commit()
    row = db.get(ProductEntryClassification, product.id)
    assert row.auto_entry_type == "utenza"
    assert row.override_entry_type == "prodotto"
    assert effective_entry_type(db, product.id) is EntryType.PRODUCT


def test_remove_override_restores_automatic_class(db):
    product = _product(db, "Succo inventato alla pera 1 litro")
    set_entry_type_override(db, product.id, "servizio", actor="operatore dimostrativo")
    db.commit()
    assert effective_entry_type(db, product.id) is EntryType.SERVICE

    restored = remove_entry_type_override(db, product.id, actor="altro operatore dimostrativo")
    db.commit()
    assert restored.entry_type is EntryType.PRODUCT
    assert restored.source == "automatic"
    row = db.get(ProductEntryClassification, product.id)
    assert row.override_entry_type is None
    assert row.override_by is None

    decisions = db.scalars(
        select(ProductEntryClassificationDecision)
        .where(ProductEntryClassificationDecision.product_id == product.id)
        .order_by(ProductEntryClassificationDecision.id)
    ).all()
    assert [d.action for d in decisions] == ["set_override", "remove_override"]
    assert decisions[0].after_override == "servizio"
    assert decisions[1].before_override == "servizio"
    assert decisions[1].after_override is None


def test_override_requires_actor_and_valid_type(db):
    product = _product(db, "Detersivo inventato piatti 500 ml")
    with pytest.raises(ValueError):
        set_entry_type_override(db, product.id, EntryType.SERVICE, actor="  ")
    with pytest.raises(ValueError):
        set_entry_type_override(db, product.id, "categoria inventata", actor="operatore dimostrativo")
    with pytest.raises(ValueError):
        set_entry_type_override(db, 999_999, EntryType.SERVICE, actor="operatore dimostrativo")


def test_refresh_all_only_fills_missing_or_stale_and_preserves_overrides(db):
    utility = _product(db, "Oneri perequazione UI1 fognatura dimostrativa")
    food = _product(db, "Pasta inventata trafilata 500 g")
    set_entry_type_override(db, utility.id, EntryType.PRODUCT, actor="operatore dimostrativo")
    get_entry_classification(db, food.id)
    db.commit()

    first = refresh_all_classifications(db)
    db.commit()
    assert first["refreshed"] == 0  # già calcolate da get/set, coerenti con nome e versione
    row = db.get(ProductEntryClassification, utility.id)
    assert row.override_entry_type == "prodotto"

    # Nome cambiato -> riga stantia -> ricalcolata; override intatto.
    food.nome_canonico = "Imposta di bollo virtuale dimostrativa"
    db.commit()
    second = refresh_all_classifications(db)
    db.commit()
    assert second["refreshed"] == 1
    assert db.get(ProductEntryClassification, food.id).auto_entry_type == "fiscale"
    assert db.get(ProductEntryClassification, utility.id).override_entry_type == "prodotto"


def test_summary_counts_effective_and_automatic(db):
    _product(db, "Quota fissa acquedotto dimostrativo")
    service = _product(db, "Succo inventato alla pera 1 litro")
    set_entry_type_override(db, service.id, EntryType.SERVICE, actor="operatore dimostrativo")
    db.commit()
    refresh_all_classifications(db)
    db.commit()
    summary = classification_summary(db)
    assert summary["overrides"] == 1
    assert summary["effective_counts"]["utenza"] == 1
    assert summary["effective_counts"]["servizio"] == 1
    assert summary["automatic_counts"]["prodotto"] == 1
    assert summary["pattern_version"] == ENTRY_TYPE_PATTERN_VERSION


def test_migration_creates_governance_tables_on_existing_db(tmp_path, monkeypatch):
    from app import db_migrations
    from app.config import settings

    database = tmp_path / "eye-supremo.db"
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE audit_log (id INTEGER PRIMARY KEY, created_at TEXT)")
        connection.execute("CREATE TABLE sync_state (id INTEGER PRIMARY KEY, status TEXT)")
        connection.execute("CREATE TABLE user_profiles (id INTEGER PRIMARY KEY)")
        connection.execute(
            "CREATE TABLE products (id INTEGER PRIMARY KEY, nome_canonico VARCHAR(240))"
        )
        connection.execute(
            "INSERT INTO products (id, nome_canonico) VALUES (1, 'Nome inventato preesistente')"
        )
        connection.commit()
    engine = create_engine(f"sqlite:///{database}")

    first = db_migrations.run_safe_migrations(engine)
    second = db_migrations.run_safe_migrations(engine)

    assert "2026-12-18-01" in first["applied"]
    assert second["applied"] == []
    with sqlite3.connect(database) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "product_entry_classifications" in tables
        assert "product_entry_classification_decisions" in tables
        # La migrazione crea solo il contenitore: nessuna classificazione
        # applicata e nessun nome esistente toccato.
        assert connection.execute(
            "SELECT COUNT(*) FROM product_entry_classifications"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT nome_canonico FROM products WHERE id = 1"
        ).fetchone()[0] == "Nome inventato preesistente"
