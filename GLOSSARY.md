# 术语表

- **Agent Harness**：围绕 LLM 的受控执行底座（模型/循环/上下文/状态/工具/扩展/协作七层），不是单个 Agent。
- **Turn**：会话 Session 中的一次任务执行；取消 Turn 不销毁 Session。
- **Tool Call / Tool Result**：模型提出的工具请求与 Runtime 执行结果，通过 `tool_call_id` 配对。
- **Pipeline**：工具治理的可组合步骤链（审计→查找→校验→审批→超时执行）。
- **Compaction**：超过 Token 阈值时把旧史摘要为交接文档、保留最近完整配对组。
- **SubAgent**：独立 Session/System/工具集的子执行者，以“特殊工具”形态被主 Agent 委派。
- **MCP**：Model Context Protocol，外部工具发现与调用的标准化协议（在本底座只负责接入适配，治理仍走 Pipeline）。
- **deepagents**：可选增强执行后端（LangGraph 系），通过适配层按需启用，非底座主干依赖。

- **RedisSessionStore**：与 JSONL 同接口的 Redis 会话存储（seq 有序、分布式追加锁），启用多副本会话共享。
- **Principal**：鉴权主体（user_id + roles + quota），由 API Key 哈希认证或 legacy 静态 Token（admin）得到。
- **VectorIndex / RAG**：哈希嵌入向量索引与 index_document/search_documents 工具插件，可选启用。
