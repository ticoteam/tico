export const CHAIN_VISIBLE_TEXT = 'Visible to: participants, their managers, Admins & Owner';
export const TAINTED_PRIVATE_TEXT = 'Private (personal integration data)';

export interface VisibilitySource {
  audience?: string | null;
  personal_tainted?: boolean | null;
  visibility_label?: string | null;
}

/** Header visibility chip text for DM, private member, and Assistant threads (Guard S3). */
export function visibilityText(source: VisibilitySource | null | undefined): string | null {
  if (!source) return null;
  if (source.visibility_label) return source.visibility_label;
  if (source.audience === 'personal' || source.audience === 'participants' || source.audience === 'members') {
    return source.personal_tainted ? TAINTED_PRIVATE_TEXT : CHAIN_VISIBLE_TEXT;
  }
  return null;
}

export function VisibilityChip({ label, tainted = false }: { label: string; tainted?: boolean }) {
  return (
    <span className="ab-chip" data-visibility-chip={tainted ? 'tainted' : 'chain'} title={label}>
      {label}
    </span>
  );
}
