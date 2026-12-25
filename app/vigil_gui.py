"""Vigil's window (Tkinter). The engine is vigil.py; nothing here reads video.

Worker threads never touch widgets: they post callables to self.q, and the
Tk thread runs them from _drain().
"""

import base64
import os
import queue
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import scrolling
import theme
import vigil as core
import vigil_people as people

PREVIEW_W, PREVIEW_H = 440, 248
TICK, NOTICK = "Yes", "-"
SENS_LABELS = {"low": "Low (big movement only)", "medium": "Medium", "high": "High (small or distant movement)"}

HELP = """1. Add recordings (files, or a whole folder from the recorder's disk or USB stick).
2. Scan. Vigil reads each one once and lists every stretch with movement in it.
3. Click an event to see the moment with the most movement; the box shows where it was. Double-click to play it.
4. Untick what you do not want, then Export ticked clips. They are saved as MP4.

Any video ffmpeg can decode will do: recorder .264 / .265 files, MP4, AVI, MKV, MOV, TS, WMV, WebM and the rest. Nothing needs converting first.

You do not have to wait for the scan: events are listed as they are found, and you can look at them and play them while it carries on.

People only looks at each event with a detector that runs on this computer and hides the ones with no person in them (a passing car, a cat, a branch). The Seen column says what it found. It is right most of the time, not all of it: untick it to see everything.

Sensitivity is what counts as movement; changing it needs another scan. The seconds before and after, and how close two bits of movement must be to count as one event, apply straight away.

Raw .264 files carry no clock, so "frame rate" tells Vigil how many pictures make a second. If clips play too fast or the times run short, lower it (try 15 or 12) and scan again; if they play slow, raise it. Recorder files that carry their own timing ignore the setting.

The recorder's on-screen clock and anything else that never stops (a flag, a tree in the wind) are ignored unless you untick that option. Lights going on or off are ignored too.

Ctrl+D changes the theme."""


