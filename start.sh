#!/bin/bash
set -e
cd "$(dirname "$0")"

echo "🚀 Starting Outbound Mass Caller..."

# ── In production (Docker/Coolify), env vars are injected by the platform.
# ── .env is ONLY for local development and is NEVER baked into the image.
# ── We use load_dotenv(override=False) in Python, so VPS env vars always win.

echo "📋 Configuration:"
echo "   LiveKit:   ${LIVEKIT_URL:-(not set)}"
echo "   Gemini:    ${GEMINI_MODEL:-gemini-3.1-flash-live-preview}"
echo "   Supabase:  ${SUPABASE_URL:-(not set)}"
echo "   SIP Trunk: ${OUTBOUND_TRUNK_ID:-(not set)}"

# Preflight: fail fast if critical vars are missing
if [ -z "$LIVEKIT_URL" ]; then
    echo "❌ LIVEKIT_URL is not set. Cannot start."
    exit 1
fi
if [ -z "$SUPABASE_URL" ]; then
    echo "❌ SUPABASE_URL is not set. Cannot start."
    exit 1
fi
if [ -z "$GOOGLE_API_KEY" ]; then
    echo "❌ GOOGLE_API_KEY is not set. Cannot start."
    exit 1
fi

echo "✅ All critical env vars present"

echo "🌐 Starting FastAPI server on port 8000..."
uvicorn server:app --host 0.0.0.0 --port 8000 &
SERVER_PID=$!

sleep 2

echo "🤖 Starting LiveKit agent worker..."
python agent.py start

kill $SERVER_PID 2>/dev/null || true
