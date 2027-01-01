# Agent Harness 部署手册

## 1. 前置要求与环境变量

- Python ≥ 3.11（本地直跑）或 Docker。
- 必填（生产）：`LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL`、`AGENT_HARNESS_API_TOKEN`。完整变量表见 `docs/INTEGRATION_GUIDE.md` §6；模板见 `.env.example`。
- 健康自检：`GET /health` 返回 `status=ok`，且 `llm_enabled=true` 才算真实模型就绪。

## 2. 方式一：本地直跑（开发/联调）

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"          # 可选增强：".[deepagents]"
$env:LLM_API_KEY="sk-..."; $env:AGENT_HARNESS_API_TOKEN="..."
python -m agent_harness.server   # 默认 http://0.0.0.0:8090
```

## 3. 方式二：Docker Compose（单机生产）

```bash
cp .env.example .env   # 填 LLM_API_KEY / AGENT_HARNESS_API_TOKEN
docker compose up -d --build
curl http://127.0.0.1:8090/health
docker compose logs -f
```

- 镜像基于 `python:3.12-slim`，非 root 用户 `harness` 运行，内置 `HEALTHCHECK` 打 `/health`。
- 会话数据在命名卷 `agent-harness-data`（容器内 `/data/sessions`），**容器重建不丢会话**；备份即备份该卷。
- 停止/升级：`docker compose down`（保留卷）/ `docker compose up -d --build`；`down -v` 会删数据，慎用。

## 4. 方式三：纯 Docker

```bash
docker build -t agent-harness:0.1.0 .
docker volume create agent-harness-data
docker run -d --name agent-harness --restart unless-stopped \
  --env-file .env -e AGENT_HARNESS_DATA_DIR=/data/sessions \
  -v agent-harness-data:/data/sessions -p 8090:8090 agent-harness:0.1.0
```

## 5. 方式四：Kubernetes

见 `docs/K8S_DEPLOYMENT.md` 与 `deploy/k8s/` 清单。**当前清单固定单副本**（会话为本地 JSONL，见架构文档 §6），请勿直接把 replicas 调大。

## 6. 反向代理与 TLS（生产建议）

应用本体为明文 HTTP，请在前面放 Nginx/云 LB 终止 TLS，并限制 `/metrics`、`/v1/audit` 仅内网或强令牌访问：

```nginx
server {
    listen 443 ssl;
    server_name harness.example.com;
    # ssl_certificate ...; ssl_certificate_key ...;
    location / {
        proxy_pass http://127.0.0.1:8090;
        proxy_set_header Host $host;
        proxy_http_version 1.1;
        # SSE 长连接必备
        proxy_buffering off;
        proxy_read_timeout 300s;
    }
}
```

注意：SSE 回调（审批/事件流）依赖长连接，代理层必须关闭缓冲并放大读超时。

## 7. 升级、备份与回滚

| 事项 | 操作 |
|---|---|
| 升级 | 拉新代码 → `docker compose up -d --build`（或 K8s 滚动更新镜像 tag）→ 验证 `/health` 与一次工具回合 |
| 会话数据备份 | 备份卷/ PVC 内的 `*.jsonl` 文件（单机模型） |
| 回滚 | 镜像 tag 回退上一版本并重启；JSONL 为追加式事件日志，新旧版本可共读（未知事件类型会被忽略，请勿降级跨越含 breaking 变更的版本） |
| 密钥轮换 | 更换 `.env` 中 `LLM_API_KEY` / `AGENT_HARNESS_API_TOKEN` 后重启；令牌变更后旧令牌立即失效，前端需同步更新 |

## 8. 生产检查清单

- [ ] `AGENT_HARNESS_API_TOKEN` 非空且为强随机值；`.env` 不进仓库（已由 `.gitignore` 排除）。
- [ ] `/health` 显示 `llm_enabled=true`、`auth_required=true`。
- [ ] 已验证：对话（工具回合）、多轮记忆、审批批准/拒绝、401/429/413 负例。
- [ ] 已配置 HTTPS 终止与 SSE 长连接参数；指标端点已限制来源。
- [ ] 会话数据卷已纳入备份；已确认单副本约束。
- [ ] 日志已接入采集（JSON 结构化日志打 stdout，字段含 `trace_id`）。
