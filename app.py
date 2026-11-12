import os
import re
import json
import sqlite3
import secrets
import hashlib
import logging
from datetime import datetime
from functools import wraps
from urllib.parse import urlencode

import requests
from flask import (
    Flask, request, redirect, url_for, render_template_string,
    g, make_response, abort,
)
from werkzeug.security import generate_password_hash, check_password_hash

logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
log = logging.getLogger("stats_tracker")

FACEIT_API_KEY = os.environ.get("FACEIT_API_KEY")

DB_PATH = os.path.join(os.path.dirname(__file__), "app.db")

app = Flask(__name__)
app.secret_key = "dev-secret-key-change-me"


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db(path=DB_PATH):
    db = sqlite3.connect(path)
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
            token TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS tracked_players (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id INTEGER NOT NULL,
            nickname TEXT NOT NULL,
            faceit_elo INTEGER,
            faceit_level INTEGER,
            cs_rating REAL,
            cs_kd REAL,
            note TEXT DEFAULT '',
            created_at TEXT NOT NULL
        );
        """
    )
    for stmt in (
        "ALTER TABLE users ADD COLUMN steam_id TEXT",
        "ALTER TABLE tracked_players ADD COLUMN faceit_source TEXT DEFAULT 'mock'",
        "ALTER TABLE tracked_players ADD COLUMN cs_source TEXT DEFAULT 'mock'",
    ):
        try:
            db.execute(stmt)
        except sqlite3.OperationalError:
            pass
    db.commit()
    db.close()


def current_user():
    token = request.cookies.get("auth_token")
    if not token:
        return None
    db = get_db()
    return db.execute(
        "SELECT users.id, users.username, users.steam_id FROM sessions "
        "JOIN users ON users.id = sessions.user_id "
        "WHERE sessions.token = ?",
        (token,),
    ).fetchone()


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_user() is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


# тут собираются данные для сайта (статистика игрока)
FACEIT_API_URL = "https://open.faceit.com/data/v4/players"
_FACEIT_PROFILE_URL = "https://www.faceit.com/en/players/{nickname}"
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.DOTALL)
_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

#это просто генерация данных, если не получилось взять статистику с настоящего сайта
def _mock_faceit_stats(nickname: str) -> dict:
    h = int(hashlib.sha256(nickname.encode()).hexdigest(), 16)
    return {"elo": 800 + (h % 1800), "level": 1 + (h % 10), "source": "mock"}


def _deep_find_numbers(obj, keys, found=None):
    if found is None:
        found = {}
    if len(found) == len(keys):
        return found
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in keys and k not in found and isinstance(v, (int, float)) and not isinstance(v, bool):
                found[k] = v
            else:
                _deep_find_numbers(v, keys, found)
    elif isinstance(obj, list):
        for item in obj:
            _deep_find_numbers(item, keys, found)
    return found


def _scrape_faceit_stats(nickname: str):
    url = _FACEIT_PROFILE_URL.format(nickname=nickname)
    try:
        resp = requests.get(url, headers=_BROWSER_HEADERS, timeout=8)
    except requests.RequestException as e:
        log.warning("scrape: сетевая ошибка на %s (%s)", url, e)
        return None
    if resp.status_code != 200:
        log.warning("scrape: HTTP %s для '%s'", resp.status_code, nickname)
        return None
    m = _NEXT_DATA_RE.search(resp.text)
    if not m:
        log.warning("scrape: __NEXT_DATA__ не найден в ответе (%d байт)", len(resp.text))
        return None
    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError:
        log.warning("scrape: __NEXT_DATA__ нашёлся, но это не валидный JSON")
        return None
    found = _deep_find_numbers(data, {"faceit_elo", "skill_level"})
    if "faceit_elo" not in found:
        log.warning("scrape: нужных полей faceit_elo/skill_level в JSON нет")
        return None
    log.info("scrape: получены реальные данные для '%s' без API-ключа", nickname)
    return {"elo": found.get("faceit_elo", 0), "level": found.get("skill_level", 0), "source": "scrape"}


def _fetch_faceit_via_api(nickname: str):
    if not FACEIT_API_KEY:
        log.info("official API: ключ не задан")
        return None
    try:
        resp = requests.get(
            FACEIT_API_URL,
            params={"nickname": nickname},
            headers={"Authorization": f"Bearer {FACEIT_API_KEY}"},
            timeout=5,
        )
    except requests.RequestException as e:
        log.warning("official API: сетевая ошибка (%s)", e)
        return None

    if resp.status_code == 200:
        data = resp.json()
        games = data.get("games", {})
        game_data = games.get("cs2") or games.get("csgo") or {}
        if not game_data:
            log.warning("official API: у '%s' нет cs2/csgo в профиле", nickname)
            return None
        return {"elo": game_data.get("faceit_elo", 0), "level": game_data.get("skill_level", 0), "source": "api"}
    if resp.status_code == 401:
        log.warning("official API: HTTP 401 — ключ не принят (скорее всего client-side вместо server-side)")
    elif resp.status_code == 403:
        log.warning("official API: HTTP 403 — Data API не включён для приложения")
    elif resp.status_code == 404:
        log.info("official API: игрок '%s' не найден", nickname)
    elif resp.status_code == 429:
        log.warning("official API: HTTP 429 — превышен лимит запросов")
    else:
        log.warning("official API: неожиданный HTTP %s: %s", resp.status_code, resp.text[:300])
    return None


def get_faceit_stats(nickname: str) -> dict:
    return (
        _scrape_faceit_stats(nickname)
        or _fetch_faceit_via_api(nickname)
        or _mock_faceit_stats(nickname)
    )


def get_csgo_stats(identifier: str) -> dict:
    """Всегда заглушка — у csstats.gg нет официального API (см. README)."""
    h = int(hashlib.sha256(("csstats:" + identifier).encode()).hexdigest(), 16)
    return {
        "rating": round(0.7 + (h % 100) / 100, 2),
        "kd": round(0.6 + (h % 150) / 100, 2),
        "source": "mock",
    }


# Вход с помощью аккаунта Steam
STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"
STEAM_ID_RE = re.compile(r"^https://steamcommunity\.com/openid/id/(\d+)$")


def steam_login_url(return_to: str, realm: str) -> str:
    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": return_to,
        "openid.realm": realm,
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return f"{STEAM_OPENID_URL}?{urlencode(params)}"


def verify_steam_callback(args: dict):
    if args.get("openid.mode") != "id_res":
        return None
    claimed_id = args.get("openid.claimed_id", "")
    if claimed_id != args.get("openid.identity", ""):
        return None
    match = STEAM_ID_RE.match(claimed_id)
    if not match:
        return None
    verify_params = dict(args)
    verify_params["openid.mode"] = "check_authentication"
    try:
        resp = requests.post(STEAM_OPENID_URL, data=verify_params, timeout=5)
    except requests.RequestException:
        return None
    if "is_valid:true" not in resp.text:
        return None
    return match.group(1)



PAGE_HEAD = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stats Tracker</title>
<style>
:root {
  --bg: #0e0f13; --bg-elevated: #15161d; --bg-card: #1b1d26; --border: #272a35;
  --text: #e9eaee; --text-muted: #8d8f9c; --accent: #ff5c33; --accent-2: #66c0f4;
  --good: #3ddc84; --warn: #ffb93d; --radius: 10px;
}
* { box-sizing: border-box; }
body { font-family: -apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
  background: var(--bg); color: var(--text); max-width: 880px; margin: 0 auto; padding: 0 20px 60px; }
header { display: flex; align-items: center; justify-content: space-between; padding: 22px 0;
  border-bottom: 1px solid var(--border); margin-bottom: 28px; }
.brand { font-weight: 700; font-size: 1.25rem; letter-spacing: -0.02em; }
.brand span { color: var(--accent); }
nav a { color: var(--text-muted); text-decoration: none; margin-left: 18px; font-size: 0.92rem; }
nav a:hover { color: var(--text); }
h1 { font-size: 1.6rem; margin-bottom: 4px; }
.muted { color: var(--text-muted); font-size: 0.9rem; }
.card { background: var(--bg-card); border: 1px solid var(--border); border-radius: var(--radius);
  padding: 20px; margin-top: 18px; }
table { border-collapse: collapse; width: 100%; margin-top: 4px; }
th, td { padding: 11px 12px; text-align: left; border-bottom: 1px solid var(--border); }
th { color: var(--text-muted); font-weight: 600; font-size: 0.8rem; text-transform: uppercase; }
tr:last-child td { border-bottom: none; }
a.row-link { color: var(--text); text-decoration: none; font-weight: 500; }
a.row-link:hover { color: var(--accent); }
input, textarea { width: 100%; background: var(--bg-elevated); border: 1px solid var(--border);
  color: var(--text); border-radius: 8px; padding: 10px 12px; font: inherit; margin: 6px 0 14px; }
input:focus, textarea:focus { outline: none; border-color: var(--accent); }
.btn { display: inline-flex; align-items: center; gap: 8px; background: var(--accent); color: #140800;
  border: none; border-radius: 8px; padding: 10px 16px; font-weight: 600; font-size: 0.92rem;
  cursor: pointer; text-decoration: none; }
.btn.steam { background: var(--accent-2); color: #0a1620; }
.btn.ghost { background: transparent; border: 1px solid var(--border); color: var(--text); }
.badge { display: inline-block; font-size: 0.72rem; font-weight: 700; padding: 2px 8px;
  border-radius: 999px; letter-spacing: .03em; }
.badge.real { background: rgba(61,220,132,0.15); color: var(--good); }
.badge.mock { background: rgba(255,185,61,0.15); color: var(--warn); }
.elo { color: var(--accent); font-weight: 700; }
.error { color: #ff6464; background: rgba(255,100,100,0.08); border: 1px solid rgba(255,100,100,0.3);
  padding: 10px 14px; border-radius: 8px; margin-bottom: 14px; }
form.inline { display: flex; gap: 10px; align-items: flex-start; }
form.inline input { margin: 0; }
</style>
</head>
<body>
<header>
  <div class="brand">Stats<span>Tracker</span></div>
  <nav>
    <a href="{{ url_for('leaderboard') }}">Лидерборд</a>
    {% if user %}
      <a href="{{ url_for('dashboard') }}">Мои игроки</a>
      <a href="{{ url_for('logout') }}">Выйти ({{ user['username'] }})</a>
    {% else %}
      <a href="{{ url_for('login') }}">Войти</a>
      <a href="{{ url_for('register') }}">Регистрация</a>
    {% endif %}
  </nav>
</header>
"""

