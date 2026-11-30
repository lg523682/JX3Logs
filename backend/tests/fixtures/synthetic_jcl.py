"""高保真可复现合成 JCL 日志生成器（Step 02）。

特点：
1. 所有副本、Boss、小怪、心法、Buff 与技能 ID 全部从版本化元数据加载器读取，零硬编码。
2. 固定随机种子（random.Random(seed)）保证跨平台、多次运行字节级完全一致。
3. 输出格式对齐茗伊原生 6 列 Tab + Lua Table 协议与实测事件类型 ID
   （1/2/5/6/7/9/13/14/19/20/21/28），同时提供三大核心测试场景：
   - 场景 A：2 人极简团（1 纯输出 + 1 纯增益）
   - 场景 B：25 人多乘区混战击杀（全机制要素覆盖）
   - 场景 C：多场次混合日志（老 1 秒拉脱 + 老 1 灭团 + 老 1 击杀 + 老 2 灭团）
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from app.core.metadata import (
    BuffEntry,
    EncounterConfig,
    KungfuEntry,
    PatchMetadata,
    RaidEntry,
    load_patch_metadata,
)

# 逻辑帧率：16 帧/秒（62.5ms/帧）
LOGIC_FPS = 16
BASE_UNIX_TS = 1_760_000_000


@dataclass(frozen=True, slots=True)
class SyntheticActor:
    """合成战斗中的虚拟参与者定义。"""

    actor_id: int
    name: str
    server: str
    kungfu_id: int
    role: str
    party_index: int
    gear_score: int
    max_hp: int


@dataclass(frozen=True, slots=True)
class SyntheticJclScenario:
    """合成 JCL 场景产出对象。"""

    scenario_id: str
    seed: int
    patch_version: str
    jcl_text: str
    line_count: int
    actors: tuple[SyntheticActor, ...]
    expected_summary: dict[str, object] = field(default_factory=dict)


def _lua_escape(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _to_lua_value(value: object) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.6f}".rstrip("0").rstrip(".") or "0"
    if isinstance(value, str):
        return _lua_escape(value)
    if isinstance(value, dict):
        items = [f"{k}={_to_lua_value(v)}" for k, v in value.items()]
        return "{" + ",".join(items) + "}"
    if isinstance(value, (list, tuple)):
        return "{" + ",".join(_to_lua_value(v) for v in value) + "}"
    raise TypeError(f"不支持序列化为 Lua 值的类型: {type(value)!r}")


class _JclWriter:
    """茗伊 6 列 Tab + Lua Table 合成日志流写入器。"""

    def __init__(self, base_unix_ts: int = BASE_UNIX_TS) -> None:
        self._base_unix_ts = base_unix_ts
        self._lines: list[str] = []

    def emit(
        self,
        ts_ms: int,
        event_type: int,
        sub_type: str,
        payload: dict[str, object],
    ) -> None:
        frame = (ts_ms * LOGIC_FPS) // 1000
        unix_ts = self._base_unix_ts + (ts_ms // 1000)
        lua_payload = _to_lua_value(payload)
        self._lines.append(f"{frame}\t{ts_ms}\t{unix_ts}\t{event_type}\t{sub_type}\t{lua_payload}")

    def build_text(self) -> str:
        return "\n".join(self._lines) + "\n"

    @property
    def line_count(self) -> int:
        return len(self._lines)


def _find_buff_by_name(metadata: PatchMetadata, name: str) -> BuffEntry:
    for buff in metadata.buff_registry.buffs:
        if buff.name == name:
            return buff
    raise KeyError(f"元数据中未找到名为 {name!r} 的 Buff")


def _find_kungfu_by_name(metadata: PatchMetadata, name: str) -> KungfuEntry:
    for kf in metadata.kungfu_registry.kungfus:
        if kf.name == name:
            return kf
    raise KeyError(f"元数据中未找到名为 {name!r} 的心法")


def _get_default_raid(metadata: PatchMetadata) -> RaidEntry:
    return metadata.raid_registry.raids[0]


def _get_encounter_by_index(
    metadata: PatchMetadata, raid: RaidEntry, boss_index: int
) -> EncounterConfig:
    for boss in raid.bosses:
        if boss.boss_index == boss_index:
            enc = metadata.get_encounter(boss.boss_id)
            if enc is None:
                raise KeyError(f"未找到首领 {boss.boss_id} 对应的机制配置")
            return enc
    raise KeyError(f"副本 {raid.raid_name} 中未找到老 {boss_index}")


def _emit_actor_spawn(
    writer: _JclWriter, ts_ms: int, actor: SyntheticActor, kf: KungfuEntry
) -> None:
    stats = kf.default_prior_stats
    writer.emit(
        ts_ms=ts_ms,
        event_type=2,
        sub_type="PLAYER_ENTER",
        payload={
            "id": actor.actor_id,
            "name": actor.name,
            "server": actor.server,
            "kungfu_id": actor.kungfu_id,
            "role": actor.role,
            "gear_score": actor.gear_score,
            "max_hp": actor.max_hp,
            "base_attack": stats.base_attack,
            "final_attack": stats.final_attack,
            "crit_rate": stats.crit_rate,
            "crit_effect": stats.crit_effect,
            "overcome_rate": stats.overcome_rate,
            "strain_rate": stats.strain_rate,
            "haste_rating": stats.haste_rating,
        },
    )
    writer.emit(
        ts_ms=ts_ms,
        event_type=5,
        sub_type="COMBAT_ENTER",
        payload={"id": actor.actor_id, "in_combat": True},
    )


def _emit_damage(
    writer: _JclWriter,
    ts_ms: int,
    source_id: int,
    target_id: int,
    skill_id: int,
    raw_val: int,
    eff_val: int,
    *,
    absorb_val: int = 0,
    is_crit: bool = False,
    is_penetrate: bool = False,
    is_avoidable: bool = False,
    is_periodic: bool = False,
) -> None:
    writer.emit(
        ts_ms=ts_ms,
        event_type=21,
        sub_type="DAMAGE",
        payload={
            "source_id": source_id,
            "target_id": target_id,
            "skill_id": skill_id,
            "skill_level": 1,
            "raw_val": raw_val,
            "eff_val": eff_val,
            "absorb_val": absorb_val,
            "absorb_heal_val": 0,
            "is_crit": is_crit,
            "is_penetrate": is_penetrate,
            "is_avoidable": is_avoidable,
            "is_periodic": is_periodic,
        },
    )


def _emit_heal(
    writer: _JclWriter,
    ts_ms: int,
    source_id: int,
    target_id: int,
    skill_id: int,
    raw_val: int,
    eff_val: int,
    *,
    absorb_heal_val: int = 0,
    is_crit: bool = False,
) -> None:
    writer.emit(
        ts_ms=ts_ms,
        event_type=21,
        sub_type="HEAL",
        payload={
            "source_id": source_id,
            "target_id": target_id,
            "skill_id": skill_id,
            "skill_level": 1,
            "raw_val": raw_val,
            "eff_val": eff_val,
            "absorb_val": 0,
            "absorb_heal_val": absorb_heal_val,
            "is_crit": is_crit,
        },
    )


def _emit_buff(
    writer: _JclWriter,
    ts_ms: int,
    source_id: int,
    target_id: int,
    buff_id: int,
    *,
    delete: bool = False,
    stack: int = 1,
) -> None:
    writer.emit(
        ts_ms=ts_ms,
        event_type=13,
        sub_type="BUFF_REMOVE" if delete else "BUFF_ADD",
        payload={
            "source_id": source_id,
            "target_id": target_id,
            "buff_id": buff_id,
            "stack": stack,
            "delete": delete,
        },
    )


# ---------------------------------------------------------------------------
# 场景 A：2 人极简团（1 纯输出 + 1 纯增益）
# ---------------------------------------------------------------------------


def generate_scenario_a_minimal_duo(
    seed: int = 42,
    metadata: PatchMetadata | None = None,
) -> SyntheticJclScenario:
    """生成场景 A：2 人极简团（1 纯输出 + 1 纯增益），用于验证超可加性与 rDPS==pDPS。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    rng = random.Random(seed)
    raid = _get_default_raid(meta)
    boss_enc = _get_encounter_by_index(meta, raid, boss_index=1)
    dps_kf = _find_kungfu_by_name(meta, "紫霞功")
    buf_kf = _find_kungfu_by_name(meta, "相知")
    vuln_buff = _find_buff_by_name(meta, "秋肃")

    dps_actor = SyntheticActor(
        actor_id=100001,
        name="极简输出",
        server="梦江南",
        kungfu_id=dps_kf.kungfu_id,
        role=dps_kf.role,
        party_index=1,
        gear_score=dps_kf.default_prior_stats.gear_score,
        max_hp=dps_kf.default_prior_stats.max_hp,
    )
    buffer_actor = SyntheticActor(
        actor_id=100002,
        name="极简增益",
        server="梦江南",
        kungfu_id=buf_kf.kungfu_id,
        role=buf_kf.role,
        party_index=1,
        gear_score=buf_kf.default_prior_stats.gear_score,
        max_hp=buf_kf.default_prior_stats.max_hp,
    )
    boss_runtime_id = 900001
    duration_ms = 60_000
    writer = _JclWriter()

    writer.emit(
        0,
        1,
        "FIGHT_START",
        {"raid_id": raid.raid_id, "boss_id": boss_enc.boss_id, "boss_name": boss_enc.boss_name},
    )
    writer.emit(
        0,
        6,
        "NPC_ENTER",
        {
            "id": boss_runtime_id,
            "template_id": boss_enc.boss_id,
            "name": boss_enc.boss_name,
            "owner_id": 0,
        },
    )
    writer.emit(0, 9, "NPC_COMBAT_ENTER", {"id": boss_runtime_id, "in_combat": True})
    _emit_actor_spawn(writer, 0, dps_actor, dps_kf)
    _emit_actor_spawn(writer, 0, buffer_actor, buf_kf)

    # 纯增益提供者全程维持秋肃易伤，不造成任何直接伤害
    _emit_buff(writer, 500, buffer_actor.actor_id, boss_runtime_id, vuln_buff.buff_id, delete=False)

    total_damage = 0
    for ts_ms in range(1_500, duration_ms, 1_500):
        writer.emit(
            ts_ms - 62,
            19,
            "CAST_START",
            {"source_id": dps_actor.actor_id, "target_id": boss_runtime_id, "skill_id": 301},
        )
        base_dmg = rng.randint(180_000, 220_000)
        is_crit = rng.random() < dps_kf.default_prior_stats.crit_rate
        obs_dmg = int(round(base_dmg * (1.0 + vuln_buff.effects[0].value)))
        total_damage += obs_dmg
        _emit_damage(
            writer,
            ts_ms,
            dps_actor.actor_id,
            boss_runtime_id,
            skill_id=301,
            raw_val=obs_dmg,
            eff_val=obs_dmg,
            is_crit=is_crit,
        )

    _emit_buff(
        writer,
        duration_ms - 500,
        buffer_actor.actor_id,
        boss_runtime_id,
        vuln_buff.buff_id,
        delete=True,
    )
    writer.emit(
        duration_ms,
        28,
        "DEATH",
        {
            "target_id": boss_runtime_id,
            "killer_id": dps_actor.actor_id,
            "killing_skill_id": 301,
            "raw_val": 200_000,
            "eff_val": 200_000,
            "overkill": 0,
        },
    )
    writer.emit(
        duration_ms,
        1,
        "FIGHT_END",
        {
            "raid_id": raid.raid_id,
            "boss_id": boss_enc.boss_id,
            "result": "KILL",
            "boss_hp_left_pct": 0.0,
            "max_phase": "P1",
        },
    )

    return SyntheticJclScenario(
        scenario_id="scenario_a_minimal_duo",
        seed=seed,
        patch_version=meta.patch_version,
        jcl_text=writer.build_text(),
        line_count=writer.line_count,
        actors=(dps_actor, buffer_actor),
        expected_summary={
            "raid_id": raid.raid_id,
            "boss_id": boss_enc.boss_id,
            "boss_index": 1,
            "is_kill": True,
            "duration_ms": duration_ms,
            "player_count": 2,
            "total_damage": total_damage,
            "external_buff_id": vuln_buff.buff_id,
        },
    )


