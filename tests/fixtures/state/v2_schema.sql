-- The state file of schema v2, dumped from a file that the code of v2 made.
-- The fixture of the move up to v3.
CREATE TABLE activity (
    "when"       TEXT NOT NULL,
    profile      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    model        TEXT,
    item_id      TEXT NOT NULL DEFAULT '',
    action       TEXT NOT NULL,
    source       TEXT NOT NULL CHECK (source IN ('fs', 'external')),
    who          TEXT,
    detail       TEXT,
    PRIMARY KEY (profile, tenant_id, workspace_id, item_id, action, "when")
);
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE plan_hashes (
    hash       TEXT PRIMARY KEY,
    digest     TEXT NOT NULL,
    issued_utc TEXT NOT NULL,
    used_utc   TEXT
);
CREATE TABLE rate_spend (
    profile   TEXT NOT NULL,
    spent_utc TEXT NOT NULL
);
CREATE TABLE rest_cache (
    profile     TEXT NOT NULL,
    tenant_id   TEXT NOT NULL,
    endpoint    TEXT NOT NULL,
    url         TEXT NOT NULL,
    fetched_utc TEXT NOT NULL,
    payload     TEXT NOT NULL,
    PRIMARY KEY (profile, tenant_id, endpoint, url)
);
CREATE TABLE snapshots (
    profile      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    taken_utc    TEXT NOT NULL,
    kind         TEXT NOT NULL,
    payload      TEXT NOT NULL,
    PRIMARY KEY (profile, tenant_id, workspace_id, kind, taken_utc)
);
CREATE TABLE sweep_resume (
    profile        TEXT PRIMARY KEY,
    workspaces     TEXT NOT NULL,
    next_workspace TEXT NOT NULL,
    saved_utc      TEXT NOT NULL
);
CREATE TABLE watch_layout (
    profile      TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    expanded     INTEGER NOT NULL,
    PRIMARY KEY (profile, workspace_id)
);
CREATE TABLE write_journal (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_utc  TEXT NOT NULL,
    finished_utc TEXT,
    profile      TEXT NOT NULL,
    tenant_id    TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    operation    TEXT NOT NULL,
    plan_hash    TEXT,
    step         INTEGER NOT NULL,
    steps        INTEGER NOT NULL,
    method       TEXT NOT NULL,
    path         TEXT NOT NULL,
    old_value    TEXT NOT NULL,
    new_value    TEXT NOT NULL,
    status       TEXT NOT NULL
        CHECK (status IN ('intent', 'sent', 'done', 'failed', 'unsent')),
    detail       TEXT
);
CREATE INDEX activity_by_profile_time
    ON activity (profile, "when" DESC);
CREATE INDEX rate_spend_by_profile
    ON rate_spend (profile, spent_utc);
INSERT INTO meta (key, value) VALUES ('schema_version', '2');
