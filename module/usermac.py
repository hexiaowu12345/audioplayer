# -*- coding: utf-8 -*-
"""user 分类：用户自定义简化指令（把常敲的一长串起个短名）

    touch "<原指令>" to <简化名>     例：touch "next && sleep 2 && status" to nx
    remove <简化名>                  （也兼容 touch remove "<简化名>"）
    ls / list                        看当前有哪些简化名
    clear                            清空（要确认）

规矩
  · 别名只存在 user_data/user_aliases.json（user_data 已在 .gitignore 里）
  · 顶层输入先查内置指令、再查这里的别名；别名展开后可以带参数、可以含 && 和 sleep
  · 展开深度最多 5 层（防自己指自己转圈）
  · 不能占用：内置指令名、分类名（含中文名/别名）、保留词（quit / cd / sleep / help / .. 等）
  · 别名不进主 help 列表（help user 里说明用法，不逐条列）
"""

import json
import os

from core.registry import (command, COMMANDS, NAMESPACES, namespace_name)

MAX_DEPTH = 5
RESERVED = {'quit', 'q', 'cd', 'sleep', 'help', '&&', '..', '.', 'exit',
            'pwd', 'user', 'debug'}

_DEPTH = {'n': 0}


def _path():
    try:
        from utils import paths
        os.makedirs(paths.USER_DIR, exist_ok=True)
        return paths.user('user_aliases.json')
    except Exception:
        import tempfile
        return os.path.join(tempfile.gettempdir(), 'user_aliases.json')


def load_aliases():
    try:
        with open(_path(), 'r', encoding='utf-8') as f:
            d = json.load(f)
        if isinstance(d, dict):
            return {str(k): str(v) for k, v in d.items()}
    except Exception:
        pass
    return {}


def save_aliases(d):
    try:
        p = _path()
        with open(p, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
        return True
    except Exception as exc:
        print('  [ 错误 ] 保存失败：%r' % exc)
        return False


def _bad_name(name):
    """这个名字能不能当简化名？能就返回 None，否则返回原因。"""
    if not name:
        return '名字不能是空的'
    if any(c.isspace() for c in name):
        return '名字里不能有空格（用引号包起来的原指令可以）'
    if '&&' in name or name in RESERVED:
        return '「%s」是保留词，不能当简化名' % name
    if name in COMMANDS:
        return '「%s」不能将内置指令作为指令名哦，换个名字' % name
    if name in NAMESPACES or _is_ns_alias(name):
        return '「%s」是分类名，不能当简化名' % name
    return None


def _is_ns_alias(word):
    for ns, (cn, al) in NAMESPACES.items():
        if word == ns or word == cn or word in list(al):
            return True
    return False


def expand_alias(name, args):
    """顶层输入的 name 是不是用户别名？是就返回展开后的一整行，否则 None。"""
    d = load_aliases()
    if name not in d:
        return None
    text = d[name] or ''
    if args:
        text = (text + ' ' + ' '.join(str(a) for a in args)).strip()
    return text


def depth():
    return _DEPTH['n']


def push_depth():
    _DEPTH['n'] += 1


def pop_depth():
    _DEPTH['n'] = max(0, _DEPTH['n'] - 1)


def _confirm(prompt_text):
    try:
        from module.system import _confirm as _c
        return _c(prompt_text)
    except Exception:
        try:
            from core.engine import _read_answer
            return (_read_answer(prompt_text) or '').strip() == ''
        except Exception:
            return False


@command('touch',
         'touch "<原指令>" to <简化名> : 把一串指令存成短名字（例：touch "next && sleep 2" to nx）',
         aliases=(), group='user')
def cmd_touch(ctx, args):
    if not args:
        print('  用法：touch "<原指令>" to <简化名>')
        print('  例：  touch "next && sleep 2 && status" to nx')
        print('  看现有：ls        删掉：remove <简化名>')
        return None

    # 兼容 touch remove "<简化名>"
    if args[0].lower() in ('remove', 'del', 'rm') and len(args) > 1:
        return cmd_remove(ctx, args[1:])

    low = [a.lower() for a in args]
    idx = low.index('to') if 'to' in low else -1
    if idx <= 0 or idx >= len(args) - 1:
        print('  [ 提示 ] 写法：touch "<原指令>" to <简化名>')
        return None
    text = ' '.join(args[:idx]).strip()
    name = args[idx + 1].strip()
    if not text:
        print('  [ 提示 ] 原指令是空的')
        return None
    why = _bad_name(name)
    if why:
        print('  [ 失败 ] ' + why)
        return None
    d = load_aliases()
    old = d.get(name)
    d[name] = text
    if not save_aliases(d):
        return None
    if old and old != text:
        print('[ 成功 ] 已更新简化名：%s → %s' % (name, text))
    else:
        print('[ 成功 ] 已记住：%s → %s' % (name, text))
    print('  想要用的时候可以 %s（可再跟参数；最多展开 %d 层）' % (name, MAX_DEPTH))
    return None


@command('remove',
         'remove <简化名>  : 删掉简化名（也可以 touch remove "<名字>"）',
         aliases=(), group='user')
def cmd_remove(ctx, args):
    name = (args[0].strip() if args else '')
    if not name:
        print('  用法：remove <简化名>')
        return None
    d = load_aliases()
    if name not in d:
        print('  [ 提示 ] 没有这个简化名：%s' % name)
        print('  现有：%s' % (', '.join(sorted(d)) or '（空）'))
        return None
    d.pop(name, None)
    if save_aliases(d):
        print('[ 提示 ] 已删除简化名：%s' % name)
    return None


@command('ulist',
         'ls / list        : 查看已有简化名（本条在 user 分类里叫 ls 或 list）',
         aliases=(), group='user')
def cmd_user_ls(ctx, args):
    d = load_aliases()
    print()
    if not d:
        print('  （还没有自定义简化名）')
        print('  加一个：touch "<原指令>" to <简化名>')
        print()
        return None
    print('=' * 55)
    print('[ 简化名 ] 自定义简化名（%d 个）' % len(d))
    print('=' * 55)
    for name in sorted(d):
        print('  %-12s → %s' % (name, d[name]))
    print('-' * 55)
    print('  删除：remove <名字>      清空：clear')
    print('=' * 55)
    print()
    return None


@command('clear',
         'clear            : 清空所有简化名（要确认，回车=确认）',
         aliases=(), group='user')
def cmd_user_clear(ctx, args):
    d = load_aliases()
    if not d:
        print('  （无简化名）')
        return None
    print('  是否清空 %d 个简化名：%s' % (len(d), ', '.join(sorted(d))))
    if not _confirm('  回车=确认清空，其它=不删: '):
        print('  已取消')
        return None
    save_aliases({})
    print('[ 成功 ] 已清空')
    return None
