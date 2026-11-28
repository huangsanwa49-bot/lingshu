# lingshu v1.1 家庭 App 接入说明（API v1）

给 Android 端的接口契约。覆盖登录、会话、播报、对话、通知，以及 R3 高风险操作的「待确认」流程。

- 服务端代码：`src/lingshu_hub/app_api.py`、`src/lingshu_hub/admin_api.py`、`src/lingshu_hub/gateway.py`
- 待确认数据：`src/lingshu_hub/approvals.py`
- 助手名称：`benbentongxue`（Hermes 家人实例；MCP 服务键 `mcp_servers.lingshu`）
- 接口版本：`1`，见 `GET /v1/app/me` 的 `api_version`

## 1. 连接与配对

| 项目 | 值 |
|---|---|
| Base URL | `https://<迷你主机地址>:8443`（只在家里的局域网或 Tailscale 内） |
| 证书 | 自签，App 首次配对时核对并锁定公钥（SPKI SHA-256） |
| 请求体上限 | 64 KB（网关层，超过返回 413） |
| 允许的路径 | `/healthz`、`/v1/auth/login`、`/v1/auth/logout`、`/v1/app/*`；其他路径 404 |

配对：

1. 在迷你主机上运行 `lingshu-hub app-pin`，得到「公钥固定值」（`sha256/...`）和给人核对的短指纹。
2. App 首次连接时请求 `GET /healthz`，响应里的 `app_gateway.fingerprint` 应与上面的短指纹一致；不一致不要继续。
3. 把 `sha256/...` 存进 App（Keystore 或等价的加密存储），之后只接受这把公钥。换证书后必须重新配对。

`GET /healthz` 示例（无需登录）：

```json
{
  "status": "ok",
  "version": "1.1.0",
  "db": "ok",
  "ha": "rest",
  "accounts": "enabled",
  "chat": "hermes",
  "app_gateway": {"port": 8443, "fingerprint": "AB12 CD34 EF56 7890 1234 5678"},
  "config": {"members": 3, "profiles": 7, "tools_in_policy": 12, "tools_registered": 7, "bodies": 2}
}
```

## 2. 认证

### 登录

`POST /v1/auth/login`

```json
{
  "username": "dad",
  "password": "至少 10 位",
  "totp": "123456",
  "client": "app"
}
```

响应 `200`：

```json
{
  "token": "lss_...",
  "expires_at": "2026-12-28T13:36:00+08:00",
  "member": "admin",
  "name": "你的名字",
  "role": "admin",
  "client": "app"
}
```

- 之后所有请求带 `Authorization: Bearer lss_...`。
- 会话默认 30 天（服务端 `LINGSHU_APP_SESSION_DAYS` 可调）；App 只存 token，不存密码和 TOTP 密钥。
- 手机入口只签发 `client=app` 的会话；`client=portal` 会被 403 拒绝。
- 登录失败返回 401，提示不区分用户名、密码、动态口令；连续失败会锁定账号 15 分钟。
- token 失效、被吊销或账号停用后，任何接口返回 401 `{"detail": "unauthorized"}`，App 应回登录页。

### 登出

`POST /v1/auth/logout`，带当前会话 token，返回 `{"ok": true}`，服务端立即吊销该会话。

## 3. 通用约定

- 请求与响应都是 `application/json; charset=utf-8`。
- 时间都是 ISO 8601 带时区的字符串，例如 `2026-11-28T13:36:00+08:00`；App 按本地时区显示。
- 业务错误统一为 `{"detail": "中文原因"}`；参数校验失败是 422，结构为 FastAPI 默认的 `{"detail": [{...}]}`。
- 401 表示要重新登录；403 表示登录了但不是家庭 App 会话；400 表示这次操作不能做（看 `detail`）；5xx 可以稍后重试。
- 服务端从不相信客户端自报的成员、角色或可信度；身份只来自会话。

## 4. 接口

### 4.1 我是谁

`GET /v1/app/me`

```json
{
  "member": "admin",
  "name": "你的名字",
  "role": "admin",
  "trust": "L3",
  "session": {"id": 12, "expires_at": "2026-12-28T13:36:00+08:00"},
  "api_version": 1,
  "features": ["chat", "brief", "notifications", "approvals"]
}
```

`features` 决定 App 显示哪些功能模块；新功能上线会先出现在这里。

### 4.2 播报

`GET /v1/app/brief`

```json
{
  "greeting": "你的名字，早上好",
  "care": "记得吃早饭。",
  "weather": {"condition": "晴", "temperature": 18, "unit": "°C", "humidity": 55},
  "unread": 2,
  "speech": "你的名字，早上好。今天晴，18°C，湿度 55%。记得吃早饭。你有 2 条未读通知。",
  "time": "2026-11-28T08:10:00+08:00"
}
```

`weather` 可能为 `null`（HA 里没有 weather 实体）。`speech` 可直接交给 TTS。

### 4.3 对话

`POST /v1/app/chat`

