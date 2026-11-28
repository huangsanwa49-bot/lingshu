-- lingshu v1.1：从 xiaojia 命名升级时，把 v0 建的角色改名为 lingshu_*。
-- 新库由 001/002 直接创建 lingshu_*，这段不会做任何事。
-- 数据库名与属主角色（POSTGRES_DB / POSTGRES_USER）不在迁移里，升级步骤见 README。

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'xiaojia_app')
       AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lingshu_app') THEN
        ALTER ROLE xiaojia_app RENAME TO lingshu_app;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'xiaojia_portal_ro')
       AND NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'lingshu_portal_ro') THEN
        ALTER ROLE xiaojia_portal_ro RENAME TO lingshu_portal_ro;
    END IF;
END
$$;
