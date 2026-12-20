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
    viewing or typing, and reset cleanly whenever the item or its version changes. */
export function useStableRewrite(item: InboxItem, eligible: boolean): InboxItemRewrite | null {
  const key = pendingKey(item);
  const initial = normalizeRewrite(item.rewrite);
  const [latched, setLatched] = useState<{ key: string; rewrite: InboxItemRewrite | null }>(() => ({
    key,
    rewrite: initial,
  }));
  if (latched.key !== key) {
    setLatched({ key, rewrite: initial });
    return eligible ? initial : null;
  }
  return eligible ? latched.rewrite : null;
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

/** Storage key for mobile approval feedback drafts, scoped strictly to one item and version. */
export const feedbackDraftKey = (item: Pick<InboxItem, 'item_ref' | 'item_version'>) =>
  `inbox:feedback:${item.item_ref}:${item.item_version}`;

// Fallback memory store when `me` has not loaded yet, scoped per `(item_ref, item_version)`.
const memoryDrafts = new Map<string, string>();

/** Clear in-memory fallback drafts (tests). */
export function clearFeedbackMemoryDrafts(): void {
  memoryDrafts.clear();
}

function loadScopedDraft(me: string | undefined, key: string): string {
  if (me) return readDraft(me, key);
  return memoryDrafts.get(key) ?? '';
}

function saveScopedDraft(me: string | undefined, key: string, text: string): void {
  if (me) {
    writeDraft(me, key, text);
    memoryDrafts.delete(key);
  } else if (text) {
    memoryDrafts.set(key, text);
  } else {
    memoryDrafts.delete(key);
  }
}

/** Feedback text scoped by `(item_ref, item_version)` so drafts never leak across cards or newer versions. */
export function useScopedFeedbackDraft(item: Pick<InboxItem, 'item_ref' | 'item_version'>, me: string | undefined) {
  const key = feedbackDraftKey(item);
  const scope = `${me ?? ''}\u0000${key}`;
  const [state, setState] = useState<{ scope: string; text: string }>(() => ({
    scope,
    text: loadScopedDraft(me, key),
  }));
  const text = state.scope === scope ? state.text : loadScopedDraft(me, key);
  if (state.scope !== scope) {
    setState({ scope, text });
  }
  const setText = (next: string) => {
    saveScopedDraft(me, key, next);
    setState({ scope, text: next });
  };
  const discard = () => {
    saveScopedDraft(me, key, '');
    setState({ scope, text: '' });
  };
  return { text, setText, discard, key };
}
