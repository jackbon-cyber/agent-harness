# Kubernetes 部署指南

清单目录：`deploy/k8s/`（ConfigMap + Secret 模板 + PVC + Deployment + Service + Ingress + Kustomization）。

## 1. 构建镜像并导入集群

```bash
docker build -t agent-harness:0.1.0 .
# 本地 kind/minikube 直接在节点内可用时无需推送；真实集群请推到你的镜像仓库并修改 kustomization.yaml 的 images.newTag / 镜像名：
# docker tag agent-harness:0.1.0 <registry>/agent-harness:0.1.0 && docker push <registry>/agent-harness:0.1.0
```

## 2. 准备密钥（严禁提交真实 Secret）

```bash
kubectl create namespace agent-harness
kubectl -n agent-harness create secret generic agent-harness-secret \
  --from-literal=LLM_API_KEY=sk-... \
  --from-literal=LLM_BASE_URL=https://llm-xcr64b2x1zj64tsg.cn-beijing.maas.aliyuncs.com/compatible-mode/v1 \
  --from-literal=AGENT_HARNESS_API_TOKEN=<强随机令牌>
# 或：cp deploy/k8s/secret.example.yaml deploy/k8s/secret.yaml 填值后 apply（secret.yaml 已被 .gitignore 排除）
```

## 3. 部署

```bash
kubectl apply -k deploy/k8s/
kubectl -n agent-harness rollout status deploy/agent-harness
kubectl -n agent-harness get pods,svc,pvc
kubectl -n agent-harness logs deploy/agent-harness -f
```

校验（本地无集群时）：`kubectl kustomize deploy/k8s/` 应无错误渲染（交付时已实测 exit=0）。`kubectl apply --dry-run=client -k deploy/k8s/` 需要可达的集群 API Server 才能做 schema 校验，无集群时会连接失败，请在真实集群执行。

## 4. 访问

- 集群内：`http://agent-harness.agent-harness.svc:8090/health`
- 本地调试：`kubectl -n agent-harness port-forward svc/agent-harness 8090:8090`
- 对外：启用 `deploy/k8s/ingress.yaml`（改域名 `harness.example.com` 为真实域名、准备 TLS 证书）。Ingress 已设 SSE 必备参数：关闭 proxy 缓冲、读超时 300s。

## 5. 单副本约束（务必遵守）

当前 `replicas: 1` 且 `strategy: Recreate` 是**未预置 Redis 的保守默认**：默认 JSONL 为单机路径。注入 `AGENT_REDIS_URL`（ConfigMap）后会话/审批/限流/归属/审计/SSE/取消七类状态均跨副本共享（v0.4.0，真实 Redis 双进程验证），可将 replicas>1 且无需粘性路由；指标计数按副本抓取属正常模型。PVC 使用 `ReadWriteOnce`（5Gi），与单机 JSONL 路径匹配（Redis 路径不依赖 PVC）。

## 6. 升级与回滚

```bash
kubectl -n agent-harness set image deploy/agent-harness agent-harness=agent-harness:0.1.1
kubectl -n agent-harness rollout status deploy/agent-harness
# 回滚：
kubectl -n agent-harness rollout undo deploy/agent-harness
```

升级中途探针失败会自动暂停；会话数据在 PVC 中保留，滚动（Recreate）期间短暂不可用属预期。

## 7. 故障排查

| 现象 | 排查 |
|---|---|
| Pod 反复重启 | `kubectl describe pod` 看探针/事件；`logs` 看启动日志（多为密钥缺失或模型端点不通导致健康检查异常时请先以 port-forward 直连验证） |
| `/health` 显示 `llm_enabled=false` | Secret 缺 `LLM_API_KEY` 或拼写错误 |
| 401 | 调用方令牌与 Secret 中 `AGENT_HARNESS_API_TOKEN` 不一致 |
| SSE 无事件/审批不弹 | 检查 Ingress 缓冲设置与客户端 `?token=` 是否带对 |
| PVC Pending | 集群无默认 StorageClass 或容量不足，改 `pvc.yaml` 的 storageClassName |
