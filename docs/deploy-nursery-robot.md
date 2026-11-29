# 婴儿陪伴机器人（nursery-01）迷你主机部署交接

> 给负责在迷你主机（192.168.33.66）上部署/验收本功能的智能体。
> 对应代码在本仓库 PR #2（合入 main 后直接 `git pull`）。

## 1. 背景（30 秒看懂这是什么）

灵枢（lingshu）= 家庭工具网关：Hermes（AI 大脑）经 MCP 调工具，Hub 做权限判定 + 只追加审计，控制家里的灯/锁/传感器，管理成员身份与通知。

本功能给它加「身体」（智能体分身）：第一台是**婴儿陪伴机器人 nursery-01**（ESP32-S3，硬件暂缺）。已完成两层：

- **P0 契约层**：`body.*` 工具（播放儿歌/诗歌/英语/白噪音等启蒙内容）+ 内容目录 `config/catalog.yaml` + MQTT 消息契约。
- **P2 软件部分**：`child.record`/`child.read`（育儿记录）+ `notify`（家长通知）工具；**事件预筛服务 `lingshu_prefilter`**（订阅身体事件 → 去重/阈值 → 经 MCP 调 Hub 写记录、发通知）。

安全红线（不可违反）：8080 MCP 端口只在 Docker 内网；R3 操作（如开锁）必须本人 App 确认；`child_records` 是只追加表。

## 2. 迷你主机现状（先核实，别假设）

```bash
ssh <迷你主机>          # 192.168.33.66，LAN 192.168.33.0/24，无 Tailscale
cd /opt/lingshu          # 部署目录（README 约定；先确认实际路径）
docker compose ls        # 项目名应为 lingshu-hub
git log --oneline -1     # 确认基线版本
ls config/               # 运行配置在这，是挂载进容器的
```

关键认知：**Hub 实际加载的是 `/opt/lingshu/config/policy.yaml`、`bodies.yaml`（docker volume 挂载的这份），不是仓库里 `deploy/laoban-ss/` 那份**。改仓库文件不等于改运行配置。

## 3. 本次改动清单

| 类别 | 文件 | 说明 |
|---|---|---|
| 新工具 | `src/lingshu_hub/{toolspec,body,child,content}.py` | 工具原语拆分 + `body.*`(6) + `child.record/read` + 内容目录 |
| 改工具 | `tools.py`、`execution.py`、`core.py`、`app.py`、`settings.py` | 注册新工具、装配 MQTT 桥/ChildStore、新设置项 |
| 迁移 | `migrations/006_child_records.sql` | 新增 `child_records` 只追加表 |
| 新服务 | `src/lingshu_prefilter/`（5 文件） | 事件预筛（规则引擎 + MQTT + MCP 客户端 + CLI） |
| 配置 | `config/policy.yaml`、`deploy/laoban-ss/{policy,bodies}.yaml`、`config/catalog.yaml` | `body.*` 权限规则 + `nursery` profile + 内容目录 + 注释模板 |
| 依赖 | `pyproject.toml`、`uv.lock` | 新增 `aiomqtt`；新增 `lingshu-prefilter` 入口 |
| 测试/文档 | `tests/test_{body,child,prefilter}.py`、`test_mcp.py`、`README.md`、`.env.example` | 90 用例非 DB 全过 |

## 4. 代码怎么到迷你主机

合入 main 后：`cd /opt/lingshu && git pull`（若还没合入，用 `git fetch origin pull/2/head:feat-nursery && git checkout feat-nursery` 先验证）。

## 5. 部署步骤

```bash
cd /opt/lingshu

# 1) 取代码后重建镜像（会拉 aiomqtt、打包 lingshu_prefilter）
docker compose build

# 2) 跑迁移（应用 006_child_records.sql）
docker compose run --rm hub-migrate
# 或：docker compose run --rm hub lingshu-hub migrate

# 3) 更新「运行配置」——最容易漏的一步，见下
# 4) 重启
docker compose up -d
```

### 5.1 必须同步更新运行配置（不是改仓库就完事）

`/opt/lingshu/config/policy.yaml` 需要加上这些（仓库里的 `deploy/laoban-ss/policy.yaml` 已带，照抄到 config 那份）：

