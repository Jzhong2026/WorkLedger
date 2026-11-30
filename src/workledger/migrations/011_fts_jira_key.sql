DROP TRIGGER work_events_ai;
DROP TRIGGER work_events_ad;
DROP TRIGGER work_events_au;
DROP TABLE work_events_fts;

CREATE VIRTUAL TABLE work_events_fts USING fts5(
    summary, detail, root_cause, jira_key,
    content='work_events', content_rowid='id',
    tokenize='trigram'
);

CREATE TRIGGER work_events_ai AFTER INSERT ON work_events BEGIN
    INSERT INTO work_events_fts(rowid, summary, detail, root_cause, jira_key)
    VALUES (new.id, new.summary, new.detail, new.root_cause, new.jira_key);
END;

CREATE TRIGGER work_events_ad AFTER DELETE ON work_events BEGIN
    INSERT INTO work_events_fts(work_events_fts, rowid, summary, detail, root_cause, jira_key)
    VALUES ('delete', old.id, old.summary, old.detail, old.root_cause, old.jira_key);
END;

CREATE TRIGGER work_events_au AFTER UPDATE ON work_events BEGIN
    INSERT INTO work_events_fts(work_events_fts, rowid, summary, detail, root_cause, jira_key)
    VALUES ('delete', old.id, old.summary, old.detail, old.root_cause, old.jira_key);
    INSERT INTO work_events_fts(rowid, summary, detail, root_cause, jira_key)
    VALUES (new.id, new.summary, new.detail, new.root_cause, new.jira_key);
END;

INSERT INTO work_events_fts(rowid, summary, detail, root_cause, jira_key)
SELECT id, summary, detail, root_cause, jira_key FROM work_events;
