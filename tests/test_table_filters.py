"""Filters and sort order of /table_view (bought yes/no, date added, newest/oldest)."""
import sys
from datetime import date

import pytest

from smoke_helpers import login


TODAY = date(2026, 3, 1)


@pytest.fixture
def filters_module(env):
    return sys.modules["idea_filters"]


def idea(idea_id, added, bought_by=None, **extra):
    return dict({"gift_idea_id": idea_id, "date_added": added, "bought_by": bought_by}, **extra)


def ids(ideas):
    return [i["gift_idea_id"] for i in ideas]


# Pure helpers ---------------------------------------------------------------------

def test_parse_defaults_and_invalid_values(filters_module):
    for args in ({}, {"bought": "maybe", "added": "12", "sort": "random", "from": "2026-01-01"}):
        f = filters_module.parse_table_filters(args, today=TODAY)
        assert (f["bought"], f["added"], f["sort"]) == ("all", "all", "list")
        assert f["from_date"] is None and f["to_date"] is None
        assert not f["active"]


def test_parse_periods_and_custom_dates(filters_module):
    f = filters_module.parse_table_filters({"added": "30"}, today=TODAY)
    assert f["from_date"] == date(2026, 1, 30) and f["to_date"] is None and f["active"]

    f = filters_module.parse_table_filters({"added": "custom", "from": "2026-01-05", "to": "nope"}, today=TODAY)
    assert f["from_date"] == date(2026, 1, 5) and f["to_date"] is None
    assert (f["from"], f["to"]) == ("2026-01-05", "")

    f = filters_module.parse_table_filters({"added": "custom"}, today=TODAY)
    assert not f["active"]

    f = filters_module.parse_table_filters({"added": "custom", "from": "2026-02-10", "to": "2026-01-05"}, today=TODAY)
    assert (f["from_date"], f["to_date"]) == (date(2026, 1, 5), date(2026, 2, 10))
    assert (f["from"], f["to"]) == ("2026-01-05", "2026-02-10")


def test_filter_bought(filters_module):
    ideas = [idea(1, "2026-01-01 10:00:00", "bob"), idea(2, "2026-01-01 10:00:00"), idea(3, "2026-01-01 10:00:00", "")]
    parse = filters_module.parse_table_filters
    assert ids(filters_module.filter_ideas(ideas, parse({"bought": "yes"}))) == [1]
    assert ids(filters_module.filter_ideas(ideas, parse({"bought": "no"}))) == [2, 3]
    assert ids(filters_module.filter_ideas(ideas, parse({"bought": "no"}), apply_bought=False)) == [1, 2, 3]


def test_filter_dates_with_unknown_and_missing_dates(filters_module):
    ideas = [
        idea(1, "2026-02-25 10:00:00"),
        idea(2, "2026-01-10 10:00:00"),
        idea(3, "2026-02-27 10:00:00", date_added_unknown=True),  # added at least that long ago
        idea(4, ""),
        idea(5, "garbage"),
    ]
    parse = lambda args: filters_module.parse_table_filters(args, today=TODAY)
    assert ids(filters_module.filter_ideas(ideas, parse({"added": "7"}))) == [1]
    assert ids(filters_module.filter_ideas(ideas, parse({"added": "custom", "to": "2026-02-27"}))) == [1, 2, 3]
    assert ids(filters_module.filter_ideas(ideas, parse({"added": "custom", "from": "2026-01-10",
                                                         "to": "2026-01-10"}))) == [2]
    assert ids(filters_module.filter_ideas(ideas, parse({}))) == [1, 2, 3, 4, 5]


def test_sort_by_date_is_stable_and_keeps_undated_last(filters_module):
    ideas = [
        idea(1, ""),
        idea(2, "2026-01-10 10:00:00"),
        idea(3, "2026-02-01 10:00:00"),
        idea(4, "2026-01-10 10:00:00"),
    ]
    assert ids(filters_module.sort_ideas(ideas, "newest")) == [3, 2, 4, 1]
    assert ids(filters_module.sort_ideas(ideas, "oldest")) == [2, 4, 3, 1]
    assert ids(filters_module.sort_ideas(ideas, "list")) == [1, 2, 3, 4]


