/**
 * Parse 分位色标独立常量表（后续可按 UI 设计稿统一调整，不在业务组件内硬编码色值）。
 */
export interface ParseColorBand {
  readonly min: number;
  readonly max: number;
  readonly label: string;
  readonly colorVar: string;
  readonly fallbackHex: string;
}

export const PARSE_COLOR_BANDS: readonly ParseColorBand[] = [
  { min: 0, max: 24, label: "普通", colorVar: "--jx-parse-common", fallbackHex: "#666666" },
  { min: 25, max: 49, label: "精良", colorVar: "--jx-parse-uncommon", fallbackHex: "#1eff00" },
  { min: 50, max: 74, label: "稀有", colorVar: "--jx-parse-rare", fallbackHex: "#0070ff" },
  { min: 75, max: 94, label: "史诗", colorVar: "--jx-parse-epic", fallbackHex: "#a335ee" },
  { min: 95, max: 98, label: "传说", colorVar: "--jx-parse-legendary", fallbackHex: "#ff8000" },
  { min: 99, max: 99, label: "绝世", colorVar: "--jx-parse-astounding", fallbackHex: "#e268a8" },
  { min: 100, max: 100, label: "登峰", colorVar: "--jx-parse-artifact", fallbackHex: "#e5cc80" },
] as const;
