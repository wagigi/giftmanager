"""Discord bot: admin setup, channel bindings, delayed alerts and the signed interactions endpoint.

The Discord API is faked (FakeDiscord replaces `requests` in discord_bot): no network access."""
import json
import re
import time
from datetime import datetime, timedelta

import pytest
import requests
from nacl.signing import SigningKey

from smoke_helpers import SHARE_TOKEN, flashes, is_redirect_to, login

API = "https://discord.com/api/v10"
GUILD = {"id": "100", "name": "Famille Smith"}
ALICE_CHANNEL = "201"   # cadeaux_alice
BOB_CHANNEL = "202"     # gifts-for-bob
OTHER_CHANNEL = "203"   # general
SECOND_ALICE_CHANNEL = "301"


class FakeResponse:
    def __init__(self, status_code, data=None):
        self.status_code = status_code
        self._data = data
        self.content = b"" if data is None else json.dumps(data).encode()
        self.text = self.content.decode()

    def json(self):
        if self._data is None:
            raise ValueError("no body")
        return self._data


class FakeDiscord:
    """Just enough of the Discord REST API. `fail` maps a path to an HTTP error status."""
    RequestException = requests.RequestException

    def __init__(self):
        self.calls = []
        self.fail = {}
        self.webhooks = {}  # (id, token) -> {"channel_id", "guild_id", "name"}
        self.guilds = [GUILD, {"id": "300", "name": "Famille maternelle"}]
        self.channels = {
            "100": [
                {"id": ALICE_CHANNEL, "name": "cadeaux_alice", "type": 0, "position": 1},
                {"id": BOB_CHANNEL, "name": "gifts-for-bob", "type": 0, "position": 2},
                {"id": OTHER_CHANNEL, "name": "general", "type": 0, "position": 0},
                {"id": "204", "name": "Vocal", "type": 2, "position": 3},
            ],
            "300": [{"id": SECOND_ALICE_CHANNEL, "name": "kado-alice", "type": 0, "position": 0}],
        }

    def request(self, method, url, json=None, headers=None, timeout=None):
        assert url.startswith(API)
        path = url[len(API):]
        self.calls.append((method, path, json))
        webhook = re.fullmatch(r"/webhooks/(\d+)/([\w-]+)(\?wait=true|/messages/\d+)?", path)
        if webhook:
            assert "Authorization" not in headers  # a webhook call never carries the bot token
            key = webhook.group(1, 2)
            failing = path.split("?")[0] in self.fail and method in getattr(self, "fail_methods", {"GET", "POST"})
            if failing or key not in self.webhooks:
                return FakeResponse(self.fail.get(path.split("?")[0], 404), {"message": "Unknown Webhook"})
            if method == "GET":
                answer = dict({"type": 1}, **self.webhooks[key], id=key[0])
                if getattr(self, "move_after_get", None):  # moved in Discord right after this read
                    self.webhooks[key]["channel_id"] = self.move_after_get
                return FakeResponse(200, answer)
            if method == "DELETE":
                return FakeResponse(204)
            return FakeResponse(200, {"id": str(9000 + len(self.calls)), "channel_id": self.webhooks[key]["channel_id"]})
        assert headers["Authorization"] == "Bot test-token"
        if path in self.fail:
            return FakeResponse(self.fail[path], {"message": "Missing Access"})
        if path == "/users/@me/guilds":
            return FakeResponse(200, self.guilds)
        match = re.fullmatch(r"/guilds/(\d+)/channels", path)
        if match:
            return FakeResponse(200, self.channels.get(match.group(1), []))
        if method == "POST" and path.endswith("/messages"):
            return FakeResponse(200, {"id": str(9000 + len(self.calls))})
        if method == "PUT" and "/messages/pins/" in path:
            return FakeResponse(204)
        return FakeResponse(404, {"message": "Unknown"})

    def posts(self, channel_id=None):
        return [body for method, path, body in self.calls
                if method == "POST" and path.endswith("/messages")
                and (channel_id is None or path == f"/channels/{channel_id}/messages")]


@pytest.fixture
def signing_key():
    return SigningKey.generate()


@pytest.fixture
def fake_discord(env, discord_module, monkeypatch, signing_key):
    """Bot enabled and configured, Discord API faked."""
    fake = FakeDiscord()
    monkeypatch.setattr(discord_module, "requests", fake)
    env.set_env("ENABLE_DISCORD", "true")
    env.set_env("DISCORD_APPLICATION_ID", "123456789")
    env.set_env("DISCORD_PUBLIC_KEY", signing_key.verify_key.encode().hex())
    env.set_env("DISCORD_BOT_TOKEN", "test-token")
    env.set_env("APP_PUBLIC_URL", "https://gifts.example.com")
    return fake


def bind(env, channel_id, recipient, language="en", guild=GUILD, name=None):
    """Bind a channel directly in discord.json."""
    state = env.discord()
    state["channels"][channel_id] = {
        "guild_id": guild["id"], "guild_name": guild["name"], "channel_name": name or f"cadeaux_{recipient}",
        "recipient": recipient, "language": language, "validated_at": "2026-12-01 20:00:00", "validated_by": "admin",
    }
    env.write_discord(state)


def run_queue(env, discord_module, now):
    with env.module.app.app_context():
        return discord_module.process_queue(now=now)


def later(minutes):
    return datetime.now() + timedelta(minutes=minutes)


def signed_post(client, key, payload, timestamp=None, signature=None):
    body = json.dumps(payload).encode()
    timestamp = str(int(time.time()) if timestamp is None else timestamp)
    signature = signature or key.sign(timestamp.encode() + body).signature.hex()
    return client.post("/discord/interactions", data=body, content_type="application/json",
                       headers={"X-Signature-Ed25519": signature, "X-Signature-Timestamp": timestamp})


# --- Admin setup ----------------------------------------------------------------------------

def test_setup_discord_is_admin_only(client, env):
    assert is_redirect_to(client.get("/setup_discord"), "/login")
    login(client, "alice")
    response = client.get("/setup_discord")
    assert response.status_code in (302, 403)


def test_setup_discord_lists_suggestions_without_posting(client, env, fake_discord):
    client.get("/set_language/en")
    login(client, "admin")
    page = client.get("/setup_discord").get_data(as_text=True)
    assert "Suggested channels" in page
    assert 'value="100:201"' in page and 'value="100:202"' in page  # cadeaux_alice, gifts-for-bob
    assert "#general" in page and "Vocal" not in page                 # bindable by hand; voice channels never
    assert "test-token" not in page                                    # the token is never shown back
    assert "https://gifts.example.com/discord/interactions" in page
    assert fake_discord.posts() == []
    assert env.discord()["channels"] == {}


