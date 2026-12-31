import os
import json
import subprocess
from strings import get_str
from utils.formatter import format_time
from .config import FFPROBE_PATH, AUDIO_EXTENSIONS, VIDEO_EXTENSIONS


def _lib_exts():
    """媒体库认哪些扩展名。全局开了"扫描视频"就音频+视频，否则只有音频。"""
    try:
        from utils.storage import video_scan_enabled
        if video_scan_enabled():
            return set(AUDIO_EXTENSIONS) | set(VIDEO_EXTENSIONS)
    except Exception:
        pass
    return set(AUDIO_EXTENSIONS)


def get_audio_files(root_dir, recursive=True, video=False):
    """扫描目录下支持的媒体文件。

    recursive=True  递归整棵子树（默认，保持旧行为）
    recursive=False 只看当前这一层
    video=True      这次强制连视频一起扫（不看全局开关，给 prune -v 用）
    """
    exts = _lib_exts()
    if video:
        exts = exts | set(VIDEO_EXTENSIONS)
    audio_files = []
    if not recursive:
        try:
            for f in os.listdir(root_dir):
                full = os.path.join(root_dir, f)
                if os.path.isfile(full) and os.path.splitext(f)[1].lower() in exts:
                    audio_files.append(full)
        except OSError:
            pass
        return audio_files

    for dirpath, _, filenames in os.walk(root_dir):
        for f in filenames:
            if os.path.splitext(f)[1].lower() in exts:
                audio_files.append(os.path.join(dirpath, f))
    return audio_files


def get_media_files(root_dir, recursive=True, video=False):
    """扫描目录下的媒体文件；video=True 时把视频也算进来（不看全局开关）。"""
    return get_audio_files(root_dir, recursive=recursive, video=video)


VIDEO_EXTS_FOR_CHECK = None


def _is_video(path):
    global VIDEO_EXTS_FOR_CHECK
    if VIDEO_EXTS_FOR_CHECK is None:
        from .config import VIDEO_EXTENSIONS as _V
        VIDEO_EXTS_FOR_CHECK = set(_V)
    return os.path.splitext(path)[1].lower() in VIDEO_EXTS_FOR_CHECK


def verify_media(path):
    """检查一个媒体文件还能不能用。返回 (ok, 原因)。

    判定顺序（越往后越贵，能早退就早退）：
      1) 文件不存在 / 不是普通文件          -> 不存在
      2) 大小 0 字节                        -> 空文件
      3) mutagen 能打开且有长度             -> 正常（音频，最快的有效性判定）
      4) 视频 / mutagen 打不开的            -> ffprobe 读时长，读不出来算损坏
    只做"能不能读"级别的校验，不做整段解码（那太慢，几百首能跑几分钟）。
    """
    if not os.path.exists(path):
        return False, '文件不存在'
    if not os.path.isfile(path):
        return False, '不是普通文件'
    try:
        if os.path.getsize(path) <= 0:
            return False, '空文件（0 字节）'
    except OSError as exc:
        return False, '读不了: %s' % exc

    video = _is_video(path)
    if HAS_MUTAGEN and not video:
        try:
            m = _MutagenFile(path)
            if m is not None:
                length = float(getattr(getattr(m, 'info', None), 'length', 0) or 0)
                if length > 0:
                    return True, 'ok'
                return False, '时长读出来是 0（可能是坏文件）'
        except Exception as exc:
            reason = '%s: %s' % (type(exc).__name__, exc)
            # mutagen 认不出（有些怪容器）→ 交给 ffprobe 再确认一次
            ok, why = _ffprobe_alive(path)
            if ok:
                return True, 'ok'
            return False, '解析失败（%s / %s）' % (reason, why)

    ok, why = _ffprobe_alive(path)
    return ok, why


