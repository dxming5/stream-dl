# -*- coding: utf-8 -*-
"""
小红书主页笔记抓取

与抖音最大的不同有三处，都靠真实浏览器规避，不手写签名：

1. 首屏约 60 条由页面状态下发（SSR），首页不发列表请求，
   只监听接口会整页丢失，因此先读页面状态再监听接口分页；
2. 列表只用来发现条目，数据不全（可能不带媒体地址），一律带 xsec_token
   打开详情取完整数据；详情页对 xsec_source 敏感，两个来源参数都试一次。
   每取到一条详情就通过 on_page 立刻交给编排层下载，下载完再取下一条，
   不会等整批详情取完才统一下载；成功 ID 由编排层在整批结束时统一落盘，
   平台层不再把一条详情伪装成一页；
3. 登录态看 web_session（a1 只是设备标识），浏览器数据目录与抖音隔离。

笔记字段读取（ID / 作者 / 时间 / token）也在这里；图文视频判定、去水印、
选码率与下载组装在 assemble.py。
"""

import json
import re
import time

from core import browser, config
from core.utils import safe_name

LIST_MARK = '/api/sns/web/v1/user_posted'   # 主页笔记列表
FEED_MARK = '/api/sns/web/v1/feed'          # 笔记详情
USER_INFO_MARK = '/api/sns/web/v1/user/otherinfo'   # 用户资料

API_MARK = '/api/sns/web/'                  # 业务接口前缀
FOLLOWING_HINT = 'follow'                   # 关注列表接口路径含 follow（只作优先与归因用）

LOGIN_COOKIE_NAMES = ('web_session',)
LOGIN_MODAL_SELECTOR = ('.login-container, .login-modal, .login-btn,'
                        ' #login-btn, .sign-in')

# 笔记列表容器：滚轮必须发到容器内部，否则落在空白处空转，
# 连续几次无新增就提前结束翻页，表现为只抓到最近一部分、越往下越容易漏
LIST_SELECTORS = (
    '#userPostedFeeds',
    '.feeds-page .feeds-container',
    '.feeds-container',
    '.note-list',
)

# 抓取范围早停阈值：连续这么多条笔记都早于截止时间就停止翻页
DEFAULT_STALE_LIMIT = 12

# ---------------- 关注列表 ----------------

# 小红书没有独立的关注页：只能从「自己的主页 → 点开关注列表」进入
EXPLORE_URL = 'https://www.xiaohongshu.com/explore'
PROFILE_URL = 'https://www.xiaohongshu.com/user/profile/{uid}'

# 关注弹窗的滚动容器随版本变化，探测不到时 scroll_step 会退化为窗口滚动
FOLLOWING_SELECTORS = (
    '.user-list',
    '.follow-list',
    '[class*="user-list"]',
    '[class*="follow"][class*="list"]',
    '[role="dialog"]',
)

# 响应里代表「用户数组」的字段名；接口路径会变，字段结构相对稳定
FOLLOWING_LIST_KEYS = ('users', 'followings', 'user_list', 'follow_list', 'follows')

# 等详情接口响应的上限；响应一到就返回，不靠固定间隔轮询
DETAIL_WAIT_MS = 3000

# 首屏由 SSR 下发；结构是 arr(5) → arr(60) → note，这里递归收集原始 note 对象，
# 不做字段裁剪——noteCard 里可能已经带了图片列表，能省掉补详情
SSR_NOTES_JS = """
() => {
  const state = window.__INITIAL_STATE__;
  const user = (state && state.user) || {};
  let notes = user.notes;
  if (notes && typeof notes === 'object' && notes.__v_isRef) notes = notes._value;

  const out = [];
  const seen = {};
  const walk = (node, depth) => {
    if (depth > 5 || !node || typeof node !== 'object') return;
    if (Array.isArray(node)) {
      node.forEach((item) => walk(item, depth + 1));
      return;
    }
    const id = node.id || node.noteId || node.note_id;
    const card = node.noteCard || node.note_card || null;
    if (id && (card || node.type)) {
      if (!seen[id]) {
        seen[id] = 1;
        out.push(node);
      }
      return;
    }
    Object.keys(node).forEach((key) => walk(node[key], depth + 1));
  };
  walk(notes, 0);
  return JSON.stringify(out);
}
"""

# 详情页可能把笔记数据直接写进页面状态，不走 XHR
NOTE_STATE_JS = """
(noteId) => {
  const state = window.__INITIAL_STATE__;
  if (!state || !state.note) return null;
  const map = state.note.noteDetailMap || {};
  let entry = map[noteId];
  if (!entry) {
    const values = Object.values(map);
    entry = values.length ? values[0] : null;
  }
  if (!entry) return null;
  const note = entry.note || entry;
  try { return JSON.parse(JSON.stringify(note)); } catch (error) { return null; }
}
"""

# 用户资料也可能只存在于页面状态（首屏 SSR，不发 otherinfo 请求）
USER_STATE_JS = """
() => {
  const state = window.__INITIAL_STATE__ || {};
  const unwrap = (value) => (
    value && typeof value === 'object' && value.__v_isRef ? value._value : value);
  const userRoot = unwrap(state.user) || {};
  const pageData = unwrap(userRoot.userPageData) || {};
  let basic = unwrap(pageData.basicInfo) || {};
  let interactions = unwrap(pageData.interactions) || [];
  if (Array.isArray(interactions)) interactions = interactions.map(unwrap);

  // 结构随版本变化：递归找一个带 nickname / red_id 的对象兜底
  if (!basic.nickname) {
    const seen = new Set();
    const walk = (node, depth) => {
      if (!node || typeof node !== 'object' || depth > 6 || seen.has(node)) return null;
      seen.add(node);
      const current = unwrap(node);
      if (!current || typeof current !== 'object') return null;
      if (!Array.isArray(current) && (current.nickname || current.red_id)) return current;
      for (const key of Object.keys(current)) {
        const found = walk(unwrap(current[key]), depth + 1);
        if (found) return found;
      }
      return null;
    };
    basic = walk(userRoot, 0) || basic;
  }
  return JSON.stringify({basic: basic, interactions: interactions});
}
"""

# 登录态：小红书匿名访问也会下发 web_session，不能只看 Cookie；
# 页面状态里的 user.loggedIn / userInfo.guest 才是可靠依据。
LOGIN_STATE_JS = """
() => {
  const state = window.__INITIAL_STATE__ || {};
  const unwrap = (value) => (
    value && typeof value === 'object' && value.__v_isRef ? value._value : value);
  const user = unwrap(state.user) || {};
  const info = unwrap(user.userInfo) || {};
  const flag = unwrap(user.loggedIn);
  return JSON.stringify({
    ready: typeof flag === 'boolean',
    logged: flag === true && info.guest !== true,
  });
}
"""

