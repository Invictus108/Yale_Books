from flask import Flask, abort, redirect, request, session, send_from_directory
import requests
import xmltodict
import os
import re
from urllib.parse import urlencode
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import generate_password_hash, check_password_hash
from extensions import db
from dotenv import load_dotenv
from embeddings import get_model
import uuid
import boto3
import mimetypes
from sqlalchemy import func, desc, case, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
import numpy as np



load_dotenv()



# The frontend build is served by this same Flask app, so the browser talks to one
# origin and there is no cross-site cookie or CORS problem to solve. Redirects below
# are relative ("/") on purpose - nothing here can silently point at a dev host.
_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_BACKEND_DIR)

def _frontend_dist_candidates():
    """Where the built frontend might live, most explicit first.

    The layout differs by how the image is built: a repo-root Docker build puts
    the backend in /app/backend and the build in /app/frontend/dist, while a
    build with base directory 'backend' drops app.py at /app/app.py and has no
    frontend at all. Checking a few places beats failing on one guess.
    """
    explicit = (os.getenv("FRONTEND_DIST") or "").strip()
    if explicit:
        return [explicit]
    return [
        os.path.join(_REPO_ROOT, "frontend", "dist"),   # repo checkout / root Docker build
        os.path.join(_BACKEND_DIR, "frontend", "dist"), # frontend copied beside the backend
        os.path.join(_BACKEND_DIR, "static"),           # build copied into backend/static
        os.path.join(os.getcwd(), "frontend", "dist"),
    ]

FRONTEND_DIST_CANDIDATES = _frontend_dist_candidates()
FRONTEND_DIST = next(
    (d for d in FRONTEND_DIST_CANDIDATES if os.path.isfile(os.path.join(d, "index.html"))),
    FRONTEND_DIST_CANDIDATES[0],
)

# Public origin of this service. Used for the CAS service URL and to decide whether
# the session cookie can be marked Secure.
def _public_origin():
    # ORIGIN wins; otherwise take whatever the platform injects. Coolify sets
    # COOLIFY_URL / COOLIFY_FQDN (FQDN may arrive without a scheme).
    for key in ("ORIGIN", "COOLIFY_URL", "COOLIFY_FQDN", "RENDER_EXTERNAL_URL"):
        value = (os.getenv(key) or "").strip()
        if value:
            if not value.startswith(("http://", "https://")):
                value = "https://" + value
            return value.rstrip("/")
    return "http://localhost:5000"

PUBLIC_ORIGIN = _public_origin()

# Only needed if a frontend is still hosted somewhere else (e.g. during a migration
# off Firebase). Same-origin deployments can leave this unset. Comma-separated.
_extra_origins = os.getenv("FRONTEND_URL", "")
ALLOWED_ORIGINS = [u.strip().rstrip("/") for u in _extra_origins.split(",") if u.strip()]

# demo login mode - when true CAS is bypassed and users log in with just a NetID.
# keep this false in production so the normal CAS flow is used.
DEMO_LOGIN = os.getenv("DEMO_LOGIN", "false").strip().lower() in ("1", "true", "yes", "on")

# init all api keys and connect database
def create_app():
    app = Flask(__name__, static_folder=None)
    # Behind Coolify's reverse proxy TLS is terminated upstream, so honour
    # X-Forwarded-* instead of trusting the container's own http scheme.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    app.secret_key = os.getenv("SESSION_SECRET") # for signing cookies
    if not app.secret_key:
        raise RuntimeError("SESSION_SECRET must be set")
    # First-party cookie now that the app and API share an origin: Lax is enough,
    # and it is not subject to third-party cookie blocking the way SameSite=None is.
    app.config.update(
        SESSION_COOKIE_SECURE=PUBLIC_ORIGIN.startswith("https://"),
        SESSION_COOKIE_SAMESITE="Lax",
    )

    # Same-origin requests need no CORS at all; this only covers a separately
    # hosted frontend, and is a no-op when FRONTEND_URL is unset.
    if ALLOWED_ORIGINS:
        CORS(app,
            supports_credentials=True,
            origins=ALLOWED_ORIGINS,
            methods=["GET", "POST"]
        )

    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise RuntimeError("DATABASE_URL must be set to a PostgreSQL connection URL")
    # Only psycopg2 is installed (requirements.txt). Normalise every Postgres URL
    # flavour - postgres://, postgresql://, postgresql+psycopg:// (psycopg 3, which
    # Coolify/Neon-style URLs often use) - to the psycopg2 driver, or the worker
    # dies on boot with "No module named 'psycopg'".
    # The driver must be named explicitly: SQLAlchemy 2.1 made psycopg 3 the
    # default for a bare postgresql:// URL, so leaving it implicit breaks as soon
    # as pip resolves a newer SQLAlchemy in the image.
    database_url = database_url.strip().strip('"').strip("'")
    scheme, sep, rest = database_url.partition("://")
    if sep and scheme.split("+")[0] in ("postgres", "postgresql"):
        database_url = "postgresql+psycopg2://" + rest
    app.config["SQLALCHEMY_DATABASE_URI"] = database_url
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    # Pooled connections go stale: the database, or anything between us and it,
    # can drop an idle connection, and the next request then fails with
    # "SSL connection has been closed unexpectedly" on its very first query.
    # pool_pre_ping cheaply validates a connection before handing it out and
    # transparently replaces a dead one; pool_recycle retires connections before
    # the usual idle timeouts; TCP keepalives stop the network dropping them.
    engine_options = {
        "pool_pre_ping": True,
        "pool_recycle": 280,
    }
    if database_url.startswith("postgresql"):
        engine_options.update({
            "pool_size": 5,
            "max_overflow": 5,
            "pool_timeout": 30,
            "connect_args": {
                "connect_timeout": 10,
                "keepalives": 1,
                "keepalives_idle": 30,
                "keepalives_interval": 10,
                "keepalives_count": 5,
            },
        })
    app.config["SQLALCHEMY_ENGINE_OPTIONS"] = engine_options

    db.init_app(app)
    

    import database_schemas

    with app.app_context():
        if db.engine.dialect.name == "postgresql":
            db.session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            db.session.commit()
        db.create_all()
        # create_all() never alters an existing table, so add the password
        # column to databases created before password login existed.
        if db.engine.dialect.name == "postgresql":
            db.session.execute(text(
                "ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255)"
            ))
            db.session.commit()
    
    return app

