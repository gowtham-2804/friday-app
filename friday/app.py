"""The FRIDAY app window: dark trading-desk dashboard + log + command box.

Layout (matches the desk photos): cyan FRIDAY wordmark with "watching: …",
status badges top-right (running / paper mode / kill switch / voice / Menu),
five tabs — Overview (per-market cards, summary line, sentiment-experiment
bars), Agents, Positions and stop-losses, Scoreboard vs holding, Alerts —
and the FRIDAY chat log with a command box pinned at the bottom.

All numbers come from the snapshot's ``ui`` dict (``friday/viewmodel.py``),
so this window always matches the browser dashboard. Closing with X
minimises to the taskbar; quit from the Menu button.
"""

from __future__ import annotations

import queue
import tkinter as tk
from datetime import UTC, datetime
from tkinter import ttk

from .appstate import AppState
from .viewmodel import MARKET_ORDER, fit_window_size, fmt_ts, ui_from_snapshot

# ---- palette (dark desk theme) ----
BG = "#14171c"        # window background
PANEL = "#1b1f27"     # cards / table background
PANEL2 = "#232936"    # raised controls, headings
TRACK = "#20252f"     # tab bar / table header
LINE = "#2c3342"
TEXT = "#e8ecf2"
MUTED = "#9aa6b8"
CYAN = "#38bdf0"
GREEN = "#35d465"
GREEN_BAR = "#2bd968"
RED = "#f0554d"
AMBER = "#f5b544"
BADGE_OK_BG = "#14301e"
BADGE_BAD_BG = "#3a1719"
FONT = "Segoe UI"


