"""扫描缓存 v2：按"平台 + 设备 + 扫描根"分组，跨平台/跨设备互不覆盖。

旧格式是一个纯数组，换平台或换手机后要么全部失效要重扫，要么直接把别人的缓存覆盖掉。
v2 结构：
{
  "version": 2,
  "device": {platform, manufacturer, model, device, fingerprint_hash, storage_bytes},
  "caches": {
    "android-termux::Xiaomi|M2012K11AC|venus::/sdcard/qqmusic,/sdcard/下载": {
        "created": "...", "count": 96,
        "roots": ["/sdcard/qqmusic", "/sdcard/下载"],
        "files": ["...", "..."]
    }
  },
  "legacy": [...旧数组原样保留...]
}
"""

import datetime
import hashlib
import json
import os

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILE = os.path.join(_ROOT, 'user_data', 'scan_cache.json')

_DEVICE = {}


def _run(cmd, timeout=3):
    try:
        import subprocess
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return (r.stdout or '').strip()
    except Exception:
        return ''


def device_identity():
    """当前设备标识（进程内只取一次）。"""
    if _DEVICE:
        return _DEVICE
    d = {'platform': 'unknown', 'manufacturer': '', 'model': '', 'device': '',
         'fingerprint_hash': '', 'storage_bytes': 0}
    try:
        import platform as pf
        name = pf.system().lower()
        if 'com.termux' in os.environ.get('PREFIX', '') or name == 'android':
            d['platform'] = 'android-termux'
        elif name == 'windows':
            d['platform'] = 'windows'
        elif name == 'darwin':
            d['platform'] = 'macos'
        elif name:
            d['platform'] = 'linux'
    except Exception:
        pass

    if d['platform'] == 'android-termux':
        d['manufacturer'] = _run(['getprop', 'ro.product.manufacturer'])
        d['model'] = _run(['getprop', 'ro.product.model'])
        d['device'] = _run(['getprop', 'ro.product.device'])
        fp = _run(['getprop', 'ro.build.fingerprint'])
        if fp:
            d['fingerprint_hash'] = hashlib.sha1(fp.encode('utf-8')).hexdigest()[:8]
    else:
        try:
            import socket
            d['device'] = (socket.gethostname() or '').split('.')[0][:32]
        except Exception:
            pass

    for root in ('/storage/emulated/0', '/sdcard', os.path.expanduser('~')):
        try:
            st = os.statvfs(root)
            d['storage_bytes'] = int(st.f_blocks * st.f_frsize)
            break
        except Exception:
            continue
    _DEVICE.update(d)
    return _DEVICE


def normalize_root(path):
    """扫描根规范化：同一设备的不同写法要算出同一个键。"""
    p = str(path or '').strip()
    if not p:
        return ''
    if os.sep == '/':
        p = p.replace('\\', '/')
    if p.startswith('/storage/emulated/0'):
        p = '/sdcard' + p[len('/storage/emulated/0'):]
    if os.sep == '\\':
        p = p.replace('/', '\\')
        if len(p) > 1 and p[1:2] == ':':
            p = p[:1].upper() + p[1:]
    while len(p) > 1 and p[-1] in ('/', '\\'):
        p = p[:-1]
    return p


def _who():
    d = device_identity()
    return '|'.join([x for x in (d.get('manufacturer'), d.get('model'),
                                 d.get('device')) if x]) or 'unknown'


def cache_key(roots):
    d = device_identity()
    rs = sorted({normalize_root(r) for r in (roots or []) if r})
    return '%s::%s::%s' % (d.get('platform') or 'unknown', _who(), ','.join(rs))


def _read():
    try:
        with open(FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _write(d):
    try:
        with open(FILE, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        return True
    except Exception:
        return False


def save(files, roots=None):
    """保存当前设备+当前根的缓存，不动别人的键。"""
    if not isinstance(files, list) or not files:
        return False
    data = _read()
    if isinstance(data, list):
        data = {'version': 2, 'device': device_identity(), 'caches': {}, 'legacy': data}
    if not isinstance(data, dict) or data.get('version') != 2:
        data = {'version': 2, 'device': device_identity(), 'caches': {}}
    data['device'] = device_identity()
    data.setdefault('caches', {})
    key = cache_key(roots)
    data['caches'][key] = {
        'created': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'count': len(files),
        'roots': [normalize_root(r) for r in (roots or []) if r],
        'files': files,
    }
    return _write(data)


def load(roots=None):
    """读当前设备+当前根的缓存，返回 (files, info)。

    info['reason']:
      hit      精确命中
      prefix   同平台同设备、根有前缀关系（SD 卡换挂载点）
      legacy   旧数组格式
      miss     没有可用的
    """
    data = _read()
    if data is None:
        return None, {'reason': 'miss', 'why': 'no-file'}
    if isinstance(data, list):
        # 旧格式：原地升级成 v2（当前设备+当前根一份），原数组留 legacy 备查
        up = {'version': 2, 'device': device_identity(), 'caches': {}, 'legacy': data}
        if data:
            up['caches'][cache_key(roots)] = {
                'created': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'count': len(data),
                'roots': [normalize_root(r) for r in (roots or []) if r],
                'files': list(data),
            }
        _write(up)
        return (list(data) or None), {'reason': 'legacy',
                                      'key': cache_key(roots),
                                      'count': len(data)}
    caches = (data.get('caches') or {})
    key = cache_key(roots)
    hit = caches.get(key)
    if hit and hit.get('files'):
        return list(hit['files']), {'reason': 'hit', 'key': key,
                                    'created': hit.get('created'),
                                    'count': hit.get('count')}
    prefix = '%s::%s::' % (device_identity().get('platform') or 'unknown', _who())
    want = [normalize_root(r) for r in (roots or []) if r]
    for k, v in caches.items():
        if not str(k).startswith(prefix) or not v.get('files'):
            continue
        have = [normalize_root(r) for r in (v.get('roots') or [])]
        for w in want:
            for h in have:
                if w and h and (w.startswith(h) or h.startswith(w)):
                    return list(v['files']), {'reason': 'prefix', 'key': k,
                                              'created': v.get('created'),
                                              'count': v.get('count')}
    return None, {'reason': 'miss', 'key': key}


def info(roots=None):
    """给 cache 命令用：当前键 + 所有键的概览。"""
    data = _read() or {}
    out = {'device': device_identity(), 'current_key': cache_key(roots),
           'entries': [], 'legacy': False}
    if isinstance(data, list):
        out['legacy'] = True
        out['entries'].append({'key': '(legacy)', 'count': len(data)})
        return out
    out['legacy'] = bool(data.get('legacy'))
    for k, v in (data.get('caches') or {}).items():
        out['entries'].append({'key': k, 'count': v.get('count'),
                               'created': v.get('created'),
                               'roots': v.get('roots')})
    out['entries'].sort(key=lambda x: str(x.get('created') or ''), reverse=True)
    return out


def clear(roots=None, everything=False):
    """清缓存：默认只清当前键；everything=True 清所有键（legacy 保留）。"""
    data = _read()
    if data is None:
        return 0
    if isinstance(data, list):
        return 1 if _write({'version': 2, 'device': device_identity(),
                            'caches': {}, 'legacy': data}) else 0
    caches = data.get('caches') or {}
    if everything:
        n = len(caches)
        data['caches'] = {}
    else:
        key = cache_key(roots)
        n = 1 if key in caches else 0
        caches.pop(key, None)
        data['caches'] = caches
    _write(data)
    return n
