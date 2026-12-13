"""Idempotent, local-first SQLite migrations for the desktop app."""
from __future__ import annotations

import logging
import sqlite3
import tempfile
import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy.engine import Engine

from .config import settings
from .normalization import normalize_row_price, normalize_text

log = logging.getLogger(__name__)


MIGRATIONS: tuple[tuple[str, str], ...] = (
    ("2026-10-20-01", "CREATE INDEX IF NOT EXISTS ix_audit_log_created_at ON audit_log(created_at)"),
    ("2026-10-20-02", "CREATE INDEX IF NOT EXISTS ix_sync_state_status ON sync_state(status)"),
    ("2026-10-29-01", "ALTER TABLE user_profiles ADD COLUMN can_view_reviews BOOLEAN NOT NULL DEFAULT 1"),
    # Passo in Python (nessun SQL): ricalcola unità e prezzo normalizzato di ogni riga con il nuovo normalizzatore.
    ("2026-11-09-01", "RECOMPUTE invoice_rows.prezzo_normalizzato"),
    # Passo in Python: schema additivo identità prodotti (Fase 1, PR 1).
    ("2026-12-13-01", "PRODUCT_IDENTITY_FOUNDATIONS"),
)

_NORMALIZED_PRICE_COLUMNS = {
    "id", "prezzo_unitario", "quantita", "unita_originale", "descrizione_originale",
    "unita_normalizzata", "prezzo_normalizzato",
}


def _recompute_normalized_prices(connection: sqlite3.Connection) -> int:
    """Ricalcola ``prezzo_normalizzato``/``unita_normalizzata`` con le regole attuali. Le descrizioni restano intatte."""
    table = connection.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='invoice_rows'").fetchone()
    if not table:
        return 0
    columns = {row[1] for row in connection.execute("PRAGMA table_info(invoice_rows)")}
    if not _NORMALIZED_PRICE_COLUMNS <= columns:
        return 0
    updates: list[tuple[str | None, float | None, int]] = []
    rows = connection.execute(
        "SELECT id, prezzo_unitario, quantita, unita_originale, descrizione_originale FROM invoice_rows"
    ).fetchall()
    for row_id, price, quantity, unit, description in rows:
        try:
            result = normalize_row_price(Decimal(str(price or 0)), Decimal(str(quantity or 0)), unit, description)
        except (InvalidOperation, ValueError):
            log.warning("Riga %s: prezzo normalizzato non ricalcolato (valori non numerici)", row_id)
            continue
        updates.append((result.unit, float(result.price) if result.price is not None else None, row_id))
    connection.executemany(
        "UPDATE invoice_rows SET unita_normalizzata = ?, prezzo_normalizzato = ? WHERE id = ?", updates
    )
    return len(updates)


def normalize_supplier_code(value: object) -> str | None:
    """Normalizzazione conservativa codice fornitore: trim/case/spazi, simboli conservati."""
    if value is None:
        return None
    normalized = " ".join(str(value).strip().upper().split())
    return normalized or None


def _table_exists(connection: sqlite3.Connection, table: str) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone() is not None


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    if not _table_exists(connection, table):
        return set()
    return {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}


def _add_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    if _table_exists(connection, table) and column not in _columns(connection, table):
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _create_index(connection: sqlite3.Connection, name: str, table: str, columns: tuple[str, ...], unique: bool = False) -> None:
    if _table_exists(connection, table) and set(columns) <= _columns(connection, table):
        unique_sql = "UNIQUE " if unique else ""
        connection.execute(
            f"CREATE {unique_sql}INDEX IF NOT EXISTS {name} ON {table}({', '.join(columns)})"
        )


