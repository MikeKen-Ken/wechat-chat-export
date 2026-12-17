# -*- coding: utf-8 -*-
"""Read-only bridge from wechat-client-mcp to qa-ken-wechat-audit customer profiles."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path
from typing import Any

from mcp_server import chat_bridge


def _utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def _sanitize_customer_id(raw: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(raw or "").strip()).strip("_")


def normalize_repo_key(repo_path: str | Path) -> str:
    """Return case-normalized resolved repository key for global project_bindings lookup."""
    return os.path.normcase(str(Path(repo_path).expanduser().resolve()))


def _ensure_binding_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS customers (
            customer_id TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            organization TEXT NOT NULL DEFAULT '',
            aliases_json TEXT NOT NULL DEFAULT '[]',
            notes TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS customer_chat_links (
            customer_id TEXT NOT NULL,
            chat_id TEXT NOT NULL,
            role_hint TEXT NOT NULL DEFAULT '',
            target_senders_json TEXT NOT NULL DEFAULT '[]',
            PRIMARY KEY (customer_id, chat_id)
        );
        CREATE TABLE IF NOT EXISTS project_bindings (
            repo_key TEXT PRIMARY KEY,
            repo_path TEXT NOT NULL,
            customer_id TEXT NOT NULL DEFAULT '',
            customer_name TEXT NOT NULL DEFAULT '',
            default_chat_json TEXT NOT NULL DEFAULT '{}',
            extra_chats_json TEXT NOT NULL DEFAULT '[]',
            notes TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        );
        """
    )
    existing = {r[1] for r in conn.execute("PRAGMA table_info(customers)").fetchall()}
    for col, ddl in (
        ("region", "TEXT NOT NULL DEFAULT ''"),
        ("timezone_note", "TEXT NOT NULL DEFAULT ''"),
        ("tz_offset_from_bj", "INTEGER"),
        ("manual_facts_json", "TEXT NOT NULL DEFAULT '[]'"),
    ):
        if col not in existing:
            conn.execute(f"ALTER TABLE customers ADD COLUMN {col} {ddl}")


