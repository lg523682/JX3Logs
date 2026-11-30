# 04 · V1.0 分步开发流水线与严格大模型 Prompt 手册

> **使用说明**：  
> 本手册将 V1.0 从第一行代码到公网生产上线拆解为 **14 个严格有序、0 断点的原子步骤（Step 01 ~ Step 14）**。  
> 每次让大模型（Antigravity / Claude / GPT / Gemini）执行某一步时：
> 1. 先加载【附录 A：全局 AI 协作约束规则（`AGENTS.md`）】；
> 2. 复制对应 Step 的 **【严格执行 Prompt】** 发给大模型；
> 3. 待模型完成后，执行该 Step 的 **【强制验收命令】**，确认全部通过后再推进到下一步。

---

## 开发到上线总览路线图（14 Steps）

| Step | 阶段目标 | 核心产出 | 依赖 |
| :---: | :--- | :--- | :---: |
| **Step 01** | Monorepo 骨架 + Docker 基础设施 + 合规基线 + `AGENTS.md` | `docker-compose.yml`、FastAPI/React 脚手架、Ruff/Mypy/Vitest、`AGENTS.md` | 无 |
| **Step 02** | 版本化游戏元数据 Schema（英雄洛阳之战实测基线）+ 合成 JCL 生成器 | `game_data/patches/2026_s2_v130/*.json` + Schema 校验器 + 合成 JCL 工具 | Step 01 |
| **Step 03** | 双格式流式解析器（`.jcl` + JX3BOX `.csv`）、多文件拼装、阵眼小队聚类与 Parquet | `core/parser/`（Polars 列式输出 + Parquet 快照写入） | Step 02 |
| **Step 04** | Numba 反事实重演内核（`n/p/r/im/omDPS`）+ 5 大数学门禁 | `core/engine/` + `tests/test_math_invariants.py` | Step 03 |
| **Step 05** | 死亡（缺血量积分）、治疗（溢出/化解/欠疗/救命）、减伤与增益四大核心模块 | `analyzers/{hp_reconstruct,death,healing,mitigation,buffs}.py` + 单测 | Step 04 |
| **Step 06** | 团长工具箱（机制/犯错/转火/打断驱散/战报）+ 个人循环 + 坦克专项 | `analyzers/{mechanics,rotation,tank,summary}.py` + 单测 | Step 05 |
| **Step 07** | T / 治疗 / DPS 分职责个人贡献加权打分引擎 + 预设管理 | `analyzers/scoring.py` + 团内/全站双基准 + 单测 | Step 06 |
| **Step 08** | 数据库模型、Alembic、轻量 JWT 鉴权、压缩炸弹防护、同场指纹去重、ARQ 与冷清理 | `models/`、`workers/{parse,cleanup}_worker.py`、`services/{auth,anonymize,dedup,storage,rate_limit}.py` | Step 07 |
| **Step 09** | 全量 FastAPI 接口（含鉴权、批量拼装上传、进度/尝试历史、角色主页/配装、分心法分位、对比/排行与账单公示） | `api/v1/{auth,site_meta,reports,progression,fights,scoring,characters,stats,compare,rankings}.py` | Step 08 |
| **Step 10** | **前端 UI/UX 设计定稿与 Design Tokens 冻结（不仿照 FFLogs 排版）** | `docs/07_前端UI与交互设计规范.md`、`frontend/src/styles/tokens.css`、移动端响应式规范 | Step 09 |
| **Step 11** | React 前端核心：批量 Gzip 预压缩上传、登录/游客、分 Boss 进度与尝试历史、核心 5 大复盘 Tab | `UploadPage`、`ProgressionPage`、`FightReportPage`（Tab 1/3/4/5/6）与 `<GameIcon />` | Step 10 |
| **Step 12** | React 前端高阶：换人模拟、评分雷达图、机制/循环/T、战报、角色主页/配装、分心法对比、对比与排行 + **Playwright E2E 冒烟** | Tab 2/7/8、`CharacterProfilePage`、`ClassStatsPage`、`ComparePage`、`RankingsPage` + `e2e/` | Step 11 |
| **Step 13** | 100 万行性能压测 + **真实「英雄洛阳之战」5 首领对账** + 合规与中文文档命名审计 | `benchmark_1m_events.py`、`verify_real_luoyang.py`、`scripts/compliance_audit.py` | Step 12 |
| **Step 14** | 生产容器化、Nginx/Caddy 反向代理（HTTPS + SSE）、备份监控、CI 流水线、站长运维 CLI 与上线指南 | `Dockerfile`、`docker-compose.prod.yml`、`nginx/Caddyfile`、`.github/workflows/ci.yml`、`cli/admin.py`、`docs/06_生产部署与运维指南.md` | Step 13 |

---

## Step 01 · Monorepo 项目骨架、基础设施与合规基线

- **前置依赖**：已完成 `02_开发前材料与数据筹备清单.md` 环境确认。
- **【严格执行 Prompt】**：
```text
你是本项目的首席架构师。请严格阅读 docs/01_产品与技术架构开发总纲.md 与 docs/03_工程开发规范与合规门禁.md，仅执行【Step 01：Monorepo 骨架与基础设施初始化】，不要提前编写业务解析器或分析逻辑。

必须完成的产出：
1. 根目录创建：
   - AGENTS.md：直接按本手册附录 A 落盘仓库根目录全局 AI 编码规范；
   - docker-compose.yml：包含 PostgreSQL 16、Redis 7、MinIO（带默认测试桶 jx3logs-local）及健康检查。
   - .env.example 与 .gitignore（严格忽略真实 .jcl 日志、.parquet、本地静态图标挂载目录、.env、__pycache__、node_modules）。
2. backend/ 目录（使用 uv / pyproject.toml 管理 Python 3.12）：
   - 依赖声明：fastapi, uvicorn[standard], pydantic>=2.7, pydantic-settings, sqlalchemy[asyncio], asyncpg, alembic, arq, redis, polars, numpy, numba, pyarrow, structlog, boto3/minio, pytest, pytest-asyncio, httpx, ruff, mypy。
   - app/main.py（含 /health 接口、全局 AppError 异常处理器、CORS 配置）、app/config.py（含上传公平防刷限额配置，不设付费墙）、app/services/rate_limit.py（Redis 公平防刷限流占位）。
   - pyproject.toml 中严格配置 ruff（line-length=100）与 mypy（strict=true）。
3. frontend/ 目录（Vite + React 19 + TypeScript + Tailwind CSS）：
   - 依赖声明：react-router-dom, @tanstack/react-query, zustand, echarts, lucide-react, html-to-image, qrcode, axios, vitest。
   - tsconfig.json 启用 strict=true 与 noUncheckedIndexedAccess=true。
   - 配置 VITE_ICON_SOURCE=jx3_assets（支持一键切换 builtin_svg）与 VITE_ICON_CDN_TEMPLATE 环境变量。
   - 创建轻量解耦的基础布局骨架 <AppShell />（UI 视觉主题与最终排版暂定，通过 CSS Variables 预留主题 Token，不仿照 FFLogs 排版）、低调“支持小站”弹窗/页面占位（注明纯自愿补贴服务器、不绑定功能权限）与全局必选组件 <LegalDisclaimer />（清晰声明本站为非营利玩家免费小站，相关游戏图标与名称著作权归金山软件/西山居所有，附 24 小时联系即删邮箱）。

严禁越界与合规约束：
- 严禁将游戏客户端解包图片提交至公开 Git 仓库（运行时图标走配置化映射或忽略目录）。
- 严禁引入任何付费墙或“赞赏解锁功能”代码。
- 严禁在 Step 01 提前实现 JCL 解析或核心数学公式。
- 完成后自行运行静态检查并报告所有命令执行结果。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest
cd ../frontend && pnpm tsc --noEmit && pnpm build
```

