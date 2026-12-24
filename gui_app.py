"""Modern Graphical User Interface for Etix Checker using CustomTkinter with Slate-Indigo 3D Card theme."""

from __future__ import annotations

import asyncio
import dataclasses
import math
import os
import queue
import re
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


def _handle_uncaught_exception(exc_type, exc_value, exc_traceback) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return

    import traceback
    from datetime import datetime
    tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback))

    crash_log = Path("logs") / "gui_crash.log"
    try:
        crash_log.parent.mkdir(parents=True, exist_ok=True)
        with open(crash_log, "a", encoding="utf-8") as f:
            f.write(f"\n[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] UNCAUGHT GUI EXCEPTION:\n{tb_str}\n")
    except Exception:
        pass

    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(
            0,
            f"Произошла непредвиденная ошибка в работе Etix Checker:\n\n{exc_value}\n\nПодробный отчет записан в:\n{crash_log.resolve()}",
            "Etix Checker 2026 — Ошибка GUI",
            0x10 | 0x0,  # MB_ICONERROR | MB_OK
        )
    except Exception:
        pass


APP_USER_MODEL_ID = "EtixChecker.AdsPower.GUI.2026"
APP_ICON_PATH = Path(__file__).resolve().parent / "icons" / "etix_robot_round.ico"


def _set_windows_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """
    Assign an explicit Windows AppUserModelID before creating the Tk root window
    so the Windows Taskbar displays the Etix Checker icon instead of the generic Python icon.
    """
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(app_id)
        return True
    except Exception:
        return False


def _apply_win32_taskbar_icon(hwnd: int, icon_path: Path) -> List[int]:
    """
    Set both ICON_BIG (taskbar / Alt+Tab) and ICON_SMALL (title bar) on a valid Win32 HWND.
    Strictly ignores hwnd == 0 (HWND_DESKTOP) to avoid desktop/DWM issues.
    """
    if not sys.platform.startswith("win") or not hwnd or hwnd <= 0 or not icon_path.exists():
        return []
    try:
        import ctypes
        user32 = ctypes.windll.user32
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        WM_SETICON = 0x0080
        ICON_SMALL = 0
        ICON_BIG = 1
        SM_CXICON = 11
        SM_CYICON = 12
        SM_CXSMICON = 49
        SM_CYSMICON = 50

        big_w = user32.GetSystemMetrics(SM_CXICON) or 32
        big_h = user32.GetSystemMetrics(SM_CYICON) or 32
        small_w = user32.GetSystemMetrics(SM_CXSMICON) or 16
        small_h = user32.GetSystemMetrics(SM_CYSMICON) or 16

        icon_str = str(icon_path.resolve())
        hicons: List[int] = []

        hicon_big = user32.LoadImageW(None, icon_str, IMAGE_ICON, big_w, big_h, LR_LOADFROMFILE)
        if hicon_big:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
            hicons.append(hicon_big)

        hicon_small = user32.LoadImageW(None, icon_str, IMAGE_ICON, small_w, small_h, LR_LOADFROMFILE)
        if hicon_small:
            user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
            hicons.append(hicon_small)

        return hicons
    except Exception:
        return []


if __name__ == "__main__":
    sys.excepthook = _handle_uncaught_exception
    _set_windows_app_user_model_id()

import customtkinter as ctk
import pandas as pd
from tkinter import filedialog, messagebox

from src.adspower.backup_service import ProfileBackupService
from src.storage.mars_proxies import MarsProxiesClient
from src.storage.proxy_manager import ProxyManager, ProxyCheckResult
from src.adspower.client import AdsPowerClient
from src.adspower.profile_manager import AdsPowerProfileManager
from src.config.settings import (
    AppConfig,
    CONFIG,
    MIN_SAFE_DELAYS,
    estimate_check_duration_seconds,
    reload_config,
    save_delays_to_dotenv,
    validate_and_clamp_delay,
)
from src.domain.enums import ShowStatus
from src.domain.models import CheckResult, Show
from src.etix.checker import EtixCheckEngine
from src.utils.logger import LOGGER
from src.utils.updater import UpdateService, VersionInfo

# Configure appearance
ctk.set_appearance_mode("dark")
ctk.set_default_color_theme("blue")

# Design Tokens (Slate-Navy / Indigo Gradient Palette)
FONT_FAMILY = "Segoe UI"
COLOR_BG = "#0b0f19"              # Main window background (Deep Space)
COLOR_CARD = "#121829"            # Primary card surface
COLOR_CARD_BORDER = "#1e293b"     # Card border outline
COLOR_CARD_INNER = "#182038"      # Inner nested item surface
COLOR_CARD_INNER_HOVER = "#202c4c"
COLOR_TEXT_PRIMARY = "#f8fafc"    # Bright text
COLOR_TEXT_MUTED = "#94a3b8"      # Muted subtext
COLOR_TEXT_ACCENT = "#818cf8"     # Indigo text

# Button Styling (Indigo Gradient Inspired)
COLOR_BTN_PRIMARY = "#4338ca"     # Deep Indigo
COLOR_BTN_PRIMARY_HOVER = "#4f46e5"
COLOR_BTN_SEC = "#1e293b"         # Dark slate
COLOR_BTN_SEC_HOVER = "#2a374f"
COLOR_BTN_SEC_BORDER = "#334155"

# Status Badges Colors (bg, text, border)
STATUS_COLORS = {
    ShowStatus.OK: {"bg": "#064e3b", "text": "#34d399", "border": "#059669"},
    ShowStatus.PARTIAL: {"bg": "#78350f", "text": "#fbbf24", "border": "#d97706"},
    ShowStatus.SOLD_OUT: {"bg": "#7f1d1d", "text": "#f87171", "border": "#dc2626"},
    ShowStatus.ENDED: {"bg": "#374151", "text": "#9ca3af", "border": "#4b5563"},
    ShowStatus.BLOCKED: {"bg": "#581c87", "text": "#c084fc", "border": "#9333ea"},
    ShowStatus.FAILED: {"bg": "#881337", "text": "#fb7185", "border": "#e11d48"},
    ShowStatus.IN_FLIGHT: {"bg": "#1e3a8a", "text": "#60a5fa", "border": "#2563eb"},
    ShowStatus.PENDING: {"bg": "#1e293b", "text": "#94a3b8", "border": "#334155"},
}


class ShowCardWidget(ctk.CTkFrame):
    """Modern card item representing a single monitored event with selection checkbox."""

    def __init__(
        self,
        master,
        show: Show,
        on_toggle: Optional[Callable[[], None]] = None,
        initial_checked: bool = True,
        **kwargs,
    ):
        super().__init__(
            master,
            fg_color=COLOR_CARD_INNER,
            border_color="#263352",
            border_width=1,
            corner_radius=10,
            **kwargs,
        )
        self.show = show
        self.on_toggle = on_toggle
        self._is_checked = ctk.BooleanVar(value=initial_checked)
        self._build_card()
        self._update_appearance()

    @property
    def is_selected(self) -> bool:
        """Whether this show is marked for checking."""
        return bool(self._is_checked.get())

    def set_selected(self, val: bool, trigger_callback: bool = True) -> None:
        """Programmatically set checkbox state."""
        self._is_checked.set(val)
        self._update_appearance()
        if trigger_callback and self.on_toggle:
            self.on_toggle()

    def _on_check_changed(self) -> None:
        """Internal callback when user clicks checkbox."""
        self._update_appearance()
        if self.on_toggle:
            self.on_toggle()

    def _update_appearance(self) -> None:
        """Visually reflect enabled/disabled state of card."""
        if self.is_selected:
            self.configure(fg_color=COLOR_CARD_INNER, border_color="#263352")
            if hasattr(self, "lbl_name"):
                self.lbl_name.configure(text_color=COLOR_TEXT_PRIMARY)
        else:
            self.configure(fg_color="#0e1424", border_color="#182033")
            if hasattr(self, "lbl_name"):
                self.lbl_name.configure(text_color="#64748b")

    def _build_card(self):
        # Far-left section: Selection Checkbox
        self.chk_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.chk_frame.pack(side="left", padx=(14, 0), pady=10)

        self.chk_select = ctk.CTkCheckBox(
            self.chk_frame,
            text="",
            variable=self._is_checked,
            width=22,
            checkbox_width=20,
            checkbox_height=20,
            corner_radius=5,
            border_width=2,
            border_color="#475569",
            fg_color=COLOR_BTN_PRIMARY,
            hover_color=COLOR_BTN_PRIMARY_HOVER,
            checkmark_color="#ffffff",
            command=self._on_check_changed,
        )
        self.chk_select.pack(anchor="center")

        # Left section: Icon + Event info
        self.left_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.left_frame.pack(side="left", fill="both", expand=True, padx=(8, 14), pady=10)

        title_frame = ctk.CTkFrame(self.left_frame, fg_color="transparent")
        title_frame.pack(fill="x", anchor="w")

        self.lbl_icon = ctk.CTkLabel(
            title_frame,
            text="🎟️",
            font=ctk.CTkFont(size=14),
        )
        self.lbl_icon.pack(side="left", padx=(0, 6))

        self.lbl_name = ctk.CTkLabel(
            title_frame,
            text=self.show.name,
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
            anchor="w",
        )
        self.lbl_name.pack(side="left", fill="x")

        # Subtitle details (Target & ticket index)
        sub_info = f"Цель: {self.show.target_total} шт. • Лимит: {self.show.max_per_order}"
        if self.show.ticket_index:
            sub_info += f" • Тип билета #{self.show.ticket_index}"

        self.lbl_sub = ctk.CTkLabel(
            self.left_frame,
            text=sub_info,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLOR_TEXT_MUTED,
            anchor="w",
        )
        self.lbl_sub.pack(fill="x", anchor="w", pady=(2, 0))

        # Center section: Progress Bar & Reserved Count
        self.center_frame = ctk.CTkFrame(self, fg_color="transparent", width=180)
        self.center_frame.pack(side="left", padx=12, pady=10)

        self.lbl_count = ctk.CTkLabel(
            self.center_frame,
            text=f"0 / {self.show.target_total}",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color=COLOR_TEXT_MUTED,
        )
        self.lbl_count.pack(anchor="center")

        self.progress_bar = ctk.CTkProgressBar(
            self.center_frame,
            width=160,
            height=6,
            corner_radius=3,
            fg_color="#0f172a",
            progress_color="#6366f1",
        )
        self.progress_bar.set(0.0)
        self.progress_bar.pack(anchor="center", pady=(4, 0))

        # Right section: Status Badge
        self.right_frame = ctk.CTkFrame(self, fg_color="transparent", width=140)
        self.right_frame.pack(side="right", padx=14, pady=10)

        self.lbl_status = ctk.CTkLabel(
            self.right_frame,
            text="PENDING",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#94a3b8",
            fg_color="#1e293b",
            corner_radius=6,
            width=100,
            height=26,
        )
        self.lbl_status.pack(anchor="e")

    def update_result(self, res: CheckResult):
        """Update card state with check outcome."""
        color_info = STATUS_COLORS.get(res.status, STATUS_COLORS[ShowStatus.PENDING])
        self.lbl_status.configure(
            text=res.status.value,
            text_color=color_info["text"],
            fg_color=color_info["bg"],
        )

        ratio = 0.0
        if res.target > 0:
            ratio = min(1.0, max(0.0, res.reserved / res.target))

        self.lbl_count.configure(
            text=f"{res.reserved} / {res.target}",
            text_color=COLOR_TEXT_PRIMARY if res.reserved > 0 else COLOR_TEXT_MUTED,
        )

        # Progress bar color logic
        if res.status == ShowStatus.OK:
            self.progress_bar.configure(progress_color="#10b981")
            self.progress_bar.set(1.0)
        elif res.status == ShowStatus.PARTIAL:
            self.progress_bar.configure(progress_color="#f59e0b")
            self.progress_bar.set(ratio)
        elif res.status in (ShowStatus.SOLD_OUT, ShowStatus.ENDED, ShowStatus.BLOCKED, ShowStatus.FAILED):
            self.progress_bar.configure(progress_color="#ef4444")
            self.progress_bar.set(ratio)
        else:
            self.progress_bar.set(ratio)

        if res.details:
            self.lbl_sub.configure(text=f"{res.details}")


def parse_blocked_profiles(file_path: Path) -> List[Dict[str, str]]:
    """Parse data/blocked_profiles.txt entries into structured dicts."""
    if not file_path.exists():
        return []
    records = []
    # Format: [2026-11-06 14:22:27] Profile: Profile #01 (ID: u1) | Proxy: 1.1.1.1:8000 | Reason: DataDome Blocked
    pattern = re.compile(
        r"^\[(?P<timestamp>[^\]]+)\]\s+Profile:\s*(?P<name>.*?)\s+\(ID:\s*(?P<user_id>[^\)]+)\)\s+\|\s+Proxy:\s*(?P<proxy>[^\|]+)\s+\|\s+Reason:\s*(?P<reason>.*)$"
    )
    try:
        for line in file_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            m = pattern.match(line)
            if m:
                records.append(m.groupdict())
            else:
                id_m = re.search(r"\(ID:\s*([^\)]+)\)", line)
                uid = id_m.group(1) if id_m else ""
                records.append({
                    "timestamp": "",
                    "name": "",
                    "user_id": uid,
                    "proxy": "",
                    "reason": line,
                })
    except Exception as exc:
        LOGGER.warning(f"Error reading blocked profiles file {file_path}: {exc}")
    return records


