# Tasks: build-agent-harness

- [x] 1. 模型交互层：OpenAI 兼容客户端 + SSE 缓冲 + FakeModel
- [x] 2. 执行控制层：Agent Loop（收敛/并行/分级错误/max_rounds）
- [x] 3. 上下文层：Messages 配对校验 + Compaction 不拆组
- [x] 4. 状态层：JSONL SessionStore + 未完成 Turn 恢复截断
- [x] 5. 工具治理层：Registry/PluginContainer/Pipeline/审批门禁/审计
- [x] 6. 扩展层：JSON-RPC 协议 + MCP 适配 + deepagents 可选适配
- [x] 7. 协作层：SubAgent 隔离委派 + 工具形态暴露
- [x] 8. 服务化：FastAPI `/v1/rpc`、SSE 事件流、`/health`、前端单页
- [x] 9. 图书适配示例 `examples/book_adapter.py`（真实 impl 须注入，禁止伪造数据）
- [x] 10. 测试：23 项单测+TestClient 端到端；uvicorn 真实 HTTP 端到端；deepagents 创建探针
- [x] 11. 部署：Dockerfile / docker-compose / .env.example / README
