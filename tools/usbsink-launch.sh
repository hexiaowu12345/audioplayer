#!/data/data/com.termux/files/usr/bin/sh
# usbsink-launch —— usbsink 的启动壳（源码）
#
# 为什么要它：termux-usb -e 只能带一个命令、不能带参数，所以参数走环境变量
# （USBSINK_RATE / USBSINK_BITS / USBSINK_DENOM / USBSINK_TOPO ...），由这里转成命令行。
# 它同时是看门狗：USBSINK_WATCH 指向的播放器进程一没，就把 usbsink 干掉，
# 让它走 release_iface() 把 USB 接口还给内核驱动。
#
# 编译时 tools/build.sh 会把本文件原样复制成 bin/<ABI>/usbsink-launch
# （以前这段是内嵌在 build.sh 的 heredoc：产物里有、源码里看不见，改不了也找不到）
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
