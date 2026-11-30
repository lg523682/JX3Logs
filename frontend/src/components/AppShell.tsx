import { HeartHandshake } from "lucide-react";
import { Link, Outlet } from "react-router-dom";

import { useAppStore } from "../stores/appStore";
import { LegalDisclaimer } from "./LegalDisclaimer";
import { SupportStationModal } from "./SupportStationModal";

/**
 * 轻量解耦的基础布局骨架 <AppShell />：
 * - 所有配色与几何尺寸均通过 CSS Variables 预留主题 Token，不硬编码视觉风格，也不仿照 FFLogs 排版；
 * - 顶栏提供低调“支持小站”弹窗入口与独立占位页链接；
 * - 页脚强制常驻 <LegalDisclaimer /> 合规免责声明组件。
 */
export function AppShell() {
  const supportModalOpen = useAppStore((state) => state.supportModalOpen);
  const openSupportModal = useAppStore((state) => state.openSupportModal);
  const closeSupportModal = useAppStore((state) => state.closeSupportModal);

  return (
    <div
      className="flex min-h-screen flex-col"
      style={{
        backgroundColor: "var(--jx-bg-canvas)",
        color: "var(--jx-text-primary)",
      }}
    >
      <header
        className="border-b px-4 py-3"
        style={{
          backgroundColor: "var(--jx-bg-surface)",
          borderColor: "var(--jx-border-default)",
        }}
      >
        <div
          className="mx-auto flex flex-wrap items-center justify-between gap-3"
          style={{ maxWidth: "var(--jx-shell-max-width)" }}
        >
          <div className="flex items-center gap-4">
            <Link
              to="/"
              className="text-base font-semibold tracking-tight no-underline"
              style={{ color: "var(--jx-text-primary)" }}
            >
              JX3Logs
            </Link>
            <span
              className="rounded px-2 py-0.5 text-xs"
              style={{
                backgroundColor: "var(--jx-bg-subtle)",
                color: "var(--jx-text-muted)",
              }}
            >
              公益免费复盘小站 · 布局骨架
            </span>
          </div>

          <nav aria-label="主导航占位" className="flex items-center gap-3 text-sm">
            <Link
              to="/"
              className="no-underline"
              style={{ color: "var(--jx-text-secondary)" }}
            >
              概览占位
            </Link>
            <Link
              to="/support"
              className="no-underline"
              style={{ color: "var(--jx-text-secondary)" }}
            >
              关于与支持
            </Link>
            <button
              type="button"
              onClick={openSupportModal}
              className="inline-flex cursor-pointer items-center gap-1.5 border px-3 py-1.5 text-xs font-medium"
              style={{
                backgroundColor: "var(--jx-bg-subtle)",
                borderColor: "var(--jx-border-default)",
                borderRadius: "var(--jx-radius-sm)",
                color: "var(--jx-text-secondary)",
              }}
            >
              <HeartHandshake className="h-3.5 w-3.5" aria-hidden="true" />
              <span>支持小站</span>
            </button>
          </nav>
        </div>
      </header>

      <main
        className="mx-auto w-full flex-1 px-4 py-8"
        style={{ maxWidth: "var(--jx-shell-max-width)" }}
      >
        <Outlet />
      </main>

      <LegalDisclaimer />

      <SupportStationModal open={supportModalOpen} onClose={closeSupportModal} />
    </div>
  );
}
