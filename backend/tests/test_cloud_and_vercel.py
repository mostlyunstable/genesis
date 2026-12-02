import json
import httpx
import pytest
from sqlalchemy import select

from backend.app.core.config import settings
from backend.app.models.chat import ChatMessageModel
from backend.app.services.chat import ChatCopilotService


@pytest.mark.asyncio
async def test_vercel_mode_model_endpoint(client, auth_headers, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    monkeypatch.setattr(settings, "LLM_API_KEY", None)

    resp = await client.get("/api/v1/chat/model", headers=auth_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["provider"] == "GENESIS Autonomous Engine"
    assert data["available"] is True


@pytest.mark.asyncio
async def test_vercel_mode_deterministic_chat_analyzes_pasted_logs(db_session, monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    monkeypatch.setattr(settings, "LLM_API_KEY", None)

    service = ChatCopilotService()
    conv = await service.get_or_create_conversation(None, db_session)
    prompt = (
        "Analyze these logs:\n"
        "Nov 30 12:00:01 host sshd[101]: Failed password for root from 203.0.113.50 port 51234 ssh2\n"
        "Nov 30 12:00:02 host sshd[102]: Failed password for root from 203.0.113.50 port 51235 ssh2\n"
        "Nov 30 12:00:03 host sshd[103]: Failed password for root from 203.0.113.50 port 51236 ssh2\n"
        "Nov 30 12:00:04 host sshd[104]: Failed password for root from 203.0.113.50 port 51237 ssh2\n"
        "Nov 30 12:00:05 host sshd[105]: Failed password for root from 203.0.113.50 port 51238 ssh2"
    )
    chunks = [chunk async for chunk in service.process_message_stream(conv, prompt, db_session)]
    assert any("event: token" in c for c in chunks)
    assert any("event: done" in c for c in chunks)
    assert not any("event: error" in c for c in chunks)

    stored = list(await db_session.scalars(select(ChatMessageModel).where(ChatMessageModel.role == "assistant")))
    assert len(stored) == 1
    assert "203.0.113.50" in stored[0].content
    assert "T1110.001" in stored[0].content


@pytest.mark.asyncio
async def test_gemini_cloud_chat_routing(db_session, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(settings, "LLM_API_KEY", None)

    def respond(request):
        assert "generativelanguage.googleapis.com" in str(request.url)
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "Gemini cloud analysis complete."}]}}]
        })

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))

    service = ChatCopilotService()
    conv = await service.get_or_create_conversation(None, db_session)
    chunks = [chunk async for chunk in service.process_message_stream(conv, "What is brute force?", db_session)]
    assert any("Gemini cloud analysis complete." in c for c in chunks)
    assert any("gemini:" in c for c in chunks)


@pytest.mark.asyncio
async def test_openai_compat_cloud_chat_routing(db_session, monkeypatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", None)
    monkeypatch.setattr(settings, "LLM_API_KEY", "test-groq-key")
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://api.groq.com/openai/v1")

    def respond(request):
        assert "api.groq.com" in str(request.url)
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "Groq cloud analysis complete."}}]
        })

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))

    service = ChatCopilotService()
    conv = await service.get_or_create_conversation(None, db_session)
    chunks = [chunk async for chunk in service.process_message_stream(conv, "Explain SSH hardening", db_session)]
    assert any("Groq cloud analysis complete." in c for c in chunks)
    assert any("cloud:" in c for c in chunks)


def test_vercel_api_entrypoint_imports(monkeypatch):
    import os
    had_vercel = "VERCEL" in os.environ
    prev_vercel = os.environ.get("VERCEL")
    try:
        from api.index import app as vercel_app
        assert vercel_app.title == settings.PROJECT_NAME
    finally:
        if not had_vercel:
            os.environ.pop("VERCEL", None)
        else:
            os.environ["VERCEL"] = prev_vercel
