"""Step 02 元数据 Schema 门禁、纯洁性审计与合成 JCL 生成器验收测试。"""

from __future__ import annotations

import ast
import json
import math
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from app.core.metadata import (
    RoleWeights,
    clear_metadata_cache,
    load_patch_metadata,
    resolve_default_game_data_root,
)
from tests.fixtures.synthetic_jcl import (
    generate_scenario_a_minimal_duo,
    generate_scenario_b_25man_kill,
    generate_scenario_c_multi_pull,
)

PATCH_VERSION = "2026_s2_v130"
FORBIDDEN_CORE_IMPORTS = frozenset({"fastapi", "sqlalchemy", "redis", "httpx", "starlette", "arq"})
INSULT_BLACKLIST = ("演员", "毒瘤", "混子", "坑货", "废物", "垃圾", "菜鸡", "蠢货")


def _load_json(path: Path) -> object:
    return json.loads(path.read_text(encoding="utf-8"))


def test_all_patch_json_files_pass_json_schema_validation() -> None:
    """验证 2026_s2_v130 补丁下全部 JSON 文件 100% 通过对应 JSON Schema 校验。"""
    game_data_root = resolve_default_game_data_root()
    schema_dir = game_data_root / "schema"
    patch_dir = game_data_root / "patches" / PATCH_VERSION

    top_level_pairs = (
        ("level_constants.schema.json", "level_constants.json"),
        ("raid_registry.schema.json", "raid_registry.json"),
        ("kungfu_registry.schema.json", "kungfu_registry.json"),
        ("buff_registry.schema.json", "buff_registry.json"),
        ("scoring_presets.schema.json", "scoring_presets.json"),
    )

    for schema_file, data_file in top_level_pairs:
        schema = _load_json(schema_dir / schema_file)
        assert isinstance(schema, dict)
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)

        data = _load_json(patch_dir / data_file)
        errors = list(validator.iter_errors(data))
        assert not errors, f"{data_file} Schema 校验失败: {[e.message for e in errors]}"

    # 同步校验 encounters/boss_01.json ~ boss_05.json
    encounter_schema = _load_json(schema_dir / "encounter.schema.json")
    assert isinstance(encounter_schema, dict)
    Draft202012Validator.check_schema(encounter_schema)
    encounter_validator = Draft202012Validator(encounter_schema)

    encounter_files = sorted((patch_dir / "encounters").glob("boss_*.json"))
    assert len(encounter_files) == 5, f"预期 5 份首领机制文件，实际为 {len(encounter_files)}"
    for enc_path in encounter_files:
        enc_data = _load_json(enc_path)
        errors = list(encounter_validator.iter_errors(enc_data))
        assert not errors, f"{enc_path.name} Schema 校验失败: {[e.message for e in errors]}"


def test_scoring_preset_weights_sum_strictly_to_one() -> None:
    """验证每套评分预设的 DPS / HEALER / TANK 维度权重之和严格等于 1.0。"""
    clear_metadata_cache()
    meta = load_patch_metadata(PATCH_VERSION)

    assert len(meta.scoring_presets.presets) >= 3
    preset_keys = {p.preset_key for p in meta.scoring_presets.presets}
    assert {"official_default", "progression_survival", "speedrun_farm"}.issubset(preset_keys)

    for preset in meta.scoring_presets.presets:
        for role in ("DPS", "HEALER", "TANK"):
            dims = preset.role_weights.for_role(role)
            total = sum(d.weight for d in dims)
            assert math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-12), (
                f"预设 {preset.preset_key} 职责 {role} 权重之和为 {total}"
            )

    # 反向校验：权重之和不为 1.0 时模型必须拒绝
    with pytest.raises(ValidationError):
        RoleWeights.model_validate(
            {
                "DPS": [
                    {"key": "a", "label": "输出", "weight": 0.6, "sub_metrics": ["rdps"]},
                    {"key": "b", "label": "机制", "weight": 0.3, "sub_metrics": ["mech"]},
                ],
                "HEALER": [{"key": "h", "label": "治疗", "weight": 1.0, "sub_metrics": ["ehps"]}],
                "TANK": [{"key": "t", "label": "仇恨", "weight": 1.0, "sub_metrics": ["ot"]}],
            }
        )


