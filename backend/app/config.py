"""后端环境配置模块（基于 pydantic-settings）。

合规原则：
- 全站所有核心与高阶复盘功能 100% 免费开放，严禁配置任何付费墙、VIP 档位或赞赏解限参数。
- 限流参数仅用于温和防刷保护，对所有访问者人人平等。
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """JX3Logs 后端强类型配置。"""

    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- 应用基础配置 ---
    app_env: Literal["development", "test", "production"] = Field(
        default="development",
        description="运行环境标识",
    )
    app_name: str = Field(default="JX3Logs API", description="服务名称")
    app_version: str = Field(default="0.1.0", description="服务版本号")
    log_level: str = Field(default="INFO", description="结构化日志输出级别")
    cors_allow_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:5173", "http://127.0.0.1:5173"],
        description="允许跨域访问的前端源列表",
    )

    # --- 基础设施连接配置 ---
    database_url: str = Field(
        default="postgresql+asyncpg://jx3logs:jx3logs_dev_password@localhost:5432/jx3logs",
        description="PostgreSQL 异步连接串",
    )
    redis_url: str = Field(
        default="redis://localhost:6379/0",
        description="Redis 连接串（用于 ARQ 任务队列与公平防刷限流）",
    )
    minio_endpoint: str = Field(
        default="http://localhost:9000",
        description="MinIO / S3 服务地址",
    )
    minio_root_user: str = Field(default="jx3logs_minio", description="MinIO 访问账号")
    minio_root_password: str = Field(
        default="jx3logs_minio_secret",
        description="MinIO 访问密钥",
    )
    minio_bucket: str = Field(default="jx3logs-local", description="默认对象存储桶名称")
    minio_secure: bool = Field(default=False, description="MinIO 是否启用 HTTPS")

    # --- 公平防刷限流配置（非付费墙，全局统一标准） ---
    rate_limit_enabled: bool = Field(
        default=True,
        description="是否启用基于 Redis 的温和防刷限流",
    )
    rate_limit_upload_max_file_mb: int = Field(
        default=300,
        ge=1,
        le=1024,
        description="单个日志文件允许上传的最大体积（MB，防磁盘打满）",
    )
    rate_limit_upload_per_ip_daily: int = Field(
        default=30,
        ge=1,
        description="单 IP 每日最大日志上传次数（公平防刷，不设付费解限）",
    )
    rate_limit_upload_per_ip_window_seconds: int = Field(
        default=60,
        ge=1,
        description="单 IP 短时上传限流窗口时长（秒）",
    )
    rate_limit_upload_per_ip_window_max: int = Field(
        default=5,
        ge=1,
        description="单 IP 短时窗口内最大上传次数",
    )
    rate_limit_recalc_per_ip_window_seconds: int = Field(
        default=60,
        ge=1,
        description="单 IP 模拟/重算接口限流窗口时长（秒）",
    )
    rate_limit_recalc_per_ip_window_max: int = Field(
        default=60,
        ge=1,
        description="单 IP 短时窗口内最大重算请求次数",
    )

    # --- 轻量 JWT 账号鉴权配置 ---
    jwt_secret_key: str = Field(
        default="jx3logs-dev-only-jwt-secret-change-in-production",
        description="JWT 签名密钥（生产环境必须通过环境变量覆盖）",
    )
    jwt_algorithm: str = Field(default="HS256", description="JWT 签名算法")
    jwt_access_expire_minutes: int = Field(
        default=60,
        ge=5,
        description="Access Token 有效期（分钟）",
    )
    jwt_refresh_expire_days: int = Field(
        default=14,
        ge=1,
        description="Refresh Token 有效期（天）",
    )

    # --- 本地对象存储回退与上传解压安全配置 ---
    local_storage_dir: str = Field(
        default="./data/storage",
        description="本地对象存储回退根目录（当 MinIO 未启用或本地开发测试时使用）",
    )
    use_local_storage_fallback: bool = Field(
        default=False,
        description="是否强制使用本地磁盘对象存储后端",
    )
    max_decompressed_mb: int = Field(
        default=500,
        ge=1,
        le=2048,
        description="流式解压硬上限（MB，防 Gzip/ZIP 压缩炸弹，超限熔断返回 413）",
    )

    # --- 三级存储生命周期策略 ---
    raw_log_retention_hours: int = Field(
        default=24,
        ge=1,
        description="L1 原始压缩日志保留时长（小时，解析后自动清理）",
    )
    parquet_retention_days: int = Field(
        default=30,
        ge=1,
        description="L2 Parquet 列式快照保留天数",
    )

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _parse_cors_origins(cls, value: object) -> object:
        """支持环境变量使用逗号分隔字符串配置多个 CORS 源。"""
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取进程级缓存的后端配置实例。"""
    return Settings()
