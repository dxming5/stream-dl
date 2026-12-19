# -*- coding: utf-8 -*-
"""
Web 入口模块
启动本地 Flask 服务；浏览器页面由用户自行打开

用法：
    python web_app.py
"""

import logging
import socket

from core import config, paths
from core.utils import configure_encoding


def find_free_port(host, start, span=None):
    """在 [start, start+span) 区间内寻找可用端口"""
    span = span or config.PORT_RANGE
    for offset in range(span):
        port = start + offset
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise OSError('端口 {}~{} 均被占用，请修改 conf/config.ini 中的 port'.format(
        start, start + span - 1))


def main():
    """启动服务；只打印地址，不自动打开浏览器"""
    configure_encoding()

    try:
        from web.app import create_app
    except ImportError:
        raise SystemExit('缺少 Flask 依赖，请先执行：pip install -r requirements.txt')

    app = create_app()
    port = find_free_port(config.HOST, config.PORT)
    url = 'http://{}:{}'.format(config.HOST, port)

    print('  下载目录：{}'.format(paths.download_root()))
    print('  Web 地址：{}  （Ctrl+C 退出，请手动在浏览器打开）'.format(url))

    # 关闭 Werkzeug 的逐请求访问日志（前端高频轮询会刷屏），仅保留警告/错误
    logging.getLogger('werkzeug').setLevel(logging.WARNING)

    # 已移除 threading.Timer(1.0, lambda: webbrowser.open(url)).start()：
    # 自动打开浏览器会唤起/激活浏览器窗口并把系统焦点带到最前。
    app.run(host=config.HOST, port=port, threaded=True, debug=False, use_reloader=False)


if __name__ == '__main__':
    main()
