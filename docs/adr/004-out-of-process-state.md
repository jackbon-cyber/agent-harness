# ADR-004: 审计/SSE/取消三项进程内状态外置到 Redis

日期：2027-01-01。状态：已采纳（v0.4.0）。

## 背景
v0.3.0 已将会话/审批/限流/归属跨副本共享，但 `docs/PRODUCTION_STATUS.md` 仍披露三项进程内边界：工具审计缓冲、SSE 订阅表、运行中 Turn 的取消事件。多副本下审计按副本各查其一、SSE 须粘性路由、跨副本 cancel 无效，横向扩容不完整。

## 决策
复用既有 Redis（不引入新中间件），新增 `distributed_state.py` 深模块：
- 审计：List 存储 `RPUSH`+`LTRIM` 封顶，端点 `LRANGE` 读最近 N 条；
- SSE：Pub/Sub 频道 `{prefix}:session-events:{session_id}` 转发事件 JSON；
- 取消：取消键 `{prefix}:cancel:{session_id}`（TTL 回收）+ Pub/Sub 广播，运行副本 watcher 轮询(100ms)+订阅双通道感知；
未配置 Redis 时三项回退进程内实现，默认单机行为零变化。

## 放弃的方案
- Kafka/消息队列：三项均为轻量事件/信号，Redis Pub/Sub+List 足够，引入 MQ 显著增加运维面。
- SSE 走 Redis Streams 做断线重放：会话事件日志已落盘（RedisSessionStore），重连恢复走日志回放即可；Streams 的消费组语义对单播 SSE 过重。
- 取消只靠 Pub/Sub 不落键：订阅未就绪时会丢信号；落键轮询兜底与审批既有机制（决策键+50ms 轮询）同源，已验证可靠。

## 影响
版本 0.3.0→0.4.0；`tools.py`/`runtime.py`/`server.py`/`config.py` 接线；新增单测与真实双进程验证；文档删除进程内残余披露。指标计数仍进程内（Prometheus 按副本模型，不在本次范围）。
