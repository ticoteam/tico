import { useRef, useState } from 'react';
import * as z from 'zod/mini';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { importPlan } from './queries';

// The website's Download JSON shape. A reference-only draft, credentials file or older company file
// must never be uploaded. The server still validates the plan and checks its references on confirmation.
const text = z.string();
const planFile = z.strictObject({
  version: z.literal(1),
  company: z.strictObject({ name: text, about: text, site: z.nullable(text) }),
  goal: text,
  plan: z.strictObject({
    source: z.literal('draft'),
    file: z.null(),
    text: z.null(),
    bets: z.array(z.strictObject({ name: text, why: text })).check(z.minLength(1), z.maxLength(5)),
  }),
  people: z.array(z.strictObject({ name: text, job: text, email: z.null() })).check(z.maxLength(8)),
  owners: z.array(z.strictObject({
    bet: z.number(), title: text, goal: text, who: text, approver: z.literal('you'),
    plan: z.array(text),
    agents: z.array(z.strictObject({ name: text, job: text })).check(z.maxLength(4)),
    draft: z.nullable(z.strictObject({ title: text, body: text })),
  })).check(z.maxLength(5)),
  rules: z.array(text).check(z.maxLength(8)),
  limits: z.array(z.never()),
  tools: z.array(text).check(z.maxLength(12)),
  ai: z.null(),
});

type Plan = z.infer<typeof planFile>;
type Preview = { plan?: Plan; error?: string; busy?: boolean };

export function PlanImport({ allowed }: { allowed: boolean }) {
  const input = useRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const plan = preview?.plan;
  const pick = async (file: File) => {
    if (file.size > 128 * 1024) {
      setPreview({ error: 'This file is too large. Choose a plan up to 128 KB.' });
      return;
    }
    setPreview({ busy: true });
    try {
      const plan = planFile.parse(JSON.parse(await file.text()));
      setPreview({ plan });
    } catch {
      setPreview({ error: 'Choose tico-company.json from Go live on tico.dev. A draft download is for reference only.' });
    }
  };
  const save = async () => {
    if (!plan || preview?.busy || !allowed) return;
    setPreview({ plan, busy: true });
    const error = await importPlan(plan);
    setPreview(error ? { plan, error } : null);
  };

  return (
    <>
      {allowed && (
        <>
          <input
            ref={input}
            type="file"
            hidden
            accept=".json,application/json"
            aria-label="Plan from tico.dev"
            onChange={(e) => {
              const file = e.target.files?.[0];
              e.target.value = '';
              if (file) void pick(file);
            }}
          />
          <Button variant="quiet" title="Use a plan from tico.dev" onClick={() => input.current?.click()}>Import plan</Button>
        </>
      )}
      {preview && (
        <Dialog
          open
          title="Import this plan?"
          onOpenChange={(open) => !open && !preview.busy && setPreview(null)}
          actions={
            <>
              <Button disabled={preview.busy} onClick={() => setPreview(null)}>Cancel</Button>
              {plan && allowed && <Button variant="primary" busy={preview.busy} onClick={save}>Import</Button>}
            </>
          }
        >
          {plan && (
            <>
              <p><b>{plan.company.name || 'Company plan'}</b><br />{plan.goal}</p>
              <p>Owners ({plan.owners.length}): {plan.owners.map((o) => o.title || plan.plan.bets[o.bet]?.name || 'Owner').join(', ') || 'None'}</p>
              <p>Additional agents: {plan.owners.reduce((n, o) => n + o.agents.length, 0)}. People: {plan.people.length}. Rules: {plan.rules.length}. Tools: {plan.tools.length}.</p>
              <p>Only import a plan you trust. You can’t replace it after import. Tico builds the team when you finish setup.</p>
            </>
          )}
          {preview.busy && !plan && <p role="status">Reading plan…</p>}
          {(preview.error || !allowed) && <p role="alert" className="f-err">{preview.error || 'Setup has changed. Close this preview and check the current plan.'}</p>}
        </Dialog>
      )}
    </>
  );
}
