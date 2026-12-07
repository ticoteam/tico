import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it } from 'vitest';
import { Avatar } from './Avatar';

afterEach(cleanup);

describe('a face’s busy ring', () => {
  it('rings a face working now, and one with something waiting on you amber, which wins; each says so', () => {
    render(
      <>
        <Avatar kind="agent" name="Finance Owner" live />
        <Avatar kind="person" name="Eli Navarro" ask live />
        <Avatar kind="agent" name="Recruiter" />
      </>,
    );
    const working = screen.getByRole('img', { name: 'Finance Owner, working now' });
    expect(working.classList.contains('is-live')).toBe(true);
    const asking = screen.getByRole('img', { name: 'Eli Navarro, waiting on you' });
    expect(asking.classList.contains('is-ask')).toBe(true);
    expect(asking.classList.contains('is-live')).toBe(false);
    const still = screen.getByRole('img', { name: 'Recruiter' });
    expect(still.className).not.toMatch(/is-(live|ask)/);
  });
});
