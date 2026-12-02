"""Editing a name and birthday: by the user on the dashboard (/change_profile) and by the admin on /users."""
from datetime import date, timedelta

from smoke_helpers import flashes, is_redirect_to, login


def in_two_days():
    # The day after the server's today is accepted (the user may be in a later time zone)
    return (date.today() + timedelta(days=2)).isoformat()


# /change_profile -----------------------------------------------------------------

def test_dashboard_shows_profile_form_prefilled(client):
    login(client, "alice")
    page = client.get("/dashboard").get_data(as_text=True)
    assert 'action="/change_profile"' in page
    assert 'value="Alice Smith"' in page
    assert 'value="2000-01-01"' in page


def test_user_changes_name_and_birthday(client, env):
    login(client, "alice")
    response = client.post("/change_profile", data={"full_name": "  Alice Martin ", "birthday": "1990-05-17"})
    assert is_redirect_to(response, "/dashboard")
    user = env.user("alice")
    assert user["full_name"] == "Alice Martin"
    assert user["birthday"] == "1990-05-17"
    assert ("profile", "Profil mis à jour.") in flashes(client)


def test_user_can_clear_birthday(client, env):
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "Alice Smith", "birthday": ""})
    assert env.user("alice")["birthday"] == ""


def test_empty_name_keeps_stored_name(client, env):
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "   ", "birthday": "1990-05-17"})
    user = env.user("alice")
    assert user["full_name"] == "Alice Smith"
    assert user["birthday"] == "1990-05-17"


def test_account_without_name_can_still_set_birthday(client, env):
    """An account created through OIDC may have no name: the username stands in for it."""
    env.update_user("alice", full_name=None)
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "", "birthday": "1990-05-17"})
    user = env.user("alice")
    assert user["full_name"] == "alice"
    assert user["birthday"] == "1990-05-17"


def test_non_text_stored_birthday_does_not_break_the_form(client, env):
    env.update_user("alice", birthday=1990)
    login(client, "alice")
    response = client.post("/change_profile", data={"full_name": "Alice Smith", "birthday": "1990-05-17"})
    assert is_redirect_to(response, "/dashboard")
    assert env.user("alice")["birthday"] == "1990-05-17"


def test_user_cannot_set_invalid_or_future_birthday(client, env):
    login(client, "alice")
    for value in ("17/05/1990", "1990-02-30", in_two_days()):
        client.post("/change_profile", data={"full_name": "Other", "birthday": value})
        user = env.user("alice")
        assert user["full_name"] == "Alice Smith"
        assert user["birthday"] == "2000-01-01"


def test_tomorrow_is_accepted_for_time_zones(client, env):
    login(client, "alice")
    tomorrow = (date.today() + timedelta(days=1)).isoformat()
    client.post("/change_profile", data={"full_name": "Alice Smith", "birthday": tomorrow})
    assert env.user("alice")["birthday"] == tomorrow


def test_unreadable_stored_birthday_is_kept_when_field_left_empty(client, env):
    """The date input cannot show '12/05/1990': it posts it back empty, which must not erase it."""
    env.update_user("alice", birthday="12/05/1990")
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "Alice Martin", "birthday": ""})
    user = env.user("alice")
    assert user["full_name"] == "Alice Martin"
    assert user["birthday"] == "12/05/1990"
    client.post("/change_profile", data={"full_name": "Alice Martin", "birthday": "1990-05-12"})
    assert env.user("alice")["birthday"] == "1990-05-12"


def test_stored_birthday_sent_back_unchanged_is_kept_even_if_refused_now(client, env):
    env.update_user("alice", birthday=in_two_days())
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "Alice Martin", "birthday": in_two_days()})
    user = env.user("alice")
    assert user["full_name"] == "Alice Martin"
    assert user["birthday"] == in_two_days()


def test_missing_birthday_field_keeps_stored_birthday(client, env):
    """A page from an older version posts no birthday field: it must not erase the birthday."""
    env.write_discord(discord_state_with_alerts())
    login(client, "admin")
    client.post("/users", data={"username": "alice", "name": "Alice Martin", "email": "", "password": "", "avatar": ""})
    assert env.user("alice")["birthday"] == "2000-01-01"
    assert env.discord()["birthdays_sent"] == discord_state_with_alerts()["birthdays_sent"]


