# lingshu v1.1 部署手册（Ubuntu 24.04 + Hermes + Hub）

目标主机：一台 Ubuntu 24.04 迷你主机，同时跑 Hermes 和 lingshu Hub。Hub 管账号、权限、审计、通知与 R3 确认；Hermes 是家人对话/工具层。

> 升级流程见 [`upgrade.md`](upgrade.md)。本文是给实际部署用的操作页。
> 本机 `192.168.33.66` 的实际成员是 `laoban`（admin）/ `ss`（spouse），对应配置在 [`deploy/laoban-ss/`](../deploy/laoban-ss/)；部署时用它覆盖 `config/`。所有口令、token、私钥都只写进目标机的 `.env` 或 `~/.hermes`，不要进 Git。每台机器的 IP、用户名、HA 实体 ID 用占位符，部署时替换。

## 0. 架构与端口

```text
手机 App ── HTTPS 8443（证书固定）── Hub
管理员 ── SSH 隧道/Tailscale ── 门户 8090（只绑 127.0.0.1）
Hermes（host 网络）── HTTP 127.0.0.1:8080/mcp ── Hub
Hub（bridge）── HTTP host.docker.internal:8642/p/<profile>/v1/chat/completions ── Hermes
Hermes dashboard 9119（只绑 127.0.0.1）
PostgreSQL 只在 compose 内部网络
```

- Hub MCP/管理端口 8080 **只发布到 127.0.0.1**，给 host 网络的 Hermes 用；不对外。
- Hermes API 8642 只允许 Docker bridge 访问，不暴露 LAN/公网。
- 8443 只允许家庭 LAN/Tailscale；Docker 发布的端口会绕过 UFW，必须用 `ufw-docker` 或 `DOCKER-USER` 规则限制。
- 不要给任何人门户会话、MCP 或管理接口；App 只拿 App 会话。

## 1. 主机准备

```bash
sudo apt update && sudo apt upgrade -y
sudo apt install -y ca-certificates curl git rsync ufw jq
sudo timedatectl set-timezone Asia/Shanghai
```

安装 Docker Engine + Compose 插件（官方源）：

```bash
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | \
  sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] \
https://download.docker.com/linux/ubuntu noble stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"
```

重新登录后确认：

```bash
docker version
docker compose version
df -h /var/lib/docker
free -h
```

## 2. Hermes

Hermes 源码（本机 WSL 里已有同一份）：

```bash
sudo mkdir -p /opt/hermes && sudo chown "$USER:$USER" /opt/hermes
git clone https://cnb.cool/hermesagent-cn/hermes-agent-cn-mirror.git /opt/hermes/hermes-agent
cd /opt/hermes/hermes-agent
HERMES_UID=$(id -u) HERMES_GID=$(id -g) docker compose build
```

数据目录 `~/.hermes` 必须存在且归当前用户：

```bash
mkdir -p ~/.hermes
chmod 700 ~/.hermes
```

### 2.1 迁移现有配置（推荐，保留家人/飞书/模型配置）

在源机（这台 Windows 的 WSL）打包，排除缓存和运行状态：

```bash
# 源机 WSL
cd ~/.hermes
tar czf /tmp/hermes-config.tgz config.yaml .env SOUL.md profiles skills optional-skills \
  --exclude='profiles/*/cache' --exclude='profiles/*/sessions' \
  --exclude='profiles/*/kanban*' --exclude='profiles/*/backups'
# 再从 Windows 用 scp 传到迷你主机
```

目标机解包到 `~/.hermes`，`chmod 600 ~/.hermes/.env`。**不要**把整个 `.hermes` 的缓存、kanban.db、node_modules、日志一起搬。

### 2.2 开启 API server

在 `~/.hermes/.env` 加：

```bash
API_SERVER_ENABLED=true
API_SERVER_HOST=0.0.0.0
API_SERVER_PORT=8642
API_SERVER_KEY=<随机 32 字节以上，和 Hub 的 LINGSHU_HERMES_API_KEY 相同>
```

Hermes 默认只绑 127.0.0.1；这里绑 0.0.0.0 是为了让 Docker 里的 Hub 能访问，防火墙必须只放行 Docker bridge。

