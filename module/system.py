from core.registry import command

@command('quit', 'quit / q / exit : 退出播放器', aliases=('q', 'exit'))
def cmd_quit(ctx, args):
    return 'quit'

# ================= 新增：重新扫描媒体库 =================
import os
import shutil

_SCAN_FLAG_RECURSIVE = ('-r', '--recursive', '递归')
_SCAN_FLAG_FLAT = ('-n', '--no-recursive', '--flat', '非递归')
_SCAN_FLAG_INCR = ('-i', '--incr', '--incremental', '增量')
_SCAN_FLAG_FULL = ('-a', '--full', '全量')
_PRUNE_VIDEO_FLAGS = ('-v', '--video', '视频')


def _parse_scan_args(args):
    """解析扫描参数：路径 + 递归开关 + 增量开关。"""
    paths = []
    recursive = None      # None = 由调用方决定（给路径默认不递归）
    incremental = False
    for raw in args or []:
        low = raw.lower()
        if low in _SCAN_FLAG_RECURSIVE:
            recursive = True
        elif low in _SCAN_FLAG_FLAT:
            recursive = False
        elif low in _SCAN_FLAG_INCR:
            incremental = True
        elif low in _SCAN_FLAG_FULL:
            incremental = False
        else:
            paths.append(os.path.abspath(os.path.expanduser(raw)))
    return paths, recursive, incremental


@command('rescan',
         'rescan (rs)     : 完整重扫媒体库，重建缓存\n'
         '                  rescan [路径...] [-r]   只重扫指定路径 (-r 递归子目录)\n'
         '                  rescan -i [路径...] [-r] 改为增量扫描',
         aliases=('rs',), group='sys')
def cmd_rescan(ctx, args):
    paths, recursive, incremental = _parse_scan_args(args)
    action = 'refresh' if incremental else 'rescan'
    return (action, {'paths': paths, 'recursive': recursive,
                     'incremental': incremental})


# ================= 新增：增量扫描（不重置缓存） =================
@command('refresh',
         'refresh (rf)    : 增量扫描，只增删差异，不动缓存、不打断播放\n'
         '                  refresh [路径...] [-r]  指定路径 (-r 递归子目录)',
         aliases=('rf', 'incr', '增量扫描'), group='sys')
def cmd_refresh(ctx, args):
    paths, recursive, _ = _parse_scan_args(args)
    return ('refresh', {'paths': paths, 'recursive': recursive,
                        'incremental': True})




@command('prune',
         'prune (pn)      : 减量扫描——只从列表移除、不新增、不删文件；\n'
         '                  按默认列表校验，清掉不存在/损坏的条目\n'
         '                  prune [-v] [路径...] [-r]   -v 这次连视频一起校验\n'
         '                  （media video on 之后默认就带视频，不用每次 -v）',
         aliases=('pn', 'shrink', '减量扫描', '清理失效'), group='sys')
def cmd_prune(ctx, args):
    """减量扫描：依据默认列表已有的条目做有效性校验，坏的/没了的删掉。

    参数：
      -v / --video  视频也算媒体（默认列表里的视频一起校验；根目录新出现的视频收进来）
      路径 / -r     只在这个范围内收视频时用；校验范围始终是"默认列表已有的"
    """
    paths, recursive, _incr = _parse_scan_args(
        [a for a in (args or []) if a.lower() not in _PRUNE_VIDEO_FLAGS])
    video = any(a.lower() in _PRUNE_VIDEO_FLAGS for a in (args or []))
    return ('prune', {'paths': paths, 'recursive': recursive, 'video': video})


@command('compat', 'compat          : 跨平台兼容自检（Windows / 桌面Linux / Termux）',
         aliases=('兼容',), group='sys')
def cmd_compat(ctx, args):
    from utils.compat import report
    report()
    return None

# ================= 新增：多设备选择（白名单 / 指定设备） =================
def _device_rows():
    """列出 (路径, 缓存身份, 是否当前选中)。"""
    from utils import usbdac
    devs = usbdac.list_devices(force=True)
    d = usbdac.load_profiles()
    st = usbdac._settings()
    cur_path = st.get('usb_device')
    cur_id = st.get('usb_vidpid')
    rows = []
    for path in devs:
        key = (d.get('paths') or {}).get(path)
        prof = (d.get('profiles') or {}).get(key) if key else None
        name = ''
        if prof:
            name = '%s:%s %s' % (prof.get('vid'), prof.get('pid'),
                                 prof.get('product') or '')
        sel = (path == cur_path) or (key and key == cur_id)
        rows.append({'path': path, 'key': key or '', 'name': name, 'selected': bool(sel)})
    return rows


@command('usblist', 'usblist (usbdev) : 列出所有 USB 设备与已缓存的身份', aliases=('usbdev',), group='set')
def cmd_usb_list(ctx, args):
    from utils import exclusive
    backend = exclusive.detect_backend()
    if backend != 'termux':
        devs = exclusive.list_mpv_devices()
        cfg = exclusive.get_config() or {}
        print()
        print("=" * 55)
        print(f"🔌 音频设备列表（后端：{exclusive.backend_note()}）")
        print("=" * 55)
        if not devs:
            print("  没有枚举到独立设备（mpv 不在或驱动没暴露直通设备）")
        for i, (did, desc) in enumerate(devs, 1):
            mark = ' ←当前' if did == cfg.get('device') else ''
            print(f"  {i}. {did}{mark}")
            print(f"     {desc}")
        print()
        print("  切换设备：usbuse <编号 | 设备ID>")
        print("=" * 55)
        print()
        return None

    rows = _device_rows()
    print()
    print("=" * 55)
    print("🔌 USB 设备列表")
    print("=" * 55)
    if not rows:
        print("  没有检测到 USB 音频设备（设备插好了吗？）")
        print("=" * 55)
        print()
        return None
    for i, r in enumerate(rows, 1):
        mark = ' ←当前' if r['selected'] else ''
        print(f"  {i}. {r['path']}{mark}")
        if r['name']:
            print(f"     身份: {r['name']}")
        else:
            print("     身份: 未探测（用 usbuse {} 授权后即可识别）".format(i))
    print()
    print("  切换设备：usbuse <编号 | VID:PID | 路径>")
    print("=" * 55)
    print()
    return None


@command('usbuse', 'usbuse <编号|VID:PID|路径> : 指定用哪个 USB 设备（白名单）', group='set')
def cmd_usb_use(ctx, args):
    from utils import usbdac
    if not args:
        print("用法：usbuse 1  /  usbuse 06cb:1594  /  usbuse /dev/bus/usb/001/002")
        return None

    want = args[0].strip()
    from utils import exclusive
    if exclusive.detect_backend() != 'termux':
        devs = exclusive.list_mpv_devices()
        chosen = None
        if want.isdigit() and 1 <= int(want) <= len(devs):
            chosen = devs[int(want) - 1][0]
        else:
            for did, desc in devs:
                if want == did or want.lower() in (did + ' ' + desc).lower():
                    chosen = did
                    break
        if not chosen:
            print(f"✘ 没找到设备：{want}（先 usblist）")
            return None
        exclusive.save_config(True, device=chosen)
        print(f"✔ 已指定设备：{chosen}")
        print("  下次播放生效。")
        return None

    rows = _device_rows()

    chosen = None
    # 按路径 / VID:PID 匹配
    for r in rows:
        if want == r['path'] or (r['key'] and want.lower() == r['key'].lower()):
            chosen = r
            break
    # 按编号匹配
    if chosen is None and want.isdigit():
        idx = int(want)
        if 1 <= idx <= len(rows):
            chosen = rows[idx - 1]

    if chosen is None:
        print(f"✘ 没找到设备：{want}")
        print("  先 usblist 看看有哪些")
        return None

    usbdac._patch_settings({'usb_device': chosen['path'],
                            'usb_vidpid': chosen['key'] or ''})
    print(f"✔ 已指定设备：{chosen['path']}")
    if chosen['name']:
        print(f"  身份：{chosen['name']}")
    else:
        print("  还没探测过它的拓扑，正在申请授权并探测…")
        ok, text = usbdac.request_permission(chosen['path'])
        for line in (text or '').splitlines():
            print("  " + line)
        if not ok:
            print("  ✘ 探测失败：%s" % text)
            return None
    print("  下次播放生效；usb on 会确保它是独占目标。")
    return None

# ================= 新增：输出通道（AudioTrack / 系统默认） =================
@command('audio',
         'audio [system|audiotrack|usb] : 输出通道（三者互斥）；ao/buffer/perf/resample/rate 仍可用',
         aliases=('输出', 'audiotrack'), group='set')