def test_setup_discord_renders_without_credentials(client, env, discord_module, monkeypatch):
    monkeypatch.setattr(discord_module, "requests", FakeDiscord())
    login(client, "admin")
    response = client.get("/setup_discord")
    assert response.status_code == 200
    assert discord_module.requests.calls == []  # no token: no call to Discord


def test_setup_discord_shows_api_errors(client, env, fake_discord):
    fake_discord.fail["/users/@me/guilds"] = 401
    client.get("/set_language/en")
    login(client, "admin")
    page = client.get("/setup_discord").get_data(as_text=True)
    assert "Discord error: 401 Missing Access" in page


def test_suggest_recipient(discord_module):
    users = [
        {"username": "john", "full_name": "John Doe"},
        {"username": "elodie", "full_name": "Élodie Martin"},
        {"username": "jdupont", "full_name": "Jean Dupont"},
        {"username": "jmartin", "full_name": "Jean Martin"},
        {"username": "shared_smith", "full_name": "Smith Shared List", "shared_list": True},
        {"username": "guest_smith", "full_name": "Smith Guest", "guest": True},
        {"username": "deleted:old:2026-01-01", "full_name": "Old"},
    ]
    suggest = discord_module.suggest_recipient
    assert suggest("cadeaux_john", users) == "john"
    assert suggest("cadeau-john", users) == "john"
    assert suggest("Gifts-for-John", users) == "john"
    assert suggest("cadeaux-pour-john", users) == "john"
    assert suggest("julklappar_john", users) == "john"
    assert suggest("kado_john-doe", users) == "john"            # full name
    assert suggest("cadeaux_élodie", users) == "elodie"         # accents ignored
    assert suggest("cadeaux_elodie-martin", users) == "elodie"
    assert suggest("cadeaux_jean", users) is None               # two Jeans: bound by hand
    assert suggest("cadeaux_jean-dupont", users) == "jdupont"
    assert suggest("cadeaux_shared_smith", users) is None       # shared lists have no channel
    assert suggest("cadeaux_guest_smith", users) is None
    assert suggest("cadeaux_old", users) is None
    assert suggest("general", users) is None
    assert suggest("cadeaux", users) is None
    assert suggest("john_cadeaux", users) is None


def test_credentials_are_validated(client, env, discord_module):
    login(client, "admin")
    response = client.post("/setup_discord/credentials", data={
        "application_id": "abc", "public_key": "xyz", "bot_token": ""})
    assert is_redirect_to(response, "/setup_discord")
    assert len([f for f in flashes(client) if f[0] == "danger"]) == 3
    with env.module.app.app_context():
        assert discord_module.discord_settings()["application_id"] == ""


def test_credentials_saved_and_empty_token_kept(client, env, discord_module):
    login(client, "admin")
    data = {"application_id": "123", "public_key": "AB" * 32, "bot_token": "secret-1"}
    client.post("/setup_discord/credentials", data=data)
    client.post("/setup_discord/public_url", data={"public_url": "https://gifts.example.com/"})
    client.post("/setup_discord/credentials", data=dict(data, bot_token=""))
    with env.module.app.app_context():
        settings = discord_module.discord_settings()
    assert settings == {"application_id": "123", "public_key": "ab" * 32, "bot_token": "secret-1",
                        "public_url": "https://gifts.example.com"}


def test_enable_discord_setting(client, env, discord_module):
    login(client, "admin")
    assert is_redirect_to(client.post("/update_discord_setting", data={"enable_discord": "true"}), "/setup_advanced")
    with env.module.app.app_context():
        assert discord_module.discord_enabled()
    client.post("/update_discord_setting", data={"enable_discord": "false"})
    with env.module.app.app_context():
        assert not discord_module.discord_enabled()


def test_bind_requires_confirmation(client, env, fake_discord):
    login(client, "admin")
    response = client.post("/setup_discord/bind", data={"channel": "100:201", "recipient": "alice", "language": "fr"})
    assert is_redirect_to(response, "/setup_discord")
    assert env.discord()["channels"] == {}
    assert fake_discord.posts() == []


@pytest.mark.parametrize("recipient", ["guest_smith", "shared_smith", "nobody", ""])
def test_bind_refuses_non_regular_accounts(client, env, fake_discord, recipient):
    login(client, "admin")
    client.post("/setup_discord/bind", data={"channel": "100:201", "recipient": recipient, "confirm": "on"})
    assert env.discord()["channels"] == {}


@pytest.mark.parametrize("channel", ["100:999", "999:201", "100:204", "100", "a:b"])
def test_bind_refuses_channels_the_bot_does_not_see(client, env, fake_discord, channel):
    login(client, "admin")
    client.post("/setup_discord/bind", data={"channel": channel, "recipient": "alice", "confirm": "on"})
    assert env.discord()["channels"] == {}
    assert fake_discord.posts() == []


def test_bind_posts_and_pins_the_warning(client, env, fake_discord):
    login(client, "admin")
    response = client.post("/setup_discord/bind",
                           data={"channel": "100:201", "recipient": "alice", "language": "en", "confirm": "on"})
    assert is_redirect_to(response, "/setup_discord")
    channel = env.discord()["channels"][ALICE_CHANNEL]
    assert channel["recipient"] == "alice" and channel["language"] == "en"
    assert channel["guild_name"] == "Famille Smith" and channel["channel_name"] == "cadeaux_alice"
    assert channel["validated_by"] == "admin"
    [warning] = fake_discord.posts(ALICE_CHANNEL)
    assert "Alice Smith" in warning["content"] and "cannot read it" in warning["content"]
    assert warning["allowed_mentions"] == {"parse": []}
    assert ("PUT", f"/channels/{ALICE_CHANNEL}/messages/pins/{channel['pinned_message_id']}", None) in fake_discord.calls

    # Bound once: the same channel cannot be bound to someone else
    client.post("/setup_discord/bind", data={"channel": "100:201", "recipient": "bob", "confirm": "on"})
    assert env.discord()["channels"][ALICE_CHANNEL]["recipient"] == "alice"


def test_bind_keeps_the_channel_when_pinning_fails(client, env, fake_discord):
    fake_discord.fail[f"/channels/{ALICE_CHANNEL}/messages"] = 403
    login(client, "admin")
    client.post("/setup_discord/bind", data={"channel": "100:201", "recipient": "alice", "confirm": "on"})
    channel = env.discord()["channels"][ALICE_CHANNEL]
    assert channel["last_error"]["message"] == "403 Missing Access"
    assert any(category == "warning" for category, _ in flashes(client))


