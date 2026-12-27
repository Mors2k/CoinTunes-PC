"""CoinTunes PC (by Mors) - Windows desktop tool for SpeakerBuddy boxes (Python + tkinter + bleak).

Talks to the box directly over Bluetooth LE (pairing, coin list, announce) and pushes .chpt files over TCP
in the local network. No personal data is embedded: box MAC, WiFi password and file paths are only stored locally
(user config/log in %APPDATA%\\CoinTunesPC) and never sent anywhere.
"""
from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import sys
import threading
import time
import traceback
from datetime import datetime

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import protocol as P
import tcp_pusher
from ble_box import BleBox

APP_TITLE = "CoinTunes PC (by Mors)  v1.3.0"
DEFAULT_BOX_MAC = ""
APP_DIR = os.path.dirname(sys.executable) if getattr(sys, "frozen", False) else os.path.dirname(os.path.abspath(__file__))


def _resolve_data_dir() -> str:
    # Keep user data (box MAC, known coins, local log) outside the release folder / user profile.
    override = os.environ.get("COINTUNES_PC_DATA")
    if override:
        base = override
    else:
        base = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "CoinTunesPC")
    try:
        os.makedirs(base, exist_ok=True)
    except Exception:
        base = APP_DIR
    return base


DATA_DIR = _resolve_data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "cointunes_pc.json")
LOG_PATH = os.path.join(DATA_DIR, "cointunes_pc.log")
NAMES_PATH = os.path.join(DATA_DIR, "track_names.json")
MAX_MP3_BYTES = 48 * 1024 * 1024


def _migrate_legacy_data():
    # one-time copy of old next-to-exe config/log/catalog into the new user data folder
    if os.path.normcase(DATA_DIR) == os.path.normcase(APP_DIR):
        return
    for name in ("cointunes_pc.json", "cointunes_pc.log", "track_names.json"):
        old = os.path.join(APP_DIR, name)
        new = os.path.join(DATA_DIR, name)
        if os.path.isfile(old) and not os.path.exists(new):
            try:
                shutil.copy2(old, new)
            except Exception:
                pass


_migrate_legacy_data()


def short_hash(s: str, keep: int = 12) -> str:
    if not s:
        return "-"
    return s[:keep] + "…"


def fmt_duration(sec: int) -> str:
    sec = max(0, int(sec))
    return f"{sec // 60}:{sec % 60:02d}"


def fmt_size(n: int) -> str:
    n = float(n)
    if n < 1024:
        return f"{int(n)} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


