# -*- coding: utf-8 -*-
"""房间管理验证：链接保存/删除/单独监视/开播自动录制开关"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import config
# 隔离 settings 文件，避免污染用户真实配置
config.SETTINGS_FILE = os.path.join(tempfile.mkdtemp(prefix="dyrec_test_"), "settings.json")

import tkinter as tk
import main as appmod

RID = "263414843863"
URL = "https://live.douyin.com/" + RID

root = tk.Tk()
root.withdraw()


def make_app():
    app = appmod.App(root)
    app.stopping = True  # 无 mainloop，停掉监测线程
    return app


# stub 网络（不真实请求）
appmod.parse_live_url = lambda line, cookie: RID if RID in line else "other_rid"
appmod.fetch_room_info = lambda rid, cookie, quality=None: {
    "ok": True, "status": 2, "flv_url": "http://example.com/x.flv",
    "nickname": "主播甲", "title": "t"}


class FakeRec:
    def __init__(self):
        self.running = True

    def stop(self):
        self.running = False


def select_first(app):
    app._refresh_tree()
    app.tree.selection_set("0")


def add_room(app):
    app.url_text.insert("1.0", URL + "\n")
    app.add_rooms()


# ========== 1. 添加房间 → 链接保存 ==========
app = make_app()
add_room(app)
assert len(app.rooms) == 1
saved = config.load_settings()["rooms"]
assert len(saved) == 1 and saved[0]["web_rid"] == RID, saved
assert saved[0]["monitor"] is True and saved[0]["auto_record"] is True
print("1. 添加房间 + 链接持久化 PASS")

# ========== 2. 重启软件 → 房间恢复 ==========
app2 = make_app()
assert len(app2.rooms) == 1, "重启后房间未恢复"
assert app2.rooms[0].web_rid == RID
assert app2.rooms[0].url == URL
print("2. 重启恢复房间（含 url） PASS")

# ========== 3. 移除房间 → 从保存中删除 ==========
select_first(app2)
app2.remove_room()
assert len(app2.rooms) == 0
assert config.load_settings()["rooms"] == [], "移除后未从持久化删除"
print("3. 移除房间 + 持久化删除 PASS")

# ========== 4. 单独监视开关 ==========
app3 = make_app()
add_room(app3)
room = app3.rooms[0]
select_first(app3)
app3.toggle_monitor()
assert room.monitor is False
assert config.load_settings()["rooms"][0]["monitor"] is False, "监视开关未持久化"
# 轮询应跳过 monitor=False 的房间
checked = []
app3._check_room = lambda r, h=None: checked.append(r.web_rid)
app3._check_all_rooms()
assert checked == [], f"已暂停监视的房间不应被轮询, got {checked}"
# 恢复监视 → 重新参与轮询
app3.toggle_monitor()
assert room.monitor is True
app3._check_all_rooms()
assert checked == [RID], f"恢复监视后应参与轮询, got {checked}"
print("4. 单独监视开关（暂停/恢复 + 轮询跳过） PASS")

# ========== 5. 开播自动录制开关 ==========
app4 = make_app()
add_room(app4)
room = app4.rooms[0]

started = []


def fake_start(r):
    started.append(r.web_rid)
    r.recorder = FakeRec()


app4._start_recording = fake_start  # 先打桩，避免真实启动 ffmpeg
app4._check_room(room)  # stub fetch → is_live=True
assert room.is_live and room.flv_url

# 5a. 自动录制开 + 直播中 → 轮询自动开录
app4._check_room(room)
assert started == [RID], f"自动录制开应自动开录, got {started}"

# 5b. 关闭自动录制 → 只改策略，当前正在进行的录制不受影响
started.clear()
select_first(app4)
app4.toggle_auto_record()
assert room.auto_record is False
assert room.recorder.running is True, "关闭自动录制不应停止当前录制"
assert config.load_settings()["rooms"][0]["auto_record"] is False, "自动录制开关未持久化"

# 5c. 自动录制关 + 直播中 → 轮询不再自动开录
app4._check_room(room)
assert started == [], f"自动录制约闭不应开录, got {started}"

# 5d. 重新开启 + 当前没在录 → 立即开录
select_first(app4)
room.recorder.running = False  # 模拟当前未在录制
app4.toggle_auto_record()
assert room.auto_record is True
assert started == [RID], f"开启自动录制且直播中且未在录应立即开录, got {started}"

# 5e. 重新开启 + 正在录 → 不重复开录、不打断
started.clear()
room.recorder = FakeRec()  # running=True
select_first(app4)
app4.toggle_auto_record()  # 先关（不停当前录制）
assert room.recorder.running is True
app4.toggle_auto_record()  # 再开（不重复启动）
assert room.recorder.running is True
assert started == [], f"开启/关闭自动录制不应打断或重复启动当前录制, got {started}"
print("5. 开播自动录制开关（策略语义/不打断当前录制/持久化） PASS")

# ========== 6. room_action 持久化 ==========
app5 = make_app()
add_room(app5)
room = app5.rooms[0]
app5._check_room(room)
app5._start_recording = fake_start
select_first(app5)
app5.room_action("stop")
assert room.auto_record is False
assert config.load_settings()["rooms"][0]["auto_record"] is False
app5.room_action("start")
assert room.auto_record is True
assert config.load_settings()["rooms"][0]["auto_record"] is True
print("6. 开始/停止按钮同步持久化开关 PASS")

# ========== 7. 全部开始/停止持久化 ==========
app6 = make_app()
add_room(app6)
room = app6.rooms[0]
app6._check_room(room)
app6._start_recording = fake_start
app6.stop_all()
assert room.auto_record is False
assert config.load_settings()["rooms"][0]["auto_record"] is False
app6.start_all()
assert room.auto_record is True
assert config.load_settings()["rooms"][0]["auto_record"] is True
print("7. 全部开始/停止同步持久化 PASS")

# 清理临时 settings
import shutil
shutil.rmtree(os.path.dirname(config.SETTINGS_FILE), ignore_errors=True)
print("\nALL ROOM TESTS PASS")
