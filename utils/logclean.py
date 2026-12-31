'''日志清理（log clean）：把过期 / 没用的日志文件直接删掉，跨平台可用。

为什么单独一个模块：
  logarch 干的是【有损整理】（只留事件摘要、丢掉心跳行，然后重写原文件），
  这里干的是【整文件删除 / 清空】，两件事混在一起容易误伤。
  所以本模块只做文件级操作，绝不改写日志内容。

跨平台兼容（Windows / 桌面 Linux / Android-Termux 都要能跑）：
  · 只用 os + 标准库，不调用 rm / del / find 之类的外部命令
  · 路径全部走 utils.paths，中文路径靠原生 API（不拼 shell 字符串）
  · Windows 上被别的进程占着的文件删不掉（PermissionError）→ 自动退化成"截断成空"
  · 正在写入的文件（今天的会话日志、log start 的采集文件、usb_sink.log）
    绝不删除，只截断，避免把句柄写进"已删除的 inode"（POSIX）或删除直接失败（Windows）
  · 时间判断用 mtime + time.time()，不依赖 stat 的创建时间（Win/Linux 语义不同）

清理范围（全部限制在 logs/ 之内，越界的一律不碰）：
  logs/session-*.log  logs/collect-*.log  logs/errors.log[.1]
  logs/usb_sink.log[.1][.gz]  logs/*.log.gz  logs/*.tmp
  logs/archive/digest-*.log[.gz]
'''

import datetime
import os
import time

from utils import paths

LOG_DIR = paths.LOG_DIR
ARCHIVE_DIR = os.path.join(LOG_DIR, 'archive')
DAY = 86400.0

# archive 里的记账文件，删了会让"每天只整理一次"失效，始终保留
_KEEP_NAMES = ('.state.json',)
# 只有长得像日志的文件才动，别误删用户自己扔进 logs/ 的东西
_LOG_SUFFIX = ('.log', '.gz', '.tmp', '.bak', '.old', '.1')


# ------------------------------ 枚举 ------------------------------

def _looks_like_log(name):
    low = name.lower()
    if low in _KEEP_NAMES:
        return False
    if '.log' in low:                      # *.log / *.log.1 / *.log.1.gz ...
        return True
    for suf in ('.gz', '.tmp', '.bak', '.old'):
        if low.endswith(suf):
            return True
    return False


def _iter_files(root=None):
    """列出 logs/ 下所有日志文件（含 archive 子目录）。返回 dict 列表。"""
    root = root or LOG_DIR
    out = []
    if not os.path.isdir(root):
        return out
    for dirpath, dirnames, filenames in os.walk(root):
        in_archive = os.path.basename(dirpath) == 'archive'
        for name in filenames:
            if not _looks_like_log(name):
                continue
            p = os.path.join(dirpath, name)
            try:
                st = os.stat(p)
            except Exception:
                continue
            if not os.path.isfile(p):
                continue
            out.append({'path': p, 'name': name, 'size': st.st_size,
                        'mtime': st.st_mtime, 'archive': in_archive})
    out.sort(key=lambda f: f['mtime'])
    return out


def _active_paths():
    """正在写入的文件：只能截断，不能删。"""
    act = set()
    try:
        from utils import diag
        p = diag.collection_path()
        if p:
            act.add(os.path.abspath(p))
    except Exception:
        pass
    try:
        today = datetime.datetime.now().strftime('%Y%m%d')
        act.add(os.path.abspath(os.path.join(LOG_DIR, 'session-%s.log' % today)))
        act.add(os.path.abspath(os.path.join(LOG_DIR, 'usb_sink.log')))
    except Exception:
        pass
    return act


def _default_days():
    try:
        from utils import logarch
        return logarch.keep_days()
    except Exception:
        return 3


def _human(n):
    try:
        n = float(n)
    except Exception:
        return '-'
    for unit in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or unit == 'GB':
            return ('%.0f %s' % (n, unit)) if unit == 'B' else ('%.1f %s' % (n, unit))
        n /= 1024.0
    return '%.1f GB' % n


# ------------------------------ 单文件动作 ------------------------------

def _truncate(path):
    """把文件清空但保留文件本身（正在写入的句柄继续可用）。"""
    try:
        with open(path, 'wb'):
            pass
        return True
    except Exception:
        return False


def _disk_op(path):
    """删文件；删不掉（被占用 / 权限）就退化成清空。返回 (成功?, 方式)。"""
    try:
        os.remove(path)
        return True, 'deleted'
    except OSError:
        if _truncate(path):
            return True, 'truncated'
        return False, 'failed'
    except Exception:
        return False, 'failed'


def _gone(path):
    return (not os.path.exists(path)) or os.path.getsize(path) == 0


# ------------------------------ 清理 ------------------------------

