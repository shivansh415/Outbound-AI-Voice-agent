"""LiveKit worker — Gemini Live voice AI entrypoint for outbound calls."""

import asyncio
import json
import logging
import os
import ssl
from typing import Optional

import certifi
from dotenv import load_dotenv

# Patch SSL before any network import
_orig_ssl = ssl.create_default_context


def _certifi_ssl(purpose=ssl.Purpose.SERVER_AUTH, **kwargs):
    if not kwargs.get("cafile") and not kwargs.get("capath") and not kwargs.get("cadata"):
        kwargs["cafile"] = certifi.where()
    return _orig_ssl(purpose, **kwargs)


ssl.create_default_context = _certifi_ssl

from livekit import agents, api, rtc
from livekit.agents import Agent, AgentSession, RoomInputOptions

try:
    from livekit.agents import RoomOptions as _RoomOptions  # noqa: F401
    _HAS_ROOM_OPTIONS = True
except ImportError:
    _HAS_ROOM_OPTIONS = False

from livekit.plugins import noise_cancellation, silero

from db import get_enabled_tools, get_setting, init_db, log_error
from prompts import build_prompt
from tools import AppointmentTools

load_dotenv(".env")
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("outbound-agent")

SIP_DOMAIN = os.getenv("VOBIZ_SIP_DOMAIN", "")


async def _log(level: str, msg: str, detail: str = "") -> None:
    if level == "info":
        logger.info(msg)
    elif level == "warning":
        logger.warning(msg)
    else:
        logger.error(msg)
    try:
        await log_error("agent", msg, detail, level)
    except Exception:
        pass


def load_db_settings_to_env() -> None:
    """Load Supabase settings table into os.environ before worker starts."""
    url = os.getenv("SUPABASE_URL", "")
    key = os.getenv("SUPABASE_SERVICE_KEY", "")
    if not url or not key:
        return
    try:
        from supabase import create_client
        client = create_client(url, key)
        result = client.table("settings").select("key, value").execute()
        for row in (result.data or []):
            if row.get("value"):
                os.environ[row["key"]] = row["value"]
    except Exception as exc:
        logger.warning("Could not load settings from Supabase: %s", exc)


# ── Import Google plugin paths ───────────────────────────────────────────────
_google_realtime = None
_google_beta_realtime = None
_google_llm = None
_google_tts = None

try:
    from livekit.plugins import google as _gp
    try:
        _google_realtime = _gp.realtime.RealtimeModel
        logger.info("Loaded google.realtime.RealtimeModel (stable path)")
    except AttributeError:
        pass
    try:
        _google_beta_realtime = _gp.beta.realtime.RealtimeModel
        logger.info("Loaded google.beta.realtime.RealtimeModel (beta path)")
    except AttributeError:
        pass
    try:
        _google_llm = _gp.LLM
        _google_tts = _gp.TTS
    except AttributeError:
        pass
except ImportError:
    logger.warning("livekit-plugins-google not installed")

_deepgram_stt = None
try:
    from livekit.plugins import deepgram as _dg
    _deepgram_stt = _dg.STT
except ImportError:
    pass


# ── Session factory ──────────────────────────────────────────────────────────

