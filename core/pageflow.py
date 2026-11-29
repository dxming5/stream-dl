# -*- coding: utf-8 -*-
"""
页面流水线执行器

抓取器每抓完一页调用一次 handle_page，这里就在本页内逐篇提取并下载，
本页处理完才回到抓取器翻下一页：

    collect_page   本页原始数据 → 可下载条目（平台规则）
    build_job      单篇 → (篇 ID, 发布时间前缀, [地址])
    fetch_all      本页条目一次性交给下载层，workers=1 强制串行
    flush_batch    len(jobs) + 1：本页成功篇 ID 只在页末统一落盘一次

逐条到达的平台（如小红书）用 stream=True 把每条详情交给 handle_page：
下载仍逐条串行，成功 ID 先按页暂存，收到 stream_end=True 才统一落盘一次。

异常分层：单链接/单篇失败只记入 failures 并继续后续条目，单页异常只记入
page_failures 并正常返回，绝不对抓取器抛出——翻页不受影响。
"""

import os

from core import downloader, store


class PageFlow(object):
    """页级状态、按页调度下载、汇总失败

    一次任务一个实例；博主目录就绪（store 已 activate）之前收到的页先暂存，
    目录就绪后由 flush_pending 补齐，既不丢页也不会拿空目标去下载。
    """

    def __init__(self, platform, should_stop=None, on_progress=None,
                 register=None):
        """
        Args:
            platform:    平台实现（提供 collect_page / build_job /
                         headers / post_process / media_label）
            should_stop: 取消检查函数，返回 True 时尽快结束
            on_progress: 可选，页级进度上报 on_progress(event)
            register:    可选，懒注册回调 register(info)：博主目录还没登记时，
                         用页里的昵称 / uid / 主页链接走一次登记
        """
        self.platform = platform
        self.should_stop = should_stop
        self.on_progress = on_progress
        self.register = register
        self.pending = []          # 博主目录尚未就绪时暂存的页
        self.done_ids = None       # 首次处理时读一次 store.read_ids()
        self.failures = []         # 失败清单：单链接 / 单篇
        self.page_failures = []    # 单页异常（只留档，不打印、不计入收尾）
        self.skipped = 0           # 缺发布时间等原因正常跳过的篇数
        self.entries_total = 0     # 本任务挑出的篇数（判断「有没有可下载内容」）
        self.links_ok = 0          # 本任务成功下载的链接数
        self.links_failed = 0      # 本任务失败下载的链接数
        self.cancelled = False
        self._stream_ids = {}      # 流式页待落盘 ID：页 index -> [篇 ID]

    # ---------------- 状态 ----------------

    def _stopping(self):
        return bool(self.should_stop and self.should_stop())

    def _notify(self, message):
        """日志 / 提示上报：界面层异常不影响下载"""
        if not self.on_progress or not message:
            return
        try:
            self.on_progress({'stage': 'notice', 'message': message})
        except Exception:
            pass

    # ---------------- 抓取器回调入口 ----------------

    def handle_page(self, page):
        """抓取器每页回调的入口：永不抛异常

        stream=True    本条只下载，成功 ID 暂存到该页，等 stream_end 再写盘
        stream_end=True 该页所有条目已处理完，统一写一次暂存 ID
        普通页仍按原逻辑：本页下载完立即写盘
        """
        page = page or {}
        try:
            stream_end = bool(page.get('stream_end'))
            # 流式页的结束信号即使已经取消也要落盘，不能丢已完成的 ID
            if not stream_end and self._stopping():
                self.cancelled = True
                return

            # 目录还没就绪：先用本页能拿到的信息登记一次（懒注册）
            if store.current() is None and self.register is not None:
                nickname = (page.get('nickname') or '').strip()
                if nickname:
                    try:
                        self.register({'nickname': nickname,
                                       'user_id': page.get('user_id') or '',
                                       'user_url': page.get('user_url') or ''})
                    except Exception:
                        pass

            if store.current() is None:
                self.pending.append(page)      # 博主还没登记，延后但不丢
                return

            self.flush_pending()
            self._dispatch(page)
        except Exception as exc:
            self.page_failures.append({'page': page.get('index'),
                                       'error': str(exc)})

    def _dispatch(self, page):
        """按页回调的语义分发：流式尾页只落盘，不再处理条目"""
        if page.get('stream_end'):
            self._flush_stream_ids(page.get('index'))
            return
        self.process_page(page, stream=bool(page.get('stream')))

    def flush_pending(self):
        """博主目录就绪后补齐暂存的页；目标仍不可用时保留暂存"""
        while self.pending and store.current() is not None:
            page = self.pending.pop(0)
            if self._stopping() and not page.get('stream_end'):
                self.cancelled = True
                continue
            self._dispatch(page)

    # ---------------- 单页处理 ----------------

    def process_page(self, page, stream=False):
        """本页逐篇提取 → 一次 fetch_all 串行下载 → 页末记 ID

        stream=True 时成功 ID 只暂存到本页，等 stream_end 才统一落盘。
        """
        page = page or {}
        index = page.get('index')
        try:
            if self.done_ids is None:
                self.done_ids = store.read_ids()

            entries, extra, dropped = self.platform.collect_page(
                page, self.platform.media_label)
            self.entries_total += len(entries)
            self._collect_extra(extra)
            self._report_dropped(index, dropped)

            jobs = []
            for entry in entries:
                if self._stopping():
                    self.cancelled = True
                    break
                try:
                    job, reason, error = self.platform.build_job(
                        entry, self.platform.media_label)
                except Exception as exc:        # 单篇异常：不影响其余篇
                    self.failures.append({'page': index, 'url': '',
                                          'file': str(entry.get('id') or ''),
                                          'error': '本篇处理异常：{}'.format(exc)})
                    continue
                if job is None:
                    if reason == 'no_time':
                        self.skipped += 1       # 缺发布时间属正常跳过
                    else:
                        self.failures.append({'page': index, 'url': '',
                                              'file': str(entry.get('id') or ''),
                                              'error': error or reason})
                    continue
                jobs.append(job)

            # 挑选阶段已取消：本页一个地址都不提交（与逐篇下载前一致）
            if not jobs or self._stopping():
                return

            self._download(index, jobs, stream=stream)
        except Exception as exc:                # 单页异常：记录后继续下一页
            self.page_failures.append({'page': index, 'error': str(exc)})

    def _download(self, index, jobs, stream=False):
        """本页下载：篇内地址与篇与篇都串行

        普通页由 fetch_all 在页末直接写 ID；流式页先攒到本页缓冲，
        收到 stream_end 再由 _flush_stream_ids 统一写一次。
        日志只由下载层逐地址输出「正在下载 {文件名}」；成功 / 失败按链接计数。
        """
        if stream:
            buffer = self._stream_ids.setdefault(index, [])
            record_ids = lambda ids: buffer.extend(ids)
        else:
            record_ids = store.id_recorder()
        results = downloader.fetch_all(
            jobs, self.platform.headers(), workers=1,
            should_stop=self.should_stop,
            finish=self.platform.post_process,
            log=self._notify,
            done_ids=self.done_ids,
            record_ids=record_ids,
            flush_batch=len(jobs) + 1)
        try:
            for item_id, url, target, ok, _final, error in results:
                if ok:
                    self.links_ok += 1
                    continue
                # 取消时剩下的地址直接放弃，不记成失败
                if self._stopping():
                    self.cancelled = True
                    break
                self.links_failed += 1
                self.failures.append({
                    'page': index, 'article': item_id, 'url': url,
                    'file': os.path.basename(target or ''), 'error': error})
        finally:
            # 提前 break 时关闭生成器：已成功篇的 ID 由 fetch_all 的 finally 写出
            results.close()

    # ---------------- 辅助 ----------------

    def _flush_stream_ids(self, index):
        """流式页结束：把该页暂存的 ID 一次性写盘"""
        ids = self._stream_ids.pop(index, [])
        if ids:
            store.id_recorder()(ids)

    def _collect_extra(self, extra):
        """collect_page 的第二项（可选 dict）

        notices：本页要逐条提示的跳过原因，原样输出；
        skipped：本页正常跳过的篇数，只累加、不单独打印。
        """
        if not isinstance(extra, dict):
            return
        for text in extra.get('notices') or []:
            self._notify(text)
        skipped = extra.get('skipped')
        if isinstance(skipped, int) and skipped:
            self.skipped += skipped

    def _report_dropped(self, index, dropped):
        """作者与目标博主不一致被丢弃的条目：只提示，不算失败"""
        if not isinstance(dropped, dict) or not dropped:
            return
        self._notify('第 {} 页：跳过 {} 篇作者与目标博主不一致的内容：{}'.format(
            index, sum(dropped.values()),
            ', '.join('{}={}'.format(name, count)
                      for name, count in sorted(dropped.items()))))
