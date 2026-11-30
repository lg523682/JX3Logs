"""统一对象存储抽象（MinIO/S3 与本地磁盘双后端）及流式防压缩炸弹安全校验。

安全与成本策略（对齐 docs/03 第 2.4 节与三级存储降本策略）：
- L1：原始压缩日志（raw/{report_id}/{filename}），解析后 24 小时冷清理；
- L2：Parquet 列式帧快照（parquet/{report_id}/{fight_id}.parquet），保留 30 天；
- 上传或读取 .gz / .zip 压缩流时强制按 64KB 块流式统计解压后字节数，达到硬上限
  （默认 500MB）立即熔断并抛出 HTTP 413 PayloadTooLargeError，绝不撑爆内存。
"""

from __future__ import annotations

import asyncio
import gzip
import io
import re
import uuid
import zipfile
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse

from app.config import Settings, get_settings
from app.exceptions import NotFoundError, PayloadTooLargeError

_STREAM_CHUNK_SIZE = 64 * 1024  # 64KB 恒定内存块
_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._\-\u4e00-\u9fff]+")


class ObjectStorageBackend(Protocol):
    """统一对象存储后端异步协议。"""

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str: ...

    async def get_bytes(self, key: str) -> bytes: ...

    async def exists(self, key: str) -> bool: ...

    async def delete_object(self, key: str) -> bool: ...

    async def list_keys(self, prefix: str = "") -> list[str]: ...


