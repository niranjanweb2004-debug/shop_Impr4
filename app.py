# app.py
"""
ShopManager single-file Flask app — final with:
- Single fixed admin (PLATFORM_ADMIN_EMAIL / PLATFORM_ADMIN_PASSWORD)
- Shop model, SubscriptionAudit log
- Stripe, Razorpay, Paytm integrations (optional: enable via env vars)
- OTP via Twilio (optional)
- Product, Sales, Invoice, Payments, Dashboard, Admin subscription management
How to run:
  pip install -r requirements.txt
  (set environment variables described below)
  python app.py
"""
import os
import uuid
import json
import secrets
import random
from decimal import Decimal
from datetime import datetime, timedelta
from functools import wraps
from io import BytesIO

from flask import (Flask, render_template, request, redirect, url_for, flash,
                   send_file, session as flask_session, abort)
from flask_sqlalchemy import SQLAlchemy
from flask_login import (LoginManager, login_user, logout_user, login_required,
                         current_user, UserMixin)
from werkzeug.security import generate_password_hash, check_password_hash
import pandas as pd

# Optional libs
try:
    import stripe
except Exception:
    stripe = None

try:
    from twilio.rest import Client as TwilioClient
except Exception:
    TwilioClient = None

# Razorpay optional
try:
    import razorpay
except Exception:
    razorpay = None

# Paytm optional (checksum lib)
try:
    from paytmchecksum import PaytmChecksum
except Exception:
    PaytmChecksum = None

# ----- CONFIG -----
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
TEMPLATES_DIR = os.path.join(BASE_DIR, 'templates')
STATIC_DIR = os.path.join(BASE_DIR, 'static')
DB_PATH = os.path.join(BASE_DIR, 'store.db')

# Read env - REQUIRED: set these in your shell or host
SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret-change-me')

# Fixed single admin credentials (set in env)
PLATFORM_ADMIN_EMAIL = os.environ.get('PLATFORM_ADMIN_EMAIL', 'admin@local')
PLATFORM_ADMIN_PASSWORD = os.environ.get('PLATFORM_ADMIN_PASSWORD', 'adminpass')

# Stripe
STRIPE_SECRET_KEY = os.environ.get('STRIPE_SECRET_KEY')
STRIPE_PUBLISHABLE_KEY = os.environ.get('STRIPE_PUBLISHABLE_KEY')
STRIPE_WEBHOOK_SECRET = os.environ.get('STRIPE_WEBHOOK_SECRET')
STRIPE_PRICE_IDS = {
    'monthly': os.environ.get('STRIPE_PRICE_MONTHLY', ''),
    'quarterly': os.environ.get('STRIPE_PRICE_QUARTERLY', ''),
    'yearly': os.environ.get('STRIPE_PRICE_YEARLY', '')
}

# Razorpay
RAZOR_KEY_ID = os.environ.get('RAZOR_KEY_ID')
RAZOR_KEY_SECRET = os.environ.get('RAZOR_KEY_SECRET')
RAZORPAY_WEBHOOK_SECRET = os.environ.get('RAZORPAY_WEBHOOK_SECRET')

# Paytm
PAYTM_MID = os.environ.get('PAYTM_MID')
PAYTM_MERCHANT_KEY = os.environ.get('PAYTM_MERCHANT_KEY')
PAYTM_TXN_URL = os.environ.get('PAYTM_TXN_URL', "https://securegw-stage.paytm.in/theia/processTransaction")

# Twilio (OTP + low-stock SMS)
TWILIO_ACCOUNT_SID = os.environ.get('TWILIO_ACCOUNT_SID')
TWILIO_AUTH_TOKEN = os.environ.get('TWILIO_AUTH_TOKEN')
TWILIO_FROM_NUMBER = os.environ.get('TWILIO_FROM_NUMBER')
ADMIN_MOBILE = os.environ.get('ADMIN_MOBILE')

LOW_STOCK_THRESHOLD = int(os.environ.get('LOW_STOCK_THRESHOLD', 3))

# Init optional clients
if stripe and STRIPE_SECRET_KEY:
    stripe.api_key = STRIPE_SECRET_KEY

twilio_client = None
if TwilioClient and TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN:
    twilio_client = TwilioClient(TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN)

rzp_client = None
if razorpay and RAZOR_KEY_ID and RAZOR_KEY_SECRET:
    try:
        rzp_client = razorpay.Client(auth=(RAZOR_KEY_ID, RAZOR_KEY_SECRET))
    except Exception:
        rzp_client = None

# Create folders
os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(STATIC_DIR, exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, 'css'), exist_ok=True)
os.makedirs(os.path.join(STATIC_DIR, 'js'), exist_ok=True)

app = Flask(__name__, template_folder=TEMPLATES_DIR, static_folder=STATIC_DIR)
app.config['SECRET_KEY'] = SECRET_KEY
app.config['SQLALCHEMY_DATABASE_URI'] = f"sqlite:///{DB_PATH}"
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db = SQLAlchemy(app)
login = LoginManager(app)
login.login_view = 'login'

# ----- HELPERS & MODELS -----
def gen_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:10]}"

class RoleEnum:
    ADMIN = "admin"
    CASHIER = "cashier"

class SubscriptionStatus:
    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELLED = "cancelled"

class User(UserMixin, db.Model):
    __tablename__ = 'users'
    user_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("U"))
    name = db.Column(db.String(100))
    email = db.Column(db.String(200), unique=True, index=True, nullable=False)
    phone = db.Column(db.String(30), nullable=True, unique=False)
    password_hash = db.Column(db.String(200), nullable=False)
    role = db.Column(db.String(20), default=RoleEnum.CASHIER)
    session_token = db.Column(db.String, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    subscription = db.relationship('Subscription', uselist=False, backref='user')
    shop = db.relationship('Shop', uselist=False, backref='owner')

    def get_id(self):
        return self.user_id

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class Shop(db.Model):
    __tablename__ = 'shops'
    shop_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("SH"))
    owner_user_id = db.Column(db.String, db.ForeignKey('users.user_id'), nullable=False)
    name = db.Column(db.String(200), nullable=False)
    upi_id = db.Column(db.String(100), nullable=True)
    bank_account = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

class Subscription(db.Model):
    __tablename__ = 'subscriptions'
    subscription_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("SUB"))
    user_id = db.Column(db.String, db.ForeignKey('users.user_id'), nullable=False)
    plan = db.Column(db.String(50), nullable=False)
    start_date = db.Column(db.DateTime, default=datetime.utcnow)
    end_date = db.Column(db.DateTime, nullable=False)
    status = db.Column(db.String(20), default=SubscriptionStatus.ACTIVE)
    stripe_subscription_id = db.Column(db.String, nullable=True)

    def is_active(self):
        now = datetime.utcnow()
        return self.status == SubscriptionStatus.ACTIVE and self.end_date >= now

    def days_left(self):
        delta = self.end_date - datetime.utcnow()
        return max(delta.days, 0)

class SubscriptionAudit(db.Model):
    __tablename__ = 'subscription_audit'
    id = db.Column(db.Integer, primary_key=True)
    admin_user_id = db.Column(db.String, db.ForeignKey('users.user_id'))
    target_user_id = db.Column(db.String)
    days = db.Column(db.Integer)
    note = db.Column(db.String(500))
    timestamp = db.Column(db.DateTime, default=datetime.utcnow)

class Product(db.Model):
    __tablename__ = 'products'
    product_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("P"))
    name = db.Column(db.String(200), nullable=False)
    price = db.Column(db.Numeric(12,2), nullable=False)
    purchase_price = db.Column(db.Numeric(12,2), nullable=True)
    quantity_in_stock = db.Column(db.Integer, default=0)
    category = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

class Sale(db.Model):
    __tablename__ = 'sales'
    sale_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("S"))
    sale_datetime = db.Column(db.DateTime, default=datetime.utcnow)
    total_price = db.Column(db.Numeric(12,2), nullable=False)
    total_cost = db.Column(db.Numeric(12,2), nullable=True)
    cashier_id = db.Column(db.String, db.ForeignKey('users.user_id'), nullable=True)
    items = db.relationship('SaleItem', backref='sale', cascade='all, delete-orphan')

class SaleItem(db.Model):
    __tablename__ = 'sale_items'
    id = db.Column(db.Integer, primary_key=True)
    sale_id = db.Column(db.String, db.ForeignKey('sales.sale_id'))
    product_id = db.Column(db.String, db.ForeignKey('products.product_id'))
    product_name = db.Column(db.String(200))
    quantity_sold = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(12,2), nullable=False)
    unit_cost = db.Column(db.Numeric(12,2), nullable=True)
    line_total = db.Column(db.Numeric(12,2), nullable=False)

