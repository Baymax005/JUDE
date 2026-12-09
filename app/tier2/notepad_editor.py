from __future__ import annotations

import ctypes
from datetime import datetime
import re
import subprocess
import time
from pathlib import Path

import win32clipboard
import win32con
import win32gui

from app.config import BACKUPS_DIR, MEMORY_DB_PATH
from app.tier1.actions import (
    _INPUT,
    _INPUT_UNION,
    _KEYBDINPUT,
    _focus_hwnd_force,
    list_open_windows,
)
from app.tier1.memory import list_memories
from app.tier2.ollama_client import OllamaClient
from app.tier2.screen_reader import capture_window_context

_NOTEPAD_PROCESSES = {"notepad.exe", "notepad++.exe"}
_GENERATIVE_CUE_RE = re.compile(
    r"^(?:"
    r"(?:some|a\s+few|\d+)\s+(?:words|lines|sentences|paragraphs|points|facts|bullets|things)\s+(?:on|about|for)\b"
    r"|(?:something|anything|info|information|details|facts|notes)\s+(?:on|about|regarding)\b"
    r"|(?:an?\s+)?(?:(?:short|brief|quick|small|long|\d+[-\s]?(?:word|line|sentence|paragraph|point|bullet)s?)\s+)*(?:note|essay|poem|list|paragraph|summary|letter|story|email|outline|report|bio|description|intro(?:duction)?)\s+(?:on|about|for|of)\b"
    r"|an?\s+(?:essay|poem|list|paragraph|summary|letter|story|email|outline|report)\b"
    r"|code\s+for\b|steps\s+(?:to|for)\b|about\s+\w"
    r")",
    flags=re.IGNORECASE,
)
_MEMORY_VALUE_QUERY_RE = re.compile(
    r"\b(?:my\s+(?:name|roll(?:\s+number)?|enroll\w*|email|id|phone|number|address|details|info)|the\s+name|that\s+name)\b",
    flags=re.IGNORECASE,
)
_CLARIFY_ONLY_RE = re.compile(
    r"^(?:(?:no|nope|not\s+memory|i\s+mean|i\s+meant|put\s+it|write\s+it|add\s+it)\s+)*"
    r"(?:in|into|inside|on)\s+(?:my\s+|the\s+|that\s+)?(?:notepad(?:\+\+)?|notebook)[.?!]*$",
    flags=re.IGNORECASE,
)


def is_notepad_hwnd(hwnd: int | None) -> bool:
    """Return True if hwnd corresponds to a visible Notepad or Notepad++ window."""
    if not hwnd:
        return False
    for w in list_open_windows():
        if int(w.get("hwnd") or 0) == int(hwnd):
            return (w.get("process") or "").lower() in _NOTEPAD_PROCESSES
    return False


def find_open_notepad_window(target_hwnd: int | None = None) -> dict | None:
    """Return an open Notepad/Notepad++ window dict, preferring target_hwnd if it matches."""
    windows = list_open_windows()
    if target_hwnd:
        for w in windows:
            if int(w.get("hwnd") or 0) == int(target_hwnd) and (w.get("process") or "").lower() in _NOTEPAD_PROCESSES:
                return w
    for w in windows:
        if (w.get("process") or "").lower() in _NOTEPAD_PROCESSES:
            return w
    return None


