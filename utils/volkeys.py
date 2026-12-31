#!/usr/bin/env python
"""A+B 混合音量控制（不依赖 Shizuku / root，只要 Termux:API）

A) 轮询系统音量：硬件音量键改的是系统 STREAM_MUSIC，我们每 ~0.6 秒读一次，
   变了就同步到播放器（hw 写 FIFO / sw 实时缩放 / 系统输出走 mpv）。
   代价：一次 termux-volume 约 400ms，所以按键到生效 ≈ 0.4~1.0 秒。

B) 通知栏按钮：一条常驻通知，[ -2% ] [ +2% ] [ 静音 ] 三个按钮，
   点一下立刻生效（不用等轮询），锁屏/别的 App 前台也能按。
   动作只是往一个文本文件里追加一行，播放器轮询这个文件——不阻塞、不会卡住通知。

反写：我们主动改音量时，把值写回系统（termux-volume music N），
      这样系统自己的音量条（OSD）数值是对的。

设计上的几个保命措施：
  · Termux:API 卡住过好几次：读失败连续 3 次就退避（5 秒一次），并只提示一次
  · 自己写系统音量后 1.5 秒内忽略轮询结果，避免自己触发自己
  · 系统音量是 0 → 直接当静音处理（0%）
  · 所有回调都套 try/except，桥挂了也不影响播放
"""

import json
import os
import subprocess
import threading
import time

def _cmd_file_path():
    try:
        from utils import paths as _paths
        return _paths.tmpdir('audioplayer_vol.cmd')
    except Exception:
        import tempfile
        return os.path.join(tempfile.gettempdir(), 'audioplayer_vol.cmd')


CMD_FILE = _cmd_file_path()
NOTIFY_ID = '1001'

POLL_INTERVAL = 0.6      # 秒：轮询系统音量的间隔（一次读取本身约 0.4s）
FIFO_TICK = 0.15         # 秒：检查通知按钮文件的间隔
TICK_INTERVAL = 2.0      # 秒：tick 线程的节拍（进度刷新按 PROGRESS_SEC 走）
PROGRESS_SEC = 5.0       # 秒：播放中通知里的"进度时间"多久刷一次（可 volkeys progress N 改）
NOTIFY_MIN_GAP = 0.5     # 秒：同一 id 的通知最短刷新间隔（太密会被系统吞）
PIN_CHECK = 60.0         # 秒：常驻模式下多久检查一次"通知还在不在"，不在就补发
VOL_MERGE_SEC = 0.25     # 秒：连点音量键的合并窗口（攒够再一次性应用）
STALE_SEC = 2.0          # 秒：通知按钮的信号超过这么久没生效就丢弃
SYSWRITE_GAP = 0.4       # 秒：写系统音量（约 400ms 的重操作）的最小间隔
MAX_STEP_PER_FLUSH = 20  # 一个合并窗口内最多走多少个百分点（狂点保护）


# 通知只有三个按钮位（Termux:API 只提供 button1~3，没有 button4；
# 按钮尺寸也是系统画的，改不了）。所以做成"菜单式翻页"：
#   每页 = 两个动作 + 一个【菜单 ›】
# 点【菜单 ›】翻到下一页，最后一页回到第一页。这样就不依赖"点通知正文"了
# （有些 ROM 上点正文只会打开 App，--action 不触发）。
# 标签用中文而不是小图标：系统字体一样大，但中文更清楚，看着也"大"一些。
PAGES = [
    # 顺序（用户定的）：上一首 → 播放/暂停 → 下一首 → 模式 → 快进 → 快退 → 音量±2%
    # 每页 3 个按钮位，最后一位固定是「菜单 ›」，所以每页放 2 个动作。
    {'name': '上一首/暂停',
     'buttons': [('上一首', 'prev'), ('PLAYPAUSE', 'toggle'), ('菜单 ›', 'menu')]},
    {'name': '下一首/模式',
     'buttons': [('下一首', 'next'), ('MODE', 'mode'), ('菜单 ›', 'menu')]},
    {'name': '快进/快退',
     'buttons': [('快进10s', 'fwd+10'), ('快退10s', 'fwd-10'), ('菜单 ›', 'menu')]},
    {'name': '音量',
     'buttons': [('音量 -2%', 'vol-2'), ('音量 +2%', 'vol+2'), ('菜单 ›', 'menu')]},
]
PAGE_NAME = ['%d/%d %s' % (i + 1, len(PAGES), pg['name']) for i, pg in enumerate(PAGES)]


def _mmss(sec):
    try:
        sec = int(max(0, float(sec)))
    except Exception:
        sec = 0
    return '%d:%02d' % (sec // 60, sec % 60)


def _run_killable(cmd, timeout=6.0):
    """跑一条 termux-api 命令，超时就把【整条进程组】杀掉。

    termux-volume 是个 shell 脚本，真正干活的 libexec/termux-api 是它的子进程。
    以前只杀父进程，Termux:API 一卡（它确实会卡）残留客户端就一路涨 ——
    实测积到过 171 个。现在 start_new_session + killpg，一次收干净。
    """
    t = time.time()
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         text=True, start_new_session=True)
    try:
        out, _err = p.communicate(timeout=timeout)
        return p.returncode, (out or ''), (time.time() - t) * 1000
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(p.pid), 9)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        try:
            p.communicate(timeout=2)
        except Exception:
            pass
        raise


# 打开系统的「通知使用权」页面。按可靠性排序，第一条实测可用：
#   am start -a android.settings.ACTION_NOTIFICATION_LISTENER_SETTINGS
#   → 打印 "Starting: Intent { act=... }"（vivo/Android 10 上是通的）
PLUGIN_LOG = '/sdcard/termux-plugin_execution_command.log'   # Termux:API 自己的错误报告
LIST_RETRY_SEC = 600          # 列表不可用之后，隔这么久再试一次（10 分钟）


