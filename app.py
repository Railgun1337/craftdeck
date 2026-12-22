"""CraftDeck — dark-themed, Shockbyte-style control panel for local Minecraft servers."""

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox

import customtkinter as ctk

import server as sv

APP_DIR = os.path.dirname(os.path.abspath(__file__))
CFG_PATH = os.path.join(APP_DIR, "instances.json")

COL = {
    "bg": "#0b0f14",
    "sidebar": "#0f141b",
    "panel": "#121923",
    "panel_hi": "#172230",
    "card": "#141d29",
    "card_hi": "#1b2a3c",
    "border": "#223143",
    "text": "#e6edf3",
    "dim": "#7d8b9b",
    "accent": "#22c55e",
    "accent_hi": "#16a34a",
    "accent_text": "#052e16",
    "blue": "#38bdf8",
    "red": "#ef4444",
    "red_hi": "#b91c1c",
    "amber": "#fbbf24",
    "purple": "#a78bfa",
}

STATUS_META = {
    sv.STOPPED: ("Stopped", "#5b6470"),
    sv.STARTING: ("Starting…", COL["amber"]),
    sv.RUNNING: ("Running", COL["accent"]),
    sv.STOPPING: ("Stopping…", COL["amber"]),
    sv.CRASHED: ("Crashed", COL["red"]),
    sv.MISSING: ("Not found", COL["dim"]),
}


def classify_line(text):
    if sv.DONE_RE.search(text):
        return "ok"
    up = text.upper()
    if "ERROR" in up or "FATAL" in up or "EXCEPTION" in up:
        return "error"
    if "WARN" in up:
        return "warn"
    return "info"


def human_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0


