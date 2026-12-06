"""
config.py — 全局配置与持久化
"""

import json
import os
import sys
import threading

_write_lock = threading.Lock()

# 开发模式：以本文件所在目录为基准；
# PyInstaller 冻结模式（exe）：以 exe 所在目录为基准
# （否则配置/日志会写进每次运行都不同的临时解压目录，重启即丢）
if getattr(sys, "frozen", False):
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_DIR = os.path.join(BASE_DIR, "config")
COOKIE_FILE = os.path.join(CONFIG_DIR, "douyin_cookies.json")
SETTINGS_FILE = os.path.join(CONFIG_DIR, "settings.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")

DEFAULTS = {
    "output_dir": os.path.join(os.path.expanduser("~"), "Downloads", "抖音直播录制"),
    "video_format": "flv",          # flv / mp4 / ts / mkv
    "quality": "origin",            # origin 原画 / uhd 超清 / hd 高清 / sd 标清 / ld 流畅
    "monitor_interval": 30,         # 秒
    "retry_delay": 10,              # 断线重试间隔（秒）
    "max_segment_minutes": 0,       # 分段时长（分钟），0 = 不分段
    "manual_cookie": "",            # 手动粘贴的 Cookie（备用）
    "disclaimer_accepted": False,
}


def load_settings() -> dict:
    cfg = dict(DEFAULTS)
    try:
        if os.path.exists(SETTINGS_FILE):
            with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                cfg.update(data)
    except Exception:
        pass
    # 损坏的配置不能让上层崩溃（如 rooms 被写成字符串/字典）
    if not isinstance(cfg.get("rooms", []), list):
        cfg["rooms"] = []
    return cfg


def save_settings(cfg: dict) -> None:
    """原子写：先写临时文件再 os.replace，避免写到一半崩溃导致
    settings.json 损坏（房间列表全部丢失）。多线程写也加串行锁。"""
    with _write_lock:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = SETTINGS_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, SETTINGS_FILE)


def ensure_dirs() -> None:
    os.makedirs(CONFIG_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)