# 本人账号：explore 页登录后把当前用户写进页面状态（userInfo / user）
ME_STATE_JS = """
() => {
  const state = window.__INITIAL_STATE__ || {};
  const unwrap = (value) => (
    value && typeof value === 'object' && value.__v_isRef ? value._value : value);
  const root = unwrap(state.user) || {};
  const pick = (node) => {
    if (!node || typeof node !== 'object' || Array.isArray(node)) return null;
    const id = String(node.userId || node.user_id || node.id || '');
    if (!/^[0-9a-f]{24}$/i.test(id)) return null;
    return {id: id, name: (node.nickname || node.nickName || node.name || '')};
  };
  for (const key of ['userInfo', 'loggedInUser', 'user']) {
    const found = pick(unwrap(root[key]));
    if (found) return JSON.stringify(found);
  }
  // 结构随版本变化：递归找一个「24 位十六进制 ID」的对象兜底
  const seen = new Set();
  const walk = (node, depth) => {
    if (!node || typeof node !== 'object' || depth > 6 || seen.has(node)) return null;
    seen.add(node);
    const current = unwrap(node);
    if (!current || typeof current !== 'object') return null;
    if (!Array.isArray(current)) {
      const found = pick(current);
      if (found) return found;
    }
    for (const key of Object.keys(current)) {
      const found = walk(unwrap(current[key]), depth + 1);
      if (found) return found;
    }
    return null;
  };
  const found = walk(root, 0);
  return found ? JSON.stringify(found) : '';
}
"""

# 本人主页链接：登录后左侧导航的「我」直接指向 /user/profile/<uid>
ME_LINK_JS = """
() => {
  const out = [];
  document.querySelectorAll('a[href*="/user/profile/"]').forEach((node) => {
    const match = (node.getAttribute('href') || '').match(/\\/user\\/profile\\/([0-9a-zA-Z]+)/);
    if (!match) return;
    const uid = match[1];
    if (uid && uid !== 'me' && out.indexOf(uid) < 0) out.push(uid);
  });
  return out;
}
"""

# 点开前的链接快照：之后全页扫描只采信新增的主页链接
SNAPSHOT_JS = """
() => {
  const out = [];
  document.querySelectorAll('a[href*="/user/profile/"]').forEach((node) => {
    const match = (node.getAttribute('href') || '').match(/\\/user\\/profile\\/([0-9a-zA-Z]+)/);
    if (match && match[1] && match[1] !== 'me') out.push(match[1]);
  });
  return out;
}
"""

# 「关注 N」入口候选：返回文本、数字、点击坐标与链接，交给 Python 端逐个尝试
# （小红书监听的是真实指针事件，单纯 el.click() 往往打不开列表）
ACTIVATE_FOLLOWING_JS = """
() => {
  const nodes = Array.from(document.querySelectorAll('div, span, a, p, button'));
  const candidates = [];
  const seen = new Set();
  const RE = /^(?:关注\\s*([\\d.,]+\\s*[万亿]?)?|([\\d.,]+\\s*[万亿]?)\\s*关注)$/;
  for (const node of nodes) {
    const text = (node.innerText || '').replace(/\\s+/g, ' ').trim();
    if (!text || text.length > 16) continue;
    const match = text.match(RE);
    if (!match) continue;
    const clickable = node.closest('a, button, [class*="count"], [class*="item"]')
                      || node;
    if (seen.has(clickable)) continue;
    seen.add(clickable);
    try { clickable.scrollIntoView({block: 'center', inline: 'center'}); }
    catch (error) {}
    const box = clickable.getBoundingClientRect();
    if (!box || box.width < 4 || box.height < 4) continue;
    candidates.push({
      digits: (match[1] || match[2] || '').replace(/\\s+/g, ''),
      text: text,
      tag: clickable.tagName || '',
      cls: String(clickable.className || '').slice(0, 60),
      href: clickable.getAttribute ? (clickable.getAttribute('href') || '') : '',
      html: (clickable.outerHTML || '').slice(0, 160),
      x: box.x + box.width / 2,
      y: box.y + box.height / 2,
    });
    if (candidates.length >= 6) break;
  }
  // 带数字的优先（「关注 2」比只有标签「关注」更像入口）
  candidates.sort((a, b) => (b.digits ? 1 : 0) - (a.digits ? 1 : 0));
  return JSON.stringify(candidates);
}
"""

# 按文本再找一次并点击（不依赖坐标，兜住坐标被遮挡的情况）
CLICK_TARGET_JS = """
(text) => {
  const nodes = Array.from(document.querySelectorAll('div, span, a, p, button'));
  for (const node of nodes) {
    const value = (node.innerText || '').replace(/\\s+/g, ' ').trim();
    if (value !== text) continue;
    const clickable = node.closest('a, button, [class*="count"], [class*="item"]')
                      || node;
    try {
      clickable.dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
      clickable.dispatchEvent(new MouseEvent('mouseup', {bubbles: true}));
      clickable.click();
      return true;
    } catch (error) {}
  }
  return false;
}
"""

# DOM 兜底：从关注弹窗里收 user_id（接口一页都没拿到时用）
# 返回 {scope, items}：scope 表示采集范围，全页结果不可信，交给差集过滤
DOM_FOLLOWING_JS = """
() => {
  const out = [];
  const seen = {};
  const LINK = /\\/user\\/profile\\/([0-9a-zA-Z]+)/;
  const NOISE = /^(已关注|互相关注|关注|粉丝|私信|回关|取消关注)$/;
  const collect = (root) => {
    root.querySelectorAll('a[href*="/user/profile/"]').forEach((node) => {
      const match = (node.getAttribute('href') || '').match(LINK);
      if (!match) return;
      const uid = match[1];
      if (!uid || uid === 'me' || seen[uid]) return;
      seen[uid] = 1;
      const card = node.closest('li, [class*="item"], [class*="user"], [class*="card"]')
                   || node;
      const cardText = (card.innerText || '').trim();
      let name = (node.innerText || '').trim().split('\\n')[0];
      if (!name || NOISE.test(name)) {
        const lines = cardText.split('\\n').map((line) => line.trim())
          .filter(Boolean);
        name = lines.find((line) => !NOISE.test(line)) || '';
      }
      out.push({user_id: uid, nickname: name});
    });
  };
  // 范围优先级：弹窗 → 关注列表容器 → 全页（全页不可信）
  const dialogs = Array.from(document.querySelectorAll(
    '[role="dialog"], [class*="modal"], [class*="dialog"], [class*="drawer"]'));
  const hit = dialogs.find(
    (node) => node.querySelectorAll('a[href*="/user/profile/"]').length >= 2);
  if (hit) {
    collect(hit);
    return {scope: 'dialog', items: out};
  }
  for (const selector of ['.user-list', '.follow-list',
                          '[class*="user-list"]', '[class*="follow"][class*="list"]']) {
    const box = document.querySelector(selector);
    if (box && box.querySelectorAll('a[href*="/user/profile/"]').length >= 2) {
      collect(box);
      return {scope: 'container', items: out};
    }
  }
  collect(document);
  return {scope: 'page', items: out};
}
"""

# 页面自检：用于区分「弹窗没打开」和「接口换了」
PAGE_STATS_JS = """
() => ({
  url: location.href,
  title: document.title,
  anchors: document.querySelectorAll('a[href*="/user/profile/"]').length,
  dialog: !!document.querySelector('[role="dialog"], [class*="modal"], [class*="dialog"]'),
})
"""


# ---------------- 字段读取 ----------------

def note_card_of(note):
    """列表项里的 note_card（不同版本字段名大小写不一）"""
    return note.get('note_card') or note.get('noteCard') or {}


def image_list_of(note):
    """图片列表（兼容 imageList / image_list）"""
    return note.get('imageList') or note.get('image_list') or []


