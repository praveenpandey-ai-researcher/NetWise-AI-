# NetWise AI

Hands-free voice assistant for networking questions. Talk to it, interrupt it, ask a
follow-up: it answers from vendor manuals (Cisco, NETGEAR, TP-Link), with Groq for
speech recognition and generation and ElevenLabs for speech.

How a spoken turn works:

1. The browser records the microphone and runs a small voice detector (Silero VAD) to
   notice when you start and stop talking. Audio is only sent while you talk.
2. The backend transcribes it with Whisper, looks up the manuals and streams the reply.
3. Each sentence is spoken while the rest is still being written. The microphone stays
   open, and talking over the reply stops it.

It does not use the browser's own speech recognition, so it also works where that is
blocked or missing (Brave, Firefox).

- `src/` - FastAPI backend, RAG pipeline, voice post-processing
- `frontend/` - React + Vite UI
- `data/` - source PDF manuals + generated chunk cache (committed; rebuild it after changing a manual)
- `tests/` - backend tests
- `scripts/build_index.py` - builds the chunk cache ahead of time

## Local development

### Backend

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # macOS/Linux

pip install -r requirements.txt

cp .env.example .env            # then fill in GROQ_API_KEY and ELEVENLABS_API_KEY

uvicorn src.api:app --reload --port 8000
```

Check it came up:

```bash
curl http://localhost:8000/api/status
```

### Frontend

```bash
cd frontend
npm install
npm run dev
```

Browsers only allow the microphone on `localhost` or over HTTPS.

### Tests

```bash
pip install -r requirements-dev.txt && pytest
cd frontend && npm test
```

The UI connects to `ws://localhost:8000/ws/chat` automatically when served from
localhost. To point it elsewhere, set `VITE_WS_URL`:

```bash
# frontend/.env
VITE_WS_URL=wss://your-service.onrender.com/ws/chat
```

## Retrieval modes

`RETRIEVAL_MODE` selects how documents are searched:

| Mode | Backends | RSS | Boot | Requirements |
|---|---|---|---|---|
| `bm25` (default) | BM25 only | ~110 MB | <1s | `requirements.txt` |
| `hybrid` | FAISS + BM25 | ~600 MB | ~5s (prebuilt index) | `+ requirements-hybrid.txt`, >=1 GB RAM |

`bm25` is the default because it fits Render's 512 MB free and starter plans.
To enable dense retrieval on a larger plan:

```bash
pip install -r requirements.txt -r requirements-hybrid.txt
python -m scripts.build_index --faiss
RETRIEVAL_MODE=hybrid uvicorn src.api:app
```

## Deploying the backend to Render

The repo includes `render.yaml`, so Render can provision the service from a
blueprint.

1. **Create the service** — Render Dashboard → **New** → **Blueprint** → select
   this repository. Render reads `render.yaml`.
   (For an existing service, point it at this repo/branch instead; the settings
   below match what the blueprint would apply.)

2. **Set the two secrets** when prompted, or under **Environment**:
   - `GROQ_API_KEY` — https://console.groq.com
   - `ELEVENLABS_API_KEY` — https://elevenlabs.io

   These are `sync: false` in the blueprint, so they are never stored in git.
   The service starts without them but every query returns an error.

3. **Deploy.** The build step parses the PDFs and writes the chunk cache; the
   start command binds `$PORT` immediately.

Settings the blueprint applies:

| Setting | Value |
|---|---|
| Build command | `pip install -r requirements.txt && python -m scripts.build_index` |
| Start command | `uvicorn src.api:app --host 0.0.0.0 --port $PORT` |
| Health check path | `/health` |
| `RETRIEVAL_MODE` | `bm25` |

4. **Verify:**

```bash
curl https://<service>.onrender.com/api/status
# {"index":"ready","retrieval_mode":"bm25","groq_key_set":true,...}
```

`index` must read `ready`. `warming_up` means the knowledge base is still
loading; `failed` puts the reason in `error`.

