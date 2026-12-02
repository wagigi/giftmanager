"""Discord bot: one channel per recipient (read by their family, never by them), delayed alerts.

The app talks to Discord in two ways, with no separate process:
- out: REST calls with the bot token (alerts, channel listing, pinned warning);
- in: Discord calls /discord/interactions, signed with the application's Ed25519 key.

DATA_DIR/discord.json holds the channel bindings and the alert queue. It is only written here,
under _LOCK, by the request threads and the background worker (one gunicorn worker: see CLAUDE.md).
Any information about a recipient is only ever posted to the channels bound to that recipient.
"""
import json
import os
import re
import tempfile
import threading
import time
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlparse

import requests
from flask import current_app
from flask_babel import _, force_locale, format_date, ngettext
from nacl.signing import VerifyKey

from config import read_env_variable, SUPPORTED_LANGUAGES
from storage import load_users, load_gift_ideas, load_budgets
from budget import budget_enabled, find_idea_expense, to_cents, format_cents
from currency import format_currency

API_BASE = 'https://discord.com/api/v10'
DATE_FORMAT = '%Y-%m-%d %H:%M:%S'
ALERT_DELAY = timedelta(minutes=5)       # lets a purchase cancelled right away go unannounced
MAX_LATENESS = timedelta(hours=24)       # alerts older than this (app down for a day) are dropped
WORKER_INTERVAL = 30                     # seconds between two runs of the alert queue
API_TIMEOUT = 5                          # seconds, per Discord call
MAX_RETRY_AFTER = 5                      # seconds waited at most on a 429 before the single retry
SIGNATURE_MAX_AGE = 300                  # seconds: older signed interactions are refused (replays)
DEFAULT_LANGUAGE = 'fr'
NAME_LIMIT = 100                         # characters of a person's name in a message
GIFT_NAME_LIMIT = 300                    # characters of a gift name in a message (Discord: 2000 per message)
VISITOR_PREFIX = 'visitor:'
DELETED_PREFIX = 'deleted:'
DEFAULT_BIRTHDAY_DAYS = 15               # days between the birthday reminder and the birthday
MAX_BIRTHDAY_DAYS = 60
BIRTHDAY_HOUR = 8                        # birthday alerts are not posted in the night
BIRTHDAY_RETRY = timedelta(hours=1)      # wait after a failed birthday alert

# Channel types: 0 = text channel (threads, voice and forum channels are not offered)
TEXT_CHANNEL = 0
# View channel, send messages, embed links, read message history, pin messages
BOT_PERMISSIONS = (1 << 10) | (1 << 11) | (1 << 14) | (1 << 16) | (1 << 51)

# Channel name prefixes offered for the automatic suggestion, in every supported language
CHANNEL_PREFIXES = {'cadeau', 'cadeaux', 'gift', 'gifts', 'cadeaus', 'kado', 'kados',
                    'present', 'presenter', 'julklapp', 'julklappar'}
# Optional word between the prefix and the name: cadeaux-pour-john, gifts-for-john...
CHANNEL_CONNECTORS = {'pour', 'for', 'voor', 'till'}

_LOCK = threading.RLock()
# Read once at import (single-threaded then): os.umask() can only be read by setting it
_UMASK = os.umask(0)
os.umask(_UMASK)


class DiscordError(Exception):
    def __init__(self, status, message):
        super().__init__(f'{status} {message}' if status else message)
        self.status = status


# --- Settings -------------------------------------------------------------------------------

def discord_enabled():
    return read_env_variable('ENABLE_DISCORD', 'false').lower() == 'true'


def discord_settings():
    return {
        'application_id': read_env_variable('DISCORD_APPLICATION_ID', ''),
        'public_key': read_env_variable('DISCORD_PUBLIC_KEY', ''),
        'bot_token': read_env_variable('DISCORD_BOT_TOKEN', ''),
        'public_url': read_env_variable('APP_PUBLIC_URL', '').rstrip('/'),
    }


def birthday_days():
    """Days before a birthday at which the reminder is posted (0: only the alert on the day itself)."""
    value = read_env_variable('DISCORD_BIRTHDAY_DAYS', str(DEFAULT_BIRTHDAY_DAYS))
    try:
        days = int(value)
    except (TypeError, ValueError):
        return DEFAULT_BIRTHDAY_DAYS
    return days if 0 <= days <= MAX_BIRTHDAY_DAYS else DEFAULT_BIRTHDAY_DAYS


