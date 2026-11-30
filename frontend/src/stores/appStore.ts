import { create } from "zustand";

/**
 * 全局轻量 UI 交互状态 Store（严禁将服务端大列表拷贝进 Zustand）。
 */
interface AppUiState {
  readonly supportModalOpen: boolean;
  readonly openSupportModal: () => void;
  readonly closeSupportModal: () => void;
}

export const useAppStore = create<AppUiState>((set) => ({
  supportModalOpen: false,
  openSupportModal: () => set({ supportModalOpen: true }),
  closeSupportModal: () => set({ supportModalOpen: false }),
}));