---

## Step 02 · 版本化游戏元数据 Schema 与合成 JCL 生成器

- **前置依赖**：Step 01 全部通过。
- **【严格执行 Prompt】**：
```text
请严格依据 docs/01_产品与技术架构开发总纲.md 第 5.2 节、docs/03_工程开发规范与合规门禁.md 与 docs/05_英雄洛阳之战JCL真实样本协议剖析与功能审计.md（25人英雄·洛阳之战实测 ID 基线），执行【Step 02：版本化游戏元数据与合成 JCL 生成器】。

必须完成的产出：
1. 在 game_data/schema/ 定义 5 份严格的 JSON Schema，并在 game_data/patches/2026_s2_v130/ 下创建合法的初始配置文件（仅含纯数值与分类，严禁抄录大段游戏版权文案）：
   - level_constants.json（含属性换算系数、Boss 默认防御、1.5s GCD 加速档位帧表）
   - raid_registry.json（直接以实测「25人英雄·洛阳之战」为首发副本：老 1 突利和顺 139360 → 老 2 田承嗣 139382 → 老 3 伊曼·寂夜/逐焰 139373/139376 → 老 4 阿史那承庆 139378 → 老 5 史朝义 139365，含实测转火小怪 ID、拉脱阈值与助战 NPC 过滤名单李复/玄天剑符）
   - kungfu_registry.json（含 DPS/HEALER/TANK 代表心法、近远程标识、核心 DOT、大爆发 ID、默认先验属性模板）
   - buff_registry.json（预置 05 文档实测确认的核心增益/易伤/阵眼/减伤/护盾/战复 ID，如庄周梦 23543、秋肃 29294、左旋 20938/29826、寒啸 33210、号令三军 23107/10175、鼎 24742/29827、龙葵 20398、春泥 122、风袖 684 等，明确 scope/stack_rule/snapshot_type/effects）
   - scoring_presets.json（内置 DPS/HEALER/TANK 三套默认权重、开荒保命预设与竞速伐木预设）
   - encounters/boss_01.json ~ boss_05.json（覆盖英雄洛阳之战老 1~老 5 实测技能/转火/高压 AOE 配置）
2. 在 backend/app/core/metadata.py 实现版本化元数据加载器（支持按 patch_version 加载、Pydantic 强类型校验与内存缓存）。
3. 在 backend/tests/fixtures/synthetic_jcl.py 实现高保真合成 JCL 生成器，能够生成以下可复现测试场景（固定随机种子）：
   - 场景 A：2 人极简团（1 纯输出 + 1 纯增益）
   - 场景 B：25 人多乘区混战击杀（含召唤物、双同心法重叠不可叠加易伤、小队阵眼、可规避伤害、转火小怪、打断、驱散、OT、死亡与战复、穿透伤害、低血量救命治疗、保命减伤与减伤顶掉冲突）
   - 场景 C：多场次混合日志（老 1 秒拉脱 + 老 1 灭团 + 老 1 击杀 + 老 2 灭团）
4. 编写 tests/test_metadata.py 验证所有 JSON 均通过 Schema 校验且权重之和严格等于 1.0。

严禁越界约束：
- backend/app/core/metadata.py 严禁依赖 fastapi/sqlalchemy。
- 禁止在任何 JSON 中包含侮辱性文案标签。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_metadata.py -v
```

---

## Step 03 · JCL 流式解析器、首领识别与 Parquet 快照构建

- **前置依赖**：Step 02 全部通过。
- **【严格执行 Prompt】**：
```text
请严格依据 docs/01_产品与技术架构开发总纲.md 第 3.1 节、第 5.1 节、docs/03_工程开发规范与合规门禁.md 与 docs/05_英雄洛阳之战JCL真实样本协议剖析与功能审计.md，执行【Step 03：双格式流式解析器、首领识别与 Parquet 列式快照】。

必须完成的产出（均位于 backend/app/core/parser/，严禁导入 Web/DB 框架）：
1. adapters/（双格式流式适配器，支持 .jcl / .csv / .zip / .gz 及多文件批量拼装）：
   - jcl_raw_adapter.py：茗伊 6 列 Tab + Lua Table 原文件流式读取；
   - jx3box_csv_adapter.py：JX3BOX 导出 34 列 UTF-8 CSV 流式读取（解析 数值详情 中的原始/有效伤害、原始/有效治疗、化解伤害、化解治疗）；
   - 自动识别格式并统一输出标准事件流。
2. fight_splitter.py：
   - 支持单文件多场切分，也支持多文件批量上传按时间与 25 人团员指纹拼装为同一次全通副本进度（老1~老5）；
   - 过滤非首领小怪与配置表助战 NPC（如李复、玄天剑符）；
   - 结合 raid_registry.json 映射 raid_id、boss_index（老1~老5）、boss_id、pull_outcome（KILL / WIPE / RESET_WIPE）、最低剩余血量%、最深到达阶段；
   - **严禁丢弃任何灭团或误开拉脱波次**：全部保留生成 Parquet，并精准提取每把的先手开怪者（first_puller_id，结合 Event 18 仇恨消息与首帧进战/伤害），标记 is_reset_wipe 并连续编号 pull_number；
   - 识别 Boss 无敌期区间，输出 active_duration_ms。
3. entity_resolver.py：
   - 利用原生 owner_id 建立召唤物到主人的映射（Unit -> Owner），将宠物/影子/机关事件归并至 source_id，保留 raw_source_id；
   - 实现阵眼同帧共现聚类器（Formation Co-Occurrence Clustering），自动反推 5 人小队编排；
   - 提取玩家区服/角色名/心法/装分快照；属性缺失时优先支持注入个人导入配装，兜底回退至先验模板并标记 stats_estimated=True；
   - 初步标记疑似老板/早死成员（excluded_from_omdps 默认规则）。
4. snapshot_io.py：将单场事件表保存为符合文档 5.1 节列定义（含 absorb_val、absorb_heal_val、hp_deficit）的 Polars DataFrame 并读写 Zstd 压缩 Parquet 文件。
5. 编写 tests/test_parser.py：基于 Step 02 合成场景及真实格式样例，验证双格式解析一致性、批量拼装、助战 NPC 过滤、阵眼小队聚类、boss_index、pull_number、拉脱标记与 Parquet 读写一致性。

性能约束：
- 禁止使用百万个 Python dict 列表常驻内存，必须分块构建列数组转 Polars DataFrame。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_parser.py -v
```