def is_configured(settings=None):
    settings = settings or discord_settings()
    return bool(settings['application_id'] and settings['public_key'] and settings['bot_token'])


def masked_token(token):
    return '…' + token[-4:] if token else ''


def invite_url(application_id):
    return ('https://discord.com/oauth2/authorize?client_id=' + quote(application_id)
            + '&scope=bot+applications.commands&permissions=' + str(BOT_PERMISSIONS))


def is_snowflake(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[0-9]{1,20}', value))


def valid_public_key(value):
    return bool(re.fullmatch(r'[0-9a-fA-F]{64}', value or ''))


def valid_public_url(value):
    parsed = urlparse(value or '')
    return parsed.scheme in ('http', 'https') and bool(parsed.netloc)


def channel_language(language):
    return language if language in SUPPORTED_LANGUAGES else DEFAULT_LANGUAGE


# --- Storage --------------------------------------------------------------------------------

def empty_state():
    return {'channels': {}, 'queue': [], 'birthdays_sent': {}, 'commands': {}}


def load_discord():
    try:
        with open(current_app.config['DISCORD_FILE'], 'r') as file:
            state = json.load(file)
    except FileNotFoundError:
        state = {}
    for key, value in empty_state().items():
        state.setdefault(key, value)
    return state


def save_discord(state):
    """Write a temporary file and swap it in: the worker may read discord.json at the same time."""
    path = str(current_app.config['DISCORD_FILE'])
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix='.discord.')
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(state, file, indent=4)
        # mkstemp creates the file owner-only: keep the mode the data files get from open()
        os.chmod(tmp_path, 0o666 & ~_UMASK)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


@contextmanager
def discord_data():
    """Load-modify-save of discord.json under the lock."""
    with _LOCK:
        state = load_discord()
        yield state
        save_discord(state)


def _now_text(now=None):
    return (now or datetime.now()).strftime(DATE_FORMAT)


def _parse_date(text):
    try:
        return datetime.strptime(text or '', DATE_FORMAT)
    except (TypeError, ValueError):
        return None


# --- Discord REST API -----------------------------------------------------------------------

def _api(method, path, payload=None, token=None, secret=None):
    """Call the Discord API with the bot token, or without any token for a webhook path (`secret`
    is then the webhook token, kept out of the error messages)."""
    headers = {'User-Agent': 'DiscordBot (Giftmanager, 1.0)'}
    if secret is None:
        token = token or discord_settings()['bot_token']
        if not token:
            raise DiscordError(None, 'bot token not set')
        headers['Authorization'] = f'Bot {token}'
    for attempt in range(2):
        try:
            response = requests.request(method, API_BASE + path, json=payload, headers=headers, timeout=API_TIMEOUT)
        except requests.RequestException as e:
            message = str(e)
            # "from None": the original exception holds the URL, with the webhook token, for the logs
            raise DiscordError(None, message.replace(secret, '…') if secret else message) from None
        if response.status_code == 429 and attempt == 0:
            try:
                retry_after = float(response.json().get('retry_after', 1))
            except (ValueError, AttributeError):
                retry_after = 1
            time.sleep(min(max(retry_after, 0), MAX_RETRY_AFTER))
            continue
        if response.status_code >= 400:
            try:
                message = response.json().get('message') or response.text
            except (ValueError, AttributeError):
                message = response.text
            raise DiscordError(response.status_code, str(message)[:200])
        if response.status_code == 204 or not response.content:
            return None
        try:
            return response.json()
        except ValueError:  # an HTML page from a proxy, for instance
            raise DiscordError(response.status_code, 'unexpected answer from Discord') from None
    raise DiscordError(429, 'rate limited')


def list_guilds():
    return [{'id': g['id'], 'name': g.get('name', g['id'])} for g in _api('GET', '/users/@me/guilds') or []]


def list_text_channels(guild_id):
    channels = [c for c in _api('GET', f'/guilds/{guild_id}/channels') or [] if c.get('type') == TEXT_CHANNEL]
    channels.sort(key=lambda c: (c.get('position', 0), c.get('name', '')))
    return [{'id': c['id'], 'name': c.get('name', c['id'])} for c in channels]


