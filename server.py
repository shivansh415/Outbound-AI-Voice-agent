"""FastAPI backend for the OutboundAI dashboard."""

import asyncio
import json
import logging
import os
import random
import ssl
from pathlib import Path
from typing import Optional

import aiohttp
import certifi
import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

_orig_ssl = ssl.create_default_context


def _certifi_ssl(purpose=ssl.Purpose.SERVER_AUTH, **kwargs):
    if not kwargs.get("cafile") and not kwargs.get("capath") and not kwargs.get("cadata"):
        kwargs["cafile"] = certifi.where()
    return _orig_ssl(purpose, **kwargs)


ssl.create_default_context = _certifi_ssl

from db import (
    cancel_appointment, clear_errors, create_agent_profile, create_campaign,
    delete_agent_profile, delete_campaign, get_agent_profile, get_all_agent_profiles,
    get_all_appointments, get_all_calls, get_all_campaigns, get_all_settings,
    get_calls_by_phone, get_campaign, get_contacts, get_logs, get_setting, get_stats,
    init_db, log_error, save_settings, set_default_agent_profile, set_setting,
    update_agent_profile, update_call_notes, update_campaign_run_stats,
    update_campaign_status,
)
from prompts import DEFAULT_SYSTEM_PROMPT

load_dotenv(".env", override=True)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("server")

init_db()

try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.cron import CronTrigger
    _scheduler = AsyncIOScheduler()
except ImportError:
    _scheduler = None
    logger.warning("APScheduler not installed — campaign scheduling disabled")

app = FastAPI(title="OutboundAI Dashboard", version="1.0.0")


@app.on_event("startup")
async def _startup():
    if _scheduler:
        _scheduler.start()
        await _reschedule_all_campaigns()


@app.on_event("shutdown")
async def _shutdown():
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)


async def eff(key: str) -> str:
    """Effective setting — DB first, env var fallback."""
    val = await get_setting(key, "")
    return val if val else os.getenv(key, "")


# ── Request models ────────────────────────────────────────────────────────────

class CallRequest(BaseModel):
    phone: str
    lead_name: str = "there"
    business_name: str = "our company"
    service_type: str = "our service"
    system_prompt: Optional[str] = None
    agent_profile_id: Optional[str] = None


class AgentProfileRequest(BaseModel):
    name: str
    voice: str = "Aoede"
    model: str = "gemini-3.1-flash-live-preview"
    system_prompt: Optional[str] = None
    enabled_tools: str = "[]"
    is_default: bool = False


class PromptRequest(BaseModel):
    prompt: str


class SettingsRequest(BaseModel):
    settings: dict


class NotesRequest(BaseModel):
    notes: str


class CampaignRequest(BaseModel):
    name: str
    contacts: list
    schedule_type: str = "once"
    schedule_time: str = "09:00"
    call_delay_seconds: int = 3
    system_prompt: Optional[str] = None
    agent_profile_id: Optional[str] = None


class StatusRequest(BaseModel):
    status: str


