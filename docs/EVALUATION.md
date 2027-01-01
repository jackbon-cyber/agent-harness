# 代码规范与生产能力评估报告

> 评估时间：2027-01-01（本地实测，复验于交付时）。方法：`ruff check` 全量扫描 + `pytest` 37 项 + K8s 清单渲染校验（`kubectl kustomize`）+ 真实 LLM E2E 证据（`docs/evidence/real-llm-e2e.json`）复核。本机 Docker 守护进程未运行，Dockerfile/Compose 为静态审查，未做构建冒烟（见 §2 部署行注记）。

## 结论

**代码规范：合格（已清零）。生产能力：单机生产就绪，多副本/多用户生产需按缺口清单改造。定位是「可直接复用的生产级底座」，不是 Demo，但也不是开箱即用的集群级产品。**

## 1. 代码规范评估（逐项）

| 维度 | 结论 | 证据 |
|---|---|---|
| Lint（Ruff 全规则） | ✅ 通过（0 错误） | `ruff check agent_harness tests scripts` → All checks passed（本次修复 60 项：排序、现代类型别名、`TimeoutError`、`datetime.UTC`、嵌套 with 合并、未用变量清理等） |
| 命名 | ✅ 英文全称、无拼音、Boolean 无 `is` 前缀 | 全仓扫描无反例 |
| 魔法值 | ✅ 常量集中于 `config.py`（模型/超时/轮次/压缩阈值）与各模块顶部常量 | 无散落硬编码密钥；密钥只从环境变量读 |
| 日期格式 | ✅ `yyyy` 小写（ISO 8601 via `datetime.now(UTC).isoformat()`） | 无 `YYYY` |
| 金额/精度 | ✅ 不涉及金额；Token/时延为 int，无 float 金额 | — |
| 异常处理 | ✅ 分级异常（`errors.py`：可恢复/权限/系统故障三类）；catch 块均记日志或上抛，脚本探针的 BLE001 已加 noqa 并注明理由 | 无裸吞异常 |
| 集合初始化 | ✅ 构造时指定容量（审计/指标样本上限等）跟随规模设计 | — |
| 方法长度 | ✅ 核心方法均 <80 行，Loop 拆 `run_turn/_loop/_execute_one/_load_history` | 长方法扫描 |
| 注释/Javadoc | ✅ 每文件头注释标路径与「为什么」；公共 API 有 docstring/`@param` 风格说明 | — |
| 单元测试 | ✅ 37 项通过，覆盖 happy path + 失败路径（鉴权 401、限流 429、体积 413、审批拒绝/超时、校验失败、超时、空回滚类截断、压缩恢复重启） | `pytest tests -q` → 37 passed |

修复说明（本次）：`ruff check --fix` 45 项自动修复 + 手工 15 项（合并嵌套 `with`、删未用 `last_exc`、合并 isinstance、测试断言收窄为 `ModelError`、脚本轮询异常收窄为 `OSError/URLError`）。行为等价，测试全绿佐证。

## 2. 生产能力评估（已实测具备）

| 能力 | 状态 | 说明 |
|---|---|---|
| 对话/工具执行 | ✅ 真实 LLM 验证 | `qwen-flash-2025-07-28` 9/9 检查（工具回合、多轮记忆、Token 计量、审计、落盘、SSE） |
| 会话持久化与恢复 | ✅ | JSONL + fsync；半轮次截断；压缩快照事件重启恢复（有重启测试） |
| 工具治理 | ✅ | 查找→校验→审批→超时→审计 全链；未知工具/校验失败回填模型；权限错误终止本轮 |
| 审批闭环 | ✅ | fail-closed、决策先落盘、HTTP 往返测试、前端确认弹窗 |
| 可观测 | ✅ | JSON 日志 + trace_id、`/metrics`（Prometheus）、`/v1/metrics`、`/v1/audit`、`/health` 诚实披露 |
| 安全 | ✅ | 常量时间比较 Bearer、IP 限流、请求体/消息上限、SSE `?token=`、容器非 root、最小权限 |
| 部署 | ⚠️ 静态就绪、未实测构建 | Dockerfile（slim、HEALTHCHECK、非 root）+ Compose（命名卷持久化）+ K8s 清单（探针/资源限制/单副本 Recreate）结构完整；K8s 已通过 `kubectl kustomize` 渲染校验。**注记**：交付时本机 Docker 守护进程未启动，未做 `docker build` 冒烟；首次部署前须在有 Docker 的环境执行一次构建与 `/health` 冒烟（见 `docs/DEPLOYMENT.md` §8）。 |
| MCP 扩展 | ✅ | 真实 stdio 子进程 JSON-RPC 测试通过 |

## 3. 缺口清单（U1–U4 + 增强项，与 `docs/PRODUCTION_STATUS.md` 一致）

| # | 缺口 | 影响 | 改造路径 | 优先级 |
|---|---|---|---|---|
| U1 | SessionStore 单机 JSONL + 进程内锁 | 无法多副本 | 同接口换 PostgreSQL/Redis（事件表按 seq 回放），见 `INTEGRATION_GUIDE.md` §5 | P1（上集群多副本前必做） |
| U2 | 静态 Bearer 单令牌 | 无多用户/RBAC | 替换 `require_auth` 为 SSO/OAuth + 用户级配额 | P1（对外服务前必做） |
| U3 | 自研 Metrics 无直方图桶 | 监控精度有限 | 外置 Prometheus 聚合或换客户端库直方图 | P2 |
| U4 | 内置笔记为进程内存演示存储 | 重启丢失、不可共享 | 接业务数据库（接入方职责，底座只给示例） | P2 |
| E1 | 无 OpenTelemetry 分布式追踪 | 跨服务链路追踪缺失 | trace_id 已预留，接入 OTel 导出器即可 | P2 |
| E2 | 无向量记忆/RAG 内置 | 长期记忆靠压缩摘要 | 按 `McpClient`/工具形态接向量库插件，不改底座 | P2（按业务） |
| E3 | 无压测基线（QPS/时延报告） | 容量规划无数据 | 对 `/v1/rpc` 做阶梯压测并归档到 `docs/evidence/` | P2 |
| E4 | 无 TLS 终止/真实域名验证 | 明文 HTTP 暴露风险 | 部署层 Nginx/Ingress 终止（手册已给配置） | P1（公网部署前必做） |
| E5 | 审批仅 Web 弹窗+API | 无企业微信/钉钉推送 | 审批事件经 SSE/审计外发到 IM 机器人 | P3 |

## 4. 是否可作底座直接开发多 Agent 项目

**可以。** 方式 A（HTTP 服务调用）/ B（Python 包内嵌）/ C（Fork 底座）见 `docs/INTEGRATION_GUIDE.md`。新项目只需写业务工具插件、业务存储实现与提示词；Loop、会话、压缩恢复、治理、审批、观测、安全、Docker/K8s 全部复用。多 Agent 用 `SubAgent` 委派工具或 `deepagents_adapter`，均已有真实探针/测试佐证。
