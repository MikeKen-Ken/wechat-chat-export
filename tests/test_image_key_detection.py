# -*- coding: utf-8 -*-
import hashlib
import importlib.util
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]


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
            "_image_key_exporter_core",
            ROOT / "exporter_core.py",
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


def create_image_message_db(path: Path, username: str):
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
        ts = int(datetime(2026, 12, 17, 12, 0, 0).timestamp())
        conn.execute(
            f'INSERT INTO "Msg_{md5hex}" VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            (1, 3, 9001, 2, ts, "<img/>", None, None, None, 100),
        )
        conn.commit()
    finally:
        conn.close()


class FakeDB:
    def __init__(self, msg_db_path: Path):
        self.msg_db_path = msg_db_path
        self.self_username = "wxid_self"
        self.nicks = {"wxid_self": "我", "wxid_client": "客户A"}

    def _message_dbs(self):
        return ["message/message_0.db"]

    def _open(self, _rel):
        return sqlite3.connect(self.msg_db_path.as_uri() + "?mode=ro", uri=True)

    def _nickname_index(self):
        return dict(self.nicks)

    def get_self_info(self):
        return {"username": self.self_username}


class ImageKeyDetectionTests(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        root = Path(self.td.name)
        self.out = root / "out"
        self.msg_db = root / "message_0.db"
        create_image_message_db(self.msg_db, "wxid_client")
        self.contact = {"username": "wxid_client", "name": "客户A", "is_group": False}

    def tearDown(self):
        self.td.cleanup()

    def test_fallback_derived_key_suppresses_cfg_error_and_updates_cache(self):
        md_instance = Mock()
        md_instance._cfg_dword = None
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db = FakeDB(self.msg_db)
        cache = {}
        logs = []

        def fake_detect(md):
            md._cfg_dword = 461671680
            return ("0123456789abcdef", 0x30)

        with (
            patch.object(core, "_index_image_files", return_value={"sample": [Path("fake.dat")]}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, "未能从当前微信进程提取 cfgDword / image_digest")),
            patch.object(core, "_detect_image_keys_fast", side_effect=fake_detect),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
        ):
            core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                index_cache=cache,
                progress=logs.append,
            )

        self.assertFalse(any("图片解密配置暂未获取" in line for line in logs))
        self.assertIn("图片解密密钥已就绪。", logs)
        self.assertEqual(cache.get("cfg_probe"), (461671680, None))

    def test_failed_detection_still_logs_cfg_error_and_fallback_hint(self):
        md_instance = Mock()
        md_instance._cfg_dword = None
        core = load_core(media_downloader_mock=Mock(return_value=md_instance))
        db = FakeDB(self.msg_db)
        cache = {}
        logs = []

        with (
            patch.object(core, "_index_image_files", return_value={"sample": [Path("fake.dat")]}),
            patch.object(core, "_ensure_cfg_dword", return_value=(None, "未能从当前微信进程提取 cfgDword / image_digest")),
            patch.object(core, "_detect_image_keys_fast", return_value=None),
            patch.object(core, "_write_image_from_row", return_value=(None, "未下载原图")),
        ):
            core._export_chat_impl(
                out_root=self.out,
                db=db,
                contact=self.contact,
                export_images=True,
                index_cache=cache,
                progress=logs.append,
            )

        self.assertIn("图片解密配置暂未获取：未能从当前微信进程提取 cfgDword / image_digest", logs)
        self.assertIn(
            "未获取到图片解密密钥（可先在微信内点击原图查看后重试）；将优先回退导出微信明文缩略图。",
            logs,
        )
        self.assertEqual(
            cache.get("cfg_probe"),
            (None, "未能从当前微信进程提取 cfgDword / image_digest"),
        )

    def test_detect_image_keys_fast_prefers_derived_and_supports_both_persist_signatures(self):
        core = load_core()

        md_two_arg = Mock()
        md_two_arg._collect_templates.return_value = []
        md_two_arg._get_xor_key.return_value = 0x11
        md_two_arg._derive_cfg_key.return_value = ("derived_aes_key", 0x22)
        res_two = core._detect_image_keys_fast(md_two_arg)
        self.assertEqual(res_two, ("derived_aes_key", 0x22))
        md_two_arg._persist_key.assert_called_once_with("derived_aes_key", 0x22)
        md_two_arg._scan_aes_key.assert_not_called()

        class SingleArgPersistMD:
            def __init__(self):
                self.persisted = []

            def _collect_templates(self):
                return []

            def _get_xor_key(self, _templates):
                return 0x33

            def _derive_cfg_key(self):
                return ("derived_single", None)

            def _persist_key(self, aes_key):
                self.persisted.append(aes_key)

        md_one_arg = SingleArgPersistMD()
        res_one = core._detect_image_keys_fast(md_one_arg)
        self.assertEqual(res_one, ("derived_single", 0x33))
        self.assertEqual(md_one_arg.persisted, ["derived_single"])


if __name__ == "__main__":
    unittest.main()
