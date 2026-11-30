"""Parquet (Zstd) 列式快照读写模块（严格对齐文档 5.1 节 15 列定义）。"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import polars as pl

from app.core.parser.types import CANONICAL_COLUMNS, CANONICAL_SCHEMA


def empty_canonical_dataframe() -> pl.DataFrame:
    """构造空的 15 列标准事件 Polars DataFrame。"""
    return pl.DataFrame(schema=CANONICAL_SCHEMA)


def ensure_canonical_dataframe(df: pl.DataFrame) -> pl.DataFrame:
    """校验并强制对齐 Canonical Event Table 的 15 列顺序与精确列类型。"""
    missing = [col for col in CANONICAL_COLUMNS if col not in df.columns]
    if missing:
        raise ValueError(f"事件表缺少必要列: {missing}")

    cast_exprs = [pl.col(col).cast(dtype) for col, dtype in CANONICAL_SCHEMA.items()]
    return df.select(cast_exprs)


def write_fight_snapshot(
    events: pl.DataFrame,
    output_path: Path | str,
    *,
    compression_level: int = 3,
) -> Path:
    """将单场战斗标准事件表以 Zstd 压缩写入 Parquet 快照文件。"""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    canonical_df = ensure_canonical_dataframe(events)
    canonical_df.write_parquet(
        target,
        compression="zstd",
        compression_level=compression_level,
        statistics=True,
    )
    return target


def read_fight_snapshot(
    snapshot_path: Path | str,
    *,
    columns: Sequence[str] | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> pl.DataFrame:
    """基于 Polars scan_parquet 按列裁剪与时间切片亚秒级读取战斗快照。"""
    target = Path(snapshot_path)
    if not target.is_file():
        raise FileNotFoundError(f"未找到 Parquet 战斗快照文件: {target}")

    lazy_frame = pl.scan_parquet(target)
    if start_ms is not None:
        lazy_frame = lazy_frame.filter(pl.col("ts_ms") >= start_ms)
    if end_ms is not None:
        lazy_frame = lazy_frame.filter(pl.col("ts_ms") <= end_ms)

    if columns is not None:
        invalid = [col for col in columns if col not in CANONICAL_SCHEMA]
        if invalid:
            raise ValueError(f"请求读取未知列名: {invalid}")
        lazy_frame = lazy_frame.select([pl.col(col).cast(CANONICAL_SCHEMA[col]) for col in columns])
        return lazy_frame.collect()

    collected = lazy_frame.collect()
    return ensure_canonical_dataframe(collected)