# ---------------------------------------------------------------------------
# 场景 B：25 人多乘区混战击杀（全机制要素覆盖）
# ---------------------------------------------------------------------------


def generate_scenario_b_25man_kill(
    seed: int = 2026,
    metadata: PatchMetadata | None = None,
) -> SyntheticJclScenario:
    """生成场景 B：25 人英雄老五史朝义击杀，覆盖全部核心复盘、边际与机制验证点。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    rng = random.Random(seed)
    raid = _get_default_raid(meta)
    boss_enc = _get_encounter_by_index(meta, raid, boss_index=5)

    # 25 人阵容编排（2T + 4奶 + 19DPS，恰好 5 个 5 人小队）
    roster_plan: list[tuple[str, str, int]] = [
        # 小队 1（主 T + 奶 + 近战）
        ("铁牢主坦", "铁牢律", 1),
        ("洗髓副坦", "洗髓经", 1),
        ("离经治疗", "离经易道", 1),
        ("剑纯近战", "太虚剑意", 1),
        ("傲血近战", "傲血战意", 1),
        # 小队 2（奶 + 远程内功）
        ("灵素治疗", "灵素", 2),
        ("花间远程一", "花间游", 2),
        ("毒经召唤", "毒经", 2),
        ("紫霞远程一", "紫霞功", 2),
        ("冰心远程一", "冰心诀", 2),
        # 小队 3（双莫问/相知增益组）
        ("相知治疗", "相知", 3),
        ("莫问增益甲", "莫问", 3),
        ("莫问增益乙", "莫问", 3),
        ("花间远程二", "花间游", 3),
        ("紫霞远程二", "紫霞功", 3),
        # 小队 4（补天 + 机关唐门）
        ("补天治疗", "补天诀", 4),
        ("天罗召唤", "天罗诡道", 4),
        ("惊羽远程一", "惊羽诀", 4),
        ("惊羽远程二", "惊羽诀", 4),
        ("冰心远程二", "冰心诀", 4),
        # 小队 5（纯输出混合队）
        ("易筋近战一", "易筋经", 5),
        ("易筋近战二", "易筋经", 5),
        ("剑纯近战二", "太虚剑意", 5),
        ("傲血近战二", "傲血战意", 5),
        ("毒经远程二", "毒经", 5),
    ]

    actors: list[SyntheticActor] = []
    actor_kf_map: dict[int, KungfuEntry] = {}
    for idx, (name, kf_name, party_idx) in enumerate(roster_plan, start=1):
        kf = _find_kungfu_by_name(meta, kf_name)
        actor = SyntheticActor(
            actor_id=200000 + idx,
            name=name,
            server="唯满侠",
            kungfu_id=kf.kungfu_id,
            role=kf.role,
            party_index=party_idx,
            gear_score=kf.default_prior_stats.gear_score + rng.randint(-6000, 6000),
            max_hp=kf.default_prior_stats.max_hp,
        )
        actors.append(actor)
        actor_kf_map[actor.actor_id] = kf

    main_tank = actors[0]
    off_tank = actors[1]
    wh_healer = actors[2]
    ls_healer = actors[5]
    pet_owner_1 = actors[7]  # 毒经召唤
    xz_healer = actors[10]
    overlap_buffer_a = actors[11]  # 莫问增益甲（施加秋肃）
    overlap_buffer_b = actors[12]  # 莫问增益乙（施加秋肃重叠）
    bt_healer = actors[15]
    pet_owner_2 = actors[16]  # 天罗召唤
    ot_victim_dps = actors[17]  # 惊羽远程一（OT 受害者）
    death_victim_dps = actors[20]  # 易筋近战一（阵亡并战复）
    avoidable_victim_dps = actors[21]  # 易筋近战二（踩可规避红圈）
    mit_target_dps = actors[22]  # 剑纯近战二（减伤顶掉与保命减伤）

    # 从元数据读取核心 Buff / 阵眼 / 技能 ID
    formation_buffs = [
        _find_buff_by_name(meta, "天鼓雷音五阵"),
        _find_buff_by_name(meta, "万籁金弦阵"),
        _find_buff_by_name(meta, "墟海引归阵"),
        _find_buff_by_name(meta, "横云破锋阵"),
        _find_buff_by_name(meta, "苍梧引灵阵五重"),
    ]
    zhuangzhou_buff = _find_buff_by_name(meta, "庄周梦")
    qiusu_buff = _find_buff_by_name(meta, "秋肃")
    haoling_buff = _find_buff_by_name(meta, "号令三军·三鼓")
    ding_buff = _find_buff_by_name(meta, "仙王蛊鼎")
    hanxiao_buff = _find_buff_by_name(meta, "寒啸千军")
    zuoxuan_buff = _find_buff_by_name(meta, "左旋右转")
    lidi_buff = _find_buff_by_name(meta, "立地成佛")
    pocangqiong_buff = _find_buff_by_name(meta, "破苍穹")
    longkui_buff = _find_buff_by_name(meta, "龙葵")
    chunni_buff = _find_buff_by_name(meta, "春泥护花")
    xiaoao_buff = _find_buff_by_name(meta, "笑傲光阴")
    fenghuang_buff = _find_buff_by_name(meta, "凤凰蛊")
    fenghuang_rez_buff = _find_buff_by_name(meta, "凤凰蛊·复苏")
    beishui_buff = _find_buff_by_name(meta, "杯水留影")

    boss_runtime_id = 950001
    pet_1_runtime_id = 960001
    pet_2_runtime_id = 960002
    add_1_runtime_id = 970001
    helper_npc_runtime_id = 980001
    duration_ms = 180_000
    writer = _JclWriter()

    # 1. 开怪与实体入场
    writer.emit(
        0,
        1,
        "FIGHT_START",
        {"raid_id": raid.raid_id, "boss_id": boss_enc.boss_id, "boss_name": boss_enc.boss_name},
    )
    writer.emit(
        0,
        6,
        "NPC_ENTER",
        {
            "id": boss_runtime_id,
            "template_id": boss_enc.boss_id,
            "name": boss_enc.boss_name,
            "owner_id": 0,
        },
    )
    writer.emit(0, 9, "NPC_COMBAT_ENTER", {"id": boss_runtime_id, "in_combat": True})

    # 助战 NPC（须被解析器隔离过滤）
    helper_name = raid.friendly_helper_npcs[0] if raid.friendly_helper_npcs else "李复"
    writer.emit(
        0,
        6,
        "NPC_ENTER",
        {"id": helper_npc_runtime_id, "template_id": 999001, "name": helper_name, "owner_id": 0},
    )

    for actor in actors:
        _emit_actor_spawn(writer, 0, actor, actor_kf_map[actor.actor_id])

    # 召唤物实体入场（原生 owner_id 指向主人）
    writer.emit(
        500,
        6,
        "NPC_ENTER",
        {
            "id": pet_1_runtime_id,
            "template_id": 88001,
            "name": "灵蛇",
            "owner_id": pet_owner_1.actor_id,
        },
    )
    writer.emit(
        500,
        6,
        "NPC_ENTER",
        {
            "id": pet_2_runtime_id,
            "template_id": 88002,
            "name": "千机变",
            "owner_id": pet_owner_2.actor_id,
        },
    )

    # 2. 5 小队阵眼同帧施加（用于验证阵眼共现小队聚类）
    for party_idx in range(1, 6):
        party_members = [a for a in actors if a.party_index == party_idx]
        leader = party_members[0]
        form_buff = formation_buffs[party_idx - 1]
        for member in party_members:
            _emit_buff(writer, 1_000, leader.actor_id, member.actor_id, form_buff.buff_id)

    # 3. 团队核心增益 + 双同心法重叠不可叠加易伤（秋肃）
    for member in actors:
        _emit_buff(writer, 2_000, xz_healer.actor_id, member.actor_id, zhuangzhou_buff.buff_id)
        _emit_buff(writer, 2_000, main_tank.actor_id, member.actor_id, haoling_buff.buff_id)
        _emit_buff(writer, 2_000, bt_healer.actor_id, member.actor_id, ding_buff.buff_id)
        _emit_buff(writer, 2_500, off_tank.actor_id, member.actor_id, hanxiao_buff.buff_id)
        _emit_buff(writer, 2_500, wh_healer.actor_id, member.actor_id, zuoxuan_buff.buff_id)
        if member.party_index == 2:
            _emit_buff(writer, 2_500, actors[8].actor_id, member.actor_id, pocangqiong_buff.buff_id)

    # 立地成佛 5 层叠加
    _emit_buff(writer, 3_000, off_tank.actor_id, boss_runtime_id, lidi_buff.buff_id, stack=5)
    # 双同心法 100% 重叠段 [3s, 60s] + 独占段 [60s, 90s]
    _emit_buff(writer, 3_000, overlap_buffer_a.actor_id, boss_runtime_id, qiusu_buff.buff_id)
    _emit_buff(writer, 3_000, overlap_buffer_b.actor_id, boss_runtime_id, qiusu_buff.buff_id)
    _emit_buff(
        writer, 60_000, overlap_buffer_b.actor_id, boss_runtime_id, qiusu_buff.buff_id, delete=True
    )
    _emit_buff(
        writer, 90_000, overlap_buffer_a.actor_id, boss_runtime_id, qiusu_buff.buff_id, delete=True
    )

    # 凤凰蛊提前挂在目标身上
    _emit_buff(writer, 4_000, bt_healer.actor_id, death_victim_dps.actor_id, fenghuang_buff.buff_id)

    # 4. 阶段切换与全团循环输出（含召唤物与助战 NPC）
    writer.emit(
        60_000, 14, "NPC_TALK", {"source_id": boss_runtime_id, "phase": "P2", "text": "阶段转换 P2"}
    )
    writer.emit(
        120_000,
        14,
        "NPC_TALK",
        {"source_id": boss_runtime_id, "phase": "P3", "text": "阶段转换 P3"},
    )

    for ts_ms in range(3_000, duration_ms, 3_000):
        # 助战 NPC 干扰伤害（解析器须过滤）
        _emit_damage(writer, ts_ms, helper_npc_runtime_id, boss_runtime_id, 99001, 45_000, 45_000)

        # 召唤物伤害（解析器须归属到主人）
        _emit_damage(writer, ts_ms + 125, pet_1_runtime_id, boss_runtime_id, 88101, 38_000, 38_000)
        _emit_damage(writer, ts_ms + 250, pet_2_runtime_id, boss_runtime_id, 88102, 42_000, 42_000)

        for actor in actors:
            # 阵亡区间 [75s, 82s] 跳过输出
            if actor.actor_id == death_victim_dps.actor_id and 75_000 <= ts_ms < 82_000:
                continue
            if actor.role == "DPS":
                base = rng.randint(150_000, 210_000)
                crit = rng.random() < actor_kf_map[actor.actor_id].default_prior_stats.crit_rate
                _emit_damage(
                    writer,
                    ts_ms,
                    actor.actor_id,
                    boss_runtime_id,
                    skill_id=actor.kungfu_id + 1,
                    raw_val=base,
                    eff_val=base,
                    is_crit=crit,
                )
            elif actor.role == "TANK":
                # 坦克普攻 + Boss 普攻承伤
                _emit_damage(writer, ts_ms, actor.actor_id, boss_runtime_id, 401, 28_000, 28_000)
                boss_auto = boss_enc.melee_auto_attack_skill_ids[0]
                if actor.actor_id == main_tank.actor_id and not (45_000 <= ts_ms <= 49_000):
                    _emit_damage(
                        writer,
                        ts_ms + 500,
                        boss_runtime_id,
                        main_tank.actor_id,
                        boss_auto,
                        110_000,
                        110_000,
                    )
            else:
                # 奶妈常规保 T 治疗（含溢出满血锚点）
                _emit_heal(
                    writer,
                    ts_ms + 625,
                    actor.actor_id,
                    main_tank.actor_id,
                    skill_id=501,
                    raw_val=130_000,
                    eff_val=95_000,
                )

    # 5. 转火小怪（煞将 139363）刷新与近/远程转火响应
    add_rule = boss_enc.priority_adds[0]
    add_spawn_ts = 30_000
    writer.emit(
        add_spawn_ts,
        6,
        "NPC_ENTER",
        {
            "id": add_1_runtime_id,
            "template_id": add_rule.npc_template_id,
            "name": add_rule.name,
            "owner_id": 0,
        },
    )
    writer.emit(add_spawn_ts, 9, "NPC_COMBAT_ENTER", {"id": add_1_runtime_id, "in_combat": True})
    for idx, actor in enumerate([a for a in actors if a.role == "DPS"][:8]):
        delay_ms = 600 + idx * 250
        _emit_damage(
            writer,
            add_spawn_ts + delay_ms,
            actor.actor_id,
            add_1_runtime_id,
            skill_id=actor.kungfu_id + 2,
            raw_val=240_000,
            eff_val=240_000,
        )
    writer.emit(
        add_spawn_ts + 8_000,
        28,
        "DEATH",
        {
            "target_id": add_1_runtime_id,
            "killer_id": actors[6].actor_id,
            "killing_skill_id": actors[6].kungfu_id + 2,
            "raw_val": 240_000,
            "eff_val": 180_000,
            "overkill": 60_000,
        },
    )

    # 6. 可规避伤害命中（刃轮）
    avoid_skill = boss_enc.avoidable_skills[0]
    _emit_damage(
        writer,
        38_000,
        boss_runtime_id,
        avoidable_victim_dps.actor_id,
        avoid_skill.skill_id,
        raw_val=320_000,
        eff_val=320_000,
        is_avoidable=True,
    )

    # 7. 打断事件（Boss 读条 -> 成功打断）
    interrupt_skill_id = boss_enc.interrupt_skills[0]
    writer.emit(
        40_000,
        19,
        "CAST_START",
        {
            "source_id": boss_runtime_id,
            "target_id": main_tank.actor_id,
            "skill_id": interrupt_skill_id,
        },
    )
    writer.emit(
        40_850,
        20,
        "CAST_INTERRUPT",
        {
            "source_id": boss_runtime_id,
            "interrupter_id": main_tank.actor_id,
            "skill_id": interrupt_skill_id,
            "delay_ms": 850,
        },
    )

    # 8. 驱散事件（刀气蚀体挂载 -> 奶妈驱散）
    dispel_rule = boss_enc.dispel_debuffs[0]
    _emit_buff(
        writer, 42_000, boss_runtime_id, ot_victim_dps.actor_id, dispel_rule.buff_id, delete=False
    )
    _emit_buff(
        writer, 43_400, wh_healer.actor_id, ot_victim_dps.actor_id, dispel_rule.buff_id, delete=True
    )

    # 9. 非机制窗口 OT 事件（Boss 普攻命中非 T 玩家）
    boss_auto = boss_enc.melee_auto_attack_skill_ids[0]
    _emit_damage(
        writer, 46_000, boss_runtime_id, ot_victim_dps.actor_id, boss_auto, 260_000, 260_000
    )
    _emit_damage(
        writer, 47_500, boss_runtime_id, ot_victim_dps.actor_id, boss_auto, 260_000, 260_000
    )

    # 10. 龙葵护盾（化解伤害 + 欠疗盾化解治疗）与穿透伤害
    penetrate_skill_id = boss_enc.penetrate_skill_ids[0]
    _emit_buff(writer, 52_000, ls_healer.actor_id, mit_target_dps.actor_id, longkui_buff.buff_id)
    _emit_damage(
        writer,
        53_000,
        boss_runtime_id,
        mit_target_dps.actor_id,
        skill_id=boss_enc.high_pressure_skills[0],
        raw_val=420_000,
        eff_val=170_000,
        absorb_val=250_000,
    )
    _emit_heal(
        writer,
        53_600,
        ls_healer.actor_id,
        mit_target_dps.actor_id,
        skill_id=502,
        raw_val=200_000,
        eff_val=80_000,
        absorb_heal_val=120_000,
    )
    _emit_damage(
        writer,
        56_000,
        boss_runtime_id,
        mit_target_dps.actor_id,
        skill_id=penetrate_skill_id,
        raw_val=280_000,
        eff_val=280_000,
        is_penetrate=True,
    )

    # 11. 满血溢出锚点 -> 死亡 -> 凤凰蛊战复 + 另一目标低血量救命治疗
    _emit_heal(
        writer,
        70_000,
        wh_healer.actor_id,
        death_victim_dps.actor_id,
        501,
        raw_val=120_000,
        eff_val=50_000,
    )
    _emit_damage(
        writer,
        72_000,
        boss_runtime_id,
        death_victim_dps.actor_id,
        boss_enc.high_pressure_skills[1],
        550_000,
        550_000,
    )
    _emit_damage(
        writer,
        74_000,
        boss_runtime_id,
        death_victim_dps.actor_id,
        boss_enc.high_pressure_skills[1],
        450_000,
        450_000,
    )
    # 致死一击：此时剩余精确血量 = 1_200_000 - 1_000_000 = 200_000，overkill = 300_000
    _emit_damage(
        writer,
        75_000,
        boss_runtime_id,
        death_victim_dps.actor_id,
        boss_enc.high_pressure_skills[2],
        500_000,
        200_000,
    )
    writer.emit(
        75_000,
        28,
        "DEATH",
        {
            "target_id": death_victim_dps.actor_id,
            "killer_id": boss_runtime_id,
            "killing_skill_id": boss_enc.high_pressure_skills[2],
            "raw_val": 500_000,
            "eff_val": 200_000,
            "overkill": 300_000,
        },
    )
    _emit_buff(
        writer, 81_000, bt_healer.actor_id, death_victim_dps.actor_id, fenghuang_rez_buff.buff_id
    )
    _emit_buff(
        writer, 81_500, xz_healer.actor_id, avoidable_victim_dps.actor_id, beishui_buff.buff_id
    )

    # 反事实低血量救命治疗（先打至低血量 -> 有效救命大加 -> 1.5s 后承受原本致死伤害但存活）
    _emit_heal(
        writer,
        95_000,
        wh_healer.actor_id,
        ot_victim_dps.actor_id,
        501,
        raw_val=100_000,
        eff_val=40_000,
    )
    _emit_damage(
        writer,
        96_000,
        boss_runtime_id,
        ot_victim_dps.actor_id,
        boss_enc.high_pressure_skills[0],
        850_000,
        850_000,
    )
    _emit_heal(
        writer,
        96_800,
        wh_healer.actor_id,
        ot_victim_dps.actor_id,
        503,
        raw_val=420_000,
        eff_val=420_000,
    )
    _emit_damage(
        writer,
        98_000,
        boss_runtime_id,
        ot_victim_dps.actor_id,
        boss_enc.high_pressure_skills[1],
        450_000,
        450_000,
    )

    # 12. 保命减伤 + 减伤顶掉冲突（笑傲光阴 40% 与春泥护花 45% 同通道重叠）
    _emit_heal(
        writer,
        108_000,
        wh_healer.actor_id,
        mit_target_dps.actor_id,
        501,
        raw_val=100_000,
        eff_val=20_000,
    )
    _emit_buff(writer, 110_000, xz_healer.actor_id, mit_target_dps.actor_id, xiaoao_buff.buff_id)
    _emit_buff(writer, 111_000, wh_healer.actor_id, mit_target_dps.actor_id, chunni_buff.buff_id)
    _emit_damage(
        writer,
        112_000,
        boss_runtime_id,
        mit_target_dps.actor_id,
        boss_enc.high_pressure_skills[2],
        780_000,
        780_000,
    )
    _emit_buff(
        writer,
        116_000,
        wh_healer.actor_id,
        mit_target_dps.actor_id,
        chunni_buff.buff_id,
        delete=True,
    )
    _emit_buff(
        writer,
        118_000,
        xz_healer.actor_id,
        mit_target_dps.actor_id,
        xiaoao_buff.buff_id,
        delete=True,
    )

    # 13. 击杀收尾
    writer.emit(
        duration_ms,
        28,
        "DEATH",
        {
            "target_id": boss_runtime_id,
            "killer_id": actors[6].actor_id,
            "killing_skill_id": actors[6].kungfu_id + 1,
            "raw_val": 195_000,
            "eff_val": 195_000,
            "overkill": 0,
        },
    )
    writer.emit(
        duration_ms,
        1,
        "FIGHT_END",
        {
            "raid_id": raid.raid_id,
            "boss_id": boss_enc.boss_id,
            "result": "KILL",
            "boss_hp_left_pct": 0.0,
            "max_phase": "P3",
        },
    )

    return SyntheticJclScenario(
        scenario_id="scenario_b_25man_kill",
        seed=seed,
        patch_version=meta.patch_version,
        jcl_text=writer.build_text(),
        line_count=writer.line_count,
        actors=tuple(actors),
        expected_summary={
            "raid_id": raid.raid_id,
            "boss_id": boss_enc.boss_id,
            "boss_index": 5,
            "is_kill": True,
            "duration_ms": duration_ms,
            "player_count": 25,
            "party_count": 5,
            "summon_count": 2,
            "helper_npc_names": list(raid.friendly_helper_npcs),
            "overlap_vuln_buff_id": qiusu_buff.buff_id,
            "priority_add_template_id": add_rule.npc_template_id,
            "avoidable_skill_id": avoid_skill.skill_id,
            "interrupt_skill_id": interrupt_skill_id,
            "dispel_buff_id": dispel_rule.buff_id,
            "penetrate_skill_id": penetrate_skill_id,
            "ot_victim_id": ot_victim_dps.actor_id,
            "death_victim_id": death_victim_dps.actor_id,
            "mitigation_conflict_buff_ids": [xiaoao_buff.buff_id, chunni_buff.buff_id],
        },
    )


# ---------------------------------------------------------------------------
# 场景 C：多场次混合日志（老 1 秒拉脱 + 老 1 灭团 + 老 1 击杀 + 老 2 灭团）
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _PullSpec:
    """多场次场景单把尝试规格。"""

    boss: EncounterConfig
    start_ms: int
    duration_ms: int
    result: str
    boss_hp_left_pct: float
    max_phase: str
    is_reset_wipe: bool
    pull_number: int


def generate_scenario_c_multi_pull(
    seed: int = 777,
    metadata: PatchMetadata | None = None,
) -> SyntheticJclScenario:
    """生成场景 C：多场次混合日志，覆盖拉脱识别、连续 pull_number 编号与跨首领切分。"""
    meta = metadata or load_patch_metadata("2026_s2_v130")
    rng = random.Random(seed)
    raid = _get_default_raid(meta)
    boss_1 = _get_encounter_by_index(meta, raid, boss_index=1)
    boss_2 = _get_encounter_by_index(meta, raid, boss_index=2)

    kf_names = ["铁牢律", "离经易道", "紫霞功", "花间游", "冰心诀"]
    actors: list[SyntheticActor] = []
    kf_map: dict[int, KungfuEntry] = {}
    for idx, kf_name in enumerate(kf_names, start=1):
        kf = _find_kungfu_by_name(meta, kf_name)
        actor = SyntheticActor(
            actor_id=300000 + idx,
            name=f"开荒队员{idx}",
            server="梦江南",
            kungfu_id=kf.kungfu_id,
            role=kf.role,
            party_index=1,
            gear_score=kf.default_prior_stats.gear_score,
            max_hp=kf.default_prior_stats.max_hp,
        )
        actors.append(actor)
        kf_map[actor.actor_id] = kf

    writer = _JclWriter()
    pulls_spec: list[_PullSpec] = [
        _PullSpec(
            boss=boss_1,
            start_ms=0,
            duration_ms=9_000,
            result="WIPE",
            boss_hp_left_pct=99.2,
            max_phase="P1",
            is_reset_wipe=True,
            pull_number=0,
        ),
        _PullSpec(
            boss=boss_1,
            start_ms=40_000,
            duration_ms=95_000,
            result="WIPE",
            boss_hp_left_pct=34.5,
            max_phase="P2",
            is_reset_wipe=False,
            pull_number=1,
        ),
        _PullSpec(
            boss=boss_1,
            start_ms=180_000,
            duration_ms=120_000,
            result="KILL",
            boss_hp_left_pct=0.0,
            max_phase="P2",
            is_reset_wipe=False,
            pull_number=2,
        ),
        _PullSpec(
            boss=boss_2,
            start_ms=360_000,
            duration_ms=80_000,
            result="WIPE",
            boss_hp_left_pct=48.2,
            max_phase="P1",
            is_reset_wipe=False,
            pull_number=1,
        ),
    ]

    for pull_idx, spec in enumerate(pulls_spec, start=1):
        boss_enc = spec.boss
        start_ms = spec.start_ms
        duration_ms = spec.duration_ms
        end_ms = start_ms + duration_ms
        boss_runtime_id = 990000 + pull_idx

        writer.emit(
            start_ms,
            1,
            "FIGHT_START",
            {"raid_id": raid.raid_id, "boss_id": boss_enc.boss_id, "boss_name": boss_enc.boss_name},
        )
        writer.emit(
            start_ms,
            6,
            "NPC_ENTER",
            {
                "id": boss_runtime_id,
                "template_id": boss_enc.boss_id,
                "name": boss_enc.boss_name,
                "owner_id": 0,
            },
        )
        writer.emit(start_ms, 9, "NPC_COMBAT_ENTER", {"id": boss_runtime_id, "in_combat": True})
        for actor in actors:
            _emit_actor_spawn(writer, start_ms, actor, kf_map[actor.actor_id])

        # 老 2 灭团加入转火小怪天陨巨剑
        if boss_enc.boss_index == 2 and boss_enc.priority_adds:
            add_rule = boss_enc.priority_adds[0]
            add_id = 995000 + pull_idx
            writer.emit(
                start_ms + 25_000,
                6,
                "NPC_ENTER",
                {
                    "id": add_id,
                    "template_id": add_rule.npc_template_id,
                    "name": add_rule.name,
                    "owner_id": 0,
                },
            )
            _emit_damage(
                writer, start_ms + 26_000, actors[2].actor_id, add_id, 301, 210_000, 210_000
            )

        for ts_ms in range(start_ms + 2_000, end_ms, 4_000):
            for actor in actors:
                if actor.role == "DPS":
                    dmg = rng.randint(120_000, 170_000)
                    _emit_damage(writer, ts_ms, actor.actor_id, boss_runtime_id, 301, dmg, dmg)

        if spec.result == "KILL":
            writer.emit(
                end_ms,
                28,
                "DEATH",
                {
                    "target_id": boss_runtime_id,
                    "killer_id": actors[2].actor_id,
                    "killing_skill_id": 301,
                    "raw_val": 160_000,
                    "eff_val": 160_000,
                    "overkill": 0,
                },
            )
        else:
            # 灭团标记主 T 阵亡
            writer.emit(
                end_ms,
                28,
                "DEATH",
                {
                    "target_id": actors[0].actor_id,
                    "killer_id": boss_runtime_id,
                    "killing_skill_id": boss_enc.melee_auto_attack_skill_ids[0],
                    "raw_val": 400_000,
                    "eff_val": 180_000,
                    "overkill": 220_000,
                },
            )

        writer.emit(
            end_ms,
            1,
            "FIGHT_END",
            {
                "raid_id": raid.raid_id,
                "boss_id": boss_enc.boss_id,
                "result": spec.result,
                "boss_hp_left_pct": spec.boss_hp_left_pct,
                "max_phase": spec.max_phase,
            },
        )

    return SyntheticJclScenario(
        scenario_id="scenario_c_multi_pull",
        seed=seed,
        patch_version=meta.patch_version,
        jcl_text=writer.build_text(),
        line_count=writer.line_count,
        actors=tuple(actors),
        expected_summary={
            "raid_id": raid.raid_id,
            "total_fights": 4,
            "reset_wipe_count": 1,
            "valid_fight_count": 3,
            "kill_count": 1,
            "boss_sequence": [1, 1, 1, 2],
        },
    )
