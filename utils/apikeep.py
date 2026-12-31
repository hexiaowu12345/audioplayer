#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Termux:API 保活 + 死亡拉起（只干这一件事）

为什么要有它
------------
通知栏那条常驻通知（音量按钮 / 进度）是 Termux:API 应用发的；
`termux-usb` 拿设备 fd 也要靠它。API 应用被系统清掉以后：
  · 通知栏那条通知跟着消失（用户看到的"api 没了"）
  · 下一首重新申请 USB fd 会失败 → 独占被降级 → 退回系统输出
所以"保活"和"死亡拉起"其实是一条链：API 活着，通知和独占才都在。

做的事（全部自动，用户不用记命令；开关在 set 分类的 volkeys 里）
---------------------------------------------------------------
保活：termux-api-start 起 com.termux.api/.KeepAliveService
      + 定期 poke（termux-volume 读一次，真调一次 API）
      + termux-wake-lock 续期
拉起（逐级升级，越往后越重）：
  1) 清残留客户端（只清非 Usb 的，绝不碰独占会话）→ 重发通知
  2) 重新起 KeepAliveService（termux-api-start）
  3) am start 唤醒 API 应用本体
  4) 重新拿 wake lock
  5) 音量键桥线程掉了 → 重启线程（volkeys.ensure_threads）
  6) 独占被降级 → 清掉"本次不再独占"的锁（下一首再试）
