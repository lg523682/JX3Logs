import { HeartHandshake, Server, X } from "lucide-react";

export interface SupportStationContentProps {
  readonly compact?: boolean;
}

/**
 * “支持小站”核心说明内容（弹窗与独立占位页复用）。
 * 合规红线：严禁绑定任何功能权限、解析提速或限额放宽。
 */
export function SupportStationContent({ compact = false }: SupportStationContentProps) {
  return (
    <div className={compact ? "space-y-4 text-sm" : "space-y-6 text-sm"}>
      <div
        className="rounded-lg border p-4"
        style={{
          backgroundColor: "var(--jx-accent-soft)",
          borderColor: "var(--jx-border-default)",
        }}
      >
        <p className="m-0 font-medium" style={{ color: "var(--jx-text-primary)" }}>
          全功能 100% 永久免费 · 纯自愿补贴服务器开销
        </p>
        <p className="mt-1.5 mb-0 leading-relaxed" style={{ color: "var(--jx-text-secondary)" }}>
          JX3Logs 是非营利玩家公益小站。您的自愿支持仅用于补贴云服务器、对象存储与网络带宽费用，
          <strong>严格不绑定任何功能权限、解析加速或限额放宽</strong>，所有玩家享受完全一致的功能体验。
        </p>
      </div>

      <div className="grid gap-4 sm:grid-cols-2">
        <section
          className="rounded-lg border p-4"
          style={{
            backgroundColor: "var(--jx-bg-subtle)",
            borderColor: "var(--jx-border-default)",
          }}
        >
          <div className="flex items-center gap-2 font-medium">
            <HeartHandshake className="h-4 w-4" aria-hidden="true" />
            <span>自愿赞赏入口（占位）</span>
          </div>
          <p className="mt-2 mb-0 text-xs leading-relaxed" style={{ color: "var(--jx-text-muted)" }}>
            后续上线前将在此接入爱发电 / 微信赞赏码（纯自愿，无任何商业服务承诺或特权解锁）。
          </p>
        </section>

        <section
          className="rounded-lg border p-4"
          style={{
            backgroundColor: "var(--jx-bg-subtle)",
            borderColor: "var(--jx-border-default)",
          }}
        >
          <div className="flex items-center gap-2 font-medium">
            <Server className="h-4 w-4" aria-hidden="true" />
            <span>月度收支公示与鸣谢墙（占位）</span>
          </div>
          <p className="mt-2 mb-0 text-xs leading-relaxed" style={{ color: "var(--jx-text-muted)" }}>
            后续将定期公示小站月度服务器账单与支持进度，并为愿意留名的热心玩家提供纯纪念性质的鸣谢展示。
          </p>
        </section>
      </div>
    </div>
  );
}

export interface SupportStationModalProps {
  readonly open: boolean;
  readonly onClose: () => void;
}

/**
 * 低调的“支持小站”弹窗占位组件。
 */
export function SupportStationModal({ open, onClose }: SupportStationModalProps) {
  if (!open) {
    return null;
  }

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-labelledby="support-station-modal-title"
      className="fixed inset-0 z-50 flex items-center justify-center p-4"
      style={{ backgroundColor: "rgba(15, 23, 42, 0.45)" }}
      onClick={onClose}
    >
      <div
        className="w-full max-w-lg border p-5"
        style={{
          backgroundColor: "var(--jx-bg-surface)",
          borderColor: "var(--jx-border-default)",
          borderRadius: "var(--jx-radius-lg)",
          boxShadow: "var(--jx-shadow-modal)",
        }}
        onClick={(event) => event.stopPropagation()}
      >
        <div className="mb-4 flex items-center justify-between gap-3">
          <h2
            id="support-station-modal-title"
            className="m-0 text-base font-semibold"
            style={{ color: "var(--jx-text-primary)" }}
          >
            支持小站（纯自愿）
          </h2>
          <button
            type="button"
            onClick={onClose}
            aria-label="关闭支持小站弹窗"
            className="inline-flex h-8 w-8 cursor-pointer items-center justify-center rounded-md border"
            style={{
              backgroundColor: "var(--jx-bg-subtle)",
              borderColor: "var(--jx-border-default)",
              color: "var(--jx-text-secondary)",
            }}
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>

        <SupportStationContent compact />
      </div>
    </div>
  );
}
