import os
from core.registry import command
from strings import get_str

@command('ls', 'ls [N] / ls -all : 查看播放列表 (ls -all 查看全部)', aliases=('list', 'll'))
def cmd_ls(ctx, args):
    files = ctx.files
    if not files:
        print(get_str("empty_playlist"))
        return None

    total = len(files)
    cur = ctx.index

    # =============== 新增：处理 -all 参数 ===============
    if args and args[0] in ('-all', '--all', '-a'):
        lo = 0
        hi = total
    else:
        # 原来的逻辑：默认展示当前附近几首
        if args:
            try:
                radius = max(0, int(args[0]))
            except ValueError:
                radius = 5
        else:
            radius = 5 if total > 40 else total

        lo = max(0, cur - radius)
        hi = min(total, cur + radius + 1)

        # ===================================================

    print()
    print("=" * 55)
    print(get_str("playlist_title") + f"  [{cur + 1}/{total}]")
    print("=" * 55)
    if lo > 0:
        print(get_str("playlist_prev", count=lo))
    for i in range(lo, hi):
        marker = NOW_MARK if i == cur else BLANK_MARK
        name = os.path.basename(files[i])
        print(f" {marker}[{i + 1:>3}] {name}")
    if hi < total:
        print(get_str("playlist_next", count=total - hi))
    print("=" * 55)
    print()
    return None

# ================= 新增：自定义歌单 =================
import re as _re
from utils import playlists as _pl

# 列表里"当前这首"的记号。用 ▶ 而不是 ♬：♬ 留给提示符（♬ > ）用，
# 长列表滚屏时两种 ♬ 撞在一起，分不清哪行是正在播放的。
NOW_MARK = '▶ '
BLANK_MARK = '  '


