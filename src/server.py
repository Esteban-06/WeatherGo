import base64
from contextlib import contextmanager
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import time
from email.message import EmailMessage
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = ROOT / "docs" / "database_schema.sql"
COOKIE_SESSION = "weathergo_session"
COOKIE_CHALLENGE = "weathergo_challenge"
SESSION_SECONDS = 30 * 24 * 60 * 60
CHALLENGE_SECONDS = 10 * 60
PASSWORD_ITERATIONS = 310_000
CODE_ITERATIONS = 50_000
MAX_REQUEST_BYTES = 2_000_000
MAX_ITEMS = 200
ALLOWED_CATEGORIES = {"Tops", "Bottoms", "Outerwear", "Shoes", "Accessories"}
DEFAULT_LOCATION = {
    "name": "Portland",
    "country": "United States",
    "latitude": 45.5152,
    "longitude": -122.6784,
}
DEFAULT_ITEMS = [
    {"id": "starter-1", "name": "Everyday cotton tee", "category": "Tops", "color": "Warm white", "emoji": "👕", "warmth": 1, "waterproof": False, "weather": ["sunny", "mild"]},
    {"id": "starter-2", "name": "Classic straight-leg jeans", "category": "Bottoms", "color": "Classic blue", "emoji": "👖", "warmth": 2, "waterproof": False, "weather": ["sunny", "mild", "windy"]},
    {"id": "starter-3", "name": "Lightweight rain jacket", "category": "Outerwear", "color": "Sage green", "emoji": "🧥", "warmth": 3, "waterproof": True, "weather": ["rainy", "windy", "mild"]},
    {"id": "starter-4", "name": "Everyday sneakers", "category": "Shoes", "color": "Cream", "emoji": "👟", "warmth": 2, "waterproof": False, "weather": ["sunny", "mild"]},
]


class RequestError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def database_path():
    return Path(os.environ.get("WEATHERGO_DB", ROOT / "weathergo.sqlite3"))


def connect_database():
    path = database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA busy_timeout = 10000")
    return connection


@contextmanager
def database_connection():
    connection = connect_database()
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def initialize_database():
    with database_connection() as connection:
        connection.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        user_columns = {row["name"] for row in connection.execute("PRAGMA table_info(users)")}
        for name in ("email", "password_salt", "password_hash"):
            if name not in user_columns:
                connection.execute("ALTER TABLE users ADD COLUMN " + name + " TEXT")

        clothing_columns = {row["name"] for row in connection.execute("PRAGMA table_info(clothing_items)")}
        if "app_data" not in clothing_columns:
            connection.execute("ALTER TABLE clothing_items ADD COLUMN app_data TEXT NOT NULL DEFAULT '{}'")

        join_columns = {row["name"] for row in connection.execute("PRAGMA table_info(user_clothing_items)")}
        if "position" not in join_columns:
            connection.execute("ALTER TABLE user_clothing_items ADD COLUMN position INTEGER NOT NULL DEFAULT 0")

        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        connection.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_case_insensitive ON users(username COLLATE NOCASE)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_sessions_expiration ON sessions(expires_at)")
        connection.execute("CREATE INDEX IF NOT EXISTS idx_login_challenges_user ON login_challenges(user_id)")


def hash_secret(value, salt, iterations):
    return hashlib.pbkdf2_hmac("sha256", value.encode("utf-8"), salt, iterations).hex()


def make_password_hash(password):
    salt = secrets.token_bytes(16)
    return base64.b64encode(salt).decode("ascii"), hash_secret(password, salt, PASSWORD_ITERATIONS)


def check_password(password, encoded_salt, expected):
    salt = base64.b64decode(encoded_salt)
    return hmac.compare_digest(hash_secret(password, salt, PASSWORD_ITERATIONS), expected)


def make_code_hash(code, salt):
    return hash_secret(code, salt, CODE_ITERATIONS)


