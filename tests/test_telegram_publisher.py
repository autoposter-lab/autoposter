import json
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import parse_qsl

import pytest
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import LinkPreviewOptions
from aiohttp import ServerDisconnectedError

from src.application.publication_models import (
    ChannelDestination,
    DeliveryAttempt,
    DeliveryKind,
    DeliveryReceipt,
    DestinationError,
)

CHANNEL_ID = -1001234567890
TOKEN = '42:test-token'
DRAFT_TEXT = '<b>Черновик</b>\nhttps://example.test/пост'
ATTEMPT = DeliveryAttempt(
    id=1, editor_id=2, draft_number=3, version_id=4, text=DRAFT_TEXT, channel_id=CHANNEL_ID,
)


class HttpResponse:
    def __init__(self, status, content, location=None):
        self.status = status
        self.content = content
        self.location = location

    async def __aenter__(self):
        if isinstance(self.content, Exception):
            raise self.content
        return self

    async def __aexit__(self, *exc_info):
        pass

    async def text(self):
        return self.content if isinstance(self.content, str) else json.dumps(self.content)


class HttpTransport:
    def __init__(self):
        self.responses = []
        self.requests = []

    async def create_session(self):
        return self

    def post(self, url, *, data, timeout, allow_redirects=True):
        self.requests.append((url.rsplit('/', 1)[-1], dict(parse_qsl(data().decode())), timeout.total))
        response = HttpResponse(*self.responses.pop(0))
        if allow_redirects and response.status in (307, 308) and response.location:
            return self.post(response.location, data=data, timeout=timeout)
        return response

    def result(self, result):
        self.responses.append((200, {'ok': True, 'result': result}))

    def reject(self, status, *, retry_after=None):
        body = {'ok': False, 'error_code': status, 'description': f'{TOKEN} {DRAFT_TEXT}'}
        if retry_after is not None:
            body['parameters'] = {'retry_after': retry_after}
        self.responses.append((status, body))


@pytest.fixture
def telegram(monkeypatch):
    return make_telegram(monkeypatch, CHANNEL_ID)


@pytest.fixture
def dynamic_telegram(monkeypatch):
    return make_telegram(monkeypatch, None)


def make_telegram(monkeypatch, channel_id):
    from src.integrations.telegram.publication import PublicationSession, TelegramPublisher

    transport = HttpTransport()
    session = PublicationSession(channel_id=channel_id)
    monkeypatch.setattr(session, 'create_session', transport.create_session)
    bot = Bot(
        TOKEN,
        session=session,
        default=DefaultBotProperties(
            parse_mode='HTML',
            link_preview=LinkPreviewOptions(is_disabled=False),
            link_preview_is_disabled=False,
        ),
    )
    return bot, TelegramPublisher(bot, channel_id, timeout=1.5), transport


def channel_data(**fields):
    return {
        'id': CHANNEL_ID,
        'type': 'channel',
        'title': 'Тестовый канал',
        'accent_color_id': 0,
        'max_reaction_count': 11,
        'accepted_gift_types': {
            'unlimited_gifts': False,
            'limited_gifts': False,
            'unique_gifts': False,
            'premium_subscription': False,
            'gifts_from_channels': False,
        },
        **fields,
    }


def admin_data(**fields):
    return {
        'status': 'administrator',
        'user': {'id': 42, 'is_bot': True, 'first_name': 'Тестовый бот'},
        'can_be_edited': False,
        'is_anonymous': False,
        'can_manage_chat': True,
        'can_delete_messages': False,
        'can_manage_video_chats': False,
        'can_restrict_members': False,
        'can_promote_members': False,
        'can_change_info': False,
        'can_invite_users': False,
        'can_post_stories': False,
        'can_edit_stories': False,
        'can_delete_stories': False,
        'can_send_welcome_messages': False,
        'can_post_messages': True,
        **fields,
    }


def owner_data(editor_id=ATTEMPT.editor_id, **fields):
    return {
        'status': 'creator',
        'user': {'id': editor_id, 'is_bot': False, 'first_name': 'Владелец'},
        'is_anonymous': False,
        **fields,
    }


def verified_channel(transport, channel_id, editor_id):
    transport.result(channel_data(id=channel_id))
    transport.result(admin_data())
    transport.result(owner_data(editor_id))