```json
{
  "conversation_id": "0b6f3c1e-6d2a-4c1e-9a55-6f0f0b2c9d11",
  "messages": [
    {"role": "user", "content": "客厅灯开一下"},
    {"role": "assistant", "content": "好的，已经打开。"},
    {"role": "user", "content": "那卧室呢"}
  ]
}
```

响应 `200`：

```json
{"reply": "卧室灯也打开了。", "backend": "hermes"}
```

- 最后一条必须是 `user`，否则 400。
- 服务端不持久化对话，历史由 App 保存并随请求带上；不要依赖服务端恢复会话。
- 整个请求受网关 64 KB 限制。`messages` 最多 40 条、每条最多 4000 字，但 40 条满长会超过 64 KB；建议只带最近 12～20 轮，并控制总字节数。
- `backend` 为 `mock` 时表示 Hermes 还没接上，App 应明确提示「当前是模拟回复」。
- 对话服务不可用返回 502；没有给该成员配置对话 profile 返回 403。

### 4.4 通知

`GET /v1/app/notifications?after=<id>&wait=<0..30>`

```json
{
  "items": [
    {
      "id": 41,
      "kind": "approval",
      "title": "有一项操作等你确认",
      "body": "lingshu 收到一条需要你确认的操作：打开门锁（高风险操作，需本人确认）。（ha.lock.unlock）。2 分钟内确认即可执行。待确认项：0b6f...",
      "created_at": "2026-11-28T13:36:00+08:00",
      "read": false
    }
  ],
  "latest_id": 41
}
```

- `kind`：`info` / `task` / `approval` / `alert`。
- `after` 传上次的 `latest_id`；`wait=30` 为长轮询，最多等 30 秒，超时返回空列表。
- 只返回当前登录成员的通知；别人的通知既看不到也标不了已读。

`POST /v1/app/notifications/{id}/read` → `{"ok": true}`；不是本人的通知返回 `{"ok": false}`。

### 4.5 R3 待确认（本轮新增）

#### 列表

`GET /v1/app/approvals`

```json
{
  "items": [
    {
      "id": "0b6f3c1e-6d2a-4c1e-9a55-6f0f0b2c9d11",
      "tool": "ha.lock.unlock",
      "description": "打开门锁（高风险操作，需本人确认）。",
      "args": {"entity_id": "lock.front_door"},
      "created_at": "2026-11-28T13:36:00+08:00",
      "expires_at": "2026-11-28T13:38:00+08:00"
    }
  ]
}
```

只返回当前成员、状态为 `pending` 且未过期的项，按创建时间倒序。`description` 可能为 `null`（工具已下线），此时直接用 `tool` 展示。

#### 确认

`POST /v1/app/approvals/{id}/confirm`

成功 `200`：

```json
{
  "approval_id": "0b6f3c1e-6d2a-4c1e-9a55-6f0f0b2c9d11",
  "tool": "ha.lock.unlock",
  "result": {"entity_id": "lock.front_door", "name": "大门锁", "state": "unlocked"}
}
```

`result` 是工具自己的返回值，不同工具结构不同；App 不要假设字段固定，确认后重新拉一次设备状态更稳。

失败 `400`，`detail` 可能是：

| detail | 含义 | App 处理 |
|---|---|---|
| `待确认项不存在` | id 不对或已被清理 | 刷新列表 |
| `只能由发起人本人确认` | 不是发起这条操作的成员 | 不应出现（列表已按成员过滤）；刷新列表 |
| `该待确认项已处理` | 已经确认过 | 视为已完成，刷新列表与设备状态 |
| `待确认项已过期，请重新发起` | 超过有效期（默认 2 分钟） | 刷新列表，提示重新发起 |
| `待确认的工具已下线` | 工具被移除 | 刷新列表 |
| `拒绝：...` | 权限复核没通过（例如账号角色变了） | 展示原因，刷新列表 |
| `执行失败` / 工具错误 | 已确认但执行失败 | 展示原因；不要自动重试 |

其他：id 不是 UUID 返回 422；未登录 401；不是 App 会话 403。

## 5. R3 的完整流程

```text
用户在对话/语音里要求开锁
        │
        ▼
Hub 判定 R3 + confirm=true
        │  不执行
        ▼
生成待确认项（默认 2 分钟） + 给本人发通知（kind=approval）
        │
        ▼
App 收到通知，或用户打开「待确认」页
        │  GET /v1/app/approvals
        ▼
用户看到：打开门锁 / lock.front_door / 剩余时间
        │  点「确认」
        ▼
POST /v1/app/approvals/{id}/confirm
        │
        ├─ 200 → 展示结果，刷新列表和设备状态
        └─ 400 → 按上表处理；过期/已处理都刷新列表
```

服务端在确认时会再判一次权限：必须是同一成员、L3、未过期，且工具仍在。确认入口只在 App 登录会话里；MCP 的 profile token（包括 Hermes 的 admin profile）不能代用户确认。

### App 端要求

