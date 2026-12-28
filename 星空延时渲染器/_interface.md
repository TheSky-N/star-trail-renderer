# 星空延时渲染器 · 模块接口契约 v1

目标：Windows 桌面应用（Python 3.12 + Tkinter），把一段星空延时照片渲染成视频。
GUI 只负责界面与编排，所有图像处理在 `engine.py`，所有 ffmpeg 编码在 `encode.py`。
第三方依赖仅限：numpy、Pillow(PIL)、scipy（已安装）。GUI 仅用标准库 tkinter/ttk。

目录：`F:\XKHS1\星空延时渲染器\`

```
app.py        启动入口（Lead 写）：from gui import main; main()
engine.py     图像/拉丝渲染核心（Lead 写）
encode.py     ffmpeg 能力探测 + 参数构建 + 管道（encoder-dev 写）
gui.py        Tkinter 界面（gui-dev 写）
cli.py        无界面命令行（Lead 写，用于自动化测试）
caps.json     encode.probe() 生成的能力缓存
启动星空延时渲染器.bat   pythonw app.py
```

所有文件 UTF-8 无 BOM；注释与界面文案用中文；代码标识符英文。

---

## 1. encode.py（encoder-dev 负责）

```python
VIDEO_CODECS = {
  "h264": dict(label="H.264 / AVC（通用）", encoder="libx264", family="h264",
        containers=("mp4","mov","mkv"), crf=(0,51,18), presets={"快速":"fast","平衡":"medium","高质量":"slow","最高质量":"veryslow"},
        combos=[(8,"420"),(8,"422"),(8,"444"),(10,"420"),(10,"422"),(10,"444")],
        depth_default=8, chroma_default="420"),
  "h265": dict(label="H.265 / HEVC（体积小）", encoder="libx265", family="hevc",
        containers=("mp4","mov","mkv"), crf=(0,51,20), presets={...},
        combos=[(8,"420"),(8,"422"),(8,"444"),(10,"420"),(10,"422"),(10,"444"),(12,"420"),(12,"422"),(12,"444")]),
  "prores422hq": dict(label="ProRes 422 HQ（10bit 4:2:2，剪辑）", encoder="prores_ks", family="prores",
        containers=("mov","mkv"), crf=None, presets={}, combos=[(10,"422")]),
  "prores4444": dict(label="ProRes 4444（10bit 4:4:4，剪辑）", encoder="prores_ks", family="prores",
        containers=("mov","mkv"), crf=None, presets={}, combos=[(10,"444")]),
}
# 若探测到可用的 NVIDIA 硬件编码，可追加
#   "h264_nvenc": dict(label="H.264（NVIDIA 硬件）", encoder="h264_nvenc", family="h264",
#        containers=("mp4","mov","mkv"), crf=(0,51,20), presets={...p1..p7}, combos=[(8,"420"),(10,"420"),(8,"444")]),
#   "hevc_nvenc": 同上，family="hevc"，combos=[(8,"420"),(10,"420"),(8,"444")]
```

数据类与函数（GUI 按此调用，签名不可改）：

```python
@dataclass
class VideoSettings:
    codec: str = "h264"          # VIDEO_CODECS 的 key
    container: str = "mp4"       # "mp4" | "mov" | "mkv"
    width: int = 3840
    height: int = 2160
    fps: float = 30.0
    quality: int = 18            # CRF（x264/x265）或 CQ（nvenc）；ProRes 忽略
    preset: str = "medium"       # x264/x265 预设名；nvenc 为 "p1".."p7"
    bit_depth: int = 8           # 8 | 10 | 12
    chroma: str = "420"          # "420" | "422" | "444"

def probe(ffmpeg: str = "ffmpeg", force: bool = False) -> dict:
    """探测本机 ffmpeg：{'ffmpeg': 绝对路径, 'version': str, 'encoders': {name: bool},
    'pix_fmts': {name: [支持的像素格式]}, 'available_codecs': ['h264','h265',...],
    'nvenc': {'h264_nvenc': bool, 'hevc_nvenc': bool}}。结果缓存到 caps.json（同目录），
    force=True 时重新探测。ffmpeg 不存在时抛 FileNotFoundError。"""

def resolve_ffmpeg(user_path: str = "") -> str:
    """用户指定路径 > 同目录 ffmpeg.exe > PATH；找不到返回 ""。"""

def allowed_options(codec: str, caps: dict) -> dict:
    """返回 {'depths':[8,10], 'chromas':['420','422','444'], 'containers':[...],
    'quality':(0,51,18) 或 None}，只含本机实际可用组合。"""

