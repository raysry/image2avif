#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "Pillow>=10.3.0",
#     "pillow-avif-plugin>=1.4.6",
#     "tqdm>=4.66.0",
# ]
# ///
"""
image2avif — Batch convert images to AVIF format.

Designed primarily for comic/manga archives (.cbz/.cbt), but works with any
directory tree or archive containing images.

Features:
  - Recursive directory scanning
  - Archive handling: zip, cbz, tar, tar.gz, tar.bz2, tar.xz, cbt
    (archive type detected by magic number, not extension)
  - Nested archives are processed recursively
  - Parallel encoding via process pool
  - Optional max-width resizing (preserves aspect ratio)
  - Preserves original structure, filenames (except extension), and mtimes
  - Non-image files are copied as-is
  - Failures are logged as warnings; processing continues

Requires: Pillow, pillow-avif-plugin, tqdm
"""
from __future__ import annotations

import argparse
import io
import logging
import os
import shutil
import sys
import tarfile
import tempfile
import time
import warnings
import zipfile
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

try:
    import pillow_avif  # noqa: F401 -- registers AVIF codec with Pillow
    from PIL import Image, UnidentifiedImageError
except ImportError as _e:
    sys.exit(
        f"Missing dependency: {_e}\n"
        "Install with: pip install Pillow pillow-avif-plugin tqdm"
    )

try:
    from tqdm import tqdm
except ImportError:
    sys.exit("Missing dependency: tqdm. Install with: pip install tqdm")

# Treat Pillow's decompression-bomb warning as a hard error so a maliciously
# crafted image with huge dimensions aborts conversion instead of silently
# loading and exhausting memory. This runs in both parent and worker processes
# because workers re-import this module on spawn.
warnings.simplefilter("error", Image.DecompressionBombWarning)


log = logging.getLogger("image2avif")

# File extensions we will attempt to decode as images.
# .avif is included so that we can still width-check and resize existing
# AVIF files (or copy them through untouched when already within limits).
IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".jfif",
    ".gif", ".webp", ".bmp", ".tif", ".tiff",
    ".avif",
}

# Security limits ----------------------------------------------------------
# Max number of nested archives we will recurse into before bailing out.
# Beyond this, archives are copied through unchanged (and a warning is
# logged) to defend against recursive archive bombs like 42.zip.
MAX_ARCHIVE_DEPTH = 8

# Default cap on declared uncompressed archive size, in bytes. Archives
# whose header-declared contents exceed this are rejected (copied through)
# to defend against zip bombs. 0 disables the check.
DEFAULT_MAX_EXTRACT_SIZE = 10 * 1024 ** 3  # 10 GiB

# Hard upper bound on --jobs, to prevent accidental fork-bomb scenarios
# (e.g. --jobs 999999) on shared machines and CI.
MAX_JOBS = 64

# Supported output archive formats for --archive-format.
# name -> (kind, suffix); kind is either "zip" or "tar".
ARCHIVE_FORMATS: dict[str, tuple[str, str]] = {
    "zip":     ("zip", ".zip"),
    "cbz":     ("zip", ".cbz"),
    "tar":     ("tar", ".tar"),
    "tar.gz":  ("tar", ".tar.gz"),
    "tgz":     ("tar", ".tgz"),
    "tar.bz2": ("tar", ".tar.bz2"),
    "tbz2":    ("tar", ".tbz2"),
    "tar.xz":  ("tar", ".tar.xz"),
    "txz":     ("tar", ".txz"),
    "cbt":     ("tar", ".cbt"),
}

# Recognized archive suffixes for stripping, longest-first so that
# compound suffixes like ".tar.gz" are matched before ".tar".
_ARCHIVE_STRIP_SUFFIXES = (
    ".tar.gz", ".tar.bz2", ".tar.xz",
    ".tgz", ".tbz2", ".txz",
    ".tar", ".zip", ".cbz", ".cbt",
)