def list_all_channels():
    """[{'id', 'name', 'channels': [...], 'error'}] for every server the bot is in. A server whose
    channels cannot be listed (missing permission) gets an error instead of hiding the others."""
    guilds = list_guilds()
    for guild in guilds:
        try:
            guild['channels'] = list_text_channels(guild['id'])
            guild['error'] = None
        except DiscordError as e:
            guild['channels'] = []
            guild['error'] = str(e)
    return guilds


def post_message(channel_id, payload):
    # Never ping anyone: names are shown, nobody is mentioned (and an idea named "@everyone" stays text)
    payload = dict(payload, allowed_mentions={'parse': []})
    return _api('POST', f'/channels/{channel_id}/messages', payload)


def pin_message(channel_id, message_id):
    _api('PUT', f'/channels/{channel_id}/messages/pins/{message_id}')


# --- Webhooks (servers where nobody can invite the bot) --------------------------------------

WEBHOOK_URL = re.compile(r'https://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/api(?:/v[0-9]+)?'
                         r'/webhooks/([0-9]{1,20})/([A-Za-z0-9_-]{20,200})/?')


def parse_webhook_url(url):
    """(id, token) of a Discord webhook URL, or None. Only Discord hosts: the app never calls another address."""
    match = WEBHOOK_URL.fullmatch((url or '').strip())
    return (match.group(1), match.group(2)) if match else None


def fetch_webhook(webhook_id, token):
    """Channel, server and name of a webhook (read with its own token, no bot needed)."""
    data = _api('GET', f'/webhooks/{webhook_id}/{token}', secret=token)
    if not isinstance(data, dict):
        raise DiscordError(None, 'unexpected answer from Discord')
    # Type 1 = incoming webhook (the only kind that can post with its token)
    if data.get('type') != 1 or not is_snowflake(str(data.get('channel_id') or '')):
        raise DiscordError(None, 'not an incoming channel webhook')
    return {'id': webhook_id, 'token': token, 'name': str(data.get('name') or ''),
            'channel_id': str(data['channel_id']), 'guild_id': str(data.get('guild_id') or '')}


def masked_webhook(webhook):
    return '…' + webhook['token'][-4:]


def send_to_channel(channel_id, channel, payload):
    """Post a message in a bound channel, through the bot or through its webhook. Returns the message."""
    payload = dict(payload, allowed_mentions={'parse': []})
    if channel.get('kind') == 'webhook':
        webhook = channel.get('webhook')
        if not isinstance(webhook, dict) or not webhook.get('id') or not webhook.get('token'):
            raise DiscordError(None, 'webhook missing: detach this channel, then bind it again')
        # A webhook can be moved to another channel in Discord, maybe one the recipient reads:
        # check where it posts now, and post nothing unless it is still the bound channel
        moved = DiscordError(None, 'the webhook was moved to another channel: detach this channel, then bind it again')
        if fetch_webhook(webhook['id'], webhook['token'])['channel_id'] != channel_id:
            raise moved
        message = _api('POST', f"/webhooks/{webhook['id']}/{webhook['token']}?wait=true",
                       dict(payload, username='Giftmanager'), secret=webhook['token'])
        message = message if isinstance(message, dict) else {}
        if str(message.get('channel_id') or channel_id) != channel_id:
            # Moved between the check and the post: take the message back at once
            try:
                if not is_snowflake(str(message.get('id') or '')):
                    raise DiscordError(None, 'no message id')
                _api('DELETE', f"/webhooks/{webhook['id']}/{webhook['token']}/messages/{message['id']}",
                     secret=webhook['token'])
            except DiscordError as e:
                current_app.logger.error('Discord: a message posted through the moved webhook %s could not be '
                                         'deleted from channel %s: %s', webhook.get('name'), message.get('channel_id'), e)
            raise moved
        return message
    return post_message(channel_id, payload)


# --- Interactions signature -----------------------------------------------------------------

def verify_signature(public_key, signature, timestamp, body, now=None):
    """True if Discord signed this interaction (Ed25519 over timestamp + raw body) recently."""
    if not (public_key and signature and timestamp) or body is None:
        return False
    try:
        if abs((now if now is not None else time.time()) - int(timestamp)) > SIGNATURE_MAX_AGE:
            return False
        VerifyKey(bytes.fromhex(public_key)).verify(timestamp.encode() + body, bytes.fromhex(signature))
        return True
    except Exception:
        return False