def test_unbind_language_and_test_message(client, env, fake_discord):
    bind(env, ALICE_CHANNEL, "alice", language="fr")
    login(client, "admin")
    client.post(f"/setup_discord/language/{ALICE_CHANNEL}", data={"language": "sv"})
    assert env.discord()["channels"][ALICE_CHANNEL]["language"] == "sv"
    client.post(f"/setup_discord/language/{ALICE_CHANNEL}", data={"language": "xx"})
    assert env.discord()["channels"][ALICE_CHANNEL]["language"] == "fr"  # unsupported: default language

    client.post(f"/setup_discord/test/{ALICE_CHANNEL}")
    assert len(fake_discord.posts(ALICE_CHANNEL)) == 1

    client.post(f"/setup_discord/unbind/{ALICE_CHANNEL}")
    assert env.discord()["channels"] == {}


def test_deleting_a_user_unbinds_their_channels(client, env, fake_discord):
    bind(env, ALICE_CHANNEL, "alice")
    bind(env, BOB_CHANNEL, "bob")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    login(client, "admin")
    client.post("/users", data={"username": "alice", "delete_user": "1"})
    state = env.discord()
    assert list(state["channels"]) == [BOB_CHANNEL]
    assert state["queue"] == []


# --- Alerts ---------------------------------------------------------------------------------

def test_alerts_are_queued_by_the_routes(client, env, fake_discord):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Drone"})
    client.post("/add2/", data={"user": "alice", "name": "Book"})
    client.post("/mark_as_bought/1")
    client.post("/add_idea/bob", data={"user": "bob", "name": "Own idea"})  # bob has no channel
    queue = env.discord()["queue"]
    assert [(item["event"], item["recipient"], item["actor"]) for item in queue] == [
        ("added", "alice", "bob"), ("added", "alice", "bob"), ("bought", "alice", "bob")]
    assert fake_discord.calls == []  # queueing never calls Discord


def test_nothing_is_queued_when_disabled(client, env, fake_discord):
    bind(env, ALICE_CHANNEL, "alice")
    env.set_env("ENABLE_DISCORD", "false")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    assert env.discord()["queue"] == []