def cmd_audio(ctx, args):
    from utils import output
    from utils import usbdac

    from utils import route as _route

    sub = (args[0].strip().lower() if args else '')
    # ---- 三种输出通道（互斥，统一存在 settings.output_route）----
    if sub in ('system', '系统', 'default', '0'):
        ok, msg = _route.set_route(_route.ROUTE_SYSTEM, ctx)
        print(("✔ " if ok else "✘ ") + msg)
        return None
    if sub in ('usb', '独占', '3'):
        ok, msg = _route.set_route(_route.ROUTE_USB, ctx)
        print(("✔ " if ok else "✘ ") + msg)
        return None
    if sub in ('on', 'aaudio', 'audiotrack', '开', '1', '2'):
        ok, msg = _route.set_route(_route.ROUTE_AUDIOTRACK, ctx)
        if not ok:
            print("✘ " + msg)
            return None
        output.set_mode(output.MODE_AUDIOTRACK)
        print("✔ " + msg)      # msg 里可能带"USB 独占已彻底收干净"的细节
        return None
    if sub in ('off', 'auto', '关'):
        ok, msg = _route.set_route(_route.ROUTE_SYSTEM, ctx)
        print(("✔ " if ok else "✘ ") + msg)
        return None
    if sub in ('', '状态'):
        d = _route.describe()
        print()
        print("=" * 58)
        print("🔀 输出通道（三者互斥）")
        print("=" * 58)
        for key in (_route.ROUTE_SYSTEM, _route.ROUTE_AUDIOTRACK, _route.ROUTE_USB):
            mark = '▶' if key == d['want'] else ' '
            avail = '' if key in d['available'] else '   （本平台没有）'
            note = ''
            if key == _route.ROUTE_USB:
                note = '　需要 usb on 授权'
            elif key == _route.ROUTE_AUDIOTRACK:
                note = '　Android 专有（低处理参数）'
            print(" %s %-26s %s%s" % (mark, _route.LABELS[key], key, avail))
            if note:
                print("       %s" % note.strip())
        print("-" * 58)
        print("  实际生效 : %s%s" % (_route.LABELS[d['effective']],
                                    ('（' + d['why'] + '）') if d['why'] else ''))
        print("  平台     : %s" % d['platform'])
        print("-" * 58)
        print("  切换：audio system | audio audiotrack | audio usb")
        print("  另：audio ao / buffer / perf / resample / rate 仍可用")
        print("=" * 58)
        print()
        return None
    elif sub in ('buffer', '缓冲'):
        cur = output.get_audio_buffer()
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val:
            try:
                sec = float(val)
            except ValueError:
                print("用法: set-audio buffer 0.5   （秒，0 = 不设置）")
                return None
            v = output.set_audio_buffer(sec)
            print(f"✔ 音频缓冲 {v:.2f} s")
            if v == 0:
                print("  已关闭额外缓冲（回到 mpv 默认 0.2s）")
            else:
                print("  越大越不容易断续，代价是暂停/切歌响应稍慢")
        else:
            print(f"  当前音频缓冲: {cur:.2f} s")
            print("  用法: set-audio buffer 0.5 | 1 | 2 | 0")
            print("  断续明显时先试 1.0 或 2.0")
        return None
    elif sub in ('ao', '后端'):
        cur = output.get_ao()
        val = (args[1].strip().lower() if len(args) > 1 else '')
        names = ('auto', 'aaudio', 'opensles', 'pulse', 'alsa')
        if val in names:
            output.set_ao(val)
            print(f"✔ 音频后端 = {val}")
            if val == 'auto':
                print("  不加 --ao，让 mpv 自己挑（最稳，推荐先用这个）")
            else:
                print("  下次播放生效；如果更断续就换一个再试")
        else:
            print(f"  当前音频后端: {cur}")
            print("  用法: set-audio ao auto | aaudio | opensles | pulse | alsa")
            print("  建议顺序: auto → opensles → aaudio（哪个不断用哪个）")
        return None
    elif sub in ('perf', '延迟', 'latency'):
        cur = output.get_perf()
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('low', '低', 'low-latency'):
            print('✔ 性能模式 = low-latency（延迟低，但缓冲更小、更容易断续）')
            output.set_perf('low-latency')
        elif val in ('none', 'normal', '普通', '稳'):
            print('✔ 性能模式 = none（默认，缓冲更稳）')
            output.set_perf('none')
        elif val in ('power', '省电', 'power-saving'):
            print('✔ 性能模式 = power-saving')
            output.set_perf('power-saving')
        else:
            print(f"  当前性能模式: {cur}")
            print("  用法: set-audio perf low | normal | power")
        return None
    elif sub in ('resample', '重采样'):
        val = (args[1].strip() if len(args) > 1 else '')
        if not val:
            print("  重采样截止比率: %d%%（1~99，越大保留越多高频，也越容易带镜像）"
                  % usbdac.get_resample_cutoff())
            print("  用法: set-audio resample 95")
            return None
        try:
            pct = int(val.rstrip('%'))
        except ValueError:
            print("  ✘ 要给 1~99 的整数，例如 set-audio resample 95")
            return None
        if not (1 <= pct <= 99):
            print("  ✘ 超出范围（1~99）。100% 会撞到奈奎斯特，所以封顶 99")
            return None
        v = usbdac.set_resample_cutoff(pct)
        print("✔ 重采样截止比率 = %d%%（存进 user_data/progress.json）" % v)
        print("  只在需要重采样时生效：重采样器 soxr，截止 %d%% 会再加一级低通" % v)
        return None

    elif sub in ('rate', '采样率'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开', 'force'):
            output.set_force_rate(True)
            print('✔ 完美输出时强制按源采样率开流（部分机型会因此断续）')
        elif val in ('off', '关'):
            output.set_force_rate(False)
            print('✔ 不再强制源采样率（交给系统/HAL 决定）')
        else:
            print(f"  强制源采样率: {'开' if output.get_force_rate() else '关'}")
            print("  用法: set-audio rate on | off")
        return None

    ok, why = output.aaudio_available()
    print()
    print("=" * 55)
    print("🔈 输出通道")
    print("=" * 55)
    print(f"  当前 : {output.mode_note()}")
    for line in output.detail_lines()[1:]:
        print(f"  {line}")
    if ok:
        print("  说明 : --ao=aaudio + 性能模式，走 Android 的 AudioTrack/AAudio，")
        print("         播放器自己不做重采样/上混。可调：")
        print("           set-audio perf normal|low     性能模式（low 更易断续）")
        print("           set-audio rate on|off         完美输出时是否强制源采样率")
    else:
        print(f"  ⚠️ {why}")
    print("  切换 : set-audio on（AudioTrack） / set-audio off（系统默认）")
    print("=" * 55)
    print()
    return None


# ================= 新增：极致完美输出 / 音量（与 usb 同级，group=set） =================
@command('volkeys',
         'volkeys        : 音量键桥（volkeys | on/off | notify on/off | boost 10）',
         group='set')
def cmd_volkeys(ctx, args):
    """A+B 混合音量：A=轮询系统音量（音量键），B=通知栏按钮。"""
    from utils import volkeys, usbdac

    sub = (args[0].strip().lower() if args else '')

    if sub in ('on', '开'):
        volkeys.set_pref('poll', True)
        _restart_bridge(ctx)
        print("✔ 已开启音量键桥：按音量键会同步到播放器音量（延迟约 0.4~1.0 秒）")
        return None
    if sub in ('off', '关'):
        volkeys.set_pref('poll', False)
        volkeys.set_pref('notify', False)
        _stop_bridge(ctx)
        print("✔ 已关闭音量键桥（vol 命令照常可用）")
        return None
    if sub in ('notify', '通知'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开'):
            volkeys.set_pref('notify', True)
            _restart_bridge(ctx)
            print("✔ 已在通知栏挂出音量按钮（-2% / +2% / 静音，常驻）")
            print("  点一下立刻生效，锁屏/别的 App 前台也能按")
            return None
        if val in ('off', '关'):
            volkeys.set_pref('notify', False)
            _restart_bridge(ctx)
            print("✔ 已撤掉通知栏音量按钮")
            return None
        cur = '开' if volkeys.get_prefs().get('notify') else '关'
        print("  通知栏音量按钮：%s" % cur)
        print("  用法：volkeys notify on | volkeys notify off")
        return None
    if sub in ('nls', '通知使用权页', 'authorize'):
        from utils import volkeys as _vk
        print("  Termux:API 需要「通知使用权」才能让播放器读通知列表")
        print("  （它和\"允许通知\"是两个不同权限；不开的话每次读列表都会让 API 弹一条错误通知）")
        print("  3 秒后自动打开设置页，进去把 Termux:API 打开就行…")
        ok = _vk.open_notification_access(print, delay=3.0)
        if not ok:
            print("  ✘ 自动打开失败，请手动：设置 → 通知使用权/特殊应用权限 → Termux:API → 允许")
        else:
            print("  ✔ 已请求打开设置页；开好后 volkeys notify on 恢复精确自检")
        return None

    if sub in ('notifyvol', '通知音量', 'volbtn'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开'):
            volkeys.set_pref('notify_vol', True)
            _restart_bridge(ctx)
            print("✔ 通知里会显示「音量 -2% / +2%」那一页（仅独占输出时出现）")
            return None
        if val in ('off', '关'):
            volkeys.set_pref('notify_vol', False)
            _restart_bridge(ctx)
            print("✔ 已关闭通知里的音量按钮（其余按钮不受影响）")
            return None
        cur = '开' if volkeys.get_prefs().get('notify_vol') else '关'
        print("  通知音量按钮：%s" % cur)
        print("  用法：volkeys notifyvol on | volkeys notifyvol off")
        return None

    if sub in ('access', '通知权限', 'nlsperm'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开'):
            volkeys.set_pref('notify_access', True)
            _restart_bridge(ctx)
            print("✔ 允许使用「通知使用权」相关接口（读取通知列表 / 精确自检）")
            print("  没授权时可能会看到一条 Termux:API 的错误通知")
            return None
        if val in ('off', '关'):
            volkeys.set_pref('notify_access', False)
            _restart_bridge(ctx)
            print("✔ 已关闭「通知使用权」相关接口：")
            print("  · 不再调用 termux-notification-list（未授权时也就不会弹 API 错误通知）")
            print("  · 通知常驻改为每 5 分钟盲补发一次")
            return None
        cur = '开' if volkeys.get_prefs().get('notify_access') else '关'
        print("  使用通知权限：%s" % cur)
        print("  用法：volkeys access on | volkeys access off")
        print("  关掉之后完全不碰需要\"通知使用权\"的接口，未授权也不会报错")
        return None

    if sub in ('pin', '常驻'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开'):
            volkeys.set_pref('pin', True)
            _restart_bridge(ctx)
            print("✔ 通知常驻已开：暂停久了通知也不会被系统清掉（每 60 秒自检一次，没了就补发）")
            print("  通知优先级同时从 low 提到 default —— low 的常驻通知更容易被 ROM 清理")
            return None
        if val in ('off', '关'):
            volkeys.set_pref('pin', False)
            _restart_bridge(ctx)
            print("✔ 通知常驻已关（被系统清掉就清掉了，下次有操作才重新出现）")
            return None
        cur = '开' if volkeys.get_prefs().get('pin') else '关'
        print("  通知常驻：%s" % cur)
        print("  用法：volkeys pin on | volkeys pin off")
        return None

    if sub in ('boost', '补偿'):
        val = (args[1].strip() if len(args) > 1 else '')
        if not val:
            print("  硬件音量响度补偿：+%d%%" % usbdac.get_vol_boost())
            print("  用法：volkeys boost 10   （0~40，0 = 关闭补偿）")
            print("  只影响硬件音量下发的百分比；软件音量和系统输出不受影响；下一首生效")
            return None
        try:
            v = int(float(val))
        except ValueError:
            print("✘ 要写数字，例如 volkeys boost 10")
            return None
        v = usbdac.set_vol_boost(v)
        print("✔ 硬件音量响度补偿 = +%d%%（下一首生效）" % v)
        try:
            _pct = usbdac.volume_percent()
            if getattr(ctx, 'player', None) is not None \
                    and getattr(ctx.player, 'usb', None) is not None:
                ctx.player.set_volume(_pct)
                print("  已按新补偿实时重发一次：%d%%" % _pct)
        except Exception:
            pass
        return None

    prefs = volkeys.get_prefs()
    print()
    print("=" * 58)
    print("🎚 音量键桥（A+B 混合）")
    print("=" * 58)
    print("  轮询系统音量 : %s（按音量键 → 播放器，延迟 0.4~1.0s）"
          % ('开' if prefs.get('poll') else '关'))
    print("  通知栏按钮   : %s（-2%% / +2%% / 静音，点了立刻生效）"
          % ('开' if prefs.get('notify') else '关'))
    print("  通知常驻     : %s（暂停久了被系统清理会自动补发）"
          % ('开' if prefs.get('pin') else '关'))
    print("  通知音量按钮 : %s（通知里那一页 音量-2%%/+2%%，仅独占时出现）"
          % ('开' if prefs.get('notify_vol', True) else '关'))
    print("  通知使用权接口: %s（关掉就不读通知列表，未授权也不会报错）"
          % ('开' if prefs.get('notify_access', True) else '关'))
    print("  响度补偿     : +%d%%（只作用于硬件音量）" % usbdac.get_vol_boost())
    br = getattr(ctx, 'volbridge', None)
    print("  运行状态     : %s" % (br.status_line() if br is not None else '未启动'))
    print("-" * 58)
    print("  volkeys on / off          开关轮询（音量键）")
    print("  volkeys notify on / off   开关通知栏按钮")
    print("  volkeys notifyvol on/off 通知里的音量按钮开关")
    print("  volkeys access on/off    是否使用「通知使用权」接口（关=不读通知列表）")
    print("  volkeys nls              引导打开「通知使用权」（Termux:API 读通知列表需要）")
    print("  volkeys pin on / off      通知常驻（暂停久了也不会消失）")
    print("  volkeys boost 10          硬件音量响度补偿（0~40）")
    print("=" * 58)
    print()
    return None


def _stop_bridge(ctx):
    try:
        if getattr(ctx, 'volbridge', None) is not None:
            ctx.volbridge.stop()
            ctx.volbridge = None
        # 桥停了 => 音量重新由播放器自己（mpv）管
        if getattr(ctx, 'player', None) is not None:
            ctx.player._bridge_active = False
            ctx.player._external_volume = False
    except Exception:
        pass


def _restart_bridge(ctx):
    """改完开关立刻生效，不用重开播放器。"""
    _stop_bridge(ctx)
    try:
        from core.engine import _start_volbridge
        ctx.volbridge = _start_volbridge(ctx)
    except Exception:
        ctx.volbridge = None


@command('perfect', 'perfect (pure)  : 极致完美输出：位深按设备能力顶格，采样率优先跟随源（再输一次关闭）',
         aliases=('pure', 'hifi', '极致'), group='set')
def cmd_perfect(ctx, args):
    from utils import usbdac

    cur = usbdac.perfect_enabled()
    sub = (args[0].lower() if args else '')
    if sub in ('on', '开', 'true', '1'):
        new = True
    elif sub in ('off', '关', 'false', '0'):
        new = False
    else:
        new = not cur
    usbdac.set_perfect(new)

    ok_plat, why_plat = usbdac.usb_supported()
    print()
    print("=" * 55)
    if new and not ok_plat:
        print("💎 极致完美输出：已记录为开启，但当前平台用不上")
        print(f"   原因：{why_plat}")
        print("   它只在 Termux + usb on（USB 独占）时真正起作用")
        print("=" * 55)
        print()
        return None
    if new:
        print("💎 极致完美输出：已开启（已存入 user_data/dac_profiles.json，下次启动仍然有效）")
        print("-" * 55)
        print("  采样率   : 强制用音频文件自己的采样率，绝不重采样")
        print("  比特率   : 跟着源文件走，不压缩、不重编码")
        print("  精度     : 内部按 float32 计算，送出 32 bit，中间不截断")
        print("  处理     : 不加均衡、不做动态、不做抖动、不混音")
        print("  生效范围 : AudioTrack/AAudio（默认）与 USB 独占（实验性）都生效")
        try:
            from utils import output as _out
            if _out.is_audiotrack():
                print("  平台参数 : --ao=aaudio --aaudio-performance-mode=low-latency")
                print("             --audio-format=float（AAudio 原生 float32，不做 s16 往返）")
                print("             --audio-samplerate=<源采样率>（能否真按源开流看 HAL）")
                print("             播放器自己不做重采样/上混，其余交给 Android")
        except Exception:
            pass
        prof = usbdac.get_profile()
        caps = []
        for bits in (16, 24, 32):
            a = usbdac._alt_of(prof, bits) if prof else None
            if not a:
                continue
            mps = a.get('mps') or 0
            top = (mps * 1000) // (2 * (bits // 8)) if mps else 0
            if top:
                caps.append('%dbit 最高 %s' % (bits, ('%.1f kHz' % (top / 1000.0)).rstrip('0').rstrip('.')))
        if caps:
            print("  实际能力 : " + ' / '.join(caps))
            print("             44.1kHz、48kHz 都是原生直送（44.1k 按 44/45 帧交替分包，不重采样）")
            print("             更高的 88.2k/96k 超出端点单包容量，会明确提示并降级，绝不偷偷重采样")
        else:
            print("  注意     : 44.1kHz/48kHz 原生直送；更高的采样率受端点容量限制")
    else:
        print("💎 极致完美输出：已关闭（回到普通独占模式：位深跟源走，超范围回落 48k）")
    print("=" * 55)
    print()
    return None


@command('vol', 'vol [0-100|+|/|hw|sw] : 音量（硬件音量 50 刻度 / 软件音量）',
         aliases=('volume', 'v'), group='set')
def cmd_vol(ctx, args):
    from utils import usbdac

    mode = usbdac.get_volume_mode()
    step = usbdac.get_volume_step()
    sub = (args[0].strip().lower() if args else '')
    # 实际生效的方式（存的是偏好，不一定用得上）：
    #   拔了耳机 / 没开独占 / 设备没有音量单元 -> 一律按软件音量算
    live_usb = (ctx.player is not None and getattr(ctx.player, 'usb', None) is not None)
    eff = usbdac.volume_mode_effective(live_usb=live_usb)

    # ---- 切换音量控制方式 ----
    if sub in ('hw', '硬件', 'hardware'):
        from utils import exclusive
        usbdac.set_volume_mode('hw')
        eff2 = usbdac.volume_mode_effective(live_usb=live_usb)
        if not live_usb:
            print("⚠️ 当前没有在跑 USB 独占，硬件音量用不上；")
            print("   已保留为硬件音量模式，但在独占生效前音量仍由软件音量控制。")
            print("   （日常听歌建议 vol sw）")
        if eff2 == 'sw':
            try:
                prof = usbdac.get_profile()
                hv = prof.get('has_volume')
            except Exception:
                hv = None
            if hv is False:
                print("⚠️ 这枚设备的拓扑里没有音量单元（还没探测过就是按\"没有\"算）：")
                print("   实际输出会按软件音量走。想要真硬件音量：插好小尾巴后先跑")
                print("   set-usb probe 探测一次（会记下 Feature Unit），再 usb on。")
        ok_hw, why_hw = exclusive.hw_volume_supported()
        if not ok_hw:
            print(f"⚠️ 已记录为硬件音量，但{why_hw}")
            print("   （设置已保存；vol sw 可切回软件音量）")
            return None
        if exclusive.detect_backend() == 'wasapi':
            print("✔ 音量改为【硬件音量】：Windows 端点音量（pycaw，直接调系统主音量）")
            print("   ⚠️ WASAPI 独占会绕过 Windows 音频引擎，部分声卡此时端点音量可能不起作用；")
            print("      如果调了没反应，用 vol sw 改走软件音量。")
            return None
        print("✔ 音量改为【硬件音量】：直接调设备的 UAC2 Feature Unit，")
        print("   一共 50 个刻度（每格 2%），不经过任何软件衰减，也不损失精度。")
        if ctx.player is not None and getattr(ctx.player, 'usb', None) is not None:
            pct = usbdac.volume_percent()
            if ctx.player.set_volume(pct):
                print(f"   已实时生效：{pct}%")
            else:
                print("   ⚠️ 这个设备没有硬件音量（或不支持热改），建议改用 vol sw")
        print("   注意：硬件音量会被系统音量键共享，系统音量调到 0 时仍然没声。")
        return None

    if sub in ('sw', '软件', 'software'):
        usbdac.set_volume_mode('sw')
        print("✔ 音量改为【软件音量】：在 ffmpeg 里用 float 做增益，")
        print("   优点是一定能用、能精确到小数级；缺点是极致完美输出下也算一次处理。")
        print("   改动在当前这首播完后的下一首生效。")
        return None

    # ---- 调音量 ----
    if sub in ('+', '++', 'up'):
        step = usbdac.set_volume_step(step + 1)
        changed = True
    elif sub in ('-', '--', 'down'):
        step = usbdac.set_volume_step(step - 1)
        changed = True
    elif sub:
        try:
            want = float(sub)
        except ValueError:
            print("用法：vol 60 / vol + / vol - / vol hw / vol sw")
            return None
        want = max(0.0, min(100.0, want))
        step = usbdac.set_volume_step(int(round(want / 2.0)))
        changed = True
    else:
        changed = False

    pct = usbdac.volume_percent(step)
    applied = None
    if changed and ctx.player is not None:
        try:
            applied = ctx.player.set_volume(pct)
        except Exception:
            applied = None

    print()
    print("=" * 55)
    print(f"🔊 音量：{pct}%   （刻度 {step}/50，每格 2%）")
    if eff == 'hw':
        ctl = '硬件音量（UAC2 零点衰减，仅 USB 独占时有效）'
    elif mode == 'hw':
        ctl = usbdac.volume_mode_note(live_usb)
    else:
        ctl = '软件音量（mpv 实时音量 / USB 独占时走 ffmpeg float 增益）'
    print(f"   控制方式：{ctl}")
    try:
        _boost = usbdac.get_vol_boost()
        if _boost and eff == 'hw':
            print("   响度补偿：+%d%%（硬件音量下发时整体抬高，volkeys boost 可调）" % _boost)
    except Exception:
        pass
    try:
        br = getattr(ctx, 'volbridge', None)
        if br is not None:
            print("   音量键   : %s" % br.status_line())
    except Exception:
        pass
    if mode == 'hw' and eff == 'sw':
        print("   说明：偏好仍是硬件音量，但现在用不上 —— 已经自动按软件音量调，")
        print("         插上小尾巴并 usb on 之后会自动回到硬件音量。")
    if changed:
        # 主动改音量：同步给系统（OSD 数值对得上），并让桥把"当前音量"更新过来
        try:
            br = getattr(ctx, 'volbridge', None)
            if br is not None:
                br.write_system(pct)
                br.note_applied(pct)      # ← 不同步这里，通知会一直显示旧值，
                                          #   按一下通知按钮就会先跳回旧值再加减
        except Exception:
            pass
        if applied:
            print("   已实时生效 ✔")
        else:
            print("   下次播放生效（当前没有可实时控制的播放进程）")
            if eff == 'hw':
                print("   提示：硬件音量只在 USB 独占真正跑起来时才有意义，")
                print("         平时请用 vol sw（走 mpv 实时音量）")
    print("=" * 55)
    print()
    return None

# ================= 新增：USB 音频检测 / 独占输出（可选） =================
import sys


@command('log', 'log            : 日志采集（log | log start | log stop | log usb 60 | log clean）', group='sys')
def cmd_log(ctx, args):
    """现场采集：start 开始记录，复现问题后 stop，再用 report 打包上传。"""
    from utils import diag

    sub = (args[0].lower() if args else '')
    if sub in ('start', '开始', 'on'):
        ok, info = diag.start_collection()
        if ok:
            print("✔ 已开始采集日志")
            print("   文件：%s" % info)
            print("   现在去复现问题；复现完输入 log stop，再输入 report 打包上传")
        else:
            print("  已经在采集中：%s" % info)
        return None

    if sub in ('stop', '结束', 'off'):
        ok, path = diag.stop_collection()
        if ok:
            print("✔ 已结束采集")
            print("   采集文件：%s" % path)
            print("   下一步：输入 report 生成可上传的诊断包")
        else:
            print("  当前没有在采集")
        return None

    if sub in ('archive', '归档', '摘要'):
        from utils import logarch
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('now', '立即', 'run'):
            ok, note, details = logarch.archive_once(force=True)
            print("✔ %s" % note)
            for name, r in details:
                if isinstance(r, dict):
                    print("  %-22s 归档 %d 行 / 丢弃正常 %d 行 / 摘要 %d 条 / 保留 %d 行"
                          % (name, r.get('archived', 0), r.get('dropped', 0),
                             r.get('digest', 0), r.get('kept', 0)))
                else:
                    print("  %-22s %s" % (name, r))
            return None
        if val in ('days', '天数') and len(args) > 2:
            d = logarch.set_keep_days(args[2])
            print("✔ 保留天数 = %d 天（更早的日志会被整理成摘要）" % d)
            return None
        info = logarch.summary()
        st = info['state']
        print()
        print("=" * 60)
        print("🗂 日志归档（超过 %d 天的日志 → 每日摘要）" % info['keep_days'])
        print("=" * 60)
        print("  目录     : %s" % info['dir'])
        print("  上次整理 : 第 %s 天（%s）"
              % (st.get('last_run_day', '-'), st.get('updated', '-')))
        if info['files']:
            print("  摘要文件 :")
            for name, size in info['files']:
                print("    %-28s %.1f KB" % (name, size / 1024.0))
        else:
            print("  摘要文件 : 还没有")
        print("-" * 60)
        print("  规则：只留事件（警告/恢复/自愈/错误…）+ 起止时间 + 次数；")
        print("        正常心跳直接丢弃；被整理的行从原文件里删掉")
        print("  sys-log archive now      立刻整理一次")
        print("  sys-log archive days 5   改成保留 5 天")
        print("=" * 60)
        print()
        return None

    if sub in ('clean', '清理', '清除'):
        # 日志清理：删过期文件 / 全部清空 / 只清摘要归档 / 只预览
        # 逻辑全在 utils/logclean.py（跨平台，Windows 占用就退化成清空内容）
        from utils import logclean
        everything = False
        archive_only = False
        dry = False
        days = None
        for word in args[1:]:
            w = word.strip().lower()
            if w in ('all', '-a', '全部', '清空', '*'):
                everything = True
            elif w in ('archive', '归档', '摘要'):
                archive_only = True
            elif w in ('dry', '-n', '--dry-run', 'dryrun', '预览', 'test'):
                dry = True
            elif w.isdigit():
                days = max(1, min(365, int(w)))
            elif w:
                print("用法：log clean | log clean 7 | log clean all | "
                      "log clean archive | log clean dry")
                return None
        rep = logclean.clean(everything=everything, archive_only=archive_only,
                             days=days, dry=dry)
        logclean.print_report(rep)
        return None

    if sub in ('sink', '外设日志', '压缩'):
        from utils import usbdac as _u
        _lp = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           'logs', 'usb_sink.log')
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('pack', '压缩', 'gz'):
            ok = _u.pack_log(_lp)
            gz = _lp + '.1.gz'
            print("✔ 已压缩" if ok else "  当前日志是空的，不用压缩")
            if ok and os.path.exists(gz):
                print("  %s（%.0f KB）" % (gz, os.path.getsize(gz) / 1024.0))
            return None
        if val in ('0', '1', '2'):
            lv = _u.set_log_level(int(val))
            desc = {0: '只在异常/恢复时写（最安静，适合挂机）',
                    1: '默认：健康时 5 秒一行，异常时每秒（推荐）',
                    2: '调试：每秒都写（旧行为，费空间）'}[lv]
            print("✔ usb_sink.log 详细级别 = %d（%s）" % (lv, desc))
            print("  下一首生效")
            return None
        size = os.path.getsize(_lp) if os.path.exists(_lp) else 0
        gz = _lp + '.1.gz'
        gzsize = os.path.getsize(gz) if os.path.exists(gz) else 0
        lv = _u.get_log_level()
        print()
        print("=" * 55)
        print("🗜 usb_sink.log（独占输出日志）")
        print("=" * 55)
        print("  当前大小 : %.0f KB" % (size / 1024.0))
        print("  压缩存档 : %s" % (("%.0f KB（%s）" % (gzsize / 1024.0, os.path.basename(gz)))
                                   if gzsize else '无'))
        print("  详细级别 : %d（%s）" % (lv, {0: '只记异常', 1: '健康 5 秒一行',
                                             2: '每秒全量'}.get(lv, '')))
        print("-" * 55)
        print("  sys-log sink 0|1|2   改详细级别（下一首生效）")
        print("  sys-log sink pack    立刻把当前日志压成 .1.gz")
        print("  说明：超过 2MB 会自动压缩滚动（文本压缩率一般 8~15 倍），")
        print("        只保留最近一份存档，内容一条不少")
        print("=" * 55)
        print()
        return None

    if sub in ('usb', '独占'):
        # usb_sink.log 一直是"每首歌一段"的追加日志，没被取消
        import os as _os
        root = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        path = _os.path.join(root, 'logs', 'usb_sink.log')
        n = 40
        if len(args) > 1:
            try:
                n = max(5, min(400, int(args[1])))
            except ValueError:
                pass
        try:
            print("  文件：%s（%.1f KB）" % (path, _os.path.getsize(path) / 1024.0))
            print("  " + "-" * 55)
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                for line in f.readlines()[-n:]:
                    print("  " + line.rstrip())
        except Exception as exc:
            print("  ✘ 读取失败：%s" % exc)
        return None

    if sub in ('breaker', '熔断'):
        from utils import logguard
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('off', '0', '关'):
            logguard.set_policy(window=0)
            print("✔ 日志熔断已关闭（同一内容重复也会照写，慎用）")
            return None
        if val in ('on', '开'):
            logguard.set_policy(window=60, burst=3)
            print("✔ 日志熔断 = 开（窗口 60 秒，允许连写 3 次）")
            return None
        if val:
            try:
                sec = float(val)
            except ValueError:
                print("✘ 用法：log breaker 30 / log breaker off / log breaker 60 5")
                return None
            burst = None
            if len(args) > 2:
                try:
                    burst = int(args[2])
                except ValueError:
                    burst = None
            patch = logguard.set_policy(window=sec, burst=burst)
            print("✔ 日志熔断窗口 = %.0f 秒%s"
                  % (patch.get('log_breaker_window', sec),
                     ('，允许连写 %d 次' % patch['log_breaker_burst'])
                     if 'log_breaker_burst' in patch else ''))
            return None
        print()
        print("=" * 55)
        print("🔌 日志熔断（同一内容在窗口内重复就不再写盘）")
        print("=" * 55)
        for _n in ('errors', 'events', 'engine'):
            logguard.get(_n)          # 先把三个通道建出来，否则面板是空的
        print("  当前策略：窗口 %.0f 秒 / 允许连写 %d 次"
              % (logguard.default_window(), logguard.default_burst()))
        for st in logguard.all_stats():
            print("  %-7s 窗口 %3.0fs  允许 %3d 次  压掉 %d 条 / 熔断 %d 组"
                  % (st['name'], st['window'], st['burst'],
                     st['suppressed'], st['muted_groups']))
            for desc, total, muted in logguard.get(st['name']).top(2):
                if total > st['burst'] or muted:
                    print("           刷得最凶：%s → 累计 %d 次" % (desc, total))
        print("-" * 55)
        print("  第一次出现一定写；内容变了也一定写；熔断结束后补一行汇总")
        print("  调整：log breaker 30   /   log breaker 60 5   /   log breaker off")
        print("=" * 55)
        print()
        return None

    if sub in ('open', 'dir', '目录'):
        from utils import diag as _d
        print("  日志目录：%s" % _d.LOG_DIR)
        try:
            import os as _os
            for name in sorted(_os.listdir(_d.LOG_DIR))[-8:]:
                print("   %s" % name)
        except Exception:
            pass
        return None

    # 状态
    from utils import diag as _d
    print()
    print("📝 日志采集")
    print("=" * 55)
    print("  状态   : %s" % ('采集中' if _d.collection_active() else '未开启'))
    if _d.collection_active():
        print("  文件   : %s" % _d.collection_path())
    print("  会话日志: %s" % _d.LOG_DIR)
    print("  错误记录: %s" % _d.ERROR_FILE)
    print("  记录内容: 用户命令、起播/切歌、USB 接管与收尾、音量、异常堆栈")
    print("-" * 55)
    print("  log start   开始采集（复现问题前打开）")
    print("  log stop    结束采集")
    print("  log usb 60  看 usb_sink.log 最近 60 行（每首歌一段，长期保留）")
    print("  log clean   清理过期日志（log clean all 全清 / log clean dry 只预览）")
    print("  report      打包成 zip（含摘要/时间线/错误/配置，自动脱敏）")
    print("=" * 55)
    print()
    return None


@command('report', 'report         : 生成诊断包（zip，可直接贴到 issue）', group='sys')
def cmd_report(ctx, args):
    from utils import diag

    note = ' '.join(args).strip() if args else ''
    print("  正在打包…（含摘要、时间线、错误、最近日志、脱敏配置）")
    path, summary = diag.build_report(extra_note=note)
    if not path:
        print("  ✘ %s" % summary)
        return None
    print()
    print("✔ 诊断包已生成：%s" % path)
    print("=" * 60)
    print(summary)
    print("=" * 60)
    print("  上传方式：把这个 zip 拖到 GitHub issue，再把上面这段摘要粘进去")
    print("  提示：包里是日志与设置（路径已脱敏），不含音频文件内容")
    return None


@command('media',
         'media          : 媒体类型（media | media video on|off）\n'
         '                 默认只收音频；打开 video 后 rescan/refresh/启动扫描都会连视频一起收',
         aliases=('媒体',), group='set')
def cmd_media(ctx, args):
    """媒体库收不收视频（全局开关，默认关）。"""
    from utils import storage as _st

    sub = (args[0].strip().lower() if args else '')
    if sub in ('video', '视频', 'v'):
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val in ('on', '开', 'true', '1', 'yes'):
            _st.set_video_scan(True)
            print("✔ 已开启视频扫描：之后的 rescan / refresh / 启动扫描会把视频也收进媒体库")
            print("  （视频按普通曲目对待，能不能出声取决于 mpv 的音频解码；只想要音频就关回去）")
            print("  已有列表不会自动补——想让当前库立刻收视频：rescan 或 refresh")
            return None
        if val in ('off', '关', 'false', '0', 'no'):
            _st.set_video_scan(False)
            print("✔ 已关闭视频扫描：之后只收音频")
            print("  已经收进列表的视频不会自动移除；要清掉可以 sys-prune（只减不增）")
            return None
        cur = '开' if _st.video_scan_enabled() else '关'
        print(f"  当前视频扫描: {cur}")
        print("  用法: media video on | media video off")
        return None

    cur = '开' if _st.video_scan_enabled() else '关'
    print()
    print("=" * 55)
    print("🎬 媒体类型")
    print("=" * 55)
    print(f"  视频扫描: {cur}（默认关）")
    print("  关的时候媒体库只收音频；开的时候 rescan / refresh / 启动扫描都连视频一起收")
    print("  改法: media video on | media video off")
    print("=" * 55)
    print()
    return None


@command('cache', 'cache          : 扫描缓存（cache | list | clear [all] | rebuild）', group='set')
def cmd_cache(ctx, args):
    """扫描缓存 v2：按平台+设备+扫描根分组，跨平台互不覆盖。"""
    from utils import scancache

    sub = (args[0].lower() if args else '')
    roots = getattr(ctx, 'scan_roots', None)

    if sub in ('list', '-l', '列表'):
        info = scancache.info(roots)
        dev = info['device']
        print()
        print("📦 扫描缓存（user_data/scan_cache.json）")
        print("=" * 62)
        print("  本机 : %s %s %s（fingerprint %s）"
              % (dev.get('platform'), dev.get('manufacturer'),
                 dev.get('model') or dev.get('device'),
                 dev.get('fingerprint_hash') or '-'))
        print("  存储 : %.1f GB"
              % (int(dev.get('storage_bytes') or 0) / (1024.0 ** 3)))
        print("-" * 62)
        if not info['entries']:
            print("  （还没有缓存）")
        for e in info['entries']:
            mark = ' ←当前' if e['key'] == info['current_key'] else ''
            print("  %s%s" % (e['key'], mark))
            print("       %s 首 / 建于 %s" % (e.get('count'), e.get('created') or '未知'))
        if info['legacy']:
            print("  （legacy：旧版数组仍保留在文件里，不再使用）")
        print("=" * 62)
        print("  cache clear 清当前 / cache clear all 清全部 / cache rebuild 重扫")
        print()
        return None

    if sub in ('clear', '清理', '清空'):
        every = any(x in ('all', '-a', '全部') for x in args[1:])
        n = scancache.clear(roots, everything=every)
        if n:
            print("✔ 已清除 %s（%d 份）" % ('全部缓存' if every else '当前设备的缓存', n))
        else:
            print("  没有可清的缓存")
        return None

    if sub in ('rebuild', '重建', 'rescan'):
        try:
            scancache.clear(roots)
        except Exception:
            pass
        print("✔ 已清掉当前缓存，下次启动会重新扫描（也可以现在按 rescan）")
        return None

    # 不带参数：概览
    info = scancache.info(roots)
    cur = [e for e in info['entries'] if e['key'] == info['current_key']]
    print()
    print("📦 扫描缓存")
    print("=" * 55)
    print("  本机   : %s %s" % (info['device'].get('platform'),
                                info['device'].get('model') or info['device'].get('device') or ''))
    print("  当前键 : %s" % info['current_key'])
    if cur:
        print("  命中   : %s 首，建于 %s" % (cur[0].get('count'), cur[0].get('created')))
    else:
        print("  命中   : 无（下次启动会重新扫描）")
    print("  总份数 : %d" % len(info['entries']))
    if info['legacy']:
        print("  旧数据 : 保留在 legacy 字段")
    print("=" * 55)
    print("  cache list / cache clear / cache clear all / cache rebuild")
    print()
    return None


@command('usb', 'usb            : USB 独占输出（开关 / 预热 / 发包档位 / 缓冲）', group='set')
def cmd_usb(ctx, args):
    from utils import usbdac

    sub = args[0].lower() if args else ''

    # ---------- 无参数：完整说明 ----------
    if sub in ('', 'info', 'help', '?'):
        cur_lv = usbdac.get_micro_level()
        d = usbdac.micro_level_info(cur_lv)
        cur_rate = usbdac.get_rate_lock()
        print()
        print("=" * 62)
        print("🎧 USB 独占输出")
        print("=" * 62)
        _en = usbdac.load_config().get('enabled')
        _armed = usbdac.usb_armed()
        if _en and _armed:
            _stx = '已开启（本次运行已授权，播放时真独占）'
        elif _en:
            _stx = '设置已保存，但本次运行还没开启 —— 输入 usb on 手动开启'
        else:
            _stx = '未开启'
        print("  状态   : %s" % _stx)
        try:
            from utils import exclusive as _ex
            _bk = _ex.detect_backend()
            print("  后端   : %s" % _ex.backend_note(_bk))
        except Exception:
            _bk = 'termux'
        if _bk != 'termux':
            print("  说明   : 微帧档位 / URB / 提前量 / force 抢占 / 预热"
                  " 只在 Android 直连模式下有效")
            print("           本平台由系统音频栈负责排包，只用得到采样率锁、缓冲、音量")
        # 状态页不等 termux-usb：设备一栏直接用"记住的那条路径"，
        # 顺带把"查询本身失败"和"确实没设备"分开写清楚
        try:
            from utils.storage import load_settings as _ls
            _st = _ls()
            _dev = _st.get('usb_device') or _st.get('ex_device') or ''
        except Exception:
            _dev = ''
        if _dev:
            _devtxt = _dev
        elif usbdac.devs_query_failed():
            _devtxt = '未检测到（termux-usb -l 没响应：%s）' % (usbdac.devs_query_error() or '未知')
        else:
            _devtxt = '未检测到'
        print("  设备   : %s" % _devtxt)
        print("  标识   : %s（%s）" % (usbdac.current_dac_key() or '未识别',
                                      usbdac.current_dac_name() or '未知型号'))
        print("  预热   : %s（%s）" % ('开' if usbdac.warmup_enabled() else '关',
                                      ('锁定 %d Hz' % cur_rate) if cur_rate else '跟随音源'))
        print("  发包档 : %d（%s）粒度 %d Hz  URB %d  提前 %.0f ms"
              % (cur_lv, d['name'], d['hz'], d['urbs'], d['lead']))
        _caps = usbdac.device_caps(usbdac.cached_profile())
        print("  位深   : %s（设备可给 %s bit）"
              % (usbdac.bits_lock_note(),
                 '/'.join(str(b) for b in _caps['bits'])))
        print("  音量   : %d%%（%s）" % (usbdac.get_usb_volume(),
                                        usbdac.volume_mode_note(
                                            live_usb=(ctx.player is not None
                                                      and getattr(ctx.player, 'usb', None) is not None))))
        print("-" * 62)
        print("  usb on [1|2|3]   开启独占（编号=预热采样率：1=44.1k 2=48k 3=跟随音源）")
        print("  usb off          关闭独占，把 USB 交还系统")
        print("  usb rate         预热采样率菜单（1/2/3）")
        print("  usb bits 24      输出位深 16/24/32/32f（32f=灵活，能送 32 就送）/auto")
        print("  usb micro        发包档位菜单（0~5，0 最激进，5 最省）")
        print("  usb buffer 40    缓冲毫秒（越小延迟低、越易断续；10~60 常用）")
        print("  usb wait 800     抢占前等系统放开设备的毫秒数")
        print("  usb reconfig 500 采样率变化时的静默窗口")
        print("  usb probe / test  探测设备/试播几秒（不开独占也能用）")
        print("  usb cleanup      清掉残留的独占进程")
        print("  usb dacs         列出已记住的 DAC（按 vid:pid 分档）")
        print("  usb defaults     按探测结果重算当前设备的默认参数")
        print("  usb forget       忘掉当前设备的记录")
        print("  usb panic        系统音频没声时的紧急恢复")
        print("=" * 62)
        print("  说明：独占时绕过 Android 混音器，音量用 vol 指令调；")
        print("        播放结束会自动把驱动交回，正常不需要拔插。")
        print()
        return None

    # ---------- 打开：顺手清掉"本次运行已降级"的锁，不用重启播放器 ----------
    if sub in ('on',):
        try:
            usbdac.reset_usb_session()
            print("✔ 已清除\"本次运行不再尝试独占\"的锁")
        except Exception:
            pass

    # ---------- 预热采样率（查看/切换） ----------
    if sub in ('warmup', '预热'):
        cur = usbdac.get_rate_lock()
        val = args[1].strip().lower() if len(args) > 1 else ''
        if val in ('44100', '44.1k', '44.1'):
            usbdac.set_rate_lock(44100); usbdac.set_warmup(True)
            print("✔ 预热采样率 = 44100 Hz")
        elif val in ('48000', '48k', '48'):
            usbdac.set_rate_lock(48000); usbdac.set_warmup(True)
            print("✔ 预热采样率 = 48000 Hz【实验性】")
        elif val in ('auto', '跟随', '跟随音源', '0'):
            usbdac.set_rate_lock(0); usbdac.set_warmup(False)
            print("✔ 预热采样率 = 跟随音源（不锁定、不预热）")
        else:
            print("  预热开关 : %s" % ('开' if usbdac.warmup_enabled() else '关'))
            print("  锁定采样率: %s" % (('%d Hz' % cur) if cur else '跟随音源'))
            print("  用法: set-usb warmup 44100 | 48000 | auto")
        return None

    # ---------- 关闭 ----------
    if sub == 'off':
        from utils import exclusive
        try:
            usbdac.disarm_usb()
        except Exception:
            pass
        try:
            from utils import route as _route
            _fb = (_route.ROUTE_AUDIOTRACK
                   if _route.ROUTE_AUDIOTRACK in _route.platform_routes()
                   else _route.ROUTE_SYSTEM)
            _route.sync_legacy(_fb)
        except Exception:
            pass
        cfg = usbdac.load_config()
        usbdac.save_config({'enabled': False, 'device': cfg.get('device') or ''})
        exclusive.save_config(False)
        usbdac.set_force(False)
        print("✔ 已关闭独占输出（已存入 user_data/progress.json，下次启动不会再启用）")
        # 正在独占播放时，先把接口还回去，否则系统音频会是哑的
        if ctx.player is not None and getattr(ctx.player, 'usb', None) is not None:
            try:
                ctx.player.stop()
                print("  已停止当前独占播放，并把 USB 接口交还内核驱动")
                print("  （snd-usb-audio 重新接管，AudioFlinger 可以正常出声了）")
            except Exception as exc:
                print("  停止播放时出错：%s" % exc)
        else:
            print("  当前没有独占播放，系统本来就持有 USB 控制权")
        return None

    # ---------- 打开：弹窗申请 + 记住设备 ----------
    extra = args[1].strip().lower() if len(args) > 1 else ''
    # 默认就走 force：Android 一直占着 snd-usb-audio，不抢占 = 等于没开
    force = extra != 'safe'
    # ---- 预热采样率（实验）：on 44100 / on 48000 / on auto ----
    warm_pick = None
    _num = {'1': '44100', '2': '48000', '3': 'auto'}
    if sub == 'on' and extra in ('44100', '44.1k', '44.1', '48000', '48k', '48',
                                 'auto', '跟随', '跟随音源', '源', '1', '2', '3'):
        warm_pick = _num.get(extra, extra)
        extra = ''

    if sub == 'on' and extra and extra not in ('force', '强制', 'safe', '安全'):
        print("用法：set-usb on            （强制独占，默认）")
        print("      set-usb on safe       （不抢占内核驱动，只在设备空闲时独占）")
        print("      set-usb on 1          （预热 44.1k，最稳）")
        print("      set-usb on 2          （预热 48k，实验）")
        print("      set-usb on 3          （跟随音源，不锁定）")
        print("   查看/切换: set-usb rate   （会列出 1/2/3 三档当前值）")
        return None

    if sub == 'on':
        from utils import exclusive
        backend = exclusive.detect_backend()
        if backend != 'termux':
            ok, why = exclusive.available()
            if not ok:
                print("⚠️ " + why)
                return None
            devs = exclusive.list_mpv_devices()
            dev = exclusive.guess_device(devs)
            exclusive.save_config(True, device=dev or '')
            print()
            print(f"✔ 已开启独占输出（后端：{exclusive.backend_note()}）")
            if devs:
                for i, (did, desc) in enumerate(devs, 1):
                    mark = ' ←选中' if did == dev else ''
                    print(f"   {i}. {did}  ({desc}){mark}")
            else:
                print("   没枚举到独立设备，先用默认设备；可用 usblist / usbuse 指定")
            print("   下次播放生效（mpv 会直接抢硬件，绕过系统混音器）")
            print("   usb off 可回退。")
            return None

        ok, why = usbdac.ensure_ready()      # 缺 libusb / 缺产物：先 apt 装再现场编译
        if not ok:
            print("⚠️ USB 独占这次用不了：%s" % why)
            print("   播放不受影响，继续走系统输出；搞定后再 usb on 即可。")
            return None
        devs = usbdac.list_devices(force=True)
        if not devs:
            print("⚠️ 没有检测到 USB 音频设备 —— 设备插好了吗？")
            return None
        target = usbdac.pick_device() or devs[0]
        print(f"  检测到 {len(devs)} 个可访问设备: {', '.join(devs)}")
        if len(devs) > 1:
            print(f"  按白名单优先选择: {target}（要换用 usbuse）")
        print("  正在申请访问权限…")
        _pname = (usbdac.get_profile().get('product') or 'USB 声卡')
        print("  ⚠️ 屏幕上会弹出「允许 termux 访问 %s 吗」" % _pname)
        print("     请点【确定】（这是一次性授权，之后不必再点）")
        # 抢占内核驱动是有代价的：默认不做，要用 usb on force
        usbdac.set_force(force)
        if warm_pick is not None:
            if warm_pick in ('auto', '跟随', '跟随音源', '源'):
                usbdac.set_rate_lock(0)
                print("  🔊 预热采样率：跟随音源（不锁定）")
            else:
                hz = 44100 if warm_pick.startswith('44') else 48000
                usbdac.set_rate_lock(hz)
                print("  🔊 预热采样率：锁定 %d Hz【实验性】" % hz)
                print("     设备若不吃这个速率会没声音/噪声，用 set-usb on auto 取消")
            usbdac.set_warmup(True)
            print("     预热已开启：起播前先用系统输出把设备时钟拨到目标值")
        if force:
            print("  ⚠️ 强制独占【实验性】：从 snd-usb-audio 手里接管整块设备。")
            print("     · 播放期间系统/Poweramp 会没声（正常，说明真独占了）")
            print("     · 这台内核不支持 USBDEVFS_CONNECT，播完驱动通常绑不回来，")
            print("       需要拔插一次 USB 声卡才能恢复系统音频")
            print("     · 已知不稳：反复抢占可能让接口进入 busy 状态，此时也必须拔插")
        else:
            print("  ⚠️ safe 模式不抢占内核驱动：接口被系统占着时会安全退出。")
            print("     Android 几乎总是占着 USB 声卡，所以 safe 模式通常等于不独占。")
        ok, text = usbdac.request_permission(target)
        print()
        for line in (text or '').splitlines():
            print("  " + line)
        if not ok:
            print("✘ 开启失败：%s" % text)
            return None
        cfg = usbdac.load_config()
        cfg['enabled'] = True
        cfg['device'] = devs[0]
        usbdac.save_config(cfg)
        try:
            usbdac.arm_usb()      # 只有这一步之后播放才会真去抢设备
        except Exception:
            pass
        try:
            from utils import route as _route
            _route.sync_legacy(_route.ROUTE_USB)   # 输出通道=USB 独占（互斥）
        except Exception:
            pass
        print()
        print(f"✔ 已开启 USB 独占输出（仅本次运行）: {target}")
        prof = usbdac.get_profile(target)
        if prof:
            print(f"   设备：{prof.get('vid')}:{prof.get('pid')} {prof.get('product') or ''}"
                  "（%s，时钟源 %s，音量控制%s）"
                  % ('UAC2' if prof.get('uac2') else 'UAC1',
                     prof.get('clock_id') if int(prof.get('clock_id') or -1) > 0 else '未报告',
                     '有' if prof.get('has_volume') else '无'))
        print("  下次播放生效：ffmpeg 解码裸 PCM → usbsink → USB 等时流（绕过混音器）")
        print("  正在播的这首不会自动换路，输入 replay 重开一次即走独占输出")
        print("  判断是否真独占：播放时打开 Poweramp/系统音乐应当没声")
        print("  播放失败可用 usb off 一键回退（会把 USB 交还系统）。")
        return None

    # ---------- 缓冲 / 等待参数 ----------
    if sub in ('buffer', '缓冲', 'wait', '等待', 'reconfig', '重配置'):
        def _show():
            print(f"  缓冲区   : {usbdac.get_buffer_ms()} ms"
                  f"（URB {max(2, min(16, usbdac.get_buffer_ms() // 8))} 个 × 8 ms）")
            print(f"  释放等待 : {usbdac.get_release_wait()} ms（抢占前等系统放开设备）")
            print(f"  重配置   : {usbdac.get_reconfig_wait()} ms（采样率变化时的静默窗口）")
            print("  调法     : set-usb buffer 40 / set-usb wait 800 / set-usb reconfig 500")

        if not args[1:]:
            print()
            print("=" * 55)
            print("🧰 USB 独占缓冲参数")
            print("=" * 55)
            _show()
            print("=" * 55)
            print()
            return None
        try:
            val = int(float(args[1]))
        except ValueError:
            print("✘ 要给一个毫秒数字，例如 set-usb buffer 40")
            return None
        if sub in ('buffer', '缓冲'):
            v = usbdac.set_buffer_ms(val)
            print(f"✔ 缓冲区 {v} ms（越小延迟越低、越容易断续；10~60 是常用区间）")
        elif sub in ('wait', '等待'):
            v = usbdac.set_release_wait(val)
            print(f"✔ 释放等待 {v} ms（抢占前等系统放开设备的时间）")
        else:
            v = usbdac.set_reconfig_wait(val)
            print(f"✔ 重配置静默 {v} ms（采样率变化时插入的静默）")
        return None

    # ---------- 已记住的 DAC ----------
    if sub in ('dacs', '设备', 'devices'):
        from utils import dacprofiles
        cur = usbdac.current_dac_key()
        items = dacprofiles.list_brief()
        print()
        print("🎧 已记住的 DAC（配置存 user_data/dac_profiles.json，按 vid:pid 区分）")
        print("=" * 64)
        if not items:
            print("  （还没有记录，播一次就会自动建立）")
        for k, name, upd in items:
            mark = ' ←当前' if k == cur else ''
            print("  %-12s %-24s %s%s" % (k, name or '(未命名)', upd, mark))
            st = dacprofiles.get_settings(k)
            if st:
                print("              档位 %s / URB %s / 提前 %s ms / 采样率锁 %s / 音量 %s%%"
                      % (st.get('usb_micro_level', '默认'), st.get('usb_urb_count'),
                         st.get('usb_lead_ms'),
                         st.get('usb_rate_lock') or '跟随',
                         st.get('usb_volume_pct', 40)))
        print("=" * 64)
        print("  usb defaults  按探测结果重算当前设备默认值")
        print("  usb forget    忘掉当前设备的记录（下次按最低标准）")
        print()
        return None

    if sub in ('defaults', '默认配置', 'recalc'):
        from utils import dacprofiles
        key = usbdac.current_dac_key()
        if not key:
            print("  当前没有识别到设备")
            return None
        caps = dacprofiles.get_caps(key) or {}
        if not caps:
            print("  还没探测过这台设备，先跑 usb probe")
            return None
        dacprofiles.seed_from_caps(key, caps, name=usbdac.current_dac_name(), force=True)
        st = dacprofiles.get_settings(key)
        print("✔ 已按探测结果重算这台设备的默认参数：")
        print("   发包档位 %s / URB %s / 提前 %s ms / 采样率锁 %s / 音量 %s%%"
              % (st.get('usb_micro_level'), st.get('usb_urb_count'),
                 st.get('usb_lead_ms'), st.get('usb_rate_lock') or '跟随',
                 st.get('usb_volume_pct')))
        print("   设备类别：%s" % ('UAC2（可用微帧）' if caps.get('uac2') else 'UAC1（必须 1ms 发包）'))
        return None

    if sub in ('forget', '忘记', 'reset-dac'):
        from utils import dacprofiles
        key = usbdac.current_dac_key()
        if not key:
            print("  当前没有识别到设备")
            return None
        if dacprofiles.forget(key):
            print("✔ 已忘掉 %s 的配置，下次插上按最低标准（16bit/48kHz）走" % key)
        else:
            print("  这台设备没有保存过配置")
        return None

    # ---------- 发包粒度（实验性） ----------
    if sub in ('micro', '微帧', '粒度'):
        try:
            from utils import exclusive as _ex
            _bk2 = _ex.detect_backend()
        except Exception:
            _bk2 = 'termux'
        if _bk2 != 'termux':
            print("  当前后端是 %s —— 发包档位只对 Android 直连(usbfs)有意义。" % _bk2)
            print("  本平台由系统音频栈排包，这里调了也不会有变化。")
            return None
        val = (args[1].strip().lower() if len(args) > 1 else '')
        if val == '':
            cur = usbdac.get_micro_level()
            d = usbdac.micro_level_info(cur)
            print()
            print("🔧 发包档位（0=微帧时间最小、设备压力最大；数字越大越省）")
            print("=" * 62)
            # 当前档位单独highlight一行，省得在一堆档位里找"←当前"
            print("  当前档位 : %d) %s —— 粒度 %d Hz（%.0f µs/包）  URB %d  提前 %.0f ms"
                  % (cur, d['name'], d['hz'], 1000000.0 / d['hz'], d['urbs'], d['lead']))
            print("             %s" % d['note'])
            print("-" * 62)
            for x in usbdac.MICRO_LEVELS:
                mark = '  ←当前' if x['lv'] == cur else ''
                print("  %d) %-9s %s%s" % (x['lv'], x['name'], x['note'], mark))
                print("      粒度 %d Hz（%.0f µs/包）  URB %d  提前 %.0f ms"
                      % (x['hz'], 1000000.0 / x['hz'], x['urbs'], x['lead']))
            print("=" * 62)
            print("  说明：USB 2.0 高速的等时帧固定 125µs，一个端点每帧只能排一个包，")
            print("        所以 0~2 档的“粒度”都是 125µs，差别在队列深度和提前量；")
            print("        数字越大（3→5）包越大、越省，但突发也更明显。")
            print("  用法：set-usb micro 0 … 5    改完下一首生效")
            print()
            return None
        if val in ('h', 'help', '?'):
            print("  set-usb micro 0   insane   125µs/包 + 32 URB + 领先 8ms（最激进）")
            print("  set-usb micro 1   turbo    125µs/包 + 24 URB + 领先 15ms")
            print("  set-usb micro 2   standard 125µs/包 + 16 URB + 领先 30ms（推荐）")
            print("  set-usb micro 3   half     250µs/包 + 8 URB")
            print("  set-usb micro 4   quarter  500µs/包 + 8 URB")
            print("  set-usb micro 5   coarse   1ms/包；48k 可能没声，会自动退回 44.1k")
            return None
        try:
            lv = int(val)
        except ValueError:
            print("✘ 档位要写成数字 0~5，例如 set-usb micro 2（不带参数可看菜单）")
            return None
        if not (0 <= lv < len(usbdac.MICRO_LEVELS)):
            print("✘ 档位超出范围，只能是 0~5")
            return None
        lv = usbdac.set_micro_level(lv)
        d = usbdac.micro_level_info(lv)
        print("✔ 发包档位 = %d（%s）" % (lv, d['name']))
        print("  %s" % d['note'])
        print("  粒度 %d Hz   URB %d   提前 %.0f ms" % (d['hz'], d['urbs'], d['lead']))
        if d['hz'] == 1000:
            print("  注意：这一档下这枚尾巴只认 44.1k，48k 源会被自动重采样")
        print("  下一首生效。")
        return None

    # ---------- 预热采样率 / 锁定输出（实验性） ----------
    if sub in ('rate', '采样率', '锁定'):
        cur = usbdac.get_rate_lock()
        warm = usbdac.warmup_enabled()
        now = (f'{cur} Hz' if cur else '跟随音源') + ('（预热开）' if warm else '（预热关）')
        val = args[1].strip().lower() if len(args) > 1 else ''
        if not val:
            print()
            print("🔧 预热采样率【实验性】  当前: %s" % now)
            print("   1) 44100 Hz   最稳（这枚尾巴直连只认它）")
            print("   2) 48000 Hz   实验（设备不吃这个速率会没声音/噪声）")
            print("   3) 跟随音源   不锁定，按文件自己的采样率送")
            print("   直接输编号即可: set-usb rate 1 / 2 / 3")
            print()
            return None
        alias = {'1': '44100', '2': '48000', '3': 'auto'}
        val = alias.get(val, val)
        if val in ('auto', '0', '跟随'):
            usbdac.set_rate_lock(0)
            usbdac.set_warmup(False)
            # 顺手清掉"坏档位"记忆：auto 的语义就是"回到全自动、别记仇"
            try:
                old_bad = usbdac.known_bad_rates()
                if old_bad:
                    usbdac.clear_bad_rates()
            except Exception:
                old_bad = []
            print("✔ 预热采样率 = 跟随音源（不锁定、不预热）")
            if old_bad:
                print("  已清空\"坏档位\"记忆：%s（这些档位会重新被试）"
                      % '、'.join(str(x) for x in old_bad))
        else:
            try:
                hz = int(float(val))
            except ValueError:
                print("✘ 采样率要写成数字，例如 set-usb rate 48000")
                return None
            if hz < 8000 or hz > 384000:
                print("✘ 采样率超出范围（8000 ~ 384000）")
                return None
            usbdac.set_rate_lock(hz)
            usbdac.set_warmup(True)
            print(f"✔ 预热采样率 = {hz} Hz（已开启预热）")
            print("  适用场景：设备的时钟改不动（内核 usbfs 拦住采样率请求），")
            print("  导致音高偏低/偏高时，用它把发包速率对齐设备实际时钟。")
            print("  代价：源文件采样率不同时会轻微变速。下次播放生效。")
        return None

    # ---------- 输出位深（用户显式指定，默认跟随源文件） ----------
    if sub in ('bits', '位深'):
        cur = usbdac.get_bits_lock()
        val = args[1].strip().lower() if len(args) > 1 else ''
        if not val:
            prof = usbdac.cached_profile()
            caps = usbdac.device_caps(prof)
            print()
            print("💎 输出位深   当前: %s" % usbdac.bits_lock_note())
            print("   设备能给的档位: %s" % '/'.join(str(b) for b in caps['bits']))
            print("-" * 60)
            print("   1) 16 bit        最小、最省带宽")
            print("   2) 24 bit        源是 24bit 时的原生档")
            print("   3) 32 bit        强制 32 bit（设备没有这档会降）")
            print("   4) 32 bit 灵活   float32 计算精度：设备收 32 就送 32，")
            print("                    收不了自动降 24 → 16（推荐给\"能高就高\"的用法）")
            print("   5) 跟随源文件    源多少位就送多少位（默认）")
            print("   直接输：usb bits 16 | 24 | 32 | 32f（灵活） | auto")
            print("   说明：位深锁定优先于\"极致完美输出\"的自动顶格；")
            print("         设备没有这档、或端点装不下，会自动降一档并在起播时说明。")
            print()
            return None
        if val in ('auto', '0', '跟随', '源', '5'):
            usbdac.set_bits_lock(0)
            print("✔ 输出位深 = 跟随源文件（设备不支持时自动降档）")
        elif val in ('32f', 'f32', 'float', 'float32', '灵活', '4'):
            usbdac.set_bits_lock('f32')
            print("✔ 输出位深 = 32 bit 灵活模式")
            print("   设备能收 32 bit 就直接送 32 bit（float32 计算精度，不做额外数值转换）；")
            print("   收不了会自动降到 24 bit，再不行降到 16 bit，起播时会说明用了哪一档。")
        else:
            alias = {'1': '16', '2': '24', '3': '32'}
            val = alias.get(val, val.replace('bit', '').strip())
            try:
                hz = int(float(val))
            except ValueError:
                print("✘ 位深要写成 16 / 24 / 32，或 32f（32bit 灵活），或 auto")
                return None
            if hz not in (16, 24, 32):
                print("✘ 只支持 16 / 24 / 32 bit（这个设备是 UAC2 PCM，没有别的档）")
                return None
            usbdac.set_bits_lock(hz)
            print("✔ 输出位深 = %d bit（下一首生效；设备没有这一档会自动降）" % hz)
        return None

    # ---------- 清理残留独占进程 ----------
    if sub in ('cleanup', 'clean', '清理'):
        import subprocess
        n = usbdac.sweep_sinks()
        left = ''
        if shutil.which('pgrep'):          # Windows 没有 pgrep，别硬跑
            try:
                left = subprocess.run(
                    ['pgrep', '-fa', os.path.join(usbdac.BIN_DIR, 'usbsink')],
                    capture_output=True, text=True).stdout.strip()
            except Exception:
                left = ''
        print("✔ 已发送 TERM 给残留的独占进程（它们会自己把 USB 接口还回去）" if n
              else "  没有发现残留的独占进程")
        if left:
            print("  仍在运行的：")
            for line in left.splitlines()[:5]:
                print("   " + line)
            print("  如果一直不走，用 set-usb panic 看恢复步骤")
        return None

    # ---------- 紧急恢复：系统音频没声了怎么办 ----------
    if sub in ('panic', 'restore', '恢复'):
        print()
        print("=" * 55)
        print("🚑 USB 独占紧急恢复")
        print("=" * 55)
        # 1) 先把播放器自己的独占停掉
        if ctx.player is not None and getattr(ctx.player, 'usb', None) is not None:
            try:
                ctx.player.stop()
                print("  1) 已停止独占播放，usbsink 会归还接口并重新绑定内核驱动")
            except Exception as exc:
                print("  1) 停止独占时出错：%s" % exc)
        else:
            print("  1) 当前没有独占播放在跑")
        usbdac.save_config({'enabled': False})
        from utils import exclusive
        exclusive.save_config(False)
        usbdac.set_force(False)
        print("  2) 已关闭独占设置（并清掉 force 标记）")
        print()
        print("  如果系统还是没声音，按顺序试：")
        print("    a. 把 USB 声卡拔下来，等 3 秒再插上（最有效，重新枚举设备）")
        print("    b. 开发者选项里把「停用 USB 音频转接」开关来回切一次")
        print("    c. 开关一次蓝牙，或插拔一次有线耳机（触发音频路由重算）")
        print("    d. 都不行只能重启手机（无 root 无法重启 audioserver）")
        print("  以后想独占又怕弄哑系统音频，就只在「看视频/听歌专用」时用 usb on force，")
        print("  平时保持 usb off。")
        print("=" * 55)
        print()
        return None

    # ---------- 放 3 秒正弦波自测（不经过 decoded 音频管线） ----------
    if sub in ('test', 'tone'):
        import subprocess
        from utils import exclusive
        if exclusive.detect_backend() != 'termux':
            mpv = exclusive.mpv_path()
            if not mpv:
                print("⚠️ 缺少 mpv，无法自测")
                return None
            args = [mpv, '--no-video', '--really-quiet', '--no-terminal',
                    'av://lavfi:sine=frequency=440:duration=3']
            args += exclusive.mpv_args(perfect=False)
            print("  即将播放 3 秒正弦波，请把音量调小一点")
            try:
                subprocess.run(args, timeout=30)
                print("✔ 自测完成：听到连续 440Hz 正弦波就说明独占链路通了")
            except Exception as exc:
                print("✘ 自测失败：%r" % exc)
            return None

        ok, why = usbdac.ensure_ready()      # 缺什么补什么，补不上就说清原因
        if not ok:
            print("⚠️ USB 自测用不了：%s" % why)
            print("   播放不受影响，继续走系统输出。")
            return None
        devs = usbdac.list_devices(force=True)
        if not devs:
            print("⚠️ 没有检测到 USB 音频设备 —— 设备插好了吗？")
            return None
        # 自测要和真播放用同一套参数：拓扑 + force + 音量补偿 + 微帧档。
        # 以前这里只塞了 4 个环境变量，既不带 TOPO 也不带 FORCE，
        # 于是"独占已经开着 force"的时候，自测照样被系统 snd 挡回来，
        # 还打印一句写死的"安全模式下不会抢占"。
        dev = usbdac.pick_device() or devs[0]
        prof = usbdac.get_profile(dev)
        _force = usbdac.get_force()
        try:
            _rate, _bits, _notes = usbdac.choose_format(0, 24, 2, profile=prof)
        except Exception:
            _rate, _bits = 48000, 24
        try:
            _vmode = usbdac.volume_mode_effective(live_usb=False)
        except Exception:
            _vmode = 'sw'
        sink = usbdac.UsbSink(device=dev, rate=_rate, bits=_bits, ch=2, buf_sec=0.5,
                              volume_pct=usbdac.volume_percent(), profile=prof,
                              force=_force, volume_mode=_vmode)
        env = sink._env()
        env.update({'USBSINK_MODE': 'tone', 'USBSINK_SECONDS': '3',
                    'USBSINK_FREQ': '440'})
        print("  即将播放 3 秒正弦波（%d Hz / %d bit，%s），请把音量调小一点"
              % (_rate, _bits, 'force 模式：会先断开内核驱动' if _force else 'safe 模式：不抢驱动'))
        print("  ⚠️ 如果弹出授权窗口，请点【确定】")
        try:
            r = subprocess.run(['termux-usb', '-r', '-E', '-e', usbdac.LAUNCH, dev],
                               capture_output=True, text=True, timeout=60, env=env)
            out = ((r.stdout or '') + (r.stderr or '')).strip()
        except subprocess.TimeoutExpired:
            print("✘ 自测超时（可能没点确定）")
            return None
        print()
        for line in out.splitlines()[-8:]:
            print("  " + line)
        if '正被内核驱动' in out or '占用' in out:
            if _force:
                print("△ 已经是 force 模式，但还是被挡住了。多半是接口状态残留：")
                print("  把 USB 声卡拔下来、等 3 秒再插上，然后重新 usb test。")
                print("  还不行就 usb cleanup 清掉残留的独占进程，再试一次。")
            else:
                print("△ 接口被系统（snd-usb-audio）占着，safe 模式不会抢占。")
                print("  Android 通常会一直绑定这块声卡，真要独占请用: usb on force")
                print("  force 会先断开内核驱动，退出时用 USBDEVFS_CONNECT 绑回去；")
                print("  建议先 usb probe 确认拓扑识别正确。")
        elif 'Device or resource busy' in out or 'No such device' in out:
            print("✘ 设备被占用或状态残留：把 USB 声卡拔下再插上，然后重新 set-usb test")
        elif r.returncode == 0:
            print("✔ 自测完成：听到连续 440Hz 正弦波就说明独占链路通了")
        return None

    # ---------- 只探测，不启用 ----------
    if sub == 'probe':
        ok, text = usbdac.probe()
        print()
        for line in (text or '').splitlines():
            print("  " + line)
        if not ok:
            print("✘ 探测失败（可能需要点弹窗的确定，或拔插一次 USB 声卡）")
        return None

    # ---------- 纯检测 ----------
    from utils import usbaudio
    cfg = usbdac.load_config()
    devs = usbdac.list_devices(force=True) if usbdac.have_tools()[0] else []

    print()
    print("=" * 55)
    print("🎧 USB 音频 / 独占输出检测")
    print("=" * 55)
    from utils import exclusive
    ok_ex, why_ex = exclusive.available()
    backend = exclusive.detect_backend()
    print(f"  平台   : {sys.platform} / {usbdac.platform_note()}")
    print(f"  版本   : {usbdac.version_line()}")
    print(f"  后端   : {exclusive.backend_note()}"
          + ('' if ok_ex else f'  ⚠️ {why_ex}'))
    print(f"  Root   : {'是' if usbaudio.is_root() else '否（本方案不需要 root）'}")

    if backend == 'termux':
        print(f"  termux-usb: {'有' if usbdac.have_tools()[0] else '无'}")
    else:
        mpv = exclusive.mpv_path()
        print(f"  mpv    : {mpv or '未安装（独占输出必须用 mpv）'}")

    if backend != 'termux':
        mdevs = exclusive.list_mpv_devices()
        cfgx = exclusive.get_config() or {}
        print(f"  直通设备: {len(mdevs)} 个" + ('（usblist 看全部）' if mdevs else ''))
        for did, desc in mdevs[:5]:
            mark = ' ←当前' if did == cfgx.get('device') else ''
            print(f"           {did} ({desc}){mark}")
        devs = []
    if devs:
        print(f"  USB 设备: {len(devs)} 个")
        rows = _device_rows()
        for i, r in enumerate(rows, 1):
            mark = ' ←当前' if r['selected'] else ''
            print(f"           {i}. {r['path']}{mark}")
            if r['name']:
                print(f"              身份: {r['name']}")
    elif backend == 'termux':
        print("  USB 设备: 未检测到（设备插好了吗？）")

    prof = usbdac.get_profile(cfg.get('device') or None) if backend == 'termux' else None
    if prof:
        print(f"  设备档案 : {prof.get('vid')}:{prof.get('pid')}  {prof.get('product') or '未知'}"
              f"  {'UAC2' if prof.get('uac2') else 'UAC1'}")
        print(f"             流接口 {prof.get('as_iface')} / 端点 0x{prof.get('ep_out', 0):02x}"
              f" / 时钟源 {prof.get('clock_id')} / 音量控制 "
              f"{'有' if prof.get('has_volume') else '无'}")
        alts = prof.get('alts') or []
        if alts:
            print("             " + ' / '.join(
                '%dbit alt%d(%dB/ms)' % (a.get('bits', 0), a.get('alt', 0), a.get('mps', 0))
                for a in alts))

    if backend == 'termux':
        sink_ok = os.path.isfile(usbdac.SINK)
        print(f"  usbsink  : {'已编译 ' + usbdac.SINK if sink_ok else '未编译（跑 tools/build.sh）'}")

    if cfg.get('enabled') and cfg.get('device'):
        print(f"  独占配置 : 已开启 -> {cfg['device']}（这只是配置/授权，不代表此刻在独占）")
        print("             位深/速率按每首歌自动选（16bit 走 16bit alt，不无谓升位深）")
    else:
        print("  独占输出 : 未开启")

    try:
        from core.engine import _wake_lock_status
        print(f"  WakeLock : {_wake_lock_status()}（防息屏限流）")
    except Exception:
        pass
    print(f"  极致完美 : {'已开启（源格式直送，float32/32bit，不重采样）' if usbdac.perfect_enabled() else '未开启'}")
    vmode = usbdac.volume_mode_note(live_usb=(ctx.player is not None
                                             and getattr(ctx.player, 'usb', None) is not None))
    print(f"  音量     : {usbdac.volume_percent()}%（{vmode}）")

    live = (ctx.player is not None and getattr(ctx.player, 'usb', None) is not None)
    if live:
        info = ctx.player.usb_info() or {}
        print(f"  当前播放 : {info.get('rate')} Hz / {info.get('bits')} bit（等时流已激活）")
    else:
        print("  当前播放 : 没有走独占（这一行是真话：进程没在跑就是没独占）")

    if backend == 'termux':
        print("  提示   : usb on 开启（会弹一次授权窗）；usb off 回退；usb probe 只看能力")
    else:
        print("  提示   : usb on 直接抢硬件；usblist / usbuse 选设备；usb test 放正弦波")
    print("=" * 55)
    print()
    return None
