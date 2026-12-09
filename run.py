import sys
import os
from core.engine import start_playback

def main():
    try:
        from utils.storage import ensure_progress_file
        ensure_progress_file()
    except Exception:
        pass
    # 未捕获异常落盘（只加旁路，不改播放行为）
    try:
        from utils import diag
        diag.install_hooks()
        diag.event('boot', '启动播放器')
    except Exception:
        pass
    if len(sys.argv) > 1:
        target_folders = sys.argv[1:]
    else:
        # 根据操作系统自动选择默认路径
        if sys.platform.startswith('win'):
            target_folders = [
                r"C:\music",
                # 以后要加新路径就往这里加
            ]
        elif ('com.termux' in os.environ.get('PREFIX', '')
              or sys.platform.startswith('android')):
            # Termux / Android
            target_folders = [
                "/sdcard/下载",
                "/sdcard/qqmusic",
                "/sdcard/我的文件",
                "/sdcard/Music"
            ]
        else:
            # 桌面 Linux（macOS 也能跑，目录不存在会自动跳过）
            home = os.path.expanduser('~')
            target_folders = [
                os.path.join(home, 'Music'),
                os.path.join(home, '音乐'),
                os.path.join(home, 'Downloads'),
            ]

    # C 产物：项目 bin/<ABI>/ 里如果有，就同步一份能执行的家目录副本
    # （/sdcard 是 noexec，项目里那份只能当"仓库"）
    try:
        from utils import usbdac
        _d, _missing = usbdac.ensure_bin()
        if _missing:
            diag_note = '未找到 C 产物: %s' % '、'.join(_missing)
            try:
                from utils import diag as _dg
                _dg.event('bin', diag_note)
            except Exception:
                pass
    except Exception:
        pass

    # 确保所有功能模块已加载并注册命令
    import module

    start_playback(target_folders)

if __name__ == "__main__":
    main()