---

## Step 04 · Numba 反事实重演引擎（n/p/r/im/omDPS）与 5 大数学门禁

- **前置依赖**：Step 03 全部通过。
- **【严格执行 Prompt】**：
```text
你是数值算法专家。请严格按照 docs/01_产品与技术架构开发总纲.md 第 2 章的全部数学公式、第 7.1 节门禁要求及第 11 章参考文献（https://www.jx3box.com/bps/111710 中的 rDPS / 内边际 DPS / 外边际 DPS 定义与性质），执行【Step 04：反事实重演引擎】。这是全系统最核心模块，必须 100% 严谨！

必须完成的产出（位于 backend/app/core/engine/）：
1. multipliers.py（Numba @njit 加速）：
   - 严格实现剑网3多乘区综合倍率 M(e, U)：攻击、破防、无双、双会期望（含圆桌挤压上界）、目标防御/易伤、独立增伤与急速折算；
   - 支持 Buff 叠加规则（MAX_ONLY / STACK / EXCLUSIVE）与快照规则（DYNAMIC / ON_CAST_SNAPSHOT）。
2. counterfactual.py（单遍事件流增量差分内核，Numba @njit 加速）：
   - 一次扫描事件流即可同时算出全团每个成员的：nDPS、pDPS、rDPS（对数权重比例归一化归因）、imDPS（自动消解同源不叠加增益的冗余重叠）以及增益归因矩阵 credit_matrix[provider, receiver]（供桑基图使用）；
   - 必须支持任意时间切片 [start_ms, end_ms]（支撑“献祭时间滑块”与全局时间刷选）。
3. outer_marginal.py：
   - 实现假想 N+1 人团队构造（模式 1：剔除排除名单后的全团有效 DPS 等权事件流均值；模式 2：指定某队友克隆体）；
   - 支持小队增益策略切换（SLOT_REPLACE 顶替槽位模式 / RAID_ONLY 保守模式）；
   - 输出每个成员的 omDPS、虚拟人 imDPS_V(T') 以及换人净收益预测 delta_dps = imDPS_V(T') - omDPS_A；
   - 实现极速“换人模拟器”重算入口（基于预聚合缓存，目标响应 < 200ms）。
4. 编写强制门禁测试 backend/tests/test_math_invariants.py，严格断言全部 5 条数学定律（误差 < 1e-6）：
   - test_rdps_conservation：sum(rDPS) == sum(nDPS)
   - test_two_player_superadditivity：2 人团 imDPS_P + imDPS_B > F(T) 且 rDPS_P == pDPS_P
   - test_pure_dps_equivalence：无增益纯 DPS 满足 imDPS == omDPS == nDPS 且 rDPS == pDPS
   - test_redundant_buff_cancellation：2 人 100% 重叠不可叠加易伤时，移除单人增益边际损失为 0
   - test_swap_gain_identity：暴力重演 (T \ {A}) U {V} 所得差值严格等于 imDPS_V(T') - omDPS_A

严禁妥协约束：
- 严禁写 O(N * E) 重复跑 25 遍事件流的低效实现，必须采用单遍活跃提供者增量差分。
- 若任一数学门禁测试未通过，禁止进入下一步。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_math_invariants.py -v
```

---

## Step 05 · 死亡、治疗、减伤与增益四大核心复盘分析器

- **前置依赖**：Step 04 全部通过。
- **【严格执行 Prompt】**：
```text
请严格按照 docs/01_产品与技术架构开发总纲.md 第 3.3 ~ 3.6 节与 docs/05_英雄洛阳之战JCL真实样本协议剖析与功能审计.md 实测修正结论，执行【Step 05：四大生存与协同分析器】。所有分析器均放在 backend/app/core/analyzers/，统一接收 Parquet 读出的 Polars DataFrame、元数据与可选时间窗口 [start_ms, end_ms]。

必须完成的产出：
1. hp_reconstruct.py & death.py（缺血量积分血量重构 + 死亡复盘）：
   - 实现精确缺血量积分算法（HP Deficit Integration）：以任意溢出治疗点（eff_heal < raw_heal）重置 deficit=0，逐帧累加 eff_dmg、扣减 eff_heal；以死亡帧致死一击的 eff_dmg 作为死亡前瞬间精确血量反向校准（overkill = raw_dmg - eff_dmg）；
   - 提取全部死亡记录（含战复后多次阵亡），标记首死（death_order=1）；
   - 生成致死前 N 秒（默认 15s，精确到逻辑帧）的逐事件流水（承伤/治疗/化解伤害/化解治疗/减伤与易伤变化/Boss 读条/重构瞬时血量%/Overkill）；
   - 实现自动死因标签引擎（机制秒杀如 999,999,999、未开可用减伤、治疗断档、可规避伤害致死、驱散超时、战复追踪）。
2. healing.py（治疗深度分析）：
   - 基于原生 raw_heal / eff_heal 精确计算 Raw HPS、eHPS、Overheal 与溢出率，支持按治疗者/目标/技能拆解；
   - 同步核算护盾化解伤害（absorb_val）与治疗吸收欠疗盾（absorb_heal_val，如龙葵破盾欠疗）；
   - 基于重构缺血量实现低血量急救（<35%）、反事实救命治疗（扣除该次治疗后 2.5s 内承伤致死）、高压 AOE 窗口治疗与保 T 专项统计。
3. mitigation.py（减伤深度分析）：
   - 按减伤通道（普通减伤取 max / 护盾 / 无敌）排除穿透伤害，先剥离化解伤害与基础防御后再反推实际免伤量；
   - 判定空交/低效减伤与反事实保命减伤（剩余血量减去免伤量 <= 0）；
   - 输出全团/主 T 减伤链甘特图区间数据，并显式标出“减伤顶掉重叠浪费区间”与“Boss 高压无减伤空窗”。
4. buffs.py（增益覆盖与协同）：
   - 剔除 Boss 无敌期与目标阵亡期计算有效覆盖率矩阵；
   - 计算每个 DPS 个人大爆发与团队大增益的爆发对齐度评分（0~100）；
   - 战前准备核查（阵眼覆盖/掉阵与小药）：若输入不含进战初始 Buff 快照（如纯增量 CSV），严禁对全程存活未续药玩家误报“未吃小药”，自动切为“已观测/死亡卸除核查模式”。
5. 编写 tests/test_core_analyzers.py，验证缺血量积分血量重构精度、化解治疗核算、反事实救命治疗计数、穿透免伤归零、减伤顶掉检测、常驻小药防误判与死因标签准确命中。

文案合规约束：
- 所有自动诊断标签严禁使用侮辱性或情绪化词汇，保持客观中性。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_core_analyzers.py -v
```

