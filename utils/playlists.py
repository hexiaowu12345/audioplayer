import os
import json
import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLAYLISTS_FILE = os.path.join(_ROOT, 'user_data', 'playlists.json')

# 内置歌单名，不允许用户创建/重命名成这些名字
RESERVED_NAMES = {'默认', 'default'}


VERSION = 2


def current_key():
    """当前设备的歌单分组键：platform::厂商|型号|device（和 scan_cache 同一套身份）。"""
    try:
        from utils import scancache
        d = scancache.device_identity()
        who = scancache._who()
        return '%s::%s' % (d.get('platform') or 'unknown', who)
    except Exception:
        return 'unknown::unknown'


def _read_raw():
    if not os.path.exists(PLAYLISTS_FILE):
        return None
    try:
        with open(PLAYLISTS_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _write_raw(d):
    try:
        os.makedirs(os.path.dirname(PLAYLISTS_FILE), exist_ok=True)
        with open(PLAYLISTS_FILE, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=4)
        return True
    except Exception:
        return False


def _looks_flat(d):
    """旧格式：{歌单名: {tracks: [...]}}，没有 version 字段。"""
    if not isinstance(d, dict) or d.get('version') == VERSION:
        return False
    if 'caches' in d or 'legacy' in d:
        return False
    return True


def _ratio_exists(tracks):
    paths = [t for t in (tracks or []) if isinstance(t, str)]
    if not paths:
        return 1.0
    ok = sum(1 for t in paths if os.path.exists(t))
    return ok / float(len(paths))


def _upgrade(raw):
    """把任何旧结构升级成 v2，并尽量判断"这份数据是不是本机产生的"。

    判断依据：看曲目路径在本机存在多少。
      · 大部分存在（>=60%）→ 认为就是本机的，挂到当前设备键下
      · 基本都不存在        → 挂到 'unknown::imported'，界面上标成"来自其他设备"
        （这样迁移过来不会一进去就报文件找不到，也不会被当成本机歌单清空）
    """
    if not isinstance(raw, dict):
        return {'version': VERSION, 'caches': {}}
    if raw.get('version') == VERSION and isinstance(raw.get('caches'), dict):
        return raw
    if not _looks_flat(raw):
        # 认不出来的结构：整体塞进 legacy 备查，不丢数据
        return {'version': VERSION, 'caches': {},
                'legacy': {'flat': raw, 'note': '无法识别的旧结构'}}
    playlists = {}
    all_tracks = []
    for name, pl in raw.items():
        if not isinstance(pl, dict):
            continue
        playlists[str(name)] = pl
        all_tracks.extend(pl.get('tracks') or [])
    key = current_key() if _ratio_exists(all_tracks) >= 0.6 else 'unknown::imported'
    return {'version': VERSION,
            'caches': {key: {'created': _now(), 'playlists': playlists}},
            'legacy': {'flat_count': len(playlists),
                       'note': 'v1 平面结构已升级，原本属于 %s' % key}}


def _now():
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _read():
    raw = _read_raw()
    if raw is None:
        return {'version': VERSION, 'caches': {}}
    up = _upgrade(raw)
    if up is not raw and raw != up:
        _write_raw(up)          # 顺手把升级结果落盘
    return up


def load_all(include_others=False):
    """读取歌单：默认只给【当前设备】的，避免把别的设备的歌单当成自己的。

    include_others=True 时返回 {设备键: {歌单名: 歌单}}，供列表页展示。
    """
    data = _read()
    caches = data.get('caches') or {}
    if include_others:
        return {k: (v.get('playlists') or {}) for k, v in caches.items()
                if isinstance(v, dict)}
    return dict((caches.get(current_key()) or {}).get('playlists') or {})


def save_all(data):
    """只写当前设备这一组，别的设备的数据原样保留。"""
    raw = _read()
    caches = raw.setdefault('caches', {})
    grp = caches.setdefault(current_key(), {'created': _now()})
    grp['playlists'] = data
    grp['updated'] = _now()
    return _write_raw(raw)


def show_other_default(True_or_None=None):
    """是否在列表里显示"其他设备的歌单"（数据永远是隔离的，这只是显示开关）。"""
    try:
        from utils.storage import load_settings, save_settings
        if True_or_None is not None:
            save_settings({'pl_show_other': bool(True_or_None)})
            return bool(True_or_None)
        v = load_settings().get('pl_show_other')
        return True if v is None else bool(v)
    except Exception:
        return True


def other_devices():
    """其他设备上的歌单概况：[(键, 歌单数, 曲目数, 本机存在的比例)]"""
    out = []
    me = current_key()
    for key, pls in load_all(include_others=True).items():
        if key == me:
            continue
        tracks = []
        for pl in pls.values():
            tracks.extend(pl.get('tracks') or [])
        out.append((key, len(pls), len(tracks), _ratio_exists(tracks)))
    out.sort(key=lambda x: -x[1])
    return out


DEFAULT_ROOTS = ('/sdcard/下载', '/sdcard/qqmusic', '/sdcard/我的文件', '/sdcard/Music')


def local_index(roots=None):
    """本机"文件名 → 路径"索引（用来把别的设备的歌单路径按文件名对回来）。"""
    idx = {}
    try:
        from utils import scancache
        files, _info = scancache.load()
        for f in (files or []):
            if isinstance(f, str):
                idx.setdefault(os.path.basename(f).casefold(), f)
    except Exception:
        pass
    for r in (roots or DEFAULT_ROOTS):
        if not r or not os.path.isdir(r):
            continue
        try:
            for base, _dirs, files in os.walk(r):
                for f in files:
                    idx.setdefault(f.casefold(), os.path.join(base, f))
        except Exception:
            continue
    return idx


def relocate_tracks(tracks, index=None):
    """把"路径对不上"的曲目按文件名找回来。

    返回 (新列表, 按文件名找回的数量, 确实找不到的数量)。
    换设备/换 SD 卡之后，路径会变但文件名通常不变，用这个就能把歌单救回来。
    """
    idx = index if index is not None else local_index()
    out, moved, missing = [], 0, 0
    for t in (tracks or []):
        if not isinstance(t, str):
            continue
        if os.path.exists(t):
            out.append(t)
            continue
        got = idx.get(os.path.basename(t).casefold())
        if got and got not in out:
            out.append(got)
            moved += 1
        else:
            missing += 1
    return out, moved, missing


def import_from(key, name=None):
    """把别的设备的歌单复制到当前设备（只保留本机存在的曲目）。"""
    groups = load_all(include_others=True)
    src = groups.get(key) or {}
    if not src:
        return 0
    data = load_all()
    added = 0
    total_moved = 0
    total_missing = 0
    conflicts = []
    idx = local_index()
    targets = [name] if name else list(src.keys())
    for nm in targets:
        pl = src.get(nm)
        if not isinstance(pl, dict):
            continue
        # 路径对不上的，先按文件名在本机找一遍（换设备/换卡最常见的情况）
        alive, _moved, _missing = relocate_tracks(pl.get('tracks') or [], idx)
        if nm in data:
            # 本机已有同名歌单：不改名、也不覆盖（两个设备各自独立命名）
            conflicts.append(nm)
            continue
        data[nm] = {'created': _now(), 'tracks': alive, 'imported_from': key}
        added += 1
        total_moved += _moved
        total_missing += _missing
    save_all(data)
    return added, total_moved, total_missing, conflicts


def names():
    """按名称排序返回当前设备的歌单名。"""
    return sorted(load_all().keys())


def clean_name(name):
    return str(name or '').strip()


def find_existing(name, device_key=None):
    """忽略首尾空格和大小写，返回真实存在的歌单名；不存在返回 None。

    device_key 不给就在【当前设备】里找。两个设备可以有同名歌单，互不干扰。
    """
    key = clean_name(name).casefold()
    if not key:
        return None
    data = load_all() if device_key is None else (load_all(include_others=True).get(device_key) or {})
    for n in data:
        if n.strip().casefold() == key:
            return n
    return None


def exists(name):
    return find_existing(name) is not None


def similar(name):
    """找相近的歌单名，仅用于提示。"""
    import difflib
    try:
        m = difflib.get_close_matches(clean_name(name), names(), n=1, cutoff=0.6)
    except Exception:
        m = []
    return m[0] if m else None


def get_tracks(name, prune=True, device_key=None):
    """返回歌单内仍存在的曲目（自动清理已删除的文件）。

    device_key 不给就取当前设备的歌单；给了就取那台设备的（只读，不落盘），
    并按文件名把路径对回本机 —— 这样两台的歌单可以同名共存、互不干扰。
    """
    if device_key is not None and device_key != current_key():
        groups = load_all(include_others=True)
        pls = groups.get(device_key) or {}
        real = find_existing(name, device_key)
        pl = pls.get(real) if real else None
        if not pl:
            return []
        moved, _m, _miss = relocate_tracks(pl.get('tracks') or [])
        return moved
    data = load_all()
    real = find_existing(name)
    pl = data.get(real) if real else None
    if not pl:
        return []
    tracks = [t for t in (pl.get('tracks') or []) if isinstance(t, str)]
    alive = [t for t in tracks if os.path.exists(t)]
    if prune and tracks and len(alive) != len(tracks):
        if alive:
            pl['tracks'] = alive
            save_all(data)
        else:
            # 全都不在本机：保留原样，界面上提示"可能来自别的设备"
            pass
    return alive


def missing_count(name):
    """歌单里有多少曲目在当前设备上找不到（用于切歌单前的校验）。"""
    data = load_all()
    real = find_existing(name)
    pl = data.get(real) if real else None
    if not pl:
        return (0, 0)
    tracks = [t for t in (pl.get('tracks') or []) if isinstance(t, str)]
    alive = [t for t in tracks if os.path.exists(t)]
    return (len(alive), len(tracks))


def create(name):
    name = clean_name(name)
    if not name:
        return False
    if name.casefold() in {r.casefold() for r in RESERVED_NAMES}:
        return False
    if find_existing(name):
        return False
    data = load_all()
    data[name] = {
        'created': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'tracks': [],
    }
    return save_all(data)


def delete(name):
    data = load_all()
    real = find_existing(name)
    if not real:
        return False
    del data[real]
    return save_all(data)


def rename(old, new):
    data = load_all()
    real = find_existing(old)
    new = clean_name(new)
    if not real or not new:
        return False
    if new.casefold() in {r.casefold() for r in RESERVED_NAMES}:
        return False
    if find_existing(new):
        return False
    data[new] = data.pop(real)
    return save_all(data)


def add_tracks(name, paths, at=None):
    """把曲目加进歌单（自动去重），返回实际新增数量。

    at: 目标位置（1-based）。不传就追加到末尾。
    """
    data = load_all()
    real = find_existing(name)
    pl = data.get(real) if real else None
    if not pl:
        return -1
    tracks = pl.setdefault('tracks', [])
    fresh = []
    for p in paths:
        if p and os.path.exists(p) and p not in tracks and p not in fresh:
            fresh.append(p)
    if not fresh:
        return 0
    if at is None:
        tracks.extend(fresh)
    else:
        pos = max(1, min(len(tracks) + 1, int(at)))
        tracks[pos - 1:pos - 1] = fresh
    save_all(data)
    return len(fresh)


def move_track(name, index, target=None, delta=None):
    """把歌单内第 index 首（1-based）挪到 target 位置，或相对挪 delta 位。

    target 支持负数：-1 表示最后一首，-2 倒数第二。
    返回 (新位置, 曲目路径)；失败返回 (None, None)。
    """
    data = load_all()
    real = find_existing(name)
    pl = data.get(real) if real else None
    if not pl:
        return None, None

    tracks = pl.get('tracks', [])
    n = len(tracks)
    if not (1 <= index <= n):
        return None, None

    if target is not None:
        pos = n + 1 + target if target < 0 else target
    elif delta is not None:
        pos = index + delta
    else:
        return None, None

    pos = max(1, min(n, pos))
    if pos == index:
        return index, tracks[index - 1]

    item = tracks.pop(index - 1)
    tracks.insert(pos - 1, item)
    pl['tracks'] = tracks
    save_all(data)
    return pos, item


def remove_tracks(name, indexes):
    """按歌单内序号(1-based)移除曲目，返回 (移除数量, 被移除路径列表)。"""
    data = load_all()
    real = find_existing(name)
    pl = data.get(real) if real else None
    if not pl:
        return 0, []
    tracks = pl.get('tracks', [])
    picked = []
    for i in indexes:
        if 1 <= i <= len(tracks):
            picked.append(i - 1)
    removed_paths = []
    for i in sorted(set(picked), reverse=True):
        removed_paths.append(tracks.pop(i))
    if picked:
        save_all(data)
    return len(removed_paths), list(reversed(removed_paths))
