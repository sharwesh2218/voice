"""
server.py — FastAPI backend for the OutboundAI Voice Calling Platform.

Provides REST endpoints for call dispatch, campaign management, appointments,
CRM contacts, agent profiles, settings (BYOK), and system health/logging.
Uses LiveKit for real-time voice agent dispatch and APScheduler for
recurring campaign scheduling.
"""

import os
import certifi

# SSL cert fix — must be before other network imports
os.environ["SSL_CERT_FILE"] = certifi.where()

import csv
import io
import json
import asyncio
import random
import logging
from datetime import datetime
from contextlib import asynccontextmanager
from typing import Optional

from dotenv import load_dotenv
from fastapi import FastAPI, UploadFile, File, Form, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from livekit import api
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import db
from prompts import DEFAULT_SYSTEM_PROMPT, build_prompt

# ---------------------------------------------------------------------------
# Environment & Logging
# ---------------------------------------------------------------------------
# Load .env for LOCAL development only. override=False ensures VPS/Docker
# env vars are NEVER overwritten — they are the single source of truth.
load_dotenv(".env", override=False)

logger = logging.getLogger("outboundai")
logger.setLevel(logging.INFO)
if not logger.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(handler)

# ---------------------------------------------------------------------------
# APScheduler — global scheduler instance
# ---------------------------------------------------------------------------
scheduler = AsyncIOScheduler()


# ---------------------------------------------------------------------------
# LiveKit helpers
# ---------------------------------------------------------------------------
def _lk_api() -> api.LiveKitAPI:
    """Create a new LiveKit API client from environment variables."""
    return api.LiveKitAPI(
        url=os.getenv("LIVEKIT_URL", ""),
        api_key=os.getenv("LIVEKIT_API_KEY", ""),
        api_secret=os.getenv("LIVEKIT_API_SECRET", ""),
    )


async def _dispatch_call(
    phone_number: str,
    lead_name: str = "",
    business_name: str = "",
    service_type: str = "",
    system_prompt: Optional[str] = None,
    agent_profile_id: Optional[str] = None,
) -> dict:
    """
    Dispatch a single outbound call via LiveKit agent.

    Creates a unique room and dispatches the 'outbound-caller' agent with
    metadata containing all call context.
    """
    phone_clean = phone_number.strip()
    if not phone_clean.startswith("+"):
        raise ValueError("Phone number must start with '+' and a country code.")

    room_name = f"call-{phone_clean.replace('+', '')}-{random.randint(1000, 9999)}"

    metadata = json.dumps({
        "phone_number": phone_clean,
        "lead_name": lead_name or "",
        "business_name": business_name or "",
        "service_type": service_type or "",
        "system_prompt": system_prompt or "",
        "agent_profile_id": agent_profile_id or "",
    })

    lk = _lk_api()
    try:
        dispatch_request = api.CreateAgentDispatchRequest(
            agent_name="outbound-caller",
            room=room_name,
            metadata=metadata,
        )
        dispatch = await lk.agent_dispatch.create_dispatch(dispatch_request)
        logger.info("Dispatched call to %s — room=%s dispatch_id=%s", phone_clean, room_name, dispatch.id)
        return {
            "status": "dispatched",
            "room": room_name,
            "dispatch_id": dispatch.id,
            "phone_number": phone_clean,
        }
    except Exception as exc:
        logger.error("Dispatch failed for %s: %s", phone_clean, exc)
        await db.log_error("dispatch", f"Call dispatch failed for {phone_clean}", str(exc))
        raise
    finally:
        await lk.aclose()


