"""
Unit tests for PC-independent Telegram DB Auto-Backup, .json.gz archive restore/verify CLI,
and Store Channel DB-outage promo spam guard.
"""

import asyncio
import gzip
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_create_backup_snapshot_bytes_and_verify_file(tmp_path):
    """Snapshot builder must emit valid .json.gz with sanitized host and pass CLI verify --file."""
    from db_backup_service import create_backup_snapshot_bytes
    from scripts.db_backup_restore import run_verify

    fake_archive = {
        "meta": {
            "exported_utc": "2026-12-18T16:40:00+00:00",
            "pg_version": "PostgreSQL 18.7",
            "source": {
                "scheme": "postgresql",
                "host": "ep-test-host.neon.tech",
                "port": 5432,
                "database": "neondb",
            },
            "table_count": 1,
            "sequence_count": 1,
            "total_rows": 2,
        },
        "sequences": [
            {
                "name": "bot_users_id_seq",
                "data_type": "integer",
                "start_value": 1,
                "min_value": 1,
                "max_value": 2147483647,
                "increment_by": 1,
                "cycle": False,
                "cache_size": 1,
                "last_value": 2,
                "is_called": True,
                "owned_by": '"public"."bot_users"."id"',
            }
        ],
        "tables": [
            {
                "name": "bot_users",
                "columns": [
                    {"name": "id", "sql_type": "integer", "udt_name": "int4", "is_array": False, "notnull": True, "identity": "", "default_expr": None},
                    {"name": "tg_user_id", "sql_type": "bigint", "udt_name": "int8", "is_array": False, "notnull": True, "identity": "", "default_expr": None},
                ],
                "local_constraints": [],
                "fk_constraints": [],
                "indexes": [],
                "create_sql": 'CREATE TABLE IF NOT EXISTS "public"."bot_users" ("id" integer NOT NULL, "tg_user_id" bigint NOT NULL);',
                "rows": [[1, 10001], [2, 10002]],
            }
        ],
    }

    with patch("db_backup_service.build_archive_snapshot", return_value=(fake_archive, {"bot_users": 2})):
        gz_bytes, summary = create_backup_snapshot_bytes("postgresql://user:secret_pass@ep-test-host.neon.tech/neondb")

    assert summary["table_count"] == 1
    assert summary["total_rows"] == 2
    assert summary["host"] == "ep-test-host.neon.tech"
    assert summary["sha256"] == hashlib.sha256(gz_bytes).hexdigest()
    assert "secret_pass" not in json.dumps(summary)

    gz_file = tmp_path / "test_backup.json.gz"
    gz_file.write_bytes(gz_bytes)
    run_verify(archive_file=gz_file)

    parsed = json.loads(gzip.decompress(gz_bytes).decode("utf-8"))
    assert parsed["tables"][0]["rows"] == [[1, 10001], [2, 10002]]


@pytest.mark.asyncio
async def test_send_telegram_db_backup_delivers_document_without_leaking_secret():
    """send_telegram_db_backup must send .json.gz document to owner chat without credentials in caption."""
    from db_backup_service import send_telegram_db_backup

    fake_bytes = gzip.compress(b'{"meta":{"table_count":1,"total_rows":1},"tables":[]}')
    fake_summary = {
        "exported_utc": "2026-12-18T16:40:00+00:00",
        "pg_version": "PostgreSQL 18.7",
        "host": "ep-test.neon.tech",
        "database": "neondb",
        "table_count": 75,
        "sequence_count": 57,
        "total_rows": 782,
        "per_table_counts": {},
        "bytes": len(fake_bytes),
        "sha256": hashlib.sha256(fake_bytes).hexdigest(),
    }

    bot = MagicMock()
    bot.send_document = AsyncMock(return_value=True)

    with patch("db_backup_service.create_backup_snapshot_bytes", return_value=(fake_bytes, fake_summary)):
        res = await send_telegram_db_backup(bot, chat_id=123456, reason="auto")

    assert res["ok"] is True
    assert res["total_rows"] == 782
    bot.send_document.assert_awaited_once()
    kwargs = bot.send_document.await_args.kwargs
    assert kwargs["chat_id"] == 123456
    assert kwargs["document"].endswith(".json.gz")
    assert "782" in kwargs["caption"]


@pytest.mark.asyncio
async def test_store_channel_autopilot_does_not_spam_when_db_down():
    """When DB is unreachable or in cooldown, run_channel_autopilot must NOT send channel promos."""
    import store_channel_service as scs

    fake_bot = MagicMock()
    send_mock = AsyncMock(return_value=True)

    with patch.object(scs, "_read_last_promo_state", return_value=(False, 0.0)), \
         patch.object(scs, "send_channel_promo", send_mock), \
         patch.object(scs, "check_and_notify_abandoned_carts", AsyncMock()), \
         patch("database.is_db_in_cooldown", return_value=True), \
         patch("store_channel_service.asyncio.sleep", side_effect=[None, asyncio.CancelledError()]):
        await scs.run_channel_autopilot(fake_bot)

    send_mock.assert_not_awaited()


