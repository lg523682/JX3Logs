"""流式文件解压与压缩炸弹防护底座（支持 .jcl / .csv / .gz / .zip）。

安全规范（对齐 docs/03 第 2.4 节）：
- 解压 .gz / .zip 时实时统计已解压字节数，达到硬上限（默认 500MB）立即熔断并抛出
  DecompressionLimitExceededError，防止高压缩比压缩炸弹打爆内存或磁盘。
"""

from __future__ import annotations

import gzip
import io
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol

from app.core.parser.types import DecompressionLimitExceededError

DEFAULT_MAX_DECOMPRESSED_BYTES = 500 * 1024 * 1024  # 500MB
_READ_CHUNK_SIZE = 64 * 1024  # 64KB 流式分块


class _ReadableBytesStream(Protocol):
    """兼容文件对象、GzipFile、ZipExtFile 与 BytesIO 的最小可读字节流协议。"""

    def read(self, size: int = -1, /) -> bytes: ...


class _BoundedBinaryReader(io.RawIOBase):
    """实时统计读取字节并在超限时立即熔断的包装流。"""

    def __init__(self, inner: _ReadableBytesStream, max_bytes: int) -> None:
        self._inner = inner
        self._max_bytes = max_bytes
        self._read_bytes = 0

    @property
    def bytes_read(self) -> int:
        return self._read_bytes

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        to_read = _READ_CHUNK_SIZE if size is None or size < 0 else min(size, _READ_CHUNK_SIZE)
        chunk = self._inner.read(to_read)
        if not chunk:
            return b""
        self._read_bytes += len(chunk)
        if self._read_bytes > self._max_bytes:
            raise DecompressionLimitExceededError(
                max_bytes=self._max_bytes,
                current_bytes=self._read_bytes,
            )
        return chunk

    def readinto(self, b: bytearray | memoryview) -> int:  # type: ignore[override]
        chunk = self.read(len(b))
        n = len(chunk)
        b[:n] = chunk
        return n


def _iter_bounded_text_lines(
    bounded: _BoundedBinaryReader,
    encoding: str = "utf-8-sig",
) -> Iterator[str]:
    """在既有有界读取器上流式按行解码文本并在结束时安全分离底层流。"""
    buffered = io.BufferedReader(bounded, buffer_size=_READ_CHUNK_SIZE)
    text_stream = io.TextIOWrapper(buffered, encoding=encoding, errors="replace", newline="")
    try:
        for line in text_stream:
            yield line.rstrip("\r\n")
    finally:
        text_stream.detach()
        buffered.detach()


def _iter_text_lines_from_binary(
    binary_stream: _ReadableBytesStream,
    max_bytes: int,
    encoding: str = "utf-8-sig",
) -> Iterator[str]:
    """在字节限额保护下流式按行解码文本。"""
    bounded = _BoundedBinaryReader(binary_stream, max_bytes=max_bytes)
    yield from _iter_bounded_text_lines(bounded, encoding=encoding)


def iter_named_text_streams(
    source: Path | bytes | str,
    *,
    source_name: str = "inline.jcl",
    max_decompressed_bytes: int = DEFAULT_MAX_DECOMPRESSED_BYTES,
) -> Iterator[tuple[str, Iterator[str]]]:
    """将文件路径、原始字节或文本统一展开为 `(逻辑文件名, 逐行文本迭代器)` 序列。

    自动支持：
    - 纯文本 `.jcl` / `.csv` 文件或 `str`
    - `.gz` 单文件压缩流
    - `.zip` 多文件压缩包（按成员名排序展开其中的 `.jcl` / `.csv` / `.txt` 文件）
    """
    if isinstance(source, str):
        yield source_name, iter(source.splitlines())
        return

    if isinstance(source, Path):
        resolved_name = source.name
        suffix = source.suffix.lower()
        if suffix == ".zip":
            with zipfile.ZipFile(source, mode="r") as zf:
                yield from _iter_zip_members(zf, max_decompressed_bytes=max_decompressed_bytes)
            return
        if suffix == ".gz":
            inner_name = (
                resolved_name[:-3] if resolved_name.lower().endswith(".gz") else resolved_name
            )
            with gzip.open(source, mode="rb") as gz_stream:
                yield (
                    inner_name,
                    _iter_text_lines_from_binary(gz_stream, max_bytes=max_decompressed_bytes),
                )
            return
        with source.open("rb") as raw_file:
            yield (
                resolved_name,
                _iter_text_lines_from_binary(raw_file, max_bytes=max_decompressed_bytes),
            )
        return

    # bytes 输入：依据魔数或文件名识别 zip / gz / 纯文本
    raw_bytes = source
    if raw_bytes.startswith(b"PK\x03\x04") or source_name.lower().endswith(".zip"):
        with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
            yield from _iter_zip_members(zf, max_decompressed_bytes=max_decompressed_bytes)
        return
    if raw_bytes.startswith(b"\x1f\x8b") or source_name.lower().endswith(".gz"):
        inner_name = source_name[:-3] if source_name.lower().endswith(".gz") else source_name
        with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz_stream:
            yield (
                inner_name,
                _iter_text_lines_from_binary(gz_stream, max_bytes=max_decompressed_bytes),
            )
        return

    yield (
        source_name,
        _iter_text_lines_from_binary(io.BytesIO(raw_bytes), max_bytes=max_decompressed_bytes),
    )


def _iter_zip_members(
    zf: zipfile.ZipFile,
    *,
    max_decompressed_bytes: int,
) -> Iterator[tuple[str, Iterator[str]]]:
    """在跨成员总解压字节上限保护下逐个流式展开 ZIP 内的日志文件。"""
    remaining_budget = max_decompressed_bytes
    members = sorted(
        (info for info in zf.infolist() if not info.is_dir()),
        key=lambda item: item.filename,
    )
    for info in members:
        lower_name = info.filename.lower()
        if not lower_name.endswith((".jcl", ".csv", ".txt", ".log")):
            continue
        if info.file_size > remaining_budget:
            raise DecompressionLimitExceededError(
                max_bytes=max_decompressed_bytes,
                current_bytes=max_decompressed_bytes - remaining_budget + info.file_size,
            )
        with zf.open(info, mode="r") as member_stream:
            bounded = _BoundedBinaryReader(member_stream, max_bytes=remaining_budget)
            yield Path(info.filename).name, _iter_bounded_text_lines(bounded)
            remaining_budget = max(0, remaining_budget - bounded.bytes_read)
