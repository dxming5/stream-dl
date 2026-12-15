# -*- coding: utf-8 -*-
"""
配置模块
公共配置从 conf/config.ini 读取，平台专属配置从 conf/<平台 key>.ini 读取；
配置只读，修改后重启生效。

位置基准是项目根（core 的上一级），与启动时的工作目录无关。
平台参数从平台文件的 [platforms.<key>] 段读取，取不到时回落到公共配置的
[platform.common]；为兼容旧配置，也支持回退到公共配置的 [scrape] 段。
"""

import os
import re
import ssl
import configparser


# ---------------- 固定路径（非可配置项） ----------------

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONF_DIR = os.path.join(BASE_DIR, 'conf')
CONFIG_PATH = os.path.join(CONF_DIR, 'config.ini')          # 公共配置
LEGACY_CONFIG_PATH = os.path.join(BASE_DIR, 'config.ini')

# 各平台共用的抓取参数段（只在公共配置里）
DEFAULT_SECTION = 'platform.common'

# 浏览器数据目录根：所有平台共用，各平台在下面按 key 建二级目录（保存登录态）
PROFILE_ROOT = os.path.join(BASE_DIR, '.pw_profile')


def _locate_config():
    """公共配置只认 conf/config.ini；旧位置留给迁移提示"""
    if os.path.exists(CONFIG_PATH):
        return CONFIG_PATH
    if os.path.exists(LEGACY_CONFIG_PATH):
        raise SystemExit(
            '检测到配置文件仍在项目根：请把它移到 {}\n'
            '（新版本固定从 conf/config.ini 读取公共配置）'.format(CONFIG_PATH))
    raise SystemExit('缺少公共配置文件 {}，请先创建（参考 README 配置说明）'.format(CONFIG_PATH))


def _new_parser():
    """配置项保持原样大小写（同一台机器上 UA 等键名不能变）"""
    parser = configparser.ConfigParser()
    parser.optionxform = str
    return parser


def _load_platform_configs():
    """读取 conf/<平台 key>.ini，返回 {平台 key: parser}

    每个文件只能包含与文件名一致的 [platforms.<key>] 段：公共参数统一放在
    conf/config.ini，避免同一参数在两处各写一份。缺省文件表示该平台没有
    专属参数，全部使用公共参数与代码内默认值。
    """
    configs = {}
    if not os.path.isdir(CONF_DIR):
        return configs

    for name in sorted(os.listdir(CONF_DIR)):
        if not name.lower().endswith('.ini') or name.lower() == 'config.ini':
            continue
        key = name[:-4].lower()
        path = os.path.join(CONF_DIR, name)
        section = 'platforms.' + key
        parser = _new_parser()
        try:
            with open(path, encoding='utf-8') as handle:
                parser.read_file(handle)
        except (configparser.Error, OSError, UnicodeDecodeError) as exc:
            raise SystemExit('平台配置文件 {} 无法读取：{}'.format(path, exc))

        misplaced = [item for item in parser.sections() if item != section]
        if misplaced:
            raise SystemExit(
                '平台配置文件 {} 只应包含 [{}] 段，多余的段：{}\n'
                '公共参数请写到 {}'.format(
                    path, section, '、'.join(misplaced), CONFIG_PATH))
        if not parser.has_section(section):
            raise SystemExit(
                '平台配置文件 {} 缺少 [{}] 段（段名必须与文件名一致）'.format(
                    path, section))
        configs[key] = parser

    return configs


_parser = _new_parser()
_parser.read(_locate_config(), encoding='utf-8')
_platform_configs = _load_platform_configs()

# 公共配置只放共享项：平台专属段必须放到 conf/<平台 key>.ini
for _section in _parser.sections():
    if _section.startswith('platforms.') and _section != DEFAULT_SECTION:
        _key = _section.split('.', 1)[1]
        raise SystemExit(
            '公共配置 {} 不应包含平台专属段 [{}]，请把它移到 {}\n'
            '（平台专属配置只放在 conf/<平台 key>.ini）'.format(
                CONFIG_PATH, _section,
                os.path.join(CONF_DIR, _key + '.ini')))


# ---------------- 下载 ----------------

CONFIGURED_DOWNLOAD_DIR = _parser.get('download', 'download_dir', fallback='download/')
DOWNLOAD_TIMEOUT = _parser.getint('download', 'timeout', fallback=30)
MAX_RETRY = _parser.getint('download', 'max_retry', fallback=3)


def _parse_gap(raw, fallback):
    """把 "min,max" 解析成两个非负秒数；无效值回退"""
    try:
        parts = [part for part in re.split(r'[,，\s/\-~～]+', str(raw or '').strip())
                 if part]
        if len(parts) == 1:
            low = high = float(parts[0])
        elif len(parts) >= 2:
            low, high = float(parts[0]), float(parts[1])
        else:
            return fallback
        low, high = max(0.0, low), max(0.0, high)
        if high < low:
            low, high = high, low
        return low, high
    except (TypeError, ValueError):
        return fallback


WAIT_MIN, WAIT_MAX = _parse_gap(
    _parser.get('download', 'interval', fallback='0.5,1.5'),
    (0.5, 1.5))
# 流水线全程串行下载（篇与篇、篇内地址逐个处理），不提供并发数配置项


# ---------------- 网络 ----------------

HEADER = {}
for _key, _value in _parser.items('network.header'):
    if _key.strip():
        HEADER[_key.strip()] = _value.strip()
