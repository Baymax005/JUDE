from __future__ import annotations

import math
import time

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QConicalGradient, QFont, QGuiApplication, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget


def physical_to_logical_rect(
    left: int,
    top: int,
    right: int,
    bottom: int,
    dpr: float = 1.0,
) -> tuple[int, int, int, int]:
    """Convert Win32 physical pixel bounds into logical Qt coordinates clamped to >=24px size."""
    scale = max(0.5, float(dpr or 1.0))
    lx = int(round(left / scale))
    ly = int(round(top / scale))
    lw = max(24, int(round((right - left) / scale)))
    lh = max(24, int(round((bottom - top) / scale)))
    return lx, ly, lw, lh


class ScreenScanGlowOverlay(QWidget):
    """Click-through, non-activating glowing border overlay highlighting what J.U.D.E. reads."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)

        self._label: str = "Reading screen"
        self._start_ts: float = 0.0
        self._duration_ms: int = 1800
        self._angle_deg: float = 0.0
        self._alpha: float = 0.0

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)
        self._anim_timer.timeout.connect(self._on_tick)

    def _screen_dpr_for_physical(self, cx: int, cy: int) -> float:
        for scr in QGuiApplication.screens():
            try:
                dpr = max(1.0, float(scr.devicePixelRatio()))
                geo = scr.geometry()
                pl = int(geo.left() * dpr)
                pt = int(geo.top() * dpr)
                pr = int((geo.left() + geo.width()) * dpr)
                pb = int((geo.top() + geo.height()) * dpr)
                if pl <= cx <= pr and pt <= cy <= pb:
                    return dpr
            except Exception:
                continue
        primary = QGuiApplication.primaryScreen()
        return max(1.0, float(primary.devicePixelRatio())) if primary else 1.0

    def flash_rect(
        self,
        left: int,
        top: int,
        right: int,
        bottom: int,
        label: str = "Reading screen",
        duration_ms: int = 1800,
    ) -> None:
        """Display the animated cyan-violet scan glow around the target Win32 pixel rect."""
        if right <= left or bottom <= top:
            return
        dpr = self._screen_dpr_for_physical((left + right) // 2, (top + bottom) // 2)
        lx, ly, lw, lh = physical_to_logical_rect(left, top, right, bottom, dpr=dpr)

        self._label = (label or "Reading screen").strip()[:42]
        self._duration_ms = max(400, int(duration_ms))
        self._start_ts = time.monotonic()
        self._angle_deg = 0.0
        self._alpha = 1.0

        self.setGeometry(lx, ly, lw, lh)
        self.show()
        self.raise_()
        if not self._anim_timer.isActive():
            self._anim_timer.start()
        self.update()

    def _on_tick(self) -> None:
        elapsed_ms = (time.monotonic() - self._start_ts) * 1000.0
        if elapsed_ms >= self._duration_ms:
            self._anim_timer.stop()
            self._alpha = 0.0
            self.hide()
            return

        if elapsed_ms < 180.0:
            self._alpha = max(0.05, elapsed_ms / 180.0)
        elif elapsed_ms > (self._duration_ms - 350.0):
            rem = max(0.0, self._duration_ms - elapsed_ms)
            self._alpha = rem / 350.0
        else:
            self._alpha = 1.0

        self._angle_deg = (self._angle_deg + 4.5) % 360.0
        self.update()

    def paintEvent(self, _event) -> None:
        if self._alpha <= 0.0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setOpacity(max(0.0, min(1.0, self._alpha)))

        w = float(self.width())
        h = float(self.height())
        if w < 12 or h < 12:
            return

        rect = QRectF(5.0, 5.0, max(4.0, w - 10.0), max(4.0, h - 10.0))
        grad = QConicalGradient(QPointF(w / 2.0, h / 2.0), self._angle_deg)
        grad.setColorAt(0.00, QColor("#38BDF8"))
        grad.setColorAt(0.28, QColor("#818CF8"))
        grad.setColorAt(0.55, QColor("#A855F7"))
        grad.setColorAt(0.80, QColor("#22D3EE"))
        grad.setColorAt(1.00, QColor("#38BDF8"))

        # Subtle soft outer halo
        pulse = 1.0 + 0.12 * math.sin(math.radians(self._angle_deg * 2.0))
        for width_px, alpha_int in ((10.0 * pulse, 45), (6.0, 105)):
            halo_pen = QPen(grad, width_px)
            halo_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.save()
            painter.setOpacity(self._alpha * (alpha_int / 255.0))
            painter.setPen(halo_pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(rect, 12.0, 12.0)
            painter.restore()

        # Crisp bright inner scan border
        edge_pen = QPen(grad, 2.5)
        edge_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(edge_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect, 12.0, 12.0)

        # Compact top-center badge pill
        pill_text = f"J.U.D.E. · {self._label}"
        font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        pill_w = min(w - 28.0, float(fm.horizontalAdvance(pill_text) + 22))
        if pill_w >= 80.0 and h >= 50.0:
            pill_h = 24.0
            pill_rect = QRectF((w - pill_w) / 2.0, 12.0, pill_w, pill_h)
            pill_path = QPainterPath()
            pill_path.addRoundedRect(pill_rect, 12.0, 12.0)
            painter.fillPath(pill_path, QColor(15, 23, 42, 225))
            painter.setPen(QPen(QColor(56, 189, 248, 210), 1.2))
            painter.drawPath(pill_path)
            painter.setPen(QColor("#F8FAFC"))
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, pill_text)
