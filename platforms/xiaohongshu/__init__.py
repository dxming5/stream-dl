# -*- coding: utf-8 -*-
"""小红书平台实现：抓取 + 单篇提取"""

from core import config, store
from platforms.base import Platform
from platforms.xiaohongshu import assemble, scraper


def _user_id_of(url):
    """从主页链接里取 user_id；取不到返回空串"""
    try:
        user_id, _url = scraper.parse_user_id(url)
        return user_id
    except ValueError:
        return ''


class XiaohongshuPlatform(Platform):
    key = 'xiaohongshu'
    label = '小红书'
    media_label = '小红书笔记'
    supports_following = True

    def __init__(self):
        self._options = None

    # ---------------- 识别 ----------------

    def match(self, url):
        value = (url or '').replace('\ufeff', '').replace('\u200b', '').lower()
        return 'xiaohongshu.com' in value

    def parse_target(self, url):
        """返回规范化后的主页链接（保留 xsec_token，部分内容不带 token 看不到）"""
        _user_id, user_url = scraper.parse_user_id(url)
        return user_url

    # ---------------- 抓取 ----------------

    def scrape(self, target, options, on_progress=None, should_stop=None,
               on_profile=None, on_page=None):
        # 已经下载过的笔记不再打开详情页：这里只有小红书自己关心这件事
        return scraper.fetch_user_notes(
            target,
            options=options,
            since_ts=options.get('since_ts'),
            on_progress=on_progress,
            should_stop=should_stop,
            on_profile=on_profile,
            on_page=on_page,
            known_ids=self.known_ids(target),
            verbose=False,
        )

    def known_ids(self, target):
        """按用户 ID 反查已有目录，取出已下载的笔记 ID；找不到返回空集"""
        wanted = _user_id_of(target)
        if not wanted:
            return set()
        for blogger in store.platform_bloggers(self.key):
            if blogger.read_record()['uid'] == wanted:
                return blogger.read_ids()
        return set()

    # ---------------- 逐页挑条目、逐篇取址 ----------------

    def collect_page(self, page, media_label=''):
        return assemble.collect_page(page, media_label or self.media_label)

    def build_job(self, entry, media_label=''):
        return assemble.build_job(entry, media_label or self.media_label)

    # ---------------- 关注列表 ----------------

    def following(self, options, on_progress=None, should_stop=None):
        """抓当前登录账号的关注列表（只出链接，不下载）"""
        return scraper.fetch_following(
            options=options,
            on_progress=on_progress,
            should_stop=should_stop,
            verbose=False,
        )

    def headers(self):
        return assemble.headers()

    def post_process(self, path):
        return assemble.post_process(path)

    def options(self):
        if self._options is None:
            self._options = config.platform_settings(self.key)
        return dict(self._options)
