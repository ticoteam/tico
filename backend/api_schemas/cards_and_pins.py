# pyright: strict
"""The answers of the Cards and pins routes (backend/openapi_v2.py gathers them)."""

from ..api_contract import ref
from ._base import SCHEMAS, items, obj

SCHEMAS['Card'] = obj(
    {
        'id': 'n',
        'template': {
            'enum': [
                'tasks_by_status',
                'tasks_by_stage',
                'done_per_week',
                'needs_you',
                'spend',
                'kpi',
                'automation_runs',
                'latest_pages',
                'needs_attention',
                'unread_threads',
                'my_tasks',
                'updates',
            ]
        },
        'title': 's',
        'heading': 's',
        'name': 's',
        'team_name': 's',
        'settings': 'o',
        'hidden': 'b',
        'data': {'type': ['object', 'null'], 'description': 'What the card shows the caller; null when hidden'},
    },
    required=['id', 'template', 'heading', 'settings', 'hidden', 'data'],
)

SCHEMAS['CardList'] = obj({'cards': items(ref('Card')), 'next': 'n'})

SCHEMAS['Place'] = obj(
    {
        'place': 's',
        'kind': {'enum': ['bot']},
        'saved': 'b',
        'can_edit': 'b',
        'pins': items(
            obj(
                {
                    'id': 'n',
                    'item': 'n',
                    'position': 'i',
                    'size': {'enum': ['small', 'medium', 'large']},
                    'card': ref('Card'),
                    'page': obj(
                        {
                            'file_id': 's',
                            'title': 's',
                            'bot': 's',
                            'updated_at': 's',
                            'archived': 'b',
                            'version': {'type': 'integer', 'description': 'Its current version, when the page is read'},
                            'src': {
                                'type': ['string', 'null'],
                                'description': 'The address its current version shows live from, when the page is read',
                            },
                            'app': obj(
                                {'reads': items('s')},
                                required=['reads'],
                            ),
                        },
                        required=['file_id', 'title', 'bot', 'updated_at', 'archived'],
                    ),
                },
                required=['id', 'item', 'position', 'size'],
            )
        ),
    },
    required=['place', 'kind', 'saved', 'can_edit', 'pins'],
)