def _build_session(tools: list, system_prompt: str) -> AgentSession:
    """
    Build AgentSession with Gemini Live or pipeline fallback.

    CRITICAL SILENCE-PREVENTION CONFIG — all 3 required:
    1. SessionResumptionConfig(transparent=True) → auto-reconnects after timeout
    2. ContextWindowCompressionConfig → sliding window prevents token-limit freeze
    3. RealtimeInputConfig(END_SENSITIVITY_LOW) → less aggressive VAD, 2s silence threshold

    ⚠️ EndSensitivity MUST use the full enum name END_SENSITIVITY_LOW (not .LOW → AttributeError).
    """
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.5-flash-native-audio-preview-12-2025")
    gemini_voice = os.getenv("GEMINI_TTS_VOICE", "Aoede")
    use_realtime = os.getenv("USE_GEMINI_REALTIME", "true").lower() != "false"

    realtime_class = _google_realtime or (_google_beta_realtime if use_realtime else None)

    if use_realtime and realtime_class is not None:
        logger.info("SESSION MODE: Gemini Live realtime (%s, voice=%s)", gemini_model, gemini_voice)
        realtime_input_cfg = None
        session_resumption_cfg = None
        ctx_compression_cfg = None
        try:
            from google.genai import types as _gt
            # Tuned for FAST turn-taking:
            #  - END_SENSITIVITY_HIGH  → detects end-of-speech quickly
            #  - silence_duration_ms=500 → responds after just 0.5s of silence (was 2000)
            #  - prefix_padding_ms=100  → minimal lead-in padding
            # This cuts the 7-9s delay down to ~1-2s. If it interrupts you too eagerly,
            # bump silence_duration_ms back up to 800-1000.
            # Tunable for the demo: lower = snappier replies, but too low may cut
            # the customer off mid-sentence. 350-500ms is a good range. Override
            # with VAD_SILENCE_MS in .env without touching code.
            _silence_ms = int(os.getenv("VAD_SILENCE_MS", "400"))
            realtime_input_cfg = _gt.RealtimeInputConfig(
                automatic_activity_detection=_gt.AutomaticActivityDetection(
                    end_of_speech_sensitivity=_gt.EndSensitivity.END_SENSITIVITY_HIGH,
                    silence_duration_ms=_silence_ms,
                    prefix_padding_ms=100,
                ),
            )
            session_resumption_cfg = _gt.SessionResumptionConfig(transparent=True)
            ctx_compression_cfg = _gt.ContextWindowCompressionConfig(
                trigger_tokens=25600,
                sliding_window=_gt.SlidingWindow(target_tokens=12800),
            )
            logger.info("VAD tuned for fast turn-taking (END_SENSITIVITY_HIGH, %sms silence) + resumption + compression", _silence_ms)
        except Exception as cfg_err:
            logger.warning("Could not build silence-prevention config: %s", cfg_err)

        realtime_kwargs: dict = dict(model=gemini_model, voice=gemini_voice, instructions=system_prompt)
        if realtime_input_cfg is not None:
            realtime_kwargs["realtime_input_config"] = realtime_input_cfg
            realtime_kwargs["session_resumption"] = session_resumption_cfg
            realtime_kwargs["context_window_compression"] = ctx_compression_cfg

        # Only OUTPUT transcription (to log what the agent says). We deliberately
        # do NOT enable input_audio_transcription — on native-audio models it forces
        # a second parallel STT pass that adds latency and produces garbage text.
        try:
            from google.genai import types as _gt2
            realtime_kwargs["output_audio_transcription"] = _gt2.AudioTranscriptionConfig()
        except Exception:
            pass

        return AgentSession(llm=realtime_class(**realtime_kwargs), tools=tools)

    if _google_llm is None:
        raise RuntimeError("No Google AI backend. Run: pip install 'livekit-plugins-google>=1.0'")

    logger.info("SESSION MODE: pipeline (Deepgram STT + Gemini LLM + Google TTS)")
    stt = _deepgram_stt(model="nova-3", language="multi") if _deepgram_stt else None
    tts = _google_tts() if _google_tts else None
    return AgentSession(
        stt=stt, llm=_google_llm(model="gemini-2.0-flash"),
        tts=tts, vad=silero.VAD.load(), tools=tools,
    )


class OutboundAssistant(Agent):
    def __init__(self, instructions: str) -> None:
        # Tools attach to the AgentSession, not the Agent base — never both (duplicate tool names).
        super().__init__(instructions=instructions)