app = create_app()

# import models
from database_schemas import (
    User,
    Books,
    Author,
    Genre,
    Review,
    Follow,
    Wishlist,
    AlreadyRead,
    authors_to_books,
    genre_to_books
)

# validation urls
CAS_LOGIN_URL = "https://secure-tst.its.yale.edu/cas/login" # remove -tst fot production
CAS_VALIDATE_URL = "https://secure-tst.its.yale.edu/cas/p3/serviceValidate"

# callback URL 
SERVICE_URL = PUBLIC_ORIGIN + "/login_callback"

# helpers
def parse_cas_response(xml_text: str):
    return xmltodict.parse(xml_text, dict_constructor=dict)

# make sure they are actaully logged in
def validate_ticket(ticket: str) -> str:
    # make sure user actaully logged in
    params = {
        "ticket": ticket,
        "service": SERVICE_URL,
    }

    resp = requests.get(CAS_VALIDATE_URL, params=params, timeout=10)
    data = parse_cas_response(resp.text)

    sr = data.get("cas:serviceResponse", {})

    # authentication failed
    if "authenticationFailure" in sr:
        reason = sr["authenticationFailure"].get("@code", "UNKNOWN")
        raise Exception(f"CAS Authentication failed: {reason}")

    # authentication success
    success = sr.get("cas:authenticationSuccess")
    if not success:
        raise Exception("CAS returned no authenticationSuccess node")

    # return netID
    netid = success["cas:user"]

    return netid

# make sure user is in database
def add_new_user(netid: str):
    user = User.query.filter_by(netid=netid).first()

    if user:
        return  # Already in database
    
    # if not found create new user
    new_user = User(
        netid=netid,
        reputation=0, 
        embedding=np.zeros(384)
    )
    
    db.session.add(new_user)
    db.session.commit()


EMBEDDING_DIM = 384


def json_body():
    """Parse a JSON object body, 400 instead of 500 on anything malformed."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        abort(400, description="Expected a JSON object request body")
    return data


def body_int(data, key, minimum=None, maximum=None):
    raw = data.get(key)
    if raw is None or raw == "":
        abort(400, description=f"Missing required field: {key}")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        abort(400, description=f"Field {key} must be an integer, got {raw!r}")
    if minimum is not None and value < minimum:
        abort(400, description=f"Field {key} must be at least {minimum}")
    if maximum is not None and value > maximum:
        abort(400, description=f"Field {key} must be at most {maximum}")
    return value


def body_str(data, key, required=True, max_length=None):
    raw = data.get(key)
    if raw is None:
        raw = ""
    if not isinstance(raw, str):
        abort(400, description=f"Field {key} must be a string")
    raw = raw.strip()
    if required and not raw:
        abort(400, description=f"Field {key} must not be empty")
    if max_length is not None and len(raw) > max_length:
        abort(400, description=f"Field {key} must be at most {max_length} characters")
    return raw


def normalize_vector(vector):
    """L2-normalise. A zero or non-finite norm yields NaNs, which then poison
    every pgvector distance query, so fall back to a zero vector instead."""
    array = np.asarray(vector, dtype=float)
    norm = float(np.linalg.norm(array))
    if not np.isfinite(norm) or norm == 0.0:
        return np.zeros(EMBEDDING_DIM)
    result = array / norm
    if not np.all(np.isfinite(result)):
        return np.zeros(EMBEDDING_DIM)
    return result


def encode_text(text):
    """Embed text, or None when there is nothing meaningful to embed."""
    if not text or not text.strip():
        return None
    return np.asarray(get_model().encode(text.strip()), dtype=float)


def refresh_book_stats(book):
    """Recompute a book's rating aggregates from the reviews table.

    Manual += / -= drifts out of sync and divides by zero when the last review
    is removed. Deriving the numbers is always correct.
    """
    num_ratings, avg_rating = (
        db.session.query(func.count(Review.id), func.avg(Review.rating))
        .filter(Review.book_id == book.id)
        .one()
    )
    num_reviews = (
        db.session.query(func.count(Review.id))
        .filter(Review.book_id == book.id)
        .filter(Review.review.isnot(None))
        .filter(func.length(func.trim(Review.review)) > 0)
        .scalar()
    )
    book.num_ratings = int(num_ratings or 0)
    book.num_reviews = int(num_reviews or 0)
    book.average_rating = float(avg_rating) if avg_rating is not None else 0.0


def rebuild_user_embedding(user):
    """Blend the user's bio with their recent highly-rated books."""
    past_good = (
        db.session.query(Books.embedding)
        .join(Review, Review.book_id == Books.id)
        .filter(Review.user_id == user.id)
        .filter(Review.rating >= 4)
        .order_by(Review.updated_at.desc())
        .limit(5)
        .all()
    )
    past_vectors = [row.embedding for row in past_good if row.embedding is not None]

    book_vec = np.mean(np.array(past_vectors, dtype=float), axis=0) if past_vectors else None
    bio_vec = encode_text(user.bio)

    n = len(past_vectors)
    w_books = min(0.1 * n, 0.7)
    w_bio = 1 - w_books

    if bio_vec is None and book_vec is None:
        final_vec = np.zeros(EMBEDDING_DIM)
    elif bio_vec is None:
        final_vec = book_vec
    elif book_vec is None:
        final_vec = bio_vec
    else:
        final_vec = w_books * book_vec + w_bio * bio_vec

    user.embedding = normalize_vector(final_vec).tolist()


