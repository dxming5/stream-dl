# -*- coding: utf-8 -*-
"""抖音直播：解析直播间输入、打开页面并提取直播流地址与主播信息

不手工构造签名参数，全部交给真实浏览器：打开直播间后监听
`/webcast/room/...` 接口响应与页面发出的 flv / m3u8 请求，
拿到拉流地址、主播昵称与 uid 后立即关闭浏览器；
真正的录制由 core.live 启动 ffmpeg 完成。
"""

import json
import re
import time
from urllib.parse import parse_qs, urlparse

from core import browser
from platforms.douyin import scraper as douyin_scraper

LIVE_HOME = 'https://live.douyin.com/'

# 登录态判定复用作品抓取里的 Cookie 名与登录弹窗选择器
LOGIN_COOKIE_NAMES = douyin_scraper.LOGIN_COOKIE_NAMES
LOGIN_MODAL_SELECTOR = douyin_scraper.LOGIN_MODAL_SELECTOR

# 清晰度优先级：origin 最高，依次回落
QUALITY_ORDER = ('origin', 'uhd', 'fhd', 'hd', 'sd', 'md', 'ld')
PULL_QUALITY_ORDER = ('FULL_HD1', 'HD1', 'SD1', 'SD2', 'SD3', 'SD4')

ROOM_RESPONSE_MARKS = ('/webcast/room/', '/room/web/enter', 'live.douyin.com/webcast/')


