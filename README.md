# JX3Logs —— 剑网3副本战斗日志深度分析平台

> **非营利玩家公益免费小站** · **团长复盘 + 个人冲榜成长双轮驱动** · Python 3.12 + React 19 Monorepo

JX3Logs 面向《剑网3》PVE 副本战斗日志（茗伊原生 `.jcl` 与 JX3BOX 34 列 `.csv`），提供基于**统一反事实重演引擎**的五维输出归因（`nDPS / pDPS / rDPS / imDPS / omDPS`）、分首领进度与开荒收敛追踪、死亡/治疗/减伤/增益/机制复盘、T/治疗/DPS 分职责加权打分，以及角色主页、分心法百分位对比与个人配装校验能力。

全站核心与高阶功能 **100% 永久免费开放**，不设任何付费墙、VIP 档位或“赞赏解锁功能”逻辑。

---

## 核心能力全景（V1.0 规划）

| 模块 | 核心特性 |
| :--- | :--- |
| **五维 DPS 与阵容优化** | 反事实重演引擎计算 `nDPS / pDPS / rDPS / 内边际 imDPS / 外边际 omDPS`、增益归因桑基图、献祭时间滑块、26 人外边际换人模拟器 |
| **分首领进度与尝试历史** | 老 1 ~ 老 N 自动归档、无效拉脱识别过滤、跨 CD 开荒血量收敛曲线、多场次时间轴对齐对比 |
| **生存、治疗与减伤协同** | 缺血量积分逐帧血量重构、致死前 15 秒回放与自动死因诊断、溢出/护盾/欠疗拆解、反事实救命治疗、免伤反推与减伤顶掉冲突甘特图、爆发对齐 |
| **团长刚需工具箱** | 机制犯错榜与罚款辅助模板、转火响应延迟、打断与驱散明细、一键文字/高清长图战报、真·服务端脱敏匿名分享链接 |
| **个人循环、坦克专项与加权打分** | GCD 空转率、会心欧非 Z-score 校验、核心 DOT 覆盖、OT 追踪与承伤平滑度、T / 治疗 / DPS 三职责独立 0~100 可解释评分与雷达图 |
| **个人冲榜生态与配装校验** | 角色个人档案主页（Best % / Median % / 全明星积分）、分心法百分位箱线图对比、个人配装导入与同心法高分流派属性对标 |

> **UI 与排版边界说明**：个人冲榜与统计模块仅借鉴成熟日志站的功能闭环与数据激励机制，前端 UI 视觉主题与页面排版**不仿照 FFLogs**，待后续专项设计定稿后通过 `CSS Variables` 统一注入。

---

## 技术栈与降本架构

- **后端 Web 与任务编排**：Python 3.12 · FastAPI · Uvicorn · Pydantic v2 · SQLAlchemy 2.0 (asyncpg) · Alembic · ARQ · Redis 7 · `structlog`
- **高性能计算内核**：Polars（Rust 列式流式解析）· NumPy · Numba (`@njit` 单遍增量差分反事实计算) · Apache Parquet (Zstd)
- **数据存储与三级冷数据清理**：PostgreSQL 16（永久轻量摘要）+ MinIO/S3（L1 原始压缩日志 24h 自动焚毁 / L2 Parquet 列式快照 15~30d 自动过期）
- **前端工程**：Vite 6 · React 19 · TypeScript (`strict` + `noUncheckedIndexedAccess`) · Tailwind CSS 4 · TanStack Query · Zustand · Apache ECharts · `html-to-image` · Vitest
- **极致带宽降本**：前端上传前通过浏览器原生 `CompressionStream('gzip')` 预压缩大体积文本日志。

---

## Monorepo 目录结构

