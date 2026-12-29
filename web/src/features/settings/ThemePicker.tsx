import { useState } from 'react';
import { Button } from '@/kit/Button';
import { Dialog } from '@/kit/Dialog';
import { choices, themeNames, type Theme } from '@/prefs';
import './ThemePicker.css';

export function ThemePicker({ theme, choose }: { theme: Theme; choose: (t: Theme) => void }) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" aria-label={`Themes, ${themeNames[theme]}`} title="Themes" className="looks-trigger" aria-haspopup="dialog" onClick={() => setOpen(true)}>
        <svg aria-hidden="true" viewBox="0 0 24 24" width="18" height="18" stroke="currentColor" strokeWidth="1.7" fill="none">
          <path d="M12 3a9 9 0 0 0 0 18c4 0-1-6 4-6h2c6 0 3-12-6-12Z" />
          <g fill="currentColor" stroke="none">
            <circle cx="7" cy="12" r="1.4" />
            <circle cx="10" cy="8" r="1.4" />
            <circle cx="15" cy="8" r="1.4" />
          </g>
        </svg>
        <span>{themeNames[theme]}</span>
      </button>
      <Dialog open={open} onOpenChange={setOpen} title="Choose a theme" actions={<Button onClick={() => setOpen(false)}>Close</Button>}>
        <div className="looks-grid">
          {choices.map((t) => (
            <button
              type="button"
              key={t}
              autoFocus={theme === t}
              onClick={() => {
                choose(t);
                setOpen(false);
              }}
              aria-pressed={theme === t}
            >
              <i data-swatch={t} />
              {themeNames[t]}
            </button>
          ))}
        </div>
      </Dialog>
    </>
  );
}
