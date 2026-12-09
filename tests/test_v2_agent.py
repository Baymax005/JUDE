from __future__ import annotations

import os
import shutil
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

os.environ["QT_QPA_PLATFORM"] = "offscreen"
os.environ["JUDE_HEADLESS_TEST"] = "1"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import CACHE_DIR, assert_no_c_drive_leakage, configure_d_drive_env


def _make_temp_dir(name: str) -> Path:
    d = CACHE_DIR / "tmp" / f"test_v2_{name}_{uuid.uuid4().hex[:8]}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def test_no_nagging_intent_confirm_and_agent_routing() -> None:
    from app.engine import JudeEngine

    tmp = _make_temp_dir("silent_gate")
    try:
        class _StubOllama:
            def clear_history(self) -> None:
                pass

            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def ensure_server_running(self) -> bool:
                return True

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=600):
                return {
                    "ok": True,
                    "message": {
                        "role": "assistant",
                        "content": "I am J.U.D.E., your local-first personal desktop AI agent.",
                    },
                    "error": "",
                }

        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
            ollama=_StubOllama(),
        )
        # Previously triggered "Confirm RECALL_MEMORY (67%)" modal!
        res = engine.process("What is your name and what is the purpose of you?")
        assert res.tier_used == "tier2", f"Expected silent Tier 2 escalation, got: {res}"
        assert res.pending is None, f"Unexpected confirm popup: {res.pending}"
        assert "J.U.D.E." in res.reply
        print("[OK] Silent Tier 1 -> Tier 2 escalation (zero nagging popups) passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_habits_preferences_and_memory_dialog() -> None:
    from PySide6.QtWidgets import QApplication

    from app.tier1.memory import (
        build_user_profile_context,
        clear_activity_log,
        clear_all_preferences,
        delete_preference_by_id,
        get_frequent_activities,
        infer_word_style_preference,
        list_preferences,
        log_activity,
        set_preference,
    )
    from app.ui.memory_dialog import MemoryManagerDialog

    tmp = _make_temp_dir("habits")
    try:
        db = tmp / "memory.db"
        log_activity("open_terminal", r"X:\Projects\Demo", "Terminal", db_path=db)
        log_activity("open_terminal", r"X:\Projects\Demo", "Terminal", db_path=db)
        log_activity("open_target", "WhatsApp", "Opened WhatsApp", db_path=db)

        freq = get_frequent_activities(db_path=db, limit=5)
        assert freq and freq[0]["target"] == r"X:\Projects\Demo" and freq[0]["count"] == 2, freq

        inferred = infer_word_style_preference(
            "Make this paragraph formal and concise",
            "Long draft text " * 10,
            "Short formal version.",
            db_path=db,
        )
        assert inferred == "concise, formal", inferred
        set_preference("default_browser", "Chrome", source="explicit", db_path=db)

        profile = build_user_profile_context(db_path=db)
        assert "word_edit_style=concise, formal" in profile and r"X:\Projects\Demo" in profile, profile

        app = QApplication.instance() or QApplication([])
        dlg = MemoryManagerDialog(db)
        assert dlg.tabs.count() == 2
        assert dlg.pref_list_widget.count() == 2
        assert dlg.habit_list_widget.count() == 2
        dlg.close()
        app.processEvents()

        prefs = list_preferences(db_path=db)
        assert delete_preference_by_id(prefs[0]["id"], db_path=db)
        assert clear_all_preferences(db_path=db) == 1
        assert clear_activity_log(db_path=db) == 3
        print("[OK] Habit/preference learning & 2-tab MemoryManagerDialog passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_word_create_and_safety() -> None:
    from docx import Document
    from PySide6.QtWidgets import QApplication

    from app.engine import PendingConfirmation
    from app.tier2.word_editor import execute_word_create, prepare_word_create
    from app.ui.confirm_dialog import ConfirmationDialog

    tmp = _make_temp_dir("docx_create")
    try:
        prep = prepare_word_create(
            title="Project Executive Summary",
            content="First paragraph overview.\n\nSecond paragraph goals.",
            save_path=str(tmp),
        )
        assert prep["ok"], prep
        target = Path(prep["target_path"])
        assert target.parent == tmp and target.suffix == ".docx"

        # UI confirmation dialog supports word_create
        app = QApplication.instance() or QApplication([])
        pending = PendingConfirmation(
            id="wc1",
            kind="word_create",
            title="Confirm New Word Document",
            summary="Review content before creating .docx.",
            intent="CREATE_DOCUMENT",
            confidence=1.0,
            target_path=str(target),
            after_text=prep["content"],
            payload=prep,
        )
        dlg = ConfirmationDialog(pending)
        assert dlg.edited_after_text() == prep["content"]
        dlg.close()
        app.processEvents()

        msg = execute_word_create(prep, edited_content="Edited summary paragraph.", open_after=False)
        assert target.exists() and "Created Word document" in msg, msg

        parsed = Document(str(target))
        full_text = "\n".join(p.text for p in parsed.paragraphs)
        assert "Project Executive Summary" in full_text and "Edited summary paragraph." in full_text

        # Second creation with same title must NOT overwrite the first file
        prep2 = prepare_word_create("Project Executive Summary", "Another draft.", save_path=str(tmp))
        assert Path(prep2["target_path"]) != target, "Must auto-increment filename instead of overwriting!"
        print("[OK] Safe Word .docx creation + non-overwrite protection passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_screen_reader_cap_password_mask_and_vmware_ocr() -> None:
    from app.tier2 import screen_reader

    # Verify UI control inspection <= 50 cap and password masking
    class _FakeCtrl:
        def __init__(self, ctype: str, name: str, val: str, is_pw: bool = False):
            self.ControlTypeName = ctype
            self.Name = name
            self.AutomationId = name.lower()
            self.IsOffscreen = False
            self.IsEnabled = True
            self.IsPassword = is_pw
            self._val = val

        def GetValuePattern(self):
            class _VP:
                def __init__(self, v: str):
                    self.Value = v

            return _VP(self._val)

        def GetChildren(self):
            return []

    class _FakeRoot(_FakeCtrl):
        def __init__(self, children):
            super().__init__("WindowControl", "Fake App", "")
            self._children = children

        def GetChildren(self):
            return self._children

    fake_children = [_FakeCtrl("EditControl", "Password", "SuperSecret123!", is_pw=True)]
    for i in range(80):
        fake_children.append(_FakeCtrl("ButtonControl", f"Button {i}", ""))

    with (
        patch.object(screen_reader.win32gui, "IsWindow", return_value=True),
        patch.object(screen_reader.win32gui, "GetWindowText", return_value="Login App"),
        patch.object(screen_reader, "_get_process_name", return_value="notepad.exe"),
        patch.object(screen_reader.auto, "ControlFromHandle", return_value=_FakeRoot(fake_children)),
    ):
        ui_info = screen_reader.inspect_ui_elements(target_hwnd=12345, max_controls=100)
        assert ui_info["ok"] and len(ui_info["controls"]) <= 50, len(ui_info["controls"])
        pw_ctrl = ui_info["controls"][0]
        assert pw_ctrl["is_password"] is True
        assert pw_ctrl["value"] == "[REDACTED PASSWORD]"
        assert "SuperSecret123!" not in str(ui_info)

    # Verify vmware.exe bypasses UIA and triggers native Windows OCR
    with (
        patch.object(screen_reader.win32gui, "IsWindow", return_value=True),
        patch.object(screen_reader.win32gui, "GetWindowText", return_value="Ubuntu - VMware Workstation"),
        patch.object(screen_reader.win32gui, "GetClassName", return_value="VMUIFrame"),
        patch.object(screen_reader.win32gui, "GetWindowRect", return_value=(0, 0, 800, 600)),
        patch.object(screen_reader, "_get_process_name", return_value="vmware.exe"),
        patch.object(screen_reader, "ocr_image_windows", return_value="ubuntu@vm:~$ ls -la\nerror: port busy"),
        patch.object(screen_reader.auto, "ControlFromHandle", side_effect=AssertionError("Must NOT call UIA for vmware.exe!")),
    ):
        ctx = screen_reader.capture_window_context(target_hwnd=99999)
        assert ctx["ok"] and ctx["source"] == "vmware_ocr", ctx
        assert "error: port busy" in ctx["text"]
    print("[OK] Screen reader <=50 control cap, password masking, and VMware OCR bypass passed")


def test_vmware_linux_bridge_and_confirmation_gate() -> None:
    from app.engine import JudeEngine
    from app.tools.vmware_linux_tool import (
        execute_vmware_ssh_command,
        is_modifying_linux_command,
        vmware_list_vms,
    )

    assert not is_modifying_linux_command("ls -la /var/log")[0]
    assert not is_modifying_linux_command("df -h && free -m")[0]
    assert is_modifying_linux_command("sudo apt update")[0]
    assert is_modifying_linux_command("rm -rf /tmp/old_logs")[0]
    assert is_modifying_linux_command("echo test > /tmp/out.txt")[0]

    # Mocked vmrun output
    class _FakeProc:
        def __init__(self, returncode: int, stdout: str, stderr: str = ""):
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_subproc(cmd, **_kwargs):
        if cmd[1] == "list":
            return _FakeProc(0, "Total running VMs: 1\nD:\\VMs\\Ubuntu\\Ubuntu.vmx\n")
        return _FakeProc(0, "192.168.120.132\n")

    with (
        patch("app.tools.vmware_linux_tool.find_vmrun_exe", return_value=Path(r"C:\VMware\vmrun.exe")),
        patch("app.tools.vmware_linux_tool.subprocess.run", side_effect=_fake_subproc),
    ):
        vms = vmware_list_vms()
        assert vms["ok"] and vms["vms"][0]["ip"] == "192.168.120.132", vms

    # Mocked paramiko key-based SSH execution
    class _FakeChan:
        def recv_exit_status(self) -> int:
            return 0

    class _FakeStream:
        def __init__(self, data: bytes):
            self._data = data
            self.channel = _FakeChan()

        def read(self) -> bytes:
            return self._data

    class _FakeSSH:
        def set_missing_host_key_policy(self, _policy) -> None:
            pass

        def connect(self, **kwargs) -> None:
            assert "password" not in kwargs or kwargs["password"] is None
            assert kwargs["hostname"] == "192.168.120.132"

        def exec_command(self, cmd: str, timeout: int = 20):
            return None, _FakeStream(b"Linux ubuntu 6.8.0"), _FakeStream(b"")

        def close(self) -> None:
            pass

    tmp = _make_temp_dir("vmware_gate")
    try:
        with patch("paramiko.SSHClient", return_value=_FakeSSH()):
            ssh_res = execute_vmware_ssh_command(
                "uname -a",
                host_ip="192.168.120.132",
                username="ubuntu",
            )
            assert ssh_res["ok"] and "Linux ubuntu" in ssh_res["stdout"], ssh_res

        # Verify sudo Linux command through JudeEngine stages PendingConfirmation instead of running immediately
        class _ToolOllama:
            def clear_history(self) -> None:
                pass

            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def ensure_server_running(self) -> bool:
                return True

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=600):
                return {
                    "ok": True,
                    "message": {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "function": {
                                    "name": "vmware_run_linux_cmd",
                                    "arguments": {
                                        "command": "sudo apt update",
                                        "host_ip": "192.168.120.132",
                                    },
                                }
                            }
                        ],
                    },
                    "error": "",
                }

        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
            ollama=_ToolOllama(),
        )
        res = engine.process("Run sudo apt update on my Ubuntu VMware VM")
        assert res.tier_used == "pending" and res.pending is not None, res
        assert res.pending.kind == "vmware_cmd"
        assert "sudo apt update" in res.pending.payload["command"]
        print("[OK] VMware Linux bridge & sudo confirmation gate passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_hud_two_row_layout_and_tts_markdown_strip() -> None:
    from PySide6.QtWidgets import QApplication

    from app.ui.floating_widget import JudeFloatingWindow
    from app.voice.tts import normalize_for_speech

    sample = (
        "# Heading\n**Bold** `inline_code`\n```python\nprint('hi')\n```\n"
        "- Bullet item one for J.U.D.E."
    )
    spoken = normalize_for_speech(sample)
    assert "#" not in spoken and "*" not in spoken and "`" not in spoken, spoken
    assert "Jude" in spoken and "placed the code" in spoken.lower(), spoken

    app = QApplication.instance() or QApplication([])
    win = JudeFloatingWindow()
    win.show()
    win.toggle_hud()
    app.processEvents()
    for btn in (win.memory_btn, win.clear_btn, win.wake_btn, win.hud_mic_btn, win.hud_mute_btn, win.close_btn):
        assert btn.width() >= btn.minimumSizeHint().width(), f"Clipped HUD button: {btn.text()}"
    win._quit_app()
    win.close()
    app.processEvents()
    print("[OK] 2-row unclipped HUD layout & natural speech markdown filter passed")


def test_real_chat_fixes_routing_explorer_and_speech() -> None:
    from app.engine import JudeEngine
    from app.tier1.actions import open_target, plan_close_app
    from app.tools.registry import select_tools_for_turn
    from app.voice.listener import normalize_wake_word
    from app.voice.tts import normalize_for_speech

    # 1. Wake-word 'Jude' must NOT open workspace root when user asks to open Chrome/Word/WhatsApp
    ok_c, msg_c = open_target("Jude, open Chrome for me.", dry_run=True)
    assert ok_c and "Google Chrome" in msg_c, (ok_c, msg_c)
    ok_w, msg_w = open_target("Jude, open Word", dry_run=True)
    assert ok_w and "Microsoft Word" in msg_w, (ok_w, msg_w)
    ok_wa, msg_wa = open_target("Open WhatsApp, Jude.", dry_run=True)
    assert ok_wa and "WhatsApp" in msg_wa, (ok_wa, msg_wa)

    # 2. Explorer folder windows (CabinetWClass) can be closed safely, Shell_TrayWnd stays protected
    fake_windows = [
        {"hwnd": 101, "title": "Taskbar", "process": "explorer.exe", "class_name": "Shell_TrayWnd", "pid": 400},
        {"hwnd": 202, "title": "Downloads", "process": "explorer.exe", "class_name": "CabinetWClass", "pid": 400},
        {"hwnd": 303, "title": "WhatsApp", "process": "WhatsApp.exe", "class_name": "ApplicationFrameWindow", "pid": 500},
    ]
    with patch("app.tier1.actions.list_open_windows", return_value=fake_windows):
        plan_fm = plan_close_app("file manager")
        assert plan_fm["ok"] and plan_fm["hwnd"] == 202, plan_fm
        plan_wa = plan_close_app("WhatsApp")
        assert plan_wa["ok"] and plan_wa["hwnd"] == 303, plan_wa

    with patch("app.tier1.actions.list_open_windows", return_value=[fake_windows[0]]):
        blocked_tray = plan_close_app("Taskbar")
        assert not blocked_tray["ok"] and "protected system process" in blocked_tray["error"], blocked_tray

    # 3. 'Open WhatsApp' + 'Close it' + 'Who made you?' + Word edit routing
    tmp = _make_temp_dir("chat_fixes")
    try:
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )
        who = engine.process("Jude, who made you?")
        assert who.tier_used == "tier1" and "J.U.D.E." in who.reply and "Alibaba" not in who.reply, who

        with patch("app.engine.open_target", return_value=(True, "Opened WhatsApp.")), patch(
            "app.tier1.actions.list_open_windows", return_value=fake_windows
        ):
            op = engine.process("Open WhatsApp, Jude.")
            assert op.tier_used == "tier1" and "WhatsApp" in op.reply, op
            cl = engine.process("Close it.")
            assert cl.tier_used == "pending" and cl.pending is not None and cl.pending.kind == "close_app", cl
            assert cl.pending.payload["hwnd"] == 303
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 4. Speech sanitization removes .undo.txt timestamps & backslashes
    spoken = normalize_for_speech("Updated `RnD DPG.docx` cleanly. Undo snapshot saved to `RnD DPG_20261126_013527.undo.txt`.")
    assert ".undo.txt" not in spoken and "20261126" not in spoken and ".docx" not in spoken, spoken
    assert "RnD DPG document" in spoken, spoken

    # 5. Whisper near-miss recovery + dynamic tool pruning
    assert normalize_wake_word("Jude, open Wordset for me.") == "Jude, open WhatsApp for me."
    core_names = {t["function"]["name"] for t in select_tools_for_turn("Open Chrome for me", "")}
    assert "vmware_run_linux_cmd" not in core_names and "create_word_doc" not in core_names, core_names
    word_names = {t["function"]["name"] for t in select_tools_for_turn("Read executive summary", "Open Word Doc: report.docx")}
    assert "read_open_word_doc" in word_names and "vmware_run_linux_cmd" not in word_names, word_names
    print("[OK] Real-world voice chat bug fixes & routing tests passed")


