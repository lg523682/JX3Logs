import { ShieldCheck } from "lucide-react";

import { getAppEnv } from "../config/env";

export interface LegalDisclaimerProps {
  readonly emailOverride?: string;
}

/**
 * 全局必选合规免责声明组件（挂载于 AppShell 页脚）：
 * 明确非营利玩家免费小站定位、金山软件/西山居知识产权归属与 24 小时联系即删通道。
 */
export function LegalDisclaimer({ emailOverride }: LegalDisclaimerProps) {
  const takedownEmail = emailOverride?.trim() || getAppEnv().takedownEmail;

  return (
    <footer
      aria-label="法律与版权免责声明"
      className="mt-auto border-t px-4 py-6 text-xs leading-relaxed"
      style={{
        backgroundColor: "var(--jx-bg-surface)",
        borderColor: "var(--jx-border-default)",
        color: "var(--jx-text-secondary)",
      }}
    >
      <div
        className="mx-auto flex flex-col gap-2"
        style={{ maxWidth: "var(--jx-shell-max-width)" }}
      >
        <div
          className="flex items-center gap-2 font-medium"
          style={{ color: "var(--jx-text-primary)" }}
        >
          <ShieldCheck className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>非营利玩家免费小站 · 版权归属与联系即删声明</span>
        </div>

        <p className="m-0">
          本站（JX3Logs）为玩家自发维护的<strong>非营利性免费副本战斗日志复盘小站</strong>
          ，非西山居 / 金山软件官方产品。全站所有分析功能均面向玩家永久免费开放，不设付费墙或特权分级。
        </p>

        <p className="m-0">
          页面中涉及的《剑网3》门派、心法、技能、气劲（Buff）图标与相关名称著作权及知识产权均归
          <strong>金山软件 / 西山居</strong>
          所有。若版权方或相关权利人认为本站存在不当使用，请发送邮件至{" "}
          <a
            href={`mailto:${takedownEmail}`}
            className="underline"
            style={{ color: "var(--jx-accent-primary)" }}
          >
            {takedownEmail}
          </a>
          ，我们承诺在 <strong>24 小时内立即下架处理</strong>。
        </p>
      </div>
    </footer>
  );
}