def send_verification_email(address, code):
    host = os.environ.get("WEATHERGO_SMTP_HOST")
    username = os.environ.get("WEATHERGO_SMTP_USERNAME")
    password = os.environ.get("WEATHERGO_SMTP_PASSWORD")
    sender = os.environ.get("WEATHERGO_EMAIL_FROM")
    if not all((host, username, password, sender)):
        raise RuntimeError("Email delivery is not configured on this server.")

    port = int(os.environ.get("WEATHERGO_SMTP_PORT", "465"))
    message = EmailMessage()
    message["Subject"] = "Your WeatherGo sign-in code"
    message["From"] = sender
    message["To"] = address
    message.set_content(
        "Your WeatherGo verification code is {0}.\n\n"
        "It expires in 10 minutes. If you did not try to sign in, you can ignore this email."
        .format(code)
    )
    if os.environ.get("WEATHERGO_SMTP_USE_SSL", "1").lower() in ("1", "true", "yes"):
        with smtplib.SMTP_SSL(host, port, timeout=15, context=ssl.create_default_context()) as server:
            server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.starttls(context=ssl.create_default_context())
            server.login(username, password)
            server.send_message(message)


def validate_item(item, index):
    if not isinstance(item, dict):
        raise RequestError(HTTPStatus.BAD_REQUEST, "One of the wardrobe items is invalid.")
    name = item.get("name")
    category = item.get("category")
    color = item.get("color")
    if not isinstance(name, str) or not name.strip() or len(name) > 60:
        raise RequestError(HTTPStatus.BAD_REQUEST, "Each clothing item needs a name of 60 characters or fewer.")
    if category not in ALLOWED_CATEGORIES:
        raise RequestError(HTTPStatus.BAD_REQUEST, "Choose a valid clothing category.")
    if not isinstance(color, str) or not color.strip() or len(color) > 30:
        raise RequestError(HTTPStatus.BAD_REQUEST, "Each clothing item needs a color of 30 characters or fewer.")
    item_id = item.get("id")
    if not isinstance(item_id, str) or not item_id or len(item_id) > 100:
        item_id = "item-{0}-{1}".format(int(time.time() * 1000), index)
    warmth = item.get("warmth", 3)
    if isinstance(warmth, bool) or not isinstance(warmth, (int, float)) or not math.isfinite(warmth):
        warmth = 3
    warmth = min(5, max(1, int(warmth)))
    weather = item.get("weather", [])
    if not isinstance(weather, list) or any(
        value not in {"sunny", "mild", "cold", "rainy", "windy"} for value in weather
    ):
        weather = []
    emoji = item.get("emoji", "👕")
    if not isinstance(emoji, str) or len(emoji) > 16:
        emoji = "👕"
    return {
        "id": item_id,
        "name": name.strip(),
        "category": category,
        "color": color.strip(),
        "emoji": emoji,
        "warmth": warmth,
        "waterproof": item.get("waterproof") is True,
        "weather": weather,
    }


def validate_location(location):
    if not isinstance(location, dict):
        raise RequestError(HTTPStatus.BAD_REQUEST, "Your saved location is invalid.")
    name = location.get("name")
    country = location.get("country", "")
    latitude = location.get("latitude")
    longitude = location.get("longitude")
    if (
        not isinstance(name, str) or not name.strip() or len(name) > 100
        or not isinstance(country, str) or len(country) > 100
        or isinstance(latitude, bool) or not isinstance(latitude, (int, float))
        or isinstance(longitude, bool) or not isinstance(longitude, (int, float))
        or not math.isfinite(latitude) or not math.isfinite(longitude)
        or not -90 <= latitude <= 90 or not -180 <= longitude <= 180
    ):
        raise RequestError(HTTPStatus.BAD_REQUEST, "Your saved location is invalid.")
    return {
        "name": name.strip(),
        "country": country.strip(),
        "latitude": latitude,
        "longitude": longitude,
    }


def get_user_state(connection, user_id):
    profile = connection.execute(
        "SELECT location_json, photo_data FROM user_profiles WHERE user_id = ?", (user_id,)
    ).fetchone()
    location = json.loads(profile["location_json"]) if profile else DEFAULT_LOCATION
    items = [
        json.loads(row["app_data"])
        for row in connection.execute(
            "SELECT ci.app_data FROM clothing_items AS ci "
            "JOIN user_clothing_items AS uci ON uci.clothing_item_id = ci.clothing_item_id "
            "WHERE uci.user_id = ? ORDER BY uci.position",
            (user_id,),
        )
    ]
    return {
        "location": location,
        "items": items,
        "photo": profile["photo_data"] if profile else None,
    }