def parse_live_target(raw):
    """解析直播间链接或房间号

    Returns:
        dict: {'kind', 'web_rid', 'room_id', 'url', 'raw'}
    """
    text = (raw or '').replace('\ufeff', '').replace('\u200b', '')
    text = text.strip().strip('"').strip("'")
    if not text:
        raise ValueError('请填写直播间链接或房间号')

    # 粘贴内容里可能带分享文案：提取其中的链接
    found = re.search(r'https?://[^\s]+', text)
    if found:
        text = found.group(0).rstrip('.,;，。；')
    elif 'douyin.com' in text.lower() and '://' not in text:
        text = 'https://' + text

    if re.match(r'^https?://', text, re.I):
        parsed = urlparse(text)
        host = (parsed.hostname or '').lower()
        query = parse_qs(parsed.query)
        segments = [part for part in parsed.path.split('/') if part]

        web_rid = ''
        room_id = ''
        if query.get('web_rid'):
            web_rid = (query['web_rid'][0] or '').strip()
        if query.get('room_id'):
            room_id = (query['room_id'][0] or '').strip()

        if host.endswith('live.douyin.com') and segments:
            # https://live.douyin.com/<web_rid>
            web_rid = segments[-1].strip() or web_rid
        elif 'douyin.com' in host:
            match = re.search(r'/(?:root/)?live/([^/?#]+)', parsed.path)
            if match and not web_rid and not room_id:
                web_rid = match.group(1).strip()

        if web_rid:
            return {'kind': 'web_rid', 'web_rid': web_rid, 'room_id': room_id,
                    'url': LIVE_HOME + web_rid, 'raw': raw}
        if room_id:
            return {'kind': 'room_id', 'web_rid': '', 'room_id': room_id,
                    'url': text, 'raw': raw}
        raise ValueError('无法从链接识别直播间，请使用 https://live.douyin.com/<房间号>')

    if not re.match(r'^[A-Za-z0-9_-]{1,64}$', text):
        raise ValueError('直播间房间号格式不正确：{}'.format(text[:60]))
    return {'kind': 'web_rid', 'web_rid': text, 'room_id': '',
            'url': LIVE_HOME + text, 'raw': raw}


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
    """打开直播间页面，取直播流地址与主播信息

    Args:
        target: parse_live_target 的结果
        options: 平台参数（profile_dir / headless / wait_login / timeout_ms /
                 browser_channel / proxy / page_load_timeout）
        on_progress: 进度事件回调（stage=live）
        should_stop: 取消检查函数
        verbose: 是否打印到控制台

    Returns:
        dict: stream_url / stream_kind / nickname / user_id / user_url / fans /
              room_id / web_rid / title / headers

    Raises:
        RuntimeError: 未登录/未开播/超时等取不到流地址的情况
    """
    from playwright.sync_api import sync_playwright

    options = options or {}
    profile_dir = options.get('profile_dir') or ''
    headless = bool(options.get('headless', True))
    wait_login = max(0, int(options.get('wait_login') or 0))
    timeout_ms = max(5000, int(options.get('timeout_ms') or 30000))
    page_timeout = max(5, int(options.get('page_load_timeout') or 30))
    channel = options.get('browser_channel') or None
    proxy = options.get('proxy') or None

    state = {
        'api_streams': [],
        'req_streams': [],
        'nickname': '',
        'sec_uid': '',
        'owner_uid': '',
        'fans': 0,
        'room_id': '',
        'title': '',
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
        if not _has_media_hint(stream):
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

    def remember_anchor(owner):
        if not isinstance(owner, dict):
            return
        nickname = owner.get('nickname') or owner.get('nick_name') or ''
        sec_uid = owner.get('sec_uid') or owner.get('sec_user_id') or ''
        uid = owner.get('id_str') or owner.get('id') or ''
        fans = owner.get('follower_count') or owner.get('fans_count') or 0
        if nickname and not state['nickname']:
            state['nickname'] = str(nickname).strip()
        if sec_uid and not state['sec_uid']:
            state['sec_uid'] = str(sec_uid).strip()
        if uid and not state['owner_uid']:
            state['owner_uid'] = str(uid).strip()
        if fans and not state['fans']:
            try:
                state['fans'] = max(0, int(fans))
            except (TypeError, ValueError):
                pass

    def remember_room(room):
        if not isinstance(room, dict):
            return
        remember_anchor(room.get('owner'))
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
        # 部分响应把主播资料单独放在 data.user 里
        if isinstance(payload, dict):
            data = payload.get('data')
            if isinstance(data, dict) and isinstance(data.get('user'), dict):
                remember_anchor(data['user'])

    def on_response(response):
        try:
            url = response.url or ''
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
            page = (context.pages[0] if context.pages
                    else browser.new_background_page(context))
            if page is None:
                raise RuntimeError('无法创建后台标签页：浏览器上下文无可用页面')
            page.on('response', on_response)
            page.on('request', on_request)
            try:
                page.goto(target['url'], wait_until='domcontentloaded',
                          timeout=timeout_ms)
            except Exception as exc:
                raise RuntimeError('打开直播间失败：{}'.format(exc))
            emit('已打开直播间，等待直播流地址…')

            opened_at = time.time()
            total = max(wait_login, page_timeout)
            deadline = opened_at + total
            login_checked = False
            last_wait_log = opened_at
            while time.time() < deadline:
                if cancelled():
                    raise RuntimeError('已取消')
                if best_stream():
                    break
                try:
                    page.wait_for_timeout(500)
                except Exception:
                    break
                if best_stream():
                    break
                now = time.time()
                if not login_checked and now - opened_at >= 3:
                    login_checked = True
                    try:
                        logged, modal = browser.login_state(
                            page, LOGIN_COOKIE_NAMES, LOGIN_MODAL_SELECTOR)
                    except Exception:
                        logged, modal = True, False
                    if not logged:
                        emit('检测到未登录：如需登录请在浏览器窗口完成'
                             '（最多等待 {} 秒）'.format(total))
                if now - last_wait_log >= 15:
                    last_wait_log = now
                    emit('仍在等待直播流地址…（已等待 {} 秒）'.format(
                        int(now - opened_at)))

            stream = best_stream()
            if not stream:
                raise RuntimeError(
                    '未获取到直播流地址：请确认直播间已开播、链接/房间号正确，且已登录')

            headers = {'User-Agent': browser.USER_AGENT,
                       'Referer': LIVE_HOME}
            try:
                cookies = page.context.cookies()
                cookie = '; '.join(
                    '{}={}'.format(item.get('name'), item.get('value'))
                    for item in cookies
                    if item.get('name') and item.get('value'))
                if cookie:
                    headers['Cookie'] = cookie
            except Exception:
                pass
        finally:
            try:
                context.close()
            except Exception:
                pass

    web_rid = target.get('web_rid') or ''
    room_id = state['room_id'] or target.get('room_id') or ''
    sec_uid = state['sec_uid']
    fallback_uid = 'live_' + (web_rid or room_id or 'room')
    return {
        'stream_url': stream,
        'stream_kind': 'hls' if '.m3u8' in stream.lower() else 'flv',
        'nickname': state['nickname'],
        'user_id': sec_uid or fallback_uid,
        'user_url': ('https://www.douyin.com/user/{}'.format(sec_uid)
                     if sec_uid else ''),
        'fans': state['fans'],
        'owner_uid': state['owner_uid'],
        'room_id': room_id,
        'web_rid': web_rid,
        'title': state['title'],
        'headers': headers,
    }