1. 只有用户明确点「确认」才发请求；不要自动确认、不要在后台重试。
2. 确认前把 `description` 和 `args`（例如哪个门锁）展示清楚，用一句人话描述动作。
3. 显示剩余时间；到 `expires_at` 后禁用按钮并刷新列表。
4. 确认按钮防连点；请求进行中显示 loading。
5. 网络超时后不要盲目重发：先 `GET /v1/app/approvals`。项还在就允许再点；项没了通常表示已执行，展示「已执行，请检查设备状态」。
6. `400 该待确认项已处理` 按成功处理（可能上一次请求其实已经执行），刷新列表和设备状态。
7. 收到 `kind=approval` 的通知时只提示，不自动打开确认页，也不从通知正文里解析 approval_id；列表接口才是唯一数据源。
8. 只保存会话 token；不要保存密码、TOTP 密钥，也不要把 token 写进日志或崩溃上报。

## 6. Kotlin / Retrofit 示例

```kotlin
data class ApprovalItem(
    val id: String,
    val tool: String,
    val description: String?,
    val args: Map<String, Any?>,
    val created_at: String,
    val expires_at: String,
)

data class ApprovalList(val items: List<ApprovalItem>)

data class ApprovalResult(
    val approval_id: String,
    val tool: String,
    val result: Any?,
)

data class ApiError(val detail: String)

interface AppApi {
    @GET("v1/app/approvals")
    suspend fun approvals(@Header("Authorization") auth: String): ApprovalList

    @POST("v1/app/approvals/{id}/confirm")
    suspend fun confirm(
        @Header("Authorization") auth: String,
        @Path("id") id: String,
    ): Response<ApprovalResult>
}
```

处理确认结果：

```kotlin
val r = api.confirm("Bearer $token", item.id)
if (r.isSuccessful) {
    showResult(r.body()!!)
    refreshApprovals()
    refreshDeviceState()
} else {
    val detail = r.errorBody()?.string()?.let { parseJson<ApiError>(it)?.detail } ?: "确认失败"
    when {
        detail.contains("已处理") -> { showAlreadyDone(); refreshApprovals() }
        detail.contains("过期") || detail.contains("不存在") -> { showExpired(); refreshApprovals() }
        else -> showError(detail)
    }
}
```

## 7. 联调命令

```bash
BASE=https://192.168.1.10:8443

# 登录（-k 只用于开发；正式 App 用证书固定）
TOKEN=$(curl -sk "$BASE/v1/auth/login" \
  -H 'Content-Type: application/json' \
  -d '{"username":"dad","password":"你的密码","totp":"123456","client":"app"}' | jq -r .token)

# 待确认列表
curl -sk "$BASE/v1/app/approvals" -H "Authorization: Bearer $TOKEN" | jq

# 确认
curl -sk -X POST "$BASE/v1/app/approvals/<approval_id>/confirm" \
  -H "Authorization: Bearer $TOKEN" | jq
```

制造一条待确认项：用 L3 的 profile token 调 MCP 的 `ha_lock_unlock`（或让语音入口发起），响应会是 `pending` 并带 `approval_id`，同时本人收件箱多一条 `approval` 通知。

## 8. 验收清单

- [ ] 登录后 `/me` 的 `features` 含 `approvals`，`api_version` 为 1。
- [ ] 证书指纹与 `lingshu-hub app-pin` 一致；换证书后 App 拒绝连接，需重新配对。
- [ ] L3 发起开锁：对话返回「等手机确认」，通知出现，App 列表能看到，确认前设备状态没变。
- [ ] App 确认后返回 `state=unlocked`，列表项消失；再次确认同一 id 得到「已处理」。
- [ ] 超过 2 分钟未确认：列表不再显示，直接确认返回「已过期」。
- [ ] 另一位家庭成员的 App 看不到这一项，直接确认返回「只能由发起人本人确认」。
- [ ] token 被管理员吊销或过期后，任意接口 401，App 回登录页。
- [ ] 请求体超过 64 KB 返回 413，App 有对应提示。
- [ ] `backend=mock` 时 UI 明确标注模拟回复。
- [ ] 断网/超时后不会自动确认；重连后先刷新列表再决定。

## 9. 已知限制

- Android App 的「待确认」页面还没实现；在它上线前，R3 操作会生成待确认项并推送通知，但 2 分钟后过期。
- 待确认项有效期默认 120 秒（`LINGSHU_APPROVAL_TTL_SECONDS`），没有「延长」接口。
- 当前只有 `ha.lock.unlock`（开门）是 R3 + `confirm: true`；`ha.lock.lock`（锁门）是 R1，家庭成员直接执行，不要求手机确认。
- 通知与待确认项目前都没有清理/归档策略，长期运行需要服务端补保留期。
- 对话历史完全由客户端保存；服务端不存、也不校验历史是否被改写。
- App 里显示的助手统一叫 `benbentongxue`；`backend=mock` 只是开发时的模拟回复。
- App 只能访问 `/v1/app/*` 和登录、登出、健康检查；设备控制、家庭记忆等还没有 App 接口，不要直接调 MCP 或管理接口。
- 手机入口只应在家庭局域网或 Tailscale 内使用，不要映射到公网。
