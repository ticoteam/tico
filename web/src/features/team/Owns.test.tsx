import { fireEvent, render, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ownedThings, pipelineHue } from './model';
import { OwnsRow } from './Owns';

const ANA = { id: 'bot:0190-ana', slug: 'ana' };
const stage = (id: string, name: string, owner?: string) => ({ id, name, owner });
const pipeline = (id: string, name: string, manager: string | null, stages: ReturnType<typeof stage>[] = []) => ({ id, name, manager, stages });

describe('what an agent owns, as a list', () => {
  it('puts the pipelines it manages first, then its stages in pipeline order; a pipeline it only has stages in is no pipeline icon', () => {
    const things = ownedThings(
      [
        pipeline('release', 'Release', null, [stage('qa', 'Bot QA', 'ana'), stage('ship', 'Ship')]),
        pipeline('docs', 'Docs', 'bot:0190-ana', [stage('draft', 'Draft', '0190-ana')]),
        pipeline('site', 'Site', 'nobody'),
      ],
      ANA.id,
      ANA.slug,
    );
    expect(things.map((t) => `${t.kind}:${t.label}:${t.glyph}`)).toEqual(['pipeline:Docs:D', 'stage:Bot QA in Release:B', 'stage:Draft in Docs:D']);
    expect(things.map((t) => t.href)).toEqual(['/tasks/docs?panel=pipeline', '/tasks/release?panel=stage%3Aqa', '/tasks/docs?panel=stage%3Adraft']);
    // a stage wears its pipeline's colour, the same every time
    expect(things[2]!.hue).toBe(things[0]!.hue);
    expect(things[1]!.hue).toBe(pipelineHue('release'));
  });
});

describe('the Owns row on an agent card', () => {
  const many = ownedThings(
    [
      pipeline('p1', 'Alpha', 'ana'),
      pipeline('p2', 'Beacon', 'ana'),
      pipeline('p3', 'Cobalt', 'ana', Array.from({ length: 9 }, (_, i) => stage(`s${i}`, `Step ${i}`, 'ana'))),
    ],
    ANA.id,
    ANA.slug,
  );

  it('shows at most nine icons, each a link with its name, then "+N" that lists the rest by name', async () => {
    render(<OwnsRow things={many} />);
    const row = screen.getByRole('group', { name: 'Owns' });
    expect(within(row).getByText('Owns')).toBeTruthy();
    const icons = within(row).getAllByRole('link');
    expect(icons).toHaveLength(9);
    expect(icons[0]!.getAttribute('aria-label')).toBe('Alpha');
    expect(icons[0]!.getAttribute('title')).toBe('Alpha');
    expect(icons[0]!.getAttribute('href')).toBe('/tasks/p1?panel=pipeline');
    expect(icons[3]!.getAttribute('title')).toBe('Step 0 in Cobalt');
    expect(icons[3]!.getAttribute('href')).toBe('/tasks/p3?panel=stage%3As0');
    // a pipeline is a filled square, a stage an outlined circle
    expect(icons[0]!.querySelector('.av.is-agent')).toBeTruthy();
    expect(icons[3]!.querySelector('.av.is-person.own-stage')?.textContent).toBe('S');
    const more = within(row).getByRole('button', { name: '3 more' });
    expect(more.textContent).toBe('+3');
    fireEvent.click(more);
    const pop = await screen.findByRole('dialog', { name: 'Owns' });
    const rest = within(pop).getAllByRole('link');
    expect(rest.map((a) => a.textContent)).toEqual(['SStep 6 in Cobalt', 'SStep 7 in Cobalt', 'SStep 8 in Cobalt']);
    expect(rest[2]!.getAttribute('href')).toBe('/tasks/p3?panel=stage%3As8');
  });

  it('with exactly one thing, shows it as a pill with its name', () => {
    render(<OwnsRow things={ownedThings([pipeline('rel', 'Release', null, [stage('qa', 'Bot QA', 'ana')])], ANA.id, ANA.slug)} />);
    const row = screen.getByRole('group', { name: 'Owns' });
    const pill = within(row).getByRole('link', { name: /Bot QA in Release/ });
    expect(pill.className).toContain('own-pill');
    expect(pill.getAttribute('href')).toBe('/tasks/rel?panel=stage%3Aqa');
    expect(within(row).queryByRole('button')).toBeNull();
  });

  it('owning nothing, draws no row', () => {
    const { container } = render(<OwnsRow things={[]} />);
    expect(container.innerHTML).toBe('');
    expect(screen.queryByRole('group', { name: 'Owns' })).toBeNull();
  });
});