def _parse_indexes(args):
    """解析 -n1,3-5 形式的序号表达式，返回 1-based 列表；无参数返回 None。"""
    if not args:
        return None
    token = args[0]
    if token.startswith('-n'):
        token = token[2:] or (args[1] if len(args) > 1 else '')
    token = token.replace('，', ',').replace(' ', '')
    if not token:
        return None
    result = []
    for part in token.split(','):
        if not part:
            continue
        m = _re.fullmatch(r'(\d+)-(\d+)', part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            result.extend(range(a, b + 1))
        elif part.isdigit():
            result.append(int(part))
    return result or None


def _count_arg(args, default=1):
    """读取 up2 / down 3 这类步长参数。"""
    if not args:
        return default
    try:
        return max(1, int(args[0]))
    except (TypeError, ValueError):
        return default


def _show_tracks(name, show_all=False, current_file=None):
    tracks = _pl.get_tracks(name)
    total = len(tracks)
    if total == 0:
        print(get_str("pl_no_tracks", name=name))
        return
    lo, hi = 0, total
    if not show_all and total > 40:
        lo, hi = 0, 25
    print()
    print("=" * 55)
    print(get_str("pl_tracks_title", name=name, total=total))
    print("=" * 55)
    for i in range(lo, hi):
        marker = NOW_MARK if (current_file and tracks[i] == current_file) else BLANK_MARK
        print(f" {marker}[{i + 1:>3}] {os.path.basename(tracks[i])}")
    if hi < total:
        print(get_str("pl_more", count=total - hi))
    print("=" * 55)
    print()


@command('pl', 'pl [歌单名]     : 歌单：pl 名字 切换 / pl help 看用法', aliases=('pls',), group='pl')
def _pos_of(tok):
    """把 3 / -n3 / #3 解析成 int；不是位置写法返回 None。

    带 # 的是"强制按位置"，用来跟"歌单正好叫 3"这种情况区分开。
    """
    t = str(tok or '').strip()
    if t.startswith('#'):
        t = t[1:]
    elif t.startswith('-n'):
        t = t[2:]
    return int(t) if t.isdigit() else None


def _pos_only(tok):
    """单个位置编号：3 / -n3 / #3（不接受 3-5、3,5 这种批量写法）。"""
    return _pos_of(tok) is not None


def _forced_pos(tok):
    """是不是 #3 这种强制位置的写法。"""
    return str(tok or '').strip().startswith('#')


def _intra_move_args(args):
    """识别"在当前歌单里挪位置"的写法。

        pl add 5           → 当前这首 → 第 5 位          （2 段式）
        pl 3 add 5         → 第 3 首  → 第 5 位          （3 段式）

    返回 ('ok', src, dst, hint) / ('ambig', 词) / None。

    歧义（用户可能建一个叫 1 或 -n1 的歌单）怎么处理：
      · #3 一律当位置（强制）
      · 2 段式 pl add 5：如果正好有歌单叫 5 → 按"加到歌单 5"（老语法，最不误伤），
        返回 ('ambig', '5')，调用方提示"想按位置挪请写 #5"
      · 3 段式 pl 5 add 2：老语法要 4 段（源 位置 add 目标），3 段没有别的解释，
        所以一律按"挪位置"，只在 hint 里提醒一句
    """
    toks = [str(a).lower() for a in args]
    idx = None
    for i, t in enumerate(toks):
        if t in ('add', 'a'):
            idx = i
            break
    if idx is None:
        return None
    before, after = args[:idx], args[idx + 1:]
    if len(after) != 1 or not _pos_only(after[0]):
        return None
    if len(before) > 1:
        return None
    if before and not _pos_only(before[0]):
        return None          # 前面是歌单名 → 老语法（pl 源歌单 3 add 目标）

    src = _pos_of(before[0]) if before else None
    dst = _pos_of(after[0])

    def _name_clash(tok):
        return (not _forced_pos(tok)) and bool(_pl.find_existing(str(tok)))

    if not before:
        if _name_clash(after[0]):
            return ('ambig', str(after[0]))
        return ('ok', None, dst, None)

    hint = None
    for tok in (before[0], after[0]):
        if _name_clash(tok):
            hint = str(tok)
            break
    return ('ok', src, dst, hint)


def _do_intra_move(ctx, src, dst):
    """在当前歌单内部把某首挪到另一位置（不是复制到别的歌单）。"""
    name = getattr(ctx, 'playlist_name', '默认') or '默认'
    if name in ('默认', 'default'):
        print(get_str("pl_default_locked"))
        return None
    tracks = _pl.get_tracks(name)
    total = len(tracks)
    if total == 0:
        print(get_str("pl_no_tracks", name=name))
        return None
    if src is None:
        if not getattr(ctx, 'file_path', None):
            print(get_str("pl_nothing_playing"))
            return None
        cur = getattr(ctx, 'index', 0)
        src = int(cur) + 1
        if not (1 <= src <= total):
            print(get_str("pl_bad_index"))
            return None
    if not (1 <= src <= total):
        print(get_str("pl_mv_fail", name=name, index=src))
        return None
    new_pos, item = _pl.move_track(name, src, target=dst)
    if new_pos is None:
        print(get_str("pl_mv_fail", name=name, index=src))
        return None
    if new_pos == src:
        print(get_str("pl_move_same", index=src))
        return ('pl_reordered', name)      # 顺序没变也同步一次内存列表，无副作用
    print(get_str("pl_move_done", name=name, old=src, new=new_pos,
                  file=os.path.basename(item)))
    return ('pl_reordered', name)


def _looks_pos(tok):
    """这个 token 是不是位置记号（3 / 3,5 / 3-5 / -n3）。"""
    t = str(tok or '').strip()
    if not t or t.startswith('@'):
        return False
    if t.startswith('-n'):
        t = t[2:]
    if not t:
        return False
    return all(c.isdigit() or c in ',-~' for c in t)


def _parse_at(tokens):
    """从参数里摘出 @N（插入到目标歌单第 N 位）。"""
    at = None
    left = []
    for t in tokens:
        if t.startswith('@'):
            raw = t[1:].lstrip('n')
            try:
                at = max(1, int(raw))
            except ValueError:
                pass
        else:
            left.append(t)
    return left, at


def _source_tracks(ctx, name):
    """取源歌单的曲目；name 为空表示默认歌单。"""
    if name:
        return _pl.get_tracks(name)
    return list(getattr(ctx, 'default_files', None) or [])


def _do_add(ctx, target, src_pl, idx_tokens, at=None):
    """真正的添加动作，新增语法和旧语法都走这里。"""
    if not _pl.exists(target):
        print(get_str("pl_not_found", name=target))
        return None
    if idx_tokens:
        idxs = _parse_indexes(idx_tokens)
        if not idxs:
            print(get_str("pl_bad_index"))
            return None
        src = _source_tracks(ctx, src_pl)
        if not src:
            print("  ✘ 源歌单%s是空的或不存在" % ('「%s」' % src_pl if src_pl else '（默认）'))
            return None
        paths = []
        for i in idxs:
            if 1 <= i <= len(src):
                paths.append(src[i - 1])
        if not paths:
            print(get_str("pl_bad_index"))
            return None
    else:
        if src_pl:
            print("  ✘ 指定了源歌单就要给位置，例如：pl add %s %s 3" % (target, src_pl))
            return None
        if not ctx.file_path:
            print(get_str("pl_nothing_playing"))
            return None
        paths = [ctx.file_path]

    added = _pl.add_tracks(target, paths, at=at)
    where = '第 %d 位' % at if at else '末尾'
    print(get_str("pl_added", count=added, name=target) + '（%s）' % where)
    return None


def cmd_playlist(ctx, args):
    if not args:
        data = _pl.load_all()
        current = getattr(ctx, 'playlist_name', '默认') or '默认'
        default_files = getattr(ctx, 'default_files', None) or ctx.files or []
        print()
        print("=" * 55)
        print(get_str("pl_list_title"))
        print("=" * 55)
        mark = "▶" if current == '默认' else " "
        print(f" {mark} 默认 (内置)  ({len(default_files)} 首)")
        for name in _pl.names():
            mark = "▶" if current == name else " "
            print(f" {mark} {name}  ({len(data[name].get('tracks', []))} 首)")
        print("=" * 55)
        print(get_str("pl_help_hint"))
        print()
        return None

    # 形式：pl add <位置> / pl <位置> add <位置> → 当前歌单内挪位置
    _mv = _intra_move_args(args)
    if _mv:
        if _mv[0] == 'ok':
            if _mv[3]:
                print(get_str("pl_pos_hint", tok=_mv[3]))
            return _do_intra_move(ctx, _mv[1], _mv[2])
        # 2 段式正好撞上同名歌单：这次按歌单处理，并提示怎么按位置写
        print(get_str("pl_pos_ambig", tok=_mv[1]))

    # 形式：pl <源歌单> <位置...> add <目标歌单> [@目标位置]
    if len(args) >= 4 and args[-2].lower() in ('add', 'a') and _looks_pos(args[1]):
        src_name = ' '.join(args[:1])
        pos_tokens = args[1:-2]
        target = args[-1]
        if not _pl.exists(src_name):
            print(get_str("pl_not_found", name=src_name))
            return None
        pos_tokens, at = _parse_at(pos_tokens)
        return _do_add(ctx, target, src_name, pos_tokens, at)

    sub = args[0].lower()
    rest = args[1:]

    known = {'help', 'h', '?', 'show', 'new', 'create', 'del', 'delete',
             'rmlist', 'rename', 'add', 'a', 'rm', 'remove', 'play', 'load',
             'mv', 'move'}
    if sub not in known:
        # pl <歌单名> 直接切换
        if sub in ('默认', 'default'):
            print(get_str("pl_switch_default"))
            return ('play_default', None)
        want = ' '.join(args).strip()
        real = _pl.find_existing(want)
        if real:
            print(get_str("pl_switch", name=real))
            return ('play_playlist', real)
        hint = _pl.similar(want)
        if hint:
            print(get_str("pl_not_found_hint", name=want, hint=hint))
        else:
            print(get_str("pl_not_found", name=want))
        return None

    if sub in ('help', 'h', '?'):
        print("""
=================== 自定义歌单 ===================
  pls                      列出所有歌单
  pl show <名字> [all]     查看歌单内容
  pl new <名字>            新建歌单
  pl del <名字>            删除歌单
  pl rename <旧> <新>      重命名歌单
  pl add <目标>                      把当前这首加到目标末尾
  pl add <目标> -n1,3-5              从【默认歌单】取第 1、3~5 首加进去
  pl add <目标> <源歌单> -n3 5       从指定歌单取（位置可写多个）
  pl add <目标> <源歌单> -n3 @2      插到目标歌单第 2 位（@N 指定目标位置）
  pl <源歌单> 3 add <目标> [@2]      另一种写法：把源歌单第 3 首加到目标
  pl add <目标位置>        当前这首在自己歌单里挪到第 N 位（不是复制到别的歌单）
  pl <位置> add <目标位置> 把第 X 首挪到第 N 位（都在当前歌单内）
      · 位置写 #3 就是强制按"位置"算；写 3 时如果正好有个歌单叫 3，
        会优先当成歌单（老语法），并提示你用 #3
      · 默认歌单（扫描器生成的）不允许重命名、也不允许挪位置
  pl rm <名字> -n1,3       从歌单移除曲目（只是移出歌单，不删文件）
  pl mv <名字> -n5 1       把歌单第 5 首移到第 1 位（负数从末尾数，-1=最后一首）
  pl mv <名字> -n5 up|down 上移 / 下移，默认 1 位，可跟次数（up3）
  pl mv <名字> -n5 top|bottom  直接置顶 / 放到末尾
  pl <名字>                切换到该歌单（等同 pl play <名字>）
  pl 默认                  切回内置的默认歌单
  pl play <名字>           用这个歌单作为当前播放列表

  名字里可以有空格：
    pl new phigros chapter9        直接写，空格会自动并入名字
    pl new phigros\\ chapter9      或用反斜杠转义空格（更明确）
    pl new "phigros chapter9"      或用引号
    \\                            反斜杠本身写两个
    名字里要包含引号：用 \" 或 \' 转义，例如
      pl new He said \"hi\"        -> 名字 He said "hi"
    不加转义的 " 会被当成"包围名字的引号"，只起分组作用、不进名字
==================================================
""")
        return None

    if sub == 'show':
        if not rest:
            print(get_str("pl_need_name"))
            return None
        flags = [t for t in rest if t in ('all', '-all', '-a')]
        name = ' '.join([t for t in rest if t not in ('all', '-all', '-a')])
        if not _pl.exists(name):
            print(get_str("pl_not_found", name=name))
            return None
        _show_tracks(name, show_all=bool(flags),
                     current_file=ctx.file_path)
        return None

    if sub in ('new', 'create'):
        if not rest:
            print(get_str("pl_need_name"))
            return None
        name = ' '.join(rest)          # phigros chapter9 这种带空格的名字直接支持
        if _pl.clean_name(name).casefold() in {r.casefold() for r in _pl.RESERVED_NAMES}:
            print(get_str("pl_reserved", name=name))
            return None
        if _pl.exists(name):
            print(get_str("pl_exists", name=name))
            return None
        if _pl.create(name):
            print(get_str("pl_created", name=name))
            _bare = name.strip()
            if _bare.isdigit() or _bare.startswith('-n') or _bare.lower() in ('add', 'a'):
                print(get_str("pl_name_ambig", name=_bare))
        else:
            print(get_str("pl_create_fail", name=name))
        return None

    if sub in ('del', 'delete', 'rmlist'):
        if not rest:
            print(get_str("pl_need_name"))
            return None
        name = ' '.join(rest)
        if _pl.delete(name):
            print(get_str("pl_deleted", name=name))
        else:
            print(get_str("pl_not_found", name=name))
        return None

    if sub == 'rename':
        if len(rest) < 2:
            print(get_str("pl_rename_usage"))
            return None
        if rest[0].strip().casefold() in ('默认', 'default'):
            print(get_str("pl_default_locked"))
            return None
        if ' '.join(rest).strip().casefold() in ('默认', 'default'):
            print(get_str("pl_default_locked"))
            return None
        if _pl.rename(rest[0], rest[1]):
            print(get_str("pl_renamed", old=rest[0], new=rest[1]))
        else:
            print(get_str("pl_rename_fail", old=rest[0], new=rest[1]))
        return None

    if sub in ('add', 'a'):
        if not rest:
            print(get_str("pl_add_usage"))
            return None
        # 语法：pl add <目标歌单> [源歌单] [源位置...] [@目标位置]
        target = rest[0]
        tokens = rest[1:]
        tokens, at = _parse_at(tokens)
        src_pl = None
        if tokens and not _looks_pos(tokens[0]):
            src_pl = tokens[0]
            tokens = tokens[1:]
        return _do_add(ctx, target, src_pl, tokens, at)

    if sub in ('rm', 'remove'):
        if len(rest) < 2:
            print(get_str("pl_rm_usage"))
            return None
        name = rest[0]
        indexes = _parse_indexes(rest[1:])
        if not indexes:
            print(get_str("pl_rm_usage"))
            return None
        count, removed = _pl.remove_tracks(name, indexes)
        if count == 0:
            print(get_str("pl_rm_none"))
        else:
            print(get_str("pl_removed", count=count, name=name))
            for p in removed:
                print("   - " + os.path.basename(p))
        return None

    if sub in ('mv', 'move'):
        if len(rest) < 3:
            print(get_str("pl_mv_usage"))
            return None
        name = rest[0]
        if name.strip().casefold() in ('默认', 'default'):
            print(get_str("pl_default_locked"))
            return None
        real = _pl.find_existing(name)
        if not real:
            hint = _pl.similar(name)
            if hint:
                print(get_str("pl_not_found_hint", name=name, hint=hint))
            else:
                print(get_str("pl_not_found", name=name))
            return None

        pos_args = rest[1:]
        indexes = _parse_indexes(pos_args)
        if not indexes:
            print(get_str("pl_mv_usage"))
            return None
        if len(indexes) != 1:
            print(get_str("pl_mv_one_only"))
            return None
        src = indexes[0]

        # 跳过序号本身，取出目标参数
        consumed = 1
        if pos_args[0].startswith('-n') and len(pos_args[0]) == 2:
            consumed = 2
        tail = pos_args[consumed:]
        if not tail:
            print(get_str("pl_mv_usage"))
            return None

        word = tail[0].lower()
        target = delta = None
        m = _re.fullmatch(r'(up|u|down|d|上移|下移|上|下)(\d+)?', word)
        if m:
            step = int(m.group(2)) if m.group(2) else _count_arg(tail[1:])
            step = max(1, step)
            delta = -step if m.group(1) in ('up', 'u', '上移', '上') else step
        elif word in ('top', 'first', '顶', '置顶', '首'):
            target = 1
        elif word in ('bottom', 'last', '底', '末尾', '尾'):
            target = -1
        else:
            try:
                target = int(word)
            except ValueError:
                print(get_str("pl_mv_bad_target", arg=tail[0]))
                return None

        new_pos, item = _pl.move_track(real, src, target=target, delta=delta)
        if new_pos is None:
            print(get_str("pl_mv_fail", name=real, index=src))
            return None
        if new_pos == src:
            print(get_str("pl_mv_same", index=src))
            return None
        print(get_str("pl_mv_done", name=real, old=src, new=new_pos,
                      file=os.path.basename(item)))
        return ('pl_reordered', real)

    if sub in ('play', 'load'):
        if not rest:
            print(get_str("pl_need_name"))
            return None
        real = _pl.find_existing(rest[0])
        if not real:
            hint = _pl.similar(rest[0])
            if hint:
                print(get_str("pl_not_found_hint", name=rest[0], hint=hint))
            else:
                print(get_str("pl_not_found", name=rest[0]))
            return None
        if not _pl.get_tracks(real):
            print(get_str("pl_empty", name=real))
            return None
        return ('play_playlist', real)

    print(get_str("pl_unknown_sub", sub=sub))
    return None