def clean(everything=False, archive_only=False, days=None, dry=False,
          include_active=True):
    """执行清理，返回报告 dict（dry=True 时只算不动手）。

    everything   True = 全清（不看天数）；False = 只删超过保留天数的
    archive_only True = 只清 logs/archive/ 里的摘要归档
    days         保留天数（None = 用 logarch 的设置，默认 3）
    dry          只预览，不删
    include_active  False = 连正在写入的文件也跳过（默认 True：只清空内容）
    """
    days = _default_days() if days is None else max(1, int(days))
    now = time.time()
    cutoff = now - days * DAY
    files = _iter_files()
    active = _active_paths()

    rep = {'deleted': [], 'truncated': [], 'skipped': [], 'failed': [],
           'freed': 0, 'scanned': len(files), 'days': days, 'dry': dry,
           'everything': everything, 'archive_only': archive_only,
           'before': sum(f['size'] for f in files), 'after': 0,
           'dir': LOG_DIR}

    for f in files:
        p = os.path.abspath(f['path'])
        name = f['name'] if not f['archive'] else os.path.join('archive', f['name'])
        size = f['size']

        if archive_only and not f['archive']:
            rep['skipped'].append((name, size, '不在 archive/ 里'))
            continue
        if not everything and f['mtime'] >= cutoff:
            left = (f['mtime'] + days * DAY - now) / DAY
            rep['skipped'].append((name, size, '还在保留期内（剩 %.0f 天）' % max(left, 0)))
            continue
        if not include_active and p in active:
            rep['skipped'].append((name, size, '正在写入，已跳过'))
            continue

        if p in active:
            # 正在写：清空内容（句柄还在，后面照常记日志）
            if dry:
                rep['truncated'].append((name, size))
                rep['freed'] += size
                continue
            if _truncate(p):
                rep['truncated'].append((name, size))
                rep['freed'] += size
            else:
                rep['failed'].append((name, size, '被占用，清空可能失败'))
            continue

        if dry:
            rep['deleted'].append((name, size))
            rep['freed'] += size
            continue

        ok, how = _disk_op(p)
        if not ok:
            rep['failed'].append((name, size, '被占用且清空失败'))
        elif how == 'deleted' and _gone(p):
            rep['deleted'].append((name, size))
            rep['freed'] += size
        elif how == 'truncated' or _gone(p):
            rep['truncated'].append((name, size))
            rep['freed'] += size
        else:
            rep['failed'].append((name, size, '删除后文件仍在'))

    try:
        rep['after'] = sum(os.path.getsize(f['path'])
                           for f in _iter_files() if os.path.exists(f['path']))
    except Exception:
        rep['after'] = max(rep['before'] - rep['freed'], 0)
    return rep


# ------------------------------ 输出 ------------------------------

def print_report(rep, verbose=True):
    """把 clean() 的结果打印成命令面板。"""
    dry = rep.get('dry')
    print()
    print('=' * 58)
    print('🧹 日志清理%s' % ('（预览，未真正删除）' if dry else ''))
    print('=' * 58)
    if rep.get('everything'):
        scope = '清空全部日志'
    elif rep.get('archive_only'):
        scope = '只清摘要归档（logs/archive）'
    else:
        scope = '删除超过 %d 天的日志' % rep.get('days', 0)
    print('  范围     : %s' % scope)
    print('  日志目录 : %s' % rep.get('dir', LOG_DIR))
    print('  扫描到   : %d 个文件（共 %s）'
          % (rep.get('scanned', 0), _human(rep.get('before', 0))))
    print('-' * 58)

    def _dump(title, rows, show_note):
        if not rows:
            return
        print('  %s（%d）' % (title, len(rows)))
        for row in rows[:20]:
            if len(row) == 3:
                name, size, note = row
                print('    %-30s %9s  %s' % (name[:30], _human(size), note))
            else:
                name, size = row
                print('    %-30s %9s' % (name[:30], _human(size)))
        if len(rows) > 20:
            print('    …… 还有 %d 项' % (len(rows) - 20))

    _dump('已删除' if not dry else '将要删除', rep.get('deleted', []), False)
    _dump('已清空内容（正在写入，文件保留）' if not dry else '将清空内容（预览）',
          rep.get('truncated', []), False)
    if verbose:
        _dump('跳过', rep.get('skipped', []), True)
    _dump('失败', rep.get('failed', []), True)

    hit = len(rep.get('deleted', [])) + len(rep.get('truncated', []))
    if not hit and not rep.get('failed'):
        print('  没有需要清理的日志%s' % (
            '' if rep.get('everything') or rep.get('archive_only')
            else '（最近 %d 天的都保留）' % rep.get('days', 0)))
    print('-' * 58)
    print('  释放空间 : %s' % _human(rep.get('freed', 0)))
    print('  剩余日志 : %s' % _human(rep.get('after', 0)))
    print('-' * 58)
    if dry:
        print('  这是预览：确认无误后去掉 dry 再执行一次')
        print('  log clean           按保留天数删（log clean 7 临时改 7 天）')
        print('  log clean all       全清（正在写的只清空内容）')
    else:
        print('  log clean          按保留天数删（log clean 7 临时改 7 天）')
        print('  log clean all      全清    log clean archive  只清摘要归档')
        print('  log clean dry      只预览不删（如果不确定可以先看一眼）')
        print('  想留事件又省空间，用 log archive（整理成摘要，不丢异常）')
    print('=' * 58)
    print()
    return None
