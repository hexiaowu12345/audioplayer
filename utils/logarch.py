'''日志归档：把超过 N 天的日志压成每日摘要（只留事件 + 时间戳 + 次数）。

为什么不能只靠 gzip：gzip 是无损的，但 usb_sink.log 那种"每秒一行心跳"
压完还是不小。这里做的是【有损但可控】的整理：
  · 只保留事件（警告/恢复/自愈/收尾/看门狗/错误…），丢掉正常心跳
  · 完全相同的内容合并成一条，记「首次 ~ 末次 × 次数」
  · 按天汇总（用 int(时间戳 / 86400) 判断是哪一天），每天最多整理一次
  · 被整理掉的行从原文件里删掉（不是清空整个文件）
输出：logs/archive/digest-YYYYMMDD.log + .state.json
'''

import datetime
import gzip
import json
import os
import time

from utils import paths

ARCHIVE_DIR = os.path.join(paths.LOG_DIR, 'archive')
STATE_FILE = os.path.join(ARCHIVE_DIR, '.state.json')
DAY = 86400
DEFAULT_KEEP_DAYS = 3

KEEP_WORDS = (
    '[ 错误 ]', '错误', '失败', '异常', '恢复', '自愈', '警告', '[ 安全 ]',
    '[ 占用 ]', '[ 结束 ]', '[ 看门狗 ]', 'traceback', 'error', '断开', '超时',
    'timeout', 'refused', 'busy', 'no such device',
)


def _mkarch():
    try:
        os.makedirs(ARCHIVE_DIR, exist_ok=True)
    except Exception:
        pass


def keep_days():
    '''保留天数（settings.log_keep_days，默认 3）。'''
    try:
        from utils.storage import load_settings
        v = load_settings().get('log_keep_days')
        return max(1, min(365, int(v if v is not None else DEFAULT_KEEP_DAYS)))
    except Exception:
        return DEFAULT_KEEP_DAYS


def set_keep_days(d):
    d = max(1, min(365, int(d)))
    try:
        from utils.storage import save_settings
        save_settings({'log_keep_days': d})
    except Exception:
        pass
    return d


def _epoch_of(line, fallback=0.0):
    '''从一行日志里抽时间戳（抽不到返回 0）。

    支持：diag 的 "2026-12-11 21:44:57 [error] ..."、
    usb_sink 的 "===== 13:41:15 起播 | ..."（只有时分秒，按 fallback 那天算）
    '''
    if len(line) > 19 and line[4] == '-' and line[7] == '-' and line[10] == ' ':
        try:
            dt = datetime.datetime.strptime(line[:19], '%Y-%m-%d %H:%M:%S')
            return dt.timestamp()
        except Exception:
            pass
    if line.startswith('=====') and len(line) > 14:
        try:
            hh, mm, ss = line[6:14].split(':')
            d = datetime.date.fromtimestamp(fallback or time.time())
            dt = datetime.datetime(d.year, d.month, d.day, int(hh), int(mm), int(ss))
            return dt.timestamp()
        except Exception:
            pass
    return 0.0


def _is_event(line):
    low = line.lower()
    return any(w.lower() in low for w in KEEP_WORDS)


def _norm(line):
    '''归一化：去掉时间戳、压掉多余空白，用来判断是不是同一条内容。'''
    s = line
    if len(s) > 19 and s[4] == '-' and s[7] == '-' and s[10] == ' ':
        s = s[19:]
    s = ' '.join(s.split())
    return s[:160]


def _fmt(ts):
    try:
        return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return '?'


def _read_state():
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_state(d):
    _mkarch()
    try:
        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _archive_targets():
    out = []
    for name in ('errors.log', 'usb_sink.log'):
        p = os.path.join(paths.LOG_DIR, name)
        if os.path.isfile(p):
            out.append(p)
    try:
        for name in sorted(os.listdir(paths.LOG_DIR)):
            if name.startswith('session-') and name.endswith('.log'):
                out.append(os.path.join(paths.LOG_DIR, name))
    except Exception:
        pass
    return out