def test_metadata_loader_cache_and_luoyang_baseline_ids() -> None:
    """验证版本化加载器内存缓存、英雄洛阳之战 5 首领实测 ID 与核心 Buff 基线。"""
    clear_metadata_cache()
    meta_1 = load_patch_metadata(PATCH_VERSION)
    meta_2 = load_patch_metadata(PATCH_VERSION)
    assert meta_1 is meta_2

    # 验证 25人英雄·洛阳之战 老 1 ~ 老 5 实测 ID
    raid = meta_1.raid_registry.raids[0]
    assert raid.raid_name == "25人英雄·洛阳之战"
    assert set(raid.friendly_helper_npcs) >= {"李复", "玄天剑符"}
    assert [(b.boss_index, b.boss_id) for b in raid.bosses] == [
        (1, 139360),
        (2, 139382),
        (3, 139373),
        (4, 139378),
        (5, 139365),
    ]
    # 老 3 双生 Boss 备选 ID 可直查
    assert meta_1.get_encounter(139376) is meta_1.get_encounter(139373)

    # 验证 05 文档实测确认的核心 Buff ID 全部已入库
    required_buff_ids = {
        23543,  # 庄周梦
        29294,  # 秋肃
        20938,  # 左旋右转
        29826,  # 左旋右转·无双
        33210,  # 寒啸千军
        23107,  # 号令三军
        10175,  # 号令三军·三鼓
        24742,  # 仙王蛊鼎
        29827,  # 仙王蛊鼎·增伤
        20398,  # 龙葵
        122,  # 春泥护花
        684,  # 风袖低昂
    }
    assert required_buff_ids.issubset(meta_1.buff_by_id.keys())
    assert len(meta_1.formation_buff_ids()) >= 5
    assert len(meta_1.battle_rez_buff_ids()) >= 4

    # 验证 1.5s GCD 加速档位解析
    assert meta_1.level_constants.resolve_gcd_frames(0) == 24
    assert meta_1.level_constants.resolve_gcd_frames(206) == 23
    assert meta_1.level_constants.resolve_gcd_frames(38451) == 20


def test_metadata_module_has_no_web_or_db_imports() -> None:
    """核心计算层纯洁性门禁：backend/app/core/metadata.py 严禁导入 Web/ORM 框架。"""
    metadata_py = Path(__file__).resolve().parents[1] / "app" / "core" / "metadata.py"
    tree = ast.parse(metadata_py.read_text(encoding="utf-8"))

    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    leaked = imported_roots & FORBIDDEN_CORE_IMPORTS
    assert not leaked, f"metadata.py 违规导入外部 Web/DB 依赖: {leaked}"


def test_game_data_json_contains_no_insulting_labels() -> None:
    """合规红线门禁：所有元数据 JSON 不得出现侮辱性/情绪化文案标签。"""
    patch_dir = resolve_default_game_data_root() / "patches" / PATCH_VERSION
    for json_path in sorted(patch_dir.rglob("*.json")):
        content = json_path.read_text(encoding="utf-8")
        for banned in INSULT_BLACKLIST:
            assert banned not in content, f"{json_path.name} 包含禁用侮辱性文案: {banned!r}"


def test_synthetic_jcl_scenarios_reproducible_and_complete() -> None:
    """验证高保真合成 JCL 生成器的三大场景完全可复现且包含全部测试要素。"""
    meta = load_patch_metadata(PATCH_VERSION)

    # 场景 A：固定种子可复现、2 人极简团
    sc_a1 = generate_scenario_a_minimal_duo(seed=42, metadata=meta)
    sc_a2 = generate_scenario_a_minimal_duo(seed=42, metadata=meta)
    assert sc_a1.jcl_text == sc_a2.jcl_text
    assert len(sc_a1.actors) == 2
    assert all(len(line.split("\t")) == 6 for line in sc_a1.jcl_text.strip().splitlines())

    # 场景 B：25 人全机制要素覆盖
    sc_b1 = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    sc_b2 = generate_scenario_b_25man_kill(seed=2026, metadata=meta)
    assert sc_b1.jcl_text == sc_b2.jcl_text
    assert len(sc_b1.actors) == 25
    assert all(len(line.split("\t")) == 6 for line in sc_b1.jcl_text.strip().splitlines())
    assert "owner_id=200008" in sc_b1.jcl_text  # 召唤物归属
    assert "buff_id=29294" in sc_b1.jcl_text  # 双人重叠不可叠加易伤秋肃
    assert "CAST_INTERRUPT" in sc_b1.jcl_text  # 打断事件
    assert "is_penetrate=true" in sc_b1.jcl_text  # 穿透伤害
    assert "is_avoidable=true" in sc_b1.jcl_text  # 可规避伤害
    assert "absorb_val=250000" in sc_b1.jcl_text  # 护盾化解伤害
    assert "absorb_heal_val=120000" in sc_b1.jcl_text  # 欠疗盾化解治疗
    assert "overkill=300000" in sc_b1.jcl_text  # 死亡精准过量致死
    assert 'name="李复"' in sc_b1.jcl_text  # 助战 NPC 混入测试

    # 场景 C：4 场次混合日志（老 1 秒拉脱 + 灭团 + 击杀 + 老 2 灭团）
    sc_c1 = generate_scenario_c_multi_pull(seed=777, metadata=meta)
    sc_c2 = generate_scenario_c_multi_pull(seed=777, metadata=meta)
    assert sc_c1.jcl_text == sc_c2.jcl_text
    assert sc_c1.jcl_text.count("\tFIGHT_START\t") == 4
    assert sc_c1.jcl_text.count("\tFIGHT_END\t") == 4
    assert sc_c1.jcl_text.count('result="KILL"') == 1
    assert sc_c1.jcl_text.count('result="WIPE"') == 3
    assert "boss_id=139360" in sc_c1.jcl_text
    assert "boss_id=139382" in sc_c1.jcl_text
