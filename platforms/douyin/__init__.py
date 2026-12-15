# -*- coding: utf-8 -*-
"""抖音平台实现：抓取 + 单篇提取"""

from core import config
from platforms.base import Platform
from platforms.douyin import assemble, live, scraper


class DouyinPlatform(Platform):
    key = 'douyin'
    label = '抖音'
    media_label = '抖音作品'
    supports_following = True
    supports_live = True

    def __init__(self):
        self._options = None

    # ---------------- 识别 ----------------

    def match(self, url):
        value = (url or '').replace('\ufeff', '').replace('\u200b', '').lower()
        return 'douyin.com' in value or 'iesdouyin.com' in value

    def parse_target(self, url):
        return scraper.parse_sec_user_id(url)

    # ---------------- 抓取 ----------------

    def scrape(self, target, options, on_progress=None, should_stop=None,
               on_profile=None, on_page=None):
        return scraper.fetch_user_awemes(
            target,
            options=options,
            since_ts=options.get('since_ts'),
            on_progress=on_progress,
            should_stop=should_stop,
            on_profile=on_profile,
            on_page=on_page,
            verbose=False,
        )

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

    # ---------------- 直播录制 ----------------

    def parse_live_target(self, raw):
        """解析博主主页链接"""
        return live.parse_live_target(raw)

    def live_stream(self, target, options, on_progress=None, should_stop=None):
        """打开博主主页、进入直播间，取直播流地址与主播信息"""
        return live.fetch_live_stream(
            target,
            options=options,
            on_progress=on_progress,
            should_stop=should_stop,
            verbose=False,
        )

    def headers(self):
        return assemble.headers()

    def options(self):
        if self._options is None:
            self._options = config.platform_settings(self.key)
        return dict(self._options)