def test_purchase_cancelled_within_the_delay_posts_nothing(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    client.post("/mark_as_not_bought/1")
    assert env.discord()["queue"] == []
    assert run_queue(env, discord_module, later(10)) == 0
    assert fake_discord.posts() == []


def test_cancellation_undone_within_the_delay_posts_nothing(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_not_bought/2")  # bought by bob before the channel existed
    client.post("/mark_as_bought/2")
    assert env.discord()["queue"] == []


def test_alerts_wait_for_the_delay_and_go_to_the_recipient_channels_only(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    bind(env, SECOND_ALICE_CHANNEL, "alice", guild={"id": "300", "name": "Famille maternelle"})
    bind(env, BOB_CHANNEL, "bob")
    login(client, "bob")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Drone", "value": "25",
                                         "link": "shop.example.com/drone", "imagePath": "https://img.example.com/d.png"})

    assert run_queue(env, discord_module, later(4)) == 0
    assert run_queue(env, discord_module, later(6)) == 2
    assert fake_discord.posts(BOB_CHANNEL) == []
    [message] = fake_discord.posts(ALICE_CHANNEL)
    assert len(fake_discord.posts(SECOND_ALICE_CHANNEL)) == 1
    assert message["content"] == "**Bob Smith** added an idea for **Alice Smith**"
    [embed] = message["embeds"]
    assert embed["title"] == "Drone"
    assert embed["url"] == "https://shop.example.com/drone"
    assert embed["thumbnail"] == {"url": "https://img.example.com/d.png"}
    assert embed["fields"] == [{"name": "Price", "value": "$25", "inline": True}]
    assert embed["description"] == "[See the list](https://gifts.example.com/user_gift_ideas/alice)"
    assert message["allowed_mentions"] == {"parse": []}
    assert env.discord()["queue"] == []
    assert run_queue(env, discord_module, later(7)) == 0  # sent once


def test_alert_for_an_idea_added_by_the_recipient(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "alice")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Scarf"})
    run_queue(env, discord_module, later(6))
    [message] = fake_discord.posts(ALICE_CHANNEL)
    assert message["content"] == "**Alice Smith** added a gift to their list"
    assert "fields" not in message["embeds"][0] and "url" not in message["embeds"][0]


def test_alerts_are_posted_in_the_channel_language(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice", language="fr")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    run_queue(env, discord_module, later(6))
    [message] = fake_discord.posts(ALICE_CHANNEL)
    assert message["content"] == "**Bob Smith** a acheté *Alice own idea* pour **Alice Smith**"


def test_bought_alert_shows_the_price_paid_read_when_sent(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1", data={"price": "20"})
    client.post("/update_purchase/1", data={"price": "31.5"})  # corrected within the delay
    run_queue(env, discord_module, later(6))
    [message] = fake_discord.posts(ALICE_CHANNEL)
    assert message["content"] == "**Bob Smith** bought *Alice own idea* for **Alice Smith** ($31.50)"


def test_purchase_through_the_share_link(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    response = client.post(f"/shared/{SHARE_TOKEN}/mark_bought/1", json={"visitor_name": "Uncle Joe"})
    assert response.status_code == 200
    run_queue(env, discord_module, later(6))
    [message] = fake_discord.posts(ALICE_CHANNEL)
    assert message["content"] == "**Uncle Joe (via the share link)** bought *Alice own idea* for **Alice Smith**"

    visitor_id = response.get_json()["visitor_id"]
    client.post(f"/shared/{SHARE_TOKEN}/mark_not_bought/1", json={"visitor_id": visitor_id})
    run_queue(env, discord_module, later(12))
    assert fake_discord.posts(ALICE_CHANNEL)[-1]["content"] == (
        "**Uncle Joe (via the share link)** cancelled the purchase of *Alice own idea* for **Alice Smith**")


def test_ideas_deleted_or_changed_before_the_delay_are_not_announced(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Drone"})
    client.post("/mark_as_bought/1")
    new_id = max(idea["gift_idea_id"] for idea in env.ideas())
    env.write_ideas([idea for idea in env.ideas() if idea["gift_idea_id"] != new_id])  # deleted
    env.update_idea(1, bought_by="carol")                                               # bought by someone else
    assert run_queue(env, discord_module, later(6)) == 0
    assert fake_discord.posts() == []


def test_late_alerts_are_dropped(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    assert run_queue(env, discord_module, datetime.now() + timedelta(hours=25)) == 0
    assert env.discord()["queue"] == []


def test_send_errors_are_recorded_and_other_channels_still_served(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    bind(env, SECOND_ALICE_CHANNEL, "alice", guild={"id": "300", "name": "Famille maternelle"})
    fake_discord.fail[f"/channels/{ALICE_CHANNEL}/messages"] = 403
    login(client, "bob")
    client.post("/mark_as_bought/1")
    assert run_queue(env, discord_module, later(6)) == 1
    channels = env.discord()["channels"]
    assert channels[ALICE_CHANNEL]["last_error"]["message"] == "403 Missing Access"
    assert "last_error" not in channels[SECOND_ALICE_CHANNEL]
    assert len(fake_discord.posts(SECOND_ALICE_CHANNEL)) == 1


def test_routes_work_when_queueing_fails(client, env, fake_discord, discord_module, monkeypatch):
    bind(env, ALICE_CHANNEL, "alice")

    def broken():
        raise OSError("disk full")
    monkeypatch.setattr(discord_module, "load_discord", broken)
    login(client, "bob")
    response = client.post("/mark_as_bought/1")
    assert is_redirect_to(response, "/user_gift_ideas/alice")
    assert env.idea(1)["bought_by"] == "bob"


def test_no_call_to_discord_when_disabled(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    env.set_env("ENABLE_DISCORD", "false")
    assert run_queue(env, discord_module, later(6)) == 0
    assert fake_discord.calls == []


def test_user_text_cannot_inject_markdown_or_invalid_urls(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/add_idea/alice", data={"user": "alice", "name": "**Big** [x](https://evil.example)",
                                         "link": "not a url", "imagePath": "javascript:alert(1)"})
    run_queue(env, discord_module, later(6))
    [message] = fake_discord.posts(ALICE_CHANNEL)
    [embed] = message["embeds"]
    assert "url" not in embed and "thumbnail" not in embed
    with env.module.app.app_context():
        assert discord_module.md("**Big** [x](y)") == r"\*\*Big\*\* \[x\](y)"


# --- Interactions endpoint ------------------------------------------------------------------

def test_interactions_refuse_missing_or_bad_signatures(client, env, fake_discord, signing_key):
    body = json.dumps({"type": 1})
    assert client.post("/discord/interactions", data=body, content_type="application/json").status_code == 401
    assert signed_post(client, SigningKey.generate(), {"type": 1}).status_code == 401  # another key
    assert signed_post(client, signing_key, {"type": 1}, signature="00" * 64).status_code == 401
    old = int(time.time()) - 600
    assert signed_post(client, signing_key, {"type": 1}, timestamp=old).status_code == 401


def test_interactions_ping(client, env, fake_discord, signing_key):
    response = signed_post(client, signing_key, {"type": 1})
    assert response.status_code == 200
    assert response.get_json() == {"type": 1}


def test_interactions_ping_answered_when_disabled(client, env, fake_discord, signing_key):
    env.set_env("ENABLE_DISCORD", "false")
    assert signed_post(client, signing_key, {"type": 1}).get_json() == {"type": 1}
    response = signed_post(client, signing_key, {"type": 2, "locale": "en-US", "channel_id": ALICE_CHANNEL})
    data = response.get_json()["data"]
    assert data["flags"] == 64 and data["content"] == "The Discord bot is disabled on this instance."


def test_interactions_without_public_key_refuse_everything(client, env, discord_module, signing_key):
    response = signed_post(client, signing_key, {"type": 1})
    assert response.status_code == 401


def test_long_names_are_cut_before_escaping(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    env.update_user("bob", full_name="*" * 3000)
    login(client, "bob")
    client.post("/add_idea/alice", data={"user": "alice", "name": "_" * 5000})
    run_queue(env, discord_module, later(6))
    [message] = fake_discord.posts(ALICE_CHANNEL)
    assert len(message["content"]) <= 2000
    assert message["content"].startswith("**" + "\\*" * 99 + "…**")  # escapes and bold span kept whole


def test_channel_detached_before_sending_gets_nothing(client, env, fake_discord, discord_module, monkeypatch):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")

    # The admin detaches the channel while the worker is about to send
    load_ideas = discord_module.load_gift_ideas

    def detach_then_load():
        discord_module.unbind_channel(ALICE_CHANNEL)
        return load_ideas()
    monkeypatch.setattr(discord_module, "load_gift_ideas", detach_then_load)
    assert run_queue(env, discord_module, later(6)) == 0
    assert fake_discord.posts() == []


def test_worker_starts_once_from_a_request_and_never_in_tests(client, env, discord_module, monkeypatch):
    started = []
    monkeypatch.setattr(discord_module, "start_worker", lambda app: started.append(app) or object())
    client.get("/login")
    assert started == []  # GIFTMANAGER_DISABLE_WORKER (set by conftest)

    monkeypatch.delenv("GIFTMANAGER_DISABLE_WORKER")
    client.get("/login")
    client.get("/login")
    assert started == [env.module.app]


def test_a_server_the_bot_cannot_list_does_not_hide_the_others(client, env, fake_discord):
    fake_discord.fail["/guilds/300/channels"] = 403
    client.get("/set_language/en")
    login(client, "admin")
    page = client.get("/setup_discord").get_data(as_text=True)
    assert "Discord error on the server Famille maternelle: 403 Missing Access" in page
    assert 'value="100:201"' in page


def test_alerts_stay_queued_when_the_data_cannot_be_read(client, env, fake_discord, discord_module, monkeypatch):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")

    def half_written():
        raise ValueError("ideas.json is being rewritten")
    load_ideas = discord_module.load_gift_ideas
    monkeypatch.setattr(discord_module, "load_gift_ideas", half_written)
    with pytest.raises(ValueError):
        run_queue(env, discord_module, later(6))
    assert len(env.discord()["queue"]) == 1
    monkeypatch.setattr(discord_module, "load_gift_ideas", load_ideas)
    assert run_queue(env, discord_module, later(6)) == 1


def test_last_error_cleared_by_a_later_success(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Drone"})
    calls = []
    real_request = fake_discord.request

    def first_post_fails(method, url, **kwargs):
        if method == "POST" and not calls:
            calls.append(url)
            return FakeResponse(500, {"message": "Server error"})
        return real_request(method, url, **kwargs)
    fake_discord.request = first_post_fails
    assert run_queue(env, discord_module, later(6)) == 1
    assert "last_error" not in env.discord()["channels"][ALICE_CHANNEL]


@pytest.mark.parametrize("value, expected", [
    ("shop.example.com:8080/x", "https://shop.example.com:8080/x"),
    ("https://shop.example.com/a?b=c", "https://shop.example.com/a?b=c"),
    ("javascript:alert(1)", None),
    ("mailto:a@b.c", None),
    ("not a url", None),
    ("", None),
])
def test_web_url(discord_module, value, expected):
    assert discord_module.web_url(value) == expected


@pytest.mark.parametrize("value, valid", [("123", True), ("١٢٣", False), ("²", False), ("1" * 21, False), ("", False)])
def test_is_snowflake(discord_module, value, valid):
    assert discord_module.is_snowflake(value) is valid


def test_reused_idea_id_is_not_announced_twice(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Drone"})
    new_id = max(idea["gift_idea_id"] for idea in env.ideas())
    env.write_ideas([idea for idea in env.ideas() if idea["gift_idea_id"] != new_id])  # deleted
    client.post("/add_idea/alice", data={"user": "alice", "name": "Kite"})  # gets the same id
    state = env.discord()
    state["queue"][0]["idea_date_added"] = "2026-12-24 09:59:00"  # the deleted idea was added earlier
    env.write_discord(state)
    run_queue(env, discord_module, later(6))
    assert [m["embeds"][0]["title"] for m in fake_discord.posts(ALICE_CHANNEL)] == ["Kite"]


def test_names_are_kept_on_one_line(discord_module):
    assert discord_module.md("x\n# BIG\n> quote") == "x # BIG > quote"


def test_an_odd_alert_does_not_stop_the_others(client, env, fake_discord, discord_module):
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    client.post("/add_idea/alice", data={"user": "alice", "name": "Drone"})
    state = env.discord()
    del state["queue"][0]["recipient"]  # unexpected data
    env.write_discord(state)
    assert run_queue(env, discord_module, later(6)) == 1
    assert fake_discord.posts(ALICE_CHANNEL)[0]["embeds"][0]["title"] == "Drone"


def test_discord_json_keeps_a_readable_mode(client, env, fake_discord):
    import os, stat
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "bob")
    client.post("/mark_as_bought/1")
    umask = os.umask(0)
    os.umask(umask)
    assert stat.S_IMODE(os.stat(env.discord_file).st_mode) == 0o666 & ~umask


# --- Channels bound by webhook ---------------------------------------------------------------

WEBHOOK_TOKEN = "tok_" + "a" * 60


def webhook_url(webhook_id, token=WEBHOOK_TOKEN):
    return f"https://discord.com/api/webhooks/{webhook_id}/{token}"


@pytest.fixture
def webhook_only(env, discord_module, monkeypatch):
    """Bot not configured at all (nobody can invite it): only webhooks, alerts enabled."""
    fake = FakeDiscord()
    fake.webhooks = {
        ("801", WEBHOOK_TOKEN): {"channel_id": "701", "guild_id": "600", "name": "cadeaux_alice"},
        ("802", WEBHOOK_TOKEN): {"channel_id": "702", "guild_id": "600", "name": "Bob"},
        ("803", WEBHOOK_TOKEN): {"channel_id": "703", "guild_id": "600", "name": "Captain Hook"},
    }
    monkeypatch.setattr(discord_module, "requests", fake)
    env.set_env("ENABLE_DISCORD", "true")
    env.set_env("APP_PUBLIC_URL", "https://gifts.example.com")
    return fake


@pytest.mark.parametrize("url, parsed", [
    (webhook_url("801"), ("801", WEBHOOK_TOKEN)),
    ("https://discordapp.com/api/webhooks/801/" + WEBHOOK_TOKEN, ("801", WEBHOOK_TOKEN)),
    ("https://canary.discord.com/api/v10/webhooks/801/" + WEBHOOK_TOKEN + "/", ("801", WEBHOOK_TOKEN)),
    ("https://evil.example.com/api/webhooks/801/" + WEBHOOK_TOKEN, None),
    ("https://discord.com.evil.example/api/webhooks/801/" + WEBHOOK_TOKEN, None),
    ("http://discord.com/api/webhooks/801/" + WEBHOOK_TOKEN, None),
    ("https://discord.com/api/webhooks/801/short", None),
    ("https://discord.com/api/webhooks/abc/" + WEBHOOK_TOKEN, None),
    ("https://discord.com/api/webhooks/801/" + WEBHOOK_TOKEN + "/../../users", None),
])
def test_parse_webhook_url(discord_module, url, parsed):
    assert discord_module.parse_webhook_url(url) == parsed


def test_public_url_can_be_saved_without_bot_credentials(client, env, discord_module):
    login(client, "admin")
    client.post("/setup_discord/public_url", data={"public_url": "gifts.example.com"})
    with env.module.app.app_context():
        assert discord_module.discord_settings()["public_url"] == ""
    client.post("/setup_discord/public_url", data={"public_url": "https://gifts.example.com/"})
    with env.module.app.app_context():
        assert discord_module.discord_settings()["public_url"] == "https://gifts.example.com"


def test_webhook_preview_suggests_people_and_hides_tokens(client, env, webhook_only):
    client.get("/set_language/en")
    login(client, "admin")
    response = client.post("/setup_discord/webhooks/preview", data={"webhook_urls": "\n".join([
        webhook_url("801"), webhook_url("802"), webhook_url("803"), webhook_url("801"),
        "https://evil.example.com/hook", webhook_url("899")])})
    page = response.get_data(as_text=True)
    assert response.headers["Cache-Control"] == "no-store"
    assert page.count('name="url_') == 3                        # duplicates are read once
    assert re.search(r'value="alice" selected', page)            # cadeaux_alice
    assert re.search(r'value="bob" selected', page)              # "Bob": prefix added
    assert "Line 5 is not a Discord webhook URL." in page        # and the line is not shown back
    assert "evil.example.com" not in page
    assert "Line 6: 404 Unknown Webhook" in page
    assert env.discord()["channels"] == {}                       # nothing bound yet
    assert [c for c in webhook_only.calls if c[0] == "POST"] == []


def test_webhook_preview_limits(client, env, webhook_only):
    login(client, "admin")
    assert is_redirect_to(client.post("/setup_discord/webhooks/preview", data={"webhook_urls": "  "}), "/setup_discord")
    too_many = "\n".join(webhook_url(str(900 + i)) for i in range(31))
    assert is_redirect_to(client.post("/setup_discord/webhooks/preview", data={"webhook_urls": too_many}), "/setup_discord")
    assert webhook_only.calls == []


WEBHOOK_CHANNELS = {"801": "701", "802": "702", "803": "703"}


def bind_form(rows, confirm=True):
    data = {"count": str(len(rows))}
    for index, (url, recipient) in enumerate(rows):
        data.update({f"url_{index}": url, f"recipient_{index}": recipient, f"language_{index}": "en",
                     f"channel_{index}": WEBHOOK_CHANNELS.get(url.split("/")[-2], "")})
    if confirm:
        data["confirm"] = "on"
    return data


def test_webhook_binding_requires_confirmation(client, env, webhook_only):
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")], confirm=False))
    assert env.discord()["channels"] == {}


def test_webhooks_are_bound_and_warned_without_pinning(client, env, webhook_only):
    client.get("/set_language/en")
    login(client, "admin")
    response = client.post("/setup_discord/webhooks/bind", data=bind_form([
        (webhook_url("801"), "alice"), (webhook_url("802"), "bob"), (webhook_url("803"), ""),
        (webhook_url("801"), "carol"),             # same channel twice: refused
        (webhook_url("802"), "guest_smith"),       # not a regular account
    ]))
    assert is_redirect_to(response, "/setup_discord")
    channels = env.discord()["channels"]
    assert sorted(channels) == ["701", "702"]
    assert channels["701"]["recipient"] == "alice" and channels["701"]["kind"] == "webhook"
    assert channels["701"]["webhook"] == {"id": "801", "token": WEBHOOK_TOKEN, "name": "cadeaux_alice"}
    posts = [(path, body) for method, path, body in webhook_only.calls if method == "POST"]
    assert [path for path, _ in posts] == [f"/webhooks/801/{WEBHOOK_TOKEN}?wait=true", f"/webhooks/802/{WEBHOOK_TOKEN}?wait=true"]
    assert "Alice Smith" in posts[0][1]["content"] and posts[0][1]["username"] == "Giftmanager"
    assert posts[0][1]["allowed_mentions"] == {"parse": []}
    assert not any(method == "PUT" for method, _, _ in webhook_only.calls)  # a webhook cannot pin
    messages = [message for _, message in flashes(client)]
    assert any("Alice Smith, Bob Smith" in m for m in messages)
    assert any("already bound" in m for m in messages)


def test_page_never_shows_webhook_tokens(client, env, webhook_only):
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    page = client.get("/setup_discord").get_data(as_text=True)
    assert WEBHOOK_TOKEN not in page
    assert "cadeaux_alice" in page


def test_alerts_through_webhooks(client, env, webhook_only, discord_module):
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    webhook_only.calls.clear()
    login(client, "bob")
    client.post("/mark_as_bought/1")
    assert run_queue(env, discord_module, later(6)) == 1
    assert [method for method, _, _ in webhook_only.calls] == ["GET", "POST"]  # where it posts, then post
    method, path, body = webhook_only.calls[1]
    assert path == f"/webhooks/801/{WEBHOOK_TOKEN}?wait=true"
    assert body["content"] == "**Bob Smith** bought *Alice own idea* for **Alice Smith**"

    # Webhook deleted in Discord: the error is recorded, without the token
    del webhook_only.webhooks[("801", WEBHOOK_TOKEN)]
    client.post("/mark_as_not_bought/1")
    client.post("/mark_as_bought/5")
    run_queue(env, discord_module, later(6))
    error = env.discord()["channels"]["701"]["last_error"]["message"]
    assert error == "404 Unknown Webhook" and WEBHOOK_TOKEN not in error


def test_webhook_network_errors_hide_the_token(env, discord_module, monkeypatch):
    class Unreachable:
        RequestException = requests.RequestException

        def request(self, method, url, **kwargs):
            raise requests.ConnectionError(f"cannot reach {url}")
    monkeypatch.setattr(discord_module, "requests", Unreachable())
    with env.module.app.app_context():
        with pytest.raises(discord_module.DiscordError) as error:
            discord_module.fetch_webhook("801", WEBHOOK_TOKEN)
    assert WEBHOOK_TOKEN not in str(error.value)


def test_webhook_test_message(client, env, webhook_only):
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    webhook_only.calls.clear()
    client.post("/setup_discord/test/701")
    assert [path for method, path, _ in webhook_only.calls if method == "POST"] == [f"/webhooks/801/{WEBHOOK_TOKEN}?wait=true"]


def test_setup_page_with_bot_and_webhook_channels(client, env, fake_discord):
    bind(env, ALICE_CHANNEL, "alice")  # bound through the bot
    fake_discord.webhooks = {("802", WEBHOOK_TOKEN): {"channel_id": "702", "guild_id": "600", "name": "cadeaux_bob"}}
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("802"), "bob")]))
    assert client.get("/setup_discord").status_code == 200


def test_follower_webhooks_are_refused(client, env, webhook_only):
    webhook_only.webhooks[("801", WEBHOOK_TOKEN)]["type"] = 2  # channel follower: cannot post with a token
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    assert env.discord()["channels"] == {}


def test_warning_failure_is_not_reported_as_success(client, env, webhook_only):
    client.get("/set_language/en")
    webhook_only.fail[f"/webhooks/801/{WEBHOOK_TOKEN}"] = 500
    webhook_only.fail_methods = {"POST"}
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    messages = flashes(client)
    assert not any(category == "success" for category, _ in messages)
    assert any("warning could not be posted" in message for _, message in messages)


def test_network_error_chain_hides_the_token(env, discord_module, monkeypatch):
    class Unreachable:
        RequestException = requests.RequestException

        def request(self, method, url, **kwargs):
            raise requests.ConnectionError(f"cannot reach {url}")
    monkeypatch.setattr(discord_module, "requests", Unreachable())
    with env.module.app.app_context():
        with pytest.raises(discord_module.DiscordError) as error:
            discord_module.fetch_webhook("801", WEBHOOK_TOKEN)
    assert error.value.__suppress_context__ and error.value.__cause__ is None


def test_webhook_moved_since_the_review_is_not_bound(client, env, webhook_only):
    webhook_only.webhooks[("801", WEBHOOK_TOKEN)]["channel_id"] = "777"  # moved after the preview
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    assert env.discord()["channels"] == {}


def test_nothing_is_posted_through_a_moved_webhook(client, env, webhook_only, discord_module):
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    webhook_only.webhooks[("801", WEBHOOK_TOKEN)]["channel_id"] = "777"  # moved to a channel alice may read
    webhook_only.calls.clear()
    login(client, "bob")
    client.post("/mark_as_bought/1")
    assert run_queue(env, discord_module, later(6)) == 0
    assert not any(method == "POST" for method, _, _ in webhook_only.calls)
    assert "moved to another channel" in env.discord()["channels"]["701"]["last_error"]["message"]


def test_first_binding_saves_the_public_url(client, env, webhook_only, discord_module):
    env.set_env("APP_PUBLIC_URL", "")
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]),
                headers={"X-Forwarded-Proto": "https"})
    with env.module.app.app_context():
        assert discord_module.discord_settings()["public_url"] == "https://localhost"


def test_detaching_a_webhook_channel_says_to_delete_the_webhook(client, env, webhook_only):
    client.get("/set_language/en")
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    flashes(client)
    with client.session_transaction() as sess:
        sess.pop("_flashes", None)
    client.post("/setup_discord/unbind/701")
    assert any("delete its webhook" in message for _, message in flashes(client))


def test_post_through_a_webhook_moved_during_the_send_is_taken_back(client, env, webhook_only, discord_module):
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    webhook_only.calls.clear()
    webhook_only.move_after_get = "777"  # moved between the check and the post
    login(client, "bob")
    client.post("/mark_as_bought/1")
    assert run_queue(env, discord_module, later(6)) == 0
    methods = [method for method, _, _ in webhook_only.calls]
    assert methods == ["GET", "POST", "DELETE"]
    assert "detach this channel" in env.discord()["channels"]["701"]["last_error"]["message"]


def test_deleting_a_user_reminds_to_delete_their_webhooks(client, env, webhook_only):
    client.get("/set_language/en")
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))
    with client.session_transaction() as sess:
        sess.pop("_flashes", None)
    response = client.post("/users", data={"username": "alice", "delete_user": "1"}, follow_redirects=True)
    assert "Also delete their webhooks in Discord: cadeaux_alice." in response.get_data(as_text=True)
    assert env.discord()["channels"] == {}


def test_public_url_not_saved_when_nothing_is_bound(client, env, webhook_only, discord_module):
    env.set_env("APP_PUBLIC_URL", "")
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "")]))
    with env.module.app.app_context():
        assert discord_module.discord_settings()["public_url"] == ""


