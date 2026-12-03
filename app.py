import json
import os
import secrets
import hashlib
import hmac
import re
from datetime import datetime, date, time, timedelta
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from flask import Flask, render_template, redirect, url_for, flash, request, jsonify, session, abort
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import false as sa_false, inspect as sa_inspect, text as sa_text
from flask_login import LoginManager, login_user, logout_user, login_required, current_user, UserMixin
from flask_wtf import FlaskForm, CSRFProtect
from wtforms import (
    StringField, TextAreaField, DateField, PasswordField, SubmitField,
    SelectField, RadioField, IntegerField, BooleanField,
)
from wtforms.validators import DataRequired, Length, EqualTo, NumberRange, ValidationError, Optional, Regexp
from werkzeug.security import generate_password_hash, check_password_hash
from dotenv import load_dotenv
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address

load_dotenv()

import logging
from emailer import send_email, email_configured

logging.basicConfig(level=logging.INFO)

app = Flask(__name__)

# Deployment (Railway): the site sits behind an HTTPS proxy. Trust its X-Forwarded-*
# headers so Flask knows requests are https (needed for CSRF checks and secure cookies).
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

ON_RAILWAY = 'RAILWAY_ENVIRONMENT' in os.environ or 'RAILWAY_PROJECT_ID' in os.environ

app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'change-me-in-.env')
if ON_RAILWAY and app.config['SECRET_KEY'] == 'change-me-in-.env':
    raise RuntimeError('Set a SECRET_KEY environment variable before deploying.')

app.config['TURNSTILE_SITE_KEY'] = os.environ.get(
    'TURNSTILE_SITE_KEY', '0x4AAAAAAFycE5Bm7UFvW4Nc')
app.config['TURNSTILE_SECRET'] = os.environ.get('TURNSTILE_SECRET', '').strip()
TURNSTILE_TEST_SECRET = '1x0000000000000000000000000000000AA'
if ON_RAILWAY and app.config['TURNSTILE_SECRET'] == TURNSTILE_TEST_SECRET:
    raise RuntimeError('Do not use the Turnstile test secret in deployment.')
app.config['TURNSTILE_HOSTNAMES'] = {
    hostname.strip().lower().rstrip('.')
    for hostname in os.environ.get(
        'TURNSTILE_HOSTNAMES', 'localhost,127.0.0.1').split(',')
    if hostname.strip()
}
TURNSTILE_ACTION = 'event_submission'

# Cookies: HTTP-only always; "secure" (https only) when deployed or COOKIE_SECURE=1.
_secure_cookies = ON_RAILWAY or os.environ.get('COOKIE_SECURE') == '1'
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_SECURE=_secure_cookies,
    REMEMBER_COOKIE_SECURE=_secure_cookies,
    REMEMBER_COOKIE_HTTPONLY=True,
)

db_user = os.environ.get('DB_USER', 'root')
db_password = os.environ.get('DB_PASSWORD', '')
db_host = os.environ.get('DB_HOST', 'localhost')
db_name = os.environ.get('DB_NAME', 'calendar_app')

# DATABASE_URL (optional) overrides the MySQL settings above, e.g. for SQLite testing or a
# hosted database. Railway's MySQL plugin provides MYSQL_URL, used if DATABASE_URL is unset.
_db_url = os.environ.get('DATABASE_URL') or os.environ.get('MYSQL_URL')
if _db_url and _db_url.startswith('mysql://'):
    _db_url = 'mysql+pymysql://' + _db_url[len('mysql://'):]   # use the PyMySQL driver
app.config['SQLALCHEMY_DATABASE_URI'] = _db_url or (
    f"mysql+pymysql://{db_user}:{db_password}@{db_host}/{db_name}"
)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
# Hosted MySQL closes idle connections; check each connection before use and recycle often.
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True, 'pool_recycle': 280}

db = SQLAlchemy(app)
csrf = CSRFProtect(app)

login_manager = LoginManager(app)
login_manager.login_view = 'admin_login'
login_manager.login_message = 'Please log in to access the admin area.'


# ---------------------------------------------------------------------------
# Venue configuration
# ---------------------------------------------------------------------------

MAX_GUEST_CAPACITY = 50
SLOT_MINUTES = 30              # start times are offered every 30 minutes
BOOKING_WINDOW_DAYS = 365      # how far ahead guests can book

DURATION_CHOICES = [
    ('1', '1 hour'), ('1.5', '1.5 hours'), ('2', '2 hours'), ('2.5', '2.5 hours'),
    ('3', '3 hours'), ('3.5', '3.5 hours'), ('4', '4 hours'), ('5', '5 hours'),
    ('6', '6 hours'),
]

EVENT_TYPE_CHOICES = [
    'Bridal Shower', 'Baby Shower', 'Birthday Celebration', 'Anniversary Party',
    'Business Meeting', 'Corporate Event', 'Intimate Gathering', 'Other',
]

DAY_NAMES = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']

# Table layouts (images live in static/img). Guests up to 35 choose from the
# "35" set; 36-50 guests choose from the "50" set.
LAYOUTS = {
    '35-A': {'group': '35', 'label': 'Layout A', 'seats': 36, 'image': 'img/layout35-1.png'},
    '35-B': {'group': '35', 'label': 'Layout B', 'seats': 34, 'image': 'img/layout35-2.png'},
    '35-C': {'group': '35', 'label': 'Layout C', 'seats': 34, 'image': 'img/layout35-3.png'},
    '35-D': {'group': '35', 'label': 'Layout D', 'seats': 36, 'image': 'img/layout35-4.png'},
    '50-A': {'group': '50', 'label': 'Layout A', 'seats': 50, 'image': 'img/layout50-1.png'},
    '50-B': {'group': '50', 'label': 'Layout B', 'seats': 50, 'image': 'img/layout50-2.png'},
}
LAYOUT_SMALL_GROUP_MAX = 35

# "Not sure yet": valid for any guest count; staff help the guest pick a layout later.
LAYOUT_UNSURE = 'unsure'
LAYOUT_UNSURE_LABEL = 'Not sure yet'
LAYOUT_UNSURE_IMAGE = 'img/layout-unsure.svg'


def layout_group_for(guest_count):
    return '35' if guest_count <= LAYOUT_SMALL_GROUP_MAX else '50'


def group_max_seats(group):
    return max(v['seats'] for v in LAYOUTS.values() if v['group'] == group)


# ---------------------------------------------------------------------------
# Admin-side price estimate (never shown to the public submitter)
# Source: Coco Cafe "Special Events" rate sheet v.20260121. Base package only:
# space rental + per-person menu, plus tax and gratuity.
# ---------------------------------------------------------------------------

SPACE_RENTAL_PER_HOUR = 175.00
SPACE_RENTAL_INCLUDED_GUESTS = 35
SPACE_RENTAL_OVERAGE_PER_HOUR = 50.00
MENU_PRICE_PER_PERSON = 17.50
SALES_TAX_RATE = 0.0675
GRATUITY_RATE = 0.20