"""

import os
import subprocess
import threading
import time

WAKE_REFRESH = 300.0        # 秒：wake lock 续期间隔
USB_RESCUE_GAP = 120.0      # 秒：独占重试的最小间隔
USB_RESCUE_MAX = 3          # 本次运行最多重试几次

_LAST = {'api_start': 0.0, 'usb_rescue': 0.0, 'usb_n': 0}
_STATE = {'service_up': None}


def _run(cmd, timeout=8.0):
    """跑一条 termux-api 命令（超时杀整组）。返回 (rc, 输出+错误)。"""
    try:
        from utils.volkeys import _run_killable
        rc, out, _ms = _run_killable(cmd, timeout=timeout)
        return rc, (out or '')
    except Exception as exc:
        return 1, 'launch failed: %r' % (exc,)


def poke_api(timeout=6.0):
    """踢一脚 API：读一次系统音量。返回 (ok, 耗时ms)。"""
    t0 = time.time()
    rc, out = _run(['termux-volume'], timeout=timeout)
    ok = (rc == 0) and ('"stream"' in (out or ''))
    return ok, (time.time() - t0) * 1000.0


def start_api_service(timeout=8.0):
    """起 Termux:API 的 KeepAliveService（termux-api-start）。

    这就是"保活"的正主：API 应用有个常驻服务，服务在，进程就不容易被清。
    """
    for cmd in (['termux-api-start'],
                ['am', 'startservice', '-n', 'com.termux.api/.KeepAliveService'],
                ['am', 'startservice', 'com.termux.api/.KeepAliveService']):
        rc, out = _run(cmd, timeout=timeout)
        txt = (out or '').lower()
        if rc == 0 and 'error' not in txt and 'not found' not in txt \
                and 'exception' not in txt:
            _LAST['api_start'] = time.time()
            _STATE['service_up'] = True
            return True, ' '.join(cmd[:3])
    _STATE['service_up'] = False
    return False, ''


def stop_api_service(timeout=8.0):
    rc, _out = _run(['termux-api-stop'], timeout=timeout)
    return rc == 0


def wake_api_app(timeout=10.0):
    """唤醒 API 应用本体（服务被 ROM 掐掉时的重手段）。"""
    for cmd in (['am', 'start', '-n', 'com.termux.api/.PluginActivity'],
                ['termux-toast', '-g', 'middle', 'Termux:API 保活'],
                ['am', 'start', '-a', 'android.intent.action.MAIN',
                 '-n', 'com.termux/.app.TermuxActivity']):
        rc, out = _run(cmd, timeout=timeout)
        txt = (out or '').lower()
        if rc == 0 and 'error' not in txt and 'exception' not in txt:
            return True, ' '.join(cmd[:4])
    return False, ''


def wake_service_up():
    """KeepAliveService 还在不在？None = 判断不了。"""
    try:
        if not (os.path.exists('/system/bin/dumpsys')
                or _which('dumpsys')):
            return None
        r = subprocess.run(['dumpsys', 'activity', 'services'],
                           capture_output=True, text=True, timeout=12)
        txt = r.stdout or ''
        return 'com.termux.api/.KeepAliveService' in txt
    except Exception:
        return None


def _which(name):
    import shutil
    return shutil.which(name)


# ==================== 保活看门狗 ====================
class ApiKeeper(object):
    """一个后台线程，每 check_sec 秒体检一次；该补的补、该死的(？)拉起来。"""

    def __init__(self, bridge=None, now_playing_fn=None, log=print,
                 check_sec=30.0, revive=True, wakelock_fn=None,
                 usb_rescue_fn=None):
        self.bridge = bridge
        self.now_playing_fn = now_playing_fn or (lambda: {})
        self.log = log
        self.check_sec = max(10.0, float(check_sec or 30))
        self.revive = bool(revive)
        self.wakelock_fn = wakelock_fn
        self.usb_rescue_fn = usb_rescue_fn
        self._stop = threading.Event()
        self._t = None
        self._streak = 0          # 连续 poke 失败次数
        self._last_wake = 0.0
        self._last_loud = 0.0
        self.stats = {'checks': 0, 'poke_ok': 0, 'poke_fail': 0, 'revive': 0,
                      'repin': 0, 'threads': 0, 'usb': 0, 'service': 0,
                      'poke_ms': 0.0, 'last': '', 'last_at': 0.0}

    # ---------- 小工具 ----------
    def _note(self, msg):
        self.stats['last'] = msg
        self.stats['last_at'] = time.time()
        try:
            self.log('  [ termux:API ] ' + msg)
        except Exception:
            pass

    def _playing(self):
        try:
            return bool((self.now_playing_fn() or {}).get('playing'))
        except Exception:
            return False

    def _repin(self):
        br = self.bridge
        if br is not None and getattr(br, 'notify_enabled', False):
            try:
                return bool(br.update_notification(force=True))
            except Exception:
                return False
        return False

    # ---------- 生命周期 ----------
    def start(self):
        if self._t is not None:
            return self
        try:
            ok, how = start_api_service()
            if ok:
                self.stats['service'] += 1
                self._note('已拉起 Termux:API 常驻服务（%s）' % how)
        except Exception:
            pass
        self._t = threading.Thread(target=self._loop, name='api-keep',
                                   daemon=True)
        self._t.start()
        return self

    def stop(self):
        self._stop.set()
        self._t = None
        # 退出时把常驻服务收回去（它是一直喂着 API 的，不收回会一直占着后台）
        if _STATE.get('service_up'):
            try:
                stop_api_service()
            except Exception:
                pass
            _STATE['service_up'] = False
        return self

    def alive(self):
        try:
            return bool(self._t is not None and self._t.is_alive())
        except Exception:
            return False

    # ---------- 主循环 ----------
    def _loop(self):
        while not self._stop.is_set():
            self._stop.wait(self.check_sec)
            if self._stop.is_set():
                return
            try:
                self.tick()
            except Exception as exc:      # 看门狗自己绝不能死
                try:
                    self.log('  [ termux:API ] 体检出错：%r' % exc)
                except Exception:
                    pass

    def _wake_due(self):
        return (time.time() - self._last_wake) >= WAKE_REFRESH

    def _usb_due(self):
        if not self._playing():
            return False
        if _LAST['usb_n'] >= USB_RESCUE_MAX:
            return False
        return (time.time() - _LAST['usb_rescue']) >= USB_RESCUE_GAP

    def tick(self):
        """一次完整体检。返回 True = 这一轮 API 是健康的。"""
        st = self.stats
        st['checks'] += 1

        # 0) 音量键桥的线程还活着吗（线程静默死掉 = 通知不再刷新）
        br = self.bridge
        if br is not None:
            try:
                dead = br.ensure_threads()
            except Exception:
                dead = []
            if dead:
                st['threads'] += 1
                self._note('音量键桥线程掉了（%s），已重启' % '/'.join(dead))

        # 1) API 还响应吗
        ok, ms = poke_api()
        st['poke_ms'] = round(ms, 1)
        if ok:
            st['poke_ok'] += 1
            if self._streak:
                self._note('Termux:API 恢复正常（之前连续 %d 次无响应）'
                           % self._streak)
            self._streak = 0
        else:
            st['poke_fail'] += 1
            self._streak += 1
            if self.revive:
                self._revive_chain()
            return False

        # 2) 通知还在吗（只在开了通知按钮时管）
        if br is not None and getattr(br, 'notify_enabled', False):
            try:
                cur = br.verify_notification()      # True/False/None(判断不了)
            except Exception:
                cur = None
            if cur is False:
                st['repin'] += 1
                self._note('通知被系统清掉了 → 重发一次')
                self._repin()
            elif cur is None and self._blind_due(br):
                st['repin'] += 1
                self._repin()

        # 3) 独占被降级了吗（退回系统输出的那条链）
        if self.usb_rescue_fn is not None and self._usb_due():
            _LAST['usb_rescue'] = time.time()
            _LAST['usb_n'] += 1
            try:
                msg = self.usb_rescue_fn()
            except Exception:
                msg = None
            if msg:
                st['usb'] += 1
                self._note(msg)

        # 4) wake lock 续期（Android 会偷偷收回）
        if self.wakelock_fn is not None and self._wake_due():
            self._last_wake = time.time()
            try:
                self.wakelock_fn()
            except Exception:
                pass
        return True

    def _blind_due(self, br):
        """读不到通知列表时的兜底：最久 5 分钟盲补发一次（同 id 原地刷新）。"""
        try:
            return (time.time() - float(br.state.get('last_blind') or 0)) >= 300
        except Exception:
            return False

    def _revive_chain(self):
        """API 没响应了：逐级升级地拉起来（轻的先用，重的后用）。"""
        st = self.stats
        st['revive'] += 1
        n = self._streak
        steps = []
        try:
            from utils.volkeys import sweep_stale_clients
            if sweep_stale_clients():        # 只清非 Usb 的客户端
                steps.append('清残留客户端')
        except Exception:
            pass
        if self._repin():
            steps.append('重发通知')
        if n >= 2:
            ok, how = start_api_service()
            if ok:
                st['service'] += 1
                steps.append('起常驻服务(%s)' % how)
        if n >= 3:
            ok, how = wake_api_app()
            if ok:
                steps.append('唤醒 API 应用(%s)' % how)
        if n >= 4 and self.wakelock_fn is not None:
            try:
                self.wakelock_fn()
                steps.append('续 wake lock')
            except Exception:
                pass
        if steps:
            self._note('Termux:API 无响应（连续第 %d 次）→ %s'
                       % (n, ' + '.join(steps)))
        if n >= 5 and (time.time() - self._last_loud) >= 300:
            self._last_loud = time.time()
            self._note('API 拉起失败：输入 volkeys guide 查看需要授予的权限')

    # ---------- 展示 ----------
    def status_line(self):
        s = self.stats
        bits = ['体检 %d 次' % s['checks'],
                'API 正常 %d / 无响应 %d' % (s['poke_ok'], s['poke_fail'])]
        if s['poke_ms']:
            bits.append('最近一次 %.0fms' % s['poke_ms'])
        if s['repin']:
            bits.append('通知补发 %d 次' % s['repin'])
        if s['revive']:
            bits.append('拉起 %d 次' % s['revive'])
        if s['threads']:
            bits.append('线程重启 %d 次' % s['threads'])
        if s['usb']:
            bits.append('独占复位 %d 次' % s['usb'])
        bits.append('每 %ds 体检' % int(self.check_sec))
        if s['last']:
            bits.append('最近：%s' % s['last'])
        return '　'.join(bits)


# ==================== 引导（volkeys guide 用） ====================
# 顺序按"最有用 → 兜底"：先电池优化白名单，再应用信息，再自启动管理。
GUIDE_PAGES = [
    ('电池优化白名单：Termux → 允许后台运行',
     ['am', 'start', '-a',
      'android.settings.REQUEST_IGNORE_BATTERY_OPTIMIZATIONS',
      '-d', 'package:com.termux']),
    ('应用信息：Termux:API（通知 / 权限 / 后台）',
     ['am', 'start', '-a', 'android.settings.APPLICATION_DETAILS_SETTINGS',
      '-d', 'package:com.termux.api']),
    ('应用信息：Termux（通知 / 电池 / 后台）',
     ['am', 'start', '-a', 'android.settings.APPLICATION_DETAILS_SETTINGS',
      '-d', 'package:com.termux']),
    ('电池优化列表（上面那页打不开时用这个）',
     ['am', 'start', '-a',
      'android.settings.IGNORE_BATTERY_OPTIMIZATION_SETTINGS']),
    ('自启动管理（vivo / iQOO）',
     ['am', 'start', '-n', 'com.iqoo.secure/.ui.phoneoptimize.BgStartUpManager']),
    ('自启动管理（小米 / 通用后台管理）',
     ['am', 'start', '-n', 'com.miui.securitycenter/com.miui.permcenter.autostart.AutoStartManagementActivity']),
]


def open_page(cmd, timeout=15.0):
    rc, out = _run(cmd, timeout=timeout)
    txt = (out or '').lower()
    return rc == 0 and 'error' not in txt and 'exception' not in txt


def battery_whitelisted():
    """Termux 有没有被放进电池优化白名单。None = 判断不了。"""
    try:
        r = subprocess.run(['dumpsys', 'deviceidle', 'whitelist'],
                           capture_output=True, text=True, timeout=12)
        t = r.stdout or ''
        if not t.strip():
            return None
        return ('com.termux' in t)
    except Exception:
        return None


def guide_state():
    """引导页要先看一眼的几件事。返回 [(项目, 状态文本, 好不好)]。"""
    out = []
    bat = battery_whitelisted()
    out.append(('电池优化白名单',
                {True: '已在白名单', False: '不在白名单（会被清后台）',
                 None: '判断不了'}[bat], bool(bat)))
    svc = _STATE.get('service_up')
    if svc is None:                      # 还没起过 → 问系统要答案（判断不了给 None）
        svc = wake_service_up()
    out.append(('API 常驻服务',
                {True: '在跑', False: '没起（volkeys keep on 会拉起它）',
                 None: '判断不了'}[svc], bool(svc)))
    ok, _ms = poke_api()
    out.append(('Termux:API 响应', '正常' if ok else '无响应', ok))
    return out
