"""
douyin_api.py — 抖音直播间信息与推流地址获取

请求配方（2026-10-15 实测验证，见 README「技术说明」）：
  - 完整参数集：aid=6383&app_name=douyin_web&live_id=1&device_platform=web&
    language=zh-CN&browser_language=zh-CN&browser_platform=Win32&
    browser_name=Chrome&browser_version=116.0.0.0&web_rid={rid}
    （实测：参数集是必需项，UA 无所谓；参数不全会被风控返回空 body）
  - Cookie：游客态用首页新获取的 ttwid + __ac_nonce 即可；
    已扫码登录则用登录 Cookie（可录付费/限制直播间）
  - 降级链：① 完整参数直连（当前有效）→ ② a_bogus 签名请求（真版实现，兜底）

响应结构（实测）：
  data.data[0]            → 房间信息（status/title/stream_url）
  data.user.nickname      → 主播昵称
  stream_url.flv_pull_url → {FULL_HD1/SD1/SD2: url 或 {url:...}}
  stream_url.live_core_sdk_data.pull_data.stream_data（JSON 字符串）
                          → data.{origin,md,sd,ld,ao}.main.{flv,hls}（原画在此）
"""

import json
import re
import threading
import time

import requests

from abogus import ABogus

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) "
              "Gecko/20100101 Firefox/115.0")

# 实测必需的完整参数集
BASE_PARAMS = ("aid=6383&app_name=douyin_web&live_id=1&device_platform=web"
               "&language=zh-CN&browser_language=zh-CN&browser_platform=Win32"
               "&browser_name=Chrome&browser_version=116.0.0.0")

# 游客 Cookie 的静态补充项（配合新获取的 ttwid 使用）
GUEST_COOKIE_EXTRAS = ("__ac_nonce=064caded4009deafd8b89; my_rd=1; "
                       "__live_version__=%221.1.1.2169%22; "
                       "device_web_cpu_core=8; device_web_memory_size=8")

STATUS_LIVE = 2  # 房间 status == 2 表示直播中

# 清晰度设置 → live_core_sdk_data 的 quality 键 / flv_pull_url 的候选键（按优先级）
QUALITY_SDK_KEYS = {
    "origin": ["origin"],
    "uhd":    ["md", "origin"],
    "hd":     ["sd", "md"],
    "sd":     ["ld", "sd"],
    "ld":     ["ld", "sd"],
}
QUALITY_FLV_KEYS = {
    "origin": ["FULL_HD1", "HD1", "SD1", "SD2"],
    "uhd":    ["FULL_HD1", "HD1", "SD1", "SD2"],
    "hd":     ["HD1", "SD1", "SD2"],
    "sd":     ["SD1", "SD2"],
    "ld":     ["SD2", "SD1"],
}


class ApiError(Exception):
    pass


def _new_session(cookie_header: str = "") -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "User-Agent": USER_AGENT,
        "Referer": "https://live.douyin.com/",
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    if cookie_header:
        s.headers["Cookie"] = cookie_header
    return s


# 游客 ttwid 缓存：监测线程每 10~30 秒轮询 N 个房间，若每次都重新访问首页
# 会成倍增加请求量、更容易触发风控（表现为"返回为空"进而误判房间状态）。
_TTWID = {"value": "", "ts": 0.0}
_TTWID_LOCK = threading.Lock()
_TTWID_TTL = 600  # 10 分钟


def invalidate_ttwid() -> None:
    """接口异常时清空缓存，下次重新获取。"""
    with _TTWID_LOCK:
        _TTWID["value"] = ""


def get_ttwid(session: requests.Session) -> str:
    """访问 live.douyin.com 首页获取 ttwid Cookie（带缓存）"""
    with _TTWID_LOCK:
        if _TTWID["value"] and time.time() - _TTWID["ts"] < _TTWID_TTL:
            return _TTWID["value"]
    value = ""
    try:
        resp = session.get("https://live.douyin.com/", timeout=15)
        for c in resp.cookies:
            if c.name == "ttwid":
                value = c.value
                break
        if not value:
            m = re.search(r'ttwid=([^;]+)', resp.headers.get("Set-Cookie", ""))
            if m:
                value = m.group(1)
    except Exception:
        pass
    if value:
        with _TTWID_LOCK:
            _TTWID["value"], _TTWID["ts"] = value, time.time()
    return value


