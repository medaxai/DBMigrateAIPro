-- Oracle "partial-like" index using function-based + DECODE — translated to PG WHERE
-- (Oracle has no true partial index; PG does. Common Oracle workaround:)
CREATE INDEX idx_active_users ON users (
  CASE WHEN status = 'ACTIVE' THEN user_id ELSE NULL END
);