def get_or_create(model, **filters):
    """Fetch a row, or insert it, tolerating a concurrent insert of the same row.

    A plain SELECT-then-INSERT races: with more than one worker thread, two
    requests can both see nothing and both insert, and the loser gets a
    UniqueViolation. The savepoint lets the failed INSERT roll back on its own
    without discarding the surrounding transaction.
    """
    instance = model.query.filter_by(**filters).first()
    if instance is not None:
        return instance
    try:
        with db.session.begin_nested():
            instance = model(**filters)
            db.session.add(instance)
    except IntegrityError:
        instance = model.query.filter_by(**filters).one()
    return instance


def or_404(instance, what="Record"):
    if instance is None:
        abort(404, description=f"{what} not found")
    return instance


def user_or_404(netid):
    # A missing parameter is a bad request; a real netid that has no row is a 404.
    if not netid:
        abort(400, description="Missing required parameter: netid")
    user = User.query.filter_by(netid=netid).first()
    if user is None:
        abort(404, description=f"Unknown user: {netid!r}")
    return user


def user_id_or_404(netid):
    return user_or_404(netid).id


def acting_user(netid):
    """The user a write request acts as - which must be the logged-in user.

    The frontend sends its own netid in the body; without this check anyone
    could post reviews, follow, or edit a bio as any other user.
    """
    current = session.get("netid")
    if not current:
        abort(401, description="Not logged in")
    if netid and netid != current:
        abort(403, description="You can only act as yourself")
    return user_or_404(current)


def int_arg(name, required=True, default=None):
    """Parse an int query arg without turning a bad value into a 500."""
    raw = request.args.get(name)
    if raw is None or raw == "":
        if required:
            abort(400, description=f"Missing required parameter: {name}")
        return default
    try:
        return int(raw)
    except (TypeError, ValueError):
        abort(400, description=f"Parameter {name} must be an integer, got {raw!r}")


def cosine_distance(column, vector):
    return column.op("<=>")(vector)

# identity route to check if user is logged in
@app.route("/healthz")
def health():
    try:
        db.session.execute(text("SELECT 1"))
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("health check: database unreachable")
        return {"status": "error", "database": "unreachable"}, 503
    return {"status": "ok"}


@app.errorhandler(SQLAlchemyError)
def handle_db_error(err):
    """A dropped connection should not surface as an HTML 500 to an axios call."""
    db.session.rollback()
    app.logger.exception("database error")
    return {"error": "Database temporarily unavailable, please retry"}, 503


@app.route("/api/me")
def me():
    if "netid" in session:
        return {"netid": session["netid"]}
    return {"netid": None}

@app.route("/api/whoami")
def whoami():
    user_netid = request.args.get("user")
    user_id = user_id_or_404(user_netid)
    return {"id": user_id}

# lets the frontend know which login screen to show
@app.route("/api/auth_mode")
def auth_mode():
    return {"demo": DEMO_LOGIN}

# backup login for when CAS is down - NetID only, no password, demo use only
@app.route("/demo_login", methods=["GET", "POST"])
def demo_login():
    if not DEMO_LOGIN:
        return {"error": "Demo login is disabled"}, 404

    if request.method == "POST":
        data = request.get_json(silent=True) or request.form
        netid = data.get("netid") or ""
    else:
        netid = request.args.get("netid") or ""

    netid = netid.strip().lower()

    if not netid:
        return {"error": "NetID is required"}, 400
    if not re.fullmatch(r"[a-z0-9]{2,20}", netid):
        return {"error": "That does not look like a NetID (letters and numbers only)"}, 400

    # a password-protected account must not be enterable without its password
    existing = User.query.filter_by(netid=netid).first()
    if existing is not None and existing.password_hash:
        return {"error": "This account has a password. Sign in with it instead."}, 403

    add_new_user(netid)

    # Store NetID in session, exactly like the CAS callback does
    session.clear()
    session["netid"] = netid

    if request.method == "GET":
        return redirect("/")
    return {"netid": netid}


USERNAME_RE = re.compile(r"[a-z0-9_.-]{2,32}")
MIN_PASSWORD_LENGTH = 8


def _credentials():
    data = json_body()
    username = data.get("username")
    password = data.get("password")
    if not isinstance(username, str) or not isinstance(password, str):
        abort(400, description="Username and password are required")
    return username.strip().lower(), password