def upsert_project_binding(
    repo_path: str | Path,
    *,
    customer_id: str = "",
    customer_name: str = "",
    default_chat: dict[str, Any] | None = None,
    extra_chats: list[str] | None = None,
    notes: str = "",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Store repo -> customer/chat binding in global audit.db (zero repo footprint)."""
    resolved_repo = Path(repo_path).expanduser().resolve()
    rkey = normalize_repo_key(resolved_repo)
    store_dir = resolve_audit_store_dir(out_dir)
    store_dir.mkdir(parents=True, exist_ok=True)
    db_path = store_dir / "audit.db"

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        _ensure_binding_tables(conn)
        prev_row = conn.execute("SELECT * FROM project_bindings WHERE repo_key=?", (rkey,)).fetchone()
        legacy = (
            chat_bridge._load_json_dict(chat_bridge.project_profile_path(resolved_repo))
            if prev_row is None
            else {}
        )

        prev_cid = str(prev_row["customer_id"] if prev_row else legacy.get("customer_id") or "").strip()
        prev_cname = str(prev_row["customer_name"] if prev_row else legacy.get("customer_name") or "").strip()
        prev_dc = (
            json.loads(prev_row["default_chat_json"] or "{}")
            if prev_row
            else (legacy.get("default_chat") if isinstance(legacy.get("default_chat"), dict) else {})
        )
        prev_extra = (
            json.loads(prev_row["extra_chats_json"] or "[]")
            if prev_row
            else (legacy.get("extra_chats") if isinstance(legacy.get("extra_chats"), list) else [])
        )
        prev_notes = str(prev_row["notes"] if prev_row else legacy.get("notes") or "").strip()

        eff_cid = str(customer_id or "").strip() or prev_cid
        eff_cname = str(customer_name or "").strip() or prev_cname
        eff_dc = dict(default_chat) if (isinstance(default_chat, dict) and default_chat) else dict(prev_dc or {})
        if extra_chats is not None:
            eff_extra: list[str] = []
            for ex in extra_chats:
                s = str(ex or "").strip()
                if s and s not in eff_extra:
                    eff_extra.append(s)
        else:
            eff_extra = [str(x).strip() for x in (prev_extra or []) if str(x).strip()]
        eff_notes = str(notes or "").strip() or prev_notes

        conn.commit()
    finally:
        conn.close()

    chat_queries: list[str] = []
    for k in ("username", "name", "folder"):
        v = str(eff_dc.get(k) or "").strip()
        if v and v not in chat_queries:
            chat_queries.append(v)
    for ex in eff_extra:
        if ex not in chat_queries:
            chat_queries.append(ex)

    profile_sync: dict[str, Any] = {"synced": False}
    if eff_cid or eff_cname:
        profile_sync = sync_customer_chat_binding(
            customer_id=eff_cid,
            customer_name=eff_cname,
            chat_queries=chat_queries,
            out_dir=out_dir,
        )
        if not eff_cid and profile_sync.get("customer_id"):
            eff_cid = str(profile_sync["customer_id"])
        if not eff_cname and profile_sync.get("customer_name"):
            eff_cname = str(profile_sync["customer_name"])

    now = _utc_now_iso()
    conn2 = sqlite3.connect(str(db_path))
    conn2.row_factory = sqlite3.Row
    conn2.execute("PRAGMA journal_mode=WAL;")
    try:
        _ensure_binding_tables(conn2)
        conn2.execute(
            """
            INSERT INTO project_bindings(
                repo_key, repo_path, customer_id, customer_name,
                default_chat_json, extra_chats_json, notes, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(repo_key) DO UPDATE SET
                repo_path=excluded.repo_path,
                customer_id=excluded.customer_id,
                customer_name=excluded.customer_name,
                default_chat_json=excluded.default_chat_json,
                extra_chats_json=excluded.extra_chats_json,
                notes=excluded.notes,
                updated_at=excluded.updated_at
            """,
            (
                rkey,
                str(resolved_repo),
                eff_cid,
                eff_cname,
                json.dumps(eff_dc, ensure_ascii=False),
                json.dumps(eff_extra, ensure_ascii=False),
                eff_notes,
                now,
            ),
        )
        conn2.commit()
    finally:
        conn2.close()

    return {
        "db_path": str(db_path),
        "profile_sync": profile_sync,
        "binding": {
            "repo_key": rkey,
            "repo_path": str(resolved_repo),
            "customer_id": eff_cid,
            "customer_name": eff_cname,
            "default_chat": eff_dc,
            "extra_chats": eff_extra,
            "notes": eff_notes,
            "updated_at": now,
        },
    }


def get_project_binding(
    repo_path: str | Path | None,
    *,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read repo binding from global audit.db first, falling back to legacy repo audit-profile.json."""
    if not repo_path:
        return {}
    resolved_repo = Path(repo_path).expanduser().resolve()
    rkey = normalize_repo_key(resolved_repo)
    store_dir = resolve_audit_store_dir(out_dir)
    db_path = store_dir / "audit.db"

    if db_path.is_file():
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        try:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_bindings'"
            ).fetchone()
            if has_tbl:
                row = conn.execute("SELECT * FROM project_bindings WHERE repo_key=?", (rkey,)).fetchone()
                if row:
                    dc = json.loads(row["default_chat_json"] or "{}")
                    extra = json.loads(row["extra_chats_json"] or "[]")
                    return {
                        "repo_key": row["repo_key"],
                        "repo_path": row["repo_path"],
                        "customer_id": row["customer_id"],
                        "customer_name": row["customer_name"],
                        "default_chat": dc if isinstance(dc, dict) and dc else None,
                        "extra_chats": extra if isinstance(extra, list) else [],
                        "notes": row["notes"],
                        "updated_at": row["updated_at"],
                        "source": "global_db",
                    }
        finally:
            conn.close()

    legacy = chat_bridge._load_json_dict(chat_bridge.project_profile_path(resolved_repo))
    if legacy:
        return {**legacy, "source": "repo_file"}
    return {}


def sync_customer_chat_binding(
    customer_id: str = "",
    customer_name: str = "",
    chat_queries: list[str] | None = None,
    *,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Best-effort sync of project customer anchor & chat queries into global audit.db."""
    cid_input = _sanitize_customer_id(customer_id)
    cname_input = str(customer_name or "").strip()
    if not cid_input and not cname_input:
        raise ValueError("customer_id 与 customer_name 不能同时为空。")

    store_dir = resolve_audit_store_dir(out_dir)
    db_path = store_dir / "audit.db"
    if not db_path.is_file():
        return {
            "synced": False,
            "reason": "audit_db_not_initialized",
            "customer_id": cid_input,
            "customer_name": cname_input,
        }

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS customers (
                customer_id TEXT PRIMARY KEY,
                display_name TEXT NOT NULL,
                organization TEXT NOT NULL DEFAULT '',
                aliases_json TEXT NOT NULL DEFAULT '[]',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS customer_chat_links (
                customer_id TEXT NOT NULL,
                chat_id TEXT NOT NULL,
                role_hint TEXT NOT NULL DEFAULT '',
                target_senders_json TEXT NOT NULL DEFAULT '[]',
                PRIMARY KEY (customer_id, chat_id)
            );
            """
        )

        cid = cid_input
        if not cid and cname_input:
            matched = _match_customer_by_name(conn, cname_input)
            if matched:
                cid = matched
            else:
                slug = _sanitize_customer_id(cname_input)
                cid = slug or f"cust_{hashlib.sha256(cname_input.encode('utf-8')).hexdigest()[:8]}"

        existing = conn.execute(
            "SELECT display_name, created_at FROM customers WHERE customer_id=?",
            (cid,),
        ).fetchone()
        now = _utc_now_iso()
        final_dname = cname_input or (existing["display_name"] if existing else cid)
        created_at = existing["created_at"] if existing else now

        conn.execute(
            """
            INSERT INTO customers(customer_id, display_name, organization, aliases_json, notes, created_at, updated_at)
            VALUES(?, ?, '', '[]', '', ?, ?)
            ON CONFLICT(customer_id) DO UPDATE SET
                display_name=CASE WHEN ? != '' THEN ? ELSE customers.display_name END,
                updated_at=excluded.updated_at
            """,
            (cid, final_dname, created_at, now, cname_input, final_dname),
        )

        has_chats_tbl = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chats'").fetchone()
        )
        chat_rows = (
            conn.execute("SELECT chat_id, chat_name, folder_name FROM chats ORDER BY chat_id").fetchall()
            if has_chats_tbl
            else []
        )

        seen_q: set[str] = set()
        linked_chat_ids: list[str] = []
        pending_ingest_chats: list[str] = []

        for raw_q in chat_queries or []:
            q = str(raw_q or "").strip()
            if not q or q in seen_q:
                continue
            seen_q.add(q)

            matched_cid: str | None = None
            for field in ("chat_id", "chat_name", "folder_name"):
                exact = [r["chat_id"] for r in chat_rows if str(r[field] or "").strip() == q]
                if len(exact) == 1:
                    matched_cid = exact[0]
                    break
            if not matched_cid:
                q_low = q.casefold()
                ci = [
                    r["chat_id"]
                    for r in chat_rows
                    if q_low in (
                        str(r["chat_id"] or "").strip().casefold(),
                        str(r["chat_name"] or "").strip().casefold(),
                        str(r["folder_name"] or "").strip().casefold(),
                    )
                ]
                if ci:
                    matched_cid = ci[0]

            if matched_cid:
                conn.execute(
                    """
                    INSERT INTO customer_chat_links(customer_id, chat_id, role_hint, target_senders_json)
                    VALUES(?, ?, '', '[]')
                    ON CONFLICT(customer_id, chat_id) DO NOTHING
                    """,
                    (cid, matched_cid),
                )
                if matched_cid not in linked_chat_ids:
                    linked_chat_ids.append(matched_cid)
            else:
                pending_ingest_chats.append(q)

        conn.commit()
        return {
            "synced": True,
            "customer_id": cid,
            "customer_name": final_dname,
            "linked_chat_ids": linked_chat_ids,
            "pending_ingest_chats": pending_ingest_chats,
        }
    finally:
        conn.close()


