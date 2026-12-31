# Relational Database Entity Relationship Diagram (PostgreSQL & MySQL)

This schema normalizes every evaluation JSON returned by the LLM into **11 relational tables** with enforced `PRIMARY KEY`, `FOREIGN KEY (... ON DELETE CASCADE)`, and composite B-Tree indexes.

- **PostgreSQL DDL:** [sql/postgresql_create_tables.sql](../sql/postgresql_create_tables.sql)
- **MySQL 8+ DDL:** [sql/mysql_create_tables.sql](../sql/mysql_create_tables.sql)
- **SQLAlchemy Core Store:** [src/dyxi_ingest/database_store.py](../src/dyxi_ingest/database_store.py)
- **Automated Schema Script:** [scripts/create_db_tables.py](../scripts/create_db_tables.py)

```mermaid
erDiagram
    evaluations ||--o{ user_challenges : "has (evaluation_id)"
    user_challenges ||--o{ challenge_evidence : "supported by (challenge_id)"
    evaluations ||--o{ challenge_evidence : "root ref (evaluation_id)"
    evaluations ||--o{ evaluation_strengths : "has (evaluation_id)"
    evaluations ||--o{ evaluation_areas_for_improvement : "has (evaluation_id)"
    evaluation_areas_for_improvement ||--o{ improvement_supporting_metrics : "backed by (area_improvement_id)"
    evaluations ||--o{ improvement_supporting_metrics : "root ref (evaluation_id)"
    evaluations ||--o{ evaluation_metric_analyses : "has (evaluation_id)"
    evaluations ||--o{ evaluation_limitations : "has (evaluation_id)"
    evaluations ||--o{ evaluation_resolutions : "has (evaluation_id)"
    evaluations ||--|| evaluation_reasons : "explained by 1:1 (evaluation_id)"
    evaluation_reasons ||--o{ reason_alternative_explanations : "considers (reason_id)"
    evaluations ||--o{ reason_alternative_explanations : "root ref (evaluation_id)"

    evaluations {
        varchar evaluation_id PK
        varchar user_id
        varchar game_id
        timestamp created_at
        boolean is_deprecated
        text overall_assessment
        text age_consideration
        varchar learning_progress_status
        text learning_progress_observation
    }

    user_challenges {
        varchar challenge_id PK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        text challenge
        varchar category
        varchar associated_condition
        varchar confidence
    }

    challenge_evidence {
        varchar evidence_id PK
        varchar challenge_id FK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        varchar metric
        text observed_result
        text interpretation
    }

    evaluation_strengths {
        varchar strength_id PK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        varchar area
        text observation
    }

    evaluation_areas_for_improvement {
        varchar area_improvement_id PK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        varchar area
        text observation
    }

    improvement_supporting_metrics {
        varchar supporting_metric_id PK
        varchar area_improvement_id FK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        varchar metric_name
    }

    evaluation_metric_analyses {
        varchar metric_analysis_id PK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        varchar metric
        text observed_value
        text evaluation_bracket
        text interpretation
    }

    evaluation_limitations {
        varchar limitation_id PK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        text limitation
    }

    evaluation_resolutions {
        varchar resolution_id PK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        varchar target_area
        text recommendation
        text objective
        text rationale
        varchar priority
    }

    evaluation_reasons {
        varchar reason_id PK
        varchar evaluation_id FK "UNIQUE"
        varchar user_id
        varchar game_id
        timestamp created_at
        text assessment_basis
        text inference_explanation
        text age_and_developmental_consideration
        text scientific_basis
        text confidence_limitation
    }

    reason_alternative_explanations {
        varchar alternative_explanation_id PK
        varchar reason_id FK
        varchar evaluation_id FK
        varchar user_id
        varchar game_id
        timestamp created_at
        text explanation
    }
```

## Key Design Highlights
- **Enforced Referential Integrity**: Real `FOREIGN KEY ... ON DELETE CASCADE` constraints across both PostgreSQL and MySQL (InnoDB).
- **ACID Multi-Table Writes**: Every evaluation insert across all 11 tables runs inside a single database transaction—no partial writes on error.
- **Soft-Deprecation Lifecycle**: `evaluations.is_deprecated` defaults to `FALSE` (`0` in MySQL). Read queries always filter `is_deprecated = FALSE`, and `PATCH /deprecate/{user_id}` atomically flips active rows to `TRUE`.
- **Composite Indexing**: Indexed on `(user_id, is_deprecated, created_at)` and `(user_id, game_id, is_deprecated, created_at)` plus foreign-key indexes on every child table for low-latency joins.
