"""独占输出后端（三平台同一套设置和命令，实现机制不同）

    Android / Termux : termux-usb + usbfs 等时流（tools/usbsink.c）
                       —— 绕过 AudioFlinger，直接对 USB 声卡发包
    桌面 Linux : ALSA hw: 直通（mpv --ao=alsa --audio-device=alsa/hw:N,0）
                       —— 绕过 PulseAudio/PipeWire 混音，直接抢硬件
    Windows          : WASAPI 独占（mpv --ao=wasapi --audio-exclusive=yes）
                       —— 绕过 Windows 混音器（Audio Engine）

三者共用同一份设置与命令：
    usb on / usb off / usbprobe / usblist / usbuse / perfect / vol
设置存在 progress.json 的 settings 里（ex_enabled / ex_backend / ex_device ...）。
"""

import os
import re
import sys
import shutil
import subprocess

_TERMUX = 'termux'
_ALSA = 'alsa'
_WASAPI = 'wasapi'
_NONE = 'none'


# ==================== 后端识别 ====================
def _is_termux():
    return (sys.platform.startswith('android')
            or 'com.termux' in os.environ.get('PREFIX', ''))


def detect_backend():
    """当前机器该用哪个后端。"""
    if _is_termux():
        return _TERMUX
    if sys.platform.startswith('win'):
        return _WASAPI
    if sys.platform in ('linux', 'linux2'):
        return _ALSA
    if sys.platform == 'darwin':
        return _NONE          # macOS 要用 CoreAudio 独占，暂不支持
    return _NONE


def backend_note(backend=None):
    b = backend or detect_backend()
    return {
        _TERMUX: 'Termux/usbfs 独占（绕过 AudioFlinger）',
        _ALSA: 'ALSA hw: 直通（绕过 PulseAudio/PipeWire）',
        _WASAPI: 'WASAPI 独占（绕过 Windows 混音器）',
    }.get(b, '当前平台不支持独占输出')


def mpv_path():
    r"""找 mpv：先 PATH，再按 ffplay/ffprobe 所在的那几个目录找。

    为什么不能只 shutil.which('mpv')：Windows 上大家通常把 ffmpeg/mpv 一起解到一个
    固定目录（core/config.py 里 ffplay / ffprobe 的默认路径就是
    C:\终端\python\tools\AudioTools\），那个目录不在 PATH 里 ——
    which('ffplay') 因为 config 里写死了路径所以找得到，which('mpv') 却找不到，
    于是出现"播放器有（显示用的是 ffplay.exe）、独占却说缺 mpv"这种自相矛盾的提示。
    """
    win = sys.platform.startswith('win') or os.name == 'nt'
    names = ('mpv.exe', 'mpv.com', 'mpv') if win else ('mpv',)
    for name in names:
        q = shutil.which(name)
        if q:
            return q
    dirs = []
    try:
        from core import config as _cfg
        for base in (getattr(_cfg, '_DEFAULT_FFPLAY', None),
                     getattr(_cfg, 'FFPLAY_PATH', None),
                     getattr(_cfg, 'FFPROBE_PATH', None)):
            if base:
                dirs.append(os.path.dirname(base))
    except Exception:
        pass
    try:
        from utils import paths as _paths
        dirs.append(_paths.root('tools'))
        dirs.append(_paths.root('bin'))
    except Exception:
        pass
    try:
        dirs.append(os.path.dirname(sys.executable or ''))
    except Exception:
        pass
    seen = set()
    for d in dirs:
        if not d or d in seen:
            continue
        seen.add(d)
        for name in names:
            for cand in (os.path.join(d, name), os.path.join(d, 'mpv', name)):
                try:
                    if os.path.isfile(cand):
                        return cand
                except Exception:
                    continue
    return None


def available():
    """独占输出能不能用。返回 (bool, 原因)。"""
    b = detect_backend()
    if b == _TERMUX:
        from utils import usbdac
        return usbdac.usb_supported()
    if b in (_ALSA, _WASAPI):
        if not mpv_path():
            return False, ('缺少 mpv（独占输出需要 mpv，不是 ffplay）：PATH 里没有，'
                           'ffplay/ffprobe 所在目录里也没有。把 mpv.exe 放进 PATH，'
                           '或者跟 ffmpeg/ffplay 放同一个目录即可')
        return True, 'ok'
    if sys.platform == 'darwin':
        return False, 'macOS 需要 CoreAudio 独占，暂未实现'
    return False, '当前平台不支持独占输出'


