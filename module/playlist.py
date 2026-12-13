import os
from core.registry import command
from strings import get_str

@command('ls',
         'ls [N] / ls -nN / ls -all : 查看播放列表（-nN=附近N首，-all=全部）',
         aliases=('list', 'll'))
def cmd_ls(ctx, args):
    files = ctx.files
    if not files:
        print(get_str("empty_playlist"))
        return None

    total = len(files)
    cur = ctx.index

    # =============== 处理 -all / -nN 参数 ===============
    if args and args[0] in ('-all', '--all', '-a'):
        lo = 0
        hi = total
    else:
        # ls -nN / ls -n N ：显示"附近 N 首"（N 是总条数，当前这首尽量居中）
        want = _near_count(args)
        if want is not None:
            n = max(1, min(total, want))
            lo = max(0, cur - (n - 1) // 2)
            hi = min(total, lo + n)
            lo = max(0, hi - n)
        else:
            # 原来的逻辑：ls 10 = 上下各 10 首
            if args:
                try:
                    radius = max(0, int(args[0]))
                except ValueError:
                    radius = 5
            else:
                radius = 5 if total > 40 else total

            lo = max(0, cur - radius)
            hi = min(total, cur + radius + 1)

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

def _near_count(args):
    """解析 ls -nN / ls -n N，返回 N；不是这种写法返回 None。"""
    if not args:
        return None
    a = args[0]
    if a.startswith('-n'):
        tail = a[2:]
        if tail:
            try:
                return int(tail)
            except ValueError:
                return None
        if len(args) > 1:
            try:
                return int(args[1])
            except ValueError:
                return None
    return None


def _find_targets(ctx, name):
    """找出 find 要搜的曲目列表：(列表, 当前曲目的下标或 -1, 显示名)。"""
    if name in ('', '默认', 'default', '当前'):
        files = list(getattr(ctx, 'default_files', None) or [])
        if not files or name == '当前':
            files = list(getattr(ctx, 'files', None) or [])
            return files, getattr(ctx, 'index', -1), '当前歌单'
        cur = -1
        # 默认歌单就是"本机扫到的全量"，当前在放的那首可能在其中
        fp = getattr(ctx, 'file_path', None)
        if fp and fp in files:
            cur = files.index(fp)
        return files, cur, '默认歌单'
    return None


@command('find',
         'find <歌单名> <关键字> : 在歌单里搜（不填歌单名就搜当前歌单，纯数字按序号）',
         aliases=('fd', '搜索'), group='basic')
def cmd_find(ctx, args):
    """find [歌单名] <关键字> —— 结果格式和 ls 一样：[序号] 文件名。"""
    if not args:
        print("  用法：find [歌单名] <关键字>")
        print("        find 在银河                搜当前歌单")
        print("        find 默认 在银河           搜默认（内置）歌单")
        print("        find my\\ list 15          歌单名带空格用反斜杠转义")
        print("        find 当前 15               纯数字 = 按序号查那一首")
        return None

    # 第一个词是不是歌单名？（支持反斜杠转义的空格，dispatch 已经切好了）
    name = ''
    keyword = ''
    if len(args) >= 2:
        cand = ' '.join([args[0]])
        if _pl.exists(args[0]) or cand in ('默认', 'default', '当前'):
            name = args[0]
            keyword = ' '.join(args[1:])
    if not keyword:
        keyword = ' '.join(args)
        name = ''

    if name and name not in ('默认', 'default', '当前'):
        files = _pl.get_tracks(name)
        if not files:
            print("✘ 歌单「%s」是空的，或者曲目在本机都找不到" % name)
            return None
        fp = getattr(ctx, 'file_path', None)
        cur = files.index(fp) if fp in files else -1
        label = name
    else:
        got = _find_targets(ctx, name)
        if got is None:
            files = list(getattr(ctx, 'files', None) or [])
            cur = getattr(ctx, 'index', -1)
            label = '当前歌单'
        else:
            files, cur, label = got
        if not files:
            print(get_str("empty_playlist"))
            return None

    kw = keyword.strip()
    if not kw:
        print("  要给个关键字，例如：find 在银河")
        print("  只想看整张歌单的话用 ls -all，或先 pl <歌单名> 切过去再看")
        return None

    hits = []
    if kw.isdigit():
        i = int(kw) - 1
        if 0 <= i < len(files):
            hits = [i]
    else:
        low = kw.casefold()
        for i, f in enumerate(files):
            if low in os.path.basename(f).casefold():
                hits.append(i)

    print()
    print("=" * 55)
    if hits:
        print("🔍 在「%s」里搜到 %d 条（共 %d 首）: %s"
              % (label, len(hits), len(files), kw))
    else:
        print("🔍 在「%s」里没搜到: %s（共 %d 首）" % (label, kw, len(files)))
    print("=" * 55)
    if not hits:
        print("  换个关键字试试；纯数字会按序号查那一首")
        print("=" * 55)
        print()
        return None

    limit = 50
    for i in hits[:limit]:
        marker = NOW_MARK if i == cur else BLANK_MARK
        print(f" {marker}[{i + 1:>3}] {os.path.basename(files[i])}")
    if len(hits) > limit:
        print("   … 还有 %d 条没显示（关键字再精确一点）" % (len(hits) - limit))
    print("=" * 55)
    print("  提示：序号可以直接用 switch -n<序号> 跳转")
    print()
    return None


# ================= 新增：自定义歌单 ================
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
        others = _pl.other_devices() if _pl.show_other_default() else []
        if others:
            print("-" * 55)
            print(" 其他设备上的歌单（和本机完全隔离，可以同名共存）:")
            _groups = _pl.load_all(include_others=True)
            for i, (key, n_pl, n_tr, ratio) in enumerate(others, 1):
                print("   [%d] %s  —— %d 个歌单 / %d 首（原路径存在 %d%%）"
                      % (i, key.split('::')[-1], n_pl, n_tr, int(ratio * 100)))
                for nm in sorted((_groups.get(key) or {}).keys())[:6]:
                    cnt = len((_groups.get(key) or {})[nm].get('tracks') or [])
                    print("        · %s (%d 首)" % (nm, cnt))
                if n_pl > 6:
                    print("        … 还有 %d 个" % (n_pl - 6))
            print("   直接播那台某一份：pl play 1:歌单名   （路径会按文件名找回）")
            print("   复制到本机      ：pl import 1 [歌单名] （同名的不会覆盖）")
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
             'mv', 'move', 'import', '导入', 'other', '隔离', '其他设备'}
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
  pl import [序号] [名字]  把"其他设备"的歌单导入到本机（自动跳过找不到的曲目）
  pl <名字>                切换到该歌单（等同 pl play <名字>）
      · 歌单按设备分组（和扫描缓存一样），换设备/换存储卡后不会一进去就报
        "文件找不到"；切换前会检查曲目在不在，全丢会直接告诉你原因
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

    if sub in ('other', '隔离', '其他设备'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开', 'show'):
            _pl.show_other_default(True)
            print("✔ 列表里会显示「其他设备的歌单」（只读，不会影响本机数据）")
            return None
        if val in ('off', '关', 'hide'):
            _pl.show_other_default(False)
            print("✔ 已隐藏「其他设备的歌单」：列表里只看得到本机的")
            print("  数据仍然隔离保存在同一个文件里，想看时 pl other on")
            return None
        cur = '显示' if _pl.show_other_default() else '隐藏'
        print("  其他设备的歌单：%s" % cur)
        print("  用法：pl other off（隐藏，只看本机）/ pl other on（显示，只读）")
        return None

    if sub in ('import', '导入'):
        others = _pl.other_devices()
        if not others:
            print("  没有其他设备的歌单（当前文件里只有本机这一组）")
            return None
        if not _pl.show_other_default():
            print("  （提示：你关掉了「显示其他设备」，但导入功能不受影响）")
        if not rest:
            print("  可导入的设备：")
            for i, (key, n_pl, n_tr, ratio) in enumerate(others, 1):
                print("   %d) %-34s %d 个歌单 / %d 首（本机存在 %d%%）"
                      % (i, key[:34], n_pl, n_tr, int(ratio * 100)))
            print("  用法：pl import 1        （把第 1 台设备的歌单全部导入）")
            print("        pl import 1 名字   （只导入其中一个）")
            return None
        try:
            idx = int(rest[0]) - 1
        except ValueError:
            print("✘ 第一个参数要写序号，例如 pl import 1")
            return None
        if not (0 <= idx < len(others)):
            print("✘ 序号超范围（一共 %d 个）" % len(others))
            return None
        key = others[idx][0]
        only = rest[1] if len(rest) > 1 else None
        print("  正在按文件名匹配本机曲目…（首次会扫一遍音乐目录，稍等）")
        n, moved, missing, conflicts = _pl.import_from(key, only)
        if n:
            print("✔ 已导入 %d 个歌单到本机" % n)
            if moved:
                print("  其中 %d 首：原路径不存在，按文件名找回了" % moved)
            if missing:
                print("  还有 %d 首在本机确实找不到，已跳过" % missing)
            print("  用 pl 看看列表")
        if conflicts:
            print("  ⚠️ 这些歌单本机已经有同名的一份，没有覆盖（两台可以同名共存）：")
            for nm in conflicts:
                print("     · %s" % nm)
            print("     想直接听那台的那份：pl play %d:%s" % (idx + 1, conflicts[0]))
        else:
            print("  没有可导入的内容（源歌单是空的？）")
        return None

    if sub in ('play', 'load'):
        if not rest:
            print(get_str("pl_need_name"))
            return None
        _want = ' '.join(rest).strip()      # 歌单名里可以有空格
        # 形式：pl play 1:歌单名 —— 直接播"第 1 台设备"上的那一份（两台可同名）
        if ':' in _want:
            _idx_s, _, _nm = _want.partition(':')
            if _idx_s.isdigit():
                others = _pl.other_devices()
                _i = int(_idx_s) - 1
                if not (0 <= _i < len(others)):
                    print("✘ 设备序号超范围（一共 %d 台）" % len(others))
                    return None
                _key = others[_i][0]
                _real = _pl.find_existing(_nm, _key)
                if not _real:
                    print("✘ 第 %d 台设备上没有歌单「%s」" % (_i + 1, _nm))
                    return None
                _tracks = _pl.get_tracks(_real, device_key=_key)
                if not _tracks:
                    print("✘ 「%s」在那台设备上的曲目在本机一个都找不到" % _real)
                    return None
                print("  正在按文件名把「%s」的曲目对回本机…" % _real)
                print("  （%d 首可用；设备：%s）" % (len(_tracks), _key.split('::')[-1]))
                return ('play_tracks', _tracks, '%s@%d' % (_real, _i + 1))
        real = _pl.find_existing(_want)
        if not real:
            hint = _pl.similar(_want)
            if hint:
                print(get_str("pl_not_found_hint", name=_want, hint=hint))
            else:
                print(get_str("pl_not_found", name=_want))
            return None
        alive, total = _pl.missing_count(real)
        if alive == 0:
            if total:
                print("⚠️ 歌单「%s」里的 %d 首曲目在当前设备上都找不到。" % (real, total))
                print("   多半是从别的设备/别的存储卡路径迁移过来的（路径对不上）。")
                print("   可以：pl show %s 看看原始路径；或者 pl import 从其他设备那份里导入一份。"
                      % real)
            else:
                print(get_str("pl_empty", name=real))
            return None
        if alive < total:
            print("  （歌单「%s」里有 %d/%d 首在当前设备找不到，已自动跳过）"
                  % (real, total - alive, total))
        return ('play_playlist', real)

    print(get_str("pl_unknown_sub", sub=sub))
    return None