# --- Recipients and channel bindings --------------------------------------------------------

def eligible_recipients(users):
    """Regular accounts only: no guests, shared lists or retired accounts."""
    return [user for user in users
            if not user.get('guest') and not user.get('shared_list') and not user['username'].startswith(DELETED_PREFIX)]


def is_eligible(username, users):
    return any(user['username'] == username for user in eligible_recipients(users))


def channels_for(state, username):
    return [(channel_id, channel) for channel_id, channel in state['channels'].items()
            if channel.get('recipient') == username]


def normalize(text):
    text = unicodedata.normalize('NFKD', text or '')
    return re.sub(r'[^a-z0-9]', '', ''.join(c for c in text if not unicodedata.combining(c)).lower())


def suggest_recipient(channel_name, users):
    """Username a channel name like cadeaux_john / gifts-for-john points to, or None (no match or ambiguous)."""
    words = [w for w in re.split(r'[-_\s]+', channel_name or '') if w]
    if len(words) < 2 or normalize(words[0]) not in CHANNEL_PREFIXES:
        return None
    words = words[1:]
    if len(words) > 1 and normalize(words[0]) in CHANNEL_CONNECTORS:
        words = words[1:]
    target = normalize(''.join(words))
    if not target:
        return None

    candidates = eligible_recipients(users)
    rules = (
        lambda user: normalize(user['username']),
        lambda user: normalize(user.get('full_name')),
        lambda user: normalize((user.get('full_name') or '').split(' ')[0]),
    )
    for key in rules:
        matches = [user['username'] for user in candidates if key(user) == target]
        if len(matches) == 1:
            return matches[0]
        if matches:
            return None  # ambiguous: the admin binds it by hand
    return None


def bind_channel(guild, channel, recipient, language, admin, now=None):
    """Bind a channel to a recipient. False if it is already bound."""
    with discord_data() as state:
        if channel['id'] in state['channels']:
            return False
        state['channels'][channel['id']] = {
            'guild_id': guild['id'], 'guild_name': guild['name'], 'channel_name': channel['name'],
            'recipient': recipient, 'language': channel_language(language),
            'validated_at': _now_text(now), 'validated_by': admin,
        }
    return True


def suggest_webhook_recipient(webhook_name, users):
    """Person a webhook named after its channel points to: cadeaux_john, or just john."""
    return suggest_recipient(webhook_name, users) or suggest_recipient('cadeaux_' + (webhook_name or ''), users)


def bind_webhook(webhook, recipient, language, admin, now=None):
    """Bind a webhook's channel to a recipient. False if the channel is already bound."""
    with discord_data() as state:
        if webhook['channel_id'] in state['channels']:
            return False
        state['channels'][webhook['channel_id']] = {
            'guild_id': webhook['guild_id'], 'guild_name': '', 'channel_name': webhook['name'],
            'recipient': recipient, 'language': channel_language(language),
            'validated_at': _now_text(now), 'validated_by': admin,
            'kind': 'webhook', 'webhook': {'id': webhook['id'], 'token': webhook['token'], 'name': webhook['name']},
        }
    return True


def unbind_channel(channel_id):
    with discord_data() as state:
        removed = state['channels'].pop(channel_id, None)
        state['birthdays_sent'].pop(channel_id, None)
    return removed


def unbind_user(username):
    """Forget the channels and pending alerts of a deleted account. Returns the names of the webhooks
    of the channels detached (to be deleted in Discord). Never raises."""
    webhooks = []
    try:
        with discord_data() as state:
            for channel_id, channel in channels_for(state, username):
                if channel.get('kind') == 'webhook':
                    webhooks.append(channel.get('channel_name') or channel_id)
                state['channels'].pop(channel_id, None)
                state['birthdays_sent'].pop(channel_id, None)
            state['queue'] = [item for item in state['queue'] if item.get('recipient') != username]
    except Exception:
        current_app.logger.exception('Discord: could not unbind the channels of %s', username)
    return webhooks



