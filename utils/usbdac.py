"""USB 独占输出（无 root，走 termux-usb + usbfs 等时流）

链路：
    播放器进程
      └─ termux-usb -r -E -e usbsink /dev/bus/usb/001/002 play --rate 48000 --bits 24
            ├─ Android 弹「允许 termux 访问 CX31993+MAX97220 吗」→ 点确定
            └─ usbsink 拿 fd，CLAIMINTERFACE 抢下播放接口
                 （内核 snd-usb-audio 被顶掉，音频不再进 AudioFlinger）
                 → 设 UAC2 时钟采样率 → 等时 URB 每 1ms 送一包 PCM
    比特直通：ffmpeg 解码成裸 PCM → 管道 → usbsink → 小尾巴
不依赖 root，也不需要 /dev/snd 权限。
"""

import os
import sys
import atexit
import json
import time
import platform
import shutil
import signal
import subprocess

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.path.join(_ROOT, 'user_data', 'usb_exclusive.json')  # 老版本用，仅作迁移来源

LEGACY_BIN_DIR = os.path.expanduser('~/audioplayer_usb/bin')     # 老位置，只做兜底
RUNTIME_DIR = os.path.expanduser('~/.local/share/audioplayer/bin')  # 运行时副本（能执行）
BIN_FILES = ('usbsink', 'usbsink-launch', 'usbprobe')


def abi_name():
    """当前机器的 ABI 目录名：arm64-v8a / armeabi-v7a / x86_64 / x86。

    安卓这边不写"32位/64位"，安卓自己用的就是 ABI 名，别的项目也都这么认。
    """
    m = (platform.machine() or '').lower()
    if m in ('aarch64', 'arm64'):
        return 'arm64-v8a'
    if m in ('armv7l', 'armv8l', 'armv7', 'arm'):
        return 'armeabi-v7a'
    if m in ('x86_64', 'amd64'):
        return 'x86_64'
    if m in ('i686', 'i386', 'x86'):
        return 'x86'
    return m or 'unknown'


def project_bin_dir():
    """项目内保存的产物目录（源码仓库里那份，随项目一起备份/分发）。"""
    return os.path.join(_ROOT, 'bin', abi_name())


def runtime_bin_dir():
    """真正拿来执行的那份。

    /sdcard 是 noexec 的，chmod +x 也不生效，所以项目里的二进制只能当"仓库"，
    运行前要复制到家目录（本机文件系统）并给了执行位。
    """
    return os.path.join(RUNTIME_DIR, abi_name())


def _looks_like_bin_dir(d):
    return bool(d) and os.path.isdir(d) and any(
        os.path.isfile(os.path.join(d, n)) for n in BIN_FILES)


def _sync_from_project(src, dst):
    """把项目里的产物同步到可执行目录（按大小+时间判新旧，没变就不动）。"""
    try:
        os.makedirs(dst, exist_ok=True)
    except Exception:
        return False
    changed = False
    for name in BIN_FILES:
        s_path = os.path.join(src, name)
        if not os.path.isfile(s_path):
            continue
        d_path = os.path.join(dst, name)
        try:
            if os.path.isfile(d_path):
                a, b = os.stat(s_path), os.stat(d_path)
                if a.st_size == b.st_size and int(b.st_mtime) >= int(a.st_mtime):
                    continue
            shutil.copyfile(s_path, d_path)
            os.chmod(d_path, 0o755)
            changed = True
        except Exception:
            continue
    # 自带库也一起搬（.so 不需要执行位，但放同一目录好管理）
    s_lib = os.path.join(src, 'lib')
    if os.path.isdir(s_lib):
        d_lib = os.path.join(dst, 'lib')
        try:
            os.makedirs(d_lib, exist_ok=True)
            for f in os.listdir(s_lib):
                sp, dp = os.path.join(s_lib, f), os.path.join(d_lib, f)
                if os.path.isfile(sp):
                    a = os.stat(sp)
                    if not os.path.isfile(dp) or os.stat(dp).st_size != a.st_size:
                        shutil.copyfile(sp, dp)
        except Exception:
            pass
    return changed


def bin_dir():
    """C 产物目录：家目录里那份可执行副本优先；项目 bin/<ABI>/ 只在需要时同步过去。

    优先级：
      1) 环境变量 USBDAC_BIN_DIR（强制指定）
      2) 项目里有 bin/<当前ABI>/ → 自动同步到家目录，返回家目录那份
      3) 老位置 ~/audioplayer_usb/bin（老用户不用重编）
      4) 都没有 → 返回家目录里的目标位置（编译脚本照着建）
    """
    env = (os.environ.get('USBDAC_BIN_DIR') or '').strip()
    if env:
        return env
    proj = project_bin_dir()
    rt = runtime_bin_dir()
    if _looks_like_bin_dir(proj):
        _sync_from_project(proj, rt)
        return rt
    if _looks_like_bin_dir(LEGACY_BIN_DIR):
        return LEGACY_BIN_DIR
    return rt


def ensure_bin(silent=True):
    """确保可执行副本是最新的；返回 (目录, 缺哪些文件)。

    编译完（或者换手机后第一次跑）调用一次就行，不需要重启播放器。
    """
    proj = project_bin_dir()
    if _looks_like_bin_dir(proj):
        _sync_from_project(proj, runtime_bin_dir())
    d = bin_dir()
    missing = [n for n in BIN_FILES if not os.path.isfile(os.path.join(d, n))]
    if missing and not silent:
        print('  缺少 C 产物: %s（在 %s）' % ('、'.join(missing), d))
    return d, missing


BIN_DIR = bin_dir()
SINK = os.path.join(BIN_DIR, 'usbsink')
LAUNCH = os.path.join(BIN_DIR, 'usbsink-launch')
PROBE = os.path.join(BIN_DIR, 'usbprobe')
LIB_DIR = os.path.join(BIN_DIR, 'lib')       # 随产物一起带的动态库（如 libusb-1.0.so）
GUARD = os.path.join(_ROOT, 'tools', 'usb_guard.sh')
# pgrep/pkill 只认命令行里的绝对路径，这里跟着 BIN_DIR 走
_SINK_PAT = SINK
_SINK_PATS = (SINK, os.path.join(LEGACY_BIN_DIR, 'usbsink'))


def system_libusb_present():
    """系统（$PREFIX/lib）里有没有 libusb-1.0.so。"""
    import glob
    prefix = os.environ.get('PREFIX') or '/usr'
    try:
        return bool(glob.glob(os.path.join(prefix, 'lib', 'libusb-1.0.so*')))
    except Exception:
        return False


def _bundled_libusb_present():
    try:
        return os.path.isdir(LIB_DIR) and any(
            f.startswith('libusb') and (f.endswith('.so') or '.so.' in f)
            for f in os.listdir(LIB_DIR))
    except Exception:
        return False


def with_lib_env(env=None):
    """给子进程补 LD_LIBRARY_PATH，只在"系统没有、目录里有"时才补。

    规则：系统里装了 libusb（pkg/apt install libusb 拿到的就是完整的一份），
          就直接用系统的，不去 bin/<ABI>/lib 抢；只有系统没有、而 bin/<ABI>/lib
          里确实放了库时（用户自己下的 .so）才指过去。
    """
    env = dict(os.environ if env is None else env)
    if system_libusb_present() or not _bundled_libusb_present():
        return env
    old = env.get('LD_LIBRARY_PATH') or ''
    env['LD_LIBRARY_PATH'] = (LIB_DIR + (':' + old if old else ''))
    return env


# 进程内所有活着的独占进程：Python 正常退出/被 TERM 时统一收摊
_LIVE_SINKS = []
_handlers_installed = {'v': False, 'old': {}}


def sink_has_softvol():
    """新版 usbsink 自己会实时缩放音量（软件音量），ffmpeg 就不该再定死增益。"""
    try:
        with open(SINK, 'rb') as f:
            return '播放中可实时调整'.encode('utf-8') in f.read()
    except Exception:
        return False


def _kill_all_sinks(reason='退出'):
    for sk in list(_LIVE_SINKS):
        try:
            sk.stop()
        except Exception:
            pass
    del _LIVE_SINKS[:]


def _on_exit_signal(signum, frame):
    """收到 TERM/HUP/INT 时先把 USB 还回去，再按原行为退出。"""
    _kill_all_sinks('信号 %s' % signum)
    old = _handlers_installed['old'].get(signum)
    try:
        signal.signal(signum, old if callable(old) else signal.SIG_DFL)
        os.kill(os.getpid(), signum)
    except Exception:
        pass


def _install_exit_handlers():
    if _handlers_installed['v']:
        return
    _handlers_installed['v'] = True
    atexit.register(_kill_all_sinks, 'atexit')
    try:
        atexit.register(release_usb_lock)
    except Exception:
        pass
    for name in ('SIGTERM', 'SIGHUP', 'SIGINT'):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            _handlers_installed['old'][sig] = signal.getsignal(sig)
            signal.signal(sig, _on_exit_signal)
        except Exception:
            pass


def sweep_sinks():
    """清掉上次崩溃残留的独占进程（只在本进程还没起 sink 时调用）。"""
    if not shutil.which('pkill'):
        return 0
    killed = 0
    for pat in _SINK_PATS:
        try:
            r = subprocess.run(['pkill', '-TERM', '-f', pat],
                               capture_output=True, text=True, timeout=8)
            if r.returncode == 0:
                killed = 1
        except Exception:
            pass
    return killed


def kill_termux_usb_wrappers():
    """清掉残留的 termux-usb 包装进程（它们拿着设备 fd，接口就一直算被占着）。

    只匹配"跑 usbsink / usbprobe 的"那种，不会碰 termux-usb -l 这类查询。
    """
    if not shutil.which('pkill'):
        return 0
    killed = 0
    for pat in ('termux-usb .*-e .*usbsink', 'termux-usb .*-e .*usbprobe'):
        try:
            r = subprocess.run(['pkill', '-TERM', '-f', pat],
                               capture_output=True, text=True, timeout=8)
            if r.returncode == 0:
                killed += 1
        except Exception:
            pass
    return killed


def release_all(verbose=False, wait=0.4):
    """把 USB 独占彻底收干净（= audio-usb off + audio-usb cleanup 两件事合一）。

    实测只做 off 不够：走 termux-usb 的包装进程可能还拿着设备 fd，
    系统那头会认为接口仍被占用；必须把包装进程也清掉才算干净。
    步骤：
      1) 解除"本次武装"+ 关掉独占设置
      2) 清残留 usbsink（sweep_sinks）
      3) 清残留 termux-usb 包装进程
      4) 稍等一下让内核把接口还给 snd-usb-audio
    """
    info = {'disabled': True, 'sinks': 0, 'wrappers': 0}
    try:
        disarm_usb()
    except Exception:
        pass
    try:
        save_config({'enabled': False})
    except Exception:
        pass
    try:
        from utils import exclusive
        exclusive.save_config(False)
    except Exception:
        pass
    info['sinks'] = 1 if sweep_sinks() else 0
    info['wrappers'] = kill_termux_usb_wrappers()
    try:
        time.sleep(max(0.0, min(2.0, wait)))
    except Exception:
        pass
    if verbose:
        # 说明：有时候 termux-usb 包装的 cmdline 里就带着 usbsink 路径，
        # 会被 sweep_sinks 一并清掉（所以 wrappers 计数可能是 0，但其实已经干净了）
        cleaned = info['sinks'] or info['wrappers']
        print('  [ USB ] 已关闭独占设置；%s'
              % ('残留的独占进程/包装已清理' if cleaned else '没有残留进程'))
    return info


