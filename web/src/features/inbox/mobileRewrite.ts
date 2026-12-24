import { useState } from 'react';
import type { EmailSendDetail } from '@/api/schema';
import { readDraft, writeDraft } from '@/conversation';
import { addressesOf, personOf } from '@/features/task/exports';
import type { InboxItem, InboxItemRewrite } from './queries';
import { inlineOf, pendingKey } from './triage';

/** Normalize an optional rewrite payload; blank asks are ignored so originals stay shown. */
export function normalizeRewrite(rewrite: InboxItemRewrite | null | undefined): InboxItemRewrite | null {
  if (!rewrite || typeof rewrite.ask !== 'string') return null;
  const ask = rewrite.ask.trim();
  if (!ask) return null;
  const context = typeof rewrite.context === 'string' ? rewrite.context.trim() : '';
  return context ? { ask, context } : { ask };
}

export interface RewriteEligibility {
  isEmailApproval?: boolean;
  isBoundStructured?: boolean;
}

const STRUCTURED_KINDS = new Set(['hold', 'access', 'key', 'key_drop', 'paused']);

/** Rewrites apply to free-text items only — never to deterministic email approvals, holds, requests, or bound rules/actions. */
export function isRewriteEligible(item: InboxItem, opts: RewriteEligibility = {}): boolean {
  if (opts.isEmailApproval || opts.isBoundStructured) return false;
  if (STRUCTURED_KINDS.has(item.kind)) return false;
  const inline = inlineOf(item);
  if (inline === 'hold' || inline === 'request') return false;
  return true;
}

/** Latch an item's initial rewrite for `(item_ref, item_version)` so late-arriving rewrites never swap in while
    viewing or typing, drop the displayed rewrite immediately if a refresh removes it on the same version, and reset
    cleanly whenever the item or its version changes. */
export function useStableRewrite(item: InboxItem, eligible: boolean): InboxItemRewrite | null {
  return useRevealableRewrite(item, eligible)[0];
}

/** Latch as `useStableRewrite` does, and offer a reveal when a rewrite arrives on the same version after an empty latch:
    calling it shows that rewrite for this version only, so nothing swaps in unasked and nothing carries to the next
    version or past a loss of eligibility. */
export function useRevealableRewrite(
  item: InboxItem,
  eligible: boolean,
): [InboxItemRewrite | null, (() => void) | undefined] {
  const key = pendingKey(item);
  const current = normalizeRewrite(item.rewrite);
  const [latched, setLatched] = useState<{ key: string; rewrite: InboxItemRewrite | null }>(() => ({
    key,
    rewrite: current,
  }));
  if (latched.key !== key) {
    setLatched({ key, rewrite: current });
    return [eligible ? current : null, undefined];
  }
  if (latched.rewrite !== null && current === null) {
    setLatched({ key, rewrite: null });
    return [null, undefined];
  }
  if (!eligible) return [null, undefined];
  const reveal =
    latched.rewrite === null && current !== null
      ? () => setLatched((l) => (l.key === key && l.rewrite === null ? { key, rewrite: current } : l))
      : undefined;
  return [latched.rewrite, reveal];
}

export interface EmailApprovalSummary {
  title: string;
  buttonLabel: string;
  totalRecipients: number;
  allRecipients: string[];
  to: string[];
  cc: string[];
  bcc: string[];
  hasData: boolean;
}

const EMPTY_EMAIL_SUMMARY: EmailApprovalSummary = {
  title: 'Send this email?',
  buttonLabel: 'Send email',
  totalRecipients: 0,
  allRecipients: [],
  to: [],
  cc: [],
  bcc: [],
  hasData: false,
};

/** Deterministic email-approval title and send label from authoritative `emailSendQuery` data; never guesses when missing. */
export function emailApprovalSummary(
  mail: (Pick<EmailSendDetail, 'send' | 'to' | 'cc' | 'bcc'> & { preview_complete?: boolean }) | null | undefined,
): EmailApprovalSummary {
  if (!mail || mail.preview_complete === false) return EMPTY_EMAIL_SUMMARY;
  const { to, cc, bcc } = addressesOf(mail);
  const allRecipients = [...to, ...cc, ...bcc];
  const totalRecipients = allRecipients.length;
  if (totalRecipients === 0) return EMPTY_EMAIL_SUMMARY;
  if (totalRecipients === 1) {
    const who = personOf(allRecipients[0]!);
    return {
      title: who ? `Send this email to ${who}?` : 'Send this email?',
      buttonLabel: 'Send email',
      totalRecipients: 1,
      allRecipients,
      to,
      cc,
      bcc,
      hasData: true,
    };
  }
  return {
    title: `Send this email to ${totalRecipients} recipients?`,
    buttonLabel: `Send to ${totalRecipients}`,
    totalRecipients,
    allRecipients,
    to,
    cc,
    bcc,
    hasData: true,
  };
}

export interface SplitAsk {
  lead: string;
  rest?: string;
}

const ABBREV = /(?:^|[\s(])(?:dr|mr|mrs|ms|prof|st|vs|no|fig|inc|co|jr|sr|e\.g|i\.e)\.$/i;
const SENTENCE_BREAK = /[.!][)"'”’\]]*\s+(?=[A-Z0-9"“‘(])/g;

/** Split a requester ask so the bold heading leads with only the question through '?' (never a whole paragraph),
    leaving remaining requester context in plain text. */