# username + password accounts, the alternative to Yale CAS
@app.route("/api/register", methods=["POST"])
def register():
    username, password = _credentials()
    if not USERNAME_RE.fullmatch(username):
        return {"error": "Username must be 2-32 characters: letters, numbers, . _ -"}, 400
    if len(password) < MIN_PASSWORD_LENGTH:
        return {"error": f"Password must be at least {MIN_PASSWORD_LENGTH} characters"}, 400
    if len(password) > 256:
        return {"error": "Password is too long"}, 400

    user = User.query.filter_by(netid=username).first()
    if user is not None and user.password_hash:
        return {"error": "That username is taken"}, 409

    if user is None:
        user = User(netid=username, reputation=0, embedding=np.zeros(EMBEDDING_DIM))
        db.session.add(user)
    # else: an existing passwordless (CAS/demo) account is claimed by setting one
    user.password_hash = generate_password_hash(password)
    try:
        db.session.commit()
    except IntegrityError:  # someone registered the same name concurrently
        db.session.rollback()
        return {"error": "That username is taken"}, 409

    session.clear()
    session["netid"] = username
    return {"netid": username}


@app.route("/api/password_login", methods=["POST"])
def password_login():
    username, password = _credentials()
    user = User.query.filter_by(netid=username).first()
    # same message either way so usernames cannot be probed
    if user is None or not user.password_hash or not check_password_hash(user.password_hash, password):
        return {"error": "Incorrect username or password"}, 401

    session.clear()
    session["netid"] = username
    return {"netid": username}

# redirect to login
@app.route("/login")
def login():
    params = {
        "service": SERVICE_URL
    }
    cas_url = f"{CAS_LOGIN_URL}?{urlencode(params)}"
    return redirect(cas_url)

# callback
@app.route("/login_callback")
def login_callback():
    # get ticket
    ticket = request.args.get("ticket")
    if not ticket:
        return redirect("/?login_error=missing_ticket")

    # Validate with CAS server → get NetID. CAS being down or rejecting the
    # service URL must land the user back on the login page with a message,
    # not on an unhandled 500.
    try:
        netid = validate_ticket(ticket)
    except Exception:
        app.logger.exception("CAS ticket validation failed")
        return redirect("/?login_error=cas_unavailable")

    add_new_user(netid)

    # Store NetID in session
    session.clear()
    session["netid"] = netid

    return redirect("/")

# Serve the built React app. The explicit rules above (/api/*, /login, /logout,
# /login_callback, /demo_login, /healthz) still win because Werkzeug ranks static
# rules above the <path:> converter, so this only catches frontend routes.
@app.route("/")
@app.route("/<path:path>")
def serve_frontend(path=""):
    index = os.path.join(FRONTEND_DIST, "index.html")
    if not os.path.isfile(index):
        return {
            "error": "Frontend build not found",
            "checked": FRONTEND_DIST_CANDIDATES,
            "app_file": os.path.abspath(__file__),
            "cwd": os.getcwd(),
            "hint": (
                "The image has no built frontend. Build from the REPO ROOT (not "
                "backend/) so the Dockerfile's node stage can run, or set "
                "FRONTEND_DIST to where index.html actually is."
            ),
        }, 503

    # a real file (assets, vite.svg, ...) -> serve it; anything else -> SPA entry point
    if path and os.path.isfile(os.path.join(FRONTEND_DIST, path)):
        return send_from_directory(FRONTEND_DIST, path)
    return send_from_directory(FRONTEND_DIST, "index.html")

# logout
@app.route("/logout")
def logout():
    session.clear()
    return redirect("/")

@app.route("/api/get_person")
def get_person():
    key = int_arg("key")

    user = or_404(User.query.filter_by(id=key).first(), "User")

    return {
        "user": user.to_dict()
    }

@app.route("/api/get_user_reviews")
def get_user_ratings():
    user_id = int_arg("key")

    reviews = Review.query.filter_by(user_id=user_id).order_by(Review.updated_at.desc()).all()

    return {
        "reviews": [r.to_dict() for r in reviews]
    }

# upload to filebase
def upload_to_filebase(fileobj, bucket_name="yalebookcovers"):
    """
    Uploads a file-like object received from Flask (request.files["cover_image"])
    to a Filebase bucket using a UUID filename.

    Returns:
        (object_name, content_type)
    """

    FILEBASE_ENDPOINT = "https://s3.filebase.com"

    # Preserve extension for correct MIME type
    original_filename = fileobj.filename
    ext = os.path.splitext(original_filename)[1]

    # UUID-based object key
    object_name = f"{uuid.uuid4()}{ext}"

    # Guess MIME type
    content_type = mimetypes.guess_type(original_filename)[0] or "application/octet-stream"

    # Create S3 client
    s3 = boto3.client(
        "s3",
        endpoint_url=FILEBASE_ENDPOINT,
        aws_access_key_id=os.getenv("FILEBASE_ACCESS_KEY"),
        aws_secret_access_key=os.getenv("FILEBASE_SECRET_KEY"),
    )

    # Upload from in-memory fileobj
    s3.upload_fileobj(
        Fileobj=fileobj,
        Bucket=bucket_name,
        Key=object_name,
        ExtraArgs={"ContentType": content_type},
    )

    return object_name


