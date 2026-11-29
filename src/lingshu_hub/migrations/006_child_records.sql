-- 育儿记录（child.record / child.read）。只追加：应用账号只有 SELECT/INSERT。
-- 事件预筛（lingshu_prefilter）把身体事件（哭、咿呀、播放等）归成结构化记录写到这里。

CREATE TABLE child_records (
    id          bigserial   PRIMARY KEY,
    child_id    text        NOT NULL,           -- 监护对象成员 id（如 baby）
    kind        text        NOT NULL,           -- cry / babble / play / feed / sleep / milestone / note ...
    note        text,
    meta        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    recorded_by text        NOT NULL,           -- 监护人成员 id，或事件服务所用 profile 的成员
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX child_records_child_idx ON child_records (child_id, id DESC);
CREATE INDEX child_records_kind_idx ON child_records (kind);

GRANT SELECT, INSERT ON child_records TO lingshu_app;
GRANT USAGE ON SEQUENCE child_records_id_seq TO lingshu_app;
