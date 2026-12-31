# -*- coding: utf-8 -*-
"""流程类指令：sleep（配合 && 链用）—— 不阻塞播放

sleep <秒>：只"暂停接收输入"，播放 / 自动切歌一点都不受影响。
  · 接受整数 / 小数 / 带 s 后缀（2、0.5、2s、300s），范围 0.1~300 秒
  · 写错就报错、不阻塞（并且算"这一条失败"，&& 后面的不执行）
  · 期间：播放照常（指令立刻返回，不在主循环里睡）；提示符不再冒出来；
    这期间敲的字一律丢弃、不排队补执行
  · 链里 sleep 之后的指令：到点由定时器塞回命令队列，按原顺序接着跑
  · Ctrl+C 可以掐断：掐断算失败，&& 后面的不执行（播放不受影响）

为什么要这么写：以前是在主线程里 time.sleep()，把播放主循环
（取命令 / 判定自然切歌）也一起按住了 —— 歌放完就僵在那儿等 sleep 结束。
现在改成"置 sleeping 标志 + 起定时线程"，dispatch 立刻返回，主循环照跑。
"""

import threading
import time

from core.registry import command

MAX_SEC = 300.0
MIN_SEC = 0.1

_ST = {'token': 0, 'old_sig': None, 'armed': False}


def parse_sec(text):
    """'2' / '2.5' / '2s' / '500ms' → 秒；看不懂返回 None。"""
    t = (text or '').strip().lower().replace(' ', '')
    if not t:
        return None
    mul = 1.0
    if t.endswith('ms'):
        t, mul = t[:-2], 0.001
    elif t.endswith('s'):
        t = t[:-1]
    try:
        v = float(t)
    except ValueError:
        return None
    if v != v or v in (float('inf'), float('-inf')):     # NaN / inf
        return None
    return v * mul


def busy():
    return bool(_ST.get('armed'))


# ---------------- Ctrl+C：只掐 sleep，不掐播放 ----------------
def _install_sigint():
    """sleep 期间接管 SIGINT（只在主线程能设）。"""
    try:
        import signal
        if threading.current_thread() is not threading.main_thread():
            return
        if _ST.get('old_sig') is None:
            _ST['old_sig'] = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, _on_sigint)
    except Exception:
        pass


def _restore_sigint():
    try:
        import signal
        old = _ST.get('old_sig')
        if old is not None and threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, old)
    except Exception:
        pass
    _ST['old_sig'] = None


def _on_sigint(signum, frame):
    if not _ST.get('armed'):
        return
    cancel()


def cancel(reason='  [ 提示 ] sleep 被 Ctrl+C 掐断（后面 && 的指令不执行）'):
    """掐断 sleep：清标志、恢复提示符、恢复信号处理；后续指令不会排队。"""
    _ST['token'] += 1
    _ST['armed'] = False
    try:
        from core import engine
        engine._PROMPT_STATE['sleeping'] = False
        engine._discard_pending_input('sleep 被中断')
        engine._mark_fail()
    except Exception:
        pass
    _restore_sigint()
    if reason:
        print(reason)


def arm(sec, then_text=''):
    """起一个定时器：到点解除输入封锁，并把 then_text（链里剩下的）排回命令队列。

    立刻返回 —— 绝不在调用线程里睡，播放主循环该干嘛干嘛。
    """
    from core import engine
    _ST['token'] += 1
    token = _ST['token']
    _ST['armed'] = True
    st = engine._PROMPT_STATE
    st['sleeping'] = True
    try:
        engine._erase_prompt()
    except Exception:
        pass
    _install_sigint()

    def _fire():
        time.sleep(sec)
        if _ST['token'] != token:          # 被 Ctrl+C 或新的 sleep 取代了
            return
        _ST['armed'] = False
        st['sleeping'] = False
        _restore_sigint()
        try:
            engine._discard_pending_input('sleep 结束')
        except Exception:
            pass
        if then_text:
            try:
                engine._cmd_queue.put(then_text)   # 到点再把后续指令交回去
            except Exception as pass_:
                pass
    threading.Thread(target=_fire, name='sleep-timer', daemon=True).start()
    return sec


@command('sleep', 'sleep <秒>      : 暂停接收输入这么久（链里用：next && sleep 2 && status；不挡播放）',
         aliases=(), group='basic')
def cmd_sleep(ctx, args):
    from core import engine
    raw = ' '.join([str(a) for a in args]).strip()
    sec = parse_sec(raw)
    if sec is None:
        print('  [ 提示 ] sleep 要一个时间：sleep 2 / sleep 0.5 / sleep 2s（0.1~300 秒）')
        engine._mark_fail()
        return None
    if sec < MIN_SEC or sec > MAX_SEC:
        print('  [ 警告 ] sleep 时间要在 %.1f~%d 秒之间（你写的是 %s 秒）'
              % (MIN_SEC, int(MAX_SEC), raw))
        engine._mark_fail()
        return None
    arm(sec)
    print('  [ 等待 ] 等 %.1f 秒（播放照常；这段时间的输入会被丢掉，Ctrl+C 可掐断）' % sec)
    return None
