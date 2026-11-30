"""Step 03 双格式流式解析器、批量拼装、阵眼聚类、拉脱标记与 Parquet 快照验收测试。"""

from __future__ import annotations

import ast
import csv
import gzip
import io
import zipfile
from pathlib import Path

import polars as pl
import pytest

from app.core.metadata import PriorStatsSnapshot, load_patch_metadata
from app.core.parser import (
    CANONICAL_COLUMNS,
    CANONICAL_SCHEMA,
    JX3BOX_CSV_HEADERS_34,
    CanonicalEventType,
    DecompressionLimitExceededError,
    EventFlags,
    LogInputSource,
    parse_and_assemble_batch,
    parse_log_source,
    parse_value_details,
    read_fight_snapshot,
    write_fight_snapshot,
)
from tests.fixtures.synthetic_jcl import (
    generate_scenario_a_minimal_duo,
    generate_scenario_b_25man_kill,
    generate_scenario_c_multi_pull,
)

PATCH_VERSION = "2026_s2_v130"
FORBIDDEN_CORE_IMPORTS = frozenset({"fastapi", "sqlalchemy", "redis", "httpx", "starlette", "arq"})


def _build_matching_jcl_and_csv_pair() -> tuple[str, str]:
    """构造事件完全等价的茗伊 .jcl 与 JX3BOX 34 列 UTF-8 .csv 样本对。"""
    jcl_lines = [
        '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139365,boss_name="史朝义"}',
        '0\t0\t1760000000\t6\tNPC_ENTER\t{id=950001,template_id=139365,name="史朝义",owner_id=0}',
        '0\t0\t1760000000\t6\tNPC_ENTER\t{id=980001,template_id=999001,name="李复",owner_id=0}',
        '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=200001,name="测试毒经",server="梦江南",kungfu_id=10175,gear_score=520000,max_hp=1130000}',
        '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=200002,name="测试灵素",server="梦江南",kungfu_id=10626,gear_score=510000,max_hp=1190000}',
        '8\t500\t1760000000\t6\tNPC_ENTER\t{id=960001,template_id=88001,name="灵蛇",owner_id=200001}',
        "16\t1000\t1760000001\t21\tDAMAGE\t{source_id=980001,target_id=950001,skill_id=99001,skill_level=1,raw_val=45000,eff_val=45000,absorb_val=0,absorb_heal_val=0,is_crit=false}",
        "32\t2000\t1760000002\t21\tDAMAGE\t{source_id=960001,target_id=950001,skill_id=88101,skill_level=1,raw_val=52072,eff_val=48988,absorb_val=3084,absorb_heal_val=0,is_crit=true}",
        "48\t3000\t1760000003\t21\tHEAL\t{source_id=200002,target_id=200001,skill_id=502,skill_level=1,raw_val=1118,eff_val=140,absorb_val=0,absorb_heal_val=500,is_crit=false}",
        "160\t10000\t1760000010\t28\tDEATH\t{target_id=950001,killer_id=200001,killing_skill_id=88101,raw_val=999999999,eff_val=69311,overkill=999930688}",
        '160\t10000\t1760000010\t1\tFIGHT_END\t{raid_id=202601,boss_id=139365,result="KILL",boss_hp_left_pct=0,max_phase="P1"}',
    ]

    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow(JX3BOX_CSV_HEADERS_34)

    def _row(
        seq: int,
        frame: int,
        ts_ms: int,
        unix_ts: int,
        etype: int,
        sub: str,
        src_id: int = 0,
        src_name: str = "",
        src_tpl: int = 0,
        owner_id: int = 0,
        server: str = "",
        kf_id: int = 0,
        gs: int = 0,
        max_hp: int = 0,
        tgt_id: int = 0,
        skill_id: int = 0,
        level: int = 1,
        crit: str = "",
        details: str = "",
        overkill: int = 0,
        raid_id: int = 202601,
        boss_id: int = 139365,
        extra: str = "",
    ) -> None:
        writer.writerow(
            [
                seq,
                frame,
                ts_ms,
                unix_ts,
                etype,
                sub,
                src_id,
                src_name,
                src_tpl,
                owner_id,
                server,
                kf_id,
                gs,
                max_hp,
                tgt_id,
                "",
                0,
                skill_id,
                "",
                level,
                crit,
                "",
                "",
                "",
                "",
                0,
                0,
                0,
                0,
                overkill,
                details,
                raid_id,
                boss_id,
                extra,
            ]
        )

    _row(1, 0, 0, 1760000000, 1, "开始战斗", raid_id=202601, boss_id=139365)
    _row(2, 0, 0, 1760000000, 6, "NPC_ENTER", src_id=950001, src_name="史朝义", src_tpl=139365)
    _row(3, 0, 0, 1760000000, 6, "NPC_ENTER", src_id=980001, src_name="李复", src_tpl=999001)
    _row(
        4,
        0,
        0,
        1760000000,
        2,
        "PLAYER_ENTER",
        src_id=200001,
        src_name="测试毒经",
        server="梦江南",
        kf_id=10175,
        gs=520000,
        max_hp=1130000,
    )
    _row(
        5,
        0,
        0,
        1760000000,
        2,
        "PLAYER_ENTER",
        src_id=200002,
        src_name="测试灵素",
        server="梦江南",
        kf_id=10626,
        gs=510000,
        max_hp=1190000,
    )
    _row(
        6,
        8,
        500,
        1760000000,
        6,
        "NPC_ENTER",
        src_id=960001,
        src_name="灵蛇",
        src_tpl=88001,
        owner_id=200001,
    )
    _row(
        7,
        16,
        1000,
        1760000001,
        21,
        "技能",
        src_id=980001,
        tgt_id=950001,
        skill_id=99001,
        details="外功伤害:45000; 有效伤害:45000",
    )
    _row(
        8,
        32,
        2000,
        1760000002,
        21,
        "技能",
        src_id=960001,
        tgt_id=950001,
        skill_id=88101,
        crit="是",
        details="阴性内功伤害:52072; 有效伤害:48988; 化解伤害:3084",
    )
    _row(
        9,
        48,
        3000,
        1760000003,
        21,
        "技能",
        src_id=200002,
        tgt_id=200001,
        skill_id=502,
        details="治疗:1118; 有效治疗:140; 化解治疗:500",
    )
    _row(
        10,
        160,
        10000,
        1760000010,
        28,
        "DEATH",
        src_id=200001,
        tgt_id=950001,
        skill_id=88101,
        details="外功伤害:999999999; 有效伤害:69311",
        overkill=999930688,
    )
    _row(
        11,
        160,
        10000,
        1760000010,
        1,
        "结束战斗",
        raid_id=202601,
        boss_id=139365,
        extra="result=KILL; boss_hp_left_pct=0; max_phase=P1",
    )

    return "\n".join(jcl_lines) + "\n", csv_buf.getvalue()