# ==================== 设置读写 ====================
def _st():
    from utils.storage import load_settings
    return load_settings()


def _patch(d):
    from utils.storage import save_settings
    return save_settings(d)


def get_config():
    """独占输出的当前配置；未开启或后端不可用返回 None。"""
    st = _st()
    if not st.get('ex_enabled'):
        return None
    ok, why = available()
    if not ok:
        return None
    b = st.get('ex_backend') or detect_backend()
    if b != detect_backend():      # 换了系统，旧后端设置不适用
        b = detect_backend()
    return {'enabled': True, 'backend': b,
            'device': st.get('ex_device') or '',
            'mixer': st.get('ex_mixer') or ''}


def save_config(enabled, device=None, mixer=None):
    patch = {'ex_enabled': bool(enabled), 'ex_backend': detect_backend()}
    if device is not None:
        patch['ex_device'] = device
    if mixer is not None:
        patch['ex_mixer'] = mixer
    return _patch(patch)


# ==================== 设备枚举（mpv 后端） ====================
_DEV_RE = re.compile(r"^\s*'([^']+)'\s*\(([^)]*)\)\s*$")

def _run_text(cmd, timeout=15, env=None):
    r"""跑外部命令，返回它的输出文本（一律按 UTF-8 解码，解不出就替换掉）。

    为什么不用 text=True：那会用本地代码页解码（中文 Windows 是 cp936），
    而 mpv / ffprobe 吐的是 UTF-8 —— 设备名里带中文就直接 UnicodeDecodeError，
    被上层 except 吞掉 → list_mpv_devices 永远"枚举不到设备"，
    表现出来就是 usb on 说找不到 DAC、probe 说探测失败，而 sys-compat 却一片 OK。
    """
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    except Exception:
        return ''
    raw = (r.stdout or b'') + (r.stderr or b'')
    if isinstance(raw, str):        # 万一以后有人又加回 text=True
        return raw
    return raw.decode('utf-8', 'replace')


def _wasapi_devices_via_pycaw():
    """mpv 一个 wasapi 设备都列不出来时的兜底：直接用 pycaw 枚举 Windows 播放端点。

    pycaw 给的端点 id 形如 {0.0.0.00000000}.{guid}，而 mpv 的 wasapi 设备 id
    正好是 "wasapi/" + 它 —— 拼起来就能直接喂给 mpv --audio-device。
    只在 mpv 空手而归时才用（正常情况还是听 mpv 自己列的，最准）。
    """
    if not sys.platform.startswith('win'):
        return []
    try:
        from pycaw.pycaw import AudioUtilities
    except Exception:
        return []
    out = []
    try:
        items = AudioUtilities.GetAllDevices()
    except Exception:
        return []
    for it in items:
        eid = str(getattr(it, 'id', '') or '')
        name = str(getattr(it, 'FriendlyName', '') or '')
        if not eid or not name:
            continue
        low = name.lower()
        if any(w in low for w in ('microphone', '麦克风', 'input', 'line in', '立体声混音')):
            continue
        out.append(('wasapi/' + eid, name))
    return out


def list_mpv_devices(backend=None):
    """解析 mpv --audio-device=help，返回 [(id, 说明)]。"""
    b = backend or detect_backend()
    mpv = mpv_path()
    if not mpv or b not in (_ALSA, _WASAPI):
        return []
    out = _run_text([mpv, '--audio-device=help'], 15)
    if not out:
        return []
    devs = []
    for line in out.splitlines():
        m = _DEV_RE.match(line)
        if not m:
            continue
        did, desc = m.group(1), m.group(2).strip()
        if b == _ALSA:
            if did.startswith('alsa/') and ('hw:' in did or 'CARD=' in did):
                devs.append((did, desc))
        else:
            if did.startswith('wasapi/') or did == 'wasapi':
                devs.append((did, desc))
    if not devs and b == _WASAPI:
        devs = _wasapi_devices_via_pycaw()
    return devs


# 猜"哪一个是外接 DAC"用的关键词，分两档：
#   强特征（名字里就写着 USB / DAC）：先认这些
#   弱特征（扬声器 / 耳机 / SPDIF）：Windows 上板载也用这套名字，
#     所以只在没有强特征命中时才用，免得把 USB DAC 让给内置喇叭
_USB_STRONG = ('usb', 'dac', 'xmos', 'cx31993', 'uac', '声卡')
_USB_HINTS = _USB_STRONG + ('speaker', 'headphone', '耳机', '扬声器',
                            '数字输出', 'spdif')


