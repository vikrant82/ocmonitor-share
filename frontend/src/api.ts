import type { HealthResponse, SessionGraphSnapshot, WorkflowListItem } from './types';
async function get<T>(path: string): Promise<T> {
  const response = await fetch(path);
  if (!response.ok) throw new Error(response.status === 404 ? 'Session not found' : `Request failed (${response.status})`);
  return response.json() as Promise<T>;
}
export const fetchHealth = () => get<HealthResponse>('/api/health');
export const fetchWorkflows = (limit = 50) => get<WorkflowListItem[]>(`/api/workflows?limit=${limit}`);
export const fetchSnapshot = (id: string) => get<SessionGraphSnapshot>(`/api/sessions/${encodeURIComponent(id)}/snapshot`);