def test_public_url_saved_even_when_the_warning_fails(client, env, webhook_only, discord_module):
    env.set_env("APP_PUBLIC_URL", "")
    webhook_only.fail[f"/webhooks/801/{WEBHOOK_TOKEN}"] = 500
    webhook_only.fail_methods = {"POST"}
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]),
                headers={"X-Forwarded-Proto": "https"})
    assert "701" in env.discord()["channels"]
    with env.module.app.app_context():
        assert discord_module.discord_settings()["public_url"] == "https://localhost"


def test_public_url_not_saved_from_a_plain_http_address(client, env, webhook_only, discord_module):
    env.set_env("APP_PUBLIC_URL", "")
    login(client, "admin")
    client.post("/setup_discord/webhooks/bind", data=bind_form([(webhook_url("801"), "alice")]))  # http://localhost
    assert "701" in env.discord()["channels"]
    with env.module.app.app_context():
        assert discord_module.discord_settings()["public_url"] == ""


def test_unexpected_answers_from_discord(client, env, webhook_only, discord_module):
    class Html(FakeResponse):
        def json(self):
            raise ValueError("not JSON")
    real_request = webhook_only.request
    webhook_only.request = lambda method, url, **kwargs: Html(200, {"html": True}) if method == "GET" else real_request(method, url, **kwargs)
    login(client, "admin")
    response = client.post("/setup_discord/webhooks/preview", data={"webhook_urls": webhook_url("801")})
    assert response.status_code == 200
    assert "unexpected answer from Discord" in response.get_data(as_text=True)


