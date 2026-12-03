from flask import Flask, abort, render_template, request, redirect, url_for, session, flash, make_response, get_flashed_messages, request, jsonify, send_from_directory, g
from datetime import datetime, timedelta
from authlib.integrations.flask_client import OAuth
import json, secrets
import re
import os
import uuid
import random
from pathlib import Path
from dotenv import load_dotenv, set_key, dotenv_values
from PIL import Image, ImageOps, UnidentifiedImageError
from flask_babel import Babel, _, ngettext, lazy_gettext as _l, get_locale as current_babel_locale, force_locale

from config import DATA_DIR, dotenv_path, read_env_variable, set_env_variable, SUPPORTED_LANGUAGES
from storage import load_users, save_users, load_gift_ideas, save_gift_ideas, find_idea_by_id, get_full_name, load_budgets, save_budgets, submitted_birthday, submitted_name
from auth import ph, password_hash, verify_password, login_required, admin_required, guest_allowed
from visibility import get_visible_users, get_visible_groups, can_view_list, can_modify_idea
from mailer import send_email_to_buyer_via_mailjet
from avatars import UPLOADED_AVATAR_PREFIX, AVATAR_SIZE, avatar_url, delete_uploaded_avatar
from og_image import fetch_og_image
from cleanup import DEFAULT_DELETE_DAYS, delete_gift_ideas, delete_old_gift_ideas, get_delete_days, parse_delete_days
from currency import get_currency_symbol, get_currency_position, format_currency
from sharing import generate_share_token, generate_share_url, link_sharing_enabled, find_share_link
from idea_dates import migrate_ideas_file, idea_age
from idea_filters import parse_table_filters, filter_ideas, sort_ideas
from budget import (ALL_SCOPE, budget_enabled, can_see_budget, parse_amount, to_cents, format_cents, recipient_entry,
                    recipient_split, budget_summary, scope_transfers, user_scopes, close_scope, add_settlement, add_expense,
                    find_idea_expense, record_idea_purchase, remove_idea_purchase, detach_ideas, empty_budgets,
                    member_scopes, entry_scope, can_close_scope, retire_user, person_names)
import discord_bot

app = Flask(__name__)

def get_locale():
    if session.get('lang') in SUPPORTED_LANGUAGES:
        return session['lang']
    return request.accept_languages.best_match(list(SUPPORTED_LANGUAGES))

app.config['SECRET_KEY'] = os.getenv("SECRET_KEY")
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'  # Set SameSite attribute to Strict
app.config['BABEL_DEFAULT_LOCALE'] = 'fr' # Set default locale to French
app.config['DATA'] = DATA_DIR
app.config['IDEAS_FILE'] = Path(DATA_DIR, 'ideas.json')
app.config['USERS_FILE'] = Path(DATA_DIR, 'users.json')
app.config['BUDGETS_FILE'] = Path(DATA_DIR, 'budgets.json')
app.config['DISCORD_FILE'] = Path(DATA_DIR, 'discord.json')
app.config['AVATARS_DIR'] = Path(DATA_DIR, 'avatars')  # Uploaded profile pictures
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024  # Reject request bodies (uploads) over 10 MB
babel = Babel(app, locale_selector=get_locale) # Initialize Flask-Babel

# Flash categories of the "my budget for everyone" form, shown next to it on the dashboard
BUDGET_ALL_FLASHES = ('budget-success', 'budget-danger')

migrate_ideas_file(app.config['IDEAS_FILE'])  # Fill in the dates older versions did not record

@app.before_request
def start_discord_worker():
    # Background thread posting the queued Discord alerts (one per process: gunicorn runs a single worker)
    discord_bot.ensure_worker(app)

@app.context_processor
def inject_languages():
    return {'supported_languages': SUPPORTED_LANGUAGES, 'current_locale': str(current_babel_locale())}

@app.context_processor
def inject_is_guest():
    # Set by login_required: hides links to pages refused to guests
    return {'is_guest': g.get('is_guest', False)}

@app.route('/set_language/<lang_code>')
def set_language(lang_code):
    if lang_code in SUPPORTED_LANGUAGES:
        session['lang'] = lang_code
    return redirect(request.referrer or url_for('index'))


@app.route('/manifest.json')
def manifest():
    return send_from_directory('static', 'manifest.json')

@app.route('/sw.js')
def service_worker():
    response = make_response(send_from_directory('static', 'sw.js'))
    response.headers['Cache-Control'] = 'no-cache'
    return response

@app.route('/favicon.ico')
def favicon():
    # Redirect to an external URL where your PNG favicon is hosted
    return redirect("https://r2.icbest.ca/favicon-32x32.png")


@app.route('/change_email', methods=['POST'])
@login_required
def change_email():
    # Load users from JSON
    users = load_users()

    # Get the new email from the form
    new_email = request.form['new_email']

    # Update the user's email in the loaded data
    for user in users:
        if user['username'] == session['username']:
            user['email'] = new_email
            break
    else:
        flash(_('User not found.'), 'danger')
        return redirect(url_for('dashboard'))

    # Save the updated data back to the JSON file
    save_users(users)

    flash(_('Email updated successfully.'), 'success')
    return redirect(url_for('dashboard'))


@app.route('/change_profile', methods=['POST'])
@login_required
def change_profile():
    """Name and birthday shown on the dashboard (the birthday also drives the Discord alerts)."""
    users = load_users()
    user = next((u for u in users if u['username'] == session['username']), None)
    if not user:
        flash(_('User not found.'), 'profile')
        return redirect(url_for('dashboard'))

    full_name = submitted_name(user, request.form.get('full_name'))
    birthday = submitted_birthday(user.get('birthday'), request.form.get('birthday'))
    if birthday is None:
        flash(_('Invalid birthday.'), 'profile')
        return redirect(url_for('dashboard'))

    birthday_changed = birthday != (user.get('birthday') or '')
    user['full_name'] = full_name
    user['birthday'] = birthday
    save_users(users)
    if birthday_changed:
        discord_bot.forget_birthday_alerts(user['username'])
    flash(_('Profile updated.'), 'profile')
    return redirect(url_for('dashboard'))


@app.route('/avatars/<filename>')
@login_required
@guest_allowed
def uploaded_avatar(filename):
    # Profile pictures are personal data: only serve them to existing accounts
    # (a session may outlive a deleted user)
    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    if not current_user:
        session.clear()
        return redirect(url_for('login'))

    # ...and only to people who can see their owner on the dashboard (same group).
    # 404 rather than 403 so the existence of the file is not disclosed.
    owner = next((user for user in users if user.get('avatar') == UPLOADED_AVATAR_PREFIX + filename), None)
    if not owner or (owner is not current_user and owner not in get_visible_users(current_user, users)):
        abort(404)

    response = send_from_directory(app.config['AVATARS_DIR'], filename, max_age=86400)
    # Browser cache only: never let a shared cache (reverse proxy, CDN) store them
    response.cache_control.public = False
    response.cache_control.private = True
    return response

