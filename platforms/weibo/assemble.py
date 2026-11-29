# -*- coding: utf-8 -*-
"""
微博条目提取

把每页原始数据变成可下载条目，再把单篇变成下载任务：
    collect_page  本页微博里挑出可下载的（作者与目标博主不一致的直接丢弃）
    build_job     单篇算发布时间、取媒体地址，交给统一流水线逐篇串行下载

每篇（一条微博）按内容类型走两条链路，取址与命名各不相同：
    图片  mblog.pics[].large.url（缺失时回退 bmiddle / thumbnail / url）
          微博图床的无水印版恒为最长边 690，这里固定取原图以保住最高画质
    视频  page_info 里的一个清晰度地址，落成 video/{发布时间}.mp4
          视频角标是转码时烧录的，所有直链都带，无法去水印
类型由 classify 判定：先看视频（视频微博的 pics 只是一张封面）。
两类都没有的篇（纯文字、头条文章、转发别人内容）跳过并计数提示。

ID 记录按篇：一条微博一个 mblog_id，全部媒体成功才写入 downloaded_ids.txt，
任一失败则整篇不记录，下次整篇重下。
"""

from core import downloader, config, store
from core.utils import safe_name
from platforms.weibo import scraper

KEY = 'weibo'

ID_RECORD_LABEL = '微博作品'


def headers():
    """下载请求头：公共头 + 平台段里的 referer / accept"""
    values = dict(config.HEADER)
    options = config.platform_settings(KEY)
    if options.get('referer'):
        values['Referer'] = options['referer']
    if options.get('accept'):
        values['Accept'] = options['accept']
    return values


# ---------------- 类型判定与取址 ----------------

# page_info.type / object_type 等于这些值就是视频微博
VIDEO_PAGE_TYPES = ('video',)

# 同一条视频接口会给多个清晰度，只能挑一个下载。
# 前四个键名来自 page_info.urls，stream_url_hd / stream_url 来自 media_info；
# 高清排前面，标清退后面，取不到的键直接跳过
VIDEO_QUALITY_ORDER = ('mp4_1080p_mp4', 'mp4_720p_mp4', 'mp4_hd_mp4',
                       'mp4_hd_url', 'stream_url_hd',
                       'mp4_sd_url', 'mp4_ld_mp4', 'mp4_ld_url', 'stream_url')

# 播放列表不是媒体文件，落盘只会得到一份文本，直接排除
PLAYLIST_SUFFIXES = ('.m3u8', '.m3u')


def _pic_url(pic):
    """取一张图的最优地址：large > bmiddle > thumbnail > 顶层 url"""
    for key in ('large', 'bmiddle', 'thumbnail'):
        node = pic.get(key)
        if isinstance(node, dict) and node.get('url'):
            return str(node['url']).replace('\\/', '/')
    value = pic.get('url')
    return str(value).replace('\\/', '/') if isinstance(value, str) else ''


def image_items(mblog):
    """
    取出微博里的图片

    pics 有两种形态：列表，或以 "0"/"1" 为键的字典（旧接口）。
    序号用图片在原微博里的位置（从 1 开始），与落盘命名 `- {序号}` 对齐。

    地址统一取接口给的原图（large，最长边可达 4000+）。
    微博图床的无水印版恒为最长边 690，与最高画质不可兼得，
    因此这里不换前缀，固定保留最高画质。

    Returns:
        list[dict]: [{'index': 1, 'url': 'https://...'}]
    """
    pics = (mblog or {}).get('pics')
    images = []

    if isinstance(pics, list):
        for position, pic in enumerate(pics, 1):
            if not isinstance(pic, dict):
                continue
            url = _pic_url(pic)
            if url:
                images.append({'index': position, 'url': url})
        return images

    if isinstance(pics, dict):
        def order(key):
            return int(key) if str(key).isdigit() else 0

        for position, key in enumerate(sorted(pics, key=order), 1):
            pic = pics[key]
            if not isinstance(pic, dict):
                continue
            url = _pic_url(pic)
            if not url:
                continue
            number = int(key) + 1 if str(key).isdigit() else position
            images.append({'index': number, 'url': url})

    return images


