# -*- coding: utf-8 -*-
"""
平台接口约定

公用层不认识任何平台字段，只通过这里的东西与平台交互：
    Platform     平台需要实现的成员
    每页数据      平台自定结构，原样交回平台自己解析与下载
    下载条目      collect_page 把一页变成条目，build_job 把单篇变成下载任务

抓取与下载交替串行：抓完一页就回调 on_page，编排层在本页内逐篇提取并下载，
一页处理完才继续下一页。
"""

from core import config


class Platform(object):
    """
    平台实现需要覆盖的成员

    必须：
        key            平台标识，同时作为下载根下的目录名
        label          界面显示名
        match(url)     链接是否属于本平台
        parse_target   从链接取出目标标识
        scrape         抓取并逐页回调（拿到主页信息即回调 on_profile）
        collect_page   把一页原始数据变成可下载条目
        build_job      单篇提取：(篇 ID, 发布时间, [地址])

    可选：
        headers()      下载用的请求头
        post_process   落盘后的处理
        options()      该平台的抓取参数
        normalize_uid  把平台用户 ID 规范化成目录名可用形式
        supports_following / following()
                       抓当前登录账号的关注列表（只出链接，不下载）
        supports_live / parse_live_target / live_stream()
                       直播录制：识别博主主页 / 直播间输入并获取直播流地址
    """

    key = ''
    label = ''
    media_label = '作品'
    supports_following = False      # 是否支持抓取当前登录账号的关注列表
    supports_live = False           # 是否支持直播录制（视频流）

    # ---------------- 必须实现 ----------------

    def match(self, url):
        return False

    def parse_target(self, url):
        raise NotImplementedError

    def scrape(self, target, options, on_progress=None, should_stop=None,
               on_profile=None, on_page=None):
        """抓取主页内容

        on_profile 在拿到主页信息（昵称 / 主页链接 / 用户 ID / 粉丝数）时
        立刻回调一次，编排层据此马上登记记录文件，不必等抓取结束。
        回调参数为 dict：{'nickname', 'user_url', 'user_id', 'follower_count'}。

        on_page 每抓完一页调用一次，返回后才继续下一页；page 为平台自定
        结构，至少包含：
            {'index': 1-based 页号,
             'items': 本页原始条目列表,
             'nickname': 本页能拿到的博主昵称（可空）,
             'user_id': 平台用户 ID,
             'user_url': 主页链接}
        数据逐条到达而非整页到达时，可另带两个中立协议标志：
            stream=True     本条只下载，成功篇 ID 先按页暂存；
            stream_end=True 该页条目已全部到达，统一落盘暂存的 ID。
        两者由平台在 page 里声明，编排层不判断平台类型。
        抓取器必须自己吞掉 on_page 的异常，绝不能把异常抛回翻页逻辑。
        """
        raise NotImplementedError

    def collect_page(self, page, media_label=''):
        """把一页原始数据变成可下载条目

        Returns:
            tuple: (entries, extra, dropped)
                entries 可下载条目，原样交给 build_job；
                extra   可选 dict，两项都可省：
                          notices  本页要逐条提示的跳过原因，
                                   一条一个字符串，原样进界面日志；
                          skipped  本页正常跳过的篇数，只累加、不打印
                dropped 作者与目标博主不一致被丢弃的统计，只用于日志提示
        """
        raise NotImplementedError

    def build_job(self, entry, media_label=''):
        """单篇提取：算发布时间、取媒体地址

        Returns:
            tuple: (job, skip_reason, error)
                job = (篇 ID, 发布时间前缀, [地址])，取不到时为 None；
                skip_reason ∈ ('no_time', 'no_media')，属正常跳过；
                error 为失败原因，写入失败清单
        """
        raise NotImplementedError

    # ---------------- 可选 ----------------

    def normalize_uid(self, uid):
        """平台用户 ID 规范化；默认只去首尾空白

        博主目录名后缀只允许字母、数字、下划线与连字符；平台 uid 若含
        其它字符，应覆盖本方法做规范化，避免登记时退化成按昵称建目录。
        """
        return (uid or '').strip()

    def headers(self):
        """下载请求头；默认用配置里的公共头"""
        return dict(config.HEADER)

    def post_process(self, path):
        """落盘后处理；默认原样返回"""
        return path

    def options(self):
        """该平台的抓取参数（由配置段合并默认值）"""
        return config.platform_settings(self.key)

    def following(self, options, on_progress=None, should_stop=None):
        """抓取「当前登录账号」的关注列表（只出链接，不下载任何内容）

        目标固定为登录账号自己，不接受账号参数，调用方只负责挑平台。

        Returns:
            dict: {'owner': 昵称,
                   'users': [{'name': 昵称, 'url': 主页链接, 'uid': 平台内标识}],
                   'pages': 翻页数, 'total': 人数, 'cancelled': 是否被取消}
        """
        raise NotImplementedError('该平台暂未支持抓取关注列表')

    def parse_live_target(self, raw):
        """解析博主主页链接；无法识别时抛出带提示的 ValueError"""
        raise NotImplementedError('该平台暂未支持直播录制')

    def live_stream(self, target, options, on_progress=None, should_stop=None):
        """打开博主主页 / 直播间并获取直播流地址与主播信息

        Returns:
            dict: 至少包含 stream_url，以及 nickname / user_id / user_url /
                  fans / room_id / web_rid / title / headers 等可选字段
        """
        raise NotImplementedError('该平台暂未支持直播录制')
