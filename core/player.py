_CAPS_TRIED = set()      # 本进程里已经试过自动补能力表的设备

import os
import sys
import time
import subprocess
from .config import FFPLAY_PATH
from utils.usbaudio import apply_to_env, extra_player_args
from utils import usbdac

# ==================== 平台差异：进程挂起 / 恢复 ====================
_IS_WINDOWS = sys.platform.startswith('win')

# "Termux:API 卡住"的提示只打一次，别每首歌刷一遍
_API_STUCK_NOTICE = {'said': False}

if _IS_WINDOWS:
    import ctypes
    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _ntdll    = ctypes.WinDLL('ntdll')

    _kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    _kernel32.OpenProcess.restype  = ctypes.c_void_p
    _kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    _kernel32.CloseHandle.restype  = ctypes.c_int
    _ntdll.NtSuspendProcess.argtypes = [ctypes.c_void_p]
    _ntdll.NtSuspendProcess.restype  = ctypes.c_long
    _ntdll.NtResumeProcess.argtypes  = [ctypes.c_void_p]
    _ntdll.NtResumeProcess.restype   = ctypes.c_long

    _PROCESS_SUSPEND_RESUME = 0x0800
    _CREATE_NO_WINDOW       = 0x08000000

    def _suspend_process(pid):
        h = _kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, False, pid)
        if not h: return False
        try:    return _ntdll.NtSuspendProcess(h) == 0
        finally: _kernel32.CloseHandle(h)

    def _resume_process(pid):
        h = _kernel32.OpenProcess(_PROCESS_SUSPEND_RESUME, False, pid)
        if not h: return False
        try:    return _ntdll.NtResumeProcess(h) == 0
        finally: _kernel32.CloseHandle(h)

    def _popen_kwargs():
        return {'creationflags': _CREATE_NO_WINDOW}
else:
    import signal as _signal

    def _suspend_process(pid):
        try: os.kill(pid, _signal.SIGSTOP); return True
        except Exception: return False

    def _resume_process(pid):
        try: os.kill(pid, _signal.SIGCONT); return True
        except Exception: return False

    def _popen_kwargs():
        return {}

