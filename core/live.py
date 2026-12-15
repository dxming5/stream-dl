# -*- coding: utf-8 -*-
"""直播录制（仅视频流）

流程：平台取直播流地址与主播信息 → 登记到现有博主目录 →
ffmpeg 拉流录制到 <博主>/live/{开始时间}.mp4（与 video/、picture/ 同级）→
断流自动重连、按时长分段，取消或结束时优雅收尾。

直播文件不写入 downloaded_ids.txt，不参与作品去重；主播信息与作品共用
同一套「昵称 uid=xxx」目录，同一主播的作品和直播录制落在同一个目录里。
"""

import collections
import os
import re
import shutil
import struct
import subprocess
import threading
import time

from core import paths, registry, store
from core.utils import make_dir, safe_name

TIME_FMT = '%Y-%m-%d %H.%M.%S'
PART_NAME_RE = re.compile(r'^\d{4}-\d{2}-\d{2} \d{2}\.\d{2}\.\d{2}\.part$')
UID_CLEAN_RE = re.compile(r'[^A-Za-z0-9_-]+')
# 一次连接持续超过该秒数后，重连计数清零（避免长时间直播偶发断流累积耗尽重试）
RECONNECT_RESET_SECONDS = 30
# 传给 ffmpeg -headers 的 Cookie 长度上限：超过 ffmpeg 会报 overlong headers
MAX_COOKIE_HEADER = 1024


# ---------------- 通用小工具 ----------------

def format_clock(seconds):
    """秒数 → 'X 分 Y 秒' / 'Y 秒'"""
    try:
        total = max(0, int(seconds))
    except (TypeError, ValueError):
        total = 0
    hours, remain = divmod(total, 3600)
    minutes, secs = divmod(remain, 60)
    if hours:
        return '{} 小时 {} 分 {} 秒'.format(hours, minutes, secs)
    if minutes:
        return '{} 分 {} 秒'.format(minutes, secs)
    return '{} 秒'.format(secs)


def format_size(num_bytes):
    """字节数 → 人类可读大小"""
    try:
        value = float(num_bytes or 0)
    except (TypeError, ValueError):
        value = 0.0
    if value < 1024:
        return '{} B'.format(int(value))
    if value < 1024 * 1024:
        return '{:.1f} KB'.format(value / 1024)
    if value < 1024 * 1024 * 1024:
        return '{:.1f} MB'.format(value / 1024 / 1024)
    return '{:.2f} GB'.format(value / 1024 / 1024 / 1024)


def find_ffmpeg():
    """获取 ffmpeg 可执行文件路径；不可用时返回空串

    优先读环境变量 STREAM_DL_FFMPEG 指定的路径（便于换用完整构建），
    其次 imageio-ffmpeg 自带的二进制，最后回落到 PATH 里的系统 ffmpeg。
    """
    override = (os.environ.get('STREAM_DL_FFMPEG') or '').strip().strip('"')
    if override and os.path.isfile(override):
        return override
    try:
        import imageio_ffmpeg
        path = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        path = ''
    if path and os.path.isfile(path):
        return path
    system = shutil.which('ffmpeg')
    if system:
        return system
    return ''


_REMUX_LOCK = threading.Lock()


def is_fragmented_mp4(path):
    """是否为 fragmented MP4：moof 分片出现在 mdat 之前（moov 没有时长索引）"""
    try:
        total = os.path.getsize(path)
        with open(path, 'rb') as handle:
            pos = 0
            while pos + 8 <= total:
                handle.seek(pos)
                header = handle.read(16)
                if len(header) < 8:
                    return False
                size = struct.unpack_from('>I', header, 0)[0]
                box_type = header[4:8]
                if size == 1:
                    if len(header) < 16:
                        return False
                    size = struct.unpack_from('>Q', header, 8)[0]
                    head = 16
                elif size == 0:
                    size = total - pos
                    head = 8
                else:
                    head = 8
                if size < head:
                    return False
                if box_type == b'moof':
                    return True
                if box_type == b'mdat':
                    return False
                pos += size
    except OSError:
        return False
    return False


