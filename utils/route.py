"""输出通道：三种状态统一成一个开关（系统默认 / AAudio-AudioTrack / USB 独占）

为什么要这个模块
  · 以前"USB 独占"和"AudioTrack 直通"是两套互不相干的设置（ex_enabled / output_mode），
    语义上互斥，但配置文件里可以同时为"真"，看起来自相矛盾。
  · 现在统一成 settings.output_route：
        system      系统默认输出（mpv 自己挑 AO，平台音频栈决定位深/采样率）
        audiotrack  AAudio/AudioTrack 直通（Android 专有：低处理参数）
        usb         USB 独占输出（Android + termux-usb 专有）
  · 平台兼容：只有 Android/Termux 才有 audiotrack 和 usb；
    Windows / 桌面 Linux  实际只有 system 一种（mpv 自己选 WASAPI/ALSA/CoreAudio）。
  · 旧键照样同步（output_mode / ex_enabled），老代码和旧配置都能继续用。

解析规则（resolve_route）
  route='usb' 且 本次已 usb on（armed）且能拿到设备 → usb
  route='usb' 但没 armed                                  → 退回系统这边（Android 走 audiotrack）
  其它按 route 走；平台不支持的自动降级到 system。
"""

import os
import sys

ROUTE_SYSTEM = 'system'
ROUTE_AUDIOTRACK = 'audiotrack'
ROUTE_USB = 'usb'

SETTING = 'output_route'

LABELS = {
    ROUTE_SYSTEM: '系统默认输出',
    ROUTE_AUDIOTRACK: 'AAudio/AudioTrack 直通',
    ROUTE_USB: 'USB 独占输出',
}


def is_android():
    """Android / Termux 判定（和 usbdac 里口径一致）。"""
    try:
        if 'com.termux' in (os.environ.get('PREFIX') or ''):
            return True
        if sys.platform.startswith('android'):
            return True
        if os.path.isdir('/data/data/com.termux/files/usr'):
            return True
    except Exception:
        pass
    return False


def platform_routes():
    """本平台"实际存在"的输出通道。

    只有 AAudio/AudioTrack 是 Android 专有的，锁住它一个就够了；
    “USB 独占”这条通道在桌面上也有对应物（WASAPI 独占 / ALSA hw 直通，
    见 utils/exclusive.py 的 backend_note），所以 Windows / Linux 一样放出来，
    不该按“Android 专有”整条锁死。
    """
    if is_android():
        return [ROUTE_SYSTEM, ROUTE_AUDIOTRACK, ROUTE_USB]
    return [ROUTE_SYSTEM, ROUTE_USB]


def _settings():
    from utils.storage import load_settings
    return load_settings()


def _patch(d):
    from utils.storage import save_settings
    return save_settings(d)


def _legacy_route():
    """旧配置推导：ex_enabled → usb；output_mode=audiotrack → audiotrack；否则 system。"""
    try:
        st = _settings()
    except Exception:
        return ROUTE_SYSTEM
    enabled = st.get('ex_enabled')
    if enabled is None:
        enabled = st.get('usb_exclusive')
    if enabled:
        return ROUTE_USB
    if st.get('output_mode') == 'audiotrack':
        return ROUTE_AUDIOTRACK
    return ROUTE_SYSTEM


def get_route():
    """读当前配置的期望通道（不降级，原样返回，便于界面显示"你想要的是哪种"）。"""
    try:
        v = _settings().get(SETTING)
    except Exception:
        v = None
    if v in LABELS:
        return v
    return _legacy_route()


def sync_legacy(route):
    """把统一开关同步回老键：output_mode / ex_enabled。"""
    try:
        patch = {'output_route': route,
                 'output_mode': 'audiotrack' if route == ROUTE_AUDIOTRACK else 'auto'}
        if route == ROUTE_USB:
            patch['ex_enabled'] = True
            patch['usb_exclusive'] = True
            try:
                from utils import exclusive
                patch['ex_backend'] = exclusive.detect_backend()
            except Exception:
                pass
        elif route in (ROUTE_SYSTEM, ROUTE_AUDIOTRACK):
            patch['ex_enabled'] = False
            patch['usb_exclusive'] = False
        _patch(patch)
        return True
    except Exception:
        return False