def _set_windows_app_id():
    """Give the process its own taskbar identity so Windows shows our icon, not pythonw's."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("CraftDeck.MinecraftServerPanel.1")
    except Exception:  # noqa: BLE001 — cosmetic only
        pass


class App(ctk.CTk):
    def __init__(self):
        _set_windows_app_id()
        super().__init__()
        ctk.set_appearance_mode("dark")
        self.title("CraftDeck — Minecraft Server Panel")
        self.geometry("1220x800")
        self.minsize(1020, 680)
        self.configure(fg_color=COL["bg"])
        icon = os.path.join(APP_DIR, "assets", "craftdeck.ico")
        if os.path.isfile(icon):
            try:
                self.iconbitmap(icon)
            except tk.TclError:
                pass

        fams = set(tkfont.families())
        mono = next((f for f in ("Cascadia Mono", "JetBrains Mono", "Consolas", "Courier New") if f in fams), "Courier New")
        self.mono_family = mono
        self.f_title = ctk.CTkFont(family="Segoe UI", size=22, weight="bold")
        self.f_bold = ctk.CTkFont(family="Segoe UI", size=13, weight="bold")
        self.f_ui = ctk.CTkFont(family="Segoe UI", size=13)
        self.f_small = ctk.CTkFont(family="Segoe UI", size=12)
        self.f_tiny = ctk.CTkFont(family="Segoe UI", size=11)
        self.f_section = ctk.CTkFont(family="Segoe UI", size=12, weight="bold")
        self.f_mono = ctk.CTkFont(family=mono, size=12)
        self.f_mono_small = ctk.CTkFont(family=mono, size=11)

        self.q = queue.Queue()
        self.instances = {}
        self.order = []
        self.managers = {}
        self.buffers = {}
        self.infos = {}
        self.cards = {}
        self.current = None
        self.last_selected = None
        self.backup_running = False
        self.update_running = False
        self.update_iid = None
        self.update_available = {}
        self.auto_update_attempted = set()
        self._last_player_poll = 0.0
        self.files_rel = ""
        self.editor_file = None
        self.editor_enc = "utf-8"
        self.prop_rows = []
        self.prop_entries = []

        self.grid_columnconfigure(0, weight=0)
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._build_sidebar()
        self._build_main()
        self.tray = None
        self._tray_notified = False
        self._setup_tray()
        self.protocol("WM_DELETE_WINDOW",
                      self._hide_to_tray if self.tray else self._on_close)

        loaded = self._load_config()
        if loaded:
            if self.last_selected in self.instances:
                self.select_instance(self.last_selected)
            elif self.order:
                self.select_instance(self.order[0])
        else:
            self._first_run_discover()

        self._show_selection()
        self._update_tray_title()

        self.after(80, self._drain_events)
        self.after(1000, self._tick)
        self.after(1500, self._check_all_updates)
        self.after(3 * 3600 * 1000, self._periodic_update_check)

    # -------------------------------------------------------------------- tray

    def _setup_tray(self):
        try:
            import pystray
            from PIL import Image
        except ImportError:
            return
        try:
            image = Image.open(os.path.join(APP_DIR, "assets", "craftdeck.png"))
        except OSError:
            return
        menu = pystray.Menu(
            pystray.MenuItem("Open CraftDeck", lambda _i, _it: self.q.put({"kind": "tray_open"}), default=True),
            pystray.MenuItem("Quit CraftDeck", lambda _i, _it: self.q.put({"kind": "tray_quit"})),
        )
        self.tray = pystray.Icon("craftdeck", image, "CraftDeck — Minecraft Server Panel", menu)
        try:
            self.tray.run_detached()
        except Exception:  # noqa: BLE001 — older pystray: run in a daemon thread
            threading.Thread(target=self.tray.run, daemon=True).start()

    def _update_tray_title(self):
        if not self.tray:
            return
        n = sum(1 for m in self.managers.values() if m.is_active())
        title = (f"CraftDeck — {n} server{'s' if n != 1 else ''} running"
                 if n else "CraftDeck — Minecraft Server Panel")
        try:
            self.tray.title = title
        except Exception:  # noqa: BLE001 — cosmetic only
            pass

    def _hide_to_tray(self):
        if not self.tray:
            self._on_close()
            return
        self.withdraw()
        if not self._tray_notified:
            self._tray_notified = True
            try:
                self.tray.notify("CraftDeck is still running in the system tray.\n"
                                 "Double-click the tray icon to reopen.", "CraftDeck")
            except Exception:  # noqa: BLE001 — cosmetic only
                pass

    def _show_from_tray(self):
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except tk.TclError:
            pass

    def _quit_from_tray(self):
        self._show_from_tray()
        self._on_close()

    # ------------------------------------------------------------------ layout

    def _build_sidebar(self):
        sb = ctk.CTkFrame(self, fg_color=COL["sidebar"], corner_radius=0, width=292)
        sb.grid(row=0, column=0, sticky="nsew")
        sb.grid_propagate(False)
        sb.grid_rowconfigure(1, weight=1)
        sb.grid_columnconfigure(0, weight=1)

        head = ctk.CTkFrame(sb, fg_color="transparent")
        head.grid(row=0, column=0, sticky="ew", padx=18, pady=(20, 14))
        bar = ctk.CTkFrame(head, fg_color=COL["accent"], width=4, height=34, corner_radius=2)
        bar.pack(side="left", padx=(0, 10))
        tbox = ctk.CTkFrame(head, fg_color="transparent")
        tbox.pack(side="left")
        ctk.CTkLabel(tbox, text="CraftDeck", font=ctk.CTkFont(family="Segoe UI", size=21, weight="bold"),
                     text_color=COL["text"]).pack(anchor="w")
        ctk.CTkLabel(tbox, text="minecraft server control", font=self.f_tiny,
                     text_color=COL["dim"]).pack(anchor="w")

        self.list_frame = ctk.CTkScrollableFrame(sb, fg_color="transparent", scrollbar_button_color=COL["border"],
                                                 scrollbar_button_hover_color=COL["card_hi"])
        self.list_frame.grid(row=1, column=0, sticky="nsew", padx=(12, 6), pady=0)

        foot = ctk.CTkFrame(sb, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", padx=14, pady=14)
        foot.grid_columnconfigure(0, weight=1)
        ctk.CTkButton(foot, text="+  Add server", height=36, corner_radius=9, font=self.f_bold,
                      fg_color=COL["accent"], hover_color=COL["accent_hi"], text_color=COL["accent_text"],
                      command=self._add_via_dialog).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        ctk.CTkButton(foot, text="Discover servers", height=32, corner_radius=9, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._discover).grid(row=1, column=0, sticky="ew")

    def _build_main(self):
        main = ctk.CTkFrame(self, fg_color=COL["bg"], corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_columnconfigure(0, weight=1)
        main.grid_rowconfigure(0, weight=1)
        self.main = main

        self.empty_frame = ctk.CTkFrame(main, fg_color="transparent")
        ctk.CTkLabel(self.empty_frame, text="No server selected", font=ctk.CTkFont(family="Segoe UI", size=24, weight="bold"),
                     text_color=COL["dim"]).pack(pady=(0, 8))
        ctk.CTkLabel(self.empty_frame, text="Add a server folder or run Discover to find Minecraft servers on this PC.",
                     font=self.f_ui, text_color=COL["dim"]).pack(pady=(0, 18))
        ctk.CTkButton(self.empty_frame, text="+  Add server folder", height=38, corner_radius=9, font=self.f_bold,
                      fg_color=COL["accent"], hover_color=COL["accent_hi"], text_color=COL["accent_text"],
                      command=self._add_via_dialog).pack()

        self.inner = ctk.CTkFrame(main, fg_color="transparent")
        self.inner.grid(row=0, column=0, sticky="nsew", padx=22, pady=(18, 16))
        self.inner.grid_columnconfigure(0, weight=1)
        self.inner.grid_rowconfigure(2, weight=1)

        # header -------------------------------------------------------------
        header = ctk.CTkFrame(self.inner, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew")
        header.grid_columnconfigure(0, weight=1)
        left = ctk.CTkFrame(header, fg_color="transparent")
        left.grid(row=0, column=0, sticky="w")
        self.title_lbl = ctk.CTkLabel(left, text="", font=self.f_title, text_color=COL["text"])
        self.title_lbl.pack(anchor="w")
        chip_row = ctk.CTkFrame(left, fg_color="transparent")
        chip_row.pack(anchor="w", pady=(5, 0))
        self.chips = []
        for i in range(3):
            lbl = ctk.CTkLabel(chip_row, text="", font=self.f_tiny, text_color=COL["text"],
                               fg_color=COL["card"], corner_radius=8, padx=8, pady=2)
            lbl.grid(row=0, column=i, padx=(0, 6))
            self.chips.append(lbl)
        self.update_chip = ctk.CTkButton(chip_row, text="", height=24, width=40, corner_radius=8,
                                         font=self.f_tiny, fg_color=COL["amber"], hover_color="#d97706",
                                         text_color="#1c1917", command=self._click_update_chip)
        self.update_chip.grid(row=0, column=3, padx=(0, 6))
        self.update_chip.grid_remove()
        self.path_lbl = ctk.CTkLabel(left, text="", font=self.f_tiny, text_color=COL["dim"])
        self.path_lbl.pack(anchor="w", pady=(4, 0))

        right = ctk.CTkFrame(header, fg_color="transparent")
        right.grid(row=0, column=1, sticky="e")
        self.badge = ctk.CTkLabel(right, text="Stopped", font=self.f_bold, corner_radius=10,
                                  fg_color=COL["card"], text_color=COL["dim"], padx=12, pady=4)
        self.badge.pack(anchor="e")
        self.uptime_lbl = ctk.CTkLabel(right, text="", font=self.f_tiny, text_color=COL["dim"])
        self.uptime_lbl.pack(anchor="e", pady=(5, 0))
        self.stats_lbl = ctk.CTkLabel(right, text="", font=self.f_tiny, text_color=COL["dim"])
        self.stats_lbl.pack(anchor="e")

        # controls -----------------------------------------------------------
        bar = ctk.CTkFrame(self.inner, fg_color=COL["panel"], corner_radius=12)
        bar.grid(row=1, column=0, sticky="ew", pady=(14, 10))
        bar.grid_columnconfigure(8, weight=1)
        self.btn_start = ctk.CTkButton(bar, text="▶  Start", width=100, height=34, corner_radius=8, font=self.f_bold,
                                       fg_color=COL["accent"], hover_color=COL["accent_hi"], text_color=COL["accent_text"],
                                       command=lambda: self.managers[self.current].start())
        self.btn_stop = ctk.CTkButton(bar, text="■  Stop", width=100, height=34, corner_radius=8, font=self.f_bold,
                                      fg_color=COL["red"], hover_color=COL["red_hi"], text_color="#ffffff",
                                      command=lambda: self.managers[self.current].stop())
        self.btn_restart = ctk.CTkButton(bar, text="↻  Restart", width=104, height=34, corner_radius=8, font=self.f_bold,
                                         fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                                         command=lambda: self.managers[self.current].restart())
        self.btn_kill = ctk.CTkButton(bar, text="✕  Kill", width=88, height=34, corner_radius=8, font=self.f_bold,
                                      fg_color=COL["card"], hover_color=COL["red_hi"], text_color=COL["text"],
                                      command=lambda: self.managers[self.current].kill())
        self.btn_open = ctk.CTkButton(bar, text="Folder", width=84, height=34, corner_radius=8, font=self.f_bold,
                                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                                      command=self._open_folder)
        for i, b in enumerate((self.btn_start, self.btn_stop, self.btn_restart, self.btn_kill, self.btn_open)):
            b.grid(row=0, column=i, padx=(10 if i == 0 else 6, 0), pady=10)

        ctk.CTkLabel(bar, text="Memory", font=self.f_small, text_color=COL["dim"]).grid(row=0, column=9, padx=(16, 4))
        self.ram_min = ctk.CTkEntry(bar, width=52, height=30, font=self.f_mono, justify="center")
        self.ram_min.grid(row=0, column=10)
        ctk.CTkLabel(bar, text="–", font=self.f_small, text_color=COL["dim"]).grid(row=0, column=11, padx=4)
        self.ram_max = ctk.CTkEntry(bar, width=52, height=30, font=self.f_mono, justify="center")
        self.ram_max.grid(row=0, column=12)
        ctk.CTkLabel(bar, text="GB", font=self.f_small, text_color=COL["dim"]).grid(row=0, column=13, padx=(4, 8))
        ctk.CTkButton(bar, text="Save", width=56, height=30, corner_radius=8, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._save_ram).grid(row=0, column=14, padx=(0, 10))
        self.ram_hint = ctk.CTkLabel(bar, text="", font=self.f_tiny, text_color=COL["accent"])
        self.ram_hint.grid(row=0, column=8, sticky="e")

        # tabs ---------------------------------------------------------------
        self.tabview = ctk.CTkTabview(self.inner, fg_color=COL["panel"], corner_radius=12,
                                      segmented_button_fg_color=COL["sidebar"],
                                      segmented_button_selected_color=COL["card_hi"],
                                      segmented_button_selected_hover_color=COL["card_hi"],
                                      segmented_button_unselected_color=COL["sidebar"],
                                      segmented_button_unselected_hover_color=COL["card"],
                                      text_color=COL["text"])
        self.tabview.grid(row=2, column=0, sticky="nsew")
        for name in ("Console", "Files", "Properties", "Players", "Backups", "Settings"):
            self.tabview.add(name)
        self._build_console_tab()
        self._build_files_tab()
        self._build_properties_tab()
        self._build_players_tab()
        self._build_backups_tab()
        self._build_settings_tab()

    # ---------------------------------------------------------------- console

    def _build_console_tab(self):
        tab = self.tabview.tab("Console")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        frame = ctk.CTkFrame(tab, fg_color=COL["bg"], corner_radius=10)
        frame.grid(row=0, column=0, sticky="nsew", padx=2, pady=(2, 8))
        frame.grid_columnconfigure(0, weight=1)
        frame.grid_rowconfigure(0, weight=1)
        self.console_text = tk.Text(frame, bg=COL["bg"], fg=COL["text"], relief="flat", bd=0,
                                    highlightthickness=0, wrap="char", state="disabled",
                                    insertbackground=COL["text"], selectbackground="#1e3a5f",
                                    font=(self.mono_family, 10), padx=10, pady=8, spacing1=1)
        self.console_text.grid(row=0, column=0, sticky="nsew", padx=(4, 0), pady=4)
        sb = ctk.CTkScrollbar(frame, command=self.console_text.yview,
                              button_color=COL["border"], button_hover_color=COL["card_hi"])
        sb.grid(row=0, column=1, sticky="ns", padx=(0, 4), pady=4)
        self.console_text.configure(yscrollcommand=sb.set)
        for name in ("info", "sys", "warn", "error", "cmd", "ok"):
            self.console_text.tag_configure(name, foreground={
                "info": COL["text"], "sys": COL["dim"], "warn": COL["amber"],
                "error": COL["red"], "cmd": COL["blue"], "ok": COL["accent"],
            }[name])

        row = ctk.CTkFrame(tab, fg_color="transparent")
        row.grid(row=1, column=0, sticky="ew", padx=2, pady=(0, 2))
        row.grid_columnconfigure(0, weight=1)
        self.cmd_entry = ctk.CTkEntry(row, placeholder_text="Send a command to the server…  e.g.  say hello",
                                      height=36, corner_radius=9, font=self.f_mono)
        self.cmd_entry.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.cmd_entry.bind("<Return>", lambda _e: self._send_command())
        self.btn_send = ctk.CTkButton(row, text="Send", width=84, height=36, corner_radius=9, font=self.f_bold,
                                      fg_color=COL["accent"], hover_color=COL["accent_hi"],
                                      text_color=COL["accent_text"], command=self._send_command)
        self.btn_send.grid(row=0, column=1)

    def _console_insert(self, text, tag="info", scroll=True):
        t = self.console_text
        t.configure(state="normal")
        t.insert("end", text + "\n", tag)
        lines = int(t.index("end-1c").split(".")[0])
        if lines > 6000:
            t.delete("1.0", f"{lines - 5000}.0")
        t.configure(state="disabled")
        if scroll:
            t.see("end")

    def _console_render(self):
        t = self.console_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        t.configure(state="disabled")
        buf = self.buffers.get(self.current) if self.current else None
        if buf:
            for tag, text in list(buf)[-1500:]:
                self._console_insert(text, tag, scroll=False)
            t.see("end")

    def _send_command(self):
        iid = self.current
        if not iid:
            return
        text = self.cmd_entry.get().strip()
        if not text:
            return
        if self.managers[iid].send_command(text):
            self.cmd_entry.delete(0, "end")

    # ------------------------------------------------------------------ files

    def _build_files_tab(self):
        tab = self.tabview.tab("Files")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=2, pady=(2, 8))
        bar.grid_columnconfigure(1, weight=1)
        self.files_up_btn = ctk.CTkButton(bar, text="⬆  Up", width=70, height=30, corner_radius=8, font=self.f_small,
                                          fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                                          command=self._files_up)
        self.files_up_btn.grid(row=0, column=0)
        self.files_path_label = ctk.CTkLabel(bar, text="/", font=self.f_mono_small, text_color=COL["dim"])
        self.files_path_label.grid(row=0, column=1, sticky="w", padx=10)
        ctk.CTkButton(bar, text="Refresh", width=74, height=30, corner_radius=8, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._files_render).grid(row=0, column=2, padx=(0, 6))
        ctk.CTkButton(bar, text="Open in Explorer", width=118, height=30, corner_radius=8, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._open_folder).grid(row=0, column=3)

        body = ctk.CTkFrame(tab, fg_color="transparent")
        body.grid(row=1, column=0, sticky="nsew", padx=2)
        body.grid_columnconfigure(1, weight=1)
        body.grid_rowconfigure(0, weight=1)
        self.files_list = ctk.CTkScrollableFrame(body, fg_color=COL["bg"], corner_radius=10, width=270,
                                                 scrollbar_button_color=COL["border"],
                                                 scrollbar_button_hover_color=COL["card_hi"])
        self.files_list.grid(row=0, column=0, sticky="nsew", padx=(0, 10), pady=(0, 2))

        editor = ctk.CTkFrame(body, fg_color=COL["bg"], corner_radius=10)
        editor.grid(row=0, column=1, sticky="nsew", pady=(0, 2))
        editor.grid_columnconfigure(0, weight=1)
        editor.grid_rowconfigure(1, weight=1)
        erow = ctk.CTkFrame(editor, fg_color="transparent")
        erow.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 4))
        erow.grid_columnconfigure(0, weight=1)
        self.editor_name = ctk.CTkLabel(erow, text="Select a file to view or edit", font=self.f_mono_small,
                                        text_color=COL["dim"], anchor="w")
        self.editor_name.grid(row=0, column=0, sticky="w")
        self.editor_hint = ctk.CTkLabel(erow, text="", font=self.f_tiny, text_color=COL["accent"])
        self.editor_hint.grid(row=0, column=1, padx=8)
        self.btn_save_file = ctk.CTkButton(erow, text="Save", width=68, height=28, corner_radius=8, font=self.f_small,
                                           fg_color=COL["accent"], hover_color=COL["accent_hi"],
                                           text_color=COL["accent_text"], state="disabled",
                                           command=self._save_file)
        self.btn_save_file.grid(row=0, column=2)
        self.editor_text = ctk.CTkTextbox(editor, font=self.f_mono, wrap="none", fg_color=COL["panel"],
                                          text_color=COL["text"], corner_radius=8,
                                          scrollbar_button_color=COL["border"],
                                          scrollbar_button_hover_color=COL["card_hi"])
        self.editor_text.grid(row=1, column=0, sticky="nsew", padx=8, pady=(0, 8))
        self.editor_text.configure(state="disabled")

    def _files_up(self):
        if not self.files_rel:
            return
        parent = os.path.dirname(self.files_rel)
        if parent in (".", ""):
            parent = ""
        self.files_rel = parent
        self._files_render()

    def _files_navigate(self, rel):
        self.files_rel = "" if rel in (".", "") else os.path.normpath(rel)
        self._files_render()

    def _files_render(self):
        for w in self.files_list.winfo_children():
            w.destroy()
        iid = self.current
        if not iid:
            return
        folder = self.instances[iid]["path"]
        base = os.path.join(folder, self.files_rel)
        if not os.path.isdir(base):
            self.files_rel = ""
            base = folder
        self.files_path_label.configure(text="/" + self.files_rel.replace("\\", "/") if self.files_rel else "/")
        self.files_up_btn.configure(state="normal" if self.files_rel else "disabled")
        try:
            entries = sorted(os.scandir(base),
                             key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        except OSError as e:
            ctk.CTkLabel(self.files_list, text=f"Cannot read folder:\n{e}", font=self.f_small,
                         text_color=COL["red"]).pack(pady=10)
            return
        if not entries:
            ctk.CTkLabel(self.files_list, text="(empty)", font=self.f_small, text_color=COL["dim"]).pack(pady=10)
        for e in entries:
            try:
                isdir = e.is_dir(follow_symlinks=False)
            except OSError:
                isdir = False
            label = ("▸ " if isdir else "   ") + e.name
            if isdir:
                cmd = (lambda n=e.name: self._files_navigate(os.path.join(self.files_rel, n)))
            else:
                cmd = (lambda n=e.name: self._files_open(os.path.join(self.files_rel, n)))
            ctk.CTkButton(self.files_list, text=label, anchor="w", height=26, corner_radius=6,
                          fg_color="transparent", hover_color=COL["card_hi"], text_color=COL["text"],
                          font=self.f_small, command=cmd).pack(fill="x", padx=4, pady=1)

    def _files_open(self, rel):
        iid = self.current
        if not iid:
            return
        path = os.path.join(self.instances[iid]["path"], rel)
        try:
            size = os.path.getsize(path)
        except OSError as e:
            messagebox.showerror("CraftDeck", f"Cannot open file:\n{e}")
            return
        if size > 1_500_000:
            messagebox.showinfo("CraftDeck", f"That file is {human_size(size)} — too large to edit here.\nUse Open in Explorer.")
            return
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            messagebox.showerror("CraftDeck", f"Cannot read file:\n{e}")
            return
        if b"\x00" in data[:4096]:
            messagebox.showinfo("CraftDeck", "This looks like a binary file and can't be edited as text.")
            return
        try:
            text = data.decode("utf-8")
            enc = "utf-8"
        except UnicodeDecodeError:
            text = data.decode("cp1252", "replace")
            enc = "cp1252"
        self.editor_file = rel
        self.editor_enc = enc
        self.editor_name.configure(text=f"{rel}   ·   {human_size(size)}", text_color=COL["text"])
        self.editor_hint.configure(text="")
        self.editor_text.configure(state="normal")
        self.editor_text.delete("1.0", "end")
        self.editor_text.insert("1.0", text)
        self.btn_save_file.configure(state="normal")

    def _save_file(self):
        iid = self.current
        if not iid or not self.editor_file:
            return
        path = os.path.join(self.instances[iid]["path"], self.editor_file)
        data = self.editor_text.get("1.0", "end-1c")
        try:
            with open(path, "w", encoding=self.editor_enc, errors="replace", newline="") as f:
                f.write(data)
        except OSError as e:
            messagebox.showerror("CraftDeck", f"Save failed:\n{e}")
            return
        self.editor_hint.configure(text="Saved ✓")
        self.after(2500, lambda: self.editor_hint.configure(text="") if self.editor_file else None)

    # ------------------------------------------------------------- properties

    def _build_properties_tab(self):
        tab = self.tabview.tab("Properties")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=2, pady=(2, 6))
        ctk.CTkButton(bar, text="Reload", width=74, height=30, corner_radius=8, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._props_load).pack(side="left")
        ctk.CTkButton(bar, text="Save", width=68, height=30, corner_radius=8, font=self.f_small,
                      fg_color=COL["accent"], hover_color=COL["accent_hi"], text_color=COL["accent_text"],
                      command=self._props_save).pack(side="left", padx=(8, 0))
        self.props_hint = ctk.CTkLabel(bar, text="server.properties — changes take effect after a restart",
                                       font=self.f_tiny, text_color=COL["dim"])
        self.props_hint.pack(side="left", padx=12)
        self.props_frame = ctk.CTkScrollableFrame(tab, fg_color=COL["bg"], corner_radius=10,
                                                  scrollbar_button_color=COL["border"],
                                                  scrollbar_button_hover_color=COL["card_hi"])
        self.props_frame.grid(row=1, column=0, sticky="nsew", padx=2, pady=(0, 2))

    def _props_load(self):
        for w in self.props_frame.winfo_children():
            w.destroy()
        self.prop_rows = []
        self.prop_entries = []
        self.props_hint.configure(text="server.properties — changes take effect after a restart", text_color=COL["dim"])
        iid = self.current
        if not iid:
            return
        path = os.path.join(self.instances[iid]["path"], "server.properties")
        if not os.path.isfile(path):
            ctk.CTkLabel(self.props_frame, text="server.properties not found in this server folder",
                         font=self.f_small, text_color=COL["dim"]).grid(row=0, column=0, padx=10, pady=12)
            return
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                lines = f.read().splitlines()
        except OSError as e:
            ctk.CTkLabel(self.props_frame, text=f"Cannot read file: {e}", font=self.f_small,
                         text_color=COL["red"]).grid(row=0, column=0, padx=10, pady=12)
            return
        self.props_frame.grid_columnconfigure(1, weight=1)
        row = 0
        for raw in lines:
            s = raw.strip()
            if not s or s.startswith("#") or s.startswith("!"):
                self.prop_rows.append(("raw", raw))
                continue
            key, _sep, val = raw.partition("=")
            self.prop_rows.append(("pair", key, val))
            ctk.CTkLabel(self.props_frame, text=key.strip(), font=self.f_mono_small, text_color=COL["dim"],
                         anchor="w", width=240).grid(row=row, column=0, sticky="w", padx=(10, 4), pady=2)
            ent = ctk.CTkEntry(self.props_frame, height=28, font=self.f_mono_small, corner_radius=6)
            ent.insert(0, val.strip())
            ent.grid(row=row, column=1, sticky="ew", padx=(0, 12), pady=2)
            self.prop_entries.append(ent)
            row += 1

    def _props_save(self):
        iid = self.current
        if not iid or not self.prop_rows:
            return
        path = os.path.join(self.instances[iid]["path"], "server.properties")
        out = []
        ei = 0
        for row in self.prop_rows:
            if row[0] == "raw":
                out.append(row[1])
            else:
                out.append(f"{row[1]}={self.prop_entries[ei].get()}")
                ei += 1
        try:
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write("\n".join(out) + "\n")
        except OSError as e:
            messagebox.showerror("CraftDeck", f"Save failed:\n{e}")
            return
        self.props_hint.configure(text="Saved ✓  (restart the server to apply)", text_color=COL["accent"])

    # ---------------------------------------------------------------- players

    def _build_players_tab(self):
        tab = self.tabview.tab("Players")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(2, weight=1)
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=2, pady=(2, 6))
        ctk.CTkButton(bar, text="Refresh", width=74, height=30, corner_radius=8, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._players_refresh).pack(side="left")
        self.players_hint = ctk.CTkLabel(bar, text="", font=self.f_tiny, text_color=COL["dim"])
        self.players_hint.pack(side="left", padx=12)

        act = ctk.CTkFrame(tab, fg_color=COL["bg"], corner_radius=10)
        act.grid(row=1, column=0, sticky="ew", padx=2, pady=(0, 8))
        act.grid_columnconfigure(0, weight=0)
        ctk.CTkLabel(act, text="Player", font=self.f_small, text_color=COL["dim"]).grid(row=0, column=0, padx=(12, 6), pady=8)
        self.player_name = ctk.CTkEntry(act, placeholder_text="username", width=160, height=30, font=self.f_mono_small)
        self.player_name.grid(row=0, column=1, padx=(0, 10))
        actions = [
            ("Op", "op {name}"), ("Deop", "deop {name}"),
            ("Whitelist +", "whitelist add {name}"), ("Whitelist −", "whitelist remove {name}"),
            ("Kick", "kick {name}"), ("Ban", "ban {name}"), ("Pardon", "pardon {name}"),
        ]
        for i, (label, tpl) in enumerate(actions):
            ctk.CTkButton(act, text=label, height=30, corner_radius=8, font=self.f_small,
                          width=94 if len(label) > 5 else 58,
                          fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                          command=lambda t=tpl: self._player_action(t)).grid(row=0, column=2 + i, padx=3, pady=8)

        cards = ctk.CTkFrame(tab, fg_color="transparent")
        cards.grid(row=2, column=0, sticky="nsew", padx=2, pady=(0, 2))
        cards.grid_columnconfigure(0, weight=1)
        cards.grid_columnconfigure(1, weight=1)
        cards.grid_rowconfigure(1, weight=1)
        cards.grid_rowconfigure(2, weight=1)
        self.player_cards = {}

        # live online-players card (fed by polling the server's `list` command)
        online_card = ctk.CTkFrame(cards, fg_color=COL["bg"], corner_radius=10)
        online_card.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 8))
        online_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(online_card, text="ONLINE NOW", font=self.f_section, text_color=COL["dim"]).grid(
            row=0, column=0, sticky="w", padx=12, pady=(8, 0))
        online_body = ctk.CTkLabel(online_card, text="Server is offline", font=self.f_bold,
                                   text_color=COL["dim"], justify="left", anchor="w", wraplength=780)
        online_body.grid(row=1, column=0, sticky="w", padx=12, pady=(2, 10))
        self.player_cards["online"] = online_body

        specs = [("ops", "Operators", 1, 0), ("whitelist", "Whitelist", 1, 1),
                 ("banned", "Banned", 2, 0), ("known", "Known players", 2, 1)]
        for key, title, r, c in specs:
            card = ctk.CTkFrame(cards, fg_color=COL["bg"], corner_radius=10)
            card.grid(row=r, column=c, sticky="nsew", padx=(0 if c == 0 else 8, 0), pady=(0 if r == 1 else 8, 0))
            card.grid_columnconfigure(0, weight=1)
            card.grid_rowconfigure(1, weight=1)
            ctk.CTkLabel(card, text=title.upper(), font=self.f_section, text_color=COL["dim"]).grid(
                row=0, column=0, sticky="w", padx=12, pady=(8, 2))
            body = ctk.CTkLabel(card, text="—", font=self.f_mono_small, text_color=COL["text"],
                                justify="left", anchor="nw", wraplength=330)
            body.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 8))
            self.player_cards[key] = body

    def _players_refresh(self):
        iid = self.current
        if not iid:
            return
        folder = self.instances[iid]["path"]

        def read_json(name):
            try:
                with open(os.path.join(folder, name), "r", encoding="utf-8") as f:
                    v = json.load(f)
                return v if isinstance(v, list) else []
            except (OSError, ValueError):
                return []

        ops = [f"{p.get('name', '?')}  (lvl {p.get('level', 4)})" for p in read_json("ops.json") if isinstance(p, dict)]
        wl = [p.get("name", "?") for p in read_json("whitelist.json") if isinstance(p, dict)]
        banned = [p.get("name", "?") for p in read_json("banned-players.json") if isinstance(p, dict)]
        known = sorted({p.get("name", "?") for p in read_json("usercache.json") if isinstance(p, dict)})
        shown = known[:40]
        if len(known) > 40:
            shown.append(f"… +{len(known) - 40} more")

        def fmt(items):
            return "\n".join(items) if items else "—"

        self.player_cards["ops"].configure(text=fmt(ops))
        self.player_cards["whitelist"].configure(text=fmt(wl))
        self.player_cards["banned"].configure(text=fmt(banned))
        self.player_cards["known"].configure(text=", ".join(shown) if shown else "—")
        m = self.managers.get(iid)
        if m and m.status == sv.RUNNING:
            names = list(m.online_players)
            cap = m.max_players or 20
            if names:
                self.player_cards["online"].configure(
                    text=f"{len(names)} / {cap} online  —  " + ", ".join(names), text_color=COL["accent"])
            else:
                self.player_cards["online"].configure(
                    text=f"0 / {cap} online  —  nobody is connected right now", text_color=COL["text"])
        elif m and m.status in (sv.STARTING, sv.STOPPING):
            self.player_cards["online"].configure(text="Server is starting…", text_color=COL["dim"])
        else:
            self.player_cards["online"].configure(text="Server is offline", text_color=COL["dim"])
        if m and m.status in (sv.RUNNING, sv.STARTING):
            self.players_hint.configure(text="Live list refreshes every 5s while running", text_color=COL["dim"])
        else:
            self.players_hint.configure(text="Start the server to run Op / Kick / Ban actions", text_color=COL["amber"])

    def _player_action(self, template):
        iid = self.current
        if not iid:
            return
        name = self.player_name.get().strip()
        if not name:
            self.players_hint.configure(text="Type a player name first", text_color=COL["amber"])
            return
        m = self.managers[iid]
        if not m.is_active():
            self.players_hint.configure(text="Server isn't running — start it to run player commands", text_color=COL["amber"])
            return
        m.send_command(template.format(name=name))
        self.after(1600, self._players_refresh)

    # ---------------------------------------------------------------- backups

    def _build_backups_tab(self):
        tab = self.tabview.tab("Backups")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(1, weight=1)
        bar = ctk.CTkFrame(tab, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=2, pady=(2, 6))
        self.btn_backup = ctk.CTkButton(bar, text="Back up world now", width=160, height=32, corner_radius=8,
                                        font=self.f_bold, fg_color=COL["accent"], hover_color=COL["accent_hi"],
                                        text_color=COL["accent_text"], command=self._backup_now)
        self.btn_backup.pack(side="left")
        ctk.CTkButton(bar, text="Open backups folder", width=140, height=32, corner_radius=8, font=self.f_small,
                      fg_color=COL["card"], hover_color=COL["card_hi"], text_color=COL["text"],
                      command=self._open_backup_folder).pack(side="left", padx=8)
        self.backup_hint = ctk.CTkLabel(bar, text="Zips world/ into craftdeck-backups/", font=self.f_tiny,
                                        text_color=COL["dim"])
        self.backup_hint.pack(side="left", padx=8)
        self.backup_list = ctk.CTkScrollableFrame(tab, fg_color=COL["bg"], corner_radius=10,
                                                  scrollbar_button_color=COL["border"],
                                                  scrollbar_button_hover_color=COL["card_hi"])
        self.backup_list.grid(row=1, column=0, sticky="nsew", padx=2, pady=(0, 2))

    def _backups_refresh(self):
        for w in self.backup_list.winfo_children():
            w.destroy()
        iid = self.current
        if not iid:
            return
        backups = sv.list_backups(self.instances[iid]["path"])
        if not backups:
            ctk.CTkLabel(self.backup_list, text="No backups yet", font=self.f_small,
                         text_color=COL["dim"]).pack(pady=14)
            return
        for b in backups:
            row = ctk.CTkFrame(self.backup_list, fg_color="transparent")
            row.pack(fill="x", padx=6, pady=3)
            row.grid_columnconfigure(0, weight=1)
            ctk.CTkLabel(row, text=b["name"], font=self.f_mono_small, text_color=COL["text"],
                         anchor="w").grid(row=0, column=0, sticky="w", padx=(6, 8))
            ctk.CTkLabel(row, text=human_size(b["size"]), font=self.f_small, text_color=COL["dim"]).grid(
                row=0, column=1, padx=8)
            ctk.CTkLabel(row, text=time.strftime("%Y-%m-%d %H:%M", time.localtime(b["mtime"])),
                         font=self.f_small, text_color=COL["dim"]).grid(row=0, column=2, padx=8)
            ctk.CTkButton(row, text="Delete", width=62, height=26, corner_radius=6, font=self.f_small,
                          fg_color=COL["card"], hover_color=COL["red_hi"], text_color=COL["text"],
                          command=lambda p=b["path"], n=b["name"]: self._delete_backup(p, n)).grid(
                row=0, column=3, padx=(0, 4))

    def _delete_backup(self, path, name):
        if not messagebox.askyesno("CraftDeck", f"Delete this backup?\n\n{name}\n\nThis cannot be undone."):
            return
        try:
            os.remove(path)
        except OSError as e:
            messagebox.showerror("CraftDeck", f"Delete failed:\n{e}")
        self._backups_refresh()

    def _open_backup_folder(self):
        iid = self.current
        if not iid:
            return
        folder = os.path.join(self.instances[iid]["path"], sv.BACKUP_DIR_NAME)
        os.makedirs(folder, exist_ok=True)
        try:
            os.startfile(folder)
        except OSError:
            pass

    def _backup_now(self):
        iid = self.current
        if not iid or self.backup_running:
            return
        inst = self.instances[iid]
        if not os.path.isdir(os.path.join(inst["path"], "world")):
            messagebox.showerror("CraftDeck", "No world/ folder to back up in this server.")
            return
        if self.managers[iid].is_active():
            if not messagebox.askyesno("CraftDeck", "The server is running — a live backup may be slightly inconsistent.\n\nBack up anyway?"):
                return
        self.backup_running = True
        self.btn_backup.configure(state="disabled", text="Backing up…")
        self.backup_hint.configure(text="Starting backup…", text_color=COL["amber"])
        threading.Thread(target=self._backup_thread, args=(iid, inst["path"]), daemon=True).start()

    def _backup_thread(self, iid, folder):
        def cb(done, total):
            self.q.put({"kind": "backup_progress", "iid": iid, "done": done, "total": total})
        try:
            path = sv.create_world_backup(folder, cb)
            self.q.put({"kind": "backup_done", "iid": iid, "ok": True, "path": path})
        except Exception as e:  # noqa: BLE001 — surface any failure to the UI
            self.q.put({"kind": "backup_done", "iid": iid, "ok": False, "error": str(e)})

    # --------------------------------------------------------------- settings

    def _build_settings_tab(self):
        tab = self.tabview.tab("Settings")
        tab.grid_columnconfigure(0, weight=1)
        tab.grid_rowconfigure(0, weight=1)
        scroll = ctk.CTkScrollableFrame(tab, fg_color="transparent", scrollbar_button_color=COL["border"],
                                        scrollbar_button_hover_color=COL["card_hi"])
        scroll.grid(row=0, column=0, sticky="nsew", padx=2, pady=(2, 2))
        scroll.grid_columnconfigure(0, weight=1)

        # info card
        info_card = ctk.CTkFrame(scroll, fg_color=COL["bg"], corner_radius=10)
        info_card.grid(row=0, column=0, sticky="ew", padx=2, pady=(0, 10))
        info_card.grid_columnconfigure(1, weight=1)
        ctk.CTkLabel(info_card, text="SERVER INFO", font=self.f_section, text_color=COL["dim"]).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 4))
        self.sin_labels = {}
        fields = [("path", "Folder"), ("kind", "Launch"), ("java", "Java"),
                  ("ver", "Modpack"), ("mc", "Minecraft"), ("loader", "Loader"), ("pack", "FTB pack ID")]
        for i, (key, label) in enumerate(fields, start=1):
            ctk.CTkLabel(info_card, text=label, font=self.f_small, text_color=COL["dim"], width=110, anchor="w").grid(
                row=i, column=0, sticky="w", padx=(12, 6), pady=2)
            val = ctk.CTkLabel(info_card, text="—", font=self.f_mono_small, text_color=COL["text"], anchor="w")
            val.grid(row=i, column=1, sticky="w", padx=(0, 12), pady=2)
            self.sin_labels[key] = val
        ctk.CTkFrame(info_card, fg_color="transparent", height=6).grid(row=len(fields) + 1, column=0)

        # FTB updater card
        upd = ctk.CTkFrame(scroll, fg_color=COL["bg"], corner_radius=10)
        upd.grid(row=1, column=0, sticky="ew", padx=2, pady=(0, 10))
        upd.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(upd, text="MODPACK UPDATER  (FTB packs)", font=self.f_section, text_color=COL["dim"]).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(10, 4))
        self.update_status = ctk.CTkLabel(upd, text="", font=self.f_small, text_color=COL["dim"], anchor="w")
        self.update_status.grid(row=1, column=0, sticky="w", padx=12, pady=2)
        self.update_btn = ctk.CTkButton(upd, text="Check for updates", width=150, height=32, corner_radius=8,
                                        font=self.f_bold, fg_color=COL["accent"], hover_color=COL["accent_hi"],
                                        text_color=COL["accent_text"], command=self._ftb_check)
        self.update_btn.grid(row=1, column=1, sticky="e", padx=12, pady=4)
        self.update_log = tk.Text(upd, height=7, bg=COL["panel"], fg=COL["text"], relief="flat", bd=0,
                                  highlightthickness=0, wrap="char", state="disabled",
                                  font=(self.mono_family, 9), padx=8, pady=6)
        self.update_log.grid(row=2, column=0, columnspan=2, sticky="ew", padx=12, pady=(4, 12))
        self.update_log.tag_configure("dim", foreground=COL["dim"])
        self.update_log.tag_configure("ok", foreground=COL["accent"])
        self.update_log.tag_configure("error", foreground=COL["red"])

        # instance card
        inst_card = ctk.CTkFrame(scroll, fg_color=COL["bg"], corner_radius=10)
        inst_card.grid(row=2, column=0, sticky="ew", padx=2, pady=(0, 10))
        inst_card.grid_columnconfigure(0, weight=1)
        ctk.CTkLabel(inst_card, text="INSTANCE", font=self.f_section, text_color=COL["dim"]).grid(
            row=0, column=0, sticky="w", padx=12, pady=(10, 4))
        self.auto_restart_var = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(inst_card, text="Auto-restart after crash", variable=self.auto_restart_var,
                      font=self.f_ui, progress_color=COL["accent"], command=self._toggle_auto_restart).grid(
            row=1, column=0, sticky="w", padx=12, pady=4)
        self.auto_update_var = ctk.BooleanVar(value=False)
        ctk.CTkSwitch(inst_card, text="Auto-update modpack when an update is found and the server is stopped",
                      variable=self.auto_update_var, font=self.f_ui, progress_color=COL["accent"],
                      command=self._toggle_auto_update).grid(row=2, column=0, sticky="w", padx=12, pady=4)
        ctk.CTkButton(inst_card, text="Remove this instance", width=170, height=32, corner_radius=8,
                      font=self.f_small, fg_color=COL["red"], hover_color=COL["red_hi"], text_color="#ffffff",
                      command=self._remove_instance).grid(row=3, column=0, sticky="w", padx=12, pady=(6, 12))

    def _update_log_append(self, text, tag="dim"):
        t = self.update_log
        t.configure(state="normal")
        t.insert("end", text + "\n", tag)
        t.see("end")
        t.configure(state="disabled")

    def _settings_refresh(self, keep_update=False):
        iid = self.current
        if not iid:
            return
        inst = self.instances[iid]
        info = self.infos.get(iid) or {}
        self.sin_labels["path"].configure(text=inst["path"])
        kind_desc = {"argfile": "java + NeoForge/Forge argfile", "jar": f"java -jar {info.get('jar', '?')}",
                     "bat": f"batch script ({info.get('bat', '?')})"}.get(info.get("kind"), "unknown")
        self.sin_labels["kind"].configure(text=kind_desc)
        java = info.get("java") or "not found"
        self.sin_labels["java"].configure(text=java)
        self.sin_labels["ver"].configure(text=info.get("version") or "—")
        self.sin_labels["mc"].configure(text=info.get("mc") or "—")
        loader = info.get("loader")
        if loader and info.get("loader_version"):
            loader = f"{loader} {info['loader_version']}"
        self.sin_labels["loader"].configure(text=loader or "—")
        self.sin_labels["pack"].configure(text=str(info.get("pack_id")) if info.get("pack_id") else "not an FTB pack")
        self.auto_restart_var.set(bool(inst.get("auto_restart")))
        self.auto_update_var.set(bool(inst.get("auto_update")))
        if keep_update:
            return
        if info.get("pack_id"):
            self.update_status.configure(text=f"Installed: {info.get('version') or '?'}  (versionId {info.get('pack_version_id')})",
                                         text_color=COL["dim"])
            self.update_btn.configure(state="normal")
        else:
            self.update_status.configure(text="No .manifest.json — not an FTB-managed server", text_color=COL["dim"])
            self.update_btn.configure(state="disabled")
        self.update_log.configure(state="normal")
        self.update_log.delete("1.0", "end")
        self.update_log.configure(state="disabled")

    def _toggle_auto_restart(self):
        if self.current:
            self.instances[self.current]["auto_restart"] = bool(self.auto_restart_var.get())
            self._save_config()

    def _toggle_auto_update(self):
        iid = self.current
        if not iid:
            return
        self.instances[iid]["auto_update"] = bool(self.auto_update_var.get())
        self._save_config()
        if self.instances[iid]["auto_update"] and iid in self.update_available:
            self._maybe_auto_update(iid)

    def _remove_instance(self):
        iid = self.current
        if not iid:
            return
        m = self.managers[iid]
        if m.is_active():
            if not messagebox.askyesno("CraftDeck", "This server is running.\nStop it and remove it from CraftDeck?"):
                return
            m.stop()
            deadline = time.time() + 20
            while time.time() < deadline and m.is_active():
                self.update()
                time.sleep(0.2)
            if m.is_active():
                m.kill()
        self.cards[iid]["frame"].destroy()
        del self.cards[iid]
        self.order.remove(iid)
        del self.instances[iid], self.managers[iid], self.buffers[iid], self.infos[iid]
        self.current = None
        self._save_config()
        if self.order:
            self.select_instance(self.order[0])
        else:
            self._show_selection()

    # ------------------------------------------------------------ FTB updater

    def _ftb_check(self):
        iid = self.current
        if not iid or self.update_running:
            return
        info = self.infos.get(iid)
        if not info or not info.get("pack_id"):
            messagebox.showinfo("CraftDeck", "This server isn't an FTB-managed pack (no .manifest.json).")
            return
        self.update_btn.configure(state="disabled")
        self.update_status.configure(text="Checking FTB API for the latest version…", text_color=COL["dim"])
        threading.Thread(target=self._ftb_check_thread,
                         args=(iid, info["pack_id"], info.get("pack_version_id"), info.get("version"), False),
                         daemon=True).start()

    def _ftb_check_thread(self, iid, pack_id, cur_vid, cur_name, auto):
        try:
            latest = sv.fetch_latest_ftb_version(pack_id)
            self.q.put({"kind": "update_check", "iid": iid, "latest": latest, "auto": auto,
                        "current_id": cur_vid, "current_name": cur_name, "pack_id": pack_id})
        except Exception as e:  # noqa: BLE001 — network errors vary
            self.q.put({"kind": "update_check", "iid": iid, "error": str(e), "auto": auto})

    def _check_all_updates(self):
        """Background check of every FTB-managed instance (startup + periodic)."""
        if self.update_running:
            return
        jobs = []
        for iid in self.order:
            info = self.infos.get(iid)
            if info and info.get("pack_id"):
                jobs.append((iid, info["pack_id"], info.get("pack_version_id"), info.get("version")))
        if jobs:
            threading.Thread(target=self._check_all_thread, args=(jobs,), daemon=True).start()

    def _check_all_thread(self, jobs):
        for iid, pack_id, cur_vid, cur_name in jobs:
            try:
                latest = sv.fetch_latest_ftb_version(pack_id)
                self.q.put({"kind": "update_check", "iid": iid, "latest": latest, "auto": True,
                            "current_id": cur_vid, "current_name": cur_name, "pack_id": pack_id})
            except Exception:  # noqa: BLE001 — stay silent on background checks
                pass

    def _periodic_update_check(self):
        self._check_all_updates()
        self.after(3 * 3600 * 1000, self._periodic_update_check)

    def _click_update_chip(self):
        if self.current and self.current in self.update_available:
            self._prompt_update(self.current)

    def _prompt_update(self, iid):
        avail = self.update_available.get(iid)
        if not avail or self.update_running:
            return
        latest = avail["latest"]
        inst = self.instances[iid]
        if not sv.find_ftb_installer(inst["path"]):
            messagebox.showerror("CraftDeck", "No serverinstall_*.exe found in the server folder.\n"
                                              "Download the FTB server installer for this pack and place it there.")
            return
        running = self.managers[iid].is_active()
        if running:
            steps = ("CraftDeck will:\n  1. Stop the server and wait for the world to save\n"
                     "  2. Back up the world\n  3. Download and install the update\n  4. Restart the server")
        else:
            steps = ("CraftDeck will:\n  1. Back up the world\n  2. Download and install the update\n\n"
                     "The server is stopped and will stay stopped.")
        if not messagebox.askyesno("CraftDeck — Update modpack",
                                   f"Update {inst['name']}?\n\n{avail['current_name']} → {latest['name']} "
                                   f"(versionId {latest['id']})\n\n{steps}"):
            return
        self._begin_update_flow(iid)

    def _maybe_auto_update(self, iid):
        inst = self.instances.get(iid)
        avail = self.update_available.get(iid)
        if not inst or not avail or not inst.get("auto_update"):
            return
        if self.update_running or self.managers[iid].is_active():
            return
        key = (iid, avail["latest"]["id"])
        if key in self.auto_update_attempted:
            return
        self.auto_update_attempted.add(key)
        self._begin_update_flow(iid, auto=True)

    def _begin_update_flow(self, iid, auto=False):
        if self.update_running:
            return
        avail = self.update_available.get(iid)
        inst = self.instances.get(iid)
        if not avail or not inst:
            return
        exe = sv.find_ftb_installer(inst["path"])
        if not exe:
            self.q.put({"kind": "update_line", "iid": iid, "tag": "error",
                        "text": "No serverinstall_*.exe found in the server folder"})
            return
        self.update_running = True
        self.update_iid = iid
        if iid == self.current:
            self.update_btn.configure(state="disabled")
            self.update_status.configure(text="Updating… (stop → backup → install → restart)", text_color=COL["amber"])
            self._update_log_append(("Auto-update: " if auto else "Update: ") +
                                    f"{avail['current_name']} → {avail['latest']['name']}")
            self._refresh_header()
        mgr = self.managers[iid]
        restart_after = mgr.is_active()
        threading.Thread(target=self._update_flow_thread,
                         args=(iid, exe, avail["pack_id"], avail["latest"], avail.get("current_name"),
                               avail.get("pack_version_id"), restart_after, mgr, inst["path"]),
                         daemon=True).start()

    def _update_flow_thread(self, iid, exe, pack_id, latest, cur_name, cur_vid, restart_after, mgr, folder):
        q = self.q

        def line(text, tag="sys"):
            q.put({"kind": "update_line", "iid": iid, "text": text, "tag": tag})

        try:
            line(f"=== Modpack update: {cur_name or '?'} → {latest['name']} (versionId {latest['id']}) ===", "ok")
            if restart_after:
                line("Stopping server for update…")
                mgr.stop()
                deadline = time.time() + 120
                while time.time() < deadline and mgr.is_active():
                    time.sleep(0.5)
                if mgr.is_active():
                    line("Server did not stop in time — force killing", "error")
                    mgr.kill()
                    deadline = time.time() + 15
                    while time.time() < deadline and mgr.is_active():
                        time.sleep(0.3)
                line("Server stopped.")
            world = os.path.join(folder, "world")
            if os.path.isdir(world):
                line("Backing up world before update…")
                backup = sv.create_world_backup(
                    folder, lambda d, t: q.put({"kind": "backup_progress", "iid": iid, "done": d, "total": t}))
                line(f"World backup saved: {os.path.basename(backup)}", "ok")
            else:
                line("No world/ folder — skipping world backup")
            manifest = os.path.join(folder, ".manifest.json")
            if os.path.isfile(manifest):
                bdir = os.path.join(folder, sv.BACKUP_DIR_NAME)
                os.makedirs(bdir, exist_ok=True)
                safe = re.sub(r"[^A-Za-z0-9._-]", "_", str(cur_name or "old")) + f"-{cur_vid}"
                dst = os.path.join(bdir, f"manifest-{safe}.json")
                try:
                    shutil.copyfile(manifest, dst)
                    line(f"Saved previous manifest: {os.path.basename(dst)}")
                except OSError:
                    pass
            line("Running FTB installer…")
            cmd = [exe, "-pack", str(pack_id), "-version", str(latest["id"]), "-dir", folder,
                   "-auto", "-no-colours"]
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            proc = subprocess.Popen(cmd, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    creationflags=flags)
            for raw in iter(proc.stdout.readline, b""):
                text = raw.decode("utf-8", "replace").split("\r")[-1].strip()
                if text:
                    line(text)
            rc = proc.wait()
            if rc != 0:
                q.put({"kind": "update_flow_failed", "iid": iid, "restart": restart_after,
                       "error": f"FTB installer exited with code {rc}"})
                return
            if sv.strip_appended_xmx(folder):
                line("Tidied user_jvm_args.txt (removed installer-appended -Xmx line)")
            q.put({"kind": "update_flow_done", "iid": iid, "restart": restart_after,
                   "version_name": latest["name"]})
        except Exception as e:  # noqa: BLE001 — surface any failure to the UI
            q.put({"kind": "update_flow_failed", "iid": iid, "restart": restart_after, "error": str(e)})

    # ------------------------------------------------------------ instances

    def _first_run_discover(self):
        results = sv.scan_for_servers()
        for info in results:
            self._register_instance(info)
        if self.order:
            self._save_config()
            self.select_instance(self.order[0])
        elif not os.path.isfile(CFG_PATH):
            self._save_config()

    def _add_via_dialog(self):
        folder = filedialog.askdirectory(title="Select a Minecraft server folder")
        if not folder:
            return
        info = sv.detect_instance(folder)
        if not info:
            messagebox.showerror("CraftDeck",
                                 "That folder doesn't look like a Minecraft server.\n\n"
                                 "Expected a folder with a server.jar / run.bat / NeoForge libraries,\n"
                                 "plus server.properties, eula.txt or world/.")
            return
        for iid in self.order:
            if os.path.normcase(self.instances[iid]["path"]) == os.path.normcase(info["path"]):
                self.select_instance(iid)
                return
        self._register_instance(info)
        self._save_config()
        self.select_instance(self.order[-1])

    def _discover(self):
        self.configure(cursor="watch")
        self.update_idletasks()
        try:
            results = sv.scan_for_servers()
        finally:
            self.configure(cursor="")
        known = {os.path.normcase(self.instances[i]["path"]) for i in self.order}
        new = [r for r in results if os.path.normcase(r["path"]) not in known]
        if not new:
            messagebox.showinfo("CraftDeck", "No new Minecraft servers found on your drives.")
            return
        dlg = ctk.CTkToplevel(self)
        dlg.title("Discovered servers")
        dlg.geometry("640x420")
        dlg.configure(fg_color=COL["bg"])
        dlg.transient(self)
        ctk.CTkLabel(dlg, text=f"Found {len(new)} server(s)", font=self.f_title,
                     text_color=COL["text"]).pack(anchor="w", padx=16, pady=(14, 8))
        sf = ctk.CTkScrollableFrame(dlg, fg_color=COL["panel"],
                                    scrollbar_button_color=COL["border"],
                                    scrollbar_button_hover_color=COL["card_hi"])
        sf.pack(fill="both", expand=True, padx=16, pady=(0, 10))
        checks = []
        for r in new:
            var = ctk.BooleanVar(value=True)
            desc = r.get("version") or r.get("kind")
            cb = ctk.CTkCheckBox(sf, text=f"{r['name']}  ·  {desc}\n{r['path']}", variable=var,
                                 font=self.f_small, text_color=COL["text"],
                                 checkbox_width=20, checkbox_height=20, border_color=COL["border"],
                                 fg_color=COL["accent"], hover_color=COL["accent_hi"], checkmark_color=COL["accent_text"])
            cb.pack(anchor="w", padx=8, pady=6)
            checks.append((var, r))

        def add_selected():
            for var, r in checks:
                if var.get():
                    self._register_instance(r)
            self._save_config()
            if self.order and (self.current is None or self.current not in self.instances):
                self.select_instance(self.order[0])
            dlg.destroy()
            self._show_selection()

        ctk.CTkButton(dlg, text="Add selected", height=36, corner_radius=9, font=self.f_bold,
                      fg_color=COL["accent"], hover_color=COL["accent_hi"], text_color=COL["accent_text"],
                      command=add_selected).pack(fill="x", padx=16, pady=(0, 14))
        dlg.after(150, dlg.lift)
        dlg.grab_set()

    def _register_instance(self, info, instance=None):
        if instance is None:
            mn, mx = sv.read_jvm_ram(info["path"])
            inst = {"id": uuid.uuid4().hex[:8], "path": info["path"], "name": info["name"],
                    "min_ram": mn or 2, "max_ram": mx or 4, "auto_restart": False, "auto_update": False}
        else:
            inst = instance
        iid = inst["id"]
        self.instances[iid] = inst
        self.order.append(iid)
        self.buffers[iid] = deque(maxlen=5000)
        self.infos[iid] = info
        self.managers[iid] = sv.ServerManager(inst, self.q)
        self._make_card(iid)
        return iid

    def _make_card(self, iid):
        inst = self.instances[iid]
        card = ctk.CTkFrame(self.list_frame, fg_color=COL["card"], corner_radius=10, height=58)
        card.pack(fill="x", padx=2, pady=(0, 8))
        card.pack_propagate(False)
        dot = ctk.CTkLabel(card, text="●", font=ctk.CTkFont(size=15), text_color=COL["dim"], width=20)
        dot.pack(side="left", padx=(10, 2))
        texts = ctk.CTkFrame(card, fg_color="transparent")
        texts.pack(side="left", fill="x", expand=True, padx=(2, 8))
        name = ctk.CTkLabel(texts, text=inst["name"], anchor="w", font=self.f_bold, text_color=COL["text"])
        name.pack(fill="x", pady=(9, 0))
        sub = ctk.CTkLabel(texts, text="", anchor="w", font=self.f_tiny, text_color=COL["dim"])
        sub.pack(fill="x")
        for w in (card, dot, texts, name, sub):
            w.bind("<Button-1>", lambda _e, i=iid: self.select_instance(i))
        self.cards[iid] = {"frame": card, "dot": dot, "name": name, "sub": sub}
        self._refresh_card(iid)

    def _display_status(self, iid):
        info = self.infos.get(iid)
        status = self.managers[iid].status
        if info is None and status == sv.STOPPED:
            return sv.MISSING
        return status

    def _refresh_card(self, iid):
        card = self.cards.get(iid)
        if not card:
            return
        info = self.infos.get(iid) or {}
        status = self._display_status(iid)
        label, color = STATUS_META.get(status, (status, COL["dim"]))
        card["dot"].configure(text_color=color)
        ver = info.get("version") or info.get("kind") or ""
        sub = f"{ver} · {label}".strip(" ·")
        avail = self.update_available.get(iid)
        if avail:
            sub += f"  ⬆ {avail['latest']['name']}"
        card["sub"].configure(text=sub, text_color=COL["amber"] if avail else COL["dim"])
        selected = iid == self.current
        card["frame"].configure(fg_color=COL["card_hi"] if selected else COL["card"])

    def select_instance(self, iid):
        if iid not in self.instances:
            return
        self.current = iid
        self.last_selected = iid
        for other in self.order:
            self._refresh_card(other)
        self._show_selection()
        self._refresh_header()
        self._render_ram()
        self._console_render()
        self.files_rel = ""
        self.editor_file = None
        self.editor_name.configure(text="Select a file to view or edit", text_color=COL["dim"])
        self.editor_hint.configure(text="")
        self.editor_text.configure(state="normal")
        self.editor_text.delete("1.0", "end")
        self.editor_text.configure(state="disabled")
        self.btn_save_file.configure(state="disabled")
        self._files_render()
        self._props_load()
        self._players_refresh()
        self._backups_refresh()
        self._settings_refresh()
        self._tick_stats()

    def _show_selection(self):
        if self.current and self.current in self.instances:
            self.empty_frame.grid_remove()
            self.inner.grid(row=0, column=0, sticky="nsew", padx=22, pady=(18, 16))
        else:
            self.inner.grid_remove()
            self.empty_frame.grid(row=0, column=0)

    def _render_ram(self):
        inst = self.instances.get(self.current)
        if not inst:
            return
        self.ram_min.delete(0, "end")
        self.ram_min.insert(0, str(inst.get("min_ram", 2)))
        self.ram_max.delete(0, "end")
        self.ram_max.insert(0, str(inst.get("max_ram", 4)))
        self.ram_hint.configure(text="")

    def _save_ram(self):
        iid = self.current
        if not iid:
            return
        try:
            mn = int(self.ram_min.get().strip())
            mx = int(self.ram_max.get().strip())
        except ValueError:
            self.ram_hint.configure(text="Enter whole numbers", text_color=COL["red"])
            return
        if not (1 <= mn <= 256 and 1 <= mx <= 256) or mn > mx:
            self.ram_hint.configure(text="Invalid range (1–256 GB, min ≤ max)", text_color=COL["red"])
            return
        inst = self.instances[iid]
        inst["min_ram"], inst["max_ram"] = mn, mx
        self._save_config()
        running = self.managers[iid].is_active()
        self.ram_hint.configure(text="Saved — applies on next start" if running else "Saved ✓",
                                text_color=COL["accent"])

    # ------------------------------------------------------------- header/ui

    def _refresh_header(self):
        iid = self.current
        if not iid:
            return
        inst = self.instances[iid]
        info = self.infos.get(iid) or {}
        status = self._display_status(iid)
        self.title_lbl.configure(text=inst["name"])
        chips = []
        if info.get("version"):
            chips.append(f"v{info['version']}")
        if info.get("mc"):
            chips.append(f"MC {info['mc']}")
        if info.get("loader"):
            lv = info.get("loader_version")
            chips.append(f"{info['loader']} {lv}".strip())
        for i, chip in enumerate(self.chips):
            if i < len(chips):
                chip.configure(text=chips[i])
                chip.grid()
            else:
                chip.grid_remove()
        avail = self.update_available.get(iid)
        if avail:
            self.update_chip.configure(text=f"⬆  Update {avail['latest']['name']} available",
                                       state="disabled" if self.update_running else "normal")
            self.update_chip.grid()
        else:
            self.update_chip.grid_remove()
        self.path_lbl.configure(text=inst["path"])

        label, color = STATUS_META.get(status, (status, COL["dim"]))
        if status == sv.CRASHED and self.managers[iid].exit_code not in (None, 0):
            label = f"Crashed (code {self.managers[iid].exit_code})"
        self.badge.configure(text=label, text_color=color, fg_color=COL["card"])

        active = status in sv.ACTIVE_STATES
        stoppable = status in (sv.STARTING, sv.RUNNING)
        self.btn_start.configure(
            state="disabled" if active else "normal",
            fg_color=COL["card"] if active else COL["accent"],
            hover_color=COL["card_hi"] if active else COL["accent_hi"],
            text_color=COL["dim"] if active else COL["accent_text"])
        self.btn_stop.configure(
            state="normal" if stoppable else "disabled",
            fg_color=COL["red"] if stoppable else COL["card"],
            hover_color=COL["red_hi"] if stoppable else COL["card_hi"],
            text_color="#ffffff" if stoppable else COL["dim"])
        self.btn_restart.configure(
            state="normal" if stoppable else "disabled",
            text_color=COL["text"] if stoppable else COL["dim"])
        self.btn_kill.configure(
            state="normal" if active else "disabled",
            text_color=COL["text"] if active else COL["dim"])
        running = status == sv.RUNNING
        self.cmd_entry.configure(state="normal" if running else "disabled")
        self.btn_send.configure(state="normal" if running else "disabled")

        self._refresh_card(iid)
        if self.players_hint:
            self._players_refresh()

    def _tick_stats(self):
        iid = self.current
        if not iid:
            return
        m = self.managers[iid]
        if m.is_active() and m.started_at:
            up = int(time.time() - m.started_at)
            self.uptime_lbl.configure(text=f"up {up // 3600:02d}:{up % 3600 // 60:02d}:{up % 60:02d}")
            st = m.stats()
            if st:
                self.stats_lbl.configure(text=f"CPU {st['cpu_pct']:.0f}%   ·   RAM {st['mem_mb'] / 1024:.1f} GB")
            else:
                self.stats_lbl.configure(text="")
        else:
            self.uptime_lbl.configure(text="")
            self.stats_lbl.configure(text="")

    def _tick(self):
        self._tick_stats()
        now = time.time()
        if now - self._last_player_poll >= 5:
            self._last_player_poll = now
            for iid, m in self.managers.items():
                if m.status == sv.RUNNING:
                    m.poll_players()
        self.after(1000, self._tick)

    # ------------------------------------------------------------- event loop

    def _drain_events(self):
        try:
            for _ in range(300):
                ev = self.q.get_nowait()
                self._handle_event(ev)
        except queue.Empty:
            pass
        self.after(80, self._drain_events)

    def _handle_event(self, ev):
        kind = ev.get("kind")
        iid = ev.get("iid")
        if kind == "line":
            tag = ev.get("tag") or classify_line(ev["text"])
            if iid in self.buffers:
                self.buffers[iid].append((tag, ev["text"]))
            if iid == self.current:
                self._console_insert(ev["text"], tag)
        elif kind == "status":
            if iid in self.cards:
                self._refresh_card(iid)
            if iid == self.current:
                self._refresh_header()
            if ev.get("status") == sv.STOPPED and iid in self.update_available:
                self._maybe_auto_update(iid)
            self._update_tray_title()
        elif kind == "tray_open":
            self._show_from_tray()
        elif kind == "tray_quit":
            self._quit_from_tray()
        elif kind == "players":
            if iid == self.current:
                self._players_refresh()
        elif kind == "backup_progress":
            if self.backup_running:
                pct = int(100 * ev["done"] / max(1, ev["total"]))
                self.backup_hint.configure(text=f"Backing up… {pct}%  ({ev['done']}/{ev['total']} files)",
                                           text_color=COL["amber"])
        elif kind == "backup_done":
            self.backup_running = False
            self.btn_backup.configure(state="normal", text="Back up world now")
            if ev.get("ok"):
                self.backup_hint.configure(text=f"Backup saved: {os.path.basename(ev['path'])}",
                                           text_color=COL["accent"])
                if iid == self.current:
                    self._backups_refresh()
            else:
                self.backup_hint.configure(text=f"Backup failed: {ev.get('error')}", text_color=COL["red"])
        elif kind == "update_check":
            self._handle_update_check(ev)
        elif kind == "update_line":
            tag = ev.get("tag", "sys")
            if iid in self.buffers:
                self.buffers[iid].append((tag, ev["text"]))
            if iid == self.current:
                self._console_insert(ev["text"], tag)
                self._update_log_append(ev["text"], tag if tag in ("ok", "error") else "dim")
        elif kind == "update_flow_done":
            self._handle_update_flow_done(ev)
        elif kind == "update_flow_failed":
            self._handle_update_flow_failed(ev)

    def _handle_update_check(self, ev):
        iid = ev["iid"]
        auto = bool(ev.get("auto"))
        if ev.get("error"):
            if iid == self.current:
                self.update_btn.configure(state="normal")
                self.update_status.configure(text=f"Update check failed: {ev['error']}", text_color=COL["red"])
            return
        latest = ev["latest"]
        if iid == self.current:
            self.update_btn.configure(state="normal")
        up_to_date = latest["id"] == ev.get("current_id")
        if up_to_date:
            self.update_available.pop(iid, None)
        else:
            self.update_available[iid] = {"latest": latest, "current_name": ev.get("current_name"),
                                          "pack_id": ev.get("pack_id"), "pack_version_id": ev.get("current_id")}
        if iid in self.cards:
            self._refresh_card(iid)
        if iid == self.current:
            self._refresh_header()
            if up_to_date:
                self.update_status.configure(text=f"Up to date — v{ev.get('current_name')} is the latest release",
                                             text_color=COL["accent"])
                if not auto:
                    self._update_log_append(f"Up to date: {ev.get('current_name')}")
            else:
                self.update_status.configure(text=f"Update available: {ev.get('current_name')} → {latest['name']}",
                                             text_color=COL["amber"])
        if not up_to_date:
            if auto:
                self._maybe_auto_update(iid)
            elif iid == self.current:
                self._prompt_update(iid)

    def _handle_update_flow_done(self, ev):
        iid = ev["iid"]
        self.update_running = False
        self.update_iid = None
        self.update_available.pop(iid, None)
        if iid in self.instances:
            info = sv.detect_instance(self.instances[iid]["path"])
            if info:
                self.infos[iid] = info
                self.instances[iid]["name"] = info["name"]
                if iid in self.cards:
                    self.cards[iid]["name"].configure(text=info["name"])
        if iid == self.current:
            self.update_btn.configure(state="normal")
            self.update_status.configure(text=f"Update complete — now on v{ev.get('version_name', '?')}",
                                         text_color=COL["accent"])
            self._update_log_append(f"Update complete ✓ — now on v{ev.get('version_name', '?')}", "ok")
            self._refresh_header()
            self._settings_refresh(keep_update=True)
            self._backups_refresh()
        if ev.get("restart"):
            self.managers[iid].start()

    def _handle_update_flow_failed(self, ev):
        iid = ev["iid"]
        self.update_running = False
        self.update_iid = None
        err = ev.get("error") or "unknown error"
        if iid == self.current:
            self.update_btn.configure(state="normal")
            self.update_status.configure(text=f"Update failed: {err}", text_color=COL["red"])
            self._update_log_append(f"Update failed: {err}", "error")
            self._refresh_header()
        messagebox.showerror("CraftDeck", f"Modpack update failed:\n{err}\n\n"
                                          "The server files were left as they are — check the update output for details.")
        if ev.get("restart") and iid in self.managers and not self.managers[iid].is_active():
            self.managers[iid].start()

    # ----------------------------------------------------------------- config

    def _save_config(self):
        data = {"instances": [self.instances[i] for i in self.order if i in self.instances],
                "last_selected": self.last_selected}
        try:
            tmp = CFG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            os.replace(tmp, CFG_PATH)
        except OSError:
            pass

    def _load_config(self):
        if not os.path.isfile(CFG_PATH):
            return False
        try:
            with open(CFG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return False
        for raw in data.get("instances") or []:
            inst = {
                "id": raw.get("id") or uuid.uuid4().hex[:8],
                "path": raw.get("path", ""),
                "name": raw.get("name") or os.path.basename(raw.get("path", "server")),
                "min_ram": int(raw.get("min_ram", 2)),
                "max_ram": int(raw.get("max_ram", 4)),
                "auto_restart": bool(raw.get("auto_restart", False)),
                "auto_update": bool(raw.get("auto_update", False)),
            }
            info = sv.detect_instance(inst["path"]) if inst["path"] else None
            if info:
                inst["name"] = info["name"]
                inst["path"] = info["path"]
            self._register_instance(info, inst)
        self.last_selected = data.get("last_selected")
        return True

    def _open_folder(self):
        iid = self.current
        if not iid:
            return
        path = self.instances[iid]["path"]
        if os.path.isdir(path):
            try:
                os.startfile(path)
            except OSError:
                pass

    def _on_close(self):
        active = [m for m in self.managers.values() if m.is_active()]
        if active:
            if not messagebox.askyesno("CraftDeck",
                                       f"{len(active)} server(s) are still running.\n\nStop them all and exit?"):
                return
            for m in active:
                m.stop()
            deadline = time.time() + 20
            while time.time() < deadline and any(m.is_active() for m in active):
                try:
                    self.update()
                except tk.TclError:
                    break
                time.sleep(0.2)
            for m in active:
                if m.is_active():
                    m.kill()
            time.sleep(0.4)
        self._save_config()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:  # noqa: BLE001
                pass
        self.destroy()


def main():
    app = App()
    app.mainloop()


if __name__ == "__main__":
    main()
