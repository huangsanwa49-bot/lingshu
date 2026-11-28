# 灵枢系统 Hub（家庭工具网关）v0

“灵枢系统”是整个项目的正式名称，也是 Hub 组件在界面和文档里的名字。代码、包名、容器名、环境变量和 MCP 服务名仍用 `xiaojia-hub` / `xiaojia_hub`，Hermes 配置里的 `mcp_servers.xiaojia` 不用改。

依据 `../灵枢系统实施方案.md` v1.8 与 `../Hub交接文档.md`，实现阶段 2 的第 1～5 步：

| 步骤 | 内容 | 代码 |
|---|---|---|
| 1 骨架 | FastAPI + PostgreSQL；加载并校验附录 B（`config/policy.yaml`）、附录 C（`config/bodies.yaml`） | `app.py`、`config.py` |
| 2 审计 | 只追加审计表；应用账号只有 INSERT/SELECT，触发器禁止 UPDATE/DELETE/TRUNCATE；R2 参数只记哈希 | `audit.py`、`migrations/001_init.sql` |
| 3 身份 | 每个 profile 一个 token，库里只存 SHA-256；token → profile → （成员，可信度） | `tokens.py`、`policy.resolve_identity` |
| 4 权限 | 纯函数判定 人 × 身体 × 工具 × 风险等级，结果为允许 / 拒绝 / 需确认 | `policy.py` |
| 5 MCP | Streamable HTTP，`/mcp`，`Authorization: Bearer <token>`；假工具 `demo.echo` 与 HA 的灯、传感器、门锁 | `app.py`、`tools.py`、`ha.py` |

L2 语音发起 R3 时，Hub 会生成 2 分钟有效的待确认项并通知本人，但当前不会执行该操作：Hub 尚无可验证的独立 Feishu/Hermes 审批凭据，因此 L3 token 直调与 `approval.confirm` 都 fail closed。接通并验证独立审批通道前，不要把真实门锁接入可执行环境。当前通知在测试中由记录器接收，默认部署 notifier 写日志；这不等于已接入手机审批。

## 调用流程

```
请求 → 验 token（无效：401 + 审计 auth_failed）
     → 工具参数校验（extra=forbid，参数里自报的 member/trust 直接判为无效）
     → 权限判定（每次调用都判）
        拒绝   → 审计 denied
        需确认 → 生成待确认项、通知本人、审计 pending
        允许   → 审计 started（写不进去就不执行）→ 执行 → 审计 tool_result
```

审计同时写成 JSON 日志行（logger `xiaojia.audit`），由容器日志进 Loki。

## 工具名

权限配置用点分名（`ha.light.turn_on`），MCP 上暴露为下划线名（`ha_light_turn_on`），因为部分模型接口的函数名不允许点号。Hermes 里看到的名字还会再带 MCP 服务前缀，写 xiaojia-guard 时要做这层映射。`tools/list` 只返回该 token 可能用得上的工具。

## 开发

需要 Python 3.12（uv 管理）与 Docker（测试用 testcontainers 起 PostgreSQL）。

```bash
uv sync
uv run pytest          # 没有 Docker 时数据库相关测试会跳过
uv run xiaojia-hub check-config
```

## 部署（迷你主机）

```bash
cp .env.example .env && chmod 600 .env   # 填两个数据库口令；HA 地址与长期令牌可后填
docker compose build
docker compose up -d                     # 先跑 hub-migrate，成功后启动 hub
docker compose run --rm hub xiaojia-hub token create admin --note "Hermes admin profile"
```

明文 token 只显示一次，写进对应 Hermes profile 的 `.env`（`XIAOJIA_HUB_TOKEN`）。`token list` / `token revoke <id>` 管理已发的 token。

网络：PostgreSQL 只在内部网络 `hub-db`；Hub 在 `xiaojia-hub` 网络上，Hermes 容器加入该网络后用 `http://hub:8080/mcp` 访问。compose 不映射 Hub 端口。

## 与方案的差异

- `policy.yaml` 中管家的 `deny: [R3, memory.personal]` 改写为 `deny: [R3, "memory.*"]`：除风险等级外，其余条目按工具名通配模式执行；`memory.*` 即个人与定向共享记忆工具。
- 新增 `demo.echo`（R0，联调用）与 `ha.sensor.*`（R0，查温度）两条工具规则。
- profile 可选 `body` 字段，固定在某个身体上的 profile 会校验该身体是否服务这位成员。
- 管家可用的工具：R0、`notify`（`can_notify`）、`can_read` 中命名空间的 `read`/`recall` 工具。

## 未做（后续步骤）

- 第 6 步起：飞书通知、xiaojia-guard 插件、Hermes 接入。
- `child.*`、`family.*`、`memory.*`、`notify` 工具（第 7 步，需要 Hindsight）。权限规则已在配置里，未实现的工具调用会返回“工具不存在”。
- 语音桥、事件预筛、MQTT。
- 审计同步 Loki 依赖容器日志采集，阶段 1 的 Loki 配置里还要加采集端。
