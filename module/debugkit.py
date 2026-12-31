# -*- coding: utf-8 -*-
"""【调试】分类里的指令（group='debug'）

这个分类在 help 里看不见，进去要先过解锁门（utils/debugmode.py）。
现在的规矩：
  · 有一枚【分类总开关】，默认关；关着的时候这个分类里的设置一律不生效
  · 开关和调试值都只存在内存里 —— 只在本次运行有效，退出即失效
  · 具体调试项还没想好，先占位：master（总开关）/ state（看状态）/ lock（重新上锁）
    以后加新项：@command(..., group='debug') + 读 debugmode.STATE['values'] 即可
"""

from core.registry import command


def _need_master(what):
    """总开关没开时的统一提示。返回 True = 可以直接往下走。"""
    from utils import debugmode
    if debugmode.master_on():
        return True
    print("  [ 提示 ] 调试分类的总开关是关着的，「%s」不会生效" % what)
    print("     先敲 master on（本分类总开关；只在本次运行有效）")
    return False


@command('master',
         'master on|off   调试分类【总开关】：默认关；全局保存（重启仍生效），开了本类设置才生效',
         aliases=('debugsw',), group='debug')
def cmd_debug_master(ctx, args):
    from utils import debugmode
    sub = (args[0].strip().lower() if args else '')
    if sub in ('on', '开', 'true', '1'):
        debugmode.set_master(True)
        print("[ 提示 ] 调试分类总开关：开（全局保存，重启后仍是开）")
        print("  注意：调试项可能改变播放/输出行为，出问题请 debug-master off 关闭调试")
        return None
    if sub in ('off', '关', 'false', '0'):
        debugmode.set_master(False)
        print("[ 提示 ] 调试分类总开关：关（全局保存；本次调试值已清空）")
        return None
    print("  调试分类总开关：%s" % ('开' if debugmode.master_on() else '关'))
    print("  用法：master on | master off")
    print("  说明：只有开了总开关，本分类里的设置才生效；总开关全局保存，调试值只存本次运行")
    return None


@command('state', 'state           看调试分类的当前状态（解锁 / 总开关 / 平台 / 调试值）',
         aliases=('dbg',), group='debug')
def cmd_debug_state(ctx, args):
    from utils import debugmode
    print()
    print("  [ 提示 ] 调试分类状态")
    print("     %s" % debugmode.status_line())
    print("     本机平台 : %s（解锁时请输入本平台名）"
          % debugmode.platform_name())
    print("     解锁写法 : cd 调试 → enable <本机平台> debug yes")
    print("     解锁后本次运行开启（解锁满 %d 次后重启不再自动关闭）；"
          "总开关=全局保存" % 3)
    print("     本类指令 : master / state / lock（更多调试项待定）")
    print()
    return None


@command('lock', 'lock            重新上锁并退出调试分类（总开关锁定但不会关闭master开关',
         aliases=('relock',), group='debug')
def cmd_debug_lock(ctx, args):
    from utils import debugmode
    try:
        from core.engine import _sync_prompt
    except Exception:
        _sync_prompt = None
    debugmode.lock()
    try:
        ctx.path = [p for p in (getattr(ctx, 'path', None) or []) if p != 'debug']
        if _sync_prompt is not None:
            _sync_prompt(ctx)
    except Exception:
        pass
    print("[ 提示 ] 调试分类已重新上锁。")
    return None


# ==================== 调试工具：CPU 快照 / 外部命令 ====================
# 这两条【不需要 master 总开关】也能用：它们只读/只跑外部命令，不改播放行为。
import os
import time

from core.registry import command as _cmd


def _read(path, default='-'):
    try:
        with open(path, 'r', encoding='utf-8', errors='ignore') as f:
            return f.read().strip()
    except Exception:
        return default


def _proc_cpu_ticks():
    """本进程累计 CPU 时间（用户+系统，单位 1/CLK_TCK 秒）。读不到返回 None。"""
    try:
        st = _read('/proc/self/stat', '')
        rp = st.rindex(')')
        fields = st[rp + 2:].split()
        utime, stime = int(fields[11]), int(fields[12])
        return utime + stime
    except Exception:
        return None


def _proc_status_kv():
    out = {}
    try:
        for ln in _read('/proc/self/status', '').splitlines():
            if ':' in ln:
                k, _, v = ln.partition(':')
                out[k.strip()] = v.strip()
    except Exception:
        pass
    return out


