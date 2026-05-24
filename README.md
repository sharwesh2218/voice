# OutboundAI — Production Voice Calling SaaS

> AI-powered outbound voice calling platform with Gemini Live, LiveKit, and Supabase.

## Architecture

| Component | Technology |
|-----------|-----------|
| Voice AI | Gemini Live (`gemini-3.1-flash-live-preview`) — sub-100ms, native voice |
| Telephony | LiveKit Agents 1.x + Vobiz SIP trunk |
| Backend | FastAPI + Uvicorn |
| Database | Supabase (PostgreSQL) |
| Scheduling | APScheduler (campaigns) |
| Dashboard | Single-file HTML/CSS/JS SPA with Chart.js |
| Deployment | Docker + Coolify |

## Quick Start

### 1. Setup Supabase
Run `supabase_schema.sql` in your Supabase Dashboard → SQL Editor.

### 2. Configure Environment
Copy `.env` and fill in your credentials:
- LiveKit Cloud keys
- Google Gemini API key
- Vobiz SIP trunk details
- Supabase URL + service key

### 3. Run Locally
```bash
pip install -r requirements.txt
# Terminal 1: API server
uvicorn server:app --host 0.0.0.0 --port 8000
# Terminal 2: LiveKit agent worker
python agent.py start
```
Open `http://localhost:8000` for the dashboard.

### 4. Deploy with Docker
```bash
docker build -t outbound-ai .
docker run -p 8000:8000 --env-file .env outbound-ai
```

## File Structure

```
├── agent.py              ← LiveKit worker — Gemini Live voice AI
├── server.py             ← FastAPI backend — REST API + APScheduler
├── db.py                 ← Supabase async DB operations
├── tools.py              ← 9 LLM function tools
├── prompts.py            ← System prompt template
├── start.sh              ← Production startup script
├── Dockerfile            ← Docker build
├── requirements.txt      ← Python dependencies
├── supabase_schema.sql   ← Database schema (run once)
├── .env                  ← Secrets (never commit)
└── ui/
    └── index.html        ← Single-file SPA dashboard
```

## Features

- **Single Call**: Dial any phone number with AI agent
- **Batch CSV**: Upload CSV to call multiple leads
- **Campaigns**: Scheduled mass calling (once/daily/weekdays)
- **CRM**: Per-contact history, memory, and notes
- **Agent Profiles**: Named profiles with different voice, model, prompt, and tools
- **Appointments**: AI books appointments into Supabase + Cal.com
- **Settings (BYOK)**: Bring Your Own Keys — configure everything from the dashboard
- **Live Logs**: Real-time error and info log viewer
- **Charts**: Call volume timeline and outcome distribution
