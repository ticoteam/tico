import { useState, type ReactElement } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { ContextMenu, Menu, MenuItem, MenuRule, MenuSub } from '@/kit/Menu';
import { snoozeTimes } from '@/lib';
import { archive, snooze } from './act';
import { GLYPHS, type Glyph } from './glyphs';
import { iconOf, type AsstThread } from './model';
import { renameThread } from './queries';
import { iconFor } from './rules';
import { useIconPicks } from './state';
import { ThreadTile } from './ThreadTile';
import WORDS from './words.json';

/** Each glyph in the hue its words.json rule gives it; a plain shape in the thread's own hue. */
const HUE_OF = new Map((WORDS as { icon: string; hue: number }[]).map((r) => [r.icon, r.hue]));

/** A thread's menu on a right click or a long press (a dock row, the head's title), or with `click` on a press of
    `children` (a button: the head's title on a computer, so the keys reach it too): Rename, Change icon, Snooze (the
    Inbox's times), Archive. Main has none: it keeps its name and is never snoozed or archived. */
export function ThreadMenu({ t, click = false, children }: { t: AsstThread | undefined; click?: boolean; children: ReactElement }) {
  const [dialog, setDialog] = useState<'rename' | 'icon' | null>(null);
  if (!t || t.main) return children;
  const close = (o: boolean) => !o && setDialog(null);
  const items = (
    <>
      <MenuItem label="Rename" icon="edit" onSelect={() => setDialog('rename')} />
      <MenuItem label="Change icon" icon="smile" onSelect={() => setDialog('icon')} />
      <MenuSub label="Snooze" icon="clock">
        {/* each time is read as it is picked: a menu drawn hours ago still means three hours from now */}
        {snoozeTimes().map((s, i) => (
          <MenuItem key={s.label} label={s.label} onSelect={() => void snooze(t, snoozeTimes()[i]!.until)} />
        ))}
      </MenuSub>
      <MenuRule />
      <MenuItem label="Archive" icon="archive" onSelect={() => void archive(t)} />
    </>
  );
  return (
    <>
      {click ? (
        <Menu trigger={children} side="bottom" align="start">
          {items}
        </Menu>
      ) : (
        <ContextMenu items={items}>{children}</ContextMenu>
      )}
      {/* drawn only while open: each Rename starts from the name as it is now */}
      {dialog === 'rename' && <Rename t={t} onOpenChange={close} />}
      <ChangeIcon t={t} open={dialog === 'icon'} onOpenChange={close} />
    </>
  );
}

function Rename({ t, onOpenChange }: { t: AsstThread; onOpenChange: (o: boolean) => void }) {
  const [title, setTitle] = useState(t.title);
  const save = async () => {
    const next = title.trim();
    if (next && next !== t.title) await renameThread(t.id, next);
    onOpenChange(false);
  };
  return (
    <Dialog
      open
      onOpenChange={onOpenChange}
      title="Rename"
      actions={
        <>
          <Button onClick={() => onOpenChange(false)}>Cancel</Button>
          <Button variant="primary" disabled={!title.trim()} onClick={save}>
            Save
          </Button>
        </>
      }
    >
      <Field label="Name" labelHidden value={title} onValueChange={setTitle} maxLength={200} autoFocus />
    </Dialog>
  );
}

function ChangeIcon({ t, open, onOpenChange }: { t: AsstThread; open: boolean; onOpenChange: (o: boolean) => void }) {
  const [picks, setPicks] = useIconPicks();
  const now = iconOf(t, picks);
  const own = iconFor(t.title, t.id);
  const pick = (glyph: Glyph) => {
    const icon = { glyph, hue: HUE_OF.get(glyph) ?? now.hue };
    const rest = Object.fromEntries(Object.entries(picks).filter(([id]) => id !== t.id));
    // the icon its words give it needs no pick: a pick back to it is forgotten
    setPicks(glyph === own.glyph ? rest : { ...rest, [t.id]: icon });
    onOpenChange(false);
  };
  return (
    <Dialog open={open} onOpenChange={onOpenChange} title="Change icon">
      <div className="th-picks">
        {(Object.keys(GLYPHS) as Glyph[]).map((g) => (
          <button key={g} type="button" className={`th-pick${g === now.glyph ? ' is-on' : ''}`} aria-label={g} aria-pressed={g === now.glyph} onClick={() => pick(g)}>
            <ThreadTile icon={{ glyph: g, hue: HUE_OF.get(g) ?? now.hue }} size={32} />
          </button>
        ))}
      </div>
    </Dialog>
  );
}
