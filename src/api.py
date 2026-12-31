import asyncio
import base64
import logging
import os
import traceback
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from src.config import config, validate_config
from src.cooldowns import cooldowns
from src.llm.groq_client import get_llm
from src.pipeline.orchestrator import get_orchestrator
from src.pipeline.voice_connection import VoiceConnection, describe_failure
from src.voice.transcriber import Transcriber, get_groq_client
from src.voice.tts_integration import get_async_client

logger = logging.getLogger("netwise.api")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


class WarmupState:
    """Tracks background index construction so requests can report readiness"""

    def __init__(self):
        self.task: asyncio.Task | None = None
        self.ready: bool = False
        self.error: str | None = None

    @property
    def status(self) -> str:
        if self.ready:
            return "ready"
        if self.error:
            return "failed"
        return "warming_up"

    async def wait(self, timeout: float) -> bool:
        """
        Give the index up to `timeout` seconds to load.

        Returns whether it has settled. A failed build counts: the assistant can
        still answer from general knowledge, so there is no point holding it up.
        """
        if self.task and not self.task.done():
            await asyncio.wait({self.task}, timeout=timeout)
        return self.task is None or self.task.done()


warmup = WarmupState()
transcriber = Transcriber()


def _create_clients() -> None:
    """
    Set up the provider clients before anybody needs them.

    Loading certificates and building the clients takes over a second on a small
    instance, which the first visitor would otherwise hear as silence.
    """
    try:
        if config.groq.api_key:
            get_groq_client()
            get_llm(streaming=True, max_retries=0)
        if config.elevenlabs.api_key:
            get_async_client()
    except Exception as e:
        logger.warning("Could not prepare the provider clients: %s", e)


async def _build_index() -> None:
    """Load and index the knowledge base off the startup path"""
    orchestrator = get_orchestrator()
    try:
        # Indexing is CPU-bound and blocks the event loop; run it in a worker
        # thread so health checks and WebSocket handshakes stay responsive.
        await asyncio.to_thread(orchestrator.initialize_sync)
        await asyncio.to_thread(_create_clients)
        warmup.ready = orchestrator.is_initialized
        if not warmup.ready:
            warmup.error = "No documents were indexed"
        logger.info("Knowledge base warm-up finished: %s", warmup.status)
    except Exception as e:
        warmup.error = str(e)
        logger.error("Knowledge base warm-up failed: %s\n%s", e, traceback.format_exc())


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Application lifespan.

    Uvicorn binds its listening socket only after this startup phase completes,
    so indexing must NOT be awaited here - a ~2 minute blocking build is what
    made Render report "no open ports detected" and fail the deploy. The index
    is built in the background and the port opens immediately.
    """
    for problem in validate_config(require_tts=True):
        logger.warning("Config: %s", problem)

    logger.info(
        "Starting NetWise AI backend (retrieval_mode=%s, port=%s)",
        config.rag.retrieval_mode,
        config.server.port,
    )

    warmup.task = asyncio.create_task(_build_index())

    yield

    if warmup.task and not warmup.task.done():
        warmup.task.cancel()


app = FastAPI(title="Voice AI Backend", lifespan=lifespan)

# Allow CORS for React frontend. Set ALLOWED_ORIGINS to a comma-separated list
# in production; "*" cannot be combined with credentialed requests.
_origins = config.server.allowed_origins
_allow_credentials = _origins != ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    query: str
    enable_tts: bool = True


class ChatResponse(BaseModel):
    response: str
    audio_base64: str | None = None


@app.get("/")
async def root():
    """Render's health check target - answers instantly, even while warming up"""
    return {"service": "NetWise AI", "status": "ok", "index": warmup.status}


@app.get("/health")
async def health():
    """Liveness probe"""
    return {"status": "ok", "index": warmup.status}


@app.get("/api/status")
async def status():
    """Readiness detail, useful for debugging a deploy"""
    return {
        "index": warmup.status,
        "error": warmup.error,
        "retrieval_mode": config.rag.retrieval_mode,
        "model": config.groq.model,
        "groq_key_set": bool(config.groq.api_key),
        "elevenlabs_key_set": bool(config.elevenlabs.api_key),
        # Providers that recently refused a request (rate limit, no credit, bad key).
        # If voice stops working, look here first.
        "resting_providers": cooldowns.resting(),
        "commit": os.getenv("RENDER_GIT_COMMIT", "")[:7] or None,
    }


@app.post("/api/chat", response_model=ChatResponse)
async def chat_endpoint(request: ChatRequest):
    """Legacy REST endpoint - Not recommended for low latency"""
    if not warmup.ready:
        raise HTTPException(
            status_code=503,
            detail=f"Knowledge base is {warmup.status}. Try again shortly.",
        )

    orchestrator = get_orchestrator()
    try:
        result = await orchestrator.process_query(
            query=request.query,
            enable_tts=request.enable_tts
        )

        audio_b64 = None
        if result.get("audio"):
            audio_b64 = base64.b64encode(result["audio"]).decode("utf-8")

        return ChatResponse(
            response=result.get("response", ""),
            audio_base64=audio_b64
        )
    except Exception as e:
        logger.error("Chat request failed: %s\n%s", e, traceback.format_exc())
        raise HTTPException(status_code=500, detail=describe_failure(e))


@app.websocket("/ws/chat")
async def websocket_chat(websocket: WebSocket):
    """Live conversation: speech or text in, streamed text and speech out"""
    await websocket.accept()
    try:
        await VoiceConnection(websocket, transcriber, warmup.wait).run()
    except Exception:
        logger.error("WebSocket connection error:\n%s", traceback.format_exc())


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "src.api:app",
        host=config.server.host,
        port=config.server.port,
        reload=False,
    )