---

## Step 06 · 团长工具箱、个人循环体检与坦克专项分析器

- **前置依赖**：Step 05 全部通过。
- **【严格执行 Prompt】**：
```text
请严格按照 docs/01_产品与技术架构开发总纲.md 第 3.7 ~ 3.8 节，执行【Step 06：团长刚需工具与进阶个人/坦克分析器】。

必须完成的产出（位于 backend/app/core/analyzers/）：
1. mechanics.py（机制与执行力）：
   - 可规避伤害犯错榜（中招次数、总承伤、致死关联、自定义罚款模板汇总结构）；
   - 优先转火目标响应延迟（从 UnitSpawn/解除无敌到首次有效命中的毫秒差，结合近战/远程容差）与转火有效伤占比；
   - 打断明细（成功次数、反应延迟、漏断告警）与驱散明细（有效驱散次数、平均响应延迟、误驱散告警）。
2. rotation.py（个人循环体检）：
   - 基于角色加速档位计算理论 GCD 帧数，扣除读条/通道/无敌/被控帧后得出 GCD 空转率及长停顿清单（>1.5s）；
   - 会心欧非偏差校验：对比实际会心率与理论期望会心率，计算二项分布 Z-score 并估算按理论会心率时的预计 DPS 差值；
   - 核心 DOT 有效覆盖率、总断档时长与提前覆盖浪费次数。
3. tank.py（坦克专项）：
   - 监测 Boss 普攻目标切换，识别非换 T 窗口内的 OT 失控事件（含持续时长、受害者、承伤）及主副 T 强仇衔接链；
   - 主 T 按秒 DTPS 曲线、P95/P99 峰值、承伤变异系数 CV（Spike Index）与 Top 尖刺承伤瞬间（关联当时减伤状态）。
4. summary.py & raid_report.py（灭团/拉脱归因 + 分 Boss 汇总 + 整本总体战报）：
   - 实现灭团/拉脱波次主因自动诊断（误开提前开怪拉脱含先手触发者、减员连锁首死灭团、关键机制失误灭团、DPS 不足狂暴）；
   - 实现**分 Boss 跨波次汇总器**（含所有击杀/灭团/拉脱波次，支持口径切换：输出/治疗均值按有效时长加权，犯错/首死/误开拉脱全波次累计）；
   - 实现**整本总体战斗报告生成器**：产出副本通关总览与耗时拆解、整本「团队贡献大（T/奶/DPS MVP）」总榜、整本「失误多与拉脱归因」总榜（含全部灭团/拉脱波次）、老 1~老 N 一言卡片及适配 QQ/YY/KOOK 复制的中性简明整本/单场文字战报（同步支持匿名模式）。
5. 编写 tests/test_advanced_analyzers.py 覆盖全部模块（特别验证拉脱波次介入失误累计且不扭曲时长加权 DPS 均值）。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_advanced_analyzers.py -v
```

---

## Step 07 · T / 治疗 / DPS 分职责个人贡献加权打分引擎

- **前置依赖**：Step 06 全部通过。
- **【严格执行 Prompt】**：
```text
请严格按照 docs/01_产品与技术架构开发总纲.md 第 3.10 节，执行【Step 07：T / 治疗 / DPS 分职责个人贡献加权评分引擎】。

必须完成的产出（backend/app/core/analyzers/scoring.py）：
1. 独立实现三套职责评分管线（DPS / HEALER / TANK），默认权重严格读取 game_data/.../scoring_presets.json，同时允许调用方传入任意合法自定义权重字典（校验非负且总和为 1.0）：
   - DPS：核心输出与阵容贡献(45%: rDPS 30% + omDPS 15%) / 机制执行与犯错(25%) / 爆发协同与手法(20%) / 生存与战前准备(10%)
   - HEALER：关键治疗质量(35%) / 有效治疗与溢出效率(20%) / 减伤与团队增益(25%) / 驱散机制与生存(20%)
   - TANK：团队增益与边际贡献(35%) / 仇恨控制与机制执行(30%) / 生存与承伤平滑度(25%) / 犯错控制与战前准备(10%)
2. 支持两种标准化基准模式：
   - RAID_RELATIVE（团内相对基准）
   - GLOBAL_KUNGFU（全站同心法 Parse 基准，若 Parse 样本不足自动平滑回退并在 breakdown 标注）
3. 输出结果严格可解释：
   - 总分（0~100 clamp）、评级（S/A/B/C/D）、4 维雷达图得分（均 0~100）、逐项加减分账单列表（每条含维度、原因文案、原始指标值、分值影响，文案必须客观中性）。
4. 编写 tests/test_scoring.py，验证权重校验、自定义权重即时重算、极端犯错/OT/误驱散扣分封顶、雷达图与总分一致性。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_scoring.py -v
```

---

## Step 08 · PostgreSQL 模型、轻量鉴权、上传安全去重、ARQ 异步与真·服务端脱敏

