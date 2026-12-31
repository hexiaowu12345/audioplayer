# 音频播放器

一个主要用 Python 编写的命令行音乐播放器，支持 Termux / Android、Windows 和 Linux。并且针对性地对android系统的USB独占进行了一些开发，目前已更新支持最高384kHz采样率以及最高32bit位深输出(受DAC以及内核支持情况影响)。

代码过程全程由AI编写，使用模型 : deepseek-v4-flash

这个项目将会根据反馈选取建议进行修复和改进，欢迎一起完善。

## 亮点

- **三种输出通道**：系统默认（由平台音频栈决定）、AAudio/AudioTrack输出 (Android系统专有) 以及USB 声卡直连（独占输出，Android可用）
- **USB 独占输出**：Android设备通过 usbfs 与声卡直接通信，绕过系统混音器；UAC1 / UAC2 DAC自动识别拓扑，不绑死某一个DAC
- **按 DAC 分别保存配置**：`dac_profiles.json` 按设备标识存 22 项参数，换设备不会串用上一台的设置
- **开箱即用**：android设备开启独占模式时缺产物或缺 libusb 时，Termux 上会自动 apt 安装并现场编译，装不上就明确提示并退回系统输出
- **诊断友好**：`log start` → 复现 → `log stop` → `report`，一条命令生成可直接贴 issue 的诊断包
- **位深链路可见**：`info` 里把「源位深 → 解码格式 → 平台混音器 → 输出位深」整条链路写清楚，不编数字

## 功能

- **曲库扫描**：开始仅探测符合格式要求的文件，可选是否同意过滤文件。同意之后，mutagen 优先读标签、ffprobe 兜底；缓存按「平台 + 设备 + 扫描根」分组（v2），换设备不会误用别人的缓存
- **增量与减量扫描**：`rescan` 全量重建、`refresh` 只增不删、`prune` 只删不增（只用缓存和列表做依据，**不会删除磁盘上的文件**）
- **媒体类型**：默认只收音频；`media video on` 后下次扫描时同时扫描视频（默认不扫描视频，需手动开启）
- **播放控制**：下一首 / 上一首 / 重播 / 跳到第 N 首 / 快进快退 / 暂停继续（直接回车）
- **循环与随机**：单曲循环、列表循环、随机播放
- **歌单**：新建、增删、重命名、切换；支持从别的歌单按位置取歌，也支持在当前歌单内挪位置（`pl add 5`、`pl 3 add 5`）
- **通知显示**: Android系统可以通过Termux:API实现在通知栏显示歌曲基本信息以及一些基本的歌曲操作指令，可以自主选择是否显示
- **断点记忆**：按播放列表分别保存进度，用自定义歌单没听完就结束后，下次启动也依然是上次播放的进度
- **歌曲信息**：标签、编码、位深链路、重采样、最终输出分段显示（系统输出时会打印「由平台混音器决定」）
- **播放熔断**：连续 5 首播放失败自动暂停，等你决定继续还是退出
- **音量**：独占时硬件音量（UAC Feature Unit）与软件音量(独占情况下的软件音量无法通过音量键调节)可切换
- **日志与诊断**：`log` 采集、`report` 出包（配置脱敏）

![通知栏显示示例图片](picture/notice.jpg)

## 环境要求