class FridayApp:
    def __init__(self, root: tk.Tk, source, assistant, voice, events: queue.Queue,
                 on_quit, minimized: bool = False, state: AppState | None = None,
                 summon_path: str = ""):
        self.root = root
        self.source = source
        self.assistant = assistant
        self.voice = voice
        self.events = events
        self.on_quit = on_quit
        self.state = state
        self.summon_path = summon_path
        self._minimized = minimized
        self._snap: dict | None = None
        self._ui: dict | None = None
        self._last_err = ""
        # Capture the previous visit BEFORE the first refresh touches state,
        # so the welcome-back line can report the gap (photo 3).
        self._prev_active = state.last_active if state else ""

        root.title("FRIDAY")
        # Fit the window to the screen: a fixed 1100x760 can spill below a
        # scaled/small display and hide the chat command box at the bottom.
        win_w, win_h = fit_window_size(root.winfo_screenwidth(),
                                       root.winfo_screenheight())
        root.geometry(f"{win_w}x{win_h}")
        root.minsize(min(880, win_w), min(560, win_h))
        root.configure(bg=BG)

        self._style()
        self._build_header()
        # Build (and pack) the chat BEFORE the tabs notebook: tk.pack
        # allocates parcels in pack order, so the notebook's expand must
        # not be packed first or it starves the chat log of height and
        # FRIDAY's replies become invisible ("chat not responding").
        self._build_chat()
        self._build_tabs()
        self.entry.focus_set()

        root.protocol("WM_DELETE_WINDOW", self._on_close_x)

        self._refresh()
        self._greet()
        self._poll_loop()
        if minimized:
            self._minimize()

    # ------------------------------------------------------------------ style

    def _style(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=TRACK, foreground=MUTED,
                        padding=(16, 7), font=(FONT, 10), borderwidth=0)
        style.map("TNotebook.Tab",
                  background=[("selected", "#262d3b")],
                  foreground=[("selected", CYAN), ("active", TEXT)])
        style.configure("Treeview", background=PANEL, fieldbackground=PANEL,
                        foreground=TEXT, rowheight=26, font=(FONT, 10),
                        borderwidth=0, relief="flat")
        style.configure("Treeview.Heading", background=PANEL2, foreground=MUTED,
                        font=(FONT, 9, "bold"), relief="flat", padding=(8, 5))
        style.map("Treeview", background=[("selected", "#2b3548")],
                  foreground=[("selected", TEXT)])
        style.configure("Vertical.TScrollbar", background=PANEL2, troughcolor=PANEL,
                        arrowcolor=MUTED)

    # ----------------------------------------------------------------- header

    def _pill(self, parent, text: str) -> tk.Label:
        lbl = tk.Label(parent, text=text, font=(FONT, 9, "bold"),
                       bg=PANEL2, fg=MUTED, padx=10, pady=3)
        lbl.pack(side=tk.LEFT, padx=(6, 0))
        return lbl

    def _build_header(self) -> None:
        head = tk.Frame(self.root, bg=BG)
        head.pack(fill=tk.X, padx=14, pady=(12, 8))
        self.header = tk.Label(head, text="FRIDAY", font=(FONT, 26, "bold"),
                               fg=CYAN, bg=BG)
        self.header.pack(side=tk.LEFT)
        self.watching_var = tk.StringVar(value="watching: this PC")
        tk.Label(head, textvariable=self.watching_var, font=(FONT, 11),
                 fg=MUTED, bg=BG).pack(side=tk.LEFT, padx=(12, 0), pady=(10, 0))

        badges = tk.Frame(head, bg=BG)
        badges.pack(side=tk.RIGHT)
        self.badge_run = self._pill(badges, "● FRIDAY …")
        self.badge_paper = self._pill(badges, "PAPER MODE")
        # Kill-switch badge doubles as its toggle button.
        self.badge_kill = tk.Button(badges, text="kill switch: …", command=self._toggle_kill,
                                    font=(FONT, 9, "bold"), bg=PANEL2, fg=RED,
                                    activebackground=BADGE_BAD_BG, activeforeground=RED,
                                    relief=tk.FLAT, padx=10, pady=3, cursor="hand2",
                                    highlightthickness=0, bd=0)
        self.badge_kill.pack(side=tk.LEFT, padx=(6, 0))
        self.badge_voice = self._pill(badges, "voice: …")
        self.menu_btn = tk.Button(badges, text="Menu", command=self._popup_menu,
                                 font=(FONT, 9, "bold"), bg=PANEL2, fg=TEXT,
                                 activebackground="#2b3548", activeforeground=TEXT,
                                 relief=tk.FLAT, padx=12, pady=3, cursor="hand2",
                                 highlightthickness=0, bd=0)
        self.menu_btn.pack(side=tk.LEFT, padx=(6, 0))
        self.status_var = tk.StringVar(value="starting…")

    def _popup_menu(self) -> None:
        menu = tk.Menu(self.root, tearoff=0, bg=PANEL2, fg=TEXT,
                       activebackground="#2b3548", activeforeground=TEXT,
                       bd=0, relief=tk.FLAT, font=(FONT, 10))
        menu.add_command(label="Brief me", command=self._brief)
        menu.add_command(label="Refresh now", command=self._refresh)
        menu.add_separator()
        menu.add_command(label="Toggle kill switch", command=self._toggle_kill)
        menu.add_separator()
        menu.add_command(label="Quit FRIDAY", command=self._quit)
        try:
            x = self.menu_btn.winfo_rootx()
            y = self.menu_btn.winfo_rooty() + self.menu_btn.winfo_height()
            menu.post(x, y)
        except tk.TclError:
            pass

    # ------------------------------------------------------------------- tabs

    def _tree(self, parent, cols) -> ttk.Treeview:
        """Dark Treeview with scrollbar. cols = [(key, heading, width), …]"""
        frame = tk.Frame(parent, bg=PANEL)
        frame.pack(fill=tk.BOTH, expand=True, padx=12, pady=12)
        tree = ttk.Treeview(frame, columns=[c[0] for c in cols], show="headings",
                            style="Treeview", selectmode="browse")
        for key, heading, width in cols:
            tree.heading(key, text=heading)
            tree.column(key, width=width, anchor=tk.W, stretch=True)
        scroll = ttk.Scrollbar(frame, orient=tk.VERTICAL, command=tree.yview,
                               style="Vertical.TScrollbar")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        tree.tag_configure("up", foreground=GREEN)
        tree.tag_configure("down", foreground=RED)
        tree.tag_configure("warn", foreground=AMBER)
        tree.tag_configure("dim", foreground=MUTED)
        return tree

    def _build_tabs(self) -> None:
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 4))

        # ---- Overview ----
        self.tab_overview = tk.Frame(self.notebook, bg=BG)
        cards = tk.Frame(self.tab_overview, bg=BG)
        cards.pack(fill=tk.X, padx=12, pady=(12, 4))
        cards.columnconfigure(0, weight=1)
        cards.columnconfigure(1, weight=1)
        self.market_cards: dict[str, dict] = {}
        for i, code in enumerate(MARKET_ORDER):
            card = tk.Frame(cards, bg="#20252f", highlightbackground=LINE,
                            highlightthickness=1)
            card.grid(row=i // 2, column=i % 2, sticky="nsew", padx=6, pady=6)
            title = tk.Label(card, text=code, font=(FONT, 11), fg=MUTED, bg="#20252f")
            title.pack(anchor=tk.W, padx=14, pady=(10, 0))
            value = tk.Label(card, text="-", font=(FONT, 24, "bold"), fg=TEXT, bg="#20252f")
            value.pack(anchor=tk.W, padx=14)
            sub = tk.Label(card, text="", font=(FONT, 10), fg=TEXT, bg="#20252f")
            sub.pack(anchor=tk.W, padx=14)
            sub2 = tk.Label(card, text="", font=(FONT, 9), fg=MUTED, bg="#20252f")
            sub2.pack(anchor=tk.W, padx=14, pady=(0, 10))
            self.market_cards[code] = {"title": title, "value": value, "sub": sub, "sub2": sub2}

        self.summary_var = tk.StringVar(value="")
        tk.Label(self.tab_overview, textvariable=self.summary_var, font=(FONT, 11),
                 fg=TEXT, bg=BG, anchor=tk.W, wraplength=1020, justify=tk.LEFT).pack(
                     fill=tk.X, padx=18, pady=(6, 10))

        exp_panel = tk.Frame(self.tab_overview, bg="#20252f",
                             highlightbackground=LINE, highlightthickness=1)
        exp_panel.pack(fill=tk.X, padx=12, pady=(0, 12))
        self.exp_title_var = tk.StringVar(value="Sentiment experiment: collecting evidence")
        tk.Label(exp_panel, textvariable=self.exp_title_var, font=(FONT, 11, "bold"),
                 fg=TEXT, bg="#20252f").pack(anchor=tk.W, padx=14, pady=(10, 4))
        self.exp_bars: dict[str, dict] = {}
        for key, label in (("bullish_cases", "Bullish cases"),
                           ("bearish_cases", "Bearish cases"),
                           ("closed_trades", "Closed trades")):
            row = tk.Frame(exp_panel, bg="#20252f")
            row.pack(fill=tk.X, padx=14, pady=3)
            tk.Label(row, text=label, font=(FONT, 10), fg=TEXT, bg="#20252f",
                     width=16, anchor=tk.W).pack(side=tk.LEFT)
            canvas = tk.Canvas(row, height=16, bg="#20252f", highlightthickness=0)
            canvas.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8)
            count = tk.Label(row, text="0 of 30", font=(FONT, 10), fg=MUTED,
                             bg="#20252f", width=10, anchor=tk.E)
            count.pack(side=tk.LEFT)
            self.exp_bars[key] = {"canvas": canvas, "count": count}
        tk.Frame(exp_panel, bg="#20252f", height=8).pack()
        self.notebook.add(self.tab_overview, text="Overview")

        # ---- Agents ----
        self.tab_agents = tk.Frame(self.notebook, bg=BG)
        self.agents_tree = self._tree(self.tab_agents, [
            ("agent", "Agent", 230), ("status", "Status", 90), ("runs", "Runs", 70),
            ("skipped", "Skipped", 70), ("last", "Last run", 130), ("detail", "Detail", 360)])
        self.notebook.add(self.tab_agents, text="Agents")

        # ---- Positions and stop-losses ----
        self.tab_positions = tk.Frame(self.notebook, bg=BG)
        self.positions_tree = self._tree(self.tab_positions, [
            ("market", "Market", 70), ("stock", "Stock", 110), ("qty", "Qty", 60),
            ("bought", "Bought at", 110), ("now", "Price now", 110),
            ("stop", "Stop-loss", 110), ("above", "Above stop", 110),
            ("unreal", "Unrealized", 150)])
        self.tree = self.positions_tree  # legacy alias
        self.notebook.add(self.tab_positions, text="Positions and stop-losses")

        # ---- Scoreboard vs holding ----
        self.tab_scoreboard = tk.Frame(self.notebook, bg=BG)
        self.score_tree = self._tree(self.tab_scoreboard, [
            ("market", "Market", 200), ("friday", "FRIDAY P&L", 180),
            ("hold", "Buy-&-hold benchmark", 220), ("symbols", "Symbols", 120)])
        self.journal_var = tk.StringVar(value="")
        tk.Label(self.tab_scoreboard, textvariable=self.journal_var, font=(FONT, 10),
                 fg=TEXT, bg=BG, anchor=tk.W).pack(fill=tk.X, padx=18, pady=(0, 6))
        self.journal_tree = self._tree(self.tab_scoreboard, [
            ("market", "Market", 200), ("trades", "Closed trades (30d)", 170),
            ("wins", "Wins", 90), ("winrate", "Win rate", 110), ("pnl", "P&L", 160)])
        self.notebook.add(self.tab_scoreboard, text="Scoreboard vs holding")

        # ---- Alerts ----
        self.tab_alerts = tk.Frame(self.notebook, bg=BG)
        self.alerts_tree = self._tree(self.tab_alerts, [
            ("level", "Level", 110), ("when", "When", 150), ("message", "Message", 700)])
        self.notebook.add(self.tab_alerts, text="Alerts")

    # ------------------------------------------------------------------- chat

    def _build_chat(self) -> None:
        # Pin the command box to the very bottom FIRST (side=BOTTOM) so it
        # stays on screen and typeable even when the window is tall; the
        # chat log sits directly above it and the tabs fill what remains.
        cmd_frame = tk.Frame(self.root, bg=BG)
        cmd_frame.pack(side=tk.BOTTOM, fill=tk.X, padx=14, pady=(0, 12))
        tk.Label(cmd_frame, text=">", font=(FONT, 12, "bold"), fg=MUTED, bg=BG).pack(side=tk.LEFT)
        self.cmd_var = tk.StringVar()
        self.entry = tk.Entry(cmd_frame, textvariable=self.cmd_var, font=(FONT, 11),
                              bg="#0b0d10", fg=TEXT, insertbackground=TEXT,
                              relief=tk.FLAT, highlightthickness=1,
                              highlightbackground=LINE, highlightcolor=CYAN)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(8, 0), ipady=5)
        self.entry.bind("<Return>", self._on_command)

        chat_frame = tk.Frame(self.root, bg=BG)
        chat_frame.pack(side=tk.BOTTOM, fill=tk.BOTH, padx=14, pady=(6, 4))
        self.log = tk.Text(chat_frame, height=7, wrap=tk.WORD, state=tk.DISABLED,
                           bg="#0e1116", fg=TEXT, font=(FONT, 10),
                           insertbackground=TEXT, relief=tk.FLAT,
                           highlightthickness=1, highlightbackground=LINE,
                           padx=10, pady=8)
        scroll = ttk.Scrollbar(chat_frame, orient=tk.VERTICAL, command=self.log.yview,
                               style="Vertical.TScrollbar")
        self.log.configure(yscrollcommand=scroll.set)
        self.log.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.log.tag_configure("friday", foreground=GREEN, font=(FONT, 10, "bold"))
        self.log.tag_configure("you", foreground=CYAN, font=(FONT, 10, "bold"))
        self.log.tag_configure("sys", foreground=MUTED)
        # The log is display-only; clicking it (or the frame around it)
        # focuses the command box so typing always lands in the entry.
        self.log.bind("<Button-1>", lambda _event: self.entry.focus_set())
        chat_frame.bind("<Button-1>", lambda _event: self.entry.focus_set())
        self.entry.focus_set()

    # --------------------------------------------------------------- log/chat

    def _append_log(self, text: str, tag: str | None = None) -> None:
        self.log.configure(state=tk.NORMAL)
        if tag:
            self.log.insert(tk.END, text.rstrip() + "\n", tag)
        else:
            self.log.insert(tk.END, text.rstrip() + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _say(self, text: str) -> None:
        """A FRIDAY chat line: green FRIDAY: prefix, plain message."""
        if not text:
            return
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, "FRIDAY: ", "friday")
        self.log.insert(tk.END, text.rstrip() + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _greet(self) -> None:
        self._say("Hello. Clap once to get my attention, then type a command "
                  "below (or speak it if speech-to-text is installed). "
                  "Try: status.")
        prev = (self._prev_active or "").strip()
        if not prev:
            return
        try:
            ts = datetime.fromisoformat(prev)
        except ValueError:
            return
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        gap = (datetime.now(UTC) - ts).total_seconds()
        if gap < 300:
            return
        from .viewmodel import human_gap

        self._say(f"Welcome back. While you were away (since {fmt_ts(prev)}), "
                  f"FRIDAY was {'watching' if self._snap and self._snap.get('alive') else 'away'} "
                  f"for {human_gap(gap)}.")
        for a in (self._snap or {}).get("alerts", [])[:3]:
            try:
                msg = str(a[3]).splitlines()[0][:120]
            except Exception:  # noqa: BLE001, S112
                continue
            self._append_log(f"Alert: {msg}", "sys")

    # --------------------------------------------------------------- commands

    def _ask(self, text: str) -> str:
        try:
            return self.assistant.ask(text) or ""
        except Exception as e:  # noqa: BLE001
            return f"Error: {e}"

    def _on_command(self, _event=None) -> None:
        text = self.cmd_var.get().strip()
        if not text:
            return
        self.cmd_var.set("")
        self._append_log(f"> {text}", "you")
        reply = self._ask(text)
        if reply:
            self._say(reply)
        self._refresh()

    def _brief(self) -> None:
        reply = self._ask("brief me")
        if reply:
            self._say(reply)

    def _toggle_kill(self) -> None:
        kill = bool((self._snap or {}).get("kill_switch")
                    or (self._ui or {}).get("kill_switch"))
        reply = self._ask("kill switch off" if kill else "kill switch on")
        if reply:
            self._say(reply)
        self._refresh()

    # ---------------------------------------------------------------- refresh

    def _voice_text(self) -> tuple[str, bool]:
        """(badge text, is-listening) from the VoiceManager object, if any."""
        if self.voice is None:
            return "voice: off", False
        if getattr(self.voice, "_stream", None) is not None:
            return "voice: on | listening | clap detection on", True
        return "voice: unavailable — run: python main.py voice-test", False

    def _refresh(self) -> None:
        try:
            snap = self.source.snapshot()
        except Exception as e:  # noqa: BLE001
            self.badge_run.configure(text="● FRIDAY NOT REACHABLE", fg="#ff6b64", bg=BADGE_BAD_BG)
            msg = f"not reachable: {e}"
            if msg != self._last_err:
                self._append_log(msg, "sys")
                self._last_err = msg
            return
        self._last_err = ""
        self._snap = snap
        try:
            ui = snap.get("ui") or ui_from_snapshot(snap)
            self._ui = ui
            self._refresh_header(snap, ui)
            self._refresh_overview(ui)
            self._refresh_agents(ui)
            self._refresh_positions(ui)
            self._refresh_scoreboard(ui)
            self._refresh_alerts(snap)
        except Exception as e:  # noqa: BLE001 # one bad section must not freeze the window
            msg = f"display refresh hiccup: {e}"
            if msg != self._last_err:
                self._append_log(msg, "sys")
                self._last_err = msg
        if self.state:
            try:
                self.state.touch()
            except Exception:  # noqa: BLE001, S110
                pass

    def _refresh_header(self, snap: dict, ui: dict) -> None:
        if snap.get("alive"):
            self.badge_run.configure(text="● FRIDAY RUNNING", fg=GREEN, bg=BADGE_OK_BG)
        else:
            self.badge_run.configure(text="● FRIDAY NOT RUNNING", fg="#ff6b64", bg=BADGE_BAD_BG)
        if ui.get("paper", True):
            self.badge_paper.configure(text="PAPER MODE", fg=GREEN, bg=BADGE_OK_BG)
        else:
            self.badge_paper.configure(text="LIVE MODE", fg="#ff6b64", bg=BADGE_BAD_BG)
        kill = bool(snap.get("kill_switch") or ui.get("kill_switch"))
        self.badge_kill.configure(text=f"kill switch: {'ON' if kill else 'off'}",
                                  fg="#ff6b64" if kill else MUTED,
                                  bg=BADGE_BAD_BG if kill else PANEL2)
        vtext, listening = self._voice_text()
        self.badge_voice.configure(text=vtext, fg=GREEN if listening else MUTED)
        self.watching_var.set(f"watching: {ui.get('watching') or 'this PC'}")
        self.status_var.set(ui.get("summary", ""))

    def _refresh_overview(self, ui: dict) -> None:
        for m in ui.get("markets", []):
            cards = self.market_cards.get(m.get("code"))
            if not cards:
                continue
            cards["title"].configure(text=m.get("label", m.get("code", "")))
            unreal = m.get("unrealized")
            cards["value"].configure(
                text=m.get("unrealized_fmt", "-"),
                fg=GREEN if (unreal is not None and unreal >= 0) else (RED if unreal is not None else MUTED))
            closed_n = m.get("closed_today", 0)
            closed_txt = (f"1 closed trade, net {m.get('closed_net_fmt', '-')}"
                          if closed_n == 1 else
                          f"{closed_n} closed trades, net {m.get('closed_net_fmt', '-')}")
            cards["sub"].configure(text=f"{m.get('open_text', '')} | {closed_txt}")
            if m.get("n_positions"):
                cards["sub2"].configure(
                    text=f"Day P&L {m.get('day_pnl_fmt', '-')} · {m.get('n_protected', 0)} of "
                         f"{m.get('n_positions', 0)} protected by a stop-loss")
            else:
                cards["sub2"].configure(text=f"Day P&L {m.get('day_pnl_fmt', '-')} · no open positions")
        self.summary_var.set(ui.get("summary", ""))

        exp = ui.get("sentiment_experiment") or {}
        self.exp_title_var.set(f"Sentiment experiment: {exp.get('status_text', 'collecting evidence')}")
        target = exp.get("target") or 30
        for key, widgets in self.exp_bars.items():
            n = int(exp.get(key) or 0)
            widgets["count"].configure(text=f"{n} of {target}")
            canvas = widgets["canvas"]
            width = canvas.winfo_width()
            if width < 50:
                width = 360
            canvas.delete("all")
            canvas.create_rectangle(0, 0, width, 16, fill="#26303c", outline="")
            fill_w = width * min(1.0, n / target) if target else 0
            if fill_w > 0:
                canvas.create_rectangle(0, 0, fill_w, 16, fill=GREEN_BAR, outline="")

    def _refresh_agents(self, ui: dict) -> None:
        tree = self.agents_tree
        tree.delete(*tree.get_children())
        last_group = ""
        for a in ui.get("agents", []):  # rows arrive grouped by market (IN, US, UK, CRYPTO, shared)
            group = a.get("group", "")
            if group and group != last_group:
                last_group = group
                tree.insert("", tk.END, values=(group.upper(), "", "", "", "", ""), tags=("dim",))
            tree.insert("", tk.END,
                        values=(a.get("name", ""), a.get("status", ""), a.get("runs", "-"),
                                a.get("skipped", 0), a.get("last_run", "-"), a.get("detail", "")),
                        tags=("up",) if a.get("ok") else ("down",))

    def _refresh_positions(self, ui: dict) -> None:
        tree = self.positions_tree
        tree.delete(*tree.get_children())
        rows = ui.get("positions", [])
        if not rows:
            tree.insert("", tk.END,
                        values=("—", "No open positions — FRIDAY is watching.", "", "", "", "", "", ""),
                        tags=("dim",))
            return
        for r in rows:
            tags = ()
            if r.get("up") is True:
                tags = ("up",)
            elif r.get("up") is False:
                tags = ("down",)
            tree.insert("", tk.END,
                        values=(r.get("market", ""), r.get("symbol", ""), r.get("qty_fmt", "-"),
                                r.get("avg_fmt", "-"), r.get("last_fmt", "-"), r.get("stop_fmt", "-"),
                                r.get("above_stop_fmt", "-"), r.get("unrealized_fmt", "-")),
                        tags=tags)

    def _refresh_scoreboard(self, ui: dict) -> None:
        tree = self.score_tree
        tree.delete(*tree.get_children())
        for x in ui.get("scoreboard", []):
            pnl = x.get("friday_pnl")
            tags = ("up",) if (pnl is not None and pnl > 0) else (("down",) if pnl is not None and pnl < 0 else ())
            tree.insert("", tk.END,
                        values=(x.get("label", x.get("market", "")), x.get("friday_pnl_fmt", "-"),
                                x.get("benchmark_fmt", "-"), x.get("n_symbols", "-")),
                        tags=tags)
        j = ui.get("journal") or {}
        self.journal_var.set(
            f"Closed trades (last 30d): {j.get('trades', 0)} · Wins: {j.get('wins', 0)} · "
            f"Losses: {j.get('losses', 0)} · Win rate: {j.get('win_rate_fmt', '-')} · "
            f"Profit factor: {j.get('profit_factor_fmt', '-')}")
        jtree = self.journal_tree
        jtree.delete(*jtree.get_children())
        for x in j.get("per_market", []):
            pnl = x.get("pnl")
            tags = ("up",) if (pnl is not None and pnl > 0) else (("down",) if pnl is not None and pnl < 0 else ())
            jtree.insert("", tk.END,
                         values=(x.get("label", x.get("market", "")), x.get("trades", 0),
                                 x.get("wins", 0), x.get("win_rate_fmt", "-"), x.get("pnl_fmt", "-")),
                         tags=tags)

    def _refresh_alerts(self, snap: dict) -> None:
        tree = self.alerts_tree
        tree.delete(*tree.get_children())
        alerts = snap.get("alerts") or []
        if not alerts:
            tree.insert("", tk.END, values=("—", "", "No alerts — all quiet."), tags=("dim",))
            return
        for a in alerts:
            try:
                level, when, msg = str(a[2]), fmt_ts(a[1]), str(a[3]).splitlines()[0]
            except Exception:  # noqa: BLE001, S112
                continue
            tree.insert("", tk.END, values=(level.upper(), when, msg[:220]),
                        tags=("down",) if level == "critical" else ("warn",))

    # -------------------------------------------------------------------- loop

    def _poll_loop(self) -> None:
        self._refresh()
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "wake":
                    self._say("I'm listening. Type a command below, or ask: "
                              "status, positions, profit, alerts…")
                    self.summon()
                elif kind == "phrase":
                    self._append_log(f"Heard: {payload}", "sys")
                    reply = self._ask(payload)
                    if reply:
                        self._say(reply)
                    self._refresh()
        except queue.Empty:
            pass
        self._check_summon()
        self.root.after(3000, self._poll_loop)

    def _check_summon(self) -> None:
        """A second `python main.py app` writes the summon file: come forward."""
        if not self.summon_path:
            return
        try:
            import os

            if os.path.exists(self.summon_path):
                os.remove(self.summon_path)
                self.summon()
        except OSError:
            pass

    # --------------------------------------------------------------- lifecycle

    def _minimize(self) -> None:
        try:
            self.root.attributes("-fullscreen", False)
            self.root.iconify()
        except tk.TclError:
            pass

    def _on_close_x(self) -> None:
        """X minimises to the taskbar (FRIDAY keeps running); quit from the menu."""
        self._minimize()

    def _quit(self) -> None:
        # Release the lock and stop the core BEFORE the window goes away,
        # otherwise the app would leave the core running behind a dead window.
        try:
            self.on_quit()
        except Exception:  # noqa: BLE001, S110
            pass
        self.root.destroy()

    def quit(self) -> None:
        self._quit()

    def summon(self) -> None:
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
            self.entry.focus_set()
        except tk.TclError:
            pass
