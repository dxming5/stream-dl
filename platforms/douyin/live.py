# -*- coding: utf-8 -*-
"""抖音直播：从博主主页进入直播间并提取直播流地址与主播信息

不手工构造签名参数，全部交给真实浏览器：优先打开博主主页
（`https://www.douyin.com/user/<sec_uid>`），从用户资料接口取昵称 / 粉丝数，
再沿主页上的直播入口进入直播间，监听 `/webcast/room/...` 接口响应与页面
发出的 flv / m3u8 请求拿拉流地址后立即关闭浏览器；
真正的录制由 core.live 启动 ffmpeg 完成。

主播身份以输入的 sec_uid 与主页资料为准，直播间响应只用来取流地址、
房间号和标题：直播接口的 data.user 可能是当前登录账号，直接采信会把
博主名和 uid 写成无效数据（录到别人的目录里）。
"""

import json
import re
import time

from core import browser
from platforms.douyin import scraper as douyin_scraper

LIVE_HOME = 'https://live.douyin.com/'
USER_HOME = 'https://www.douyin.com/user/'

# 登录态判定复用作品抓取里的 Cookie 名与登录弹窗选择器
LOGIN_COOKIE_NAMES = douyin_scraper.LOGIN_COOKIE_NAMES
LOGIN_MODAL_SELECTOR = douyin_scraper.LOGIN_MODAL_SELECTOR
USER_PROFILE_MARK = douyin_scraper.USER_PROFILE_MARK

# 清晰度优先级：origin 最高，依次回落
QUALITY_ORDER = ('origin', 'uhd', 'fhd', 'hd', 'sd', 'md', 'ld')
PULL_QUALITY_ORDER = ('FULL_HD1', 'HD1', 'SD1', 'SD2', 'SD3', 'SD4')

ROOM_RESPONSE_MARKS = ('/webcast/room/', '/room/web/enter', 'live.douyin.com/webcast/')

# 主页上的直播入口：开播时头像会被包进指向 live.douyin.com 的链接；
# 另一些版本只有「直播中」字样，打上标记后由主流程点击
LIVE_ENTRY_JS = r"""
() => {
  const out = {url: '', text: ''};
  for (const node of document.querySelectorAll('a[href]')) {
    const href = node.getAttribute('href') || '';
    if (/live\.douyin\.com|\/root\/live\//i.test(href) && /\d/.test(href)) {
      out.url = href;
      break;
    }
  }
  if (!out.url) {
    const nodes = Array.from(document.querySelectorAll('a, div, span, button, p'));
    const hit = nodes.find((node) => {
      const text = (node.innerText || '').trim();
      if (!text || text.length > 12 || !/直播中|正在直播|进入直播/.test(text)) return false;
      const rect = node.getBoundingClientRect();
      return rect.width && rect.height;
    });
    if (hit) {
      out.text = (hit.innerText || '').trim();
      hit.setAttribute('data-stream-dl-live', '1');
    }
  }
  return out;
}
"""

CLICK_LIVE_JS = r"""() => {
  const node = document.querySelector('[data-stream-dl-live="1"]');
  if (node) node.click();
}"""

LIVE_URL_RE = re.compile(r'(?:https?:)?//live\.douyin\.com/(\d{3,20})')
# 主播未开播时，直播入口会指向 /0（如 live.douyin.com/0 或 /<rid>/0）
OFFLINE_LIVE_RE = re.compile(
    r'(?:https?:)?//live\.douyin\.com/(?:\d{3,20}/)?0(?:[/?#]|$)', re.I)
# 首屏 RSC 数据里的 web_rid 常被转义成 \"web_rid\":\"123\"，两种形式都兼容
WEB_RID_RE = re.compile(r'\\?"web_rid\\?"\s*:\s*\\?"(\d{3,20})\\?"')
ROOT_LIVE_RE = re.compile(r'/root/live/(\d{3,20})')
NICKNAME_RE = re.compile(
    r'\\?"nickname\\?"\s*:\s*\\?"((?:[^"\\]|\\(?!")){1,128})\\?"')

