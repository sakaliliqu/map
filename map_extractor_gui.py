#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Unity `.bundle` 地图数据全量提取工具 —— 图形界面版 (Tkinter)
==============================================================
可直接双击 `run_gui.bat` 或执行 `py map_extractor_gui.py` 启动：
  - 图形化选择 `.bundle` 资源目录与输出目录（自动记住上次路径）
  - 一键扫描全部地图并按 地图 ID / 区域名 / 地图名 实时搜索多选
  - 支持批量全量导出或指定地图导出，可选开关小地图 PNG、link 地形继承、中文名关联等
  - 后台线程执行，带实时进度条、实时日志、停止按钮与一键打开输出目录
  - 仅依赖 Python 内置 tkinter + 项目核心模块 extract_maps.py / bundle_io.py，无需额外安装 UI 库
"""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = SCRIPT_DIR / "gui_config.json"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    import extract_maps
except ImportError as exc:
    root = tk.Tk()
    root.withdraw()
    messagebox.showerror(
        "缺少核心模块",
        f"未能导入同目录下的 extract_maps.py / bundle_io.py：\n{exc}\n\n"
        "请确保仓库中的全部 .py 文件在同一个文件夹内。",
    )
    sys.exit(1)


def enable_windows_dpi_awareness() -> None:
    """在 Windows 高分屏下启用 DPI 感知，避免界面模糊。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception as exc:
        print(f"[INFO] 跳过 DPI 感知设置: {type(exc).__name__}: {exc}", file=sys.stderr)


def open_folder_in_explorer(path: Path) -> None:
    """跨平台在文件管理器中打开目录。"""
    target = path.resolve()
    target.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        os.startfile(str(target))  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target)])


def parse_map_ids_text(raw: str) -> List[str]:
    """解析输入框中的地图 ID（支持逗号、分号、空格、换行分隔），自动规整为 9 位前导零。"""
    tokens = [tok.strip() for tok in re.split(r"[\s,;，；]+", raw.strip()) if tok.strip()]
    seen: Set[str] = set()
    out: List[str] = []
    for tok in tokens:
        mid = extract_maps.normalize_map_id(tok)
        if mid not in seen:
            seen.add(mid)
            out.append(mid)
    return out


class _QueueLogStream:
    """将后台线程中的 stderr 警告/错误安全转发到 UI 日志队列。"""

    def __init__(self, msg_queue: "queue.Queue[Tuple[str, Any]]") -> None:
        self._queue = msg_queue
        self._buf = ""

    def write(self, text: str) -> int:
        if not text:
            return 0
        self._buf += text
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            stripped = line.rstrip()
            if stripped:
                tag = "error" if "[ERROR]" in stripped else ("warn" if "[WARN]" in stripped else "info")
                self._queue.put(("log", (stripped, tag)))
        return len(text)

    def flush(self) -> None:
        if self._buf.strip():
            stripped = self._buf.rstrip()
            tag = "error" if "[ERROR]" in stripped else ("warn" if "[WARN]" in stripped else "info")
            self._queue.put(("log", (stripped, tag)))
            self._buf = ""


