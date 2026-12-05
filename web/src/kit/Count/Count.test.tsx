import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { Count } from './Count';

describe('Count', () => {
  it('uses the one count style and caps at 99+', () => {
    render(
      <>
        <Count n={7} label="7 tasks" />
        <Count n={140} label="140 tasks" />
      </>,
    );
    expect(screen.getByLabelText('7 tasks').className).toBe('count');
    expect(screen.getByLabelText('140 tasks').textContent).toBe('99+');
  });
});
