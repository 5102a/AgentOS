CREATE INDEX IF NOT EXISTS recent_probes ON journal(seq DESC) WHERE kind='observed' AND op='probe' AND status IN ('ok','partial');
CREATE TABLE IF NOT EXISTS project_heads(
    common TEXT PRIMARY KEY, path TEXT UNIQUE NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS projects_by_category ON project_heads(origin,path);
CREATE TABLE IF NOT EXISTS project_categories(
    common TEXT PRIMARY KEY, category TEXT NOT NULL
);
PRAGMA user_version=3;
