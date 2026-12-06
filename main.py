# -*- coding: utf-8 -*-
"""
main.py — 抖音直播录制软件（GUI 主程序）

功能：
  - 多直播间同时录制（每个房间独立 ffmpeg 进程并行工作）
  - 实时预览（ffmpeg JPEG 帧流 + PIL 渲染，一次一个房间）
  - 扫码登录自动保存 Cookie（或手动粘贴 Cookie 备用）
  - 自动监测开播/下播、断线自动重试续录
  - 首次启动需同意免责声明，窗口底部常驻声明
"""

import io
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from config import load_settings, save_settings, ensure_dirs
from cookie_store import (load_cookies, save_cookies, clear_cookies,
                          is_logged_in, cookie_header, parse_cookie_string)
from douyin_api import parse_live_url, fetch_room_info, ApiError
from ffmpeg_utils import check_ffmpeg
from login import qr_login
from preview import PreviewManager
from recorder import RoomRecorder, sanitize_name, recover_orphan_ts

# PyInstaller 冻结运行时：
#  - 产品根目录 = exe 所在目录（onedir 模式下即 dist/master）
#  - playwright 浏览器内核放在根目录下的 ms-playwright 子目录
#  - 图标随包放在根目录下
_FROZEN = getattr(sys, "frozen", False)
if _FROZEN:
    _PRODUCT_DIR = os.path.dirname(os.path.abspath(sys.executable))
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH",
                          os.path.join(_PRODUCT_DIR, "ms-playwright"))

DISCLAIMER = (
    "免责声明：本软件仅供个人学习、资料备份与存档使用。请在获得权利人授权的前提下录制内容，"
    "严禁将录制内容用于二次传播、商业用途或任何违法用途。录制行为可能违反抖音平台用户协议，"
    "由此产生的一切风险与后果由使用者自行承担。继续使用即表示您已阅读并同意本声明。"
)

APP_TITLE = "抖音直播录屏大师_BY吾爱出品"
# 冻结态下 __file__ 指向临时解压目录（_MEIPASS），图标实际放在 exe 同级目录
if _FROZEN:
    ICON_PATH = os.path.join(_PRODUCT_DIR, "portal.ico")
else:
    ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "portal.ico")
QQ_GROUP = "1127775899"

STATUS_TEXT = {
    0: "未开播",
    1: "预告中",
    2: "直播中",
    3: "播放中",
    4: "已结束",
}


