# 领域文档（Domain Docs）

工程技能在探索代码库时应如何消费本仓库的领域文档（单上下文布局）。

## 探索之前，先阅读这些文件

- 仓库根目录下的 **`GLOSSARY.md`**
- **`docs/adr/`**：阅读涉及你即将处理的领域的 ADR

如果这些文件中的任何一个不存在，**保持静默并继续执行**。不要标记它们的缺失；也不要建议预先创建它们。`/matt-x-domain` 技能（通过 `/matt-01-grill` 和 `/matt-x-arch` 触发）会在术语或决策实际敲定时按需惰性创建它们。

## 文件结构

本仓库为单上下文结构：

```text
/
├── GLOSSARY.md
├── docs/adr/
│   └── 0001-*.md
├── app.py
├── app_config.py
├── app_range_ui.py
├── asr_engine.py
├── cli.py
├── export_range.py
├── exporter_core.py
├── llm_formatter.py
├── preview.py
├── wechat_data_dirs.py
└── tests/
```

## 使用词汇表中的词汇

当你的输出命名某个领域概念时（在议题标题、重构提案、假设或测试名称中），请使用 `GLOSSARY.md` 中定义的术语。不要偏离去使用词汇表明确避免的同义词。

如果你需要的概念尚未出现在词汇表中，这是一个信号：要么你正在捏造项目并未使用的语言（请重新考虑），要么存在真正的空白（将其记录下来交由 `/matt-x-domain` 处理）。

## 标记 ADR 冲突

如果你的输出与现有的 ADR 相矛盾，请明确将其指出来，而不是悄无声息地覆盖它：

> _与 ADR-0001（决策标题）相矛盾，但值得重新讨论，因为……_