def note_id_of(note):
    return note.get('note_id') or note.get('noteId') or note.get('id')


def author_of(note):
    """作者昵称：列表项可能在顶层，也可能在 note_card 里"""
    for source in (note, note_card_of(note)):
        user = source.get('user') or {}
        nickname = user.get('nickname') or user.get('nickName') or ''
        if nickname:
            return safe_name(nickname)
    return ''


def created_at(note):
    """发布时间统一为秒（小红书给的是毫秒）"""
    for source in (note, note_card_of(note)):
        value = source.get('time')
        try:
            value = int(value)
        except (TypeError, ValueError):
            continue
        if value > 10 ** 11:      # 毫秒
            value //= 1000
        return value
    return 0


def has_token(note):
    """是否带 xsec_token（没有它打不开详情）"""
    for source in (note, note_card_of(note)):
        if source.get('xsec_token') or source.get('xsecToken'):
            return True
    return False


def parse_user_id(raw):
    """
    从主页链接取 user_id 与规范化后的主页地址

    Returns:
        tuple: (user_id, user_url)
            保留原始链接（含 xsec_token），部分内容不带 token 会看不到
    """
    raw = (raw or '').replace('\ufeff', '').replace('\u200b', '').strip()
    raw = raw.strip('"').strip("'")
    if not raw:
        raise ValueError('缺少小红书主页链接')

    match = re.search(r'/user/profile/([0-9a-zA-Z]+)', raw)
    if match and match.group(1) != 'profile':
        return match.group(1), raw

    if re.match(r'^[0-9a-fA-F]{24}$', raw):
        return raw, 'https://www.xiaohongshu.com/user/profile/' + raw

    raise ValueError('无法从内容中识别小红书 user_id：{}'.format(raw[:80]))


def user_from_payload(payload):
    """
    从用户资料接口响应里取 basic_info 与 interactions

    Returns:
        tuple: (basic, interactions)；不是资料响应时返回 ({}, [])
    """
    if not isinstance(payload, dict):
        return {}, []
    data = payload.get('data')
    if not isinstance(data, dict):
        return {}, []
    basic = data.get('basic_info') or data.get('basicInfo') or {}
    interactions = data.get('interactions') or []
    if not isinstance(basic, dict):
        basic = {}
    if not isinstance(interactions, list):
        interactions = []
    return basic, interactions


def read_user_state(page):
    """
    读取页面状态里的用户资料（基础信息 + 互动计数）

    Returns:
        tuple: (basic, interactions)；取不到返回 ({}, [])
    """
    try:
        raw = page.evaluate(USER_STATE_JS)
    except Exception:
        return {}, []
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        return {}, []
    basic = data.get('basic') if isinstance(data, dict) else None
    interactions = data.get('interactions') if isinstance(data, dict) else None
    return (basic if isinstance(basic, dict) else {},
            interactions if isinstance(interactions, list) else [])


def _count_value(value):
    """把「1.2万」「3,456」这类计数文本或数字转成整数"""
    match = re.match(r'\s*([\d.]+)\s*([万亿]?)', str(value or ''))
    if not match:
        return None
    number = float(match.group(1))
    unit = match.group(2)
    if unit == '万':
        number *= 10000
    elif unit == '亿':
        number *= 100000000
    return int(number)


def _interaction_count(interactions, keys):
    """interactions 里某个计数的值；没有返回 None"""
    for item in interactions or ():
        if not isinstance(item, dict):
            continue
        key = item.get('type') or item.get('name') or ''
        if key in keys:
            return _count_value(item.get('count'))
    return None


def fans_count(interactions):
    """interactions 里粉丝计数；没有返回 None"""
    return _interaction_count(interactions, ('fans', '粉丝'))


def follows_count(interactions):
    """interactions 里「关注」计数；没有返回 None"""
    return _interaction_count(interactions, ('follows', 'follow', '关注'))


def read_me(page):
    """
    读取当前登录账号（explore 页的页面状态）

    Returns:
        dict: {'id': user_id, 'name': 昵称}；取不到返回 {}
    """
    try:
        raw = page.evaluate(ME_STATE_JS)
    except Exception:
        return {}
    try:
        data = json.loads(raw or '{}')
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def read_me_links(page):
    """页面上的主页链接（登录后导航里的「我」）；取不到返回空列表"""
    try:
        return [uid for uid in (page.evaluate(ME_LINK_JS) or []) if uid]
    except Exception:
        return []


def is_logged_in(page):
    """
    以页面状态判定小红书登录态（匿名态也有 web_session，Cookie 不可靠）

    页面状态是异步填充的：刚打开时可能还没有 loggedIn 字段，短暂等待即可。
    """
    waited = 0
    while waited < 3000:
        try:
            data = json.loads(page.evaluate(LOGIN_STATE_JS) or '{}')
            if data.get('ready'):
                return bool(data.get('logged'))
        except Exception:
            pass
        try:
            page.wait_for_timeout(300)
        except Exception:
            return False
        waited += 300
    return False


def login_state(page):
    """登录态 = Cookie + 页面状态；返回 (是否已登录, 是否有登录弹窗)"""
    logged, modal = browser.login_state(
        page, LOGIN_COOKIE_NAMES, LOGIN_MODAL_SELECTOR)
    if not logged:
        return False, modal
    return is_logged_in(page), modal