def forget_birthday_alerts(username):
    """The birthday of `username` changed: the alerts already posted were for the former date, so the
    new one gets its own reminder and day alert. Never raises."""
    try:
        with discord_data() as state:
            for sent in state['birthdays_sent'].values():
                sent.pop(username, None)
            # A date already posted by this process may come back (changed, then changed back)
            # (a copy: the worker may be adding to the set meanwhile)
            _birthdays_posted.difference_update([key for key in list(_birthdays_posted) if key[1] == username])
    except Exception:
        current_app.logger.exception('Discord: could not reset the birthday alerts of %s', username)


def set_channel_language(channel_id, language):
    with discord_data() as state:
        if channel_id not in state['channels']:
            return False
        state['channels'][channel_id]['language'] = channel_language(language)
    return True


def record_channel_error(channel_id, error, now=None):
    with discord_data() as state:
        channel = state['channels'].get(channel_id)
        if channel is not None:
            if error:
                channel['last_error'] = {'date': _now_text(now), 'message': str(error)[:300]}
            else:
                channel.pop('last_error', None)


# --- Messages -------------------------------------------------------------------------------

# Inline markdown only: names and gift names are never at the start of a line (no heading, list, quote)
_MARKDOWN = re.compile(r'([\\*_~`|\[\]])')


def md(text):
    """User text shown as is in Discord markdown (on one line: no heading, quote or list)."""
    return _MARKDOWN.sub(r'\\\1', ' '.join(str(text or '').split()))


def _truncate(text, limit):
    text = str(text or '')
    return text if len(text) <= limit else text[:limit - 1] + '…'


def web_url(value):
    """A http(s) URL Discord accepts, or None (Discord refuses the whole message on an invalid URL)."""
    value = (value or '').strip()
    if not value:
        return None
    if not re.match(r'^https?://', value, re.IGNORECASE):
        if re.match(r'^[a-z][a-z0-9+.-]*:(?![0-9])', value, re.IGNORECASE):
            return None  # another scheme (javascript:, mailto:...); "host:8080/..." is a port
        value = 'https://' + value  # "shop.example.com/drone", as typed in the idea form
    try:
        parsed = urlparse(value)
        parsed.port  # raises ValueError on an invalid port
    except ValueError:
        return None
    if (not parsed.hostname or not re.fullmatch(r'[a-z0-9.-]+', parsed.hostname)
            or re.search(r'\s', value) or len(value) > 2000):
        return None
    return value


def list_url(username):
    base = discord_settings()['public_url']
    return f'{base}/user_gift_ideas/{quote(username, safe="")}' if base else None


def display_name(username, users):
    """Name shown in Discord: full name, or the visitor name for purchases made through a share link."""
    username = username or ''
    if username.startswith(VISITOR_PREFIX):
        return _('%(name)s (via the share link)', name=username[len(VISITOR_PREFIX):])
    user = next((user for user in users if user['username'] == username), None)
    return (user.get('full_name') if user else None) or username


def _price_paid(idea, budgets):
    if not budgets:
        return None
    _recipient, expense = find_idea_expense(budgets, idea['gift_idea_id'])
    if not expense or expense.get('amount') is None:
        return None
    return format_currency(format_cents(to_cents(expense['amount'])))


def build_alert(item, idea, users, budgets):
    """Message for one queued event, in the current (forced) locale."""
    # Raw text cut before escaping, so the 2000-character limit never splits markdown
    recipient = md(_truncate(display_name(item['recipient'], users), NAME_LIMIT))
    actor = md(_truncate(display_name(item.get('actor'), users), NAME_LIMIT))
    gift = md(_truncate(idea.get('gift_name'), GIFT_NAME_LIMIT))

    if item['event'] == 'added':
        if item.get('actor') == item['recipient']:
            headline = _('**%(name)s** added a gift to their list', name=recipient)
        else:
            headline = _('**%(adder)s** added an idea for **%(name)s**', adder=actor, name=recipient)
    elif item['event'] == 'bought':
        price = _price_paid(idea, budgets)
        if price:
            headline = _('**%(buyer)s** bought *%(gift)s* for **%(name)s** (%(price)s)',
                         buyer=actor, gift=gift, name=recipient, price=md(price))
        else:
            headline = _('**%(buyer)s** bought *%(gift)s* for **%(name)s**', buyer=actor, gift=gift, name=recipient)
    else:
        headline = _('**%(buyer)s** cancelled the purchase of *%(gift)s* for **%(name)s**',
                     buyer=actor, gift=gift, name=recipient)

    embed = {'title': _truncate(idea.get('gift_name') or '—', 256)}
    link = web_url(idea.get('link'))
    if link:
        embed['url'] = link
    if item['event'] == 'added':
        if str(idea.get('value') or '').strip():
            embed['fields'] = [{'name': _('Price'), 'value': _truncate(md(format_currency(idea['value'])), 1024),
                                'inline': True}]
        # Absolute image URLs only (a relative path would point to a host named "static")
        image = web_url(idea.get('image_path')) if re.match(r'^https?://', idea.get('image_path') or '', re.IGNORECASE) else None
        if image:
            embed['thumbnail'] = {'url': image}
    url = list_url(item['recipient'])
    if url:
        embed['description'] = f"[{_('See the list')}]({url})"
    return {'content': headline, 'embeds': [embed]}