class Room:
    """一个被监测的直播间"""

    def __init__(self, url: str, web_rid: str):
        self.url = url
        self.web_rid = web_rid
        self.nickname = ""
        self.title = ""
        self.status = 0
        self.is_live = False
        self.flv_url = ""
        self.hls_url = ""
        self.last_error = ""
        self.recorder = None
        self.auto_record = True   # 开播自动录制开关（用户手动停止/关闭后不再自动开录）
        self.monitor = True       # 监视开关（False = 暂停请求该房间，省流量）

    def to_dict(self) -> dict:
        return {"url": self.url, "web_rid": self.web_rid,
                "auto_record": self.auto_record, "monitor": self.monitor}

    @classmethod
    def from_dict(cls, d: dict):
        room = cls(d.get("url", ""), d.get("web_rid", ""))
        room.auto_record = bool(d.get("auto_record", True))
        room.monitor = bool(d.get("monitor", True))
        return room


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.settings = load_settings()
        # 从本地配置恢复上次添加的直播间（链接持久保存）
        self.rooms = [Room.from_dict(d) for d in self.settings.get("rooms", [])
                      if isinstance(d, dict) and d.get("web_rid")]
        self.events = queue.Queue()    # 线程 → GUI 事件队列
        self.stopping = False
        self.login_busy = False
        self._offline_hits = {}       # room -> 连续「确认未开播」次数，防接口抖动误停录
        self._preview_gen = 0         # 预览代次，防止旧预览的回调/定时器串到新预览
        # 缓存设置值：监测/录制线程只读这里，绝不跨线程访问 Tk 变量
        self._cfg_cache = {
            "output_dir": self.settings.get("output_dir", ""),
            "video_format": self.settings.get("video_format", "flv"),
            "quality": self.settings.get("quality", "origin"),
            "monitor_interval": self.settings.get("monitor_interval", 30),
        }

        self.ffmpeg_path, self.ffprobe_path = check_ffmpeg()
        # 启动时恢复上次崩溃/强关留下的未封装 TS 中间文件 → MP4
        try:
            out_base = (self.settings.get("output_dir") or os.path.join(
                os.path.expanduser("~"), "Downloads", "抖音直播录制"))
            rec_out = os.path.join(out_base, "抖音")
            if os.path.isdir(rec_out):
                n = recover_orphan_ts(rec_out, self.ffmpeg_path, on_log=self.log)
                if n:
                    self.log(f"已自动恢复 {n} 个上次未正常封装的录像文件")
        except Exception:
            pass
        self.preview = None
        self.preview_room = None
        self._latest_frame = None      # (jpeg_bytes, ts)
        self._photo = None             # 防止 PhotoImage 被 GC

        root.title(APP_TITLE)
        root.geometry("1080x780")
        root.minsize(960, 680)
        if os.path.exists(ICON_PATH):
            try:
                root.iconbitmap(ICON_PATH)
            except Exception:
                pass
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._build_menu()
        self._build_ui()
        self._apply_ffmpeg_warning()
        self._refresh_login_label()
        if self.rooms:
            self._refresh_tree()
            self.log(f"已从本地恢复 {len(self.rooms)} 个直播间（含监视/自动录制设置）")

        # 事件轮询（GUI 线程）
        self.root.after(100, self._poll_events)
        # 监测线程
        self.monitor_thread = threading.Thread(target=self._monitor_loop, daemon=True,
                                               name="monitor")
        self.monitor_thread.start()

    # ================= UI =================

    def _build_menu(self):
        """顶部菜单栏：关于 / 一键复制反馈交流Q群号"""
        menubar = tk.Menu(self.root, tearoff=0)
        about_menu = tk.Menu(menubar, tearoff=0)
        about_menu.add_command(label="关于本软件", command=self.show_about)
        about_menu.add_separator()
        about_menu.add_command(label="一键复制反馈交流Q群号",
                               command=lambda: self.copy_qq_group(show_tip=True))
        menubar.add_cascade(label="关于", menu=about_menu)
        self.root.config(menu=menubar)

    def copy_qq_group(self, btn=None, show_tip=False) -> bool:
        """把群号写入系统剪贴板，方便直接粘贴到 QQ 搜索加群。"""
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(QQ_GROUP)
            self.root.update_idletasks()   # 让 Tk 立即取得剪贴板所有权
        except Exception as e:
            messagebox.showerror(APP_TITLE, f"复制失败：{e}")
            return False
        self.log(f"已复制反馈交流Q群号：{QQ_GROUP}")
        if btn is not None:
            try:
                btn.configure(text="已复制 ✓")
                btn.after(1800, lambda: btn.winfo_exists() and
                          btn.configure(text="一键复制群号"))
            except Exception:
                pass
        if show_tip:
            messagebox.showinfo(APP_TITLE,
                                f"反馈交流Q群号已复制：{QQ_GROUP}\n"
                                "直接在 QQ 搜索框粘贴即可加群")
        return True

    def show_about(self):
        win = tk.Toplevel(self.root)
        win.title("关于")
        win.resizable(False, False)
        win.transient(self.root)
        if os.path.exists(ICON_PATH):
            try:
                win.iconbitmap(ICON_PATH)
            except Exception:
                pass

        ttk.Label(win, text=APP_TITLE,
                  font=("Microsoft YaHei", 12, "bold")).pack(pady=(20, 6))
        ttk.Label(win, text="反馈交流Q群", font=("Microsoft YaHei", 10)).pack()

        row = ttk.Frame(win)
        row.pack(pady=10)
        ent = ttk.Entry(row, justify="center", width=16,
                        font=("Consolas", 13, "bold"))
        ent.insert(0, QQ_GROUP)
        ent.configure(state="readonly")   # 也支持手动选中 Ctrl+C
        ent.pack(side="left", padx=(0, 8))
        btn = ttk.Button(row, text="一键复制群号",
                         command=lambda: self.copy_qq_group(btn=btn))
        btn.pack(side="left")

        ttk.Label(win, text="复制后在 QQ 搜索框粘贴即可加群",
                  foreground="#666").pack(pady=(2, 10))
        ttk.Label(win, text=DISCLAIMER, wraplength=360,
                  foreground="#888", justify="center").pack(padx=16)
        ttk.Button(win, text="关闭", command=win.destroy).pack(pady=(12, 16))

        # 高度按内容自适应（免责文字较长，固定高度会裁掉底部按钮），并居中于主窗口
        win.update_idletasks()
        w = max(410, win.winfo_reqwidth() + 14)
        h = win.winfo_reqheight() + 8
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 2
        win.geometry(f"{w}x{h}+{max(x, 0)}+{max(y, 0)}")
        win.grab_set()
        ent.focus_set()

    def _build_ui(self):
        pad = {"padx": 6, "pady": 4}

        # ---- 顶部：添加直播间 ----
        top = ttk.LabelFrame(self.root, text="添加直播间（每行一个链接，支持 live.douyin.com/xxx 与 v.douyin.com 短链）")
        top.pack(fill="x", **pad)
        self.url_text = tk.Text(top, height=3, width=90, wrap="none")
        self.url_text.pack(side="left", fill="both", expand=True, padx=(6, 4), pady=6)
        ttk.Button(top, text="添加房间", command=self.add_rooms).pack(side="left", padx=(0, 6))

        # ---- 登录区 ----
        login_bar = ttk.Frame(self.root)
        login_bar.pack(fill="x", **pad)
        ttk.Button(login_bar, text="扫码登录抖音", command=self.do_qr_login).pack(side="left")
        self.login_var = tk.StringVar(value="登录状态：检测中…")
        ttk.Label(login_bar, textvariable=self.login_var).pack(side="left", padx=8)
        ttk.Button(login_bar, text="手动粘贴 Cookie", command=self.manual_cookie_dialog).pack(side="left", padx=4)
        ttk.Button(login_bar, text="清除 Cookie", command=self.clear_login).pack(side="left")

        # ---- 中部：左列表 + 右预览 ----
        mid = ttk.Frame(self.root)
        mid.pack(fill="both", expand=True, **pad)

        left = ttk.Frame(mid)
        left.pack(side="left", fill="both", expand=True)
        cols = ("nickname", "status", "auto_record", "monitor", "url")
        self.tree = ttk.Treeview(left, columns=cols, show="headings", height=12)
        self.tree.heading("nickname", text="主播")
        self.tree.heading("status", text="状态")
        self.tree.heading("auto_record", text="自动录制")
        self.tree.heading("monitor", text="监听")
        self.tree.heading("url", text="链接")
        self.tree.column("nickname", width=110, anchor="center")
        self.tree.column("status", width=80, anchor="center")
        self.tree.column("auto_record", width=70, anchor="center")
        self.tree.column("monitor", width=55, anchor="center")
        self.tree.column("url", width=230)
        self.tree.pack(side="top", fill="both", expand=True)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._on_select())

        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=(4, 0))
        ttk.Button(btns, text="开始录制", command=lambda: self.room_action("start")).pack(side="left")
        ttk.Button(btns, text="停止录制", command=lambda: self.room_action("stop")).pack(side="left", padx=4)
        ttk.Button(btns, text="实时预览", command=self.start_preview).pack(side="left")
        # 每房间独立开关：监视（是否轮询该房间） / 自动录制（开播是否自动开录）
        self.monitor_btn = ttk.Button(btns, text="监视:开", width=9, command=self.toggle_monitor)
        self.monitor_btn.pack(side="left", padx=(10, 0))
        self.autorec_btn = ttk.Button(btns, text="自动录制:开", width=11, command=self.toggle_auto_record)
        self.autorec_btn.pack(side="left", padx=4)
        ttk.Button(btns, text="移除房间", command=self.remove_room).pack(side="left", padx=4)
        ttk.Button(btns, text="全部开始", command=self.start_all).pack(side="left")
        ttk.Button(btns, text="全部停止", command=self.stop_all).pack(side="left", padx=4)

        right = ttk.LabelFrame(mid, text="实时预览")
        right.pack(side="right", fill="both", padx=(6, 0))
        right.configure(width=460)
        right.pack_propagate(False)
        self.preview_label = tk.Label(right, text="选择「直播中」的房间\n点击「实时预览」", bg="black",
                                      fg="#888", font=("Microsoft YaHei", 10))
        self.preview_label.pack(fill="both", expand=True, padx=6, pady=6)

        # ---- 预览声音控制（默认静音，手动开声） ----
        audio_bar = ttk.Frame(right)
        audio_bar.pack(fill="x", padx=6, pady=(0, 2))
        self.audio_btn = ttk.Button(audio_bar, text="🔊 开启声音", width=11,
                                    command=self._toggle_audio)
        self.audio_btn.pack(side="left")
        ttk.Label(audio_bar, text="音量").pack(side="left", padx=(8, 2))
        self.volume_var = tk.IntVar(value=60)
        self.volume_scale = ttk.Scale(audio_bar, from_=0, to=100, length=200,
                                      orient="horizontal",
                                      command=self._on_volume_change)
        self.volume_scale.set(60)
        self.volume_scale.pack(side="left", fill="x", expand=True)
        ttk.Label(audio_bar, text="默认静音，开声后此处调音量", foreground="#888",
                  font=("Microsoft YaHei", 8)).pack(side="left", padx=6)

        ttk.Button(right, text="停止预览", command=self.stop_preview).pack(pady=(2, 6))

        # ---- 设置区 ----
        settings_bar = ttk.LabelFrame(self.root, text="设置")
        settings_bar.pack(fill="x", **pad)
        ttk.Label(settings_bar, text="保存目录:").pack(side="left", padx=(6, 2))
        self.outdir_var = tk.StringVar(value=self.settings["output_dir"])
        ttk.Entry(settings_bar, textvariable=self.outdir_var, width=42).pack(side="left")
        ttk.Button(settings_bar, text="浏览…", command=self.choose_dir).pack(side="left", padx=2)

        ttk.Label(settings_bar, text="格式:").pack(side="left", padx=(10, 2))
        self.fmt_var = tk.StringVar(value=self.settings["video_format"])
        ttk.Combobox(settings_bar, textvariable=self.fmt_var, width=5, state="readonly",
                     values=["flv", "mp4", "ts", "mkv"]).pack(side="left")

        ttk.Label(settings_bar, text="清晰度:").pack(side="left", padx=(10, 2))
        self.quality_var = tk.StringVar(value=self.settings["quality"])
        ttk.Combobox(settings_bar, textvariable=self.quality_var, width=7, state="readonly",
                     values=["origin", "uhd", "hd", "sd", "ld"]).pack(side="left")

        ttk.Label(settings_bar, text="监测间隔(秒):").pack(side="left", padx=(10, 2))
        self.interval_var = tk.IntVar(value=self.settings["monitor_interval"])
        ttk.Spinbox(settings_bar, textvariable=self.interval_var, from_=10, to=600,
                    increment=5, width=5).pack(side="left")

        # ---- 日志 ----
        log_frame = ttk.LabelFrame(self.root, text="日志")
        log_frame.pack(fill="x", **pad)
        self.log_text = tk.Text(log_frame, height=8, state="disabled", wrap="word",
                                font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True, padx=6, pady=4)

        # ---- 底部免责声明 ----
        disclaimer = ttk.Label(self.root, text=DISCLAIMER, wraplength=1040,
                               foreground="#666", font=("Microsoft YaHei", 8),
                               justify="left")
        disclaimer.pack(fill="x", side="bottom", padx=8, pady=(2, 6))

        # 设置项变化即同步到线程安全缓存（监测/录制线程不碰 Tk 变量）
        for var in (self.outdir_var, self.fmt_var, self.quality_var, self.interval_var):
            try:
                var.trace_add("write", lambda *_: self._sync_setting_cache())
            except Exception:
                pass
        self._sync_setting_cache()

    @staticmethod
    def _safe_int(value, default: int) -> int:
        """Spinbox 允许手动输入，非法内容不能让监测线程/关窗流程崩掉。"""
        try:
            return max(10, int(float(value)))
        except Exception:
            return default

    def _sync_setting_cache(self):
        try:
            self._cfg_cache["output_dir"] = self.outdir_var.get()
            self._cfg_cache["video_format"] = self.fmt_var.get()
            self._cfg_cache["quality"] = self.quality_var.get()
            self._cfg_cache["monitor_interval"] = self._safe_int(
                self.interval_var.get(), 30)
        except Exception:
            pass  # Tk 变量偶发读取失败时沿用旧值

    def _apply_ffmpeg_warning(self):
        if not self.ffmpeg_path:
            messagebox.showwarning(
                "缺少 ffmpeg",
                "未在系统中找到 ffmpeg。录制与预览功能不可用。\n\n"
                "请安装 ffmpeg 并确保其在 PATH 中：\n"
                "https://www.gyan.dev/ffmpeg/builds/ （下载 release 完整版解压后将 bin 目录加入 PATH）",
            )
            self.log("未找到 ffmpeg，录制/预览功能不可用")
        else:
            self.log(f"ffmpeg 就绪：{self.ffmpeg_path}")

    def _refresh_login_label(self):
        cookies = self._current_cookies()
        if is_logged_in(cookies):
            self.login_var.set("登录状态：已登录（Cookie 已自动保存，请求将自动携带）")
        elif cookies:
            self.login_var.set("登录状态：未登录（本地 Cookie 无有效登录态）")
        else:
            self.login_var.set("登录状态：未登录（仅可录制公开直播间；点「扫码登录」录制付费/限制直播间）")

    def _current_cookies(self) -> list:
        if self.settings.get("manual_cookie"):
            return parse_cookie_string(self.settings["manual_cookie"])
        return load_cookies()

    # ================= 事件与日志 =================

    def log(self, msg: str):
        ts = time.strftime("%H:%M:%S")
        self.events.put(("log", f"[{ts}] {msg}"))

    def _poll_events(self):
        try:
            while True:
                kind, payload = self.events.get_nowait()
                # 单个事件处理出错不能让整个事件循环停摆（否则日志/列表永久不刷新）
                try:
                    if kind == "log":
                        self._append_log(payload)
                    elif kind == "room_update":
                        self._refresh_tree()
                    elif kind == "frame":
                        self._render_frame(payload)
                    elif kind == "preview_stopped":
                        self._on_preview_stopped(payload)
                    elif kind == "checked":
                        room, after = payload
                        if after:
                            after(room)
                    elif kind == "login_result":
                        self._on_login_result(payload)
                    elif kind == "login_status":
                        self.login_var.set(f"登录状态：{payload}")
                except Exception as e:
                    try:
                        self._append_log(f"[事件异常] {kind}: {e}")
                    except Exception:
                        pass
        except queue.Empty:
            pass
        except Exception as e:
            try:
                self._append_log(f"[事件循环异常] {e}")
            except Exception:
                pass
        finally:
            if not self.stopping:
                try:
                    self.root.after(100, self._poll_events)
                except Exception:
                    pass

    def _append_log(self, line: str):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line + "\n")
        self.log_text.see("end")
        # 限制日志行数
        if int(self.log_text.index("end-1c").split(".")[0]) > 500:
            self.log_text.delete("1.0", "50.0")
        self.log_text.configure(state="disabled")

    # ================= 房间管理 =================

    def add_rooms(self):
        raw = self.url_text.get("1.0", "end").strip()
        if not raw:
            return
        cookie_hdr = self._cookie_header()
        added, failed = 0, []
        new_rooms = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                web_rid = parse_live_url(line, cookie_hdr)
            except ApiError as e:
                failed.append(f"{line}（{e}）")
                continue
            if any(r.web_rid == web_rid for r in self.rooms):
                continue
            room = Room(line, web_rid)
            self.rooms.append(room)
            new_rooms.append(room)
            added += 1
        self.url_text.delete("1.0", "end")
        self._save_rooms()
        self._refresh_tree()
        msg = f"已添加 {added} 个直播间（链接已保存，重启软件不丢失）"
        if failed:
            msg += "；失败：" + "；".join(failed)
        self.log(msg)
        if new_rooms:
            # 后台逐个解析，避免同步网络请求把界面卡住几十秒
            self._check_rooms_async(new_rooms)

    def _selected_room(self):
        sel = self.tree.selection()
        if not sel:
            return None
        idx = int(sel[0])
        if 0 <= idx < len(self.rooms):
            return self.rooms[idx]
        return None

    def remove_room(self):
        room = self._selected_room()
        if not room:
            return
        if room.recorder and room.recorder.running:
            room.recorder.stop()
        if self.preview_room is room:
            self.stop_preview()
        self.rooms.remove(room)
        self._offline_hits.pop(room.web_rid, None)
        self._save_rooms()
        self._refresh_tree()
        self.log(f"已移除房间：{room.nickname or room.web_rid}（已从保存列表删除）")

    def _save_rooms(self):
        """把房间列表（含监视/自动录制开关）持久化到 settings"""
        self.settings["rooms"] = [r.to_dict() for r in self.rooms]
        save_settings(self.settings)

    # ================= 每房间开关：监视 / 自动录制 =================

    def toggle_monitor(self):
        """切换选中房间的监视状态：关 = 暂停轮询该房间（只保留在列表里）"""
        room = self._selected_room()
        if not room:
            messagebox.showinfo("提示", "请先在列表中选择一个房间")
            return
        room.monitor = not room.monitor
        self._save_rooms()
        if room.monitor:
            self.log(f"已开启监视：{room.nickname or room.web_rid}")
            self._check_room_async(room)  # 后台立即查一次，不卡界面
        else:
            self.log(f"已暂停监视：{room.nickname or room.web_rid}（不再轮询，链接仍保留在列表）")
        self.events.put(("room_update", None))

    def toggle_auto_record(self):
        """切换「开播自动录制」策略：只决定"下次监测到开播是否自动开录"，
        不打断当前正在进行的录制（要停当前录制请用「停止录制」按钮）"""
        room = self._selected_room()
        if not room:
            messagebox.showinfo("提示", "请先在列表中选择一个房间")
            return
        room.auto_record = not room.auto_record
        self._save_rooms()
        recording = room.recorder is not None and room.recorder.running
        if room.auto_record:
            # 开启策略：若正在直播且没在录，立即开录（符合开开关的意图）
            if room.is_live and not recording:
                self._start_recording(room)
                self.log(f"已开启自动录制：{room.nickname or room.web_rid}（房间正在直播，已开始录制）")
            elif recording:
                self.log(f"已开启自动录制：{room.nickname or room.web_rid}（当前录制不受影响）")
            else:
                self.log(f"已开启自动录制：{room.nickname or room.web_rid}（监测到开播将自动开始录制）")
        else:
            # 关闭策略：绝不停当前录制，只让"下次开播不自动录"
            if recording:
                self.log(f"已关闭自动录制：{room.nickname or room.web_rid}"
                         f"（下次开播不再自动录；当前录制不受影响，将继续）")
            else:
                self.log(f"已关闭自动录制：{room.nickname or room.web_rid}（下次开播不再自动录）")
        self.events.put(("room_update", None))

    def room_action(self, action: str):
        room = self._selected_room()
        if not room:
            messagebox.showinfo("提示", "请先在列表中选择一个房间")
            return
        if action == "start":
            room.auto_record = True
            self._save_rooms()

            def proceed(r):
                if r not in self.rooms:
                    return
                if r.is_live and (r.flv_url or r.hls_url):
                    self._start_recording(r)
                else:
                    messagebox.showinfo("提示", "该房间当前未开播或未取到流地址")

            if not room.is_live or not (room.flv_url or room.hls_url):
                # 网络查询放后台，完成后回 GUI 线程继续，界面不假死
                self._check_room_async(room, proceed)
            else:
                proceed(room)
        elif action == "stop":
            room.auto_record = False   # 尊重手动停止，监测循环不再自动重启
            self._save_rooms()
            if room.recorder and room.recorder.running:
                room.recorder.stop()
                self.log(f"已手动停止录制：{room.nickname or room.web_rid}")

    def stop_all(self):
        for room in self.rooms:
            room.auto_record = False
            if room.recorder and room.recorder.running:
                room.recorder.stop()
        self._save_rooms()
        self.log("已停止全部录制")

    def start_all(self):
        """一键开始：对所有未在录的房间开录（恢复 auto_record）"""
        started = 0
        for room in self.rooms:
            room.auto_record = True
            if room.is_live and not (room.recorder and room.recorder.running):
                self._start_recording(room)
                started += 1
        self._save_rooms()
        self.log(f"全部开始：已启动 {started} 个房间的录制")
        self.events.put(("room_update", None))

    def _cookie_header(self) -> str:
        return cookie_header(self._current_cookies())

    # ================= 录制控制 =================

    def _start_recording(self, room: Room):
        # 注意：本方法会被监测线程调用，只能读线程安全缓存，不能碰 Tk 控件/弹窗
        if not self.ffmpeg_path:
            self.log("未找到 ffmpeg，无法录制（请检查环境）")
            return
        if room.recorder and room.recorder.running:
            return
        url = room.flv_url or room.hls_url
        if not url:
            self.log(f"[{room.nickname or room.web_rid}] 无可用流地址，跳过录制")
            return
        base_dir = self._cfg_cache.get("output_dir") or os.path.join(
            os.path.expanduser("~"), "Downloads", "抖音直播录制")
        nickname = sanitize_name(room.nickname or room.web_rid)
        rec = RoomRecorder(
            nickname=nickname,
            url=url,
            out_dir=os.path.join(base_dir, "抖音"),
            fmt=self._cfg_cache.get("video_format", "flv"),
            ffmpeg_path=self.ffmpeg_path,
            on_log=self.log,
            on_state=lambda state, r=room: self.events.put(("room_update", r)),
            retry_delay=int(self.settings.get("retry_delay", 10) or 10),
        )
        room.recorder = rec
        rec.start()
        self.log(f"开始录制：{room.nickname or room.web_rid}")
        self.events.put(("room_update", room))

    # ================= 预览 =================

    def start_preview(self):
        room = self._selected_room()
        if not room:
            messagebox.showinfo("提示", "请先选择要预览的房间")
            return
        if not self.ffmpeg_path:
            messagebox.showwarning("缺少 ffmpeg", "未找到 ffmpeg，无法预览")
            return
        if not (room.flv_url or room.hls_url):
            # 后台取流地址，完成后回 GUI 线程真正启动预览（不卡界面）
            self._check_room_async(room, self._do_start_preview)
        else:
            self._do_start_preview(room)

    def _do_start_preview(self, room):
        if room not in self.rooms:
            return
        url = room.flv_url or room.hls_url
        if not url:
            messagebox.showinfo("提示", "该房间当前未开播或未取到流地址，无法预览")
            return
        self.stop_preview()
        gen = self._preview_gen          # stop_preview 已推进代次
        self.preview_room = room
        self.preview = PreviewManager(
            ffmpeg_path=self.ffmpeg_path,
            on_frame=self._on_preview_frame,
            on_error=lambda msg: self.log(f"[预览] {msg}"),
            on_stopped=lambda g=gen: self.events.put(("preview_stopped", g)),
        )
        self.preview.start(url)
        # 预览声音：默认静音，按钮复位；音量按滑块当前值
        self.preview.set_muted(True)
        try:
            vol = int(self.volume_var.get()) / 100.0
        except Exception:
            vol = 0.6
        self.preview.set_volume(vol)
        self.audio_btn.configure(text="🔊 开启声音")
        self.log(f"开始预览：{room.nickname or room.web_rid}（声音默认静音，点「开启声音」可放声）")
        self._preview_tick(gen)

    def stop_preview(self):
        self._preview_gen += 1        # 作废旧预览的定时器与回调
        if self.preview:
            self.preview.stop()
            self.preview = None
        if self.preview_room:
            self.log(f"停止预览：{self.preview_room.nickname or self.preview_room.web_rid}")
        self.preview_room = None
        self._latest_frame = None
        self.audio_btn.configure(text="🔊 开启声音")
        self.preview_label.configure(image="", text="预览已停止", bg="black", fg="#888")

    def _toggle_audio(self):
        """开/关预览声音（默认静音，防止突放吓到人）"""
        if not self.preview:
            messagebox.showinfo("提示", "请先开始实时预览")
            return
        muted = self.preview.muted
        self.preview.set_muted(not muted)
        if muted:
            self.audio_btn.configure(text="🔇 静音")
            self.log(f"[预览] 已开启声音（音量 {self.volume_var.get()}%）")
        else:
            self.audio_btn.configure(text="🔊 开启声音")
            self.log("[预览] 已静音")

    def _on_volume_change(self, value):
        """音量滑块拖动（0-100）"""
        try:
            v = int(float(value))
        except (TypeError, ValueError):
            return
        self.volume_var.set(v)
        if self.preview:
            self.preview.set_volume(v / 100.0)

    def _on_preview_frame(self, jpeg_bytes: bytes):
        # 帧渲染由 _preview_tick 定时拉取，这里只缓存最新帧，
        # 不再往事件队列塞每帧事件（原实现会堆积大量空事件）
        self._latest_frame = (jpeg_bytes, time.time())

    def _preview_tick(self, gen=None):
        """GUI 线程：按 ~8fps 渲染最新帧；代次不匹配立即终止，杜绝定时器多链累积"""
        if gen is None:
            gen = self._preview_gen
        if gen != self._preview_gen or not self.preview_room:
            return
        if self._latest_frame:
            data, ts = self._latest_frame
            if time.time() - ts < 10:  # 超过 10 秒没有新帧则不渲染旧帧
                try:
                    img = Image.open(io.BytesIO(data)).convert("RGB")
                    lw = self.preview_label.winfo_width() or 440
                    lh = self.preview_label.winfo_height() or 300
                    img.thumbnail((lw - 4, lh - 4))
                    self._photo = ImageTk.PhotoImage(img)
                    self.preview_label.configure(image=self._photo, text="")
                except Exception:
                    pass
        if self.preview_room and gen == self._preview_gen:
            self.root.after(120, lambda: self._preview_tick(gen))

    def _render_frame(self, _):
        # 帧渲染由 _preview_tick 定时完成，这里仅保留兼容
        pass

    def _on_preview_stopped(self, gen=None):
        # 旧预览迟到的断开事件不能把新预览清掉
        if gen is not None and gen != self._preview_gen:
            return
        if self.preview_room:
            self.log("[预览] 画面流已断开（可能直播结束或网络中断）")
        if self.preview:
            self.preview.stop()       # 同时收掉音频进程，避免残留
        self._preview_gen += 1        # 终止渲染定时链
        self.preview_label.configure(text="预览已断开", bg="black", fg="#888")
        self.audio_btn.configure(text="🔊 开启声音")
        self.preview = None
        self.preview_room = None
        self._latest_frame = None

    # ================= 登录 =================

    def do_qr_login(self):
        if self.login_busy:
            return
        self.login_busy = True
        self.login_var.set("登录状态：正在打开浏览器，请扫码…")

        def worker():
            try:
                cookies = qr_login(on_status=lambda s: self.events.put(("login_status", {
                    "opening": "正在打开浏览器，请扫码…",
                    "waiting": "等待扫码（请在弹窗中完成登录）",
                    "success": "登录成功，正在保存 Cookie…",
                    "closed": "已取消登录（窗口被关闭）",
                    "timeout": "登录超时，请重试",
                }.get(s, s))))
                self.events.put(("login_result", cookies))
            except Exception as e:
                self.events.put(("login_result", []))
                self.log(f"扫码登录出错：{e}")

        threading.Thread(target=worker, daemon=True, name="qr-login").start()

    def _on_login_result(self, cookies: list):
        self.login_busy = False
        if cookies:
            save_cookies(cookies)
            self.settings["manual_cookie"] = ""
            save_settings(self.settings)
            self.log(f"扫码登录成功，Cookie 已自动保存（{len(cookies)} 项）")
        else:
            self.log("扫码登录未完成（取消/超时/失败）")
        self._refresh_login_label()

    def manual_cookie_dialog(self):
        win = tk.Toplevel(self.root)
        win.title("手动粘贴 Cookie")
        win.geometry("640x300")
        win.transient(self.root)
        ttk.Label(win, text="从浏览器复制抖音网站的 Cookie 整串粘贴到下面（备用方案）：",
                  wraplength=600).pack(padx=10, pady=(10, 4))
        text = tk.Text(win, height=9, width=80)
        text.pack(fill="both", expand=True, padx=10, pady=4)

        def on_save():
            raw = text.get("1.0", "end").strip()
            if raw:
                self.settings["manual_cookie"] = raw
                save_settings(self.settings)
                self.log("已保存手动粘贴的 Cookie")
                self._refresh_login_label()
            win.destroy()

        ttk.Button(win, text="保存", command=on_save).pack(pady=8)

    def clear_login(self):
        if messagebox.askyesno("确认", "确定清除本地保存的 Cookie 吗？"):
            clear_cookies()
            self.settings["manual_cookie"] = ""
            save_settings(self.settings)
            self._refresh_login_label()
            self.log("已清除本地 Cookie")

    # ================= 监测循环 =================

    def _effective_interval(self) -> int:
        """自适应轮询间隔：让录制的起止点贴近真实开播/下播时刻。

        固定 30s 轮询时，开播最晚晚 30s 才开录、下播最晚晚 30s 才停，
        视频首尾就会"提前/延迟"一大截。这里在不改用户设置的前提下自动缩短期：
        - 有房间正在录制 → 最多 10s 复查，下播及时停、少一段尾部空转；
        - 有开启自动录制但未开播的房间 → 最多 15s 复查，开播及时开录；
        - 其余情况沿用用户设置，避免无谓请求。
        """
        configured = self._safe_int(self._cfg_cache.get("monitor_interval", 30), 30)
        rooms = list(self.rooms)
        if any(r.recorder and r.recorder.running for r in rooms):
            return min(configured, 10)
        if any(r.auto_record and r.monitor and not r.is_live for r in rooms):
            return min(configured, 15)
        return configured

    def _monitor_loop(self):
        while not self.stopping:
            interval = self._effective_interval()
            self._check_all_rooms()
            self.events.put(("room_update", None))
            # 可中断的 sleep
            for _ in range(interval):
                if self.stopping:
                    break
                time.sleep(1)

    def _check_all_rooms(self, cookie_hdr: str = None):
        """轮询一遍所有房间；「已暂停监视」的房间不请求（省流量）"""
        if cookie_hdr is None:
            cookie_hdr = self._cookie_header()
        for room in list(self.rooms):
            if self.stopping:
                break
            if not room.monitor:
                continue
            try:
                self._check_room(room, cookie_hdr)
            except Exception as e:
                # 单个房间异常不能让整个监测线程退出（否则软件静默停止监测）
                self.log(f"[{room.nickname or room.web_rid}] 监测异常：{e}")
            time.sleep(1)  # 房间间错峰，避免请求过密

    def _check_room_async(self, room: Room, after=None):
        """后台查询单个房间；after(room) 会在 GUI 线程执行（可为 None）。"""
        def worker():
            try:
                self._check_room(room)
            except Exception as e:
                self.log(f"[{room.nickname or room.web_rid}] 查询异常：{e}")
            self.events.put(("checked", (room, after)))

        threading.Thread(target=worker, daemon=True, name="check-room").start()

    def _check_rooms_async(self, rooms: list):
        """后台顺序查询多个房间（添加房间时用，避免界面卡住）。"""
        def worker():
            hdr = self._cookie_header()
            for r in rooms:
                if self.stopping:
                    return
                try:
                    self._check_room(r, hdr)
                except Exception as e:
                    self.log(f"[{r.web_rid}] 查询异常：{e}")
                time.sleep(0.5)

        threading.Thread(target=worker, daemon=True, name="check-rooms").start()

    def _check_room(self, room: Room, cookie_hdr: str = None):
        if cookie_hdr is None:
            cookie_hdr = self._cookie_header()
        try:
            info = fetch_room_info(room.web_rid, cookie_hdr,
                                   quality=self._cfg_cache.get("quality", "origin"))
        except Exception as e:
            room.last_error = str(e)
            self.events.put(("room_update", room))
            return

        # 关键：网络抖动 / 风控导致的请求失败（ok=False）绝不能当成"下播"，
        # 否则一次偶发超时就会把正在进行的录制停掉，产生一堆碎片文件。
        if not info.get("ok"):
            room.last_error = info.get("error", "") or "请求失败"
            self.events.put(("room_update", room))
            return

        room.status = info.get("status", 0)
        room.is_live = (info.get("status") == 2 and bool(info.get("flv_url") or info.get("hls_url")))
        room.flv_url = info.get("flv_url", "")
        room.hls_url = info.get("hls_url", "")
        if info.get("nickname"):
            room.nickname = info["nickname"]
        if info.get("title"):
            room.title = info["title"]
        room.last_error = info.get("error", "")

        if room.is_live:
            self._offline_hits[room.web_rid] = 0
            if room.auto_record and not (room.recorder and room.recorder.running):
                self._start_recording(room)
        else:
            # 连续两次确认未开播才停录，进一步抵御接口偶发返回空状态
            hits = self._offline_hits.get(room.web_rid, 0) + 1
            self._offline_hits[room.web_rid] = hits
            if hits >= 2 and room.recorder and room.recorder.running:
                self.log(f"[{room.nickname or room.web_rid}] 直播已结束，停止录制")
                room.recorder.stop()
        self.events.put(("room_update", room))

    # ================= 列表刷新 =================

    def _refresh_tree(self):
        # 全量重建会清空选中行，而监测每 10~30 秒就会刷新一次，
        # 用户选好房间再点按钮时常发现"请先选择房间"——这里恢复选中。
        sel = self.tree.selection()
        keep = sel[0] if sel else None
        self.tree.delete(*self.tree.get_children())
        for idx, room in enumerate(self.rooms):
            if room.recorder and room.recorder.running:
                status = "录制中"
            elif not room.monitor:
                status = "已暂停"
            elif room.is_live and not room.auto_record:
                status = "手动停止"
            elif room.last_error and not room.is_live:
                status = room.last_error[:6] + "…"
            else:
                status = STATUS_TEXT.get(room.status, str(room.status))
            self.tree.insert("", "end", iid=str(idx),
                             values=(room.nickname or room.web_rid, status,
                                     "开" if room.auto_record else "关",
                                     "开" if room.monitor else "关",
                                     room.url))
        if keep is not None:
            try:
                if self.tree.exists(keep):
                    self.tree.selection_set(keep)
                    self.tree.focus(keep)
            except Exception:
                pass
        self._update_toggle_buttons()

    def _update_toggle_buttons(self):
        """开关按钮文字反映当前选中房间的状态"""
        room = self._selected_room()
        if room:
            self.monitor_btn.configure(text=f"监视:{'开' if room.monitor else '关'}")
            self.autorec_btn.configure(text=f"自动录制:{'开' if room.auto_record else '关'}")
        else:
            self.monitor_btn.configure(text="监视:—")
            self.autorec_btn.configure(text="自动录制:—")

    def _on_select(self):
        self._update_toggle_buttons()

    # ================= 其他 =================

    def choose_dir(self):
        d = filedialog.askdirectory(initialdir=self.outdir_var.get())
        if d:
            self.outdir_var.set(d)
            self._save_current_settings()

    def _save_current_settings(self):
        # Spinbox 允许手动输入非法值；这里逐项容错，避免"关窗时报错、窗口关不掉"
        try:
            self.settings["output_dir"] = self.outdir_var.get()
            self.settings["video_format"] = self.fmt_var.get()
            self.settings["quality"] = self.quality_var.get()
        except Exception:
            pass
        try:
            self.settings["monitor_interval"] = self._safe_int(
                self.interval_var.get(), 30)
        except Exception:
            self.settings["monitor_interval"] = 30
        self._sync_setting_cache()
        save_settings(self.settings)

    def on_close(self):
        self.stopping = True
        try:
            self._save_current_settings()
        except Exception as e:
            self.log(f"保存设置失败：{e}")
        for room in self.rooms:
            if room.recorder and room.recorder.active:
                room.recorder.stop()
        if self.preview:
            self.stop_preview()
        # 等录制线程收尾（最多 8 秒）：主进程若先退出，ffmpeg 会变孤儿一直录
        self._finalize_close(time.time() + 8)

    def _finalize_close(self, deadline):
        busy = any(r.recorder and r.recorder.active for r in self.rooms)
        if busy and time.time() < deadline:
            self.root.after(300, lambda: self._finalize_close(deadline))
            return
        for room in self.rooms:
            if room.recorder:
                room.recorder.terminate()
        try:
            self.root.destroy()
        except Exception:
            pass


def ask_disclaimer(root) -> bool:
    """首次启动的免责声明弹窗"""
    return messagebox.askyesno(APP_TITLE, DISCLAIMER + "\n\n是否同意并继续使用？")


def main():
    ensure_dirs()
    root = tk.Tk()
    root.withdraw()               # 先隐藏，避免免责弹窗前闪一个空白窗口
    settings = load_settings()
    if not settings.get("disclaimer_accepted"):
        if not ask_disclaimer(root):
            root.destroy()
            return
        settings["disclaimer_accepted"] = True
        save_settings(settings)
    app = App(root)
    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
