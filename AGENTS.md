# WeChat Chat Export for LLM 仓库指引

本仓库为 **WeChat Chat Export for LLM**（Windows 微信 4.x 本地聊天记录导出给大模型工具）的源码仓库（开发目录 `wechat-chat-export-dev/`，日常绿色运行与发布目录为同级的 `../wechat-chat-export/`）。运行时基于 Python 3.12 + Tkinter + `wechatauto-replica` + `sherpa-onnx`（本地离线语音识别）+ `rust-silk`（SILK→WAV 解码），通过 PyInstaller 打包为单文件 Windows EXE。

## 全局红线

1. **新版本发布必须卸载/清理旧版本（用户第一条规矩）**：
   - 每次构建或发布新的单文件 EXE（`WeChat-Chat-Export-for-LLM.exe`）时，**必须卸载/删除旧版本 EXE 并覆盖为最新单一正式版本**，确保发布目录及常用运行目录中只保留最新一版，不留旧版本副本或 `-新版.exe` 等多版本并存文件。
   - 若覆盖时检测到旧版 EXE 正在运行且被 Windows 锁定，**禁止静默丢弃或长期并存**，应明确提示用户关闭旧窗口后完成覆盖替换与清理。
   - 若切换或淘汰了不再使用的本地语音识别模型，在确认后一并清理对应旧模型目录释放磁盘空间。
2. **敏感缓存与隐私安全边界**：
   - 数据库密钥、图片解密密钥和解密库必须严格隔离在一次性临时沙箱目录（`%TEMP%\wechat-chat-export-sensitive\run-*`）并在导出完成、取消或异常退出时自动清理；禁止破坏 `WECHATAUTO_KEYS_DIR`、`tempfile.tempdir` 与 `ENABLE_FILE_LOGGER` 沙箱逻辑。
   - 严禁将任何真实聊天记录（`exports/`）、微信数据库、密钥文件、语音转写缓存或本地虚拟环境/构建产物（`.venv/`、`tools/`、`dist/`、`build/`）提交到 Git。
3. **依赖锁定与验证门禁**：
   - `requirements.txt` 中的 `wechatauto-replica` 与 `sherpa-onnx` 保持 `==` 精确锁定；改动代码后交付前必须使用 `.venv\Scripts\python.exe` 运行 `py_compile` 与 `python -m unittest discover -s tests -p "test_*.py"` 全部通过。

## Agent skills

### Issue tracker

Local markdown files stored in `.scratch/<feature-slug>/`. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role triage label vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context layout (`GLOSSARY.md` + `docs/adr/`). See `docs/agents/domain.md`.