def calculate_price(guest_count, duration_hours):
    guest_count = max(0, int(guest_count or 0))
    duration_hours = max(0.0, float(duration_hours or 0))

    rental = SPACE_RENTAL_PER_HOUR * duration_hours
    if guest_count > SPACE_RENTAL_INCLUDED_GUESTS:
        rental += SPACE_RENTAL_OVERAGE_PER_HOUR * duration_hours
    menu_total = MENU_PRICE_PER_PERSON * guest_count
    subtotal = rental + menu_total
    tax = subtotal * SALES_TAX_RATE
    gratuity = subtotal * GRATUITY_RATE
    return {
        'space_rental_total': round(rental, 2),
        'menu_total': round(menu_total, 2),
        'subtotal': round(subtotal, 2),
        'tax_total': round(tax, 2),
        'gratuity_total': round(gratuity, 2),
        'grand_total': round(subtotal + tax + gratuity, 2),
        'deposit_amount': round(rental, 2),
    }


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

class Admin(db.Model, UserMixin):
    __tablename__ = 'admins'
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class PasswordResetCode(db.Model):
    __tablename__ = 'password_reset_codes'
    admin_id = db.Column(db.Integer, db.ForeignKey('admins.id'), primary_key=True)
    code_hash = db.Column(db.String(64), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)


class Event(db.Model):
    __tablename__ = 'events'
    id = db.Column(db.Integer, primary_key=True)
    title = db.Column(db.String(150), nullable=False)
    description = db.Column(db.Text, nullable=True)
    submitter_name = db.Column(db.String(120), nullable=False)
    submitter_email = db.Column(db.String(120), nullable=False)
    submitter_phone = db.Column(db.String(30), nullable=True)
    event_date = db.Column(db.Date, nullable=False)
    event_time = db.Column(db.Time, nullable=True)
    location = db.Column(db.String(200), nullable=True)
    status = db.Column(db.String(20), default='pending', nullable=False)  # pending, approved, rejected
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    reviewed_by = db.Column(db.Integer, db.ForeignKey('admins.id'), nullable=True)
    reviewed_at = db.Column(db.DateTime, nullable=True)

    event_type = db.Column(db.String(50), nullable=True)
    guest_count = db.Column(db.Integer, nullable=True)
    duration_hours = db.Column(db.Float, nullable=True)
    layout_choice = db.Column(db.String(10), nullable=True)   # key into LAYOUTS, 'unsure', or None (off-site)
    # Off-site catering: the event happens at `location`, so no table layout applies.
    is_offsite = db.Column(db.Boolean, default=False, server_default=sa_false(), nullable=False)

    # Admin-only base-package estimate
    space_rental_total = db.Column(db.Numeric(10, 2), nullable=True)
    menu_total = db.Column(db.Numeric(10, 2), nullable=True)
    subtotal = db.Column(db.Numeric(10, 2), nullable=True)
    tax_total = db.Column(db.Numeric(10, 2), nullable=True)
    gratuity_total = db.Column(db.Numeric(10, 2), nullable=True)
    grand_total = db.Column(db.Numeric(10, 2), nullable=True)
    deposit_amount = db.Column(db.Numeric(10, 2), nullable=True)

    reviewer = db.relationship('Admin', foreign_keys=[reviewed_by])

    def layout_info(self):
        """The chosen LAYOUTS entry, or None for off-site / 'not sure yet' / no choice."""
        if self.is_offsite:
            return None
        return LAYOUTS.get(self.layout_choice)

    def layout_text(self):
        """Human-readable layout line for emails and the admin calendar."""
        if self.is_offsite:
            return 'Not needed (off-site)'
        if self.layout_choice == LAYOUT_UNSURE:
            return LAYOUT_UNSURE_LABEL
        info = LAYOUTS.get(self.layout_choice)
        return f"{info['label']} ({info['seats']} seats)" if info else ''

    def start_end(self):
        if not self.event_time:
            return None
        start = datetime.combine(self.event_date, self.event_time)
        return start, start + timedelta(hours=self.duration_hours or 0)


class WeeklyHours(db.Model):
    """Recurring opening hours for bookings, one row per weekday (0=Monday)."""
    __tablename__ = 'weekly_hours'
    id = db.Column(db.Integer, primary_key=True)
    weekday = db.Column(db.Integer, unique=True, nullable=False)
    enabled = db.Column(db.Boolean, default=False, nullable=False)
    open_time = db.Column(db.Time, nullable=True)
    close_time = db.Column(db.Time, nullable=True)


class DateOverride(db.Model):
    """A one-off change for a specific date: closed all day, or custom hours."""
    __tablename__ = 'date_overrides'
    id = db.Column(db.Integer, primary_key=True)
    date = db.Column(db.Date, unique=True, nullable=False)
    is_closed = db.Column(db.Boolean, default=True, nullable=False)
    open_time = db.Column(db.Time, nullable=True)
    close_time = db.Column(db.Time, nullable=True)
    note = db.Column(db.String(200), nullable=True)


class Setting(db.Model):
    """Simple key/value store for admin-editable settings (off-site toggle, email text)."""
    __tablename__ = 'settings'
    key = db.Column(db.String(64), primary_key=True)
    value = db.Column(db.Text, nullable=True)


def get_setting(key, default=None):
    row = db.session.get(Setting, key)
    return row.value if row is not None and row.value is not None else default


def set_setting(key, value):
    """Stage a setting change; the caller commits. A value of None removes the setting."""
    row = db.session.get(Setting, key)
    if value is None:
        if row is not None:
            db.session.delete(row)
        return
    if row is None:
        row = Setting(key=key)
        db.session.add(row)
    row.value = value


def offsite_enabled():
    return get_setting('offsite_enabled', '0') == '1'


def mult_events_enabled():
    return get_setting('allow_mult_events', '0') == '1'


def ensure_schema():
    """Create new tables and add columns introduced after the first deploy. Safe to rerun."""
    db.create_all()
    columns = {c['name'] for c in sa_inspect(db.engine).get_columns('events')}
    if 'is_offsite' not in columns:
        with db.engine.begin() as conn:
            conn.execute(sa_text(
                'ALTER TABLE events ADD COLUMN is_offsite BOOLEAN NOT NULL DEFAULT 0'))
        app.logger.info('Added events.is_offsite column.')


@login_manager.user_loader
def load_user(user_id):
    return db.session.get(Admin, int(user_id))


# ---------------------------------------------------------------------------
# Availability engine
# ---------------------------------------------------------------------------

def ensure_default_weekly_hours():
    """Seed Mon-Fri 9-5 (Sat/Sun closed) if the admin hasn't configured anything yet."""
    if WeeklyHours.query.count() > 0:
        return
    for wd in range(7):
        db.session.add(WeeklyHours(
            weekday=wd, enabled=wd < 5, open_time=time(9, 0), close_time=time(17, 0),
        ))
    db.session.commit()


def parse_hhmm(value):
    try:
        return datetime.strptime((value or '').strip(), '%H:%M').time()
    except ValueError:
        return None


def format_us_phone(value):
    """Return a US number as (xxx) xxx-xxxx, or None if it isn't 10 digits (a leading 1 is allowed)."""
    digits = ''.join(ch for ch in (value or '') if ch.isdigit())
    if len(digits) == 11 and digits.startswith('1'):
        digits = digits[1:]
    if len(digits) != 10:
        return None
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


