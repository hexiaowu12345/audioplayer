#!/data/data/com.termux/files/usr/bin/bash
# 编译 USB 独占输出组件（源码在 /sdcard 上不能直接执行，必须编译到可执行的位置）
#
# 产物直接落在项目里：audioplayer/bin/<ABI>/   （ABI = arm64-v8a / armeabi-v7a / x86_64 / x86）
# 这样整个项目自包含：备份、换手机、发给别人，只要打包 audioplayer 这一个文件夹。
#
# 用法：
#   bash tools/build.sh                  # 编到 bin/<当前ABI>/
#   bash tools/build.sh armeabi-v7a      # 手动指定目录名（在 64 位机上也能建 32 位的目录）
#   STRICT_STATIC=1 bash tools/build.sh  # 静态链接失败就当错误退出（默认自动回落动态）
#   BUNDLE_LIBUSB=1 bash tools/build.sh  # 才把 libusb-1.0.so 复制进 bin/<ABI>/lib
#                                        （默认不复制：装过 libusb 的话系统那份就是完整的，
#                                         直接用系统的，不再多存一份）
#
# 关于静态链接（重要）：
#   Termux 的 clang 没有静态 C 运行库（$PREFIX/lib 里只有 crtbegin_dynamic.o，
#   没有 libc.a / crtbegin_static.o），libusb 包也只给 libusb-1.0.so，没有 .a。
#   所以在 Termux 里 -static 一定失败。这里仍然先试一次（换到有静态库的环境能自动享受），
#   失败就回落成动态，并把"用户需不需要装东西"打印清楚。
set -e

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"      # tools/
ROOT_DIR="$(cd "$SRC_DIR/.." && pwd)"         # audioplayer/
SRC="$SRC_DIR"                                # 兼容下面原有的引用

detect_abi() {
    case "$(uname -m)" in
        aarch64|arm64)           echo arm64-v8a ;;
        armv7l|armv8l|armv7|arm) echo armeabi-v7a ;;
        x86_64|amd64)            echo x86_64 ;;
        i686|i386|x86)           echo x86 ;;
        *)                       uname -m ;;
    esac
}

ABI="${1:-$(detect_abi)}"

# ---- 架构自检：别在 64 位机器上把 64 位产物塞进 armeabi-v7a/ ----
# 本脚本里的 gcc 没有 -m32/-march，产物架构就是本机架构；
# 所以 "bash build.sh armeabi-v7a" 在 64 位机上只会得到 64 位二进制（塞进 v7a 目录是错的）。
# 32 位产物请在 32 位设备上跑 `bash tools/build.sh`（会自动识别成 armeabi-v7a）。
HOST_M="$(uname -m)"
case "$ABI:$HOST_M" in
    armeabi-v7a:aarch64|armeabi-v7a:arm64|x86:aarch64|x86_64:aarch64)
        if [ "${FORCE_ABI:-0}" != "1" ]; then
            echo "!! 架构警告：本机是 $HOST_M，却要生成 $ABI 目录的产物。"
            echo "   Termux 的 gcc 不会自动 -m32，出来的是 64 位二进制 -> 32 位机器加载失败。"
            echo "   32 位产物请在 32 位设备上跑：bash tools/build.sh（自动就是 armeabi-v7a）"
            echo "   确认你用的是能出 32 位产物的交叉工具链，再 FORCE_ABI=1 重跑。"
            exit 1
        fi
        ;;
esac

# 编完再核一遍 ELF 位宽：32 位 = 1，64 位 = 2（上面没拦住时的第二道闸）
check_elf() {
    _f="$1"
    case "$ABI" in
        armeabi-v7a|x86) _want=1 ;;
        *)               _want=2 ;;
    esac
    _got="$(od -An -tu1 -j4 -N1 "$_f" 2>/dev/null | tr -d ' ') "
    _got="$(echo $_got)"
    if [ -n "$_got" ] && [ "$_got" != "$_want" ]; then
        echo "!! $_f 的 ELF 位宽($_got) 与 $ABI 期望($_want) 不符 —— 产物可能放错目录" >&2
        exit 1
    fi
}
OUT="$ROOT_DIR/bin/$ABI"
mkdir -p "$OUT"
echo "== 架构: $ABI"
echo "== 产物: $OUT"

LIBUSB="$(pkg-config --cflags --libs libusb-1.0 2>/dev/null || echo '-lusb-1.0')"

# ---------- 先试静态，失败自动回落 ----------
STATIC_OK=0
if gcc -O2 -static -o "$OUT/.probe_static" "$SRC/usbsink.c" -lm -lpthread 2>/dev/null; then
    STATIC_OK=1
    echo "== 静态链接: 可用"
else
    if [ "${STRICT_STATIC:-0}" = "1" ]; then
        rm -f "$OUT/.probe_static"
        echo "!! 静态链接不可用（STRICT_STATIC=1，直接退出）" >&2
        exit 1
    fi
    echo "== 静态链接: 不可用（Termux 无静态 libc、libusb 也只有 .so），改用动态链接"