def _dir_size(path):
    total = 0
    try:
        for root, _d, files in os.walk(path):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root, fn))
                except Exception:
                    pass
    except Exception:
        return None
    return total


def _human(n):
    if n is None:
        return '-'
    try:
        n = float(n)
    except Exception:
        return '-'
    for unit in ('B', 'K', 'M', 'G'):
        if n < 1024 or unit == 'G':
            return '%.1f%s' % (n, unit) if unit != 'B' else '%d%s' % (int(n), unit)
        n /= 1024.0
    return '-'


@_cmd('cpu_use',
      'cpu_use -t <秒> : 采样几秒，输出 CPU%/内存/线程/状态快照 + 几个目录占用（不需 master）',
      aliases=(), group='debug')
def cmd_flash_cpu(ctx, args):
    """采集 n 秒后的 CPU/内存快照。任何一项读不到都显示 -，绝不影响播放。"""
    sec = 3.0
    keys = ('-t', '--time', '-秒')
    for i, a in enumerate(args):
        if a.lower() in keys and i + 1 < len(args):
            try:
                sec = float(args[i + 1])
            except ValueError:
                print('  [ 提示 ] -t 后面要跟秒数，例如 cpu_use -t 5')
                return None
    if sec <= 0 or sec > 120:
        print('  [ 提示 ] 采样时间要在 0~120 秒之间')
        return None

    t0 = time.time()
    c0 = _proc_cpu_ticks()
    rss0 = _proc_status_kv().get('VmRSS', '-')
    time.sleep(sec)
    wall = max(0.001, time.time() - t0)
    c1 = _proc_cpu_ticks()
    kv = _proc_status_kv()

    cpu = '-'
    if c0 is not None and c1 is not None:
        try:
            ticks = float(os.sysconf('SC_CLK_TCK'))
            cpu = '%.1f%%' % (((c1 - c0) / ticks) / wall * 100.0)
        except Exception:
            cpu = '-'

    print()
    print('=' * 58)
    print('[ 信息 ] 播放器进程快照（采样 %.1f 秒）' % wall)
    print('=' * 58)
    print('  CPU 占用   : %s（瞬时，多线程可超 100%%）' % cpu)
    print('  内存 RSS   : %s（采样前 %s）' % (kv.get('VmRSS', '-'), rss0))
    print('  内存 PSS   : %s' % (_read('/proc/self/smaps_rollup', '') or '').split('Pss:')[1].split('\n')[0].strip()
          if 'Pss:' in _read('/proc/self/smaps_rollup', '') else '-')
    print('  进程状态   : %s' % kv.get('State', '-'))
    print('  线程数     : %s' % kv.get('Threads', '-'))
    print('  PID        : %d' % os.getpid())
    print('-' * 58)
    try:
        from utils import paths as _paths
        for label, pth in (('user_data/', _paths.USER_DIR),
                           ('logs/', _paths.log()),
                           ('bin/', _paths.root('bin'))):
            print('  %-10s : %s' % (label, _human(_dir_size(pth))))
    except Exception:
        print('  目录占用   : -')
    print('=' * 58)
    print()
    return None


@_cmd('run', 'run "<指令>"    : 在播放器外面的启动环境跑一条命令（Termux/Linux/Cmd，不需 master）',
      aliases=(), group='debug')
def cmd_run(ctx, args):
    """在外部环境执行一条命令（当前 shell 环境），打印输出与返回码。"""
    import subprocess
    line = ' '.join(str(a) for a in args).strip()
    if not line:
        print('  用法：run "ls -l /sdcard"    （整条命令用引号包起来）')
        return None
    print('  ▶ %s' % line)
    t0 = time.time()
    try:
        r = subprocess.run(line, shell=True, capture_output=True, text=True,
                           timeout=120)
        out = (r.stdout or '').rstrip()
        err = (r.stderr or '').rstrip()
    except subprocess.TimeoutExpired:
        print('  [ 错误 ] 超过 120 秒未返回，已放弃')
        return None
    except Exception as exc:
        print('  [ 提示 ] 起不来：%r' % exc)
        return None
    if out:
        print(out)
    if err:
        print('[stderr] ' + err)
    print('  [ 提示 ] 返回码 %s，用时 %.2fs' % (r.returncode, time.time() - t0))
    return None
