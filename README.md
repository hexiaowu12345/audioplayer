# 音频播放器

一个主要用 Python 编写的命令行音乐播放器，支持 Termux / Android、Windows 和 Linux。macOS 目前只保证能正常播放。

这个播放器项目灵感主要来源于poweramp，开始只是弄一个小脚本做着玩，然后这个项目就诞生了，挺随便的（

代码过程全程由AI编写，使用模型 : deepseek-v4-flash

这个项目将会根据反馈选取建议进行修复和改进，欢迎一起完善。

> 📌 **当前版本：v1.3.1**（2026-12）
> USB 独占输出修掉了采样率设不上、音量调不动、退出后需拔插、48kHz 无声、自动切歌失效等核心问题；新增按 DAC 分别保存配置、日志诊断包、减量扫描、位深链路显示，以及项目自包含（预编译产物 + 缺件自动补装/编译）。

## 版本

| 版本 | 状态 | 说明 |
| --- | --- | --- |
| **v1.3.1**（当前） | 正式 | USB 独占可用、按 DAC 分档、日志诊断、减量扫描、项目自包含 |
| v0.5.0-beta | 早期测试版 | 2026-11-17 版本：USB 独占尚未打通，仅系统 / AudioTrack 输出可用 |

## 亮点

- **两种输出通道**：系统默认（由平台音频栈决定）、USB 声卡直连（独占输出，Android可用）
- **USB 独占输出**：通过 usbfs 与声卡直接通信，绕过系统混音器；UAC1 / UAC2 设备自动识别拓扑，不绑死某一台设备
- **按 DAC 分别保存配置**：`dac_profiles.json` 按设备标识存 22 项参数，换设备不会串用上一台的设置
- **开箱即用**：仓库内 `bin/<ABI>/` 自带预编译产物；缺产物或缺 libusb 时，Termux 上会自动 apt 安装并现场编译，装不上就明确提示并退回系统输出
- **诊断友好**：`log start` → 复现 → `log stop` → `report`，一条命令生成可直接贴 issue 的诊断包
- **位深链路可见**：`info` 里把「源位深 → 解码格式 → 平台混音器 → 输出位深」整条链路写清楚，不编数字

## 功能

- **曲库扫描**：开始仅探测符合格式要求的文件，可选是否同意过滤文件。同意之后，mutagen 优先读标签、ffprobe 兜底；缓存按「平台 + 设备 + 扫描根」分组（v2），换设备不会误用别人的缓存
- **增量与减量扫描**：`rescan` 全量重建、`refresh` 只增不删、`prune` 只删不增（只用缓存和列表做依据，**不会删除磁盘上的文件**）
- **媒体类型**：默认只收音频；`media video on` 后下次扫描时同时扫描视频（默认不扫描视频，需手动开启）
- **播放控制**：下一首 / 上一首 / 重播 / 跳到第 N 首 / 快进快退 / 暂停继续（直接回车）
- **循环与随机**：单曲循环、列表循环、随机播放
- **歌单**：新建、增删、重命名、切换；支持从别的歌单按位置取歌，也支持在当前歌单内挪位置（`pl add 5`、`pl 3 add 5`）
- **断点记忆**：按播放列表分别保存进度，用自定义歌单没听完就结束后，下次启动也依然是上次播放的进度
- **歌曲信息**：标签、编码、位深链路、重采样、最终输出分段显示（系统输出时会打印「由平台混音器决定」）
- **播放熔断**：连续 5 首播放失败自动暂停，等你决定继续还是退出
- **音量**：在独占情况下硬件音量（UAC Feature Unit）与软件音量（由该项目控制系统音量，可以用音量键控制）可切换
- **日志与诊断**：`log` 采集、`report` 出包（配置脱敏）

## 环境要求

- Python 3.9 或更高
- 播放：`mpv`（推荐）或 `ffplay`
- 元数据：`mutagen`（推荐，扫描明显更快）或 `ffprobe`
- USB 独占（该示例为 Android平台上的termux）：`termux-usb` + clang + libusb；缺了会自动尝试补装，失败则退回系统输出，不影响正常听歌(该方式的usb独占不需要root权限)

## 安装与运行