def set_route(route, ctx=None):
    """切换通道。返回 (ok, 说明)。平台不支持的直接拒绝，并说明原因。"""
    if route not in LABELS:
        return False, '只支持 system / audiotrack / usb'
    avail = platform_routes()
    if route not in avail:
        if route == ROUTE_AUDIOTRACK and not is_android():
            return False, ('AAudio/AudioTrack 是 Android 专有的，本平台用不了；'
                           '这里能选的是 系统默认 / 独占输出（%s）'
                           % ('audio usb' if ROUTE_USB in avail else 'audio system'))
        return False, '这个通道在当前环境不可用'

    was = get_route()
    old_info = ''
    if was == ROUTE_USB and route != ROUTE_USB:
        old_info = _teardown_usb(ctx)
    sync_legacy(route)
    if route == ROUTE_USB:
        if not is_android():
            return True, ('已把输出通道设为独占输出（桌面上由 mpv 直通：'
                          'WASAPI 独占 / ALSA hw）；下次播放生效，'
                          '设备用 usblist / usbuse 选，关掉 audio system')
        return True, ('已把输出通道设为 USB 独占；本次运行还要 usb on 授权一次才会真的走独占'
                      '（没授权时会退回系统输出）')
    msg = '已切换输出通道为：%s（下一首生效）' % LABELS[route]
    if old_info:
        msg += '\n  ' + old_info
    return True, msg


def _teardown_usb(ctx=None):
    """收干净 USB 独占：先停正在跑的那一路，再 off + cleanup（两条一起才干净）。"""
    tips = []
    try:
        pl = getattr(ctx, 'player', None) if ctx is not None else None
        if pl is not None and getattr(pl, 'usb', None) is not None:
            try:
                pl.usb.stop()
                tips.append('已停掉当前独占播放')
            except Exception:
                pass
            try:
                pl.usb = None
            except Exception:
                pass
    except Exception:
        pass
    try:
        from utils import usbdac
        info = usbdac.release_all(verbose=False)
        bits = []
        if info.get('sinks'):
            bits.append('清了残留独占进程')
        if info.get('wrappers'):
            bits.append('清了 %d 个 termux-usb 包装' % info['wrappers'])
        bits.append('已关闭独占设置')
        tips.append('、'.join(bits))
    except Exception as exc:
        tips.append('清理出错：%r' % (exc,))
    return 'USB 独占已彻底收干净：' + '；'.join(tips) if tips else 'USB 独占已关闭'


def resolve_route():
    """真正生效的通道（会考虑 armed / 设备 / 平台支持）。"""
    route = get_route()
    avail = platform_routes()
    if route not in avail:
        return ROUTE_SYSTEM, '本平台不支持 %s，自动用系统输出' % LABELS.get(route, route)
    if route == ROUTE_USB and not is_android():
        # 桌面没有 usb on 那套 usbfs 授权流程，独占是 mpv 直接抢硬件：
        # 看 utils/exclusive 的配置在不在就行（含 mpv 在不在）。
        try:
            from utils import exclusive
            if not exclusive.get_config():
                return ROUTE_SYSTEM, '独占没开（audio usb / audio-usb on）'
        except Exception:
            return ROUTE_SYSTEM, '独占状态判断失败，用系统输出'
        return route, ''
    if route == ROUTE_USB:
        try:
            from utils import usbdac
            if not usbdac.usb_armed():
                fb = ROUTE_AUDIOTRACK if ROUTE_AUDIOTRACK in avail else ROUTE_SYSTEM
                return fb, 'USB 独占没本次授权（usb on），先用%s' % LABELS[fb]
            if not usbdac.list_devices() and usbdac.devs_query_failed():
                fb = ROUTE_AUDIOTRACK if ROUTE_AUDIOTRACK in avail else ROUTE_SYSTEM
                return fb, 'termux-usb 没响应，先用%s' % LABELS[fb]
        except Exception:
            return ROUTE_SYSTEM, '独占状态判断失败，用系统输出'
    return route, ''


def describe():
    """给命令面板用：当前设置 / 实际生效 / 本平台可用。"""
    want = get_route()
    eff, why = resolve_route()
    avail = platform_routes()
    return {'want': want, 'effective': eff, 'why': why, 'available': avail,
            'platform': 'Android/Termux' if is_android() else sys.platform,
            'label': LABELS}