fi
rm -f "$OUT/.probe_static"
if [ "$STATIC_OK" = "1" ]; then LDFLAGS_EXTRA="-static"; else LDFLAGS_EXTRA=""; fi

# usbsink：只依赖 libc/libm/libdl —— 动态产物在任何 Termux 上都能直接跑
gcc -O2 -Wall $LDFLAGS_EXTRA -o "$OUT/usbsink" "$SRC/usbsink.c" -lm -lpthread
echo "   ✓ usbsink  （只依赖 libc/libm/libdl，用户不用装任何额外包）"
check_elf "$OUT/usbsink"

# usbprobe：依赖 libusb-1.0.so
if gcc -O2 -Wall $LDFLAGS_EXTRA -o "$OUT/usbprobe" "$SRC/usbprobe.c" $LIBUSB 2>/dev/null; then
    echo "   ✓ usbprobe （依赖 libusb-1.0.so）"
    check_elf "$OUT/usbprobe"
else
    rm -f "$OUT/usbprobe"
    echo "   ✗ usbprobe 编译失败：多半没装 libusb → pkg install libusb" >&2
fi

# ---------- libusb：默认用系统那份 ----------
# pkg/apt install libusb 装下来的就是完整的一份，没必要再复制到 bin/<ABI>/lib。
# 只有 BUNDLE_LIBUSB=1（给实在装不了包的人）才顺带复制一份。
if [ -f "$OUT/usbprobe" ] && [ "$STATIC_OK" = "0" ]; then
    if [ "${BUNDLE_LIBUSB:-0}" = "1" ]; then
        mkdir -p "$OUT/lib"
        for so in "$PREFIX"/lib/libusb-1.0.so*; do
            [ -e "$so" ] || continue
            cp -f "$so" "$OUT/lib/" 2>/dev/null || true
        done
        echo "   ✓ 已随产物附带 libusb → bin/$ABI/lib/（BUNDLE_LIBUSB=1）"
    else
        # 以前搬过库的话清掉，免得旧 .so 抢系统的
        rm -rf "$OUT/lib"
        if [ -f "$PREFIX/lib/libusb-1.0.so" ] || ls "$PREFIX"/lib/libusb-1.0.so.* >/dev/null 2>&1; then
            echo "   · libusb 用系统那份（$PREFIX/lib/libusb-1.0.so）"
        else
            echo "   ! 系统里还没有 libusb：pkg install libusb（运行时也会自动用 apt 补）"
            echo "     实在装不了包，再用 BUNDLE_LIBUSB=1 把库随产物带一份"
        fi
    fi
fi

# ---------- 启动壳（路径自定位，整个 bin/<ABI>/ 可以整体搬走） ----------
# 源码就是 tools/usbsink-launch.sh，这里原样复制。
# 以前是内嵌在本脚本里的 heredoc：产物 bin/<ABI>/usbsink-launch 有、源码里找不到，
# 别人改不了也以为缺文件（2026-12-15 用户指出）。
if [ -f "$SRC/usbsink-launch.sh" ]; then
    cp -f "$SRC/usbsink-launch.sh" "$OUT/usbsink-launch"
    echo "   ✓ usbsink-launch （源码：tools/usbsink-launch.sh）"
else
    echo "!! 缺 tools/usbsink-launch.sh（启动壳源码），生成不了 $OUT/usbsink-launch" >&2
    exit 1
fi
chmod +x "$OUT/usbsink-launch"

# ---------- 安装到可执行位置 ----------
# /sdcard 是 noexec，项目里这份只能当仓库；真正运行的是家目录里的副本。
echo
echo "== 同步到可执行目录（/sdcard 不能执行，chmod 也不生效）"
RUNTIME="$(cd "$ROOT_DIR" && python3 -c "
import sys; sys.path.insert(0, '.')
from utils import usbdac
d, missing = usbdac.ensure_bin()
print(d)
" 2>/dev/null || echo "")"
if [ -n "$RUNTIME" ]; then
    chmod 755 "$RUNTIME"/usbsink "$RUNTIME"/usbsink-launch "$RUNTIME"/usbprobe 2>/dev/null || true
    echo "   ✓ $RUNTIME"
else
    echo "   ! 同步失败，请手动执行：python3 -c \"import sys;sys.path.insert(0,'.');from utils import usbdac;print(usbdac.ensure_bin())\"" >&2
fi

echo
echo "提示：产物在项目内，换手机/备份只要打包整个 audioplayer 目录；"
echo "      运行时用的是家目录里的可执行副本，换手机后第一次启动会自动同步。"
if [ -f "$OUT/usbprobe" ] && [ "$STATIC_OK" = "0" ]; then
    if [ -d "$OUT/lib" ]; then
        echo "usbprobe 用的是随产物附带的 libusb（bin/$ABI/lib/）。"
    else
        echo "usbprobe 动态链接系统的 libusb-1.0.so：没装就 pkg install libusb，"
        echo "播放器第一次 usb on 时也会自动用 apt 补上，补不上则退回系统输出。"
    fi
fi
