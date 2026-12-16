// Booking links: their one line, their groups, and the button that copies one.
import { useEffect, useRef, useState } from 'react';
import { Button } from '@/kit/Button';
import { toast } from '@/kit/Toast';
import { copyText } from '@/lib/clipboard';
import { daysWords, lengthWords, zoneWords } from './model';
import type { BookingLink } from './queries';

/** "30m / 15m steps / Mon-Fri PT" */
export const linkWords = (l: Pick<BookingLink, 'minutes' | 'step' | 'hours'>): string =>
  [lengthWords(l.minutes), l.step ? `${l.step}m steps` : '', l.hours ? `${daysWords(l.hours.days)} ${zoneWords(l.hours.time_zone)}` : ''].filter(Boolean).join(' / ');

export interface LinkGroup {
  name: string;
  links: BookingLink[];
}

/** Yours (you alone take it), the company's and its teams' (several do), then each teammate's own. */
export function linkGroups(links: readonly BookingLink[], me: string | undefined): LinkGroup[] {
  const sole = (l: BookingLink) => (l.hosts.length === 1 ? l.hosts[0]?.id : undefined);
  return [
    { name: 'Your links', links: links.filter((l) => !!me && sole(l) === me) },
    { name: 'Company & team links', links: links.filter((l) => !sole(l)) },
    { name: 'People', links: links.filter((l) => !!sole(l) && sole(l) !== me) },
  ].filter((g) => g.links.length);
}

export const linkHas = (l: BookingLink, words: string) =>
  [l.title, l.slug ?? '', linkWords(l), ...l.hosts.map((h) => h.name)].join(' ').toLowerCase().includes(words.trim().toLowerCase());

const COPIED_MS = 1500;
/** Copies an address, and says so for a moment. */
export function useCopied(): [string | null, (key: string, url: string) => Promise<void>] {
  const [copied, setCopied] = useState<string | null>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const copy = async (key: string, url: string) => {
    if (!(await copyText(url))) return void toast({ text: "Couldn't copy the link", kind: 'failed' });
    setCopied(key);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setCopied(null), COPIED_MS);
  };
  return [copied, copy];
}

export function CopyLink({ url, name }: { url: string; name: string }) {
  const [key, copy] = useCopied();
  const copied = key === url;
  return (
    <Button
      className={copied ? 'btn-sm cal-copy is-copied' : 'btn-sm cal-copy'}
      icon={copied ? 'check' : 'copy'}
      aria-label={copied ? `Copied the link for ${name}` : `Copy link for ${name}`}
      onClick={() => copy(url, url)}
    >
      {copied ? 'Copied!' : 'Copy link'}
    </Button>
  );
}
