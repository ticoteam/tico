# pyright: strict
"""The answers of the Inbound routes (backend/openapi_v2.py gathers them)."""

from ._base import NUM_N, SCHEMAS, items, obj

SCHEMAS.update(
    {
        'InboundConnectionCompany': {
            **obj(
                {
                    'company_id': {'type': 'string', 'format': 'uuid'},
                    'name': {'type': 'string', 'minLength': 1, 'maxLength': 100},
                }
            ),
            'additionalProperties': False,
        },
        'InboundCompanyConnection': {
            'oneOf': [
                {
                    **obj(
                        {
                            'connected': {'enum': [False]},
                            'scope': {'enum': ['inbox']},
                            'company': {'$ref': '#/components/schemas/InboundConnectionCompany'},
                            'expires_at': {'type': 'number'},
                        }
                    ),
                    'additionalProperties': False,
                },
                {
                    **obj(
                        {
                            'connected': {'enum': [True]},
                            'scope': {'enum': ['inbox']},
                            'company': {'$ref': '#/components/schemas/InboundConnectionCompany'},
                        }
                    ),
                    'additionalProperties': False,
                },
            ]
        },
        'InboundCursor': obj({'cursor': 'i'}),
        'InboundInbox': obj(
            {
                'inbox_id': 's',
                'kind': 's',
                'name': 's',
                'address': 's',
                'state': 's',
                'audience': {'enum': ['company', 'team']},
                'group_id': {'type': ['string', 'null']},
            }
        ),
        # One row of inbound_inboxes as the list reads it (inbound.Inbound.list_inboxes, SELECT *).
        'InboundInboxRow': obj(
            {
                'inbox_id': 's',
                'kind': {'type': 'string', 'description': 'As the inbound service names it'},
                'name': 's',
                'address': 's',
                'state': 's',
                'created_by': 's',
                'period_end': NUM_N,
                'cancel_pending': 'i',
                'used_for': 's',
                'audience': {'enum': ['company', 'team']},
                'group_id': 'n',
            }
        ),
        'InboundInboxes': obj(
            {
                'inboxes': items({'$ref': '#/components/schemas/InboundInboxRow'}),
                'next': {
                    'type': ['string', 'null'],
                    'description': 'The last inbox id of a full page: pass it as after',
                },
                'configured': 'b',
                'last_synced_at': NUM_N,
                'error': 's',
                'gaps': items({'type': 'object'}),
            }
        ),
        'InboundMessage': obj(
            {
                'seq': 'i',
                'message_id': 's',
                'inbox_id': 's',
                'kind': {'enum': ['email', 'sms']},
                'received_at': {'type': 'number', 'description': 'Epoch seconds'},
                'from': 's',
                'subject': 's',
                'preview': 's',
                'has_code': {'type': 'integer', 'enum': [0, 1], 'description': 'SQLite 1 or 0: a code is held'},
                'spam': {'type': 'integer', 'enum': [0, 1]},
                'truncated': {'type': 'integer', 'enum': [0, 1]},
                'retention_removed': {'type': 'integer', 'enum': [0, 1]},
            }
        ),
        'InboundMessages': obj(
            {
                'messages': items({'$ref': '#/components/schemas/InboundMessage'}),
                'next': {'type': ['integer', 'null']},
                'cursor': 'i',
            }
        ),
        'InboundMessageText': obj(
            {
                'message_id': 's',
                'inbox_id': 's',
                'text': 's',
                'untrusted': 'b',
                'next_offset': {'type': ['integer', 'null']},
                'truncated': 'b',
                'screening': 'o',
            },
            required=['message_id', 'inbox_id', 'text', 'untrusted', 'next_offset', 'truncated'],
        ),
        # A message's code, read for whoever asked (inbound.Inbound.read code=True): null when it has none.
        'InboundCode': obj({'code': 'n', 'untrusted': {'enum': [True]}}),
        # A new free email inbox as the inbound service made it (inbound.Inbound.create); its other fields are the
        # service's.
        'InboundInboxCreated': obj({'inbox_id': 's'}),
        # One phone number request as the inbound service lists it (tico-services inbound/requests.py, FIELDS and the
        # inbound_phone_requests table): a price and its expiry only once Tico has quoted it.
        'InboundPhoneRequest': obj(
            {
                'request_id': 's',
                'name': 's',
                'state': {
                    'type': 'string',
                    'description': 'requested, quoted, accepted, approved, provisioning, fulfilled, cancelled, declined '
                    'or failed, as the inbound service moves it',
                },
                'created_by': 's',
                'created_at': 'f',
                'updated_at': 'f',
                'country': 's',
                'duration_days': 'i',
                'price_micros': {'type': ['integer', 'null']},
                'quoted_until': {**NUM_N, 'description': 'Unix seconds: the quote stands until then'},
                'accepted_by': 'n',
                'approved_by': 'n',
                'approved_at': NUM_N,
                'inbox_id': 'n',
            }
        ),
        'InboundPhoneRequests': obj(
            {
                'phone_requests': items({'$ref': '#/components/schemas/InboundPhoneRequest'}),
                'next': {'type': ['string', 'null']},
            }
        ),
    }
)