def fmt_time(t):
    return t.strftime('%I:%M %p').lstrip('0')


class Availability:
    """Loads hours, overrides and approved bookings once, then answers queries."""

    def __init__(self):
        today = date.today()
        self.weekly = {w.weekday: w for w in WeeklyHours.query.all()}
        self.overrides = {o.date: o for o in DateOverride.query.filter(DateOverride.date >= today).all()}
        self.busy = {}
        approved = Event.query.filter(Event.status == 'approved', Event.event_date >= today).all()
        for e in approved:
            span = e.start_end()
            if span:
                self.busy.setdefault(e.event_date, []).append(span)

    def window(self, d):
        ov = self.overrides.get(d)
        if ov:
            if ov.is_closed or not (ov.open_time and ov.close_time):
                return None
            return ov.open_time, ov.close_time
        rule = self.weekly.get(d.weekday())
        if rule and rule.enabled and rule.open_time and rule.close_time:
            return rule.open_time, rule.close_time
        return None

    def slots(self, d, duration_hours):
        if d < date.today():
            return []
        win = self.window(d)
        if not win:
            return []
        day_close = datetime.combine(d, win[1])
        length = timedelta(hours=duration_hours)
        now = datetime.now()
        busy = self.busy.get(d, [])
        # Event exists on date and multiple events are disabled.
        if busy and not mult_events_enabled():
            return []
        out = []
        t = datetime.combine(d, win[0])
        while t + length <= day_close:
            end = t + length
            if t > now and not any(t < b_end and end > b_start for b_start, b_end in busy):
                out.append(t.time())
            t += timedelta(minutes=SLOT_MINUTES)
        return out

    def available_dates(self, duration_hours):
        three_weeks = 21 #event must be scheduled 3 weeks in advance
        today = date.today()
        return [
            (today + timedelta(days=i)).isoformat()
            for i in range(three_weeks, BOOKING_WINDOW_DAYS + 1)
            if self.slots(today + timedelta(days=i), duration_hours)
        ]
    
    
def event_conflicts(event):
    """Other approved events overlapping this one."""
    span = event.start_end()
    if not span:
        return []
    if not mult_events_enabled():
        others = Event.query.filter(
            Event.status == 'approved', Event.event_date == event.event_date, Event.id != event.id
        ).all()
        return others
    else:
        others = Event.query.filter(
            Event.status == 'approved', Event.event_date == event.event_date, Event.id != event.id
        ).all()
        event_start, event_end = event.start_end()
        time_conflicts = []
        for other in others:
            other_span = other.start_end()
            if other_span is None:
                continue
            other_start, other_end = other_span
            #check if event time overlaps exist
            if event_start < other_end and event_end > other_start:
                time_conflicts.append(other)
        return time_conflicts



# ---------------------------------------------------------------------------
# Email notifications to the person who submitted the event
# ---------------------------------------------------------------------------

def _event_summary(event):
    when = event.event_date.strftime('%A, %B %d, %Y').replace(' 0', ' ')
    if event.event_time:
        when += f" at {fmt_time(event.event_time)}"
    lines = [
        f"Event: {event.title}",
        f"Type: {event.event_type or '-'}",
        f"Date: {when}",
        f"Duration: {event.duration_hours:g} hours" if event.duration_hours else None,
        f"Guests: {event.guest_count}" if event.guest_count else None,
        f"Location: Off-site at {event.location}" if event.is_offsite and event.location else None,
    ]
    if not event.is_offsite and event.layout_text():
        lines.append(f"Table layout: {event.layout_text()}")
    return "\n".join(l for l in lines if l)


EMAIL_TEMPLATES = {
    'requested': (
        'We received your event request: {title}',
        "Hi {name},\n\n"
        "Thanks for your request! We've received it and will review it shortly. "
        "You'll get another email once it has been approved or declined.\n\n"
        "{summary}\n\n"
        "Coco Cafe",
    ),
    'approved': (
        'Your event has been approved: {title}',
        "Hi {name},\n\n"
        "Good news! Your event request has been approved, and your date and time are reserved.\n\n"
        "{summary}\n\n"
        "We'll be in touch with any next steps. See you then!\n\n"
        "Coco Cafe",
    ),
    'rejected': (
        'Update on your event request: {title}',
        "Hi {name},\n\n"
        "Thank you for your interest. Unfortunately, we aren't able to accommodate the event "
        "request below. You're welcome to submit a new request for a different date or time.\n\n"
        "{summary}\n\n"
        "Coco Cafe",
    ),
    'updated': (
        'Your event details have been updated: {title}',
        "Hi {name},\n\n"
        "We've made a change to your reservation. Here are the current details:\n\n"
        "{summary}\n\n"
        "If anything looks wrong, just reply to this email and we'll sort it out.\n\n"
        "Coco Cafe",
    ),
    'cancelled': (
        'Your event has been cancelled: {title}',
        "Hi {name},\n\n"
        "Your reservation below has been cancelled. If you weren't expecting this, or you'd like "
        "to book a new date, please reply to this email and we'll be happy to help.\n\n"
        "{summary}\n\n"
        "Coco Cafe",
    ),
}


EMAIL_KIND_LABELS = {
    'requested': 'Request received (sent right after a guest submits)',
    'approved': 'Request approved',
    'rejected': 'Request declined',
    'updated': 'Event details changed by an admin',
    'cancelled': 'Event cancelled (deleted by an admin)',
}

# Placeholders admins may use in subjects and bodies.
EMAIL_PLACEHOLDERS = {
    'name': "Guest's full name",
    'first_name': "Guest's first name",
    'title': 'Event title',
    'date': 'Event date and start time',
    'summary': 'Block with all event details (type, date, duration, guests, location/layout)',
}
_PLACEHOLDER_RE = re.compile(r'\{(\w+)\}')
EMAIL_SUBJECT_MAX = 200
EMAIL_BODY_MAX = 10000


def get_email_template(kind):
    """(subject, body, is_custom) for an email kind: the admin's version, or the built-in default."""
    default_subject, default_body = EMAIL_TEMPLATES[kind]
    subject = get_setting(f'email_{kind}_subject')
    body = get_setting(f'email_{kind}_body')
    return subject or default_subject, body or default_body, bool(subject or body)


def unknown_placeholders(text):
    return sorted({p for p in _PLACEHOLDER_RE.findall(text or '') if p not in EMAIL_PLACEHOLDERS})


def fill_placeholders(text, fields):
    """Swap {placeholder} for its value. Deliberately not str.format, so admin-written text
    can't reach object attributes; unknown {words} are left as typed."""
    return _PLACEHOLDER_RE.sub(
        lambda m: str(fields[m.group(1)]) if m.group(1) in fields else m.group(0), text)


def _email_fields(event):
    when = event.event_date.strftime('%A, %B %d, %Y').replace(' 0', ' ')
    if event.event_time:
        when += f" at {fmt_time(event.event_time)}"
    name = event.submitter_name or ''
    return {
        'name': name,
        'first_name': name.strip().split(' ')[0] if name.strip() else '',
        'title': event.title,
        'date': when,
        'summary': _event_summary(event),
    }


