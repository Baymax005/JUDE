from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote_plus

from app.config import (
    BACKUPS_DIR,
    DATA_DIR,
    MEMORY_DB_PATH,
    TIER1_CONFIDENCE_THRESHOLD,
    TIER1_CONFIRM_THRESHOLD,
    TIER1_MODEL_DIR,
)
from app.router.intent_router import IntentRouter, RouteResult
from app.tier1.actions import (
    control_window,
    execute_bayzip_compression,
    execute_close_app,
    execute_close_browser_tab,
    execute_compression,
    execute_windows_command,
    find_bayzip_exe,
    find_open_browser_window,
    find_open_terminal_window,
    get_system_info,
    is_terminal_hwnd,
    navigate_files,
    open_chrome,
    open_new_tab_in_running_browser,
    open_target,
    open_terminal,
    plan_close_app,
    plan_close_browser_tab,
    plan_close_hwnd,
    plan_compression,
    plan_compression_for_path,
    plan_windows_command,
    take_screenshot,
)
from app.tier1.memory import (
    delete_memory_by_query,
    infer_word_style_preference,
    log_activity,
    recall_memory,
    save_memory,
)
from app.tier2.notepad_editor import execute_notepad_action, is_notepad_hwnd, prepare_notepad_write
from app.tier2.ollama_client import OllamaClient
from app.tier2.screen_reader import explain_screen, read_highlighted_text
from app.tier2.word_editor import apply_word_edit, execute_word_create, prepare_word_edit
from app.tools.registry import run_agent_turn
from app.tools.vmware_linux_tool import execute_vmware_ssh_command


@dataclass
class PendingConfirmation:
    """Action awaiting explicit user confirmation before executing."""

    id: str
    kind: str  # "compress", "word_edit", "word_create", "notepad_write", "notepad_edit", "close_app", "close_tab", "vmware_cmd", or "win_cmd"
    title: str
    summary: str
    intent: str
    confidence: float
    target_path: str = ""
    backup_note: str = ""
    before_text: str = ""
    after_text: str = ""
    payload: dict = field(default_factory=dict)


@dataclass
class EngineResponse:
    """Unified output returned by JudeEngine to the UI or CLI."""

    reply: str
    spoken_summary: str
    intent: str
    tier_used: str  # "tier1", "tier2", or "pending"
    confidence: float
    gate_action: str
    router_ms: float
    total_ms: float
    badge_text: str
    sources: list[tuple[str, str]] = field(default_factory=list)
    pending: PendingConfirmation | None = None


class _FallbackRouter:
    """Lightweight keyword fallback if the ONNX router bundle has not been installed yet."""

    active_provider = "RuleFallback"

    def predict(self, text: str, top_k: int = 3) -> RouteResult:
        t0 = time.perf_counter()
        low = text.lower()
        if any(k in low for k in ("zip", "compress", "archive", "bundle")):
            intent, tier = "COMPRESS_FILES", "tier1"
        elif any(k in low for k in ("remember", "save ", "note down", "store ")):
            intent, tier = "SAVE_MEMORY", "tier1"
        elif any(k in low for k in ("recall", "remind me", "what did i save", "look up my")):
            intent, tier = "RECALL_MEMORY", "tier1"
        elif any(k in low for k in ("open ", "launch ", "start ")):
            intent, tier = "OPEN_TARGET", "tier1"
        elif any(k in low for k in ("battery", "free space", "ram", "cpu", "what time", "system status")):
            intent, tier = "SYSTEM_INFO", "tier1"
        elif "word" in low and any(k in low for k in ("rewrite", "polish", "shorten", "fix", "edit")):
            intent, tier = "EDIT_DOCUMENT", "tier2"
        elif any(k in low for k in ("on my screen", "read my screen", "traceback", "monitor")):
            intent, tier = "EXPLAIN_SCREEN", "tier2"
        elif any(k in low for k in ("search the web", "search online", "duckduckgo", "weather")):
            intent, tier = "WEB_SEARCH", "tier2"
        else:
            intent, tier = "GENERAL_CHAT", "tier2"

        latency_ms = (time.perf_counter() - t0) * 1000.0
        return RouteResult(
            text=text,
            intent=intent,
            tier=tier,
            confidence=0.90,
            gate_action="direct",
            effective_tier=tier,
            latency_ms=latency_ms,
            provider=self.active_provider,
            top_candidates=[(intent, 0.90)],
        )


_FENCED_CODE_RE = re.compile(r"```.*?```", flags=re.DOTALL)


def _spoken_excerpt(text: str, max_chars: int = 280) -> str:
    """Keep up to 2 clean, conversational sentences for TTS (no code blocks or raw symbols)."""
    body = text.split("\n\nSources:", 1)[0].strip()
    body = _FENCED_CODE_RE.sub(" I placed the code in the chat window. ", body)
    body = re.sub(r"[`*#_>]+", "", body)
    cleaned = " ".join(body.split())
    if len(cleaned) <= max_chars:
        return cleaned
    sentences = re.split(r"(?<=[.!?])\s+", cleaned)
    picked: list[str] = []
    total = 0
    for s in sentences:
        if total + len(s) + 1 > max_chars and picked:
            break
        picked.append(s)
        total += len(s) + 1
        if len(picked) >= 2:
            break
    return " ".join(picked) if picked else cleaned[:max_chars]


_QUICK_SOCIAL_MAP: list[tuple[set[str], str]] = [
    (
        {
            "hello", "hi", "hey", "yo", "hola", "jude", "hey jude", "hello jude", "hi jude",
            "good morning", "good morning jude", "good afternoon", "good evening",
        },
        "Hello! I'm J.U.D.E., your local desktop assistant. I'm listening — how can I help you?",
    ),
    (
        {
            "who are you", "tell me about yourself", "what is your name", "what are you",
        },
        "I am J.U.D.E., your local-first Windows 11 desktop AI agent. I handle fast commands locally and use my tool-calling brain for your PC, Word documents, and VMware Linux guests.",
    ),
    (
        {
            "who made you", "who created you", "who built you", "who developed you", "who is your creator",
        },
        "I am J.U.D.E., a local-first Windows 11 desktop AI assistant built as a custom two-tier AI project running locally on your PC.",
    ),
    (
        {
            "can you hear me", "hey jude can you hear me", "jude can you hear me",
            "are you listening", "are you there", "you there", "testing",
        },
        "Loud and clear! Ask me anything or give me a command.",
    ),
    (
        {
            "how are you", "how are you doing", "how are you jude",
            "whats up", "what's up", "whats up jude", "what's up jude",
        },
        "Running smoothly and ready to help! What would you like to do?",
    ),
    (
        {"thanks", "thank you", "thanks jude", "thank you jude", "ty"},
        "You're welcome! Let me know if you need anything else.",
    ),
]


def _match_quick_social(cleaned: str) -> str | None:
    norm = re.sub(r"[^\w\s']", "", cleaned.lower()).strip()
    norm = " ".join(norm.split())
    stripped = re.sub(r"^(?:(?:hey|hi|hello)\s+)?jude\s+", "", norm).strip()
    stripped = re.sub(r"\s+jude$", "", stripped).strip()
    for phrases, reply in _QUICK_SOCIAL_MAP:
        if norm in phrases or stripped in phrases:
            return reply
    return None


