from __future__ import annotations

import json
import os
import posixpath
import queue
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import paramiko
import tkinter as tk
import tkinter.font as tkfont
from tkinter import filedialog, messagebox, simpledialog, ttk

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
except ImportError:
    DND_FILES = None
    TkinterDnD = None


APP_DIR = Path(__file__).resolve().parent
CONFIG_PATH = APP_DIR / "config.json"


@dataclass
class ConnectionConfig:
    host: str
    port: int
    username: str
    password: str
    remote_root: str


class SFTPClientManager:
    def __init__(self, logger: Callable[[str], None]) -> None:
        self._client: paramiko.SSHClient | None = None
        self._sftp: paramiko.SFTPClient | None = None
        self._config: ConnectionConfig | None = None
        self._lock = threading.RLock()
        self._log = logger

    def connect(self, config: ConnectionConfig) -> None:
        with self._lock:
            self.close()
            self._config = config
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
            client.connect(
                hostname=config.host,
                port=config.port,
                username=config.username,
                password=config.password,
                timeout=15,
                banner_timeout=15,
                auth_timeout=15,
            )
            self._client = client
            self._sftp = client.open_sftp()

    def ensure(self) -> paramiko.SFTPClient:
        with self._lock:
            if self._sftp is not None:
                try:
                    self._sftp.listdir(".")
                    return self._sftp
                except Exception:
                    self._log("Connection dropped. Reconnecting.")
            if self._config is None:
                raise RuntimeError("Not connected")
            self.connect(self._config)
            return self._sftp

    def reconnect(self) -> None:
        with self._lock:
            if self._config is None:
                raise RuntimeError("Not connected")
            self._log("Reconnecting to server.")
            self.connect(self._config)

    def close(self) -> None:
        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception:
                pass
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        self._sftp = None
        self._client = None

    def get_client(self) -> paramiko.SSHClient | None:
        return self._client


