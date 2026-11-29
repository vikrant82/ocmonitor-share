import { describe, expect, it } from 'vitest';
import { roleColor, roleKey } from './theme';
import type { AgentNode } from './types';
const roleNode = (kind: AgentNode['kind'], agent_name: string | null, backend: AgentNode['backend'] = 'opencode') => ({ kind, agent_name, backend } as Pick<AgentNode, 'kind' | 'agent_name' | 'backend'>);
describe('role color mapping', () => {
  it('colors known execution roles and peer kinds consistently', () => {
    expect([roleColor(roleNode('root', 'build_oc_v2')), roleColor(roleNode('subagent', 'runner')), roleColor(roleNode('subagent', 'small-context-worker')), roleColor(roleNode('subagent', 'reviewer')), roleColor(roleNode('oc_peer', null)), roleColor(roleNode('agy_peer', null)), roleColor(roleNode('agy_subagent', null))]).toEqual(['#3b82f6', '#10b981', '#38bdf8', '#f59e0b', '#6366f1', '#a855f7', '#a855f7']);
  });
  it('uses backend fallback colors for unknown custom agents', () => {
    expect(roleKey(roleNode('subagent', 'my-custom-agent'))).toBe('custom');
    expect(roleColor(roleNode('subagent', 'my-custom-agent', 'opencode'))).toBe('#3b82f6');
    expect(roleColor(roleNode('subagent', 'my-custom-agent', 'antigravity'))).toBe('#a855f7');
  });
});