class CoinTunesApp:
    def __init__(self, root: tk.Tk):
        self.root = root
        root.title(APP_TITLE)
        root.geometry("1040x980")
        root.minsize(920, 820)

        self.cfg = self._load_cfg()
        self.known_coins: dict = dict(self.cfg.get("known_coins", {}))
        self.known_sections: dict = dict(self.cfg.get("known_sections", {}))
        self.track_names: dict = self._load_track_names()
        self.stories: list[P.Story] = []
        self.files: list[dict] = []
        self.selected_coin_id: str | None = self.cfg.get("last_coin")
        self.placed_coin_id: str | None = None
        self.placed_folder: str | None = None
        self.busy = False
        self.ble_ready = False
        self.wifi_connecting = False
        self.setup_win = None
        self.cancel_requested = False
        self.worker: threading.Thread | None = None
        self._log_lines: list[str] = []
        self.ble_key_hex = P.DEFAULT_CHPT_KEY
        self.ble_iv_hex = P.DEFAULT_CHPT_IV
        self._ui_q: queue.Queue = queue.Queue()
        self._names_dirty = False

        self._build_ui()
        self.root.after(25, self._pump_ui)
        self.ble = BleBox(
            log_cb=lambda s: self.ui(self._on_ble_log, s),
            state_cb=lambda text, ready: self.ui(self._on_ble_state, text, ready),
            placed_cb=lambda coin, folder: self.ui(self._on_placed, coin, folder),
            wifi_cb=lambda code, ssid: self.ui(self._on_wifi, code, ssid),
        )
        self.append_log("CoinTunes PC gestartet.")
        root.protocol("WM_DELETE_WINDOW", self._on_close)
        if not self.cfg.get("last_mac"):
            # first run: show the setup (Bluetooth + WLAN) right away
            self.root.after(300, self._open_setup)
        else:
            self.root.after(400, self._auto_connect)
        self.root.after(1200, self._auto_index_last_folder)

    # ------------------------------------------------------------------ config / UI helpers
    def _load_cfg(self) -> dict:
        try:
            # utf-8-sig: tolerate a UTF-8 BOM (Windows PowerShell's -Encoding UTF8 adds one; plain utf-8 json.load would fail)
            with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
                return json.load(f)
        except Exception:
            return {}

    def _load_track_names(self) -> dict:
        try:
            with open(NAMES_PATH, "r", encoding="utf-8-sig") as f:
                d = json.load(f)
            return dict(d) if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save_track_names(self):
        try:
            tmp = NAMES_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.track_names, f, ensure_ascii=False, indent=1, sort_keys=True)
            os.replace(tmp, NAMES_PATH)
        except Exception:
            pass

    def _save_cfg(self):
        try:
            cfg = {"last_mac": self.mac_var.get().strip(), "known_coins": self.known_coins,
                   "known_sections": self.known_sections, "last_coin": self.selected_coin_id,
                   "last_mp3_dir": self.cfg.get("last_mp3_dir", "")}
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    def ui(self, fn, *args):
        # Thread-safe: worker/BLE threads only enqueue; the Tk main thread runs it in _pump_ui.
        self._ui_q.put((fn, args))

    def _pump_ui(self):
        try:
            while True:
                fn, args = self._ui_q.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    traceback.print_exc()
        except queue.Empty:
            pass
        try:
            self.root.after(25, self._pump_ui)
        except Exception:
            pass

    def append_log(self, line: str):
        ts = datetime.now().strftime("%H:%M:%S")
        full = f"{ts}  {line}"
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(full + "\n")
        except Exception:
            pass
        self.ui(self._append_log_ui, full)

    def _append_log_ui(self, full: str):
        self._log_lines.append(full)
        if len(self._log_lines) > 800:
            self._log_lines = self._log_lines[-800:]
        try:
            self.log_text.configure(state="normal")
            self.log_text.insert("end", full + "\n")
            # trim
            excess = int(self.log_text.index("end-1c").split(".")[0]) - 800
            if excess > 0:
                self.log_text.delete("1.0", f"{excess + 1}.0")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
            self.last_log_var.set(full)
        except Exception:
            pass

    def set_status(self, text: str, color: str = "#1B2330"):
        self.status_var.set(text)
        for lbl in (self.status_label, getattr(self, "setup_status_label", None)):
            try:
                if lbl is not None:
                    lbl.configure(fg=color)
            except Exception:
                pass

    def _build_ui(self):
        # persistent StringVars (widgets live in the main window or in the setup window opened via ☰)
        self.mac_var = tk.StringVar(value=self.cfg.get("last_mac") or DEFAULT_BOX_MAC)
        self.status_var = tk.StringVar(value="Nicht verbunden")
        self.last_log_var = tk.StringVar(value="")
        self.box_wifi_var = tk.StringVar(value="Box-WLAN: noch nicht abgefragt")
        self.wifi_status_var = tk.StringVar(value="Bereit.")
        self.wifi_ssid_var = tk.StringVar(value="")
        self.wifi_pass_var = tk.StringVar(value="")
        self.wifi_scan_var = tk.StringVar(value="")

        # ----- top bar: hamburger menu + compact connection status
        top = tk.Frame(self.root, bg="#EEF1F5")
        top.pack(fill="x")
        self.menu_btn = tk.Button(top, text="☰", font=("Segoe UI", 15, "bold"), relief="flat", bg="#EEF1F5",
                                  activebackground="#DDE3EA", padx=10, command=self._show_menu)
        self.menu_btn.pack(side="left", padx=(4, 4), pady=1)
        tk.Label(top, text=APP_TITLE, font=("Segoe UI", 11, "bold"), bg="#EEF1F5").pack(side="left", pady=2)
        self.status_label = tk.Label(top, textvariable=self.status_var, anchor="e", font=("Segoe UI", 9, "bold"),
                                     bg="#EEF1F5", fg="#8A5A00")
        self.status_label.pack(side="right", padx=10)

        main = tk.Frame(self.root)
        main.pack(fill="both", expand=True, padx=8, pady=6)

        # ----- section 2: coin
        sec2 = tk.LabelFrame(main, text="2 · Kreativmünze wählen", font=("Segoe UI", 10, "bold"))
        sec2.pack(fill="x", pady=4)
        row2 = tk.Frame(sec2)
        row2.pack(fill="x", padx=8, pady=4)
        self.coin_var = tk.StringVar()
        self.coin_cb = ttk.Combobox(row2, textvariable=self.coin_var, state="readonly", width=44)
        self.coin_cb.pack(side="left")
        self.coin_cb.bind("<<ComboboxSelected>>", self._on_coin_selected)
        self.btn_refresh = tk.Button(row2, text="Münzliste aktualisieren", command=self.refresh_list_async)
        self.btn_refresh.pack(side="left", padx=6)
        self.btn_sdlist = tk.Button(row2, text="SD-Karte auflisten", command=self.sd_list_async)
        self.btn_sdlist.pack(side="left", padx=2)

        self.coin_details = tk.Label(sec2, text="Noch keine Münzdaten geladen.", anchor="w", justify="left", fg="#5B6676")
        self.coin_details.pack(fill="x", padx=8, pady=(0, 2))

        track_frame = tk.Frame(sec2)
        track_frame.pack(fill="x", padx=8, pady=(0, 2))
        self.track_list = tk.Listbox(track_frame, height=20, font=("Consolas", 9), activestyle="dotbox",
                                     selectmode="browse", exportselection=False)
        self.track_list.pack(side="left", fill="x", expand=True)
        tsb = tk.Scrollbar(track_frame, command=self.track_list.yview)
        self.track_list.configure(yscrollcommand=tsb.set)
        tsb.pack(side="right", fill="y")
        self.track_list.bind("<<ListboxSelect>>", self._on_track_selected)

        row2b = tk.Frame(sec2)
        row2b.pack(fill="x", padx=8, pady=(0, 4))
        self.btn_del_track = tk.Button(row2b, text="Titel löschen …", command=self.confirm_delete_track)
        self.btn_del_track.pack(side="left")
        self.btn_move_up = tk.Button(row2b, text="↑ Hoch", command=lambda: self.move_track(-1))
        self.btn_move_up.pack(side="left", padx=(6, 2))
        self.btn_move_down = tk.Button(row2b, text="↓ Runter", command=lambda: self.move_track(+1))
        self.btn_move_down.pack(side="left", padx=(0, 6))
        self.sel_track_var = tk.StringVar(value="Kein Titel ausgewählt.")
        tk.Label(row2b, textvariable=self.sel_track_var, anchor="w", fg="#5B6676").pack(side="left", padx=8)

        self.placed_var = tk.StringVar(value="Aufgelegte Münze: –")
        tk.Label(sec2, textvariable=self.placed_var, anchor="w", fg="#1B2330").pack(fill="x", padx=8, pady=(0, 4))

        # ----- section 3: music
        sec3 = tk.LabelFrame(main, text="3 · Musik (Dateien auswählen)", font=("Segoe UI", 10, "bold"))
        sec3.pack(fill="x", pady=4)
        row3 = tk.Frame(sec3)
        row3.pack(fill="x", padx=8, pady=4)
        self.btn_folder = tk.Button(row3, text="Dateien zum Übertragen auswählen", command=self._pick_files)
        self.btn_folder.pack(side="left")
        self.folder_var = tk.StringVar(value="Keine Dateien ausgewählt.")
        tk.Label(row3, textvariable=self.folder_var, anchor="w", fg="#5B6676").pack(side="left", padx=8)
        self.btn_clear_files = tk.Button(row3, text="Auswahl löschen", command=self._clear_files)
        self.btn_clear_files.pack(side="left", padx=(8, 0))
        tk.Label(
            sec3, anchor="w", justify="left", fg="#8A5A00", wraplength=940,
            text="Hinweis: Die Titel werden nach dem Dateinamen alphabetisch sortiert. Dateien daher in der gewünschten "
                 "Reihenfolge benennen (z. B. 01 …, 02 …) oder die Reihenfolge nach dem Übertragen mit ↑ / ↓ verschieben."
        ).pack(fill="x", padx=8, pady=(0, 2))

        row3t = tk.Frame(sec3)
        row3t.pack(fill="x", padx=8, pady=(0, 2))
        tk.Label(row3t, text="Zielmünze für neue Dateien:").pack(side="left")
        self.target_var = tk.StringVar()
        self.target_cb = ttk.Combobox(row3t, textvariable=self.target_var, state="readonly", width=44)
        self.target_cb.pack(side="left", padx=6)
        self.target_cb.bind("<<ComboboxSelected>>", self._on_target_selected)

        self.replace_var = tk.BooleanVar(value=False)
        self.replace_chk = tk.Checkbutton(sec3, text="Vorhandene Titel der Münze vor dem Übertragen löschen (nur Registrierung, CMD 197)",
                                          variable=self.replace_var)
        self.replace_chk.pack(anchor="w", padx=8)

        row3b = tk.Frame(sec3)
        row3b.pack(fill="x", padx=8, pady=4)
        self.btn_start = tk.Button(row3b, text="Auf Münze übertragen", font=("Segoe UI", 10, "bold"), command=self.confirm_transfer)
        self.btn_start.pack(side="left")
        self.btn_wipe = tk.Button(row3b, text="Münze leeren (Registrierung)", command=self._confirm_wipe)
        self.btn_wipe.pack(side="left", padx=6)
        self.delete_files_var = tk.BooleanVar(value=False)
        tk.Checkbutton(row3b, text="dabei auch Dateien löschen (CMD 185)", variable=self.delete_files_var).pack(side="left", padx=4)

        # ----- section 4: progress / log
        sec4 = tk.LabelFrame(main, text="Fortschritt & Protokoll", font=("Segoe UI", 10, "bold"))
        sec4.pack(fill="both", expand=True, pady=4)
        self.progress_var = tk.StringVar(value="Bereit.")
        tk.Label(sec4, textvariable=self.progress_var, anchor="w", font=("Segoe UI", 10, "bold")).pack(fill="x", padx=8, pady=(4, 0))
        sbar = tk.Frame(sec4)
        sbar.pack(fill="x", padx=8, pady=4)
        self.progress = ttk.Progressbar(sbar, maximum=1000)
        self.progress.pack(fill="x", expand=True)
        self.percent_var = tk.StringVar(value="0 %")
        self.percent_label = tk.Label(sbar, textvariable=self.percent_var, font=("Segoe UI", 9, "bold"),
                                      bg="#FFFFFF", fg="#1B2330", padx=6)
        self.percent_label.place(relx=0.5, rely=0.5, anchor="center")

        logf = tk.Frame(sec4)
        logf.pack(fill="both", expand=True, padx=8, pady=2)
        self.log_text = tk.Text(logf, height=6, font=("Consolas", 9), bg="#F0F2F6", state="disabled", wrap="word")
        sb = tk.Scrollbar(logf, command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

        self._build_setup_window()
        try:
            self._update_buttons()
        except Exception:
            pass

    # ------------------------------------------------------------------ setup window (hamburger menu)
    def _build_setup_window(self):
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("Einrichtung – Bluetooth & WLAN")
        win.geometry("800x780")
        win.protocol("WM_DELETE_WINDOW", self._hide_setup)
        self.setup_win = win
        main = tk.Frame(win)
        main.pack(fill="both", expand=True, padx=8, pady=6)

        sec1 = tk.LabelFrame(main, text="1 · Lautsprecherbox (Bluetooth LE)", font=("Segoe UI", 10, "bold"))
        sec1.pack(fill="x", pady=4)
        self.setup_status_label = tk.Label(sec1, textvariable=self.status_var, anchor="w", font=("Segoe UI", 10, "bold"))
        self.setup_status_label.pack(fill="x", padx=8, pady=(4, 0))
        tk.Label(sec1, textvariable=self.last_log_var, anchor="w", fg="#5B6676", font=("Consolas", 9)).pack(fill="x", padx=8)
        row = tk.Frame(sec1)
        row.pack(fill="x", padx=8, pady=4)
        tk.Label(row, text="Box-MAC:").pack(side="left")
        tk.Entry(row, textvariable=self.mac_var, width=20).pack(side="left", padx=4)
        self.btn_connect = tk.Button(row, text="Verbinden", command=self._do_connect)
        self.btn_connect.pack(side="left", padx=2)
        self.btn_scan = tk.Button(row, text="Scannen", command=self._do_scan)
        self.btn_scan.pack(side="left", padx=2)
        self.btn_disc = tk.Button(row, text="Trennen", command=self._do_disconnect)
        self.btn_disc.pack(side="left", padx=2)
        self.dev_list = tk.Listbox(sec1, height=4, font=("Consolas", 9))
        self.dev_list.pack(fill="x", padx=8, pady=2)
        self.dev_list.bind("<Double-Button-1>", self._on_dev_double)
        tk.Label(sec1, textvariable=self.box_wifi_var, anchor="w", fg="#5B6676").pack(fill="x", padx=8, pady=(0, 2))
        tk.Label(sec1, text="Box einschalten, Bluetooth am Handy aus. Beim Start verbindet sich die App automatisch mit der zuletzt "
                            "verwendeten Box (MAC wird gespeichert).",
                 anchor="w", justify="left", fg="#5B6676", wraplength=750).pack(fill="x", padx=8, pady=(0, 4))

        secw = tk.LabelFrame(main, text="WLAN der Box ändern (nur 2,4 GHz)", font=("Segoe UI", 10, "bold"))
        secw.pack(fill="x", pady=4)
        tk.Label(secw, text="Die Box verbindet sich nur mit 2,4-GHz-WLANs. WLAN der Box suchen oder SSID und Passwort eingeben.",
                 anchor="w", justify="left", fg="#5B6676", wraplength=750).pack(fill="x", padx=8, pady=(4, 2))
        roww1 = tk.Frame(secw)
        roww1.pack(fill="x", padx=8, pady=2)
        self.btn_wifi_scan = tk.Button(roww1, text="WLANs der Box suchen", command=self._wifi_scan_async)
        self.btn_wifi_scan.pack(side="left")
        self.wifi_scan_cb = ttk.Combobox(roww1, textvariable=self.wifi_scan_var, state="readonly", width=48)
        self.wifi_scan_cb.pack(side="left", padx=6)
        self.wifi_scan_cb.bind("<<ComboboxSelected>>", self._on_wifi_net_selected)
        roww2 = tk.Frame(secw)
        roww2.pack(fill="x", padx=8, pady=2)
        tk.Label(roww2, text="SSID:").pack(side="left")
        tk.Entry(roww2, textvariable=self.wifi_ssid_var, width=36).pack(side="left", padx=6)
        roww3 = tk.Frame(secw)
        roww3.pack(fill="x", padx=8, pady=2)
        tk.Label(roww3, text="Passwort:").pack(side="left")
        tk.Entry(roww3, textvariable=self.wifi_pass_var, width=36, show="*").pack(side="left", padx=6)
        roww4 = tk.Frame(secw)
        roww4.pack(fill="x", padx=8, pady=(4, 4))
        self.btn_wifi_connect = tk.Button(roww4, text="Box mit WLAN verbinden", font=("Segoe UI", 10, "bold"),
                                          command=self._wifi_connect_async)
        self.btn_wifi_connect.pack(side="left")
        tk.Label(roww4, textvariable=self.wifi_status_var, anchor="w", fg="#5B6676", wraplength=520, justify="left").pack(side="left", padx=8)

        bottom = tk.Frame(main)
        bottom.pack(fill="x", pady=6)
        tk.Button(bottom, text="Schließen", command=self._hide_setup).pack(side="right")

    def _show_menu(self):
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="Einrichtung (Bluetooth & WLAN) …", command=self._open_setup)
        m.add_separator()
        m.add_command(label="Protokoll speichern unter …", command=self._save_log_as)
        m.add_separator()
        m.add_command(label="Beenden", command=self._on_close)
        try:
            m.tk_popup(self.menu_btn.winfo_rootx(), self.menu_btn.winfo_rooty() + self.menu_btn.winfo_height())
        finally:
            m.grab_release()

    def _open_setup(self):
        try:
            self.setup_win.deiconify()
            self.setup_win.lift()
            self.setup_win.focus_force()
            self._update_buttons()
        except Exception:
            pass

    def _hide_setup(self):
        try:
            self.setup_win.withdraw()
        except Exception:
            pass

    # ------------------------------------------------------------------ BLE callbacks
    def _on_ble_log(self, line: str):
        self.append_log("BLE: " + line)

    def _on_ble_state(self, text: str, ready: bool):
        self.ble_ready = ready
        self.set_status(text, "#1B7F3B" if ready else ("#B3261E" if text.startswith("Nicht") else "#8A5A00"))
        self._update_buttons()

    def _coin_label(self, s: P.Story) -> str:
        n = len(s.sections)
        tag = "  ·  aufgelegt" if s.coin_id == self.placed_coin_id else ("  ·  leer (als Ziel wählbar)" if n == 0 else "")
        return f"{s.coin_id}  ·  {n} Titel{tag}"

    def _refresh_coin_labels(self):
        """Rebuild both coin comboboxes (section 2 + target selection in section 3), keeping the chosen indices."""
        ci = self.coin_cb.current()
        ti = self.target_cb.current()
        labels = [self._coin_label(s) for s in self.stories]
        self.coin_cb["values"] = labels
        self.target_cb["values"] = labels
        if 0 <= ci < len(labels):
            self.coin_cb.current(ci)
        if 0 <= ti < len(labels):
            self.target_cb.current(ti)

    def _on_placed(self, coin: str, folder):
        if coin == "00000000":
            self.placed_coin_id = None
            self.placed_folder = None
            self.placed_var.set("Aufgelegte Münze: keine")
            self.append_log("Box meldet: keine Münze aufgelegt.")
            self._refresh_coin_labels()
            return
        self.placed_coin_id = coin
        box_folder = folder if (folder and P.is_creative_folder(folder)) else None
        if not coin.startswith("C"):
            self.placed_var.set(f"Aufgelegte Münze: {coin} (keine Kreativmünze)")
            self._refresh_coin_labels()
            return
        existing_known = self.known_coins.get(coin)
        if box_folder:
            folder_ok = box_folder
            if existing_known != box_folder:
                self.known_coins[coin] = box_folder
                self._save_cfg()
                if existing_known and P.is_creative_folder(existing_known):
                    self.append_log(f"Box meldet Ordner-Kennung für {coin}: {short_hash(box_folder, 16)} (vorher {short_hash(existing_known, 16)})")
                else:
                    self.append_log(f"Box meldet Ordner-Kennung für {coin}: {short_hash(box_folder, 16)}")
        elif existing_known and P.is_creative_folder(existing_known):
            folder_ok = existing_known
        else:
            # Same rule as the Android app: an unmapped/empty creative coin gets a deterministic folder name.
            # The box adopts it on the first announce (CMD 189) / transfer.
            folder_ok = P.to_hex(P.sha256(("CoinTunes:" + coin).encode("ascii")))
            self.known_coins[coin] = folder_ok
            self._save_cfg()
            self.append_log(f"Kreativmünze {coin} erkannt – auf der Box noch ohne Titel/Ordner. Ordner-Kennung neu vergeben: {short_hash(folder_ok, 16)}")
            self.append_log("Zum Übertragen die Münze von der Box nehmen – der Transfer läuft nur ohne aufgelegte Münze stabil.")
        self.placed_var.set(f"Aufgelegte Münze: {coin} – Ordner {short_hash(folder_ok, 16)}")
        # A newly placed creative coin (also with 0 titles / folder assigned just now) must be selectable as target coin right away.
        found = next((s for s in self.stories if s.coin_id == coin), None)
        if found is None:
            self.stories.append(P.Story(coin, folder_ok, [], True))
        elif found.folder != folder_ok:
            found.folder = folder_ok
        self._refresh_coin_labels()
        # select the placed coin if it is in the list (no automatic list reload here: cmd-192 queries would loop)
        if not self.busy:
            for i, s in enumerate(self.stories):
                if s.coin_id == coin:
                    if self.coin_cb.current() != i or self.selected_coin_id != coin:
                        self._select_coin(s)
                    break

    def _on_wifi(self, code: int, ssid: str):
        self.box_wifi_var.set(f"Box-WLAN: {P.wifi_state_text(code)}" + (f' ("{ssid}")' if ssid else ""))

    # ------------------------------------------------------------------ box WLAN setup (CMD 181/182/191)
    def _on_wifi_net_selected(self, _evt=None):
        entry = self.wifi_scan_cb.get()
        if not entry:
            return
        p = entry.rfind("  (")
        self.wifi_ssid_var.set(entry[:p] if p > 0 else entry)

    def _wifi_scan_async(self):
        if not self.ble_ready or self.busy:
            return
        self.btn_wifi_scan.configure(state="disabled")
        self.wifi_status_var.set("Frage WLAN-Liste der Box ab (CMD 181) …")
        def run():
            try:
                r = self.ble.scan_wifi_list(8000)
                nets = P.parse_wifi_list(r.content)
                self.append_log(f"WLAN-Liste der Box ({len(nets)}): " + (", ".join(f"{s} ({rssi})" for s, rssi in nets) if nets else "(leer)"))
                self.ui(self._show_wifi_nets, nets)
            except Exception as e:
                self.append_log(f"WLAN-Liste (CMD 181): {e}")
                self.ui(self.wifi_status_var.set, f"WLAN-Liste nicht abrufbar: {e}")
                self.ui(self._update_buttons)
        threading.Thread(target=run, daemon=True).start()

    def _show_wifi_nets(self, nets: list):
        labels = [f"{ssid}  ({rssi} dBm)" for ssid, rssi in nets]
        self.wifi_scan_cb["values"] = labels
        if labels:
            self.wifi_scan_cb.current(0)
            self._on_wifi_net_selected()
            self.wifi_status_var.set(f"{len(labels)} WLAN(s) gefunden – auswählen oder SSID eingeben.")
        else:
            self.wifi_status_var.set("Die Box hat keine WLANs gemeldet – SSID von Hand eingeben (2,4 GHz).")
        self._update_buttons()

    def _wifi_connect_async(self):
        if not self.ble_ready or self.busy or self.wifi_connecting:
            return
        ssid = self.wifi_ssid_var.get().strip()
        password = self.wifi_pass_var.get()
        if not ssid:
            messagebox.showinfo(APP_TITLE, "Bitte zuerst eine SSID eingeben oder aus der Liste auswählen.")
            return
        self.wifi_connecting = True
        self._update_buttons()
        self.wifi_status_var.set(f"Verbinde Box mit \"{ssid}\" …")
        threading.Thread(target=self._wifi_connect_worker, args=(ssid, password), daemon=True).start()

    def _wifi_connect_worker(self, ssid: str, password: str):
        err = None
        ip = None
        try:
            if not self.ble.wait_ready(30000):
                raise IOError("Bluetooth-Verbindung zur Box fehlt")
            start = time.time()
            try:
                r = self.ble.connect_wifi(ssid, password, 4000)
                st = r.content[0] if r.content else -1
                self.append_log(f"CMD 182 (WLAN \"{ssid}\") beantwortet: cmd {r.cmd}, Status {st}")
            except Exception as e:
                self.append_log(f"CMD 182: {e} – prüfe den WLAN-Status weiter …")
            last_state = -99
            last_ssid = None
            connected = False
            loop_i = 0
            while time.time() - start < 40:
                time.sleep(0.7)
                loop_i += 1
                if loop_i % 5 == 0:
                    try:
                        self.ble.query_wifi_state(1500)
                    except Exception:
                        pass
                st = self.ble.box_wifi_state
                cur_ssid = self.ble.box_wifi_ssid or ""
                if st != last_state or cur_ssid != last_ssid:
                    last_state = st
                    last_ssid = cur_ssid
                    txt = f"Box-WLAN: {P.wifi_state_text(st)}" + (f' ("{cur_ssid}")' if cur_ssid else "") + " …"
                    self.ui(self.wifi_status_var.set, txt)
                    self.append_log(f"WLAN-Status: {P.wifi_state_text(st)}" + (f' ("{cur_ssid}")' if cur_ssid else ""))
                if st == 0 and cur_ssid.lower() == ssid.lower():
                    connected = True
                    break
                if st == 5:
                    raise IOError("Falsches WLAN-Passwort (Box-Status 5)")
                if st == 4:
                    raise IOError("Das WLAN der Box ist ausgeschaltet (Status 4)")
                if st == 3:
                    raise IOError("Die Box meldet einen Serverfehler (Status 3)")
                if st == 2 and time.time() - start > 12:
                    raise IOError(f"Die Box hat sich nicht mit \"{ssid}\" verbunden (Status: getrennt)")
            if not connected:
                cur_ssid = self.ble.box_wifi_ssid or ""
                raise IOError(f"Zeitüberschreitung – Box ist {P.wifi_state_text(self.ble.box_wifi_state)}"
                              + (f' ("{cur_ssid}")' if cur_ssid else "") + f', nicht mit "{ssid}"')
            time.sleep(1.5)   # DHCP
            try:
                ipr = self.ble.request_ip(4000)
                ip = ipr.content.decode("ascii", errors="replace").strip()
                self.append_log(f"Box ist im WLAN \"{self.ble.box_wifi_ssid or ssid}\" – IP {ip}")
            except Exception as e:
                self.append_log(f"Box ist im WLAN \"{self.ble.box_wifi_ssid or ssid}\", IP-Abfrage fehlgeschlagen: {e}")
            self.ui(self.wifi_status_var.set, f"Verbunden: Box ist im WLAN \"{ssid}\"" + (f" – IP {ip}" if ip else "") + ".")
        except Exception as e:
            err = str(e)
            self.append_log(f"WLAN-Verbindung fehlgeschlagen: {err}")
            self.ui(self.wifi_status_var.set, f"Fehlgeschlagen: {err}")
        finally:
            self.wifi_connecting = False
            self.ui(self._update_buttons)
            if err:
                try:
                    self.ble.query_wifi_state(1500)
                except Exception:
                    pass

    # ------------------------------------------------------------------ connect / scan
    def _auto_connect(self):
        mac = self.mac_var.get().strip()
        if mac:
            self.append_log(f"Verbinde automatisch mit zuletzt verwendeter Box {mac} …")
            threading.Thread(target=self._connect_worker, args=(mac,), daemon=True).start()

    def _do_connect(self):
        mac = self.mac_var.get().strip().upper()
        if not mac:
            messagebox.showinfo(APP_TITLE, "Bitte Box-MAC eingeben oder Scannen.")
            return
        self.cfg["last_mac"] = mac
        self._save_cfg()
        self.ble_ready = False
        threading.Thread(target=self._connect_worker, args=(mac,), daemon=True).start()

    def _connect_worker(self, mac: str):
        try:
            self.ble.connect(mac)
            self.ui(self._after_connect_ok)
        except Exception as e:
            self.append_log(f"Verbindung fehlgeschlagen: {e}")
            self.ui(self.set_status, f"Nicht verbunden: {e}", "#B3261E")

    def _after_connect_ok(self):
        self._update_buttons()
        self.refresh_list_async()

    def _do_disconnect(self):
        self.ble_ready = False
        threading.Thread(target=self._disc_worker, daemon=True).start()

    def _disc_worker(self):
        self.ble.disconnect()
        self.append_log("Verbindung getrennt (manuell).")

    def _do_scan(self):
        self.btn_scan.configure(state="disabled")
        self.dev_list.delete(0, "end")
        self.append_log("Suche nach Bluetooth-Geräten (8 s) …")

        def run():
            try:
                found = self.ble.scan(timeout=8.0, wait=25.0)
                self.ui(self._show_scan, found)
            except Exception as e:
                self.append_log(f"Scan fehlgeschlagen: {e}")
                self.ui(lambda: self.btn_scan.configure(state="normal"))
        threading.Thread(target=run, daemon=True).start()

    def _show_scan(self, found: list):
        self.btn_scan.configure(state="normal")
        self._scan_found = found
        self.dev_list.delete(0, "end")
        if not found:
            self.append_log("Keine Bluetooth-Geräte gefunden (ist Bluetooth an und die Box in der Nähe?).")
            return
        for d in found:
            name = d["name"] or "(ohne Namen)"
            self.dev_list.insert("end", f"{d['address']}  {name}  {d['rssi']} dBm")
        self.append_log(f"{len(found)} Gerät(e) gefunden – Doppelklick verbindet.")
        # auto-select box if present
        for i, d in enumerate(found):
            if d["address"].upper() == self.mac_var.get().strip().upper():
                self.dev_list.selection_clear(0, "end")
                self.dev_list.selection_set(i)

    def _on_dev_double(self, _evt):
        sel = self.dev_list.curselection()
        if not sel:
            return
        found = getattr(self, "_scan_found", [])
        i = sel[0]
        if 0 <= i < len(found):
            self.mac_var.set(found[i]["address"])
            self._do_connect()

    # ------------------------------------------------------------------ list handling
    def refresh_list_async(self, silent: bool = False):
        if self.busy or not self.ble_ready:
            if not silent and not self.ble_ready:
                messagebox.showinfo(APP_TITLE, "Bitte zuerst mit der Box verbinden.")
            return
        self.busy = True
        self._update_buttons()
        self.progress_var.set("Lade Münzliste …")
        threading.Thread(target=self._refresh_worker, args=(silent,), daemon=True).start()

    def _merge_sd_stories(self, stories: list[P.Story]) -> list[P.Story]:
        """CMD 198 (story list) sometimes lags behind the SD file list for a newly created creative coin.
        CMD 171 reads file_list.info directly -> add missing creative coins / newer versions."""
        sd_stories = None
        last_err = None
        time.sleep(0.8)   # the box can be busy right after a large CMD 198 response
        for attempt in range(1, 4):
            try:
                r = self.ble.get_file_list(9000)
                _total, _used, parsed = P.parse_file_list(r.content)
                if parsed:
                    sd_stories = parsed
                    break
            except Exception as e:
                last_err = e
            if attempt < 3:
                time.sleep(1.6)
        if sd_stories is None:
            self.append_log(f"SD-Liste (CMD 171) zur Ergänzung nicht abrufbar: {last_err}")
            return stories
        by_id = {s.coin_id: s for s in stories}
        added = updated = 0
        for s in sd_stories:
            if not s.coin_id.startswith("C"):
                continue
            cur = by_id.get(s.coin_id)
            if cur is None:
                stories.append(s)
                by_id[s.coin_id] = s
                added += 1
            elif len(s.sections) > len(cur.sections):
                idx = next(i for i, x in enumerate(stories) if x.coin_id == s.coin_id)
                stories[idx] = s
                by_id[s.coin_id] = s
                updated += 1
        if added or updated:
            self.append_log(f"SD-Liste (CMD 171) ergänzt: {added} fehlende Kreativmünze(n), {updated} mit mehr Titeln aktualisiert.")
        return stories

    def fetch_stories_blocking(self, log_ok: bool = True, merge_sd: bool = False) -> list[P.Story]:
        last = None
        for _ in range(4):
            try:
                r = self.ble.get_story_list(6000)
                stories = P.parse_story_list(r.content)
                if log_ok:
                    self.append_log(f"Münzliste empfangen (cmd {r.cmd}, {len(stories)} Einträge).")
                if not stories:
                    self.append_log(f"⚠ Box meldet eine LEERE Münzliste (cmd {r.cmd}, {len(r.content)} B Inhalt) – "
                                    f"evtl. SD-Karte fehlt/leer oder die Box ist noch beschäftigt.")
                if merge_sd:
                    stories = self._merge_sd_stories(stories)
                return stories
            except Exception as e:
                last = e
                time.sleep(0.9)
        # fallback CMD 171 -> cmd 8 (SD file list)
        try:
            r = self.ble.get_file_list(9000)
            total, used, stories = P.parse_file_list(r.content)
            if stories:
                self.append_log(f"Münzliste über CMD 171 (SD-Dateiliste) geladen: {len(stories)} Einträge.")
                return stories
            self.append_log(f"CMD 171 (SD-Dateiliste) lieferte keine Einträge ({len(r.content)} B).")
        except Exception as e2:
            self.append_log(f"CMD 171 (SD-Dateiliste): {e2}")
        raise IOError(f"keine Antwort auf CMD 198 ({last})")

    def _refresh_worker(self, silent: bool):
        try:
            self._refresh_impl(silent)
        except Exception as e:
            self.append_log(f"Münzliste konnte nicht geladen werden: {e}")
            self.progress_var.set("Münzliste nicht abrufbar.")
        finally:
            self.busy = False
            self.ui(self._update_buttons)

    def _refresh_file_key(self):
        try:
            kr = self.ble.request_file_key(4000)
            kc = kr.content
            if len(kc) >= 48:
                k = kc[:32].decode("ascii", errors="replace")
                iv = kc[32:48].decode("ascii", errors="replace")
                hexc = "0123456789abcdefABCDEF"
                if len(k) == 32 and all(c in hexc for c in k) and len(iv) == 16 and all(c in hexc for c in iv):
                    if (k, iv) != (self.ble_key_hex, self.ble_iv_hex):
                        self.ble_key_hex, self.ble_iv_hex = k, iv
                        self.append_log("Dateischlüssel der Box gelesen (CMD 176).")
                    return
            self.append_log("Dateischlüssel-Antwort (CMD 176) unerwartet.")
        except Exception as e:
            self.append_log(f"Dateischlüssel-Abfrage (CMD 176): {e}")

    def _refresh_impl(self, silent: bool):
        stories = self.fetch_stories_blocking(merge_sd=True)
        self._refresh_file_key()
        self.ui(self.apply_stories, stories)
        try:
            r = self.ble.query_placed_coin(2500)
            pc = P.parse_playing_info(r.content)
            if pc:
                self.ui(self._on_placed, pc.nfc_id, pc.folder or None)
        except Exception as e:
            self.append_log(f"Aufgelegte Münze nicht abfragbar ({e}).")
        try:
            r = self.ble.query_wifi_state(1800)
            if r.content:
                code = r.content[0]
                ssid = r.content[1:].decode("utf-8", errors="replace").strip()
                self.ui(self._on_wifi, code, ssid)
                if code != 0:
                    self.append_log(f"⚠ Box-WLAN: {P.wifi_state_text(code)} – zum Übertragen müssen Box und PC im selben WLAN/Netzwerk sein.")
        except Exception:
            pass
        if not silent:
            try:
                r = self.ble.scan_wifi_list(6000)
                nets = P.parse_wifi_list(r.content)
                box_ssid = self.ble.box_wifi_ssid
                for ssid, rssi in nets:
                    if box_ssid and ssid.lower() == box_ssid.lower():
                        self.append_log(f'Funkqualität: Box sieht ihr WLAN "{ssid}" mit {rssi} dBm')
                        break
            except Exception as e:
                self.append_log(f"Funkqualität (CMD 181): {e}")
        self.ui(self.progress_var.set, "Münzliste geladen.")

    def apply_stories(self, live: list[P.Story]):
        changed = False
        for s in live:
            if s.coin_id.startswith("C") and P.is_creative_folder(s.folder):
                if self.known_coins.get(s.coin_id) != s.folder:
                    self.known_coins[s.coin_id] = s.folder
                    changed = True
        for cid in list(self.known_coins):
            if not cid.startswith("C"):
                continue
            n = 0
            for s in live:
                if s.coin_id == cid:
                    n = len(s.sections)
                    break
            if self.known_sections.get(cid) != n:
                self.known_sections[cid] = n
                changed = True
        if changed:
            self._save_cfg()

        merged: list[P.Story] = [s for s in live if s.coin_id.startswith("C")]
        have = {s.coin_id for s in merged}
        for cid, folder in self.known_coins.items():
            if cid not in have and P.is_creative_folder(folder):
                merged.append(P.Story(cid, folder, [], True))
        self.stories = merged
        self._refresh_coin_labels()
        total_creative = sum(len(s.sections) for s in merged)
        total_dur = sum(sec.duration_sec for s in merged for sec in s.sections)
        self.append_log(f"Box-Liste: {len(live)} Einträge; Kreativmünzen: " +
                        (", ".join(f"{s.coin_id} ({len(s.sections)} Titel)" for s in merged if s.sections) or "keine") +
                        f"; insgesamt {total_creative} Titel, {fmt_duration(total_dur)}")
        # select coin
        idx = -1
        for pref in (self.selected_coin_id, self.placed_coin_id, self.cfg.get("last_coin")):
            if pref:
                for i, s in enumerate(merged):
                    if s.coin_id == pref:
                        idx = i
                        break
            if idx >= 0:
                break
        if idx < 0 and merged:
            idx = 0
        if idx >= 0:
            self.coin_cb.current(idx)
            self._select_coin(merged[idx], log=False)
        else:
            self.selected_coin_id = None
            self.coin_cb.set("")
            self.target_cb.set("")
            self.track_list.delete(0, "end")
            self.sel_track_var.set("Kein Titel ausgewählt.")
            self.coin_details.configure(text="Keine Kreativmünze gefunden. Lege eine Münze auf die Box oder übertrage auf eine bekannte Münze.")

    def _on_coin_selected(self, _evt=None):
        idx = self.coin_cb.current()
        if 0 <= idx < len(self.stories):
            self._select_coin(self.stories[idx])

    def _on_target_selected(self, _evt=None):
        idx = self.target_cb.current()
        if 0 <= idx < len(self.stories):
            self._select_coin(self.stories[idx])

    def _display_track_name(self, sec: P.Section) -> str | None:
        """Original MP3 file name (local catalog) or the decrypted original-app title (AES encrypted section name)."""
        known = self.track_names.get(sec.name.strip().lower())
        if known:
            return known
        return P.decrypt_box_name(sec.name, self.ble_key_hex, self.ble_iv_hex)

    def _track_line(self, sec: P.Section) -> str:
        known = self._display_track_name(sec)
        if known:
            label = known if len(known) <= 52 else "…" + known[-51:]
        else:
            label = f"{short_hash(sec.name, 12)} (Titelname unbekannt)"
        size = f"  {fmt_size(sec.size):>8}" if sec.size > 0 else ""
        return f"  {sec.index:2d}.  {fmt_duration(sec.duration_sec):>5}  {label:<54}  {sec.date}{size}"

    def _on_track_selected(self, _evt=None):
        sel = self.selected_section()
        if sel is None:
            self.sel_track_var.set("Kein Titel ausgewählt.")
        else:
            _coin, sec = sel
            known = self._display_track_name(sec) or short_hash(sec.name, 16)
            self.sel_track_var.set(f"Ausgewählt: Position {sec.index}, {fmt_duration(sec.duration_sec)}, {known}")
        self._update_buttons()

    def selected_section(self):
        coin = self.selected_story()
        if coin is None:
            return None
        sel = self.track_list.curselection()
        if not sel:
            return None
        i = sel[0]
        if 0 <= i < len(coin.sections):
            return coin, coin.sections[i]
        return None

    def _select_coin(self, s: P.Story, log: bool = True):
        self.selected_coin_id = s.coin_id
        self.cfg["last_coin"] = s.coin_id
        self._save_cfg()
        # keep the two coin comboboxes (details / target for new files) in sync
        for i, x in enumerate(self.stories):
            if x.coin_id == s.coin_id:
                if self.coin_cb.current() != i:
                    self.coin_cb.current(i)
                if self.target_cb.current() != i:
                    self.target_cb.current(i)
                break
        info = f"Ordner-Kennung: {short_hash(s.folder, 24)}  ({len(s.sections)} Titel auf der Box)"
        if not s.sections:
            info += " – noch keine Titel; zum Übertragen die Münze von der Box NEHMEN."
        self.coin_details.configure(text=info)
        self.track_list.delete(0, "end")
        for sec in s.sections:
            self.track_list.insert("end", self._track_line(sec))
        self.sel_track_var.set("Kein Titel ausgewählt." if s.sections else "Keine Titel vorhanden.")
        if log:
            self.append_log(f"Münze gewählt: {s.coin_id} ({len(s.sections)} Titel)")
        self._update_buttons()

    def selected_story(self) -> P.Story | None:
        idx = self.coin_cb.current()
        if 0 <= idx < len(self.stories):
            return self.stories[idx]
        return None

    # ------------------------------------------------------------------ folder pick / track name catalog
    @staticmethod
    def _scan_mp3_folder(d: str) -> list[dict]:
        files = []
        for root, _dirs, names in os.walk(d):
            for n in sorted(names):
                if n.lower().endswith(".mp3") and not n.startswith("."):
                    full = os.path.join(root, n)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        size = 0
                    rel = os.path.relpath(full, d)
                    files.append({"path": full, "name": n, "rel": rel, "size": size})
        files.sort(key=lambda f: f["name"].lower())
        return files

    def _hash_mp3_file(self, path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest().upper()

    def _index_track_names_async(self, files: list[dict], silent: bool = False):
        """Map SHA256(track).chpt -> original MP3 file name (relative to its folder), so the coin list can show names."""
        def run():
            added = 0
            checked = 0
            for f in files:
                try:
                    sec = self._hash_mp3_file(f["path"]) + ".chpt"
                    key = sec.lower()
                    checked += 1
                    if self.track_names.get(key) != f["rel"]:
                        self.track_names[key] = f["rel"]
                        added += 1
                except Exception:
                    pass
            if added:
                self._save_track_names()
                self.ui(self._on_track_names_updated, added, checked, silent)
        threading.Thread(target=run, daemon=True).start()

    def _on_track_names_updated(self, added: int, checked: int, silent: bool):
        if not silent or added:
            self.append_log(f"Titelnamen-Zuordnung: {added} neu aus {checked} MP3-Datei(en) übernommen.")
        coin = self.selected_story()
        if coin is not None:
            sel = self.track_list.curselection()
            keep = sel[0] if sel else None
            self._select_coin(coin, log=False)
            if keep is not None and keep < self.track_list.size():
                self.track_list.selection_set(keep)
                self._on_track_selected()

    def _auto_index_last_folder(self):
        d = self.cfg.get("last_mp3_dir") or ""
        if not d or not os.path.isdir(d):
            return
        files = self._scan_mp3_folder(d)
        if files:
            self._index_track_names_async(files, silent=True)

    def _clear_files(self):
        if self.busy or not self.files:
            return
        self.files = []
        self.folder_var.set("Keine Dateien ausgewählt.")
        self.append_log("Dateiauswahl gelöscht – bitte neue Dateien auswählen.")
        self._update_buttons()

    def _pick_files(self):
        initial = self.cfg.get("last_mp3_dir") or os.path.expanduser("~")
        paths = filedialog.askopenfilenames(
            title="Dateien zum Übertragen auswählen", initialdir=initial,
            filetypes=[("MP3-Dateien", "*.mp3"), ("Alle Dateien", "*.*")])
        if not paths:
            return
        files = []
        for full in paths:
            if not full.lower().endswith(".mp3"):
                continue
            name = os.path.basename(full)
            try:
                size = os.path.getsize(full)
            except OSError:
                size = 0
            files.append({"path": full, "name": name, "rel": name, "size": size})
        if not files:
            messagebox.showinfo(APP_TITLE, "Bitte MP3-Dateien auswählen.")
            return
        files.sort(key=lambda f: f["name"].lower())
        self.cfg["last_mp3_dir"] = os.path.dirname(paths[0])
        self._save_cfg()
        self.files = files
        total = sum(f["size"] for f in files)
        self.folder_var.set(f"{len(files)} MP3-Datei(en) ({fmt_size(total)}) ausgewählt")
        self.append_log(f"Dateien ausgewählt: {len(files)} MP3-Datei(en) ({fmt_size(total)})")
        for i, f in enumerate(files[:30]):
            self.append_log(f"  {i + 1:2d}. {f['rel']}  ({fmt_size(f['size'])})")
        if len(files) > 30:
            self.append_log(f"  … und {len(files) - 30} weitere")
        self._index_track_names_async(files)
        self._update_buttons()

    # ------------------------------------------------------------------ buttons state
    def _update_buttons(self):
        busy = self.busy
        ready = self.ble_ready
        coin = self.selected_story()
        coin_ok = coin is not None and P.is_creative_folder(coin.folder)
        self.btn_connect.configure(state="normal" if not busy else "disabled")
        self.btn_scan.configure(state="normal" if not busy else "disabled")
        self.btn_disc.configure(state="normal" if not busy else "disabled")
        self.btn_refresh.configure(state="normal" if (ready and not busy) else "disabled")
        self.btn_sdlist.configure(state="normal" if (ready and not busy) else "disabled")
        self.btn_folder.configure(state="normal" if not busy else "disabled")
        self.btn_clear_files.configure(state="normal" if (not busy and self.files) else "disabled")
        self.btn_start.configure(state="normal" if (ready and not busy and coin_ok and self.files) else "disabled")
        self.btn_wipe.configure(state="normal" if (ready and not busy and coin_ok) else "disabled")
        sel = self.selected_section()
        track_ok = sel is not None
        can_up = can_down = False
        if sel is not None:
            c, sec = sel
            try:
                pos = next(i for i, x in enumerate(c.sections) if x.index == sec.index and x.name == sec.name)
                can_up = pos > 0
                can_down = pos < len(c.sections) - 1
            except StopIteration:
                pass
        self.btn_del_track.configure(state="normal" if (ready and not busy and track_ok) else "disabled")
        self.btn_move_up.configure(state="normal" if (ready and not busy and can_up) else "disabled")
        self.btn_move_down.configure(state="normal" if (ready and not busy and can_down) else "disabled")
        wifi_ok = ready and not busy and not self.wifi_connecting
        self.btn_wifi_scan.configure(state="normal" if wifi_ok else "disabled")
        self.btn_wifi_connect.configure(state="normal" if wifi_ok else "disabled")

    # ------------------------------------------------------------------ transfer dialog (bold red warning)
    def confirm_transfer(self):
        coin = self.selected_story()
        if coin is None:
            messagebox.showinfo(APP_TITLE, "Keine Münze ausgewählt.")
            return
        if not P.is_creative_folder(coin.folder):
            messagebox.showinfo(APP_TITLE, "Für diese Münze ist keine Ordner-Kennung bekannt.")
            return
        if not self.files:
            messagebox.showinfo(APP_TITLE, "Bitte zuerst Dateien zum Übertragen auswählen.")
            return
        if not self.ble_ready or self.busy:
            return
        all_coins = [s for s in self.stories if P.is_creative_folder(s.folder)]
        if not all_coins:
            messagebox.showinfo(APP_TITLE, "Keine Kreativmünze mit Ordner-Kennung vorhanden.")
            return
        files = list(self.files)
        replace = self.replace_var.get()
        dlg = tk.Toplevel(self.root)
        dlg.title("Auf Münze übertragen?")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(True, True)
        frm = tk.Frame(dlg, padx=14, pady=12)
        frm.pack(fill="both", expand=True)
        warn = ("WICHTIG: Münze VOR dem Übertragen von der Box nehmen!\n"
                "Der Transfer darf nur OHNE aufgelegte Münze laufen – sonst startet die Box nach jedem Titel die "
                "Wiedergabe und der Transfer bricht ab / die Box hängt sich auf.\n"
                "Die Box braucht die Münze für den Transfer NICHT – sie wird über ihre Kennung angesprochen. "
                "Münze jetzt von der Box nehmen und erst nach dem Transfer wieder auflegen.\n")
        if self.placed_coin_id and self.placed_coin_id != "00000000":
            warn += f"Aktuell meldet die Box eine aufgelegte Münze ({self.placed_coin_id}) – bitte jetzt von der Box nehmen!\n"
        tk.Label(frm, text=warn, fg="red", font=("Segoe UI", 12, "bold"), justify="left", anchor="w", wraplength=640).pack(fill="x", pady=(0, 8))

        # target coin for the new files – can still be changed right here before starting
        pick_row = tk.Frame(frm)
        pick_row.pack(fill="x", pady=(0, 6))
        tk.Label(pick_row, text="Zielmünze für die neuen Dateien:").pack(side="left")
        pick_var = tk.StringVar()
        pick_cb = ttk.Combobox(pick_row, textvariable=pick_var, state="readonly", width=46)
        pick_cb["values"] = [self._coin_label(s) for s in all_coins]
        cur_idx = next((i for i, s in enumerate(all_coins) if s.coin_id == coin.coin_id), 0)
        pick_cb.current(cur_idx)
        pick_cb.pack(side="left", padx=6)

        msg_var = tk.StringVar()
        def update_msg(_evt=None):
            c = all_coins[pick_cb.current()] if 0 <= pick_cb.current() < len(all_coins) else all_coins[0]
            msg = f"Münze: {c.coin_id}  ({len(c.sections)} Titel vorhanden)\nDateien: {len(files)} MP3\n\n"
            if not c.sections:
                msg += "• Diese Münze hat noch keine Titel. Der Ordner wird beim ersten Übertragen automatisch angelegt.\n"
            if replace:
                msg += "• Die vorhandenen Titel der Münze werden zuerst gelöscht (Registrierung; Dateien bleiben auf der SD-Karte).\n"
            else:
                msg += "• Die neuen Titel werden VOR die vorhandenen Titel einsortiert.\n"
            msg += "\nWährend der Übertragung: Box eingeschaltet lassen, PC im selben WLAN/Netzwerk, Fenster geöffnet lassen."
            msg_var.set(msg)
        pick_cb.bind("<<ComboboxSelected>>", update_msg)
        update_msg()
        tk.Label(frm, textvariable=msg_var, justify="left", anchor="w", wraplength=640).pack(fill="x")
        btns = tk.Frame(frm)
        btns.pack(fill="x", pady=(10, 0))
        def go():
            idx = pick_cb.current()
            chosen = all_coins[idx] if 0 <= idx < len(all_coins) else all_coins[0]
            dlg.destroy()
            if chosen.coin_id != self.selected_coin_id:
                self._select_coin(chosen)
            self.run_transfer(chosen, files, replace)
        tk.Button(btns, text="Abbrechen", command=dlg.destroy, width=14).pack(side="right")
        tk.Button(btns, text="Übertragen", command=go, width=14, font=("Segoe UI", 10, "bold")).pack(side="right", padx=6)

    def _confirm_wipe(self):
        coin = self.selected_story()
        if coin is None or not P.is_creative_folder(coin.folder) or not coin.sections:
            return
        with_files = self.delete_files_var.get()
        if not messagebox.askyesno(APP_TITLE, f"Alle {len(coin.sections)} Titel von {coin.coin_id} löschen?\n"
                                              + ("Dateien + Registrierung (CMD 185 + 197)" if with_files else "nur Registrierung (CMD 197)")):
            return
        self.busy = True
        self._update_buttons()
        def run():
            try:
                self.wipe_coin(coin, with_files)
                self.progress_var.set("Münze geleert ✓")
            except Exception as e:
                self.append_log(f"ABBRUCH: {e}")
                self.progress_var.set(f"Löschen abgebrochen: {e}")
            finally:
                self.ui(self._after_wipe)
        threading.Thread(target=run, daemon=True).start()

    def _after_wipe(self):
        self.busy = False
        self._update_buttons()
        try:
            self.refresh_list_async(silent=True)
        except Exception:
            pass

    # ------------------------------------------------------------------ single track delete
    def confirm_delete_track(self):
        sel = self.selected_section()
        if sel is None:
            messagebox.showinfo(APP_TITLE, "Bitte zuerst in der Titelliste einen Titel auswählen.")
            return
        coin, sec = sel
        if not (self.ble_ready and not self.busy):
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Titel löschen?")
        dlg.transient(self.root)
        dlg.grab_set()
        dlg.resizable(True, True)
        frm = tk.Frame(dlg, padx=14, pady=12)
        frm.pack(fill="both", expand=True)
        if self.placed_coin_id and self.placed_coin_id != "00000000":
            who = f" ({self.placed_coin_id})" if self.placed_coin_id == coin.coin_id or self.placed_coin_id.startswith("C") else ""
            tk.Label(frm, text=f"ACHTUNG: Die Box meldet eine aufgelegte Münze{who}.\n"
                               "Bitte die Münze(n) zuerst von der Box nehmen (sonst kann die Box beim Neuschreiben der Liste hängen / abspielen)!",
                     fg="red", font=("Segoe UI", 11, "bold"), justify="left", anchor="w", wraplength=620).pack(fill="x", pady=(0, 8))
        known = self._display_track_name(sec)
        label = known or short_hash(sec.name, 20)
        head = (f"Titel von {coin.coin_id} löschen?\n\n"
                f"  Position {sec.index}:  {fmt_duration(sec.duration_sec)}  {label}  {sec.date}"
                + (f"  {fmt_size(sec.size)}" if sec.size > 0 else "") + "\n\n"
                "Der Titel wird aus der Münzliste der Box entfernt (CMD 197).\n"
                "Die Münze bleibt der Box zugeordnet und behält ihre übrigen Titel.\n")
        tk.Label(frm, text=head, justify="left", anchor="w", wraplength=620).pack(fill="x")
        del_file_var = tk.BooleanVar(value=False)
        tk.Checkbutton(frm, variable=del_file_var, anchor="w", justify="left", wraplength=610,
                       text="Auch die Datei auf der SD-Karte löschen (CMD 185 – kann bei Firmware 01.02.64 die "
                            "WLAN-Einstellungen der Box zurücksetzen; Standard: aus, Datei bleibt auf der SD-Karte)").pack(fill="x", pady=(8, 0))
        btns = tk.Frame(frm)
        btns.pack(fill="x", pady=(10, 0))
        def go():
            with_file = del_file_var.get()
            dlg.destroy()
            self.run_delete_track(coin, sec, with_file)
        tk.Button(btns, text="Abbrechen", command=dlg.destroy, width=14).pack(side="right")
        tk.Button(btns, text="Titel löschen", command=go, width=14, font=("Segoe UI", 10, "bold")).pack(side="right", padx=6)

    def run_delete_track(self, coin: P.Story, sec: P.Section, delete_file: bool):
        self.busy = True
        self._update_buttons()
        self.progress_var.set(f"Lösche Titel {sec.index} von {coin.coin_id} …")
        def run():
            try:
                self.delete_track(coin, sec, delete_file)
                self.ui(self.progress_var.set, f"Titel {sec.index} von {coin.coin_id} gelöscht ✓")
            except Exception as e:
                self.append_log(f"ABBRUCH: {e}")
                self.ui(self.progress_var.set, f"Löschen abgebrochen: {e}")
            try:
                fresh = self.fetch_stories_blocking(merge_sd=True)
                self.ui(self.apply_stories, fresh)
            except Exception as e:
                self.append_log(f"Münzliste konnte nicht aktualisiert werden: {e}")
            self.busy = False
            self.ui(self._update_buttons)
        threading.Thread(target=run, daemon=True).start()

    def delete_track(self, coin: P.Story, sec: P.Section, delete_file: bool):
        """Delete ONE track: CMD 197 with this chapter's section index (optionally CMD 185 for the SD file first)."""
        self.append_log(f"=== Titel löschen: {coin.coin_id} Position {sec.index} "
                        f"({fmt_duration(sec.duration_sec)}, {short_hash(sec.name, 16)}) ===")
        fresh = self.fetch_stories_blocking(merge_sd=True)
        cur = next((s for s in fresh if s.coin_id == coin.coin_id), None)
        if cur is None or not cur.sections:
            raise IOError(f"{coin.coin_id} hat laut Box keine Titel (mehr).")
        target = next((x for x in cur.sections if x.index == sec.index), None)
        if target is None:
            target = next((x for x in cur.sections if x.name.strip().lower() == sec.name.strip().lower()), None)
        if target is None:
            raise IOError(f"Titel mit Position {sec.index} ist auf der Box nicht (mehr) vorhanden.")
        before = len(cur.sections)
        self.append_log(f"{coin.coin_id}: {before} Titel vorhanden, lösche Position {target.index} "
                        f"({fmt_duration(target.duration_sec)}, {short_hash(target.name, 16)}).")
        if delete_file:
            ids = f"{coin.coin_id}-{target.index}"
            try:
                r = self.ble.delete_files(ids, 12000)
                ok = len(r.content) > 0 and r.content[0] == 1
                num = r.content[1] if len(r.content) > 1 else -1
                self.append_log(f"Box: Datei löschen (CMD 185, id={ids}) → {'OK' if ok else 'Fehlschlag'}, Anzahl {num}")
            except Exception as e:
                self.append_log(f"CMD 185 (Datei löschen): {e} – fahre mit der Registrierung fort.")
            time.sleep(0.9)
        else:
            self.append_log("Datei auf der SD-Karte bleibt erhalten (CMD 185 nicht gesendet).")
        name_key = target.name.strip().lower()
        for attempt in range(1, 3):
            r = self.ble.delete_chapters(coin.coin_id, target.index, 9000)
            self.append_log(f"Position {target.index} löschen (CMD 197, Versuch {attempt}/{2}) → Antwort cmd {r.cmd} [{P.to_hex(r.content)}]")
            time.sleep(1.5)
            now_count = None
            gone = False
            for _v in range(1, 6):
                try:
                    fresh2 = self.fetch_stories_blocking(log_ok=False, merge_sd=True)
                    cur2 = next((s for s in fresh2 if s.coin_id == coin.coin_id), None)
                    now = cur2.sections if cur2 else []
                    now_count = len(now)
                    gone = not any(x.name.strip().lower() == name_key for x in now)
                    break
                except Exception as e:
                    self.append_log(f"  Liste noch nicht abrufbar ({e}) – warte …")
                    time.sleep(3.0)
            if now_count is None:
                raise IOError("CMD 197 gesendet, aber die Münzliste der Box ist gerade nicht abrufbar – "
                              "bitte in 1–2 Minuten „Münzliste aktualisieren“ drücken und prüfen.")
            if gone:
                self.append_log(f"Titel gelöscht: {coin.coin_id} hat jetzt {now_count} Titel (vorher {before}).")
                return
            self.append_log(f"  Liste zeigt weiterhin {now_count} Titel (vorher {before}) – Titel ist noch vorhanden.")
        raise IOError(f"Titel {target.index} konnte nicht gelöscht werden (Liste zeigt weiterhin {now_count} Titel).")

    # ------------------------------------------------------------------ move track in playlist (CMD 186)
    def move_track(self, delta: int):
        sel = self.selected_section()
        if sel is None or not (self.ble_ready and not self.busy):
            return
        coin, sec = sel
        try:
            pos = next(i for i, x in enumerate(coin.sections) if x.index == sec.index and x.name == sec.name)
        except StopIteration:
            return
        new_pos = pos + delta
        if new_pos < 0 or new_pos >= len(coin.sections):
            return
        self.busy = True
        self._update_buttons()
        self.progress_var.set(f"Verschiebe Titel {sec.index} ({'hoch' if delta < 0 else 'runter'}) …")
        def run():
            try:
                self.move_track_worker(coin, sec, delta)
                self.ui(self.progress_var.set, "Titel verschoben ✓")
            except Exception as e:
                self.append_log(f"ABBRUCH: {e}")
                self.ui(self.progress_var.set, f"Verschieben abgebrochen: {e}")
            try:
                fresh = self.fetch_stories_blocking(merge_sd=True)
                self.ui(self.apply_stories, fresh)
            except Exception as e:
                self.append_log(f"Münzliste konnte nicht aktualisiert werden: {e}")
            self.busy = False
            self.ui(self._update_buttons)
        threading.Thread(target=run, daemon=True).start()

    def move_track_worker(self, coin: P.Story, sec: P.Section, delta: int):
        self.append_log(f"=== Titel verschieben: {coin.coin_id} Position {sec.index} ({'hoch' if delta < 0 else 'runter'}) ===")
        fresh = self.fetch_stories_blocking(merge_sd=True)
        cur = next((s for s in fresh if s.coin_id == coin.coin_id), None)
        if cur is None or len(cur.sections) < 2:
            raise IOError(f"{coin.coin_id} hat laut Box zu wenige Titel.")
        try:
            pos = next(i for i, x in enumerate(cur.sections) if x.name.strip().lower() == sec.name.strip().lower())
        except StopIteration:
            raise IOError(f"Titel {short_hash(sec.name, 12)} ist auf der Box nicht (mehr) vorhanden.")
        new_pos = pos + delta
        if new_pos < 0 or new_pos >= len(cur.sections):
            raise IOError("Titel ist bereits am Anfang/Ende der Liste.")
        cur_sec = cur.sections[pos]
        nb = cur.sections[new_pos]
        expected = [x.name.strip().lower() for x in cur.sections]
        expected[pos], expected[new_pos] = expected[new_pos], expected[pos]
        r = self.ble.change_section_sequence(coin.folder, cur_sec.index, nb.index, 9000)
        ok = len(r.content) > 0 and r.content[0] == 1
        self.append_log(f"CMD 186: Position {cur_sec.index} → {nb.index} → Antwort cmd {r.cmd} [{P.to_hex(r.content)}]")
        if not ok:
            raise IOError("Die Box hat das Verschieben abgelehnt (Antwort 0).")
        time.sleep(1.5)
        for _v in range(6):
            try:
                fresh2 = self.fetch_stories_blocking(log_ok=False, merge_sd=True)
                cur2 = next((s for s in fresh2 if s.coin_id == coin.coin_id), None)
                now = [x.name.strip().lower() for x in (cur2.sections if cur2 else [])]
                if now == expected:
                    self.append_log(f"Titel verschoben: {coin.coin_id} – neue Reihenfolge bestätigt "
                                    f"({fmt_duration(cur_sec.duration_sec)} jetzt Position {nb.index}).")
                    return
                if now:
                    break
            except Exception:
                pass
            time.sleep(3.0)
        raise IOError("CMD 186 wurde beantwortet, aber die neue Reihenfolge ist noch nicht in der Münzliste sichtbar – "
                      "bitte in 1–2 Minuten „Münzliste aktualisieren“ drücken.")

    # ------------------------------------------------------------------ wipe / SD list
    def wipe_coin(self, coin: P.Story, delete_files_too: bool):
        fresh = self.fetch_stories_blocking(merge_sd=True)
        cur = next((s for s in fresh if s.coin_id == coin.coin_id), None)
        sections = cur.sections if cur else []
        if not sections:
            self.append_log("Münze hat laut Box derzeit 0 Titel – nichts zu löschen.")
            return
        self.append_log(f"{coin.coin_id}: {len(sections)} Titel auf der Box.")
        if delete_files_too:
            ids = "".join(f"{coin.coin_id}-{sec.index}" for sec in sections)
            try:
                r = self.ble.delete_files(ids, 12000)
                self.append_log(f"Box: Dateien löschen (CMD 185, ids={ids}) → {P.to_hex(r.content)}")
            except Exception as e:
                self.append_log(f"CMD 185 (Dateien löschen): {e}")
            time.sleep(0.9)
        last_count = len(sections)
        no_progress = 0
        deletes = 0
        for rnd in range(1, len(sections) + 9):
            fresh = self.fetch_stories_blocking(merge_sd=True)
            cur = next((s for s in fresh if s.coin_id == coin.coin_id), None)
            count = len(cur.sections) if cur else 0
            if count == 0:
                self.append_log("Münze ist jetzt leer (0 Titel) – Registrierung entfernt.")
                return
            if deletes > 0:
                if count >= last_count:
                    no_progress += 1
                    if no_progress >= 2:
                        raise IOError(f"Box verweigert das Löschen (Liste bleibt bei {count} Titeln)")
                else:
                    no_progress = 0
            last_count = count
            r = self.ble.delete_chapters(coin.coin_id, 1, 9000)
            self.append_log(f"Position 1 löschen (CMD 197, {count} Titel vorhanden) → Antwort cmd {r.cmd} [{P.to_hex(r.content)}]")
            deletes += 1
            time.sleep(1.5)

    def sd_list_async(self):
        if self.busy or not self.ble_ready:
            return
        self.busy = True
        self._update_buttons()
        def run():
            try:
                r = self.ble.get_file_list(9000)
                total, used, stories = P.parse_file_list(r.content)
                self.append_log(f"=== SD-Karte der Box (CMD 171 → cmd {r.cmd}, {len(r.content)} B) ===")
                self.append_log(f"Speicher: belegt {used} / gesamt {total} (Rohwerte der Box); {len(stories)} Ordner")
                for i, s in enumerate(stories, 1):
                    creative = s.coin_id.startswith("C")
                    folder = s.folder if s.folder else "-"
                    self.append_log(f"{i}. {'📁' if creative else '📦'} {s.coin_id}  <{folder[:48]}>  – {len(s.sections)} Datei(en)"
                                    + ("" if creative else " (vorinstalliert)"))
                    for sec in s.sections:
                        self.append_log(f"     {sec.index}. {fmt_duration(sec.duration_sec)}  {sec.name[:40]}  {fmt_size(sec.size) if sec.size >= 0 else '?'}  {sec.date}")
            except Exception as e:
                self.append_log(f"SD-Karten-Liste konnte nicht geladen werden: {e}")
            finally:
                self.busy = False
                self.ui(self._update_buttons)
        threading.Thread(target=run, daemon=True).start()

    # ------------------------------------------------------------------ transfer engine
    def _apply_progress(self, value: int):
        v = max(0, min(1000, int(value)))
        try:
            self.progress.configure(value=v)
            self.percent_var.set(f"{(v + 5) // 10} %")
        except Exception:
            pass

    def run_transfer(self, coin: P.Story, files: list[dict], replace: bool):
        self.busy = True
        self.cancel_requested = False
        self._update_buttons()
        self._apply_progress(0)
        def run():
            ok = False
            err = None
            try:
                if replace:
                    self.append_log(f"=== Vorhandene Titel von {coin.coin_id} löschen ===")
                    self.wipe_coin(coin, False)
                self.push_files(coin, files)
                ok = True
            except Exception as e:
                err = str(e)
                self.append_log(f"ABBRUCH: {err}")
                traceback.print_exc()
            try:
                fresh = self.fetch_stories_blocking(merge_sd=True)
                self.ui(self.apply_stories, fresh)
                self.ui(self.progress_var.set, "Fertig ✓  Alle Titel wurden von der Box bestätigt." if ok else f"Abgebrochen: {err}")
                if ok:
                    self.ui(self._apply_progress, 1000)
            except Exception as e:
                self.append_log(f"Münzliste konnte nicht aktualisiert werden: {e}")
            self.busy = False
            self.ui(self._update_buttons)
        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def _progress(self, permille: int | None, text: str | None = None):
        if text is not None:
            self.ui(self.progress_var.set, text)
        if permille is not None and permille >= 0:
            self.ui(self._apply_progress, max(0, min(1000, permille)))

    def announce_and_get_ip(self, announce: bytes, name: str) -> str:
        last = None
        for attempt in range(1, 4):
            if not self.ble.wait_ready(90):
                raise IOError("Bluetooth-Verbindung zur Box nicht verfügbar")
            self._progress(None, f"  {name}: kündige Titel an (CMD 189) …")
            try:
                ack = self.ble.send_announce(announce, 3000)
                self.append_log(f"  Ankündigung (CMD 189) bestätigt: {P.to_hex(ack.content)}")
            except Exception as e:
                self.append_log(f"  Ankündigung (CMD 189): keine Bestätigung ({e}) – frage trotzdem IP ab.")
            time.sleep(0.5)
            for _k in range(4):
                try:
                    r = self.ble.request_ip(4000)
                    ip = r.content.decode("ascii", errors="replace").strip()
                    if tcp_pusher.is_valid_box_ip(ip):
                        return ip
                    last = IOError(f"ungültige IP-Antwort '{ip}'")
                except Exception as e:
                    last = e
                    time.sleep(0.5)
            self.append_log(f"  Keine IP-Antwort (Versuch {attempt}/3) – wiederhole Ankündigung.")
            time.sleep(0.8)
        raise IOError(f"Box meldet keine IP-Adresse: {last}")

    def _pause_with_wifi_check(self, total_ms: int):
        end = time.time() + total_ms / 1000.0
        last = self.ble.box_wifi_state
        while time.time() < end:
            time.sleep(min(0.4, max(0.05, end - time.time())))
            if end - time.time() > 1.2:
                try:
                    self.ble.query_wifi_state(1800)
                except Exception:
                    pass
                ws = self.ble.box_wifi_state
                if ws != last:
                    self.append_log("  Box-WLAN: " + P.wifi_state_text(ws) +
                                    (" – versuche es weiter." if ws == 0 else " – warte, bis die Box wieder im WLAN ist …"))
                    last = ws

    def wait_for_box_to_finish(self, coin_id: str):
        """After FINISH: wait for the box's cmd 22/192 push for this coin (min 2.5 s, max 9 s) + 0.7 s settle.
        With no coin on the box there is no push at all, so this waits the full ~9.7 s."""
        seq = self.ble.story_push_seq
        start = time.time()
        pushed = False
        while True:
            el = time.time() - start
            if el >= 9.0:
                break
            pushed = self.ble.story_push_seq > seq and self.ble.last_story_push_coin == coin_id
            if el >= 2.5 and pushed:
                break
            time.sleep(0.2)
        time.sleep(0.7)
        el = time.time() - start
        self.append_log(f"  Registrierung abgewartet ({el:.1f} s" + (", Box-Update empfangen" if pushed else ", kein Update-Push") + ").")

    def push_files(self, coin: P.Story, files: list[dict]):
        order = sorted(files, key=lambda f: f["name"].lower(), reverse=True)   # reverse alphabetical: box prepends at index 1
        total = len(order)
        date = datetime.now().strftime("%Y%m%d")
        model = self.cfg.get("device_name") or "Windows-PC"
        self.append_log(f"=== Übertragung: {total} Titel auf {coin.coin_id} (Ordner {short_hash(coin.folder)}) ===")

        already_on_box = set()
        try:
            fresh = self.fetch_stories_blocking(merge_sd=True)
            for s in fresh:
                if s.coin_id == coin.coin_id:
                    for sec in s.sections:
                        already_on_box.add(sec.name.strip().lower())
        except Exception as e:
            self.append_log(f"Münzliste vor der Übertragung nicht abrufbar ({e}).")
            raise IOError("Münzliste vor der Übertragung nicht abrufbar – die Box ist vermutlich noch mit dem Schreiben "
                          "beschäftigt. Bitte 1–2 Minuten warten und erneut starten.")
        if already_on_box:
            self.append_log(f"Auf {coin.coin_id} sind bereits {len(already_on_box)} Titel registriert – diese werden übersprungen.")
        self.append_log(f"Titel werden einzeln übertragen (max. {tcp_pusher.MAX_BYTES_PER_SEC // 1024} KB/s, ~10 s Pause nach jedem Titel).")
        skipped = 0
        done = 0
        for i, it in enumerate(order):
            track_no = i + 1
            self._progress(int(i * 1000.0 / total), f"({track_no}/{total}) {it['rel']} – lese Datei …")
            if it["size"] > MAX_MP3_BYTES:
                raise IOError(f"{it['name']}: Datei zu groß ({fmt_size(it['size'])}, max. {fmt_size(MAX_MP3_BYTES)})")
            with open(it["path"], "rb") as f:
                mp3 = f.read()
            if not mp3:
                raise IOError(f"{it['name']}: Datei ist leer")
            dur = P.mp3_duration_seconds(mp3)
            section = P.to_hex(P.sha256(mp3))
            nk = (section + ".chpt").lower()
            if self.track_names.get(nk) != it["rel"]:
                self.track_names[nk] = it["rel"]
                self._save_track_names()
            if nk in already_on_box:
                skipped += 1
                done += 1
                self.append_log(f"  ↷ {it['rel']} ist bereits auf der Box ({short_hash(section)}) – übersprungen.")
                self._progress(int(done * 1000.0 / total), f"({track_no}/{total}) {it['rel']} – bereits auf der Box ✓")
                continue
            key_hex = self.ble_key_hex
            iv_hex = self.ble_iv_hex
            chpt = P.encrypt_chpt(mp3, key_hex, iv_hex)
            self.append_log(f"▸ {it['rel']}  ({fmt_duration(dur)} = {dur} s, {fmt_size(len(mp3))} MP3 → {fmt_size(len(chpt))} .chpt, Kennung {section[:16]}…)")
            announce = P.build_announce(date, dur, 1, len(chpt), section, coin.folder, coin.coin_id)
            t0 = time.time()
            key_checked = False
            state = {"sent": 0}
            slow_warned = False
            res = None
            last_err = None
            retried_after_break = False
            deadline = t0 + 15 * 60
            round_no = 0
            while res is None:
                round_no += 1
                if round_no > 90 or time.time() > deadline:
                    raise last_err or IOError("Box hat die Verbindung zu lange nicht angenommen – bitte erneut starten (bereits übertragene Titel werden übersprungen).")
                ip = self.announce_and_get_ip(announce, it["rel"])
                self.append_log(f"  Box-IP: {ip}" + (f"  (Ankündigung {round_no})" if round_no > 1 else ""))
                if not key_checked:
                    key_checked = True
                    try:
                        kr = self.ble.request_file_key(4000)
                        kc = kr.content
                        if len(kc) >= 48:
                            k = kc[:32].decode("ascii", errors="replace")
                            iv = kc[32:48].decode("ascii", errors="replace")
                            if len(k) == 32 and all(c in "0123456789abcdefABCDEF" for c in k) and len(iv) == 16 and all(c in "0123456789abcdefABCDEF" for c in iv):
                                if k != key_hex or iv != iv_hex:
                                    self.append_log("  Box liefert einen anderen Dateischlüssel – verschlüssele neu.")
                                    key_hex, iv_hex = k, iv
                                    chpt = P.encrypt_chpt(mp3, key_hex, iv_hex)
                                    announce = P.build_announce(date, dur, 1, len(chpt), section, coin.folder, coin.coin_id)
                                self.ble_key_hex, self.ble_iv_hex = k, iv
                            else:
                                self.append_log("  Dateischlüssel-Antwort unerwartet – nutze bisherigen Schlüssel.")
                    except Exception as e:
                        self.append_log(f"  Dateischlüssel-Abfrage (CMD 176): {e} – nutze bekannten Schlüssel.")
                self._progress(int(i * 1000.0 / total), f"({track_no}/{total}) {it['rel']} – verbinde mit {ip} ({fmt_size(len(chpt))}) …")
                window_start = time.time()
                wait_ms = [0, 700, 1100, 1500, 1800, 2200, 2600, 3000]
                stream_broken = False
                state["sent"] = 0
                last_progress_ui = 0.0
                def prog(sent, ln):
                    nonlocal slow_warned, last_progress_ui
                    state["sent"] = sent
                    now = time.time()
                    if now - last_progress_ui > 0.2 or sent >= ln:
                        last_progress_ui = now
                        frac = 0 if ln <= 0 else sent / ln
                        self._progress(int((i + frac) * 1000.0 / total))
                    el = now - t0
                    if el > 20 and sent > 0 and not slow_warned:
                        kbps = sent / 1024.0 / el
                        if kbps < 30:
                            slow_warned = True
                            self.append_log(f"  ⚠ Sehr langsame Übertragung ({kbps:.1f} KB/s) – das WLAN der Box ist vermutlich schwach.")
                for k in range(len(wait_ms)):
                    if wait_ms[k] > 0:
                        time.sleep(wait_ms[k] / 1000.0)
                    try:
                        res = tcp_pusher.push(ip, chpt, section + ".chpt", coin.folder, model, prog, lambda: self.cancel_requested)
                    except tcp_pusher.ConnectFailed as ce:
                        last_err = ce
                        if k == 0 or k == len(wait_ms) - 1:
                            el = time.time() - window_start
                            self.append_log(f"  TCP-Verbindung noch nicht angenommen ({el:.1f} s nach Ankündigung) – versuche weiter …")
                    except tcp_pusher.DeviceReply:
                        raise
                    except Exception as e:
                        last_err = e
                        stream_broken = True
                        el = time.time() - window_start
                        self.append_log(f"  ✗ Übertragung abgebrochen nach {fmt_size(state['sent'])} von {fmt_size(len(chpt))} ({el:.1f} s): {e}")
                        try:
                            self.ble.query_wifi_state(2500)
                            ws = self.ble.box_wifi_state
                            if ws >= 0 and ws != 0:
                                self.append_log(f"  Box meldet WLAN-Status: {P.wifi_state_text(ws)} – die Box hat ihr WLAN verloren. Warte auf die Wiederverbindung …")
                        except Exception:
                            pass
                        break
                    if res is not None:
                        break
                if res is not None:
                    break
                if stream_broken and retried_after_break:
                    raise IOError("Die Box nimmt keine Übertragung mehr an – ihr Datei-Empfang hängt fest (laut Status ist die Box aber im WLAN). Bitte die Box kurz vom Strom trennen (Netzteil ziehen), kurz warten, neu starten und dann erneut übertragen.")
                if stream_broken:
                    p = min(3000 * round_no, 9000)
                    self.append_log(f"  Warte {p // 1000} s und versuche den Titel erneut (Ankündigung {round_no + 1}) …")
                    self._pause_with_wifi_check(p)
                    retried_after_break = True
                elif retried_after_break:
                    raise IOError("Die Box nimmt keine Übertragung mehr an – ihr Datei-Empfang hängt fest. Bitte die Box kurz vom Strom trennen, kurz warten, neu starten und dann erneut übertragen.")
                else:
                    if round_no >= 3:
                        try:
                            self.ble.query_wifi_state(2500)
                        except Exception:
                            pass
                        if self.ble.box_wifi_state == 0:
                            try:
                                r = self.ble.get_story_list(4000)
                                self.append_log("  Box antwortet auf die Münzliste (nur mit Schreiben beschäftigt) – warte weiter …")
                            except Exception:
                                self.append_log("  Box ist per Bluetooth erreichbar, nimmt aber noch kein TCP an (beschäftigt) – warte weiter …")
                    p = min(2000 * round_no, 8000)
                    el = time.time() - window_start
                    self.append_log(f"  Box hat die TCP-Verbindung {el:.1f} s lang nicht angenommen – warte {p // 1000} s, dann Ankündigung {round_no + 1}.")
                    self._pause_with_wifi_check(p)
            secs = max(1, int(time.time() - t0))
            self.append_log(f"  ✓ {res['kind']} – {res['detail']} (in {secs} s)")
            self.wait_for_box_to_finish(coin.coin_id)
            done += 1
            self._progress(int(done * 1000.0 / total), f"({track_no}/{total}) {it['rel']} – fertig ✓")
        self.append_log(f"Fertig: {total} Titel auf {coin.coin_id} ({total - skipped} neu übertragen, {skipped} bereits vorhanden).")

    # ------------------------------------------------------------------ misc UI
    def _save_log_as(self):
        path = filedialog.asksaveasfilename(title="Protokoll speichern", defaultextension=".txt",
                                            initialfile=f"CoinTunesPC-Log-{datetime.now():%Y%m%d-%H%M%S}.txt",
                                            filetypes=[("Textdatei", "*.txt")])
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write("CoinTunes PC Protokoll\n")
                f.write("\n".join(self._log_lines))
                f.write("\n")
            messagebox.showinfo(APP_TITLE, f"Protokoll gespeichert:\n{path}")
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"Speichern fehlgeschlagen: {e}")

    def _on_close(self):
        try:
            self._save_cfg()
            self.ble.shutdown()
        except Exception:
            pass
        self.root.destroy()


def main():
    # BLE defaults needed by the transfer engine (populated from CMD 16 on first title)
    root = tk.Tk()
    app = CoinTunesApp(root)
    app.ble_key_hex = P.DEFAULT_CHPT_KEY
    app.ble_iv_hex = P.DEFAULT_CHPT_IV
    root.mainloop()


if __name__ == "__main__":
    main()