def normalize(settings: VideoSettings, caps: dict) -> tuple[VideoSettings, list[str]]:
    """把不合法的色深/色度/容器修正为合法值，返回 (设置, 修正说明列表)。"""

def build_args(settings: VideoSettings, out_path: str, ffmpeg: str = "ffmpeg") -> list[str]:
    """完整 ffmpeg 参数（不含 stdin 数据）。输入约定：rawvideo rgb24，W×H，fps。"""

class EncoderPipe:
    def __init__(self, settings: VideoSettings, out_path: str, ffmpeg: str = "ffmpeg",
                 log_path: str = ""):
        ...
    def start(self) -> None          # 启动 ffmpeg，stderr 写日志文件
    def write(self, frame) -> None   # frame: np.uint8 (H,W,3) RGB，不拷贝直接 tobytes
    def close(self) -> int           # 关闭 stdin，等待返回码，返回 ffmpeg exit code
    def cancel(self) -> None         # 立刻结束 ffmpeg（terminate/kill），close 仍可调用
    @property
    def output_size(self) -> int     # 写出的字节数（用于进度/估算）
```

要求：
* 像素格式映射：8bit 420→yuv420p，10bit 420→yuv420p10le，10bit 422→yuv422p10le，10bit 444→yuv444p10le，12bit→…12le；H.264 8bit 422→yuv422p，8bit 444→yuv444p。
* H.264 profile：8bit420=high，10bit420=high10，422=high422，444=high444。
* HEVC 在 mp4/mov 里加 `-tag:v hvc1`；mp4/mov 加 `-movflags +faststart`；所有输出 `-an`。
* 色彩标记：`-colorspace bt709 -color_primaries bt709 -color_trc bt709 -color_range tv`。
* ProRes：prores_ks + `-profile:v 3`（422 HQ）/`-profile:v 4`（4444）+ `-vendor apl0`。
* 编码器缺失（如 nvenc 不可用）时 `probe` 里标 False，`available_codecs` 不包含。
* 自带 `tests/test_encode.py`：用 numpy 造 8~16 帧小图（64×64 与 320×180 各一组），对每个可用 codec×depth×chroma 组合真实编码 1 个 12 帧小视频，再用 ffprobe 验证 `codec_name/width/height/pix_fmt/nb_frames`，全部通过后打印 PASS 表；失败的组合打印原因并退出码非 0。测试产物写到 `tests\_out\`。

---

## 2. engine.py（Lead 负责）

```python
@dataclass
class RenderSettings:
    folder: str = ""
    start: int = 0
    end: int = -1                # 含；-1 = 最后一帧
    width: int = 3840
    height: int = 2160           # 若 aspect="source" 则由宽与源比例推算（偶数）
    aspect: str = "16:9"         # "16:9" | "source"
    fps: float = 30.0
    trail_mode: str = "direct"   # "none" | "direct" | "gradient"
    trail_halflife: float = 20.0 # 渐变拉丝半衰期（秒）
    trail_gain: float = 1.6
    trail_floor: float = 4.0
    cloud_remove: float = 0.0    # 0..1 去云强度
    lp_remove: float = 0.0       # 0..1 去光污染强度
    bg_div: int = 8              # 背景估计降采样倍数
    bg_sigma: float = 1.2        # 背景估计模糊 sigma（降采样域）
    detail_gain: float = 1.0
    hold_frames: int = 45        # 片尾定格帧数
    sky_samples: int = 16        # 干净天空模型采样帧数
    log: callable = None         # log(str) 可选，用于把阶段信息送回 GUI

def scan_folder(folder: str) -> list[str]:
    """自然排序的图片文件列表（jpg/jpeg/png/tif/tiff/bmp/webp）。"""

def probe_source(files: list[str]) -> dict:
    """{'width':int,'height':int,'count':int}（读第一张图的尺寸）。"""

class Renderer:
    def __init__(self, settings: RenderSettings): ...
    def build(self) -> None:
        """扫描、探测、构建干净天空模型（约 5~10 秒）。失败抛 ValueError/RuntimeError。"""
    def n_frames(self) -> int:            # (end-start+1) + hold_frames
    def source_info(self) -> dict:        # {'count','width','height','start','end','seconds_span'}
    def frames(self):
        """生成器：逐帧 yield np.uint8 (H,W,3) RGB，顺序输出（含片尾定格）。"""
    def preview(self, progress: float = 1.0, max_width: int = 1280):
        """快速预览：返回 PIL.Image。progress 0..1 表示视频进度；
        拉丝模式会用抽帧近似累积（≤ ~24 层），几秒内返回。"""
