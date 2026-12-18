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
    # Correzioni review PR #149: unicità alias per ambito/fornitore/codice.
    # Riesegue le fondazioni idempotenti anche su DB che hanno già la -01.
    ("2026-12-13-02", "PRODUCT_IDENTITY_FOUNDATIONS"),
    # C2: outbox locale + stato revisioni centrali (additivo, flag off).
    ("2026-12-15-01", "CENTRAL_IDENTITY_SYNC_C2"),
    # Correzione revisione C2: claim atomico push + indici dipendenze.
    ("2026-12-15-02", "CENTRAL_IDENTITY_SYNC_C2"),
    # Riverifica C2: ultimo payload ackato per tombstone/downgrade snapshot.
    ("2026-12-15-03", "CENTRAL_IDENTITY_SYNC_C2"),
    # C3: inbox pull + mappa UUID (additivo, nessuna applicazione se off).
    ("2026-12-16-01", "CENTRAL_IDENTITY_SYNC_C3"),
    # C4: coda conflitti locale (additivo, nessuna risoluzione automatica).
    ("2026-12-16-02", "CENTRAL_IDENTITY_SYNC_C4"),
    # C5: run bootstrap + proposte mappa UUID (additivo, solo proposte).
    ("2026-12-16-03", "CENTRAL_IDENTITY_SYNC_C5"),
    # Nomi e valori slice 2: persistenza governata del tipo voce (additivo,
    # nessuna classificazione applicata e nessuna superficie collegata).
    ("2026-12-18-01", "ENTRY_TYPE_CLASSIFICATIONS"),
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


def _dedupe_uuids(connection: sqlite3.Connection, table: str) -> int:
    """UUID duplicati in un DB parziale: rigenerali invece di fallire a ogni avvio."""
    if not {"id", "uuid"} <= _columns(connection, table):
        return 0
    seen: set[str] = set()
    repaired = 0
    for row_id, value in connection.execute(
        f"SELECT id, uuid FROM {table} WHERE uuid IS NOT NULL AND uuid != '' ORDER BY id"
    ).fetchall():
        if value in seen:
            connection.execute(
                f"UPDATE {table} SET uuid = ? WHERE id = ?", (str(uuid.uuid4()), row_id)
            )
            repaired += 1
        else:
            seen.add(value)
    return repaired


_ALIAS_TABLE_SQL = """
CREATE TABLE product_aliases (
    id INTEGER PRIMARY KEY,
    uuid VARCHAR(36),
    product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    supplier_id INTEGER REFERENCES suppliers(id),
    descrizione VARCHAR(300) NOT NULL,
    normalized VARCHAR(300) NOT NULL,
    supplier_code VARCHAR(500),
    supplier_code_normalized VARCHAR(500),
    scope VARCHAR(20) NOT NULL DEFAULT 'global',
    status VARCHAR(20) NOT NULL DEFAULT 'suggested',
    confirmed BOOLEAN NOT NULL DEFAULT 0,
    method VARCHAR(60),
    score NUMERIC(5, 4),
    algorithm_version VARCHAR(40),
    evidence_json TEXT,
    decided_by VARCHAR(80),
    decided_at DATETIME,
    valid_from DATE,
    valid_to DATE,
    created_at DATETIME,
    updated_at DATETIME,
    version INTEGER NOT NULL DEFAULT 1
)
"""

_ALIAS_COLUMNS = (
    "id", "uuid", "product_id", "supplier_id", "descrizione", "normalized",
    "supplier_code", "supplier_code_normalized", "scope", "status", "confirmed",
    "method", "score", "algorithm_version", "evidence_json", "decided_by",
    "decided_at", "valid_from", "valid_to", "created_at", "updated_at", "version",
)


