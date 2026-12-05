import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { CHAIN_VISIBLE_TEXT, TAINTED_PRIVATE_TEXT, VisibilityChip, visibilityText } from './VisibilityChip';

describe('VisibilityChip (Guard S3)', () => {
  it('computes chain-visible and tainted labels for DM and Assistant threads', () => {
    expect(visibilityText({ audience: 'personal', personal_tainted: false })).toBe(CHAIN_VISIBLE_TEXT);
    expect(visibilityText({ audience: 'participants', personal_tainted: false })).toBe(CHAIN_VISIBLE_TEXT);
    expect(visibilityText({ audience: 'members', personal_tainted: false })).toBe(CHAIN_VISIBLE_TEXT);
    expect(visibilityText({ audience: 'personal', personal_tainted: true })).toBe(TAINTED_PRIVATE_TEXT);
    expect(visibilityText({ audience: 'company', personal_tainted: false })).toBeNull();
    expect(visibilityText({ audience: 'team', personal_tainted: false })).toBeNull();
  });

  it('renders both untainted and tainted chips', () => {
    const { rerender } = render(<VisibilityChip label={CHAIN_VISIBLE_TEXT} tainted={false} />);
    expect(screen.getByText(CHAIN_VISIBLE_TEXT).getAttribute('data-visibility-chip')).toBe('chain');
    rerender(<VisibilityChip label={TAINTED_PRIVATE_TEXT} tainted={true} />);
    expect(screen.getByText(TAINTED_PRIVATE_TEXT).getAttribute('data-visibility-chip')).toBe('tainted');
  });
});
