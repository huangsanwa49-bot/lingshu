-- 成员登录账号（运维门户与以后的家庭 App 共用）、登录会话、门户只读账号

-- 一个成员一个账号；密码用 scrypt，TOTP 密钥用 AES-GCM 加密（密钥在 XIAOJIA_SECRET_KEY）
CREATE TABLE accounts (
    id               bigserial   PRIMARY KEY,
    member           text        NOT NULL UNIQUE,
    username         text        NOT NULL UNIQUE,
    password_hash    text        NOT NULL,
    totp_secret_enc  bytea       NOT NULL,
    totp_last_step   bigint      NOT NULL DEFAULT 0,   -- 防同一个验证码重放
    failed_attempts  integer     NOT NULL DEFAULT 0,
    locked_until     timestamptz,
    disabled_at      timestamptz,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);

-- 登录会话；token 只存哈希
CREATE TABLE sessions (
    id            bigserial   PRIMARY KEY,
    account_id    bigint      NOT NULL REFERENCES accounts (id),
    member        text        NOT NULL,
    client        text        NOT NULL CHECK (client IN ('portal', 'app')),
    token_hash    bytea       NOT NULL UNIQUE,
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    last_seen_at  timestamptz NOT NULL DEFAULT now(),
    revoked_at    timestamptz,
    client_ip     text,
    user_agent    text
);
CREATE INDEX sessions_member_idx ON sessions (member);

GRANT SELECT, INSERT, UPDATE ON accounts TO xiaojia_app;
GRANT USAGE ON SEQUENCE accounts_id_seq TO xiaojia_app;
GRANT SELECT, INSERT ON sessions TO xiaojia_app;
GRANT UPDATE (last_seen_at, revoked_at) ON sessions TO xiaojia_app;
GRANT USAGE ON SEQUENCE sessions_id_seq TO xiaojia_app;

-- 运维门户的只读账号：只能读审计（查 token、账号、会话走 Hub 的管理接口）
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'xiaojia_portal_ro') THEN
        CREATE ROLE xiaojia_portal_ro NOLOGIN;
    END IF;
END
$$;
GRANT SELECT ON audit_log TO xiaojia_portal_ro;