async def entrypoint(ctx: agents.JobContext) -> None:
    """
    Main entrypoint. Called per job. Reads metadata JSON from ctx.job.metadata.

    DIAL-FIRST PATTERN — CRITICAL:
    Start Gemini Live ONLY after create_sip_participant(wait_until_answered=True) completes.
    If you start the session during ring time (~20-30s), Gemini's idle timeout fires
    and the session dies silently before the call is even answered.

    NO close_on_disconnect — SIP legs have brief audio dropouts that look like disconnects.
    Instead, watch participant_disconnected event for the specific SIP identity.
    """
    await _log("info", f"Job started — room: {ctx.room.name}")

    phone_number: Optional[str] = None
    lead_name = "there"
    business_name = "our company"
    service_type = "our service"
    custom_prompt: Optional[str] = None
    voice_override: Optional[str] = None
    model_override: Optional[str] = None
    tools_override: Optional[str] = None

    if ctx.job.metadata:
        try:
            data = json.loads(ctx.job.metadata)
            phone_number = data.get("phone_number")
            lead_name = data.get("lead_name", lead_name)
            business_name = data.get("business_name", business_name)
            service_type = data.get("service_type", service_type)
            custom_prompt = data.get("system_prompt")
            voice_override = data.get("voice_override")
            model_override = data.get("model_override")
            tools_override = data.get("tools_override")
        except (json.JSONDecodeError, AttributeError):
            await _log("warning", "Invalid JSON in job metadata")

    await _log("info", f"Call job received — phone={phone_number} lead={lead_name} biz={business_name}")

    system_prompt = build_prompt(
        lead_name=lead_name, business_name=business_name,
        service_type=service_type, custom_prompt=custom_prompt,
    )
    tool_ctx = AppointmentTools(ctx, phone_number, lead_name)

    if voice_override:
        os.environ["GEMINI_TTS_VOICE"] = voice_override
    if model_override:
        os.environ["GEMINI_MODEL"] = model_override

    if tools_override:
        try:
            enabled_tools = json.loads(tools_override)
        except Exception:
            enabled_tools = await get_enabled_tools()
    else:
        enabled_tools = await get_enabled_tools()

    # ── Connect ──────────────────────────────────────────────────────────────
    await ctx.connect()
    await _log("info", f"Connected to LiveKit room: {ctx.room.name}")

    # ── Dial — MUST come before session.start() ──────────────────────────────
    if phone_number:
        # Always read the trunk ID fresh from Supabase settings so that a trunk
        # created via the dashboard is picked up on the very next call without
        # requiring the worker process to restart. Falls back to env var.
        trunk_id = ""
        try:
            trunk_id = await get_setting("OUTBOUND_TRUNK_ID", "")
        except Exception as _lookup_exc:
            await _log("warning", f"Could not read OUTBOUND_TRUNK_ID from DB: {_lookup_exc}")
        if not trunk_id:
            trunk_id = os.getenv("OUTBOUND_TRUNK_ID", "")
        if not trunk_id:
            await _log("error", "OUTBOUND_TRUNK_ID not set — cannot place outbound call")
            ctx.shutdown()
            return
        # Keep env in sync for anything else in this job that reads it directly.
        os.environ["OUTBOUND_TRUNK_ID"] = trunk_id
        await _log("info", f"Dialing {phone_number} via SIP trunk {trunk_id}")
        try:
            await ctx.api.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=ctx.room.name,
                    sip_trunk_id=trunk_id,
                    sip_call_to=phone_number,
                    participant_identity=f"sip_{phone_number}",
                    wait_until_answered=True,
                )
            )
        except Exception as exc:
            await _log("error", f"SIP dial FAILED for {phone_number}: {exc}")
            ctx.shutdown()
            return
        await _log("info", f"Call ANSWERED — {phone_number} picked up, starting AI session now")

    # ── Build and start Gemini Live ──────────────────────────────────────────
    gemini_model = os.getenv("GEMINI_MODEL", "gemini-2.0-flash-live-001")
    gemini_key = os.getenv("GOOGLE_API_KEY", "")
    if not gemini_key:
        await _log("error", "GOOGLE_API_KEY is empty — AI will not speak. Set a valid key in Settings.")
    await _log("info", f"Building AI session — model={gemini_model}, key={'set' if gemini_key else 'MISSING'}")
    active_tools = tool_ctx.build_tool_list(enabled_tools)

    # ── Gemini 3.1 stability guard ───────────────────────────────────────────
    # gemini-3.1-flash-live-preview rejects `send_client_content` (WS 1007) after
    # the first model turn. Every function-call RESPONSE goes over that same
    # channel, so ANY tool call mid-conversation crashes the session and drops
    # the call (this is what cut off the closing line in testing). Until the
    # plugin/Gemini fix lands, run 3.1 fully conversational (no tools). The agent
    # confirms the site visit verbally instead of writing to the DB.
    if "3.1" in gemini_model and active_tools:
        await _log("warning",
                   "Gemini 3.1 detected — disabling tools to avoid WS 1007 crash on tool calls. "
                   "Agent will qualify + book the visit verbally (no DB write this call).")
        active_tools = []

    await _log("info", f"Tools loaded: {[t.__name__ for t in active_tools]}")
    session = _build_session(tools=active_tools, system_prompt=system_prompt)

    # NEVER use close_on_disconnect=True with SIP — drops on any audio blip.
    if _HAS_ROOM_OPTIONS:
        from livekit.agents import RoomOptions as _RO
        session_kwargs = dict(
            room=ctx.room,
            agent=OutboundAssistant(instructions=system_prompt),
            room_options=_RO(
                input_options=RoomInputOptions(noise_cancellation=noise_cancellation.BVCTelephony()),
            ),
        )
    else:
        session_kwargs = dict(
            room=ctx.room,
            agent=OutboundAssistant(instructions=system_prompt),
            room_input_options=RoomInputOptions(noise_cancellation=noise_cancellation.BVCTelephony()),
        )

    try:
        await session.start(**session_kwargs)
    except Exception as session_start_exc:
        err_msg = f"{type(session_start_exc).__name__}: {session_start_exc}"
        await _log("error",
                   f"SESSION START FAILED — Gemini rejected the connection: {err_msg}")
        await _log("error",
                   f"Current model={os.getenv('GEMINI_MODEL')}, key starts with '{os.getenv('GOOGLE_API_KEY','')[:8]}...'")
        ctx.shutdown()
        return
    await _log("info", "Agent session started — AI ready, generating greeting")

    # ── Conversation event logging — proves whether the model is producing output ──
    def _on_conversation_item(ev):
        try:
            item = getattr(ev, "item", ev)
            role = getattr(item, "role", "?")
            content = getattr(item, "text_content", None) or getattr(item, "content", "")
            text = str(content).strip()
            if text:  # only log non-empty items — skip the empty streaming chunks
                logger.info("💬 [%s] %s", role, text[:200])
        except Exception:
            pass

    try:
        session.on("conversation_item_added", _on_conversation_item)
    except Exception:
        pass

    # ── Greeting FIRST — the agent must speak the instant the call connects ──
    # This runs BEFORE recording setup so nothing blocks the first words.
    # Native-audio models stay silent until triggered, so we call generate_reply().
    greeting_instructions = (
        f"You are now connected on a phone call with {lead_name}. "
        f"Speak FIRST, immediately, and ONLY in natural spoken Hindi. "
        f"Greet warmly and ask: 'Namaste, kya main {lead_name} ji se baat kar raha hoon?' "
        f"Then follow your instructions. Stay in Hindi unless the customer speaks English."
        if phone_number else
        "Greet the caller warmly and immediately in natural spoken Hindi."
    )
    if "3.1" in os.getenv("GEMINI_MODEL", ""):
        # gemini-3.1-flash-live-preview does NOT support proactive greeting:
        # both generate_reply() and say() go over send_client_content, which the
        # 3.1 server blocks (WS 1007). So we don't force a first turn here — the
        # agent greets the instant the customer says anything (natural on a
        # picked-up phone call). Calling generate_reply would only log a
        # harmless-but-noisy error, so we skip it entirely on 3.1.
        await _log("info", "Gemini 3.1 — greeting on customer's first words (proactive greeting unsupported by plugin)")
    else:
        try:
            await session.generate_reply(instructions=greeting_instructions)
            await _log("info", "generate_reply() triggered — agent speaking now")
        except Exception as gr_exc:
            await _log("warning", f"generate_reply failed ({type(gr_exc).__name__}: {gr_exc}) — trying say()")
            try:
                say_fn = getattr(session, "say", None)
                if say_fn:
                    await say_fn(f"Namaste, kya main {lead_name} ji se baat kar raha hoon?")
            except Exception as say_exc:
                await _log("error", f"Both generate_reply and say failed: {say_exc}")

    # ── S3 recording — started in the BACKGROUND so it never blocks speech ────
    async def _start_recording_bg():
        aws_key = os.getenv("S3_ACCESS_KEY_ID") or os.getenv("AWS_ACCESS_KEY_ID", "")
        aws_secret = os.getenv("S3_SECRET_ACCESS_KEY") or os.getenv("AWS_SECRET_ACCESS_KEY", "")
        aws_bucket = os.getenv("S3_BUCKET") or os.getenv("AWS_BUCKET_NAME", "")
        s3_endpoint = os.getenv("S3_ENDPOINT_URL") or os.getenv("S3_ENDPOINT", "")
        s3_region = os.getenv("S3_REGION") or os.getenv("AWS_REGION", "ap-northeast-1")
        if not (aws_key and aws_secret and aws_bucket):
            return
        try:
            recording_path = f"recordings/{ctx.room.name}.ogg"
            egress_req = api.RoomCompositeEgressRequest(
                room_name=ctx.room.name, audio_only=True,
                file_outputs=[api.EncodedFileOutput(
                    file_type=api.EncodedFileType.OGG, filepath=recording_path,
                    s3=api.S3Upload(
                        access_key=aws_key, secret=aws_secret,
                        bucket=aws_bucket, region=s3_region, endpoint=s3_endpoint,
                    ),
                )],
            )
            egress = await ctx.api.egress.start_room_composite_egress(egress_req)
            # Store a RELATIVE dashboard link (not the raw S3 URL). The bucket is
            # private, so the raw S3 endpoint returns "AccessDenied / Missing
            # signature". /api/recording signs a fresh Supabase URL on demand and
            # redirects the browser to it. recording_path is the object key
            # (e.g. "recordings/call-xxx.ogg") within the S3_BUCKET.
            tool_ctx.recording_url = f"/api/recording?path={recording_path}"
            await _log("info", f"Recording started: egress={egress.egress_id}")
        except Exception as exc:
            await _log("warning", f"Recording start failed (non-fatal): {exc}")

    if phone_number:
        asyncio.create_task(_start_recording_bg())

    # ── Keep session alive until SIP participant actually leaves ─────────────
    # Without this block, the entrypoint returns and the process spins down.
    # We watch participant_disconnected for the specific SIP identity.
    if phone_number:
        sip_identity = f"sip_{phone_number}"
        disconnect_event = asyncio.Event()

        def on_participant_disconnected(participant: rtc.RemoteParticipant):
            if participant.identity == sip_identity:
                disconnect_event.set()

        def on_disconnected(*_args, **_kwargs):
            disconnect_event.set()

        ctx.room.on("participant_disconnected", on_participant_disconnected)
        ctx.room.on("disconnected", on_disconnected)

        # Cost guard: a qualification/site-visit call should take 2-4 min. Cap at
        # 7 min so a stuck or silent call can never quietly burn minutes/tokens.
        MAX_CALL_SECONDS = int(os.getenv("MAX_CALL_SECONDS", "420"))
        try:
            await asyncio.wait_for(disconnect_event.wait(), timeout=MAX_CALL_SECONDS)
        except asyncio.TimeoutError:
            await _log("warning", f"Call reached {MAX_CALL_SECONDS}s safety cap — shutting down")

        await _log("info", f"SIP participant disconnected — ending session for {phone_number}")
        try:
            await session.aclose()
        except Exception:
            pass
    else:
        done = asyncio.Event()
        ctx.room.on("disconnected", lambda *_a, **_k: done.set())
        MAX_CALL_SECONDS = int(os.getenv("MAX_CALL_SECONDS", "420"))
        try:
            await asyncio.wait_for(done.wait(), timeout=MAX_CALL_SECONDS)
        except asyncio.TimeoutError:
            pass


if __name__ == "__main__":
    init_db()
    load_db_settings_to_env()
    agents.cli.run_app(
        agents.WorkerOptions(entrypoint_fnc=entrypoint, agent_name="outbound-caller")
    )