```text
JX3Logs/
├── .github/workflows/ci.yml        # GitHub Actions 质量门禁（Docker / Backend / Frontend）
├── AGENTS.md                       # AI 辅助编码全局强制约束规则
├── docker-compose.yml              # PostgreSQL 16 + Redis 7 + MinIO（自动初始化 jx3logs-local 桶）
├── .env.example                    # 全站环境变量示例（含公平防刷与双模式图标开关）
├── docs/                           # 全中文命名设计、规范与实测文档体系（00 ~ 05）
├── game_data/                      # 版本化游戏元数据仓库（纯数据驱动，按赛季补丁隔离）
│   ├── schema/                     # JSON Schema 校验定义（Step 02）
│   └── patches/2026_s2_v130/       # 赛季数值常量、副本/心法/增益/评分预设与 Boss 机制表
├── backend/                        # Python 3.12 后端与高性能计算引擎（uv 管理）
│   ├── pyproject.toml              # 依赖声明、ruff (line-length=100)、mypy (strict=true)
│   ├── app/
│   │   ├── main.py                 # FastAPI 入口（/health、全局 AppError 处理、CORS）
│   │   ├── config.py               # 环境配置与公平防刷限额（无付费墙）
│   │   ├── exceptions.py           # 统一业务异常基类 AppError
│   │   ├── logging_config.py       # structlog JSON 结构化日志
│   │   ├── api/v1/                 # REST & SSE 路由（Step 09）
│   │   ├── core/                   # 纯内存计算层（严禁导入 Web/DB 框架）
│   │   │   ├── parser/             # 双格式 JCL 流式解析器（Step 03）
│   │   │   ├── engine/             # Numba 反事实重演内核（Step 04）
│   │   │   └── analyzers/          # 死亡/治疗/减伤/增益/机制/循环/坦克/评分分析器（Step 05~07）
│   │   ├── models/                 # SQLAlchemy ORM & Pydantic Schemas（Step 08）
│   │   ├── services/               # rate_limit.py（公平防刷限流占位）及业务服务
│   │   └── workers/                # ARQ 解析与冷数据清理 Worker（Step 08）
│   └── tests/                      # 单元、安全与 5 大数学门禁测试
├── frontend/                       # React 19 + Vite 6 + TypeScript 前端（pnpm 管理）
│   ├── package.json
│   ├── tsconfig.json               # strict=true + noUncheckedIndexedAccess=true
│   └── src/
│       ├── styles/tokens.css       # CSS Variables 主题 Token 占位
│       ├── config/                 # 环境变量解析、Parse 色标常量表
│       ├── api/                    # Axios + TanStack Query 接口层
│       ├── stores/                 # Zustand 全局 UI 交互状态
│       ├── components/             # AppShell、GameIcon、LegalDisclaimer、SupportStationModal 等
│       └── pages/                  # 页面路由与复盘视图
└── scripts/                        # 合规审计与工程自动化脚本（Step 12）
```

---

## 快速开始

### 1. 前置环境

