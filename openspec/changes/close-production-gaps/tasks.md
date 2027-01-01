# Tasks: close-production-gaps

- [x] C1 OpenSpec 规格：proposal/design/tasks/specs + ADR-003 + GLOSSARY 增补；openspec validate 通过
- [x] C2 U1 RedisSessionStore + SessionStoreProtocol（fakeredis 单测 + 真实 Redis 跨进程重启验证）
- [x] C3 U2 auth.py：ApiKey 哈希/多用户/角色/配额/会话归属 + /v1/me + health.auth_mode（双用户隔离与 403/429 单测）
- [x] C4 U3 Metrics 直方图桶 + Prometheus histogram 输出（单测）
- [x] C5 U4 NoteStore 抽象 + FileNoteStore 持久化（重启恢复单测）
- [x] C6 E1 OpenTelemetry：setup_tracing + Turn span（InMemorySpanExporter 单测，缺依赖降级）
- [x] C7 E2 retrieval 向量索引 + RAG 插件（检索命中单测）+ server 可选注册
- [x] C8 E4 TLS：Settings + uvicorn ssl + deploy/nginx 配置 + verify_tls 原生 HTTPS 冒烟
- [x] C9 E5 审批 Webhook（HMAC 签名 stub 服务器单测）
- [x] C10 E3 load_test 阶梯压测产出 docs/evidence/load-test.json
- [x] C11 分层验证：单测全绿 + e2e_http 后端链路 + 前后端脚本 + verify_real_llm 真实 LLM + verify_redis_llm 真实场景（证据落盘）
- [x] C12 Docker 构建冒烟 verify_docker（镜像 ID + /health + 根路径）
- [x] C13 文档同步：README/PRODUCTION_STATUS/EVALUATION/DEPLOYMENT/INTEGRATION 更新缺口状态；双线自检；提交推送 GitHub 并核验远端一致
