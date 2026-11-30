import { GameIcon } from "../components/GameIcon";
import { getAppEnv } from "../config/env";

/**
 * Step 01 基础骨架首页占位（不提前实现任何日志解析或分析面板）。
 */
export function HomePlaceholderPage() {
  const env = getAppEnv();

  return (
    <div className="space-y-6">
      <section
        className="border p-6"
        style={{
          backgroundColor: "var(--jx-bg-surface)",
          borderColor: "var(--jx-border-default)",
          borderRadius: "var(--jx-radius-md)",
        }}
      >
        <h1 className="m-0 text-xl font-semibold" style={{ color: "var(--jx-text-primary)" }}>
          JX3Logs · 基础设施与前端骨架已就绪
        </h1>
        <p className="mt-2 mb-0 text-sm leading-relaxed" style={{ color: "var(--jx-text-secondary)" }}>
          当前处于 <strong>Step 01</strong>（Monorepo 骨架、基础设施与合规基线）阶段。UI 视觉主题与最终排版将由后续专项设计稿通过 CSS Variables 统一注入，业务解析与多维复盘视图将在后续步骤按序接入。
        </p>
      </section>

      <section
        className="border p-6"
        style={{
          backgroundColor: "var(--jx-bg-surface)",
          borderColor: "var(--jx-border-default)",
          borderRadius: "var(--jx-radius-md)",
        }}
      >
        <h2 className="m-0 text-base font-semibold">双模式图标组件（IP 逃生舱）状态</h2>
        <p className="mt-1.5 mb-4 text-xs" style={{ color: "var(--jx-text-muted)" }}>
          当前环境变量 <code className="jx-tabular-nums">VITE_ICON_SOURCE={env.iconSource}</code>，支持通过 1 行环境变量无痛切换 <code>jx3_assets</code> 与 <code>builtin_svg</code>。
        </p>

        <div className="flex flex-wrap items-center gap-4 text-sm">
          <div className="flex items-center gap-2">
            <GameIcon type="kungfu" id={10000} label="心法示例" />
            <span>心法占位</span>
          </div>
          <div className="flex items-center gap-2">
            <GameIcon type="skill" id={20000} label="技能示例" />
            <span>技能占位</span>
          </div>
          <div className="flex items-center gap-2">
            <GameIcon type="buff" id={30000} label="增益示例" />
            <span>气劲占位</span>
          </div>
        </div>
      </section>
    </div>
  );
}
