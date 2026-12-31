#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""dacdesc.py —— 解析 USB DAC 的配置描述符（fd / 设备节点 / hex dump 都行），
把「支持的采样率 × 位深」列成 JSON + 人看的表格。

为什么要有它
  · usbprobe（C 版）只出拓扑，不出采样率表；
  · UAC2 的采样率不在配置描述符里，得向时钟源实体发 GET_RANGE 控制请求；
  · 想把「这颗小尾巴到底吃哪些速率」写成一份可对比的档案（模拟输出.json）。

三种数据来源
  1) usbfs fd        termux-usb 递过来的文件描述符号（Android 免 root 的正路）
                     termux-usb -r -e tools/dacdesc.py /dev/bus/usb/001/002
                     也可以 python dacdesc.py   （自动找设备 + 弹一次授权框）
  2) 设备节点        --dev /dev/bus/usb/001/002      （桌面 Linux / 有 root）
  3) 离线 hex        --hex desc.txt / --hex -        （别人贴的 dump 也能解析）

采样率怎么来（优先级从高到低，都会写进 JSON 的 rate_source）
  A. 时钟源 GET_RANGE（最准）—— 需要对接口发类请求；
     接口被内核驱动（snd-usb-audio）占着时 usbfs 会回 EBUSY，
     这时加 --detach 可强制解绑读一次，但会中断系统音频，
     本机内核不支持 USBDEVFS_CONNECT，解绑后通常要拔插一次才能恢复。
  B. FORMAT_TYPE_I 描述符里的 tSamFreq 列表（有的固件直接写在这里）
  C. 端点包长反推（mps ÷ 子帧字节 ÷ 声道 × 包频率）—— 只给「上限」，
     永远算得出来，作为兜底。

位深永远来自描述符：每个 alt setting 的 bSubslotSize / bBitResolution。

跨平台
  · 只用标准库；ioctl 结构体大小在运行时用 ctypes 算，32/64 位都对
  · Windows 没有 usbfs，但 --hex 离线解析照常可用
  · 输出目录自动退化：/sdcard/Download → 当前目录
