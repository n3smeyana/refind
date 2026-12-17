"""ReFind: школьный сайт объявлений о потерянных и найденных вещах.

Запуск:  python app.py     (затем открыть http://localhost:5000)
"""
import json
import os
import re
import secrets
import sqlite3
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from markupsafe import Markup
from matching import BUILDINGS, CATEGORIES, COLORS, HIGH, PLACES, THRESHOLD, score_pair

try:
    from PIL import Image, ImageOps
except ImportError:  # без Pillow фото отключены
    Image = None

CAT_ICONS = [  # по порядку в matching.CATEGORIES
    '<path d="M8 4L3 7l2 4 3-1v10h8V10l3 1 2-4-5-3a4 4 0 0 1-8 0z"/>',
    '<path d="M8 6a4 4 0 0 1 8 0"/><rect x="5" y="7" width="14" height="14" rx="4"/><path d="M9 14h6M9 17h6"/>',
    '<rect x="7" y="2" width="10" height="20" rx="2.5"/><path d="M11 18h2"/>',
    '<path d="M4 15v-3a8 8 0 0 1 16 0v3"/><rect x="3" y="14" width="4" height="6" rx="1.5"/><rect x="17" y="14" width="4" height="6" rx="1.5"/>',
    '<circle cx="8" cy="15" r="4"/><path d="M11 12l9-9M16 7l3 3"/>',
    '<path d="M10 3h4v3l2 3v11a1 1 0 0 1-1 1H9a1 1 0 0 1-1-1V9l2-3z"/><path d="M8 13h8"/>',
    '<path d="M4 20l1-4L16 5l3 3L8 19z"/><path d="M14 7l3 3"/>',
    '<path d="M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3z"/><path d="M5 17a3 3 0 0 1 3-3h11"/>',
    '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/>',
    '<circle cx="12" cy="12" r="6"/><path d="M12 9v3l2 1M9 6l1-3h4l1 3M9 18l1 3h4l1-3"/>',
    '<path d="M4 8l8-4 8 4v8l-8 4-8-4z"/><path d="M4 8l8 4 8-4M12 12v8"/>',
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    cls TEXT NOT NULL DEFAULT '',
    pw_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    building INTEGER NOT NULL DEFAULT 0,
    recovery_hash TEXT NOT NULL DEFAULT '',
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type TEXT NOT NULL CHECK (type IN ('lost', 'found')),
    title TEXT NOT NULL,
    category TEXT NOT NULL,
    colors TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    place TEXT NOT NULL DEFAULT '',
    building INTEGER NOT NULL DEFAULT 0,
    date TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    photo TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS matches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lost_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    found_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    score INTEGER NOT NULL,
    detail TEXT NOT NULL,
    created INTEGER NOT NULL,
    UNIQUE (lost_id, found_id)
);
CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    match_id INTEGER NOT NULL REFERENCES matches(id) ON DELETE CASCADE,
    is_read INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
    starter_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    owner_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    reported INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL,
    UNIQUE (post_id, starter_id)
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conv_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS reset_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    cls TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    created INTEGER NOT NULL,
    done INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conv_id, id);
CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status, type);
CREATE INDEX IF NOT EXISTS idx_notif_user ON notifications(user_id, is_read);
"""

DETAIL_LABELS = [("category", "Категория", 25), ("color", "Цвет", 25), ("text", "Описание", 25),
                 ("brand", "Бренд", 10), ("place", "Место", 10), ("date", "Дата", 5)]


def _load_secret(data_dir):
    path = data_dir / "secret_key"
    if not path.exists():
        path.write_text(secrets.token_hex(32))
        try:
            path.chmod(0o600)
        except OSError:
            pass
    return path.read_text().strip()


def create_app(data_dir=None):
    app = Flask(__name__)
    data = Path(data_dir or os.environ.get("LOSTFOUND_DATA", "data")).resolve()
    (data / "uploads").mkdir(parents=True, exist_ok=True)
    app.config.update(
        DB_PATH=str(data / "lostfound.db"),
        UPLOAD_DIR=data / "uploads",
        MAX_CONTENT_LENGTH=12 * 1024 * 1024,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("HTTPS_ONLY") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(days=30),
    )
    app.secret_key = os.environ.get("SECRET_KEY") or _load_secret(data)

    # ---------- база данных ----------
    def get_db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DB_PATH"])
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_exc):
        db = g.pop("db", None)
        if db is not None:
            db.close()

    conn = sqlite3.connect(app.config["DB_PATH"])
    try:
        conn.executescript(SCHEMA)
        # старая база: добавляем колонки корпуса
        for table, col, ddl in (("users", "building", "INTEGER NOT NULL DEFAULT 0"),
                                ("posts", "building", "INTEGER NOT NULL DEFAULT 0"),
                                ("users", "recovery_hash", "TEXT NOT NULL DEFAULT ''")):
            cols = [r[1] for r in conn.execute("PRAGMA table_info({})".format(table))]
            if col not in cols:
                conn.execute("ALTER TABLE {} ADD COLUMN {} {}".format(table, col, ddl))
        conn.commit()
    finally:
        conn.close()

    # ---------- вспомогательное ----------
    failed = {}  # (ip, username) -> [число ошибок, время блокировки]
    asks = {}  # ip -> времена последних запросов администратору

    def csrf_token():
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]

    @app.before_request
    def load_user():
        g.user = None
        uid = session.get("uid")
        if uid:
            g.user = get_db().execute("SELECT * FROM users WHERE id = ?", (uid,)).fetchone()
            if g.user is None:
                session.clear()
        if request.method == "POST":
            sent = request.form.get("csrf") or request.headers.get("X-CSRF-Token", "")
            if not sent or not secrets.compare_digest(sent, session.get("csrf", "")):
                abort(400, "Страница устарела. Обновите её и попробуйте снова.")

    @app.after_request
    def security_headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        if resp.mimetype == "text/html":
            resp.headers["Cache-Control"] = "no-store"  # страницы с личными данными не кешируем
        return resp

    def login_required(view):
        @wraps(view)
        def wrapper(*a, **kw):
            if g.user is None:
                return redirect(url_for("login", next=request.path))
            return view(*a, **kw)
        return wrapper

    def unread_count():
        if g.user is None:
            return 0
        return get_db().execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0", (g.user["id"],)
        ).fetchone()[0]

    def unread_messages():
        if g.user is None:
            return 0
        uid = g.user["id"]
        return get_db().execute(
            """SELECT COUNT(*) FROM messages m JOIN conversations c ON c.id = m.conv_id
               WHERE (c.starter_id = ? OR c.owner_id = ?) AND m.sender_id != ? AND m.is_read = 0""",
            (uid, uid, uid)).fetchone()[0]

    def report_count():
        if g.user is None or not g.user["is_admin"]:
            return 0
        return get_db().execute("SELECT COUNT(*) FROM conversations WHERE reported = 1").fetchone()[0]

    def reset_count():
        if g.user is None or not g.user["is_admin"]:
            return 0
        return get_db().execute("SELECT COUNT(*) FROM reset_requests WHERE done = 0").fetchone()[0]

    def asset_version():
        """Версия стилей и скриптов по времени изменения файла: браузер не держит старый вид."""
        try:
            root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
            return int(max(os.path.getmtime(os.path.join(root, n)) for n in ("style.css", "app.js")))
        except OSError:
            return 0

    @app.context_processor
    def inject():
        return {"me": g.user, "csrf_token": csrf_token, "unread": unread_count(),
                "unread_msgs": unread_messages(), "reports": report_count(), "resets": reset_count(),
                "site_name": os.environ.get("SITE_NAME", "ReFind"), "asset_v": asset_version(),
                "today": date.today().isoformat(),
                "CATEGORIES": CATEGORIES, "COLORS": COLORS, "PLACES": PLACES, "BUILDINGS": BUILDINGS,
                "THRESHOLD": THRESHOLD, "HIGH": HIGH}

    @app.template_filter("catidx")
    def catidx(value):
        return CATEGORIES.index(value) if value in CATEGORIES else len(CATEGORIES) - 1

    @app.template_filter("caticon")
    def caticon(value):
        """Значок категории: SVG из констант в коде, не из ввода пользователя."""
        inner = CAT_ICONS[catidx(value)]
        return Markup('<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
                      'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round">' + inner + '</svg>')

    @app.template_filter("initials")
    def initials(value):
        parts = (value or "").replace(".", " ").split()
        return "".join(p[0] for p in parts[:2]).upper() or "?"

    @app.template_filter("colorlist")
    def colorlist(value):
        return [c for c in (value or "").split(",") if c in COLORS]

    @app.template_filter("shortdate")
    def shortdate(value):
        try:
            d = date.fromisoformat(value)
        except (TypeError, ValueError):
            return ""
        return "сегодня" if d == date.today() else d.strftime("%d.%m")

    tz = timezone(timedelta(hours=int(os.environ.get("TZ_OFFSET", "3"))))  # по умолчанию Москва

    @app.template_filter("when")
    def when(ts):
        d = datetime.fromtimestamp(int(ts or 0), tz)
        return d.strftime("%H:%M") if d.date() == datetime.now(tz).date() else d.strftime("%d.%m %H:%M")

    @app.template_filter("code")
    def code(post_id):
        return "№ {:04d}".format(int(post_id))

    def clean(value, limit):
        return " ".join((value or "").split())[:limit]

    def save_photo(file):
        """Сжимает фото, убирает метаданные (в том числе GPS) и сохраняет как JPEG."""
        if not file or not file.filename:
            return ""
        if Image is None:
            raise ValueError("Загрузка фото на этом сервере выключена.")
        try:
            img = Image.open(file.stream)
            img = ImageOps.exif_transpose(img)
            img = img.convert("RGB")
        except Exception:
            raise ValueError("Не удалось прочитать фото. Выберите файл JPG или PNG.")
        img.thumbnail((1024, 1024))
        name = uuid.uuid4().hex + ".jpg"
        img.save(app.config["UPLOAD_DIR"] / name, "JPEG", quality=80, optimize=True)
        return name

    def delete_photo(name):
        if name:
            try:
                (app.config["UPLOAD_DIR"] / name).unlink()
            except OSError:
                pass

    def find_matches(db, post):
        """Сравнивает новое объявление с открытыми объявлениями других людей
        и создаёт совпадения и уведомления для обоих авторов."""
        opposite = "found" if post["type"] == "lost" else "lost"
        others = db.execute(
            "SELECT * FROM posts WHERE type = ? AND status = 'open' AND user_id != ?",
            (opposite, post["user_id"])).fetchall()
        created = 0
        for other in others:
            lost, found = (post, other) if post["type"] == "lost" else (other, post)
            sc = score_pair(dict(lost), dict(found))
            if sc["total"] < THRESHOLD:
                continue
            cur = db.execute(
                "INSERT OR IGNORE INTO matches (lost_id, found_id, score, detail, created) VALUES (?,?,?,?,?)",
                (lost["id"], found["id"], sc["total"], json.dumps(sc), int(time.time())))
            if cur.rowcount:
                created += 1
                for uid in (lost["user_id"], found["user_id"]):
                    db.execute("INSERT INTO notifications (user_id, match_id, created) VALUES (?,?,?)",
                               (uid, cur.lastrowid, int(time.time())))
        return created

    def to_building(value):
        try:
            n = int(value)
        except (TypeError, ValueError):
            return 0
        return n if n in BUILDINGS else 0

    @app.route("/building", methods=["POST"])
    @login_required
    def set_building():
        n = to_building(request.form.get("building"))
        if n:
            db = get_db()
            db.execute("UPDATE users SET building = ? WHERE id = ?", (n, g.user["id"]))
            db.commit()
        return redirect(request.referrer or url_for("index"))

    def new_recovery_code():
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # без похожих O/0, I/1
        raw = "".join(secrets.choice(alphabet) for _ in range(12))
        return "-".join(raw[i:i + 4] for i in range(0, 12, 4))

    def norm_code(value):
        return "".join(ch for ch in (value or "").upper() if ch.isalnum())

    def too_many(key):
        tries, until = failed.get(key, [0, 0])
        return until > time.time()

    def count_fail(key):
        tries = failed.get(key, [0, 0])[0] + 1
        failed[key] = [tries, time.time() + 300 if tries >= 5 else 0]

    def set_password_and_code(uid, password):
        """Новый пароль и новый код восстановления; код показывается один раз."""
        code = new_recovery_code()
        db = get_db()
        db.execute("UPDATE users SET pw_hash = ?, recovery_hash = ? WHERE id = ?",
                   (generate_password_hash(password), generate_password_hash(norm_code(code)), uid))
        db.commit()
        session["new_code"] = code

    # ---------- вход и регистрация ----------
    @app.route("/register", methods=["GET", "POST"])
    def register():
        if g.user:
            return redirect(url_for("index"))
        if request.method == "POST":
            username = clean(request.form.get("username"), 30).lower()
            name = clean(request.form.get("name"), 40)
            cls = clean(request.form.get("cls"), 10)
            building = to_building(request.form.get("building"))
            password = request.form.get("password", "")
            error = None
            if not username.replace("_", "").replace(".", "").replace("-", "").isalnum():
                error = "Логин: только буквы, цифры, точка, дефис и подчёркивание."
            elif len(username) < 3:
                error = "Логин должен быть не короче трёх символов."
            elif len(name) < 2:
                error = "Введите имя."
            elif not building:
                error = "Выберите корпус, в котором вы учитесь."
            elif len(password) < 8:
                error = "Пароль должен быть не короче восьми символов."
            if not error:
                db = get_db()
                is_admin = 1 if db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0 else 0
                code = new_recovery_code()
                try:
                    cur = db.execute(
                        "INSERT INTO users (username, name, cls, building, pw_hash, recovery_hash, is_admin, created) VALUES (?,?,?,?,?,?,?,?)",
                        (username, name, cls, building, generate_password_hash(password),
                         generate_password_hash(norm_code(code)), is_admin, int(time.time())))
                    db.commit()
                except sqlite3.IntegrityError:
                    error = "Такой логин уже занят."
                else:
                    session.clear()
                    session.permanent = True
                    session["uid"] = cur.lastrowid
                    session["new_code"] = code
                    return redirect(url_for("recovery_code"))
            flash(error, "error")
        return render_template("register.html")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if g.user:
            return redirect(url_for("index"))
        if request.method == "POST":
            username = clean(request.form.get("username"), 30).lower()
            key = (request.remote_addr, username)
            tries, until = failed.get(key, [0, 0])
            if until > time.time():
                flash("Слишком много неверных попыток. Подождите несколько минут.", "error")
                return render_template("login.html"), 429
            row = get_db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            if row and check_password_hash(row["pw_hash"], request.form.get("password", "")):
                failed.pop(key, None)
                session.clear()
                session.permanent = True
                session["uid"] = row["id"]
                nxt = request.args.get("next", "")
                return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("index"))
            tries += 1
            failed[key] = [tries, time.time() + 300 if tries >= 5 else 0]
            flash("Неверный логин или пароль.", "error")
        return render_template("login.html")

    @app.route("/recovery-code")
    @login_required
    def recovery_code():
        code = session.pop("new_code", None)
        if not code:
            return redirect(url_for("account"))
        return render_template("recovery_code.html", code=code)

    @app.route("/account", methods=["GET", "POST"])
    @login_required
    def account():
        if request.method == "POST":
            action = request.form.get("action")
            key = ("account", request.remote_addr, g.user["id"])
            current = request.form.get("current", "")
            if too_many(key):
                flash("Слишком много неверных попыток. Подождите несколько минут.", "error")
                return render_template("account.html"), 429
            if not check_password_hash(g.user["pw_hash"], current):
                count_fail(key)
                flash("Текущий пароль указан неверно.", "error")
            elif action == "password":
                new, again = request.form.get("new", ""), request.form.get("again", "")
                if len(new) < 8:
                    flash("Новый пароль должен быть не короче восьми символов.", "error")
                elif new != again:
                    flash("Новые пароли не совпадают.", "error")
                else:
                    failed.pop(key, None)
                    set_password_and_code(g.user["id"], new)
                    flash("Пароль изменён. Старый код восстановления больше не действует, вот новый.", "ok")
                    return redirect(url_for("recovery_code"))
            elif action == "code":
                failed.pop(key, None)
                set_password_and_code(g.user["id"], current)
                return redirect(url_for("recovery_code"))
        return render_template("account.html")

    @app.route("/forgot", methods=["GET", "POST"])
    def forgot():
        if g.user:
            return redirect(url_for("account"))
        if request.method == "POST":
            username = clean(request.form.get("username"), 30).lower()
            key = ("forgot", request.remote_addr, username)
            if too_many(key):
                flash("Слишком много неверных попыток. Подождите несколько минут.", "error")
                return render_template("forgot.html"), 429
            new = request.form.get("new", "")
            row = get_db().execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            ok = bool(row and row["recovery_hash"] and check_password_hash(
                row["recovery_hash"], norm_code(request.form.get("code"))))
            if not ok:
                count_fail(key)
                flash("Логин или код восстановления не подходят.", "error")
            elif len(new) < 8:
                flash("Новый пароль должен быть не короче восьми символов.", "error")
            else:
                failed.pop(key, None)
                session.clear()
                session.permanent = True
                session["uid"] = row["id"]
                set_password_and_code(row["id"], new)
                flash("Пароль изменён, вы вошли в аккаунт.", "ok")
                return redirect(url_for("recovery_code"))
        return render_template("forgot.html")

    @app.route("/forgot/ask", methods=["POST"])
    def forgot_ask():
        if g.user:
            return redirect(url_for("account"))
        username = clean(request.form.get("username"), 30).lower()
        name = clean(request.form.get("name"), 40)
        cls = clean(request.form.get("cls"), 10)
        note = clean(request.form.get("note"), 200)
        recent = [t for t in asks.get(request.remote_addr, []) if t > time.time() - 3600]
        if len(recent) >= 3:
            flash("Вы уже отправляли запросы. Попробуйте позже или подождите ответа администратора.", "error")
            return redirect(url_for("forgot"))
        if len(username) < 3 or len(name) < 2:
            flash("Укажите логин и своё имя, чтобы администратор понял, кто вы.", "error")
            return redirect(url_for("forgot"))
        db = get_db()
        asks[request.remote_addr] = recent + [time.time()]
        if not db.execute("SELECT 1 FROM reset_requests WHERE username = ? AND done = 0", (username,)).fetchone():
            db.execute("INSERT INTO reset_requests (username, name, cls, note, created) VALUES (?,?,?,?,?)",
                       (username, name, cls, note, int(time.time())))
            db.commit()
        # Ответ одинаковый для любого логина: так нельзя выяснить, какие логины существуют
        flash("Запрос отправлен администратору. Когда он сбросит пароль, он скажет вам временный пароль в школе.", "ok")
        return redirect(url_for("login"))

    @app.route("/logout", methods=["POST"])
    def logout():
        session.clear()
        return redirect(url_for("login"))

    # ---------- объявления ----------
    @app.route("/")
    @login_required
    def index():
        tab = request.args.get("tab", "all")
        q = clean(request.args.get("q"), 60).lower()
        cat = request.args.get("cat", "")
        bld = to_building(request.args.get("b"))
        db = get_db()
        if tab == "mine":
            rows = db.execute("""SELECT p.*, u.name AS author, u.cls AS author_cls FROM posts p
                                 JOIN users u ON u.id = p.user_id WHERE p.user_id = ?
                                 ORDER BY p.created DESC LIMIT 500""", (g.user["id"],)).fetchall()
        else:
            rows = db.execute("""SELECT p.*, u.name AS author, u.cls AS author_cls FROM posts p
                                 JOIN users u ON u.id = p.user_id WHERE p.status = 'open'
                                 ORDER BY p.created DESC LIMIT 500""").fetchall()
            if tab in ("lost", "found"):
                rows = [r for r in rows if r["type"] == tab]
        if cat:
            rows = [r for r in rows if r["category"] == cat]
        if bld:
            rows = [r for r in rows if r["building"] == bld]
        if q:
            rows = [r for r in rows if q in " ".join(
                [r["title"], r["description"], r["brand"], r["place"], r["category"]]).lower()]
        return render_template("index.html", posts=rows, tab=tab, q=q, cat=cat, bld=bld)

    @app.route("/new", methods=["GET", "POST"])
    @login_required
    def new_post():
        kind = request.args.get("type", "lost")
        if request.method == "POST":
            kind = request.form.get("type", "lost")
            title = clean(request.form.get("title"), 60)
            category = request.form.get("category", "")
            building = to_building(request.form.get("building")) or (g.user["building"] or 0)
            colors = [c for c in request.form.getlist("colors") if c in COLORS][:3]
            try:
                d = date.fromisoformat(request.form.get("date", "")).isoformat()
            except ValueError:
                d = date.today().isoformat()
            error = None
            if kind not in ("lost", "found"):
                error = "Выберите, потеряли вы вещь или нашли."
            elif len(title) < 2:
                error = "Напишите, что это за вещь."
            elif category not in CATEGORIES:
                error = "Выберите категорию, по ней ищутся совпадения."
            photo = ""
            if not error:
                try:
                    photo = save_photo(request.files.get("photo"))
                except ValueError as e:
                    error = str(e)
            if error:
                flash(error, "error")
                return render_template("new.html", kind=kind, form=request.form, chosen=colors)
            db = get_db()
            cur = db.execute(
                """INSERT INTO posts (user_id, type, title, category, colors, brand, place, building, date,
                                      description, photo, created) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (g.user["id"], kind, title, category, ",".join(colors), clean(request.form.get("brand"), 40),
                 clean(request.form.get("place"), 60), building, d, (request.form.get("description") or "").strip()[:400],
                 photo, int(time.time())))
            post = db.execute("SELECT * FROM posts WHERE id = ?", (cur.lastrowid,)).fetchone()
            n = find_matches(db, post)
            db.commit()
            if n:
                flash("Объявление размещено. Уже есть похожие: {}. Загляните во вкладку «Совпадения».".format(n), "ok")
                return redirect(url_for("matches"))
            flash("Объявление размещено. Если появится похожее, придёт уведомление.", "ok")
            return redirect(url_for("index", tab="mine"))
        return render_template("new.html", kind=kind, form={}, chosen=[])

    @app.route("/post/<int:post_id>/close", methods=["POST"])
    @login_required
    def close_post(post_id):
        db = get_db()
        post = db.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None or post["user_id"] != g.user["id"]:
            abort(404)
        db.execute("UPDATE posts SET status = 'closed' WHERE id = ?", (post_id,))
        db.commit()
        flash("Объявление закрыто.", "ok")
        return redirect(request.form.get("back") if (request.form.get("back") or "").startswith("/") else url_for("index", tab="mine"))

    @app.route("/post/<int:post_id>/delete", methods=["POST"])
    @login_required
    def delete_post(post_id):
        db = get_db()
        post = db.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if post is None or (post["user_id"] != g.user["id"] and not g.user["is_admin"]):
            abort(404)
        db.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        db.commit()
        delete_photo(post["photo"])
        flash("Объявление удалено.", "ok")
        return redirect(url_for("index"))

    @app.route("/uploads/<name>")
    @login_required
    def uploads(name):
        return send_from_directory(app.config["UPLOAD_DIR"], name, max_age=86400)

    # ---------- совпадения и уведомления ----------
    @app.route("/matches")
    @login_required
    def matches():
        db = get_db()
        uid = g.user["id"]
        rows = db.execute("""
            SELECT m.id AS match_id, m.score, m.detail, m.created,
                   l.id AS l_id, f.id AS f_id
            FROM matches m
            JOIN posts l ON l.id = m.lost_id
            JOIN posts f ON f.id = m.found_id
            WHERE (l.user_id = ? OR f.user_id = ?) AND l.status = 'open' AND f.status = 'open'
            ORDER BY m.score DESC, m.created DESC""", (uid, uid)).fetchall()
        sql = """SELECT p.*, u.name AS author, u.cls AS author_cls FROM posts p
                 JOIN users u ON u.id = p.user_id WHERE p.id = ?"""
        items = []
        for r in rows:
            lost = db.execute(sql, (r["l_id"],)).fetchone()
            found = db.execute(sql, (r["f_id"],)).fetchone()
            detail = json.loads(r["detail"])
            other = found if lost["user_id"] == uid else lost
            items.append({"score": r["score"], "lost": lost, "found": found, "other": other,
                          "mine": lost if lost["user_id"] == uid else found,
                          "parts": [(label, detail.get(key, 0), mx) for key, label, mx in DETAIL_LABELS]})
        fresh = {r["match_id"] for r in db.execute(
            """SELECT match_id FROM notifications WHERE user_id = ? AND is_read = 0""", (uid,))}
        for it, r in zip(items, rows):
            it["new"] = r["match_id"] in fresh
        db.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (uid,))
        db.commit()
        return render_template("matches.html", items=items)

    @app.route("/api/notifications")
    @login_required
    def api_notifications():
        row = get_db().execute("""
            SELECT n.id, m.score, CASE WHEN l.user_id = ? THEN f.title ELSE l.title END AS title
            FROM notifications n
            JOIN matches m ON m.id = n.match_id
            JOIN posts l ON l.id = m.lost_id
            JOIN posts f ON f.id = m.found_id
            WHERE n.user_id = ? AND n.is_read = 0 ORDER BY n.id DESC LIMIT 1""",
            (g.user["id"], g.user["id"])).fetchone()
        uid = g.user["id"]
        msg = get_db().execute("""
            SELECT m.id, u.name AS sender FROM messages m
            JOIN conversations c ON c.id = m.conv_id JOIN users u ON u.id = m.sender_id
            WHERE (c.starter_id = ? OR c.owner_id = ?) AND m.sender_id != ? AND m.is_read = 0
            ORDER BY m.id DESC LIMIT 1""", (uid, uid, uid)).fetchone()
        return jsonify({"unread": unread_count(), "latest": dict(row) if row else None,
                        "unread_messages": unread_messages(), "latest_message": dict(msg) if msg else None})

    # ---------- сообщения ----------
    def clean_body(value):
        text = (value or "").replace("\r\n", "\n").replace("\r", "\n")
        text = "\n".join(line.rstrip() for line in text.strip().split("\n"))
        return re.sub(r"\n{3,}", "\n\n", text)[:500].strip()

    def message_error(db, body):
        if not body:
            return "Напишите сообщение."
        sent = db.execute("SELECT COUNT(*) FROM messages WHERE sender_id = ? AND created > ?",
                          (g.user["id"], int(time.time()) - 600)).fetchone()[0]
        if sent >= 20:
            return "Слишком много сообщений. Подождите несколько минут."
        return None

    def add_message(db, conv_id, body):
        db.execute("INSERT INTO messages (conv_id, sender_id, body, created) VALUES (?,?,?,?)",
                   (conv_id, g.user["id"], body, int(time.time())))

    def get_conv(db, conv_id):
        conv = db.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()
        if conv is None or g.user["id"] not in (conv["starter_id"], conv["owner_id"]):
            abort(404)
        return conv

    @app.route("/post/<int:post_id>/write", methods=["GET", "POST"])
    @login_required
    def write(post_id):
        db = get_db()
        post = db.execute("""SELECT p.*, u.name AS author, u.cls AS author_cls FROM posts p
                             JOIN users u ON u.id = p.user_id WHERE p.id = ?""", (post_id,)).fetchone()
        if post is None or post["user_id"] == g.user["id"]:
            abort(404)
        conv = db.execute("SELECT id FROM conversations WHERE post_id = ? AND starter_id = ?",
                          (post_id, g.user["id"])).fetchone()
        if conv:
            return redirect(url_for("chat", conv_id=conv["id"]))
        if post["status"] != "open":
            flash("Это объявление уже закрыто.", "error")
            return redirect(url_for("index"))
        if request.method == "POST":
            body = clean_body(request.form.get("body"))
            error = message_error(db, body)
            if error:
                flash(error, "error")
            else:
                try:
                    cur = db.execute(
                        "INSERT INTO conversations (post_id, starter_id, owner_id, created) VALUES (?,?,?,?)",
                        (post_id, g.user["id"], post["user_id"], int(time.time())))
                    add_message(db, cur.lastrowid, body)
                    db.commit()
                    return redirect(url_for("chat", conv_id=cur.lastrowid))
                except sqlite3.IntegrityError:
                    db.rollback()
                    conv = db.execute("SELECT id FROM conversations WHERE post_id = ? AND starter_id = ?",
                                      (post_id, g.user["id"])).fetchone()
                    return redirect(url_for("chat", conv_id=conv["id"]))
        return render_template("write.html", post=post)

    @app.route("/chat/<int:conv_id>")
    @login_required
    def chat(conv_id):
        db = get_db()
        conv = get_conv(db, conv_id)
        me_id = g.user["id"]
        other_id = conv["owner_id"] if conv["starter_id"] == me_id else conv["starter_id"]
        other = db.execute("SELECT name, cls FROM users WHERE id = ?", (other_id,)).fetchone()
        post = db.execute("SELECT * FROM posts WHERE id = ?", (conv["post_id"],)).fetchone()
        msgs = db.execute("""SELECT * FROM (SELECT * FROM messages WHERE conv_id = ? ORDER BY id DESC LIMIT 200)
                             ORDER BY id""", (conv_id,)).fetchall()
        db.execute("UPDATE messages SET is_read = 1 WHERE conv_id = ? AND sender_id != ?", (conv_id, me_id))
        db.commit()
        return render_template("chat.html", conv=conv, other=other, post=post, msgs=msgs)

    @app.route("/chat/<int:conv_id>/send", methods=["POST"])
    @login_required
    def send(conv_id):
        db = get_db()
        conv = get_conv(db, conv_id)
        body = clean_body(request.form.get("body"))
        error = message_error(db, body)
        if error:
            flash(error, "error")
        else:
            add_message(db, conv["id"], body)
            db.commit()
        return redirect(url_for("chat", conv_id=conv_id))

    @app.route("/chat/<int:conv_id>/report", methods=["POST"])
    @login_required
    def report_chat(conv_id):
        db = get_db()
        get_conv(db, conv_id)
        db.execute("UPDATE conversations SET reported = 1 WHERE id = ?", (conv_id,))
        db.commit()
        flash("Спасибо. Администратор посмотрит этот чат.", "ok")
        return redirect(url_for("chat", conv_id=conv_id))

    @app.route("/messages")
    @login_required
    def messages():
        uid = g.user["id"]
        convs = get_db().execute("""
            SELECT c.id, p.title, p.type, u.name AS other_name, u.cls AS other_cls,
                   (SELECT body FROM messages m WHERE m.conv_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_body,
                   (SELECT created FROM messages m WHERE m.conv_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_at,
                   (SELECT COUNT(*) FROM messages m WHERE m.conv_id = c.id AND m.sender_id != ? AND m.is_read = 0) AS unread
            FROM conversations c
            JOIN posts p ON p.id = c.post_id
            JOIN users u ON u.id = CASE WHEN c.starter_id = ? THEN c.owner_id ELSE c.starter_id END
            WHERE c.starter_id = ? OR c.owner_id = ?
            ORDER BY last_at DESC""", (uid, uid, uid, uid)).fetchall()
        return render_template("messages.html", convs=convs)

    # ---------- жалобы (только администратор) ----------
    def admin_only():
        if g.user is None or not g.user["is_admin"]:
            abort(404)

    @app.route("/admin/reports")
    @login_required
    def admin_reports():
        admin_only()
        db = get_db()
        rows = db.execute("""
            SELECT c.id, c.post_id, p.title, s.name AS starter_name, o.name AS owner_name
            FROM conversations c JOIN posts p ON p.id = c.post_id
            JOIN users s ON s.id = c.starter_id JOIN users o ON o.id = c.owner_id
            WHERE c.reported = 1 ORDER BY c.created DESC""").fetchall()
        reports = []
        for r in rows:
            item = dict(r)
            item["msgs"] = db.execute("""SELECT m.body, m.created, u.name AS sender_name FROM messages m
                                         JOIN users u ON u.id = m.sender_id WHERE m.conv_id = ? ORDER BY m.id""",
                                      (r["id"],)).fetchall()
            reports.append(item)
        return render_template("admin.html", reports=reports)

    @app.route("/admin/chat/<int:conv_id>/dismiss", methods=["POST"])
    @login_required
    def admin_dismiss(conv_id):
        admin_only()
        get_db().execute("UPDATE conversations SET reported = 0 WHERE id = ?", (conv_id,))
        get_db().commit()
        return redirect(url_for("admin_reports"))

    @app.route("/admin/chat/<int:conv_id>/delete", methods=["POST"])
    @login_required
    def admin_delete_chat(conv_id):
        admin_only()
        get_db().execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        get_db().commit()
        flash("Чат удалён.", "ok")
        return redirect(url_for("admin_reports"))

    @app.route("/admin/resets")
    @login_required
    def admin_resets():
        admin_only()
        db = get_db()
        rows = db.execute("""
            SELECT r.*, u.name AS acc_name, u.cls AS acc_cls, u.id AS acc_id
            FROM reset_requests r LEFT JOIN users u ON u.username = r.username
            WHERE r.done = 0 ORDER BY r.created DESC""").fetchall()
        return render_template("resets.html", rows=rows)

    @app.route("/admin/resets/<int:rid>/reset", methods=["POST"])
    @login_required
    def admin_reset_password(rid):
        admin_only()
        db = get_db()
        req = db.execute("SELECT * FROM reset_requests WHERE id = ? AND done = 0", (rid,)).fetchone()
        if not req:
            abort(404)
        user = db.execute("SELECT id FROM users WHERE username = ?", (req["username"],)).fetchone()
        if not user:
            flash("Аккаунта с таким логином нет. Запрос можно только закрыть.", "error")
            return redirect(url_for("admin_resets"))
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
        temp = "".join(secrets.choice(alphabet) for _ in range(8))
        db.execute("UPDATE users SET pw_hash = ?, recovery_hash = '' WHERE id = ?", (generate_password_hash(temp), user["id"]))
        db.execute("UPDATE reset_requests SET done = 1 WHERE id = ?", (rid,))
        db.commit()
        flash("Временный пароль для «{}»: {}. Скажите его человеку лично. Он сможет сменить пароль в профиле.".format(req["username"], temp), "ok")
        return redirect(url_for("admin_resets"))

    @app.route("/admin/resets/<int:rid>/close", methods=["POST"])
    @login_required
    def admin_close_reset(rid):
        admin_only()
        get_db().execute("UPDATE reset_requests SET done = 1 WHERE id = ?", (rid,))
        get_db().commit()
        return redirect(url_for("admin_resets"))

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error_page(e):
        msg = {413: "Файл слишком большой. Максимум 12 МБ.", 404: "Страница не найдена."}.get(
            e.code, getattr(e, "description", "Ошибка запроса."))
        return render_template("error.html", message=msg), e.code

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "5000")),
            debug=os.environ.get("FLASK_DEBUG") == "1")