- **前置依赖**：Step 07 全部通过。
- **【严格执行 Prompt】**：
```text
请严格依据 docs/01_产品与技术架构开发总纲.md 第 5.3 节与 docs/03_工程开发规范与合规门禁.md 第 2.4、4、5 节，执行【Step 08：持久化层、轻量账号鉴权、防炸弹与去重、异步队列及安全脱敏服务】。

必须完成的产出：
1. backend/app/models/（SQLAlchemy 2.0 Async ORM + Pydantic v2 Schemas）：
   - 完整建表：users（含密码哈希、角色权限 USER/ADMIN）, character_profiles（区服+角色名、全明星积分、中位分位、Opt-out 退榜标记、claim_user_id）, character_gear_profiles（个人导入/快照配装、面板属性 JSON、奇穴方案）, raid_campaigns, reports（含 share_short_code 唯一短链码、anon_share_token、raid_summary_cache 整本总体总结缓存 JSONB）, fights（含 raid_id, boss_index, pull_number, campaign_pull_number, pull_outcome KILL/WIPE/RESET_WIPE, is_reset_wipe, first_puller_name, wipe_root_cause, max_phase_reached, fight_fingerprint 战斗去重指纹）, fight_participants（含全部 5 维 DPS、治疗/减伤/手法/犯错指标、Parse 分位及 weighted_score/score_grade/score_breakdown）, scoring_presets, death_records, mechanic_events, tank_ot_events, parse_buckets, site_support_meta（动态服务器账单与支持小站鸣谢墙配置）。
   - 生成首版 Alembic 迁移脚本并附完整索引（含 fight_fingerprint 索引）。
2. backend/app/services/：
   - auth.py：轻量注册/登录/JWT 鉴权服务（Argon2/bcrypt 密码哈希 + Access/Refresh Token），明确游客可浏览与匿名上传，写敏感操作（修改个人配装、管理个人自定义评分预设、删除自己报告、发起退榜申请）强制校验登录态与资源归属（防越权）。
   - storage.py：统一对象存储抽象（支持 MinIO/S3 与本地磁盘回退），读写原始压缩日志与 Parquet 快照，内置**流式解压字节上限防护（默认 500MB 熔断，防 Gzip 压缩炸弹）**与 TTL 清理接口。
   - dedup.py：计算确定性战斗指纹 fight_fingerprint = sha256(boss_id + round(start_ts, 30s) + sorted_25_player_ids)，防止同团多人重复上传同一场战斗污染 Parse 桶与击杀次数。
   - anonymize.py：确定性服务端脱敏器（同报告跨场次将角色名稳定映射为 心法#序号，剥离服务器/帮会/原始 ID，清洗战报与死亡流水中的所有真实角色名）。
   - rate_limit.py：基于 Redis 的温和防刷限流器（保护小站服务器不被恶意刷爆，绝不做付费解锁分级）。
3. backend/app/workers/：
   - parse_worker.py（ARQ Worker）：串联 Step 03~07 完整管道（保留全部击杀/灭团/拉脱波次，若角色已导入配装则优先用于反事实乘区与循环校验），自动生成整本总体战报（raid_summary_cache）与分 Boss 汇总；接入 dedup 判定防重复入 Parse 桶（Parse 仅收录有效 KILL 波次），增量更新分首领进度、角色档案（Best/Median % 与全明星积分）与 Parse 桶；每个阶段推送 SSE 进度，异常置 FAILED。
   - cleanup_worker.py（ARQ 定时冷清理任务）：执行三级存储降本策略——自动清理已解析超过 24 小时的原始 .jcl.gz，清理超过 30 天的 Parquet 逐帧快照，永久保留 PostgreSQL 结构化摘要。
4. 编写强制安全与去重门禁 tests/test_security_and_dedup.py：
   - 断言匿名化后的所有嵌套响应 JSON 文本中完全不存在任何原始玩家名子串；
   - 断言未登录或非资源拥有者尝试修改他人配装/预设/退榜状态时返回 401/403；
   - 断言超限 Gzip 压缩炸弹触发 413 熔断不撑爆内存；
   - 断言同场战斗重复上传命中 fight_fingerprint 去重且 Parse 桶样本数不重复增加；
   - 断言触发防刷限流阈值时返回规范 429 错误。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run alembic upgrade head && uv run ruff check . && uv run mypy app && uv run pytest tests/test_security_and_dedup.py -v
```

---

## Step 09 · 全量 FastAPI 业务接口（鉴权、批量拼装、进度/历史、角色/配装、分心法、对比与排行）

- **前置依赖**：Step 08 全部通过。
- **【严格执行 Prompt】**：
```text
请严格依据 docs/01_产品与技术架构开发总纲.md 第 6.1 节，执行【Step 09：FastAPI 全量 REST & SSE 接口层】。

必须完成的产出（backend/app/api/v1/）：
1. auth.py & site_meta.py：
   - POST /auth/register、/auth/login、/auth/refresh、GET /auth/me；
   - GET /site/support-meta：返回动态月度服务器账单公示与纯纪念支持小站鸣谢墙数据。
2. reports.py：支持**单文件或批量多文件一次上传**（自动拼装同团老1~老5全通进度归入同一 report_id，接入压缩炸弹防护与重复战斗提示，含 anonymous 开关与所属 campaign_id）、SSE 实时进度推送、生成公开/匿名只读短链接口、短链解析接口 GET /share/{short_code}（支撑战报二维码扫码精准跳转至整本/分Boss/单波次详情页）、本人删除报告接口。
3. progression.py（三层战斗报告、分 Boss 汇总与尝试历史）：
   - GET /reports/{report_id}/raid-summary：整本总体战斗报告（通关进度、耗时拆解、老1~老N 卡片摘要、整本“团队贡献大”MVP 榜、整本“失误多与拉脱归因”榜，支持 ?include_wipes=&include_reset_wipes= 切换口径）；
   - GET /reports/{report_id}/bosses/{boss_index}/summary：分 Boss 分卷汇总（该首领全部击杀/灭团/拉脱波次与归因明细 + 跨全波次加权贡献与累计失误汇总）；
   - GET /reports/{report_id}/progression：单次报告分首领进度（老1~老N 卡片摘要、击杀状态、把数、最佳血量%）；
   - GET /progression/attempts：支持按 raid_id、boss_index（第几个首领）、campaign_id、player_name、pull_outcome、max_phase、include_reset_wipes 组合查询历史尝试记录，并返回开荒血量收敛曲线序列数据。
4. fights.py：overview、marginal-simulate（实时换人模拟器，支持传排除老板名单/指定替换人/献祭时间/小队增益策略）、deaths、healing、mitigation、buffs、mechanics、rotation/{player_id}、tank（全部支持 ?start_ms=&end_ms= 局部时间重算与 ?anon_token= 服务端脱敏）。
5. scoring.py：评分预设 CRUD（系统预设只读保护 + 登录用户保存个人自定义预设）与 POST /fights/{fight_id}/rescore 实时调权重/切基准重算接口。
6. characters.py & gear_import.py（角色主页与配装导入）：
   - GET /characters/{server}/{name}：返回老 1 ~ 老 N 每个首领的 Best Parse %、Median Parse %、最高 rDPS/nDPS/omDPS/eHPS、击杀次数、全明星积分、周次成长曲线与当前生效配装；
   - POST /characters/{character_id}/gear/import（需登录鉴权）：支持配装器 JSON/编码解析与手动表单导入，校验属性合法性并落库；
   - GET /characters/{character_id}/gear/benchmark：聚合该 Boss 同心法 95%+ 高分玩家的面板属性流派分布并与当前配装对比。
7. stats.py（分心法百分位对比）：
   - GET /stats/kungfu-comparison：按 Boss / 难度 / 指标（rDPS|nDPS|omDPS|eHPS）返回全心法 P25/P50/P75/P90/P95/P99 箱线图分布，以及单心法直方图分位锚点（计算距下一色标差值）。
8. compare.py：多场次日志轴对齐对比（支持按开怪 0s 或指定阶段节点对齐 2~5 场战斗，输出累计伤害差值与压阶段时长差）。
9. rankings.py：全站 Parse 分位排行与全明星积分榜（按 patch_version / boss_id / difficulty / kungfu_id / gear_tier 筛选，自动过滤 is_hidden_opt_out，样本 < 20 返回 is_low_sample=True 提示）及玩家 Opt-out 退榜申请接口（需登录鉴权）。
10. 编写端到端 API 契约测试 tests/test_api_e2e.py（使用 httpx AsyncClient 测试注册登录 -> 批量上传合成日志 -> 解析完成 -> 查询所有核心接口、角色主页、配装导入、分心法对比、账单公示与匿名链接）。
```
- **【强制验收命令】**：
```powershell
cd backend && uv run ruff check . && uv run mypy app && uv run pytest tests/test_api_e2e.py -v
```

