#!/data/data/com.termux/files/usr/bin/sh
# dac_tone.sh —— 用独占通道播一段正弦波，验证某个「采样率」到底能不能正常出声
#
# 为什么需要它：SET_CUR 被设备 ACK、GET_CUR 还能回读一致，都不代表 PLL 真锁得住。
# 实测 06cb:1594(CX31993)：88200 回读正常但播放撕裂，176400/352800 完全没声音。
# 所以「能不能用」只能这样听一遍。
#
# 用法:
#   tools/dac_tone.sh 48000              # 3 秒 1 kHz 基准
#   tools/dac_tone.sh 88200 24 3 1000    # 采样率 位深 秒数 频率
#   tools/dac_tone.sh 384000 32 2
#
# 说明：/sdcard 是 noexec，所以先把 bin/<abi> 里的 usbsink 复制到 $HOME 再跑。
set -u

RATE="${1:-48000}"
BITS="${2:-24}"
SECS="${3:-3}"
FREQ="${4:-1000}"

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$HERE")"

ARCH="$(uname -m)"
case "$ARCH" in
  aarch64|arm64) ABI=arm64-v8a ;;
  armv7l|armv8l|arm) ABI=armeabi-v7a ;;
  *) ABI="" ;;
esac
# 脚本被复制到家目录单独跑时，$ROOT 就不是项目根了 —— 兜底找一下
PROJ="${DAC_PROJ:-$ROOT}"
for cand in "$ROOT" "$ROOT/.." /storage/emulated/0/下载/audioplayer \
            /sdcard/下载/audioplayer "$HOME/audioplayer"; do
  if [ -n "$ABI" ] && [ -d "$cand/bin/$ABI" ]; then PROJ="$cand"; break; fi
done
if [ -z "$ABI" ] || [ ! -d "$PROJ/bin/$ABI" ]; then
  echo "✘ 找不到 bin/ 下适配 $ARCH 的 usbsink（只有 arm64-v8a / armeabi-v7a）" >&2
  echo "  找过: $PROJ —— 用 DAC_PROJ=<项目根> 指定" >&2
  exit 2
fi

WORK="$HOME/.cache/dac_tone"
mkdir -p "$WORK"
cp -f "$PROJ/bin/$ABI/usbsink" "$PROJ/bin/$ABI/usbsink-launch" "$WORK/" 2>/dev/null
[ -d "$PROJ/bin/$ABI/lib" ] && cp -rf "$PROJ/bin/$ABI/lib" "$WORK/"
chmod +x "$WORK/usbsink" "$WORK/usbsink-launch" 2>/dev/null

# 设备：默认取 termux-usb -l 里的第一个
DEV="${DAC_DEV:-}"
if [ -z "$DEV" ]; then
  DEV="$(termux-usb -l 2>/dev/null | sed -n 's/.*"\(.*\)".*/\1/p' | head -1)"
fi
if [ -z "$DEV" ]; then
  echo "✘ 没枚举到 USB 设备（termux-usb -l 为空）—— 小尾巴插着吗？Termux:API 还活着吗？" >&2
  exit 3
fi

cat > "$WORK/run.sh" <<EOF
#!/data/data/com.termux/files/usr/bin/sh
export USBSINK_MODE=tone
export USBSINK_RATE=$RATE
export USBSINK_BITS=$BITS
export USBSINK_CH=2
export USBSINK_SECONDS=$SECS
export USBSINK_FREQ=$FREQ
export USBSINK_BUF=0.5
export USBSINK_FORCE=1
# 48k 以上必须按微帧(125us)发包，否则「提交 URB 失败: Message too long」
export USBSINK_DENOM=8000
export USBSINK_VERBOSE=1
export USBSINK_TOPO='--ac-iface 0 --as-iface 1 --ep 0x01 --clock 9 --unit 2 --uac 2 --has-vol 1 --ifaces "0,1,2" --cap-iface 2 --alt16 1 --alt24 2 --alt32 3 --mps16 192 --mps24 288 --mps32 384'
exec "$WORK/usbsink-launch"
EOF
chmod +x "$WORK/run.sh"

echo "▶ 试播 $RATE Hz / $BITS bit / ${SECS}s / ${FREQ} Hz 正弦"
echo "  设备 $DEV"
termux-usb -r -E -e "$WORK/run.sh" "$DEV" 2>&1 | \
  grep -v "Unsupported argument" | \
  grep -E "采样率已设为|alt .* 已激活|\[状态\]|\[结束\]|错误|失败"
echo "  听感判断：音高是否和 48k 基准一致？撕裂/无声 = 这个速率不支持"
