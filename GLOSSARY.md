# WeChat Chat Export for LLM

将 Windows 微信 4.x 本地聊天记录整理并导出为适合大模型阅读的结构化文本与媒体资产，同时支持用户对未下载成功的媒体消息进行审理与补齐。

## Language

**Pending Attachment（待补附件）**:
尚未获得本地有效媒体文件、未被人工忽略、且未因语音已有可用转写文字而豁免的缺失媒体消息。
_Avoid_: 缺失文件, 坏附件, 待下载清单项

**Attachment Triage（附件审理）**:
用户查看 **Pending Attachment（待补附件）** 所在对话上下文后，对其做出的忽略、复用同会话已导出文件或手动补齐本地文件的决策动作。
_Avoid_: 附件清理, 缺失项编辑

**Triage Record（审理记录）**:
按消息稳定标识持久保存的单条 **Attachment Triage（附件审理）** 人工决定，记录忽略、复用或手动补齐结果并在后续导出中持续生效。
_Avoid_: 忽略列表, 补丁缓存

**Attachment Triage Ledger（附件审理台账）**:
归属于单个导出会话的独立持久化集合，存放该会话全部 **Triage Record（审理记录）**。
_Avoid_: 缺失状态配置, 临时状态文件
