# -*- coding: utf-8 -*-
"""
任务模块

任务状态、日志、失败清单、取消都在这里收口，前端只轮询快照。
不再有下载进度：流水线不报 done/total，界面也不画进度条。
"""

import collections
import threading
import time
import uuid


# 单个任务保留的日志条数：只留尾部，避免快照无限变大（更早的由前端自行累积）
LOG_LIMIT = 300


class Task(object):
    """单个任务的日志与状态容器（线程安全）"""

    def __init__(self, target='', platform_key='', platform_label='', mode='scrape'):
        self.id = uuid.uuid4().hex
        self.platform_key = platform_key
        self.platform_label = platform_label
        self.blogger = target
        self.mode = mode
        # scrape / following，前端据此显示阶段
        self.phase = 'scrape'
        self.status = 'running'        # running / done / cancelled / error
        self.scrape_pages = 0
        self.scrape_count = 0
        self.following = []            # 关注列表结果（结束时一次性写入）
        self.following_count = 0
        self.live = {}                 # 直播录制统计（昵称/段数/大小/已录时长等）
        # 日志只保留尾部（限制快照体积），累计写入条数单独记，前端据此增量取用
        self.logs = collections.deque(maxlen=LOG_LIMIT)
        self.log_total = 0
        self.failures = []
        self.started = time.time()
        self.stop_flag = threading.Event()
        self._lock = threading.Lock()

    def set_name(self, blogger):
        """抓到博主昵称后更新显示名"""
        if not blogger:
            return
        with self._lock:
            self.blogger = blogger

    def set_platform(self, key, label):
        with self._lock:
            self.platform_key = key or self.platform_key
            self.platform_label = label or self.platform_label

    def set_phase(self, phase):
        with self._lock:
            self.phase = phase

    def set_following(self, users):
        """关注列表结果；只在抓取结束时写一次，避免轮询反复传大 JSON"""
        with self._lock:
            self.following = list(users or [])
            self.following_count = len(self.following)

    def set_failures(self, failures):
        """失败清单：流水线结束时一次性写入，前端据此渲染「下载失败」列表"""
        with self._lock:
            self.failures = list(failures or [])

    def _log(self, message):
        """写一条日志（调用方必须已持有锁）

        deque 只保留尾部，累计条数 log_total 单独递增：前端据此算出该取
        哪几条，不会因为尾部截断而漏掉新日志。
        """
        self.logs.append(message)
        self.log_total += 1

    def push(self, event):
        """接收抓取阶段的进度 / 提示事件"""
        stage = event.get('stage')
        with self._lock:
            if stage == 'scrape':
                self.phase = 'scrape'
                self.scrape_pages = event.get('pages', self.scrape_pages)
                self.scrape_count = event.get('count', self.scrape_count)
                message = (event.get('message') or '').strip()
                if message and (not self.logs or self.logs[-1] != message):
                    self._log('抓取：{}'.format(message))
            elif stage == 'scrape_done':
                self.phase = 'scrape'
                self.scrape_pages = event.get('pages', self.scrape_pages)
                self.scrape_count = event.get('count', self.scrape_count)
                self._log('抓取完成，共 {} 条作品'.format(self.scrape_count))
            elif stage == 'following':
                self.phase = 'following'
                self.following_count = event.get('count', self.following_count)
                message = (event.get('message') or '').strip()
                if message and (not self.logs or self.logs[-1] != message):
                    self._log('关注列表：{}'.format(message))
            elif stage == 'live':
                self.phase = 'live'
                stats = event.get('stats')
                if isinstance(stats, dict):
                    self.live = dict(stats)
                message = (event.get('message') or '').strip()
                if message and (not self.logs or self.logs[-1] != message):
                    self._log(message)
            elif stage == 'notice':
                message = (event.get('message') or '').strip()
                if message:
                    self._log(message)

    def mark(self, status, message=''):
        with self._lock:
            self.status = status
            if message:
                self._log(message)

    def is_running(self):
        with self._lock:
            return self.status == 'running'

    def snapshot(self, since=0):
        """
        任务快照

        Args:
            since: 前端已收到的日志条数（累计值）。>0 时只回传其后的新日志；
                   尾部已被 deque 截断时只给现存的部分，不会重复也不会卡住。

        Returns:
            dict: 界面渲染所需的全部字段；logs 为增量日志，log_total 为累计条数
        """
        with self._lock:
            logs = list(self.logs)
            if since > 0:
                # 尾部第一条日志的累计序号
                first = self.log_total - len(logs)
                logs = logs[max(0, since - first):]
            return {
                'id': self.id,
                'platform': self.platform_key,
                'platform_label': self.platform_label,
                'blogger': self.blogger,
                'mode': self.mode,
                'phase': self.phase,
                'scrape_pages': self.scrape_pages,
                'scrape_count': self.scrape_count,
                'status': self.status,
                'following': list(self.following),
                'following_count': self.following_count,
                'live': dict(self.live),
                'logs': logs,
                'log_total': self.log_total,
                'failures': list(self.failures),
                'elapsed': int(time.time() - self.started),
            }
