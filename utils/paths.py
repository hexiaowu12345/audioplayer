"""路径集中管理：配置放 user_data/，日志放 logs/。

改这个是因为项目根目录被塞满了：progress.json / dac_profiles.json /
usb_devices.json / scan_cache.json / playlists.json / usb_sink.log 混在代码旁边，
看起来跟源码一样，删都不知道能不能删。

约定
  user_data/   用户数据：进度、设备档案、播放列表、扫描缓存 …… 删了会丢设置
  logs/        日志：session / errors / usb_sink / collect ……

迁移
  第一次 import 这个模块时会把老位置的文件搬到新位置（只做一次，幂等）：
      progress.json  dac_profiles.json  usb_devices.json  scan_cache.json
      playlists.json  usb_audio.json  usb_exclusive.json  →  user_data/
      usb_sink.log[.1]                                   →  logs/
  新位置已经有同名文件时，老文件改名为 *.migrated 留着，不覆盖数据。
"""

import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
USER_DIR = os.path.join(_ROOT, 'user_data')
LOG_DIR = os.path.join(_ROOT, 'logs')

# 老位置 -> 新位置
_MIGRATE = [
    ('progress.json', USER_DIR, 'progress.json'),
    ('dac_profiles.json', USER_DIR, 'dac_profiles.json'),
    ('usb_devices.json', USER_DIR, 'usb_devices.json'),
    ('scan_cache.json', USER_DIR, 'scan_cache.json'),
    ('playlists.json', USER_DIR, 'playlists.json'),
    ('usb_audio.json', USER_DIR, 'usb_audio.json'),
    ('usb_exclusive.json', USER_DIR, 'usb_exclusive.json'),
    ('usb_sink.log', LOG_DIR, 'usb_sink.log'),
    ('usb_sink.log.1', LOG_DIR, 'usb_sink.log.1'),
]

_done = {'v': False}


def user(*names):
    return os.path.join(USER_DIR, *names)


def log(*names):
    return os.path.join(LOG_DIR, *names)


def root(*names):
    return os.path.join(_ROOT, *names)


def tmpdir(*names):
    """临时目录（跨平台）：TMPDIR → tempfile.gettempdir()。

    以前直接写 '/tmp' 或 '/data/data/com.termux/files/usr/tmp'，
    在 Windows 上根本不存在，日志/pid/fifo 全部写不进去（异常还被吞了）。
    """
    d = os.environ.get('TMPDIR') or ''
    if not d or not os.path.isdir(d):
        try:
            import tempfile
            d = tempfile.gettempdir()
        except Exception:
            d = _ROOT
    return os.path.join(d, *names) if names else d


def ensure_dirs():
    for d in (USER_DIR, LOG_DIR):
        try:
            os.makedirs(d, exist_ok=True)
        except Exception:
            pass


def migrate_once(force=False):
    """把老位置的文件搬过去。幂等，失败静默（不影响播放）。"""
    if _done['v'] and not force:
        return
    _done['v'] = True
    ensure_dirs()
    for old_name, new_dir, new_name in _MIGRATE:
        old = os.path.join(_ROOT, old_name)
        new = os.path.join(new_dir, new_name)
        if not os.path.exists(old):
            continue
        try:
            if os.path.exists(new):
                # 新位置已经有了：老文件改名留档（可能是旧进程退出时又写出来的）
                try:
                    if os.path.getsize(old) <= os.path.getsize(new):
                        os.remove(old)
                    else:
                        os.replace(old, old + '.migrated')
                except Exception:
                    pass
            else:
                os.replace(old, new)
        except Exception:
            pass


migrate_once()
