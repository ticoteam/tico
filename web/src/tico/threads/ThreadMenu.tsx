import { useState, type ReactElement } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { Field } from '@/kit/Field';
import { ContextMenu, MenuItem, MenuRule } from '@/kit/Menu';
import { archive } from './act';
import { GLYPHS, type Glyph } from './glyphs';
import { iconOf, type AsstThread } from './model';
import { renameThread } from './queries';
import { iconFor } from './rules';
import { useIconPicks, useOpenThread } from './state';
import { ThreadTile } from './ThreadTile';
import WORDS from './words.json';

/** Each glyph in the hue its words.json rule gives it; a plain shape in the thread's own hue. */
const HUE_OF = new Map((WORDS as { icon: string; hue: number }[]).map((r) => [r.icon, r.hue]));

/** A thread's menu on a right click or a long press (a dock row, the head's title): Rename, Change icon, Archive.
    Main has none: it keeps its name and is never archived. */
export function ThreadMenu({ t, children }: { t: AsstThread | undefined; children: ReactElement }) {
  const [dialog, setDialog] = useState<'rename' | 'icon' | null>(null);
  const [open, setOpen] = useOpenThread();
  if (!t || t.main) return children;
  const close = (o: boolean) => !o && setDialog(null);
  return (
    <>
      <ContextMenu
        items={
          <>
            <MenuItem label="Rename" icon="edit" onSelect={() => setDialog('rename')} />
            <MenuItem label="Change icon" icon="smile" onSelect={() => setDialog('icon')} />
            <MenuRule />
            <MenuItem label="Archive" icon="archive" onSelect={() => void archive(t, open, setOpen)} />
          </>
        }
      >
        {children}
      </ContextMenu>
      <Rename t={t} open={dialog === 'rename'} onOpenChange={close} />
      <ChangeIcon t={t} open={dialog === 'icon'} onOpenChange={close} />
    </>
  );
}

function Rename({ t, open, onOpenChange }: { t: AsstThread; open: boolean; onOpenChange: (o: boolean) => void }) {
  const [title, setTitle] = useState(t.title);
  const save = async () => {
    const next = title.trim();
    if (next && next !== t.title) await renameThread(t.id, next);
    onOpenChange(false);
  };
  return (
    <Dialog
      open={open}
      onOpenChange={(o) => {
        if (o) setTitle(t.title);
        onOpenChange(o);
      }}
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