def plugin_log_hint():
    """看看 Termux:API 自己记的最近一条错误，翻译成一句人话。"""
    try:
        with open(PLUGIN_LOG, 'r', encoding='utf-8', errors='ignore') as f:
            txt = f.read()[-4000:]
    except Exception:
        return ''
    if 'NullPointerException' in txt and 'NotificationListenerService' in txt:
        return ('API 那边报的是 NotificationListenerService 为 null：'
                '「通知使用权」虽然勾上了，但它的服务还没连上 —— '
                '把通知使用权里 Termux:API 的开关关一次再打开（或强停一次 Termux:API）就好了。')
    return ''


NLS_ACTIONS = [
    ['am', 'start', '-a', 'android.settings.ACTION_NOTIFICATION_LISTENER_SETTINGS'],
    ['am', 'start', '-n',
     'com.android.settings/.Settings$NotificationAccessSettingsActivity'],
    ['termux-am', 'start', '-a',
     'android.settings.ACTION_NOTIFICATION_LISTENER_SETTINGS'],
]


def open_notification_access(log=print, delay=0.0):
    """打开系统设置里的「通知使用权」页面。返回 True = 至少有一条命令启动成功。

    只有 Android/Termux 才有这个页面（am / termux-am 是那边的东西），
    Windows / 桌面 Linux 直接返回 False，避免无谓的报错。
    """
    if delay and delay > 0:
        time.sleep(delay)
    try:
        import shutil as _sh
        if not (_sh.which('am') or _sh.which('termux-am')):
            return False
    except Exception:
        return False
    for cmd in NLS_ACTIONS:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            out = ((r.stdout or '') + (r.stderr or '')).strip()
        except Exception as exc:
            out = 'launch failed: %r' % (exc,)
        if 'Starting:' in out and 'Error' not in out:
            try:
                log('  [ termux:API ] 已请求打开「通知使用权」页面（%s）' % ' '.join(cmd[:3]))
            except Exception:
                pass
            return True
    return False


def _api_client_pids():
    """列出所有 libexec/termux-api 客户端：[(pid, cmdline), ...]"""
    out = []
    try:
        import shutil as _sh
        if not _sh.which('pgrep'):
            return out
        r = subprocess.run(['pgrep', '-f', 'libexec/termux-api'],
                           capture_output=True, text=True, timeout=5)
        for ln in (r.stdout or '').split():
            if not ln.isdigit():
                continue
            pid = int(ln)
            try:
                with open('/proc/%d/cmdline' % pid, 'rb') as f:
                    cmd = f.read().replace(b'\0', b' ').decode('utf-8', 'ignore')
            except Exception:
                cmd = ''
            out.append((pid, cmd))
    except Exception:
        pass
    return out


def sweep_stale_clients(keep_usb=True):
    """清掉卡死的 termux-api 客户端（Termux:API 应用挂住时的残留）。

    【keep_usb=True 时绝不碰正在跑的 Usb 会话】—— 以前这里是
    `pkill -9 -f libexec/termux-ap[i]` 一把梭，连独占播放那条握着设备
    fd 的 `termux-api Usb ...` 客户端也一起杀了：独占当场断开，
    下一首直接退回系统输出（用户报的"放完一两首就没声/退回系统"里，
    这一条是硬伤之一）。现在按 pid 过滤，只清非 Usb 的客户端。
    """
    killed = 0
    for pid, cmd in _api_client_pids():
        if keep_usb and (' Usb ' in cmd or cmd.strip().endswith(' Usb')):
            continue
        try:
            os.kill(pid, 9)
            killed += 1
        except Exception:
            pass
    if killed:
        return True
    # 没有可清的客户端，或者根本没有 pgrep（Windows）→ 什么都不做。
    # 这里【不】再退回盲目 pkill：宁可留着残留，也不能误杀 Usb 会话。
    return False


def _termux_volume(args=None, timeout=6.0):
    cmd = ['termux-volume'] + list(args or [])
    return _run_killable(cmd, timeout=timeout)