class Player:
    def __init__(self, env):
        self.env = env
        self.proc = None
        self.start_offset = 0.0
        self._duration = 0.0
        self._started_at = None
        self._paused_at = None
        self._paused_accum = 0.0
        self._paused = False
        self.usb = None          # 非 None 时走 USB 独占输出（无 root）
        self._usb_died = False
        self._last_was_usb = False   # 上一首是不是我们自己独占放的（决定切歌要等多久）
        self._external_volume = False  # True = 音量交给系统通道管（mpv 保持 100%）
        self._bridge_active = False    # 音量键桥是否在跑（由 engine 维护）

    def _build_cmd(self, file_path):
        is_ffplay = 'ffplay' in os.path.basename(FFPLAY_PATH).lower()
        if is_ffplay:
            cmd = [FFPLAY_PATH, '-nodisp', '-autoexit', '-loglevel', 'error']
            if self.start_offset:
                cmd += ['-ss', f'{self.start_offset:.3f}']
            cmd.append(file_path)
        else:
            cmd = [FFPLAY_PATH, '--no-video', '--no-terminal', '--really-quiet',
                   '--input-ipc-server=%s' % self._ipc_path()]
            xargs = self._exclusive_args()
            if xargs is None:
                # 默认：AudioTrack/AAudio 直通，尽量少的处理
                try:
                    from utils import output as _out
                    cmd += _out.mpv_args(perfect=usbdac.perfect_enabled(),
                                         src_rate=getattr(self, '_src_rate', 0))
                except Exception:
                    pass
                cmd += extra_player_args()   # 老方案（root + ALSA，已废弃，兜底用）
            else:
                cmd += xargs                 # 新方案：ALSA hw: / WASAPI 独占
            # 音量由系统通道管的时候（volkeys 桥在跑 + 没走独占），
            # mpv 自己必须保持 100%：否则系统音量 × mpv 音量 = 双重衰减，
            # 系统调到 5/15 以下就几乎听不见了（用户实测的现象就是这个）。
            if getattr(self, '_external_volume', False):
                cmd.append('--volume=100')
            elif getattr(self, '_mpv_volume', None) is not None:
                cmd.append('--volume=%d' % int(self._mpv_volume))
            if self.start_offset:
                cmd += [f'--start=+{self.start_offset:.3f}']
            cmd.append(file_path)
        return cmd

    def _exclusive_args(self):
        """非 Termux 后端的独占参数；没开独占返回 None（表示可以用老方案兜底）。"""
        try:
            from utils import exclusive
            if not getattr(self, '_excl', None):
                return None
            return exclusive.mpv_args(perfect=usbdac.perfect_enabled(),
                                      rate=getattr(self, '_src_rate', 0))
        except Exception:
            return None

    def _ipc_path(self):
        try:
            from utils import paths as _paths
            return _paths.tmpdir('audioplayer_mpv.sock')
        except Exception:
            d = os.environ.get('TMPDIR') or '/tmp'
            return os.path.join(d, 'audioplayer_mpv.sock')

    def _ipc_send(self, command):
        """通过 mpv 的 IPC socket 发命令（实时调音量就用它）。"""
        import socket
        import json
        try:
            sk = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sk.settimeout(0.6)
            sk.connect(self._ipc_path())
            sk.sendall((json.dumps({'command': command}) + '\n').encode('utf-8'))
            sk.close()
            return True
        except Exception:
            return False

    def _errlog_path(self):
        _tmp = None
        try:
            from utils import paths as _paths
            _tmp = _paths.tmpdir()
        except Exception:
            _tmp = os.environ.get('TMPDIR')
        for d in (_tmp, os.environ.get('TMPDIR'),
                  os.path.dirname(os.path.dirname(os.path.abspath(__file__)))):
            if d and os.path.isdir(d):
                p = os.path.join(d, 'audioplayer_last.log')
                try:
                    with open(p, 'a'):
                        pass
                    return p
                except Exception:
                    continue
        return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            'audioplayer_last.log')

    def last_error(self, n=2):
        """读本次播放进程的 stderr，返回最后 n 行（诊断用）。"""
        try:
            with open(self._errlog_path(), 'r', encoding='utf-8', errors='ignore') as f:
                lines = [x.strip() for x in f.read().strip().splitlines() if x.strip()]
            return ' ⏎ '.join(lines[-n:])
        except Exception:
            return ''

    def start(self, file_path, duration=0.0, offset=0.0):
        self.stop()
        self.start_offset = max(0.0, float(offset or 0.0))
        self._duration = float(duration or 0.0)
        self._started_at = time.time()
        self._paused_at = None
        self._paused_accum = 0.0
        self._paused = False

        # 独占输出：Termux 走 usbsink(usbfs)，Linux/Windows 走 mpv 的 ALSA/WASAPI 独占
        from utils import exclusive
        self._excl = exclusive.get_config()
        # 独占改成"本次运行手动开"：没敲过 usb on 就一律走系统输出。
        # （设置里存着的"上次开着"只能决定菜单显示，不再自动抢设备）
        if self._excl and self._excl.get('backend') == 'termux' \
                and not usbdac.usb_armed():
            self._excl = None
        if self._excl and usbdac.usb_disabled_this_session():
            self._excl = None      # 本次运行已降级，别再每首都卡一秒
        # 走系统通道 + 音量键桥在跑 => 音量交给 STREAM_MUSIC，mpv 保持 100%
        # （否则系统音量 × mpv 音量 = 双重衰减，系统调到 5/15 以下几乎没声）
        self._external_volume = (self._excl is None) and bool(
            getattr(self, '_bridge_active', False))
        self._mpv_volume = None
        self._src_rate = 0
        self._usb_rate_retry = False      # "猜的采样率"只允许重试一次/首
        # 不管走哪条路，先把源采样率拿到（极致完美输出要用）
        try:
            from core.scanner import get_audio_metadata
            _m = get_audio_metadata(file_path) or {}
            self._src_rate = int(_m.get('raw_sample_rate') or 0)
        except Exception:
            self._src_rate = 0

        if self._excl:
            if self._excl['backend'] == 'termux':
                try:
                    self._start_usb(file_path, {'device': self._excl.get('device')})
                    return
                except Exception as exc:
                    # _start_usb 内部一般自己就降级了；能抛到这里的是
                    # "termux-usb 根本没法用"这类问题 —— 直接走系统输出，
                    # 千万别让它冒到引擎那边被计成"这首播放失败"。
                    print('  [ USB ] 这一首改用系统输出：%s' % exc)
                    self._last_was_usb = False
            try:
                from core.scanner import get_audio_metadata
                meta = get_audio_metadata(file_path) or {}
                self._src_rate = int(meta.get('raw_sample_rate') or 0)
            except Exception:
                pass
            vol = usbdac.volume_percent()
            if usbdac.get_volume_mode() == 'hw':
                ok, msg = exclusive.set_hw_volume(vol, self._excl)
                if not ok:
                    self._mpv_volume = vol     # 硬件音量不可用 -> 退回软件音量
            else:
                self._mpv_volume = vol

        kwargs = {'env': apply_to_env(self.env), 'stdin': subprocess.DEVNULL}
        kwargs.update(_popen_kwargs())
        try:
            self._errlog = open(self._errlog_path(), 'w', encoding='utf-8', errors='ignore')
            kwargs['stderr'] = self._errlog
        except Exception:
            self._errlog = None
        try:
            os.remove(self._ipc_path())      # 清掉上次残留的 socket
        except OSError:
            pass
        self.proc = subprocess.Popen(self._build_cmd(file_path), **kwargs)

    def _start_usb(self, file_path, cfg):
        # Termux:API 卡住时 termux-usb 无论列设备还是起 usbsink 都会一直不回。
        # 这种情况下每首歌白等 3 秒再落回系统输出，还会堆一堆僵尸进程，
        # 所以连续两次查询失败就直接放弃独占（提示一次，不再逐首重试）。
        if usbdac.devs_query_failed() and usbdac.devs_query_timeouts() >= 2:
            if not _API_STUCK_NOTICE['said']:
                _API_STUCK_NOTICE['said'] = True
                print('  [ USB ] termux-usb 连续 %d 次没有响应（Termux:API 卡住了）'
                      % usbdac.devs_query_timeouts())
                print('         修法：点开一次 Termux:API 应用（或强停后重开），再 usb on')
                print('         本次运行使用系统输出播放，不影响听歌')
            raise RuntimeError('termux-usb 无响应：%s' % (usbdac.devs_query_error() or '超时'))
        src_rate, src_bits = 0, 0
        try:
            from core.scanner import get_audio_metadata
            meta = get_audio_metadata(file_path) or {}
            src_rate = int(meta.get('raw_sample_rate') or 0)
            src_bits = int(str(meta.get('bits') or 0).split()[0] or 0)
            try:
                src_ch = int(str(meta.get('channels') or 2).split()[0])
            except Exception:
                src_ch = 2
            if src_ch == 1:
                print('  [ USB ] 单声道源：设备流接口固定 2 声道，会做一次上混')
        except Exception:
            pass
        prof = usbdac.get_profile(cfg.get('device'))
        # 这台 DAC 还没有「能力表」时，开播前自动补一次（每台设备每进程只试一次）：
        # 没有能力表 choose_format 只能退回"先按源采样率试一把"，
        # 对只吃 48k 的设备会先送 44.1k → 没声/撕裂 → 再回退。
        if not prof.get('rates'):
            _k = usbdac.profile_key(prof) or ''
            if _k and _k not in _CAPS_TRIED:
                _CAPS_TRIED.add(_k)
                try:
                    _okc, _captext = usbdac.probe_caps(dev=cfg.get('device'),
                                                       timeout=10)
                    print('  [ USB ] 自动补能力表：%s' % _captext)
                    if _okc:
                        prof = usbdac.get_profile(cfg.get('device')) or prof
                except Exception as _exc:
                    print('  [ USB ] 自动补能力表失败：%r' % (_exc,))
        # 强制抢占内核驱动时，必须用"这台设备真实探测过"的拓扑，不能用内置兜底
        if usbdac.get_force() and prof.get('_source') != 'cache':
            raise RuntimeError('还没探测过当前设备的真实拓扑；'
                               '先 audio-usb probe（或 audio-usb test）成功一次，再 audio-usb on force')
        _choice = {}
        rate, bits, notes = usbdac.choose_format(src_rate, src_bits, 2, profile=prof,
                                                 info=_choice)
        guessed_rate = bool(_choice.get('guessed'))
        for n in notes:
            print('  [ USB ] ' + n)
        lock = usbdac.get_rate_lock()
        if lock:
            print('  [ USB ] 已锁定 %d Hz 输出 ' % lock)
        # ---- A: 静默抢占 ----
        # 自己的输出已经在 start() 开头 stop() 掉了，这里再等系统把 DAC 放开。
        # Poweramp 的"暂停时释放 USB DAC"就是这个道理：流不停，接口就一直被占。
        # ---- D: 采样率变化时插入静默窗口 ----
        changed, last_rate = usbdac.note_rate(rate)
        if changed and usbdac.get_reconfig_wait() > 0:
            ms = usbdac.get_reconfig_wait()
            print('  [ USB ] 采样率 %d -> %d Hz， %d ms 后设备重新锁定'
                  % (last_rate, rate, ms))
            time.sleep(ms / 1000.0)

        # 采样率改不动？先借系统输出把设备时钟预热到目标值再抢
        if usbdac.get_force() and usbdac.warmup_enabled():
            ok_w, msg_w = usbdac.warmup_rate(rate)
            print('  [ USB ] ' + msg_w)

        # 预热/自己刚停掉输出之后，等 HAL 真正释放设备再抢（可配，默认 800ms）
        # 但"上一首也是我们自己独占放完的"这种情况，设备一直是我们在拿，
        # 没有别的进程要放开 —— 再等 800ms 纯粹是每首多卡一秒多。
        # 这里只在"从系统输出切过来 / 首次起播 / 用户按过 replay"时等满，
        # 连续独占切歌只等 150ms（够内核把接口重新挂上）。
        rel_full = usbdac.get_release_wait()
        if getattr(self, '_last_was_usb', False) and not getattr(self, '_usb_died', False):
            rel = min(rel_full, 150)
        else:
            rel = rel_full
        if rel > 0:
            time.sleep(rel / 1000.0)

        try:
            self.usb = usbdac.UsbPlayback(
                file_path, rate=rate, bits=bits, ch=2,
                offset=self.start_offset, buf_sec=0.5, src_rate=src_rate,
                device=cfg.get('device'),
                volume_mode=usbdac.get_volume_mode(),
                volume_pct=usbdac.volume_percent(),
                profile=prof, force=usbdac.get_force())
            try:
                from core.engine import _dbg as _eng_dbg
                _eng_dbg('usb-start: file=%s rate=%d bits=%d' % (
                    os.path.basename(file_path or ''), rate, bits))
            except Exception:
                pass
            self.usb.start()
            self._usb_died = False
            # 起播自检：必须看到 "alt N 已激活" 才算真开流
            if not self.usb.wait_ready(3.0):
                rc = self.usb.sink_returncode()
                hint = usbdac.sink_exit_hint(rc) if rc is not None else '迟迟没开流'
                log = self.usb.failed_log(5)
                if rc == 7 or '占用' in log:
                    hint += '（判定：有别的音频正在使用这块声卡）'
                elif rc == 3 or '权限' in log or 'permission' in log.lower():
                    hint += '（判定：没拿到设备授权 —— 先在终端输入 usb on，弹窗点【确定】）'
                raise RuntimeError('%s　%s' % (hint, log))
            try:
                from core.engine import _dbg as _eng_dbg
                _eng_dbg('usb-ready: ok')
            except Exception:
                pass
            self.proc = self.usb.dec      # 时长/退出码逻辑复用 ffmpeg 进程
            usbdac.note_usb_success()
            self._last_was_usb = True      # 下一首切歌不用再等满 release_wait
            # 这里以前会调 usbdac.mark_rate_ok(rate) 把"这次播起来的采样率"记进
            # usb_known_rates，再由 device_caps() 当成设备能力用。
            # 后果：用户硬切一个设备根本不支持的速率，只要"播起来了"（其实没声/撕裂），
            # 也会被记成支持 —— dac_profiles.json 里那串 44100/48000 就是这么来的。
            # 现在 DAC 能力只认 dac_caps.json 的实测值（dacdesc/dac_caps.py 生成），
            # 所以这段记录逻辑已删除。
            if self.usb.volume_mode == 'hw':
                sup = self.usb.sink.hw_volume_supported()
                if sup is False:
                    print('  [ USB ] 当前设备未提供硬件音量，本次按 0 dB 输出；'
                          '调整音量请用 vol sw')
            return
        except Exception as exc:
            try:
                if self.usb is not None:
                    self.usb.stop()
            except Exception:
                pass
            self.usb = None
            self.proc = None
            try:
                from core.engine import _dbg as _eng_dbg
                _eng_dbg('usb-fail -> mpv: %s' % str(exc)[:120])
            except Exception:
                pass
            # 刚才是"按源采样率猜着送"的：说明设备不吃这一档，记成坏档位，
            # 换成设备默认档位（48k）再试一次。不然 44.1k 的源会永远走系统输出。
            if guessed_rate and not getattr(self, '_usb_rate_retry', False):
                self._usb_rate_retry = True
                _msg = str(exc)
                # 只有"设备不接受这个格式/这一档采样率"才记进坏档位。
                # 别的失败（Termux:API 卡住、接口被占、授权被拒）跟采样率无关，
                # 记下来会永久把 44.1k 拉黑（实测就这么被误伤过）。
                _fmt_fail = any(k in _msg for k in ('退出码 6', '不接受', '格式协商',
                                                   '采样率', 'format'))
                try:
                    if _fmt_fail:
                        usbdac.mark_rate_bad(rate)
                    self._usb_rate_guessed = rate
                    print('  [ USB ] %d Hz 起不来（%s）' % (int(rate), _msg[:60]))
                    if _fmt_fail:
                        print('  [ USB ] 已记录这一档记进"坏档位"，改用设备默认档位重试一次')
                    else:
                        print('  [ USB ] 和采样率无关，不改记忆，直接用设备默认档位重试一次')
                        print('         （想清空坏档位记忆：usb rate auto）')
                except Exception:
                    pass
                return self._start_usb(file_path, cfg)
            print('[USB 独占输出不可用，已回退系统输出] %s' % exc)
            if usbdac.devs_query_failed():
                # Termux:API 卡住的时候 termux-usb -l 会一直不回，超时后我们拿不到设备列表。
                # 这种情况不能算"独占失败" —— 以前会累加到 2 次就把整轮降级成系统输出。
                print('  [ USB ]  termux-usb -l 响应异常（Termux:API 无响应），'
                      '这不是独占失败')
                print('         恢复：点开一次 Termux:API 应用（或强停后重开），再 usb on')
                print('         本首歌曲使用系统输出')
            else:
                usbdac.note_usb_failure(str(exc))
            self._last_was_usb = False      # 这一首落到系统输出，下一首重新等 HAL 放开

        kwargs = {'env': apply_to_env(self.env), 'stdin': subprocess.DEVNULL}
        kwargs.update(_popen_kwargs())
        try:
            self._errlog = open(self._errlog_path(), 'w', encoding='utf-8', errors='ignore')
            kwargs['stderr'] = self._errlog
        except Exception:
            self._errlog = None
        self.proc = subprocess.Popen(self._build_cmd(file_path), **kwargs)

    def usb_died(self):
        """中途断了吗（设备被拔 / 被系统抢回）。"""
        return bool(getattr(self, '_usb_died', False))

    def usb_abort(self):
        """放弃当前独占对象（不抛异常）。"""
        try:
            if self.usb is not None:
                self.usb.stop()
        except Exception:
            pass
        self.usb = None
        self.proc = None
        self._usb_died = False

    def usb_info(self):
        if self.usb is None:
            return None
        return self.usb.info()

    def set_volume(self, pct):
        """调音量。返回 True 表示已经实时生效。

        优先级：USB 独占的硬件音量 -> 非 Termux 后端的系统音量
                -> mpv IPC 实时改（默认这条路）
        """
        pct = max(0, min(100, int(pct)))
        if self.usb is not None:
            return self.usb.set_volume(pct)
        try:
            from utils import exclusive
            if getattr(self, '_excl', None) and self._excl.get('backend') in ('alsa', 'wasapi'):
                ok, _msg = exclusive.set_hw_volume(pct, self._excl)
                if ok:
                    return True
        except Exception:
            pass
        if getattr(self, '_external_volume', False):
            # 系统通道：音量由 STREAM_MUSIC 决定，这里不改 mpv（否则双重衰减）
            return False
        # mpv 在跑：走 IPC 立刻改，不用等下一首
        if self.proc is not None and self.proc.poll() is None:
            if self._ipc_send(['set_property', 'volume', pct]):
                self._mpv_volume = pct
                return True
        self._mpv_volume = pct        # 记下来，下次起播带上 --volume
        return False

    def volume_mode(self):
        return None if self.usb is None else self.usb.volume_mode

    def hw_volume_supported(self):
        if self.usb is None:
            return None
        return self.usb.sink.hw_volume_supported()

    def is_playing(self):
        if self.usb is not None:
            ok = self.usb.alive()
            if not ok:
                # 区分三种情况：
                #   finished is None -> 其实还在放（刚退出的一瞬间），不置标志
                #   finished True    -> usbsink 正常退出(rc=0)，是这首歌放完了
                #   其它            -> 真的中断了（rc≠0），才按"独占断开"处理
                finished = None
                try:
                    finished = self.usb.finished_ok()
                except Exception as _e:
                    # 判断函数本身出错时，宁可当成"正常放完"进下一首，
                    # 也不要置 usb_died 去重放（那会变成死循环）。
                    try:
                        from core.engine import _dbg as _eng_dbg
                        _eng_dbg('finished_ok 异常，按正常结束处理: %r' % (_e,))
                    except Exception:
                        pass
                    finished = True
                if finished is None:
                    ok = True
                elif finished is False:
                    self._usb_died = True
            return ok
        return self.proc is not None and self.proc.poll() is None

    def returncode(self):
        """播放进程的退出码（还在播放 / 未启动时返回 None）。"""
        if self.usb is not None:
            return self.usb.returncode()
        if self.proc is None:
            return None
        return self.proc.poll()

    def play_elapsed(self):
        """本次 start() 后实际经过的秒数（暂停时间不计入）。"""
        if self._started_at is None:
            return 0.0
        now = self._paused_at if self._paused else time.time()
        return max(0.0, now - self._started_at - self._paused_accum)

    def is_paused(self):
        return self._paused and self.is_playing()

    def current_position(self):
        if self._started_at is None:
            return self.start_offset
        now = self._paused_at if self._paused else time.time()
        elapsed = now - self._started_at - self._paused_accum
        return self.start_offset + max(0.0, elapsed)

    def duration(self):
        return self._duration

    def pause(self):
        if not self.is_playing() or self._paused: return False
        if self.usb is not None:
            if not self.usb.pause(): return False
        else:
            if not _suspend_process(self.proc.pid): return False
        self._paused = True
        self._paused_at = time.time()
        return True

    def resume(self):
        if not self.is_playing() or not self._paused: return False
        if self.usb is not None:
            if not self.usb.resume(): return False
        else:
            if not _resume_process(self.proc.pid): return False
        self._paused_accum += time.time() - self._paused_at
        self._paused_at = None
        self._paused = False
        return True

    def stop(self):
        if self.usb is not None:
            try:
                self.usb.stop()
            except Exception:
                pass
            self.usb = None
            self.proc = None
            self._started_at = None
            self._paused_at = None
            self._paused_accum = 0.0
            self._paused = False
            return
        if self.proc is None: return
        if self.proc.poll() is None:
            if self._paused:
                _resume_process(self.proc.pid)
                self._paused = False
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                try: self.proc.wait(timeout=2)
                except subprocess.TimeoutExpired: pass
        else:
            try: self.proc.wait()
            except Exception: pass
        self.proc = None
        try:
            if getattr(self, '_errlog', None):
                self._errlog.close()
        except Exception:
            pass
        self._errlog = None
        self._started_at = None
        self._paused_at = None
        self._paused_accum = 0.0
        self._paused = False