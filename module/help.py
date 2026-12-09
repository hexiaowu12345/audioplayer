from core.registry import (command, NAMESPACES, resolve_namespace,
                           namespace_name, group_commands, basic_commands)
from strings import get_str

USB_HELP = """
  USB 独占输出（真实可用，不再只是实验）
    usb                    查看状态 + 完整用法
    usb on [1|2|3]         开启独占（编号=预热采样率：44.1k / 48k / 跟随音源）
    usb off                关闭独占，把 USB 交还系统
    usb rate               预热采样率菜单
    usb micro              发包档位菜单（0=最激进 … 5=最省）
    usb buffer 40          缓冲毫秒
    usb wait 800           抢占前等待系统放开设备
    usb reconfig 500       采样率切换时的静默窗口
    usb probe / test       探测设备 / 试播
    usb cleanup            清理残留独占进程
    usb dacs               列出已记住的 DAC（按 vid:pid 分档）
    usb defaults           按探测结果重算当前设备默认参数
    usb forget             忘掉当前设备的记录
    usb panic              系统音频没声时紧急恢复

  扫描缓存（跨平台/换设备）
    cache                  概览：本机、当前键、命中条数
    cache list             列出所有缓存分组
    cache clear            只清当前设备这一份
    cache clear all        清全部（旧版数据保留在 legacy）
    cache rebuild          清掉当前缓存，下次启动重扫
"""


SYS_HELP = """
  扫描（媒体库）
    rescan / rs            完整重扫，重建缓存
    refresh / rf           增量扫描，只增删差异，不打断播放
    prune / pn             减量扫描：只从列表移除，不新增、也不删文件
                           （清掉不存在/损坏的条目；改 media video on 后连视频一起查）
    └ 都支持跟路径 / -r

  媒体类型（set 分类）
    media                  看当前设置
    media video on|off     媒体库要不要连视频一起扫（全局，默认关）
                           开了之后 rescan / refresh / 启动扫描都收视频

  日志与诊断（遇到问题时）
    log                    看采集状态
    log start              开始采集（复现问题前打开）
    log stop               结束采集
    log usb 60             看 usb_sink.log 最近 60 行（每首歌一段）
    report                 生成诊断包 zip，可直接拖进 issue
"""


PL_HELP = """
  歌单常用操作（pl 也能直接跟歌单名切换）:
    pl                   列出所有歌单（含内置默认歌单）
    pl <名字>            切换到该歌单
    pl 默认              切回内置默认歌单
    pl show <名字> [all] 查看歌单曲目
    pl new <名字>        新建歌单（重名 / 保留名会被拒绝）
    pl del <名字>        删除歌单
    pl rename <旧> <新>  重命名歌单
    pl add <名字> [-n1,3-5]
                         添加曲目（不加 -n 则添加当前播放这首）
    pl rm <名字> -n1,3   从歌单移除曲目（不删文件）
    pl play <名字>       切换到该歌单
    pl add <目标>                    加当前这首
    pl add <目标> -n1,3-5            从默认歌单取
    pl add <目标> <源歌单> -n3 @2    从指定歌单取并插到第 2 位
    pl <源歌单> 3 add <目标>         源在前面的写法
"""


def _print_group(title, items, extra=''):
    print("=" * 55)
    print(title)
    print("=" * 55)
    seen = set()
    for _name, text in items:
        if text in seen:
            continue
        seen.add(text)
        print("  " + text)
    if extra:
        print(extra.rstrip())
    print("=" * 55)


def _print_all():
    print()
    _print_group(get_str("help_basic_title"), basic_commands())
    for ns in NAMESPACES:
        print()
        _print_group(get_str("help_group_title", name=f"{namespace_name(ns)} ({ns})"),
                     group_commands(ns),
                     PL_HELP if ns == 'pl' else (
                         USB_HELP if ns == 'set' else (
                             SYS_HELP if ns == 'sys' else '')))
        print(get_str("help_group_hint", ns=ns))
    print()


@command('help', 'help (h/?)      : 基础帮助 / help <分类> / help all', aliases=('h', '?', '帮助'))
def cmd_help(ctx, args):
    arg = args[0].lower() if args else ''

    if arg in ('all', '-all', '全部'):
        _print_all()
        return None

    ns = resolve_namespace(arg) if arg else None
    if ns:
        print()
        _print_group(get_str("help_group_title", name=f"{namespace_name(ns)} ({ns})"),
                     group_commands(ns),
                     PL_HELP if ns == 'pl' else (
                         USB_HELP if ns == 'set' else (
                             SYS_HELP if ns == 'sys' else '')))
        print(get_str("help_group_hint", ns=ns))
        print()
        return None

    # 默认：只显示表层基础命令 + 分类入口
    print()
    _print_group(get_str("help_basic_title"), basic_commands())
    print()
    print("=" * 55)
    print(get_str("help_ns_title"))
    print("=" * 55)
    for ns, (cn, aliases) in NAMESPACES.items():
        if ns == 'pl':
            count = 9
        else:
            count = len(group_commands(ns))
        print(f"  {cn} ({ns}) : 输入 {ns} 进入 / {ns}-命令 直接用（{count} 项）")
    print("=" * 55)
    print(get_str("help_hint_footer"))
    print()
    return None
