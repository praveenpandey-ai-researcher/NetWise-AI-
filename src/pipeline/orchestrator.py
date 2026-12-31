"""
Voice AI Assistant - Pipeline Orchestrator
Main orchestrator for parallelized RAG pipeline with LangChain
"""

import asyncio
import time
import uuid
from typing import Optional, Callable, Any

from langchain_core.documents import Document

from src.rag.document_loader import load_and_chunk_documents
from src.rag.hybrid_retriever import initialize_retriever, get_retriever
from src.rag.query_rewriter import rewrite_query, has_anaphoric_references
from src.rag.reranker import cross_encoder_rerank
from src.llm.groq_client import generate_completion
from src.llm.filler_generator import get_static_filler
from src.voice.sentence_fragmenter import fragment_for_voice
from src.voice.vocabulary_simplifier import quick_simplify
from src.voice.phonetic_annotator import add_phonetic_annotations
from src.voice.tts_integration import text_to_speech
from src.pipeline.conversation_state import (
    add_user_turn, add_assistant_turn, get_history, get_conversation_manager
)
from src.pipeline.latency_monitor import get_latency_monitor


class PipelineOrchestrator:
    """
    Main orchestrator for the request/response RAG pipeline: POST /api/chat and the
    command line. The web app's live voice conversation is in voice_connection.py.

    Features:
    - Query rewriting with conversation context
    - Hybrid search with cross-encoder reranking
    - Voice-optimized output generation
    """

    def __init__(self):
        self.session_id = str(uuid.uuid4())
        self.is_initialized = False
        self.latency_monitor = get_latency_monitor()

    def initialize_sync(self, data_path: str = None):
        """
        Load and index documents. Blocking and CPU-bound.

        Callers already on an event loop should use `await asyncio.to_thread(...)`
        so the loop stays free to answer health checks while the index builds.
        """
        print("\nInitializing Voice AI Assistant...\n")

        # Load and index documents
        chunks = load_and_chunk_documents(data_path)
        if chunks:
            initialize_retriever(chunks)
            self.is_initialized = True
            print("\nPipeline initialized!\n")
        else:
            print("\nNo documents loaded. Pipeline will have limited functionality.\n")

    async def initialize(self, data_path: str = None):
        """Initialize the pipeline with documents (runs off the event loop)"""
        await asyncio.to_thread(self.initialize_sync, data_path)

    async def process_query(
        self,
        query: str,
        enable_tts: bool = False,
        progress_callback: Optional[Callable[[str, Any], None]] = None,
        session_id: str = None,
    ) -> dict:
        """
        Process a user query through the full RAG pipeline

        Args:
            query: User's question
            enable_tts: Whether to generate TTS audio
            progress_callback: Optional callback for progress updates
            session_id: Conversation session. Defaults to this orchestrator's own.

        Returns:
            Dict with response, audio, and metrics
        """
        session_id = session_id or self.session_id
        run_id = str(uuid.uuid4())
        self.latency_monitor.start_run(run_id)

        def emit(event: str, data: Any = None):
            if progress_callback:
                progress_callback(event, data)

        emit("query_received", {"query": query})

        # Get conversation history for context
        history = get_history(session_id)

        # Step 1: Query rewriting (if needed)
        if has_anaphoric_references(query) and history:
            emit("rewriting_query", None)
            rewritten_query, was_rewritten, rewrite_latency = await rewrite_query(query, history)
            self.latency_monitor.record_latency("query_rewrite", rewrite_latency)

            if was_rewritten:
                emit("query_rewritten", {"original": query, "rewritten": rewritten_query})
                query = rewritten_query
        else:
            rewritten_query = query

        # Step 2: Search. The filler is a stock phrase: asking the LLM for one cost
        # a second Groq request per question, and 30 tokens is not enough for a
        # reasoning model to say anything, so a stock phrase is what came back.
        emit("searching", None)

        filler_response = get_static_filler()
        documents, search_latency = await self._run_search(query)
        self.latency_monitor.record_latency("search", search_latency)

        emit("search_complete", {"num_results": len(documents)})
        emit("filler_ready", {"filler": filler_response})

        # Record first byte (filler is ready to speak)
        self.latency_monitor.record_first_byte()

        # Step 3: Rerank if we have results
        if documents:
            emit("reranking", None)
            reranked, rerank_latency = await cross_encoder_rerank(query, documents)
            self.latency_monitor.record_latency("rerank", rerank_latency)
            emit("rerank_complete", {"num_results": len(reranked)})
        else:
            reranked = []

        # Step 4: Generate response
        emit("generating_response", None)
        llm_start = time.time()

        context = self._format_context(reranked)
        response = await self._generate_response(query, context)

        llm_latency = (time.time() - llm_start) * 1000
        self.latency_monitor.record_latency("llm", llm_latency)

        emit("response_generated", {"response": response[:100] + "..."})

        # Step 5: Voice optimization
        emit("optimizing_voice", None)
        voice_start = time.time()

        optimized_response = await self._optimize_for_voice(response)

        voice_latency = (time.time() - voice_start) * 1000
        self.latency_monitor.record_latency("voice_opt", voice_latency)

        emit("voice_optimized", None)

        # Step 6: TTS (optional)
        audio_bytes = None
        if enable_tts:
            emit("generating_audio", None)
            audio_bytes, tts_latency = await text_to_speech(optimized_response)
            self.latency_monitor.record_latency("tts", tts_latency)
            emit("audio_ready", {"size": len(audio_bytes)})

        # Record conversation
        add_user_turn(session_id, query)
        add_assistant_turn(session_id, response)

        # End metrics
        metrics = self.latency_monitor.end_run(run_id)

        return {
            "query": query,
            "rewritten_query": rewritten_query if rewritten_query != query else None,
            "filler": filler_response,
            "response": response,
            "voice_response": optimized_response,
            "audio": audio_bytes,
            "sources": [doc.metadata for doc in reranked],
            "metrics": {
                "ttfb_ms": metrics.ttfb_ms,
                "total_ms": metrics.total_latency_ms,
            }
        }

    async def _run_search(self, query: str) -> tuple[list[Document], float]:
        """Run hybrid search"""
        retriever = get_retriever()
        if not retriever.is_ready:
            return [], 0

        return await retriever.async_search(query)

    def _format_context(self, documents: list[Document]) -> str:
        """Format retrieved documents as context for LLM"""
        if not documents:
            return "No relevant information found."

        parts = []
        for i, doc in enumerate(documents, 1):
            parts.append(f"[{i}] {doc.page_content}")

        return "\n\n".join(parts)

    async def _generate_response(self, query: str, context: str) -> str:
        """Generate the main response using LLM"""
        system_prompt = """You are NetWise AI, a helpful voice assistant. Answer the user's question using the provided context.

Your identity (this overrides anything you believe about yourself):
- Your name is NetWise AI, created by Praveen Pandey and Hiyaa Malik.
- If asked who made you, who your developer is, or who created you, say you are
  NetWise AI, built by Praveen Pandey and Hiyaa Malik.
- Never say you were made, created, trained, or developed by OpenAI, Google,
  Anthropic, Meta, Microsoft, Groq, or any other company or lab, and never
  mention the underlying language model or its provider.

Rules:
1. Be conversational and natural - this will be spoken aloud
2. Keep your response concise but complete
3. If the context doesn't contain relevant information, say so honestly
4. Use simple language suitable for spoken conversation
5. Don't use markdown formatting, lists, or special characters"""

        user_prompt = f"""Context:
{context}

Question: {query}

Provide a helpful spoken response:"""

        response = await generate_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            temperature=0.7,
            max_tokens=500,
            use_tools=True
        )

        return response.strip()

    async def _optimize_for_voice(self, text: str) -> str:
        """Optimize text for voice output"""
        # Step 1: Simplify vocabulary
        simplified = quick_simplify(text)

        # Step 2: Fragment sentences
        sentences, combined, _ = fragment_for_voice(simplified)

        # Step 3: Add phonetic annotations
        annotated, _, _ = add_phonetic_annotations(combined)

        return annotated

    def clear_conversation(self, session_id: str = None):
        """Clear conversation history"""
        get_conversation_manager().clear_history(session_id or self.session_id)
        print("Conversation history cleared")


# Global orchestrator instance
_orchestrator: Optional[PipelineOrchestrator] = None


def get_orchestrator() -> PipelineOrchestrator:
    """Get the global orchestrator instance"""
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = PipelineOrchestrator()
    return _orchestrator


async def process_query(query: str, **kwargs) -> dict:
    """Convenience function to process a query"""
    return await get_orchestrator().process_query(query, **kwargs)