def test_jx3box_value_details_parser_matches_real_protocol() -> None:
    """验证 05 实测报告中的数值详情格式（伤害/有效/化解伤害/治疗/有效治疗/化解治疗）。"""
    d1 = parse_value_details("外功伤害:999999999; 有效伤害:69311")
    assert d1.effect_kind == "DAMAGE"
    assert d1.raw_val == 999_999_999
    assert d1.eff_val == 69_311

    d2 = parse_value_details("阴性内功伤害:52072; 有效伤害:48988; 化解伤害:3084")
    assert d2.effect_kind == "DAMAGE"
    assert d2.raw_val == 52_072
    assert d2.eff_val == 48_988
    assert d2.absorb_val == 3_084

    d3 = parse_value_details("治疗:1118; 有效治疗:140; 化解治疗:500")
    assert d3.effect_kind == "HEAL"
    assert d3.raw_val == 1_118
    assert d3.eff_val == 140
    assert d3.absorb_heal_val == 500


def test_dual_format_jcl_and_csv_plus_gz_zip_consistency() -> None:
    """验证 .jcl 原文件、34 列 .csv、.gz 及 .zip 压缩包解析出的标准事件表完全一致。"""
    meta = load_patch_metadata(PATCH_VERSION)
    jcl_text, csv_text = _build_matching_jcl_and_csv_pair()

    jcl_fights = parse_log_source(jcl_text, source_name="boss5.jcl", metadata=meta)
    csv_fights = parse_log_source(csv_text, source_name="boss5.csv", metadata=meta)
    assert len(jcl_fights) == 1
    assert len(csv_fights) == 1

    f_jcl, f_csv = jcl_fights[0], csv_fights[0]
    assert f_jcl.boss_id == f_csv.boss_id == 139365
    assert f_jcl.boss_index == f_csv.boss_index == 5
    assert f_jcl.is_kill is True and f_csv.is_kill is True
    assert f_jcl.summon_to_owner == f_csv.summon_to_owner == {960001: 200001}
    assert f_jcl.filtered_helper_npc_ids == f_csv.filtered_helper_npc_ids == frozenset({980001})
    assert f_jcl.events.equals(f_csv.events)

    # 验证关键列值：召唤物归属合并、助战过滤、化解伤害、化解治疗
    dmg_rows = f_csv.events.filter(pl.col("event_type") == int(CanonicalEventType.DAMAGE))
    assert dmg_rows.height == 1
    assert dmg_rows["source_id"][0] == 200001
    assert dmg_rows["raw_source_id"][0] == 960001
    assert dmg_rows["absorb_val"][0] == 3084
    assert bool(dmg_rows["flags"][0] & int(EventFlags.IS_CRIT))

    heal_rows = f_csv.events.filter(pl.col("event_type") == int(CanonicalEventType.HEAL))
    assert heal_rows.height == 1
    assert heal_rows["absorb_heal_val"][0] == 500

    # 验证 .gz 与 .zip 压缩流解析结果与纯文本 100% 一致
    gz_bytes = gzip.compress(jcl_text.encode("utf-8"))
    gz_fights = parse_log_source(gz_bytes, source_name="boss5.jcl.gz", metadata=meta)
    assert len(gz_fights) == 1
    assert gz_fights[0].events.equals(f_jcl.events)

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("boss5.csv", csv_text.encode("utf-8"))
    zip_fights = parse_log_source(zip_buf.getvalue(), source_name="raid.zip", metadata=meta)
    assert len(zip_fights) == 1
    assert zip_fights[0].events.equals(f_jcl.events)


