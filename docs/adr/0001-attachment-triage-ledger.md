# 采用独立附件审理台账与 JSON 状态投影双层模型

用户在审理 **Pending Attachment（待补附件）** 时会持续积累忽略、复用和手动补齐决定，但导出器同时支持覆盖式全量重导以及面向下游大模型与审计工具的 `chat_full_parsed.json` 输出。因此我们决定采用双层模型：在每个会话目录中以独立的 **Attachment Triage Ledger（附件审理台账）** 作为人工决定的持久真源，并在每次审理保存、增量合并或全量重导时，将其同步投影到 `chat_full_parsed.json` 对应消息的 `media` 状态字段；当微信本地缓存日后重新获取到原文件时，自动转正此前标记为 `ignored` 的条目，但默认保护用户 `manual` 手动补齐的文件不被覆盖（除非用户主动撤销或替换）。

## Considered Options

- **仅修改 `chat_full_parsed.json`**：实现最简单，但覆盖式全量重导会重新从微信数据库生成消息列表并清理孤儿媒体文件，直接冲掉用户长期积累的忽略决定与手动补齐文件。
- **仅存独立台账、不写入 `chat_full_parsed.json`**：能保住人工决定，但下游大模型消费方与外部审计工具（如 `qa-ken-wechat-audit`）只读取 `chat_full_parsed.json`，无法区分“尚未处理的缺失盲区”和“人类明确确认无需补齐的项”。

## Consequences

- 全量导出与增量导出在生成最终消息列表与执行孤儿媒体清理前，必须加载并回放当前会话的 **Attachment Triage Ledger（附件审理台账）**，确保手动补齐引用的媒体文件受保护不被误删。
- 审理弹窗保存操作无需连接微信数据库，可直接基于最新 `chat_full_parsed.json` 与台账就地刷新 JSON、TXT、Markdown、精简版、AI 分片、`待下载附件清单.txt` 与 watermark 缺失计数。
- 本仓库通过 `chat_full_parsed.json` 提供稳定的审理状态契约；仓库外的下游工具按各自节奏消费该契约，不耦合在本仓库代码改动中。
