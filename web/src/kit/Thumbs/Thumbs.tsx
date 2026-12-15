import { useState, type ReactNode } from 'react';
import { Icon } from '@/kit/Icon';
import './Thumbs.css';

/** A picture or a video, shown small. */
export interface Thumb {
  id: string;
  name: string;
  video?: boolean;
  /** Its small copy (a picture's /thumb, a video's /poster frame), tried first. */
  src?: string | null;
  /** The picture or video itself, when its small copy is not there (not made yet, or never). */
  full?: string | null;
  /** A line under it: the task it belongs to. */
  sub?: ReactNode;
}

export interface ThumbsProps {
  items: Thumb[];
  /** What the list is, read out. */
  label: string;
  onOpen: (item: Thumb) => void;
  /** One row that scrolls sideways (at the top of a task), else tiles that wrap. */
  strip?: boolean;
  /** Each picture read only once it nears the screen: a list of any length (a task's). A short one (an agent's six at
      most) reads them all at once. */
  lazy?: boolean;
}

/** Pictures and videos as previews, newest first: a press opens one. A video shows its frame and a play mark; one with
    nothing to show is a plain card with its mark. */
export function Thumbs({ items, label, onOpen, strip, lazy }: ThumbsProps) {
  // a copy that does not load falls back to the next, then to the plain card: never a broken image
  const [lost, setLost] = useState<ReadonlySet<string>>(new Set());
  if (!items.length) return null;
  return (
    <ul className={strip ? 'thumbs is-strip' : 'thumbs'} aria-label={label}>
      {items.map((t) => {
        const imgFace = t.video ? (t.src && !lost.has(t.src) ? t.src : null) : [t.src, t.full].find((s): s is string => !!s && !lost.has(s));
        const videoFace = !imgFace && t.video && t.full && !lost.has(t.full) ? t.full : null;
        return (
          <li key={t.id} className="thumb-item">
            <button type="button" className={t.video ? 'thumb is-video' : 'thumb'} title={t.name} aria-label={t.name} data-target={`thumb:${t.id}`} onClick={() => onOpen(t)}>
              {imgFace ? (
                <img src={imgFace} alt="" {...(lazy && { loading: 'lazy' as const })} onError={() => setLost((was) => new Set(was).add(imgFace))} />
              ) : videoFace ? (
                <video
                  src={videoFace.includes('#') ? videoFace : `${videoFace}#t=0.001`}
                  muted
                  playsInline
                  preload="metadata"
                  aria-hidden="true"
                  onError={() => setLost((was) => new Set(was).add(videoFace))}
                />
              ) : (
                !t.video && <Icon name="file" />
              )}
              {t.video && (
                <span className="thumb-play">
                  <Icon name="play" />
                </span>
              )}
            </button>
            {t.sub && <span className="thumb-sub">{t.sub}</span>}
          </li>
        );
      })}
    </ul>
  );
}
