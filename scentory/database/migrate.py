"""Offline backup and migration rehearsal. Never reads .env or upgrades the source."""

import argparse
import asyncio
import hashlib
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from scentory.database.connection import initialize_database


def copy_database(source, destination):
    # Exclusive creation avoids replacing a previous backup or rehearsal.
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("xb"):
        pass
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original:
        with closing(sqlite3.connect(destination)) as target:
            original.backup(target)


def data_fingerprints(path, original=None):
    """Hash original rows/columns; additive columns and migration keys are allowed."""
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tables = original if original is not None else [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        result = {}
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            columns = original[table]["columns"] if original is not None else [
                row[1] for row in db.execute(f"PRAGMA table_info({quoted})")]
            projection = ",".join('"' + name.replace('"', '""') + '"' for name in columns)
            original_ids = set(original[table]["rowids"]) if original is not None else None
            rowids = []
            digest = hashlib.sha256()
            for row in db.execute(f"SELECT rowid,{projection} FROM {quoted} ORDER BY rowid"):
                if original_ids is not None and row[0] not in original_ids:
                    continue
                rowids.append(row[0])
                digest.update(repr(row).encode("utf-8"))
                digest.update(b"\n")
            result[table] = {"columns": columns, "rowids": rowids, "digest": digest.hexdigest()}
        return result


async def prepare_migration(source, backup, check_copy):
    source, backup, check_copy = (Path(p).resolve() for p in (source, backup, check_copy))
    if len({source, backup, check_copy}) != 3:
        raise ValueError("Источник, резервная копия и проверочная копия должны различаться.")
    if not source.is_file():
        raise ValueError("Укажите существующий файл базы. Исходник не создаётся.")
    if backup.exists() or check_copy.exists():
        raise FileExistsError("Используйте новые имена копий: существующие файлы не заменяются.")
    copy_database(source, backup)
    copy_database(backup, check_copy)
    before = data_fingerprints(backup)
    for _ in range(2):
        await initialize_database(check_copy)
        after = data_fingerprints(check_copy, before)
        if any(after.get(table) != digest for table, digest in before.items()):
            raise ValueError("Проверка сохранения данных не пройдена; исходник не изменён.")
    with closing(sqlite3.connect(check_copy)) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Проверка целостности не пройдена.")
        if db.execute("PRAGMA foreign_key_check").fetchall():
            raise ValueError("Проверка связей не пройдена.")
        products = db.execute("SELECT count(*) FROM inventory_balances").fetchone()[0]
        movements = db.execute("SELECT count(*) FROM inventory_movements").fetchone()[0]
    return {"preserved_tables": len(before), "initial_products": products,
            "initial_movements": movements, "migration_runs": 2, "source_modified": False}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--check-copy", type=Path, required=True)
    args = parser.parse_args()
    try:
        report = asyncio.run(prepare_migration(args.source, args.backup, args.check_copy))
    except (OSError, sqlite3.Error, ValueError):
        parser.exit(1, "Копирование или проверка не завершены. Исходник не изменён; проверьте пути и копии.\n")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()
