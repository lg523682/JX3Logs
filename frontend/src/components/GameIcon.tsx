import { useState } from "react";

import { buildGameIconUrl, getAppEnv, type GameIconCategory } from "../config/env";
import type { IconSourceMode } from "../vite-env";

export interface GameIconProps {
  readonly type: GameIconCategory;
  readonly id: number | string;
  readonly label?: string;
  readonly size?: number;
  /** 仅用于测试或显式覆盖，默认严格跟随环境变量 VITE_ICON_SOURCE */
  readonly sourceOverride?: IconSourceMode;
  readonly cdnTemplateOverride?: string;
}

const CATEGORY_BADGE_COLORS: Record<GameIconCategory, { bg: string; fg: string; prefix: string }> =
  {
    kungfu: { bg: "#1e3a8a", fg: "#eff6ff", prefix: "心" },
    skill: { bg: "#0f766e", fg: "#f0fdfa", prefix: "技" },
    buff: { bg: "#7c2d12", fg: "#fff7ed", prefix: "气" },
  };

function extractTwoCharBadge(label: string | undefined, category: GameIconCategory): string {
  const cleaned = label?.trim();
  if (cleaned && cleaned.length >= 2) {
    return cleaned.slice(0, 2);
  }
  if (cleaned && cleaned.length === 1) {
    return `${CATEGORY_BADGE_COLORS[category].prefix}${cleaned}`;
  }
  return `${CATEGORY_BADGE_COLORS[category].prefix}法`;
}

/**
 * 双模式可插拔游戏图标组件（IP 风控逃生舱）：
 * - jx3_assets（默认）：通过配置化模板加载外部图床或 .gitignore 隔离目录中的图标，失败自动平滑降级；
 * - builtin_svg：纯原创 SVG + 双字色块徽章，零外部游戏图片请求。
 */
export function GameIcon({
  type,
  id,
  label,
  size = 28,
  sourceOverride,
  cdnTemplateOverride,
}: GameIconProps) {
  const env = getAppEnv();
  const mode: IconSourceMode = sourceOverride ?? env.iconSource;
  const [imageFailed, setImageFailed] = useState(false);

  const badgeText = extractTwoCharBadge(label, type);
  const palette = CATEGORY_BADGE_COLORS[type];
  const accessibleName = label ? `${label} (${type}#${id})` : `${type}#${id}`;

  if (mode === "builtin_svg" || imageFailed) {
    return (
      <span
        role="img"
        aria-label={accessibleName}
        data-icon-mode="builtin_svg"
        className="inline-flex shrink-0 items-center justify-center overflow-hidden select-none"
        style={{
          width: `${size}px`,
          height: `${size}px`,
          borderRadius: "var(--jx-radius-sm)",
        }}
      >
        <svg
          width={size}
          height={size}
          viewBox="0 0 32 32"
          xmlns="http://www.w3.org/2000/svg"
          aria-hidden="true"
        >
          <rect x="1" y="1" width="30" height="30" rx="6" fill={palette.bg} />
          <rect
            x="2.5"
            y="2.5"
            width="27"
            height="27"
            rx="4.5"
            fill="none"
            stroke={palette.fg}
            strokeOpacity="0.35"
            strokeWidth="1"
          />
          <text
            x="16"
            y="20"
            textAnchor="middle"
            fill={palette.fg}
            fontSize="11"
            fontWeight="600"
          >
            {badgeText}
          </text>
        </svg>
      </span>
    );
  }

  const iconUrl = buildGameIconUrl(type, id, cdnTemplateOverride ?? env.iconCdnTemplate);

  return (
    <img
      src={iconUrl}
      alt={accessibleName}
      width={size}
      height={size}
      loading="lazy"
      data-icon-mode="jx3_assets"
      onError={() => setImageFailed(true)}
      className="inline-block shrink-0 object-cover"
      style={{
        width: `${size}px`,
        height: `${size}px`,
        borderRadius: "var(--jx-radius-sm)",
      }}
    />
  );
}