_MEMORY_LIST_RE = re.compile(
    r"\b(?:what(?:'s|\s+is)\s+(?:inside|in)\s+your\s+memory|(?:show|list)\s+(?:my\s+)?memor(?:y|ies)|what\s+do\s+you\s+remember)\b",
    flags=re.IGNORECASE,
)
_PERSONAL_RECALL_RE = re.compile(
    r"^(?:(?:hey|hi|hello)\s+)?(?:jude[\s,:-]+)?(?:what(?:'s|\s+is)|tell\s+me|do\s+you\s+know)\s+my\s+"
    r"(?:name|roll(?:\s+number)?|enroll\w*|email|id|phone|number|address|project|meeting|room|birthday|age)\b",
    flags=re.IGNORECASE,
)
_MEMORY_DELETE_RE = re.compile(
    r"^(?:(?:hey\s+)?jude[\s,]+)?(?:uh\s+)?(?:please\s+|can\s+you\s+)?"
    r"(?:forget\b|(?:delete|remove|erase|clear)\s+(?:[\w\s]+\s+)?memor(?:y|ies)\b|(?:delete|remove|erase)\s+(?:my|the)\s+(?:saved\s+)?)",
    flags=re.IGNORECASE,
)
_DRIVE_OPEN_RE = re.compile(
    r"^(?:(?:hey\s+)?jude[\s,]+)?(?:please\s+)?(?:open|take\s+me\s+to|go\s+(?:to|in))\s+(?:local\s+disk\s+[a-z]|[a-z]\s+drive|drive\s+[a-z])\s*[.?!]?$",
    flags=re.IGNORECASE,
)
_OPEN_APP_RE = re.compile(
    r"^(?:(?:hey|hi|hello)\s+)?jude[\s,:-]+(?:please\s+|can\s+you\s+)?(?:open|launch|start)\s+.+$"
    r"|^(?:please\s+|can\s+you\s+)?(?:open|launch|start)\s+.+$",
    flags=re.IGNORECASE,
)
_BARE_TERMINAL_RE = re.compile(
    r"^(?:(?:(?:hey|hi|hello)\s+)?jude[\s,:-]+)?(?:please\s+|(?:can|could|would)\s+you\s+)?"
    r"(?:(?:open|launch|start)\s+(?:a\s+|the\s+|my\s+)?(?:windows\s+)?(?:terminal|command\s+prompt|cmd|powershell)|(?:windows\s+)?(?:terminal|command\s+prompt|cmd))[.?!]*$",
    flags=re.IGNORECASE,
)
_DATE_TIME_RE = re.compile(
    r"(?:\bwhat(?:'s|\s+is)?\s+(?:the\s+)?(?:current\s+|system\s+)?(?:date|time|day)\b"
    r"|\b(?:check|tell|show|give)(?:\s+me)?\s+(?:the\s+)?(?:current\s+|system\s+)?(?:date|time|day)\b"
    r"|^(?:(?:hey|hi|hello)\s+)?(?:jude[\s,:-]+)?(?:current\s+|system\s+)?(?:date|time)(?:\s+(?:today|yoday|tody|now|please))?[.?!]*$"
    r"|\bday\s+to\s+day\b)",
    flags=re.IGNORECASE,
)
_SYSTEM_STATUS_RE = re.compile(
    r"(?:\b(?:system\s+status(?:\s+report)?|battery\s+status|ram\s+usage|free\s+(?:disk\s+)?space|disk\s+space|storage\s+status)\b"
    r"|^(?:give\s+me\s+(?:a\s+)?quick\s+|check\s+|show\s+(?:me\s+)?)?system\s+(?:status|info|health|snapshot|report)\b)",
    flags=re.IGNORECASE,
)
_UNSUPPORTED_WHATSAPP_MSG_RE = re.compile(
    r"(?:^(?:please\s+|can\s+you\s+|could\s+you\s+)?(?:message|text)\s+(?!me\b)[A-Za-z0-9_+.-]{2,}(?:\s+on\s+whatsapp)?[.?!]*$"
    r"|\b(?:send|stage|write)\s+(?:a\s+|this\s+)?(?:whatsapp\s+)?message\s+to\b"
    r"|\bmessage\s+.+?\s+on\s+whatsapp\b)",
    flags=re.IGNORECASE,
)
_SCREENSHOT_RE = re.compile(
    r"(?:\btake\s+(?:a\s+)?(?:screen\s*short|screen\s*shot|screenshot|snap(?:shot)?)\b"
    r"|\bcapture\s+(?:my\s+|the\s+|this\s+)?(?:screen|window)\b"
    r"|^(?:(?:hey|hi|hello)\s+)?(?:jude[\s,:-]+)?(?:screen\s*short|screen\s*shot|screenshot)[.?!]*$)",
    flags=re.IGNORECASE,
)
_LOCAL_FILE_SEARCH_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:search|find|locate|look\s+for)\s+(?:for\s+)?(?:the\s+)?(.+?)\s+"
    r"(?:in|on|inside)\s+(?:local\s+disk\s+([a-z])|drive\s+([a-z])|([a-z])\s+drive|(downloads|desktop|documents|pictures|videos|music))[.?!]*$",
    flags=re.IGNORECASE,
)
_WIN_CTRL_RE = re.compile(
    r"^(?:(?:(?:hey|hi|hello)\s+)?jude[\s,:-]+)?(?:please\s+|can\s+you\s+)?"
    r"(?:(?:minimize|maximize|restore)[\s,]+)*(minimize|maximize|restore)(?:[\s,]+(?:the\s+|my\s+)?(.+?))?[.?!]*$",
    flags=re.IGNORECASE,
)
_CLOSE_TAB_RE = re.compile(
    r"^(?:(?:(?:hey|hi|hello)\s+)?jude[\s,:-]+)?(?:please\s+|(?:can|could|would)\s+you\s+)?close\s+(?:the\s+|my\s+)?(.+?\s+)?(?:chrome\s+|browser\s+)?tab\b[.?!]*$",
    flags=re.IGNORECASE,
)
_CLOSE_APP_RE = re.compile(
    r"^(?:(?:(?:hey|hi|hello)\s+)?jude[\s,:-]+)?(?:please\s+|can\s+you\s+)?close\s+(.+?)[.?!]*$",
    flags=re.IGNORECASE,
)
_NEW_TAB_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?open\s+(?:a\s+|one\s+)?new\s+(?:chrome\s+|browser\s+)?tab\b",
    flags=re.IGNORECASE,
)
_SEARCH_BROWSER_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:search|google|look\s+up)\s+(?:for\s+)?(.+?)(?:\s+(?:on|in)\s+(?:google\s+)?(?:chrome|browser|google))?[.?!]*$",
    flags=re.IGNORECASE,
)
_SEARCH_LOCAL_SKIP_RE = re.compile(
    r"\b(?:my\s+)?(?:file|files|folder|folders|disk|drive|memory|memories|word|doc|document|pc|computer|backup)\b",
    flags=re.IGNORECASE,
)
_WIN_CMD_DIRECT_RE = re.compile(
    r"^(?:(?:(?:hey|hi|hello)\s+)?jude[\s,:-]+)?(?:please\s+|can\s+you\s+)?"
    r"(?:(?:open\s+(?:my\s+|the\s+|current\s+|active\s+)?(?:cmd|command\s+prompt|terminal)\s+and\s+(?:run|type|typr|execute|write|enter)\s+(.+?))"
    r"|(?:(?:run|type|typr|execute|write|enter)\s+(.+?)\s+(?:in|on|inside|into)\s+(?:(?:my|the|this|current|open|active)\s+)*(?:cmd|command\s+prompt|terminal|powershell)))[.?!]*$",
    flags=re.IGNORECASE,
)
_OPEN_CMD_AND_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:open|launch|start)\s+(?:my\s+|the\s+)?(?:cmd|command\s+prompt|terminal)\s+and\s+(?:please\s+|(?:can|could|would)\s+you\s+)?(?:run|type|execute|show(?:\s+me)?)\s+(.+?)[.?!]*$",
    flags=re.IGNORECASE,
)
_SHOW_DIR_IN_TERM_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:show(?:\s+me)?|list)\s+(?:the\s+)?(?:dir|dirs|director(?:y|ies)|files)(?:\s+(?:in|of|on)\s+(?:drive\s+([a-z])|([a-z])\s+drive))?\s+(?:in|on|inside)\s+(?:my\s+|the\s+)?(?:cmd|command\s+prompt|terminal)[.?!]*$",
    flags=re.IGNORECASE,
)
_SHOW_LAST_IN_TERM_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?show(?:\s+me)?(?:\s+(?:it|that|this|the\s+output|them|the\s+directories))?\s+(?:in|inside|on)\s+(?:my\s+|the\s+)?(?:cmd|command\s+prompt|terminal)[.?!]*$",
    flags=re.IGNORECASE,
)
_SHOW_DIR_ACTIVE_TERM_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:show(?:\s+me)?|list)\s+(?:the\s+)?(?:dir|dirs|director(?:y|ies)|files)\s+(?:in|of|on)\s+(?:drive\s+([a-z])|([a-z])\s+drive)[.?!]*$",
    flags=re.IGNORECASE,
)
_TERM_CD_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:go\s+to|cd(?:\s+to)?|change\s+(?:dir(?:ectory)?|folder)\s+to|switch\s+to)\s+"
    r"(?:(?:directory|dir|folder|drive|local\s+disk)\s+([a-z])|([a-z])\s+drive|([a-z]:\\[^\n]*))[.?!]*$",
    flags=re.IGNORECASE,
)
_TERM_DIR_HERE_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:(?:show(?:\s+me)?|list)\s+(?:the\s+)?(?:current\s+)?(?:folder|dir|directory|directories|files)"
    r"(?:\s+(?:inside\s+this|in\s+here|here|inside))?|(?:run|type)\s+dir|what(?:'s|\s+is)\s+in\s+(?:this\s+folder|here))[.?!]*$",
    flags=re.IGNORECASE,
)
_ACTIVE_TERM_RUN_RE = re.compile(
    r"^(?:please\s+|(?:can|could|would)\s+you\s+)?(?:run|execute)\s+(.+?)[.?!]*$",
    flags=re.IGNORECASE,
)


def _extract_browser_search_query(cleaned: str) -> str:
    stripped = _strip_lead_ins(cleaned)
    m = _SEARCH_BROWSER_RE.match(stripped) or _SEARCH_BROWSER_RE.match(cleaned)
    if not m:
        return ""
    q = m.group(1).strip(" .?!\"'")
    q = re.sub(r"\s+(?:on|in)\s+(?:google\s+)?(?:chrome|browser|google)$", "", q, flags=re.IGNORECASE).strip()
    while True:
        prev = q
        q = re.sub(
            r"^(?:(?:on|in)\s+(?:google\s+chrome|chrome|google|the\s+web|browser)|google|online|the\s+web)\b[\s,:-]*",
            "",
            q,
            flags=re.IGNORECASE,
        ).strip()
        q = re.sub(
            r"^(?:and\s+)?(?:find|tell|show|give|get)(?:\s+me)?\s+(?:the\s+)?",
            "",
            q,
            flags=re.IGNORECASE,
        ).strip()
        q = re.sub(r"^(?:for|about)\s+", "", q, flags=re.IGNORECASE).strip()
        if q == prev:
            break
    return q


