"""后端核心 Pydantic v2 请求与响应 Schemas。"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class UserPublic(BaseModel):
    """公开用户信息响应模型（严禁返回 password_hash）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    username: str
    email: str
    role: Literal["USER", "ADMIN"]
    is_active: bool
    created_at: datetime


class TokenPair(BaseModel):
    """JWT 登录与刷新令牌对。"""

    access_token: str = Field(description="短期访问令牌")
    refresh_token: str = Field(description="长期刷新令牌")
    token_type: Literal["bearer"] = "bearer"
    expires_in_seconds: int = Field(description="Access Token 剩余有效秒数")


class SiteSupportMetaResponse(BaseModel):
    """小站月度服务器账单与纯纪念鸣谢墙公示模型。"""

    model_config = ConfigDict(from_attributes=True)

    month_label: str
    monthly_server_cost_cny: float
    monthly_support_received_cny: float
    cost_breakdown: list[dict[str, object]]
    supporter_wall: list[dict[str, object]]
    notice_text: str
    updated_at: datetime
