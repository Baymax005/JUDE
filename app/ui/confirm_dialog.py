from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.engine import PendingConfirmation
from app.tier1.actions import find_bayzip_exe, plan_compression_for_path


class ConfirmationDialog(QDialog):
    """Confirmation and diff preview modal shown before modifying files or documents."""

    def __init__(self, pending: PendingConfirmation, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.pending = pending
        self.escalate_requested = False

        self.setWindowTitle(pending.title)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        self.setMinimumWidth(540 if pending.kind in {"compress", "word_edit", "word_create", "notepad_edit", "notepad_write", "vmware_cmd"} else 420)

        self.setStyleSheet(
            """
            QDialog {
                background-color: #0F172A;
                color: #F8FAFC;
                border: 1px solid #334155;
            }
            QLabel#titleLbl {
                font-size: 15px;
                font-weight: 700;
                color: #F8FAFC;
            }
            QLabel#pillLbl {
                background-color: #78350F;
                color: #FDE68A;
                border-radius: 9px;
                padding: 3px 10px;
                font-size: 11px;
                font-weight: 600;
            }
            QLabel#metaLbl {
                color: #94A3B8;
                font-size: 12px;
            }
            QLineEdit, QComboBox {
                background-color: #1E293B;
                color: #F8FAFC;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 6px 8px;
                font-size: 12px;
            }
            QLabel#bayzipBanner {
                background-color: #082F49;
                color: #BAE6FD;
                border: 1px solid #0EA5E9;
                border-radius: 8px;
                padding: 8px 10px;
                font-size: 12px;
                font-weight: 600;
            }
            QPlainTextEdit {
                background-color: #1E293B;
                color: #E2E8F0;
                border: 1px solid #334155;
                border-radius: 6px;
                padding: 6px;
                font-family: "Segoe UI", sans-serif;
                font-size: 12px;
            }
            QPushButton {
                background-color: #1E293B;
                color: #E2E8F0;
                border: 1px solid #475569;
                border-radius: 6px;
                padding: 7px 14px;
                font-weight: 600;
            }
            QPushButton:hover {
                background-color: #334155;
            }
            QPushButton#confirmBtn {
                background-color: #0EA5E9;
                color: #082F49;
                border: none;
            }
            QPushButton#confirmBtn:hover {
                background-color: #38BDF8;
            }
            """
        )

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        top_row = QHBoxLayout()
        title_lbl = QLabel(pending.title)
        title_lbl.setObjectName("titleLbl")
        pill_lbl = QLabel(f"{pending.intent} · {pending.confidence:.0%}")
        pill_lbl.setObjectName("pillLbl")
        top_row.addWidget(title_lbl, 1)
        top_row.addWidget(pill_lbl)
        layout.addLayout(top_row)

        summary_lbl = QLabel(pending.summary)
        summary_lbl.setWordWrap(True)
        layout.addWidget(summary_lbl)

        if pending.target_path:
            target_lbl = QLabel(f"Target: {pending.target_path}")
            target_lbl.setObjectName("metaLbl")
            target_lbl.setWordWrap(True)
            layout.addWidget(target_lbl)

        if pending.backup_note and pending.kind not in {"vmware_cmd", "win_cmd"}:
            backup_lbl = QLabel(pending.backup_note)
            backup_lbl.setObjectName("metaLbl")
            backup_lbl.setWordWrap(True)
            layout.addWidget(backup_lbl)

        self.after_edit: QPlainTextEdit | None = None
        self._compress_path_edit: QLineEdit | None = None
        self._compress_engine_combo: QComboBox | None = None
        self._compress_stats_lbl: QLabel | None = None
        self._confirm_btn: QPushButton | None = None

        if pending.kind == "compress":
            bayzip_exe = find_bayzip_exe()
            banner_txt = (
                "Recommended: Use BayZip (your custom Rust archiver) — faster & better compression (.bay, .zip, .7z, .bayg) than built-in Windows ZIP!"
                if bayzip_exe is not None
                else "Tip: Install BayZip for faster multi-format compression (.bay, .zip, .7z) instead of built-in Windows ZIP."
            )
            banner_lbl = QLabel(banner_txt)
            banner_lbl.setObjectName("bayzipBanner")
            banner_lbl.setWordWrap(True)
            layout.addWidget(banner_lbl)

            loc_lbl = QLabel("File or Folder to Compress:")
            loc_lbl.setObjectName("metaLbl")
            layout.addWidget(loc_lbl)

            browse_row = QHBoxLayout()
            self._compress_path_edit = QLineEdit(str(pending.payload.get("source_path") or ""))
            self._compress_path_edit.setPlaceholderText("Browse or paste a file/folder path on C: or D:...")
            browse_file_btn = QPushButton("Browse File...")
            browse_folder_btn = QPushButton("Browse Folder...")
            browse_file_btn.clicked.connect(self._browse_compress_file)
            browse_folder_btn.clicked.connect(self._browse_compress_folder)
            browse_row.addWidget(self._compress_path_edit, 1)
            browse_row.addWidget(browse_file_btn)
            browse_row.addWidget(browse_folder_btn)
            layout.addLayout(browse_row)

            self._compress_stats_lbl = QLabel()
            self._compress_stats_lbl.setObjectName("metaLbl")
            self._compress_stats_lbl.setWordWrap(True)
            layout.addWidget(self._compress_stats_lbl)

            eng_lbl = QLabel("Compression App & Format:")
            eng_lbl.setObjectName("metaLbl")
            layout.addWidget(eng_lbl)

            self._compress_engine_combo = QComboBox()
            options = [
                ("BayZip App — Open in BayZip GUI (Recommended)", ("bayzip_gui", "bay")),
                ("BayZip Quick Compress (.bay — Fastest Zstd)", ("bayzip_quick", "bay")),
                ("BayZip Quick Compress (.zip)", ("bayzip_quick", "zip")),
                ("BayZip Quick Compress (.7z)", ("bayzip_quick", "7z")),
                ("BayZip Quick Compress (.bayg — Gamer Preset)", ("bayzip_quick", "bayg")),
                ("Windows Built-in ZIP (Not recommended — slower)", ("windows_zip", "zip")),
            ]
            for label, data in options:
                self._compress_engine_combo.addItem(label, data)
            if bayzip_exe is None:
                self._compress_engine_combo.setCurrentIndex(len(options) - 1)
            layout.addWidget(self._compress_engine_combo)
        elif pending.kind in {"word_edit", "notepad_edit"}:
            before_lbl = QLabel("Original Text (Before):")
            before_lbl.setObjectName("metaLbl")
            before_box = QPlainTextEdit(pending.before_text)
            before_box.setReadOnly(True)
            before_box.setMaximumHeight(110)

            after_lbl = QLabel("Proposed Revision (After — editable):")
            after_lbl.setObjectName("metaLbl")
            self.after_edit = QPlainTextEdit(pending.after_text)
            self.after_edit.setMaximumHeight(130)

            layout.addWidget(before_lbl)
            layout.addWidget(before_box)
            layout.addWidget(after_lbl)
            layout.addWidget(self.after_edit)
        elif pending.kind in {"word_create", "notepad_write"}:
            content_lbl = QLabel("Proposed Document Content (editable):")
            content_lbl.setObjectName("metaLbl")
            self.after_edit = QPlainTextEdit(pending.after_text)
            self.after_edit.setMaximumHeight(180)
            layout.addWidget(content_lbl)
            layout.addWidget(self.after_edit)
        elif pending.kind == "vmware_cmd":
            cmd_lbl = QLabel("Linux Command to Execute (key-based SSH):")
            cmd_lbl.setObjectName("metaLbl")
            cmd_box = QPlainTextEdit(pending.backup_note or str(pending.payload.get("command", "")))
            cmd_box.setReadOnly(True)
            cmd_box.setMaximumHeight(90)
            cmd_box.setStyleSheet("font-family: 'Consolas', monospace; font-size: 12px;")
            layout.addWidget(cmd_lbl)
            layout.addWidget(cmd_box)
        elif pending.kind == "win_cmd":
            reuse_title = str(pending.payload.get("reuse_terminal_title") or "").strip()
            if pending.payload.get("reuse_terminal_hwnd"):
                mode_name = f"Type Live into Open Terminal ({reuse_title or 'Active Terminal'})"
            elif pending.payload.get("open_visible_cmd"):
                mode_name = "Open Visible CMD Window (cmd.exe /k)"
            else:
                mode_name = "Capture Output inside J.U.D.E."
            mode_lbl = QLabel(f"Execution Mode: {mode_name}")
            mode_lbl.setObjectName("metaLbl")
            layout.addWidget(mode_lbl)

            cmd_lbl = QLabel("Windows CMD Command to Execute (editable):")
            cmd_lbl.setObjectName("metaLbl")
            initial_cmd = pending.after_text or pending.backup_note or str(pending.payload.get("command", ""))
            self.after_edit = QPlainTextEdit(initial_cmd)
            self.after_edit.setMaximumHeight(95)
            self.after_edit.setStyleSheet("font-family: 'Consolas', monospace; font-size: 12px;")
            layout.addWidget(cmd_lbl)
            layout.addWidget(self.after_edit)

        btn_row = QHBoxLayout()
        btn_row.addStretch(1)

        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)

        confirm_btn = QPushButton("Confirm & Execute" if pending.kind in {"vmware_cmd", "close_app", "close_tab", "win_cmd"} else "Confirm & Apply")
        confirm_btn.setObjectName("confirmBtn")
        confirm_btn.setDefault(True)
        confirm_btn.clicked.connect(self.accept)
        self._confirm_btn = confirm_btn
        btn_row.addWidget(confirm_btn)

        layout.addLayout(btn_row)

        if self._compress_path_edit is not None and self._compress_engine_combo is not None:
            self._compress_path_edit.textChanged.connect(self._refresh_compress_state)
            self._compress_engine_combo.currentIndexChanged.connect(self._refresh_compress_state)
            self._refresh_compress_state()

    def _browse_compress_file(self) -> None:
        if self._compress_path_edit is None:
            return
        start_dir = self._compress_path_edit.text().strip() or "D:\\"
        picked, _ = QFileDialog.getOpenFileName(self, "Select File to Compress", start_dir)
        if picked:
            self._compress_path_edit.setText(picked)

    def _browse_compress_folder(self) -> None:
        if self._compress_path_edit is None:
            return
        start_dir = self._compress_path_edit.text().strip() or "D:\\"
        picked = QFileDialog.getExistingDirectory(self, "Select Folder to Compress", start_dir)
        if picked:
            self._compress_path_edit.setText(picked)

    def _refresh_compress_state(self) -> None:
        if self._compress_path_edit is None or self._compress_stats_lbl is None or self._confirm_btn is None:
            return
        raw = self._compress_path_edit.text().strip()
        valid = False
        if not raw:
            self._compress_stats_lbl.setText("Select a file or folder to continue.")
        else:
            info = plan_compression_for_path(Path(raw))
            if info.get("ok"):
                valid = True
                self._compress_stats_lbl.setText(
                    f"Ready: {info['file_count']} file(s) ({info['total_mb']:.2f} MB)"
                )
            else:
                self._compress_stats_lbl.setText(str(info.get("error") or "Invalid path."))
        self._confirm_btn.setEnabled(valid)
        if self._compress_engine_combo is not None:
            data = self._compress_engine_combo.currentData() or ("bayzip_gui", "bay")
            self._confirm_btn.setText("Use Windows ZIP" if data[0] == "windows_zip" else "Compress with BayZip")

    def _on_escalate(self) -> None:
        self.escalate_requested = True
        self.reject()

    def compression_options(self) -> dict | None:
        if self._compress_path_edit is None or self._compress_engine_combo is None:
            return None
        data = self._compress_engine_combo.currentData() or ("bayzip_gui", "bay")
        return {
            "source_path": self._compress_path_edit.text().strip(),
            "engine": str(data[0]),
            "format": str(data[1]),
        }

    def edited_after_text(self) -> str | None:
        if self.after_edit is None:
            return None
        return self.after_edit.toPlainText().strip()
