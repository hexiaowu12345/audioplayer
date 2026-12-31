"""输出后端选择：AudioTrack/AAudio 直通（尽量少的音频处理）

为什么是它：
  USB 独占（usbfs）这条路在这台机器上被内核卡死（采样率改不动、驱动回不来），
  所以默认改走 Android 平台的音频通道 —— mpv 的 aaudio 输出（底层就是 AudioTrack/AAudio），
  不抢内核驱动、不影响系统音频，同时把"播放器自己额外的处理"降到最少。

处理最小化做了三件事：
  1) --ao=aaudio + low-latency 模式：交给 AAudio 直送 HAL，不经过额外缓冲层
  2) --audio-channels=stereo：不做上混/下混
  3) 极致完美输出打开时：
       --audio-format=float   AAudio 原生就是 float32，我们不转成 s16 再让它转回去
       --audio-samplerate=<源采样率>  让 HAL 按源的采样率开流
     （Android 混音器若强制 48k，这一步是否生效取决于 HAL，做不到也只会退化成系统重采样）

设置项：progress.json -> settings.output_mode = 'audiotrack' | 'auto'
"""

import shutil
import subprocess

MODE_AUDIOTRACK = 'audiotrack'
MODE_AUTO = 'auto'


def _settings():
    from utils.storage import load_settings
    return load_settings()


def _patch(d):
    from utils.storage import save_settings
    return save_settings(d)


def get_mode():
    # 默认 auto：交给 mpv 自己挑 AO（之前强制 aaudio 反而更断续）
    v = _settings().get('output_mode')
    return MODE_AUDIOTRACK if v == MODE_AUDIOTRACK else MODE_AUTO


def get_ao():
    """指定 mpv 的音频输出后端：auto / aaudio / opensles / pulse / alsa。"""
    v = _settings().get('audio_ao')
    return v if v in ('aaudio', 'opensles', 'pulse', 'alsa', 'jack', 'openal') else 'auto'


def set_ao(name):
    name = (name or '').strip().lower()
    if name not in ('auto', 'aaudio', 'opensles', 'pulse', 'alsa', 'jack', 'openal'):
        return None
    _patch({'audio_ao': name})
    return name


def set_mode(mode):
    m = MODE_AUTO if mode == MODE_AUTO else MODE_AUDIOTRACK
    _patch({'output_mode': m})
    return m


def is_audiotrack():
    return get_mode() == MODE_AUDIOTRACK


def mpv_path():
    return shutil.which('mpv')


def aaudio_available():
    """mpv 是否带 aaudio 输出。"""
    mpv = mpv_path()
    if not mpv:
        return False, '缺少 mpv'
    try:
        # 不用 text=True：中文 Windows 会用 cp936 解码 mpv 的 UTF-8 输出
        out = subprocess.run([mpv, '--ao=help'], capture_output=True,
                             timeout=10).stdout.decode('utf-8', 'replace')
    except Exception as exc:
        return False, '探测 mpv 输出失败：%r' % exc
    if 'aaudio' in out:
        return True, 'ok'
    return False, '该 mpv 没有 aaudio 输出'


def get_audio_buffer():
    """mpv 本地音频缓冲秒数（默认 0.5，0 = 不额外设置）。
    Android 上默认 0.2s 偏小，稍微一抖就断，加大最见效。"""
    try:
        v = float(_settings().get('audio_buffer_sec', 0.5))
    except Exception:
        v = 0.5
    if v < 0:
        v = 0.0
    if v > 10:
        v = 10.0
    return v


def set_audio_buffer(sec):
    sec = max(0.0, min(10.0, float(sec)))
    _patch({'audio_buffer_sec': sec})
    return sec


def get_perf():
    """AAudio 性能模式：none（默认，稳）/ low-latency（延迟低但易断续）/ power-saving。"""
    v = _settings().get('audio_perf')
    return v if v in ('none', 'low-latency', 'power-saving') else 'none'


def set_perf(mode):
    m = mode if mode in ('none', 'low-latency', 'power-saving') else 'none'
    _patch({'audio_perf': m})
    return m


def get_force_rate():
    """是否强制 AAudio 按源采样率开流（部分机型会因此爆音/断续，默认关）。"""
    return bool(_settings().get('audio_force_rate'))


def set_force_rate(on):
    _patch({'audio_force_rate': bool(on)})
    return bool(on)


def mpv_args(perfect=False, src_rate=0):
    """给 mpv 的附加参数。

    语义：
      output_mode = audiotrack  -> 我们主动加"低处理"参数（stereo / float）
      output_mode = auto        -> 完全交给 mpv
      audio_ao != auto          -> 无论哪种模式都强制指定 --ao
    两边都是 auto 时返回空列表（等于原来的默认行为，最稳）。
    """
    ao = get_ao()
    args = []
    buf = get_audio_buffer()
    if buf > 0:
        args.append('--audio-buffer=%.2f' % buf)   # 抗抖动，最见效的一项
    if ao != 'auto':
        ok, _why = aaudio_available()
        if ok or ao != 'aaudio':
            args.append('--ao=%s' % ao)
            if ao == 'aaudio':
                args.append('--aaudio-performance-mode=%s' % get_perf())
    if is_audiotrack():
        args.append('--audio-channels=stereo')
        if perfect:
            args.append('--audio-format=float')
            if src_rate and get_force_rate():
                args.append('--audio-samplerate=%d' % int(src_rate))
    return args


def mode_note():
    ao = get_ao()
    mode = get_mode()
    if mode == MODE_AUTO and ao == 'auto':
        return '系统默认（mpv 自动选 AO，不加任何参数）'
    bits = []
    if ao != 'auto':
        bits.append('--ao=%s' % ao)
    if mode == MODE_AUDIOTRACK:
        bits.append('低处理参数')
    return ' + '.join(bits)


def detail_lines():
    lines = ['输出通道 : %s' % mode_note()]
    lines.append('音频缓冲 : %.2f s（0 = 不设置）' % get_audio_buffer())
    lines.append('音频后端 : %s' % get_ao())
    if get_ao() == 'aaudio':
        lines.append('性能模式 : %s' % get_perf())
    lines.append('强制源采样率 : %s' % ('开' if get_force_rate() else '关'))
    return lines


def summary_line():
    from utils import usbdac
    perfect = usbdac.perfect_enabled()
    tail = '极致完美输出（float32 + 源采样率）' if perfect else '位深/采样率交给系统'
    return '%s · %s' % (mode_note(), tail)
