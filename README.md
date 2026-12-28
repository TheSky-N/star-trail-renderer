# 星空延时渲染器（StarTrail Studio）

把一组星空延时照片渲染成**星空延时视频**或**星轨视频**的 Windows 桌面工具，同时提供命令行接口（CLI）和一个轻量的独立星轨脚本。

核心处理全部在 Python 中完成（NumPy + Pillow + SciPy），渲染后的每一帧通过内存管道直接送入 FFmpeg 编码，不需要在硬盘上落盘成百上千张中间帧图片。

![软件界面截图](星空延时渲染器/界面截图.png)

## 功能特性

- **三种拉丝模式**
  - **不拉丝（`none`）**：常规星空延时，输出每张照片（可叠加去云、去光污染和星点细节增强）。
  - **直接拉丝（`direct`）**：逐帧对星点层取最大值累积，模拟长曝光，画面中的星轨随着播放一点点变长，片尾定格在完整星轨上。
  - **渐变拉丝（`gradient`）**：旧星轨按设定的半衰期（秒）指数衰减，形成“彗星尾巴”式的拖尾效果。
- **去云与去光污染（0～100% 可调）**
  - 从素材中均匀抽样若干帧，在降采样域估计平滑背景并逐像素取最小值，构建“干净天空模型”。
  - 拉丝模式下通过云层亮度门限压制厚云处的伪信号；不拉丝模式下将每帧背景向干净天空模型混合。
  - 光污染压平将天空模型的亮度/色彩渐变向中位亮度收敛，减轻地平线光害渐变。
- **素材适配**：支持 `jpg / jpeg / png / tif / tiff / bmp / webp`，自然排序；自动识别主序列的命名模式，避免把同目录下的成片静帧误当素材；支持起止帧裁切、16:9 或源图比例、等比中心裁切后 LANCZOS 缩放，并能从 `20261022-020000` 这类文件名解析拍摄时间跨度。
- **完整的 FFmpeg 编码参数**
  - 编码器：H.264、H.265/HEVC、ProRes 422 HQ、ProRes 4444，以及本机探测可用的 NVIDIA NVENC（H.264 / HEVC 硬件编码）。
  - 容器：MP4、MOV、MKV（按编码器限制可选）；HEVC 在 MP4/MOV 中自动加 `hvc1` 标签，MP4/MOV 开启 `faststart`，色彩标记 BT.709。
  - 画质与采样：分辨率预设（1080p / 1440p / 4K / 源尺寸 / 自定义）、CRF（或 NVENC CQ）与编码预设、8 / 10 / 12 bit 色深、4:2:0 / 4:2:2 / 4:4:4 色度采样。
  - 启动时探测本机 FFmpeg 实际支持的编码组合，界面只显示可用项；非法组合会自动修正并给出说明。
- **桌面交互体验**：中文深色 Tkinter 界面、任意进度快速预览（抽帧近似累积）、后台线程渲染、实时进度与剩余时间、随时取消（自动结束 FFmpeg 并删除半成品）、片尾定格与成片静帧导出、参数自动记忆。

## 仓库结构

```text
.
├─ README.md                     本说明（项目总览）
├─ 星轨制作说明.md                早期 600 张素材星轨项目的复盘与参数记录
├─ 星空延时渲染器/                主程序（GUI + CLI）
│  ├─ app.py                     GUI 启动入口（异常写入“启动错误.log”并弹窗）
│  ├─ 启动星空延时渲染器.bat       Windows 双击启动脚本
│  ├─ gui.py                     Tkinter 深色界面与后台渲染编排
│  ├─ engine.py                  图像解码、干净天空模型、三种拉丝、去云/去光污染
│  ├─ encode.py                  FFmpeg 能力探测、参数构建、编码管道
│  ├─ cli.py                     无界面命令行入口
│  ├─ requirements.txt           Python 第三方依赖
│  ├─ 界面截图.png
│  ├─ README.md                  应用详细说明与参数表
│  ├─ _interface.md              模块接口契约（供二次开发参考）
│  └─ tests/                     自检测试（附 40 张缩略测试样片，克隆即可跑测试）
└─ _xkhs_work/
   └─ render_starrails.py         早期独立星轨脚本（固定干净背景 + 逐像素 max 累积）
```

> 原始延时照片（单组约 25 GB）和渲染好的 MP4 成品不包含在仓库中，需使用你自己的照片素材。

## 环境要求与安装

- **系统**：Windows 10 / 11（GUI 基于标准库 `tkinter`，需 Python 安装时包含 Tcl/Tk）。
- **Python**：3.10 及以上（开发环境为 Python 3.12 / Anaconda）。
- **第三方库**：`numpy`、`Pillow`、`scipy`。
- **FFmpeg**：已安装并加入 `PATH`，或包含 `ffmpeg.exe`（建议同时有 `ffprobe.exe`）的目录；也可以启动软件后在界面中手动指定 `ffmpeg.exe`。实测环境为 FFmpeg 6.0（支持 libx264、libx265、prores_ks，以及 RTX 4060 Laptop 的 NVENC）。