def test_webhook_channel_without_its_webhook_never_uses_the_bot(env, discord_module):
    with env.module.app.app_context():
        with pytest.raises(discord_module.DiscordError):
            discord_module.send_to_channel("701", {"kind": "webhook"}, {"content": "x"})


# --- Birthdays ------------------------------------------------------------------------------

def check_birthdays(env, discord_module, now):
    with env.module.app.app_context():
        return discord_module.check_birthdays(now=now)


def at(day, hour=9):
    return datetime.strptime(day, "%Y-%m-%d").replace(hour=hour)


def test_birthday_reminder_and_day_alert(env, fake_discord, discord_module):
    env.update_user("alice", birthday="1990-12-20")
    env.update_user("bob", birthday="1985-12-21")
    bind(env, ALICE_CHANNEL, "alice")
    bind(env, BOB_CHANNEL, "bob")

    assert check_birthdays(env, discord_module, at("2026-12-04")) == 0      # D-16 (default: 15)
    assert check_birthdays(env, discord_module, at("2026-12-05")) == 1      # D-15 for alice only
    [post] = fake_discord.posts(ALICE_CHANNEL)
    assert "birthday is in 15 days (20 December)" in post["content"]
    assert "https://gifts.example.com/user_gift_ideas/alice" in post["embeds"][0]["description"]
    assert fake_discord.posts(BOB_CHANNEL) == []

    assert check_birthdays(env, discord_module, at("2026-12-05", 20)) == 0  # once a day
    assert check_birthdays(env, discord_module, at("2026-12-06")) == 1      # bob, not alice again
    assert len(fake_discord.posts(ALICE_CHANNEL)) == 1
    for day in range(7, 20):
        check_birthdays(env, discord_module, at(f"2026-12-{day:02d}"))
    assert len(fake_discord.posts(ALICE_CHANNEL)) == 1

    assert check_birthdays(env, discord_module, at("2026-12-20")) == 1
    assert "Today is **Alice" in fake_discord.posts(ALICE_CHANNEL)[-1]["content"]
    assert env.discord()["birthdays_sent"][ALICE_CHANNEL]["alice"] == {"before": 2026, "day": 2026}