5. **Point the frontend at it** by setting `VITE_WS_URL` in the frontend host's
   build environment (or leave it unset to use the default in `frontend/src/config.js`).

### Notes

- Free instances sleep after 15 minutes idle and take ~30-60s to wake. The UI
  says so while it waits, and then asks the question by itself.
- Do not raise `RETRIEVAL_MODE` to `hybrid` on a 512 MB plan — it will OOM.

## Deploying the frontend to Vercel

The site lives in `frontend/`, **not** the repo root. The root `package.json`
builds the Node/TypeScript backend (`tsc`), which produces JS modules and no
`index.html` - pointing Vercel at the repo root cannot produce a website, which
shows up as a `DEPLOYMENT_NOT_FOUND` 404.

**Recommended:** Vercel Dashboard -> the project -> **Settings** -> **Build and
Deployment** -> set **Root Directory** to `frontend`, then redeploy.

Vercel then auto-detects Vite and picks up `frontend/vercel.json`:

| Setting | Value |
|---|---|
| Root Directory | `frontend` |
| Framework | Vite |
| Build command | `npm run build` |
| Output directory | `dist` |

If you leave Root Directory at the repo root, the root `vercel.json` handles it
instead - it installs and builds `frontend/` and serves `frontend/dist`.

Both configs include an SPA rewrite. Without it, loading `/chat` directly (or
refreshing on it) returns 404, because only `/` exists as a real file.

### Pointing the frontend at a different backend

By default the deployed site connects to `wss://netwise-ai.onrender.com/ws/chat`.
To override, add an environment variable in Vercel (Settings -> Environment
Variables) and redeploy:

```
VITE_WS_URL = wss://your-service.onrender.com/ws/chat
```

`VITE_`-prefixed variables are baked in at build time, so a redeploy is required
after changing them.

## Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness. Answers instantly, even while warming up. |
| `GET /api/status` | Index state, deployed commit, whether API keys are set, and which providers recently refused a request. Look here first if voice stops working. |
| `POST /api/chat` | Non-streaming request/response. Higher latency. |
| `WS /ws/chat` | The live conversation. Used by the UI. |

## WebSocket protocol

Every question has a `turn` number chosen by the client, and everything the server
sends about it carries the same number.

| Client sends | Meaning |
|---|---|
| `hello {history}` | First message. Restores the conversation after a reconnect. |
| `query {turn, query, tts, heard}` | A typed question. `tts: false` for a silent reply. |
| `audio_start {turn, tts, interrupts, heard}` | Speech began. Followed by binary 16 kHz mono PCM16. |
| `audio_end {turn}` / `audio_abort {turn}` | Speech finished / was not speech after all. |
| `cancel {turn, heard}` | Stop the current reply. |
| `reset`, `ping` | New conversation; keep-alive. |

`interrupts` is the turn that was pending or playing when the user began to talk, and
`heard` how many of its sentences they had heard. The rest is dropped from memory.

| Server sends | Meaning |
|---|---|
| `ready {protocol, stt, tts, sample_rate}` | Connected. |
| `transcript {turn, text, continues}` | What was said. `continues` names an earlier turn this one completes. |
| `no_speech {turn}` | Only noise or echo: carry on playing. |
| `stt_unavailable {turn}` | No speech recognition provider answered. |
| `query_received`, `loading_manuals`, `generating_response` | Progress. |
| `response_delta {text}`, `response_generated {response, sources}` | The reply as it is written, then in full. |
| `sentence {index, text, has_audio}` | A sentence is about to be spoken. Without audio, the browser reads it out. |
| binary | `turn` and `sentence` as little-endian uint32, then 24 kHz mono PCM16. |
| `reply_done`, `error {message}`, `pong` | |

For scripts there is a simple form: send only `{"query": "..."}` without `hello`, and
receive one base64 MP3 `audio` message per sentence, then `response_generated`.