---

## Step 10 · 前端 UI/UX 设计定稿与 Design Tokens 冻结（前端编码前置门禁）

- **前置依赖**：Step 09 全部通过，且发起人已确认整体视觉方向。
- **【严格执行 Prompt】**：
```text
你是资深产品设计师与前端设计系统专家。在进入 React 业务页面编码前，执行【Step 10：前端 UI/UX 设计定稿与 Design Tokens 冻结】。
硬性约束：仅参考 FFLogs 的功能逻辑，**严禁照搬 FFLogs 的 UI 风格与页面排版**！

必须完成的产出：
1. 撰写 docs/07_前端UI与交互设计规范.md（严格遵守中文文档命名规范并同步登记至 docs/00_文档总导航.md）：
   - 确立独立原创的视觉语言、色彩系统（背景层级、主强调色、语义色、Parse 分位色标）、字阶与等宽数字排版（tabular-nums）；
   - 确立全局导航形态、8 大复盘 Tab 的信息密度与排版线框（解决数据密集不杂乱问题）；
   - 确立**移动端/窄屏分享页响应式规范**（保证团长把报告链接/战报分享到 QQ 群或微信时，团员手机点开核心总览、死亡摘要与战报卡片清晰可读不挤爆）。
2. 在 frontend/src/styles/tokens.css 与 tailwind.config.ts 中固化全部 CSS Variables Design Tokens 与 ECharts 主题配置（frontend/src/components/charts/chartTheme.ts），确保后续 Step 11/12 零硬编码色值。
3. 停下等待发起人确认设计规范后，再进入 Step 11。
```
- **【强制验收命令】**：
```powershell
cd frontend && pnpm tsc --noEmit && pnpm build
```

---

## Step 11 · React 前端核心（批量 Gzip 预压缩上传、分 Boss 进度与尝试历史、核心 5 大复盘 Tab）

- **前置依赖**：Step 10 设计规范获确认且构建通过。
- **【严格执行 Prompt】**：
```text
你是资深前端可视化工程师。请严格依据 docs/01_产品与技术架构开发总纲.md 第 6.2 节、docs/03_工程开发规范与合规门禁.md 第 3 节与 docs/07_前端UI与交互设计规范.md，执行【Step 11：React 核心复盘前端】。严禁照搬 FFLogs 排版，全部颜色与布局严格读取 Design Tokens！

必须完成的产出（位于 frontend/src/）：
1. API 层与状态层：
   - types/api.ts（严格镜像后端 Pydantic 响应类型，0 any）、api/client.ts（自动附带 JWT 与过期静默刷新）、TanStack Query hooks；
   - stores/useReportStore.ts（管理当前 fightId、全局刷选时间窗 [startMs, endMs]、匿名 token）与 stores/useAuthStore.ts（轻量登录/游客态切换）。
2. 基础视觉与合规组件：
   - 双模式可插拔图标组件 <GameIcon type="kungfu|skill|buff" id={id} />（默认 VITE_ICON_SOURCE=jx3_assets 加载配置化剑三图标映射，加载失败自动降级；切换 VITE_ICON_SOURCE=builtin_svg 时全站无缝呈现原创 SVG + 色块双字徽章）；
   - 心法徽章 <KungfuBadge />、职责图标 <RoleIcon />、全站统一 Parse 色标 <ParseBadge />、全局 <BaseChart />（读取 chartTheme.ts，不硬编码主题色）、页脚 <LegalDisclaimer /> 与从 /site/support-meta 动态拉取数据的 <SupportSiteModal />（月度账单透明进度条 + 纯纪念鸣谢墙）。
3. 页面实现（均需满足移动端分享页基础可读性）：
   - UploadPage.tsx：支持**单文件、批量多选与拖入整个文件夹**上传 .jcl/.csv/.zip（自动拼装老1~老5全通进度），前端**使用浏览器原生 CompressionStream('gzip') 自动预压缩纯文本日志**（显示原始大小 -> 压缩后大小对比），可选“上传即匿名”与绑定开荒战役、SSE 实时进度条与重复日志提示；解析完成后自动跳转至整本总体战斗报告页 RaidSummaryPage。
   - RaidSummaryPage.tsx（**第一层·整本总体战斗报告默认落地页**）：展示整本通关进度与耗时拆解、**整本团队贡献大（T/奶/DPS MVP）榜**、**整本失误多与拉脱归因榜（默认含所有灭团/拉脱波次，支持一键切“仅击杀/含灭团/含拉脱”）**、整本一键总结复制/长图导出，以及老 1 ~ 老 N 分首领分卷卡片（标出击杀/灭团/拉脱次数与主因）。
   - ProgressionPage.tsx（**第二层·分 Boss 汇总与尝试历史**）：点击任意首领展开该首领全波次汇总（含全部拉脱与灭团波次卡片、先手开怪者与灭团主因）、ECharts 开荒血量收敛曲线与尝试历史表（支持筛拉脱/仅看击杀/多选 2~5 把跳转对比，点击任意波次进入第三层单波次复盘）。
   - FightReportPage.tsx 全局顶栏（首领与把数切换器、全局时间区间刷选条、一键匿名分享、战报入口）+ 核心复盘 Tab：
     - Tab 1（输出总览与增益桑基图）：五维 DPS 主表（n/p/r/im/omDPS，tabular-nums 对齐）+ 桑基图；
     - Tab 3（死亡复盘）：死亡列表（高亮首死）+ 致死前 15s 重构血量折线图与逐帧事件表双向高亮联动 + 死因标签；
     - Tab 4（治疗分析）：有效/溢出堆叠图、护盾化解与欠疗吸收对比、反事实救命治疗榜、高压窗口治疗；
     - Tab 5（减伤与承伤）：全团/主 T 减伤链甘特图（叠标 Boss 高压竖线、高亮顶掉冲突与空窗期）；
     - Tab 6（增益与协同）：有效覆盖率热力矩阵、爆发对齐度排行、战前小药（含增量日志防误判提示）/阵眼核查表。

合规与质量红线：
- 严禁出现 any、严禁在业务组件硬编码图标 URL（必须走 <GameIcon />）、严禁往 Git 仓库提交游戏原图二进制、严禁使用侮辱性文案。
```
- **【强制验收命令】**：
```powershell
cd frontend && pnpm tsc --noEmit && pnpm lint && pnpm build
```

---

## Step 12 · React 前端高阶模块 + 个人冲榜生态 + Playwright 全链路 E2E 冒烟测试

