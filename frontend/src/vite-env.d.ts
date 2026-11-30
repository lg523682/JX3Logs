/// <reference types="vite/client" />

declare global {
  interface ImportMetaEnv {
    readonly VITE_API_BASE_URL?: string;
    readonly VITE_ICON_SOURCE?: "jx3_assets" | "builtin_svg";
    readonly VITE_ICON_CDN_TEMPLATE?: string;
    readonly VITE_TAKEDOWN_EMAIL?: string;
  }

  interface ImportMeta {
    readonly env: ImportMetaEnv;
  }
}

export type IconSourceMode = "jx3_assets" | "builtin_svg";
