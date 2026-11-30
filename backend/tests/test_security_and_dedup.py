"""Step 08 强制安全、鉴权、防压缩炸弹、同场去重、限流 429 与冷清理门禁测试。"""

from __future__ import annotations

import gzip
import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings
from app.core.metadata import load_patch_metadata
from app.exceptions import (
    AuthenticationError,
    AuthorizationError,
    PayloadTooLargeError,
)
from app.main import create_app
from app.models import (
    Base,
    CharacterGearProfile,
    CharacterProfile,
    DeathRecordRow,
    Fight,
    FightParticipant,
    ParseBucket,
    Report,
    ScoringPresetRecord,
    TankOtEventRow,
)
from app.services import (
    FairRateLimiter,
    InMemoryCounterStore,
    LocalDiskStorage,
    ReportAnonymizer,
    assert_can_delete_report,
    assert_can_modify_character_gear,
    assert_can_modify_scoring_preset,
    assert_can_update_opt_out,
    assert_no_real_names_leaked,
    authenticate_user,
    decode_token,
    issue_token_pair,
    refresh_user_tokens,
    register_user,
    resolve_optional_user,
    store_raw_upload,
    validate_decompressed_size,
)
from app.workers import (
    ParseProgressEvent,
    process_report_job,
    run_cold_storage_cleanup,
)
from tests.fixtures.synthetic_jcl import (
    generate_scenario_b_25man_kill,
    generate_scenario_c_multi_pull,
)

PATCH_VERSION = "2026_s2_v130"


@pytest_asyncio.fixture
async def db_session(tmp_path: Path) -> AsyncIterator[AsyncSession]:
    """为每个异步测试构建独立的内存/临时 SQLite 异步数据库并创建全部 ORM 表。"""
    db_file = tmp_path / "test_step08.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    async with factory() as session:
        yield session
    await engine.dispose()


def _test_settings(tmp_path: Path, *, max_decompressed_mb: int = 500) -> Settings:
    return Settings(
        app_env="test",
        database_url=f"sqlite+aiosqlite:///{(tmp_path / 'cfg.db').as_posix()}",
        local_storage_dir=(tmp_path / "storage").as_posix(),
        use_local_storage_fallback=True,
        max_decompressed_mb=max_decompressed_mb,
        jwt_secret_key="step08-unit-test-jwt-secret-key-at-least-32-bytes",
        rate_limit_enabled=True,
        rate_limit_upload_per_ip_window_seconds=60,
        rate_limit_upload_per_ip_window_max=2,
        rate_limit_upload_per_ip_daily=10,
    )