def guess_device(devs):
    """在设备列表里猜哪一个是外接 DAC，猜不到就返回第一个。"""
    if not devs:
        return None
    for hints in (_USB_STRONG, _USB_HINTS):
        for did, desc in devs:
            text = (did + ' ' + desc).lower()
            if any(h in text for h in hints):
                return did
    return devs[0][0]

def probe_report():
    """桌面后端的"探测"：mpv / 后端 / 设备列表 / 硬件音量。返回 (ok, 文本)。

    对应 Termux 那边的 usbdac.probe()（那套是读 USB 描述符拓扑，桌面上没意义）。
    """
    b = detect_backend()
    mpv = mpv_path()
    ok, why = available()
    lines = []
    lines.append('后端      : %s' % backend_note(b))
    lines.append('mpv       : %s' % (mpv or '没找到（独占需要 mpv，不是 ffplay）'))
    if mpv:
        ver = [x for x in _run_text([mpv, '--version'], 10).splitlines() if x.strip()]
        lines.append('mpv 版本  : %s' % (ver[0] if ver else '未知'))
    lines.append('独占可用  : %s' % ('是' if ok else '否 —— %s' % why))
    devs = list_mpv_devices(b)
    if devs:
        lines.append('可用设备  : %d 个' % len(devs))
        for i, (did, desc) in enumerate(devs, 1):
            lines.append('   %d) %s  (%s)' % (i, did, desc))
    else:
        lines.append('可用设备  : 没枚举到（%s 没有列出直通设备）'
                     % ('wasapi' if b == _WASAPI else 'alsa/hw:'))
    cur = (get_config() or {}).get('device') or ''
    lines.append('当前选中  : %s' % (cur or '（未指定，播放时用默认设备）'))
    okh, whyh = hw_volume_supported()
    lines.append('硬件音量  : %s' % (whyh if okh else '不可用 —— %s' % whyh))
    lines.append('提示      : 设备要自己挑就 usblist 看编号，usbuse <编号> 定下来')
    return ok, '\n'.join(lines)


# ==================== mpv 参数（非 Termux 后端） ====================
def mpv_args(perfect=False, rate=0, bits=0):
    """给 mpv 的独占参数。返回 [] 表示不加（保持默认输出）。"""
    cfg = get_config()
    if not cfg:
        return []
    b = cfg['backend']
    if b not in (_ALSA, _WASAPI):
        return []
    args = []
    if b == _ALSA:
        args.append('--ao=alsa')
        if cfg.get('device'):
            args.append('--audio-device=%s' % cfg['device'])
    else:
        args.append('--ao=wasapi')
        args.append('--audio-exclusive=yes')
        if cfg.get('device'):
            args.append('--audio-device=%s' % cfg['device'])
    if perfect:
        # 极致完美输出：位深强制 32bit 送出、采样率锁到源文件的采样率，避免重采样
        args.append('--audio-format=s32')
        if rate:
            args.append('--audio-samplerate=%d' % int(rate))
    # 桌面也吃这两项：采样率锁、音频缓冲。
    # （Android 的 URB / 微帧档位在桌面没有对应物，由系统音频栈负责排包）
    try:
        from utils import usbdac
        lock = usbdac.get_rate_lock()
        if lock and not (perfect and rate):
            args.append('--audio-samplerate=%d' % int(lock))
        try:
            buf = float(usbdac._settings().get('audio_buffer_sec') or 0)
        except Exception:
            buf = 0.0
        if buf > 0:
            args.append('--audio-buffer=%.2f' % buf)
    except Exception:
        pass
    return args


# ==================== 硬件音量 ====================
def hw_volume_supported():
    """(是否支持硬件音量, 说明)。Termux 走 usbsink，Linux 走 amixer，Windows 不支持。"""
    b = detect_backend()
    if b == _TERMUX:
        return True, 'UAC2 Feature Unit'
    if b == _ALSA:
        if shutil.which('amixer'):
            return True, 'ALSA mixer（amixer）'
        return False, '缺少 amixer（pkg install alsa-utils）'
    if b == _WASAPI:
        iface, why = _windows_endpoint()
        if iface is None:
            return False, why
        return True, 'Windows 端点音量（pycaw）'
    return False, '当前平台不支持硬件音量'


_WASAPI_VOL = {'ok': None, 'iface': None, 'why': ''}