def _page_info(mblog):
    """page_info 节点；缺失或类型不对时返回空 dict"""
    info = (mblog or {}).get('page_info')
    return info if isinstance(info, dict) else {}


def _clean_url(value):
    """接口里的地址可能被转义，且只接受 http(s)"""
    if not isinstance(value, str):
        return ''
    value = value.replace('\\/', '/').strip()
    return value if value.startswith('http') else ''


def _playback_urls(info):
    """
    新版接口的清晰度列表（playback_list），按 quality_level 从高到低取地址

    条目形如 {'play_info': {'label': 'mp4_720p', 'quality_level': 2, 'url': '...'}}，
    label 与 urls 的键名不同，因此单独收集后追加在 urls 之后。
    """
    items = []
    for holder in (info, info.get('media_info')):
        if not isinstance(holder, dict):
            continue
        for entry in holder.get('playback_list') or []:
            detail = entry.get('play_info') if isinstance(entry, dict) else None
            if not isinstance(detail, dict) or not detail.get('url'):
                continue
            try:
                level = int(detail.get('quality_level') or 0)
            except (TypeError, ValueError):
                level = 0
            items.append((level, detail.get('url')))
    return [url for _level, url in sorted(items, key=lambda item: item[0],
                                          reverse=True)]


def video_items(mblog):
    """
    取出视频微博的地址（一条视频取一个清晰度）

    地址可能出现在三处，按清晰度从高到低取第一个可用的：
        page_info.urls           多个清晰度，键名如 mp4_720p_mp4
        media_info.playback_list 新版清晰度列表，带 quality_level
        page_info.media_info     stream_url_hd / stream_url

    page_info.page_url 指向微博自己的播放页而不是媒体文件，不能用。

    注意：微博视频的角标（@昵称 + 微博视频）是转码时烧录进画面的，
    所有对外直链都是这份带水印文件的不同清晰度，改地址去不掉；
    这里只挑最高可用清晰度，不做去水印改写。

    Returns:
        list[dict]: [{'index': 1, 'url': 'https://...'}]；取不到时为空列表
    """
    info = _page_info(mblog)
    urls = info.get('urls')
    media = info.get('media_info')

    # 两处的键名不同，先合并成一张表，再按统一优先级取
    candidates = {}
    if isinstance(urls, dict):
        candidates.update(urls)
    if isinstance(media, dict):
        candidates['stream_url_hd'] = media.get('stream_url_hd')
        candidates['stream_url'] = media.get('stream_url')

    ordered = [candidates.get(key) for key in VIDEO_QUALITY_ORDER]
    # playback_list 的 label 不在这张表里，单独按 quality_level 追加
    ordered.extend(_playback_urls(info))
    # 键名变了也别漏：其余值按接口给的顺序兜底
    ordered.extend(value for key, value in candidates.items()
                   if key not in VIDEO_QUALITY_ORDER)

    for value in ordered:
        url = _clean_url(value)
        if url and not url.split('?')[0].lower().endswith(PLAYLIST_SUFFIXES):
            return [{'index': 1, 'url': url}]
    return []


def is_video(mblog):
    """
    是否视频微博

    优先看 page_info 的 type / object_type；两者都缺失时退回看有没有
    media_info：接口改字段时不至于把视频当成「无内容」静默丢掉。
    """
    info = _page_info(mblog)
    for key in ('object_type', 'type'):
        if str(info.get(key) or '').strip().lower() in VIDEO_PAGE_TYPES:
            return True
    media = info.get('media_info')
    return isinstance(media, dict) and bool(
        media.get('stream_url') or media.get('stream_url_hd'))


