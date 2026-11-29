import { beforeEach, describe, expect, it, vi } from 'vitest';
import { api } from '@/api/client';
import { queryClient } from '@/data';
import { editItem, meetKeys, type MeetingItem, type MeetingItems } from './queries';

const meeting = 'm1';
const items = (doc: MeetingItem[]): MeetingItems => ({ id: meeting, can_send: true, can_push: true, sections: { doc, task: [], feature: [] } });
const onScreen = (id: string) => queryClient.getQueryData<MeetingItems>(meetKeys.items(meeting))?.sections.doc.find((x) => x.id === id) as MeetingItem;

describe('editItem', () => {
  beforeEach(() => {
    queryClient.clear();
    vi.restoreAllMocks();
    vi.spyOn(api, 'get').mockResolvedValue(new Promise(() => {}));
  });

  it('edits the same item twice, sending the version the first edit answered', async () => {
    queryClient.setQueryData(meetKeys.items(meeting), items([{ id: 'i1', status: 'open', section: 'doc', text: 'first', version: 1 }]));
    // The server answers an edit with {item}, the item at its new version (meeting_items.py editMeetingItem).
    const post = vi.spyOn(api, 'post').mockImplementation(async (_path: string, body: unknown) => {
      const { text, version } = body as { text: string; version: number };
      return { item: { id: 'i1', status: 'open', section: 'doc', text, version: version + 1 } };
    });

    await editItem(meeting, onScreen('i1'), 'second');
    expect(onScreen('i1')).toMatchObject({ text: 'second', version: 2 });

    await editItem(meeting, onScreen('i1'), 'third');
    expect(post.mock.calls.map((c) => (c[1] as { version: number }).version)).toEqual([1, 2]);
    expect(onScreen('i1')).toMatchObject({ text: 'third', version: 3 });
    expect(onScreen('i1')).not.toHaveProperty('item');
  });
});
