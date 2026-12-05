CREATE TABLE IF NOT EXISTS news_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  canonical_url TEXT NOT NULL UNIQUE,
  source_name TEXT NOT NULL,
  source_url TEXT NOT NULL,
  is_official INTEGER NOT NULL DEFAULT 0 CHECK (is_official IN (0, 1)),
  source_language TEXT NOT NULL DEFAULT 'unknown',
  category TEXT NOT NULL DEFAULT 'world',
  media_url TEXT NOT NULL DEFAULT '',
  media_type TEXT NOT NULL DEFAULT '',
  title_original TEXT NOT NULL DEFAULT '',
  body_original TEXT NOT NULL DEFAULT '',
  title_ru TEXT NOT NULL DEFAULT '',
  body_ru TEXT NOT NULL DEFAULT '',
  title_uz TEXT NOT NULL DEFAULT '',
  body_uz TEXT NOT NULL DEFAULT '',
  published_at TEXT,
  legal_risk TEXT NOT NULL DEFAULT 'low' CHECK (legal_risk IN ('low', 'medium', 'high', 'critical')),
  legal_reasons TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'publishing', 'published', 'rejected', 'uncertain')),
  created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  reviewed_at TEXT,
  sent_at TEXT,
  error TEXT
);

CREATE INDEX IF NOT EXISTS idx_news_items_status_created
  ON news_items(status, created_at);

CREATE INDEX IF NOT EXISTS idx_news_items_published_at
  ON news_items(published_at);