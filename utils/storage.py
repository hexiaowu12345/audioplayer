import os
import json

from utils import paths as _paths   # 配置统一放 user_data/
PROGRESS_FILE = _paths.user('progress.json')
SCAN_CACHE_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), 'scan_cache.json')

DEFAULT_SETTINGS = {
    # progress.json 只留"全局"的东西。
    # 设备相关（独占/音量/输出通道/发包档位…）全部搬到 dac_profiles.json，
    # 按 vid:pid 分开存，换 DAC 不会互相污染。
    "ex_enabled": False,
    "ex_backend": "termux",
    "usb_device": "",
    "ex_device": "",
    "usb_vidpid": "",
    "resample_cutoff": 99,      # 重采样截止频率比率（1~99%）
    "scan_video": False,        # 媒体库是否连视频一起扫（全局开关，默认关）
}


def video_scan_enabled():
    """全局开关：媒体库要不要连视频一起扫（默认关）。"""
    try:
        return bool(load_settings().get("scan_video"))
    except Exception:
        return False


def set_video_scan(on):
    return save_settings({"scan_video": bool(on)})


def ensure_progress_file(verbose=False):
    """第一次启动就把 progress.json 建好，并把缺的默认设置补齐。

    以前这个文件只有"播放过、并且正常退出"才会被写出来，
    于是新用户第一次启动时配置无处可存，改了的设置看起来像丢了。
    """
    existed = os.path.exists(PROGRESS_FILE)
    data = _read_progress_raw()
    if not isinstance(data, dict) or not data:
        data = {"file": "", "position": 0.0}
    st = data.get("settings")
    if not isinstance(st, dict):
        st = {}
    added = []
    for k, v in DEFAULT_SETTINGS.items():
        if k not in st:
            st[k] = v
            added.append(k)
    data["settings"] = st
    data.setdefault("file", "")
    data.setdefault("position", 0.0)
    ok = _write_progress_raw(data)
    if verbose:
        if not existed:
            print("  已创建 progress.json（含默认设置）")
        elif added:
            print("  progress.json 补齐默认设置 %d 项" % len(added))
    return ok


def _read_progress_raw():
    """读取 progress.json 全文（保留 file/position/settings 等所有键）。"""
    try:
        with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_progress_raw(data):
    try:
        with open(PROGRESS_FILE, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=4)
        return True
    except Exception:
        return False


def save_progress(file_path, position):
    """保存当前播放的文件和位置（不覆盖 settings 等其他字段）"""
    data = _read_progress_raw()
    data["file"] = file_path
    data["position"] = position
    _write_progress_raw(data)


# ================= 新增：播放器设置（存在 progress.json 的 settings 里） =================
def load_settings():
    """读取 settings 段（USB 独占 / 极致完美输出 / 音量等）。"""
    if not os.path.exists(PROGRESS_FILE):
        ensure_progress_file()
    data = _read_progress_raw()
    s = data.get("settings")
    return dict(s) if isinstance(s, dict) else {}


def save_settings(patch):
    """合并写入 settings 段，其余字段（file/position）原样保留。"""
    if not isinstance(patch, dict):
        return False
    data = _read_progress_raw()
    s = dict(data.get("settings") or {})
    s.update(patch)
    data["settings"] = s
    return _write_progress_raw(data)

def save_playlist_context(name):
    """记住"上次是从哪个歌单/默认列表播的"，下次启动据此恢复。

    空字符串表示默认列表（按目录扫描出来的那批）。
    """
    data = _read_progress_raw()
    data["playlist"] = name or ""
    return _write_progress_raw(data)


def load_playlist_context():
    """返回上次的歌单名；'' 表示默认列表；None 表示没有记录。"""
    data = _read_progress_raw()
    v = data.get("playlist", None)
    if v is None:
        return None
    return str(v)


def save_resume(playlist, file_path, position):
    """按播放列表存档：同一列表下次接着放，不同列表互不覆盖。

    playlist 用空字符串表示默认列表。
    """
    data = _read_progress_raw()
    res = data.get("resume")
    if not isinstance(res, dict):
        res = {}
    res[str(playlist or "")] = {"file": file_path or "", "position": float(position or 0.0)}
    data["resume"] = res
    data["playlist"] = str(playlist or "")
    return _write_progress_raw(data)


def load_resume(playlist):
    """读某个列表的存档，返回 (file, position)；没有就 (None, 0.0)。"""
    data = _read_progress_raw()
    res = data.get("resume")
    if isinstance(res, dict):
        item = res.get(str(playlist or ""))
        if isinstance(item, dict):
            f = item.get("file") or None
            try:
                pos = float(item.get("position") or 0.0)
            except Exception:
                pos = 0.0
            if f:
                return f, pos
    if not playlist:
        f = data.get("file") or None
        try:
            pos = float(data.get("position") or 0.0)
        except Exception:
            pos = 0.0
        return f, pos
    return None, 0.0


LEGACY_KEYS = {'usb_exclusive'}      # 旧键名，已被 ex_enabled 取代


def prune_settings(device_scoped=()):
    """把 progress.json 里"设备相关"的设置删掉（已搬到 dac_profiles.json）。"""
    keys = set(device_scoped or ()) | LEGACY_KEYS
    if not keys:
        return False
    data = _read_progress_raw()
    st = data.get("settings")
    if not isinstance(st, dict):
        return False
    removed = [k for k in list(st.keys()) if k in keys]
    for k in removed:
        st.pop(k, None)
    data["settings"] = st
    return _write_progress_raw(data) if removed else False


def load_progress():
    """读取上次播放的记录，返回 (文件路径, 位置秒数)"""
    if not os.path.exists(PROGRESS_FILE):
        return None, 0.0
    try:
        with open(PROGRESS_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data.get('file'), float(data.get('position', 0.0))
    except Exception:
        return None, 0.0

def clear_progress(playlist=None):
    """清除进度记录。

    以前是直接删文件——连设置、歌单记忆一起没了。
    现在只清"进度"：给了 playlist 就只清那一份列表存档，否则清默认列表那份。
    """
    data = _read_progress_raw()
    if not data:
        return False
    res = data.get("resume")
    if isinstance(res, dict) and playlist is not None:
        res.pop(str(playlist or ""), None)
        data["resume"] = res
    elif isinstance(res, dict):
        res.pop("", None)
        data["resume"] = res
    if playlist in (None, ''):
        data["file"] = ""
        data["position"] = 0.0
    return _write_progress_raw(data)

# ================= 新增：扫描缓存功能 =================
def save_scan_cache(files, roots=None):
    """保存扫描缓存（v2：按平台+设备+扫描根分组，只动当前键）。"""
    from utils import scancache
    return scancache.save(files, roots)


def load_scan_cache(roots=None):
    """读扫描缓存，返回 (files, info)；info 里有命中的键与原因。"""
    from utils import scancache
    return scancache.load(roots)