class ProxmoxFileManagerApp:
    def __init__(self, root: tk.Misc) -> None:
        self.root = root
        self.root.title("Proxmox File Manager")
        self.root.geometry("1360x900")
        self.root.minsize(1080, 700)

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.worker_lock = threading.Lock()
        self.stop_requested = threading.Event()
        self.drag_source: tuple[str, str] | None = None
        self.editor_watchers: dict[Path, threading.Event] = {}
        self.editor_temp_dir = Path(tempfile.mkdtemp(prefix="proxmox-file-manager-"))
        self.client = SFTPClientManager(self.enqueue_log)
        self.console_channel: paramiko.Channel | None = None
        self.console_thread: threading.Thread | None = None
        self.local_history: list[str] = []
        self.local_history_index = -1
        self.remote_history: list[str] = []
        self.remote_history_index = -1
        self.local_history_nav = False
        self.remote_history_nav = False

        self.host_var = tk.StringVar()
        self.port_var = tk.StringVar(value="22")
        self.username_var = tk.StringVar(value="root")
        self.password_var = tk.StringVar()
        self.local_path_var = tk.StringVar(value=str(Path.home()))
        self.remote_root_var = tk.StringVar(value="/")
        self.remote_path_var = tk.StringVar(value="/")
        self.retry_forever_var = tk.BooleanVar(value=True)
        self.max_retries_var = tk.StringVar(value="0")
        self.retry_delay_var = tk.StringVar(value="3")
        self.status_var = tk.StringVar(value="Disconnected")
        self.progress_var = tk.DoubleVar(value=0.0)

        self._configure_styles()
        self._build_ui()
        self._load_config()
        self.refresh_local_list()
        self.root.after(150, self._flush_log_queue)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        
        # Center the window on start
        self.root.update_idletasks()
        w = self.root.winfo_width()
        h = self.root.winfo_height()
        extra_w = (self.root.winfo_screenwidth() - w) // 2
        extra_h = (self.root.winfo_screenheight() - h) // 2
        self.root.geometry(f"{w}x{h}+{extra_w}+{extra_h}")
        self.root.lift()
        self.root.attributes("-topmost", True)
        self.root.after(100, lambda: self.root.attributes("-topmost", False))

    def _is_dark_mode(self) -> bool:
        if sys.platform == "darwin":
            try:
                result = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True)
                return result.stdout.strip() == "Dark"
            except Exception:
                return False
        return False

    def _configure_styles(self) -> None:
        style = ttk.Style()
        dark = self._is_dark_mode()

        # Use system-native theme as base
        if sys.platform == "darwin":
            style.theme_use("aqua")
        elif sys.platform.startswith("win"):
            style.theme_use("vista")
        else:
            style.theme_use("clam")

        # Adaptive Palette
        if dark:
            bg = "#1e1e1e"
            panel = "#2d2d2d"
            text = "#ffffff"
            border = "#3e3e3e"
            entry_bg = "#3c3c3c"
            tree_bg = "#252526"
            tree_fg = "#cccccc"
            tree_selected = "#094771"
            header_bg = "#333333"
        else:
            bg = "#ffffff"
            panel = "#f3f3f3"
            text = "#000000"
            border = "#d1d1d6"
            entry_bg = "#ffffff"
            tree_bg = "#ffffff"
            tree_fg = "#000000"
            tree_selected = "#007aff"
            header_bg = "#f0f0f0"

        accent = "#007aff"

        # Font configuration
        if sys.platform == "darwin":
            font_main = ("System", 13)
            font_bold = ("System", 13, "bold")
            font_mono = ("SF Mono", 12)
        elif sys.platform.startswith("win"):
            font_main = ("Segoe UI", 10)
            font_bold = ("Segoe UI", 10, "bold")
            font_mono = ("Consolas", 10)
        else:
            font_main = ("DejaVu Sans", 10)
            font_bold = ("DejaVu Sans", 10, "bold")
            font_mono = ("DejaVu Sans Mono", 10)

        # Base configuration
        style.configure(".", background=bg, foreground=text, font=font_main)
        style.configure("TFrame", background=bg)
        style.configure("Card.TFrame", background=panel)
        style.configure("TLabelframe", background=bg, bordercolor=border, relief="solid")
        style.configure("TLabelframe.Label", background=bg, foreground=text, font=font_bold)
        style.configure("TLabel", background=bg, foreground=text, font=font_main)
        
        style.configure("TButton", padding=(10, 6), font=font_main)
        style.configure("Accent.TButton", background=accent, foreground="white")
        
        # Entry and Treeview
        style.configure("TEntry", fieldbackground=entry_bg, foreground=text, padding=8)
        style.configure("Treeview", 
            rowheight=32, 
            background=tree_bg, 
            fieldbackground=tree_bg, 
            foreground=tree_fg,
            borderwidth=0
        )
        style.configure("Treeview.Heading", 
            font=font_bold, 
            background=header_bg,
            foreground=text,
            padding=(8, 8)
        )
        style.map("Treeview", 
            background=[("selected", tree_selected)], 
            foreground=[("selected", "white")]
        )
        
        style.configure(
            "Horizontal.TProgressbar",
            troughcolor=panel,
            bordercolor=border,
            background=accent,
        )

        self.console_colors = {
            "bg": "#1e1e1e" if dark else "#ffffff",
            "fg": "#d4d4d4" if dark else "#000000",
            "insert": "white" if dark else "black"
        }

    def _build_ui(self) -> None:
        container = ttk.Frame(self.root, padding=16, style="Card.TFrame")
        container.pack(fill="both", expand=True)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(2, weight=1)

        connection = ttk.LabelFrame(container, text="Connection", padding=14)
        connection.grid(row=0, column=0, sticky="ew")
        for col, weight in {1: 3, 3: 1, 5: 2, 7: 2}.items():
            connection.columnconfigure(col, weight=weight)

        ttk.Label(connection, text="IP / Host").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(connection, textvariable=self.host_var).grid(row=0, column=1, sticky="ew", padx=(0, 14))
        ttk.Label(connection, text="Port").grid(row=0, column=2, sticky="w", padx=(0, 8))
        ttk.Entry(connection, textvariable=self.port_var, width=8).grid(row=0, column=3, sticky="ew", padx=(0, 14))
        ttk.Label(connection, text="Username").grid(row=0, column=4, sticky="w", padx=(0, 8))
        ttk.Entry(connection, textvariable=self.username_var).grid(row=0, column=5, sticky="ew", padx=(0, 14))
        ttk.Label(connection, text="Password").grid(row=0, column=6, sticky="w", padx=(0, 8))
        ttk.Entry(connection, textvariable=self.password_var, show="*").grid(row=0, column=7, sticky="ew", padx=(0, 14))
        ttk.Button(connection, text="Connect", command=self.connect, style="Accent.TButton").grid(row=0, column=8, sticky="ew")

        ttk.Label(connection, text="Remote root").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(12, 0))
        ttk.Entry(connection, textvariable=self.remote_root_var).grid(row=1, column=1, columnspan=3, sticky="ew", padx=(0, 14), pady=(12, 0))
        ttk.Checkbutton(connection, text="Retry until complete", variable=self.retry_forever_var).grid(row=1, column=4, columnspan=2, sticky="w", pady=(12, 0))
        ttk.Label(connection, text="Max retries").grid(row=1, column=6, sticky="w", padx=(0, 8), pady=(12, 0))
        ttk.Entry(connection, textvariable=self.max_retries_var, width=8).grid(row=1, column=7, sticky="ew", padx=(0, 14), pady=(12, 0))
        ttk.Label(connection, text="Delay (sec)").grid(row=1, column=8, sticky="w", padx=(0, 8), pady=(12, 0))
        ttk.Entry(connection, textvariable=self.retry_delay_var, width=8).grid(row=1, column=9, sticky="ew", pady=(12, 0))

        toolbar = ttk.Frame(container, padding=(0, 14, 0, 14), style="Card.TFrame")
        toolbar.grid(row=1, column=0, sticky="ew")
        toolbar.columnconfigure(0, weight=1)
        ttk.Label(
            toolbar,
            text="Drag between local and remote panes. Right-click remote items for actions.",
        ).grid(row=0, column=0, sticky="w")
        ttk.Button(toolbar, text="Stop Transfer", command=self.stop_requested.set, style="Accent.TButton").grid(row=0, column=1, sticky="e")

        self.tabs = ttk.Notebook(container)
        self.tabs.grid(row=2, column=0, sticky="nsew")

        file_manager_frame = ttk.Frame(self.tabs)
        self.tabs.add(file_manager_frame, text="File Manager")

        browser = ttk.PanedWindow(file_manager_frame, orient="horizontal")
        browser.pack(fill="both", expand=True)

        self.local_tree = self._build_file_pane(
            browser,
            "Local files",
            self.local_path_var,
            "local",
            self.refresh_local_list,
            self.on_local_tree_double_click,
        )
        self.remote_tree = self._build_file_pane(
            browser,
            "Remote files",
            self.remote_path_var,
            "remote",
            self.refresh_remote_list,
            self.on_remote_tree_double_click,
        )

        self.console_frame = ttk.Frame(self.tabs)
        self.tabs.add(self.console_frame, text="Console")
        self._build_console_ui(self.console_frame)

        self.local_tree.bind("<ButtonPress-1>", lambda event: self._start_drag(event, "local"))
        self.remote_tree.bind("<ButtonPress-1>", lambda event: self._start_drag(event, "remote"))
        self.root.bind_all("<B1-Motion>", self._track_drag, add="+")
        self.root.bind_all("<ButtonRelease-1>", self._finish_drag, add="+")
        self.remote_tree.bind("<Button-2>", self.show_remote_context_menu)
        self.remote_tree.bind("<Button-3>", self.show_remote_context_menu)
        self.remote_tree.bind("<Control-Button-1>", self.show_remote_context_menu)

        self.remote_menu = tk.Menu(self.root, tearoff=False)
        self.remote_menu.add_command(label="Download", command=self.download_selected)
        self.remote_menu.add_command(label="Edit Remote", command=self.edit_selected_in_app)
        self.remote_menu.add_command(label="Open in Editor", command=self.open_selected_in_editor)
        self.remote_menu.add_separator()
        self.remote_menu.add_command(label="New Folder", command=self.create_remote_folder)
        self.remote_menu.add_command(label="Rename", command=self.rename_selected)
        self.remote_menu.add_command(label="Delete", command=self.delete_selected)
        self.remote_menu.add_separator()
        self.remote_menu.add_command(label="Refresh", command=self.refresh_remote_list)

        if DND_FILES is not None:
            self.local_tree.drop_target_register(DND_FILES)
            self.local_tree.dnd_bind("<<Drop>>", self._handle_drop_to_local)
            self.remote_tree.drop_target_register(DND_FILES)
            self.remote_tree.dnd_bind("<<Drop>>", self._handle_drop_to_remote)

        log_frame = ttk.LabelFrame(container, text="Progress / Log", padding=12)
        log_frame.grid(row=3, column=0, sticky="ew", pady=(12, 0))
        log_frame.rowconfigure(1, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_frame.columnconfigure(1, weight=1)

        status_row = ttk.Frame(log_frame)
        status_row.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 8))
        status_row.columnconfigure(1, weight=1)

        ttk.Label(status_row, textvariable=self.status_var, anchor="w").grid(row=0, column=0, sticky="w")
        ttk.Progressbar(status_row, variable=self.progress_var, maximum=100).grid(row=0, column=1, sticky="ew", padx=12)
        ttk.Button(status_row, text="Clear Log", command=self.clear_log).grid(row=0, column=2, sticky="e")

        if sys.platform == "darwin":
            font_mono = ("SF Mono", 11)
        elif sys.platform.startswith("win"):
            font_mono = ("Consolas", 10)
        else:
            font_mono = ("DejaVu Sans Mono", 10)

        self.log_text = tk.Text(
            log_frame,
            height=6,
            wrap="none",
            font=font_mono,
            background=self.console_colors["bg"],
            foreground=self.console_colors["fg"],
            insertbackground=self.console_colors["insert"],
            relief="flat",
            padx=10,
            pady=10,
        )
        self.log_text.grid(row=1, column=0, columnspan=3, sticky="nsew")
        y_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        y_scroll.grid(row=1, column=3, sticky="ns")
        self.log_text.configure(yscrollcommand=y_scroll.set, state="disabled")

    def _build_console_ui(self, parent: ttk.Frame) -> None:
        parent.rowconfigure(0, weight=1)
        parent.columnconfigure(0, weight=1)

        if sys.platform == "darwin":
            font_mono = ("SF Mono", 12)
        elif sys.platform.startswith("win"):
            font_mono = ("Consolas", 11)
        else:
            font_mono = ("DejaVu Sans Mono", 11)

        self.console_text = tk.Text(
            parent,
            background=self.console_colors["bg"],
            foreground=self.console_colors["fg"],
            insertbackground=self.console_colors["insert"],
            font=font_mono,
            undo=False,
            borderwidth=0,
            padx=10,
            pady=10,
        )
        self.console_text.grid(row=0, column=0, sticky="nsew")

        y_scroll = ttk.Scrollbar(parent, orient="vertical", command=self.console_text.yview)
        y_scroll.grid(row=0, column=1, sticky="ns")
        self.console_text.configure(yscrollcommand=y_scroll.set)

        self.console_text.bind("<Key>", self._on_console_key)
        self.console_text.bind("<FocusIn>", lambda e: self._ensure_console_session())
        
        # ANSI colors
        self.console_text.tag_configure("black", foreground="#000000")
        self.console_text.tag_configure("red", foreground="#cd3131")
        self.console_text.tag_configure("green", foreground="#0dbc79")
        self.console_text.tag_configure("yellow", foreground="#e5e510")
        self.console_text.tag_configure("blue", foreground="#2472c8")
        self.console_text.tag_configure("magenta", foreground="#bc3fbc")
        self.console_text.tag_configure("cyan", foreground="#11a8cd")
        self.console_text.tag_configure("white", foreground="#e5e5e5")
        self.console_text.tag_configure("bold", font=(font_mono[0], font_mono[1], "bold"))

    def _on_console_key(self, event: tk.Event) -> str:
        if not self.console_channel or self.console_channel.closed:
            return "break"

        char = event.char
        keysym = event.keysym

        if keysym == "Return":
            self.console_channel.send("\r")
        elif keysym == "BackSpace":
            self.console_channel.send("\x7f")
        elif keysym == "Tab":
            self.console_channel.send("\t")
        elif keysym == "Escape":
            self.console_channel.send("\x1b")
        elif keysym == "Up":
            self.console_channel.send("\x1b[A")
        elif keysym == "Down":
            self.console_channel.send("\x1b[B")
        elif keysym == "Right":
            self.console_channel.send("\x1b[C")
        elif keysym == "Left":
            self.console_channel.send("\x1b[D")
        elif char:
            self.console_channel.send(char)
        
        return "break"

    def _ensure_console_session(self) -> None:
        if self.console_channel and not self.console_channel.closed:
            return
        
        ssh_client = self.client.get_client()
        if not ssh_client:
            self.console_text.insert("end", "Not connected. Please connect to a Proxmox host first.\n")
            return

        try:
            self.console_channel = ssh_client.invoke_shell(term="xterm-256color", width=120, height=40)
            self.console_channel.setblocking(0)
            
            if not self.console_thread or not self.console_thread.is_alive():
                self.console_thread = threading.Thread(target=self._console_read_worker, daemon=True)
                self.console_thread.start()
                
            self.console_text.delete("1.0", "end")
            self.enqueue_log("Console session started.")
        except Exception as e:
            self.console_text.insert("end", f"Failed to start console: {e}\n")

    def _console_read_worker(self) -> None:
        while not self.stop_requested.is_set():
            if self.console_channel and self.console_channel.recv_ready():
                try:
                    data = self.console_channel.recv(4096).decode("utf-8", errors="replace")
                    if data:
                        self.root.after(0, lambda d=data: self._append_to_console(d))
                except Exception:
                    break
            time.sleep(0.01)

    def _append_to_console(self, text: str) -> None:
        # Very basic ANSI stripping/handling
        import re
        ansi_escape = re.compile(r'\x1b\[[0-9;]*[mK]')
        # For now, just strip most and handle simple colors if possible, 
        # but to keep it simple and robust, we'll just strip for this version
        # to ensure it doesn't break the UI.
        
        clean_text = ansi_escape.sub('', text)
        
        self.console_text.insert("end", clean_text)
        self.console_text.see("end")

    def _build_file_pane(
        self,
        parent: ttk.PanedWindow,
        title: str,
        path_var: tk.StringVar | None,
        pane_kind: str | None,
        refresh_command: Callable[[], None] | None,
        double_click: Callable[[object], None],
    ) -> ttk.Treeview:
        frame = ttk.LabelFrame(parent, text=title, padding=12)
        parent.add(frame, weight=1)
        frame.rowconfigure(1, weight=1)
        frame.columnconfigure(0, weight=1)

        if path_var is not None and pane_kind is not None and refresh_command is not None:
            nav = ttk.Frame(frame, style="Card.TFrame")
            nav.grid(row=0, column=0, sticky="ew", pady=(0, 10))
            nav.columnconfigure(2, weight=1)
            back_cmd = self.go_back_local if pane_kind == "local" else self.go_back_remote
            forward_cmd = self.go_forward_local if pane_kind == "local" else self.go_forward_remote
            ttk.Button(nav, text="<", command=back_cmd).grid(row=0, column=0, padx=(0, 8), sticky="ew")
            ttk.Button(nav, text=">", command=forward_cmd).grid(row=0, column=1, padx=(0, 8), sticky="ew")
            entry = self._make_path_entry(nav, path_var)
            entry.grid(row=0, column=2, sticky="ew", padx=(0, 8))
            ttk.Button(nav, text="Go", command=refresh_command).grid(row=0, column=3, padx=(0, 8), sticky="ew")
            ttk.Button(nav, text="Refresh", command=refresh_command).grid(row=0, column=4, sticky="ew")

        wrap = ttk.Frame(frame, style="Card.TFrame")
        wrap.grid(row=1, column=0, sticky="nsew")
        wrap.rowconfigure(0, weight=1)
        wrap.columnconfigure(0, weight=1)

        columns = ("name", "type", "size", "modified")
        tree = ttk.Treeview(wrap, columns=columns, show="headings", selectmode="browse")
        tree.grid(row=0, column=0, sticky="nsew")
        for column, width in {"name": 360, "type": 110, "size": 110, "modified": 190}.items():
            tree.heading(column, text=column.title())
            tree.column(column, width=width, minwidth=90, anchor="w", stretch=column in {"name", "modified"})
        tree.bind("<Double-1>", double_click)

        y_scroll = ttk.Scrollbar(wrap, orient="vertical", command=tree.yview)
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll = ttk.Scrollbar(wrap, orient="horizontal", command=tree.xview)
        x_scroll.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        tree.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        return tree

    def _make_path_entry(self, parent: tk.Misc, path_var: tk.StringVar) -> tk.Entry:
        entry = tk.Entry(
            parent,
            textvariable=path_var,
            relief="solid",
            borderwidth=1,
            background="white",
            foreground="#2c241d",
            insertbackground="#2c241d",
            insertwidth=2,
            highlightthickness=1,
            highlightbackground="#d8cdbf",
            highlightcolor="#c7682f",
            font=("SF Pro Text", 12),
        )
        return entry

    def _load_config(self) -> None:
        if not CONFIG_PATH.exists():
            return
        try:
            data = json.loads(CONFIG_PATH.read_text())
        except Exception:
            return
        self.host_var.set(data.get("host", ""))
        self.port_var.set(str(data.get("port", "22")))
        self.username_var.set(data.get("username", "root"))
        self.local_path_var.set(data.get("local_path", str(Path.home())))
        self.remote_root_var.set(data.get("remote_root", "/"))
        self.remote_path_var.set(data.get("remote_path", data.get("remote_root", "/")))
        self.retry_forever_var.set(bool(data.get("retry_forever", True)))
        self.max_retries_var.set(str(data.get("max_retries", "0")))
        self.retry_delay_var.set(str(data.get("retry_delay", "3")))

    def _save_config(self) -> None:
        CONFIG_PATH.write_text(
            json.dumps(
                {
                    "host": self.host_var.get().strip(),
                    "port": self.port_var.get().strip(),
                    "username": self.username_var.get().strip(),
                    "local_path": self.local_path_var.get().strip() or str(Path.home()),
                    "remote_root": self.remote_root_var.get().strip() or "/",
                    "remote_path": self.remote_path_var.get().strip() or "/",
                    "retry_forever": self.retry_forever_var.get(),
                    "max_retries": self.max_retries_var.get().strip() or "0",
                    "retry_delay": self.retry_delay_var.get().strip() or "3",
                },
                indent=2,
            )
        )

    def enqueue_log(self, message: str) -> None:
        self.log_queue.put(message)

    def _flush_log_queue(self) -> None:
        while not self.log_queue.empty():
            msg = self.log_queue.get_nowait()
            self.log_text.configure(state="normal")
            self.log_text.insert("end", f"{time.strftime('%H:%M:%S')}  {msg}\n")
            self.log_text.see("end")
            self.log_text.configure(state="disabled")
        self.root.after(150, self._flush_log_queue)

    def set_status(self, text: str) -> None:
        self.root.after(0, lambda: self.status_var.set(text))

    def set_progress(self, value: float) -> None:
        self.root.after(0, lambda: self.progress_var.set(value))

    def clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")

    def run_in_worker(self, func: Callable[[], None]) -> None:
        if self.worker_lock.locked():
            messagebox.showinfo("Busy", "Another operation is running.")
            return

        def wrapped() -> None:
            self.stop_requested.clear()
            with self.worker_lock:
                try:
                    func()
                except Exception as exc:
                    self.enqueue_log(f"Error: {exc}")
                    self.set_status(f"Error: {exc}")
                    self.set_progress(0)

        threading.Thread(target=wrapped, daemon=True).start()

    def connect(self) -> None:
        self.run_in_worker(self._connect_worker)

    def _connect_worker(self) -> None:
        config = ConnectionConfig(
            host=self.host_var.get().strip(),
            port=int(self.port_var.get().strip() or "22"),
            username=self.username_var.get().strip(),
            password=self.password_var.get(),
            remote_root=self.remote_root_var.get().strip() or "/",
        )
        if not config.host or not config.username:
            raise RuntimeError("Host and username are required")
        self.set_status("Connecting...")
        self.client.connect(config)
        self.root.after(0, lambda: self.remote_path_var.set(config.remote_root))
        self._save_config()
        self.enqueue_log(f"Connected to {config.host}:{config.port} as {config.username}.")
        self.refresh_remote_list(sync=True)

    def refresh_local_list(self) -> None:
        path = Path(self.local_path_var.get()).expanduser()
        if not path.exists():
            path = Path.home()
        entries: list[tuple[str, str, str, str]] = []
        for item in path.iterdir():
            info = item.stat()
            entries.append(
                (
                    item.name,
                    "dir" if item.is_dir() else "file",
                    self.format_size(info.st_size if item.is_file() else 0),
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(info.st_mtime)),
                )
            )
        entries.sort(key=lambda row: (row[1] != "dir", row[0].lower()))
        self.local_tree.delete(*self.local_tree.get_children())
        for row in entries:
            self.local_tree.insert("", "end", values=row)
        self.local_path_var.set(str(path))
        self._push_local_history(str(path))
        self._save_config()

    def refresh_remote_list(self, sync: bool = False) -> None:
        if sync:
            self._refresh_remote_list_worker()
        else:
            self.run_in_worker(self._refresh_remote_list_worker)

    def _refresh_remote_list_worker(self) -> None:
        sftp = self.client.ensure()
        remote_path = self.normalize_remote_path(self.remote_path_var.get())
        entries: list[tuple[str, str, str, str]] = []
        for attr in sftp.listdir_attr(remote_path):
            entries.append(
                (
                    attr.filename,
                    "dir" if stat.S_ISDIR(attr.st_mode) else "file",
                    self.format_size(attr.st_size),
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(attr.st_mtime)),
                )
            )
        entries.sort(key=lambda row: (row[1] != "dir", row[0].lower()))

        def update() -> None:
            self.remote_tree.delete(*self.remote_tree.get_children())
            for row in entries:
                self.remote_tree.insert("", "end", values=row)
            self.remote_path_var.set(remote_path)
            self._push_remote_history(remote_path)
            self.set_status(f"Ready: {remote_path}")
            self.set_progress(0)

        self.root.after(0, update)

    def go_up_local(self) -> None:
        current = Path(self.local_path_var.get()).expanduser()
        self.local_path_var.set(str(current.parent if current.parent != current else current))
        self.refresh_local_list()

    def go_up_remote(self) -> None:
        current = self.normalize_remote_path(self.remote_path_var.get())
        self.remote_path_var.set(posixpath.dirname(current.rstrip("/")) or "/")
        self.refresh_remote_list()

    def go_back_local(self) -> None:
        if self.local_history_index <= 0:
            return
        self.local_history_nav = True
        self.local_history_index -= 1
        self.local_path_var.set(self.local_history[self.local_history_index])
        self.refresh_local_list()
        self.local_history_nav = False

    def go_forward_local(self) -> None:
        if self.local_history_index >= len(self.local_history) - 1:
            return
        self.local_history_nav = True
        self.local_history_index += 1
        self.local_path_var.set(self.local_history[self.local_history_index])
        self.refresh_local_list()
        self.local_history_nav = False

    def go_back_remote(self) -> None:
        if self.remote_history_index <= 0:
            return
        self.remote_history_nav = True
        self.remote_history_index -= 1
        self.remote_path_var.set(self.remote_history[self.remote_history_index])
        self.refresh_remote_list()
        self.remote_history_nav = False

    def go_forward_remote(self) -> None:
        if self.remote_history_index >= len(self.remote_history) - 1:
            return
        self.remote_history_nav = True
        self.remote_history_index += 1
        self.remote_path_var.set(self.remote_history[self.remote_history_index])
        self.refresh_remote_list()
        self.remote_history_nav = False

    def _push_local_history(self, path: str) -> None:
        if self.local_history_nav:
            return
        if self.local_history and self.local_history[self.local_history_index] == path:
            return
        self.local_history = self.local_history[: self.local_history_index + 1]
        self.local_history.append(path)
        self.local_history_index = len(self.local_history) - 1

    def _push_remote_history(self, path: str) -> None:
        if self.remote_history_nav:
            return
        if self.remote_history and self.remote_history[self.remote_history_index] == path:
            return
        self.remote_history = self.remote_history[: self.remote_history_index + 1]
        self.remote_history.append(path)
        self.remote_history_index = len(self.remote_history) - 1

    def on_local_tree_double_click(self, _event: object) -> None:
        item = self.get_selected_local_item()
        if item is None or item[1] != "dir":
            return
        self.local_path_var.set(str(Path(self.local_path_var.get()).expanduser() / item[0]))
        self.refresh_local_list()

    def on_remote_tree_double_click(self, _event: object) -> None:
        item = self.get_selected_remote_item()
        if item is None or item[1] != "dir":
            return
        self.remote_path_var.set(self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), item[0])))
        self.refresh_remote_list()

    def show_remote_context_menu(self, event: tk.Event) -> str:
        row_id = self.remote_tree.identify_row(event.y)
        if row_id:
            self.remote_tree.selection_set(row_id)
            self.remote_tree.focus(row_id)
        self.remote_menu.tk_popup(event.x_root, event.y_root)
        return "break"

    def get_selected_local_item(self) -> tuple[str, str, str, str] | None:
        selected = self.local_tree.selection()
        if not selected:
            return None
        return self.local_tree.item(selected[0], "values")

    def get_selected_remote_item(self, file_only: bool = False) -> tuple[str, str, str, str] | None:
        selected = self.remote_tree.selection()
        if not selected:
            return None
        item = self.remote_tree.item(selected[0], "values")
        if file_only and item[1] != "file":
            messagebox.showinfo("File required", "Select a file, not a folder.")
            return None
        return item

    def upload_file(self) -> None:
        local_path = filedialog.askopenfilename(initialdir=self.local_path_var.get())
        if local_path:
            self.run_in_worker(lambda: self._upload_item(Path(local_path), self.normalize_remote_path(self.remote_path_var.get())))

    def upload_folder(self) -> None:
        local_folder = filedialog.askdirectory(initialdir=self.local_path_var.get())
        if local_folder:
            self.run_in_worker(lambda: self._upload_item(Path(local_folder), self.normalize_remote_path(self.remote_path_var.get())))

    def download_selected(self) -> None:
        item = self.get_selected_remote_item()
        if item is None:
            messagebox.showinfo("No selection", "Select a remote file or folder first.")
            return
        remote_path = self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), item[0]))
        local_dir = Path(self.local_path_var.get()).expanduser()
        self.run_in_worker(lambda: self._download_item(remote_path, local_dir / item[0]))

    def create_remote_folder(self) -> None:
        name = simpledialog.askstring("New folder", "Folder name:")
        if name:
            self.run_in_worker(lambda: self._create_remote_folder_worker(name.strip()))

    def rename_selected(self) -> None:
        item = self.get_selected_remote_item()
        if item is None:
            messagebox.showinfo("No selection", "Select a remote file or folder first.")
            return
        new_name = simpledialog.askstring("Rename", "New name:", initialvalue=item[0])
        if new_name and new_name != item[0]:
            self.run_in_worker(lambda: self._rename_remote_worker(item[0], new_name.strip()))

    def delete_selected(self) -> None:
        item = self.get_selected_remote_item()
        if item is None:
            messagebox.showinfo("No selection", "Select a remote file or folder first.")
            return
        if messagebox.askyesno("Delete", f"Delete '{item[0]}'?"):
            self.run_in_worker(lambda: self._delete_remote_worker(item[0], item[1]))

    def edit_selected_in_app(self) -> None:
        item = self.get_selected_remote_item(file_only=True)
        if item is None:
            return
        remote_path = self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), item[0]))
        self.run_in_worker(lambda: self._open_remote_editor_window(remote_path))

    def open_selected_in_editor(self) -> None:
        item = self.get_selected_remote_item(file_only=True)
        if item is None:
            return
        remote_path = self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), item[0]))
        self.run_in_worker(lambda: self._open_remote_in_system_editor(remote_path))

    def _start_drag(self, event: tk.Event, source: str) -> None:
        tree = self.local_tree if source == "local" else self.remote_tree
        row_id = tree.identify_row(event.y)
        if row_id:
            tree.selection_set(row_id)
            tree.focus(row_id)
        if source == "local":
            item = self.get_selected_local_item()
        else:
            item = self.get_selected_remote_item()
        if item is not None:
            self.drag_source = (source, item[0])
            self.set_status(f"Dragging {item[0]} from {source}")

    def _track_drag(self, event: tk.Event) -> None:
        if self.drag_source is None:
            return
        widget = self.root.winfo_containing(event.x_root, event.y_root)
        target = self._detect_drop_target(widget)
        if target == "local":
            self.set_status("Drop to local pane to download")
        elif target == "remote":
            self.set_status("Drop to remote pane to upload")

    def _detect_drop_target(self, widget: tk.Misc | None) -> str | None:
        while widget is not None:
            if widget == self.local_tree:
                return "local"
            if widget == self.remote_tree:
                return "remote"
            widget = widget.master
        return None

    def _finish_drag(self, event: tk.Event) -> None:
        if self.drag_source is None:
            return
        source, name = self.drag_source
        self.drag_source = None
        target = self._detect_drop_target(self.root.winfo_containing(event.x_root, event.y_root))
        if target is None or source == target:
            self.set_status("Ready")
            return
        if source == "local":
            local_path = Path(self.local_path_var.get()).expanduser() / name
            remote_dir = self.normalize_remote_path(self.remote_path_var.get())
            if not self._confirm_replace_remote(local_path, remote_dir):
                self.set_status("Ready")
                return
            self.run_in_worker(lambda: self._upload_item(local_path, remote_dir))
        else:
            remote_path = self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), name))
            local_target = Path(self.local_path_var.get()).expanduser() / name
            if not self._confirm_replace_local(remote_path, local_target):
                self.set_status("Ready")
                return
            self.run_in_worker(lambda: self._download_item(remote_path, local_target))

    def _handle_drop_to_remote(self, event: tk.Event) -> str:
        paths = [Path(path) for path in self.root.tk.splitlist(event.data)]
        approved = self._prepare_remote_drop(paths)
        if approved:
            self.run_in_worker(lambda: self._upload_dropped_paths(approved))
        return "break"

    def _handle_drop_to_local(self, event: tk.Event) -> str:
        paths = [Path(path) for path in self.root.tk.splitlist(event.data)]
        self.run_in_worker(lambda: self._copy_dropped_paths_to_local(paths))
        return "break"

    def _upload_dropped_paths(self, paths: list[Path]) -> None:
        remote_dir = self.normalize_remote_path(self.remote_path_var.get())
        for path in paths:
            self._upload_item(path, remote_dir)

    def _prepare_remote_drop(self, paths: list[Path]) -> list[Path]:
        remote_dir = self.normalize_remote_path(self.remote_path_var.get())
        approved: list[Path] = []
        for path in paths:
            if self._confirm_replace_remote(path, remote_dir):
                approved.append(path)
        return approved

    def _confirm_replace_remote(self, local_path: Path, remote_dir: str) -> bool:
        remote_target = self.normalize_remote_path(posixpath.join(remote_dir, local_path.name))
        try:
            sftp = self.client.ensure()
            sftp.stat(remote_target)
        except Exception:
            return True
        label = "folder" if local_path.is_dir() else "file"
        return messagebox.askyesno(
            "Replace remote item",
            f"Remote {label} already exists:\n{remote_target}\n\nReplace it?",
        )

    def _confirm_replace_local(self, remote_path: str, local_target: Path) -> bool:
        if not local_target.exists():
            return True
        label = "folder" if local_target.is_dir() else "file"
        return messagebox.askyesno(
            "Replace local item",
            f"Local {label} already exists:\n{local_target}\n\nReplace it?",
        )

    def _copy_dropped_paths_to_local(self, paths: list[Path]) -> None:
        local_dir = Path(self.local_path_var.get()).expanduser()
        for path in paths:
            destination = local_dir / path.name
            if path.is_dir():
                if destination.exists():
                    shutil.rmtree(destination)
                shutil.copytree(path, destination)
            else:
                shutil.copy2(path, destination)
        self.enqueue_log(f"Copied {len(paths)} item(s) into {local_dir}")
        self.root.after(0, self.refresh_local_list)

    def _retry_operation(self, label: str, operation: Callable[[], object]) -> object:
        retries = 0
        delay = max(1, int(self.retry_delay_var.get().strip() or "3"))
        retry_forever = self.retry_forever_var.get()
        max_retries = int(self.max_retries_var.get().strip() or "0")
        while True:
            if self.stop_requested.is_set():
                raise RuntimeError(f"Stopped by user during {label}")
            try:
                self.set_status(label)
                result = operation()
                self.set_progress(100)
                self.enqueue_log(f"{label} completed.")
                self.set_status(f"Done: {label}")
                return result
            except Exception as exc:
                retries += 1
                self.enqueue_log(f"{label} failed on attempt {retries}: {exc}")
                self.set_progress(0)
                if not retry_forever and max_retries and retries >= max_retries:
                    raise RuntimeError(f"{label} failed after {retries} attempts") from exc
                self.client.reconnect()
                self.set_status(f"Retrying {label} in {delay} sec")
                time.sleep(delay)

    def _upload_item(self, local_path: Path, remote_dir: str) -> None:
        remote_target = self.normalize_remote_path(posixpath.join(remote_dir, local_path.name))
        if local_path.is_dir():
            self._retry_operation(
                f"Upload folder {local_path.name}",
                lambda: self._replace_remote_then_upload_directory(local_path, remote_target),
            )
        else:
            self._retry_operation(
                f"Upload file {local_path.name}",
                lambda: self._replace_remote_then_upload_file(local_path, remote_target),
            )
        self.refresh_remote_list(sync=True)

    def _download_item(self, remote_path: str, local_target: Path) -> None:
        sftp = self.client.ensure()
        if stat.S_ISDIR(sftp.stat(remote_path).st_mode):
            self._retry_operation(
                f"Download folder {posixpath.basename(remote_path)}",
                lambda: self._replace_local_then_download_directory(remote_path, local_target),
            )
        else:
            self._retry_operation(
                f"Download file {posixpath.basename(remote_path)}",
                lambda: self._replace_local_then_download_file(remote_path, local_target),
            )
        self.root.after(0, self.refresh_local_list)

    def _replace_remote_then_upload_file(self, local_path: Path, remote_path: str) -> None:
        sftp = self.client.ensure()
        try:
            if stat.S_ISDIR(sftp.stat(remote_path).st_mode):
                self._delete_remote_tree(sftp, remote_path)
            else:
                sftp.remove(remote_path)
        except Exception:
            pass
        self._upload_file(local_path, remote_path)

    def _replace_remote_then_upload_directory(self, local_dir: Path, remote_dir: str) -> None:
        sftp = self.client.ensure()
        try:
            if stat.S_ISDIR(sftp.stat(remote_dir).st_mode):
                self._delete_remote_tree(sftp, remote_dir)
            else:
                sftp.remove(remote_dir)
        except Exception:
            pass
        self._upload_directory(local_dir, remote_dir)

    def _replace_local_then_download_file(self, remote_path: str, local_path: Path) -> None:
        if local_path.exists():
            if local_path.is_dir():
                shutil.rmtree(local_path)
            else:
                local_path.unlink()
        self._download_file(remote_path, local_path)

    def _replace_local_then_download_directory(self, remote_dir: str, local_dir: Path) -> None:
        if local_dir.exists():
            if local_dir.is_dir():
                shutil.rmtree(local_dir)
            else:
                local_dir.unlink()
        self._download_directory(remote_dir, local_dir)

    def _upload_file(self, local_path: Path, remote_path: str) -> None:
        sftp = self.client.ensure()
        self._mkdir_p(sftp, posixpath.dirname(remote_path))
        size = max(1, local_path.stat().st_size)
        temp_remote = f"{remote_path}.uploading"
        self.enqueue_log(f"Uploading {local_path} -> {remote_path}")

        def callback(sent: int, _total: int) -> None:
            self.set_progress(min(100, sent / size * 100))
            self.set_status(f"Uploading {local_path.name}: {sent}/{size}")
            if self.stop_requested.is_set():
                raise RuntimeError("Transfer stopped")

        sftp.put(str(local_path), temp_remote, callback=callback, confirm=True)
        try:
            sftp.remove(remote_path)
        except IOError:
            pass
        sftp.rename(temp_remote, remote_path)

    def _download_file(self, remote_path: str, local_path: Path) -> None:
        sftp = self.client.ensure()
        local_path.parent.mkdir(parents=True, exist_ok=True)
        size = max(1, sftp.stat(remote_path).st_size)
        temp_local = local_path.with_suffix(local_path.suffix + ".downloading")
        self.enqueue_log(f"Downloading {remote_path} -> {local_path}")

        def callback(done: int, _total: int) -> None:
            self.set_progress(min(100, done / size * 100))
            self.set_status(f"Downloading {local_path.name}: {done}/{size}")
            if self.stop_requested.is_set():
                raise RuntimeError("Transfer stopped")

        sftp.get(remote_path, str(temp_local), callback=callback)
        temp_local.replace(local_path)

    def _upload_directory(self, local_dir: Path, remote_dir: str) -> None:
        sftp = self.client.ensure()
        self._mkdir_p(sftp, remote_dir)
        for file_path in [p for p in local_dir.rglob("*") if p.is_file()]:
            relative = file_path.relative_to(local_dir).as_posix()
            self._upload_file(file_path, self.normalize_remote_path(posixpath.join(remote_dir, relative)))

    def _download_directory(self, remote_dir: str, local_dir: Path) -> None:
        local_dir.mkdir(parents=True, exist_ok=True)
        for remote_file in self._collect_remote_files(remote_dir):
            relative = posixpath.relpath(remote_file, remote_dir)
            self._download_file(remote_file, local_dir / relative)

    def _collect_remote_files(self, remote_dir: str) -> list[str]:
        sftp = self.client.ensure()
        files: list[str] = []
        for attr in sftp.listdir_attr(remote_dir):
            path = self.normalize_remote_path(posixpath.join(remote_dir, attr.filename))
            if stat.S_ISDIR(attr.st_mode):
                files.extend(self._collect_remote_files(path))
            else:
                files.append(path)
        return files

    def _create_remote_folder_worker(self, name: str) -> None:
        sftp = self.client.ensure()
        remote_path = self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), name))
        self._mkdir_p(sftp, remote_path)
        self.enqueue_log(f"Created folder: {remote_path}")
        self.refresh_remote_list(sync=True)

    def _rename_remote_worker(self, old_name: str, new_name: str) -> None:
        sftp = self.client.ensure()
        current = self.normalize_remote_path(self.remote_path_var.get())
        sftp.rename(self.normalize_remote_path(posixpath.join(current, old_name)), self.normalize_remote_path(posixpath.join(current, new_name)))
        self.enqueue_log(f"Renamed {old_name} -> {new_name}")
        self.refresh_remote_list(sync=True)

    def _delete_remote_worker(self, name: str, entry_type: str) -> None:
        sftp = self.client.ensure()
        remote_path = self.normalize_remote_path(posixpath.join(self.remote_path_var.get(), name))
        if entry_type == "dir":
            self._delete_remote_tree(sftp, remote_path)
        else:
            sftp.remove(remote_path)
        self.enqueue_log(f"Deleted {remote_path}")
        self.refresh_remote_list(sync=True)

    def _delete_remote_tree(self, sftp: paramiko.SFTPClient, remote_dir: str) -> None:
        for attr in sftp.listdir_attr(remote_dir):
            path = self.normalize_remote_path(posixpath.join(remote_dir, attr.filename))
            if stat.S_ISDIR(attr.st_mode):
                self._delete_remote_tree(sftp, path)
            else:
                sftp.remove(path)
        sftp.rmdir(remote_dir)

    def _mkdir_p(self, sftp: paramiko.SFTPClient, remote_dir: str) -> None:
        if remote_dir in {"", "/"}:
            return
        current = "/"
        for part in [p for p in remote_dir.split("/") if p]:
            current = posixpath.join(current, part)
            try:
                sftp.stat(current)
            except IOError:
                sftp.mkdir(current)

    def _read_remote_bytes(self, remote_path: str) -> bytes:
        sftp = self.client.ensure()
        with sftp.file(remote_path, "rb") as handle:
            return handle.read()

    def _write_remote_bytes(self, remote_path: str, content: bytes) -> None:
        sftp = self.client.ensure()
        self._mkdir_p(sftp, posixpath.dirname(remote_path))
        temp_remote = f"{remote_path}.editing"
        with sftp.file(temp_remote, "wb") as handle:
            handle.write(content)
        try:
            sftp.remove(remote_path)
        except IOError:
            pass
        sftp.rename(temp_remote, remote_path)

    def _open_remote_editor_window(self, remote_path: str) -> None:
        raw = self._retry_operation(f"Read remote file {posixpath.basename(remote_path)}", lambda: self._read_remote_bytes(remote_path))
        text = raw.decode("utf-8", errors="replace")
        self.root.after(0, lambda: self._show_editor_window(remote_path, text))

    def _show_editor_window(self, remote_path: str, text: str) -> None:
        window = tk.Toplevel(self.root)
        window.title(f"Edit Remote File: {remote_path}")
        window.geometry("980x720")
        window.rowconfigure(1, weight=1)
        window.columnconfigure(0, weight=1)

        header = ttk.Frame(window, padding=10)
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(0, weight=1)
        ttk.Label(header, text=remote_path).grid(row=0, column=0, sticky="w")

        editor = tk.Text(window, wrap="none", undo=True)
        editor.grid(row=1, column=0, sticky="nsew")
        editor.insert("1.0", text)
        y_scroll = ttk.Scrollbar(window, orient="vertical", command=editor.yview)
        y_scroll.grid(row=1, column=1, sticky="ns")
        x_scroll = ttk.Scrollbar(window, orient="horizontal", command=editor.xview)
        x_scroll.grid(row=2, column=0, sticky="ew")
        editor.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)

        footer = ttk.Frame(window, padding=10)
        footer.grid(row=3, column=0, sticky="ew")
        footer.columnconfigure(0, weight=1)
        status = tk.StringVar(value="Loaded")
        ttk.Label(footer, textvariable=status).grid(row=0, column=0, sticky="w")

        def save() -> None:
            content = editor.get("1.0", "end-1c").encode("utf-8")
            self.run_in_worker(lambda: self._save_remote_editor_content(remote_path, content, status))

        ttk.Button(footer, text="Save to Proxmox", command=save, style="Accent.TButton").grid(row=0, column=1, padx=(10, 0))
        ttk.Button(footer, text="Close", command=window.destroy).grid(row=0, column=2, padx=(10, 0))

    def _save_remote_editor_content(self, remote_path: str, content: bytes, status: tk.StringVar) -> None:
        self._retry_operation(f"Save remote file {posixpath.basename(remote_path)}", lambda: self._write_remote_bytes(remote_path, content))
        self.root.after(0, lambda: status.set("Saved to Proxmox"))
        self.refresh_remote_list(sync=True)

    def _open_remote_in_system_editor(self, remote_path: str) -> None:
        local_path = self.editor_temp_dir / remote_path.strip("/").replace("/", "__")
        self._retry_operation(f"Prepare editor file {posixpath.basename(remote_path)}", lambda: self._download_file(remote_path, local_path))
        self._launch_system_editor(local_path)
        self._start_editor_watch(remote_path, local_path)
        self.enqueue_log(f"Opened in local editor: {local_path}")

    def _launch_system_editor(self, local_path: Path) -> None:
        if sys.platform == "darwin":
            subprocess.Popen(["open", str(local_path)])
        elif sys.platform.startswith("linux"):
            subprocess.Popen(["xdg-open", str(local_path)])
        elif sys.platform.startswith("win"):
            os.startfile(str(local_path))
        else:
            raise RuntimeError(f"Unsupported platform: {sys.platform}")

    def _start_editor_watch(self, remote_path: str, local_path: Path) -> None:
        existing = self.editor_watchers.pop(local_path, None)
        if existing is not None:
            existing.set()
        stop_event = threading.Event()
        self.editor_watchers[local_path] = stop_event

        def watcher() -> None:
            last_mtime = local_path.stat().st_mtime
            while not stop_event.is_set():
                time.sleep(1)
                if not local_path.exists():
                    continue
                current = local_path.stat().st_mtime
                if current <= last_mtime:
                    continue
                last_mtime = current
                time.sleep(0.7)
                try:
                    self._retry_operation(f"Sync editor file {posixpath.basename(remote_path)}", lambda: self._upload_file(local_path, remote_path))
                    self.refresh_remote_list(sync=True)
                except Exception as exc:
                    self.enqueue_log(f"Editor sync failed: {exc}")

        threading.Thread(target=watcher, daemon=True).start()

    @staticmethod
    def normalize_remote_path(path: str) -> str:
        normalized = posixpath.normpath(path.strip() or "/")
        return normalized if normalized.startswith("/") else f"/{normalized}"

    @staticmethod
    def format_size(size: int) -> str:
        units = ["B", "KB", "MB", "GB", "TB"]
        value = float(size)
        for unit in units:
            if value < 1024 or unit == units[-1]:
                return f"{int(value)} B" if unit == "B" else f"{value:.1f} {unit}"
            value /= 1024
        return f"{size} B"

    def on_close(self) -> None:
        self._save_config()
        for stop_event in self.editor_watchers.values():
            stop_event.set()
        self.client.close()
        shutil.rmtree(self.editor_temp_dir, ignore_errors=True)
        self.root.destroy()


def main() -> None:
    root = TkinterDnD.Tk() if TkinterDnD is not None else tk.Tk()
    ProxmoxFileManagerApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