@app.route('/change_avatar', methods=['POST'])
@login_required
def change_avatar():
    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    if not current_user:
        flash(_('User not found.'), 'profile')
        return redirect(url_for('dashboard'))

    old_avatar = current_user.get('avatar')

    if 'remove_avatar' in request.form:
        current_user['avatar'] = 'icons/avatar1.png'
        save_users(users)
        delete_uploaded_avatar(old_avatar)
        flash(_('Profile picture removed.'), 'profile')
        return redirect(url_for('dashboard'))

    file = request.files.get('avatar_file')
    if not file or not file.filename:
        flash(_('Please choose an image.'), 'profile')
        return redirect(url_for('dashboard'))

    # Re-encode the image with Pillow: validates it is a real image, strips metadata
    # and prevents serving arbitrary uploaded content.
    try:
        image = Image.open(file.stream)
        image = ImageOps.exif_transpose(image)
        image = ImageOps.fit(image.convert('RGB'), (AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        flash(_('Invalid image file.'), 'profile')
        return redirect(url_for('dashboard'))

    app.config['AVATARS_DIR'].mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}.jpg"
    image.save(Path(app.config['AVATARS_DIR'], filename), 'JPEG', quality=90)

    current_user['avatar'] = UPLOADED_AVATAR_PREFIX + filename
    save_users(users)
    delete_uploaded_avatar(old_avatar)

    flash(_('Profile picture updated.'), 'profile')
    return redirect(url_for('dashboard'))

@app.errorhandler(413)
def request_too_large(error):
    flash(_('File is too large (max 10 MB).'), 'profile')
    return redirect(request.referrer or url_for('dashboard'))


@app.context_processor
def utility_processor():
    return dict(
        get_full_name=get_full_name, 
        format_currency=format_currency,
        get_currency_symbol=get_currency_symbol,
        get_currency_position=get_currency_position,
        generate_share_url=generate_share_url,
        avatar_url=avatar_url,
        idea_age=idea_age,
        format_money=lambda cents: format_currency(format_cents(cents)),
        to_cents=to_cents,
        format_cents=format_cents
    )


#OIDC SUPPORT
# The OAuth client is registered once, at startup: changing these keys needs a restart
OIDC_STARTUP_SETTINGS = {key: os.getenv(key) or '' for key in ("OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET", "OIDC_SERVER_METADATA_URL")}
oauth = OAuth(app)
oauth.register(
    name="keycloak",
    client_id=os.getenv("OIDC_CLIENT_ID"),
    client_secret=os.getenv("OIDC_CLIENT_SECRET"),
    server_metadata_url=os.getenv("OIDC_SERVER_METADATA_URL"),
    client_kwargs={"scope": "openid profile email phone"},
)

@app.route('/login_oidc')
def login_oidc():
    # Determine the scheme from headers (in case behind reverse proxy)
    forwarded_proto = request.headers.get('X-Forwarded-Proto', request.scheme)
    scheme = forwarded_proto.split(',')[0].strip()  # Handle multi-value headers

    # Generate external HTTPS redirect_uri manually
    redirect_uri = url_for("auth", _external=True, _scheme=scheme)

    # Create nonce and state
    nonce = secrets.token_urlsafe(16)
    state = secrets.token_urlsafe(16)

    # Store in session
    session["nonce"] = nonce
    session["state"] = state

    # Perform OIDC authorization redirect
    return oauth.keycloak.authorize_redirect(redirect_uri, nonce=nonce, state=state)

@app.route("/auth")
def auth():
    """Handle OIDC authentication and user lookup."""
    # Verify state parameter to prevent CSRF
    state = request.args.get("state")
    saved_state = session.pop("state", None)
    if state != saved_state:
        flash(_("Authorization failed: invalid state."), "login_error")
        return redirect(url_for("login"))
    
    try:
        # Retrieve the access token from OIDC provider
        token = oauth.keycloak.authorize_access_token()
    except Exception as e:
        flash(_("OIDC authorization failed."), "login_error")
        return redirect(url_for("login"))
    
    # Pop nonce from session after use
    nonce = session.pop("nonce", None)
    
    try:
        # Parse ID token and retrieve user info
        user_info = oauth.keycloak.parse_id_token(token, nonce=nonce)
    except Exception as e:
        flash(_("Failed to parse user information."), "login_error")
        return redirect(url_for("login"))
    
    # Retrieve fields dynamically from the environment
    primary_oidc_field = read_env_variable("PRIMARY_OIDC_FIELD", "").lower()
    secondary_oidc_field = read_env_variable("SECONDARY_OIDC_FIELD", "").lower()
    primary_db_field = read_env_variable("PRIMARY_DB_FIELD", "").lower()
    secondary_db_field = read_env_variable("SECONDARY_DB_FIELD", "").lower()

    # Get field values from OIDC user info
    primary_oidc_value = user_info.get(primary_oidc_field)
    secondary_oidc_value = user_info.get(secondary_oidc_field)

    # Load users from the JSON file
    users = load_users()

    def lowered(value):
        # Fields may be missing, null or not strings (on either side)
        return str(value).lower() if value is not None else ""

    # Find user in the database based on OIDC fields (shared lists cannot log in, as on /login, and
    # guests only through /guest_login)
    accounts = [user for user in users if not user.get("shared_list") and not user.get("guest")]
    user_in_db = None
    if primary_oidc_value:
        user_in_db = next(
            (user for user in accounts if lowered(user.get(primary_db_field)) == lowered(primary_oidc_value)),
            None
        )
    if not user_in_db and secondary_oidc_value:
        user_in_db = next(
            (user for user in accounts if lowered(user.get(secondary_db_field)) == lowered(secondary_oidc_value)),
            None
        )

    if user_in_db:
        # Log in the user by setting the session
        session["username"] = user_in_db["username"]
        session.pop('setupenv_allowed', None)  # logging in closes the setup wizard, as /login does
        flash(_("Login successful with OIDC!"), "login_success")
        return redirect(url_for("dashboard"))
    
    # Handle auto-registration if enabled
    if read_env_variable("ENABLE_AUTO_REGISTRATION", "false").lower() == "true":
        # The new account is named after preferred_username. Never create a duplicate username:
        # the session would then be logged in as the existing account.
        new_username = user_info.get("preferred_username")
        if not isinstance(new_username, str) or not new_username.strip():
            flash(_("Cannot create your account: the identity provider did not send a username."), "login_error")
            return redirect(url_for("login"))
        new_username = new_username.strip()
        if any(lowered(user.get("username")) == new_username.lower() for user in users):
            flash(_('Cannot create your account: the username "%(username)s" is already taken. '
                    'Contact an administrator.', username=new_username), "login_error")
            return redirect(url_for("login"))

        # Create a new user profile
        new_user = {
            "username": new_username,
            "email": user_info.get("email"),
            "full_name": user_info.get("name"),
            "admin": False,
        }
        users.append(new_user)
        save_users(users)  # Save the updated users list
        session["username"] = new_user["username"]
        session.pop('setupenv_allowed', None)
        
        flash(_("New profile created. Please complete your profile setup."), "info")
        return redirect(url_for("setup_profile"))  # Redirect to profile setup page

    flash(_("User not found and auto-registration is disabled."), "login_error")
    return redirect(url_for("login"))
    

@app.route("/setup_profile", methods=["GET", "POST"])
def setup_profile():
    """Route to handle profile setup after OIDC login."""
    # Load users from JSON
    users = load_users()

    # Retrieve the logged-in username from the session
    username = session.get("username")
    
    # Find the user in `users.json`
    user = next((u for u in users if u["username"] == username), None)
    
    if not user:
        flash(_("User not found."), "danger")
        return redirect(url_for("login"))

    # Redirect if the avatar URL is already set
    if user.get("avatar"):
        flash(_("Profile setup not required. Avatar already set."), "info")
        return redirect(url_for("dashboard"))
    
    # Check if default login is enabled
    enable_default_login = read_env_variable("ENABLE_DEFAULT_LOGIN", "true").lower() == "true"

    if request.method == "POST":
        # Handle form submission to update profile details
        password = request.form.get("password")
        if enable_default_login and password:
            user["password"] = password_hash(password)

        user["birthday"] = request.form["birthday"]
        user["avatar"] = request.form["avatar"]
        
        # Update full name if provided
        user["full_name"] = request.form.get("full_name", user.get("full_name"))
        
        # Save the updated user list to `users.json`
        save_users(users)
        
        flash(_("Profile setup complete!"), "success")
        return redirect(url_for("dashboard"))

    # Prefill data for the user (including OIDC data)
    oidc_user_info = {
        "full_name": user.get("full_name", ""),
        "email": user.get("email", "")
    }

    return render_template("setup_profile.html", user=user, oidc_user_info=oidc_user_info, enable_default_login=enable_default_login)

#OIDC END

@app.route('/')
def index():
    if os.getenv("SECRET_KEY") in [None, '']:
        return redirect(url_for('need_restart'))

    # Redirect logged-in users to the dashboard
    if 'username' in session:
        return redirect(url_for('dashboard'))

    try:
        # Load users from the JSON file
        users = load_users()

        # Redirect to setup if there are no users
        if not users:
            return redirect(url_for('setup'))
    except (json.JSONDecodeError, FileNotFoundError) as e:
        # Handle errors and redirect to setup if user file is missing or corrupted
        flash(_("Error reading users.json: %(error)s", error=e), 'danger')
        return redirect(url_for('setup'))

    # Redirect to login if no session exists and setup is complete
    return redirect(url_for('login'))


@app.route('/login', methods=['GET', 'POST'])
def login():
    # Leaving the setup wizard without submitting /setupenv closes it (it is unauthenticated)
    session.pop('setupenv_allowed', None)
    guests_exist_flag = guests_exist()
    enable_default_login = read_env_variable('ENABLE_DEFAULT_LOGIN', 'true').lower() == 'true'
    enable_self_registration = read_env_variable('ENABLE_SELF_REGISTRATION', 'false').lower() == 'true'


    # For GET requests, render the login page
    # OIDC is enabled when the OAuth client was registered with a client ID at startup
    # (changing OIDC_CLIENT_ID in .env needs a restart)
    oidc_enabled = bool(OIDC_STARTUP_SETTINGS["OIDC_CLIENT_ID"])
    login_message = read_env_variable("LOGIN_PAGE_MESSAGE") or _l("No account? Contact a family member to create an account.")
    # If default login is disabled, render an OIDC-only login page
    if not enable_default_login:
        return render_template("oidc_only.html", guests_exist=guests_exist_flag)

    if request.method == 'POST':
        input_username = request.form['username'].lower()  # Ensure case-insensitivity
        password = request.form['password']

        try:
            # Load users from the JSON file
            users = load_users()

            # Authenticate user
            for user in users:
                if user['username'].lower() == input_username:
                    if user.get('shared_list', False):
                        flash(_('User does not exist'), 'login_error')
                        return render_template(
                            'login.html',
                            oidc_enabled=oidc_enabled,
                            login_message=login_message,
                            guests_exist=guests_exist_flag,
                            enable_self_registration=enable_self_registration
                        )
                    # Verify the password hash (OIDC accounts may have no password)
                    if user.get('password') and verify_password(user['password'], password):
                        session['username'] = user['username']
                        flash(_('Login successful!'), 'login_success')
                        return redirect(url_for('dashboard'))
                    else:
                        flash(_('Wrong password'), 'login_error')
                        return render_template('login.html', oidc_enabled=oidc_enabled, login_message=login_message, guests_exist=guests_exist_flag, enable_self_registration=enable_self_registration)

            # No matching username found
            flash(_('User does not exist'), 'login_error')
        except (json.JSONDecodeError, FileNotFoundError) as e:
            flash(_("Error reading users.json: %(error)s", error=e), 'login_error')
            
    
    return render_template("login.html", oidc_enabled=oidc_enabled, login_message=login_message, guests_exist=guests_exist_flag, enable_self_registration=enable_self_registration)

def guests_exist():
    """Check if any guest users exist in the system"""
    users = load_users()
    return any(user.get('guest') for user in users)

@app.route('/register', methods=['GET', 'POST'])
def register():
    """Self-registration page for new users"""
    # Check if self-registration is enabled
    if not read_env_variable('ENABLE_SELF_REGISTRATION', 'false').lower() == 'true':
        flash(_('Self-registration is not enabled. Please contact an administrator.'), 'danger')
        return redirect(url_for('login'))
    
    # Get joining code for template
    joining_code = read_env_variable('JOINING_CODE', '')
    
    if request.method == 'POST':
        # Get form data
        username = request.form['username'].lower().strip()
        password = request.form['password']
        confirm_password = request.form['confirm_password']
        full_name = request.form['full_name'].strip()
        email = request.form.get('email', '').strip()
        birthday = request.form.get('birthday', '')
        avatar = request.form.get('avatar', 'icons/avatar1.png')
        submitted_joining_code = request.form.get('joining_code', '')
        
        # Validate joining code if one is set in environment
        if joining_code and submitted_joining_code != joining_code:
            flash(_('Invalid joining code. Please check with your family.'), 'danger')
            return render_template('register.html', joining_code=joining_code)
        
        # Validate required input
        if not username or not password or not full_name:
            flash(_('Please fill in all required fields.'), 'danger')
            return render_template('register.html', joining_code=joining_code)
        
        if password != confirm_password:
            flash(_('Passwords do not match.'), 'danger')
            return render_template('register.html', joining_code=joining_code)
        
        # No password complexity requirements
        
        # Load existing users
        users = load_users()
        
        # Check for duplicate username
        if any(user['username'].lower() == username for user in users):
            flash(_('Username already exists. Please choose a different one.'), 'danger')
            return render_template('register.html', joining_code=joining_code)
        
        # Check for duplicate email only if email is provided
        if email and any(user.get('email', '').lower() == email.lower() for user in users):
            flash(_('Email already registered. Please use a different email or contact support.'), 'danger')
            return render_template('register.html', joining_code=joining_code)
        
        # Create new user
        new_user = {
            "username": username,
            "password": password_hash(password),
            "full_name": full_name,
            "email": email,  # Can be empty
            "birthday": birthday,  # Can be empty
            "avatar": avatar,
            "admin": False,
            "guest": False,
            "groups": []  # New users start with no groups by default
        }
        
        # Add user to database
        users.append(new_user)
        save_users(users)
        
        flash(_('Registration successful! You can now log in.'), 'success')
        return redirect(url_for('login'))
    
    # GET request - show registration form
    return render_template('register.html', joining_code=joining_code)


@app.route('/add2/', methods=['GET', 'POST'])
@login_required
def add2():
    # Load data from JSON files
    gift_ideas_data = load_gift_ideas()
    users = load_users()

    # Get the current user's information
    current_user = session['username']
    current_user_data = next((user for user in users if user["username"] == current_user), None)

    if not current_user_data:
        flash(_("Current user not found."), "danger")
        return redirect(url_for('dashboard'))

    # Recipients offered in the form: the same rule as the POST check
    user_list = [
        {"full_name": user["full_name"], "username": user["username"]}
        for user in users
        if can_view_list(current_user_data, user["username"], users)
    ]

    if request.method == 'POST':
        # Handle the form submission, process the data, and add the idea
        user = request.form['user']
        name = request.form['name']
        description = request.form.get('description', '')
        link = request.form.get('link', '')
        value = request.form.get('value', None)  # Optional field
        image_path = request.form.get('imagePath', '')  # Get the image path from the form

        # Ideas can only be added to the user's own list or to lists shown on their dashboard
        if not can_view_list(current_user_data, user, users):
            flash(_('You are not allowed to add ideas to this list.'), 'danger')
            return redirect(url_for('dashboard'))

        # Retrieve the logged-in user's username
        added_by = session.get('username')

        # Find the largest gift idea ID
        largest_gift_idea_id = max((idea['gift_idea_id'] for idea in gift_ideas_data), default=0)

        # Create a new idea object
        new_idea = {
            'user_id': user,
            'gift_idea_id': largest_gift_idea_id + 1,
            'gift_name': name,
            'description': description,
            'link': link,
            'value': value,
            'added_by': added_by,  # Track who added the idea
            'bought_by': None,  # Initialize as not bought
            'image_path': image_path,  # Store the image URL here
            'date_added': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }

        # Append the new idea to the list
        gift_ideas_data.append(new_idea)

        # Save the updated ideas back to the file
        save_gift_ideas(gift_ideas_data)
        discord_bot.enqueue('added', new_idea, added_by)

        # Redirect to the user's gift ideas page
        return redirect(url_for('user_gift_ideas', selected_user_id=user))
    imgenabled = read_env_variable('IMGENABLED', 'true').lower() == 'true'
    # Render the "Add Idea" page with the filtered user list
    return render_template('add2.html', user_list=user_list, imgenabled=imgenabled)


@app.route('/need_restart', methods=['GET'])
def need_restart():
    if os.getenv("SECRET_KEY") in [None, '']:
        return render_template('restartneeded.html')
    else:
        return redirect(url_for('setup'))


@app.route('/add_idea/<path:selected_user_id>', methods=['GET', 'POST'])
@login_required
def add_idea(selected_user_id):
    # Load data from JSON files
    gift_ideas_data = load_gift_ideas()
    users = load_users()

    # Get the current user's information
    current_user = session['username']
    current_user_data = next((user for user in users if user["username"] == current_user), None)

    if not current_user_data:
        flash(_("Current user not found."), "danger")
        return redirect(url_for('dashboard'))

    # Recipients offered in the form: the same rule as the POST check
    user_list = [
        {"full_name": user["full_name"], "username": user["username"]}
        for user in users
        if can_view_list(current_user_data, user["username"], users)
    ]

    if request.method == 'POST':
        # Handle the form submission
        user = request.form['user']
        name = request.form['name']
        description = request.form.get('description', '')
        link = request.form.get('link', '')
        value = request.form.get('value', None)  # Optional field
        image_path = request.form.get('imagePath', '')  # Get the image path from the form
        
        # Ideas can only be added to the user's own list or to lists shown on their dashboard
        if not can_view_list(current_user_data, user, users):
            flash(_('You are not allowed to add ideas to this list.'), 'danger')
            return redirect(url_for('dashboard'))

        # Retrieve the currently logged-in user
        added_by = session.get('username')

        # Find the largest gift idea ID
        largest_gift_idea_id = max((idea['gift_idea_id'] for idea in gift_ideas_data), default=0)

        # Create a new idea object
        new_idea = {
            'user_id': user,
            'gift_idea_id': largest_gift_idea_id + 1,
            'gift_name': name,
            'description': description,
            'link': link,
            'value': value,
            'added_by': added_by,  # Track who added the idea
            'bought_by': None,  # Initialize as not bought
            'image_path': image_path,  # Store the image URL here
            'date_added': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }

        # Append the new idea to the list
        gift_ideas_data.append(new_idea)

        # Save the updated gift ideas back to the file
        save_gift_ideas(gift_ideas_data)
        discord_bot.enqueue('added', new_idea, added_by)

        # Flash success message and redirect
        flash(_('Idea "%(name)s" added for user %(user)s by %(added_by)s!', name=name, user=user, added_by=added_by), 'success')
        return redirect(url_for('user_gift_ideas', selected_user_id=user))
    imgenabled = read_env_variable('IMGENABLED', 'true').lower() == 'true'
    # Render the "Add Idea" page with the user list, gift ideas, and the selected user as default
    return render_template('add_idea.html', user_list=user_list, gift_ideas=gift_ideas_data, default_user=selected_user_id, imgenabled=imgenabled)


@app.route('/delete_idea/<int:idea_id>', methods=['DELETE'])
@login_required
def delete_idea(idea_id):
    # Load gift ideas using helper function
    gift_ideas_data = load_gift_ideas()
    users = load_users()
    

    # Find the idea by its ID
    idea = find_idea_by_id(gift_ideas_data, idea_id)
    # Only the adder or a shared-list member may delete it; anyone else gets the same answer as for
    # an unknown id, so ideas on lists they cannot see (or hidden from the recipient) are not revealed
    # (no flash: the page calls this route with fetch(), the message would show up on a later page)
    if not idea or not can_modify_idea(session['username'], idea, users):
        return '', 404

    # Check if the idea is bought
    if idea['bought_by']:
        # Send an email to the buyer using Mailjet
        send_email_to_buyer_via_mailjet(idea['bought_by'], f'{idea["gift_name"]}', _('IDEAS DELETED'))

    # Delete the idea
    gift_ideas_data.remove(idea)

    # Save the updated list of gift ideas using the helper function
    save_gift_ideas(gift_ideas_data)

    # Its price paid stays in the cost sharing, no longer tied to its id (a new idea may reuse it)
    budgets = load_budgets()
    if detach_ideas(budgets, {idea_id}):
        save_budgets(budgets)

    return '', 204  # Return a response with HTTP status code 204 (no content)

@app.route('/logout')
def logout():
    session.clear()  # Clear all session data
    response = make_response(redirect(url_for('login')))
    expires = datetime.utcnow() + timedelta(seconds=5)
    response.set_cookie('session', '', expires=expires)  # Set the session cookie to expire in 5 seconds
    return response


@app.route('/dashboard')
@login_required
@guest_allowed
def dashboard():
    
    # Read user data from the JSON file
    users = load_users()

    # Get the current user's data from the session
    current_user = next((user for user in users if user['username'] == session['username']), None)
    
    if not current_user:
        flash(_('User data not found'), 'danger')
        return redirect(url_for('login'))

    # Set by login_required, as for the templates
    is_guest = g.get('is_guest', False)
    
    visible_users = get_visible_users(current_user, users)

    if not is_guest:
        # Move current user to top
        if current_user in visible_users:
            visible_users.insert(0, visible_users.pop(visible_users.index(current_user)))

    # Sort the users alphabetically by full name
    sorted_users = sorted(
            visible_users,
            key=lambda x: (x['username'] != current_user['username'], (x.get('full_name') or x['username']).lower())
        )


    # Prepare the profile information for the current user
    profile_info = {
        'full_name': current_user.get('full_name'),
        'birthday': current_user.get('birthday'),
        'admin': current_user.get('admin'),
        'avatar': current_user.get('avatar')
    }

    app_version = "v2.6.2"
    
    # Get assigned users if available in the current user's data
    assigned_users = current_user.get('assigned_users', None)

    # Budget summary on the card of each list whose budget the user may see (never their own)
    budget_on = budget_enabled() and not is_guest
    budgets = load_budgets() if budget_on else None
    budget_summaries = {}
    if budget_on:
        for user in sorted_users:
            if can_see_budget(current_user, user['username'], users):
                budget_summaries[user['username']] = budget_summary(budgets, user['username'], current_user['username'])

    # Flash messages: those of the "my budget for everyone" form are shown next to it, the ones
    # related to passwords, email and profile picture in the sidebar
    flashed = get_flashed_messages(with_categories=True)
    budget_messages = [(category, msg) for category, msg in flashed if category in BUDGET_ALL_FLASHES]
    password_messages = [
        msg for category, msg in flashed
        if category not in BUDGET_ALL_FLASHES
        and (category == 'profile' or 'password' in msg.lower() or 'email' in msg.lower())
    ]

    enable_link_sharing_value = read_env_variable("ENABLE_LINK_SHARING", "true")
    enable_link_sharing = str(enable_link_sharing_value).lower() == 'true' if enable_link_sharing_value is not None else True

    # Render the dashboard page with the necessary context
    return render_template(
        'dashboard.html',
        profile_info=profile_info,
        users=sorted_users,
        password_messages=password_messages,
        app_version=app_version,
        assigned_users=assigned_users,
        enable_link_sharing=enable_link_sharing,
        budget_enabled=budget_on,
        budget_summaries=budget_summaries,
        budget_messages=budget_messages
    )


@app.route('/change_password', methods=['POST'])
@login_required
def change_password():
    
    current_password = request.form['current_password']
    new_password = request.form['new_password']
    confirm_password = request.form['confirm_password']

    # Hash the new password before storing it
    newhash = password_hash(new_password)

    # Read the users data from the JSON file
    users = load_users()

    # Find the current user
    current_user = next((user for user in users if user['username'] == session['username']), None)

    if not current_user:
        flash(_('User not found'), 'danger')
        return redirect(url_for('dashboard'))

    # Verify the current password
    if not verify_password(current_user['password'], current_password):
        flash(_('Current password is incorrect'), 'danger')
        return redirect(url_for('dashboard'))

    # Check if the new password and confirmation match
    if new_password != confirm_password:
        flash(_('New password and confirmation do not match'), 'danger')
        return redirect(url_for('dashboard'))

    # Update the password in the user data
    current_user['password'] = newhash

    # Save the updated user data back to the JSON file
    save_users(users)

    flash(_('Password successfully changed'), 'success')
    return redirect(url_for('dashboard'))

@app.route('/mark_as_bought/<int:idea_id>', methods=['POST'])
@login_required
@guest_allowed
def mark_as_bought(idea_id):
    # Load the current gift ideas from the JSON file
    gift_ideas_data = load_gift_ideas()

    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)

    # Find the idea by its ID (ideas on lists the user cannot see are treated as not found)
    idea = find_idea_by_id(gift_ideas_data, idea_id)
    if idea and not can_view_list(current_user, idea['user_id'], users):
        idea = None

    if idea and idea['user_id'] == session['username']:
        # Surprise rule: the recipient must not learn whether (or by whom) their own idea was bought,
        # so the answer is the same in both cases. (The UI offers no button for this.)
        flash(_('You cannot mark your own gift ideas as bought.'), 'warning')
        return redirect(url_for('my_ideas'))

    if idea:
        if not idea['bought_by']:
            # Mark the idea as bought by the current user
            idea['bought_by'] = session['username']
            idea['date_bought'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')  # Record the current date and time
            idea.pop('date_bought_unknown', None)
            flash(_('Marked "%(name)s" as bought!', name=idea["gift_name"]), 'success')

            # Save the updated gift ideas back to the JSON file
            save_gift_ideas(gift_ideas_data)  # Save the updated list

            # Price paid, for the cost sharing (optional, asked by the purchase popup)
            if budget_enabled() and can_see_budget(current_user, idea['user_id'], users):
                price_text = request.form.get('price', '')
                price = parse_amount(price_text)
                if price_text.strip() and price is None:
                    flash(_('Invalid amount: the price paid was not recorded.'), 'warning')
                budgets = load_budgets()
                recipient_user = next(user for user in users if user['username'] == idea['user_id'])
                record_idea_purchase(budgets, recipient_user, idea, session['username'], price, request.form.get('individual') == 'on')
                save_budgets(budgets)
            discord_bot.enqueue('bought', idea, session['username'])
        else:
            # If already bought, display a warning
            buyer = idea["bought_by"]
            if buyer.startswith('visitor:'):
                buyer = buyer[len('visitor:'):]
            else:
                buyer = next((user.get('full_name') or buyer for user in users if user['username'] == buyer), buyer)
            flash(_('"%(name)s" has already been bought by %(buyer)s.', name=idea["gift_name"], buyer=buyer), 'warning')
    else:
        flash(_('Idea not found'), 'danger')
        return redirect(url_for('dashboard'))

    # Redirect to the recipient's gift ideas page (the UI calls this route with fetch() and ignores it)
    return redirect(url_for('user_gift_ideas', selected_user_id=idea['user_id']))


@app.route('/mark_as_not_bought/<int:idea_id>', methods=['POST'])
@login_required
@guest_allowed
def mark_as_not_bought(idea_id):
    # Load the current gift ideas from the JSON file
    gift_ideas_data = load_gift_ideas()

    # Find the idea by its ID. Unless the user bought it, ideas on lists they cannot see and ideas on
    # their own list are treated as not found (the refusal message would name hidden ideas)
    idea = find_idea_by_id(gift_ideas_data, idea_id)
    if idea and idea['bought_by'] != session['username']:
        users = load_users()
        current_user = next((user for user in users if user['username'] == session['username']), None)
        if idea['user_id'] == session['username'] or not can_view_list(current_user, idea['user_id'], users):
            idea = None

    if idea:
        # Check if the idea has already been bought and if the current user is the buyer
        if idea['bought_by'] == session['username']:
            # Mark the idea as not bought by setting 'bought_by' to None (or '' if preferred)
            idea['bought_by'] = None  # Using None is semantically clearer than ''
            idea.pop('date_bought', None)  # Remove the date_bought field if it exists
            idea.pop('date_bought_unknown', None)
            flash(_('Marked "%(name)s" as not bought.', name=idea["gift_name"]), 'success')

            # Save the updated gift ideas back to the JSON file
            save_gift_ideas(gift_ideas_data)  # Save the updated list

            # The price paid no longer counts in the cost sharing
            budgets = load_budgets()
            if remove_idea_purchase(budgets, idea_id):
                save_budgets(budgets)
            discord_bot.enqueue('cancelled', idea, session['username'])
        else:
            flash(_('You did not buy "%(name)s", so you cannot mark it as not bought.', name=idea["gift_name"]), 'danger')
    else:
        flash(_('Idea not found'), 'danger')

    return '', 204  # Return a response with HTTP status code 204 (no content)


@app.route('/bought_items')
@login_required
@guest_allowed
def bought_items():
    # Load the current gift ideas and users from the JSON files
    gift_ideas_data = load_gift_ideas()
    users = load_users()

    # Filter the gift ideas to include only the ones that are bought by the current user
    bought_items = [idea for idea in gift_ideas_data if idea['bought_by'] == session['username']]

    # Add the full name for each bought item
    for item in bought_items:
        item['recipient_name'] = get_full_name(item['user_id'])

    # Price paid and "individual gift" box, editable where the cost sharing applies
    if budget_enabled():
        current_user = next((user for user in users if user['username'] == session['username']), None)
        budgets = load_budgets()
        for item in bought_items:
            if can_see_budget(current_user, item['user_id'], users):
                item['purchase'] = find_idea_expense(budgets, item['gift_idea_id'])[1] or {}

    return render_template('bought_items.html', bought_items=bought_items)


@app.route('/user_gift_ideas/<path:selected_user_id>')
@login_required
@guest_allowed
def user_gift_ideas(selected_user_id):
    # Check if the selected user is the same as the connected user
    connected_user = session.get('username')
    if selected_user_id == connected_user:
        # Redirect to a different page, e.g., 'my_ideas'
        return redirect(url_for('my_ideas'))

    # Only lists shown on the dashboard can be opened (families, guest access rules)
    users = load_users()
    current_user = next((user for user in users if user['username'] == connected_user), None)
    if not can_view_list(current_user, selected_user_id, users):
        flash(_('You are not allowed to view this list.'), 'danger')
        return redirect(url_for('dashboard'))

    # Filter the gift ideas for the selected user
    gift_ideas_data = load_gift_ideas()  # Load the gift ideas from the JSON file
    user_gift_ideas = [idea for idea in gift_ideas_data if idea['user_id'] == selected_user_id]

    # Sort the gift ideas by priority, with ideas that have no priority appearing at the bottom
    user_gift_ideas.sort(key=lambda x: (x.get('priority', float('inf')), x['gift_idea_id']))

    # Budgets and cost sharing (never shown to the recipient, who is redirected to /my_ideas above)
    budget_view = None
    if budget_enabled() and can_see_budget(current_user, selected_user_id, users):
        entry = recipient_entry(load_budgets(), selected_user_id) or {'budgets': {}, 'expenses': []}
        budget_view = {
            'recipient': selected_user_id,
            'split': recipient_split(entry),
            'expenses': entry['expenses'],
            'my_budget': entry['budgets'].get(connected_user),
            'names': person_names(users),
        }

    # Check if there are no ideas and redirect to the NOIDEA page (unless the budget block has to
    # stay reachable: budgets can be set before any idea, and expenses outlive purged ideas)
    # (table_view() mirrors this rule in 'has_list_page' to decide whether a name is a link)
    if not user_gift_ideas and not budget_view:
        flash(_('No gift ideas for this user.'), 'info')
        return redirect(url_for('noidea'))

    shared_list = next((user for user in users if user['username'] == selected_user_id and user.get('shared_list')), None)
    is_shared_list_member = shared_list and connected_user in shared_list.get('list_members', [])
    # Call get_full_name function to fetch the user's full name directly in the route
    user_namels = get_full_name(selected_user_id)  # Get the full name based on the selected user ID
    imgenabled = read_env_variable('IMGENABLED', 'true').lower() == 'true'
    return render_template('user_gift_ideas.html', user_gift_ideas=user_gift_ideas, user_namels=user_namels, imgenabled=imgenabled,
                           is_shared_list_member=is_shared_list_member, budget=budget_view, selected_user_id=selected_user_id)


@app.route('/my_ideas')
@login_required
def my_ideas():
    # Get the connected user
    connected_user = session.get('username')
    
    # Load the gift ideas from the JSON file using load_gift_ideas()
    gift_ideas_data = load_gift_ideas()

    # Filter the gift ideas to include only the ones added by the connected user
    my_gift_ideas = [idea for idea in gift_ideas_data if idea['user_id'] == connected_user and idea.get('added_by') == connected_user]

    # Sort the gift ideas by priority, with ideas that have no priority appearing at the bottom
    my_gift_ideas.sort(key=lambda x: (x.get('priority', float('inf')), x['gift_idea_id']))

    reordering = read_env_variable('REORDERING', 'true').lower() == 'true'
    imgenabled = read_env_variable('IMGENABLED', 'true').lower() == 'true'
    # Check if there are no ideas and redirect to a different page
    if not my_gift_ideas:
        flash(_("You haven't added any gift ideas."), 'info')
        return redirect(url_for('noidea'))

    return render_template('my_ideas.html', my_gift_ideas=my_gift_ideas, reordering=reordering, imgenabled=imgenabled)

@app.route('/update_order', methods=['POST'])
@login_required
def update_order():
    # Get the new order data from the request
    data = request.get_json()
    new_order = data.get('order')

    # Load the gift ideas from the JSON file using load_gift_ideas()
    gift_ideas_data = load_gift_ideas()

    # Loop to update the priorities of ideas (only ideas the user added to their own list can be
    # reordered: the ones others added for them are hidden from them)
    for idea in gift_ideas_data:
        if idea['user_id'] != session['username'] or idea.get('added_by') != session['username']:
            continue
        for item in new_order:
            if int(idea['gift_idea_id']) == int(item['gift_idea_id']):
                priority = item.get('priority')
                if priority is None or priority == '':
                    # Remove the priority field completely from JSON
                    if 'priority' in idea:
                        del idea['priority']
                else:
                    idea['priority'] = priority

    # Write the updated data back to the JSON file using save_gift_ideas()
    save_gift_ideas(gift_ideas_data)

    return "Order updated successfully!"

@app.route('/noidea')
@login_required
@guest_allowed
def noidea():
    return render_template('noideas.html')

@app.route('/add_user', methods=['GET', 'POST'])
@admin_required
def add_user():
    if request.method == 'POST':
        # Load the latest state from the JSON file to ensure consistency
        users = load_users()  # Using load_users function to read the users

        # Retrieve form data
        username = request.form['username']
        password = request.form['password']
        full_name = request.form['full_name']
        birthday = request.form['birthday']
        email = request.form.get('email')  # Optional field
        avatar = request.form.get('avatar')

        # Hash the password
        hashed = password_hash(password)

        # Check for duplicate usernames
        if any(user['username'] == username for user in users):
            flash(_('Username already exists!'), 'error')
            return redirect(url_for('add_user'))

        # Create a new user object with default groups
        new_user = {
            "username": username,
            "password": hashed,
            "full_name": full_name,
            "birthday": birthday,
            "admin": False,
            "email": email if email else "",
            "avatar": avatar if avatar else "",
            "groups": []  # New user starts with no groups
        }

        # Append the new user to the in-memory list
        users.append(new_user)

        # Save the updated users list back to the JSON file
        save_users(users)  # Using save_users function to write the users to file

        flash(_('User added successfully!'), 'success')
        return redirect(url_for('admin_dashboard'))

    return render_template('add_user.html')


@app.route('/edit_idea/<int:idea_id>', methods=['GET', 'POST'])
@login_required
def edit_idea(idea_id):
    # Load the gift ideas and users from the JSON files
    gift_ideas_data = load_gift_ideas()
    users = load_users()

    # Find the idea by its ID. Only the adder or a shared-list member may edit it; anyone else gets
    # the same answer as for an unknown id, so ideas on lists they cannot see (or hidden from the
    # recipient) are not revealed
    idea = find_idea_by_id(gift_ideas_data, idea_id)
    if not idea or not can_modify_idea(session['username'], idea, users):
        flash(_('Idea not found'), 'danger')
        return redirect(url_for('dashboard'))

    if request.method == 'POST':
        # Debug: print received form data
        print(f"Received description: {request.form.get('description')}")
        print(f"Received link: {request.form.get('link')}")
        print(f"Received image_path: {request.form.get('image_path')}")  # This is the field for the image path

        # Update idea details with submitted form data
        idea['description'] = request.form.get('description', '')
        idea['link'] = request.form.get('link', '')
        idea['value'] = request.form.get('value', None)
        idea['image_path'] = request.form.get('image_path', '')  # Get the image path from the form

        # Check if the image path is correctly retrieved
        if idea['image_path']:
            print(f"Image path to save: {idea['image_path']}")
        else:
            print("No image path provided.")

        # Save the updated gift ideas data back to the JSON file
        save_gift_ideas(gift_ideas_data)

        flash(_('Idea updated successfully!'), 'success')
        return redirect(url_for('user_gift_ideas', selected_user_id=idea['user_id']))
    
    imgenabled = read_env_variable('IMGENABLED', 'true').lower() == 'true'
    # Render the edit idea form with pre-filled data
    return render_template('edit_idea.html', idea=idea, imgenabled=imgenabled)


@app.route('/secret_santa', methods=['GET', 'POST'])
@admin_required
@login_required
def secret_santa():
    # Load users from the JSON file
    users = load_users()

    # Get existing pools
    existing_pools = set()
    for user in users:
        if 'assigned_users' in user:
            existing_pools.update(user['assigned_users'].keys())

    if request.method == 'POST':
        pool_name_to_delete = request.form.get('pool_name_to_delete')

        if pool_name_to_delete:
            # Handle deleting a specific pool
            pool_exists = False
            for user in users:
                if 'assigned_users' in user and pool_name_to_delete in user['assigned_users']:
                    pool_exists = True
                    del user['assigned_users'][pool_name_to_delete]

            if not pool_exists:
                flash(_('Pool "%(name)s" does not exist.', name=pool_name_to_delete), 'error')
            else:
                # Remove the corresponding instructions file if it exists
                try:
                    os.remove(Path(app.config['DATA'], f'santa_inst_{pool_name_to_delete}.txt'))
                except FileNotFoundError:
                    pass  # Ignore if the file does not exist

                # Save the updated users list
                save_users(users)
                flash(_('Pool "%(name)s" has been deleted!', name=pool_name_to_delete), 'success')

            return redirect(url_for('dashboard'))  # Redirect to dashboard after deletion

        else:
            # Handle creating Secret Santa assignments
            selected_participants = request.form.getlist('participants')
            secret_santa_instructions = request.form.get('instructions', '')  # Default to an empty string if not provided
            pool_name = request.form.get('pool_name')

            if not pool_name:
                flash(_('Pool name is required!'), 'error')
                return redirect(url_for('secret_santa'))

            if len(selected_participants) < 2:
                flash(_('You need at least 2 participants for Secret Santa!'), 'error')
                return redirect(url_for('secret_santa'))

            # Shuffle and assign participants
            shuffled_participants = selected_participants[:]
            random.shuffle(shuffled_participants)

            assignments = {}
            for i, participant in enumerate(shuffled_participants):
                # Assign each participant the next one in the shuffled list, looping around
                assignments[participant] = shuffled_participants[(i + 1) % len(shuffled_participants)]

            # Save the assignments to the users JSON
            for user in users:
                if user['username'] in assignments:
                    if 'assigned_users' not in user:
                        user['assigned_users'] = {}
                    user['assigned_users'][pool_name] = assignments[user['username']]

            # Save the updated users data
            save_users(users)

            # Save the instructions to a text file specific to the pool
            with open(Path(app.config['DATA'], f'santa_inst_{pool_name}.txt'), 'w') as file:
                file.write(secret_santa_instructions or '')  # Ensure it writes a string, even if empty

            flash(_('Secret Santa assignments have been made!'), 'success')
            return redirect(url_for('secret_santa_assignments'))

    return render_template('secret_santa.html', users=users, existing_pools=sorted(existing_pools))


@app.route('/secret_santa_assignments', methods=['GET'])
@login_required
@guest_allowed
def secret_santa_assignments():
    current_user = session['username']

    # Use the pre-defined load_users function to read users data
    users = load_users()

    assigned_users = {}
    for user in users:
        if user['username'] == current_user and 'assigned_users' in user:
            assigned_users = user['assigned_users']  # Dictionary of pool names and assigned users

    if not assigned_users:
        flash(_("You don't have any Secret Santa assignments yet."), "error")
        return redirect(url_for('secret_santa'))

    # Load instructions for each pool
    pool_instructions = {}
    for pool_name in assigned_users.keys():
        try:
            with open(Path(app.config['DATA'], f'santa_inst_{pool_name}.txt'), 'r') as file:
                pool_instructions[pool_name] = file.read()
        except FileNotFoundError:
            pool_instructions[pool_name] = _("No specific instructions provided.")

    # Pass the 'assigned_users' and 'pool_instructions' to the template
    return render_template('secret_santa_assignment.html', assigned_users=assigned_users, pool_instructions=pool_instructions)


@app.route('/admin')
@admin_required
def admin_dashboard():
    return render_template('admin_dashboard.html')

@app.route('/users', methods=['GET', 'POST'])
@admin_required
def manage_users():
    # Load ALL users (including shared lists) for processing
    all_users = load_users()
    
    # Filter only regular users for display/management
    users = [user for user in all_users if not user.get('guest', False) and not user.get('shared_list', False)]

    if request.method == 'POST':
        username = request.form.get('username')
        birthday_changed = False

        # Handle delete
        if 'delete_user' in request.form:
            deleted_user = next((user for user in all_users if user['username'] == username), None)
            if deleted_user:
                delete_uploaded_avatar(deleted_user.get('avatar'))

            # Remove only the regular user from both arrays
            all_users = [user for user in all_users if user['username'] != username]
            
            # Remove user from list_members in shared lists
            for user_obj in all_users:
                if user_obj.get('shared_list') and 'list_members' in user_obj:
                    if username in user_obj['list_members']:
                        user_obj['list_members'].remove(username)

            budgets = load_budgets()
            if deleted_user and retire_user(budgets, deleted_user):
                save_budgets(budgets)
            if deleted_user:
                webhooks = discord_bot.unbind_user(username)
                if webhooks:
                    flash(_('Discord channels detached. Also delete their webhooks in Discord: %(names)s.',
                            names=', '.join(webhooks)), 'warning')
            
            flash(_('User deleted successfully!'), 'success')

        # Handle toggle admin
        elif 'toggle_admin' in request.form:
            for user in users:
                if user['username'] == username:
                    user['admin'] = bool(int(request.form['toggle_admin']))
                    # Also update in all_users to maintain consistency
                    for u in all_users:
                        if u['username'] == username and not u.get('shared_list'):
                            u['admin'] = bool(int(request.form['toggle_admin']))
                    flash(_('Admin status updated successfully!'), 'success')
                    break

        # Handle user details update
        else:
            updated_email = request.form.get('email')
            updated_password = request.form.get('password')
            updated_avatar = request.form.get('avatar')

            for user in users:
                if user['username'] != username:
                    continue
                updated_name = submitted_name(user, request.form.get('name'))
                updated_birthday = submitted_birthday(user.get('birthday'), request.form.get('birthday'))
                if updated_birthday is None:
                    flash(_('Invalid birthday.'), 'danger')
                else:
                    birthday_changed = updated_birthday != (user.get('birthday') or '')
                    user['full_name'] = updated_name
                    user['birthday'] = updated_birthday
                    user['email'] = updated_email if updated_email else user.get('email', 'N/A')
                    if updated_avatar and updated_avatar != user.get('avatar'):
                        delete_uploaded_avatar(user.get('avatar'))
                    user['avatar'] = updated_avatar if updated_avatar else user.get('avatar', 'avatar1.png')
                    if updated_password:
                        user['password'] = ph.hash(updated_password)
                    # Also update in all_users
                    for u in all_users:
                        if u['username'] == username and not u.get('shared_list'):
                            u.update(user)
                    flash(_('User updated successfully!'), 'success')
                break

        # Save ALL users (including shared lists) back to the file
        save_users(all_users)
        if birthday_changed:
            discord_bot.forget_birthday_alerts(username)
        
        # Reload for display
        all_users = load_users()
        users = [user for user in all_users if not user.get('guest', False) and not user.get('shared_list', False)]

    # Transform users into tuples for the template
    users_data = [
        (
            user['username'], 
            user['full_name'], 
            user.get('email', 'N/A'),
            user.get('avatar', 'avatar1.png'),
            user.get('admin', 'N/A'),
            user.get('birthday') or ''
        )
        for user in users
    ]

    return render_template('manage_users.html', users=users_data)

@app.route('/edit_email_settings', methods=['GET', 'POST'])
@admin_required
def edit_email_settings():
    if request.method == 'POST':
        # Retrieve form values
        mailjet_api_key = request.form.get('MAILJET_API_KEY', None)
        mailjet_api_secret = request.form.get('MAILJET_API_SECRET', None)
        system_email = request.form.get('SYSTEM_EMAIL', None)

        try:
            # Blank fields keep the current value
            for key, value in (('MAILJET_API_KEY', mailjet_api_key),
                               ('MAILJET_API_SECRET', mailjet_api_secret),
                               ('SYSTEM_EMAIL', system_email)):
                if value:
                    set_env_variable(key, value)

            flash(_("Email settings updated successfully!"), "success")
        except Exception as e:
            flash(_("An error occurred: %(error)s", error=e), "danger")
        return redirect(url_for('edit_email_settings'))

    current_settings = {
        'MAILJET_API_KEY': '******',  # Mask sensitive values
        'MAILJET_API_SECRET': '******',  # Mask sensitive values
        'SYSTEM_EMAIL': read_env_variable('SYSTEM_EMAIL', ''),
    }
    return render_template('edit_email_settings.html', settings=current_settings)

@app.route('/edit_login_message', methods=['GET', 'POST'])
@admin_required  # Assumes an @admin_required decorator exists for access control
def edit_login_message():
    if request.method == 'POST':
        new_message = request.form.get('login_message', '').strip()
        if new_message:
            try:
                # Update the .env file
                set_env_variable("LOGIN_PAGE_MESSAGE", new_message)

                flash(_("Login message updated successfully!"), "success")
            except Exception as e:
                flash(_("Error updating login message: %(error)s", error=e), "danger")
        else:
            flash(_("Message cannot be empty."), "danger")

        return redirect(url_for('edit_login_message'))

    # Fetch the current login message directly from .env
    current_message = read_env_variable("LOGIN_PAGE_MESSAGE") or "No account? Contact a family member to create an account."
    return render_template('edit_login_message.html', current_message=current_message)

@app.route('/delete_old_gift_ideas', methods=['GET', 'POST'])
@admin_required
def delete_old_gift_ideas_page():
    current_days = get_delete_days()
    filters = {'bought_only': True, 'age_filter': True, 'days': current_days}

    if request.method == 'POST':
        filters = {
            'bought_only': request.form.get('bought_only') == 'on',
            'age_filter': request.form.get('age_filter') == 'on',
            'days': request.form.get('days', ''),
        }

        older_than_days = None
        if filters['age_filter']:
            older_than_days = parse_delete_days(filters['days'])
            if older_than_days is None:
                flash(_("Invalid number of days entered. Please enter a valid number."), "danger")
                return render_template('delete_old_gift_ideas.html', current_days=current_days, filters=filters)

        if not filters['bought_only'] and not older_than_days:
            flash(_("Select at least one filter."), "danger")
            return render_template('delete_old_gift_ideas.html', current_days=current_days, filters=filters)

        try:
            deleted_count = delete_gift_ideas(filters['bought_only'], older_than_days)
            flash(_("%(count)s gift ideas have been deleted.", count=deleted_count), "success")
        except Exception as e:
            flash(_("Error deleting old gift ideas: %(error)s", error=e), "danger")

    return render_template('delete_old_gift_ideas.html', current_days=current_days, filters=filters)


@app.route('/change_delete_days', methods=['GET', 'POST'])
@admin_required
def change_delete_days():
    if request.method == 'POST':
        # Get the new days value from the form
        new_days = request.form.get('days')

        if new_days:
            new_days = parse_delete_days(new_days)
            if new_days is not None:
                # Update the .env file with the new value
                set_key(dotenv_path, "DELETE_DAYS", str(new_days))  # Update the DELETE_DAYS value

                flash(_("The number of days to delete old gift ideas has been updated to %(days)s.", days=new_days), "success")
                return redirect(url_for('change_delete_days'))

            flash(_("Invalid number of days entered. Please enter a valid number."), "danger")
        else:
            flash(_("Please provide a value for the number of days."), "danger")

    # Get the current value of the DELETE_OLD_GIFTS_DAYS from the .env file
    current_days = get_delete_days()
    return render_template('delete_old_gift_ideas.html', current_days=current_days)

@app.route('/setupadmin', methods=['GET', 'POST'])
def setup():
    """Handles the creation of an admin user when no users exist in the system."""

    # Check if users.json already exists and contains users
    users_data = load_users()
    if users_data:  # If there are any users in the file
        flash(_('Users are already configured. Setup page is unavailable.'), 'info')
        return redirect(url_for('login'))  # Redirect to the login page or another appropriate route

    if request.method == 'POST':
        # Gather form data
        admin_username = request.form.get('admin_username')
        admin_password = request.form.get('admin_password')
        admin_email = request.form.get('admin_email')
        full_name = request.form.get('full_name')
        birthday = request.form.get('birthday')
        avatar_url = request.form.get('avatar')  # Selected avatar from the dropdown

        # Hash the admin password
        admin_password_hash = ph.hash(admin_password)

        # Create the admin user dictionary
        admin_user = {
            "username": admin_username,
            "password": admin_password_hash,
            "email": admin_email,
            "full_name": full_name,
            "birthday": birthday,
            "avatar": avatar_url,
            "admin": True
        }

        # Append the admin user to the existing list of users
        users_data.append(admin_user)

        # Save the updated users list
        save_users(users_data)

        # Only this browser, right after creating the first admin, may then open /setupenv
        session['setupenv_allowed'] = True

        flash(_('Admin account created successfully. Please configure the environment variables.'), 'success')
        return redirect(url_for('setupenv'))  # Redirect to the setupenv route

    return render_template('setupadmin.html')


@app.route('/setupenv', methods=['GET', 'POST'])
def setupenv():
    # Unauthenticated page: only reachable right after /setupadmin created the first admin, in the
    # same session (a Referer check was spoofable and also refused the form's own POST)
    if not session.get('setupenv_allowed'):
        flash(_('You must access this page from the setupadmin route.'), 'error')
        return redirect(url_for('login'))  # Redirect to login if not accessed correctly

    if request.method == 'POST':
        # Collect form data
        # An invalid value is saved as the default, which get_delete_days() would use anyway
        delete_days = str(parse_delete_days(request.form.get('DELETE_DAYS')) or DEFAULT_DELETE_DAYS)
        env_variables = {
            "MAILJET_API_KEY": request.form.get('MAILJET_API_KEY', ''),
            "MAILJET_API_SECRET": request.form.get('MAILJET_API_SECRET', ''),
            "SYSTEM_EMAIL": request.form.get('SYSTEM_EMAIL', ''),
            "DELETE_DAYS": delete_days,
            "OIDC_CLIENT_ID": request.form.get('OIDC_CLIENT_ID', ''),
            "OIDC_CLIENT_SECRET": request.form.get('OIDC_CLIENT_SECRET', ''),
            "OIDC_SERVER_METADATA_URL": request.form.get('OIDC_SERVER_METADATA_URL', ''),
            "OIDC_LOGOUT_URL": request.form.get('OIDC_LOGOUT_URL', ''),
            "PRIMARY_OIDC_FIELD": request.form.get('PRIMARY_OIDC_FIELD', 'email'),
            "SECONDARY_OIDC_FIELD": request.form.get('SECONDARY_OIDC_FIELD', 'preferred_username'),
            "PRIMARY_DB_FIELD": request.form.get('PRIMARY_DB_FIELD', 'email'),
            "SECONDARY_DB_FIELD": request.form.get('SECONDARY_DB_FIELD', 'username'),
            "ENABLE_AUTO_REGISTRATION": request.form.get('ENABLE_AUTO_REGISTRATION', 'false'),
        }

        # Save each variable to .env file
        for key, value in env_variables.items():
            set_key(dotenv_path, key, value)
        session.pop('setupenv_allowed', None)

        flash(_('Environment variables saved successfully!'), 'success')
        # The OIDC client was registered at startup (shown on the login page, hence the category)
        if any(env_variables[key] != value for key, value in OIDC_STARTUP_SETTINGS.items()):
            flash(_('Restart the application to apply the new client ID, client secret or server metadata URL.'), 'login_warning')
        return redirect(url_for('index'))

    # Render the setup environment page
    return render_template('setupenv.html', current_env=os.environ)

@app.route('/setup_oidc', methods=['GET', 'POST'])
@admin_required
def setup_oidc():
    if request.method == 'POST':
        # Collect form data and validate required fields
        oidc_env_variables = {
            "OIDC_CLIENT_ID": request.form.get("OIDC_CLIENT_ID", '').strip(),
            "OIDC_CLIENT_SECRET": request.form.get("OIDC_CLIENT_SECRET", '').strip(),
            "OIDC_SERVER_METADATA_URL": request.form.get("OIDC_SERVER_METADATA_URL", '').strip(),
            "OIDC_LOGOUT_URL": request.form.get("OIDC_LOGOUT_URL", '').strip(),
            "PRIMARY_OIDC_FIELD": request.form.get("PRIMARY_OIDC_FIELD", 'email').strip(),
            "SECONDARY_OIDC_FIELD": request.form.get("SECONDARY_OIDC_FIELD", 'preferred_username').strip(),
            "PRIMARY_DB_FIELD": request.form.get("PRIMARY_DB_FIELD", 'email').strip(),
            "SECONDARY_DB_FIELD": request.form.get("SECONDARY_DB_FIELD", 'username').strip(),
            "ENABLE_AUTO_REGISTRATION": request.form.get("ENABLE_AUTO_REGISTRATION", 'false').strip(),
            "ENABLE_DEFAULT_LOGIN": request.form.get("ENABLE_DEFAULT_LOGIN", 'true').strip(),
        }

        # Check for missing fields
        missing_fields = [key for key, value in oidc_env_variables.items() if not value]
        if missing_fields:
            flash(_("Missing required fields: %(fields)s", fields=', '.join(missing_fields)), 'danger')
            return render_template('setup_oidc.html', current_values=oidc_env_variables)

        try:
            # The OIDC client was registered at startup: warn while the saved values differ from it
            needs_restart = any(oidc_env_variables[key] != value for key, value in OIDC_STARTUP_SETTINGS.items())

            # Save each variable to the .env file
            for key, value in oidc_env_variables.items():
                set_key(dotenv_path, key, value)

            flash(_('OIDC settings saved successfully!'), 'success')
            if needs_restart:
                flash(_('Restart the application to apply the new client ID, client secret or server metadata URL.'), 'warning')
            return redirect(url_for('setup_oidc'))  # Redirect to home page after saving
        except Exception as e:
            flash(_("Error saving OIDC settings: %(error)s", error=e), "danger")
            return render_template('setup_oidc.html', current_values=oidc_env_variables)

    # For GET requests, load the current values of OIDC-related environment variables
    current_values = {
        "OIDC_CLIENT_ID": read_env_variable("OIDC_CLIENT_ID", ''),
        "OIDC_CLIENT_SECRET": read_env_variable("OIDC_CLIENT_SECRET", ''),
        "OIDC_SERVER_METADATA_URL": read_env_variable("OIDC_SERVER_METADATA_URL", ''),
        "OIDC_LOGOUT_URL": read_env_variable("OIDC_LOGOUT_URL", ''),
        "PRIMARY_OIDC_FIELD": read_env_variable("PRIMARY_OIDC_FIELD", 'email'),
        "SECONDARY_OIDC_FIELD": read_env_variable("SECONDARY_OIDC_FIELD", 'preferred_username'),
        "PRIMARY_DB_FIELD": read_env_variable("PRIMARY_DB_FIELD", 'email'),
        "SECONDARY_DB_FIELD": read_env_variable("SECONDARY_DB_FIELD", 'username'),
        "ENABLE_AUTO_REGISTRATION": read_env_variable("ENABLE_AUTO_REGISTRATION", 'false'),
        "ENABLE_DEFAULT_LOGIN": read_env_variable("ENABLE_DEFAULT_LOGIN", 'true'),
    }

    return render_template('setup_oidc.html', current_values=current_values)

# Families 
# Start
@app.route('/families', methods=['GET', 'POST'])
@admin_required
def manage_groups():
    # Load user data using the helper function
    users = load_users()

    # Extract existing groups from the users
    groups = get_visible_groups(users)

    if request.method == 'POST':
        # Handle adding a new group
        new_group_name = request.form.get('new_group_name')
        assigned_users = request.form.getlist('assigned_users')

        if new_group_name:
            for user in users:
                # Add the new group to selected users
                if user['username'] in assigned_users:
                    if 'groups' not in user:
                        user['groups'] = []
                    if new_group_name not in user['groups']:
                        user['groups'].append(new_group_name)

            # Save updated user data after adding the group using the helper function
            save_users(users)

            flash(_('New group added successfully!'), 'success')
            return redirect(url_for('manage_groups'))

    return render_template('manage_groups.html', users=users, groups=groups)


@app.route('/update_group_assignments', methods=['POST'])
@admin_required
def update_group_assignments():
    # Load user data using the helper function
    users = load_users()

    # Extract existing groups from the users
    groups = sorted(set(group for user in users for group in user.get('groups', [])))

    # Handle group assignments (checkboxes)
    for user in users:
        user_groups = []
        for group in groups:
            checkbox_name = f"{user['username']}[{group}]"
            if request.form.get(checkbox_name):
                user_groups.append(group)
        user['groups'] = user_groups

    # Save updated user data after assignments using the helper function
    save_users(users)

    flash(_('Group assignments updated successfully!'), 'success')
    return redirect(url_for('manage_groups'))

# Families 
# End
@app.route('/setup_advanced', methods=['GET'])
@admin_required
def setup_advanced():
    current_reorder = read_env_variable("REORDERING")
    images = read_env_variable("IMGENABLED")
    current_currency_symbol = get_currency_symbol()
    current_currency_position = get_currency_position()
    enable_self_registration = read_env_variable("ENABLE_SELF_REGISTRATION", "false").lower() == 'true'
    enable_link_sharing = read_env_variable("ENABLE_LINK_SHARING", "true").lower() == 'true'
    joining_code = read_env_variable("JOINING_CODE", "")
    enable_budget = budget_enabled()
    
    return render_template('advanced.html', 
                         enable_budget=enable_budget,
                         enable_discord=discord_bot.discord_enabled(),
                         current_reorder=current_reorder, 
                         images=images, 
                         current_currency_symbol=current_currency_symbol,
                         current_currency_position=current_currency_position, 
                         enable_self_registration=enable_self_registration,
                         joining_code=joining_code, 
                         enable_link_sharing=enable_link_sharing)


# Route to update REORDERING (POST request)
@app.route('/update_reordering', methods=['POST'])
@admin_required
def update_reordering():
    reordering = request.form.get('reordering', 'true').strip()
    set_key(dotenv_path, "REORDERING", reordering)
    return redirect(url_for('setup_advanced'))

# Route to update IMGENABLED (POST request)
@app.route('/update_images', methods=['POST'])
@admin_required
def update_images():
    images = request.form.get('images', 'true').strip()
    set_key(dotenv_path, "IMGENABLED", images)
    return redirect(url_for('setup_advanced'))

@app.route('/update_budget_setting', methods=['POST'])
@admin_required
def update_budget_setting():
    enable_budget = request.form.get('enable_budget', 'true').lower() == 'true'
    set_key(dotenv_path, "ENABLE_BUDGET", str(enable_budget).lower())
    flash(_('Budget settings updated!'), 'success')
    return redirect(url_for('setup_advanced'))

@app.route('/reset_all_budgets', methods=['POST'])
@admin_required
def reset_all_budgets():
    save_budgets(empty_budgets())
    flash(_('All budgets, expenses and reimbursements have been reset.'), 'success')
    return redirect(url_for('setup_advanced'))

# --- Discord bot (one channel per recipient, see discord_bot.py) ------------------------------

@app.route('/update_discord_setting', methods=['POST'])
@admin_required
def update_discord_setting():
    enable_discord = request.form.get('enable_discord', 'false').lower() == 'true'
    set_env_variable("ENABLE_DISCORD", str(enable_discord).lower())
    flash(_('Discord settings updated!'), 'success')
    return redirect(url_for('setup_advanced'))


def request_root_url():
    """Root URL of the app as the browser sees it (scheme from the reverse proxy, as for share links)."""
    scheme = request.headers.get('X-Forwarded-Proto', request.scheme).split(',')[0].strip()
    return url_for('index', _external=True, _scheme=scheme).rstrip('/')


def save_default_public_url():
    """Links in the alerts need the public URL: on a first binding, keep the one the page suggested,
    if it is an HTTPS address (not http://localhost or a local IP the admin happens to browse on)."""
    url = request_root_url()
    if not discord_bot.discord_settings()['public_url'] and url.startswith('https://'):
        set_env_variable('APP_PUBLIC_URL', url)


@app.route('/setup_discord')
@admin_required
def setup_discord():
    settings = discord_bot.discord_settings()
    state = discord_bot.load_discord()
    users = load_users()
    recipients = sorted(discord_bot.eligible_recipients(users), key=lambda u: (u.get('full_name') or u['username']).lower())
    names = {user['username']: user.get('full_name') or user['username'] for user in users}

    # Servers and text channels the bot can see (nothing is listed before the token is set)
    guilds, api_error = [], None
    if settings['bot_token']:
        try:
            guilds = discord_bot.list_all_channels()
        except discord_bot.DiscordError as e:
            api_error = str(e)
    free_channels, suggestions = [], []
    for guild in guilds:
        for channel in guild['channels']:
            if channel['id'] in state['channels']:
                continue
            free_channels.append({'guild': guild, 'channel': channel})
            suggested = discord_bot.suggest_recipient(channel['name'], users)
            if suggested:
                suggestions.append({'guild': guild, 'channel': channel, 'recipient': suggested})

    public_url = settings['public_url'] or request_root_url()
    return render_template(
        'setup_discord.html',
        enabled=discord_bot.discord_enabled(),
        settings=settings,
        configured=discord_bot.is_configured(settings),
        masked_token=discord_bot.masked_token(settings['bot_token']),
        public_url=public_url,
        interactions_url=public_url + url_for('discord_interactions'),
        invite_url=discord_bot.invite_url(settings['application_id']) if settings['application_id'] else None,
        bound=sorted(state['channels'].items(), key=lambda item: (item[1].get('guild_name') or '', item[1].get('channel_name') or '')),
        suggestions=suggestions,
        free_channels=free_channels,
        recipients=recipients,
        names=names,
        api_error=api_error,
        guild_errors=[guild for guild in guilds if guild.get('error')],
        birthday_days=discord_bot.birthday_days(),
        max_birthday_days=discord_bot.MAX_BIRTHDAY_DAYS,
    )


@app.route('/setup_discord/credentials', methods=['POST'])
@admin_required
def setup_discord_credentials():
    application_id = request.form.get('application_id', '').strip()
    public_key = request.form.get('public_key', '').strip()
    bot_token = request.form.get('bot_token', '').strip()

    errors = []
    if not discord_bot.is_snowflake(application_id):
        errors.append(_('The application ID must be a number.'))
    if not discord_bot.valid_public_key(public_key):
        errors.append(_('The public key must be 64 hexadecimal characters.'))
    if not bot_token and not discord_bot.discord_settings()['bot_token']:
        errors.append(_('The bot token is required.'))
    if errors:
        for error in errors:
            flash(error, 'danger')
        return redirect(url_for('setup_discord'))

    set_env_variable('DISCORD_APPLICATION_ID', application_id)
    set_env_variable('DISCORD_PUBLIC_KEY', public_key.lower())
    if bot_token:  # an empty field keeps the current token (it is never shown back)
        set_env_variable('DISCORD_BOT_TOKEN', bot_token)
    flash(_('Discord settings saved.'), 'success')
    return redirect(url_for('setup_discord'))


@app.route('/setup_discord/public_url', methods=['POST'])
@admin_required
def setup_discord_public_url():
    # Separate from the bot credentials: channels bound by webhook need no Discord application
    public_url = request.form.get('public_url', '').strip().rstrip('/')
    if not discord_bot.valid_public_url(public_url):
        flash(_('The public URL must start with https:// (or http://).'), 'danger')
    else:
        set_env_variable('APP_PUBLIC_URL', public_url)
        flash(_('Discord settings saved.'), 'success')
    return redirect(url_for('setup_discord'))


@app.route('/setup_discord/birthdays', methods=['POST'])
@admin_required
def setup_discord_birthdays():
    value = request.form.get('birthday_days', '').strip()
    if not re.fullmatch(r'[0-9]{1,3}', value) or int(value) > discord_bot.MAX_BIRTHDAY_DAYS:
        flash(_('The number of days must be a whole number from 0 to %(max)d.', max=discord_bot.MAX_BIRTHDAY_DAYS), 'danger')
    else:
        set_env_variable('DISCORD_BIRTHDAY_DAYS', str(int(value)))
        flash(_('Discord settings saved.'), 'success')
    return redirect(url_for('setup_discord'))


MAX_WEBHOOKS_PER_PASTE = 30


@app.route('/setup_discord/webhooks/preview', methods=['POST'])
@admin_required
def setup_discord_webhooks_preview():
    """Step 1 of the binding by webhook: read every pasted webhook and suggest a person from its name."""
    lines = [line.strip() for line in request.form.get('webhook_urls', '').splitlines() if line.strip()]
    if not lines:
        flash(_('Paste at least one webhook URL.'), 'danger')
        return redirect(url_for('setup_discord'))
    if len(lines) > MAX_WEBHOOKS_PER_PASTE:
        flash(_('At most %(count)s webhook URLs at a time.', count=MAX_WEBHOOKS_PER_PASTE), 'danger')
        return redirect(url_for('setup_discord'))

    users = load_users()
    bound = discord_bot.load_discord()['channels']
    rows, errors, seen = [], [], set()
    for number, line in enumerate(lines, start=1):
        parsed = discord_bot.parse_webhook_url(line)
        if not parsed:
            # The line is not shown back: it may hold a webhook token
            errors.append(_('Line %(number)s is not a Discord webhook URL.', number=number))
            continue
        if parsed in seen:
            continue
        seen.add(parsed)
        try:
            webhook = discord_bot.fetch_webhook(*parsed)
        except discord_bot.DiscordError as e:
            errors.append(_('Line %(number)s: %(error)s', number=number, error=str(e)))
            continue
        rows.append({
            'url': line, 'name': webhook['name'], 'masked': discord_bot.masked_webhook(webhook),
            'channel_id': webhook['channel_id'],
            'guild_id': webhook['guild_id'], 'bound': webhook['channel_id'] in bound,
            'suggested': discord_bot.suggest_webhook_recipient(webhook['name'], users),
        })
    recipients = sorted(discord_bot.eligible_recipients(users), key=lambda u: (u.get('full_name') or u['username']).lower())
    response = make_response(render_template('setup_discord_webhooks.html', rows=rows, errors=errors, recipients=recipients))
    response.headers['Cache-Control'] = 'no-store'  # the page holds the webhook URLs
    return response


@app.route('/setup_discord/webhooks/bind', methods=['POST'])
@admin_required
def setup_discord_webhooks_bind():
    """Step 2: bind the channels of the webhooks given a person (each webhook is read again)."""
    if request.form.get('confirm') != 'on':
        flash(_('Confirm that each person cannot read the channel chosen for them.'), 'danger')
        return redirect(url_for('setup_discord'))
    users = load_users()
    try:
        count = min(int(request.form.get('count', 0)), MAX_WEBHOOKS_PER_PASTE)
    except ValueError:
        count = 0
    done, problems, bound_any = [], [], False
    for index in range(count):
        recipient = request.form.get(f'recipient_{index}', '')
        if not recipient:
            continue  # ignored by the admin
        parsed = discord_bot.parse_webhook_url(request.form.get(f'url_{index}', ''))
        if not parsed or not discord_bot.is_eligible(recipient, users):
            problems.append(_('Row %(number)s: invalid webhook or person.', number=index + 1))
            continue
        try:
            webhook = discord_bot.fetch_webhook(*parsed)
        except discord_bot.DiscordError as e:
            problems.append(_('Row %(number)s: %(error)s', number=index + 1, error=str(e)))
            continue
        if webhook['channel_id'] != request.form.get(f'channel_{index}'):
            # Moved to another channel since the review: the admin confirmed another channel
            problems.append(_('Webhook %(name)s now posts in another channel: check it again.', name=webhook['name']))
            continue
        if not discord_bot.bind_webhook(webhook, recipient, request.form.get(f'language_{index}', ''), session['username']):
            problems.append(_('Webhook %(name)s: this channel is already bound.', name=webhook['name']))
            continue
        bound_any = True
        error = discord_bot.post_warning(webhook['channel_id'], recipient, users)
        if error:
            problems.append(_('Webhook %(name)s bound, but the warning could not be posted: %(error)s',
                              name=webhook['name'], error=error))
        else:
            done.append(get_full_name(recipient))
    if bound_any:
        save_default_public_url()
    if done:
        flash(_('Channels bound by webhook for: %(names)s. Pin the warning posted in each channel if you can: a webhook cannot pin it.',
                names=', '.join(done)), 'success')
    for problem in problems:
        flash(problem, 'danger')
    if not done and not problems:
        flash(_('No webhook was bound: choose a person for at least one.'), 'warning')
    return redirect(url_for('setup_discord'))


@app.route('/setup_discord/bind', methods=['POST'])
@admin_required
def setup_discord_bind():
    users = load_users()
    recipient = request.form.get('recipient', '')
    guild_id, _sep, channel_id = request.form.get('channel', '').partition(':')
    language = request.form.get('language', '')

    if not discord_bot.is_eligible(recipient, users):
        flash(_('Choose a person for this channel.'), 'danger')
        return redirect(url_for('setup_discord'))
    if request.form.get('confirm') != 'on':
        flash(_('Confirm that %(name)s cannot read this channel.', name=get_full_name(recipient)), 'danger')
        return redirect(url_for('setup_discord'))
    if not (discord_bot.is_snowflake(guild_id) and discord_bot.is_snowflake(channel_id)):
        flash(_('Channel not found.'), 'danger')
        return redirect(url_for('setup_discord'))

    # Only a text channel the bot really sees on that server can be bound
    try:
        guild = next((g for g in discord_bot.list_guilds() if g['id'] == guild_id), None)
        channel = guild and next((c for c in discord_bot.list_text_channels(guild_id) if c['id'] == channel_id), None)
    except discord_bot.DiscordError as e:
        flash(_('Discord error: %(error)s', error=str(e)), 'danger')
        return redirect(url_for('setup_discord'))
    if not channel:
        flash(_('Channel not found.'), 'danger')
        return redirect(url_for('setup_discord'))

    if not discord_bot.bind_channel(guild, channel, recipient, language, session['username']):
        flash(_('This channel is already bound: detach it first.'), 'danger')
        return redirect(url_for('setup_discord'))
    save_default_public_url()

    error = discord_bot.post_warning(channel_id, recipient, users)
    if error:
        flash(_('Channel #%(channel)s bound to %(name)s, but the warning could not be posted and pinned: %(error)s',
                channel=channel['name'], name=get_full_name(recipient), error=error), 'warning')
    else:
        flash(_('Channel #%(channel)s bound to %(name)s.', channel=channel['name'], name=get_full_name(recipient)), 'success')
    return redirect(url_for('setup_discord'))


@app.route('/setup_discord/unbind/<channel_id>', methods=['POST'])
@admin_required
def setup_discord_unbind(channel_id):
    removed = discord_bot.unbind_channel(channel_id)
    if removed and removed.get('kind') == 'webhook':
        flash(_('Channel detached. Also delete its webhook in Discord (Edit Channel → Integrations): its URL still lets anyone post there.'), 'success')
    elif removed:
        flash(_('Channel detached.'), 'success')
    else:
        flash(_('Channel not found.'), 'danger')
    return redirect(url_for('setup_discord'))


@app.route('/setup_discord/language/<channel_id>', methods=['POST'])
@admin_required
def setup_discord_language(channel_id):
    if discord_bot.set_channel_language(channel_id, request.form.get('language', '')):
        flash(_('Channel language updated.'), 'success')
    else:
        flash(_('Channel not found.'), 'danger')
    return redirect(url_for('setup_discord'))


@app.route('/setup_discord/test/<channel_id>', methods=['POST'])
@admin_required
def setup_discord_test(channel_id):
    error = discord_bot.send_test(channel_id, load_users())
    if error:
        flash(_('The test message could not be sent: %(error)s', error=error), 'danger')
    else:
        flash(_('Test message sent.'), 'success')
    return redirect(url_for('setup_discord'))


@app.route('/discord/interactions', methods=['POST'])
def discord_interactions():
    """Called by Discord, not by browsers: every request must carry a valid signature."""
    settings = discord_bot.discord_settings()
    if not discord_bot.verify_signature(settings['public_key'], request.headers.get('X-Signature-Ed25519'),
                                        request.headers.get('X-Signature-Timestamp'), request.get_data(cache=True)):
        return jsonify({'error': 'invalid request signature'}), 401
    interaction = request.get_json(silent=True) or {}
    if interaction.get('type') == 1:  # PING, sent by Discord when the endpoint URL is saved
        return jsonify({'type': 1})

    with force_locale(discord_bot.channel_language((interaction.get('locale') or '')[:2])):
        if not discord_bot.discord_enabled():
            content = _('The Discord bot is disabled on this instance.')
        else:
            content = _('This command is not available yet.')
    return jsonify({'type': 4, 'data': {'content': content, 'flags': 64, 'allowed_mentions': {'parse': []}}})


@app.route('/rundl')
def run_script():
    try:
        # Call the function and get the number of removed gift ideas
        removed_count = delete_old_gift_ideas()

        # Prepare the output message
        script_output = _("Successfully removed %(count)s gift ideas.", count=removed_count)

        # Return the output to the user
        return render_template('script_output.html', script_output=script_output)

    except Exception as e:
        error_message = _("Error occurred while running delete_old_gift_ideas: %(error)s", error=e) + "\n\n"
        return render_template('script_output.html', script_output=error_message)
    


@app.route('/fetch_og_image', methods=['GET'])
@login_required  # not guest_allowed: guests cannot add or edit ideas
def get_og_image():
    url = request.args.get('url')
    if not url:
        return jsonify({"error": _("URL parameter is required")}), 400

    og_image_url = fetch_og_image(url)
    if og_image_url:
        return jsonify({"og_image_url": og_image_url})
    else:
        return jsonify({"error": _("No OG image found")}), 404    

@app.route('/manage_guest_users', methods=['GET', 'POST'])
@admin_required
def manage_guest_users():
    users = load_users()
    
    if request.method == 'POST':
        display_name = request.form.get('display_name')
        password = request.form.get('password')
        access_type = request.form.get('access_type', 'family')
        
        # Generate guest username
        base_username = "guest_" + display_name.lower().replace(' ', '_').replace("'", "")
        username = base_username
        counter = 1
        
        # Ensure unique username
        while any(user['username'] == username for user in users):
            username = f"{base_username}_{counter}"
            counter += 1
        
        # Create guest user
        new_guest = {
            "username": username,
            "password": password_hash(password),
            "full_name": display_name,
            "admin": False,
            "guest": True,
            "access_type": access_type,
            "groups": [],
            "access_users": []
        }
        
        # Set access based on type
        if access_type == 'family':
            new_guest['groups'] = request.form.getlist('access_groups')
        else:  # people access
            new_guest['access_users'] = request.form.getlist('access_users')
        
        users.append(new_guest)
        save_users(users)
        flash(_('Guest user created successfully!'), 'success')
        return redirect(url_for('manage_guest_users'))
    
    # Get all available groups and users for the form
    all_groups = sorted(set(
        group for user in users 
        for group in user.get('groups', [])
    ))
    
    # Get non-guest users for people access
    all_users = [user for user in users if not user.get('guest')]
    
    # Get existing guest users
    guest_users = [user for user in users if user.get('guest')]
    
    return render_template('manage_guest_users.html', 
                         guest_users=guest_users,
                         all_groups=all_groups,
                         all_users=all_users)


@app.route('/delete_guest_user/<path:username>', methods=['POST'])
@admin_required
def delete_guest_user(username):
    users = load_users()
    gift_ideas_data = load_gift_ideas()
    
    # Find the guest user before deleting to get their details
    guest_user = next((user for user in users if user['username'] == username), None)
    
    if guest_user:
        # 1. Remove the guest user
        users = [user for user in users if user['username'] != username]
        
        # 2. Delete entirely the gift ideas that were bought by this guest
        updated_gift_ideas = []
        deleted_count = 0
        
        for idea in gift_ideas_data:
            if idea.get('bought_by') == username:
                # Skip adding this idea to the updated list (effectively deleting it)
                deleted_count += 1
                continue
            updated_gift_ideas.append(idea)
        
        # Save both updated datasets
        save_users(users)
        save_gift_ideas(updated_gift_ideas)
        
        flash(_('Guest user %(username)s deleted successfully! %(count)s purchased gift ideas deleted.', username=username, count=deleted_count), 'success')
    else:
        flash(_('Guest user not found.'), 'danger')
    
    return redirect(url_for('manage_guest_users'))


@app.route('/guest_login', methods=['POST'])
def guest_login():
    password = request.form['password']
    
    users = load_users()
    
    # Look for a guest user with matching password
    for user in users:
        if user.get('guest') and verify_password(user['password'], password):
            session['username'] = user['username']
            flash(_('Guest login successful!'), 'login_success')
            return redirect(url_for('dashboard'))
    
    flash(_('Invalid guest password'), 'login_error')
    return redirect(url_for('login'))

@app.route('/update_currency_settings', methods=['POST'])
@admin_required
def update_currency_settings():
    symbol = request.form.get('currency_symbol', '$')
    position = request.form.get('currency_position', 'before')
    
    set_key(dotenv_path, "CURRENCY_SYMBOL", symbol)
    set_key(dotenv_path, "CURRENCY_POSITION", position)
    
    flash(_('Currency settings updated! Please restart to see changes'), 'success')
    return redirect(url_for('setup_advanced'))

@app.route('/update_self_registration_settings', methods=['POST'])
@admin_required
def update_self_registration_settings():
    """Update self-registration settings"""
    enable_self_registration = request.form.get('enable_self_registration', 'false')
    joining_code = request.form.get('joining_code', '')
    
    set_key(dotenv_path, "ENABLE_SELF_REGISTRATION", enable_self_registration)
    set_key(dotenv_path, "JOINING_CODE", joining_code)
    
    flash(_('Self-registration settings updated successfully!'), 'success')
    return redirect(url_for('setup_advanced'))

@app.route('/manage_shared_lists', methods=['GET', 'POST'])
@login_required
def manage_shared_lists():
    users = load_users()
    
    if request.method == 'POST':
        # Handle creating new shared list
        list_name = request.form['list_name']
        members = request.form.getlist('members')
        avatar = request.form.get('avatar', 'icons/avatar1.png')  # Default to avatar1
        

        sanitized_name = list_name.lower().replace(' ', '_')
        # Remove characters that break URLs without using re
        problematic_chars = ['/', '\\', '?', '#', '&', '=', '+']
        for char in problematic_chars:
            sanitized_name = sanitized_name.replace(char, '')
        # Generate unique username for shared list
        base_username = f"shared_{sanitized_name}"
        username = base_username
        counter = 1
        
        while any(user['username'] == username for user in users):
            username = f"{base_username}_{counter}"
            counter += 1
        
        # Create shared list user
        shared_list_user = {
            "username": username,
            "full_name": list_name,
            "admin": False,
            "guest": False,
            "shared_list": True,
            "list_owner": session['username'],
            "list_members": members + [session['username']],  # Include creator
            "avatar": avatar  # Add the selected avatar
        }
        
        users.append(shared_list_user)
        save_users(users)
        flash(_('Shared list "%(name)s" created successfully!', name=list_name), 'success')
        return redirect(url_for('manage_shared_lists'))
    
    # Get available users for creating new lists
    current_user_data = next((user for user in users if user["username"] == session['username']), None)
    current_user_groups = current_user_data.get("groups", [])
    
    if not current_user_groups:
        available_users = [user for user in users if not user.get('guest') and not user.get('shared_list')]
    else:
        available_users = [
            user for user in users 
            if (not user.get("groups") or any(group in current_user_groups for group in user.get("groups", [])))
            and not user.get('guest') and not user.get('shared_list')
        ]
    
    # Get existing shared lists for management
    shared_lists = [
        user for user in users 
        if user.get('shared_list') and session['username'] in user.get('list_members', [])
    ]
    
    return render_template('manage_shared_lists.html', 
                         available_users=available_users, 
                         shared_lists=shared_lists)

# Keep the delete route separate
@app.route('/delete_shared_list/<path:list_username>', methods=['POST'])
@login_required
def delete_shared_list(list_username):
    users = load_users()
    gift_ideas = load_gift_ideas()
    
    # Find the shared list
    shared_list = next((user for user in users if user['username'] == list_username), None)
    
    if not shared_list:
        flash(_('Shared list not found.'), 'danger')
        return redirect(url_for('manage_shared_lists'))
    
    # Check if current user is the owner
    if shared_list.get('list_owner') != session['username']:
        flash(_('Only the list owner can delete this shared list.'), 'danger')
        return redirect(url_for('manage_shared_lists'))
    
    # Remove shared list user
    users = [user for user in users if user['username'] != list_username]
    save_users(users)
    
    # Remove all ideas associated with this shared list
    updated_gift_ideas = [idea for idea in gift_ideas if idea['user_id'] != list_username]
    save_gift_ideas(updated_gift_ideas)
    
    flash(_('Shared list "%(name)s" deleted successfully!', name=shared_list["full_name"]), 'success')
    return redirect(url_for('manage_shared_lists'))

@app.route('/edit_shared_list_members/<path:list_username>', methods=['POST'])
@login_required
def edit_shared_list_members(list_username):
    users = load_users()
    
    # Find the shared list
    shared_list = next((user for user in users if user['username'] == list_username), None)
    
    if not shared_list:
        flash(_('Shared list not found.'), 'danger')
        return redirect(url_for('manage_shared_lists'))
    
    # Check if current user is the owner
    if shared_list.get('list_owner') != session['username']:
        flash(_('Only the list owner can edit members.'), 'danger')
        return redirect(url_for('manage_shared_lists'))
    
    # Get selected members and always include the owner
    new_members = request.form.getlist('members')
    if session['username'] not in new_members:
        new_members.append(session['username'])
    
    # Update the shared list members
    shared_list['list_members'] = new_members
    save_users(users)
    
    flash(_('Members updated for "%(name)s"!', name=shared_list["full_name"]), 'success')
    return redirect(url_for('manage_shared_lists'))


@app.route('/update_link_sharing', methods=['POST'])
@admin_required
def update_link_sharing():
    """Update global link sharing setting"""
    enable_link_sharing = request.form.get('enable_link_sharing', 'false').lower() == 'true'
    
    set_key(dotenv_path, "ENABLE_LINK_SHARING", str(enable_link_sharing).lower())
    
    flash(_('Link sharing settings updated!'), 'success')
    return redirect(url_for('setup_advanced'))


@app.route('/manage_sharing', methods=['GET', 'POST'])
@login_required
def manage_sharing():

    if not read_env_variable('ENABLE_LINK_SHARING', 'true').lower() == 'true':
        flash(_('Link sharing feature is currently disabled by administrator.'), 'danger')
        return redirect(url_for('dashboard'))


    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    
    if not current_user:
        flash(_('User not found'), 'danger')
        return redirect(url_for('dashboard'))
    
    # Get the target entity (user or shared list) for which we're managing sharing
    target_username = request.args.get('for', session['username'])
    target_entity = next((user for user in users if user['username'] == target_username), None)
    
    if not target_entity:
        flash(_('Target not found'), 'danger')
        return redirect(url_for('dashboard'))
    
    # Check permissions
    if target_entity.get('shared_list'):
        # For shared lists, check if current user is a member
        if session['username'] not in target_entity.get('list_members', []):
            flash(_('You are not a member of this shared list'), 'danger')
            return redirect(url_for('dashboard'))
    else:
        # For individual users, only the user themselves can manage sharing
        if target_username != session['username']:
            flash(_('You can only manage your own sharing settings'), 'danger')
            return redirect(url_for('dashboard'))
    
    # Initialize sharing structure if it doesn't exist
    if 'sharing' not in target_entity:
        target_entity['sharing'] = {'public_links': []}
    
    if request.method == 'POST':
        # Create new share link
        if 'create_link' in request.form:
            link_name = request.form.get('link_name', 'My Gift List')
            days_valid = int(request.form.get('days_valid', 30))
            allow_purchases = request.form.get('allow_purchases', 'false') == 'true'
            
            new_link = {
                'token': generate_share_token(),
                'created_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
                'expires_at': (datetime.now() + timedelta(days=days_valid)).strftime('%Y-%m-%d %H:%M:%S'),
                'is_active': True,
                'name': link_name,
                'created_by': session['username'],
                'allow_purchases': allow_purchases,  # New field
                'visitor_purchases': []  # Track visitor purchases
            }
            
            target_entity['sharing']['public_links'].append(new_link)
            save_users(users)
            flash(_('New share link created!'), 'success')
        
        # Toggle link status
        elif 'toggle_link' in request.form:
            token = request.form['token']
            for link in target_entity['sharing']['public_links']:
                if link['token'] == token:
                    link['is_active'] = not link['is_active']
                    save_users(users)
                    flash(_('Share link activated!') if link['is_active'] else _('Share link deactivated!'), 'success')
                    break
        
        # Extend expiration date
        elif 'extend_link' in request.form:
            token = request.form['token']
            additional_days = int(request.form.get('additional_days', 30))
            
            for link in target_entity['sharing']['public_links']:
                if link['token'] == token:
                    current_expiry = datetime.strptime(link['expires_at'], '%Y-%m-%d %H:%M:%S')
                    new_expiry = current_expiry + timedelta(days=additional_days)
                    link['expires_at'] = new_expiry.strftime('%Y-%m-%d %H:%M:%S')
                    save_users(users)
                    flash(_('Share link extended by %(days)s days! New expiry: %(expiry)s', days=additional_days, expiry=new_expiry.strftime("%Y-%m-%d")), 'success')
                    break
        
        # Delete link
        elif 'delete_link' in request.form:
            token = request.form['token']
            target_entity['sharing']['public_links'] = [
                link for link in target_entity['sharing']['public_links'] 
                if link['token'] != token
            ]
            save_users(users)
            flash(_('Share link deleted!'), 'success')
    
    # Get all shared lists where current user is a member (for navigation)
    user_shared_lists = [
        user for user in users 
        if user.get('shared_list') and session['username'] in user.get('list_members', [])
    ]
    
    return render_template('manage_sharing.html', 
                         sharing_data=target_entity['sharing'],
                         target_entity=target_entity,
                         user_shared_lists=user_shared_lists,
                         current_target=target_username,
                         datetime=datetime)  # Add this line

@app.route('/shared/<token>')
def shared_list(token):
    """Public view of a shared gift list or individual user list"""
    if not link_sharing_enabled():
        return render_template('shared_list_expired.html'), 404

    users = load_users()
    gift_ideas_data = load_gift_ideas()

    # Find the entity (user or shared list) that owns this share token
    share_owner, active_link, usable = find_share_link(users, token)

    if not share_owner:
        return render_template('shared_list_expired.html'), 404

    if not usable:
        return render_template('shared_list_expired.html'), 410  # 410 Gone (expired or deactivated)

    # Get gift ideas for the share owner (could be individual user or shared list)
    user_gift_ideas = [
        idea for idea in gift_ideas_data 
        if idea['user_id'] == share_owner['username']
    ]
    
    # Surprise rule: when the list owner opens their own link while logged in, show it like /my_ideas:
    # only the ideas they added themselves, nothing bought, and no purchase buttons.
    if session.get('username') == share_owner['username']:
        user_gift_ideas = [dict(idea, bought_by=None) for idea in user_gift_ideas
                           if idea.get('added_by') == share_owner['username']]
        active_link = dict(active_link, allow_purchases=False)

    # Sort by priority
    user_gift_ideas.sort(key=lambda x: (x.get('priority', float('inf')), x['gift_idea_id']))
    
    # Get currency formatting for display
    imgenabled = read_env_variable('IMGENABLED', 'true').lower() == 'true'
    
    return render_template('shared_list_public.html',
                         gift_ideas=user_gift_ideas,
                         share_owner=share_owner,
                         share_link=active_link,
                         imgenabled=imgenabled,
                         get_full_name=get_full_name,
                         format_currency=format_currency)

@app.route('/shared/<token>/mark_bought/<int:idea_id>', methods=['POST'])
def mark_shared_bought(token, idea_id):
    """Allow visitors to mark items as bought in shared lists"""
    # Same gating as the public page: link sharing enabled, link known, active and not expired
    if not link_sharing_enabled():
        return jsonify({'error': _('Share link not found or expired')}), 404

    users = load_users()
    gift_ideas_data = load_gift_ideas()

    share_owner, active_link, usable = find_share_link(users, token)
    if not usable:
        return jsonify({'error': _('Share link not found or expired')}), 404
    
    # The logged-in list owner cannot buy from their own link (the answer would reveal what is bought)
    if not active_link.get('allow_purchases', False) or session.get('username') == share_owner['username']:
        return jsonify({'error': _('Purchases not allowed for this share link')}), 403
    
    # Find the gift idea
    idea = find_idea_by_id(gift_ideas_data, idea_id)
    if not idea or idea['user_id'] != share_owner['username']:
        return jsonify({'error': _('Gift idea not found')}), 404
    
    # Get visitor name from request
    visitor_name = str((request.get_json(silent=True) or {}).get('visitor_name') or '').strip()
    if not visitor_name:
        return jsonify({'error': _('Visitor name is required')}), 400
    
    # Generate unique visitor ID
    visitor_id = secrets.token_urlsafe(16)
    
    # Mark as bought by visitor
    if not idea.get('bought_by'):
        idea['bought_by'] = f"visitor:{visitor_name}"
        idea['date_bought'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        idea.pop('date_bought_unknown', None)
        idea['visitor_id'] = visitor_id
        
        # Track visitor purchase
        if 'visitor_purchases' not in active_link:
            active_link['visitor_purchases'] = []
        active_link['visitor_purchases'].append({
            'idea_id': idea_id,
            'visitor_name': visitor_name,
            'visitor_id': visitor_id,
            'date': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        })
        
        save_gift_ideas(gift_ideas_data)
        save_users(users)
        discord_bot.enqueue('bought', idea, idea['bought_by'])

        return jsonify({
            'success': True, 
            'message': 'Item marked as purchased',
            'visitor_id': visitor_id
        })
    else:
        return jsonify({'error': _('Item already purchased')}), 400

@app.route('/shared/<token>/mark_not_bought/<int:idea_id>', methods=['POST'])
def mark_shared_not_bought(token, idea_id):
    """Allow visitors to unmark items as bought"""
    # Same gating as the public page: link sharing enabled, link known, active and not expired
    if not link_sharing_enabled():
        return jsonify({'error': _('Share link not found or expired')}), 404

    users = load_users()
    gift_ideas_data = load_gift_ideas()

    share_owner, active_link, usable = find_share_link(users, token)
    if not usable:
        return jsonify({'error': _('Share link not found or expired')}), 404
    
    # Find the gift idea
    idea = find_idea_by_id(gift_ideas_data, idea_id)
    # Ideas others added are hidden from the logged-in list owner: answer as for an unknown idea
    hidden_from_owner = session.get('username') == share_owner['username'] and idea and idea.get('added_by') != share_owner['username']
    if not idea or idea['user_id'] != share_owner['username'] or hidden_from_owner:
        return jsonify({'error': _('Gift idea not found')}), 404
    
    # Get visitor ID from request
    visitor_id = (request.get_json(silent=True) or {}).get('visitor_id')
    if not visitor_id:
        return jsonify({'error': _('Visitor ID required')}), 400
    
    # Check if this visitor made the purchase
    # bought_by is null (not missing) on ideas that are not bought
    if (idea.get('bought_by') or '').startswith('visitor:') and idea.get('visitor_id') == visitor_id:
        buyer = idea['bought_by']
        idea['bought_by'] = None
        idea.pop('date_bought', None)
        idea.pop('date_bought_unknown', None)
        idea.pop('visitor_id', None)
        
        # Remove from visitor purchases tracking
        if 'visitor_purchases' in active_link:
            active_link['visitor_purchases'] = [
                purchase for purchase in active_link['visitor_purchases']
                if purchase['idea_id'] != idea_id
            ]
        
        save_gift_ideas(gift_ideas_data)
        save_users(users)
        discord_bot.enqueue('cancelled', idea, buyer)

        return jsonify({'success': True, 'message': 'Purchase cancelled'})
    else:
        return jsonify({'error': _('You can only cancel your own purchases')}), 403
    
@app.route('/table_view')
@login_required
def table_view():
    users = load_users()
    ideas = load_gift_ideas()
    current_user_username = session['username']
    current_user = next((user for user in users if user['username'] == current_user_username), None)

    # Same lists as /user_gift_ideas accepts (dashboard users, plus shared lists the user is a member of)
    visible_users = [user for user in users if can_view_list(current_user, user['username'], users)]

    # Create a dictionary to store gifts for each user
    user_gifts = {user['username']: [] for user in visible_users}

    for idea in ideas:
        # Surprise rule: in their own column, users only see the ideas they added themselves (as on /my_ideas)
        if idea['user_id'] == current_user_username and idea.get('added_by') != current_user_username:
            continue
        if idea['user_id'] in user_gifts:
            user_gifts[idea['user_id']].append(idea)

    # Budget summary under each name (not in the user's own column)
    budgets = load_budgets() if budget_enabled() else None
    budget_summaries = {}
    for user in visible_users:
        if budgets is not None and can_see_budget(current_user, user['username'], users):
            budget_summaries[user['username']] = budget_summary(budgets, user['username'], current_user_username)

    # Filters and sort order from the query string. The bought filter never applies to the user's own
    # column: it would tell them which of their ideas were bought.
    filters = parse_table_filters(request.args)

    # Prepare data for the template
    table_data = []
    for user in visible_users:
        gifts = filter_ideas(user_gifts[user['username']], filters,
                             apply_bought=user['username'] != current_user_username)
        gifts = sort_ideas(gifts, filters['sort'])
        summary = budget_summaries.get(user['username'])
        has_budget = bool(summary and summary['shown'])
        table_data.append({
            'full_name': user['full_name'],
            'username': user['username'],
            'gifts': gifts,
            'budget': summary,
            'has_budget': has_budget,
            # Narrow column when there is nothing to show: no idea and no budget summary
            'narrow': not gifts and not has_budget,
            # The name links to the list unless that page would redirect to /noidea (no idea at all,
            # filters aside, and no budget block)
            'has_list_page': bool(user_gifts[user['username']]) or user['username'] in budget_summaries,
            # Target of the name and idea links (one's own list is shown as on /my_ideas)
            'list_url': url_for('my_ideas') if user['username'] == current_user_username
                        else url_for('user_gift_ideas', selected_user_id=user['username']),
        })

    # Find the maximum number of gifts for any user (at least one row, for the "No ideas" cells)
    max_gifts = 0
    if table_data:
        max_gifts = max(1, max(len(user['gifts']) for user in table_data))

    return render_template('table_view.html', users=table_data, max_gifts=max_gifts, current_user_username=current_user_username,
                           filters=filters)


# BUDGETS AND COST SHARING
def budget_recipient_or_404(recipient):
    """(current user, recipient user) records, if the current user may see the budget of
    recipient's list; 404 otherwise (also for the recipient themselves, so they cannot tell
    whether an entry exists)."""
    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    if not budget_enabled() or not can_see_budget(current_user, recipient, users):
        abort(404)
    return current_user, next(user for user in users if user['username'] == recipient)


@app.route('/budget/<path:recipient>', methods=['POST'])
@login_required
def set_budget(recipient):
    current_user, recipient_user = budget_recipient_or_404(recipient)
    amount_text = request.form.get('amount', '')
    amount = parse_amount(amount_text)
    if amount_text.strip() and amount is None:
        flash(_('Invalid amount.'), 'danger')
        return redirect(url_for('user_gift_ideas', selected_user_id=recipient))

    budgets = load_budgets()
    if amount:
        recipient_entry(budgets, recipient, create_for=recipient_user)['budgets'][current_user['username']] = amount
        flash(_('Budget saved.'), 'success')
    else:
        # Removing creates no entry (it would fix the list's family before anything is recorded)
        entry = recipient_entry(budgets, recipient)
        if entry is not None:
            entry['budgets'].pop(current_user['username'], None)
        flash(_('Budget removed.'), 'success')
    save_budgets(budgets)
    return redirect(url_for('user_gift_ideas', selected_user_id=recipient))


@app.route('/budget_all', methods=['POST'])
@login_required
def set_budget_for_all():
    """Sets the user's budget on every list whose budget they may see (the dashboard cards),
    replacing the amounts already set: the special cases are then adjusted list by list."""
    if not budget_enabled():
        abort(404)
    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    amount = parse_amount(request.form.get('amount', ''))
    if not amount:
        flash(_('Invalid amount.'), 'budget-danger')
        return redirect(url_for('dashboard'))

    recipients = [user for user in users if can_see_budget(current_user, user['username'], users)]
    if not recipients:
        flash(_('No list to set a budget on.'), 'budget-danger')
        return redirect(url_for('dashboard'))
    budgets = load_budgets()
    for recipient in recipients:
        recipient_entry(budgets, recipient['username'], create_for=recipient)['budgets'][current_user['username']] = amount
    save_budgets(budgets)
    flash(ngettext('Budget of %(amount)s set on %(num)d list. Adjust the special cases on each list.',
                   'Budget of %(amount)s set on %(num)d lists. Adjust the special cases on each list.',
                   len(recipients), amount=format_currency(format_cents(to_cents(amount)))), 'budget-success')
    return redirect(url_for('dashboard'))


@app.route('/budget/<path:recipient>/expense', methods=['POST'])
@login_required
def add_budget_expense(recipient):
    current_user, recipient_user = budget_recipient_or_404(recipient)
    amount = parse_amount(request.form.get('amount', ''))
    label = request.form.get('label', '').strip()[:100]
    if not amount:
        flash(_('Invalid amount.'), 'danger')
        return redirect(url_for('user_gift_ideas', selected_user_id=recipient, _anchor='budget-detail'))

    budgets = load_budgets()
    add_expense(budgets, recipient_user, current_user['username'], amount, label)
    save_budgets(budgets)
    flash(_('Expense added.'), 'success')
    return redirect(url_for('user_gift_ideas', selected_user_id=recipient, _anchor='budget-detail'))


@app.route('/budget/<path:recipient>/expense/<int:expense_id>/delete', methods=['POST'])
@login_required
def delete_budget_expense(recipient, expense_id):
    current_user, _recipient_user = budget_recipient_or_404(recipient)
    budgets = load_budgets()
    entry = recipient_entry(budgets, recipient) or {'expenses': []}
    # Only one's own free expenses: the price of a bought idea is changed on /bought_items
    expense = next((e for e in entry['expenses'] if e['id'] == expense_id and e['paid_by'] == current_user['username']
                    and e.get('idea_id') is None), None)
    if expense:
        entry['expenses'].remove(expense)
        save_budgets(budgets)
        flash(_('Expense deleted.'), 'success')
    else:
        flash(_('Expense not found.'), 'danger')
    return redirect(url_for('user_gift_ideas', selected_user_id=recipient, _anchor='budget-detail'))


@app.route('/budget/<path:recipient>/reset', methods=['POST'])
@login_required
def reset_budget(recipient):
    _current_user, recipient_user = budget_recipient_or_404(recipient)
    budgets = load_budgets()
    entry = recipient_entry(budgets, recipient)
    # Reimbursements were made against this list's debts: dropping it alone would reverse them
    if entry is not None:
        scope = entry_scope(recipient, entry, {recipient: recipient_user})
        if any(settlement['scope'] == scope for settlement in budgets['settlements']):
            flash(_('Reimbursements are recorded in this family: close the family on the "Who owes whom" page instead.'), 'warning')
            return redirect(url_for('user_gift_ideas', selected_user_id=recipient, _anchor='budget-detail'))
    budgets['recipients'].pop(recipient, None)
    save_budgets(budgets)
    flash(_('Budgets and expenses for %(name)s have been reset.', name=get_full_name(recipient)), 'success')
    return redirect(url_for('user_gift_ideas', selected_user_id=recipient, _anchor='budget-detail'))


@app.route('/update_purchase/<int:idea_id>', methods=['POST'])
@login_required
def update_purchase(idea_id):
    """The buyer changes the price paid for an idea, or whether it is an individual gift."""
    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    idea = find_idea_by_id(load_gift_ideas(), idea_id)
    if (not budget_enabled() or not idea or idea['bought_by'] != session['username']
            or not can_see_budget(current_user, idea['user_id'], users)):
        flash(_('Idea not found'), 'danger')
        return redirect(url_for('bought_items'))

    price_text = request.form.get('price', '')
    price = parse_amount(price_text)
    if price_text.strip() and price is None:
        flash(_('Invalid amount.'), 'danger')
        return redirect(url_for('bought_items'))

    budgets = load_budgets()
    recipient_user = next(user for user in users if user['username'] == idea['user_id'])
    record_idea_purchase(budgets, recipient_user, idea, session['username'], price, request.form.get('individual') == 'on')
    save_budgets(budgets)
    flash(_('Purchase of "%(name)s" updated.', name=idea['gift_name']), 'success')
    return redirect(url_for('bought_items'))


def budget_scope_or_404(strict=False):
    """(users, current_user, budgets, scopes, scope) for the family overview; 404 when the feature is off.
    An unknown scope falls back to the user's first one, or is a 404 when strict (actions)."""
    if not budget_enabled():
        abort(404)
    users = load_users()
    current_user = next((user for user in users if user['username'] == session['username']), None)
    budgets = load_budgets()
    scopes = user_scopes(current_user, users, budgets)
    scope = request.values.get('scope')
    if scope not in scopes:
        if strict:
            abort(404)
        scope = scopes[0]
    return users, current_user, budgets, scopes, scope


@app.route('/budget_overview')
@login_required
def budget_overview():
    users, current_user, budgets, scopes, scope = budget_scope_or_404()
    username = current_user['username']
    transfers = scope_transfers(budgets, scope, users)
    is_member = scope in member_scopes(current_user)
    if not is_member:
        # Outside their own families, people only see what concerns them
        transfers = [t for t in transfers if username in t[:2]]
    names = person_names(users)
    return render_template(
        'budget_overview.html',
        scopes=scopes,
        scope=scope,
        all_scope=ALL_SCOPE,
        names=names,
        my_debts=[t for t in transfers if t[0] == username],
        owed_to_me=[t for t in transfers if t[1] == username],
        transfers=transfers,
        is_member=is_member,
        can_close=can_close_scope(current_user, scope, budgets, users),
        settlements=[s for s in reversed(budgets['settlements'])
                     if s['scope'] == scope and (is_member or username in (s['from'], s['to']))],
    )


@app.route('/budget_overview/settle', methods=['POST'])
@login_required
def budget_settle():
    users, current_user, budgets, scopes, scope = budget_scope_or_404(strict=True)
    payer, payee = request.form.get('from'), request.form.get('to')
    due = next((cents for debtor, creditor, cents in scope_transfers(budgets, scope, users)
                if debtor == payer and creditor == payee), 0)
    amount_text = request.form.get('amount', '')
    amount = parse_amount(amount_text) if amount_text.strip() else due / 100
    # Only the two people concerned record a reimbursement, at most what is due
    if current_user['username'] not in (payer, payee) or not due or not amount or to_cents(amount) > due:
        flash(_('This reimbursement cannot be recorded.'), 'danger')
    else:
        add_settlement(budgets, scope, payer, payee, amount)
        save_budgets(budgets)
        flash(_('Reimbursement recorded.'), 'success')
    return redirect(url_for('budget_overview', scope=scope))


@app.route('/budget_overview/close', methods=['POST'])
@login_required
def budget_close():
    users, current_user, budgets, scopes, scope = budget_scope_or_404(strict=True)
    if not can_close_scope(current_user, scope, budgets, users):
        abort(404)
    close_scope(budgets, scope, users)
    save_budgets(budgets)
    flash(_('Budgets, expenses and reimbursements of this family have been reset.'), 'success')
    return redirect(url_for('budget_overview', scope=scope))




if __name__ == "__main__":
    app.run(host='0.0.0.0', port=5000, debug=True)