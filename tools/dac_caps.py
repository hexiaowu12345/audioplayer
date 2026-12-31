#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dac_caps.py —— 只输出「这台 DAC 的解码能力」的 JSON（位深 × 采样率）。

和 dacdesc.py 的分工：
  dacdesc.py  全都给：描述符 dump + 拓扑 + 时钟 + 试探 + 能力清单
  dac_caps.py 只给结果：能解哪些位深、哪些采样率、每个 alt 吃哪些速率，
              输出一层平铺的 JSON，方便别的程序直接吃

用法（在 ~/downloads/dac 下）
  ./dac_caps.py                          自动找设备（弹一次授权框），只读不动驱动
  ./dac_caps.py --detach                 顺带读时钟源 GET_RANGE（拿到真实速率表）
  ./dac_caps.py --detach --try-rates     再加逐频率 SET_CUR 试探（只作参考）
  ./dac_caps.py --from 模拟输出.json      不碰设备：把 dacdesc 的 JSON 转成能力表
  ./dac_caps.py --hex dac_desc_dump.txt  离线：从描述符 hex dump 算
  ./dac_caps.py -o 能力.json             同时写文件（默认只打到 stdout）
  ./dac_caps.py --text                   先打一张人看的表，再打 JSON

踩过的坑（决定这些默认行为）
  · 采样率以「时钟源 GET_RANGE 声明的」为准；
  · SET_CUR 被 ACK、GET_CUR 回读一致 ≠ 能出声（实测 88200 撕裂、176400/352800 无声），
    所以试探值只放进 not_verified，不加进 sample_rates；
  · 描述符里没写速率时（本机那颗就是），只给端点反推的上限，不瞎猜列表。