### 2.3 Hub 需要的 profile

Hub 的 `chat_profile_for` 会找成员对应的 L3 profile。**本机约定 laoban / ss，和 Hermes profile 同名**（配置见 `deploy/laoban-ss/`）：

```bash
docker compose exec gateway hermes profile create laoban
docker compose exec gateway hermes profile create ss
```

每个 profile 用 `deploy/laoban-ss/hermes/model-10r.yaml` 的 10R 模型配置；API key 从现有 `~/.hermes/.env` 的 `HERMES_CUSTOM_192_168_33_30_20127_API_KEY` 迁。

两个 profile 的 `~/.hermes/profiles/<name>/.env` 都要有：
- `API_SERVER_KEY`：与上面**同一个值**（Hub 只持有一个 key）。
- `LINGSHU_HUB_TOKEN`：Hub 给该 profile 签发的 token（下一步生成）。

### 2.4 Hermes 接 Hub MCP

在要用 Hub 的 profile 的 `config.yaml`（或全局 `~/.hermes/config.yaml`）加：

```yaml
mcp_servers:
  lingshu:
    url: "http://127.0.0.1:8080/mcp"
    headers:
      Authorization: "Bearer ${LINGSHU_HUB_TOKEN}"
    enabled: true
    trust: full
```

`trust: full` 只因为 Hub 是本机、由你自己控制；不要把外部 MCP 设成 full。

启动并验证：

```bash
cd /opt/hermes/hermes-agent
HERMES_UID=$(id -u) HERMES_GID=$(id -g) docker compose up -d
docker compose ps
curl -s http://127.0.0.1:8642/v1/models \
  -H "Authorization: Bearer $API_SERVER_KEY" | head
```

dashboard 只在 `127.0.0.1:9119`；远程看用 SSH 隧道或 Tailscale，不要绑 0.0.0.0。

## 3. Hub

```bash
sudo mkdir -p /opt/lingshu && sudo chown "$USER:$USER" /opt/lingshu
git clone https://github.com/huangsanwa49-bot/lingshu.git /opt/lingshu
cd /opt/lingshu
cp .env.example .env
chmod 600 .env
# 本机生产成员配置（laoban/ss），覆盖演示配置
cp deploy/laoban-ss/policy.yaml config/policy.yaml
cp deploy/laoban-ss/bodies.yaml config/bodies.yaml
```

`.env` 至少填：

```bash
LINGSHU_DB_OWNER_PASSWORD=<随机>
LINGSHU_APP_DB_PASSWORD=<随机>
LINGSHU_PORTAL_DB_PASSWORD=<随机>
LINGSHU_SECRET_KEY=<gen-secret-key 的输出>
LINGSHU_HA_URL=http://<HA局域网IP>:8123
LINGSHU_HA_TOKEN=<HA 长期令牌>
LINGSHU_HERMES_URL=http://host.docker.internal:8642
LINGSHU_HERMES_API_KEY=<与 Hermes API_SERVER_KEY 相同>
```

生成 secret 与证书（先 build，`run` 才能用镜像）：

```bash
LINGSHU_BUILD_REVISION=$(git rev-parse HEAD) LINGSHU_BUILD_CREATED=$(date -u +%Y-%m-%dT%H:%M:%SZ) docker compose build
docker compose run --rm hub lingshu-hub gen-secret-key   # 把输出写进 .env
# hub 运行时 data/tls 是只读挂载；证书要单独用可写容器生成
mkdir -p data/tls
sudo chown -R 10001:10001 data/tls
docker run --rm -v "$PWD/data/tls:/app/data/tls" -w /app lingshu-hub:1.1.0   lingshu-hub gen-app-cert --host <迷你主机局域网IP>
```

`compose.override.yaml`（和 `compose.yaml` 同目录，Compose 会自动加载）：

