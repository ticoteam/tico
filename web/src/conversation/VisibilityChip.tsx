import { Icon } from '@/kit/Icon';
import { Tooltip } from '@/kit/Tooltip';
import './visibility.css';

export const CHAIN_VISIBLE_TEXT = 'Visible to: participants, their managers, Admins & Owner';
export const TAINTED_PRIVATE_TEXT = 'Private (personal integration data)';

export interface VisibilitySource {
  audience?: string | null;
  personal_tainted?: boolean | null;
  visibility_label?: string | null;
}

/** Who may read a DM, private member or Assistant thread (Guard S3): the words its head's lock says. */
export function visibilityText(source: VisibilitySource | null | undefined): string | null {
  if (!source) return null;
  if (source.visibility_label) return source.visibility_label;
  if (source.audience === 'personal' || source.audience === 'participants' || source.audience === 'members') {
    return source.personal_tainted ? TAINTED_PRIVATE_TEXT : CHAIN_VISIBLE_TEXT;
  }
  return null;
}

/** A lock beside the chat's name: who may read it is its tip and its name for screen readers. */
export function VisibilityChip({ label, tainted = false }: { label: string; tainted?: boolean }) {
  return (
    <Tooltip label={label} side="bottom">
      {/* focusable so the keys reach its tip too */}
      <span className="vis-lock" role="img" tabIndex={0} aria-label={label} data-visibility-chip={tainted ? 'tainted' : 'chain'}>
        <Icon name="lock" />
      </span>
    </Tooltip>
  );
}