def wait_for_xhs_login(page, seconds, should_stop=None, on_progress=None,
                       verbose=True):
    """小红书专用扫码等待：Cookie + 页面状态双校验，避免把游客当已登录

    不复用 core.browser.wait_for_login：那里的判定只看 Cookie，而小红书
    匿名态同样下发 web_session。平台差异留在平台层，core 保持公用。
    """
    def say(text):
        if verbose:
            print('  ' + text)
        if on_progress:
            try:
                on_progress({'stage': 'following', 'message': text})
            except Exception:
                pass

    def logged_now():
        if not is_logged_in(page):
            return False
        try:
            return any(cookie.get('name') in LOGIN_COOKIE_NAMES
                       and cookie.get('value')
                       for cookie in page.context.cookies())
        except Exception:
            return False

    if logged_now():
        return True
    say('检测到未登录（登录态校验未通过），最多等待 {} 秒'.format(seconds))
    say('注意：必须在这个浏览器窗口里登录（请手动切换过去），你平时用的浏览器登录无效')
    waited = 0
    while waited < seconds * 1000:
        if should_stop and should_stop():
            say('等待登录已取消')
            return False
        try:
            page.wait_for_timeout(2000)
        except Exception:
            return False
        waited += 2000
        if logged_now():
            say('登录成功，继续读取关注列表')
            return True
        if waited % 20000 == 0:
            say('已等待 {}/{} 秒…'.format(waited // 1000, seconds))
    say('等待超时，按未登录状态继续')
    return False


def _user_items(payload):
    """在接口响应里找「用户」数组；笔记列表（带 note_card）不算"""
    if not isinstance(payload, dict):
        return []
    sources = []
    data = payload.get('data')
    if isinstance(data, dict):
        sources.append(data)
    sources.append(payload)
    for source in sources:
        for key in FOLLOWING_LIST_KEYS:
            value = source.get(key)
            if not isinstance(value, list):
                continue
            items = [item for item in value
                     if isinstance(item, dict)
                     and not (item.get('note_card') or item.get('noteCard'))]
            if items:
                return items
    return []


def _users_of(items):
    """
    把用户数组转成 [{'name', 'uid'}]（字段名大小写与包装层级都不写死）

    主页链接统一不带 xsec_token：token 会过期，记录文件里存下来后失效更难排查。
    """
    users = []
    for item in items or ():
        if not isinstance(item, dict):
            continue
        user = item.get('user') if isinstance(item.get('user'), dict) else item
        uid = user.get('user_id') or user.get('userId') or user.get('id') or ''
        uid = str(uid).strip() if uid else ''
        if not uid:
            continue
        name = (user.get('nickname') or user.get('nick_name')
                or user.get('name') or '').strip()
        users.append({'name': name, 'uid': uid})
    return users


def read_ssr_notes(page):
    """读取首屏下发的笔记列表；取不到时返回空列表"""
    try:
        raw = page.evaluate(SSR_NOTES_JS)
    except Exception:
        return []
    try:
        data = json.loads(raw or '[]')
    except ValueError:
        return []
    return [item for item in data
            if isinstance(item, dict) and note_id_of(item)]


def read_note_state(page, note_id):
    """读取详情页状态里的笔记数据"""
    try:
        return page.evaluate(NOTE_STATE_JS, note_id)
    except Exception:
        return None


def _feed_note(captured):
    """从已捕获的详情接口响应里取出笔记数据"""
    while captured:
        payload = browser.response_json(captured.pop(0))
        if not isinstance(payload, dict):
            continue
        items = (payload.get('data') or {}).get('items') or []
        if not items:
            continue
        card = (items[0] or {}).get('note_card') or {}
        if card:
            return card
    return None


def open_detail(context, note, timeout_ms):
    """
    打开一条笔记的详情页并取回完整数据

    详情页对 xsec_source 敏感，两种来源都试；状态与接口两路取到即用。
    详情标签一律后台创建，不激活浏览器窗口。

    Returns:
        dict|None: 笔记数据（字段大小写与列表可能不同，由解析层兼容）
    """
    note_id = note_id_of(note)
    token = (note.get('xsec_token') or note.get('xsecToken')
             or note_card_of(note).get('xsec_token')
             or note_card_of(note).get('xsecToken') or '')
    if not note_id or not token:
        return None

    def is_feed_response(response):
        return FEED_MARK in response.url and response.status == 200

    for source in ('pc_user', 'pc_followed'):
        url = ('https://www.xiaohongshu.com/explore/{}'
               '?xsec_token={}&xsec_source={}').format(note_id, token, source)
        # 已禁用 context.new_page()（前台创建会激活窗口）；统一走公用后台入口
        page = browser.new_background_page(context)
        if page is None:
            continue
        captured = []

        def on_response(response, bucket=captured):
            if is_feed_response(response):
                bucket.append(response)

        page.on('response', on_response)

        detail = None
        try:
            page.goto(url, wait_until='domcontentloaded', timeout=timeout_ms)

            # 部分详情直接写进页面状态，先读一次；没有再看已到达的接口响应
            detail = read_note_state(page, note_id) or _feed_note(captured)

            if not detail:
                # 等详情接口的响应：数据一到立刻返回，不再按固定间隔轮询
                try:
                    with page.expect_response(is_feed_response,
                                              timeout=min(timeout_ms, DETAIL_WAIT_MS)) as info:
                        pass
                    detail = _feed_note([info.value])
                except Exception:
                    # 等待期间响应也可能已被 on_response 收下
                    detail = _feed_note(captured)
        except Exception:
            detail = detail or _feed_note(captured)
        finally:
            try:
                page.close()
            except Exception:
                pass

        if detail:
            return detail
    return None


def fill_details(context, notes, options, should_stop=None, skip_ids=None,
                 on_note=None):
    """
    逐条取详情：列表数据只用于发现笔记，下载一律用详情

    没有 xsec_token 或详情打不开的笔记直接丢弃，不拿列表数据凑数；
    已经下载过的（skip_ids 命中）连详情页都不打开。

    每取到一条详情就立即调用 on_note(detail)，让它先下载完再取下一条，
    不会等整批详情都取完才统一下载。

    Returns:
        tuple: (details, stats)
            details: 详情数据列表
            stats:   {'found': 发现条数, 'filled': 取到条数,
                      'known': 已下载跳过条数, 'skipped': 丢弃条数}
    """
    skip_ids = set(skip_ids or ())
    timeout_ms = max(2000, int(options.get('timeout_ms') or 30000))
    targets = list(notes)

    details = []
    known = 0
    for note in targets:
        if should_stop and should_stop():
            break

        note_id = note_id_of(note)
        if not note_id or not has_token(note):
            continue
        if str(note_id) in skip_ids:
            known += 1
            continue
        detail = open_detail(context, note, timeout_ms)
        if not detail:
            continue

        detail = dict(detail)
        # 详情偶尔不带 ID：只补标识，不动内容字段
        if not note_id_of(detail):
            detail['note_id'] = note_id
        details.append(detail)

        # 取到一条就交出一条：下载在回调内完成，返回后才取下一条详情
        if on_note is not None:
            try:
                on_note(detail)
            except Exception:
                pass

    return details, {'found': len(targets), 'filled': len(details), 'known': known,
                     'skipped': len(targets) - len(details) - known}


def fetch_user_notes(target, options=None, since_ts=None,
                     on_progress=None, should_stop=None, on_profile=None,
                     on_page=None, known_ids=None, verbose=False):
    """
    抓取某博主的主页笔记

    Args:
        target:       主页链接（建议带 xsec_token）
        options:      抓取参数（profile_dir / headless / wait_login / max_scroll /
                      idle_rounds / timeout_ms / browser_channel / proxy）
        since_ts:     只保留发布时间 >= since_ts 的笔记
        on_progress:  进度回调
        should_stop:  取消检查函数
        on_profile:   主页信息回调：拿到博主资料就立即上报一次（不等抓完）
        on_page:      流式条目用 stream=True 逐条下载；页尾用 stream_end=True
                      通知编排层统一写 ID
        known_ids:    已下载的笔记 ID；命中的笔记连详情页都不打开
        verbose:      是否打印到控制台

    Returns:
        dict: user_id / user_url / nickname / pages / notes / has_more /
              restricted / cancelled / details / fetch_time
    """
    from playwright.sync_api import sync_playwright

    options = options or {}
    user_id, user_url = parse_user_id(target)
    profile_dir = options.get('profile_dir') or config.platform_profile_dir('xiaohongshu')
    headless = bool(options.get('headless', True))
    max_scroll = max(1, int(options.get('max_scroll') or 200))
    idle_rounds = max(1, int(options.get('idle_rounds') or 4))
    timeout_ms = max(5000, int(options.get('timeout_ms') or 30000))
    channel = options.get('browser_channel')
    proxy = options.get('proxy')
    wait_login = max(0, int(options.get('wait_login') or 0))
    stale_limit = max(1, int(options.get('stale_limit') or DEFAULT_STALE_LIMIT))

    pages = []
    pending = []
    profile_pending = []
    profile_basic = {}
    profile_interactions = []
    notes = []
    seen_ids = set()
    state = {'has_more': 1, 'cursor': ''}
    page_index = 0
    stale_run = 0
    early_stop = False
    page_batches = []          # [(批次序号, [note, ...])]：每批取完详情再回调下载
    batch_index = 0
    ready = {'login': False}   # 登录校验（含可能的 reload）完成前只入队，不下载

    def log(text):
        if verbose:
            print('  ' + text)

    def emit(event):
        if on_progress:
            try:
                on_progress(event)
            except Exception:
                pass

    def cancelled():
        return bool(should_stop and should_stop())

    profile_sent = {'done': False}

    def notify_profile():
        """主页信息一拿到就上报：编排层据此立即落盘记录文件，不必等抓取结束"""
        if profile_sent['done'] or not on_profile:
            return
        nickname = (profile_basic.get('nickname') or '').strip()
        if not nickname:
            return
        profile_sent['done'] = True
        try:
            on_profile({'nickname': nickname,
                        'user_url': user_url,
                        'user_id': user_id,
                        'follower_count': fans_count(profile_interactions)})
        except Exception:
            pass

    def accept(note):
        """入库一条笔记；返回是否新增（按 since_ts 过滤并驱动早停）"""
        nonlocal stale_run, early_stop
        note_id = note_id_of(note)
        if not note_id or note_id in seen_ids:
            return False
        created = created_at(note)
        if since_ts and created and created < since_ts:
            stale_run += 1
            if stale_run >= stale_limit:
                early_stop = True
            return False
        stale_run = 0
        seen_ids.add(note_id)
        notes.append(note)
        return True

    def on_response(response):
        if response.status != 200:
            return
        if LIST_MARK in response.url:
            pending.append(response)
        elif USER_INFO_MARK in response.url:
            profile_pending.append(response)

    def drain_profile():
        """解析用户资料接口：昵称、粉丝数"""
        nonlocal profile_basic, profile_interactions
        while profile_pending:
            payload = browser.response_json(profile_pending.pop(0))
            basic, interactions = user_from_payload(payload)
            if basic.get('nickname'):
                profile_basic = basic
                profile_interactions = interactions
        notify_profile()

    def notify_page(items, index, stream=False, stream_end=False):
        """把取到详情的笔记交给编排层下载；流模式页尾再统一记 ID

        stream=True    只下载，本页成功 ID 由编排层暂存
        stream_end=True 本页已处理完，编排层把暂存 ID 一次落盘
        异常只在这里吞掉，绝不让它中断翻页；分层处理在编排层。
        """
        if not on_page:
            return
        if not items and not stream_end:
            return
        payload = {'index': index,
                   'items': list(items),
                   'nickname': (profile_basic.get('nickname') or '').strip(),
                   'user_id': user_id,
                   'user_url': user_url}
        if stream:
            payload['stream'] = True
        if stream_end:
            payload['stream_end'] = True
        try:
            on_page(payload)
        except Exception:
            pass

    def flush_batches():
        """把暂存的批次按批取详情：逐条下载，整批结束统一记一次 ID

        context 是外层 with 里的浏览器上下文，调用时必然已就绪。
        """
        while page_batches:
            if cancelled():
                return
            index, items = page_batches.pop(0)

            def take(detail, batch=index):
                """单条详情到手就交给编排层下载：本条的下载在回调内完成"""
                notify_page([detail], batch, stream=True)

            details, stats = fill_details(
                context, items, options,
                should_stop=should_stop,
                skip_ids=known_ids,
                on_note=take)
            detail_notes.extend(details)
            for key in detail_stats:
                detail_stats[key] += stats.get(key, 0)
            # 真实列表页结束：通知编排层把这一页暂存的成功 ID 一次落盘
            notify_page([], index, stream_end=True)

    def drain():
        """把已捕获的列表响应解析入队；本页被接受的笔记作为一批交给下载"""
        nonlocal page_index, batch_index
        while pending:
            response = pending.pop(0)
            payload = browser.response_json(response)
            if not isinstance(payload, dict):
                continue

            data = payload.get('data') or {}
            raw_notes = data.get('notes') or []
            pages.append(payload)
            state['has_more'] = data.get('has_more', state['has_more'])
            state['cursor'] = data.get('cursor', state['cursor'])

            accepted = []
            for note in raw_notes:
                if isinstance(note, dict) and accept(note):
                    accepted.append(note)

            page_index += 1
            if accepted:
                batch_index += 1
                page_batches.append((batch_index, accepted))
            # 页级进度只更新界面计数（页数 / 累计条数），不再逐页打印
            emit({'stage': 'scrape', 'pages': page_index, 'count': len(notes)})

            if payload.get('success') is False:
                log('接口返回失败：code={} msg={}'.format(
                    payload.get('code'), payload.get('msg')))

            # 登录已就绪：本批立即取详情并下载，取完再回主循环继续翻页
            if ready['login'] and page_batches:
                flush_batches()

    stop_reason = 'max_scroll'
    restricted = False
    nickname = ''
    stopped = False
    detail_notes = []
    detail_stats = {'found': 0, 'filled': 0, 'known': 0, 'skipped': 0}

    emit({'stage': 'scrape', 'pages': 0, 'count': 0, 'message': '正在启动浏览器…'})

    with sync_playwright() as playwright:
        context = browser.launch_context(
            playwright, profile_dir, headless,
            channel=channel, proxy=proxy)
        try:
            # 已禁用 context.new_page()：兜底也只走后台创建，不激活窗口
            page = (context.pages[0] if context.pages
                    else browser.new_background_page(context))
            if page is None:
                raise RuntimeError('无法创建后台标签页：浏览器上下文无可用页面')
            page.on('response', on_response)
            page.goto(user_url, wait_until='domcontentloaded', timeout=timeout_ms)
            emit({'stage': 'scrape', 'pages': 0, 'count': 0,
                  'message': '已打开主页，等待笔记列表…'})

            # 用户资料接口与首屏数据通常同时到达：先短等一次，
            # 即使 wait_login=0 也能拿到博主名与粉丝数
            profile_waited = 0
            while not profile_basic and profile_waited < 3000:
                page.wait_for_timeout(500)
                profile_waited += 500
                drain_profile()
            if not profile_basic:
                profile_basic, profile_interactions = read_user_state(page)
            notify_profile()

            # 首屏：页面状态下发，不发列表请求；状态是增量填充的，稍等再读一次取更全
            first_page = read_ssr_notes(page)
            if not first_page:
                waited = 0
                while not first_page and waited < 10000:
                    if cancelled():
                        break
                    page.wait_for_timeout(500)
                    waited += 500
                    first_page = read_ssr_notes(page)
            page.wait_for_timeout(800)
            later = read_ssr_notes(page)
            if len(later) > len(first_page):
                first_page = later

            ssr_accepted = [note for note in first_page if accept(note)]
            if ssr_accepted:
                # 首屏同样按批处理：登录校验（含可能的 reload）完成后再取详情、下载
                batch_index += 1
                page_batches.append((batch_index, ssr_accepted))
            if first_page:
                emit({'stage': 'scrape', 'pages': 0, 'count': len(notes),
                      'message': '首屏 {} 条，累计 {} 条'.format(len(first_page), len(notes))})

            # 等分页接口；期间可人工登录、过滑块
            waited = 0
            while not pages and waited < wait_login * 1000:
                if cancelled():
                    stop_reason = '用户取消'
                    stopped = True
                    break
                page.wait_for_timeout(1000)
                waited += 1000
                drain()
                drain_profile()
                if waited % 15000 == 0:
                    logged, modal = browser.login_state(
                        page, LOGIN_COOKIE_NAMES, LOGIN_MODAL_SELECTOR)
                    log('已等待 {} 秒：登录态={}{}'.format(
                        waited // 1000, '已登录' if logged else '未登录',
                        '，页面有登录入口' if modal else ''))

            logged, modal = browser.login_state(
                page, LOGIN_COOKIE_NAMES, LOGIN_MODAL_SELECTOR)
            if not logged or modal:
                logged_in = browser.wait_for_login(
                    page, wait_login, LOGIN_COOKIE_NAMES, LOGIN_MODAL_SELECTOR,
                    should_stop=should_stop, on_progress=on_progress,
                    verbose=verbose, required_label='web_session')
                restricted = not logged_in
                if logged_in:
                    # 登录后重新拉一次，避免匿名态只给首屏
                    page.reload(wait_until='domcontentloaded')
                    waited = 0
                    before = len(pages)
                    while len(pages) == before and waited < 15000:
                        if cancelled():
                            break
                        page.wait_for_timeout(1000)
                        waited += 1000
                        drain()
                        drain_profile()
            if not notes and not pages and not stopped:
                raise RuntimeError(
                    '未抓取到任何笔记：可能未登录、登录已失效、xsec_token 已过期，'
                    '或该主页没有公开笔记（请在浏览器窗口确认后重试）')

            # 登录校验已完成：把暂存的批次（首屏 + 已抓到的分页）逐批取详情并下载
            ready['login'] = True
            flush_batches()

            # 滚动翻页
            last_total = len(notes)
            idle = 0
            for _index in range(max_scroll):
                if cancelled():
                    stop_reason = '用户取消'
                    stopped = True
                    break
                if early_stop:
                    stop_reason = '已到时间范围边界'
                    break
                if state['has_more'] == 0:
                    stop_reason = 'has_more=0'
                    break
                info = browser.scroll_step(page, LIST_SELECTORS)
                page.wait_for_timeout(1200)
                drain()
                drain_profile()
                if len(notes) > last_total:
                    last_total = len(notes)
                    idle = 0
                else:
                    idle += 1
                    if idle % 2 == 0:
                        log('连续 {} 次无新增（滚动容器 {} 个，位移 {} 个）'.format(
                            idle, (info or {}).get('targets', 0), (info or {}).get('moved', 0)))
                    if idle >= idle_rounds:
                        stop_reason = '连续 {} 次无新增'.format(idle)
                        break
            else:
                stop_reason = '达到 max_scroll 上限'

            # 列表只用于发现条目：剩余批次（滚动结束前入队的）也走同一路径
            if not stopped:
                flush_batches()

            # 资料接口最准；没有时退回详情作者，最后用页面标题
            if not profile_basic:
                profile_basic, profile_interactions = read_user_state(page)
            notify_profile()
            nickname = (profile_basic.get('nickname') or '').strip()
            if not nickname:
                for note in detail_notes:
                    nickname = author_of(note)
                    if nickname:
                        break
            if not nickname:
                try:
                    nickname = page.title().split(' - ')[0].strip()
                except Exception:
                    nickname = ''
        finally:
            try:
                context.close()
            except Exception:
                pass

    log('抓取结束：{}（{} 条，取到详情 {} 条）'.format(
        stop_reason, len(detail_notes), detail_stats['filled']))
    if detail_stats['known']:
        log('已下载跳过：{} 条（未打开详情页）'.format(detail_stats['known']))
    if detail_stats['skipped']:
        log('详情未取到：丢弃 {} 条（无 xsec_token 或详情打不开）'.format(
            detail_stats['skipped']))
    emit({'stage': 'scrape_done', 'pages': page_index, 'count': len(detail_notes),
          'message': '抓取结束：{}，共 {} 条'.format(stop_reason, len(detail_notes))})

    return {
        'user_id': user_id,
        'user_url': user_url,
        'nickname': nickname,
        'follower_count': fans_count(profile_interactions),
        'pages': pages,
        'notes': detail_notes,
        'has_more': state.get('has_more'),
        'restricted': restricted,
        'cancelled': stopped,
        'details': detail_stats,
        'since_ts': since_ts,
        'fetch_time': time.strftime('%Y-%m-%d %H:%M:%S'),
    }


def fetch_following(options=None, on_progress=None, should_stop=None, verbose=False):
    """
    抓取「当前登录账号」的关注列表

    小红书没有独立的关注页：先取到本人 user_id 打开自己的主页，再点「关注 N」
    弹出用户列表，滚动弹窗触发翻页。与抓笔记一样不手写签名：监听业务接口，
    按「用户数组」结构判定（请求路径随版本变化，不写死），接口始终没响应时
    退化为扫描弹窗里的主页链接。

    Returns:
        dict: owner / users / pages / total / cancelled
              users 每项为 {'name': 昵称, 'url': 主页链接, 'uid': user_id}
    """
    from playwright.sync_api import sync_playwright

    options = options or {}
    profile_dir = options.get('profile_dir') or config.platform_profile_dir('xiaohongshu')
    headless = bool(options.get('headless', True))
    max_scroll = max(1, int(options.get('following_max_scroll') or 200))
    limit = max(0, int(options.get('following_limit') or 0))
    interval = max(0.0, float(options.get('following_interval') or 1.0))
    idle_rounds = max(1, int(options.get('idle_rounds') or 8))
    timeout_ms = max(5000, int(options.get('timeout_ms') or 30000))
    channel = options.get('browser_channel')
    proxy = options.get('proxy')
    wait_login = max(0, int(options.get('wait_login') or 0))
    page_cap = max(2.0, float(options.get('page_load_timeout') or 30))

    users = []
    seen = set()
    pending = []
    owner = ''
    me_id = ''
    page_index = 0
    has_more = 1
    expected = 0
    stopped = False
    api_seen = []          # 诊断用：本次任务见过的接口路径（去重、限量）
    follow_hits = 0        # 诊断用：命中「关注」语义接口的次数
    inflight = {'count': 0}   # 关注列表接口在途请求数：加载中不算「无新增」

    def log(text):
        if verbose:
            print('  ' + text)

    def emit(event):
        if on_progress:
            try:
                on_progress(event)
            except Exception:
                pass

    def cancelled():
        return bool(should_stop and should_stop())

    def merge_users(items):
        """入库一批用户；返回新增人数（跳过自己）"""
        added = 0
        for user in _users_of(items):
            if user['uid'] == me_id or user['uid'] in seen:
                continue
            seen.add(user['uid'])
            users.append(user)
            added += 1
        return added

    def on_response(response):
        nonlocal follow_hits
        url = response.url or ''
        # 诊断用：记录所有业务接口路径（去掉域名与查询串），便于发现真正的关注列表接口
        if '/api/' in url:
            bare = url.split('?', 1)[0].split('://', 1)[-1]
            path = bare[bare.find('/'):] if '/' in bare else bare
            if len(api_seen) < 80 and path not in api_seen:
                api_seen.append(path)
        if FOLLOWING_HINT in url:
            follow_hits += 1
        if response.status == 200 and API_MARK in url:
            # 结构判定放在 drain：接口路径随版本变化，不写死
            pending.append(response)

    def on_request(request):
        """关注列表接口的请求进入在途状态；加载中不算「没有更多」"""
        if FOLLOWING_HINT in (request.url or ''):
            inflight['count'] += 1

    def on_request_done(request):
        if FOLLOWING_HINT in (request.url or '') and inflight['count'] > 0:
            inflight['count'] -= 1

    def drain():
        """把已捕获的接口响应解析入队；不是用户数组的响应直接忽略"""
        nonlocal page_index, has_more
        while pending:
            response = pending.pop(0)
            url = response.url or ''
            payload = browser.response_json(response)
            if not isinstance(payload, dict):
                continue
            if payload.get('success') is False:
                if FOLLOWING_HINT in url:
                    raise RuntimeError(
                        '关注列表接口返回失败（code={}）：{}；可能是登录态失效、'
                        '关注列表被隐藏或被风控'.format(
                            payload.get('code'), payload.get('msg') or '未知原因'))
                continue

            items = _user_items(payload)
            if not items:
                continue

            added = merge_users(items)
            data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
            value = data.get('has_more')
            if value is not None:
                has_more = value

            page_index += 1
            message = '第 {} 页：本页 {} 人，累计 {} 人'.format(
                page_index, added, len(users))
            log(message)
            emit({'stage': 'following', 'pages': page_index,
                  'count': len(users), 'message': message})

    def page_snapshot():
        """点击前页面里已有的主页链接，用于过滤全页扫描带进来的旧链接"""
        try:
            values = page.evaluate(SNAPSHOT_JS) or []
        except Exception:
            return set()
        return set(value for value in values if value)

    def merge_dom(baseline=None):
        """从弹窗里兜底收人；返回新增人数

        全页扫描不可信（导航、推荐位也会带主页链接），因此弹窗与容器内直接采信，
        全页结果必须相对点击前的快照是新增的才收。
        """
        try:
            result = page.evaluate(DOM_FOLLOWING_JS) or {}
        except Exception:
            return 0
        scope = result.get('scope') or 'page'
        items = result.get('items') or []
        if scope == 'page':
            if not baseline:
                return 0
            items = [item for item in items
                     if ((item or {}).get('user_id') or '') not in baseline]

        added = merge_users(items)
        if added:
            label = {'container': '关注列表容器', 'dialog': '关注弹窗',
                     'page': '关注页新增链接'}.get(scope, scope)
            first = users[-added]
            message = '从{}补充 {} 人，累计 {} 人（首个：{}）'.format(
                label, added, len(users), first['name'] or first['uid'])
            log(message)
            emit({'stage': 'following', 'pages': page_index,
                  'count': len(users), 'message': message})
        return added

    def page_stats():
        """页面现场信息：用于判断「弹窗没打开」还是「接口换了」"""
        try:
            return page.evaluate(PAGE_STATS_JS) or {}
        except Exception:
            return {}

    def following_entries():
        """「关注 N」入口的候选：坐标、链接与结构都带回来，供逐个尝试"""
        try:
            raw = page.evaluate(ACTIVATE_FOLLOWING_JS)
        except Exception:
            return []
        try:
            data = json.loads(raw or '[]')
        except ValueError:
            return []
        return [item for item in data if isinstance(item, dict)]

    def wait_for_list(seconds=3.0):
        """点完等数据或弹窗：拿到用户、或弹出带列表的弹窗即算成功"""
        waited = 0
        limit_ms = int(max(1.0, seconds) * 1000)
        while waited < limit_ms:
            page.wait_for_timeout(500)
            waited += 500
            drain()
            if users:
                return True
            stats = page_stats()
            # 只要弹窗里有至少两条主页链接，说明列表已渲染出来
            if stats.get('dialog') and stats.get('anchors', 0) >= 2:
                return True
        return False

    def click_entry(entry):
        """点一个候选：有链接先直接跳转，再真实鼠标点击，最后按文本 JS 点击

        小红书监听的是真实指针事件，单纯 el.click() 常常打不开列表，
        所以鼠标点击（含 mousedown / mouseup）放在 JS 点击之前。
        """
        href = (entry.get('href') or '').strip()
        if href and 'javascript' not in href:
            try:
                page.goto(href, wait_until='domcontentloaded', timeout=timeout_ms)
                if wait_for_list(4):
                    return True
                page.goto(PROFILE_URL.format(uid=me_id),
                          wait_until='domcontentloaded', timeout=timeout_ms)
            except Exception:
                pass

        try:
            x = float(entry.get('x') or 0)
            y = float(entry.get('y') or 0)
            page.mouse.move(x, y)
            page.wait_for_timeout(150)
            page.mouse.click(x, y)
            if wait_for_list(3):
                return True
        except Exception:
            pass

        try:
            page.evaluate(CLICK_TARGET_JS, entry.get('text') or '')
            if wait_for_list(3):
                return True
        except Exception:
            pass
        return False

    def try_list_routes():
        """部分版本用路由而不是弹窗：直接打开关注列表页试试；返回命中的后缀"""
        for suffix in ('?tab=follow', '?showTab=following', '/following'):
            if cancelled() or users:
                return ''
            try:
                page.goto(PROFILE_URL.format(uid=me_id) + suffix,
                          wait_until='domcontentloaded', timeout=timeout_ms)
            except Exception:
                continue
            if wait_for_list(4):
                return suffix
        return ''

    stop_reason = 'max_scroll'
    emit({'stage': 'following', 'pages': 0, 'count': 0, 'message': '正在启动浏览器…'})

    with sync_playwright() as playwright:
        context = browser.launch_context(
            playwright, profile_dir, headless,
            channel=channel, proxy=proxy)
        try:
            # 已禁用 context.new_page()：兜底也只走后台创建，不激活窗口
            page = (context.pages[0] if context.pages
                    else browser.new_background_page(context))
            if page is None:
                raise RuntimeError('无法创建后台标签页：浏览器上下文无可用页面')
            page.on('response', on_response)
            page.on('request', on_request)
            page.on('requestfinished', on_request_done)
            page.on('requestfailed', on_request_done)
            page.goto(EXPLORE_URL, wait_until='domcontentloaded', timeout=timeout_ms)

            # 关注列表只有登录后才可见：先确保登录，再去自己的主页。
            # 匿名态也带 web_session，必须用页面状态再次确认，否则会把游客
            # 当已登录，反复 reload / 跳主页 / 点「关注」却永远拿不到列表。
            logged, _modal = login_state(page)
            if not logged:
                emit({'stage': 'following', 'pages': 0, 'count': 0,
                      'message': '未登录，等待扫码…'})
                logged = wait_for_xhs_login(
                    page, wait_login, should_stop=should_stop,
                    on_progress=on_progress, verbose=verbose)
                if logged:
                    # 登录成功后才会有当前用户信息，重新加载一次页面状态
                    page.reload(wait_until='domcontentloaded')
            if not logged:
                raise RuntimeError(
                    '未登录小红书：请在浏览器窗口里扫码登录后再试'
                    '（headless 需为 false，登录态保存在 {}）'.format(profile_dir))

            # 本人账号：页面状态下发，稍等再读一次取更全
            me = read_me(page)
            waited = 0
            while not me.get('id') and waited < 6000 and not cancelled():
                page.wait_for_timeout(1000)
                waited += 1000
                me = read_me(page)
            me_id = (me.get('id') or '').strip()
            owner = (me.get('name') or '').strip()
            if not me_id:
                links = read_me_links(page)
                me_id = links[0] if links else ''
            if not me_id:
                raise RuntimeError(
                    '无法确定当前登录账号：小红书未登录或页面没加载完，'
                    '请在浏览器窗口里确认已登录后重试')

            page.goto(PROFILE_URL.format(uid=me_id), wait_until='domcontentloaded',
                      timeout=timeout_ms)
            basic, interactions = read_user_state(page)
            waited = 0
            while not basic.get('nickname') and waited < 6000 and not cancelled():
                page.wait_for_timeout(500)
                waited += 500
                basic, interactions = read_user_state(page)
            if not owner:
                owner = (basic.get('nickname') or '').strip()
            expected = follows_count(interactions) or 0
            emit({'stage': 'following', 'pages': 0, 'count': 0,
                  'message': '已打开{}的主页，正在点开「关注」列表…'.format(
                      owner or '本人')})

            # 点击前的链接快照：之后全页扫描只收新增的
            baseline = page_snapshot()
            # 丢掉点开之前的响应（explore / 主页笔记列表），只看点开后的接口
            del pending[:]

            entries = following_entries()
            for entry in entries[:3]:
                digits = (entry.get('digits') or '').strip()
                if digits:
                    expected = _count_value(digits) or expected
            if entries:
                emit({'stage': 'following', 'pages': 0, 'count': 0,
                      'message': '「关注」入口候选 {} 个：{}'.format(
                          len(entries),
                          '；'.join('{}「{}」'.format(
                              (item.get('tag') or '?'),
                              (item.get('text') or '')[:16])
                              for item in entries[:3]))})
            else:
                emit({'stage': 'following', 'pages': 0, 'count': 0,
                      'message': '页面上没找到「关注」入口，先试关注列表路由…'})

            clicked = None
            for entry in entries[:3]:
                if cancelled() or users:
                    break
                if click_entry(entry):
                    clicked = entry
                    break
            if clicked is not None:
                emit({'stage': 'following', 'pages': 0, 'count': 0,
                      'message': '已点开「{}」，开始收集…'.format(
                          clicked.get('text') or '关注')})
            elif not users:
                suffix = try_list_routes()
                if suffix:
                    emit({'stage': 'following', 'pages': 0, 'count': 0,
                          'message': '关注列表页可用（{}），开始收集…'.format(suffix)})

            # 等首屏：接口与弹窗渲染两路，谁先到用谁
            waited = 0
            while not users and waited < 15000:
                if cancelled():
                    stop_reason = '用户取消'
                    stopped = True
                    break
                page.wait_for_timeout(1000)
                waited += 1000
                drain()
                if waited % 3000 == 0:
                    merge_dom(baseline)
                if waited % 5000 == 0:
                    stats = page_stats()
                    emit({'stage': 'following', 'pages': page_index,
                          'count': len(users),
                          'message': '等待关注列表…（{} 秒，命中接口 {} 次，'
                                     '页面主页链接 {} 个）'.format(
                                         waited // 1000, follow_hits,
                                         stats.get('anchors', 0))})

            if not users and not stopped:
                stats = page_stats()
                emit({'stage': 'following', 'pages': 0, 'count': 0,
                      'message': '页面自检：url={} | 标题={} | 主页链接 {} 个 | 弹窗={}'.format(
                          stats.get('url', ''), stats.get('title', ''),
                          stats.get('anchors', 0),
                          '有' if stats.get('dialog') else '无')})
                # 入口结构打一行，便于判断「点错了节点」还是「入口本身不可点」
                for item in entries[:2]:
                    emit({'stage': 'following', 'pages': 0, 'count': 0,
                          'message': '入口结构：{}'.format(
                              (item.get('html') or '')[:160])})
                if api_seen:
                    emit({'stage': 'following', 'pages': 0, 'count': 0,
                          'message': '已捕获接口：{}'.format('、'.join(api_seen[:20]))})
                if not expected:
                    # 关注数为 0：多半真的没关注任何人，交给编排层提示
                    return {'owner': owner, 'users': [], 'pages': 0, 'total': 0,
                            'cancelled': False}
                raise RuntimeError(
                    '未拿到关注列表：可能该账号在隐私设置里隐藏了关注列表，'
                    '或「关注」入口打不开（小红书改版）。已捕获的接口见日志；'
                    '可先在浏览器里手动点开确认后重试')

            if users:
                last_total = len(users)
                idle = 0
                for _index in range(max_scroll):
                    if cancelled():
                        stop_reason = '用户取消'
                        stopped = True
                        break
                    if limit and len(users) >= limit:
                        stop_reason = '达到人数上限'
                        break
                    if has_more in (0, False):
                        stop_reason = 'has_more=0'
                        break
                    browser.scroll_step(page, FOLLOWING_SELECTORS)
                    page.wait_for_timeout(int(max(0.2, interval) * 1000))
                    drain()
                    # 接口还在飞：这是在加载，不是「没有更多」；等它回来再判断
                    waited = 0
                    while inflight['count'] > 0 and waited < page_cap * 1000:
                        page.wait_for_timeout(500)
                        waited += 500
                        drain()
                        if len(users) > last_total:
                            break
                    if len(users) > last_total:
                        last_total = len(users)
                        idle = 0
                        continue
                    idle += 1
                    # 接口连续几次没有增量时，试一次弹窗兜底
                    if idle >= 2:
                        merge_dom(baseline)
                        if len(users) > last_total:
                            last_total = len(users)
                            idle = 0
                            continue
                    if idle >= idle_rounds:
                        stop_reason = '连续 {} 次无新增'.format(idle)
                        break
                else:
                    stop_reason = '达到 following_max_scroll 上限'

            if not owner:
                try:
                    owner = page.title().split(' - ')[0].strip()
                except Exception:
                    owner = ''
        finally:
            try:
                context.close()
            except Exception:
                pass

    if limit and len(users) > limit:
        users = users[:limit]

    names = [user['name'] or user['uid'] for user in users[:5]]
    detail = '（前几位：{}）'.format('、'.join(names)) if names else ''
    log('关注列表抓取结束：{}（{} 人）'.format(stop_reason, len(users)))
    emit({'stage': 'following', 'pages': page_index, 'count': len(users),
          'message': '抓取结束：{}，共 {} 人{}'.format(stop_reason, len(users), detail)})
    # 页面上的关注数可作粗校验：不等就提示，避免把推荐位当成关注列表
    if expected and users and expected != len(users):
        emit({'stage': 'following', 'pages': page_index, 'count': len(users),
              'message': '注意：页面显示关注 {} 人，实际收集 {} 人，可能有遗漏'.format(
                  expected, len(users))})

    return {
        'owner': owner,
        'users': [{'name': user['name'] or user['uid'],
                   'url': PROFILE_URL.format(uid=user['uid']),
                   'uid': user['uid']}
                  for user in users],
        'pages': page_index,
        'total': len(users),
        'cancelled': stopped,
    }