def resolve_audit_store_dir(out_dir: str | Path | None = None) -> Path:
    """Resolve <exports_dir>/../.wechat-audit-store cleanly."""
    exports_dir = chat_bridge.resolve_exports_dir(out_dir)
    return exports_dir.parent / ".wechat-audit-store"


def _connect_readonly(db_path: Path) -> sqlite3.Connection | None:
    if not db_path.is_file():
        return None
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    tables = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if not {"customers", "customer_chat_links", "customer_profiles", "chats", "messages_index"}.issubset(tables):
        conn.close()
        return None
    return conn


def _calc_freshness(
    conn: sqlite3.Connection,
    customer_id: str,
    last_seq_json: str,
) -> dict[str, Any]:
    last_seq_map = json.loads(last_seq_json or "{}") if last_seq_json else {}
    links = conn.execute(
        "SELECT chat_id FROM customer_chat_links WHERE customer_id=?",
        (customer_id,),
    ).fetchall()
    unprofiled = 0
    for ln in links:
        ch_id = ln["chat_id"]
        wm = int(last_seq_map.get(ch_id) or 0)
        cnt = conn.execute(
            "SELECT COUNT(*) FROM messages_index WHERE chat_id=? AND is_system=0 AND sort_seq > ?",
            (ch_id, wm),
        ).fetchone()[0]
        unprofiled += int(cnt or 0)
    return {
        "unprofiled_messages_count": unprofiled,
        "needs_incremental_update": unprofiled > 0,
    }


