import { hearListClicks } from '@/lib';

/** A press on a row of a list (its `data-list`; '' is Needs you), as the lists draw them: the navigation it starts opens
    the task with that list, and from Needs you marks it so (lib openOver). */
export function pressRow(go: () => Promise<void>, list = ''): Promise<void> {
  hearListClicks(document);
  const box = document.createElement('div');
  box.dataset.list = list;
  const row = document.createElement('a');
  let went: Promise<void> = Promise.resolve();
  row.addEventListener('click', () => {
    went = go();
  });
  box.append(row);
  document.body.append(box);
  row.click();
  box.remove();
  return went;
}
