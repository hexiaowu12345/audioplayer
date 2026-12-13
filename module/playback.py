import os
import re as _re
from core.registry import command
from utils.formatter import format_time
from strings import get_str

# 新增：解析 -n 参数（支持 -n3 或 -n 3 两种写法）
def _parse_n_arg(args):
    if not args:
        return None
    token = args[0]
    if token.startswith('-n'):
        num_str = token[2:]
        if not num_str and len(args) > 1:
            num_str = args[1]
        if not _re.fullmatch(r'[0-9]+', num_str or ''):
            return None
        try:
            return int(num_str)
        except ValueError:
            return None
    return None

@command('next', 'next / n        : 切换到下一首 (next -nN 跳 N 首)', aliases=('n',))
def cmd_next(ctx, args):
    step = 1
    n_val = _parse_n_arg(args)
    if n_val is not None:
        step = max(1, n_val)
    return ('next', step)

@command('last', 'last / l        : 切换到上一首 (last -nN 退 N 首)', aliases=('l', 'prev', 'p'))
def cmd_last(ctx, args):
    step = 1
    n_val = _parse_n_arg(args)
    if n_val is not None:
        step = max(1, n_val)
    return ('last', step)

@command('replay', 'replay / r      : 重新播放当前这首', aliases=('r',))
def cmd_replay(ctx, args):
    return 'replay'

@command('', '(直接按回车)     : 暂停 / 继续')
def cmd_empty(ctx, args):
    player = ctx.player
    if player is None or not player.is_playing():
        print(get_str("pause_none"))
        return None

    if player.is_paused():
        if player.resume():
            ctx.paused = False
            ctx.offset = player.current_position()
            print(get_str("resumed", pos=format_time(ctx.offset)))
        else:
            print(get_str("resume_fail"))
    else:
        if player.pause():
            ctx.paused = True
            ctx.offset = player.current_position()
            print(get_str("paused", pos=format_time(ctx.offset)))
        else:
            print(get_str("pause_fail"))
    return None

def _parse_seconds(args):
    if not args: return None
    token = args[0].strip()
    # 明确拒绝 -n 格式，防止冲突
    if token.startswith('-n'):
        return None
    while token and token[0] in '><':
        token = token[1:]
    if not _re.fullmatch(r'[+-]?[0-9]+(\.[0-9]+)?', token or ''):
        return None
    try:
        return float(token)
    except ValueError:
        return None

@command('forward', 'forward 30 / +30 : 进度 ±N 秒（+30 / -15）', aliases=('ff', 'seek'))
def cmd_forward(ctx, args):
    seconds = _parse_seconds(args)
    if seconds is None:
        print(get_str("usage_forward"))
        return None
    return ('seek', seconds)

@command('switch', 'switch -nN / s -nN : 切换到第 N 首 (如: switch -n3)', aliases=('s',))
def cmd_switch(ctx, args):
    if not args:
        print(get_str("switch_invalid", total=ctx.total))
        return None

    token = args[0]
    # 强制要求 -n 前缀，与 next/last 风格统一
    if not token.startswith('-n'):
        print(get_str("switch_need_n"))
        return None

    num_str = token[2:] or (args[1] if len(args) > 1 else '')
    try:
        target_num = int(num_str)
        if 1 <= target_num <= ctx.total:
            print(get_str("switch_success", num=target_num))
            return ('switch', target_num - 1)  # 转换为从0开始的索引
        else:
            print(get_str("switch_invalid", total=ctx.total))
    except ValueError:
        print(get_str("switch_invalid", total=ctx.total))

    return None

@command('loop', 'loop (lp)       : 切换单曲循环', aliases=('lp',), group='play')
def cmd_loop(ctx, args):
    ctx.loop_mode = not ctx.loop_mode
    _save_play_mode('单曲' if ctx.loop_mode else '顺序')
    if ctx.loop_mode:
        # 四个模式互斥：开单曲就关掉列表循环和随机
        ctx.list_loop_mode = False
        ctx.random_mode = False
    print(get_str("loop_on") if ctx.loop_mode else get_str("loop_off"))
    return None

@command('listloop', 'listloop (lc)   : 切换列表循环（播完最后一首回到第一首）', aliases=('lc', 'cycle'), group='play')
def cmd_list_loop(ctx, args):
    ctx.list_loop_mode = not ctx.list_loop_mode
    _save_play_mode('列表' if ctx.list_loop_mode else '顺序')
    if ctx.list_loop_mode:
        ctx.loop_mode = False
        ctx.random_mode = False      # 互斥：列表循环也要关掉随机
    print(get_str("list_loop_on") if ctx.list_loop_mode else get_str("list_loop_off"))
    return None

def _live_out_line(ctx):
    """当前会话的真实输出（独占在跑就回 USB 直连那行，否则 None）。"""
    try:
        usb = getattr(ctx.player, 'usb', None)
        if usb is None:
            return None
        info = usb.info() or {}
        if not info.get('rate'):
            return None
        from core.scanner import _khz
        return ('USB 直连（独占）%s / %d bit%s'
                % (_khz(info['rate']), int(info['bits']),
                   ('，alt %s' % info.get('alt')) if info.get('alt') else ''))
    except Exception:
        return None


@command('info', 'info / i        : 显示当前歌曲详细信息（标签/编码/大小/封面）', aliases=('i',))
def cmd_info(ctx, args):
    from core.scanner import print_detail_info
    if not ctx.meta:
        print(get_str("no_current_song"))
        return None
    # 以前这里无脑打印 mpv 那句"系统默认（mpv 自动选 AO）"，
    # 独占正在跑的时候也是这句 —— 现在优先用会话里真实的 rate/bit/alt。
    print_detail_info(ctx.meta, ctx.index + 1, ctx.total, live_out=_live_out_line(ctx))
    return None

