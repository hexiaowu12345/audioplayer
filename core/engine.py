import os
import re
import sys
import queue
import threading
import time
import random

# ---- Windows 控制台 ANSI 颜色支持 ----
def enable_windows_ansi():
    """在 Windows 10+ 上开启控制台对 ANSI 转义序列的支持。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)
        if handle is None or handle == -1:
            return
        mode = ctypes.c_ulong()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
    except Exception:
        pass

enable_windows_ansi()  # 启动时立即开启


def _fix_windows_encoding():
    """Windows 控制台默认 GBK（cp936），打印 🎧 这类字符会抛 UnicodeEncodeError
    把播放器直接打断。这里把标准流切成 UTF-8 + replace（只在 Windows 上动）。"""
    if sys.platform != 'win32':
        return
    for name in ('stdout', 'stderr'):
        fp = getattr(sys, name, None)
        reconf = getattr(fp, 'reconfigure', None)
        if reconf is None:
            continue
        try:
            reconf(encoding='utf-8', errors='replace')
        except Exception:
            pass


_fix_windows_encoding()

try:
    import termios
except ImportError:
    termios = None

from strings import get_str
from utils.formatter import format_time
from utils.storage import (save_progress, load_progress, clear_progress, save_resume, load_resume,
                           save_scan_cache, load_scan_cache)
from .registry import (COMMANDS, COMMAND_GROUP, NAMESPACES, PRIMARY_COMMANDS,
                       resolve_namespace, namespace_name)
from .player import Player
from .scanner import (get_audio_metadata, print_pipeline_info, scan_audio_files,
                      get_audio_files, get_media_files, verify_media)
from .config import check_environment, print_environment_error

INPUT_PROMPT = get_str("prompt")

# 连续失败多少首后触发熔断
MAX_FAIL_STREAK = 5

# 一条命令的输出超过这么久，就把这段时间里用户敲的字符丢掉
# （长列表/扫描/搜索期间敲的字，会在下次回车时整段吐出来，变成一条错误命令）
LONG_OUTPUT_SEC = 0.6


class PlaybackContext:
    def __init__(self):
        self.player = None
        self.index = 0
        self.total = 0
        self.files = []
        self.file_path = None
        self.meta = None
        self.paused = False
        self.offset = 0.0
        self.loop_mode = False        # 单曲循环
        self.list_loop_mode = False   # 列表循环
        self.random_mode = False
        self.fail_streak = 0          # 连续失败计数（供 info/状态展示）
        self.namespace = None         # 当前子集（play/pl/set/sys）
        self.playlist_name = '默认'   # 当前播放列表名
        self.default_files = []       # 默认歌单（首次扫描到的全集）

_cmd_queue = queue.Queue()
_input_thread = None
_prompt_thread = None

# ==================== 提示符管理 ====================
# 目标：提示符永远和用户输入在同一行，输出打印时不会把提示符"顶"到上一行孤零零地挂着。
_PROMPT_STATE = {
    'visible': False,      # 提示符是否正显示着
    'waiting': False,      # 输入线程是不是在等用户敲键盘
    'busy': False,         # 正在执行命令 / 正在往外打输出
    'last_write': 0.0,
    'col': 0,              # 当前光标所在列（用来判断提示符是不是独占一行）
    'pcol': 0,             # 提示符本体是从第几列开始画的
}

# 提示符和普通输出共用一个锁：保证"擦提示符-写输出"这一对动作不会被别的线程插进来，
# 否则在慢终端上（Termux 滚屏慢）会出现 "song_00.mp3♬ > " 这种提示符粘在列表行尾的情况。
_OUT_LOCK = threading.RLock()

_ANSI_RE = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


def _advance_col(col, data):
    """根据写出的内容推算光标列（只关心是不是 0 列，宽度不必精确）。"""
    try:
        d = _ANSI_RE.sub('', data)
    except Exception:
        return col
    if '\n' not in d:
        if '\r' in d:
            return len(d.split('\r')[-1])
        return col + len(d)
    last = d.split('\n')[-1]
    if '\r' in last:
        last = last.split('\r')[-1]
    return len(last)


def _raw_write(data):
    """不经过提示符包装的原始写（内部用，调用方需已持锁）。"""
    out = sys.stdout
    inner = getattr(out, '_stream', out)
    inner.write(data)
    _PROMPT_STATE['col'] = _advance_col(_PROMPT_STATE.get('col', 0), data)
    try:
        inner.flush()
    except Exception:
        pass


def _show_prompt():
    """在当前行打印提示符（用户即将输入）。"""
    with _OUT_LOCK:
        # 抢锁后再确认一次：命令可能刚好开始跑、用户可能刚好按了回车
        if _PROMPT_STATE['busy'] or _PROMPT_STATE['visible']:
            return
        try:
            _PROMPT_STATE['pcol'] = _PROMPT_STATE.get('col', 0)
            _raw_write(_current_prompt)
            _PROMPT_STATE['visible'] = True
        except Exception:
            pass


def _erase_prompt():
    """擦掉还没输入任何内容的那一行提示符。"""
    with _OUT_LOCK:
        if not _PROMPT_STATE['visible']:
            return
        try:
            if _PROMPT_STATE.get('pcol', 0) == 0:
                _raw_write('\r\033[K')     # 提示符独占一行：整行清掉
            else:
                _raw_write('\033[K')        # 粘在别人行尾：只清到行末，不动前面已打的内容
        except Exception:
            pass
        _PROMPT_STATE['visible'] = False


class _PromptAwareStdout(object):
    """任何输出写进来之前，先把悬空的提示符擦掉，保证排版干净。"""

    def __init__(self, stream):
        self._stream = stream

    def write(self, data):
        with _OUT_LOCK:
            if _PROMPT_STATE['visible'] and data and not data.startswith('\r'):
                _erase_prompt()
            _PROMPT_STATE['last_write'] = time.time()
            n = self._stream.write(data)
            _PROMPT_STATE['col'] = _advance_col(_PROMPT_STATE.get('col', 0), data)
            return n

    def flush(self):
        with _OUT_LOCK:
            try:
                return self._stream.flush()
            except Exception:
                return None

    def __getattr__(self, name):
        return getattr(self._stream, name)


# 提示符系统总开关：退出播放后必须把它关掉。
# 不关的后果（用户实测）：在 python REPL 里 import run 跑一次，离开播放循环后
# stdin 读线程还活着，会把 REPL 的输入抢走，♬ > 也会糊在 >>> 后面，输出全乱。
_UI = {'enabled': True}


def install_prompt_stdout():
    if not _UI['enabled']:
        return
    if not isinstance(sys.stdout, _PromptAwareStdout):
        sys.stdout = _PromptAwareStdout(sys.stdout)


def uninstall_ui():
    """拆掉提示符系统：恢复 sys.stdout，停掉提示符/输入线程。"""
    _UI['enabled'] = False
    for k in ('waiting', 'busy', 'visible'):
        try:
            _PROMPT_STATE[k] = False
        except Exception:
            pass
    try:
        if isinstance(sys.stdout, _PromptAwareStdout):
            sys.stdout = sys.stdout._stream
    except Exception:
        pass


def ui_active():
    return bool(_UI['enabled'])


def _readline_ui(poll=0.1):
    """带超时的 readline。

    返回 None 表示"被要求退出" —— 这样关掉 UI 之后读线程会自己收手，
    不会继续抢 REPL 的输入（以前直接阻塞在 readline()，永远醒不过来）。
    """
    try:
        import select as _sel
    except Exception:
        _sel = None
    while _UI['enabled']:
        if _sel is not None:
            try:
                r, _w, _x = _sel.select([sys.stdin], [], [], poll)
            except Exception:
                # Windows 的 select() 只支持 socket，对 stdin 会抛 OSError。
                # 退回阻塞 readline：关 UI 时靠 EOF/close 收手。
                return sys.stdin.readline()
            if not r:
                continue
        try:
            return sys.stdin.readline()
        except (EOFError, KeyboardInterrupt):
            return ''
    return None


def _prompt_guard(interval=0.08, idle=0.10):
    """输出打完之后，把提示符重新补回同一行。
    没有它的话，一旦有输出盖掉提示符，用户要等到下一次输入才会再看到它。"""
    while _UI['enabled']:
        try:
            time.sleep(interval)
            st = _PROMPT_STATE
            if st['waiting'] and not st['visible'] and not st['busy']:
                if time.time() - st['last_write'] >= idle:
                    _show_prompt()
        except Exception:
            pass


def start_prompt_guard():
    global _prompt_thread
    if _prompt_thread is None or not _prompt_thread.is_alive():
        _prompt_thread = threading.Thread(target=_prompt_guard,
                                          name="prompt-guard", daemon=True)
        _prompt_thread.start()


def _input_worker():
    while _UI['enabled']:
        _PROMPT_STATE['waiting'] = True
        # 命令还在执行 / 还在滚长列表时先别画提示符，
        # 否则会和输出抢同一行（长列表里会看到 "xxx.mp3♬ > " 这种粘连）
        time.sleep(0.03)          # 给主循环一点时间把 busy 立起来
        _guard_busy = 0
        while _PROMPT_STATE['busy'] and _guard_busy < 3000:
            time.sleep(0.02)
            _guard_busy += 1
        if not _PROMPT_STATE['visible']:
            _show_prompt()
        line = _readline_ui()
        if line is None:            # UI 被关掉了（退出播放 / 回到 REPL）
            _PROMPT_STATE['visible'] = False
            _cmd_queue.put(None)
            return
        if line == '':
            _PROMPT_STATE['visible'] = False
            _cmd_queue.put(None)
            return
        # 用户已经敲了这一行，提示符不再是"悬空"状态
        with _OUT_LOCK:
            _PROMPT_STATE['waiting'] = False
            _PROMPT_STATE['visible'] = False
            _PROMPT_STATE['last_write'] = time.time()
        line = line.rstrip('\r\n')
        try:
            _dbg('input=%r' % line)
        except Exception:
            pass
        _cmd_queue.put(line)
        # 等这条命令被主循环取走再重新出提示符，避免"命令还没处理就又冒一个提示符"
        for _ in range(300):
            if _cmd_queue.empty():
                break
            time.sleep(0.01)

def start_input_worker():
    global _input_thread
    _UI['enabled'] = True
    install_prompt_stdout()
    start_prompt_guard()
    if _input_thread is None or not _input_thread.is_alive():
        _input_thread = threading.Thread(target=_input_worker, name="stdin-reader", daemon=True)
        _input_thread.start()

def _discard_pending_input(why=''):
    """把"还没被处理"的输入扔掉：终端里排队的字符 + 我们自己的命令队列。

    什么时候会有：自然切歌、打印音频信息、ls -all 滚屏、扫描等耗时操作期间，
    用户可能已经敲了下一个命令（或只是误触），这些字符攒在 tty 里，
    等下一次回车整段送进来 → 拼成一条乱七八糟的命令（用户实测）。
    """
    try:
        flush_input()
    except Exception:
        pass
    try:
        clear_queue()
    except Exception:
        pass
    try:
        _dbg('清空输入缓存（%s）' % (why or '-'))
    except Exception:
        pass


def flush_input():
    try:
        if termios is not None:
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        else:
            import msvcrt
            while msvcrt.kbhit():
                msvcrt.getch()
    except Exception:
        pass

def clear_queue():
    while not _cmd_queue.empty():
        try:
            _cmd_queue.get_nowait()
        except queue.Empty:
            break

# ==================== 提示符（跟随当前子集） ====================
_PROMPT_KEYS = {
    None: "prompt",
    'play': "prompt_play",
    'pl': "prompt_pl",
    'set': "prompt_set",
    'sys': "prompt_sys",
}
_current_prompt = get_str("prompt")


def set_prompt(ns):
    global _current_prompt
    _current_prompt = get_str(_PROMPT_KEYS.get(ns, "prompt"))


def normalize_input(raw):
    """只做两个全角符号的兼容：？-> ?，行首 ＋ -> +。其它字符一律不动。"""
    line = str(raw).replace('？', '?')
    stripped = line.lstrip()
    if stripped.startswith('＋'):
        idx = line.index('＋')
        line = line[:idx] + '+' + line[idx + 1:]
    return line


# 行首莫名其妙多出来的标点（"." / "。" / "·" …）。
# 这些不是播放器打的：engine 日志里出现过 input='.usb on'、input='.usb micro'，
# 用户确实没敲这个点 —— 是终端/输入法在"上一行命令还在跑"的时候塞进来的
# （Termux 里最常见：键盘上误触句号，或中文输入法把首字符带上标点）。
# 与其让整条命令变成"未知指令"，不如把这种孤立的前导标点剥掉再解析。
_STRAY_LEAD = '.。·、,，:：;；\'"`'

def _strip_stray_lead(line):
    n = 0
    while line and line[0] in _STRAY_LEAD and len(line) > 1 and n < 2:
        line = line[1:]
        n += 1
    return line


def _is_word_start(ch):
    return ch.isalnum() or ('\u4e00' <= ch <= '\u9fff')


import re
_SEEK_RE = re.compile(r'^[+-]?\d+(?:\.\d+)?$')   # +30 / -10 / 30 / +12.5


def _suggest(name, candidates):
    import difflib
    cands = [c for c in candidates if c]
    # 前缀优先：lst -> ls，而不是相似度更高的 last
    pref = [c for c in cands if name.startswith(c)]
    if pref:
        return max(pref, key=len)
    try:
        matches = difflib.get_close_matches(name, cands, n=1, cutoff=0.6)
    except Exception:
        return None
    return matches[0] if matches else None


def _all_command_words(primary_only=False):
    words = set(PRIMARY_COMMANDS) if primary_only else set(COMMANDS.keys())
    words.update(NAMESPACES.keys())
    for cn, aliases in NAMESPACES.values():
        words.add(cn)
        words.update(aliases)
    words.discard('')
    return sorted(w for w in words if w)


def _enter_namespace(ctx, ns):
    if ctx.namespace == ns:
        print(get_str("ns_already", name=namespace_name(ns)))
        return None
    ctx.namespace = ns
    set_prompt(ns)
    print(get_str("ns_enter", name=namespace_name(ns)))
    print(get_str("ns_hint", name=namespace_name(ns)))
    return None


def _leave_namespace(ctx):
    if not ctx.namespace:
        print(get_str("ns_none"))
        return None
    ctx.namespace = None
    set_prompt(None)
    print(get_str("ns_exit"))
    return None


def _run_group_command(ctx, ns, name, args):
    """在指定子集内执行命令，返回 (是否已处理, action)。"""
    if ns == 'pl':
        from module.playlist import cmd_playlist
        return True, cmd_playlist(ctx, [name] + args)

    entry = COMMANDS.get(name)
    if entry and COMMAND_GROUP.get(name) == ns:
        return True, entry[1](ctx, args)

    other = resolve_namespace(name)
    if other and not args:
        return True, _enter_namespace(ctx, other)
    return False, None


def unclosed_quote(line):
    """检查这一行有没有没闭合的引号，返回引号字符；没问题返回 None。

    只做提示，不改任何内容（名字仍按用户输入处理）。
    """
    quote = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == '\\' and i + 1 < n:
            i += 2
            continue
        if quote:
            if ch == quote:
                quote = None
        elif ch in ('"', "'"):
            quote = ch
        i += 1
    return quote


def split_args(line):
    """按 shell 习惯切参数：支持引号和反斜杠转义。

    - "双引号" / '单引号' 里的空格算内容
    - \空格、\"、\\ 有转义作用（反斜杠后面跟别的字符时按字面保留，
      这样 Windows 路径 C:/music 之类不会被吃掉）
    """
    out = []
    cur = []
    quote = None
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if ch == '\\' and i + 1 < n:
            nxt = line[i + 1]
            if nxt in (' ', '\t', '"', "'", '\\'):
                cur.append(nxt)
                i += 2
                continue
            cur.append(ch)
            i += 1
            continue
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
            i += 1
            continue
        if ch in ('"', "'"):
            quote = ch
            i += 1
            continue
        if ch.isspace():
            if cur:
                out.append(''.join(cur))
                cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    if cur:
        out.append(''.join(cur))
    return out


def _dispatch_impl(raw_line, ctx):
    line = normalize_input(raw_line).strip()
    # 行首多出来的孤立标点（".usb on" 这种）先剥掉，再当正常命令解析
    if len(line) > 1 and line[0] in _STRAY_LEAD and _is_word_start(line[1]):
        fixed = _strip_stray_lead(line)
        if fixed != line:
            _dbg('input 行首多了标点，已忽略：%r -> %r' % (line, fixed))
            line = fixed
    if not line:
        entry = COMMANDS.get('')
        return entry[1](ctx, []) if entry else None

    _q = unclosed_quote(line)
    if _q:
        print('  ⚠️ 引号 %s 没有闭合，后面的内容会被一起当成名字的一部分' % _q)
        print('     （没有自动修改你的输入；需要字面引号请用 \\%s 转义）' % _q)
    parts = split_args(line)
    name = parts[0].lower()
    args = parts[1:]

    # ---- 1. 返回顶层 / 切换子集 ----
    if name in ('back', '..'):
        return _leave_namespace(ctx)
    if name == 'cd':
        if not args or args[0] in ('..', '~', '/'):
            return _leave_namespace(ctx)
        ns = resolve_namespace(args[0])
        if ns:
            return _enter_namespace(ctx, ns)
        print(get_str("ns_unknown", name=args[0]))
        return None

    # ---- 2. pl 无参数：保持旧行为，先列歌单、不进入子集 ----
    if name == 'pl' and not args:
        from module.playlist import cmd_playlist
        return cmd_playlist(ctx, [])

    # ---- 3. 父集-子命令：play-loop / 设置-usb / pl-add ----
    for sep in ('-', '－', '·'):
        if sep in name:
            head, _, tail = name.partition(sep)
            ns = resolve_namespace(head)
            if ns and tail:
                handled, action = _run_group_command(ctx, ns, tail, args)
                if handled:
                    return action

    # ---- 4. 父集 + 空格子命令：play loop / set usb on / 设置 usb ----
    ns = resolve_namespace(name)
    if ns:
        if not args:
            return _enter_namespace(ctx, ns)
        handled, action = _run_group_command(ctx, ns, args[0].lower(), args[1:])
        if handled:
            return action

    # 说明：这里【不再】让分类命令在顶层裸跑。
    # 之前为了"敲 usb rate auto 别被拦"临时放开了，代价是分类等于没有：
    # 任何 play/set/sys 的命令在顶层都能直接执行，将来一旦重名（比如
    # set 的 volume 和 play 的 vol）就没人能确定敲的是哪个。
    # 现在规矩回到"必须带分类"，但提示写成可以直接照抄的完整写法。

    # ---- 5. 表层命令始终可用 ----
    entry = COMMANDS.get(name)
    if entry and COMMAND_GROUP.get(name) == 'basic':
        return entry[1](ctx, args)

    # ---- 6. 子集内直接敲命令（进入 play 后打 loop）----
    if ctx.namespace:
        handled, action = _run_group_command(ctx, ctx.namespace, name, args)
        if handled:
            return action

    # ---- 7. 其它命令：必须带分类信息，不再"裸名就能跑" ----
    if entry:
        grp = COMMAND_GROUP.get(name, 'basic')
        if grp != 'basic' and grp != ctx.namespace:
            if ctx.namespace:
                print('  ⚠️ 你现在在【%s】分类里，而「%s」属于【%s】分类' % (
                    namespace_name(ctx.namespace), name, namespace_name(grp)))
                print('     先 back 回顶层再敲，或者显式写成 %s-%s' % (grp, name))
            else:
                _tail = (' ' + ' '.join(args)) if args else ''
                print('  ⚠️ 「%s」属于【%s】分类，顶层不能裸跑' % (name, namespace_name(grp)))
                print('     可以照抄：%s-%s%s' % (grp, name, _tail))
                print('     或者：   %s %s%s   （先进分类，之后同类命令都不用带前缀）'
                      % (grp, name, _tail))
                print('     看全部分类：help')
            return None
        return entry[1](ctx, args)

    # ---- 8. 进度跳转 +30 / -10 ----
    # 只认"纯数字上下跳"：以前是 name[0] in '+-<>' 就转发给 forward，
    # 任何以符号开头的错字（＋、->、>>…）都会撞进 forward，打印出
    # "用法: +30 或 -10 或 forward 30"，看上去就像被解析成了快进指令。
    if name and not name.startswith('-n') and _SEEK_RE.match(name):
        from module.playback import cmd_forward
        return cmd_forward(ctx, [name])

    # ---- 9. 纠错提示：只提示，绝不自动执行 ----
    # 先在主命令名里找，找不到再看别名，避免提示出奇怪的别名
    hint = (_suggest(name, _all_command_words(primary_only=True))
            or _suggest(name, _all_command_words()))
    if hint:
        print(get_str("unknown_cmd_hint", name=name, hint=hint))
    else:
        print(get_str("unknown_cmd", name=name))
    return None



def _dbg(msg):
    """轻量调试日志：写 engine 日志，同时喂给诊断时间线（report 会打包走）。"""
    try:
        from utils import diag
        diag.event('engine', msg)
    except Exception:
        pass
    try:
        import time as _t, os as _o
        try:
            from utils import paths as _paths
            _lp = _paths.tmpdir('audioplayer_engine.log')
        except Exception:
            import tempfile as _tf
            _lp = _o.path.join(_tf.gettempdir(), 'audioplayer_engine.log')
        try:
            from utils import logguard
            _ok, _note = logguard.get('engine', window=30.0, burst=30).check(
                ('engine', str(msg)[:80]))
            if not _ok:
                return
            if _note:
                msg = '%s %s' % (msg, _note)
        except Exception:
            pass
        try:
            # 顺手加个上限：万一某段逻辑陷入循环，这个文件也会失控
            if _o.path.exists(_lp) and _o.path.getsize(_lp) > 2 * 1024 * 1024:
                _o.replace(_lp, _lp + '.1')
        except Exception:
            pass
        with open(_lp, 'a', encoding='utf-8') as f:
            f.write('%s %s\n' % (_t.strftime('%H:%M:%S'), msg))
    except Exception:
        pass

_HOTPLUG = {'tried': False}


def dispatch(raw_line, ctx):
    """执行一条命令。

    包一层 busy 状态：命令执行期间（尤其是 ls -all 这种长列表滚屏）
    提示符守卫不能往屏幕中间补提示符，否则会粘在列表行里。
    """
    _PROMPT_STATE['busy'] = True
    _t0 = time.time()
    try:
        return _dispatch_impl(raw_line, ctx)
    finally:
        try:
            sys.stdout.flush()
        except Exception:
            pass
        _PROMPT_STATE['busy'] = False
        _PROMPT_STATE['last_write'] = time.time()
        try:
            if time.time() - _t0 >= LONG_OUTPUT_SEC:
                _discard_pending_input('命令输出 %.1fs' % (time.time() - _t0))
        except Exception:
            pass


def wait_for_action(ctx, poll_interval=0.2):
    player = ctx.player
    while True:
        # 这里原本每 ~5 秒跑一次 termux-usb -l 做"热插拔自动切独占"。
        # 按用户要求整段删掉了：
        #   · 它会阻塞主循环（Termux:API 一卡就是 3~15 秒没响应）
        #   · 自动抢设备会在没授权的情况下"以为独占成功"，白白浪费一首歌
        # 现在独占只能手动开：usb on。插上小尾巴后敲一次就行。
        if not player.is_playing():
            try:
                _fin = None
                try:
                    _fin = player.usb.finished_ok() if getattr(player, 'usb', None) else None
                except Exception:
                    pass
                _dbg('eof: usb=%s rc=%s usb_died=%s finished=%s' % (
                    getattr(player, 'usb', None) is not None,
                    player.returncode(), getattr(player, '_usb_died', None), _fin))
            except Exception:
                pass
            return 'eof'
        try:
            line = _cmd_queue.get(timeout=poll_interval)
        except queue.Empty:
            continue
        if line is None:
            return 'quit'
        action = dispatch(line, ctx)
        if action:
            return action

# ==================== 核心播放引擎 ====================

def _wait_after_fuse(ctx):
    """熔断后暂停自动推进，等待用户明确指令。"""
    print(get_str("fuse_wait_hint"))
    while True:
        try:
            line = _cmd_queue.get()
        except Exception:
            return 'quit'
        if line is None:
            return 'quit'
        action = dispatch(line, ctx)
        if action is None:
            continue
        if action == 'quit':
            return 'quit'
        if action in ('rescan', 'replay'):
            return action
        if isinstance(action, tuple) and action[0] in ('rescan', 'refresh'):
            return action
        if isinstance(action, tuple) and action[0] in ('next', 'last', 'switch',
                                                      'play_playlist', 'pl_reordered'):
            return action
        print(get_str("fuse_need_action"))


def _targets_from_opts(folder_paths, paths, recursive):
    """整理扫描目标 -> [(根路径, 是否递归)]。

    - 明确给了路径：按用户指定，默认只扫本层，-r 才递归
    - 没给路径：沿用启动时的目录，保持旧的递归全量行为
    """
    if paths:
        rec = bool(recursive) if recursive is not None else False
        return [(p, rec) for p in paths], True
    return [(p, True) for p in (folder_paths or [])], False


def _in_scope(path, targets):
    """判断某个文件是否落在扫描范围内。"""
    p = os.path.normpath(path)
    for root, rec in targets:
        root = os.path.normpath(root)
        if rec:
            if p == root or p.startswith(root + os.sep):
                return True
        elif os.path.dirname(p) == root:
            return True
    return False


def _rescan_media(ctx, files, folder_paths, player, paths=None, recursive=None):
    """完整扫描（重建缓存）：清空进度、停止播放，整库重来。

    返回 (index, start_offset)；扫描失败返回 None。
    """
    old_file = ctx.file_path
    try:
        old_pos = player.current_position()
    except Exception:
        old_pos = 0.0
    player.stop()
    clear_progress()

    targets, custom = _targets_from_opts(folder_paths, paths, recursive)
    if not targets:
        print(get_str("rescan_no_dir"))
        return None

    if custom:
        print(get_str("rescan_path_start", total=len(targets)))
        new_files = []
        for root, rec in targets:
            if not os.path.exists(root):
                print(get_str("path_not_exist", folder=root))
                continue
            print(get_str("scanning", folder=root))
            new_files.extend(get_audio_files(root, recursive=rec))
        new_files.sort()
    else:
        print(get_str("rescan_start"))
        new_files = scan_and_filter_audio([t[0] for t in targets])

    total = len(new_files)
    if total == 0:
        print(get_str("rescan_empty"))
        return None

    files[:] = new_files
    ctx.total = total
    ctx.files = files
    ctx.default_files = list(files)      # 重新扫描后默认歌单同步更新
    print(get_str("rescan_done", total=total))

    if old_file in files:
        print(get_str("rescan_restored"))
        return (files.index(old_file), old_pos)
    return (0, 0.0)


def _incremental_rescan(ctx, files, folder_paths, player, paths=None, recursive=None):
    """增量扫描（第二种扫描方式）：不动缓存、不打断播放。

    只对扫描范围做"目录列举 + 已存在性比对"：
      磁盘有、缓存没有  -> 追加
      缓存有、磁盘没有  -> 移除
    不解析任何音频元数据，所以比完整扫描快得多。

    返回 (index, start_offset)；失败返回 None。
    """
    old_file = ctx.file_path
    try:
        old_pos = player.current_position()
    except Exception:
        old_pos = 0.0

    if paths:
        targets, _ = _targets_from_opts(folder_paths, paths, recursive)
    elif folder_paths:
        # 没给路径：沿用启动目录递归比对（只列目录+判存在，不读元数据）
        targets = [(p, True) for p in folder_paths]
    else:
        # 启动目录未知：退化为按缓存中现存文件所在目录逐层比对
        dirs = sorted({os.path.dirname(f) for f in files})
        targets = [(d, False) for d in dirs]

    if not targets:
        print(get_str("rescan_no_dir"))
        return None

    print(get_str("incr_rescan_start", total=len(files)))

    disk = set()
    for root, rec in targets:
        if not os.path.isdir(root):
            if paths:
                print(get_str("path_not_exist", folder=root))
            continue                       # 目录被删掉，其下文件会在下面被移除
        for f in get_audio_files(root, recursive=rec):
            disk.add(f)

    kept, removed = [], []
    for f in files:
        if _in_scope(f, targets):
            if f in disk:
                kept.append(f)
            else:
                removed.append(f)
        else:
            kept.append(f)

    known = set(files)
    added = sorted(f for f in disk if f not in known)
    new_files = sorted(kept + added)

    if not new_files:
        print(get_str("rescan_empty"))
        return None

    default_pl = getattr(ctx, 'playlist_name', '默认') or '默认'
    if default_pl == '默认':
        files[:] = new_files
    else:
        # 自定义歌单：只同步删除失效曲目，不把新扫到的歌硬塞进歌单
        files[:] = [f for f in files
                    if (not _in_scope(f, targets)) or f in disk]
    ctx.total = len(files)
    ctx.files = files

    # 默认歌单跟着增删同步，缓存直接落盘（不清空、不重写整库）
    defaults = [f for f in ctx.default_files
                if (not _in_scope(f, targets)) or f in disk]
    known_default = set(defaults)
    defaults.extend(f for f in added if f not in known_default)
    ctx.default_files = sorted(defaults)
    save_scan_cache(new_files, folder_paths)

    if added or removed:
        print(get_str("incr_rescan_done", added=len(added),
                      removed=len(removed), total=len(new_files)))
    else:
        print(get_str("incr_rescan_none", total=len(new_files)))

    if old_file in files:
        return (files.index(old_file), old_pos)
    return (0, 0.0)


def _prune_media(ctx, files, folder_paths, player, video=False,
                 paths=None, recursive=None):
    """减量扫描（sys prune）：只减不增。

    依据是**默认列表里已有的条目**，逐个校验"还在不在、还能不能读"：
      文件不存在 / 0 字节 / 解不出时长  → 从默认列表、当前列表、扫描缓存里删掉
    不新增任何音频（这是它和 rescan / refresh 的根本区别）。

    video=True 时：
      · 默认列表里已有的视频条目同样校验
      · 扫描根目录下新出现的视频会被收进默认列表（音频仍然只减不增）

    返回 (index, 当前播放位置)；没变化返回 None。
    """
    from utils import playlists as _pl

    # 全局开了"视频扫描"就等同于这次也带 -v；-v 只是单次强制
    try:
        from utils.storage import video_scan_enabled
        video = bool(video or video_scan_enabled())
    except Exception:
        pass

    base = list(getattr(ctx, 'default_files', None) or files)
    if not base:
        print(get_str("prune_empty"))
        return None

    print(get_str("prune_start", total=len(base),
                  video='（含视频）' if video else '（只查音频）'))

    # 单首校验 ~160ms（都是 /sdcard 上的小文件读取），几百首串行会让人以为卡死：
    # 用线程池并发读（纯 I/O），再把进度打在同一行。
    bad = []
    total_check = len(base)
    workers = max(2, min(8, (os.cpu_count() or 4)))

    def _check(path):
        try:
            return path, verify_media(path)
        except Exception as exc:            # 单个文件出错不能拖垮整轮
            return path, (False, '校验异常: %s' % exc)

    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        pool = ThreadPoolExecutor(max_workers=workers)
        futures = [pool.submit(_check, p) for p in base]
        done = 0
        for fut in as_completed(futures):
            path, (ok, why) = fut.result()
            done += 1
            if not ok:
                bad.append((path, why))
            if done % 10 == 0 or done == total_check:
                try:
                    sys.stdout.write('\r\033[K  检查中: [%d/%d] %s'
                                     % (done, total_check, os.path.basename(path)[:38]))
                    sys.stdout.flush()
                except Exception:
                    pass
        pool.shutdown(wait=True)
    except Exception:
        # 线程池不可用就退回串行，别因为优化把功能弄没了
        bad = []
        for i, path in enumerate(base, 1):
            ok, why = verify_media(path)
            if not ok:
                bad.append((path, why))
    try:
        sys.stdout.write('\r\033[K')
        sys.stdout.flush()
    except Exception:
        pass

    if not bad:
        extra = ''
        if video:
            added_v = _prune_add_videos(ctx, folder_paths, paths, recursive)
            if added_v:
                extra = get_str("prune_video_added", count=added_v)
                print(extra)
                save_scan_cache(list(ctx.default_files), folder_paths)
                return (files.index(ctx.file_path) if ctx.file_path in files else 0,
                        player.current_position() if player else 0.0)
        print(get_str("prune_none", total=len(base)))
        return None

    badset = {p for p, _ in bad}
    keep = [p for p in base if p not in badset]

    # 当前播放列表（可能是自定义歌单）
    removed_now = [f for f in files if f in badset]
    files[:] = [f for f in files if f not in badset]
    ctx.files = files
    ctx.total = len(files)
    ctx.default_files = keep

    # 自定义歌单里指向坏文件的条目也清掉（否则点了就报错）
    pl_hit = 0
    try:
        data = _pl.load_all()
        dirty = False
        for name, item in data.items():
            tracks = item.get('tracks') or []
            keep_tracks = [t for t in tracks if t not in badset]
            if len(keep_tracks) != len(tracks):
                item['tracks'] = keep_tracks
                pl_hit += len(tracks) - len(keep_tracks)
                dirty = True
        if dirty:
            _pl.save_all(data)
    except Exception:
        pass

    save_scan_cache(keep, folder_paths)

    print(get_str("prune_done", removed=len(bad), total=len(keep),
                  now=len(removed_now), pl=pl_hit))
    for path, why in bad[:10]:
        print('   - %s  (%s)' % (os.path.basename(path)[:46], why))
    if len(bad) > 10:
        print(get_str("prune_more", count=len(bad) - 10))

    if video:
        added_v = _prune_add_videos(ctx, folder_paths, paths, recursive)
        if added_v:
            print(get_str("prune_video_added", count=added_v))
            save_scan_cache(list(ctx.default_files), folder_paths)
            files[:] = [f for f in files]   # 自定义歌单不塞视频，保持原样

    # 当前这首要是被删了：文件可能还开着，先不打断，提示一句
    cur = ctx.file_path
    if cur in badset:
        print(get_str("prune_current_gone",
                      file=os.path.basename(cur)[:40]))
    idx = files.index(cur) if cur in files else 0
    try:
        pos = player.current_position() if player else 0.0
    except Exception:
        pos = 0.0
    return (idx, pos)


def _prune_add_videos(ctx, folder_paths, paths, recursive):
    """video=True 时，把扫描根目录下新出现的视频收进默认列表（音频不动）。"""
    targets, _custom = _targets_from_opts(folder_paths, paths, recursive)
    if not targets:
        return 0
    known = set(getattr(ctx, 'default_files', None) or [])
    fresh = []
    for root, rec in targets:
        if not os.path.isdir(root):
            continue
        for f in get_media_files(root, recursive=rec, video=True):
            if f in known:
                continue
            from .scanner import _is_video
            if not _is_video(f):
                continue                    # 只收视频，音频仍然只减不增
            ok, _why = verify_media(f)
            if ok:
                fresh.append(f)
    if not fresh:
        return 0
    merged = sorted(set(known) | set(fresh))
    ctx.default_files = merged
    if (getattr(ctx, 'playlist_name', '默认') or '默认') == '默认':
        ctx.files[:] = merged
        ctx.total = len(merged)
    return len(fresh)


def _random_index(total):
    if total <= 1:
        return 0
    return random.randint(0, total - 1)


def _await_playback_action(ctx, player, file_path, duration):
    """等当前曲目播完或用户下指令；seek 就地处理，不退出。"""
    while True:
        try:
            action = wait_for_action(ctx)
        except KeyboardInterrupt:
            action = 'quit'
        if isinstance(action, tuple) and action[0] == 'seek':
            delta = action[1]
            new_pos = max(0.0, player.current_position() + delta)
            if duration > 0 and new_pos >= duration - 0.3:
                print(get_str("seek_end"))
                return 'eof'
            print(get_str("seek_to", pos=format_time(new_pos)))
            player.start(file_path, duration=duration, offset=new_pos)
            continue
        return action


# ==================== 核心播放引擎 ====================

def _apply_volume_pct(ctx, pct):
    """把百分比音量真的落到当前播放链路上（hw FIFO / sw 实时 / mpv IPC）。"""
    from utils import usbdac
    pct = max(0, min(100, int(pct)))
    try:
        usbdac.set_volume_step(int(round(pct / 2.0)))
        usbdac.set_usb_volume(pct)
    except Exception:
        pass
    pl = getattr(ctx, 'player', None)
    if pl is None:
        return False
    if not _usb_exclusive_live(ctx):
        # 系统通道：STREAM_MUSIC 已经把音量调了，这里再改 mpv 就是双重衰减
        # （系统 5/15≈33% × mpv 50% ≈ 16%，用户听到的就是"几乎没声"）
        try:
            pl._external_volume = True
        except Exception:
            pass
        return True
    try:
        pl._external_volume = False
        return bool(pl.set_volume(pct))
    except Exception:
        return False


def _now_playing(ctx):
    """通知要显示的内容：歌名 / 艺术家 / 专辑 / 当前位置 / 总时长。

    标题优先级：元数据 title → 文件名（去扩展名）；艺术家缺省写"未知艺术家"。
    """
    meta = getattr(ctx, 'meta', None) or {}
    title = (meta.get('title') or '').strip()
    if not title:
        f = getattr(ctx, 'file_path', '') or ''
        title = os.path.splitext(os.path.basename(f))[0] if f else ''
    pos = 0.0
    playing = False
    try:
        if getattr(ctx, 'player', None) is not None:
            pos = float(ctx.player.current_position() or 0.0)
            playing = bool(ctx.player.is_playing())
    except Exception:
        pos, playing = 0.0, False
    # 播放模式（顺序/单曲/列表/随机）—— 通知上那个"模式:"按钮要显示它
    mode = ''
    try:
        from module.playback import current_play_mode
        mode = current_play_mode(ctx)[0]
    except Exception:
        mode = ''
    return {'title': title,
            'artist': (meta.get('artist') or '').strip(),
            'album': (meta.get('album') or '').strip(),
            'pos': pos,
            'dur': float(meta.get('duration') or 0.0),
            'playing': playing,
            'mode': mode}


def _notify_command(line):
    """通知按钮（上一首/暂停/下一首）→ 塞进播放器的命令队列。"""
    try:
        _cmd_queue.put(str(line))
        return True
    except Exception:
        return False


def _usb_exclusive_live(ctx):
    """现在是不是真的在独占输出（决定音量键按"2% 精调"还是"跟随系统"）。"""
    try:
        from utils import usbdac
        if not usbdac.usb_armed():
            return False
        usb = getattr(getattr(ctx, 'player', None), 'usb', None)
        if usb is None:
            return False
        try:
            return bool(usb.alive())
        except Exception:
            return True
    except Exception:
        return False


def _start_volbridge(ctx):
    """A+B 混合音量：A=轮询系统音量（音量键），B=通知栏按钮。

    两条都只是"事件源"，落到播放器还是用 _apply_volume_pct()；
    不依赖 Shizuku / root，只要 Termux:API（termux-volume / termux-notification）。
    """
    try:
        from utils import volkeys
        prefs = volkeys.get_prefs()
        if not prefs.get('poll') and not prefs.get('notify'):
            return None
        if not shutil_which('termux-volume'):
            return None
        from utils import usbdac
        br = volkeys.VolBridge(
            apply_fn=lambda pct: _apply_volume_pct(ctx, pct),
            get_fn=lambda: usbdac.volume_percent(),
            log=print,
            poll=prefs.get('poll', True),
            notify=prefs.get('notify', False),
            now_playing_fn=lambda: _now_playing(ctx),
            command_fn=_notify_command,
            exclusive_fn=lambda: _usb_exclusive_live(ctx),
            pin=prefs.get('pin', True))
        try:
            if getattr(ctx, 'player', None) is not None:
                ctx.player._bridge_active = True
                ctx.player._external_volume = not _usb_exclusive_live(ctx)
        except Exception:
            pass
        br.state['applied'] = usbdac.volume_percent()
        # 起播时以【播放器存的音量】为准，并写回系统：
        # 否则插上小尾巴那一刻会被系统里那条 volume_music_usb_headset（可能是 0）
        # 一把拉到静音，听感就是"一插就没声"。
        try:
            br.write_system(br.state['applied'])
        except Exception:
            pass
        br.start()
        print('  [音量] 音量键桥已启动（%s%s）'
              % ('轮询系统音量' if prefs.get('poll') else '轮询关',
                 '，通知按钮已挂出' if prefs.get('notify') else ''))
        return br
    except Exception as exc:
        print('  [音量] 音量键桥启动失败（不影响播放）：%r' % exc)
        return None


def shutil_which(name):
    import shutil
    return shutil.which(name)


def run_playback(files, env, start_index=0, start_offset=0.0, folder_paths=None):
    total = len(files)
    ctx = PlaybackContext()
    ctx.scan_roots = list(folder_paths or [])     # cache 命令要看这个
    ctx.total = total
    ctx.files = files
    ctx.default_files = list(files)      # 默认歌单
    player = Player(env)
    ctx.player = player
    # 恢复上次的播放模式（顺序/单曲/列表/随机）——以前每次启动都回到顺序
    try:
        from module.playback import restore_play_mode
        _mode = restore_play_mode(ctx)
        if _mode and _mode != '顺序':
            print("  [播放模式] 沿用上次：%s" % _mode)
    except Exception:
        pass
    ctx.volbridge = _start_volbridge(ctx)
    index = start_index
    should_save_progress = False
    is_first_play = True
    fail_streak = 0
    fuse_paused = False
    skip_restart = False      # 增量扫描后保持当前播放，不重新 start

    try:
        while 0 <= index < total:
            action = None
            duration = 0.0
            failed = False

            if fuse_paused:
                # ---- 熔断恢复：先听用户的 ----
                fuse_paused = False
                fail_streak = 0
                action = _wait_after_fuse(ctx)
            elif skip_restart:
                # ---- 增量扫描命中当前曲目：接着听，不重开进程 ----
                skip_restart = False
                file_path = files[index]
                ctx.file_path = file_path
                duration = (ctx.meta or {}).get('duration', 0.0)
                # 起播的音频信息/独占提示都打完了，这段期间敲的字符一律丢掉
                _discard_pending_input('起播打印完毕')
                action = _await_playback_action(ctx, player, file_path, duration)
            else:
                flush_input()
                clear_queue()
                file_path = files[index]
                ctx.file_path = file_path
                meta = get_audio_metadata(file_path)

                if not meta:
                    name = os.path.basename(file_path)
                    print(get_str("skip_file", file=name))
                    fail_streak += 1
                    ctx.fail_streak = fail_streak
                    print(get_str("play_fail", count=fail_streak,
                                  max=MAX_FAIL_STREAK, file=name))
                    if fail_streak >= MAX_FAIL_STREAK:
                        print(get_str("fuse_tripped", max=MAX_FAIL_STREAK))
                        fuse_paused = True
                        continue          # 停在失败这首，等用户指令
                    index += 1
                    continue

                ctx.index = index
                ctx.meta = meta
                ctx.paused = False
                duration = meta.get('duration', 0.0)

                play_offset = getattr(ctx, 'hot_offset', 0.0) or (
                    start_offset if (index == start_index and is_first_play) else 0.0)
                try:
                    ctx.hot_offset = 0.0
                except Exception:
                    pass
                is_first_play = False
                if duration > 0 and play_offset >= duration - 3.0:
                    play_offset = 0.0
                ctx.offset = play_offset
                print(get_str("playing", index=index + 1, total=total,
                              title=meta['title'], artist=meta['artist']))
                print_pipeline_info(meta)
                try:
                    player.start(file_path, duration=duration, offset=play_offset)
                except Exception as exc:
                    name = os.path.basename(file_path)
                    print(get_str("play_start_error", err=exc))
                    fail_streak += 1
                    ctx.fail_streak = fail_streak
                    print(get_str("play_fail", count=fail_streak,
                                  max=MAX_FAIL_STREAK, file=name))
                    if fail_streak >= MAX_FAIL_STREAK:
                        print(get_str("fuse_tripped", max=MAX_FAIL_STREAK))
                        fuse_paused = True
                        continue          # 停在失败这首，等用户指令
                    index += 1
                    continue

                action = _await_playback_action(ctx, player, file_path, duration)

                played = player.play_elapsed()
                rc = player.returncode()
                # 失败判定：只针对自然结束(eof)且瞬间退出的情况，
                # 用户按 next/last/switch/replay 一律不算失败。
                if action == 'eof':
                    if played < 1.0:
                        # 明确很短的音频(<=2s)正常播完不算失败；时长未知(0)
                        # 或秒退说明文件/解码有问题
                        failed = not (0 < duration <= 2.0)
                    else:
                        # USB 独占路径：该看的是 usbsink 的结论，不是 ffmpeg 的退出码。
                        # 实测自然放完时 ffmpeg 收尾会以 -11(SIGSEGV) 退出（解码已结束、
                        # 声音也完整），usbsink 则是干净退出(finished_ok=True)。
                        # 以前只看 rc!=0 就判失败，于是每首自然切歌都多打一条"⚠️ 播放失败"。
                        usb_ok = None
                        try:
                            if getattr(player, 'usb', None) is not None:
                                usb_ok = player.usb.finished_ok()
                        except Exception:
                            usb_ok = None
                        if usb_ok is True:
                            failed = False
                            if rc not in (0, None):
                                _dbg('eof: usbsink 干净退出，ffmpeg rc=%s 忽略不计' % rc)
                        elif usb_ok is False:
                            failed = True
                        elif rc not in (0, None):
                            failed = True       # 进程异常退出

            # ==================== 动作处理 ====================
            if action == 'quit':
                should_save_progress = True
                break

            if action == 'hotplug':
                _pos = 0.0
                try:
                    _pos = player.current_position() or 0.0
                except Exception:
                    _pos = 0.0
                print("  [USB] 检测到 USB 音频设备插入，切到独占输出（从 %.0f 秒接着放）" % _pos)
                try:
                    player.stop()
                except Exception:
                    pass
                ctx.hot_offset = _pos
                is_first_play = True
                should_save_progress = False
                continue

            if isinstance(action, tuple) and action[0] == 'switch':
                index = action[1]
                fail_streak = 0
                ctx.fail_streak = 0
                should_save_progress = False
                continue

            if isinstance(action, tuple) and action[0] == 'next':
                step = action[1]
                index = _random_index(total) if ctx.random_mode else index + step
                fail_streak = 0
                ctx.fail_streak = 0
                continue

            if isinstance(action, tuple) and action[0] == 'last':
                step = action[1]
                index = _random_index(total) if ctx.random_mode else max(0, index - step)
                fail_streak = 0
                ctx.fail_streak = 0
                continue

            if isinstance(action, tuple) and action[0] == 'pl_reordered':
                name = action[1]
                cur_pl = getattr(ctx, 'playlist_name', '默认') or '默认'
                if cur_pl == name:
                    # 改的就是正在放的歌单：把内存列表同步成新顺序
                    from utils.playlists import get_tracks
                    tracks = get_tracks(name)
                    if tracks:
                        cur_file = ctx.file_path
                        files[:] = tracks
                        total = len(files)
                        ctx.files = files
                        ctx.total = total
                        index = files.index(cur_file) if cur_file in files else 0
                        ctx.index = index
                try:
                    alive = player.is_playing()
                except Exception:
                    alive = False
                if alive:
                    skip_restart = True          # 顺序变了，歌别断
                else:
                    is_first_play = True
                    should_save_progress = False
                continue

            if isinstance(action, tuple) and action[0] == 'play_tracks':
                # 直接播放一批曲目（目前用于"播另一台设备上的歌单"：已按文件名对回本机）
                _tracks = list(action[1] or [])
                _label = action[2] if len(action) > 2 else '外部歌单'
                if not _tracks:
                    print("  这个歌单在本机没有可用曲目")
                    continue
                try:
                    if ctx.file_path:
                        save_resume(ctx.playlist_name or '', ctx.file_path,
                                    player.current_position())
                except Exception:
                    pass
                files[:] = _tracks
                total = len(files)
                ctx.files = files
                ctx.total = total
                ctx.playlist_name = _label
                index = 0
                start_offset = 0.0
                is_first_play = True
                should_save_progress = False
                fail_streak = 0
                ctx.fail_streak = 0
                print("▶ 已切到「%s」（%d 首）" % (_label, total))
                continue

            if isinstance(action, tuple) and action[0] == 'play_playlist':
                # 切列表之前，先把当前这首的位置存进"原列表"的存档
                try:
                    if ctx.file_path:
                        save_resume(ctx.playlist_name or '', ctx.file_path,
                                    player.current_position())
                except Exception:
                    pass
                from utils.playlists import get_tracks
                name = action[1]
                tracks = get_tracks(name)
                if not tracks:
                    print(get_str("pl_empty", name=name))
                    continue
                files[:] = tracks
                total = len(files)
                ctx.files = files
                ctx.total = total
                index = 0
                start_offset = 0.0
                is_first_play = True
                should_save_progress = False
                fail_streak = 0
                ctx.fail_streak = 0
                ctx.playlist_name = name
                try:
                    from utils.storage import save_playlist_context
                    save_playlist_context(name)
                except Exception:
                    pass
                print(get_str("pl_play", name=name, total=total))
                continue

            if isinstance(action, tuple) and action[0] == 'play_default':
                if not ctx.default_files:
                    print(get_str("pl_default_empty"))
                    continue
                files[:] = ctx.default_files
                total = len(files)
                ctx.files = files
                ctx.total = total
                index = 0
                start_offset = 0.0
                is_first_play = True
                should_save_progress = False
                fail_streak = 0
                ctx.fail_streak = 0
                ctx.playlist_name = '默认'
                try:
                    from utils.storage import save_playlist_context
                    save_playlist_context('')
                except Exception:
                    pass
                print(get_str("pl_play", name='默认', total=total))
                continue

            if isinstance(action, tuple) and action[0] == 'prune':
                opts = action[1] if len(action) > 1 and isinstance(action[1], dict) else {}
                cur_file = ctx.file_path
                result = _prune_media(ctx, files, folder_paths, player,
                                      video=bool(opts.get('video')),
                                      paths=opts.get('paths') or None,
                                      recursive=opts.get('recursive'))
                total = len(files)
                fail_streak = 0
                ctx.fail_streak = 0
                if result is None:
                    continue
                index = result[0]
                ctx.index = index
                if cur_file and cur_file in files and ctx.meta:
                    skip_restart = True          # 还在放就接着放，不重开
                continue

            if action == 'rescan' or (isinstance(action, tuple) and action[0] in ('rescan', 'refresh')):
                if isinstance(action, tuple):
                    opts = action[1] if len(action) > 1 and isinstance(action[1], dict) else {}
                    incremental = (action[0] == 'refresh') or bool(opts.get('incremental'))
                else:
                    opts = {}
                    incremental = False
                scan_paths = opts.get('paths') or None
                scan_recursive = opts.get('recursive')

                if incremental:
                    # 第二种扫描：保留缓存，只增删差异，不打断当前播放
                    cur_file = ctx.file_path
                    result = _incremental_rescan(ctx, files, folder_paths, player,
                                                 scan_paths, scan_recursive)
                    if result is None:
                        print("  ⚠️ 增量扫描没成功，先不退出；可以再 sys-refresh，或 quit 退出")
                        continue
                    index = result[0]
                    total = len(files)
                    ctx.index = index
                    fail_streak = 0
                    ctx.fail_streak = 0
                    if cur_file and cur_file in files and ctx.meta:
                        skip_restart = True          # 接着播，不重开
                    else:
                        is_first_play = True
                        should_save_progress = False
                    continue

                result = _rescan_media(ctx, files, folder_paths, player,
                                       scan_paths, scan_recursive)
                if result is None:
                    # 扫描失败/扫空了：以前直接 break（等于退出播放器）。
                    # 现在留在原地，让用户自己决定（再扫一次 / 换目录 / quit）
                    print("  ⚠️ 这次扫描没有结果，先不退出；可以再 sys-rescan，或 quit 退出")
                    fail_streak = 0
                    ctx.fail_streak = 0
                    continue
                index, start_offset = result
                total = len(files)
                is_first_play = True
                should_save_progress = False
                fail_streak = 0
                ctx.fail_streak = 0
                continue

            # ---- 独占中途断开：不算播放失败，换系统输出重放这首 ----
            if action == 'eof' and getattr(player, 'usb_died', None) and player.usb_died():
                _dbg('命中"独占中途断开"分支 -> 重放这首')
                try:
                    from utils import usbdac
                    print('  [USB] 独占中途断开（设备被拔或系统收回），这首改用系统输出重放')
                    usbdac.note_usb_failure('独占中途断开')
                    player.usb_abort()
                except Exception:
                    pass
                is_first_play = True
                should_save_progress = False
                continue

            # ---- 熔断计数 ----
            if failed:
                fail_streak += 1
                ctx.fail_streak = fail_streak
                name = os.path.basename(ctx.file_path or '')
                print(get_str("play_fail", count=fail_streak,
                              max=MAX_FAIL_STREAK, file=name))
                # 播放进程秒退时把它自己的报错翻出来（以前被 --really-quiet 吞掉了）
                err = ''
                try:
                    err = player.last_error(2)
                except Exception:
                    err = ''
                if err:
                    print('  ↳ 播放器报错: ' + err[:200])

                if fail_streak >= MAX_FAIL_STREAK:
                    print(get_str("fuse_tripped", max=MAX_FAIL_STREAK))
                    try:
                        from utils import usbdac
                        why = usbdac.usb_failure_reason()
                        if why or usbdac.usb_disabled_this_session():
                            print('  ⚠️ 这一轮失败和 USB 独占有关：%s' % (why or '独占启动失败'))
                            print('     独占问题不算文件损坏，输入 set-usb panic 可一键停独占')
                            print('     然后按提示恢复系统音频（多数情况拔插一次 USB 声卡就够）')
                            print('     要继续听歌：输入 set-usb off 再 replay')
                    except Exception:
                        pass
                    fuse_paused = True
                    continue          # 停在失败这首，等用户指令
            else:
                fail_streak = 0
                ctx.fail_streak = 0

            try:
                _dbg('before-advance: mode=%s file=%s' % (
                    'usb' if getattr(player, 'usb', None) is not None else 'mpv',
                    (ctx.file_path or '').split('/')[-1]))
            except Exception:
                pass

            # ---- 自动切歌 ----
            _dbg('action=%r loop=%s listloop=%s index=%s total=%s' % (
                action, getattr(ctx, 'loop_mode', None),
                getattr(ctx, 'list_loop_mode', None), index, total))
            if action == 'eof':
                if ctx.random_mode:
                    index = _random_index(total)
                elif ctx.loop_mode:
                    pass
                elif ctx.list_loop_mode:
                    index += 1
                    if index >= total:
                        index = 0
                        print(get_str("list_loop_restart"))
                else:
                    index += 1
            elif action == 'replay':
                pass
            else:
                index += 1
            try:
                _dbg('decide: action=%s -> next_index=%s' % (action, index))
            except Exception:
                pass

    finally:
        pos_to_save = player.current_position()
        player.stop()
        try:
            if getattr(ctx, 'volbridge', None) is not None:
                ctx.volbridge.stop()
        except Exception:
            pass
        _wake_lock(False)
        if should_save_progress and ctx.file_path:
            save_progress(ctx.file_path, pos_to_save)          # 兼容旧的顶层字段
            try:
                save_resume(ctx.playlist_name or '', ctx.file_path, pos_to_save)
            except Exception:
                pass
            print(get_str("quit_msg"))
        else:
            clear_progress(ctx.playlist_name or '')
        print(get_str("finished"))

# ==================== 扫描与过滤辅助函数 ====================

def _read_answer(prompt_text):
    """读取一条用户答复。

    交互线程已启动时从命令队列取，避免和 stdin 读取线程抢输入；
    未启动时退化为普通 input()。
    """
    if _input_thread is not None and _input_thread.is_alive():
        sys.stdout.write(prompt_text)
        sys.stdout.flush()
        try:
            line = _cmd_queue.get()
        except Exception:
            return ''
        if line is None:
            return ''
        return str(line).strip()
    try:
        return input(prompt_text).strip()
    except (EOFError, KeyboardInterrupt):
        return ''


def scan_and_filter_audio(folder_paths):
    """扫描并可选过滤音频，返回过滤后的列表"""
    files = scan_audio_files(folder_paths)
    if not files:
        return []

    total = len(files)
    user_input = _read_answer(get_str("filter_prompt", total=total)).lower()
    if user_input == '':
        print(get_str("filtering"))
        valid_files = []
        for idx, f in enumerate(files):
            # 修复进度条：加上 \033[K 清空整行残留字符，并缩短文件名长度避免换行
            name = os.path.basename(f)[:15]
            sys.stdout.write(f"\r\033[K检查中: [{idx+1}/{total}] {name}")
            sys.stdout.flush()
            meta = get_audio_metadata(f)
            if meta and meta.get('duration', 0) >= 15.0:
                valid_files.append(f)
        print()  # 过滤结束后换行，避免覆盖后续输出
        print(get_str("filter_done", valid=len(valid_files), filtered=total-len(valid_files)))
        return valid_files
    else:
        print(get_str("filter_cancelled"))
        return files

# ==================== 启动入口 ====================

def _usb_autostart():
    """启动时处理保存下来的 USB 独占状态。

    规则（按用户要求）：
      - 上次关闭了 -> 什么都不做
      - 开着但没插小尾巴 -> 不申请，只提示，插上后播放时会自动申请
      - 开着且插着 -> 立刻申请授权（授权过一次就不再弹窗）
    """
    try:
        from utils import usbdac
        from utils import exclusive
        print('  [USB] ' + usbdac.version_line())
        cfg = exclusive.get_config()
        if not cfg:
            # 没开独占：顺手看看有没有上次崩溃留下的独占进程占着声卡
            try:
                if usbdac.sweep_sinks():
                    print('  [安全] 清掉了上次残留的独占进程，USB 已还给系统')
            except Exception:
                pass
            return
        # 非 Termux 后端（ALSA hw: / WASAPI）：不需要弹授权，报告一句就行
        if cfg['backend'] != 'termux':
            print('  [独占] %s -> %s' % (exclusive.backend_note(),
                                        cfg.get('device') or '默认设备'))
            return
        if not usbdac.get_force():
            print('  [USB] 注意：独占已开但没开 force。Android 会一直占着声卡，')
            print('        这种状态下播放会回退系统输出（等于没独占）。')
            print('        要真独占：set-usb off 然后 set-usb on')
        ok, why = usbdac.usb_supported()
        if not ok:
            return
        ok, why = usbdac.have_tools()
        if not ok:
            # 上次开着独占、这次换了机器/清过家目录 → 缺 libusb 或缺产物：
            # 先 apt 装 + 现场编译，不行就退回系统输出，绝不阻塞播放。
            ok, why = usbdac.ensure_ready()
            if not ok:
                print('  [USB] 已开启独占，但%s' % why)
                print('  [USB] 本次运行改用系统输出（不影响播放）')
                usbdac.disable_usb_session('独占组件不可用')
                return
        # 按用户要求：启动时【不再】自动申请授权 / 自动抢设备。
        # 只报告状态，真要独占就手动敲一次 usb on（那一步会触发授权弹窗）。
        devs = usbdac.list_devices(force=True)
        if not devs:
            print('  [USB] 独占设置是开着的，但现在没检测到 USB 音频设备')
            print('        插上小尾巴后输入 usb on 手动开启（不会自动抢设备）')
            return
        print('  [USB] 独占设置是开着的，但本次不会自动抢设备（需要手动）')
        print('        要用独占：输入 usb on（会弹一次授权，点【确定】）')
        return
    except Exception as exc:
        print('  [USB] 初始化异常：%s' % exc)



# ==================== wake lock（防息屏限流） ====================
_WAKELOCK = {'on': False}


def _wake_lock(enable=True):
    """借 Termux API 的 wake lock 防止息屏后 CPU 被限流（卡顿的头号嫌疑）。"""
    import shutil
    import subprocess
    name = 'termux-wake-lock' if enable else 'termux-wake-unlock'
    if not shutil.which(name):
        return False
    if _WAKELOCK['on'] == bool(enable):
        return True
    try:
        subprocess.run([name], timeout=10,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _WAKELOCK['on'] = bool(enable)
        if enable:
            print('  [防卡顿] 已获取 wake lock（息屏/后台不再被限流）')
        return True
    except Exception:
        return False


def _wake_lock_status():
    return '已持有' if _WAKELOCK['on'] else '未持有'


def _empty_library_wait(folder_paths):
    """没有曲目时的兜底：不退出，等用户下指令。

    支持：
        rescan / rescan <目录> [-r]   重新扫描（扫到东西就直接进入播放）
        ls / help / status            照常可用（空列表会自己提示）
        quit / exit / q               退出
    返回值：扫到的曲目列表；用户退出则返回 []
    """
    try:
        start_input_worker()
    except Exception:
        pass
    while True:
        try:
            line = _cmd_queue.get()
        except Exception:
            return []
        if line is None:
            return []
        text = str(line).strip()
        if not text:
            print("  （当前没有可播放的曲目：sys-rescan 重新扫描，或 quit 退出）")
            continue
        # 空库时放宽：裸敲 rescan / refresh 也直接当 sys-rescan 处理
        _head = text.split()[0].lower() if text.split() else ''
        if _head in ('rescan', 'rs', 'refresh', 'rf', 'prune', 'pn'):
            text = 'sys-' + text
        global _EMPTY_CTX
        if _EMPTY_CTX is None:
            _EMPTY_CTX = _EmptyCtx()
            try:
                from module.playback import restore_play_mode
                restore_play_mode(_EMPTY_CTX)
            except Exception:
                pass
        try:
            action = dispatch(text, _EMPTY_CTX)
        except Exception as exc:
            print("  这条命令出错：%r" % (exc,))
            continue
        if action == 'quit':
            return []
        opts = {}
        kind = action[0] if isinstance(action, tuple) else action
        if kind in ('rescan', 'refresh'):
            if isinstance(action, tuple) and len(action) > 1 and isinstance(action[1], dict):
                opts = action[1]
            paths = opts.get('paths') or folder_paths or []
            if isinstance(paths, str):
                paths = [paths]
            print("  正在扫描：%s" % (', '.join(paths) if paths else '默认目录'))
            try:
                new = scan_and_filter_audio(paths)
            except Exception as exc:
                print("  ✘ 扫描出错：%r（不退出，可以再试一次）" % (exc,))
                continue
            if new:
                try:
                    save_scan_cache(new, paths)
                except Exception:
                    pass
                print(get_str("rescan_done", total=len(new)))
                return new
            print(get_str("no_audio"))
            print("  还是没扫到：换目录试试 rescan /sdcard/xxx，或者 quit 退出")
            continue
        if kind in ('next', 'last', 'switch', 'eof'):
            print("  （没有可播放的曲目，先 rescan）")


class _EmptyCtx(object):
    """空库模式下的 ctx：尽量让命令不崩。"""
    namespace = None
    player = None
    files = []
    default_files = []
    total = 0
    index = 0
    file_path = None
    meta = None
    paused = False
    offset = 0.0
    loop_mode = False
    list_loop_mode = False
    random_mode = False
    fail_streak = 0
    playlist_name = '默认'
    hot_offset = 0.0
    volbridge = None
    scan_roots = []


_EMPTY_CTX = None


def start_playback(folder_paths):
    try:
        from utils.storage import ensure_progress_file
        ensure_progress_file()
    except Exception:
        pass
    if isinstance(folder_paths, str):
        folder_paths = [folder_paths]

    # 0. 依赖检查（缺 ffplay/mpv/ffprobe 时给出友好提示而不是直接崩）
    ok, errors, warnings = check_environment()
    if warnings:
        print_environment_error(warnings, title=get_str("warn_env_title"), footer=False)
    if not ok:
        print_environment_error(errors)
        return

    # 1. 优先加载缓存（v2：只认本机+当前扫描根那一份）
    files, _cinfo = load_scan_cache(folder_paths)
    _reason = (_cinfo or {}).get('reason')
    if files and _reason == 'prefix':
        print("  ↻ 复用同设备其它存储根下的缓存（%d 首），稍后只补扫缺失部分"
              % len(files))
    elif files and _reason == 'legacy':
        print("  ↳ 检测到旧版缓存，已按当前设备接管（原数据仍保留在 legacy 里）")
    if files:
        # 跨平台/换设备后缓存里可能全是从别处带来的失效路径：先筛一遍
        alive = [f for f in files if os.path.exists(f)]
        if len(alive) < len(files):
            gone = len(files) - len(alive)
            if not alive or len(alive) * 5 < len(files) * 4:
                print("  ⚠️ 缓存里 %d 首路径已失效（多半是别的系统/设备留下的），重新扫描" % gone)
                files = None
            else:
                print("  ⚠️ 跳过 %d 首已不存在的文件" % gone)
                files = alive
    if files:
        print(get_str("loading_cache", total=len(files)))
    else:
        print(get_str("cache_missing"))
        files = scan_and_filter_audio(folder_paths)
        if files:
            save_scan_cache(files, folder_paths)

    if not files:
        # 不再自动退出：让用户自己决定（rescan / 换目录 / quit）
        print(get_str("no_audio"))
        print("  ↳ 不自动退出：可以 sys-rescan 重新扫描、sys-rescan <目录> 换地方，或 quit 退出")
        print("     （扫描完成前没有任何曲目，播放相关命令会提示\"没有正在播放的音频\"）")
        files = _empty_library_wait(folder_paths)
        if not files:
            return

    total = len(files)
    print(get_str("found_audio", total=total))

    # 1.9 恢复上次的歌单（用户切到别的列表后，下次启动应该接着那个列表）
    try:
        from utils.storage import load_playlist_context
        _pl = load_playlist_context()
    except Exception:
        _pl = None
    if _pl:
        from utils.playlists import get_tracks
        _tracks = get_tracks(_pl) or []
        _tracks = [t for t in _tracks if os.path.exists(t)]
        if _tracks:
            files = _tracks
            total = len(files)
            print("  ↻ 接着上次的歌单：%s（%d 首）" % (_pl, total))
        else:
            print("  ⚠️ 上次的歌单 %s 打不开或已空，改用默认列表" % _pl)
            try:
                from utils.storage import save_playlist_context
                save_playlist_context('')
            except Exception:
                pass

    # 1.95 清理 progress.json 里已经搬到 dac_profiles.json 的设备设置
    try:
        from utils import dacprofiles as _dp
        from utils.storage import prune_settings
        prune_settings(_dp.DEVICE_SCOPED)
    except Exception:
        pass

    # 2. 读取上次播放进度（按列表分别取）
    _pl_key = _pl or ''
    last_file, last_pos = load_resume(_pl_key)
    if not last_file:
        last_file, last_pos = load_progress()
    resume_index = 0
    resume_offset = 0.0
    if last_file and last_file in files:
        resume_index = files.index(last_file)
        resume_offset = last_pos
        print(get_str("resume_play", time=format_time(last_pos)))

    # 3. 环境配置
    is_termux = 'com.termux' in os.environ.get('PREFIX', '')
    env = os.environ.copy()
    if is_termux:
        env['SDL_AUDIODRIVER'] = 'opensl'

    # 3.54 播放期间持有 wake lock：Android 会在息屏/后台时给普通 App 限流，
    #      Termux 拿不到音频焦点和前台服务优先级，很容易被降频导致 mpv 断流。
    _wake_lock(True)

    # 3.55 输出通道说明（系统默认 / AAudio-AudioTrack / USB 独占，三者互斥）
    try:
        from utils import route as _route
        _d = _route.describe()
        print("  [输出] %s（配置=%s%s）"
              % (_route.LABELS[_d['effective']], _d['want'],
                 '，' + _d['why'] if _d['why'] else ''))
        if _d['effective'] != _d['want']:
            _tip = ('先 usb on 授权一次' if _d['want'] == _route.ROUTE_USB
                    else 'audio ' + _d['want'])
            print("         想用 %s：%s" % (_route.LABELS[_d['want']], _tip))
    except Exception:
        pass

    # 3.5 USB 独占（实验性）：上次开着且这次插着 -> 自动申请授权；没插就不打扰
    _usb_autostart()

    set_prompt(None)
    print(get_str("hint"))
    print("  [日志] 遇到异常或想反馈问题：log start 开始采集 → 复现问题 → "
          "log stop → report 生成诊断包（可直接贴 issue）")
    # 3.9 日志归档：超过 N 天的日志整理成每日摘要（每天最多跑一次）
    try:
        from utils import logarch
        _ok, _note, _det = logarch.archive_once()
        if _ok and _det:
            print("  [日志] %s（较早的内容已整理成 logs/archive/ 摘要）" % _note)
    except Exception:
        pass

    start_input_worker()

    # 4. 正式启动核心引擎
    try:
        run_playback(files, env, start_index=resume_index, start_offset=resume_offset,
                     folder_paths=folder_paths)
    finally:
        # 离开播放循环就把提示符系统拆掉：
        # 在 REPL 里 import run 跑一次的情况下，不拆会一直抢 stdin、往 >>> 后面糊 ♬ >
        uninstall_ui()
        try:
            from utils import diag
            diag.flush_breakers()    # 压着的计数先落盘（一行"累计 N 次"）
            diag.uninstall_hooks()   # 顺带卸钩子，别把 REPL 的异常写进项目日志
        except Exception:
            pass