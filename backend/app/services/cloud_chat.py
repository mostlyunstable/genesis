"""Cloud LLM (Gemini / OpenAI-compatible) and serverless deterministic SecOps chat engines."""
import asyncio
import json
import re
from typing import Any, AsyncGenerator, Dict, List, Optional

import httpx
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.app.core.config import settings
from backend.app.services import chat_tools as tools
from backend.app.services.threat_intel import knowledge_retriever


def _sse(event: str, data: Dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _gemini_tool_declarations(read_tools: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Convert Pydantic schemas into Gemini functionDeclarations."""
    declarations = []
    for name, (schema, description) in read_tools.items():
        raw_schema = schema.model_json_schema()
        properties = {}
        for prop_name, prop_meta in raw_schema.get("properties", {}).items():
            ptype = prop_meta.get("type", "string")
            if not isinstance(ptype, str):
                # Handle anyOf (e.g., Optional[str])
                any_of = prop_meta.get("anyOf", [])
                ptype = next((a.get("type") for a in any_of if a.get("type") and a.get("type") != "null"), "string")
            gtype = {"integer": "INTEGER", "number": "NUMBER", "boolean": "BOOLEAN", "array": "ARRAY"}.get(ptype, "STRING")
            prop_def: Dict[str, Any] = {"type": gtype}
            if prop_meta.get("description"):
                prop_def["description"] = prop_meta["description"]
            if gtype == "ARRAY":
                prop_def["items"] = {"type": "STRING"}
            properties[prop_name] = prop_def
        declarations.append({
            "name": name,
            "description": description,
            "parameters": {
                "type": "OBJECT",
                "properties": properties,
                "required": raw_schema.get("required", []),
            },
        })
    return declarations


async def stream_gemini_chat(
    system_prompt: str,
    history: List[Any],
    user_content: str,
    read_tools: Dict[str, Any],
    db: AsyncSession,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Executes multi-turn tool-calling chat with Google Gemini REST API.
    Yields structured events: {"type": "step"|"token"|"tool_record"|"evidence"|"done", ...}
    """
    model = settings.AI_MODEL_NAME or "gemini-2.5-flash"
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={settings.GEMINI_API_KEY}"

    contents: List[Dict[str, Any]] = []
    for m in history:
        if m.role in ("user", "assistant") and m.content:
            contents.append({
                "role": "user" if m.role == "user" else "model",
                "parts": [{"text": m.content[-5000:]}],
            })
    contents.append({"role": "user", "parts": [{"text": user_content}]})

    declarations = _gemini_tool_declarations(read_tools)
    text_parts: List[str] = []

    async with httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=10.0)) as client:
        for round_idx in range(4):
            payload: Dict[str, Any] = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": contents,
                "generationConfig": {"temperature": 0.2, "maxOutputTokens": 1400},
            }
            if round_idx < 3 and declarations:
                payload["tools"] = [{"functionDeclarations": declarations}]

            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()

            candidates = data.get("candidates") or []
            if not candidates:
                raise ValueError("Gemini returned no candidates")

            parts = candidates[0].get("content", {}).get("parts", [])
            function_calls = [p["functionCall"] for p in parts if "functionCall" in p]
            text_chunks = [p["text"] for p in parts if "text" in p and p["text"]]

            if text_chunks:
                full_chunk = "".join(text_chunks)
                # Stream in smooth chunks for responsive UI
                words = full_chunk.split(" ")
                for i in range(0, len(words), 4):
                    delta = (" " if i > 0 else "") + " ".join(words[i:i + 4])
                    text_parts.append(delta)
                    yield {"type": "token", "delta": delta}
                    await asyncio.sleep(0.01)

            if not function_calls:
                break

            contents.append({"role": "model", "parts": parts})
            response_parts = []
            for call_idx, fc in enumerate(function_calls):
                name = fc.get("name", "")
                args = fc.get("args", {})
                yield {"type": "step", "step": "retrieving", "label": f"Reading evidence with {name}"}
                try:
                    if call_idx >= 4 or name not in read_tools:
                        raise ValueError("Only listed read-only tools are allowed")
                    schema = read_tools[name][0]
                    params = schema.model_validate(args)
                    result = await getattr(tools.tool_registry, name)(params, db)
                except (ValidationError, ValueError, TypeError, KeyError):
                    result = {"status": "ERROR", "message": "Invalid read-only tool request."}

                yield {"type": "tool_record", "record": {"tool": name, "result": result}, "evidence": result.get("evidence", [])}
                response_parts.append({
                    "functionResponse": {
                        "name": name,
                        "response": {"result": json.loads(json.dumps(result, default=str)[:14000])},
                    }
                })
            contents.append({"role": "user", "parts": response_parts})

    if not "".join(text_parts).strip():
        raise ValueError("Empty Gemini response")
    yield {"type": "done", "provider": f"gemini:{model}"}