def _linked_chats_for(conn: sqlite3.Connection, customer_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT l.chat_id, l.role_hint, c.chat_name, c.chat_type, c.folder_name
        FROM customer_chat_links l
        JOIN chats c ON c.chat_id = l.chat_id
        WHERE l.customer_id = ?
        ORDER BY l.chat_id
        """,
        (customer_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def _match_customer_by_chat(conn: sqlite3.Connection, queries: list[str]) -> str | None:
    clean_qs = [q.strip().casefold() for q in queries if str(q or "").strip()]
    if not clean_qs:
        return None
    rows = conn.execute(
        """
        SELECT l.customer_id, l.chat_id, c.chat_name, c.folder_name
        FROM customer_chat_links l
        JOIN chats c ON c.chat_id = l.chat_id
        ORDER BY l.customer_id, l.chat_id
        """
    ).fetchall()
    for q in clean_qs:
        matched = {
            r["customer_id"]
            for r in rows
            if q in (
                str(r["chat_id"] or "").strip().casefold(),
                str(r["chat_name"] or "").strip().casefold(),
                str(r["folder_name"] or "").strip().casefold(),
            )
        }
        if len(matched) == 1:
            return next(iter(matched))
        if len(matched) > 1:
            return sorted(matched)[0]
    return None


def _match_customer_by_name(conn: sqlite3.Connection, query: str) -> str | None:
    q = str(query or "").strip().casefold()
    if not q:
        return None
    rows = conn.execute("SELECT customer_id, display_name, aliases_json FROM customers ORDER BY customer_id").fetchall()
    for r in rows:
        if q == str(r["customer_id"]).casefold() or q == str(r["display_name"]).casefold():
            return r["customer_id"]
        aliases = [str(a).strip().casefold() for a in json.loads(r["aliases_json"] or "[]")]
        if q in aliases:
            return r["customer_id"]
    return None


def get_customer_profile(
    customer: str = "",
    chat: str = "",
    repo_path: str | Path | None = None,
    *,
    include_internal: bool = True,
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Query global customer profile by customer name/id, chat name/id, or repo default_chat."""
    store_dir = resolve_audit_store_dir(out_dir)
    db_path = store_dir / "audit.db"
    conn = _connect_readonly(db_path)
    if conn is None:
        return {
            "found": False,
            "store_dir": str(store_dir),
            "customers": [],
            "message": "尚未初始化全局客户画像库，请先运行 qa-ken-wechat-audit（Phase 1B）。",
        }

    try:
        cust_q = str(customer or "").strip()
        chat_q = str(chat or "").strip()

        # List all profiled customers when no filter is supplied
        if not cust_q and not chat_q and not repo_path:
            rows = conn.execute(
                """
                SELECT c.*, p.version, p.profile_json, p.last_profiled_seq_json, p.updated_at AS profiled_at
                FROM customers c
                LEFT JOIN customer_profiles p ON p.customer_id = c.customer_id
                ORDER BY c.customer_id
                """
            ).fetchall()
            items: list[dict[str, Any]] = []
            for r in rows:
                cid = r["customer_id"]
                rkeys = set(r.keys())
                prof = json.loads(r["profile_json"] or "{}") if r["profile_json"] else {}
                card_path = store_dir / "profiles" / f"{cid}.md"
                items.append(
                    {
                        "customer_id": cid,
                        "display_name": r["display_name"],
                        "organization": r["organization"],
                        "region": str(r["region"] or "") if "region" in rkeys else "",
                        "timezone_note": str(r["timezone_note"] or "") if "timezone_note" in rkeys else "",
                        "tz_offset_from_bj": r["tz_offset_from_bj"] if "tz_offset_from_bj" in rkeys else None,
                        "manual_facts": json.loads(r["manual_facts_json"] or "[]") if ("manual_facts_json" in rkeys and r["manual_facts_json"]) else [],
                        "aliases": json.loads(r["aliases_json"] or "[]"),
                        "linked_chats": _linked_chats_for(conn, cid),
                        "profile_version": int(r["version"] or 0),
                        "summary_card": prof.get("summary_card") or {},
                        "card_md_path": str(card_path),
                        "card_exists": card_path.is_file(),
                        "updated_at": r["profiled_at"] or "",
                        **_calc_freshness(conn, cid, r["last_profiled_seq_json"] or "{}"),
                    }
                )
            return {
                "found": bool(items),
                "store_dir": str(store_dir),
                "customers": items,
            }

        target_cid: str | None = None
        if cust_q:
            target_cid = _match_customer_by_name(conn, cust_q)
        elif chat_q:
            target_cid = _match_customer_by_chat(conn, [chat_q])
        elif repo_path:
            prof_meta = get_project_binding(repo_path, out_dir=out_dir)
            explicit_cid = str(prof_meta.get("customer_id") or "").strip()
            if explicit_cid:
                target_cid = _match_customer_by_name(conn, explicit_cid)
            if not target_cid:
                explicit_cname = str(prof_meta.get("customer_name") or "").strip()
                if explicit_cname:
                    target_cid = _match_customer_by_name(conn, explicit_cname)
            if not target_cid:
                dc = prof_meta.get("default_chat")
                candidates: list[str] = []
                if isinstance(dc, dict):
                    for k in ("username", "name", "folder"):
                        v = str(dc.get(k) or "").strip()
                        if v:
                            candidates.append(v)
                elif isinstance(dc, str) and dc.strip():
                    candidates.append(dc.strip())
                extra = prof_meta.get("extra_chats")
                if isinstance(extra, list):
                    for ex in extra:
                        ex_s = str(ex or "").strip()
                        if ex_s and ex_s not in candidates:
                            candidates.append(ex_s)
                target_cid = _match_customer_by_chat(conn, candidates)

        if not target_cid:
            return {
                "found": False,
                "store_dir": str(store_dir),
                "message": "未找到匹配的客户画像记录，请先使用 profile-link 绑定会话并完成画像生成。",
            }

        row = conn.execute(
            """
            SELECT c.*, p.version, p.profile_json, p.telemetry_json,
                   p.last_profiled_seq_json, p.blind_spots_json, p.updated_at AS profiled_at
            FROM customers c
            LEFT JOIN customer_profiles p ON p.customer_id = c.customer_id
            WHERE c.customer_id = ?
            """,
            (target_cid,),
        ).fetchone()
        if not row:
            return {"found": False, "store_dir": str(store_dir), "message": f"未找到客户 {target_cid}"}

        prof = json.loads(row["profile_json"] or "{}") if row["profile_json"] else {}
        if not include_internal and isinstance(prof, dict):
            prof.pop("internal_strategy", None)

        telemetry = json.loads(row["telemetry_json"] or "{}") if row["telemetry_json"] else {}
        blinds = json.loads(row["blind_spots_json"] or "[]") if row["blind_spots_json"] else []
        freshness = _calc_freshness(conn, target_cid, row["last_profiled_seq_json"] or "{}")
        card_path = store_dir / "profiles" / f"{target_cid}.md"

        rkeys = set(row.keys())
        return {
            "found": True,
            "customer_id": target_cid,
            "display_name": row["display_name"],
            "organization": row["organization"],
            "region": str(row["region"] or "") if "region" in rkeys else "",
            "timezone_note": str(row["timezone_note"] or "") if "timezone_note" in rkeys else "",
            "tz_offset_from_bj": row["tz_offset_from_bj"] if "tz_offset_from_bj" in rkeys else None,
            "manual_facts": json.loads(row["manual_facts_json"] or "[]") if ("manual_facts_json" in rkeys and row["manual_facts_json"]) else [],
            "aliases": json.loads(row["aliases_json"] or "[]"),
            "linked_chats": _linked_chats_for(conn, target_cid),
            "version": int(row["version"] or 0),
            "updated_at": row["profiled_at"] or "",
            "profile": prof,
            "telemetry": telemetry,
            "blind_spots": blinds,
            "card_md_path": str(card_path),
            "card_exists": card_path.is_file(),
            "freshness": freshness,
        }
    finally:
        conn.close()


def upsert_customer_note(
    customer: str = "",
    repo_path: str | Path | None = None,
    *,
    region: str = "",
    timezone_note: str = "",
    tz_offset_from_bj: int | None = None,
    organization: str = "",
    add_facts: list[str] | None = None,
    notes: str = "",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Persist permanent manual background/timezone facts for a customer and refresh telemetry_json."""
    store_dir = resolve_audit_store_dir(out_dir)
    db_path = store_dir / "audit.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"尚未初始化全局审计库：{db_path}")

    target_cid = ""
    conn_ro = _connect_readonly(db_path)
    if conn_ro is not None:
        try:
            if str(customer or "").strip():
                target_cid = _match_customer_by_name(conn_ro, str(customer).strip()) or ""
            elif repo_path:
                prof_meta = get_project_binding(repo_path, out_dir=out_dir)
                for cand in (prof_meta.get("customer_id"), prof_meta.get("customer_name")):
                    if str(cand or "").strip():
                        target_cid = _match_customer_by_name(conn_ro, str(cand).strip()) or ""
                        if target_cid:
                            break
        finally:
            conn_ro.close()

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        _ensure_binding_tables(conn)
        if not target_cid and str(customer or "").strip():
            target_cid = _match_customer_by_name(conn, str(customer).strip()) or ""
        if not target_cid and repo_path:
            prof_meta = get_project_binding(repo_path, out_dir=out_dir)
            for cand in (prof_meta.get("customer_id"), prof_meta.get("customer_name")):
                if str(cand or "").strip():
                    target_cid = _match_customer_by_name(conn, str(cand).strip()) or ""
                    if target_cid:
                        break
        if not target_cid:
            raise KeyError("未找到匹配的客户记录，请先传入有效 customer 或绑定项目客户。")

        row = conn.execute("SELECT * FROM customers WHERE customer_id=?", (target_cid,)).fetchone()
        if not row:
            raise KeyError(f"客户不存在：{target_cid}")

        eff_org = str(organization or "").strip() or str(row["organization"] or "")
        eff_region = str(region or "").strip() or str(row["region"] or "")
        eff_tz_note = str(timezone_note or "").strip() or str(row["timezone_note"] or "")
        eff_tz_offset = int(tz_offset_from_bj) if tz_offset_from_bj is not None else row["tz_offset_from_bj"]
        eff_notes = str(notes or "").strip() or str(row["notes"] or "")

        facts = [str(f).strip() for f in json.loads(row["manual_facts_json"] or "[]") if str(f).strip()]
        for nf in add_facts or []:
            s = str(nf).strip()
            if s and s not in facts:
                facts.append(s)

        now = _utc_now_iso()
        conn.execute(
            """
            UPDATE customers SET
                organization=?, region=?, timezone_note=?, tz_offset_from_bj=?,
                manual_facts_json=?, notes=?, updated_at=?
            WHERE customer_id=?
            """,
            (
                eff_org,
                eff_region,
                eff_tz_note,
                eff_tz_offset,
                json.dumps(facts, ensure_ascii=False),
                eff_notes,
                now,
                target_cid,
            ),
        )

        telemetry_updated = False
        has_profiles_tbl = bool(
            conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='customer_profiles'").fetchone()
        )
        if has_profiles_tbl:
            prow = conn.execute("SELECT telemetry_json FROM customer_profiles WHERE customer_id=?", (target_cid,)).fetchone()
            if prow:
                tele = json.loads(prow["telemetry_json"] or "{}") if prow["telemetry_json"] else {}
                tele["region"] = eff_region
                tele["timezone_note"] = eff_tz_note
                tele["tz_offset_from_bj"] = eff_tz_offset
                tele["manual_facts"] = facts
                if eff_tz_offset is not None:
                    has_msgs_tbl = bool(
                        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages_index'").fetchone()
                    )
                    if has_msgs_tbl:
                        links = conn.execute(
                            "SELECT chat_id, target_senders_json FROM customer_chat_links WHERE customer_id=?",
                            (target_cid,),
                        ).fetchall()
                        local_ln = 0
                        cli_cnt = 0
                        for ln in links:
                            tsenders = {s.strip() for s in json.loads(ln["target_senders_json"] or "[]") if s.strip()}
                            mrows = conn.execute(
                                "SELECT time, sender, is_self, is_system FROM messages_index WHERE chat_id=?",
                                (ln["chat_id"],),
                            ).fetchall()
                            for mr in mrows:
                                if mr["is_system"] or mr["is_self"] == 1:
                                    continue
                                if tsenders and str(mr["sender"] or "") not in tsenders:
                                    continue
                                cli_cnt += 1
                                try:
                                    dt_obj = dt.datetime.strptime(str(mr["time"])[:19], "%Y-%m-%d %H:%M:%S")
                                    ldt = dt_obj + dt.timedelta(hours=int(eff_tz_offset))
                                    if ldt.hour >= 22 or ldt.hour < 2:
                                        local_ln += 1
                                except Exception:
                                    pass
                        tele["client_local_late_night_count"] = local_ln
                        tele["client_local_late_night_ratio"] = round(local_ln / cli_cnt, 4) if cli_cnt else 0.0
                conn.execute(
                    "UPDATE customer_profiles SET telemetry_json=?, updated_at=? WHERE customer_id=?",
                    (json.dumps(tele, ensure_ascii=False), now, target_cid),
                )
                telemetry_updated = True
        conn.commit()
    finally:
        conn.close()

    return {
        "ok": True,
        "customer_id": target_cid,
        "organization": eff_org,
        "region": eff_region,
        "timezone_note": eff_tz_note,
        "tz_offset_from_bj": eff_tz_offset,
        "manual_facts": facts,
        "telemetry_updated": telemetry_updated,
        "card_md_path": str(store_dir / "profiles" / f"{target_cid}.md"),
    }


def get_reply_profile_guidance(
    repo_path: str | Path,
    *,
    out_dir: str | Path | None = None,
) -> dict[str, Any] | None:
    """Fail-open helper returning communication calibration alongside draft_text without leaking into draft_text."""
    try:
        res = get_customer_profile(repo_path=repo_path, include_internal=True, out_dir=out_dir)
    except Exception:
        return None
    if not res.get("found"):
        return None
    prof = res.get("profile") or {}
    if not prof:
        return None

    sc = prof.get("summary_card") or {}
    safe_g = prof.get("safe_reply_guidance") or {}
    internal_s = prof.get("internal_strategy") or {}

    return {
        "internal_only_not_in_draft": True,
        "customer_id": res.get("customer_id"),
        "display_name": res.get("display_name"),
        "version": res.get("version"),
        "decision_role": sc.get("decision_role"),
        "tech_level": sc.get("tech_level"),
        "ai_level": sc.get("ai_level"),
        "relationship_trend": sc.get("relationship_trend"),
        "safe_reply_guidance": safe_g,
        "anti_anger_warning": internal_s.get("anti_anger_playbook") or "",
        "card_md_path": res.get("card_md_path"),
        "freshness": res.get("freshness"),
    }