def _ffprobe_alive(path, timeout=12):
    """用 ffprobe 读时长：读得到且 > 0 就算能播。"""
    if not FFPROBE_PATH:
        return True, 'ok'          # 没有 ffprobe 就只能放行，不误删
    try:
        r = subprocess.run(
            [FFPROBE_PATH, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=nw=1:nk=1', path],
            capture_output=True, timeout=timeout)
        # 不用 text=True：中文 Windows 会用 cp936 解 ffprobe 的 UTF-8 输出，
        # 输出里有中文（路径/标签）就直接 UnicodeDecodeError —— 表现成"这首歌读不出时长"
        r.stdout = (r.stdout or b'').decode('utf-8', 'replace')
        r.stderr = (r.stderr or b'').decode('utf-8', 'replace')
    except subprocess.TimeoutExpired:
        return False, 'ffprobe 超时（文件可能损坏或卡住）'
    except Exception as exc:
        return True, 'ffprobe 调不起来（%s），跳过校验' % exc
    txt = (r.stdout or '').strip()
    try:
        dur = float(txt.splitlines()[0]) if txt else 0.0
    except ValueError:
        dur = 0.0
    if r.returncode != 0 or dur <= 0:
        tail = ((r.stderr or '').strip().splitlines() or [''])[-1][:80]
        return False, 'ffprobe 读不出时长%s' % (('（%s）' % tail) if tail else '')
    return True, 'ok'


# ==================== 元数据读取：mutagen 优先，ffprobe 兜底 ====================
try:
    from mutagen import File as _MutagenFile
    HAS_MUTAGEN = True
except Exception:
    _MutagenFile = None
    HAS_MUTAGEN = False

LOSSY_CODECS = {'MP3', 'AAC', 'VORBIS', 'OGGVORBIS', 'OPUS', 'WMA', 'MP3FLOAT'}

_CODEC_BY_CLASS = {
    'MP3': 'MP3', 'MP2': 'MP2', 'FLAC': 'FLAC',
    'OggVorbis': 'VORBIS', 'OggOpus': 'OPUS', 'OggSpeex': 'SPEEX',
    'WAVE': 'PCM', 'AIFF': 'PCM', 'ASF': 'WMA',
    'MonkeysAudio': 'APE', 'WavPack': 'WAVPACK', 'TrueAudio': 'TTA',
}

_FORMAT_LABELS = {
    # .mp3 这个后缀底下其实可能是 MPEG 音频第 2 层(MP2)或第 3 层(MP3)，
    # 所以按容器写：MPEG-1/2 Audio。中文标注一下免得看成"MP2 和 MP3 两个文件"
    '.mp3': 'MP3（MPEG 音频，第 2/3 层）',
    '.flac': 'FLAC (Free Lossless Audio Codec)',
    '.ogg': 'Ogg', '.opus': 'Ogg Opus',
    '.m4a': 'MPEG-4', '.mp4': 'MPEG-4',
    '.aac': 'AAC (Advanced Audio Coding)',
    '.wav': 'WAV (Waveform Audio)',
    '.wma': 'ASF (Windows Media Audio)',
}


def _tags_dict(tags):
    """把 mutagen 标签统一成小写 key 的 dict。"""
    out = {}
    if not tags:
        return out
    try:
        items = list(tags.items())
    except Exception:
        items = []
    for k, v in items:
        key = str(k).lower()
        if isinstance(v, (list, tuple)):
            v = ' / '.join(str(x) for x in v)
        out[key] = str(v)
    return out


def fix_text(s):
    """修常见的"标签乱码"：ID3v1/GBK 标签被按 Latin-1 解出来会变成一串 ÃÎÄ 之类。

    只在"看起来确实像乱码"时动手：含 Latin-1 扩展字符、且没有中日韩字符。
    """
    if not isinstance(s, str) or not s:
        return s
    if any('\u4e00' <= ch <= '\u9fff' for ch in s):
        return s
    if sum(1 for ch in s if '\x80' <= ch <= '\xff') < 2:
        return s
    for enc in ('gb18030', 'gbk', 'big5', 'shift_jis', 'euc-kr'):
        try:
            cand = s.encode('latin-1').decode(enc)
        except Exception:
            continue
        if any('\u4e00' <= ch <= '\u9fff' or '\u3040' <= ch <= '\u30ff' for ch in cand):
            return cand
    return s


def _pick(tags, *keys):
    for k in keys:
        v = tags.get(k)
        if v:
            return fix_text(v)
    return ''


def _has_cover(audio):
    tags = getattr(audio, 'tags', None)
    if not tags:
        return False
    try:
        keys = [str(k).lower() for k in tags.keys()]
    except Exception:
        return False
    return any(k.startswith('apic') or k in ('covr', 'metadata_block_picture') for k in keys)


def _mutagen_metadata(file_path):
    """用 mutagen 直接解析文件头，不启动子进程。

    信息不全（如个别 wav）时返回 None，交给 ffprobe 兜底。
    """
    if not HAS_MUTAGEN:
        return None
    try:
        audio = _MutagenFile(file_path)
        if audio is None or getattr(audio, 'info', None) is None:
            return None

        info = audio.info
        duration = float(getattr(info, 'length', 0) or 0)
        sample_rate = int(getattr(info, 'sample_rate', 0) or 0)
        channels = int(getattr(info, 'channels', 0) or 0)
        if duration <= 0 or sample_rate <= 0:
            return None

        class_name = type(audio).__name__
        codec = _CODEC_BY_CLASS.get(class_name)
        if class_name == 'MP4':
            c = str(getattr(info, 'codec', '') or '').lower()
            if 'alac' in c:
                codec = 'ALAC'
            elif 'mp4a' in c or 'aac' in c:
                codec = 'AAC'
            else:
                codec = 'MP4'
        codec = codec or class_name.upper()

        tags = _tags_dict(getattr(audio, 'tags', None))
        title = _pick(tags, 'title', 'tit2', '©nam') or os.path.basename(file_path)
        artist = _pick(tags, 'artist', 'tpe1', '©art', 'albumartist', 'tpe2') or '未知艺术家'

        file_size = os.path.getsize(file_path)
        bit_rate = int(getattr(info, 'bitrate', 0) or 0)
        bit_rate_estimated = False
        if bit_rate <= 0 and duration > 0 and file_size > 0:
            bit_rate = int(file_size * 8 / duration)
            bit_rate_estimated = True

        # ---- 位深 / 解码格式（mutagen 不提供 sample_fmt，按位深推断）----
        bits_raw = int(getattr(info, 'bits_per_sample', 0) or 0)
        if codec in LOSSY_CODECS:
            bits = str(bits_raw) if bits_raw else '16'
            sample_fmt = 'fltp'
        else:
            bits = str(bits_raw) if bits_raw else '未知'
            sample_fmt = {16: 's16', 24: 's24', 32: 's32'}.get(bits_raw, '')

        kbps = (f"≈{bit_rate // 1000} kbps" if bit_rate_estimated
                else f"{bit_rate // 1000} kbps") if bit_rate > 0 else "未知码率"
        khz = f"{sample_rate / 1000:g} kHz"

        ext = os.path.splitext(file_path)[1].lower()
        return {
            'title': title, 'artist': artist, 'codec': codec, 'bits': bits,
            'bits_label': ' bit', 'khz': khz, 'kbps': kbps, 'channels': channels,
            'raw_sample_rate': sample_rate, 'sample_fmt': sample_fmt, 'duration': duration,
            'bit_rate': bit_rate, 'bit_rate_estimated': bit_rate_estimated,
            'album': _pick(tags, 'album', 'talb', '©alb'),
            'year': _pick(tags, 'date', 'tdrc', 'tyer', '©day', 'year'),
            'genre': _pick(tags, 'genre', 'tcon', '©gen'),
            'track': _pick(tags, 'tracknumber', 'trck', 'trkn'),
            'comment': _pick(tags, 'comment', 'comm', '©cmt'),
            'encoder': _pick(tags, 'encoder', 'tsse', 'tenc', '©too', 'encoded_by'),
            'file_size': file_size, 'has_cover': _has_cover(audio),
            'format_name': _FORMAT_LABELS.get(ext, codec),
            'file_path': file_path,
        }
    except Exception:
        return None


def _ffprobe_metadata(file_path):
    """ffprobe 实现（格式覆盖最全，但每首要 fork 一个进程）。"""
    if not FFPROBE_PATH:
        return None

    cmd = [FFPROBE_PATH, '-v', 'quiet', '-print_format', 'json',
           '-show_format', '-show_streams', file_path]
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        info = json.loads(result.stdout.decode('utf-8', errors='ignore'))
        format_info = info.get('format', {})
        streams = info.get('streams', [])
        audio_stream = next((s for s in streams if s.get('codec_type') == 'audio'), {})

        codec = audio_stream.get('codec_name', 'unknown').upper()
        sample_rate = int(audio_stream.get('sample_rate', 44100) or 44100)
        channels = audio_stream.get('channels', 2)
        stream_bit_rate = int(audio_stream.get('bit_rate', 0) or 0)
        format_bit_rate = int(format_info.get('bit_rate', 0) or 0)
        file_size = int(format_info.get('size', 0) or 0)

        try:
            duration = float(format_info.get('duration', 0) or audio_stream.get('duration', 0) or 0)
        except (TypeError, ValueError):
            duration = 0.0

        # ---- 码率修复：优先取音频流自身码率 ----
        # 容器码率(format.bit_rate)会把封面图 / ID3 / 歌词一起算进去，
        # 所以 320k 的 mp3 常被显示成 330~400kbps。音轨流码率才是真实值。
        bit_rate_estimated = False
        if stream_bit_rate > 0:
            bit_rate = stream_bit_rate
        elif format_bit_rate > 0:
            bit_rate = format_bit_rate
            bit_rate_estimated = True
        elif duration > 0 and file_size > 0:
            bit_rate = int(file_size * 8 / duration)
            bit_rate_estimated = True
        else:
            bit_rate = 0

        # ---- 位深（回归真实状态，避免显示浮点）----
        bits_raw = audio_stream.get('bits_per_raw_sample')
        sample_fmt = audio_stream.get('sample_fmt', '') or ''

        if codec in LOSSY_CODECS:
            if bits_raw and bits_raw not in ('N/A', '0', 0):
                bits = str(bits_raw)
            else:
                bits = '16'
            bits_label = " bit"
        else:
            if bits_raw and bits_raw not in ('N/A', '0', 0):
                bits = str(bits_raw)
            elif 's16' in sample_fmt:
                bits = '16'
            elif 's24' in sample_fmt:
                bits = '24'
            elif 's32' in sample_fmt:
                bits = '32'
            else:
                bits = '未知'
            bits_label = " bit"

        kbps = (f"≈{bit_rate // 1000} kbps" if bit_rate_estimated else f"{bit_rate // 1000} kbps") if bit_rate > 0 else "未知码率"
        khz = f"{sample_rate / 1000:g} kHz"
        raw_tags = format_info.get('tags', {}) or {}
        tags_lower = {}
        for k, v in raw_tags.items():
            if isinstance(v, (list, tuple)):
                v = ' / '.join(str(x) for x in v)
            tags_lower[str(k).lower()] = v
        title = fix_text(tags_lower.get('title')) or os.path.basename(file_path)
        artist = tags_lower.get('artist') or tags_lower.get('album_artist') or '未知艺术家'
        has_cover = any(s.get('codec_type') == 'video' for s in streams)

        return {
            'title': title, 'artist': artist, 'codec': codec, 'bits': bits,
            'bits_label': bits_label, 'khz': khz, 'kbps': kbps, 'channels': channels,
            'raw_sample_rate': sample_rate, 'sample_fmt': sample_fmt, 'duration': duration,
            'bit_rate': bit_rate, 'bit_rate_estimated': bit_rate_estimated,
            'album': tags_lower.get('album', ''), 'year': tags_lower.get('date') or tags_lower.get('year', ''),
            'genre': tags_lower.get('genre', ''), 'track': tags_lower.get('track', ''),
            'comment': tags_lower.get('comment', ''), 'encoder': tags_lower.get('encoder', ''),
            'file_size': file_size, 'has_cover': has_cover,
            'format_name': format_info.get('format_long_name', ''),
            'file_path': file_path,
        }
    except Exception:
        return None


def get_audio_metadata(file_path):
    """mutagen 优先（无子进程，实测快 10~19 倍），失败自动回退 ffprobe。

    文件不存在时直接返回 None：跨平台后缓存里常见"别处带来的失效路径"，
    这样会走"跳过该曲"分支，而不是假装能播。
    """
    try:
        if not os.path.exists(file_path):
            return None
    except Exception:
        pass
    meta = _mutagen_metadata(file_path)
    if meta:
        return meta
    return _ffprobe_metadata(file_path)


def print_pipeline_info(meta, live=None):
    """打印音频链路信息。

    live：当前独占会话的 usbdac.UsbPlayback.info()（可选）。
    有它就用会话里的真实拓扑算，不再去问设备 —— 以前信息页用
    get_profile()，一旦当前没解析到设备就退回"未探测"兜底档案，
    明明耳机支持 24/32bit，却显示"设备吃不下 24 bit，降位"。
    """
    print("=" * 55)
    print(get_str("audio_info_title"))
    print("=" * 55)
    print(get_str("audio_track"))
    print(f"  {meta['codec']} {meta['bits']}{meta.get('bits_label', ' bit')} {meta['khz']} {meta['kbps']}")
    print(f"  {meta['channels']} 声道")
    if meta.get('duration'):
        print(f"  时长: {format_time(meta['duration'])}")
    print("")
    print(get_str("audio_decoder"))
    print(get_str("audio_decoder_val"))
    print("")
    # ---- 链路：输入 -> 重采样 -> 最终输出（分开写清楚，别再用一句"自动适配"糊过去）----
    try:
        src_rate, src_bits = _src_format(meta)
    except Exception:
        src_rate, src_bits = 0, 0
    _live_prof = (live or {}).get('profile') if isinstance(live, dict) else None
    out_rate, out_bits, how, notes, _pinfo = _pipeline_targets(src_rate, src_bits,
                                                              profile=_live_prof)

    print("  " + get_str("audio_resample"))
    if src_rate and out_rate:
        if src_rate == out_rate:
            print("    重采样   : 无（%s 直通）" % _khz(src_rate))
        else:
            try:
                ratio = out_rate * 100.0 / src_rate
            except Exception:
                ratio = 0
            print("    重采样   : %s → %s（%.1f%%，soxr，截止 %d%%）"
                  % (_khz(src_rate), _khz(out_rate), ratio, _cutoff()))
    elif src_rate:
        print("    重采样   : 源 %s，实际输出由 %s 决定（可能被它重采样）"
              % (_khz(src_rate), mixer_short_name()))
    else:
        print("    重采样   : 未知源采样率，交给解码器自行处理")
    # 极致完美：解码一出来就转 32bit 浮点，链路里"解码"那段要写 flt 而不是源文件的整型
    _pf = False
    try:
        from utils import usbdac as _ud
        _pf = bool(_ud.perfect_enabled())
    except Exception:
        _pf = False
    _fmt = 'flt' if _pf else meta.get('sample_fmt')
    print("    位深链路 : %s"
          % _bits_stage(src_bits, out_bits, _fmt,
                        _pinfo.get('usb'), _pinfo.get('alt'), perfect=_pf))
    print("    最终输出 : %s" % how)
    for n in notes:
        print("              · %s" % n)
    print("")
    print(get_str("audio_signal"))
    # 极致完美时解码格式是 32bit 浮点（flt），不是源文件那个整型
    print(get_str("audio_signal_val", fmt=_fmt or meta['sample_fmt']))
    print("=" * 55)


def _khz(rate):
    try:
        r = int(rate)
    except Exception:
        return str(rate)
    return ("%.1f kHz" % (r / 1000.0)) if r % 1000 else ("%d kHz" % (r // 1000))


def _cutoff():
    try:
        from utils import usbdac
        return usbdac.get_resample_cutoff()
    except Exception:
        return 99


def mixer_stage():
    """系统输出时"混音器 / 驱动"那一级叫什么 —— 按平台说，不写死 Android。

    返回 (标签, 是否独占直通)。
    """
    try:
        from utils import exclusive
        cfg = exclusive.get_config() or {}
        b = cfg.get('backend') or exclusive.detect_backend()
        if cfg and b == 'wasapi':
            return ('Windows WASAPI 独占（--audio-exclusive，绕过系统混音器）', True)
        if cfg and b == 'alsa':
            dev = cfg.get('device') or '默认设备'
            return ('ALSA 直通（%s，绕过 PulseAudio/PipeWire）' % dev, True)
        plat = exclusive.detect_backend()
        if plat == 'termux':
            return ('Android 混音器 / HAL（AudioFlinger → HAL）', False)
        if plat == 'wasapi':
            return ('Windows WASAPI 共享混音器（系统混音，位深由混音器决定）', False)
        if plat == 'alsa':
            return ('PulseAudio / PipeWire 混音器（直连 ALSA 时按 hw 位深）', False)
        return ('系统音频栈', False)
    except Exception:
        return ('系统音频栈', False)


def mixer_short_name():
    """一句话版本，给"交给 XXX"这种提示用。"""
    label, _excl = mixer_stage()
    for key, short in (('Android', 'Android 音频栈'),
                       ('WASAPI', 'Windows WASAPI'),
                       ('PulseAudio', 'PulseAudio/PipeWire'),
                       ('ALSA', 'ALSA 直通')):
        if key in label:
            return short
    return '系统音频输出'


def _bits_stage(src_bits, out_bits, sample_fmt, is_usb, alt=None,
                mixer=None, exclusive=False, perfect=False):
    """把"源位深 → 解码位深 → 设备位深 → 输出位深"串成一条链。

    刻意写得保守：
      · 解码格式用 ffprobe/mutagen 拿到的 sample_fmt（s32 / fltp / s16 …）
      · USB 独占：位深是 usbdac.choose_format() 真选出来的，能写实数
      · 系统输出：mpv 把数据交给平台混音器（Android 音频栈 / WASAPI / PulseAudio 等，由 mixer_stage() 按平台取名），中间混成几位看不到，所以只写"由谁决定"，不编数字
    """
    fmt = (sample_fmt or '').lower()
    dec = {
        's16': 's16（16 bit 整型）', 's16p': 's16（16 bit 整型，分平面）',
        's24': 's24（24 bit 整型）', 's32': 's32（32 bit 整型）',
        's32p': 's32（32 bit 整型，分平面）',
        'flt': 'flt（32 bit 浮点）', 'fltp': 'fltp（32 bit 浮点，分平面）',
        'dbl': 'dbl（64 bit 浮点）', 'dblp': 'dbl（64 bit 浮点，分平面）',
    }.get(fmt, fmt or '未知格式')

    src_label = ('%d bit' % int(src_bits)) if src_bits else '位深未知'
    parts = ['源 %s' % src_label, '解码 %s' % dec]

    if is_usb:
        if out_bits:
            if perfect:
                # 处理链路是 32bit 浮点，最后一步才降到声卡这一档
                parts.append('USB 声卡 %d bit（alt %s，处理链路 32 bit 浮点→'
                             % (out_bits, alt if alt else '-'))
            elif src_bits and out_bits < src_bits:
                parts.append('USB 声卡 %d bit（设备声卡不支持 %d bit，已降位）'
                             % (out_bits, src_bits))
            elif src_bits and out_bits > src_bits:
                parts.append('USB 声卡 %d bit（补零升位，不会多出信息）' % out_bits)
            else:
                parts.append('USB 声卡 %d bit%s'
                             % (out_bits, ('（alt %s）' % alt) if alt else ''))
            parts.append('输出 %d bit' % out_bits)
        else:
            parts.append('USB 声卡位深未知')
            parts.append('输出 由设备决定')
    else:
        label, excl = mixer_stage()
        if isinstance(mixer, (tuple, list)) and len(mixer) == 2:
            label, excl = mixer[0], bool(mixer[1])
        elif mixer:
            label, excl = mixer, bool(exclusive)
        parts.append(label)
        if excl:
            parts.append('输出 由设备/驱动位深决定（不经过系统混音器）')
        else:
            parts.append('输出 由设备决定（无法看到最终输出）')

    return ' → '.join(parts)


def _pipeline_targets(src_rate, src_bits, profile=None):
    """算出"最终输出"是什么：USB 直连就给实际 rate/bits/alt，否则给系统输出。

    profile 可以外部传进来（播放中直接用当前会话的档案，最准）。
    没有 live 信息时用 cached_profile()：只读本地缓存，不去问 termux-usb，
    免得信息页跟着 Termux:API 一起卡。
    """
    notes = []
    usb_active = False
    try:
        from utils import usbdac
        cfg = usbdac.load_config()
        if cfg.get('enabled') and usbdac.usb_armed():
            if profile is None:
                devs = usbdac.list_devices()
                # API 没响应时 devs 会是空/旧的，但"记住过设备路径 + 查询确实失败"
                # 才按独占算。注意：程序刚起来、一次都还没查过的时候不能算失败，
                # 否则没插耳机也会显示"USB 直连（独占）"（启动时 info 的误判就来自这里）
                usb_active = bool(devs) or (bool(cfg.get('device'))
                                            and usbdac.devs_query_failed())
            else:
                usb_active = True
            if usb_active:
                # 用"播放器真正会用的那份档案"：按记住的路径取，
                # 和 player._start_usb 里 get_profile(cfg['device']) 完全一致。
                try:
                    prof = profile or usbdac.get_profile(cfg.get('device'))
                except Exception:
                    prof = profile or usbdac.cached_profile()
                if prof.get('_source') == 'cache' or profile is not None:
                    rate, bits, ns = usbdac.choose_format(src_rate, src_bits, 2,
                                                          profile=prof)
                    alt = usbdac._alt_of(prof, bits) or {}
                    how = ("USB 直连（独占）%s / %d bit%s"
                           % (_khz(rate), bits,
                              ('，alt %s' % alt.get('alt')) if alt.get('alt') else ''))
                    notes.extend(ns[1:] if len(ns) > 1 else [])
                    return rate, bits, how, notes, {'usb': True, 'alt': alt.get('alt'),
                                                    'bits': bits, 'rate': rate}
    except Exception:
        usb_active = False
    try:
        from utils import usbdac as _u
        if _u.load_config().get('enabled') and not usb_active:
            if not _u.usb_armed():
                notes.append('独占设置已开启，但本次运行还没 usb on —— 走系统输出')
            else:
                notes.append('独占已开启，但当前没有 USB 音频设备 —— 本次走系统输出')
    except Exception:
        pass
    try:
        from utils import output
        notes.append('交给 %s（%s）' % (mixer_short_name(), output.mode_note()))
    except Exception:
        notes.append('交给系统音频输出')
    _label, _excl = mixer_stage()
    if _excl:
        how = '系统音频输出（%s，位深由设备决定）' % _label
    else:
        how = '系统音频输出（由 %s 决定）' % mixer_short_name()
    return 0, 0, how, notes, {'usb': False, 'alt': None}


def _src_format(meta):
    """从元数据里取 (源采样率, 源位深)，容器没给 raw_* 时退回显示字段。"""
    try:
        src_rate = int(meta.get('raw_sample_rate') or 0)
    except Exception:
        src_rate = 0
    try:
        src_bits = int(meta.get('raw_bits') or meta.get('bits') or 0)
    except Exception:
        src_bits = 0
    if not src_rate:
        try:
            import re as _re
            m = _re.search(r'([\d.]+)\s*kHz', str(meta.get('khz') or ''), _re.I)
            if m:
                src_rate = int(float(m.group(1)) * 1000)
        except Exception:
            src_rate = 0
    return src_rate, src_bits


# ================= 新增：详细歌曲信息（info 命令） =================
def _human_size(num):
    try:
        num = float(num or 0)
    except (TypeError, ValueError):
        return "未知"
    for unit in ("B", "KB", "MB", "GB"):
        if num < 1024 or unit == "GB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} GB"


def print_detail_info(meta, index=None, total=None, live_out=None):
    """完整展示当前曲目的标签与音轨参数。

    live_out：当前播放会话的真实输出（"USB 直连（独占）48 kHz / 32 bit"）。
    有它就优先用 —— info 以前无脑打印 mpv 那句"系统默认（mpv 自动选 AO）"，
    独占正在跑的时候也是这句，等于骗人。
    """
    if not meta:
        print(get_str("no_current_song"))
        return

    line = "=" * 55
    print()
    print(line)
    if index is not None and total:
        print(get_str("detail_title_index", index=index, total=total))
    else:
        print(get_str("detail_title"))
    print(line)
    print(f"  标题   : {meta.get('title') or '未知'}")
    print(f"  艺术家 : {meta.get('artist') or '未知'}")
    if meta.get('album'):
        print(f"  专辑   : {meta['album']}")
    if meta.get('year'):
        print(f"  年份   : {meta['year']}")
    if meta.get('genre'):
        print(f"  流派   : {meta['genre']}")
    if meta.get('track'):
        print(f"  音轨号 : {meta['track']}")
    if meta.get('comment'):
        print(f"  备注   : {meta['comment']}")
    print(f"  文件   : {os.path.basename(meta.get('file_path', ''))}")
    print(f"  格式   : {meta.get('format_name') or meta.get('codec', '未知')}")
    print(f"  音轨   : {meta['codec']} {meta['bits']}{meta.get('bits_label', ' bit')} "
          f"{meta['khz']} {meta['kbps']} {meta['channels']} 声道")
    if meta.get('duration'):
        print(f"  时长   : {format_time(meta['duration'])}")
    print(f"  大小   : {_human_size(meta.get('file_size'))}")
    print(f"  封面   : {'有' if meta.get('has_cover') else '无'}")
    try:
        if live_out:
            print(f"  输出   : {live_out}")
        else:
            _sr, _sb = _src_format(meta)
            _or, _ob, _how, _notes, _pi = _pipeline_targets(_sr, _sb)
            print(f"  输出   : {_how}")
    except Exception:
        try:
            from utils import output as _out
            try:
                from utils import route as _route
                _d = _route.describe()
                print("  输出   : %s%s" % (_route.LABELS[_d['effective']],
                                          ('（' + _d['why'] + '）') if _d['why'] else ''))
            except Exception:
                print(f"  输出   : {_out.summary_line()}")
        except Exception:
            pass
    if meta.get('encoder'):
        print(f"  编码器 : {meta['encoder']}")
    print(f"  路径   : {meta.get('file_path', '')}")
    print(line)
    print()


# ================= 新增：统一扫描入口 =================
def scan_audio_files(folder_paths, recursive=True):
    """统一的扫描入口，返回排序后的文件列表。"""
    files = []
    for folder in folder_paths:
        if os.path.exists(folder):
            print(get_str("scanning", folder=folder))
            files.extend(get_audio_files(folder, recursive=recursive))
        else:
            print(get_str("path_not_exist", folder=folder))
    files.sort()
    return files