def ensure_guard():
    """把 Termux 层面的看门狗拉起来（单实例，靠 usb_guard.sh 自己判断）。"""
    if not os.path.isfile(GUARD):
        return False
    try:
        if subprocess.run(['pgrep', '-f', 'usb_guard[.]sh'],
                          capture_output=True, timeout=5).returncode == 0:
            return True
        subprocess.Popen(['sh', GUARD], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True
    except Exception:
        return False

# 实测描述符：alt -> 单包(1ms)最大字节数，对应 16/24/32bit
ALT_MPS = {2: 192, 3: 288, 4: 384}
RATES = (44100, 48000, 96000, 192000, 384000)


# ==================== 设置（统一存在 progress.json 的 settings 里） ====================
# 键名：
#   usb_exclusive   是否开启 USB 独占输出
#   usb_device      上次授权的设备路径
#   perfect_output  极致完美输出（源格式直送，不做任何处理）
#   volume_mode     hw = 用硬件音量（50 刻度） / sw = 用软件音量
#   volume_step     0~50，每格 2%，只在 hw 模式生效
VOLUME_STEPS = 50
# 没有配置时的默认音量（格数）：20/50 = 40%，和 dacprofiles.DEFAULT_DEVICE_SETTINGS 对齐。
# 以前这里的缺省是 VOLUME_STEPS(=50) → 相当于 100%，
# 于是"user_data 被删掉 / 全新安装"后：vol 显示 100%、通知显示 100%，
# 起播时还会把这个 100% 写回系统 STREAM_MUSIC，一开播就炸音量（2026-12-14 实测）。
DEFAULT_VOLUME_STEP = 20

# ==================== 平台能力（缺什么就降级什么，不抛异常） ====================
IS_WINDOWS = sys.platform.startswith('win')
IS_MACOS = sys.platform == 'darwin'
IS_ANDROID = (sys.platform.startswith('android')
              or 'com.termux' in os.environ.get('PREFIX', ''))
HAS_TERMUX_USB = bool(shutil.which('termux-usb'))
HAS_MKFIFO = hasattr(os, 'mkfifo')
_SIG_PAUSE = getattr(signal, 'SIGUSR1', None)     # Windows 没有，直接 None
_SIG_RESUME = getattr(signal, 'SIGUSR2', None)
_SIG_STOP = getattr(signal, 'SIGSTOP', None)
_SIG_CONT = getattr(signal, 'SIGCONT', None)


def platform_note():
    """给用户看的一句话平台说明。

    注意：桌面上"usbfs 直连"用不了，但【独占照样可用】—— 走的是 mpv 的
    WASAPI 独占（Windows）/ ALSA hw: 直通（Linux）。以前这里写死
    "Windows（USB 独占不可用，走系统混音输出）"，于是 sys-compat 一屏里
    上一行说"独占不可用"、下一行又说"独占输出可用"，自己打自己。
    """
    if IS_ANDROID and HAS_TERMUX_USB:
        return 'Termux（无 root，usbfs 独占可用）'
    if IS_WINDOWS:
        return 'Windows（WASAPI 独占可用，硬件音量走 pycaw）'
    if IS_MACOS:
        return 'macOS（CoreAudio 独占暂未实现，只走系统输出）'
    if IS_ANDROID:
        return 'Android/Termux（缺 termux.usb 接口，独占不可用）'
    return 'Linux（ALSA hw: 直通独占可用；usbfs 直连是 Termux 专有）'


def usb_supported():
    """当前平台能不能跑 USB 独占。返回 (bool, 原因)。"""
    if not HAS_TERMUX_USB:
        return False, '当前环境没有 termux-usb（需要 Termux + termux-api 包 + Termux:API 应用）'
    if not HAS_MKFIFO:
        return False, '当前平台没有 mkfifo，无法实时控制硬件音量'
    return True, 'ok'



def current_dac_key():
    """当前输出设备的标识。

    Android(Termux)：vid:pid（例如 0020:0b21）
    Windows        ：windows::wasapi/{uuid}
    Linux          ：linux::alsa/hw:1,0
    macOS          ：macos::coreaudio/...（暂未启用独占，只走系统输出）

    这样每台设备/每个端点各存一份配置，跨平台不会互相串用。
    注意：这里只用"原始"设置，不能调用 _settings()（会递归）。
    """
    try:
        from utils import exclusive
        _b = exclusive.detect_backend()
    except Exception:
        _b = 'termux'
    if _b != 'termux':
        try:
            _cfg = exclusive.get_config() or {}
        except Exception:
            _cfg = {}
        _ident = _cfg.get('device') or 'default'
        if sys.platform.startswith('win'):
            _plat = 'windows'
        elif sys.platform.startswith('linux'):
            _plat = 'linux'
        elif sys.platform == 'darwin':
            _plat = 'macos'
        else:
            _plat = sys.platform or 'other'
        return '%s::%s' % (_plat, _ident)

    from utils.storage import load_settings
    st = load_settings()
    dev = st.get('usb_device') or ''
    try:
        d = load_profiles()
        key = (d.get('paths') or {}).get(dev)
        if key:
            return key
    except Exception:
        pass
    vp = st.get('usb_vidpid')
    return vp or None


def current_dac_name():
    key = current_dac_key()
    try:
        from utils import dacprofiles
        d = dacprofiles.get_device(key) or {}
        if d.get('name'):
            return d['name']
    except Exception:
        pass
    # 兜底：直接从拓扑缓存里读产品名。
    # 这里【不能】调 get_profile()：那条路是
    #   get_profile → pick_device → _settings → current_dac_name
    # 绕回来就无限递归（v1.5.0_cli 的启动崩溃就是这么来的）。
    try:
        d = load_profiles()
        prof = (d.get('profiles') or {}).get(key) or {}
        if isinstance(prof, dict) and prof.get('product'):
            return prof['product']
    except Exception:
        pass
    return ''


def caps_hint_for(key):
    """从 usb_devices.json 里取某台设备探测到的能力（只读缓存，不递归）。"""
    if not key:
        return None
    try:
        d = load_profiles()
        prof = (d.get('profiles') or {}).get(key)
        if not isinstance(prof, dict) or not valid_profile(prof):
            return None
        hint = {k: prof.get(k) for k in
                ('vid', 'pid', 'product', 'uac2', 'ac_iface', 'as_iface', 'ep_out',
                 'clock_id', 'unit_id', 'has_volume', 'capture_iface', 'alts',
                 'rates', 'bit_depths', 'rate_source')}
        return hint
    except Exception:
        return None


_IN_SETTINGS = {'depth': 0}


def _settings():
    """全局设置 + 当前 DAC 的专属设置（后者覆盖前者）。

    设备相关项不再从全局继承：每台 DAC 只用自己的档案（没有就用最低标准）。
    唯一例外是"迁移"——如果全局设置当初就是在这台设备上调的
    （settings.usb_vidpid 等于它），第一次见面时抄一份过来，之后两者独立。
    """
    from utils.storage import load_settings
    # 重入保护：_settings() 里会问"当前 DAC 叫什么名字"，那条路可能又转回来要设置
    # （current_dac_name → get_profile → pick_device → _settings），以前就是这么递归到
    # RecursionError、播放器启动直接崩的。第二次进来只给原始全局设置，不再碰档案。
    if _IN_SETTINGS['depth'] > 0:
        return load_settings()
    _IN_SETTINGS['depth'] += 1
    try:
        return _settings_inner(load_settings())
    finally:
        _IN_SETTINGS['depth'] -= 1


def _settings_inner(base):
    key = current_dac_key()
    if key:
        try:
            from utils import dacprofiles
            stored = dacprofiles.get_settings(key)
            # 档案不全（比如只存过一两个键）就按能力补齐，避免半份配置
            try:
                caps = caps_hint_for(key)
                if caps and len(stored) < len(dacprofiles.DEFAULT_DEVICE_SETTINGS):
                    dacprofiles.ensure_device(key, name=current_dac_name(), caps=caps)
                    stored = dacprofiles.get_settings(key)
            except Exception:
                pass
            if not stored and base.get('usb_vidpid') == key:
                migrate = {k: v for k, v in base.items() if k in dacprofiles.DEVICE_SCOPED}
                if migrate:
                    dacprofiles.patch_settings(key, migrate, name=current_dac_name())
                    stored = dacprofiles.get_settings(key)
            merged = dict(dacprofiles.DEFAULT_DEVICE_SETTINGS)
            merged.update(stored)
            base.update(merged)
        except Exception:
            pass
    return base


def _patch_settings(patch):
    """设备相关的键写进 dac_profiles.json，其余仍写 progress.json。

    注意"设备没插着"的情况：这时 current_dac_key() 是空的，
    而 _settings() 会把【设备档案里的值】盖在全局值上面。
    以前这种写入只落到 progress.json，于是用户明明敲了 usb rate auto，
    插上小尾巴后又回到档案里那份 48000 —— 看起来像"设置不生效/强锁没解除"。
    现在没有当前设备时，把这类键同时写进所有记住过的设备档案里。
    """
    from utils.storage import save_settings
    try:
        from utils import dacprofiles
    except Exception:
        return save_settings(patch)
    key = current_dac_key()
    dev_patch = {k: v for k, v in (patch or {}).items() if k in dacprofiles.DEVICE_SCOPED}
    rest = {k: v for k, v in (patch or {}).items() if k not in dev_patch}
    ok = True
    if dev_patch and key:
        ok = dacprofiles.patch_settings(key, dev_patch, name=current_dac_name()) and ok
    elif dev_patch:
        try:
            remembered = list(((dacprofiles._read().get('devices') or {})).keys())
        except Exception:
            remembered = []
        for k in remembered:
            ok = dacprofiles.patch_settings(k, dev_patch) and ok
        ok = save_settings(dev_patch) and ok      # 没有设备时也存一份全局，兜底
    if rest:
        ok = save_settings(rest) and ok
    return ok


def load_config():
    """返回 {'enabled': bool, 'device': str}（兼容老键名 usb_*）。"""
    s = _settings()
    enabled = s.get('ex_enabled')
    if enabled is None:
        enabled = s.get('usb_exclusive')
    return {'enabled': bool(enabled),
            'device': s.get('ex_device') or s.get('usb_device') or ''}


def save_config(data):
    """只接受 enabled / device 两个键；新旧键名一起写，避免两处设置打架。"""
    patch = {}
    if 'enabled' in data:
        patch['usb_exclusive'] = bool(data['enabled'])
        patch['ex_enabled'] = bool(data['enabled'])
    if 'device' in data:
        patch['usb_device'] = data['device']
        patch['ex_device'] = data['device']
    return _patch_settings(patch)


def perfect_enabled():
    return bool(_settings().get('perfect_output'))


def set_perfect(on):
    return _patch_settings({'perfect_output': bool(on)})


def warmup_enabled():
    v = _settings().get('usb_warmup')
    return True if v is None else bool(v)


def set_warmup(on):
    return _patch_settings({'usb_warmup': bool(on)})


_WARMED = {'rate': 0}


def warmup_rate(rate, seconds=1.0):
    """借系统输出把 USB 声卡的时钟设成 rate，再让 usbsink 抢占。

    背景：内核 usbfs 不允许我们直接发 UAC2 采样率请求，
    但内核驱动自己可以。所以先用 mpv 走系统输出播一段"目标采样率的静音"，
    ALSA 就会把设备时钟设好；设备会记住这个时钟，随后我们抢过来按同一速率发数据。
    返回 (ok, 说明)。
    """
    mpv = shutil.which('mpv')
    if not mpv:
        return False, '缺少 mpv，无法预热采样率'
    rate = int(rate)
    if rate <= 0:
        return False, '采样率无效'
    if _WARMED['rate'] == rate:
        return True, '设备时钟已经预热过 %d Hz，跳过' % rate
    cmd = [mpv, '--no-video', '--no-terminal', '--really-quiet',
           '--audio-samplerate=%d' % rate, '--audio-channels=stereo',
           'av://lavfi:anullsrc=r=%d:cl=stereo' % rate]
    try:
        subprocess.run(cmd, timeout=max(0.4, float(seconds)),
                       stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        pass
    except Exception as exc:
        return False, '预热失败：%r' % exc
    time.sleep(0.6)       # 等 ALSA 彻底关掉设备（太短会抢不到，报 busy）
    _WARMED['rate'] = rate
    return True, '已用系统输出把设备时钟预热到 %d Hz' % rate


def get_buffer_ms():
    """总缓冲窗口（毫秒）。同时决定 URB 数量和发送提前量。"""
    try:
        v = int(_settings().get('usb_buffer_ms', 40))
    except Exception:
        v = 40
    return max(8, min(200, v))


def set_buffer_ms(ms):
    ms = max(8, min(200, int(ms)))
    _patch_settings({'usb_buffer_ms': ms})
    return ms


def get_release_wait():
    """抢占前等系统放开设备的时长（对应 Poweramp 的"暂停时释放 USB DAC"）。"""
    try:
        v = int(_settings().get('usb_release_wait', 800))
    except Exception:
        v = 800
    return max(0, min(5000, v))


def set_release_wait(ms):
    ms = max(0, min(5000, int(ms)))
    _patch_settings({'usb_release_wait': ms})
    return ms


def get_reconfig_wait():
    """采样率变化时的静默窗口（对应 Poweramp 的"重新配置延迟 500ms"）。"""
    try:
        v = int(_settings().get('usb_reconfig_wait', 500))
    except Exception:
        v = 500
    return max(0, min(3000, v))


def set_reconfig_wait(ms):
    ms = max(0, min(3000, int(ms)))
    _patch_settings({'usb_reconfig_wait': ms})
    return ms


_LAST = {'rate': 0}


def note_rate(rate):
    """记录上次输出的采样率；返回 (是否变化, 上次值)。"""
    rate = int(rate or 0)
    last = _LAST['rate']
    changed = bool(last) and rate != last
    _LAST['rate'] = rate
    return changed, last


def get_rate_lock():
    """强制输出采样率（0 = 跟随源文件）。用来对付改不了时钟的设备。"""
    try:
        return int(_settings().get('usb_rate_lock') or 0)
    except Exception:
        return 0


def set_rate_lock(rate):
    rate = max(0, int(rate))
    _patch_settings({'usb_rate_lock': rate})
    return rate


BITS_FLEX = 'f32'          # "32bit 灵活"：能送 32 就送，不行自动降 24 / 16


def get_bits_lock():
    """强制输出位深。

    返回 （跟随源文件）/ 16 / 24 / 32 / 'f32'（32bit 灵活：float32 计算精度，
    设备能收 32 bit 直送，收不了就自动降到 24 或 16）。
    """
    v = _settings().get('usb_bits_lock')
    if isinstance(v, str):
        v = v.strip().lower()
        if v in ('f32', '32f', 'float', 'float32', 'flt'):
            return BITS_FLEX
        try:
            v = int(float(v))
        except Exception:
            return 0
    try:
        v = int(v or 0)
    except Exception:
        return 0
    return v if v in (16, 24, 32) else 0


def set_bits_lock(bits):
    if isinstance(bits, str):
        b = bits.strip().lower()
        if b in ('f32', '32f', 'float', 'float32', 'flt', '灵活'):
            _patch_settings({'usb_bits_lock': BITS_FLEX})
            return BITS_FLEX
    try:
        bits = int(bits or 0)
    except Exception:
        bits = 0
    if bits not in (0, 16, 24, 32):
        bits = 0
    _patch_settings({'usb_bits_lock': bits})
    return bits


def bits_lock_note():
    """给界面用的一句话。"""
    v = get_bits_lock()
    if v == BITS_FLEX:
        return 'float32 精度计算，设备不支持会降级为 24/16 bit）'
    return ('%d bit（锁定）' % v) if v else '跟随源文件'


def get_volume_mode():
    return 'sw' if _settings().get('volume_mode') == 'sw' else 'hw'


def set_volume_mode(mode):
    return _patch_settings({'volume_mode': 'sw' if mode == 'sw' else 'hw'})


def cached_profile():
    """只读本地拓扑缓存，绝不跑 termux-usb（UI / 快速判断专用）。

    给 volume_mode_effective / vol / status 这类"随时会被敲"的路径用：
    get_profile() 会经过 pick_device() → termux-usb -l，Termux:API 一卡就跟着卡 3 秒。
    """
    try:
        from utils.storage import load_settings
        st = load_settings()
        d = load_profiles()
        dev = st.get('usb_device') or st.get('ex_device')
        key = (d.get('paths') or {}).get(dev) if dev else None
        key = key or st.get('usb_vidpid')
        prof = (d.get('profiles') or {}).get(key) if key else None
        if isinstance(prof, dict) and valid_profile(prof):
            return _tagged(prof, 'cache')
    except Exception:
        pass
    return _tagged(DEFAULT_PROFILE, 'default')


def volume_mode_effective(live_usb=None, profile=None):
    """实际生效的音量方式（用来告诉用户"你现在按的是什么音量"）。

    存下来的 volume_mode 只是"偏好"，真正能不能用硬件音量有三个前提：
      1) 设备插着（拔掉耳机/小尾巴之后就没有 UAC2 Feature Unit 可写）
      2) USB 独占真的在跑（走系统混音时只能是软件增益）
      3) 设备的拓扑档案里有音量单元（没探测过的设备按"没有"算）
    三条缺一条，就是软件音量 —— 以前这里只认存下来的偏好，
    所以拔了耳机、或者没开独占，vol 还一路显示"硬件音量"，
    用户调的其实是软件增益，模式和显示对不上。
    """
    want = get_volume_mode()
    if want != 'hw':
        return 'sw'
    try:
        if live_usb is None:
            # 这里【不能】去问 termux-usb -l：它卡住的时候 vol / status 会跟着卡十几秒。
            # 用"独占开着 + 记住过一条设备路径"来判断就够了。
            from utils.storage import load_settings
            st = load_settings()
            live_usb = bool(load_config().get('enabled')
                            and (st.get('usb_device') or st.get('ex_device')))
        if not live_usb:
            return 'sw'
        if profile is None:
            profile = cached_profile()
        if isinstance(profile, dict) and profile.get('has_volume') is False:
            return 'sw'
    except Exception:
        return 'sw'
    return 'hw'


def volume_mode_note(live_usb=None):
    """给界面用的一句话：当前音量方式是哪种、为什么。"""
    want = get_volume_mode()
    eff = volume_mode_effective(live_usb)
    if want == eff == 'hw':
        return '硬件音量'
    if want == 'sw':
        return '软件音量'
    # 存的是 hw，实际回落成 sw
    try:
        from utils.storage import load_settings
        st = load_settings()
        if live_usb is False:
            why = '当前没有在跑 USB 独占'
        elif not load_config().get('enabled'):
            why = '未开启 USB 独占'
        elif not (st.get('usb_device') or st.get('ex_device')):
            why = '该 USB 设备暂未探测（请执行一次 audio-usb probe）'
        else:
            why = '当前设备没有可用的硬件音量单元'
    except Exception:
        why = '当前无法使用硬件音量'
    return '软件音量（%s，已自动回落）' % why


def get_volume_step():
    try:
        v = int(_settings().get('volume_step', DEFAULT_VOLUME_STEP))
    except Exception:
        v = DEFAULT_VOLUME_STEP
    return max(0, min(VOLUME_STEPS, v))


def set_volume_step(step):
    step = max(0, min(VOLUME_STEPS, int(step)))
    _patch_settings({'volume_step': step})
    return step


MICRO_CHOICES = (1000, 2000, 4000, 8000)   # 发包粒度（每秒多少包）

# USB 2.0 高速的等时帧就是 125µs，一个端点每微帧只能有一个等时包，
# 所以"比 125µs 更细"在物理上做不到。
# 再往上加"设备压力"只能靠加深队列（更多 URB）和压缩提前量，
# 这两档就是干这个用的：
# 发包档位表：0 = 微帧时间最小（压力最大），数字越大越省
#   hz   : 每秒多少个包（8000=125µs/包，1000=1ms/包）
#   urbs : URB 队列深度（越多，内核手里缓冲越厚，调度开销也越大）
#   lead : 提前量 ms（越小越激进，抗抖余量越少）
MICRO_LEVELS = [
    {"lv": 0, "name": "insane", "hz": 8000, "urbs": 32, "lead": 8.0,
     "note": "125µs/包 + 32 URB + 领先 8ms：极限档，队列最深、余量最小"},
    {"lv": 1, "name": "turbo", "hz": 8000, "urbs": 24, "lead": 20.0,
     "note": "125µs/包 + 24 URB + 领先 15ms：激进档"},
    {"lv": 2, "name": "standard", "hz": 8000, "urbs": 16, "lead": 45.0,
     "note": "125µs/包 + 16 URB + 领先 30ms：标准微帧档（推荐起点）"},
    {"lv": 3, "name": "half", "hz": 4000, "urbs": 8, "lead": 45.0,
     "note": "250µs/包 + 8 URB：压力中等"},
    {"lv": 4, "name": "quarter", "hz": 2000, "urbs": 8, "lead": 50.0,
     "note": "500µs/包 + 8 URB：更省，突发更大"},
    {"lv": 5, "name": "coarse", "hz": 1000, "urbs": 10, "lead": 80.0,
     "note": "1ms/包 + 10 URB：最省，48k 可能没声（会退回 44.1k）"},
]


def get_micro_level():
    """当前档位号（0~5）。"""
    try:
        lv = int(_settings().get("usb_micro_level", -1))
    except Exception:
        lv = -1
    if 0 <= lv < len(MICRO_LEVELS):
        return lv
    # 兼容旧设置
    hz = get_micro_hz()
    for d in MICRO_LEVELS:
        if d["hz"] == hz and d["lv"] == 2:
            return 2
    for d in MICRO_LEVELS:
        if d["hz"] == hz:
            return d["lv"]
    return 2


def set_micro_level(lv):
    lv = max(0, min(len(MICRO_LEVELS) - 1, int(lv)))
    d = MICRO_LEVELS[lv]
    _patch_settings({"usb_micro_level": lv,
                     "usb_micro_hz": d["hz"],
                     "usb_micro": d["hz"] > 1000,
                     "usb_urb_count": d["urbs"],
                     "usb_lead_ms": d["lead"]})
    return lv


def micro_level_info(lv=None):
    if lv is None:
        lv = get_micro_level()
    return MICRO_LEVELS[lv]


def known_rates():
    """实测播放成功过的采样率（用来补全设备能力，兼容只写不读的小尾巴）。"""
    v = _settings().get('usb_known_rates')
    if isinstance(v, list):
        try:
            return sorted({int(x) for x in v if int(x) > 0})
        except Exception:
            return []
    return []


def mark_rate_ok(hz):
    """【已停用，只为兼容旧调用保留】某档采样率播放成功就记进 usb_known_rates。

    现在 DAC 能力只认 dac_caps.json 的实测值：这个接口会把"用户硬切到设备不支持
    的档位"也记成能力（dac_profiles.json 里那串 44100/48000 就是这么来的），
    所以调用点（core/player.py）已经删掉，不要再用它补能力。
    """
    hz = int(hz or 0)
    if hz <= 0:
        return
    cur = set(known_rates())
    if hz not in cur:
        cur.add(hz)
        _patch_settings({'usb_known_rates': sorted(cur)})
    # 这档这次跑通了，就从"坏档位"里摘掉
    try:
        bad = set(known_bad_rates())
        if hz in bad:
            bad.discard(hz)
            _patch_settings({'usb_bad_rates': sorted(bad)})
    except Exception:
        pass
    return sorted(cur)


def known_bad_rates():
    """试过、确实起不来的采样率（避免每次播放都拿它撞一次墙）。"""
    v = _settings().get('usb_bad_rates')
    if isinstance(v, list):
        try:
            return sorted({int(x) for x in v if int(x) > 0})
        except Exception:
            return []
    return []


def mark_rate_bad(hz):
    """某档采样率实测起不来（设备明确不接受这个格式）：记一笔，下次不再优先试它。

    注意只有"格式/采样率被拒"才该调这里。Termux:API 卡住、接口被占、授权失败
    这些和采样率无关，记下来会把好好的一档永久拉黑。
    """
    hz = int(hz or 0)
    if hz <= 0:
        return known_bad_rates()
    cur = set(known_bad_rates())
    cur.add(hz)
    _patch_settings({'usb_bad_rates': sorted(cur)})
    return sorted(cur)


def clear_bad_rates():
    """清空坏档位记忆（usb rate auto 会顺手调一次）。"""
    try:
        _patch_settings({'usb_bad_rates': []})
    except Exception:
        pass
    return []


def lowcpu_enabled():
    """"省 CPU 模式"：≤48k 时改回 1ms 一大包（1000 包/秒）。默认关。

    默认用微帧（8000 包/秒）：8 个微帧槽填满，丢一个包只损 125us，听不出来；
    1ms 大包是 8 倍突发，一受干扰就丢整整 1ms，而且 48k 时正好顶满 mps
    （这台 CX31993 会不认）。只有系统实在忙不过来才开：usb lowcpu on
    """
    try:
        return bool(_settings().get('usb_lowcpu'))
    except Exception:
        return False


def set_lowcpu(on):
    return bool(_patch_settings({'usb_lowcpu': bool(on)}))


def get_micro_hz():
    """发包粒度：1000=每 1ms 一包；8000=每 125µs 一包（高速微帧）。"""
    v = _settings().get('usb_micro_hz')
    if v is None:
        return 8000 if _settings().get('usb_micro') else 1000
    try:
        v = int(v)
    except Exception:
        return 1000
    return v if v in MICRO_CHOICES else 1000


def set_micro_hz(hz):
    hz = int(hz)
    if hz not in MICRO_CHOICES:
        hz = 1000
    _patch_settings({'usb_micro_hz': hz, 'usb_micro': hz > 1000})
    return hz


def get_resample_cutoff(default=99):
    """重采样截止频率比率（1~99%）。100% 会碰到奈奎斯特，所以封顶 99。"""
    try:
        v = int(_settings().get('resample_cutoff', default))
    except Exception:
        v = default
    return max(1, min(99, v))


def set_resample_cutoff(pct):
    v = max(1, min(99, int(pct)))
    _patch_settings({'resample_cutoff': v})
    return v


def get_usb_volume(default=40):
    """独占输出用的音量（0~100），存在 progress.json 的 settings 里。

    为什么需要它：小尾巴每次重新独占（拔插、重新授权）硬件音量都会回到 0 dB，
    听感就是"每次都是满音量"。起播后按这个值重新下发一次即可。
    """
    try:
        v = _settings().get('usb_volume_pct')
        if v is None:
            return int(default)
        return max(0, min(100, int(v)))
    except Exception:
        return int(default)


def set_usb_volume(pct):
    pct = max(0, min(100, int(pct)))
    _patch_settings({'usb_volume_pct': pct})
    # 同时同步 50 刻度，保持 vol 指令显示一致（每格 2%）
    try:
        _patch_settings({'volume_step': int(round(pct / 2.0))})
    except Exception:
        pass
    return pct


def get_log_level(default=1):
    """usb_sink.log 的详细级别：0 只记异常 / 1 健康 5 秒一行 / 2 每秒全量。"""
    try:
        v = _settings().get('usb_log_level')
        if v is None:
            return int(default)
        return max(0, min(2, int(v)))
    except Exception:
        return int(default)


def set_log_level(level):
    level = max(0, min(2, int(level)))
    _patch_settings({'usb_log_level': level})
    return level


def pack_log(path, keep=1):
    """把日志压成 path + '.1.gz'（保留最近 keep 份），原文件清空。

    文本日志压缩率通常 8~15 倍，usb_sink.log 这种"每秒一行"的尤其明显。
    用 gzip 而不是直接改名：磁盘占用立刻降下来，内容也一条不少。
    """
    import gzip
    try:
        if not os.path.exists(path) or os.path.getsize(path) <= 0:
            return False
        dst = path + '.1.gz'
        if keep <= 1:
            pass
        else:
            for i in range(keep, 0, -1):
                src_i = path + '.1.gz' if i == 1 else path + ('.%d.gz' % i)
                dst_i = path + ('.%d.gz' % (i + 1))
                if os.path.exists(src_i):
                    try:
                        os.replace(src_i, dst_i)
                    except Exception:
                        pass
        with open(path, 'rb') as fin, gzip.open(dst, 'wb', compresslevel=9) as fout:
            while True:
                chunk = fin.read(1 << 20)
                if not chunk:
                    break
                fout.write(chunk)
        open(path, 'w').close()          # 截断当前文件，继续往里写
        return True
    except Exception:
        return False


def get_vol_boost(default=10):
    """硬件音量的响度补偿（百分点，默认 +10）。

    硬件音量走的是 gain = p^1.8 的感知曲线：vol 50 只相当于 -10.8 dB，
    小尾巴推耳机偏小。这个补偿把"要下发给设备的百分比"整体抬 N 个点
    （50 -> 60 大约多 2.8 dB），100% 封顶。
    0 = 关闭补偿，回到原来的曲线。
    """
    try:
        v = _settings().get('usb_vol_boost')
        if v is None:
            return int(default)
        return max(0, min(40, int(v)))
    except Exception:
        return int(default)


def set_vol_boost(pct):
    pct = max(0, min(40, int(pct)))
    _patch_settings({'usb_vol_boost': pct})
    return pct


def volume_percent(step=None):
    """50 格 -> 0~100%（每格 2%）。"""
    if step is None:
        step = get_volume_step()
    return int(round(step * 100.0 / VOLUME_STEPS))


def legacy_import():
    """老版本 usb_exclusive.json 的设置迁移到 progress.json（只做一次）。"""
    try:
        if not os.path.exists(CONFIG_FILE):
            return
        with open(CONFIG_FILE, 'r', encoding='utf-8') as f:
            old = json.load(f)
        if isinstance(old, dict) and old.get('device') and 'usb_device' not in _settings():
            patch = {'usb_device': old.get('device'),
                     'usb_exclusive': bool(old.get('enabled'))}
            _patch_settings(patch)
        os.remove(CONFIG_FILE)
    except Exception:
        pass


# ==================== 本次运行是否"已武装"独占 ====================
# 用户要求：不要自动恢复独占，也不要每 5 秒去轮询设备。
# 所以独占改成"手动开"：只有这一次运行里敲过 usb on（并且授权成功）才走独占，
# 重开播放器就回到系统输出，直到再次 usb on。
_SESSION = {'armed': False}


def usb_armed():
    return bool(_SESSION.get('armed'))


def arm_usb():
    _SESSION['armed'] = True
    reset_usb_session()          # 顺便清掉"本次不再尝试"的锁
    return True


def disarm_usb():
    _SESSION['armed'] = False
    return True


_NOTICE_ONCE = {'usb_unsupported': False}
_VOLNOTE = {'said': False}          # "这设备没音量单元"只提示一次，别每首歌刷


def should_try_usb():
    """这次运行要不要试着走 USB 独占。

    设置里开着、而且当前平台真有 termux-usb 才试；
    平台不支持时只提示一次（避免每首歌刷一遍"回退系统输出"）。
    """
    legacy_import()
    cfg = load_config()
    if not cfg.get('enabled'):
        return False
    if not usb_armed():
        # 设置里存着"上次开着"，但这次没手动 usb on —— 不碰设备，老老实实走系统输出。
        # 以前这里会自动抢设备，于是没授权也会"以为独占成功"，还会把歌浪费掉。
        return False
    ok, why = usb_supported()
    if not ok:
        if not _NOTICE_ONCE['usb_unsupported']:
            _NOTICE_ONCE['usb_unsupported'] = True
            print('[ USB ] ' + why)
            print('[ USB ] 本次运行改用系统输出（独占设置仍保留，回到 Termux 自动生效）')
        return False
    return True


def get_forced_device():
    if not should_try_usb():
        return None
    return load_config()


def missing_binaries():
    """产物里缺哪些（usbsink / usbsink-launch / usbprobe）。"""
    return [n for n, f in (('usbprobe', PROBE), ('usbsink', SINK),
                           ('usbsink-launch', LAUNCH)) if not os.path.isfile(f)]


def probe_needs_libusb():
    """usbprobe 是不是动态链接 libusb（-static 编出来的就不需要系统库）。"""
    try:
        with open(PROBE, 'rb') as f:
            return b'libusb-1.0.so' in f.read()
    except Exception:
        return True


def have_tools():
    ok, why = usb_supported()
    if not ok:
        return False, why
    missing = missing_binaries()
    if missing:
        return False, '缺少 %s（先跑 bash tools/build.sh）' % '、'.join(missing)
    # 产物在、但动态链接的 usbprobe 找不到 libusb-1.0.so：
    # 光看文件在不在会漏掉这种，结果就是跑到一半 CANNOT LINK EXECUTABLE。
    if probe_needs_libusb() and not libusb_present():
        return False, '缺少 libusb-1.0.so（usbprobe 动态链接它，装上就好：apt install libusb）'
    return True, 'ok'


# ==================== 依赖自举（只针对 Termux） ====================
# 用户在"既没有预编译产物、又没装 libusb"的干净环境里第一次用 USB 时：
#   1) 先用 apt 装 libusb（用户明确要求用 apt，不用 pkg）；
#   2) 装好就直接调 tools/build.sh 现场编译；
#   3) 装不上就退回"系统输出"（不影响播放），并告诉他怎么自己下 libusb 手动放进来。
# 非 Termux（Windows / 桌面 Linux）一律不碰：那边走 mpv 的 wasapi / alsa 后端，
# 根本不需要 libusb，也不该被拦。

PKG_LIBUSB = 'libusb'


def is_termux():
    return 'com.termux' in (os.environ.get('PREFIX') or '') or os.path.isdir(
        '/data/data/com.termux/files/usr')


def libusb_present():
    """libusb-1.0.so 在不在（自带的那份也算）。"""
    import glob
    for pat in (os.path.join(LIB_DIR, 'libusb-1.0.so*'),
                os.path.join(os.environ.get('PREFIX') or '/usr', 'lib', 'libusb-1.0.so*')):
        try:
            if glob.glob(pat):
                return True
        except Exception:
            pass
    return False


def compiler_present():
    return bool(shutil.which('gcc') or shutil.which('clang') or shutil.which('cc'))


def _apt_install(pkgs, timeout=300):
    """用 apt 装包（Termux 的 apt 就是 pkg 的底层，不需要 root）。返回 (ok, 尾部输出)。"""
    if not pkgs:
        return True, ''
    apt = shutil.which('apt') or shutil.which('apt-get')
    if not apt:
        return False, '这台机器上没有 apt'
    env = dict(os.environ)
    env.setdefault('DEBIAN_FRONTEND', 'noninteractive')
    tail = ''
    for extra in ((), ('update',)):          # 先直接装；索引太旧就先 update 再装
        try:
            if extra:
                subprocess.run([apt, 'update'], capture_output=True, text=True,
                               timeout=timeout, env=env)
            r = subprocess.run([apt, 'install', '-y'] + list(pkgs),
                               capture_output=True, text=True, timeout=timeout, env=env)
            out = ((r.stdout or '') + (r.stderr or '')).strip()
            tail = out.splitlines()[-1] if out else ''
            if r.returncode == 0:
                return True, tail
        except subprocess.TimeoutExpired:
            tail = 'apt 超时（网络太慢？）'
        except Exception as e:
            tail = str(e)[:120]
    return False, tail


def auto_build(verbose=True, timeout=600):
    """现场跑 tools/build.sh。返回 (ok, 说明)。"""
    script = os.path.join(_ROOT, 'tools', 'build.sh')
    if not os.path.isfile(script):
        return False, '找不到 tools/build.sh'
    bash = shutil.which('bash') or shutil.which('sh')
    if not bash:
        return False, '没有 bash'
    if verbose:
        print('  正在编译 C 产物（tools/build.sh）…')
    try:
        r = subprocess.run([bash, script], capture_output=True, text=True,
                           timeout=timeout, cwd=_ROOT)
    except subprocess.TimeoutExpired:
        return False, '编译超时'
    except Exception as e:
        return False, str(e)[:120]
    out = (r.stdout or '') + (r.stderr or '')
    if verbose:
        for ln in out.strip().splitlines()[-6:]:
            print('    ' + ln)
    if r.returncode != 0:
        tail = out.strip().splitlines()[-1] if out.strip() else '未知错误'
        return False, tail
    ensure_bin()
    return True, 'ok'


def ensure_ready(verbose=True, allow_install=True):
    """确保 USB 独占能用；缺什么补什么，补不上就明确说"退回系统输出"。

    返回 (ok, 说明)。ok=False 时调用方照常播放（走系统输出），不要拦。
    """
    ok, why = have_tools()
    if ok:
        return True, 'ok'
    if not is_termux():
        # Windows / 桌面 Linux：不需要 libusb，也不该被这套流程碰
        return False, why

    need_build = bool(missing_binaries())
    missing_pkgs = []
    if probe_needs_libusb() and not libusb_present():
        missing_pkgs.append(PKG_LIBUSB)
    if need_build and not compiler_present():
        missing_pkgs.append('clang')
    if missing_pkgs and not allow_install:
        return False, '缺少 %s' % '、'.join(missing_pkgs)

    if missing_pkgs:
        if verbose:
            print('  缺少 %s，正在用 apt 安装…' % '、'.join(missing_pkgs))
        ok_apt, tail = _apt_install(missing_pkgs)
        if not ok_apt:
            if verbose:
                print('  [ 错误 ] apt 安装失败：%s' % (tail or '未知原因'))
                print('    可以自己下 libusb 后手动放好：')
                print('      · 装好 libusb 后：apt install %s' % PKG_LIBUSB)
                print('      · 或把 libusb-1.0.so 放进 %s' % LIB_DIR)
                print('      · 预编译产物也可以直接从仓库 bin/%s/ 拿对应架构那份'
                      % abi_name())
                print('    暂时停止 USB 独占操作，播放继续走系统输出。')
            return False, 'apt 安装 %s 失败' % '、'.join(missing_pkgs)
        if verbose:
            print('  ✓ 安装完成：%s' % '、'.join(missing_pkgs))

    # 产物缺了才编译；产物都在、只是缺库的时候不重编（省时间，也不折腾）
    if need_build:
        ok_build, note = auto_build(verbose=verbose)
        if not ok_build:
            if verbose:
                print('  [ 错误 ] 编译失败：%s' % note)
                print('    也可以直接用仓库里预编译好的 bin/%s/（换手机时随项目一起拷过来即可）'
                      % abi_name())
                print('    暂时停止 USB 独占操作，播放继续走系统输出。')
            return False, '编译失败：%s' % note

    ok2, why2 = have_tools()
    if ok2:
        if verbose:
            print('  ✓ USB 独占已就绪（%s）' % BIN_DIR)
        return True, 'ok'
    return False, why2


# termux-usb -l 每次都要经 Termux:API 走一趟 Binder + 本地 socket，
# 调用太密会出现 "Termux:API Error: Connection refused"（客户端已经死了/被 Ctrl+C 打断，
# API 那边回结果时没人接），实测一次崩溃能刷出好几条。
# 这里加一个很短的缓存：2 秒内复用上一次结果，设备列表本来也不会 2 秒变一次。
_DEVS_CACHE = {'t': 0.0, 'v': [], 'ok': False, 'asked': False,
               'timeouts': 0, 'err': ''}
_DEVS_TTL = 2.0
# termux-usb -l 的正常耗时是几十毫秒；卡住时它会一直挂着不回。
# 以前超时给 15 秒，一旦 Termux:API 那边没响应，主循环就被钉住 15 秒 ——
# 表现就是"敲了命令半天没反应"，而且超时还被当成"没有设备"，
# 连累独占被判失败、整轮都回退系统输出。现在一律 3 秒封顶。
DEVS_TIMEOUT = 3.0


def _sweep_stuck_termux_api():
    """清掉卡死的 termux-usb 客户端（实测一次卡死能积几十个残留进程）。

    模式里用 lis[t] 是为了让 pkill 自己的命令行不匹配这个正则。
    """
    try:
        if not shutil.which('pkill'):    # Windows 没有 pkill
            return
        subprocess.run(['pkill', '-f', 'termux-api Usb -a lis[t]'],
                       capture_output=True, timeout=5)
    except Exception:
        pass


def list_devices(force=False, ttl=None, timeout=None):
    """列 USB 设备。默认 2 秒内复用缓存；force=True 强制真跑一次。

    查询失败（超时/异常）时【不再清空缓存、也不再假装"没设备"】：
    保留上一次成功的结果，并把 ok 标成 False，让上层能区分
      "查到了，确实没设备"  和  "没查成功，不知道"。
    """
    if not HAS_TERMUX_USB:
        # 非 Android（Windows/桌面 Linux）：没有 termux-usb，直接返回空，
        # 免得每次都触发一次 FileNotFoundError
        return []
    now = time.time()
    if not force and now - _DEVS_CACHE['t'] < (ttl if ttl is not None else _DEVS_TTL):
        return list(_DEVS_CACHE['v'])
    to = DEVS_TIMEOUT if timeout is None else max(0.5, float(timeout))
    try:
        r = subprocess.run(['termux-usb', '-l'], capture_output=True,
                           text=True, timeout=to)
        out = (r.stdout or '').strip()
        data = json.loads(out) if out else []
        data = data if isinstance(data, list) else []
        _DEVS_CACHE.update({'t': now, 'v': list(data), 'ok': True, 'asked': True,
                            'timeouts': 0, 'err': ''})
    except subprocess.TimeoutExpired:
        _DEVS_CACHE.update({'t': now, 'ok': False, 'asked': True,
                            'err': 'termux-usb -l 超时'})
        _DEVS_CACHE['timeouts'] = int(_DEVS_CACHE.get('timeouts') or 0) + 1
        _sweep_stuck_termux_api()
    except Exception as exc:
        _DEVS_CACHE.update({'t': now, 'ok': False, 'asked': True,
                            'err': str(exc)[:80]})
        _DEVS_CACHE['timeouts'] = int(_DEVS_CACHE.get('timeouts') or 0) + 1
    return list(_DEVS_CACHE['v'])


def devs_query_ok():
    """上一次 termux-usb -l 是否真的拿到了结果（False = 没查成功，别当成"没设备"）。"""
    return bool(_DEVS_CACHE.get('ok'))


def devs_query_failed():
    """查询失败（超时/异常）。

    注意：程序刚起来、一次都还没查过的时候返回 False ——
    "还没问过"不等于"问失败了"，否则启动时 info 会把没插的设备也报成 USB 直连。
    """
    if not _DEVS_CACHE.get('asked'):
        return False
    return not bool(_DEVS_CACHE.get('ok'))


def devs_query_error():
    return _DEVS_CACHE.get('err') or ''


def devs_query_timeouts():
    return int(_DEVS_CACHE.get('timeouts') or 0)


def pick_device(prefer=None):
    """选设备的优先级：
       1) 调用方指定的路径  2) 上次用的路径  3) 上次用的 VID:PID 现在挂在哪  4) 唯一设备

    另外两种情况分开处理：
      · termux-usb -l 查询成功、确实没有设备 -> 返回 None（真的没插）
      · 查询本身失败（Termux:API 卡住/超时）  -> 退回"上次用过的那条路径"，
        让上层去试。以前这里一律当成没设备，于是 API 一卡就误判"设备被拔"，
        连累独占被判连续失败、整轮降级成系统输出。
    """
    devs = list_devices()
    from utils.storage import load_settings
    st = load_settings()          # 只用到 usb_device / usb_vidpid（全局键），别走 _settings()
    recorded = (prefer or st.get('usb_device') or '')
    if not devs:
        if recorded and devs_query_failed():
            return recorded                 # 没查成功，先拿记住的那条去试
        return None
    for cand in (prefer, st.get('usb_device')):
        if cand and cand in devs:
            return cand
    want_id = st.get('usb_vidpid')
    if want_id:
        d = load_profiles()
        for path, key in (d.get('paths') or {}).items():
            if key == want_id and path in devs:
                return path
    return devs[0]


# ==================== 设备拓扑档案（探测一次，缓存复用） ====================
PROFILE_FILE = os.path.join(_ROOT, 'user_data', 'usb_devices.json')

# 没探测过的设备用这份兜底：16bit / 48kHz，不猜时钟源、不猜音量单元
DEFAULT_PROFILE = {
    'vid': '', 'pid': '',
    'manufacturer': '', 'product': 'USB 声卡（未探测）',
    'uac2': True, 'ac_iface': 0, 'as_iface': 1, 'ep_out': 1,
    'clock_id': -1, 'unit_id': -1, 'has_volume': False, 'capture_iface': -1,
    'alts': [
        {'alt': 1, 'bytes': 2, 'bits': 16, 'mps': 192, 'interval': 1},
    ],
}


CAPS_FILE = os.path.join(_ROOT, 'user_data', 'dac_caps.json')


def load_caps_cache():
    """读 user_data/dac_caps.json（dac_caps.py 现场测出来的能力）。

    这是「DAC 能力」的唯一实测来源：时钟源 GET_RANGE / 格式描述符 / UAC1 端点区间。
    返回 {vid:pid: {'rates': [...], 'bit_depths': [...], 'rate_source': str,
                    'not_verified': [...]}}
    """
    try:
        with open(CAPS_FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
    except Exception:
        return {}
    out = {}
    for key, dev in (d.get('devices') or {}).items():
        caps = (dev or {}).get('caps') or {}
        try:
            rates = sorted({int(r) for r in (caps.get('rates') or []) if int(r) > 0})
        except Exception:
            rates = []
        try:
            bits = sorted({int(b) for b in (caps.get('bit_depths') or []) if int(b) > 0})
        except Exception:
            bits = []
        if rates or bits:
            out[str(key).lower()] = {
                'rates': rates, 'bit_depths': bits,
                'rate_source': caps.get('rate_source') or 'dac_caps',
                'not_verified': list(caps.get('not_verified') or []),
            }
    return out


_caps_synced = {'v': False}


def sync_caps_to_profiles():
    """把 dac_caps.json 的实测能力抄进 usb_devices.json / dac_profiles.json。

    幂等、一个进程只跑一次；没有 dac_caps.json 就什么都不做。
      usb_devices.json  -> profiles[vid:pid] 加 rates / bit_depths / rate_source
                           （整体格式不变，只是多了这几个字段）
      dac_profiles.json -> caps 里同步一份，并把 usb_known_rates 纠正成实测值
                           （那里原来被"播成功就记住"的逻辑写脏了）
    """
    if _caps_synced['v']:
        return
    _caps_synced['v'] = True
    cache = load_caps_cache()
    if not cache:
        return
    try:
        d = load_profiles()
        dirty = False
        for key, c in cache.items():
            prof = (d.get('profiles') or {}).get(key)
            if not isinstance(prof, dict):
                continue
            _src = c.get('rate_source') or 'dac_caps'
            if (prof.get('rates') != c['rates']
                    or prof.get('bit_depths') != c['bit_depths']
                    or prof.get('rate_source') != _src
                    or prof.get('rates_source') != _src):
                prof['rates'] = c['rates']
                prof['bit_depths'] = c['bit_depths']
                prof['rate_source'] = c.get('rate_source') or 'dac_caps'
                prof['rates_source'] = prof['rate_source']
                dirty = True
        if dirty:
            save_profiles(d)
    except Exception:
        pass
    try:
        from utils import dacprofiles
        for key, c in cache.items():
            dev = dacprofiles.get_device(key)
            if not dev:
                continue
            caps = dict(dev.get('caps') or {})
            if (caps.get('rates') != c['rates']
                    or caps.get('bit_depths') != c['bit_depths']):
                caps['rates'] = c['rates']
                caps['bit_depths'] = c['bit_depths']
                caps['rate_source'] = c.get('rate_source') or 'dac_caps'
                dacprofiles.save_caps(key, caps)
            st = dacprofiles.get_settings(key) or {}
            if st.get('usb_known_rates') != c['rates']:
                dacprofiles.patch_settings(key, {'usb_known_rates': c['rates']})
    except Exception:
        pass


def _with_caps(prof):
    """把实测能力（rates / bit_depths）并进档案；没有实测数据就原样返回。

    并进去之后 device_caps() 里 profile['rates'] 直接命中，
    能力就是「实测值」，而不是描述符上限 + 猜。
    """
    if not isinstance(prof, dict):
        return prof
    key = (profile_key(prof) or '').lower()
    if not key:
        return prof
    c = load_caps_cache().get(key)
    if not c:
        return prof
    out = dict(prof)
    if c.get('rates'):
        out['rates'] = list(c['rates'])
        out['rates_source'] = c.get('rate_source') or 'dac_caps'
    if prof.get('rate_source') and not out.get('rates_source'):
        out['rates_source'] = prof.get('rate_source')
    if c.get('bit_depths'):
        out['bit_depths'] = list(c['bit_depths'])
    if c.get('not_verified'):
        out['rates_not_verified'] = list(c['not_verified'])
    return out


def load_profiles():
    """读取拓扑缓存：{'profiles': {vid:pid: profile}, 'paths': {路径: vid:pid}}"""
    try:
        with open(PROFILE_FILE, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {'profiles': {}, 'paths': {}}
        d.setdefault('profiles', {})
        d.setdefault('paths', {})
        return d
    except Exception:
        return {'profiles': {}, 'paths': {}}


def save_profiles(d):
    try:
        with open(PROFILE_FILE, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=4)
        return True
    except Exception:
        return False


def valid_profile(prof):
    """档案必须能真的拿去配置硬件，否则宁可当作没探测过。

    之前就是缓存了一份 as_iface=-1/alts=[] 的空档案，
    播放器拿着假参数去操作设备，把系统音频搞哑了。
    """
    if not isinstance(prof, dict):
        return False
    try:
        if int(prof.get('as_iface', -1)) < 0:
            return False
        if int(prof.get('ep_out', -1)) < 0:
            return False
    except Exception:
        return False
    alts = prof.get('alts') or []
    if not any(a.get('mps') and (a.get('bits') or a.get('bytes')) for a in alts):
        return False
    return True


def profile_key(prof):
    vid, pid = prof.get('vid'), prof.get('pid')
    if vid in (None, '', 'ffffffff') or pid in (None, '', 'ffffffff'):
        return None
    return '%s:%s' % (vid.lower(), pid.lower())


def _probe_cmd(dev, mode='json'):
    """跑 usbprobe 的命令行 + 环境。

    关键：termux-usb 的 -e 只能接一条命令，任何额外参数都可能被它判成"多余参数"，
    所以模式一律用 USBPROBE_MODE 环境变量传，命令行只留设备路径。
    """
    env = with_lib_env()
    env['USBPROBE_MODE'] = mode
    return ['termux-usb', '-r', '-E', '-e', PROBE, dev], env


def _explain_failure(text):
    """把 termux-usb / 后端的原始报错翻译成人话。"""
    low = (text or '').lower()
    if 'cannot link executable' in low or 'library \"libusb' in low \
            or 'libusb-1.0.so' in low and 'not found' in low:
        return ('usbprobe 加载不到 libusb-1.0.so（库被卸掉了？）。'
                '装上就好：apt install libusb（或 pkg install libusb）；'
                '实在装不了，把 libusb-1.0.so 放进 %s 也行。' % LIB_DIR)
    if 'no such device' in low:
        return ('设备句柄失效：设备在列表里，但系统拒绝 open。'
                '可能是上一次独占断开时系统没放开，把 USB 声卡拔下来再插上就好；'
                '插上后先跑 audio-usb test，成功再 audio-usb on。')
    if 'permission denied' in low or '权限' in (text or ''):
        return '权限不足：请在弹窗里点【确定】（如果没弹窗，用 audio-usb test 触发一次）'
    if 'too many arguments' in low:
        return '参数传递出错（内部问题，请看上面原始输出）'
    if 'busy' in low or '占用' in (text or ''):
        return '设备被别的程序占用：先 audio-usb off / 退出其它播放器，再拔插一次'
    if not text:
        return '没有任何输出（termux-api 无响应？请检查环境是否完整喵）'
    return text.strip().splitlines()[-1][:120]


def _profile_from_text(text, device=None, save=True):
    """从 usbprobe 的 stdout 里抠出 JSON 行，必要时写进缓存。"""
    import json as _json
    line = ''
    for ln in (text or '').splitlines():
        ln = ln.strip()
        if ln.startswith('{') and ln.endswith('}'):
            line = ln
    if not line:
        return None
    try:
        prof = _json.loads(line)
    except Exception:
        return None
    if not valid_profile(prof):
        return None
    if save:
        d = load_profiles()
        key = profile_key(prof)
        if key:
            # usbprobe 的 JSON 只有拓扑、没有能力字段；直接覆盖会把 probe_caps()
            # 写进去的 rates/bit_depths 冲掉（2026-12-14 实测：usb probe 之后
            # 能力又退回 descriptor，于是又出现"按源采样率瞎试"）
            old = (d.get('profiles') or {}).get(key) or {}
            for k in ('rates', 'bit_depths', 'rate_source', 'rates_source'):
                if k in old and k not in prof:
                    prof[k] = old[k]
            d['profiles'][key] = prof
        if device:
            d['paths'][device] = key or device
        save_profiles(d)
    return prof


def probe_profile(device=None, timeout=90, save=True):
    """跑 usbprobe json 拿到拓扑，写进缓存。返回 (profile, 说明)。"""
    ok, why = have_tools()
    if not ok:
        return None, why
    dev = device or pick_device()
    if not dev:
        return None, '没有检测到 USB 设备'
    cmd, env = _probe_cmd(dev, 'json')
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, '探测超时（可能没点确定）'
    text = ((r.stdout or '') + (r.stderr or '')).strip()
    line = ''
    for ln in text.splitlines():
        ln = ln.strip()
        if ln.startswith('{'):
            line = ln
            break
    if not line:
        return None, '探测失败：%s' % (text.splitlines()[-1] if text else '无输出')
    try:
        prof = json.loads(line)
    except Exception:
        return None, '探测输出无法解析：%s' % line[:80]
    key = profile_key(prof)
    if save:
        d = load_profiles()
        if key:
            d['profiles'][key] = prof
        d['paths'][dev] = key or dev
        save_profiles(d)
    remember_caps(prof)          # 顺手把能力快照写进 dac_profiles.json
    return prof, 'ok'


def _tagged(prof, source):
    p = dict(prof)
    p['_source'] = source        # 'cache' = 真探测过；'default' = 内置兜底
    return p


def remember_caps(profile=None):
    """把探测到的能力存进 dac_profiles.json，下次插同一台设备直接用。"""
    try:
        from utils import dacprofiles
        prof = profile or get_profile()
        key = dacprofiles.key_of(prof.get('vid'), prof.get('pid'))
        if not key:
            return False
        caps = {k: prof.get(k) for k in
                ('vid', 'pid', 'product', 'uac2', 'ac_iface', 'as_iface', 'ep_out',
                 'clock_id', 'unit_id', 'has_volume', 'capture_iface', 'alts')}
        ok = dacprofiles.save_caps(key, caps, name=prof.get('product'))
        # 探测完顺手按能力把默认参数补进这台设备（用户改过的项不覆盖）
        try:
            dacprofiles.seed_from_caps(key, caps, name=prof.get('product'))
            # UAC1（全速）设备必须用 1ms 发包；微帧档对它只会变成 1/8 数据量
            if not caps.get('uac2'):
                cur = dacprofiles.get_settings(key)
                if int(cur.get('usb_micro_level', 5) or 5) != 5:
                    dacprofiles.patch_settings(key, {
                        'usb_micro_level': 5, 'usb_micro_hz': 1000,
                        'usb_micro': False, 'usb_urb_count': 10,
                        'usb_lead_ms': 60.0})
        except Exception:
            pass
        return ok
    except Exception:
        return False


def _get_profile_raw(device=None):
    """取设备拓扑：路径缓存 -> VID:PID 缓存 -> 兜底档案（带 _source 标记）。"""
    try:
        sync_caps_to_profiles()          # 每进程一次：把实测能力抄进两份 json
    except Exception:
        pass
    dev = device or pick_device()
    d = load_profiles()
    key = (d.get('paths') or {}).get(dev) if dev else None
    if key and key in d['profiles'] and valid_profile(d['profiles'][key]):
        return _tagged(d['profiles'][key], 'cache')
    from utils.storage import load_settings
    vidpid = load_settings().get('usb_vidpid')
    # 这个路径上记的是另一台设备（换了一条尾巴）→ 不许把老档案套上去，
    # 否则 alt 表/位深全错，听感是一片电流声（老问题，别再犯）。
    if dev and key and vidpid and key != vidpid:
        return _tagged(DEFAULT_PROFILE, 'default')
    # 路径对不上（拔插之后 /dev/bus/usb/001/002 变成 003 之类）时，按 VID:PID 认设备。
    # 以前这里多写了一个 `key == vidpid` 的条件 —— key 是路径、vidpid 是 "06cb:1594"，
    # 永远不相等，于是这条支路是死代码：信息页拿着兜底档案（只有 16bit / mps 192）
    # 去算位深，明明设备有 24/32bit 的 alt，也会显示"设备吃不下 24 bit，降位"，
    # 跟播放器那句"源位深 24 bit 设备支持"自相矛盾。
    if vidpid and vidpid in d['profiles'] and valid_profile(d['profiles'][vidpid]):
        prof = _tagged(d['profiles'][vidpid], 'cache')
        # 顺手把新路径记下来，下次直接命中
        if dev:
            try:
                d['paths'][dev] = vidpid
                save_profiles(d)
            except Exception:
                pass
        return prof
    if not dev:
        # 没插设备：允许用上次那台（只是为了显示信息）
        if vidpid and vidpid in d['profiles'] and valid_profile(d['profiles'][vidpid]):
            return _tagged(d['profiles'][vidpid], 'cache')
    # 路径没记录、VID:PID 也对不上 —— 说明这是一台没探测过的设备。
    # 以前这里会"只有一个缓存档案就拿来用"，结果把 CX31993 的 alt 表套到别的尾巴上，
    # 位深/alt 全错，听感就是一片电流声。宁可用中性档案，也不要套错。
    return _tagged(DEFAULT_PROFILE, 'default')


def get_profile(device=None):
    """对外的 get_profile：拿到拓扑后把实测能力（rates/bit_depths）并进去。"""
    return _with_caps(_get_profile_raw(device))


def _alt_of(profile, bits):
    """在档案的 alt 表里找对应位深的设置，找不到返回 None。"""
    want = bits // 8
    for a in (profile.get('alts') or []):
        if a.get('bits') == bits or a.get('bytes') == want:
            return a
    return None


def mps_for(profile, bits):
    a = _alt_of(profile, bits)
    if a and a.get('mps'):
        return int(a['mps'])
    return ALT_MPS.get(bits // 8, 0)


def _pkts_per_sec(profile=None):
    """每秒多少包：UAC2 走微帧档是 8000（125us 一包），否则 1000（1ms 一包）。

    以前一律按 1000 算，于是 CX31993 的 alt3（mps 384 / 32bit）被算成
    "上限 48000 Hz"，fits(384000) 也判 False —— 可微帧档下它确实能跑 384k。
    """
    try:
        if isinstance(profile, dict) and profile.get('uac2') and get_micro_hz() > 1000:
            return 8000
    except Exception:
        pass
    return 1000


def max_rate_for(bits_bytes, ch=2, profile=None):
    mps = mps_for(profile or DEFAULT_PROFILE, bits_bytes * 8)
    if not mps:
        return 0
    return mps * _pkts_per_sec(profile) // (ch * bits_bytes)


def fits(rate, bits, ch=2, profile=None):
    mps = mps_for(profile or DEFAULT_PROFILE, bits)
    if not mps or rate <= 0:
        return False
    return rate * ch * (bits // 8) <= mps * _pkts_per_sec(profile)


# 直连(usbfs)下设备只认的采样率。写在这里而不是 usb_devices.json，
# 因为那个文件是 usbprobe 自动生成的，每次探测都会把自定义字段覆盖掉。
# 这里曾经写死 '06cb:1594': [44100]（老款 CX31993 在 1ms 粒度下只认 44.1k）。
# 那是"没能力表时靠猜"的补丁：实测（dacdesc/时钟源 GET_RANGE）这颗设备 8 档都能跑，
# 1ms 粒度下 44.1k/48k 也都塞得进包长。既然现在有 dac_caps.json 提供真实能力表，
# 这条硬编码只会把 8 档压成 1 档，故清空；机制本身保留（可在设置里手工指定）。
USB_ONLY_RATES = {}


def device_only_rates(profile):
    try:
        vp = '%s:%s' % (profile.get('vid'), profile.get('pid'))
    except Exception:
        vp = ''
    r = USB_ONLY_RATES.get(vp)
    if r:
        return [int(x) for x in r]
    r = _settings().get('usb_only_rates')
    if isinstance(r, list) and r:
        try:
            return [int(x) for x in r]
        except Exception:
            return None
    return None


STD_RATES = [44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000]

# usb rate 菜单里的“全档位”（PCM 常见档，从 8k 到 384k）。
# 和 dacdesc.py 的 COMMON_RATES 对齐；菜单里会按本机 DAC 能力打 ✔/✘。
RATE_MENU = (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 64000,
             88200, 96000, 128000, 176400, 192000, 256000, 352800, 384000)


def device_caps(profile=None):
    """探测 DAC 的能力：支持哪些位深、最高能跑多少 Hz。

    数据来源优先级：
      1) profile 里显式写的 rates（usbprobe 从时钟源 GET_RANGE 读到的）
      2) 描述符里的 alt 表 + 端点 mps 推出来的上限
      3) 都没有 -> 直接返回最低标准 16bit / 48000Hz

    返回 {"bits": [...], "max_rate": {bits: hz}, "rates": [...], "source": str}
    """
    if profile is None:
        profile = get_profile()
    if not isinstance(profile, dict):
        profile = {}
    alts = profile.get('alts') or []
    bits = sorted({int(a.get('bits') or (int(a.get('bytes') or 0) * 8))
                   for a in alts if (a.get('bits') or a.get('bytes'))})
    bits = [b for b in bits if b]
    max_rate = {}
    for b in bits:
        mr = max_rate_for(b // 8, 2, profile)
        if mr > 0:
            max_rate[b] = mr

    rates = profile.get('rates')
    source = 'descriptor'
    if isinstance(rates, list) and rates:
        try:
            rates = sorted({int(r) for r in rates if int(r) > 0})
        except Exception:
            rates = []
        source = profile.get('rates_source') or 'clock-range'
    else:
        # 描述符只能推出上限，推不出"到底支持哪几档"。
        # 约定：只认 48kHz（最低标准）。
        # 注意：不再用 "usb_known_rates（播放成功过的档位）" 去补全能力 ——
        # 用户硬切到设备不支持的速率也能"播起来"（其实没声/撕裂），
        # 那一版把 44100/48000 全记进能力表，能力就成了摆设。
        # 现在能力只有两个来源：dac_caps.json 的实测值 / 描述符能推出来的部分。
        ceiling = max(max_rate.values()) if max_rate else 0
        if ceiling >= 48000 or ceiling <= 0:
            rates = [48000]
        else:
            rates = [int(ceiling)]

    if not bits or not rates:
        # 设备没给出可用信息：按最低标准走，后面出问题就不是播放器的锅了
        return {"bits": [16], "max_rate": {16: 48000},
                "rates": [48000], "source": 'default'}

    # 位深只保留"跑得动最低采样率"的那些
    usable = [b for b in bits if max_rate.get(b, 0) >= 48000]
    if usable:
        bits = usable
    return {"bits": bits, "max_rate": max_rate, "rates": rates, "source": source}


def pick_bits(caps, src_bits=0):
    """选位深：优先用源位深；设备不支持就取不高于源的最高档；都没有就 16。"""
    bits = caps.get('bits') or [16]
    src = int(src_bits or 0)
    if src in bits:
        return src
    lower = [b for b in bits if src and b <= src]
    if lower:
        return max(lower)
    return min(bits) if bits else 16


def pick_rate(caps, want=0, allow_upsample=True):
    """选采样率：源的采样率在支持表里就用源；否则【就近原则】取最接近的一档。

    就近 = 绝对差最小；并列取低的那档（少插值、少带宽）。
    例：设备只有 48000，源 44100 -> 48000（升频）；
        设备有 48000/96000，源 88200 -> 96000（离 78 比离 402 近）。
    allow_upsample=False 时只在"不高于源"的档里挑（老行为，给特殊场景留的）。
    """
    rates = sorted(int(r) for r in (caps.get('rates') or [48000]))
    want = int(want or 0)
    if not want:
        return 48000 if 48000 in rates else rates[0]
    if want in rates:
        return want
    if not allow_upsample:
        lower = [r for r in rates if r <= want]
        return max(lower) if lower else rates[0]
    return min(rates, key=lambda r: (abs(r - want), r))


def _apply_bits_lock(rate, bits, ch, profile, caps, notes):
    """用户显式锁了位深就以用户为准；设备不支持 / 端点装不下就降一档并说明。

    f32（32bit 灵活）例外：它本来就是"能送就送，不行降级"，
    按 32 → 24 → 16 找第一个设备真的能跑的档位。
    """
    want = get_bits_lock()
    if not want or not bits:
        return bits
    have = caps.get('bits') or [16]
    if want == BITS_FLEX:
        for cand in (32, 24, 16):
            if cand not in have:
                continue
            if rate and not fits(rate, cand, ch, profile):
                continue
            if cand == 32:
                notes.append('float 32 精度模式：按 32 bit 直送'
                             '（float32 计算精度，不额外做数值转换）')
            elif cand < 32:
                notes.append('float 32 精度模式：这枚设备/端点给不了 32 bit，'
                             '已按 %d bit 输出' % cand)
            return cand
        notes.append('float 32 精度模式：无法使用 %d bit 输出，按 %d bit 输出'
                     % (min(have), min(have)))
        return min(have)
    cand = want
    if cand not in have:
        lower = [b for b in have if b <= cand]
        cand = max(lower) if lower else min(have)
        notes.append('位深锁定 %d bit，该设备不支持 %d 输出，已锁定 %d bit' % (want, want, cand))
    if rate and not fits(rate, cand, ch, profile):
        lower = [b for b in have if b < cand and fits(rate, b, ch, profile)]
        if lower:
            notes.append('位深锁定 %d bit，%d Hz 下端点设备不支持，已降到 %d bit'
                         % (want, rate, max(lower)))
            cand = max(lower)
        else:
            notes.append('位深锁定 %d bit，但 %d Hz 连 %d bit 都装不下'
                         % (want, rate, min(have)))
            return min(have)
    return cand


def choose_format(src_rate=0, src_bits=0, ch=2, perfect=None, profile=None, info=None):
    """按 DAC 能力 + 源文件选 (rate, bits)。

    顺序：
      1) 先探测设备能力（位深表 / 采样率表）；探测不到就按最低标准 16bit / 48000
      2) 用户显式锁定采样率 -> 以用户为准
      3) 位深：源位深能用就用；否则降一档；再不行用 16
      4) 采样率：源采样率设备支持就用；否则取不超过源的最高档；再不行 48000
      5) perfect 模式：位深尽量往 32bit 顶，塞不下再降

    info（可选 dict）：填 {'guessed': 是否"没探测到采样率表、按源采样率先试"、
                          'changed': 是否真的重采样了、'src_rate': 源采样率}，
    起播失败时调用方靠它决定"要不要把这个采样率记成坏档位再重试"。

    返回 (rate, bits, notes)。
    """
    notes = []
    if info is None:
        info = {}
    info.setdefault('guessed', False)
    info.setdefault('changed', False)
    info.setdefault('src_rate', int(src_rate or 0))
    if profile is None:
        profile = get_profile()
    caps = device_caps(profile)
    if caps['source'] == 'default':
        notes.append('设备没有报告位深/采样率，按最低标准 16bit / 48000Hz 输出')
    else:
        # 「最高」用实测能力表里的最大值；没有能力表才退回端点反推的上限
        # （端点反推是按 1ms 粒度算的，高速设备的微帧档能翻 8 倍，会低估）
        _top = max(caps['rates']) if caps.get('rates') else max(
            caps['max_rate'].values() or [0])
        notes.append('设备能力：%s bit，最高 %d Hz（来源：%s）'
                     % ('/'.join(str(b) for b in caps['bits']), _top,
                        caps['source']))

    if perfect is None:
        perfect = perfect_enabled()
    lock = get_rate_lock()
    rate = int(src_rate or 0)

    if lock:
        if rate and rate != lock:
            notes.append('采样率被锁定在 %d Hz（源 %d Hz，会重采样/轻微变速）'
                         '——想跟随源文件就输入 audio-usb rate auto' % (lock, rate))
        _caps_rates = caps.get('rates') or []
        if _caps_rates and lock not in _caps_rates:
            # 优先级：用户指定 > DAC 能力。命令层已经警告并让用户回车确认过，
            # 这里再留一条记录，方便回看"当时为什么这么送"。
            notes.append('注意：%d Hz 不在设备声明的能力里（%s），'
                         '切换后可能导致声音撕裂甚至无声，如遇问题请关闭锁定: audio-usb rate auto'
                         % (lock, '/'.join(str(r) for r in _caps_rates)))
        rate = lock
    else:
        # 设备只吃固定几档的兜底（目前只有这枚尾巴在 1ms 粒度下需要）
        only = device_only_rates(profile) if isinstance(profile, dict) else None
        if only and get_micro_hz() > 1000:
            only = None            # 微帧档下不再限制
        if only:
            try:
                only = [int(x) for x in only]
            except Exception:
                only = []
            if rate and only and rate not in only:
                tgt = 48000 if 48000 in only else only[0]
                notes.append('设备直连仅支持 %s，%d Hz 已重采样为 %d Hz 输出'
                             % ('/'.join(str(x) for x in only), rate, tgt))
                rate = tgt
        elif rate:
            # 关键分支：设备档案里没有采样率表（没跑过 usbprobe / 固件只写不读），
            # 以前这里只认 known_rates()+{48000}，于是：
            #   44.1k 的源 -> 44100 不在表里 -> 一律"改成"48000 输出（重采样），
            #   放完之后又把"48000"记成实测通过的档位 -> 表里永远只有 48000，
            #   下一首 44.1k 再被重采样 …… 自己把自己锁死。
            # 现在的约定：这种"其实不知道设备吃哪几档"的情况，先按源采样率直送
            # （90% 的 UAC2 小尾巴都支持 44.1k），起不来再回退并把该档记成坏档位。
            bad = known_bad_rates()
            unknown_table = (caps['source'] == 'descriptor')
            if (unknown_table and rate in STD_RATES and rate not in bad
                    and rate not in caps['rates']):
                info['guessed'] = True
                notes.append('没探测到设备的采样率表，先按源 %d Hz 直送、不重采样'
                             '（无法使用时自动回退）' % rate)
            else:
                picked = pick_rate(caps, rate)
                if picked != rate:
                    info['changed'] = True
                    notes.append('设备支持 %s Hz，%d Hz 已改为 %d Hz 输出'
                                 % ('/'.join(str(r) for r in caps['rates']), rate, picked))
                rate = picked
        else:
            rate = 48000 if 48000 in caps['rates'] else caps['rates'][0]
            notes.append('读不到源采样率，按 %d Hz 送出' % rate)

    if perfect:
        # 极致完美：位深尽量往设备能给的最高档顶（32 → 24 → 16），
        # 采样率仍然遵守"锁定优先"：锁了 48k 就重采样到 48k，
        # 只有 auto（跟随源）或锁的值等于源时才不重采样。
        if src_bits and int(src_bits) in caps['bits']:
            notes.append('源位深 %d bit 设备支持' % int(src_bits))
        # 优先级是 用户指定 > DAC 能力 > perfect：
        # perfect 只把【处理链路】顶到 32bit，最终送进 DAC 的那档必须是设备真有的。
        # 所以 16bit 源 + 只吃 16bit 的设备 = 16 → 32（处理）→ 16（输出）。
        _max_dev = max(caps['bits'] or [16])
        if src_bits and _max_dev < 32 and not get_bits_lock():
            notes.append('极致完美：处理链路仍按 32 bit，输出时降到设备最高 %d bit'
                         '（%d → 32 → %d）' % (_max_dev, int(src_bits), _max_dev))
        for bits in (32, 24, 16):
            if bits in caps['bits'] and fits(rate, bits, ch, profile):
                if src_bits and int(src_bits) > 32 and bits == 32:
                    notes.append('源超过 32 bit，按 32 bit 输出')
                elif src_bits and bits > int(src_bits) and not get_bits_lock():
                    # 以前这里只写"按源位深输出"，但 perfect 其实会顶到更高档，
                    # 信息页就跟着对不上（源 16bit，实际 alt 3 / 32bit）
                    notes.append('极致完美：从解码开始 32 bit 浮点处理，'
                                 '最后一步才转成声卡的 %d bit（源 %d bit，不产生新信息）'
                                 % (bits, int(src_bits)))
                return rate, _apply_bits_lock(rate, bits, ch, profile, caps, notes), notes
        # 连 16bit 都塞不进：降采样率
        ceiling = max(caps['max_rate'].values() or [48000])
        notes.append('设备端点最大只能跑 %d Hz，%d Hz 无法零处理输出，已降为 %d Hz'
                     % (ceiling, rate, ceiling))
        return pick_rate(caps, ceiling), _apply_bits_lock(pick_rate(caps, ceiling), 16,
                                                          ch, profile, caps, notes), notes

    bits = pick_bits(caps, src_bits)
    if src_bits and bits != int(src_bits):
        notes.append('源是 %d bit，设备只支持 %s，已按 %d bit 输出'
                     % (int(src_bits), '/'.join(str(x) for x in caps['bits']), bits))
    if rate and not fits(rate, bits, ch, profile):
        # 当前位深跑不了这个速率，降位深再试
        for b in sorted([x for x in caps['bits'] if x < bits], reverse=True):
            if fits(rate, b, ch, profile):
                notes.append('%d bit 不支持 %d Hz，位深降到 %d bit' % (bits, rate, b))
                bits = b
                break
    return rate, _apply_bits_lock(rate, bits, ch, profile, caps, notes), notes


def request_permission(device=None, timeout=90, progress=None):
    """调 termux-usb 申请权限：用户点“确定”后返回 (True, 探测输出)。"""
    ok, why = have_tools()
    if not ok:
        return False, why
    dev = pick_device(device)
    if not dev:
        return False, '没有检测到 USB 音频设备（检查一下连接有没有问题）'
    if progress:
        progress('请在弹出的「允许 termux 访问 …」窗口点【确定】')
    cmd, env = _probe_cmd(dev, 'json')
    text = ''
    r = None
    # 设备句柄偶尔要等一下才放开，遇到 No such device 自动重试一次
    for attempt in (1, 2):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True,
                               timeout=timeout, env=env)
        except subprocess.TimeoutExpired:
            return False, '等待授权超时（可能没点授权）'
        text = ((r.stdout or '') + (r.stderr or '')).strip()
        bad = (r.returncode != 0 or 'No such device' in text
               or 'Device or resource busy' in text)
        if not bad:
            break
        if attempt == 1 and 'cannot link executable' in text.lower():
            # 跑着跑着 libusb 被卸了/丢了：现场补一次（apt / 编译），补上就重试
            ok_fix, _why = ensure_ready(verbose=False)
            if ok_fix:
                cmd, env = _probe_cmd(dev, 'json')
                continue
        if attempt == 1 and 'no such device' in text.lower():
            time.sleep(2.0)
            continue
        return False, _explain_failure(text)
    prof = _profile_from_text(text, dev, save=True)
    if not prof:
        return False, '授权成功但读不到拓扑：%s' % (text.splitlines()[-1] if text else '无输出')
    key = profile_key(prof) or ''
    save_config({'enabled': True, 'device': dev})
    _patch_settings({'usb_vidpid': key})
    line = ('设备 %s:%s %s（%s）' % (prof.get('vid'), prof.get('pid'),
                                    prof.get('product') or '未知',
                                    'UAC2' if prof.get('uac2') else 'UAC1'))
    return True, line


CAPS_PROBE = os.path.join(_ROOT, 'tools', 'dacdesc.py')


def _caps_stuck_pids():
    """还卡在 --detach 里的 dacdesc 子进程（D 状态，杀不掉）。

    它们在等内核把 snd-usb-audio 摘下来（设备上还有 ALSA 流开着）；
    这种时候再起一次探测只会再堆一个，所以先看一眼有没有。
    """
    out = []
    try:
        for pid in os.listdir('/proc'):
            if not pid.isdigit():
                continue
            try:
                with open('/proc/%s/cmdline' % pid, 'rb') as f:
                    cmd = f.read().decode('utf-8', 'replace')
            except Exception:
                continue
            if 'dacdesc.py' in cmd and '--detach' in cmd:
                out.append(int(pid))
    except Exception:
        pass
    return out


_CAPS_LAST_FAIL = {'t': 0.0, 'msg': ''}


def probe_caps(dev=None, timeout=25, detach=True, force=False):
    """探测「真实能力」（采样率表 / 位深），合并进 usb_devices.json + dac_profiles.json。

    为什么不在 probe() 里直接做完：C 的 usbprobe 只读拓扑，采样率得发类请求
    （UAC2 时钟源 GET_RANGE / UAC1 端点 GET_MIN/MAX/RES），而且要先 claim 音频接口
    —— Android 上还得先把 snd-usb-audio 请走（DISCONNECT_CLAIM），
    这些都在 tools/dacdesc.py 里做好了，这里直接调它。

    返回 (ok, 人看的说明)。
    """
    if not os.path.isfile(CAPS_PROBE):
        return False, '缺 tools/dacdesc.py，跳过能力探测'
    # 上一次还卡在内核里？别再来一个（设备上有流在放，解绑会一直等）
    stuck = _caps_stuck_pids()
    if stuck:
        return False, ('上一次能力探测还卡在内核里（pid %s，等 snd-usb-audio 解绑）；'
                       '请把有声音输出的进程全部停止，它自己会退出，'
                       '然后再 usb probe' % ','.join(str(x) for x in stuck))
    if not force and time.time() - float(_CAPS_LAST_FAIL.get('t') or 0) < 120:
        return False, '刚失败过，%d 秒内不再自动重试（要立刻再试：audio-usb probe）' % 120
    try:
        from utils import paths as _paths
        tmp = os.path.join(_paths.tmpdir(), 'dacdesc_caps.json')
    except Exception:
        tmp = os.path.join(_ROOT, 'dacdesc_caps.json')
    cmd = [sys.executable or 'python3', CAPS_PROBE, '-o', tmp]
    if detach:
        cmd.append('--detach')
    # 必须能被超时打断：解绑 snd-usb-audio 时如果设备正被占用（系统在放歌 / 我们自己刚在放），
    # 那个 ioctl 会一直等 —— 以前 usb probe 就这样"卡住不返回、还挡住切歌 120 秒"。
    # 超时先 SIGTERM（dacdesc 装了信号处理，会把驱动绑回去），等不到再 SIGKILL。
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, start_new_session=True)
    except Exception as exc:
        return False, '能力探测无法使用：%r' % (exc,)
    try:
        out, err = proc.communicate(timeout=timeout)

        class _R(object):
            stdout = out
            stderr = err
        r = _R()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            try:
                proc.terminate()
            except Exception:
                pass
        # 只发 SIGTERM，绝不 SIGKILL：
        # 解绑驱动那一刻子进程处于 D 状态（不可中断），信号要等 ioctl 返回才送达；
        # SIGKILL 会让它一返回就死掉、来不及把驱动绑回去 —— 系统音频会哑到拔插为止。
        # SIGTERM 则不同：dacdesc 装了处理器，恢复运行时先 _restore() 再退出。
        try:
            proc.communicate(timeout=4)
        except Exception:
            pass          # 仍在 D 状态：让它在后台自己收尾（绑回驱动后退出）
        _CAPS_LAST_FAIL['t'] = time.time()
        return False, ('能力探测超时（%d 秒）：设备上还有音频流开着（我们自己的播放 '
                       '或者其他播放进进程），解绑驱动会一直等。先把播放全停掉再 usb probe；'
                       '本次按已有信息继续' % int(timeout))
    rep = None
    try:
        with open(tmp, 'r', encoding='utf-8') as f:
            rep = json.load(f)
    except Exception:
        pass
    if not isinstance(rep, dict):
        tail = ((r.stderr or '') + (r.stdout or '')).strip().splitlines()[-2:]
        return False, '能力探测没产出结果：%s' % (' / '.join(tail) or '未知原因')

    sup = rep.get('supported') or {}
    rates = [int(x) for x in (sup.get('sample_rates') or []) if int(x) > 0]
    bits = [int(x) for x in (sup.get('bit_depths') or []) if int(x) > 0]
    src = sup.get('rate_source') or 'dacdesc'
    key = sup.get('device') or ''
    if not (rates and key):
        return False, '能力探测没给出采样率（设备可能不支持读回，或接口被占用）'

    # 1) usb_devices.json：按 vid:pid 补 rates / bit_depths（格式只加字段，不改结构）
    try:
        d = load_profiles()
        prof = (d.get('profiles') or {}).get(key)
        if isinstance(prof, dict):
            prof['rates'] = rates
            prof['bit_depths'] = bits
            prof['rate_source'] = src
            prof['rates_source'] = src
            save_profiles(d)
    except Exception:
        pass
    # 2) dac_profiles.json：caps 里同步一份，usb_known_rates 也纠正成实测值
    try:
        from utils import dacprofiles
        caps = dict(dacprofiles.get_caps(key) or {})
        caps['rates'] = rates
        caps['bit_depths'] = bits
        caps['rate_source'] = src
        dacprofiles.save_caps(key, caps)
        dacprofiles.patch_settings(key, {'usb_known_rates': rates})
    except Exception:
        pass
    return True, ('采样率 %s Hz / 位深 %s（来源：%s）'
                  % (' '.join(str(x) for x in rates),
                     '/'.join(str(x) for x in bits) or '-', src))


def probe(device=None, timeout=60, caps=True, caps_timeout=25):
    """只读探测当前设备拓扑（会缓存），返回 (ok, 人看的说明)。

    caps=True 时顺带探一次「真实能力」（采样率表/位深）；正在播放时会卡住，
    所以 usb probe 命令在播放中会传 caps=False。
    """
    # 桌面（Windows / Linux）：没有 USB 描述符可读，也压根没有 termux-usb。
    # 以前一律往下走 have_tools() → "当前环境没有 termux-usb" → 探测失败，
    # 看着像独占坏了，其实那套只在 Android 直连模式下有意义。
    try:
        from utils import exclusive
        if exclusive.detect_backend() != 'termux':
            return exclusive.probe_report()
    except Exception:
        pass
    ok, why = have_tools()
    if not ok:
        return False, why
    dev = pick_device(device)
    if not dev:
        return False, '没有检测到 USB 设备'
    cmd, env = _probe_cmd(dev, 'json')
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return False, '探测超时'
    text = ((r.stdout or '') + (r.stderr or '')).strip()
    prof = _profile_from_text(text, dev, save=True)
    if not prof:
        return False, _explain_failure(text)
    lines = [
        '设备      : %s:%s  %s' % (prof.get('vid'), prof.get('pid'), prof.get('product') or '未知'),
        '厂商      : %s' % (prof.get('manufacturer') or '未知'),
        '协议      : %s' % ('UAC2' if prof.get('uac2') else 'UAC1'),
        '控制接口  : %d    播放流接口: %d    端点: 0x%02x' % (
            prof.get('ac_iface', -1), prof.get('as_iface', -1), prof.get('ep_out', 0)),
        '时钟源    : %s    Feature Unit: %s（音量 %s）' % (
            prof.get('clock_id', -1), prof.get('unit_id', -1),
            '支持' if prof.get('has_volume') else '不支持'),
    ]
    for a in (prof.get('alts') or []):
        _ce = max_rate_for(int(a.get('bytes') or 2), 2, prof)
        lines.append('alt %-2d     : %2d bit / 单包上限 %d 字节（约 %d Hz 上限%s）' % (
            a.get('alt', 0), a.get('bits', 0), a.get('mps', 0), _ce,
            '，微帧档' if _pkts_per_sec(prof) > 1000 else ''))
    # 拓扑之外还要「真实能力」：采样率表 / 位深（要发类请求，借 tools/dacdesc.py 做）
    if caps:
        try:
            ok_caps, caps_text = probe_caps(dev=dev, timeout=caps_timeout)
        except Exception as exc:
            ok_caps, caps_text = False, '能力探测出错：%r' % (exc,)
        lines.append('能力      : %s' % caps_text)
    else:
        lines.append('能力      : 正在播放，跳过能力探测（停下后再 usb probe）')
    return True, '\n'.join(lines)


# ==================== USB 独占的跨会话互斥锁 ====================
# USB 音频接口是"全局独占"的资源：两个 Termux 会话同时抢会触发接口抢占 / URB 取消，
# 听感就是无声或卡顿（usbfs + DAC 单播放流的物理限制）。这里用一个锁文件把它们分开：
#   · 谁在独占就写一个 <tmp>/audioplayer_usb.lock（pid + 时间 + 设备名）
#   · 后来的人一看持有者还活着就直接放弃这一步（退回系统输出），并说清是谁占着
#   · 持有者进程没了（被杀/崩溃）锁自动作废，不会把设备锁死
_USB_LOCK = {'held': False}


def _usb_lock_path():
    try:
        from utils import paths
        return paths.tmpdir('audioplayer_usb.lock')
    except Exception:
        import tempfile
        return os.path.join(tempfile.gettempdir(), 'audioplayer_usb.lock')


def _pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except Exception:
        return False


def usb_lock_holder():
    """别的会话正占着独占吗？是就返回 {'pid','when','device'}，否则 None。"""
    try:
        with open(_usb_lock_path(), 'r', encoding='utf-8') as f:
            d = json.load(f)
        pid = int(d.get('pid') or 0)
    except Exception:
        return None
    if not pid or pid == os.getpid() or not _pid_alive(pid):
        return None
    return {'pid': pid, 'when': float(d.get('when') or 0),
            'device': d.get('device') or ''}


def acquire_usb_lock(device=''):
    """拿独占锁。返回 (ok, holder)。拿不到就把 holder 交回去说明是谁占着。"""
    h = usb_lock_holder()
    if h:
        return False, h
    try:
        with open(_usb_lock_path(), 'w', encoding='utf-8') as f:
            json.dump({'pid': os.getpid(), 'when': time.time(),
                       'device': device or ''}, f)
    except Exception:
        pass                     # 写不出锁文件（权限/临时目录没了）就不挡播放
    _USB_LOCK['held'] = True
    return True, None


def release_usb_lock():
    if not _USB_LOCK.get('held'):
        return
    _USB_LOCK['held'] = False
    try:
        p = _usb_lock_path()
        with open(p, 'r', encoding='utf-8') as f:
            d = json.load(f)
        if int(d.get('pid') or 0) == os.getpid():
            os.remove(p)
    except Exception:
        pass


class UsbSink(object):
    """一个 usbsink 进程 = 一路独占输出，stdin 收裸 PCM。"""

    def __init__(self, device=None, rate=48000, bits=24, ch=2, buf_sec=0.5, log=None,
                 volume_pct=100, profile=None, force=False, volume_mode=None):
        self.device = pick_device(device)
        self.force = bool(force)
        self.buffer_ms = get_buffer_ms()
        self.profile = profile or get_profile(self.device)
        self.rate = int(rate)
        self.bits = int(bits)
        self.ch = int(ch)
        self.buf_sec = float(buf_sec)
        self.proc = None
        self.log_path = log
        self._log = None
        self.ctl_path = None
        self.pid_path = None
        self.volume_pct = int(volume_pct)
        self.soft_vol = sink_has_softvol()
        self.volume_mode = volume_mode or 'hw'

    # ---- 控制 FIFO：播放器写音量，usbsink 实时应用（改的是小尾巴硬件音量） ----
    def _make_fifo(self):
        try:
            try:
                from utils import paths as _paths
                d = _paths.tmpdir()
            except Exception:
                d = os.environ.get('TMPDIR') or '/tmp'
            path = os.path.join(d, 'usbsink_%d.ctl' % os.getpid())
            try:
                os.remove(path)
            except OSError:
                pass
            os.mkfifo(path, 0o600)
            return path
        except Exception:
            return None

    def set_volume(self, pct):
        """实时设定音量（0~100）。写失败返回 False。

        以前每次开/关 FIFO，连续改音量时会被 usbsink 端的 read() 时序吞掉
        （实测连发 4 次只生效 1 次）。现在保持一个常开的写端句柄。
        """
        self.volume_pct = max(0, min(100, int(pct)))
        if not self.ctl_path:
            return False
        data = bytes([ord('V'), self.volume_pct])
        for attempt in range(12):
            fd = getattr(self, '_ctl_fd', None)
            if fd is None:
                try:
                    fd = os.open(self.ctl_path, os.O_WRONLY | os.O_NONBLOCK)
                    self._ctl_fd = fd
                except OSError:
                    time.sleep(0.05)
                    continue
            try:
                os.write(fd, data)
                return True
            except OSError:
                try:
                    os.close(fd)
                except Exception:
                    pass
                self._ctl_fd = None
                time.sleep(0.05)
        return False

    def hw_volume_supported(self):
        """从 usbsink 日志判断设备是否支持硬件音量。"""
        for line in self.tail_log(40):
            if '硬件音量可用' in line:
                return True
            if '未提供硬件音量控制' in line:
                return False
        return None

    def _cmd(self):
        # termux-usb 的 -e 只能接一个命令、不能带参数，
        # 所以参数走环境变量，由 usbsink-launch 转成 usbsink 的命令行。
        return ['termux-usb', '-r', '-E', '-e', LAUNCH, self.device]

    def _env(self):
        env = with_lib_env()          # bin/<abi>/lib 里带库就让它在最前面
        env.update({'USBSINK_MODE': 'play',
                    'USBSINK_RATE': str(self.rate),
                    'USBSINK_BITS': str(self.bits),
                    'USBSINK_CH': str(self.ch),
                    'USBSINK_BUF': str(self.buf_sec),
                    'USBSINK_VOL': str(self.volume_pct),
                    'USBSINK_VOLBOOST': str(get_vol_boost()),
                    'USBSINK_VERBOSE': str(get_log_level())})
        if self.ctl_path:
            env['USBSINK_CTL'] = self.ctl_path
        if self.pid_path:
            env['USBSINK_PIDFILE'] = self.pid_path
        # 缓冲窗口 -> URB 数量（每个 URB 8ms）+ 发送提前量（缓冲的一半，最多 24ms）
        # 包里装 4ms 数据、多要几个 URB，让内核手里常备 3~5 个包，
        # 免得在途只剩 1 个时被调度抖一下就丢帧（听感就是"每隔几秒顿一下"）。
        # 实测：真正决定"内核手里有多少数据"的是每个 URB 装几包，
        # 不是 URB 个数。4 包一个 URB 时在途只剩 1（4ms），反而更容易卡；
        # 回到 8 包一个 URB（8ms），并把提前量抬到 30~60ms。
        # 锁屏/被别的进程碰设备的情况下，缓冲越厚越抗抖。
        # 音乐播放对延迟不敏感，这里直接把提前量抬到 60~90ms。
        hz = get_micro_hz()
        # UAC1（老式音频类）设备几乎都是全速 12Mbps，等时帧就是 1ms，
        # 一帧塞 8 个微帧包会变成 1/8 数据量 → 大片电流声。
        # 所以 UAC1 一律按 1ms 发包，忽略微帧档位设置。
        _prof = self.profile or {}
        if not _prof.get('uac2', True) and hz > 1000:
            hz = 1000
        # 48k 及以下用 1ms 一包就装得下：包数从 8000/s 降到 1000/s，
        # usbsink 的 ioctl 次数跟着少 8 倍（实测它常占 10~13% CPU，
        # 用户反馈"改了之后切应用、重负载操作发卡"）。
        # 条件是这一档位深真的塞得进 mps：rate*ch*字节 <= mps*1000
        # 注意：这个"省 CPU 尾巴"默认关！
        # 1ms 一大包 = 只占 1 个微帧、空 7 个 → 8 倍突发；48k 时 48 帧 x 8B = 384B 正好顶满
        # mps，这台 CX31993 直接不认（改进项目.txt 第 360 / 481 行的来历）。
        # 微帧把 8 个槽填满才是抗干扰的做法：丢一个包只损 125us（听不出），
        # 1ms 大包一丢就是整整 1ms（明显咔哒）。要省 CPU 得用户显式开：usb lowcpu on
        try:
            if (hz > 1000 and int(self.rate) <= 48000
                    and _settings().get('usb_lowcpu')):
                _mps = mps_for(_prof, int(self.bits))
                if _mps and int(self.rate) * int(self.ch) * (int(self.bits) // 8) <= _mps * 1000:
                    hz = 1000
        except Exception:
            pass
        if hz > 1000:
            # 粒度越细，每包越小：8 包 ≈ 8*1000/hz 毫秒
            # frames = 一个 URB 装几个包：微帧档默认 16（=2ms/URB）→ URB 提交次数
            # 从 1000/s 降到 500/s（sys CPU 减半），每个包仍是 125us（8 个微帧槽照样填满）
            frames = 8
            try:
                _f = int(_settings().get('usb_frames') or 0)
                frames = max(2, min(64, _f)) if _f else 16
            except Exception:
                frames = 16
            nurbs = max(8, min(24, int(hz // 500)))
            # 提前量 = 队列里手里常备多少毫秒的音频。它就是"抗抖动余量"：
            # 30ms 扛不住"别的 App 突然来抢声卡"这种几百毫秒级的抖动，抬到 60ms。
            lead = max(30.0, min(90.0, self.buffer_ms * 1.5))
            # 极限档：手工覆盖 URB 数和提前量（audio-usb micro 0 那两档会写这两个值）
            try:
                _u = int(_settings().get('usb_urb_count') or 0)
                if _u > 0:
                    nurbs = max(4, min(64, _u))
                _l = float(_settings().get('usb_lead_ms') or 0)
                if _l > 0:
                    lead = max(4.0, min(120.0, _l))
            except Exception:
                pass
        else:
            frames = 8
            nurbs = 10
            lead = max(60.0, min(90.0, self.buffer_ms * 1.5))
            # 1ms 档也认手工覆盖（usb_urb_count / usb_lead_ms）：
            # 48k 自动回落 1ms 之后，用户调过的 URB/提前量不该突然失效
            try:
                _u = int(_settings().get('usb_urb_count') or 0)
                if _u > 0:
                    nurbs = max(4, min(64, _u))
                _l = float(_settings().get('usb_lead_ms') or 0)
                if _l > 0:
                    lead = max(4.0, min(120.0, _l))
            except Exception:
                pass
        # ---- 队列深度必须 >= 提前量 ----
        # 在途能装多少 = 每 URB 的毫秒数 × URB 数。以前 8000Hz 档只给 16 个 URB
        # （16ms），提前量却按 30ms 算 —— 节拍器永远追不上，日志里就是
        # "提前 -24 ms / 在途 16 / 无空槽 每秒 150 次"：队列常年满、余量为零，
        # 后台一被限流或者别的程序来抢 CPU 就是一顿。这里按 lead 反推 URB 数。
        try:
            ms_per_urb = max(0.05, frames * 1000.0 / float(hz))
            need = int(lead / ms_per_urb) + 8
            if nurbs < need:
                nurbs = min(96, need)
        except Exception:
            pass
        env['USBSINK_URB'] = str(nurbs)
        env['USBSINK_FRAMES'] = str(frames)
        env['USBSINK_LEAD'] = '%.1f' % lead
        env['USBSINK_TOPO'] = self.topo_args()
        env['USBSINK_WATCH'] = str(os.getpid())   # 本进程一没，usbsink 自己收摊
        if hz > 1000:
            env['USBSINK_DENOM'] = str(hz)
        if self.force:
            env['USBSINK_FORCE'] = '1'
        if self.soft_vol and self.volume_mode == 'sw':
            env['USBSINK_SOFTVOL'] = '1'
        if self.volume_mode == 'hw':
            env['USBSINK_HWVOL'] = '1'          # 允许盲写硬件音量
        return env

    def topo_args(self):
        """把拓扑档案翻译成 usbsink 的命令行参数（写死拓扑的时代结束了）。"""
        p = self.profile or {}
        def alt(bits):
            a = _alt_of(p, bits) or {}
            return a.get('alt', -1), a.get('mps', 0)
        a16, m16 = alt(16)
        a24, m24 = alt(24)
        a32, m32 = alt(32)
        # force 时要把整块设备的驱动都请走：AC + AS + 录音/HID 接口一起断，
        # 只断 AS 会让 snd-usb-audio 半死（声卡在、PCM 没了），系统音频会卡住。
        ifaces = []
        for k in ('ac_iface', 'as_iface', 'capture_iface'):
            v = p.get(k, -1)
            if isinstance(v, int) and v >= 0 and v not in ifaces:
                ifaces.append(v)
        return ('--ac-iface %d --as-iface %d --ep 0x%02x --clock %d --unit %d '
                '--uac %d --has-vol %d --ifaces "%s" --cap-iface %d '
                '--alt16 %d --alt24 %d --alt32 %d '
                '--mps16 %d --mps24 %d --mps32 %d') % (
            p.get('ac_iface', 0), p.get('as_iface', 1), p.get('ep_out', 1),
            p.get('clock_id', -1), p.get('unit_id', -1),
            2 if p.get('uac2') else 1, 1 if p.get('has_volume') else 0,
            ','.join(str(x) for x in ifaces), p.get('capture_iface', -1),
            a16, a24, a32, m16, m24, m32)

    def start(self):
        ok, why = have_tools()
        if not ok:
            raise RuntimeError(why)
        # 跨会话互斥：USB 接口同一时间只能有一个会话独占
        _ok, _holder = acquire_usb_lock(getattr(self, 'device', '') or '')
        if not _ok:
            _when = ''
            try:
                _when = time.strftime('%H:%M:%S', time.localtime(_holder['when']))
            except Exception:
                pass
            raise RuntimeError(
                'USB 音频接口正被另一个 Termux 会话独占（pid %s，%s 起，设备 %s）。'
                ' 那边先 usb off（或关掉那个会话）再 usb on；同一个 DAC 只能有一个播放流。'
                % (_holder['pid'], _when or '-', _holder['device'] or '-'))
        # 独占要起：把系统媒体流静到 0（别的 App 外放就不会跟着我们的硬件音量跑）
        try:
            from utils import volkeys as _vk
            _vk.mute_system_stream()
        except Exception:
            pass
        if not self.device:
            raise RuntimeError('没有检测到 USB 设备')
        _install_exit_handlers()
        sweep_sinks()           # 顺手清掉上次崩溃残留（此时本进程还没起自己的 sink）
        ensure_guard()          # Termux 层面的看门狗
        if not self.ctl_path:
            self.ctl_path = self._make_fifo()
        if not self.pid_path:
            try:
                from utils import paths as _paths
                d = _paths.tmpdir()
            except Exception:
                d = os.environ.get('TMPDIR') or '/tmp'
            self.pid_path = os.path.join(d, 'usbsink_%d.pid' % os.getpid())
        if self._log is None:
            _lp = self.log_path or os.path.join(_ROOT, 'logs', 'usb_sink.log')
            try:
                # 这个文件是按曲追加的，长期用会越长越大；超过 4MB 滚一份 .1
                # 超过 2MB 就压成 .1.gz（文本日志一般能压到 1/10），
                # 只保留最近一份：磁盘可控，内容一条不少
                if os.path.exists(_lp) and os.path.getsize(_lp) > 2 * 1024 * 1024:
                    pack_log(_lp)
            except Exception:
                pass
            self._log = open(_lp, 'a', encoding='utf-8', errors='ignore')
        self.proc = subprocess.Popen(self._cmd(), stdin=subprocess.PIPE,
                                     stdout=self._log, stderr=self._log,
                                     bufsize=0, env=self._env())
        _LIVE_SINKS.append(self)
        return self.proc

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def pause(self):
        return self._sig(_SIG_PAUSE)

    def resume(self):
        return self._sig(_SIG_RESUME)

    def real_pid(self):
        """usbsink 自己的 pid（不是 termux-usb 的）。"""
        try:
            with open(self.pid_path, 'r', encoding='utf-8') as f:
                pid = int(f.read().strip())
            if pid > 0:
                return pid
        except Exception:
            pass
        return None

    def _sig(self, sig):
        if sig is None:          # 平台不支持该信号（如 Windows）
            return False
        if not self.alive():
            return False
        pid = self.real_pid()
        if pid is None:
            return False         # 宁可不动，也不要错发信号把链路打死
        try:
            os.kill(pid, sig)
            return True
        except Exception:
            return False

    def write(self, data):
        if not self.alive():
            return False
        try:
            self.proc.stdin.write(data)
            return True
        except Exception:
            return False

    def _sink_log_tail(self, n=4096):
        try:
            path = self.log_path or os.path.join(_ROOT, 'logs', 'usb_sink.log')
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                try:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - n))
                except Exception:
                    pass
                return f.read()
        except Exception:
            return ''

    def finished_ok(self):
        """True=正常放完 / False=真中断 / None=还在放（由 watcher 判定）。"""
        if not self.ended():
            return None
        return self.end_state() == 'ok'

    def stop(self):
        try:
            release_usb_lock()
        except Exception:
            pass
        if self.proc is None:
            return
        try:
            from utils import volkeys as _vk
            _vk.restore_system_stream()
        except Exception:
            pass
        try:
            if self.proc.poll() is None:
                self.proc.send_signal(signal.SIGTERM)
                for _ in range(60):
                    if self.proc.poll() is not None:
                        break
                    time.sleep(0.05)
                if self.proc.poll() is None:
                    self.proc.kill()
            if self.proc.stdin:
                try:
                    self.proc.stdin.close()
                except Exception:
                    pass
        finally:
            if self._log:
                try:
                    self._log.close()
                except Exception:
                    pass
            self.proc = None
            self._log = None
            try:
                _LIVE_SINKS.remove(self)
            except ValueError:
                pass
            if getattr(self, '_ctl_fd', None) is not None:
                try:
                    os.close(self._ctl_fd)
                except Exception:
                    pass
                self._ctl_fd = None
            if self.ctl_path:
                try:
                    os.remove(self.ctl_path)
                except Exception:
                    pass
                self.ctl_path = None
            if self.pid_path:
                try:
                    os.remove(self.pid_path)
                except Exception:
                    pass
                self.pid_path = None

    def tail_log(self, n=6):
        try:
            with open(self.log_path or os.path.join(_ROOT, 'logs', 'usb_sink.log'),
                      'r', encoding='utf-8', errors='ignore') as f:
                lines = f.read().strip().splitlines()
            return lines[-n:]
        except Exception:
            return []


# ==================== 解码 + 推送 ====================
_FFMPEG_NAMES = ('ffmpeg',)


def find_ffmpeg():
    for n in _FFMPEG_NAMES:
        p = shutil.which(n)
        if p:
            return p
    return None


def decoder_cmd(file_path, rate, bits, ch=2, offset=0.0, ffmpeg=None, gain=None,
                src_rate=0, cutoff=None, perfect=None):
    """ffmpeg 解码成裸 PCM 吐到 stdout。

    只有"目标采样率和源不一致"时才会重采样：
      · 重采样器用 soxr（libsoxr，sox 家族的算法）
      · 再按 resample_cutoff 加一个低通，避免重采样折返的镜像能量
    gain=None 表示不动音量（硬件音量在 usbsink 里调）；
    gain=0.0~1.0 时加一个 volume 滤镜（软件音量，仍然是 float 内部计算）。
    """
    ff = ffmpeg or find_ffmpeg()
    if not ff:
        raise RuntimeError('缺少 ffmpeg（apt install ffmpeg）')
    codec = {16: 'pcm_s16le', 24: 'pcm_s24le', 32: 'pcm_s32le'}[bits]
    cmd = [ff, '-hide_banner', '-loglevel', 'error', '-nostdin']
    if offset and offset > 0:
        cmd += ['-ss', '%.3f' % float(offset)]
    cmd += ['-i', file_path, '-vn', '-map', '0:a:0']
    if perfect is None:
        perfect = perfect_enabled()
    filters = []
    if perfect:
        # 极致完美：解码一出来就转 32bit 浮点，后面的重采样/低通/音量全在浮点里做，
        # 直到最后一步才转成声卡要的整型（s16/s24/s32）。
        # 以前是解码直接出 pcm_s24le，等于"在整型里处理、到声卡才补零升位"，
        # 既有量化损失也不是浮点精度（用户 2026-12-15 指出）。
        filters.append('aformat=sample_fmts=flt')
    src_rate = int(src_rate or 0)
    need_rs = bool(src_rate and int(rate) and src_rate != int(rate))
    if need_rs:
        filters.append('aresample=resampler=soxr:precision=28')
        cut = get_resample_cutoff() if cutoff is None else max(1, min(99, int(cutoff)))
        if cut < 99:
            nyq = min(src_rate, int(rate)) / 2.0
            filters.append('lowpass=f=%.0f' % (nyq * cut / 100.0))
    if gain is not None and gain < 0.9999:
        filters.append('volume=%.6f' % max(0.0, float(gain)))
    if perfect:
        # 最后一步：浮点 → 设备整型（这里才发生位深收窄，之前全在 32bit 浮点里）
        filters.append('aformat=sample_fmts=s%d' % int(bits))
    if filters:
        cmd += ['-af', ','.join(filters)]
    cmd += ['-acodec', codec, '-f', 's%dle' % bits,
            '-ar', str(int(rate)), '-ac', str(int(ch)), '-']
    return cmd


def volume_gain(percent):
    """软件音量增益：按人耳等响曲线取平方（50% 感知差不多是一半响）。"""
    p = max(0.0, min(100.0, float(percent))) / 100.0
    return p ** 1.8


class UsbPlayback(object):
    """sink + ffmpeg 一根管子：ffmpeg 的 stdout 直接接到 sink 的 stdin。"""

    def __init__(self, file_path, rate=48000, bits=24, ch=2, offset=0.0,
                 src_rate=0,
                 buf_sec=0.5, device=None, log=None, volume_mode=None, volume_pct=None,
                 profile=None, force=False):
        self.file_path = file_path
        self.src_rate = int(src_rate or 0)     # 源采样率（判断要不要重采样）
        self.rate = int(rate)
        self.bits = int(bits)
        self.ch = int(ch)
        self.offset = float(offset or 0.0)
        self.volume_mode = volume_mode or get_volume_mode()
        self.volume_pct = get_usb_volume() if volume_pct is None else int(volume_pct)
        self.profile = profile or get_profile(device)
        # 设备压根没有音量控制时，硬件音量这条路直接不通，本首改走软件音量
        self.hw_volume_possible = bool(self.profile.get('has_volume', True))
        if self.volume_mode == 'hw' and not self.hw_volume_possible:
            self.volume_mode = 'sw'
            if not _VOLNOTE['said']:
                _VOLNOTE['said'] = True
                print('  [ 音量 ] 这枚设备的拓扑里没有音量单元 → 自动改用软件音量；')
                print('         想要硬件音量：插好设备后跑一次 audio-usb probe 探测拓扑')
        self.sink = UsbSink(device=device, rate=self.rate, bits=self.bits,
                            ch=self.ch, buf_sec=buf_sec, log=log,
                            volume_pct=self.volume_pct, profile=self.profile,
                            force=force, volume_mode=self.volume_mode)
        self.dec = None
        self._paused = False

    def sw_gain(self):
        """软件音量时需要送给 ffmpeg 的增益；硬件音量时返回 None。"""
        if self.volume_mode == 'hw' and self.volume_pct >= 0:
            return None
        if getattr(self.sink, 'soft_vol', False):
            # 新版 usbsink 在送数前实时缩放，播放中改音量立刻生效；
            # ffmpeg 再叠一层增益会变成双重衰减，而且改不动。
            return None
        return volume_gain(self.volume_pct)

    def set_volume(self, pct):
        """统一入口：硬件音量走 FIFO，软件音量只能下一首生效（当前流无法改）。"""
        self.volume_pct = max(0, min(100, int(pct)))
        ok = self.sink.set_volume(self.volume_pct)
        if ok:
            set_usb_volume(self.volume_pct)     # 存进 progress.json，重插后照用
        return ok

    def start(self):
        self.sink.start()
        cmd = decoder_cmd(self.file_path, self.rate, self.bits, self.ch,
                          self.offset, gain=self.sw_gain(), src_rate=self.src_rate)
        # ffmpeg 直接写 sink 的管道；父进程要把写端关掉，ffmpeg 退出时 sink 才能收到 EOF
        self.dec = subprocess.Popen(cmd, stdout=self.sink.proc.stdin,
                                    stdin=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        try:
            self.sink.proc.stdin.close()
        except Exception:
            pass

        self._log_header()
        self._start_end_watcher()

        # 重插/重新独占后，小尾巴的硬件音量会回到 0 dB（听起来就是满音量）。
        # 起播后延时再下发一次保存的音量，盖掉设备自己复位出来的值。
        self._reapply_volume()

        # 音量变化时顺手存进 progress.json（下次重插直接沿用）
        set_usb_volume(self.volume_pct)
        return self

    def _log_header(self):
        """在 usb_sink.log 里给每首歌写一段分隔头（纯观测，不影响播放）。"""
        try:
            path = (self.sink.log_path if self.sink is not None else None) \
                or os.path.join(_ROOT, 'logs', 'usb_sink.log')
            name = os.path.basename(self.file_path or '')
            with open(path, 'a', encoding='utf-8', errors='ignore') as f:
                f.write('\n===== %s 起播 | %s | %d Hz / %d bit | ch=%d | 起点 %.1fs =====\n'
                        % (time.strftime('%H:%M:%S'), name, self.rate, self.bits,
                           self.ch, float(self.offset or 0)))
        except Exception:
            pass

    def _start_end_watcher(self):
        """等 ffmpeg 和 usbsink 都真正退出，再判定"放完/中断"。

        轮询 proc.poll() 会有窗口期（ffmpeg 先退、usbsink 还在送尾巴），
        之前"放完却被当成独占中断"的误判都来自这个窗口。
        用阻塞 wait() 拿到的才是最终状态。
        """
        import threading
        self._end_state = None
        self._end_evt = threading.Event()

        def waiter():
            try:
                if self.dec is not None:
                    self.dec.wait()
            except Exception:
                pass
            try:
                if self.sink is not None and self.sink.proc is not None:
                    # 解码结束后 usbsink 最多再送几毫秒就该退出。万一它卡住，
                    # 3 秒后强制收掉，否则播放器会一直以为"还在放"。
                    try:
                        self.sink.proc.wait(timeout=3)
                    except Exception:
                        try:
                            self.sink.proc.terminate()
                            self.sink.proc.wait(timeout=2)
                        except Exception:
                            try:
                                self.sink.proc.kill()
                            except Exception:
                                pass
            except Exception:
                pass
            time.sleep(0.05)
            try:
                tail = self._sink_log_tail()
                bad = ('[ 占用 ]', '[ 错误 ]', '[ 安全 ]', '接管不到接口', 'claim 接口')
                self._end_state = 'dead' if any(m in tail for m in bad) else 'ok'
            except Exception:
                self._end_state = 'ok'
            finally:
                self._end_evt.set()

        self._end_thread = threading.Thread(target=waiter, daemon=True)
        self._end_thread.start()

    def _sink_log_tail(self, n=4096):
        """读 usbsink 日志尾部（UsbPlayback 自己也要用，别再只放在 UsbSink 里）。"""
        try:
            path = (self.sink.log_path if self.sink is not None else None) \
                or os.path.join(_ROOT, 'logs', 'usb_sink.log')
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                try:
                    f.seek(0, os.SEEK_END)
                    size = f.tell()
                    f.seek(max(0, size - n))
                except Exception:
                    pass
                return f.read()
        except Exception:
            return ''

    def finished_ok(self):
        """True=正常放完 / False=真中断 / None=还在放（以 watcher 结论为准）。

        注意：这个方法是 UsbPlayback 自己的。之前它只存在于 UsbSink 里，
        播放器调用 usb.finished_ok() 直接抛 AttributeError，
        被 except 兜成 False → 于是每首放完都被判成"独占中断"→ 重放同一首。
        """
        if not self.ended():
            return None
        return self.end_state() == 'ok'

    def ended(self):
        ev = getattr(self, '_end_evt', None)
        return bool(ev is not None and ev.is_set())

    def end_state(self):
        return getattr(self, '_end_state', None)

    def _reapply_volume(self):
        import threading

        def worker():
            for delay in (0.35, 1.2):
                time.sleep(delay)
                try:
                    if self.sink and self.sink.set_volume(self.volume_pct):
                        pass
                except Exception:
                    pass

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        return t

    def alive(self):
        """是否还在播：以 watcher 的结论为准。

        watcher 会阻塞等到 ffmpeg 和 usbsink 都退出才下结论，
        所以不会再出现"ffmpeg 退了、usbsink 还在送尾巴"导致的误判。
        """
        return not self.ended()

    def wait_ready(self, timeout=2.5):
        """等 usbsink 真正把流开起来（日志里出现"alt N 已激活"）。

        以前只等"进程还没死"，结果 termux-usb 报错晚一两百毫秒，
        播放器会以为独占成功，接着 ffmpeg 写管道失败、整首秒退，
        连挂 5 首就把播放熔断给触发了。
        """
        deadline = time.time() + max(0.5, float(timeout))
        while time.time() < deadline:
            if not self.alive():
                return False
            for line in self.sink.tail_log(40):
                if '已激活' in line or '等时流' in line:
                    return True
            time.sleep(0.05)
        return self.alive()

    def failed_log(self, n=5):
        return ' | '.join(self.sink.tail_log(n))

    def sink_returncode(self):
        """独占进程自己的退出码（比 ffmpeg 那个 224 有意义得多）。"""
        try:
            if self.sink.proc is not None:
                return self.sink.proc.poll()
        except Exception:
            pass
        return None

    def returncode(self):
        return None if self.dec is None else self.dec.poll()

    def pause(self):
        if self._paused:
            return False
        ok = self.sink.pause()
        if self.dec and self.dec.poll() is None and _SIG_STOP is not None:
            try:
                os.kill(self.dec.pid, _SIG_STOP)
            except Exception:
                pass
        self._paused = ok
        return ok

    def resume(self):
        if not self._paused:
            return False
        ok = self.sink.resume()
        if self.dec and self.dec.poll() is None and _SIG_CONT is not None:
            try:
                os.kill(self.dec.pid, _SIG_CONT)
            except Exception:
                pass
        self._paused = False
        return ok

    def stop(self):
        for p in (self.dec, None):
            if p is None:
                continue
            try:
                if p.poll() is None:
                    p.kill()
            except Exception:
                pass
        try:
            if self.dec:
                self.dec.wait(timeout=3)
        except Exception:
            pass
        self.sink.stop()
        self.dec = None

    def info(self):
        alt = None
        try:
            alt = (_alt_of(self.profile or {}, self.bits) or {}).get('alt')
        except Exception:
            alt = None
        return {'rate': self.rate, 'bits': self.bits,
                'device': self.sink.device, 'file': self.file_path,
                'volume_mode': self.volume_mode, 'volume': self.volume_pct,
                'perfect': perfect_enabled(), 'alt': alt,
                # 带上本次会话真正用的拓扑：信息页拿它算链路，
                # 就不会再去 get_profile()（那个在没有当前设备时会退回兜底档案）
                'profile': self.profile}

def summary_line():
    """给 info / status 用的一句话输出说明。"""
    cfg = load_config()
    if not (cfg.get('enabled') and cfg.get('device')):
        return '系统默认输出（AudioFlinger 混音）'
    bits = 'float32 精度・32bit 直送' if perfect_enabled() else '位深跟源文件'
    vol = ('%s %d%%' % (volume_mode_note(), volume_percent()))
    return 'USB 独占 %s / %s / %s' % (cfg['device'], bits, vol)


def get_force():
    return bool(_settings().get('ex_force'))


def set_force(on):
    return _patch_settings({'ex_force': bool(on)})


def sink_exit_hint(code):
    """把 usbsink 的退出码翻成人话。"""
    return {
        3: '未拿到设备 fd（授权没成功，先 usb test）',
        4: '和设备的格式协商失败（拓扑或采样率不对）',
        5: 'URB 提交失败（设备被占用或已拔出）',
        6: '设备不接受这个采样率（会回退系统输出）',
        7: ('接口被内核驱动（snd-usb-audio）占用：这是 safe 模式，不会抢占。'
            '输入 audio-usb on 开独占（顺带把 force 打开；第一次可能没成功，再敲一次）'),
    }.get(code, '未知错误（退出码 %s）' % code)

# ==================== 独占失败降级（别让 USB 问题污染熔断计数） ====================
_USB_FAIL = {'streak': 0, 'disabled': False, 'why': ''}


def note_usb_failure(why=''):
    """独占启动失败了：连续两次就本次运行不再尝试，避免每首歌都卡一秒。"""
    _USB_FAIL['streak'] += 1
    _USB_FAIL['why'] = why or ''
    if _USB_FAIL['streak'] >= 2 and not _USB_FAIL['disabled']:
        _USB_FAIL['disabled'] = True
        print('  [USB] 独占连续失败 %d 次，本次运行不再尝试独占，全部走系统输出'
              % _USB_FAIL['streak'])
        if why:
            print('  [USB] 最后一次原因：%s' % why)
        print('  [USB] 修好后重开播放器即可（或用 audio-usb panic 看恢复步骤）')


def note_usb_success():
    _USB_FAIL['streak'] = 0


def usb_disabled_this_session():
    return _USB_FAIL['disabled']


def reset_usb_session():
    """清掉"本次运行不再尝试独占"的锁（改了设置、或用户手动重试时用）。"""
    _USB_FAIL['disabled'] = False
    _USB_FAIL['why'] = ''
    return True


def disable_usb_session(reason=''):
    """本次运行不再尝试独占（不改设置，只影响本次）。"""
    _USB_FAIL['disabled'] = True
    _USB_FAIL['why'] = reason or _USB_FAIL.get('why', '')


def usb_failure_reason():
    return _USB_FAIL['why']

VERSION = '1.5.0_cli'


def version_line():
    """启动时打一行，避免"改了代码但进程还是旧的"这种误会。"""
    try:
        cfg = load_config()
        line = ('usbdac %s  独占=%s  force=%s  采样率锁=%s'
                % (VERSION, '开' if cfg.get('enabled') else '关',
                   '是' if get_force() else '否',
                   ('%d Hz' % get_rate_lock()) if get_rate_lock() else '跟随源文件'))
        try:
            from utils import exclusive
            if exclusive.detect_backend() != 'termux':
                # 桌面上 force / 采样率锁说给谁听都没意义，换成后端名
                line = ('usbdac %s  独占=%s  后端=%s'
                        % (VERSION, '开' if cfg.get('enabled') else '关',
                           exclusive.backend_note()))
        except Exception:
            pass
        return line
    except Exception:
        return 'usbdac %s' % VERSION
