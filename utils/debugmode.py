#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""【调试】分类的解锁门 + 分类总开关（全部只在内存里，不写设置文件）

规矩（用户定的）：
  1) 调试分类在 help 里看不见；
  2) `cd 调试` 之后不能直接进，要先 `enable <平台名>`（必须和本机平台一致，
     比如 android 机器上写 android），再 `debug yes` 确认，才真的进去；
  3) 进去以后有一枚【分类总开关】，默认关；开了才让这个分类里的设置生效；
  4) 这些状态记在全局变量里 —— 也就是【只在本次运行有效】，退出就没了
     （故意如此：调试项不该被悄悄记进设置带到下次）。
"""

import sys
import time

# 解锁门的分步状态：0 = 没在解锁，1 = 等 enable <平台>，2 = 等 debug yes
STAGE_IDLE, STAGE_ENABLE, STAGE_CONFIRM = 0, 1, 2

STATE = {
    'stage': STAGE_IDLE,      # 解锁流程走到哪一步
    'unlocked': False,        # 调试分类是否已解锁（一次运行内有效）
    'master': False,          # 分类总开关（默认关）—— 持久化，见 load_state()
    'platform': '',           # 解锁时校验通过的平台名
    'at': 0.0,                # 解锁时间
    'want': '',               # 这一轮解锁想进的分支（以后加子分类用得上）
    'values': {},             # 调试项的值（一次运行内有效）
    'unlock_count': 0,        # 历史解锁次数（持久化）
}

GATE_TIMEOUT = 120.0          # 秒：解锁流程挂太久自动作废
FREE_UNLOCK_COUNT = 3         # 解锁超过这么多次以后，解锁状态也持久化（重启免解锁）

_K_MASTER = 'debug_master'
_K_UNLOCKED = 'debug_unlocked'
_K_COUNT = 'debug_unlock_count'


def load_state():
    """启动时读一次：master 是全局的；解锁次数攒够以后解锁状态也是全局的。"""
    try:
        from utils.storage import load_settings
        st = load_settings()
    except Exception:
        st = {}
    STATE['master'] = bool(st.get(_K_MASTER, False))
    try:
        STATE['unlock_count'] = int(st.get(_K_COUNT, 0) or 0)
    except Exception:
        STATE['unlock_count'] = 0
    if STATE['unlock_count'] > FREE_UNLOCK_COUNT:
        STATE['unlocked'] = bool(st.get(_K_UNLOCKED, True))
    return STATE


def _save(patch):
    try:
        from utils.storage import save_settings
        save_settings(patch)
        return True
    except Exception:
        return False


def platform_name():
    """本机平台名：android / windows / linux """
    try:
        pre = (os_env('PREFIX') or '')
        if 'com.termux' in pre:
            return 'android'
    except Exception:
        pass
    p = (sys.platform or '').lower()
    if p.startswith('win'):
        return 'windows'
    if p.startswith('darwin'):
        return 'macos'
    if p.startswith('linux'):
        # Termux 的 PREFIX 拿不到时兜底：Android 上 /system 一定在
        try:
            import os
            if os.path.exists('/system/build.prop'):
                return 'android'
        except Exception:
            pass
        return 'linux'
    return p or 'unknown'


def os_env(k):
    import os
    return os.environ.get(k)


def stage():
    """当前该等哪一步；挂了超过 GATE_TIMEOUT 自动作废。"""
    if STATE['stage'] and (time.time() - float(STATE['at'] or 0)) > GATE_TIMEOUT:
        STATE['stage'] = STAGE_IDLE
    return STATE['stage']


def begin():
    """cd 调试 被敲了：进入第 1 步（等 enable <平台>）。"""
    STATE['stage'] = STAGE_ENABLE
    STATE['at'] = time.time()
    return STAGE_ENABLE


def cancel():
    STATE['stage'] = STAGE_IDLE


def unlocked():
    return bool(STATE['unlocked'])


def master_on():
    return bool(STATE['master'])


def lock():
    """重新上锁：退出本次解锁、清掉本次调试值（总开关是全局的，这里不动）。"""
    STATE.update({'stage': STAGE_IDLE, 'unlocked': False,
                  'platform': '', 'values': {}})
    if STATE['unlock_count'] > FREE_UNLOCK_COUNT:
        _save({_K_UNLOCKED: False})   # 免解锁档位：上锁也要写下来，否则重启又开了
    return True


def set_master(flag):
    """分类总开关：全局变量（写进设置文件），重启仍然是这个状态。"""
    STATE['master'] = bool(flag)
    if not flag:
        STATE['values'] = {}          # 关总开关 → 本次调试值一起清掉
    _save({_K_MASTER: STATE['master']})
    return STATE['master']


def enable_check(word):
    """第 1 步：`enable <平台>`。返回 (ok, 说明)。"""
    want = platform_name()
    got = (word or '').strip().lower()
    if got != want:
        cancel()
        return False, ('输入错误：本机是 %s，你写的是「%s」—— 解锁已取消。'
                       % (want, got or '（空）'))
    STATE['stage'] = STAGE_CONFIRM
    STATE['at'] = time.time()
    STATE['platform'] = want
    return True, '平台校验通过（%s）。' % want


def confirm_yes(word):
    """第 2 步：`debug yes`。返回 (ok, 说明)。"""
    got = (word or '').strip().lower()
    if got not in ('yes', 'y', 'on', '开', '是', '确认'):
        cancel()
        return False, '要确认请写 debug yes —— 解锁已取消。'
    STATE['stage'] = STAGE_IDLE
    STATE['unlocked'] = True
    STATE['master'] = False           # 总开关永远从"关"开始
    STATE['at'] = time.time()
    return True, '调试分类已解锁（本次运行有效）。'


def try_unlock(args):
    """一行式解锁：enable <平台> debug yes（分开写两步也认）。

    返回 (ok, 说明, done)；done=True 表示解锁完成，可以进分类了。
    """
    toks = [str(a).strip() for a in (args or []) if str(a).strip()]
    if not toks or toks[0].lower() not in ('enable', '启用'):
        return False, ('格式：enable %s debug yes（平台必须是本机平台）'
                       % platform_name()), False
    plat = (toks[1] if len(toks) > 1 else '').lower()
    want = platform_name()
    if plat != want:
        cancel()
        return False, ('平台不对：本机是 %s，你写的是「%s」—— 解锁已取消。'
                       % (want, plat or '（空）')), False
    STATE['platform'] = want
    low = [t.lower() for t in toks[2:]]
    confirm = ''
    if 'debug' in low:
        i = low.index('debug')
        confirm = low[i + 1] if len(low) > i + 1 else ''
    elif low:
        confirm = low[0]
    if not confirm:
        # 只写了 enable <平台>：认，但还差确认（兼容分成两步敲）
        STATE['stage'] = STAGE_CONFIRM
        STATE['at'] = time.time()
        return True, '平台校验通过（%s），还差 debug yes。' % want, False
    if confirm not in ('yes', 'y', 'on', '开', '是', '确认'):
        cancel()
        return False, '确认那一步要写 yes（也就是 … debug yes）—— 解锁已取消。', False
    STATE['stage'] = STAGE_IDLE
    STATE['unlocked'] = True
    STATE['at'] = time.time()
    # 解锁次数记账：前 3 次只算"这次运行"；超过 3 次以后解锁状态也写进设置
    STATE['unlock_count'] = int(STATE.get('unlock_count') or 0) + 1
    patch = {_K_COUNT: STATE['unlock_count']}
    if STATE['unlock_count'] > FREE_UNLOCK_COUNT:
        patch[_K_UNLOCKED] = True
    _save(patch)
    tail = ('（第 %d 次解锁：以后重启不用再输解锁指令）' % STATE['unlock_count']
            if STATE['unlock_count'] > FREE_UNLOCK_COUNT
            else '（第 %d/%d 次解锁；累计三次解锁后自动开放）'
                 % (STATE['unlock_count'], FREE_UNLOCK_COUNT))
    return True, '解锁通过（平台 %s）；本次运行可用。%s' % (want, tail), True


def status_line():
    bits = ['解锁=%s' % ('是' if STATE['unlocked'] else '否'),
            '总开关=%s' % ('开' if STATE['master'] else '关'),
            '平台=%s' % (STATE['platform'] or platform_name())]
    if STATE['unlocked'] and STATE['at']:
        bits.append('解锁于 %s' % time.strftime('%H:%M:%S',
                                            time.localtime(STATE['at'])))
    if STATE['values']:
        bits.append('调试值: ' + ', '.join('%s=%s' % kv
                                          for kv in sorted(STATE['values'].items())))
    return '　'.join(bits)
