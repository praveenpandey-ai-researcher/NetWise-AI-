"""
Voice AI Assistant - Groq LLM Client
Provides streaming and non-streaming completions using LangChain
"""

import logging
from functools import lru_cache
from typing import AsyncGenerator, List, Optional

from langchain_groq import ChatGroq
from langchain_core.messages import HumanMessage, SystemMessage, AIMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.output_parsers import StrOutputParser

from src.config import config
from src.cooldowns import cooldowns

logger = logging.getLogger("netwise.llm")


class EmptyCompletion(Exception):
    """The model finished without saying anything"""


@lru_cache(maxsize=16)
def _build_llm(model: str, temperature: float, max_tokens: int, streaming: bool, max_retries: int) -> ChatGroq:
    """
    Cached so the HTTPS connection to Groq is reused. Building a client per request
    paid for a fresh TLS handshake before every single answer.
    """
    options = {}
    if "gpt-oss" in model:
        # Only these models accept the setting; others reject the whole request.
        options["reasoning_effort"] = config.groq.reasoning_effort
        options["model_kwargs"] = {"include_reasoning": False}

    return ChatGroq(
        api_key=config.groq.api_key,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        streaming=streaming,
        max_retries=max_retries,
        timeout=30,
        **options,
    )


def get_llm(
    temperature: float = None,
    max_tokens: int = None,
    streaming: bool = False,
    model: str = None,
    max_retries: int = 2,
) -> ChatGroq:
    """Get a configured Groq LLM instance"""
    # `x if x is not None else default` rather than `x or default`: temperature=0
    # is a legitimate value that `or` would silently replace with the default.
    return _build_llm(
        model or config.groq.model,
        temperature if temperature is not None else config.groq.temperature,
        max_tokens if max_tokens is not None else config.groq.max_tokens,
        streaming,
        max_retries,
    )


def to_lc_messages(messages: List[dict]) -> list:
    """Convert role/content dicts into LangChain message objects"""
    lc_messages = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if role == "system":
            lc_messages.append(SystemMessage(content=content))
        elif role == "assistant":
            lc_messages.append(AIMessage(content=content))
        else:
            lc_messages.append(HumanMessage(content=content))

    return lc_messages


def message_text(message) -> str:
    """
    Extract plain text from a LangChain message or chunk.

    langchain-core 1.x may deliver `.content` as a list of typed content blocks
    instead of a string. Concatenating that list onto a str raises TypeError, so
    always normalise through here.
    """
    content = getattr(message, "content", message)

    if isinstance(content, str):
        return content

    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(block.get("text", ""))
        return "".join(parts)

    # Fall back to the convenience accessor exposed by newer langchain-core
    text = getattr(message, "text", None)
    if callable(text):
        text = text()
    return text or ""


async def generate_completion(
    messages: List[dict],
    temperature: float = None,
    max_tokens: int = None,
    use_tools: bool = False
) -> str:
    """
    Generate a complete response from Groq
    
    Args:
        messages: List of message dicts with 'role' and 'content'
        temperature: Optional temperature override
        max_tokens: Optional max tokens override
        use_tools: Whether to bind and execute diagnostic tools
    
    Returns:
        Generated text response
    """
    llm = get_llm(temperature=temperature, max_tokens=max_tokens)
    
    if use_tools:
        from src.tools.diagnostics import get_all_tools
        llm = llm.bind_tools(get_all_tools())
    
    lc_messages = to_lc_messages(messages)

    response = await llm.ainvoke(lc_messages)
    
    if use_tools and hasattr(response, "tool_calls") and response.tool_calls:
        lc_messages.append(response)
        
        from src.tools.diagnostics import get_all_tools
        tool_map = {t.name: t for t in get_all_tools()}
        
        for tool_call in response.tool_calls:
            if tool_call["name"] in tool_map:
                result = tool_map[tool_call["name"]].invoke(tool_call["args"])
                lc_messages.append(ToolMessage(content=str(result), tool_call_id=tool_call["id"]))
                
        # Re-invoke LLM with tool results
        response = await llm.ainvoke(lc_messages)

    return message_text(response)


async def stream_completion(
    messages: List[dict],
    temperature: float = None,
    max_tokens: int = None
) -> AsyncGenerator[str, None]:
    """
    Stream a response from Groq

    Moves on to the fallback models if the main one is rate limited or down, as
    long as nothing has been said yet.

    Yields:
        Text chunks as they are generated
    """
    lc_messages = to_lc_messages(messages)
    models = cooldowns.usable([config.groq.model, *config.groq.fallback_models])

    for attempt, model in enumerate(models, 1):
        # Retrying a model that just said no makes the caller wait in silence, so
        # that is only worth it once there is nobody left to ask.
        is_last = attempt == len(models)
        llm = get_llm(temperature, max_tokens, streaming=True, model=model, max_retries=1 if is_last else 0)

        has_spoken = False
        try:
            async for chunk in llm.astream(lc_messages):
                text = message_text(chunk)
                if text:
                    has_spoken = True
                    yield text
            if not has_spoken:
                raise EmptyCompletion(f"{model} returned no text")
            return
        except Exception as e:
            cooldowns.note_failure(model, e)
            if has_spoken or is_last:
                raise
            logger.warning("%s failed (%s), trying %s", model, e, models[attempt])