def discord_state_with_alerts():
    return {"channels": {}, "queue": [], "commands": {},
            "birthdays_sent": {"111": {"alice": {"before": 2026, "day": 2026}, "bob": {"before": 2026}}}}


def test_changing_birthday_resets_its_discord_alerts(client, env):
    env.write_discord(discord_state_with_alerts())
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "Alice Smith", "birthday": "1990-05-17"})
    assert env.discord()["birthdays_sent"] == {"111": {"bob": {"before": 2026}}}


def test_keeping_birthday_keeps_its_discord_alerts(client, env):
    env.write_discord(discord_state_with_alerts())
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "Alice Martin", "birthday": "2000-01-01"})
    assert env.discord()["birthdays_sent"] == discord_state_with_alerts()["birthdays_sent"]


def test_account_without_birthday_keeps_discord_alerts(client, env):
    env.update_user("alice", birthday=None)
    env.write_discord(discord_state_with_alerts())
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "Alice Martin", "birthday": ""})
    assert env.discord()["birthdays_sent"] == discord_state_with_alerts()["birthdays_sent"]


def test_guest_cannot_change_profile(client, env):
    login(client, "guest_smith")
    client.post("/change_profile", data={"full_name": "Hacked", "birthday": "1990-05-17"})
    assert env.user("guest_smith")["full_name"] == "Smith Guest"


def test_anonymous_cannot_change_profile(client):
    response = client.post("/change_profile", data={"full_name": "X", "birthday": ""})
    assert is_redirect_to(response, "/login")


# /users (admin) --------------------------------------------------------------------

def admin_edit(client, **fields):
    data = {"username": "bob", "name": "Bob Smith", "email": "bob@example.com",
            "password": "", "avatar": "icons/avatar1.png", "birthday": "2000-01-01"}
    data.update(fields)
    return client.post("/users", data=data)


def test_admin_users_page_shows_birthday_field(client):
    login(client, "admin")
    page = client.get("/users").get_data(as_text=True)
    assert 'name="birthday"' in page
    assert 'value="2000-01-01"' in page


def test_admin_changes_birthday_and_name(client, env):
    login(client, "admin")
    admin_edit(client, name="Robert Smith", birthday="1985-03-04")
    user = env.user("bob")
    assert user["full_name"] == "Robert Smith"
    assert user["birthday"] == "1985-03-04"


def test_admin_edit_rejects_invalid_birthday(client, env):
    login(client, "admin")
    admin_edit(client, name="Robert", birthday=in_two_days())
    user = env.user("bob")
    assert user["full_name"] == "Bob Smith"
    assert user["birthday"] == "2000-01-01"


def test_admin_edit_with_empty_name_keeps_it_and_saves_the_rest(client, env):
    login(client, "admin")
    admin_edit(client, name=" ", birthday="1985-03-04", email="new@example.com")
    user = env.user("bob")
    assert user["full_name"] == "Bob Smith"
    assert user["birthday"] == "1985-03-04"
    assert user["email"] == "new@example.com"


def test_admin_birthday_change_resets_discord_alerts(client, env):
    env.write_discord(discord_state_with_alerts())
    login(client, "admin")
    admin_edit(client, birthday="1985-03-04")
    assert env.discord()["birthdays_sent"] == {"111": {"alice": {"before": 2026, "day": 2026}}}


def test_admin_other_actions_keep_discord_alerts(client, env):
    env.write_discord(discord_state_with_alerts())
    login(client, "admin")
    client.post("/users", data={"username": "bob", "toggle_admin": "1"})
    assert env.discord()["birthdays_sent"] == discord_state_with_alerts()["birthdays_sent"]


def test_admin_keeps_unreadable_birthday_when_field_left_empty(client, env):
    env.update_user("bob", birthday="1985/3/4")
    login(client, "admin")
    admin_edit(client, birthday="")
    assert env.user("bob")["birthday"] == "1985/3/4"


def test_non_admin_cannot_edit_users(client, env):
    login(client, "alice")
    admin_edit(client, birthday="1985-03-04")
    assert env.user("bob")["birthday"] == "2000-01-01"
