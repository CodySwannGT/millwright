PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS records(kind TEXT,id TEXT,data TEXT NOT NULL CHECK(json_valid(data)),PRIMARY KEY(kind,id));
CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY,kind TEXT,id TEXT,actor TEXT,at INTEGER,data TEXT,prev TEXT,hash TEXT);
CREATE INDEX IF NOT EXISTS timeline ON events(kind,id,seq);
CREATE TABLE IF NOT EXISTS requests(id TEXT PRIMARY KEY,fingerprint TEXT,response TEXT);
PRAGMA user_version=1;
COMMIT;
