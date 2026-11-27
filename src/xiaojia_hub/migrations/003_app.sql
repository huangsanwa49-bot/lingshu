-- 家庭 App：成员通知收件箱（R3 待确认、任务完成、管家提醒等）

CREATE TABLE notifications (
    id          bigserial   PRIMARY KEY,
    member      text        NOT NULL,
    kind        text        NOT NULL CHECK (kind IN ('info', 'task', 'approval', 'alert')),
    title       text        NOT NULL,
    body        text        NOT NULL DEFAULT '',
    created_at  timestamptz NOT NULL DEFAULT now(),
    read_at     timestamptz
);
CREATE INDEX notifications_member_id_idx ON notifications (member, id);

GRANT SELECT, INSERT ON notifications TO xiaojia_app;
GRANT UPDATE (read_at) ON notifications TO xiaojia_app;
GRANT USAGE ON SEQUENCE notifications_id_seq TO xiaojia_app;
