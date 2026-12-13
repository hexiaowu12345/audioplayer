"""按 DAC 分别保存配置（dac_profiles.json）。

为什么要单独一个文件：
  · 独占相关的设置是"跟着设备走"的：小尾巴 A 能跑 48k/16bit、微帧档 2、音量 40%；
    换成 B 之后这些值不但没用，还可能把 B 弄成电流声。
  · progress.json 里的 settings 是"全局"的，多设备混用必然互相污染。

结构：
{
  "version": 1,
  "devices": {
    "0020:0b21": {
      "name": "AB13X USB Audio",
      "caps": {...},          # 探测到的能力快照（位深/alt/时钟/音量单元）
      "settings": {...},      # 只放"设备相关"的项，覆盖全局默认
      "updated": "2026-12-09 01:00:00"
    }
  }
}
"""

import datetime
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILE = os.path.join(_ROOT, 'user_data', 'dac_profiles.json')

# 这些键是"设备相关"的：改动只写进当前这台 DAC，不动全局
DEVICE_SCOPED = {
    # USB 独占 / 发包
    'usb_micro_level', 'usb_micro_hz', 'usb_micro', 'usb_urb_count', 'usb_lead_ms',
    'usb_rate_lock', 'usb_warmup', 'usb_known_rates', 'usb_only_rates',
    'usb_bits_lock', 'usb_bad_rates', 'usb_vol_boost',
    'usb_buffer_ms', 'usb_release_wait', 'usb_reconfig_wait', 'ex_force',
    # 音量
    'volume_mode', 'volume_step', 'usb_volume_pct',
    # 输出通道（换 DAC 后最佳 AO/缓冲也可能不同，索性也跟设备走）
    'output_mode', 'audio_ao', 'audio_buffer_sec', 'audio_force_rate', 'audio_perf',
    'perfect_output',
}

# 第一次见到某台设备时的基准（等于"最低标准"）
DEFAULT_DEVICE_SETTINGS = {
    'usb_micro_level': 5,
    'usb_micro_hz': 1000,
    'usb_micro': False,
    'usb_urb_count': 10,
    'usb_lead_ms': 60.0,
    'usb_rate_lock': 0,
    'usb_bits_lock': 0,
    'usb_vol_boost': 10,
    'usb_warmup': True,
    'usb_known_rates': [],
    'volume_mode': 'sw',
    'volume_step': 20,
    'usb_volume_pct': 40,
    'usb_buffer_ms': 40,
    'usb_release_wait': 800,
    'usb_reconfig_wait': 500,
    'ex_force': False,
    # 音量
    'volume_mode': 'sw',
    'volume_step': 20,
    'usb_volume_pct': 40,
    # 输出通道
    'output_mode': 'auto',
    'audio_ao': 'auto',
    'audio_buffer_sec': 0.5,
    'audio_force_rate': False,
    'audio_perf': 'none',
    'perfect_output': False,
}


def _read():
    try:
        with open(FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get('devices'), dict):
            return d
    except Exception:
        pass
    return {'version': 1, 'devices': {}}


def _write(d):
    try:
        with open(FILE, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=4)
        return True
    except Exception:
        return False


def key_of(vid, pid):
    vid = str(vid or '').strip().lower()
    pid = str(pid or '').strip().lower()
    if not vid or not pid:
        return None
    return '%s:%s' % (vid, pid)


def all_devices():
    return _read().get('devices') or {}


def get_device(key):
    if not key:
        return None
    return all_devices().get(key)


def get_settings(key):
    """返回这台设备保存的设置（不含默认值）。"""
    d = get_device(key) or {}
    s = d.get('settings')
    return dict(s) if isinstance(s, dict) else {}