PAGE_FOOT = "</body></html>"

LOGIN_CONTENT = """
<h1>Вход</h1>
<div class="card" style="max-width:360px">
  {% if error %}<p class="error">{{ error }}</p>{% endif %}
  <form method="post">
    <input name="username" placeholder="Логин" required>
    <input name="password" type="password" placeholder="Пароль" required>
    <button class="btn" type="submit" style="width:100%">Войти</button>
  </form>
  <hr style="border-color: var(--border); margin: 18px 0;">
  <a class="btn steam" href="{{ url_for('steam_login') }}" style="width:100%; justify-content:center;">Войти через Steam</a>
  <p class="muted" style="margin-top:14px;">Нет аккаунта? <a href="{{ url_for('register') }}" style="color:var(--accent)">Регистрация</a></p>
</div>
"""

REGISTER_CONTENT = """
<h1>Регистрация</h1>
<div class="card" style="max-width:360px">
  {% if error %}<p class="error">{{ error }}</p>{% endif %}
  <form method="post">
    <input name="username" placeholder="Логин" required>
    <input name="password" type="password" placeholder="Пароль" required>
    <button class="btn" type="submit" style="width:100%">Создать аккаунт</button>
  </form>
</div>
"""

DASHBOARD_CONTENT = """
<h1>Мои игроки</h1>
<p class="muted">
  {% if user['steam_id'] %}Steam привязан &middot; <span style="color:var(--accent-2)">{{ user['steam_id'] }}</span>
  {% else %}Steam не привязан &middot; <a href="{{ url_for('steam_login') }}" style="color:var(--accent-2)">привязать</a>{% endif %}
</p>
<div class="card">
  <form class="inline" method="post" action="{{ url_for('track') }}">
    <input name="nickname" placeholder="FACEIT ник" required>
    <button class="btn" type="submit">Добавить</button>
  </form>
</div>
<div class="card">
  <table>
    <tr><th>Ник</th><th>FACEIT</th><th>CS Rating</th><th></th></tr>
    {% for p in players %}
    <tr>
      <td>{{ p['nickname'] }}</td>
      <td><span class="elo">{{ p['faceit_elo'] }}</span> elo
        <span class="badge {{ 'mock' if p['faceit_source']=='mock' else 'real' }}">{{ p['faceit_source']|upper }}</span></td>
      <td>{{ p['cs_rating'] }}
        <span class="badge {{ 'mock' if p['cs_source']=='mock' else 'real' }}">{{ p['cs_source']|upper }}</span></td>
      <td><a class="row-link" href="{{ url_for('player_detail', player_id=p['id']) }}">Открыть →</a></td>
    </tr>
    {% else %}
    <tr><td colspan="4" class="muted">Пока никто не добавлен.</td></tr>
    {% endfor %}
  </table>
</div>
"""