- **前置依赖**：Step 11 全部通过。
- **【严格执行 Prompt】**：
```text
请严格依据 docs/01_产品与技术架构开发总纲.md 第 3.2、3.7、3.8、3.10、3.11 节与 docs/07_前端UI与交互设计规范.md，执行【Step 12：高阶交互模块、个人冲榜生态与 Playwright 全链路 E2E 冒烟】。

必须完成的产出（位于 frontend/）：
1. 阵容优化模拟器（嵌入 Tab 1）：
   - 内边际献祭时间滑块（拖动 t_sac 实时调用接口重排献祭优先级）；
   - 外边际换人模拟器（勾选排除老板名单、选择“换出成员 A + 换入目标 V”、切换小队增益策略，实时展示预计团队总 DPS 变化 ΔF 与功能缺失告警）。
2. Tab 2 · 分职责个人贡献加权评分（RoleScoresTab）：
   - 分设 DPS / 治疗 / 坦克 三个独立榜单，展示 0~100 综合分与 S/A/B/C/D 徽章；
   - 支持切换“团内相对 / 全站同心法”基准、切换预设（官方/开荒/竞速）及拖动自定义权重滑块实时调用 /rescore 重算；
   - 点击任意成员滑出右侧抽屉：展示 ECharts 四维能力雷达图 + 透明逐项加减分账单。
3. Tab 7（机制与团长工具）：犯错榜（带自定义扣分/罚款文本一键复制）、转火延迟排行、打断/驱散明细。
4. Tab 8（循环体检与坦克专项）：成员选择器查看 GCD 空转/会心 Z-score/DOT 覆盖；坦克视图展示 OT 事件表、强仇链与承伤平滑度曲线。
5. 一键复盘战报弹窗（components/poster/ReportPosterModal.tsx）：支持整本总体战报、分 Boss 汇总战报与单波次战报三种层级；提供一键复制适配 QQ/YY/KOOK 的文字战报，以及勾选模块后通过 html-to-image 导出高清 PNG 长图卡片；**长图底部必须使用 qrcode 库自动嵌入高容错短链二维码（`/r/{short_code}` + 精准层级参数，匿名模式下强制绑定匿名短链防泄密，附“扫码直达站点查看交互详情”提示与非官方免责小字）**。
6. 个人冲榜与独立页面（功能对标 FFLogs，UI/排版严格遵守 docs/07_前端UI与交互设计规范.md）：
   - CharacterProfilePage.tsx（角色个人主页）：区服+角色名检索、全明星积分与中位分位摘要、老 1 ~ 老 N 首领最佳/中位 Parse % 战绩表（点击定位同心法直方图）、周次成长折线图；内置 <GearImportModal />（配装器 JSON/编码粘贴与手动面板微调）及同心法 95%+ 高分流派属性对标图表。
   - ClassStatsPage.tsx（分心法百分位对比页）：按 Boss/难度切换查看全心法在 P99/P95/P90/P75/P50/P25 下的 rDPS / nDPS / omDPS / eHPS ECharts 箱线图与横条梯队榜。
   - ComparePage.tsx（多场次时间轴对齐对比：开怪/转阶段对齐、累计伤害差值曲线、压阶段时长差）；
   - RankingsPage.tsx（全站 Parse 与全明星排行榜：赛季/Boss/心法/装分档位筛选、冷启动样本提示、登录后 Opt-out 退榜管理）。
7. 编写 Playwright E2E 冒烟测试（frontend/e2e/smoke.spec.ts）：
   - 覆盖桌面端（1440×900）与手机分享视口（390×844）：上传合成日志 -> 等待 SSE 完成 -> 校验整本总体报告/分Boss拉脱汇总/单波次复盘/角色主页/战报二维码短链 `/r/{short_code}` 跳转详情页渲染无控制台报错、匿名短链无真实角色名泄露。
```
- **【强制验收命令】**：
```powershell
cd frontend && pnpm tsc --noEmit && pnpm lint && pnpm build && pnpm test:e2e
```

---

## Step 13 · 百万事件压测、真实「英雄洛阳之战」全通对账与静态合规审计

- **前置依赖**：Step 12 全部通过。
- **【严格执行 Prompt】**：
```text
你是质量保障与数值核验工程师。请执行【Step 13：性能压测、真实样本端到端数值对账与静态合规审计】。

必须完成的产出：
1. 性能压测脚本 backend/tests/benchmark_1m_events.py：
   - 生成 100 万行合成 25 人英雄战斗事件（约 100MB 文本），测量端到端解析 + Parquet 落盘 + Numba 反事实引擎 + 全部 8 大分析器 + 三职责打分的总耗时与峰值内存（验收目标：耗时 <= 8s，峰值内存 <= 1GB），以及换人模拟器重算响应（目标 <= 200ms）。若未达标则剖析瓶颈并优化至达标。
2. 真实样本端到端交叉验证脚本 backend/tests/verify_real_luoyang.py：
   - 使用本地采集的「25人英雄·洛阳之战」全通 5 首领真实样本（突利和顺、田承嗣、伊曼·寂夜/逐焰、阿史那承庆、史朝义，不入 Git 仓库，通过环境变量 REAL_SAMPLE_DIR 指定路径），跑通全链路解析、批量拼装老1~老5进度、rDPS/imDPS/omDPS 5 大数学定律断言、缺血量积分死亡重构、治疗溢出/欠疗与阵眼小队聚类；
   - 与 JX3BOX/茗伊公开总伤/总治疗/死亡次数交叉对账（要求核心总伤与有效治疗误差 < 0.5%）。
3. 静态合规与规范审计脚本 scripts/compliance_audit.py（可接入 CI）：
   - 检查公开 Git 仓库内不存在直接提交的客户端解包图片二进制，且所有图标均通过 <GameIcon /> 渲染；
   - 验证 VITE_ICON_SOURCE=builtin_svg 兜底模式构建与渲染零报错；
   - 扫描代码库是否存在黑名单侮辱性文案词库；
   - 扫描 backend 是否误引入内存读取/抓包/键鼠模拟类违禁依赖，以及是否存在违规付费墙代码；
   - 验证 <LegalDisclaimer />（含版权归属与 24h 联系即删邮箱）在主布局中被渲染；
   - 验证 docs/ 目录下所有 .md 文档严格符合「两位序号_简体中文标题.md」命名规范且全部登记在 docs/00_文档总导航.md。
```
- **【强制验收命令】**：
```powershell
python scripts/compliance_audit.py
cd backend && uv run ruff check . && uv run mypy app && uv run pytest -v && uv run python tests/benchmark_1m_events.py
cd ../frontend && VITE_ICON_SOURCE=builtin_svg pnpm build && pnpm build
```

---

## Step 14 · 生产容器化、反向代理（HTTPS + SSE）、CI 流水线、站长运维 CLI 与上线指南

