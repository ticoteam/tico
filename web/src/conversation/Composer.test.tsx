import { QueryClientProvider } from '@tanstack/react-query';
import { StrictMode } from 'react';
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest';
import { directoryQuery, queryClient, type Actor, type Directory } from '@/data';
import { setOfflineSlot, useOfflineSlot } from '@/kit/OfflineBar';
import { closeKeyboard } from '@/lib/keyboard';
import { Toasts } from '@/kit/Toast';
import { Composer } from './Composer';
import { readDraft } from './drafts';

const ME = 'human:me';
const actors: Actor[] = [
  { id: 'human:me', kind: 'person', name: 'Mia Example' },
  { id: 'human:sam', kind: 'person', name: 'Sam Lee' },
  { id: 'human:rita', kind: 'person', name: 'Rita Relish' },
  { id: 'bot:r1', kind: 'agent', name: 'Release Owner', slug: 'release-owner' },
  { id: 'bot:q1', kind: 'agent', name: 'QA', slug: 'qa' },
  { id: 'bot:old', kind: 'agent', name: 'Retired Relay', slug: 'relay', lifecycle: 'archived' },
  { id: 'bot:9f2c', kind: 'agent', name: 'Payroll' },
];

// by its label: the box is a combobox while its names are open, a text box otherwise
const box = () => screen.getByLabelText('Message Tico') as HTMLTextAreaElement;
// each row's name, without the avatar's initials
const names = () => screen.queryAllByRole('option').map((o) => o.querySelector(':scope > span:not(.av)')?.textContent);
const type = (value: string) => fireEvent.change(box(), { target: { value } });

function mount(props: Partial<Parameters<typeof Composer>[0]> = {}) {
  const onSend = vi.fn();
  render(
    <QueryClientProvider client={queryClient}>
      <Composer id="c1" me={ME} to="Tico" onSend={onSend} {...props} />
    </QueryClientProvider>,
  );
  return onSend;
}

beforeEach(() => {
  queryClient.clear();
  queryClient.setQueryData<Directory>(directoryQuery.queryKey, { actors, byId: {} });
});

describe('the box’s words', () => {
  afterEach(() => {
    delete document.documentElement.dataset.layout;
  });

  it('says whom it messages on a computer, and just "Message" on a phone, still read out in full', () => {
    mount();
    expect(box().placeholder).toBe('Message Tico');
    cleanup();
    document.documentElement.dataset.layout = 'cards';
    mount();
    expect(box().placeholder).toBe('Message');
  });
});

describe('the iPhone app closing the keyboard with a drag', () => {
  it('hands the offline notice back to the phone bar, and the draft stays in the box, unsent', () => {
    const bar = document.createElement('div');
    act(() => setOfflineSlot('bar', bar));
    onTestFinished(() => setOfflineSlot('bar', null, bar));
    const onSend = mount();
    const slot = renderHook(() => useOfflineSlot());
    act(() => box().focus());
    type('half a thought');
    expect(slot.result.current).not.toBe(bar);
    act(() => closeKeyboard());
    expect(document.activeElement).not.toBe(box());
    expect(slot.result.current).toBe(bar);
    expect(box().value).toBe('half a thought');
    expect(onSend).not.toHaveBeenCalled();
  });
});