def classify(mblog):
    """
    判定一条微博的内容类型

    微博没有抖音那种单一 aweme_type 枚举，只能按字段组合判断：
        视频  page_info 标记为 video，或带 media_info
        图片  pics 非空
    两者都没有的（纯文字、头条文章、转发别人内容、无图）不是可下载的「篇」。

    先判视频：视频微博的 pics 通常只有一张封面图，按图片处理会下成封面。

    Returns:
        str|None: 'video' / 'image' / None
    """
    if is_video(mblog):
        return 'video'
    if image_items(mblog):
        return 'image'
    return None


def collect(result):
    """
    从原始微博数据里挑出可下载的「篇」（一条微博 = 一篇）

    作者与目标博主不一致的微博（合作、改名、接口异常）直接丢弃：
    一次任务只对应一个博主目录。
    既没有图片也没有视频的微博（纯文字、头条文章、转发别人内容）没有可下载
    内容，直接丢弃，不占进度，只计数用于日志提示。

    Returns:
        tuple: (entries, skipped, dropped_authors)
            entries 每项是一篇微博，kind 为 image / video，media 为该篇的媒体；
            skipped 为「没有可下载内容」的篇数，只用于日志提示；
            dropped_authors 为「作者昵称 -> 篇数」，只用于日志提示
    """
    # 昵称基准是本次任务已登记的目标博主；抓取结果里的昵称只作兜底
    current = store.current()
    expected = safe_name((current.nickname if current else '')
                         or result.get('nickname') or '')

    entries = []
    dropped = {}
    seen = set()
    skipped = 0

    for mblog in result.get('mblogs') or []:
        if not isinstance(mblog, dict):
            continue

        mblog_id = scraper.mblog_id_of(mblog)
        if not mblog_id or mblog_id in seen:
            continue

        author = scraper.author_of(mblog)
        if not author:
            continue

        # 名字对不上：不是目标博主，丢弃；昵称取不到时放弃过滤
        if expected and author != expected:
            dropped[author] = dropped.get(author, 0) + 1
            continue

        kind = classify(mblog)
        # 纯文字、文章、转发等没有可下载的媒体，不参与下载也不占进度
        if kind is None:
            skipped += 1
            continue

        media = (video_items(mblog) if kind == 'video'
                 else image_items(mblog))

        seen.add(mblog_id)
        entries.append({
            'id': mblog_id,
            'author': author,
            'kind': kind,
            'create_time': scraper.created_at(mblog),
            'media': media,
            'raw': mblog,
        })

    return entries, skipped, dropped


def collect_page(page, media_label=ID_RECORD_LABEL):
    """本页微博 → 可下载条目（作者过滤、类型判定规则原样复用 collect）"""
    page = page or {}
    entries, skipped, dropped = collect({'mblogs': page.get('items') or [],
                                         'nickname': page.get('nickname') or ''})
    return entries, {'skipped': skipped}, dropped


def build_job(entry, media_label=ID_RECORD_LABEL):
    """
    单篇提取：算发布时间、取媒体地址

    ID 记录与抖音、小红书一致：一条微博的全部媒体成功才把 mblog_id 写入
    downloaded_ids.txt，任一失败则整篇不记录，下次整篇重下。

    Returns:
        tuple: (job, skip_reason, error)
            job = (微博 ID, 发布时间前缀, [地址])；取不到时为 None；
            skip_reason ∈ ('no_time', 'no_media')；
            error 为失败原因（写入失败清单），正常跳过时为空
    """
    item_id = str(entry.get('id') or '')
    create_time = downloader.format_create_time(entry.get('create_time'))

    # 没有发布时间就无法命名，整篇跳过且不记录
    if not create_time:
        return None, 'no_time', ''

    urls = [item['url'] for item in entry.get('media') or []
            if isinstance(item, dict) and item.get('url')]

    # 没有可用地址：本篇记失败，不记录 ID
    # 视频地址缺失多半是链接失效或需要登录，按类型说明比笼统的「媒体」更好排查
    if not urls:
        kind_label = '视频' if entry.get('kind') == 'video' else '图片'
        return None, 'no_media', '没有可下载的{}地址（{}）'.format(
            kind_label, media_label)

    return (item_id, create_time, urls), '', ''