class VolBridge(object):
    """把"系统音量键 / 通知按钮"接到播放器音量上。"""

    def __init__(self, apply_fn, get_fn=None, log=print,
                 poll=True, notify=False, now_playing_fn=None, command_fn=None,
                 exclusive_fn=None, pin=True):
        self.apply_fn = apply_fn          # apply(pct) -> bool
        self.get_fn = get_fn or (lambda: 0)
        # 通知里要显示歌名/艺术家/时间，所以外部要给一个"当前在放什么"的取数函数
        self.now_playing_fn = now_playing_fn or (lambda: {})
        # 通知按钮（上一首/暂停/下一首）不直接操作播放器，
        # 而是把命令塞回播放器的命令队列，避免两个线程抢状态
        self.command_fn = command_fn or (lambda line: False)
        # 是否处于独占输出：独占时音量键当"2% 精调旋钮"，非独占时跟随系统 15 格
        self.exclusive_fn = exclusive_fn or (lambda: False)
        # 常驻：暂停很久/被系统清理后自动补发（可开关，见 volkeys pin）
        self.pin = bool(pin)
        self.log = log
        self.poll_enabled = bool(poll)
        self.notify_enabled = bool(notify)
        self._stop = threading.Event()
        self._threads = []
        self.state = {'sys': None, 'max': 15, 'last_write': 0.0, 'title': '',
                      'page': 0, 'list_unreliable': False, 'list_why': '',
                      'vol_pending': 0, 'vol_deadline': 0.0,
                      'last_syswrite': 0.0, 'syswrite_pending': 0,
                      'last_blind': 0.0,
                      'fails': 0, 'warned': False, 'applied': None,
                      'lasterr': '', 'reads': 0, 'applies': 0,
                      'btn': 0, 'notify_at': 0.0}

    def current_pct(self):
        """当前音量百分比 —— 以播放器设置里的真实值为准。

        以前读 state['applied']，而 `vol 50` 走的是 cmd_vol（直接调 player.set_volume
        并写设置），没经过桥，于是 state['applied'] 还停在旧值：
        通知上显示旧音量，按一下通知按钮又会先跳回旧值再加减（用户实测的现象）。
        """
        try:
            v = int(self.get_fn())
            # 只在"还没有值"或"差得明显"时才采纳外部值：
            # 50 刻度 ↔ 15 格换算会差 1%，无脑采纳会导致来回抖
            cur = self.state.get('applied')
            if cur is None or abs(int(cur) - v) >= 2:
                self.state['applied'] = v
                return max(0, min(100, v))
            return max(0, min(100, int(cur)))
        except Exception:
            pass
        try:
            return max(0, min(100, int(self.state['applied'] or 0)))
        except Exception:
            return 0

    def note_applied(self, pct):
        """外部（比如 vol 命令）改了音量：把状态同步过来并刷新通知。"""
        try:
            pct = max(0, min(100, int(pct)))
        except Exception:
            return
        self.state['applied'] = pct
        try:
            self.update_notification(pct, force=True)
        except Exception:
            pass

    def exclusive(self):
        try:
            return bool(self.exclusive_fn())
        except Exception:
            return False

    def pages(self):
        """独占时多一页"音量 ±2%"；非独占时那页没有意义（会被系统 15 格吸掉）。

        另外受设置 volkeys_notify_vol 控制：关掉就完全不显示音量页。
        """
        pg = list(PAGES)
        if not self.exclusive() or not get_prefs().get('notify_vol', True):
            pg = pg[:3]
        return pg

    # ---------------- 系统音量 ----------------
    def read_system(self):
        """读 STREAM_MUSIC。返回 (vol, max) 或 None。"""
        try:
            rc, out, _ms = _termux_volume()
            data = json.loads(out) if out.strip() else []
        except Exception as exc:
            self.state['lasterr'] = str(exc)[:60]
            return None
        for item in data:
            if item.get('stream') == 'music':
                # 字段缺失或 max_volume<=0 都不算有效读数：
                # 以前 `int(vol or 0)` 会把"没有 volume 字段"当成 0，
                # 换算出来就是 0%，于是凭空打一条「[音量] 0%（来自音量键）」
                _v, _m = item.get('volume'), item.get('max_volume')
                try:
                    vol, mx = int(_v), int(_m)
                except (TypeError, ValueError):
                    self.state['lasterr'] = 'music 条目缺 volume/max_volume'
                    return None
                if mx <= 0:
                    self.state['lasterr'] = 'music 的 max_volume=%s（无效）' % mx
                    return None
                self.state['reads'] += 1
                self.state['sys'] = vol
                self.state['max'] = mx
                self.state['lasterr'] = ''
                return vol, mx
        self.state['lasterr'] = '没有 music 流'
        return None

    def write_system(self, pct):
        """把播放器音量写回系统（让系统音量条数值对得上）。"""
        if is_muted():
            return False            # 独占静音期间不写回，免得把系统媒体流又顶起来
        try:
            mx = int(self.state.get('max') or 15)
            target = int(round(max(0, min(100, pct)) * mx / 100.0))
            _termux_volume(['music', str(target)])
            self.state['last_write'] = time.time()
            self.state['sys'] = target
            return True
        except Exception as exc:
            self.state['lasterr'] = '写系统音量失败: %s' % str(exc)[:50]
            return False

    def apply_pct(self, pct, source='', quiet=False):
        pct = max(0, min(100, int(round(pct))))
        try:
            ok = self.apply_fn(pct)
        except Exception as exc:
            self.log('  [ 音量 ] 应用 %d%% 时出错：%r' % (pct, exc))
            return False
        prev = self.state.get('applied')
        self.state['applied'] = pct
        self.state['applies'] += 1
        # 日志只在"数值真的变了"时打，并限速 1 秒一次。
        # 之前静置会刷屏：系统 15 格（6.67%/格）和我们 50 刻度（2%/格）换算会差 1%，
        # 每 0.6 秒轮询一次就"应用"一次、打一行，看着像死循环。
        now = time.time()
        changed = (prev is None) or (int(prev) != int(pct))
        silent = bool(quiet) or ((now - float(self.state.get('last_vol_log') or 0)) < 1.0)
        if ok and changed and not quiet and not silent:
            self.state['last_vol_log'] = now
            self.log('  [ 音量 ] %d%%（来自%s）' % (pct, source or '音量键'))
        elif ok and not changed:
            self.state['vol_same'] = int(self.state.get('vol_same') or 0) + 1
        # 只要音量变了就刷通知内容（防抖在 update_notification 里）。
        # 以前只有"通知按钮"那条路会刷，用 vol 命令或音量键改音量时通知上的
        # 百分比一直是旧的 —— 就是这个原因。
        try:
            self.update_notification(pct)
        except Exception:
            pass
        return ok

    def _poll_loop(self):
        while not self._stop.is_set():
            if not self.poll_enabled:
                self._stop.wait(1.0)
                continue
            if is_muted():
                self._stop.wait(POLL_INTERVAL)
                continue
            got = self.read_system()
            if got is None:
                self.state['fails'] += 1
                if self.state['fails'] >= 3:
                    sweep_stale_clients()      # Termux:API 挂住时会留一堆僵尸客户端
                    if not self.state['warned']:
                        self.state['warned'] = True
                        self.log('  [ 音量 ] termux-volume 连续读取失败，先放慢到 5 秒一次'
                                 '（Termux:API 卡住？点开一次它就好）')
                    self._stop.wait(5.0)
                else:
                    self._stop.wait(POLL_INTERVAL)
                continue
            self.state['fails'] = 0
            self.state['warned'] = False
            _playing = True
            try:
                _playing = bool((self.now_playing_fn() or {}).get('playing'))
            except Exception:
                _playing = True
            vol, mx = got
            prev = self.state.get('sys')
            self.state['sys'] = vol
            self.state['max'] = mx
            # 自己刚写过系统音量：这段时间的变化不算"用户按键"
            if time.time() - self.state['last_write'] < 1.5:
                self._stop.wait(POLL_INTERVAL)
                continue

            if self.exclusive():
                # ===== 独占：与系统音量条【解耦】 =====
                # 以前把系统音量当"旋钮"（一格=±2%），实测问题很多：
                #   · 拖系统音量条时，我们的音量不会立刻跟着变
                #     （系统那条路对独占输出本来就不生效）
                #   · 但改的值会被记进设置，于是【切歌那一刻】突然跳到系统音量的值
                # 结论：独占时干脆不看系统音量条。音量只用
                #   通知里的「音量 ±2%」、vol 命令、volkeys boost 来调。
                if not self.state.get('excl_notice'):
                    self.state['excl_notice'] = True
                    self.log('  [ 音量 ] 独占模式：音量与系统音量条解耦')
                    self.log('         （系统音量条对独占输出不生效，请用通知按钮或 vol 命令）')
            else:
                # ===== 非独占：跟系统 15 格走 =====
                pct = int(round(vol * 100.0 / mx)) if mx else 0
                if self.state['applied'] is None:
                    self.state['applied'] = pct       # 首次只记基线，不主动改
                    self.state['sys_applied'] = vol
                elif self.state.get('sys_applied') == vol:
                    pass                              # 这一格已经处理过，别重复
                elif abs(pct - self.state['applied']) >= 2:
                    # 容差 2%：系统一格 6.67% 换成我们的刻度会差 1%，
                    # 不容差就会 7%→8%→7% 无限来回
                    # 换曲/切换音频路由的那一瞬间，系统音量会瞬时读到 0
                    # （Android 按设备各存一份音量索引，新设备那份默认就是 0）：
                    # 那一下会把我们的音量打成 0% 还写进设置，所以复测一次再决定。
                    if pct == 0 and int(self.state.get('applied') or 0) >= 2:
                        vol, mx, pct = self._reread_if_zero(vol, mx, pct)
                    self.state['sys_applied'] = vol
                    self.apply_pct(pct, '音量键(系统%d/%d)' % (vol, mx),
                                   quiet=not _playing)
                else:
                    self.state['sys_applied'] = vol
            self._stop.wait(POLL_INTERVAL)

    def _reread_if_zero(self, vol, mx, pct):
        """读数为 0% 时复测一次（换曲/路由切换的瞬时 0 不该把音量打没）。"""
        self._stop.wait(0.25)
        again = self.read_system()
        if not again:
            return vol, mx, pct
        v2, m2 = again
        self.state['sys'] = v2
        self.state['max'] = m2
        p2 = int(round(v2 * 100.0 / m2)) if m2 else 0
        self.state['zero_glitch'] = int(self.state.get('zero_glitch') or 0) + 1
        return v2, m2, p2


    def flush_volume(self, force=False):
        """把攒下来的音量增减一次性应用（并且只写一次系统音量）。"""
        d = int(self.state.get('vol_pending') or 0)
        if not d:
            return False
        if not force and time.time() < float(self.state.get('vol_deadline') or 0):
            return False
        self.state['vol_pending'] = 0
        cur = self.current_pct()
        new = max(0, min(100, cur + d))
        if not self.apply_pct(new, '通知按钮'):
            return False
        # 写系统音量是 400ms 一次的重操作：合并之后只写一次（再防抖 0.4 秒）
        now = time.time()
        if now - float(self.state.get('last_syswrite') or 0) >= SYSWRITE_GAP:
            self.state['last_syswrite'] = now
            self.state['syswrite_pending'] = 0
            self.write_system(new)
        else:
            self.state['syswrite_pending'] = new      # 欠着，等下次 tick 补
        self.update_notification(new, force=True)
        return True

    # ---------------- 通知按钮 ----------------
    def _fifo_loop(self):
        # 这个线程很便宜（0.15 秒 stat 一个文件），一直跑着最好：
        # 通知按钮随时可能被按下，不该因为"轮询关了"就罢工。
        while not self._stop.is_set():
            try:
                if os.path.exists(CMD_FILE):
                    with open(CMD_FILE, 'r', encoding='utf-8', errors='ignore') as f:
                        lines = [ln.strip() for ln in f if ln.strip()]
                    try:
                        open(CMD_FILE, 'w').close()      # 读完就清空
                    except Exception:
                        pass
                    now = time.time()
                    for ln in lines:
                        # 按钮动作会写成 "时间戳 命令"；带时间戳的能判断新鲜度：
                        # 超过 STALE_SEC 还没被处理就直接丢（狂点时不会排队十几秒）
                        ts, cmd = 0.0, ln
                        head, _, rest = ln.partition(' ')
                        if head.isdigit():
                            ts, cmd = float(head), rest.strip()
                        if ts and (now - ts) > STALE_SEC:
                            self.state['stale_dropped'] = \
                                int(self.state.get('stale_dropped') or 0) + 1
                            continue
                        self._handle_btn(cmd)
                self.flush_volume()
                # 之前被防抖压住的"写系统音量"到点补上（只写一次）
                _sp = int(self.state.get('syswrite_pending') or 0)
                if _sp and time.time() - float(self.state.get('last_syswrite') or 0) \
                        >= SYSWRITE_GAP:
                    self.state['syswrite_pending'] = 0
                    self.state['last_syswrite'] = time.time()
                    self.write_system(_sp)
            except Exception:
                pass
            self._stop.wait(FIFO_TICK)

    def _handle_btn(self, cmd):
        self.state['btn'] += 1
        # 翻页：只在播放器内部换按钮组，不经过命令队列
        if cmd in ('menu', 'page'):
            self.state['page'] = (int(self.state.get('page') or 0) + 1) % len(self.pages())
            self.update_notification(force=True)
            return
        # play 分类的命令（循环/随机/快进快退）直接转发
        if cmd in ('loop', 'listloop', 'random', 'mode') or cmd.startswith('fwd'):
            # 这些是 play 分类的命令，第四十二次恢复"分类隔离"之后，
            # 顶层裸敲会被拦成"属于【播放控制】分类，顶层不能裸跑"——
            # 所以这里统一用显式前缀 play-xxx（在任何分类里都能执行）。
            line = {'loop': 'play-loop', 'listloop': 'play-listloop',
                    'random': 'play-random', 'mode': 'play-mode'}.get(cmd, cmd)
            if cmd.startswith('fwd'):
                line = 'forward ' + cmd[3:]          # fwd-10 -> forward -10（forward 是表层命令）
            ok = False
            try:
                ok = bool(self.command_fn(line))
            except Exception:
                ok = False
            if not ok:
                self.log('  [ termux:API ] 按钮 %s 没能送达播放器' % cmd)
            # 循环/随机这类是开关，状态变了要让用户看到（播放器那边马上会变）
            self.update_notification(force=True)
            return
        # 音量 ±2%：先攒着，250ms 内的连点合并成一次（狂点时不会排队十几秒）
        if cmd in ('vol-2', 'vol+2', 'vol-', 'vol+'):
            step = 2 if cmd.endswith('+2') or cmd.endswith('+') else -2
            pend = int(self.state.get('vol_pending') or 0) + step
            # 一个合并窗口内最多走 MAX_STEP%（默认 20% = 点 10 下）：
            # 再多的按"狂点"处理，丢弃超出部分，避免一下从 50 跳到 100
            if pend > MAX_STEP_PER_FLUSH:
                pend = MAX_STEP_PER_FLUSH
                self.state['vol_clipped'] = int(self.state.get('vol_clipped') or 0) + 1
            elif pend < -MAX_STEP_PER_FLUSH:
                pend = -MAX_STEP_PER_FLUSH
                self.state['vol_clipped'] = int(self.state.get('vol_clipped') or 0) + 1
            self.state['vol_pending'] = pend
            self.state['vol_deadline'] = time.time() + VOL_MERGE_SEC
            return
        # 播放控制类：交给播放器的命令队列（< 上一首 / || 暂停 / > 下一首）
        if cmd in ('prev', 'next', 'toggle', 'pause', 'play'):
            # 播放器的暂停/继续绑定在"空命令"上（直接按回车那个），
            # 所以 toggle 发一个空行过去
            line = {'prev': 'last', 'next': 'next', 'toggle': '',
                    'pause': '', 'play': ''}[cmd]
            ok = False
            try:
                ok = bool(self.command_fn(line))
            except Exception:
                ok = False
            if not ok:
                self.log('  [ termux:API ] 按钮 %s 没能送达播放器' % cmd)
            return
        try:
            cur = int(self.state['applied']) if self.state['applied'] is not None \
                else int(self.get_fn())
        except Exception:
            cur = 50
        if cmd in ('+', 'up', '+1'):
            new = cur + 2
        elif cmd in ('-', 'down', '-1'):
            new = cur - 2
        elif cmd in ('mute', '0'):
            new = 0
        elif cmd.startswith('set '):
            try:
                new = int(float(cmd.split()[1]))
            except Exception:
                return
        else:
            try:
                new = int(float(cmd))
            except Exception:
                return
        new = max(0, min(100, new))
        if self.apply_pct(new, '通知按钮'):
            self.write_system(new)
            self.update_notification(new)

    def build_content(self, pct=None):
        """拼通知的两行：标题=歌名，内容=艺术家·专辑 + 进度 + 音量。"""
        d = {}
        try:
            d = self.now_playing_fn() or {}
        except Exception:
            d = {}
        title = (d.get('title') or '').strip() or '未在播放'
        artist = (d.get('artist') or '').strip() or '未知艺术家'
        album = (d.get('album') or '').strip()
        who = artist + ((' · ' + album) if album else '')

        if pct is None:
            pct = self.current_pct()
        pct = max(0, min(100, int(pct)))
        vol = '静音' if pct == 0 else '%d%%' % pct

        bits = []
        dur = float(d.get('dur') or 0)
        if dur > 0:
            bits.append('%s / %s' % (_mmss(d.get('pos') or 0), _mmss(dur)))
        bits.append('音量 ' + vol)
        if d and not d.get('playing'):
            bits.append('已暂停')
        _pg = self.pages()
        page = int(self.state.get('page') or 0) % len(_pg)
        mode = (d.get('mode') or '') if isinstance(d, dict) else ''
        _pname = '%d/%d %s' % (page + 1, len(_pg), _pg[page]['name'])
        hint = '按钮组 %s%s（点「菜单 ›」翻页）' % (
            _pname, ('　模式 ' + mode) if mode else '')
        return title, who + '\n' + '　'.join(bits) + '\n' + hint

    def update_notification(self, pct=None, force=False):
        """更新通知内容（同一 id 原地刷新，不会堆一堆）。"""
        if not self.notify_enabled:
            return False
        now = time.time()
        if not force and now - self.state['notify_at'] < NOTIFY_MIN_GAP:
            return False
        self.state['notify_at'] = now
        title, content = self.build_content(pct)
        _pg = self.pages()
        page = int(self.state.get('page') or 0) % len(_pg)
        group = list(_pg[page]['buttons'])

        # 暂停/播放按钮的字跟着状态走：播放中显示"暂停"，暂停时显示"播放"
        playing = True
        try:
            playing = bool((self.now_playing_fn() or {}).get('playing'))
        except Exception:
            playing = True
        mode = ''
        try:
            mode = (self.now_playing_fn() or {}).get('mode') or ''
        except Exception:
            mode = ''

        def _label(lb):
            if lb == 'PLAYPAUSE':
                return '暂停' if playing else '播放'
            if lb == 'MODE':
                # 按钮上直接写当前模式：按一下轮转到下一个
                return ('模式:%s' % mode) if mode else '模式'
            return lb
        group = [(_label(lb), act) for lb, act in group]

        args = ['termux-notification',
                '--id', NOTIFY_ID,
                '--title', title,
                '--content', content,
                '--ongoing',
                # low 更安静，但不少 ROM 会把 low 的常驻通知当"可清理"对象；
                # 开了常驻就用 default，保证暂停久了也不会被顺手清掉
                '--priority', ('default' if self.pin else 'low'),
                '--action', 'echo menu >> %s' % CMD_FILE]
        for i, (label, act) in enumerate(group, 1):
            args += ['--button%d' % i, label,
                     '--button%d-action' % i,
                     # 带上时间戳：桥那边能判断"这条信号是不是已经过期了"
                     'echo "$(date +%%s) %s" >> %s' % (act, CMD_FILE)]
        try:
            _run_killable(args, timeout=10)
            self.state['title'] = title
            self.state['playing'] = playing
            return True
        except Exception as exc:
            self.state['lasterr'] = '发通知失败: %s' % str(exc)[:50]
            return False

    def verify_notification(self):
        """发完通知后查一次列表，确认真的挂上了。

        注意 termux-notification-list 有两个坑（用户实测弹了四条
        "Termux:API Error" 通知，就是它）：
          1) 没给 Termux:API「通知使用权」时，API 应用会抛
             NullPointerException（NotificationListenerService 是 null），
             自己还会弹一条错误通知出来 —— 每次调用都弹一条
          2) 这类失败会伴随一次错误报告写入 /sdcard/termux-plugin_execution_command.log
        所以这里：一旦发现"读不到列表"就把它标成不可靠，之后不再调用，
        常驻自检退化成"每 5 分钟盲补发一次"，不再制造错误通知。
        """
        now = time.time()
        if not get_prefs().get('notify_access', True):
            # 用户明确关掉了"使用通知权限"：一律不碰 termux-notification-list
            # （没授权时它会让 API 抛 NPE 并弹错误通知）
            return None
        if self.state.get('list_unreliable') \
                and now < float(self.state.get('list_retry_at') or 0):
            return None                     # 退避期内不去打扰 API
        data = None
        why = ''
        for attempt in range(3):            # 权限刚给上时，服务要一两秒才连上
            try:
                rc, out, _ms = _run_killable(['termux-notification-list'], timeout=12)
                raw = out or ''
                i = raw.find('[')
                data = json.loads(raw[i:]) if i >= 0 else []
            except Exception as exc:
                data, why = None, '调用失败：%s' % str(exc)[:40]
            else:
                why = '' if data else '列表是空的'
            if data:
                break
            if attempt < 2:
                time.sleep(1.5)
        if not data:
            self._mark_list_unusable(why or '拿不到列表')
            return None
        if self.state.get('list_unreliable'):
            self.state['list_unreliable'] = False
            self.state['list_retry_at'] = 0.0
            if not self.state.get('list_recover_said'):
                self.state['list_recover_said'] = True
                self.log('  [ termux:API ] 通知列表恢复正常，精确自检重新启用')
        for n in data:
            if str(n.get('id')) == NOTIFY_ID:
                return True
            # id 常报成 0、标题又随歌名变，所以按包名判断最稳
            if (n.get('packageName') or '') == 'com.termux.api':
                return True
            if '播放器音量' in (n.get('title') or ''):
                return True
        return False

    def _mark_list_unusable(self, why):
        self.state['list_unreliable'] = True
        self.state['list_why'] = why
        self.state['list_retry_at'] = time.time() + LIST_RETRY_SEC
        self.log('  [ termux:API ] 读不到通知列表（%s）—— 多半是没给 Termux:API「通知使用权」' % why)
        _hint = plugin_log_hint()
        if _hint:
            self.log('         ' + _hint)
        self.log('         先安静 %d 分钟（每读一次都会让 API 弹一条错误通知），' % (LIST_RETRY_SEC // 60))
        self.log('         这期间常驻改成"每 5 分钟盲补发一次"，到点会自动再试。')
        # 引导只做一次（记进设置，跨启动也算）：
        # 第一次没权限 → 说明 + 3 秒后自动弹设置页；之后无论授权与否都不再自动跳转，
        # 只提示可以用 volkeys nls 手动打开。
        _done = False
        try:
            from utils.storage import load_settings
            _done = bool(load_settings().get('volkeys_nls_guided'))
        except Exception:
            _done = bool(self.state.get('nls_guided'))
        if not _done:
            try:
                from utils.storage import save_settings
                save_settings({'volkeys_nls_guided': True})
            except Exception:
                pass
            self.state['nls_guided'] = True
            try:
                threading.Thread(target=self._guide_nls, name='nls-guide',
                                 daemon=True).start()
            except Exception:
                pass
        else:
            self.log('         （已引导过：想再打开设置页就输入 volkeys nls）')

    def _guide_nls(self):
        self.log('  [ termux:API ] 修法：给 Termux:API 打开「通知使用权」')
        self.log('         （和"允许通知"是两个不同权限；调试时建议开，否则错误通知会和真报错混在一起）')
        self.log('         3 秒后自动打开设置页：通知使用权 / 特殊应用权限 → Termux:API → 允许')
        ok = open_notification_access(self.log, delay=3.0)
        if ok:
            self.log('         开好之后回到播放器输入 volkeys notify on 就能恢复精确自检')
            self.log('         （这条只是提醒，不影响播放）')
        else:
            self.log('         自动打开没成功，请手动：设置 → 通知使用权/特殊应用权限 → Termux:API')

    def remove_notification(self):
        try:
            subprocess.run(['termux-notification-remove', NOTIFY_ID],
                           capture_output=True, timeout=10)
            return True
        except Exception:
            return False

    def _tick_loop(self):
        """播放中刷进度；常驻模式下暂停时也定期体检、被清了就补发。"""
        last_pin = 0.0
        last_post = 0.0
        while not self._stop.is_set():
            self._stop.wait(TICK_INTERVAL)
            if self._stop.is_set() or not self.notify_enabled:
                continue
            try:
                np = self.now_playing_fn() or {}
            except Exception:
                np = {}
            playing = bool(np.get('playing'))
            # 播放状态一变（播放↔暂停）立刻刷一次：按钮文案（暂停/播放）要跟着换，
            # 不然要等下一次"播放中"的刷新，暂停时光看着像坏了。
            _prev_playing = self.state.get('playing')
            if _prev_playing is not None and bool(_prev_playing) != playing:
                self.update_notification(force=True)
                last_post = time.time()
                continue
            if playing:
                # 播放中按「进度刷新间隔」刷（volkeys progress，默认 5 秒；以前固定 2 秒）。
                # 刷太勤不划算：每刷一次就是一次 termux-notification 调用（~0.3 秒），
                # 而且不少 ROM（vivo/OriginOS 实测）会把高频静默重发的常驻通知折叠/清掉。
                try:
                    gap = float(get_prefs().get('progress') or 0)
                except Exception:
                    gap = PROGRESS_SEC
                if gap <= 0:
                    continue
                now = time.time()
                if (now - last_post) >= gap:
                    last_post = now
                    self.update_notification(force=True)
                continue
            # 暂停中：不再刷进度（省调用），但开了常驻就定期看一眼
            if self.pin and (time.time() - last_pin) >= PIN_CHECK:
                last_pin = time.time()
                if self.state.get('list_unreliable'):
                    # 读不到列表：干脆每 5 分钟盲补发一次（重发同 id 就是原地刷新，
                    # 不会堆通知，也不会打扰）
                    if (time.time() - float(self.state.get('last_blind') or 0)) >= 300:
                        self.state['last_blind'] = time.time()
                        self.update_notification(force=True)
                elif self.verify_notification() is False:
                    # 补发也有冷却：万一补发本身失败（权限被改、API 挂着），
                    # 别每 60 秒刷一次错误
                    if (time.time() - float(self.state.get('last_repin') or 0)) >= 30:
                        self.state['last_repin'] = time.time()
                        self.log('  [ termux:API ] 通知被系统清理了，补发一次')
                        self.update_notification(force=True)

    # ---------------- 生命周期 ----------------
    def _guard(self, func, name):
        """线程外壳：内部循环意外抛异常时【不让线程死掉】，记一笔后 1 秒重启。

        以前三个循环都写在 while 里、异常靠各自的 try 兜，只要有一处漏了
        （比如取歌名/拼通知时抛），整个线程就静悄悄地没了 —— 表现就是
        "通知不刷新了、常驻自检也不跑了"，看着像 API 死了。
        """
        def run():
            while not self._stop.is_set():
                try:
                    func()
                    return                      # 正常返回 = 已经 stop
                except Exception as exc:
                    self.state['thread_deaths'] = \
                        int(self.state.get('thread_deaths') or 0) + 1
                    self.state['last_death'] = '%s: %r' % (name, exc)
                    try:
                        self.log('  [ 音量 ] %s 线程异常退出（%r），1 秒后自动重启'
                                 % (name, exc))
                    except Exception:
                        pass
                    self._stop.wait(1.0)
        return run

    def threads_alive(self):
        """哪几个线程还活着（没起来的算死）。"""
        alive = {}
        for t in (self._threads or []):
            try:
                alive[t.name] = bool(t.is_alive())
            except Exception:
                alive[t.name] = False
        return alive

    def ensure_threads(self):
        """有线程死了就补起来（死亡拉起）。返回被重启的线程名列表。"""
        if self._stop.is_set():
            return []
        want = [('vol-poll', self._poll_loop),
                ('vol-btn', self._fifo_loop),
                ('vol-tick', self._tick_loop)]
        have = {t.name: t for t in (self._threads or [])}
        restarted = []
        for name, fn in want:
            t = have.get(name)
            if t is not None and t.is_alive():
                continue
            nt = threading.Thread(target=self._guard(fn, name), name=name,
                                  daemon=True)
            nt.start()
            have[name] = nt
            restarted.append(name)
        self._threads = [have[n] for n, _f in want if n in have]
        return restarted

    def start(self):
        if self._threads:
            return self
        t1 = threading.Thread(target=self._guard(self._poll_loop, 'vol-poll'),
                              name='vol-poll', daemon=True)
        t2 = threading.Thread(target=self._guard(self._fifo_loop, 'vol-btn'),
                              name='vol-btn', daemon=True)
        t3 = threading.Thread(target=self._guard(self._tick_loop, 'vol-tick'),
                              name='vol-tick', daemon=True)
        self._threads = [t1, t2, t3]
        for t in self._threads:
            t.start()
        if self.notify_enabled:
            self.update_notification(force=True)
            if self.verify_notification() is False:   # None = 读不到列表，不报警
                self.log('  [ termux:API ] 通知挂起失败：termux-notification 返回成功，但通知列表里找不到。')
                self.log('         可能是系统把 Termux:API 的通知权限关了。')
                self.log('          请打开设置 → 通知管理/应用通知 → Termux:API → 允许通知')
                self.log('         （某些设备还需要关掉它的\"接受智能通知管理/电池优化\"）')
                self.log('')
        return self

    def stop(self):
        self._stop.set()
        if self.notify_enabled:
            self.remove_notification()
        self._threads = []

    def status_line(self):
        s = self.state
        bits = []
        bits.append('轮询: %s' % ('开' if self.poll_enabled else '关'))
        bits.append('音量键: %s' % ('独占精调(±2%)' if self.exclusive() else '跟随系统(15格)'))
        bits.append('通知按钮: %s' % ('开' if self.notify_enabled else '关'))
        if self.notify_enabled:
            bits.append('常驻: %s' % ('开' if self.pin else '关'))
        bits.append('系统音量: %s/%s' % (s.get('sys'), s.get('max')))
        bits.append('播放器: %s' % (('%d%%' % s['applied']) if s.get('applied') is not None else '-'))
        if self.notify_enabled and s.get('title'):
            bits.append('通知: %s' % s['title'])
        if s.get('stale_dropped'):
            bits.append('过期丢弃 %d 次' % s['stale_dropped'])
        if s.get('vol_clipped'):
            bits.append('连按截断 %d 次' % s['vol_clipped'])
        if s.get('vol_same'):
            bits.append('同值跳过 %d 次' % s['vol_same'])
        bits.append('采样 %d 次 / 应用 %d 次 / 按钮 %d 次'
                    % (s.get('reads', 0), s.get('applies', 0), s.get('btn', 0)))
        if s.get('lasterr'):
            bits.append('最后错误: %s' % s['lasterr'])
        return '　'.join(bits)


# ==================== 开关（存在 progress.json 的 settings 里） ====================
def get_prefs():
    """A/B 两档开关：poll = 轮询系统音量键，notify = 通知栏按钮。"""
    try:
        from utils.storage import load_settings
        st = load_settings()
    except Exception:
        st = {}
    # 两个默认都开：用户要的就是 "A+B 混合"。
    # 通知是 low 优先级、不响不震，觉得占地方就 volkeys notify off
    return {'poll': bool(st.get('volkeys_poll', True)),
            'notify': bool(st.get('volkeys_notify', True)),
            'pin': bool(st.get('volkeys_pin', True)),
            # 通知里要不要"音量 ±2%"那一页
            'notify_vol': bool(st.get('volkeys_notify_vol', True)),
            # 允不允许用"通知使用权"相关的接口（termux-notification-list）
            'notify_access': bool(st.get('volkeys_notify_access', True)),
            # ---- Termux:API 保活 / 死亡拉起（见 utils/apikeep.py）----
            'keep': bool(st.get('volkeys_keep', True)),
            'keepsec': _num(st.get('volkeys_keepsec', 30), 30, 10, 600),
            'progress': _num(st.get('volkeys_progress', PROGRESS_SEC),
                             PROGRESS_SEC, 0, 60),
            'rescue': bool(st.get('volkeys_rescue', True))}


def _num(v, default, lo, hi):
    try:
        v = float(v)
    except Exception:
        return default
    if v < lo:
        v = lo
    if v > hi:
        v = hi
    return v


def set_pref(name, value):
    try:
        from utils.storage import save_settings
        if name == 'poll':
            save_settings({'volkeys_poll': bool(value)})
        elif name == 'notify':
            save_settings({'volkeys_notify': bool(value)})
        elif name == 'pin':
            save_settings({'volkeys_pin': bool(value)})
        elif name == 'notify_vol':
            save_settings({'volkeys_notify_vol': bool(value)})
        elif name == 'notify_access':
            save_settings({'volkeys_notify_access': bool(value)})
        elif name == 'keep':
            save_settings({'volkeys_keep': bool(value)})
        elif name == 'rescue':
            save_settings({'volkeys_rescue': bool(value)})
        elif name == 'keepsec':
            save_settings({'volkeys_keepsec': _num(value, 30, 10, 600)})
        elif name == 'progress':
            save_settings({'volkeys_progress': _num(value, PROGRESS_SEC, 0, 60)})
        return True
    except Exception:
        return False

# ==================== 独占时静音系统媒体流 ====================
# 独占播放时系统媒体流如果还有值，别的 App 放音会外放、而且会跟着我们的硬件音量走。
# 这里把 STREAM_MUSIC 打到 0 并记住原值，独占结束再还原。
_MUTE = {'on': False, 'saved': None}


def is_muted():
    return bool(_MUTE.get('on'))


def mute_system_stream():
    """独占开始：把系统媒体流静到 0（记住原值，restore 时还原）。"""
    if _MUTE['on']:
        return True
    try:
        rc, out, _ms = _termux_volume()
        vol = mx = None
        try:
            for item in json.loads(out or '[]'):
                if item.get('stream') == 'music':
                    vol, mx = int(item.get('volume')), int(item.get('max_volume'))
                    break
        except Exception:
            pass
        if vol is not None and vol > 0:
            _MUTE['saved'] = (vol, mx)
            _termux_volume(['music', '0'])
        _MUTE['on'] = True
        return True
    except Exception:
        _MUTE['on'] = True
        return False


def restore_system_stream():
    """独占结束：把系统媒体流还原成被静音前的值。"""
    if not _MUTE['on']:
        return True
    _MUTE['on'] = False
    saved = _MUTE.get('saved')
    _MUTE['saved'] = None
    if not saved:
        return True
    try:
        _termux_volume(['music', str(int(saved[0]))])
        return True
    except Exception:
        return False