def _windows_endpoint(cache=True):
    """取 Windows 默认播放设备的 IAudioEndpointVolume。

    需要 pycaw（pip install pycaw comtypes）。拿不到就返回 (None, 原因)。
    """
    if cache and _WASAPI_VOL['ok'] is not None:
        return _WASAPI_VOL['iface'], _WASAPI_VOL['why']
    if not sys.platform.startswith('win'):
        _WASAPI_VOL.update(ok=False, iface=None, why='不是 Windows 平台')
        return None, _WASAPI_VOL['why']
    try:
        from ctypes import cast, POINTER
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
    except Exception as exc:
        why = '没装 pycaw（Windows 上执行 pip install pycaw comtypes）：%s' % exc
        _WASAPI_VOL.update(ok=False, iface=None, why=why)
        return None, why
    try:
        spk = AudioUtilities.GetSpeakers()
        ep = getattr(spk, 'EndpointVolume', None)      # pycaw >= 0.3 的写法
        if ep is None:                                  # 老版本 pycaw 的写法
            act = spk.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            ep = cast(act, POINTER(IAudioEndpointVolume))
        _WASAPI_VOL.update(ok=True, iface=ep, why='ok')
        return ep, 'ok'
    except Exception as exc:
        why = 'pycaw 初始化失败：%r' % exc
        _WASAPI_VOL.update(ok=False, iface=None, why=why)
        return None, why


def _alsa_card_of(device):
    """从 alsa/hw:1,0 或 alsa/hw:CARD=xxx 里抠出卡号。"""
    if not device:
        return None
    m = re.search(r'hw[=:]', device)
    tail = device[m.end():] if m else ''
    m2 = re.match(r'(\d+)', tail)
    return m2.group(1) if m2 else None


def alsa_volume_controls(card):
    """列出某张声卡上可调的播放音量控件名。"""
    try:
        out = _run_text(['amixer', '-c', str(card), 'scontrols'], 10)
    except Exception:
        return []
    names = []
    for line in out.splitlines():
        m = re.search(r"Simple mixer control '([^']+)'", line)
        if m:
            names.append(m.group(1))
    return names


def set_hw_volume(pct, cfg=None):
    """硬件音量：目前能做的只有桌面 Linux 的 ALSA mixer。返回 (ok, 说明)。"""
    cfg = cfg or get_config() or {}
    b = detect_backend()
    if b == _TERMUX:
        return False, 'Termux 的硬件音量由 usbsink 直接改 UAC2，不走这里'
    if b == _WASAPI:
        iface, why = _windows_endpoint()
        if iface is None:
            return False, why
        pct = max(0, min(100, int(pct)))
        try:
            iface.SetMasterVolumeLevelScalar(pct / 100.0, None)
            return True, 'Windows 端点音量 -> %d%%' % pct
        except Exception as exc:
            return False, 'pycaw 设置失败：%r' % exc
    card = _alsa_card_of(cfg.get('device'))
    if card is None:
        return False, '没指定 ALSA 声卡（先用 usbuse 选设备）'
    ctl = cfg.get('mixer') or ''
    if not ctl:
        cands = alsa_volume_controls(card)
        for want in ('PCM', 'Master', 'Speaker', 'Headphone'):
            for c in cands:
                if c.lower() == want.lower():
                    ctl = c
                    break
            if ctl:
                break
        if not ctl and cands:
            ctl = cands[0]
    if not ctl:
        return False, '这张声卡没有可调音量控件'
    pct = max(0, min(100, int(pct)))
    try:
        r = subprocess.run(['amixer', '-c', card, 'sset', ctl, '%d%%' % pct],
                           capture_output=True, timeout=10)
        r.stderr = (r.stderr or b'').decode('utf-8', 'replace')
        return (r.returncode == 0), ('%s -> %d%%' % (ctl, pct) if r.returncode == 0
                                     else (r.stderr or '').strip()[:80])
    except Exception as exc:
        return False, repr(exc)


# ==================== 摘要 ====================
def summary_line():
    from utils import usbdac
    cfg = get_config()
    if not cfg:
        return '系统默认输出（走系统混音器）'
    b = cfg['backend']
    if b == _TERMUX:
        return usbdac.summary_line()
    mode = '32bit 直送' if usbdac.perfect_enabled() else '位深跟随源文件'
    vol = ('硬件音量 %d%%' % usbdac.volume_percent()) if usbdac.get_volume_mode() == 'hw' \
          else ('软件音量 %d%%' % usbdac.volume_percent())
    return '%s %s / %s / %s' % (backend_note(b), cfg.get('device') or '默认设备', mode, vol)