安装依赖：

```powershell
cd 星空延时渲染器
python -m pip install -r requirements.txt
```

## 快速开始（桌面界面）

双击 `星空延时渲染器/启动星空延时渲染器.bat`，或在仓库根目录运行：

```powershell
python 星空延时渲染器/app.py
```

1. 在「素材文件夹」选择延时照片所在目录，软件会自动显示张数、分辨率和拍摄时间跨度；需要跳过云多的前段时填写「起始帧 / 结束帧」。
2. 选择「输出文件」路径、容器、编码器和分辨率等参数。
3. 选择拉丝方式，调整亮度增益、噪声门限、去云和去光污染强度。
4. 点击「生成预览」快速查看某个进度位置的效果。
5. 满意后点击「开始渲染」。中途点「取消」会停止编码并清理未完成的输出文件。

> `启动星空延时渲染器.bat` 优先调用 `PATH` 中的 `pythonw`；找不到时会回退到开发机的 Anaconda 路径，换电脑后若双击无反应，建议直接用上面的 `python .../app.py` 启动。

## 命令行（CLI）用法

以下命令在 `星空延时渲染器/` 目录下执行（PowerShell 换行符为反引号 `` ` ``）：

```powershell
cd 星空延时渲染器

# 直接拉丝：4K H.265 10bit 4:2:0，片尾定格 45 帧，并保存最后一帧为 JPG
python cli.py --folder "D:\photos\XKHS1" --out "D:\out\星轨_4K.mp4" `
  --width 3840 --height 2160 --mode direct --gain 1.8 --cloud 0.6 --lp 0.2 `
  --codec h265 --depth 10 --chroma 420 --crf 20 --preset slow --hold 45 `
  --still "D:\out\星轨_4K_成片.jpg"

# 渐变拉丝（半衰期 4 秒），只取第 360~599 张晴天段，输出 1080p
python cli.py --folder "D:\photos\XKHS1" --out "D:\out\彗星_1080p.mp4" `
  --width 1920 --height 1080 --start 360 --end 599 --mode gradient --halflife 4 `
  --codec h264 --depth 8 --chroma 420 --crf 20

# 常规星空延时（不拉丝），去云 80%
python cli.py --folder "D:\photos\XKHS1" --out "D:\out\延时_1080p.mp4" `
  --mode none --cloud 0.8 --width 1920 --height 1080 --fps 30

# 快速试跑：只取前 30 帧验证流程
python cli.py --folder "D:\photos\XKHS1" --out "D:\out\test.mp4" --limit 30
```

常用 CLI 参数（完整列表见 `python cli.py -h`）：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--folder` / `--out` | 必填 | 输入图片目录 / 输出视频路径 |
| `--start` / `--end` | `0` / `-1` | 起止素材序号（`--end -1` 表示到最后一张） |
| `--width` / `--height` / `--aspect` | `1920` / `1080` / `16:9` | 输出尺寸；`--aspect source` 时按源比例推算高度 |
| `--fps` | `30` | 视频帧率 |
| `--mode` | `direct` | `none`（不拉丝）、`direct`（直接拉丝）、`gradient`（渐变拉丝） |
| `--halflife` | `20` | 渐变拉丝半衰期（秒） |
| `--gain` / `--floor` | `1.6` / `4.0` | 星轨亮度增益 / 星点层噪声门限 |
| `--cloud` / `--lp` | `0.0` / `0.0` | 去云强度、去光污染强度（`0`～`1`） |
| `--hold` | `0` | 片尾定格帧数（如 30 fps 下 `45` 为 1.5 秒） |
| `--codec` / `--container` | `h264` / `mp4` | 编码器 / 容器（自动按本机 FFmpeg 能力归一化） |
| `--depth` / `--chroma` | `8` / `420` | 色深（8/10/12）/ 色度采样（420/422/444） |
| `--crf` / `--preset` | `18` / `medium` | 质量参数与编码预设（ProRes 忽略 CRF） |
| `--ffmpeg` | 空 | 手动指定 `ffmpeg.exe` 路径 |
| `--still` | 空 | 非空时把最后一帧另存为图片 |

## 独立星轨脚本

`_xkhs_work/render_starrails.py` 是开发初期的独立脚本，逻辑简单直接：固定取某一帧的平滑背景作为干净夜空底图，逐帧高通提取星点层并做逐像素 `max` 累积，直接调用系统 `ffmpeg` 编码 H.264（`yuv420p`）。

```powershell
# 在仓库根目录执行，务必用 --src 指定你自己的 JPG 目录
python _xkhs_work/render_starrails.py --src "D:\photos\XKHS1" --w 3840 --h 2160 `
  --floor 4 --gain 1.6 --gate-strength 1.0 --crf 16 --preset slow --hold 45 `
  --out star_trail_4k.mp4 --final-still star_trail_4k.jpg
```

