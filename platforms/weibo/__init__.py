# -*- coding: utf-8 -*-
"""微博平台实现：抓取 + 单篇提取"""

from core import config
from platforms.base import Platform
from platforms.weibo import assemble, scraper


class WeiboPlatform(Platform):
    key = 'weibo'
    label = '微博'
    media_label = '微博作品'
    supports_following = True

    def __init__(self):
        self._options = None

    # ---------------- 识别 ----------------

    def match(self, url):
        value = (url or '').replace('\ufeff', '').replace('\u200b', '').strip()
        lowered = value.lower()
        if 'weibo.cn' in lowered or 'weibo.com' in lowered:
            return True
        # 裸 uid（纯数字）也认作微博
        return bool(value) and value.isdigit() and len(value) >= 5

    def parse_target(self, url):
        """返回规范化的主页地址，写入 author.json 供「更新」复用"""
        return scraper.home_url(scraper.parse_uid(url))

    # ---------------- 抓取 ----------------

    def scrape(self, target, options, on_progress=None, should_stop=None,
               on_profile=None, on_page=None):
        return scraper.fetch_user_posts(
            target,
            options=options,
            since_ts=options.get('since_ts'),
            on_progress=on_progress,
            should_stop=should_stop,
            on_profile=on_profile,
            on_page=on_page,
            verbose=False,
        )

    # ---------------- 关注列表 ----------------

    def following(self, options, on_progress=None, should_stop=None):
        """抓当前登录账号的关注列表（只出链接，不下载）"""
        return scraper.fetch_following(
            options=options,
            on_progress=on_progress,
            should_stop=should_stop,
            verbose=False,
        )

    # ---------------- 逐页挑条目、逐篇取址 ----------------

    def collect_page(self, page, media_label=''):
        return assemble.collect_page(page, media_label or self.media_label)

    def build_job(self, entry, media_label=''):
        return assemble.build_job(entry, media_label or self.media_label)

    def headers(self):
        return assemble.headers()

    def options(self):
        if self._options is None:
            self._options = config.platform_settings(self.key)
        return dict(self._options)