def build_email(event, kind):
    """(to, subject, body) for an email to the submitter. Built up front so it survives a delete."""
    subject, body, _ = get_email_template(kind)
    fields = _email_fields(event)
    subject = ' '.join(fill_placeholders(subject, fields).split())   # one line, no header breaks
    return event.submitter_email, subject, fill_placeholders(body, fields)


def notify_submitter(event, kind):
    """Email the submitter: 'requested', 'approved', 'rejected', 'updated' or 'cancelled'."""
    send_email(*build_email(event, kind))


def verify_turnstile_response(token, remote_ip=None):
    """Verify a public-form Turnstile token and its action/hostname with Cloudflare."""
    if not isinstance(token, str) or not token or len(token) > 2048:
        return False

    payload = {
        'secret': app.config['TURNSTILE_SECRET'],
        'response': token,
    }
    if remote_ip:
        payload['remoteip'] = remote_ip

    verification_request = Request(
        'https://challenges.cloudflare.com/turnstile/v0/siteverify',
        data=urlencode(payload).encode('ascii'),
        headers={'Content-Type': 'application/x-www-form-urlencoded'},
        method='POST',
    )
    try:
        with urlopen(verification_request, timeout=10) as response:
            result = json.loads(response.read().decode('utf-8'))
    except HTTPError as exc:
        app.logger.error('Turnstile Siteverify returned HTTP %s.', exc.code)
        return False
    except (HTTPException, URLError, OSError) as exc:
        app.logger.error('Turnstile Siteverify request failed: %s', exc)
        return False
    except (UnicodeDecodeError, json.JSONDecodeError):
        app.logger.error('Turnstile Siteverify returned an invalid response.')
        return False

    if not isinstance(result, dict):
        app.logger.error('Turnstile Siteverify returned an invalid response.')
        return False

    if app.config['TURNSTILE_SECRET'] == TURNSTILE_TEST_SECRET:
        return result.get('success') is True

    hostname = result.get('hostname')
    expected_hostnames = app.config['TURNSTILE_HOSTNAMES']
    return (
        result.get('success') is True
        and result.get('action') == TURNSTILE_ACTION
        and isinstance(hostname, str)
        and hostname.lower().rstrip('.') in expected_hostnames
    )


# ---------------------------------------------------------------------------
# Forms
# ---------------------------------------------------------------------------

class EventSubmissionForm(FlaskForm):
    title = StringField('Event Title', validators=[DataRequired(), Length(max=150)])
    event_type = SelectField(
        'Type of Event',
        choices=[('', '')] + [(t, t) for t in EVENT_TYPE_CHOICES],
        default='',
        validators=[DataRequired(message='Please choose a type of event.')],
    )
    # Shown only when "Other" is chosen; its text is saved as the event type.
    event_type_other = StringField('Tell us the type of event', validators=[Length(max=50)])
    description = TextAreaField('Description', validators=[Length(max=2000)])

    def validate_event_type_other(self, field):
        if self.event_type.data == 'Other' and not (field.data or '').strip():
            raise ValidationError('Please tell us what kind of event this is.')

    guest_count = IntegerField(
        'Number of Guests',
        validators=[DataRequired(), NumberRange(
            min=1, max=MAX_GUEST_CAPACITY,
            message=f'Guest count must be between 1 and {MAX_GUEST_CAPACITY} (venue max capacity).')],
    )

    duration_hours = SelectField('Duration', choices=DURATION_CHOICES, validators=[DataRequired()])
    event_date = DateField('Event Date', validators=[DataRequired(message='Please choose an available date.')])
    # Options are filled in by the browser from /api/availability/slots; validated server-side below.
    event_time = SelectField('Start Time', choices=[], validate_choice=False,
                             validators=[DataRequired(message='Please choose a start time.')])

    # Shown only when an admin has turned on off-site events in Settings.
    venue_type = RadioField('Where will your event be?', choices=[
        ('onsite', 'At Coco Cafe'),
        ('offsite', 'Off-site (we cater at your location)'),
    ], default='onsite', validate_choice=False)
    location = StringField('Event address', validators=[Length(max=200)])

    layout_choice = RadioField('Table Layout', choices=[(k, k) for k in LAYOUTS], validate_choice=False)

    def is_offsite(self):
        """True only if the guest chose off-site AND the option is currently enabled."""
        if self.venue_type.data != 'offsite':
            return False
        if not hasattr(self, '_offsite_enabled'):
            self._offsite_enabled = offsite_enabled()
        return self._offsite_enabled

    def validate_location(self, field):
        if self.is_offsite() and not (field.data or '').strip():
            raise ValidationError('Please enter the address where we should cater your event.')

    submitter_name = StringField('Your Name', validators=[DataRequired(), Length(max=120)])
    submitter_email = StringField('Your Email', validators=[DataRequired(), Length(max=120)])
    # Optional. To make it required, replace Optional() with DataRequired().
    submitter_phone = StringField('Your Phone Number', validators=[Optional(), Length(max=30)])

    def validate_submitter_phone(self, field):
        if field.data and not format_us_phone(field.data):
            raise ValidationError('Please enter a 10-digit phone number, like (555) 123-4567.')
    submit = SubmitField('Submit Event')

    def validate_event_date(self, field):
        if field.data and field.data < date.today():
            raise ValidationError('Please choose a date in the future.')

    def validate_event_time(self, field):
        start = parse_hhmm(field.data)
        if not start:
            raise ValidationError('Please choose a start time.')
        if not self.event_date.data:
            return
        try:
            duration = float(self.duration_hours.data)
        except (TypeError, ValueError):
            return
        if start not in Availability().slots(self.event_date.data, duration):
            raise ValidationError(
                'That date and time is not available for the selected duration. Please pick another.')

    def validate_layout_choice(self, field):
        if self.is_offsite():
            return                      # no table layout for off-site events
        key = field.data
        if key == LAYOUT_UNSURE:
            return
        if key not in LAYOUTS:
            raise ValidationError('Please choose a table layout (or "Not sure yet").')
        guests = self.guest_count.data
        if guests and LAYOUTS[key]['group'] != layout_group_for(guests):
            raise ValidationError('That layout is not available for your guest count. Please choose another.')


