"""The Leveler window: a compact, dark tkinter front end for measuring loudness,
on MP3Gain's scale or in LUFS, and changing it: losslessly where the format
allows, otherwise by re-encoding only the sound, when allowed."""

from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import sys
import threading
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from tkinter import filedialog, font, messagebox, ttk

from leveler import __version__, engine
from leveler.engine import Info, Measurement, Result, Target
from leveler.loudmap import LoudnessMap, Point
from leveler.paths import DATA_DIR, ICON, SETTINGS_FILE

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    BaseTk = TkinterDnD.Tk
except Exception:  # drag and drop is a nicety; everything else works without it
    DND_FILES, BaseTk = None, tk.Tk

BG, PANEL, FIELD, HOVER = "#1e1f22", "#2b2d31", "#383a40", "#4e5058"
FG, MUTED, ACCENT = "#e6e6e6", "#9a9ca3", "#5865f2"
GOOD, WARN, BAD = "#3ba55d", "#faa61a", "#ed4245"
BAND = "#24382b"                        # the loudness map's on-target band

LOG_LIMIT = 3000

MODES = {
    "music": {"label": "Music", "exts": engine.MUSIC_EXTS, "scale": "mp3gain", "reencode": False},
    "video": {"label": "Video", "exts": engine.VIDEO_EXTS, "scale": "lufs", "reencode": True},
}
SCALES = {  # label, default target, spinbox range, allowed range, unit
    "mp3gain": {"label": "dB (MP3Gain)", "volume": engine.REFERENCE, "spin": (75, 105),
                "limits": (60, 120), "unit": "dB"},
    "lufs": {"label": "LUFS", "volume": engine.LUFS_REFERENCE, "spin": (-40, -5),
             "limits": (-60, 0), "unit": "LUFS"},
}
OUTPUT_FOLDER_NAME = "Normalized"

COLUMNS = (  # id, heading, width, anchor
    ("name", "Name", 300, "w"),
    ("folder", "Folder", 150, "w"),
    ("audio", "Audio", 120, "w"),
    ("volume", "Volume", 70, "e"),
    ("will_be", "Will be", 70, "e"),
    ("clipping", "Clipping", 65, "center"),
    ("gain", "Track gain", 80, "e"),
    ("clip_track", "Clip (track)", 80, "center"),
    ("status", "Status", 240, "w"),
)


@dataclass(eq=False)
class Item:
    path: Path
    root: Path                          # the folder it was added from
    base: Path | None = None            # saving to one folder, its path there is relative to this
    info: Info | None = None
    measured: list[Measurement] | None = None
    state: str = "new"                  # new, busy, measured, done, skipped, error
    status: str = ""
    result: Result | None = None
    progress: float = 0.0
    output: Path | None = None
    iid: str = field(default="", repr=False)


# --- Small helpers, shared with Downers -------------------------------------------

class Tooltip:
    """A short explanation that appears when the pointer rests on a widget."""

    def __init__(self, widget: tk.Misc, text: str):
        self.widget, self.text, self.tip, self.pending = widget, text, None, None
        widget.bind("<Enter>", self._schedule, add=True)
        widget.bind("<Leave>", self._hide, add=True)
        widget.bind("<ButtonPress>", self._hide, add=True)

    def _schedule(self, _):
        self.pending = self.widget.after(500, self._show)

    def _show(self):
        x = self.widget.winfo_rootx()
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget, bg=HOVER)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f"+{x}+{y}")
        tk.Label(self.tip, text=self.text, bg="#111214", fg=FG, justify="left",
                 wraplength=340, padx=8, pady=5, font=("Segoe UI", 9)
                 ).pack(padx=1, pady=1)

    def _hide(self, _=None):
        if self.pending:
            self.widget.after_cancel(self.pending)
            self.pending = None
        if self.tip:
            self.tip.destroy()
            self.tip = None


class CellTooltip:
    """Shows a list cell's whole text when the pointer rests on it and the column is
    too narrow to show it all."""

    def __init__(self, tree: ttk.Treeview, cell_font: font.Font):
        self.tree, self.font = tree, cell_font
        self.cell, self.tip, self.pending = None, None, None
        tree.bind("<Motion>", self._move, add=True)
        tree.bind("<Leave>", self._hide, add=True)
        tree.bind("<ButtonPress>", self._hide, add=True)
        tree.bind("<MouseWheel>", self._hide, add=True)

    def _move(self, event):
        row, col = self.tree.identify_row(event.y), self.tree.identify_column(event.x)
        cell = (row, col) if row and col else None  # no row over the headings
        if cell == self.cell:
            return
        self._hide()
        self.cell = cell
        if cell:
            self.pending = self.tree.after(400, self._show, event.x_root, event.y_root)

    def _show(self, x, y):
        self.pending = None
        row, col = self.cell
        index = int(col[1:]) - 1
        values = self.tree.item(row, "values")
        if index >= len(values):
            return
        text = str(values[index])
        width = self.tree.column(col, "width")
        if not text or self.font.measure(text) + 12 <= width:
            return  # all of it is showing already
        self.tip = tk.Toplevel(self.tree, bg=HOVER)
        self.tip.wm_overrideredirect(True)
        self.tip.withdraw()
        self.tip.attributes("-topmost", True)
        tk.Label(self.tip, text=text, bg="#111214", fg=FG, justify="left",
                 wraplength=max(320, int(self.font.measure("0") * 70)), padx=8, pady=5,
                 font=self.font).pack(padx=1, pady=1)
        # Keep it inside the window, and above the pointer near the bottom of the screen
        self.tip.update_idletasks()
        w, h = self.tip.winfo_reqwidth(), self.tip.winfo_reqheight()
        window = self.tree.winfo_toplevel()
        right = window.winfo_rootx() + window.winfo_width()
        left = max(window.winfo_rootx(), min(x + 12, right - w))
        top = y + 18
        if top + h > self.tree.winfo_screenheight() + self.tree.winfo_vrooty():
            top = y - h - 8
        self.tip.wm_geometry(f"+{left}+{top}")
        self.tip.deiconify()

    def _hide(self, _=None):
        if self.pending:
            self.tree.after_cancel(self.pending)
            self.pending = None
        if self.tip:
            self.tip.destroy()
            self.tip = None
        self.cell = None


def tip(widget, text):
    Tooltip(widget, text)
    return widget


def dark_title_bar(window: tk.Misc) -> None:
    """Ask Windows 10/11 for a dark title bar. Harmless anywhere else."""
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        on = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE, and its pre-20H1 number
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(on), 4) == 0:
                break
        flags = 0x27  # SWP_NOSIZE | NOMOVE | NOZORDER | FRAMECHANGED | NOACTIVATE
        ctypes.windll.user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, flags)
    except Exception:
        pass


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def on_screen(geometry: str) -> bool:
    """Is a saved "WxH+X+Y" still on a connected monitor?"""
    m = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", geometry or "")
    if not m:
        return False
    x, y = int(m[3]), int(m[4])
    try:
        metric = ctypes.windll.user32.GetSystemMetrics
        left, top, width, height = (metric(i) for i in (76, 77, 78, 79))
    except Exception:
        return True
    return left <= x + 100 < left + width and top <= y < top + height - 40


