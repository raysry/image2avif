# image2avif

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10+-blue.svg)](https://www.python.org/)
[![Format](https://img.shields.io/badge/output-AVIF-green.svg)](https://aomediacodec.github.io/av1-avif/)
[![Built for](https://img.shields.io/badge/built%20for-comics%20%2F%20manga-ff69b4.svg)](#)

English · **[简体中文](README.md)**

Batch convert images to **AVIF**, optimized for **comic / manga archives** (`.cbz`, `.cbt`).

Walks a directory tree (or a single archive), converts every image it finds to AVIF in place, and **preserves the original folder and archive structure** — including nested archives. Non-image files are copied through untouched.

## Why

Comics are typically distributed as `.cbz` (zip of PNG/JPEG pages) or as folders of images. A single chapter is often 50–500 MB; a full series can be tens of gigabytes. AVIF reduces page sizes by **50–80%** at visually-lossless quality, with no restructuring of your library.

## Features

- **Recursive directory scanning**
- **Archive-aware**: `.zip` / `.cbz` / `.tar` / `.tar.gz` / `.tar.bz2` / `.tar.xz` / `.cbt`
  - Detected by magic number, not file extension — so a `.cbz` mislabeled as `.zip` still works
- **Nested archives** processed recursively (archives inside archives)
- **Optional max-width resizing** (`--max-width N`); aspect ratio preserved, smaller images left untouched
- **Parallel encoding** via process pool (`-j` / `--jobs`)
- **Stable progress bar** (tqdm): the total is computed up-front by a recursive pre-scan that peeks into archives (including nested ones), so the denominator stays fixed throughout the run
- **mtime preserved** on every output file and archive — important for readers that sort by date
- **Robust**: failures are logged as warnings and processing continues; corrupt pages don't abort the run
- **Non-image files** (`ComicInfo.xml`, `info.txt`, etc.) are copied as-is
- **Outputs to a new directory** — your originals are never touched

## Install

Requires Python 3.10+.

### Option A: uv (recommended)

The script uses [PEP 723](https://peps.python.org/pep-0723/) inline metadata to declare its dependencies, so if you have [uv](https://github.com/astral-sh/uv) installed it runs with zero setup — no venv, no pip install:

```bash
git clone https://github.com/raysry/image2avif.git
./image2avif/image2avif.py --help      # first run: uv fetches deps (~20s)

# Symlink onto your PATH so "image2avif" works from anywhere
ln -s "$PWD/image2avif/image2avif.py" ~/.local/bin/image2avif
```

Subsequent invocations are <100 ms warm-start; deps are cached in `~/.cache/uv/`.

### Option B: traditional venv

```bash
git clone https://github.com/raysry/image2avif.git
cd image2avif
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python image2avif.py --help
```

## Usage

```bash
image2avif INPUT [options]          # after the PATH symlink
./image2avif.py INPUT [options]      # straight from the repo
python image2avif.py INPUT [options] # venv-style
```

### Common cases

```bash
# Convert a manga library, capping page width at 1600px
python image2avif.py ~/Manga/OnePiece --max-width 1600

# Convert a single .cbz with default quality
python image2avif.py chapter_001.cbz

# Higher quality for color art, custom output dir
python image2avif.py ~/Manga/Akira -q 85 -o ~/Manga/Akira_avif

# Limit parallelism on a low-RAM machine
python image2avif.py ~/Manga -j 2
```

### Options

| Flag | Default | Description |
|---|---|---|
| `input` | _required_ | Directory, archive, or single image file |
| `-o`, `--output PATH` | `<input>_avif[.ext]` next to input | Output path |
| `-q`, `--quality N` | `75` | AVIF quality 0–100 (75 ≈ visually lossless for comics) |
| `-w`, `--max-width N` | _none_ | Cap image width in pixels; larger images scaled proportionally |
| `-j`, `--jobs N` | CPU count | Parallel encoding workers (capped at 64) |
| `-f`, `--force` | _off_ | Allow writing into an existing non-empty output path |
| `--archive-format FMT` | _preserve input_ | Output archive format. Applies to both top-level and nested archives. One of: `zip` / `cbz` / `tar` / `tar.gz` / `tgz` / `tar.bz2` / `tbz2` / `tar.xz` / `txz` / `cbt` |
| `--zip-compress` | _off_ | Use DEFLATE when repacking `.zip`/`.cbz`. Default is STORED (no compression) because AVIF payloads are already heavily compressed — deflate typically saves <2% while burning CPU |
| `--max-extract-size N` | `10737418240` (10 GiB) | Reject archives whose header-declared uncompressed size exceeds N bytes (zip-bomb defense). Rejected archives are copied through. `0` disables the check |
| `--log-file PATH` | `image2avif.log` (cwd) | Log file path |
| `-v`, `--verbose` | _off_ | DEBUG-level logging to file and stderr |

### Quality reference

| `-q` | Result |
|---|---|
| **90–100** | Effectively lossless; large files |
| **75–85** | Visually lossless for comics (recommended) |
| **60–70** | Visually lossless for photos; comic line art may show slight softness |
| **40–55** | Noticeable compression on text and edges |
| **< 40** | Block artifacts visible |

## How structure is preserved

```
input/                              input_avif/
├── cover.png              ──>      ├── cover.avif
├── chapter1/                       ├── chapter1/
│   ├── p001.jpg           ──>      │   ├── p001.avif
│   ├── p002.jpg           ──>      │   ├── p002.avif
│   └── info.txt           ──>      │   └── info.txt          (copied as-is)
├── chapter2/                       ├── chapter2/
│   └── extras.tar.gz      ──>      │   └── extras.tar.gz     (repacked, contents converted)
└── bonus.cbz              ──>      └── bonus.cbz             (repacked, contents converted)
```

- File extension changes from `.png` / `.jpg` / `.webp` / … to `.avif`
- All other names, directories, and archive layouts stay identical
- mtimes on files and archives are preserved

## Supported input formats

PNG, JPEG, JFIF, GIF, WebP, BMP, TIFF, AVIF (re-checked against `--max-width`).

Animated images (GIF, animated WebP) currently convert to a still AVIF using the first frame.

Anything else inside the input — including `ComicInfo.xml`, text files, fonts, PDFs — is copied through unchanged.

## Notes

- **AVIF encoding is CPU-intensive.** A 200-page comic at quality 75 takes roughly 30s–2min depending on page size and CPU. The progress bar gives a live ETA.
- **Output is always written to a new location.** Originals are never modified. Writing into an existing non-empty output path requires `--force`.
- **Output cannot be inside the input directory** (refused at startup, to prevent recursive feedback loops).
- **The AVIF files are produced by [pillow-avif-plugin](https://github.com/fdintino/pillow-avif-plugin),** which wraps libavif. Quality and speed match `avifenc` defaults.

## Security hardening

Comic archives are often distributed by untrusted third parties (random file hosts, forums, RSS feeds). image2avif ships with a small set of defenses against maliciously crafted archives:

- **Safe tar extraction.** Uses Python's `filter="data"` on 3.12+, and an equivalent manual check on 3.10/3.11. Rejects absolute paths, path traversal (`../`), symlinks, hardlinks, and device/special files — so a malicious tar cannot write to `~/.ssh/authorized_keys` or similar.
- **Nested-archive depth limit.** Archives nested more than 8 levels deep are copied through without being expanded. Defends against recursive archive bombs.
- **Total-extract-size cap.** `--max-extract-size` (default 10 GiB) checks header-declared uncompressed sizes and refuses oversized archives, copying them through unchanged. Defends against classic zip bombs like 42.zip.
- **Pillow decompression-bomb defense.** `DecompressionBombWarning` is promoted to a hard error. A 50000×50000 "image" (a few KB on disk, ~10 GB in memory) is rejected instead of exhausting RAM.
- **Job cap.** `--jobs` is silently capped at 64 so `--jobs 999999` cannot fork-bomb the machine.
- **Symlinks in input are skipped** with a warning; the tool never follows links out of the input tree.
- **Failure isolation.** Any rejected file is logged as a warning and copied through unchanged; the rest of the batch continues. You always get your data back and can inspect anything suspicious afterward.

## License

[MIT](LICENSE)