# ---------------------------------------------------------------------------
# Campaign run logic
# ---------------------------------------------------------------------------
async def _run_campaign(campaign_id: str) -> None:
    """
    Execute a campaign run: iterate through all contacts, dispatch calls
    sequentially with a configurable delay, and update run statistics.
    """
    try:
        campaign = await db.get_campaign(campaign_id)
        if not campaign:
            logger.warning("Campaign %s not found, skipping run.", campaign_id)
            return

        if campaign.get("status") == "paused":
            logger.info("Campaign %s is paused, skipping run.", campaign_id)
            return

        contacts = json.loads(campaign.get("contacts_json", "[]"))
        delay = campaign.get("call_delay_seconds", 3)
        custom_prompt = campaign.get("system_prompt")
        profile_id = campaign.get("agent_profile_id")

        dispatched = 0
        failed = 0

        logger.info("Running campaign '%s' (%s) — %d contacts", campaign.get("name"), campaign_id, len(contacts))

        for i, contact in enumerate(contacts):
            # Re-check status in case it was paused mid-run
            current = await db.get_campaign(campaign_id)
            if current and current.get("status") == "paused":
                logger.info("Campaign %s paused mid-run after %d dispatches.", campaign_id, dispatched)
                break

            phone = contact.get("phone_number", "").strip()
            if not phone:
                failed += 1
                continue

            try:
                await _dispatch_call(
                    phone_number=phone,
                    lead_name=contact.get("lead_name", ""),
                    business_name=contact.get("business_name", ""),
                    service_type=contact.get("service_type", ""),
                    system_prompt=custom_prompt,
                    agent_profile_id=profile_id,
                )
                dispatched += 1
            except Exception as exc:
                failed += 1
                await db.log_error(
                    "campaign",
                    f"Campaign {campaign_id}: failed to dispatch to {phone}",
                    str(exc),
                )

            # Delay between calls (skip after last contact)
            if i < len(contacts) - 1:
                await asyncio.sleep(delay)

        await db.update_campaign_run_stats(campaign_id, dispatched, failed)
        logger.info(
            "Campaign '%s' completed — dispatched=%d failed=%d",
            campaign.get("name"), dispatched, failed,
        )

    except Exception as exc:
        logger.error("Campaign run error (%s): %s", campaign_id, exc)
        await db.log_error("campaign", f"Campaign run error: {campaign_id}", str(exc))


