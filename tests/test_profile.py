"""Editing a name and birthday: by the user on the dashboard (/change_profile) and by the admin on /users."""
from datetime import date, timedelta

from smoke_helpers import flashes, is_redirect_to, login


def tomorrow():
    return (date.today() + timedelta(days=1)).isoformat()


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


def test_user_cannot_set_empty_name(client, env):
    login(client, "alice")
    client.post("/change_profile", data={"full_name": "   ", "birthday": "1990-05-17"})
    user = env.user("alice")
    assert user["full_name"] == "Alice Smith"
    assert user["birthday"] == "2000-01-01"


def test_user_cannot_set_invalid_or_future_birthday(client, env):
    login(client, "alice")
    for value in ("17/05/1990", "1990-02-30", tomorrow()):
        client.post("/change_profile", data={"full_name": "Other", "birthday": value})
        user = env.user("alice")
        assert user["full_name"] == "Alice Smith"
        assert user["birthday"] == "2000-01-01"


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


def test_admin_edit_rejects_invalid_birthday_or_empty_name(client, env):
    login(client, "admin")
    admin_edit(client, name="Robert", birthday=tomorrow())
    admin_edit(client, name=" ", birthday="1985-03-04")
    user = env.user("bob")
    assert user["full_name"] == "Bob Smith"
    assert user["birthday"] == "2000-01-01"


def test_non_admin_cannot_edit_users(client, env):
    login(client, "alice")
    admin_edit(client, birthday="1985-03-04")
    assert env.user("bob")["birthday"] == "2000-01-01"
