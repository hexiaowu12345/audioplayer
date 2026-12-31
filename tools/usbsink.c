/* usbsink.c - Termux 下的 USB 音频独占输出进程（无 root，走 usbfs ioctl）
 *
 * 原理：
 *   termux-usb 申请到设备后把 /dev/bus/usb/x/y 的 fd 交给本进程（TERMUX_USB_FD），
 *   本进程直接对这个 fd 发 USBDEVFS_* ioctl：
 *     1) CLAIMINTERFACE 抢下播放流接口（内核 snd-usb-audio 被请走 -> 真正独占）
 *     2) 设置 UAC2 时钟源采样率（CS_SAM_FREQ_CONTROL SET_CUR）
 *     3) 用等时(isochronous) URB 每 1ms 送一包 PCM，完全绕过 AudioFlinger
 *
 * 用法：
 *   usbsink probe
 *   usbsink tone --rate 48000 --bits 24 --seconds 3
 *   usbsink play --rate 48000 --bits 24            # 从 stdin 读裸 PCM
 *   可选：--ch 2 --urb 4 --frames 8 --gain 1.0 --freq 440
 *   暂停/续播：SIGUSR1 = 断开流(alt 0)，SIGUSR2 = 重新打开
 *
 * 本机实测（CX31993+MAX97220, 06cb:1594, UAC2）：
 *   AC 接口=0，时钟源 ClockID=0x09，播放流接口=1，播放端点=0x01（等时 OUT）
 *   alt1=16bit(包192) alt2=24bit(包288) alt3=32bit(包384)
 */
#define _GNU_SOURCE
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>
#include <poll.h>
#include <pthread.h>
#include <stdint.h>
#include <math.h>
#include <time.h>
#include <fcntl.h>
#include <sys/prctl.h>
#include <sys/ioctl.h>
#include <linux/usbdevice_fs.h>

static int g_iface = 1;      /* 播放流接口 */
static int g_ac_iface = 0;
static int g_clock = 0x09;
static int g_ep_out = 0x01;
static int g_uac2 = 1;       /* 1=UAC2(时钟源实体) 0=UAC1(端点采样率) */
static int g_has_vol = 1;
static int g_watch_pid = 0;   /* 播放器进程 pid：它一没，本进程立刻收摊还接口 */
static int g_force = 0;      /* 1=强制从内核驱动手里抢接口（危险，需显式授权） */
static int g_claimed = 0;    /* 我们真的接管了接口吗（决定退出时要不要还） */
static int g_disconnected = 0; /* 是否执行过 DISCONNECT（决定要不要 CONNECT 回去） */
/* force 模式下要一起断开的接口：只断 AS 不管 AC，会让 snd-usb-audio
   处于"半死"状态（声卡还在、PCM 没了），Android 音频 HAL 会卡死。
   Poweramp 这类播放器是把整个设备的驱动都请走，声卡干净消失，系统自动切扬声器。 */
static int g_extra_claimed[4] = {-1, -1, -1, -1};
static int g_nextra = 0;
static int g_iflist[6] = {-1, -1, -1, -1, -1, -1};
static int g_nif = 0;
static int g_disconnected_list[6];
static int g_ndisc = 0;
/* 子帧字节数 -> alt 号 / 单包上限，播放器按探测结果填 */
static int g_alt_map[5] = {-1, -1, 1, 2, 3};
static int g_mps_map[5] = {0, 0, 192, 288, 384};

static int g_fd = -1;
static volatile sig_atomic_t g_paused = 0;
static volatile sig_atomic_t g_quit = 0;

static int usb_control(uint8_t reqtype, uint8_t req, uint16_t value,
                       uint16_t index, void *data, uint16_t len, int timeout_ms)
{
    struct usbdevfs_ctrltransfer ct;
    memset(&ct, 0, sizeof ct);
    ct.bRequestType = reqtype;
    ct.bRequest     = req;
    ct.wValue       = value;
    ct.wIndex       = index;
    ct.wLength      = len;
    ct.timeout      = timeout_ms;
    ct.data         = data;
    int r = ioctl(g_fd, USBDEVFS_CONTROL, &ct);
    if (r < 0) return -errno;
    return r;
}

static int set_alt(int alt);
/* GETDRIVER：接口当前有没有内核驱动（返回 0 = 没有） */
static int iface_has_driver(int ifno)
{
    struct usbdevfs_getdriver gd;
    memset(&gd, 0, sizeof gd);
    gd.interface = (unsigned int)ifno;
    if (ioctl(g_fd, USBDEVFS_GETDRIVER, &gd) < 0) return 0;
    return gd.driver[0] ? 1 : 0;
}

/* CONNECT / DISCONNECT 不是顶层 ioctl，必须裹进 USBDEVFS_IOCTL 才生效。
   直发一定 ENOTTY —— 这就是以前"重新绑定失败(Not a typewriter)"的根因。 */
static int usbfs_sub(int ifno, unsigned int code)
{
    struct usbdevfs_ioctl ctl;
    memset(&ctl, 0, sizeof ctl);
    ctl.ifno = ifno;
    ctl.ioctl_code = code;
    ctl.data = NULL;
    if (ioctl(g_fd, USBDEVFS_IOCTL, &ctl) < 0) return -errno;
    return 0;
}

static void release_iface(void);

/* 采样率/音量这类"类请求"是发给控制接口(AC)的，
   usbfs 要求该接口也被本进程 claim，否则返回 ENOENT。
   以前没 claim AC，所以永远是"设置采样率失败 / 音量 Broken pipe"。 */
static int g_cap_iface = -1;

static void claim_aux_ifaces(void)
{
    if (g_ac_iface < 0 || g_ac_iface == g_iface) return;
    int ifno = g_ac_iface;
    if (ioctl(g_fd, USBDEVFS_CLAIMINTERFACE, &ifno) == 0) {
        g_extra_claimed[g_nextra++] = ifno;
        fprintf(stderr, "[ 信息 ] 控制接口 %d 也已接管（采样率/音量控制需要）\n", ifno);
    } else {
        fprintf(stderr, "[ 警告 ] 控制接口 %d 接管失败: %s（采样率可能改不动）\n",
                ifno, strerror(errno));
    }
    /* 录音接口也顺手接管：内核按 wIndex 低字节校验接口号，
       音量请求的实体号 2 恰好等于这个接口号，接管后就能过网关 */
    if (g_cap_iface >= 0 && g_cap_iface != g_iface && g_cap_iface != g_ac_iface) {
        int cap = g_cap_iface;
        if (ioctl(g_fd, USBDEVFS_CLAIMINTERFACE, &cap) == 0)
            g_extra_claimed[g_nextra++] = cap;
    }
}

/* 接管接口：先试普通 claim；失败且允许强制时，把 snd-usb-audio 从
   整个设备的接口上请走（AC + AS + HID 都要断，半断会搞哑系统音频）。 */
static int claim_iface(void)
{
    /* 刚有别的进程（比如预热用的 mpv）放开设备时，内核可能还没完全放手，
       这里重试几次，别一失败就退。 */
    int trial = -1;
    for (int attempt = 0; attempt < 4; attempt++) {
        trial = ioctl(g_fd, USBDEVFS_CLAIMINTERFACE, &g_iface);
        if (trial == 0) break;
        if (errno != EBUSY) break;
        if (attempt < 3) usleep(250000);
    }
    if (trial == 0) {
        g_claimed = 1;
        claim_aux_ifaces();
        return 0;
    }
    int err = errno;
    if (err != EBUSY) return -err;

    if (!g_force) {
        fprintf(stderr, "[ 安全 ] 接口 %d 正被内核驱动(snd-usb-audio)占用。\n", g_iface);
        fprintf(stderr, "[ 安全 ] 直接抢占有可能让系统音频卡死（要拔插+重启才能恢复），\n");
        fprintf(stderr, "[ 安全 ] 已停止，未对设备做任何修改。要冒险请用: set-usb on force\n");
        return 1;
    }

    int n = (g_nif > 0) ? g_nif : 1;
    if (g_nif <= 0) g_iflist[0] = g_iface;
    for (int i = 0; i < n; i++) {
        int ifno = g_iflist[i];
        if (ifno < 0) continue;
        struct usbdevfs_disconnect_claim dc;
        memset(&dc, 0, sizeof dc);
        dc.interface = (unsigned int)ifno;
        dc.flags = USBDEVFS_DISCONNECT_CLAIM_IF_DRIVER;   /* 只断 snd-usb-audio */
        snprintf((char *)dc.driver, sizeof dc.driver, "snd-usb-audio");
        if (ioctl(g_fd, USBDEVFS_DISCONNECT_CLAIM, &dc) == 0) {
            g_disconnected_list[g_ndisc++] = ifno;
            fprintf(stderr, "[ 警告 ] 已断开内核驱动与接口 %d 的绑定\n", ifno);
        } else {
            /* 老内核没有 DISCONNECT_CLAIM：退回 DISCONNECT */
            if (ioctl(g_fd, USBDEVFS_DISCONNECT, &ifno) == 0)
                g_disconnected_list[g_ndisc++] = ifno;
        }
    }
    if (g_ndisc == 0) {
        /* 没有可断开的驱动（比如上一次已经把驱动断掉了），
           那接口可能就是自由的，直接 claim 试试 */
        if (ioctl(g_fd, USBDEVFS_CLAIMINTERFACE, &g_iface) == 0) {
            g_claimed = 1;
            claim_aux_ifaces();
            fprintf(stderr, "[ 信息 ] 接口本来就空闲，直接接管成功\n");
            return 0;
        }
        fprintf(stderr, "[ 提示 ] 接管不到接口（%s），放弃（未做修改）\n", strerror(errno));
        return 1;
    }
    /* 断开后重新 claim 我们真正要用的那个。
       DISCONNECT_CLAIM 成功时接口其实已经归我们了，再 claim 可能返回
       EALREADY/EINVAL，这不算失败。 */
    if (ioctl(g_fd, USBDEVFS_CLAIMINTERFACE, &g_iface) < 0) {
        int e = errno;
        if (e == EALREADY || e == EINVAL || e == EBUSY) {
            fprintf(stderr, "[信息] 接口 %d 已由 DISCONNECT_CLAIM 接管\n", g_iface);
        } else {
            fprintf(stderr, "[错误] 断开驱动后仍 claim 不到接口 %d: %s\n",
                    g_iface, strerror(e));
            release_iface();
            return -e;
        }
    }
    g_claimed = 1;
    g_disconnected = (g_ndisc > 0);
    claim_aux_ifaces();
    fprintf(stderr, "[警告] 已强制接管接口（系统音频会短暂切到扬声器）\n");
    return 0;
}