def save_user_state(connection, user_id, payload):
    items = payload.get("items")
    if not isinstance(items, list) or len(items) > MAX_ITEMS:
        raise RequestError(HTTPStatus.BAD_REQUEST, "Your wardrobe must contain 200 items or fewer.")
    clean_items = [validate_item(item, index) for index, item in enumerate(items)]
    if len({item["id"] for item in clean_items}) != len(clean_items):
        raise RequestError(HTTPStatus.BAD_REQUEST, "Each wardrobe item must have a unique ID.")

    location = validate_location(payload.get("location"))
    photo = payload.get("photo")
    if photo is not None and (
        not isinstance(photo, str) or not photo.startswith("data:image/") or len(photo) > 1_500_000
    ):
        raise RequestError(HTTPStatus.BAD_REQUEST, "The profile photo is invalid or too large.")

    with connection:
        connection.execute(
            "INSERT INTO user_profiles (user_id, location_json, photo_data) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET location_json = excluded.location_json, "
            "photo_data = excluded.photo_data",
            (user_id, json.dumps(location), photo),
        )
        connection.execute("DELETE FROM user_clothing_items WHERE user_id = ?", (user_id,))
        for position, item in enumerate(clean_items):
            app_data = json.dumps(item, ensure_ascii=False)
            cursor = connection.execute(
                "INSERT INTO clothing_items "
                "(clothing_name, is_pant, is_long_sleeve_shirt, is_short_sleeve_shirt, is_short, "
                "is_jacket, is_hoodie, is_breathable, is_warming, is_cooling, app_data) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    item["name"],
                    int(item["category"] == "Bottoms"),
                    int(item["category"] == "Tops" and item["warmth"] >= 3),
                    int(item["category"] == "Tops" and item["warmth"] < 3),
                    int(item["category"] == "Bottoms" and "short" in item["name"].lower()),
                    int(item["category"] == "Outerwear"),
                    int("hoodie" in item["name"].lower()),
                    int(item["warmth"] <= 2),
                    int(item["warmth"] >= 4),
                    int(item["warmth"] <= 1),
                    app_data,
                ),
            )
            connection.execute(
                "INSERT INTO user_clothing_items (user_id, clothing_item_id, position) VALUES (?, ?, ?)",
                (user_id, cursor.lastrowid, position),
            )
        connection.execute(
            "DELETE FROM clothing_items WHERE clothing_item_id NOT IN "
            "(SELECT clothing_item_id FROM user_clothing_items)"
        )


def cookie_header(name, value, max_age, secure):
    cookie = SimpleCookie()
    cookie[name] = value
    cookie[name]["path"] = "/"
    cookie[name]["httponly"] = True
    cookie[name]["samesite"] = "Strict"
    cookie[name]["max-age"] = str(max_age)
    if secure:
        cookie[name]["secure"] = True
    return cookie[name].OutputString()


