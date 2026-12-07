import { render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { onAnswered } from './answered';
import { AnswerDone, AskCard, AskSlot, PageAnswers, useAnswering } from './AskCard';

/* On a computer the note sits in the buttons' row, at its left, only while that row is the card's last line: with no
   buttons, or with what went wrong said under them, it stays in the card's top line. On a phone it is always there. */
describe('AskCard', () => {
  afterEach(() => {
    delete document.documentElement.dataset.layout;
  });

  const where = (props: Partial<Parameters<typeof AskCard>[0]>) => {
    const { unmount } = render(<AskCard name="Send the letter" note="Sends now" end={<span />} {...props} />);
    const note = screen.queryByText('Sends now');
    // ask.css .askcard-note: a long note shortens with an ellipsis rather than push out the ask and the face
    if (note) expect(note.className).toBe('askcard-note');
    const at = note?.closest('.an-row') ? 'row' : note?.closest('.askcard-top') ? 'top' : null;
    unmount();
    return at;
  };
  const approve = <button>Approve</button>;

  it('puts the note in the buttons row only when that row ends the card', () => {
    expect(where({ actions: approve })).toBe('row');
    expect(where({ actions: approve, error: 'It did not send' })).toBe('top');
    expect(where({})).toBe('top');
    expect(where({ error: 'It did not load' })).toBe('top');
    expect(where({ actions: approve, asked: true })).toBe('top');
    expect(where({ actions: approve, asking: true })).toBe(null);
  });

  it('keeps the note in the top line on a phone', () => {
    document.documentElement.dataset.layout = 'cards';
    expect(where({ actions: approve })).toBe('top');
    expect(where({ actions: approve, asking: true })).toBe('top');
  });

  it('in a sheet whose one row holds its buttons (the Inbox), draws flat with its buttons in that row and the note on top', () => {
    const row = document.body.appendChild(document.createElement('div'));
    render(
      <AskSlot value={row}>
        <AskCard name="Send the letter" note="Sends now" end={<span />} actions={approve} />
      </AskSlot>,
    );
    const card = screen.getByRole('region', { name: 'The decision' });
    expect(card.classList.contains('is-flat')).toBe(true);
    expect(card.querySelector('button')).toBeNull();
    expect(row.querySelector('button')?.textContent).toBe('Approve');
    expect(screen.getByText('Sends now').closest('.askcard-top')).toBeTruthy();
    row.remove();
  });
});

/* A card that is a row of Comments' list can go while its answer is on its way (scrolled away, or its ask settled
   first): the page still hears the answer. Anywhere else a card that went says nothing to the page. */
describe('useAnswering', () => {
  const heard: unknown[] = [];
  let off = () => {};
  afterEach(() => {
    off();
    heard.length = 0;
  });

  const answerThenGo = (owned: boolean) => {
    let moveOn = () => {};
    function Card() {
      moveOn = useAnswering().moveOn;
      return null;
    }
    off = onAnswered((a) => heard.push(a));
    const { unmount } = render(
      <PageAnswers value={owned}>
        <Card />
      </PageAnswers>,
    );
    unmount();
    moveOn();
  };

  it('tells the page of an answer that lands after its row went, in a list the page owns', () => {
    answerThenGo(true);
    expect(heard).toHaveLength(1);
  });

  it('says nothing of an answer that lands after a card elsewhere went', () => {
    answerThenGo(false);
    expect(heard).toHaveLength(0);
  });

  it('tells a card answered away from its task (the Inbox) whether its answer was taken or refused', () => {
    const done = vi.fn();
    let card!: ReturnType<typeof useAnswering>;
    function Card() {
      card = useAnswering();
      return null;
    }
    render(
      <AnswerDone value={done}>
        <Card />
      </AnswerDone>,
    );
    card.refused({ error: 'not_allowed' });
    card.moveOn();
    expect(done.mock.calls).toEqual([[false], [true]]);
  });
});