class Customer(db.Model):
    __tablename__ = 'customers'
    customer_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("C"))
    name = db.Column(db.String(200), nullable=False)
    phone = db.Column(db.String(30), nullable=True)
    email = db.Column(db.String(200), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    invoices = db.relationship('Invoice', backref='customer', cascade='all, delete-orphan')
    payments = db.relationship('Payment', backref='customer', cascade='all, delete-orphan')

class Invoice(db.Model):
    __tablename__ = 'invoices'
    invoice_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("INV"))
    customer_id = db.Column(db.String, db.ForeignKey('customers.customer_id'), nullable=True)
    invoice_datetime = db.Column(db.DateTime, default=datetime.utcnow)
    total_amount = db.Column(db.Numeric(12,2), nullable=False, default=Decimal('0.00'))
    paid_amount = db.Column(db.Numeric(12,2), nullable=False, default=Decimal('0.00'))
    due_amount = db.Column(db.Numeric(12,2), nullable=False, default=Decimal('0.00'))
    status = db.Column(db.String(20), default='unpaid')
    notes = db.Column(db.String, nullable=True)
    items = db.relationship('InvoiceItem', backref='invoice', cascade='all, delete-orphan')
    payments = db.relationship('Payment', backref='invoice', cascade='all, delete-orphan')

class InvoiceItem(db.Model):
    __tablename__ = 'invoice_items'
    id = db.Column(db.Integer, primary_key=True)
    invoice_id = db.Column(db.String, db.ForeignKey('invoices.invoice_id'))
    product_id = db.Column(db.String, db.ForeignKey('products.product_id'))
    product_name = db.Column(db.String(200))
    quantity = db.Column(db.Integer, nullable=False)
    unit_price = db.Column(db.Numeric(12,2), nullable=False)
    line_total = db.Column(db.Numeric(12,2), nullable=False)

class Payment(db.Model):
    __tablename__ = 'payments'
    payment_id = db.Column(db.String, primary_key=True, default=lambda: gen_id("PAY"))
    invoice_id = db.Column(db.String, db.ForeignKey('invoices.invoice_id'), nullable=True)
    customer_id = db.Column(db.String, db.ForeignKey('customers.customer_id'), nullable=True)
    payment_datetime = db.Column(db.DateTime, default=datetime.utcnow)
    amount = db.Column(db.Numeric(12,2), nullable=False)
    method = db.Column(db.String(50), nullable=False)
    note = db.Column(db.String, nullable=True)

class OTP(db.Model):
    __tablename__ = 'otps'
    id = db.Column(db.Integer, primary_key=True)
    phone = db.Column(db.String(30), nullable=False)
    code = db.Column(db.String(10), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)
    used = db.Column(db.Boolean, default=False)

with app.app_context():
    db.create_all()

# ----- Login manager loader -----
@login.user_loader
def load_user(user_id):
    return User.query.get(user_id)

# ----- Utilities (SMS etc.) -----
def send_sms(to_number, message):
    if not twilio_client or not TWILIO_FROM_NUMBER:
        app.logger.warning("Twilio not configured — SMS not sent: %s -> %s", to_number, message)
        return False
    try:
        twilio_client.messages.create(body=message, from_=TWILIO_FROM_NUMBER, to=to_number)
        app.logger.info("Sent SMS to %s", to_number)
        return True
    except Exception as e:
        app.logger.exception("Twilio send failed: %s", e)
        return False

def check_and_alert_low_stock(prod: Product):
    try:
        if prod.quantity_in_stock is not None and prod.quantity_in_stock < LOW_STOCK_THRESHOLD:
            msg = f"Low stock alert: {prod.name} (SKU {prod.product_id}) has only {prod.quantity_in_stock} left."
            if ADMIN_MOBILE:
                send_sms(ADMIN_MOBILE, msg)
    except Exception as e:
        app.logger.exception("Low stock alert failed: %s", e)

def to_decimal(v):
    if v is None:
        return Decimal('0.00')
    return Decimal(str(v))

# ----- Single-active-session check -----
@app.before_request
def check_single_session():
    if current_user.is_authenticated:
        token_db = getattr(current_user, 'session_token', None)
        token_cookie = flask_session.get('session_token')
        if token_db and token_cookie and token_db != token_cookie:
            logout_user()
            flask_session.pop('session_token', None)
            flash("Your session ended because you logged in from another device.", "warning")
            return redirect(url_for('login'))
        if token_db and not token_cookie:
            logout_user()
            flash("Session invalid. Please log in again.", "warning")
            return redirect(url_for('login'))

# ----- Subscription decorator -----
def subscription_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        sub = getattr(current_user, 'subscription', None)
        if not sub or not sub.is_active():
            flash("This feature requires an active subscription. Please subscribe.", "warning")
            return redirect(url_for('subscription'))
        return f(*args, **kwargs)
    return wrapped

# ----- Templates & static auto-creation -----
BASE_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ShopManager</title>
<link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css" rel="stylesheet">
<script src="https://cdn.jsdelivr.net/npm/chart.js"></script>
<link rel="stylesheet" href="{{ url_for('static', filename='css/custom.css') }}"></head><body>
<nav class="navbar navbar-expand-lg navbar-dark bg-primary"><div class="container-fluid"><a class="navbar-brand" href="{{ url_for('dashboard') }}">ShopManager</a>
<div class="d-flex">{% if current_user.is_authenticated %}<span class="navbar-text text-white me-3">Hi, {{ current_user.name }}</span>{% if current_user.role == 'admin' %}<a class="btn btn-outline-light btn-sm me-2" href="{{ url_for('admin_subscriptions') }}">Admin</a>{% endif %}<a class="btn btn-light btn-sm" href="{{ url_for('logout') }}">Logout</a>{% else %}<a class="btn btn-light btn-sm" href="{{ url_for('login') }}">Login</a>{% endif %}</div></div></nav>
<div class="container-fluid"><div class="row"><nav class="col-md-2 bg-light sidebar py-3"><ul class="nav flex-column">
<li class="nav-item"><a class="nav-link" href="{{ url_for('dashboard') }}">Dashboard</a></li>
<li class="nav-item"><a class="nav-link" href="{{ url_for('products') }}">Products</a></li>
<li class="nav-item"><a class="nav-link" href="{{ url_for('customers') }}">Customers</a></li>
<li class="nav-item"><a class="nav-link" href="{{ url_for('new_invoice') }}">Create Bill</a></li>
<li class="nav-item"><a class="nav-link" href="{{ url_for('sales') }}">Sales</a></li>
<li class="nav-item"><a class="nav-link" href="{{ url_for('record_payment_route') }}">Record Payment</a></li>
</ul></nav><main class="col-md-10 py-4">{% with messages = get_flashed_messages(with_categories=true) %}{% if messages %}{% for cat,msg in messages %}<div class="alert alert-{{ cat }} alert-dismissible fade show" role="alert">{{ msg }}<button type="button" class="btn-close" data-bs-dismiss="alert"></button></div>{% endfor %}{% endif %}{% endwith %}{% block content %}{% endblock %}</main></div></div>
<script src="https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/js/bootstrap.bundle.min.js"></script><script src="{{ url_for('static', filename='js/dashboard.js') }}"></script></body></html>"""

# other templates kept compact — will be written by ensure_files()
DASHBOARD_HTML = """{% extends "base.html" %}{% block content %}<h2>Dashboard</h2>
<div class="row">
  <div class="col-md-3"><div class="card p-3 mb-3"><h6>Total Revenue</h6><h3>₹ {{ '%.2f'|format(total_revenue) }}</h3><small>Profit ₹ {{ '%.2f'|format(total_profit) }}</small></div></div>
  <div class="col-md-3"><div class="card p-3 mb-3"><h6>Items Sold</h6><h3>{{ total_items_sold }}</h3></div></div>
  <div class="col-md-6"><div class="card p-3"><h6>Low Stock</h6>{% if low_stock %}<ul>{% for p in low_stock %}<li>{{ p.name }} — {{ p.quantity_in_stock }}</li>{% endfor %}</ul>{% else %}<p>No low stock</p>{% endif %}</div></div>
</div>
<div class="row mt-3">
  <div class="col-md-6"><div class="card p-3"><h6>Sales Trend (last 30d)</h6><canvas id="trendChart"></canvas></div></div>
  <div class="col-md-6"><div class="card p-3"><h6>Best Selling</h6><canvas id="bestChart"></canvas></div></div>
