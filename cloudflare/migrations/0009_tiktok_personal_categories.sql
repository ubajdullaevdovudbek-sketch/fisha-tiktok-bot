ALTER TABLE videos ADD COLUMN source_category TEXT NOT NULL DEFAULT 'general' CHECK (source_category IN ('general', 'recommendations', 'reposts', 'likes', 'watched'));

CREATE INDEX idx_videos_source_category_status ON videos(source_category, status, id);
