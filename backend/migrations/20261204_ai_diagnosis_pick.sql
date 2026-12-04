-- AI 诊断：新增结构化提取组合字段（2026-12-04）
ALTER TABLE ai_diagnoses ADD COLUMN IF NOT EXISTS pick VARCHAR(32);