def _extract_direct_win_cmd(
    cleaned: str,
    target_hwnd: int | None = None,
    last_dir_path: str = "",
) -> tuple[str, str] | None:
    """Parse explicit CMD/live-terminal phrases into (command, explicit_cwd)."""
    low = (cleaned or "").lower()
    if any(w in low for w in ("vmware", "ubuntu", "linux")):
        return None
    stripped = _strip_lead_ins(cleaned) or cleaned

    m1 = _OPEN_CMD_AND_RE.match(stripped) or _OPEN_CMD_AND_RE.match(cleaned)
    if m1:
        raw_tail = m1.group(1).strip(" .?!")
        dm = re.match(
            r"^(?:the\s+)?(?:dir|dirs|director(?:y|ies)|files)(?:\s+(?:in|of|on)\s+(?:drive\s+([a-z])|([a-z])\s+drive))?$",
            raw_tail,
            flags=re.IGNORECASE,
        )
        if dm:
            let = dm.group(1) or dm.group(2)
            if let:
                p = f"{let.upper()}:\\"
                return f"dir {p}", p
            return "dir", ""
        return raw_tail, ""

    m2 = _WIN_CMD_DIRECT_RE.match(stripped) or _WIN_CMD_DIRECT_RE.match(cleaned)
    if m2:
        raw_cmd = ((m2.group(1) or m2.group(2)) or "").strip()
        if raw_cmd:
            return raw_cmd, ""

    m3 = _SHOW_DIR_IN_TERM_RE.match(stripped) or _SHOW_DIR_IN_TERM_RE.match(cleaned)
    if m3:
        let = m3.group(1) or m3.group(2)
        if let:
            p = f"{let.upper()}:\\"
            return f"dir {p}", p
        return "dir", ""

    m4 = _SHOW_LAST_IN_TERM_RE.match(stripped) or _SHOW_LAST_IN_TERM_RE.match(cleaned)
    if m4:
        if last_dir_path:
            return f"dir {last_dir_path}", last_dir_path
        return "dir", ""

    m5 = _SHOW_DIR_ACTIVE_TERM_RE.match(stripped) or _SHOW_DIR_ACTIVE_TERM_RE.match(cleaned)
    if m5 and find_open_terminal_window(target_hwnd) is not None:
        let = m5.group(1) or m5.group(2)
        if let:
            p = f"{let.upper()}:\\"
            return f"dir {p}", p

    if find_open_terminal_window(target_hwnd) is not None:
        m_cd = _TERM_CD_RE.match(stripped) or _TERM_CD_RE.match(cleaned)
        if m_cd:
            let = m_cd.group(1) or m_cd.group(2)
            explicit_p = (m_cd.group(3) or "").strip()
            p = f"{let.upper()}:\\" if let else explicit_p
            if p:
                return f"cd /d {p}", ""

        m_dir_here = _TERM_DIR_HERE_RE.match(stripped) or _TERM_DIR_HERE_RE.match(cleaned)
        if m_dir_here:
            return "dir", ""

    if is_terminal_hwnd(target_hwnd):
        m_run = _ACTIVE_TERM_RUN_RE.match(stripped) or _ACTIVE_TERM_RUN_RE.match(cleaned)
        if m_run:
            raw_cmd = m_run.group(1).strip(" .?!")
            if raw_cmd:
                return raw_cmd, ""

    return None
_WORD_EDIT_RE = re.compile(
    r"\bword\s+(?:doc(?:ument)?|file)\b.*\b(?:fill|edit|rewrite|polish|update|change|insert|fix|shorten|add|type|put|append|write)\b"
    r"|\b(?:fill|edit|rewrite|polish|update|change|insert|fix|shorten|add|type|put|append|write)\b.*\b(?:word\s+(?:doc(?:ument)?|file)|highlighted\s+(?:area|text|section|part)|on\s+the\s+highlighted)\b",
    flags=re.IGNORECASE,
)
_NOTEPAD_EDIT_RE = re.compile(
    r"\b(?:edit|rewrite|polish|fix|shorten|summarize|rephrase|clean\s+up)\b.*\b(?:notepad(?:\+\+)?|notebook)\b"
    r"|\b(?:notepad(?:\+\+)?|notebook)\b.*\b(?:edit|rewrite|polish|fix|shorten|summarize|rephrase)\b",
    flags=re.IGNORECASE,
)
_NOTEPAD_WRITE_RE = re.compile(
    r"\b(?:open|launch|start)\s+(?:a\s+|my\s+)?(?:notepad(?:\+\+)?|notebook)\s+and\s+(?:write|type|add|put|append|note|create)\b"
    r"|\b(?:write|type|add|put|append|insert|name)\b.*\b(?:in|into|to|on)\s+(?:my\s+|the\s+|that\s+)?(?:notepad(?:\+\+)?|notebook)\b"
    r"|\b(?:create|make|new)\s+(?:a\s+|an\s+)?(?:notepad(?:\s+file)?|text\s+file|note\s+file)\b",
    flags=re.IGNORECASE,
)
_ACTIVE_NOTEPAD_WRITE_RE = re.compile(
    r"^(?:(?:so|soo|now|just|please|can\s+you|could\s+you)\s+)*(?:write|type|add|put|insert|append)\s+.+$",
    flags=re.IGNORECASE,
)
_ACTIVE_NOTEPAD_EDIT_RE = re.compile(
    r"^(?:(?:so|soo|now|just|please|can\s+you|could\s+you)\s+)*(?:edit|rewrite|polish|fix|shorten|summarize|rephrase)\s+(?:this|it|that|the\s+text|my\s+text|grammar|here)\b.*$",
    flags=re.IGNORECASE,
)
_NOTEPAD_CLARIFY_RE = re.compile(
    r"^(?:in|into|inside|on)\s+(?:my\s+|the\s+|that\s+)?(?:notepad(?:\+\+)?|notebook)[.?!]*$",
    flags=re.IGNORECASE,
)
_GENERAL_CHAT_TOOL_HINT_RE = re.compile(
    r"\b(?:open|launch|start|close|focus|switch|minimize|maximize|restore|run|execute|type|write|edit|rewrite|"
    r"polish|create|make|word|docx|notepad|chrome|browser|tab|terminal|cmd|powershell|vmware|linux|ubuntu|"
    r"ssh|screen|window|windows|ui|button|screenshot|file|files|folder|drive|search|google|youtube|whatsapp|"
    r"remember|recall|forget|memory|delete|compress|zip)\b",
    flags=re.IGNORECASE,
)
# Requests mentioning multi-step PC/agent concepts always belong to the Tier 2 Tool-Calling Agent
_AGENT_BYPASS_RE = re.compile(
    r"\b(?:terminal|powershell|cmd|close|focus|switch\s+to|windows|create\s+(?:a\s+)?word|new\s+word|"
    r"executive\s+summary|read\s+(?:the\s+|my\s+)?(?:word|doc|document|section|paragraph)|"
    r"vmware|linux|ubuntu|vm\b|ssh|whatsapp|google\s+for|youtube|inspect\s+ui|buttons?\s+on)\b",
    flags=re.IGNORECASE,
)


_COMPRESS_INTENT_RE = re.compile(
    r"\b(?:compress|zip(?:\s+up)?|archive|bayzip)\b",
    flags=re.IGNORECASE,
)
_SCREEN_QUERY_RE = re.compile(
    r"\b(?:what(?:'s|\s+is)\s+(?:currently\s+)?on\s+my\s+screen|"
    r"(?:read|explain|describe|look\s+at)\s+(?:what(?:'s|\s+is)\s+(?:currently\s+)?on\s+|the\s+text\s+on\s+|my\s+)screen)\b",
    flags=re.IGNORECASE,
)
_LEAD_IN_RE = re.compile(
    r"^(?:(?:no|nope|yes|yeah|ok|okay|well|actually|wait|now|then|just|so|uh|um|hey|hi|hello|jude)[\s,:-]+)+",
    flags=re.IGNORECASE,
)


def _strip_lead_ins(text: str) -> str:
    """Strip conversational lead-ins/fillers (e.g. 'No, ', 'Okay, ', 'Jude, ') cleanly."""
    return _LEAD_IN_RE.sub("", " ".join((text or "").strip().split())).strip()