# Route ----------------------------------------------------------------------------

def test_table_view_bought_filter(client):
    """admin (no family) sees alice's column: idea 2 is the only bought one."""
    login(client, "admin")
    page = client.get("/table_view?bought=yes").get_data(as_text=True)
    assert "Secret telescope" in page
    assert "Alice own idea" not in page and "Bob own idea" not in page

    page = client.get("/table_view?bought=no").get_data(as_text=True)
    assert "Secret telescope" not in page
    assert "Alice own idea" in page and "Bob own idea" in page


def test_table_view_bought_filter_never_applies_to_own_column(client, env):
    """Surprise rule: filtering her own column on the bought state would tell alice
    which of her ideas were bought, so it shows the same ideas whatever the filter, with a note."""
    env.update_idea(5, bought_by="bob", date_bought="2026-01-02 10:00:00")  # her own idea, bought by bob
    login(client, "alice")
    client.get("/set_language/en")
    for value in ("yes", "no"):
        page = client.get(f"/table_view?bought={value}").get_data(as_text=True)
        assert "Alice own idea" in page and "Alice second idea" in page
        assert "Secret telescope" not in page
        assert "The bought filter does not apply to your own list" in page
    assert "The bought filter does not apply" not in client.get("/table_view").get_data(as_text=True)


def test_table_view_sort_and_date_range(client, env):
    env.update_idea(1, date_added="2026-01-03 10:00:00")
    env.update_idea(5, date_added="2026-01-05 10:00:00")
    login(client, "alice")
    client.get("/set_language/en")

    page = client.get("/table_view?sort=newest").get_data(as_text=True)
    assert page.index("Alice second idea") < page.index("Alice own idea")
    page = client.get("/table_view?sort=oldest").get_data(as_text=True)
    assert page.index("Alice own idea") < page.index("Alice second idea")

    page = client.get("/table_view?added=custom&from=2026-01-04&to=2026-01-31").get_data(as_text=True)
    assert "Alice second idea" in page and "Alice own idea" not in page
    assert "Bob own idea" not in page  # added on 2026-01-01
    assert "No matching ideas" in page
    assert 'value="2026-01-04"' in page


def test_table_view_invalid_parameters_show_default_page(client):
    login(client, "admin")
    client.get("/set_language/en")
    default = client.get("/table_view").get_data(as_text=True)
    page = client.get("/table_view?bought=x&added=y&sort=z&from=bad").get_data(as_text=True)
    assert page == default
    assert "No matching ideas" not in page


def test_table_view_links_to_lists_and_ideas(client):
    """Names open the person's list, ideas open it scrolled to the idea (#idea-<id>).
    The viewer's own column goes to /my_ideas, which only holds the ideas they added."""
    login(client, "alice")
    page = client.get("/table_view").get_data(as_text=True)
    assert 'href="/user_gift_ideas/bob"' in page
    assert 'href="/user_gift_ideas/bob#idea-3"' in page
    assert 'href="/my_ideas"' in page
    assert 'href="/my_ideas#idea-1"' in page and 'href="/my_ideas#idea-5"' in page
    assert "#idea-2\"" not in page  # bob's secret idea for alice stays hidden

    assert 'id="idea-1"' in client.get("/my_ideas").get_data(as_text=True)
    assert 'id="idea-3"' in client.get("/user_gift_ideas/bob").get_data(as_text=True)


def test_table_view_name_links_only_to_reachable_lists(client, env):
    """A list without any idea redirects to /noidea unless its budget block is shown,
    so its name is not a link then. A filter hiding every idea keeps the link."""
    env.write_ideas([i for i in env.ideas() if i["user_id"] != "bob"])
    login(client, "alice")
    assert 'href="/user_gift_ideas/bob"' in client.get("/table_view").get_data(as_text=True)  # budget block
    assert 'href="/user_gift_ideas/bob"' in client.get("/table_view?added=7").get_data(as_text=True)

    env.set_env("ENABLE_BUDGET", "false")
    page = client.get("/table_view").get_data(as_text=True)
    assert 'href="/user_gift_ideas/bob"' not in page and "Bob" in page
    assert 'href="/my_ideas"' in page  # alice still has ideas
