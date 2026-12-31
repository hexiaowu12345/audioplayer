from core.registry import (command, NAMESPACES, resolve_namespace,
                           namespace_name, group_commands, basic_commands,
                           is_hidden)
from strings import get_str

NAV_HELP = """
  分类导航（cd 语法 —— 目录和指令彻底分开）
    cd         光敲 cd = 看这一页用法（不回上一级）
    cd ..      回上一级
    cd /       回顶层（根）
    cd /audio  从根进某个分类（绝对路径，可写成 /audio/usb 这种多级）
    cd audio   在当前分类里找子分类；找不到会报错并列出本目录的子分类
    pwd        看当前路径 + 本目录下的子分类

    · 进了分类以后，本目录的命令直接敲（不用前缀）—— 比如可以在 /audio 里敲 audio
      就是 audio 那条命令本身，不会再被当成"分类"。
    · 分类名不再是进入开关：光敲 audio 只会提示你用 cd。
    · 老写法全都保留：audio-usb / audio-usb micro（分类-命令），
      分类 子命令（audio usb）也还能用。
    · 跨分类：cd /set（绝对路径）或 cd .. 再 cd set；也可以直接写 set-命令。
"""

CHAIN_HELP = """
  组合指令（Linux 风格：&& 串起来 = 前一条成了才跑下一条）
    a && b && c                未知指令 / 用错分类 / 参数不对 / 解锁没通过 → 算失败，
                               后面的一条都不执行，并告诉你第几条失败
    next && sleep 2 && status  例：切下一首，等 2 秒，再看状态
    quit && ...                quit 直接把整条链掐断（后面不执行）
    next && last               动作类（next/last/replay/seek…）先执行，剩下的排在它之后
"""

SLEEP_HELP = """
  sleep <秒>（不带别名）
    sleep 2 / sleep 0.5 / sleep 2s   整数、小数、带 s 后缀都行，范围 0.1~300 秒
    写错就报错、不阻塞（并且算这一条失败，&& 后面的不执行）
    期间：不挡播放（照常出声、照常自动切歌，只是不收输入）；
          提示符不冒出来；敲的字一律丢弃、不排队补执行
    链里 sleep 后面的指令：到点再自动接着跑
    Ctrl+C 掐断：后面 && 的指令不执行（播放不受影响）
"""

BASIC_HELP = """
  音量（vol 是表层命令，顶层直接敲）
    vol                     看当前音量（硬件音量按 50 刻度，软件音量是百分比）
    vol 60 / vol + / vol -  调音量；vol hw / vol sw 切换硬件/软件音量
"""


USB_HELP = """
  USB 独占输出
    usb                          查看状态 + 完整用法
    usb on [采样率|auto]         开启独占；采样率可跟 48000 / 96k / auto（默认 auto=跟随源文件）
    usb off                      关闭独占，把 USB 交还系统
    usb rate                     采样率菜单（全档位：8k~384k + rate=跟随源；标出 DAC 支持与否）
    usb rate 48000               锁定输出采样率（设备不支持只警告，照做；下次起播/replay 生效）
    usb bits 24                  输出位深 16/24/32/32f（32f=灵活：能送 32 就送，不行降 24/16）
                                 优先级：你指定的 > DAC 实测能力 > 极致完美输出
    usb micro                    发包档位菜单（0=最激进 … 5=最省）
    usb lowcpu on|off            省 CPU 模式：≤48k 改用 1ms 一大包（默认关，抗干扰优先）
    usb warmup 44100|48000|auto  预热采样率（起播前先用系统输出把时钟拨到目标值）
    usb tone / test              播 3 秒 440Hz 正弦自测
    usb buffer 40                缓冲毫秒
    usb wait 800                 抢占前等待系统放开设备
    usb reconfig 500             采样率切换时的静默窗口
    usb probe / test             探测设备 / 试播（顺带读真实能力：采样率表 + 位深，写进档案）
    usb cleanup                  清理残留独占进程
    usb dacs                     列出已记住的 DAC（按 vid:pid 分档）
    usb defaults                 按探测结果重算当前设备默认参数
    usb forget                   忘掉当前设备的记录（别名 reset-dac）
    usb panic                    系统音频没声时紧急恢复

  输出通道（audio 分类，三者互斥）
    audio             看当前是哪种（含"实际生效"和降级原因）
    audio system      系统默认输出（mpv 自己挑 AO）
    audio audiotrack  AAudio/AudioTrack 直通（Android 专有）
    audio usb         USB 独占输出（Android + termux-usb；还要 usb on 授权）
    —— 以下参数只在 audiotrack 通道下有意义 ——
    audio ao <后端>        mpv 音频后端（auto/aaudio/opensles/pulse/alsa/wasapi）
    audio buffer 0.5       mpv 音频缓冲秒数（越大越抗抖，延迟也越大）
    audio perf <模式>      AAudio 性能模式
    audio resample <1-99>  重采样截止频率比率
    audio rate             强制源采样率开关

  极致完美输出
    perfect                极致完美输出（位深顶格、采样率跟随源；再输一次关闭）
"""


