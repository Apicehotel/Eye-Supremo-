"""Report di sola lettura sui tipi di voce presenti nel catalogo locale.

Legge i nomi canonici dalla tabella SQLite ``products`` e li classifica con
``backend/app/product_entry_classifier.py``. Il database viene aperto con
``mode=ro``: lo script non crea il file, non esegue migrazioni e non scrive
dati o classificazioni.

Uso:
    python scripts/product_entry_type_report.py
    python scripts/product_entry_type_report.py --db /percorso/eye-supremo.db
    python scripts/product_entry_type_report.py --json
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import sys
from urllib.request import pathname2url


REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = REPO_ROOT / "backend"
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.product_entry_classifier import (  # noqa: E402
    ENTRY_TYPE_PATTERN_VERSION,
    EntryType,
    count_entry_types,
)


DEFAULT_DB_PATH = REPO_ROOT / "data" / "eye-supremo.db"


def default_db_path() -> Path:
    return DEFAULT_DB_PATH


def read_catalog_names(db_path: str | Path) -> list[str]:
    """Restituisce i nomi canonici del catalogo locale, in sola lettura."""

    path = Path(db_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"Database locale non trovato: {path}")

    uri = f"file:{pathname2url(str(path.resolve()))}?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'products'"
        ).fetchone()
        if table is None:
            raise ValueError(f"Tabella products assente nel database: {path}")
        columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(products)").fetchall()
        }
        if "nome_canonico" not in columns:
            raise ValueError(f"Colonna products.nome_canonico assente nel database: {path}")
        rows = connection.execute(
            """
            SELECT nome_canonico
            FROM products
            WHERE nome_canonico IS NOT NULL AND trim(nome_canonico) <> ''
            ORDER BY nome_canonico
            """
        ).fetchall()
    return [str(row[0]) for row in rows]


def summarize_names(names: list[str]) -> dict[str, int]:
    counts = count_entry_types(names)
    return {entry_type.value: int(counts.get(entry_type, 0)) for entry_type in EntryType}


def build_report(db_path: str | Path, names: list[str]) -> dict[str, object]:
    counts = summarize_names(names)
    return {
        "database": str(Path(db_path).expanduser()),
        "pattern_version": ENTRY_TYPE_PATTERN_VERSION,
        "total": len(names),
        "counts": counts,
    }


def format_report(report: dict[str, object]) -> str:
    counts = report["counts"]
    assert isinstance(counts, dict)
    total = int(report["total"])
    lines = [
        "Report tipi di voce del catalogo locale (sola lettura)",
        f"Database: {report['database']}",
        f"Pattern: {report['pattern_version']}",
        f"Nomi classificati: {total}",
        "",
    ]
    for entry_type in EntryType:
        count = int(counts.get(entry_type.value, 0))
        percentage = (count * 100 / total) if total else 0.0
        lines.append(f"{entry_type.value}: {count} ({percentage:.1f}%)")
    lines.append("")
    lines.append("Nessuna scrittura eseguita: le classificazioni non sono salvate nel database.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db",
        type=Path,
        default=default_db_path(),
        help="Database SQLite locale (default: data/eye-supremo.db nel repository)",
    )
    parser.add_argument("--json", action="store_true", help="Stampa il report in JSON")
    args = parser.parse_args(argv)

    try:
        names = read_catalog_names(args.db)
    except (FileNotFoundError, ValueError, sqlite3.Error) as exc:
        print(f"Report non eseguito: {exc}", file=sys.stderr)
        return 2

    report = build_report(args.db, names)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
