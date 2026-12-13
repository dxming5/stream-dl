# -*- coding: utf-8 -*-
"""
抖音条目提取

把每页原始数据变成可下载条目，再把单篇变成下载任务：
    collect_page  本页作品里挑出可下载的（作者与目标博主不一致的直接丢弃）
    build_job     单篇算发布时间、取媒体地址，交给统一流水线逐篇串行下载

请求头需要带抖音的 Referer。
"""

from core import downloader, config, store
from core.utils import safe_name

KEY = 'douyin'

ID_RECORD_LABEL = '抖音作品'

# 作品类型码是本平台专属语义，默认值留在适配层，不进公用层的配置默认值
DEFAULT_IMAGE_TYPES = (68,)
DEFAULT_VIDEO_TYPES = (0, 51, 55, 61, 66)


def _types(option, fallback):
    """读本平台配置段里的整数列表；缺省或非法时用平台自己的默认值"""
    raw = config.platform_option(KEY, option)
    if not raw:
        return fallback
    try:
        return tuple(int(part.strip()) for part in raw.split(',') if part.strip())
    except ValueError:
        return fallback


def headers():
    """下载请求头：公共头 + 平台段里的 referer / accept"""
    values = dict(config.HEADER)
    options = config.platform_settings(KEY)
    if options.get('referer'):
        values['Referer'] = options['referer']
    if options.get('accept'):
        values['Accept'] = options['accept']
    return values


def classify(aweme, image_types, video_types):
    """按配置判定作品类型；不属于任何已配置类型时返回 None"""
    aweme_type = aweme.get('aweme_type')
    if aweme_type in image_types:
        return 'image'
    if aweme_type in video_types:
        return 'video'
    return None


def media_urls(aweme, kind):
    """
    抖音取址规则

    图片：每张图取 url_list 里的第一个；
    视频：取 play_addr.url_list 的第一个（同一文件的多条地址是备用 CDN，不能都下）。
    """
    if kind == 'image':
        urls = []
        for image in aweme.get('images') or []:
            candidates = (image or {}).get('url_list') or []
            if candidates:
                urls.append(candidates[0])
        return urls
    play_addr = (aweme.get('video') or {}).get('play_addr') or {}
    return (play_addr.get('url_list') or [])[:1]


def collect(result):
    """
    从原始接口数据里挑出可下载的作品

    作者与目标博主不一致的作品（合作、改名、接口异常）直接丢弃：
    一次任务只对应一个博主目录。

    Returns:
        tuple: (entries, unknown_items, dropped_authors)
            entries 每项自带原始 dict 与命名需要的字段；
            unknown_items 为 [(作品 ID, 类型标签)]，逐篇提示用；
            dropped_authors 为「作者昵称 -> 条数」，只用于日志提示
    """
    image_types = _types('image_types', DEFAULT_IMAGE_TYPES)
    video_types = _types('video_types', DEFAULT_VIDEO_TYPES)

    # 昵称基准是本次任务已登记的目标博主（编排层已 activate）；抓取结果里的
    # 昵称只作兜底，不能反过来盖掉目录名——一次任务只认一个昵称
    current = store.current()
    expected = safe_name((current.nickname if current else '')
                         or result.get('nickname') or '')
    target_uid = (result.get('sec_user_id') or result.get('user_id')
                  or (current.uid if current else '')).strip()

    entries = []
    unknown = []
    dropped = {}
    seen = set()

    for aweme in result.get('aweme_list') or []:
        if not isinstance(aweme, dict):
            continue

        aweme_id = aweme.get('aweme_id')
        if not aweme_id:
            continue
        aweme_id = str(aweme_id)
        if aweme_id in seen:
            continue

        author_obj = aweme.get('author') or {}
        author = safe_name(author_obj.get('nickname') or '')
        if not author:
            continue

        # sec_uid 是作者唯一标识，昵称可能抓错（改名 / 登录账号顶替）：
        # 两边都有 sec_uid 就按标识判定，缺标识时才退回昵称比较
        author_uid = (author_obj.get('sec_uid') or '').strip()
        if target_uid and author_uid:
            same_author = author_uid == target_uid
        else:
            same_author = not expected or author == expected
        if not same_author:
            dropped[author] = dropped.get(author, 0) + 1
            continue

        kind = classify(aweme, image_types, video_types)
        if kind is None:
            aweme_type = aweme.get('aweme_type')
            unknown.append((aweme_id, '缺失' if aweme_type is None
                            else str(aweme_type)))
            continue

        seen.add(aweme_id)
        entries.append({'id': aweme_id, 'author': author, 'kind': kind,
                        'create_time': aweme.get('create_time') or 0,
                        'raw': aweme})

    return entries, unknown, dropped


def collect_page(page, media_label=ID_RECORD_LABEL):
    """本页作品 → 可下载条目（作者过滤、类型判定、去重规则原样复用 collect）

    未知类型的作品逐篇提示，不汇总，避免把「跳过几篇」藏在统计里。
    """
    page = page or {}
    entries, unknown, dropped = collect({'aweme_list': page.get('items') or [],
                                         'nickname': page.get('nickname') or '',
                                         'sec_user_id': page.get('user_id') or ''})
    notices = ['跳过未知类型 {} 的作品 {}'.format(label, aweme_id)
               for aweme_id, label in unknown]
    return entries, {'notices': notices}, dropped


def build_job(entry, media_label=ID_RECORD_LABEL):
    """
    单篇提取：算发布时间、取媒体地址

    Returns:
        tuple: (job, skip_reason, error)
            job = (作品 ID, 发布时间前缀, [地址])；取不到时为 None；
            skip_reason ∈ ('no_time', 'no_media')；
            error 为失败原因（写入失败清单），正常跳过时为空
    """
    item_id = str(entry.get('id') or '')
    create_time = downloader.format_create_time(entry.get('create_time'))

    # 没有发布时间就无法命名，跳过且不记录
    if not create_time:
        return None, 'no_time', ''

    urls = [url for url in media_urls(entry.get('raw') or {},
                                      entry.get('kind')) if url]

    # 没有可用地址：记失败，不记录 ID
    if not urls:
        return None, 'no_media', '没有可下载的媒体地址（{}）'.format(media_label)

    return (item_id, create_time, urls), '', ''