/* 归还接口：alt 0 -> release -> 把驱动一个个绑回去。任何退出路径都要走一遍。 */
static void release_iface(void)
{
    if (g_claimed) {
        set_alt(0);
        ioctl(g_fd, USBDEVFS_RELEASEINTERFACE, &g_iface);
        g_claimed = 0;
        fprintf(stderr, "[ 收尾 ] 接口 %d 已归还\n", g_iface);
    }
    for (int i = g_nextra - 1; i >= 0; i--) {
        int ifno = g_extra_claimed[i];
        ioctl(g_fd, USBDEVFS_RELEASEINTERFACE, &ifno);
        g_extra_claimed[i] = -1;
    }
    g_nextra = 0;
    /* 先把 AC 接口(0)交回去：snd-usb-audio 的 probe 从 AC 起来，
       它一绑上就会顺手把 AS/录音接口一起重新接管，比逐个 CONNECT 靠谱得多。 */
    int order[4] = { -1, -1, -1, -1 };
    int on = 0;
    if (g_ac_iface >= 0) order[on++] = g_ac_iface;
    order[on++] = g_iface;
    if (g_cap_iface >= 0 && g_cap_iface != g_ac_iface && g_cap_iface != g_iface)
        order[on++] = g_cap_iface;

    int okbind = 0;
    for (int k = 0; k < on; k++) {
        int ifno = order[k];
        if (ifno < 0) continue;
        if (iface_has_driver(ifno)) { okbind++; continue; }
        int r = usbfs_sub(ifno, USBDEVFS_CONNECT);
        usleep(300000);
        if (iface_has_driver(ifno)) {
            okbind++;
            fprintf(stderr, "[ 收尾 ] 内核驱动已重新绑定接口 %d\n", ifno);
        } else {
            fprintf(stderr, "[ 收尾 ] 接口 %d 重新绑定失败(%s)\n",
                    ifno, r < 0 ? strerror(-r) : "驱动没接住");
        }
    }

    /* 还有接口没驱动 -> 用 RESET 让整块设备重新枚举（不需要 root）。
       这是实测唯一能把 snd-usb-audio 救回来的手段。 */
    if (okbind < on || (g_iface >= 0 && !iface_has_driver(g_iface))) {
        fprintf(stderr, "[ 收尾 ] 仍有接口没绑回驱动，发 USBDEVFS_RESET 重新枚举\n");
        if (ioctl(g_fd, USBDEVFS_RESET, NULL) == 0) {
            usleep(1500000);
            if (g_iface >= 0 && iface_has_driver(g_iface))
                fprintf(stderr, "[ 收尾 ] RESET 后驱动已恢复，系统音频可正常使用\n");
            else
                fprintf(stderr, "[ 收尾 ] RESET 后仍无驱动，只能拔插一次小尾巴\n");
        } else {
            fprintf(stderr, "[ 收尾 ] RESET 失败(%s)，只能拔插一次小尾巴\n", strerror(errno));
        }
    } else {
        fprintf(stderr, "[ 收尾 ] 驱动已全部交回，系统音频正常\n");
    }
    g_ndisc = 0;
    g_disconnected = 0;
}

static int set_alt(int alt)
{
    struct usbdevfs_setinterface si;
    si.interface  = g_iface;
    si.altsetting = alt;
    if (ioctl(g_fd, USBDEVFS_SETINTERFACE, &si) < 0) return -errno;
    return 0;
}

/* ===================== 硬件音量（UAC2 Feature Unit） ===================== */
static int g_vol_unit = 0x02;      /* 描述符里 Feature Unit ID = 2 */
static int g_vol_min = 0, g_vol_max = 0, g_vol_res = 1, g_vol_ok = 0;
/* 响度补偿（百分点）：小尾巴推耳机普遍偏小，把要下发的百分比整体抬高。
   vol 50 + 补偿 10 -> 实际按 60% 下发（p^1.8 曲线下大约多 2.8 dB）。
   只作用于【硬件音量】，软件音量另有一条链路，不受影响。 */
static int g_vol_boost = 10;
/* 控制传输超时（毫秒）。恢复流程里临时改成 120ms：
   设备被别的程序抢的时候，SET_CUR 很可能一直不回，等满 1 秒就是一次明显的卡顿。 */
static int g_ctl_timeout = 1000;
static int g_vol_pct = 100;
static int g_ctl_fd = -1;

/* ===== 软件音量 =====
   硬件音量调不动时（设备没有 Feature Unit，或者 SET_CUR 被 STALL），
   以前是塞进 ffmpeg 的 volume 滤镜 —— 起播时定死，播放中改音量不生效。
   现在改成在送数前实时缩放采样，音量键立刻生效。 */
static int g_soft_vol = -1;        /* -1 = 关闭；0..100 = 百分比 */
static int g_vol_dbg = 0;          /* 首包电平自检只打一次 */
static double g_last_rms = -1.0;   /* 最近一次送出的包（缩放后）的 dBFS */
static double g_soft_gain = 1.0;
static int g_force_soft = 0;       /* --soft-vol 1：不管硬件，只用软件音量 */
static int g_no_clock = 0;         /* 实验：完全不碰采样率 */
static int g_clock_first = 0;      /* 实验：先设采样率再切 alt */
static int g_uac1_clock = 0;       /* 实验：用端点半请求（UAC1 写法）设采样率 */
static int g_clock_sel = 0;        /* 实验：先写 CLOCK_SELECTOR 再设频率 */
static int g_settle_ms = 0;        /* 实验：设完采样率后等设备重锁再开流 */
static int g_clock_iface = -1;     /* 实验：时钟请求 wIndex 低字节用哪个接口号 */
static int g_hw_blind = 0;         /* --hw-vol-blind 1：GET_RANGE 失败时按假定范围盲写 */
static int g_asap = 0;             /* 0=自己排帧号(能形成真正的预排队列)，1=交给内核 ASAP */
static int g_denom = 1000;        /* 1000=每 ms 一包；8000=每 125us(高速微帧) 一包 */

static void soft_vol_set(int pct)
{
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    g_soft_vol = pct;
    double p = pct / 100.0;
    g_soft_gain = pow(p, 1.8);     /* 和 volume_gain() 一致的 1.8 次律（比平方听感更跟手） */
}


/* UAC2 的 wIndex 是 (实体号 << 8) | 接口号。
   以前这里写反成 (接口号 << 8) | 实体号，于是：
     clock  -> wIndex=0x0009，低字节 9 被 usbfs 当成接口号 -> EPERM（采样率设不上）
     volume -> wIndex=0x0002，低字节 2 被当成录音接口   -> 设备 STALL -> EPIPE
   这两处是"采样率设不动 + 音量调不了"的真正根因。 */
static uint16_t uac2_index_if(int entity, int ifno)
{
    if (ifno < 0) ifno = (g_ac_iface < 0) ? 0 : (g_ac_iface & 0xFF);
    return (uint16_t)(((entity & 0xFF) << 8) | (ifno & 0xFF));
}
static uint16_t uac2_index(int entity)
{
    int ifno = (g_ac_iface < 0) ? 0 : (g_ac_iface & 0xFF);
    return (uint16_t)(((entity & 0xFF) << 8) | ifno);
}

static int volume_probe(void)
{
    uint8_t b[6] = {0, 0, 0, 0, 0, 0};
    int r = usb_control(0xA1, 0x82, 0x0200, uac2_index(g_vol_unit), b, 6, 1000);
    if (r < 0) return r;
    g_vol_min = (int16_t)(b[0] | (b[1] << 8));
    g_vol_max = (int16_t)(b[2] | (b[3] << 8));
    g_vol_res = (int16_t)(b[4] | (b[5] << 8));
    if (g_vol_res <= 0) g_vol_res = 1;
    g_vol_ok = 1;
    return 0;
}

static int volume_get(void)
{
    uint8_t b[2] = {0, 0};
    int r = usb_control(0xA1, 0x81, 0x0200, uac2_index(g_vol_unit), b, 2, 1000);
    if (r < 0) return r;
    return (int16_t)(b[0] | (b[1] << 8));
}

