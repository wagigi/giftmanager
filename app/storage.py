"""Flat JSON storage: users.json, ideas.json and budgets.json, read and rewritten in full."""
import json
from datetime import date, datetime, timedelta
from flask import current_app


def load_gift_ideas():
    with open(current_app.config['IDEAS_FILE'], 'r') as file:
        return json.load(file)

def save_gift_ideas(gift_ideas):
    with open(current_app.config['IDEAS_FILE'], 'w') as file:
        json.dump(gift_ideas, file, indent=4)

def load_budgets():
    with open(current_app.config['BUDGETS_FILE'], 'r') as file:
        budgets = json.load(file)
    budgets.setdefault('recipients', {})
    budgets.setdefault('settlements', [])
    return budgets

def save_budgets(budgets):
    with open(current_app.config['BUDGETS_FILE'], 'w') as file:
        json.dump(budgets, file, indent=4)

def load_users():
    with open(current_app.config['USERS_FILE'], 'r') as file:
        return json.load(file)

def save_users(users):
    with open(current_app.config['USERS_FILE'], 'w') as file:
        json.dump(users, file, indent=4)


def get_user_email_by_username(username):
    # Use the helper function to load users
    users = load_users()

    # Find the user by username
    user = next((u for u in users if u['username'] == username), None)
    return user.get('email') if user else None


def find_idea_by_id(ideas, idea_id):
    # Iterate through the list of ideas
    for idea in ideas:
        # If the gift_idea_id matches, return the idea
        if idea['gift_idea_id'] == idea_id:
            return idea
    # Return None if no matching idea is found
    return None


def get_full_name(username):
    users = load_users()  # Load the users from the JSON file
    for user in users:
        if user['username'] == username:
            return user.get('full_name') or username  # Return the full name or fallback to username
    return username  # If no match found, return the username itself


def normalize_birthday(text):
    """A birthday typed in a form as YYYY-MM-DD ('' when left empty), or None when it is not a
    real past date (the format the date inputs send and the Discord birthday alerts read)."""
    text = (text or '').strip()
    if not text:
        return ''
    try:
        day = datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None
    # One day of slack: the user's day may already have started when it is not yet the server's
    return day.isoformat() if day <= date.today() + timedelta(days=1) else None


def submitted_name(user, submitted):
    """The name to save from a profile form: an empty one keeps the stored name (the username when
    there is none, as for an account created through OIDC without a name), so it never blocks the
    other changes of the form."""
    return (submitted or '').strip() or (user.get('full_name') or '').strip() or user['username']


def submitted_birthday(stored, submitted):
    """The birthday to save from a profile form, or None when the submitted one is invalid.
    The stored value is kept when the field is missing (page from an older version), when it is sent
    back unchanged (even a date the checks would now refuse), and when it comes back empty because
    the date input cannot show it (written before birthdays were checked): never erased unnoticed."""
    stored = '' if stored is None else str(stored)  # None means invalid: no birthday is ''
    if submitted is None or submitted.strip() == stored.strip():
        return stored
    birthday = normalize_birthday(submitted)
    stored = stored.strip()
    if birthday == '' and stored and normalize_birthday(stored) != stored:
        return stored
    return birthday
