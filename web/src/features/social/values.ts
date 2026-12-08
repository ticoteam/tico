import type { OutboundAction, SocialAccount } from '@/api/schema';

export const PLATFORMS = [
  { value: 'linkedin', label: 'LinkedIn' },
  { value: 'twitter', label: 'X (Twitter)' },
  { value: 'instagram', label: 'Instagram' },
  { value: 'facebook', label: 'Facebook' },
  { value: 'youtube', label: 'YouTube' },
  { value: 'tiktok', label: 'TikTok' },
  { value: 'threads', label: 'Threads' },
  { value: 'googlebusiness', label: 'Google Business' },
  { value: 'pinterest', label: 'Pinterest' },
  { value: 'snapchat', label: 'Snapchat' },
  { value: 'reddit', label: 'Reddit' },
] as const;

export const platformName = (value: string) => PLATFORMS.find((platform) => platform.value === value)?.label ?? value;
export const handle = (value: string) => value.startsWith('@') ? value : `@${value}`;
export const accountName = (account: SocialAccount) => account.display_name || (account.username && handle(account.username)) || platformName(account.platform);
export const accountActive = (account: SocialAccount) => account.is_active && !account.needs_reconnection;

export const obj = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};

export const rows = (value: unknown): Record<string, unknown>[] => Array.isArray(value) ? value.map(obj) : [];

export function text(...values: unknown[]): string {
  return values.find((value): value is string => typeof value === 'string' && value.trim().length > 0) ?? '';
}

const HTML_ENTITIES: Record<string, string> = {
  '&amp;': '&',
  '&lt;': '<',
  '&gt;': '>',
  '&quot;': '"',
  '&#39;': "'",
  '&#x27;': "'",
};

export function decodeHtmlEntities(value: string): string {
  // A single replacement pass preserves escaped entity text such as &amp;lt;.
  return value.replace(/&(?:amp|lt|gt|quot|#39|#x27);/g, (entity) => HTML_ENTITIES[entity] ?? entity);
}

export function httpUrl(value: unknown): string | undefined {
  if (typeof value !== 'string' || !/^https?:\/\//i.test(value) || /\s|\\/.test(value)) return;
  try {
    const url = new URL(value);
    if (!url.username && !url.password) return value;
  } catch {
    return;
  }
}

export const httpsUrl = (value: unknown) => typeof value === 'string' && /^https:\/\//i.test(value) ? httpUrl(value) : undefined;

export const timezone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;

export function dateLabel(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? '' : new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(date);
}

export function inputDate(value: string) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
}

export const futureDate = (value: string) => new Date(value).getTime() > Date.now();
export const displayState = (value: string) => value ? value[0]?.toUpperCase() + value.slice(1).replaceAll('_', ' ') : 'Unknown';
export const errorMessage = (error: unknown) => error instanceof Error ? error.message : 'The request could not be completed';

export function deliveryMessage(action: OutboundAction) {
  switch (action.state) {
    case 'waiting_approval': return 'Waiting for approval';
    case 'queued': return 'Added to the outbound queue';
    case 'done': return action.operation === 'post' ? 'Post accepted by the Tico Gateway' : 'Reply sent';
    case 'blocked':
    case 'failed':
    case 'unknown': return action.last_error || displayState(action.state);
    default: return displayState(action.state);
  }
}

export const deliveryProblem = (action: OutboundAction) => ['blocked', 'failed', 'unknown'].includes(action.state);