def test_decompression_bomb_protection_triggers_cutoff() -> None:
    """安全门禁：高压缩比 .gz / .zip 超出解压字节硬上限时必须立即熔断抛错。"""
    meta = load_patch_metadata(PATCH_VERSION)
    large_payload = ('0\t0\t1760000000\t14\tNPC_TALK\t{text="AAAA"}\n' * 1000).encode("utf-8")

    gz_bomb = gzip.compress(large_payload)
    with pytest.raises(DecompressionLimitExceededError):
        parse_log_source(
            gz_bomb, source_name="bomb.jcl.gz", metadata=meta, max_decompressed_bytes=2048
        )

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("bomb.jcl", large_payload)
    with pytest.raises(DecompressionLimitExceededError):
        parse_log_source(
            zip_buf.getvalue(), source_name="bomb.zip", metadata=meta, max_decompressed_bytes=2048
        )


def test_scenario_b_summons_helper_filter_formation_clustering_and_parquet(tmp_path: Path) -> None:
    """验证 25 人场景 B 的召唤物归并、助战 NPC 过滤、阵眼 5 小队聚类与 Zstd Parquet 读写一致。"""
    meta = load_patch_metadata(PATCH_VERSION)
    scenario_b = generate_scenario_b_25man_kill(seed=2026, metadata=meta)

    fights = parse_log_source(scenario_b.jcl_text, source_name="luoyang_b5.jcl", metadata=meta)
    assert len(fights) == 1
    fight = fights[0]

    assert fight.raid_id == 202601
    assert fight.boss_index == 5
    assert fight.boss_id == 139365
    assert fight.is_kill is True
    assert fight.max_phase_reached == "P3"
    assert len(fight.players) == 25
    assert len(fight.fight_fingerprint) == 64

    # 1. 助战 NPC（李复）被彻底过滤
    assert fight.filtered_helper_npc_ids
    helper_list = list(fight.filtered_helper_npc_ids)
    assert fight.events.filter(pl.col("raw_source_id").is_in(helper_list)).height == 0

    # 2. 召唤物（灵蛇/千机变）归属合并且保留 raw_source_id
    assert len(fight.summon_to_owner) == 2
    for summon_id, owner_id in fight.summon_to_owner.items():
        summon_rows = fight.events.filter(
            (pl.col("raw_source_id") == summon_id)
            & (pl.col("event_type") == int(CanonicalEventType.DAMAGE))
        )
        assert summon_rows.height > 0
        assert summon_rows["source_id"].unique().to_list() == [owner_id]

    # 3. 阵眼同帧共现聚类器精准还原 5 个 5 人小队
    expected_party_groups: dict[int, set[int]] = {}
    for actor in scenario_b.actors:
        expected_party_groups.setdefault(actor.party_index, set()).add(actor.actor_id)
    actual_party_groups: dict[int, set[int]] = {}
    for player in fight.players:
        actual_party_groups.setdefault(player.party_id, set()).add(player.player_id)

    assert len(actual_party_groups) == 5
    assert all(len(members) == 5 for members in actual_party_groups.values())
    assert {frozenset(g) for g in actual_party_groups.values()} == {
        frozenset(g) for g in expected_party_groups.values()
    }

    # 4. Zstd Parquet 快照读写一致性与时间切片过滤
    parquet_path = tmp_path / "fight_boss5.parquet"
    write_fight_snapshot(fight.events, parquet_path)
    assert parquet_path.is_file()

    loaded = read_fight_snapshot(parquet_path)
    assert tuple(loaded.columns) == CANONICAL_COLUMNS
    assert dict(loaded.schema) == CANONICAL_SCHEMA
    assert loaded.equals(fight.events)

    sliced = read_fight_snapshot(
        parquet_path,
        columns=("ts_ms", "source_id", "eff_val"),
        start_ms=30_000,
        end_ms=60_000,
    )
    assert sliced.columns == ["ts_ms", "source_id", "eff_val"]
    assert sliced.height > 0
    assert int(sliced["ts_ms"].min()) >= 30_000  # type: ignore[arg-type]
    assert int(sliced["ts_ms"].max()) <= 60_000  # type: ignore[arg-type]