def _remux_to_faststart(src, dst, ffmpeg):
    """把 fragmented MP4 重封装为 moov 前置的标准 MP4（-c copy，不转码）

    先写同目录临时文件，成功后再原子替换到 dst；失败清理临时文件并抛异常。
    """
    folder = os.path.dirname(src) or '.'
    temp = os.path.join(folder, '.remux-{}-{}.tmp'.format(
        os.getpid(), threading.get_ident()))
    cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y',
           '-i', os.path.basename(src),
           '-map', '0', '-c', 'copy',
           '-movflags', '+faststart', '-f', 'mp4',
           os.path.basename(temp)]
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
    try:
        result = subprocess.run(cmd, cwd=folder, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, creationflags=flags)
        if result.returncode != 0 or not os.path.isfile(temp) \
                or os.path.getsize(temp) == 0:
            detail = (result.stderr or b'').decode('utf-8', 'replace').strip()
            raise RuntimeError(detail.splitlines()[-1] if detail
                               else 'ffmpeg 退出码 {}'.format(result.returncode))
        os.replace(temp, dst)
    except Exception:
        try:
            if os.path.exists(temp):
                os.remove(temp)
        except OSError:
            pass
        raise


def _dir_size(folder):
    """目录下直接子文件的总大小（不递归，跳过隐藏目录与隐藏文件）"""
    total = 0
    try:
        for name in os.listdir(folder):
            if name.startswith('.'):
                continue
            full = os.path.join(folder, name)
            if not os.path.isfile(full):
                continue
            try:
                total += os.path.getsize(full)
            except OSError:
                pass
    except OSError:
        pass
    return total


def build_ffmpeg_args(ffmpeg, info):
    """构造 ffmpeg 拉流命令：输出 fragmented mp4 到 stdout，由内存缓存层落盘

    stdout 不可寻址，所以用 empty_moov + 关键帧分片；缓存层按 moof/mdat
    分片边界拆分，拆分时把开头的初始化段补写到新分段。
    """
    headers = info.get('headers') or {}
    args = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-y']
    args += ['-rw_timeout', '15000000',
             '-reconnect', '1', '-reconnect_streamed', '1',
             '-reconnect_delay_max', '5']
    user_agent = headers.get('User-Agent')
    if user_agent:
        args += ['-user_agent', user_agent]
    referer = headers.get('Referer') or 'https://live.douyin.com/'
    args += ['-referer', referer]
    cookie = headers.get('Cookie')
    # ffmpeg 内置 HTTP 客户端对请求头长度有硬上限，超长会直接报
    # "overlong headers / Invalid argument"；过长或含换行的 Cookie 直接丢弃
    if cookie and len(cookie) <= MAX_COOKIE_HEADER and '\r' not in cookie \
            and '\n' not in cookie:
        args += ['-headers', 'Cookie: {}\r\n'.format(cookie)]
    args += ['-i', info['stream_url'],
             '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy']
    video_tag = info.get('video_tag')
    if video_tag:
        args += ['-tag:v', video_tag]
    args += ['-f', 'mp4', '-movflags',
             '+frag_keyframe+empty_moov+default_base_moof',
             'pipe:1']
    return args


def _stop_ffmpeg(proc):
    """优雅停止 ffmpeg：先发 q 让它写完剩余分片，超时才终止/强杀

    Returns:
        bool: 是否优雅结束
    """
    if proc.poll() is not None:
        return True
    try:
        if proc.stdin:
            proc.stdin.write(b'q\n')
            proc.stdin.flush()
    except Exception:
        pass
    try:
        proc.wait(timeout=15)
        return True
    except subprocess.TimeoutExpired:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        return False


