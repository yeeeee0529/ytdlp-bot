-- Video output container formats and extended artifact MIME types.
--
-- Runs inside the migration runner's single transaction (BEGIN/COMMIT plus
-- the foreign_keys toggle are supplied by the runner), so the schema change
-- and the schema_migrations version record commit atomically.

ALTER TABLE jobs ADD COLUMN video_format TEXT CHECK (
  video_format IS NULL OR video_format IN ('mov', 'mp4', 'mkv', 'webm')
);

-- SQLite cannot alter CHECK constraints in place; rebuild artifacts with the
-- extended media_type set (MOV/MKV/WEBM video containers). The runner disables
-- foreign_keys around the script (official SQLite ALTER TABLE procedure).
CREATE TABLE artifacts_new (
  artifact_id TEXT PRIMARY KEY,
  job_id TEXT NOT NULL UNIQUE REFERENCES jobs(job_id) ON DELETE CASCADE,
  storage_key TEXT NOT NULL UNIQUE,
  display_name TEXT NOT NULL,
  media_type TEXT NOT NULL CHECK (media_type IN (
    'video/mp4', 'video/quicktime', 'video/x-matroska', 'video/webm',
    'audio/mpeg', 'application/zip'
  )),
  byte_size INTEGER NOT NULL CHECK (byte_size > 0),
  access_state TEXT NOT NULL CHECK (access_state IN (
    'available', 'deletion_pending', 'deleted'
  )),
  deletion_reason TEXT CHECK (
    deletion_reason IS NULL OR deletion_reason IN (
      'expired', 'evicted', 'administrator', 'job_cancelled', 'reconciliation'
    )
  ),
  token_version INTEGER NOT NULL CHECK (token_version >= 1),
  ready_at INTEGER NOT NULL,
  expires_at INTEGER NOT NULL,
  deletion_attempts INTEGER NOT NULL DEFAULT 0 CHECK (deletion_attempts >= 0),
  next_deletion_attempt_at INTEGER,
  last_deletion_error TEXT,
  deleted_at INTEGER,
  updated_at INTEGER NOT NULL,
  version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
  CHECK (expires_at >= ready_at)
) STRICT;

INSERT INTO artifacts_new (
  artifact_id, job_id, storage_key, display_name, media_type, byte_size,
  access_state, deletion_reason, token_version, ready_at, expires_at,
  deletion_attempts, next_deletion_attempt_at, last_deletion_error, deleted_at,
  updated_at, version
)
SELECT
  artifact_id, job_id, storage_key, display_name, media_type, byte_size,
  access_state, deletion_reason, token_version, ready_at, expires_at,
  deletion_attempts, next_deletion_attempt_at, last_deletion_error, deleted_at,
  updated_at, version
FROM artifacts;

DROP TABLE artifacts;
ALTER TABLE artifacts_new RENAME TO artifacts;

CREATE INDEX idx_artifacts_expiry
  ON artifacts (expires_at, artifact_id) WHERE access_state = 'available';
CREATE INDEX idx_artifacts_ready
  ON artifacts (ready_at, artifact_id) WHERE access_state = 'available';
CREATE INDEX idx_artifacts_deletion
  ON artifacts (next_deletion_attempt_at) WHERE access_state = 'deletion_pending';
CREATE INDEX idx_artifacts_deleted
  ON artifacts (deleted_at);