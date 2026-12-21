CREATE TABLE IF NOT EXISTS membership(id TEXT PRIMARY KEY,enabled INTEGER NOT NULL,updated TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS git_roots(
    path TEXT PRIMARY KEY,common TEXT NOT NULL,kind TEXT NOT NULL,
    origin TEXT NOT NULL,seen TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS by_common ON git_roots(common);
CREATE INDEX IF NOT EXISTS by_origin ON git_roots(origin,path);
CREATE TABLE IF NOT EXISTS scans(id INTEGER PRIMARY KEY,at TEXT NOT NULL,summary TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_agent ON journal(agent,seq);
CREATE INDEX IF NOT EXISTS by_task ON journal(task,seq);
CREATE TABLE IF NOT EXISTS open_runs(run TEXT PRIMARY KEY,seq INTEGER NOT NULL UNIQUE REFERENCES journal(seq));
INSERT OR IGNORE INTO open_runs(run,seq)
    SELECT a.run,a.seq FROM journal a WHERE a.status='started' AND NOT EXISTS
    (SELECT 1 FROM journal b WHERE b.run=a.run AND b.seq>a.seq);
CREATE TRIGGER IF NOT EXISTS open_run AFTER INSERT ON journal WHEN NEW.status='started'
    BEGIN INSERT INTO open_runs VALUES (NEW.run,NEW.seq); END;
CREATE TRIGGER IF NOT EXISTS close_run AFTER INSERT ON journal WHEN NEW.status!='started'
    BEGIN DELETE FROM open_runs WHERE run=NEW.run; END;
PRAGMA user_version=2;
