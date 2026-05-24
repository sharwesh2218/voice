import asyncio
import json
import logging
import os
import ssl
import certifi
from typing import Optional

from dotenv import load_dotenv

# Patch SSL before any network import
_orig_ssl = ssl.create_default_context
def _certifi_ssl(purpose=ssl.Purpose.SERVER_AUTH, **kwargs):
    if not kwargs.get('cafile') and not kwargs.get('capath') and not kwargs.get('cadata'):
        kwargs['cafile'] = certifi.where()
    return _orig_ssl(purpose, **kwargs)
ssl.create_default_context = _certifi_ssl

from livekit import agents, api, rtc
from livekit.agents import Agent, AgentSession, RoomInputOptions
try:
    from livekit.agents import RoomOptions as _RoomOptions
    _HAS_ROOM_OPTIONS = True
except ImportError:
    _HAS_ROOM_OPTIONS = False
from livekit.plugins import silero
from livekit.plugins import google

from db import init_db, log_error, get_enabled_tools, get_agent_profile
from prompts import build_prompt
from tools import AppointmentTools

# Load .env for LOCAL development only. override=False ensures VPS/Docker
# env vars are NEVER overwritten — they are the single source of truth.
load_dotenv('.env', override=False)
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger('outbound-agent')

SIP_DOMAIN = os.getenv('VOBIZ_SIP_DOMAIN', '')


async def _log(level: str, msg: str, detail: str = '') -> None:
    """Unified logging helper — writes to both stdlib logger and DB."""
    if level == 'info':      logger.info(msg)
    elif level == 'warning': logger.warning(msg)
    else:                    logger.error(msg)
    try:
        await log_error('agent', msg, detail, level)
    except Exception:
        pass


def load_db_settings_to_env() -> None:
    """Load Supabase settings table into os.environ ONLY for keys not already set.

    VPS/Docker env vars are the single source of truth and are NEVER overwritten.
    DB settings only fill gaps (e.g., keys saved from the dashboard BYOK page
    that aren't set at the VPS level).
    """
    url = os.getenv('SUPABASE_URL', '')
    key = os.getenv('SUPABASE_SERVICE_KEY', '')
    if not url or not key:
        return
    try:
        from supabase import create_client
        client = create_client(url, key)
        result = client.table('settings').select('key, value').execute()
        loaded = 0
        for row in (result.data or []):
            k, v = row.get('key', ''), row.get('value', '')
            if v and k not in os.environ:
                os.environ[k] = v
                loaded += 1
        if loaded:
            logger.info('Loaded %d settings from DB (gap-fill only, no overrides)', loaded)
    except Exception as exc:
        logger.warning('Could not load settings from Supabase: %s', exc)


# ---------------------------------------------------------------------------
# Agent class
# ---------------------------------------------------------------------------

class OutboundAgent(Agent):
    """LiveKit Agent for outbound AI voice calls.

    Accepts dynamic instructions and tool definitions so each call can
    have its own persona, prompt, and enabled tool-set.
    """

    def __init__(
        self,
        *,
        instructions: str,
        tools: Optional[list] = None,
    ) -> None:
        super().__init__(
            instructions=instructions,
            tools=tools or [],
        )


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