class WeatherGoHandler(BaseHTTPRequestHandler):
    server_version = "WeatherGo"

    def log_message(self, format_string, *args):
        if self.path.startswith("/api/"):
            return
        super().log_message(format_string, *args)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def send_json(self, status, value, cookies=None):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for cookie in cookies or []:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise RequestError(HTTPStatus.BAD_REQUEST, "Invalid request size.")
        if length < 1 or length > MAX_REQUEST_BYTES:
            raise RequestError(HTTPStatus.BAD_REQUEST, "The request is empty or too large.")
        try:
            value = json.loads(self.rfile.read(length))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise RequestError(HTTPStatus.BAD_REQUEST, "Request body must be valid JSON.")
        if not isinstance(value, dict):
            raise RequestError(HTTPStatus.BAD_REQUEST, "Request body must be a JSON object.")
        return value

    def get_cookie(self, name):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        morsel = cookie.get(name)
        return morsel.value if morsel else None

    def cookie_is_secure(self):
        return self.connection.getpeercert() is not None if isinstance(self.connection, ssl.SSLSocket) else False

    def set_session_cookie(self, token):
        return cookie_header(COOKIE_SESSION, token, SESSION_SECONDS, self.cookie_is_secure())

    def clear_cookie(self, name):
        return cookie_header(name, "", 0, self.cookie_is_secure())

    def get_authenticated_user(self, connection):
        token = self.get_cookie(COOKIE_SESSION)
        if not token:
            return None
        token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        row = connection.execute(
            "SELECT u.user_id, u.username, u.email FROM sessions AS s "
            "JOIN users AS u ON u.user_id = s.user_id "
            "WHERE s.token_hash = ? AND s.expires_at > ?",
            (token_hash, int(time.time())),
        ).fetchone()
        return row

    def require_same_origin(self):
        origin = self.headers.get("Origin")
        if not origin:
            return
        parts = urlsplit(origin)
        expected_scheme = "https" if self.cookie_is_secure() else "http"
        if parts.netloc != self.headers.get("Host") or parts.scheme != expected_scheme:
            raise RequestError(HTTPStatus.FORBIDDEN, "This request did not come from WeatherGo.")

    def do_GET(self):
        if self.path == "/api/me":
            with database_connection() as connection:
                user = self.get_authenticated_user(connection)
                if user is None:
                    self.send_json(HTTPStatus.OK, {"authenticated": False})
                    return
                state = get_user_state(connection, user["user_id"])
                self.send_json(HTTPStatus.OK, {
                    "authenticated": True,
                    "user": {"username": user["username"], "email": user["email"]},
                    **state,
                })
            return
        if self.path.startswith("/api/"):
            self.send_json(HTTPStatus.NOT_FOUND, {"error": "That API endpoint was not found."})
            return
        self.serve_static_file()

    def do_POST(self):
        try:
            self.require_same_origin()
            payload = self.read_json()
            if self.path == "/api/register":
                self.register(payload)
            elif self.path == "/api/login":
                self.login(payload)
            elif self.path == "/api/verify":
                self.verify(payload)
            elif self.path == "/api/logout":
                self.logout()
            else:
                raise RequestError(HTTPStatus.NOT_FOUND, "That API endpoint was not found.")
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except (OSError, sqlite3.Error) as error:
            print("WeatherGo account request failed: {0}".format(error))
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "We couldn't complete that account request. Please try again."})

    def do_PUT(self):
        try:
            self.require_same_origin()
            if self.path != "/api/state":
                raise RequestError(HTTPStatus.NOT_FOUND, "That API endpoint was not found.")
            payload = self.read_json()
            with database_connection() as connection:
                user = self.get_authenticated_user(connection)
                if user is None:
                    raise RequestError(HTTPStatus.UNAUTHORIZED, "Your session has expired. Sign in again.")
                save_user_state(connection, user["user_id"], payload)
            self.send_json(HTTPStatus.OK, {"saved": True})
        except RequestError as error:
            self.send_json(error.status, {"error": str(error)})
        except (OSError, sqlite3.Error) as error:
            print("WeatherGo could not save account data: {0}".format(error))
            self.send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "We couldn't save your changes. Please try again."})

    def register(self, payload):
        username = payload.get("username")
        email = payload.get("email")
        password = payload.get("password")
        if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_-]{3,30}", username):
            raise RequestError(HTTPStatus.BAD_REQUEST, "Use a username of 3–30 letters, numbers, underscores, or hyphens.")
        if (
            not isinstance(email, str) or len(email) > 254
            or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
        ):
            raise RequestError(HTTPStatus.BAD_REQUEST, "Enter a valid email address.")
        if not isinstance(password, str) or len(password) < 12 or len(password) > 128:
            raise RequestError(HTTPStatus.BAD_REQUEST, "Your password must be between 12 and 128 characters.")

        salt, password_hash = make_password_hash(password)
        with database_connection() as connection:
            try:
                cursor = connection.execute(
                    "INSERT INTO users (username, email, password_salt, password_hash) VALUES (?, ?, ?, ?)",
                    (username, email.strip().lower(), salt, password_hash),
                )
            except sqlite3.IntegrityError:
                raise RequestError(HTTPStatus.CONFLICT, "That username or email is already in use.")
            user_id = cursor.lastrowid
            connection.execute(
                "INSERT INTO user_profiles (user_id, location_json, photo_data) VALUES (?, ?, NULL)",
                (user_id, json.dumps(DEFAULT_LOCATION)),
            )
            for position, item in enumerate(DEFAULT_ITEMS):
                app_data = json.dumps(item, ensure_ascii=False)
                cursor = connection.execute(
                    "INSERT INTO clothing_items "
                    "(clothing_name, is_pant, is_long_sleeve_shirt, is_short_sleeve_shirt, is_short, "
                    "is_jacket, is_hoodie, is_breathable, is_warming, is_cooling, app_data) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        item["name"], 0, int(item["category"] == "Tops" and item["warmth"] >= 3),
                        int(item["category"] == "Tops" and item["warmth"] < 3), 0,
                        int(item["category"] == "Outerwear"), 0, int(item["warmth"] <= 2),
                        int(item["warmth"] >= 4), int(item["warmth"] <= 1), app_data,
                    ),
                )
                connection.execute(
                    "INSERT INTO user_clothing_items (user_id, clothing_item_id, position) VALUES (?, ?, ?)",
                    (user_id, cursor.lastrowid, position),
                )
            token = secrets.token_urlsafe(32)
            connection.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (hashlib.sha256(token.encode("ascii")).hexdigest(), user_id, int(time.time()) + SESSION_SECONDS),
            )
            self.send_json(
                HTTPStatus.CREATED,
                {
                    "user": {"username": username, "email": email.strip().lower()},
                    **get_user_state(connection, user_id),
                },
                [self.set_session_cookie(token), self.clear_cookie(COOKIE_CHALLENGE)],
            )

    def login(self, payload):
        username = payload.get("username")
        password = payload.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            raise RequestError(HTTPStatus.BAD_REQUEST, "Enter your username and password.")
        with database_connection() as connection:
            user = connection.execute(
                "SELECT user_id, username, email, password_salt, password_hash "
                "FROM users WHERE username = ? COLLATE NOCASE",
                (username.strip(),),
            ).fetchone()
            valid = False
            if user and user["password_hash"] and user["password_salt"]:
                valid = check_password(password, user["password_salt"], user["password_hash"])
            else:
                hash_secret(password, b"\0" * 16, PASSWORD_ITERATIONS)
            if not valid:
                raise RequestError(HTTPStatus.UNAUTHORIZED, "The username or password is incorrect.")

            now = int(time.time())
            rate_limit = connection.execute(
                "INSERT INTO login_rate_limits (user_id, last_sent_at) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET last_sent_at = excluded.last_sent_at "
                "WHERE login_rate_limits.last_sent_at <= ?",
                (user["user_id"], now, now - 30),
            )
            if rate_limit.rowcount == 0:
                raise RequestError(HTTPStatus.TOO_MANY_REQUESTS, "A verification code was just sent. Please wait 30 seconds before trying again.")

            code = "{0:06d}".format(secrets.randbelow(1_000_000))
            challenge = secrets.token_urlsafe(32)
            salt = secrets.token_bytes(16)
            challenge_hash = hashlib.sha256(challenge.encode("ascii")).hexdigest()
            connection.execute(
                "DELETE FROM login_challenges WHERE user_id = ?", (user["user_id"],)
            )
            connection.execute(
                "INSERT INTO login_challenges "
                "(challenge_hash, user_id, code_salt, code_hash, expires_at, attempts, created_at) "
                "VALUES (?, ?, ?, ?, ?, 0, ?)",
                (
                    challenge_hash, user["user_id"], base64.b64encode(salt).decode("ascii"),
                    make_code_hash(code, salt), now + CHALLENGE_SECONDS, now,
                ),
            )
            try:
                send_verification_email(user["email"], code)
            except (OSError, smtplib.SMTPException, RuntimeError) as error:
                connection.execute("DELETE FROM login_challenges WHERE challenge_hash = ?", (challenge_hash,))
                connection.execute("DELETE FROM login_rate_limits WHERE user_id = ?", (user["user_id"],))
                print("WeatherGo could not send a sign-in code: {0}".format(error))
                raise RequestError(HTTPStatus.SERVICE_UNAVAILABLE, "We couldn't send a verification code. Check the email setup and try again.")
            self.send_json(
                HTTPStatus.ACCEPTED,
                {"message": "A verification code was sent to {0}.".format(mask_email(user["email"]))},
                [self.clear_cookie(COOKIE_SESSION), cookie_header(COOKIE_CHALLENGE, challenge, CHALLENGE_SECONDS, self.cookie_is_secure())],
            )

    def verify(self, payload):
        code = payload.get("code")
        challenge = self.get_cookie(COOKIE_CHALLENGE)
        if not challenge or not isinstance(code, str) or not re.fullmatch(r"\d{6}", code):
            raise RequestError(HTTPStatus.BAD_REQUEST, "Enter the six-digit verification code from your email.")
        challenge_hash = hashlib.sha256(challenge.encode("ascii")).hexdigest()
        with database_connection() as connection:
            row = connection.execute(
                "SELECT c.user_id, c.code_salt, c.code_hash, c.expires_at, c.attempts, "
                "u.username, u.email FROM login_challenges AS c "
                "JOIN users AS u ON u.user_id = c.user_id WHERE c.challenge_hash = ?",
                (challenge_hash,),
            ).fetchone()
            if row is None or row["expires_at"] <= int(time.time()):
                connection.execute("DELETE FROM login_challenges WHERE challenge_hash = ?", (challenge_hash,))
                raise RequestError(HTTPStatus.UNAUTHORIZED, "That verification code has expired. Sign in again to get a new one.")
            if row["attempts"] >= 5:
                connection.execute("DELETE FROM login_challenges WHERE challenge_hash = ?", (challenge_hash,))
                raise RequestError(HTTPStatus.TOO_MANY_REQUESTS, "Too many incorrect codes. Sign in again to get a new one.")
            salt = base64.b64decode(row["code_salt"])
            if not hmac.compare_digest(make_code_hash(code, salt), row["code_hash"]):
                connection.execute(
                    "UPDATE login_challenges SET attempts = attempts + 1 WHERE challenge_hash = ?",
                    (challenge_hash,),
                )
                raise RequestError(HTTPStatus.UNAUTHORIZED, "That verification code is incorrect.")

            connection.execute("DELETE FROM login_challenges WHERE challenge_hash = ?", (challenge_hash,))
            token = secrets.token_urlsafe(32)
            connection.execute(
                "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (hashlib.sha256(token.encode("ascii")).hexdigest(), row["user_id"], int(time.time()) + SESSION_SECONDS),
            )
            self.send_json(
                HTTPStatus.OK,
                {
                    "user": {"username": row["username"], "email": row["email"]},
                    **get_user_state(connection, row["user_id"]),
                },
                [self.set_session_cookie(token), self.clear_cookie(COOKIE_CHALLENGE)],
            )

    def logout(self):
        with database_connection() as connection:
            token = self.get_cookie(COOKIE_SESSION)
            if token:
                connection.execute(
                    "DELETE FROM sessions WHERE token_hash = ?",
                    (hashlib.sha256(token.encode("ascii")).hexdigest(),),
                )
        self.send_json(
            HTTPStatus.OK,
            {"signedOut": True},
            [self.clear_cookie(COOKIE_SESSION), self.clear_cookie(COOKIE_CHALLENGE)],
        )

    def serve_static_file(self):
        requested_path = unquote(urlsplit(self.path).path)
        if requested_path == "/":
            requested_path = "/index.html"
        target = (ROOT / requested_path.lstrip("/")).resolve()
        if os.path.commonpath((str(ROOT.resolve()), str(target))) != str(ROOT.resolve()):
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        if not target.is_file():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", mimetypes.guess_type(str(target))[0] or "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def mask_email(address):
    local, separator, domain = address.partition("@")
    if not separator:
        return "your email address"
    visible = local[:1] if local else ""
    return "{0}***@{1}".format(visible, domain)


def main():
    initialize_database()
    host = os.environ.get("WEATHERGO_HOST", "127.0.0.1")
    port = int(os.environ.get("WEATHERGO_PORT", "8000"))
    server = ThreadingHTTPServer((host, port), WeatherGoHandler)
    print("WeatherGo is running at http://{0}:{1}".format(host, port))
    print("Configure the WEATHERGO_SMTP_* environment variables to enable email verification.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping WeatherGo.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