describe('names after @', () => {
  it('lists the matching teammates as an @word is typed, never the writer or a retired agent', () => {
    mount();
    type('hi there');
    expect(screen.queryByRole('listbox')).toBeNull();
    type('hi @');
    expect(names()).toEqual(['Payroll', 'QA', 'Release Owner', 'Rita Relish', 'Sam Lee']);
    expect(box().getAttribute('role')).toBe('combobox');
    expect(box().getAttribute('aria-expanded')).toBe('true');
    type('hi @rel');
    // a name or handle starting with it comes before a word inside one
    expect(names()).toEqual(['Release Owner', 'Rita Relish']);
    type('mail me at me@rel');
    expect(screen.queryByRole('listbox')).toBeNull();
    expect(screen.getByRole('textbox', { name: 'Message Tico' })).toBe(box());
  });

  it('an agent with no slug is written by its name, which the server also reads', () => {
    mount();
    type('ask @pay');
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(box().value).toBe('ask @Payroll ');
  });

  it('a list closed in one message does not stay closed in the next', () => {
    const onSend = mount();
    type('hi @sa');
    fireEvent.keyDown(box(), { key: 'Escape' });
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('hi @sa', []);
    // the next message's @ sits where the closed one did
    type('yo @sa');
    expect(names()).toEqual(['Sam Lee']);
  });

  it('a list closed in one conversation does not stay closed in the next one the box shows', () => {
    const onSend = vi.fn();
    const at = (id: string) => (
      <QueryClientProvider client={queryClient}>
        <Composer id={id} me={ME} to="Tico" onSend={onSend} />
      </QueryClientProvider>
    );
    localStorage.clear();
    const { rerender } = render(at('c1'));
    type('hi @sa');
    fireEvent.keyDown(box(), { key: 'Escape' });
    rerender(at('c2'));
    type('yo @sa');
    // the @ at the same place in the other conversation is not the one closed in the first
    expect(names()).toEqual(['Sam Lee']);
  });

  it('Enter picks the highlighted name in the form the server reads as a mention, and does not send', () => {
    const onSend = mount();
    type('ask @re');
    fireEvent.keyDown(box(), { key: 'ArrowDown' });
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).not.toHaveBeenCalled();
    expect(box().value).toBe('ask @rita ');
    expect(screen.queryByRole('listbox')).toBeNull();
    // with the list gone, Enter sends again
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('ask @rita', []);
  });

  it('Tab or a tap picks an agent by its slug, in the middle of the text', () => {
    mount();
    type('@qa then more');
    box().setSelectionRange(3, 3);
    fireEvent.select(box());
    fireEvent.keyDown(box(), { key: 'Tab' });
    expect(box().value).toBe('@qa then more');
    expect(box().selectionStart).toBe(4);
    type('ping @release');
    fireEvent.click(screen.getByRole('option', { name: 'Release Owner' }));
    expect(box().value).toBe('ping @release-owner ');
  });

  it('a pick with the caret inside an @word replaces the whole word', () => {
    mount();
    type('Ask @release tomorrow');
    box().setSelectionRange(8, 8);
    fireEvent.select(box());
    fireEvent.click(screen.getByRole('option', { name: 'Rita Relish' }));
    expect(box().value).toBe('Ask @rita tomorrow');
  });

  it('a pick ends the replaced word at the first character no name has, never eating the next @mention', () => {
    mount();
    type('@release.@sam then');
    box().setSelectionRange(4, 4);
    fireEvent.select(box());
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(box().value).toBe('@release-owner @sam then');
    // a selection running past the caret goes too
    type('Ask @re!');
    box().setSelectionRange(6, 7);
    fireEvent.select(box());
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(box().value).toBe('Ask @release-owner!');
  });

  it('a pick keeps the punctuation after the @word and adds no space before it', () => {
    mount();
    type('Ask @sa, then go');
    box().setSelectionRange(7, 7);
    fireEvent.select(box());
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(box().value).toBe('Ask @sam, then go');
    expect(box().selectionStart).toBe(8);
    type('Thanks @sa.');
    box().setSelectionRange(10, 10);
    fireEvent.select(box());
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(box().value).toBe('Thanks @sam.');
  });

  it('names only the given members where only they can be reached', () => {
    mount({ mentionOnly: ['bot:q1'] });
    type('@');
    expect(names()).toEqual(['QA']);
  });

  it('keeps the row under the arrow keys in view', () => {
    const seen = vi.fn();
    const own = Element.prototype.scrollIntoView;
    Element.prototype.scrollIntoView = seen;
    onTestFinished(() => {
      Element.prototype.scrollIntoView = own;
    });
    mount();
    type('@');
    fireEvent.keyDown(box(), { key: 'ArrowUp' });
    expect(seen.mock.contexts.at(-1)).toBe(screen.getByRole('option', { name: 'Sam Lee' }));
    expect(seen).toHaveBeenLastCalledWith({ block: 'nearest' });
  });

  it('Escape closes the list and leaves the text; Enter then sends it', () => {
    const onSend = mount();
    type('hi @sa');
    expect(names()).toEqual(['Sam Lee']);
    fireEvent.keyDown(box(), { key: 'Escape' });
    expect(screen.queryByRole('listbox')).toBeNull();
    type('hi @sam');
    expect(screen.queryByRole('listbox')).toBeNull();
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('hi @sam', []);
  });

  it('puts the given people and agents first', () => {
    mount({ mentionFirst: ['human:sam', 'bot:q1'] });
    type('@');
    expect(names()).toEqual(['Sam Lee', 'QA', 'Payroll', 'Release Owner', 'Rita Relish']);
  });

  it('shows no list where mentions are off', () => {
    mount({ mentions: false });
    type('@sa');
    expect(screen.queryByRole('listbox')).toBeNull();
  });
});

