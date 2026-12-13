"""日志熔断（write breaker）—— 同一内容在窗口内重复就不再写盘。

背景：一晚上写出 3.75GB errors.log。我们的钩子本身没错，但"同一个错在循环里
每毫秒发生一次"这种情况必须有闸门，否则日志能把手机写满。

设计原则（重要报错不能被吞）
  1) 【第一次一定写】：任何新内容（key 没见过）无条件放行
  2) 【内容变了也一定写】：key = 通道 + 位置 + 异常类型 + 消息前 80 字，
     消息一变就是新 key，不会被前一条的熔断牵连
  3) 【前 burst 次都写】：窗口内允许连写 N 次（默认 3），N 次之后才熔断
  4) 【熔断期结束补一行汇总】：把"最近 X 秒内重复了多少次"写进日志，
     信息不丢，只是压缩成一行
  5) 【可关可调】：log breaker 0 关掉；log breaker 30 把窗口改成 30 秒

每个通道各有一份熔断器（errors / events / engine），互不影响。
"""

import threading
import time

# 用 RLock：all_stats() 会在持锁时再调 Breaker.stats()（它也加锁），
# 用普通 Lock 会自锁（实测就是这里把 sys-log breaker 卡死的）。
_LOCK = threading.RLock()
_BREAKERS = {}


def _settings():
    try:
        from utils.storage import load_settings
        return load_settings()
    except Exception:
        return {}


def default_window():
    """窗口秒数。settings.log_breaker_window；0 = 关闭熔断。"""
    try:
        v = _settings().get('log_breaker_window')
        if v is None:
            return 60.0
        return max(0.0, min(3600.0, float(v)))
    except Exception:
        return 60.0


def default_burst():
    try:
        v = _settings().get('log_breaker_burst')
        if v is None:
            return 3
        return max(1, min(1000, int(v)))
    except Exception:
        return 3


class Breaker(object):
    def __init__(self, name, window=None, burst=None):
        self.name = name
        # 记一下哪些参数是"通道自己定的"：refresh() 不去覆盖它们
        self._fixed = {'window': window is not None, 'burst': burst is not None}
        self.window = default_window() if window is None else float(window)
        self.burst = default_burst() if burst is None else int(burst)
        # key -> [first_ts, 本窗口计数, muted_until, 本窗口压掉的条数, 累计次数]
        self._st = {}
        self.suppressed = 0      # 一共压掉了多少条
        self.muted_groups = 0    # 熔断了几次

    def refresh(self):
        """刷新策略（用户可能刚改了 log breaker）。

        通道自己定过的参数（比如 events 固定 30 秒 / 20 次）不覆盖。
        """
        if not self._fixed['window']:
            self.window = default_window()
        if not self._fixed['burst']:
            self.burst = default_burst()

    def check(self, key):
        """返回 (是否写, 附加说明)。说明非空时应当写进日志（首次熔断/恢复汇总）。

        每条 key 都维护一个【累计计数】：熔断期间不写盘，但次数照记，
        熔断结束/下次放行时把"本窗口 N 次 + 累计 M 次"写进一行 ——
        几 GB 的刷屏就此压缩成"×3750000"这样一个整数，信息一点没丢。
        """
        if self.window <= 0:
            return True, ''
        now = time.time()
        with _LOCK:
            st = self._st.get(key)
            if st is None:
                self._st[key] = [now, 1, 0.0, 0, 1]
                return True, ''
            first, count, muted_until, muted, total = st
            st[4] = total + 1                      # 累计次数：无论写不写都加
            if muted_until and now < muted_until:
                st[3] = muted + 1
                self.suppressed += 1
                return False, ''
            if muted_until and now >= muted_until:
                # 冷却结束：写一行汇总（带本窗口次数 + 累计次数），然后重新开始计数
                note = ('（同类内容本窗口 %d 次、累计 %d 次，已省略；下一次汇总在 %d 秒后）'
                        % (st[3], st[4], int(self.window)))
                self._st[key] = [now, 1, 0.0, 0, st[4]]
                return True, note
            if now - first <= self.window:
                st[1] = count + 1
                if st[1] > self.burst:
                    st[2] = now + self.window
                    self.muted_groups += 1
                    self.suppressed += 1
                    return True, ('（同类内容 %.0f 秒内已出现 %d 次，接下来 %d 秒内不再写）'
                                  % (self.window, st[1], int(self.window)))
            else:
                self._st[key] = [now, 1, 0.0, 0, st[4]]
            return True, ''

    def stats(self):
        with _LOCK:
            return {'name': self.name, 'window': self.window, 'burst': self.burst,
                    'keys': len(self._st), 'suppressed': self.suppressed,
                    'muted_groups': self.muted_groups}

    def top(self, n=3):
        """累计次数最多的几条，给面板看"到底谁在刷日志"。"""
        with _LOCK:
            rows = [(_k, _v[4], _v[3]) for _k, _v in self._st.items()]
        rows.sort(key=lambda x: -x[1])
        out = []
        for k, total, muted in rows[:n]:
            try:
                desc = ' | '.join(str(x) for x in k if x)
            except Exception:
                desc = str(k)
            out.append((desc[:60], total, muted))
        return out

    def drain(self):
        """把"还没写出来的计数"整理成一行行汇总（进程退出时调用）。"""
        lines = []
        with _LOCK:
            for k, st in self._st.items():
                total, muted = st[4], st[3]
                if muted <= 0 and total <= self.burst:
                    continue
                try:
                    desc = ' | '.join(str(x) for x in k if x)
                except Exception:
                    desc = str(k)
                lines.append('（进程退出汇总）%s → 累计 %d 次（本窗口省略 %d 条）'
                             % (desc[:80], total, muted))
                st[3] = 0
        return lines


def get(name, window=None, burst=None):
    with _LOCK:
        b = _BREAKERS.get(name)
        if b is None:
            b = Breaker(name, window, burst)
            _BREAKERS[name] = b
            return b
        # 已经建过了（可能只是面板提前建的）：这次带了"通道专属参数"就补上
        if window is not None and not b._fixed['window']:
            b.window = float(window)
            b._fixed['window'] = True
        if burst is not None and not b._fixed['burst']:
            b.burst = int(burst)
            b._fixed['burst'] = True
        return b


def all_stats():
    with _LOCK:
        return [b.stats() for b in _BREAKERS.values()]


def set_policy(window=None, burst=None):
    """写进 settings：log breaker N 用这个。"""
    try:
        from utils.storage import save_settings
        patch = {}
        if window is not None:
            patch['log_breaker_window'] = max(0.0, min(3600.0, float(window)))
        if burst is not None:
            patch['log_breaker_burst'] = max(1, min(1000, int(burst)))
        if patch:
            save_settings(patch)
        for b in _BREAKERS.values():
            b.refresh()
        return patch
    except Exception:
        return {}