"""

import argparse
import ctypes
import datetime
import json
import os
import platform
import signal
import subprocess
import sys

VERSION = '1.5.0'

# ---------------------------------------------------------------- 常量

DEFAULT_OUT = '/sdcard/下载/audioplayer/模拟输出.json'

DT_DEVICE = 0x01
DT_CONFIG = 0x02
DT_STRING = 0x03
DT_INTERFACE = 0x04
DT_ENDPOINT = 0x05
DT_CS_INTERFACE = 0x24
DT_CS_ENDPOINT = 0x25

# AudioControl 类特定描述符
AC_HEADER = 0x01
AC_INPUT_TERMINAL = 0x02
AC_OUTPUT_TERMINAL = 0x03
AC_MIXER_UNIT = 0x04
AC_SELECTOR_UNIT = 0x05
AC_FEATURE_UNIT = 0x06
AC_PROCESSING_UNIT = 0x07
AC_EXTENSION_UNIT = 0x08
AC_CLOCK_SOURCE = 0x0A
AC_CLOCK_SELECTOR = 0x0B
AC_CLOCK_MULTIPLIER = 0x0C
AC_SAMPLE_RATE_CONVERTER = 0x0D

# AudioStreaming 类特定描述符
AS_GENERAL = 0x01
AS_FORMAT_TYPE = 0x02

CS_CLOCK_VALID = 0x02
CS_SAM_FREQ = 0x01

REQ_CUR = 0x01
REQ_RANGE = 0x02

# 常见音频速率（用来把「连续区间」展开成人能看的列表）
COMMON_RATES = (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000,
                64000, 88200, 96000, 128000, 176400, 192000, 256000,
                352800, 384000, 705600, 768000, 1536000)

TERMINAL_TYPES = {
    0x0101: 'USB 流（USB Streaming）',
    0x0102: '输入未定义（Input Undefined）',
    0x0201: '话筒（Microphone）',
    0x0202: '耳机（Headset）',
    0x0203: '桌面话筒',
    0x0301: '扬声器（Speaker）',
    0x0302: '耳机（Headphone）',
    0x0303: '桌面音箱',
    0x0501: '数字光纤',
    0x0601: '模拟接口（Analog Connector）',
    0x0603: '线路接口（Line Connector）',
    0x0604: 'SPDIF 接口',
}

CLOCK_TYPE = {
    0x00: '外部（external）',
    0x01: '内部固定（internal fixed）',
    0x02: '内部可编程（internal programmable）',
    0x03: '内部固定 + 外部可同步',
}


def _hx(v, n=2):
    try:
        return ('0x%0' + str(n) + 'x') % int(v)
    except Exception:
        return str(v)


def _u16(b, i):
    return b[i] | (b[i + 1] << 8)


def _u24(b, i):
    return b[i] | (b[i + 1] << 8) | (b[i + 2] << 16)


def _u32(b, i):
    return b[i] | (b[i + 1] << 8) | (b[i + 2] << 16) | (b[i + 3] << 24)


# ---------------------------------------------------------------- usbfs 控制传输

class _CtrlXfer(ctypes.Structure):
    _fields_ = [('bRequestType', ctypes.c_uint8),
                ('bRequest', ctypes.c_uint8),
                ('wValue', ctypes.c_uint16),
                ('wIndex', ctypes.c_uint16),
                ('wLength', ctypes.c_uint16),
                ('timeout', ctypes.c_uint32),
                ('data', ctypes.c_void_p)]


class _UsbFsIoctl(ctypes.Structure):
    """USBDEVFS_IOCTL 的入参：把 CONNECT/DISCONNECT 这类「子 ioctl」包起来。"""
    _fields_ = [('ifno', ctypes.c_int),
                ('ioctl_code', ctypes.c_int),
                ('data', ctypes.c_void_p)]


class _DisconnectClaim(ctypes.Structure):
    _fields_ = [('interface', ctypes.c_uint),
                ('flags', ctypes.c_uint),
                ('driver', ctypes.c_char * 256)]


def _ioc(direction, kind, nr, size):
    return ((direction << 30) | (size << 16) | (ord(kind) << 8) | nr)


# 结构体大小运行时算：64 位是 24，32 位是 16，_IOWR 的打包值随之不同
_CTRL_SIZE = ctypes.sizeof(_CtrlXfer)
USBDEVFS_CONTROL = _ioc(3, 'U', 0, _CTRL_SIZE)
USBDEVFS_CLAIMINTERFACE = _ioc(2, 'U', 15, 4)
USBDEVFS_RELEASEINTERFACE = _ioc(2, 'U', 16, 4)
USBDEVFS_DISCONNECT = _ioc(0, 'U', 22, 0)
USBDEVFS_CONNECT = _ioc(0, 'U', 23, 0)
USBDEVFS_IOCTL = _ioc(3, 'U', 18, ctypes.sizeof(_UsbFsIoctl))
USBDEVFS_DISCONNECT_CLAIM = _ioc(2, 'U', 27, ctypes.sizeof(_DisconnectClaim))
DISCONNECT_CLAIM_IF_DRIVER = 0x01
USBDEVFS_GET_SPEED = _ioc(2, 'U', 31, 4)

ERRNO_NOTE = {
    1: 'EPERM',
    22: 'EINVAL',
    61: 'ENODATA（驱动 probe 会顺手接管，稍后校验）',
    114: 'EALREADY',
    2: 'ENOENT',
    13: 'EACCES',
    16: 'EBUSY（接口被内核驱动占着）',
    19: 'ENODEV（设备已拔掉）',
    25: 'ENOTTY（本机内核不支持这个 ioctl）',
    32: 'EPIPE（设备拒绝了该请求）',
    110: 'ETIMEDOUT',
}


def _errno_text(e):
    return '%d %s' % (e, ERRNO_NOTE.get(e, ''))


class UsbFd(object):
    """包一个 usbfs 文件描述符：控制传输 + 可以顺手读描述符。"""

    def __init__(self, fd, label=''):
        self.fd = int(fd)
        self.label = label or ('fd %d' % self.fd)
        self.closed = False
        self._libc = None

    def _c(self):
        if self._libc is None:
            self._libc = ctypes.CDLL(None, use_errno=True)
        return self._libc

    def ctrl(self, rt, rq, wval, widx, length, timeout=1500):
        """返回 (bytes, errno)。失败时 bytes 为 None。"""
        if length < 0:
            length = 0
        buf = ctypes.create_string_buffer(max(length, 1))
        xfer = _CtrlXfer(rt, rq, wval & 0xFFFF, widx & 0xFFFF, length,
                         timeout, ctypes.cast(buf, ctypes.c_void_p))
        try:
            ret = self._c().ioctl(self.fd, ctypes.c_ulong(USBDEVFS_CONTROL),
                                  ctypes.byref(xfer))
        except Exception as exc:
            return None, -1 if not exc else 0
        err = ctypes.get_errno()
        if ret < 0:
            return None, err
        return buf.raw[:ret], 0

    def ioctl(self, cmd, arg):
        try:
            ret = self._c().ioctl(self.fd, ctypes.c_ulong(cmd), ctypes.byref(arg))
        except Exception:
            return -1, -1
        return ret, ctypes.get_errno()

    def get_speed(self):
        """返回 (speed_enum, note)；不支持时 speed_enum = 0。"""
        v = ctypes.c_int(0)
        ret, err = self.ioctl(USBDEVFS_GET_SPEED, v)
        if ret == 0:
            return v.value, ''
        return 0, 'USBDEVFS_GET_SPEED 不可用（%s）' % _errno_text(err)

    def get_driver(self, iface):
        """看接口被谁占着：'snd-usb-audio' / 'usbfs' / '' 。"""
        class _GetDriver(ctypes.Structure):
            _fields_ = [('interface', ctypes.c_uint),
                        ('driver', ctypes.c_char * 256)]
        cmd = _ioc(1, 'U', 8, ctypes.sizeof(_GetDriver))
        g = _GetDriver(iface, b'')
        ret, err = self.ioctl(cmd, g)
        if ret != 0:
            return '', _errno_text(err)
        return g.driver.decode('utf-8', 'replace'), ''

    def usbfs_sub(self, ifno, code):
        """USBDEVFS_IOCTL 包一层：CONNECT / DISCONNECT 只有这样才生效
        （直发顶层 ioctl 永远是 ENOTTY）。"""
        ctl = _UsbFsIoctl(int(ifno), int(code), None)
        ret, err = self.ioctl(USBDEVFS_IOCTL, ctl)
        return (ret == 0), err

    def claim(self, ifno):
        v = ctypes.c_uint(int(ifno))
        ret, err = self.ioctl(USBDEVFS_CLAIMINTERFACE, v)
        if ret == 0:
            return True, 0
        return False, err

    def release(self, ifno):
        v = ctypes.c_uint(int(ifno))
        ret, err = self.ioctl(USBDEVFS_RELEASEINTERFACE, v)
        return (ret == 0), err

    def detach_audio_driver(self, notes, driver='snd-usb-audio', max_if=8):
        """把 snd-usb-audio 从音频接口上请走（只摘音频驱动，HID 不动）。

        优先用 DISCONNECT_CLAIM（一次搞定「断开 + 归我」），
        老内核没有这个 ioctl 时退回 IOCTL(DISCONNECT)。
        """
        done = []
        for ifno in range(max_if):
            cur, _ = self.get_driver(ifno)
            if cur != driver:
                continue
            dc = _DisconnectClaim(ifno, DISCONNECT_CLAIM_IF_DRIVER,
                                  driver.encode('ascii'))
            ret, err = self.ioctl(USBDEVFS_DISCONNECT_CLAIM, dc)
            if ret == 0:
                done.append(ifno)
                notes.append('已断开内核驱动 snd-usb-audio 与接口 %d 的绑定' % ifno)
                continue
            ok, err2 = self.usbfs_sub(ifno, USBDEVFS_DISCONNECT)
            if ok:
                done.append(ifno)
                notes.append('接口 %d：DISCONNECT_CLAIM 不可用，退回 DISCONNECT 成功'
                             % ifno)
            else:
                notes.append('接口 %d 解绑失败：%s / %s'
                             % (ifno, _errno_text(err), _errno_text(err2)))
        return done

    def reconnect_driver(self, ifnos, notes):
        """把刚才解绑的接口交还给内核驱动（AC 接口放最前面，
        驱动 probe 从 AC 起来，一绑上就会顺手接管 AS / 录音接口）。"""
        order = sorted(ifnos, key=lambda i: (i != 0, i))
        for ifno in order:
            cur, _ = self.get_driver(ifno)
            if cur:
                notes.append('接口 %d 已经有驱动了（%s），不用再绑' % (ifno, cur))
                continue
            ok, err = self.usbfs_sub(ifno, USBDEVFS_CONNECT)
            if ok:
                notes.append('接口 %d 已交还内核驱动' % ifno)
            else:
                notes.append('接口 %d 的 CONNECT 返回 %s（下面会复核）'
                             % (ifno, _errno_text(err)))
        back = [i for i in ifnos if self.get_driver(i)[0]]
        if len(back) == len(ifnos):
            notes.append('系统音频已恢复（驱动全部绑回）')
        else:
            notes.append('还有接口没绑回：%s —— 拔插一次 USB 即可恢复系统音频'
                         % ([i for i in ifnos if i not in back],))

    def close(self):
        if not self.closed:
            self.closed = True
            try:
                os.close(self.fd)
            except Exception:
                pass


# ---------------------------------------------------------------- 读描述符

def read_string(fd_obj, index, langid=0x0409):
    if not index:
        return ''
    d, e = fd_obj.ctrl(0x80, 0x06, 0x0300 | (index & 0xFF), langid, 255)
    if not d or len(d) < 2 or d[1] != DT_STRING:
        return ''
    try:
        return d[2:2 + d[0] - 2].decode('utf-16-le', 'replace').strip('\x00')
    except Exception:
        return ''


def read_descriptors(fd_obj, want_strings=True):
    """走 fd 读：设备描述符 + 完整配置描述符（含字符串）。"""
    notes = []
    dev, e = fd_obj.ctrl(0x80, 0x06, 0x0100, 0, 18)
    if not dev or len(dev) < 18:
        raise RuntimeError('读设备描述符失败：%s' % _errno_text(e))
    head, e = fd_obj.ctrl(0x80, 0x06, 0x0200, 0, 9)
    if not head or len(head) < 9:
        raise RuntimeError('读配置描述符头失败：%s' % _errno_text(e))
    total = _u16(head, 2)
    blob = head
    if total > 9:
        body, e = fd_obj.ctrl(0x80, 0x06, 0x0200, 0, total)
        if body and len(body) > 9:
            blob = body
        else:
            notes.append('完整配置描述符只拿到 %d 字节（要 %d），部分字段可能缺失'
                         % (len(head), total))
    langid = 0x0409
    s0, _ = fd_obj.ctrl(0x80, 0x06, 0x0300, 0, 4)
    if s0 and len(s0) >= 4:
        langid = _u16(s0, 2)
    info = {'device': dev[:18], 'config': blob, 'langid': langid,
            'notes': notes, 'strings': {}}
    if want_strings:
        for key, idx in (('manufacturer', dev[14]), ('product', dev[15]),
                         ('serial', dev[16])):
            info['strings'][key] = read_string(fd_obj, idx, langid)
    return info


def read_dump_text(text):
    """把 hex dump（各种花哨格式）变成字节串。"""
    data = bytearray()
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or line.startswith('//'):
            continue
        if ':' in line:
            head, _, tail = line.partition(':')
            if all(c in '0123456789abcdefABCDEF ' for c in head):
                line = tail
        for tok in line.replace(',', ' ').split():
            if len(tok) not in (2, 4):
                continue
            try:
                int(tok, 16)
            except ValueError:
                continue
            if len(tok) == 4:
                data.append(int(tok[:2], 16))
                data.append(int(tok[2:], 16))
            else:
                data.append(int(tok, 16))
    return bytes(data)


def split_dump(blob):
    """离线 dump 里既可能有设备描述符也可能只有配置描述符：自动切开。"""
    dev, cfg = b'', b''
    i = 0
    while i + 2 <= len(blob):
        blen = blob[i]
        btype = blob[i + 1]
        if blen < 2:
            break
        if btype == DT_DEVICE and not dev:
            dev = blob[i:i + blen]
        elif btype == DT_CONFIG and not cfg:
            total = _u16(blob, i + 2) if len(blob) >= i + 4 else blen
            cfg = blob[i:i + max(total, blen)]
        i += blen
    return dev, cfg


# ---------------------------------------------------------------- 解析描述符

def parse_config(dev_bytes, cfg_bytes):
    """把设备+配置描述符拆成 dict（接口 / AC 实体 / AS alt / 端点）。"""
    out = {'device': {}, 'config': {}, 'interfaces': [],
           'ac': None, 'playback': None, 'capture': None, 'notes': []}
    if dev_bytes and len(dev_bytes) >= 18:
        d = dev_bytes
        out['device'] = {
            'bcd_usb': _hx(_u16(d, 2), 4), 'bcd_usb_raw': _u16(d, 2),
            'device_class': d[4], 'device_subclass': d[5], 'device_protocol': d[6],
            'max_packet0': d[7],
            'vid': '%04x' % _u16(d, 8), 'pid': '%04x' % _u16(d, 10),
            'bcd_device': _hx(_u16(d, 12), 4),
            'num_configurations': d[17],
        }
    if not cfg_bytes:
        out['notes'].append('没有配置描述符数据，只能给出设备基本信息')
        return out
    if cfg_bytes[1] != DT_CONFIG:
        out['notes'].append('数据不是以配置描述符开头（第 2 字节 %s）'
                            % _hx(cfg_bytes[1]))
    out['config'] = {
        'wTotalLength': _u16(cfg_bytes, 2) if len(cfg_bytes) >= 4 else len(cfg_bytes),
        'num_interfaces': cfg_bytes[4] if len(cfg_bytes) > 4 else 0,
        'configuration_value': cfg_bytes[5] if len(cfg_bytes) > 5 else 0,
        'bmAttributes': _hx(cfg_bytes[6], 2) if len(cfg_bytes) > 6 else '0x00',
        'max_power_ma': (cfg_bytes[7] * 2) if len(cfg_bytes) > 7 else 0,
        'bytes': len(cfg_bytes),
    }

    i = 0
    cur_if = None
    cur_ep = None
    uac2 = False
    ac_ifaces = {}
    as_alts = {}

    while i + 2 <= len(cfg_bytes):
        blen = cfg_bytes[i]
        btype = cfg_bytes[i + 1]
        if blen < 2 or i + blen > len(cfg_bytes):
            out['notes'].append('描述符在偏移 %d 处长度异常（%d），后续停止解析'
                                % (i, blen))
            break
        d = cfg_bytes[i:i + blen]

        if btype == DT_INTERFACE and blen >= 9:
            ifnum, alt, neps = d[2], d[3], d[4]
            iclass, isub, iproto = d[5], d[6], d[7]
            nums = [x['number'] for x in out['interfaces']]
            if ifnum not in nums:
                out['interfaces'].append({
                    'number': ifnum, 'class': iclass, 'subclass': isub,
                    'protocol': iproto, 'is_audio': iclass == 0x01,
                    'alts': [], 'iInterface': d[8],
                })
            cur_if = {'number': ifnum, 'alt': alt, 'neps': neps,
                      'class': iclass, 'subclass': isub, 'protocol': iproto}
            holder = [x for x in out['interfaces'] if x['number'] == ifnum][0]
            holder['alts'].append({'alt': alt, 'endpoints': []})
            if iclass == 0x01 and isub == 0x02:
                as_alts[(ifnum, alt)] = {
                    'iface': ifnum, 'alt': alt,
                    'terminal_link': None, 'format_type': None,
                    'formats': [], 'endpoints': [], 'notes': [],
                }
            cur_ep = None

        elif btype == DT_ENDPOINT and blen >= 7 and cur_if:
            ep = {
                'address': _hx(d[2], 2), 'is_out': (d[2] & 0x80) == 0,
                'attributes': _hx(d[3], 2),
                'type': {0: 'control', 1: 'isochronous', 2: 'bulk',
                         3: 'interrupt'}.get(d[3] & 0x03, '?'),
                'sync': {0: 'none', 1: 'asynchronous', 2: 'adaptive',
                         3: 'synchronous'}.get((d[3] >> 2) & 0x03, '?'),
                'max_packet': _u16(d, 4) & 0x7FF,
                'interval': d[6],
            }
            key = (cur_if['number'], cur_if['alt'])
            if key in as_alts:
                as_alts[key]['endpoints'].append(ep)
            holder = [x for x in out['interfaces']
                      if x['number'] == cur_if['number']][0]
            for a in holder['alts']:
                if a['alt'] == cur_if['alt']:
                    a['endpoints'].append(ep['address'])
            cur_ep = ep

        elif btype == DT_CS_ENDPOINT and cur_ep is not None and blen >= 4:
            cur_ep['cs_attributes'] = _hx(d[2], 2)

        elif btype == DT_CS_INTERFACE and cur_if and blen >= 3:
            sub = d[2]
            isub = cur_if['subclass']
            if isub == 0x01:
                uac2 = _parse_ac(d, sub, cur_if, ac_ifaces, uac2, blen)
            elif isub == 0x02:
                key = (cur_if['number'], cur_if['alt'])
                alt = as_alts.setdefault(key, {
                    'iface': cur_if['number'], 'alt': cur_if['alt'],
                    'terminal_link': None, 'format_type': None,
                    'formats': [], 'endpoints': [], 'notes': []})
                _parse_as(d, sub, alt, uac2, blen)
        i += blen

    if ac_ifaces:
        ac_num = sorted(ac_ifaces)[0]
        out['ac'] = ac_ifaces[ac_num]
        out['ac']['uac2'] = uac2
    _attach_streams(out, as_alts, uac2)
    return out


def _parse_ac(d, sub, cur_if, store, uac2, blen):
    """AudioControl 接口里的类特定描述符。返回是否 UAC2。"""
    ifnum = cur_if['number']
    ac = store.setdefault(ifnum, {
        'iface': ifnum, 'bcd_adc': '0x0100', 'uac2': False, 'category': 0,
        'clock_sources': [], 'clock_selectors': [], 'terminals': [],
        'feature_units': [], 'mixers': 0, 'channels': 0})
    if sub == AC_HEADER and blen >= 9:
        bcd = _u16(d, 3)
        uac2 = bcd >= 0x0200
        ac['bcd_adc'] = _hx(bcd, 4)
        ac['uac2'] = uac2
        ac['category'] = d[5] if uac2 else 0
    elif sub == AC_CLOCK_SOURCE and blen >= 8:
        ac['clock_sources'].append({
            'id': d[3],
            'type': CLOCK_TYPE.get(d[4] & 0x03, _hx(d[4], 2)),
            'type_raw': d[4],
            'programmable': bool(d[4] & 0x02),
            'controls': _u16(d, 5),
            'has_freq_control': bool(_u16(d, 5) & 0x0001),
            'assoc_terminal': d[7],
        })
    elif sub == AC_CLOCK_SELECTOR and blen >= 6:
        ac['clock_selectors'].append({'id': d[3], 'sources': list(d[5:blen])})
    elif sub == AC_CLOCK_MULTIPLIER and blen >= 7:
        ac['clock_sources'].append({'id': d[3], 'type': '倍频器',
                                    'source_id': d[4], 'programmable': False,
                                    'controls': _u16(d, 5),
                                    'has_freq_control': False})
    elif sub in (AC_INPUT_TERMINAL, AC_OUTPUT_TERMINAL) and blen >= 8:
        ttype = _u16(d, 4)
        term = {'kind': 'input' if sub == AC_INPUT_TERMINAL else 'output',
                'id': d[3], 'terminal_type': _hx(ttype, 4),
                'terminal_name': TERMINAL_TYPES.get(ttype, '-')}
        if sub == AC_INPUT_TERMINAL:
            if uac2 and blen >= 13:
                term['clock_source_id'] = d[7]
                term['channels'] = d[8]
                term['channel_config'] = _hx(_u32(d, 9), 8)
                ac['channels'] = max(ac.get('channels') or 0, d[8])
            elif blen >= 12:
                term['channels'] = d[7]
                term['channel_config'] = _hx(_u16(d, 8), 4)
                ac['channels'] = max(ac.get('channels') or 0, d[7])
        else:
            if uac2 and blen >= 12:
                term['source_id'] = d[7]
                term['clock_source_id'] = d[8]
            elif blen >= 9:
                term['source_id'] = d[7]
        ac['terminals'].append(term)
    elif sub == AC_FEATURE_UNIT and blen >= 7:
        width = 4 if uac2 else 1
        body = d[5:blen - 1]
        chans = []
        for c in range(len(body) // width):
            v = _u32(body, c * width) if width == 4 else body[c]
            chans.append({'who': 'master' if c == 0 else ('ch%d' % c),
                          'raw': _hx(v, 8) if width == 4 else _hx(v, 2),
                          'mute': bool(v & 0x02), 'volume': bool(v & 0x04)})
        ac['feature_units'].append({
            'id': d[3], 'source_id': d[4], 'controls': chans,
            'has_volume': any(c['volume'] for c in chans),
            'has_mute': any(c['mute'] for c in chans)})
    elif sub in (AC_MIXER_UNIT, AC_SELECTOR_UNIT, AC_PROCESSING_UNIT,
                 AC_EXTENSION_UNIT, AC_SAMPLE_RATE_CONVERTER):
        ac['mixers'] = (ac.get('mixers') or 0) + 1
    return uac2


def _freqs_from_format(d, uac2, off, blen):
    """从 FORMAT_TYPE_I 抠 tSamFreq：返回 (类型, 离散列表, 区间列表)。"""
    if off >= blen:
        return 'none', [], []
    stype = d[off]
    step = 3 if not uac2 else 4
    if stype == 0:                              # 连续区间
        if off + 1 + 2 * step > blen:
            return 'continuous(截断)', [], []
        get = _u24 if not uac2 else _u32
        lo = get(d, off + 1)
        hi = get(d, off + 1 + step)
        return 'continuous', [], [[lo, hi, 1]]
    out = []
    for k in range(stype):
        p = off + 1 + k * step
        if p + step > blen:
            break
        out.append(_u24(d, p) if not uac2 else _u32(d, p))
    return ('discrete' if out else 'none'), out, []


def _parse_as(d, sub, alt, uac2, blen):
    """AudioStreaming 接口里的类特定描述符。"""
    if sub == AS_GENERAL:
        if uac2 and blen >= 16:
            alt['terminal_link'] = d[3]
            alt['format_tag'] = d[5]
            alt['formats_bitmap'] = _hx(_u32(d, 6), 8)
            alt['channels'] = d[10]
            alt['channel_config'] = _hx(_u32(d, 11), 8)
            alt['format_tag_name'] = {0x01: 'PCM', 0x02: 'PCM8', 0x03: 'IEEE_FLOAT',
                                      0x04: 'ALAW', 0x05: 'MULAW'}.get(d[5], '-')
        elif blen >= 7:
            alt['terminal_link'] = d[3]
            alt['delay_ns'] = d[4]
            alt['format_tag'] = d[5]
            alt['format_tag_name'] = {0x01: 'PCM', 0x02: 'PCM8',
                                      0x03: 'IEEE_FLOAT'}.get(d[5], '-')
        return
    if sub != AS_FORMAT_TYPE or blen < 6:
        return
    ftype = d[3]
    fmt = {'format_type': ftype, 'bits': None, 'subslot': None}
    if uac2:
        fmt['subslot'] = d[4]
        fmt['bits'] = d[5]
        kind, discrete, ranges = _freqs_from_format(d, True, 6, blen)
    else:
        fmt['channels'] = d[4]
        fmt['subslot'] = d[5]
        fmt['bits'] = d[6]
        kind, discrete, ranges = _freqs_from_format(d, False, 7, blen)
    fmt['samfreq_type'] = kind
    fmt['rates'] = sorted(set(discrete))
    fmt['rate_ranges'] = ranges
    if ftype != 0x01:
        fmt['note'] = {0x02: 'FORMAT_TYPE_II（压缩格式）',
                       0x03: 'FORMAT_TYPE_III（带 IEC61937）'}.get(ftype, '未知格式')
        fmt['bits'] = None
    if not discrete and not ranges and fmt.get('bits'):
        fmt['note'] = (fmt.get('note') or '') + \
            '；描述符里没写 tSamFreq（bSamFreqType 缺省），采样率只能向时钟源问'
    alt['formats'].append(fmt)
    if alt.get('format_type') is None:
        alt['format_type'] = ftype
    if uac2 and alt.get('channels') is None and fmt.get('subslot'):
        alt['channels'] = alt.get('channels') or 0


def _packet_rate(interval, speed):
    """每秒发多少个包（UAC2 高速的 bInterval 是指数，全速是毫秒）。"""
    if interval <= 0:
        interval = 1
    if speed == 'high':
        return 8000.0 / (2 ** (interval - 1))
    return 1000.0 / interval


def _endpoint_ceiling(alt, speed, channels):
    """端点包长反推该 alt 能承载的最高采样率。"""
    subslot = alt.get('subslot') or 0
    ch = channels or alt.get('channels') or 0
    if not subslot or not ch or not alt.get('max_packet'):
        return 0
    frames = alt['max_packet'] / float(subslot * ch)
    return int(round(frames * _packet_rate(alt.get('interval') or 1, speed)))


def _attach_streams(out, as_alts, uac2):
    """把 alt setting 按方向归到 playback / capture。"""
    groups = {}
    for key in sorted(as_alts):
        alt = as_alts[key]
        eps = [e for e in alt['endpoints'] if e['max_packet'] > 0]
        if not eps:
            continue
        ep = eps[0]
        side = 'playback' if ep['is_out'] else 'capture'
        groups.setdefault((side, alt['iface']), []).append((alt, ep))

    for (side, ifnum), items in groups.items():
        alts = []
        channels = 0
        for alt, ep in items:
            fmt = (alt['formats'] or [{}])[0]
            bits = fmt.get('bits')
            subslot = fmt.get('subslot') or ((bits or 0) // 8)
            ch = alt.get('channels') or fmt.get('channels') or 0
            channels = ch or channels
            alts.append({
                'alt': alt['alt'], 'bits': bits, 'subslot': subslot,
                'max_packet': ep['max_packet'], 'interval': ep['interval'],
                'sync': ep['sync'], 'endpoint': ep['address'],
                'samfreq_type': fmt.get('samfreq_type'),
                'rates': list(fmt.get('rates') or []),
                'rate_ranges': [list(r) for r in (fmt.get('rate_ranges') or [])],
                'channels': ch,
            })
        alts.sort(key=lambda a: a['alt'])
        cur = {'iface': ifnum, 'endpoint': alts[0]['endpoint'],
               'channels': channels, 'uac2': uac2, 'alts': alts}
        if out.get(side) is None or out[side]['iface'] > ifnum:
            out[side] = cur
    return out


def _expand_range(lo, hi, res):
    """区间 → 常见音频速率列表（只挑人能用的值）。"""
    if not hi or lo > hi:
        return []
    out = []
    for r in COMMON_RATES:
        if lo <= r <= hi:
            if res and res > 1 and (r - lo) % res:
                continue
            out.append(int(r))
    if not out and hi >= lo:
        out = [int(lo)]
    return out


def query_uac1_ranges(fd_obj, playback, notes):
    """UAC1 的采样率不在时钟源里（UAC1 没有那个实体），而在「端点控制」：
      bmRequestType = 0xA2 (IN | class | endpoint)
      bRequest      = 0x82 GET_MIN / 0x83 GET_MAX / 0x84 GET_RES
      wValue        = 0x0100 (SAMPLING_FREQ_CONTROL)
      wIndex        = 端点地址
      数据 3 字节小端（24 位赫兹）；UAC1 用 GET 请求号区分控制类型，和 UAC2 不同。
    返回 ([(min,max,res)...], 成功?, 说明)。
    """
    if not fd_obj:
        return [], False, 'no-fd'
    if not playback:
        return [], False, 'no-playback'
    got = []
    ok_any = False
    for alt in playback.get('alts') or []:
        ep = str(alt.get('endpoint') or '')
        try:
            epno = int(ep, 16) if ep.lower().startswith('0x') else int(ep)
        except ValueError:
            continue
        vals = {}
        for name, req in (('min', 0x82), ('max', 0x83), ('res', 0x84)):
            d, err = fd_obj.ctrl(0xA2, req, CS_SAM_FREQ << 8, epno & 0xFF, 3)
            if not d or len(d) < 3:
                notes.append('UAC1 端点 %s 读 %s 失败：%s'
                             % (alt.get('endpoint'), name, _errno_text(err)))
            else:
                vals[name] = _u24(d, 0)
        if 'min' in vals and 'max' in vals:
            ok_any = True
            got.append([vals['min'], vals['max'], vals.get('res') or 1])
    if ok_any:
        return got, True, 'uac1-endpoint'
    return [], False, 'uac1-fail'


def query_clock_ranges(fd_obj, ac, notes):
    """向每个时钟源发 GET_RANGE。返回 (ranges, source_ok, 说明)。"""
    if not fd_obj:
        notes.append('没有可用的 fd，无法向时钟源查采样率')
        return [], False, 'no-fd'
    if not ac:
        notes.append('没解析到 AudioControl 接口，无从查询时钟源')
        return [], False, 'no-ac'
    clocks = [c for c in (ac.get('clock_sources') or [])
              if c.get('programmable') or c.get('has_freq_control')]
    if not clocks:
        notes.append('这颗设备的时钟源不是可编程的（描述符里 bmAttributes 没有可编程位），'
                     '采样率只能来自描述符或端点推算')
        return [], False, 'not-programmable'
    iface = ac.get('iface', 0)
    ranges = []
    ok_any = False
    last_err = 0
    for clk in clocks:
        cid = clk.get('id')
        widx = ((cid & 0xFF) << 8) | (iface & 0xFF)
        head, err = fd_obj.ctrl(0xA1, REQ_RANGE, CS_SAM_FREQ << 8, widx, 2)
        if not head or len(head) < 2:
            last_err = err
            notes.append('时钟源 %d 的 GET_RANGE 被拒：%s' % (cid, _errno_text(err)))
            continue
        n = _u16(head, 0)
        if n <= 0 or n > 64:
            notes.append('时钟源 %d 返回的子区间数不合理（%d）' % (cid, n))
            continue
        body, err = fd_obj.ctrl(0xA1, REQ_RANGE, CS_SAM_FREQ << 8, widx, 2 + 12 * n)
        if not body or len(body) < 2 + 12 * n:
            last_err = err
            notes.append('时钟源 %d 的区间内容读取失败：%s' % (cid, _errno_text(err)))
            continue
        ok_any = True
        for k in range(n):
            lo = _u32(body, 2 + 12 * k)
            hi = _u32(body, 6 + 12 * k)
            res = _u32(body, 10 + 12 * k)
            ranges.append([lo, hi, res, cid])
    if ok_any:
        return ranges, True, 'ok'
    if last_err == 16:
        notes.append('接口被内核驱动占着（usbfs 对「发给接口」的类请求回 EBUSY），'
                     '所以采样率表读不到。'
                     '换台电脑（桌面 Linux，接口没被 snd-usb-audio 占）或加 --detach '
                     '都试过；--detach 需要内核支持 USBDEVFS_DISCONNECT，'
                     '不支持时会立刻报 ENOTTY。')
    return [], False, 'errno-%d' % last_err


# ---------------------------------------------------------------- 汇总 / 输出

def build_summary(report, clock_ranges, clock_ok, clock_note, speed, speed_note,
                  trust_trial=False, uac1_ranges=()):
    """把解析结果汇总成「位深 / 采样率」清单，写清每个数字的来源。"""
    notes = report.setdefault('notes', [])
    pb = report.get('playback') or {}
    alts = pb.get('alts') or []
    channels = pb.get('channels') or 0

    bits = sorted({a['bits'] for a in alts if a.get('bits')})
    desc_rates = set()
    desc_ranges = []
    for a in alts:
        desc_rates.update(a.get('rates') or [])
        for r in (a.get('rate_ranges') or []):
            desc_ranges.append(r)
            desc_rates.update(_expand_range(r[0], r[1], r[2]))

    rates = set(desc_rates)
    confirmed = set()
    source = '格式描述符' if desc_rates else '未知'
    if clock_ok:
        for lo, hi, res, cid in clock_ranges:
            if lo == hi:
                confirmed.add(int(lo))
            rates.update(_expand_range(lo, hi, res))
        source = '时钟源 GET_RANGE（最准）'
        if desc_rates:
            source += ' + 格式描述符'
    if uac1_ranges:
        for lo, hi, res in uac1_ranges:
            if lo == hi:
                confirmed.add(int(lo))
            rates.update(_expand_range(lo, hi, res))
        tag = 'UAC1 端点 GET_MIN/MAX/RES（最准）'
        source = tag if not clock_ok else (source + ' + ' + tag)

    ceilings = []
    for a in alts:
        c = _endpoint_ceiling(a, speed, channels)
        a['max_rate_endpoint'] = c
        if c:
            ceilings.append(c)
    ceiling = max(ceilings) if ceilings else 0
    if not rates and ceiling:
        source = '端点包长反推（只有上限，密度靠猜）'
        notes.append('没有可读的速率表：端点反推的上限是 %d Hz；'
                     '真实支持列表需要向时钟源 GET_RANGE' % ceiling)

    per_bit = {}
    for a in alts:
        if a.get('bits'):
            per_bit[str(a['bits'])] = max(per_bit.get(str(a['bits']), 0),
                                          a.get('max_rate_endpoint') or 0)

    # SET_CUR 试探出来的结果：设备回读一致才算数
    trial = report.get('rate_trial') or {}
    trial_ok = set()
    for _cid, res in trial.items():
        for _r, v in res.items():
            if v.get('ok'):
                trial_ok.add(int(_r))
    if trial_ok:
        only = sorted(trial_ok - set(confirmed) - set(rates))
        # 重要教训（2026-12 实测 06cb:1594 CX31993）：
        # SET_CUR 被接受、GET_CUR 回读一致，都不等于「能正常出声」——
        # 那颗芯片 88200 回读正常但播放是撕裂的，176400 / 352800 干脆没声音。
        # 所以默认【不】把试探结果并进采样率清单，只做「可疑项」列出来。
        if trust_trial:
            rates.update(trial_ok)
            source += ' + SET_CUR 试探（寄存器接受，未验证能否出声）'
        notes.append('SET_CUR 试探：%d 个速率寄存器接受（回读一致），其中描述符没声明的：%s'
                     % (len(trial_ok), only or '无'))
        if only and not trust_trial:
            notes.append('注意：寄存器接受 ≠ 能正常播放。实测同款芯片里 88200 会撕裂、'
                         '176400/352800 完全没声音 —— 这些值没并入采样率清单，'
                         '要并入加 --trust-trial（风险自负）')

    by_clock = {}
    for lo, hi, res, cid in clock_ranges:
        lst = by_clock.setdefault(str(cid), set())
        lst.update(_expand_range(lo, hi, res))
    by_clock = {k: sorted(v) for k, v in by_clock.items()}

    # 完整支持矩阵：时钟给的速率 × 描述符给的位深。
    # UAC2 里速率由时钟源决定、位深由 alt setting 决定，两者正交，
    # 端口带宽 = 速率 × 子帧 × 声道，384k/32bit/2ch = 48 B/µ帧 ≤ 端点 384 B，够。
    matrix = []
    depth_alt = {}
    for a in alts:
        if a.get('bits') and a['bits'] not in depth_alt:
            depth_alt[a['bits']] = a['alt']
    for r in sorted(rates):
        row = {'rate': r, 'bits': {}}
        for b in bits:
            row['bits'][str(b)] = {'supported': True, 'alt': depth_alt.get(b)}
        matrix.append(row)

    rate_list = sorted(rates)

    # 每个 alt 自己带一份「实际可用采样率」——和独占检测输出（==== alt[n] 那种）对齐，
    # 看 JSON 时不用再绕到 clock 里才知道 16bit 到底能吃哪些速率
    by_alt = []
    for a in alts:
        by_alt.append({
            'alt': a.get('alt'),
            'bit_depth': a.get('bits'),
            'subslot_bytes': a.get('subslot'),
            'endpoint': a.get('endpoint'),
            'max_packet': a.get('max_packet'),
            'interval': a.get('interval'),
            'max_rate': a.get('max_rate_endpoint'),
            'sample_rates': rate_list,
            'sample_rates_source': source,
        })

    report['summary'] = {
        'bit_depths': bits,
        'rates_by_clock': by_clock,
        'support_matrix': matrix,
        'sample_rates': sorted(rates),
        'confirmed_rates': sorted(confirmed),
        'trial_supported': sorted(trial_ok),
        'trial_only': sorted(trial_ok - set(confirmed)),
        'rate_count': len(rates),
        'rate_source': source,
        'rate_ranges': ([{'min': lo, 'max': hi, 'step': res, 'clock_id': cid}
                         for lo, hi, res, cid in clock_ranges]
                        + [{'min': lo, 'max': hi, 'step': res,
                            'clock_id': 'endpoint'}
                           for lo, hi, res in uac1_ranges]),
        'endpoint_ceiling': ceiling,
        'max_rate_per_bit_depth': per_bit,
        'channels': channels,
        'speed': speed,
        'speed_note': speed_note,
        'clock_query': clock_note,
    }

    # 放在最前面的「一眼看懂」块：位深 / 采样率 / 每个位深能吃的速率 / 每个 alt 的速率
    matrix_flat = {'%dbit' % b: rate_list for b in bits}
    report['supported'] = {
        'device': '%s:%s' % ((report.get('device') or {}).get('vid'),
                             (report.get('device') or {}).get('pid')),
        'name': (report.get('strings') or {}).get('product') or '',
        'uac_version': 'UAC2' if (report.get('ac') or {}).get('uac2') else 'UAC1',
        'channels': channels,
        'bit_depths': bits,
        'sample_rates': rate_list,
        'rate_source': source,
        'by_bit_depth': matrix_flat,
        'by_alt': by_alt,
        'combinations': len(bits) * len(rate_list),
        'not_verified': sorted(trial_ok - set(confirmed) - set(rate_list)),
    }
    ordered = {'supported': report.pop('supported')}
    ordered.update(report)
    report.clear()
    report.update(ordered)
    return report


def guess_speed(fd_obj, dev, notes, uac2=None):
    """设备速率等级：ioctl 优先，其次按 UAC1/UAC2 + bcdUSB 猜（并注明是猜的）。"""
    if fd_obj:
        sp, note = fd_obj.get_speed()
        if sp:
            name = {1: 'low', 2: 'full', 3: 'high', 4: 'super', 5: 'super+'}.get(
                sp, 'speed-%d' % sp)
            return name, 'USBDEVFS_GET_SPEED 报告：%s' % name
        if note:
            notes.append(note)
    bcd = dev.get('bcd_usb_raw') or 0
    if uac2 is False:
        # UAC1 的年代/形态决定了基本都是全速（12Mbps、1ms 帧）：
        # AB13X(0020:0b21) 就是这种，按高速算会把端点上限算成 768kHz（明显不合理）
        speed = 'full'
        notes.append('UAC1 设备按全速推断（1000 包/秒）：端点上限算法跟着用 1ms 帧')
        return speed, 'UAC1 推断全速'
    speed = 'high' if bcd >= 0x0200 else 'full'
    notes.append('速率等级按 bcdUSB=%s 推断为 %s（高速=8000 包/秒，全速=1000 包/秒）'
                 % (dev.get('bcd_usb'), '高速' if speed == 'high' else '全速'))
    return speed, '按 bcdUSB 推断'


def resolve_out_path(path=None):
    cands = [path] if path else [DEFAULT_OUT,
                                 os.path.join(os.getcwd(), '模拟输出.json')]
    for c in cands:
        if not c:
            continue
        d = os.path.dirname(os.path.abspath(c)) or '.'
        try:
            os.makedirs(d, exist_ok=True)
            probe = c if os.path.exists(c) else None
            if probe is None:
                with open(c, 'w', encoding='utf-8') as f:
                    f.write('')
            return c
        except Exception:
            continue
    return os.path.join(os.getcwd(), '模拟输出.json')


def save_json(report, path):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    return path


def print_human(report, out_path=None):
    s = report.get('summary') or {}
    dev = report.get('device') or {}
    ac = report.get('ac') or {}
    pb = report.get('playback') or {}
    cfg = report.get('config') or {}
    line = '=' * 62
    print()
    print(line)
    print('🎧 USB DAC 能力清单（dacdesc %s）' % VERSION)
    print(line)
    print('  设备      : %s:%s  %s' % (dev.get('vid'), dev.get('pid'),
                                      (report.get('strings') or {}).get('product', '')
                                      or '(无产品名)'))
    print('  厂商      : %s' % ((report.get('strings') or {}).get('manufacturer') or '-'))
    print('  USB 版本  : %s（速率等级 %s）' % (dev.get('bcd_usb'), s.get('speed')))
    print('  音频协议  : %s   ADC 版本 %s' % ('UAC2' if ac.get('uac2') else 'UAC1',
                                              ac.get('bcd_adc')))
    print('  接口      : AC=%s  播放 AS=%s  录音 AS=%s'
          % (ac.get('iface'), pb.get('iface'),
             (report.get('capture') or {}).get('iface', '无')))
    print('  声道      : %s' % (s.get('channels') or '-'))
    print('  配置总长  : %s 字节 / 最大电流 %s mA'
          % (cfg.get('wTotalLength'), cfg.get('max_power_ma')))
    print('-' * 62)
    print('  【位深】', ', '.join('%d-bit' % b for b in s.get('bit_depths') or []) or '未解析到')
    print('  【采样率】', ', '.join(str(r) for r in s.get('sample_rates') or [])
          or '未能确定')
    print('  来源      : %s' % s.get('rate_source'))
    if s.get('confirmed_rates'):
        print('  设备确认  : %s' % ', '.join(str(r) for r in s['confirmed_rates']))
    if s.get('endpoint_ceiling'):
        print('  端点上限  : %d Hz（包长反推，仅供参考）' % s['endpoint_ceiling'])
    if s.get('rate_ranges'):
        for r in s['rate_ranges']:
            print('  时钟区间  : %d .. %d Hz  步进 %d  （时钟源 %s）'
                  % (r['min'], r['max'], r['step'], r['clock_id']))
    trial = report.get('rate_trial') or {}
    if trial:
        print('-' * 62)
        print('  逐频率试探（SET_CUR 后 GET_CUR 回读一致 = 寄存器接受，'
              '不等于能出声）')
        for cid, res in trial.items():
            okr = sorted(r for r, v in res.items() if v.get('ok'))
            bad = sorted(r for r, v in res.items() if not v.get('ok'))
            print('    时钟源 %s 通过 %d 项: %s' % (cid, len(okr),
                                              ', '.join(str(x) for x in okr) or '无'))
            if bad:
                print('             拒绝 %d 项: %s' % (len(bad),
                                                 ', '.join(str(x) for x in bad)))
        if s.get('trial_only'):
            print('  描述符没写但寄存器接受: %s（未验证能否出声，默认不计入清单）'
                  % ', '.join(str(x) for x in s['trial_only']))
    if s.get('support_matrix') and s.get('sample_rates'):
        print('-' * 62)
        print('  完整支持矩阵（采样率 × 位深）')
        head = '    %-10s' % '采样率'
        for b in s.get('bit_depths') or []:
            head += ' %-7s' % ('%d-bit' % b)
        print(head)
        for row in s['support_matrix']:
            line = '    %-10s' % ('%d Hz' % row['rate'])
            for b in s.get('bit_depths') or []:
                cell = row['bits'].get(str(b)) or {}
                line += ' %-7s' % ('✔ alt%s' % cell.get('alt') if cell.get('supported') else '—')
            print(line)
        if s.get('rates_by_clock'):
            parts = []
            for cid, lst in s['rates_by_clock'].items():
                parts.append('时钟 %s: %d 项' % (cid, len(lst)))
            print('  各时钟源: %s' % ' / '.join(parts))
        print('  说明: 速率由时钟源定、位深由 alt 决定，两者正交可自由组合')
    print('-' * 62)
    if pb.get('alts'):
        print('  播放 alt 表：')
        print('    %-4s %-6s %-8s %-10s %-8s %s'
              % ('alt', '位深', '子帧', '单包上限', '间隔', '反推上限'))
        for a in pb['alts']:
            print('    %-4s %-6s %-8s %-10s %-8s %s'
                  % (a['alt'], (str(a['bits']) + 'bit') if a.get('bits') else '-',
                     a.get('subslot'), a.get('max_packet'), a.get('interval'),
                     ('%d Hz' % a['max_rate_endpoint']) if a.get('max_rate_endpoint') else '-'))
        for row in (report.get('supported') or {}).get('by_alt') or []:
            print('    alt %-2s %-7s rates: %s'
                  % (row['alt'], '%dbit' % row['bit_depth'] if row.get('bit_depth') else '-',
                     ' '.join(str(x) for x in row.get('sample_rates') or []) or '未知'))
    print('-' * 62)
    clocks = ac.get('clock_sources') or []
    if clocks:
        print('  时钟源：', '; '.join('ID %s（%s%s）'
                                 % (c['id'], c.get('type'),
                                    '，可编程' if c.get('programmable') else '')
                                 for c in clocks))
    fus = ac.get('feature_units') or []
    if fus:
        print('  音量控制：', '; '.join('Unit %s %s'
                                  % (u['id'], '支持音量' if u['has_volume'] else '无音量')
                                  for u in fus))
    for n in (report.get('notes') or []):
        print('  · ' + n)
    if out_path:
        print(line)
        print('  已写入：%s' % out_path)
    print(line)
    print()


# ---------------------------------------------------------------- 来源 / 主流程

def _termux_usb_bin():
    for p in ('/data/data/com.termux/files/usr/bin/termux-usb',):
        if os.path.exists(p):
            return p
    from shutil import which
    return which('termux-usb')


def _termux_devices(tu):
    try:
        out = subprocess.check_output([tu, '-l'], stderr=subprocess.DEVNULL)
        text = out.decode('utf-8', 'replace')
    except Exception:
        return []
    try:
        data = json.loads(text)
        return [d for d in data if isinstance(d, str)]
    except Exception:
        # 有些版本会在 JSON 前后混进告警文本，兜底用正则抠路径
        import re
        return re.findall(r'/dev/bus/usb/\d+/\d+', text)


def _exec_copy(self_path):
    """/sdcard 是 noexec，termux-usb -e 直接跑会 Permission denied：
    这种情况下把脚本复制到家目录（可执行）再跑。"""
    from shutil import copyfile
    if self_path.startswith(('/storage/', '/sdcard/')):
        # 按【原文件名】复制：dac_caps.py 复制成 dacdesc.py 的话，子进程 import dacdesc
        # 会 import 到自己（报 module 'dacdesc' has no attribute 'UsbFd'）
        dst = os.path.expanduser('~/.cache/' + os.path.basename(self_path))
        try:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            copyfile(self_path, dst)
            os.chmod(dst, 0o755)
            return dst
        except Exception:
            return self_path
    try:
        if not os.access(self_path, os.X_OK):
            os.chmod(self_path, 0o755)
    except Exception:
        pass
    return self_path


def _spawn_via_termux_usb(dev, extra):
    """让 termux-usb 把设备 fd 递给本脚本自己（会弹一次系统授权框）。"""
    tu = _termux_usb_bin()
    self_path = _exec_copy(os.path.abspath(sys.argv[0]))
    # 这个 termux-usb 版本不接受「设备后面的额外参数」→ 用一层 shell wrapper 传
    if extra:
        import shlex
        wrapper = os.path.expanduser('~/.cache/dacdesc-run.sh')
        try:
            os.makedirs(os.path.dirname(wrapper), exist_ok=True)
            with open(wrapper, 'w', encoding='utf-8') as f:
                f.write('#!/data/data/com.termux/files/usr/bin/sh\n')
                f.write('exec "%s" --fd "$1" %s\n'
                        % (self_path, ' '.join(shlex.quote(a) for a in extra)))
            os.chmod(wrapper, 0o755)
            prog = wrapper
        except Exception:
            prog = self_path
    else:
        prog = self_path
    cmd = [tu, '-r', '-e', prog, dev]
    sys.stderr.write('  通过 termux-usb 申请设备：%s\n' % ' '.join(cmd))
    return subprocess.call(cmd)


def acquire(args):
    """返回 (fd_obj, dev_bytes, cfg_bytes, meta, notes)。"""
    notes = []
    meta = {'source': '', 'frames': [], 'label': ''}

    hex_path = args.hex
    if hex_path is None and args.stdin_hex:
        hex_path = '-'
    if hex_path:
        text = sys.stdin.read() if hex_path == '-' else \
            open(hex_path, 'r', encoding='utf-8', errors='replace').read()
        blob = read_dump_text(text)
        dev, cfg = split_dump(blob)
        meta['source'] = 'hex dump（%s）' % ('stdin' if hex_path == '-' else hex_path)
        notes.append('离线解析：共 %d 字节（设备描述符 %d 字节 / 配置 %d 字节）'
                     % (len(blob), len(dev), len(cfg)))
        return None, dev, cfg, meta, notes

    fd_obj = None
    if args.fd is not None:
        fd_obj = UsbFd(args.fd, 'usbfs fd %d' % args.fd)
    elif os.environ.get('TERMUX_USB_FD'):
        fd_obj = UsbFd(os.environ['TERMUX_USB_FD'], 'TERMUX_USB_FD')
    elif args.dev:
        try:
            fd = os.open(args.dev, os.O_RDWR)
        except Exception as exc:
            raise RuntimeError('打不开 %s：%s' % (args.dev, exc))
        fd_obj = UsbFd(fd, args.dev)
    if fd_obj is None:
        raise RuntimeError('没有指定数据来源')

    try:
        real = os.readlink('/proc/self/fd/%d' % fd_obj.fd)
        meta['label'] = real
    except Exception:
        real = ''
    info = read_descriptors(fd_obj, want_strings=not args.no_strings)
    meta['source'] = 'usbfs fd %d%s' % (fd_obj.fd, ('（%s）' % real) if real else '')
    meta['frames'] = info['device']
    notes.extend(info['notes'])
    meta['strings'] = info['strings']
    return fd_obj, info['device'], info['config'], meta, notes



# ---------------------------------------------------------------- 逐频率试探

PROBE_RATES = (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 64000,
               88200, 96000, 128000, 176400, 192000, 256000, 352800, 384000,
               705600, 768000)


def _clock_index(ac, clock_id):
    return ((clock_id & 0xFF) << 8) | ((ac.get('iface', 0)) & 0xFF)


def clock_get_cur(fd_obj, ac, clock_id):
    """读时钟源当前采样率（UAC2 SAM_FREQ_CONTROL CUR，4 字节）。"""
    d, err = fd_obj.ctrl(0xA1, REQ_CUR, CS_SAM_FREQ << 8,
                         _clock_index(ac, clock_id), 4)
    if not d or len(d) < 4:
        return None, err
    return _u32(d, 0), 0


def clock_set_cur(fd_obj, ac, clock_id, rate):
    """写时钟源采样率。返回 (成功?, errno)。"""
    payload = int(rate).to_bytes(4, 'little')
    buf = ctypes.create_string_buffer(payload, 4)
    xfer = _CtrlXfer(0x21, REQ_CUR, CS_SAM_FREQ << 8,
                     _clock_index(ac, clock_id), 4, 1500,
                     ctypes.cast(buf, ctypes.c_void_p))
    try:
        ret = fd_obj._c().ioctl(fd_obj.fd, ctypes.c_ulong(USBDEVFS_CONTROL),
                                ctypes.byref(xfer))
    except Exception:
        return False, -1
    err = ctypes.get_errno()
    return (ret >= 0), err


def trial_rates(fd_obj, ac, clock_ids, rates=None, notes=None,
                restore=True):
    """逐个频率 SET_CUR + GET_CUR 回读，看设备到底吃不吃。

    描述符里没写的速率，有的芯片照样能锁（固件懒得列），
    这个函数就是用来把「没声明但能用」和「真不支持」分开的。
    返回 {clock_id: {rate: {'ok': bool, 'err': int, 'readback': int|None}}}
    """
    notes = notes if notes is not None else []
    rates = list(rates or PROBE_RATES)
    out = {}
    for cid in clock_ids:
        orig, err = clock_get_cur(fd_obj, ac, cid)
        if orig is None:
            notes.append('时钟源 %s 读不到当前采样率：%s' % (cid, _errno_text(err)))
            continue
        notes.append('时钟源 %s 当前采样率 %d Hz（试探完会写回）' % (cid, orig))
        result = {}
        for r in rates:
            ok, err = clock_set_cur(fd_obj, ac, cid, r)
            if not ok:
                result[int(r)] = {'ok': False, 'err': err, 'readback': None}
                continue
            back, err2 = clock_get_cur(fd_obj, ac, cid)
            result[int(r)] = {
                'ok': bool(back == r),
                'err': 0 if back == r else err2,
                'readback': back,
            }
        out[str(cid)] = result
        if restore and orig:
            clock_set_cur(fd_obj, ac, cid, orig)
            now, _ = clock_get_cur(fd_obj, ac, cid)
            notes.append('时钟源 %s 已写回 %s Hz（当前读回 %s）'
                         % (cid, orig, now))
    return out

def _say(msg):
    """进度提示走 stderr 并立刻 flush（stdout 留给人看的清单）。"""
    sys.stderr.write('  [dacdesc] %s\n' % msg)
    sys.stderr.flush()


_PENDING = {'fd': None, 'detached': [], 'claimed': []}


def install_restore_handler():
    """被 SIGTERM/SIGINT 打断时，先把驱动/接口还回去再退出。

    为什么要：解绑 snd-usb-audio 之后如果进程被外面 kill 掉（probe_caps 超时就是这么干的），
    接口会一直处于"无驱动"状态 —— 系统音频没了，得拔插才能恢复。
    """
    def _handler(signum, frame):
        try:
            fd = _PENDING.get('fd')
            if fd is not None and (_PENDING.get('detached') or _PENDING.get('claimed')):
                sys.stderr.write('  [dacdesc] 收到信号 %s，先把接口/驱动还回去…\n' % signum)
                sys.stderr.flush()
                _restore(fd, list(_PENDING.get('detached') or []),
                         list(_PENDING.get('claimed') or []), [])
        except Exception:
            pass
        os._exit(1)

    for _sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            signal.signal(_sig, _handler)
        except Exception:
            pass


def mark_pending(fd_obj, detached, claimed):
    _PENDING['fd'] = fd_obj
    _PENDING['detached'] = list(detached or [])
    _PENDING['claimed'] = list(claimed or [])


def clear_pending():
    _PENDING['fd'] = None
    _PENDING['detached'] = []
    _PENDING['claimed'] = []


def _detach_for_probe(fd_obj, ac, notes):
    """读采样率前的接管：摘掉 snd-usb-audio，再 claim 音频接口。

    类请求（GET_RANGE）是发给接口的，usbfs 要求「该接口归本进程」才放行，
    所以这一步解绑 + claim 是必需的。返回 (解绑的接口, claim 到的接口)。
    """
    _say('解绑 snd-usb-audio…（要等系统放开设备，播放中的话可能久一点）')
    detached = fd_obj.detach_audio_driver(notes)
    if not detached:
        notes.append('没有找到可解绑的 snd-usb-audio（可能已经被别的进程让开了）')
    want = []
    if ac and ac.get('iface') is not None:
        want.append(ac['iface'])
    for i in detached:
        if i not in want:
            want.append(i)
    claimed = []
    for ifno in want:
        _say('claim 接口 %d…' % ifno)
        ok, err = fd_obj.claim(ifno)
        if ok:
            claimed.append(ifno)
        elif err in (114, 22):          # EALREADY / EINVAL：DISCONNECT_CLAIM 已归我
            claimed.append(ifno)
            notes.append('接口 %d 已由 DISCONNECT_CLAIM 接管' % ifno)
        else:
            notes.append('claim 接口 %d 失败：%s' % (ifno, _errno_text(err)))
    return detached, claimed


def _settle(sec=None):
    """绑回驱动后给内核一点时间（可用 DACDESC_SETTLE 调，默认 0.3 秒）。"""
    import time
    try:
        sec = float(os.environ.get('DACDESC_SETTLE', '0.3')) if sec is None else sec
    except Exception:
        sec = 0.3
    if sec > 0:
        time.sleep(sec)


def _restore(fd_obj, detached, claimed, notes):
    """把接口还回去：先 release，再把驱动绑回来。"""
    _say('交还接口：release + 重新绑定驱动…')
    for ifno in claimed:
        ok, err = fd_obj.release(ifno)
        if not ok and err not in (19, 22, 2):
            notes.append('释放接口 %d 失败：%s' % (ifno, _errno_text(err)))
    if detached:
        fd_obj.reconnect_driver(detached, notes)



# ---------------------------------------------------------------- 自检

def _mk_uac1_cfg(rates=(44100, 48000), bits=16):
    """造一份 UAC1 配置描述符（带 tSamFreq 列表），用来离线验证解析。"""
    def desc(*b):
        return bytes([len(b) + 1] + list(b))

    iface_ac = desc(0x04, 0x00, 0x00, 0x00, 0x01, 0x01, 0x00, 0x00)
    header = desc(0x24, AC_HEADER, 0x00, 0x01, 0x1E, 0x00, 0x01, 0x01)
    iterm = desc(0x24, AC_INPUT_TERMINAL, 0x01, 0x01, 0x01, 0x00, 0x02,
                 0x03, 0x00, 0x00, 0x00)
    iface_as0 = desc(0x04, 0x01, 0x00, 0x00, 0x01, 0x02, 0x00, 0x00)
    iface_as1 = desc(0x04, 0x01, 0x01, 0x01, 0x01, 0x02, 0x00, 0x00)
    as_gen = desc(0x24, AS_GENERAL, 0x01, 0x01, 0x00, 0x01)
    fmt = bytes([8 + 3 * len(rates), 0x24, AS_FORMAT_TYPE, 0x01, 0x02,
                 bits // 8, bits, len(rates)])
    for r in rates:
        fmt += bytes([r & 0xFF, (r >> 8) & 0xFF, (r >> 16) & 0xFF])
    ep = desc(0x05, 0x01, 0x09, 0xC0, 0x00, 0x01, 0x00, 0x00)
    body = iface_ac + header + iterm + iface_as0 + iface_as1 + as_gen + fmt + ep
    total = len(body) + 9
    head = bytes([9, DT_CONFIG, total & 0xFF, (total >> 8) & 0xFF,
                  0x02, 0x01, 0x00, 0x80, 0x32])
    return head + body


def _mk_uac2_cfg(lo=44100, hi=192000, bits=32):
    """造一份 UAC2 配置描述符：FORMAT_TYPE 里写「连续区间」。"""
    def desc(*b):
        return bytes([len(b) + 1] + list(b))

    iface_ac = desc(0x04, 0x00, 0x00, 0x00, 0x01, 0x01, 0x20, 0x00)
    header = desc(0x24, AC_HEADER, 0x00, 0x02, 0x00, 0x0A, 0x00, 0x00, 0x01)
    clock = desc(0x24, AC_CLOCK_SOURCE, 0x09, 0x03, 0x07, 0x00, 0x00)
    iterm = desc(0x24, AC_INPUT_TERMINAL, 0x01, 0x01, 0x01, 0x00, 0x09,
                 0x02, 0x03, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00)
    iface_as0 = desc(0x04, 0x01, 0x00, 0x00, 0x01, 0x02, 0x20, 0x00)
    iface_as1 = desc(0x04, 0x01, 0x01, 0x01, 0x01, 0x02, 0x20, 0x00)
    as_gen = desc(0x24, AS_GENERAL, 0x01, 0x00, 0x01, 0x01, 0x00, 0x00, 0x00,
                  0x02, 0x02, 0x03, 0x00, 0x00, 0x00, 0x00)
    fmt = bytes([7 + 8, 0x24, AS_FORMAT_TYPE, 0x01, bits // 8, bits, 0x00])
    fmt += lo.to_bytes(4, 'little') + hi.to_bytes(4, 'little')
    ep = desc(0x05, 0x01, 0x0D, 0x00, 0x01, 0x01, 0x00, 0x00)
    body = iface_ac + header + clock + iterm + iface_as0 + iface_as1 + as_gen + fmt + ep
    total = len(body) + 9
    head = bytes([9, DT_CONFIG, total & 0xFF, (total >> 8) & 0xFF,
                  0x02, 0x01, 0x00, 0x80, 0x32])
    return head + body


class _FakeFd(object):
    """假的 fd：只回 GET_RANGE，用来验证「读时钟源」那条路。"""

    def __init__(self, ranges):
        self.ranges = ranges

    def ctrl(self, rt, rq, wval, widx, length, timeout=0):
        if rt == 0xA1 and rq == REQ_RANGE:
            payload = len(self.ranges).to_bytes(2, 'little')
            for lo, hi, res in self.ranges:
                payload += (lo.to_bytes(4, 'little') + hi.to_bytes(4, 'little')
                            + res.to_bytes(4, 'little'))
            if length <= 2:
                return payload[:2], 0
            return payload[:length], 0
        return None, 16

    def get_speed(self):
        return 3, ''


def selftest():
    ok = True

    def check(name, cond, extra=''):
        nonlocal ok
        print('  %s %s %s' % ('✔' if cond else '✘', name, extra))
        ok = ok and bool(cond)

    dev = bytes([18, DT_DEVICE, 0x00, 0x02, 0, 0, 0, 64,
                 0xCB, 0x06, 0x94, 0x15, 0x00, 0x01, 1, 2, 3, 1])

    r1 = parse_config(dev, _mk_uac1_cfg())
    s1 = build_summary(r1, [], False, 'none', 'high', 'test')['summary']
    check('UAC1 位深', s1['bit_depths'] == [16], str(s1['bit_depths']))
    check('UAC1 离散采样率', s1['sample_rates'] == [44100, 48000], str(s1['sample_rates']))

    r2 = parse_config(dev, _mk_uac2_cfg())
    s2 = build_summary(r2, [], False, 'none', 'high', 'test')['summary']
    check('UAC2 位深', s2['bit_depths'] == [32], str(s2['bit_depths']))
    check('UAC2 区间展开含 192k', 192000 in s2['sample_rates'] and
          44100 in s2['sample_rates'], str(s2['sample_rates']))
    check('UAC2 时钟源可编程',
          (r2['ac']['clock_sources'] or [{}])[0].get('programmable') is True)

    fake = _FakeFd([(44100, 44100, 1), (48000, 48000, 1),
                    (96000, 96000, 1), (192000, 192000, 1)])
    notes = []
    ranges, good, note = query_clock_ranges(fake, r2['ac'], notes)
    s3 = build_summary(r2, ranges, good, note, 'high', 'test')['summary']
    check('GET_RANGE 解析', good and len(ranges) == 4, str(ranges))
    check('GET_RANGE 离散速率', s3['confirmed_rates'] == [44100, 48000, 96000, 192000],
          str(s3['confirmed_rates']))
    check('rate_source 标注', 'GET_RANGE' in s3['rate_source'], s3['rate_source'])

    fake2 = _FakeFd([(44100, 192000, 1)])
    ranges2, good2, note2 = query_clock_ranges(fake2, r2['ac'], [])
    s4 = build_summary(r2, ranges2, good2, note2, 'high', 't')['summary']
    check('连续区间 44.1k~192k 展开', 44100 in s4['sample_rates'] and
          176400 in s4['sample_rates'], str(s4['sample_rates']))

    # UAC1：全速下端点反推应该按 1000 包/秒算（216? 不，192/4*1000 = 48000）
    s5 = build_summary(r1, [], False, 'none', 'full', 'test')['summary']
    check('UAC1 全速端点上限', s5['endpoint_ceiling'] == 48000,
          str(s5['endpoint_ceiling']))

    class _FakeUac1Fd(object):
        def ctrl(self, rt, rq, wval, widx, length, timeout=0):
            if rt == 0xA2 and rq in (0x82, 0x83, 0x84):
                val = {0x82: 44100, 0x83: 96000, 0x84: 1}[rq]
                return val.to_bytes(3, 'little'), 0
            return None, 16

    notes_u1 = []
    u1_ranges, u1_ok, _ = query_uac1_ranges(_FakeUac1Fd(), r1.get('playback'),
                                            notes_u1)
    s6 = build_summary(r1, [], False, 'none', 'full', 'test',
                       uac1_ranges=u1_ranges)['summary']
    check('UAC1 GET_MIN/MAX/RES 解析', u1_ok and u1_ranges == [[44100, 96000, 1]],
          str(u1_ranges))
    check('UAC1 区间展开', 44100 in s6['sample_rates'] and
          96000 in s6['sample_rates'], str(s6['sample_rates']))

    # 没 fd 时不该崩，要给出说明
    notes3 = []
    _, good3, note3 = query_clock_ranges(None, r2['ac'], notes3)
    check('无 fd 时安全降级', (not good3) and bool(notes3), note3)

    # 离线 hex 解析
    dump = '\n'.join('%04d: %s' % (i, ' '.join('%02x' % b for b in
                                              _mk_uac1_cfg()[i:i + 16]))
                     for i in range(0, len(_mk_uac1_cfg()), 16))
    d, c = split_dump(read_dump_text(dump))
    check('hex dump 解析', len(c) == len(_mk_uac1_cfg()), '%d 字节' % len(c))

    print('  自检结果:', '全部通过' if ok else '有失败项')
    return 0 if ok else 1

def build_parser():
    p = argparse.ArgumentParser(
        prog='dacdesc.py',
        description='解析 USB DAC 描述符，列出支持的采样率与位深（fd / 设备节点 / hex 都行）',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='例子:\n'
               '  termux-usb -r -e tools/dacdesc.py /dev/bus/usb/001/002\n'
               '  python dacdesc.py                       # 自动找设备 + 弹授权\n'
               '  python dacdesc.py --fd 7 --detach       # 强制读时钟源区间\n'
               '  python dacdesc.py --dev /dev/bus/usb/001/002\n'
               '  python dacdesc.py --hex desc.txt -o 模拟输出.json\n')
    p.add_argument('slot', nargs='?', default=None,
                   help='termux-usb 递过来的 fd（也可以直接给设备节点路径）')
    p.add_argument('--fd', type=int, default=None, help='usbfs 文件描述符号')
    p.add_argument('--dev', default=None, help='设备节点，如 /dev/bus/usb/001/002')
    p.add_argument('--hex', default=None, help='离线解析 hex dump（- 表示 stdin）')
    p.add_argument('--stdin-hex', action='store_true', help='同 --hex -')
    p.add_argument('-o', '--out', default=None,
                   help='JSON 输出路径（默认 %s）' % DEFAULT_OUT)
    p.add_argument('--no-save', action='store_true', help='只打印，不写文件')
    p.add_argument('--json-only', action='store_true', help='只输出 JSON 到 stdout')
    p.add_argument('--no-strings', action='store_true', help='不读厂商/产品字符串')
    p.add_argument('--trust-trial', action='store_true',
                   help='把 SET_CUR 试探出来的速率也算进清单（寄存器接受≠真能出声，慎用）')
    p.add_argument('--note', action='append', default=None,
                   metavar='TEXT', help='往 JSON 的 notes 里追加一条说明（可多次）')
    p.add_argument('--try-rates', nargs='?', const='auto', default=None,
                   metavar='LIST',
                   help='逐频率 SET_CUR 试探（默认试全部常见速率；也可给 88200,176400）'
                        '，会隐式打开 --detach')
    p.add_argument('--detach', action='store_true',
                   help='强制解绑内核驱动去读时钟源（会中断系统音频，慎用）')
    p.add_argument('--selftest', action='store_true',
                   help='跑离线自检（造几份假描述符验证解析，不碰设备）')
    p.add_argument('--version', action='version', version='dacdesc %s' % VERSION)
    return p


def main(argv=None):
    _parser = build_parser()
    args = _parser.parse_args(argv)
    if args.selftest:
        return selftest()

    if args.try_rates is not None:
        args.detach = True

    if args.slot:
        if args.slot.isdigit() and args.fd is None and not args.dev:
            args.fd = int(args.slot)
        elif args.dev is None and not args.slot.isdigit():
            args.dev = args.slot

    if not any([args.fd is not None, args.dev, args.hex, args.stdin_hex,
                os.environ.get('TERMUX_USB_FD')]):
        tu = _termux_usb_bin()
        devs = _termux_devices(tu) if tu else []
        if tu and devs:
            extra = [a for a in (argv if argv is not None else sys.argv[1:])]
            return _spawn_via_termux_usb(devs[0] if len(devs) == 1 else devs[0], extra)
        sys.stderr.write('没给数据来源，也没找到 termux-usb。用法见 --help\n')
        return 2

    notes = []
    fd_obj = None
    try:
        fd_obj, dev_b, cfg_b, meta, aq_notes = acquire(args)
        notes.extend(aq_notes)
    except Exception as exc:
        sys.stderr.write('✘ %s\n' % exc)
        return 1

    report = parse_config(dev_b, cfg_b)
    report['notes'] = notes + (report.get('notes') or [])
    report['tool'] = {'name': 'dacdesc', 'version': VERSION}
    report['generated'] = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    report['host'] = {'platform': platform.platform(),
                      'python': platform.python_version(),
                      'source': meta.get('source', ''),
                      'device_node': meta.get('label', '')}
    report['strings'] = meta.get('strings', {})

    _uac2 = bool((report.get('ac') or {}).get('uac2'))
    speed, speed_note = guess_speed(fd_obj, report.get('device') or {},
                                    report['notes'], uac2=_uac2)
    # 需要读时钟源时，先接管接口（解绑 snd-usb-audio + claim），读完立刻还回去
    detached, claimed = [], []
    install_restore_handler()
    if fd_obj and args.detach:
        sys.stderr.write('  [接管] 正在解绑 snd-usb-audio 以读取时钟源…\n')
        detached, claimed = _detach_for_probe(fd_obj, report.get('ac'),
                                              report['notes'])
        mark_pending(fd_obj, detached, claimed)
    uac1_ranges = []
    try:
        ranges, clock_ok, clock_note = query_clock_ranges(fd_obj, report.get('ac'),
                                                          report['notes'])
        if not _uac2:
            uac1_ranges, _u1ok, _u1note = query_uac1_ranges(
                fd_obj, report.get('playback'), report['notes'])
        if fd_obj and args.try_rates:
            # 描述符里没声明的速率，逐个 SET_CUR 试一遍（有的芯片照样能锁）
            ac = report.get('ac') or {}
            clocks = [c['id'] for c in (ac.get('clock_sources') or [])
                      if c.get('programmable')]
            spec = args.try_rates
            if spec in ('auto', '', None):
                cand = list(PROBE_RATES)
            else:
                cand = []
                for tok in str(spec).replace(',', ' ').split():
                    try:
                        cand.append(int(tok))
                    except ValueError:
                        pass
                cand = cand or list(PROBE_RATES)
            if not clocks:
                report['notes'].append('没有可编程时钟源，跳过逐频率试探')
            else:
                _say('逐频率试探（SET_CUR + GET_CUR 回读，%d 个频率 × %d 个时钟）…'
                     % (len(cand), len(clocks)))
                report['rate_trial'] = trial_rates(fd_obj, ac, clocks, cand,
                                                   report['notes'])
                ok_list = []
                for cid, res in report['rate_trial'].items():
                    ok_list += [r for r, v in res.items() if v.get('ok')]
                report['notes'].append('试探通过（设备回读一致）的速率：%s'
                                       % (sorted(set(ok_list)) or '无'))
    finally:
        if detached or claimed:
            _restore(fd_obj, detached, claimed, report['notes'])
            clear_pending()
    report = build_summary(report, ranges, clock_ok, clock_note, speed, speed_note,
                           trust_trial=args.trust_trial, uac1_ranges=uac1_ranges)
    for extra_note in (args.note or []):
        report['notes'].append(extra_note)

    out_path = None
    if not args.no_save:
        out_path = resolve_out_path(args.out)
        try:
            save_json(report, out_path)
        except Exception as exc:
            sys.stderr.write('  ✘ 写 JSON 失败：%s\n' % exc)
            out_path = None

    if args.json_only:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print_human(report, out_path)
    if fd_obj and fd_obj.fd >= 0 and args.dev:
        fd_obj.close()
    return 0


if __name__ == '__main__':
    sys.exit(main())
