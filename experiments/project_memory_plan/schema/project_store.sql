-- Disposable sidecar for synthetic data, not a migration or a production script.
-- Only projects.label is mutable through Store. Triggers are installed by Python.
PRAGMA application_id = 1129927245;
PRAGMA user_version = 1;

CREATE TABLE projects (
    project_key TEXT PRIMARY KEY NOT NULL,
    owner_namespace TEXT NOT NULL,
    owner_account TEXT NOT NULL,
    project_id TEXT NOT NULL,
    label TEXT NOT NULL,
    UNIQUE (owner_namespace, owner_account, project_id)
);

-- Latest row for an exact session wins. NULL project = explicitly unbound.
-- A grant never inserts an owner binding.
CREATE TABLE binding_events (
    binding_id INTEGER PRIMARY KEY,
    namespace TEXT NOT NULL,
    account TEXT NOT NULL,
    session_id TEXT NOT NULL,
    project_key TEXT REFERENCES projects(project_key),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    UNIQUE (binding_id, project_key)
);
CREATE INDEX binding_by_session ON binding_events(namespace, account, session_id, binding_id DESC);

-- One record per stable reference, no document contents, paths or executable links.
CREATE TABLE project_refs (
    project_key TEXT NOT NULL,
    ref_id TEXT NOT NULL,
    source_ref TEXT NOT NULL,
    writer_binding_id INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (project_key, ref_id),
    UNIQUE (project_key, source_ref),
    FOREIGN KEY (writer_binding_id, project_key) REFERENCES binding_events(binding_id, project_key)
);

-- The highest revision is current. There is no separately overwritten summary.
CREATE TABLE state_versions (
    project_key TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    writer_binding_id INTEGER NOT NULL,
    progress TEXT,
    blocker TEXT,
    next_step TEXT,
    deadline TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    PRIMARY KEY (project_key, revision),
    FOREIGN KEY (writer_binding_id, project_key) REFERENCES binding_events(binding_id, project_key)
);

-- Last event for one project and one exact recipient wins, even if it revoked.
-- Public revision counts publications to this recipient, not private state edits.
CREATE TABLE share_events (
    event_id INTEGER PRIMARY KEY,
    project_key TEXT NOT NULL,
    writer_binding_id INTEGER NOT NULL,
    target_namespace TEXT NOT NULL,
    target_account TEXT NOT NULL,
    target_session_id TEXT NOT NULL,
    target_epoch INTEGER NOT NULL CHECK (target_epoch >= 0),
    action TEXT NOT NULL CHECK (action IN ('publish','revoke')),
    source_revision INTEGER NOT NULL,
    published_revision INTEGER NOT NULL CHECK (published_revision > 0),
    approved_progress TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    CHECK ((action = 'publish' AND approved_progress IS NOT NULL
            AND length(approved_progress) BETWEEN 1 AND 120)
       OR (action = 'revoke' AND approved_progress IS NULL)),
    FOREIGN KEY (project_key, source_revision) REFERENCES state_versions(project_key, revision),
    FOREIGN KEY (writer_binding_id, project_key) REFERENCES binding_events(binding_id, project_key)
);
CREATE INDEX shares_by_target ON share_events(
    target_namespace, target_account, target_session_id, project_key, event_id DESC
);
CREATE INDEX shares_by_project ON share_events(project_key, event_id DESC);
