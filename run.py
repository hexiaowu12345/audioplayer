import sys
import os
import time
from core.engine import start_playback

def main():
    print("欢迎使用本播放器，项目正在启动....\n")
    time.sleep(0.8)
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
        #这里是Windows系统的选择路径，要改就在下面改就可以了
        if sys.platform.startswith('win'):
            target_folders = [
                r"C:\music",
                
                
                
                # 以后要加新路径就往这里加
            ]
        elif ('com.termux' in os.environ.get('PREFIX', '')
              or sys.platform.startswith('android')):
            # Termux / Android
            #android设备在这里改
            target_folders = [
                "/sdcard/下载",
                "/sdcard/qqmusic",
                "/sdcard/我的文件",
                "/sdcard/Music",
                "/sdcard"
            ]
        else:
            # 桌面 Linux
            #其他平台可以在这里改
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

    try:
        start_playback(target_folders)
    finally:
        # 正常/异常退出都要拆掉提示符系统，否则在 REPL 里跑过一次之后，
        # >>> 后面会一直冒 ♬ >、输入也会被 stdin 读线程抢走
        try:
            from core.engine import uninstall_ui
            uninstall_ui()
        except Exception:
            pass
        # 卸掉异常钩子：不然在 REPL 里跑过一次之后，REPL 的错也会写进项目 errors.log
        # （一晚上 3.75GB 就是这么来的）
        try:
            from utils import diag
            diag.flush_breakers()      # 把熔断里压着的计数落成"累计 N 次"一行
            diag.uninstall_hooks()
        except Exception:
            pass

if __name__ == "__main__":
    main()