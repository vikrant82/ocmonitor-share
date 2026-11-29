import { beforeEach, describe, expect, it } from 'vitest';
import { useVisualizerStore } from './store';
beforeEach(() => useVisualizerStore.setState({ selection: null, hover: null, drawerOpen: false, drawerWidth: 380, playheadMs: null, playing: false, speed: 1, alertsOpen: false, collapseGaps: null, messageMode: 'focused', messageModeOverride: null }));
describe('visualizer replay and inspector store', () => {
  it('opens the inspector when a selection is made and preserves the selection shape', () => {
    useVisualizerStore.getState().setSelection({ type: 'node', id: 'ses_root' });
    expect(useVisualizerStore.getState().selection).toEqual({ type: 'node', id: 'ses_root' }); expect(useVisualizerStore.getState().drawerOpen).toBe(true);
  });
  it('clamps requested drawer width to the supported minimum and maximum', () => {
    useVisualizerStore.getState().setDrawerWidth(200); expect(useVisualizerStore.getState().drawerWidth).toBe(280);
    useVisualizerStore.getState().setDrawerWidth(720); expect(useVisualizerStore.getState().drawerWidth).toBe(600);
  });
  it('lets explicit message mode choices override snapshot-based defaults', () => {
    useVisualizerStore.getState().setDefaultMessageMode('all'); expect(useVisualizerStore.getState().messageMode).toBe('all');
    useVisualizerStore.getState().setMessageMode('off'); useVisualizerStore.getState().setDefaultMessageMode('focused');
    expect(useVisualizerStore.getState().messageMode).toBe('off');
  });
});