class App:
    def __init__(self, root, settings=None, autostart=True, paths=None):
        self.root = root
        self.s = settings if settings is not None else core.load_settings()
        self.q = queue.Queue()
        self.ffmpeg = core.find_ffmpeg()
        self.recs = []                  # paths, in list order
        self.infos = {}                 # path -> core.Info
        self.scans = {}                 # path -> core.Scan
        self.events = []                # what the events list shows, in order
        self.by_iid = {}                # the list's row id -> its event
        self.busy = False
        self._scanning = False
        self.stop = threading.Event()
        self._live = None               # (path, scan so far, events) for the recording being read
        self.var_people_on = False
        self._preview_gen = 0
        self._preview_img = None
        self._preview_ev = None
        self._regroup_job = None
        self._closing = False
        self._playing = False
        self._det = None                # the people detector, loaded the first time it is wanted
        self._hidden = 0                # events hidden by People only
        self.palette = theme.apply(root, theme.from_settings(self.s))
        scrolling.install(root)     # two fingers / wheel scroll whatever is under the pointer
        root.report_callback_exception = self._tk_error
        root.title(core.APP_NAME)
        try:
            root.geometry(self.s.get("window") or "1200x800")
        except tk.TclError:
            pass
        root.minsize(1060, 700)
        self.ui = theme.ui_family(root)
        self._vars()
        self._build_menu()
        self._build()
        self.set_theme(self.palette["name"], save=False)
        root.protocol("WM_DELETE_WINDOW", self.quit)
        root.bind_all("<Control-d>", self._cycle_theme)
        root.bind_class("Entry", "<Control-d>", lambda e: "break")
        root.bind_class("TEntry", "<Control-d>", lambda e: "break")
        for key in ("<Control-o>", "<Command-o>"):
            try:
                root.bind_all(key, lambda e: self.add_files())
            except tk.TclError:
                pass
        root.bind_all("<F1>", lambda e: self.show_help())
        self._refresh_buttons()
        if autostart:
            self.root.after(60, self._drain)
            if paths:
                self.root.after(80, lambda: self.add_paths(paths))
            if not self.ffmpeg:
                self.status(core.NO_FFMPEG)

    # ------------------------------------------------------------ plumbing
    def _tk_error(self, exc, val, tb):
        import traceback
        core.log_line("ui error: " + "".join(traceback.format_exception(exc, val, tb)))

    def _drain(self):
        try:
            while True:
                fn = self.q.get_nowait()
                try:
                    fn()
                except Exception:
                    self._tk_error(*sys.exc_info())
        except queue.Empty:
            pass
        if not self._closing:
            self.root.after(60, self._drain)

    def post(self, fn):
        self.q.put(fn)

    def save_settings(self):
        try:
            core.save_settings(self.s)
        except OSError:
            pass

    def status(self, text):
        self.var_status.set(text)

    def _vars(self):
        s = self.s
        self.var_theme = tk.StringVar(value=self.palette["name"])
        self.var_status = tk.StringVar(value="Add recordings, then Scan.")
        sens = s.get("sensitivity") if s.get("sensitivity") in core.SENSITIVITY else "medium"
        self.var_sens = tk.StringVar(value=SENS_LABELS[sens])
        self.var_fps = tk.StringVar(value=str(core.options(s)["raw_fps"]))
        self.var_busy = tk.BooleanVar(value=bool(s.get("ignore_busy", True)))
        self.var_before = tk.StringVar(value=str(core.options(s)["before"]))
        self.var_after = tk.StringVar(value=str(core.options(s)["after"]))
        self.var_gap = tk.StringVar(value=str(core.options(s)["gap"]))
        self.var_copy = tk.BooleanVar(value=bool(s.get("copy")))
        self.var_join = tk.BooleanVar(value=bool(s.get("join")))
        self.var_people = tk.BooleanVar(value=bool(s.get("people_only")) and not people.unavailable())
        self.var_preview = tk.StringVar(value="")

    def _read_options(self):
        """Window -> settings; returns the engine's options."""
        s = self.s
        for key, label in SENS_LABELS.items():
            if label == self.var_sens.get():
                s["sensitivity"] = key
        s["raw_fps"] = self.var_fps.get()
        s["ignore_busy"] = bool(self.var_busy.get())
        s["before"], s["after"], s["gap"] = self.var_before.get(), self.var_after.get(), self.var_gap.get()
        s["copy"], s["join"] = bool(self.var_copy.get()), bool(self.var_join.get())
        s["people_only"] = bool(self.var_people.get())
        o = core.options(s)
        for k in ("raw_fps", "before", "after", "gap"):
            s[k] = o[k]
        return o

    # ---------------------------------------------------------------- build
    def _build_menu(self):
        m = tk.Menu(self.root)
        f = tk.Menu(m, tearoff=0)
        f.add_command(label="Add files...", accelerator="Ctrl+O", command=self.add_files)
        f.add_command(label="Add folder...", command=self.add_folder)
        f.add_separator()
        f.add_command(label="Default save folder...", command=self.choose_save_dir)
        f.add_command(label="Reset to Downloads", command=self.reset_save_dir)
        f.add_command(label="Open clips folder", command=self.open_output)
        f.add_separator()
        f.add_command(label="Quit", command=self.quit)
        m.add_cascade(label="File", menu=f)
        v = tk.Menu(m, tearoff=0)
        for name in theme.ORDER:
            v.add_radiobutton(label=theme.label(name), value=name, variable=self.var_theme,
                              command=lambda n=name: self.set_theme(n))
        v.add_separator()
        v.add_command(label="Next theme", accelerator="Ctrl+D", command=self._cycle_theme)
        m.add_cascade(label="View", menu=v)
        h = tk.Menu(m, tearoff=0)
        h.add_command(label="How to use Vigil", accelerator="F1", command=self.show_help)
        m.add_cascade(label="Help", menu=h)
        self.root.configure(menu=m)

    def _build(self):
        root = self.root
        root.columnconfigure(0, weight=1)
        root.rowconfigure(4, weight=1)
        pad = dict(padx=12)

        # 1 - recordings
        top = ttk.Frame(root)
        top.grid(row=0, column=0, sticky="ew", pady=(12, 6), **pad)
        ttk.Label(top, text="Recordings", font=(self.ui, 11, "bold")).pack(side="left")
        self.btn_theme = ttk.Button(top, command=self._cycle_theme)
        self.btn_theme.pack(side="right")
        self.btn_clear = ttk.Button(top, text="Clear", command=self.clear)
        self.btn_clear.pack(side="right", padx=(0, 6))
        self.btn_remove = ttk.Button(top, text="Remove", command=self.remove_selected)
        self.btn_remove.pack(side="right", padx=(0, 6))
        self.btn_folder = ttk.Button(top, text="Add folder...", command=self.add_folder)
        self.btn_folder.pack(side="right", padx=(0, 6))
        self.btn_files = ttk.Button(top, text="Add files...", command=self.add_files)
        self.btn_files.pack(side="right", padx=(0, 6))

        rf = ttk.Frame(root)
        rf.grid(row=1, column=0, sticky="ew", **pad)
        rf.columnconfigure(0, weight=1)
        self.tree_rec = ttk.Treeview(rf, columns=("size", "length", "result"), height=4, selectmode="extended")
        self.tree_rec.heading("#0", text="File", anchor="w")
        self.tree_rec.column("#0", width=480, anchor="w")
        for col, text, w in (("size", "Size", 90), ("length", "Length", 90), ("result", "Result", 380)):
            self.tree_rec.heading(col, text=text, anchor="w")
            self.tree_rec.column(col, width=w, anchor="w", stretch=(col == "result"))
        sb = ttk.Scrollbar(rf, orient="vertical", command=self.tree_rec.yview)
        self.tree_rec.configure(yscrollcommand=sb.set)
        self.tree_rec.grid(row=0, column=0, sticky="ew")
        sb.grid(row=0, column=1, sticky="ns")

        # 2 - what counts as movement, and Scan
        of = ttk.Frame(root)
        of.grid(row=2, column=0, sticky="ew", pady=(10, 0), **pad)
        ttk.Label(of, text="Sensitivity").pack(side="left")
        self.cmb_sens = ttk.Combobox(of, textvariable=self.var_sens, state="readonly", width=28,
                                     values=[SENS_LABELS[k] for k in ("low", "medium", "high")])
        self.cmb_sens.pack(side="left", padx=(6, 16))
        ttk.Label(of, text="Raw .264 frame rate").pack(side="left")
        self.cmb_fps = ttk.Combobox(of, textvariable=self.var_fps, state="readonly", width=4,
                                    values=[str(v) for v in core.RAW_FPS_CHOICES])
        self.cmb_fps.pack(side="left", padx=(6, 16))
        self.chk_busy = ttk.Checkbutton(of, text="Ignore the clock and anything always moving",
                                        variable=self.var_busy, command=self._regroup_soon)
        self.chk_busy.pack(side="left")
        for cmb in (self.cmb_sens, self.cmb_fps):
            cmb.bind("<<ComboboxSelected>>", self._scan_setting_changed)

        sf = ttk.Frame(root)
        sf.grid(row=3, column=0, sticky="ew", pady=(10, 10), **pad)
        sf.columnconfigure(2, weight=1)
        self.btn_scan = ttk.Button(sf, text="Scan", style="Accent.TButton", command=self.start_scan)
        self.btn_scan.grid(row=0, column=0)
        self.btn_stop = ttk.Button(sf, text="Stop", command=self.stop_work)
        self.btn_stop.grid(row=0, column=1, padx=(6, 12))
        self.bar = ttk.Progressbar(sf, maximum=1000)
        self.bar.grid(row=0, column=2, sticky="ew")
        ttk.Label(sf, textvariable=self.var_status, anchor="w").grid(row=1, column=0, columnspan=3, sticky="ew", pady=(8, 0))

        # 3 - events and the preview
        mid = ttk.Frame(root)
        mid.grid(row=4, column=0, sticky="nsew", **pad)
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(1, weight=1)
        eh = ttk.Frame(mid)
        eh.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        self.lbl_events = ttk.Label(eh, text="Movement found", font=(self.ui, 11, "bold"))
        self.lbl_events.pack(side="left")
        self.btn_none = ttk.Button(eh, text="Untick all", command=lambda: self.tick_all(False))
        self.btn_none.pack(side="right")
        self.btn_all = ttk.Button(eh, text="Tick all", command=lambda: self.tick_all(True))
        self.btn_all.pack(side="right", padx=(0, 6))
        self.btn_play = ttk.Button(eh, text="Play this clip", command=self.play_selected)
        self.btn_play.pack(side="right", padx=(0, 6))
        self.chk_people = ttk.Checkbutton(eh, text="People only",
                                          variable=self.var_people, command=self._people_toggled)
        self.chk_people.pack(side="right", padx=(0, 16))
        self.tree_ev = ttk.Treeview(mid, columns=("tick", "rec", "start", "length", "share", "seen"), show="headings",
                                    selectmode="browse")
        for col, text, w, anchor in (("tick", "Keep", 50, "center"), ("rec", "Recording", 260, "w"),
                                     ("start", "Starts at", 90, "w"), ("length", "Lasts", 70, "w"),
                                     ("share", "Picture moving", 110, "w"), ("seen", "Seen", 130, "w")):
            self.tree_ev.heading(col, text=text, anchor=anchor)
            self.tree_ev.column(col, width=w, anchor=anchor, stretch=(col == "rec"))
        sb2 = ttk.Scrollbar(mid, orient="vertical", command=self.tree_ev.yview)
        self.tree_ev.configure(yscrollcommand=sb2.set)
        self.tree_ev.grid(row=1, column=0, sticky="nsew")
        sb2.grid(row=1, column=1, sticky="ns")
        self.tree_ev.bind("<<TreeviewSelect>>", self._event_selected)
        self.tree_ev.bind("<Button-1>", self._event_click)
        self.tree_ev.bind("<Double-1>", self._event_double)
        self.tree_ev.bind("<space>", self._event_space)
        self.tree_ev.bind("<Return>", lambda e: self.play_selected())

        pv = ttk.Frame(mid)
        pv.grid(row=1, column=2, sticky="n", padx=(12, 0))
        self.canvas = tk.Canvas(pv, width=PREVIEW_W, height=PREVIEW_H, highlightthickness=1, bd=0)
        self.canvas.pack()
        ttk.Label(pv, textvariable=self.var_preview, anchor="w", justify="left",
                  wraplength=PREVIEW_W).pack(fill="x", pady=(6, 0))

        # 4 - how clips are cut, and Export
        cf = ttk.Frame(root)
        cf.grid(row=5, column=0, sticky="ew", pady=(10, 0), **pad)
        ttk.Label(cf, text="Keep").pack(side="left")
        self.spn_before = ttk.Spinbox(cf, from_=0, to=120, width=4, textvariable=self.var_before, command=self._regroup_soon)
        self.spn_before.pack(side="left", padx=4)
        ttk.Label(cf, text="s before and").pack(side="left")
        self.spn_after = ttk.Spinbox(cf, from_=0, to=120, width=4, textvariable=self.var_after, command=self._regroup_soon)
        self.spn_after.pack(side="left", padx=4)
        ttk.Label(cf, text="s after.  One event if less than").pack(side="left")
        self.spn_gap = ttk.Spinbox(cf, from_=0, to=600, width=4, textvariable=self.var_gap, command=self._regroup_soon)
        self.spn_gap.pack(side="left", padx=4)
        ttk.Label(cf, text="s apart.").pack(side="left")
        for spn in (self.spn_before, self.spn_after, self.spn_gap):
            spn.bind("<KeyRelease>", self._regroup_soon)
            spn.bind("<FocusOut>", self._regroup_soon)
        xf = ttk.Frame(root)
        xf.grid(row=6, column=0, sticky="ew", pady=(10, 12), **pad)
        self.btn_export = ttk.Button(xf, text="Export ticked clips", style="Accent.TButton", command=self.start_export)
        self.btn_export.pack(side="left")
        self.btn_open = ttk.Button(xf, text="Open clips folder", command=self.open_output)
        self.btn_open.pack(side="left", padx=(6, 16))
        self.chk_join = ttk.Checkbutton(xf, text="Also one joined video per recording", variable=self.var_join)
        self.chk_join.pack(side="left", padx=(0, 16))
        self.chk_copy = ttk.Checkbutton(xf, text="No re-encode (faster, may start a second or two early)",
                                        variable=self.var_copy)
        self.chk_copy.pack(side="left")

    # ---------------------------------------------------------------- theme
    def set_theme(self, name, save=True):
        self.palette = c = theme.apply(self.root, name)
        self.s["theme"] = c["name"]
        self.s["dark"] = c["is_dark"]
        self.var_theme.set(c["name"])
        self.btn_theme.configure(text=f"Theme: {theme.short_label(theme.next_theme(c['name']))}")
        self.canvas.configure(bg=c["code"], highlightbackground=c["border"], highlightcolor=c["border"])
        self._draw_preview()
        if save:
            self.save_settings()

    def _cycle_theme(self, event=None):
        self.set_theme(theme.next_theme(self.palette["name"]))
        return "break"

    # ----------------------------------------------------------- recordings
    def _start_dir(self):
        d = self.s.get("last_dir") or ""
        return d if d and os.path.isdir(d) else os.path.expanduser("~")

    def add_files(self):
        if self.busy:
            return
        pats = " ".join("*" + e for e in core.VIDEO_EXTS)
        if sys.platform != "darwin":
            pats += " " + " ".join("*" + e.upper() for e in core.VIDEO_EXTS)
        names = filedialog.askopenfilenames(parent=self.root, title="Add recordings", initialdir=self._start_dir(),
                                            filetypes=[("Recordings and video", pats), ("All files", "*")])
        if names:
            self.s["last_dir"] = os.path.dirname(names[0])
            self.add_paths(list(names))

    def add_folder(self):
        if self.busy:
            return
        d = filedialog.askdirectory(parent=self.root, title="Add every recording in a folder", initialdir=self._start_dir())
        if d:
            self.s["last_dir"] = d
            self.add_paths([d])

    def add_paths(self, paths):
        """Files and folders -> the list. Reading what each file is happens off the Tk thread."""
        if self.busy:
            return
        files = []
        for p in paths:
            if os.path.isdir(p):
                files += core.find_videos(p)
            elif os.path.isfile(p):
                files.append(p)
        files = [os.path.abspath(f) for f in files]
        new = [f for f in dict.fromkeys(files) if f not in self.infos]
        if not new:
            self.status("Nothing new to add." if files else "No recordings found there.")
            return
        for f in new:
            self.recs.append(f)
            self.infos[f] = None
            self.tree_rec.insert("", "end", iid=f, text=os.path.basename(f), values=("", "", "reading..."))
        self.status(f"{len(new)} recording(s) added.")
        self.save_settings()
        self._refresh_buttons()

        def work():
            for f in new:
                info = core.probe(f, self.ffmpeg)
                self.post(lambda f=f, info=info: self._probed(f, info))
        threading.Thread(target=work, daemon=True).start()

    def _probed(self, path, info):
        if path not in self.infos:
            return
        self.infos[path] = info
        if not self.tree_rec.exists(path) or path in self.scans:
            return
        if info.error:
            self.tree_rec.item(path, values=(core.human_size(info.size), "", info.error))
        else:
            kind = ("raw " + ("H.265" if info.fmt == "hevc" else "H.264") if info.raw
                    else "recorder file" if info.fmt == "hxvs" else info.fmt.split(",")[0])
            length = core.clock(info.duration) if info.duration else ""
            self.tree_rec.item(path, values=(core.human_size(info.size), length,
                                             f"{kind}, {info.width} x {info.height} - not scanned yet"))

    def remove_selected(self):
        if self.busy:
            return
        for path in self.tree_rec.selection():
            self.tree_rec.delete(path)
            self.recs.remove(path)
            self.infos.pop(path, None)
            self.scans.pop(path, None)
        self._show_events()
        self._refresh_buttons()

    def clear(self):
        if self.busy:
            return
        self.tree_rec.delete(*self.tree_rec.get_children())
        self.recs, self.infos, self.scans = [], {}, {}
        self._show_events()
        self.bar.configure(value=0)
        self.status("Add recordings, then Scan.")
        self._refresh_buttons()

    # ----------------------------------------------------------------- scan
    def _set_busy(self, busy):
        self.busy = busy
        self._refresh_buttons()

    def _refresh_buttons(self):
        idle = "disabled" if self.busy else "normal"
        for b in (self.btn_files, self.btn_folder, self.btn_remove, self.btn_clear, self.cmb_sens, self.cmb_fps):
            b.configure(state=("readonly" if b in (self.cmb_sens, self.cmb_fps) and not self.busy else idle))
        self.btn_scan.configure(state="normal" if (not self.busy and self.recs and self.ffmpeg) else "disabled")
        self.btn_stop.configure(state="normal" if self.busy else "disabled")
        ticked = any(e.ticked for e in self.events)
        self.btn_export.configure(state="normal" if (not self.busy and ticked) else "disabled")
        can_play = self._selected_event() is not None and not self._playing and (not self.busy or self._scanning)
        self.btn_play.configure(state="normal" if can_play else "disabled")
        self.chk_people.configure(state="disabled" if (self.busy and not self._scanning) else "normal")
        for b in (self.btn_all, self.btn_none):
            b.configure(state="normal" if self.events else "disabled")

    def _scan_setting_changed(self, event=None):
        self._read_options()
        self.save_settings()
        if self.scans:
            self.status("That setting is used the next time you press Scan.")

    def stop_work(self):
        if self.busy:
            self.stop.set()
            self.status("Stopping...")

    def _detector(self):
        """The people detector, or None with the reason shown. Worker threads may call this."""
        if self._det is None:
            self._det = people.Detector()
        return self._det

    def start_scan(self):
        if self.busy or not self.recs:
            return
        opts = self._read_options()
        self.save_settings()
        todo = list(self.recs)
        self.stop.clear()
        self._scanning = True
        self._set_busy(True)
        self.bar.configure(value=0)
        for p in todo:
            self.scans.pop(p, None)
        self._show_events()
        join = max(opts["gap"], opts["before"] + opts["after"])

        def look(events):
            """Have the detector look at events, if People only is on."""
            if not self.var_people_on:
                return
            try:
                people.classify(events, self._detector(), self.ffmpeg, cancel=self.stop.is_set)
            except core.Cancelled:
                raise
            except Exception as e:
                core.log_line("people detection failed: " + repr(e))
                self.var_people_on = False
                self.post(lambda e=e: self._people_failed(str(e)))

        def work():
            try:
                for k, path in enumerate(todo):
                    name = os.path.basename(path)
                    self.post(lambda path=path: self._rec_result(path, "scanning..."))

                    def prog(frac, k=k, name=name):
                        whole = (k + (frac or 0.0)) / len(todo)
                        pct = f"{int((frac or 0) * 100)}%" if frac is not None else "working"
                        self.post(lambda: (self.bar.configure(value=int(whole * 1000)),
                                           self.status(f"Scanning {name} ({k + 1} of {len(todo)}) - {pct}")))

                    def partial(res, pos, path=path):
                        # what is certain so far: events that ended long enough ago not to grow
                        done = [e for e in core.build_events(res, opts) if e.end + join < pos]
                        look(done)
                        self.post(lambda: self._partial(path, res, done))
                    info = self.infos.get(path) or core.probe(path, self.ffmpeg)
                    res = core.scan(path, opts, progress=prog, cancel=self.stop.is_set, ffmpeg=self.ffmpeg,
                                    info=info, partial=partial)
                    if not res.error:
                        look(res.events)
                    self.post(lambda path=path, res=res: self._scanned(path, res))
                self.post(lambda: self._scan_finished(False))
            except core.Cancelled:
                self.post(lambda: self._scan_finished(True))
            except Exception as e:
                core.log_line("scan failed: " + repr(e))
                self.post(lambda e=e: (self._scan_finished(True), self.status("Scan failed: " + str(e))))
        self.var_people_on = bool(self.var_people.get())
        threading.Thread(target=work, daemon=True).start()

    def _partial(self, path, res, events):
        """Events found so far in the recording still being read."""
        if path not in self.infos or not self._scanning or path in self.scans:
            return
        self._live = (path, res, events)
        self._show_events()

    def _people_failed(self, why):
        self.var_people.set(False)
        self.s["people_only"] = False
        self.status("People only is off: " + why)
        self._show_events()

    def _rec_result(self, path, text):
        if self.tree_rec.exists(path):
            vals = list(self.tree_rec.item(path, "values")) or ["", "", ""]
            vals[2] = text
            self.tree_rec.item(path, values=vals)
            self.tree_rec.see(path)

    def _scanned(self, path, res):
        if path not in self.infos:
            return
        self.scans[path] = res
        self.infos[path] = res.info
        self._live = None
        if self.tree_rec.exists(path):
            n = len(res.events)
            text = res.error or (f"{n} event{'s' if n != 1 else ''}" if n else "no movement")
            self.tree_rec.item(path, values=(core.human_size(res.info.size),
                                             core.clock(res.duration) if res.duration and not res.error else "", text))
        self._show_events()

    def _scan_finished(self, stopped):
        self._scanning = False
        self._live = None
        self._set_busy(False)
        self.bar.configure(value=0 if stopped else 1000)
        for p in self.recs:
            if p not in self.scans:
                self._rec_result(p, "not scanned")
        n = len(self.events)
        secs = sum(e.length for e in self.events)
        total = sum(s.duration or 0 for s in self.scans.values() if not s.error)
        hid = f" {self._hidden} with no person in them are hidden." if self._hidden else ""
        if stopped:
            self.status(f"Stopped. {n} event(s) found so far.{hid}")
        elif n:
            self.status(f"{n} event(s): {core.clock(secs)} of movement in {core.clock(total)} of footage.{hid} "
                        "Click one to see it, double-click to play it.")
        elif self._hidden:
            self.status(f"Movement found, but no people:{hid} Untick People only to see them.")
        else:
            self.status(f"No movement found in {core.clock(total)} of footage. Try a higher sensitivity.")

    # --------------------------------------------------------------- events
    def _regroup_soon(self, event=None):
        if self._regroup_job:
            self.root.after_cancel(self._regroup_job)
        self._regroup_job = self.root.after(350, self._regroup)

    def _regroup(self):
        self._regroup_job = None
        if self.busy:
            return
        before = (self.s.get("before"), self.s.get("after"), self.s.get("gap"), self.s.get("ignore_busy"))
        opts = self._read_options()
        if before == (opts["before"], opts["after"], opts["gap"], opts["ignore_busy"]):
            return
        self.save_settings()
        if not self.scans:
            return
        for path, res in self.scans.items():
            if not res.error:
                core.build_events(res, opts)
                n = len(res.events)
                self._rec_result(path, f"{n} event{'s' if n != 1 else ''}" if n else "no movement")
        todo = [e for res in self.scans.values() if not res.error for e in res.events if e.seen is None]
        if self.var_people.get() and todo and not people.unavailable():
            self._classify(todo)
            return
        self._show_events()
        self.status(f"{len(self.events)} event(s) with those settings.")

    @staticmethod
    def _iid(ev):
        return f"{ev.path}\t{ev.start:.2f}"

    def _show_events(self):
        """Bring the list into line with what has been scanned. Rows are added,
        changed and removed in place, never cleared and refilled, so the
        scroll position, the selection and the ticks stay put while a scan
        keeps adding to it."""
        tree = self.tree_ev
        unticked = {self._iid(e) for e in self.events if not e.ticked}
        only_people = bool(self.var_people.get())
        self.events = []
        self.by_iid = {}
        self._hidden = 0
        live = self._live
        for path in self.recs:
            res = self.scans.get(path)
            if res is not None and not res.error:
                found = res.events
            elif live and live[0] == path:
                found = live[2]
            else:
                continue
            for ev in found:
                if only_people and not people.has_person(ev):
                    self._hidden += 1
                    continue
                iid = self._iid(ev)
                ev.ticked = iid not in unticked
                self.events.append(ev)
                self.by_iid[iid] = ev
        for iid in tree.get_children():
            if iid not in self.by_iid:
                tree.delete(iid)
        have = list(tree.get_children())
        for k, ev in enumerate(self.events):
            iid = self._iid(ev)
            row = self._event_row(ev)
            if k < len(have) and have[k] == iid:
                if tuple(tree.item(iid, "values")) != tuple(str(v) for v in row):
                    tree.item(iid, values=row)
            elif tree.exists(iid):
                tree.move(iid, "", k)
                tree.item(iid, values=row)
                have = list(tree.get_children())
            else:
                tree.insert("", k, iid=iid, values=row)
                have.insert(k, iid)
        text = f"Movement found ({len(self.events)})" if self.events else "Movement found"
        if self._hidden:
            text += f", {self._hidden} with no person hidden"
        self.lbl_events.configure(text=text)
        sel = self._selected_event()
        if sel is not None:
            if self._preview_ev is not None and self._iid(self._preview_ev) == self._iid(sel):
                self._preview_ev = sel                          # same event: leave the picture alone
        else:
            self._preview_ev = None
            self._preview_img = None
            self.var_preview.set("")
            self._draw_preview()
        self._refresh_buttons()

    def _people_toggled(self):
        """People only ticked or unticked."""
        if not self.var_people.get():
            self.s["people_only"] = False
            self.var_people_on = False
            self.save_settings()
            self._show_events()
            if not self.busy:
                self.status(f"{len(self.events)} event(s), people or not.")
            return
        why = people.packages_missing()
        if why:
            self.var_people.set(False)
            messagebox.showinfo(core.APP_NAME, "People only cannot run here: " + why + ".\n\n"
                                "The built app carries what it needs. From source, run.command / run.bat install it "
                                "the first time; delete the .venv folder in app and run it again.", parent=self.root)
            return
        if not people.model_path():
            if self.busy or not messagebox.askyesno(
                    core.APP_NAME, "People only needs its detector, a 20 MB file, downloaded once from GitHub "
                    "(YOLOX-Tiny). Everything after that happens on this computer.\n\nDownload it now?",
                    parent=self.root):
                self.var_people.set(False)
                return
            self._fetch_model()
            return
        self.s["people_only"] = True
        self.var_people_on = True
        self.save_settings()
        todo = [e for res in self.scans.values() if not res.error for e in res.events if e.seen is None]
        if not todo or self.busy:
            self._show_events()
            if self.busy:
                self.status("People only applies to what is found from here on; the rest is checked when the scan ends.")
            return
        self._classify(todo)

    def _fetch_model(self):
        self.stop.clear()
        self._set_busy(True)
        self.status("Downloading the people detector (20 MB)...")

        def work():
            try:
                people.fetch_model(progress=lambda f: self.post(lambda: self.bar.configure(value=int(f * 1000))))
                self.post(lambda: (self._set_busy(False), self.var_people.set(True), self._people_toggled()))
            except Exception as e:
                self.post(lambda e=e: (self._set_busy(False), self.var_people.set(False),
                                       self.status("People only is off: " + str(e))))
        threading.Thread(target=work, daemon=True).start()

    def _classify(self, todo):
        """Have the detector look at events already found (People only switched on after a scan)."""
        self.stop.clear()
        self._set_busy(True)
        self.bar.configure(value=0)

        def prog(done, total):
            self.post(lambda: (self.bar.configure(value=int(1000 * done / max(1, total))),
                               self.status(f"Looking for people in event {min(done + 1, total)} of {total}")))

        def work():
            try:
                people.classify(todo, self._detector(), self.ffmpeg, progress=prog, cancel=self.stop.is_set)
                self.post(lambda: (self._set_busy(False), self._show_events(), self.status(
                    f"{len(self.events)} event(s) with a person in them; {self._hidden} without are hidden.")))
            except core.Cancelled:
                self.post(lambda: (self._set_busy(False), self._show_events(), self.status("Stopped.")))
            except Exception as e:
                core.log_line("people detection failed: " + repr(e))
                self.post(lambda e=e: (self._set_busy(False), self._people_failed(str(e))))
        threading.Thread(target=work, daemon=True).start()

    def _event_row(self, ev):
        share = "all of it" if ev.bbox is None else (f"{ev.share * 100:.1f}%" if ev.share < 0.1 else f"{ev.share * 100:.0f}%")
        length = f"{ev.length:.0f} s" if ev.length < 120 else core.clock(ev.length)
        return (TICK if ev.ticked else NOTICK, os.path.basename(ev.path), core.clock(ev.start), length, share,
                people.label(ev.seen))

    def _selected_event(self):
        sel = self.tree_ev.selection()
        return self.by_iid.get(sel[0]) if sel else None

    def _toggle(self, iid):
        ev = self.by_iid.get(iid)
        if ev is None:
            return
        ev.ticked = not ev.ticked
        self.tree_ev.item(iid, values=self._event_row(ev))
        self._refresh_buttons()

    def _event_click(self, event):
        if self.tree_ev.identify_region(event.x, event.y) == "cell" and self.tree_ev.identify_column(event.x) == "#1":
            iid = self.tree_ev.identify_row(event.y)
            if iid:
                self._toggle(iid)

    def _event_space(self, event):
        sel = self.tree_ev.selection()
        if sel:
            self._toggle(sel[0])
        return "break"

    def _event_double(self, event):
        if self.tree_ev.identify_region(event.x, event.y) == "cell" and self.tree_ev.identify_column(event.x) != "#1":
            self.play_selected()

    def tick_all(self, on):
        for iid, ev in self.by_iid.items():
            ev.ticked = on
            self.tree_ev.item(iid, values=self._event_row(ev))
        self._refresh_buttons()

    def _event_selected(self, event=None):
        ev = self._selected_event()
        self._refresh_buttons()
        if ev is None or (self._preview_ev is not None and self._iid(ev) == self._iid(self._preview_ev)):
            return
        self._preview_ev = ev
        self._preview_gen += 1
        gen = self._preview_gen
        self.var_preview.set(f"{os.path.basename(ev.path)} at {core.clock(ev.peak)} - loading...")

        def work():
            png = core.preview_png(ev, PREVIEW_W, self.ffmpeg, height=PREVIEW_H)
            self.post(lambda: self._preview_ready(gen, ev, png))
        threading.Thread(target=work, daemon=True).start()

    def _preview_ready(self, gen, ev, png):
        if gen != self._preview_gen:
            return
        self._preview_img = None
        if png:
            try:
                self._preview_img = tk.PhotoImage(data=base64.b64encode(png))
            except tk.TclError:
                self._preview_img = None
        where = ("the whole picture changed" if ev.bbox is None else
                 "the box is where it moved" if len(ev.boxes) < 2 else f"{len(ev.boxes)} things moving, a box on each")
        self.var_preview.set(f"{os.path.basename(ev.path)} at {core.clock(ev.peak)} - {where}"
                             if self._preview_img else "No picture could be read at that point.")
        self._draw_preview()

    def _draw_preview(self):
        c = self.canvas
        c.delete("all")
        img, ev = self._preview_img, self._preview_ev
        if not img or ev is None:
            c.create_text(PREVIEW_W // 2, PREVIEW_H // 2, fill=self.palette["dim"], font=(self.ui, 10),
                          text="Click an event to see it")
            return
        w, h = img.width(), img.height()
        x0, y0 = (PREVIEW_W - w) // 2, (PREVIEW_H - h) // 2
        c.create_image(x0, y0, image=img, anchor="nw")
        for bx0, by0, bx1, by1 in ev.boxes:
            for colour, width in (("#000000", 4), (self.palette["warn"], 2)):
                c.create_rectangle(x0 + bx0 * w - 2, y0 + by0 * h - 2, x0 + bx1 * w + 2, y0 + by1 * h + 2,
                                   outline=colour, width=width)

    # --------------------------------------------------------------- export
    def choose_save_dir(self):
        d = filedialog.askdirectory(parent=self.root, title="Default save folder (clips go in a Vigil folder inside it)",
                                    initialdir=core.default_save_dir(self.s))
        if d:
            self.s["save_dir"] = d
            self.save_settings()
            self.status("Clips will be saved in " + core.output_dir(self.s))

    def reset_save_dir(self):
        self.s["save_dir"] = ""
        self.save_settings()
        self.status("Clips will be saved in " + core.output_dir(self.s))

    def open_output(self):
        d = core.output_dir(self.s)
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
        if not core.open_path(d):
            self.status("Clips folder: " + d)

    def start_export(self, only=None, then_open=False):
        if self.busy:
            return
        events = [only] if only is not None else [e for e in self.events if e.ticked]
        if not events:
            return
        opts = self._read_options()
        if only is not None:
            opts = dict(opts, join=False)
        self.save_settings()
        out_root = core.output_dir(self.s)
        self.stop.clear()
        self._set_busy(True)
        self.bar.configure(value=0)

        def prog(done, total, name):
            self.post(lambda: (self.bar.configure(value=int(1000 * done / max(1, total))),
                               self.status(f"Writing {name} ({min(done + 1, total)} of {total})") if name else None))

        def work():
            try:
                written, failed = core.export_events(events, opts, out_root, progress=prog,
                                                     cancel=self.stop.is_set, ffmpeg=self.ffmpeg)
                self.post(lambda: self._exported(written, failed, out_root, then_open))
            except core.Cancelled:
                self.post(lambda: (self._set_busy(False), self.bar.configure(value=0), self.status("Stopped.")))
            except Exception as e:
                core.log_line("export failed: " + repr(e))
                self.post(lambda e=e: (self._set_busy(False), self.status("Export failed: " + str(e))))
        threading.Thread(target=work, daemon=True).start()

    def _exported(self, written, failed, out_root, then_open):
        self._set_busy(False)
        self.bar.configure(value=1000)
        for name, err in failed:
            core.log_line(f"export: {name}: {err}")
        if then_open and written:
            core.open_path(written[0])
            self.status("Playing " + written[0])
            return
        text = f"{len(written)} file(s) saved in {out_root}"
        if failed:
            text += f" - {len(failed)} failed"
            messagebox.showwarning(core.APP_NAME, f"{len(failed)} clip(s) could not be written.\n\n"
                                   + "\n".join(f"{n}: {e}" for n, e in failed[:8]), parent=self.root)
        self.status(text)

    def play_selected(self):
        """Cut the selected event to a file and open it. Works while a scan is running."""
        ev = self._selected_event()
        if ev is None or self._playing or (self.busy and not self._scanning):
            return
        if not self._scanning:
            self.start_export(only=ev, then_open=True)
            return
        opts = dict(self._read_options(), join=False)
        out = os.path.join(core.output_dir(self.s), core._safe_folder(ev.path), core.clip_name(ev, opts))
        self._playing = True
        self._refresh_buttons()

        def done(err):
            self._playing = False
            self._refresh_buttons()
            if err:
                self.var_preview.set("That clip could not be written: " + err)
            else:
                core.open_path(out)

        def work():
            try:
                err = core.export_clip(ev, opts, out, self.ffmpeg)
            except Exception as e:
                err = str(e)
            self.post(lambda: done(err))
        threading.Thread(target=work, daemon=True).start()

    # ----------------------------------------------------------------- misc
    def show_help(self):
        messagebox.showinfo(f"{core.APP_NAME} {core.VERSION}", HELP, parent=self.root)

    def quit(self):
        self._closing = True
        self.stop.set()
        try:
            self._read_options()
            self.s["window"] = self.root.geometry()
        except tk.TclError:
            pass
        self.save_settings()
        self.root.destroy()


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    paths = [a for a in argv if not a.startswith("-") and os.path.exists(a)]
    root = tk.Tk()
    App(root, paths=paths)
    root.mainloop()


if __name__ == "__main__":
    main()
