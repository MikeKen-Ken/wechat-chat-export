# -*- coding: utf-8 -*-
import argparse
import time

from asr_engine import ASR_MODELS, default_asr_model
from event_log import append_event
from exporter_core import (
    clear_sensitive_cache,
    export_all_chats,
    export_chat,
    install_local_asr_model,
    install_rust_silk,
    list_available_chats,
    merge_chat_exports_dir,
)
from scheduler import run_scheduled_export


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="微信聊天信息导出给大模型")
    p.add_argument("name", nargs="?", help="好友备注/昵称或群名")
    p.add_argument("--out", default="exports")
    p.add_argument(
        "--images",
        action="store_true",
        help="同时导出本机仍有缓存的聊天图片",
    )
    p.add_argument(
        "--files",
        action="store_true",
        help="同时导出本机仍有缓存的聊天文件",
    )
    p.add_argument("--voices", action="store_true", help="同时导出语音；有解码器时生成 WAV")
    p.add_argument("--videos", action="store_true", help="同时导出本机仍有缓存的视频")
    p.add_argument(
        "--transcribe-voices",
        action="store_true",
        help="用本地 ASR 模型将导出的语音转成文字；会自动开启语音导出",
    )
    p.add_argument(
        "--asr-model",
        choices=tuple(ASR_MODELS.keys()),
        default=None,
        help="选择本地语音识别模型（默认在已安装 GPU 引擎时自动选用 qwen3_asr_1_7b_gpu，否则选用 qwen3_asr）",
    )
    p.add_argument(
        "--gpu-dir",
        default=None,
        help="外接 GPU 语音引擎目录（留空则自动读取配置或默认位置）",
    )
    p.add_argument(
        "--asr-hotwords",
        default="",
        help="热词/专有词汇（逗号分隔，仅 Qwen3-ASR 支持，如：公会战,合服,开新服）",
    )
    p.add_argument(
        "--retranscribe",
        action="store_true",
        help="忽略已有本地识别缓存，使用当前模型强制重新转写语音",
    )
    p.add_argument(
        "--llm-compact",
        action="store_true",
        help="额外生成精简版 *_for_llm_compact.txt（语音直接内联文本、合并短间隔连续发言）",
    )
    p.add_argument(
        "--split-chars",
        type=int,
        default=0,
        help="长记录自动分段（>0 按最大字符数沿日期分段，-1 按自然月分段，0 不分段）",
    )
    p.add_argument(
        "--media",
        action="store_true",
        help="同时开启图片、文件、语音和视频导出",
    )
    p.add_argument(
        "--list-chats",
        action="store_true",
        help="列出本机可可靠识别的所有私聊和群聊后退出",
    )
    p.add_argument(
        "--merge-dir",
        default=None,
        help="合并指定聊天导出目录中的 chat_full_parsed.json 与所有 delta_* 增量",
    )
    p.add_argument(
        "--all",
        dest="export_all",
        action="store_true",
        help=(
            "导出本机所有能够从本地消息表可靠识别的私聊和群聊，"
            "并生成 all_chats_index.json / all_chats_index.md 总索引"
        ),
    )
    p.add_argument(
        "--limit",
        type=int,
        default=None,
        help="配合 --all 使用：只导出最近的 N 个会话，便于先小范围试跑",
    )
    p.add_argument(
        "--install-asr",
        action="store_true",
        help="下载安装指定的本地语音识别模型后退出（配合 --asr-model 使用）",
    )
    p.add_argument(
        "--install-rust-silk",
        action="store_true",
        help="下载安装 rust-silk 语音解码器后退出",
    )
    p.add_argument(
        "--clear-sensitive-cache",
        action="store_true",
        help=(
            "清除当前版本临时敏感缓存，以及 v1.3.3 及更早版本 / "
            "wechatauto-replica 默认留下的密钥和解密数据库缓存后退出"
        ),
    )
    p.add_argument(
        "--db-dir",
        default=None,
        help=(
            "微信数据目录（微信「设置 → 文件管理」里显示的那个）。"
            "默认自动探测；数据目录被自行迁移过、或自动探测读到错误副本时指定。"
        ),
    )
    p.add_argument(
        "--start-date",
        default=None,
        help="开始日期（含），格式 YYYY-MM-DD（例如 2026-11-01）",
    )
    p.add_argument(
        "--end-date",
        default=None,
        help="结束日期（含），格式 YYYY-MM-DD（例如 2026-11-29）",
    )
    p.add_argument(
        "--incremental",
        action="store_true",
        help="仅导出上次断点之后的新增消息，直接追加更新到原 chat_full_* 文件",
    )
    p.add_argument(
        "--no-overwrite",
        dest="overwrite_existing",
        action="store_false",
        default=True,
        help="保留历史快照：全量导出另建 full_* 目录，增量导出另建 delta_* 目录（默认直接覆盖/更新原导出）",
    )
    p.add_argument(
        "--run-scheduled",
        action="store_true",
        help="按已保存的定时任务配置执行一次每日增量导出后退出",
    )
    a = p.parse_args()

    if a.limit is not None and a.limit <= 0:
        p.error("--limit 必须是正整数。")
    if a.limit is not None and not a.export_all:
        p.error("--limit 只能配合 --all 使用。")
    if a.split_chars < -1:
        p.error("--split-chars 不能小于 -1（-1 表示按月分段，0 表示不分段）。")

    if a.install_asr:
        install_local_asr_model(a.asr_model, progress=print)
        raise SystemExit(0)
    if a.install_rust_silk:
        install_rust_silk(progress=print)
        raise SystemExit(0)
    if a.clear_sensitive_cache:
        report = clear_sensitive_cache()
        for path in report.get("removed") or []:
            print("已清除：" + path)
        if not report.get("removed"):
            print("没有发现需要清理的敏感缓存。")
        failed = report.get("failed") or []
        try:
            append_event(
                category="cache_cleanup",
                action="cli_cleanup",
                source="cli",
                status="warning" if failed else "ok",
                summary=f"CLI 清理敏感缓存：清除 {len(report.get('removed') or [])} 项，失败 {len(failed)} 项",
                metrics={"removed_count": len(report.get("removed") or []), "failed_count": len(failed)},
            )
        except Exception:
            pass
        if failed:
            for item in failed:
                print(
                    "清理失败："
                    + str(item.get("path"))
                    + "："
                    + str(item.get("error"))
                )
            raise SystemExit(1)
        raise SystemExit(0)

    if a.list_chats:
        chats = list_available_chats(db_dir=a.db_dir, progress=print)
        print(f"共发现 {len(chats)} 个可导出会话：")
        for idx, c in enumerate(chats, 1):
            kind = "群聊" if c["is_group"] else "私聊"
            t = c.get("last_time_text") or "—"
            print(f"{idx:3d}. [{kind}] {c['name']} ({c['username']})  最近：{t}")
        raise SystemExit(0)

    if a.merge_dir:
        res = merge_chat_exports_dir(
            a.merge_dir,
            llm_compact=a.llm_compact or True,
            split_chars=a.split_chars,
        )
        try:
            append_event(
                category="merge_export",
                action="cli_merge_dir",
                source="cli",
                status="ok",
                summary=f"CLI 合并完成：{res['chat_name']}（{res['source_count']} 批次 -> {res['message_count']} 条消息）",
                metrics={"source_batches": int(res.get("source_count") or 0), "total_messages": int(res.get("message_count") or 0)},
                output_dir=str(res.get("output_dir") or a.merge_dir),
            )
        except Exception:
            pass
        print(f"合并完成：{res['source_count']} 个批次 -> {res['message_count']} 条消息")
        print("TXT:", res["txt"])
        if res.get("compact_txt"):
            print("精简版:", res["compact_txt"])
        if res.get("chunk_files"):
            print("切片:", len(res["chunk_files"]), "个文件")
        raise SystemExit(0)

    if a.export_all:
        if a.name:
            print(f"注意：已指定 --all，忽略会话关键词“{a.name}”。")
        t0 = time.monotonic()
        result = export_all_chats(
            a.out,
            progress=print,
            export_images=(a.images or a.media),
            export_files=(a.files or a.media),
            export_voices=(a.voices or a.media or a.transcribe_voices),
            export_videos=(a.videos or a.media),
            transcribe_voices=a.transcribe_voices,
            db_dir=a.db_dir,
            limit=a.limit,
            start_date=a.start_date,
            end_date=a.end_date,
            incremental=a.incremental,
            asr_model=a.asr_model,
            asr_hotwords=a.asr_hotwords,
            retranscribe=a.retranscribe,
            llm_compact=a.llm_compact,
            split_chars=a.split_chars,
            overwrite_existing=a.overwrite_existing,
            gpu_engine_dir=a.gpu_dir,
        )
        dur = time.monotonic() - t0
        try:
            failed_n = int(result.get("failed") or 0)
            exported_n = int(result.get("exported") or 0)
            append_event(
                category="manual_export",
                action="cli_export_all",
                source="cli",
                status="partial" if failed_n > 0 and exported_n > 0 else ("error" if failed_n > 0 else "ok"),
                summary=f"CLI 批量导出全部：处理 {result['selected_total']} 个，成功 {exported_n} 个，失败 {failed_n} 个，共 {result['total_messages']} 条消息",
                metrics={
                    "target_chats": int(result.get("selected_total") or 0),
                    "exported_chats": exported_n,
                    "skipped_empty_chats": int(result.get("skipped_empty") or 0),
                    "failed_chats": failed_n,
                    "total_messages": int(result.get("total_messages") or 0),
                    "duration_sec": dur,
                },
                output_dir=str(result.get("output_dir") or a.out),
            )
        except Exception:
            pass
        print(
            f"可可靠识别会话 {result['discovered_total']}，"
            f"本次处理 {result['selected_total']}；"
            f"成功 {result['exported']}，无消息 {result['skipped_empty']}，"
            f"失败 {result['failed']}，消息总数 {result['total_messages']}。"
        )
        if result.get("unresolved_message_tables"):
            print(
                f"另有 {result['unresolved_message_tables']} 个消息表无法可靠反查身份，"
                "已跳过而不是猜测。"
            )
        print("输出目录：" + result["output_dir"])
        print("总索引：" + result["index_md"])
        if not result["sensitive_cache_cleanup"]:
            print(
                "敏感临时缓存自动清理失败："
                + str(result.get("sensitive_cache_cleanup_error"))
            )
            raise SystemExit(1)
        raise SystemExit(1 if result["failed"] else 0)

    if a.run_scheduled:
        res = run_scheduled_export(progress=print)
        print(res.get("summary") or res.get("status"))
        ok_statuses = {"ok", "skipped_wechat_not_running", "skipped_no_change", "empty", "locked"}
        raise SystemExit(0 if res.get("status") in ok_statuses else 1)

    if not a.name:
        p.error(
            "请提供好友备注/昵称或群名；或用 --all / --list-chats / "
            "--merge-dir / --install-asr / --install-rust-silk / "
            "--clear-sensitive-cache"
        )

    t0 = time.monotonic()
    result = export_chat(
        a.name,
        a.out,
        progress=print,
        export_images=(a.images or a.media),
        export_files=(a.files or a.media),
        export_voices=(a.voices or a.media or a.transcribe_voices),
        export_videos=(a.videos or a.media),
        transcribe_voices=a.transcribe_voices,
        db_dir=a.db_dir,
        start_date=a.start_date,
        end_date=a.end_date,
        incremental=a.incremental,
        asr_model=a.asr_model,
        asr_hotwords=a.asr_hotwords,
        retranscribe=a.retranscribe,
        llm_compact=a.llm_compact,
        split_chars=a.split_chars,
        overwrite_existing=a.overwrite_existing,
        gpu_engine_dir=a.gpu_dir,
    )
    dur = time.monotonic() - t0
    try:
        ms = result.get("media_stats") or {}
        mode_lbl = result.get("export_mode") or ("incremental" if a.incremental else "full")
        msg_cnt = int(result.get("message_count") or 0)
        chat_lbl = result.get("chat_name") or a.name
        summary_msg = f"CLI 导出「{chat_lbl}」：无新增消息" if result.get("no_new_messages") else f"CLI 导出「{chat_lbl}」：共 {msg_cnt} 条消息"
        append_event(
            category="manual_export",
            action="cli_export_chat",
            source="cli",
            status="no_new_messages" if result.get("no_new_messages") else "ok",
            summary=summary_msg,
            metrics={
                "mode": mode_lbl,
                "exported_chats": 0 if result.get("no_new_messages") else 1,
                "added_messages": int(result.get("added_message_count") or 0) if mode_lbl == "incremental" else 0,
                "total_messages": msg_cnt,
                "voice_transcripts": int(ms.get("voice_transcripts") or 0),
                "voice_transcripts_failed": int(ms.get("voice_transcripts_failed") or 0),
                "duration_sec": dur,
            },
            output_dir=str(result.get("output_dir") or a.out),
        )
    except Exception:
        pass
    if result.get("no_new_messages"):
        print("没有新增消息，跳过本次增量导出。")
    elif result.get("no_matching_messages"):
        print("指定日期范围内没有符合条件的消息。")
    print(result)
