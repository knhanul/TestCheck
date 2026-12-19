CREATE TABLE IF NOT EXISTS provider_credentials (
  provider TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, encrypted INTEGER NOT NULL,
  updated_at BIGINT NOT NULL, PRIMARY KEY (provider, field));
CREATE TABLE IF NOT EXISTS provider_state (
  provider TEXT PRIMARY KEY, revision INTEGER NOT NULL DEFAULT 0, updated_at BIGINT, updated_by TEXT,
  check_at BIGINT, check_json TEXT);
