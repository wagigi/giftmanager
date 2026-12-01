"""Filters and sort order of the ideas shown on /table_view (query string parameters)."""
from datetime import datetime, timedelta

from idea_dates import DATE_FORMAT


BOUGHT_CHOICES = ('all', 'yes', 'no')
ADDED_PERIODS = {'7': 7, '30': 30, '90': 90, '365': 365}  # added=<days>: added during the last N days
ADDED_CHOICES = ('all',) + tuple(ADDED_PERIODS) + ('custom',)
SORT_CHOICES = ('list', 'newest', 'oldest')


def _parse_day(value):
    try:
        return datetime.strptime((value or '').strip(), '%Y-%m-%d').date()
    except ValueError:
        return None


def parse_table_filters(args, today=None):
    """Filters read from the query string (`args`: any mapping with .get). Unknown values fall back to
    the defaults (everything, list order); `from` / `to` are only read with added=custom, ignored
    when they are not YYYY-MM-DD dates and swapped when given the wrong way round. Returns a dict
    with the form values to show again (`bought`, `added`, `from`, `to`, `sort`), the date bounds
    (`from_date`, `to_date`, inclusive days or None) and `active` (some idea may be hidden)."""
    today = today or datetime.now().date()

    def choice(name, choices):
        value = args.get(name, '')
        return value if value in choices else choices[0]

    bought = choice('bought', BOUGHT_CHOICES)
    added = choice('added', ADDED_CHOICES)
    sort = choice('sort', SORT_CHOICES)

    from_date = to_date = None
    from_value = to_value = ''
    if added in ADDED_PERIODS:
        from_date = today - timedelta(days=ADDED_PERIODS[added])
    elif added == 'custom':
        from_date = _parse_day(args.get('from'))
        to_date = _parse_day(args.get('to'))
        if from_date and to_date and from_date > to_date:  # dates entered the wrong way round
            from_date, to_date = to_date, from_date
        from_value = from_date.isoformat() if from_date else ''
        to_value = to_date.isoformat() if to_date else ''

    return {
        'bought': bought,
        'added': added,
        'from': from_value,
        'to': to_value,
        'sort': sort,
        'from_date': from_date,
        'to_date': to_date,
        'active': bought != 'all' or from_date is not None or to_date is not None,
    }


def _added_at(idea):
    """date_added as a datetime, or None when missing or unreadable."""
    try:
        return datetime.strptime(idea.get('date_added') or '', DATE_FORMAT)
    except (TypeError, ValueError):
        return None


def _matches_dates(idea, filters):
    from_date, to_date = filters['from_date'], filters['to_date']
    if from_date is None and to_date is None:
        return True
    added = _added_at(idea)
    if added is None:
        return False
    # A date filled in at startup (date_added_unknown) only says the idea is at least that old: it can
    # satisfy an upper bound, never a lower one.
    if from_date is not None and (idea.get('date_added_unknown') or added.date() < from_date):
        return False
    if to_date is not None and added.date() > to_date:
        return False
    return True


def filter_ideas(ideas, filters, apply_bought=True):
    """Ideas matching the filters, in the same order. `apply_bought` is False for the viewer's own
    column: filtering it on the bought state would tell them which of their ideas were bought."""
    result = []
    for idea in ideas:
        if apply_bought and filters['bought'] != 'all':
            if bool(idea.get('bought_by')) != (filters['bought'] == 'yes'):
                continue
        if _matches_dates(idea, filters):
            result.append(idea)
    return result


def sort_ideas(ideas, sort):
    """Ideas in list order (unchanged), or by date added (newest or oldest first). The sort is stable
    and ideas without a readable date always come last."""
    if sort not in ('newest', 'oldest'):
        return list(ideas)
    dated = [idea for idea in ideas if _added_at(idea) is not None]
    undated = [idea for idea in ideas if _added_at(idea) is None]
    dated.sort(key=_added_at, reverse=(sort == 'newest'))
    return dated + undated
