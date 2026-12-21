"""主任务 — 边滚动好友列表边匹配目标，找到立即发消息"""
import traceback
import time
from core.signer import Signer
from core.msg_builder import build_message
from utils.logger import setup_logger
from utils.config import get_config, get_userData

config = get_config()
userData = get_userData()
logger = setup_logger(level=config.get("logLevel", "Info"))
matchMode = config.get("matchMode", "nickname")
groupMatchMode = config.get("groupMatchMode", "name")


_SCROLL_CONTAINER_JS = """
() => {
    let el = null;
    const newContainers = document.querySelectorAll('.conversationConversationListwrapper');
    for (const c of newContainers) {
        if (c.clientHeight > 0 && c.scrollHeight > c.clientHeight) {
            el = c;
            break;
        }
    }
    if (!el) {
        const grids = document.querySelectorAll('.ReactVirtualized__Grid');
        for (const g of grids) {
            if (g.clientHeight <= 0 || g.scrollHeight <= g.clientHeight) continue;
            if (!g.querySelector('[class*="item-header-name-"]')) continue;
            if (!el || g.scrollHeight > el.scrollHeight) el = g;
        }
    }
    if (!el) el = document.querySelector('[class*="semi-list"]') ||
                   document.querySelector('#sub-app ul');
    if (!el) return false;
    const prevTop = el.scrollTop;
    if (el.scrollTop + el.clientHeight < el.scrollHeight - 10) {
        // 按可见高度的 60% 滚动，保证相邻两屏有 40% 重叠，避免虚拟列表跳行漏人
        const step = Math.max(200, Math.floor(el.clientHeight * 0.6));
        el.scrollTop = Math.min(el.scrollTop + step, el.scrollHeight);
        return el.scrollTop > prevTop;
    }
    return false;
}
"""

_GRID_TOP_JS = """
() => {
    const newContainers = document.querySelectorAll('.conversationConversationListwrapper');
    for (const c of newContainers) {
        if (c.clientHeight > 0) {
            c.scrollTop = 0;
            return;
        }
    }
    let el = null;
    document.querySelectorAll('.ReactVirtualized__Grid').forEach(g => {
        if (g.clientHeight > 0 && g.scrollHeight > g.clientHeight &&
            g.querySelector('[class*="item-header-name-"]') &&
            (!el || g.scrollHeight > el.scrollHeight)) el = g;
    });
    if (el) el.scrollTop = 0;
}
"""

# 在会话列表中定位目标（兼容新版 IM 与旧版虚拟列表）
_FIND_AND_CLICK_JS = """
(arg) => {
    const nick = arg.nick, exact = arg.exact;
    let newContainer = null;
    document.querySelectorAll('.conversationConversationListwrapper').forEach(c => {
        if (c.clientHeight > 0 && !newContainer) newContainer = c;
    });
    if (newContainer) {
        const cr = newContainer.getBoundingClientRect();
        let best = null, bestDist = Infinity, count = 0;
        newContainer.querySelectorAll('.conversationConversationItemtitle').forEach(s => {
            const text = (s.textContent || '').trim();
            const hit = exact ? text === nick : text.indexOf(nick) >= 0;
            if (!hit || s.offsetParent === null) return;
            count++;
            const row = s.closest('.conversationConversationItemwrapper') || s;
            const r = row.getBoundingClientRect();
            const dist = Math.max(0, cr.top - r.bottom, r.top - cr.bottom);
            if (dist < bestDist) { bestDist = dist; best = row; }
        });
        if (!best) return 'not-in-dom';
        best.scrollIntoView({block: 'nearest'});
        const r = best.getBoundingClientRect();
        if (r.width <= 0 || r.height <= 0) return 'not-in-dom';
        return {status: 'coord', x: r.left + r.width / 2, y: r.top + r.height / 2, count: count};
    }

    let grid = null;
    document.querySelectorAll('.ReactVirtualized__Grid').forEach(g => {
        if (g.clientHeight > 0 && g.scrollHeight > g.clientHeight &&
            g.querySelector('[class*="item-header-name-"]') &&
            (!grid || g.scrollHeight > grid.scrollHeight)) grid = g;
    });
    if (!grid) return 'no-grid';
    const gr = grid.getBoundingClientRect();
    let best = null, bestDist = Infinity, count = 0;
    grid.querySelectorAll('[class*="item-header-name-"]').forEach(s => {
        const text = (s.textContent || '').trim();
        const hit = exact ? text === nick : text.indexOf(nick) >= 0;
        if (!hit || s.offsetParent === null) return;
        count++;
        const r = s.getBoundingClientRect();
        const dist = Math.max(0, gr.top - r.bottom, r.top - gr.bottom);
        if (dist < bestDist) { bestDist = dist; best = s; }
    });
    if (!best) return 'not-in-dom';
    best.click();
    return 'clicked:' + count + ':' + Math.round(bestDist);
}
"""