class _Mp4SegmentWriter(object):
    """ffmpeg stdout 的内存缓存层：攒够缓存阈值落盘，达到容量阈值拆分分段

    ffmpeg 输出的是 fragmented mp4：开头是 ftyp/moov 初始化段，其后是
    moof/mdat 分片。落盘单位是完整的顶层 box；拆分只在 moof 分片边界发生，
    并把初始化段写到新分段开头，使每段都是可独立播放的 mp4。
    """

    READ_SIZE = 256 * 1024

    def __init__(self, recorder, proc, start_time, cache_bytes, segment_bytes):
        self.recorder = recorder
        self.proc = proc
        self.cache_bytes = cache_bytes
        self.segment_bytes = segment_bytes
        self.pending = bytearray()      # 已凑齐、尚未落盘的完整 box
        self.boxbuf = bytearray()       # 尚未凑齐一个 box 的字节
        self.init_bytes = b''          # 初始化段（ftyp/moov）
        self.init_done = False
        self.current = None            # 当前 .part 的原始写入句柄（无缓冲）
        self.segment_size = 0
        self.last_name = paths.live_part_name(start_time)
        self.error = ''

    def run(self):
        try:
            while True:
                chunk = self.proc.stdout.read1(self.READ_SIZE)
                if not chunk:
                    break
                self.boxbuf.extend(chunk)
                self._consume_boxes()
            # size=0 之类延伸到流结束的尾部字节，只在 EOF 时落盘
            if self.boxbuf:
                self.pending.extend(self.boxbuf)
                self.boxbuf.clear()
        except Exception as exc:
            self.error = str(exc)
        finally:
            try:
                self._flush(force=True)
            except Exception as exc:
                self.error = self.error or str(exc)
            self._close()
            try:
                self.proc.stdout.close()
            except Exception:
                pass
            self.recorder.buffered_size = 0

    def _consume_boxes(self):
        buf = self.boxbuf
        pos = 0
        while len(buf) - pos >= 8:
            size = struct.unpack_from('>I', buf, pos)[0]
            header = 8
            if size == 1:
                if len(buf) - pos < 16:
                    break
                size = struct.unpack_from('>Q', buf, pos + 8)[0]
                header = 16
            elif size == 0:
                break
            if size < header or size > len(buf) - pos:
                break
            box_type = bytes(buf[pos + 4:pos + 8]).decode('latin-1')
            box = bytes(buf[pos:pos + size])
            pos += size
            self._accept_box(box_type, box)
        if pos:
            del buf[:pos]
        self._update_cached()

    def _accept_box(self, box_type, box):
        if not self.init_done and box_type != 'moof':
            self.init_bytes += box
            self.pending.extend(box)
        else:
            if not self.init_done:
                self.init_done = True
            if box_type == 'moof' and self._need_split():
                self._split()
            self.pending.extend(box)
        if len(self.pending) >= self.cache_bytes:
            self._flush()

    def _need_split(self):
        return bool(self.segment_bytes and self.init_bytes
                    and self.segment_size + len(self.pending)
                    >= self.segment_bytes)

    def _next_name(self):
        now = time.time()
        while True:
            name = paths.live_part_name(
                time.strftime(TIME_FMT, time.localtime(now)))
            if name != self.last_name:
                return name
            now += 1

    def _split(self):
        self._flush(force=True)
        if not self.init_bytes:
            return
        self._close()
        name = self._next_name()
        self.current = open(os.path.join(self.recorder.live_dir, name),
                            'wb', buffering=0)
        self.current.write(self.init_bytes)
        self.segment_size = len(self.init_bytes)
        self.last_name = name

    def _flush(self, force=False):
        if not self.pending or (not force and len(self.pending)
                                < self.cache_bytes):
            return
        if self.current is None:
            self.current = open(
                os.path.join(self.recorder.live_dir, self.last_name),
                'wb', buffering=0)
        self.current.write(self.pending)
        self.segment_size += len(self.pending)
        self.pending.clear()
        self._update_cached()

    def _update_cached(self):
        self.recorder.buffered_size = len(self.pending) + len(self.boxbuf)

    def _close(self):
        if self.current is not None:
            try:
                self.current.close()
            except OSError:
                pass
            self.current = None


