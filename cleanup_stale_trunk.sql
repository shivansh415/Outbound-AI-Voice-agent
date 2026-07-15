-- ═══════════════════════════════════════════════════════════════════════
-- Run this ONCE in Supabase → SQL Editor.
-- Removes any old/stale OUTBOUND_TRUNK_ID and writes the correct one
-- that matches the trunk actually created in your LiveKit dashboard.
-- ═══════════════════════════════════════════════════════════════════════

-- 1. Wipe any old trunk row.
DELETE FROM settings WHERE key = 'OUTBOUND_TRUNK_ID';

-- 2. Insert the current LiveKit trunk ID.
--    Replace <OUTBOUND_TRUNK_ID> with your actual ST_... ID from the
--    LiveKit dashboard (Telephony → SIP Trunks). Never commit the real ID
--    with real credentials attached to a public repo.
INSERT INTO settings (key, value, updated_at)
VALUES ('OUTBOUND_TRUNK_ID', '<OUTBOUND_TRUNK_ID>', NOW()::text);

-- 3. Verify — should return exactly one row with your trunk ID
SELECT key, value FROM settings WHERE key = 'OUTBOUND_TRUNK_ID';