def test_birthday_alerts_wait_for_the_morning(env, fake_discord, discord_module):
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    assert check_birthdays(env, discord_module, at("2026-12-20", 7)) == 0
    assert not env.discord().get("last_birthday_check")
    assert check_birthdays(env, discord_module, at("2026-12-20", 8)) == 1


def test_birthday_reminder_caught_up_and_in_the_channel_language(env, fake_discord, discord_module):
    """The app was down on D-15, or the channel was bound later: the reminder gives the days left."""
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice", language="fr")
    check_birthdays(env, discord_module, at("2026-12-19"))
    content = fake_discord.posts(ALICE_CHANNEL)[0]["content"]
    assert "1 jour" in content and "20 décembre" in content


def test_birthday_days_setting(client, env, fake_discord, discord_module):
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    login(client, "admin")
    assert is_redirect_to(client.post("/setup_discord/birthdays", data={"birthday_days": "0"}), "/setup_discord")
    for bad in ("-1", "61", "abc", ""):
        client.post("/setup_discord/birthdays", data={"birthday_days": bad})
    with env.module.app.app_context():
        assert discord_module.birthday_days() == 0
    assert check_birthdays(env, discord_module, at("2026-12-19")) == 0      # 0: only on the day itself
    assert check_birthdays(env, discord_module, at("2026-12-20")) == 1

    client.post("/setup_discord/birthdays", data={"birthday_days": "30"})
    assert check_birthdays(env, discord_module, at("2027-11-20")) == 1      # 2027 birthday, D-30
    assert 'value="30"' in client.get("/setup_discord").get_data(as_text=True)


def test_birthday_next_year_and_29_february(env, fake_discord, discord_module):
    env.update_user("alice", birthday="2000-01-03")
    env.update_user("bob", birthday="2004-02-29")
    bind(env, ALICE_CHANNEL, "alice")
    bind(env, BOB_CHANNEL, "bob")
    check_birthdays(env, discord_module, at("2026-12-19"))                  # alice: 2027-01-03, D-15
    assert env.discord()["birthdays_sent"][ALICE_CHANNEL]["alice"] == {"before": 2027}
    check_birthdays(env, discord_module, at("2027-02-28"))                  # common year: 28 February
    assert "Today is **Bob" in fake_discord.posts(BOB_CHANNEL)[-1]["content"]
    with env.module.app.app_context():
        assert discord_module.next_birthday(datetime(2004, 2, 29).date(), datetime(2028, 1, 1).date()).day == 29


