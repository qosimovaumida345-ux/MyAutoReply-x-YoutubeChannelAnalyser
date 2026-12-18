"""
PC-Independent PostgreSQL Cloud Backup Service.
Runs directly inside the deployed bot process (Render / Docker / VPS) so backups
happen automatically without keeping a local computer turned on:
1. Takes a consistent REPEATABLE READ READ ONLY snapshot of all public tables,
   constraints, indexes, and sequences.
2. Compresses it to a self-contained .json.gz archive with SHA-256 verification.
3. Sends the encrypted-transport document straight to the owner's private Telegram chat.
"""

from __future__ import annotations

import asyncio
import base64
import datetime as dt
import gzip
import hashlib
import json
import logging
import math
import os
import tempfile
import time
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import psycopg2
from dotenv import load_dotenv

logger = logging.getLogger("db_backup_service")

_LAST_BACKUP_MEM_TS: float = 0.0


def quote_ident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def sanitized_source_info(dsn: str) -> dict[str, Any]:
    parsed = urlparse(dsn or "")
    return {
        "scheme": parsed.scheme,
        "host": parsed.hostname or "",
        "port": parsed.port or 5432,
        "database": (parsed.path or "").lstrip("/"),
    }


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def encode_json_value(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, str)):
        return val
    if isinstance(val, float):
        if math.isnan(val):
            return {"__t": "float", "v": "NaN"}
        if math.isinf(val):
            return {"__t": "float", "v": "Infinity" if val > 0 else "-Infinity"}
        return val
    if isinstance(val, (bytes, bytearray, memoryview)):
        return {"__t": "bytes", "v": base64.b64encode(bytes(val)).decode("ascii")}
    if isinstance(val, dt.datetime):
        return {"__t": "datetime", "v": val.isoformat()}
    if isinstance(val, dt.date):
        return {"__t": "date", "v": val.isoformat()}
    if isinstance(val, dt.time):
        return {"__t": "time", "v": val.isoformat()}
    if isinstance(val, dt.timedelta):
        return {"__t": "interval", "d": val.days, "s": val.seconds, "us": val.microseconds}
    if isinstance(val, Decimal):
        return {"__t": "decimal", "v": str(val)}
    if isinstance(val, uuid.UUID):
        return {"__t": "uuid", "v": str(val)}
    if isinstance(val, list):
        return [encode_json_value(x) for x in val]
    if isinstance(val, dict):
        if "__t" in val:
            return {"__t": "raw_dict", "items": [[k, encode_json_value(v)] for k, v in val.items()]}
        return {str(k): encode_json_value(v) for k, v in val.items()}
    return str(val)


def decode_json_value(val: Any) -> Any:
    if val is None or isinstance(val, (bool, int, float, str)):
        return val
    if isinstance(val, list):
        return [decode_json_value(x) for x in val]
    if isinstance(val, dict):
        tag = val.get("__t")
        if tag == "float":
            return float(val["v"])
        if tag == "bytes":
            return base64.b64decode(val["v"].encode("ascii"))
        if tag == "datetime":
            return dt.datetime.fromisoformat(val["v"])
        if tag == "date":
            return dt.date.fromisoformat(val["v"])
        if tag == "time":
            return dt.time.fromisoformat(val["v"])
        if tag == "interval":
            return dt.timedelta(days=int(val["d"]), seconds=int(val["s"]), microseconds=int(val["us"]))
        if tag == "decimal":
            return Decimal(val["v"])
        if tag == "uuid":
            return uuid.UUID(val["v"])
        if tag == "raw_dict":
            return {k: decode_json_value(v) for k, v in val["items"]}
        return {k: decode_json_value(v) for k, v in val.items()}
    return val


def build_sequence_sql(seq: dict[str, Any]) -> str:
    cycle_kw = "CYCLE" if seq["cycle"] else "NO CYCLE"
    return (
        f'CREATE SEQUENCE IF NOT EXISTS "public".{quote_ident(seq["name"])} '
        f'AS {seq["data_type"]} '
        f'INCREMENT BY {seq["increment_by"]} '
        f'MINVALUE {seq["min_value"]} '
        f'MAXVALUE {seq["max_value"]} '
        f'START WITH {seq["start_value"]} '
        f'CACHE {seq["cache_size"]} '
        f'{cycle_kw};'
    )