def test_scenario_c_multi_pull_reset_wipe_pull_numbers_and_trash_filtering() -> None:
    """验证场景 C 多场切分、秒拉脱识别、pull_number 连续编号与非首领小怪战斗过滤。"""
    meta = load_patch_metadata(PATCH_VERSION)
    scenario_c = generate_scenario_c_multi_pull(seed=777, metadata=meta)

    # 在开头追加一段纯小怪战斗（不含任何注册 Boss），验证自动丢弃
    trash_fight = (
        '0\t0\t1759999000\t1\tFIGHT_START\t{raid_id=202601,boss_id=0,boss_name="小怪"}\n'
        '0\t0\t1759999000\t6\tNPC_ENTER\t{id=777001,template_id=777001,name="狼牙小卒",owner_id=0}\n'
        '160\t10000\t1759999010\t1\tFIGHT_END\t{raid_id=202601,boss_id=0,result="KILL",boss_hp_left_pct=0}\n'
    )
    fights = parse_log_source(
        trash_fight + scenario_c.jcl_text, source_name="multi.jcl", metadata=meta
    )
    assert len(fights) == 4

    assert [(f.boss_index, f.is_reset_wipe, f.pull_number, f.is_kill) for f in fights] == [
        (1, True, 0, False),  # 老 1 秒拉脱
        (1, False, 1, False),  # 老 1 第 1 把有效灭团
        (1, False, 2, True),  # 老 1 第 2 把击杀
        (2, False, 1, False),  # 老 2 第 1 把有效灭团
    ]