class MapPickerDialog(tk.Toplevel):
    """可搜索、可多选的地图浏览器弹窗，支持按 ID / 区域名 / 地图名即时筛选。"""

    def __init__(
        self,
        parent: tk.Tk,
        map_rows: List[Tuple[str, str, str, str]],
        on_confirm,
    ) -> None:
        super().__init__(parent)
        self.title(f"选择地图（共 {len(map_rows)} 张）")
        self.geometry("780x520")
        self.minsize(640, 400)
        self.transient(parent)
        self.grab_set()

        self._all_rows = map_rows
        self._filtered_rows: List[Tuple[str, str, str, str]] = list(map_rows)
        self._on_confirm = on_confirm

        self._build_ui()
        self._populate_tree(self._filtered_rows)

    def _build_ui(self) -> None:
        top = ttk.Frame(self, padding=(10, 10, 10, 6))
        top.pack(fill=tk.X)

        ttk.Label(top, text="搜索（ID / 区域 / 地图名）：").pack(side=tk.LEFT)
        self._search_var = tk.StringVar()
        self._search_var.trace_add("write", lambda *_: self._apply_filter())
        entry = ttk.Entry(top, textvariable=self._search_var)
        entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(6, 8))
        entry.focus_set()

        self._count_label = ttk.Label(top, text=f"显示 {len(self._all_rows)} / {len(self._all_rows)}")
        self._count_label.pack(side=tk.RIGHT)

        mid = ttk.Frame(self, padding=(10, 0, 10, 6))
        mid.pack(fill=tk.BOTH, expand=True)

        cols = ("map_id", "street", "name", "path")
        self._tree = ttk.Treeview(mid, columns=cols, show="headings", selectmode="extended")
        self._tree.heading("map_id", text="地图 ID")
        self._tree.heading("street", text="区域 (streetName)")
        self._tree.heading("name", text="地图名 (mapName)")
        self._tree.heading("path", text="来源路径")
        self._tree.column("map_id", width=110, anchor=tk.W, stretch=False)
        self._tree.column("street", width=160, anchor=tk.W)
        self._tree.column("name", width=210, anchor=tk.W)
        self._tree.column("path", width=260, anchor=tk.W)

        ysb = ttk.Scrollbar(mid, orient=tk.VERTICAL, command=self._tree.yview)
        xsb = ttk.Scrollbar(mid, orient=tk.HORIZONTAL, command=self._tree.xview)
        self._tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)

        self._tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        mid.rowconfigure(0, weight=1)
        mid.columnconfigure(0, weight=1)

        self._tree.bind("<Double-1>", lambda _e: self._confirm_selected())

        bottom = ttk.Frame(self, padding=(10, 6, 10, 10))
        bottom.pack(fill=tk.X)

        ttk.Button(bottom, text="全选当前筛选结果", command=self._select_all_visible).pack(side=tk.LEFT)
        ttk.Button(bottom, text="取消选择", command=lambda: self._tree.selection_remove(self._tree.selection())).pack(
            side=tk.LEFT, padx=(6, 0)
        )

        ttk.Button(bottom, text="取消", command=self.destroy).pack(side=tk.RIGHT)
        ttk.Button(bottom, text="填入选中地图 ID", command=self._confirm_selected).pack(side=tk.RIGHT, padx=(0, 8))

    def _populate_tree(self, rows: List[Tuple[str, str, str, str]]) -> None:
        self._tree.delete(*self._tree.get_children())
        for mid, street, mname, cpath in rows:
            self._tree.insert("", tk.END, iid=mid, values=(mid, street, mname, cpath))
        self._count_label.config(text=f"显示 {len(rows)} / {len(self._all_rows)}")

    def _apply_filter(self) -> None:
        kw = self._search_var.get().strip().lower()
        if not kw:
            self._filtered_rows = list(self._all_rows)
        else:
            tokens = kw.split()
            self._filtered_rows = [
                row
                for row in self._all_rows
                if all(tok in f"{row[0]} {row[1]} {row[2]} {row[3]}".lower() for tok in tokens)
            ]
        self._populate_tree(self._filtered_rows)

    def _select_all_visible(self) -> None:
        children = self._tree.get_children()
        if children:
            self._tree.selection_set(children)

    def _confirm_selected(self) -> None:
        selected = list(self._tree.selection())
        if not selected:
            messagebox.showinfo("提示", "请先在列表中选中至少一张地图（可按住 Ctrl/Shift 多选，或点左下角全选筛选结果）。", parent=self)
            return
        self._on_confirm(selected)
        self.destroy()