describe('files', () => {
  const made: string[] = [];
  const freed: string[] = [];
  beforeEach(() => {
    made.length = 0;
    freed.length = 0;
    Object.assign(URL, {
      createObjectURL: () => {
        made.push(`blob:${made.length}`);
        return made.at(-1);
      },
      revokeObjectURL: (u: string) => freed.push(u),
    });
  });
  const file = (name: string, type: string, size = 3) => {
    const f = new File(['abc'], name, { type });
    if (size !== 3) Object.defineProperty(f, 'size', { value: size });
    return f;
  };
  const paste = (files: File[]) => fireEvent.paste(box(), { clipboardData: { files, types: ['Files'] } });
  const pasteText = (text: string) => fireEvent.paste(box(), {
    clipboardData: { files: [], types: ['text/plain'], getData: (type: string) => type === 'text/plain' ? text : '' },
  });
  const largePaste = 'é'.repeat(16 * 1024);
  const drop = (files: File[]) => fireEvent.drop(box(), { dataTransfer: { files, types: ['Files'] } });
  const tray = () => screen.queryAllByRole('button', { name: /^Remove / }).map((b) => b.getAttribute('aria-label'));

  it('takes pasted and dropped files into the tray, a picture as itself, and sends them', () => {
    const onSend = mount();
    render(<Toasts />);
    const shot = file('image.png', 'image/png');
    paste([shot]);
    const pdf = file('brief.pdf', 'application/pdf');
    drop([pdf]);
    // a drop on the tray is the box's too
    const notes = file('notes.txt', 'text/plain');
    fireEvent.drop(screen.getByRole('button', { name: 'Remove brief.pdf' }), { dataTransfer: { files: [notes], types: ['Files'] } });
    fireEvent.click(screen.getByRole('button', { name: 'Remove notes.txt' }));
    expect(tray()).toEqual(['Remove image.png', 'Remove brief.pdf']);
    expect(document.querySelector('.composer-thumb img')?.getAttribute('src')).toBe('blob:0');
    // a press removes it, and frees its picture
    fireEvent.click(screen.getByRole('button', { name: 'Remove image.png' }));
    expect(freed).toEqual(['blob:0']);
    paste([shot]);
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('', [pdf, shot]);
    expect(tray()).toEqual([]);
    expect(freed).toEqual(['blob:0', 'blob:1']);
  });

  it('lets spreadsheet paste with both text/plain and image paste text without attaching the picture', () => {
    mount();
    const shot = file('image.png', 'image/png');
    const ev = fireEvent.paste(box(), {
      clipboardData: {
        files: [shot],
        types: ['text/plain', 'Files'],
        getData: (t: string) => (t === 'text/plain' ? 'Col A\tCol B' : ''),
      },
    });
    expect(ev).toBe(true);
    expect(tray()).toEqual([]);
  });

  it('ignores Enter while confirming an IME composition (isComposing or Safari keyCode 229)', () => {
    const onSend = mount();
    type('にほん');
    fireEvent.keyDown(box(), { key: 'Enter', isComposing: true });
    fireEvent.keyDown(box(), { key: 'Enter', keyCode: 229 });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('にほん', []);
  });

  it('keeps to the server caps and says which one left a file out', async () => {
    mount();
    render(<Toasts />);
    drop([file('huge.mov', 'video/quicktime', 50_000_001)]);
    expect(await screen.findByText('Files up to 50 MB')).toBeTruthy();
    expect(tray()).toEqual([]);
    paste(Array.from({ length: 26 }, (_, i) => file(`${i}.txt`, 'text/plain')));
    expect(await screen.findByText('Up to 25 files')).toBeTruthy();
    expect(tray()).toHaveLength(25);
    cleanup();
    mount();
    render(<Toasts />);
    // two files of 49.9 MB pass the per-file cap but not the request's
    drop([file('a.bin', '', 49_900_000), file('b.bin', '', 49_900_000)]);
    expect(await screen.findByText('Up to 99 MB a message')).toBeTruthy();
    expect(tray()).toEqual(['Remove a.bin']);
  });

  it('sends files only with words where the box needs them', () => {
    mount({ needsText: true });
    paste([file('image.png', 'image/png')]);
    const send = screen.getByRole('button', { name: 'Send' }) as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    type('What is this?');
    expect(send.disabled).toBe(false);
  });

  it('attaches text at 32 KiB of UTF-8, gives repeated pastes distinct names, and sends the files alone', async () => {
    const onSend = mount();
    expect(pasteText(largePaste)).toBe(false);
    expect(pasteText(largePaste)).toBe(false);
    expect(box().value).toBe('');
    expect(tray()).toEqual(['Remove pasted-text.txt', 'Remove pasted-text-2.txt']);

    fireEvent.click(screen.getByRole('button', { name: 'Send' }));
    const [[text, files]] = onSend.mock.calls as [[string, File[]]];
    expect(text).toBe('');
    expect(files).toHaveLength(2);
    expect(files[0]).toBeInstanceOf(File);
    expect(files[0]).toMatchObject({ name: 'pasted-text.txt', type: 'text/plain', size: 32 * 1024 });
    expect(await files[0]!.text()).toBe(largePaste);
  });

  it('leaves a paste one byte below the threshold to the browser', () => {
    mount();
    expect(pasteText(largePaste.slice(1) + 'x')).toBe(true);
    expect(tray()).toEqual([]);
  });

  it.each([{ ctrlKey: true }, { metaKey: true }, { ctrlKey: true, key: 'М', code: 'KeyV' }])('keeps Shift-paste inline and attaches the next ordinary paste (%o)', (modifier) => {
    mount();
    fireEvent.keyDown(box(), { key: 'V', shiftKey: true, ...modifier });
    expect(pasteText(largePaste)).toBe(true);
    expect(tray()).toEqual([]);
    expect(pasteText(largePaste)).toBe(false);
    expect(tray()).toEqual(['Remove pasted-text.txt']);
  });

  it('frees the pictures when the box goes', () => {
    mount();
    paste([file('a.png', 'image/png'), file('b.webp', 'image/webp')]);
    cleanup();
    expect(freed.sort()).toEqual(['blob:0', 'blob:1']);
  });

  it('takes no files where it attaches none: a paste stays the browser\'s', () => {
    mount({ attach: false });
    const pasted = paste([file('image.png', 'image/png')]);
    drop([file('brief.pdf', 'application/pdf')]);
    expect(pasteText(largePaste)).toBe(true);
    expect(tray()).toEqual([]);
    // not prevented: the browser pastes what it can as words
    expect(pasted).toBe(true);
  });
});