def fetch_sequences(cur) -> list[dict[str, Any]]:
    cur.execute(
        """
        SELECT sequencename, data_type::text, start_value, min_value, max_value,
               increment_by, cycle, cache_size
        FROM pg_sequences
        WHERE schemaname = 'public'
        ORDER BY sequencename
        """
    )
    seq_rows = cur.fetchall()

    cur.execute(
        """
        SELECT s.relname AS seq_name, t.relname AS table_name, a.attname AS col_name
        FROM pg_class s
        JOIN pg_namespace sn ON sn.oid = s.relnamespace
        JOIN pg_depend d ON d.objid = s.oid AND d.classid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')
        JOIN pg_class t ON t.oid = d.refobjid
        JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
        WHERE sn.nspname = 'public' AND s.relkind = 'S'
        """
    )
    owners: dict[str, tuple[str, str]] = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    sequences = []
    for name, data_type, start_v, min_v, max_v, inc, cycle, cache_sz in seq_rows:
        cur.execute(f'SELECT last_value, is_called FROM "public".{quote_ident(name)}')
        last_v, is_called = cur.fetchone()
        owner = owners.get(name)
        sequences.append(
            {
                "name": name,
                "data_type": data_type,
                "start_value": int(start_v),
                "min_value": int(min_v),
                "max_value": int(max_v),
                "increment_by": int(inc),
                "cycle": bool(cycle),
                "cache_size": int(cache_sz),
                "last_value": int(last_v),
                "is_called": bool(is_called),
                "owned_by": f'"public".{quote_ident(owner[0])}.{quote_ident(owner[1])}' if owner else None,
            }
        )
    return sequences


def fetch_table_schema(cur, table_name: str) -> dict[str, Any]:
    cur.execute(
        """
        SELECT c.oid
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relname = %s AND c.relkind = 'r'
        """,
        (table_name,),
    )
    rel_oid = cur.fetchone()[0]

    cur.execute(
        """
        SELECT a.attname,
               format_type(a.atttypid, a.atttypmod) AS sql_type,
               t.typname AS udt_name,
               t.typelem,
               a.attnotnull,
               a.attidentity::text,
               pg_get_expr(ad.adbin, ad.adrelid) AS default_expr
        FROM pg_attribute a
        JOIN pg_type t ON t.oid = a.atttypid
        LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
        WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
        ORDER BY a.attnum
        """,
        (rel_oid,),
    )
    columns = []
    for attname, sql_type, udt_name, typelem, notnull, identity, default_expr in cur.fetchall():
        columns.append(
            {
                "name": attname,
                "sql_type": sql_type,
                "udt_name": udt_name,
                "is_array": bool(typelem and str(udt_name).startswith("_")),
                "notnull": bool(notnull),
                "identity": identity or "",
                "default_expr": default_expr,
            }
        )

    cur.execute(
        """
        SELECT conname, contype::text, pg_get_constraintdef(oid, true)
        FROM pg_constraint
        WHERE conrelid = %s AND contype IN ('p', 'u', 'c', 'f')
        ORDER BY CASE contype WHEN 'p' THEN 1 WHEN 'u' THEN 2 WHEN 'c' THEN 3 ELSE 4 END, conname
        """,
        (rel_oid,),
    )
    local_constraints = []
    fk_constraints = []
    for conname, contype, condef in cur.fetchall():
        item = {"name": conname, "type": contype, "definition": condef}
        if contype == "f":
            fk_constraints.append(item)
        else:
            local_constraints.append(item)

    cur.execute(
        """
        SELECT i.indexname, i.indexdef
        FROM pg_indexes i
        JOIN pg_class ic ON ic.relname = i.indexname
        JOIN pg_namespace n ON n.oid = ic.relnamespace AND n.nspname = i.schemaname
        WHERE i.schemaname = 'public'
          AND i.tablename = %s
          AND NOT EXISTS (
              SELECT 1 FROM pg_constraint con
              WHERE con.conindid = ic.oid AND con.conrelid = %s
          )
        ORDER BY i.indexname
        """,
        (table_name, rel_oid),
    )
    indexes = []
    for idx_name, idx_def in cur.fetchall():
        stmt = idx_def
        if "CREATE UNIQUE INDEX " in stmt and "IF NOT EXISTS" not in stmt:
            stmt = stmt.replace("CREATE UNIQUE INDEX ", "CREATE UNIQUE INDEX IF NOT EXISTS ", 1)
        elif "CREATE INDEX " in stmt and "IF NOT EXISTS" not in stmt:
            stmt = stmt.replace("CREATE INDEX ", "CREATE INDEX IF NOT EXISTS ", 1)
        indexes.append({"name": idx_name, "sql": f"{stmt};"})

    col_defs = []
    for col in columns:
        parts = [quote_ident(col["name"]), col["sql_type"]]
        if col["identity"] == "a":
            parts.append("GENERATED ALWAYS AS IDENTITY")
        elif col["identity"] == "d":
            parts.append("GENERATED BY DEFAULT AS IDENTITY")
        elif col["default_expr"]:
            parts.append(f"DEFAULT {col['default_expr']}")
        if col["notnull"] and col["identity"] == "":
            parts.append("NOT NULL")
        col_defs.append("    " + " ".join(parts))

    for con in local_constraints:
        col_defs.append(f'    CONSTRAINT {quote_ident(con["name"])} {con["definition"]}')

    create_sql = (
        f'CREATE TABLE IF NOT EXISTS "public".{quote_ident(table_name)} (\n'
        + ",\n".join(col_defs)
        + "\n);"
    )

    return {
        "name": table_name,
        "columns": columns,
        "local_constraints": local_constraints,
        "fk_constraints": fk_constraints,
        "indexes": indexes,
        "create_sql": create_sql,
    }