export function splitAskLead(raw: string): SplitAsk {
  const text = raw.trim();
  if (!text) return { lead: '' };

  // Match the first sentence-ending '?' (with optional closing quote/bracket), ignoring query strings inside URLs.
  const qMatch = /\?(?:["'”’)\]]*)(?=\s|$)/.exec(text);
  if (qMatch) {
    const qEnd = qMatch.index + qMatch[0].length;
    const beforeQ = text.slice(0, qEnd).trim();
    const afterQ = text.slice(qEnd).trim();

    const nl = beforeQ.lastIndexOf('\n');
    if (nl >= 0) {
      const prior = beforeQ.slice(0, nl).trim();
      const question = beforeQ.slice(nl + 1).trim();
      if (question) {
        const rest = [prior, afterQ].filter(Boolean).join('\n\n');
        return rest ? { lead: question, rest } : { lead: question };
      }
    }

    const boundaries = [...beforeQ.matchAll(SENTENCE_BREAK)];
    for (let i = boundaries.length - 1; i >= 0; i--) {
      const m = boundaries[i]!;
      const prior = beforeQ.slice(0, m.index + m[0].trimEnd().length).trim();
      const question = beforeQ.slice(m.index + m[0].length).trim();
      if (prior.length >= 10 && question.length >= 10 && !ABBREV.test(prior)) {
        const rest = [prior, afterQ].filter(Boolean).join(' ');
        return rest ? { lead: question, rest } : { lead: question };
      }
    }

    return afterQ ? { lead: beforeQ, rest: afterQ } : { lead: beforeQ };
  }

  const nl = text.indexOf('\n');
  if (nl >= 0) {
    const lead = text.slice(0, nl).trim();
    const rest = text.slice(nl + 1).trim();
    if (lead) return rest ? { lead, rest } : { lead };
  }

  if (text.length > 140) {
    for (const m of text.matchAll(SENTENCE_BREAK)) {
      const lead = text.slice(0, m.index + m[0].trimEnd().length).trim();
      const rest = text.slice(m.index + m[0].length).trim();
      if (lead.length >= 12 && rest && !ABBREV.test(lead)) return { lead, rest };
    }
  }

  return { lead: text };
}

const KEY_NOUN = /\b(?:key|token|password|secret|credential|connection)\b|_/i;

/** Format a key request as a short direct question (e.g. "Save Stripe API key?"). */
export function keyRequestTitle(k: { title: string; label?: string; env?: string }): string {
  const title = k.title.trim();
  if (title.endsWith('?')) return title;
  const needs = /^.+?\s+needs\s+(.+)$/i.exec(title);
  if (needs?.[1]) {
    const thing = needs[1].trim().replace(/[.?!]+$/, '');
    if (thing) return KEY_NOUN.test(thing) ? `Save ${thing}?` : `Save ${thing} key?`;
  }
  const clean = title.replace(/[.!]+$/, '');
  if (clean) return `${clean}?`;
  const fallback = (k.label || k.env || '').trim();
  return fallback ? (KEY_NOUN.test(fallback) ? `Save ${fallback}?` : `Save ${fallback} key?`) : 'Save this key?';
}

/** Fingerprint for a displayed rewrite so drafts written against a rewrite never load onto an unrewritten card,
    without storing ask or context text in browser storage keys. */
function rewriteDraftSuffix(rewrite: InboxItemRewrite | null | undefined): string {
  const norm = normalizeRewrite(rewrite);
  if (!norm) return '';
  const text = `${norm.ask}\u0000${norm.context ?? ''}`;
  let h1 = 0xdeadbeef;
  let h2 = 0x41c6ce57;
  for (let i = 0; i < text.length; i++) {
    const ch = text.charCodeAt(i);
    h1 = Math.imul(h1 ^ ch, 2654435761);
    h2 = Math.imul(h2 ^ ch, 1597334677);
  }
  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
  return `:rw:${(h2 >>> 0).toString(16).padStart(8, '0')}${(h1 >>> 0).toString(16).padStart(8, '0')}`;
}

/** Storage key for mobile approval feedback drafts, scoped strictly to one item, version, and displayed rewrite. */
export const feedbackDraftKey = (
  item: Pick<InboxItem, 'item_ref' | 'item_version'>,
  rewrite?: InboxItemRewrite | null,
) => `inbox:feedback:${item.item_ref}:${item.item_version}${rewriteDraftSuffix(rewrite)}`;

/** Feedback text scoped by `(me, item_ref, item_version, displayed rewrite)` so drafts never leak across accounts,
    cards, newer versions, or dropped rewrites. Stays empty and ignores writes until `me` is known. */
export function useScopedFeedbackDraft(
  item: Pick<InboxItem, 'item_ref' | 'item_version'>,
  me: string | undefined,
  rewrite?: InboxItemRewrite | null,
) {
  const key = feedbackDraftKey(item, rewrite);
  const scope = `${me ?? ''}\u0000${key}`;
  const load = () => (me ? readDraft(me, key) : '');
  const [state, setState] = useState<{ scope: string; text: string }>(() => ({
    scope,
    text: load(),
  }));
  const text = state.scope === scope ? state.text : load();
  if (state.scope !== scope) {
    setState({ scope, text });
  }
  const setText = (next: string) => {
    if (!me) return;
    writeDraft(me, key, next);
    setState({ scope, text: next });
  };
  const discard = () => {
    if (!me) return;
    writeDraft(me, key, '');
    setState({ scope, text: '' });
  };
  return { text, setText, discard, key };
}