class BlockedProfilesModal(ctk.CTkToplevel):
    """Modern modal dialog displaying blocked AdsPower profiles with 1-click ID copy."""

    def __init__(
        self,
        parent: ctk.CTk,
        file_path: Path = Path("data/blocked_profiles.txt"),
        on_clear_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.file_path = file_path
        self.on_clear_callback = on_clear_callback
        self.title("Заблокированные профили AdsPower")
        self.geometry("860x680")
        self.minsize(740, 520)
        self.configure(fg_color=COLOR_BG)

        self.transient(parent)
        self.after(50, self._center_on_parent)

        self.unique_ids: List[str] = []
        self._build_ui()
        self._load_data()

    def _center_on_parent(self) -> None:
        try:
            self.update_idletasks()
            pw = self.master.winfo_width()
            ph = self.master.winfo_height()
            px = self.master.winfo_x()
            py = self.master.winfo_y()
            w = self.winfo_width()
            h = self.winfo_height()
            x = px + max(0, (pw - w) // 2)
            y = py + max(0, (ph - h) // 2)
            self.geometry(f"{w}x{h}+{x}+{y}")
            self.lift()
            self.focus_set()
        except Exception:
            pass

    def _build_ui(self) -> None:
        # Header Card
        self.header_card = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=12,
        )
        self.header_card.pack(fill="x", padx=16, pady=(16, 10))

        header_inner = ctk.CTkFrame(self.header_card, fg_color="transparent")
        header_inner.pack(fill="x", padx=16, pady=12)

        lbl_title = ctk.CTkLabel(
            header_inner,
            text="🚫  Заблокированные профили AdsPower",
            font=ctk.CTkFont(family=FONT_FAMILY, size=16, weight="bold"),
            text_color="#f87171",
        )
        lbl_title.pack(anchor="w")

        lbl_subtitle = ctk.CTkLabel(
            header_inner,
            text="Профили, заблокированные защитой DataDome. Скопируйте ID в 1 клик для поиска и обновления в AdsPower.",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLOR_TEXT_MUTED,
        )
        lbl_subtitle.pack(anchor="w", pady=(2, 0))

        # IDs Card (Copy in 1 Click)
        self.ids_card = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=12,
        )
        self.ids_card.pack(fill="x", padx=16, pady=(0, 10))

        ids_header = ctk.CTkFrame(self.ids_card, fg_color="transparent")
        ids_header.pack(fill="x", padx=16, pady=(12, 6))

        lbl_ids_title = ctk.CTkLabel(
            ids_header,
            text="📋  User ID профилей (по одному на строку — готово для вставки в фильтр AdsPower):",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
        )
        lbl_ids_title.pack(side="left")

        self.btn_copy = ctk.CTkButton(
            ids_header,
            text="📋 Скопировать все ID",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            fg_color=COLOR_BTN_PRIMARY,
            hover_color=COLOR_BTN_PRIMARY_HOVER,
            height=30,
            corner_radius=6,
            command=self._on_copy_clicked,
        )
        self.btn_copy.pack(side="right")

        self.txt_ids = ctk.CTkTextbox(
            self.ids_card,
            height=100,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#0b0f19",
            text_color="#f8fafc",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            wrap="none",
        )
        self.txt_ids.pack(fill="x", padx=16, pady=(0, 12))

        # Details Table Card
        self.details_card = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=12,
        )
        self.details_card.pack(fill="both", expand=True, padx=16, pady=(0, 12))

        # Header for columns
        table_hdr = ctk.CTkFrame(self.details_card, fg_color="#182038", corner_radius=6)
        table_hdr.pack(fill="x", padx=12, pady=(10, 4))

        ctk.CTkLabel(table_hdr, text="User ID", width=110, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"), text_color="#cbd5e1").pack(side="left", padx=8, pady=6)
        ctk.CTkLabel(table_hdr, text="Имя профиля", width=180, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"), text_color="#cbd5e1").pack(side="left", padx=8, pady=6)
        ctk.CTkLabel(table_hdr, text="Прокси", width=170, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"), text_color="#cbd5e1").pack(side="left", padx=8, pady=6)
        ctk.CTkLabel(table_hdr, text="Причина блокировки", width=180, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"), text_color="#cbd5e1").pack(side="left", padx=8, pady=6)
        ctk.CTkLabel(table_hdr, text="Время", width=130, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"), text_color="#cbd5e1").pack(side="left", padx=8, pady=6)

        self.scroll_details = ctk.CTkScrollableFrame(
            self.details_card,
            fg_color="transparent",
        )
        self.scroll_details.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        # Bottom Action Bar
        bottom_bar = ctk.CTkFrame(self, fg_color="transparent")
        bottom_bar.pack(fill="x", padx=16, pady=(0, 16))

        self.btn_open_file = ctk.CTkButton(
            bottom_bar,
            text="📂  Открыть файл",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            fg_color="#1e293b",
            hover_color="#334155",
            height=32,
            corner_radius=6,
            command=self._on_open_file_clicked,
        )
        self.btn_open_file.pack(side="left", padx=(0, 8))

        self.btn_clear_list = ctk.CTkButton(
            bottom_bar,
            text="🗑️  Очистить журнал",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12),
            fg_color="#3f1319",
            hover_color="#5f1d27",
            text_color="#f87171",
            height=32,
            corner_radius=6,
            command=self._on_clear_clicked,
        )
        self.btn_clear_list.pack(side="left")

        self.btn_close = ctk.CTkButton(
            bottom_bar,
            text="Закрыть",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            fg_color="#1e293b",
            hover_color="#334155",
            height=32,
            corner_radius=6,
            command=self.destroy,
        )
        self.btn_close.pack(side="right")

    def _load_data(self) -> None:
        records = parse_blocked_profiles(self.file_path)
        unique_ids = []
        seen = set()
        for r in records:
            uid = r.get("user_id", "").strip()
            if uid and uid not in seen:
                seen.add(uid)
                unique_ids.append(uid)

        self.unique_ids = unique_ids

        self.txt_ids.configure(state="normal")
        self.txt_ids.delete("1.0", "end")
        if unique_ids:
            self.txt_ids.insert("1.0", "\n".join(unique_ids))
            self.btn_copy.configure(state="normal", text=f"📋 Скопировать все ID ({len(unique_ids)})")
        else:
            self.txt_ids.insert("1.0", "— Список пуст. Заблокированных профилей нет —")
            self.btn_copy.configure(state="disabled", text="📋 Скопировать все ID (0)")
        self.txt_ids.configure(state="disabled")

        for widget in self.scroll_details.winfo_children():
            widget.destroy()

        if not records:
            lbl_empty = ctk.CTkLabel(
                self.scroll_details,
                text="✅ Заблокированных профилей не обнаружено. Все профили чисты!",
                font=ctk.CTkFont(family=FONT_FAMILY, size=13),
                text_color="#10b981",
            )
            lbl_empty.pack(pady=28)
            return

        for idx, r in enumerate(reversed(records)):
            row_bg = "#182038" if idx % 2 == 0 else "#121829"
            row_frame = ctk.CTkFrame(self.scroll_details, fg_color=row_bg, corner_radius=6)
            row_frame.pack(fill="x", pady=2, padx=4)

            ctk.CTkLabel(row_frame, text=r.get("user_id", ""), width=110, anchor="w", font=ctk.CTkFont(family="Consolas", size=11, weight="bold"), text_color="#f87171").pack(side="left", padx=8, pady=5)
            ctk.CTkLabel(row_frame, text=r.get("name", ""), width=180, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=11), text_color="#f8fafc").pack(side="left", padx=8, pady=5)
            ctk.CTkLabel(row_frame, text=r.get("proxy", ""), width=170, anchor="w", font=ctk.CTkFont(family="Consolas", size=11), text_color="#94a3b8").pack(side="left", padx=8, pady=5)
            ctk.CTkLabel(row_frame, text=r.get("reason", ""), width=180, anchor="w", font=ctk.CTkFont(family=FONT_FAMILY, size=10), text_color="#fbbf24").pack(side="left", padx=8, pady=5)
            ctk.CTkLabel(row_frame, text=r.get("timestamp", ""), width=130, anchor="w", font=ctk.CTkFont(family="Consolas", size=10), text_color="#64748b").pack(side="left", padx=8, pady=5)

    def _on_copy_clicked(self) -> None:
        if not self.unique_ids:
            return
        text = "\n".join(self.unique_ids)
        self.clipboard_clear()
        self.clipboard_append(text)
        self.btn_copy.configure(text=f"✓ Скопировано в буфер! ({len(self.unique_ids)} ID)", fg_color="#059669")
        self.after(2500, lambda: self.btn_copy.configure(text=f"📋 Скопировать все ID ({len(self.unique_ids)})", fg_color=COLOR_BTN_PRIMARY))

    def _on_open_file_clicked(self) -> None:
        if not self.file_path.exists():
            messagebox.showwarning("Файл не найден", f"Файл {self.file_path} еще не создан.")
            return
        os.startfile(self.file_path)

    def _on_clear_clicked(self) -> None:
        if not self.file_path.exists():
            return
        if not messagebox.askyesno("Очистить список?", "Вы уверены, что хотите очистить журнал заблокированных профилей?"):
            return
        try:
            with open(self.file_path, "w", encoding="utf-8") as f:
                f.write("")
            self._load_data()
            if self.on_clear_callback:
                self.on_clear_callback()
            messagebox.showinfo("Очищено", "Журнал заблокированных профилей успешно очищен.")
        except Exception as exc:
            messagebox.showerror("Ошибка", f"Не удалось очистить файл: {exc}")


class EtixGuiApp(ctk.CTk):
    """Modern Dark Card Dashboard for Etix Checker."""

    def __init__(self) -> None:
        _set_windows_app_user_model_id()
        super().__init__()
        self.title("Etix Checker 2026 — AdsPower Edition")
        self.geometry("1020x760")
        self.minsize(900, 640)
        self.configure(fg_color=COLOR_BG)
        self._win_hicons: List[int] = []

        self._apply_window_icon()
        # Re-apply after CustomTkinter's internal 200ms titlebar icon timer & window realization
        self.after(250, self._apply_window_icon)

        self.event_queue: queue.Queue = queue.Queue()
        self.is_running = False
        self.client = AdsPowerClient(base_url=CONFIG.adspower_api_url)
        self.profile_manager = AdsPowerProfileManager(client=self.client)
        self.backup_service = ProfileBackupService()
        self.update_service = UpdateService()
        self.proxy_manager = ProxyManager(
            good_proxies_file=CONFIG.good_proxies_file,
            bad_proxies_file=CONFIG.bad_proxies_file,
        )
        self.current_group_name: str = CONFIG.adspower_group_name
        self.show_cards: Dict[str, ShowCardWidget] = {}

        self._build_ui()
        self._load_shows_preview()
        self._check_adspower_status_async()
        self._update_blocked_badge()
        self._refresh_proxy_tab_data()
        self._poll_queue()
        self.after(450, self._show_whats_new_if_needed)

    def _apply_window_icon(self) -> None:
        """Apply Etix Checker .ico to window titlebar, child dialogs, and Windows Taskbar."""
        icon_file = APP_ICON_PATH if APP_ICON_PATH.exists() else Path("icons/etix_robot_round.ico")
        if not icon_file.exists():
            return
        icon_str = str(icon_file.resolve())
        try:
            self.iconbitmap(default=icon_str)
        except Exception:
            pass
        try:
            self.iconbitmap(icon_str)
        except Exception:
            pass
        if sys.platform.startswith("win"):
            try:
                import ctypes
                self.update_idletasks()
                wid = self.winfo_id()
                if wid:
                    hwnd = ctypes.windll.user32.GetParent(wid) or wid
                    if hwnd and hwnd > 0:
                        hicons = _apply_win32_taskbar_icon(hwnd, icon_file)
                        if hicons:
                            self._win_hicons = hicons
            except Exception:
                pass

    def _show_whats_new_if_needed(self) -> None:
        """Show a one-time 'What's New' dialog on first launch after an update."""
        try:
            notes = self.update_service.get_unseen_release_notes()
            if not notes:
                return
            self.update_service.mark_release_notes_seen(notes)
            self._log(f"📋 Что нового в текущей версии:\n{notes}")
            messagebox.showinfo(
                "Что нового в обновлении",
                f"🎉 Программа обновлена!\n\nЧто нового:\n{notes}",
            )
        except Exception as exc:
            LOGGER.debug(f"Failed to show what's new dialog: {exc}")

    def _build_ui(self) -> None:
        # 1. Top Header Card (Inspired by 3D Card Design)
        self.header_card = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=14,
        )
        self.header_card.pack(fill="x", padx=20, pady=(16, 10))

        header_inner = ctk.CTkFrame(self.header_card, fg_color="transparent")
        header_inner.pack(fill="x", padx=18, pady=14)

        # Title & Subtitle with Icon
        title_left = ctk.CTkFrame(header_inner, fg_color="transparent")
        title_left.pack(side="left", fill="both", expand=True)

        title_row = ctk.CTkFrame(title_left, fg_color="transparent")
        title_row.pack(anchor="w")

        self.badge_tag = ctk.CTkLabel(
            title_row,
            text="✨ CDP 2026",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10, weight="bold"),
            text_color="#818cf8",
            fg_color="#1e1b4b",
            corner_radius=6,
            padx=6,
            pady=2,
        )
        self.badge_tag.pack(side="left", padx=(0, 8))

        self.lbl_title = ctk.CTkLabel(
            title_row,
            text="Etix Checker — AdsPower CDP Edition",
            font=ctk.CTkFont(family=FONT_FAMILY, size=17, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
        )
        self.lbl_title.pack(side="left")

        # AdsPower Status indicator with glowing pill
        self.adspower_pill = ctk.CTkFrame(
            header_inner,
            fg_color="#182038",
            border_color="#263352",
            border_width=1,
            corner_radius=8,
        )
        self.adspower_pill.pack(side="right", padx=(6, 0))

        # AdsPower Group/Folder Dropdown Selector
        self.group_frame = ctk.CTkFrame(
            header_inner,
            fg_color="#182038",
            border_color="#263352",
            border_width=1,
            corner_radius=8,
        )
        self.group_frame.pack(side="right", padx=(6, 6))

        self.lbl_group_icon = ctk.CTkLabel(
            self.group_frame,
            text="📁 Папка:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color=COLOR_TEXT_MUTED,
        )
        self.lbl_group_icon.pack(side="left", padx=(10, 6), pady=6)

        self.combo_group = ctk.CTkOptionMenu(
            self.group_frame,
            values=[CONFIG.adspower_group_name],
            command=self._on_group_selected,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            dropdown_font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            fg_color="#202c4c",
            button_color="#2a374f",
            button_hover_color="#334155",
            text_color="#f8fafc",
            dropdown_fg_color="#121829",
            dropdown_hover_color="#1e293b",
            dropdown_text_color="#f8fafc",
            width=230,
            height=28,
            corner_radius=6,
        )
        self.combo_group.set(CONFIG.adspower_group_name)
        self.combo_group.pack(side="left", padx=(0, 8), pady=6)

        self.lbl_adspower_dot = ctk.CTkLabel(
            self.adspower_pill,
            text="●",
            font=ctk.CTkFont(size=14),
            text_color="#f59e0b",
        )
        self.lbl_adspower_dot.pack(side="left", padx=(10, 4), pady=6)

        self.lbl_adspower = ctk.CTkLabel(
            self.adspower_pill,
            text="AdsPower: Проверка...",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color=COLOR_TEXT_MUTED,
        )
        self.lbl_adspower.pack(side="left", padx=(0, 10), pady=6)

        # 2. Metric Stat Badges Bar (Modern SaaS Top Dashboard matching mockup)
        self.stats_bar = ctk.CTkFrame(self, fg_color="transparent")
        self.stats_bar.pack(fill="x", padx=20, pady=(0, 10))

        self.stat_shows = self._create_events_card(self.stats_bar)
        self.stat_shows.pack(side="left", padx=(0, 6))

        self.stat_reserved = self._create_tickets_card(self.stats_bar)
        self.stat_reserved.pack(side="left", padx=6)

        self.stat_workers = self._create_workers_card(self.stats_bar)
        self.stat_workers.pack(side="left", padx=6)

        self.stat_status = self._create_status_card(self.stats_bar)
        self.stat_status.pack(side="left", padx=6)

        self.stat_proxies = self._create_proxies_card(self.stats_bar)
        self.stat_proxies.pack(side="left", padx=6)

        # 3. Action Toolbar (Variant 1: Clean Toolbar + Tools Dropdown Menu)
        self.btn_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.btn_frame.pack(fill="x", padx=20, pady=(0, 12))

        # Primary Start Button (Indigo gradient style)
        self.btn_start = ctk.CTkButton(
            self.btn_frame,
            text="▶  Запустить проверку",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            fg_color=COLOR_BTN_PRIMARY,
            hover_color=COLOR_BTN_PRIMARY_HOVER,
            text_color="#ffffff",
            height=38,
            corner_radius=8,
            command=self._on_start_clicked,
        )
        self.btn_start.pack(side="left", padx=(0, 8))

        # Core Data & Results Buttons
        self.btn_shows = self._create_action_btn("📄  shows.csv", lambda: self._open_file(CONFIG.shows_csv))
        self.btn_shows.pack(side="left", padx=6)

        self.btn_report = self._create_action_btn("📊  report.csv", lambda: self._open_file(Path("report.csv")))
        self.btn_report.pack(side="left", padx=6)

        self.btn_blocked = self._create_action_btn("🚫  Заблокированные (0)", self._show_blocked_profiles_modal)
        self.btn_blocked.pack(side="left", padx=6)

        # Tools Dropdown Menu (Right aligned)
        self.combo_tools = ctk.CTkOptionMenu(
            self.btn_frame,
            values=[
                "💾  Бэкап профилей AdsPower",
                "📁  Открыть папку с логами",
                "📦  Собрать ZIP-архив логов",
                "🔄  Проверить обновления",
                "⏪  Откатить версию программы",
            ],
            command=self._on_tool_selected,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            dropdown_font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            fg_color=COLOR_BTN_SEC,
            button_color=COLOR_BTN_SEC_BORDER,
            button_hover_color=COLOR_BTN_SEC_HOVER,
            text_color=COLOR_TEXT_PRIMARY,
            dropdown_fg_color="#121829",
            dropdown_hover_color="#1e293b",
            dropdown_text_color="#f8fafc",
            height=38,
            width=210,
            corner_radius=8,
        )
        self.combo_tools.set("⚙️  Инструменты ▾")
        self.combo_tools.pack(side="right", padx=(6, 0))

        # Proxy wrappers for background thread state/text configuration
        class _ToolBtnProxy:
            def __init__(self, combo: ctk.CTkOptionMenu):
                self._combo = combo
            def configure(self, state: Optional[str] = None, text: Optional[str] = None, **kwargs):
                if text and ("..." in text or "⏳" in text or "Завершено" in text):
                    try:
                        self._combo.set(text)
                    except Exception:
                        pass
                elif state == "normal":
                    try:
                        self._combo.set("⚙️  Инструменты ▾")
                    except Exception:
                        pass

        self.btn_backup = _ToolBtnProxy(self.combo_tools)
        self.btn_logs = _ToolBtnProxy(self.combo_tools)
        self.btn_collect_logs = _ToolBtnProxy(self.combo_tools)
        self.btn_updates = _ToolBtnProxy(self.combo_tools)
        self.btn_rollback = _ToolBtnProxy(self.combo_tools)

        # 4. Main Content Card with Tabs (Dashboard Cards vs Live Logs)
        self.main_card = ctk.CTkFrame(
            self,
            fg_color=COLOR_CARD,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=14,
        )
        self.main_card.pack(fill="both", expand=True, padx=20, pady=(0, 16))

        # Tabview
        self.tabview = ctk.CTkTabview(
            self.main_card,
            fg_color="transparent",
            segmented_button_fg_color="#0f172a",
            segmented_button_selected_color=COLOR_BTN_PRIMARY,
            segmented_button_selected_hover_color=COLOR_BTN_PRIMARY_HOVER,
            segmented_button_unselected_color="#182038",
            segmented_button_unselected_hover_color="#202c4c",
            text_color=COLOR_TEXT_PRIMARY,
            corner_radius=10,
        )
        self.tabview.pack(fill="both", expand=True, padx=12, pady=8)

        self.tab_dashboard = self.tabview.add("📊  Панель мониторинга")
        self.tab_logs = self.tabview.add("📜  Журнал событий (Лог)")
        self.tab_settings = self.tabview.add("⚙️  Настройки задержек")
        self.tab_proxies = self.tabview.add("🌐  Менеджер прокси")

        # Quick Selection Bar
        self.selection_bar = ctk.CTkFrame(self.tab_dashboard, fg_color="transparent")
        self.selection_bar.pack(fill="x", padx=6, pady=(4, 6))

        self.btn_select_all = ctk.CTkButton(
            self.selection_bar,
            text="✓  Выбрать все",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            fg_color="#1e293b",
            hover_color="#334155",
            border_color="#334155",
            border_width=1,
            text_color="#cbd5e1",
            height=28,
            corner_radius=6,
            command=self._on_select_all_clicked,
        )
        self.btn_select_all.pack(side="left", padx=(0, 6))

        self.btn_deselect_all = ctk.CTkButton(
            self.selection_bar,
            text="✕  Снять все",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            fg_color="#1e293b",
            hover_color="#334155",
            border_color="#334155",
            border_width=1,
            text_color="#94a3b8",
            height=28,
            corner_radius=6,
            command=self._on_deselect_all_clicked,
        )
        self.btn_deselect_all.pack(side="left", padx=6)

        self.lbl_selected_counter = ctk.CTkLabel(
            self.selection_bar,
            text="Выбрано: 0 из 0 событий",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLOR_TEXT_MUTED,
        )
        self.lbl_selected_counter.pack(side="right", padx=6)

        # Tab 1: Scrollable Show Cards
        self.scroll_shows = ctk.CTkScrollableFrame(
            self.tab_dashboard,
            fg_color="transparent",
        )
        self.scroll_shows.pack(fill="both", expand=True, padx=4, pady=4)

        # Tab 2: Terminal Logs View
        self.txt_log = ctk.CTkTextbox(
            self.tab_logs,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color="#0b0f19",
            text_color="#e2e8f0",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            wrap="none",
        )
        self.txt_log.pack(fill="both", expand=True, padx=4, pady=4)

        # Tab 3: Delays Configuration
        self._build_delays_tab()

        # Tab 4: Proxy Management & Pre-Flight
        self._build_proxies_tab()

    def _build_delays_tab(self) -> None:
        """Build user configuration interface for pipeline delays with hardware-enforced minimums."""
        scroll = ctk.CTkScrollableFrame(self.tab_settings, fg_color="transparent")
        scroll.pack(fill="both", expand=True, padx=8, pady=8)

        # 1. Info Banner Card
        banner = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD_INNER,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=10,
        )
        banner.pack(fill="x", pady=(0, 14), padx=4)

        b_inner = ctk.CTkFrame(banner, fg_color="transparent")
        b_inner.pack(fill="x", padx=16, pady=12)

        lbl_b_title = ctk.CTkLabel(
            b_inner,
            text="⚙️  Пользовательская калибровка задержек конвейера",
            font=ctk.CTkFont(family=FONT_FAMILY, size=14, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
        )
        lbl_b_title.pack(anchor="w")

        lbl_b_desc = ctk.CTkLabel(
            b_inner,
            text=(
                "Настройте интервалы навигации, паузы синхронизации React/MUI, сдвиги кликов и время удержания корзин.\n"
                "🛡️ Аппаратная защита: программа физически блокирует установку значений ниже безопасного порога (MIN_SAFE_DELAYS + 100 мс буфер)."
            ),
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color=COLOR_TEXT_MUTED,
            justify="left",
        )
        lbl_b_desc.pack(anchor="w", pady=(4, 0))

        # 2. Input Fields Grid
        grid_card = ctk.CTkFrame(
            scroll,
            fg_color=COLOR_CARD_INNER,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=10,
        )
        grid_card.pack(fill="x", pady=(0, 14), padx=4)

        g_inner = ctk.CTkFrame(grid_card, fg_color="transparent")
        g_inner.pack(fill="x", padx=16, pady=14)

        self.delay_entries: Dict[str, Any] = {}

        # Parameter 1: Batch Nav Delay
        self._create_range_delay_row(
            g_inner,
            row=0,
            label="1. Интервал навигации между воркерами (мс):",
            sub="Разнос старта браузеров во времени. Аппаратный минимум: 350 мс",
            key="batch_nav",
            default_val=CONFIG.batch_nav_delay_ms,
            min_val=MIN_SAFE_DELAYS["batch_nav_delay_ms"],
        )

        # Parameter 2: After Click Sleep
        self._create_range_delay_row(
            g_inner,
            row=1,
            label="2. Пауза после выбора количества (мс):",
            sub="Время для обновления состояния React/MUI combobox. Аппаратный минимум: 500 мс",
            key="after_click",
            default_val=CONFIG.after_click_sleep_ms,
            min_val=MIN_SAFE_DELAYS["after_click_sleep_ms"],
        )

        # Parameter 3: Add Tickets Stagger
        self._create_range_delay_row(
            g_inner,
            row=2,
            label="3. Сдвиг клика «Add Tickets» между воркерами (мс):",
            sub="Интервал параллельного добавления билетов в корзины. Аппаратный минимум: 900 мс",
            key="add_stagger",
            default_val=CONFIG.add_sequential_delay_ms,
            min_val=MIN_SAFE_DELAYS["add_sequential_delay_ms"],
        )

        # Parameter 4: Hold Duration
        self._create_single_delay_row(
            g_inner,
            row=3,
            label="4. Время удержания брони перед очисткой (сек):",
            sub="Пауза удержания зарезервированных билетов перед Clear Cart. Аппаратный минимум: 2.2 с",
            key="hold_seconds",
            default_val=CONFIG.delay_before_clear_carts_s,
            min_val=MIN_SAFE_DELAYS["delay_before_clear_carts_s"],
            unit="сек",
        )

        # Parameter 5: Clear Cart Stagger
        self._create_range_delay_row(
            g_inner,
            row=4,
            label="5. Сдвиг очистки корзин между воркерами (мс):",
            sub="Интервал освобождения инвентаря в корзинах. Аппаратный минимум: 400 мс",
            key="clear_stagger",
            default_val=CONFIG.clear_cart_stagger_ms,
            min_val=MIN_SAFE_DELAYS["clear_cart_stagger_ms"],
        )

        # Parameter 6: Navigation Timeout
        self._create_single_delay_row(
            g_inner,
            row=5,
            label="6. Таймаут загрузки страницы / прокси (мс):",
            sub="Максимальное ожидание ответа страницы перед Hot-Swap заменой. Аппаратный минимум: 12000 мс",
            key="nav_timeout",
            default_val=CONFIG.nav_timeout,
            min_val=MIN_SAFE_DELAYS["nav_timeout"],
            unit="мс",
        )

        # 3. Live Duration Estimator Badge
        est_card = ctk.CTkFrame(
            scroll,
            fg_color="#182038",
            border_color="#312e81",
            border_width=1,
            corner_radius=10,
        )
        est_card.pack(fill="x", pady=(0, 14), padx=4)

        est_inner = ctk.CTkFrame(est_card, fg_color="transparent")
        est_inner.pack(fill="x", padx=16, pady=10)

        self.lbl_est_duration = ctk.CTkLabel(
            est_inner,
            text="⏱  Ориентировочная скорость проверки 1 шоу (на 12 профилей): ~45.0 сек",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color="#818cf8",
        )
        self.lbl_est_duration.pack(side="left")

        # 4. Action Buttons (Save and Reset)
        btn_box = ctk.CTkFrame(scroll, fg_color="transparent")
        btn_box.pack(fill="x", padx=4, pady=6)

        btn_save = ctk.CTkButton(
            btn_box,
            text="💾  Сохранить настройки задержек",
            font=ctk.CTkFont(family=FONT_FAMILY, size=13, weight="bold"),
            fg_color=COLOR_BTN_PRIMARY,
            hover_color=COLOR_BTN_PRIMARY_HOVER,
            text_color="#ffffff",
            height=38,
            corner_radius=8,
            command=self._on_save_delays_clicked,
        )
        btn_save.pack(side="left", padx=(0, 10))

        btn_reset = ctk.CTkButton(
            btn_box,
            text="🔄  Сбросить по умолчанию",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            fg_color=COLOR_BTN_SEC,
            hover_color=COLOR_BTN_SEC_HOVER,
            border_color=COLOR_BTN_SEC_BORDER,
            border_width=1,
            text_color="#cbd5e1",
            height=38,
            corner_radius=8,
            command=self._on_reset_delays_clicked,
        )
        btn_reset.pack(side="left")

    def _create_range_delay_row(
        self,
        parent,
        row: int,
        label: str,
        sub: str,
        key: str,
        default_val: Tuple[int, int],
        min_val: float,
    ) -> None:
        row_frame = ctk.CTkFrame(parent, fg_color="transparent")
        row_frame.pack(fill="x", pady=8)

        left = ctk.CTkFrame(row_frame, fg_color="transparent")
        left.pack(side="left", fill="x", expand=True)

        lbl = ctk.CTkLabel(
            left,
            text=label,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
        )
        lbl.pack(anchor="w")

        lbl_sub = ctk.CTkLabel(
            left,
            text=sub,
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=COLOR_TEXT_MUTED,
        )
        lbl_sub.pack(anchor="w")

        right = ctk.CTkFrame(row_frame, fg_color="transparent")
        right.pack(side="right")

        ent_min = ctk.CTkEntry(
            right,
            width=70,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#0b0f19",
            border_color="#334155",
            justify="center",
        )
        ent_min.insert(0, str(default_val[0]))
        ent_min.pack(side="left", padx=4)

        lbl_dash = ctk.CTkLabel(right, text="—", font=ctk.CTkFont(size=12), text_color=COLOR_TEXT_MUTED)
        lbl_dash.pack(side="left")

        ent_max = ctk.CTkEntry(
            right,
            width=70,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#0b0f19",
            border_color="#334155",
            justify="center",
        )
        ent_max.insert(0, str(default_val[1]))
        ent_max.pack(side="left", padx=4)

        lbl_unit = ctk.CTkLabel(right, text="мс", font=ctk.CTkFont(size=11), text_color=COLOR_TEXT_MUTED)
        lbl_unit.pack(side="left", padx=(0, 4))

        self.delay_entries[key] = {
            "type": "range",
            "min_ent": ent_min,
            "max_ent": ent_max,
            "min_bound": min_val,
        }

    def _create_single_delay_row(
        self,
        parent,
        row: int,
        label: str,
        sub: str,
        key: str,
        default_val: float,
        min_val: float,
        unit: str,
    ) -> None:
        row_frame = ctk.CTkFrame(parent, fg_color="transparent")
        row_frame.pack(fill="x", pady=8)

        left = ctk.CTkFrame(row_frame, fg_color="transparent")
        left.pack(side="left", fill="x", expand=True)

        lbl = ctk.CTkLabel(
            left,
            text=label,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
        )
        lbl.pack(anchor="w")

        lbl_sub = ctk.CTkLabel(
            left,
            text=sub,
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=COLOR_TEXT_MUTED,
        )
        lbl_sub.pack(anchor="w")

        right = ctk.CTkFrame(row_frame, fg_color="transparent")
        right.pack(side="right")

        ent = ctk.CTkEntry(
            right,
            width=90,
            font=ctk.CTkFont(family="Consolas", size=12),
            fg_color="#0b0f19",
            border_color="#334155",
            justify="center",
        )
        ent.insert(0, str(default_val))
        ent.pack(side="left", padx=4)

        lbl_unit = ctk.CTkLabel(right, text=unit, font=ctk.CTkFont(size=11), text_color=COLOR_TEXT_MUTED)
        lbl_unit.pack(side="left", padx=(0, 4))

        self.delay_entries[key] = {
            "type": "single",
            "entry": ent,
            "min_bound": min_val,
        }

    def _on_save_delays_clicked(self) -> None:
        """Validate input values, clamp to MIN_SAFE_DELAYS, save to .env and reload CONFIG."""
        updates: Dict[str, Any] = {}
        had_auto_clamp = False

        try:
            # 1. batch_nav
            c = self.delay_entries["batch_nav"]
            lo = max(int(c["min_ent"].get().strip()), int(c["min_bound"]))
            hi = max(int(c["max_ent"].get().strip()), lo)
            if int(c["min_ent"].get().strip()) < c["min_bound"]:
                had_auto_clamp = True
            c["min_ent"].delete(0, "end")
            c["min_ent"].insert(0, str(lo))
            c["max_ent"].delete(0, "end")
            c["max_ent"].insert(0, str(hi))
            updates["ETIX_BATCH_NAV_DELAY_MS"] = f"{lo}-{hi}"

            # 2. after_click
            c = self.delay_entries["after_click"]
            lo = max(int(c["min_ent"].get().strip()), int(c["min_bound"]))
            hi = max(int(c["max_ent"].get().strip()), lo)
            if int(c["min_ent"].get().strip()) < c["min_bound"]:
                had_auto_clamp = True
            c["min_ent"].delete(0, "end")
            c["min_ent"].insert(0, str(lo))
            c["max_ent"].delete(0, "end")
            c["max_ent"].insert(0, str(hi))
            updates["ETIX_AFTER_CLICK_SLEEP_MS"] = f"{lo}-{hi}"

            # 3. add_stagger
            c = self.delay_entries["add_stagger"]
            lo = max(int(c["min_ent"].get().strip()), int(c["min_bound"]))
            hi = max(int(c["max_ent"].get().strip()), lo)
            if int(c["min_ent"].get().strip()) < c["min_bound"]:
                had_auto_clamp = True
            c["min_ent"].delete(0, "end")
            c["min_ent"].insert(0, str(lo))
            c["max_ent"].delete(0, "end")
            c["max_ent"].insert(0, str(hi))
            updates["ETIX_ADD_SEQUENTIAL_DELAY_MS"] = f"{lo}-{hi}"

            # 4. hold_seconds
            c = self.delay_entries["hold_seconds"]
            raw_s = float(c["entry"].get().strip())
            safe_s = max(raw_s, float(c["min_bound"]))
            if raw_s < c["min_bound"]:
                had_auto_clamp = True
            c["entry"].delete(0, "end")
            c["entry"].insert(0, f"{safe_s:.1f}")
            updates["ETIX_DELAY_BEFORE_CLEAR_CARTS_S"] = f"{safe_s:.1f}"

            # 5. clear_stagger
            c = self.delay_entries["clear_stagger"]
            lo = max(int(c["min_ent"].get().strip()), int(c["min_bound"]))
            hi = max(int(c["max_ent"].get().strip()), lo)
            if int(c["min_ent"].get().strip()) < c["min_bound"]:
                had_auto_clamp = True
            c["min_ent"].delete(0, "end")
            c["min_ent"].insert(0, str(lo))
            c["max_ent"].delete(0, "end")
            c["max_ent"].insert(0, str(hi))
            updates["ETIX_CLEAR_CART_STAGGER_MS"] = f"{lo}-{hi}"

            # 6. nav_timeout
            c = self.delay_entries["nav_timeout"]
            raw_t = int(c["entry"].get().strip())
            safe_t = max(raw_t, int(c["min_bound"]))
            if raw_t < c["min_bound"]:
                had_auto_clamp = True
            c["entry"].delete(0, "end")
            c["entry"].insert(0, str(safe_t))
            updates["ETIX_NAV_TIMEOUT"] = str(safe_t)

            # Persist and reload
            save_delays_to_dotenv(updates)
            global CONFIG
            CONFIG = reload_config()
            new_cfg = CONFIG

            est = estimate_check_duration_seconds(12, new_cfg)
            self.lbl_est_duration.configure(
                text=f"⏱  Ориентировочная скорость проверки 1 шоу (на 12 профилей): ~{est} сек"
            )

            clamp_note = "\n\n⚠️ Некоторые значения были автоматически скорректированы до безопасного минимума." if had_auto_clamp else ""
            messagebox.showinfo(
                "Настройки задержек",
                f"Настройки задержек успешно сохранены в .env и применены!{clamp_note}\n\nРасчетное время: ~{est} сек на шоу (12 профилей)."
            )
            self._log(f"⚙️ Сохранены новые задержки: {updates}")

        except Exception as exc:
            messagebox.showerror("Ошибка валидации", f"Некорректный формат чисел: {exc}")

    def _on_reset_delays_clicked(self) -> None:
        """Reset delays in UI to safe human defaults."""
        defaults = {
            "batch_nav": (600, 1100),
            "after_click": (500, 900),
            "add_stagger": (1000, 1800),
            "hold_seconds": 4.0,
            "clear_stagger": (600, 1000),
            "nav_timeout": 18000,
        }
        for k, v in defaults.items():
            ent_info = self.delay_entries.get(k)
            if not ent_info:
                continue
            if ent_info["type"] == "range":
                ent_info["min_ent"].delete(0, "end")
                ent_info["min_ent"].insert(0, str(v[0]))
                ent_info["max_ent"].delete(0, "end")
                ent_info["max_ent"].insert(0, str(v[1]))
            else:
                ent_info["entry"].delete(0, "end")
                ent_info["entry"].insert(0, str(v))

        self.lbl_est_duration.configure(
            text="⏱  Ориентировочная скорость проверки 1 шоу (на 12 профилей): ~45.0 сек"
        )

    def _create_metric_chip(self, parent, label: str, value: str) -> ctk.CTkFrame:
        """Create a sleek metric badge chip."""
        chip = ctk.CTkFrame(
            parent,
            fg_color=COLOR_CARD,
            border_color=COLOR_CARD_BORDER,
            border_width=1,
            corner_radius=8,
        )
        lbl_k = ctk.CTkLabel(
            chip,
            text=label,
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color=COLOR_TEXT_MUTED,
        )
        lbl_k.pack(anchor="w", padx=10, pady=(6, 0))

        lbl_v = ctk.CTkLabel(
            chip,
            text=value,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color=COLOR_TEXT_PRIMARY,
        )
        lbl_v.pack(anchor="w", padx=10, pady=(0, 6))
        chip.lbl_val = lbl_v
        return chip

    def _create_events_card(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        """Create compact modern Events stat card matching Figma/SaaS mockup."""
        card = ctk.CTkFrame(
            parent,
            fg_color="#121829",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            width=165,
            height=88,
        )
        card.pack_propagate(False)

        # Header: icon badge + title
        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(6, 2))

        badge = ctk.CTkFrame(
            hdr,
            fg_color="#083344",
            border_color="#0e7490",
            border_width=1,
            corner_radius=4,
            width=20,
            height=20,
        )
        badge.pack(side="left", padx=(0, 6))
        badge.pack_propagate(False)

        lbl_icon = ctk.CTkLabel(
            badge,
            text="🎟️",
            font=ctk.CTkFont(family="Segoe UI Emoji", size=10),
            text_color="#38bdf8",
        )
        lbl_icon.place(relx=0.5, rely=0.5, anchor="center")

        lbl_title = ctk.CTkLabel(
            hdr,
            text="Events",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#cbd5e1",
        )
        lbl_title.pack(side="left")

        # Value row: "0" + " / 0 Active"
        val_frame = ctk.CTkFrame(card, fg_color="transparent")
        val_frame.pack(fill="x", padx=10, pady=(0, 2))

        lbl_num = ctk.CTkLabel(
            val_frame,
            text="0",
            font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"),
            text_color="#ffffff",
        )
        lbl_num.pack(side="left")

        lbl_suffix = ctk.CTkLabel(
            val_frame,
            text=" / 0 Active",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color="#64748b",
        )
        lbl_suffix.pack(side="left", pady=(2, 0))

        # Bottom pill: "100% loaded"
        pill_frame = ctk.CTkFrame(
            card,
            fg_color="#082f49",
            border_color="#0284c7",
            border_width=1,
            corner_radius=6,
            height=18,
        )
        pill_frame.pack(anchor="w", padx=10, pady=(2, 6))

        lbl_pill = ctk.CTkLabel(
            pill_frame,
            text="0% loaded",
            font=ctk.CTkFont(family=FONT_FAMILY, size=9, weight="bold"),
            text_color="#38bdf8",
        )
        lbl_pill.pack(padx=6, pady=1)

        class _EventsValProxy:
            def __init__(self, num_lbl, suf_lbl, pill_lbl):
                self._num = num_lbl
                self._suf = suf_lbl
                self._pill = pill_lbl

            def configure(self, text: Optional[str] = None, **kwargs):
                if text is not None:
                    parts = re.findall(r"\d+", str(text))
                    if len(parts) >= 2:
                        cur, tot = int(parts[0]), int(parts[1])
                        self._num.configure(text=str(cur))
                        self._suf.configure(text=f" / {tot} Active")
                        pct = int(cur / max(1, tot) * 100)
                        self._pill.configure(text=f"{pct}% loaded")
                    elif len(parts) == 1:
                        self._num.configure(text=parts[0])
                        self._suf.configure(text=" Active")
                        self._pill.configure(text="Loaded")
                    else:
                        self._num.configure(text="0")
                        self._suf.configure(text=" / 0 Active")
                        self._pill.configure(text="0% loaded")

            def __getattr__(self, name):
                return getattr(self._num, name)

        card.lbl_val = _EventsValProxy(lbl_num, lbl_suffix, lbl_pill)
        return card

    def _create_tickets_card(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        """Create compact modern Tickets Carted hero card with glowing border and progress bar."""
        card = ctk.CTkFrame(
            parent,
            fg_color="#121829",
            border_color="#10b981",  # Vivid emerald hero border matching mockup
            border_width=2,
            corner_radius=8,
            width=165,
            height=88,
        )
        card.pack_propagate(False)

        # Header: icon badge + title
        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(6, 2))

        badge = ctk.CTkFrame(
            hdr,
            fg_color="#064e3b",
            border_color="#059669",
            border_width=1,
            corner_radius=4,
            width=20,
            height=20,
        )
        badge.pack(side="left", padx=(0, 6))
        badge.pack_propagate(False)

        lbl_icon = ctk.CTkLabel(
            badge,
            text="🎟️",
            font=ctk.CTkFont(family="Segoe UI Emoji", size=10),
            text_color="#34d399",
        )
        lbl_icon.place(relx=0.5, rely=0.5, anchor="center")

        lbl_title = ctk.CTkLabel(
            hdr,
            text="Tickets Carted",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#f8fafc",
        )
        lbl_title.pack(side="left")

        # Value row: "0 / 0"
        lbl_val = ctk.CTkLabel(
            card,
            text="0 / 0",
            font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"),
            text_color="#ffffff",
        )
        lbl_val.pack(anchor="w", padx=10, pady=(0, 2))

        # Bottom row: progress bar + percentage
        prog_row = ctk.CTkFrame(card, fg_color="transparent")
        prog_row.pack(fill="x", padx=10, pady=(2, 6))

        progress_bar = ctk.CTkProgressBar(
            prog_row,
            height=4,
            corner_radius=2,
            progress_color="#10b981",
            fg_color="#1e293b",
            border_width=0,
            width=95,
        )
        progress_bar.set(0.0)
        progress_bar.pack(side="left", fill="x", expand=True, padx=(0, 6))

        lbl_pct = ctk.CTkLabel(
            prog_row,
            text="0%",
            font=ctk.CTkFont(family=FONT_FAMILY, size=9, weight="bold"),
            text_color="#64748b",
        )
        lbl_pct.pack(side="right")

        class _TicketsValProxy:
            def __init__(self, val_lbl, bar, pct_lbl, card_ref):
                self._val = val_lbl
                self._bar = bar
                self._pct = pct_lbl
                self._card = card_ref

            def configure(self, text: Optional[str] = None, **kwargs):
                if text is not None:
                    parts = re.findall(r"\d+", str(text))
                    if len(parts) >= 2:
                        res, tgt = int(parts[0]), int(parts[1])
                        self._val.configure(text=f"{res} / {tgt}")
                        pct_f = res / max(1, tgt)
                        self._bar.set(pct_f)
                        pct_color = "#34d399" if res > 0 else "#64748b"
                        self._pct.configure(text=f"{int(pct_f * 100)}%", text_color=pct_color)
                        self._card.configure(border_color="#10b981", border_width=2)
                    else:
                        self._val.configure(text=str(text))

            def __getattr__(self, name):
                return getattr(self._val, name)

        card.lbl_val = _TicketsValProxy(lbl_val, progress_bar, lbl_pct, card)
        return card

    def _create_workers_card(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        """Create compact modern Active Workers card matching mockup."""
        card = ctk.CTkFrame(
            parent,
            fg_color="#121829",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            width=165,
            height=88,
        )
        card.pack_propagate(False)

        # Header: icon badge + title
        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(6, 2))

        badge = ctk.CTkFrame(
            hdr,
            fg_color="#2e1065",
            border_color="#7c3aed",
            border_width=1,
            corner_radius=4,
            width=20,
            height=20,
        )
        badge.pack(side="left", padx=(0, 6))
        badge.pack_propagate(False)

        lbl_icon = ctk.CTkLabel(
            badge,
            text="⚡",
            font=ctk.CTkFont(family="Segoe UI Emoji", size=10),
            text_color="#a78bfa",
        )
        lbl_icon.place(relx=0.5, rely=0.5, anchor="center")

        lbl_title = ctk.CTkLabel(
            hdr,
            text="Active Workers",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#cbd5e1",
        )
        lbl_title.pack(side="left")

        # Value row: "12 Profiles"
        val_frame = ctk.CTkFrame(card, fg_color="transparent")
        val_frame.pack(fill="x", padx=10, pady=(0, 2))

        lbl_num = ctk.CTkLabel(
            val_frame,
            text="—",
            font=ctk.CTkFont(family=FONT_FAMILY, size=18, weight="bold"),
            text_color="#ffffff",
        )
        lbl_num.pack(side="left")

        lbl_suffix = ctk.CTkLabel(
            val_frame,
            text=" Profiles",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color="#f8fafc",
        )
        lbl_suffix.pack(side="left", pady=(2, 0))

        # Bottom subtitle: "All synced & healthy"
        lbl_sub = ctk.CTkLabel(
            card,
            text="All synced & healthy",
            font=ctk.CTkFont(family=FONT_FAMILY, size=9),
            text_color="#64748b",
        )
        lbl_sub.pack(anchor="w", padx=10, pady=(2, 6))

        class _WorkersValProxy:
            def __init__(self, num_lbl, suf_lbl, sub_lbl):
                self._num = num_lbl
                self._suf = suf_lbl
                self._sub = sub_lbl

            def configure(self, text: Optional[str] = None, **kwargs):
                if text is not None:
                    s = str(text)
                    parts = re.findall(r"\d+", s)
                    if parts:
                        self._num.configure(text=parts[0])
                        self._suf.configure(text=" Profiles")
                        self._sub.configure(text="All synced & healthy", text_color="#64748b")
                    elif "Офлайн" in s or "Offline" in s:
                        self._num.configure(text="0")
                        self._suf.configure(text=" Profiles")
                        self._sub.configure(text="Offline / Disconnected", text_color="#f87171")
                    else:
                        self._num.configure(text=s)
                        self._suf.configure(text="")

            def __getattr__(self, name):
                return getattr(self._num, name)

        card.lbl_val = _WorkersValProxy(lbl_num, lbl_suffix, lbl_sub)
        return card

    def _create_status_card(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        """Create compact modern System Status card with dynamic capsule pill badge."""
        card = ctk.CTkFrame(
            parent,
            fg_color="#121829",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            width=165,
            height=88,
        )
        card.pack_propagate(False)

        # Header: title
        lbl_title = ctk.CTkLabel(
            card,
            text="System Status",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#cbd5e1",
        )
        lbl_title.pack(anchor="w", padx=10, pady=(6, 2))

        # Status Pill: (● Running)
        pill_frame = ctk.CTkFrame(
            card,
            fg_color="#064e3b",
            border_color="#059669",
            border_width=1,
            corner_radius=10,
            height=22,
        )
        pill_frame.pack(anchor="w", padx=10, pady=(0, 2))

        pill_inner = ctk.CTkFrame(pill_frame, fg_color="transparent")
        pill_inner.pack(padx=8, pady=2)

        lbl_dot = ctk.CTkLabel(
            pill_inner,
            text="●",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10),
            text_color="#34d399",
        )
        lbl_dot.pack(side="left", padx=(0, 4))

        lbl_status = ctk.CTkLabel(
            pill_inner,
            text="Running",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10, weight="bold"),
            text_color="#34d399",
        )
        lbl_status.pack(side="left")

        # Subtitle: "Latency 42ms"
        lbl_sub = ctk.CTkLabel(
            card,
            text="Latency 42ms",
            font=ctk.CTkFont(family=FONT_FAMILY, size=9),
            text_color="#64748b",
        )
        lbl_sub.pack(anchor="w", padx=10, pady=(2, 6))

        class _StatusValProxy:
            def __init__(self, pill, dot, status_lbl, sub_lbl):
                self._pill = pill
                self._dot = dot
                self._status = status_lbl
                self._sub = sub_lbl

            def configure(self, text: Optional[str] = None, text_color: Optional[str] = None, **kwargs):
                if text is not None:
                    s = str(text)
                    if "Выполняется" in s or "Running" in s or "Прогресс" in s:
                        self._pill.configure(fg_color="#064e3b", border_color="#059669")
                        self._dot.configure(text_color="#34d399")
                        self._status.configure(text="Running" if "Выполняется" in s else s, text_color="#34d399")
                        self._sub.configure(text="Checking events...", text_color="#64748b")
                    elif "Готов" in s or "Ready" in s or "Ожидание" in s:
                        self._pill.configure(fg_color="#064e3b", border_color="#059669")
                        self._dot.configure(text_color="#34d399")
                        self._status.configure(text="Running", text_color="#34d399")
                        self._sub.configure(text="Latency 42ms", text_color="#64748b")
                    elif "Завершено" in s or "Done" in s:
                        self._pill.configure(fg_color="#064e3b", border_color="#059669")
                        self._dot.configure(text_color="#34d399")
                        self._status.configure(text="Done", text_color="#34d399")
                        self._sub.configure(text="Completed", text_color="#64748b")
                    elif "Ошибка" in s or "Error" in s:
                        self._pill.configure(fg_color="#450a0a", border_color="#dc2626")
                        self._dot.configure(text_color="#f87171")
                        self._status.configure(text="Error", text_color="#f87171")
                        self._sub.configure(text="Check logs", text_color="#f87171")
                    else:
                        self._status.configure(text=s)
                        if text_color:
                            self._status.configure(text_color=text_color)

            def __getattr__(self, name):
                return getattr(self._status, name)

        card.lbl_val = _StatusValProxy(pill_frame, lbl_dot, lbl_status, lbl_sub)
        return card

    def _create_proxies_card(self, parent: ctk.CTkFrame) -> ctk.CTkFrame:
        """Create compact modern Proxy Pool card with Good/Slow indicators and latency."""
        card = ctk.CTkFrame(
            parent,
            fg_color="#121829",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            width=165,
            height=88,
        )
        card.pack_propagate(False)

        # Header: icon badge + title
        hdr = ctk.CTkFrame(card, fg_color="transparent")
        hdr.pack(fill="x", padx=10, pady=(6, 2))

        badge = ctk.CTkFrame(
            hdr,
            fg_color="#1e293b",
            border_color="#334155",
            border_width=1,
            corner_radius=4,
            width=20,
            height=20,
        )
        badge.pack(side="left", padx=(0, 6))
        badge.pack_propagate(False)

        lbl_icon = ctk.CTkLabel(
            badge,
            text="🌐",
            font=ctk.CTkFont(family="Segoe UI Emoji", size=10),
            text_color="#94a3b8",
        )
        lbl_icon.place(relx=0.5, rely=0.5, anchor="center")

        lbl_title = ctk.CTkLabel(
            hdr,
            text="Proxy Pool",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#cbd5e1",
        )
        lbl_title.pack(side="left")

        # Values row: "Good: 263" and "Slow: 0" side by side
        val_frame = ctk.CTkFrame(card, fg_color="transparent")
        val_frame.pack(fill="x", padx=10, pady=(0, 2))

        lbl_good = ctk.CTkLabel(
            val_frame,
            text="Good: 0",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color="#34d399",
        )
        lbl_good.pack(side="left", padx=(0, 8))

        lbl_slow = ctk.CTkLabel(
            val_frame,
            text="Slow: 0",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#fbbf24",
        )
        lbl_slow.pack(side="left")

        # Bottom subtitle: "avg 340ms"
        lbl_sub = ctk.CTkLabel(
            card,
            text="avg 340ms",
            font=ctk.CTkFont(family=FONT_FAMILY, size=9),
            text_color="#64748b",
        )
        lbl_sub.pack(anchor="w", padx=10, pady=(2, 6))

        class _ProxiesValProxy:
            def __init__(self, good_lbl, slow_lbl, sub_lbl):
                self._good = good_lbl
                self._slow = slow_lbl
                self._sub = sub_lbl

            def configure(self, text: Optional[str] = None, text_color: Optional[str] = None, **kwargs):
                if text is not None:
                    s = str(text)
                    m_good = re.search(r"Good:\s*(\d+)", s, re.IGNORECASE)
                    m_slow = re.search(r"Slow:\s*(\d+)", s, re.IGNORECASE)
                    if m_good and m_slow:
                        self._good.configure(text=f"Good: {m_good.group(1)}", text_color="#34d399")
                        self._slow.configure(text=f"Slow: {m_slow.group(1)}", text_color="#fbbf24")
                        self._sub.configure(text="avg 340ms")
                    elif "Медленный" in s:
                        self._good.configure(text="⚠️ Резерв", text_color="#fbbf24")
                        self._slow.configure(text="Пул замедлен", text_color="#f87171")
                    else:
                        self._good.configure(text=s)
                        if text_color:
                            self._good.configure(text_color=text_color)

            def __getattr__(self, name):
                return getattr(self._good, name)

        card.lbl_val = _ProxiesValProxy(lbl_good, lbl_slow, lbl_sub)
        return card

    def _create_action_btn(
        self, text: str, command, parent: Optional[Any] = None, height: int = 38
    ) -> ctk.CTkButton:
        """Create a styled secondary action button."""
        p = parent if parent is not None else self.btn_frame
        return ctk.CTkButton(
            p,
            text=text,
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            fg_color=COLOR_BTN_SEC,
            hover_color=COLOR_BTN_SEC_HOVER,
            border_color=COLOR_BTN_SEC_BORDER,
            border_width=1,
            text_color=COLOR_TEXT_PRIMARY,
            height=height,
            corner_radius=8,
            command=command,
        )

    def _create_proxy_stat_card(
        self,
        parent: ctk.CTkFrame,
        badge_symbol: str,
        badge_bg: str,
        badge_fg: str,
        border_color: str,
        title: str,
        subtitle: str,
        initial_value: str = "0",
    ) -> ctk.CTkFrame:
        """Create a compact modern styled SaaS metric card for proxy pools with vivid badge and subtitle."""
        card = ctk.CTkFrame(
            parent,
            fg_color="#121829",
            border_color=border_color,
            border_width=1,
            corner_radius=8,
            width=165,
            height=68,
        )
        card.pack_propagate(False)

        # Top row: icon badge + category title
        top_row = ctk.CTkFrame(card, fg_color="transparent")
        top_row.pack(fill="x", padx=10, pady=(6, 1))

        # Color badge container
        badge = ctk.CTkFrame(
            top_row,
            fg_color=badge_bg,
            border_color=border_color,
            border_width=1,
            corner_radius=4,
            width=20,
            height=20,
        )
        badge.pack(side="left", padx=(0, 6))
        badge.pack_propagate(False)

        lbl_icon = ctk.CTkLabel(
            badge,
            text=badge_symbol,
            font=ctk.CTkFont(family="Segoe UI Emoji", size=10, weight="bold"),
            text_color=badge_fg,
        )
        lbl_icon.place(relx=0.5, rely=0.5, anchor="center")

        lbl_title = ctk.CTkLabel(
            top_row,
            text=title,
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#f8fafc",
        )
        lbl_title.pack(side="left")

        # Value row: prominent number
        lbl_v = ctk.CTkLabel(
            card,
            text=initial_value,
            font=ctk.CTkFont(family=FONT_FAMILY, size=17, weight="bold"),
            text_color=badge_fg,
        )
        lbl_v.pack(anchor="w", padx=10, pady=(0, 1))
        card.lbl_val = lbl_v

        # Subtitle / Criteria row
        lbl_sub = ctk.CTkLabel(
            card,
            text=subtitle,
            font=ctk.CTkFont(family=FONT_FAMILY, size=9),
            text_color="#94a3b8",
        )
        lbl_sub.pack(anchor="w", padx=10, pady=(0, 6))

        return card

    def _load_shows_preview(self) -> None:
        """Load shows from shows.csv and generate cards, preserving selection state."""
        existing_selection = {show_id: card.is_selected for show_id, card in self.show_cards.items()}

        for child in self.scroll_shows.winfo_children():
            child.destroy()
        self.show_cards.clear()

        engine = EtixCheckEngine(config=CONFIG)
        shows = engine.load_shows(CONFIG.shows_csv)

        if not shows:
            self.stat_shows.lbl_val.configure(text="0")
            self.stat_reserved.lbl_val.configure(text="0 / 0")
            if hasattr(self, "lbl_selected_counter"):
                self.lbl_selected_counter.configure(text="Выбрано: 0 из 0 событий")
            empty_lbl = ctk.CTkLabel(
                self.scroll_shows,
                text="Файл shows.csv пуст или не содержит событий. Нажмите 'shows.csv' для добавления ссылок.",
                font=ctk.CTkFont(family=FONT_FAMILY, size=12),
                text_color=COLOR_TEXT_MUTED,
            )
            empty_lbl.pack(pady=40)
            return

        for s in shows:
            is_checked = existing_selection.get(s.show_id, True)
            card = ShowCardWidget(
                self.scroll_shows,
                show=s,
                on_toggle=self._update_selection_stats,
                initial_checked=is_checked,
            )
            card.pack(fill="x", pady=5)
            self.show_cards[s.show_id] = card

        self._update_selection_stats()

    def _update_selection_stats(self) -> None:
        """Recalculate and update top metric chips based on checked shows."""
        selected_cards = [c for c in self.show_cards.values() if c.is_selected]
        total_count = len(self.show_cards)
        selected_count = len(selected_cards)
        selected_target = sum(c.show.target_total for c in selected_cards)

        self.stat_shows.lbl_val.configure(text=f"{selected_count} из {total_count}")
        self.stat_reserved.lbl_val.configure(text=f"0 / {selected_target}")
        if hasattr(self, "lbl_selected_counter"):
            self.lbl_selected_counter.configure(
                text=f"Выбрано: {selected_count} из {total_count} событий"
            )

    def _on_select_all_clicked(self) -> None:
        """Select all shows."""
        for card in self.show_cards.values():
            card.set_selected(True, trigger_callback=False)
        self._update_selection_stats()

    def _on_deselect_all_clicked(self) -> None:
        """Deselect all shows."""
        for card in self.show_cards.values():
            card.set_selected(False, trigger_callback=False)
        self._update_selection_stats()

    def _log(self, text: str) -> None:
        self.txt_log.insert("end", text + "\n")
        self.txt_log.see("end")

    def _check_adspower_status_async(self) -> None:
        def worker():
            async def run():
                alive = await self.client.check_status()
                if alive:
                    # Fetch available groups from AdsPower and prioritize Etix/Inventory
                    try:
                        raw_groups = await self.client.get_groups(page_size=100)
                        group_names = [g.get("group_name", "").strip() for g in raw_groups if g.get("group_name")]
                        prio = [g for g in group_names if "etix" in g.lower() or "inventory" in g.lower()]
                        other = [g for g in group_names if g not in prio]
                        sorted_groups = ["Все группы"] + prio + sorted(other, key=str.lower)
                        if sorted_groups:
                            self.event_queue.put(("groups_loaded", sorted_groups))
                    except Exception as g_err:
                        LOGGER.warning(f"Failed to fetch groups from AdsPower: {g_err}")

                    profiles = await self.profile_manager.load_and_organize_profiles(
                        group_name=self.current_group_name,
                    )
                    free_count = len(self.profile_manager.get_available_free_profiles())
                    busy_count = len(self.profile_manager.get_busy_external_profiles())
                    total_count = len(profiles)
                    busy_tag = f" • {busy_count} занято" if busy_count > 0 else ""
                    self.event_queue.put(
                        (
                            "adspower_status",
                            True,
                            f"AdsPower: {free_count} своб. из {total_count}{busy_tag}",
                            free_count,
                        )
                    )
                else:
                    self.event_queue.put(
                        (
                            "adspower_status",
                            False,
                            "AdsPower: Офлайн (порт 50325)",
                            0,
                        )
                    )

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _on_group_selected(self, choice: str) -> None:
        if not choice:
            return
        self.current_group_name = choice
        self._log(f"📁 Переключение на папку профилей: '{choice}'...")
        save_delays_to_dotenv({"ADSPOWER_GROUP_NAME": choice})
        global CONFIG
        CONFIG = reload_config()

        def worker():
            async def run():
                profiles = await self.profile_manager.load_and_organize_profiles(group_name=choice)
                free_count = len(self.profile_manager.get_available_free_profiles())
                busy_count = len(self.profile_manager.get_busy_external_profiles())
                total_count = len(profiles)
                busy_tag = f" • {busy_count} занято" if busy_count > 0 else ""
                self.event_queue.put(
                    (
                        "adspower_status",
                        True,
                        f"AdsPower: {free_count} своб. из {total_count}{busy_tag}",
                        free_count,
                    )
                )
                self.event_queue.put(("group_selected_done", choice, total_count, free_count))

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _on_backup_clicked(self) -> None:
        selected_group = self.combo_group.get().strip() if hasattr(self, "combo_group") else self.current_group_name
        def worker():
            async def run():
                try:
                    profiles = await self.client.get_profiles_by_group(group_name=selected_group)
                    if profiles:
                        backup_file = self.backup_service.backup_profiles(selected_group, profiles)
                        self.event_queue.put(("backup_done", True, str(backup_file)))
                    else:
                        self.event_queue.put(("backup_done", False, f"Профили не найдены в группе '{selected_group}'"))
                except Exception as exc:
                    self.event_queue.put(("backup_done", False, str(exc)))

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _on_start_clicked(self) -> None:
        if self.is_running:
            return

        selected_cards = [c for c in self.show_cards.values() if c.is_selected]
        if not selected_cards:
            messagebox.showwarning(
                "Нет выбранных событий",
                "Пожалуйста, выберите хотя бы одно событие галочкой для запуска проверки.",
            )
            return

        selected_shows = [c.show for c in selected_cards]
        selected_group = self.combo_group.get().strip() if hasattr(self, "combo_group") else self.current_group_name
        self.current_group_name = selected_group

        # Pre-flight Concurrency & Profile Sufficiency Check
        self.profile_manager.clear_session_blocked_profiles()
        self.profile_manager.reset_session_statuses()
        self._update_blocked_badge()
        free_profiles = self.profile_manager.get_available_free_profiles()
        busy_profiles = self.profile_manager.get_busy_external_profiles()

        max_needed_workers = 1
        for s in selected_shows:
            limit = s.max_per_order if s.max_per_order and s.max_per_order > 0 else 1
            needed_for_show = math.ceil(s.target_total / limit)
            if needed_for_show > max_needed_workers:
                max_needed_workers = needed_for_show

        if free_profiles and len(free_profiles) < max_needed_workers:
            busy_ids = [p.user_id for p in busy_profiles]
            busy_details = (
                f"\n\n👥 Занято другими задачами/пользователями: {len(busy_profiles)} шт. (ID: {', '.join(busy_ids[:5])}{'...' if len(busy_ids) > 5 else ''})"
                if busy_profiles else ""
            )
            messagebox.showwarning(
                "Недостаточно свободных профилей",
                f"Для проверки выбранных событий требуется: {max_needed_workers} свободных профилей.\n"
                f"Доступно свободно в группе: {len(free_profiles)} профилей.{busy_details}\n\n"
                f"Пожалуйста, закройте открытые браузеры в AdsPower или добавьте новые профили в группу '{selected_group}'."
            )
            return

        self.is_running = True
        self.btn_start.configure(state="disabled", text="⏳  Проверка выполняется...")
        self.stat_status.lbl_val.configure(text="Выполняется...", text_color="#f59e0b")
        self._log("=========================================")
        self._log(
            f"🚀 Запуск процесса проверки Etix (AdsPower CDP) в папке '{selected_group}' для {len(selected_cards)} выбранных событий..."
        )

        # Reset state only for selected cards
        for card in selected_cards:
            card.lbl_status.configure(text="PENDING", text_color="#94a3b8", fg_color="#1e293b")
            card.lbl_count.configure(text=f"0 / {card.show.target_total}", text_color=COLOR_TEXT_MUTED)
            card.progress_bar.configure(progress_color="#6366f1")
            card.progress_bar.set(0.0)

        def worker():
            async def run():
                global CONFIG
                CONFIG = reload_config()
                active_cfg = dataclasses.replace(
                    CONFIG,
                    adspower_group_name=selected_group,
                    auto_swap_profile_proxy=bool(self._var_proxy_swap.get()) if hasattr(self, "_var_proxy_swap") else getattr(CONFIG, "auto_swap_profile_proxy", True),
                )
                engine = EtixCheckEngine(
                    config=active_cfg,
                    client=self.client,
                    profile_manager=self.profile_manager,
                    proxy_manager=self.proxy_manager,
                )
                engine.proxy_manager.on_slow_pool_transition = lambda: self.event_queue.put(
                    ("proxy_pool_slow_transition",)
                )

                def on_done(res: CheckResult, current: int, total: int):
                    self.event_queue.put(("show_done", res, current, total))

                try:
                    results = await engine.run(
                        shows_csv=active_cfg.shows_csv,
                        shows=selected_shows,
                        resume=True,
                        on_show_done=on_done,
                        group_name=selected_group,
                    )
                    self.event_queue.put(("check_completed", results))
                except Exception as exc:
                    self.event_queue.put(("check_failed", str(exc)))

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _on_check_updates_clicked(self) -> None:
        self.btn_updates.configure(state="disabled", text="⏳  Проверка...")
        self._log("🔍 Проверка наличия обновлений на GitHub...")

        def worker():
            async def run():
                has_update, version_info, err = await self.update_service.check_for_updates()
                self.event_queue.put(("update_check_result", has_update, version_info, err))

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _start_update_download(self, version_info: Optional[VersionInfo]) -> None:
        self.btn_updates.configure(state="disabled", text="⏳  Обновление...")
        self._pending_update_summary = getattr(version_info, "changelog_summary", "") if version_info else ""
        self._log("⬇️ Скачивание и применение обновления...")

        def worker():
            async def run():
                ok, msg = await self.update_service.apply_update(remote_version=version_info)
                self.event_queue.put(("update_applied", ok, msg))

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _on_rollback_clicked(self) -> None:
        """Handle 1-click rollback to previous version."""
        if not self.update_service.has_rollback_backup():
            messagebox.showinfo("Откат версии", "Резервная копия предыдущей версии не найдена на этом компьютере.")
            return

        prev_info = self.update_service.get_rollback_version()
        ver_str = f"коммит {prev_info.short_sha}" if prev_info else "предыдущую версию"
        prompt = (
            f"Вы действительно хотите вернуться к предыдущей стабильной версии программы ({ver_str})?\n\n"
            f"⚠️ Ваши настройки (.env, shows.csv, списки прокси) будут сохранены без изменений."
        )
        if not messagebox.askyesno("Подтверждение отката", prompt):
            return

        self.btn_rollback.configure(state="disabled", text="⏳  Откат...")
        self._log("⏪ Восстановление предыдущей версии программы...")

        def worker():
            ok, msg = self.update_service.rollback_to_backup()
            self.event_queue.put(("rollback_applied", ok, msg))

        threading.Thread(target=worker, daemon=True).start()

    def _on_collect_logs_clicked(self) -> None:
        """Collect logs, reports, and error dumps into a single ZIP archive on user's Desktop."""
        self.btn_collect_logs.configure(state="disabled", text="⏳  Сборка...")
        self._log("📦 Сборка диагностического архива логов и дампов...")

        def worker():
            try:
                from src.utils.diagnostics import DiagnosticsCollector
                zip_path = DiagnosticsCollector.collect_bundle()
                DiagnosticsCollector.open_in_explorer(zip_path)
                self.event_queue.put(("collect_logs_done", True, str(zip_path)))
            except Exception as exc:
                self.event_queue.put(("collect_logs_done", False, str(exc)))

        threading.Thread(target=worker, daemon=True).start()


    def _update_blocked_badge(self) -> None:
        """Update count badge on the Blocked Profiles toolbar button."""
        blocked_file = Path("data/blocked_profiles.txt")
        records = parse_blocked_profiles(blocked_file)
        unique_ids = set(r.get("user_id", "").strip() for r in records if r.get("user_id", "").strip())
        count = len(unique_ids)
        if count > 0:
            self.btn_blocked.configure(
                text=f"🚫  Заблокированные ({count})",
                fg_color="#3b1219",
                hover_color="#541b24",
                text_color="#f87171",
            )
        else:
            self.btn_blocked.configure(
                text="🚫  Заблокированные (0)",
                fg_color=COLOR_BTN_SEC,
                hover_color=COLOR_BTN_SEC_HOVER,
                text_color=COLOR_TEXT_MUTED,
            )

    def _on_tool_selected(self, choice: str) -> None:
        """Handle selection from the Tools dropdown menu."""
        if not choice:
            return
        self.combo_tools.set("⚙️  Инструменты ▾")

        if "Бэкап" in choice:
            self._on_backup_clicked()
        elif "папку с логами" in choice:
            self._open_folder(CONFIG.logs_dir)
        elif "Собрать ZIP-архив" in choice:
            self._on_collect_logs_clicked()
        elif "обновления" in choice:
            self._on_check_updates_clicked()
        elif "Откатить" in choice:
            self._on_rollback_clicked()

    def _show_blocked_profiles_modal(self) -> None:
        """Display modern modal dialog with blocked profiles and 1-click copy."""
        modal = BlockedProfilesModal(
            parent=self,
            file_path=Path("data/blocked_profiles.txt"),
            on_clear_callback=self._update_blocked_badge,
        )
        modal.grab_set()

    def _build_proxies_tab(self) -> None:
        """Build the Proxy Management tab with Pre-flight checker and pool inspection."""
        # 1. Top Metric Cards for Proxies (SaaS Style with vivid badges & subtitles)
        self.proxy_stats_bar = ctk.CTkFrame(self.tab_proxies, fg_color="transparent")
        self.proxy_stats_bar.pack(fill="x", padx=6, pady=(6, 12))

        self.stat_proxy_good = self._create_proxy_stat_card(
            self.proxy_stats_bar,
            badge_symbol="⚡",
            badge_bg="#064e3b",
            badge_fg="#34d399",
            border_color="#059669",
            title="Быстрые (Good)",
            subtitle="Пинг < 1.5 с • 1-й приоритет",
            initial_value="0",
        )
        self.stat_proxy_good.pack(side="left", padx=(0, 6))

        self.stat_proxy_slow = self._create_proxy_stat_card(
            self.proxy_stats_bar,
            badge_symbol="⏳",
            badge_bg="#451a03",
            badge_fg="#fbbf24",
            border_color="#d97706",
            title="Резервные (Slow)",
            subtitle="1.5–2.5 с • Авто-резерв",
            initial_value="0",
        )
        self.stat_proxy_slow.pack(side="left", padx=6)

        self.stat_proxy_bad = self._create_proxy_stat_card(
            self.proxy_stats_bar,
            badge_symbol="🚫",
            badge_bg="#450a0a",
            badge_fg="#f87171",
            border_color="#dc2626",
            title="Нерабочие (Bad)",
            subtitle="Таймаут / Бан DataDome",
            initial_value="0",
        )
        self.stat_proxy_bad.pack(side="left", padx=6)

        self.stat_proxy_in_use = self._create_proxy_stat_card(
            self.proxy_stats_bar,
            badge_symbol="🔒",
            badge_bg="#1e1b4b",
            badge_fg="#818cf8",
            border_color="#4f46e5",
            title="В работе (In-Use)",
            subtitle="Занято профилями сейчас",
            initial_value="0",
        )
        self.stat_proxy_in_use.pack(side="left", padx=6)

        # 2. Action Toolbar for Proxies (strictly inside tab_proxies)
        self.proxy_actions_bar = ctk.CTkFrame(self.tab_proxies, fg_color="transparent")
        self.proxy_actions_bar.pack(fill="x", padx=6, pady=(0, 10))

        self.btn_load_proxy_file = ctk.CTkButton(
            self.proxy_actions_bar,
            text="📂  Загрузить файл прокси",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            fg_color=COLOR_BTN_PRIMARY,
            hover_color=COLOR_BTN_PRIMARY_HOVER,
            height=34,
            corner_radius=8,
            command=self._on_load_proxy_file_clicked,
        )
        self.btn_load_proxy_file.pack(side="left", padx=(0, 6))

        self.btn_preflight = ctk.CTkButton(
            self.proxy_actions_bar,
            text="⚡  Проверить прокси (Pre-flight)",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            fg_color="#065f46",
            hover_color="#047857",
            height=34,
            corner_radius=8,
            command=self._on_run_preflight_clicked,
        )
        self.btn_preflight.pack(side="left", padx=6)

        self.btn_paste_proxy = self._create_action_btn(
            "📋  Вставить из буфера", self._on_paste_proxies_clicked, parent=self.proxy_actions_bar, height=34
        )
        self.btn_paste_proxy.pack(side="left", padx=6)

        self.btn_open_data_folder = self._create_action_btn(
            "📁  Папка data/", lambda: self._open_folder(Path("data")), parent=self.proxy_actions_bar, height=34
        )
        self.btn_open_data_folder.pack(side="left", padx=6)

        self.btn_refresh_proxies = self._create_action_btn(
            "🔄  Обновить списки", self._refresh_proxy_tab_data, parent=self.proxy_actions_bar, height=34
        )
        self.btn_refresh_proxies.pack(side="left", padx=6)

        # Toggle Switch: Auto-swap proxy on AdsPower profiles
        self.frame_proxy_swap_toggle = ctk.CTkFrame(
            self.proxy_actions_bar,
            fg_color="#1e293b",
            border_color="#334155",
            border_width=1,
            corner_radius=8,
            height=34,
        )
        self.frame_proxy_swap_toggle.pack(side="right", padx=(6, 0))

        initial_swap_state = bool(getattr(CONFIG, "auto_swap_profile_proxy", True))
        self._var_proxy_swap = ctk.BooleanVar(value=initial_swap_state)

        self.switch_proxy_swap = ctk.CTkSwitch(
            self.frame_proxy_swap_toggle,
            text="Автозамена прокси Ads",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            variable=self._var_proxy_swap,
            onvalue=True,
            offvalue=False,
            command=self._on_auto_proxy_swap_toggled,
            progress_color="#10b981",
            button_color="#f8fafc",
            button_hover_color="#e2e8f0",
            width=42,
        )
        self.switch_proxy_swap.pack(side="left", padx=(10, 6), pady=4)

        self.lbl_proxy_swap_state = ctk.CTkLabel(
            self.frame_proxy_swap_toggle,
            text="",
            font=ctk.CTkFont(family=FONT_FAMILY, size=10, weight="bold"),
        )
        self.lbl_proxy_swap_state.pack(side="left", padx=(0, 10), pady=4)

        self._update_proxy_swap_ui(initial_swap_state)

        # 2b. Compact MarsProxies Control & Status Bar (EU • HTTP • 7d • Variant B)
        self.frame_mars_bar = ctk.CTkFrame(
            self.tab_proxies,
            fg_color=COLOR_CARD_INNER,
            border_color="#334155",
            border_width=1,
            corner_radius=8,
        )
        self.frame_mars_bar.pack(fill="x", padx=6, pady=(0, 8))

        self.lbl_mars_status = ctk.CTkLabel(
            self.frame_mars_bar,
            text=self._format_mars_status_text(),
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            text_color="#34d399" if MarsProxiesClient.from_config(CONFIG).is_configured() else "#94a3b8",
        )
        self.lbl_mars_status.pack(side="left", padx=(12, 10), pady=6)

        self.btn_mars_balance = ctk.CTkButton(
            self.frame_mars_bar,
            text="📡 Баланс Mars",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            fg_color="#1e293b",
            hover_color="#334155",
            border_color="#475569",
            border_width=1,
            height=28,
            width=120,
            corner_radius=6,
            command=self._on_check_mars_balance_clicked,
        )
        self.btn_mars_balance.pack(side="right", padx=(6, 10), pady=6)

        _type_map_rev = {"residential": "Residential", "isp": "ISP", "mobile": "Mobile"}
        current_mars_type = _type_map_rev.get(
            str(getattr(CONFIG, "mars_proxy_type", "residential")).lower(), "Residential"
        )
        self.combo_mars_type = ctk.CTkOptionMenu(
            self.frame_mars_bar,
            values=["Residential", "ISP", "Mobile"],
            font=ctk.CTkFont(family=FONT_FAMILY, size=11, weight="bold"),
            fg_color="#0f172a",
            button_color="#334155",
            button_hover_color="#475569",
            dropdown_fg_color="#0f172a",
            height=28,
            width=125,
            command=self._on_mars_type_changed,
        )
        self.combo_mars_type.set(current_mars_type)
        self.combo_mars_type.pack(side="right", padx=(4, 4), pady=6)

        self.lbl_mars_type = ctk.CTkLabel(
            self.frame_mars_bar,
            text="Тип прокси:",
            font=ctk.CTkFont(family=FONT_FAMILY, size=11),
            text_color="#94a3b8",
        )
        self.lbl_mars_type.pack(side="right", padx=(6, 2), pady=6)

        # 3. Pre-flight Progress Panel (hidden by default)
        self.frame_preflight_progress = ctk.CTkFrame(
            self.tab_proxies,
            fg_color=COLOR_CARD_INNER,
            border_color="#334155",
            border_width=1,
            corner_radius=8,
        )

        self.lbl_preflight_title = ctk.CTkLabel(
            self.frame_preflight_progress,
            text="⚡ Выполняется Pre-flight проверка прокси (TCP ping & HTTP probe)...",
            font=ctk.CTkFont(family=FONT_FAMILY, size=12, weight="bold"),
            text_color="#f8fafc",
        )
        self.lbl_preflight_title.pack(anchor="w", padx=12, pady=(10, 4))

        self.progress_preflight = ctk.CTkProgressBar(
            self.frame_preflight_progress,
            height=10,
            progress_color=COLOR_BTN_PRIMARY,
        )
        self.progress_preflight.pack(fill="x", padx=12, pady=6)
        self.progress_preflight.set(0.0)

        self.lbl_preflight_info = ctk.CTkLabel(
            self.frame_preflight_progress,
            text="Проверено: 0 / 0 | Good: 0 | Slow: 0 | Bad: 0",
            font=ctk.CTkFont(family="Consolas", size=11),
            text_color="#94a3b8",
        )
        self.lbl_preflight_info.pack(anchor="w", padx=12, pady=(2, 10))

        # 4. Preview Tabview for the 3 Proxy Files
        self.tabview_proxies = ctk.CTkTabview(
            self.tab_proxies,
            fg_color="transparent",
            segmented_button_fg_color="#0f172a",
            segmented_button_selected_color=COLOR_BTN_PRIMARY,
            segmented_button_selected_hover_color=COLOR_BTN_PRIMARY_HOVER,
            segmented_button_unselected_color="#182038",
            segmented_button_unselected_hover_color="#202c4c",
            text_color=COLOR_TEXT_PRIMARY,
            corner_radius=8,
        )
        self.tabview_proxies.pack(fill="both", expand=True, padx=4, pady=(4, 6))

        self.subtab_good = self.tabview_proxies.add("✅  Быстрые прокси (Good)")
        self.subtab_slow = self.tabview_proxies.add("⚠️  Резервные прокси (Slow)")
        self.subtab_bad = self.tabview_proxies.add("❌  Нерабочие (Bad)")

        self.txt_good_proxies = ctk.CTkTextbox(
            self.subtab_good,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color="#0b0f19",
            text_color="#34d399",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            wrap="none",
        )
        self.txt_good_proxies.pack(fill="both", expand=True, padx=4, pady=4)

        self.txt_slow_proxies = ctk.CTkTextbox(
            self.subtab_slow,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color="#0b0f19",
            text_color="#fbbf24",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            wrap="none",
        )
        self.txt_slow_proxies.pack(fill="both", expand=True, padx=4, pady=4)

        self.txt_bad_proxies = ctk.CTkTextbox(
            self.subtab_bad,
            font=ctk.CTkFont(family="Consolas", size=11),
            fg_color="#0b0f19",
            text_color="#fb7185",
            border_color="#1e293b",
            border_width=1,
            corner_radius=8,
            wrap="none",
        )
        self.txt_bad_proxies.pack(fill="both", expand=True, padx=4, pady=4)

    @staticmethod
    def _set_textbox_content(tb: ctk.CTkTextbox, text: str) -> None:
        tb.configure(state="normal")
        tb.delete("1.0", "end")
        tb.insert("1.0", text)
        tb.configure(state="disabled")

    def _update_proxy_swap_ui(self, is_on: bool) -> None:
        """Update switch styling and status label based on toggle state."""
        if not hasattr(self, "lbl_proxy_swap_state"):
            return
        if is_on:
            self.lbl_proxy_swap_state.configure(
                text="[ВКЛ: замена в профиле]",
                text_color="#34d399",
            )
        else:
            self.lbl_proxy_swap_state.configure(
                text="[ВЫКЛ: смена профиля]",
                text_color="#fbbf24",
            )

    def _on_auto_proxy_swap_toggled(self) -> None:
        """Handle toggling automatic proxy swap on AdsPower profile."""
        is_on = bool(self._var_proxy_swap.get())
        self._update_proxy_swap_ui(is_on)

        # 1. Update global CONFIG and os.environ
        global CONFIG
        CONFIG = dataclasses.replace(CONFIG, auto_swap_profile_proxy=is_on)
        os.environ["AUTO_SWAP_PROFILE_PROXY"] = str(is_on).lower()

        # 2. Persist to .env safely
        try:
            save_delays_to_dotenv({"AUTO_SWAP_PROFILE_PROXY": str(is_on).lower()})
        except Exception as exc:
            LOGGER.warning(f"Failed to persist AUTO_SWAP_PROFILE_PROXY to .env: {exc}")

        # 3. Inform user in log
        if is_on:
            self._log("⚡ Автозамена прокси в Ads: ВКЛ (при бане DataDome — Вариант B: новый профиль с новым отпечатком и прокси).")
        else:
            self._log("🔄 Автозамена прокси в Ads: ВЫКЛ (при бане DataDome чекер закроет проблемный профиль и возьмёт резервный из папки).")

    def _format_mars_status_text(self) -> str:
        """Build human-readable MarsProxies configuration badge without exposing credentials."""
        mars = MarsProxiesClient.from_config(CONFIG)
        max_swaps = max(1, int(getattr(CONFIG, "max_proxy_swaps", 2)))
        if mars.is_configured():
            return (
                f"🛰️ MarsProxies: ВКЛ • {mars.proxy_type.upper()} • EU • "
                f"{mars.protocol.upper()} • {mars.session_lifetime} • Лимит замен: {max_swaps}"
            )
        return f"🛰️ MarsProxies: не настроен в .env (лимит замен: {max_swaps})"

    def _on_mars_type_changed(self, selected: str) -> None:
        """Persist selected MarsProxies proxy type (residential/isp/mobile) to .env."""
        ptype = selected.strip().lower()
        if ptype not in ("residential", "isp", "mobile"):
            ptype = "residential"
        global CONFIG
        CONFIG = dataclasses.replace(CONFIG, mars_proxy_type=ptype)
        os.environ["MARS_PROXY_TYPE"] = ptype
        try:
            save_delays_to_dotenv({"MARS_PROXY_TYPE": ptype})
        except Exception as exc:
            LOGGER.warning(f"Failed to persist MARS_PROXY_TYPE to .env: {exc}")
        if hasattr(self, "lbl_mars_status"):
            mars = MarsProxiesClient.from_config(CONFIG)
            self.lbl_mars_status.configure(
                text=self._format_mars_status_text(),
                text_color="#34d399" if mars.is_configured() else "#94a3b8",
            )
        self._log(f"🛰️ MarsProxies: выбран тип прокси {selected} (сохранено в .env).")

    def _on_check_mars_balance_clicked(self) -> None:
        """Query MarsProxies Residential API balance in a background thread."""
        cfg = reload_config()
        mars = MarsProxiesClient.from_config(cfg)
        if not mars.api_token:
            messagebox.showwarning(
                "MarsProxies",
                "Не задан MARS_API_TOKEN в файле .env.\nУкажите токен из Settings → API кабинета MarsProxies.",
            )
            return

        if hasattr(self, "btn_mars_balance"):
            self.btn_mars_balance.configure(state="disabled", text="⏳ Запрос...")

        def _bg():
            info = None
            try:
                info = asyncio.run(mars.get_residential_account_info())
            except Exception as exc:
                LOGGER.warning(f"MarsProxies balance check error: {exc}")

            def _ui():
                if hasattr(self, "btn_mars_balance"):
                    self.btn_mars_balance.configure(state="normal", text="📡 Баланс Mars")
                if not info:
                    messagebox.showwarning(
                        "MarsProxies",
                        "Не удалось получить данные аккаунта MarsProxies.\nПроверьте MARS_API_TOKEN и подключение к сети.",
                    )
                    return
                summary_lines = [f"{k}: {v}" for k, v in list(info.items())[:10]]
                messagebox.showinfo("MarsProxies — Баланс", "\n".join(summary_lines))

            self.after(0, _ui)

        threading.Thread(target=_bg, daemon=True).start()

    def _refresh_proxy_tab_data(self) -> None:
        """Refresh proxy tab stats and previews from disk."""
        good = ProxyManager.load_proxies(self.proxy_manager.good_proxies_file)
        slow = ProxyManager.load_proxies(self.proxy_manager.slow_proxies_file)
        bad_text = ""
        bad_entries = ProxyManager.load_bad_proxy_entries(self.proxy_manager.bad_proxies_file)
        bad_count = len(bad_entries)
        if self.proxy_manager.bad_proxies_file.exists():
            try:
                bad_text = self.proxy_manager.bad_proxies_file.read_text(encoding="utf-8", errors="ignore")
            except Exception:
                pass

        in_use_count = len(self.proxy_manager.in_use_proxies) if hasattr(self.proxy_manager, "in_use_proxies") else 0

        self.stat_proxy_good.lbl_val.configure(text=str(len(good)))
        self.stat_proxy_slow.lbl_val.configure(text=str(len(slow)))
        self.stat_proxy_bad.lbl_val.configure(text=str(bad_count))
        self.stat_proxy_in_use.lbl_val.configure(text=str(in_use_count))

        if hasattr(self, "stat_proxies"):
            self.stat_proxies.lbl_val.configure(text=f"Good: {len(good)} | Slow: {len(slow)}")

        self._set_textbox_content(self.txt_good_proxies, "\n".join(good) if good else "— Список пуст —")
        self._set_textbox_content(self.txt_slow_proxies, "\n".join(slow) if slow else "— Список пуст —")
        self._set_textbox_content(self.txt_bad_proxies, bad_text if bad_text else "— Список пуст —")

    def _on_load_proxy_file_clicked(self) -> None:
        """File picker for proxy file with automatic extraction and prompt."""
        file_path = filedialog.askopenfilename(
            title="Выберите файл со списком прокси",
            filetypes=[("Proxy Files", "*.txt *.csv"), ("All Files", "*.*")],
        )
        if not file_path:
            return
        extracted = ProxyManager.extract_proxies_from_file(Path(file_path))
        if not extracted:
            messagebox.showwarning("Прокси не найдены", "В выбранном файле не найдено валидных прокси (IPv4:PORT).")
            return

        prompt = (
            f"Найдено {len(extracted)} валидных прокси!\n\n"
            f"Хотите запустить Pre-flight проверку прямо сейчас?\n"
            f"• 'Да' — проверить пинг/HTTP и распределить на Good/Slow/Bad.\n"
            f"• 'Нет' — просто добавить в пул good_proxies.txt без проверки."
        )
        if messagebox.askyesno("Загрузка прокси", prompt):
            self._start_preflight_check(extracted)
        else:
            added = ProxyManager.smart_append_and_merge(self.proxy_manager.good_proxies_file, extracted)
            self._refresh_proxy_tab_data()
            messagebox.showinfo("Сохранено", f"Добавлено {added} новых прокси в good_proxies.txt.")

    def _on_run_preflight_clicked(self) -> None:
        """Run pre-flight check across all existing good/slow proxies."""
        all_proxies = ProxyManager.load_proxies(self.proxy_manager.good_proxies_file) + ProxyManager.load_proxies(self.proxy_manager.slow_proxies_file)
        unique = list(dict.fromkeys(all_proxies))
        if not unique:
            messagebox.showwarning(
                "Нет прокси",
                "В пулах good_proxies.txt и slow_proxies.txt нет прокси для проверки.\n"
                "Сначала загрузите прокси из файла или вставьте из буфера обмена."
            )
            return
        self._start_preflight_check(unique)

    def _on_paste_proxies_clicked(self) -> None:
        """Paste proxies directly from clipboard with regex extraction."""
        try:
            text = self.clipboard_get()
        except Exception:
            messagebox.showwarning("Буфер пуст", "Не удалось прочитать текст из буфера обмена.")
            return
        extracted = ProxyManager.extract_proxies_from_text(text)
        if not extracted:
            messagebox.showwarning("Прокси не найдены", "В буфере обмена не найдено валидных прокси формата IP:PORT или IP:PORT:USER:PASS.")
            return

        prompt = (
            f"Извлечено из буфера {len(extracted)} валидных прокси!\n\n"
            f"Запустить Pre-flight проверку прямо сейчас?"
        )
        if messagebox.askyesno("Прокси из буфера", prompt):
            self._start_preflight_check(extracted)
        else:
            added = ProxyManager.smart_append_and_merge(self.proxy_manager.good_proxies_file, extracted)
            self._refresh_proxy_tab_data()
            messagebox.showinfo("Сохранено", f"Добавлено {added} новых прокси в good_proxies.txt.")

    def _start_preflight_check(self, proxies: List[str]) -> None:
        """Run pre-flight check asynchronously in background thread."""
        if not proxies:
            return
        self.btn_preflight.configure(state="disabled")
        self.btn_load_proxy_file.configure(state="disabled")
        self.frame_preflight_progress.pack(fill="x", padx=6, pady=(0, 10), before=self.tabview_proxies)
        self.progress_preflight.set(0.0)
        self.lbl_preflight_info.configure(text=f"Подготовка к проверке {len(proxies)} прокси...")

        self._log(f"⚡ Запуск Pre-flight проверки для {len(proxies)} прокси...")

        def worker():
            async def run():
                def on_prog(completed, total, res):
                    self.event_queue.put(("preflight_progress", completed, total, res.status))

                results = await self.proxy_manager.run_preflight_check(
                    proxies=proxies,
                    concurrency=25,
                    use_http_probe=True,
                    on_progress=on_prog,
                )
                self.event_queue.put(("preflight_done", results))

            asyncio.run(run())

        threading.Thread(target=worker, daemon=True).start()

    def _poll_queue(self) -> None:
        try:
            while True:
                msg = self.event_queue.get_nowait()
                kind = msg[0]

                if kind == "adspower_status":
                    ok, text, active_count = msg[1], msg[2], msg[3]
                    dot_color = "#10b981" if ok else "#ef4444"
                    txt_color = "#f8fafc" if ok else "#f87171"
                    self.lbl_adspower_dot.configure(text_color=dot_color)
                    self.lbl_adspower.configure(text=text, text_color=txt_color)
                    self.stat_workers.lbl_val.configure(text=f"{active_count} профилей" if ok else "Офлайн")

                elif kind == "groups_loaded":
                    sorted_groups = msg[1]
                    if hasattr(self, "combo_group") and sorted_groups:
                        self.combo_group.configure(values=sorted_groups)
                        curr = getattr(self, "current_group_name", CONFIG.adspower_group_name)
                        if curr in sorted_groups:
                            self.combo_group.set(curr)
                        elif sorted_groups:
                            self.combo_group.set(sorted_groups[0])

                elif kind == "group_selected_done":
                    choice, total_count, free_count = msg[1], msg[2], msg[3]
                    self._log(f"📁 Папка '{choice}' активирована: {free_count} своб. из {total_count} профилей.")

                elif kind == "backup_done":
                    ok, path_or_err = msg[1], msg[2]
                    if ok:
                        messagebox.showinfo("Бэкап профилей", f"Резервная копия успешно создана:\n{path_or_err}")
                        self._log(f"💾 Создан бэкап метаданных: {path_or_err}")
                    else:
                        messagebox.showerror("Ошибка бэкапа", f"Не удалось создать бэкап: {path_or_err}")

                elif kind == "update_check_result":
                    self.btn_updates.configure(state="normal", text="🔄  Проверить обновления")
                    has_update, version_info, err = msg[1], msg[2], msg[3]
                    if err:
                        self._log(f"❌ Ошибка проверки обновлений: {err}")
                        messagebox.showerror("Проверка обновлений", f"Не удалось проверить обновления:\n{err}")
                    elif not has_update:
                        local_ver = self.update_service.get_local_version()
                        ver_str = f"коммит {local_ver.short_sha}" if local_ver else "актуальная"
                        date_str = f" от {local_ver.date}" if local_ver and local_ver.date else ""
                        self._log(f"✅ У вас установлена актуальная версия ({ver_str}{date_str}).")
                        messagebox.showinfo("Обновления", f"У вас установлена самая свежая версия программы ({ver_str}{date_str})!")
                    else:
                        assert version_info is not None
                        summary_text = getattr(version_info, "changelog_summary", "").strip()
                        self._log(f"🎉 Найдено обновление: {version_info.short_sha} — {version_info.message}")
                        if summary_text:
                            self._log(f"📋 Что нового в обновлении:\n{summary_text}")

                        changelog_block = f"Что нового:\n{summary_text}\n\n" if summary_text else ""
                        update_prompt = (
                            f"🎉 Доступна новая версия программы!\n\n"
                            f"{changelog_block}"
                            f"⚠️ Пользовательские настройки (.env, shows.csv, прокси) будут сохранены.\n\n"
                            f"Обновить программу прямо сейчас в 1 клик?"
                        )
                        if messagebox.askyesno("Доступно обновление", update_prompt):
                            self._start_update_download(version_info)

                elif kind == "update_applied":
                    self.btn_updates.configure(state="normal", text="🔄  Проверить обновления")
                    ok, res_msg = msg[1], msg[2]
                    if ok:
                        self._log(f"🎉 {res_msg}")
                        summary_text = getattr(self, "_pending_update_summary", "").strip()
                        summary_block = f"\n\nЧто было обновлено:\n{summary_text}" if summary_text else ""
                        messagebox.showinfo(
                            "Обновление завершено",
                            f"{res_msg}{summary_block}\n\nПожалуйста, перезапустите приложение для вступления изменений в силу."
                        )
                    else:
                        self._log(f"❌ Ошибка обновления: {res_msg}")
                        messagebox.showerror("Ошибка обновления", res_msg)

                elif kind == "rollback_applied":
                    self.btn_rollback.configure(state="normal", text="⏪  Откатить версию")
                    ok, res_msg = msg[1], msg[2]
                    if ok:
                        self._log(f"🎉 {res_msg}")
                        messagebox.showinfo("Откат завершен", f"{res_msg}\n\nПожалуйста, перезапустите приложение для вступления изменений в силу.")
                    else:
                        self._log(f"❌ Ошибка отката: {res_msg}")
                        messagebox.showerror("Ошибка отката", res_msg)

                elif kind == "collect_logs_done":
                    self.btn_collect_logs.configure(state="normal", text="📦  Собрать логи")
                    ok, res_data = msg[1], msg[2]
                    if ok:
                        filename = Path(res_data).name
                        self._log(f"📦 Архив логов успешно сформирован: {res_data}")
                        messagebox.showinfo(
                            "Сбор логов завершен",
                            f"Диагностический архив успешно создан:\n\n{filename}\n\n"
                            f"Файл сохранен на вашем Рабочем столе и открыт в Проводнике Windows.\n"
                            f"Отправьте этот ZIP-файл разработчику для анализа."
                        )
                    else:
                        self._log(f"❌ Ошибка сбора логов: {res_data}")
                        messagebox.showerror("Ошибка сбора логов", f"Не удалось сформировать архив:\n{res_data}")

                elif kind == "show_done":
                    res: CheckResult = msg[1]
                    current, total = msg[2], msg[3]
                    self.stat_status.lbl_val.configure(text=f"Прогресс: {current}/{total}")
                    if res.show_id in self.show_cards:
                        self.show_cards[res.show_id].update_result(res)
                    self._log(f"[{res.status.value}] {res.name} — Резерв: {res.reserved}/{res.target} ({res.details})")

                elif kind == "preflight_progress":
                    completed, total, status = msg[1], msg[2], msg[3]
                    pct = completed / max(1, total)
                    self.progress_preflight.set(pct)
                    self.lbl_preflight_info.configure(
                        text=f"Проверено: {completed} / {total} ({int(pct * 100)}%) — Последний статус: {status}"
                    )

                elif kind == "preflight_done":
                    res_dict = msg[1]
                    self.btn_preflight.configure(state="normal")
                    self.btn_load_proxy_file.configure(state="normal")
                    self.frame_preflight_progress.pack_forget()

                    good_count = len(res_dict.get("good", []))
                    slow_count = len(res_dict.get("slow", []))
                    bad_count = len(res_dict.get("bad", []))
                    total = good_count + slow_count + bad_count

                    self._refresh_proxy_tab_data()
                    self._log(
                        f"⚡ Pre-flight проверка завершена ({total} прокси): "
                        f"Good: {good_count}, Slow: {slow_count}, Bad: {bad_count}. "
                        f"Списки синхронизированы (нерабочие/медленные удалены из good_proxies.txt)."
                    )
                    messagebox.showinfo(
                        "Pre-flight проверка завершена",
                        f"Результаты проверки ({total} прокси):\n\n"
                        f"✅ Быстрые (Good <1.5s): {good_count} шт.\n"
                        f"⚠️ Резервные (Slow 1.5–2.5s): {slow_count} шт.\n"
                        f"❌ Нерабочие (Bad >2.5s): {bad_count} шт.\n\n"
                        f"Файлы синхронизированы: медленные и нерабочие прокси удалены из data/good_proxies.txt,\n"
                        f"списки сохранены в data/good_proxies.txt, data/slow_proxies.txt и data/bad_proxies.txt.",
                    )

                elif kind == "proxy_pool_slow_transition":
                    self._log("⚠️ [ВНИМАНИЕ] Пул быстрых прокси исчерпан! Чекер переключился на резервный пул медленных прокси.")
                    if hasattr(self, "stat_proxies"):
                        self.stat_proxies.lbl_val.configure(text="⚠️ Медленный пул", text_color="#fbbf24")

                elif kind == "check_completed":
                    results: List[CheckResult] = msg[1]
                    self.is_running = False
                    self.btn_start.configure(state="normal", text="▶  Запустить проверку")
                    self.stat_status.lbl_val.configure(text="✅ Завершено", text_color="#10b981")
                    total_res = sum(r.reserved for r in results)
                    total_tgt = sum(r.target for r in results)
                    self.stat_reserved.lbl_val.configure(text=f"{total_res} / {total_tgt}")
                    self._log("🎉 Проверка успешно завершена. Отчет сохранен в report.csv.")
                    self._update_blocked_badge()
                    self._refresh_proxy_tab_data()

                    # Check for blocked profiles recorded in this latest check
                    blocked = self.profile_manager.get_session_blocked_profiles()
                    if blocked:
                        self._log("⚠️ =========================================")
                        self._log(f"⚠️ ВНИМАНИЕ: Во время последней проверки были заблокированы {len(blocked)} профилей:")
                        details_lines = []
                        for bp in blocked:
                            info = f"• {bp['name']} (ID: {bp['user_id']}) | Прокси: {bp.get('proxy', 'N/A')}"
                            self._log(f"   🚫 {info} — {bp.get('reason', 'Заблокирован')}")
                            details_lines.append(info)
                        self._log("📝 Список заблокированных профилей последней проверки сохранен в 'data/blocked_profiles.txt'.")
                        self._log("⚠️ =========================================")

                        self._show_blocked_profiles_modal()
                    else:
                        messagebox.showinfo("Готово", "Проверка завершена! Результаты сохранены в report.csv.")

                elif kind == "check_failed":
                    self.is_running = False
                    self.btn_start.configure(state="normal", text="▶  Запустить проверку")
                    self.stat_status.lbl_val.configure(text="❌ Ошибка", text_color="#ef4444")
                    self._update_blocked_badge()
                    err = msg[1]
                    self._log(f"❌ Ошибка: {err}")

                    blocked = self.profile_manager.get_session_blocked_profiles()
                    if blocked:
                        self._log("⚠️ =========================================")
                        self._log(f"⚠️ ВНИМАНИЕ: Во время проверки были заблокированы {len(blocked)} профилей:")
                        for bp in blocked:
                            info = f"• {bp['name']} (ID: {bp['user_id']}) | Прокси: {bp.get('proxy', 'N/A')}"
                            self._log(f"   🚫 {info} — {bp.get('reason', 'Заблокирован')}")
                        self._log("📝 Список заблокированных профилей сохранен в 'data/blocked_profiles.txt'.")
                        self._log("⚠️ =========================================")
                        self._show_blocked_profiles_modal()
                    else:
                        messagebox.showerror("Ошибка проверки", err)

        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _open_file(self, path: Path) -> None:
        if not path.exists():
            messagebox.showwarning("Файл не найден", f"Файл {path} еще не создан.")
            return
        os.startfile(path)
        if path == CONFIG.shows_csv:
            self._load_shows_preview()

    def _open_folder(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(path)


if __name__ == "__main__":
    app = EtixGuiApp()
    app.mainloop()