def _match_deterministic_guard(
    cleaned: str,
    target_hwnd: int | None = None,
    last_dir_path: str = "",
    last_user_text: str = "",
) -> tuple[str, str] | None:
    """Catch deterministic Tier 1 / Word / Agent commands before the 9-class ONNX classifier."""
    low = cleaned.lower()
    stripped = _strip_lead_ins(cleaned)
    low_stripped = stripped.lower()
    if _MEMORY_LIST_RE.search(low) or _PERSONAL_RECALL_RE.search(stripped) or _PERSONAL_RECALL_RE.search(cleaned):
        return ("RECALL_MEMORY", "tier1")
    if _MEMORY_DELETE_RE.search(low):
        return ("DELETE_MEMORY", "tier1")
    if ("highlight" in low or "selected" in low) and "read" in low and not any(
        w in low for w in ("edit", "rewrite", "polish", "shorten", "fix", "add", "type", "insert", "put")
    ):
        return ("READ_SELECTION", "tier1")
    if _SCREEN_QUERY_RE.search(low):
        return ("EXPLAIN_SCREEN", "tier2")
    if _DATE_TIME_RE.search(stripped) or _DATE_TIME_RE.search(cleaned) or _SYSTEM_STATUS_RE.search(stripped) or _SYSTEM_STATUS_RE.search(cleaned):
        return ("SYSTEM_INFO", "tier1")
    if _UNSUPPORTED_WHATSAPP_MSG_RE.search(stripped) or _UNSUPPORTED_WHATSAPP_MSG_RE.search(cleaned):
        return ("UNSUPPORTED_MESSAGING", "tier1")
    if _SCREENSHOT_RE.search(stripped) or _SCREENSHOT_RE.search(cleaned):
        return ("TAKE_SCREENSHOT", "tier1")
    if _LOCAL_FILE_SEARCH_RE.match(stripped) or _LOCAL_FILE_SEARCH_RE.match(cleaned):
        return ("LOCAL_FILE_SEARCH", "tier1")
    if _NEW_TAB_RE.match(stripped) or _NEW_TAB_RE.match(cleaned):
        return ("OPEN_NEW_TAB", "tier1")
    search_q = _extract_browser_search_query(cleaned)
    if search_q and not _SEARCH_LOCAL_SKIP_RE.search(low_stripped):
        return ("BROWSER_SEARCH", "tier1")
    if _extract_direct_win_cmd(cleaned, target_hwnd=target_hwnd, last_dir_path=last_dir_path) is not None:
        return ("WIN_CMD_DIRECT", "tier2")
    if _DRIVE_OPEN_RE.search(low_stripped) or _DRIVE_OPEN_RE.search(low):
        return ("OPEN_TARGET", "tier1")
    if _BARE_TERMINAL_RE.match(stripped) or _BARE_TERMINAL_RE.match(cleaned):
        return ("OPEN_TERMINAL_DIRECT", "tier1")
    if _WIN_CTRL_RE.match(stripped) or _WIN_CTRL_RE.match(cleaned):
        return ("WINDOW_CONTROL_DIRECT", "tier1")
    if _CLOSE_TAB_RE.match(stripped) or _CLOSE_TAB_RE.match(cleaned):
        return ("CLOSE_TAB_DIRECT", "tier2")
    if _CLOSE_APP_RE.match(stripped) or _CLOSE_APP_RE.match(cleaned):
        return ("CLOSE_APP_DIRECT", "tier2")
    if _NOTEPAD_EDIT_RE.search(low):
        return ("NOTEPAD_EDIT", "tier2")
    if _NOTEPAD_WRITE_RE.search(low):
        return ("NOTEPAD_WRITE", "tier2")
    if _NOTEPAD_CLARIFY_RE.fullmatch(low_stripped) and re.search(
        r"\b(?:write|type|add|put|name)\b", last_user_text, flags=re.IGNORECASE
    ):
        return ("NOTEPAD_WRITE", "tier2")
    if is_notepad_hwnd(target_hwnd):
        if _ACTIVE_NOTEPAD_EDIT_RE.match(stripped) and not re.search(r"\b(?:word|cmd|terminal)\b", low):
            return ("NOTEPAD_EDIT", "tier2")
        if _ACTIVE_NOTEPAD_WRITE_RE.match(stripped) and not re.search(
            r"\b(?:word|cmd|terminal|powershell|memory)\b", low
        ):
            return ("NOTEPAD_WRITE", "tier2")
    if (
        (_OPEN_APP_RE.match(stripped) or _OPEN_APP_RE.match(cleaned))
        and not re.search(
            r"\b(?:terminal|powershell|cmd|command\s+prompt|create|new\s+word|new\s+tab|search|linux|ubuntu|ssh|vm\b|vms\b|compress|zip|archive)\b",
            low_stripped,
        )
        and open_target(stripped or cleaned, dry_run=True)[0]
    ):
        return ("OPEN_TARGET", "tier1")
    if _COMPRESS_INTENT_RE.search(low) and not re.match(
        r"^(?:please\s+|can\s+you\s+)?(?:open|launch|start|close|search|find|locate)\s+(?:the\s+)?bayzip\b",
        low_stripped,
        flags=re.IGNORECASE,
    ):
        return ("COMPRESS_FILES", "tier2")
    if _WORD_EDIT_RE.search(low) and not re.search(r"\b(?:create|new|make)\b", low):
        return ("EDIT_DOCUMENT", "tier2")
    if _AGENT_BYPASS_RE.search(low):
        return ("AGENT_TASK", "tier2")
    return None