# 屏蔽浏览器的 HEVC 能力检测：否则有头模式下页面会请求 H.265 的 FLV 流，
# 而内置 ffmpeg 无法解析 FLV 里的 H.265（Video codec (c) is not implemented），
# 强制页面改拉 H.264 流
NO_HEVC_SCRIPT = r"""
(() => {
  try {
    const orig = MediaSource.isTypeSupported.bind(MediaSource);
    MediaSource.isTypeSupported = (t) =>
      /hevc|hvc1|hev1|h265/i.test(String(t)) ? false : orig(t);
  } catch (e) {}
  try {
    const orig = HTMLMediaElement.prototype.canPlayType;
    HTMLMediaElement.prototype.canPlayType = function (t) {
      return /hevc|hvc1|hev1|h265/i.test(String(t)) ? '' : orig.call(this, t);
    };
  } catch (e) {}
  try {
    if (navigator.mediaCapabilities && navigator.mediaCapabilities.decodingInfo) {
      const orig = navigator.mediaCapabilities.decodingInfo.bind(navigator.mediaCapabilities);
      navigator.mediaCapabilities.decodingInfo = (cfg) => {
        const codec = (cfg && cfg.video && cfg.video.codec) || '';
        if (/hevc|hvc1|hev1|h265/i.test(codec)) {
          return Promise.resolve({supported: false, smooth: false, powerEfficient: false});
        }
        return orig(cfg);
      };
    }
  } catch (e) {}
})();
"""


def _is_hevc_url(url):
    low = (url or '').lower()
    return 'biz_vcodec=h265' in low or 'bytevc1' in low or 'h265' in low


SCRIPT_PUSH_RE = re.compile(r'push\(\[\d+,"((?:[^"\\]|\\.)*)"\]\)', re.S)


def _html_stream_urls(html):
    """从首屏 HTML 内嵌的 RSC 数据里提取直播流地址

    页面首屏会把接口数据序列化进 <script>，其中 stream_url 包含
    flv_pull_url 各清晰度（FULL_HD1 等），比页面实际播放请求的低清流更全。
    """
    urls = []
    for script in re.findall(r'<script[^>]*>(.*?)</script>', html or '', re.S):
        if 'flv_pull_url' not in script and 'live_core_sdk_data' not in script:
            continue
        for match in SCRIPT_PUSH_RE.finditer(script):
            try:
                text = json.loads('"' + match.group(1) + '"')
            except ValueError:
                continue
            for marker in re.finditer(r'"stream_url"\s*:\s*\{', text):
                start = marker.end() - 1
                depth = 0
                in_str = False
                escaped = False
                end = -1
                for index in range(start, len(text)):
                    ch = text[index]
                    if in_str:
                        if escaped:
                            escaped = False
                        elif ch == '\\':
                            escaped = True
                        elif ch == '"':
                            in_str = False
                    elif ch == '"':
                        in_str = True
                    elif ch == '{':
                        depth += 1
                    elif ch == '}':
                        depth -= 1
                        if depth == 0:
                            end = index + 1
                            break
                if end < 0:
                    continue
                try:
                    stream_obj = json.loads(text[start:end])
                except ValueError:
                    continue
                for url in _extract_stream_urls(stream_obj):
                    if url not in urls:
                        urls.append(url)
    return urls


def _profile_nickname_in_text(text, sec_uid):
    """在含目标 sec_uid 的 JSON 对象里取 nickname，避免取到别人的昵称"""
    if not sec_uid:
        return ''
    mark = re.compile(r'\\?"sec_uid\\?"\s*:\s*\\?"'
                      + re.escape(sec_uid) + r'\\?"')
    for hit in mark.finditer(text or ''):
        start = text.rfind('{', max(0, hit.start() - 4000), hit.start())
        if start < 0:
            continue
        depth = 0
        in_str = False
        escaped = False
        end = -1
        for index in range(start, min(len(text), hit.start() + 12000)):
            ch = text[index]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end < 0:
            continue
        match = NICKNAME_RE.search(text[start:end])
        if not match:
            continue
        try:
            nickname = json.loads('"' + match.group(1) + '"').strip()
            if '\\u' in nickname:  # RSC 里的双重转义
                nickname = json.loads('"' + nickname + '"').strip()
        except ValueError:
            continue
        if nickname and len(nickname) <= 64 and '<' not in nickname:
            return nickname
    return ''


