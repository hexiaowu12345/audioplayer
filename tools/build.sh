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

# usbprobe：依赖 libusb-1.0.so
if gcc -O2 -Wall $LDFLAGS_EXTRA -o "$OUT/usbprobe" "$SRC/usbprobe.c" $LIBUSB 2>/dev/null; then
    echo "   ✓ usbprobe （依赖 libusb-1.0.so）"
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
cat > "$OUT/usbsink-launch" << 'LAUNCH'
#!/data/data/com.termux/files/usr/bin/sh
# termux-usb -e 只能带一个命令、不能带参数，这里把环境变量转成 usbsink 的参数
#
# 底层看门狗：如果播放器进程（USBSINK_WATCH）消失 —— 包括用户直接把 Termux
# 从后台划掉、或 Termux 被系统杀掉、Python 来不及跑任何清理 —— 这个 shell 循环
# 会立刻把 usbsink 干掉，让它走 release_iface() 把接口还给内核驱动。
SELF_DIR="$(cd "$(dirname "$0")" && pwd)"
BIN="$SELF_DIR/usbsink"
[ -d "$SELF_DIR/lib" ] && LD_LIBRARY_PATH="$SELF_DIR/lib:$LD_LIBRARY_PATH"
export LD_LIBRARY_PATH
SELF=$$
if [ -n "$USBSINK_WATCH" ] && [ "$USBSINK_WATCH" -gt 0 ] 2>/dev/null; then
  (
    while kill -0 "$USBSINK_WATCH" 2>/dev/null && kill -0 "$SELF" 2>/dev/null; do
      sleep 1
    done
    if kill -0 "$SELF" 2>/dev/null; then
      echo "[看门狗/shell] 播放器已退出，正在结束独占进程 $SELF" >&2
      kill -TERM "$SELF" 2>/dev/null
      sleep 3
      kill -KILL "$SELF" 2>/dev/null
    fi
  ) &
fi
SEC=""
[ -n "$USBSINK_SECONDS" ] && SEC="--seconds $USBSINK_SECONDS"
FRQ=""
[ -n "$USBSINK_FREQ" ] && FRQ="--freq $USBSINK_FREQ"
CTL=""
[ -n "$USBSINK_CTL" ] && CTL="--ctl $USBSINK_CTL"
VOL=""
[ -n "$USBSINK_VOL" ] && VOL="--vol $USBSINK_VOL"
SOFT=""
[ -n "$USBSINK_SOFTVOL" ] && SOFT="--soft-vol 1"
HW=""; [ -n "$USBSINK_HWVOL" ] && HW="--hw-vol-blind 1"
MIC=""
[ -n "$USBSINK_MICRO" ] && MIC="--micro 1"
[ -n "$USBSINK_DENOM" ] && MIC="--denom $USBSINK_DENOM"
exec "$BIN" "${USBSINK_MODE:-play}" \
    --rate "${USBSINK_RATE:-48000}" \
    --bits "${USBSINK_BITS:-24}" \
    --ch "${USBSINK_CH:-2}" \
    --buf "${USBSINK_BUF:-0.5}" $SEC $FRQ $CTL $VOL $SOFT $HW $MIC ${USBSINK_TOPO:-} \
    ${USBSINK_WATCH:+--watch-pid "$USBSINK_WATCH"} ${USBSINK_FORCE:+--force 1} \
    ${USBSINK_URB:+--urb "$USBSINK_URB"} ${USBSINK_FRAMES:+--frames "$USBSINK_FRAMES"} \
    ${USBSINK_LEAD:+--lead "$USBSINK_LEAD"}
LAUNCH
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