async def test_dynamic_probe_verifies_owner_and_bot_rights(dynamic_telegram):
    _, publisher, transport = dynamic_telegram
    channel_id = CHANNEL_ID - 1
    verified_channel(transport, channel_id, ATTEMPT.editor_id)

    assert await publisher.verify_destination(channel_id, editor_id=ATTEMPT.editor_id) == ChannelDestination(
        channel_id, 'Тестовый канал',
    )
    assert transport.requests == [
        ('getChat', {'chat_id': str(channel_id)}, 1.5),
        ('getChatMember', {'chat_id': str(channel_id), 'user_id': '42'}, 1.5),
        ('getChatMember', {'chat_id': str(channel_id), 'user_id': str(ATTEMPT.editor_id)}, 1.5),
    ]


@pytest.mark.parametrize(
    'member',
    [
        owner_data(3),
        owner_data(user={'id': ATTEMPT.editor_id, 'is_bot': True, 'first_name': 'Бот'}),
        admin_data(user={'id': ATTEMPT.editor_id, 'is_bot': False, 'first_name': 'Редактор'}),
    ],
)
async def test_dynamic_delivery_rejects_non_owner_before_sending(dynamic_telegram, member):
    _, publisher, transport = dynamic_telegram
    transport.result(channel_data())
    transport.result(admin_data())
    transport.result(member)

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == DeliveryKind.REJECTED
    assert outcome.receipt is None
    assert [name for name, _, _ in transport.requests] == ['getChat', 'getChatMember', 'getChatMember']


async def test_dynamic_delivery_stops_if_bot_loses_posting_rights(dynamic_telegram):
    _, publisher, transport = dynamic_telegram
    transport.result(channel_data())
    transport.result(admin_data(can_post_messages=False))

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == DeliveryKind.REJECTED
    assert [name for name, _, _ in transport.requests] == ['getChat', 'getChatMember']


@pytest.mark.parametrize('channel_id', [0, 123, True, '123', None])
async def test_dynamic_delivery_rejects_invalid_channel_id_without_network_requests(dynamic_telegram, channel_id):
    _, publisher, transport = dynamic_telegram

    outcome = await publisher.deliver(replace(ATTEMPT, channel_id=channel_id))

    assert outcome.kind == DeliveryKind.REJECTED
    assert transport.requests == []


async def test_dynamic_delivery_uses_each_attempt_channel_and_checks_its_owner(dynamic_telegram):
    _, publisher, transport = dynamic_telegram
    destinations = [(CHANNEL_ID, ATTEMPT.editor_id), (CHANNEL_ID - 1, ATTEMPT.editor_id + 1)]
    for channel_id, editor_id in destinations:
        verified_channel(transport, channel_id, editor_id)
        transport.result({
            'message_id': 19,
            'date': 1_700_000_000,
            'chat': {'id': channel_id, 'type': 'channel'},
            'text': DRAFT_TEXT,
        })

        outcome = await publisher.deliver(replace(ATTEMPT, channel_id=channel_id, editor_id=editor_id))

        assert outcome.kind == DeliveryKind.SENT
        assert outcome.receipt.channel_id == channel_id

    assert [(payload['chat_id'], payload['user_id']) for name, payload, _ in transport.requests
            if name == 'getChatMember'] == [
        (str(CHANNEL_ID), '42'),
        (str(CHANNEL_ID), str(ATTEMPT.editor_id)),
        (str(CHANNEL_ID - 1), '42'),
        (str(CHANNEL_ID - 1), str(ATTEMPT.editor_id + 1)),
    ]
    assert [payload['chat_id'] for name, payload, _ in transport.requests if name == 'sendMessage'] == [
        str(CHANNEL_ID), str(CHANNEL_ID - 1),
    ]


@pytest.mark.parametrize('channel_id', [CHANNEL_ID, CHANNEL_ID - 1])
async def test_dynamic_delivery_does_not_follow_redirects_for_any_channel(dynamic_telegram, channel_id):
    _, publisher, transport = dynamic_telegram
    verified_channel(transport, channel_id, ATTEMPT.editor_id)
    transport.responses.append((307, {'ok': False}, 'https://redirect.example.test/sendMessage'))

    outcome = await publisher.deliver(replace(ATTEMPT, channel_id=channel_id))

    assert outcome.kind == DeliveryKind.UNKNOWN
    assert [name for name, _, _ in transport.requests] == ['getChat', 'getChatMember', 'getChatMember', 'sendMessage']