describe('the offline bar', () => {
  it('stands right above the box while it is typed in, and leaves with the focus or the box', () => {
    const slot = renderHook(() => useOfflineSlot());
    const view = render(
      <QueryClientProvider client={queryClient}>
        <Composer id="c1" me={ME} to="Tico" onSend={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(slot.result.current).toBeNull();
    act(() => box().focus());
    const at = slot.result.current;
    expect(at?.className).toBe('offbar-slot');
    // right above the box: the slot comes before it
    expect(at && at.compareDocumentPosition(box()) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    act(() => box().blur());
    expect(slot.result.current).toBeNull();
    act(() => box().focus());
    expect(slot.result.current).toBe(at);
    // gone while typed in (the chat closed): its slot goes with it
    view.unmount();
    expect(slot.result.current).toBeNull();
  });

  it('keeps the slot of a box focused as it mounts, through Strict Mode setting its effects up twice', () => {
    const slot = renderHook(() => useOfflineSlot());
    render(
      <StrictMode>
        <QueryClientProvider client={queryClient}>
          <Composer id="c1" me={ME} to="Tico" onSend={vi.fn()} fill={{ text: 'Ship it' }} />
        </QueryClientProvider>
      </StrictMode>,
    );
    expect(document.activeElement).toBe(box());
    const at = slot.result.current;
    expect(at?.className).toBe('offbar-slot');
    expect(at && at.compareDocumentPosition(box()) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });
});

describe('the draft', () => {
  const stored = () => localStorage.getItem(`tico-next:draft.v1:${ME}:c1`);

  it('is stored once typing pauses, read back meanwhile, and stored at once on a send and when the box goes', () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] });
    onTestFinished(() => {
      vi.useRealTimers();
    });
    localStorage.clear();
    const onSend = vi.fn(() => new Promise<boolean>(() => {}));
    render(
      <QueryClientProvider client={queryClient}>
        <Composer id="c1" me={ME} to="Tico" onSend={onSend} />
      </QueryClientProvider>,
    );
    type('h');
    type('hel');
    type('hello');
    expect(stored()).toBeNull();
    expect(readDraft(ME, 'c1')).toBe('hello');
    act(() => void vi.advanceTimersByTime(300));
    expect(JSON.parse(stored()!).text).toBe('hello');
    // a send stores the words as sent before it answers
    type('hello there');
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('hello there', []);
    expect(JSON.parse(stored()!).text).toBe('hello there');
    cleanup();
    // typed and gone before the pause: still stored
    render(
      <QueryClientProvider client={queryClient}>
        <Composer id="c1" me={ME} to="Tico" onSend={onSend} />
      </QueryClientProvider>,
    );
    expect(box().value).toBe('hello there');
    type('hello again');
    cleanup();
    expect(JSON.parse(stored()!).text).toBe('hello again');
  });

  it('starts with the words a page before this one could not send, ahead of what was typed there since, once', () => {
    localStorage.clear();
    const who = 'human:back'; // not met by this page yet
    const day = 86_400_000;
    localStorage.setItem(
      `tico-next:unsent.v1:${who}`,
      JSON.stringify({ c1: { text: 'Ship it', at: Date.now() - day }, c2: { text: 'Label fixed', at: Date.now() - day }, c3: { text: 'Long ago', at: Date.now() - 31 * day } }),
    );
    localStorage.setItem(`tico-next:draft.v1:${who}:c2`, JSON.stringify({ text: 'And one more', at: Date.now() }));
    render(
      <QueryClientProvider client={queryClient}>
        <Composer id="c1" me={who} to="Tico" onSend={vi.fn()} />
      </QueryClientProvider>,
    );
    expect(box().value).toBe('Ship it');
    expect(readDraft(who, 'c2')).toBe('Label fixed\n\nAnd one more');
    expect(readDraft(who, 'c3')).toBe('');
    expect(localStorage.getItem(`tico-next:unsent.v1:${who}`)).toBeNull();
    // cleared: they do not come back
    type('');
    cleanup();
    expect(readDraft(who, 'c1')).toBe('');
  });
});