PLAYER_CONTENT = """
<h1>{{ player['nickname'] }}</h1>
<p class="muted">id={{ player['id'] }}</p>
<div class="card">
  <p>FACEIT: <span class="elo">{{ player['faceit_elo'] }}</span> elo, уровень {{ player['faceit_level'] }}
    <span class="badge {{ 'mock' if player['faceit_source']=='mock' else 'real' }}">{{ player['faceit_source']|upper }}</span></p>
  <p>CS Rating: {{ player['cs_rating'] }}, K/D: {{ player['cs_kd'] }}
    <span class="badge {{ 'mock' if player['cs_source']=='mock' else 'real' }}">{{ player['cs_source']|upper }}</span></p>
</div>
<div class="card">
  <h3 style="margin-top:0">Заметка</h3>
  <p>{{ player['note'] }}</p>
  <form method="post" action="{{ url_for('update_note', player_id=player['id']) }}">
    <textarea name="note" rows="3">{{ player['note'] }}</textarea>
    <button class="btn" type="submit">Сохранить заметку</button>
  </form>
</div>
"""

# уязвимость 3: stored XSS. |safe отключает экранирование Jinja2, поэтому поле note на лидерборде выводится как HTML — туда можно вставить <script>.
LEADERBOARD_CONTENT = """
<h1>Лидерборд</h1>
<p class="muted">Все отслеживаемые игроки, по ELO.</p>
<div class="card">
  <form class="inline" method="get">
    <input name="q" value="{{ q }}" placeholder="Поиск по нику">
    <button class="btn ghost" type="submit">Искать</button>
  </form>
</div>
<div class="card">
  <table>
    <tr><th>Ник</th><th>FACEIT ELO</th><th>CS Rating</th><th>Заметка</th></tr>
    {% for r in rows %}
    <tr>
      <td>{{ r['nickname'] }}</td>
      <td class="elo">{{ r['faceit_elo'] }}</td>
      <td>{{ r['cs_rating'] }}</td>
      <td>{{ r['note']|safe }}</td>
    </tr>
    {% else %}
    <tr><td colspan="4" class="muted">Пусто.</td></tr>
    {% endfor %}
  </table>
</div>
"""