def warning_text(recipient_name):
    return _('**This channel will receive the purchases and the ideas added for %(name)s.** '
             'Make sure %(name)s cannot read it, with none of their Discord accounts and through no role. '
             'Private threads of this channel are not supported. Giftmanager does not check who reads '
             'this channel: this is the responsibility of the Discord server administrators.',
             name=md(_truncate(recipient_name, NAME_LIMIT)))


def post_warning(channel_id, recipient, users):
    """Post the warning in a newly bound channel, and pin it (not through a webhook, which cannot pin).
    Returns an error text, or None."""
    channel = load_discord()['channels'].get(channel_id, {})
    with force_locale(channel_language(channel.get('language'))):
        content = warning_text(display_name(recipient, users))
    try:
        message = send_to_channel(channel_id, channel, {'content': content})
    except DiscordError as e:
        record_channel_error(channel_id, e)
        return str(e)
    if channel.get('kind') == 'webhook':
        return None
    try:
        pin_message(channel_id, message['id'])
    except DiscordError as e:
        record_channel_error(channel_id, e)
        return str(e)
    with discord_data() as state:
        if channel_id in state['channels']:
            state['channels'][channel_id]['pinned_message_id'] = message['id']
    return None


def send_test(channel_id, users):
    """Post a test message. Returns an error text, or None."""
    channel = load_discord()['channels'].get(channel_id)
    if not channel:
        return _('This channel is not bound.')
    with force_locale(channel_language(channel.get('language'))):
        content = _('Test message from Giftmanager: the alerts for **%(name)s** will be posted here.',
                    name=md(_truncate(display_name(channel['recipient'], users), NAME_LIMIT)))
    try:
        send_to_channel(channel_id, channel, {'content': content})
    except DiscordError as e:
        record_channel_error(channel_id, e)
        return str(e)
    record_channel_error(channel_id, None)
    return None


# --- Alert queue ----------------------------------------------------------------------------

_OPPOSITE = {'bought': 'cancelled', 'cancelled': 'bought'}


def enqueue(event, idea, actor, now=None):
    """Queue an alert about `idea` (sent ALERT_DELAY later). Local write only; never raises.

    A purchase cancelled (or a cancellation undone) by the same person while the first alert is
    still waiting removes both: nothing is posted."""
    try:
        if not discord_enabled():
            return
        recipient = idea['user_id']
        now = now or datetime.now()
        with _LOCK:
            state = load_discord()
            if not channels_for(state, recipient):
                return
            opposite = _OPPOSITE.get(event)
            pending = next((item for item in state['queue']
                            if opposite and item['event'] == opposite and item['idea_id'] == idea['gift_idea_id']
                            and item.get('actor') == actor), None)
            if pending:
                state['queue'].remove(pending)
            else:
                state['queue'].append({
                    'id': max((item['id'] for item in state['queue']), default=0) + 1,
                    'event': event, 'idea_id': idea['gift_idea_id'], 'recipient': recipient, 'actor': actor,
                    # Idea ids are reused after a deletion: the date tells a new idea from the queued one
                    'idea_date_added': idea.get('date_added'),
                    'created_at': _now_text(now), 'send_at': _now_text(now + ALERT_DELAY),
                })
            save_discord(state)
    except Exception:
        current_app.logger.exception('Discord: could not queue the %s alert', event)