</div>
<script>
const trendDays = {{ trend_days|tojson }}; const trendValues = {{ trend_values|tojson }};
const bestLabels = {{ best_labels|tojson }}; const bestValues = {{ best_values|tojson }};
</script>{% endblock %}"""

ADMIN_SUBSCRIPTIONS_HTML = """{% extends "base.html" %}{% block content %}
<h2>Subscriptions</h2>
<p>Total active: {{ total_active }} | Total subscriptions: {{ total_all }}</p>
<table class="table">
<thead><tr><th>User Email</th><th>Shop</th><th>Plan</th><th>End date</th><th>Status</th><th>Extend</th></tr></thead>
<tbody>
{% for s in subs %}
<tr>
  <td>{{ s.user.email if s.user else '—' }}</td>
  <td>{{ s.user.shop.name if s.user and s.user.shop else '—' }}</td>
  <td>{{ s.plan }}</td>
  <td>{{ s.end_date }}</td>
  <td>{{ s.status }}</td>
  <td>
    <form method="post" action="{{ url_for('admin_extend_subscription', user_id=s.user.user_id) }}" style="display:inline;">
      <input type="number" name="days" value="30" min="1" style="width:70px" />
      <input type="text" name="note" placeholder="note (optional)" style="width:180px" />
      <button class="btn btn-sm btn-outline-primary" onclick="return confirm('Extend subscription?')">Extend</button>
    </form>
  </td>
