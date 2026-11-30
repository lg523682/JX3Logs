"""轻量账号认证、JWT 签发校验与资源归属防越权守卫服务。

设计原则（严格对齐 docs/03 第 2.4 节与全功能免费承诺）：
- 游客无需登录即可浏览公开报告、全站统计与上传匿名日志；
- 仅在写敏感操作（修改个人配装、管理自定义评分预设、删除自己报告、发起角色退榜隐藏）
  时强制校验登录态（未登录 401）与资源归属（越权 403）；
- 严禁记录明文密码、JWT 原文或敏感凭据至结构化日志。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.exceptions import AuthenticationError, AuthorizationError, ConflictError
from app.models.orm import (
    CharacterGearProfile,
    CharacterProfile,
    Report,
    ScoringPresetRecord,
    User,
)

_PASSWORD_HASHER = PasswordHasher()


@dataclass(frozen=True, slots=True)
class TokenPair:
    """签发的 Access / Refresh Token 组合。"""

    access_token: str
    refresh_token: str
    expires_in: int
    token_type: str = "bearer"


@dataclass(frozen=True, slots=True)
class TokenClaims:
    """解析校验后的 JWT 载荷。"""

    user_id: uuid.UUID
    role: str
    token_type: str


def hash_password(plain_password: str) -> str:
    """使用 Argon2id 生成加盐密码哈希。"""
    if len(plain_password) < 8:
        raise AuthenticationError("密码长度至少为 8 位")
    return _PASSWORD_HASHER.hash(plain_password)


def verify_password(plain_password: str, password_hash: str) -> bool:
    """恒定时间校验明文密码与 Argon2 哈希是否匹配。"""
    try:
        return bool(_PASSWORD_HASHER.verify(password_hash, plain_password))
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def create_access_token(
    user_id: uuid.UUID,
    role: str,
    settings: Settings | None = None,
) -> str:
    """签发短期 Access JWT。"""
    cfg = settings or get_settings()
    now = datetime.now(UTC)
    exp = now + timedelta(minutes=cfg.jwt_access_expire_minutes)
    payload: dict[str, object] = {
        "sub": str(user_id),
        "role": role,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    return jwt.encode(payload, cfg.jwt_secret_key, algorithm=cfg.jwt_algorithm)


def create_refresh_token(
    user_id: uuid.UUID,
    role: str,
    settings: Settings | None = None,
) -> str:
    """签发长期 Refresh JWT。"""
    cfg = settings or get_settings()
    now = datetime.now(UTC)
    exp = now + timedelta(days=cfg.jwt_refresh_expire_days)
    payload: dict[str, object] = {
        "sub": str(user_id),
        "role": role,
        "type": "refresh",
        "iat": int(now.timestamp()),
        "exp": int(exp.timestamp()),
    }
    return jwt.encode(payload, cfg.jwt_secret_key, algorithm=cfg.jwt_algorithm)


def issue_token_pair(user: User, settings: Settings | None = None) -> TokenPair:
    """为已认证用户签发 Access + Refresh 双 Token。"""
    cfg = settings or get_settings()
    return TokenPair(
        access_token=create_access_token(user.id, user.role, cfg),
        refresh_token=create_refresh_token(user.id, user.role, cfg),
        expires_in=cfg.jwt_access_expire_minutes * 60,
    )


def decode_token(
    token: str,
    *,
    expected_type: str = "access",
    settings: Settings | None = None,
) -> TokenClaims:
    """解析并校验 JWT 签名、有效期与 Token 类型。"""
    cfg = settings or get_settings()
    try:
        raw = jwt.decode(token, cfg.jwt_secret_key, algorithms=[cfg.jwt_algorithm])
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("登录态已过期，请重新登录或刷新凭证") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError("无效的身份认证凭证") from exc

    token_type = raw.get("type")
    sub = raw.get("sub")
    role = raw.get("role")
    if token_type != expected_type or not isinstance(sub, str) or not isinstance(role, str):
        raise AuthenticationError("身份认证凭证类型不匹配")

    try:
        parsed_uid = uuid.UUID(sub)
    except ValueError as exc:
        raise AuthenticationError("身份认证凭证主体格式无效") from exc

    return TokenClaims(user_id=parsed_uid, role=role, token_type=str(token_type))


async def register_user(
    session: AsyncSession,
    *,
    username: str,
    email: str,
    password: str,
    role: str = "USER",
) -> User:
    """注册新站内用户（用户名与邮箱唯一）。"""
    cleaned_username = username.strip()
    cleaned_email = email.strip().lower()
    existing_stmt = select(User).where(
        or_(User.username == cleaned_username, User.email == cleaned_email)
    )
    existing = (await session.execute(existing_stmt)).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("用户名或邮箱已被注册")

    user = User(
        username=cleaned_username,
        email=cleaned_email,
        password_hash=hash_password(password),
        role=role,
        is_active=True,
    )
    session.add(user)
    await session.flush()
    return user


async def authenticate_user(
    session: AsyncSession,
    *,
    username_or_email: str,
    password: str,
) -> User:
    """使用用户名或邮箱+密码校验登录。"""
    identifier = username_or_email.strip()
    stmt = select(User).where(or_(User.username == identifier, User.email == identifier.lower()))
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None or not user.is_active or not verify_password(password, user.password_hash):
        raise AuthenticationError("账号或密码错误")
    return user


async def get_user_by_token(
    session: AsyncSession,
    token: str,
    *,
    expected_type: str = "access",
    settings: Settings | None = None,
) -> User:
    """由 Bearer Token 还原并校验当前激活用户。"""
    claims = decode_token(token, expected_type=expected_type, settings=settings)
    stmt = select(User).where(User.id == claims.user_id)
    user = (await session.execute(stmt)).scalar_one_or_none()
    if user is None or not user.is_active:
        raise AuthenticationError("账号不存在或已停用")
    return user


async def resolve_optional_user(
    session: AsyncSession,
    authorization_header: str | None,
    *,
    settings: Settings | None = None,
) -> User | None:
    """解析可选的 Authorization 头：游客返回 None，携带无效 Token 抛出 401。"""
    if not authorization_header:
        return None
    scheme, _, token = authorization_header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise AuthenticationError("Authorization 头格式应为 Bearer <token>")
    return await get_user_by_token(
        session,
        token.strip(),
        expected_type="access",
        settings=settings,
    )


async def refresh_user_tokens(
    session: AsyncSession,
    refresh_token: str,
    *,
    settings: Settings | None = None,
) -> tuple[User, TokenPair]:
    """使用 Refresh Token 换取新的双 Token。"""
    user = await get_user_by_token(
        session,
        refresh_token,
        expected_type="refresh",
        settings=settings,
    )
    return user, issue_token_pair(user, settings=settings)


def require_authenticated_user(user: User | None) -> User:
    """强制要求登录态，游客直接抛 401。"""
    if user is None:
        raise AuthenticationError("该操作需要先登录站内账号")
    return user


def _is_admin(user: User) -> bool:
    return user.role.upper() == "ADMIN"


def assert_can_modify_character_gear(
    user: User | None,
    character: CharacterProfile,
    gear: CharacterGearProfile | None = None,
) -> User:
    """校验是否允许导入或修改指定角色的配装档案（防越权）。"""
    authed = require_authenticated_user(user)
    if _is_admin(authed):
        return authed
    if character.claim_user_id is not None and character.claim_user_id != authed.id:
        raise AuthorizationError("无权修改其他玩家已认领角色的配装信息")
    if gear is not None and gear.owner_user_id is not None and gear.owner_user_id != authed.id:
        raise AuthorizationError("无权修改他人的配装记录")
    return authed


def assert_can_modify_scoring_preset(
    user: User | None,
    preset: ScoringPresetRecord,
) -> User:
    """校验是否允许修改或删除评分预设（系统默认预设只读，私人预设仅归属人可改）。"""
    authed = require_authenticated_user(user)
    if _is_admin(authed):
        return authed
    if preset.is_system_default:
        raise AuthorizationError("系统默认评分预设为只读模板，请另存为个人自定义预设")
    if preset.owner_id != authed.id:
        raise AuthorizationError("无权修改或删除他人的评分预设")
    return authed


def assert_can_delete_report(user: User | None, report: Report) -> User:
    """校验是否允许删除指定报告（仅上传本人或管理员可删）。"""
    authed = require_authenticated_user(user)
    if _is_admin(authed):
        return authed
    if report.uploader_id is None or report.uploader_id != authed.id:
        raise AuthorizationError("无权删除他人上传或匿名归属的报告")
    return authed


def assert_can_update_opt_out(
    user: User | None,
    character: CharacterProfile,
) -> User:
    """校验是否允许变更角色 Parse 退榜隐藏状态（is_hidden_opt_out）。"""
    authed = require_authenticated_user(user)
    if _is_admin(authed):
        return authed
    if character.claim_user_id is not None and character.claim_user_id != authed.id:
        raise AuthorizationError("无权变更其他玩家已认领角色的退榜隐藏状态")
    return authed
