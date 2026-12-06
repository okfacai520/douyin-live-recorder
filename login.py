"""
login.py — 扫码登录抖音（自动抓取并保存 Cookie）

用 Playwright 打开抖音登录页，用户用抖音 App 扫码确认，
轮询到登录态 Cookie（sessionid 等）后自动导出全部 Cookie。
浏览器优先用 Playwright 自带 Chromium，失败则回退系统 Edge。
"""

import time

from cookie_store import is_logged_in

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")


def qr_login(on_status=None, timeout: int = 300) -> list:
    """
    弹出浏览器窗口扫码登录。
    on_status: callback(str) 状态回调（"opening" / "waiting" / "checking" ...）
    返回 cookies 列表（Playwright 格式）；用户关闭窗口/超时返回 []
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("未安装 playwright，请先执行：pip install playwright && playwright install chromium")

    def _status(msg):
        if on_status:
            try:
                on_status(msg)
            except Exception:
                pass

    with sync_playwright() as p:
        _status("opening")
        try:
            browser = p.chromium.launch(
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
        except Exception:
            # 回退：使用系统 Edge
            browser = p.chromium.launch(headless=False, channel="msedge")

        try:
            context = browser.new_context(viewport={"width": 1150, "height": 820},
                                          user_agent=UA)
            page = context.new_page()
            page.goto("https://www.douyin.com/", timeout=60000, wait_until="domcontentloaded")
            _status("waiting")

            deadline = time.time() + timeout
            while time.time() < deadline:
                # 用户直接关掉整个浏览器窗口时 page 未必标记 closed，
                # 加上连接检测，避免"取消登录"还要干等满 5 分钟超时
                if page.is_closed() or not browser.is_connected():
                    _status("closed")
                    return []
                cookies = context.cookies()
                if is_logged_in(cookies):
                    _status("success")
                    return cookies
                time.sleep(2)
            _status("timeout")
            return []
        finally:
            try:
                browser.close()
            except Exception:
                pass
