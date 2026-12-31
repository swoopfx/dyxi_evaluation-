# Evaluation Output Specification (`dyxi_ingest`)

This document explains the **expected JSON output** produced by the Dyxi Learner AI Learning Assessment and Curriculum Evaluation Engine (`dyxi_ingest`), defines every key and nested field, explains **what each section is designed to do**, and maps each field to its API envelopes and PostgreSQL/MySQL storage tables.

---

## 1. Purpose of the Evaluation Output

The evaluation JSON is an **evidence-grounded, age-sensitive educational assessment** generated from:
1. **`information/` documents** (game purpose, targeted cognitive functions, pedagogical & neuroplasticity foundation)
2. **`evaluation/` documents** (authoritative metric definitions, formulas, and age-specific evaluation brackets)
3. **`game_payload`** (the child's observed gameplay interaction metrics and optional context)

Its job is to give educators, caregivers, curriculum designers, and adaptive game engines a **structured, transparent, and actionable breakdown** of:
- **What potential learning challenges were observed** (`user_challenge`)
- **How the child performed overall and per metric** (`evaluation`)
- **What concrete next learning interventions should be taken** (`resolution`)
- **Why the engine reached those conclusions, including alternative explanations and caveats** (`reason`)

> **Non-Diagnostic Guardrail:** The evaluation output represents **educational observations only**—never a medical or clinical diagnosis (e.g., of Dyslexia, ADHD, Dyscalculia, or Dysgraphia).

---

## 2. Where the Evaluation Output Appears in the API

The core 4-key evaluation JSON appears in two places:

| Endpoint | Wrapper Model | Where the Evaluation JSON Lives |
| --- | --- | --- |
| `POST /evaluate` | `EvaluationResponse` ([src/web/main.py](../src/web/main.py)) | `evaluation_result` (single object) |
| `GET /read/{user_id}` & `GET /read/{user_id}/{game_id}` | `EvaluationsReadResponse` ([src/web/main.py](../src/web/main.py)) | `evaluations[]` (array of active, `is_deprecated = false` objects) |

### 2.1 `POST /evaluate` Response Envelope (`EvaluationResponse`)

| Key | Type | Description & Purpose |
| --- | --- | --- |
| `evaluation_id` | `string \| null` | Unique UUID generated for this evaluation run when stored in the database (primary key in `evaluations`). `null` if database persistence is disabled. |
| `created_at` | `string \| null` | ISO-8601 UTC timestamp recording when the evaluation was persisted. |
| `user_id` | `string` | Identifier of the child/learner evaluated. |
| `game_id` | `string` | Game version/instance identifier stored in the database (defaults to `game_name` if not explicitly supplied). |
| `game_name` | `string` | GCS folder name whose `information/` and `evaluation/` documents were used as context. |
| `files_processed` | `string[]` | Relative paths of every file extracted from GCS (e.g., `["information/purpose.pdf", "evaluation/rubric.docx"]`) for auditability. |
| `context_truncated` | `boolean` | `true` if the configured context character/byte ceiling truncated any input document; `false` when full unchunked context was used. |
| `stored_in_database` | `boolean` | `true` if the evaluation was decomposed and written atomically across the 11 normalized PostgreSQL/MySQL tables. |
| `db_inserted_counts` | `object \| null` | Map of table name -> number of rows inserted for this evaluation run. |
| `evaluation_result` | `object` | **The core 4-key evaluation JSON** (`user_challenge`, `evaluation`, `resolution`, `reason`) defined in Sections 3–7 below. |

### 2.2 `GET /read/{user_id}` & `GET /read/{user_id}/{game_id}` Envelope (`EvaluationsReadResponse`)

| Key | Type | Description & Purpose |
| --- | --- | --- |
| `user_id` | `string` | The queried learner identifier. |
| `game_id` | `string \| null` | The queried game identifier (`null` on `GET /read/{user_id}`). |
| `count` | `integer` | Number of active (`is_deprecated = false`) evaluation records returned on this page. |
| `limit` | `integer` | Page size applied (`1`–`200`, default `50`). |
| `offset` | `integer` | Pagination offset applied (default `0`). |
| `evaluations` | `EvaluationDocument[]` | Array of reassembled **core 4-key evaluation JSON** objects ordered newest first. |

---

## 3. Complete Canonical Evaluation JSON Example

Every evaluation object conforms to **four mandatory top-level keys**: `user_challenge`, `evaluation`, `resolution`, and `reason`.

```json
{
  "user_challenge": [
    {
      "challenge": "Difficulty maintaining sustained attention",
      "category": "Executive Function",
      "associated_condition": "ADHD",
      "evidence": [
        {
          "metric": "task_completion_consistency",
          "observed_result": "Variable performance across similar tasks",
          "interpretation": "Performance consistency is below the documented age-specific expectation"
        },
        {
          "metric": "task_abandonment",
          "observed_result": "Frequent incomplete tasks",
          "interpretation": "May indicate difficulty sustaining engagement"
        }
      ],
      "confidence": "MODERATE"
    }
  ],
  "evaluation": {
    "overall_assessment": "The child demonstrates developing pattern recognition skills but inconsistent task engagement.",
    "age_consideration": "Performance interpreted against the supplied age-specific evaluation brackets.",
    "strengths": [
      {
        "area": "Pattern recognition",
        "observation": "Consistently identifies familiar patterns."
      }
    ],
    "areas_for_improvement": [
      {
        "area": "Sustained attention",
        "observation": "Inconsistent completion of similar tasks.",
        "supporting_metrics": [
          "task_completion_consistency",
          "task_abandonment"
        ]
      }
    ],
    "metric_analysis": [
      {
        "metric": "task_completion_consistency",
        "observed_value": "0.58",
        "evaluation_bracket": "Age 8 Expected: >= 0.75 (Developing: 0.55 - 0.74)",
        "interpretation": "Consistency falls in the developing range and shows drop-offs across repeated trials."
      }
    ],
    "learning_progress": {
      "status": "INSUFFICIENT_DATA",
      "observation": "Previous comparable sessions were not provided."
    },
    "limitations": [
      "Game interaction metrics alone cannot establish ADHD."
    ]
  },
  "resolution": [
    {
      "target_area": "Sustained attention",
      "recommendation": "Introduce short, progressively longer attention-based activities.",
      "objective": "Improve task persistence and sustained engagement.",
      "rationale": "The observed task completion variability suggests an opportunity to strengthen sustained attention.",
      "priority": "HIGH"
    }
  ],
  "reason": {
    "assessment_basis": "The assessment is based on the game's educational objectives, supplied evaluation criteria, and observed gameplay metrics.",
    "inference_explanation": "The combination of variable task completion and inconsistent performance supports a possible difficulty with sustained engagement.",
    "alternative_explanations": [
      "Unfamiliarity with the game",
      "Task difficulty",
      "Environmental distractions"
    ],
    "age_and_developmental_consideration": "The interpretation follows the supplied age-specific evaluation criteria.",
    "scientific_basis": "Relevant educational and scientific references from the retrieved game documentation.",
    "confidence_limitation": "The findings represent educational observations and not a clinical diagnosis."
  }
}
```

---

## 4. Detailed Key-by-Key Definition

### 4.1 Top-Level Keys Overview

| Top-Level Key | Type | Role in the Assessment |
| --- | --- | --- |
| `user_challenge` | `array<object>` | Flags **evidence-backed potential learning difficulties** and possible neurodevelopmental associations. Returns `[]` when no difficulty is supported by the data. |
| `evaluation` | `object` | Provides the **holistic performance report**: summary, age framing, strengths, improvement areas, per-metric bracket analysis, longitudinal progress, and limitations. |
| `resolution` | `array<object>` | Supplies **prioritized, actionable learning interventions** tied directly to the observed evidence and game objectives. |
| `reason` | `object` | Documents the **transparent reasoning chain**: evidence basis, multi-metric inference logic, alternative explanations, developmental context, scientific grounding, and non-diagnostic boundaries. |

---

### 4.2 Section 1: `user_challenge` (`array<UserChallengeItem>`)

**What it is meant to do:**
Identifies potential cognitive, educational, or behavioural learning difficulties that are **explicitly supported by observed metrics** (or external evaluation parameters). Strengths or unaffected areas must **not** appear here—if the child shows no evidence-backed challenges, this array is intentionally empty (`[]`).

| Key | Type | Required / Nullable | Definition & Purpose |
| --- | --- | --- | --- |
| `challenge` | `string \| null` | Nullable | Clear, concise name of the identified potential learning challenge (e.g., `"Difficulty maintaining sustained attention"`). |
| `category` | `string \| null` | Nullable | Broader cognitive, educational, or behavioural learning dimension (e.g., `"Executive Function"`, `"Phonological Processing"`, `"Numerical Reasoning"`, `"Visual-Motor Integration"`). |
| `associated_condition` | `string \| null` | Nullable | Optional neurodevelopmental domain associated with the observed pattern (`"Dyslexia"`, `"ADHD"`, `"Dyscalculia"`, `"Dysgraphia"`), or **`null`** when no specific association is established. Represents a possible educational association—**never a diagnosis**. |
| `evidence` | `array<EvidenceItem>` | Default `[]` | Concrete metric observations justifying why this challenge was flagged. Every challenge must trace back to observable evidence. |
| `evidence[].metric` | `string \| null` | Nullable | Exact name of the gameplay metric supporting the inference (e.g., `"task_completion_consistency"`). |
| `evidence[].observed_result` | `string \| null` | Nullable | Summary or value of what was observed in the child's session for this metric. |
| `evidence[].interpretation` | `string \| null` | Nullable | Explanation connecting the observed metric result (against the game's evaluation document) to the flagged challenge. |
| `confidence` | `string \| null` | Nullable | Strength of the supporting evidence. One of the four controlled levels below. |

#### Allowed `confidence` Classifications

| Value | Meaning |
| --- | --- |
| `HIGH` | Multiple relevant, consistent metrics support the inference and clearly fall into difficulty thresholds defined by the game's evaluation document. |
| `MODERATE` | Relevant evidence supports the inference, but alternative explanations or incomplete context limit certainty. |
| `LOW` | Plausible hypothesis based on limited, indirect, or inconsistent evidence. |
| `INSUFFICIENT` | Inadequate data to establish a meaningful inference. |

---

### 4.3 Section 2: `evaluation` (`EvaluationSection`)

**What it is meant to do:**
Delivers a balanced, age-calibrated picture of the child's session—capturing both what the child did well (`strengths`) and where they struggled (`areas_for_improvement`), grounding every claim in exact metric brackets (`metric_analysis`), tracking longitudinal growth (`learning_progress`), and stating caveats (`limitations`).

| Key | Type | Required / Nullable | Definition & Purpose |
| --- | --- | --- | --- |
| `overall_assessment` | `string \| null` | Nullable | High-level narrative summarizing the child's performance within the game's intended educational scope. |
| `age_consideration` | `string \| null` | Nullable | Explains how the child's age and the game document's age-specific brackets (2–4, 5–7, 8–10, 11–12 years) shaped the interpretation—or notes if age data/brackets were limited. |
| `strengths` | `array<StrengthItem>` | Default `[]` | Demonstrated cognitive, academic, or behavioural competencies observed during gameplay. |
| `strengths[].area` | `string \| null` | Nullable | Name of the cognitive or learning skill where the child performed well (e.g., `"Pattern recognition"`). |
| `strengths[].observation` | `string \| null` | Nullable | Evidence-based description of how that strength appeared in the gameplay session. |
| `areas_for_improvement` | `array<AreaForImprovementItem>` | Default `[]` | Specific skills or behaviours that would benefit from targeted practice or scaffolding. |
| `areas_for_improvement[].area` | `string \| null` | Nullable | Cognitive or behavioural domain needing support (e.g., `"Sustained attention"`). |
| `areas_for_improvement[].observation` | `string \| null` | Nullable | Concrete observation explaining what difficulty occurred. |
| `areas_for_improvement[].supporting_metrics` | `string[]` | Default `[]` | List of metric names from the session that corroborate this improvement area. |
| `metric_analysis` | `array<MetricAnalysisItem>` | Default `[]` | Detailed per-metric breakdown applying the authoritative formulas and brackets from the game's `evaluation/` documents. |
| `metric_analysis[].metric` | `string \| null` | Nullable | Name of the analysed gameplay metric. |
| `metric_analysis[].observed_value` | `string \| null` | Nullable | Observed value from the session (normalized to string for uniform storage across numbers, percentages, ratios, or labels). |
| `metric_analysis[].evaluation_bracket` | `string \| null` | Nullable | The exact age-specific evaluation bracket or expected range from the retrieved `evaluation/` document applied to this metric. |
| `metric_analysis[].interpretation` | `string \| null` | Nullable | Detailed educational interpretation of what this metric value means in context. |
| `learning_progress` | `LearningProgressItem` | Object | Longitudinal progress assessment comparing this session against `previous_evaluation` (when supplied). |
| `learning_progress.status` | `string \| null` | Nullable | Trajectory label summarizing change over time (e.g., `"IMPROVING"`, `"STABLE"`, `"INCONSISTENT"`, `"REGRESSING"`, or `"INSUFFICIENT_DATA"` when no prior comparable sessions exist). |
| `learning_progress.observation` | `string \| null` | Nullable | Narrative explaining the progression, retention, or why historical comparison could not be made. |
| `limitations` | `string[]` | Default `[]` | Explicit caveats affecting assessment certainty (e.g., single-session scope, missing age/history, non-diagnostic boundaries, or metrics outside the game's measurement scope). |

---

### 4.4 Section 3: `resolution` (`array<ResolutionItem>`)

**What it is meant to do:**
Translates the evaluation findings into **practical, age-appropriate, prioritized next steps** for educators, caregivers, or adaptive game progression engines (e.g., repeating a level at adjusted difficulty, scaffolding foundational skills, introducing shorter focused activities, monitoring across sessions, or recommending further educational assessment).

| Key | Type | Required / Nullable | Definition & Purpose |
| --- | --- | --- | --- |
| `target_area` | `string \| null` | Nullable | The cognitive skill or learning function the intervention aims to strengthen. |
| `recommendation` | `string \| null` | Nullable | Concrete educational activity, instructional adjustment, or gameplay progression step proposed. |
| `objective` | `string \| null` | Nullable | Measurable or observable learning outcome expected from applying the recommendation. |
| `rationale` | `string \| null` | Nullable | Evidence-based justification linking this intervention back to the child's observed metrics and challenges. |
| `priority` | `string \| null` | Nullable | Relative urgency for educators or adaptive systems: **`HIGH`**, **`MEDIUM`**, or **`LOW`**. |

---

### 4.5 Section 4: `reason` (`ReasonSection`)

**What it is meant to do:**
Provides **explainable AI (XAI) auditability and scientific accountability**. Rather than acting as a black box, `reason` explains *how* the retrieved documentation and gameplay metrics combined to produce the output, explicitly lists non-deficit alternative explanations, cites the scientific basis from the game docs, and reinforces non-diagnostic limits.

| Key | Type | Required / Nullable | Definition & Purpose |
| --- | --- | --- | --- |
| `assessment_basis` | `string \| null` | Nullable | Summarizes the primary inputs and criteria that anchored the assessment (game objectives, evaluation document brackets, gameplay metrics, and any external parameters). |
| `inference_explanation` | `string \| null` | Nullable | Explains the multi-metric correlation logic—how combinations of metrics supported the selected challenges and resolutions. |
| `alternative_explanations` | `string[]` | Default `[]` | Plausible non-neurodevelopmental or contextual reasons that could also explain the observed metrics (e.g., game unfamiliarity, fatigue, task difficulty, environmental distractions, device/UI friction). |
| `age_and_developmental_consideration` | `string \| null` | Nullable | Explains how developmental expectations for the child's age influenced conclusions and avoided misclassifying age-typical behaviour as a deficit. |
| `scientific_basis` | `string \| null` | Nullable | Educational theories, cognitive frameworks, or neuroplasticity references drawn strictly from the retrieved `information/` and `evaluation/` game documents (never fabricated). |
| `confidence_limitation` | `string \| null` | Nullable | Explicit statement clarifying the boundaries of inference—specifically that gameplay findings are educational observations and **not** a clinical diagnosis, and that a single session does not prove a persistent learning difficulty or neuroplastic brain change. |

---

## 5. Mapping to Normalized Relational Database Tables (PostgreSQL & MySQL)

When `DB_ENABLED=true`, [src/dyxi_ingest/database_store.py](../src/dyxi_ingest/database_store.py) decomposes the 4-key evaluation JSON into **11 normalized PostgreSQL/MySQL tables** inside a single ACID transaction (every list and nested list gets its own table linked by enforced `FOREIGN KEY ... ON DELETE CASCADE` constraints, with `user_id`, `game_id`, and `created_at` on every table). On `GET /read/...`, parameterized SQLAlchemy Core queries (filtering `evaluations.is_deprecated = FALSE`) reconstruct the exact 4-key JSON structure.

| JSON Path | Database Table | Cardinality |
| --- | --- | --- |
| `evaluation` scalar fields (`overall_assessment`, `age_consideration`, `learning_progress.*`) | `evaluations` *(root table, includes `is_deprecated`)* | `1` per run |
| `user_challenge[]` | `user_challenges` | `0..N` per evaluation |
| `user_challenge[].evidence[]` | `challenge_evidence` | `0..N` per challenge |
| `evaluation.strengths[]` | `evaluation_strengths` | `0..N` per evaluation |
| `evaluation.areas_for_improvement[]` | `evaluation_areas_for_improvement` | `0..N` per evaluation |
| `evaluation.areas_for_improvement[].supporting_metrics[]` | `improvement_supporting_metrics` | `0..N` per improvement area |
| `evaluation.metric_analysis[]` | `evaluation_metric_analyses` | `0..N` per evaluation |
| `evaluation.limitations[]` | `evaluation_limitations` | `0..N` per evaluation |
| `resolution[]` | `evaluation_resolutions` | `0..N` per evaluation |
| `reason` scalar fields | `evaluation_reasons` *(1:1 `UNIQUE(evaluation_id)`)* | `1:1` per evaluation |
| `reason.alternative_explanations[]` | `reason_alternative_explanations` | `0..N` per reason |

For full column definitions and foreign-key relationships, see [docs/database_erd.md](database_erd.md), [sql/postgresql_create_tables.sql](../sql/postgresql_create_tables.sql), and [sql/mysql_create_tables.sql](../sql/mysql_create_tables.sql).

---

## 6. Validation, Flexibility & Consumer Guidelines

### 6.1 Built-In Output Validation & Normalization
1. **Strict top-level verification** ([src/web/security.py](../src/web/security.py) `parse_and_validate_llm_json`):
   - Strips accidental Markdown code fences around the LLM output.
   - Normalizes minor plural aliases (e.g., `user_challenges` -> `user_challenge`, `resolutions` -> `resolution`, `reasoning` -> `reason`).
   - Rejects malformed JSON or responses missing any of the 4 mandatory keys (`HTTP 502`).
2. **Canonical shape enforcement** ([src/dyxi_ingest/database_store.py](../src/dyxi_ingest/database_store.py) `_canonicalize_evaluation_document`):
   - Safely coerces scalar/dict variations into arrays where lists are expected.
   - Normalizes string literals like `"null"` / `"N/A"` in `associated_condition` to JSON `null`.
   - Ensures every read response matches `EvaluationDocument` identically regardless of minor LLM formatting drift.

### 6.2 Recommended Consumption Patterns for Downstream Apps
- **Educator / Parent Dashboards**:
  - Display `evaluation.overall_assessment` and `evaluation.strengths` first to keep reporting balanced and strengths-based.
  - Render `user_challenge` items alongside their `confidence` badge and `evidence[]` trail, and always surface `reason.confidence_limitation` and `reason.alternative_explanations` to prevent diagnostic misinterpretation.
  - Sort `resolution` cards by `priority` (`HIGH` -> `MEDIUM` -> `LOW`).
- **Adaptive Game Engines**:
  - Use `evaluation.metric_analysis` and `resolution` (`target_area`, `priority`) to adjust next-session difficulty or recommend targeted mini-games.
  - Treat `learning_progress.status == "INSUFFICIENT_DATA"` as a baseline session rather than a lack of progress.
- **Data Integrity Rules to Expect**:
  - `user_challenge` may legitimately be `[]` (no challenges detected or insufficient evidence).
  - Missing gameplay metrics are never treated as zero scores.
  - Individual fields can be `null` or empty arrays (`[]`) when the source session lacks evidence for that dimension.
