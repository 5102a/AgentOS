CREATE TABLE IF NOT EXISTS hook_gates(
    space TEXT NOT NULL REFERENCES spaces(id), agent TEXT NOT NULL,
    blocked TEXT NOT NULL, PRIMARY KEY(space,agent)
);
CREATE INDEX IF NOT EXISTS recent_hook ON journal(agent,seq DESC)
    WHERE kind='observed' AND op='tool';
CREATE INDEX IF NOT EXISTS workspace_root ON spaces(json_extract(policy,'$.root'));
PRAGMA user_version=4;