if not HEADER:
    HEADER.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36 Edg/157.0.0.0',
        'Accept': 'application/json, text/plain, */*',
    })

VERIFY_SSL = _parser.getboolean('network', 'verify_ssl', fallback=False)
SSL_CONTEXT = ssl.create_default_context() if VERIFY_SSL else ssl._create_unverified_context()


# ---------------- Web ----------------

HOST = _parser.get('web', 'host', fallback='127.0.0.1')
PORT = _parser.getint('web', 'port', fallback=5000)
PORT_RANGE = _parser.getint('web', 'port_range', fallback=10)

# 浏览器标签标题；配置留空时用这里的默认值
WEB_TITLE = _parser.get('web', 'title', fallback='').strip() or '批量下载器'


# ---------------- 平台（抓取 + 下载） ----------------

# 各平台共用的抓取参数默认值。这里只放与平台无关的通用项；平台专属参数
# 及其默认值由各自的适配层声明，经 platform_option() 原样读取。
_PLATFORM_DEFAULTS = {
    'headless': 'true',
    'profile_dir': '',
    'wait_login_seconds': '180',
    'max_scroll': '400',
    'idle_rounds': '8',
    'page_wait_seconds': '2.0',
    'page_load_timeout': '30',
    'month_days': '30',
    'browser_channel': '',
    'proxy': '',
    'timeout_ms': '30000',
    'following_max_scroll': '200',
    'following_limit': '0',
    'following_interval': '1.0',
    'referer': '',
    'accept': '',
    'live_cache_mb': '100',
    'live_segment_mb': '2048',
    'live_wait_seconds': '30',
    'live_max_duration': '0',
    'live_max_size_mb': '0',
    'live_reconnect_retry': '5',
    'live_reconnect_interval': '5.0',
    'live_progress_seconds': '30',
}


def platform_profile_dir(key):
    """某个平台默认的浏览器数据目录：<项目根>/.pw_profile/<平台 key>"""
    return os.path.join(PROFILE_ROOT, key)


def platform_option(key, option, default=''):
    """读取平台段的单个原始配置项；公用层不解释键的含义

    取值顺序：conf/<平台 key>.ini 的 [platforms.<key>] →
    公共配置的 [platform.common] → 调用方给的 default。
    旧版单文件配置的 [scrape] 段仍兼容读取（仅在没有该平台文件时生效）。
    平台专属参数的含义与默认值都由适配层自己掌握，core 只做透传。
    """
    parser = _platform_configs.get(key)
    if parser is not None:
        section = 'platforms.' + key
        if parser.has_option(section, option):
            return (parser.get(section, option) or '').strip()
    elif _parser.has_option('scrape', option):
        return (_parser.get('scrape', option) or '').strip()
    if _parser.has_option(DEFAULT_SECTION, option):
        return (_parser.get(DEFAULT_SECTION, option) or '').strip()
    return default


def platform_settings(key):
    """
    读取某个平台的通用参数

    取值顺序：平台文件 → 公共配置的 [platform.common] → 代码内默认值

    Returns:
        dict: profile_dir / headless / wait_login / max_scroll / idle_rounds /
              page_wait / page_load_timeout / month_days / browser_channel /
              proxy / timeout_ms / following_max_scroll / following_limit /
              following_interval / referer / accept /
              live_cache_mb / live_segment_mb / live_wait_seconds /
              live_max_duration / live_max_size_mb / live_reconnect_retry / live_reconnect_interval /
              live_progress_seconds
    """
    fallback = _PLATFORM_DEFAULTS

    def raw(option):
        return platform_option(key, option) or fallback[option]

    def number(option, minimum):
        try:
            value = int(raw(option) or fallback[option])
        except ValueError:
            value = int(fallback[option])
        return max(minimum, value)

    def flag(option):
        value = raw(option) or fallback[option]
        return value.strip().lower() in ('1', 'true', 'yes', 'on')

    def decimal(option, minimum):
        try:
            value = float(raw(option) or fallback[option])
        except ValueError:
            value = float(fallback[option])
        return max(minimum, value)

    # 留空时统一落到 .pw_profile/<平台 key>，新增平台无需额外配置
    profile_dir = raw('profile_dir') or platform_profile_dir(key)

    return {
        'profile_dir': profile_dir,
        'headless': flag('headless'),
        'wait_login': number('wait_login_seconds', 0),
        'max_scroll': number('max_scroll', 1),
        'idle_rounds': number('idle_rounds', 1),
        'page_wait': decimal('page_wait_seconds', 0.5),
        'page_load_timeout': decimal('page_load_timeout', 5.0),
        'month_days': number('month_days', 1),
        'browser_channel': raw('browser_channel') or None,
        'proxy': raw('proxy') or None,
        'timeout_ms': number('timeout_ms', 5000),
        'following_max_scroll': number('following_max_scroll', 1),
        'following_limit': number('following_limit', 0),
        'following_interval': decimal('following_interval', 0.0),
        'referer': raw('referer'),
        'accept': raw('accept'),
        'live_cache_mb': number('live_cache_mb', 1),
        'live_segment_mb': number('live_segment_mb', 0),
        'live_wait_seconds': number('live_wait_seconds', 5),
        'live_max_duration': number('live_max_duration', 0),
        'live_max_size_mb': number('live_max_size_mb', 0),
        'live_reconnect_retry': number('live_reconnect_retry', 0),
        'live_reconnect_interval': decimal('live_reconnect_interval', 0.0),
        'live_progress_seconds': number('live_progress_seconds', 1),
    }
