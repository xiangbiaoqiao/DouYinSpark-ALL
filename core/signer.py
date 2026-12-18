"""签名器 — 管理浏览器实例，提供 API 调用和页面操作"""
import logging
import time
from playwright.sync_api import sync_playwright

import os as _os

logger = logging.getLogger("app")

_CHAT_LIST_READY_JS = """
() => {
    const newContainers = document.querySelectorAll('.conversationConversationListwrapper');
    for (const c of newContainers) {
        if (c.clientHeight <= 0) continue;
        const items = c.querySelectorAll('.conversationConversationItemtitle');
        for (const el of items) {
            if (el.offsetParent !== null) return true;
        }
    }
    const grids = document.querySelectorAll('.ReactVirtualized__Grid');
    for (const g of grids) {
        if (g.clientHeight <= 0) continue;
        const items = g.querySelectorAll('[class*="item-header-name-"]');
        for (const el of items) {
            if (el.offsetParent !== null) return true;
        }
    }
    return false;
}
"""
_CHAT_LIST_READY_TIMEOUT_MS = 30000
_CHAT_POST_LOAD_WAIT_MS = 2000
_USER_DETAIL_URL_KEYWORD = "user_detail"
_IM_USER_INFO_URL_KEYWORD = "/im/user/info/"
_NOTICE_DISMISS_SELECTOR = "button:has-text('知道了')"
_HTTP_OK = 200

def _find_chrome():
    """定位 Playwright 安装的 Chromium"""
    import glob
    base = _os.path.expanduser("~/AppData/Local/ms-playwright")
    if _os.path.exists(base):
        # 找最新版本的 chromium
        dirs = sorted(glob.glob(base + "/chromium-*"), reverse=True)
        for d in dirs:
            exe = d + "/chrome-win64/chrome.exe"
            if _os.path.exists(exe):
                return exe
    return None

CHROME_EXE = _find_chrome()


class Signer:
    CHAT_URL = "https://creator.douyin.com/creator-micro/data/following/chat"

    def __init__(self, cookies):
        self._browser = None
        self._pw = None
        self.page = None
        self.user_map = {}

        cookie_list = [dict(c) for c in cookies]
        for cookie_item in cookie_list:
            if "sameSite" in cookie_item:
                del cookie_item["sameSite"]

        try:
            self._pw = sync_playwright().start()
            # 优先用 Playwright 默认启动，失败则用自定义路径
            try:
                self._browser = self._pw.chromium.launch(headless=True)
            except Exception as launch_err:
                if CHROME_EXE:
                    logger.debug("默认浏览器启动失败，改用本地路径: %s", launch_err)
                    self._browser = self._pw.chromium.launch(
                        headless=True, executable_path=CHROME_EXE
                    )
                else:
                    raise
            ctx = self._browser.new_context(viewport={"width": 1440, "height": 1080})
            ctx.set_default_navigation_timeout(120000)
            ctx.set_default_timeout(120000)
            page = ctx.new_page()
            ctx.add_cookies(cookie_list)
            self.page = page
            # 导航前常驻监听好友信息接口，避免首屏及刷新时的映射漏接
            self.page.on("response", self._on_response)
            self.goto_chat()
        except Exception:
            self.close()
            raise

    def _on_response(self, resp):
        """常驻拦截新版 /im/user/info/ 与旧版 user_detail 响应，维护目标 ID 到昵称的映射"""
        if resp.status != _HTTP_OK:
            return
        if _IM_USER_INFO_URL_KEYWORD in resp.url:
            self._parse_im_user_info(resp)
            return
        if _USER_DETAIL_URL_KEYWORD in resp.url:
            self._parse_legacy_user_detail(resp)

    def _parse_im_user_info(self, resp):
        """解析新版 /aweme/v1/web/im/user/info/ 响应"""
        try:
            payload = resp.json()
            user_info_list = payload.get("data", [])
            for user_info in user_info_list:
                uid = str(user_info.get("uid") or "").strip()
                nickname = (user_info.get("nickname") or "").strip()
                remark_name = (user_info.get("remark_name") or "").strip()
                display_name = remark_name or nickname
                if not uid or not display_name:
                    continue
                entry = {"nickname": display_name, "user_id": uid}
                for key_field in ("short_id", "unique_id"):
                    key_val = str(user_info.get(key_field) or "").strip()
                    if key_val:
                        self.user_map[key_val] = entry
        except Exception as exc:
            logger.debug("解析 /im/user/info/ 响应失败: %s", exc)

    def _parse_legacy_user_detail(self, resp):
        """解析旧版 user_detail 响应"""
        try:
            payload = resp.json()
            user_entry_list = payload.get("user_list", [])
            for user_entry in user_entry_list:
                uid = user_entry.get("user_id", "")
                user_info = user_entry.get("user", {})
                short_id = str(user_info.get("ShortId", ""))
                nickname = user_info.get("nickname", "")
                if short_id and uid:
                    self.user_map[short_id] = {"nickname": nickname, "user_id": uid}
        except Exception as exc:
            logger.debug("解析 user_detail 响应失败: %s", exc)

    def _dismiss_notice_guide(self):
        """关闭可能遮挡列表的新版通知中心引导弹窗"""
        try:
            know_btn = self.page.locator(_NOTICE_DISMISS_SELECTOR)
            if know_btn.count() > 0 and know_btn.first.is_visible():
                know_btn.first.click()
                self.page.wait_for_timeout(300)
        except Exception as exc:
            logger.debug("关闭通知引导弹窗跳过: %s", exc)

    def goto_chat(self, retries=3, timeout=60000):
        """导航到创作者私信页面并等待会话列表真正渲染就绪，带超时重试"""
        last_err = None
        for attempt in range(1, retries + 1):
            try:
                self.page.goto(
                    self.CHAT_URL,
                    wait_until="domcontentloaded",
                    timeout=timeout,
                )
                # 等待可见会话列表渲染出好友项，避免仅命中外层空壳 #sub-app 或隐藏 tab
                self.page.wait_for_function(
                    _CHAT_LIST_READY_JS,
                    timeout=_CHAT_LIST_READY_TIMEOUT_MS,
                )
                self.page.wait_for_timeout(_CHAT_POST_LOAD_WAIT_MS)
                self._dismiss_notice_guide()
                return
            except Exception as e:
                last_err = e
                logger.warning("私信页面第 %d/%d 次加载未就绪: %s", attempt, retries, e)
                if attempt < retries:
                    time.sleep(5 * attempt)
        raise last_err

    def api_fetch(self, method, path, params=None, body=None):
        """通过浏览器内 fetch() 调用 API。仅用于不需要 a_bogus 的简单端点"""
        import urllib.parse
        url = "https://creator.douyin.com" + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        arg = {"method": method, "url": url, "body": body}
        js = """
        async (arg) => {
            const o = {method: arg.method, headers: {'Accept':'application/json'}, credentials: 'include'};
            if (arg.body) { o.body = JSON.stringify(arg.body); o.headers['Content-Type'] = 'application/json'; }
            const r = await fetch(arg.url, o);
            const t = await r.text();
            try { return JSON.parse(t); }
            catch (e) { return {_status: r.status, _text: t.substring(0,300)}; }
        }
        """
        return self.page.evaluate(js, arg)

    def close(self):
        if self._browser:
            try:
                self._browser.close()
            except Exception as exc:
                logger.debug("关闭浏览器异常: %s", exc)
            self._browser = None
        if self._pw:
            try:
                self._pw.stop()
            except Exception as exc:
                logger.debug("停止 Playwright 异常: %s", exc)
            self._pw = None