def render_page(content_template, **ctx):
    ctx.setdefault("user", current_user())
    return render_template_string(PAGE_HEAD + content_template + PAGE_FOOT, **ctx)



@app.route("/")
def index():
    return redirect(url_for("dashboard") if current_user() else url_for("leaderboard"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        db = get_db()
        if db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone():
            return render_page(REGISTER_CONTENT, error="Пользователь уже существует")
        db.execute(
            "INSERT INTO users (username, password_hash) VALUES (?, ?)",
            (username, generate_password_hash(password)),
        )
        db.commit()
        return redirect(url_for("login"))
    return render_page(REGISTER_CONTENT)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form["username"].strip()
        password = request.form["password"]
        db = get_db()
        row = db.execute("SELECT id, password_hash FROM users WHERE username = ?", (username,)).fetchone()
        if row is None or not check_password_hash(row["password_hash"], password):
            return render_page(LOGIN_CONTENT, error="Неверный логин или пароль")

        token = secrets.token_hex(16)
        db.execute(
            "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
            (token, row["id"], datetime.utcnow().isoformat()),
        )
        db.commit()
        resp = make_response(redirect(url_for("dashboard")))
        # нет https для cookie чтобы реализовать уязвимость
        resp.set_cookie("auth_token", token)
        return resp
    return render_page(LOGIN_CONTENT)


@app.route("/logout")
def logout():
    token = request.cookies.get("auth_token")
    if token:
        db = get_db()
        db.execute("DELETE FROM sessions WHERE token = ?", (token,))
        db.commit()
    resp = make_response(redirect(url_for("leaderboard")))
    resp.delete_cookie("auth_token")
    return resp


@app.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    db = get_db()
    players = db.execute(
        "SELECT * FROM tracked_players WHERE owner_id = ? ORDER BY id DESC", (user["id"],)
    ).fetchall()
    return render_page(DASHBOARD_CONTENT, user=user, players=players)


@app.route("/track", methods=["POST"])
@login_required
def track():
    user = current_user()
    nickname = request.form["nickname"].strip()
    faceit_stats = get_faceit_stats(nickname)
    cs_stats = get_csgo_stats(nickname)
    db = get_db()
    db.execute(
        "INSERT INTO tracked_players "
        "(owner_id, nickname, faceit_elo, faceit_level, faceit_source, cs_rating, cs_kd, cs_source, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', ?)",
        (
            user["id"], nickname,
            faceit_stats["elo"], faceit_stats["level"], faceit_stats["source"],
            cs_stats["rating"], cs_stats["kd"], cs_stats["source"],
            datetime.utcnow().isoformat(),
        ),
    )
    db.commit()
    return redirect(url_for("dashboard"))


@app.route("/auth/steam")
def steam_login():
    return_to = url_for("steam_callback", _external=True)
    return redirect(steam_login_url(return_to, request.url_root))


@app.route("/auth/steam/callback")
def steam_callback():
    steam_id = verify_steam_callback(request.args.to_dict())
    if steam_id is None:
        abort(400, "Не удалось подтвердить вход через Steam")
    db = get_db()
    row = db.execute("SELECT id FROM users WHERE steam_id = ?", (steam_id,)).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO users (username, password_hash, steam_id) VALUES (?, ?, ?)",
            (f"steam_{steam_id}", generate_password_hash(secrets.token_hex(16)), steam_id),
        )
        db.commit()
        row = db.execute("SELECT id FROM users WHERE steam_id = ?", (steam_id,)).fetchone()
    token = secrets.token_hex(16)
    db.execute(
        "INSERT INTO sessions (token, user_id, created_at) VALUES (?, ?, ?)",
        (token, row["id"], datetime.utcnow().isoformat()),
    )
    db.commit()
    resp = make_response(redirect(url_for("dashboard")))
    resp.set_cookie("auth_token", token)
    return resp


# уязвимость 2: IDOR. Владелец записи не проверяется, поэтому любой может открыть и отредактировать чужой профиль, зная id.
@app.route("/player/<int:player_id>")
def player_detail(player_id):
    db = get_db()
    player = db.execute("SELECT * FROM tracked_players WHERE id = ?", (player_id,)).fetchone()
    if player is None:
        abort(404)
    return render_page(PLAYER_CONTENT, player=player, user=current_user())


@app.route("/player/<int:player_id>/note", methods=["POST"])
def update_note(player_id):
    note = request.form["note"]
    db = get_db()
    db.execute("UPDATE tracked_players SET note = ? WHERE id = ?", (note, player_id))
    db.commit()
    return redirect(url_for("player_detail", player_id=player_id))


#  уязвимость 1: SQL-инъекция. q вставляется в текст запроса через f-string, поэтому в ?q= можно передать произвольный SQL, вплоть до UNION.
@app.route("/leaderboard")
def leaderboard():
    q = request.args.get("q", "")
    db = get_db()
    query = (
        "SELECT nickname, faceit_elo, cs_rating, note FROM tracked_players "
        f"WHERE nickname LIKE '%{q}%' ORDER BY faceit_elo DESC LIMIT 50"
    )
    try:
        rows = db.execute(query).fetchall()
    except sqlite3.OperationalError:
        rows = []
    return render_page(LEADERBOARD_CONTENT, rows=rows, q=q, user=current_user())


if __name__ == "__main__":
    init_db()
    app.run(debug=True, port=5000)