def read_open_notepad_text(hwnd: int, max_chars: int = 4000) -> str:
    """Extract visible text from an open Notepad window via screen_reader UIA/TextPattern."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return ""
    ctx = capture_window_context(target_hwnd=hwnd, max_chars=max_chars)
    return (ctx.get("text") or "").strip()


def _resolve_unique_txt_path(title: str = "JUDE_Note", save_path: str = "") -> Path:
    """Compute a non-colliding .txt output path inside save_path or Documents."""
    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", (title or "JUDE_Note").strip()).strip("_") or "JUDE_Note"
    if save_path.strip():
        cand = Path(save_path.strip())
        if cand.suffix.lower() != ".txt":
            cand = cand / f"{slug}.txt"
    else:
        docs_dir = Path.home() / "Documents"
        docs_dir.mkdir(parents=True, exist_ok=True)
        cand = docs_dir / f"{slug}.txt"

    cand.parent.mkdir(parents=True, exist_ok=True)
    if not cand.exists():
        return cand

    stem = cand.stem
    for idx in range(1, 100):
        nxt = cand.with_name(f"{stem}_{idx}.txt")
        if not nxt.exists():
            return nxt
    return cand.with_name(f"{stem}_{datetime.now().strftime('%H%M%S')}.txt")


def _create_notepad_backup(
    window_title: str,
    before_text: str,
    backups_dir: Path = BACKUPS_DIR,
) -> Path:
    """Write a lightweight text-only undo snapshot before replacing Notepad text."""
    backups_dir = Path(backups_dir)
    backups_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    clean_stem = re.sub(r"[^A-Za-z0-9_-]+", "_", (window_title or "notepad").strip()).strip("_") or "notepad"
    undo_path = backups_dir / f"{clean_stem[:40]}_{stamp}.undo.txt"
    header = f"Window: {window_title}\nTimestamp: {stamp}\n---\n"
    undo_path.write_text(header + before_text, encoding="utf-8")
    return undo_path


def _extract_title_and_payload(instruction: str) -> tuple[str, str]:
    """Extract optional file title and content payload from a Notepad write instruction."""
    raw = " ".join((instruction or "").strip().split())
    raw = re.sub(r"\bnotebook\b", "notepad", raw, flags=re.IGNORECASE)
    title = "JUDE_Note"
    name_m = re.search(
        r"\b(?:called|named)\s+[\"']?([A-Za-z0-9 _-]{2,40})[\"']?(?=\s+(?:and|with|saying|to)\b|[.?!]*$)",
        raw,
        flags=re.IGNORECASE,
    )
    if name_m:
        title = name_m.group(1).strip()

    payload_m = re.search(
        r"\b(?:write|type|add|put|append|insert|saying)\s+(?:that\s+)?(.+?)(?:\s+(?:in|into|to|on)\s+(?:my\s+|the\s+|that\s+|this\s+)?(?:notepad(?:\+\+)?|text\s+file|note\s+file|here|there))?[.?!\\]*$",
        raw,
        flags=re.IGNORECASE,
    )
    if payload_m:
        candidate = payload_m.group(1).strip()
        candidate = re.sub(
            r"\s+(?:in|into|to|on)\s+(?:my\s+|the\s+|that\s+|this\s+)?(?:notepad(?:\+\+)?|text\s+file|note\s+file|here|there)$",
            "",
            candidate,
            flags=re.IGNORECASE,
        ).strip()
        candidate = re.sub(r"\s+(?:in\s+here|in\s+there|here|there)$", "", candidate, flags=re.IGNORECASE).strip()
        candidate = re.sub(r"^(?:this|the\s+following)\s*[:,-]?\s*", "", candidate, flags=re.IGNORECASE).strip()
        if candidate:
            return title, candidate.strip("\"'")

    about_m = re.search(
        r"\b(?:create|make|new)\s+(?:a\s+|an\s+)?(?:notepad(?:\s+file)?|text\s+file|note(?:\s+file)?)\s+(?:about|for|on)\s+(.+?)[.?!]*$",
        raw,
        flags=re.IGNORECASE,
    )
    if about_m:
        topic = about_m.group(1).strip()
        return title, f"a note about {topic}"

    return title, raw


def _resolve_memory_payload(
    payload: str,
    instruction: str,
    ollama: OllamaClient,
    memory_db_path: Path,
) -> str | None:
    """Resolve references like 'my name' or 'the name' from saved SQLite memories."""
    combined = f"{payload} {instruction}"
    if not _MEMORY_VALUE_QUERY_RE.search(combined):
        return None
    saved = list_memories(db_path=memory_db_path, limit=20)
    if not saved:
        return None

    low_comb = combined.lower()
    if "name" in low_comb and not any(
        k in low_comb for k in ("roll", "enroll", "email", "phone", "address", "details", "info")
    ):
        for item in saved:
            fact = str(item.get("fact_text") or "").strip()
            m = re.search(
                r"\b(?:my\s+)?name\s*(?:is|=|:)\s*([^\n.,;]+)",
                fact,
                flags=re.IGNORECASE,
            )
            if m:
                val = m.group(1).strip().strip("\"'")
                if val:
                    return val

    facts_block = "\n".join(f"- {m['fact_text']}" for m in saved)
    prompt = (
        f"User request: {instruction}\n"
        f"Target value to insert into Notepad: {payload}\n\n"
        f"Saved user memories:\n{facts_block}\n\n"
        "Return ONLY the exact plain-text value to type into Notepad (for example, just the name or ID), with no extra sentences or quotes."
    )
    ans = ollama.chat(prompt, temperature=0.1, max_tokens=160, use_history=False).strip()
    if ans and not ans.startswith("Local Tier 2"):
        return ans.strip("\"'")
    return None


def prepare_notepad_write(
    instruction: str,
    ollama: OllamaClient,
    target_hwnd: int | None = None,
    force_edit: bool = False,
    save_path: str = "",
    memory_db_path: Path = MEMORY_DB_PATH,
    fallback_instruction: str = "",
) -> dict:
    """Prepare a Notepad edit or write/create action for user confirmation without modifying anything yet."""
    if force_edit:
        open_np = find_open_notepad_window(target_hwnd=target_hwnd)
        if open_np is None:
            return {
                "ok": False,
                "error": "Notepad is not currently open. Open Notepad first, or ask me to create a new Notepad file.",
            }
        hwnd = int(open_np["hwnd"])
        title = str(open_np.get("title") or "Notepad")
        before_text = read_open_notepad_text(hwnd)
        if not before_text:
            return {
                "ok": False,
                "error": "No readable text was found inside the open Notepad window.",
            }
        prompt = (
            f"Editing instruction: {instruction}\n\n"
            f"Original Notepad text:\n{before_text}\n\n"
            "Return ONLY the revised plain text with no commentary, quotes, or markdown headings."
        )
        after_text = ollama.chat(prompt, temperature=0.25, max_tokens=400, use_history=False).strip()
        if not after_text or after_text.startswith("Local Tier 2"):
            return {
                "ok": False,
                "error": after_text or "Could not draft a revision for Notepad.",
            }
        return {
            "ok": True,
            "mode": "edit_live",
            "hwnd": hwnd,
            "window_title": title,
            "title": title,
            "before_text": before_text,
            "after_text": after_text,
            "target_path": title,
        }

    effective_instruction = instruction
    if _CLARIFY_ONLY_RE.match(" ".join((instruction or "").strip().split())) and fallback_instruction.strip():
        effective_instruction = fallback_instruction

    title, payload = _extract_title_and_payload(effective_instruction)
    resolved_mem = _resolve_memory_payload(payload, effective_instruction, ollama, memory_db_path)
    if resolved_mem:
        content = resolved_mem
    elif _GENERATIVE_CUE_RE.match(payload):
        prompt = (
            f"Write {payload} for a plain-text Notepad file.\n"
            "Return ONLY the plain text content with no markdown code fences or commentary."
        )
        generated = ollama.chat(prompt, temperature=0.3, max_tokens=400, use_history=False).strip()
        content = generated if generated and not generated.startswith("Local Tier 2") else payload
    else:
        content = payload

    low = (effective_instruction or "").lower()
    explicit_new_file = bool(
        re.search(r"\b(?:create|make|new|save)\b.*\b(?:file|note|txt)\b", low)
        or re.search(r"\b(?:text|txt)\s+file\b", low)
    )
    open_np = find_open_notepad_window(target_hwnd=target_hwnd)

    if explicit_new_file or open_np is None or save_path.strip():
        target = _resolve_unique_txt_path(title, save_path=save_path)
        return {
            "ok": True,
            "mode": "create_file",
            "title": title,
            "before_text": "",
            "after_text": content,
            "target_path": str(target),
        }

    return {
        "ok": True,
        "mode": "type_live",
        "hwnd": int(open_np["hwnd"]),
        "window_title": str(open_np.get("title") or "Notepad"),
        "title": title,
        "before_text": "",
        "after_text": content,
        "target_path": str(open_np.get("title") or "Notepad"),
        "save_path": save_path,
    }


def _send_ctrl_combo(vk_key: int) -> bool:
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    VK_CONTROL = 0x11
    inputs = [
        _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(VK_CONTROL, 0, 0, 0, 0))),
        _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk_key, 0, 0, 0, 0))),
        _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(vk_key, 0, KEYEVENTF_KEYUP, 0, 0))),
        _INPUT(type=INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0, 0))),
    ]
    arr = (_INPUT * len(inputs))(*inputs)
    sent = ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))
    return sent == len(inputs)


def _paste_into_window(hwnd: int, text: str, replace_all: bool = False) -> tuple[bool, str]:
    """Focus target Notepad window and paste Unicode text via clipboard + Ctrl+V, preserving clipboard."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False, "The target Notepad window is no longer open."

    title = win32gui.GetWindowText(hwnd).strip() or "Notepad"
    prev_clip: str | None = None
    try:
        win32clipboard.OpenClipboard()
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                prev_clip = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()
    except Exception:
        prev_clip = None

    try:
        _focus_hwnd_force(hwnd)
        time.sleep(0.15)

        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        finally:
            win32clipboard.CloseClipboard()

        if replace_all:
            _send_ctrl_combo(0x41)  # Ctrl+A
            time.sleep(0.05)
        ok_paste = _send_ctrl_combo(0x56)  # Ctrl+V
        time.sleep(0.12)
        if not ok_paste:
            return False, f"Could not send paste shortcut to `{title}`."
        return True, f"Pasted text into `{title}`."
    except Exception as exc:
        return False, f"Failed to write into `{title}`: {exc}"
    finally:
        if prev_clip is not None:
            try:
                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, prev_clip)
                finally:
                    win32clipboard.CloseClipboard()
            except Exception:
                pass