def _html_profile_nickname(html, sec_uid):
    """主页首屏 RSC 数据里与目标 sec_uid 同属一个对象的昵称"""
    text = html or ''
    fragments = []
    normalized = text.replace('\\"', '"')
    fragments.append(normalized)
    if normalized != text:
        fragments.append(text)
    for script in re.findall(r'<script[^>]*>(.*?)</script>', text, re.S):
        for match in SCRIPT_PUSH_RE.finditer(script):
            try:
                decoded = json.loads('"' + match.group(1) + '"')
            except ValueError:
                continue
            plain = decoded.replace('\\"', '"')
            fragments.append(plain)
            if plain != decoded:
                fragments.append(decoded)
    for fragment in fragments:
        name = _profile_nickname_in_text(fragment, sec_uid)
        if name:
            return name
    return ''


def _html_live_rids(html):
    """从主页首屏 HTML 里找直播间号（RSC 数据的 web_rid 或直播链接）"""
    found = []
    for pattern in (LIVE_URL_RE, WEB_RID_RE, ROOT_LIVE_RE):
        for match in pattern.finditer(html or ''):
            rid = match.group(1)
            if rid not in found:
                found.append(rid)
    return found


def _is_offline_live_url(url):
    """直播间地址以 /0 结尾时表示主播当前未开播"""
    return bool(OFFLINE_LIVE_RE.search((url or '').strip()))


def _normalize_live_url(url):
    """主页入口链接 → 直播间地址；不是直播间链接时返回空串"""
    value = (url or '').strip()
    if value.startswith('//'):
        value = 'https:' + value
    for pattern in (LIVE_URL_RE, ROOT_LIVE_RE):
        match = pattern.search(value)
        if match:
            return LIVE_HOME + match.group(1)
    return ''


def parse_live_target(raw):
    """解析博主主页链接

    只接受主页链接（或主页上的 sec_uid）：主播昵称与 uid 必须来自主页资料，
    直播间链接 / 房间号不再支持，避免写入无效博主数据。

    Returns:
        dict: {'kind', 'sec_uid', 'web_rid', 'room_id', 'url', 'raw'}
    """
    text = (raw or '').replace('\ufeff', '').replace('\u200b', '')
    text = text.strip().strip('"').strip("'")
    if not text:
        raise ValueError('请填写博主主页链接')

    # 粘贴内容里可能带分享文案：提取其中的链接
    found = re.search(r'https?://[^\s]+', text)
    if found:
        text = found.group(0).rstrip('.,;，。；')
    elif 'douyin.com' in text.lower() and '://' not in text:
        text = 'https://' + text

    sec_uid = ''
    try:
        sec_uid = douyin_scraper.parse_sec_user_id(text)
    except ValueError:
        pass
    if sec_uid and sec_uid != 'self' \
            and re.match(r'^[A-Za-z0-9_-]{1,128}$', sec_uid):
        url = USER_HOME + sec_uid
        return {'kind': 'user', 'sec_uid': sec_uid, 'web_rid': '',
                'room_id': '', 'url': url, 'raw': raw}
    raise ValueError('请粘贴博主主页链接 https://www.douyin.com/user/<sec_uid>')


def _has_media_hint(url):
    low = (url or '').lower()
    return '.flv' in low or '.m3u8' in low


