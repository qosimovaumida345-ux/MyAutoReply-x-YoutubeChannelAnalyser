#!/usr/bin/env python3
"""
Standalone PostgreSQL full-fidelity backup, verify, and restore CLI.
Uses db_backup_service for lossless REPEATABLE READ READ ONLY snapshots and
supports restoring from either a backup directory (--backup) or a single
.json.gz archive downloaded from Telegram (--file).
"""

from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import math
import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg2
import psycopg2.extras
from dotenv import load_dotenv

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from db_backup_service import (
    build_archive_snapshot,
    build_sequence_sql,
    decode_json_value,
    quote_ident,
    sanitized_source_info,
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _format_sql_string(val: str) -> str:
    if any(ch in val for ch in ("\\", "\n", "\r", "\t")):
        escaped = (
            val.replace("\\", "\\\\")
            .replace("'", "''")
            .replace("\n", "\\n")
            .replace("\r", "\\r")
            .replace("\t", "\\t")
        )
        return f"E'{escaped}'"
    return "'" + val.replace("'", "''") + "'"


def _format_sql_value(val: Any, col: dict[str, Any]) -> str:
    if val is None:
        return "NULL"

    sql_type = col["sql_type"]
    udt_name = col["udt_name"]
    is_array = col["is_array"]

    if is_array and isinstance(val, list):
        if len(val) == 0:
            return f"ARRAY[]::{sql_type}"
        elem_col = {
            "sql_type": sql_type[:-2] if sql_type.endswith("[]") else "text",
            "udt_name": udt_name[1:] if udt_name.startswith("_") else udt_name,
            "is_array": False,
        }
        parts = [_format_sql_value(item, elem_col) for item in val]
        return f"ARRAY[{', '.join(parts)}]::{sql_type}"

    if udt_name in ("json", "jsonb"):
        raw = json.dumps(val, ensure_ascii=False)
        return f"{_format_sql_string(raw)}::{sql_type}"

    if isinstance(val, (bytes, bytearray, memoryview)):
        hex_str = bytes(val).hex()
        return f"E'\\\\x{hex_str}'::bytea"

    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"

    if isinstance(val, int):
        return str(val)

    if isinstance(val, float):
        if math.isnan(val):
            return f"'NaN'::{sql_type}"
        if math.isinf(val):
            return ("'Infinity'" if val > 0 else "'-Infinity'") + f"::{sql_type}"
        return repr(val)

    if isinstance(val, Decimal):
        return str(val)

    if isinstance(val, dt.datetime):
        return f"{_format_sql_string(val.isoformat())}::{sql_type}"

    if isinstance(val, dt.date):
        return f"{_format_sql_string(val.isoformat())}::date"

    if isinstance(val, dt.time):
        return f"{_format_sql_string(val.isoformat())}::{sql_type}"

    if isinstance(val, dt.timedelta):
        interval_lit = f"{val.days} days {val.seconds} seconds {val.microseconds} microseconds"
        return f"{_format_sql_string(interval_lit)}::interval"

    if isinstance(val, uuid.UUID):
        return f"{_format_sql_string(str(val))}::uuid"

    if isinstance(val, (dict, list)):
        raw = json.dumps(val, ensure_ascii=False)
        return f"{_format_sql_string(raw)}::jsonb"

    return _format_sql_string(str(val))


def _adapt_param(val: Any, col: dict[str, Any]) -> Any:
    decoded = decode_json_value(val)
    if decoded is None:
        return None
    if col["udt_name"] in ("json", "jsonb"):
        return psycopg2.extras.Json(decoded, dumps=lambda x: json.dumps(x, ensure_ascii=False))
    if col["is_array"] and col["udt_name"] in ("_json", "_jsonb") and isinstance(decoded, list):
        return [psycopg2.extras.Json(x, dumps=lambda y: json.dumps(y, ensure_ascii=False)) for x in decoded]
    if isinstance(decoded, bytes):
        return psycopg2.Binary(decoded)
    if isinstance(decoded, uuid.UUID):
        return str(decoded)
    return decoded


def _resolve_dsn(explicit: str | None) -> str:
    load_dotenv()
    dsn = (explicit or os.getenv("DATABASE_URL") or "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL topilmadi (.env yoki --source/--target ni tekshiring).")
    return dsn


def run_backup(out_dir: Path, source_dsn: str | None) -> None:
    dsn = _resolve_dsn(source_dsn)
    out_dir.mkdir(parents=True, exist_ok=True)
    sql_path = out_dir / "full_backup.sql"
    json_gz_path = out_dir / "full_backup.json.gz"
    manifest_path = out_dir / "manifest.json"

    archive_obj, per_table_counts = build_archive_snapshot(dsn)
    meta = archive_obj["meta"]
    sequences = archive_obj["sequences"]
    tables_payload = archive_obj["tables"]

    with open(sql_path, "w", encoding="utf-8", newline="\n") as sql_f:
        sql_f.write("-- AutoReply / MonoDeck Full PostgreSQL Backup\n")
        sql_f.write(f"-- Exported UTC: {meta['exported_utc']}\n")
        sql_f.write(f"-- Engine: {meta['pg_version']}\n\n")
        sql_f.write("SET client_encoding = 'UTF8';\n")
        sql_f.write("SET standard_conforming_strings = on;\n")
        sql_f.write("SET check_function_bodies = false;\n")
        sql_f.write("BEGIN;\n\n")

        sql_f.write("-- ==================== SEQUENCES ====================\n")
        for seq in sequences:
            sql_f.write(build_sequence_sql(seq) + "\n")
        sql_f.write("\n-- ==================== TABLES & DATA ====================\n")

        for schema in tables_payload:
            tname = schema["name"]
            sql_f.write(f"\n-- Table: public.{tname}\n")
            sql_f.write(schema["create_sql"] + "\n")

            col_names = [c["name"] for c in schema["columns"]]
            quoted_cols = ", ".join(quote_ident(c) for c in col_names)
            has_always_id = any(c["identity"] == "a" for c in schema["columns"])
            override_clause = " OVERRIDING SYSTEM VALUE" if has_always_id else ""

            for enc_row in schema["rows"]:
                raw_row = [decode_json_value(v) for v in enc_row]
                formatted_vals = ", ".join(
                    _format_sql_value(val, col) for val, col in zip(raw_row, schema["columns"])
                )
                sql_f.write(
                    f'INSERT INTO "public".{quote_ident(tname)} ({quoted_cols}){override_clause} '
                    f"VALUES ({formatted_vals});\n"
                )

        sql_f.write("\n-- ==================== SEQUENCE OWNERSHIP ====================\n")
        for seq in sequences:
            if seq["owned_by"]:
                sql_f.write(f'ALTER SEQUENCE "public".{quote_ident(seq["name"])} OWNED BY {seq["owned_by"]};\n')

        sql_f.write("\n-- ==================== FOREIGN KEYS ====================\n")
        for t in tables_payload:
            for fk in t["fk_constraints"]:
                sql_f.write(
                    f'DO $$ BEGIN\n'
                    f'    IF NOT EXISTS (\n'
                    f'        SELECT 1 FROM pg_constraint con\n'
                    f'        JOIN pg_class c ON c.oid = con.conrelid\n'
                    f'        JOIN pg_namespace n ON n.oid = c.relnamespace\n'
                    f'        WHERE n.nspname = \'public\' AND c.relname = {_format_sql_string(t["name"])} '
                    f'AND con.conname = {_format_sql_string(fk["name"])}\n'
                    f'    ) THEN\n'
                    f'        ALTER TABLE "public".{quote_ident(t["name"])} ADD CONSTRAINT {quote_ident(fk["name"])} {fk["definition"]};\n'
                    f'    END IF;\n'
                    f'END $$;\n'
                )

        sql_f.write("\n-- ==================== INDEXES ====================\n")
        for t in tables_payload:
            for idx in t["indexes"]:
                sql_f.write(idx["sql"] + "\n")

        sql_f.write("\n-- ==================== SEQUENCE VALUES ====================\n")
        for seq in sequences:
            sql_f.write(
                f"SELECT setval('\"public\".{quote_ident(seq['name'])}', "
                f"{seq['last_value']}, {'true' if seq['is_called'] else 'false'});\n"
            )

        sql_f.write("\nCOMMIT;\n")

    with gzip.open(json_gz_path, "wt", encoding="utf-8") as gz_f:
        json.dump(archive_obj, gz_f, ensure_ascii=False)

    manifest = {
        "exported_utc": meta["exported_utc"],
        "pg_version": meta["pg_version"],
        "source": meta["source"],
        "table_count": meta["table_count"],
        "sequence_count": meta["sequence_count"],
        "total_rows": meta["total_rows"],
        "per_table_counts": per_table_counts,
        "files": {
            "full_backup.sql": {
                "bytes": sql_path.stat().st_size,
                "sha256": _sha256_file(sql_path),
            },
            "full_backup.json.gz": {
                "bytes": json_gz_path.stat().st_size,
                "sha256": _sha256_file(json_gz_path),
            },
        },
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"BACKUP OK: tables={meta['table_count']} sequences={meta['sequence_count']} "
        f"total_rows={meta['total_rows']} sql_bytes={sql_path.stat().st_size} gz_bytes={json_gz_path.stat().st_size}"
    )


def _verify_archive_file(archive_path: Path) -> tuple[dict[str, Any], dict[str, int]]:
    if not archive_path.is_file():
        raise FileNotFoundError(f"Arxiv fayli topilmadi: {archive_path}")
    with gzip.open(archive_path, "rt", encoding="utf-8") as gz_f:
        archive = json.load(gz_f)
    meta = archive["meta"]
    if len(archive["tables"]) != meta["table_count"]:
        raise RuntimeError("Jadvallar soni arxiv metama'lumotlari bilan mos emas!")
    expected_counts = {t["name"]: len(t["rows"]) for t in archive["tables"]}
    total = sum(expected_counts.values())
    if total != meta["total_rows"]:
        raise RuntimeError(f"Jami satrlar soni mos emas: {total} != {meta['total_rows']}")
    return archive, expected_counts


def run_verify(backup_dir: Path | None = None, archive_file: Path | None = None) -> None:
    if archive_file is not None:
        archive, _ = _verify_archive_file(archive_file)
        meta = archive["meta"]
        print(
            f"VERIFY OK: file={archive_file.name} tables={meta['table_count']} "
            f"sequences={meta['sequence_count']} total_rows={meta['total_rows']}"
        )
        return

    assert backup_dir is not None
    manifest_path = backup_dir / "manifest.json"
    sql_path = backup_dir / "full_backup.sql"
    json_gz_path = backup_dir / "full_backup.json.gz"

    if not (manifest_path.is_file() and sql_path.is_file() and json_gz_path.is_file()):
        raise FileNotFoundError(f"Backup fayllari to'liq emas: {backup_dir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for fname, meta in manifest["files"].items():
        actual_sha = _sha256_file(backup_dir / fname)
        if actual_sha != meta["sha256"]:
            raise RuntimeError(f"SHA-256 mos kelmadi: {fname}")

    archive, counts = _verify_archive_file(json_gz_path)
    if counts != manifest["per_table_counts"]:
        raise RuntimeError("Jadval satrlari manifest bilan mos emas!")

    insert_lines = 0
    with open(sql_path, "r", encoding="utf-8") as f:
        for line in f:
            if line.startswith('INSERT INTO "public".'):
                insert_lines += 1

    if insert_lines != manifest["total_rows"]:
        raise RuntimeError(f"SQL INSERT satrlari soni mos emas: {insert_lines} != {manifest['total_rows']}")

    print(
        f"VERIFY OK: sha256=MATCH tables={manifest['table_count']} "
        f"sequences={manifest['sequence_count']} total_rows={manifest['total_rows']} sql_inserts={insert_lines}"
    )


def run_restore(
    target_dsn: str,
    backup_dir: Path | None = None,
    archive_file: Path | None = None,
    wipe: bool = False,
) -> None:
    if archive_file is not None:
        archive, expected_counts = _verify_archive_file(archive_file)
    else:
        assert backup_dir is not None
        run_verify(backup_dir=backup_dir)
        archive, expected_counts = _verify_archive_file(backup_dir / "full_backup.json.gz")

    conn = psycopg2.connect(target_dsn)
    try:
        cur = conn.cursor()
        if wipe:
            for t in reversed(archive["tables"]):
                cur.execute(f'DROP TABLE IF EXISTS "public".{quote_ident(t["name"])} CASCADE;')
            for seq in archive["sequences"]:
                cur.execute(f'DROP SEQUENCE IF EXISTS "public".{quote_ident(seq["name"])} CASCADE;')

        for seq in archive["sequences"]:
            cur.execute(build_sequence_sql(seq))

        for t in archive["tables"]:
            cur.execute(t["create_sql"])

        for t in archive["tables"]:
            rows = t["rows"]
            if not rows:
                continue
            cols = t["columns"]
            quoted_cols = ", ".join(quote_ident(c["name"]) for c in cols)
            has_always_id = any(c["identity"] == "a" for c in cols)
            override_clause = " OVERRIDING SYSTEM VALUE" if has_always_id else ""
            insert_sql = (
                f'INSERT INTO "public".{quote_ident(t["name"])} ({quoted_cols}){override_clause} VALUES %s'
                + ("" if wipe else " ON CONFLICT DO NOTHING")
            )
            adapted_rows = [
                tuple(_adapt_param(v, col) for v, col in zip(row, cols))
                for row in rows
            ]
            val_template = "(" + ", ".join(
                f"%s::{col['sql_type']}" if col["is_array"] else "%s"
                for col in cols
            ) + ")"
            psycopg2.extras.execute_values(cur, insert_sql, adapted_rows, template=val_template, page_size=250)

        for seq in archive["sequences"]:
            if seq["owned_by"]:
                cur.execute(f'ALTER SEQUENCE "public".{quote_ident(seq["name"])} OWNED BY {seq["owned_by"]};')

        for t in archive["tables"]:
            for fk in t["fk_constraints"]:
                cur.execute(
                    """
                    SELECT 1 FROM pg_constraint con
                    JOIN pg_class c ON c.oid = con.conrelid
                    JOIN pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public' AND c.relname = %s AND con.conname = %s
                    """,
                    (t["name"], fk["name"]),
                )
                if not cur.fetchone():
                    cur.execute(
                        f'ALTER TABLE "public".{quote_ident(t["name"])} '
                        f'ADD CONSTRAINT {quote_ident(fk["name"])} {fk["definition"]};'
                    )

        for t in archive["tables"]:
            for idx in t["indexes"]:
                cur.execute(idx["sql"])

        for seq in archive["sequences"]:
            cur.execute(
                f"SELECT setval('\"public\".{quote_ident(seq['name'])}', %s, %s);",
                (seq["last_value"], seq["is_called"]),
            )

        conn.commit()

        mismatches = []
        for t in archive["tables"]:
            cur.execute(f'SELECT COUNT(*) FROM "public".{quote_ident(t["name"])}')
            cnt = cur.fetchone()[0]
            expected = expected_counts[t["name"]]
            if cnt != expected:
                mismatches.append((t["name"], cnt, expected))

        if mismatches:
            raise RuntimeError(f"Post-restore count mismatch: {mismatches}")

        print(
            f"RESTORE OK: target={sanitized_source_info(target_dsn)['host']} "
            f"tables={len(archive['tables'])} verified_rows={archive['meta']['total_rows']}"
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="PostgreSQL full backup, verify, and restore utility.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="Create consistent snapshot backup (.sql, .json.gz, manifest.json)")
    p_bak.add_argument("--out", required=True, help="Output directory path")
    p_bak.add_argument("--source", default=None, help="Source DATABASE_URL (defaults to .env DATABASE_URL)")

    p_ver = sub.add_parser("verify", help="Verify backup checksums and integrity")
    ver_src = p_ver.add_mutually_exclusive_group(required=True)
    ver_src.add_argument("--backup", help="Backup directory path")
    ver_src.add_argument("--file", help="Single .json.gz backup file path")

    p_res = sub.add_parser("restore", help="Restore backup to target PostgreSQL DATABASE_URL")
    res_src = p_res.add_mutually_exclusive_group(required=True)
    res_src.add_argument("--backup", help="Backup directory path")
    res_src.add_argument("--file", help="Single .json.gz backup file path (e.g. from Telegram)")
    p_res.add_argument("--target", required=True, help="Target DATABASE_URL")
    p_res.add_argument("--wipe", action="store_true", help="Drop existing public tables/sequences before restore")

    args = parser.parse_args()
    if args.cmd == "backup":
        run_backup(Path(args.out), args.source)
    elif args.cmd == "verify":
        run_verify(
            backup_dir=Path(args.backup) if args.backup else None,
            archive_file=Path(args.file) if args.file else None,
        )
    elif args.cmd == "restore":
        run_restore(
            target_dsn=args.target,
            backup_dir=Path(args.backup) if args.backup else None,
            archive_file=Path(args.file) if args.file else None,
            wipe=args.wipe,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
