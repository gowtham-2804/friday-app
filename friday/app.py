"""The FRIDAY app window: dashboard, log, command box and voice wake-up."""

from __future__ import annotations

import queue
import tkinter as tk
from tkinter import ttk

from .appstate import AppState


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

        root.title("FRIDAY")
        root.geometry("860x620")

        # ---- header ----
        self.header = tk.Label(root, text="FRIDAY — paper trading", font=("Segoe UI", 13, "bold"))
        self.header.pack(fill=tk.X, padx=10, pady=(10, 0))
        self.status_var = tk.StringVar(value="starting…")
        tk.Label(root, textvariable=self.status_var, fg="#555").pack(fill=tk.X, padx=10)

        # ---- positions tree ----
        frame = ttk.Frame(root)
        frame.pack(fill=tk.BOTH, expand=True, padx=10)
        cols = ("market", "symbol", "qty", "avg", "stop", "last", "unrealised")
        self.tree = ttk.Treeview(frame, columns=cols, show="headings")
        for c, w in zip(cols, (80, 110, 70, 90, 90, 90, 110)):
            self.tree.heading(c, text=c.capitalize())
            self.tree.column(c, width=w, anchor=tk.W)
        self.tree.pack(fill=tk.BOTH, expand=True)

        # ---- log ----
        log_frame = ttk.Frame(root)
        log_frame.pack(fill=tk.BOTH, padx=10, pady=6)
        tk.Label(log_frame, text="Log").pack(anchor=tk.W)
        self.log = tk.Text(log_frame, height=10, wrap=tk.WORD, state=tk.DISABLED)
        self.log.pack(fill=tk.BOTH, expand=True)

        # ---- command box ----
        cmd_frame = ttk.Frame(root)
        cmd_frame.pack(fill=tk.X, padx=10, pady=(0, 10))
        tk.Label(cmd_frame, text="Command:").pack(side=tk.LEFT)
        self.cmd_var = tk.StringVar()
        entry = tk.Entry(cmd_frame, textvariable=self.cmd_var)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)
        entry.bind("<Return>", self._on_command)
        entry.focus_set()

        # ---- menu ----
        menu = tk.Menu(root)
        m_file = tk.Menu(menu, tearoff=0)
        m_file.add_command(label="Brief me", command=self._brief)
        m_file.add_separator()
        m_file.add_command(label="Quit FRIDAY", command=self._quit)
        menu.add_cascade(label="FRIDAY", menu=m_file)
        root.config(menu=menu)
        root.protocol("WM_DELETE_WINDOW", self._on_close_x)

        self._refresh()
        self._poll_loop()
        if minimized:
            self._minimize()

    # ---- UI helpers ----

    def _append_log(self, text: str) -> None:
        self.log.configure(state=tk.NORMAL)
        self.log.insert(tk.END, text.rstrip() + "\n")
        self.log.see(tk.END)
        self.log.configure(state=tk.DISABLED)

    def _on_command(self, _event=None) -> None:
        text = self.cmd_var.get().strip()
        if not text:
            return
        self.cmd_var.set("")
        try:
            reply = self.assistant.ask(text)
        except Exception as e:
            reply = f"Error: {e}"
        if reply:
            self._append_log(f"> {text}\n{reply}")

    def _brief(self) -> None:
        try:
            self._append_log(self.assistant.ask("brief me"))
        except Exception as e:
            self._append_log(f"Briefing failed: {e}")

    def _refresh(self) -> None:
        try:
            snap = self.source.snapshot()
        except Exception as e:
            self.status_var.set(f"not reachable: {e}")
            return
        alive = snap.get("alive")
        kill = snap.get("kill_switch")
        halt = snap.get("halted")
        self.status_var.set(
            f"{'FRIDAY running' if alive else 'FRIDAY NOT running'} | "
            f"kill switch {'ON' if kill else 'off'} | halted {'YES' if halt else 'no'}")
        positions = snap.get("positions", {})
        self.tree.delete(*self.tree.get_children())
        for market, syms in positions.items():
            for sym, p in syms.items():
                prices = snap.get("last_prices", {})
                last = prices.get(f"{market}:{sym}", p.get("avg_price"))
                gain = p["qty"] * (last - p["avg_price"]) if last else 0.0
                self.tree.insert("", tk.END, values=(market, sym, p["qty"],
                                                     f"{p['avg_price']:.2f}",
                                                     f"{p['stop']:.2f}" if p.get("stop") else "-",
                                                     f"{last:.2f}" if last else "-",
                                                     f"{gain:+.2f}"))
        if self.state:
            self.state.touch()

    def _poll_loop(self) -> None:
        self._refresh()
        # voice events
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "wake":
                    self._append_log("Wake-up! (clap) Type a command or ask: status, positions…")
                    self.root.deiconify()
                    self.root.lift()
                elif kind == "phrase":
                    self._append_log(f"Heard: {payload}")
                    self.assistant.ask(payload)
        except queue.Empty:
            pass
        self.root.after(3000, self._poll_loop)

    # ---- lifecycle ----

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
        except Exception:
            pass
        self.root.destroy()

    def summon(self) -> None:
        self.root.deiconify()
        self.root.lift()