class AdminEventForm(FlaskForm):
    """Admin edit form for an existing event. Admins may book outside public hours and the
    3-week window; the only hard rule kept is one approved event per day."""
    title = StringField('Event Title', validators=[DataRequired(), Length(max=150)])
    event_type = StringField('Type of Event', validators=[DataRequired(), Length(max=50)])
    description = TextAreaField('Description', validators=[Length(max=2000)])
    guest_count = IntegerField('Number of Guests', validators=[
        DataRequired(), NumberRange(min=1, max=MAX_GUEST_CAPACITY,
                                    message=f'Guest count must be between 1 and {MAX_GUEST_CAPACITY}.')])
    duration_hours = SelectField('Duration', choices=DURATION_CHOICES, validators=[DataRequired()])
    event_date = DateField('Event Date', validators=[DataRequired()])
    event_time = StringField('Start Time', validators=[DataRequired()])
    is_offsite = BooleanField("Off-site event (we cater at the guest's location)")
    layout_choice = SelectField('Table Layout', choices=[
        ('', '— None (off-site event) —'),
        (LAYOUT_UNSURE, f'{LAYOUT_UNSURE_LABEL} (any guest count)'),
    ] + [
        (k, f"{v['label']} ({v['seats']} seats, {'up to 35' if v['group'] == '35' else '36-50'} guests)")
        for k, v in LAYOUTS.items()])
    location = StringField('Location / Address', validators=[Length(max=200)])
    submitter_name = StringField('Name', validators=[DataRequired(), Length(max=120)])
    submitter_email = StringField('Email', validators=[DataRequired(), Length(max=120)])
    submitter_phone = StringField('Phone', validators=[Optional(), Length(max=30)])
    notify = BooleanField('Email the guest about these changes', default=True)
    submit = SubmitField('Save Changes')

    def validate_event_time(self, field):
        if not parse_hhmm(field.data):
            raise ValidationError('Enter a start time like 14:30.')

    def validate_location(self, field):
        if self.is_offsite.data and not (field.data or '').strip():
            raise ValidationError('Enter the address for this off-site event.')

    def validate_layout_choice(self, field):
        if self.is_offsite.data or field.data == LAYOUT_UNSURE:
            return
        if field.data not in LAYOUTS:
            raise ValidationError('Choose a table layout, "Not sure yet", or tick "Off-site event".')
        guests = self.guest_count.data
        if guests and LAYOUTS[field.data]['group'] != layout_group_for(guests):
            raise ValidationError(f'That layout is for {"up to 35" if LAYOUTS[field.data]["group"] == "35" else "36-50"} '
                                  f'guests; pick one that fits {guests}.')

    def validate_submitter_phone(self, field):
        if field.data and not format_us_phone(field.data):
            raise ValidationError('Enter a 10-digit phone number, like (555) 123-4567.')


class LoginForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired()])
    password = PasswordField('Password', validators=[DataRequired()])
    submit = SubmitField('Log In')


class ForgotPasswordForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(max=80)])
    submit = SubmitField('Send Verification Code')

class ResetPasswordForm(FlaskForm):
    code = StringField('Verification Code', validators=[
        DataRequired(),
        Length(min=6, max=6, message='Code must be 6 digits.'),
        ])
    password = PasswordField('New Password', validators=[DataRequired(), Length(min=15)])
    confirm = PasswordField('Confirm New Password', validators=[
        DataRequired(),
        EqualTo('password', message='Passwords must match.'),
    ])
    submit = SubmitField('Reset Password')


class AddAdminForm(FlaskForm):
    username = StringField('Username', validators=[DataRequired(), Length(max=80)])
    email = StringField('Email', validators=[DataRequired(), Length(max=120)])
    password = PasswordField('Password', validators=[DataRequired(), Length(min=15)])
    confirm = PasswordField('Confirm Password', validators=[DataRequired(), EqualTo('password')])
    submit = SubmitField('Create Admin')


# ---------------------------------------------------------------------------
# Public routes
# ---------------------------------------------------------------------------

@app.route('/', methods=['GET', 'POST'])
def submit_event():
    form = EventSubmissionForm()
    layouts_by_group = {'35': [], '50': []}
    for key, info in LAYOUTS.items():
        layouts_by_group[info['group']].append((key, info))
    response_status = 200

    if form.validate_on_submit():
        if not app.config['TURNSTILE_SECRET'] or not app.config['TURNSTILE_HOSTNAMES']:
            app.logger.error('Turnstile is not configured with a secret and allowed hostnames.')
            flash('Event requests are temporarily unavailable. Please try again later.', 'error')
            response_status = 503
        elif not verify_turnstile_response(
                request.form.get('cf-turnstile-response'), request.remote_addr):
            flash('Please complete the security check and try again.', 'error')
            response_status = 403
        else:
            duration = float(form.duration_hours.data)
            price = calculate_price(form.guest_count.data, duration)
            offsite = form.is_offsite()
            event = Event(
                title=form.title.data,
                event_type=(form.event_type_other.data.strip()
                            if form.event_type.data == 'Other' else form.event_type.data),
                description=form.description.data,
                submitter_name=form.submitter_name.data,
                submitter_email=form.submitter_email.data,
                submitter_phone=format_us_phone(form.submitter_phone.data),
                event_date=form.event_date.data,
                event_time=parse_hhmm(form.event_time.data),
                duration_hours=duration,
                guest_count=form.guest_count.data,
                is_offsite=offsite,
                location=((form.location.data or '').strip() or None) if offsite else None,
                layout_choice=None if offsite else form.layout_choice.data,
                status='pending',
                **price,
            )
            db.session.add(event)
            db.session.commit()
            notify_submitter(event, 'requested')
            # Remember the first name for the thank-you page (shown once, then cleared).
            session['thanks_name'] = (event.submitter_name or '').strip().split(' ')[0]
            return redirect(url_for('thank_you'))

    # "Not sure yet" goes last in each group.
    for group, items in layouts_by_group.items():
        items.append((LAYOUT_UNSURE, {
            'group': group, 'label': LAYOUT_UNSURE_LABEL,
            'seats': group_max_seats(group), 'image': LAYOUT_UNSURE_IMAGE,
        }))
    return render_template(
        'submit.html', form=form, max_capacity=MAX_GUEST_CAPACITY,
        layouts_by_group=layouts_by_group, small_group_max=LAYOUT_SMALL_GROUP_MAX,
        offsite_enabled=offsite_enabled(),
        turnstile_site_key=app.config['TURNSTILE_SITE_KEY'],
        turnstile_action=TURNSTILE_ACTION,
    ), response_status


@app.route('/thank-you')
def thank_you():
    """Branded page shown right after a request is submitted."""
    name = session.pop('thanks_name', None)
    if name is None:   # only reachable straight after submitting
        return redirect(url_for('submit_event'))
    return render_template('thank_you.html', name=name)


def _duration_arg():
    try:
        d = float(request.args.get('duration') or 1)
    except ValueError:
        d = 1.0
    return d if 0 < d <= 24 else 1.0


@app.route('/api/availability/dates')
def api_available_dates():
    """Bookable dates for a given duration. Read-only; exposes no event details."""
    return jsonify(Availability().available_dates(_duration_arg()))


@app.route('/api/availability/slots')
def api_available_slots():
    """Bookable start times on one date for a given duration."""
    try:
        d = datetime.strptime(request.args.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'slots': []})
    slots = Availability().slots(d, _duration_arg())
    return jsonify({'slots': [{'value': t.strftime('%H:%M'), 'label': fmt_time(t)} for t in slots]})


# ---------------------------------------------------------------------------
# Admin auth
# ---------------------------------------------------------------------------
limiter = Limiter(
    get_remote_address,
    app=app,
    storage_uri=os.environ.get('RATELIMIT_STORAGE_URI', 'memory://'),
)

@app.errorhandler(429)
def handle_rate_limit(error):
    if request.endpoint == 'admin_login':
        flash('Too many login attempts. Please wait 15 minutes before trying again.', 'error')
        return redirect(url_for('admin_login'))
    if request.endpoint == 'forgot_password':
        flash('Too many resend code attempts. Please wait 15 minutes before trying again.', 'error')
        return redirect(url_for('admin_login'))
    if request.endpoint == 'reset_password':
        delete_password_reset_code_data()
        flash('Too many reset password attempts. Please wait 10 minutes before trying again.', 'error')
        return redirect(url_for('admin_login'))
    return error