# 校验右侧聊天框已打开，且聊天窗口顶部标题确实切换为当前目标，防止发重给上一个人
_CHAT_OPENED_JS = """
(arg) => {
    const newInput = document.querySelector('.messageEditorinputArea');
    if (newInput && newInput.offsetParent !== null) {
        if (!arg || !arg.nick) return true;
        const headers = document.querySelectorAll('.RightPanelHeadertitle');
        for (const h of headers) {
            if (h.offsetParent === null) continue;
            const text = (h.textContent || '').trim();
            const hit = arg.exact ? text === arg.nick : text.indexOf(arg.nick) >= 0;
            if (hit) return true;
        }
        return false;
    }

    const input = document.querySelector('[class*="chat-input-"]');
    if (!input || input.offsetParent === null) return false;
    if (!arg || !arg.nick) return true;
    const headers = document.querySelectorAll('[class*="box-header-name-"]');
    for (const h of headers) {
        if (h.offsetParent === null) continue;
        const text = (h.textContent || '').trim();
        const hit = arg.exact ? text === arg.nick : text.indexOf(arg.nick) >= 0;
        if (hit) return true;
    }
    return false;
}
"""


_SEND_CONFIRM_TIMEOUT_SEC = 8.0
_SEND_POLL_INTERVAL_SEC = 0.4
_EXPECTED_SNIPPET_LEN = 20
_POST_SEND_SETTLE_SEC = 1.0
_PRE_CLOSE_FLUSH_SEC = 3.0
_NEW_FRIEND_TAB_LABEL = "互关"
_NEW_GROUP_TAB_LABEL = "群聊"
_FRIEND_TAB_XPATH = 'xpath=//*[@id="sub-app"]/div/div/div[1]/div[2]'
_FRIEND_TAB_CLICK_TIMEOUT_MS = 10000
_FRIEND_LIST_READY_TIMEOUT_MS = 15000
_NEW_CHAT_INPUT_SELECTOR = ".messageEditorinputArea"
_LEGACY_CHAT_INPUT_XPATH = 'xpath=//div[contains(@class, "chat-input-")]'
_VISIBLE_LIST_READY_JS = """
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

_CLICK_TAG_JS = """
(label) => {
    const tags = document.querySelectorAll('.conversationFilterTagBartagItemLabel');
    for (const t of tags) {
        if ((t.textContent || '').trim() === label && t.offsetParent !== null) {
            const r = t.getBoundingClientRect();
            return {x: r.left + r.width / 2, y: r.top + r.height / 2};
        }
    }
    return null;
}
"""

# 读取当前聊天窗口发送前后状态：输入框文本、发送按钮是否禁用、消息气泡数与尾部文本
_CHAT_STATE_JS = """
() => {
    const newInput = document.querySelector('.messageEditorinputArea');
    if (newInput && newInput.offsetParent !== null) {
        const msgNodes = Array.from(
            document.querySelectorAll('.messageMessageListlist .messageMessageBoxmessageBox')
        );
        // 新版消息列表倒序渲染，最新消息位于 DOM 最前 3 条
        const tailTextList = msgNodes
            .slice(0, 3)
            .map(node => (node.innerText || '').trim());
        return {
            inputText: (newInput.innerText || newInput.textContent || '')
                .replace(/[\u200B\uFEFF]/g, '')
                .trim(),
            sendDisabled: false,
            messageCount: msgNodes.length,
            tailTextList: tailTextList,
            newestText: tailTextList.length > 0 ? tailTextList[0] : ''
        };
    }

    const input = document.querySelector('[class*="chat-input-"]');
    const sendBtn = document.querySelector('button.chat-btn');
    const box = document.querySelector('[class*="box-content-"]');
    const msgNodes = box
        ? Array.from(box.querySelectorAll('[class*="box-item-message-"]'))
        : [];
    const tailTextList = msgNodes
        .slice(-3)
        .map(node => (node.innerText || '').trim());
    return {
        inputText: input ? (input.innerText || input.textContent || '').trim() : '',
        sendDisabled: sendBtn ? !!sendBtn.disabled : true,
        messageCount: msgNodes.length,
        tailTextList: tailTextList,
        newestText: tailTextList.length > 0 ? tailTextList[tailTextList.length - 1] : ''
    };
}
"""


def _wait_chat_opened(page, nick, exact=True, timeout_sec=5.0):
    """轮询等待右侧聊天窗口真正切换到目标对象"""
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if page.evaluate(_CHAT_OPENED_JS, {"nick": nick, "exact": exact}):
            return True
        time.sleep(0.4)
    return False


def _wait_message_delivered(
    page, before_state, expected_snippet, timeout_sec=_SEND_CONFIRM_TIMEOUT_SEC
):
    """轮询确认输入框已清空、消息列表真实变化且最新一条气泡为刚发出的消息"""
    before_count = before_state["messageCount"]
    before_tail_list = before_state["tailTextList"]
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        chat_state = page.evaluate(_CHAT_STATE_JS)
        list_updated = (
            chat_state["messageCount"] > before_count
            or chat_state["tailTextList"] != before_tail_list
        )
        newest_matched = (
            not expected_snippet
            or expected_snippet in chat_state.get("newestText", "")
        )
        if not chat_state["inputText"] and list_updated and newest_matched:
            return True
        time.sleep(_SEND_POLL_INTERVAL_SEC)
    return False


def _get_chat_input_locator(page):
    """获取当前页面的聊天输入框定位器（优先新版编辑器，回退旧版）"""
    new_input = page.locator(_NEW_CHAT_INPUT_SELECTOR)
    if new_input.count() > 0 and new_input.first.is_visible():
        return new_input.first
    legacy_input = page.locator(_LEGACY_CHAT_INPUT_XPATH)
    legacy_input.wait_for(timeout=config.get("browserTimeout", 120000))
    return legacy_input.first


def _type_and_send(page, label, logger):
    """在已打开的聊天窗口中输入消息、触发发送并校验真实送达"""
    chat_input = _get_chat_input_locator(page)

    before_state = page.evaluate(_CHAT_STATE_JS)
    message = build_message()
    line_list = message.replace("\\n", "\n").split("\n")

    # 显式点击聚焦并清理残留草稿，避免刚切换会话时输入丢焦
    chat_input.click()
    chat_input.press("Control+A")
    chat_input.press("Backspace")
    for idx, line in enumerate(line_list):
        chat_input.type(line)
        if idx != len(line_list) - 1:
            chat_input.press("Shift+Enter")

    after_input_state = page.evaluate(_CHAT_STATE_JS)
    if not after_input_state["inputText"] or after_input_state["sendDisabled"]:
        logger.warning(
            "给 %s 输入消息未生效（inputLen=%d, sendDisabled=%s），放弃本次发送以触发重试",
            label,
            len(after_input_state["inputText"]),
            after_input_state["sendDisabled"],
        )
        return False

    logger.debug(f"发送: {message[:50]}...")
    send_btn = page.locator("button.chat-btn:not([disabled])")
    if send_btn.count() > 0 and send_btn.first.is_visible():
        send_btn.first.click()
    else:
        chat_input.press("Enter")

    expected_snippet = line_list[0].strip()[:_EXPECTED_SNIPPET_LEN]
    if not _wait_message_delivered(page, before_state, expected_snippet):
        logger.warning(f"给 {label} 发送后未确认送达（输入框或消息列表未更新），将重试")
        return False

    time.sleep(_POST_SEND_SETTLE_SEC)
    logger.info(f"已给 {label} 发送续火花消息")
    return True


def _match_target(mapping, target, mode):
    """纯函数：在映射中查找目标。返回 {"nickname": ..., "user_id": ...} 或 None。"""
    if mode == "short_id":
        return mapping.get(str(target))
    for _sid, v in mapping.items():
        if v["nickname"] == str(target):
            return v
    return None


def _all_targets_found(mapping, targets, mode):
    """判断配置的所有目标是否都已出现在映射中"""
    if not targets:
        return False
    return all(_match_target(mapping, t, mode) is not None for t in targets)


def handle_response_for_map(resp, mapping):
    """拦截新版 /im/user/info/ 与旧版 user_detail 响应，更新目标映射"""
    if resp.status != 200:
        return
    if "/im/user/info/" in resp.url:
        try:
            for user_info in resp.json().get("data", []):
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
                        mapping[key_val] = entry
        except Exception as exc:
            logger.debug("解析 /im/user/info/ 失败: %s", exc)
        return

    if "user_detail" not in resp.url:
        return
    try:
        data = resp.json()
        for item in data.get("user_list", []):
            uid = item.get("user_id", "")
            user = item.get("user", {})
            sid = str(user.get("ShortId", ""))
            nick = user.get("nickname", "")
            if sid and uid:
                mapping[sid] = {"nickname": nick, "user_id": uid}
    except Exception as exc:
        logger.debug("解析 user_detail 失败: %s", exc)


def _switch_friend_tab(page, logger):
    """切换好友分组标签：优先新版“互关”，不存在时回退旧版“朋友私信”"""
    tag_pos = page.evaluate(_CLICK_TAG_JS, _NEW_FRIEND_TAB_LABEL)
    if tag_pos:
        page.mouse.click(tag_pos["x"], tag_pos["y"])
        return
    try:
        page.locator(_FRIEND_TAB_XPATH).click(timeout=_FRIEND_TAB_CLICK_TIMEOUT_MS)
    except Exception as exc:
        logger.warning("点击好友分组标签失败，将在当前列表继续收集: %s", exc)


def scroll_and_find(page, mapping, targets, logger):
    """切换到好友分组并滚动好友列表收集映射；找齐所有目标或滚到底部后结束"""
    def on_resp(resp):
        handle_response_for_map(resp, mapping)

    page.on("response", on_resp)
    try:
        _switch_friend_tab(page, logger)
        try:
            page.wait_for_function(
                _VISIBLE_LIST_READY_JS,
                timeout=_FRIEND_LIST_READY_TIMEOUT_MS,
            )
        except Exception as exc:
            logger.warning("等待好友列表渲染超时: %s", exc)
        time.sleep(config.get("friendListTimeout", 2000) / 1000)

        page.evaluate(_GRID_TOP_JS)
        time.sleep(0.5)

        for _ in range(400):
            if _all_targets_found(mapping, targets, matchMode):
                logger.debug("已提前收集齐全部目标好友映射")
                break
            moved = page.evaluate(_SCROLL_CONTAINER_JS)
            time.sleep(0.35)
            if not moved:
                # 到底部后再多等一拍让最后的 user_detail 返回，确认没有新加载项
                time.sleep(1.0)
                if not page.evaluate(_SCROLL_CONTAINER_JS):
                    break
        time.sleep(1.0)
    finally:
        page.remove_listener("response", on_resp)
    logger.debug(f"收集到 {len(mapping)} 个目标映射")


def _trigger_item_click(page, find_res):
    """根据定位返回值触发点击（新版坐标点击 / 旧版 DOM 点击）"""
    if isinstance(find_res, dict) and find_res.get("status") == "coord":
        page.mouse.click(find_res["x"], find_res["y"])
        return True
    return isinstance(find_res, str) and find_res.startswith("clicked")


def _locate_and_open_chat(page, nick, exact=True):
    """从列表顶部逐步向下滚动，找到目标并确认右侧聊天窗口标题切换成功"""
    page.evaluate(_GRID_TOP_JS)
    time.sleep(0.4)

    for _ in range(400):
        res = page.evaluate(_FIND_AND_CLICK_JS, {"nick": nick, "exact": exact})
        if _trigger_item_click(page, res):
            if _wait_chat_opened(page, nick, exact=exact, timeout_sec=5.0):
                return True

        moved = page.evaluate(_SCROLL_CONTAINER_JS)
        time.sleep(0.3)
        if not moved:
            # 到达底部后最后检查一次
            res = page.evaluate(_FIND_AND_CLICK_JS, {"nick": nick, "exact": exact})
            if _trigger_item_click(page, res):
                if _wait_chat_opened(page, nick, exact=exact, timeout_sec=5.0):
                    return True
            break

    return False


def try_click_and_send(page, target, mapping, logger):
    """尝试点击一个目标好友并发送消息。返回 True 如果成功。"""
    info = _match_target(mapping, target, matchMode)

    if not info:
        logger.warning(f"映射中未找到目标: {target}")
        return False

    nickname = info["nickname"].strip()

    if not _locate_and_open_chat(page, nickname, exact=True):
        logger.warning(f"未找到可见的 {nickname}（或聊天窗口未能切换过去）")
        return False

    time.sleep(1)
    try:
        return _type_and_send(page, nickname, logger)
    except Exception as e:
        logger.error(f"发送消息失败: {e}")
        return False


def do_user_task(signer, username, targets, sent_targets):
    """处理单个账号的私聊任务，返回未发送成功的目标列表"""
    page = signer.page
    remaining = [t for t in targets if str(t) not in sent_targets]
    if not remaining:
        return []

    logger.info(f"开始处理账号 {username}（待发送 {len(remaining)}/{len(targets)}）")

    # 复用 signer 导航前即常驻收集的映射表；若首次未收齐，刷新页面重试一次
    mapping = signer.user_map
    for collect_try in range(2):
        scroll_and_find(page, mapping, remaining, logger)
        if mapping and _all_targets_found(mapping, remaining, matchMode):
            break
        if collect_try == 0:
            missing = [t for t in remaining if _match_target(mapping, t, matchMode) is None]
            logger.warning(f"好友映射未收齐（缺少 {len(missing)} 个），刷新页面重试收集")
            signer.goto_chat()

    if not mapping:
        logger.warning("未收集到好友信息")
        return remaining

    failed = []
    retry_times = config.get("taskRetryTimes", 3)
    for target in remaining:
        ok = False
        for attempt in range(retry_times):
            try:
                if try_click_and_send(page, target, mapping, logger):
                    sent_targets.add(str(target))
                    ok = True
                    break
            except Exception as e:
                logger.warning(f"给 {target} 发消息失败(尝试{attempt+1}): {e}")
                time.sleep(2)
        if not ok:
            failed.append(target)

    if sent_targets:
        time.sleep(_PRE_CLOSE_FLUSH_SEC)
    logger.info(
        f"账号 {username} 私聊任务完成: 成功 {len(sent_targets)}/{len(targets)}，失败 {len(failed)}"
    )
    return failed


def do_group_task(signer, username, groups, sent_groups):
    """群聊续火花，返回未发送成功的群聊列表"""
    valid_groups = [str(g).strip() for g in groups if str(g).strip()]
    remaining = [g for g in valid_groups if g not in sent_groups]
    if not remaining:
        return []

    page = signer.page
    logger.info(f"开始群聊任务: {username}（待发送 {len(remaining)} 个群）")

    # 重新导航到聊天页（私聊任务后可能跳到了 home）
    signer.goto_chat()

    # 点击群聊 tab：优先新版“群聊”，回退旧版“群消息”
    try:
        tabs = page.evaluate(_CLICK_TAG_JS, _NEW_GROUP_TAB_LABEL)
        if not tabs:
            tabs = page.evaluate("""
            () => {
                var divs = document.querySelectorAll('#sub-app > div > div > div:first-child > div');
                for (var i = 0; i < divs.length; i++) {
                    var d = divs[i]; var r = d.getBoundingClientRect();
                    if (d.textContent.indexOf('群消息') >= 0) return {x: r.x + r.width/2, y: r.y + r.height/2};
                }
                return null;
            }
            """)
        if tabs:
            page.mouse.click(tabs['x'], tabs['y'])
            logger.debug("已点击群聊 tab")
            time.sleep(3)
    except Exception as e:
        logger.error(f"点击群聊 tab 失败: {e}")
        return remaining

    failed = []
    retry_times = config.get("taskRetryTimes", 3)
    for group_str in remaining:
        ok = False
        for attempt in range(retry_times):
            try:
                if _send_to_group(page, group_str, logger):
                    sent_groups.add(group_str)
                    ok = True
                    break
            except Exception as e:
                logger.warning(f"群 {group_str} 发消息失败(尝试{attempt+1}): {e}")
                time.sleep(2)
        if not ok:
            failed.append(group_str)

    if sent_groups:
        time.sleep(_PRE_CLOSE_FLUSH_SEC)
    logger.info(f"群聊任务完成: {username}（失败 {len(failed)}）")
    return failed


def _send_to_group(page, target, logger):
    """在群列表中找到目标群，点击并发送消息"""
    if not _locate_and_open_chat(page, target, exact=False):
        logger.warning(f"未找到群聊: {target}")
        return False

    time.sleep(1)
    try:
        return _type_and_send(page, target, logger)
    except Exception as e:
        logger.error(f"群聊发送消息失败: {e}")
        return False


def runTasks():
    logger.info("开始执行任务")
    all_ok = True
    account_retries = config.get("taskRetryTimes", 3)

    for user in userData:
        username = user.get("username", "未知用户")
        cookies = user["cookies"]
        targets = user.get("targets", [])
        groups = [g for g in user.get("groups", []) if str(g).strip()]

        if not targets and not groups:
            logger.warning(f"账号 {username} 没有目标好友或群聊")
            continue

        sent_targets = set()
        sent_groups = set()
        account_ok = False

        for acc_attempt in range(1, account_retries + 1):
            signer = None
            try:
                signer = Signer(cookies)
                failed_targets = []
                failed_groups = []
                if targets:
                    failed_targets = do_user_task(signer, username, targets, sent_targets)
                if groups:
                    failed_groups = do_group_task(signer, username, groups, sent_groups)

                if not failed_targets and not failed_groups:
                    account_ok = True
                    break

                logger.warning(
                    f"账号 {username} 第 {acc_attempt} 轮仍有未完成项"
                    f"（好友失败 {len(failed_targets)}，群聊失败 {len(failed_groups)}）"
                )
            except Exception as e:
                logger.error(f"账号 {username} 第 {acc_attempt} 轮处理失败: {e}")
                traceback.print_exc()
            finally:
                if signer:
                    signer.close()

            if acc_attempt < account_retries:
                time.sleep(10)

        if not account_ok:
            all_ok = False
            logger.error(f"账号 {username} 经过 {account_retries} 轮尝试后仍有失败项")

    logger.info("所有任务执行完毕")
    return all_ok
