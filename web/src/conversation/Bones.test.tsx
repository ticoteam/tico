import { act, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { MessageBones } from './Bones';

describe('MessageBones', () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it('keeps the flex container placeholder before 150ms to prevent CLS, then renders skeleton rows', () => {
    const { container } = render(<MessageBones label="Loading Tico" />);

    // Before 150ms: placeholder div with chat-body class preserves flex layout without exposing loading status yet.
    const placeholder = container.firstElementChild as HTMLElement | null;
    expect(placeholder).not.toBeNull();
    expect(placeholder?.tagName).toBe('DIV');
    expect(placeholder?.className).toBe('chat-body');
    expect(placeholder?.getAttribute('aria-hidden')).toBe('true');
    expect(screen.queryByRole('status')).toBeNull();
    expect(container.querySelectorAll('.is-skeleton')).toHaveLength(0);

    // After 150ms: switches to status container with 5 skeleton message rows.
    act(() => {
      vi.advanceTimersByTime(150);
    });
    const status = screen.getByRole('status', { name: 'Loading Tico' });
    expect(status.className).toBe('chat-body');
    expect(status.getAttribute('aria-busy')).toBe('true');
    expect(status.querySelectorAll('.msg.is-skeleton')).toHaveLength(5);
    // the face sits in the name's line, as a message's does
    expect(status.querySelectorAll('.msg.is-skeleton > .msg-main > .msg-meta > .sk-16')).toHaveLength(5);
  });

  it('forwards custom className to the pre-150ms placeholder', () => {
    const { container } = render(<MessageBones label="Loading mail" className="lt-bones" />);
    const placeholder = container.firstElementChild as HTMLElement | null;
    expect(placeholder?.className).toBe('lt-bones');
    expect(placeholder?.getAttribute('aria-hidden')).toBe('true');
  });
});