/* 0~100% -> 1/256 dB 的硬件寄存器值（0 dB 在 max 端） */
static int volume_set_pct(int pct)
{
    if (!g_vol_ok) return -1;
    if (pct < 0) pct = 0;
    if (pct > 100) pct = 100;
    /* 补偿只抬高"发给设备的百分比"，用户看到的刻度不变 */
    int eff = pct + g_vol_boost;
    if (eff > 100) eff = 100;
    if (eff < 0) eff = 0;
    int pct_user = pct;
    pct = eff;
    /* 用和软件音量一致的感知曲线：gain = p^1.8 -> dB = 20*log10(gain)。
       这样 vol 50 在硬件/软件两种模式下听感一致，不会再出现"vol 80 听着像 60%"。
       寄存器单位是 1/256 dB，0 dB 在 max 端。 */
    double p = pct / 100.0;
    double db = 20.0 * log10(pow(p < 0.0001 ? 0.0001 : p, 1.8));
    long v = (long)(db * 256.0);
    if (v > g_vol_max) v = g_vol_max;
    if (v < g_vol_min) v = g_vol_min;
    v = (v / g_vol_res) * g_vol_res;
    uint8_t b[2] = { (uint8_t)(v & 0xFF), (uint8_t)(((uint16_t)v >> 8) & 0xFF) };
    int r = -1;
    /* 依次试：master(cn=0) / 通道1 / 通道2；以及 wIndex 只带实体号的写法。
       有些设备的 Feature Unit 不支持 master 通道，必须逐个通道设。 */
    int idxs[2] = { uac2_index(g_vol_unit), g_vol_unit };
    for (int k = 0; k < 2 && r < 0; k++) {
        for (int cn = 0; cn <= 2 && r < 0; cn++) {
            r = usb_control(0x21, 0x01, (uint16_t)(0x0200 | cn),
                            (uint16_t)idxs[k], b, 2, 1000);
            if (r >= 0 && cn != 0) {
                /* 记下可用的通道，下次直接用 */
                fprintf(stderr, "[音量] 该设备需要按通道设置（cn=%d）\n", cn);
            }
        }
    }
    if (r < 0) return r;
    g_vol_pct = pct_user;          /* 记录用户刻度，不是补偿后的 */
    /* 0% 顺便静音，避免极小音量仍有底噪 */
    uint8_t mute = (pct_user == 0) ? 1 : 0;
    usb_control(0x21, 0x01, 0x0100, uac2_index(g_vol_unit), &mute, 1, 1000);
    return 0;
}

/* 控制管道：播放器往 FIFO 写一个字节 'V'+百分比，实时改音量 */
static void ctl_pump(void)
{
    if (g_ctl_fd < 0) return;
    uint8_t buf[64];
    ssize_t n;
    while ((n = read(g_ctl_fd, buf, sizeof buf)) > 0) {
        for (ssize_t i = 0; i < n; i++) {
            if (buf[i] == 'V' && i + 1 < n) {
                int pct = buf[i + 1];
                i++;
                if (!g_force_soft && volume_set_pct(pct) == 0)
                    fprintf(stderr, "[音量] 硬件音量 -> %d%%\n", g_vol_pct);
                else {
                    soft_vol_set(pct);
                    fprintf(stderr, "[音量] 软件音量 -> %d%%（实时生效）\n", g_soft_vol);
                }
            }
        }
    }
}

static int clock_get_cur(void)
{
    if (g_uac2) {
        uint32_t v = 0;
        int r = usb_control(0xA1, 0x81, 0x0100, uac2_index_if(g_clock, g_clock_iface), &v, 4, 1000);
        if (r >= 0) return (int)v;
        unsigned char b[3] = {0, 0, 0};
        r = usb_control(0xA2, 0x81, 0x0100, (uint16_t)g_ep_out, b, 3, 1000);
        if (r < 0) return r;
        return (int)(b[0] | (b[1] << 8) | (b[2] << 16));
    } else {
        unsigned char b[3] = {0, 0, 0};
        int r = usb_control(0xA2, 0x81, 0x0100, (uint16_t)g_ep_out, b, 3, 1000);
        if (r < 0) return r;
        return (int)(b[0] | (b[1] << 8) | (b[2] << 16));
    }
}

static int clock_get_range(uint32_t *lo, uint32_t *hi, uint32_t *res)
{
    if (g_uac2) {
        uint32_t b[3] = {0, 0, 0};
        int r = usb_control(0xA1, 0x82, 0x0100, uac2_index_if(g_clock, g_clock_iface), b, 12, 1000);
        if (r < 0) return r;
        *lo = b[0]; *hi = b[1]; *res = b[2];
        return 0;
    } else {
        unsigned char b[6] = {0, 0, 0, 0, 0, 0};
        int r = usb_control(0xA2, 0x82, 0x0100, (uint16_t)g_ep_out, b, 6, 1000);
        if (r < 0) return r;
        *lo = b[0] | (b[1] << 8) | (b[2] << 16);
        *hi = b[3] | (b[4] << 8) | (b[5] << 16);
        *res = 0;
        return 0;
    }
}

static int clock_set_cur_uac1(uint32_t rate);
static int clock_set_cur(uint32_t rate);

static int clock_set_cur(uint32_t rate)
{
    if (g_uac2) {
        int r = usb_control(0x21, 0x01, 0x0100, uac2_index_if(g_clock, g_clock_iface), &rate, 4, g_ctl_timeout);
        if (r >= 0) return r;
        /* 内核的 usbfs 会把 wIndex 低字节当成接口号去校验（UAC2 这里是实体号），
           于是返回 ENOENT。退回 UAC1 的"端点采样率"写法，很多 UAC2 设备也认。 */
        r = clock_set_cur_uac1(rate);
        if (r >= 0) {
            fprintf(stderr, "[信息] 采样率改用端点式请求设置成功\n");
            return r;
        }
        return -1;
    }
    return clock_set_cur_uac1(rate);
}

static int clock_set_cur_uac1(uint32_t rate)
{
    unsigned char b[3] = { (unsigned char)(rate & 0xFF),
                           (unsigned char)((rate >> 8) & 0xFF),
                           (unsigned char)((rate >> 16) & 0xFF) };
    return usb_control(0x22, 0x01, 0x0100, (uint16_t)g_ep_out, b, 3, g_ctl_timeout);
}

static uint8_t *ring;
static size_t ring_cap, ring_rd, ring_wr, ring_cnt;
static pthread_mutex_t ring_mx = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t  ring_cv = PTHREAD_COND_INITIALIZER;
static int g_eof = 0;
static unsigned long g_underrun_packets = 0, g_bytes_sent = 0;
static double g_gain = 1.0, g_freq = 440.0;
static int g_src_tone = 0;
static double g_phase = 0.0;
static int g_rate = 48000, g_ch = 2, g_bytes = 3;

static void ring_put(const uint8_t *p, size_t n)
{
    pthread_mutex_lock(&ring_mx);
    while (n > 0 && !g_quit) {
        while (ring_cnt == ring_cap && !g_quit)
            pthread_cond_wait(&ring_cv, &ring_mx);
        size_t room = ring_cap - ring_cnt;
        size_t k = n < room ? n : room;
        size_t tail = (ring_wr + k <= ring_cap) ? k : (ring_cap - ring_wr);
        memcpy(ring + ring_wr, p, tail);
        if (k > tail) memcpy(ring, p + tail, k - tail);
        ring_wr = (ring_wr + k) % ring_cap;
        ring_cnt += k;
        p += k; n -= k;
    }
    pthread_mutex_unlock(&ring_mx);
}

static size_t ring_get(uint8_t *dst, size_t want)
{
    pthread_mutex_lock(&ring_mx);
    size_t k = ring_cnt < want ? ring_cnt : want;
    size_t head = (ring_rd + k <= ring_cap) ? k : (ring_cap - ring_rd);
    memcpy(dst, ring + ring_rd, head);
    if (k > head) memcpy(dst + head, ring, k - head);
    ring_rd = (ring_rd + k) % ring_cap;
    ring_cnt -= k;
    pthread_cond_signal(&ring_cv);
    pthread_mutex_unlock(&ring_mx);
    return k;
}

