-- Hub v0：token、只追加审计、待确认项
-- 由属主账号执行；应用账号 lingshu_app 只拿到下面授予的权限。

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lingshu_app') THEN
        CREATE ROLE lingshu_app NOLOGIN;
    END IF;
END
$$;

-- profile 的 API token，只存 SHA-256 哈希；token 是 256 位随机数，不需要慢哈希
CREATE TABLE api_tokens (
    id          bigserial PRIMARY KEY,
    profile     text        NOT NULL,
    token_hash  bytea       NOT NULL UNIQUE,
    prefix      text        NOT NULL,          -- 明文前几位，便于辨认，不足以还原
    note        text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    revoked_at  timestamptz
);
CREATE INDEX api_tokens_profile_idx ON api_tokens (profile);

-- 审计：只追加（方案 7.5）
CREATE TABLE audit_log (
    id           bigserial PRIMARY KEY,
    ts           timestamptz NOT NULL DEFAULT now(),
    request_id   uuid        NOT NULL,
    event        text        NOT NULL,   -- tool_call / tool_result / tools_list / auth_failed / approval_* / admin
    profile      text,
    member       text,
    system_role  text,
    trust        text,
    body         text,
    tool         text,
    risk         text,
    decision     text,                   -- allow / deny / confirm
    reason       text,
    args         jsonb,                  -- R0/R1 原文；R2 及 redact_args 的工具为 NULL
    args_digest  text,                   -- 规范化参数的 SHA-256
    status       text,                   -- started / ok / error / denied / pending
    error        text,
    duration_ms  double precision,
    client_ip    text,
    detail       jsonb
);
CREATE INDEX audit_log_ts_idx ON audit_log (ts);
CREATE INDEX audit_log_member_ts_idx ON audit_log (member, ts);
CREATE INDEX audit_log_request_idx ON audit_log (request_id);

CREATE FUNCTION audit_log_forbid_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log 只允许追加（禁止 %）', TG_OP;
END
$$;

CREATE TRIGGER audit_log_no_update_delete
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_forbid_change();

CREATE TRIGGER audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_forbid_change();

-- 语音发起的 R3：待本人 L3 profile 调 approval.confirm 放行
CREATE TABLE approvals (
    id                    uuid        PRIMARY KEY,
    member                text        NOT NULL,
    profile               text        NOT NULL,
    tool                  text        NOT NULL,
    args                  jsonb       NOT NULL,
    created_at            timestamptz NOT NULL DEFAULT now(),
    expires_at            timestamptz NOT NULL,
    status                text        NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'confirmed')),
    confirmed_at          timestamptz,
    confirmed_by_profile  text
);

GRANT SELECT, INSERT ON audit_log TO lingshu_app;
GRANT USAGE ON SEQUENCE audit_log_id_seq TO lingshu_app;
GRANT SELECT, INSERT ON api_tokens TO lingshu_app;
GRANT UPDATE (revoked_at) ON api_tokens TO lingshu_app;
GRANT USAGE ON SEQUENCE api_tokens_id_seq TO lingshu_app;
GRANT SELECT, INSERT ON approvals TO lingshu_app;
GRANT UPDATE (status, confirmed_at, confirmed_by_profile) ON approvals TO lingshu_app;