@app.route("/api/add_book" , methods=["POST"])
def add_book():
    # get data
    title = request.form.get("title")
    date_published = request.form.get("date_published")
    blurb = request.form.get("blurb")
    length = request.form.get("length")
    link = request.form.get("link")
    authors_raw = request.form.get("authors")
    genres_raw = request.form.get("genres")

    # Basic validation (all required)
    if not all([title, date_published, blurb, length, link, authors_raw, genres_raw]):
        return {"error": "Missing required fields"}, 400
    try:
        length = int(length)
    except ValueError:
        return {"error": "Length must be a whole number"}, 400

    # check who is adding it before uploading anything
    user = acting_user(request.form.get("netid"))

    # make sure books isnt already in database
    book = Books.query.filter_by(title=title).first()
    if book:
        return {"error": "Book already exists"}, 400

    authors_list = [a.strip() for a in authors_raw.split(",") if a.strip()]
    genres_list = [g.strip() for g in genres_raw.split(",") if g.strip()]

    file = request.files.get("cover_image")
    if not file:
        return {"error": "Cover image is required"}, 400

    cover_url = upload_to_filebase(file)
    
    # get embedding vector
    embedding = get_model().encode(blurb).astype(float).tolist()

    # add book to database
    book = Books(
        title=title,
        date_published=date_published,
        blurb=blurb,
        embedding=embedding,
        length=length,
        link=link,
        cover_url=cover_url,
    )

    db.session.add(book)
    db.session.flush()  # assigns book.id without committing a half-built book

    # authors - dict.fromkeys dedupes while preserving order
    for name in dict.fromkeys(authors_list):
        book.authors.append(get_or_create(Author, name=name))

    # genres - normalised to lowercase, since genres.genre is unique
    for name in dict.fromkeys(g.lower() for g in genres_list):
        book.genres.append(get_or_create(Genre, genre=name))

    # increment user reputation by 10
    user.reputation = (user.reputation or 0) + 10

    # single commit: either the whole book lands or none of it does
    db.session.commit()

    return {"success": True, "book_id": book.id}

@app.route("/api/get_book")
def get_book():
    key = int_arg("key")

    book = or_404(Books.query.filter_by(id=key).first(), "Book")

    return {
        "book": book.to_dict()
    }

@app.route("/api/get_book_reviews")
def get_book_reviews():
    book_id = int_arg("key")

    reviews = Review.query.filter_by(book_id=book_id).order_by(Review.updated_at.desc()).all()

    return {
        "reviews": [r.to_dict() for r in reviews]
    }

@app.route("/api/get_authors")
def get_authors():
    book = int_arg("key")

    authors = Author.query.filter(Author.books.any(id=book)).all()
   
    return {
        "authors": [a.to_dict() for a in authors]
    }

@app.route("/api/get_genres")
def get_genres():
    book = int_arg("key")

    genres = Genre.query.filter(Genre.books.any(id=book)).all()

    return {
        "genres": [g.to_dict() for g in genres]
    }

@app.route("/api/is_friend")
def is_friend():
    user1 = int_arg("user1")
    user2_netid = request.args.get("user2")


    # get user2 id
    user2 = user_id_or_404(user2_netid)

    return {
        "is_friend": Follow.query.filter_by(follower_id=user2, followee_id=user1).first() is not None
    }

@app.route("/api/follow", methods=["POST"])
def follow():
    data = json_body()
    user1 = body_int(data, "followee")
    user2 = acting_user(data.get("follower")).id

    if user1 == user2:
        return {"error": "You cannot follow yourself"}, 400
    or_404(User.query.filter_by(id=user1).first(), "User")

    # following twice must not create a second row or double the counters
    existing = Follow.query.filter_by(follower_id=user2, followee_id=user1).first()
    if existing is None:
        User.query.filter_by(id=user1).update({User.followers_count: User.followers_count + 1})
        User.query.filter_by(id=user2).update({User.following_count: User.following_count + 1})
        db.session.add(Follow(follower_id=user2, followee_id=user1))
        db.session.commit()

    return {"success": True}

@app.route("/api/unfollow", methods=["POST"])
def unfollow():
    data = json_body()
    user1 = body_int(data, "followee")
    user2 = acting_user(data.get("follower")).id

    if user1 == user2:
        return {"error": "You cannot unfollow yourself"}, 400

    follow = Follow.query.filter_by(follower_id=user2, followee_id=user1).first()
    if follow is not None:  # already unfollowed - treat as success, counts untouched
        User.query.filter_by(id=user1).update({User.followers_count: User.followers_count - 1})
        User.query.filter_by(id=user2).update({User.following_count: User.following_count - 1})
        db.session.delete(follow)
        db.session.commit()

    return {"success": True}

@app.route("/api/get_followers")
def get_followers():
    user = request.args.get("key")

    user = user_id_or_404(user)

    followers = Follow.query.filter_by(followee_id=user).all()

    return {
        "followers": [f.follower.to_dict() for f in followers]
    }

@app.route("/api/get_following")
def get_following():
    user = request.args.get("key")

    user = user_id_or_404(user)

    following = Follow.query.filter_by(follower_id=user).all()

    return {
        "following": [f.followee.to_dict() for f in following]
    }

@app.route("/api/check_if_read")
def check_if_read():
    user = request.args.get("user")
    book = int_arg("book")


    user = user_id_or_404(user)

    exists = AlreadyRead.query.filter_by(user_id=user, book_id=book).first() is not None

    return {
        "exists": exists
    }

@app.route("/api/add_to_read", methods=["POST"])
def add_to_read():
    data = json_body()
    book = body_int(data, "book")
    user = acting_user(data.get("user")).id
    or_404(Books.query.filter_by(id=book).first(), "Book")

    # unique on (user_id, book_id): adding twice must be a no-op, not a 500
    get_or_create(AlreadyRead, user_id=user, book_id=book)
    db.session.commit()

    return {"success": True}

