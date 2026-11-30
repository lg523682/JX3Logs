import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { GameIcon } from "../GameIcon";
import { LegalDisclaimer } from "../LegalDisclaimer";
import { SupportStationModal } from "../SupportStationModal";

describe("Step 01 合规基线与双模式图标测试", () => {
  it("LegalDisclaimer 必须包含非营利声明、西山居版权归属与 24 小时联系即删邮箱", () => {
    render(<LegalDisclaimer emailOverride="legal@jx3logs.test" />);

    expect(screen.getByText(/非营利性免费副本战斗日志复盘小站/)).toBeInTheDocument();
    expect(screen.getByText(/金山软件 \/ 西山居/)).toBeInTheDocument();
    expect(screen.getByText(/24 小时内立即下架处理/)).toBeInTheDocument();
    const mailLink = screen.getByRole("link", { name: "legal@jx3logs.test" });
    expect(mailLink).toHaveAttribute("href", "mailto:legal@jx3logs.test");
  });

  it("SupportStationModal 必须明确标注纯自愿补贴服务器且不绑定功能权限", () => {
    const onClose = vi.fn();
    render(<SupportStationModal open onClose={onClose} />);

    expect(screen.getByRole("dialog")).toBeInTheDocument();
    expect(screen.getByText(/纯自愿补贴服务器开销/)).toBeInTheDocument();
    expect(screen.getByText(/严格不绑定任何功能权限/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "关闭支持小站弹窗" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("GameIcon 在 builtin_svg 兜底模式下渲染原创 SVG 且不产生图片请求", () => {
    render(<GameIcon type="kungfu" id={10001} label="示例心法" sourceOverride="builtin_svg" />);

    const badge = screen.getByRole("img", { name: "示例心法 (kungfu#10001)" });
    expect(badge).toHaveAttribute("data-icon-mode", "builtin_svg");
    expect(badge.querySelector("svg")).not.toBeNull();
  });

  it("GameIcon 在 jx3_assets 模式下使用配置模板，加载失败时平滑回退至 builtin_svg", () => {
    render(
      <GameIcon
        type="buff"
        id={23543}
        label="增益示例"
        sourceOverride="jx3_assets"
        cdnTemplateOverride="https://cdn.example.invalid/{type}/{id}.png"
      />,
    );

    const img = screen.getByRole("img", { name: "增益示例 (buff#23543)" });
    expect(img).toHaveAttribute("data-icon-mode", "jx3_assets");
    expect(img).toHaveAttribute("src", "https://cdn.example.invalid/buff/23543.png");

    fireEvent.error(img);
    const fallback = screen.getByRole("img", { name: "增益示例 (buff#23543)" });
    expect(fallback).toHaveAttribute("data-icon-mode", "builtin_svg");
  });
});