# ---------- Helpers ----------

def detect_archive_type(path: Path) -> Optional[str]:
    """Return 'zip' / 'tar' / None based on file content (magic number)."""
    if not path.is_file():
        return None
    try:
        if zipfile.is_zipfile(path):
            return "zip"
        if tarfile.is_tarfile(path):
            return "tar"
    except (OSError, tarfile.ReadError):
        pass
    return None


def is_image_file(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTENSIONS


def _strip_archive_suffix(path: Path) -> Path:
    """Remove a recognized archive suffix from a path's basename.

    Handles compound suffixes like .tar.gz by checking longest first.
    If the name does not end in a recognized archive suffix, the path
    is returned unchanged.
    """
    name_lower = path.name.lower()
    for suf in _ARCHIVE_STRIP_SUFFIXES:
        if name_lower.endswith(suf):
            return path.parent / path.name[: -len(suf)]
    return path


def _apply_archive_format(path: Path, archive_format: str) -> Path:
    """Rewrite a path so its basename uses the given archive format's suffix."""
    _, new_suffix = ARCHIVE_FORMATS[archive_format]
    base = _strip_archive_suffix(path)
    return base.parent / f"{base.name}{new_suffix}"


def _tar_mode_for_suffix(suffix: str) -> str:
    """Return the tarfile.open mode matching an archive suffix."""
    s = suffix.lower()
    if s.endswith(".gz") or s.endswith(".tgz"):
        return "w:gz"
    if s.endswith(".bz2") or s.endswith(".tbz2"):
        return "w:bz2"
    if s.endswith(".xz") or s.endswith(".txz"):
        return "w:xz"
    return "w"


def _sniff_archive_from_header(header: bytes) -> Optional[str]:
    """Identify zip / tar from magic-number bytes. Returns 'zip' / 'tar' / None.

    Compressed tars (.tar.gz / .tar.bz2 / .tar.xz) are reported as 'tar'
    since tarfile.open("r:*") auto-detects the compression.
    """
    if len(header) >= 4 and header[:4] in (
        b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08",
    ):
        return "zip"
    # plain tar: 'ustar' at offset 257 in the first 512-byte header
    if len(header) >= 262 and header[257:262] == b"ustar":
        return "tar"
    # gzip / bzip2 / xz streams — in this tool's context these are
    # almost always tar.gz / tar.bz2 / tar.xz
    if len(header) >= 2 and header[:2] == b"\x1f\x8b":
        return "tar"
    if len(header) >= 3 and header[:3] == b"BZh":
        return "tar"
    if len(header) >= 6 and header[:6] == b"\xfd7zXZ\x00":
        return "tar"
    return None


def _count_archive_interior(source, archive_type: str, depth: int) -> int:
    """Count file-unit work items inside an archive, recursing into nested.

    `source` is either a Path or a seekable file-like object (BytesIO).
    `depth` is the nesting level of THIS archive (top-level archive = 1).
    Directory entries are ignored. Nested archives contribute
    `1 + interior_count` each, matching how `process_directory` updates
    pbar: once for the archive itself plus once per interior file.
    Returns 0 if the archive cannot be read — best effort.
    """
    try:
        if archive_type == "zip":
            return _count_zip_interior(source, depth)
        return _count_tar_interior(source, depth)
    except (OSError, zipfile.BadZipFile, tarfile.TarError, EOFError) as e:
        log.debug("pre-scan: cannot count archive: %s", e)
        return 0


def _count_zip_interior(source, depth: int) -> int:
    total = 0
    with zipfile.ZipFile(source) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            nested_type = None
            if depth < MAX_ARCHIVE_DEPTH:
                try:
                    with zf.open(info) as stream:
                        nested_type = _sniff_archive_from_header(stream.read(512))
                except (OSError, zipfile.BadZipFile):
                    nested_type = None
            if nested_type:
                try:
                    with zf.open(info) as stream:
                        buf = io.BytesIO(stream.read())
                    total += 1 + _count_archive_interior(buf, nested_type, depth + 1)
                    continue
                except (OSError, zipfile.BadZipFile, tarfile.TarError):
                    total += 1
                    continue
            total += 1
    return total


def _count_tar_interior(source, depth: int) -> int:
    total = 0
    if isinstance(source, (str, Path)):
        tf = tarfile.open(source, "r:*")
    else:
        tf = tarfile.open(fileobj=source, mode="r:*")
    with tf:
        for info in tf.getmembers():
            if not info.isfile():
                continue
            nested_type = None
            if depth < MAX_ARCHIVE_DEPTH:
                try:
                    stream = tf.extractfile(info)
                    if stream is not None:
                        nested_type = _sniff_archive_from_header(stream.read(512))
                        stream.close()
                except (OSError, tarfile.TarError):
                    nested_type = None
            if nested_type:
                try:
                    stream = tf.extractfile(info)
                    if stream is None:
                        total += 1
                        continue
                    buf = io.BytesIO(stream.read())
                    stream.close()
                    total += 1 + _count_archive_interior(buf, nested_type, depth + 1)
                    continue
                except (OSError, tarfile.TarError):
                    total += 1
                    continue
            total += 1
    return total


def count_files(path: Path) -> int:
    """Count file-unit work items for the progress bar.

    Recurses into archives so the pbar total is stable from the start.
    Counting model matches how process_directory / process_archive update
    the progress bar: each regular file contributes 1; each archive
    contributes 1 (the archive itself) plus the recursive count of its
    interior (up to MAX_ARCHIVE_DEPTH, beyond which archives are
    copy-through single units).
    """
    if path.is_file():
        archive_type = detect_archive_type(path)
        if archive_type:
            # Top-level archive: depth=1 for its interior scan
            return 1 + _count_archive_interior(path, archive_type, 1)
        return 1
    if not path.is_dir():
        return 0
    total = 0
    try:
        for entry in path.rglob("*"):
            try:
                if entry.is_symlink():
                    total += 1  # will be skipped w/ warning but consumes 1 unit
                    continue
                if not entry.is_file():
                    continue
                archive_type = detect_archive_type(entry)
                if archive_type:
                    total += 1 + _count_archive_interior(entry, archive_type, 1)
                else:
                    total += 1
            except OSError:
                # Unreadable entry — skip silently; actual run will warn.
                continue
    except OSError as e:
        log.warning("count_files error on %s: %s", path, e)
    return total


def _avif_path(path: Path) -> Path:
    """Change extension to .avif; leave .avif inputs unchanged."""
    if path.suffix.lower() == ".avif":
        return path
    return path.with_suffix(".avif")


def _safe_tar_extract(tf: tarfile.TarFile, dest_dir: Path) -> None:
    """
    Safely extract a tar archive into dest_dir.

    On Python 3.12+ this uses the built-in ``filter="data"`` safety filter.
    On older Python it applies a manual check equivalent in spirit:
    rejects absolute paths, path traversal, symlinks, hardlinks, and any
    non-regular entry. This prevents a malicious tar from writing outside
    the extraction root (e.g. ``../../.ssh/authorized_keys`` or via a
    symlink that points outside dest_dir).
    """
    try:
        tf.extractall(dest_dir, filter="data")
        return
    except TypeError:
        pass  # Python <3.12: filter kwarg not supported, fall through

    dest = Path(dest_dir).resolve()
    safe_members: list[tarfile.TarInfo] = []
    for m in tf.getmembers():
        name = m.name

        # Reject absolute paths (Unix, Windows drive letter, UNC)
        if (
            name.startswith("/")
            or name.startswith("\\")
            or os.path.isabs(name)
            or (len(name) >= 2 and name[1] == ":")
        ):
            raise ValueError(f"absolute path in tar entry: {name!r}")

        # Resolve and ensure containment inside dest
        resolved = (dest / name).resolve()
        try:
            resolved.relative_to(dest)
        except ValueError:
            raise ValueError(f"path traversal in tar entry: {name!r}")

        # Only allow regular files and directories. This rejects symlinks,
        # hardlinks, character/block devices, FIFOs, etc.
        if not (m.isfile() or m.isdir()):
            raise ValueError(
                f"unsupported tar entry type {m.type!r} for {name!r}"
            )

        safe_members.append(m)

    tf.extractall(dest_dir, members=safe_members)


def _check_archive_size(
    archive_path: Path, archive_type: str, max_size: int
) -> None:
    """
    Raise ValueError if the declared uncompressed size of the archive
    exceeds ``max_size``. A size of 0 disables the check.

    This is a header-level defense against classic zip bombs (e.g. 42.zip),
    which declare enormous uncompressed sizes. It does NOT catch every
    compression-bomb variant, but it is cheap and blocks the common case.
    """
    if max_size <= 0:
        return

    if archive_type == "zip":
        with zipfile.ZipFile(archive_path) as zf:
            total = sum(zi.file_size for zi in zf.infolist())
    else:  # tar (any compression)
        with tarfile.open(archive_path, "r:*") as tf:
            total = sum(m.size for m in tf.getmembers() if m.isfile())

    if total > max_size:
        raise ValueError(
            f"declared uncompressed size {total / 1024 ** 3:.2f} GiB exceeds "
            f"limit {max_size / 1024 ** 3:.2f} GiB"
        )


# ---------- Image conversion (runs in worker process) ----------

def convert_image(
    src: str,
    dst: str,
    quality: int,
    max_width: Optional[int],
) -> tuple[bool, bool, str]:
    """
    Convert a single image file to AVIF.

    Runs in a worker process. Uses plain strings rather than Path to keep
    pickling cheap.

    Returns (success, was_copied, message).
      success:    True if the output file was written or copied.
      was_copied: True when we simply copied an already-AVIF file that did
                  not need resizing (no re-encoding performed).
      message:    Human-readable status for logging.
    """
    src_p = Path(src)
    dst_p = Path(dst)
    try:
        with Image.open(src_p) as img:
            img.load()
            width_before = img.width
            needs_resize = max_width is not None and width_before > max_width

            # Already AVIF within the width limit → copy bytes, skip re-encode
            if src_p.suffix.lower() == ".avif" and not needs_resize:
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_p, dst_p)
                return (True, True, f"skip-copy (avif, within limit): {src_p.name}")

            # Animated (GIF/WebP/…): convert first frame only
            if getattr(img, "is_animated", False):
                img.seek(0)

            if needs_resize:
                ratio = max_width / width_before
                new_size = (max_width, max(1, round(img.height * ratio)))
                img = img.resize(new_size, Image.Resampling.LANCZOS)

            # Normalize color mode — AVIF supports RGB, RGBA, L, LA.
            if img.mode == "P":
                img = img.convert("RGBA" if "transparency" in img.info else "RGB")
            elif img.mode == "CMYK":
                img = img.convert("RGB")
            elif img.mode not in ("RGB", "RGBA", "L", "LA"):
                img = img.convert("RGB")

            dst_p.parent.mkdir(parents=True, exist_ok=True)
            img.save(dst_p, format="AVIF", quality=quality)

        st = src_p.stat()
        os.utime(dst_p, (st.st_atime, st.st_mtime))
        return (True, False, f"converted: {src_p.name}")

    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as e:
        return (False, False, f"failed {src_p}: {e}")


