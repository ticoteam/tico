import { useState } from 'react';
import type { InboxItem, InboxItemRewrite } from './queries';
import { inlineOf, pendingKey } from './triage';

/** Normalize an optional summary payload; blank asks are ignored so originals stay shown. */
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

/** Summaries apply to free-text items only — never to deterministic email approvals, holds, requests, or bound actions. */
export function isRewriteEligible(item: InboxItem, opts: RewriteEligibility = {}): boolean {
  if (opts.isEmailApproval || opts.isBoundStructured) return false;
  if (STRUCTURED_KINDS.has(item.kind)) return false;
  const inline = inlineOf(item);
  if (inline === 'hold' || inline === 'request') return false;
  return true;
}

/** Latch an item's initial summary for `(item_ref, item_version)` so late-arriving summaries never swap in while
    viewing or typing, drop the displayed summary immediately if a refresh removes it on the same version, and offer
    a reveal when a summary arrives on the same version after an empty latch. */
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
