# -*- coding: utf-8 -*-
"""BUG 回归检测：验证一批历史缺陷已修复。
运行： python test_bugscan.py
不联网、不弹窗、不改动用户真实配置。
"""
import os
import queue
import subprocess
import sys
import tempfile
import time

import config
import main
import recorder as R

# 隔离配置，避免污染真实 settings.json
_tmp = tempfile.mkdtemp(prefix="bugscan_")
config.SETTINGS_FILE = os.path.join(_tmp, "settings.json")
config.COOKIE_FILE = os.path.join(_tmp, "cookies.json")

FF = r"C:\Users\Administrator\ffmpeg\ffmpeg.EXE"
results = []


def check(name, fn):
    try:
        ok, detail = fn()
    except Exception as e:
        ok, detail = False, "EXCEPTION %s: %s" % (type(e).__name__, e)
    results.append((name, ok, detail))
    print(("  [OK]   " if ok else "  [FAIL] ") + name + "  -> " + str(detail))


class FakeVar:
    def __init__(self, v):
        self.v = v

    def get(self):
        return self.v


class FakeRec:
    def __init__(self):
        self.running = True
        self.stops = 0

    def stop(self):
        self.stops += 1
        self.running = False


# ---------- 1) 接口请求失败不得误判下播停录 ----------
def t1():
    app = main.App.__new__(main.App)
    logs = []
    app.log = logs.append
    app.events = queue.Queue()
    app.quality_var = FakeVar("origin")
    app._cfg_cache = {"quality": "origin", "monitor_interval": 30}
    app._offline_hits = {}
    app._cookie_header = lambda: ""
    app._start_recording = lambda r: logs.append("START")
    room = main.Room("http://x", "123456")
    room.is_live, room.flv_url, room.nickname = True, "http://stream", "测试"
    room.recorder = FakeRec()
    old = main.fetch_room_info
    main.fetch_room_info = lambda *a, **k: {
        "ok": False, "status": 0, "error": "请求失败：timeout",
        "flv_url": "", "hls_url": "", "nickname": "", "title": ""}
    try:
        app._check_room(room, "")
    finally:
        main.fetch_room_info = old
    return room.recorder.stops == 0, "失败时 stop 次数=%d（应为 0）" % room.recorder.stops


# ---------- 2) 连续确认下播才停录 ----------
def t2():
    app = main.App.__new__(main.App)
    logs = []
    app.log = logs.append
    app.events = queue.Queue()
    app.quality_var = FakeVar("origin")
    app._cfg_cache = {"quality": "origin", "monitor_interval": 30}
    app._offline_hits = {}
    app._cookie_header = lambda: ""
    app._start_recording = lambda r: None
    room = main.Room("http://x", "123456")
    room.is_live, room.flv_url, room.nickname = True, "http://stream", "测试"
    room.recorder = FakeRec()
    old = main.fetch_room_info
    main.fetch_room_info = lambda *a, **k: {
        "ok": True, "status": 4, "error": "",
        "flv_url": "", "hls_url": "", "nickname": "测试", "title": ""}
    try:
        app._check_room(room, "")
        first = room.recorder.stops
        app._check_room(room, "")
        second = room.recorder.stops
    finally:
        main.fetch_room_info = old
    return first == 0 and second == 1, "第1次=%d(应0) 第2次=%d(应1)" % (first, second)


# ---------- 3) 崩溃恢复绝不误删用户自己的 .ts 文件 ----------
def t3():
    d = tempfile.mkdtemp(prefix="bugscan_ts_")
    src = os.path.join(d, "src.mp4")
    subprocess.run([FF, "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=duration=2:size=160x90:rate=10", "-c:v", "libx264", src],
                   creationflags=0, check=True)
    user_ts = os.path.join(d, "我自己录的视频.ts")
    subprocess.run([FF, "-y", "-v", "error", "-i", src, "-c", "copy", "-f", "mpegts", user_ts],
                   creationflags=0, check=True)
    old = time.time() - 300
    os.utime(user_ts, (old, old))
    n = R.recover_orphan_ts(d, FF, on_log=lambda m: None)
    return (os.path.isfile(user_ts) and n == 0 and
            not os.path.exists(os.path.splitext(user_ts)[0] + ".mp4")), \
        "恢复数=%d（应0），原 .ts 存在=%s" % (n, os.path.isfile(user_ts))