def _resolve_dsn(explicit: str | None = None) -> str:
    load_dotenv()
    dsn = (explicit or os.getenv("DATABASE_URL") or "").strip()
    if not dsn:
        raise RuntimeError("DATABASE_URL sozlanmagan.")
    return dsn


def build_archive_snapshot(dsn: str | None = None) -> tuple[dict[str, Any], dict[str, int]]:
    """Take a consistent REPEATABLE READ READ ONLY snapshot of all public tables & sequences."""
    resolved = _resolve_dsn(dsn)
    conn = psycopg2.connect(resolved)
    conn.set_session(
        isolation_level=psycopg2.extensions.ISOLATION_LEVEL_REPEATABLE_READ,
        readonly=True,
        autocommit=False,
    )
    try:
        cur = conn.cursor()
        cur.execute("SELECT version()")
        pg_version = cur.fetchone()[0]

        sequences = fetch_sequences(cur)

        cur.execute(
            """
            SELECT tablename
            FROM pg_tables
            WHERE schemaname = 'public'
            ORDER BY tablename
            """
        )
        table_names = [r[0] for r in cur.fetchall()]

        tables_payload = []
        per_table_counts: dict[str, int] = {}
        total_rows = 0

        for tname in table_names:
            schema = fetch_table_schema(cur, tname)
            quoted_cols = ", ".join(quote_ident(c["name"]) for c in schema["columns"])
            cur.execute(f'SELECT {quoted_cols} FROM "public".{quote_ident(tname)}')
            rows = cur.fetchall()
            per_table_counts[tname] = len(rows)
            total_rows += len(rows)
            schema["rows"] = [[encode_json_value(v) for v in row] for row in rows]
            tables_payload.append(schema)

        conn.rollback()
        created_utc = dt.datetime.now(dt.timezone.utc).isoformat()
        archive = {
            "meta": {
                "exported_utc": created_utc,
                "pg_version": pg_version,
                "source": sanitized_source_info(resolved),
                "table_count": len(tables_payload),
                "sequence_count": len(sequences),
                "total_rows": total_rows,
            },
            "sequences": sequences,
            "tables": tables_payload,
        }
        return archive, per_table_counts
    finally:
        conn.close()


def create_backup_snapshot_bytes(dsn: str | None = None) -> tuple[bytes, dict[str, Any]]:
    """Build lossless .json.gz archive in memory and return (gz_bytes, summary_meta)."""
    archive, per_table_counts = build_archive_snapshot(dsn)
    raw_json = json.dumps(archive, ensure_ascii=False).encode("utf-8")
    gz_bytes = gzip.compress(raw_json, compresslevel=9)
    meta = archive["meta"]
    summary = {
        "exported_utc": meta["exported_utc"],
        "pg_version": meta["pg_version"],
        "host": meta["source"]["host"],
        "database": meta["source"]["database"],
        "table_count": meta["table_count"],
        "sequence_count": meta["sequence_count"],
        "total_rows": meta["total_rows"],
        "per_table_counts": per_table_counts,
        "bytes": len(gz_bytes),
        "sha256": sha256_bytes(gz_bytes),
    }
    return gz_bytes, summary


def _resolve_backup_chat_id(explicit_chat_id: int | None = None) -> int:
    if explicit_chat_id and int(explicit_chat_id) != 0:
        return int(explicit_chat_id)
    env_cid = str(os.getenv("BACKUP_CHAT_ID", "") or "").strip()
    if env_cid.lstrip("-").isdigit() and int(env_cid) != 0:
        return int(env_cid)
    from config import OWNER_ID
    return int(OWNER_ID or 0)


