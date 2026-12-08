import { useMutation, useQuery } from '@tanstack/react-query';
import { useState, type FormEvent } from 'react';
import { Button } from '@/kit/Button';
import { Checkbox } from '@/kit/Checkbox';
import { Empty } from '@/kit/Empty';
import { Field } from '@/kit/Field';
import { Segmented } from '@/kit/Segmented';
import { Select } from '@/kit/Select';
import { newId } from '@/lib/ids';
import { Section } from '@/pagekinds';
import { DateTimeField, DeliveryFeedback, useSocialSend } from './parts';
import { accountsQuery, uploadMedia, type MediaItem } from './queries';
import { accountActive, accountName, deliveryProblem, errorMessage, futureDate, handle, httpsUrl, platformName, timezone } from './values';

const TIMING = [{ value: 'now', label: 'Post now' }, { value: 'schedule', label: 'Schedule' }] as const;
const MEDIA_TYPES = [{ value: 'image', label: 'Image' }, { value: 'video', label: 'Video' }] as const;
type Attachment = MediaItem & { id: string; name: string };

export function Compose() {
  const accounts = useQuery(accountsQuery).data?.accounts ?? [];
  const [selected, setSelected] = useState<string[]>([]);
  const [content, setContent] = useState('');
  const [thread, setThread] = useState<{ id: string; content: string }[]>([]);
  const [attachments, setAttachments] = useState<Attachment[]>([]);
  const [mediaUrl, setMediaUrl] = useState('');
  const [mediaType, setMediaType] = useState<MediaItem['type']>('image');
  const [timing, setTiming] = useState<'now' | 'schedule'>('now');
  const [scheduled, setScheduled] = useState('');
  const send = useSocialSend();
  const upload = useMutation({
    mutationFn: uploadMedia,
    onSuccess: (media, file) => setAttachments((prev) => [...prev, { ...media, id: newId(), name: file.name }]),
  });
  const active = accounts.filter(accountActive);
  const platforms = selected.flatMap((id) => {
    const account = active.find((item) => item.account_id === id);
    return account ? [{ platform: account.platform, account_id: id }] : [];
  });
  const supportsThread = platforms.some((target) => target.platform === 'twitter');
  const twitterOnly = platforms.every(({ platform }) => platform === 'twitter');
  const threadReplies = supportsThread ? thread.filter((tweet) => tweet.content.trim()).map(({ content }) => ({ content })) : [];
  const media = httpsUrl(mediaUrl.trim());
  const hasPost = content.trim() || attachments.length || (twitterOnly && threadReplies.length);
  const ready = platforms.length > 0 && hasPost && (timing === 'now' || futureDate(scheduled)) && !upload.isPending;

  function submit(event: FormEvent) {
    event.preventDefault();
    const first = platforms[0];
    if (!ready || !first || send.isPending) return;
    const time = timing === 'now' ? { publish_now: true } : { scheduled_for: new Date(scheduled).toISOString(), timezone: timezone() };
    const mediaItems = attachments.map(({ type, url }) => ({ type, url }));
    // Zernio publishes the root of an X thread from threadItems, along with any media on that item.
    const threadItems = threadReplies.length && (content.trim() || mediaItems.length)
      ? [{ content, ...(mediaItems.length ? { mediaItems } : {}) }, ...threadReplies]
      : threadReplies;
    send.mutate({
      operation: 'post',
      destination: `${first.platform}:${first.account_id}`,
      payload: {
        content, platforms, ...time,
        ...(mediaItems.length ? { media_items: mediaItems } : {}),
        ...(threadItems.length ? { platform_specific_data: twitterOnly ? { threadItems } : { twitter: { threadItems } } } : {}),
      },
    }, { onSuccess: ({ action }) => {
      if (deliveryProblem(action)) return;
      setContent('');
      setThread([]);
      setAttachments([]);
      setMediaUrl('');
      setScheduled('');
    } });
  }

  return <Section name="Compose post">
    {!active.length ? <Empty title="Connect an active account to post" /> : <form className="social-form" onSubmit={submit}>
      <fieldset className="social-form" disabled={send.isPending}>
        <fieldset className="social-accounts">
          <legend className="f-label">Post to</legend>
          {accounts.map((account) => <Checkbox
            key={account.account_id}
            label={`${platformName(account.platform)} · ${account.username ? handle(account.username) : accountName(account)}`}
            checked={platforms.some((item) => item.account_id === account.account_id)}
            disabled={!accountActive(account) || (platforms.length >= 20 && !selected.includes(account.account_id))}
            onCheckedChange={(checked) => setSelected((prev) => checked ? [...prev, account.account_id] : prev.filter((id) => id !== account.account_id))}
          />)}
        </fieldset>
        <div>
          <Field label="Post content" area value={content} onValueChange={setContent} />
          <small className="social-muted">{Array.from(content).length} characters</small>
        </div>
        {supportsThread && <div className="social-form">
          {thread.map((tweet, index) => <div key={tweet.id} className="social-inline-field">
            <Field label={`Tweet ${index + 2}`} area value={tweet.content}
              onValueChange={(value) => setThread((prev) => prev.map((item) => item.id === tweet.id ? { ...item, content: value } : item))} />
            <Button variant="quiet" aria-label={`Remove tweet ${index + 2}`} onClick={() => setThread((prev) => prev.filter((item) => item.id !== tweet.id))}>Remove</Button>
          </div>)}
          <div><Button icon="plus" aria-label="Add tweet to thread" onClick={() => setThread((prev) => [...prev, { id: newId(), content: '' }])}>Add tweet</Button></div>
        </div>}
        <fieldset className="social-form">
          <legend className="f-label">Media</legend>
          <label className="f">
            <span className="f-label">Upload an image or video</span>
            <input type="file" accept="image/*,video/*" disabled={upload.isPending} onChange={(event) => {
              const file = event.currentTarget.files?.[0];
              event.currentTarget.value = '';
              if (file) upload.mutate(file);
            }} />
          </label>
          {upload.isPending && <span role="status">Uploading media…</span>}
          {upload.isError && <p role="alert">{errorMessage(upload.error)}</p>}
          <div className="social-inline-field">
            <Field label="Media URL" type="url" placeholder="https://" value={mediaUrl} onValueChange={setMediaUrl} />
            <Select label="Media type" options={MEDIA_TYPES} value={mediaType} onValueChange={setMediaType} />
            <Button disabled={!media} onClick={() => {
              if (!media) return;
              setAttachments((prev) => [...prev, { url: media, type: mediaType, id: newId(), name: media }]);
              setMediaUrl('');
            }}>Add URL</Button>
          </div>
          {attachments.map(({ id, name, url, type }) => <div key={id} className="social-row">
            {type === 'image' && <img className="social-avatar" src={url} alt="" referrerPolicy="no-referrer" />}
            <span className="social-grow social-clip" title={name}>{name}</span>
            <Button variant="quiet" aria-label={`Remove media ${name}`} onClick={() => setAttachments((prev) => prev.filter((item) => item.id !== id))}>Remove</Button>
          </div>)}
        </fieldset>
        <div className="social-form">
          <Segmented label="Publish timing" options={TIMING} value={timing} onValueChange={setTiming} />
          {timing === 'schedule' && <DateTimeField label={`Publish date and time (${timezone()})`} value={scheduled} onChange={setScheduled} />}
        </div>
        <div><Button type="submit" variant="primary" busy={send.isPending} disabled={!ready}>{timing === 'now' ? 'Post now' : 'Schedule post'}</Button></div>
      </fieldset>
      <DeliveryFeedback action={send.data?.action} error={send.error} />
    </form>}
  </Section>;
}