def _rebuild_product_aliases_if_needed(connection: sqlite3.Connection) -> bool:
    """Rimuove UNIQUE(product_id, normalized) ricreando la tabella.

    Il vecchio vincolo impediva alias supplier-scoped e globale+supplier per
    la stessa descrizione. La copia è transazionale (gestita dal chiamante) e
    preserva id e riferimenti da invoice_row_matches.
    """
    if not _table_exists(connection, "product_aliases"):
        return False
    needs_rebuild = False
    for index in connection.execute("PRAGMA index_list(product_aliases)").fetchall():
        # index_list: seq, name, unique, origin, partial
        if not index[2]:
            continue
        columns = [
            row[2]
            for row in connection.execute(f"PRAGMA index_info({index[1]})").fetchall()
        ]
        if columns == ["product_id", "normalized"]:
            needs_rebuild = True
            break
    if not needs_rebuild:
        return False
    existing = _columns(connection, "product_aliases")
    common = [column for column in _ALIAS_COLUMNS if column in existing]
    connection.execute("PRAGMA legacy_alter_table = ON")
    try:
        connection.execute(
            "ALTER TABLE product_aliases RENAME TO product_aliases_old_identity"
        )
        connection.execute(_ALIAS_TABLE_SQL)
        column_list = ", ".join(common)
        connection.execute(
            f"INSERT INTO product_aliases ({column_list}) "
            f"SELECT {column_list} FROM product_aliases_old_identity"
        )
        connection.execute("DROP TABLE product_aliases_old_identity")
    finally:
        connection.execute("PRAGMA legacy_alter_table = OFF")
    return True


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
        "supplier_code": "VARCHAR(500)",
        "supplier_code_normalized": "VARCHAR(500)",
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

    _add_column(connection, "invoice_rows", "codice_articolo_fornitore", "VARCHAR(500)")
    _add_column(connection, "invoice_rows", "codice_articolo_normalizzato", "VARCHAR(500)")

    for statement in """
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
        """.split(";"):
        if statement.strip():
            connection.execute(statement)

    now = datetime.now().isoformat(timespec="seconds")
    counts = {
        "products_uuid": 0,
        "aliases_uuid": 0,
        "invoice_row_codes": 0,
        "duplicate_uuids_repaired": _dedupe_uuids(connection, "products")
        + _dedupe_uuids(connection, "product_aliases"),
        "alias_table_rebuilt": int(_rebuild_product_aliases_if_needed(connection)),
    }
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
            for alias_id, alias_uuid, confirmed, status, scope, supplier_id, code in connection.execute(
                "SELECT id, uuid, confirmed, status, scope, supplier_id, supplier_code "
                "FROM product_aliases"
            ).fetchall():
                new_uuid = alias_uuid or str(uuid.uuid4())
                if not alias_uuid:
                    counts["aliases_uuid"] += 1
                # Mai sovrascrivere stato/ambito già decisi (rejected/supplier...).
                # Eccezione: schema pre-PR1, dove status/scope sono appena stati
                # aggiunti con default suggested/global e confirmed è la fonte.
                effective_status = status or ("confirmed" if confirmed else "suggested")
                if effective_status == "suggested" and confirmed:
                    effective_status = "confirmed"
                effective_scope = scope or ("supplier" if supplier_id else "global")
                if effective_scope == "global" and supplier_id:
                    effective_scope = "supplier"
                connection.execute(
                    """
                    UPDATE product_aliases
                    SET uuid = ?, scope = ?, status = ?, confirmed = ?,
                        method = COALESCE(method, 'legacy_alias'),
                        supplier_code_normalized = CASE
                            WHEN supplier_code IS NOT NULL AND TRIM(supplier_code) != ''
                            THEN ? ELSE supplier_code_normalized END,
                        created_at = COALESCE(created_at, ?),
                        updated_at = COALESCE(updated_at, ?),
                        version = COALESCE(version, 1)
                    WHERE id = ?
                    """,
                    (
                        new_uuid,
                        effective_scope,
                        effective_status,
                        1 if effective_status == "confirmed" else 0,
                        normalize_supplier_code(code),
                        now,
                        now,
                        alias_id,
                    ),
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
        # C7/G5: lo switch del catalogo online a UUID resta spento finché
        # Domenico non approva il gate G5 (default = catalogo per nome v1).
        connection.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES ('central_catalog_uuid_mode', 'name')"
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
    if _table_exists(connection, "product_aliases") and {
        "product_id", "normalized", "scope", "supplier_id", "supplier_code_normalized"
    } <= _columns(connection, "product_aliases"):
        duplicates = connection.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT 1 FROM product_aliases
                GROUP BY product_id, normalized, scope,
                         COALESCE(supplier_id, -1),
                         COALESCE(supplier_code_normalized, '')
                HAVING COUNT(*) > 1
            )
            """
        ).fetchone()[0]
        if duplicates:
            raise RuntimeError(
                "Migrazione identità prodotti: alias duplicati nello stesso "
                f"ambito/fornitore/codice ({duplicates} gruppi); correggerli prima di riprovare"
            )
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_product_aliases_identity_scope "
            "ON product_aliases(product_id, normalized, scope, "
            "COALESCE(supplier_id, -1), COALESCE(supplier_code_normalized, ''))"
        )
    return counts


def _central_identity_sync_c3(connection: sqlite3.Connection) -> dict[str, int]:
    """Tabelle inbox pull e mappa UUID C3; ripetibile, solo additivo."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_inbox (
            id INTEGER PRIMARY KEY,
            event_uuid VARCHAR(36) NOT NULL UNIQUE,
            central_seq INTEGER NOT NULL UNIQUE,
            entity_type VARCHAR(30) NOT NULL,
            entity_uuid VARCHAR(36) NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0,
            change_type VARCHAR(30) NOT NULL,
            payload_json TEXT NOT NULL,
            actor VARCHAR(120),
            device_id VARCHAR(36),
            status VARCHAR(24) NOT NULL DEFAULT 'applied',
            error_code VARCHAR(120),
            received_at DATETIME,
            applied_at DATETIME
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_uuid_map (
            id INTEGER PRIMARY KEY,
            local_uuid VARCHAR(36) NOT NULL,
            central_uuid VARCHAR(36) NOT NULL,
            device_id VARCHAR(36),
            reason VARCHAR(40) NOT NULL DEFAULT 'human_merge',
            decided_by VARCHAR(120),
            created_at DATETIME,
            CONSTRAINT uq_identity_uuid_map_local_device UNIQUE (local_uuid, device_id)
        )
        """
    )
    for name, table, columns, unique in (
        ("ix_identity_inbox_event_uuid", "identity_inbox", ("event_uuid",), True),
        ("ix_identity_inbox_central_seq", "identity_inbox", ("central_seq",), True),
        ("ix_identity_inbox_status", "identity_inbox", ("status",), False),
        ("ix_identity_inbox_entity", "identity_inbox", ("entity_type", "entity_uuid"), False),
        ("ix_identity_uuid_map_local", "identity_uuid_map", ("local_uuid",), False),
        ("ix_identity_uuid_map_central", "identity_uuid_map", ("central_uuid",), False),
    ):
        _create_index(connection, name, table, columns, unique)
    return {"identity_inbox": 1, "identity_uuid_map": 1}


def _central_identity_sync_c4(connection: sqlite3.Connection) -> dict[str, int]:
    """Tabella coda conflitti locale C4; ripetibile, solo additivo."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_conflicts_local (
            id INTEGER PRIMARY KEY,
            conflict_key VARCHAR(200) NOT NULL UNIQUE,
            source VARCHAR(20) NOT NULL,
            central_conflict_id INTEGER,
            conflict_type VARCHAR(60) NOT NULL,
            entity_type VARCHAR(30) NOT NULL,
            entity_key VARCHAR(200) NOT NULL,
            entity_uuid VARCHAR(36),
            incumbent_json TEXT,
            challenger_json TEXT,
            status VARCHAR(24) NOT NULL DEFAULT 'open',
            resolution VARCHAR(40),
            resolution_decision_uuid VARCHAR(36),
            proposal_json TEXT,
            created_at DATETIME,
            updated_at DATETIME,
            resolved_at DATETIME,
            resolved_by VARCHAR(120)
        )
        """
    )
    for name, table, columns, unique in (
        ("ix_identity_conflicts_local_key", "identity_conflicts_local", ("conflict_key",), True),
        ("ix_identity_conflicts_local_status", "identity_conflicts_local", ("status",), False),
        ("ix_identity_conflicts_local_central", "identity_conflicts_local", ("central_conflict_id",), False),
        ("ix_identity_conflicts_local_type", "identity_conflicts_local", ("conflict_type",), False),
    ):
        _create_index(connection, name, table, columns, unique)
    return {"identity_conflicts_local": 1}


def _central_identity_sync_c5(connection: sqlite3.Connection) -> dict[str, int]:
    """Tabelle bootstrap guidato C5; ripetibile, solo additivo."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_bootstrap_runs (
            id INTEGER PRIMARY KEY,
            run_key VARCHAR(36) NOT NULL UNIQUE,
            kind VARCHAR(30) NOT NULL,
            status VARCHAR(24) NOT NULL DEFAULT 'started',
            actor VARCHAR(120),
            checkpoint_json TEXT,
            summary_json TEXT,
            created_at DATETIME,
            updated_at DATETIME
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_bootstrap_map_proposals (
            id INTEGER PRIMARY KEY,
            proposal_key VARCHAR(200) NOT NULL UNIQUE,
            local_uuid VARCHAR(36) NOT NULL,
            central_uuid VARCHAR(36) NOT NULL,
            evidence_json TEXT,
            strength VARCHAR(20) NOT NULL DEFAULT 'candidate',
            status VARCHAR(24) NOT NULL DEFAULT 'proposed',
            decided_by VARCHAR(120),
            decision_uuid VARCHAR(36),
            created_at DATETIME,
            updated_at DATETIME,
            decided_at DATETIME
        )
        """
    )
    for name, table, columns, unique in (
        ("ix_identity_bootstrap_runs_key", "identity_bootstrap_runs", ("run_key",), True),
        ("ix_identity_bootstrap_runs_kind", "identity_bootstrap_runs", ("kind",), False),
        ("ix_identity_bootstrap_runs_status", "identity_bootstrap_runs", ("status",), False),
        ("ix_identity_bootstrap_map_proposals_key", "identity_bootstrap_map_proposals", ("proposal_key",), True),
        ("ix_identity_bootstrap_map_proposals_local", "identity_bootstrap_map_proposals", ("local_uuid",), False),
        ("ix_identity_bootstrap_map_proposals_central", "identity_bootstrap_map_proposals", ("central_uuid",), False),
        ("ix_identity_bootstrap_map_proposals_status", "identity_bootstrap_map_proposals", ("status",), False),
    ):
        _create_index(connection, name, table, columns, unique)
    return {"identity_bootstrap_runs": 1, "identity_bootstrap_map_proposals": 1}


def _entry_type_classifications(connection: sqlite3.Connection) -> dict[str, int]:
    """Tabelle tipo voce governato (slice 2 «Nomi e valori»); ripetibile, solo additivo.

    Crea soltanto il contenitore: nessuna classificazione viene calcolata o
    applicata dalla migrazione e nessuna descrizione viene toccata.
    """
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS product_entry_classifications (
            product_id INTEGER PRIMARY KEY REFERENCES products(id) ON DELETE CASCADE,
            auto_entry_type VARCHAR(30) NOT NULL,
            auto_rule_id VARCHAR(80) NOT NULL,
            auto_matched_pattern VARCHAR(300),
            pattern_version VARCHAR(40) NOT NULL,
            source_name VARCHAR(300) NOT NULL,
            computed_at DATETIME,
            override_entry_type VARCHAR(30),
            override_by VARCHAR(80),
            override_reason TEXT,
            override_at DATETIME,
            created_at DATETIME,
            updated_at DATETIME,
            version INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS product_entry_classification_decisions (
            id INTEGER PRIMARY KEY,
            uuid VARCHAR(36) NOT NULL UNIQUE,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            action VARCHAR(30) NOT NULL,
            actor VARCHAR(80) NOT NULL,
            reason TEXT,
            before_override VARCHAR(30),
            after_override VARCHAR(30),
            created_at DATETIME
        )
        """
    )
    for name, table, columns, unique in (
        ("ix_product_entry_classifications_auto", "product_entry_classifications", ("auto_entry_type",), False),
        ("ix_product_entry_classifications_override", "product_entry_classifications", ("override_entry_type",), False),
        ("ix_product_entry_classification_decisions_uuid", "product_entry_classification_decisions", ("uuid",), True),
        ("ix_product_entry_classification_decisions_product", "product_entry_classification_decisions", ("product_id",), False),
        ("ix_product_entry_classification_decisions_action", "product_entry_classification_decisions", ("action",), False),
    ):
        _create_index(connection, name, table, columns, unique)
    return {"product_entry_classifications": 1, "product_entry_classification_decisions": 1}


