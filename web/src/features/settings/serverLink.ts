import { queryOptions } from '@tanstack/react-query';
import { api } from '@/api/client';
import { configQuery, queryClient } from '@/data';

/* This server's optional link to its company on app.tico.dev (backend/company_server.py). The routes are outside the v2
   contract, so they stay on `api`. The server key HQ answers with stays on the server and is never in an answer. */

export interface CompanyConnection {
  /** null: not linked, as most self-run servers are. */
  company: { id: string; name: string } | null;
  /** `balance_cents` is null while the company has no credit account. */
  credit?: { balance_cents: number | null } | null;
  portal_url?: string;
  /** What Tico Cloud says of the company; null until it has said. */
  has_payment_method?: boolean | null;
  cloud_burst_eligible?: boolean | null;
  billing_url?: string | null;
}

const PATH = '/api/v2/company/server-connection';

export const companyLinkQuery = queryOptions({
  queryKey: ['settings', 'company-link'] as const,
  queryFn: ({ signal }) => api.get<CompanyConnection>(PATH, { signal }),
  retry: false,
});

/* The link decides the Gateway key, Cloud Burst and the account address, so what shows those is read again. */
async function changed(view: CompanyConnection) {
  queryClient.setQueryData(companyLinkQuery.queryKey, view);
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: configQuery.queryKey }),
    queryClient.invalidateQueries({ queryKey: ['settings'], predicate: (q) => q.queryKey[1] !== companyLinkQuery.queryKey[1] }),
  ]);
}

/** Whose code it is. Links nothing and spends nothing. */
export const previewCompany = async (code: string) => (await api.post<CompanyConnection>(PATH, { code, preview: true })).company;

export const connectCompany = async (code: string) => changed(await api.post<CompanyConnection>(PATH, { code, preview: false }));

export const disconnectCompany = async () => changed(await api.delete<CompanyConnection>(PATH));
