-- AI 诊断缓存表（2026-12-04）
-- 每场 × 模型 × 提示词版本 一条，避免重复调用 LLM 计费。
CREATE TABLE IF NOT EXISTS ai_diagnoses (
    id             SERIAL PRIMARY KEY,
    match_id       INTEGER NOT NULL REFERENCES matches(id),
    model          VARCHAR(100) NOT NULL,
    prompt_version VARCHAR(20)  NOT NULL DEFAULT 'v1',
    content        TEXT         NOT NULL,
    evidence_hash  VARCHAR(64),
    created_at     TIMESTAMP WITHOUT TIME ZONE DEFAULT now(),
    updated_at     TIMESTAMP WITHOUT TIME ZONE DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_ai_diagnoses_match_id ON ai_diagnoses (match_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_diag_match_model_pv
    ON ai_diagnoses (match_id, model, prompt_version);