```yaml
tools:
  # …原有条目不变，新增下面 4 行…
  body.*:            { risk: R1 }
  body.list_tracks:  { risk: R0 }
  body.list_programs: { risk: R0 }
  body.stop:         { risk: R0 }
```

不改的话 Hub 能启动，但 `body.*` 工具会被判「未登记风险等级」而拒绝。

**可选（要启用育儿记录才做）**：在 `config/policy.yaml` 里把 `baby` 成员启用来（填真实名字）：

```yaml
members:
  # …原有 laoban / ss…
  baby:
    name: 宝宝名字
    role: ward
    guardians: [laoban, ss]
```

以及给事件预筛用的低权限 profile（等 Mosquitto 部署后再启也行）：

```yaml
profiles:
  # …原有…
  nursery: { member: ss, trust: L1 }
```

改完 `docker compose restart hub`（config 是只读挂载，重启才生效）。

### 5.2 现在不要配的

- `LINGSHU_MQTT_URL` 先别填（Mosquitto 没部署，body 指令会走 NullBridge 只记录不下发，这是正常降级）。
- `LINGSHU_PREFILTER_*` 先别配（事件预筛等 Mosquitto + 身体上线后再跑）。

## 6. 验证清单

```bash
# 1) 健康检查：tools_registered 应为 16，bodies 仍为 0（身体还没注册）
curl -s http://127.0.0.1:8080/healthz | python3 -m json.tool

# 2) 建一个临时 token 验 MCP（用完 revoke）
docker compose run --rm hub lingshu-hub token create laoban --note "handoff-verify"

# 3) tools/list 应看到 16 个工具（含 body_*、child_*、notify）
curl -s http://127.0.0.1:8080/mcp \
  -H "Authorization: Bearer <token>" \
  -H "Accept: application/json, text/event-stream" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}'

# 4) 若已启用 baby 成员：写一条育儿记录应返回 ok
curl -s http://127.0.0.1:8080/mcp \
  -H "Authorization: Bearer <token>" -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"child_record","arguments":{"child_id":"baby","kind":"note","note":"交接验证"}}}'

# 5) 收尾：撤销临时 token
docker compose run --rm hub lingshu-hub token revoke <token-id>
```

（curl 从迷你主机本机 8080 可直达 Hub；MCP 不在公网映射，别把 8080 暴露出去。）

可选：`docker compose run --rm hub pytest -m "not db"` 跑单测；DB 用例用 `LINGSHU_REQUIRE_DB=1 docker compose run --rm hub pytest`（迷你主机 Docker 正常，应全过）。

## 7. 别做 / 注意

- **别把 8080（MCP/管理）映射到 LAN/公网**，compose 本来就没映射，保持。App 只走 8443。
- **别碰旧 Hermes 的 sudo 终端能力**（原交接文档 §4 的风险，收口前别当安全边界）。
- `child_records` 只追加，应用账号没有 UPDATE/DELETE，别手动改。
- 开发机的 `robot/compose.yaml` 里 Mosquitto 是**明文匿名、仅供演示**，**不要**部署到迷你主机；生产 Mosquitto 必须 TLS + 每身体一个账号（P2 后续做）。
- 育儿记录现在落 PostgreSQL（原方案说等 Hindsight，属有意简化，接口不变，以后可换存储）。

## 8. 环境差异（避免误判）

开发机是 Windows，有两个环境性测试失败（`tmp_path` 权限、testcontainers+psycopg 的 PoolTimeout），**与代码无关**。迷你主机是 Linux，DB 用例应能真跑通。如果迷你主机上 pytest 有失败，那才是真问题。

## 9. 完成标准（做完回来报告这些）

1. `/opt/lingshu/config/policy.yaml` 已加 `body.*` 四条规则（并确认 `docker compose restart hub` 后生效）。
2. `healthz` 的 `tools_registered == 16`。
3. `tools/list`（用临时 token）能看到 `body_list_tracks` / `child_record` / `notify`。
4. 若启用了 baby：`child_record` 写一条记录返回 `ok`。
5. 迁移 006 已应用（`schema_migrations` 表里有 `006_child_records.sql`）。
6. 临时 token 已 revoke。