def parse_live_url(url: str, cookie_header: str = "") -> str:
    """
    从各种形式的抖音链接中解析出直播间 web_rid
    支持：live.douyin.com/{web_rid}、douyin.com/live/{web_rid}、
          v.douyin.com/{短链}（跟随重定向）、纯 web_rid
    """
    url = (url or "").strip()
    if not url:
        raise ApiError("链接为空")

    if re.fullmatch(r"[0-9A-Za-z_-]{6,25}", url) and "." not in url:
        return url

    m = re.search(r"v\.douyin\.com/([0-9A-Za-z]+)", url)
    if m:
        try:
            s = _new_session(cookie_header)
            resp = s.get(url, timeout=15, allow_redirects=True)
            url = str(resp.url)
        except Exception as e:
            raise ApiError(f"短链跳转失败：{e}")

    m = re.search(r"live\.douyin\.com/([0-9A-Za-z_-]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"douyin\.com/live/([0-9A-Za-z_-]+)", url)
    if m:
        return m.group(1)
    m = re.search(r"webcast\.amemv\.com.*?room_id=([0-9]+)", url)
    if m:
        return m.group(1)

    raise ApiError("无法从链接解析直播间 ID，请粘贴 live.douyin.com/xxxx 形式的直播间链接")


def _https(url: str) -> str:
    if url.startswith("http://"):
        return "https://" + url[len("http://"):]
    return url


def _pick_from_map(url_map: dict, keys: list) -> str:
    """从清晰度字典中按候选键挑选地址；兼容 {key: "url"} 与 {key: {"url": ...}}"""
    if not url_map:
        return ""
    for key in keys:
        if key in url_map:
            v = url_map[key]
            u = v.get("url", "") if isinstance(v, dict) else str(v)
            if u:
                return _https(u)
    for v in url_map.values():  # 都不匹配则取第一个可用的
        u = v.get("url", "") if isinstance(v, dict) else str(v)
        if u:
            return _https(u)
    return ""


def _pick_from_sdk(stream_url: dict, quality: str, proto: str = "flv") -> str:
    """从 live_core_sdk_data 的 stream_data JSON 中按清晰度取地址（原画在这里）"""
    lcsd = stream_url.get("live_core_sdk_data")
    if not isinstance(lcsd, dict):
        return ""
    try:
        sd = (lcsd.get("pull_data") or {}).get("stream_data")
        if not sd:
            return ""
        data = json.loads(sd).get("data", {})
        for qkey in QUALITY_SDK_KEYS.get(quality, []):
            main = (data.get(qkey) or {}).get("main") or {}
            u = main.get(proto, "")
            if u:
                return _https(u)
    except Exception:
        pass
    return ""


def _pick_stream_url(stream_url: dict, quality: str) -> str:
    """综合清晰度挑选 FLV 地址：SDK 数据优先（含原画），flv_pull_url 兜底"""
    u = _pick_from_sdk(stream_url, quality, "flv")
    if u:
        return u
    return _pick_from_map(stream_url.get("flv_pull_url", {}),
                          QUALITY_FLV_KEYS.get(quality, QUALITY_FLV_KEYS["origin"]))


def _pick_hls_url(stream_url: dict, quality: str) -> str:
    u = _pick_from_sdk(stream_url, quality, "hls")
    if u:
        return u
    hls = stream_url.get("hls_pull_url_map") or stream_url.get("hls_pull_url") or {}
    return _pick_from_map(hls, QUALITY_FLV_KEYS.get(quality, QUALITY_FLV_KEYS["origin"]))


def _request_enter(session: requests.Session, web_rid: str, use_sign: bool) -> dict:
    url = f"https://live.douyin.com/webcast/room/web/enter/?{BASE_PARAMS}&web_rid={web_rid}"
    if use_sign:
        try:
            sig = ABogus(USER_AGENT).get_value(f"{BASE_PARAMS}&web_rid={web_rid}")
            url = f"{url}&a_bogus={sig}"
        except Exception:
            pass  # 签名失败则退回无签名请求
    resp = session.get(url, timeout=15)
    return resp.json()


def _extract_room(data: dict) -> tuple:
    """从响应中提取 (room_dict, user_dict)，兼容多种嵌套结构"""
    inner = data.get("data", data)
    if isinstance(inner, dict):
        if isinstance(inner.get("data"), list) and inner["data"]:
            return inner["data"][0], (inner.get("user") or {})
        if isinstance(inner.get("room"), dict):
            return inner["room"], (inner.get("user") or {})
        return inner, (inner.get("user") or {})
    if isinstance(inner, list) and inner:
        return inner[0], {}
    return {}, {}


def _parse_room_data(room: dict, user: dict) -> dict:
    """解析房间信息"""
    stream = room.get("stream_url", {}) or {}
    owner = room.get("owner", {}) or {}
    return {
        "room_id": str(room.get("id_str", "")),
        "title": room.get("title", "") or "",
        "nickname": (owner.get("nickname") or user.get("nickname") or ""),
        "status": room.get("status", 0),
        "stream_url": stream,
    }


def fetch_room_info(web_rid: str, cookie_header: str = "", quality: str = "origin") -> dict:
    """
    获取直播间信息。返回 dict：
      ok / status / title / nickname / room_id / flv_url / hls_url / error / need_login
    """
    session = _new_session(cookie_header)
    if not cookie_header:
        # 游客态：新 ttwid + 静态补充项
        ttwid = get_ttwid(session)
        guest = f"ttwid={ttwid}; {GUEST_COOKIE_EXTRAS}" if ttwid else GUEST_COOKIE_EXTRAS
        session.headers["Cookie"] = guest

    result = {"ok": False, "status": 0, "title": "", "nickname": "", "room_id": "",
              "flv_url": "", "hls_url": "", "error": "", "need_login": False}

    last_err = ""
    for use_sign in (False, True):
        try:
            data = _request_enter(session, web_rid, use_sign)
        except Exception as e:
            last_err = f"请求失败：{e}"
            continue

        if not isinstance(data, dict) or not data:
            last_err = "返回为空（可能被风控）"
            continue

        status_code = data.get("status_code", -1)
        if status_code != 0:
            last_err = f"接口返回 status_code={status_code}"
            if status_code in (1005, 1026, 8):
                result["need_login"] = True
            continue

        inner = data.get("data", data)
        if not isinstance(inner, (dict, list)) or not inner:
            last_err = "接口未返回房间数据"
            continue

        room, user = _extract_room(data)
        if not room:
            last_err = "房间数据格式异常"
            continue

        info = _parse_room_data(room, user)
        result.update({
            "ok": True,
            "status": info["status"],
            "title": info["title"],
            "nickname": info["nickname"],
            "room_id": info["room_id"],
            "error": "",
        })
        result["flv_url"] = _pick_stream_url(info["stream_url"], quality)
        if not result["flv_url"]:
            result["hls_url"] = _pick_hls_url(info["stream_url"], quality)
        return result

    # 两次都失败（风控/网络）时让游客 ttwid 缓存失效，下一轮重新取
    if not cookie_header:
        invalidate_ttwid()
    result["error"] = last_err or "未知错误"
    return result


if __name__ == "__main__":
    import sys
    test_rid = sys.argv[1] if len(sys.argv) > 1 else "263414843863"
    r = fetch_room_info(test_rid)
    print("web_rid:", test_rid)
    print("ok:", r["ok"], "| status:", r["status"], "| 主播:", r["nickname"], "| 标题:", r["title"])
    print("flv:", (r["flv_url"] or r["hls_url"] or "（未开播或无地址）")[:110])
    print("error:", r["error"])
