-- ═══════════════════════════════════════════════════════════════════════
-- OutboundAI — Sync Supabase settings with your .env
-- Run this ONCE in Supabase → SQL Editor → New query → Run
--
-- IMPORTANT: Replace every <PLACEHOLDER> below with the matching value
-- from YOUR .env file before running. NEVER commit real secrets here —
-- this file is version-controlled and may be public.
-- ═══════════════════════════════════════════════════════════════════════

-- Step 1: Wipe everything stale
DELETE FROM settings;

-- Step 2: Insert all values exactly matching your .env
-- NOTE: OUTBOUND_TRUNK_ID must be the LiveKit ST_ ID (not the Vobiz UUID).
--       LiveKit's create_sip_participant looks up trunks by its own ST_ ID.
--       The Vobiz UUID is just Vobiz's internal reference — LiveKit doesn't know it.
INSERT INTO settings (key, value, updated_at) VALUES

  -- LiveKit
  ('LIVEKIT_URL',              '<LIVEKIT_URL>',              NOW()::text),
  ('LIVEKIT_API_KEY',          '<LIVEKIT_API_KEY>',          NOW()::text),
  ('LIVEKIT_API_SECRET',       '<LIVEKIT_API_SECRET>',       NOW()::text),

  -- Gemini Live
  ('GOOGLE_API_KEY',           '<GOOGLE_API_KEY>',           NOW()::text),
  ('GEMINI_MODEL',             'gemini-2.5-flash-native-audio-preview-12-2025', NOW()::text),
  ('GEMINI_TTS_VOICE',         'Fenrir',                     NOW()::text),
  ('USE_GEMINI_REALTIME',      'true',                       NOW()::text),

  -- Vobiz SIP
  -- OUTBOUND_TRUNK_ID = LiveKit's ST_ identifier for this trunk (shown in LiveKit dashboard)
  -- This is what create_sip_participant uses to look up which SIP provider to call through
  ('VOBIZ_SIP_DOMAIN',         '<VOBIZ_SIP_DOMAIN>',         NOW()::text),
  ('VOBIZ_USERNAME',           '<VOBIZ_USERNAME>',           NOW()::text),
  ('VOBIZ_PASSWORD',           '<VOBIZ_PASSWORD>',           NOW()::text),
  ('VOBIZ_OUTBOUND_NUMBER',    '<VOBIZ_OUTBOUND_NUMBER>',    NOW()::text),
  ('OUTBOUND_TRUNK_ID',        '<OUTBOUND_TRUNK_ID>',        NOW()::text),
  ('DEFAULT_TRANSFER_NUMBER',  '<DEFAULT_TRANSFER_NUMBER>',  NOW()::text),

  -- S3 recordings
  ('S3_ACCESS_KEY_ID',         '<S3_ACCESS_KEY_ID>',         NOW()::text),
  ('S3_SECRET_ACCESS_KEY',     '<S3_SECRET_ACCESS_KEY>',     NOW()::text),
  ('S3_ENDPOINT_URL',          '<S3_ENDPOINT_URL>',          NOW()::text),
  ('S3_REGION',                'ap-south-1',                 NOW()::text),
  ('S3_BUCKET',                'call-recordings',            NOW()::text),

  -- Cal.com timezone (key/ID left empty — not configured)
  ('CALCOM_TIMEZONE',          'Asia/Kolkata',               NOW()::text)

ON CONFLICT (key) DO UPDATE
  SET value      = EXCLUDED.value,
      updated_at = EXCLUDED.updated_at;

-- Step 3: Verify — must show 19 rows with your real values filled in
SELECT key, LEFT(value, 55) AS value FROM settings ORDER BY key;
