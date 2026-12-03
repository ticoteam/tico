import '@/actions';
import { QueryClientProvider } from '@tanstack/react-query';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { queryClient } from '@/data';
import { ModelPicker } from './ModelPicker';
import type { ModelChoices } from '@/api/schema';
import { agentQuery, computersQuery, modelsQuery, type AgentRow, type Computer } from './queries';

const models: ModelChoices = {
  models: [
    { id: 'gpt-6.2-sol', label: 'gpt 6.2 sol', provider: 'openai', harnesses: ['codex'], codex_min_version: '0.166.0' },
    { id: 'gpt-6-luna', label: 'gpt 6 luna', provider: 'openai', harnesses: ['codex'], codex_min_version: '0.155.0' },
  ],
  harnesses: [{ id: 'codex', name: 'Codex' }],
  default: {},
  enabled_providers: ['openai'],
};
const computer = (version: string): Computer => ({
  id: 'r1',
  label: 'Studio Mac',
  online: true,
  readiness: { runtimes: { codex: { installed: true, authenticated: 'ready', version } } },
});
const ana = { id: '0190-ana', slug: 'ana', display_name: 'Ana', harness: 'codex', model: 'gpt-6-luna', machine: { runner_id: 'r1' } } as AgentRow;

const open = (version: string) => {
  queryClient.setQueryData(modelsQuery.queryKey, models);
  queryClient.setQueryData(computersQuery.queryKey, [computer(version)]);
  queryClient.setQueryData(agentQuery(ana.slug).queryKey, {} as never);
  render(
    <QueryClientProvider client={queryClient}>
      <ModelPicker agent={ana} open onOpenChange={() => {}} />
    </QueryClientProvider>,
  );
};

afterEach(() => {
  cleanup();
  queryClient.clear();
});

describe('ModelPicker', () => {
  it("marks a model that needs a newer Codex than the agent's computer has", () => {
    open('codex-cli 0.160.0');
    const mark = screen.getByText('Needs Codex 0.166.0');
    expect(mark.closest('label')!.textContent).toContain('GPT 6.2 Sol');
    expect(mark.getAttribute('title')).toBe('Studio Mac has Codex 0.160.0: update Codex there to run this model');
    expect(screen.getByText('GPT 6 Luna').closest('label')!.textContent).not.toContain('Needs Codex');
  });

  it('marks nothing once the computer runs a new enough Codex', () => {
    open('codex-cli 0.172.0');
    expect(screen.queryByText(/Needs Codex/)).toBeNull();
  });
});
