import { SupportStationContent } from "../components/SupportStationModal";

/**
 * 独立的“支持小站”占位页（纯自愿补贴服务器，不绑定任何功能权限）。
 */
export function SupportPage() {
  return (
    <section
      className="border p-6"
      style={{
        backgroundColor: "var(--jx-bg-surface)",
        borderColor: "var(--jx-border-default)",
        borderRadius: "var(--jx-radius-md)",
      }}
    >
      <h1 className="mt-0 mb-4 text-xl font-semibold">支持小站与公益透明说明</h1>
      <SupportStationContent />
    </section>
  );
}