static void *feeder(void *arg)
{
    (void)arg;
    size_t chunk = 8192;
    uint8_t *buf = malloc(chunk);
    fprintf(stderr, "[信息] 模式=%s 输入=%s\n",
            g_src_tone ? "tone(正弦波自测)" : "play(stdin 裸PCM)",
            g_src_tone ? "内部生成" : "stdin");
    if (!g_src_tone) {
        int first = 1;
        while (!g_quit) {
            ssize_t r = read(STDIN_FILENO, buf, chunk);
            if (r <= 0) break;
            if (first && r >= 8) {
                first = 0;
                long long s0 = 0, s1 = 0, s2 = 0, s3 = 0;
                if (g_bytes == 2) {
                    s0 = (short)(buf[0] | (buf[1] << 8));
                    s1 = (short)(buf[2] | (buf[3] << 8));
                    s2 = (short)(buf[4] | (buf[5] << 8));
                    s3 = (short)(buf[6] | (buf[7] << 8));
                }
                double sum = 0;
                int n = 0;
                for (ssize_t i = 0; i + 1 < r && n < 4000; i += 2) {
                    short v = (short)(buf[i] | (buf[i + 1] << 8));
                    sum += (double)v * v;
                    n++;
                }
                double rms = (n > 0) ? sqrt(sum / n) : 0;
                fprintf(stderr, "[数据] 首包样本=%lld,%lld,%lld,%lld RMS=%.0f\n",
                        s0, s1, s2, s3, rms);
            }
            ring_put(buf, (size_t)r);
        }
        fprintf(stderr, "[数据] stdin 结束\n");
    } else {
        while (!g_quit) {
            size_t nf = 512;
            size_t need = nf * (size_t)g_ch * (size_t)g_bytes;
            if (need > chunk) { chunk = need; buf = realloc(buf, chunk); }
            for (size_t i = 0; i < nf; i++) {
                double v = sin(g_phase) * 0.30 * g_gain;
                g_phase += 2.0 * M_PI * g_freq / (double)g_rate;
                if (g_phase > 2 * M_PI) g_phase -= 2 * M_PI;
                int32_t s = (int32_t)lrint(v * 2147483647.0);
                for (int c = 0; c < g_ch; c++) {
                    uint8_t *o = buf + (i * (size_t)g_ch + (size_t)c) * (size_t)g_bytes;
                    if (g_bytes == 2) { int16_t s16 = (int16_t)(s >> 16); memcpy(o, &s16, 2); }
                    else if (g_bytes == 3) { uint32_t u = (uint32_t)s; o[0] = u & 0xFF; o[1] = (u >> 8) & 0xFF; o[2] = (u >> 16) & 0xFF; }
                    else { memcpy(o, &s, 4); }
                }
            }
            ring_put(buf, nf * (size_t)g_ch * (size_t)g_bytes);
        }
    }
    g_eof = 1;
    pthread_mutex_lock(&ring_mx);
    pthread_cond_broadcast(&ring_cv);
    pthread_mutex_unlock(&ring_mx);
    free(buf);
    return NULL;
}

typedef struct {
    struct usbdevfs_urb *urb;
    uint8_t *buf;
    int busy;
} urb_slot_t;

static urb_slot_t *slots;
static int g_nurbs = 8, g_fs = 8, g_alt = 2;
static uint64_t g_frame_acc = 0;
/* 发送节拍器：等时流必须严格按 1ms 一包发出去。
   以前只要 URB 完成就立刻再提交，结果是"全速灌"（实测 7.7 倍速），
   设备收到的数据量远超实时，听感就是没声/变调。 */
static double g_t0 = 0.0;
static int g_next_frame = -1;   /* 下一个包应该落在哪一帧（保证连续） */
static int g_frame_errors = 0;  /* 真正被内核判失败的帧（status!=0） */
static unsigned long g_len_diffs = 0;  /* 设备实收长度 != 我们要发的长度（仅供参考） */
static int g_slot_exhausted = 0;       /* 没有空闲槽位、想发发不出去的次数 */
static long long g_submitted = 0;

