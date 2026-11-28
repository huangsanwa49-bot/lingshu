-- 运维门户总览按事件与状态统计；audit_log 只增不改，索引只加在一起。

CREATE INDEX audit_log_event_ts_idx ON audit_log (event, ts);
CREATE INDEX audit_log_status_ts_idx ON audit_log (status, ts);
