#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""phone_caps.py —— 把「这台手机自己能解/能输出什么」完整列出来（JSON + 人看的表）。

数据全部来自系统里只读文件（Termux 免 root 就能读）：
  /vendor/etc/audio_io_policy.conf            高通 HAL 的 io 策略（输出/输入档位、采样率、位宽、格式）
  /vendor/etc/audio_policy_configuration.xml  Android AudioPolicy（mixPort/devicePort，含 USB、蓝牙）
  /vendor/etc/media_codecs*.xml               硬件/软件解码器
  getprop                                     机型、SoC、Android 版本、hifi 开关

为什么要它
  Poweramp 那个「音频输出检测」读的就是 audio_io_policy.conf：
  它给出 direct_pcm_24 -> 44100|48000|88200|96000|176400|192000|352800|384000，
  这才是这台机 PCM 直出的真实上限（不是 audio_policy_configuration 里那个 48k/16bit）。
  两份文件说的是两回事：
    audio_policy_configuration.xml 的 primary 48k/16bit = 「混音后的默认出口」；
    audio_io_policy.conf 的 direct_pcm_24/32          = 「不混音直出」的高码率通路。

用法
  ./phone_caps.py                  打表 + JSON
  ./phone_caps.py --json           只给 JSON
  ./phone_caps.py -o 手机能力.json  写文件