- Docker & Docker Compose
- Python 3.12 + [uv](https://docs.astral.sh/uv/)
- Node.js 22+ + [pnpm](https://pnpm.io/)

### 2. 配置环境变量与启动本地基础设施

```powershell
# 1) 复制环境变量模板（请勿提交真实 .env）
Copy-Item .env.example .env
Copy-Item frontend/.env.example frontend/.env.local

# 2) 启动 PostgreSQL 16、Redis 7、MinIO（自动创建默认桶 jx3logs-local）
docker compose up -d
```

### 3. 启动后端服务

```powershell
cd backend
uv sync --python 3.12
uv run uvicorn app.main:app --reload --port 8000
# 访问健康检查：http://localhost:8000/health
```

### 4. 启动前端开发服务

```powershell
cd frontend
pnpm install
pnpm dev
# 默认访问：http://localhost:5173
```

---

## 质量门禁与本地检查命令

```powershell
# Docker Compose 配置校验
docker compose config -q

# 后端静态检查与单元测试（G1）
cd backend
uv run ruff check .
uv run mypy app
uv run pytest -v

# 前端静态检查、单测与双模式构建验证（G2）
cd ../frontend
pnpm tsc --noEmit
pnpm lint
pnpm test -- --run
pnpm build

# 验证 1 分钟一键切换原创 SVG 图标逃生舱模式
$env:VITE_ICON_SOURCE="builtin_svg"
pnpm build
```

---

## V1.0 开发到上线路线图（14 Steps）

- [x] **Step 01**：Monorepo 骨架、Docker 基础设施、Ruff/Mypy/Vitest/CI 配置与合规基线
- [x] **Step 02**：版本化游戏元数据 JSON Schema（`2026_s2_v130`）与高保真合成 JCL 生成器
- [x] **Step 03**：双格式（`.jcl` / `.csv`）流式解析器、多文件拼装、阵眼小队聚类与 Parquet 快照
- [x] **Step 04**：Numba 反事实重演引擎（`n/p/r/im/omDPS`）与 5 大数学性质门禁测试
- [x] **Step 05**：缺血量积分血量重构与死亡、治疗、减伤、增益四大核心分析器
- [x] **Step 06**：团长工具箱（机制/犯错/转火/打断驱散/战报）、个人循环体检与坦克专项
- [x] **Step 07**：T / 治疗 / DPS 分职责个人贡献加权打分引擎与预设管理
- [x] **Step 08**：PostgreSQL 模型、Alembic 迁移、轻量 JWT 鉴权、压缩炸弹防护、同场指纹去重、ARQ 与冷清理
- [ ] **Step 09**：全量 FastAPI 接口（鉴权、批量拼装上传、进度/尝试历史、角色主页/配装、分心法分位与账单公示）
- [ ] **Step 10**：前端 UI/UX 设计定稿与 Design Tokens 冻结（不仿照 FFLogs 排版）
- [ ] **Step 11**：React 前端核心（批量 Gzip 上传、登录/游客、分 Boss 进度与前 5 个复盘 Tab）
- [ ] **Step 12**：React 前端高阶（换人模拟器、评分雷达图、战报、角色主页/排行对比 + Playwright E2E 冒烟）
- [ ] **Step 13**：100 万行性能压测、真实「英雄洛阳之战」5 首领对账与合规/中文文档命名审计
- [ ] **Step 14**：生产容器化、Nginx/Caddy 反向代理（HTTPS + SSE）、备份监控、CI 与站长运维指南

---

## 文档体系

项目设计、规范与实测基线统一存放于 `docs/` 目录（遵循 `两位序号_简体中文标题.md` 命名规范）：

- [00_文档总导航.md](docs/00_文档总导航.md) —— 文档体系总览与阅读顺序
- [01_产品与技术架构开发总纲.md](docs/01_产品与技术架构开发总纲.md) —— 唯一事实来源（需求、数学模型、架构、降本与 IP 风控）
- [02_开发前材料与数据筹备清单.md](docs/02_开发前材料与数据筹备清单.md) —— 实战样本、赛季元数据与开发环境筹备清单
- [03_工程开发规范与合规门禁.md](docs/03_工程开发规范与合规门禁.md) —— 代码规范、性能铁律、匿名安全与测试门禁
- [04_V1分步开发流水线与大模型Prompt手册.md](docs/04_V1分步开发流水线与大模型Prompt手册.md) —— 14 步从研发到上线全闭环原子化开发流水线与验收清单
- [05_英雄洛阳之战JCL真实样本协议剖析与功能审计.md](docs/05_英雄洛阳之战JCL真实样本协议剖析与功能审计.md) —— 182 万行全通日志实测协议剖析与修正结论

---

## 非营利声明、IP 合规与免责条款

1. **全功能永久免费**：本站为玩家自发维护的非营利性免费副本复盘小站，严禁付费墙、VIP 档位或将“支持小站”与功能权限/限额放宽绑定；公平防刷限流仅用于保护服务器稳定运行。
2. **源码仓洁净与双模式图标逃生舱**：本 Git 仓库**不包含任何游戏客户端解包图片**。前端统一通过 `<GameIcon />` 加载运行时配置化图标，支持设置 `VITE_ICON_SOURCE=builtin_svg` 一键全站切换为 100% 原创 SVG 徽章。
3. **客户端安全与隐私护栏**：仅解析用户主动上传的本地战斗日志文件（BYOD），严禁任何内存读取、抓包或自动化脚本；默认主推服务端真脱敏匿名分享，并支持玩家本人退榜隐藏。
4. **著作权归属与 24 小时联系即删**：《剑网3》相关门派、心法、技能、气劲图标及名称著作权均归**金山软件 / 西山居**所有。若版权方或相关权利人认为存在不当使用，请通过站内页脚 `<LegalDisclaimer />` 公示的联系邮箱告知，我们将在 **24 小时内立即下架处理**。

---

## 参考文献

- **JX3BOX BPS 专栏 #111710** —— `rDPS`、内边际 DPS（imDPS）与外边际 DPS（omDPS）理论定义与核心性质：<https://www.jx3box.com/bps/111710>