SET_HELP = """
  扫描缓存（跨平台/换设备）
    cache            概览：本机、当前键、命中条数
    cache list       列出所有缓存分组
    cache clear      只清当前设备这一份
    cache clear all  清全部（旧版数据保留在 legacy）
    cache rebuild    清掉当前缓存，下次启动重扫

  音量键桥（与系统音量联动）
    volkeys                   音量键桥 + API 保活：看全部状态
    volkeys pin on|off        通知常驻（暂停久了也不会被系统清掉）
    volkeys notify on|off     通知栏按钮开关
    volkeys boost 10          硬件音量响度补偿（0~40，只作用于硬件音量）
    volkeys notifyvol on|off  通知里"音量 ±2%"那一页的开关
    volkeys access on|off     是否用「通知使用权」接口（关=不读通知列表，未授权也不报错）
    volkeys nls               引导打开「通知使用权」（Termux:API 读通知列表需要）

  Termux:API 保活 / 死亡拉起（通知没了、放一两首就断、下一首退回系统输出 → 看这里）
    volkeys keep on|off    总开关（默认开）：起 KeepAliveService + 每 N 秒体检 + 死了自动拉起
    volkeys keepsec 30     体检间隔（10~600 秒，默认 30）
    volkeys progress 5     通知进度刷新间隔（0=播放中不刷，默认 5 秒；刷太勤 ROM 会折叠）
    volkeys rescue on|off  独占被降级后自动重试（默认开，本次运行最多 3 次）
    volkeys guide          引导：电池优化 / 自启动 / 通知权限逐条打开（像 volkeys nls 那样）
    —— 拉起链（全自动，逐级升级）：清残留客户端（不碰 Usb 会话）→ 重发通知 →
       起 KeepAliveService → 唤醒 API 应用 → 续 wake lock → 重启挂掉的桥线程
"""

SYS_HELP = """
  扫描（媒体库）
    rescan / rs   完整重扫，重建缓存
    refresh / rf  增量扫描，只增删差异，不打断播放
    prune / pn    减量扫描：只从列表移除，不新增、也不删文件
                  （清掉不存在/损坏的条目；改 media video on 后连视频一起查）
    └ 都支持跟路径 / -r


  媒体类型（set 分类）
    media               看当前设置
    media video on|off  媒体库要不要连视频一起扫（全局，默认关）
                        开了之后 rescan / refresh / 启动扫描都收视频

  日志与诊断（遇到问题时）
    log                       看采集状态
    log start / log stop      开始 / 结束采集（复现问题前打开）
    log usb 60                看 usb_sink.log 最近 60 行（每首歌一段）
    log breaker               日志熔断（同内容重复就不再写；数字调窗口 / off 关闭）
    log sink [0|1|2|pack]     独占日志详细级别，或立刻把当前日志压成 .1.gz
    log archive [now|days N]  超过 N 天的日志整理成每日摘要
    log clean [天数|all|archive|dry]
                              清理日志文件：默认删掉超过保留天数的（N 临时改天数），
                              all=全部清空，archive=只清摘要归档，dry=只预览不删
    log open                  打印日志目录
    report                    生成诊断包 zip，可直接拖进 issue
"""


USER_HELP = """
  user 分类：自己的简化指令（别名存在 user_data/user_aliases.json）
    touch "<原指令>" to <简化名>  例：touch "next && sleep 2 && status" to nx
    remove <简化名>               删掉；也兼容 touch remove "<简化名>"
    ls / list                     看现在有哪些
    clear                         全清（要确认，回车=确认）

    顶层输入时：先查内置指令，再查这里的简化名（展开后可以带参数、
    可以含 && 和 sleep，最多 5 层）。不能占用内置指令名、分类名和
    quit / cd / sleep / help 这类保留词。简化名不会列进主 help。
"""

PL_HELP = """
  歌单常用操作（pl 也能直接跟歌单名切换）:
    【歌单名 / 曲名带空格：必须用引号包住，或用反斜杠转义】（和 shell 一样）
      pl show "phigros chapter9"  引号包住（推荐）
      pl show phigros\\ chapter9  空格前加一个反斜杠
      直接写 pl show phigros chapter9 会报错（空格不再自动并进名字）
    pl                             列出所有歌单（含内置默认歌单）
    pl <名字>                      切换到该歌单
    pl 默认                        切回内置默认歌单
    pl show <名字> [all]           查看歌单曲目
    pl new <名字>                  新建歌单（重名 / 保留名会被拒绝）
    pl del <名字>                  删除歌单
    pl rename <旧> <新>            重命名歌单
    pl add <名字> [-n1,3-5]
                                   添加曲目（不加 -n 则添加当前播放这首）
    pl rm <名字> -n1,3             从歌单移除曲目（不删文件）
    pl mv <名字> -n5 1             把第 5 首移到第 1 位（负数从末尾数，-1=最后一首）
    pl mv <名字> -n5 up|down       上移 / 下移，默认 1 位，可跟次数（up3）
    pl mv <名字> -n5 top|bottom    置顶 / 放到末尾
    pl play <名字>                 切换到该歌单
    pl play 1:名字                 直接播"第 1 台设备"上的那份（两台可同名，按文件名找回路径）
    pl import [序号] [名字]        把其他设备的歌单导入本机（同名不覆盖）
    pl other on|off                列表里是否显示"其他设备的歌单"（数据始终隔离）
    pl add <目标>                  加当前这首
    pl add <目标> -n1,3-5          从默认歌单取
    pl add <目标> <源歌单> -n3 @2  从指定歌单取并插到第 2 位
    pl <源歌单> 3 add <目标>       源在前面的写法
"""


