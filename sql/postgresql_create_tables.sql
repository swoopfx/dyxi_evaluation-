-- ============================================================================
-- PostgreSQL Normalized Schema for dyxi_ingest Child Gameplay Evaluations
-- ============================================================================
-- Execute directly via psql / Cloud SQL Studio, or automatically via:
--     uv run python scripts/create_db_tables.py
--
-- Normalization rules applied:
--   * `evaluations` is the root session record (1 row per LLM evaluation run).
--   * `evaluation_reasons` is a 1:1 child table (`UNIQUE (evaluation_id)`).
--   * Every list field in the LLM JSON payload (including nested lists
--     `evidence` and `supporting_metrics`) has its own normalized table linked
--     via enforced PRIMARY KEY and FOREIGN KEY (`ON DELETE CASCADE`) constraints.
--   * Every table includes `user_id`, `game_id`, and `created_at` (UTC) for
--     direct traceability and fast indexed querying.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 1. Root Table: evaluations
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluations (
  evaluation_id VARCHAR(36) PRIMARY KEY,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  is_deprecated BOOLEAN NOT NULL DEFAULT FALSE,
  overall_assessment TEXT,
  age_consideration TEXT,
  learning_progress_status VARCHAR(64),
  learning_progress_observation TEXT
);

CREATE INDEX IF NOT EXISTS idx_evaluations_user_active
  ON evaluations (user_id, is_deprecated, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_evaluations_user_game_active
  ON evaluations (user_id, game_id, is_deprecated, created_at DESC);

-- Idempotent migration for existing deployments created before is_deprecated was added:
ALTER TABLE evaluations
  ADD COLUMN IF NOT EXISTS is_deprecated BOOLEAN NOT NULL DEFAULT FALSE;

-- ----------------------------------------------------------------------------
-- 2. List Table: user_challenges (from `user_challenge[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_challenges (
  challenge_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  challenge TEXT,
  category VARCHAR(255),
  associated_condition VARCHAR(128),
  confidence VARCHAR(32)
);

CREATE INDEX IF NOT EXISTS idx_user_challenges_evaluation
  ON user_challenges (evaluation_id);

CREATE INDEX IF NOT EXISTS idx_user_challenges_user_game
  ON user_challenges (user_id, game_id);

-- ----------------------------------------------------------------------------
-- 3. Nested List Table: challenge_evidence (from `user_challenge[].evidence[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS challenge_evidence (
  evidence_id VARCHAR(36) PRIMARY KEY,
  challenge_id VARCHAR(36) NOT NULL
    REFERENCES user_challenges (challenge_id) ON DELETE CASCADE,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metric VARCHAR(255),
  observed_result TEXT,
  interpretation TEXT
);

CREATE INDEX IF NOT EXISTS idx_challenge_evidence_challenge
  ON challenge_evidence (challenge_id);

CREATE INDEX IF NOT EXISTS idx_challenge_evidence_evaluation
  ON challenge_evidence (evaluation_id);

-- ----------------------------------------------------------------------------
-- 4. List Table: evaluation_strengths (from `evaluation.strengths[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_strengths (
  strength_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  area VARCHAR(255),
  observation TEXT
);

CREATE INDEX IF NOT EXISTS idx_evaluation_strengths_evaluation
  ON evaluation_strengths (evaluation_id);

-- ----------------------------------------------------------------------------
-- 5. List Table: evaluation_areas_for_improvement
--    (from `evaluation.areas_for_improvement[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_areas_for_improvement (
  area_improvement_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  area VARCHAR(255),
  observation TEXT
);

CREATE INDEX IF NOT EXISTS idx_eval_areas_improvement_evaluation
  ON evaluation_areas_for_improvement (evaluation_id);

-- ----------------------------------------------------------------------------
-- 6. Nested List Table: improvement_supporting_metrics
--    (from `evaluation.areas_for_improvement[].supporting_metrics[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS improvement_supporting_metrics (
  supporting_metric_id VARCHAR(36) PRIMARY KEY,
  area_improvement_id VARCHAR(36) NOT NULL
    REFERENCES evaluation_areas_for_improvement (area_improvement_id) ON DELETE CASCADE,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metric_name VARCHAR(255) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_impr_supp_metrics_area
  ON improvement_supporting_metrics (area_improvement_id);

CREATE INDEX IF NOT EXISTS idx_impr_supp_metrics_evaluation
  ON improvement_supporting_metrics (evaluation_id);

-- ----------------------------------------------------------------------------
-- 7. List Table: evaluation_metric_analyses (from `evaluation.metric_analysis[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_metric_analyses (
  metric_analysis_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  metric VARCHAR(255),
  observed_value TEXT,
  evaluation_bracket TEXT,
  interpretation TEXT
);

CREATE INDEX IF NOT EXISTS idx_eval_metric_analyses_evaluation
  ON evaluation_metric_analyses (evaluation_id);

-- ----------------------------------------------------------------------------
-- 8. List Table: evaluation_limitations (from `evaluation.limitations[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_limitations (
  limitation_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  limitation TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_eval_limitations_evaluation
  ON evaluation_limitations (evaluation_id);

-- ----------------------------------------------------------------------------
-- 9. List Table: evaluation_resolutions (from `resolution[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_resolutions (
  resolution_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  target_area VARCHAR(255),
  recommendation TEXT,
  objective TEXT,
  rationale TEXT,
  priority VARCHAR(32)
);

CREATE INDEX IF NOT EXISTS idx_eval_resolutions_evaluation
  ON evaluation_resolutions (evaluation_id);

-- ----------------------------------------------------------------------------
-- 10. 1:1 Child Table: evaluation_reasons (from `reason`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_reasons (
  reason_id VARCHAR(36) PRIMARY KEY,
  evaluation_id VARCHAR(36) NOT NULL UNIQUE
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  assessment_basis TEXT,
  inference_explanation TEXT,
  age_and_developmental_consideration TEXT,
  scientific_basis TEXT,
  confidence_limitation TEXT
);

CREATE INDEX IF NOT EXISTS idx_eval_reasons_evaluation
  ON evaluation_reasons (evaluation_id);

-- ----------------------------------------------------------------------------
-- 11. List Table: reason_alternative_explanations
--     (from `reason.alternative_explanations[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reason_alternative_explanations (
  alternative_explanation_id VARCHAR(36) PRIMARY KEY,
  reason_id VARCHAR(36) NOT NULL
    REFERENCES evaluation_reasons (reason_id) ON DELETE CASCADE,
  evaluation_id VARCHAR(36) NOT NULL
    REFERENCES evaluations (evaluation_id) ON DELETE CASCADE,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  explanation TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reason_alt_expl_reason
  ON reason_alternative_explanations (reason_id);

CREATE INDEX IF NOT EXISTS idx_reason_alt_expl_evaluation
  ON reason_alternative_explanations (evaluation_id);