@app.route('/admin/login', methods=['GET', 'POST'])
@limiter.limit('5 per 15 minutes', methods=['POST'])
def admin_login():
    if current_user.is_authenticated:
        return redirect(url_for('admin_dashboard'))
    form = LoginForm()
    if form.validate_on_submit():
        admin = Admin.query.filter_by(username=form.username.data).first()
        if admin and admin.check_password(form.password.data):
            login_user(admin)
            next_page = request.args.get('next')
            return redirect(next_page or url_for('admin_dashboard'))
        flash('Invalid username or password.', 'error')
    return render_template('login.html', form=form)

@app.route('/admin/forgot-password', methods=['GET', 'POST'])
@limiter.limit('5 per 15 minutes', methods=['POST'])
def forgot_password():
    form = ForgotPasswordForm()
    if form.validate_on_submit():
        admin = Admin.query.filter_by(username=form.username.data.strip()).first()
        if admin:
            code = f'{secrets.randbelow(1000000):06d}'
            reset_code = db.session.get(PasswordResetCode, admin.id)
            if reset_code is None:
                reset_code = PasswordResetCode(admin_id=admin.id)
                db.session.add(reset_code)
            #encrypt the code using HMAC & SHA256
            reset_code.code_hash = hmac.new(
                app.config['SECRET_KEY'].encode(),
                code.encode(),
                hashlib.sha256,
            ).hexdigest()
            reset_code.expires_at = datetime.utcnow() + timedelta(minutes=10)
            db.session.commit()
            session['password_reset_admin_id'] = admin.id
            if email_configured():
                send_email(
                    admin.email,
                    'Your admin password reset code',
                    f'Hi {admin.username},\n\n'
                    f'Use this verification code to reset your password:\n\n'
                    f'{code}\n\n'
                    f'This code expires in 10 minutes. '
                    f'Coco Cafe',
                )
                flash('If the username is valid, a verification code was sent to your email', 'success')
                return redirect(url_for('reset_password'))
            else:
                flash('If the username is valid, a verification code was sent to your email', 'success')
                return redirect(url_for('admin_login'))
        else:
            flash('If the username is valid, a verification code was sent to your email', 'success')
            return redirect(url_for('admin_login'))
    return render_template('forgot_password.html', form=form)

def delete_password_reset_code_data():
    admin_id = session.get('password_reset_admin_id')
    if admin_id is not None:
        #reset data
        PasswordResetCode.query.filter_by(admin_id=admin_id).delete(synchronize_session=False)
        db.session.commit()
    #remove key from session
    session.pop('password_reset_admin_id', None)

@app.route('/admin/reset-password', methods=['GET', 'POST'])
@limiter.limit('5 per 10 minutes', methods=['POST'])
def reset_password():
    admin_id = session.get('password_reset_admin_id')
    reset_code = (
        PasswordResetCode.query.filter_by(admin_id=admin_id).first()
        if admin_id is not None
        else None
    )
    if reset_code is None or datetime.utcnow() >= reset_code.expires_at:
        delete_password_reset_code_data()
        flash('Verification code has expired. Please request a new verification code.', 'error')
        return redirect(url_for('forgot_password'))
    form = ResetPasswordForm()
    if form.validate_on_submit():
        entered_hash = hmac.new(
            app.config['SECRET_KEY'].encode(),
            form.code.data.strip().encode(),
            hashlib.sha256,
        ).hexdigest()
        if not secrets.compare_digest(entered_hash, reset_code.code_hash):
            flash('Invalid verification code.', 'error')
            return render_template('reset_password.html', form=form)
        else:
            admin = db.session.get(Admin, admin_id)
            if admin:
                admin.set_password(form.password.data)
            delete_password_reset_code_data()
            flash('Your password has been reset.', 'success')
            return redirect(url_for('admin_login'))
    return render_template('reset_password.html', form=form)


@app.route('/admin/logout')
@login_required
def admin_logout():
    logout_user()
    flash('You have been logged out.', 'success')
    return redirect(url_for('admin_login'))


# ---------------------------------------------------------------------------
# Admin views (all require login)
# ---------------------------------------------------------------------------

@app.route('/admin/dashboard')
@login_required
def admin_dashboard():
    def auto_delete_past_events():
        cutoff = date.today() - timedelta(days=30)
        deleted_count = Event.query.filter(
            Event.event_date <= cutoff,
        ).delete(synchronize_session=False)
        db.session.commit()
        if deleted_count > 0:
            app.logger.info(
                'Deleted %s events.',
                deleted_count,
            )
            flash(
                f'Deleted {deleted_count} past events '
                'from 30 or more days ago.',
                'success',
            )
                    #session variable for auto delete events feature
    if session.get('auto_delete_old_events'):
        auto_delete_past_events()
    return render_template('dashboard.html')


@app.route('/admin/api/events')
@login_required
def api_events():
    """JSON feed consumed by FullCalendar. Only approved events are shown."""
    events = Event.query.filter_by(status='approved').all()
    output = []
    for e in events:
        start = e.event_date.isoformat()
        if e.event_time:
            start += f"T{e.event_time.isoformat()}"
        layout = e.layout_info()
        output.append({
            'id': e.id,
            'title': e.title,
            'start': start,
            'extendedProps': {
                'description': e.description or '',
                'location': e.location or '',
                'submitter_name': e.submitter_name,
                'submitter_email': e.submitter_email,
                'submitter_phone': e.submitter_phone or '',
                'event_type': e.event_type or '',
                'guest_count': e.guest_count or 0,
                'duration_hours': e.duration_hours or 0,
                'is_offsite': bool(e.is_offsite),
                'layout_label': e.layout_text(),
                'layout_image': url_for('static', filename=layout['image']) if layout else '',
                'grand_total': float(e.grand_total) if e.grand_total is not None else None,
                'deposit_amount': float(e.deposit_amount) if e.deposit_amount is not None else None,
                'edit_url': url_for('edit_event', event_id=e.id),
            },
        })
    return jsonify(output)


@app.route('/admin/pending')
@login_required
def admin_pending():
    pending_events = Event.query.filter_by(status='pending').order_by(Event.created_at.desc()).all()
    conflicts = {e.id: event_conflicts(e) for e in pending_events}
    return render_template('pending.html', events=pending_events, conflicts=conflicts)

@app.route('/admin/pending-count')
@login_required
def admin_pending_count():
    count = Event.query.filter_by(status='pending').count()
    return jsonify({'pending_count': count})

@app.route('/admin/events/<int:event_id>/approve', methods=['POST'])
@login_required
def approve_event(event_id):
    event = Event.query.get_or_404(event_id)
    clash = event_conflicts(event)
    if clash:
        flash(f'Cannot approve "{event.title}": it overlaps the approved event "{clash[0].title}".', 'error')
        return redirect(url_for('admin_pending'))
    event.status = 'approved'
    event.reviewed_by = current_user.id
    event.reviewed_at = datetime.utcnow()
    db.session.commit()
    notify_submitter(event, 'approved')
    flash(f'Approved "{event.title}".', 'success')
    return redirect(url_for('admin_pending'))


