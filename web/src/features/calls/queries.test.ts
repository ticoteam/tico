import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { queryClient } from '@/data';
import { editItem, meetKeys, type MeetingItem, type MeetingItems } from './queries';

const meeting = 'm1';
const items = (doc: MeetingItem[]): MeetingItems => ({ id: meeting, can_send: true, can_push: true, sections: { doc, task: [], feature: [] } });
const onScreen = (id: string) => queryClient.getQueryData<MeetingItems>(meetKeys.items(meeting))?.sections.doc.find((x) => x.id === id) as MeetingItem;

describe('editItem', () => {
  beforeEach(() => {
    queryClient.clear();
  });
  afterEach(() => vi.unstubAllGlobals());

  it('edits the same item twice, sending the version the first edit answered', async () => {
    queryClient.setQueryData(meetKeys.items(meeting), items([{ id: 'i1', status: 'open', section: 'doc', text: 'first', version: 1 }]));
    // The server answers an edit with {item}, the item at its new version (meeting_items.py editMeetingItem).
    // The edit goes out by the typed operation(), so the fake is the network itself. A refetch of the list never answers.
    const versions: number[] = [];
    vi.stubGlobal('fetch', async (_url: string, init?: RequestInit) => {
      if ((init?.method ?? 'GET') === 'GET') return new Promise<Response>(() => {});
      const { text, version } = JSON.parse(init?.body as string) as { text: string; version: number };
      versions.push(version);
      const item = { id: 'i1', status: 'open', section: 'doc', text, version: version + 1 };
      return new Response(JSON.stringify({ item }), { status: 200, headers: { 'Content-Type': 'application/json' } });
    });

    await editItem(meeting, onScreen('i1'), 'second');
    expect(onScreen('i1')).toMatchObject({ text: 'second', version: 2 });

    await editItem(meeting, onScreen('i1'), 'third');
    expect(versions).toEqual([1, 2]);
    expect(onScreen('i1')).toMatchObject({ text: 'third', version: 3 });
    expect(onScreen('i1')).not.toHaveProperty('item');
  });
});
