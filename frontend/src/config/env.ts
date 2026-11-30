import type { IconSourceMode } from "../vite-env";

export type GameIconCategory = "kungfu" | "skill" | "buff";

export interface AppEnvConfig {
  readonly apiBaseUrl: string;
  readonly iconSource: IconSourceMode;
  readonly iconCdnTemplate: string;
  readonly takedownEmail: string;
}

const DEFAULT_ICON_CDN_TEMPLATE = "/jx3_assets/{type}/{id}.png";
const DEFAULT_TAKEDOWN_EMAIL = "takedown@jx3logs.example.org";

/**
 * 解析当前图标源模式（默认 jx3_assets，支持通过 VITE_ICON_SOURCE=builtin_svg 一键切换）。
 */
export function resolveIconSource(rawValue: string | undefined): IconSourceMode {
  return rawValue === "builtin_svg" ? "builtin_svg" : "jx3_assets";
}

/**
 * 读取前端运行期环境变量配置。
 */
export function getAppEnv(): AppEnvConfig {
  return {
    apiBaseUrl: import.meta.env.VITE_API_BASE_URL?.trim() || "http://localhost:8000",
    iconSource: resolveIconSource(import.meta.env.VITE_ICON_SOURCE),
    iconCdnTemplate:
      import.meta.env.VITE_ICON_CDN_TEMPLATE?.trim() || DEFAULT_ICON_CDN_TEMPLATE,
    takedownEmail: import.meta.env.VITE_TAKEDOWN_EMAIL?.trim() || DEFAULT_TAKEDOWN_EMAIL,
  };
}

/**
 * 按模板拼接运行时图标地址（严禁在源码仓提交解包图，运行期走外部图床或被 .gitignore 隔离目录）。
 */
export function buildGameIconUrl(
  type: GameIconCategory,
  id: number | string,
  template?: string,
): string {
  const effectiveTemplate = template?.trim() || getAppEnv().iconCdnTemplate;
  return effectiveTemplate
    .replaceAll("{type}", encodeURIComponent(type))
    .replaceAll("{id}", encodeURIComponent(String(id)));
}