```yaml
services:
  hub:
    ports:
      - "127.0.0.1:8080:8080"
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

启动：

```bash
docker compose up -d
docker compose ps
docker compose logs --tail=50 hub
curl -sk https://127.0.0.1:8443/healthz | jq
```

首次创建管理员账号（门户登录用）：

```bash
docker compose run --rm -it hub lingshu-hub account create laoban laoban
docker compose run --rm -it hub lingshu-hub account create ss ss
```

再签发 profile token（Hermes 用）：

```bash
docker compose run --rm hub lingshu-hub token create laoban --note "Hermes laoban"
docker compose run --rm hub lingshu-hub token create ss --note "Hermes ss"
```

明文 token 只显示一次；分别写进对应 Hermes profile 的 `.env` 的 `LINGSHU_HUB_TOKEN`。给家人的 App 账号用 `account create <member> <username>` 创建，验证器扫码。

门户：`ssh -L 8090:127.0.0.1:8090 <user>@<host>` 后打开 `http://127.0.0.1:8090`，或 Tailscale serve。

## 4. 防火墙

Docker 发布端口会绕过 UFW；用 `ufw-docker` 或 `DOCKER-USER` 规则，不要只写 `ufw allow 8443` 就以为安全。

```bash
sudo ufw default deny incoming
sudo ufw allow 22/tcp
# 只允许家庭网段访问 8443（用 ufw-docker 时按它的方式加）
sudo ufw allow from <家庭网段，如 192.168.1.0/24> to any port 8443 proto tcp
# Hermes API 只让 Docker bridge 访问
sudo ufw allow from 172.16.0.0/12 to any port 8642 proto tcp
sudo ufw enable
```

验证：从 LAN 外/手机流量访问 8443、8642 应超时；门户 8090 只在本机/Tailscale 可达；8080 只绑 127.0.0.1。

## 5. App

- 构建 debug：`./gradlew :app:assembleDebug`；release 需要 `keystore.properties`。
- 安装后填迷你主机 LAN IP，核对 `lingshu-hub app-pin`/门户显示的指纹，配对、登录。
- 家人账号用 Hub `account create` 创建；App 只拿到 App 会话。
- R3 先用**非关键测试实体**：L3 发起只生成 pending，App「待确认」确认后执行；过期/别人/门户/profile token 都应被拒。

## 6. 备份与回滚

每天至少备份：

```bash
pg_dump -U lingshu_owner -d lingshu -Fc > /backup/lingshu-$(date +%F).dump
tar czf /backup/hermes-$(date +%F).tgz ~/.hermes
tar czf /backup/lingshu-config-$(date +%F).tgz /opt/lingshu/.env /opt/lingshu/data/tls /opt/lingshu/config
```

- 升级/改配置前先做一份快照。
- 回滚 Hub：`docker compose down`，恢复 `data/postgres` 或 `pg_dump`，恢复 `.env`，用旧镜像 tag 启动。
- 迁移 005 会改角色名；回滚到 v0 必须恢复升级前的数据库快照，只回代码不够。
- App 应用 ID 已变 `com.lingshu.app`；回滚旧版要重装旧 APK 并重新配对。
- 证书不变则 App 固定公钥不变；换证书所有手机要重新配对。

## 7. 验收清单

- [ ] `healthz` 的 `db/ha/accounts/chat` 正常；`chat` 为 `hermes` 而非 `mock`。
- [ ] 门户能登录；管理员账号存在；家人账号能登录 App。
- [ ] Hermes `/p/admin/v1/chat/completions` 返回真实回复；Hub 的 `/v1/app/chat` 返回 `backend=hermes`。
- [ ] Hermes `tools/list` 能看到 lingshu 工具；Hub 审计有 `tools_list`。
- [ ] App 简报/通知/悬浮球/证书固定都正常。
- [ ] R3 pending → App 确认 → 执行；过期/别人/门户/profile token 全部拒绝。
- [ ] 8443 只对 LAN/Tailscale；8642 只对 Docker bridge；8090/8080/9119 只在回环。
- [ ] 备份能恢复；重启后服务自动起来。

## 8. 待确认

- 本机已定：全新 Hermes，模型 10R，profile 用 `laoban`/`ss`，两人都装 App；记忆后续再迁。
- 还缺：SSH 用户名（IP 192.168.33.66、端口 22 已通）、部署公钥加入 `authorized_keys`。
- HA 地址/长期令牌、真实门锁测试实体；先用假 HA 或非关键实体。