```bash
git clone https://github.com/hexiaowu12345/audioplayer.git
cd audioplayer

python run.py                 # 使用各平台的默认音乐目录
python run.py /sdcard/qqmusic # 或指定目录（可以传多个）
```

依赖安装示例：

```bash
# Termux
#注意，如果你的设备上没有termux:API
#请先下载安装，与termux安装来源尽量一样，
#否则可能安装失败，安装完成之后
#在termux内再执行apt install termux-api即可使用独占功能
pkg install python ffmpeg mpv
pip install mutagen

# Ubuntu / Debian
sudo apt install python3 ffmpeg mpv
pip install mutagen

# Windows：把 ffmpeg、mpv 加入 PATH，然后
pip install mutagen
```

USB 独占的 C 产物：仓库自带 `bin/<ABI>/`，一般不用自己编。需要重编时：

```bash
bash tools/build.sh            
# 自动按当前架构选 ABI。如果报错，
#可能是没有安装libusb，
#apt install libusb安装成功以后重试即可
bash tools/build.sh armeabi-v7a
```

这些编译在Windows平台和Linux桌面端用不上，并且在Windows系统上无法使用，额…除非你上面安个Android虚拟机，但真的没必要。因此非Android平台下载编译产物或编译C代码是不必要的

`/sdcard` 是 noexec，所以产物不会就地运行；启动时会把仓库里的那份同步到 `~/.local/share/audioplayer/bin/<ABI>/` 再执行。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| 直接回车 | 暂停 / 继续 |
| `next` / `n` | 下一首（`next -n3` 跳 3 首） |
| `last` / `l` | 上一首 |
| `replay` / `r` | 重播当前这首 |
| `switch -n3` / `s -n3` | 切换到第 3 首 |
| `forward 30` / `+30` | 快进 30 秒（`-15` 后退 15 秒） |
| `loop` / `lp` | 单曲循环开关 |
| `listloop` / `lc` | 列表循环开关 |
| `random` / `rnd` | 随机播放开关 |
| `info` / `i` | 当前歌曲详细信息（含位深链路、重采样、最终输出） |
| `status` / `st` | 播放状态 |
| `ls` | 查看播放列表（`ls 20` 看前 20 首，`ls -all` 看全部） |
| `pl` | 歌单（`pl help` 看用法，含挪位置写法） |
| `vol` | 音量（`vol 60` / `vol hw` / `vol sw`） |
| `audio` | 输出通道：系统默认 / AudioTrack（`audio resample 95` 看重采样截止） |
| `perfect` | 极致完美输出开关（位深按设备能力顶格，采样率优先跟随源） |
| `media` | 媒体类型：`media` 查看，`media video on/off` 开关视频扫描 |
| `rescan` / `rs` | 完整重扫描，重建缓存（`rescan [路径...] [-r]` 只重扫指定路径） |
| `refresh` / `rf` | 增量扫描，只加不删，不打断播放 |
| `prune` / `pn` | 减量扫描：只从列表移除坏条目，不新增、**不删文件** |
| `compat` | 跨平台兼容自检 |
| `usb` | USB 独占输出（开 / 关 / 预热 / 发包档位 / 缓冲 / 按 DAC 管理） |
| `usblist` / `usbuse` | 列出 USB 设备 / 指定使用哪一台 |
| `cache` | 扫描缓存（`cache list` / `cache clear [all]` / `cache rebuild`） |
| `log` | 日志采集（`log start` / `log stop` / `log usb 60`） |
| `report` | 生成诊断包（zip，可直接贴 issue） |
| `help` | 帮助（`help play` / `help pl` / `help set` / `help sys` / `help all`） |
| `quit` / `q` | 退出 |

`set-*` 是分类前缀写法（如 `set-usb on`、`set-audio on`、`set-perfect`），与上面命令等价。

## USB 独占输出（Android）

原理：`termux-usb` 申请设备权限 → `usbsink` 通过 usbfs 提交等时 URB，把 ffmpeg 解码出的裸 PCM 直接送给声卡，不经过系统混音器。

