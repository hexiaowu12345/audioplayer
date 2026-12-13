from core.registry import (command, NAMESPACES, resolve_namespace,
                           namespace_name, group_commands, basic_commands)
from strings import get_str

USB_HELP = """
  USB 独占输出（真实可用，不再只是实验）
    usb                    查看状态 + 完整用法
    usb on [1|2|3]         开启独占（编号=预热采样率：44.1k / 48k / 跟随音源）
    usb off                关闭独占，把 USB 交还系统
    usb rate               预热采样率菜单
    usb bits 24            输出位深 16/24/32/32f（32f=灵活：能送 32 就送，不行降 24/16）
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

  音量
    vol                    看当前音量（硬件音量按 50 刻度，软件音量是百分比）
    vol 60 / vol + / vol - 调音量；vol hw / vol sw 切换硬件/软件音量
    volkeys                音量键桥：轮询系统音量 / 通知栏按钮 / 通知常驻
    volkeys pin on|off     通知常驻（暂停久了也不会被系统清掉）
    volkeys notify on|off  通知栏按钮开关
    volkeys boost 10       硬件音量响度补偿（0~40，只作用于硬件音量）
    volkeys notifyvol on|off  通知里"音量 ±2%"那一页的开关
    volkeys access on|off     是否用「通知使用权」接口（关=不读通知列表，未授权也不报错）
    volkeys nls            引导打开「通知使用权」（Termux:API 读通知列表需要）
    perfect                极致完美输出（位深顶格、采样率跟随源；再输一次关闭）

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

  输出通道（set 分类，三者互斥）
    audio                  看当前是哪种（含"实际生效"和降级原因）
    audio system           系统默认输出（mpv 自己挑 AO）
    audio audiotrack       AAudio/AudioTrack 直通（Android 专有）
    audio usb              USB 独占输出（Android + termux-usb；还要 usb on 授权）
    —— 以下参数只在 audiotrack 通道下有意义 ——
    audio ao <后端>        mpv 音频后端（auto/aaudio/opensles/pulse/alsa/wasapi）
    audio buffer 0.5       mpv 音频缓冲秒数（越大越抗抖，延迟也越大）
    audio perf <模式>      AAudio 性能模式
    audio resample <1-99>  重采样截止频率比率
    audio rate             强制源采样率开关

  媒体类型（set 分类）
    media                  看当前设置
    media video on|off     媒体库要不要连视频一起扫（全局，默认关）
                           开了之后 rescan / refresh / 启动扫描都收视频

  日志与诊断（遇到问题时）
    log                    看采集状态
    log start / log stop   开始 / 结束采集（复现问题前打开）
    log usb 60             看 usb_sink.log 最近 60 行（每首歌一段）
    log breaker            日志熔断（同内容重复就不再写；数字调窗口 / off 关闭）
    log sink [0|1|2|pack]  独占日志详细级别，或立刻把当前日志压成 .1.gz
    log archive [now|days N] 超过 N 天的日志整理成每日摘要
    log clean [天数|all|archive|dry]
                           清理日志文件：默认删掉超过保留天数的（N 临时改天数），
                           all=全部清空，archive=只清摘要归档，dry=只预览不删
    log open               打印日志目录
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
    pl mv <名字> -n5 1   把第 5 首移到第 1 位（负数从末尾数，-1=最后一首）
    pl mv <名字> -n5 up|down      上移 / 下移，默认 1 位，可跟次数（up3）
    pl mv <名字> -n5 top|bottom   置顶 / 放到末尾
    pl play <名字>       切换到该歌单
    pl play 1:名字       直接播"第 1 台设备"上的那份（两台可同名，按文件名找回路径）
    pl import [序号] [名字]  把其他设备的歌单导入本机（同名不覆盖）
    pl other on|off      列表里是否显示"其他设备的歌单"（数据始终隔离）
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