# ---------- Stats / config ----------

@dataclass
class Stats:
    converted: int = 0
    copied: int = 0
    failed: int = 0
    archives: int = 0


@dataclass
class Config:
    quality: int
    max_width: Optional[int]
    max_extract_size: int = DEFAULT_MAX_EXTRACT_SIZE
    zip_compress: bool = False
    archive_format: Optional[str] = None  # None = preserve input format


class TqdmLogHandler(logging.Handler):
    """Log handler that plays nicely with tqdm progress bars."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            tqdm.write(self.format(record), file=sys.stderr)
        except Exception:
            self.handleError(record)


# ---------- Directory traversal ----------

def process_directory(
    input_dir: Path,
    output_dir: Path,
    config: Config,
    pool: ProcessPoolExecutor,
    pbar: tqdm,
    stats: Stats,
    depth: int = 0,
) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    src_stat = input_dir.stat()

    # Per-directory image conversion tasks, run in parallel via pool.
    image_futures: list = []  # list[(future, src_path)]

    for entry in sorted(input_dir.iterdir()):
        target = output_dir / entry.name
        try:
            if entry.is_symlink():
                log.warning("skipping symlink: %s", entry)
                pbar.update(1)
                continue

            if entry.is_dir():
                process_directory(
                    entry, target, config, pool, pbar, stats, depth
                )

            elif entry.is_file():
                archive_type = detect_archive_type(entry)
                if archive_type:
                    new_depth = depth + 1
                    if new_depth > MAX_ARCHIVE_DEPTH:
                        log.warning(
                            "max archive nesting depth %d reached, "
                            "copying as-is: %s",
                            MAX_ARCHIVE_DEPTH, entry,
                        )
                        # Copy-through keeps the original suffix — the bytes
                        # are the original archive, unchanged.
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(entry, target)
                        stats.copied += 1
                        pbar.update(1)
                    else:
                        # If the user requested a different output format,
                        # rewrite the nested archive's target filename so
                        # it carries the new extension.
                        archive_target = target
                        if config.archive_format:
                            archive_target = _apply_archive_format(
                                target, config.archive_format
                            )
                        stats.archives += 1
                        process_archive(
                            entry, archive_target, archive_type, config,
                            pool, pbar, stats, new_depth,
                        )
                        # The archive file itself was counted as 1 unit upstream
                        pbar.update(1)
                elif is_image_file(entry):
                    fut = pool.submit(
                        convert_image,
                        str(entry),
                        str(_avif_path(target)),
                        config.quality,
                        config.max_width,
                    )
                    image_futures.append((fut, entry))
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(entry, target)
                    stats.copied += 1
                    pbar.update(1)
        except Exception as e:
            log.warning("failed to process %s: %s", entry, e)
            stats.failed += 1
            pbar.update(1)

    # Drain image-conversion futures for this directory
    for fut, src_entry in image_futures:
        try:
            ok, was_copied, msg = fut.result()
            if ok:
                if was_copied:
                    stats.copied += 1
                else:
                    stats.converted += 1
                log.debug(msg)
            else:
                stats.failed += 1
                log.warning(msg)
        except Exception as e:
            stats.failed += 1
            log.warning("worker error for %s: %s", src_entry, e)
        finally:
            pbar.update(1)

    try:
        os.utime(output_dir, (src_stat.st_atime, src_stat.st_mtime))
    except OSError:
        pass


def process_archive(
    archive_path: Path,
    output_archive_path: Path,
    archive_type: str,
    config: Config,
    pool: ProcessPoolExecutor,
    pbar: tqdm,
    stats: Stats,
    depth: int,
) -> None:
    """Extract → recurse → repack, preserving original format and name."""
    # Pre-flight size check (zip-bomb defense). On failure, we copy the
    # archive through unchanged so the user still gets their data back.
    try:
        _check_archive_size(
            archive_path, archive_type, config.max_extract_size
        )
    except (ValueError, OSError, zipfile.BadZipFile, tarfile.TarError) as e:
        log.warning(
            "refusing to expand archive %s: %s (copying as-is)",
            archive_path, e,
        )
        output_archive_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(archive_path, output_archive_path)
        stats.copied += 1
        stats.archives -= 1  # we counted it as processed archive upstream
        return

    with tempfile.TemporaryDirectory(prefix="image2avif_in_") as tin, \
            tempfile.TemporaryDirectory(prefix="image2avif_out_") as tout:
        tmp_in = Path(tin)
        tmp_out = Path(tout)

        # --- Extract ---
        try:
            if archive_type == "zip":
                with zipfile.ZipFile(archive_path, "r") as zf:
                    zf.extractall(tmp_in)
            else:  # tar (auto-detects gz / bz2 / xz)
                with tarfile.open(archive_path, "r:*") as tf:
                    _safe_tar_extract(tf, tmp_in)
        except (ValueError, OSError, zipfile.BadZipFile, tarfile.TarError) as e:
            log.warning(
                "failed to extract archive %s: %s (copying as-is)",
                archive_path, e,
            )
            output_archive_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(archive_path, output_archive_path)
            stats.copied += 1
            stats.archives -= 1
            return

        # The progress bar total was computed up-front by the deep
        # pre-scan in main(), so we do NOT grow it here. Any drift from
        # the pre-scan (e.g. a nested archive the pre-scan could not
        # read) simply shows as over/undershoot at the end.

        # --- Recurse (archive interior lives at the same nesting depth) ---
        process_directory(tmp_in, tmp_out, config, pool, pbar, stats, depth)

        # --- Repack ---
        # If the user requested a different output archive format, resolve
        # the target kind and mode from ARCHIVE_FORMATS; otherwise preserve
        # the original archive's kind and compression suffix.
        if config.archive_format:
            out_kind, _ = ARCHIVE_FORMATS[config.archive_format]
        else:
            out_kind = archive_type

        output_archive_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if out_kind == "zip":
                _repack_zip(tmp_out, output_archive_path, config.zip_compress)
            else:
                # Derive tar compression mode from the output filename.
                # For preserve-mode, that matches the original; for format
                # override, it matches the new suffix.
                mode = _tar_mode_for_suffix("".join(output_archive_path.suffixes))
                _repack_tar(tmp_out, output_archive_path, mode)
        except Exception:
            if output_archive_path.exists():
                try:
                    output_archive_path.unlink()
                except OSError:
                    pass
            raise

        try:
            st = archive_path.stat()
            os.utime(output_archive_path, (st.st_atime, st.st_mtime))
        except OSError:
            pass


def _repack_zip(src_dir: Path, out_path: Path, compress: bool = False) -> None:
    # AVIF payloads are already heavily compressed; deflate usually saves
    # <2% while burning CPU and can even inflate the file slightly. Default
    # to STORED (no compression) and let users opt in via --zip-compress.
    compression = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
    with zipfile.ZipFile(out_path, "w", compression=compression) as zf:
        for root, dirs, files in os.walk(src_dir):
            dirs.sort()
            files.sort()
            for name in files:
                abs_path = Path(root) / name
                rel = abs_path.relative_to(src_dir)
                arcname = str(rel).replace(os.sep, "/")
                zf.write(abs_path, arcname=arcname)


def _repack_tar(src_dir: Path, out_path: Path, mode: str) -> None:
    with tarfile.open(out_path, mode) as tf:
        for root, dirs, files in os.walk(src_dir):
            dirs.sort()
            files.sort()
            for name in files:
                abs_path = Path(root) / name
                rel = abs_path.relative_to(src_dir)
                tf.add(abs_path, arcname=str(rel), recursive=False)


# ---------- CLI ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="image2avif",
        description="批量将目录或压缩包内的图片转换为 AVIF 格式。",
    )
    p.add_argument(
        "input", type=Path,
        help="输入路径:目录、压缩包或单张图片文件",
    )
    p.add_argument(
        "-o", "--output", type=Path, default=None,
        help="输出路径。默认在输入旁边生成 <input>_avif[后缀]",
    )
    p.add_argument(
        "-q", "--quality", type=int, default=75,
        help="AVIF 质量 0-100(默认 75,漫画推荐值)",
    )
    p.add_argument(
        "-w", "--max-width", type=int, default=None,
        help="图片最大宽度(像素),超过则按比例缩放;默认不限制",
    )
    p.add_argument(
        "-j", "--jobs", type=int, default=os.cpu_count() or 1,
        help=f"并行编码进程数(默认为 CPU 核心数,上限 {MAX_JOBS})",
    )
    p.add_argument(
        "-f", "--force", action="store_true",
        help="允许写入已存在且非空的输出路径",
    )
    p.add_argument(
        "--archive-format", choices=sorted(ARCHIVE_FORMATS.keys()),
        default=None,
        help=(
            "指定输出压缩包格式,会同时作用于顶层和嵌套压缩包。"
            "可选:zip / cbz / tar / tar.gz / tgz / tar.bz2 / tbz2 / "
            "tar.xz / txz / cbt。默认保持与输入一致"
        ),
    )
    p.add_argument(
        "--zip-compress", action="store_true",
        help=(
            "重打包 .zip/.cbz 时启用 DEFLATE 压缩。"
            "默认 STORED(不压缩),因为 AVIF 已高度压缩,"
            "deflate 通常只省 <2%% 却很费 CPU"
        ),
    )
    p.add_argument(
        "--max-extract-size", type=int, default=DEFAULT_MAX_EXTRACT_SIZE,
        help=(
            "压缩包头部声明的最大解压字节数,超过则拒绝解压并原样拷贝"
            f"(zip bomb 防御)。默认 {DEFAULT_MAX_EXTRACT_SIZE} "
            "(10 GiB),设为 0 关闭检查"
        ),
    )
    p.add_argument(
        "--log-file", type=Path, default=Path("image2avif.log"),
        help="日志文件路径(默认当前目录下 image2avif.log)",
    )
    p.add_argument(
        "-v", "--verbose", action="store_true",
        help="输出 DEBUG 级日志(同时写入日志文件和 stderr)",
    )
    return p


def _output_has_content(output_path: Path) -> bool:
    """True if the output path already exists and would be clobbered."""
    if not output_path.exists():
        return False
    if output_path.is_file():
        return True
    if output_path.is_dir():
        try:
            return any(output_path.iterdir())
        except OSError:
            return True
    return True  # symlink / device / unknown


def default_output(
    input_path: Path, archive_format: Optional[str] = None,
) -> Path:
    """Pick a sensible default output path based on input type."""
    if input_path.is_dir():
        return input_path.parent / f"{input_path.name}_avif"
    # Single file
    if detect_archive_type(input_path):
        if archive_format:
            # Use the requested format's suffix, stripping any recognized
            # archive suffix from the original. For unknown archive
            # extensions, fall back to Path.suffixes-based stem.
            base = _strip_archive_suffix(input_path)
            if base == input_path:
                suffixes = "".join(input_path.suffixes)
                stem = (
                    input_path.name[:-len(suffixes)] if suffixes
                    else input_path.name
                )
                base = input_path.parent / stem
            _, new_suffix = ARCHIVE_FORMATS[archive_format]
            return base.parent / f"{base.name}_avif{new_suffix}"
        # Preserve original suffixes.
        suffixes = "".join(input_path.suffixes)
        stem = input_path.name[:-len(suffixes)] if suffixes else input_path.name
        return input_path.parent / f"{stem}_avif{suffixes}"
    if is_image_file(input_path):
        target = input_path.with_suffix(".avif")
        if target == input_path:
            target = input_path.parent / f"{input_path.stem}_reencoded.avif"
        return target
    return input_path.parent / f"{input_path.name}_avif"


def setup_logging(log_file: Path, verbose: bool) -> None:
    log_file.parent.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.DEBUG)

    fh = logging.FileHandler(log_file, mode="w", encoding="utf-8")
    fh.setLevel(logging.DEBUG if verbose else logging.INFO)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(fh)

    sh = TqdmLogHandler()
    sh.setLevel(logging.DEBUG if verbose else logging.WARNING)
    sh.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    root.addHandler(sh)


def main() -> int:
    args = build_parser().parse_args()

    if not (0 <= args.quality <= 100):
        print("error: --quality must be 0-100", file=sys.stderr)
        return 2
    if args.max_width is not None and args.max_width <= 0:
        print("error: --max-width must be positive", file=sys.stderr)
        return 2

    input_path: Path = args.input.resolve()
    if not input_path.exists():
        print(f"error: input does not exist: {input_path}", file=sys.stderr)
        return 2

    output_path: Path = (
        args.output.resolve() if args.output
        else default_output(input_path, args.archive_format)
    )

    # Safety: output must not be inside input (would recurse forever)
    if input_path.is_dir():
        try:
            output_path.relative_to(input_path)
            print(
                "error: output path must not be inside input directory\n"
                f"  input:  {input_path}\n  output: {output_path}",
                file=sys.stderr,
            )
            return 2
        except ValueError:
            pass

    # Refuse to clobber an existing, non-empty output path unless --force.
    if _output_has_content(output_path) and not args.force:
        print(
            f"error: output path already exists and is not empty: {output_path}\n"
            "  re-run with --force to allow writing into it",
            file=sys.stderr,
        )
        return 2

    # Clamp --jobs to the safety cap
    requested_jobs = max(1, args.jobs)
    if requested_jobs > MAX_JOBS:
        print(
            f"warning: --jobs {requested_jobs} exceeds cap {MAX_JOBS}, using {MAX_JOBS}",
            file=sys.stderr,
        )
        requested_jobs = MAX_JOBS

    setup_logging(args.log_file.resolve(), args.verbose)

    log.info("image2avif starting")
    log.info("  input:     %s", input_path)
    log.info("  output:    %s", output_path)
    log.info("  quality:   %d", args.quality)
    log.info("  max-width: %s", args.max_width)
    log.info("  jobs:      %d", requested_jobs)

    config = Config(
        quality=args.quality,
        max_width=args.max_width,
        max_extract_size=max(0, args.max_extract_size),
        zip_compress=args.zip_compress,
        archive_format=args.archive_format,
    )
    stats = Stats()

    initial_total = count_files(input_path)
    start = time.monotonic()
    pbar = tqdm(total=initial_total, unit="file", desc="converting")

    try:
        with ProcessPoolExecutor(max_workers=requested_jobs) as pool:
            if input_path.is_dir():
                process_directory(input_path, output_path, config, pool, pbar, stats)
            elif input_path.is_file():
                archive_type = detect_archive_type(input_path)
                if archive_type:
                    stats.archives += 1
                    process_archive(
                        input_path, output_path, archive_type, config,
                        pool, pbar, stats, depth=1,
                    )
                    pbar.update(1)
                elif is_image_file(input_path):
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    fut = pool.submit(
                        convert_image,
                        str(input_path),
                        str(_avif_path(output_path)),
                        config.quality,
                        config.max_width,
                    )
                    ok, was_copied, msg = fut.result()
                    if ok:
                        if was_copied:
                            stats.copied += 1
                        else:
                            stats.converted += 1
                        log.debug(msg)
                    else:
                        stats.failed += 1
                        log.warning(msg)
                    pbar.update(1)
                else:
                    log.error("unsupported input file: %s", input_path)
                    return 2
    finally:
        pbar.close()

    elapsed = time.monotonic() - start
    summary = (
        f"done in {elapsed:.1f}s — "
        f"converted={stats.converted}, copied={stats.copied}, "
        f"archives={stats.archives}, failed={stats.failed}"
    )
    log.info(summary)
    print()
    print(summary)
    print(f"output: {output_path}")
    print(f"log:    {args.log_file.resolve()}")
    return 1 if stats.failed and stats.converted == 0 else 0


if __name__ == "__main__":
    sys.exit(main())