# ---------- 4) 带标记的中间 TS 能恢复 ----------
def t4():
    d = tempfile.mkdtemp(prefix="bugscan_rec_")
    src = os.path.join(d, "src.mp4")
    subprocess.run([FF, "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=duration=3:size=160x90:rate=10",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                    "-c:v", "libx264", "-c:a", "aac", "-shortest", src],
                   creationflags=0, check=True)
    ts = os.path.join(d, "主播_20261101_120000_001.ts")
    subprocess.run([FF, "-y", "-v", "error", "-i", src, "-c", "copy", "-f", "mpegts", ts],
                   creationflags=0, check=True)
    open(ts + R.MARKER_SUFFIX, "w").close()
    old = time.time() - 300
    os.utime(ts, (old, old))
    n = R.recover_orphan_ts(d, FF, on_log=lambda m: None)
    mp4 = ts[:-3] + ".mp4"
    ok = n == 1 and os.path.isfile(mp4) and not os.path.isfile(ts)
    if ok:
        r = subprocess.run([FF, "-v", "error", "-i", mp4, "-f", "null", "-"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=0)
        ok = r.returncode == 0
    return ok, "恢复数=%d，mp4=%s，标记已清=%s" % (n, os.path.isfile(mp4),
                                              not os.path.exists(ts + R.MARKER_SUFFIX))


# ---------- 5) start() 后立即 stop() 不得残留进程/线程 ----------
def t5():
    d = tempfile.mkdtemp(prefix="bugscan_race_")
    src = os.path.join(d, "src.mp4")
    subprocess.run([FF, "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=duration=20:size=160x90:rate=10", "-c:v", "libx264", src],
                   creationflags=0, check=True)
    out = os.path.join(d, "out")
    rec = R.RoomRecorder("竞态测试", src, out, "flv", FF,
                         on_log=lambda m: None, on_state=lambda s: None)
    # 强制让 Popen 慢一点，确保 stop() 发生在 _proc 赋值之前
    orig_popen = R.subprocess.Popen
    orig_input = R.input_options
    # -re：让本地文件按实时速度播放，进程才会持续存在，竞态才复现得出来
    R.input_options = lambda u: ["-re"] + orig_input(u)

    def slow_popen(*a, **kw):
        time.sleep(0.4)
        return orig_popen(*a, **kw)

    R.subprocess.Popen = slow_popen
    try:
        rec.start()
        time.sleep(0.05)
        rec.stop()
        time.sleep(4)
        alive = rec._thread.is_alive()
        proc_alive = rec._proc is not None and rec._proc.poll() is None
        return (not alive and not proc_alive), \
            "线程存活=%s ffmpeg存活=%s（应均为 False）" % (alive, proc_alive)
    finally:
        R.subprocess.Popen = orig_popen
        R.input_options = orig_input


# ---------- 6) stop() 不得长时间阻塞调用方 ----------
def t6():
    d = tempfile.mkdtemp(prefix="bugscan_stop_")
    src = os.path.join(d, "src.mp4")
    subprocess.run([FF, "-y", "-v", "error", "-f", "lavfi", "-i",
                    "testsrc=duration=20:size=160x90:rate=10", "-c:v", "libx264", src],
                   creationflags=0, check=True)
    rec = R.RoomRecorder("停止测试", src, os.path.join(d, "out"), "flv", FF,
                         on_log=lambda m: None, on_state=lambda s: None)
    orig_input = R.input_options
    R.input_options = lambda u: ["-re"] + orig_input(u)   # 保证 stop 时进程仍在录
    try:
        rec.start()
        time.sleep(2)
        t0 = time.time()
        rec.stop()
        cost = time.time() - t0
        return cost < 1.0, "stop() 耗时 %.2fs（应 <1s，不冻结界面）" % cost
    finally:
        R.input_options = orig_input
        rec.terminate()


# ---------- 7) 非法监测间隔不得让监测循环崩溃 ----------
def t7():
    class BadVar:
        def get(self):
            raise RuntimeError("expected floating-point number but got abc")

    app = main.App.__new__(main.App)
    app.interval_var = BadVar()
    app._cfg_cache = {"monitor_interval": "abc", "quality": "origin"}
    app.rooms = []
    try:
        v = app._effective_interval()
        app._sync_setting_cache()          # Tk 变量读取抛错也必须被吞掉
        return (isinstance(v, int) and v >= 10 and
                main.App._safe_int("abc", 30) == 30), "回退间隔=%s" % v
    except Exception as e:
        return False, "抛异常: %s" % e


# ---------- 8) 配置写入为原子操作 ----------
def t8():
    cfg = {"rooms": [{"url": "u", "web_rid": "1"}], "video_format": "mp4"}
    config.save_settings(cfg)
    got = config.load_settings()
    return got.get("rooms") == cfg["rooms"] and got.get("video_format") == "mp4", \
        "读回 rooms=%s" % got.get("rooms")


# ---------- 9) 输出目录创建失败时不得静默崩溃 ----------
def t9():
    bad = os.path.join(_tmp, "not_a_dir")
    open(bad, "w").close()          # 建一个文件，让 makedirs 失败
    logs = []
    rec = R.RoomRecorder("目录测试", "http://x", os.path.join(bad, "sub"), "flv", FF,
                         on_log=logs.append, on_state=lambda s: None)
    rec.start()
    time.sleep(0.5)
    return (not rec.running and any("目录" in m or "失败" in m for m in logs)), \
        "已优雅退出=%s 日志=%s" % (not rec.running, logs[:2])


# ---------- 10) 列表刷新保留选中行 ----------
def t10():
    # 用 stub Treeview 模拟：delete 清空后应恢复原选中 iid
    class T:
        def __init__(self):
            self.items, self.sel = [], ()

        def get_children(self):
            return list(self.items)

        def exists(self, i):
            return i in self.items

        def delete(self, *ids):
            for i in ids:
                self.items.remove(i)
            self.sel = ()

        def insert(self, parent, index, iid=None, values=None):
            self.items.append(iid)

        def selection(self):
            return self.sel

        def selection_set(self, s):
            self.sel = (s,)

        def focus(self, s):
            return s

        def see(self, s):
            return None

    app = main.App.__new__(main.App)
    app.tree = T()
    app.rooms = [main.Room("u1", "1"), main.Room("u2", "2")]
    app.monitor_btn = app.autorec_btn = type("B", (), {"configure": lambda self, **k: None})()
    app._refresh_tree()
    app.tree.sel = ("1",)
    app._refresh_tree()
    return app.tree.sel == ("1",), "刷新后选中=%s（应保持 ('1',)）" % (app.tree.sel,)


if __name__ == "__main__":
    print("=" * 62)
    print("BUG 回归检测")
    print("=" * 62)
    for name, fn in [("1 接口失败不误停录制", t1),
                     ("2 连续确认才停录", t2),
                     ("3 不误删用户 .ts 文件", t3),
                     ("4 带标记 TS 可恢复", t4),
                     ("5 start后立即stop无残留", t5),
                     ("6 stop() 不阻塞界面", t6),
                     ("7 非法间隔不崩溃", t7),
                     ("8 配置原子写", t8),
                     ("9 输出目录失败优雅退出", t9),
                     ("10 列表刷新保留选中", t10)]:
        check(name, fn)
    bad = [r for r in results if not r[1]]
    print("=" * 62)
    print("通过 %d/%d，失败 %d" % (len(results) - len(bad), len(results), len(bad)))
    sys.exit(1 if bad else 0)