</tr>
{% endfor %}
</tbody>
</table>
<h3>Audit log</h3>
<table class="table"><thead><tr><th>When</th><th>Admin</th><th>Target User</th><th>Days</th><th>Note</th></tr></thead><tbody>
{% for a in audits %}<tr><td>{{ a.timestamp }}</td><td>{{ a.admin_user_id }}</td><td>{{ a.target_user_id }}</td><td>{{ a.days }}</td><td>{{ a.note }}</td></tr>{% endfor %}
</tbody></table>
{% endblock %}"""

# minimal templates for products/customers/etc. (kept compact in ensure_files())
# PAYTM redirect template
PAYTM_REDIRECT_HTML = """<html><body><form id="paytm_form" method="post" action="{{ paytm_url }}">{% for k,v in paytm_params.items() %}<input type="hidden" name="{{ k }}" value="{{ v }}">{% endfor %}</form><script>document.getElementById('paytm_form').submit();</script></body></html>"""

CSS_CONTENT = "body { font-family: system-ui, -apple-system, Roboto, Arial; } .sidebar{min-height:100vh;}"
JS_CONTENT = """document.addEventListener("DOMContentLoaded", function(){try { const trendCtx = document.getElementById('trendChart')?.getContext('2d'); if(trendCtx && typeof trendDays !== 'undefined'){ new Chart(trendCtx,{type:'line',data:{labels:trendDays,datasets:[{label:'Revenue',data:trendValues,fill:true}]},options:{responsive:true}}); } const bestCtx = document.getElementById('bestChart')?.getContext('2d'); if(bestCtx && typeof bestLabels !== 'undefined'){ new Chart(bestCtx,{type:'bar',data:{labels:bestLabels,datasets:[{label:'Units sold',data:bestValues}]},options:{responsive:true}}); } } catch(e){console.error(e);} });"""

def ensure_files():
    templates = {
        'base.html': BASE_HTML,
        'dashboard.html': DASHBOARD_HTML,
        'admin_subscriptions.html': ADMIN_SUBSCRIPTIONS_HTML,
        'paytm_redirect.html': PAYTM_REDIRECT_HTML,
        'products.html': """{% extends "base.html" %}{% block content %}<h2>Products</h2><a class="btn btn-primary mb-3" href="{{ url_for('add_product') }}">Add Product</a><table class="table"><thead><tr><th>SKU</th><th>Name</th><th>Price</th><th>Stock</th><th>Actions</th></tr></thead><tbody>{% for p in products %}<tr><td>{{ p.product_id }}</td><td>{{ p.name }}</td><td>₹ {{ '%.2f'|format(p.price) }}</td><td>{{ p.quantity_in_stock }}</td><td><a class="btn btn-sm btn-secondary" href="{{ url_for('edit_product', product_id=p.product_id) }}">Edit</a><form style="display:inline" method="post" action="{{ url_for('delete_product', product_id=p.product_id) }}"><button class="btn btn-sm btn-danger" onclick="return confirm('Delete?')">Delete</button></form></td></tr>{% endfor %}</tbody></table>{% endblock %}""",
        'product_form.html': """{% extends "base.html" %}{% block content %}<h2>{{ action }} Product</h2><form method="post"><div class="mb-3"><label>Name</label><input class="form-control" name="name" required value="{{ product.name if product else '' }}"></div><div class="mb-3"><label>Price</label><input class="form-control" name="price" type="number" step="0.01" required value="{{ product.price if product else '' }}"></div><div class="mb-3"><label>Purchase Price</label><input class="form-control" name="purchase_price" type="number" step="0.01" value="{{ product.purchase_price if product and product.purchase_price is not none else '' }}"></div><div class="mb-3"><label>Quantity</label><input class="form-control" name="quantity_in_stock" type="number" required value="{{ product.quantity_in_stock if product else 0 }}"></div><div class="mb-3"><label>Category</label><input class="form-control" name="category" value="{{ product.category if product else '' }}"></div><button class="btn btn-primary">{{ action }}</button> <a class="btn btn-secondary" href="{{ url_for('products') }}">Cancel</a></form>{% endblock %}""",
        'sales.html': """{% extends "base.html" %}{% block content %}<h2>Sales</h2><table class="table"><thead><tr><th>Sale ID</th><th>Date</th><th>Total</th></tr></thead><tbody>{% for s in sales %}<tr><td>{{ s.sale_id }}</td><td>{{ s.sale_datetime }}</td><td>₹ {{ '%.2f'|format(s.total_price) }}</td></tr>{% endfor %}</tbody></table>{% endblock %}""",
        'sale_form.html': """{% extends "base.html" %}{% block content %}<h2>Create Sale</h2><form method="post"><table class="table"><thead><tr><th>Product</th><th>Price</th><th>Available</th><th>Qty</th></tr></thead><tbody>{% for p in products %}<tr><td>{{ p.name }}</td><td>₹ {{ '%.2f'|format(p.price) }}</td><td>{{ p.quantity_in_stock }}</td><td><input class="form-control" name="qty_{{ p.product_id }}" type="number" min="0" max="{{ p.quantity_in_stock }}" value="0"></td></tr>{% endfor %}</tbody></table><button class="btn btn-success">Create Sale</button></form>{% endblock %}""",
        'invoice_form.html': """{% extends "base.html" %}{% block content %}<h2>Create Invoice</h2><form method="post"><div class="mb-3"><label>Customer</label><select name="customer_id" class="form-control"><option value=''>Walk-in / New</option>{% for c in customers %}<option value="{{ c.customer_id }}">{{ c.name }}{% if c.phone %} ({{ c.phone }}){% endif %}</option>{% endfor %}</select></div><h5>Items</h5><table class="table" id="items-table"><thead><tr><th>Product</th><th>Qty</th><th>Unit Price</th><th>Line Total</th><th></th></tr></thead><tbody><tr><td><select name="item_pid[]" class="form-control"><option value=''>--select--</option>{% for p in products %}<option value="{{ p.product_id }}" data-price="{{ p.price }}">{{ p.name }}</option>{% endfor %}</select></td><td><input name="item_qty[]" class="form-control" type="number" min="1" value="1"></td><td><input class="form-control unit-price" readonly></td><td><input class="form-control line-total" readonly></td><td><button type="button" class="btn btn-danger remove-row">X</button></td></tr></tbody></table><button type="button" id="add-row" class="btn btn-sm btn-outline-secondary">Add item</button><div class="mb-3 mt-3"><label>Notes</label><textarea name="notes" class="form-control"></textarea></div><button class="btn btn-success">Create Invoice</button></form><script>document.getElementById('add-row').addEventListener('click', function(){  const tbody = document.querySelector('#items-table tbody');  const row = tbody.rows[0].cloneNode(true);  row.querySelectorAll('input').forEach(i=> i.value = i.name && i.name.includes('qty') ? 1 : '');  tbody.appendChild(row);});document.addEventListener('change', function(e){  if(e.target.matches('select[name=\"item_pid[]\"]')){    const price = e.target.selectedOptions[0].dataset.price || 0;    const row = e.target.closest('tr');    row.querySelector('.unit-price').value = price;    const qty = row.querySelector('input[name=\"item_qty[]\"]').value || 1;    row.querySelector('.line-total').value = (price * qty).toFixed(2);  }  if(e.target.matches('input[name=\"item_qty[]\"]')){    const row = e.target.closest('tr');    const price = parseFloat(row.querySelector('.unit-price').value) || 0;    const qty = parseInt(e.target.value) || 0;    row.querySelector('.line-total').value = (price*qty).toFixed(2);  }});document.addEventListener('click', function(e){  if(e.target.matches('.remove-row')){    const tbody = document.querySelector('#items-table tbody');    if(tbody.rows.length > 1) e.target.closest('tr').remove();  }});</script>{% endblock %}""",
        'invoice_view.html': """{% extends "base.html" %}{% block content %}<h2>Invoice {{ invoice.invoice_id }}</h2><p>Customer: {{ invoice.customer.name if invoice.customer else 'Walk-in' }}</p><p>Date: {{ invoice.invoice_datetime }}</p><table class="table"><thead><tr><th>Product</th><th>Qty</th><th>Unit</th><th>Line</th></tr></thead><tbody>{% for it in invoice.items %}<tr><td>{{ it.product_name }}</td><td>{{ it.quantity }}</td><td>₹ {{ '%.2f'|format(it.unit_price) }}</td><td>₹ {{ '%.2f'|format(it.line_total) }}</td></tr>{% endfor %}</tbody></table><p>Total: ₹ {{ '%.2f'|format(invoice.total_amount) }}</p><p>Paid: ₹ {{ '%.2f'|format(invoice.paid_amount) }}</p><p>Due: ₹ {{ '%.2f'|format(invoice.due_amount) }}</p><p>Status: {{ invoice.status }}</p><h5>Payments</h5>{% if payments %}<ul>{% for p in payments %}<li>{{ p.payment_datetime }} — ₹ {{ '%.2f'|format(p.amount) }} ({{ p.method }}) — {{ p.note }}</li>{% endfor %}</ul>{% else %}<p>No payments yet.</p>{% endif %}<a class="btn btn-primary" href="{{ url_for('record_payment_route') }}">Record Payment</a>{% endblock %}""",
        'record_payment.html': """{% extends "base.html" %}{% block content %}<h2>Record Payment</h2><form method="post"><div class="mb-3"><label>Apply to Invoice (optional)</label><select name="invoice_id" class="form-control"><option value=''>No invoice (advance)</option>{% for inv in invoices %}<option value="{{ inv.invoice_id }}">{{ inv.invoice_id }} — {{ inv.customer.name if inv.customer else 'Walk-in' }} — Due: ₹{{ '%.2f'|format(inv.due_amount) }}</option>{% endfor %}</select></div><div class="mb-3"><label>Customer (optional)</label><select name="customer_id" class="form-control"><option value=''>—</option>{% for c in customers %}<option value="{{ c.customer_id }}">{{ c.name }}</option>{% endfor %}</select></div><div class="mb-3"><label>Amount</label><input class="form-control" name="amount" type="number" step="0.01" required></div><div class="mb-3"><label>Method</label><select name="method" class="form-control"><option value="cash">Cash</option><option value="card">Card</option><option value="stripe">Stripe</option><option value="bank">Bank Transfer</option><option value="adjustment">Adjustment</option></select></div><div class="mb-3"><label>Note</label><input class="form-control" name="note"></div><button class="btn btn-success">Record Payment</button></form>{% endblock %}""",
        'customers.html': """{% extends "base.html" %}{% block content %}<h2>Customers</h2><a class="btn btn-primary mb-3" href="{{ url_for('add_customer') }}">Add Customer</a><form class="mb-3" method="get" action="{{ url_for('search_customers') }}"><div class="input-group"><input class="form-control" name="q" placeholder="Search by name / phone / email"><button class="btn btn-outline-secondary">Search</button></div></form><table class="table"><thead><tr><th>Name</th><th>Phone</th><th>Email</th><th>Actions</th></tr></thead><tbody>{% for c in customers %}<tr><td>{{ c.name }}</td><td>{{ c.phone }}</td><td>{{ c.email }}</td><td><a class="btn btn-sm btn-primary" href="{{ url_for('view_customer', customer_id=c.customer_id) }}">View</a></td></tr>{% endfor %}</tbody></table>{% endblock %}""",
        'customer_form.html': """{% extends "base.html" %}{% block content %}<h2>Add Customer</h2><form method="post"><div class="mb-3"><label>Name</label><input class="form-control" name="name" required></div><div class="mb-3"><label>Phone</label><input class="form-control" name="phone"></div><div class="mb-3"><label>Email</label><input class="form-control" name="email" type="email"></div><button class="btn btn-success">Add</button></form>{% endblock %}""",
        'customer_view.html': """{% extends "base.html" %}{% block content %}<h2>Customer: {{ customer.name }}</h2><p>Phone: {{ customer.phone }} | Email: {{ customer.email }}</p><h4>Invoices</h4><table class="table"><thead><tr><th>Invoice</th><th>Date</th><th>Total</th><th>Due</th><th>Status</th></tr></thead><tbody>{% for inv in invoices %}<tr><td><a href="{{ url_for('view_invoice', invoice_id=inv.invoice_id) }}">{{ inv.invoice_id }}</a></td><td>{{ inv.invoice_datetime }}</td><td>₹{{ '%.2f'|format(inv.total_amount) }}</td><td>₹{{ '%.2f'|format(inv.due_amount) }}</td><td>{{ inv.status }}</td></tr>{% endfor %}</tbody></table><h4>Payments</h4>{% if payments %}<ul>{% for p in payments %}<li>{{ p.payment_datetime }} — ₹ {{ '%.2f'|format(p.amount) }} ({{ p.method }})</li>{% endfor %}</ul>{% else %}<p>No payments yet</p>{% endif %}{% endblock %}""",
        'request_otp.html': """{% extends "base.html" %}{% block content %}<h2>Login with OTP</h2><form method="post"><div class="mb-3"><label>Mobile number (E.164) e.g. +9199xxxx</label><input class="form-control" name="phone" required></div><button class="btn btn-primary">Send OTP</button></form>{% endblock %}""",
        'verify_otp.html': """{% extends "base.html" %}{% block content %}<h2>Verify OTP</h2><form method="post"><input type="hidden" name="phone" value="{{ phone }}"><div class="mb-3"><label>OTP</label><input class="form-control" name="code" required></div><button class="btn btn-success">Verify & Login</button></form>{% endblock %}""",
        'subscription.html': """{% extends "base.html" %}{% block content %}<h2>Subscription</h2>{% if subscription %}<p>Plan: {{ subscription.plan }} | End: {{ subscription.end_date }} | Days left: {{ subscription.days_left() }}</p>{% else %}<p>No subscription found.</p>{% endif %}<hr><h4>Choose plan</h4><div class="row"><div class="col-md-4"><div class="card p-3"><h5>Monthly</h5><form action="{{ url_for('create_checkout_session', plan='monthly') }}" method="post"><button class="btn btn-primary">Subscribe Monthly</button></form></div></div><div class="col-md-4"><div class="card p-3"><h5>Quarterly</h5><form action="{{ url_for('create_checkout_session', plan='quarterly') }}" method="post"><button class="btn btn-primary">Subscribe Quarterly</button></form></div></div><div class="col-md-4"><div class="card p-3"><h5>Yearly</h5><form action="{{ url_for('create_checkout_session', plan='yearly') }}" method="post"><button class="btn btn-primary">Subscribe Yearly</button></form></div></div></div>{% endblock %}""",
        'login.html': """{% extends "base.html" %}{% block content %}<h2>Login</h2><form method="post"><div class="mb-3"><label>Email</label><input class="form-control" name="email" required></div><div class="mb-3"><label>Password</label><input class="form-control" name="password" type="password" required></div><button class="btn btn-primary">Login</button> <a class="btn btn-link" href="{{ url_for('request_otp') }}">Login with OTP</a> <a class="btn btn-link" href="{{ url_for('register') }}">Register</a></form>{% endblock %}""",
        'register.html': """{% extends "base.html" %}{% block content %}<h2>Register</h2><form method="post"><div class="mb-3"><label>Name</label><input class="form-control" name="name" required></div><div class="mb-3"><label>Email</label><input class="form-control" name="email" required></div><div class="mb-3"><label>Phone</label><input class="form-control" name="phone"></div><div class="mb-3"><label>Password</label><input class="form-control" name="password" type="password" required></div><button class="btn btn-success">Register</button></form>{% endblock %}""",
        'search_results.html': """{% extends "base.html" %}{% block content %}<h2>Search results for '{{ q }}'</h2><h4>Customers</h4>{% if customers %}<ul>{% for c in customers %}<li><a href="{{ url_for('view_customer', customer_id=c.customer_id) }}">{{ c.name }} ({{ c.phone or c.email }})</a></li>{% endfor %}</ul>{% else %}<p>No customers found.</p>{% endif %}<h4>Invoices</h4>{% if invoices %}<ul>{% for inv in invoices %}<li><a href="{{ url_for('view_invoice', invoice_id=inv.invoice_id) }}">{{ inv.invoice_id }}</a> — {{ inv.customer.name if inv.customer else 'Walk-in' }} — ₹{{ '%.2f'|format(inv.total_amount) }}</li>{% endfor %}</ul>{% else %}<p>No invoices found.</p>{% endif %}<h4>Payments</h4>{% if payments %}<ul>{% for p in payments %}<li>{{ p.payment_datetime }} — ₹ {{ '%.2f'|format(p.amount) }} — {{ p.customer.name if p.customer else p.invoice_id }}</li>{% endfor %}</ul>{% else %}<p>No payments found.</p>{% endif %}{% endblock %}"""
    }
    for name, content in templates.items():
        path = os.path.join(TEMPLATES_DIR, name)
        if not os.path.exists(path):
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content)
    css_path = os.path.join(STATIC_DIR, 'css', 'custom.css')
    if not os.path.exists(css_path):
        with open(css_path, 'w', encoding='utf-8') as f:
            f.write(CSS_CONTENT)
    js_path = os.path.join(STATIC_DIR, 'js', 'dashboard.js')
    if not os.path.exists(js_path):
        with open(js_path, 'w', encoding='utf-8') as f:
            f.write(JS_CONTENT)

ensure_files()

# ----- Business helpers -----
def create_invoice_for_customer(customer, items_list, notes=None, apply_advances=True):
    with db.session.begin_nested():
        inv = Invoice(customer_id=customer.customer_id if customer else None, notes=notes,
                      total_amount=Decimal('0.00'), paid_amount=Decimal('0.00'), due_amount=Decimal('0.00'),
                      status='unpaid')
        db.session.add(inv)
        total = Decimal('0.00')
        for pid, qty in items_list:
            prod = Product.query.get(pid)
            if not prod:
                db.session.rollback()
                raise ValueError(f"Product {pid} not found")
            qty = int(qty)
            line_total = (prod.price * qty)
            ii = InvoiceItem(invoice=inv, product_id=prod.product_id, product_name=prod.name,
                             quantity=qty, unit_price=prod.price, line_total=line_total)
            db.session.add(ii)
            total += Decimal(str(line_total))
        inv.total_amount = total
        inv.due_amount = total
        inv.status = 'unpaid'
        db.session.flush()
        # apply advances if any
        if apply_advances and customer:
            advance_sum = db.session.query(db.func.coalesce(db.func.sum(Payment.amount), 0)).filter(
                Payment.customer_id == customer.customer_id,
                Payment.invoice_id == None
            ).scalar() or Decimal('0.00')
            advance_sum = Decimal(str(advance_sum))
            if advance_sum > 0:
                use = min(advance_sum, inv.total_amount)
                payment = Payment(invoice_id=inv.invoice_id, customer_id=customer.customer_id,
                                  amount=use, method='advance-auto', note='Applied customer advance')
                db.session.add(payment)
                inv.paid_amount = (inv.paid_amount or Decimal('0.00')) + use
                inv.due_amount = max(inv.total_amount - inv.paid_amount, Decimal('0.00'))
                inv.status = 'paid' if inv.due_amount == 0 else 'partial'
        db.session.commit()
        return inv

def record_payment(invoice_id=None, customer_id=None, amount=0.0, method='cash', note=None, apply_to_invoice=True):
    amount_dec = Decimal(str(amount))
    if amount_dec <= 0:
        raise ValueError("Amount must be positive")
    with db.session.begin_nested():
        payment = Payment(invoice_id=invoice_id, customer_id=customer_id, amount=amount_dec, method=method, note=note)
        db.session.add(payment)
        if invoice_id and apply_to_invoice:
            inv = Invoice.query.get(invoice_id)
            if not inv:
                db.session.rollback()
                raise ValueError("Invoice not found")
            inv.paid_amount = (inv.paid_amount or Decimal('0.00')) + amount_dec
            inv.due_amount = max(inv.total_amount - inv.paid_amount, Decimal('0.00'))
            inv.status = 'paid' if inv.due_amount == 0 else ('partial' if inv.paid_amount > 0 else 'unpaid')
            db.session.commit()
            return payment, inv
        else:
            db.session.commit()
            return payment, None

# ----- Views: dashboard, auth, products, sales, invoices, payments, search -----
@app.route('/')
@login_required
def dashboard():
    total_revenue = db.session.query(db.func.coalesce(db.func.sum(Sale.total_price), 0)).scalar() or 0
    total_cost = db.session.query(db.func.coalesce(db.func.sum(Sale.total_cost), 0)).scalar() or 0
    total_profit = Decimal(str(total_revenue)) - Decimal(str(total_cost))
    total_items_sold = db.session.query(db.func.coalesce(db.func.sum(SaleItem.quantity_sold), 0)).scalar() or 0
    low_stock = Product.query.filter(Product.quantity_in_stock <= LOW_STOCK_THRESHOLD).all()
    best = (db.session.query(SaleItem.product_name, db.func.sum(SaleItem.quantity_sold).label('qty')).group_by(SaleItem.product_name).order_by(db.func.sum(SaleItem.quantity_sold).desc()).limit(10).all())
    thirty_days_ago = datetime.utcnow() - timedelta(days=30)
    sales_trend = (db.session.query(db.func.date(Sale.sale_datetime).label('day'), db.func.sum(Sale.total_price).label('revenue')).filter(Sale.sale_datetime >= thirty_days_ago).group_by(db.func.date(Sale.sale_datetime)).order_by(db.func.date(Sale.sale_datetime)).all())
    trend_days = [row[0].isoformat() for row in sales_trend]
    trend_values = [float(row[1]) for row in sales_trend]
    best_labels = [r[0] for r in best]
    best_values = [int(r[1]) for r in best]
    return render_template('dashboard.html', total_revenue=float(total_revenue), total_profit=float(total_profit), total_items_sold=int(total_items_sold), low_stock=low_stock, best_labels=best_labels, best_values=best_values, trend_days=trend_days, trend_values=trend_values)

# Register (force role = cashier)
@app.route('/register', methods=['GET','POST'])
def register():
    if request.method == 'POST':
        name = request.form.get('name','').strip()
        email = request.form.get('email','').strip().lower()
        phone = request.form.get('phone','').strip() or None
        password = request.form.get('password')

        role = RoleEnum.CASHIER  # ALWAYS cashier on register

        if not name or not email or not password:
            flash('Fill all required fields', 'danger')
            return redirect(url_for('register'))
        if User.query.filter_by(email=email).first():
            flash('Email already registered', 'danger'); return redirect(url_for('register'))
        user = User(name=name, email=email, phone=phone, role=role)
        user.set_password(password)
        db.session.add(user); db.session.commit()
        # Create Shop
        try:
            if role == RoleEnum.CASHIER:
                shop_name = f"{name}'s Shop"
                shop = Shop(owner_user_id=user.user_id, name=shop_name)
                db.session.add(shop); db.session.commit()
        except Exception:
            pass
        # free 7-day trial
        sub = Subscription(user_id=user.user_id, plan='free-trial', start_date=datetime.utcnow(), end_date=datetime.utcnow()+timedelta(days=7), status=SubscriptionStatus.ACTIVE)
        db.session.add(sub); db.session.commit()
        # login
        token = secrets.token_urlsafe(32)
        user.session_token = token; db.session.commit()
        flask_session['session_token'] = token
        login_user(user)
        flash('Registered — free 7-day trial activated', 'success')
        return redirect(url_for('dashboard'))
    return render_template('register.html')

@app.route('/login', methods=['GET','POST'])
def login():
    if request.method == 'POST':
        email = request.form.get('email','').strip().lower()
        password = request.form.get('password')
        user = User.query.filter_by(email=email).first()
        if user and user.check_password(password):
            token = secrets.token_urlsafe(32)
            user.session_token = token; db.session.commit()
            flask_session['session_token'] = token
            login_user(user)
            flash('Logged in', 'success')
            return redirect(url_for('dashboard'))
        flash('Invalid credentials', 'danger')
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    current_user.session_token = None
    db.session.commit()
    flask_session.pop('session_token', None)
    logout_user()
    flash('Logged out', 'info')
    return redirect(url_for('login'))

# OTP routes
@app.route('/request-otp', methods=['GET','POST'])
def request_otp():
    if request.method == 'POST':
        phone = request.form.get('phone','').strip()
        if not phone:
            flash('Enter phone number', 'danger'); return redirect(url_for('request_otp'))
        code = f"{random.randint(100000,999999)}"
        expiry = datetime.utcnow() + timedelta(minutes=5)
        otp = OTP(phone=phone, code=code, expires_at=expiry)
        db.session.add(otp); db.session.commit()
        send_sms(phone, f"Your OTP: {code}. Valid 5 minutes.")
        flash('OTP sent', 'success')
        return redirect(url_for('verify_otp', phone=phone))
    return render_template('request_otp.html')

@app.route('/verify-otp', methods=['GET','POST'])
def verify_otp():
    phone = request.args.get('phone') or request.form.get('phone')
    if request.method == 'POST':
        phone = request.form.get('phone','').strip()
        code = request.form.get('code','').strip()
        otp_row = OTP.query.filter_by(phone=phone, code=code, used=False).order_by(OTP.created_at.desc()).first()
        if not otp_row:
            flash('Invalid OTP', 'danger'); return redirect(url_for('request_otp'))
        if datetime.utcnow() > otp_row.expires_at:
            flash('OTP expired', 'danger'); return redirect(url_for('request_otp'))
        otp_row.used = True; db.session.commit()
        user = User.query.filter((User.phone==phone)|(User.email==phone)).first()
        if user:
            token = secrets.token_urlsafe(32); user.session_token = token; db.session.commit()
            flask_session['session_token'] = token
            login_user(user)
            flash('Logged in via OTP', 'success'); return redirect(url_for('dashboard'))
        else:
            flash('No account found. Please register.', 'warning'); return redirect(url_for('register'))
    return render_template('verify_otp.html', phone=phone)

# Products CRUD
@app.route('/products')
@login_required
def products():
    products = Product.query.order_by(Product.name).all()
    return render_template('products.html', products=products)

@app.route('/products/add', methods=['GET','POST'])
@login_required
def add_product():
    if request.method == 'POST':
        name = request.form.get('name').strip()
        price = Decimal(str(request.form.get('price') or '0'))
        purchase_price = request.form.get('purchase_price')
        purchase_price = Decimal(str(purchase_price)) if purchase_price else None
        qty = int(request.form.get('quantity_in_stock') or 0)
        category = request.form.get('category')
        p = Product(name=name, price=price, purchase_price=purchase_price, quantity_in_stock=qty, category=category)
        db.session.add(p); db.session.commit()
        flash('Product added', 'success'); return redirect(url_for('products'))
    return render_template('product_form.html', action='Add', product=None)

@app.route('/products/edit/<product_id>', methods=['GET','POST'])
@login_required
def edit_product(product_id):
    p = Product.query.get_or_404(product_id)
    if request.method == 'POST':
        p.name = request.form.get('name').strip()
        p.price = Decimal(str(request.form.get('price') or '0'))
        purchase_price = request.form.get('purchase_price'); p.purchase_price = Decimal(str(purchase_price)) if purchase_price else None
        old_qty = p.quantity_in_stock
        p.quantity_in_stock = int(request.form.get('quantity_in_stock') or 0)
        p.category = request.form.get('category')
        db.session.commit()
        if p.quantity_in_stock < LOW_STOCK_THRESHOLD:
            check_and_alert_low_stock(p)
        flash('Product updated', 'success'); return redirect(url_for('products'))
    return render_template('product_form.html', action='Edit', product=p)

@app.route('/products/delete/<product_id>', methods=['POST'])
@login_required
def delete_product(product_id):
    p = Product.query.get_or_404(product_id)
    db.session.delete(p); db.session.commit()
    flash('Product deleted', 'info'); return redirect(url_for('products'))

# Sales / Billing legacy sale flow
@app.route('/sales')
@login_required
@subscription_required
def sales():
    sales = Sale.query.order_by(Sale.sale_datetime.desc()).all()
    return render_template('sales.html', sales=sales)

@app.route('/sales/new', methods=['GET','POST'])
@login_required
@subscription_required
def new_sale():
    products = Product.query.order_by(Product.name).all()
    if request.method == 'POST':
        items=[]
        for key in request.form:
            if key.startswith('qty_'):
                pid = key.split('_',1)[1]; qty = int(request.form.get(key) or 0)
                if qty>0: items.append((pid,qty))
        if not items:
            flash('No products selected','warning'); return redirect(url_for('new_sale'))
        sale = Sale(total_price=Decimal('0.00'), total_cost=Decimal('0.00'), cashier_id=current_user.user_id)
        db.session.add(sale)
        total_price=Decimal('0.00'); total_cost=Decimal('0.00')
        for pid, qty in items:
            prod = Product.query.get(pid)
            if not prod or prod.quantity_in_stock < qty:
                db.session.rollback(); flash('Insufficient stock or product not found', 'danger'); return redirect(url_for('new_sale'))
            line_total = prod.price * qty
            line_cost = (prod.purchase_price or Decimal('0.00')) * qty
            si = SaleItem(sale_id=sale.sale_id, product_id=prod.product_id, product_name=prod.name, quantity_sold=qty, unit_price=prod.price, unit_cost=prod.purchase_price, line_total=line_total)
            db.session.add(si)
            prod.quantity_in_stock -= qty
            check_and_alert_low_stock(prod)
            total_price += Decimal(str(line_total))
            total_cost += Decimal(str(line_cost))
        sale.total_price = total_price; sale.total_cost = total_cost
        db.session.commit()
        flash('Sale created', 'success'); return redirect(url_for('sales'))
    return render_template('sale_form.html', products=products)

# Customers, invoices, payments
@app.route('/customers')
@login_required
def customers():
    customers = Customer.query.order_by(Customer.name).all()
    return render_template('customers.html', customers=customers)

@app.route('/customers/add', methods=['GET','POST'])
@login_required
def add_customer():
    if request.method == 'POST':
        name = request.form.get('name').strip(); phone = request.form.get('phone') or None; email = request.form.get('email') or None
        c = Customer(name=name, phone=phone, email=email)
        db.session.add(c); db.session.commit(); flash('Customer added', 'success'); return redirect(url_for('customers'))
    return render_template('customer_form.html')

@app.route('/customers/<customer_id>')
@login_required
def view_customer(customer_id):
    customer = Customer.query.get_or_404(customer_id)
    invoices = Invoice.query.filter_by(customer_id=customer.customer_id).order_by(Invoice.invoice_datetime.desc()).all()
    payments = Payment.query.filter_by(customer_id=customer.customer_id).order_by(Payment.payment_datetime.desc()).all()
    return render_template('customer_view.html', customer=customer, invoices=invoices, payments=payments)

@app.route('/invoices/new', methods=['GET','POST'])
@login_required
def new_invoice():
    customers = Customer.query.order_by(Customer.name).all()
    products = Product.query.order_by(Product.name).all()
    if request.method == 'POST':
        customer_id = request.form.get('customer_id') or None
        item_pids = request.form.getlist('item_pid[]'); item_qties = request.form.getlist('item_qty[]')
        items=[]
        for pid, qty in zip(item_pids, item_qties):
            if pid and int(qty)>0: items.append((pid, int(qty)))
        notes = request.form.get('notes')
        customer = Customer.query.get(customer_id) if customer_id else None
        try:
            inv = create_invoice_for_customer(customer, items, notes=notes, apply_advances=True)
            flash(f'Invoice {inv.invoice_id} created. Total ₹{inv.total_amount}', 'success'); return redirect(url_for('view_invoice', invoice_id=inv.invoice_id))
        except Exception as e:
            flash(str(e), 'danger'); return redirect(url_for('new_invoice'))
    return render_template('invoice_form.html', customers=customers, products=products)

@app.route('/invoices/<invoice_id>')
@login_required
def view_invoice(invoice_id):
    inv = Invoice.query.get_or_404(invoice_id)
    payments = Payment.query.filter_by(invoice_id=invoice_id).order_by(Payment.payment_datetime).all()
    return render_template('invoice_view.html', invoice=inv, payments=payments)

@app.route('/payments/record', methods=['GET','POST'])
@login_required
def record_payment_route():
    if request.method == 'POST':
        invoice_id = request.form.get('invoice_id') or None
        customer_id = request.form.get('customer_id') or None
        amount = float(request.form.get('amount') or 0.0)
        method = request.form.get('method') or 'cash'
        note = request.form.get('note')
        try:
            payment, inv = record_payment(invoice_id=invoice_id, customer_id=customer_id, amount=amount, method=method, note=note)
            flash(f'Payment {payment.payment_id} recorded for ₹{amount:.2f}', 'success')
            if inv: return redirect(url_for('view_invoice', invoice_id=inv.invoice_id))
            else: return redirect(url_for('customers'))
        except Exception as e:
            flash(str(e), 'danger'); return redirect(url_for('record_payment_route'))
    invoices = Invoice.query.order_by(Invoice.invoice_datetime.desc()).all()
    customers = Customer.query.order_by(Customer.name).all()
    return render_template('record_payment.html', invoices=invoices, customers=customers)

# Search
@app.route('/customers/search')
@login_required
def search_customers():
    q = request.args.get('q','').strip()
    if not q:
        flash('Enter search query', 'warning'); return redirect(url_for('customers'))
    customers = Customer.query.filter(db.or_(Customer.name.ilike(f'%{q}%'), Customer.phone.ilike(f'%{q}%'), Customer.email.ilike(f'%{q}%'))).all()
    invoices = Invoice.query.join(Customer, isouter=True).filter(db.or_(Invoice.invoice_id.ilike(f'%{q}%'), Customer.name.ilike(f'%{q}%'), Customer.phone.ilike(f'%{q}%'))).all()
    payments = Payment.query.join(Customer, isouter=True).filter(db.or_(Payment.payment_id.ilike(f'%{q}%'), Customer.name.ilike(f'%{q}%'), Customer.phone.ilike(f'%{q}%'))).all()
    return render_template('search_results.html', q=q, customers=customers, invoices=invoices, payments=payments)

# Export
@app.route('/export/products')
@login_required
def export_products():
    products = Product.query.all()
    df = pd.DataFrame([{'product_id': p.product_id, 'name': p.name, 'price': float(p.price), 'quantity_in_stock': p.quantity_in_stock, 'category': p.category} for p in products])
    buf = BytesIO(); df.to_csv(buf, index=False); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='products.csv', mimetype='text/csv')

@app.route('/export/sales')
@login_required
def export_sales():
    rows=[]
    for s in Sale.query.all():
        for it in s.items:
            rows.append({'sale_id': s.sale_id, 'sale_datetime': s.sale_datetime.isoformat(), 'product_id': it.product_id, 'product_name': it.product_name, 'quantity': it.quantity_sold, 'line_total': float(it.line_total)})
    df = pd.DataFrame(rows); buf=BytesIO(); df.to_csv(buf, index=False); buf.seek(0)
    return send_file(buf, as_attachment=True, download_name='sales.csv', mimetype='text/csv')

# ----- Stripe: checkout + webhook -----
@app.route('/create-checkout-session/<plan>', methods=['POST','GET'])
@login_required
def create_checkout_session(plan):
    if stripe is None or not STRIPE_SECRET_KEY:
        flash('Stripe not configured', 'danger'); return redirect(url_for('subscription'))
    if plan not in STRIPE_PRICE_IDS or not STRIPE_PRICE_IDS.get(plan):
        flash('Invalid plan or price not configured', 'danger'); return redirect(url_for('subscription'))
    price_id = STRIPE_PRICE_IDS[plan]
    domain_url = request.url_root[:-1]
    try:
        session = stripe.checkout.Session.create(
            success_url=domain_url + url_for('checkout_success') + '?session_id={CHECKOUT_SESSION_ID}',
            cancel_url=domain_url + url_for('subscription'),
            mode='subscription',
            line_items=[{'price': price_id, 'quantity': 1}],
            customer_email=current_user.email,
            client_reference_id=current_user.user_id
        )
        return redirect(session.url, code=303)
    except Exception as e:
        app.logger.exception("Stripe session creation failed: %s", e)
        flash('Failed to create checkout session', 'danger'); return redirect(url_for('subscription'))

@app.route('/checkout-success')
@login_required
def checkout_success():
    flash('Checkout complete — subscription will be activated after payment confirmation.', 'success'); return redirect(url_for('subscription'))

@app.route('/webhook', methods=['POST'])
def stripe_webhook():
    if stripe is None:
        return '', 400
    payload = request.data; sig_header = request.headers.get('Stripe-Signature')
    try:
        event = stripe.Webhook.construct_event(payload, sig_header, STRIPE_WEBHOOK_SECRET) if STRIPE_WEBHOOK_SECRET else json.loads(payload)
    except Exception as e:
        app.logger.exception("Webhook signature verification failed: %s", e); return '', 400
    ev_type = event['type'] if isinstance(event, dict) else event.type
    data = event['data']['object'] if isinstance(event, dict) else event.data.object
    if ev_type == 'checkout.session.completed':
        handle_checkout_session(data)
    elif ev_type == 'invoice.payment_succeeded':
        handle_invoice_payment_succeeded(data)
    elif ev_type == 'invoice.payment_failed':
        handle_invoice_payment_failed(data)
    elif ev_type == 'customer.subscription.deleted':
        handle_subscription_cancelled(data)
    return '', 200

def handle_checkout_session(session):
    try:
        stripe_sub_id = session.get('subscription')
        client_ref = session.get('client_reference_id'); email = session.get('customer_email')
        if not stripe_sub_id:
            app.logger.info("No stripe sub id in session"); return
        stripe_sub = stripe.Subscription.retrieve(stripe_sub_id)
        current_period_end = stripe_sub.get('current_period_end')
        price_id = stripe_sub['items']['data'][0]['price']['id'] if stripe_sub.get('items') else None
        user = None
        if client_ref: user = User.query.get(client_ref)
        if not user and email: user = User.query.filter_by(email=email).first()
        if not user: app.logger.error("User not found for session"); return
        plan_name = None
        for k,v in STRIPE_PRICE_IDS.items():
            if v == price_id: plan_name = k; break
        end_dt = datetime.utcfromtimestamp(current_period_end) if current_period_end else (datetime.utcnow() + timedelta(days=30))
        existing = user.subscription
        if existing:
            existing.plan = plan_name or existing.plan; existing.start_date = datetime.utcnow(); existing.end_date = end_dt; existing.status = SubscriptionStatus.ACTIVE; existing.stripe_subscription_id = stripe_sub_id
        else:
            sub = Subscription(user_id=user.user_id, plan=plan_name or 'paid', start_date=datetime.utcnow(), end_date=end_dt, status=SubscriptionStatus.ACTIVE, stripe_subscription_id=stripe_sub_id); db.session.add(sub)
        db.session.commit()
        app.logger.info("Activated subscription for %s until %s", user.email, end_dt)
    except Exception as e:
        app.logger.exception("handle_checkout_session error: %s", e)

def handle_invoice_payment_succeeded(invoice):
    try:
        stripe_sub_id = invoice.get('subscription')
        stripe_sub = stripe.Subscription.retrieve(stripe_sub_id)
        current_period_end = stripe_sub.get('current_period_end')
        sub = Subscription.query.filter_by(stripe_subscription_id=stripe_sub_id).first()
        if sub:
            sub.end_date = datetime.utcfromtimestamp(current_period_end); sub.status = SubscriptionStatus.ACTIVE; db.session.commit()
            app.logger.info("Updated subscription %s end_date", sub.subscription_id)
    except Exception as e:
        app.logger.exception("invoice.payment_succeeded handler error: %s", e)

def handle_invoice_payment_failed(invoice):
    try:
        sub_id = invoice.get('subscription')
        sub = Subscription.query.filter_by(stripe_subscription_id=sub_id).first()
        if sub:
            user = sub.user
            msg = f"Payment failed for your subscription (user {user.email}). Please update payment method."
            if user.phone: send_sms(user.phone, msg)
    except Exception as e:
        app.logger.exception("invoice.payment_failed handler error: %s", e)

def handle_subscription_cancelled(sub):
    try:
        sid = sub.get('id')
        subs_row = Subscription.query.filter_by(stripe_subscription_id=sid).first()
        if subs_row:
            subs_row.status = SubscriptionStatus.CANCELLED; db.session.commit()
    except Exception as e:
        app.logger.exception("subscription cancelled handler error: %s", e)

# Razorpay endpoints
@app.route('/razorpay/create_order', methods=['POST'])
@login_required
def razorpay_create_order():
    if not rzp_client:
        return {"error":"Razorpay not configured"}, 400
    amount = request.form.get('amount') or (request.json.get('amount') if request.is_json else None)
    if amount is None:
        return {"error":"amount missing"}, 400
    try:
        amount_paise = int(float(amount) * 100)
    except Exception:
        return {"error":"invalid amount"}, 400
    receipt = gen_id("RZ")
    order = rzp_client.order.create(dict(amount=amount_paise, currency='INR', receipt=receipt, payment_capture=1))
    return {"order_id": order['id'], "amount": amount_paise, "currency":"INR", "receipt": receipt}

@app.route('/razorpay/webhook', methods=['POST'])
def razorpay_webhook():
    if not rzp_client:
        return '', 400
    payload = request.data
    signature = request.headers.get('X-Razorpay-Signature')
    try:
        razorpay.utility.verify_webhook_signature(payload, signature, RAZORPAY_WEBHOOK_SECRET)
    except Exception:
        app.logger.exception("Razorpay webhook verification failed")
        return '', 400
    ev = request.json
    if ev.get('event') == 'payment.captured':
        payment = ev['payload']['payment']['entity']
        app.logger.info("Razorpay payment captured: %s", payment.get('id'))
        # TODO: map order -> invoice/customer and create Payment DB row
    return '', 200

# Paytm endpoints
@app.route('/paytm/initiate', methods=['POST'])
@login_required
def paytm_initiate():
    if PaytmChecksum is None or not PAYTM_MID or not PAYTM_MERCHANT_KEY:
        flash('Paytm not configured', 'danger'); return redirect(url_for('dashboard'))
    amount = request.form.get('amount')
    if not amount:
        flash('Amount required', 'danger'); return redirect(url_for('dashboard'))
    order_id = gen_id("PAYTM")
    paytm_params = {
        "MID": PAYTM_MID,
        "ORDER_ID": order_id,
        "CUST_ID": current_user.user_id,
        "TXN_AMOUNT": str(amount),
        "CHANNEL_ID": "WEB",
        "WEBSITE": os.environ.get('PAYTM_WEBSITE','WEBSTAGING'),
        "CALLBACK_URL": url_for('paytm_callback', _external=True)
    }
    checksum = PaytmChecksum.generateSignature(paytm_params, PAYTM_MERCHANT_KEY)
    paytm_params['CHECKSUMHASH'] = checksum
    return render_template('paytm_redirect.html', paytm_params=paytm_params, paytm_url=PAYTM_TXN_URL)

@app.route('/paytm/callback', methods=['POST'])
def paytm_callback():
    if PaytmChecksum is None or not PAYTM_MERCHANT_KEY:
        return "Paytm not configured", 400
    data = dict(request.form)
    checksum = data.pop('CHECKSUMHASH', None)
    valid = PaytmChecksum.verifySignature(data, PAYTM_MERCHANT_KEY, checksum)
    if not valid:
        app.logger.warning("Paytm checksum mismatch")
        return "Checksum mismatch", 400
    status = data.get('STATUS')
    if status == 'TXN_SUCCESS':
        app.logger.info("Paytm txn success: %s", data.get('ORDERID'))
        # TODO: record payment mapped to order
    return redirect(url_for('dashboard'))

# Admin subscriptions + extend (with audit)
@app.route('/admin/subscriptions')
@login_required
def admin_subscriptions():
    if current_user.role != RoleEnum.ADMIN:
        flash('Admin only', 'danger'); return redirect(url_for('dashboard'))
    total_active = Subscription.query.filter(Subscription.status=='active', Subscription.end_date>=datetime.utcnow()).count()
    total_all = Subscription.query.count()
    subs = Subscription.query.order_by(Subscription.end_date.desc()).all()
    audits = SubscriptionAudit.query.order_by(SubscriptionAudit.timestamp.desc()).limit(200).all()
    return render_template('admin_subscriptions.html', total_active=total_active, total_all=total_all, subs=subs, audits=audits)

@app.route('/admin/extend_subscription/<user_id>', methods=['POST'])
@login_required
def admin_extend_subscription(user_id):
    if current_user.role != RoleEnum.ADMIN:
        flash('Only admin can extend subscriptions', 'danger'); return redirect(url_for('dashboard'))
    days = int(request.form.get('days') or 30)
    note = request.form.get('note') or None
    user = User.query.get_or_404(user_id)
    sub = user.subscription
    if not sub:
        sub = Subscription(user_id=user.user_id, plan='manual', start_date=datetime.utcnow(), end_date=datetime.utcnow()+timedelta(days=days), status=SubscriptionStatus.ACTIVE)
        db.session.add(sub)
    else:
        sub.end_date = sub.end_date + timedelta(days=days)
        sub.status = SubscriptionStatus.ACTIVE
    db.session.commit()
    # audit log
    audit = SubscriptionAudit(admin_user_id=current_user.user_id, target_user_id=user.user_id, days=days, note=note)
    db.session.add(audit); db.session.commit()
    # notify user
    if user.phone:
        send_sms(user.phone, f"Your subscription extended by {days} days. New expiry: {sub.end_date}")
    flash(f'Subscription extended by {days} days', 'success')
    return redirect(url_for('admin_subscriptions'))

# Create default fixed admin on start (enforce single admin)
# if __name__ == '__main__':
#     ensure_files()
#     with app.app_context():
#         # Demote any other admins (ensure only fixed admin remains)
#         other_admins = User.query.filter(User.role == RoleEnum.ADMIN, User.email != PLATFORM_ADMIN_EMAIL).all()
#         for oa in other_admins:
#             oa.role = RoleEnum.CASHIER
#             oa.session_token = None
#         db.session.commit()

#         admin_user = User.query.filter_by(email=PLATFORM_ADMIN_EMAIL).first()
#         if admin_user:
#             admin_user.role = RoleEnum.ADMIN
#             if PLATFORM_ADMIN_PASSWORD and PLATFORM_ADMIN_PASSWORD != 'adminpass':
#                 admin_user.set_password(PLATFORM_ADMIN_PASSWORD)
#             db.session.commit()
#             print(f"Ensured admin exists: {PLATFORM_ADMIN_EMAIL}")
#         else:
#             u = User(name='Admin', email=PLATFORM_ADMIN_EMAIL, phone=None, role=RoleEnum.ADMIN)
#             u.set_password(PLATFORM_ADMIN_PASSWORD)
#             db.session.add(u)
#             sub = Subscription(user_id=u.user_id, plan='admin', start_date=datetime.utcnow(), end_date=datetime.utcnow()+timedelta(days=3650), status=SubscriptionStatus.ACTIVE)
#             db.session.add(sub)
#             db.session.commit()
#             print(f"Created admin account {PLATFORM_ADMIN_EMAIL}")

#     print("Starting app at http://0.0.0.0:5000")
#     app.run(debug=True, host='0.0.0.0', port=5000)



# Create default fixed admin on start (enforce single admin)
if __name__ == '__main__':
    ensure_files()
    with app.app_context():
        # Demote any other admins (ensure only fixed admin remains)
        other_admins = User.query.filter(User.role == RoleEnum.ADMIN, User.email != PLATFORM_ADMIN_EMAIL).all()
        for oa in other_admins:
            oa.role = RoleEnum.CASHIER
            oa.session_token = None
        db.session.commit()

        admin_user = User.query.filter_by(email=PLATFORM_ADMIN_EMAIL).first()
        if admin_user:
            admin_user.role = RoleEnum.ADMIN
            # update password only if provided (non-default)
            if PLATFORM_ADMIN_PASSWORD and PLATFORM_ADMIN_PASSWORD != 'adminpass':
                admin_user.set_password(PLATFORM_ADMIN_PASSWORD)
            db.session.commit()
            print(f"Ensured admin exists: {PLATFORM_ADMIN_EMAIL}")
        else:
            # create the fixed admin user and ensure we can use its user_id immediately
            u = User(name='Admin', email=PLATFORM_ADMIN_EMAIL, phone=None, role=RoleEnum.ADMIN)
            u.set_password(PLATFORM_ADMIN_PASSWORD)
            db.session.add(u)
            # IMPORTANT: flush so SQLAlchemy assigns defaults / primary key to u.user_id
            db.session.flush()

            # now u.user_id is available — create long-lived subscription
            sub = Subscription(user_id=u.user_id,
                               plan='admin',
                               start_date=datetime.utcnow(),
                               end_date=datetime.utcnow()+timedelta(days=3650),
                               status=SubscriptionStatus.ACTIVE)
            db.session.add(sub)
            db.session.commit()
            print(f"Created admin account {PLATFORM_ADMIN_EMAIL}")

    print("Starting app at http://0.0.0.0:5000")
    app.run(debug=True, host='0.0.0.0', port=5000)