def patch_settings(key, patch, name=None):
    """写这台设备的设置；没有档案就新建。"""
    if not key or not isinstance(patch, dict):
        return False
    d = _read()
    dev = d['devices'].get(key) or {'name': name or '', 'caps': {}, 'settings': {}}
    st = dev.get('settings')
    if not isinstance(st, dict):
        st = {}
    for k, v in patch.items():
        if k in DEVICE_SCOPED:
            st[k] = v
    dev['settings'] = st
    if name:
        dev['name'] = name
    dev['updated'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    d['devices'][key] = dev
    return _write(d)


def save_caps(key, caps, name=None):
    """保存探测到的能力快照（下次插同一台设备可以直接用，不必重新探测）。"""
    if not key or not isinstance(caps, dict):
        return False
    d = _read()
    dev = d['devices'].get(key) or {'name': name or '', 'caps': {}, 'settings': {}}
    dev['caps'] = caps
    if name:
        dev['name'] = name
    dev['updated'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    d['devices'][key] = dev
    return _write(d)


def get_caps(key):
    d = get_device(key) or {}
    c = d.get('caps')
    return c if isinstance(c, dict) and c else None


def list_brief():
    """给 UI 用：[(key, name, updated)]"""
    out = []
    for k, v in (all_devices() or {}).items():
        out.append((k, v.get('name') or '', v.get('updated') or ''))
    return sorted(out)


def forget(key):
    d = _read()
    if key in d['devices']:
        del d['devices'][key]
        return _write(d)
    return False


# 发包档位的三要素（和 usbdac.MICRO_LEVELS 保持一致）
_LEVELS = {
    0: (8000, 32, 8.0),
    1: (8000, 24, 15.0),
    2: (8000, 16, 30.0),
    3: (4000, 8, 30.0),
    4: (2000, 8, 40.0),
    5: (1000, 10, 60.0),
}


def defaults_for_caps(caps):
    """按探测到的能力生成一台设备的默认参数。

    规则：
      · UAC2（高速）-> 微帧档 2（125µs/包、URB 16、提前 30ms）
      · UAC1 / 未报告 -> 1ms 档 5（全速设备塞微帧会变成 1/8 数据量，直接电流声）
      · 音量 40%、软件音量、采样率跟随设备、预热开
    """
    caps = caps or {}
    lv = 2 if caps.get('uac2') else 5
    hz, urbs, lead = _LEVELS[lv]
    out = dict(DEFAULT_DEVICE_SETTINGS)
    out.update({
        'usb_micro_level': lv,
        'usb_micro_hz': hz,
        'usb_micro': hz > 1000,
        'usb_urb_count': urbs,
        'usb_lead_ms': lead,
        'usb_rate_lock': 0,
        'usb_warmup': True,
        'usb_known_rates': [],
    })
    return out


def ensure_device(key, name=None, caps=None):
    """把这台设备的档案补完整（缺的项按能力/最低标准填，已有的不动）。

    以前只有"探测成功"和"用户改设置"两条路会建档案，结果没走过这两条路的
    设备只有半份配置（比如只存了档位，没有缓冲/音量/AO）。
    """
    if not key:
        return False
    cur = get_settings(key)
    base = defaults_for_caps(caps) if caps else dict(DEFAULT_DEVICE_SETTINGS)
    patch = {k: v for k, v in base.items() if k not in cur}
    ok = True
    if patch:
        ok = patch_settings(key, patch, name=name)
    if caps:
        dev = get_device(key) or {}
        if not dev.get('caps'):
            ok = save_caps(key, caps, name=name) and ok
    return ok


def seed_from_caps(key, caps, name=None, force=False):
    """探测之后调用：把按能力推出的默认参数写进这台设备的档案。

    force=False 时只补"还没有的项"，用户改过的不动。
    """
    if not key:
        return False
    base = defaults_for_caps(caps)
    if force:
        return patch_settings(key, base, name=name)
    cur = get_settings(key)
    patch = {k: v for k, v in base.items() if k not in cur}
    if not patch:
        return True
    return patch_settings(key, patch, name=name)
