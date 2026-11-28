# lingshu 升级手册（Hub / Hermes / App）

目标：部署好 v1.1 之后，后续版本能安全升级、能回滚、App 与 Hub 不互相卡死。家庭规模不需要零停机；宁可停 1–2 分钟，也不要边写边迁。

## 0. 版本约定

- **Hub**：git tag `vX.Y.Z`，镜像 tag 同步 `lingshu-hub:X.Y.Z`。compose 固定镜像 tag，不用 `latest`。镜像带 OCI 标签，可用：
  ```bash
  docker inspect -f '{{ index .Config.Labels "org.opencontainers.image.version" }}' lingshu-hub:1.1.0
  docker inspect -f '{{ index .Config.Labels "org.opencontainers.image.revision" }}' lingshu-hub:1.1.0
  ```
  构建时 `--build-arg REVISION=$(git rev-parse HEAD)` 写入 commit；`VERSION` 必须与 pyproject/`__version__` 一致，否则 Dockerfile 直接构建失败。
- **App**：同一个 `applicationId`（`com.lingshu.app`）内递增 `versionCode`，`versionName` 跟 `X.Y.Z`；用同一把 release keystore 签名才能覆盖安装。
- **Hermes**：记录 git commit 或 tag；镜像不要只留一个浮动 `hermes-agent`，建议 `docker compose build` 后 `docker tag hermes-agent hermes-agent:<日期或commit>`，回滚时有据可查。
- **API**：Hub `/v1/app/me` 的 `api_version` 当前是 `1`。v1 内只做加法；删字段、改路径、改 token 前缀、改 app ID 都算 breaking，必须升 `api_version` / 大版本，并保留旧接口至少一个版本。
- **迁移**：数据库迁移文件只增不改；已应用的 `001`–`005` 不要编辑，新变更从 `006_...sql` 开始。

## 1. 升级前检查清单

```text
[ ] 读 release notes / CHANGELOG，确认有没有数据库迁移、API breaking、配置项改名
[ ] 备份 Hub 数据库、.env、data/tls、config、compose.override.yaml
[ ] 备份 Hermes ~/.hermes（含 profiles/.env），确认 API_SERVER_KEY 还在
[ ] 保留上一版镜像 tag 和上一版 App APK / keystore
[ ] 在副本/staging 上先跑一遍（尤其有迁移时）
[ ] 选维护窗口；通知家人 App 会短暂不可用
[ ] 确认 LINGSHU_SECRET_KEY 没变（丢了所有 TOTP 失效）
```

备份命令（部署目录按 `/opt/lingshu`、`/opt/hermes`）：

```bash
cd /opt/lingshu
pg_dump -U lingshu_owner -d lingshu -Fc > /backup/lingshu-$(date +%F-%H%M).dump
tar czf /backup/lingshu-files-$(date +%F-%H%M).tgz \
  .env data/tls config compose.override.yaml
tar czf /backup/hermes-$(date +%F-%H%M).tgz ~/.hermes
```

把备份复制到另一块盘/NAS；只留在同一台机器上不算备份。

## 2. Hub 升级（推荐顺序）

```bash
cd /opt/lingshu
git fetch --tags
git checkout v1.2.0            # 换成目标 tag；不要直接跟 main 漂
# 先看差异，尤其 compose/、config/、migrations/
git diff --stat v1.1.0..v1.2.0
docker compose build           # 生成 lingshu-hub:1.2.0（compose 里的 image tag 应已随 tag 更新）
docker compose stop hub portal # 停应用写入；Postgres 继续跑
docker compose run --rm hub-migrate
docker compose up -d
docker compose ps
curl -sk https://127.0.0.1:8443/healthz | jq
```

说明：

- `hub-migrate` 用属主账号按文件名顺序执行未应用的迁移，并在 `schema_migrations` 记名；每个文件一个事务。迁移失败就**不要**启动新 hub。
- `hub` 服务启动时也会 `depends_on: hub-migrate`，所以 `up -d` 会再检查一次；显式先跑是为了在 `up` 前看到迁移结果。
- 迁移前停 `hub/portal`，避免旧代码在新表结构上继续写；家庭规模不需要在线迁移。
- 升级后验证：门户登录、`/v1/app/me`、简报、真实 Hermes 对话、通知长轮询、R3 一条测试操作。
- 上一版镜像不要删：`docker image ls | grep lingshu-hub`，至少留到下个版本稳定。

## 3. 数据库迁移规则

- 新迁移从下一个编号开始，例如 `006_add_xxx.sql`；只做加法优先：加表/加可空列/加索引。
- 需要删列、改类型、改角色名这类破坏性变更：必须写升级说明 + 先在副本演练；回滚靠快照，不靠反向 SQL。
- 迁移文件内不要放需要人工输入的步骤；不要引用旧代码才有的表结构。
- 大数据表加索引用 `CREATE INDEX CONCURRENTLY` 时不能放在事务里，需要单独处理；当前家庭规模可以直接建，但要在维护窗口。
- 迁移执行账号是属主；应用账号只拿最小权限。新表要显式 `GRANT` 给 `lingshu_app` / 只读门户角色。

## 4. App 升级

