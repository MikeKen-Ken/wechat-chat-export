# -*- coding: utf-8 -*-
"""Regression tests for special WeChat message parsing, schema upgrade, and downstream integration."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import attachment_triage
import export_range
import exporter_core
import llm_formatter
import scheduler
from mcp_server import chat_bridge


class _FakeDB:
    def __init__(self, rows: list[dict], *, self_username="wxid_me", nicks=None, account_dir=""):
        self._rows = list(rows)
        self._self_username = self_username
        self._nicks = dict(nicks or {})
        self.account_dir = account_dir
        self._db_files = []

    def _message_dbs(self):
        return ["message_0.db"]

    def _open(self, _rel):
        return None

    def get_self_info(self):
        return {"username": self._self_username, "nick_name": "我", "remark": ""}

    def _nickname_index(self):
        return dict(self._nicks)


class SpecialMessageParsingTests(unittest.TestCase):
    def test_composite_local_type_low_and_high(self) -> None:
        self.assertEqual(exporter_core.low_type((17 << 32) | 11000), 11000)
        self.assertEqual(exporter_core.low_type((57 << 32) | 49), 49)
        self.assertEqual(exporter_core.low_type(8594229559345), 49)
        self.assertEqual(exporter_core.high_type(8594229559345), 2001)
        self.assertEqual(export_range._low_type((17 << 32) | 11000), 11000)

        self.assertEqual(exporter_core.parse_content((17 << 32) | 11000, b""), "[动画表情]")
        details_rp = exporter_core._parse_message_details(8594229559345, "恭喜发财")
        self.assertEqual(details_rp["type"], "红包")
        self.assertEqual(details_rp["content"], "[红包] 恭喜发财")

    def test_decode_blob_container_header_and_tail_padding(self) -> None:
        # Fake 10-byte container header starting with ZSTD magic + UTF-8 payload + \x01\x00 tail
        blob = b"\x28\xb5\x2f\xfd\x00\x00\x00\x00\x00\x00" + "收到，下午发你".encode("utf-8") + b"\x01\x00\xff\xfe"
        self.assertEqual(exporter_core.decode_blob(blob), "收到，下午发你")

        plain_tail = "普通消息内容".encode("utf-8") + b"\x01\x00\xab\xcd"
        self.assertEqual(exporter_core.decode_blob(plain_tail), "普通消息内容")

    def test_transfer_and_unknown_paysubtype(self) -> None:
        xml_init = (
            "<msg><appmsg><title>微信转账</title><des>收到转账500.00元</des><type>2000</type>"
            "<url>https://support.weixin.qq.com/cgi-bin/mmsupport-bin/readtemplate?t=common_page__upgrade</url>"
            "<wcpayinfo><paysubtype>1</paysubtype><feedesc>￥500.00</feedesc>"
            "<pay_memo>一期定金</pay_memo><transferid>tf_001</transferid>"
            "<transcationid>tx_001</transcationid></wcpayinfo></appmsg></msg>"
        )
        d1 = exporter_core._parse_message_details(49, xml_init)
        self.assertEqual(d1["type"], "转账")
        self.assertEqual(d1["content"], "[转账] 发起转账 ￥500.00｜备注：一期定金")
        self.assertEqual(d1["pay_info"]["amount"], "￥500.00")
        self.assertEqual(d1["pay_info"]["status_label"], "发起转账")
        self.assertEqual(d1["pay_info"]["memo"], "一期定金")
        self.assertEqual(d1["pay_info"]["transfer_id"], "tf_001")

        xml_received = (
            "<msg><appmsg><title>微信转账</title><des>已收钱</des><type>2000</type>"
            "<wcpayinfo><paysubtype>3</paysubtype><feedesc>￥500.00</feedesc></wcpayinfo></appmsg></msg>"
        )
        d3 = exporter_core._parse_message_details(49, xml_received)
        self.assertEqual(d3["content"], "[转账] 已收款 ￥500.00")

        xml_unknown = (
            "<msg><appmsg><title>微信转账</title><type>2000</type>"
            "<wcpayinfo><paysubtype>99</paysubtype><feedesc>￥88.00</feedesc></wcpayinfo></appmsg></msg>"
        )
        du = exporter_core._parse_message_details(49, xml_unknown)
        self.assertEqual(du["content"], "[转账] 状态(99) ￥88.00")
        self.assertEqual(du["pay_info"]["status_code"], "99")

    def test_red_packet_and_group_collect(self) -> None:
        rp_xml = (
            "<msg><appmsg><title>微信红包</title><type>2001</type>"
            "<url>https://support.weixin.qq.com/upgrade</url>"
            "<wcpayinfo><sendertitle>恭喜发财，开工大吉</sendertitle><paymsgid>pm_1</paymsgid></wcpayinfo>"
            "</appmsg></msg>"
        )
        d_rp = exporter_core._parse_message_details(49, rp_xml)
        self.assertEqual(d_rp["type"], "红包")
        self.assertEqual(d_rp["content"], "[红包] 恭喜发财，开工大吉")
        self.assertEqual(d_rp["pay_info"]["kind"], "red_packet")

        gc_xml = (
            "<msg><appmsg><title>群收款</title><des>聚餐AA每人120元</des><type>2003</type>"
            "<wcpayinfo><billno>b_100</billno><feedesc>￥120.00</feedesc></wcpayinfo>"
            "</appmsg></msg>"
        )
        d_gc = exporter_core._parse_message_details(49, gc_xml)
        self.assertEqual(d_gc["type"], "群收款")
        self.assertIn("[群收款]", d_gc["content"])
        self.assertIn("聚餐AA每人120元", d_gc["content"])

    def test_merged_forward_expansion_and_nested(self) -> None:
        nested_rec = (
            "<recordinfo><datalist count=\"1\">"
            "<dataitem datatype=\"1\"><sourcename>老板</sourcename><sourcetime>2026-12-01 09:00</sourcetime>"
            "<datadesc>先做登录优化</datadesc></dataitem>"
            "</datalist></recordinfo>"
        )
        import html
        escaped_nested = html.escape(nested_rec)
        fwd_xml = (
            '<msg><appmsg><title>群聊的聊天记录</title><des>A: 需求1</des><type>19</type>'
            '<recorditem><![CDATA[<recordinfo><datalist count="4">'
            '<dataitem datatype="1"><sourcename>客户A</sourcename><sourcetime>2026-12-01 10:00</sourcetime><datadesc>完整需求内容</datadesc></dataitem>'
            '<dataitem datatype="2"><sourcename>客户A</sourcename><sourcetime>2026-12-01 10:01</sourcetime></dataitem>'
            '<dataitem datatype="8"><sourcename>客户B</sourcename><sourcetime>2026-12-01 10:05</sourcetime><datatitle>需求说明书.pdf</datatitle></dataitem>'
            f'<dataitem datatype="17"><sourcename>客户B</sourcename><sourcetime>2026-12-01 10:06</sourcetime><datatitle>私聊记录</datatitle><recorditem>{escaped_nested}</recorditem></dataitem>'
            '</datalist></recordinfo>]]></recorditem></appmsg></msg>'
        )
        d = exporter_core._parse_message_details(49, fwd_xml)
        self.assertEqual(d["type"], "合并转发")
        self.assertIn("[合并转发] 群聊的聊天记录（共 4 条）", d["content"])
        self.assertIn("完整需求内容", d["content"])
        self.assertIn("[文件] 需求说明书.pdf", d["content"])
        self.assertIn("[合并转发] 私聊记录（共 1 条）", d["content"])
        self.assertEqual(len(d["forwarded_messages"]), 4)

    def test_deep_quote_reply(self) -> None:
        import html
        ref_transfer = html.escape(
            "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>3</paysubtype>"
            "<feedesc>￥2000.00</feedesc><pay_memo>尾款</pay_memo></wcpayinfo></appmsg></msg>"
        )
        quote_xml = (
            "<msg><appmsg><title>这笔收到了</title><type>57</type>"
            f"<refermsg><type>49</type><displayname>财务</displayname><content>{ref_transfer}</content></refermsg>"
            "</appmsg></msg>"
        )
        out = exporter_core.parse_content(49, quote_xml)
        self.assertIn("这笔收到了", out)
        self.assertIn("引用 财务：[转账] 已收款 ￥2000.00｜备注：尾款", out)

        ref_voice = html.escape('<voicemsg voicelength="5000" /><voicetrans transtext="明天下午开会" />')
        quote_voice_xml = (
            "<msg><appmsg><title>好的</title><type>57</type>"
            f"<refermsg><type>34</type><displayname>张总</displayname><content>{ref_voice}</content></refermsg>"
            "</appmsg></msg>"
        )
        out_v = exporter_core.parse_content(49, quote_voice_xml)
        self.assertIn("引用 张总：[语音] 明天下午开会", out_v)

    def test_voip_location_cards_and_miniapp_and_subtypes(self) -> None:
        voip_xml = '<voipmsg type="VoIPBubbleMsg"><VoIPBubbleMsg><msg><![CDATA[通话时长 25:13]]></msg><roomtype>1</roomtype></VoIPBubbleMsg></voipmsg>'
        d_voip = exporter_core._parse_message_details(50, voip_xml)
        self.assertEqual(d_voip["type"], "音视频通话")
        self.assertEqual(d_voip["content"], "[语音通话] 通话时长 25:13")

        loc_xml = '<msg><location x="31.23" y="121.47" poiname="外滩" label="上海市黄浦区中山东一路" /></msg>'
        d_loc = exporter_core._parse_message_details(48, loc_xml)
        self.assertEqual(d_loc["type"], "位置")
        self.assertEqual(d_loc["content"], "[位置] 外滩（上海市黄浦区中山东一路）")
        self.assertEqual(d_loc["location_info"]["lat"], "31.23")

        card_xml = '<msg username="wxid_test" nickname="张三" alias="zhangsan123" />'
        d_card = exporter_core._parse_message_details(42, card_xml)
        self.assertEqual(d_card["type"], "名片")
        self.assertEqual(d_card["content"], "[名片] 张三（微信号：zhangsan123）")

        wecom_xml = '<msg username="1688@openim" nickname="李经理" openimdesc="XX科技" />'
        d_wecom = exporter_core._parse_message_details(66, wecom_xml)
        self.assertEqual(d_wecom["type"], "企业微信名片")
        self.assertEqual(d_wecom["content"], "[企业微信名片] 李经理（企业：XX科技）")

        mini_xml = (
            "<msg><appmsg><title>项目排期表_v3</title><type>33</type>"
            "<sourcedisplayname>腾讯文档</sourcedisplayname>"
            "<url>https://support.weixin.qq.com/upgrade</url>"
            "<weappinfo><appid>wx123</appid></weappinfo></appmsg></msg>"
        )
        d_mini = exporter_core._parse_message_details(49, mini_xml)
        self.assertEqual(d_mini["type"], "小程序")
        self.assertEqual(d_mini["content"], "[小程序] 腾讯文档：项目排期表_v3")

        solitaire_xml = "<msg><appmsg><title>周五团建接龙\n1. 张三</title><type>53</type></appmsg></msg>"
        self.assertEqual(exporter_core._parse_message_details(49, solitaire_xml)["type"], "群接龙")

        live_xml = "<msg><appmsg><type>63</type><finderLive><nickname>主播A</nickname><desc>新品发布会</desc></finderLive></appmsg></msg>"
        d_live = exporter_core._parse_message_details(49, live_xml)
        self.assertEqual(d_live["type"], "视频号直播")
        self.assertEqual(d_live["content"], "[视频号直播] 主播A：新品发布会")

        music_xml = "<msg><appmsg><title>晴天</title><des>周杰伦</des><type>3</type></appmsg></msg>"
        self.assertEqual(exporter_core._parse_message_details(49, music_xml)["content"], "[音乐] 晴天 - 周杰伦")

    def test_system_10002_pat_revoke_and_template(self) -> None:
        pat_xml = (
            '<sysmsg type="pat"><pat><fromusername>wxid_a</fromusername>'
            '<pattedusername>wxid_me</pattedusername>'
            '<template><![CDATA["${wxid_a}" 拍了拍 "${wxid_me}"]]></template></pat></sysmsg>'
        )
        d_pat = exporter_core._parse_message_details(
            10002, pat_xml, nicks={"wxid_a": "客户A"}, self_username="wxid_me"
        )
        self.assertEqual(d_pat["type"], "系统消息")
        self.assertEqual(d_pat["content"], '[系统] "客户A" 拍了拍 "我"')
        identity, _ = exporter_core.resolve_sender(
            {"local_type": 10002}, False, "wxid_a", "客户A", {}, "wxid_me"
        )
        self.assertEqual(identity["sender_status"], "system")
        self.assertEqual(identity["sender"], "系统消息")

        revoke_xml = '<sysmsg type="revokemsg"><revokemsg><replacemsg><![CDATA["客户A" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>'
        self.assertEqual(
            exporter_core.parse_content(10002, revoke_xml),
            '[撤回] "客户A" 撤回了一条消息',
        )

        tpl_xml = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template type="tmpl_type_profile">'
            '<template><![CDATA[$username$邀请$names$加入了群聊]]></template>'
            '<link_list>'
            '<link name="username"><memberlist><member><nickname><![CDATA[张三]]></nickname></member></memberlist></link>'
            '<link name="names"><memberlist><member><nickname><![CDATA[李四]]></nickname></member><member><nickname><![CDATA[王五]]></nickname></member></memberlist></link>'
            '</link_list></content_template></sysmsgtemplate></sysmsg>'
        )
        self.assertEqual(
            exporter_core.parse_content(10002, tpl_xml),
            "[系统] 张三邀请李四、王五加入了群聊",
        )

        inline_xml = '<sysmsg type="paymsg"><content><![CDATA[你领取了<_wc_custom_link_ color="#000">客户A</_wc_custom_link_>的红包]]></content></sysmsg>'
        self.assertEqual(exporter_core.parse_content(10000, inline_xml), "[系统] 你领取了客户A的红包")

    def test_downstream_compact_and_triage_classification(self) -> None:
        msgs = [
            {
                "local_id": 1,
                "type": "转账",
                "type_code": 49,
                "sender": "客户",
                "time": "2026-12-10 10:00:00",
                "content": "[转账] 发起转账 ￥500.00｜备注：定金",
                "sort_seq": 100,
            },
            {
                "local_id": 2,
                "type": "文本",
                "type_code": (1 << 32) | 1,
                "sender": "客户",
                "time": "2026-12-10 10:00:10",
                "content": "查收一下",
                "sort_seq": 200,
            },
            {
                "local_id": 3,
                "type": "文本",
                "type_code": (1 << 32) | 1,
                "sender": "客户",
                "time": "2026-12-10 10:00:20",
                "content": "谢谢",
                "sort_seq": 300,
            },
        ]
        compact = llm_formatter.render_llm_compact_text(msgs, False, "客户")
        self.assertIn("10:00:00 | 客户：[转账] 发起转账 ￥500.00｜备注：定金", compact)
        self.assertIn("10:00:10 | 客户：查收一下\n谢谢", compact)

        self.assertFalse(attachment_triage._is_plain_text_message({"type": "转账", "type_code": 49}))
        self.assertFalse(attachment_triage._is_plain_text_message({"type": "合并转发", "type_code": 49}))
        self.assertFalse(attachment_triage._is_plain_text_message({"type": "动画表情", "type_code": (17 << 32) | 11000}))

    def test_incremental_schema_auto_upgrade_preserves_media_and_transcript_without_asr(self) -> None:
        transfer_xml = (
            "<msg><appmsg><title>微信转账</title><des>收到转账300.00元</des><type>2000</type>"
            "<wcpayinfo><paysubtype>3</paysubtype><feedesc>￥300.00</feedesc><pay_memo>补款</pay_memo></wcpayinfo>"
            "</appmsg></msg>"
        )
        rows = [
            {
                "local_id": 1,
                "local_type": 49,
                "server_id": 9001,
                "real_sender_id": 2,
                "create_time": 1796800000,
                "message_content": transfer_xml,
                "source": None,
                "compress_content": None,
                "packed_info_data": None,
                "sort_seq": 100,
                "_db_rel": "message_0.db",
                "_sender_username": "wxid_client",
                "_sender_status": "resolved",
            },
            {
                "local_id": 2,
                "local_type": 34,
                "server_id": 9002,
                "real_sender_id": 2,
                "create_time": 1796800010,
                "message_content": "",
                "source": None,
                "compress_content": None,
                "packed_info_data": None,
                "sort_seq": 200,
                "_db_rel": "message_0.db",
                "_sender_username": "wxid_client",
                "_sender_status": "resolved",
            },
        ]

        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "客户甲"
            chat_dir.mkdir(parents=True)

            # Pre-existing v1 export (no parser_schema_version, old [卡片] transfer, preserved voice transcript)
            old_payload = {
                "exporter_version": "1.8.2",
                "chat_type": "private",
                "chat_name": "客户甲",
                "message_count": 2,
                "messages": [
                    {
                        "local_id": 1,
                        "server_id": "9001",
                        "source_db": "message_0.db",
                        "real_sender_id": "2",
                        "type": "文件/链接/卡片",
                        "type_code": 49,
                        "sender": "客户甲",
                        "sender_username": "wxid_client",
                        "is_self": False,
                        "sender_status": "resolved",
                        "time": exporter_core.fmt_time(1796800000),
                        "content": "[卡片] 微信转账｜收到转账300.00元",
                        "sort_seq": 100,
                        "transcript": None,
                        "transcript_source": None,
                        "media": None,
                        "finder_feed": None,
                    },
                    {
                        "local_id": 2,
                        "server_id": "9002",
                        "source_db": "message_0.db",
                        "real_sender_id": "2",
                        "type": "语音",
                        "type_code": 34,
                        "sender": "客户甲",
                        "sender_username": "wxid_client",
                        "is_self": False,
                        "sender_status": "resolved",
                        "time": exporter_core.fmt_time(1796800010),
                        "content": "[语音]",
                        "sort_seq": 200,
                        "transcript": "保留已有的语音识别结果",
                        "transcript_source": "local_asr",
                        "media": {
                            "kind": "voice",
                            "available": True,
                            "path": "media/voices/200_2.wav",
                            "decoded": True,
                            "transcript": "保留已有的语音识别结果",
                        },
                        "finder_feed": None,
                    },
                ],
            }
            (chat_dir / "chat_full_parsed.json").write_text(
                json.dumps(old_payload, ensure_ascii=False, indent=2),
                encoding="utf-8-sig",
            )
            export_range.save_watermark(
                out_root,
                "wxid_client",
                {
                    "chat_name": "客户甲",
                    "last_sort_seq": 200,
                    "last_local_id": 2,
                    "last_create_time": 1796800010,
                    "output_dir_name": "客户甲",
                },
            )

            db = _FakeDB(rows)
            index_rows = [
                {
                    "local_id": r["local_id"],
                    "local_type": r["local_type"],
                    "server_id": r["server_id"],
                    "create_time": r["create_time"],
                    "sort_seq": r["sort_seq"],
                    "_db_rel": r["_db_rel"],
                }
                for r in rows
            ]

            with (
                mock.patch.object(exporter_core, "load_row_index", return_value=index_rows),
                mock.patch.object(exporter_core, "load_rows_by_targets", return_value=[rows[0]]),
                mock.patch.object(exporter_core, "MediaDownloader", side_effect=AssertionError("Should not touch MediaDownloader for upgrade-only")),
                mock.patch.object(exporter_core, "local_asr_status", side_effect=AssertionError("Should not invoke ASR for upgrade-only")),
            ):
                res = exporter_core._export_chat_impl(
                    out_root=out_root,
                    db=db,
                    contact={"username": "wxid_client", "name": "客户甲", "is_group": False},
                    export_images=True,
                    export_files=True,
                    export_voices=True,
                    export_videos=True,
                    transcribe_voices=True,
                    incremental=True,
                    overwrite_existing=True,
                )

            self.assertFalse(res["no_new_messages"])
            self.assertEqual(res["added_message_count"], 0)
            self.assertEqual(res["upgraded_parse_count"], 1)

            upgraded_data = json.loads((chat_dir / "chat_full_parsed.json").read_text(encoding="utf-8-sig"))
            self.assertEqual(upgraded_data["parser_schema_version"], export_range.PARSER_SCHEMA_VERSION)
            m0 = upgraded_data["messages"][0]
            self.assertEqual(m0["type"], "转账")
            self.assertEqual(m0["content"], "[转账] 已收款 ￥300.00｜备注：补款")
            self.assertEqual(m0["pay_info"]["memo"], "补款")
            m1 = upgraded_data["messages"][1]
            self.assertEqual(m1["transcript"], "保留已有的语音识别结果")
            self.assertEqual(m1["media"]["path"], "media/voices/200_2.wav")

    def test_mcp_sync_chat_bypasses_fp_skip_when_schema_outdated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exports_dir = root / "exports"
            cdir = exports_dir / "客户群"
            cdir.mkdir(parents=True)
            (cdir / "chat_full_parsed.json").write_text(
                json.dumps({
                    "chat_name": "客户群",
                    "username": "111@chatroom",
                    "is_group": True,
                    "message_count": 1,
                    "messages": [],
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            state_path = root / "mcp_sync_state.json"
            state_path.write_text(
                json.dumps({
                    "per_chat": {
                        "111@chatroom": {
                            "last_db_fingerprint": "fp_same",
                            "last_sync_epoch": 9999999999.0,
                        }
                    }
                }),
                encoding="utf-8",
            )

            with (
                mock.patch.object(scheduler, "is_wechat_running", return_value=True),
                mock.patch.object(scheduler, "compute_wechat_message_db_fingerprint", return_value="fp_same"),
                mock.patch.object(
                    exporter_core,
                    "export_selected_chats",
                    return_value={
                        "failed": 0,
                        "exported": 1,
                        "total_added_messages": 0,
                        "chats": [{
                            "status": "exported",
                            "name": "客户群",
                            "username": "111@chatroom",
                            "output_dir": str(cdir),
                            "added_message_count": 0,
                            "upgraded_parse_count": 3,
                            "message_count": 1,
                            "missing_media_count": 0,
                        }],
                    },
                ) as mock_exp,
            ):
                res = chat_bridge.sync_chat(
                    "客户群",
                    out_dir=exports_dir,
                    state_path=state_path,
                )

            self.assertEqual(mock_exp.call_count, 1)
            self.assertEqual(res["sync_status"], "synced")
            self.assertEqual(res["upgraded_messages"], 3)

    def test_system_xml_entities_and_nested_pat_template(self) -> None:
        revoke_entity = (
            '<sysmsg type="revokemsg"><revokemsg>'
            '<replacemsg>"A &amp; B" 撤回了一条消息</replacemsg>'
            '</revokemsg></sysmsg>'
        )
        self.assertEqual(
            exporter_core.parse_content(10002, revoke_entity),
            '[撤回] "A & B" 撤回了一条消息',
        )

        tpl_entity = (
            '<sysmsg type="sysmsgtemplate"><sysmsgtemplate><content_template type="tmpl">'
            '<template>$who$分享了链接</template>'
            '<link_list><link name="who"><plain>研发 &amp; 产品</plain></link></link_list>'
            '</content_template></sysmsgtemplate></sysmsg>'
        )
        self.assertEqual(
            exporter_core.parse_content(10002, tpl_entity),
            "[系统] 研发 & 产品分享了链接",
        )

        nested_pat = (
            '<sysmsg type="pat"><pat><records><record>'
            '<template><![CDATA["${wxid_a}" 拍了拍 "${wxid_b}"]]></template>'
            '</record></records></pat></sysmsg>'
        )
        d = exporter_core._parse_message_details(10002, nested_pat, nicks={"wxid_a": "甲", "wxid_b": "乙"})
        self.assertEqual(d["content"], '[系统] "甲" 拍了拍 "乙"')

    def test_indented_child_recorditem_for_forward_and_note(self) -> None:
        fwd_indented = (
            '<msg><appmsg><title>需求讨论</title><type>19</type>'
            '<recorditem>\n  <recordinfo><datalist count="1">'
            '<dataitem datatype="1"><sourcename>王总</sourcename><datadesc>按新版本来</datadesc></dataitem>'
            '</datalist></recordinfo>\n</recorditem></appmsg></msg>'
        )
        d19 = exporter_core._parse_message_details(49, fwd_indented)
        self.assertEqual(d19["type"], "合并转发")
        self.assertIn("按新版本来", d19["content"])
        self.assertEqual(len(d19["forwarded_messages"]), 1)

        note_indented = (
            '<msg><appmsg><title>项目备忘</title><type>24</type>'
            '<recorditem>\n  <recordinfo><datalist count="1">'
            '<dataitem datatype="1"><datadesc>周一评审</datadesc></dataitem>'
            '</datalist></recordinfo>\n</recorditem></appmsg></msg>'
        )
        d24 = exporter_core._parse_message_details(49, note_indented)
        self.assertEqual(d24["type"], "收藏笔记")
        self.assertIn("周一评审", d24["content"])

    def test_schema_bump_when_upgraded_parse_count_is_zero(self) -> None:
        link_xml = "<msg><appmsg><title>周报文档</title><type>5</type><url>https://example.com/r</url></appmsg></msg>"
        row = {
            "local_id": 1,
            "local_type": 49,
            "server_id": 8801,
            "real_sender_id": 2,
            "create_time": 1796800000,
            "message_content": link_xml,
            "source": None,
            "compress_content": None,
            "packed_info_data": None,
            "sort_seq": 100,
            "_db_rel": "message_0.db",
            "_sender_username": "wxid_client",
            "_sender_status": "resolved",
        }
        with tempfile.TemporaryDirectory() as td:
            out_root = Path(td)
            chat_dir = out_root / "客户乙"
            chat_dir.mkdir(parents=True)
            (chat_dir / "chat_full_parsed.json").write_text(
                json.dumps({
                    "exporter_version": "1.8.2",
                    "chat_type": "private",
                    "chat_name": "客户乙",
                    "message_count": 1,
                    "messages": [{
                        "local_id": 1,
                        "server_id": "8801",
                        "source_db": "message_0.db",
                        "real_sender_id": "2",
                        "type": "文件/链接/卡片",
                        "type_code": 49,
                        "sender": "客户乙",
                        "sender_username": "wxid_client",
                        "is_self": False,
                        "sender_status": "resolved",
                        "time": exporter_core.fmt_time(1796800000),
                        "content": "[链接] 周报文档",
                        "sort_seq": 100,
                        "transcript": None,
                        "transcript_source": None,
                        "media": None,
                        "finder_feed": None,
                    }],
                }, ensure_ascii=False, indent=2),
                encoding="utf-8-sig",
            )
            export_range.save_watermark(
                out_root,
                "wxid_client",
                {
                    "chat_name": "客户乙",
                    "last_sort_seq": 100,
                    "last_local_id": 1,
                    "last_create_time": 1796800000,
                    "output_dir_name": "客户乙",
                },
            )
            db = _FakeDB([row])
            idx_rows = [{
                "local_id": 1, "local_type": 49, "server_id": 8801,
                "create_time": 1796800000, "sort_seq": 100, "_db_rel": "message_0.db",
            }]
            with (
                mock.patch.object(exporter_core, "load_row_index", return_value=idx_rows),
                mock.patch.object(exporter_core, "load_rows_by_targets", return_value=[row]),
            ):
                res1 = exporter_core._export_chat_impl(
                    out_root=out_root,
                    db=db,
                    contact={"username": "wxid_client", "name": "客户乙", "is_group": False},
                    incremental=True,
                    overwrite_existing=True,
                )
            self.assertFalse(res1["no_new_messages"])
            self.assertEqual(res1["upgraded_parse_count"], 0)
            hdr = export_range._peek_parsed_json_header(chat_dir / "chat_full_parsed.json")
            self.assertEqual(hdr["parser_schema_version"], export_range.PARSER_SCHEMA_VERSION)

            with mock.patch.object(exporter_core, "load_row_index", return_value=idx_rows):
                res2 = exporter_core._export_chat_impl(
                    out_root=out_root,
                    db=db,
                    contact={"username": "wxid_client", "name": "客户乙", "is_group": False},
                    incremental=True,
                    overwrite_existing=True,
                )
            self.assertTrue(res2["no_new_messages"])

    def test_mcp_revoke_pay_visibility_search_and_scheduler_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exports_dir = Path(td) / "exports"
            cdir = exports_dir / "对账群"
            cdir.mkdir(parents=True)
            msgs = [
                {
                    "local_id": 1, "server_id": "101", "type": "系统消息",
                    "sender_status": "system", "sender": "系统消息",
                    "time": "2026-12-10 09:00:00", "content": "张三加入了群聊", "sort_seq": 10,
                },
                {
                    "local_id": 2, "server_id": "102", "type": "系统消息",
                    "sender_status": "system", "sender": "系统消息",
                    "time": "2026-12-10 09:05:00", "content": '[撤回] "客户" 撤回了一条消息', "sort_seq": 20,
                },
                {
                    "local_id": 3, "server_id": "103", "type": "系统消息",
                    "sender_status": "system", "sender": "系统消息",
                    "time": "2026-12-10 09:06:00", "content": "[系统] 你领取了客户的红包", "sort_seq": 30,
                },
                {
                    "local_id": 4, "server_id": "104", "type": "转账",
                    "sender_status": "resolved", "sender": "客户", "is_self": False,
                    "time": "2026-12-10 09:10:00", "content": "[转账] 已收款 ￥500.00",
                    "pay_info": {"kind": "transfer", "amount": "￥500.00", "transfer_id": "tf_unique_99"},
                    "sort_seq": 40,
                },
            ]
            (cdir / "chat_full_parsed.json").write_text(
                json.dumps({
                    "chat_name": "对账群",
                    "username": "222@chatroom",
                    "is_group": True,
                    "parser_schema_version": export_range.PARSER_SCHEMA_VERSION,
                    "message_count": len(msgs),
                    "messages": msgs,
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            recent = chat_bridge.get_recent_messages(
                "对账群", auto_sync=False, include_system=False, out_dir=exports_dir
            )
            texts = [m["text"] for m in recent["messages"]]
            self.assertNotIn("张三加入了群聊", texts)
            self.assertIn('[撤回] "客户" 撤回了一条消息', texts)
            self.assertIn("[系统] 你领取了客户的红包", texts)
            self.assertEqual(recent["messages"][-1]["pay_info"]["transfer_id"], "tf_unique_99")

            found = chat_bridge.search_messages(
                "对账群", query="tf_unique_99", auto_sync=False, out_dir=exports_dir
            )
            self.assertEqual(found["total_hits"], 1)

        h1 = scheduler._build_schedule_context_hash([{"username": "u1", "name": "n1"}], {}, "exports")
        with mock.patch.object(export_range, "PARSER_SCHEMA_VERSION", export_range.PARSER_SCHEMA_VERSION + 1):
            h2 = scheduler._build_schedule_context_hash([{"username": "u1", "name": "n1"}], {}, "exports")
        self.assertNotEqual(h1, h2)

    def test_quote_transfer_with_amp_entity_and_nested_indented_recorditem(self) -> None:
        import html
        inner_transfer = (
            "<msg><appmsg><type>2000</type><wcpayinfo><paysubtype>1</paysubtype>"
            "<feedesc>￥500.00</feedesc><pay_memo>A &amp; B 定金</pay_memo></wcpayinfo></appmsg></msg>"
        )
        quote_xml = (
            "<msg><appmsg><title>已付</title><type>57</type>"
            f"<refermsg><type>49</type><displayname>客户</displayname><content>{html.escape(inner_transfer)}</content></refermsg>"
            "</appmsg></msg>"
        )
        out_q = exporter_core.parse_content(49, quote_xml)
        self.assertEqual(out_q, "已付\n    ↳ 引用 客户：[转账] 发起转账 ￥500.00｜备注：A & B 定金")

        fwd_nested_child = (
            '<msg><appmsg><title>外层记录</title><type>19</type><recorditem>'
            '<recordinfo><datalist count="1"><dataitem datatype="17"><sourcename>B</sourcename><datatitle>内层</datatitle>'
            '<recorditem>\n  <recordinfo><datalist count="1"><dataitem datatype="1"><sourcename>C</sourcename><datadesc>内层正文</datadesc></dataitem></datalist></recordinfo>\n</recorditem>'
            '</dataitem></datalist></recordinfo></recorditem></appmsg></msg>'
        )
        out_f = exporter_core.parse_content(49, fwd_nested_child)
        self.assertIn("[合并转发] 内层（共 1 条）", out_f)

    def test_plain_text_recall_normalized_and_mcp_visible(self) -> None:
        self.assertEqual(
            exporter_core.parse_content(10000, "你撤回了一条消息"),
            "[撤回] 你撤回了一条消息",
        )
        self.assertEqual(
            exporter_core.parse_content(10000, '"bruce he 猫三国" recalled a message'),
            '[撤回] "bruce he 猫三国" recalled a message',
        )
        self.assertFalse(
            chat_bridge._is_system_message({
                "type": "系统消息",
                "sender_status": "system",
                "content": '[系统] "bruce he 猫三国" recalled a message',
            })
        )


if __name__ == "__main__":
    unittest.main()