class MapExtractorApp:
    """地图数据全量提取工具 GUI 主窗口。"""

    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title("Unity .bundle 地图数据全量提取工具")
        self.root.geometry("920x680")
        self.root.minsize(780, 560)

        self._msg_queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._busy = False
        self._cached_scan: Optional[Tuple[str, List[Tuple[str, str, str, str]]]] = None

        cfg = self._load_config()
        default_bundle = cfg.get("bundle_dir") or self._guess_default_bundle_dir()
        default_output = cfg.get("output_dir") or str((SCRIPT_DIR / "output").resolve())

        self.bundle_dir_var = tk.StringVar(value=default_bundle)
        self.output_dir_var = tk.StringVar(value=default_output)
        self.mode_var = tk.StringVar(value=cfg.get("mode", "all"))
        self.map_ids_var = tk.StringVar(value=cfg.get("map_ids", "100000000, 100010000, 101000000"))

        self.export_png_var = tk.BooleanVar(value=bool(cfg.get("export_png", True)))
        self.resolve_link_var = tk.BooleanVar(value=bool(cfg.get("resolve_link", True)))
        self.attach_names_var = tk.BooleanVar(value=bool(cfg.get("attach_names", True)))
        self.export_index_var = tk.BooleanVar(value=bool(cfg.get("export_index", True)))
        self.compact_json_var = tk.BooleanVar(value=bool(cfg.get("compact_json", False)))

        self.status_var = tk.StringVar(value="就绪：请选择 .bundle 资源目录后点击「开始导出」或「扫描地图列表」。")
        self.path_preview_var = tk.StringVar()

        self._build_ui()
        self._update_path_preview()
        self._update_mode_state()
        self.output_dir_var.trace_add("write", lambda *_: self._update_path_preview())
        self.bundle_dir_var.trace_add("write", lambda *_: self._invalidate_scan_cache())

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(60, self._poll_queue)

    @staticmethod
    def _guess_default_bundle_dir() -> str:
        cand = Path(extract_maps.BUNDLE_DIR)
        if cand.exists():
            return str(cand)
        return str(SCRIPT_DIR)

    @staticmethod
    def _load_config() -> Dict[str, Any]:
        if not CONFIG_FILE.is_file():
            return {}
        try:
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[WARN] 读取 gui_config.json 失败，将使用默认配置: {type(exc).__name__}: {exc}", file=sys.stderr)
            return {}

    def _save_config(self) -> None:
        data = {
            "bundle_dir": self.bundle_dir_var.get().strip(),
            "output_dir": self.output_dir_var.get().strip(),
            "mode": self.mode_var.get(),
            "map_ids": self.map_ids_var.get().strip(),
            "export_png": self.export_png_var.get(),
            "resolve_link": self.resolve_link_var.get(),
            "attach_names": self.attach_names_var.get(),
            "export_index": self.export_index_var.get(),
            "compact_json": self.compact_json_var.get(),
        }
        try:
            CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as exc:
            print(f"[WARN] 保存 gui_config.json 失败: {type(exc).__name__}: {exc}", file=sys.stderr)

    def _build_ui(self) -> None:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
        elif "clam" in style.theme_names():
            style.theme_use("clam")

        container = ttk.Frame(self.root, padding=12)
        container.pack(fill=tk.BOTH, expand=True)

        # ---- 1. 目录选择区 ----
        path_frame = ttk.LabelFrame(container, text="1. 资源目录与输出目录", padding=10)
        path_frame.pack(fill=tk.X, pady=(0, 8))
        path_frame.columnconfigure(1, weight=1)

        ttk.Label(path_frame, text="资源目录 (.bundle)：").grid(row=0, column=0, sticky=tk.W, pady=4)
        self.bundle_entry = ttk.Entry(path_frame, textvariable=self.bundle_dir_var)
        self.bundle_entry.grid(row=0, column=1, sticky="ew", padx=8, pady=4)
        self.btn_browse_bundle = ttk.Button(path_frame, text="选择目录...", command=self._choose_bundle_dir)
        self.btn_browse_bundle.grid(row=0, column=2, pady=4)

        ttk.Label(path_frame, text="输出根目录：").grid(row=1, column=0, sticky=tk.W, pady=4)
        self.output_entry = ttk.Entry(path_frame, textvariable=self.output_dir_var)
        self.output_entry.grid(row=1, column=1, sticky="ew", padx=8, pady=4)
        self.btn_browse_output = ttk.Button(path_frame, text="选择目录...", command=self._choose_output_dir)
        self.btn_browse_output.grid(row=1, column=2, pady=4)

        ttk.Label(path_frame, textvariable=self.path_preview_var, foreground="#555555").grid(
            row=2, column=1, columnspan=2, sticky=tk.W, padx=8, pady=(2, 0)
        )

        # ---- 2. 导出范围与选项 ----
        opt_frame = ttk.LabelFrame(container, text="2. 导出范围与选项", padding=10)
        opt_frame.pack(fill=tk.X, pady=(0, 8))
        opt_frame.columnconfigure(1, weight=1)

        mode_row = ttk.Frame(opt_frame)
        mode_row.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, 6))
        self.rb_all = ttk.Radiobutton(
            mode_row, text="批量导出全部地图", variable=self.mode_var, value="all", command=self._update_mode_state
        )
        self.rb_all.pack(side=tk.LEFT)
        self.rb_selected = ttk.Radiobutton(
            mode_row,
            text="仅导出指定地图 ID（逗号/空格分隔）：",
            variable=self.mode_var,
            value="selected",
            command=self._update_mode_state,
        )
        self.rb_selected.pack(side=tk.LEFT, padx=(18, 6))

        self.map_ids_entry = ttk.Entry(mode_row, textvariable=self.map_ids_var)
        self.map_ids_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))

        self.btn_scan_maps = ttk.Button(mode_row, text="扫描并挑选地图...", command=self._start_scan_maps)
        self.btn_scan_maps.pack(side=tk.RIGHT)

        chk_row1 = ttk.Frame(opt_frame)
        chk_row1.grid(row=1, column=0, columnspan=3, sticky="w", pady=(2, 2))
        self.chk_png = ttk.Checkbutton(chk_row1, text="导出小地图 PNG", variable=self.export_png_var)
        self.chk_png.pack(side=tk.LEFT, padx=(0, 16))
        self.chk_link = ttk.Checkbutton(
            chk_row1, text="自动继承 info.link 复用地形与小地图", variable=self.resolve_link_var
        )
        self.chk_link.pack(side=tk.LEFT, padx=(0, 16))
        self.chk_names = ttk.Checkbutton(chk_row1, text="关联中文地图/怪物/NPC 名称", variable=self.attach_names_var)
        self.chk_names.pack(side=tk.LEFT)

        chk_row2 = ttk.Frame(opt_frame)
        chk_row2.grid(row=2, column=0, columnspan=3, sticky="w", pady=(2, 0))
        self.chk_index = ttk.Checkbutton(chk_row2, text="生成总索引 maps_index.json", variable=self.export_index_var)
        self.chk_index.pack(side=tk.LEFT, padx=(0, 16))
        self.chk_compact = ttk.Checkbutton(
            chk_row2, text="紧凑 JSON（无缩进，减小体积）", variable=self.compact_json_var
        )
        self.chk_compact.pack(side=tk.LEFT)

        # ---- 3. 操作按钮与进度条 ----
        ctrl_frame = ttk.Frame(container)
        ctrl_frame.pack(fill=tk.X, pady=(0, 6))

        self.btn_start = ttk.Button(ctrl_frame, text="开始导出", command=self._start_export)
        self.btn_start.pack(side=tk.LEFT)
        self.btn_stop = ttk.Button(ctrl_frame, text="停止", command=self._request_stop, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=(8, 0))
        self.btn_open_out = ttk.Button(ctrl_frame, text="打开输出目录", command=self._open_output_dir)
        self.btn_open_out.pack(side=tk.LEFT, padx=(8, 0))

        ttk.Button(ctrl_frame, text="清空日志", command=self._clear_log).pack(side=tk.RIGHT)
        ttk.Button(ctrl_frame, text="复制日志", command=self._copy_log).pack(side=tk.RIGHT, padx=(0, 6))

        prog_frame = ttk.Frame(container)
        prog_frame.pack(fill=tk.X, pady=(0, 8))
        self.progress = ttk.Progressbar(prog_frame, mode="determinate", maximum=100)
        self.progress.pack(fill=tk.X)
        ttk.Label(prog_frame, textvariable=self.status_var).pack(anchor=tk.W, pady=(4, 0))

        # ---- 4. 实时日志区 ----
        log_frame = ttk.LabelFrame(container, text="导出日志（每张地图一行摘要）", padding=6)
        log_frame.pack(fill=tk.BOTH, expand=True)

        mono_font = ("Consolas", 9) if sys.platform == "win32" else ("DejaVu Sans Mono", 9)
        self.log_text = tk.Text(log_frame, wrap=tk.NONE, state=tk.DISABLED, font=mono_font)
        ysb = ttk.Scrollbar(log_frame, orient=tk.VERTICAL, command=self.log_text.yview)
        xsb = ttk.Scrollbar(log_frame, orient=tk.HORIZONTAL, command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)

        self.log_text.tag_configure("ok", foreground="#1b5e20")
        self.log_text.tag_configure("info", foreground="#1e3a5f")
        self.log_text.tag_configure("warn", foreground="#b26a00")
        self.log_text.tag_configure("error", foreground="#b71c1c")

        self.log_text.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        log_frame.rowconfigure(0, weight=1)
        log_frame.columnconfigure(0, weight=1)

    def _update_path_preview(self) -> None:
        base = self.output_dir_var.get().strip() or str(SCRIPT_DIR / "output")
        out_p = Path(base)
        self.path_preview_var.set(f"JSON 目录: {out_p / 'maps'}   |   小地图 PNG 目录: {out_p / 'minimaps'}")

    def _update_mode_state(self) -> None:
        if self._busy:
            return
        state = tk.NORMAL if self.mode_var.get() == "selected" else tk.DISABLED
        self.map_ids_entry.configure(state=state)

    def _invalidate_scan_cache(self) -> None:
        self._cached_scan = None

    def _set_busy(self, busy: bool, allow_stop: bool = False) -> None:
        self._busy = busy
        ctrl_state = tk.DISABLED if busy else tk.NORMAL
        for widget in (
            self.bundle_entry,
            self.output_entry,
            self.btn_browse_bundle,
            self.btn_browse_output,
            self.rb_all,
            self.rb_selected,
            self.btn_scan_maps,
            self.chk_png,
            self.chk_link,
            self.chk_names,
            self.chk_index,
            self.chk_compact,
            self.btn_start,
        ):
            widget.configure(state=ctrl_state)
        self.map_ids_entry.configure(
            state=(tk.NORMAL if (not busy and self.mode_var.get() == "selected") else tk.DISABLED)
        )
        self.btn_stop.configure(state=(tk.NORMAL if (busy and allow_stop) else tk.DISABLED))

    def _choose_bundle_dir(self) -> None:
        init_dir = self.bundle_dir_var.get().strip()
        if not init_dir or not Path(init_dir).exists():
            init_dir = str(SCRIPT_DIR)
        chosen = filedialog.askdirectory(title="选择包含 .bundle 的资源目录", initialdir=init_dir)
        if chosen:
            # 若用户选了游戏根目录或 StreamingAssets，自动提示可直达 aa\w（即便不切也能递归找到）
            p = Path(chosen)
            aa_w = p / "Maplestory_Classic_Data" / "StreamingAssets" / "aa" / "w"
            aa_w2 = p / "StreamingAssets" / "aa" / "w"
            if aa_w.is_dir():
                p = aa_w
            elif aa_w2.is_dir():
                p = aa_w2
            self.bundle_dir_var.set(str(p))
            self._save_config()

    def _choose_output_dir(self) -> None:
        init_dir = self.output_dir_var.get().strip()
        if not init_dir or not Path(init_dir).exists():
            init_dir = str(SCRIPT_DIR)
        chosen = filedialog.askdirectory(title="选择导出输出根目录", initialdir=init_dir)
        if chosen:
            self.output_dir_var.set(chosen)
            self._save_config()

    def _open_output_dir(self) -> None:
        out_base = Path(self.output_dir_var.get().strip() or (SCRIPT_DIR / "output"))
        try:
            open_folder_in_explorer(out_base)
        except Exception as exc:
            messagebox.showerror("打开目录失败", f"无法打开目录 {out_base}：\n{type(exc).__name__}: {exc}")

    def _append_log_lines(self, entries: List[Tuple[str, str]]) -> None:
        if not entries:
            return
        self.log_text.configure(state=tk.NORMAL)
        for line, tag in entries:
            self.log_text.insert(tk.END, line + "\n", tag)
        # 避免超长日志占用过多内存（保留最近 6000 行）
        line_count = int(self.log_text.index("end-1c").split(".")[0])
        if line_count > 6000:
            self.log_text.delete("1.0", f"{line_count - 5000}.0")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _clear_log(self) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.delete("1.0", tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _copy_log(self) -> None:
        content = self.log_text.get("1.0", tk.END).strip()
        self.root.clipboard_clear()
        self.root.clipboard_append(content)
        self.status_var.set("已复制当前日志到剪贴板。")

    def _validate_bundle_path(self) -> Optional[Path]:
        raw = self.bundle_dir_var.get().strip()
        if not raw:
            messagebox.showwarning("未选择资源目录", "请先点击「选择目录...」选择包含 .bundle 文件的资源目录。")
            return None
        p = Path(raw).expanduser()
        if not p.exists():
            messagebox.showerror("目录不存在", f"所选路径不存在：\n{p}")
            return None
        return p

    # ---- 扫描地图列表（弹窗多选） ----

    def _start_scan_maps(self) -> None:
        bundle_path = self._validate_bundle_path()
        if bundle_path is None:
            return

        key = str(bundle_path.resolve())
        if self._cached_scan is not None and self._cached_scan[0] == key:
            self._open_map_picker(self._cached_scan[1])
            return

        self._save_config()
        self._set_busy(True, allow_stop=False)
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set("正在扫描资源目录中的地图清单与中文名称表...")
        self._append_log_lines([(f"[INFO] 正在扫描地图列表: {bundle_path}", "info")])

        def worker() -> None:
            old_stderr = sys.stderr
            stream = _QueueLogStream(self._msg_queue)
            sys.stderr = stream  # type: ignore[assignment]
            store = None
            try:
                UnityPy = extract_maps.import_unitypy()
                map_bundles, string_bundles, _, _ = extract_maps.discover_relevant_bundles(UnityPy, bundle_path)
                if not map_bundles:
                    self._msg_queue.put(("scan_error", f"在 {bundle_path} 下未找到包含地图 `.wzjson` 的 `.bundle` 文件。"))
                    return
                strings = (
                    extract_maps.load_string_tables(UnityPy, string_bundles)
                    if string_bundles
                    else extract_maps.StringTables()
                )
                store = extract_maps.MapSourceStore(UnityPy, map_bundles)
                rows: List[Tuple[str, str, str, str]] = []
                for mid in sorted(store.entries.keys()):
                    _, cpath, _ = store.entries[mid]
                    se = strings.lookup_map(mid) or {}
                    street = str(se.get("streetName") or "")
                    mname = str(se.get("mapName") or "")
                    rows.append((mid, street, mname, cpath))
                self._msg_queue.put(("scan_done", (key, rows)))
            except BaseException as exc:
                self._msg_queue.put(("scan_error", f"{type(exc).__name__}: {exc}"))
            finally:
                if store is not None:
                    store.close()
                stream.flush()
                sys.stderr = old_stderr

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _open_map_picker(self, rows: List[Tuple[str, str, str, str]]) -> None:
        def on_selected(ids: List[str]) -> None:
            self.mode_var.set("selected")
            self.map_ids_var.set(", ".join(ids))
            self._update_mode_state()
            self._save_config()
            self.status_var.set(f"已选中 {len(ids)} 张地图，点击「开始导出」即可导出。")

        MapPickerDialog(self.root, rows, on_selected)

    # ---- 开始全量 / 指定导出 ----

    def _start_export(self) -> None:
        bundle_path = self._validate_bundle_path()
        if bundle_path is None:
            return

        out_base_str = self.output_dir_var.get().strip()
        if not out_base_str:
            messagebox.showwarning("未选择输出目录", "请选择导出输出根目录。")
            return

        target_ids: Optional[List[str]] = None
        if self.mode_var.get() == "selected":
            target_ids = parse_map_ids_text(self.map_ids_var.get())
            if not target_ids:
                messagebox.showwarning("未填写地图 ID", "当前为「指定地图 ID」模式，请填写至少一个地图 ID 或点击「扫描并挑选地图...」。")
                return

        out_base = Path(out_base_str).expanduser()
        json_dir = out_base / "maps"
        png_dir = out_base / "minimaps"
        export_png = self.export_png_var.get()
        resolve_link = self.resolve_link_var.get()
        attach_names = self.attach_names_var.get()
        export_index = self.export_index_var.get()
        json_indent = None if self.compact_json_var.get() else 2

        self._save_config()
        self._stop_event.clear()
        self._set_busy(True, allow_stop=True)
        self.progress.configure(mode="indeterminate")
        self.progress.start(12)
        self.status_var.set("正在初始化并扫描 .bundle 包...")

        def worker() -> None:
            old_stderr = sys.stderr
            stream = _QueueLogStream(self._msg_queue)
            sys.stderr = stream  # type: ignore[assignment]
            t0 = time.perf_counter()
            store = None
            minimap_exporter = None
            try:
                UnityPy = extract_maps.import_unitypy()
                self._msg_queue.put(("log", (f"[INFO] UnityPy 版本: {getattr(UnityPy, '__version__', 'unknown')}", "info")))
                self._msg_queue.put(("log", (f"[INFO] 扫描资源目录: {bundle_path}", "info")))

                map_bundles, string_bundles, sheet_bundles, skipped_errors = extract_maps.discover_relevant_bundles(
                    UnityPy, bundle_path
                )
                if not map_bundles:
                    self._msg_queue.put(
                        ("export_failed", f"在 {bundle_path} 下未找到包含地图 `.wzjson` 的 `.bundle` 文件。")
                    )
                    return

                self._msg_queue.put(("log", (f"[INFO] 地图包 ({len(map_bundles)}): {[p.name for p in map_bundles]}", "info")))
                self._msg_queue.put(("log", (f"[INFO] 名称包 ({len(string_bundles)}): {[p.name for p in string_bundles]}", "info")))
                self._msg_queue.put(("log", (f"[INFO] 图集包 ({len(sheet_bundles)}): {[p.name for p in sheet_bundles]}", "info")))

                if self._stop_event.is_set():
                    self._msg_queue.put(("export_stopped", "用户已在初始化阶段取消导出。"))
                    return

                strings = (
                    extract_maps.load_string_tables(UnityPy, string_bundles)
                    if (attach_names and string_bundles)
                    else extract_maps.StringTables()
                )
                if attach_names:
                    self._msg_queue.put(
                        (
                            "log",
                            (
                                f"[INFO] 名称表已加载: 地图名={len(strings.maps)} | 怪物名={len(strings.mobs)} | NPC名={len(strings.npcs)}",
                                "info",
                            ),
                        )
                    )

                store = extract_maps.MapSourceStore(UnityPy, map_bundles)
                if sheet_bundles:
                    minimap_exporter = extract_maps.MinimapExporter(
                        UnityPy, sheet_bundles, include_resources=export_png
                    )
                    self._msg_queue.put(
                        (
                            "log",
                            (f"[INFO] 小地图图集索引完成: {minimap_exporter.indexed_map_count} 张地图", "info"),
                        )
                    )

                all_ids = sorted(store.entries.keys())
                if target_ids is not None:
                    missing = [m for m in target_ids if m not in store.entries]
                    if missing:
                        self._msg_queue.put(("log", (f"[WARN] 以下指定地图 ID 未找到: {missing}", "warn")))
                    work_ids = [m for m in target_ids if m in store.entries]
                else:
                    work_ids = all_ids

                if not work_ids:
                    self._msg_queue.put(("export_failed", "没有可导出的目标地图。"))
                    return

                total = len(work_ids)
                self._msg_queue.put(("progress_init", total))
                json_dir.mkdir(parents=True, exist_ok=True)

                index_rows: List[Dict[str, Any]] = []
                exported_ok = 0
                exported_err = 0
                png_exported_set: Set[str] = set()
                stopped = False

                for idx, mid in enumerate(work_ids, 1):
                    if self._stop_event.is_set():
                        stopped = True
                        break
                    try:
                        doc = extract_maps.extract_single_map(
                            mid,
                            store,
                            strings,
                            minimap_exporter,
                            resolve_link=resolve_link,
                            export_png=export_png,
                            png_output_dir=png_dir,
                            json_output_dir=json_dir,
                        )
                        out_json = json_dir / f"{mid}.json"
                        with out_json.open("w", encoding="utf-8") as f:
                            json.dump(doc, f, ensure_ascii=False, indent=json_indent, allow_nan=False)

                        exported_ok += 1
                        mm = doc.get("miniMap")
                        if isinstance(mm, dict) and mm.get("png_file"):
                            png_exported_set.add(str(mm["png_file"]))

                        self._msg_queue.put(("log", (extract_maps.format_map_summary_line(doc), "ok")))

                        if export_index:
                            portal_targets = sorted(
                                {
                                    extract_maps.normalize_map_id(p["tm"])
                                    for p in doc["portal"]
                                    if p.get("tm") is not None and str(p["tm"]) != "999999999"
                                }
                            )
                            index_rows.append(
                                {
                                    "map_id": mid,
                                    "streetName": doc["names"].get("streetName"),
                                    "mapName": doc["names"].get("mapName"),
                                    "town": doc["info"].get("town"),
                                    "link": doc["link"].get("target_raw"),
                                    "stats": doc["stats"],
                                    "minimap_png": mm.get("png_file") if isinstance(mm, dict) else None,
                                    "portal_targets": portal_targets,
                                    "json_file": f"{mid}.json",
                                }
                            )
                    except Exception as exc:
                        exported_err += 1
                        self._msg_queue.put(("log", (f"[ERROR] 导出地图 {mid} 失败: {type(exc).__name__}: {exc}", "error")))

                    elapsed = time.perf_counter() - t0
                    self._msg_queue.put(
                        ("progress", (idx, total, exported_ok, exported_err, len(png_exported_set), elapsed))
                    )

                if export_index and index_rows:
                    index_path = json_dir / "maps_index.json"
                    index_payload = {
                        "total_maps": len(index_rows),
                        "exported_ok": exported_ok,
                        "exported_err": exported_err,
                        "unique_minimap_pngs": len(png_exported_set),
                        "partial_stopped": stopped,
                        "source_map_bundles": [p.name for p in map_bundles],
                        "source_string_bundles": strings.source_bundles,
                        "source_sheet_bundles": [p.name for p in sheet_bundles],
                        "maps": index_rows,
                    }
                    with index_path.open("w", encoding="utf-8") as f:
                        json.dump(index_payload, f, ensure_ascii=False, indent=2, allow_nan=False)
                    self._msg_queue.put(("log", (f"[INFO] 已写入总索引: {index_path.resolve()}", "info")))

                elapsed = time.perf_counter() - t0
                summary = (
                    f"{'已中止' if stopped else '全部导出完成'}！耗时 {elapsed:.2f}s | "
                    f"成功: {exported_ok} 张 | 失败: {exported_err} 张 | "
                    f"小地图 PNG: {len(png_exported_set)} 张 | 跳过损坏包: {len(skipped_errors)} 个"
                )
                self._msg_queue.put(("log", (f"[DONE] {summary}", "warn" if stopped else "info")))
                self._msg_queue.put(("export_stopped" if stopped else "export_done", summary))
            except BaseException as exc:
                self._msg_queue.put(("export_failed", f"{type(exc).__name__}: {exc}"))
            finally:
                if store is not None:
                    store.close()
                if minimap_exporter is not None:
                    minimap_exporter.close()
                stream.flush()
                sys.stderr = old_stderr

        self._worker_thread = threading.Thread(target=worker, daemon=True)
        self._worker_thread.start()

    def _request_stop(self) -> None:
        self._stop_event.set()
        self.btn_stop.configure(state=tk.DISABLED)
        self.status_var.set("正在停止，等待当前地图写完并释放文件句柄...")

    def _poll_queue(self) -> None:
        log_batch: List[Tuple[str, str]] = []
        try:
            for _ in range(300):
                kind, payload = self._msg_queue.get_nowait()
                if kind == "log":
                    log_batch.append(payload)
                elif kind == "progress_init":
                    self.progress.stop()
                    self.progress.configure(mode="determinate", maximum=max(1, int(payload)), value=0)
                    self.status_var.set(f"开始导出：共 {payload} 张地图...")
                elif kind == "progress":
                    idx, total, ok_cnt, err_cnt, png_cnt, elapsed = payload
                    self.progress.configure(value=idx)
                    pct = (idx / total * 100.0) if total else 100.0
                    self.status_var.set(
                        f"进度: {idx} / {total} ({pct:.1f}%) | 成功: {ok_cnt} | 失败: {err_cnt} | "
                        f"小地图 PNG: {png_cnt} | 耗时: {elapsed:.1f}s"
                    )
                elif kind == "scan_done":
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=0)
                    self._set_busy(False)
                    cache_key, rows = payload
                    self._cached_scan = (cache_key, rows)
                    self.status_var.set(f"扫描完成：共发现 {len(rows)} 张地图。")
                    log_batch.append((f"[INFO] 扫描完成：共发现 {len(rows)} 张地图。", "info"))
                    self._append_log_lines(log_batch)
                    log_batch.clear()
                    self._open_map_picker(rows)
                elif kind == "scan_error":
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=0)
                    self._set_busy(False)
                    self.status_var.set(f"扫描失败: {payload}")
                    log_batch.append((f"[ERROR] 扫描失败: {payload}", "error"))
                    messagebox.showerror("扫描失败", str(payload))
                elif kind == "export_done":
                    self.progress.stop()
                    self._set_busy(False)
                    self.status_var.set(str(payload))
                elif kind == "export_stopped":
                    self.progress.stop()
                    self._set_busy(False)
                    self.status_var.set(str(payload))
                elif kind == "export_failed":
                    self.progress.stop()
                    self.progress.configure(mode="determinate", value=0)
                    self._set_busy(False)
                    self.status_var.set(f"导出失败: {payload}")
                    log_batch.append((f"[ERROR] 导出失败: {payload}", "error"))
                    messagebox.showerror("导出失败", str(payload))
        except queue.Empty:
            pass
        finally:
            if log_batch:
                self._append_log_lines(log_batch)
        self.root.after(60, self._poll_queue)

    def _on_close(self) -> None:
        if self._busy:
            if not messagebox.askyesno("确认退出", "当前任务仍在运行，确定要停止并退出吗？"):
                return
            self._stop_event.set()
        self._save_config()
        self.root.destroy()


def main() -> int:
    enable_windows_dpi_awareness()
    root = tk.Tk()
    MapExtractorApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
