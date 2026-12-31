COMMANDS = {}        # 命令名 -> (帮助文本, 处理函数)
COMMAND_GROUP = {}   # 命令名(含别名) -> 所属子集
PRIMARY_COMMANDS = set()   # 主命令名（不含别名），纠错提示优先用

# 子集定义：名称 -> (中文名, 别名)
NAMESPACES = {
    'play':  ('播放控制', ('播放',)),
    'pl':    ('自定义歌单', ('歌单',)),
    'audio': ('音频输出', ('音质',)),
    'set':   ('设置', ('设置项',)),
    'sys':   ('系统', ('系统项',)),
    'user':  ('自定义指令', ('简化',)),
    'debug': ('调试', ()),
}

# 隐藏分类：help 里看不到，也不进纠错建议；只能 cd 进去（还要过解锁门）
HIDDEN_NAMESPACES = {'debug'}
# 上锁分类：光 cd 不进去，必须走解锁流程（见 utils/debugmode.py）
LOCKED_NAMESPACES = {'debug'}


def is_hidden(ns):
    return ns in HIDDEN_NAMESPACES


def is_locked(ns):
    return ns in LOCKED_NAMESPACES


def register_command(name, help_text, handler, aliases=(), group='basic'):
    entry = (help_text, handler)
    COMMANDS[name] = entry
    COMMAND_GROUP[name] = group
    PRIMARY_COMMANDS.add(name)
    for alias in aliases:
        COMMANDS[alias] = entry
        COMMAND_GROUP[alias] = group


def command(name, help_text, aliases=(), group='basic'):
    """装饰器：一键注册新指令。

    group: basic = 表层命令；其余为子集名（play / pl / set / sys）
    """
    def decorator(func):
        register_command(name, help_text, func, aliases, group)
        return func
    return decorator


# 分类层级：子分类 -> 父分类。留空 = 顶层分类。
# 现在是平铺的（play/pl/audio/set/sys 都在顶层），但导航本身就按路径走，
# 以后想让某个分类带子分类，只要在这里加一行，cd 语法自动生效。
NAMESPACE_PARENT = {}


def namespace_parent(ns):
    """父分类名；顶层分类返回 None。"""
    return NAMESPACE_PARENT.get(ns)


def namespace_children(parent=None):
    """某个分类下的子分类（parent=None 表示顶层），保持 NAMESPACES 里的声明顺序。"""
    return [ns for ns in NAMESPACES if NAMESPACE_PARENT.get(ns) == parent]


def namespace_path(ns):
    """从顶层到该分类的完整路径，例如 ['audio'] 或 ['audio', 'usb']。"""
    out = []
    seen = set()
    cur = ns
    while cur and cur in NAMESPACES and cur not in seen:
        seen.add(cur)
        out.append(cur)
        cur = NAMESPACE_PARENT.get(cur)
    out.reverse()
    return out


def resolve_child(parent, word):
    """在 parent 分类下找名叫 word 的子分类（支持中文名/别名）；找不到返回 None。"""
    word = (word or '').strip().lower()
    if not word:
        return None
    for ns in namespace_children(parent):
        if ns.lower() == word:
            return ns
        cn, aliases = NAMESPACES[ns]
        names = [str(cn)] + [str(a) for a in aliases]
        if word in [a.lower() for a in names]:
            return ns
    return None


def resolve_namespace(word):
    """把 'play' / '播放' 这类词解析成子集名；不是子集返回 None。"""
    word = (word or '').lower()
    if word in NAMESPACES:
        return word
    for ns, (cn, aliases) in NAMESPACES.items():
        names = [cn] + list(aliases)
        if word in [a.lower() for a in names]:
            return ns
    return None


def namespace_name(ns):
    """子集的中文显示名。"""
    if ns in NAMESPACES:
        return NAMESPACES[ns][0]
    return ns or ''


def group_commands(ns):
    """返回某个子集下的 (命令名, 帮助文本) 列表（不含别名重复项）。"""
    seen = set()
    out = []
    for name, entry in COMMANDS.items():
        if COMMAND_GROUP.get(name) != ns:
            continue
        if id(entry) in seen:
            continue
        seen.add(id(entry))
        out.append((name, entry[0]))
    return out


def basic_commands():
    return group_commands('basic')