@app.route('/admin/events/<int:event_id>/reject', methods=['POST'])
@login_required
def reject_event(event_id):
    event = Event.query.get_or_404(event_id)
    event.status = 'rejected'
    event.reviewed_by = current_user.id
    event.reviewed_at = datetime.utcnow()
    db.session.commit()
    notify_submitter(event, 'rejected')
    flash(f'Rejected "{event.title}".', 'success')
    return redirect(url_for('admin_pending'))


# --- Managing approved events -------------------------------------------------

# Fields whose change is worth telling the guest about.
_GUEST_FACING = ('title', 'event_type', 'event_date', 'event_time', 'duration_hours',
                 'guest_count', 'layout_choice', 'location', 'is_offsite')


def _email_note(address, what):
    """Ending for a flash message, honest about whether an email actually went out."""
    if email_configured():
        return f' and emailed {address} {what}.'
    return '. (No email sent: Gmail isn\'t configured on this server.)'


@app.route('/admin/events')
@login_required
def admin_events():
    """All approved events: upcoming first (soonest at top), then past (most recent at top)."""
    today = date.today()
    approved = Event.query.filter_by(status='approved')
    upcoming = approved.filter(Event.event_date >= today).order_by(Event.event_date, Event.event_time).all()
    past = approved.filter(Event.event_date < today).order_by(Event.event_date.desc()).all()
    allow_mult_events = mult_events_enabled()
    session['allow_mult_events'] = allow_mult_events
    return render_template(
        'admin_events.html',
        upcoming=upcoming,
        past=past,
        layouts=LAYOUTS,
        allow_mult_events=allow_mult_events,
    )


@app.route('/admin/events/auto-delete', methods=['POST'])
@login_required
def set_auto_delete_old_events():
    session['auto_delete_old_events'] = request.form.get('auto_delete_old_events') == 'on'
    if session['auto_delete_old_events']:
        flash('Automatic deletion enabled.', 'success')
    else:
        flash('Automatic deletion disabled.', 'success')
    return redirect(url_for('admin_events'))


@app.route('/admin/events/enable-multiple-events-per-day', methods=['POST'])
@login_required
def enable_mult_events_per_day():
    enabled = request.form.get('allow_mult_events') == 'on'
    set_setting('allow_mult_events', '1' if enabled else '0')
    db.session.commit()
    session['allow_mult_events'] = enabled
    if enabled:
        flash('Multiple events per day enabled.', 'success')
    else:
        flash('Multiple events per day disabled.', 'success')
    return redirect(url_for('admin_events'))