def test_birthday_ignored_without_date_channel_or_when_disabled(env, fake_discord, discord_module):
    env.update_user("alice", birthday="")
    env.update_user("bob", birthday="not a date")
    env.update_user("carol", birthday="1990-12-20")                         # no channel
    bind(env, ALICE_CHANNEL, "alice")
    bind(env, BOB_CHANNEL, "bob")
    assert check_birthdays(env, discord_module, at("2026-12-20")) == 0
    env.update_user("alice", birthday="1990-12-21")
    env.set_env("ENABLE_DISCORD", "false")
    assert check_birthdays(env, discord_module, at("2026-12-21")) == 0
    assert fake_discord.calls == []


def test_failed_birthday_reminder_is_tried_again_the_next_day(env, fake_discord, discord_module):
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    fake_discord.fail[f"/channels/{ALICE_CHANNEL}/messages"] = 403
    assert check_birthdays(env, discord_module, at("2026-12-05")) == 0
    assert env.discord()["channels"][ALICE_CHANNEL]["last_error"]
    del fake_discord.fail[f"/channels/{ALICE_CHANNEL}/messages"]
    assert check_birthdays(env, discord_module, at("2026-12-06")) == 1
    assert "in 14 days" in fake_discord.posts(ALICE_CHANNEL)[-1]["content"]
    assert "last_error" not in env.discord()["channels"][ALICE_CHANNEL]


def test_failed_birthday_alert_of_the_day_is_tried_again_an_hour_later(env, fake_discord, discord_module):
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    fake_discord.fail[f"/channels/{ALICE_CHANNEL}/messages"] = 502
    assert check_birthdays(env, discord_module, at("2026-12-20", 9)) == 0
    del fake_discord.fail[f"/channels/{ALICE_CHANNEL}/messages"]
    assert check_birthdays(env, discord_module, at("2026-12-20", 9).replace(minute=30)) == 0  # waits an hour
    assert check_birthdays(env, discord_module, at("2026-12-20", 10)) == 1
    assert check_birthdays(env, discord_module, at("2026-12-20", 11)) == 0                    # sent once
    assert "retry_at" not in env.discord()["birthdays_sent"][ALICE_CHANNEL]["alice"]


def test_channel_bound_later_the_same_day_gets_the_birthday_alert(env, fake_discord, discord_module):
    env.update_user("alice", birthday="1990-12-20")
    env.update_user("bob", birthday="1985-12-20")
    bind(env, BOB_CHANNEL, "bob")
    assert check_birthdays(env, discord_module, at("2026-12-20", 8)) == 1
    bind(env, ALICE_CHANNEL, "alice")
    assert check_birthdays(env, discord_module, at("2026-12-20", 15)) == 1
    assert "Today is **Alice" in fake_discord.posts(ALICE_CHANNEL)[0]["content"]


def test_birthday_days_setting_refuses_odd_digits(client, env, discord_module):
    login(client, "admin")
    for bad in ("²", "①", "٣", "1000"):
        assert is_redirect_to(client.post("/setup_discord/birthdays", data={"birthday_days": bad}), "/setup_discord")
    with env.module.app.app_context():
        assert discord_module.birthday_days() == 15


def test_birthday_alert_not_posted_again_when_it_cannot_be_recorded(env, fake_discord, discord_module, monkeypatch):
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    monkeypatch.setattr(discord_module, "_birthdays_posted", set())
    monkeypatch.setattr(discord_module, "_record_birthday", lambda *args: (_ for _ in ()).throw(OSError("disk full")))
    assert check_birthdays(env, discord_module, at("2026-12-20", 9)) == 1
    assert check_birthdays(env, discord_module, at("2026-12-20", 9).replace(minute=1)) == 0
    assert len(fake_discord.posts(ALICE_CHANNEL)) == 1



def test_corrected_birthday_gets_its_own_alerts(env, fake_discord, discord_module):
    """The reminder went out for the wrong date: once corrected, the new date gets its reminder
    (the alerts already posted, in discord.json and in this process, were for the former date)."""
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    assert check_birthdays(env, discord_module, at("2026-12-05")) == 1
    env.update_user("alice", birthday="1990-12-22")
    with env.module.app.app_context():
        discord_module.forget_birthday_alerts("alice")
    assert check_birthdays(env, discord_module, at("2026-12-07")) == 1
    assert "birthday is in 15 days (22 December)" in fake_discord.posts(ALICE_CHANNEL)[-1]["content"]

    # Changed back to the first date: its reminder was forgotten too, it goes out again
    env.update_user("alice", birthday="1990-12-20")
    with env.module.app.app_context():
        discord_module.forget_birthday_alerts("alice")
    assert check_birthdays(env, discord_module, at("2026-12-07", 10)) == 1
    assert "birthday is in 13 days (20 December)" in fake_discord.posts(ALICE_CHANNEL)[-1]["content"]


def test_alert_for_a_birthday_changed_meanwhile_is_not_recorded(env, fake_discord, discord_module, monkeypatch):
    """The birthday changes while its alert is being posted: that post was for the former date,
    recording it would hold back the alert of the new one."""
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    real_send = discord_module.send_to_channel

    def send_then_change(*args, **kwargs):
        result = real_send(*args, **kwargs)
        env.update_user("alice", birthday="1990-12-21")
        return result

    monkeypatch.setattr(discord_module, "send_to_channel", send_then_change)
    assert check_birthdays(env, discord_module, at("2026-12-20")) == 1
    assert env.discord()["birthdays_sent"].get(ALICE_CHANNEL, {}).get("alice", {}).get("day") is None
    monkeypatch.setattr(discord_module, "send_to_channel", real_send)
    assert check_birthdays(env, discord_module, at("2026-12-21")) == 1
    assert "Today is **Alice" in fake_discord.posts(ALICE_CHANNEL)[-1]["content"]

def test_unexpected_birthday_errors_are_not_shown(env, fake_discord, discord_module, monkeypatch):
    env.update_user("alice", birthday="1990-12-20")
    bind(env, ALICE_CHANNEL, "alice")
    def boom(*args):
        raise RuntimeError("https://discord.com/api/webhooks/1/secret-token")
    monkeypatch.setattr(discord_module, "send_to_channel", boom)
    check_birthdays(env, discord_module, at("2026-12-20", 9))
    assert "secret-token" not in json.dumps(env.discord())