def _central_identity_sync_c2(connection: sqlite3.Connection) -> dict[str, int]:
    """Tabelle outbox/stato C2 e flag sync default off; ripetibile."""
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_outbox (
            id INTEGER PRIMARY KEY,
            event_uuid VARCHAR(36) NOT NULL UNIQUE,
            device_counter INTEGER NOT NULL UNIQUE,
            entity_type VARCHAR(30) NOT NULL,
            entity_uuid VARCHAR(36) NOT NULL,
            change_type VARCHAR(30) NOT NULL,
            base_revision INTEGER NOT NULL DEFAULT 0,
            actor VARCHAR(120),
            payload_json TEXT NOT NULL,
            payload_hash VARCHAR(64) NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            next_attempt_at DATETIME,
            last_error_code VARCHAR(120),
            central_seq INTEGER,
            central_revision INTEGER,
            conflict_id INTEGER,
            created_at DATETIME,
            updated_at DATETIME,
            acked_at DATETIME,
            claim_token VARCHAR(36),
            claimed_at DATETIME,
            device_id VARCHAR(36),
            shipping_counter INTEGER,
            shipping_actor VARCHAR(120),
            recoverable_evidence_at DATETIME,
            recoverable_evidence_key VARCHAR(64)
        )
        """
    )
    columns = {row[1] for row in connection.execute("PRAGMA table_info(identity_outbox)")}
    for column, definition in (("claim_token", "VARCHAR(36)"), ("claimed_at", "DATETIME"), ("device_id", "VARCHAR(36)"), ("shipping_counter", "INTEGER"), ("shipping_actor", "VARCHAR(120)"), ("recoverable_evidence_at", "DATETIME"), ("recoverable_evidence_key", "VARCHAR(64)")):
        if column not in columns:
            connection.execute(f"ALTER TABLE identity_outbox ADD COLUMN {column} {definition}")
    # Backfill: solo eventi già tentati/ackati hanno consumato il counter
    # legacy sul gateway; mai tentati ricevono counter al primo claim.
    connection.execute(
        "UPDATE identity_outbox SET shipping_counter = device_counter "
        "WHERE shipping_counter IS NULL AND (attempts > 0 OR status IN "
        "('pushing', 'acked', 'conflict', 'dead_letter'))")
    state_columns = {row[1] for row in connection.execute(
        "PRAGMA table_info(identity_sync_entity_state)")}
    if state_columns and "payload_json" not in state_columns:
        connection.execute(
            "ALTER TABLE identity_sync_entity_state ADD COLUMN payload_json TEXT")
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS identity_sync_entity_state (
            entity_type VARCHAR(30) NOT NULL,
            entity_uuid VARCHAR(36) NOT NULL,
            central_revision INTEGER NOT NULL DEFAULT 0,
            last_seq INTEGER,
            payload_hash VARCHAR(64),
            payload_json TEXT,
            status VARCHAR(20) NOT NULL DEFAULT 'unknown',
            last_error_code VARCHAR(120),
            updated_at DATETIME,
            PRIMARY KEY (entity_type, entity_uuid)
        )
        """
    )
    for name, table, columns, unique in (
        ("ix_identity_outbox_event_uuid", "identity_outbox", ("event_uuid",), True),
        ("ix_identity_outbox_device_counter", "identity_outbox", ("device_counter",), True),
        ("ix_identity_outbox_status", "identity_outbox", ("status",), False),
        ("ix_identity_outbox_status_counter", "identity_outbox", ("status", "device_counter"), False),
        ("ix_identity_outbox_entity", "identity_outbox", ("entity_type", "entity_uuid", "device_counter"), False),
        ("ix_identity_outbox_payload_hash", "identity_outbox", ("payload_hash",), False),
        ("ix_identity_outbox_next_attempt_at", "identity_outbox", ("next_attempt_at",), False),
        ("ix_identity_outbox_created_at", "identity_outbox", ("created_at",), False),
        ("ix_identity_outbox_claim", "identity_outbox", ("status", "claimed_at"), False),
        ("ix_identity_outbox_shipping_counter", "identity_outbox", ("shipping_counter",), True),
        ("ix_identity_sync_entity_state_status", "identity_sync_entity_state", ("status",), False),
    ):
        _create_index(connection, name, table, columns, unique)
    if _table_exists(connection, "settings"):
        connection.execute(
            "INSERT OR IGNORE INTO settings(key, value) "
            "VALUES ('central_identity_sync_mode', 'off')"
        )
    return {"identity_outbox": int(_table_exists(connection, "identity_outbox"))}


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
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("PRAGMA defer_foreign_keys = ON")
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
            elif version == "2026-12-18-01":
                counts = _entry_type_classifications(connection)
                log.info("Migrazione %s: persistenza tipo voce %s", version, counts)
            elif version == "2026-12-16-01":
                counts = _central_identity_sync_c3(connection)
                log.info("Migrazione %s: inbox/mappa sync identità C3 %s", version, counts)
            elif version == "2026-12-16-02":
                counts = _central_identity_sync_c4(connection)
                log.info("Migrazione %s: coda conflitti sync identità C4 %s", version, counts)
            elif version == "2026-12-16-03":
                counts = _central_identity_sync_c5(connection)
                log.info("Migrazione %s: bootstrap sync identità C5 %s", version, counts)
            elif version in {"2026-12-15-01", "2026-12-15-02", "2026-12-15-03"}:
                fk_before = set(connection.execute("PRAGMA foreign_key_check").fetchall())
                counts = _central_identity_sync_c2(connection)
                fk_after = set(connection.execute("PRAGMA foreign_key_check").fetchall())
                if fk_after - fk_before:
                    raise RuntimeError("Migrazione sync identità C2: nuove violazioni foreign key")
                if connection.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise RuntimeError("Migrazione sync identità C2: controllo integrità fallito")
                log.info("Migrazione %s: outbox sync identità %s", version, counts)
            elif version in {"2026-12-13-01", "2026-12-13-02"}:
                fk_before = set(connection.execute("PRAGMA foreign_key_check").fetchall())
                counts = _product_identity_foundations(connection)
                fk_after = set(connection.execute("PRAGMA foreign_key_check").fetchall())
                if fk_after - fk_before:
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
        connection.execute("COMMIT")
    except Exception:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    finally:
        connection.close()
    return {"backend": "sqlite", "applied": [version for version, _ in pending], "backup": str(backup) if backup else None}
