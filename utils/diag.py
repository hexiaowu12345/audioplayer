"""诊断与日志采集：给 issue 用的现场包。

三条线：
  1. 常驻时间线：内存环形缓冲（最近 500 条），进程退出就没，但导出时带走
  2. 会话日志：logs/session-YYYYMMDD.log 一直写，超过 2MB 滚动一次
  3. 采集模式：log start 之后额外写 logs/collect-*.log
     用户复现问题 -> log stop -> report 打包，日志量可控、时间段明确

report 生成 zip 内含：
  summary.txt   一页纸：版本/平台/设备/DAC/设置/采集时间段
  timeline.log  内存时间线（含用户敲的命令）
  errors.log    所有异常与堆栈
  usb_sink.log / engine.log / session.log  最近若干行
  config/*.json 脱敏后的 progress.json / dac_profiles.json
  repro.txt     给用户手写复现步骤的模板
"""

import datetime
import json
import os
import sys
import threading
import traceback
from collections import deque

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(_ROOT, 'logs')
SESSION_FILE = os.path.join(LOG_DIR, 'session-%s.log')
ERROR_FILE = os.path.join(LOG_DIR, 'errors.log')
MAX_SESSION = 2 * 1024 * 1024

_LOCK = threading.Lock()
_TIMELINE = deque(maxlen=500)
_STATE = {'collect_fp': None, 'collect_path': None, 'started': None, 'errors': 0}
_SESSION_FP = None


def _now():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _mklogdir():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
    except Exception:
        pass


def _session_fp():
    global _SESSION_FP
    if _SESSION_FP is not None:
        return _SESSION_FP
    _mklogdir()
    path = SESSION_FILE % datetime.datetime.now().strftime('%Y%m%d')
    try:
        if os.path.exists(path) and os.path.getsize(path) > MAX_SESSION:
            try:
                os.replace(path, path + '.1')
            except Exception:
                pass
        _SESSION_FP = open(path, 'a', encoding='utf-8', errors='ignore')
    except Exception:
        _SESSION_FP = None
    return _SESSION_FP


def redact(text):
    s = str(text)
    try:
        home = os.path.expanduser('~')
    except Exception:
        home = ''
    pairs = [(home, '$HOME'), ('/storage/emulated/0', '/sdcard'),
             ('/data/data/com.termux/files/usr/tmp', '$TMPDIR')]
    for a, b in pairs:
        if a:
            s = s.replace(a, b)
    return s


def event(kind, msg):
    """记一条时间线事件（同时进内存与会话日志）。"""
    line = '%s [%s] %s' % (_now(), kind, redact(msg))
    with _LOCK:
        _TIMELINE.append(line)
        fp = _session_fp()
        if fp:
            try:
                fp.write(line + '\n')
                fp.flush()
            except Exception:
                pass
        cp = _STATE.get('collect_fp')
        if cp:
            try:
                cp.write(line + '\n')
                cp.flush()
            except Exception:
                pass
    return line


def error(exc=None, where=''):
    """记一条异常（含堆栈），同时进 errors.log。"""
    _STATE['errors'] = int(_STATE.get('errors') or 0) + 1
    if exc is not None:
        tb = ''.join(traceback.format_exception(type(exc), exc,
                                                exc.__traceback__))
        desc = str(exc)
    else:
        tb = traceback.format_exc()
        desc = ''
    head = '%s [error] %s %s' % (_now(), where or '-', desc)
    with _LOCK:
        _TIMELINE.append(redact(head))
        _mklogdir()
        try:
            with open(ERROR_FILE, 'a', encoding='utf-8', errors='ignore') as f:
                f.write('\n' + '=' * 60 + '\n')
                f.write(redact(head) + '\n')
                f.write(redact(tb) + '\n')
        except Exception:
            pass
        cp = _STATE.get('collect_fp')
        if cp:
            try:
                cp.write(redact(head) + '\n' + redact(tb) + '\n')
                cp.flush()
            except Exception:
                pass
    return head


def collection_active():
    return _STATE.get('collect_fp') is not None


def collection_path():
    return _STATE.get('collect_path')