def _product_identity_foundations(connection: sqlite3.Connection) -> dict[str, int]:
    """Schema additivo Fase 1: nessuna cancellazione e nessun cambio a descrizioni/totali.

    ``Base.metadata.create_all`` crea le nuove tabelle sulle installazioni reali;
    qui aggiungiamo le colonne alle tabelle esistenti e rendiamo la migrazione
    sicura anche su database parziali/di prova. I backfill semantici (gruppi e
    configurazioni legacy) stanno nel servizio applicativo idempotente.
    """
    product_columns = {
        "uuid": "VARCHAR(36)",
        "nome_normalizzato": "VARCHAR(300)",
        "gusto": "VARCHAR(120)",
        "contenuto_quantita": "NUMERIC(14, 4)",
        "contenuto_unita": "VARCHAR(20)",
        "pezzi_confezione": "INTEGER",
        "unita_vendita": "VARCHAR(30)",
        "status": "VARCHAR(20) NOT NULL DEFAULT 'active'",
        "merged_into_id": "INTEGER REFERENCES products(id)",
        "identity_state": "VARCHAR(20) NOT NULL DEFAULT 'provisional'",
        "source": "VARCHAR(40)",
        "created_at": "DATETIME",
        "updated_at": "DATETIME",
        "version": "INTEGER NOT NULL DEFAULT 1",
    }
    for column, definition in product_columns.items():
        _add_column(connection, "products", column, definition)

    alias_columns = {
        "uuid": "VARCHAR(36)",
        "supplier_id": "INTEGER REFERENCES suppliers(id)",
        "supplier_code": "VARCHAR(120)",
        "supplier_code_normalized": "VARCHAR(120)",
        "scope": "VARCHAR(20) NOT NULL DEFAULT 'global'",
        "status": "VARCHAR(20) NOT NULL DEFAULT 'suggested'",
        "method": "VARCHAR(60)",
        "score": "NUMERIC(5, 4)",
        "algorithm_version": "VARCHAR(40)",
        "evidence_json": "TEXT",
        "decided_by": "VARCHAR(80)",
        "decided_at": "DATETIME",
        "valid_from": "DATE",
        "valid_to": "DATE",
        "created_at": "DATETIME",
        "updated_at": "DATETIME",
        "version": "INTEGER NOT NULL DEFAULT 1",
    }
    for column, definition in alias_columns.items():
        _add_column(connection, "product_aliases", column, definition)

    _add_column(connection, "invoice_rows", "codice_articolo_fornitore", "VARCHAR(120)")
    _add_column(connection, "invoice_rows", "codice_articolo_normalizzato", "VARCHAR(120)")

    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS invoice_row_matches (
            id INTEGER PRIMARY KEY,
            invoice_row_id INTEGER NOT NULL UNIQUE REFERENCES invoice_rows(id) ON DELETE CASCADE,
            product_id INTEGER REFERENCES products(id),
            alias_id INTEGER REFERENCES product_aliases(id),
            status VARCHAR(30) NOT NULL DEFAULT 'unmatched',
            method VARCHAR(60) NOT NULL DEFAULT 'legacy_unknown',
            score NUMERIC(5, 4),
            algorithm_version VARCHAR(40),
            evidence_json TEXT,
            decided_by VARCHAR(80),
            decided_at DATETIME,
            created_at DATETIME,
            updated_at DATETIME,
            version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS product_match_decisions (
            id INTEGER PRIMARY KEY,
            uuid VARCHAR(36) NOT NULL UNIQUE,
            action VARCHAR(40) NOT NULL,
            actor VARCHAR(80) NOT NULL DEFAULT 'system',
            reason TEXT,
            source_key VARCHAR(300),
            product_id INTEGER REFERENCES products(id),
            related_product_id INTEGER REFERENCES products(id),
            alias_id INTEGER REFERENCES product_aliases(id),
            before_json TEXT,
            after_json TEXT,
            evidence_json TEXT,
            algorithm_version VARCHAR(40),
            idempotency_key VARCHAR(120) UNIQUE,
            undo_of_id INTEGER REFERENCES product_match_decisions(id),
            created_at DATETIME
        );
        CREATE TABLE IF NOT EXISTS product_relationships (
            id INTEGER PRIMARY KEY,
            uuid VARCHAR(36) NOT NULL UNIQUE,
            source_product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            target_product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            relation_type VARCHAR(30) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'suggested',
            method VARCHAR(60),
            score NUMERIC(5, 4),
            evidence_json TEXT,
            decided_by VARCHAR(80),
            decided_at DATETIME,
            created_at DATETIME,
            updated_at DATETIME,
            version INTEGER NOT NULL DEFAULT 1,
            UNIQUE(source_product_id, target_product_id, relation_type)
        );
        CREATE TABLE IF NOT EXISTS product_review_items (
            id INTEGER PRIMARY KEY,
            fingerprint VARCHAR(64) NOT NULL UNIQUE,
            case_type VARCHAR(40) NOT NULL,
            source_key VARCHAR(300) NOT NULL,
            supplier_id INTEGER REFERENCES suppliers(id),
            candidate_product_id INTEGER REFERENCES products(id),
            related_product_id INTEGER REFERENCES products(id),
            status VARCHAR(20) NOT NULL DEFAULT 'open',
            score NUMERIC(5, 4),
            confidence_band VARCHAR(20) NOT NULL DEFAULT 'low',
            reasons_json TEXT,
            impact_spend_eur NUMERIC(14, 2) NOT NULL DEFAULT 0,
            impact_rows INTEGER NOT NULL DEFAULT 0,
            impact_suppliers INTEGER NOT NULL DEFAULT 0,
            impact_hotels INTEGER NOT NULL DEFAULT 0,
            last_seen_at DATETIME,
            priority_score NUMERIC(14, 4) NOT NULL DEFAULT 0,
            snoozed_until DATETIME,
            decision_id INTEGER REFERENCES product_match_decisions(id),
            algorithm_version VARCHAR(40) NOT NULL DEFAULT 'foundation-v1',
            created_at DATETIME,
            updated_at DATETIME,
            version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS product_configs (
            product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
            display_name VARCHAR(300),
            manufacturer VARCHAR(180),
            category VARCHAR(100),
            subcategory VARCHAR(100),
            pieces_per_pack NUMERIC(14, 4),
            normalization_unit VARCHAR(30),
            source_name_legacy VARCHAR(300),
            created_at DATETIME,
            updated_at DATETIME,
            version INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE IF NOT EXISTS product_tracking (
            product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
            enabled BOOLEAN NOT NULL DEFAULT 1,
            source_name_legacy VARCHAR(300),
            created_at DATETIME,
            updated_at DATETIME,
            version INTEGER NOT NULL DEFAULT 1
        );
        """
    )

    now = datetime.now().isoformat(timespec="seconds")
    counts = {"products_uuid": 0, "aliases_uuid": 0, "invoice_row_codes": 0}
    if _table_exists(connection, "products"):
        columns = _columns(connection, "products")
        if {"id", "uuid", "nome_canonico", "nome_normalizzato"} <= columns:
            for product_id, product_uuid, name, normalized in connection.execute(
                "SELECT id, uuid, nome_canonico, nome_normalizzato FROM products"
            ).fetchall():
                new_uuid = product_uuid or str(uuid.uuid4())
                if not product_uuid:
                    counts["products_uuid"] += 1
                connection.execute(
                    """
                    UPDATE products
                    SET uuid = ?, nome_normalizzato = ?,
                        status = COALESCE(NULLIF(status, ''), 'active'),
                        identity_state = COALESCE(NULLIF(identity_state, ''), 'provisional'),
                        source = COALESCE(source, 'legacy_product'),
                        created_at = COALESCE(created_at, ?),
                        updated_at = COALESCE(updated_at, ?),
                        version = COALESCE(version, 1)
                    WHERE id = ?
                    """,
                    (new_uuid, normalized or normalize_text(name or ""), now, now, product_id),
                )
    if _table_exists(connection, "product_aliases"):
        columns = _columns(connection, "product_aliases")
        if {"id", "uuid", "confirmed", "status", "scope"} <= columns:
            for alias_id, alias_uuid, confirmed in connection.execute(
                "SELECT id, uuid, confirmed FROM product_aliases"
            ).fetchall():
                new_uuid = alias_uuid or str(uuid.uuid4())
                if not alias_uuid:
                    counts["aliases_uuid"] += 1
                status = "confirmed" if confirmed else "suggested"
                connection.execute(
                    """
                    UPDATE product_aliases
                    SET uuid = ?, scope = COALESCE(NULLIF(scope, ''), 'global'),
                        status = ?, method = COALESCE(method, 'legacy_alias'),
                        created_at = COALESCE(created_at, ?),
                        updated_at = COALESCE(updated_at, ?),
                        version = COALESCE(version, 1)
                    WHERE id = ?
                    """,
                    (new_uuid, status, now, now, alias_id),
                )
    if _table_exists(connection, "invoice_rows"):
        columns = _columns(connection, "invoice_rows")
        if {"id", "codice_articolo_fornitore", "codice_articolo_normalizzato"} <= columns:
            rows = connection.execute(
                """
                SELECT id, codice_articolo_fornitore FROM invoice_rows
                WHERE codice_articolo_fornitore IS NOT NULL
                  AND TRIM(codice_articolo_fornitore) != ''
                  AND (codice_articolo_normalizzato IS NULL OR codice_articolo_normalizzato = '')
                """
            ).fetchall()
            for row_id, code in rows:
                connection.execute(
                    "UPDATE invoice_rows SET codice_articolo_normalizzato = ? WHERE id = ?",
                    (normalize_supplier_code(code), row_id),
                )
            counts["invoice_row_codes"] = len(rows)

    if _table_exists(connection, "settings"):
        connection.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES ('product_identity_v1_mode', 'off')"
        )

    for name, table, columns, unique in (
        ("ix_products_uuid", "products", ("uuid",), True),
        ("ix_products_nome_normalizzato", "products", ("nome_normalizzato",), False),
        ("ix_products_status", "products", ("status",), False),
        ("ix_products_status_normalized", "products", ("status", "nome_normalizzato"), False),
        ("ix_products_identity_attrs", "products", ("marca", "gusto", "contenuto_unita", "contenuto_quantita"), False),
        ("ix_product_aliases_uuid", "product_aliases", ("uuid",), True),
        ("ix_product_aliases_supplier_id", "product_aliases", ("supplier_id",), False),
        ("ix_product_aliases_supplier_code_normalized", "product_aliases", ("supplier_code_normalized",), False),
        ("ix_product_aliases_scope", "product_aliases", ("scope",), False),
        ("ix_product_aliases_status", "product_aliases", ("status",), False),
        ("ix_product_aliases_method", "product_aliases", ("method",), False),
        ("ix_product_aliases_supplier_code_status", "product_aliases", ("supplier_id", "supplier_code_normalized", "status"), False),
        ("ix_product_aliases_normalized_status", "product_aliases", ("normalized", "status"), False),
        ("ix_product_aliases_product_status", "product_aliases", ("product_id", "status"), False),
        ("ix_invoice_rows_codice_articolo_normalizzato", "invoice_rows", ("codice_articolo_normalizzato",), False),
        ("ix_invoice_row_matches_invoice_row_id", "invoice_row_matches", ("invoice_row_id",), True),
        ("ix_invoice_row_matches_product_id", "invoice_row_matches", ("product_id",), False),
        ("ix_invoice_row_matches_alias_id", "invoice_row_matches", ("alias_id",), False),
        ("ix_invoice_row_matches_status", "invoice_row_matches", ("status",), False),
        ("ix_invoice_row_matches_method", "invoice_row_matches", ("method",), False),
        ("ix_product_match_decisions_uuid", "product_match_decisions", ("uuid",), True),
        ("ix_product_match_decisions_action", "product_match_decisions", ("action",), False),
        ("ix_product_match_decisions_source_key", "product_match_decisions", ("source_key",), False),
        ("ix_product_match_decisions_product_id", "product_match_decisions", ("product_id",), False),
        ("ix_product_match_decisions_related_product_id", "product_match_decisions", ("related_product_id",), False),
        ("ix_product_match_decisions_alias_id", "product_match_decisions", ("alias_id",), False),
        ("ix_product_match_decisions_idempotency_key", "product_match_decisions", ("idempotency_key",), True),
        ("ix_product_match_decisions_undo_of_id", "product_match_decisions", ("undo_of_id",), False),
        ("ix_product_match_decisions_created_at", "product_match_decisions", ("created_at",), False),
        ("ix_product_relationships_uuid", "product_relationships", ("uuid",), True),
        ("ix_product_relationships_source_product_id", "product_relationships", ("source_product_id",), False),
        ("ix_product_relationships_target_product_id", "product_relationships", ("target_product_id",), False),
        ("ix_product_relationships_relation_type", "product_relationships", ("relation_type",), False),
        ("ix_product_relationships_status", "product_relationships", ("status",), False),
        ("ix_product_review_items_fingerprint", "product_review_items", ("fingerprint",), True),
        ("ix_product_review_items_case_type", "product_review_items", ("case_type",), False),
        ("ix_product_review_items_source_key", "product_review_items", ("source_key",), False),
        ("ix_product_review_items_supplier_id", "product_review_items", ("supplier_id",), False),
        ("ix_product_review_items_candidate_product_id", "product_review_items", ("candidate_product_id",), False),
        ("ix_product_review_items_related_product_id", "product_review_items", ("related_product_id",), False),
        ("ix_product_review_items_status", "product_review_items", ("status",), False),
        ("ix_product_review_items_confidence_band", "product_review_items", ("confidence_band",), False),
        ("ix_product_review_items_priority_score", "product_review_items", ("priority_score",), False),
        ("ix_product_review_items_decision_id", "product_review_items", ("decision_id",), False),
        ("ix_product_configs_source_name_legacy", "product_configs", ("source_name_legacy",), False),
        ("ix_product_tracking_enabled", "product_tracking", ("enabled",), False),
        ("ix_product_tracking_source_name_legacy", "product_tracking", ("source_name_legacy",), False),
    ):
        _create_index(connection, name, table, columns, unique)
    return counts



def _sqlite_path(engine: Engine) -> Path | None:
    if engine.url.get_backend_name() != "sqlite" or not engine.url.database:
        return None
    if engine.url.database == ":memory:":
        return None
    return Path(engine.url.database).resolve()


def _backup_database(path: Path) -> Path | None:
    if not path.exists() or path.stat().st_size == 0:
        return None
    target_dir = settings.data_dir / "backups" / "migrations"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"pre-migration-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.db"
    with tempfile.NamedTemporaryFile(suffix=".db", dir=target_dir, delete=False) as temporary:
        temporary_path = Path(temporary.name)
    try:
        source = sqlite3.connect(path)
        destination = sqlite3.connect(temporary_path)
        try:
            source.backup(destination)
            if destination.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise RuntimeError("Il backup pre-migrazione non ha superato il controllo integrità")
        finally:
            destination.close()
            source.close()
        temporary_path.replace(target)
        return target
    finally:
        temporary_path.unlink(missing_ok=True)


def run_safe_migrations(engine: Engine) -> dict[str, object]:
    """Apply pending migrations only after a verified SQLite snapshot."""
    path = _sqlite_path(engine)
    if path is None:
        return {"backend": engine.url.get_backend_name(), "applied": [], "backup": None}

    with sqlite3.connect(path) as connection:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        applied = {
            row[0]
            for row in connection.execute("SELECT version FROM schema_migrations")
        } if table else set()
        pending = [(version, sql) for version, sql in MIGRATIONS if version not in applied]

    backup = _backup_database(path) if pending else None
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        for version, sql in pending:
            # Base.metadata.create_all runs before these migrations. On a new
            # installation the ORM may therefore have already created a newly
            # introduced column, while existing databases still need ALTER.
            if version == "2026-10-29-01":
                columns = {row[1] for row in connection.execute("PRAGMA table_info(user_profiles)")}
                if columns and "can_view_reviews" not in columns:
                    connection.execute(sql)
            elif version == "2026-11-09-01":
                log.info("Migrazione %s: ricalcolate %s righe", version, _recompute_normalized_prices(connection))
            elif version == "2026-12-13-01":
                fk_before = len(connection.execute("PRAGMA foreign_key_check").fetchall())
                counts = _product_identity_foundations(connection)
                fk_after = len(connection.execute("PRAGMA foreign_key_check").fetchall())
                if fk_after > fk_before:
                    raise RuntimeError("Migrazione identità prodotti: nuove violazioni foreign key")
                if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise RuntimeError("Migrazione identità prodotti: controllo integrità fallito")
                log.info("Migrazione %s: fondazioni identità prodotti %s", version, counts)
            else:
                connection.execute(sql)
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (version, datetime.now().isoformat(timespec="seconds")),
            )
        connection.commit()
    return {"backend": "sqlite", "applied": [version for version, _ in pending], "backup": str(backup) if backup else None}