class JudeEngine:
    """Two-tier J.U.D.E. orchestrator connecting high-confidence Tier 1 to Tier 2 Tool Agent."""

    def __init__(
        self,
        model_dir: Path = TIER1_MODEL_DIR,
        memory_db_path: Path = MEMORY_DB_PATH,
        backups_dir: Path = BACKUPS_DIR,
        feedback_path: Path | None = None,
        ollama: OllamaClient | None = None,
    ) -> None:
        self.memory_db_path = Path(memory_db_path)
        self.backups_dir = Path(backups_dir)
        self.feedback_path = Path(feedback_path) if feedback_path else (DATA_DIR / "feedback.jsonl")
        self.ollama = ollama or OllamaClient()

        try:
            self.router: IntentRouter | _FallbackRouter = IntentRouter(model_dir=model_dir)
            self.using_onnx = True
        except FileNotFoundError:
            self.router = _FallbackRouter()
            self.using_onnx = False

        self._pending: dict[str, PendingConfirmation] = {}
        self._last_opened_target: str = ""
        self._last_dir_path: str = ""
        self._last_user_text: str = ""

    @property
    def router_status(self) -> str:
        if self.using_onnx:
            return (
                f"ONNX INT8 ({self.router.active_provider}, "
                f"fast >={TIER1_CONFIDENCE_THRESHOLD:.2f}, silent Tier 2 escalation)"
            )
        return "Rule Fallback (ONNX bundle not found)"

    def _log_feedback(self, event: str, text: str, intent: str, confidence: float) -> None:
        self.feedback_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "event": event,
            "text": text,
            "intent": intent,
            "confidence": round(confidence, 4),
        }
        with self.feedback_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")

    def _run_tier1_action(self, intent: str, text: str, target_hwnd: int | None = None) -> str:
        if intent == "SAVE_MEMORY":
            return save_memory(text, db_path=self.memory_db_path)
        if intent == "RECALL_MEMORY":
            return recall_memory(text, db_path=self.memory_db_path)
        if intent == "DELETE_MEMORY":
            return delete_memory_by_query(text, db_path=self.memory_db_path)
        if intent == "READ_SELECTION":
            _, msg = read_highlighted_text(target_hwnd=target_hwnd)
            return msg
        if intent == "OPEN_NEW_TAB":
            browser_win = find_open_browser_window(target_hwnd)
            if browser_win is not None and (
                (target_hwnd and int(browser_win.get("hwnd") or 0) == int(target_hwnd))
                or os.environ.get("JUDE_HEADLESS_TEST") != "1"
            ):
                ok, msg = open_new_tab_in_running_browser(target_hwnd=target_hwnd)
            else:
                ok, msg = open_chrome(url="chrome://newtab")
            if ok:
                self._last_opened_target = "chrome"
                log_activity("open_target", "Chrome new tab", msg, db_path=self.memory_db_path)
            return msg
        if intent == "UNSUPPORTED_MESSAGING":
            return "I can open WhatsApp for you, but I cannot send or stage WhatsApp messages automatically yet."
        if intent == "BROWSER_SEARCH":
            q = _extract_browser_search_query(text)
            url = f"https://www.google.com/search?q={quote_plus(q)}"
            ok, msg = open_chrome(url=url)
            if ok:
                self._last_opened_target = "chrome"
                log_activity("google_browser", q, url, db_path=self.memory_db_path)
            return msg
        if intent == "OPEN_TARGET":
            ok, msg = open_target(_strip_lead_ins(text) or text)
            if ok:
                self._remember_opened_target(msg)
                log_activity("open_target", text[:120], msg, db_path=self.memory_db_path)
            return msg
        if intent == "TAKE_SCREENSHOT":
            mode = "window" if any(w in text.lower() for w in ("window", "active")) else "full"
            ok, msg = take_screenshot(mode=mode, target_hwnd=target_hwnd)
            if ok:
                log_activity("take_screenshot", mode, msg, db_path=self.memory_db_path)
            return msg
        if intent == "LOCAL_FILE_SEARCH":
            stripped = _strip_lead_ins(text) or text
            m = _LOCAL_FILE_SEARCH_RE.match(stripped) or _LOCAL_FILE_SEARCH_RE.match(text)
            raw_pat = (m.group(1) if m else "").strip()
            pat = re.sub(r"\s+(?:folder|files?|director(?:y|ies))$", "", raw_pat, flags=re.IGNORECASE).strip()
            let = (m.group(2) or m.group(3) or m.group(4) or "").upper() if m else ""
            alias = (m.group(5) or "").strip() if m else ""
            search_path = f"{let}:\\" if let else alias
            if search_path:
                self._last_dir_path = search_path
            res_txt = navigate_files(path=search_path, action="find", pattern=pat)
            log_activity("navigate_files", search_path or "find", pat, db_path=self.memory_db_path)
            return res_txt
        if intent == "OPEN_TERMINAL_DIRECT":
            use_cmd = bool(re.search(r"\b(?:cmd|command\s+prompt)\b", text, flags=re.IGNORECASE))
            ok, msg = open_terminal("", shell="cmd") if use_cmd else open_terminal("")
            if ok:
                self._last_opened_target = "terminal"
                log_activity("open_terminal", "cmd" if use_cmd else "default", msg, db_path=self.memory_db_path)
            return msg
        if intent == "WINDOW_CONTROL_DIRECT":
            stripped = _strip_lead_ins(text) or text
            m = _WIN_CTRL_RE.match(stripped) or _WIN_CTRL_RE.match(text)
            act = (m.group(1) if m else "minimize").lower()
            query = (m.group(2) if m and m.group(2) else "").strip()
            if query.lower() in {"it", "that", "this", "this app", "that app", "this window"}:
                query = self._last_opened_target
            ok, msg = control_window(action=act, query=query, target_hwnd=target_hwnd)
            if ok:
                log_activity("window_control", f"{act}:{query or 'active'}", msg, db_path=self.memory_db_path)
            return msg
        if intent == "SYSTEM_INFO":
            return get_system_info(text)
        return f"Unsupported Tier 1 action: {intent}"

    def _remember_opened_target(self, open_msg: str) -> None:
        m = re.match(r"^(?:Launched|Opened)\s+`?([^`]+?)`?\.?$", open_msg.strip(), flags=re.I)
        if m:
            raw = m.group(1).strip()
            if raw.lower().startswith("google chrome"):
                self._last_opened_target = "chrome"
            elif raw.lower().startswith("microsoft word"):
                self._last_opened_target = "word"
            elif raw.lower().startswith("whatsapp"):
                self._last_opened_target = "whatsapp"
            elif raw.lower().endswith("\\") or "\\" in raw:
                self._last_opened_target = "file manager"
            else:
                self._last_opened_target = raw.split(" in File Explorer", 1)[0].strip()

    @staticmethod
    def _clean_open_spoken(open_msg: str) -> str:
        low = open_msg.lower()
        if "in file explorer" in low:
            m = re.search(r"([A-Za-z]):\\", open_msg)
            return f"Opened {m.group(1).upper()} drive." if m else "Opened File Explorer."
        if "\\" in open_msg:
            m = re.search(r"`([^`]+)`", open_msg)
            if m:
                name = Path(m.group(1)).name or m.group(1)
                return f"Opened {name}."
        return _spoken_excerpt(open_msg)

    def _run_tier2_agent(
        self,
        cleaned: str,
        intent: str,
        confidence: float,
        gate_action: str,
        router_ms: float,
        t_start: float,
        target_hwnd: int | None,
    ) -> EngineResponse:
        agent_out = run_agent_turn(
            user_text=cleaned,
            ollama=self.ollama,
            target_hwnd=target_hwnd,
            memory_db_path=self.memory_db_path,
            backups_dir=self.backups_dir,
        )
        total_ms = (time.perf_counter() - t_start) * 1000.0
        pending_spec = agent_out.get("pending_spec")
        if pending_spec is not None:
            pid = uuid.uuid4().hex[:10]
            pending = PendingConfirmation(
                id=pid,
                kind=pending_spec["kind"],
                title=pending_spec["title"],
                summary=pending_spec["summary"],
                intent=pending_spec.get("intent", intent),
                confidence=float(pending_spec.get("confidence", confidence)),
                target_path=pending_spec.get("target_path", ""),
                backup_note=pending_spec.get("backup_note", ""),
                before_text=pending_spec.get("before_text", ""),
                after_text=pending_spec.get("after_text", ""),
                payload={
                    **pending_spec.get("payload", {}),
                    "original_text": cleaned,
                    "router_ms": router_ms,
                },
            )
            self._pending[pid] = pending
            reply = agent_out["reply"]
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=pending.intent,
                tier_used="pending",
                confidence=pending.confidence,
                gate_action="confirm",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Agent · Confirm ({total_ms / 1000:.1f}s)",
                sources=agent_out.get("sources") or [],
                pending=pending,
            )

        reply = agent_out.get("reply") or "Done."
        for opened in agent_out.get("opened_targets") or []:
            if opened:
                self._last_opened_target = opened
        tools_used = agent_out.get("tools_used") or []
        badge = (
            f"Agent · {len(tools_used)} tool(s) · {total_ms / 1000:.2f} s"
            if tools_used
            else f"Tier 2 · {total_ms / 1000:.2f} s"
        )
        return EngineResponse(
            reply=reply,
            spoken_summary=_spoken_excerpt(reply),
            intent=intent,
            tier_used="tier2",
            confidence=confidence,
            gate_action=gate_action,
            router_ms=router_ms,
            total_ms=total_ms,
            badge_text=badge,
            sources=agent_out.get("sources") or [],
        )

    def process(self, text: str, target_hwnd: int | None = None) -> EngineResponse:
        """Route and handle a user command through fast Tier 1 or Tier 2 Tool Agent."""
        t_start = time.perf_counter()
        cleaned = " ".join(text.strip().split())
        if not cleaned:
            return EngineResponse(
                reply="Type or ask a command for J.U.D.E.",
                spoken_summary="",
                intent="GENERAL_CHAT",
                tier_used="tier1",
                confidence=1.0,
                gate_action="direct",
                router_ms=0.0,
                total_ms=0.0,
                badge_text="Ready",
            )

        quick_reply = _match_quick_social(cleaned)
        if quick_reply is not None:
            threading.Thread(target=self.ollama.ensure_server_running, daemon=True).start()
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=quick_reply,
                spoken_summary=quick_reply,
                intent="GENERAL_CHAT",
                tier_used="tier1",
                confidence=1.0,
                gate_action="direct",
                router_ms=0.0,
                total_ms=total_ms,
                badge_text=f"Tier 1 · Instant · {total_ms:.1f} ms",
            )

        prev_user_text = self._last_user_text
        if not _NOTEPAD_CLARIFY_RE.fullmatch(_strip_lead_ins(cleaned).lower()):
            self._last_user_text = cleaned

        drive_hint = re.search(r"\b(?:local\s+disk|drive)\s+([a-z])\b|\b([a-z])\s+drive\b", cleaned, flags=re.IGNORECASE)
        if drive_hint:
            let = (drive_hint.group(1) or drive_hint.group(2) or "").upper()
            if let:
                self._last_dir_path = f"{let}:\\"

        guard = _match_deterministic_guard(
            cleaned,
            target_hwnd=target_hwnd,
            last_dir_path=self._last_dir_path,
            last_user_text=prev_user_text,
        )
        if guard is not None:
            guard_intent, guard_tier = guard
            route = RouteResult(
                text=cleaned,
                intent=guard_intent,
                tier=guard_tier,
                confidence=1.0,
                gate_action="direct",
                effective_tier=guard_tier,
                latency_ms=0.1,
                provider="RuleGuard",
                top_candidates=[(guard_intent, 1.0)],
            )
            if guard_tier == "tier1":
                reply = self._run_tier1_action(guard_intent, cleaned, target_hwnd=target_hwnd)
                total_ms = (time.perf_counter() - t_start) * 1000.0
                spoken = (
                    self._clean_open_spoken(reply)
                    if guard_intent == "OPEN_TARGET"
                    else _spoken_excerpt(reply)
                )
                return EngineResponse(
                    reply=reply,
                    spoken_summary=spoken,
                    intent=guard_intent,
                    tier_used="tier1",
                    confidence=1.0,
                    gate_action="direct",
                    router_ms=0.1,
                    total_ms=total_ms,
                    badge_text=f"Tier 1 · Fast · {total_ms:.1f} ms",
                )
            if guard_intent == "CLOSE_TAB_DIRECT":
                stripped_tab = _strip_lead_ins(cleaned) or cleaned
                m = _CLOSE_TAB_RE.match(stripped_tab) or _CLOSE_TAB_RE.match(cleaned)
                raw_tab = (m.group(1) if m and m.group(1) else "").strip()
                plan = plan_close_browser_tab(raw_tab, target_hwnd=target_hwnd)
                total_ms = (time.perf_counter() - t_start) * 1000.0
                if not plan.get("ok"):
                    err = plan.get("error", "Couldn't find an open browser tab to close.")
                    return EngineResponse(
                        reply=err,
                        spoken_summary=_spoken_excerpt(err),
                        intent="CLOSE_TAB",
                        tier_used="tier2",
                        confidence=1.0,
                        gate_action="direct",
                        router_ms=0.1,
                        total_ms=total_ms,
                        badge_text=f"Tab · Close · {total_ms:.1f} ms",
                    )
                pid = uuid.uuid4().hex[:10]
                pending = PendingConfirmation(
                    id=pid,
                    kind="close_tab",
                    title="Confirm Closing Browser Tab",
                    summary=f"Close browser tab `{plan['tab_title']}` in {plan['process']}?",
                    intent="CLOSE_TAB",
                    confidence=1.0,
                    target_path=f"{plan['tab_title']} ({plan['process']})",
                    payload={**plan, "original_text": cleaned, "router_ms": 0.1},
                )
                self._pending[pid] = pending
                msg = f"Ready to close browser tab `{plan['tab_title']}`. Confirm to continue."
                return EngineResponse(
                    reply=msg,
                    spoken_summary=f"Confirm closing tab {plan['tab_title'][:40]}.",
                    intent="CLOSE_TAB",
                    tier_used="pending",
                    confidence=1.0,
                    gate_action="confirm",
                    router_ms=0.1,
                    total_ms=total_ms,
                    badge_text=f"Tab · Confirm ({total_ms:.0f} ms)",
                    pending=pending,
                )
            if guard_intent == "CLOSE_APP_DIRECT":
                stripped_close = _strip_lead_ins(cleaned) or cleaned
                m = _CLOSE_APP_RE.match(stripped_close) or _CLOSE_APP_RE.match(cleaned)
                raw_target = (m.group(1) if m else "").strip()
                raw_target = re.sub(r"[\s,]+jude$", "", raw_target, flags=re.I).strip()
                raw_low = raw_target.lower()
                deictic_screen = raw_low in {
                    "this on my screen",
                    "this window on my screen",
                    "what's on my screen",
                    "whats on my screen",
                    "active window",
                    "current window",
                    "the window",
                    "that window",
                    "this window",
                }
                deictic_prev = raw_low in {"it", "that", "this", "this app", "that app", "the app"}
                plan: dict | None = None
                if deictic_screen and target_hwnd:
                    plan = plan_close_hwnd(target_hwnd)
                    if not plan.get("ok") and self._last_opened_target:
                        plan = plan_close_app(self._last_opened_target)
                elif deictic_prev:
                    raw_target = self._last_opened_target
                    if not raw_target and target_hwnd:
                        plan = plan_close_hwnd(target_hwnd)

                if plan is None:
                    if not raw_target:
                        total_ms = (time.perf_counter() - t_start) * 1000.0
                        msg = "Tell me which open app or window you want me to close."
                        return EngineResponse(
                            reply=msg,
                            spoken_summary=msg,
                            intent="CLOSE_APP",
                            tier_used="tier2",
                            confidence=1.0,
                            gate_action="direct",
                            router_ms=0.1,
                            total_ms=total_ms,
                            badge_text=f"Agent · Clarify · {total_ms:.1f} ms",
                        )
                    plan = plan_close_app(raw_target)
                total_ms = (time.perf_counter() - t_start) * 1000.0
                if not plan.get("ok"):
                    err = plan.get("error", f"Couldn't find an open window for {raw_target}.")
                    return EngineResponse(
                        reply=err,
                        spoken_summary=_spoken_excerpt(err),
                        intent="CLOSE_APP",
                        tier_used="tier2",
                        confidence=1.0,
                        gate_action="direct",
                        router_ms=0.1,
                        total_ms=total_ms,
                        badge_text=f"Agent · Close · {total_ms:.1f} ms",
                    )
                pid = uuid.uuid4().hex[:10]
                pending = PendingConfirmation(
                    id=pid,
                    kind="close_app",
                    title=f"Confirm Closing {plan['process']}",
                    summary=f"Send a close request to window `{plan['title']}` ({plan['process']})?",
                    intent="CLOSE_APP",
                    confidence=1.0,
                    target_path=f"{plan['title']} ({plan['process']})",
                    payload={**plan, "original_text": cleaned, "router_ms": 0.1},
                )
                self._pending[pid] = pending
                msg = f"Ready to close `{plan['title']}`. Confirm to continue."
                return EngineResponse(
                    reply=msg,
                    spoken_summary=f"Confirm closing {plan['process'].replace('.exe', '')}.",
                    intent="CLOSE_APP",
                    tier_used="pending",
                    confidence=1.0,
                    gate_action="confirm",
                    router_ms=0.1,
                    total_ms=total_ms,
                    badge_text=f"Agent · Confirm ({total_ms:.0f} ms)",
                    pending=pending,
                )
            if guard_intent == "WIN_CMD_DIRECT":
                parsed_cmd = _extract_direct_win_cmd(
                    cleaned,
                    target_hwnd=target_hwnd,
                    last_dir_path=self._last_dir_path,
                )
                raw_cmd, explicit_cwd = parsed_cmd if parsed_cmd is not None else ("", "")
                if explicit_cwd:
                    self._last_dir_path = explicit_cwd
                plan = plan_windows_command(
                    raw_cmd,
                    cwd=explicit_cwd,
                    open_visible_cmd=True,
                    target_hwnd=target_hwnd,
                )
                total_ms = (time.perf_counter() - t_start) * 1000.0
                if not plan.get("ok"):
                    err = plan.get("error", "Could not stage Windows CMD command.")
                    return EngineResponse(
                        reply=err,
                        spoken_summary=_spoken_excerpt(err),
                        intent="RUN_WIN_CMD",
                        tier_used="tier2",
                        confidence=1.0,
                        gate_action="direct",
                        router_ms=0.1,
                        total_ms=total_ms,
                        badge_text=f"CMD · Blocked · {total_ms:.1f} ms",
                    )
                pid = uuid.uuid4().hex[:10]
                term_title = str(plan.get("reuse_terminal_title") or "").strip()
                summary_txt = (
                    f"Review and confirm before typing this live into `{term_title}`:"
                    if plan.get("reuse_terminal_hwnd")
                    else "Review and confirm before opening Command Prompt and executing:"
                )
                pending = PendingConfirmation(
                    id=pid,
                    kind="win_cmd",
                    title="Confirm Windows CMD Command",
                    summary=summary_txt,
                    intent="RUN_WIN_CMD",
                    confidence=1.0,
                    target_path=plan["cwd"],
                    backup_note=plan["command"],
                    after_text=plan["command"],
                    payload={**plan, "original_text": cleaned, "router_ms": 0.1},
                )
                self._pending[pid] = pending
                msg = f"Ready to run `{plan['command']}` in CMD. Confirm to execute."
                return EngineResponse(
                    reply=msg,
                    spoken_summary="Please confirm before I run that command in Command Prompt.",
                    intent="RUN_WIN_CMD",
                    tier_used="pending",
                    confidence=1.0,
                    gate_action="confirm",
                    router_ms=0.1,
                    total_ms=total_ms,
                    badge_text=f"CMD · Confirm ({total_ms:.0f} ms)",
                    pending=pending,
                )
        else:
            route = self.router.predict(cleaned)

        # File compression ALWAYS requires explicit user confirmation (trigger from >=0.55)
        if route.intent == "COMPRESS_FILES" and route.confidence >= TIER1_CONFIRM_THRESHOLD:
            plan = plan_compression(cleaned)
            bayzip_path = str(find_bayzip_exe() or "")
            if not plan["ok"] and "Refusing to compress an entire drive" in plan["error"]:
                total_ms = (time.perf_counter() - t_start) * 1000.0
                return EngineResponse(
                    reply=plan["error"],
                    spoken_summary=plan["error"],
                    intent=route.intent,
                    tier_used="tier1",
                    confidence=route.confidence,
                    gate_action=route.gate_action,
                    router_ms=route.latency_ms,
                    total_ms=total_ms,
                    badge_text=f"Tier 1 · Fast · {total_ms:.1f} ms",
                )

            pid = uuid.uuid4().hex[:10]
            if not plan["ok"]:
                pending = PendingConfirmation(
                    id=pid,
                    kind="compress",
                    title="Compress with BayZip",
                    summary="Browse a file or folder below to compress with BayZip (recommended over built-in Windows ZIP).",
                    intent=route.intent,
                    confidence=route.confidence,
                    target_path="",
                    backup_note="Original source files remain untouched.",
                    payload={
                        "needs_browse": True,
                        "source_path": "",
                        "archive_path": "",
                        "bayzip_exe": bayzip_path,
                        "original_text": cleaned,
                        "router_ms": route.latency_ms,
                    },
                )
                self._pending[pid] = pending
                total_ms = (time.perf_counter() - t_start) * 1000.0
                return EngineResponse(
                    reply="Choose the file or folder to compress — I recommend using BayZip instead of built-in Windows ZIP.",
                    spoken_summary="Please browse the file or folder to compress. I recommend using BayZip.",
                    intent=route.intent,
                    tier_used="pending",
                    confidence=route.confidence,
                    gate_action="confirm",
                    router_ms=route.latency_ms,
                    total_ms=total_ms,
                    badge_text="BayZip · Browse",
                    pending=pending,
                )

            pending = PendingConfirmation(
                id=pid,
                kind="compress",
                title="Compress with BayZip",
                summary=(
                    f"Compress {plan['file_count']} file(s) ({plan['total_mb']:.2f} MB) — "
                    "BayZip is recommended over built-in Windows ZIP!"
                ),
                intent=route.intent,
                confidence=route.confidence,
                target_path=plan["archive_path"],
                backup_note="Original source files remain untouched.",
                payload={**plan, "bayzip_exe": bayzip_path, "original_text": cleaned, "router_ms": route.latency_ms},
            )
            self._pending[pid] = pending
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=f"Ready to compress `{Path(plan['source_path']).name}` — I recommend using BayZip. Confirm to proceed.",
                spoken_summary="Please confirm to compress. I recommend using BayZip.",
                intent=route.intent,
                tier_used="pending",
                confidence=route.confidence,
                gate_action="confirm",
                router_ms=route.latency_ms,
                total_ms=total_ms,
                badge_text=f"BayZip · Confirm ({route.confidence:.0%})",
                pending=pending,
            )

        # Tier 1 direct execution ONLY when high confidence (>= 0.88). Zero nagging confirm popups!
        if route.tier == "tier1" and route.confidence >= TIER1_CONFIDENCE_THRESHOLD:
            if route.intent == "OPEN_TARGET":
                if re.search(
                    r"\b(?:open|launch|start|run|go\s+to|take\s+me|show|bring|pull\s+up)\b|[:\\/]",
                    cleaned,
                    flags=re.IGNORECASE,
                ):
                    ok, msg = open_target(cleaned)
                    if ok:
                        log_activity("open_target", cleaned[:120], msg, db_path=self.memory_db_path)
                        total_ms = (time.perf_counter() - t_start) * 1000.0
                        return EngineResponse(
                            reply=msg,
                            spoken_summary=_spoken_excerpt(msg),
                            intent=route.intent,
                            tier_used="tier1",
                            confidence=route.confidence,
                            gate_action="direct",
                            router_ms=route.latency_ms,
                            total_ms=total_ms,
                            badge_text=f"Tier 1 · Fast · {total_ms:.1f} ms",
                        )
                # Unknown open target or noun-only noise -> let Tier 2 agent handle
            else:
                reply = self._run_tier1_action(route.intent, cleaned, target_hwnd=target_hwnd)
                total_ms = (time.perf_counter() - t_start) * 1000.0
                return EngineResponse(
                    reply=reply,
                    spoken_summary=_spoken_excerpt(reply),
                    intent=route.intent,
                    tier_used="tier1",
                    confidence=route.confidence,
                    gate_action="direct",
                    router_ms=route.latency_ms,
                    total_ms=total_ms,
                    badge_text=f"Tier 1 · Fast · {total_ms:.1f} ms",
                )

        # Tier 2: EXPLAIN_SCREEN always captures real window/OCR/Word content before answering
        if route.intent == "EXPLAIN_SCREEN":
            reply = explain_screen(cleaned, self.ollama, target_hwnd=target_hwnd)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=route.intent,
                tier_used="tier2",
                confidence=route.confidence,
                gate_action="direct",
                router_ms=route.latency_ms,
                total_ms=total_ms,
                badge_text=f"Screen · {total_ms / 1000:.2f} s",
            )

        # Tier 2: EDIT_DOCUMENT always stages an editable diff preview + confirmation first
        if route.intent == "EDIT_DOCUMENT":
            prep = prepare_word_edit(cleaned, self.ollama, memory_db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            if not prep.get("ok"):
                err = prep.get("error", "Could not inspect Microsoft Word.")
                return EngineResponse(
                    reply=err,
                    spoken_summary=err,
                    intent=route.intent,
                    tier_used="tier2",
                    confidence=route.confidence,
                    gate_action=route.gate_action,
                    router_ms=route.latency_ms,
                    total_ms=total_ms,
                    badge_text=f"Tier 2 · {total_ms / 1000:.2f} s",
                )

            pid = uuid.uuid4().hex[:10]
            pending = PendingConfirmation(
                id=pid,
                kind="word_edit",
                title=f"Confirm Word Edit ({prep['doc_name']})",
                summary="Review the proposed revision below. A lightweight text undo snapshot will be saved first.",
                intent=route.intent,
                confidence=route.confidence,
                target_path=prep["doc_full_path"] or prep["doc_name"],
                backup_note=f"Text undo snapshot saved into {self.backups_dir.name}/ before applying.",
                before_text=prep["before_text"],
                after_text=prep["after_text"],
                payload={**prep, "instruction": cleaned, "original_text": cleaned, "router_ms": route.latency_ms},
            )
            self._pending[pid] = pending
            return EngineResponse(
                reply=f"Drafted a proposed edit for `{prep['doc_name']}`. Review and confirm to apply.",
                spoken_summary="I drafted an edit for your Word document. Please review it.",
                intent=route.intent,
                tier_used="pending",
                confidence=route.confidence,
                gate_action="confirm",
                router_ms=route.latency_ms,
                total_ms=total_ms,
                badge_text=f"Tier 2 · Review Diff ({total_ms / 1000:.2f} s)",
                pending=pending,
            )

        # Tier 2: NOTEPAD_WRITE / NOTEPAD_EDIT stage editable confirmation with optional .undo.txt backup
        if route.intent in {"NOTEPAD_WRITE", "NOTEPAD_EDIT"}:
            is_edit = route.intent == "NOTEPAD_EDIT"
            prep = prepare_notepad_write(
                cleaned,
                self.ollama,
                target_hwnd=target_hwnd,
                force_edit=is_edit,
                memory_db_path=self.memory_db_path,
                fallback_instruction=prev_user_text,
            )
            total_ms = (time.perf_counter() - t_start) * 1000.0
            if not prep.get("ok"):
                err = prep.get("error", "Could not prepare Notepad action.")
                return EngineResponse(
                    reply=err,
                    spoken_summary=_spoken_excerpt(err),
                    intent=route.intent,
                    tier_used="tier2",
                    confidence=route.confidence,
                    gate_action="direct",
                    router_ms=route.latency_ms,
                    total_ms=total_ms,
                    badge_text=f"Notepad · {total_ms / 1000:.2f} s",
                )

            pid = uuid.uuid4().hex[:10]
            kind = "notepad_edit" if prep.get("mode") == "edit_live" else "notepad_write"
            title_txt = (
                f"Confirm Notepad Edit ({prep.get('window_title', 'Notepad')})"
                if kind == "notepad_edit"
                else "Confirm Notepad Text"
            )
            summary_txt = (
                "Review the proposed revision below. A lightweight text undo snapshot will be saved first."
                if kind == "notepad_edit"
                else "Review or edit the proposed text before J.U.D.E. writes it to Notepad."
            )
            backup_note = (
                f"Text undo snapshot saved into {self.backups_dir.name}/ before applying."
                if kind == "notepad_edit"
                else "Existing files are never overwritten."
            )
            pending = PendingConfirmation(
                id=pid,
                kind=kind,
                title=title_txt,
                summary=summary_txt,
                intent=route.intent,
                confidence=route.confidence,
                target_path=str(prep.get("target_path") or "Notepad"),
                backup_note=backup_note,
                before_text=str(prep.get("before_text") or ""),
                after_text=str(prep.get("after_text") or ""),
                payload={**prep, "original_text": cleaned, "router_ms": route.latency_ms},
            )
            self._pending[pid] = pending
            return EngineResponse(
                reply=f"Ready to update `{pending.target_path}`. Review and confirm to apply.",
                spoken_summary="I prepared the text for Notepad. Please review and confirm.",
                intent=route.intent,
                tier_used="pending",
                confidence=route.confidence,
                gate_action="confirm",
                router_ms=route.latency_ms,
                total_ms=total_ms,
                badge_text=f"Notepad · Confirm ({total_ms / 1000:.2f} s)",
                pending=pending,
            )

        # Fast path for pure conversational Q&A (skipping tool schemas)
        if (
            route.intent == "GENERAL_CHAT"
            and route.confidence >= 0.70
            and hasattr(self.ollama, "chat")
            and not _GENERAL_CHAT_TOOL_HINT_RE.search(cleaned)
        ):
            reply = self.ollama.chat(cleaned, max_tokens=280)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=route.intent,
                tier_used="tier2",
                confidence=route.confidence,
                gate_action=route.gate_action,
                router_ms=route.latency_ms,
                total_ms=total_ms,
                badge_text=f"Tier 2 · Chat · {total_ms / 1000:.2f} s",
            )

        # Everything else (including silent <0.88 Tier 1 escalations) goes to Tier 2 Tool Agent
        return self._run_tier2_agent(
            cleaned=cleaned,
            intent=route.intent,
            confidence=route.confidence,
            gate_action="escalate" if route.tier == "tier1" else route.gate_action,
            router_ms=route.latency_ms,
            t_start=t_start,
            target_hwnd=target_hwnd,
        )

    def confirm_pending(
        self,
        pending_id: str,
        edited_after_text: str | None = None,
        override_payload: dict | None = None,
    ) -> EngineResponse:
        """Execute a staged confirmation action."""
        t_start = time.perf_counter()
        pending = self._pending.pop(pending_id, None)
        if pending is None:
            return EngineResponse(
                reply="That pending action is no longer active.",
                spoken_summary="",
                intent="GENERAL_CHAT",
                tier_used="tier1",
                confidence=1.0,
                gate_action="direct",
                router_ms=0.0,
                total_ms=0.0,
                badge_text="Ready",
            )

        router_ms = float(pending.payload.get("router_ms", 0.0))
        if pending.kind == "compress":
            opts = override_payload or {}
            selected_src = str(opts.get("source_path") or pending.payload.get("source_path") or "").strip()
            engine_choice = str(opts.get("engine") or "").strip()
            fmt = str(opts.get("format") or "bay").strip()
            dry_run = bool(pending.payload.get("dry_run", False))

            if not selected_src:
                total_ms = (time.perf_counter() - t_start) * 1000.0
                return EngineResponse(
                    reply="No file or folder was selected for compression.",
                    spoken_summary="No file or folder was selected.",
                    intent=pending.intent,
                    tier_used="tier1",
                    confidence=pending.confidence,
                    gate_action="direct",
                    router_ms=router_ms,
                    total_ms=total_ms,
                    badge_text="Compress · Cancelled",
                )

            if engine_choice in {"bayzip_gui", "bayzip_quick"}:
                reply = execute_bayzip_compression(
                    Path(selected_src),
                    mode=engine_choice,
                    fmt=fmt,
                    dry_run=dry_run,
                )
                log_activity("bayzip_compress", Path(selected_src).name, f"{engine_choice}:{fmt}", db_path=self.memory_db_path)
                total_ms = (time.perf_counter() - t_start) * 1000.0
                return EngineResponse(
                    reply=reply,
                    spoken_summary=_spoken_excerpt(reply),
                    intent=pending.intent,
                    tier_used="tier1",
                    confidence=pending.confidence,
                    gate_action="direct",
                    router_ms=router_ms,
                    total_ms=total_ms,
                    badge_text=f"BayZip · {total_ms:.0f} ms",
                )

            archive_raw = str(pending.payload.get("archive_path") or "").strip()
            if not archive_raw or str(pending.payload.get("source_path") or "") != selected_src:
                re_plan = plan_compression_for_path(Path(selected_src))
                if not re_plan.get("ok"):
                    err = str(re_plan.get("error") or "Invalid path selected.")
                    total_ms = (time.perf_counter() - t_start) * 1000.0
                    return EngineResponse(
                        reply=err,
                        spoken_summary=_spoken_excerpt(err),
                        intent=pending.intent,
                        tier_used="tier1",
                        confidence=pending.confidence,
                        gate_action="direct",
                        router_ms=router_ms,
                        total_ms=total_ms,
                        badge_text="Compress · Error",
                    )
                archive_raw = str(re_plan["archive_path"])

            reply = execute_compression(Path(selected_src), Path(archive_raw))
            if engine_choice == "windows_zip":
                reply += " (Tip: Try BayZip next time for faster `.bay` / `.7z` / `.zip` compression!)"
            log_activity("compress", Path(archive_raw).name, "", db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary="Your zip archive has been created.",
                intent=pending.intent,
                tier_used="tier1",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Tier 1 · Confirmed · {total_ms:.1f} ms",
            )

        if pending.kind == "word_edit":
            reply = apply_word_edit(
                pending.payload,
                revised_text=edited_after_text,
                backups_dir=self.backups_dir,
            )
            final_text = edited_after_text if edited_after_text is not None else pending.after_text
            infer_word_style_preference(
                instruction=pending.payload.get("instruction") or pending.payload.get("original_text", ""),
                before_text=pending.before_text,
                after_text=final_text,
                db_path=self.memory_db_path,
            )
            doc_stem = Path(pending.payload.get("doc_name", "Word")).stem or "Word"
            log_activity("word_edit", pending.payload.get("doc_name", "Word"), "", db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=f"Your Word document {doc_stem} has been updated, and an undo backup was saved.",
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Tier 2 · Applied · {total_ms:.0f} ms",
            )

        if pending.kind == "word_create":
            reply = execute_word_create(
                pending.payload,
                edited_content=edited_after_text,
                open_after=True,
            )
            doc_stem = Path(pending.target_path).stem or "document"
            log_activity("word_create", Path(pending.target_path).name, "", db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=f"Created and opened {doc_stem}.",
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Agent · Created · {total_ms:.0f} ms",
            )

        if pending.kind in {"notepad_write", "notepad_edit"}:
            dry_run = bool(pending.payload.get("dry_run", False))
            reply = execute_notepad_action(
                pending.payload,
                edited_text=edited_after_text,
                backups_dir=self.backups_dir,
                open_after=True,
                dry_run=dry_run,
            )
            log_activity(pending.kind, Path(pending.target_path).name or "Notepad", "", db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Notepad · Applied ({total_ms:.0f} ms)",
            )

        if pending.kind == "close_tab":
            dry_run = bool(pending.payload.get("dry_run", False))
            reply = execute_close_browser_tab(pending.payload, dry_run=dry_run)
            log_activity("close_tab", str(pending.payload.get("tab_title", "tab"))[:80], "", db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Tab · Closed · {total_ms:.0f} ms",
            )

        if pending.kind == "close_app":
            reply = execute_close_app(pending.payload)
            proc_clean = str(pending.payload.get("process", "application")).replace(".exe", "")
            log_activity("close_app", pending.payload.get("process", "app"), "", db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=f"Closed {proc_clean}.",
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"Agent · Closed · {total_ms:.0f} ms",
            )

        if pending.kind == "win_cmd":
            dry_run = bool(pending.payload.get("dry_run", False))
            reply = execute_windows_command(
                pending.payload,
                edited_command=edited_after_text,
                dry_run=dry_run,
            )
            executed_cmd = (edited_after_text or pending.payload.get("command", "")).strip()
            log_activity("win_cmd", executed_cmd[:80], pending.target_path, db_path=self.memory_db_path)
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"CMD · {total_ms:.0f} ms",
            )

        if pending.kind == "vmware_cmd":
            cmd = pending.payload.get("command", "")
            res = execute_vmware_ssh_command(
                command=cmd,
                host_ip=pending.payload.get("host_ip", ""),
                vmx_path=pending.payload.get("vmx_path", ""),
            )
            if res.get("ok"):
                log_activity("vmware_ssh", cmd[:80], res.get("host_ip", ""), db_path=self.memory_db_path)
                out_part = res.get("stdout") or "(no output)"
                reply = f"VMware Linux (`{res.get('host_ip')}`) exit {res.get('exit_code')}:\n{out_part}"
            else:
                reply = res.get("error") or res.get("stderr") or "VMware SSH command failed."
            total_ms = (time.perf_counter() - t_start) * 1000.0
            return EngineResponse(
                reply=reply,
                spoken_summary=_spoken_excerpt(reply),
                intent=pending.intent,
                tier_used="tier2",
                confidence=pending.confidence,
                gate_action="direct",
                router_ms=router_ms,
                total_ms=total_ms,
                badge_text=f"VMware · {total_ms / 1000:.2f} s",
            )

        total_ms = (time.perf_counter() - t_start) * 1000.0
        return EngineResponse(
            reply="Confirmed.",
            spoken_summary="Confirmed.",
            intent=pending.intent,
            tier_used="tier1",
            confidence=pending.confidence,
            gate_action="direct",
            router_ms=router_ms,
            total_ms=total_ms,
            badge_text="Confirmed",
        )

    def cancel_pending(
        self, pending_id: str, escalate_to_tier2: bool = False
    ) -> EngineResponse:
        """Cancel a staged action and log feedback."""
        t_start = time.perf_counter()
        pending = self._pending.pop(pending_id, None)
        if pending is None:
            return EngineResponse(
                reply="Cancelled.",
                spoken_summary="",
                intent="GENERAL_CHAT",
                tier_used="tier1",
                confidence=1.0,
                gate_action="direct",
                router_ms=0.0,
                total_ms=0.0,
                badge_text="Ready",
            )

        original_text = pending.payload.get("original_text", pending.summary)
        self._log_feedback(
            event="escalated" if escalate_to_tier2 else "cancelled",
            text=original_text,
            intent=pending.intent,
            confidence=pending.confidence,
        )

        if escalate_to_tier2:
            return self._run_tier2_agent(
                cleaned=original_text,
                intent="GENERAL_CHAT",
                confidence=pending.confidence,
                gate_action="escalate",
                router_ms=float(pending.payload.get("router_ms", 0.0)),
                t_start=t_start,
                target_hwnd=None,
            )

        return EngineResponse(
            reply="Cancelled — no files or settings were modified.",
            spoken_summary="Cancelled.",
            intent=pending.intent,
            tier_used="tier1",
            confidence=pending.confidence,
            gate_action="confirm",
            router_ms=float(pending.payload.get("router_ms", 0.0)),
            total_ms=(time.perf_counter() - t_start) * 1000.0,
            badge_text="Cancelled",
        )