def _extract_stream_urls(stream_url):
    """从 room.stream_url 里按清晰度优先级提取拉流地址"""
    urls = []

    def add(value):
        if not isinstance(value, str):
            return
        text = value.strip()
        if text.startswith('http') and _has_media_hint(text) and text not in urls:
            urls.append(text)

    def collect(node):
        if isinstance(node, str):
            add(node)
        elif isinstance(node, dict):
            for value in node.values():
                collect(value)
        elif isinstance(node, list):
            for value in node:
                collect(value)

    def add_map(mapping):
        if isinstance(mapping, dict):
            ordered = [key for key in PULL_QUALITY_ORDER if key in mapping]
            ordered += [key for key in mapping if key not in PULL_QUALITY_ORDER]
            for key in ordered:
                add(mapping[key])
        else:
            add(mapping)

    if not isinstance(stream_url, dict):
        return urls

    # 1. live_core_sdk_data.pull_data.stream_data（JSON 字符串或 dict）
    core = stream_url.get('live_core_sdk_data')
    if isinstance(core, dict):
        pull = core.get('pull_data')
        sdata = pull.get('stream_data') if isinstance(pull, dict) else None
        if isinstance(sdata, str):
            try:
                sdata = json.loads(sdata)
            except ValueError:
                sdata = None
        if isinstance(sdata, dict):
            data = sdata.get('data') if isinstance(sdata.get('data'), dict) else sdata
            ordered = [key for key in QUALITY_ORDER if key in data]
            ordered += [key for key in data if key not in QUALITY_ORDER]
            for key in ordered:
                node = data.get(key)
                if isinstance(node, dict):
                    main = node.get('main') if isinstance(node.get('main'), dict) else {}
                    for stream_key in ('flv', 'hls', 'lls'):
                        add(main.get(stream_key))
                    collect(node)
                else:
                    add(node)
            collect(sdata)

    # 2. flv_pull_url / hls_pull_url_map / hls_pull_url
    add_map(stream_url.get('flv_pull_url'))
    add_map(stream_url.get('hls_pull_url_map'))
    add(stream_url.get('hls_pull_url'))

    # 3. 兜底：递归搜索所有 flv / m3u8 地址
    collect(stream_url)
    return urls