async def entrypoint(ctx: agents.JobContext) -> None:
    """Main entrypoint called by the LiveKit worker for every dispatched job."""

    await _log('info', f'Job started — room={ctx.room.name}')

    # ------------------------------------------------------------------
    # 1. Parse job metadata
    # ------------------------------------------------------------------
    raw_meta = ctx.job.metadata or '{}'
    try:
        meta = json.loads(raw_meta)
    except json.JSONDecodeError:
        await _log('error', 'Invalid job metadata JSON', raw_meta)
        meta = {}

    phone_number: str = meta.get('phone_number', '')
    lead_name: str = meta.get('lead_name', 'there')
    business_name: str = meta.get('business_name', '')
    service_type: str = meta.get('service_type', '')
    custom_prompt: str = meta.get('system_prompt', '')
    agent_profile_id: Optional[str] = meta.get('agent_profile_id')

    await _log(
        'info',
        f'Call params — phone={phone_number}, lead={lead_name}, '
        f'business={business_name}, profile={agent_profile_id}',
    )

    # ------------------------------------------------------------------
    # 2. Load agent profile (if provided)
    # ------------------------------------------------------------------
    voice_name: str = os.getenv('GEMINI_TTS_VOICE', 'Aoede')
    model_name: str = os.getenv('GEMINI_MODEL', 'gemini-3.1-flash-live-preview')
    enabled_tools: list[str] = []
    profile: Optional[dict] = None

    if agent_profile_id:
        try:
            profile = await get_agent_profile(agent_profile_id)
        except Exception as exc:
            await _log('warning', f'Failed to load agent profile {agent_profile_id}', str(exc))

    if profile:
        voice_name = profile.get('voice', voice_name)
        model_name = profile.get('model', model_name)
        if profile.get('system_prompt'):
            custom_prompt = profile['system_prompt']
        if profile.get('enabled_tools'):
            enabled_tools = profile['enabled_tools']
        await _log('info', f'Loaded profile — voice={voice_name}, model={model_name}')

    # ------------------------------------------------------------------
    # 3. Resolve enabled tools & build tool list
    # ------------------------------------------------------------------
    if not enabled_tools:
        try:
            enabled_tools = await get_enabled_tools()
        except Exception as exc:
            await _log('warning', 'Could not fetch enabled tools from DB', str(exc))
            enabled_tools = []

    appointment_tools = AppointmentTools(ctx, phone_number, lead_name)
    tool_list = appointment_tools.build_tool_list(enabled_tools)

    await _log('info', f'Enabled tools ({len(tool_list)}): {enabled_tools}')

    # ------------------------------------------------------------------
    # 4. Build system prompt
    # ------------------------------------------------------------------
    system_prompt = build_prompt(
        lead_name=lead_name,
        business_name=business_name,
        service_type=service_type,
        custom_prompt=custom_prompt,
    )

    # ------------------------------------------------------------------
    # 5. Configure LLM / realtime model
    # ------------------------------------------------------------------
    use_gemini_realtime = os.getenv('USE_GEMINI_REALTIME', 'true').lower() == 'true'

    stt = None
    tts = None
    llm_instance = None

    if use_gemini_realtime:
        # Gemini Live — native multimodal voice, sub-100ms latency,
        # no separate STT/TTS needed.
        await _log('info', f'Using Gemini Live realtime — model={model_name}, voice={voice_name}')
        llm_instance = google.LiveAPIModel(
            model=model_name,
            voice=voice_name,
            instructions=system_prompt,
            api_key=os.getenv('GOOGLE_API_KEY', ''),
        )
    else:
        # Pipeline fallback: Google LLM + Deepgram STT + Google TTS
        await _log('info', 'Using pipeline mode (Google LLM + Deepgram STT + Google TTS)')
        try:
            from livekit.plugins import deepgram
            stt = deepgram.STT()
        except Exception as exc:
            await _log('error', 'Failed to initialise Deepgram STT', str(exc))
            raise

        tts = google.TTS(voice=voice_name)
        llm_instance = google.LLM(
            model=os.getenv('GEMINI_MODEL', 'gemini-2.0-flash'),
            api_key=os.getenv('GOOGLE_API_KEY', ''),
        )

    # ------------------------------------------------------------------
    # 6. Create and start the AgentSession
    # ------------------------------------------------------------------
    agent = OutboundAgent(instructions=system_prompt, tools=tool_list)

    session_kwargs: dict = {
        'vad': silero.VAD.load(),
    }

    if not use_gemini_realtime:
        # Pipeline mode needs explicit STT/TTS/LLM on the session
        session_kwargs['stt'] = stt
        session_kwargs['tts'] = tts
        session_kwargs['llm'] = llm_instance
    else:
        # Realtime mode — the model handles voice natively
        session_kwargs['llm'] = llm_instance

    session = AgentSession(**session_kwargs)

    # Connect to the room
    await ctx.connect()

    room_input_opts = RoomInputOptions(
        # noise_cancellation=noise_cancellation.BVCTelephony(),
    )

    await session.start(
        agent=agent,
        room=ctx.room,
        room_input_options=room_input_opts,
    )

    await _log('info', 'AgentSession started')

    # ------------------------------------------------------------------
    # 7. Dial out via SIP if phone number provided
    # ------------------------------------------------------------------
    if phone_number:
        trunk_id = os.getenv('OUTBOUND_TRUNK_ID', '')
        if not trunk_id:
            await _log('error', 'OUTBOUND_TRUNK_ID not set — cannot dial')
        else:
            # Check if a SIP participant is already in the room
            sip_already_present = any(
                'sip_' in p.identity or 'sip-' in p.identity
                for p in ctx.room.remote_participants.values()
            )

            if sip_already_present:
                await _log('info', 'SIP participant already in room — skipping dial')
            else:
                await _log('info', f'Dialing out — phone={phone_number}, trunk={trunk_id}')

                try:
                    await ctx.api.sip.create_sip_participant(
                        api.CreateSIPParticipantRequest(
                            sip_trunk_id=trunk_id,
                            sip_call_to=phone_number,
                            room_name=ctx.room.name,
                            participant_name=f'caller-{phone_number}',
                            participant_identity=f'sip_{phone_number}',
                            wait_until_answered=True,
                        )
                    )
                    await _log('info', 'SIP dial request sent — call answered')
                except Exception as exc:
                    await _log('error', f'SIP dial failed: {exc}', str(exc))

    # ------------------------------------------------------------------
    # 8. Wait for the remote participant, then greet
    # ------------------------------------------------------------------
    async def _wait_for_participant(timeout: float = 60.0) -> Optional[rtc.RemoteParticipant]:
        """Wait until a non-agent remote participant joins the room."""
        # Check existing participants first
        for p in ctx.room.remote_participants.values():
            return p

        # Otherwise wait for the event
        future: asyncio.Future[rtc.RemoteParticipant] = asyncio.get_event_loop().create_future()

        def _on_join(participant: rtc.RemoteParticipant):
            if not future.done():
                future.set_result(participant)

        ctx.room.on('participant_connected', _on_join)
        try:
            return await asyncio.wait_for(future, timeout=timeout)
        except asyncio.TimeoutError:
            await _log('warning', 'Timed out waiting for remote participant')
            return None
        finally:
            ctx.room.off('participant_connected', _on_join)

    participant = await _wait_for_participant()
    if participant:
        await _log('info', f'Participant connected: {participant.identity}')
        # Small delay to let media tracks stabilise
        await asyncio.sleep(0.5)
        # Generate the initial greeting so the AI speaks first
        try:
            await session.generate_reply()
            await _log('info', 'Initial greeting generated')
        except Exception as exc:
            await _log('warning', f'Failed to generate initial greeting: {exc}', str(exc))
    else:
        await _log('warning', 'No participant joined — session will idle')


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

if __name__ == '__main__':
    load_db_settings_to_env()
    init_db()
    agents.cli.run_app(
        agents.WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name='outbound-caller',
        ),
    )
