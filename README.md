# lingshu v1.1（家庭工具网关）

[![CI](https://github.com/huangsanwa49-bot/lingshu/actions/workflows/ci.yml/badge.svg)](https://github.com/huangsanwa49-bot/lingshu/actions/workflows/ci.yml)

“lingshu”是整个项目的正式名称（v1.1 起替换原来的 xiaojia 命名），系统版本 v1.1。代码与包名是 `lingshu_hub`（Hub）、`lingshu_portal`（门户）、`lingshu_common`（共用层）；容器、网络与 compose 项目是 `lingshu-hub`；环境变量前缀 `LINGSHU_`（门户为 `LINGSHU_PORTAL_`）。

助手（Hermes 家人实例）统一名称为 `benbentongxue`，Hermes 配置里的 MCP 服务键是 `mcp_servers.lingshu`；从 v0 升级时 Hermes 侧要同步改名，见下面「从 v0 升级」。

实现阶段 2 的第 1～5 步：

| 步骤 | 内容 | 代码 |
|---|---|---|
| 1 骨架 | FastAPI + PostgreSQL；加载并校验附录 B（`config/policy.yaml`）、附录 C（`config/bodies.yaml`） | `app.py`、`config.py` |
| 2 审计 | 只追加审计表；应用账号只有 INSERT/SELECT，触发器禁止 UPDATE/DELETE/TRUNCATE；R2 参数只记哈希 | `audit.py`、`migrations/001_init.sql` |
| 3 身份 | 每个 profile 一个 token，库里只存 SHA-256；token → profile → （成员，可信度） | `tokens.py`、`policy.resolve_identity` |
| 4 权限 | 纯函数判定 人 × 身体 × 工具 × 风险等级，结果为允许 / 拒绝 / 需确认 | `policy.py` |
| 5 MCP | Streamable HTTP，`/mcp`，`Authorization: Bearer <token>`；假工具 `demo.echo` 与 HA 的灯、传感器、门锁 | `app.py`、`tools.py`、`ha.py` |

代码已超出第 5 步：成员账号与登录、家庭 App 接口（`/v1/app`）、运维门户（`lingshu_portal`）也在同一仓库实现；阶段评审与遗留风险见 `HUB_REVIEW.md`，入口见下一节。

另外实现了 R3 的待确认流程（方案 3.2）：L2 本人调 R3 工具时 Hub 不执行，生成 2 分钟有效的待确认项并通知本人；L3 本人直接调带 `confirm: true` 的 R3 工具（开锁、系统配置）也走同一流程，不再依赖对话层做二次确认。本人在家庭 App 的「待确认」列表里确认，Hub 以 L3 身份重新判定后执行；确认入口只在 App 登录会话里，profile token（含 Hermes）不能代确认。通知写进成员收件箱，由 App 取走播报。

## 调用流程

```
请求 → 验 token（无效：401 + 审计 auth_failed）
     → 工具参数校验（extra=forbid，参数里自报的 member/trust 直接判为无效）
     → 权限判定（每次调用都判）
        拒绝   → 审计 denied
        需确认 → 生成待确认项、通知本人、审计 pending
        允许   → 审计 started（写不进去就不执行）→ 执行 → 审计 tool_result
```

审计同时写成 JSON 日志行（logger `lingshu.audit`），由容器日志进 Loki。

## 入口与命名

所有功能只有下面这些入口；新增功能时先想清楚它属于哪一个，不要另开一套。

| 入口 | 地址 / 命令 | 给谁用 | 鉴权 |
|---|---|---|---|
| MCP | `http://hub:8080/mcp`（仅 Docker 内部网络） | Hermes 等模型客户端 | profile token（`lsh_`） |
| 管理 API | `/v1/admin/*` | 运维门户，或脚本 | 管理员的门户登录会话（`lss_`） |
| 家庭 App API | `/v1/app/*` | Android App，经 8443 HTTPS | App 登录会话（`lss_`） |
| 运维门户 | `http://127.0.0.1:8090`（经 Tailscale serve） | 管理员浏览器 | 账号密码 + 动态口令 |
| 命令行 | `lingshu-hub …`、`lingshu-portal …` | 部署与应急 | 数据库账号 |
| 数据库迁移 | `docker compose run hub-migrate` | 部署 | 属主账号（只在迁移时） |

命名对照：产品名「lingshu」；代码 `lingshu_hub`（Hub）与 `lingshu_portal`（门户）；容器、网络、compose 项目 `lingshu-hub`；profile token 前缀 `lsh_`，登录会话前缀 `lss_`；App 入口证书 CN 为 `lingshu-hub`。工具名在权限配置里是点分（`ha.light.turn_on`），MCP 上是下划线（`ha_light_turn_on`），Hermes 里还会再加 MCP 服务前缀。

## 代码结构

```text
src/lingshu_common/   Hub 与门户共用：YAML 读取、事件循环、设置基类
src/lingshu_hub/      Hub（家庭工具网关）
  core.py             组合根：装配依赖，身份识别
  execution.py        工具执行流程（权限判定 → 审计 → 执行）
  approvals.py        高风险操作的待确认项
  policy.py           纯函数权限引擎
  accounts.py         登录、TOTP、会话
  toolspec.py         工具原语：ToolContext / ToolSpec / _Args
  tools.py            核心工具（demo / HA / 门锁 / notify）
  body.py             身体工具（body.*）+ MQTT 桥
  child.py            育儿记录工具（child.record / child.read）
  content.py          启蒙内容目录（catalog.yaml）
  web.py              HTTP 辅助（Bearer、客户端地址、请求体基类）
  admin_api.py        /v1/admin 接口
  app_api.py          /v1/app 接口
  app.py              FastAPI 应用与 MCP 入口
src/lingshu_portal/   运维门户（独立容器）：页面、审计查询、服务探测
src/lingshu_prefilter/ 事件预筛服务：订阅身体事件 → 规则引擎 → 调 Hub 工具
```

门户不导入 Hub 包；两边只通过 `lingshu_common` 和 HTTP 接口往来。新增业务逻辑放进对应模块，不要把 `Hub` 再堆大。

## 文档

- 家庭 App 接入（登录、会话、播报、对话、通知、R3 待确认）：[`docs/app-api.md`](docs/app-api.md)
- Ubuntu 24.04 + Hermes 部署：[`docs/deploy-ubuntu.md`](docs/deploy-ubuntu.md)
- 升级、迁移与回滚：[`docs/upgrade.md`](docs/upgrade.md)
- 本机 laoban/ss 生产配置：[`deploy/laoban-ss/`](deploy/laoban-ss/)
- 阶段评审与遗留风险：[`HUB_REVIEW.md`](HUB_REVIEW.md)

## 工具名

权限配置用点分名（`ha.light.turn_on`），MCP 上暴露为下划线名（`ha_light_turn_on`），因为部分模型接口的函数名不允许点号。Hermes 里看到的名字还会再带 MCP 服务前缀，写 lingshu-guard 时要做这层映射。`tools/list` 只返回该 token 可能用得上的工具。

## 开发

需要 Python 3.12（uv 管理）与 Docker（测试用 testcontainers 起 PostgreSQL）。

```bash
uv sync
uv run ruff check src tests
uv run pytest          # 没有 Docker 时数据库相关测试会跳过
uv run lingshu-hub check-config
```

CI（`.github/workflows/ci.yml`）跑 ruff 与完整 pytest；数据库用例通过 `LINGSHU_REQUIRE_DB=1` 强制真跑，Docker 起不来就直接失败，不再静默跳过。

## 部署（迷你主机）

完整步骤（Hermes、端口、防火墙、回滚）见 [`docs/deploy-ubuntu.md`](docs/deploy-ubuntu.md)。最短路径：

```bash
cp .env.example .env && chmod 600 .env   # 填三个数据库口令
docker compose build
docker compose run --rm hub lingshu-hub gen-secret-key   # 输出写进 LINGSHU_SECRET_KEY
# data/tls 在运行时是只读挂载；证书用可写的一次性容器生成
mkdir -p data/tls && sudo chown -R 10001:10001 data/tls
docker run --rm -v "$PWD/data/tls:/app/data/tls" -w /app lingshu-hub:1.1.0   lingshu-hub gen-app-cert --host <迷你主机局域网IP>
docker compose up -d                     # 先跑 hub-migrate，成功后启动 hub
docker compose run --rm -it hub lingshu-hub account create admin <用户名>
docker compose run --rm hub lingshu-hub token create admin --note "Hermes admin profile"
```

镜像带 OCI 标签（`org.opencontainers.image.version/revision/created`），`docker inspect` 可看到版本。没有 TLS 证书 Hub 不会启动；没有管理员账号门户无法登录。明文 token 只显示一次，写进对应 Hermes profile 的 `.env`（`LINGSHU_HUB_TOKEN`）。`token list` / `token revoke <id>` 管理已发的 token。

网络：PostgreSQL 只在内部网络 `hub-db`；Hub 在 `lingshu-hub` 网络上，Hermes 容器加入该网络后用 `http://hub:8080/mcp` 访问。compose 不映射 Hub 端口。

## 从 v0（xiaojia 命名）升级到 v1.1

v1.1 是一次不兼容的命名升级，旧配置不能直接复用。顺序建议：先停旧 compose 项目（`docker compose -p xiaojia-hub down`）、备份 `data/postgres`，再改名与更新 `.env`，最后按新项目启动并跑迁移。

1. `.env`：所有 `XIAOJIA_*` → `LINGSHU_*`，门户的 `XIAOJIA_PORTAL_*` → `LINGSHU_PORTAL_*`；Hermes profile 的 `XIAOJIA_HUB_TOKEN` → `LINGSHU_HUB_TOKEN`。
2. 数据库名与属主角色：以超级用户（属主账号或 `postgres`）连到 `postgres` 库执行 `ALTER DATABASE xiaojia RENAME TO lingshu;` 和 `ALTER ROLE xiaojia_owner RENAME TO lingshu_owner;`，再运行 `hub-migrate`；迁移 005 会把 `xiaojia_app` / `xiaojia_portal_ro` 改名为 `lingshu_*`。先在备份上演练。
3. 旧 profile token（`xjh_`）与登录会话（`xjs_`）全部失效：重新 `lingshu-hub token create`，家人重新登录；门户 cookie 名已改为 `lingshu_portal`，浏览器也会要求重新登录。
4. Hermes：`mcp_servers.xiaojia` → `mcp_servers.lingshu`，token 环境变量改为 `LINGSHU_HUB_TOKEN`；工具名前缀会从 `xiaojia_` 变成 `lingshu_`，xiaojia-guard 里的映射要同步。
5. 旧 compose 项目 `xiaojia-hub` 的容器先停掉，再按新项目 `lingshu-hub` 启动；数据库 bind mount 路径仍是 `./data/postgres`。
6. Loki 里的审计 logger 从 `xiaojia.audit` 变为 `lingshu.audit`；旧日志保留在原标签下。

## 与方案的差异

- `policy.yaml` 中管家的 `deny: [R3, memory.personal]` 改写为 `deny: [R3, "memory.*"]`：除风险等级外，其余条目按工具名通配模式执行；`memory.*` 即个人与定向共享记忆工具。
- 新增 `demo.echo`（R0，联调用）与 `ha.sensor.*`（R0，查温度）两条工具规则。
- profile 可选 `body` 字段，固定在某个身体上的 profile 会校验该身体是否服务这位成员。
- 管家可用的工具：R0、`notify`（`can_notify`）、`can_read` 中命名空间的 `read`/`recall` 工具。

## 未做（后续步骤）

- 第 6 步起：飞书通知、lingshu-guard 插件、Hermes 接入。
- `family.*`、`memory.*` 工具（需要 Hindsight）。`child.record`/`child.read`/`notify`/`body.*` 已实现（育儿记录先落 PostgreSQL 的 `child_records` 表，后续可迁 Hindsight）。
- 语音桥、MQTT（Mosquitto + TLS）部署。事件预筛的规则引擎与服务骨架已实现（`lingshu_prefilter`），等 Mosquitto 与身体上线后联调。
- Android App 的「待确认」页面：接口契约见 [`docs/app-api.md`](docs/app-api.md)；App 更新前 R3 操作只能收到通知，无法在手机上放行。
- 审计同步 Loki 依赖容器日志采集，阶段 1 的 Loki 配置里还要加采集端。