@pytest.mark.asyncio
async def test_server_side_anonymization_zero_real_name_leak(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """门禁 1：断言真·服务端脱敏后的嵌套 JSON 响应中完全不存在任何原始玩家名子串。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    real_names = [p.name for p in sc_b.actors]
    assert len(real_names) >= 20

    storage = LocalDiskStorage(tmp_path / "storage")
    cfg = _test_settings(tmp_path)

    report = Report(
        title="25人英雄洛阳之战测试报告",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        default_anonymous=True,
        anon_share_token=uuid.uuid4().hex,
        status="QUEUED",
    )
    db_session.add(report)
    await db_session.flush()

    raw_bytes = gzip.compress(sc_b.jcl_text.encode("utf-8"))
    raw_key, _ = await store_raw_upload(
        storage,
        report_id=report.id,
        filename="luoyang_boss1.jcl.gz",
        raw_bytes=raw_bytes,
        settings=cfg,
    )
    report.raw_oss_key = raw_key
    await db_session.flush()

    await process_report_job(db_session, storage, report_id=report.id, settings=cfg)

    fight = (
        await db_session.execute(select(Fight).where(Fight.report_id == report.id))
    ).scalar_one()
    participants = list(
        (
            await db_session.execute(
                select(FightParticipant).where(FightParticipant.fight_id == fight.id)
            )
        )
        .scalars()
        .all()
    )
    deaths = list(
        (
            await db_session.execute(
                select(DeathRecordRow).where(DeathRecordRow.fight_id == fight.id)
            )
        )
        .scalars()
        .all()
    )
    ots = list(
        (
            await db_session.execute(
                select(TankOtEventRow).where(TankOtEventRow.fight_id == fight.id)
            )
        )
        .scalars()
        .all()
    )

    # 先验证 Fight.text_report_cache["anon"] 自身已零泄露
    anon_cached_text = str(fight.text_report_cache.get("anon", ""))
    assert anon_cached_text
    assert_no_real_names_leaked({"text": anon_cached_text}, real_names)

    # 构造包含多层嵌套结构（含真实姓名、区服、帮会、死亡流水、文字战报、字典键）的完整 API 响应
    anonymizer = ReportAnonymizer.from_mapping({p.player_name: p.anon_label for p in participants})
    raw_nested_response: dict[str, object] = {
        "report_id": str(report.id),
        "team_name": "长安城开荒一团",
        "text_report": fight.text_report_cache["real"],
        "participants": [
            {
                "player_name": p.player_name,
                "server_name": p.server_name or "梦江南",
                "guild_name": "测试帮会",
                "raw_player_id": p.raw_player_id,
                "character_id": str(p.character_id),
                "rdps": p.rdps,
                "score_breakdown": p.score_breakdown,
            }
            for p in participants
        ],
        "deaths": [
            {
                "player_name": d.player_name,
                "killing_skill": d.killing_skill,
                "recap_events": d.recap_events,
                "note": f"首死成员 {d.player_name} 在高压窗口承伤倒下",
            }
            for d in deaths
        ],
        "tank_ot": [
            {
                "victim_name": o.victim_name,
                "expected_tank": o.expected_tank,
            }
            for o in ots
        ],
        "by_name_score_map": {p.player_name: p.weighted_score for p in participants},
    }

    anonymized = anonymizer.anonymize_payload(raw_nested_response)
    assert isinstance(anonymized, dict)

    # 核心强断言：序列化后的 JSON 文本中完全不存在任何原始玩家名子串
    assert_no_real_names_leaked(anonymized, real_names)
    serialized = json.dumps(anonymized, ensure_ascii=False)
    assert "长安城开荒一团" not in serialized
    assert "测试帮会" not in serialized
    assert "梦江南" not in serialized

    anon_participants = anonymized["participants"]
    assert isinstance(anon_participants, list) and len(anon_participants) == len(participants)
    first_p = anon_participants[0]
    assert isinstance(first_p, dict)
    assert first_p["server_name"] == ""
    assert first_p["guild_name"] == ""
    assert first_p["raw_player_id"] == 0
    assert first_p["character_id"] is None
    assert "#" in str(first_p["player_name"])


@pytest.mark.asyncio
async def test_jwt_auth_and_resource_ownership_guards_401_403(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """门禁 2：验证 JWT 登录刷新及未登录(401)/非资源拥有者(403)对敏感写操作的严格拦截。"""
    cfg = _test_settings(tmp_path)

    alice = await register_user(
        db_session,
        username="alice_jx3",
        email="alice@example.com",
        password="StrongPassword123!",
    )
    bob = await register_user(
        db_session,
        username="bob_jx3",
        email="bob@example.com",
        password="StrongPassword456!",
    )
    admin = await register_user(
        db_session,
        username="admin_jx3",
        email="admin@example.com",
        password="AdminPassword789!",
        role="ADMIN",
    )

    # 登录校验与 Token 签发/刷新
    authed_alice = await authenticate_user(
        db_session, username_or_email="alice@example.com", password="StrongPassword123!"
    )
    assert authed_alice.id == alice.id

    with pytest.raises(AuthenticationError) as bad_pwd:
        await authenticate_user(
            db_session, username_or_email="alice_jx3", password="WrongPassword!"
        )
    assert bad_pwd.value.http_status == 401

    pair = issue_token_pair(alice, settings=cfg)
    claims = decode_token(pair.access_token, expected_type="access", settings=cfg)
    assert claims.user_id == alice.id

    # Access Token 不能拿来当 Refresh Token 用
    with pytest.raises(AuthenticationError):
        decode_token(pair.access_token, expected_type="refresh", settings=cfg)

    refreshed_user, new_pair = await refresh_user_tokens(
        db_session, pair.refresh_token, settings=cfg
    )
    assert refreshed_user.id == alice.id
    assert new_pair.access_token

    # 可选鉴权：游客返回 None，Bearer 合法返回用户，畸形头抛 401
    assert await resolve_optional_user(db_session, None, settings=cfg) is None
    resolved = await resolve_optional_user(
        db_session, f"Bearer {new_pair.access_token}", settings=cfg
    )
    assert resolved is not None and resolved.id == alice.id
    with pytest.raises(AuthenticationError):
        await resolve_optional_user(db_session, "Basic invalid", settings=cfg)

    # 准备受保护资源：Alice 已认领角色 + 配装、系统默认预设、Alice 个人预设、Alice 报告
    alice_char = CharacterProfile(
        server_name="梦江南",
        character_name="花间清影",
        main_kungfu_id=10021,
        claim_user_id=alice.id,
    )
    db_session.add(alice_char)
    await db_session.flush()

    alice_gear = CharacterGearProfile(
        character_id=alice_char.id,
        owner_user_id=alice.id,
        patch_version=PATCH_VERSION,
        kungfu_id=10021,
        gear_score=310000,
    )
    system_preset = ScoringPresetRecord(
        owner_id=None,
        preset_key="official_default",
        name="官方默认评分",
        role="ALL",
        is_system_default=True,
    )
    alice_preset = ScoringPresetRecord(
        owner_id=alice.id,
        preset_key="alice_custom",
        name="团长开荒偏好",
        role="DPS",
        is_system_default=False,
    )
    alice_report = Report(
        uploader_id=alice.id,
        title="Alice 的团本报告",
        patch_version=PATCH_VERSION,
        raid_id=202601,
    )
    db_session.add_all([alice_gear, system_preset, alice_preset, alice_report])
    await db_session.flush()

    # 1) 未登录游客（None）全部返回 401
    unauthed_ops: list[Callable[[], object]] = [
        lambda: assert_can_modify_character_gear(None, alice_char, alice_gear),
        lambda: assert_can_modify_scoring_preset(None, alice_preset),
        lambda: assert_can_modify_scoring_preset(None, system_preset),
        lambda: assert_can_delete_report(None, alice_report),
        lambda: assert_can_update_opt_out(None, alice_char),
    ]
    for fn in unauthed_ops:
        with pytest.raises(AuthenticationError) as exc_401:
            fn()
        assert exc_401.value.http_status == 401

    # 2) 非拥有者 Bob 全部返回 403
    bob_ops: list[Callable[[], object]] = [
        lambda: assert_can_modify_character_gear(bob, alice_char, alice_gear),
        lambda: assert_can_modify_scoring_preset(bob, alice_preset),
        lambda: assert_can_modify_scoring_preset(bob, system_preset),
        lambda: assert_can_delete_report(bob, alice_report),
        lambda: assert_can_update_opt_out(bob, alice_char),
    ]
    for fn in bob_ops:
        with pytest.raises(AuthorizationError) as exc_403:
            fn()
        assert exc_403.value.http_status == 403

    # 3) Alice 修改系统只读预设也返回 403，修改自己资源全部放行
    with pytest.raises(AuthorizationError) as sys_403:
        assert_can_modify_scoring_preset(alice, system_preset)
    assert sys_403.value.http_status == 403

    assert assert_can_modify_character_gear(alice, alice_char, alice_gear).id == alice.id
    assert assert_can_modify_scoring_preset(alice, alice_preset).id == alice.id
    assert assert_can_delete_report(alice, alice_report).id == alice.id
    assert assert_can_update_opt_out(alice, alice_char).id == alice.id

    # 4) 管理员 Admin 全部放行
    assert assert_can_modify_scoring_preset(admin, system_preset).id == admin.id
    assert assert_can_delete_report(admin, alice_report).id == admin.id


@pytest.mark.asyncio
async def test_gzip_and_zip_bomb_circuit_breaker_413(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """门禁 3：断言超限 Gzip / ZIP 压缩炸弹在流式解压时立即触发 HTTP 413 熔断不撑爆内存。"""
    # 构造高压缩比 Gzip 炸弹：5MB 重复字节压缩后仅约 5KB
    raw_bomb_payload = b"A" * (5 * 1024 * 1024)
    gzip_bomb = gzip.compress(raw_bomb_payload, compresslevel=9)
    assert len(gzip_bomb) < 50 * 1024  # 压缩比 > 100x

    # 构造 ZIP 炸弹：内含 5MB 重复日志
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.jcl", raw_bomb_payload)
    zip_bomb = zip_buf.getvalue()

    limit_1mb = 1 * 1024 * 1024

    with pytest.raises(PayloadTooLargeError) as gz_err:
        validate_decompressed_size(
            gzip_bomb, filename="bomb.jcl.gz", max_decompressed_bytes=limit_1mb
        )
    assert gz_err.value.http_status == 413
    assert gz_err.value.code == "PAYLOAD_TOO_LARGE"

    with pytest.raises(PayloadTooLargeError) as zip_err:
        validate_decompressed_size(zip_bomb, filename="bomb.zip", max_decompressed_bytes=limit_1mb)
    assert zip_err.value.http_status == 413

    storage = LocalDiskStorage(tmp_path / "storage")
    cfg = _test_settings(tmp_path, max_decompressed_mb=1)
    report_id = uuid.uuid4()

    with pytest.raises(PayloadTooLargeError) as upload_err:
        await store_raw_upload(
            storage,
            report_id=report_id,
            filename="bomb.jcl.gz",
            raw_bytes=gzip_bomb,
            settings=cfg,
        )
    assert upload_err.value.http_status == 413
    # 被熔断的炸弹不得落盘残留
    assert await storage.list_keys() == []

    # 二次兜底测试：即使恶意包被直接写入存储，Worker 解析也会触发 413 并将报告置 FAILED
    poisoned_key = await storage.put_bytes(f"raw/{report_id}/poison.jcl.gz", gzip_bomb)
    poisoned_report = Report(
        id=report_id,
        title="炸弹兜底测试",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        raw_oss_key=poisoned_key,
        status="QUEUED",
    )
    db_session.add(poisoned_report)
    await db_session.flush()

    with pytest.raises(PayloadTooLargeError) as worker_err:
        await process_report_job(db_session, storage, report_id=report_id, settings=cfg)
    assert worker_err.value.http_status == 413
    assert poisoned_report.status == "FAILED"
    assert poisoned_report.error_summary is not None


@pytest.mark.asyncio
async def test_duplicate_fight_fingerprint_dedup_and_parse_bucket_guard(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """门禁 4：断言同场战斗重复上传命中 fight_fingerprint 去重且 Parse 桶与击杀数不重复增加。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    raw_bytes = gzip.compress(sc_b.jcl_text.encode("utf-8"))

    storage = LocalDiskStorage(tmp_path / "storage")
    cfg = _test_settings(tmp_path)

    # --- 第 1 次上传（团长上传） ---
    report_1 = Report(
        title="英雄洛阳之战-团长视角",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        status="QUEUED",
    )
    db_session.add(report_1)
    await db_session.flush()
    key_1, _ = await store_raw_upload(
        storage,
        report_id=report_1.id,
        filename="boss1_leader.jcl.gz",
        raw_bytes=raw_bytes,
        settings=cfg,
    )
    report_1.raw_oss_key = key_1
    await db_session.flush()

    events_log: list[ParseProgressEvent] = []

    async def _collect_progress(ev: ParseProgressEvent) -> None:
        events_log.append(ev)

    summary_1 = await process_report_job(
        db_session,
        storage,
        report_id=report_1.id,
        settings=cfg,
        progress_cb=_collect_progress,
    )
    assert summary_1.status == "COMPLETED"
    assert summary_1.total_fights == 1
    assert summary_1.duplicate_fights == 0
    assert summary_1.new_unique_kills == 1
    assert [e.stage for e in events_log[:2]] == ["DOWNLOADING", "PARSING"]
    assert events_log[-1].stage == "COMPLETED"
    assert events_log[-1].progress_pct == 100

    fight_1 = (
        await db_session.execute(select(Fight).where(Fight.report_id == report_1.id))
    ).scalar_one()
    assert fight_1.is_duplicate is False
    assert fight_1.duplicate_of_fight_id is None

    buckets_after_1 = list((await db_session.execute(select(ParseBucket))).scalars().all())
    total_bucket_samples_1 = sum(b.sample_count for b in buckets_after_1)
    assert total_bucket_samples_1 == len(sc_b.actors)

    chars_after_1 = list((await db_session.execute(select(CharacterProfile))).scalars().all())
    kills_after_1 = {c.character_name: c.total_kills for c in chars_after_1}
    assert all(k == 1 for k in kills_after_1.values())

    # --- 第 2 次上传（同团另一团员重复上传同一场战斗） ---
    report_2 = Report(
        title="英雄洛阳之战-团员重复视角",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        status="QUEUED",
    )
    db_session.add(report_2)
    await db_session.flush()
    key_2, _ = await store_raw_upload(
        storage,
        report_id=report_2.id,
        filename="boss1_member.jcl.gz",
        raw_bytes=raw_bytes,
        settings=cfg,
    )
    report_2.raw_oss_key = key_2
    await db_session.flush()

    summary_2 = await process_report_job(
        db_session,
        storage,
        report_id=report_2.id,
        settings=cfg,
    )
    assert summary_2.status == "COMPLETED"
    assert summary_2.total_fights == 1
    assert summary_2.duplicate_fights == 1
    assert summary_2.new_unique_kills == 0

    fight_2 = (
        await db_session.execute(select(Fight).where(Fight.report_id == report_2.id))
    ).scalar_one()
    assert fight_2.fight_fingerprint == fight_1.fight_fingerprint
    assert fight_2.is_duplicate is True
    assert fight_2.duplicate_of_fight_id == fight_1.id

    # 强制断言：Parse 桶总样本数与角色总击杀数完全不重复增加
    buckets_after_2 = list((await db_session.execute(select(ParseBucket))).scalars().all())
    total_bucket_samples_2 = sum(b.sample_count for b in buckets_after_2)
    assert total_bucket_samples_2 == total_bucket_samples_1

    chars_after_2 = list((await db_session.execute(select(CharacterProfile))).scalars().all())
    kills_after_2 = {c.character_name: c.total_kills for c in chars_after_2}
    assert kills_after_2 == kills_after_1


@pytest.mark.asyncio
async def test_fair_rate_limit_returns_standard_429_http_response(tmp_path: Path) -> None:
    """门禁 5：断言触发防刷限流阈值时返回规范 HTTP 429 与 Retry-After 响应头。"""
    cfg = _test_settings(tmp_path)
    app = create_app(cfg)
    limiter = FairRateLimiter(settings=cfg, redis_client=InMemoryCounterStore())

    @app.post("/_test/rate-limited-upload")
    async def _rate_limited_endpoint() -> dict[str, bool]:
        await limiter.check_upload_quota("198.51.100.42")
        return {"ok": True}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        r1 = await client.post("/_test/rate-limited-upload")
        r2 = await client.post("/_test/rate-limited-upload")
        r3 = await client.post("/_test/rate-limited-upload")

    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 429
    body = r3.json()
    assert body["error"]["code"] == "RATE_LIMIT_EXCEEDED"
    assert int(r3.headers["Retry-After"]) > 0


@pytest.mark.asyncio
async def test_three_tier_cold_storage_cleanup_worker(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """补充验证：三级存储冷清理（24h 删 L1 原始日志、30d 删 L2 Parquet、永久保留 L3 摘要）。"""
    storage = LocalDiskStorage(tmp_path / "storage")
    cfg = _test_settings(tmp_path)
    now = datetime.now(UTC)

    old_report = Report(
        title="25小时前已完成报告",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        status="COMPLETED",
        created_at=now - timedelta(hours=25),
    )
    fresh_report = Report(
        title="2小时前新报告",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        status="COMPLETED",
        created_at=now - timedelta(hours=2),
    )
    db_session.add_all([old_report, fresh_report])
    await db_session.flush()

    old_raw_key = await storage.put_bytes(f"raw/{old_report.id}/old.jcl.gz", b"old-raw")
    fresh_raw_key = await storage.put_bytes(f"raw/{fresh_report.id}/fresh.jcl.gz", b"fresh-raw")
    old_report.raw_oss_key = old_raw_key
    fresh_report.raw_oss_key = fresh_raw_key

    old_fight = Fight(
        report_id=old_report.id,
        raid_id=202601,
        boss_index=1,
        boss_id=139360,
        boss_name="突利和顺",
        difficulty="HEROIC_25",
        fight_fingerprint="a" * 64,
        started_at=now - timedelta(days=31),
    )
    fresh_fight = Fight(
        report_id=fresh_report.id,
        raid_id=202601,
        boss_index=1,
        boss_id=139360,
        boss_name="突利和顺",
        difficulty="HEROIC_25",
        fight_fingerprint="b" * 64,
        started_at=now - timedelta(days=5),
    )
    db_session.add_all([old_fight, fresh_fight])
    await db_session.flush()

    old_pq_key = await storage.put_bytes(f"parquet/{old_report.id}/{old_fight.id}.parquet", b"pq1")
    fresh_pq_key = await storage.put_bytes(
        f"parquet/{fresh_report.id}/{fresh_fight.id}.parquet", b"pq2"
    )
    old_fight.parquet_oss_key = old_pq_key
    fresh_fight.parquet_oss_key = fresh_pq_key
    await db_session.flush()

    stats = await run_cold_storage_cleanup(db_session, storage, settings=cfg, now=now)
    assert stats.raw_logs_cleaned == 1
    assert stats.parquet_files_cleaned == 1
    assert stats.db_fights_preserved == 2

    # 过期对象被清理，未过期对象完好，L3 PostgreSQL 结构化记录永久保留
    assert await storage.exists(old_raw_key) is False
    assert await storage.exists(fresh_raw_key) is True
    assert await storage.exists(old_pq_key) is False
    assert await storage.exists(fresh_pq_key) is True
    assert old_report.raw_cleaned_at is not None
    assert fresh_report.raw_cleaned_at is None
    assert old_fight.parquet_cleaned_at is not None
    assert fresh_fight.parquet_cleaned_at is None

    db_fight_count = int(
        (await db_session.execute(select(func.count()).select_from(Fight))).scalar_one()
    )
    assert db_fight_count == 2


@pytest.mark.asyncio
async def test_wipe_and_reset_pulls_persisted_with_raid_summary_and_isolated_from_parse_buckets(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    """门禁 7：验证灭团/拉脱波次全量落库归因、整本匿名缓存零泄露及 Parse 桶仅收录 KILL。"""
    meta = load_patch_metadata(PATCH_VERSION)
    sc_c = generate_scenario_c_multi_pull(seed=2026, metadata=meta)
    real_names = [a.name for a in sc_c.actors]

    storage = LocalDiskStorage(tmp_path / "storage")
    cfg = _test_settings(tmp_path)

    report = Report(
        title="英雄洛阳之战多波次开荒日志",
        patch_version=PATCH_VERSION,
        raid_id=202601,
        status="QUEUED",
    )
    db_session.add(report)
    await db_session.flush()

    raw_bytes = gzip.compress(sc_c.jcl_text.encode("utf-8"))
    raw_key, _ = await store_raw_upload(
        storage,
        report_id=report.id,
        filename="luoyang_prog.jcl.gz",
        raw_bytes=raw_bytes,
        settings=cfg,
    )
    report.raw_oss_key = raw_key
    await db_session.flush()

    summary = await process_report_job(db_session, storage, report_id=report.id, settings=cfg)
    assert summary.status == "COMPLETED"
    assert summary.total_fights == 4
    assert summary.new_unique_kills == 1
    assert report.share_short_code is not None and len(report.share_short_code) == 10

    fights = list(
        (
            await db_session.execute(
                select(Fight).where(Fight.report_id == report.id).order_by(Fight.started_at.asc())
            )
        )
        .scalars()
        .all()
    )
    assert [f.pull_outcome for f in fights] == ["RESET_WIPE", "WIPE", "KILL", "WIPE"]
    # 全部 4 波次（含拉脱）必须各自生成独立 Parquet 文件
    for f in fights:
        assert f.parquet_oss_key is not None
        assert await storage.exists(f.parquet_oss_key) is True

    # 拉脱与灭团波次均有结构化归因且匿名版本零泄露
    assert fights[0].wipe_root_cause
    real_cause_0 = fights[0].wipe_root_cause.get("real")
    assert isinstance(real_cause_0, dict)
    assert real_cause_0["category"] == "EARLY_PULL_RESET"
    assert_no_real_names_leaked(fights[0].wipe_root_cause["anon"], real_names)
    assert fights[2].wipe_root_cause == {}  # KILL 无灭团归因

    # 整本总体战报缓存：包含 real 与 anon，匿名版绝对零真实名泄露
    assert "real" in report.raid_summary_cache
    assert "anon" in report.raid_summary_cache
    assert_no_real_names_leaked(report.raid_summary_cache["anon"], real_names)

    # 全站 Parse 桶隔离：严禁收录 WIPE / RESET_WIPE，样本总数严格等于单场 KILL 参战人数
    kill_participants = list(
        (
            await db_session.execute(
                select(FightParticipant).where(FightParticipant.fight_id == fights[2].id)
            )
        )
        .scalars()
        .all()
    )
    buckets = list((await db_session.execute(select(ParseBucket))).scalars().all())
    assert sum(b.sample_count for b in buckets) == len(kill_participants)