@command('status', 'status / st     : 查看当前播放状态', aliases=('st',))
def cmd_status(ctx, args):
    from core.engine import MAX_FAIL_STREAK
    loop = get_str("on") if ctx.loop_mode else get_str("off")
    listloop = get_str("on") if ctx.list_loop_mode else get_str("off")
    rnd = get_str("on") if ctx.random_mode else get_str("off")
    print()
    print("=" * 55)
    print(get_str("status_title"))
    print("=" * 55)
    print(get_str("status_playlist", name=getattr(ctx, 'playlist_name', '默认')))
    if ctx.total:
        name = os.path.basename(ctx.file_path) if ctx.file_path else "-"
        print(get_str("status_track", index=ctx.index + 1, total=ctx.total, file=name))
    _mode, _mdesc = current_play_mode(ctx)
    print("  模式   : %s（%s）" % (_mode, _mdesc))
    print(get_str("status_modes", loop=loop, listloop=listloop, random=rnd))
    _live = _live_out_line(ctx)
    if _live:
        print(f"  输出   : {_live}")
    else:
        # 没在独占：按"输出通道"口径说清楚
        printed = False
        try:
            from utils import route as _route
            _d = _route.describe()
            print("  输出   : %s%s" % (_route.LABELS[_d['effective']],
                                      ('（' + _d['why'] + '）') if _d['why'] else ''))
            printed = True
        except Exception:
            printed = False
        if not printed:
            try:
                from utils.usbdac import summary_line as _out_line
                print(f"  输出   : {_out_line()}")
            except Exception:
                pass
    if ctx.fail_streak:
        print(get_str("status_fail", count=ctx.fail_streak, max=MAX_FAIL_STREAK))
    print("=" * 55)
    print()
    return None

# 播放模式：顺序 / 单曲 / 列表 / 随机 —— 四个状态互斥，用一条命令轮转。
# 通知那边只有一个"模式"按钮，一轮走完，也不会出现"单曲+随机同时亮"。
PLAY_MODES = ('顺序', '单曲', '列表', '随机')


def current_play_mode(ctx):
    """(短名, 说明)。随机优先级最高，其次单曲，其次列表。"""
    if getattr(ctx, 'random_mode', False):
        return '随机', '随机播放（顺序打乱）'
    if getattr(ctx, 'loop_mode', False):
        return '单曲', '单曲循环'
    if getattr(ctx, 'list_loop_mode', False):
        return '列表', '列表循环'
    return '顺序', '顺序播放（播完停）'


MODE_SETTING = 'play_mode'


def _save_play_mode(name):
    """把当前播放模式写进设置，下次启动照旧（以前每次都回到"顺序"）。"""
    try:
        from utils.storage import save_settings
        save_settings({MODE_SETTING: name})
    except Exception:
        pass


def restore_play_mode(ctx):
    """启动时恢复上次的播放模式，返回模式名（没有记录返回 None）。"""
    try:
        from utils.storage import load_settings
        v = load_settings().get(MODE_SETTING)
        if v in PLAY_MODES:
            ctx.random_mode = (v == '随机')
            ctx.loop_mode = (v == '单曲')
            ctx.list_loop_mode = (v == '列表')
            return v
    except Exception:
        pass
    return None


def _set_play_mode(ctx, name):
    """四个模式互斥：设一个，其余清掉，并记进设置。"""
    ctx.random_mode = (name == '随机')
    ctx.loop_mode = (name == '单曲')
    ctx.list_loop_mode = (name == '列表')
    _save_play_mode(name)
    return name


@command('mode', 'mode (pm)       : 播放模式轮转：顺序 → 单曲 → 列表 → 随机',
         aliases=('pm',), group='play')
def cmd_mode(ctx, args):
    cur, _desc = current_play_mode(ctx)
    want = (args[0].strip() if args else '')
    if want:
        table = {'顺序': '顺序', '0': '顺序', 'off': '顺序',
                 '单曲': '单曲', 'loop': '单曲', '1': '单曲',
                 '列表': '列表', 'list': '列表', 'listloop': '列表', '2': '列表',
                 '随机': '随机', 'random': '随机', 'shuffle': '随机', '3': '随机'}
        tgt = table.get(want.lower()) or table.get(want)
        if not tgt:
            print("\u2718 只会 顺序 / 单曲 / 列表 / 随机（或 0 1 2 3）")
            return None
        _set_play_mode(ctx, tgt)
        print("\U0001F39A 播放模式 \u2192 %s" % tgt)
        return None
    nxt = PLAY_MODES[(PLAY_MODES.index(cur) + 1) % len(PLAY_MODES)]
    _set_play_mode(ctx, nxt)
    print("\U0001F39A 播放模式 \u2192 %s（顺序 \u2192 单曲 \u2192 列表 \u2192 随机 轮转）" % nxt)
    return None


@command('random', 'random (rnd)    : 切换随机播放', aliases=('rnd',), group='play')
def cmd_random(ctx, args):
    ctx.random_mode = not ctx.random_mode
    _save_play_mode('随机' if ctx.random_mode else '顺序')
    if ctx.random_mode:
        ctx.loop_mode = False          # 四个模式互斥，随机优先
        ctx.list_loop_mode = False
    print(get_str("random_on") if ctx.random_mode else get_str("random_off"))
    return None