"""

import argparse
import datetime
import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    import dacdesc
except Exception as exc:                        # 缺文件时给一句人话
    sys.stderr.write('[ 警告 ] 找不到 dacdesc.py（要和本脚本同一目录）：%s\n' % exc)
    sys.exit(2)

VERSION = '1.0'


# ---------------------------------------------------------------- 提炼能力

def caps_from_report(rep):
    """从 dacdesc 的报告里提炼出「只有能力」的扁平 JSON。"""
    sup = rep.get('supported') or {}
    dev = rep.get('device') or {}
    strs = rep.get('strings') or {}
    ac = rep.get('ac') or {}
    summary = rep.get('summary') or {}

    bit_depths = list(sup.get('bit_depths') or summary.get('bit_depths') or [])
    rates = list(sup.get('sample_rates') or summary.get('sample_rates') or [])

    alts = []
    for row in (sup.get('by_alt') or []):
        alts.append({
            'alt': row.get('alt'),
            'bit_depth': row.get('bit_depth'),
            'bytes_per_frame': row.get('subslot_bytes'),
            'endpoint': row.get('endpoint'),
            'max_packet': row.get('max_packet'),
            'max_rate_hz': row.get('max_rate'),
            'sample_rates': row.get('sample_rates') or [],
        })
    if not alts:                                 # 老格式 JSON 兜底
        for a in ((rep.get('playback') or {}).get('alts') or []):
            alts.append({
                'alt': a.get('alt'), 'bit_depth': a.get('bits'),
                'bytes_per_frame': a.get('subslot'),
                'endpoint': a.get('endpoint'), 'max_packet': a.get('max_packet'),
                'max_rate_hz': a.get('max_rate_endpoint'),
                'sample_rates': rates,
            })

    support = {str(r): bit_depths for r in rates}   # 速率 → 支持的位深

    return {
        'tool': {'name': 'dac_caps', 'version': VERSION},
        'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'device': {
            'id': sup.get('device') or ('%s:%s' % (dev.get('vid'), dev.get('pid'))),
            'name': sup.get('name') or strs.get('product') or '',
            'vendor': strs.get('manufacturer') or '',
        },
        'usb_audio': sup.get('uac_version') or ('UAC2' if ac.get('uac2') else 'UAC1'),
        'channels': sup.get('channels') or summary.get('channels'),
        'bit_depths': bit_depths,
        'sample_rates': rates,
        'combinations': len(bit_depths) * len(rates),
        'rate_source': sup.get('rate_source') or summary.get('rate_source') or '未知',
        'alts': alts,
        'support': support,
        'not_verified': sup.get('not_verified') or summary.get('trial_only') or [],
        'notes': list(rep.get('notes') or []),
    }


# ---------------------------------------------------------------- 现场读设备

def _live_report(args):
    """走 fd / 设备节点读一次，返回 dacdesc 格式的报告。"""
    notes = []
    fd_obj = None
    if args.fd is not None:
        fd_obj = dacdesc.UsbFd(args.fd, 'usbfs fd %d' % args.fd)
    elif os.environ.get('TERMUX_USB_FD'):
        fd_obj = dacdesc.UsbFd(os.environ['TERMUX_USB_FD'], 'TERMUX_USB_FD')
    elif args.dev:
        fd_obj = dacdesc.UsbFd(os.open(args.dev, os.O_RDWR), args.dev)
    if fd_obj is None:
        raise RuntimeError('没有设备来源')

    info = dacdesc.read_descriptors(fd_obj, want_strings=not args.no_strings)
    rep = dacdesc.parse_config(info['device'], info['config'])
    rep['strings'] = info['strings']
    rep['notes'] = notes + list(info.get('notes') or []) + list(rep.get('notes') or [])

    _uac2 = bool((rep.get('ac') or {}).get('uac2'))
    speed, speed_note = dacdesc.guess_speed(fd_obj, rep.get('device') or {},
                                            rep['notes'], uac2=_uac2)
    detached, claimed = [], []
    dacdesc.install_restore_handler()
    if args.detach or args.try_rates:
        detached, claimed = dacdesc._detach_for_probe(fd_obj, rep.get('ac'),
                                                      rep['notes'])
        dacdesc.mark_pending(fd_obj, detached, claimed)
    trial = {}
    uac1_ranges = []
    try:
        ranges, clock_ok, clock_note = dacdesc.query_clock_ranges(
            fd_obj, rep.get('ac'), rep['notes'])
        if not _uac2:
            uac1_ranges, _u1ok, _u1note = dacdesc.query_uac1_ranges(
                fd_obj, rep.get('playback'), rep['notes'])
        if args.try_rates and clock_ok:
            clocks = [c['id'] for c in ((rep.get('ac') or {}).get('clock_sources') or [])
                      if c.get('programmable')]
            if clocks:
                trial = dacdesc.trial_rates(fd_obj, rep['ac'], clocks, None,
                                            rep['notes'])
                rep['rate_trial'] = trial
    finally:
        if detached or claimed:
            dacdesc._restore(fd_obj, detached, claimed, rep['notes'])
            dacdesc.clear_pending()

    rep = dacdesc.build_summary(rep, ranges, clock_ok, clock_note,
                                speed, speed_note, trust_trial=args.trust_trial,
                                uac1_ranges=uac1_ranges)
    return rep


def _auto_spawn(extra):
    """没给来源时，借 termux-usb 递一个 fd 给自己（和 dacdesc 一样的做法）。"""
    tu = dacdesc._termux_usb_bin()
    devs = dacdesc._termux_devices(tu) if tu else []
    if not devs:
        return None
    sys.stderr.write('  termux-usb 申请设备：%s（列表里的第一个）\n' % devs[0])
    return dacdesc._spawn_via_termux_usb(devs[0], extra)


def profile_from_report(rep):
    """输出可直接并进 audioplayer/user_data/dac_profiles.json 的片段。

    audioplayer 那边读能力的位置是 usbdac.device_only_rates(profile)：
      1) profile['rates']（有就用，最准）
      2) settings['usb_known_rates']
    所以这里把「真速率表」写进 caps['rates']，并把 alts 摆成它认的
    {alt, bytes, bits, mps, interval} 形状。
    """
    dev = rep.get('device') or {}
    ac = rep.get('ac') or {}
    pb = rep.get('playback') or {}
    cap = rep.get('capture') or {}
    sup = rep.get('supported') or {}
    strs = rep.get('strings') or {}
    fus = ac.get('feature_units') or []
    clocks = ac.get('clock_sources') or []

    alts = []
    for a in (pb.get('alts') or []):
        alts.append({'alt': a.get('alt'), 'bytes': a.get('subslot'),
                     'bits': a.get('bits'), 'mps': a.get('max_packet'),
                     'interval': a.get('interval')})
    vol_unit = next((u.get('id') for u in fus if u.get('has_volume')), -1)
    clock_id = clocks[0].get('id') if clocks else -1
    ep_out = pb.get('endpoint') or ''
    try:
        ep_out = int(str(ep_out), 16)
    except ValueError:
        ep_out = 0
    rates = list(sup.get('sample_rates') or [])
    bits = list(sup.get('bit_depths') or [])

    caps = {
        'vid': dev.get('vid'), 'pid': dev.get('pid'),
        'product': sup.get('name') or strs.get('product') or '',
        'uac2': bool(ac.get('uac2')),
        'ac_iface': ac.get('iface'),
        'as_iface': pb.get('iface'),
        'ep_out': ep_out,
        'clock_id': clock_id,
        'unit_id': vol_unit,
        'has_volume': vol_unit not in (-1, None),
        'capture_iface': cap.get('iface', -1),
        'alts': alts,
        # ↓ 关键：真实采样率表（GET_RANGE / 格式描述符 / UAC1 端点区间）
        'rates': rates,
        'bit_depths': bits,
        'rate_source': sup.get('rate_source') or '',
        'not_verified': list(sup.get('not_verified') or []),
    }
    return {
        'device_id': '%s:%s' % (dev.get('vid'), dev.get('pid')),
        'profile': {'name': caps['product'], 'caps': caps,
                    'settings': {'usb_known_rates': rates}},
    }


# ---------------------------------------------------------------- 输出

def print_text(caps):
    print()
    print('=' * 56)
    print('   %s  %s' % (caps['device']['id'], caps['device']['name']))
    print('=' * 56)
    print('  协议 %s / %s 声道 / 速率来源 %s'
          % (caps['usb_audio'], caps['channels'], caps['rate_source']))
    print('  位深: %s' % ', '.join('%d-bit' % b for b in caps['bit_depths']))
    print('  采样率: %s' % ', '.join(str(r) for r in caps['sample_rates']))
    print('  组合数: %d' % caps['combinations'])
    if caps.get('not_verified'):
        print('  未验证(寄存器接受但没证明能出声): %s'
              % ', '.join(str(x) for x in caps['not_verified']))
    for a in caps.get('alts') or []:
        print('  alt %-2s %6s  子帧 %sB  上限 %s Hz  速率 %s'
              % (a['alt'], '%s-bit' % a['bit_depth'], a['bytes_per_frame'],
                 a['max_rate_hz'], ','.join(str(r) for r in a['sample_rates']) or '-'))
    print('=' * 56)
    print()


def print_json(caps, indent=2):
    print(json.dumps(caps, ensure_ascii=False, indent=indent))


# ---------------------------------------------------------------- CLI

def build_parser():
    p = argparse.ArgumentParser(
        prog='dac_caps.py',
        description='输出 USB DAC 的解码能力（位深 × 采样率）精简 JSON',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='例子:\n'
               '  ./dac_caps.py --detach\n'
               '  ./dac_caps.py --from 模拟输出.json -o 能力.json\n'
               '  termux-usb -r -e ./dac_caps.py /dev/bus/usb/001/002 --detach\n')
    p.add_argument('slot', nargs='?', default=None,
                   help='termux-usb 递过来的 fd（也可直接给设备节点路径）')
    p.add_argument('--fd', type=int, default=None, help='usbfs fd')
    p.add_argument('--dev', default=None, help='设备节点 /dev/bus/usb/001/002')
    p.add_argument('--hex', default=None, help='离线解析 hex dump（- = stdin）')
    p.add_argument('--from', dest='from_json', default=None,
                   help='不碰设备：直接读 dacdesc 产出的 JSON 转成能力表')
    p.add_argument('--detach', action='store_true',
                   help='解绑 snd-usb-audio 读时钟源 GET_RANGE（系统音频会断 1~3 秒）')
    p.add_argument('--try-rates', action='store_true',
                   help='逐频率 SET_CUR 试探（只写进 not_verified，隐式 --detach）')
    p.add_argument('--trust-trial', action='store_true',
                   help='把试探结果也算进 sample_rates（寄存器接受≠能出声，慎用）')
    p.add_argument('--no-strings', action='store_true', help='不读厂商/产品名')
    p.add_argument('--text', action='store_true', help='先打人看的表，再打 JSON')
    p.add_argument('--profile', action='store_true',
                   help='输出可并入 audioplayer user_data/dac_profiles.json 的片段')
    p.add_argument('-o', '--out', default=None, help='同时把 JSON 写进这个文件')
    p.add_argument('--compact', action='store_true', help='JSON 不缩进（一行）')
    p.add_argument('--version', action='version', version='dac_caps %s' % VERSION)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.try_rates:
        args.detach = True

    if args.slot:
        if args.slot.isdigit() and args.fd is None and not args.dev:
            args.fd = int(args.slot)
        elif args.dev is None and not args.slot.isdigit():
            args.dev = args.slot

    # 1) --from：不碰设备，纯转换
    if args.from_json:
        try:
            with open(args.from_json, 'r', encoding='utf-8') as f:
                rep = json.load(f)
        except Exception as exc:
            sys.stderr.write('[ 警告 ] 读不了 %s：%s\n' % (args.from_json, exc))
            return 1
        return _emit(caps_from_report(rep), args, rep)

    # 2) 离线 hex
    if args.hex:
        text = sys.stdin.read() if args.hex == '-' else \
            open(args.hex, 'r', encoding='utf-8', errors='replace').read()
        blob = dacdesc.read_dump_text(text)
        dev_b, cfg_b = dacdesc.split_dump(blob)
        rep = dacdesc.parse_config(dev_b, cfg_b)
        rep['strings'] = {}
        rep['notes'] = list(rep.get('notes') or [])
        speed, speed_note = dacdesc.guess_speed(None, rep.get('device') or {},
                                                rep['notes'])
        rep = dacdesc.build_summary(rep, [], False, 'no-fd', speed, speed_note)
        return _emit(caps_from_report(rep), args, rep)

    # 3) 现场读
    have_src = any([args.fd is not None, args.dev,
                    os.environ.get('TERMUX_USB_FD')])
    if not have_src:
        extra = [a for a in (argv if argv is not None else sys.argv[1:])]
        rc = _auto_spawn(extra)
        if rc is not None:
            return rc
        sys.stderr.write('没给设备来源，也没找到 termux-usb。看 --help\n')
        return 2

    try:
        rep = _live_report(args)
    except Exception as exc:
        sys.stderr.write('   %s\n' % exc)
        return 1
    return _emit(caps_from_report(rep), args, rep)


def _emit(caps, args, rep=None):
    if args.profile and rep is not None:
        caps = profile_from_report(rep)
    if args.text:
        print_text(caps)
    print_json(caps, indent=None if args.compact else 2)
    if args.out:
        try:
            d = os.path.dirname(os.path.abspath(args.out))
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(args.out, 'w', encoding='utf-8') as f:
                json.dump(caps, f, ensure_ascii=False, indent=2)
            sys.stderr.write('  已写入 %s\n' % args.out)
        except Exception as exc:
            sys.stderr.write('   写文件失败：%s\n' % exc)
    return 0


if __name__ == '__main__':
    sys.exit(main())
