# dyxi_ingest BigQuery Entity Relationship Diagram

All 11 normalized BigQuery tables created by [sql/bigquery_create_tables.sql](../sql/bigquery_create_tables.sql) share `evaluation_id`, `user_id`, `game_id`, and `created_at` (`TIMESTAMP`, partitioned by `DATE(created_at)` and clustered by `user_id, game_id`). Every list field in the LLM evaluation JSON (including nested lists `evidence` and `supporting_metrics`) maps to its own table connected via `PRIMARY KEY` / `FOREIGN KEY` (`NOT ENFORCED`).

```mermaid
erDiagram
    evaluations {
        STRING evaluation_id PK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        BOOL is_deprecated
        STRING overall_assessment
        STRING age_consideration
        STRING learning_progress_status
        STRING learning_progress_observation
    }

    user_challenges {
        STRING challenge_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING challenge
        STRING category
        STRING associated_condition
        STRING confidence
    }

    challenge_evidence {
        STRING evidence_id PK
        STRING challenge_id FK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING metric
        STRING observed_result
        STRING interpretation
    }

    evaluation_strengths {
        STRING strength_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING area
        STRING observation
    }

    evaluation_areas_for_improvement {
        STRING area_improvement_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING area
        STRING observation
    }

    improvement_supporting_metrics {
        STRING supporting_metric_id PK
        STRING area_improvement_id FK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING metric_name
    }

    evaluation_metric_analyses {
        STRING metric_analysis_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING metric
        STRING observed_value
        STRING evaluation_bracket
        STRING interpretation
    }

    evaluation_limitations {
        STRING limitation_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING limitation
    }

    evaluation_resolutions {
        STRING resolution_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING target_area
        STRING recommendation
        STRING objective
        STRING rationale
        STRING priority
    }

    evaluation_reasons {
        STRING reason_id PK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING assessment_basis
        STRING inference_explanation
        STRING age_and_developmental_consideration
        STRING scientific_basis
        STRING confidence_limitation
    }

    reason_alternative_explanations {
        STRING alternative_explanation_id PK
        STRING reason_id FK
        STRING evaluation_id FK
        STRING user_id
        STRING game_id
        TIMESTAMP created_at
        STRING explanation
    }

    evaluations ||--o{ user_challenges : "has challenges"
    user_challenges ||--o{ challenge_evidence : "supported by evidence"
    evaluations ||--o{ challenge_evidence : "scoped to evaluation"
    evaluations ||--o{ evaluation_strengths : "identifies strengths"
    evaluations ||--o{ evaluation_areas_for_improvement : "flags improvement areas"
    evaluation_areas_for_improvement ||--o{ improvement_supporting_metrics : "backed by metrics"
    evaluations ||--o{ improvement_supporting_metrics : "scoped to evaluation"
    evaluations ||--o{ evaluation_metric_analyses : "analyses metrics"
    evaluations ||--o{ evaluation_limitations : "notes limitations"
    evaluations ||--o{ evaluation_resolutions : "proposes resolutions"
    evaluations ||--|| evaluation_reasons : "explained by reason"
    evaluation_reasons ||--o{ reason_alternative_explanations : "considers alternatives"
    evaluations ||--o{ reason_alternative_explanations : "scoped to evaluation"
```

## JSON Field-to-Table Mapping

| JSON Path | BigQuery Table | Cardinality | Parent Foreign Key(s) |
| --- | --- | --- | --- |
| Root + `evaluation` + `evaluation.learning_progress` | `evaluations` | 1 per run | — (Root PK `evaluation_id`) |
| `user_challenge[]` | `user_challenges` | 0..N | `evaluation_id -> evaluations` |
| `user_challenge[].evidence[]` | `challenge_evidence` | 0..N per challenge | `challenge_id -> user_challenges`, `evaluation_id -> evaluations` |
| `evaluation.strengths[]` | `evaluation_strengths` | 0..N | `evaluation_id -> evaluations` |
| `evaluation.areas_for_improvement[]` | `evaluation_areas_for_improvement` | 0..N | `evaluation_id -> evaluations` |
| `evaluation.areas_for_improvement[].supporting_metrics[]` | `improvement_supporting_metrics` | 0..N per area | `area_improvement_id -> evaluation_areas_for_improvement`, `evaluation_id -> evaluations` |
| `evaluation.metric_analysis[]` | `evaluation_metric_analyses` | 0..N | `evaluation_id -> evaluations` |
| `evaluation.limitations[]` | `evaluation_limitations` | 0..N | `evaluation_id -> evaluations` |
| `resolution[]` | `evaluation_resolutions` | 0..N | `evaluation_id -> evaluations` |
| `reason` | `evaluation_reasons` | 1:1 | `evaluation_id -> evaluations` |
| `reason.alternative_explanations[]` | `reason_alternative_explanations` | 0..N per reason | `reason_id -> evaluation_reasons`, `evaluation_id -> evaluations` |