@app.route("/api/remove_from_read", methods=["POST"])
def remove_from_read():
    data = json_body()
    book = body_int(data, "book")
    user = acting_user(data.get("user")).id

    already_read = AlreadyRead.query.filter_by(user_id=user, book_id=book).first()
    if already_read is not None:  # already removed - treat as success
        db.session.delete(already_read)
        db.session.commit()

    return {"success": True}

@app.route("/api/check_if_wishlist")
def check_if_wishlist():
    user = request.args.get("user")
    book = int_arg("book")

    user = user_id_or_404(user)

    exists = Wishlist.query.filter_by(user_id=user, book_id=book).first() is not None

    return {
        "exists": exists
    }

@app.route("/api/add_to_wishlist", methods=["POST"])
def add_to_wishlist():
    data = json_body()
    book = body_int(data, "book")
    user = acting_user(data.get("user")).id
    or_404(Books.query.filter_by(id=book).first(), "Book")

    # unique on (user_id, book_id): adding twice must be a no-op, not a 500
    get_or_create(Wishlist, user_id=user, book_id=book)
    db.session.commit()

    return {"success": True}

@app.route("/api/remove_from_wishlist", methods=["POST"])
def remove_from_wishlist():
    data = json_body()
    book = body_int(data, "book")
    user = acting_user(data.get("user")).id

    already_read = Wishlist.query.filter_by(user_id=user, book_id=book).first()
    if already_read is not None:  # already removed - treat as success
        db.session.delete(already_read)
        db.session.commit()

    return {"success": True}

@app.route("/api/get_wishlist")
def get_wishlist():
    user = request.args.get("key")

    user = user_id_or_404(user)

    wishlist = Wishlist.query.filter_by(user_id=user).all()

    books = []
    # collect all book info
    for book in wishlist:
        book = Books.query.filter_by(id=book.book_id).first()
        if book is not None:  # skip rows pointing at a deleted book
            books.append(book.to_dict())

    return {
        "wishlist": books
    }

@app.route("/api/get_already_read")
def get_already_read():
    user = request.args.get("key")

    user = user_id_or_404(user)

    already_read = AlreadyRead.query.filter_by(user_id=user).all()


    books = []
    # collect all book info
    for book in already_read:
        book = Books.query.filter_by(id=book.book_id).first()
        if book is not None:  # skip rows pointing at a deleted book
            books.append(book.to_dict())

    return {
        "already_read": books
    }

@app.route("/api/check_already_reviewed")
def check_already_review():
    user_netid = request.args.get("user")
    book = int_arg("book")

    user_id = user_id_or_404(user_netid)

    exists = Review.query.filter_by(user_id=user_id, book_id=book).first() is not None

    return {
        "exists": exists
    }

@app.route("/api/add_review", methods=["POST"])
def add_review():
    data = json_body()
    book_id = body_int(data, "book")
    rating = body_int(data, "rating", minimum=1, maximum=5)
    review_text = body_str(data, "review", required=True, max_length=5000)

    user = acting_user(data.get("user"))
    book = or_404(Books.query.filter_by(id=book_id).first(), "Book")

    # one review per user per book
    existing = Review.query.filter_by(user_id=user.id, book_id=book.id).first()
    if existing is not None:
        return {"error": "You have already reviewed this book"}, 409

    db.session.add(Review(user_id=user.id, book_id=book.id,
                          review=review_text, rating=rating))
    db.session.flush()  # so the aggregates below see this review

    user.reputation = (user.reputation or 0) + 5
    refresh_book_stats(book)
    rebuild_user_embedding(user)

    db.session.commit()
    return {"success": True}

@app.route("/api/update_bio", methods=["POST"])
def update_bio():
    data = json_body()
    user = acting_user(data.get("user"))
    user.bio = body_str(data, "bio", required=False, max_length=2000)

    rebuild_user_embedding(user)

    db.session.commit()
    return {"success": True}

@app.route("/api/delete_review", methods=["POST"])
def delete_review():
    data = json_body()
    review_id = body_int(data, "id")

    review = or_404(Review.query.filter_by(id=review_id).first(), "Review")
    if review.user_id != acting_user(None).id:
        abort(403, description="You can only delete your own reviews")
    book = Books.query.filter_by(id=review.book_id).first()

    db.session.delete(review)
    db.session.flush()  # so the aggregates below no longer see it

    # recomputed, so deleting the only review can no longer divide by zero
    if book is not None:
        refresh_book_stats(book)

    user = User.query.filter_by(id=review.user_id).first()
    if user is not None:
        rebuild_user_embedding(user)

    db.session.commit()
    return {"success": True}

@app.route("/api/get_author_books")
def get_author_books():
    author_name = request.args.get("name")


    books = Books.query.filter(Books.authors.any(name=author_name)).all()

    return {
        "books": [book.to_dict() for book in books]
    }

@app.route("/api/get_all_genres")
def get_all_genres():
    genres = Genre.query.all()

    return {
        "genres": [genre.to_dict() for genre in genres]
    }


