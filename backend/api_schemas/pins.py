# pyright: strict
"""The answers of the Pins routes (backend/openapi_v2.py gathers them)."""

from ._base import SCHEMAS, items, obj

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