@app.route('/admin/events/<int:event_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_event(event_id):
    event = Event.query.get_or_404(event_id)
    form = AdminEventForm(obj=event)
    if request.method == 'GET':
        form.event_time.data = event.event_time.strftime('%H:%M') if event.event_time else ''
        form.duration_hours.data = f'{event.duration_hours:g}' if event.duration_hours else '1'
        form.layout_choice.data = event.layout_choice or ''
        form.notify.data = True

    if form.validate_on_submit():
        before = {f: getattr(event, f) for f in _GUEST_FACING}
        with db.session.no_autoflush:
            event.title = form.title.data.strip()
            event.event_type = form.event_type.data.strip()
            event.description = form.description.data
            event.guest_count = form.guest_count.data
            event.duration_hours = float(form.duration_hours.data)
            event.event_date = form.event_date.data
            event.event_time = parse_hhmm(form.event_time.data)
            event.is_offsite = bool(form.is_offsite.data)
            event.layout_choice = None if event.is_offsite else form.layout_choice.data
            event.location = (form.location.data or '').strip() or None
            event.submitter_name = form.submitter_name.data.strip()
            event.submitter_email = form.submitter_email.data.strip()
            event.submitter_phone = format_us_phone(form.submitter_phone.data)
            for key, value in calculate_price(event.guest_count, event.duration_hours).items():
                setattr(event, key, value)
            clash = event_conflicts(event) if event.status == 'approved' else []
        if clash and not mult_events_enabled():
            db.session.rollback()
            form.event_date.errors.append(
                f'"{clash[0].title}" is already approved for that day. Pick another date.')
        elif clash and mult_events_enabled():
            db.session.rollback()
            form.event_time.errors.append(
                f'"{clash[0].title}" is already approved for that time. Pick another time.')
        else:
            changed = any(getattr(event, f) != before[f] for f in _GUEST_FACING)
            db.session.commit()
            if form.notify.data and changed:
                notify_submitter(event, 'updated')
                flash(f'Saved changes to "{event.title}"' + _email_note(event.submitter_email, 'about the change'), 'success')
            else:
                flash(f'Saved changes to "{event.title}".', 'success')
            return redirect(url_for('admin_events'))

    return render_template('admin_event_edit.html', form=form, event=event, today=date.today(),
                           layouts=LAYOUTS, event_types=EVENT_TYPE_CHOICES)


@app.route('/admin/events/<int:event_id>/delete', methods=['POST'])
@login_required
def delete_event(event_id):
    event = Event.query.get_or_404(event_id)
    title = event.title
    email = build_email(event, 'cancelled') if request.form.get('notify') == 'on' else None
    db.session.delete(event)
    db.session.commit()
    if email:
        send_email(*email)
        flash(f'Deleted "{title}"' + _email_note(email[0], 'that it was cancelled'), 'success')
    else:
        flash(f'Deleted "{title}".', 'success')
    return redirect(url_for('admin_events'))


# --- Availability management ------------------------------------------------

@app.route('/admin/availability')
@login_required
def admin_availability():
    ensure_default_weekly_hours()
    weekly = WeeklyHours.query.order_by(WeeklyHours.weekday).all()
    overrides = DateOverride.query.filter(DateOverride.date >= date.today()).order_by(DateOverride.date).all()
    return render_template(
        'availability.html', weekly=weekly, overrides=overrides,
        day_names=DAY_NAMES, today=date.today().isoformat(),
    )


@app.route('/admin/availability/weekly', methods=['POST'])
@login_required
def save_weekly_hours():
    ensure_default_weekly_hours()
    rows = WeeklyHours.query.order_by(WeeklyHours.weekday).all()
    updates = []
    for w in rows:
        enabled = request.form.get(f'enabled_{w.weekday}') == 'on'
        o = parse_hhmm(request.form.get(f'open_{w.weekday}'))
        c = parse_hhmm(request.form.get(f'close_{w.weekday}'))
        if enabled and (not o or not c or c <= o):
            flash(f'{DAY_NAMES[w.weekday]}: closing time must be after opening time.', 'error')
            return redirect(url_for('admin_availability'))
        updates.append((w, enabled, o, c))
    for w, enabled, o, c in updates:
        w.enabled, w.open_time, w.close_time = enabled, o or w.open_time, c or w.close_time
    db.session.commit()
    flash('Weekly hours saved.', 'success')
    return redirect(url_for('admin_availability'))


@app.route('/admin/availability/override', methods=['POST'])
@login_required
def add_date_override():
    try:
        d = datetime.strptime(request.form.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        flash('Please choose a valid date.', 'error')
        return redirect(url_for('admin_availability'))
    closed = request.form.get('mode', 'closed') == 'closed'
    o = parse_hhmm(request.form.get('open_time'))
    c = parse_hhmm(request.form.get('close_time'))
    if not closed and (not o or not c or c <= o):
        flash('For custom hours, closing time must be after opening time.', 'error')
        return redirect(url_for('admin_availability'))

    ov = DateOverride.query.filter_by(date=d).first() or DateOverride(date=d)
    ov.is_closed = closed
    ov.open_time, ov.close_time = (None, None) if closed else (o, c)
    ov.note = (request.form.get('note') or '').strip()[:200] or None
    db.session.add(ov)
    db.session.commit()
    flash(f'Saved {"closure" if closed else "custom hours"} for {d.isoformat()}.', 'success')
    return redirect(url_for('admin_availability'))


@app.route('/admin/availability/override/<int:override_id>/delete', methods=['POST'])
@login_required
def delete_date_override(override_id):
    ov = DateOverride.query.get_or_404(override_id)
    db.session.delete(ov)
    db.session.commit()
    flash('Date override removed; that day follows the weekly hours again.', 'success')
    return redirect(url_for('admin_availability'))


# --- Settings: off-site option and email wording -----------------------------

def _render_settings(drafts=None, errors=None, open_kind=None):
    templates = []
    for kind in EMAIL_TEMPLATES:
        subject, body, is_custom = get_email_template(kind)
        if drafts and kind in drafts:
            subject, body = drafts[kind]
        templates.append({
            'kind': kind, 'label': EMAIL_KIND_LABELS[kind], 'subject': subject, 'body': body,
            'is_custom': is_custom, 'errors': (errors or {}).get(kind, []),
        })
    return render_template(
        'admin_settings.html', offsite_enabled=offsite_enabled(), templates=templates,
        placeholders=EMAIL_PLACEHOLDERS, email_ready=email_configured(), open_kind=open_kind,
        subject_max=EMAIL_SUBJECT_MAX, body_max=EMAIL_BODY_MAX,
    )


@app.route('/admin/settings', methods=['GET', 'POST'])
@login_required
def admin_settings():
    if request.method == 'GET':
        return _render_settings(open_kind=request.args.get('open'))

    action = request.form.get('action')
    if action == 'offsite':
        enabled = request.form.get('offsite_enabled') == 'on'
        set_setting('offsite_enabled', '1' if enabled else '0')
        db.session.commit()
        flash('Off-site events are now ' + ('offered on the request form.' if enabled
                                            else 'hidden from the request form.'), 'success')
        return redirect(url_for('admin_settings'))

    if action == 'email':
        kind = request.form.get('kind')
        if kind not in EMAIL_TEMPLATES:
            abort(400)
        if request.form.get('reset') == '1':
            set_setting(f'email_{kind}_subject', None)
            set_setting(f'email_{kind}_body', None)
            db.session.commit()
            flash(f'Restored the default "{kind}" email.', 'success')
            return redirect(url_for('admin_settings', open=kind))

        subject = ' '.join((request.form.get('subject') or '').split())
        body = (request.form.get('body') or '').replace('\r\n', '\n').strip()
        errors = []
        if not subject:
            errors.append('The subject cannot be empty.')
        if not body:
            errors.append('The message cannot be empty.')
        if len(subject) > EMAIL_SUBJECT_MAX:
            errors.append(f'Keep the subject under {EMAIL_SUBJECT_MAX} characters.')
        if len(body) > EMAIL_BODY_MAX:
            errors.append(f'Keep the message under {EMAIL_BODY_MAX} characters.')
        unknown = unknown_placeholders(subject + '\n' + body)
        if unknown:
            errors.append('Unknown placeholder(s): ' + ', '.join('{' + p + '}' for p in unknown)
                          + '. Use only the placeholders listed on this page.')
        if errors:
            return _render_settings(drafts={kind: (subject, body)}, errors={kind: errors},
                                    open_kind=kind), 400

        default_subject, default_body = EMAIL_TEMPLATES[kind]
        # Store only what differs from the default, so future default improvements still apply.
        set_setting(f'email_{kind}_subject', None if subject == default_subject else subject)
        set_setting(f'email_{kind}_body', None if body == default_body.strip() else body)
        db.session.commit()
        flash(f'Saved the "{kind}" email.', 'success')
        return redirect(url_for('admin_settings', open=kind))

    abort(400)


# --- Admin accounts -----------------------------------------------------------

@app.route('/admin/manage', methods=['GET', 'POST'])
@login_required
def manage_admins():
    form = AddAdminForm()
    if form.validate_on_submit():
        if Admin.query.filter_by(username=form.username.data).first():
            flash('That username is already taken.', 'error')
        elif Admin.query.filter_by(email=form.email.data).first():
            flash('That email is already registered.', 'error')
        else:
            new_admin = Admin(username=form.username.data, email=form.email.data)
            new_admin.set_password(form.password.data)
            db.session.add(new_admin)
            db.session.commit()
            flash(f'Admin "{new_admin.username}" created.', 'success')
            return redirect(url_for('manage_admins'))
    admins = Admin.query.order_by(Admin.created_at.asc()).all()
    return render_template('manage_admins.html', form=form, admins=admins)


# ---------------------------------------------------------------------------
# CLI commands
# ---------------------------------------------------------------------------

@app.cli.command('init-db')
def init_db_cli():
    """Create all database tables and seed default hours. Run: flask init-db"""
    ensure_schema()
    ensure_default_weekly_hours()
    print('Database tables created (and default weekly hours seeded if none existed).')

    # Optional first-admin bootstrap for hosted deployments where there is no interactive
    # terminal: set ADMIN_USERNAME, ADMIN_EMAIL and ADMIN_PASSWORD. Only runs while no
    # admin exists, so it is safe to leave in place; remove ADMIN_PASSWORD afterwards.
    u, e, p = (os.environ.get(k, '').strip() for k in ('ADMIN_USERNAME', 'ADMIN_EMAIL', 'ADMIN_PASSWORD'))
    if u and e and p and Admin.query.count() == 0:
        admin = Admin(username=u, email=e)
        admin.set_password(p)
        db.session.add(admin)
        db.session.commit()
        print(f'First admin "{u}" created from environment variables.')


@app.cli.command('create-admin')
def create_admin_cli():
    """Create the first admin account from the command line. Run: flask create-admin"""
    import getpass
    username = input('Username: ').strip()
    email = input('Email: ').strip()
    password = getpass.getpass('Password: ')
    if Admin.query.filter_by(username=username).first():
        print('That username already exists.')
        return
    admin = Admin(username=username, email=email)
    admin.set_password(password)
    db.session.add(admin)
    db.session.commit()
    print(f'Admin "{username}" created.')


# Apply schema additions (settings table, events.is_offsite) on startup so a redeploy
# doesn't need a manual migration. Failures are logged; `flask init-db` does the same.
with app.app_context():
    try:
        ensure_schema()
    except Exception:
        app.logger.exception('Could not check/update the database schema on startup.')


if __name__ == '__main__':
    app.run(debug=True)