- **前置依赖**：Step 13 全部通过。
- **【严格执行 Prompt】**：
```text
你是 DevOps 与站点可靠性工程师（SRE）。请执行【Step 14：生产级部署、反向代理、CI 自动化与站长运维体系】，确保小站可直接上线公网并稳定低成本运行。

必须完成的产出：
1. 生产容器化配置：
   - backend/Dockerfile（Python 3.12 多阶段构建，非 root 用户运行，内置 Worker 启动预热脚本 scripts/warmup_numba.py 消除首次请求 Numba 冷编译卡顿）；
   - frontend/Dockerfile（多阶段 pnpm build -> 轻量静态资源镜像）；
   - docker-compose.prod.yml（编排 Nginx/Caddy、FastAPI、ARQ Parse Worker、ARQ Cleanup Cron Worker、PostgreSQL 16、Redis 7、MinIO/外置 OSS，配资源内存限额与健康检查）。
2. 反向代理与 HTTPS 配置（deploy/Caddyfile 与 deploy/nginx.conf 二选一模板）：
   - 自动 HTTPS（Let's Encrypt）、开启静态资源长期缓存与 Brotli/Gzip；
   - 上传路由显式放宽 client_max_body_size 120m；
   - SSE 进度推送路由（/api/v1/reports/*/progress）强制关闭 proxy_buffering off、设置 proxy_read_timeout 300s，确保实时进度条流畅不卡死。
3. 数据备份与基础运维脚本（deploy/scripts/）：
   - backup_pg.sh：PostgreSQL 每日自动 pg_dump + Zstd 压缩并滚动保留 14 天（含一键恢复说明）；
   - check_disk_health.sh：磁盘与 Parquet 存储水位告警脚本。
4. 站长轻量运维 CLI（backend/app/cli/admin.py）：
   - recalc-patch：新赛季更新 game_data/patches/ 后批量重算历史报告并刷新 Parse 桶；
   - delete-report：应急下架违规/版权异议报告（联动清理对象存储与 PG 记录）；
   - update-support-meta：无需改代码更新月度服务器账单进度与「支持小站」鸣谢名单。
5. GitHub Actions CI 流水线（.github/workflows/ci.yml）：
   - PR 与主干推送自动执行：G1（ruff+mypy）、G2（frontend tsc+lint+双模式 build）、G3（5 大数学门禁）、G4（安全与去重门禁）、compliance_audit.py。
6. 编写生产上线文档 docs/06_生产部署与运维指南.md（同步登记至 docs/00_文档总导航.md）：
   - 涵盖 4C8G 轻量云（¥50~150/月）一步部署步骤、国内 ICP 与公安备案指引、HTTPS 证书配置、备份恢复演练、以及收到版权异议时 **1 分钟切换 VITE_ICON_SOURCE=builtin_svg 逃生舱** 的标准 SOP。
```
- **【强制验收命令】**：
```powershell
python scripts/compliance_audit.py
docker compose -f docker-compose.prod.yml config
```

---

## 附录 A · 通用全局 AI 协作规则模板（`AGENTS.md`）

在正式启动 Step 01 时，将下方内容保存至仓库根目录 `AGENTS.md`（并可同步给任何 AI 编码工具作为持久上下文约束）：

```markdown
# AGENTS.md —— 本仓库 AI 编码强制工作规范

1. **唯一事实来源**：任何需求、公式与接口变更必须严格对齐 `docs/01_产品与技术架构开发总纲.md` 与 `docs/03_工程开发规范与合规门禁.md`。
2. **禁止跳步与过度设计**：严格按 `docs/04_V1分步开发流水线与大模型Prompt手册.md` 指定步骤执行，不提前实现后续步骤未要求的功能。
3. **计算引擎纯洁性**：`backend/app/core/` 禁止导入任何 Web/ORM/网络依赖；百万事件热路径必须使用 Polars + Numba `@njit` 单遍增量差分，禁止纯 Python O(N*E) 嵌套循环。
4. **数学门禁不可妥协**：修改 `core/engine/` 后必须运行 `pytest tests/test_math_invariants.py` 确保 5 条数学定律 100% 绿灯。
5. **数据驱动原则**：禁止在业务代码硬编码技能/Buff/Boss/心法数字 ID，必须从 `game_data/patches/` 加载。
6. **真·服务端脱敏**：匿名模式脱敏只在后端序列化层执行，严禁向前端下发真实角色名后仅做前端隐藏。
7. **非营利小站 IP 与社区合规红线**：
   - 全功能 100% 免费，严禁植入付费墙或“赞赏解锁功能”逻辑；
   - 所有游戏图标必须统一走双模式 `<GameIcon />` 组件（默认 `jx3_assets` 配置化映射，同时支持 1 行环境变量切至 `builtin_svg` 兜底；严禁把客户端解包图提交至公开 Git 仓库）；
   - 严禁引入内存读取、抓包、键鼠自动化依赖；
   - 严禁在 UI 或诊断标签中使用侮辱性文案，全局页脚必须常驻 `<LegalDisclaimer />`。
8. **TypeScript 零 `any`**：前端代码必须通过 `pnpm tsc --noEmit && pnpm lint && pnpm build`。
9. **文档统一中文命名规范**：`docs/` 目录下所有新建与维护的 `.md` 文档一律采用 `两位序号_简体中文标题.md` 格式命名（如 `06_生产部署与运维指南.md`）并同步更新 `docs/00_文档总导航.md`，禁止新增纯英文 `.md` 文档。
```

---

## 附录 B · 常见问题纠偏 Prompt 锦囊

当大模型在开发过程中出现以下典型偏差时，直接复制对应纠偏指令：

- **纠偏 1：模型偷懒写 O(25 × E) 循环或放弃 Numba**
  > “你刚才的实现对 25 名玩家分别遍历了全量事件，复杂度是 O(N·E)，且在循环中构造了 Python dict，严重违反 `docs/03_工程开发规范与合规门禁.md` 第 2.2 节。请重构为单遍事件流增量差分（仅对当前事件活跃外部增益提供者集合计算局部差值），并用 Numba `@njit` 编译纯 NumPy 数值数组循环，然后重跑 `benchmark` 和 `test_math_invariants.py`。”
- **纠偏 2：模型硬编码了具体技能/Buff ID**
  > “检测到你在业务代码中硬编码了游戏数字 ID，违反了数据驱动规范。请立即将其抽取到 `game_data/patches/2026_s2_v130/` 对应 JSON 中，并通过 `metadata.py` 加载。”
- **纠偏 3：匿名模式仅做了前端遮罩**
  > “匿名脱敏严禁只在 React 前端隐藏！请把映射下沉至 FastAPI `anonymize.py` 序列化层，并补充单测断言匿名 API 的原始 JSON 响应字符串中不包含任何真实玩家名。”
- **纠偏 4：前端出现了 `any` 或在业务组件写死了图标 URL**
  > “请移除所有 `any` 类型替换为 `frontend/src/types/api.ts` 中的强类型定义；同时移除组件中硬编码的图标 URL，统一改用双模式 `<GameIcon />` 组件，确保切换 `VITE_ICON_SOURCE=builtin_svg` 时可一键无痛兜底。”