class LiveRecorder(object):
    """单次直播录制任务的状态与执行"""

    def __init__(self, platform, target, options, task, ffmpeg):
        self.platform = platform
        self.target = target
        self.options = options
        self.task = task
        self.ffmpeg = ffmpeg

        self.cache_bytes = max(1, int(options.get('live_cache_mb') or 100)) * 1024 * 1024
        self.segment_bytes = max(0, int(options.get('live_segment_mb') or 0)) * 1024 * 1024
        self.max_retry = max(0, int(options.get('live_reconnect_retry') or 0))
        self.retry_interval = max(0.0, float(options.get('live_reconnect_interval') or 0))
        self.progress_seconds = max(1, int(options.get('live_progress_seconds') or 30))

        self.info = None
        self.blogger = None
        self.created = False
        self.live_dir = ''
        self.files = []                 # 本次任务已完成的分段文件名
        self.start_ts = time.time()
        self.record_start_ts = 0.0     # 首个 ffmpeg 会话开始时间（已录时长从这时算）
        self.baseline_size = 0
        self.retry_count = 0
        self.session_no = 0
        self.end_reason = ''
        self.buffered_size = 0         # 内存缓存里尚未落盘的字节数

    # ---------------- 回调 ----------------

    def stop(self):
        return self.task.stop_flag.is_set()

    def _sleep(self, seconds):
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self.stop():
                return
            remain = deadline - time.monotonic()
            if remain <= 0:
                return
            time.sleep(min(0.2, remain))

    # ---------------- 主播目录登记 ----------------

    def _attach_blogger(self):
        """按主播信息登记/认领博主目录（与作品共用「昵称 uid=xxx」目录）"""
        info = self.info or {}
        nickname = (info.get('nickname') or '').strip()
        uid = (info.get('user_id') or '').strip()
        if not uid:
            fallback = (info.get('web_rid') or info.get('room_id')
                        or self.target.get('web_rid') or self.target.get('room_id')
                        or 'room')
            uid = 'live_' + str(fallback)
        uid = UID_CLEAN_RE.sub('_', uid)[:128] or 'live_room'
        if not nickname and info.get('user_url'):
            # 主页资料接口偶发不给昵称时，按 sec_uid 复用已登记的博主目录名，
            # 不要另建「直播间」目录或把原目录改名成无效昵称
            existing = store.find_by_uid(self.platform.key, uid)
            if existing is not None:
                nickname = existing.nickname
        folder = safe_name(nickname) or '直播间'
        blogger, created, renamed = store.attach(self.platform.key, folder, uid)
        if not blogger:
            return False
        self.blogger = blogger
        self.created = created
        self.task.set_name(blogger.nickname or blogger.name)
        if renamed:
            self.task.push({'stage': 'notice',
                            'message': '主播已改名：{} → {}（按 uid 重命名原目录）'
                                       .format(renamed[0], renamed[1])})
        self.emit('已登记直播主播：{}（目录：{}）'.format(
            blogger.nickname, blogger.name))
        if info.get('user_url'):
            # 有 sec_uid 时登记主页链接，之后「更新」仍可正常抓取该主播作品
            blogger.save_record(info['user_url'], uid, info.get('fans'), folder)
        self.live_dir = paths.live_dir(self.platform.key, blogger.name)
        make_dir(self.live_dir)
        self.baseline_size = _dir_size(self.live_dir)
        return True

    # ---------------- 分段文件 ----------------

    def _list_parts(self):
        """当前任务产生且尚未收尾的 .part 文件（按文件名/开始时间排序）"""
        found = []
        if not self.live_dir or not os.path.isdir(self.live_dir):
            return found
        try:
            names = os.listdir(self.live_dir)
        except OSError:
            return found
        for name in names:
            if not PART_NAME_RE.match(name):
                continue
            full = os.path.join(self.live_dir, name)
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                continue
            if mtime + 2 < self.start_ts:
                continue            # 历史遗留临时文件不处理
            found.append(full)
        found.sort()
        return found

    def _finalize_part(self, part_path):
        """把已收尾的 .part 改名为 .mp4；目标已存在时保留 .part 不覆盖

        先重封装为带 moov 索引的标准 MP4 再落到最终文件名，浏览器预览可
        直接取封面与拖动；重封装失败时退回直接改名（原文件仍可播放）。
        """
        name = os.path.basename(part_path)
        stem = name[:-5] if name.lower().endswith('.part') else name
        final = paths.live_path(self.platform.key, self.blogger.name, stem)
        if os.path.exists(final):
            self.emit('目标文件已存在，保留临时文件：live/{}'.format(name))
            return ''
        converted = False
        if is_fragmented_mp4(part_path):
            self.emit('正在整理分段以便快速预览：live/{}.mp4'.format(stem))
            try:
                with _REMUX_LOCK:
                    _remux_to_faststart(part_path, final, self.ffmpeg)
                converted = True
            except Exception as exc:
                self.emit('分段整理失败，保留原始文件：live/{}（{}）'.format(name, exc))
        if converted:
            try:
                os.remove(part_path)
            except OSError:
                pass
        else:
            last_error = None
            for _ in range(30):
                try:
                    os.rename(part_path, final)
                    break
                except OSError as exc:
                    last_error = exc
                    time.sleep(0.1)
            else:
                self.emit('分段改名失败：live/{}（{}）'.format(name, last_error))
                return ''
        if os.path.basename(final) not in self.files:
            self.files.append(os.path.basename(final))
            self.emit('分段完成：live/{}'.format(os.path.basename(final)))
        return final

    def _finalize_closed_parts(self):
        """分段录制时，除最新的活动分段外，其余分段都已收尾，改名为 .mp4"""
        parts = self._list_parts()
        if len(parts) <= 1:
            return
        for part in parts[:-1]:
            if os.path.exists(part):
                self._finalize_part(part)

    def _finish_parts(self, graceful=True):
        """当前 ffmpeg 会话结束后的收尾：优雅结束则改名，强杀则清理未完成分段"""
        parts = self._list_parts()
        if not parts:
            return
        if graceful:
            for part in parts:
                if os.path.exists(part):
                    self._finalize_part(part)
            return
        removed = 0
        for part in parts:
            try:
                os.remove(part)
                removed += 1
            except OSError:
                pass
        if removed:
            self.emit('已强制停止，清理未完成的临时分段 {} 个'.format(removed))

    # ---------------- 统计与日志 ----------------

    def _stats(self):
        size = self.buffered_size
        if self.live_dir:
            size += max(0, _dir_size(self.live_dir) - self.baseline_size)
        active = len(self._list_parts())
        return {
            'segments': len(self.files) + active,
            'size': int(size),
            'elapsed': int(time.time()
                           - (self.record_start_ts or self.start_ts)),
        }

    def emit(self, message=''):
        """写日志"""
        message = (message or '').strip()
        if message:
            self.task.push({'stage': 'live', 'message': message})

    def _progress_log(self):
        stats = self._stats()
        self.emit('录制中：已录 {}，{}'.format(
            format_clock(stats['elapsed']),
            format_size(stats['size'])))

    # ---------------- 单个 ffmpeg 会话 ----------------

    def _start_ffmpeg(self, info, start_time):
        cmd = build_ffmpeg_args(self.ffmpeg, info)
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
        # 视频数据从 stdout 交给内存缓存层；命令行不再带输出文件名，
        # 避免 Windows 下含中文的绝对路径问题
        proc = subprocess.Popen(
            cmd, cwd=self.live_dir, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=flags)
        try:
            tail = collections.deque(maxlen=20)

            def drain():
                try:
                    for raw in iter(proc.stderr.readline, b''):
                        line = raw.decode('utf-8', 'replace').strip()
                        if line:
                            tail.append(line)
                except Exception:
                    pass

            threading.Thread(target=drain, daemon=True).start()
            writer = _Mp4SegmentWriter(self, proc, start_time,
                                        self.cache_bytes, self.segment_bytes)
            writer_thread = threading.Thread(target=writer.run, daemon=True)
            writer_thread.start()
        except Exception:
            proc.kill()
            raise
        return proc, tail, writer, writer_thread

    def _record_session(self, info):
        """启动一次 ffmpeg 录制并监控到结束/取消/达到上限"""
        session_start = time.time()
        if not self.record_start_ts:
            self.record_start_ts = session_start
        start_time = time.strftime(TIME_FMT, time.localtime(session_start))
        try:
            proc, tail, writer, writer_thread = self._start_ffmpeg(info, start_time)
        except Exception as exc:
            return {'kind': 'fatal', 'error': '启动 ffmpeg 失败：{}'.format(exc),
                    'session_seconds': 0}

        self.session_no += 1
        if self.session_no == 1:
            self.emit('开始录制：{}'.format(
                (self.info or {}).get('nickname') or self.blogger.nickname))
        else:
            self.emit('已重新连接直播流，继续录制（第 {} 次连接）'.format(self.session_no))

        stopped = False
        graceful = True
        rc = None
        last_log = session_start
        last_rename_check = 0.0
        while True:
            if self.stop():
                stopped = True
                graceful = _stop_ffmpeg(proc)
                rc = proc.returncode
                break
            rc = proc.poll()
            if rc is not None:
                break
            now = time.time()
            if self.segment_bytes > 0 and now - last_rename_check >= 2:
                last_rename_check = now
                self._finalize_closed_parts()
            if writer.error:
                graceful = _stop_ffmpeg(proc)
                rc = proc.returncode
                break
            if now - last_log >= self.progress_seconds:
                last_log = now
                self._progress_log()
            time.sleep(2)

        # 等缓存层把管道里剩余数据落盘并关闭 .part，再统一收尾
        writer_thread.join(timeout=20)
        if writer_thread.is_alive():
            graceful = False
        self._finish_parts(graceful=graceful)
        if writer.error and not stopped:
            return {'kind': 'fatal', 'error': '写盘失败：{}'.format(writer.error),
                    'session_seconds': time.time() - session_start}
        if stopped:
            return {'kind': 'stopped', 'graceful': graceful,
                    'session_seconds': time.time() - session_start}
        if rc == 0:
            return {'kind': 'ended', 'exit_code': rc,
                    'session_seconds': time.time() - session_start}
        error = tail[-1] if tail else 'ffmpeg 退出码 {}'.format(rc)
        return {'kind': 'interrupted', 'exit_code': rc, 'error': error,
                'session_seconds': time.time() - session_start}

    # ---------------- 清理 ----------------

    def _cleanup_created_if_empty(self):
        """新建的博主目录但这次没录到任何分段时，删掉空目录"""
        if not self.created or self.files or self.blogger is None:
            return
        try:
            self.blogger.delete()
        except Exception:
            pass
        self.live_dir = ''

    def _saved_text(self):
        stats = self._stats()
        if not self.files:
            return ''
        folder = ''
        if self.blogger is not None and self.live_dir:
            folder = paths.inner_path(self.platform.key, self.blogger.name,
                                      self.live_dir).replace('\\', '/')
        where = '（{}）'.format(folder) if folder else ''
        return '共 {} 段，{}{}'.format(len(self.files),
                                     format_size(stats['size']), where)

    # ---------------- 主流程 ----------------

    def _acquire(self):
        return self.platform.live_stream(
            self.target, self.options,
            on_progress=self.task.push, should_stop=self.stop)

    def run(self):
        self.start_ts = time.time()
        self.emit('正在获取直播流地址…')
        try:
            self.info = self._acquire()
        except Exception as exc:
            if self.stop():
                self.task.mark('cancelled', '任务已取消')
            else:
                self.task.mark('error', '直播录制失败：{}'.format(exc))
            return

        if self.stop():
            self.task.mark('cancelled', '任务已取消')
            return
        if not self._attach_blogger():
            self.task.mark('error', '直播录制失败：无法创建主播目录')
            return

        error = ''
        cancelled = False
        last_error = ''
        while True:
            if self.stop():
                cancelled = True
                break
            if self.info is None:
                try:
                    self.info = self._acquire()
                except Exception as exc:
                    if self.stop():
                        cancelled = True
                        break
                    self.retry_count += 1
                    last_error = str(exc)
                    if self.retry_count > self.max_retry:
                        error = '重新获取直播流失败：{}'.format(exc)
                        break
                    self.emit('重新获取直播流失败：{}，{} 秒后重试（{}/{}）'.format(
                        exc, self.retry_interval, self.retry_count, self.max_retry))
                    self._sleep(self.retry_interval)
                    continue

            result = self._record_session(self.info)
            kind = result.get('kind')
            if kind == 'stopped':
                cancelled = True
                break
            if kind == 'ended':
                self.end_reason = '直播已结束'
                break
            if kind == 'fatal':
                error = result.get('error') or 'ffmpeg 启动失败'
                break
            if self.stop():
                cancelled = True
                break

            # 断流：重新获取流地址再录
            self.info = None
            if result.get('session_seconds', 0) >= RECONNECT_RESET_SECONDS:
                self.retry_count = 0
            self.retry_count += 1
            last_error = result.get('error') or '直播流中断'
            if self.retry_count > self.max_retry:
                error = '直播中断，连续重连失败：{}'.format(last_error)
                break
            self.emit('直播中断（{}），{} 秒后重连（{}/{}）'.format(
                last_error, self.retry_interval, self.retry_count, self.max_retry))
            self._sleep(self.retry_interval)

        saved = self._saved_text()
        if error:
            self._cleanup_created_if_empty()
            if saved:
                self.task.mark('error', '直播录制中断：{}（已保留 {}）'.format(error, saved))
            else:
                self.task.mark('error', '直播录制失败：{}'.format(error))
            return
        if cancelled:
            self._cleanup_created_if_empty()
            if saved:
                self.task.mark('cancelled', '任务已取消，已保留 {}'.format(saved))
            else:
                self.task.mark('cancelled', '任务已取消')
            return
        if not self.files:
            self._cleanup_created_if_empty()
            self.task.mark('error', '直播录制结束：未录到任何内容（直播可能已结束或流地址不可用）')
            return
        suffix = '（{}）'.format(self.end_reason) if self.end_reason else ''
        self.task.mark('done', '直播录制完成：{}{}'.format(saved, suffix))


def run_live(raw, task):
    """执行一次直播录制任务（由 Web 接口在后台线程调用）"""
    platform = registry.get(task.platform_key) or registry.resolve(raw)
    if platform is None or not getattr(platform, 'supports_live', False):
        task.mark('error', '直播录制失败：当前平台暂未支持直播录制')
        return
    task.set_platform(platform.key, platform.label)
    task.set_phase('live')

    options = platform.options()
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        task.mark('error', '直播录制失败：未找到 imageio-ffmpeg 内置的 ffmpeg，'
                           '请执行 pip install imageio-ffmpeg')
        return
    try:
        target = platform.parse_live_target(raw)
    except ValueError as exc:
        task.mark('error', '直播录制失败：{}'.format(exc))
        return

    recorder = LiveRecorder(platform, target, options, task, ffmpeg)
    try:
        recorder.run()
    except Exception as exc:
        try:
            recorder._cleanup_created_if_empty()
        except Exception:
            pass
        task.mark('error', '直播录制失败：{}'.format(exc))