@app.route("/api/search_people")
def search_people():
    key = request.args.get("search", None)
    following = request.args.get("following", None)
    followers = request.args.get("followers", None)
    user_netid = request.args.get("user", None)

    # transform following and followers into bools
    following = following == "true"
    followers = followers == "true"


    # Normalize key
    if key:
        key = key.lower()

    # Base query
    users_query = User.query

    # Load the user whose network we’re filtering
    base_user = None
    if user_netid:
        base_user = User.query.filter_by(netid=user_netid).first()

    # the following/followers filters are meaningless without a known base user
    if (following or followers) and base_user is None:
        abort(400, description="A valid 'user' is required to filter by following/followers")

    # Helper for search
    def apply_search(q):
        if key:
            return q.filter(db.func.lower(User.netid).contains(key))
        return q

    # --------------------------------------
    # CASE 1 — SEARCH KEY PROVIDED
    # --------------------------------------
    if key:
        if following and followers:
            # Mutuals: user must be followed by AND follow base_user
            following_ids = db.session.query(Follow.followee_id).filter(
                Follow.follower_id == base_user.id
            )
            follower_ids = db.session.query(Follow.follower_id).filter(
                Follow.followee_id == base_user.id
            )

            users = (
                users_query
                .filter(User.id.in_(following_ids))
                .filter(User.id.in_(follower_ids))
            )
            users = apply_search(users).order_by(User.reputation.desc()).all()

        elif following:
            # Only people base_user follows
            users = (
                users_query
                .join(Follow, Follow.followee_id == User.id)
                .filter(Follow.follower_id == base_user.id)
            )
            users = apply_search(users).order_by(User.reputation.desc()).all()

        elif followers:
            # Only people who follow base_user
            users = (
                users_query
                .join(Follow, Follow.follower_id == User.id)
                .filter(Follow.followee_id == base_user.id)
            )
            users = apply_search(users).order_by(User.reputation.desc()).all()

        else:
            # Pure global search
            users = (
                users_query
                .filter(db.func.lower(User.netid).contains(key))
                .order_by(User.reputation.desc())
                .all()
            )

    # --------------------------------------
    # CASE 2 — NO SEARCH KEY
    # --------------------------------------
    else:
        if following and followers:
            # Mutuals only
            following_ids = db.session.query(Follow.followee_id).filter(
                Follow.follower_id == base_user.id
            )
            follower_ids = db.session.query(Follow.follower_id).filter(
                Follow.followee_id == base_user.id
            )

            users = (
                users_query
                .filter(User.id.in_(following_ids))
                .filter(User.id.in_(follower_ids))
                .order_by(User.reputation.desc())
                .all()
            )

        elif following:
            # Only people base_user follows
            users = (
                users_query
                .join(Follow, Follow.followee_id == User.id)
                .filter(Follow.follower_id == base_user.id)
                .order_by(User.reputation.desc())
                .all()
            )

        elif followers:
            # Only people who follow base_user
            users = (
                users_query
                .join(Follow, Follow.follower_id == User.id)
                .filter(Follow.followee_id == base_user.id)
                .order_by(User.reputation.desc())
                .all()
            )

        else:
            # No key, no filters → return all users
            users = (
                users_query
                .order_by(User.reputation.desc())
                .all()
            )

    return {
        "users": [u.to_dict() for u in users]
    }

@app.route("/api/search_books")
def search_books():
    book = request.args.get("book", None)
    author = request.args.get("author", None)
    genres = request.args.getlist("genres[]", None)
    following = request.args.get("following", None)
    description = request.args.get("description", None)
    advanced_search = request.args.get("advancedSearch", None)
    user_netid = request.args.get("user", None)
    already_read = request.args.get("alreadyRead", None)
    wishlist = request.args.get("wishlist", None)

    user_id = user_id_or_404(user_netid)


    # convert from strings to bools
    following = following == "true"
    advanced_search = advanced_search == "true"
    already_read = already_read == "true"
    wishlist = wishlist == "true"

    # make embedding vector
    description_embeddings = (
        get_model().encode(description).astype(float).tolist()
        if advanced_search and description else None
    )

    query = Books.query

    # title
    if book:
        query = query.filter(Books.title.ilike(f"%{book}%"))

    # author
    if author:
        query = query.join(Books.authors).filter(
            Author.name.ilike(f"%{author}%")
        )

    # genres
    if genres:
        # convert to ints
        try:
            genre_ids = [int(g) for g in genres]
        except (TypeError, ValueError):
            abort(400, description="genres[] must contain integer genre ids")

        # Join once on the association table
        query = query.join(genre_to_books).filter(
            genre_to_books.c.genre_id.in_(genre_ids)
        ).group_by(Books.id)

        # require that book contains ALL selected genres
        query = query.having(func.count(func.distinct(genre_to_books.c.genre_id)) == len(set(genre_ids)))

    
    # following filter
    if following and user_id:
        query = (
            query.join(Books.reviews)
                 .join(Follow, Follow.followee_id == Review.user_id)
                 .filter(Follow.follower_id == user_id)
                 .filter(Review.rating >= 4)
        )

    # exclude wishlist
    if wishlist and user_id:
        query = query.filter(
            ~Books.id.in_(
                db.session.query(Wishlist.book_id).filter_by(user_id=user_id)
            )
        )

    # exclude already read
    if already_read and user_id:
        query = query.filter(
            ~Books.id.in_(
                db.session.query(AlreadyRead.book_id).filter_by(user_id=user_id)
            )
        )

    # advanced search
    if advanced_search and description_embeddings:
        # pgvector similarity search
        query = query.order_by(
            Books.embedding.cosine_distance(description_embeddings)
        )
    else:
        # Default ordering
        query = query.order_by(Books.average_rating.desc())
        # Remove duplicates caused by various JOINs
        query = query.distinct()

    books = query.limit(50).all()
    
    return {
        "books": [b.to_dict() for b in books]
    }