更多背景与调参记录见 [星轨制作说明.md](星轨制作说明.md)。日常出片建议优先使用 `星空延时渲染器` 主程序，支持更多编码器、去云/光污染参数、预览和取消功能。

## 实现原理简版

1. **星点层提取**：每帧按目标比例中心裁切并缩放后，减去降采样高斯模糊得到的平滑背景，扣除噪声门限 `floor` 后截断为非负浮点值；厚云区域再按亮度差乘以云层门限衰减。
2. **干净天空模型**：在选定区间均匀抽取 `sky_samples` 帧（默认 16 帧）的低分辨率解码，各自平滑后逐像素取最小值并上采样，避免把云和亮星轨烘进背景；`lp_remove` 控制它向中位亮度压平的程度。
3. **逐帧合成**：
   - `none`：干净天空与当前帧背景按 `cloud_remove` 混合，再叠加星点细节；
   - `direct`：`acc = max(acc, star_layer)`；
   - `gradient`：`acc = max(acc * decay, star_layer)`，其中 `decay = 0.5 ** (1 / (halflife * fps))`。
4. **编码输出**：合成后的 RGB 帧以 `rawvideo` 格式写入 FFmpeg stdin，不落中间图片文件。

## 参数与编码推荐

| 目标 | 推荐设置 |
| --- | --- |
| 通用分享 / 手机播放 | H.264、MP4、8 bit、4:2:0、CRF 18～23 |
| 高画质存档 / 平台上传 | H.265、MP4、10 bit、4:2:0、CRF 18～22 |
| 后期剪辑 | ProRes 422 HQ、MOV、10 bit、4:2:2（注意 ProRes 容器不支持 MP4） |
| 快速出片 | H.264 / HEVC NVIDIA 硬件编码（界面自动只列本机可用组合） |
| 直接拉丝起步参数 | 去云 40～80%、亮度 1.4～2.0、门限 3～6、光污染 0～30% |
| 渐变拉丝起步参数 | 半衰期 2～10 秒、亮度 1.6～2.2，配合适量去云 |

注意：10 bit、4:2:2、4:4:4 素材对播放器和剪辑软件有要求；不确定时选 **8 bit 4:2:0**。预览使用抽帧近似（最多约 16 层），只用于快速判断构图和亮度，最终视频逐帧累积会更细腻连续。

## 自检与测试

仓库自带 `星空延时渲染器/tests/sample/` 中的 40 张测试样片，克隆后无需原始大图即可运行测试。在 `星空延时渲染器/` 目录下执行：

```powershell
# Windows 中文系统建议先设为 UTF-8，避免测试日志中的特殊符号触发 GBK 编码错误
$env:PYTHONIOENCODING = "utf-8"

python tests/test_engine.py    # 三种拉丝、去云、去光污染、预览与尺寸逻辑
python tests/test_encode.py    # 编码器 × 色深 × 色度矩阵真实编码 + ffprobe 校验
python tests/test_gui.py       # GUI 冒烟、端到端渲染、取消、配置持久化等 70 项检查
```

本次整理代码时的实测结果（FFmpeg 6.0、RTX 4060 Laptop）：engine 全部通过、GUI 70/70 通过、编码矩阵 105 通过 / 0 失败 / 5 跳过（跳过为当前编码器不支持的格式组合）。测试生成的视频与日志位于 `tests/_out/` 和 `tests/_engine_out/`，已被 `.gitignore` 忽略。

## 性能参考与常见问题

开发机（RTX 4060 Laptop，读取 600 张共约 25 GB 的 JPEG）：1080p 约 0.45 秒/帧（约 4.5 分钟），4K 约 0.95 秒/帧（约 10 分钟）。瓶颈通常在原图磁盘读取与解码，SSD 会明显更快。

- **提示找不到 FFmpeg**：确认 `ffmpeg.exe` 在 `PATH` 中，或在界面点击「选择 ffmpeg.exe」指定路径。
- **没有 NVENC / 某编码器选项**：软件只显示 `encode.probe()` 实测可用的编码器和像素格式组合；可手动指定另一份 FFmpeg 路径后重试。
- **云多的前段星轨断续**：先用「起始帧」跳过厚云段，或提高去云强度（会压掉部分厚云区伪信号，属于正常折中）。
- **独立脚本的默认路径**：`_xkhs_work/render_starrails.py` 顶部仍保留开发机的 `SRC_DIR = F:\XKHS1` 作为默认值，在其他机器上请始终传 `--src`。

## 二次开发参考

模块之间的接口约定见 [星空延时渲染器/_interface.md](星空延时渲染器/_interface.md)；各模块职责边界为 `gui.py` 只做界面与线程编排、`engine.py` 只做图像处理、`encode.py` 只负责 FFmpeg 探测与编码。更细的参数对照表见 [星空延时渲染器/README.md](星空延时渲染器/README.md)。
