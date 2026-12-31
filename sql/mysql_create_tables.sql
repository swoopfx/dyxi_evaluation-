-- ============================================================================
-- MySQL 8+ Normalized Schema for dyxi_ingest Child Gameplay Evaluations
-- ============================================================================
-- Execute directly via mysql CLI / Cloud SQL Studio, or automatically via:
--     uv run python scripts/create_db_tables.py
--
-- Normalization rules applied:
--   * `evaluations` is the root session record (1 row per LLM evaluation run).
--   * `evaluation_reasons` is a 1:1 child table (`UNIQUE (evaluation_id)`).
--   * Every list field in the LLM JSON payload (including nested lists
--     `evidence` and `supporting_metrics`) has its own normalized InnoDB table
--     linked via enforced PRIMARY KEY and FOREIGN KEY (`ON DELETE CASCADE`).
--   * Every table includes `user_id`, `game_id`, and `created_at` (UTC) for
--     direct traceability and fast composite B-Tree indexing.
-- ============================================================================

-- ----------------------------------------------------------------------------
-- 1. Root Table: evaluations
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluations (
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  is_deprecated TINYINT(1) NOT NULL DEFAULT 0,
  overall_assessment TEXT NULL,
  age_consideration TEXT NULL,
  learning_progress_status VARCHAR(64) NULL,
  learning_progress_observation TEXT NULL,
  PRIMARY KEY (evaluation_id),
  INDEX idx_evaluations_user_active (user_id, is_deprecated, created_at),
  INDEX idx_evaluations_user_game_active (user_id, game_id, is_deprecated, created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 2. List Table: user_challenges (from `user_challenge[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS user_challenges (
  challenge_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  challenge TEXT NULL,
  category VARCHAR(255) NULL,
  associated_condition VARCHAR(128) NULL,
  confidence VARCHAR(32) NULL,
  PRIMARY KEY (challenge_id),
  INDEX idx_user_challenges_evaluation (evaluation_id),
  INDEX idx_user_challenges_user_game (user_id, game_id),
  CONSTRAINT fk_user_challenges_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 3. Nested List Table: challenge_evidence (from `user_challenge[].evidence[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS challenge_evidence (
  evidence_id VARCHAR(36) NOT NULL,
  challenge_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  metric VARCHAR(255) NULL,
  observed_result TEXT NULL,
  interpretation TEXT NULL,
  PRIMARY KEY (evidence_id),
  INDEX idx_challenge_evidence_challenge (challenge_id),
  INDEX idx_challenge_evidence_evaluation (evaluation_id),
  CONSTRAINT fk_challenge_evidence_challenge
    FOREIGN KEY (challenge_id) REFERENCES user_challenges (challenge_id)
    ON DELETE CASCADE,
  CONSTRAINT fk_challenge_evidence_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 4. List Table: evaluation_strengths (from `evaluation.strengths[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_strengths (
  strength_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  area VARCHAR(255) NULL,
  observation TEXT NULL,
  PRIMARY KEY (strength_id),
  INDEX idx_evaluation_strengths_evaluation (evaluation_id),
  CONSTRAINT fk_evaluation_strengths_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 5. List Table: evaluation_areas_for_improvement
--    (from `evaluation.areas_for_improvement[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_areas_for_improvement (
  area_improvement_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  area VARCHAR(255) NULL,
  observation TEXT NULL,
  PRIMARY KEY (area_improvement_id),
  INDEX idx_eval_areas_improvement_evaluation (evaluation_id),
  CONSTRAINT fk_eval_areas_improvement_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 6. Nested List Table: improvement_supporting_metrics
--    (from `evaluation.areas_for_improvement[].supporting_metrics[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS improvement_supporting_metrics (
  supporting_metric_id VARCHAR(36) NOT NULL,
  area_improvement_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  metric_name VARCHAR(255) NOT NULL,
  PRIMARY KEY (supporting_metric_id),
  INDEX idx_impr_supp_metrics_area (area_improvement_id),
  INDEX idx_impr_supp_metrics_evaluation (evaluation_id),
  CONSTRAINT fk_impr_supp_metrics_area
    FOREIGN KEY (area_improvement_id) REFERENCES evaluation_areas_for_improvement (area_improvement_id)
    ON DELETE CASCADE,
  CONSTRAINT fk_impr_supp_metrics_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 7. List Table: evaluation_metric_analyses (from `evaluation.metric_analysis[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_metric_analyses (
  metric_analysis_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  metric VARCHAR(255) NULL,
  observed_value TEXT NULL,
  evaluation_bracket TEXT NULL,
  interpretation TEXT NULL,
  PRIMARY KEY (metric_analysis_id),
  INDEX idx_eval_metric_analyses_evaluation (evaluation_id),
  CONSTRAINT fk_eval_metric_analyses_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 8. List Table: evaluation_limitations (from `evaluation.limitations[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_limitations (
  limitation_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  limitation TEXT NOT NULL,
  PRIMARY KEY (limitation_id),
  INDEX idx_eval_limitations_evaluation (evaluation_id),
  CONSTRAINT fk_eval_limitations_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 9. List Table: evaluation_resolutions (from `resolution[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_resolutions (
  resolution_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  target_area VARCHAR(255) NULL,
  recommendation TEXT NULL,
  objective TEXT NULL,
  rationale TEXT NULL,
  priority VARCHAR(32) NULL,
  PRIMARY KEY (resolution_id),
  INDEX idx_eval_resolutions_evaluation (evaluation_id),
  CONSTRAINT fk_eval_resolutions_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 10. 1:1 Child Table: evaluation_reasons (from `reason`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS evaluation_reasons (
  reason_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  assessment_basis TEXT NULL,
  inference_explanation TEXT NULL,
  age_and_developmental_consideration TEXT NULL,
  scientific_basis TEXT NULL,
  confidence_limitation TEXT NULL,
  PRIMARY KEY (reason_id),
  UNIQUE KEY uq_eval_reasons_evaluation (evaluation_id),
  CONSTRAINT fk_eval_reasons_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

-- ----------------------------------------------------------------------------
-- 11. List Table: reason_alternative_explanations
--     (from `reason.alternative_explanations[]`)
-- ----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS reason_alternative_explanations (
  alternative_explanation_id VARCHAR(36) NOT NULL,
  reason_id VARCHAR(36) NOT NULL,
  evaluation_id VARCHAR(36) NOT NULL,
  user_id VARCHAR(128) NOT NULL,
  game_id VARCHAR(128) NOT NULL,
  created_at DATETIME(6) NOT NULL,
  explanation TEXT NOT NULL,
  PRIMARY KEY (alternative_explanation_id),
  INDEX idx_reason_alt_expl_reason (reason_id),
  INDEX idx_reason_alt_expl_evaluation (evaluation_id),
  CONSTRAINT fk_reason_alt_expl_reason
    FOREIGN KEY (reason_id) REFERENCES evaluation_reasons (reason_id)
    ON DELETE CASCADE,
  CONSTRAINT fk_reason_alt_expl_evaluation
    FOREIGN KEY (evaluation_id) REFERENCES evaluations (evaluation_id)
    ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