async def test_probe_verifies_configured_channel_and_bots_posting_rights(telegram):
    _, publisher, transport = telegram
    transport.result(channel_data())
    transport.result(admin_data())

    assert await publisher.verify_destination() == ChannelDestination(CHANNEL_ID, 'Тестовый канал')
    assert transport.requests == [
        ('getChat', {'chat_id': str(CHANNEL_ID)}, 1.5),
        ('getChatMember', {'chat_id': str(CHANNEL_ID), 'user_id': '42'}, 1.5),
    ]


@pytest.mark.parametrize('fields', [{'id': CHANNEL_ID - 1}, {'type': 'supergroup'}])
async def test_probe_rejects_mismatched_destination_before_checking_membership(telegram, fields):
    _, publisher, transport = telegram
    transport.result(channel_data(**fields))

    with pytest.raises(DestinationError):
        await publisher.verify_destination()

    assert [name for name, _, _ in transport.requests] == ['getChat']


@pytest.mark.parametrize(
    'member',
    [
        admin_data(can_post_messages=False),
        admin_data(user={'id': 43, 'is_bot': True, 'first_name': 'Другой бот'}),
        {'status': 'member', 'user': {'id': 42, 'is_bot': True, 'first_name': 'Тестовый бот'}},
    ],
)
async def test_probe_requires_admin_rights_to_post_for_this_bot(telegram, member):
    _, publisher, transport = telegram
    transport.result(channel_data())
    transport.result(member)

    with pytest.raises(DestinationError):
        await publisher.verify_destination()

    assert [name for name, _, _ in transport.requests] == ['getChat', 'getChatMember']


async def test_probe_hides_telegram_error_details(telegram):
    _, publisher, transport = telegram
    transport.reject(403)

    with pytest.raises(DestinationError) as error:
        await publisher.verify_destination()

    assert TOKEN not in str(error.value)
    assert DRAFT_TEXT not in str(error.value)
    assert error.value.__suppress_context__
    assert [name for name, _, _ in transport.requests] == ['getChat']


async def test_delivery_sends_exact_plain_text_once_and_returns_telegram_receipt(telegram):
    _, publisher, transport = telegram
    transport.result({
        'message_id': 19,
        'date': 1_700_000_000,
        'chat': {'id': CHANNEL_ID, 'type': 'channel'},
        'text': DRAFT_TEXT,
    })

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == DeliveryKind.SENT
    assert outcome.receipt == DeliveryReceipt(
        CHANNEL_ID, 19, datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC),
    )
    [(method, payload, timeout)] = transport.requests
    assert method == 'sendMessage'
    assert timeout == 1.5
    assert payload['chat_id'] == str(CHANNEL_ID)
    assert payload['text'] == DRAFT_TEXT
    assert 'parse_mode' not in payload
    assert 'disable_web_page_preview' not in payload
    assert json.loads(payload['link_preview_options']) == {'is_disabled': True}


async def test_delivery_rejects_wrong_channel_without_dispatch(telegram):
    _, publisher, transport = telegram

    outcome = await publisher.deliver(replace(ATTEMPT, channel_id=CHANNEL_ID - 1))

    assert outcome.kind == DeliveryKind.REJECTED
    assert transport.requests == []


@pytest.mark.parametrize('status', [307, 308])
async def test_delivery_does_not_repeat_post_after_redirect(telegram, status):
    _, publisher, transport = telegram
    transport.responses.append((status, {'ok': False}, 'https://redirect.example.test/sendMessage'))
    transport.result({
        'message_id': 19,
        'date': 1_700_000_000,
        'chat': {'id': CHANNEL_ID, 'type': 'channel'},
        'text': DRAFT_TEXT,
    })

    outcome = await publisher.deliver(ATTEMPT)

    assert [name for name, _, _ in transport.requests] == ['sendMessage']
    assert outcome.kind == DeliveryKind.UNKNOWN
    assert outcome.receipt is None