- android设备需要下载termux获取运行环境支持，点击下载 [termux](https://github.com/termux/termux-app/releases) 。有独占需求可以点击下载 [Termux:API](https://github.com/termux/termux-api/releases)
- Python 3.9 或更高
- 播放：`mpv`（推荐）或 `ffplay`
- 元数据：`mutagen`（推荐，扫描速度明显提升）或 `ffprobe`
- USB 独占（该示例为 Android平台上的termux）：`termux-usb` + clang + libusb；缺了会自动尝试补装，失败则退回系统输出，不影响正常听歌(该方式的usb独占不需要root权限)

## 安装与运行

依赖安装示例：

termux先执行 `apt update && apt upgrade -y`，然后再看接下来的流程

```bash
#如果没有 git，先 apt install git
git clone https://github.com/hexiaowu12345/audioplayer.git
cd audioplayer

python run.py                 # 使用各平台的默认音乐目录
python run.py /sdcard/qqmusic # 或指定目录（可以传多个）
```
如果你已经在这个页面下载了压缩包就不用执行 `git clone https://github.com/hexiaowu12345/audioplayer.git `，
可以在找到压缩包后先解压然后执行:

```bash
#假设你的文件夹解压在手机内部存储的Download目录下
#这里的/sdcard/是手机内部存储，不是你的存储卡/U盘/读卡器
cp -r /sdcard/Download/audioplayer/ ~ 
cd ~/audioplayer
python run.py
python run.py /sdcard/qqmusic
```
在 `python run.py` 前可以先用文本编辑器打开 run.py 文件找到路径相关代码可以直接修改扫描路径，修改完成之后保存运行，然后输入 `sys-rescan` 就能重新扫描你选择的路径了

<details>
<summary> 如果还不明白怎么选择扫描路径的可以点开这段文字查看详细选择方法 </summary>

<h3>首先</h3>

打开文件管理器找到该项目的文件夹，如果你是 `git clone` 指令下载的需要先在termux里执行
```bash
cp -r ~/audioplayer /sdcard/Download/
```
找到后点击项目目录进入找到名为 `run.py` 文件，用文本格式打开改文件，往下翻你会看到如图所示的结构，扫描路径改的就是这里
![扫描路径配置图片](picture/edit_run.jpg)

- 如果你是安卓用户，可以看 **序号2** 的位置，你会看到 **"/sdcard/....** 类似的东西，这些就是这个播放器保存的扫描路径， `/sdcard/` 正是你设备的内部存储，也就是内存 (与运存区分，不多做解释) ，你可以紧跟着在后面加上这样的格式: `,"/sdcard/你要选择的路径/"`(英文逗号一定不要落) 来填写你想要扫描的路径，改完之后保存然后运行项目后输入 `sys-rescan` 即可扫描

- 如果是Windows用户，可以看 **序号1** 的位置，改法和安卓用户差不多，格式: `盘符:\路径\` ，改完之后保存，直接双击运行，再输入 `sys-rescan` 就能重新扫描

- 如果是Linux平台的用户，或许你已经具备了一定编程能力，在 **序号3** 标记的范围按照你的想法修改即可

</details>

如果你还没有配置好环境，可以先执行
```bash
#termux
apt install termux-api
apt install python ffmpeg mpv
pip install mutagen
#如果觉得下载速度过慢也可以Ctrl^c退出后
#输入termux-change-repo来选择其他源
#点击右下角↑↓图标切换选择，回车确认
#推荐选择第三个国内源
```
```bash
# Ubuntu / Debian
sudo apt install python3 ffmpeg mpv
pip install mutagen
```
```bash
# Windows：把 ffmpeg、mpv 加入 PATH，然后
pip install mutagen
pip install pycaw comtypes
```

android设备USB 独占的 C 产物：仓库自带 `bin/<ABI>/`，在第一次下载时一般不用自己编。需要重编时：

```bash
bash tools/build.sh            
# 自动按当前架构选 ABI。如果报错，
#可能是没有安装libusb，
#apt install libusb安装成功以后重试即可
bash tools/build.sh armeabi-v7a
```

> [!WARNING]
> **重要提醒：**
> 下载新版本之后编译产物可能会变化，由于路径执行限制原因会导致使用的编译产物还是旧版本的，此时需要重新执行上面的指令来更新编译产物
>
>  从1.5.0-cli 开始由于本人条件限制将停止对32位系统编译产物的更新，请32位安卓系统的用户更新或下载后再执行 `sh tools/build.sh` 指令编译C代码

这些编译在Windows平台和Linux桌面端用不上，并且在Windows系统上无法使用，额…除非你上面安个Android虚拟机，但真的没必要。因此非Android平台下载编译产物或编译C代码是不必要的

`/sdcard` 是 noexec，所以产物不会就地运行；启动时会把仓库里的那份同步到 `~/.local/share/audioplayer/bin/<ABI>/` 再执行。


<details>
<summary><b> 常用指令(点击展开) </b></summary>

| 命令 | 作用 |
| --- | --- |
| 直接回车 | 暂停 / 继续 |
| `next` / `n` | 下一首（`next -n3` 跳 3 首） |
| `last` / `l` | 上一首 |
| `replay` / `r` | 重播当前这首 |
| `switch -n3` / `s -n3` | 切换到第 3 首 |
| `forward 30` / `+30` | 快进 30 秒（`-15` 后退 15 秒） |
| `info` / `i` | 当前歌曲详细信息（含位深链路、重采样、最终输出） |
| `status` / `st` | 播放状态 |
| `ls` | 查看播放列表（`ls 20` 看前 20 首，`ls -all` 看全部） |
| `find [歌单名] <关键字/编号>` | 搜索指定歌单的歌曲(不填歌单时默认当前歌单) |
| `pl` | 歌单（`pl help` 看用法，含挪位置写法） |
| `help` | 帮助（`help play` / `help pl` / `help set` / `help sys` / `help all`） |
| `quit` / `q` | 退出 |

`audio-*` 是分类前缀写法（如 `audio-usb on`、`audio-audio ui`、`audio-perfect`），与上面命令等价。

<details>
<summary> 点击这段文字即可查看完整指令信息（help all）</summary>

![help all 截图](picture/help.jpg)

</details>

</details>

## USB 独占输出（Android）

原理：`termux-usb` 申请设备权限 → `usbsink` 通过 usbfs 提交等时 URB，把 ffmpeg 解码出的裸 PCM 直接送给声卡，不经过系统混音器。

- **开启**：`audio-usb on`（可带预置采样率档 `audio-usb on 1|2|3`）（ 1|2|3 分别对应 44.1|48|auto kHz采样率）；`audio-usb off` 立即回到系统输出
- **采样率**：UAC2 走 Clock Source 类请求，UAC1 走端点请求；`audio-usb rate` 可锁定或跟随源文件
- **发包与缓冲**：`audio-usb micro` 微帧档 0~5、`audio-usb buffer 40` 缓冲毫秒、`audio-usb wait 800` 抢占后等待系统放开设备、`audio-usb reconfig 500` 换采样率时的静默窗口
- **自动切换**：独占开着但设备不在时走系统输出；设备插上后约 5 秒内自动切到独占，从当前位置续播
- **按设备存档**：`audio-usb dacs` 看已记住的设备，`audio-usb defaults` 按探测重算默认参数，`audio-usb forget` 忘掉当前设备
- **自修复**：产物缺失或 libusb 被卸载时会自动补装 / 编译；实在补不上会明确提示并退回系统输出

![独占输出示例图片](picture/usb_dac.jpg)

不同设备 / 内核表现有差异，遇到问题先用 `report` 生成诊断包反馈。

## 目录结构

```
core/         扫描、元数据、播放控制、命令引擎
module/       具体命令：播放控制、歌单、系统与设置、帮助
utils/        输出通道、USB、存储、歌单、扫描缓存（scancache）、诊断（diag）、
              DAC 档案、路径集中管理（paths）
strings/      界面文案
tools/        USB 探针 / 独占输出（C 语言）与自检脚本
bin/<ABI>/    预编译产物（进仓库，不就地执行）
user_data/    运行期数据（不进仓库，删了会丢设置）
              progress.json  播放进度 + 全局设置
              dac_profiles.json  按 vid:pid 分开的 DAC 配置
              usb_devices.json   探测到的设备拓扑
              scan_cache.json    扫描缓存
              playlists.json     自定义歌单
logs/         日志（不进仓库）
              session-*.log / errors.log / usb_sink.log / collect-*.log
```

> 1.4.0版本前这些东西都摊在项目根目录（`progress.json`、`usb_sink.log` ……）。
> 现在启动时会自动把它们搬进 `user_data/` 和 `logs/`，不用手动迁移。

## 版本

| 版本 | 说明 |
| --- | --- |
| **v1.5.0-cli** | 修复 `audio-usb probe/test` DAC能力识别问题，采样率选择支持扩展到384kHz，以及一些已知bug |
| **v1.4.0** | 新增位深选择、通知栏显示、搜索指令、视频音频播放，修复若干问题 |


更多更新信息请查看 [Releases](https://github.com/hexiaowu12345/audioplayer/releases) 页面。

## 已知问题及限制
### android平台
- usb 独占仍是实验特性：不同设备、不同内核表现不一，个别设备可能独占失败或音质异常，建议遇到问题用 `audio-usb off` 回退并进行反馈，

- 采样率控制受内核 usbfs 校验限制（较老内核会拒绝部分 UAC2 请求），此时靠预热或锁定发包速率迁就

- Android 14及以上版本 usbfs 权限进一步收紧，在 Android 14+ 配合较新的内核时，SELinux 策略更严格，系统可能拒绝授予操作设备节点的申请，直接 EPERM。(无法独占)

- 系统输出时位深由平台混音器决定，播放器只能显示「由设备决定」，看不到确切值

- Termux:API通知栏显示只能渲染纯文本内容，因此无法做到像其他播放通知UI显示的那么精美，并且实时刷新频率极低，无法做到更高的显示效果。如果真的要支持所谓实时显示以及文本进度条将会消耗更多设备性能，这是不必要的，所以不做支持

- 由于android系统的特性，termux:API在后台的独占以及通知进程可能容易被杀，请在播放器内使用 `set-volkeys guide` 查看指引，不过即使全部通过，后台进程仍然有几率被杀，仅能降低出现概率。当termux:API进程被杀时可能出现界面无响应，命令挂起以及播放停止的现象，此时请手动重启termux:API一次

- 部分指令执行后可能导致播放器停止播放音频，部分可修复问题会尽快修复，期间如果遇到了请 Ctrl^C 或尽快完成指令过程退出即可恢复

### 其他平台
- windows 平台的独占性未经测试，可能发生异常或失败，请谨慎使用，如有问题，欢迎提出反馈及建议
- windows 平台经测试在非独占模式下无法使用 vol 指令调节音量，调音请使用系统音量
- macOS平台未经任何测试，无法保证播放，现已移除播放支持

### 其他问题
- UAC3 DAC扫描测试不支持，会退回到UAC2形式，能力识别可能会出现问题
- 暂无自动化测试，依赖手工验证与 `report` 诊断包
- UAC1 声卡设备因为该项目无法正常获取硬件音量信息导致无法使用硬件音量，请等待修复

## 参与贡献

欢迎提 Issue 报告问题，或 Fork 后提 Pull Request。反馈前建议：

```text
log start      # 开始采集
（复现问题）
log stop       # 结束采集
report         # 生成诊断包，把 zip 贴到 issue
```

文档 `改进项目.txt` 过长，里面记录了完整详细的改进和踩坑过程，可能不适合直接查看，建议让AI生成详细报告查看


## 使用指南与注意事项
是的你没有感觉错，这份文档也是由AI生成的，我在此基础上进行了一些修改

对于使用推荐我倒是有一些技巧可以说一下

- 有些指令是在分类里面的，这些指令需要先输入 `<分类名>` 进入之后再输入分类名内的指令，或者可以用 `<分类名>-<指令>` 的方式使用指令。查看完整指令帮助可输入 `help all` 查看。

- 开启独占前，推荐先使用 `audio-usb probe / test` 探测以后再开启独占，不然可能跟随源文件采样率分配到DAC不支持的采样率，会发生音频撕裂，电流声等现象，所以请探测能力以后重新开启独占模式

- 1.4.0以后如果配置了Termux:API在非独占模式下可以通过系统音量键来调节音量，无需通过指令调节，如果开启独占并成功切换到硬件音量时，系统媒体音调节将失去效果，只能通过 `vol <音量>` (音量最大100)进行音量调节

- 如果调节时出现音频撕裂、卡顿，可尝试 `audio-usb micro <发包等级>` (0档对性能要求最大，输出更稳定; 5档性能压力最小，卡顿概率更大) 切换发包档位，UAC2 DAC推荐 `audio-usb micro 2` ，低负载使用不会出现卡顿问题

- 当你在独占模式下听音乐时，建议不要放其他声音(比如刷视频什么的)，其他声音可能会从扬声器发出，如果声音比较大的话...你知道什么后果就好....应该也没人边放音乐边放其他的吧？应该吧...

## 许可证

Copyright (C) 2026 hexiaowu12345

自 `v1.5.0-cli` 版本开始，该项目主程序及随项目分发的内置 UI 插件采用 GPL-3.0 许可证。

- 基于本项目控制面 API 独立实现的第三方 UI 插件/主题，可自行选择许可证；本项目欢迎并建议采用兼容的开源许可证，但不强制。

- 对外分发修改版、派生作品或打包后的发行包时，必须按 GPL-3.0 提供完整对应源代码。

- 对于 v1.5.0-cli 之前已发布的 MIT 历史版本保持原授权。 