def _hidden_open(ns):
    """隐藏分类（调试）只有解锁之后才让 help 看到。"""
    try:
        from utils import debugmode
        return bool(debugmode.unlocked())
    except Exception:
        return False


DEBUG_HELP = """
  调试分类（进法："cd /调试" → 一行 "enable <本机平台> debug yes"；解锁不会自动进目录）
    · 总开关 master：全局保存（重启仍生效），默认关；开了本类设置才生效
    · 解锁状态：一次运行内有效；成功解锁满 3 次以后也保存，之后重启免解锁
    · 重新上锁：lock（退出本次解锁、清掉本次调试值；总开关不受影响）
    · 加调试项 = 在 module/debugkit.py 里加 @command(group='debug')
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


def _ns_extra(ns):
    """每个分类的附加说明（help all / help <分类> 共用）。"""
    return {'user': USER_HELP, 'pl': PL_HELP, 'audio': USB_HELP,
            'set': SET_HELP, 'sys': SYS_HELP, 'debug': DEBUG_HELP}.get(ns, '')


def _print_all():
    print()
    _print_group(get_str("help_basic_title"), basic_commands(),
                 BASIC_HELP.rstrip() + "\n" + CHAIN_HELP + SLEEP_HELP + NAV_HELP)
    for ns in NAMESPACES:
        if is_hidden(ns):               # 隐藏分类（调试）不进 help all
            continue
        print()
        _print_group(get_str("help_group_title", name=f"{namespace_name(ns)} ({ns})"),
                     group_commands(ns), _ns_extra(ns))
        print(get_str("help_group_hint", ns=ns))
    print()


@command('help', 'help (h)        : 基础帮助 / help <分类> / help all', aliases=('h',))
def cmd_help(ctx, args):
    arg = args[0].lower() if args else ''

    if arg in ('all', '-all', '全部'):
        _print_all()
        return None

    ns = resolve_namespace(arg) if arg else None
    if ns and is_hidden(ns) and not _hidden_open(ns):
        from utils import debugmode
        print()
        print(get_str("help_debug_locked", plat=debugmode.platform_name()))
        print()
        return None
    if ns:
        print()
        _print_group(get_str("help_group_title", name=f"{namespace_name(ns)} ({ns})"),
                     group_commands(ns), _ns_extra(ns))
        print(get_str("help_group_hint", ns=ns))
        print()
        return None

    # 默认：只显示表层基础命令 + 分类入口
    print()
    _print_group(get_str("help_basic_title"), basic_commands(),
                 BASIC_HELP.rstrip() + "\n" + CHAIN_HELP + SLEEP_HELP + NAV_HELP)
    print()
    print("=" * 55)
    print(get_str("help_ns_title"))
    print("=" * 55)
    for ns, (cn, aliases) in NAMESPACES.items():
        if is_hidden(ns):               # 隐藏分类（调试）不进分类入口列表
            continue
        if ns == 'pl':
            count = 9
        else:
            count = len(group_commands(ns))
        print(f"  {cn} ({ns}) : cd /{ns} 进入 / {ns}-命令 直接用（{count} 项）")
    print("=" * 55)
    print(get_str("help_hint_footer"))
    print()
    return None


@command('pwd', 'pwd             : 看当前所在分类（路径）+ 本目录下的子分类',
         aliases=(), group='basic')
def cmd_pwd(ctx, args):
    """只看不动：打印当前位置，不改变任何状态。"""
    from core.engine import _nav_path, _path_label, _path_cn, _children_text
    path = _nav_path(ctx)
    print()
    print("  \033[38;2;100;220;255m[ 分类 ] 当前路径: %s%s\033[0m" % (_path_label(path),
                              ("【%s】" % _path_cn(path)) if path else "（顶层/根）"))
    if path:
        print("     上一级  : %s" % _path_label(path[:-1]))
    print("     子分类  : %s" % _children_text(path[-1] if path else None))
    print("     本目录命令: %s" % ('可不带前缀直接输入' if path else '表层命令'))
    print("     换目录  : cd ..  /  cd /分类名  /  cd 子分类名")
    print()
    return None