"""

import argparse
import datetime
import glob
import json
import os
import platform
import re
import subprocess
import sys

VERSION = '1.0'

# 各家放的位置不太一样（/vendor/etc、/odm/etc、/system/etc），按顺序找第一个存在的
_CONF_CANDS = (
    os.environ.get('PHONE_IO_POLICY'),
    '/vendor/etc/audio_io_policy.conf',
    '/odm/etc/audio_io_policy.conf',
    '/system/etc/audio_io_policy.conf',
)
_POLICY_CANDS = (
    os.environ.get('PHONE_AUDIO_POLICY'),
    '/vendor/etc/audio_policy_configuration.xml',
    '/odm/etc/audio_policy_configuration.xml',
    '/system/etc/audio_policy_configuration.xml',
)


def _first_existing(cands):
    for c in cands:
        if c and os.path.exists(c):
            return c
    return cands[1] if len(cands) > 1 else ''


CONF = _first_existing(_CONF_CANDS)
POLICY_XML = _first_existing(_POLICY_CANDS)
CODEC_GLOBS = ('/vendor/etc/media_codecs*.xml',
               '/system/etc/media_codecs*.xml',
               '/product/etc/media_codecs*.xml')

FMT_BITS = {
    'AUDIO_FORMAT_PCM_16_BIT': 16,
    'AUDIO_FORMAT_PCM_8_BIT': 8,
    'AUDIO_FORMAT_PCM_24_BIT_PACKED': 24,
    'AUDIO_FORMAT_PCM_8_24_BIT': 24,
    'AUDIO_FORMAT_PCM_24_BIT': 24,
    'AUDIO_FORMAT_PCM_32_BIT': 32,
    'AUDIO_FORMAT_PCM_FLOAT': 32,
    'AUDIO_FORMAT_PCM_16_BIT_OFFLOAD': 16,
    'AUDIO_FORMAT_PCM_24_BIT_OFFLOAD': 24,
}
FMT_COMPRESSED = (
    'AUDIO_FORMAT_MP3', 'AUDIO_FORMAT_AAC', 'AUDIO_FORMAT_AAC_LC',
    'AUDIO_FORMAT_AAC_HE_V1', 'AUDIO_FORMAT_AAC_HE_V2', 'AUDIO_FORMAT_AAC_ADTS_LC',
    'AUDIO_FORMAT_AAC_ADTS_HE_V1', 'AUDIO_FORMAT_AAC_ADTS_HE_V2',
    'AUDIO_FORMAT_FLAC', 'AUDIO_FORMAT_ALAC', 'AUDIO_FORMAT_APE',
    'AUDIO_FORMAT_WMA', 'AUDIO_FORMAT_WMA_PRO', 'AUDIO_FORMAT_VORBIS',
)
FMT_PASSTHROUGH = ('AUDIO_FORMAT_DTS', 'AUDIO_FORMAT_DTS_HD', 'AUDIO_FORMAT_DSD')


def _read(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read()
    except Exception:
        return ''


def _prop(name):
    try:
        out = subprocess.check_output(['getprop', name], stderr=subprocess.DEVNULL)
        return out.decode('utf-8', 'replace').strip()
    except Exception:
        return ''


# ---------------------------------------------------------------- 解析 io 策略

def parse_io_policy(text):
    """把 outputs{ 名称 { k v ... } } / inputs{...} 这种花括号结构拆成 dict。"""
    out = {'outputs': {}, 'inputs': {}}
    if not text:
        return out
    section = None
    block = None
    for raw in text.splitlines():
        line = raw.split('#')[0].strip()
        if not line:
            continue
        if line.startswith('outputs') or line.startswith('inputs'):
            section = 'outputs' if line.startswith('outputs') else 'inputs'
            continue
        if line == '}':
            if block is not None:
                out[section or 'outputs'][block] = out.get('_cur', {})
            block = None
            continue
        if section and line.endswith('{'):
            name = line[:-1].strip()
            if block is None:                      # 开一个新档位
                block = name
                out['_cur'] = {}
            continue
        if block is not None and ' ' in line:
            k, _, v = line.partition(' ')
            out.setdefault('_cur', {})[k.strip()] = v.strip()
    # 把每个档位的字段整理成规范结构
    res = {'outputs': {}, 'inputs': {}}
    for sec in ('outputs', 'inputs'):
        for name, cfg in (out.get(sec) or {}).items():
            rates = []
            for tok in (cfg.get('sampling_rates') or '').replace(',', '|').split('|'):
                tok = tok.strip()
                if tok.isdigit():
                    rates.append(int(tok))
            fmts = [f.strip() for f in (cfg.get('formats') or '').split('|') if f.strip()]
            bw = cfg.get('bit_width')
            res[sec][name] = {
                'flags': [f.strip() for f in (cfg.get('flags') or '').split('|') if f.strip()],
                'formats': fmts,
                'bit_width': int(bw) if str(bw).isdigit() else None,
                'sampling_rates': sorted(set(rates)),
                'app_type': cfg.get('app_type'),
            }
    out.pop('_cur', None)
    return res


def summarize(d):
    """从所有档位里提炼：PCM 上限、各档位清单、压缩/直通支持。"""
    pcm_rates, pcm_bits, pcm_fmts = set(), set(), []
    direct_rates, direct_bits = set(), set()
    compressed, passthrough = set(), set()
    profiles = []
    for name, cfg in d['outputs'].items():
        rates = cfg['sampling_rates']
        is_pcm = any(f in FMT_BITS for f in cfg['formats'])
        is_direct = ('AUDIO_OUTPUT_FLAG_DIRECT' in cfg['flags']
                     and 'AUDIO_OUTPUT_FLAG_VOIP_RX' not in cfg['flags'])
        if is_pcm:
            pcm_rates.update(rates)
            if is_direct:
                direct_rates.update(rates)
                for f in cfg['formats']:
                    if f in FMT_BITS:
                        direct_bits.add(FMT_BITS[f])
            for f in cfg['formats']:
                if f in FMT_BITS:
                    pcm_bits.add(FMT_BITS[f])
                    if f not in pcm_fmts:
                        pcm_fmts.append(f)
        for f in cfg['formats']:
            if f in FMT_COMPRESSED:
                compressed.add(f)
            if f in FMT_PASSTHROUGH:
                passthrough.add(f)
        profiles.append({
            'name': name, 'flags': cfg['flags'], 'formats': cfg['formats'],
            'bit_width': cfg['bit_width'], 'sampling_rates': rates,
            'app_type': cfg['app_type'], 'is_pcm': is_pcm,
        })
    ins = []
    for name, cfg in d['inputs'].items():
        ins.append({'name': name, 'formats': cfg['formats'],
                    'bit_width': cfg['bit_width'],
                    'sampling_rates': cfg['sampling_rates']})
    return {
        'pcm': {
            'max_sample_rate': max(direct_rates or pcm_rates)
                               if (direct_rates or pcm_rates) else None,
            'max_bit_depth': max(direct_bits or pcm_bits)
                             if (direct_bits or pcm_bits) else None,
            'direct_sample_rates': sorted(direct_rates),
            'direct_bit_depths': sorted(direct_bits),
            'sample_rates': sorted(pcm_rates),
            'bit_depths': sorted(pcm_bits),
            'formats': pcm_fmts,
        },
        'compressed': sorted(compressed),
        'passthrough': sorted(passthrough),
        'profiles': profiles,
        'inputs': ins,
    }


# ---------------------------------------------------------------- 其它系统文件

def parse_policy_xml(text):
    """audio_policy_configuration.xml：mixPort(mixPort 名/格式/采样率) + 蓝牙/USB 端口。"""
    out = {'mixports': [], 'device_ports': []}
    if not text:
        return out
    for m in re.finditer(r'<mixPort\s+([^>]*?)/?>(.*?)</mixPort>|<mixPort\s+([^>]*?)/>',
                         text, re.S):
        attrs = m.group(1) or m.group(3) or ''
        body = m.group(2) or ''
        name = re.search(r'name="([^"]+)"', attrs)
        role = re.search(r'role="([^"]+)"', attrs)
        prof = []
        for p in re.finditer(r'<profile\s+([^>]*?)/>', body):
            a = p.group(1)
            prof.append({
                'format': (re.search(r'format="([^"]+)"', a) or [None, ''])[1],
                'samplingRates': (re.search(r'samplingRates="([^"]+)"', a) or [None, ''])[1],
                'channelMasks': (re.search(r'channelMasks="([^"]+)"', a) or [None, ''])[1],
            })
        out['mixports'].append({'name': name.group(1) if name else '',
                                'role': role.group(1) if role else '',
                                'profiles': prof})
    for m in re.finditer(r'<devicePort\s+([^>]*?)/?>', text):
        a = m.group(1)
        tag = re.search(r'tagName="([^"]+)"', a)
        typ = re.search(r'type="([^"]+)"', a)
        enc = re.search(r'encodedFormats="([^"]+)"', a)
        if tag:
            out['device_ports'].append({'tag': tag.group(1),
                                        'type': typ.group(1) if typ else '',
                                        'encoded_formats': enc.group(1) if enc else ''})
    return out


def parse_codecs():
    """media_codecs*.xml 里的音频解码器。返回 {type: [codec 名...]}"""
    found = {}
    for pat in CODEC_GLOBS:
        for path in glob.glob(pat):
            text = _read(path)
            for m in re.finditer(r'<MediaCodec\s+([^>]*?)/?>', text):
                a = m.group(1)
                typ = re.search(r'type="([^"]+)"', a)
                nm = re.search(r'name="([^"]+)"', a)
                if not typ or not nm:
                    continue
                t = typ.group(1)
                if not t.startswith('audio/'):
                    continue
                found.setdefault(t, set()).add(nm.group(1))
    return {k: sorted(v) for k, v in sorted(found.items())}


def profiles_from_policy_xml(xml):
    """非高通机型没有 audio_io_policy.conf，只能从 AOSP 标准的
    audio_policy_configuration.xml 的 mixPort/profile 里汇总。
    结构照 io_policy 的形状造出来，后面 summarize() 就不用改。"""
    out = {'outputs': {}, 'inputs': {}}
    for mp in xml.get('mixports') or []:
        if not mp.get('profiles'):
            continue                       # 空的 mixPort（hifi_playback 那种）跳过
        fmts, rates = [], set()
        for pr in mp['profiles']:
            f = pr.get('format') or ''
            if f and f not in fmts:
                fmts.append(f)
            for tok in (pr.get('samplingRates') or '').split(','):
                tok = tok.strip()
                if tok.isdigit():
                    rates.add(int(tok))
        if not fmts:
            continue
        side = 'inputs' if mp.get('role') == 'sink' else 'outputs'
        out[side][mp['name']] = {
            'flags': ['AUDIO_OUTPUT_FLAG_PRIMARY']
                     if mp.get('role') == 'source' else [],
            'formats': fmts, 'bit_width': None,
            'sampling_rates': sorted(rates), 'app_type': None,
        }
    return out


def collect():
    io_policy = parse_io_policy(_read(CONF))
    xml = parse_policy_xml(_read(POLICY_XML))
    source = 'audio_io_policy.conf'
    if not io_policy.get('outputs'):
        # 高通以外的机型（或新版本 Android 把 conf 换成别的文件）：退回 AOSP 的 policy xml
        io_policy = profiles_from_policy_xml(xml)
        source = ('audio_policy_configuration.xml'
                  if io_policy.get('outputs') else 'none')
    summ = summarize(io_policy)
    codecs = parse_codecs()
    board = _prop('ro.board.platform')
    props = {
        'model': _prop('ro.product.model'),
        'brand': _prop('ro.product.brand'),
        'device': _prop('ro.product.device'),
        'board': board,
        'soc_manufacturer': _prop('ro.soc.manufacturer'),
        'soc_model': _prop('ro.soc.model'),
        'android': _prop('ro.build.version.release'),
        'sdk': _prop('ro.build.version.sdk'),
        'hifi_config_state': _prop('ro.config.hifi_config_state'),
        'vivo_hifi': _prop('persist.vivo.phone.hifi'),
        'hifi_audio_enabled': '',
    }
    cfg = _read('/vendor/etc/audio_configs.xml')
    m = re.search(r'name="hifi_audio_enabled"\s+value="([^"]+)"', cfg)
    if m:
        props['hifi_audio_enabled'] = m.group(1)
    return {
        'tool': {'name': 'phone_caps', 'version': VERSION},
        'generated': datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'host': {'platform': platform.platform(),
                 'python': platform.python_version()},
        'device': props,
        'pcm_output': summ['pcm'],
        'profiles': summ['profiles'],
        'inputs': summ['inputs'],
        'compressed_offload': summ['compressed'],
        'passthrough': summ['passthrough'],
        'policy_mixports': xml['mixports'],
        'device_ports': xml['device_ports'],
        'codecs': codecs,
        'sources': {'capability_source': source, 'io_policy': CONF,
                    'audio_policy': POLICY_XML, 'codecs': list(CODEC_GLOBS)},
    }


# ---------------------------------------------------------------- 输出

def print_text(caps):
    dev = caps['device']
    pcm = caps['pcm_output']
    print()
    print('=' * 64)
    print('📱 %s %s (%s / %s)  Android %s (sdk %s)'
          % (dev['brand'], dev['model'], dev['board'], dev['soc_model'] or '-',
             dev['android'], dev['sdk']))
    print('=' * 64)
    print('  【PCM 直出上限】')
    print('    最高采样率 : %s Hz' % pcm['max_sample_rate'])
    print('    最高位深   : %s bit' % pcm['max_bit_depth'])
    print('    直出采样率 : %s' % ', '.join(
        str(r) for r in pcm.get('direct_sample_rates') or []))
    print('    直出位深   : %s' % ', '.join(
        '%d-bit' % b for b in pcm.get('direct_bit_depths') or []))
    print('    含混音全表 : %s' % ', '.join(str(r) for r in pcm['sample_rates']))
    print('    PCM 格式   : %s' % ', '.join(
        '%s(%dbit)' % (f.replace('AUDIO_FORMAT_', ''), FMT_BITS.get(f, 0))
        for f in pcm['formats']))
    print('-' * 64)
    print('  【输出档位】')
    for p in caps['profiles']:
        print('    %-20s bit_width=%s  rates=%s' % (
            p['name'], p['bit_width'],
            '|'.join(str(r) for r in p['sampling_rates']) or '-'))
        print('      flags : %s' % '|'.join(p['flags']))
        print('      fmts  : %s' % '|'.join(f.replace('AUDIO_FORMAT_', '')
                                            for f in p['formats']))
    print('-' * 64)
    print('  【压缩直通 / offload】')
    print('    压缩 offload : %s' % ', '.join(
        f.replace('AUDIO_FORMAT_', '') for f in caps['compressed_offload']) or '-')
    print('    直通         : %s' % ', '.join(
        f.replace('AUDIO_FORMAT_', '') for f in caps['passthrough']) or '-')
    print('-' * 64)
    print('  【录音输入】')
    for i in caps['inputs']:
        print('    %-16s bit_width=%s rates=%s' % (
            i['name'], i['bit_width'],
            '|'.join(str(r) for r in i['sampling_rates']) or '-'))
    print('-' * 64)
    print('  【解码器（media_codecs）】')
    for typ, names in caps['codecs'].items():
        print('    %-22s %d 个  例: %s' % (typ, len(names), names[0]))
    print('-' * 64)
    print('  【hifi 开关】 %s / hifi_audio_enabled=%s / %s'
          % (dev['hifi_config_state'], dev['hifi_audio_enabled'], dev['vivo_hifi']))
    print('=' * 64)
    print()


def main(argv=None):
    ap = argparse.ArgumentParser(prog='phone_caps.py',
                                 description='输出这台手机自身的解码/输出能力（JSON）')
    ap.add_argument('--json', action='store_true', help='只输出 JSON')
    ap.add_argument('-o', '--out', default=None, help='写 JSON 文件')
    ap.add_argument('--compact', action='store_true', help='JSON 一行')
    ap.add_argument('--version', action='version', version='phone_caps %s' % VERSION)
    args = ap.parse_args(argv)

    caps = collect()
    if not args.json:
        print_text(caps)
    print(json.dumps(caps, ensure_ascii=False, indent=None if args.compact else 2))
    if args.out:
        try:
            with open(args.out, 'w', encoding='utf-8') as f:
                json.dump(caps, f, ensure_ascii=False, indent=2)
            sys.stderr.write('  已写入 %s\n' % args.out)
        except Exception as exc:
            sys.stderr.write('✘ 写文件失败：%s\n' % exc)
    return 0


if __name__ == '__main__':
    sys.exit(main())