def _schedule_campaign(campaign: dict) -> None:
    """
    Register or update an APScheduler job for a recurring campaign.
    Handles 'daily' and 'weekdays' schedule types.
    """
    campaign_id = campaign["id"]
    job_id = f"campaign-{campaign_id}"
    schedule_type = campaign.get("schedule_type", "once")
    schedule_time = campaign.get("schedule_time", "09:00")

    # Remove existing job if present
    if scheduler.get_job(job_id):
        scheduler.remove_job(job_id)

    if schedule_type == "once":
        # 'once' campaigns are triggered manually or on creation — no recurring job
        return

    try:
        hour, minute = map(int, schedule_time.split(":"))
    except (ValueError, AttributeError):
        hour, minute = 9, 0

    if schedule_type == "daily":
        scheduler.add_job(
            _run_campaign,
            "cron",
            hour=hour,
            minute=minute,
            args=[campaign_id],
            id=job_id,
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("Scheduled campaign '%s' daily at %02d:%02d", campaign.get("name"), hour, minute)

    elif schedule_type == "weekdays":
        scheduler.add_job(
            _run_campaign,
            "cron",
            day_of_week="mon-fri",
            hour=hour,
            minute=minute,
            args=[campaign_id],
            id=job_id,
            replace_existing=True,
            misfire_grace_time=300,
        )
        logger.info("Scheduled campaign '%s' weekdays at %02d:%02d", campaign.get("name"), hour, minute)


async def _load_scheduled_campaigns() -> None:
    """Load all active recurring campaigns from the DB and register scheduler jobs."""
    try:
        campaigns = await db.get_all_campaigns()
        count = 0
        for c in campaigns:
            if c.get("status") in ("active", "completed") and c.get("schedule_type") in ("daily", "weekdays"):
                _schedule_campaign(c)
                count += 1
        logger.info("Loaded %d scheduled campaigns from database.", count)
    except Exception as exc:
        logger.error("Failed to load scheduled campaigns: %s", exc)


# ---------------------------------------------------------------------------
# Lifespan — startup / shutdown
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup
    logger.info("🚀 OutboundAI server starting up...")
    db.init_db()
    scheduler.start()
    await _load_scheduled_campaigns()
    logger.info("✅ Server ready")
    yield
    # Shutdown
    scheduler.shutdown(wait=False)
    logger.info("🛑 Server shutting down")


# ---------------------------------------------------------------------------
# FastAPI App
# ---------------------------------------------------------------------------
app = FastAPI(
    title="OutboundAI Voice Platform",
    version="1.0.0",
    lifespan=lifespan,
)

# CORS — allow all origins for dashboard/UI access
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Mount static UI files
ui_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
if os.path.isdir(ui_dir):
    app.mount("/ui", StaticFiles(directory=ui_dir, html=True), name="ui")


# ---------------------------------------------------------------------------
# Pydantic Models
# ---------------------------------------------------------------------------
class DispatchRequest(BaseModel):
    phone_number: str
    lead_name: Optional[str] = ""
    business_name: Optional[str] = ""
    service_type: Optional[str] = ""
    system_prompt: Optional[str] = None
    agent_profile_id: Optional[str] = None


class CampaignCreateRequest(BaseModel):
    name: str
    contacts_json: str
    schedule_type: str = "once"
    schedule_time: str = "09:00"
    call_delay_seconds: int = 3
    system_prompt: Optional[str] = None
    agent_profile_id: Optional[str] = None


class SettingsUpdateRequest(BaseModel):
    settings: dict


class PromptUpdateRequest(BaseModel):
    prompt: str


class NotesUpdateRequest(BaseModel):
    notes: str


class ContactMemoryRequest(BaseModel):
    insight: str


class AgentProfileCreateRequest(BaseModel):
    name: str
    voice: str = "Aoede"
    model: str = "gemini-3.1-flash-live-preview"
    system_prompt: Optional[str] = None
    enabled_tools: str = "[]"
    is_default: bool = False


class AgentProfileUpdateRequest(BaseModel):
    name: Optional[str] = None
    voice: Optional[str] = None
    model: Optional[str] = None
    system_prompt: Optional[str] = None
    enabled_tools: Optional[str] = None
    is_default: Optional[bool] = None


# ---------------------------------------------------------------------------
# Routes — Root
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
async def root_redirect():
    """Redirect root to the dashboard UI."""
    return RedirectResponse(url="/ui/index.html")


# ---------------------------------------------------------------------------
# Routes — Health
# ---------------------------------------------------------------------------
@app.get("/api/health")
async def health_check():
    return {
        "status": "ok",
        "timestamp": datetime.now().isoformat(),
        "version": "1.0.0",
    }


# ---------------------------------------------------------------------------
# Routes — Call Dispatch
# ---------------------------------------------------------------------------
@app.post("/api/dispatch")
async def dispatch_call(req: DispatchRequest):
    """Dispatch a single outbound call."""
    try:
        result = await _dispatch_call(
            phone_number=req.phone_number,
            lead_name=req.lead_name or "",
            business_name=req.business_name or "",
            service_type=req.service_type or "",
            system_prompt=req.system_prompt,
            agent_profile_id=req.agent_profile_id,
        )
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Dispatch failed: {exc}")


@app.post("/api/batch")
async def batch_dispatch(
    file: UploadFile = File(...),
    call_delay: float = Form(3.0),
    system_prompt: Optional[str] = Form(None),
    agent_profile_id: Optional[str] = Form(None),
):
    """
    Batch dispatch calls from a CSV file.

    Expected CSV columns: phone_number, lead_name, business_name, service_type
    Dispatches calls sequentially with a configurable delay between each.
    """
    try:
        content = await file.read()
        text = content.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))

        results = []
        for i, row in enumerate(reader):
            phone = row.get("phone_number", "").strip()
            if not phone:
                results.append({"row": i + 1, "status": "skipped", "reason": "missing phone_number"})
                continue

            try:
                result = await _dispatch_call(
                    phone_number=phone,
                    lead_name=row.get("lead_name", "").strip(),
                    business_name=row.get("business_name", "").strip(),
                    service_type=row.get("service_type", "").strip(),
                    system_prompt=system_prompt,
                    agent_profile_id=agent_profile_id,
                )
                results.append({"row": i + 1, **result})
            except Exception as exc:
                results.append({"row": i + 1, "status": "failed", "phone_number": phone, "error": str(exc)})

            # Delay between dispatches (skip after last)
            if call_delay > 0:
                await asyncio.sleep(call_delay)

        dispatched = sum(1 for r in results if r.get("status") == "dispatched")
        failed = sum(1 for r in results if r.get("status") in ("failed", "skipped"))

        return {
            "total": len(results),
            "dispatched": dispatched,
            "failed": failed,
            "results": results,
        }

    except Exception as exc:
        await db.log_error("batch", "Batch dispatch failed", str(exc))
        raise HTTPException(status_code=500, detail=f"Batch dispatch failed: {exc}")