# ── Dashboard ─────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    html_path = Path(__file__).parent / "ui" / "index.html"
    if html_path.exists():
        return HTMLResponse(content=html_path.read_text(encoding="utf-8"))
    return HTMLResponse("<h1>Dashboard not found — place index.html in ui/</h1>", status_code=404)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _lk_session() -> aiohttp.ClientSession:
    """Build an aiohttp session with relaxed SSL for LiveKit API calls."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(ssl=ctx))


# ── Call dispatch ─────────────────────────────────────────────────────────────

@app.post("/api/call")
async def api_dispatch_call(req: CallRequest):
    url = await eff("LIVEKIT_URL")
    key = await eff("LIVEKIT_API_KEY")
    secret = await eff("LIVEKIT_API_SECRET")

    if not all([url, key, secret]):
        raise HTTPException(400, "LiveKit credentials not configured. Go to Settings → LiveKit.")

    phone = req.phone.strip()
    if not phone.startswith("+"):
        raise HTTPException(400, "Phone must be in E.164 format: +919876543210")

    effective_prompt = req.system_prompt
    effective_voice = None
    effective_model = None
    effective_tools = None

    if req.agent_profile_id:
        profile = await get_agent_profile(req.agent_profile_id)
        if profile:
            if not effective_prompt and profile.get("system_prompt"):
                effective_prompt = profile["system_prompt"]
            effective_voice = profile.get("voice")
            effective_model = profile.get("model")
            effective_tools = profile.get("enabled_tools")

    if not effective_prompt:
        effective_prompt = (await get_setting("system_prompt", "")) or None

    room_name = f"call-{phone.replace('+', '')}-{random.randint(1000, 9999)}"
    metadata: dict = {
        "phone_number": phone,
        "lead_name": req.lead_name,
        "business_name": req.business_name,
        "service_type": req.service_type,
        "system_prompt": effective_prompt,
    }
    if effective_voice:
        metadata["voice_override"] = effective_voice
    if effective_model:
        metadata["model_override"] = effective_model
    if effective_tools:
        metadata["tools_override"] = effective_tools

    try:
        from livekit import api as lk_api
        session = _lk_session()
        lk = lk_api.LiveKitAPI(url=url, api_key=key, api_secret=secret, session=session)
        await lk.room.create_room(
            lk_api.CreateRoomRequest(name=room_name, empty_timeout=300, max_participants=5)
        )
        await lk.agent_dispatch.create_dispatch(
            lk_api.CreateAgentDispatchRequest(
                agent_name="outbound-caller",
                room=room_name,
                metadata=json.dumps(metadata),
            )
        )
        await lk.aclose()
        await session.close()
        await log_error("server", f"Call dispatched to {phone}", f"room={room_name}", "info")
        return {"status": "dispatched", "room": room_name, "phone": phone}
    except Exception as exc:
        logger.error("Dispatch error: %s", exc)
        raise HTTPException(500, f"Dispatch failed: {exc}")


# ── Calls ─────────────────────────────────────────────────────────────────────

@app.get("/api/calls")
async def api_get_calls(page: int = 1, limit: int = 20):
    return await get_all_calls(page=page, limit=limit)


@app.patch("/api/calls/{call_id}/notes")
async def api_update_notes(call_id: str, req: NotesRequest):
    ok = await update_call_notes(call_id, req.notes)
    if not ok:
        raise HTTPException(404, "Call not found")
    return {"status": "updated"}


@app.get("/api/recording")
async def api_get_recording(path: str = Query(..., description="Object key inside the recordings bucket")):
    """
    Return a short-lived signed URL for a private call recording and redirect to it.

    Call recordings live in a PRIVATE Supabase Storage bucket, so the raw S3
    endpoint URL fails with 'AccessDenied / Missing signature'. Here we mint a
    fresh signed URL (valid 1 hour) using the service key and 302-redirect, so
    the recordings stay private but still play from the dashboard.
    """
    supabase_url = (await eff("SUPABASE_URL")).rstrip("/")
    service_key = await eff("SUPABASE_SERVICE_KEY")
    bucket = await eff("S3_BUCKET") or "call-recordings"
    if not supabase_url or not service_key:
        raise HTTPException(500, "Supabase storage not configured")

    # Guard against path traversal; object keys are simple relative paths.
    clean_path = path.lstrip("/")
    if ".." in clean_path:
        raise HTTPException(400, "Invalid recording path")

    sign_url = f"{supabase_url}/storage/v1/object/sign/{bucket}/{clean_path}"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.post(
                sign_url,
                headers={"Authorization": f"Bearer {service_key}", "apikey": service_key},
                json={"expiresIn": 3600},
            )
    except Exception as exc:
        raise HTTPException(502, f"Could not reach storage: {exc}")

    if resp.status_code != 200:
        raise HTTPException(404, f"Recording not found or could not be signed (HTTP {resp.status_code})")

    data = resp.json()
    signed = data.get("signedURL") or data.get("signedUrl") or data.get("url")
    if not signed:
        raise HTTPException(404, "No signed URL returned by storage")

    if signed.startswith("http"):
        full = signed
    else:
        full = f"{supabase_url}/storage/v1{signed if signed.startswith('/') else '/' + signed}"
    return RedirectResponse(full)


# ── Stats ─────────────────────────────────────────────────────────────────────

@app.get("/api/stats")
async def api_get_stats():
    return await get_stats()


# ── Appointments ──────────────────────────────────────────────────────────────

@app.get("/api/appointments")
async def api_get_appointments(date: Optional[str] = None):
    return await get_all_appointments(date_filter=date)


@app.delete("/api/appointments/{appointment_id}")
async def api_cancel_appointment(appointment_id: str):
    ok = await cancel_appointment(appointment_id)
    if not ok:
        raise HTTPException(404, "Appointment not found or already cancelled")
    return {"status": "cancelled"}


# ── Prompt ────────────────────────────────────────────────────────────────────

@app.get("/api/prompt")
async def api_get_prompt():
    saved = await get_setting("system_prompt", "")
    return {"prompt": saved or DEFAULT_SYSTEM_PROMPT, "is_custom": bool(saved)}


@app.post("/api/prompt")
async def api_save_prompt(req: PromptRequest):
    await set_setting("system_prompt", req.prompt)
    return {"status": "saved"}


@app.delete("/api/prompt")
async def api_reset_prompt():
    await set_setting("system_prompt", "")
    return {"status": "reset", "prompt": DEFAULT_SYSTEM_PROMPT}


# ── Settings ──────────────────────────────────────────────────────────────────

@app.get("/api/settings")
async def api_get_settings():
    return await get_all_settings()


@app.post("/api/settings")
async def api_save_settings(req: SettingsRequest):
    filtered = {k: v for k, v in req.settings.items() if v is not None and v != ""}
    await save_settings(filtered)
    for k, v in filtered.items():
        os.environ[k] = str(v)
    return {"status": "saved", "count": len(filtered)}


# ── SIP trunk setup ───────────────────────────────────────────────────────────

@app.post("/api/setup/trunk")
async def api_setup_trunk():
    url = await eff("LIVEKIT_URL")
    key = await eff("LIVEKIT_API_KEY")
    secret = await eff("LIVEKIT_API_SECRET")
    sip_domain = await eff("VOBIZ_SIP_DOMAIN")
    username = await eff("VOBIZ_USERNAME")
    password = await eff("VOBIZ_PASSWORD")
    phone = await eff("VOBIZ_OUTBOUND_NUMBER")

    if not all([url, key, secret, sip_domain, username, password, phone]):
        raise HTTPException(400, "Configure LiveKit and Vobiz credentials in Settings first.")

    try:
        from livekit import api as lk_api
        session = _lk_session()
        lk = lk_api.LiveKitAPI(url=url, api_key=key, api_secret=secret, session=session)
        # Newer livekit-api exposes create_sip_outbound_trunk; older uses create_outbound_trunk.
        create_fn = getattr(lk.sip, "create_sip_outbound_trunk", None) or getattr(lk.sip, "create_outbound_trunk")
        trunk = await create_fn(
            lk_api.CreateSIPOutboundTrunkRequest(
                trunk=lk_api.SIPOutboundTrunkInfo(
                    name="Vobiz Outbound Trunk",
                    address=sip_domain,
                    auth_username=username,
                    auth_password=password,
                    numbers=[phone],
                )
            )
        )
        trunk_id = trunk.sip_trunk_id
        await set_setting("OUTBOUND_TRUNK_ID", trunk_id)
        os.environ["OUTBOUND_TRUNK_ID"] = trunk_id
        await lk.aclose()
        await session.close()
        await log_error("server", f"SIP trunk created: {trunk_id}", "", "info")
        return {"status": "created", "trunk_id": trunk_id}
    except Exception as exc:
        raise HTTPException(500, f"Trunk creation failed: {exc}")


@app.get("/api/setup/trunks")
async def api_list_trunks():
    """List all existing SIP outbound trunks in the current LiveKit project."""
    url = await eff("LIVEKIT_URL")
    key = await eff("LIVEKIT_API_KEY")
    secret = await eff("LIVEKIT_API_SECRET")
    if not all([url, key, secret]):
        raise HTTPException(400, "LiveKit credentials not configured.")
    try:
        from livekit import api as lk_api
        session = _lk_session()
        lk = lk_api.LiveKitAPI(url=url, api_key=key, api_secret=secret, session=session)
        list_fn = (
            getattr(lk.sip, "list_sip_outbound_trunk", None)
            or getattr(lk.sip, "list_outbound_trunk", None)
        )
        if list_fn is None:
            await lk.aclose()
            await session.close()
            raise HTTPException(500, "LiveKit SDK: no list trunks method available")
        resp = await list_fn(lk_api.ListSIPOutboundTrunkRequest())
        trunks = [
            {"id": t.sip_trunk_id, "name": t.name, "address": t.address, "numbers": list(t.numbers or [])}
            for t in (resp.items or [])
        ]
        await lk.aclose()
        await session.close()
        return {"trunks": trunks}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"List trunks failed: {exc}")


async def _fetch_trunk_from_livekit(url: str, key: str, secret: str, trunk_id: str) -> Optional[dict]:
    """
    Try to fetch a specific SIP outbound trunk from LiveKit.
    Uses whichever method the installed SDK exposes; returns None if the
    trunk cannot be found or the API is unreachable. Raises on hard errors.
    """
    from livekit import api as lk_api
    session = _lk_session()
    try:
        lk = lk_api.LiveKitAPI(url=url, api_key=key, api_secret=secret, session=session)
        # Prefer list_sip_outbound_trunk (SDK 1.x) then fall back to older aliases.
        list_fn = (
            getattr(lk.sip, "list_sip_outbound_trunk", None)
            or getattr(lk.sip, "list_outbound_trunk", None)
            or getattr(lk.sip, "list_sip_trunk", None)
        )
        if list_fn is None:
            await lk.aclose()
            raise RuntimeError("LiveKit SDK has no list trunks method")

        # Try the most common request class names in order of preference.
        req = None
        for cls_name in ("ListSIPOutboundTrunkRequest", "ListSIPTrunkRequest"):
            cls = getattr(lk_api, cls_name, None)
            if cls is not None:
                req = cls()
                break
        if req is None:
            await lk.aclose()
            raise RuntimeError("LiveKit SDK has no ListSIPOutbound/TrunkRequest class")

        resp = await list_fn(req)
        for t in (resp.items or []):
            if t.sip_trunk_id == trunk_id:
                info = {
                    "id": t.sip_trunk_id,
                    "name": getattr(t, "name", ""),
                    "address": getattr(t, "address", ""),
                    "auth_username": getattr(t, "auth_username", ""),
                    "numbers": list(getattr(t, "numbers", []) or []),
                }
                await lk.aclose()
                return info
        await lk.aclose()
        return None
    finally:
        await session.close()


@app.get("/api/setup/verify")
async def api_setup_verify():
    """
    End-to-end configuration check. Every check is independent so a failure
    in one place still gives useful info about the rest.
    """
    checks: list = []
    ok = lambda name, passed, detail="": checks.append(
        {"name": name, "status": "ok" if passed else "fail", "detail": detail}
    )

    url = await eff("LIVEKIT_URL")
    key = await eff("LIVEKIT_API_KEY")
    secret = await eff("LIVEKIT_API_SECRET")
    sip_domain = await eff("VOBIZ_SIP_DOMAIN")
    username = await eff("VOBIZ_USERNAME")
    password = await eff("VOBIZ_PASSWORD")
    phone = await eff("VOBIZ_OUTBOUND_NUMBER")
    trunk_id = await eff("OUTBOUND_TRUNK_ID")
    gemini_key = await eff("GOOGLE_API_KEY")
    gemini_model = await eff("GEMINI_MODEL")

    ok("LIVEKIT_URL set", bool(url), url or "missing")
    ok("LIVEKIT_API_KEY set", bool(key), "***" if key else "missing")
    ok("LIVEKIT_API_SECRET set", bool(secret), "***" if secret else "missing")
    ok("VOBIZ_SIP_DOMAIN set", bool(sip_domain), sip_domain or "missing")
    ok("VOBIZ_USERNAME set", bool(username), username or "missing")
    ok("VOBIZ_PASSWORD set", bool(password), "***" if password else "missing")
    ok("VOBIZ_OUTBOUND_NUMBER set", bool(phone) and phone.startswith("+"),
       phone if phone else "missing (must be E.164)")
    ok("OUTBOUND_TRUNK_ID set", bool(trunk_id), trunk_id or "missing")
    ok("GOOGLE_API_KEY set", bool(gemini_key), "***" if gemini_key else "missing")
    ok("GEMINI_MODEL set", bool(gemini_model), gemini_model or "missing")

    trunk_info: Optional[dict] = None
    livekit_reachable = False
    trunk_found_in_livekit = False
    trunk_mismatch: list = []
    livekit_error: str = ""

    if url and key and secret and trunk_id:
        try:
            trunk_info = await _fetch_trunk_from_livekit(url, key, secret, trunk_id)
            livekit_reachable = True
            trunk_found_in_livekit = trunk_info is not None
            if trunk_info:
                if sip_domain and trunk_info["address"] and trunk_info["address"] != sip_domain:
                    trunk_mismatch.append(
                        f"SIP domain: LiveKit='{trunk_info['address']}' vs .env='{sip_domain}'"
                    )
                if username and trunk_info["auth_username"] and trunk_info["auth_username"] != username:
                    trunk_mismatch.append(
                        f"Username: LiveKit='{trunk_info['auth_username']}' vs .env='{username}'"
                    )
                if phone and phone not in trunk_info["numbers"]:
                    trunk_mismatch.append(
                        f"Caller-ID: LiveKit={trunk_info['numbers']} does not contain .env='{phone}'"
                    )
        except Exception as exc:
            livekit_error = f"{type(exc).__name__}: {exc}"

    ok("LiveKit reachable", livekit_reachable, livekit_error)
    ok("Trunk exists in LiveKit", trunk_found_in_livekit,
       f"trunk_id={trunk_id}" if trunk_id else "no trunk id")
    ok("Trunk config matches .env", trunk_found_in_livekit and not trunk_mismatch,
       "; ".join(trunk_mismatch) if trunk_mismatch else "")

    next_steps: list = []
    if livekit_error and not trunk_found_in_livekit:
        next_steps.append(
            "LiveKit list-trunks API call failed. Your trunk may still be valid — "
            "if it appears in the LiveKit dashboard, try dispatching a call anyway. "
            f"Underlying error: {livekit_error}"
        )
    if not livekit_error and not trunk_found_in_livekit:
        next_steps.append(
            "Trunk ID does not exist in this LiveKit project. Click '⚡ Create SIP Trunk in LiveKit'."
        )
    if trunk_mismatch:
        next_steps.append(
            "Trunk fields in LiveKit do not match your Settings. Click '🔄 Sync trunk auth to LiveKit'."
        )
    if not next_steps and trunk_found_in_livekit:
        next_steps.append("All checks passed — you can dispatch a call.")

    overall = "ok" if all(c["status"] == "ok" for c in checks) else "fail"
    return {
        "overall": overall,
        "checks": checks,
        "trunk": trunk_info,
        "livekit_reachable": livekit_reachable,
        "trunk_found_in_livekit": trunk_found_in_livekit,
        "mismatches": trunk_mismatch,
        "livekit_error": livekit_error,
        "next_steps": next_steps,
    }


@app.post("/api/setup/sync-trunk-auth")
async def api_sync_trunk_auth():
    """
    Re-push Vobiz credentials into the LiveKit trunk record.

    Strategy:
      1. Try the SDK's field-level update helper (if present).
      2. Try a full replace via UpdateSIPOutboundTrunkRequest (if present).
      3. Fallback: delete the existing trunk and create a fresh one with the
         same values. Guaranteed to work because create/delete are the
         oldest and most stable calls in the LiveKit SIP API.
    """
    url = await eff("LIVEKIT_URL")
    key = await eff("LIVEKIT_API_KEY")
    secret = await eff("LIVEKIT_API_SECRET")
    sip_domain = await eff("VOBIZ_SIP_DOMAIN")
    username = await eff("VOBIZ_USERNAME")
    password = await eff("VOBIZ_PASSWORD")
    phone = await eff("VOBIZ_OUTBOUND_NUMBER")
    trunk_id = await eff("OUTBOUND_TRUNK_ID")

    if not all([url, key, secret, sip_domain, username, password, phone, trunk_id]):
        raise HTTPException(400, "One or more required settings missing.")

    from livekit import api as lk_api
    session = _lk_session()
    method_used = ""
    new_trunk_id = trunk_id
    try:
        lk = lk_api.LiveKitAPI(url=url, api_key=key, api_secret=secret, session=session)

        # Attempt 1: partial field update.
        update_fn = (
            getattr(lk.sip, "update_sip_outbound_trunk_fields", None)
            or getattr(lk.sip, "update_outbound_trunk_fields", None)
        )
        if update_fn is not None:
            try:
                await update_fn(
                    trunk_id,
                    address=sip_domain, auth_username=username,
                    auth_password=password, numbers=[phone],
                )
                method_used = "update_fields"
            except Exception as e:
                logger.warning("update_fields failed: %s — trying full update", e)
                update_fn = None

        # Attempt 2: full replace.
        if not method_used:
            full_update_fn = (
                getattr(lk.sip, "update_sip_outbound_trunk", None)
                or getattr(lk.sip, "update_outbound_trunk", None)
            )
            req_cls = getattr(lk_api, "UpdateSIPOutboundTrunkRequest", None)
            if full_update_fn and req_cls:
                try:
                    await full_update_fn(
                        req_cls(
                            sip_trunk_id=trunk_id,
                            trunk=lk_api.SIPOutboundTrunkInfo(
                                name="Vobiz Outbound Trunk",
                                address=sip_domain, auth_username=username,
                                auth_password=password, numbers=[phone],
                            ),
                        )
                    )
                    method_used = "update_full"
                except Exception as e:
                    logger.warning("update_full failed: %s — trying delete+recreate", e)

        # Attempt 3: delete + recreate (always works if create works).
        if not method_used:
            delete_fn = (
                getattr(lk.sip, "delete_sip_trunk", None)
                or getattr(lk.sip, "delete_sip_outbound_trunk", None)
                or getattr(lk.sip, "delete_outbound_trunk", None)
            )
            create_fn = (
                getattr(lk.sip, "create_sip_outbound_trunk", None)
                or getattr(lk.sip, "create_outbound_trunk", None)
            )
            if not delete_fn or not create_fn:
                raise HTTPException(500, "LiveKit SDK is missing both update and delete methods")
            try:
                del_req_cls = (
                    getattr(lk_api, "DeleteSIPTrunkRequest", None)
                    or getattr(lk_api, "DeleteSIPOutboundTrunkRequest", None)
                )
                if del_req_cls:
                    await delete_fn(del_req_cls(sip_trunk_id=trunk_id))
                else:
                    await delete_fn(trunk_id)
            except Exception as e:
                logger.warning("Delete existing trunk failed (may not exist): %s", e)

            new_trunk = await create_fn(
                lk_api.CreateSIPOutboundTrunkRequest(
                    trunk=lk_api.SIPOutboundTrunkInfo(
                        name="Vobiz Outbound Trunk",
                        address=sip_domain, auth_username=username,
                        auth_password=password, numbers=[phone],
                    )
                )
            )
            new_trunk_id = new_trunk.sip_trunk_id
            await set_setting("OUTBOUND_TRUNK_ID", new_trunk_id)
            os.environ["OUTBOUND_TRUNK_ID"] = new_trunk_id
            method_used = "delete_recreate"

        await lk.aclose()
        await log_error(
            "server",
            f"Trunk synced via {method_used}: id={new_trunk_id}",
            f"user={username}", "info",
        )
        return {"status": "synced", "trunk_id": new_trunk_id, "method": method_used}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"{type(exc).__name__}: {exc}")
    finally:
        await session.close()


# ── Logs ──────────────────────────────────────────────────────────────────────

@app.get("/api/logs")
async def api_get_logs(limit: int = 200, level: Optional[str] = None, source: Optional[str] = None):
    return await get_logs(level=level, source=source, limit=limit)


@app.delete("/api/logs")
async def api_clear_logs():
    await clear_errors()
    return {"status": "cleared"}


# ── CRM ───────────────────────────────────────────────────────────────────────

@app.get("/api/crm")
async def api_get_contacts():
    return {"data": await get_contacts()}


@app.get("/api/crm/calls")
async def api_get_contact_calls(phone: str = Query(...)):
    return {"data": await get_calls_by_phone(phone)}


# ── Agent Profiles ────────────────────────────────────────────────────────────

@app.get("/api/agent-profiles")
async def api_list_agent_profiles():
    try:
        return await get_all_agent_profiles()
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.post("/api/agent-profiles")
async def api_create_agent_profile(req: AgentProfileRequest):
    try:
        profile_id = await create_agent_profile(
            name=req.name, voice=req.voice, model=req.model,
            system_prompt=req.system_prompt, enabled_tools=req.enabled_tools,
            is_default=req.is_default,
        )
        return {"status": "created", "id": profile_id}
    except Exception as exc:
        raise HTTPException(500, str(exc))


@app.get("/api/agent-profiles/{profile_id}")
async def api_get_agent_profile(profile_id: str):
    profile = await get_agent_profile(profile_id)
    if not profile:
        raise HTTPException(404, "Profile not found")
    return profile


@app.put("/api/agent-profiles/{profile_id}")
async def api_update_agent_profile(profile_id: str, req: AgentProfileRequest):
    ok = await update_agent_profile(profile_id, {
        "name": req.name, "voice": req.voice, "model": req.model,
        "system_prompt": req.system_prompt, "enabled_tools": req.enabled_tools,
        "is_default": 1 if req.is_default else 0,
    })
    if not ok:
        raise HTTPException(404, "Profile not found")
    return {"status": "updated"}


@app.delete("/api/agent-profiles/{profile_id}")
async def api_delete_agent_profile(profile_id: str):
    ok = await delete_agent_profile(profile_id)
    if not ok:
        raise HTTPException(404, "Profile not found")
    return {"status": "deleted"}


@app.post("/api/agent-profiles/{profile_id}/set-default")
async def api_set_default_profile(profile_id: str):
    try:
        await set_default_agent_profile(profile_id)
        return {"status": "default set"}
    except Exception as exc:
        raise HTTPException(500, str(exc))


# ── Campaigns ─────────────────────────────────────────────────────────────────

async def _dispatch_one(lk, lk_api, contact: dict, room_name: str,
                        prompt: Optional[str], profile: Optional[dict] = None) -> bool:
    try:
        saved_prompt = prompt or (await get_setting("system_prompt", "")) or None
        metadata: dict = {
            "phone_number": contact["phone"],
            "lead_name": contact.get("lead_name", "there"),
            "business_name": contact.get("business_name", "our company"),
            "service_type": contact.get("service_type", "our service"),
            "system_prompt": saved_prompt,
        }
        if profile:
            if not metadata["system_prompt"] and profile.get("system_prompt"):
                metadata["system_prompt"] = profile["system_prompt"]
            if profile.get("voice"):
                metadata["voice_override"] = profile["voice"]
            if profile.get("model"):
                metadata["model_override"] = profile["model"]
            if profile.get("enabled_tools"):
                metadata["tools_override"] = profile["enabled_tools"]
        await lk.room.create_room(
            lk_api.CreateRoomRequest(name=room_name, empty_timeout=300, max_participants=5)
        )
        await lk.agent_dispatch.create_dispatch(
            lk_api.CreateAgentDispatchRequest(
                agent_name="outbound-caller", room=room_name, metadata=json.dumps(metadata),
            )
        )
        return True
    except Exception as exc:
        logger.error("Campaign dispatch error for %s: %s", contact.get("phone"), exc)
        return False


async def _run_campaign(campaign_id: str) -> None:
    campaign = await get_campaign(campaign_id)
    if not campaign:
        return
    contacts = json.loads(campaign.get("contacts_json") or "[]")
    if not contacts:
        return
    delay = int(campaign.get("call_delay_seconds") or 3)
    prompt = campaign.get("system_prompt")
    agent_profile_id = campaign.get("agent_profile_id")
    profile = await get_agent_profile(agent_profile_id) if agent_profile_id else None

    url = await eff("LIVEKIT_URL")
    key = await eff("LIVEKIT_API_KEY")
    secret = await eff("LIVEKIT_API_SECRET")
    if not (url and key and secret):
        logger.error("Campaign %s: LiveKit not configured", campaign_id)
        return

    from livekit import api as lk_api_module
    session = _lk_session()

    ok_count = fail_count = 0
    try:
        lk = lk_api_module.LiveKitAPI(url=url, api_key=key, api_secret=secret, session=session)
        for i, contact in enumerate(contacts):
            phone = contact.get("phone", "")
            if not phone.startswith("+"):
                fail_count += 1
                continue
            room_name = f"camp-{campaign_id[:8]}-{phone.replace('+','')}-{random.randint(100, 999)}"
            success = await _dispatch_one(lk, lk_api_module, contact, room_name, prompt, profile)
            if success:
                ok_count += 1
            else:
                fail_count += 1
            if i < len(contacts) - 1:
                await asyncio.sleep(delay)
        await lk.aclose()
    except Exception as exc:
        logger.error("Campaign run error: %s", exc)
    finally:
        await session.close()

    await update_campaign_run_stats(campaign_id, ok_count, fail_count)
    logger.info("Campaign %s done — %d dispatched, %d failed", campaign_id, ok_count, fail_count)


async def _reschedule_all_campaigns() -> None:
    if not _scheduler:
        return
    try:
        campaigns = await get_all_campaigns()
        for c in campaigns:
            if c.get("status") == "active" and c.get("schedule_type") in ("daily", "weekdays"):
                _schedule_campaign(c["id"], c["schedule_type"], c.get("schedule_time", "09:00"))
    except Exception as exc:
        logger.warning("Could not reschedule campaigns: %s", exc)


def _schedule_campaign(campaign_id: str, schedule_type: str, schedule_time: str) -> None:
    if not _scheduler:
        return
    job_id = f"campaign_{campaign_id}"
    if _scheduler.get_job(job_id):
        _scheduler.remove_job(job_id)
    try:
        hour, minute = map(int, schedule_time.split(":"))
    except (ValueError, AttributeError):
        hour, minute = 9, 0
    if schedule_type == "daily":
        trigger = CronTrigger(hour=hour, minute=minute)
    else:
        trigger = CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute)
    _scheduler.add_job(
        _run_campaign, trigger=trigger, args=[campaign_id], id=job_id, replace_existing=True,
    )
    logger.info("Scheduled campaign %s (%s at %02d:%02d)", campaign_id, schedule_type, hour, minute)


@app.post("/api/campaigns")
async def api_create_campaign(req: CampaignRequest):
    if not req.contacts:
        raise HTTPException(400, "contacts list cannot be empty")
    if req.schedule_type not in ("once", "daily", "weekdays"):
        raise HTTPException(400, "schedule_type must be: once | daily | weekdays")

    campaign_id = await create_campaign(
        name=req.name, contacts_json=json.dumps(req.contacts),
        schedule_type=req.schedule_type, schedule_time=req.schedule_time,
        call_delay_seconds=req.call_delay_seconds, system_prompt=req.system_prompt,
        agent_profile_id=req.agent_profile_id,
    )
    campaign = await get_campaign(campaign_id)

    if req.schedule_type == "once":
        asyncio.create_task(_run_campaign(campaign_id))
    else:
        _schedule_campaign(campaign_id, req.schedule_type, req.schedule_time)

    return {"status": "created", "campaign_id": campaign_id, "campaign": campaign}


@app.get("/api/campaigns")
async def api_list_campaigns():
    return await get_all_campaigns()


@app.delete("/api/campaigns/{campaign_id}")
async def api_delete_campaign(campaign_id: str):
    ok = await delete_campaign(campaign_id)
    if not ok:
        raise HTTPException(404, "Campaign not found")
    job_id = f"campaign_{campaign_id}"
    if _scheduler and _scheduler.get_job(job_id):
        _scheduler.remove_job(job_id)
    return {"status": "deleted"}


@app.post("/api/campaigns/{campaign_id}/run")
async def api_run_campaign_now(campaign_id: str):
    campaign = await get_campaign(campaign_id)
    if not campaign:
        raise HTTPException(404, "Campaign not found")
    asyncio.create_task(_run_campaign(campaign_id))
    return {"status": "dispatching", "campaign_id": campaign_id}


@app.patch("/api/campaigns/{campaign_id}/status")
async def api_update_campaign_status(campaign_id: str, req: StatusRequest):
    if req.status not in ("active", "paused", "completed"):
        raise HTTPException(400, "status must be: active | paused | completed")
    ok = await update_campaign_status(campaign_id, req.status)
    if not ok:
        raise HTTPException(404, "Campaign not found")
    job_id = f"campaign_{campaign_id}"
    if req.status == "paused" and _scheduler and _scheduler.get_job(job_id):
        _scheduler.remove_job(job_id)
    elif req.status == "active":
        campaign = await get_campaign(campaign_id)
        if campaign and campaign.get("schedule_type") in ("daily", "weekdays"):
            _schedule_campaign(campaign_id, campaign["schedule_type"], campaign.get("schedule_time", "09:00"))
    return {"status": req.status}