def test_step2_chrome_file_manager_terminal_minimize_and_colab_artifacts() -> None:
    import json
    from app.config import ROOT_DIR
    from app.engine import JudeEngine
    from app.tier1.actions import control_window, open_chrome, open_target, open_terminal
    from app.tools.registry import AGENT_TOOL_SCHEMAS

    # 1. File manager launches File Explorer cleanly
    ok_fm, msg_fm = open_target("Open File Manager", dry_run=True)
    assert ok_fm and "File Explorer" in msg_fm, (ok_fm, msg_fm)

    # 2. Chrome direct launch + profile matching from mock Local State (never redirects to Edge)
    tmp = _make_temp_dir("chrome_prof")
    try:
        local_state = tmp / "Local State"
        local_state.write_text(
            json.dumps(
                {
                    "profile": {
                        "info_cache": {
                            "Default": {"name": "Personal"},
                            "Profile 2": {"name": "Work"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        with patch("app.tier1.actions.find_chrome_exe", return_value=Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")):
            ok_ch, msg_ch = open_chrome(
                url="https://www.google.com/search?q=GitHub",
                profile="Work",
                dry_run=True,
                local_state_path=local_state,
            )
            assert ok_ch and "profile: Work" in msg_ch and "GitHub" in msg_ch, (ok_ch, msg_ch)

            ok_g, msg_g = open_chrome(profile="Guest", dry_run=True, local_state_path=local_state)
            assert ok_g and "profile: Guest" in msg_g, (ok_g, msg_g)

        # 3. Terminal non-existent path falls back safely to ROOT_DIR instead of looping
        ok_t, msg_t = open_terminal(r"C:\NonExistent\Fake\ISE", dry_run=True)
        assert ok_t and "default folder" in msg_t, (ok_t, msg_t)

        # 4. Window minimize + bare terminal deterministic routing in JudeEngine
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )
        with patch("app.engine.open_terminal", return_value=(True, "Opened terminal at default.")) as mock_term:
            res_t = engine.process("Open the terminal")
            assert res_t.tier_used == "tier1" and mock_term.called, res_t

        with patch("app.tier1.actions.win32gui.ShowWindow") as mock_sw, patch(
            "app.tier1.actions.win32gui.IsWindow", return_value=True
        ), patch("app.tier1.actions.win32gui.GetWindowText", return_value="Chrome"):
            ok_min, msg_min = control_window("minimize", target_hwnd=555)
            assert ok_min and "Minimized" in msg_min and mock_sw.called, (ok_min, msg_min)

        with patch("app.engine.control_window", return_value=(True, "Minimized `Chrome`.")) as mock_ctrl:
            res_m = engine.process("Can you minimize?", target_hwnd=555)
            assert res_m.tier_used == "tier1" and "Minimized" in res_m.reply and mock_ctrl.called, res_m
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 5. Locked 21 tool schemas + QLoRA JSONL datasets + Colab notebook structure validation
    assert len(AGENT_TOOL_SCHEMAS) == 21, len(AGENT_TOOL_SCHEMAS)
    schema_names = {s["function"]["name"] for s in AGENT_TOOL_SCHEMAS}
    colab_dir = ROOT_DIR / "colab"
    schemas_file = colab_dir / "jude_tool_schemas.json"
    train_jsonl = colab_dir / "jude_agent_dataset.jsonl"
    eval_jsonl = colab_dir / "jude_agent_eval.jsonl"
    nb_file = colab_dir / "train_tier2_jude_lora.ipynb"

    assert schemas_file.exists() and train_jsonl.exists() and eval_jsonl.exists() and nb_file.exists()
    assert train_jsonl.stat().st_size < 1.5 * 1024 * 1024, "Keep train JSONL compact (<1.5 MB)"
    train_rows = [json.loads(line) for line in train_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    eval_rows = [json.loads(line) for line in eval_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(train_rows) >= 500 and len(eval_rows) == 90, (len(train_rows), len(eval_rows))
    for r in train_rows + eval_rows:
        for tn in r.get("tool_names", []):
            assert tn in schema_names, f"Unknown tool name {tn}"
        if r.get("expected_tool"):
            assert r["expected_tool"] in schema_names
    nb_data = json.loads(nb_file.read_text(encoding="utf-8"))
    assert nb_data.get("nbformat") == 4 and len(nb_data.get("cells", [])) >= 8
    print("[OK] Chrome profiles, File Manager, Terminal fallback, Minimize, and QLoRA dataset/notebook passed")


def test_screen_grounding_lead_in_and_hallucination_guard() -> None:
    from app.engine import JudeEngine
    from app.tools.registry import run_agent_turn

    tmp = _make_temp_dir("screen_leadin")
    try:
        fake_windows = [
            {"hwnd": 701, "title": "Projects", "process": "explorer.exe", "class_name": "CabinetWClass", "pid": 444}
        ]
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )

        # 1. 'No, close my File Manager.' strips 'No, ' lead-in -> stages real close_app confirmation
        with patch("app.tier1.actions.list_open_windows", return_value=fake_windows):
            res_close = engine.process("No, close my File Manager.")
            assert res_close.tier_used == "pending" and res_close.pending is not None, res_close
            assert res_close.pending.kind == "close_app" and res_close.pending.payload["hwnd"] == 701, res_close.pending

        # 2. 'What is on my screen?' ALWAYS runs explain_screen(target_hwnd=...) instead of blind agent guessing
        with patch("app.engine.explain_screen", return_value="Active window is Projects in File Explorer.") as mock_es:
            res_scr = engine.process("What is on my screen?", target_hwnd=701)
            assert res_scr.tier_used == "tier2" and mock_es.called, res_scr
            assert mock_es.call_args.kwargs.get("target_hwnd") == 701
            assert "Projects" in res_scr.reply

        # 3. Unexecuted internal tool-name claim is caught when tools_used == []
        class _LyingOllama:
            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=600):
                return {
                    "ok": True,
                    "message": {
                        "role": "assistant",
                        "content": "I called window_control with action='minimize' for the active window.",
                    },
                    "error": "",
                }

        turn = run_agent_turn(
            user_text="Do something weird",
            ollama=_LyingOllama(),
            target_hwnd=701,
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
        )
        assert "window_control" not in turn["reply"] and "didn't run any action" in turn["reply"], turn
        print("[OK] Real screen capture, lead-in stripping, and fake-tool hallucination guard passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_dock_alignment_win_cmd_confirm_and_mic_quality() -> None:
    import numpy as np
    from PySide6.QtWidgets import QApplication

    from app.engine import JudeEngine
    from app.tier1.actions import execute_windows_command, plan_windows_command
    from app.tier2.ollama_client import JUDE_SYSTEM_PROMPT
    from app.ui.confirm_dialog import ConfirmationDialog
    from app.ui.floating_widget import JudeFloatingWindow
    from app.voice import listener as listener_mod

    # 1. Windows CMD safety + Smart Mode classification
    bad_plan = plan_windows_command("format C: /q")
    assert not bad_plan["ok"] and "Refusing" in bad_plan["error"], bad_plan
    ro_plan = plan_windows_command("ipconfig /all")
    assert ro_plan["ok"] and ro_plan["open_visible_cmd"] is False, ro_plan
    vis_plan = plan_windows_command("npm run dev")
    assert vis_plan["ok"] and vis_plan["open_visible_cmd"] is True, vis_plan

    # 2. Safe captured CMD execution + JudeEngine confirmation gate
    cap_out = execute_windows_command({"command": "echo JUDE_CMD_OK", "open_visible_cmd": False})
    assert "JUDE_CMD_OK" in cap_out, cap_out

    tmp = _make_temp_dir("dock_cmd_mic")
    try:
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )
        res = engine.process("Type ipconfig in my cmd")
        assert res.tier_used == "pending" and res.pending is not None, res
        assert res.pending.kind == "win_cmd" and res.pending.payload["open_visible_cmd"] is True

        app = QApplication.instance() or QApplication([])
        dlg = ConfirmationDialog(res.pending)
        assert dlg.after_edit is not None and "ipconfig" in dlg.after_edit.toPlainText()
        dlg.close()

        res.pending.payload["open_visible_cmd"] = False
        done = engine.confirm_pending(res.pending.id, edited_after_text="echo EDITED_OK")
        assert "EDITED_OK" in done.reply, done

        # 3. Compact dock alignment, no speech bubble, single-click toggle, speech_ended reset
        win = JudeFloatingWindow(engine=engine)
        win.show()
        app.processEvents()
        assert not hasattr(win, "speech_bubble")
        assert win.dock_container.width() <= 180
        assert win.mini_mic_btn.width() <= 90 and win.mini_mute_btn.width() <= 90
        assert win._hud_open is False

        win.avatar.clicked.emit()
        app.processEvents()
        assert win._hud_open is True
        win.avatar.clicked.emit()
        app.processEvents()
        assert win._hud_open is False

        win._on_speech_started()
        assert win.tier_badge.text() == "Listening..."
        win._on_speech_ended()
        assert win.tier_badge.text() == "Ready"

        win._quit_app()
        win.close()
        app.processEvents()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    # 4. Audio preprocessing, prompt-echo filter, WhatsApp near-miss & small.en English config
    zeros, z_rms = listener_mod._preprocess_audio(np.zeros(16000, dtype=np.float32), 16000)
    assert z_rms == 0.0 and float(np.max(np.abs(zeros))) == 0.0

    t = np.arange(16000, dtype=np.float32) / 16000.0
    quiet_voice = 0.03 * np.sin(2.0 * np.pi * 440.0 * t)
    boosted, v_rms = listener_mod._preprocess_audio(quiet_voice, 16000)
    assert v_rms > 0.015 and float(np.max(np.abs(boosted))) > float(np.max(np.abs(quiet_voice))) * 4.0

    assert listener_mod._is_prompt_echo("Jude, WhatsApp, Chrome, Microsoft Word.") is True
    assert listener_mod._is_prompt_echo("Open WhatsApp") is False
    assert listener_mod.normalize_wake_word("Can you open Word, sir?") == "Can you open WhatsApp?"
    assert listener_mod.normalize_wake_word("Open Word app.") == "Open WhatsApp."
    assert listener_mod.normalize_wake_word("Open Word") == "Open Word"

    listener_src = Path(listener_mod.__file__).read_text(encoding="utf-8")
    assert '"small.en"' in listener_src and '"temperature": 0.0' in listener_src
    assert "Urdu" not in JUDE_SYSTEM_PROMPT
    print("[OK] Dock alignment, CMD confirm gate & English mic preprocessing/VAD passed")


def test_start_menu_live_terminal_chrome_and_deictic_close() -> None:
    import ctypes
    from PySide6.QtWidgets import QApplication

    from app.engine import JudeEngine
    from app.tier1 import actions as actions_mod
    from app.ui.confirm_dialog import ConfirmationDialog

    assert ctypes.sizeof(actions_mod._INPUT) == 40, ctypes.sizeof(actions_mod._INPUT)

    tmp = _make_temp_dir("shortcuts_live_term")
    try:
        sm_root = tmp / "StartMenu"
        (sm_root / "VMware").mkdir(parents=True, exist_ok=True)
        (sm_root / "GNS3").mkdir(parents=True, exist_ok=True)
        (sm_root / "VMware" / "VMware Workstation Pro.lnk").write_text("", encoding="utf-8")
        (sm_root / "VMware" / "Uninstall VMware.lnk").write_text("", encoding="utf-8")
        (sm_root / "GNS3" / "GNS3.lnk").write_text("", encoding="utf-8")

        with patch("app.tier1.actions._default_start_menu_roots", return_value=[sm_root]):
            hit_vm = actions_mod._find_start_menu_shortcut("Can you open VMware?")
            hit_gns = actions_mod._find_start_menu_shortcut("Open GNS3")
            assert hit_vm is not None and hit_vm[1] == "VMware Workstation Pro", hit_vm
            assert hit_gns is not None and hit_gns[1] == "GNS3", hit_gns

            ok_vm, msg_vm = actions_mod.open_target("Can you open VMware?", dry_run=True)
            ok_gns, msg_gns = actions_mod.open_target("Open GNS3", dry_run=True)
            assert ok_vm and "VMware Workstation Pro" in msg_vm, (ok_vm, msg_vm)
            assert ok_gns and "GNS3" in msg_gns, (ok_gns, msg_gns)

            engine = JudeEngine(
                memory_db_path=tmp / "memory.db",
                backups_dir=tmp / "backups",
                feedback_path=tmp / "feedback.jsonl",
            )
            with patch("app.engine.open_target", side_effect=lambda q, dry_run=False: actions_mod.open_target(q, dry_run=True)):
                res_vm = engine.process("Can you open VMware?")
                res_vm2 = engine.process("Yeah, just open VMware Workstation.")
                res_gns = engine.process("Open GNS3")
                assert res_vm.tier_used == "tier1" and "VMware Workstation Pro" in res_vm.reply, res_vm
                assert res_vm2.tier_used == "tier1" and "VMware Workstation Pro" in res_vm2.reply, res_vm2
                assert res_gns.tier_used == "tier1" and "GNS3" in res_gns.reply, res_gns

        fake_wins = [
            {"hwnd": 901, "title": r"C:\Windows\System32\cmd.exe", "process": "WindowsTerminal.exe", "class_name": "CASCADIA_HOSTING_WINDOW_CLASS", "pid": 999},
            {"hwnd": 902, "title": "Jude - File Explorer", "process": "explorer.exe", "class_name": "CabinetWClass", "pid": 888},
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_wins):
            term = actions_mod.find_open_terminal_window()
            assert term is not None and term["hwnd"] == 901, term

            plan = actions_mod.plan_windows_command("dir D:\\", cwd="D:\\", open_visible_cmd=True, target_hwnd=901)
            assert plan["ok"] and plan["reuse_terminal_hwnd"] == 901, plan

            app = QApplication.instance() or QApplication([])
            res_cmd = engine.process("Can you open command prompt and can you show me DIR?", target_hwnd=901)
            assert res_cmd.tier_used == "pending" and res_cmd.pending is not None, res_cmd
            assert res_cmd.pending.kind == "win_cmd" and res_cmd.pending.payload["command"].lower() == "dir", res_cmd.pending
            dlg = ConfirmationDialog(res_cmd.pending)
            assert dlg.after_edit is not None and "dir" in dlg.after_edit.toPlainText().lower()
            dlg.close()

            engine._last_dir_path = "D:\\"
            res_inside = engine.process("Show me inside my terminal.", target_hwnd=901)
            assert res_inside.tier_used == "pending" and res_inside.pending is not None, res_inside
            assert "dir D:\\" in res_inside.pending.payload["command"], res_inside.pending

            with patch("app.tier1.actions.type_into_terminal_window", return_value=(True, "Typed and executed `dir D:\\`")) as mock_type:
                done = engine.confirm_pending(res_inside.pending.id)
                assert mock_type.called and "Typed and executed" in done.reply, done

            res_close = engine.process("Close this on my screen.", target_hwnd=902)
            assert res_close.tier_used == "pending" and res_close.pending is not None, res_close
            assert res_close.pending.kind == "close_app" and res_close.pending.payload["hwnd"] == 902, res_close.pending

        with patch("app.engine.open_chrome", return_value=(True, "Opened Google Chrome to `chrome://newtab`.")) as mock_ch:
            res_tab = engine.process("Open a new tab.")
            assert res_tab.tier_used == "tier1" and mock_ch.called
            assert mock_ch.call_args.kwargs.get("url") == "chrome://newtab"

        with patch("app.engine.open_chrome", return_value=(True, "Opened Google Chrome to `https://www.google.com/search?q=GitHub`.")) as mock_sr:
            res_gh = engine.process("Can you search GitHub?")
            assert res_gh.tier_used == "tier1" and mock_sr.called
            assert mock_sr.call_args.kwargs.get("url") == "https://www.google.com/search?q=GitHub"

        print("[OK] Start Menu apps (VMware/GNS3), live terminal typing, Chrome tab/search & deictic close passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_wake_word_browser_screen_ocr_tab_close_and_function_call_tag() -> None:
    import time
    import numpy as np

    from app.engine import JudeEngine
    from app.tier2 import screen_reader as sr_mod
    from app.tools.registry import _extract_tool_calls, run_agent_turn
    from app.voice.listener import VoiceListener, _is_prompt_echo, _preprocess_audio

    # 1. Wake-word gate + 12s follow-up window + zero prompt-loop echo + sensitive quiet voice boost
    vl = VoiceListener(enabled=False, wake_word_only=True)
    assert vl.should_accept_utterance("Who's this guy?") is False
    assert vl.should_accept_utterance("Hey Jude, open Chrome") is True
    assert vl.should_accept_utterance("Close this tab") is True  # within 12s follow-up window
    with vl._lock:
        vl._followup_until = time.monotonic() - 1.0
    assert vl.should_accept_utterance("Just talking to a friend") is False

    assert _is_prompt_echo("Jude, WhatsApp, Chrome, WhatsApp, Chrome, WhatsApp, Chrome, WhatsApp.") is True
    t = np.arange(16000, dtype=np.float32) / 16000.0
    conv_voice = 0.008 * np.sin(2.0 * np.pi * 440.0 * t)
    boosted, conv_rms = _preprocess_audio(conv_voice, 16000)
    assert conv_rms > 0.005 and float(np.max(np.abs(boosted))) > float(np.max(np.abs(conv_voice))) * 10.0

    # 2. <function_call> tag parsing + stripped output guard
    calls = _extract_tool_calls({"content": '<function_call>\n{"name": "list_windows", "arguments": {}}\n</function_call>'})
    assert calls == [("list_windows", {})], calls

    tmp = _make_temp_dir("wake_tab_ocr")
    try:
        class _MalformedTagOllama:
            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=600):
                return {
                    "ok": True,
                    "message": {
                        "role": "assistant",
                        "content": "<function_call>bad json</function_call> Checking open windows.",
                    },
                    "error": "",
                }

        turn = run_agent_turn(
            user_text="Show windows",
            ollama=_MalformedTagOllama(),
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
        )
        assert "<function_call>" not in turn["reply"] and "Checking open windows." in turn["reply"], turn

        # 3. Browser UIA sparse body falls back to cropped native WinRT OCR (top_crop_px=115)
        fake_ocr = {
            "ok": True,
            "source": "browser_ocr",
            "window_title": "anything - Google Search - Google Chrome",
            "class_name": "Chrome_WidgetWin_1",
            "process_name": "chrome.exe",
            "focused_text": "Browser Page Viewport (Windows Native OCR)",
            "selected_text": "",
            "text": "anything Definition & Meaning",
        }
        with patch("app.tier2.screen_reader.win32gui.IsWindow", return_value=True), patch(
            "app.tier2.screen_reader.win32gui.GetWindowText", return_value="anything - Google Search - Google Chrome"
        ), patch("app.tier2.screen_reader.win32gui.GetClassName", return_value="Chrome_WidgetWin_1"), patch(
            "app.tier2.screen_reader._get_process_name", return_value="chrome.exe"
        ), patch("app.tier2.screen_reader._capture_window_ocr", return_value=fake_ocr) as mock_ocr:
            ctx = sr_mod.capture_window_context(target_hwnd=1234)
            assert ctx["source"] == "browser_ocr" and mock_ocr.called
            assert mock_ocr.call_args.kwargs.get("top_crop_px") == 115

        # 4. Close named browser tab stages close_tab confirmation & executes close_browser_tab
        fake_wins = [
            {"hwnd": 1234, "title": "anything - Google Search - Google Chrome", "process": "chrome.exe", "class_name": "Chrome_WidgetWin_1", "pid": 777}
        ]
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )
        with patch("app.tier1.actions.list_open_windows", return_value=fake_wins), patch(
            "app.tier1.actions.list_browser_tabs", return_value=["New Tab", "Wikipedia - English", "anything - Google Search"]
        ):
            res_tab = engine.process("Close the Wikipedia tab", target_hwnd=1234)
            assert res_tab.tier_used == "pending" and res_tab.pending is not None, res_tab
            assert res_tab.pending.kind == "close_tab" and "Wikipedia" in res_tab.pending.payload["tab_title"]
            res_tab.pending.payload["dry_run"] = True
            done_tab = engine.confirm_pending(res_tab.pending.id)
            assert "Wikipedia" in done_tab.reply and "Closed" not in done_tab.reply or "Would close" in done_tab.reply

        print("[OK] Wake-word gate, <function_call> parser, browser OCR fallback & tab close passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_screen_scan_glow_overlay_and_callback() -> None:
    from PIL import Image
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication

    from app.tier2 import screen_reader as sr_mod
    from app.ui.floating_widget import JudeFloatingWindow
    from app.ui.scan_overlay import ScreenScanGlowOverlay, physical_to_logical_rect

    # 1. Physical Win32 pixels -> logical Qt coordinates scaling
    assert physical_to_logical_rect(0, 0, 1920, 1080, dpr=1.25) == (0, 0, 1536, 864)

    # 2. Pure QPainter click-through overlay renders cleanly and hides cleanly
    app = QApplication.instance() or QApplication([])
    overlay = ScreenScanGlowOverlay()
    flags = overlay.windowFlags()
    assert bool(flags & Qt.WindowType.WindowTransparentForInput)
    assert bool(flags & Qt.WindowType.FramelessWindowHint)
    assert bool(flags & Qt.WindowType.WindowStaysOnTopHint)

    overlay.flash_rect(20, 30, 420, 330, label="Scanning browser page", duration_ms=1800)
    app.processEvents()
    assert overlay.isVisible() and overlay.width() >= 24 and overlay.height() >= 24
    pix = overlay.grab()
    assert not pix.isNull() and pix.width() == overlay.width()
    overlay.hide()
    overlay.close()
    app.processEvents()

    # 3. screen_reader callback fires AFTER ImageGrab.grab (for cropped OCR) and for UIA
    events: list[tuple[tuple[int, int, int, int], str]] = []
    sr_mod.set_screen_scan_callback(lambda rect, lbl: events.append((rect, lbl)))
    try:
        dummy_img = Image.new("RGB", (200, 150), color="white")
        with patch("app.tier2.screen_reader.win32gui.GetWindowRect", return_value=(100, 50, 900, 650)), patch(
            "app.tier2.screen_reader.win32gui.GetWindowText", return_value="anything - Google Search - Chrome"
        ), patch("app.tier2.screen_reader.win32gui.GetClassName", return_value="Chrome_WidgetWin_1"), patch(
            "app.tier2.screen_reader._get_process_name", return_value="chrome.exe"
        ), patch("app.tier2.screen_reader.ImageGrab.grab", return_value=dummy_img) as mock_grab, patch(
            "app.tier2.screen_reader.ocr_image_windows", return_value="anything Definition"
        ):
            def _assert_not_emitted_before_grab(*args, **kwargs):
                assert len(events) == 0, "Overlay must NOT fire before ImageGrab captures pixels"
                return dummy_img

            mock_grab.side_effect = _assert_not_emitted_before_grab
            res = sr_mod._capture_window_ocr(1234, top_crop_px=115, source="browser_ocr")
            assert res["ok"] and len(events) == 1
            assert events[0][0] == (100, 165, 900, 650)
            assert "browser" in events[0][1].lower()

        events.clear()
        with patch("app.tier2.screen_reader.win32gui.IsWindow", return_value=True), patch(
            "app.tier2.screen_reader.win32gui.GetWindowRect", return_value=(10, 20, 810, 620)
        ), patch("app.tier2.screen_reader.win32gui.GetWindowText", return_value="Notepad"), patch(
            "app.tier2.screen_reader.win32gui.GetClassName", return_value="Notepad"
        ), patch("app.tier2.screen_reader._get_process_name", return_value="notepad.exe"):
            sr_mod.capture_window_context(target_hwnd=5678)
            assert len(events) == 1 and events[0][0] == (10, 20, 810, 620)
    finally:
        sr_mod.set_screen_scan_callback(None)

    # 4. JudeFloatingWindow wires and tears down callback cleanly
    win = JudeFloatingWindow()
    assert sr_mod._SCREEN_SCAN_CALLBACK is not None
    win._quit_app()
    win.close()
    app.processEvents()
    assert sr_mod._SCREEN_SCAN_CALLBACK is None
    print("[OK] Screen scan glow overlay & clean post-capture callback passed")


def test_demo_hardening_date_screenshot_cmd_typo_and_drive_search() -> None:
    from datetime import datetime
    from PIL import Image

    from app.engine import JudeEngine
    from app.tier1 import actions as actions_mod
    from app.tier2 import screen_reader as sr_mod

    tmp = _make_temp_dir("demo_harden")
    try:
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )

        # 1. Live Windows system date/time accuracy & Live Context clock header
        cur_year = str(datetime.now().year)
        for q in ("What is the day to day?", "date yoday", "check date on my system"):
            r = engine.process(q)
            assert r.tier_used == "tier1" and cur_year in r.reply and "2023" not in r.reply, (q, r)
        ctx_hdr = sr_mod.get_live_context_header(memory_db_path=tmp / "memory.db")
        assert "Current System Date/Time:" in ctx_hdr and cur_year in ctx_hdr, ctx_hdr

        # 2. Built-in screenshot with post-grab glow callback
        scan_events: list[tuple[tuple[int, int, int, int], str]] = []
        sr_mod.set_screen_scan_callback(lambda rect, lbl: scan_events.append((rect, lbl)))
        dummy_shot = Image.new("RGB", (64, 48), color="navy")
        shots_dir = tmp / "shots"
        try:
            with patch("PIL.ImageGrab.grab", return_value=dummy_shot) as mock_grab:
                def _grab_check(*args, **kwargs):
                    assert len(scan_events) == 0
                    return dummy_shot

                mock_grab.side_effect = _grab_check
                with patch(
                    "app.engine.take_screenshot",
                    side_effect=lambda mode="full", target_hwnd=None: actions_mod.take_screenshot(
                        mode=mode, target_hwnd=target_hwnd, save_dir=shots_dir
                    ),
                ):
                    r_shot = engine.process("take screenshort")
                    assert r_shot.tier_used == "tier1" and "Saved screenshot to" in r_shot.reply, r_shot
                    assert len(scan_events) == 1 and "Screenshot" in scan_events[0][1]
                    assert any(shots_dir.glob("JUDE_Screenshot_*.png"))
        finally:
            sr_mod.set_screen_scan_callback(None)

        # 3. Bare Command Prompt + typo-tolerant live terminal command ('typr dir in current cmd')
        with patch("app.engine.open_terminal", return_value=(True, "Opened Command Prompt at `D:\\Jude`.")) as mock_cmd:
            r_cmd_open = engine.process("Command Prompt")
            assert r_cmd_open.tier_used == "tier1" and mock_cmd.called
            assert mock_cmd.call_args.kwargs.get("shell") == "cmd"

        fake_term = [
            {"hwnd": 901, "title": r"C:\Windows\System32\cmd.exe", "process": "WindowsTerminal.exe", "class_name": "CASCADIA_HOSTING_WINDOW_CLASS", "pid": 999}
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_term):
            r_typo = engine.process("typr dir in current cmd", target_hwnd=901)
            assert r_typo.tier_used == "pending" and r_typo.pending is not None, r_typo
            assert r_typo.pending.kind == "win_cmd"
            assert r_typo.pending.payload["command"] == "dir"
            assert r_typo.pending.payload["reuse_terminal_hwnd"] == 901

        # 4. Permission-safe depth-bounded folder search ('search bayzip folder in D drive')
        fake_drive = tmp / "fake_d"
        (fake_drive / "Work" / "bayzip").mkdir(parents=True, exist_ok=True)
        (fake_drive / "venv" / "bayzip_ignored").mkdir(parents=True, exist_ok=True)
        with patch("app.tier1.actions.resolve_directory_path", return_value=fake_drive):
            r_find = engine.process("search bayzip folder in D drive")
            assert r_find.tier_used == "tier1" and "bayzip" in r_find.reply and "venv" not in r_find.reply, r_find

        print("[OK] Demo hardening (live date, screenshot+glow, CMD typo, safe drive search) passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_pre_demo_polish_notepad_aliases_ps_and_speed() -> None:
    from PySide6.QtWidgets import QApplication

    from app.config import OLLAMA_KEEP_ALIVE, OLLAMA_NUM_CTX
    from app.engine import JudeEngine
    from app.tier1 import actions as actions_mod
    from app.tier2.notepad_editor import execute_notepad_action, prepare_notepad_write
    from app.tier2.ollama_client import JUDE_SYSTEM_PROMPT
    from app.tools.registry import run_agent_turn
    from app.ui.confirm_dialog import ConfirmationDialog

    # 1. Config defaults tuned for 4 GB VRAM + warm session
    assert OLLAMA_NUM_CTX == 2048, OLLAMA_NUM_CTX
    assert OLLAMA_KEEP_ALIVE == "15m", OLLAMA_KEEP_ALIVE

    # 2. Static system prompt prefix preserved for Ollama KV-cache reuse
    captured_msgs: list[list[dict]] = []

    class _CacheCheckOllama:
        def get_history(self) -> list[dict]:
            return []

        def record_turn(self, u: str, a: str) -> None:
            pass

        def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=360):
            captured_msgs.append(messages)
            return {"ok": True, "message": {"role": "assistant", "content": "OK"}, "error": ""}

        def chat(self, prompt, temperature=0.25, max_tokens=360, use_history=True):
            return "Formal revised notepad text."

    tmp = _make_temp_dir("pre_demo_polish")
    try:
        run_agent_turn(
            user_text="List windows",
            ollama=_CacheCheckOllama(),
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
        )
        assert captured_msgs and captured_msgs[0][0]["content"] == JUDE_SYSTEM_PROMPT
        assert "[Live Context]" in captured_msgs[0][-1]["content"]

        # 3. Close aliases resolve short names cleanly
        fake_windows = [
            {"hwnd": 11, "title": "main.py - Visual Studio Code", "process": "Code.exe", "class_name": "Chrome_WidgetWin_1", "pid": 1001},
            {"hwnd": 12, "title": "Calculator", "process": "CalculatorApp.exe", "class_name": "ApplicationFrameWindow", "pid": 1002},
            {"hwnd": 13, "title": "Command Prompt", "process": "cmd.exe", "class_name": "ConsoleWindowClass", "pid": 1003},
            {"hwnd": 14, "title": "Untitled - Notepad", "process": "notepad.exe", "class_name": "Notepad", "pid": 1004},
            {"hwnd": 15, "title": "Untitled - Paint", "process": "mspaint.exe", "class_name": "MSPaintApp", "pid": 1005},
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_windows):
            assert actions_mod.plan_close_app("vs code")["hwnd"] == 11
            assert actions_mod.plan_close_app("calc")["hwnd"] == 12
            assert actions_mod.plan_close_app("cmd")["hwnd"] == 13
            assert actions_mod.plan_close_app("command prompt")["hwnd"] == 13
            assert actions_mod.plan_close_app("notepad")["hwnd"] == 14
            assert actions_mod.plan_close_app("paint")["hwnd"] == 15

        # 4. Live terminal typing uses PowerShell Set-Location vs CMD cd /d
        with patch("app.tier1.actions.type_into_terminal_window", return_value=(True, "ok")) as mock_type:
            actions_mod.execute_windows_command(
                {
                    "command": "dir",
                    "cwd": "D:\\Jude",
                    "explicit_cwd": True,
                    "open_visible_cmd": True,
                    "reuse_terminal_hwnd": 901,
                    "reuse_terminal_title": "Windows PowerShell",
                    "reuse_terminal_process": "powershell.exe",
                },
                dry_run=True,
            )
            ps_out = actions_mod.execute_windows_command(
                {
                    "command": "dir",
                    "cwd": "D:\\Jude",
                    "explicit_cwd": True,
                    "open_visible_cmd": True,
                    "reuse_terminal_hwnd": 901,
                    "reuse_terminal_title": "Windows PowerShell",
                    "reuse_terminal_process": "powershell.exe",
                },
                dry_run=True,
            )
            assert 'Set-Location -LiteralPath "D:\\Jude"; dir' in ps_out, ps_out
            cmd_out = actions_mod.execute_windows_command(
                {
                    "command": "dir",
                    "cwd": "D:\\Jude",
                    "explicit_cwd": True,
                    "open_visible_cmd": True,
                    "reuse_terminal_hwnd": 902,
                    "reuse_terminal_title": r"C:\Windows\System32\cmd.exe",
                    "reuse_terminal_process": "WindowsTerminal.exe",
                },
                dry_run=True,
            )
            assert 'cd /d "D:\\Jude" && dir' in cmd_out, cmd_out
            assert not mock_type.called

        # 5. Notepad routing: plain Open Notepad -> Tier 1; write/edit -> PendingConfirmation + safe files/backups
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
            ollama=_CacheCheckOllama(),
        )
        with patch("app.engine.open_target", return_value=(True, "Launched Notepad.")):
            res_open_np = engine.process("Open Notepad")
            assert res_open_np.tier_used == "tier1" and "Notepad" in res_open_np.reply, res_open_np

        with patch("app.tier2.notepad_editor.find_open_notepad_window", return_value=None), patch(
            "app.tier2.notepad_editor._resolve_unique_txt_path", return_value=tmp / "JUDE_Note.txt"
        ):
            res_write = engine.process("Open Notepad and write Hello teacher")
            assert res_write.tier_used == "pending" and res_write.pending is not None, res_write
            assert res_write.pending.kind == "notepad_write"
            assert res_write.pending.after_text == "Hello teacher"

            app = QApplication.instance() or QApplication([])
            dlg = ConfirmationDialog(res_write.pending)
            assert dlg.edited_after_text() == "Hello teacher"
            dlg.close()

            res_write.pending.payload["dry_run"] = False
            with patch("app.tier2.notepad_editor.subprocess.Popen"):
                done_w = engine.confirm_pending(res_write.pending.id, edited_after_text="Hello teacher v2")
                assert (tmp / "JUDE_Note.txt").read_text(encoding="utf-8") == "Hello teacher v2"
                assert "Created Notepad file" in done_w.reply

        # Second write with same path must auto-increment instead of overwriting
        prep2 = prepare_notepad_write("Create a notepad file and write Second note", _CacheCheckOllama(), save_path=str(tmp))
        msg2 = execute_notepad_action(prep2, open_after=False)
        assert "JUDE_Note_1.txt" in msg2 and (tmp / "JUDE_Note_1.txt").exists(), msg2

        with patch("app.tier2.notepad_editor.find_open_notepad_window", return_value={"hwnd": 14, "title": "Untitled - Notepad", "process": "notepad.exe"}), patch(
            "app.tier2.notepad_editor.read_open_notepad_text", return_value="rough draft note"
        ):
            res_edit = engine.process("Rewrite my notepad to sound formal")
            assert res_edit.tier_used == "pending" and res_edit.pending is not None, res_edit
            assert res_edit.pending.kind == "notepad_edit"
            assert res_edit.pending.before_text == "rough draft note"
            assert res_edit.pending.after_text == "Formal revised notepad text."
            res_edit.pending.payload["dry_run"] = True
            done_e = engine.confirm_pending(res_edit.pending.id)
            assert "Dry-run" in done_e.reply and list((tmp / "backups").glob("*.undo.txt")), done_e

        print("[OK] Pre-demo polish (Tier 2 cache/ctx, close aliases, PowerShell CMD, Notepad write/edit) passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_live_session_fixes_voice_notepad_terminal_search() -> None:
    from app.engine import JudeEngine, _extract_browser_search_query
    from app.tier1 import actions as actions_mod
    from app.tier1.memory import save_memory
    from app.tools.registry import _extract_tool_calls, run_agent_turn
    from app.voice.listener import VoiceListener, _is_prompt_echo, normalize_wake_word

    # 1. Voice listener defaults to Listen: All; short wake phrases are never dropped; 'Uber Terminal' normalizes
    vl = VoiceListener(enabled=False)
    assert vl.wake_word_only is False
    assert _is_prompt_echo("Jude") is False
    assert _is_prompt_echo("Hello Jude") is False
    assert _is_prompt_echo("Jude, WhatsApp, Chrome, Microsoft Word.") is True
    assert normalize_wake_word("Uber Terminal") == "Open terminal" or normalize_wake_word("Uber Terminal") == "Open Terminal"
    assert normalize_wake_word("Name in that notebook") == "Name in that Notepad"

    # 2. Bare <tool>...</tool> tags parsed and malformed <tool>...</tool> stripped
    calls = _extract_tool_calls({"content": '<tool>\n{"name": "memory_recall", "arguments": {"query": "test"}}\n</tool>'})
    assert calls == [("memory_recall", {"query": "test"})], calls

    tmp = _make_temp_dir("live_session_fixes")
    try:
        class _MalformedToolTagOllama:
            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=360):
                return {
                    "ok": True,
                    "message": {
                        "role": "assistant",
                        "content": '<tool>\n{"name": "bad"\n</tool> Checking memory.',
                    },
                    "error": "",
                }

        turn = run_agent_turn(
            user_text="Let's keep on the",
            ollama=_MalformedToolTagOllama(),
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
        )
        assert "<tool>" not in turn["reply"] and "Checking memory." in turn["reply"], turn

        # 3. Notepad active-window deictic writes + personal memory resolution ('Muhammad Ali')
        save_memory("My name is Muhammad Ali", db_path=tmp / "memory.db")
        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )
        fake_notepad_wins = [
            {"hwnd": 404, "title": "Untitled - Notepad", "process": "notepad.exe", "class_name": "Notepad", "pid": 4004}
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_notepad_wins), patch(
            "app.tier2.notepad_editor.list_open_windows", return_value=fake_notepad_wins
        ):
            r_here = engine.process("write my name in here", target_hwnd=404)
            assert r_here.tier_used == "pending" and r_here.pending is not None, r_here
            assert r_here.pending.kind == "notepad_write"
            assert r_here.pending.after_text == "Muhammad Ali", r_here.pending

            r_there = engine.process("soo add the name there \\", target_hwnd=404)
            assert r_there.tier_used == "pending" and r_there.pending is not None, r_there
            assert r_there.pending.kind == "notepad_write"
            assert r_there.pending.after_text == "Muhammad Ali", r_there.pending

        # Clarification follow-up ('write my name' -> 'no inside notepad') even when Notepad wasn't focused first
        with patch("app.tier1.actions.list_open_windows", return_value=fake_notepad_wins), patch(
            "app.tier2.notepad_editor.list_open_windows", return_value=fake_notepad_wins
        ):
            engine._last_user_text = "write my name"
            r_clarify = engine.process("no inside notepad", target_hwnd=999)
            assert r_clarify.tier_used == "pending" and r_clarify.pending is not None, r_clarify
            assert r_clarify.pending.kind == "notepad_write"
            assert r_clarify.pending.after_text == "Muhammad Ali", r_clarify.pending

        # 4. Live PowerShell & CMD terminal 'Go to directory C' + 'Show me the current folder inside this'
        fake_ps_wins = [
            {"hwnd": 905, "title": "Windows PowerShell", "process": "WindowsTerminal.exe", "class_name": "CASCADIA_HOSTING_WINDOW_CLASS", "pid": 9005}
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_ps_wins):
            r_cd = engine.process("Go to directory C", target_hwnd=905)
            assert r_cd.tier_used == "pending" and r_cd.pending is not None, r_cd
            assert r_cd.pending.kind == "win_cmd"
            r_cd.pending.payload["dry_run"] = True
            ps_cd_out = engine.confirm_pending(r_cd.pending.id)
            assert 'Set-Location -LiteralPath "C:\\"' in ps_cd_out.reply, ps_cd_out

            # Verify CMD window keeps cd /d
            cmd_cd_out = actions_mod.execute_windows_command(
                {
                    "command": "cd C:\\",
                    "cwd": "D:\\Jude",
                    "explicit_cwd": False,
                    "open_visible_cmd": True,
                    "reuse_terminal_hwnd": 906,
                    "reuse_terminal_title": r"C:\Windows\System32\cmd.exe",
                    "reuse_terminal_process": "cmd.exe",
                },
                dry_run=True,
            )
            assert "cd /d C:\\" in cmd_cd_out, cmd_cd_out

            r_dir = engine.process("Show me the current folder inside this", target_hwnd=905)
            assert r_dir.tier_used == "pending" and r_dir.pending is not None, r_dir
            assert r_dir.pending.kind == "win_cmd" and r_dir.pending.payload["command"] == "dir", r_dir.pending

        # 5. Google Search query cleanup strips 'on google and find me the'
        assert _extract_browser_search_query("search on google and find me the latest py version") == "latest py version"
        assert _extract_browser_search_query("Can you search GitHub?") == "GitHub"

        print("[OK] Live session fixes (voice, <tool> tags, Notepad memory, PS/CMD terminal, Google search) passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_demo_screenshot_bugfixes() -> None:
    from app.engine import JudeEngine
    from app.tier1 import actions as actions_mod
    from app.tier2.notepad_editor import prepare_notepad_write
    from app.tools.registry import run_agent_turn
    from app.voice.listener import _HALLUCINATION_RE

    # 1. Whisper MSWordDoc hallucination regex & single-char noise check
    assert _HALLUCINATION_RE.search("Microsoft Office Word Document MSWordDoc Word.Document.8")
    assert _HALLUCINATION_RE.search("Microsoft Word Document MSWordDoc Word.Document.8")
    assert not _HALLUCINATION_RE.search("Open Microsoft Word")

    tmp = _make_temp_dir("demo_screenshot_fixes")
    try:
        class _DraftOllama:
            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def chat(self, prompt, temperature=0.25, max_tokens=360, use_history=True):
                return "Pakistan is a diverse South Asian country known for its mountains, culture, and hospitality."

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=360):
                return {
                    "ok": True,
                    "message": {
                        "role": "assistant",
                        "content": "<tool_results>{}</tool_results> I staged the message for you in WhatsApp.",
                    },
                    "error": "",
                }

        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
            ollama=_DraftOllama(),
        )

        # 2. System Status routes deterministically to Tier 1 SYSTEM_INFO
        r_sys = engine.process("Give me a quick system status report")
        assert r_sys.tier_used == "tier1" and r_sys.intent == "SYSTEM_INFO" and "RAM:" in r_sys.reply, r_sys

        # 3. Notepad generative cue ('some words on pakistan') calls LLM drafting instead of literal paste
        with patch("app.tier2.notepad_editor.find_open_notepad_window", return_value={"hwnd": 404, "title": "Untitled - Notepad", "process": "notepad.exe"}):
            prep_pk = prepare_notepad_write("write some words on pakistan", _DraftOllama(), target_hwnd=404)
            assert prep_pk["ok"] and "South Asian" in prep_pk["after_text"], prep_pk

        # Hyphenated length-modified note prompt ('a 2-sentence note about Pakistan') also triggers LLM drafting
        prep_2s = prepare_notepad_write("Write a 2-sentence note about Pakistan in notepad", _DraftOllama(), save_path=str(tmp))
        assert prep_2s["ok"] and "South Asian" in prep_2s["after_text"], prep_2s

        # 3b. Personal memory query ('What is my name?') answers via fast Tier 1 RECALL_MEMORY
        from app.tier1.memory import save_memory
        save_memory("My name is Muhammad Ali", db_path=tmp / "memory.db")
        r_name = engine.process("What is my name?")
        assert r_name.tier_used == "tier1" and r_name.intent == "RECALL_MEMORY" and "Muhammad Ali" in r_name.reply, r_name

        # 3c. Final max_steps synthesis turn strips <tool_results> tags
        class _MaxStepsLeakOllama:
            def get_history(self) -> list[dict]:
                return []

            def record_turn(self, u: str, a: str) -> None:
                pass

            def chat_with_tools(self, messages, tools, temperature=0.2, max_tokens=360):
                if tools:
                    return {
                        "ok": True,
                        "message": {"role": "assistant", "tool_calls": [{"function": {"name": "list_windows", "arguments": {}}}]},
                        "error": "",
                    }
                return {
                    "ok": True,
                    "message": {"role": "assistant", "content": "<tool_results>leaked_json</tool_results> Done."},
                    "error": "",
                }

        turn_max = run_agent_turn(
            user_text="List windows",
            ollama=_MaxStepsLeakOllama(),
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            max_steps=1,
        )
        assert "<tool_results>" not in turn_max["reply"] and "Done." in turn_max["reply"], turn_max

        # 4. Chrome 'Open a new tab in my current Chrome' uses Ctrl+T in running browser
        fake_chrome = [
            {"hwnd": 707, "title": "Google - Google Chrome", "process": "chrome.exe", "class_name": "Chrome_WidgetWin_1", "pid": 7007}
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_chrome), patch(
            "app.engine.open_new_tab_in_running_browser", return_value=(True, "Opened a new tab in `Google - Google Chrome`.")
        ) as mock_ctrl_t, patch("app.engine.open_chrome") as mock_open_ch:
            r_tab = engine.process("No, open a new tab in my current Chrome.", target_hwnd=707)
            assert r_tab.tier_used == "tier1" and mock_ctrl_t.called and not mock_open_ch.called, r_tab

        # 5. Repeated verb + hyphen-insensitive match ('Minimize, minimize anti-gravity')
        fake_agy = [
            {"hwnd": 808, "title": "Jude - Antigravity", "process": "Antigravity.exe", "class_name": "Chrome_WidgetWin_1", "pid": 8008}
        ]
        with patch("app.tier1.actions.list_open_windows", return_value=fake_agy), patch(
            "app.tier1.actions.win32gui.ShowWindow"
        ) as mock_sw:
            r_min = engine.process("Minimize, minimize anti-gravity")
            assert r_min.tier_used == "tier1" and "Antigravity" in r_min.reply and mock_sw.called, r_min

        # 6. Honest WhatsApp refusal + <tool_results> / fake-message hallucination guard
        r_wa = engine.process("Can you message IBS?")
        assert r_wa.tier_used == "tier1" and "cannot send or stage WhatsApp messages" in r_wa.reply, r_wa

        turn = run_agent_turn(
            user_text="Send message",
            ollama=_DraftOllama(),
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
        )
        assert "<tool_results>" not in turn["reply"] and "didn't run any action" in turn["reply"], turn

        # 7. Noun-only noise ('Microsoft Office Word Document') must NOT launch Word
        with patch("app.engine.open_target") as mock_open:
            r_noun = engine.process("Microsoft Office Word Document")
            assert not mock_open.called, r_noun

        print("[OK] Demo screenshot bugfixes (hallucinations, system status, Notepad draft, Ctrl+T, Antigravity, WhatsApp, open verb guard) passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_bayzip_compression_browse_ui_and_modes() -> None:
    from PySide6.QtWidgets import QApplication

    from app.engine import JudeEngine
    from app.tier1 import actions as actions_mod
    from app.ui.confirm_dialog import ConfirmationDialog

    tmp = _make_temp_dir("bayzip_ui")
    try:
        sample_dir = tmp / "my_notes"
        sample_dir.mkdir(parents=True, exist_ok=True)
        (sample_dir / "note1.txt").write_text("Hello BayZip!", encoding="utf-8")

        fake_bz = tmp / "bayzip.exe"
        fake_bz.write_text("", encoding="utf-8")

        engine = JudeEngine(
            memory_db_path=tmp / "memory.db",
            backups_dir=tmp / "backups",
            feedback_path=tmp / "feedback.jsonl",
        )

        with patch("app.tier1.actions.find_bayzip_exe", return_value=fake_bz), patch(
            "app.engine.find_bayzip_exe", return_value=fake_bz
        ):
            # 1. Pathless request ('compress a file') stages Browse + BayZip dialog
            res_browse = engine.process("compress a file")
            assert res_browse.tier_used == "pending" and res_browse.pending is not None, res_browse
            assert res_browse.pending.kind == "compress"
            assert res_browse.pending.payload.get("needs_browse") is True
            assert "BayZip" in res_browse.reply

            app = QApplication.instance() or QApplication([])
            dlg = ConfirmationDialog(res_browse.pending)
            assert dlg._compress_path_edit is not None and dlg._compress_engine_combo is not None
            assert dlg._confirm_btn is not None and not dlg._confirm_btn.isEnabled()

            dlg._compress_path_edit.setText(str(sample_dir))
            app.processEvents()
            assert dlg._confirm_btn.isEnabled()
            assert "BayZip" in dlg._confirm_btn.text()
            opts = dlg.compression_options()
            assert opts == {"source_path": str(sample_dir), "engine": "bayzip_gui", "format": "bay"}, opts
            dlg.close()

            # 2. Confirm with bayzip_gui (dry_run)
            res_browse.pending.payload["dry_run"] = True
            gui_out = engine.confirm_pending(
                res_browse.pending.id,
                override_payload={"source_path": str(sample_dir), "engine": "bayzip_gui", "format": "bay"},
            )
            assert "BayZip GUI" in gui_out.reply, gui_out

            # 3. Confirm with bayzip_quick (.bay) (dry_run)
            res_q = engine.process(f"Compress {sample_dir} with bayzip")
            assert res_q.pending is not None
            res_q.pending.payload["dry_run"] = True
            quick_out = engine.confirm_pending(
                res_q.pending.id,
                override_payload={"source_path": str(sample_dir), "engine": "bayzip_quick", "format": "bay"},
            )
            assert "BayZip quick-compress (.bay)" in quick_out.reply, quick_out

            # 4. 'Open BayZip' launches BayZip directly
            ok_bz, msg_bz = actions_mod.open_target("Open BayZip", dry_run=True)
            assert ok_bz and "BayZip" in msg_bz, (ok_bz, msg_bz)

        print("[OK] BayZip compression Browse UI, recommendations, and modes passed")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    configure_d_drive_env()
    assert_no_c_drive_leakage()
    test_no_nagging_intent_confirm_and_agent_routing()
    test_habits_preferences_and_memory_dialog()
    test_word_create_and_safety()
    test_screen_reader_cap_password_mask_and_vmware_ocr()
    test_vmware_linux_bridge_and_confirmation_gate()
    test_hud_two_row_layout_and_tts_markdown_strip()
    test_real_chat_fixes_routing_explorer_and_speech()
    test_step2_chrome_file_manager_terminal_minimize_and_colab_artifacts()
    test_screen_grounding_lead_in_and_hallucination_guard()
    test_dock_alignment_win_cmd_confirm_and_mic_quality()
    test_start_menu_live_terminal_chrome_and_deictic_close()
    test_wake_word_browser_screen_ocr_tab_close_and_function_call_tag()
    test_screen_scan_glow_overlay_and_callback()
    test_demo_hardening_date_screenshot_cmd_typo_and_drive_search()
    test_pre_demo_polish_notepad_aliases_ps_and_speed()
    test_live_session_fixes_voice_notepad_terminal_search()
    test_demo_screenshot_bugfixes()
    test_bayzip_compression_browse_ui_and_modes()
    print("\nALL J.U.D.E. V2 AGENT TESTS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