async def send_telegram_db_backup(
    bot_client,
    chat_id: int | None = None,
    reason: str = "scheduled",
) -> dict[str, Any]:
    """Create a full DB backup in a worker thread and send .json.gz to Telegram owner chat."""
    if not bot_client:
        return {"ok": False, "error": "Bot client mavjud emas."}
    dest_chat = _resolve_backup_chat_id(chat_id)
    if not dest_chat:
        return {"ok": False, "error": "Backup qabul qiluvchi chat_id topilmadi."}

    try:
        gz_bytes, summary = await asyncio.to_thread(create_backup_snapshot_bytes)
    except Exception as exc:
        logger.error(f"Telegram cloud backup snapshot xatosi ({reason}): {exc}")
        return {"ok": False, "error": str(exc)}

    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    fname = f"monodeck_db_backup_{stamp}.json.gz"
    size_kb = summary["bytes"] / 1024.0
    short_sha = summary["sha256"][:16]
    reason_label = "Avtomatik Cloud Backup" if reason == "auto" else "Qo'lda olingan Cloud Backup"
    caption = (
        f"🛡 <b>MonoDeck — {reason_label}</b>\n\n"
        f"🗄 <b>Jadvallar:</b> <code>{summary['table_count']}</code> | "
        f"<b>Sequence:</b> <code>{summary['sequence_count']}</code>\n"
        f"📊 <b>Jami satrlar:</b> <code>{summary['total_rows']:,}</code>\n"
        f"📦 <b>Hajmi:</b> <code>{size_kb:.1f} KB</code> (.json.gz)\n"
        f"🌐 <b>Host:</b> <code>{summary['host']}</code>\n"
        f"🔐 <b>SHA-256:</b> <code>{short_sha}...</code>\n\n"
        f"<i>Tiklash:</i>\n"
        f"<code>python scripts/db_backup_restore.py restore --file {fname} --target \"NEW_URL\" --wipe</code>"
    )

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir) / fname
            tmp_path.write_bytes(gz_bytes)
            await bot_client.send_document(
                chat_id=dest_chat,
                document=str(tmp_path),
                caption=caption,
            )
        return {"ok": True, **summary, "filename": fname, "chat_id": dest_chat}
    except Exception as send_exc:
        logger.error(f"Telegram cloud backup yuborishda xato ({reason}): {send_exc}")
        return {"ok": False, "error": str(send_exc)}


async def run_auto_backup_daemon(bot_client, interval_hours: float | None = None) -> None:
    """
    PC-independent scheduled cloud backup loop.
    Only touches DB when interval has actually elapsed (tracked in memory first so Neon can sleep).
    """
    global _LAST_BACKUP_MEM_TS
    if str(os.getenv("AUTO_BACKUP_ENABLED", "true")).strip().lower() in ("0", "false", "no", "off"):
        logger.info("Auto-backup daemon AUTO_BACKUP_ENABLED=false sababli o'chirildi.")
        return

    hours = interval_hours
    if hours is None:
        try:
            hours = float(os.getenv("AUTO_BACKUP_INTERVAL_HOURS", "12") or "12")
        except Exception:
            hours = 12.0
    interval_sec = max(3600.0, hours * 3600.0)
    logger.info(f"Cloud DB Auto-Backup xizmati ishga tushdi (interval: {interval_sec / 3600:.1f} soat).")

    await asyncio.sleep(180)
    from database import get_bot_config, set_bot_config, is_db_in_cooldown

    while True:
        try:
            now = time.time()
            if _LAST_BACKUP_MEM_TS <= 0 and not is_db_in_cooldown():
                raw_ts = await asyncio.to_thread(get_bot_config, "last_auto_backup_ts")
                if raw_ts:
                    try:
                        _LAST_BACKUP_MEM_TS = float(raw_ts)
                    except Exception:
                        pass

            if (now - _LAST_BACKUP_MEM_TS) >= interval_sec and not is_db_in_cooldown():
                res = await send_telegram_db_backup(bot_client, reason="auto")
                if res.get("ok"):
                    _LAST_BACKUP_MEM_TS = time.time()
                    await asyncio.to_thread(set_bot_config, "last_auto_backup_ts", str(_LAST_BACKUP_MEM_TS))
                    logger.info(
                        f"Avtomatik DB backup Telegramga yuborildi: {res.get('total_rows')} rows ({res.get('bytes')} bytes)"
                    )

            await asyncio.sleep(min(interval_sec, 1800.0))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.error(f"run_auto_backup_daemon xatosi: {exc}")
            await asyncio.sleep(600)
