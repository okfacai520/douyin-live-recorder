"""
cookie_store.py — 抖音 Cookie 的本地存取

存储格式：Playwright storage_state 的 cookies 数组（JSON）。
- 扫码登录成功后由 login.py 调用 save_cookies() 自动保存
- 启动时 main.py 调用 load_cookies() 自动加载
- 支持手动粘贴 Cookie 字符串（parse_cookie_string）
"""

import json
import os
import time

from config import COOKIE_FILE

# 判定「已登录」的关键 Cookie 字段
_SESSION_KEYS = ("sessionid", "sessionid_ss", "sid_tt", "LOGIN_STATUS")


def save_cookies(cookies: list) -> None:
    """保存 cookies（原子写，避免写一半损坏导致登录态丢失）"""
    os.makedirs(os.path.dirname(COOKIE_FILE), exist_ok=True)
    tmp = COOKIE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"cookies": cookies, "saved_at": int(time.time())}, f,
                  ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, COOKIE_FILE)


def load_cookies() -> list:
    """加载本地保存的 cookies；没有则返回空列表"""
    if not os.path.exists(COOKIE_FILE):
        return []
    try:
        with open(COOKIE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data.get("cookies", [])
    except Exception:
        return []


def clear_cookies() -> None:
    if os.path.exists(COOKIE_FILE):
        os.remove(COOKIE_FILE)


def is_logged_in(cookies: list) -> bool:
    """是否存在有效登录态 Cookie"""
    names = {c.get("name", "") for c in cookies}
    return any(k in names for k in _SESSION_KEYS)


def cookie_header(cookies: list, domain_filter: str = "douyin.com") -> str:
    """把 cookies 列表转成 HTTP Cookie 请求头字符串。

    默认只带抖音域的 cookie，避免把扫码登录时顺带拿到的第三方域 cookie
    一起塞进请求头（既臃肿也有隐私风险）；domain 缺失的条目照常保留。
    """
    pairs = []
    for c in cookies:
        name, value = c.get("name", ""), c.get("value", "")
        if not name:
            continue
        dom = c.get("domain", "") or ""
        if domain_filter and dom and domain_filter not in dom:
            continue
        pairs.append(f"{name}={value}")
    return "; ".join(pairs)


def parse_cookie_string(cookie_str: str) -> list:
    """把浏览器复制的 Cookie 字符串解析成 cookies 列表（手动粘贴入口）"""
    cookies = []
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        cookies.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".douyin.com",
            "path": "/",
        })
    return cookies