def fetch_live_stream(target, options=None, on_progress=None, should_stop=None,
                      verbose=False):
    """打开博主主页 → 进入直播间，取直播流地址与主播信息

    Args:
        target: parse_live_target 的结果
        options: 平台参数（profile_dir / headless / live_wait_seconds / timeout_ms /
                 browser_channel / proxy / page_load_timeout）
        on_progress: 进度事件回调（stage=live）
        should_stop: 取消检查函数
        verbose: 是否打印到控制台

    Returns:
        dict: stream_url / nickname / user_id / user_url / fans /
              room_id / web_rid / title / headers

    Raises:
        RuntimeError: 未登录/未开播/超时等取不到流地址的情况
    """
    from playwright.sync_api import sync_playwright

    options = options or {}
    profile_dir = options.get('profile_dir') or ''
    headless = bool(options.get('headless', True))
    live_wait = max(5, int(options.get('live_wait_seconds') or 30))
    timeout_ms = max(5000, int(options.get('timeout_ms') or 30000))
    channel = options.get('browser_channel') or None
    proxy = options.get('proxy') or None

    state = {
        'api_streams': [],
        'req_streams': [],
        'hevc_streams': [],
        'room_id': '',
        'title': '',
        'web_rid': '',
        # 主页资料：昵称 / 粉丝数 / sec_uid，主播身份只认这里
        'profile': {'nickname': '', 'fans': 0,
                    'sec_uid': target.get('sec_uid') or ''},
        # 直播间响应里明确属于 room.owner 的 sec_uid，用来核对没进错直播间
        'owner_marks': [],
        'live_rids': [],
        'page': None,
        # 主页阶段不看流地址：推荐位/侧栏可能带别人的直播流
        'in_live': False,
    }

    def emit(message):
        if verbose:
            print('  ' + message)
        if on_progress:
            try:
                on_progress({'stage': 'live', 'message': message})
            except Exception:
                pass

    def cancelled():
        return bool(should_stop and should_stop())

    def add_stream(stream, from_api=False):
        if not state['in_live']:
            return
        if not _has_media_hint(stream):
            return
        if _is_hevc_url(stream):
            if stream not in state['hevc_streams']:
                state['hevc_streams'].append(stream)
            return
        bucket = state['api_streams'] if from_api else state['req_streams']
        if stream not in bucket:
            bucket.append(stream)

    def best_stream():
        if state['api_streams']:
            return state['api_streams'][0]
        if state['req_streams']:
            return state['req_streams'][0]
        return ''

    def remember_owner(owner):
        """只记录直播间确认的主播 sec_uid，用来核对没进错直播间"""
        if not isinstance(owner, dict):
            return
        mark = str(owner.get('sec_uid') or owner.get('sec_user_id') or '').strip()
        if mark and mark not in state['owner_marks']:
            state['owner_marks'].append(mark)

    def read_profile(payload):
        """用户资料接口：只接受 sec_uid 与目标一致的 user 对象"""
        if not isinstance(payload, dict):
            return
        user = payload.get('user')
        if not isinstance(user, dict):
            return
        mark = str(user.get('sec_uid') or user.get('sec_user_id') or '').strip()
        expected = state['profile']['sec_uid']
        if mark != expected:
            return              # /profile/self/ 或没带 sec_uid 的对象，不是目标博主
        nickname = str(user.get('nickname') or '').strip()
        if nickname and not state['profile']['nickname']:
            state['profile']['nickname'] = nickname
        if not state['profile']['fans']:
            stats = user.get('stats')
            for candidate in (user, stats if isinstance(stats, dict) else {}):
                try:
                    fans = max(0, int((candidate or {}).get('follower_count') or 0))
                except (TypeError, ValueError):
                    continue
                if fans:
                    state['profile']['fans'] = fans
                    break
        # 兜底直播入口：资料里偶尔直接带 web_rid / room_id
        for key in ('web_rid', 'room_id_str', 'room_id'):
            rid = str(user.get(key) or '').strip()
            if rid.isdigit() and rid not in state['live_rids']:
                state['live_rids'].append(rid)

    def remember_room(room):
        if not isinstance(room, dict):
            return
        remember_owner(room.get('owner'))
        room_id = room.get('id_str') or room.get('id') or room.get('room_id')
        if room_id and not state['room_id']:
            state['room_id'] = str(room_id)
        title = room.get('title')
        if title and not state['title']:
            state['title'] = str(title)
        stream_url = room.get('stream_url')
        if isinstance(stream_url, dict):
            for stream in _extract_stream_urls(stream_url):
                add_stream(stream, from_api=True)

    def harvest(payload):
        def walk(node):
            if isinstance(node, dict):
                if 'owner' in node and isinstance(node.get('owner'), dict):
                    remember_room(node)
                streams = node.get('stream_url')
                if isinstance(streams, dict):
                    for stream in _extract_stream_urls(streams):
                        add_stream(stream, from_api=True)
                    room_id = node.get('id_str') or node.get('id')
                    if room_id and not state['room_id']:
                        state['room_id'] = str(room_id)
                    title = node.get('title')
                    if title and not state['title']:
                        state['title'] = str(title)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(payload)
        # 不再读 data.user：直播接口里它可能是当前登录账号而非主播，
        # 主播资料只认 room.owner（主页模式甚至完全不采信直播间资料）

    def on_response(response):
        try:
            url = response.url or ''
            if USER_PROFILE_MARK in url:
                read_profile(browser.response_json(response))
                return
            if not any(mark in url for mark in ROOM_RESPONSE_MARKS):
                return
            payload = browser.response_json(response)
            if payload:
                harvest(payload)
        except Exception:
            pass

    def on_request(req):
        try:
            url = req.url or ''
            if _has_media_hint(url):
                add_stream(url, from_api=False)
        except Exception:
            pass

    emit('正在启动浏览器…')
    with sync_playwright() as playwright:
        context = browser.launch_context(
            playwright, profile_dir, headless,
            channel=channel, proxy=proxy)
        try:
            context.add_init_script(NO_HEVC_SCRIPT)
            page = (context.pages[0] if context.pages
                    else browser.new_background_page(context))
            if page is None:
                raise RuntimeError('无法创建后台标签页：浏览器上下文无可用页面')
            state['page'] = page

            watched = set()

            def watch(target_page):
                if id(target_page) in watched:
                    return
                watched.add(id(target_page))
                target_page.on('response', on_response)
                target_page.on('request', on_request)

            def current_url():
                try:
                    return state['page'].url or ''
                except Exception:
                    return ''

            def harvest_html():
                try:
                    html = state['page'].content()
                except Exception:
                    return
                # 昵称只认主页数据：直播间页面里可能有登录账号、推荐主播的昵称
                if USER_HOME in current_url() and not state['profile']['nickname']:
                    state['profile']['nickname'] = _html_profile_nickname(
                        html, state['profile']['sec_uid'])
                for url in _html_stream_urls(html):
                    add_stream(url, from_api=True)
                for rid in _html_live_rids(html):
                    if rid not in state['live_rids']:
                        state['live_rids'].append(rid)

            def check_login():
                try:
                    logged, _ = browser.login_state(
                        state['page'], LOGIN_COOKIE_NAMES, LOGIN_MODAL_SELECTOR)
                except Exception:
                    logged = True
                if not logged:
                    emit('检测到未登录：直播录制需要登录态，请在浏览器窗口完成登录')

            def wait_profile_nickname(total):
                """录制前必须拿到目标博主昵称：资料接口常晚于直播入口到达"""
                deadline = time.time() + total
                while not state['profile']['nickname'] and time.time() < deadline:
                    if cancelled():
                        raise RuntimeError('已取消')
                    harvest_html()
                    if state['profile']['nickname']:
                        break
                    try:
                        state['page'].wait_for_timeout(300)
                    except Exception:
                        break
                if not state['profile']['nickname']:
                    raise RuntimeError(
                        '未取到主播昵称：请确认主页链接正确且已登录，'
                        '已停止录制以免把录像登记到错误目录')

            def live_page_in_context():
                """点击头像可能另开标签页：找出已是直播间地址的页面"""
                for item in context.pages:
                    try:
                        url = item.url or ''
                    except Exception:
                        continue
                    if _normalize_live_url(url):
                        return item
                return None

            def offline_page_in_context():
                for item in context.pages:
                    try:
                        url = item.url or ''
                    except Exception:
                        continue
                    if _is_offline_live_url(url):
                        return item
                return None

            def remember_web_rid(url):
                match = LIVE_URL_RE.search(url or '')
                if match and not state['web_rid']:
                    state['web_rid'] = match.group(1)

            def enter_live(url):
                if _normalize_live_url(current_url()):
                    state['in_live'] = True
                    return
                # goto 期间就会陆续触发直播间响应，先放行流地址收集
                state['in_live'] = True
                try:
                    state['page'].goto(url, wait_until='domcontentloaded',
                                       timeout=timeout_ms)
                except Exception as exc:
                    raise RuntimeError('进入直播间失败：{}'.format(exc))

            def open_live_from_home(total):
                """在主页等直播入口：链接 / 首屏房间号 / 「直播中」点击"""
                started = time.time()
                deadline = started + total
                login_checked = False
                clicked = False
                last_log = started
                last_html_check = started - 1.5
                while time.time() < deadline:
                    if cancelled():
                        raise RuntimeError('已取消')
                    if _is_offline_live_url(current_url()) \
                            or offline_page_in_context() is not None:
                        raise RuntimeError('该博主当前未开播')
                    now = time.time()
                    if now - last_html_check >= 1.5:
                        last_html_check = now
                        harvest_html()
                    opened = live_page_in_context()
                    if opened is not None:
                        if _is_offline_live_url(opened.url or ''):
                            raise RuntimeError('该博主当前未开播')
                        wait_profile_nickname(total)
                        if opened is not state['page']:
                            watch(opened)
                            state['page'] = opened
                        state['in_live'] = True
                        remember_web_rid(current_url())
                        return
                    try:
                        entry = state['page'].evaluate(LIVE_ENTRY_JS) or {}
                    except Exception:
                        entry = {}
                    if _is_offline_live_url(entry.get('url')):
                        raise RuntimeError('该博主当前未开播')
                    live_url = _normalize_live_url(entry.get('url'))
                    if not live_url and state['live_rids']:
                        live_url = LIVE_HOME + state['live_rids'][0]
                    if live_url:
                        wait_profile_nickname(total)
                        enter_live(live_url)
                        remember_web_rid(live_url)
                        return
                    if entry.get('text') and not clicked:
                        clicked = True
                        try:
                            state['page'].evaluate(CLICK_LIVE_JS)
                        except Exception:
                            pass
                    if not login_checked and now - started >= 3:
                        login_checked = True
                        check_login()
                    if now - last_log >= 15:
                        last_log = now
                        emit('仍在查找直播入口…（已等待 {} 秒）'.format(
                            int(now - started)))
                    try:
                        state['page'].wait_for_timeout(500)
                    except Exception:
                        break
                raise RuntimeError(
                    '未在博主主页找到直播入口：请确认该博主正在开播、'
                    '主页链接正确且已登录')

            def wait_stream(total):
                opened_at = time.time()
                deadline = opened_at + total
                login_checked = False
                last_wait_log = opened_at
                last_html_check = opened_at
                while time.time() < deadline:
                    if cancelled():
                        raise RuntimeError('已取消')
                    if _is_offline_live_url(current_url()) \
                            or offline_page_in_context() is not None:
                        raise RuntimeError('该博主当前未开播')
                    if best_stream() or state['hevc_streams']:
                        break
                    try:
                        state['page'].wait_for_timeout(500)
                    except Exception:
                        break
                    if best_stream() or state['hevc_streams']:
                        break
                    now = time.time()
                    if now - last_html_check >= 1.5:
                        last_html_check = now
                        harvest_html()
                        if best_stream():
                            break
                    if not login_checked and now - opened_at >= 3:
                        login_checked = True
                        check_login()
                    if now - last_wait_log >= 15:
                        last_wait_log = now
                        emit('仍在等待直播流地址…（已等待 {} 秒）'.format(
                            int(now - opened_at)))

            watch(page)
            total = live_wait
            try:
                page.goto(target['url'], wait_until='domcontentloaded',
                          timeout=timeout_ms)
            except Exception as exc:
                raise RuntimeError('打开博主主页失败：{}'.format(exc))
            emit('已打开博主主页，正在查找直播入口…')
            open_live_from_home(total)
            emit('已进入直播间，等待直播流地址…')
            harvest_html()
            wait_stream(total)

            stream = best_stream()
            if not stream and state['hevc_streams']:
                raise RuntimeError(
                    '仅获取到 H.265 直播流，当前内置 ffmpeg 不支持解析 FLV 中的 '
                    'H.265；请重启程序后重试（页面登录态异常时可清除 '
                    '.pw_profile/douyin 后重新登录）')
            if not stream:
                raise RuntimeError(
                    '未获取到直播流地址：请确认直播间已开播、主页链接正确，且已登录')
            expected = state['profile']['sec_uid']
            if expected and state['owner_marks'] \
                    and expected not in state['owner_marks']:
                raise RuntimeError(
                    '直播入口指向了其他主播（主页 {} / 直播间 {}），'
                    '已停止以免录错博主目录'.format(expected,
                                                 state['owner_marks'][0]))

            # 不带 Cookie：抖音拉流地址自带签名，Cookie 非必需；浏览器里累积的
            # Cookie 很容易超过 ffmpeg 的 HTTP 请求头上限（overlong headers），
            # 还会把登录态暴露给 CDN
            headers = {'User-Agent': browser.USER_AGENT,
                       'Referer': LIVE_HOME}
        finally:
            try:
                context.close()
            except Exception:
                pass

    profile = state['profile']
    if not profile['nickname']:
        raise RuntimeError('未取到主播昵称：已停止录制以免把录像登记到错误目录')
    sec_uid = profile['sec_uid']
    web_rid = state['web_rid']
    room_id = state['room_id']
    return {
        'stream_url': stream,
        'nickname': profile['nickname'],
        'user_id': sec_uid,
        'user_url': USER_HOME + sec_uid,
        'fans': profile['fans'],
        'room_id': room_id,
        'web_rid': web_rid,
        'title': state['title'],
        'headers': headers,
    }