```

行为约定：

* **不拉丝 (none)**：每帧 = `天空背景混合 + 星点细节`；`cloud_remove` 把逐帧平滑背景向干净天空模型插值（0=保留云，1=完全去云），`lp_remove` 压平天空模型的光害渐变。
* **直接拉丝 (direct)**：`acc = max(acc, star_layer)`；输出 = 干净天空模型 + acc×trail_gain。
* **渐变拉丝 (gradient)**：`acc = max(acc×decay, star_layer)`，`decay = 0.5 ** (1/(trail_halflife*fps))`；拖在后面的星轨按半衰期指数衰减消失。
* `star_layer = clip(frame - smooth_bg - trail_floor, 0, 255)`，再乘 `(1 - cloud_remove × gate)`，gate = `clip((bg_luma - sky_luma - 18)/45, 0, 1)`，用于压掉厚云处的伪信号。
* 干净天空模型：在 `[start,end]` 均匀取 `sky_samples` 帧，低分辨率解码后各自求平滑背景，逐像素取最小值，再平滑上采样到输出尺寸；`lp_remove` 按强度把它向中位亮度压平。
* 所有帧处理在同一线程顺序执行；不得调用 Tk。
* 分辨率：按 `settings.width/height` 从源图 中心裁切（保持等比）后 LANCZOS 缩放；`aspect="source"` 时 height 由源比例计算。

---

## 3. gui.py（gui-dev 负责）

窗口标题「星空延时渲染器」；深色主题；字体「Microsoft YaHei UI」；全部中文。

布局建议（两列 + 底部日志）：

* **左列**
  * 素材：文件夹 [浏览]、帧数/尺寸/时长标签、起始帧/结束帧、帧率
  * 输出：文件路径 [另存为]、容器、编码器、分辨率（1080p/1440p/4K/源尺寸/自定义）、色深、色度采样、质量 CRF 滑杆（实时数值）、编码预设、片尾定格秒数
* **右列**
  * 拉丝方式：三个单选（不拉丝 / 直接拉丝 / 渐变拉丝）+ 渐变半衰期滑杆（渐变时启用）
  * 拉丝参数：亮度 gain、噪声门限 floor
  * 去云强度滑杆 0~100、去光污染强度滑杆 0~100（实时显示百分比）
  * 预览：进度滑杆（0~100%）、[生成预览] 按钮、480×270 预览画布、预览耗时标签
* **底部**
  * [开始渲染] [取消] [打开输出目录]；进度条 + 「第 x/总 y 帧 · 已用 · 剩余」；日志 Text（只读、自动滚到底）

要求与约束：
* 用 `ttk` + 自定义 style 实现深色主题；不要用第三方 UI 库。
* 所有控件状态随上下文联动：编码器→可用色深/色度/容器；拉丝方式→半衰期滑杆；质量滑杆→CRF/ProRes 说明；无帧率-质量联动需求。
* 渲染在工作线程：`Renderer` + `EncoderPipe`，GUI 通过 `queue.Queue` + `after(100, ...)` 刷新，禁止在子线程碰 Tk 控件。
* 取消：设置标志 → 停止循环 → `EncoderPipe.cancel()`，删除半成品文件。
* 异常：`messagebox.showerror` 显示可读错误；ffmpeg 缺失时引导用户 [选择 ffmpeg.exe]，并保存到配置。
* 配置持久化：`settings.json`（同目录），字段与 dataclass 对齐；启动时恢复，退出时保存。
* 预览：调用 `Renderer.preview(progress, max_width=1280)` 在工作线程跑，结果显示到 Canvas（按比例缩放）；同一时刻只允许一个预览任务。
* 渲染完成：弹窗提示输出路径与耗时，自动勾选「保存成片静帧」时把最后一帧存为 `<输出名>_成片.jpg`。
* GUI 必须可被无交互冒烟测试：提供 `def main(): App().mainloop()`，类名 `App`，构造 `App()` 不启动 mainloop 也能建好界面。

---

## 4. 协作规则

* 只改自己负责的文件；需要改接口先在 `_interface.md` 提，不要直接改别人的模块。
* 临时测试文件放在 `tests\` 下；不要在 `F:\XKHS1` 根目录产生垃圾文件。
* 用真实素材测试时为避免读 25GB，用小样本：先用 PIL 从 `F:\XKHS1` 里抽 40 张生成缩略图到 `tests\sample\`（宽 960），或用 `cli.py --limit 30`。
* Python 用 `D:\Anaconda3\Installer\python.exe`（PATH 里的 `python` 即是）。