describe('a picked picture opens large; only its X removes it', () => {
  const made: string[] = [];
  const freed: string[] = [];
  beforeEach(() => {
    made.length = 0;
    freed.length = 0;
    // the page's own blob: addresses, the only ones the picture viewer draws with `local`
    Object.assign(URL, {
      createObjectURL: () => {
        made.push(`blob:${location.origin}/${made.length}`);
        return made.at(-1);
      },
      revokeObjectURL: (u: string) => freed.push(u),
    });
  });
  const file = (name: string, type: string) => new File(['abc'], name, { type });
  const paste = (files: File[]) => fireEvent.paste(box(), { clipboardData: { files, types: ['Files'] } });
  // the open viewer is modal: the tray under it is hidden from the accessibility tree, and still there
  const removes = () => screen.queryAllByRole('button', { name: /^Remove /, hidden: true }).map((b) => b.getAttribute('aria-label'));
  const front = file('front.png', 'image/png');
  const back = file('back.webp', 'image/webp');
  const brief = file('brief.pdf', 'application/pdf');

  it('opens a picture in the viewer, walks the tray’s pictures, and keeps every file picked', async () => {
    mount();
    paste([front, brief, back]);
    fireEvent.click(screen.getByRole('button', { name: 'Open front.png' }));
    expect(await screen.findByRole('dialog', { name: 'front.png' })).toBeTruthy();
    // two pictures and a PDF: the viewer walks the pictures alone
    expect(screen.getByText('1 of 2')).toBeTruthy();
    expect(removes()).toEqual(['Remove front.png', 'Remove brief.pdf', 'Remove back.webp']);
    fireEvent.click(screen.getByRole('button', { name: 'Next' }));
    expect(await screen.findByRole('img', { name: 'back.webp' })).toBeTruthy();
    expect(removes()).toEqual(['Remove front.png', 'Remove brief.pdf', 'Remove back.webp']);
  });

  it.each([
    ['Escape', () => fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })],
    ['Close', () => fireEvent.click(screen.getByRole('button', { name: 'Close' }))],
  ])('closes on %s, and every picked file stays', async (_, close) => {
    mount();
    paste([front, brief]);
    fireEvent.click(screen.getByRole('button', { name: 'Open front.png' }));
    await screen.findByRole('dialog', { name: 'front.png' });
    close();
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(removes()).toEqual(['Remove front.png', 'Remove brief.pdf']);
  });

  it('removes a picture only with its X, and opens no viewer then', () => {
    mount();
    paste([front, back]);
    fireEvent.click(screen.getByRole('button', { name: 'Remove front.png' }));
    expect(removes()).toEqual(['Remove back.webp']);
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('gives a PDF an X and nothing to open', () => {
    mount();
    paste([brief]);
    expect(screen.queryByRole('button', { name: 'Open brief.pdf' })).toBeNull();
    fireEvent.click(screen.getByText('brief.pdf'));
    expect(removes()).toEqual(['Remove brief.pdf']);
    fireEvent.click(screen.getByRole('button', { name: 'Remove brief.pdf' }));
    expect(removes()).toEqual([]);
  });

  it('opens a picked video large, playing with the browser’s controls', async () => {
    mount();
    const clip = file('clip.mp4', 'video/mp4');
    paste([clip]);
    fireEvent.click(screen.getByRole('button', { name: 'Open clip.mp4' }));
    const dialog = await screen.findByRole('dialog', { name: 'clip.mp4' });
    const video = dialog.querySelector('video');
    expect(video?.controls).toBe(true);
    expect(video?.getAttribute('src')).toMatch(/^blob:/);
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    expect(removes()).toEqual(['Remove clip.mp4']);
  });

  it('puts Open before Remove for each picture in the tab order', () => {
    mount();
    paste([front, brief]);
    const tray = document.querySelector('.composer-tray')!;
    const order = [...tray.querySelectorAll('button')].map((b) => b.getAttribute('aria-label'));
    expect(order).toEqual(['Open front.png', 'Remove front.png', 'Remove brief.pdf']);
  });

  it('keeps the box’s focus while a tray button is pressed, so its blur cannot move the tray under the finger', () => {
    mount();
    paste([front, brief]);
    box().focus();
    for (const name of ['Open front.png', 'Remove front.png', 'Remove brief.pdf'])
      expect(fireEvent.mouseDown(screen.getByRole('button', { name })), name).toBe(false);
  });

  it('frees the viewer’s addresses once its files leave the tray', async () => {
    const onSend = mount();
    paste([front]);
    fireEvent.click(screen.getByRole('button', { name: 'Open front.png' }));
    const dialog = await screen.findByRole('dialog', { name: 'front.png' });
    const shown = screen.getByRole('img', { name: 'front.png' }).getAttribute('src')!;
    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    fireEvent.keyDown(box(), { key: 'Enter' });
    expect(onSend).toHaveBeenCalledWith('', [front]);
    expect(freed).toContain(shown);
  });
});
