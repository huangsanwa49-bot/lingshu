# laoban / ss 家庭部署配置

- 主机：`192.168.33.66`，LAN `192.168.33.0/24`，静态 IP；不用 Tailscale。
- 成员：`laoban`（admin，管理员）、`ss`（member，配偶）；两人都用 App。
- Hub 对话 profile：`laoban`、`ss`，与 Hermes profile 同名；Hermes 模型走 10R。
- 现在先装全新 Hermes；个人记忆后续再迁，不把旧 `.hermes` 的缓存/记忆整体搬过去。
- 目前没有固定身体/语音终端，`bodies: {}`；有设备后再加。

部署时：

```bash
# 在 /opt/lingshu/config 放这一份（覆盖仓库里的演示配置）
cp deploy/laoban-ss/policy.yaml config/policy.yaml
cp deploy/laoban-ss/bodies.yaml config/bodies.yaml
```

首批账号/ token：

```bash
docker compose run --rm -it hub lingshu-hub account create laoban laoban
docker compose run --rm -it hub lingshu-hub account create ss ss
docker compose run --rm hub lingshu-hub token create laoban --note "Hermes laoban"
docker compose run --rm hub lingshu-hub token create ss --note "Hermes ss"
```

Hermes：

- 建 `laoban`、`ss` 两个 profile；`model-10r.yaml` 合进配置；10R key 从现有 `.hermes/.env` 迁。
- 两个 profile 的 `API_SERVER_KEY` 用同一个值，并等于 Hub 的 `LINGSHU_HERMES_API_KEY`。
- 每个 profile 加 `mcp-lingshu.yaml`，`LINGSHU_HUB_TOKEN` 用对应 token。