def test_batch_multi_file_assembly_luoyang_full_clear() -> None:
    """验证多文件批量上传（5 个独立单场文件，含老 3 备选 ID）自动拼装为同一次全通进度。"""
    meta = load_patch_metadata(PATCH_VERSION)
    base_scenario = generate_scenario_a_minimal_duo(seed=100, metadata=meta)
    assert base_scenario.line_count > 0

    boss_specs = [
        (1, 139360, "突利和顺", 1_760_000_000),
        (2, 139382, "田承嗣", 1_760_000_600),
        (3, 139376, "伊曼·逐焰", 1_760_001_200),  # 刻意使用老 3 双生备选 ID
        (4, 139378, "阿史那承庆", 1_760_001_800),
        (5, 139365, "史朝义", 1_760_002_400),
    ]

    sources: list[LogInputSource] = []
    for boss_index, bid, bname, start_ts in boss_specs:
        lines = [
            f'0\t0\t{start_ts}\t1\tFIGHT_START\t{{raid_id=202601,boss_id={bid},boss_name="{bname}"}}',
            f'0\t0\t{start_ts}\t6\tNPC_ENTER\t{{id=91000{boss_index},template_id={bid},name="{bname}",owner_id=0}}',
            f'0\t0\t{start_ts}\t2\tPLAYER_ENTER\t{{id=500001,name="团员甲",server="梦江南",kungfu_id=10014,gear_score=520000,max_hp=1120000}}',
            f'0\t0\t{start_ts}\t2\tPLAYER_ENTER\t{{id=500002,name="团员乙",server="梦江南",kungfu_id=10062,gear_score=505000,max_hp=2100000}}',
            (
                f"960\t60000\t{start_ts + 60}\t21\tDAMAGE\t"
                f"{{source_id=500001,target_id=91000{boss_index},"
                "skill_id=301,raw_val=500000,eff_val=500000}"
            ),
            (
                f"960\t60000\t{start_ts + 60}\t28\tDEATH\t"
                f"{{target_id=91000{boss_index},killer_id=500001,"
                "killing_skill_id=301,raw_val=500000,eff_val=500000,overkill=0}"
            ),
            (
                f"960\t60000\t{start_ts + 60}\t1\tFIGHT_END\t"
                f'{{raid_id=202601,boss_id={bid},result="KILL",'
                'boss_hp_left_pct=0,max_phase="P2"}'
            ),
        ]
        sources.append(
            LogInputSource(source="\n".join(lines) + "\n", source_name=f"boss_{boss_index}.jcl")
        )

    assemblies = parse_and_assemble_batch(sources, metadata=meta)
    assert len(assemblies) == 1
    raid_progress = assemblies[0]
    assert raid_progress.raid_id == 202601
    assert len(raid_progress.fights) == 5
    assert [f.boss_index for f in raid_progress.fights] == [1, 2, 3, 4, 5]
    # 老 3 备选 ID 139376 归一化到主 boss_id 139373
    assert raid_progress.fights[2].boss_id == 139373
    assert all(
        summary.is_killed and summary.valid_pulls == 1 for summary in raid_progress.boss_summaries
    )


def test_invuln_active_duration_stats_fallback_and_excluded_from_omdps() -> None:
    """验证 Boss 无敌期剔除、属性三级回退（导入配装/先验模板）与老板/早死自动排除规则。"""
    meta = load_patch_metadata(PATCH_VERSION)
    boss1_enc = meta.get_encounter(139360)
    assert boss1_enc is not None
    invuln_id = boss1_enc.invuln_buff_ids[0]

    # 3 名 DPS：正常输出、导入配装正常输出、早死+低输出疑似老板
    jcl_text = "\n".join(
        [
            '0\t0\t1760000000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139360,boss_name="突利和顺"}',
            '0\t0\t1760000000\t6\tNPC_ENTER\t{id=900001,template_id=139360,name="突利和顺",owner_id=0}',
            '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=600001,name="无快照输出",server="梦江南",kungfu_id=10014}',
            '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=600002,name="配装输出",server="梦江南",kungfu_id=10021}',
            '0\t0\t1760000000\t2\tPLAYER_ENTER\t{id=600003,name="早死老板",server="梦江南",kungfu_id=10081}',
            # Boss 无敌期 [20s, 35s]（共 15s）
            f"320\t20000\t1760000020\t13\tBUFF_ADD\t{{source_id=900001,target_id=900001,buff_id={invuln_id},stack=1,delete=false}}",
            f"560\t35000\t1760000035\t13\tBUFF_REMOVE\t{{source_id=900001,target_id=900001,buff_id={invuln_id},stack=1,delete=true}}",
            "160\t10000\t1760000010\t21\tDAMAGE\t{source_id=600001,target_id=900001,skill_id=301,raw_val=1000000,eff_val=1000000}",
            "160\t10000\t1760000010\t21\tDAMAGE\t{source_id=600002,target_id=900001,skill_id=302,raw_val=1100000,eff_val=1100000}",
            "160\t10000\t1760000010\t21\tDAMAGE\t{source_id=600003,target_id=900001,skill_id=303,raw_val=100000,eff_val=100000}",
            # 600003 在 15s 阵亡直至 100s 战斗结束（存活 15% < 50% 且伤害 < 中位数 40%）
            "240\t15000\t1760000015\t28\tDEATH\t{target_id=600003,killer_id=900001,killing_skill_id=46429,raw_val=500000,eff_val=200000,overkill=300000}",
            '1600\t100000\t1760000100\t1\tFIGHT_END\t{raid_id=202601,boss_id=139360,result="KILL",boss_hp_left_pct=0,max_phase="P2"}',
        ]
    )

    custom_gear = PriorStatsSnapshot(
        gear_score=548_000,
        max_hp=1_250_000,
        base_attack=38_000.0,
        final_attack=56_000.0,
        crit_rate=0.46,
        crit_effect=2.12,
        overcome_rate=0.58,
        strain_rate=0.68,
        haste_rating=11_524,
        base_defense_reduction=0.12,
    )

    fights = parse_log_source(
        jcl_text,
        metadata=meta,
        imported_gear_map={("梦江南", "配装输出"): custom_gear},
    )
    assert len(fights) == 1
    fight = fights[0]

    assert fight.duration_ms == 100_000
    assert fight.invuln_intervals_ms == ((20_000, 35_000),)
    assert fight.active_duration_ms == 85_000

    by_id = {p.player_id: p for p in fight.players}
    assert by_id[600001].stats_estimated is True
    assert by_id[600001].stats_source == "PRIOR_TEMPLATE"
    assert by_id[600001].excluded_from_omdps is False

    assert by_id[600002].stats_estimated is False
    assert by_id[600002].stats_source == "IMPORTED_GEAR"
    assert by_id[600002].gear_score == 548_000
    assert by_id[600002].excluded_from_omdps is False

    assert by_id[600003].excluded_from_omdps is True
    assert by_id[600003].active_alive_ratio == pytest.approx(0.15, abs=1e-6)