- **开启**：`usb on`（可带预置采样率档 `usb on 1|2|3`）（ 1|2|3 分别对应 44.1|48|auto kHz采样率）；`usb off` 立即回到系统输出
- **采样率**：UAC2 走 Clock Source 类请求，UAC1 走端点请求；`usb rate` 可锁定或跟随源文件
- **发包与缓冲**：`usb micro` 微帧档 0~5、`usb buffer 40` 缓冲毫秒、`usb wait 800` 抢占后等待系统放开设备、`usb reconfig 500` 换采样率时的静默窗口
- **自动切换**：独占开着但设备不在时走系统输出；设备插上后约 5 秒内自动切到独占，从当前位置续播
- **按设备存档**：`usb dacs` 看已记住的设备，`usb defaults` 按探测重算默认参数，`usb forget` 忘掉当前设备
- **自修复**：产物缺失或 libusb 被卸载时会自动补装 / 编译；实在补不上会明确提示并退回系统输出

不同设备 / 内核表现有差异，遇到问题先用 `report` 生成诊断包反馈。

## 目录结构

```
core/         扫描、元数据、播放控制、命令引擎
module/       具体命令：播放控制、歌单、系统与设置、帮助
utils/        输出通道、USB、存储、歌单、扫描缓存（scancache）、诊断（diag）、DAC 档案
strings/      界面文案
tools/        USB 探针 / 独占输出（C 语言）与自检脚本
bin/<ABI>/    预编译产物（进仓库，不就地执行）
```

## 已知限制

- USB 独占仍是实验特性：不同设备、不同内核表现不一，个别设备可能独占失败或音质异常，建议遇到问题用 `usb off` 回退并进行反馈，
- 采样率控制受内核 usbfs 校验限制（较老内核会拒绝部分 UAC2 请求），此时靠预热或锁定发包速率迁就
- 系统输出时位深由平台混音器决定，播放器只能显示「由设备决定」，看不到确切值
- macOS 目前只走系统默认输出，未实现独占
- 暂无自动化测试，依赖手工验证与 `report` 诊断包

## 更新记录（v1.3.1 / 2026-12）

- 修复采样率设不上（wIndex 写反）、音量调不动、退出后需拔插、48kHz 无声（发包按毫秒 vs 微帧）、自动切歌失效
- 新增按 DAC 分别保存配置、发包档位 0~5、重采样截止比率、三段式输出面板与位深链路
- 项目自包含：`bin/<ABI>/` 预编译产物；缺件时自动 apt 装 libusb、现场编译，并给出三条自救路径
- 歌单支持在当前歌单内挪位置；默认歌单禁止改名/改序
- 新增减量扫描 `prune`（只删列表条目、不删文件）、视频扫描全局开关 `media video`
- 清理 ~100 行死代码，修掉 `audio resample` 的 NameError
- 扫描缓存升级 v2（平台 + 设备 + 扫描根分组），新增 `cache` 命令
- 新增日志采集与诊断包（`log` / `report`）

## 参与贡献

欢迎提 Issue 报告问题，或 Fork 后提 Pull Request。反馈前建议：

```text
log start      # 开始采集
（复现问题）
log stop       # 结束采集
report         # 生成诊断包，把 zip 贴到 issue
```

改动前建议先看 `改进项目.txt`，里面记录了已完成的改进和踩过的坑。


## 最后
是的你没有感觉错，这份文档是AI写的，对于使用推荐我没啥好说的，不过有几点要注意

- 有些指令是在分类里面的，这些指令需要先输入 `<分类名>` 进入之后再输入分类名内的指令，或者可以用 `<分类名>-<指令>` 的方式使用指令。查看完整指令帮助可输入 `help all` 查看。

- 开启独占前，先使用 set-usb probe 探测以后再开启独占，不然可能会强锁采样率。

- 软件音量并不会控制系统媒体音量，它会在媒体音量的基础上进行衰减，不会同步媒体音，如果开启独占并成功切换到硬件音量时，系统媒体音调节将失去效果，只能通过 `set vol <音量>` (音量最大100)进行音量调节

- 这个很重要， **不要让termux:API在后台被系统杀死了** ，不然独占会出问题，需要确保termux:API在后台保持活跃

- 如果调节时出现音频撕裂、卡顿，可尝试 `set-usb micro <发包等级>` (0最稳，但有一定的性能开销; 5压力最小，卡顿概率更大，推荐 `set-usb micro 2` ，基本使用不会出卡顿)

## 许可证

本项目使用 MIT 许可证，可自由使用、修改和分发，保留版权声明即可。
