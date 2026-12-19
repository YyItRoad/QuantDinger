
-- 同次开仓只保留一次最终判定。持仓、凭证删除后仍能独立还原当时的身份与依据。
CREATE TABLE IF NOT EXISTS qd_discipline_checks (
    id BIGSERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES qd_users(id) ON DELETE CASCADE,
    credential_id INTEGER NOT NULL,
    exchange_id VARCHAR(40) NOT NULL,
    environment VARCHAR(16) NOT NULL,
    market_type VARCHAR(20) NOT NULL,
    inst_id VARCHAR(80) NOT NULL,
    side VARCHAR(10) NOT NULL CHECK (side IN ('long','short')),
    opening_order_id VARCHAR(160) NOT NULL,
    opening_fill_id VARCHAR(160) NOT NULL CHECK (opening_fill_id <> ''),
    opening_source VARCHAR(32) NOT NULL,
    submitted_at TIMESTAMPTZ,
    opened_at TIMESTAMPTZ NOT NULL,
    plan_id UUID,
    plan_version_id UUID,
    status VARCHAR(16) NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','passed','violated','exempt')),
    reason VARCHAR(100) NOT NULL,
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    checked_at TIMESTAMPTZ,
    UNIQUE (user_id, credential_id, exchange_id, environment, market_type, inst_id, side, opening_fill_id),
    CHECK ((status='pending') = (checked_at IS NULL)),
    CHECK (status <> 'passed' OR (plan_id IS NOT NULL AND plan_version_id IS NOT NULL)),
    CHECK (status <> 'exempt' OR opening_source='grid')
);