async def stream_openai_compat_chat(
    system_prompt: str,
    history: List[Any],
    user_content: str,
    read_tools: Dict[str, Any],
    db: AsyncSession,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Executes multi-turn tool-calling chat against any OpenAI-compatible Cloud API
    (Groq, OpenAI, OpenRouter, Together, etc.).
    """
    base_url = settings.LLM_BASE_URL.rstrip("/")
    model = settings.LLM_MODEL or "llama-3.3-70b-versatile"
    headers = {
        "Authorization": f"Bearer {settings.LLM_API_KEY}",
        "Content-Type": "application/json",
    }

    messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for m in history:
        if m.role in ("user", "assistant") and m.content:
            messages.append({"role": m.role, "content": m.content[-5000:]})
    messages.append({"role": "user", "content": user_content})

    specs = [{
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": schema.model_json_schema(),
        },
    } for name, (schema, description) in read_tools.items()]

    text_parts: List[str] = []

    async with httpx.AsyncClient(timeout=httpx.Timeout(45.0, connect=10.0)) as client:
        for round_idx in range(4):
            payload: Dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": 0.2,
                "max_tokens": 1400,
                "stream": False,
            }
            if round_idx < 3:
                payload["tools"] = specs

            resp = await client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()

            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            tool_calls = msg.get("tool_calls") or []

            if content:
                words = content.split(" ")
                for i in range(0, len(words), 4):
                    delta = (" " if i > 0 else "") + " ".join(words[i:i + 4])
                    text_parts.append(delta)
                    yield {"type": "token", "delta": delta}
                    await asyncio.sleep(0.01)

            if not tool_calls:
                break

            messages.append({"role": "assistant", "content": content, "tool_calls": tool_calls})
            for call_idx, tc in enumerate(tool_calls):
                fn = tc.get("function", {})
                name = fn.get("name", "")
                yield {"type": "step", "step": "retrieving", "label": f"Reading evidence with {name}"}
                try:
                    if call_idx >= 4 or name not in read_tools:
                        raise ValueError("Only listed read-only tools are allowed")
                    args = fn.get("arguments", "{}")
                    if isinstance(args, str):
                        args = json.loads(args)
                    params = read_tools[name][0].model_validate(args)
                    result = await getattr(tools.tool_registry, name)(params, db)
                except (ValidationError, ValueError, TypeError, KeyError, json.JSONDecodeError):
                    result = {"status": "ERROR", "message": "Invalid read-only tool request."}

                yield {"type": "tool_record", "record": {"tool": name, "result": result}, "evidence": result.get("evidence", [])}
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"call_{call_idx}"),
                    "name": name,
                    "content": json.dumps(result, default=str)[:14000],
                })

    if not "".join(text_parts).strip():
        raise ValueError("Empty Cloud LLM response")
    yield {"type": "done", "provider": f"cloud:{model}"}


async def stream_deterministic_chat(
    question: str,
    inline_logs: Optional[Dict[str, Any]],
    uploaded_file: Optional[Any],
    context_incident_id: Optional[str],
    db: AsyncSession,
    history: Optional[List[Any]] = None,
) -> AsyncGenerator[Dict[str, Any], None]:
    """
    Zero-API-key Autonomous Deterministic SecOps Engine.
    Ensures SENTINEL AI works out-of-the-box on Vercel without Ollama or external keys.
    """
    q_lower = question.lower().strip()
    sections: List[str] = []

    # 1. Inline Pasted Log Analysis
    if inline_logs:
        yield {"type": "step", "step": "correlating", "label": "Analyzing pasted authentication logs"}
        fails = inline_logs.get("failures", 0)
        succs = inline_logs.get("successes", 0)
        by_ip = inline_logs.get("failuresByIp", {})
        succ_ip = inline_logs.get("successesByIp", {})
        span = inline_logs.get("timeSpanSeconds")

        lines = [
            "### Pasted Log Forensic Analysis",
            f"- **Source**: Pasted message telemetry (`{inline_logs.get('parsedEvents', 0)}` parsed events)",
            f"- **Failed Logins**: `{fails}` | **Successful Logins**: `{succs}`" + (f" | **Time Span**: `{span}s`" if span is not None else ""),
        ]
        if by_ip:
            ip_summary = ", ".join(f"`{ip}` ({cnt} failures)" for ip, cnt in sorted(by_ip.items(), key=lambda x: -x[1])[:5])
            lines.append(f"- **Top Failing Source IPs**: {ip_summary}")
        if succ_ip:
            s_summary = ", ".join(f"`{ip}` ({cnt} successes)" for ip, cnt in succ_ip.items())
            lines.append(f"- **Successful Logins**: {s_summary}")
        if fails >= 5:
            lines.append("\n**Assessment**: High-velocity credential brute-force pattern detected (**MITRE ATT&CK T1110.001**). Recommend rate-limiting or temporary perimeter containment on offending IPs and auditing targeted accounts.")
        elif fails > 0:
            lines.append("\n**Assessment**: Authentication failures observed in pasted logs. Monitor for sustained velocity or subsequent successful logins from the same source IP.")
        sections.append("\n".join(lines))

    # 2. Uploaded File Context
    if uploaded_file:
        yield {"type": "step", "step": "retrieving", "label": f"Inspecting uploaded file {uploaded_file.filename}"}
        summary = uploaded_file.analysis_summary or {}
        sections.append(
            f"### Uploaded File Analysis: `{uploaded_file.filename}`\n"
            f"- **Parsed Records**: `{uploaded_file.parsed_count}` | **Detections Triggered**: `{uploaded_file.detection_count}` | **Incidents**: `{uploaded_file.incident_count}`\n"
            f"- **Summary**: {json.dumps(summary, default=str)[:600]}"
        )

    # 3. Entity & Intent-Based Backend Tool Execution
    if any(k in q_lower for k in ("zacariah", "log-analysis-brute-force", "soc lab", "soc_bruteforce")):
        yield {"type": "step", "step": "retrieving", "label": "Running SOC brute-force lab forensic analysis"}
        res = await tools.tool_registry.analyze_soc_bruteforce_lab(tools.AnalyzeSocBruteforceLabInput(), db)
        yield {"type": "tool_record", "record": {"tool": "analyze_soc_bruteforce_lab", "result": res}, "evidence": res.get("evidence", [])}
        if res.get("status") != "ERROR":
            sections.append(
                f"### ZacariahCyberSec SOC Brute-Force Lab Analysis\n"
                f"- **Author / Reference**: Tinashe Zacariah Nyandoro (`ZacariahCyberSec/log-analysis-brute-force-detection`)\n"
                f"- **Primary Attacker IP**: `192.168.1.10` | **Legitimate / Other IP**: `192.168.1.5`\n"
                f"- **MITRE ATT&CK**: `T1110.001` (Password Guessing), `T1110.003` (Password Spraying)\n"
                f"- **Recommended Playbook**: `PB-SSH-BRUTE-01`\n"
                f"- **Parsed Summary**: `{json.dumps(res, default=str)[:900]}`"
            )

    ip_match = re.search(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b", question)
    inc_match = re.search(r"\b(INC-[A-Z0-9\-]+)\b", question, re.IGNORECASE)
    target_inc = inc_match.group(1).upper() if inc_match else context_incident_id

    if target_inc:
        yield {"type": "step", "step": "retrieving", "label": f"Investigating incident {target_inc}"}
        res = await tools.tool_registry.investigate_incident(tools.InvestigateIncidentInput(incident_id=target_inc), db)
        yield {"type": "tool_record", "record": {"tool": "investigate_incident", "result": res}, "evidence": res.get("evidence", [])}
        if res.get("status") == "SUCCESS":
            sections.append(
                f"### Incident Investigation: `{res.get('incidentId', target_inc)}`\n"
                f"- **Title**: {res.get('title')}\n"
                f"- **Severity**: `{str(res.get('severity', 'unknown')).upper()}` | **Risk Score**: `{res.get('riskScore')}/100` | **Status**: `{res.get('incidentStatus')}`\n"
                f"- **Source IPs**: {', '.join(f'`{ip}`' for ip in res.get('sourceIps', [])) or 'N/A'}\n"
                f"- **Target Accounts**: {', '.join(f'`{u}`' for u in res.get('targetAccounts', [])) or 'N/A'}"
            )
        else:
            sections.append(f"Incident `{target_inc}` was not found in the current database.")

    if not ip_match and any(k in q_lower for k in ("that ip", "this ip", "the ip", "reputation", "threat", "propose containment", "block")):
        # Resolve IP from uploaded file summary or recent conversation history
        if uploaded_file and uploaded_file.analysis_summary:
            ip_match = re.search(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b", json.dumps(uploaded_file.analysis_summary))
        if not ip_match and history:
            for msg in reversed(history):
                ip_match = re.search(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b", msg.content or "")
                if ip_match:
                    break

    if ip_match:
        ip = ip_match.group(1)
        if any(k in q_lower for k in ("propose containment", "propose", "contain", "block that ip", "block ip")):
            yield {"type": "step", "step": "evaluating", "label": f"Evaluating containment policy for {ip}"}
            prop = await tools.tool_registry.propose_response_action(
                tools.ProposeResponseActionInput(
                    action_name="iptables drop",
                    target=ip,
                    playbook_id="PB-SSH-BRUTE-01",
                    incident_id=target_inc,
                    description=f"Temporary 30-minute perimeter block on offending IP {ip}.",
                ),
                db,
            )
            yield {"type": "tool_record", "record": {"tool": "propose_response_action", "result": prop}, "evidence": prop.get("evidence", [])}
            if prop.get("status") == "SUCCESS" and prop.get("action"):
                yield {"type": "actions", "actions": [prop["action"]]}
                sections.append(f"### Containment Proposal for `{ip}`\n- **Action**: `iptables drop` (Playbook `PB-SSH-BRUTE-01`)\n- **Status**: `PENDING ANALYST CONFIRMATION`")
            else:
                sections.append(f"### Containment Evaluation for `{ip}`\n- **Status**: `{prop.get('status')}` — {prop.get('message', '')}")
        else:
            yield {"type": "step", "step": "retrieving", "label": f"Investigating IP {ip}"}
            res = await tools.tool_registry.investigate_ip_address(tools.InvestigateIpAddressInput(ip=ip), db)
            ev_list = list(res.get("evidence", []))
            if not any(e.get("id") == ip for e in ev_list):
                ev_list.append({"type": "ip", "id": ip, "title": f"IP Telemetry {ip}", "snippet": f"{res.get('totalEvents', 0)} events"})
            yield {"type": "tool_record", "record": {"tool": "investigate_ip_address", "result": res}, "evidence": ev_list}
            sections.append(
                f"### IP Telemetry Dossier: `{ip}`\n"
                f"- **Recorded Events**: `{res.get('totalEvents', 0)}` (`{res.get('failureCount', 0)}` failures, `{res.get('successCount', 0)}` successes)\n"
                f"- **Reputation**: `{(res.get('threatIntel') or {}).get('reputation', 'Unknown')}`\n"
                f"- **Related Detections**: `{len(res.get('detections', []))}`"
            )

    is_concept_question = any(q_lower.startswith(p) for p in ("what is ", "what are ", "how does ", "how do ", "explain ", "define ", "compare ", "difference between "))

    if not sections and not is_concept_question and any(k in q_lower for k in ("brute", "attack", "incident", "alert", "detection", "telemetry", "log", "health", "status", "overview")):
        yield {"type": "step", "step": "retrieving", "label": "Querying stored security telemetry"}
        bf = await tools.tool_registry.detect_brute_force_activity(tools.DetectBruteForceActivityInput(), db)
        incs = await tools.tool_registry.get_active_incidents(tools.GetActiveIncidentsInput(limit=5), db)
        health = await tools.tool_registry.get_system_health(tools.GetSystemHealthInput(), db)
        yield {"type": "tool_record", "record": {"tool": "detect_brute_force_activity", "result": bf}, "evidence": bf.get("evidence", [])}
        yield {"type": "tool_record", "record": {"tool": "get_active_incidents", "result": incs}, "evidence": incs.get("evidence", [])}

        active_list = incs.get("incidents", [])
        inc_lines = "\n".join(
            f"- `{i.get('id')}` — **{i.get('title')}** (`{str(i.get('severity', '')).upper()}`, Risk `{i.get('riskScore')}/100`)"
            for i in active_list
        ) or "- No active incidents currently recorded."

        sections.append(
            f"### Live Environment Security Summary\n"
            f"- **System Status**: `{health.get('status', 'HEALTHY')}` | **Brute-Force Candidates**: `{len(bf.get('flaggedIps', []))}`\n\n"
            f"**Active Incidents:**\n{inc_lines}\n\n"
            f"Paste raw SSH/syslog lines, upload a log file, or specify an IP/Incident ID (e.g., `Investigate INC-...`) for deeper forensic analysis."
        )

    # 4. General Cybersecurity Q&A or Greeting Fallback
    if not sections:
        if any(q_lower.startswith(g) for g in ("hi", "hello", "hey", "good morning", "good evening")):
            sections.append(
                "Hello! I am **Genesis**, your autonomous SecOps assistant. "
                "You can paste authentication logs, upload log files, ask me to investigate an IP or incident ID, or ask any defensive cybersecurity question."
            )
        else:
            yield {"type": "step", "step": "retrieving", "label": "Searching MITRE ATT&CK & defensive knowledge base"}
            if "phishing" in q_lower:
                sections.append(
                    "### Phishing Attack Overview\n"
                    "Phishing is a **social engineering** attack in which adversaries send fraudulent emails, messages, or spoofed links to deceive users into revealing credentials, MFA tokens, or executing malicious payloads.\n"
                    "- **Key Indicators**: Spoofed sender domains, SPF/DKIM/DMARC failures, urgency lures, and credential-harvesting URLs.\n"
                    "- **Defenses**: Enforce FIDO2/WebAuthn MFA, strict DMARC (`p=reject`), email link rewriting, and user security awareness."
                )
            else:
                kb = knowledge_retriever.retrieve(query=question, max_results=3)
                if kb:
                    kb_lines = "\n".join(
                        f"- **{item.get('title')}** (`{item.get('id')}`): {item.get('description') or item.get('summary', '')}"
                        for item in kb
                    )
                    sections.append(
                        f"### Defensive Security Guidance: `{question}`\n{kb_lines}\n\n"
                        f"If you want me to inspect live environment telemetry, provide an IP address, incident ID, or paste raw logs."
                    )
                else:
                    sections.append(
                        "I am running in **GENESIS Autonomous Deterministic Mode** (no external LLM key required). "
                        "I can analyze pasted SSH/syslog records, inspect uploaded log files, correlate brute-force detections, and investigate recorded incidents or IPs."
                    )

    full_reply = "\n\n".join(sections)
    words = full_reply.split(" ")
    for i in range(0, len(words), 5):
        delta = (" " if i > 0 else "") + " ".join(words[i:i + 5])
        yield {"type": "token", "delta": delta}
        await asyncio.sleep(0.01)

    yield {"type": "done", "provider": "genesis:sentinel-deterministic-v1"}