static double now_sec(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

/* 现在"应该"发到第几包了（开头给 3 包余量，避免起播抖动） */
/* 提前量：一直比实时快 24ms 排队，让内核手里始终有几帧余量，
   否则"刚好赶上"的发包方式一旦抖动就会断断续续。 */
static double g_lead_ms = 24.0;    /* 发送提前量，可配（--lead） */

static long long packets_due(void)
{
    if (g_t0 <= 0.0) g_t0 = now_sec();
    double el = now_sec() - g_t0 + g_lead_ms / 1000.0;
    return (long long)(el * (double)g_denom);
}

static int next_packet_bytes(void)
{
    uint64_t num = g_frame_acc + (uint64_t)g_rate;
    int frames = (int)(num / g_denom);
    g_frame_acc = num % g_denom;
    return frames * g_ch * g_bytes;
}

static void soft_vol_apply(uint8_t *p, size_t bytes)
{
    if (g_soft_vol < 0 || g_soft_gain >= 0.99999) return;
    size_t frame = (size_t)g_ch * (size_t)g_bytes;
    if (!frame) return;
    size_t ns = bytes / frame;
    for (size_t i = 0; i < ns; i++) {
        uint8_t *o = p + i * frame;
        for (int c = 0; c < g_ch; c++, o += g_bytes) {
            if (g_bytes == 2) {
                int16_t v; memcpy(&v, o, 2);
                int32_t t = (int32_t)((double)v * g_soft_gain);
                if (t > 32767) t = 32767; else if (t < -32768) t = -32768;
                int16_t o16 = (int16_t)t; memcpy(o, &o16, 2);
            } else if (g_bytes == 3) {
                int32_t v = (int32_t)((uint32_t)o[0] | ((uint32_t)o[1] << 8) | ((uint32_t)o[2] << 16));
                if (v & 0x800000) v -= 0x1000000;
                int32_t t = (int32_t)((double)v * g_soft_gain);
                if (t > 8388607) t = 8388607; else if (t < -8388608) t = -8388608;
                o[0] = (uint8_t)(t & 0xFF);
                o[1] = (uint8_t)((t >> 8) & 0xFF);
                o[2] = (uint8_t)((t >> 16) & 0xFF);
            } else {
                int32_t v; memcpy(&v, o, 4);
                int64_t t = (int64_t)((double)v * g_soft_gain);
                if (t > 2147483647LL) t = 2147483647LL;
                else if (t < -2147483648LL) t = -2147483648LL;
                int32_t o32 = (int32_t)t; memcpy(o, &o32, 4);
            }
        }
    }
}

/* ===== 竞争恢复 =====
   别的程序（AudioFlinger / Poweramp / 音量键）碰过这块声卡时，内核会把接口
   停掉或者把端点 stall 掉。以前提交失败就直接 return -errno，主循环见到负数
   就 stopping=1 收摊 —— 一次 EPIPE 就整首没声。现在就地恢复：
   清 halt → alt 0 → alt N → 重设时钟；并且限流，避免错误风暴里反复折腾。 */
static double g_last_recover = 0.0;
static int g_recover_count = 0;
static double g_suppress_until = 0.0;   /* 这段时间里的丢帧不再触发自愈/刷屏 */

/* ===== 日志详细级别（usb_sink.log 的写入量控制）=====
   0 = 只在异常/恢复/自愈时写（安静，适合长期挂机）
   1 = 默认：健康时每 5 秒一行，异常时每 1 秒（详细三行）
   2 = 调试：每秒都写（旧行为）
   另外：连续两次生成的"状态行"内容完全一样时不再重复写，只在下次内容变化时
   补一句"上一条相同内容重复 N 次" —— 同样的信息，体积小一个数量级。 */
static int g_verbose = 1;
static char g_last_stat[512] = "";
static int g_stat_repeat = 0;

/* 别的程序（AudioFlinger/别的播放器）把设备抢回去时，内核会把驱动重新绑上，
   我们之前 CLAIM 的接口就没了 —— 光 set_alt 是抢不回来的，必须重新
   DISCONNECT_CLAIM + CLAIMINTERFACE 一次。 */
static void reclaim_ifaces(void)
{
    if (!g_force) return;
    int n = (g_nif > 0) ? g_nif : 1;
    if (g_nif <= 0) g_iflist[0] = g_iface;
    for (int i = 0; i < n; i++) {
        int ifno = g_iflist[i];
        if (ifno < 0) continue;
        struct usbdevfs_disconnect_claim dc;
        memset(&dc, 0, sizeof dc);
        dc.interface = (unsigned int)ifno;
        dc.flags = USBDEVFS_DISCONNECT_CLAIM_IF_DRIVER;
        snprintf((char *)dc.driver, sizeof dc.driver, "snd-usb-audio");
        ioctl(g_fd, USBDEVFS_DISCONNECT_CLAIM, &dc);
        ioctl(g_fd, USBDEVFS_CLAIMINTERFACE, &ifno);
    }
}

static void recover_stream(const char *why)
{
    double now = now_sec();
    if (now - g_last_recover < 0.20) return;
    g_last_recover = now;
    g_recover_count++;
    if (g_recover_count <= 8 || (g_recover_count % 20) == 0)
        fprintf(stderr, "[恢复] %s → 重新认领接口 + 激活 alt %d + 重设 %d Hz（第 %d 次）\n",
                why ? why : "端点异常", g_alt, g_rate, g_recover_count);
    g_suppress_until = now + 0.30;      /* 这次恢复带出来的丢帧不重复报警 */
    ioctl(g_fd, USBDEVFS_CLEAR_HALT, &g_ep_out);
    reclaim_ifaces();                   /* 抢回被内核驱动重新绑走的接口 */
    set_alt(0);
    set_alt(g_alt);
    /* 控制请求用短超时：设备被别人占着时 SET_CUR 很容易一直不回 */
    int saved = g_ctl_timeout;
    g_ctl_timeout = 120;
    clock_set_cur((uint32_t)g_rate);
    g_ctl_timeout = saved;
    g_t0 = now_sec();
    g_submitted = 0;
    g_next_frame = -1;
    g_frame_acc = 0;
}

static int fill_and_submit(urb_slot_t *s)
{
    struct usbdevfs_urb *u = s->urb;
    u->buffer = s->buf;
    u->buffer_length = 0;

    /* 节拍控制：到期的包数 - 已提交 = 这次最多能装几包 */
    long long due = packets_due();
    long long can = due - g_submitted;
    /* 攒满一整包 URB 再提交。以前 can 只要 >0 就发 1 个包的 URB，
       结果"在途"长期只有 1，内核手里只有 4ms 数据，抖一下就丢帧。 */
    if (can <= 0) return 0;              /* 还没到该发的节拍 */
    /* 允许"能发几包发几包"，配合自己排帧号，内核手里才会真正攒出 lead 那么厚的队列 */
    int npk = (can < g_fs) ? (int)can : g_fs;

    for (int i = 0; i < npk; i++) {
        int want = next_packet_bytes();
        size_t got = ring_get(s->buf + u->buffer_length, (size_t)want);
        if (got < (size_t)want) {
            memset(s->buf + u->buffer_length + got, 0, (size_t)want - got);
            g_underrun_packets++;
        }
        if (got) {
            /* 一次性自检：打印缩放前后的头两个采样，确认软件音量真的落到数据上 */
            if (!g_vol_dbg && g_bytes == 2 && got >= 8) {
                int16_t *q = (int16_t *)(s->buf + u->buffer_length);
                int a0 = q[0], a1 = q[1];
                soft_vol_apply(s->buf + u->buffer_length, got);
                q = (int16_t *)(s->buf + u->buffer_length);
                fprintf(stderr, "[音量] 首包电平 %d,%d -> %d,%d（增益 %.3f）\n",
                        a0, a1, q[0], q[1], g_soft_gain);
                g_vol_dbg = 1;
            } else {
                soft_vol_apply(s->buf + u->buffer_length, got);
            }
            /* 统计最近一包的电平：音量改了这里必须跟着变，否则说明没生效 */
            if (g_bytes == 2) {
                int16_t *q = (int16_t *)(s->buf + u->buffer_length);
                size_t ns = got / 2;
                if (ns > 0) {
                    double acc = 0.0;
                    size_t step = (ns > 256) ? (ns / 256) : 1;
                    size_t cnt = 0;
                    for (size_t k = 0; k < ns; k += step) {
                        double v = (double)q[k] / 32768.0;
                        acc += v * v; cnt++;
                    }
                    if (cnt) {
                        double r = 10.0 * log10(acc / cnt + 1e-12);
                        g_last_rms = r;
                    }
                }
            }
        }
        u->iso_frame_desc[i].length = want;
        u->iso_frame_desc[i].actual_length = 0;
        u->iso_frame_desc[i].status = 0;
        u->buffer_length += want;
    }
    u->number_of_packets = npk;
    u->actual_length = 0;
    u->error_count = 0;
    u->status = 0;
    /* 显式给出起始帧号，包与包之间不留空帧；
       第一包用 ISO_ASAP 让内核给个起点，之后自己续。 */
    if (g_asap || g_next_frame < 0) {
        /* 让内核自己排帧号：它会紧接上一包往后排，手里就会常备几包数据。
           以前自己算 start_frame，一旦与主控帧号错位，URB 会被判成"帧已过"，
           提交即完成 —— 在途长期是 0，听感就是每隔十几秒卡几次。 */
        u->flags = USBDEVFS_URB_ISO_ASAP;
    } else {
        u->flags = 0;
        u->start_frame = g_next_frame & 0x7FF;
    }
    if (ioctl(g_fd, USBDEVFS_SUBMITURB, u) < 0) {
        int e = errno;
        if (e == EPIPE) {
            /* 端点 stall：清一下 halt 就能继续，没必要重建整条流（重建有可闻的断点） */
            ioctl(g_fd, USBDEVFS_CLEAR_HALT, &g_ep_out);
            return 0;
        }
        if (e == ESHUTDOWN || e == EPROTO || e == ENODEV || e == ENOENT || e == ECONNRESET) {
            recover_stream("提交 URB 失败");
            return 0;                 /* 包数不前进，恢复后下一轮接着试 */
        }
        return -e;
    }
    g_submitted += npk;
    if (g_next_frame >= 0) g_next_frame = (g_next_frame + npk) & 0x7FF;
    g_bytes_sent += (unsigned long)u->buffer_length;
    return npk;
}

/* 看门狗：播放器/Termux 被划掉时，Python 来不及做任何清理，
   这里由底层进程自己发现"老大了"，先还接口再退出。 */
static int watch_alive(void)
{
    if (g_watch_pid <= 0) return 1;
    if (kill(g_watch_pid, 0) == 0) return 1;
    if (errno == EPERM) return 1;       /* 存在但没权限发信号，算活着 */
    fprintf(stderr, "[看门狗] 播放器进程 %d 已退出，正在归还 USB 接口并退出\n", g_watch_pid);
    return 0;
}

static void on_signal(int sig)
{
    if (sig == SIGUSR1) g_paused = 1;
    else if (sig == SIGUSR2) g_paused = 0;
    else g_quit = 1;
}

static int ring_empty(void)
{
    pthread_mutex_lock(&ring_mx);
    int e = (ring_cnt == 0);
    pthread_mutex_unlock(&ring_mx);
    return e;
}

static void usage(void)
{
    fprintf(stderr,
        "用法: usbsink probe\n"
        "      usbsink tone --rate 48000 --bits 24 [--freq 440] [--seconds 3]\n"
        "      usbsink play --rate 48000 --bits 24     (裸 PCM 由 stdin 输入)\n"
        "选项: --ch 2  --urb 4  --frames 8  --gain 1.0\n");
}

static const char *get_opt(int argc, char **argv, const char *name)
{
    for (int i = 2; i < argc - 1; i++)
        if (strcmp(argv[i], name) == 0) return argv[i + 1];
    return NULL;
}

int main(int argc, char **argv)
{
    if (argc < 2) { usage(); return 2; }
    const char *mode = argv[1];

    const char *ev = getenv("TERMUX_USB_FD");
    if (ev && *ev) g_fd = atoi(ev);

    const char *s;
    if ((s = get_opt(argc, argv, "--rate")))   g_rate  = atoi(s);
    if ((s = get_opt(argc, argv, "--ch")))     g_ch    = atoi(s);
    if ((s = get_opt(argc, argv, "--bits")))   g_bytes = atoi(s) / 8;
    if ((s = get_opt(argc, argv, "--urb")))    g_nurbs = atoi(s);
    if ((s = get_opt(argc, argv, "--frames"))) g_fs    = atoi(s);
    if ((s = get_opt(argc, argv, "--gain")))   g_gain  = atof(s);
    if ((s = get_opt(argc, argv, "--freq")))   g_freq  = atof(s);
    double seconds = 0;
    if ((s = get_opt(argc, argv, "--seconds"))) seconds = atof(s);
    /* ---- 拓扑参数：由播放器按 usbprobe 探测结果传入，不再写死 ---- */
    if ((s = get_opt(argc, argv, "--ac-iface"))) g_ac_iface = atoi(s);
    if ((s = get_opt(argc, argv, "--as-iface"))) g_iface    = atoi(s);
    if ((s = get_opt(argc, argv, "--ep")))       g_ep_out   = (int)strtol(s, NULL, 0);
    if ((s = get_opt(argc, argv, "--clock")))    g_clock    = atoi(s);
    if ((s = get_opt(argc, argv, "--unit")))     g_vol_unit = atoi(s);
    if ((s = get_opt(argc, argv, "--cap-iface"))) g_cap_iface = atoi(s);
    if ((s = get_opt(argc, argv, "--uac")))      g_uac2     = (atoi(s) == 2);
    if ((s = get_opt(argc, argv, "--has-vol")))  g_has_vol  = atoi(s);
    if ((s = get_opt(argc, argv, "--force")))    g_force    = atoi(s);
    if ((s = get_opt(argc, argv, "--soft-vol"))) g_force_soft = atoi(s);
    if ((s = get_opt(argc, argv, "--no-clock"))) g_no_clock = atoi(s);
    if ((s = get_opt(argc, argv, "--clock-first"))) g_clock_first = atoi(s);
    if ((s = get_opt(argc, argv, "--uac1-clock"))) g_uac1_clock = atoi(s);
    if ((s = get_opt(argc, argv, "--clock-sel"))) g_clock_sel = atoi(s);
    if ((s = get_opt(argc, argv, "--settle"))) g_settle_ms = atoi(s);
    if ((s = get_opt(argc, argv, "--clock-iface"))) g_clock_iface = atoi(s);
    if ((s = get_opt(argc, argv, "--asap"))) g_asap = atoi(s);
    if ((s = get_opt(argc, argv, "--hw-vol-blind"))) g_hw_blind = atoi(s);
    if ((s = get_opt(argc, argv, "--micro"))) g_denom = atoi(s) ? 8000 : 1000;
    if ((s = get_opt(argc, argv, "--denom"))) {
        int d = atoi(s);
        if (d >= 1000 && d <= 8000) g_denom = d;
    }
    if (!g_force) {
        const char *f = getenv("USBSINK_FORCE");   /* 参数没传到时的兜底 */
        if (f && *f && atoi(f)) g_force = 1;
    }
    if ((s = get_opt(argc, argv, "--ifaces"))) {
        char buf[64];
        snprintf(buf, sizeof buf, "%s", s);
        char *save = NULL;
        char *tok = strtok_r(buf, ", ", &save);
        while (tok && g_nif < 6) {
            g_iflist[g_nif++] = atoi(tok);
            tok = strtok_r(NULL, ", ", &save);
        }
    }
    if ((s = get_opt(argc, argv, "--watch-pid"))) g_watch_pid = atoi(s);
    if ((s = get_opt(argc, argv, "--verbose")))   g_verbose = atoi(s);
    {
        const char *vb = getenv("USBSINK_VERBOSE");
        if (vb && *vb) g_verbose = atoi(vb);
    }
    if (g_verbose < 0) g_verbose = 0;
    if (g_verbose > 2) g_verbose = 2;
    if ((s = get_opt(argc, argv, "--lead")))      g_lead_ms  = atof(s);
    if (g_lead_ms < 0) g_lead_ms = 0;
    if (g_lead_ms > 200) g_lead_ms = 200;
    /* 在途上限 = URB 数 × 每 URB 包数 × 每包时长。
       lead 比它大是追不上的：节拍器会一直"欠"着 lead-上限 的时间，
       日志里就是"提前 -24 ms"，队列永远是满的、一点余量都没有 ——
       后台被限流或别的程序抢 CPU 时立刻就是一顿。这里把它收到上限以内。 */
    {
        double depth_ms = (double)g_nurbs * (double)g_fs * 1000.0 / (double)g_denom;
        if (g_lead_ms > depth_ms - 1.0) {
            double cut = depth_ms > 3.0 ? depth_ms - 1.0 : depth_ms * 0.5;
            fprintf(stderr, "[参数] lead %.1f ms 超过在途上限 %.1f ms"
                            "（%d URB × %d 包 @ %d Hz），收到 %.1f ms\n",
                    g_lead_ms, depth_ms, g_nurbs, g_fs, g_denom, cut);
            g_lead_ms = cut;
        }
    }
    if ((s = get_opt(argc, argv, "--alt16")))    g_alt_map[2] = atoi(s);
    if ((s = get_opt(argc, argv, "--alt24")))    g_alt_map[3] = atoi(s);
    if ((s = get_opt(argc, argv, "--alt32")))    g_alt_map[4] = atoi(s);
    if ((s = get_opt(argc, argv, "--mps16")))    g_mps_map[2] = atoi(s);
    if ((s = get_opt(argc, argv, "--mps24")))    g_mps_map[3] = atoi(s);
    if ((s = get_opt(argc, argv, "--mps32")))    g_mps_map[4] = atoi(s);

    if (strcmp(mode, "probe") == 0) {
        if (g_fd < 0) { fprintf(stderr, "没有拿到设备 fd（TERMUX_USB_FD）\n"); return 3; }
        int cur = clock_get_cur();
        uint32_t lo = 0, hi = 0, res = 0;
        int rr = clock_get_range(&lo, &hi, &res);
        printf("=== USB 音频时钟探测 ===\n");
        if (cur > 0) printf("当前采样率: %d Hz\n", cur);
        else         printf("当前采样率读取失败: %s\n", strerror(-cur));
        if (rr == 0) {
            printf("支持范围: %u ~ %u Hz  步进 %u\n", lo, hi, res);
            int cand[] = {44100, 48000, 96000, 192000, 384000};
            printf("档位试探:");
            for (unsigned i = 0; i < sizeof(cand) / sizeof(cand[0]); i++) {
                if ((uint32_t)cand[i] < lo || (uint32_t)cand[i] > hi) continue;
                int r = clock_set_cur((uint32_t)cand[i]);
                int back = (r < 0) ? -1 : clock_get_cur();
                printf(" %d%s", cand[i], (back == cand[i]) ? "✓" : "✗");
                fflush(stdout);
            }
            printf("\n");
            if (cur > 0) clock_set_cur((uint32_t)cur);
        } else {
            printf("支持范围读取失败: %s\n", strerror(-rr));
        }
        (void)g_ep_out;
        return 0;
    }

    if (g_bytes != 2 && g_bytes != 3 && g_bytes != 4) { fprintf(stderr, "位深只支持 16/24/32\n"); return 2; }

    /* topo 模式：只回显解析出来的拓扑，不需要设备（方便验证参数传递） */
    if (strcmp(mode, "topo") == 0) {
        printf("ac_iface=%d as_iface=%d ep=0x%02x clock=%d unit=%d uac=%d has_vol=%d\n",
               g_ac_iface, g_iface, g_ep_out, g_clock, g_vol_unit, g_uac2, g_has_vol);
        printf("alt: 16bit=%d(%d) 24bit=%d(%d) 32bit=%d(%d)\n",
               g_alt_map[2], g_mps_map[2], g_alt_map[3], g_mps_map[3],
               g_alt_map[4], g_mps_map[4]);
        printf("play: rate=%d bits=%d ch=%d bytes=%d\n", g_rate, g_bytes * 8, g_ch, g_bytes);
        printf("buf: urb=%d frames=%d lead=%.1fms\n", g_nurbs, g_fs, g_lead_ms);
        printf("force=%d ifaces=%d[", g_force, g_nif);
        for (int i = 0; i < g_nif; i++) printf("%s%d", i ? "," : "", g_iflist[i]);
        printf("] watch_pid=%d\n", g_watch_pid);
        return 0;
    }

    if (g_fd < 0) { fprintf(stderr, "没有拿到设备 fd（TERMUX_USB_FD）\n"); return 3; }
    g_src_tone = (strcmp(mode, "tone") == 0);

    signal(SIGUSR1, on_signal);
    signal(SIGUSR2, on_signal);
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);
    signal(SIGPIPE, SIG_IGN);
    prctl(PR_SET_PDEATHSIG, SIGTERM);
    /* 把真实 pid 写出去：播放器暂停/续播的 SIGUSR1/2 必须发给本进程，
       发给 termux-usb（我们 spawn 的那个进程）会直接把它 SIGUSR1 打死，
       连带着 usbsink 因为 PDEATHSIG 一起收摊 —— 之前"一暂停就断开"就是这个。 */
    {
        const char *pf = getenv("USBSINK_PIDFILE");
        if (pf && *pf) {
            FILE *f = fopen(pf, "w");
            if (f) { fprintf(f, "%d\n", (int)getpid()); fclose(f); }
        }
    }       /* 父进程(termux-usb)没了就收到 SIGTERM */
    if (g_watch_pid > 0)
        fprintf(stderr, "[看门狗] 监视播放器进程 %d\n", g_watch_pid);

    int r = claim_iface();
    if (r > 0) {
        fprintf(stderr, "[占用] 接口 %d 正被系统/其他应用使用（AudioFlinger 或别的播放器）\n",
                g_iface);
        fprintf(stderr, "[占用] 想让独占成功：先暂停/关闭其它播放器，然后重试\n");
        return 7;
    }
    if (r < 0) {
        fprintf(stderr, "[错误] claim 接口 %d 失败: %s\n", g_iface, strerror(-r));
        return 7;
    }
    fprintf(stderr, "[信息] 接口 %d 已独占\n", g_iface);

    g_alt = (g_bytes >= 2 && g_bytes <= 4) ? g_alt_map[g_bytes] : -1;
    if (g_alt < 0) {
        fprintf(stderr, "[错误] 设备没有 %d bit 的播放 alt 设置\n", g_bytes * 8);
        release_iface();
        return 4;
    }
    if (set_alt(g_alt) < 0) {
        int e = errno;
        fprintf(stderr, "[错误] 切 alt %d 失败: %s\n", g_alt, strerror(e));
        if (e == EBUSY)
            fprintf(stderr, "[占用] 接口被占用：先暂停其它播放器/系统音频再试\n");
        release_iface();
        return 4;
    }
    fprintf(stderr, "[信息] alt %d 已激活（%d bit / %d ch / %d Hz 等时流）\n",
            g_alt, g_bytes * 8, g_ch, g_rate);

    /* 顺序按设备厂商惯用做法：先激活 alt，再设采样率。
       反过来的话，类请求可能打在未激活的 alt 上被 STALL。 */
    if (g_clock <= 0) {
        fprintf(stderr, "[信息] 这台设备没有报告时钟源，保持它自己的时钟（按 %d Hz 送）\n",
                g_rate);
        goto skip_clock;
    }
    if (g_clock_first) {
        int rr = g_uac1_clock ? clock_set_cur_uac1((uint32_t)g_rate)
                              : clock_set_cur((uint32_t)g_rate);
        fprintf(stderr, "[实验] 切 alt 之前先设时钟 %d Hz -> %s\n",
                g_rate, rr < 0 ? strerror(-rr) : "ACK");
    }
    if (!g_no_clock && !g_clock_first) {
        if (g_clock_sel > 0) {
            uint8_t selb = (uint8_t)g_clock_sel;
            int rs = usb_control(0x21, 0x01, 0x0A00, uac2_index_if(g_clock, g_clock_iface), &selb, 1, 1000);
            fprintf(stderr, "[实验] 先写 CLOCK_SELECTOR=%d -> %s\n",
                    g_clock_sel, rs < 0 ? strerror(-rs) : "ACK");
        }
        int cur0 = clock_get_cur();
        if (cur0 > 0) fprintf(stderr, "[信息] 原采样率 %d Hz\n", cur0);
        int rr = g_uac1_clock ? clock_set_cur_uac1((uint32_t)g_rate)
                              : clock_set_cur((uint32_t)g_rate);
        if (rr < 0)
            fprintf(stderr, "[警告] 设置采样率失败: %s（保持设备当前时钟）\n",
                    strerror(-rr));
        int cur1 = clock_get_cur();
        if (cur1 > 0)
            fprintf(stderr, "[信息] 采样率 = %d Hz（设备读回 %d）\n", g_rate, cur1);
        else if (rr >= 0)
            fprintf(stderr, "[信息] 采样率已设为 %d Hz（设备回了 ACK，但不支持读回校验）\n", g_rate);
        else
            fprintf(stderr, "[警告] 采样率没设上、也读不回（GET_CUR 失败），设备实际时钟未知\n");
        /* 设备明说不支持 -> 交回播放器决定（不在这里硬错，避免整条链路死掉） */
        if (cur1 > 0 && cur1 != g_rate)
            fprintf(stderr, "[警告] 设备实际时钟 %d Hz 与发送速率 %d Hz 不一致，"
                            "可能有轻微变速\n", cur1, g_rate);
    } else if (g_no_clock) {
        fprintf(stderr, "[实验] 跳过采样率设置，按设备当前时钟发 %d Hz\n", g_rate);
    }
skip_clock:;

    fprintf(stderr, "[参数] urb=%d frames=%d lead=%.1fms rate=%d bits=%d\n",
            g_nurbs, g_fs, g_lead_ms, g_rate, g_bytes * 8);

    if (g_settle_ms > 0) {
        fprintf(stderr, "[实验] 设完采样率后等 %d ms 让设备重锁\n", g_settle_ms);
        usleep((useconds_t)g_settle_ms * 1000);
    }

    /* --ctl 控制 FIFO 路径，--vol 初始硬件音量百分比 */
    const char *ctl_path = NULL;
    if ((s = get_opt(argc, argv, "--ctl"))) ctl_path = s;
    if ((s = get_opt(argc, argv, "--vol"))) g_vol_pct = atoi(s);
    if ((s = get_opt(argc, argv, "--vol-boost"))) g_vol_boost = atoi(s);
    {
        const char *vb = getenv("USBSINK_VOLBOOST");
        if (vb && *vb) g_vol_boost = atoi(vb);
    }
    if (g_vol_boost < 0) g_vol_boost = 0;
    if (g_vol_boost > 40) g_vol_boost = 40;

    /* --buf 秒数：越小暂停/切歌响应越快，越大抗抖动越好（默认 0.5s） */
    double buf_sec = 0.5;
    if ((s = get_opt(argc, argv, "--buf"))) {
        buf_sec = atof(s);
        if (buf_sec < 0.1) buf_sec = 0.1;
        if (buf_sec > 4.0) buf_sec = 4.0;
    }

    /* 硬件音量：先读范围，再设初始值 */
    if (g_vol_unit <= 0) {
        g_has_vol = 0;
        fprintf(stderr, "[音量] 设备没有报告音量单元，走软件音量\n");
        r = -1;
    } else if (!g_has_vol) {
        fprintf(stderr, "[音量] 描述符里 Feature Unit 没有音量控制，改用软件音量\n");
        r = -1;
    } else {
        r = volume_probe();
    }
    if (r == 0) {
        int cur_vol = volume_get();
        if (g_vol_boost)
            fprintf(stderr, "[音量] 响度补偿 +%d%%（下发的百分比整体抬高 %d 个点，100%% 封顶）\n",
                    g_vol_boost, g_vol_boost);
        fprintf(stderr, "[音量] 硬件音量可用：范围 %d ~ %d (1/256 dB, %.1f ~ %.1f dB)，当前 %d\n",
                g_vol_min, g_vol_max, g_vol_min / 256.0, g_vol_max / 256.0, cur_vol);
        if (volume_set_pct(g_vol_pct) == 0)
            fprintf(stderr, "[音量] 已设为 %d%%\n", g_vol_pct);
    } else if (!g_force_soft && g_has_vol && g_hw_blind) {
        /* 设备不支持 GET_RANGE（只写），但 SET_CUR 可能是有效的。
           按 UAC2 最常见的范围 -128~0 dB、步进 1/256 dB 盲写一次。 */
        /* 假定范围 -60~0 dB：40% 约 -28 dB，既压得住又不至于听不见 */
        g_vol_min = -40 * 256; g_vol_max = 0; g_vol_res = 256; g_vol_ok = 1;
        if (volume_set_pct(g_vol_pct) == 0) {
            /* 盲写成功就算硬件音量生效：必须把 r 清零，
               否则下面 `if (g_force_soft || r != 0)` 会再叠一层软件音量
               —— 两重衰减（hw 46% + sw 46% ≈ -18dB 再叠 -28dB），
               而且状态行会一直打"软件音量"（用户 2026-12-15 报的就是这个）。 */
            r = 0;
            fprintf(stderr, "[音量] 硬件音量可用（只写模式，按 -40~0 dB 假定范围）\n");
        } else {
            g_vol_ok = 0;
            r = -1;
            fprintf(stderr, "[音量] 硬件音量写不进去（%s），改用软件音量\n", strerror(errno));
        }
    } else {
        fprintf(stderr, "[音量] 设备未提供硬件音量控制（%s），改用软件音量\n", strerror(-r));
    }
    if (g_force_soft || r != 0) {
        soft_vol_set(g_vol_pct);
        fprintf(stderr, "[音量] 软件音量 %d%%（播放中可实时调整）\n", g_soft_vol);
    }
    if (ctl_path) {
        g_ctl_fd = open(ctl_path, O_RDWR | O_NONBLOCK);
        if (g_ctl_fd < 0)
            fprintf(stderr, "[音量] 打开控制管道 %s 失败: %s（音量改动将不生效）\n",
                    ctl_path, strerror(errno));
        else
            fprintf(stderr, "[音量] 控制管道就绪：%s\n", ctl_path);
    }

    ring_cap = (size_t)((double)g_rate * g_ch * g_bytes * buf_sec);
    if (ring_cap < 4096) ring_cap = 4096;
    ring = calloc(1, ring_cap);
    slots = calloc((size_t)g_nurbs, sizeof(urb_slot_t));
    if (!ring || !slots) { fprintf(stderr, "内存不足\n"); release_iface(); return 2; }
    int pkt_max = (int)(((double)g_rate / 1000.0 + 1.0) * g_ch * g_bytes);
    for (int i = 0; i < g_nurbs; i++) {
        slots[i].urb = calloc(1, sizeof(struct usbdevfs_urb) +
                                 sizeof(struct usbdevfs_iso_packet_desc) * (size_t)g_fs);
        slots[i].buf = malloc((size_t)pkt_max * (size_t)g_fs + 64);
        if (!slots[i].urb || !slots[i].buf) { fprintf(stderr, "内存不足\n"); release_iface(); return 2; }
        struct usbdevfs_urb *u = slots[i].urb;
        u->type = USBDEVFS_URB_TYPE_ISO;
        u->endpoint = (uint8_t)g_ep_out;
        u->number_of_packets = g_fs;
        u->usercontext = &slots[i];
    }

    pthread_t th;
    if (pthread_create(&th, NULL, feeder, NULL) != 0) {
        fprintf(stderr, "线程创建失败\n"); release_iface(); return 2;
    }

    int inflight = 0;
    /* 先攒一点数据再开闸，避免起播第一包补静音 */
    for (int i = 0; i < 2000; i++) {
        size_t need = ring_cap / 4;
        int enough;
        pthread_mutex_lock(&ring_mx);
        enough = (ring_cnt >= need) || g_eof || g_quit;
        pthread_mutex_unlock(&ring_mx);
        if (enough) break;
        usleep(1000);
    }
    g_t0 = now_sec();
    g_submitted = 0;
    for (int i = 0; i < g_nurbs && !g_quit; i++) {
        int npk = fill_and_submit(&slots[i]);
        if (npk < 0) {
            fprintf(stderr, "[错误] 提交 URB 失败: %s\n", strerror(errno));
            release_iface();
            return 5;
        }
        if (npk > 0) { slots[i].busy = 1; inflight++; }
    }

    struct timespec t0;
    clock_gettime(CLOCK_MONOTONIC, &t0);
    double last_stat = 0.0;
    unsigned long iso_errors = 0;
    int stopping = 0;

    /* ==== 主循环：先收完成，再按 1ms 节拍补发，空转时小睡 ==== */
    while (!g_quit) {
        if (g_paused) {
            /* 暂停：把在途 URB 全部收回来。
               注意必须同步清掉 slot->busy —— 以前只减 inflight 不清 busy，
               这些槽位就永远"占着"了：暂停/恢复几次之后可用槽位越来越少，
               队列变浅 → 每次补包都赶不上 → 听感是"隔一会儿顿一下"，
               而且切歌（重新起进程）就好了。 */
            for (int i = 0; i < g_nurbs; i++) slots[i].busy = 0;
            while (inflight > 0) {
                struct usbdevfs_urb *done = NULL;
                if (ioctl(g_fd, USBDEVFS_REAPURBNDELAY, &done) < 0 || !done) {
                    /* 一个都拿不到了（可能已被 alt 0 取消），剩下的直接丢弃 */
                    break;
                }
                if (done->usercontext) ((urb_slot_t *)done->usercontext)->busy = 0;
                inflight--;
            }
            inflight = 0;
            set_alt(0);
            while (g_paused && !g_quit) {
                ctl_pump();
                if (!watch_alive()) { g_quit = 1; break; }
                usleep(20000);
            }
            if (g_quit) break;
            set_alt(g_alt);
            clock_set_cur((uint32_t)g_rate);   /* 重新激活后把采样率再设一次 */
            g_t0 = now_sec();          /* 恢复后重新对时 */
            g_submitted = 0;
            g_next_frame = -1;         /* 帧号重新问内核 */
            g_frame_acc = 0;           /* 小数余量清零，别把暂停期间"欠"的样本一次性补出来 */
            for (int i = 0; i < g_nurbs; i++) slots[i].busy = 0;
            continue;
        }

        ctl_pump();
        if (!watch_alive()) { g_quit = 1; break; }

        /* 1) 收已完成的 URB */
        int did_something = 0;
        for (;;) {
            struct usbdevfs_urb *done = NULL;
            if (ioctl(g_fd, USBDEVFS_REAPURBNDELAY, &done) < 0 || !done) break;
            inflight--;
            did_something = 1;
            if (done->usercontext) ((urb_slot_t *)done->usercontext)->busy = 0;
            if (g_next_frame < 0 && done->number_of_packets > 0)
                g_next_frame = (done->start_frame + done->number_of_packets) & 0x7FF;
            /* 逐包检查：等时包里被内核判失败的帧，就是听感上的"顿一下"。
               以前只统计 URB 级别的 status，漏掉了真正丢的帧。
               注意把"状态错"和"长度不同"分开记：
               长度不同在等时 OUT 上很常见（设备按自己的节拍收），
               以前把它也算进 g_frame_errors，等于每隔一秒就触发一次[自愈]
               （set_alt + 重设时钟），听感就是"有规律的顿"。
               现在只有真正 status!=0 才计入 heal 判据。 */
            int suppressed = (now_sec() < g_suppress_until);
            for (int k = 0; k < done->number_of_packets; k++) {
                if (done->iso_frame_desc[k].status != 0) {
                    if (!suppressed) g_frame_errors++;
                }
                if (done->iso_frame_desc[k].actual_length != done->iso_frame_desc[k].length)
                    g_len_diffs++;
            }
            if (done->status < 0 || done->error_count > 0) {
                iso_errors++;
                /* -ENOENT(-2) 是"URB 被内核取消了"，最常见的原因就是接口被
                   别的程序/内核驱动重新拿走；-ECONNRESET 同理。不立刻恢复的话，
                   要靠每秒一次的自愈，中间这几百毫秒就是用户听到的卡顿。 */
                if (done->status == -ESHUTDOWN || done->status == -EPIPE
                    || done->status == -EPROTO || done->status == -ENOENT
                    || done->status == -ECONNRESET)
                    recover_stream("URB 被取消/接口被抢");
                if (iso_errors <= 5)
                    fprintf(stderr, "[警告] URB 完成异常 status=%d error_count=%d\n",
                            done->status, done->error_count);
            }
        }

        /* 2) 按节拍补发：只要还有空槽、并且到了该发的包，就继续发 */
        if (!stopping) {
            if (g_eof && ring_empty()) {
                stopping = 1;
            } else {
                /* 诊断：明明该发包了却一个空槽都没有 —— 就是队列被占死/槽位泄漏 */
                {
                    int free_slots = 0;
                    for (int i = 0; i < g_nurbs; i++) if (!slots[i].busy) free_slots++;
                    if (free_slots == 0 && packets_due() > g_submitted) g_slot_exhausted++;
                }
                for (int i = 0; i < g_nurbs && !g_quit; i++) {
                    if (slots[i].busy) continue;
                    int npk = fill_and_submit(&slots[i]);
                    if (npk < 0) { stopping = 1; break; }
                    if (npk > 0) {
                        slots[i].busy = 1;
                        inflight++;
                        did_something = 1;
                    }
                }
            }
        } else if (inflight <= 0) {
            break;                      /* 收尾：发完剩下的就退出 */
        }

        /* 3) 让出 CPU：
              · 没事可做 -> 200µs
              · 在途已经排满（等设备把 URB 收走）-> 80µs
              以前队列满了还在空转，CPU 跑满；后台被限流时更容易顿。 */
        {
            double _period_us = (double)g_fs * 1000000.0 / (double)(g_denom > 0 ? g_denom : 1000);
            useconds_t _nap = (useconds_t)(_period_us / 2.0);
            if (_nap < 200) _nap = 200;
            if (_nap > 1000) _nap = 1000;
            if (!did_something) usleep(_nap);
            else if (inflight >= g_nurbs) usleep(_nap);   /* 队列满：让 CPU 歇一下 */
        }

        /* 4) 统计与时限 */
        struct timespec now_ts;
        clock_gettime(CLOCK_MONOTONIC, &now_ts);
        double el = (now_ts.tv_sec - t0.tv_sec) + (now_ts.tv_nsec - t0.tv_nsec) / 1e9;
        /* 打多勤：异常时永远 1 秒；健康时按详细级别 5 秒 / 1 秒 / 不打 */
        {
            int healthy_now = (g_underrun_packets == 0) && (iso_errors == 0)
                              && (g_frame_errors == 0) && (inflight > 10);
            double gap = 1.0;
            if (healthy_now) {
                if (g_verbose == 0)   gap = 1e9;   /* 健康就不打 */
                else if (g_verbose == 1) gap = 5.0;
            }
            if (el - last_stat < gap) goto skip_stats;
        }
        {
            /* 自愈：丢帧/欠载突然增多，通常是有别的程序（AudioFlinger、音量键、
               其它播放器）动过这块声卡，把 alt 或时钟改了。重新激活一次。 */
            static unsigned long last_bad = 0;
            static double last_heal = 0.0;
            unsigned long bad = (unsigned long)g_frame_errors + g_underrun_packets;
            /* 只有"内核真的判失败"或"欠载"才自愈，并且：
               · 窗口内至少要新增 5 次
               · 两次自愈之间至少隔 5 秒
               以前长度差异也算进来、门槛只有 2，结果每隔一秒就 set_alt 一次，
               自己把自己顿出规律来了。 */
            /* 刚做过恢复的话，这一秒的统计多半是那次恢复带出来的，别再自我触发一次 */
            if (bad > last_bad + 5 && (el - last_heal) > 5.0
                && (now_sec() - g_last_recover) > 3.0) {
                fprintf(stderr, "[自愈] 新增丢帧/欠载 %lu 次，重新激活 alt 与采样率\n",
                        bad - last_bad);
                set_alt(g_alt);
                clock_set_cur((uint32_t)g_rate);
                last_heal = el;
                last_bad = bad;
            } else if (bad > last_bad + 5) {
                /* 还在冷却期：先记账，别重复自愈 */
                last_bad = bad - 5;
            } else {
                last_bad = bad;
            }
            last_stat = el;
            {
                double fps = 0.0;
                if (el > 0.2 && g_ch > 0 && g_bytes > 0)
                    fps = (double)g_bytes_sent / ((double)g_ch * g_bytes) / el;
                /* 健康判定：没有欠载、没有 URB 异常、没有内核判失败的帧，并且在途队列够深。
                   满足就只打一行 —— 每秒 3 行 × 一小时的日志会把 usb_sink.log 撑到几十 MB，
                   而且这些数字全是 0 的时候没有任何信息量。 */
                int healthy = (g_underrun_packets == 0) && (iso_errors == 0)
                              && (g_frame_errors == 0) && (inflight > 10);
                if (healthy) {
                    /* 量化到"变化才看得出"的精度：这样连续几秒内容完全一样时
                       就能合并成一句"重复 N 次"，不丢任何信息 */
                    char buf[512];
                    snprintf(buf, sizeof buf,
                             "[状态] %.0fs 已送 %.1f MB / %.0f fps / 在途 %d / "
                             "提前 %.0f ms / %.0f dBFS%s",
                             el, g_bytes_sent / 1048576.0, fps, inflight,
                             (double)(g_submitted - packets_due()) * 1000.0 / (double)g_denom,
                             g_last_rms, (g_soft_vol >= 0) ? " / 软件音量" : "");
                    if (strcmp(buf, g_last_stat) == 0) {
                        g_stat_repeat++;
                    } else {
                        if (g_stat_repeat > 0)
                            fprintf(stderr, "%s（上一条相同内容又重复 %d 次）\n",
                                    buf, g_stat_repeat);
                        else
                            fprintf(stderr, "%s\n", buf);
                        snprintf(g_last_stat, sizeof g_last_stat, "%s", buf);
                        g_stat_repeat = 0;
                    }
                } else {
                    fprintf(stderr, "[状态] %.1fs 已送 %.1f KB / %.0f 帧每秒(目标 %d) / 欠载包 %lu / "
                                    "异常 %lu / 在途 %d / 帧错 %d / 长度差 %lu / 无空槽 %d%s\n",
                            el, g_bytes_sent / 1024.0, fps, g_rate, g_underrun_packets,
                            iso_errors, inflight, g_frame_errors, g_len_diffs,
                            g_slot_exhausted,
                            (g_soft_vol >= 0) ? " / 软件音量" : "");
                    fprintf(stderr, "       提前 %.1f ms（正=领先实时） / 粒度 %d Hz\n",
                            (double)(g_submitted - packets_due()) * 1000.0 / (double)g_denom,
                            g_denom);
                    fprintf(stderr, "       电平 %.1f dBFS  音量 %d%%  增益 %.3f\n",
                            g_last_rms, (g_soft_vol >= 0) ? g_soft_vol : g_vol_pct,
                            g_soft_gain);
                }
            }
        }
skip_stats:;
        if (seconds > 0 && el >= seconds) break;
    }

    if (g_quit || stopping) {
        set_alt(0);
    }
    pthread_mutex_lock(&ring_mx);
    g_quit = 1;
    pthread_cond_broadcast(&ring_cv);
    pthread_mutex_unlock(&ring_mx);
    pthread_join(th, NULL);

    fprintf(stderr, "[结束] 共送 %.1f KB，欠载 %lu 包，异常 %lu 次\n",
            g_bytes_sent / 1024.0, g_underrun_packets, iso_errors);

    release_iface();     /* alt 0 -> release -> 重新绑定内核驱动 */
    return 0;
}