- 改 `app/build.gradle.kts` 的 `versionCode`（必须递增）和 `versionName`。
- 用同一把 release keystore 签名；换签名会导致无法覆盖安装。
- `assembleRelease` → 分发 APK；CI 目前只构建 debug，release 要手动跑并真机验收。
- App 升级是覆盖安装：配对信息/会话保留（同一 `applicationId`）。如果再次改 applicationId，等于新应用，必须卸载重装并重新配对。
- Android 不允许低 `versionCode` 覆盖安装；回滚旧版要卸载重装（本地配对/会话丢失）或走应用商店的分阶段回滚。

## 5. Hermes 升级

Hermes 和 Hub 独立升级，但 API 约定要对齐：

```bash
cd /opt/hermes/hermes-agent
git fetch --tags
git checkout <目标 commit/tag>
docker tag hermes-agent hermes-agent:before-$(date +%F) 2>/dev/null || true
HERMES_UID=$(id -u) HERMES_GID=$(id -g) docker compose build
# 备份 ~/.hermes 后
HERMES_UID=$(id -u) HERMES_GID=$(id -g) docker compose up -d
curl -s http://127.0.0.1:8642/v1/models -H "Authorization: Bearer $API_SERVER_KEY"
```

- 升级前备份 `~/.hermes`；Hermes 自己的数据结构变化由它自己的迁移处理。
- 确认 `API_SERVER_KEY`、`/p/<profile>/v1/chat/completions`、`mcp_servers.lingshu` 仍有效；Hub 的 `LINGSHU_HERMES_API_KEY` 不变。
- Hermes 先升还是 Hub 先升：Hub 的 OpenAI 兼容调用是稳定接口，一般先升 Hub；如果 Hermes 改了 profile/MCP 约定，先升 Hermes 并在维护窗口内一起验证。

## 6. 兼容矩阵（当前约定）

| Hub | App | 结果 |
|---|---|---|
| 1.1 | 1.1 | 完整功能（含 R3 待确认） |
| 1.x（只加字段/feature） | 1.1 | 兼容；新功能通过 `features` 隐藏，App 忽略未知字段 |
| 1.x（删/改 v1 字段或 token 前缀） | 1.1 | **不允许**；应升 `api_version`/大版本，并保留 v1 |
| 1.1 | 1.0（旧 xiaojia 包） | 不建议：包名/应用 ID 已变，R3 确认页也没有；重装 v1.1 |
| 1.x | App 尚未发布的旧版 | 服务端保持 v1 兼容；需要新确认页的功能先不要开 |

- 新增功能用 `/v1/app/me` 的 `features` 列表控制显示；App 不认识的值直接忽略。
- 新 App 连旧 Hub：`features` 里没有 `approvals`，就不显示待确认页；不要假设接口存在。
- 旧 App 连新 Hub：能用的接口继续用；需要新页面的操作（R3 确认）会 pending 到过期，**先升 App 再开真实门锁**。
- 未来如果要加 `min_app_version` 或 capability 字段，按加法做；不要在 v1 里悄悄改语义。

## 7. 回滚

**Hub 回滚（有迁移时最稳）：**

```bash
cd /opt/lingshu
docker compose stop hub portal
# 恢复升级前的数据库快照（示例；按你的备份方式调整）
pg_restore -U lingshu_owner -d lingshu --clean --if-exists /backup/lingshu-YYYY-MM-DD.dump
git checkout v1.1.0
docker compose build
docker compose up -d
curl -sk https://127.0.0.1:8443/healthz | jq
```

- 只回代码不回数据库：仅当新迁移是纯加法、旧代码能兼容新结构时才可行；005 改角色名这类迁移必须恢复快照。
- 回滚后 token/会话以快照为准；如果快照早于某些 token 的签发，那些 token 不存在，需要重新发。
- `LINGSHU_SECRET_KEY`、`data/tls` 用升级前的备份；换证书会导致所有手机重新配对。

**Hermes 回滚：** 恢复 `~/.hermes` 备份 + 切回上一个 commit/镜像 tag，重启；确认 API 8642 和 MCP 配置。

**App 回滚：** 卸载新版本，安装旧 APK，重新配对/登录；同一 applicationId 不能直接降级安装。保留旧 APK 和 keystore。

## 8. 发布检查单（每个版本）

```text
Hub
[ ] pyproject / __init__ / compose image / README 版本号一致
[ ] 新迁移有编号、只在维护窗口跑、在副本演练过
[ ] CI 绿（ruff + PostgreSQL pytest）
[ ] 打 tag vX.Y.Z，镜像 tag 一致，保留上一版镜像
[ ] 升级后 healthz / 门户 / App / Hermes / R3 冒烟

App
[ ] versionCode 递增、versionName 同步、同一 keystore 签名
[ ] assembleRelease + 真机安装 + 配对/登录/R3 确认
[ ] 保留旧 APK；确认服务端 v1 兼容

Hermes
[ ] 记录 commit/tag，镜像打标签
[ ] 备份 ~/.hermes；API key、profile、MCP 配置不变
[ ] 用 /p/<profile>/v1/chat/completions 验证真实回复
```

## 9. 原则

- **先备份，再迁移；迁移失败不启动新代码。**
- **版本可回退**：镜像、APK、Hermes commit、数据库快照四样都留。
- **接口只加不改**：v1 内保持兼容；必须破坏时升 `api_version`/大版本，并给 App 过渡期。
- **R3 最后开**：新 App、新 Hub、Hermes 都验证过，再接触真实门锁。