def _still_relevant(item, idea, users):
    """The queued event still describes the idea: otherwise nothing is posted."""
    if not idea or idea.get('user_id') != item['recipient'] or not is_eligible(item['recipient'], users):
        return False
    if 'idea_date_added' in item and idea.get('date_added') != item['idea_date_added']:
        return False  # the queued idea was deleted and its id reused
    if item['event'] == 'bought':
        return idea.get('bought_by') == item.get('actor')
    if item['event'] == 'cancelled':
        return idea.get('bought_by') != item.get('actor')
    return item['event'] == 'added'


def process_queue(now=None):
    """Send the alerts that are due. Returns the number of messages posted."""
    if not discord_enabled():
        return 0
    now = now or datetime.now()
    if not any((_parse_date(item.get('send_at')) or now) <= now for item in load_discord()['queue']):
        return 0
    # Read before the alerts leave the queue: a read error (a file being rewritten) keeps them for the next run
    ideas = {idea['gift_idea_id']: idea for idea in load_gift_ideas()}
    users = load_users()
    budgets = load_budgets() if budget_enabled() else None
    with _LOCK:
        state = load_discord()
        due = [item for item in state['queue'] if (_parse_date(item.get('send_at')) or now) <= now]
        if not due:
            return 0
        due_ids = {item['id'] for item in due}
        state['queue'] = [item for item in state['queue'] if item['id'] not in due_ids]
        save_discord(state)

    # Network calls outside the lock (the requests keep queueing meanwhile)
    errors = {}
    posted = 0
    for item in due:
        try:
            created = _parse_date(item.get('created_at')) or now
            if now - created > MAX_LATENESS:
                continue
            idea = ideas.get(item.get('idea_id'))
            if not _still_relevant(item, idea, users):
                continue
            # Bindings read again for each alert: a channel detached meanwhile gets nothing
            for channel_id, channel in channels_for(load_discord(), item['recipient']):
                with force_locale(channel_language(channel.get('language'))):
                    payload = build_alert(item, idea, users, budgets)
                try:
                    send_to_channel(channel_id, channel, payload)
                    posted += 1
                    errors[channel_id] = None  # the last attempt decides
                except DiscordError as e:
                    current_app.logger.warning('Discord: alert %s to channel %s failed: %s', item['event'], channel_id, e)
                    errors[channel_id] = e
        except Exception:
            # One odd alert (unexpected data) never stops the others
            current_app.logger.exception('Discord: alert %s dropped', item.get('event'))
    for channel_id, error in errors.items():
        record_channel_error(channel_id, error, now)
    return posted


# --- Birthdays ------------------------------------------------------------------------------

