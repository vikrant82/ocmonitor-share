import { create } from 'zustand';
import type { Selection } from './types';
import type { MessageMode } from './lib/messageMode';
export type ReplaySpeed = 1 | 5 | 20 | 60;
export type DrawerTab = 'overview' | 'brief' | 'tools' | 'telemetry';
export interface FocusRequest { nodeId?: string; timestampMs: number; nonce: number }
interface VisualizerState {
  selection: Selection | null; hover: Selection | null;
  setSelection: (selection: Selection | null) => void; setHover: (hover: Selection | null) => void;
  playheadMs: number | null; playing: boolean; speed: ReplaySpeed;
  drawerOpen: boolean; drawerWidth: number; drawerTab: DrawerTab;
  hideFuture: boolean; hideIdle: boolean; alertsOpen: boolean; focusRequest: FocusRequest | null;
  collapseGaps: boolean | null; messageMode: MessageMode; messageModeOverride: MessageMode | null;
  setPlayheadMs: (timeMs: number | null) => void; setPlaying: (playing: boolean) => void; setSpeed: (speed: ReplaySpeed) => void;
  setDrawerOpen: (open: boolean) => void; setDrawerWidth: (width: number) => void; setDrawerTab: (tab: DrawerTab) => void;
  setHideFuture: (hide: boolean) => void; setHideIdle: (hide: boolean) => void; setAlertsOpen: (open: boolean) => void;
  setCollapseGaps: (collapse: boolean) => void; setMessageMode: (mode: MessageMode) => void; setDefaultMessageMode: (mode: MessageMode) => void;
  requestFocus: (target: Omit<FocusRequest, 'nonce'>) => void; clearFocusRequest: () => void;
}
export const useVisualizerStore = create<VisualizerState>((set, get) => ({
  selection: null, hover: null, setSelection: (selection) => set({ selection, ...(selection ? { drawerOpen: true } : {}) }), setHover: (hover) => set({ hover }),
  playheadMs: null, playing: false, speed: 1,
  drawerOpen: false, drawerWidth: 380, drawerTab: 'overview', hideFuture: true, hideIdle: false, alertsOpen: false, focusRequest: null,
  collapseGaps: null, messageMode: 'focused', messageModeOverride: null,
  setPlayheadMs: (playheadMs) => set({ playheadMs }), setPlaying: (playing) => set({ playing }), setSpeed: (speed) => set({ speed }),
  setDrawerOpen: (drawerOpen) => set({ drawerOpen }), setDrawerWidth: (drawerWidth) => set({ drawerWidth: Math.min(600, Math.max(280, drawerWidth)) }),
  setDrawerTab: (drawerTab) => set({ drawerTab }), setHideFuture: (hideFuture) => set({ hideFuture }), setHideIdle: (hideIdle) => set({ hideIdle }),
  setCollapseGaps: (collapseGaps) => set({ collapseGaps }), setMessageMode: (messageMode) => set({ messageMode, messageModeOverride: messageMode }),
  setDefaultMessageMode: (messageMode) => set((state) => state.messageModeOverride !== null ? {} : { messageMode }),
  setAlertsOpen: (alertsOpen) => set({ alertsOpen }), requestFocus: (target) => set({ focusRequest: { ...target, nonce: (get().focusRequest?.nonce ?? 0) + 1 } }), clearFocusRequest: () => set({ focusRequest: null }),
}));
