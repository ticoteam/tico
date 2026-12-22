import { renderHook, waitFor } from '@testing-library/react';
import { QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { beforeEach, expect, it, vi } from 'vitest';
import { removePref } from '@/prefs';
import { configQuery, useCompanyName } from './config';
import { queryClient } from './query-client';

const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;

beforeEach(() => {
  queryClient.clear();
  removePref('company-name.v1');
  vi.stubGlobal('fetch', () => new Promise(() => {}));
});

it('says the name this device read last until the config is read', async () => {
  const first = renderHook(useCompanyName, { wrapper });
  expect(first.result.current).toBe('');
  queryClient.setQueryData(configQuery.queryKey, { company_name: 'Acme' } as never);
  await waitFor(() => expect(first.result.current).toBe('Acme'));
  first.unmount();

  queryClient.clear(); // the next load of the app
  const next = renderHook(useCompanyName, { wrapper });
  expect(next.result.current).toBe('Acme');
  queryClient.setQueryData(configQuery.queryKey, { company_name: 'Acme Labs' } as never);
  await waitFor(() => expect(next.result.current).toBe('Acme Labs'));
});