def test_pull_outcome_and_first_puller_extraction() -> None:
    """验证 pull_outcome 三态（KILL/WIPE/RESET_WIPE）全量保留与 Event 18 先手开怪提取。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 1. 场景 C：老1拉脱 + 老1灭团 + 老1击杀 + 老2灭团 全部保留并准确标注 pull_outcome
    sc_c = generate_scenario_c_multi_pull(seed=2026, metadata=meta)
    fights_c = parse_log_source(sc_c.jcl_text, metadata=meta)
    assert len(fights_c) == 4
    assert [f.pull_outcome for f in fights_c] == ["RESET_WIPE", "WIPE", "KILL", "WIPE"]
    assert all(f.first_puller_id is not None and f.first_puller_name for f in fights_c)

    # 2. Event 18 显式仇恨开怪消息应优先于后续伤害事件锁定 first_puller
    jcl_lines = [
        '0\t0\t1760010000\t1\tFIGHT_START\t{raid_id=202601,boss_id=139360,boss_name="突利和顺"}',
        '0\t0\t1760010000\t2\tPLAYER_ENTER\t{id=700001,name="先手误开侠",server="梦江南",kungfu_id=10021,gear_score=510000,max_hp=1100000}',
        '0\t0\t1760010000\t2\tPLAYER_ENTER\t{id=700002,name="后手输出侠",server="梦江南",kungfu_id=10021,gear_score=510000,max_hp=1100000}',
        '0\t0\t1760010000\t6\tNPC_ENTER\t{id=970001,template_id=139360,name="突利和顺",owner_id=0}',
        '2\t125\t1760010000\t18\tAGGRO_PULL\t{source_id=700001,target_id=970001,text="触发首领进战"}',
        "16\t1000\t1760010001\t21\tDAMAGE\t{source_id=700002,target_id=970001,skill_id=3001,raw_val=20000,eff_val=20000}",
        '80\t5000\t1760010005\t1\tFIGHT_END\t{result="WIPE",boss_hp_left_pct=99.6,max_phase="P1"}',
    ]
    fights = parse_log_source("\n".join(jcl_lines), metadata=meta)
    assert len(fights) == 1
    assert fights[0].pull_outcome == "RESET_WIPE"
    assert fights[0].is_reset_wipe is True
    assert fights[0].first_puller_id == 700001
    assert fights[0].first_puller_name == "先手误开侠"


def test_parser_package_has_zero_web_or_db_dependencies() -> None:
    """核心计算层纯洁性门禁：backend/app/core/parser/ 严禁导入任何 Web/ORM 框架。"""
    parser_dir = Path(__file__).resolve().parents[1] / "app" / "core" / "parser"
    py_files = sorted(parser_dir.rglob("*.py"))
    assert len(py_files) >= 6

    for py_path in py_files:
        tree = ast.parse(py_path.read_text(encoding="utf-8"))
        imported_roots: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_roots.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported_roots.add(node.module.split(".")[0])
        leaked = imported_roots & FORBIDDEN_CORE_IMPORTS
        assert not leaked, f"{py_path.name} 违规导入 Web/DB 依赖: {leaked}"