def show_in_folder(path: Path) -> None:
    """Open the file's folder in Explorer with the file selected, through the Windows
    shell rather than by starting explorer.exe."""
    shell = ctypes.windll.shell32
    shell.ILCreateFromPathW.restype = ctypes.c_void_p
    item = shell.ILCreateFromPathW(str(path))
    if not item:
        raise OSError("not found")
    try:
        ctypes.windll.ole32.CoInitialize(None)
        if shell.SHOpenFolderAndSelectItems(ctypes.c_void_p(item), 0, None, 0) != 0:
            raise OSError("Explorer didn't open it")
    finally:
        shell.ILFree(ctypes.c_void_p(item))


def fmt(value: float | None, sign: bool = False) -> str:
    if value is None:
        return ""
    if value != value or value in (float("inf"), float("-inf")):
        return "silent"
    if abs(value) < 0.005:
        value = 0.0  # never "-0.00"
    return f"{value:+.2f}" if sign else f"{value:.1f}"


# --- The window -------------------------------------------------------------------

class App(BaseTk):
    def __init__(self):
        super().__init__()
        self.title("Leveler")
        self.configure(bg=BG)
        self.minsize(820, 420)
        if ICON.exists():
            try:
                self.iconbitmap(default=str(ICON))
            except tk.TclError:
                pass

        self.settings = self._load_settings()
        self.items: dict[str, Item] = {}
        self.known: set[str] = set()        # normalized paths already listed
        self.events: queue.Queue = queue.Queue()
        self.cancel = threading.Event()
        self.running: list[Item] = []
        self.action = ""
        self.batch_size = 0
        self.run_output = ""
        self.run_target = Target()
        self.log_lines: list[tuple[str, str]] = []
        self.log_window = None
        self.log_errors_only = tk.BooleanVar(value=False)
        self.sort_by = ("", False)
        self.analyze_when_added = False   # set by open_paths
        self.map_pending = False

        self._style()
        self._build()
        self._sync_mode(initial=True)
        geometry = self.settings.get("geometry", "")
        scale = self.ui_font.measure("0") / 7
        self.geometry(geometry if on_screen(geometry)
                      else f"{int(1200 * scale)}x{int(620 * scale)}")
        # Once the window is really on screen, or Windows may ignore the request
        self.bind("<Map>", lambda e: e.widget is self and dark_title_bar(self), add=True)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._pump)

    # --- Settings ---

    def _load_settings(self) -> dict:
        defaults = {
            "mode": "music",
            "targets": {},
            "scales": {k: v["scale"] for k, v in MODES.items()},
            "reencode": {k: v["reencode"] for k, v in MODES.items()},
            "prevent_clipping": True,
            "output": "beside",
            "output_dir": "",
            "jobs": max(1, min(4, (os.cpu_count() or 2) // 2)),
            "geometry": "",
            "last_dir": "",
        }
        try:
            saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = {}
        defaults.update({k: v for k, v in saved.items() if k in defaults})
        # Per mode: a target for each scale, which scale, and whether to re-encode
        targets = defaults["targets"] if isinstance(defaults["targets"], dict) else {}
        defaults["targets"] = {}
        for mode in MODES:
            old = targets.get(mode)
            if isinstance(old, (int, float)):   # from before there were scales
                old = {"mp3gain": old}
            old = old if isinstance(old, dict) else {}
            defaults["targets"][mode] = {
                scale: old[scale] if isinstance(old.get(scale), (int, float)) else v["volume"]
                for scale, v in SCALES.items()}
        for key, field_, valid in (("scales", "scale", lambda v: v in SCALES),
                                   ("reencode", "reencode", lambda v: isinstance(v, bool))):
            saved_values = defaults[key] if isinstance(defaults[key], dict) else {}
            defaults[key] = {mode: saved_values[mode] if valid(saved_values.get(mode))
                             else MODES[mode][field_] for mode in MODES}
        return defaults

    def _save(self):
        self._store_target()
        s = self.settings
        s["prevent_clipping"] = self.clip_var.get()
        s["output"] = self.output_var.get()
        s["output_dir"] = self.output_dir_var.get()
        s["jobs"] = int(self._number(self.jobs_var, 4, 1, 32))
        if self.state() == "normal":
            s["geometry"] = self.geometry()
        try:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            write_json(SETTINGS_FILE, s)
        except OSError:
            pass

    def _store_target(self):
        mode, scale = self.settings["mode"], self._scale()
        self.settings["targets"][mode][scale] = self._target_number(scale)
        self.settings["scales"][mode] = scale
        self.settings["reencode"][mode] = self.reencode_var.get()

    def _scale(self) -> str:
        label = self.scale_var.get()
        return next((k for k, v in SCALES.items() if v["label"] == label), "mp3gain")

    def _target_number(self, scale: str) -> float:
        low, high = SCALES[scale]["limits"]
        return self._number(self.volume_var, SCALES[scale]["volume"], low, high)

    def unit(self) -> str:
        return SCALES[self._scale()]["unit"]

    @staticmethod
    def _number(var: tk.Variable, default: float, low: float, high: float) -> float:
        try:
            return max(low, min(high, float(var.get())))
        except (tk.TclError, ValueError):
            return default

    def target(self) -> Target:
        scale = self._scale()
        return Target(volume=self._target_number(scale), prevent_clipping=self.clip_var.get(),
                      scale=scale, reencode=self.reencode_var.get())

    # --- Building ---

    def _style(self):
        st = ttk.Style(self)
        st.theme_use("clam")
        st.configure(".", background=BG, foreground=FG, fieldbackground=FIELD,
                     bordercolor=FIELD, lightcolor=FIELD, darkcolor=FIELD,
                     troughcolor=PANEL, arrowcolor=FG, selectbackground=ACCENT,
                     selectforeground="white", insertcolor=FG, font=("Segoe UI", 9))
        st.map(".", foreground=[("disabled", "#62646b")])
        st.configure("TButton", background=FIELD, padding=(8, 2), borderwidth=0, width=-4)
        st.map("TButton", background=[("pressed", ACCENT), ("active", HOVER)])
        st.configure("Accent.TButton", background=ACCENT, foreground="white")
        st.map("Accent.TButton", background=[("active", "#4752c4"), ("disabled", FIELD)])
        st.configure("Muted.TLabel", foreground=MUTED)
        st.configure("Bar.TFrame", background=PANEL)
        st.configure("Bar.TLabel", background=PANEL, foreground=MUTED)
        st.configure("BarStrong.TLabel", background=PANEL, foreground=FG)
        st.configure("Placeholder.TLabel", background=PANEL, foreground=MUTED,
                     font=("Segoe UI", 10))
        st.configure("Section.TLabel", foreground=FG, font=("Segoe UI", 9, "bold"))
        st.configure("TSeparator", background=HOVER)
        for w in ("TCheckbutton", "TRadiobutton"):
            st.configure(w, background=BG, indicatorbackground=FIELD,
                         indicatorforeground="white", indicatormargin=(0, 0, 4, 0))
            st.map(w, background=[("active", BG)],
                   indicatorbackground=[("selected", ACCENT), ("disabled", PANEL)])
        st.configure("Bar.TCheckbutton", background=PANEL)
        st.map("Bar.TCheckbutton", background=[("active", PANEL)])
        st.configure("Mode.TRadiobutton", background=PANEL, font=("Segoe UI", 10, "bold"))
        st.map("Mode.TRadiobutton", background=[("active", PANEL)],
               foreground=[("selected", "white"), ("!selected", MUTED)])
        st.configure("TCombobox", padding=(4, 1), arrowsize=12)
        st.map("TCombobox", fieldbackground=[("readonly", FIELD)],
               foreground=[("readonly", FG)], background=[("active", HOVER)],
               selectbackground=[("readonly", FIELD)], selectforeground=[("readonly", FG)])
        self.option_add("*TCombobox*Listbox.background", PANEL)
        self.option_add("*TCombobox*Listbox.foreground", FG)
        self.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "white")
        st.configure("TEntry", padding=(4, 2))
        st.configure("TSpinbox", arrowsize=10, padding=(4, 1))
        st.configure("Horizontal.TProgressbar", background=ACCENT, troughcolor=FIELD,
                     bordercolor=FIELD, lightcolor=ACCENT, darkcolor=ACCENT)
        self.ui_font = font.Font(family="Segoe UI", size=9)
        st.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                     rowheight=self.ui_font.metrics("linespace") + 6, borderwidth=0)
        st.map("Treeview", background=[("selected", ACCENT)],
               foreground=[("selected", "white")])
        st.configure("Treeview.Heading", background=FIELD, foreground=MUTED,
                     relief="flat", padding=(4, 2))
        st.map("Treeview.Heading", background=[("active", HOVER)])
        for orient in ("Vertical", "Horizontal"):
            st.configure(f"{orient}.TScrollbar", background=FIELD, troughcolor=PANEL,
                         bordercolor=PANEL, lightcolor=FIELD, darkcolor=FIELD,
                         arrowcolor=MUTED, gripcount=0, arrowsize=12)
            st.map(f"{orient}.TScrollbar", background=[("active", HOVER)])
        self.option_add("*Menu.background", PANEL)
        self.option_add("*Menu.foreground", FG)
        self.option_add("*Menu.activeBackground", ACCENT)
        self.option_add("*Menu.relief", "flat")

    def _build(self):
        s = self.settings

        # Top bar: mode and target
        top = ttk.Frame(self, style="Bar.TFrame", padding=(10, 8))
        top.pack(fill="x")
        self.mode_var = tk.StringVar(value=s["mode"])
        for key, mode in MODES.items():
            tip(ttk.Radiobutton(top, text=mode["label"], value=key, variable=self.mode_var,
                                style="Mode.TRadiobutton", command=self._sync_mode),
                f"Which files Add folder picks up. Each mode remembers its own target."
                ).pack(side="left", padx=(0, 12))
        ttk.Separator(top, orient="vertical").pack(side="left", fill="y", padx=(0, 12))

        self.volume_var = tk.StringVar()
        self.target_label = ttk.Label(top, text="Target", style="Bar.TLabel")
        self.target_label.pack(side="left")
        self.volume_spin = tip(ttk.Spinbox(top, textvariable=self.volume_var, from_=75, to=105,
                                           increment=0.5, width=6, command=self._refresh_rows),
                               "How loud every file should end up. On MP3Gain's scale, the "
                               "same number you'd type into MP3Gain: 89.0 is its default. "
                               "In LUFS, -18 is comfortable; streaming services use -14 to "
                               "-16, broadcasters -23 or -24. Higher is louder.")
        self.volume_spin.pack(side="left", padx=(6, 4))
        self.volume_var.trace_add("write", lambda *_: self.after_idle(self._refresh_rows))
        self.scale_var = tk.StringVar()
        tip(ttk.Combobox(top, textvariable=self.scale_var, state="readonly", width=12,
                         values=[v["label"] for v in SCALES.values()]),
            "dB (MP3Gain): MP3Gain's own measure, matching it to the hundredth.\n"
            "LUFS: EBU R128 loudness, what broadcasters and streaming services use. It "
            "follows how loud things sound to people more closely, so files end up more "
            "evenly loud, especially videos with speech and effects."
            ).pack(side="left", padx=(0, 16))
        self.scale_var.trace_add("write", lambda *_: self._sync_scale())

        self.clip_var = tk.BooleanVar(value=s["prevent_clipping"])
        tip(ttk.Checkbutton(top, text="Prevent clipping", variable=self.clip_var,
                            style="Bar.TCheckbutton", command=self._refresh_rows),
            "Never let a file's loudest moments clip. A file changed losslessly stops a "
            "little short of the target instead, like MP3Gain's \"don't clip\" option. A "
            "file whose sound is re-encoded reaches the target, and only its few loudest "
            "peaks are held down, smoothly; the rest isn't compressed."
            ).pack(side="left", padx=(0, 12))
        self.reencode_var = tk.BooleanVar()
        tip(ttk.Checkbutton(top, text="Re-encode when needed", variable=self.reencode_var,
                            style="Bar.TCheckbutton", command=self._refresh_rows),
            "Files that can't be changed losslessly (HE-AAC, AC-3, FLAC, WAV and others) "
            "have only their sound re-encoded, in the same format and at a generous "
            "bitrate. The picture, subtitles, cover, chapters and tags are copied exactly. "
            "Lossless formats like FLAC stay lossless. A re-encoded file is never "
            "re-encoded again unless it's more than 0.5 dB off the target.\n"
            "Unchecked, those files are measured but left alone. MP3, AAC and Opus are "
            "always changed losslessly either way."
            ).pack(side="left")

        ttk.Label(top, text=f"v{__version__}", style="Bar.TLabel").pack(side="right")

        # Toolbar
        bar = ttk.Frame(self, padding=(10, 8, 10, 4))
        bar.pack(fill="x")
        tip(ttk.Button(bar, text="Add files", command=self._add_files),
            "Pick files to add. You can also drop files and folders onto the list.  (Ctrl+O)"
            ).pack(side="left")
        tip(ttk.Button(bar, text="Add folder", command=self._add_folder),
            "Add every music or video file in a folder and its subfolders, "
            "depending on the mode.").pack(side="left", padx=(6, 0))
        tip(ttk.Button(bar, text="Remove", command=self._remove_selected),
            "Take the selected files off the list. Nothing is deleted.  (Delete)"
            ).pack(side="left", padx=(6, 0))
        tip(ttk.Button(bar, text="Clear", command=self._clear),
            "Empty the list. Nothing is deleted.").pack(side="left", padx=(6, 0))
        tip(ttk.Button(bar, text="Log", command=self._show_log),
            "What happened to each file, and the details when something is refused."
            ).pack(side="right")

        # The loudness map
        map_frame = ttk.Frame(self, padding=(10, 0, 10, 6))
        map_frame.pack(fill="x")
        self.map = LoudnessMap(map_frame, bg=PANEL, fg=FG, muted=MUTED, accent=ACCENT,
                               band=BAND, link="#3a3d45", good=GOOD, scale=self.ui_font.measure("0") / 7,
                               on_pick=self._pick_from_map)
        self.map.pack(fill="x")

        # The list
        holder = ttk.Frame(self, padding=(10, 0))
        holder.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(holder, columns=[c[0] for c in COLUMNS], show="headings",
                                 selectmode="extended")
        scale = self.ui_font.measure("0") / 7  # follows display scaling
        for cid, heading, width, anchor in COLUMNS:
            self.tree.heading(cid, text=heading, anchor=anchor,
                              command=lambda c=cid: self._sort(c))
            self.tree.column(cid, width=int(width * scale), minwidth=40, anchor=anchor,
                             stretch=cid in ("name", "folder", "status"))
        scroll = ttk.Scrollbar(holder, orient="vertical", command=self.tree.yview)
        sideways = ttk.Scrollbar(holder, orient="horizontal", command=self.tree.xview)

        def show_sideways(first, last):
            """The sideways scrollbar only shows when the columns don't all fit."""
            sideways.set(first, last)
            if float(first) <= 0 and float(last) >= 1:
                sideways.pack_forget()
            elif not sideways.winfo_ismapped():
                sideways.pack(side="bottom", fill="x", before=self.tree)
        self.tree.configure(yscrollcommand=scroll.set, xscrollcommand=show_sideways)
        scroll.pack(side="right", fill="y")
        self.tree.pack(side="left", fill="both", expand=True)
        for tag, color in (("good", GOOD), ("warn", WARN), ("bad", BAD), ("busy", ACCENT),
                           ("muted", MUTED)):
            self.tree.tag_configure(tag, foreground=color)
        self.placeholder = ttk.Label(
            self.tree, style="Placeholder.TLabel", justify="center",
            text="Drop music or video files here, or use Add files / Add folder.\n\n"
                 "Analyze shows each file's volume. Normalize brings them to the target:\n"
                 "losslessly for MP3, AAC and Opus, in music files and MP4, MKV and WebM\n"
                 "videos; anything else has only its sound re-encoded, if Re-encode when\n"
                 "needed is checked.")
        self.tree_tip = CellTooltip(self.tree, self.ui_font)
        self.tree.bind("<Double-1>", self._double_click)
        self.tree.bind("<Button-3>", self._context_menu)
        self.tree.bind("<Delete>", lambda e: self._remove_selected())
        self.tree.bind("<Control-a>", lambda e: self.tree.selection_set(self.tree.get_children()))
        self.tree.bind("<<TreeviewSelect>>", lambda e: (self._sync_buttons(), self._schedule_map()))
        self.bind("<Control-o>", lambda e: self._add_files())
        if DND_FILES:
            self.tree.drop_target_register(DND_FILES)
            self.tree.dnd_bind("<<Drop>>", self._drop)

        # Where the results go
        out = ttk.Frame(self, padding=(10, 8, 10, 0))
        out.pack(fill="x")
        ttk.Label(out, text="Save to", style="Section.TLabel").grid(row=0, column=0, sticky="w",
                                                                    padx=(0, 10))
        self.output_var = tk.StringVar(value=s["output"])
        tip(ttk.Radiobutton(out, text=f'A "{OUTPUT_FOLDER_NAME}" folder beside each file',
                            value="beside", variable=self.output_var, command=self._sync_buttons),
            f'Music\\Album\\song.mp3 is saved as Music\\Album\\{OUTPUT_FOLDER_NAME}\\song.mp3. '
            "The originals aren't touched.").grid(row=0, column=1, sticky="w")
        folder_row = ttk.Frame(out)
        folder_row.grid(row=0, column=2, sticky="we", padx=(16, 0))
        tip(ttk.Radiobutton(folder_row, text="One folder:", value="folder",
                            variable=self.output_var, command=self._sync_buttons),
            "Everything goes into this folder. Files added as part of a folder keep "
            "their subfolders. The originals aren't touched.").pack(side="left")
        self.output_dir_var = tk.StringVar(value=s["output_dir"])
        self.output_entry = ttk.Entry(folder_row, textvariable=self.output_dir_var, width=24)
        self.output_entry.pack(side="left", fill="x", expand=True, padx=(4, 4))
        self.output_browse = ttk.Button(folder_row, text="Browse", command=self._browse_output)
        self.output_browse.pack(side="left")
        tip(ttk.Radiobutton(out, text="Change the originals", value="replace",
                            variable=self.output_var, command=self._sync_buttons),
            "Change each file where it is, as MP3Gain does. Every change is checked before "
            "it's kept. MP3s can be put back with MP3Gain's Undo; a re-encoded file can't "
            "be put back."
            ).grid(row=0, column=3, sticky="w", padx=(16, 0))
        out.columnconfigure(2, weight=1)

        opts = ttk.Frame(self, padding=(10, 6, 10, 0))
        opts.pack(fill="x")
        self.jobs_var = tk.StringVar(value=str(s["jobs"]))
        tip(ttk.Spinbox(opts, textvariable=self.jobs_var, from_=1, to=32, increment=1, width=4),
            "How many files to work on at the same time. More is faster on a fast disk.\n"
            "Changes apply to the next run."
            ).pack(side="right")
        ttk.Label(opts, text="Files at once").pack(side="right", padx=(0, 6))

        # Bottom bar: progress and the main buttons
        bottom = ttk.Frame(self, style="Bar.TFrame", padding=(10, 8))
        bottom.pack(fill="x", pady=(10, 0))
        self.normalize_btn = tip(ttk.Button(bottom, text="Normalize", style="Accent.TButton",
                                            command=lambda: self._start("normalize")),
                                 "Bring the selected files to the target, or every file not "
                                 "done yet if none are selected.")
        self.normalize_btn.pack(side="right")
        self.analyze_btn = tip(ttk.Button(bottom, text="Analyze",
                                          command=lambda: self._start("analyze")),
                               "Measure the selected files, or every file not measured yet "
                               "if none are selected. Nothing is written.")
        self.analyze_btn.pack(side="right", padx=(0, 6))
        self.stop_btn = tip(ttk.Button(bottom, text="Stop", command=self._stop),
                            "Stop now. Files being worked on are left as they were.")
        self.stop_btn.pack(side="right", padx=(0, 6))
        self.progress = ttk.Progressbar(bottom, mode="determinate", maximum=1.0, length=200)
        self.progress.pack(side="right", padx=(0, 12))
        self.status = ttk.Label(bottom, text="", style="BarStrong.TLabel")
        self.status.pack(side="left", padx=(0, 12))
        self.summary = ttk.Label(bottom, text="", style="Bar.TLabel")
        self.summary.pack(side="left", fill="x", expand=True)
        self._sync_buttons()

    # --- Mode and target ---

    def _sync_mode(self, initial: bool = False):
        if not initial:
            self._store_target()
        mode = self.mode_var.get()
        self.settings["mode"] = mode
        self.reencode_var.set(self.settings["reencode"][mode])
        self.current_scale = None
        self.scale_var.set(SCALES[self.settings["scales"][mode]]["label"])
        self._sync_scale()

    def _sync_scale(self):
        """The scale changed: show this mode's target on it."""
        scale, mode = self._scale(), self.settings["mode"]
        if self.current_scale == scale:
            return
        if self.current_scale:
            self.settings["targets"][mode][self.current_scale] = \
                self._target_number(self.current_scale)
        self.current_scale = scale
        low, high = SCALES[scale]["spin"]
        self.volume_spin.configure(from_=low, to=high)
        self.volume_var.set(f"{self.settings['targets'][mode][scale]:g}")
        self.target_label.configure(
            text="Target normal volume" if scale == "mp3gain" else "Target loudness")
        self._refresh_rows()

    # --- Adding and removing ---

    def _exts(self) -> tuple[str, ...]:
        return MODES[self.mode_var.get()]["exts"]

    def _add_files(self):
        mode = MODES[self.mode_var.get()]
        patterns = " ".join(f"*{e}" for e in mode["exts"])
        everything = " ".join(f"*{e}" for e in engine.MUSIC_EXTS + engine.VIDEO_EXTS)
        paths = filedialog.askopenfilenames(
            parent=self, title="Add files", initialdir=self.settings["last_dir"] or None,
            filetypes=[(f"{mode['label']} files", patterns), ("Music and video", everything),
                       ("All files", "*.*")])
        if paths:
            self.settings["last_dir"] = str(Path(paths[0]).parent)
            self._add_paths([Path(p) for p in paths])

    def _add_folder(self):
        folder = filedialog.askdirectory(parent=self, title="Add folder",
                                         initialdir=self.settings["last_dir"] or None)
        if folder:
            self.settings["last_dir"] = folder
            self._add_paths([Path(folder)])

    def _drop(self, event):
        self._add_paths([Path(p) for p in self.tk.splitlist(event.data)])

    def _add_paths(self, paths: list[Path]):
        """Files are added whatever their type; folders are searched in a thread for
        the current mode's files."""
        exts = self._exts()

        def scan():
            found = []
            for path in paths:
                if path.is_dir():
                    for dirpath, dirnames, filenames in os.walk(path):
                        dirnames.sort(key=str.lower)
                        for name in sorted(filenames, key=str.lower):
                            p = Path(dirpath) / name
                            if engine.is_media(p, exts):
                                # keep the added folder's own name in the output
                                found.append((p, path, path.parent))
                elif path.is_file():
                    found.append((path, path.parent, path.parent))
            self.events.put(("add", found))
        self.status.configure(text="Looking for files…")
        threading.Thread(target=scan, daemon=True).start()

    def _insert(self, found: list[tuple[Path, Path, Path]]):
        added = 0
        for path, root, base in found:
            key = os.path.normcase(str(path.resolve()))
            if key in self.known:
                continue
            self.known.add(key)
            item = Item(path=path, root=root, base=base)
            item.iid = self.tree.insert("", "end", values=self._values(item))
            self.items[item.iid] = item
            added += 1
        if found and not added:
            self._log("Those files are already on the list.", "muted")
        elif not found:
            self._log(f"No {MODES[self.mode_var.get()]['label'].lower()} files found there.",
                      "warn")
        self._refresh_summary()
        self._sync_buttons()
        if self.analyze_when_added and added and not self.running:
            self.analyze_when_added = False
            self._start("analyze")

    def open_paths(self, paths: list[Path]):
        """Add files or folders and measure them straight away (nothing is written)."""
        self.analyze_when_added = True
        self._add_paths(paths)

    def _remove_selected(self):
        for iid in self.tree.selection():
            item = self.items[iid]
            if item.state == "busy":
                continue
            self.tree.delete(iid)
            del self.items[iid]
            self.known.discard(os.path.normcase(str(item.path.resolve())))
        self._refresh_summary()
        self._sync_buttons()

    def _clear(self):
        if self.running:
            return
        self.tree.delete(*self.tree.get_children())
        self.items.clear()
        self.known.clear()
        self._refresh_summary()
        self._sync_buttons()

    # --- Rows ---

    def _values(self, item: Item) -> tuple:
        try:
            folder = str(item.path.parent.relative_to(item.root.parent))
        except ValueError:
            folder = str(item.path.parent)
        audio = item.info.describe() if item.info else ""
        volume = will_be = clipping = gain = clip_track = ""
        if item.measured and item.info:
            m = item.measured[0]
            target = self.target()
            level = m.level(target.scale)
            if m.silent:
                volume = "silent"
            elif level != level:
                volume = "too short"
            else:
                volume = fmt(level)
                clipping = "Y" if m.clipping else ""
                plan = engine.plan(m, item.info, target)
                gain = fmt(plan.wanted, sign=True)
                # Would applying the full track gain clip? (MP3Gain's "clip(Track)")
                unclipped = Target(target.volume, prevent_clipping=False, scale=target.scale,
                                   reencode=target.reencode)
                change = engine.plan(m, item.info, unclipped).change
                clip_track = "Y" if m.peak * 10 ** (change / 20) > engine.FULL_SCALE else ""
                # Where it will actually end up: MP3 steps and clipping included
                will_be = fmt(m.predict(target.scale, plan.change)) \
                    if engine.method(item.info, target) else "—"
        return (item.path.name, folder, audio, volume, will_be, clipping, gain, clip_track,
                self._status_text(item))

    def _status_text(self, item: Item) -> str:
        if item.state in ("busy", "error", "done", "skipped") or not item.measured:
            return item.status
        target = self.target()
        how = engine.method(item.info, target)
        if not how:
            return engine.why_not(item.info, target)
        words = []
        for m in item.measured:
            word = engine.verdict(m, item.info, target)
            if word not in ("On target", "Silent"):
                p = engine.plan(m, item.info, target)
                word += f": {p.change:+.2f} dB"
                if p.steps is not None:
                    word += f" ({p.steps:+d} step{'s' if abs(p.steps) != 1 else ''})"
                if p.held_back:
                    word += ", held back"
                if p.limited:
                    word += ", peaks limited"
            words.append(word)
        if len(set(words)) == 1:
            text = words[0] + (f" ({len(words)} tracks)" if len(words) > 1 else "")
        else:
            text = "; ".join(words)
        if how == "reencode" and not all(w in ("On target", "Silent") for w in words):
            text += ", re-encode"
        return text

    def _tag(self, item: Item) -> str:
        if item.state == "busy":
            return "busy"
        if item.state == "error":
            return "bad"
        if item.state == "done":
            return "good"
        if item.state == "skipped" or (item.info and not engine.method(item.info, self.target())):
            return "muted"
        status = self._status_text(item)
        if status.startswith("On target"):
            return "good"
        if status.startswith("Silent"):
            return "muted"
        return "warn" if item.measured else ""

    def _update_row(self, item: Item):
        if self.tree.exists(item.iid):
            self.tree.item(item.iid, values=self._values(item), tags=(self._tag(item),))

    def _refresh_rows(self):
        for item in self.items.values():
            self._update_row(item)
        self._refresh_summary()

    def _refresh_summary(self):
        items = list(self.items.values())
        if not items:
            self.placeholder.place(relx=0.5, rely=0.45, anchor="center")
        else:
            self.placeholder.place_forget()
        target = self.target()
        measured = [i for i in items if i.measured and not i.measured[0].silent
                    and i.measured[0].level(target.scale) == i.measured[0].level(target.scale)]
        parts = [f"{len(items)} file{'s' if len(items) != 1 else ''}"]
        counts: dict[str, int] = {}
        for i in items:
            if i.state == "done":
                word = "Done"
            elif i.state == "skipped" or (i.info and i.measured
                                          and not engine.method(i.info, target)):
                word = "Can't be changed"
            elif i.measured:
                word = self._status_text(i).split(":")[0].split(" (")[0].split(",")[0]
            else:
                continue
            counts[word] = counts.get(word, 0) + 1
        for word in ("Too quiet", "Too loud", "On target", "Done", "Can't be changed"):
            if counts.get(word):
                parts.append(f"{counts[word]} {word[0].lower() + word[1:]}")
        if measured:
            volumes = [i.measured[0].level(target.scale) for i in measured]
            parts.append(f"average {sum(volumes) / len(volumes):.1f} {self.unit()} "
                         f"({min(volumes):.1f} to {max(volumes):.1f})")
        self.summary.configure(text="  ·  ".join(parts))
        if not self.running:
            self.status.configure(text="")
        self._schedule_map()

    # --- The loudness map ---

    def _schedule_map(self):
        if not self.map_pending:
            self.map_pending = True
            self.after_idle(self._refresh_map)

    def _refresh_map(self):
        self.map_pending = False
        target = self.target()
        unit = self.unit()
        selected = set(self.tree.selection())
        colors = {"good": GOOD, "warn": WARN, "bad": BAD, "busy": ACCENT, "muted": MUTED, "": FG}
        points = []
        for item in self.items.values():
            if not item.measured or not item.info:
                continue
            m = item.measured[0]
            now = m.level(target.scale)
            if m.silent or now != now:
                continue
            if item.state == "done" and item.result and not item.result.unchanged \
                    and item.output != item.path:
                will = item.result.measured[0].level(target.scale)
            elif item.state == "done" and item.result and item.output == item.path:
                will = None     # the file itself was changed; it measures as it is now
            elif engine.method(item.info, target):
                will = m.predict(target.scale, engine.plan(m, item.info, target).change)
            else:
                will = None
            after = f" → {will:.1f}" if will is not None and abs(will - now) > 0.05 else ""
            points.append(Point(
                key=item.iid, now=now, will_be=will, color=colors.get(self._tag(item), FG),
                label=f"{item.path.name}\n{now:.1f} {unit}{after}\n{self._status_text(item)}",
                selected=item.iid in selected))
        title = "Loudness map"
        if len(points) > 1:
            nows = [p.now for p in points]
            ends = [p.will_be if p.will_be is not None else p.now for p in points]
            title += (f"  ·  {max(nows) - min(nows):.1f} {unit} apart now, "
                      f"{max(ends) - min(ends):.1f} after")
        band = engine.MP3_STEP_DB / 2 if any(
            t.how == engine.STEPS for i in self.items.values() if i.info for t in i.info.tracks) \
            else 0.25
        self.map.show(points, target.volume, unit, band, title)

    def _pick_from_map(self, iid: str, add: bool):
        if iid not in self.items:
            return
        if add:
            self.tree.selection_add(iid)
        else:
            self.tree.selection_set(iid)
        self.tree.see(iid)
        self.tree.focus(iid)

    def _sort(self, column: str):
        reverse = self.sort_by == (column, False)
        self.sort_by = (column, reverse)
        index = [c[0] for c in COLUMNS].index(column)

        def key(iid):
            value = self.tree.item(iid, "values")[index]
            try:
                return (0, float(value), "")
            except ValueError:
                return (1, 0.0, str(value).lower())
        for n, iid in enumerate(sorted(self.tree.get_children(), key=key, reverse=reverse)):
            self.tree.move(iid, "", n)

    # --- Running ---

    def _sync_buttons(self):
        busy = bool(self.running)
        has_items = bool(self.items)
        for button in (self.analyze_btn, self.normalize_btn):
            button.state(["disabled"] if busy or not has_items else ["!disabled"])
        self.stop_btn.state(["!disabled"] if busy else ["disabled"])
        folder = self.output_var.get() == "folder"
        for widget in (self.output_entry, self.output_browse):
            widget.state(["!disabled"] if folder else ["disabled"])

    def _browse_output(self):
        folder = filedialog.askdirectory(parent=self, title="Save normalized files to",
                                         initialdir=self.output_dir_var.get() or None)
        if folder:
            self.output_dir_var.set(str(Path(folder)))
            self.output_var.set("folder")
            self._sync_buttons()

    def _destination(self, item: Item) -> Path:
        mode = self.output_var.get()
        if mode == "replace":
            return item.path
        if mode == "beside":
            return item.path.parent / OUTPUT_FOLDER_NAME / item.path.name
        try:
            relative = item.path.relative_to(item.base or item.root)
        except ValueError:
            relative = Path(item.path.name)
        return Path(self.output_dir_var.get()) / relative

    def _without_collisions(self, items: list[Item]) -> list[Item]:
        """Two files can't be saved to the same place, and nothing may be saved over
        another file on the list. Mark those as failed and leave them out."""
        if self.output_var.get() == "replace":
            return items

        def key(path):
            return os.path.normcase(str(path.resolve()))
        sources = {key(i.path) for i in self.items.values()}
        claimed: dict[str, Item] = {}
        keep = []
        for item in items:
            dest = key(self._destination(item))
            if dest in sources:
                problem = "Would be saved over a file on the list. Pick another folder."
            elif dest in claimed:
                problem = f"Same output name as {claimed[dest].path}. Pick another folder."
            else:
                claimed[dest] = item
                keep.append(item)
                continue
            item.state, item.status = "error", problem
            self._log(f"{item.path.name}: {problem}", "error")
            self._update_row(item)
        return keep

    def _start(self, action: str):
        if self.running:
            return
        selected = [self.items[i] for i in self.tree.selection()]
        if action == "analyze":
            items = selected or [i for i in self.items.values() if not i.measured]
            if not items:
                self._log("Everything is measured already. Select files to measure them again.",
                          "muted")
                return
            for item in selected:
                item.measured = item.info = None
        else:
            items = selected or [i for i in self.items.values()
                                 if i.state not in ("done", "skipped")]
            if not items:
                self._log("Everything is done. Select files to normalize them again.", "muted")
                return
            output = self.output_var.get()
            if output == "folder" and not self.output_dir_var.get().strip():
                messagebox.showinfo("Leveler", "Pick the folder to save to first.", parent=self)
                return
            items = self._without_collisions(items)
            if not items:
                return
            target = self.target()
            rewritten = sum(1 for i in items
                            if i.info and engine.method(i.info, target) == "reencode")
            if not rewritten:
                how = ("Nothing is re-encoded. MP3s can be put back with MP3Gain's Undo; "
                       "others by normalizing again.")
            elif rewritten == len(items):
                how = (f"{'Their' if len(items) != 1 else 'Its'} sound will be re-encoded, "
                       "which can't be undone.")
            else:
                how = (f"{rewritten} of them will have {'their' if rewritten != 1 else 'its'} "
                       "sound re-encoded, which can't be undone. The rest are changed "
                       "losslessly.")
            if output == "replace" and not messagebox.askyesno(
                    "Change the originals?",
                    f"This changes the volume of {len(items)} "
                    f"file{'s' if len(items) != 1 else ''} where "
                    f"{'they are' if len(items) != 1 else 'it is'}.\n\n"
                    f"{how} Each change is checked before it's kept.\n\nGo ahead?",
                    parent=self):
                return

        self._save()
        self.action = action
        self.cancel = threading.Event()
        self.running = list(items)
        self.batch_size = len(items)
        target, output = self.target(), self.output_var.get()
        self.run_output, self.run_target = output, target
        for item in items:
            item.state, item.status, item.progress = "busy", "Waiting", 0.0
            self._update_row(item)
        pool = ThreadPoolExecutor(max_workers=int(self._number(self.jobs_var, 4, 1, 32)))
        for item in items:
            dest = self._destination(item) if action == "normalize" else None
            pool.submit(self._work, item, action, target, output, dest, self.cancel)
        pool.shutdown(wait=False)
        verb = "Measuring" if action == "analyze" else "Normalizing"
        self._log(f"{verb} {len(items)} file{'s' if len(items) != 1 else ''}"
                  + (f" to {target.volume:g} {self.unit()}" if action == "normalize" else "")
                  + (", preventing clipping" if action == "normalize" and target.prevent_clipping
                     else "") + ".", "info")
        self._sync_buttons()
        self._update_progress()

    def _work(self, item: Item, action: str, target: Target, output: str,
              dest: Path | None, cancel: threading.Event):
        """Runs on a worker thread. Talks to the window only through self.events."""
        if cancel.is_set():
            self.events.put(("cancelled", item))
            return
        try:
            info = item.info or engine.probe(item.path)
            measured = item.measured
            if not measured:
                self.events.put(("progress", item, "Measuring", 0.0))
                measured = engine.measure(
                    item.path, info,
                    lambda f: self.events.put(("progress", item, "Measuring", f)), cancel)
            self.events.put(("measured", item, info, measured))
            if action == "analyze":
                self.events.put(("finished", item, None, ""))
                return
            if not engine.method(info, target):
                note = self._copy_unchanged(item, output, dest)
                self.events.put(("skipped", item, engine.why_not(info, target)
                                 + (f"; {note}" if note else "")))
                return
            if all(m.silent for m in measured):
                note = self._copy_unchanged(item, output, dest)
                self.events.put(("skipped", item, "Silent, left alone"
                                 + (f", {note}" if note else "")))
                return
            try:
                result = engine.normalize(
                    item.path, dest, info, measured, target,
                    lambda f: self.events.put(("progress", item, "Changing", f)), cancel,
                    keep_date=output != "replace")
            except engine.LevelerError as e:
                # Refused, with the original untouched: it still belongs in the folder
                if note := self._copy_unchanged(item, output, dest):
                    raise engine.LevelerError(f"{e} {note[0].upper()}{note[1:]}.") from None
                raise
            self.events.put(("finished", item, result, str(dest)))
        except engine.Cancelled:
            self.events.put(("cancelled", item))
        except Exception as e:  # one bad file mustn't stop the rest
            self.events.put(("error", item, str(e) or type(e).__name__))

    @staticmethod
    def _copy_unchanged(item: Item, output: str, dest: Path | None) -> str:
        """Saving to a folder, a file that isn't changed is still copied there as it is,
        so the folder ends up with every file. Returns a note for its status, or "" when
        its original is the output."""
        if output == "replace" or dest is None:
            return ""
        try:
            engine.copy_as_is(item.path, dest, keep_date=True)
        except OSError as e:
            return f"couldn't be copied either ({e.strerror or e})"
        return "copied as is"

    def _pump(self):
        changed: dict[str, Item] = {}
        try:
            for _ in range(2000):
                kind, *args = self.events.get_nowait()
                if kind == "add":
                    self._insert(args[0])
                    continue
                item = args[0]
                if item.iid not in self.items:
                    continue
                if kind == "progress":
                    _, verb, fraction = args
                    # Normalizing measures first; count that as the first third
                    if self.action == "normalize":
                        item.progress = fraction / 3 if verb == "Measuring" else (1 + 2 * fraction) / 3
                    else:
                        item.progress = fraction
                    item.status = f"{verb} {fraction:.0%}"
                elif kind == "measured":
                    _, item.info, item.measured = args
                elif kind == "finished":
                    self._finish(item, *args[1:])
                elif kind == "skipped":
                    item.state, item.status = "skipped", args[1]
                    left = "" if "left alone" in args[1] else "; left alone"
                    self._log(f"{item.path.name}: {args[1]}{left}", "muted")
                    self._done(item)
                elif kind == "cancelled":
                    item.state = "measured" if item.measured else "new"
                    item.status = "Stopped" if item.progress else ""
                    self._done(item)
                elif kind == "error":
                    item.state, item.status = "error", args[1]
                    self._log(f"{item.path.name}: {args[1]}", "error")
                    self._done(item)
                changed[item.iid] = item
        except queue.Empty:
            pass
        for item in changed.values():
            self._update_row(item)
        if changed:
            self._update_progress()
        self.after(100, self._pump)

    def _finish(self, item: Item, result: Result | None, dest: str):
        if self.action == "analyze":
            item.state, item.status = "measured", ""
            m = item.measured[0]
            self._log(f"{item.path.name}: {fmt(m.volume)} dB, {fmt(m.lufs)} LUFS, peak "
                      f"{m.peak:.3f}, true peak {m.true_peak:.3f}", "muted")
        elif result.unchanged:
            item.state, item.output = "done", Path(dest)
            item.status = "On target, unchanged" + (
                "" if self.run_output == "replace" else ", copied")
            self._log(f"{item.path.name}: {item.status}", "muted")
        else:
            item.state, item.result, item.output = "done", result, Path(dest)
            scale = self.run_target.scale
            unit = SCALES[scale]["unit"]
            after = ", ".join(f"{fmt(m.level(scale))} {unit}" for m in result.measured)
            moved = ", ".join(f"{c:+.2f}" for c in result.changes)
            how = "lossless" if result.method == "lossless" else "sound re-encoded"
            item.status = f"Done: now {after} ({moved} dB, {how})"
            for line in result.notes:
                self._log(f"{item.path.name}: {line}", "muted")
            self._log(f"{item.path.name}: {item.status[6:]} → {dest}", "info")
            if self.run_output == "replace":
                item.measured = result.measured  # the file now measures this
        self._done(item)

    def _done(self, item: Item):
        if item in self.running:
            self.running.remove(item)
        if not self.running:
            self._all_done()

    def _all_done(self):
        stopped = self.cancel.is_set()
        self.title("Leveler")
        self.progress.configure(value=0)
        self._refresh_summary()
        self.status.configure(text="Stopped." if stopped else "Finished.")
        errors = sum(1 for i in self.items.values() if i.state == "error")
        if errors:
            self.status.configure(text=f"Finished, {errors} not changed. See the Log.")
        self._sync_buttons()

    def _update_progress(self):
        if not self.running:
            return
        done = self.batch_size - len(self.running) + sum(i.progress for i in self.running)
        fraction = done / self.batch_size
        self.progress.configure(value=fraction)
        verb = "Measuring" if self.action == "analyze" else "Normalizing"
        self.status.configure(text=f"{verb}: {len(self.running)} of {self.batch_size} to go")
        self.title(f"Leveler · {fraction:.0%}")

    def _stop(self):
        self.cancel.set()
        self.status.configure(text="Stopping…")

    # --- Opening things ---

    def _open(self, path: Path, select: bool = False):
        try:
            if select:
                show_in_folder(path)
            else:
                os.startfile(path)  # the user's own player
        except OSError as e:
            self._log(f"Couldn't open {path}: {e}", "error")

    def _double_click(self, event):
        iid = self.tree.identify_row(event.y)
        if iid:
            item = self.items[iid]
            self._open(item.output if item.output and item.output.exists() else item.path,
                       select=True)

    def _context_menu(self, event):
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        if iid not in self.tree.selection():
            self.tree.selection_set(iid)
        item = self.items[iid]
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Play", command=lambda: self._open(item.path))
        if item.output and item.output.exists() and item.output != item.path:
            menu.add_command(label="Play normalized", command=lambda: self._open(item.output))
            menu.add_command(label="Show normalized in folder",
                             command=lambda: self._open(item.output, select=True))
        menu.add_command(label="Show in folder", command=lambda: self._open(item.path, select=True))
        menu.add_separator()
        menu.add_command(label="Measure again", command=lambda: self._start("analyze"),
                         state="disabled" if self.running else "normal")
        menu.add_command(label="Remove from list", command=self._remove_selected)
        menu.tk_popup(event.x_root, event.y_root)

    # --- Log ---

    def _log(self, text: str, level: str = "info"):
        self.log_lines.append((text, level))
        del self.log_lines[:-LOG_LIMIT]
        if level == "error" and not self.running:
            self.status.configure(text=text[:120])
        if self.log_window and self.log_window.winfo_exists():
            self._append_log([(text, level)])

    def _append_log(self, lines):
        if self.log_errors_only.get():
            lines = [line for line in lines if line[1] == "error"]
        if not lines:
            return
        box = self.log_text
        box.configure(state="normal")
        for text, level in lines:
            box.insert("end", text + "\n", level)
        box.configure(state="disabled")
        box.see("end")

    def _refill_log(self):
        """Show the log again from the start, as the Errors only box now says."""
        box = self.log_text
        box.configure(state="normal")
        box.delete("1.0", "end")
        box.configure(state="disabled")
        self._append_log(self.log_lines)

    def _show_log(self):
        if self.log_window and self.log_window.winfo_exists():
            self.log_window.deiconify()
            self.log_window.lift()
            return
        win = self.log_window = tk.Toplevel(self, bg=BG)
        win.title("Leveler log")
        win.geometry(f"760x360+{self.winfo_rootx() + 60}+{self.winfo_rooty() + 60}")
        bar = ttk.Frame(win, padding=(8, 8, 8, 0))
        bar.pack(fill="x")
        tip(ttk.Checkbutton(bar, text="Errors only", variable=self.log_errors_only,
                            command=self._refill_log),
            "Show only the files that weren't changed because of a problem, "
            "to copy them in one go").pack(side="left")
        frame = ttk.Frame(win, padding=8)
        frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(frame, bg=PANEL, fg=FG, relief="flat", wrap="word",
                                font=("Consolas", 9), insertbackground=FG,
                                selectbackground=ACCENT, padx=6, pady=4)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=scroll.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        for tag, color in (("info", FG), ("muted", MUTED), ("warn", WARN), ("error", BAD)):
            self.log_text.tag_configure(tag, foreground=color)
        self._append_log(self.log_lines)
        win.bind("<Map>", lambda e: e.widget is win and dark_title_bar(win), add=True)

    # --- Closing ---

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("Leveler", "Files are still being worked on. "
                                       "Stop and close? Nothing is left half-changed.",
                                       parent=self):
                return
            self.cancel.set()
        self._save()
        self.destroy()


def main() -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text on scaled displays
    except Exception:
        pass
    app = App()
    # Files dropped on Leveler.exe, or opened with it, are added and measured
    if paths := [Path(arg) for arg in sys.argv[1:] if Path(arg).exists()]:
        app.after(300, lambda: app.open_paths(paths))
    app.mainloop()
    return 0