def start_collection():
    if collection_active():
        return False, collection_path()
    _mklogdir()
    path = os.path.join(LOG_DIR, 'collect-%s.log'
                        % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
    try:
        fp = open(path, 'a', encoding='utf-8', errors='ignore')
    except Exception as exc:
        return False, str(exc)
    _STATE['collect_fp'] = fp
    _STATE['collect_path'] = path
    _STATE['started'] = _now()
    event('collect', '开始采集 -> %s' % path)
    return True, path


def stop_collection():
    if not collection_active():
        return False, None
    event('collect', '结束采集')
    try:
        _STATE['collect_fp'].close()
    except Exception:
        pass
    _STATE['collect_fp'] = None
    path = _STATE.get('collect_path')
    _STATE['collect_path'] = None
    return True, path


def install_hooks():
    """未捕获异常写进 errors.log（主线程 + 子线程）。

    注意：钩子不吞异常，原行为不变，只是落一份证据。
    """
    def _hook(exc_type, exc, tb):
        try:
            error(exc, 'uncaught')
            sys.stderr.write('\n[日志] 已记录这次异常：%s\n' % ERROR_FILE)
            sys.stderr.write('[日志] 输入 log start 可重开采集，report 生成诊断包\n')
        except Exception:
            pass
        if issubclass(exc_type, KeyboardInterrupt):
            return
        sys.__excepthook__(exc_type, exc, tb)

    sys.excepthook = _hook
    try:
        threading.excepthook = lambda args: _hook(args.exc_type, args.exc_value,
                                                  args.exc_traceback)
    except Exception:
        pass
    return True


def timeline_text(n=500):
    with _LOCK:
        items = list(_TIMELINE)[-int(n):]
    return '\n'.join(items) if items else '(empty)'


def _tail(path, max_lines=2000, max_bytes=512 * 1024):
    try:
        size = os.path.getsize(path)
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
                f.readline()
            lines = f.readlines()
        return redact(''.join(lines[-int(max_lines):]))
    except Exception:
        return ''


def _summary(meta=None):
    lines = []
    try:
        from utils import usbdac
        ver = getattr(usbdac, 'VERSION', '?')
    except Exception:
        ver = '?'
    lines.append('AudioPlayer 诊断摘要')
    lines.append('生成时间: %s' % _now())
    lines.append('版本    : %s' % ver)
    lines.append('Python  : %s' % sys.version.split()[0])
    lines.append('平台    : %s' % sys.platform)
    try:
        from utils import scancache
        d = scancache.device_identity()
        lines.append('设备    : %s %s %s (%s)'
                     % (d.get('platform'), d.get('manufacturer'),
                        d.get('model'), d.get('device')))
        lines.append('存储    : %.1f GB' % (int(d.get('storage_bytes') or 0) / 1024 ** 3))
    except Exception:
        pass
    try:
        from utils import usbdac, dacprofiles
        cfg = usbdac.load_config()
        key = usbdac.current_dac_key()
        st = dacprofiles.get_settings(key)
        lines.append('独占    : %s / force=%s / 设备=%s'
                     % ('开' if cfg.get('enabled') else '关',
                        usbdac.get_force(), usbdac.pick_device() or '-'))
        lines.append('DAC     : %s %s' % (key or '-', usbdac.current_dac_name() or ''))
        lines.append('档位    : %s / URB %s / 提前 %s ms'
                     % (st.get('usb_micro_level'), st.get('usb_urb_count'),
                        st.get('usb_lead_ms')))
        lines.append('采样率  : %s / 音量 %s%% / 重采样截止 %s%%'
                     % ((('%d Hz' % usbdac.get_rate_lock()) if usbdac.get_rate_lock()
                         else '跟随源'), st.get('usb_volume_pct', 40),
                        usbdac.get_resample_cutoff()))
    except Exception as exc:
        lines.append('USB 信息读取失败: %s' % exc)
    lines.append('采集    : %s' % (('进行中 ' + str(collection_path()))
                                   if collection_active() else '未开启'))
    if meta:
        for k, v in meta.items():
            lines.append('%s: %s' % (k, v))
    return '\n'.join(lines)


def build_report(out_dir=None, extra_note=''):
    """把现场信息打成一个 zip，返回 (path, summary_text)。"""
    import zipfile
    _mklogdir()
    ts = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    name = 'audioplayer-report-%s.zip' % ts
    cands = [out_dir, '/sdcard/Download', '/sdcard/下载', LOG_DIR]
    dest = None
    for d in cands:
        if not d:
            continue
        try:
            os.makedirs(d, exist_ok=True)
            probe = os.path.join(d, '.diag_probe')
            with open(probe, 'w') as f:
                f.write('x')
            os.remove(probe)
            dest = d
            break
        except Exception:
            continue
    dest = dest or LOG_DIR
    path = os.path.join(dest, name)
    summary = _summary({'采集文件': collection_path() or '-',
                        '错误条数': _STATE.get('errors', 0)})

    files = {}
    files['summary.txt'] = summary + '\n'
    files['timeline.log'] = timeline_text()
    files['repro.txt'] = (
        '请在这里写：\n'
        '1) 当时在放什么（哪首歌/哪个列表）\n'
        '2) 做了什么操作\n'
        '3) 期望是什么、实际是什么\n'
        '4) 能不能稳定复现\n\n'
        '（本文件会随诊断包一起上传，可以随意编辑）\n')

    for label, src in (('errors.log', ERROR_FILE),
                       ('usb_sink.log', os.path.join(_ROOT, 'usb_sink.log')),
                       ('engine.log', os.path.join(
                           os.environ.get('TMPDIR') or '/tmp',
                           'audioplayer_engine.log')),
                       ('mpv.log', os.path.join(
                           os.environ.get('TMPDIR') or '/tmp',
                           'audioplayer_last.log'))):
        txt = _tail(src)
        if txt:
            files[label] = txt

    sp = collection_path()
    if sp and os.path.exists(sp):
        files['collect.log'] = _tail(sp, 5000)

    _mklogdir()
    for label, src in (('config/progress.json', os.path.join(_ROOT, 'progress.json')),
                       ('config/dac_profiles.json',
                        os.path.join(_ROOT, 'dac_profiles.json'))):
        try:
            if label.endswith('progress.json'):
                d = json.load(open(src, encoding='utf-8'))
                d.pop('resume', None)          # 进度里是路径，脱敏后意义不大
            else:
                d = json.load(open(src, encoding='utf-8'))
            files[label] = redact(json.dumps(d, ensure_ascii=False, indent=2))
        except Exception:
            pass

    try:
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as z:
            for n, body in files.items():
                z.writestr(n, body)
    except Exception as exc:
        return None, '打包失败：%s' % exc
    return path, summary
