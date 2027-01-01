# ADR-003: 补齐 P1–P3 缺口（同接口替换 + 可选开关）

## 决策
1. 存储：新增 `SessionStoreProtocol`，JSONL 与 `RedisSessionStore` 并存，配置切换，接口不变。
2. 鉴权：`AuthProvider` 协议 + API Key 哈希/角色/配额/会话归属；静态 Token 保留为 legacy admin 主体。
3. 可选依赖：redis/otel 以 extra 组引入，核心依赖不变（底座仍可零额外依赖嵌入）。
4. RAG：确定性哈希嵌入（离线、零模型依赖），语义向量库由接入方按 `VectorIndex` 协议替换。
5. TLS：应用原生 HTTPS + Nginx/Ingress 终止双路（K8s 推荐后者，镜像内含前者便于本地验收）。

## 为什么
缺口增强若改默认路径会破坏既有单机部署与 37 项基线测试；「同接口 + 开关」使每项能力可独立验收、独立回滚（取消环境变量即回滚），符合底座可复用定位。

## 放弃的方案
- 默认强制 Redis/Postgres：耦合部署环境，本地与嵌入式场景不可用。
- 自建 OAuth2/OIDC 全栈：超出底座范围，提供协议点由接入方接 IdP。
- 外部 embedding 模型做 RAG：引入网络与密钥耦合；哈希嵌入满足基线检索验收，语义增强留接口。