def _parse_birthday(text):
    try:
        return datetime.strptime((text or '').strip(), '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return None


def _birthday_in(year, birthday):
    """The birthday in `year` (29 February on 28 February in common years)."""
    try:
        return birthday.replace(year=year)
    except ValueError:
        return date(year, 2, 28)


def next_birthday(birthday, today):
    """Next occurrence of the birthday, today included."""
    occurrence = _birthday_in(today.year, birthday)
    return occurrence if occurrence >= today else _birthday_in(today.year + 1, birthday)


def build_birthday_alert(username, users, occurrence, days_left):
    """Birthday message, in the current (forced) locale."""
    name = md(_truncate(display_name(username, users), NAME_LIMIT))
    if days_left == 0:
        content = _('🎉 Today is **%(name)s**\'s birthday!', name=name)
    else:
        content = ngettext('🎂 **%(name)s**\'s birthday is in %(num)d day (%(date)s)',
                           '🎂 **%(name)s**\'s birthday is in %(num)d days (%(date)s)',
                           days_left, name=name, date=md(format_date(occurrence, 'd MMMM')))
    payload = {'content': content}
    url = list_url(username)
    if url:
        payload['embeds'] = [{'description': f"[{_('See the list')}]({url})"}]
    return payload


# (channel_id, username, kind, occurrence date) posted by this process: keyed on the date, not the
# year, so a birthday corrected since (forget_birthday_alerts) is not taken for one already posted
_birthdays_posted = set()


def _record_birthday(channel_id, username, kind, occurrence, error, now):
    with discord_data() as state:
        if state['channels'].get(channel_id, {}).get('recipient') != username:
            return
        # Birthday changed while the alert was being posted: that alert was for the former date,
        # recording it would hold back the new one
        user = next((u for u in load_users() if u['username'] == username), None)
        birthday = _parse_birthday(user.get('birthday')) if user else None
        if not birthday or _birthday_in(occurrence.year, birthday) != occurrence:
            return
        year = occurrence.year
        sent = state['birthdays_sent'].setdefault(channel_id, {})
        if not isinstance(sent.get(username), dict):
            sent[username] = {}
        if error is None:
            sent[username][kind] = year
            sent[username].pop('retry_at', None)
        else:
            sent[username]['retry_at'] = _now_text(now + BIRTHDAY_RETRY)


def check_birthdays(now=None):
    """Post the birthday alerts that are due, from BIRTHDAY_HOUR (run by the worker with the queue):
    a reminder from `birthday_days()` days before (later if the app was down that day, or a channel
    bound since, with the number of days left) and an alert on the day itself. Each one is posted
    once per channel and per birthday (`birthdays_sent`: {channel_id: {username: {"before"|"day":
    year}}}); a failed post is tried again BIRTHDAY_RETRY later (`retry_at`) while still due.
    Returns the number of messages posted."""
    if not discord_enabled():
        return 0
    now = now or datetime.now()
    today = now.date()
    state = load_discord()
    if now.hour < BIRTHDAY_HOUR or not state['channels']:
        return 0
    users = load_users()
    days = birthday_days()
    due = []
    for user in eligible_recipients(users):
        birthday = _parse_birthday(user.get('birthday'))
        channels = channels_for(state, user['username'])
        if not birthday or not channels:
            continue
        occurrence = next_birthday(birthday, today)
        days_left = (occurrence - today).days
        kind = 'day' if days_left == 0 else 'before' if days_left <= days else None
        if not kind:
            continue
        for channel_id, _channel in channels:
            sent = state['birthdays_sent'].get(channel_id, {}).get(user['username'])
            sent = sent if isinstance(sent, dict) else {}
            if sent.get(kind) == occurrence.year:
                continue
            if (_parse_date(sent.get('retry_at')) or now) > now:
                continue
            due.append((channel_id, user['username'], kind, occurrence, days_left))
    if not due:
        return 0

    # Network calls outside the lock; each result is saved right after its post
    posted = 0
    for channel_id, username, kind, occurrence, days_left in due:
        key = (channel_id, username, kind, occurrence)
        if key in _birthdays_posted:
            continue  # posted, but discord.json could not be written: never post it again
        error = None
        try:
            # Binding read again: a channel detached (or bound to someone else) meanwhile gets nothing
            channel = load_discord()['channels'].get(channel_id)
            if not channel or channel.get('recipient') != username:
                continue
            with force_locale(channel_language(channel.get('language'))):
                payload = build_birthday_alert(username, users, occurrence, days_left)
            send_to_channel(channel_id, channel, payload)
            _birthdays_posted.add(key)
            posted += 1
        except DiscordError as e:
            current_app.logger.warning('Discord: birthday alert to channel %s failed: %s', channel_id, e)
            error = e
        except Exception:
            # Unexpected error: its text is not shown on the page (it could hold a webhook URL)
            current_app.logger.error('Discord: birthday alert to channel %s failed', channel_id)
            error = DiscordError(None, 'unexpected error')
        try:
            _record_birthday(channel_id, username, kind, occurrence, error, now)
            record_channel_error(channel_id, error, now)
        except Exception:
            current_app.logger.exception('Discord: could not record the birthday alert to channel %s', channel_id)
    return posted


# --- Background worker ----------------------------------------------------------------------

_worker = None
_worker_lock = threading.Lock()


def ensure_worker(app):
    """Start the worker thread once per process, from the first request it serves.

    Started on a request rather than at import, so that only a process that serves the app runs
    it: not the parent of the Flask reloader, nor a script or tool importing app. Never in the
    tests (GIFTMANAGER_DISABLE_WORKER)."""
    global _worker
    if _worker is not None or os.environ.get('GIFTMANAGER_DISABLE_WORKER'):
        return
    with _worker_lock:
        if _worker is None:
            _worker = start_worker(app)


def start_worker(app):
    def run():
        while True:
            time.sleep(WORKER_INTERVAL)
            try:
                with app.app_context():
                    process_queue()
            except Exception:
                app.logger.exception('Discord worker')
            try:
                with app.app_context():
                    check_birthdays()
            except Exception:
                app.logger.exception('Discord worker (birthdays)')

    thread = threading.Thread(target=run, name='discord-worker', daemon=True)
    thread.start()
    return thread