def sanitize_object_key(key: str) -> str:
    """规范化对象键并阻断路径穿越攻击。"""
    normalized = key.replace("\\", "/").lstrip("/")
    parts = [part for part in normalized.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        raise ValueError(f"非法的对象存储键：{key!r}")
    return "/".join(parts)


def sanitize_filename(filename: str) -> str:
    """清洗上传文件名，仅保留安全字符并限制长度。"""
    base = Path(filename).name.strip() or "upload.jcl"
    cleaned = _SAFE_FILENAME_RE.sub("_", base)
    return cleaned[:128] or "upload.jcl"


def validate_decompressed_size(
    raw_bytes: bytes,
    *,
    filename: str = "upload.jcl",
    max_decompressed_bytes: int,
) -> int:
    """流式校验原始文本 / Gzip / ZIP 的解压后总字节数，超限立即熔断抛 HTTP 413。

    注意：不会把解压内容保留在内存中，峰值内存恒定在 ~64KB 级别。
    """
    if max_decompressed_bytes <= 0:
        raise ValueError("max_decompressed_bytes 必须为正整数")

    total_read = 0
    lower_name = filename.lower()

    # 1. ZIP 压缩包：先校验包头声明体积，再流式逐块校验实际解压体积（防伪造包头）
    if raw_bytes.startswith(b"PK\x03\x04") or lower_name.endswith(".zip"):
        try:
            with zipfile.ZipFile(io.BytesIO(raw_bytes), mode="r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if total_read + info.file_size > max_decompressed_bytes:
                        raise PayloadTooLargeError(
                            message=(
                                f"ZIP 压缩包解压体积超过安全上限 "
                                f"({max_decompressed_bytes // (1024 * 1024)}MB)，已熔断拦截"
                            ),
                            max_bytes=max_decompressed_bytes,
                        )
                    with zf.open(info, mode="r") as member_stream:
                        while True:
                            chunk = member_stream.read(_STREAM_CHUNK_SIZE)
                            if not chunk:
                                break
                            total_read += len(chunk)
                            if total_read > max_decompressed_bytes:
                                raise PayloadTooLargeError(
                                    message=(
                                        f"ZIP 压缩流解压后超出安全上限 "
                                        f"({max_decompressed_bytes // (1024 * 1024)}MB)，已熔断拦截"
                                    ),
                                    max_bytes=max_decompressed_bytes,
                                )
        except zipfile.BadZipFile as exc:
            raise ValueError("上传的 ZIP 压缩包已损坏或格式无效") from exc
        return total_read

    # 2. Gzip 压缩流：恒定 64KB 块流式读取并计数，防高压缩比 Gzip 炸弹
    if raw_bytes.startswith(b"\x1f\x8b") or lower_name.endswith(".gz"):
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gz_stream:
                while True:
                    chunk = gz_stream.read(_STREAM_CHUNK_SIZE)
                    if not chunk:
                        break
                    total_read += len(chunk)
                    if total_read > max_decompressed_bytes:
                        raise PayloadTooLargeError(
                            message=(
                                f"Gzip 压缩流解压后超出安全上限 "
                                f"({max_decompressed_bytes // (1024 * 1024)}MB)，已熔断拦截"
                            ),
                            max_bytes=max_decompressed_bytes,
                        )
        except (OSError, EOFError) as exc:
            raise ValueError("上传的 Gzip 压缩文件已损坏或格式无效") from exc
        return total_read

    # 3. 纯文本 / 未压缩文件
    total_read = len(raw_bytes)
    if total_read > max_decompressed_bytes:
        limit_mb = max_decompressed_bytes // (1024 * 1024)
        raise PayloadTooLargeError(
            message=f"上传文件体积超出安全上限 ({limit_mb}MB)，已熔断拦截",
            max_bytes=max_decompressed_bytes,
        )
    return total_read


class LocalDiskStorage:
    """本地磁盘对象存储实现（开发、单测与无 MinIO 场景的可靠回退）。"""

    def __init__(self, root_dir: Path | str) -> None:
        self._root = Path(root_dir).resolve()
        self._root.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self._root

    def _resolve_path(self, key: str) -> Path:
        safe_key = sanitize_object_key(key)
        target = (self._root / safe_key).resolve()
        if not target.is_relative_to(self._root):
            raise ValueError(f"对象存储路径越界：{key!r}")
        return target

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        _ = content_type
        safe_key = sanitize_object_key(key)
        target = self._resolve_path(safe_key)

        def _write() -> None:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

        await asyncio.to_thread(_write)
        return safe_key

    async def get_bytes(self, key: str) -> bytes:
        target = self._resolve_path(key)

        def _read() -> bytes:
            if not target.is_file():
                raise NotFoundError(f"对象不存在：{key}")
            return target.read_bytes()

        return await asyncio.to_thread(_read)

    async def exists(self, key: str) -> bool:
        target = self._resolve_path(key)
        return await asyncio.to_thread(target.is_file)

    async def delete_object(self, key: str) -> bool:
        target = self._resolve_path(key)

        def _delete() -> bool:
            if not target.is_file():
                return False
            target.unlink()
            return True

        return await asyncio.to_thread(_delete)

    async def list_keys(self, prefix: str = "") -> list[str]:
        normalized_prefix = prefix.replace("\\", "/").lstrip("/")

        def _scan() -> list[str]:
            results: list[str] = []
            for path in self._root.rglob("*"):
                if path.is_file():
                    rel = path.relative_to(self._root).as_posix()
                    if not normalized_prefix or rel.startswith(normalized_prefix):
                        results.append(rel)
            results.sort()
            return results

        return await asyncio.to_thread(_scan)


class MinioObjectStorage:
    """基于官方 MinIO Python SDK 的 S3 兼容对象存储实现。"""

    def __init__(
        self,
        *,
        endpoint: str,
        access_key: str,
        secret_key: str,
        bucket: str,
        secure: bool = False,
    ) -> None:
        from minio import Minio

        parsed = urlparse(endpoint) if "://" in endpoint else None
        host_endpoint = parsed.netloc if parsed and parsed.netloc else endpoint
        resolved_secure = (parsed.scheme == "https") if parsed and parsed.scheme else secure

        self._bucket = bucket
        self._client = Minio(
            host_endpoint,
            access_key=access_key,
            secret_key=secret_key,
            secure=resolved_secure,
        )
        self._bucket_ready = False

    def _ensure_bucket_sync(self) -> None:
        if not self._bucket_ready:
            if not self._client.bucket_exists(self._bucket):
                self._client.make_bucket(self._bucket)
            self._bucket_ready = True

    async def put_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        safe_key = sanitize_object_key(key)

        def _put() -> None:
            self._ensure_bucket_sync()
            self._client.put_object(
                self._bucket,
                safe_key,
                io.BytesIO(data),
                length=len(data),
                content_type=content_type,
            )

        await asyncio.to_thread(_put)
        return safe_key

    async def get_bytes(self, key: str) -> bytes:
        from minio.error import S3Error

        safe_key = sanitize_object_key(key)

        def _get() -> bytes:
            self._ensure_bucket_sync()
            response = None
            try:
                response = self._client.get_object(self._bucket, safe_key)
                return bytes(response.read())
            except S3Error as exc:
                if exc.code in {"NoSuchKey", "NoSuchObject"}:
                    raise NotFoundError(f"对象不存在：{safe_key}") from exc
                raise
            finally:
                if response is not None:
                    response.close()
                    response.release_conn()

        return await asyncio.to_thread(_get)

    async def exists(self, key: str) -> bool:
        from minio.error import S3Error

        safe_key = sanitize_object_key(key)

        def _stat() -> bool:
            self._ensure_bucket_sync()
            try:
                self._client.stat_object(self._bucket, safe_key)
                return True
            except S3Error as exc:
                if exc.code in {"NoSuchKey", "NoSuchObject"}:
                    return False
                raise

        return await asyncio.to_thread(_stat)

    async def delete_object(self, key: str) -> bool:
        safe_key = sanitize_object_key(key)
        existed = await self.exists(safe_key)
        if not existed:
            return False

        def _remove() -> None:
            self._ensure_bucket_sync()
            self._client.remove_object(self._bucket, safe_key)

        await asyncio.to_thread(_remove)
        return True

    async def list_keys(self, prefix: str = "") -> list[str]:
        normalized_prefix = prefix.replace("\\", "/").lstrip("/")

        def _list() -> list[str]:
            self._ensure_bucket_sync()
            objs = self._client.list_objects(self._bucket, prefix=normalized_prefix, recursive=True)
            keys = [obj.object_name for obj in objs if obj.object_name]
            keys.sort()
            return keys

        return await asyncio.to_thread(_list)


def build_storage(settings: Settings | None = None) -> ObjectStorageBackend:
    """根据运行配置构建 MinIO 或本地磁盘对象存储实例。"""
    cfg = settings or get_settings()
    if cfg.use_local_storage_fallback or cfg.app_env == "test":
        return LocalDiskStorage(cfg.local_storage_dir)
    return MinioObjectStorage(
        endpoint=cfg.minio_endpoint,
        access_key=cfg.minio_root_user,
        secret_key=cfg.minio_root_password,
        bucket=cfg.minio_bucket,
        secure=cfg.minio_secure,
    )


def build_raw_log_key(report_id: uuid.UUID, filename: str) -> str:
    """生成 L1 原始压缩日志对象键。"""
    return f"raw/{report_id}/{sanitize_filename(filename)}"


def build_parquet_key(report_id: uuid.UUID, fight_id: uuid.UUID) -> str:
    """生成 L2 Parquet 帧快照对象键。"""
    return f"parquet/{report_id}/{fight_id}.parquet"


async def store_raw_upload(
    storage: ObjectStorageBackend,
    *,
    report_id: uuid.UUID,
    filename: str,
    raw_bytes: bytes,
    settings: Settings | None = None,
    max_upload_bytes: int | None = None,
    max_decompressed_bytes: int | None = None,
) -> tuple[str, int]:
    """校验上传体积与流式解压炸弹上限后，将原始日志写入 L1 对象存储。

    返回 `(object_key, verified_decompressed_bytes)`。
    """
    cfg = settings or get_settings()
    upload_limit = (
        max_upload_bytes
        if max_upload_bytes is not None
        else cfg.rate_limit_upload_max_file_mb * 1024 * 1024
    )
    if len(raw_bytes) > upload_limit:
        raise PayloadTooLargeError(
            message=f"单文件上传体积超出上限 ({upload_limit // (1024 * 1024)}MB)",
            max_bytes=upload_limit,
        )

    decompress_limit = (
        max_decompressed_bytes
        if max_decompressed_bytes is not None
        else cfg.max_decompressed_mb * 1024 * 1024
    )
    decompressed_size = validate_decompressed_size(
        raw_bytes,
        filename=filename,
        max_decompressed_bytes=decompress_limit,
    )

    object_key = build_raw_log_key(report_id, filename)
    stored_key = await storage.put_bytes(
        object_key,
        raw_bytes,
        content_type="application/octet-stream",
    )
    return stored_key, decompressed_size