@pytest.mark.parametrize(
    ('status', 'delay', 'kind', 'expected_delay'),
    [
        (429, 17, DeliveryKind.RATE_LIMITED, 17),
        (429, None, DeliveryKind.UNKNOWN, None),
        (429, -1, DeliveryKind.UNKNOWN, None),
        (400, None, DeliveryKind.REJECTED, None),
        (401, None, DeliveryKind.REJECTED, None),
        (403, None, DeliveryKind.REJECTED, None),
        (404, None, DeliveryKind.REJECTED, None),
        (413, None, DeliveryKind.REJECTED, None),
        (500, None, DeliveryKind.UNKNOWN, None),
        (503, 17, DeliveryKind.UNKNOWN, None),
        (400, 17, DeliveryKind.UNKNOWN, None),
    ],
)
async def test_delivery_classifies_telegram_errors_without_retry_or_sensitive_details(
    telegram, status, delay, kind, expected_delay,
):
    _, publisher, transport = telegram
    transport.reject(status, retry_after=delay)

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == kind
    assert outcome.retry_after == expected_delay
    assert outcome.receipt is None
    assert TOKEN not in repr(outcome)
    assert DRAFT_TEXT not in repr(outcome)
    assert [name for name, _, _ in transport.requests] == ['sendMessage']


@pytest.mark.parametrize(
    ('status', 'body'),
    [
        (400, {'ok': True, 'error_code': 400}),
        (403, {'ok': False, 'error_code': 400}),
        (429, {'ok': False, 'parameters': {'retry_after': 17}}),
        (429, {'ok': False, 'error_code': 503, 'parameters': {'retry_after': 17}}),
    ],
)
async def test_delivery_treats_incomplete_or_conflicting_error_response_as_unknown(telegram, status, body):
    _, publisher, transport = telegram
    transport.responses.append((status, {'description': f'{TOKEN} {DRAFT_TEXT}', **body}))

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == DeliveryKind.UNKNOWN
    assert outcome.retry_after is None
    assert outcome.receipt is None
    assert DRAFT_TEXT not in repr(outcome)
    assert [name for name, _, _ in transport.requests] == ['sendMessage']


@pytest.mark.parametrize(
    'content',
    [
        TimeoutError(f'{TOKEN} {DRAFT_TEXT}'),
        ServerDisconnectedError(f'{TOKEN} {DRAFT_TEXT}'),
        f'Invalid JSON {TOKEN} {DRAFT_TEXT}',
    ],
)
async def test_delivery_treats_transport_and_decode_failures_as_unknown(telegram, content):
    _, publisher, transport = telegram
    transport.responses.append((200, content))

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == DeliveryKind.UNKNOWN
    assert outcome.receipt is None
    assert TOKEN not in repr(outcome)
    assert DRAFT_TEXT not in repr(outcome)
    assert [name for name, _, _ in transport.requests] == ['sendMessage']


@pytest.mark.parametrize('error_type', [TimeoutError, ServerDisconnectedError])
async def test_publication_session_suppresses_transport_exception_details(telegram, error_type):
    bot, _, transport = telegram
    transport.responses.append((200, error_type(f'https://api.telegram.org/bot{TOKEN} {DRAFT_TEXT}')))

    with pytest.raises(TelegramNetworkError) as error:
        await bot.send_message(CHANNEL_ID, DRAFT_TEXT)

    assert TOKEN not in str(error.value)
    assert DRAFT_TEXT not in str(error.value)
    assert error.value.__suppress_context__


@pytest.mark.parametrize(
    'result',
    [
        None,
        {'message_id': 19, 'date': 1_700_000_000, 'chat': {'id': CHANNEL_ID - 1, 'type': 'channel'}},
        {'message_id': 19, 'date': 1_700_000_000, 'chat': {'id': CHANNEL_ID, 'type': 'supergroup'}},
        {'message_id': 0, 'date': 1_700_000_000, 'chat': {'id': CHANNEL_ID, 'type': 'channel'}},
        {'message_id': 19, 'date': 0, 'chat': {'id': CHANNEL_ID, 'type': 'channel'}},
        {'message_id': 19, 'date': '2023-11-14T22:13:20', 'chat': {'id': CHANNEL_ID, 'type': 'channel'}},
        {'message_id': 19, 'chat': {'id': CHANNEL_ID, 'type': 'channel'}},
        {
            'message_id': 19,
            'date': 1_700_000_000,
            'chat': {'id': CHANNEL_ID, 'type': 'channel'},
            'text': 'Другой пост',
        },
    ],
)
async def test_delivery_requires_a_valid_receipt_from_the_configured_channel(telegram, result):
    _, publisher, transport = telegram
    transport.result({'text': DRAFT_TEXT, **result} if result is not None else None)

    outcome = await publisher.deliver(ATTEMPT)

    assert outcome.kind == DeliveryKind.UNKNOWN
    assert outcome.receipt is None
    assert [name for name, _, _ in transport.requests] == ['sendMessage']