def _sink_day(path):
    '''usb_sink.log 里没有日期，只能按最后修改时间归到某一天。'''
    try:
        return int(os.path.getmtime(path) // DAY)
    except Exception:
        return int(time.time() // DAY)


def archive_file(path, cutoff_day, now=None):
    '''整理单个文件：比 cutoff_day 早的内容压成摘要，并从原文件里删掉。'''
    now = now if now is not None else time.time()
    base = os.path.basename(path)
    is_sink = base == 'usb_sink.log'
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            lines = f.readlines()
    except Exception:
        return None
    if not lines:
        return None

    keep_lines = []
    groups = {}
    dropped = 0
    archived = 0
    day_guess = _sink_day(path) if is_sink else int(now // DAY)

    last_ts = 0.0
    for line in lines:
        ts = _epoch_of(line, fallback=day_guess * DAY + 12 * 3600)
        if ts > 0:
            last_ts = ts
        else:
            # 没有时间戳的行（心跳、续行）沿用上一条带时间戳的：这样 usb_sink 里
            # 每首歌起播头后面的内容都能落到那首歌的时间段里，摘要里的时间才有意义
            ts = last_ts or (day_guess * DAY + 12 * 3600 if is_sink else 0)
        day = int(ts // DAY) if ts else day_guess
        if day >= cutoff_day:
            keep_lines.append(line)
            continue
        archived += 1
        if not _is_event(line):
            dropped += 1
            continue
        key = (day, _norm(line))
        g = groups.get(key)
        if g is None:
            groups[key] = [ts, ts, 1]
        else:
            g[1] = max(g[1], ts)
            g[2] += 1

    if not groups and not dropped:
        return {'kept': len(keep_lines), 'archived': 0, 'digest': 0, 'dropped': 0}

    _mkarch()
    by_day = {}
    for (day, norm), (first, last, cnt) in groups.items():
        by_day.setdefault(day, []).append((first, last, cnt, norm))
    written = 0
    for day, rows in by_day.items():
        dname = 'digest-%s.log' % datetime.date.fromtimestamp(day * DAY).strftime('%Y%m%d')
        dpath = os.path.join(ARCHIVE_DIR, dname)
        try:
            need_hdr = not os.path.exists(dpath) or os.path.getsize(dpath) == 0
            with open(dpath, 'a', encoding='utf-8') as f:
                if need_hdr:
                    f.write('# 日志摘要 %s（logarch 生成：只保留事件，正常日志已丢弃）\n'
                            % datetime.date.fromtimestamp(day * DAY).strftime('%Y-%m-%d'))
                f.write('## 来源 %s：归档 %d 行，丢弃正常内容 %d 行\n'
                        % (base, sum(r[2] for r in rows) + dropped, dropped))
                for first, last, cnt, norm in sorted(rows, key=lambda x: x[0]):
                    if cnt > 1:
                        f.write('%s ~ %s  x%d  %s\n'
                                % (_fmt(first), _fmt(last)[11:], cnt, norm))
                    else:
                        f.write('%s  %s\n' % (_fmt(first), norm))
            written += len(rows)
        except Exception:
            pass

    try:
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            f.writelines(keep_lines)
        os.replace(tmp, path)
    except Exception:
        pass

    return {'kept': len(keep_lines), 'archived': archived,
            'digest': written, 'dropped': dropped}


def archive_once(now=None, days=None, force=False):
    '''整理一次（按天判断，默认每天最多跑一次）。返回 (执行?, 说明, 明细)。'''
    now = now if now is not None else time.time()
    today = int(now // DAY)
    state = _read_state()
    if not force and int(state.get('last_run_day') or 0) >= today:
        return False, '今天已经整理过了喵', []
    days = keep_days() if days is None else int(days)
    cutoff_day = today - days
    details = []
    total_arch = 0
    for p in _archive_targets():
        try:
            r = archive_file(p, cutoff_day, now)
        except Exception as exc:
            details.append((os.path.basename(p), '出错: %r' % (exc,)))
            continue
        if not r:
            continue
        details.append((os.path.basename(p), r))
        total_arch += r.get('archived', 0)
    # 有文件被重写过就重开会话日志句柄（否则整理之后的事件会写进被换掉的 inode）
    if total_arch:
        try:
            from utils import diag
            diag.reopen_session()
        except Exception:
            pass
    state['last_run_day'] = today
    state['keep_days'] = days
    state['updated'] = _fmt(now)
    _write_state(state)
    note = ('已整理 %d 行（保留最近 %d 天）' % (total_arch, days)) if total_arch \
        else ('没有超过 %d 天的内容' % days)
    # 摘要文件 >=256KB 顺手 gzip（摘要本身很小，一般用不上）
    try:
        for name in os.listdir(ARCHIVE_DIR):
            if name.startswith('digest-') and name.endswith('.log'):
                fp = os.path.join(ARCHIVE_DIR, name)
                if os.path.getsize(fp) >= 256 * 1024:
                    with open(fp, 'rb') as fin, gzip.open(fp + '.gz', 'wb') as fout:
                        fout.write(fin.read())
                    open(fp, 'w').close()
    except Exception:
        pass
    return True, note, details


def summary():
    '''给命令面板用：归档目录、摘要文件、上次整理时间。'''
    _mkarch()
    files = []
    try:
        for name in sorted(os.listdir(ARCHIVE_DIR)):
            if name.startswith('digest-'):
                fp = os.path.join(ARCHIVE_DIR, name)
                files.append((name, os.path.getsize(fp)))
    except Exception:
        pass
    return {'dir': ARCHIVE_DIR, 'files': files, 'state': _read_state(),
            'keep_days': keep_days()}