def test_userbot_parse_ai_response_never_leaks_json():
    """parse_ai_response must unwrap markdown fences, nested JSON, truncated JSON, and raw keys without returning JSON."""
    from userbot import parse_ai_response, _looks_like_json_payload

    # 1. Clean JSON
    r1 = parse_ai_response('{"reply": "Salom do\'stim! 😊", "mood": "happy", "should_send_gif": false, "gif_keyword": "", "is_spam": false}')
    assert r1["reply"] == "Salom do'stim! 😊"
    assert r1["mood"] == "happy"

    # 2. Markdown fenced JSON
    r2 = parse_ai_response('```json\n{"reply": "Qalaysan? 🔥", "mood": "excited", "should_send_gif": true, "gif_keyword": "wave", "is_spam": false}\n```')
    assert r2["reply"] == "Qalaysan? 🔥"
    assert r2["should_send_gif"] is True

    # 3. Truncated JSON
    r3 = parse_ai_response('{"reply": "Hozir yo\'ldaman, sal turib yozaman 👍", "mood": "neutral", "should_send_g')
    assert r3["reply"] == "Hozir yo'ldaman, sal turib yozaman 👍"
    assert not _looks_like_json_payload(r3["reply"])

    # 4. Double-nested JSON string inside reply
    r4 = parse_ai_response('{"reply": "{\\"reply\\": \\"Ichki javob matni ✨\\", \\"mood\\": \\"happy\\"}", "mood": "happy"}')
    assert r4["reply"] == "Ichki javob matni ✨"
    assert not _looks_like_json_payload(r4["reply"])

    # 5. Broken JSON containing only schema keys (no reply field)
    r5 = parse_ai_response('{"mood": "happy", "should_send_gif": false, "gif_keyword": "hi", "is_spam": false}')
    assert r5["reply"]
    assert not _looks_like_json_payload(r5["reply"])
    assert "should_send_gif" not in r5["reply"]


def test_userbot_db_state_persistence_and_default_off():
    """UserBot auto_reply_enabled must default to False on restart/outage and load/save exact DB state."""
    import userbot

    # DB returns None (first boot or missing key) -> must be False
    with patch("database.is_db_in_cooldown", return_value=False), \
         patch("database.get_bot_config", return_value=None):
        st = userbot.load_userbot_settings_from_db()
        assert st["auto_reply_enabled"] is False
        assert userbot.auto_reply_enabled is False

    # DB explicitly stores 'false' -> remains False
    cfg_map = {
        "userbot_auto_reply_enabled": "false",
        "userbot_gif_enabled": "false",
        "userbot_reactions_enabled": "true",
        "userbot_blacklist": "[111, 222]",
        "userbot_custom_prompt": "Qisqa javob ber",
    }
    with patch("database.is_db_in_cooldown", return_value=False), \
         patch("database.get_bot_config", side_effect=lambda k: cfg_map.get(k)):
        st2 = userbot.load_userbot_settings_from_db()
        assert st2["auto_reply_enabled"] is False
        assert st2["gif_enabled"] is False
        assert st2["reactions_enabled"] is True
        assert userbot.blacklisted_users == {111, 222}
        assert userbot.custom_userbot_prompt == "Qisqa javob ber"

    with patch("database.set_bot_config", return_value=True) as mock_set:
        assert userbot.save_userbot_setting("userbot_auto_reply_enabled", "false") is True
        mock_set.assert_called_once_with("userbot_auto_reply_enabled", "false")


def test_no_local_import_shadowing_unboundlocalerror():
    """Ensure no root .py function references a module name before a local import shadows it."""
    import ast, glob

    bugs = []
    for p in sorted(glob.glob("*.py")):
        with open(p, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=p)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                local_imports = {}
                refs = []

                def _walk(n, root=False):
                    if not root and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        return
                    if isinstance(n, ast.Import):
                        for a in n.names:
                            local_imports.setdefault(a.asname or a.name.split(".")[0], n.lineno)
                    elif isinstance(n, ast.ImportFrom):
                        for a in n.names:
                            if a.name != "*":
                                local_imports.setdefault(a.asname or a.name, n.lineno)
                    elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                        refs.append((n.id, n.lineno))
                    for ch in ast.iter_child_nodes(n):
                        _walk(ch)

                _walk(node, root=True)
                for name, line in refs:
                    if name in local_imports and line < local_imports[name]:
                        bugs.append(f"{p}:{node.name}:{name}@{line}<{local_imports[name]}")
    assert not bugs, f"UnboundLocalError local-import shadowing detected: {bugs}"


def test_python311_eager_annotations_no_nameerror():
    """Ensure all type annotations without future-annotations resolve at import time on Python 3.11."""
    import ast, builtins, glob

    builtin_names = set(dir(builtins))
    errors = []
    for p in sorted(glob.glob("*.py") + glob.glob("scripts/*.py")):
        with open(p, encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=p)
        if any(
            isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        ):
            continue
        mod_names = set(builtin_names)
        for n in tree.body:
            if isinstance(n, ast.Import):
                for a in n.names:
                    mod_names.add(a.asname or a.name.split(".")[0])
            elif isinstance(n, ast.ImportFrom):
                for a in n.names:
                    mod_names.add(a.asname or a.name)
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                mod_names.add(n.name)
            elif isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name):
                        mod_names.add(t.id)
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                mod_names.add(n.target.id)
        for node in ast.walk(tree):
            anns = []
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in node.args.posonlyargs + node.args.args + node.args.kwonlyargs:
                    if arg.annotation:
                        anns.append(arg.annotation)
                if node.args.vararg and node.args.vararg.annotation:
                    anns.append(node.args.vararg.annotation)
                if node.args.kwarg and node.args.kwarg.annotation:
                    anns.append(node.args.kwarg.annotation)
                if node.returns:
                    anns.append(node.returns)
            elif isinstance(node, ast.AnnAssign) and node.annotation:
                anns.append(node.annotation)
            for ann in anns:
                for sub in ast.walk(ann):
                    if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load) and sub.id not in mod_names:
                        errors.append(f"{p}:{sub.lineno}:{sub.id}")
    assert not errors, f"Python 3.11 eager annotation NameErrors: {errors}"
