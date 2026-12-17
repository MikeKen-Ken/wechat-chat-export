# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
IMAGE_HASH = "0123456789abcdef0123456789abcdef"


def load_core(media_downloader_mock=None):
    wechatauto = ModuleType("wechatauto")
    wechatauto.WeChatDB = Mock(side_effect=AssertionError("Real WeChatDB is forbidden"))
    wechatauto.MediaDownloader = media_downloader_mock or Mock(
        side_effect=AssertionError("MediaDownloader should not be constructed")
    )

    zstandard = ModuleType("zstandard")
    zstandard.ZstdDecompressor = Mock(side_effect=AssertionError("No zstd fixtures"))

    pillow = ModuleType("PIL")
    pillow.Image = Mock()
    pillow.ImageStat = Mock()

    with patch.dict(sys.modules, {
        "wechatauto": wechatauto,
        "zstandard": zstandard,
        "PIL": pillow,
    }):
        spec = importlib.util.spec_from_file_location(
            "_thumb_upgrade_exporter_core",
            ROOT / "exporter_core.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def create_message_db(path: Path, username: str, messages: list[dict]):
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE Name2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (1, 'wxid_self')")
        conn.execute("INSERT INTO Name2Id(rowid, user_name) VALUES (2, ?)", (username,))

        md5hex = hashlib.md5(username.encode("utf-8")).hexdigest()
        conn.execute(
            f'CREATE TABLE "Msg_{md5hex}" ('
            "local_id INTEGER, local_type INTEGER, server_id INTEGER, "
            "real_sender_id INTEGER, create_time INTEGER, message_content TEXT, "
            "source TEXT, compress_content BLOB, packed_info_data BLOB, sort_seq INTEGER)"
        )
        for m in messages:
            conn.execute(
                f'INSERT INTO "Msg_{md5hex}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (
                    m["local_id"],
                    m.get("local_type", 3),
                    m.get("server_id", 8000 + m["local_id"]),
                    m.get("real_sender_id", 2),
                    m["create_time"],
                    m.get("message_content", "<img/>"),
                    m.get("source"),
                    m.get("compress_content"),
                    m.get("packed_info_data"),
                    m["sort_seq"],
                ),
            )
        conn.commit()
    finally:
        conn.close()


def create_resource_db(path: Path, username: str, entries: list[tuple[int, bytes]]):
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE ChatName2Id (rowid INTEGER PRIMARY KEY, user_name TEXT)")
        conn.execute("INSERT INTO ChatName2Id(rowid, user_name) VALUES (1, ?)", (username,))
        conn.execute(
            "CREATE TABLE MessageResourceInfo (chat_id INTEGER, message_local_id INTEGER, packed_info BLOB)"
        )
        for lid, packed in entries:
            conn.execute(
                "INSERT INTO MessageResourceInfo VALUES (1, ?, ?)",
                (lid, packed),
            )
        conn.commit()
    finally:
        conn.close()


class FakeDB:
    def __init__(self, msg_db_path: Path, account_dir: Path, resource_db_path: Path | None = None):
        self.msg_db_path = msg_db_path
        self.resource_db_path = resource_db_path
        self.account_dir = str(account_dir)
        self.self_username = "wxid_self"
        self.nicks = {"wxid_self": "我", "wxid_client": "客户A"}
        self._db_files = [("message/message_0.db", str(msg_db_path))]
        if resource_db_path is not None:
            self._db_files.append(("message/message_resource.db", str(resource_db_path)))

    def _message_dbs(self):
        return ["message/message_0.db"]

    def _find_weixin_pids(self):
        return []

    def _open(self, rel):
        if rel == "message/message_resource.db" and self.resource_db_path is not None:
            return sqlite3.connect(self.resource_db_path.as_uri() + "?mode=ro", uri=True)
        return sqlite3.connect(self.msg_db_path.as_uri() + "?mode=ro", uri=True)

    def _nickname_index(self):
        return dict(self.nicks)

    def get_self_info(self):
        return {"username": self.self_username}


class ThumbnailUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.out = self.root / "out"
        self.account_dir = self.root / "wx_account"
        self.username = "wxid_client"
        self.chat_md5 = hashlib.md5(self.username.encode("utf-8")).hexdigest()
        self.img_attach_dir = self.account_dir / "msg" / "attach" / self.chat_md5 / "2026-12" / "Img"
        self.img_attach_dir.mkdir(parents=True, exist_ok=True)
        self.msg_db = self.root / "message_0.db"
        self.resource_db = self.root / "message_resource.db"
        self.contact = {"username": self.username, "name": "客户A", "is_group": False}
        self.ts = int(datetime(2026, 12, 17, 10, 0, 0).timestamp())
        create_message_db(
            self.msg_db,
            self.username,
            [{"local_id": 7, "local_type": 3, "sort_seq": 100, "create_time": self.ts}],
        )
        create_resource_db(
            self.resource_db,
            self.username,
            [(7, b"\x12\x22\x0a\x20" + IMAGE_HASH.encode("ascii"))],
        )
        self.plain_thumb = self.root / "plain_thumb.jpg"
        self.plain_thumb.write_bytes(b"\xff\xd8\xffthumb-bytes")

    def tearDown(self):
        self.td.cleanup()

    def _seed_initial_thumbnail_export(self, core):
        db = FakeDB(self.msg_db, self.account_dir, self.resource_db)
        with (
            patch.object(core, "_ensure_cfg_dword", return_value=(None, None)),
            patch.object(core, "_find_plain_thumbnail", return_value=self.plain_thumb),
        ):
            res = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=False,
            )
        data = json.loads(Path(res["json"]).read_text(encoding="utf-8-sig"))
        self.assertEqual(data["messages"][0]["media"]["variant"], "thumbnail-cache")
        self.assertTrue(data["messages"][0]["media"]["available"])
        return db, Path(res["json"]), Path(res["md"])

    def test_incremental_automatically_upgrades_thumbnail_cache_to_high_image(self):
        md_instance = Mock()
        md_instance.decrypt_image.return_value = b"\xff\xd8\xff" + b"high-res-image"
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db, json_path, md_path = self._seed_initial_thumbnail_export(core)

        # Now high-res encrypted .dat exists locally and decryption keys are available.
        high_dat = self.img_attach_dir / f"{IMAGE_HASH}_h.dat"
        high_dat.write_bytes(b"\x07\x08V2\x08\x07" + b"cipher-bytes")
        logs = []
        with (
            patch.object(core, "_ensure_cfg_dword", return_value=(461671680, None)),
            patch.object(core, "_detect_image_keys_fast", return_value=("0123456789abcdef", 0x30)),
            patch.object(core, "_find_plain_thumbnail", return_value=self.plain_thumb),
        ):
            res_inc = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=True,
                progress=logs.append,
            )

        self.assertFalse(res_inc["no_new_messages"])
        self.assertEqual(res_inc["added_message_count"], 0)
        self.assertEqual(res_inc["repaired_media_count"], 1)
        self.assertTrue(any("升级历史缩略图 1 条" in line for line in logs))
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        media = data["messages"][0]["media"]
        self.assertEqual(media["variant"], "high")
        self.assertTrue(media["path"].endswith("_high.jpg"))
        self.assertIn("_high.jpg", md_path.read_text(encoding="utf-8-sig"))
        self.assertEqual(md_instance.decrypt_image.call_count, 1)

        # Second incremental run must see high image and do nothing.
        res_again = core._export_chat_impl(
            out_root=self.out,
            db=db,
            contact=self.contact,
            export_images=True,
            incremental=True,
        )
        self.assertTrue(res_again["no_new_messages"])
        self.assertEqual(md_instance.decrypt_image.call_count, 1)

    def test_incremental_skips_thumbnail_when_only_t_dat_exists(self):
        md_instance = Mock()
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db, json_path, _ = self._seed_initial_thumbnail_export(core)
        mtime_before = json_path.stat().st_mtime_ns

        (self.img_attach_dir / f"{IMAGE_HASH}_t.dat").write_bytes(b"thumb-dat")
        with patch.object(core, "_write_image_from_row", side_effect=AssertionError("should not rewrite image")):
            res = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=True,
            )

        self.assertTrue(res["no_new_messages"])
        self.assertEqual(json_path.stat().st_mtime_ns, mtime_before)

    def test_wxgf_fallback_marks_ledger_once_without_looping(self):
        md_instance = Mock()
        md_instance.decrypt_image.return_value = b"wxgf" + b"hevc-payload"
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db, json_path, _ = self._seed_initial_thumbnail_export(core)

        (self.img_attach_dir / f"{IMAGE_HASH}_h.dat").write_bytes(b"\x07\x08V2\x08\x07" + b"cipher")
        with (
            patch.object(core, "_ensure_cfg_dword", return_value=(461671680, None)),
            patch.object(core, "_detect_image_keys_fast", return_value=("0123456789abcdef", 0x30)),
            patch.object(core, "_find_plain_thumbnail", return_value=self.plain_thumb),
        ):
            res1 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=True,
            )

        self.assertTrue(res1["no_new_messages"])
        self.assertEqual(res1["repaired_media_count"], 0)
        self.assertEqual(md_instance.decrypt_image.call_count, 1)
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        self.assertTrue(data["messages"][0]["media"].get("wxgf_fallback"))

        # Second incremental run must not invoke decrypt_image again.
        with patch.object(core, "_write_image_from_row", side_effect=AssertionError("should skip wxgf_fallback")):
            res2 = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=True,
            )
        self.assertTrue(res2["no_new_messages"])
        self.assertEqual(md_instance.decrypt_image.call_count, 1)

    def test_missing_image_key_keeps_thumbnail_without_wxgf_marker(self):
        md_instance = Mock()
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db, json_path, _ = self._seed_initial_thumbnail_export(core)

        (self.img_attach_dir / f"{IMAGE_HASH}_h.dat").write_bytes(b"\x07\x08V2\x08\x07" + b"cipher")
        with (
            patch.object(core, "_ensure_cfg_dword", return_value=(None, "no key")),
            patch.object(core, "_detect_image_keys_fast", return_value=None),
            patch.object(core, "_find_plain_thumbnail", return_value=self.plain_thumb),
        ):
            res = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=True,
            )

        self.assertTrue(res["no_new_messages"])
        self.assertEqual(res["repaired_media_count"], 0)
        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        self.assertIsNone(data["messages"][0]["media"].get("wxgf_fallback"))
        self.assertEqual(data["messages"][0]["media"]["variant"], "thumbnail-cache")

    def test_ignored_thumbnail_is_never_upgraded(self):
        md_instance = Mock()
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db, json_path, _ = self._seed_initial_thumbnail_export(core)

        data = json.loads(json_path.read_text(encoding="utf-8-sig"))
        data["messages"][0]["media"]["triage_status"] = "ignored"
        json_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8-sig")

        (self.img_attach_dir / f"{IMAGE_HASH}_h.dat").write_bytes(b"\x07\x08V2\x08\x07" + b"cipher")
        with patch.object(core, "_write_image_from_row", side_effect=AssertionError("ignored must stay skipped")):
            res = core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                incremental=True,
            )
        self.assertTrue(res["no_new_messages"])


if __name__ == "__main__":
    unittest.main()