@app.route("/api/get_recommendations")
def get_recommendations():
    limit = 200
    user_netid = request.args.get("user")
    user = user_or_404(user_netid)
    user_id = user.id

    excluded_books = set()

    # books they read
    read_ids = db.session.query(AlreadyRead.book_id)\
                         .filter_by(user_id=user_id).all()
    excluded_books.update([b[0] for b in read_ids])

    # books in wishlist
    wishlist_ids = db.session.query(Wishlist.book_id)\
                             .filter_by(user_id=user_id).all()
    excluded_books.update([b[0] for b in wishlist_ids])

    # books they reviewed
    reviewed_ids = db.session.query(Review.book_id)\
                             .filter_by(user_id=user_id).all()
    excluded_books.update([b[0] for b in reviewed_ids])

    # Convert to set
    excluded_books = list(excluded_books)


    # If empty, pass None to NOT break "NOT IN" queries
    if not excluded_books:
        excluded_books = [-1]     # ensures NOT IN never filters everything


    # ======================
    # 2. Build user preference embedding
    # ======================

    # Get last 5 books they reviewed as embedding anchors
    past_good = (
        db.session.query(Books.embedding)
        .join(Review, Review.book_id == Books.id)
        .filter(Review.user_id == user_id)
        .filter(Review.rating >= 4)
        .order_by(Review.updated_at.desc())
        .limit(5)                          # only take last 4 because we add new one = 5
        .all()
    )

    # Convert row objects → list of vectors
    past_vectors = [row[0] for row in past_good if row[0] is not None]

    # If no good reviews at all, fall back to zero vector
    if len(past_vectors) == 0:
        book_vec = None
    else:
        book_vec = np.mean(np.array(past_vectors), axis=0)
    
    # weighing
    n = len(past_vectors)
    w_books = min(0.1 * n, 0.7)   # grows from 0 → 0.7 as user gets more history
    w_bio = 1 - w_books    

    # get bio vector
    if user.bio and user.bio.strip():
        bio_vec = get_model().encode(user.bio).astype('float')
    else:
        bio_vec = None
    
    if bio_vec is None and book_vec is None:
        user_embedding = None
    elif bio_vec is None:
        user_embedding = w_books * book_vec
    elif book_vec is None:
        user_embedding = w_bio * bio_vec
    else:
        user_embedding = w_books * book_vec + w_bio * bio_vec
    
    if user_embedding is not None:
        user_embedding = user_embedding.tolist()
    



    # ======================
    # 3. Base Query:
    # Only return books user has NOT already touched
    # ======================

    query = Books.query.filter(~Books.id.in_(excluded_books))


    # ======================
    # 4. Boost books liked by followed users
    # ======================

    followed_review_scores = (
        db.session.query(
            Review.book_id.label("book_id"),
            func.avg(Review.rating).label("follow_rating")
        )
        .join(Follow, Follow.followee_id == Review.user_id)
        .filter(Follow.follower_id == user_id)
        .filter(Review.rating >= 4)  # only strong likes
        .group_by(Review.book_id)
        .subquery()
    )

    query = query.outerjoin(
        followed_review_scores,
        followed_review_scores.c.book_id == Books.id
    )


    # ======================
    # 5. Embedding similarity scores
    # ======================
    num_users = User.query.count()

    if user_embedding is not None:
        book_similarity_score = Books.embedding.cosine_distance(user_embedding)

        # only try user matching if there are enough users
        if num_users > 50:
            user_sim_expr = User.embedding.cosine_distance(user_embedding)
        else:
            user_sim_expr = None
    else:
        book_similarity_score = None
        user_sim_expr = None


    # user similarity scores
    if user_sim_expr is not None:
        similar_users = (
            db.session.query(
                User.id,
                user_sim_expr.label("sim")
            )
            .filter(User.id != user_id)          # exclude self
            .order_by(user_sim_expr.asc())       # smaller distance = more similar
            .limit(5) # get 5 most similar users
            .all()
        )

        similar_user_ids = [uid for uid, sim in similar_users]


        similar_user_books = (
            db.session.query(Books.id.label("id"))
            .join(Review, Review.book_id == Books.id)
            .filter(Review.user_id.in_(similar_user_ids))
            .filter(Review.rating >= 4)
            .union(
                db.session.query(AlreadyRead.book_id.label("book_id"))
                .filter(AlreadyRead.user_id.in_(similar_user_ids))
            )
            .subquery()
        )

        similar_user_flag = case(
            (similar_user_books.c.id != None, 1),
            else_=0
        ).label("similar_user_score")

        query = query.outerjoin(
            similar_user_books,
            similar_user_books.c.id == Books.id
        )

        ORDER = []

        # vector similarity to user reading history
        if user_embedding is not None:
            ORDER.append(book_similarity_score.asc())
        
        # similar-user behavior
        ORDER.append(desc(similar_user_flag))

        # followed-user behavior
        ORDER.append(desc(followed_review_scores.c.follow_rating))

        # global popularity ranking
        ORDER.append(desc(Books.average_rating))
        ORDER.append(desc(Books.num_ratings))

        books = query.order_by(*ORDER).limit(limit).all()
    else:
        ORDER = []

        if book_similarity_score is not None:
            ORDER.append(book_similarity_score.asc()) # closer vector → better match

        ORDER.append(desc(followed_review_scores.c.follow_rating))  # liked by followees
        ORDER.append(desc(Books.average_rating))                    # general quality
        ORDER.append(desc(Books.num_ratings))                       # popularity fallback


        books = query.order_by(*ORDER).limit(limit).all()

    return {
        "books": [b.to_dict() for b in books]
    }

# add already read and book list to book page

if __name__ == "__main__":
    app.run(debug=True)