def execute_notepad_action(
    payload: dict,
    edited_text: str | None = None,
    backups_dir: Path = BACKUPS_DIR,
    open_after: bool = True,
    dry_run: bool = False,
) -> str:
    """Execute the confirmed Notepad create, live-type, or live-edit action."""
    final_text = (edited_text if edited_text is not None else payload.get("after_text", "")).strip()
    if not final_text:
        return "Cancelled Notepad action because the text was empty."

    mode = str(payload.get("mode") or "create_file")
    if mode == "create_file":
        target = Path(payload.get("target_path") or _resolve_unique_txt_path(str(payload.get("title") or "JUDE_Note")))
        if target.exists():
            target = _resolve_unique_txt_path(str(payload.get("title") or target.stem), str(target.parent))
        if dry_run:
            return f"[Dry-run] Would create Notepad file `{target}`."
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(final_text, encoding="utf-8")
        if open_after:
            try:
                subprocess.Popen(["notepad.exe", str(target)], shell=False)
            except OSError:
                pass
        return f"Created Notepad file `{target.name}` at `{target}`."

    if mode == "edit_live":
        title = str(payload.get("window_title") or "Notepad")
        backup_path = _create_notepad_backup(
            window_title=title,
            before_text=str(payload.get("before_text") or ""),
            backups_dir=backups_dir,
        )
        if dry_run:
            return f"[Dry-run] Would update `{title}` (backup `{backup_path.name}`)."
        hwnd = int(payload.get("hwnd") or 0)
        ok, msg = _paste_into_window(hwnd, final_text, replace_all=True)
        if ok:
            return f"Updated Notepad (`{title}`) cleanly. Undo snapshot saved to `{backup_path.name}`."
        return f"Undo snapshot saved to `{backup_path.name}`, but updating `{title}` failed: {msg}"

    # mode == "type_live"
    hwnd = int(payload.get("hwnd") or 0)
    title = str(payload.get("window_title") or "Notepad")
    if dry_run:
        return f"[Dry-run] Would write into `{title}`."
    if hwnd and win32gui.IsWindow(hwnd):
        ok, msg = _paste_into_window(hwnd, final_text, replace_all=False)
        if ok:
            return f"Wrote text into `{title}`."
        return msg

    fallback_raw = str(payload.get("fallback_path") or "").strip()
    fallback = (
        Path(fallback_raw)
        if fallback_raw
        else _resolve_unique_txt_path(
            str(payload.get("title") or "JUDE_Note"),
            save_path=str(payload.get("save_path") or ""),
        )
    )
    fallback.parent.mkdir(parents=True, exist_ok=True)
    fallback.write_text(final_text, encoding="utf-8")
    if open_after:
        try:
            subprocess.Popen(["notepad.exe", str(fallback)], shell=False)
        except OSError:
            pass
    return f"Created Notepad file `{fallback.name}` at `{fallback}`."
