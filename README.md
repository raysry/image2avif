# image2avif

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)
[![Format](https://img.shields.io/badge/output-AVIF-green.svg)](https://aomediacodec.github.io/av1-avif/)
[![Built for](https://img.shields.io/badge/built%20for-comics%20%2F%20manga-ff69b4.svg)](#)

**[English](README.en.md)** · 简体中文

把目录或压缩包里的所有图片批量转成 **AVIF**，专为漫画 / 画集场景设计。

递归遍历输入目录（或单个压缩包），把里面所有图片就地转成 AVIF，**完整保留原始的目录结构和压缩包结构** —— 包括嵌套压缩包。非图片文件原样拷贝。

## 为什么要用

漫画通常以 `.cbz`（zip 打包的 PNG/JPEG）或图片文件夹的形式分发。一话动辄 50–500 MB，整套作品几十 GB 起步。AVIF 在视觉无损质量下能把单页缩小 **50–80%**，而且不需要重组你的漫画库。

## 特性

- **递归扫描目录**
- **识别压缩包**：`.zip` / `.cbz` / `.tar` / `.tar.gz` / `.tar.bz2` / `.tar.xz` / `.cbt`
  - 通过文件 magic number 识别，不依赖扩展名 —— 即使 `.cbz` 被改名成 `.zip` 也能正确处理
- **嵌套压缩包**递归处理（压缩包里套压缩包）
- **可选最大宽度**（`--max-width N`）：超过则等比例缩放，小于阈值的图片保持原尺寸
- **多进程并行编码**（`-j` / `--jobs`）
- **tqdm 进度条**，启动时递归预扫描(包括压缩包内部、嵌套压缩包),总数从头到尾稳定，不再跳变
- **保留文件 mtime**，包括压缩包内的文件 —— 对按修改时间排序的漫画阅读器很重要
- **健壮性**：单张图片失败只记 warning 并跳过，不中断整个任务
- **非图片文件**（`ComicInfo.xml`、`info.txt` 等）原样拷贝
- **输出到新目录**，原文件永不修改

## 安装

需要 Python 3.10+。

### 方式 A：uv（推荐）

脚本内嵌了 [PEP 723](https://peps.python.org/pep-0723/) 依赖声明，有 [uv](https://github.com/astral-sh/uv) 就能直接跑，不需要 venv：

```bash
git clone https://github.com/raysry/image2avif.git
./image2avif/image2avif.py --help      # 首次运行 uv 会自动拉依赖（~20s）

# 放到 PATH 上，任何目录直接 image2avif 调用
ln -s "$PWD/image2avif/image2avif.py" ~/.local/bin/image2avif
```

首次之后所有调用都是 <100 ms 热启动，依赖缓存在 `~/.cache/uv/`。

### 方式 B：传统 venv

```bash
git clone https://github.com/raysry/image2avif.git
cd image2avif
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python image2avif.py --help
```

## 使用

```bash
image2avif INPUT [选项]          # 装了符号链接后
./image2avif.py INPUT [选项]      # 从仓库直接跑
python image2avif.py INPUT [选项] # venv 方式
```

### 常用场景

```bash
# 转整个漫画库，限制单页宽度 1600
python image2avif.py ~/漫画/海贼王 --max-width 1600

# 转单个 .cbz 文件，使用默认质量
python image2avif.py chapter_001.cbz

# 彩色画集用更高质量，指定输出目录
python image2avif.py ~/画集/AKIRA -q 85 -o ~/画集/AKIRA_avif

# 内存吃紧的机器限制并发数
python image2avif.py ~/漫画 -j 2
```

### 参数

| 参数 | 默认值 | 说明 |
|---|---|---|
| `input` | _必填_ | 输入路径：目录、压缩包或单张图片 |
| `-o`, `--output PATH` | `<input>_avif[.ext]`（位于输入旁边） | 输出路径 |
| `-q`, `--quality N` | `75` | AVIF 质量 0–100（漫画推荐 75 左右） |
| `-w`, `--max-width N` | _不限制_ | 最大宽度（像素），超过则等比例缩放 |
| `-j`, `--jobs N` | CPU 核心数 | 并行编码进程数（上限 64） |
| `-f`, `--force` | _关闭_ | 允许写入已存在且非空的输出路径 |
| `--archive-format FMT` | _保持输入格式_ | 指定输出压缩包格式，会同时作用于顶层压缩包和嵌套压缩包。可选：`zip` / `cbz` / `tar` / `tar.gz` / `tgz` / `tar.bz2` / `tbz2` / `tar.xz` / `txz` / `cbt` |
| `--zip-compress` | _关闭_ | 重打包 `.zip`/`.cbz` 时启用 DEFLATE 压缩。默认 STORED（不压缩），因为 AVIF 已经高度压缩，deflate 通常只省 <2% 却要多花 CPU |
| `--max-extract-size N` | `10737418240`（10 GiB） | 压缩包声明的最大解压字节数；超过则拒绝解压并原样拷贝（zip bomb 防御）。`0` 关闭检查 |
| `--log-file PATH` | `image2avif.log`（当前目录） | 日志文件路径 |
| `-v`, `--verbose` | _关闭_ | 输出 DEBUG 级日志（同时写到日志文件和 stderr） |

### 质量参考

| `-q` | 效果 |
|---|---|
| **90–100** | 几乎无损，文件较大 |
| **75–85** | 漫画视觉无损 ← 推荐 |
| **60–70** | 照片视觉无损；漫画线条可能轻微变软 |
| **40–55** | 文字和边缘出现明显压缩感 |
| **< 40** | 肉眼可见 block artifact |

## 结构保留示例

```
input/                              input_avif/
├── cover.png              ──>      ├── cover.avif
├── chapter1/                       ├── chapter1/
│   ├── p001.jpg           ──>      │   ├── p001.avif
│   ├── p002.jpg           ──>      │   ├── p002.avif
│   └── info.txt           ──>      │   └── info.txt          (原样拷贝)
├── chapter2/                       ├── chapter2/
│   └── extras.tar.gz      ──>      │   └── extras.tar.gz     (重新打包,内部图片已转换)
└── bonus.cbz              ──>      └── bonus.cbz             (重新打包,内部图片已转换)
```

- 文件扩展名从 `.png` / `.jpg` / `.webp` / … 变成 `.avif`
- 其他名字、目录层级、压缩包内部布局完全不变
- 文件和压缩包的 mtime 全部保留

## 支持的输入格式

PNG、JPEG、JFIF、GIF、WebP、BMP、TIFF、AVIF（已经是 AVIF 的会按 `--max-width` 重新检查宽度）。

动图（GIF、动画 WebP）目前只取第一帧转为静态 AVIF。

输入树里的任何其他文件（`ComicInfo.xml`、文本文件、字体、PDF……）都会原样拷贝。

## 注意事项

- **AVIF 编码很吃 CPU。** 一本 200 页的漫画在 quality 75 下大约需要 30 秒到 2 分钟，取决于页面大小和 CPU 核心数。进度条会显示实时 ETA。
- **输出永远写到新位置**，不会修改原文件；默认拒绝覆盖已存在的非空输出路径，需要显式 `--force`。
- **输出路径不能位于输入目录内部**（启动时就会拒绝，避免无限递归）。
- **AVIF 编码由 [pillow-avif-plugin](https://github.com/fdintino/pillow-avif-plugin) 提供**，底层是 libavif，质量和速度等同于 `avifenc` 默认配置。

## 安全加固

漫画压缩包经常来自不可信的第三方源（下载站、论坛、RSS），image2avif 内置针对恶意构造压缩包的防御：

- **Tar 解压安全过滤** — Python 3.12+ 使用 `filter="data"`；3.10/3.11 使用等价的手动校验。拒绝绝对路径、路径穿越（`../`）、符号链接、硬链接、设备文件等。防止恶意 tar 写入 `~/.ssh/authorized_keys` 之类的敏感位置。
- **嵌套压缩包深度限制** — 最多递归 8 层，超过则原样拷贝而不展开。防御"压缩包套压缩包"型递归炸弹。
- **解压总大小限制** — `--max-extract-size`（默认 10 GiB）检查头部声明的解压总字节数，超限的压缩包被拒绝并原样拷贝。防御经典 zip bomb（如 42.zip）。
- **Pillow 解压炸弹防御** — `DecompressionBombWarning` 被升级为异常。恶意构造的巨型图片（例如 50000×50000 的纯色 PNG，实际体积几 KB）会触发 Pillow 的像素阈值检查，被当成错误拒绝，而不是加载后耗尽内存。
- **并发上限** — `--jobs` 被夹到 64，防止 `--jobs 999999` 之类的误操作拖垮机器。
- **拒绝非正常文件** — 输入目录里的符号链接会被跳过并记 warning，不会跟随到输入树之外。
- **失败隔离** — 任何一个恶意文件被拒绝时，都只会记 warning 然后原样拷贝到输出目录，不会中断整个任务；用户最终仍能拿到完整数据，可以手动处理可疑文件。

## License

[MIT](LICENSE)