# ---------------------------------------------------------------------------
# Routes — Campaigns
# ---------------------------------------------------------------------------
@app.get("/api/campaigns")
async def list_campaigns():
    """List all campaigns."""
    try:
        campaigns = await db.get_all_campaigns()
        return {"campaigns": campaigns}
    except Exception as exc:
        await db.log_error("campaigns", "Failed to list campaigns", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/campaigns")
async def create_campaign(req: CampaignCreateRequest):
    """Create a new campaign and optionally schedule it."""
    try:
        # Validate contacts JSON
        contacts = json.loads(req.contacts_json)
        if not isinstance(contacts, list):
            raise ValueError("contacts_json must be a JSON array")

        campaign_id = await db.create_campaign(
            name=req.name,
            contacts_json=req.contacts_json,
            schedule_type=req.schedule_type,
            schedule_time=req.schedule_time,
            call_delay_seconds=req.call_delay_seconds,
            system_prompt=req.system_prompt,
            agent_profile_id=req.agent_profile_id,
        )

        # Schedule recurring campaigns
        if req.schedule_type in ("daily", "weekdays"):
            campaign = await db.get_campaign(campaign_id)
            if campaign:
                _schedule_campaign(campaign)

        return {"id": campaign_id, "status": "created"}

    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="Invalid contacts_json — must be valid JSON array")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        await db.log_error("campaigns", "Failed to create campaign", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/campaigns/{campaign_id}")
async def get_campaign(campaign_id: str):
    """Get a single campaign by ID."""
    try:
        campaign = await db.get_campaign(campaign_id)
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return campaign
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/campaigns/{campaign_id}")
async def delete_campaign(campaign_id: str):
    """Delete a campaign and remove its scheduler job."""
    try:
        # Remove scheduler job if exists
        job_id = f"campaign-{campaign_id}"
        if scheduler.get_job(job_id):
            scheduler.remove_job(job_id)

        deleted = await db.delete_campaign(campaign_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Campaign not found")
        return {"status": "deleted"}
    except HTTPException:
        raise
    except Exception as exc:
        await db.log_error("campaigns", f"Failed to delete campaign {campaign_id}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/campaigns/{campaign_id}/run")
async def run_campaign(campaign_id: str):
    """Manually trigger a campaign run (async in background)."""
    try:
        campaign = await db.get_campaign(campaign_id)
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")

        # Run in background so the API returns immediately
        asyncio.create_task(_run_campaign(campaign_id))
        return {"status": "started", "campaign_id": campaign_id}

    except HTTPException:
        raise
    except Exception as exc:
        await db.log_error("campaigns", f"Failed to start campaign {campaign_id}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/campaigns/{campaign_id}/pause")
async def pause_campaign(campaign_id: str):
    """Pause a running or scheduled campaign."""
    try:
        campaign = await db.get_campaign(campaign_id)
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")

        await db.update_campaign_status(campaign_id, "paused")

        # Pause scheduler job
        job_id = f"campaign-{campaign_id}"
        if scheduler.get_job(job_id):
            scheduler.pause_job(job_id)

        return {"status": "paused"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/campaigns/{campaign_id}/resume")
async def resume_campaign(campaign_id: str):
    """Resume a paused campaign."""
    try:
        campaign = await db.get_campaign(campaign_id)
        if not campaign:
            raise HTTPException(status_code=404, detail="Campaign not found")

        await db.update_campaign_status(campaign_id, "active")

        # Resume scheduler job
        job_id = f"campaign-{campaign_id}"
        if scheduler.get_job(job_id):
            scheduler.resume_job(job_id)
        elif campaign.get("schedule_type") in ("daily", "weekdays"):
            # Re-register if job was removed
            refreshed = await db.get_campaign(campaign_id)
            if refreshed:
                _schedule_campaign(refreshed)

        return {"status": "resumed"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — Appointments
# ---------------------------------------------------------------------------
@app.get("/api/appointments")
async def list_appointments(date: Optional[str] = Query(None)):
    """List appointments, optionally filtered by date (YYYY-MM-DD)."""
    try:
        appointments = await db.get_all_appointments(date_filter=date)
        return {"appointments": appointments}
    except Exception as exc:
        await db.log_error("appointments", "Failed to list appointments", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/appointments/{appointment_id}/cancel")
async def cancel_appointment(appointment_id: str):
    """Cancel a booked appointment."""
    try:
        cancelled = await db.cancel_appointment(appointment_id)
        if not cancelled:
            raise HTTPException(status_code=404, detail="Appointment not found or already cancelled")
        return {"status": "cancelled"}
    except HTTPException:
        raise
    except Exception as exc:
        await db.log_error("appointments", f"Failed to cancel appointment {appointment_id}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — Call Logs
# ---------------------------------------------------------------------------
@app.get("/api/calls")
async def list_calls(page: int = Query(1, ge=1), limit: int = Query(20, ge=1, le=100)):
    """Get paginated call logs."""
    try:
        calls = await db.get_all_calls(page=page, limit=limit)
        return {"calls": calls, "page": page, "limit": limit}
    except Exception as exc:
        await db.log_error("calls", "Failed to list calls", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.put("/api/calls/{call_id}/notes")
async def update_call_notes(call_id: str, req: NotesUpdateRequest):
    """Update notes on a call log entry."""
    try:
        updated = await db.update_call_notes(call_id, req.notes)
        if not updated:
            raise HTTPException(status_code=404, detail="Call not found")
        return {"status": "updated"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — CRM / Contacts
# ---------------------------------------------------------------------------
@app.get("/api/contacts")
async def list_contacts():
    """Get aggregated contact list from call logs."""
    try:
        contacts = await db.get_contacts()
        return {"contacts": contacts}
    except Exception as exc:
        await db.log_error("contacts", "Failed to list contacts", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/contacts/{phone}/history")
async def contact_history(phone: str):
    """Get full call and appointment history for a phone number."""
    try:
        calls = await db.get_calls_by_phone(phone)
        appointments = await db.get_appointments_by_phone(phone)
        memory = await db.get_contact_memory(phone)
        return {
            "phone_number": phone,
            "calls": calls,
            "appointments": appointments,
            "memory": memory,
        }
    except Exception as exc:
        await db.log_error("contacts", f"Failed to get history for {phone}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.get("/api/contacts/{phone}/memory")
async def get_contact_memory(phone: str):
    """Get stored memories/insights for a contact."""
    try:
        memory = await db.get_contact_memory(phone)
        return {"phone_number": phone, "memory": memory}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/contacts/{phone}/memory")
async def add_contact_memory(phone: str, req: ContactMemoryRequest):
    """Add a memory/insight for a contact."""
    try:
        await db.add_contact_memory(phone, req.insight)
        return {"status": "added"}
    except Exception as exc:
        await db.log_error("contacts", f"Failed to add memory for {phone}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — Agent Profiles
# ---------------------------------------------------------------------------
@app.get("/api/profiles")
async def list_profiles():
    """List all agent profiles."""
    try:
        profiles = await db.get_all_agent_profiles()
        return {"profiles": profiles}
    except Exception as exc:
        await db.log_error("profiles", "Failed to list profiles", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/profiles")
async def create_profile(req: AgentProfileCreateRequest):
    """Create a new agent profile."""
    try:
        profile_id = await db.create_agent_profile(
            name=req.name,
            voice=req.voice,
            model=req.model,
            system_prompt=req.system_prompt,
            enabled_tools=req.enabled_tools,
            is_default=req.is_default,
        )
        return {"id": profile_id, "status": "created"}
    except Exception as exc:
        await db.log_error("profiles", "Failed to create profile", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.put("/api/profiles/{profile_id}")
async def update_profile(profile_id: str, req: AgentProfileUpdateRequest):
    """Update an existing agent profile."""
    try:
        updates = {k: v for k, v in req.model_dump().items() if v is not None}
        if "is_default" in updates:
            updates["is_default"] = 1 if updates["is_default"] else 0
        if not updates:
            raise HTTPException(status_code=400, detail="No fields to update")

        updated = await db.update_agent_profile(profile_id, updates)
        if not updated:
            raise HTTPException(status_code=404, detail="Profile not found")
        return {"status": "updated"}
    except HTTPException:
        raise
    except Exception as exc:
        await db.log_error("profiles", f"Failed to update profile {profile_id}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/profiles/{profile_id}")
async def delete_profile(profile_id: str):
    """Delete an agent profile."""
    try:
        deleted = await db.delete_agent_profile(profile_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Profile not found")
        return {"status": "deleted"}
    except HTTPException:
        raise
    except Exception as exc:
        await db.log_error("profiles", f"Failed to delete profile {profile_id}", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/profiles/{profile_id}/default")
async def set_default_profile(profile_id: str):
    """Set an agent profile as the default."""
    try:
        profile = await db.get_agent_profile(profile_id)
        if not profile:
            raise HTTPException(status_code=404, detail="Profile not found")
        await db.set_default_agent_profile(profile_id)
        return {"status": "default_set"}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — Settings (BYOK)
# ---------------------------------------------------------------------------
@app.get("/api/settings")
async def get_settings():
    """
    Get all settings. Sensitive keys are masked — only a 'configured'
    boolean is returned instead of the actual value.
    """
    try:
        settings = await db.get_all_settings()
        return {"settings": settings}
    except Exception as exc:
        await db.log_error("settings", "Failed to get settings", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/settings")
async def save_settings(req: SettingsUpdateRequest):
    """Save multiple settings at once."""
    try:
        await db.save_settings(req.settings)
        return {"status": "saved"}
    except Exception as exc:
        await db.log_error("settings", "Failed to save settings", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — Stats
# ---------------------------------------------------------------------------
@app.get("/api/stats")
async def get_stats():
    """Get dashboard statistics (call counts, booking rate, timeline, etc.)."""
    try:
        stats = await db.get_stats()
        return stats
    except Exception as exc:
        await db.log_error("stats", "Failed to get stats", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — System Prompt
# ---------------------------------------------------------------------------
@app.get("/api/prompt")
async def get_prompt():
    """Get the current system prompt (custom or default)."""
    try:
        custom = await db.get_setting("SYSTEM_PROMPT", "")
        return {
            "prompt": custom if custom else DEFAULT_SYSTEM_PROMPT,
            "is_custom": bool(custom),
            "default_prompt": DEFAULT_SYSTEM_PROMPT,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.post("/api/prompt")
async def save_prompt(req: PromptUpdateRequest):
    """Save a custom system prompt."""
    try:
        await db.set_setting("SYSTEM_PROMPT", req.prompt)
        return {"status": "saved"}
    except Exception as exc:
        await db.log_error("prompt", "Failed to save prompt", str(exc))
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Routes — Logs
# ---------------------------------------------------------------------------
@app.get("/api/logs")
async def get_logs(
    level: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    limit: int = Query(200, ge=1, le=1000),
):
    """Get filtered system logs."""
    try:
        logs = await db.get_logs(level=level, source=source, limit=limit)
        return {"logs": logs}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


@app.delete("/api/logs")
async def clear_logs():
    """Clear all system logs."""
    try:
        await db.clear_errors()
        return {"status": "cleared"}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "server:app",
        host="0.0.0.0",
        port=int(os.getenv("PORT", "8000")),
        reload=False,
        log_level="info",
    )
