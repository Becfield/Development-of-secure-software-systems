"""Лабораторная работа 7 — веб-интерфейс к БД «Онлайн-магазин книг».

На основе консольного приложения из практического задания 3 (л/р 3).
Стек: Flask + psycopg 3.

Меры безопасности:
1. Все значения в SQL передаются только через параметры (%s) — защита от SQL-инъекций.
2. Имена таблиц и колонок проверяются по белым спискам (TABLES),
   интерполяция в SQL допускается только для значений из этих белых списков.
3. Передача группы однотипных значений выполняется БЕЗ склейки строк:
   - фильтр по нескольким колонкам  -> список параметров cur.execute(sql, params);
   - UPDATE ... WHERE col IN (...)  -> cur.execute(sql, [upd_val, *values]) с = ANY(%s);
   - массовая INSERT                -> cur.executemany(sql, rows).
4. Все POST-формы защищены CSRF-токеном.
5. Пароль БД хранится только на сервере (CLIENTS, ключ — случайный токен сессии),
   в cookie он не передаётся.
6. Неудачные попытки входа логгируются (время, IP, логин, причина);
   пароли в лог не пишутся, тексты ошибок БД наружу не выдаются.
"""

import json
import math
import os
import secrets
import sys
from datetime import datetime, timedelta
from functools import wraps
from threading import Lock
from time import monotonic

import psycopg
from flask import (
    Flask,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from psycopg.rows import dict_row

# ----------------------------------------------------------------------------
# Белые списки таблиц и колонок (унаследованы из л/р 3)
# ----------------------------------------------------------------------------
TABLES: dict[str, dict] = {
    "authors": {
        "title": "Авторы",
        "columns": {"id": "int", "full_name": "text", "birth_year": "int", "country": "text"},
        "insertable": ["full_name", "birth_year", "country"],
        "updateable": ["full_name", "birth_year", "country"],
    },
    "books": {
        "title": "Книги",
        "columns": {
            "id": "int", "title": "text", "author_id": "int", "genre": "text",
            "price": "number", "stock": "int", "published": "int",
        },
        "insertable": ["title", "author_id", "genre", "price", "stock", "published"],
        "updateable": ["title", "author_id", "genre", "price", "stock", "published"],
    },
    "customers": {
        "title": "Покупатели",
        "columns": {"id": "int", "full_name": "text", "email": "text", "phone": "text", "city": "text"},
        "insertable": ["full_name", "email", "phone", "city"],
        "updateable": ["full_name", "email", "phone", "city"],
    },
    "orders": {
        "title": "Заказы",
        "columns": {"id": "int", "customer_id": "int", "order_date": "datetime", "status": "status"},
        "insertable": ["customer_id", "order_date", "status"],
        "updateable": ["customer_id", "order_date", "status"],
    },
    "order_items": {
        "title": "Позиции заказов",
        "columns": {"id": "int", "order_id": "int", "book_id": "int", "quantity": "int", "unit_price": "number"},
        "insertable": ["order_id", "book_id", "quantity", "unit_price"],
        "updateable": ["order_id", "book_id", "quantity", "unit_price"],
    },
}

ORDER_STATUSES = ["new", "paid", "shipped", "delivered", "cancelled"]

# Колонки, которые можно оставлять пустыми при вставке (у них есть DEFAULT / NULL).
OPTIONAL_COLS = {"birth_year", "country", "genre", "published", "stock", "phone", "city", "order_date"}

SESSION_TTL = timedelta(hours=8)


def allowed_tables() -> list[str]:
    return list(TABLES.keys())


def check_table(table: str) -> str:
    """Разрешает только имена таблиц из белого списка."""
    if table not in TABLES:
        abort(400, description="Недопустимое имя таблицы")
    return table


def check_column(table: str, col: str, allowed: list[str] | None = None) -> str:
    """Разрешает только имена колонок из белого списка."""
    allowed = allowed if allowed is not None else list(TABLES[table]["columns"])
    if col not in allowed:
        abort(400, description="Недопустимое имя колонки")
    return col


# ----------------------------------------------------------------------------
# Логгирование (как в л/р 3: stdout/stderr + файл из LOG_FILE)
# ----------------------------------------------------------------------------
def log(message: str, error: bool = False) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {message}"
    print(line, file=sys.stderr if error else sys.stdout, flush=True)
    log_file = os.getenv("LOG_FILE")
    if log_file:
        try:
            with open(log_file, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        except OSError as exc:
            print(f"[{ts}] Ошибка записи в лог-файл: {exc}", file=sys.stderr, flush=True)


def load_config(filename: str) -> dict:
    with open(filename, "r", encoding="utf-8") as fh:
        return json.load(fh)


CONFIG = load_config(os.getenv("CONFIG_PATH", os.path.join(os.path.dirname(__file__), "config.json")))


def connect(user: str, password: str) -> psycopg.Connection:
    """Устанавливает соединение с PostgreSQL от имени введённого пользователя БД."""
    return psycopg.connect(
        host=CONFIG["host"],
        port=CONFIG["port"],
        dbname=CONFIG["database"],
        user=user,
        password=password,
        connect_timeout=10,
        row_factory=dict_row,
    )


# ----------------------------------------------------------------------------
# Приложение Flask
# ----------------------------------------------------------------------------
app = Flask(__name__)

_secret = os.getenv("SECRET_KEY")
if not _secret:
    _secret = secrets.token_hex(32)
    log("SECRET_KEY не задан в .env — сгенерирован временный ключ (сессии сбросятся при перезапуске)", error=True)
app.secret_key = _secret
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,      # cookie недоступна из JS
    SESSION_COOKIE_SAMESITE="Lax",     # защита от CSRF при переходах извне
    PERMANENT_SESSION_LIFETIME=SESSION_TTL,
)

# Хранилище учётных данных БД ТОЛЬКО на сервере: ключ сессии -> креды.
CLIENTS: dict[str, dict] = {}


def current_client() -> dict | None:
    token = session.get("token")
    if not token or token not in CLIENTS:
        return None
    client = CLIENTS[token]
    if datetime.now() - client["ts"] > SESSION_TTL:
        CLIENTS.pop(token, None)
        session.clear()
        return None
    return client


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if current_client() is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped


def get_conn() -> psycopg.Connection:
    client = current_client()
    if client is None:  # на случай рассинхрона хранилища
        abort(401, description="Сессия недействительна, войдите заново")
    return connect(client["user"], client["password"])


# --- CSRF-защита всех POST-форм ---
@app.before_request
def csrf_protect():
    if request.method == "POST":
        token = session.get("_csrf")
        if not token or request.form.get("_csrf") != token:
            abort(400, description="Недействительный CSRF-токен")


def csrf_token() -> str:
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


@app.context_processor
def inject_globals():
    return {"csrf_token": csrf_token, "table_titles": {t: TABLES[t]["title"] for t in TABLES}}


# ----------------------------------------------------------------------------
# Страница входа
# ----------------------------------------------------------------------------
LOGIN_WINDOW = 300
LOGIN_USER_LIMIT = 5
LOGIN_IP_LIMIT = 20
_attempts: dict[tuple[str, str], list[float]] = {}
_attempt_lock = Lock()
_next_cleanup = 0.0


def reserve_login(user: str, ip: str) -> tuple[int, float]:
    """Учитываем и незавершённые проверки, не удерживая блокировку при работе с БД."""
    global _next_cleanup
    limits = {("ip", ip): LOGIN_IP_LIMIT}
    if user:
        limits[("user", user)] = LOGIN_USER_LIMIT
    with _attempt_lock:
        now = monotonic()
        if now >= _next_cleanup:
            for key, times in list(_attempts.items()):
                if times[-1] <= now:
                    del _attempts[key]
            _next_cleanup = now + 60

        retry = 0
        for key, limit in limits.items():
            times = _attempts.get(key, [])
            while times and times[0] <= now:
                times.pop(0)
            if not times:
                _attempts.pop(key, None)
            elif len(times) >= limit:
                retry = max(retry, math.ceil(times[0] - now))
        if retry:
            return retry, 0
        expires = now + LOGIN_WINDOW
        for key in limits:
            _attempts.setdefault(key, []).append(expires)
        return 0, expires


def record_login_success(user: str, ip: str, expires: float) -> None:
    with _attempt_lock:
        # Сохраняем более поздние попытки и ошибки других пользователей с этого IP.
        for key in (("user", user), ("ip", ip)):
            times = _attempts.get(key, [])
            if key[0] == "user":
                times[:] = [t for t in times if t > expires]
            elif expires in times:
                times.remove(expires)
            if not times:
                _attempts.pop(key, None)


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        ip = request.remote_addr or "?"
        retry, expires = reserve_login(user, ip)
        if retry:
            log(f"НЕУДАЧНЫЙ ВХОД: пользователь={user[:64]!r}, ip={ip}, причина=превышен лимит попыток", error=True)
            flash(f"Слишком много попыток входа. Повторите через {retry} сек.", "error")
            return render_template("login.html"), 429, {"Retry-After": str(retry)}

        if not user or not password:
            log(f"НЕУДАЧНЫЙ ВХОД: пользователь={user!r}, ip={ip}, причина=пустой логин или пароль", error=True)
            flash("Введите логин и пароль.", "error")
            return render_template("login.html"), 401

        try:
            conn = connect(user, password)
            conn.close()
        except psycopg.Error as exc:
            reason = "неверный логин или пароль" if "password authentication failed" in str(exc) else "БД недоступна"
            log(f"НЕУДАЧНЫЙ ВХОД: пользователь={user!r}, ip={ip}, причина={reason}", error=True)
            flash("Неверный логин или пароль (либо БД недоступна).", "error")
            return render_template("login.html"), 401

        record_login_success(user, ip, expires)
        token = secrets.token_urlsafe(32)
        session.clear()
        session["token"] = token
        session.permanent = True
        CLIENTS[token] = {"user": user, "password": password, "ts": datetime.now()}
        log(f"Успешный вход: пользователь={user!r}, ip={ip}")
        return redirect(url_for("main"))

    return render_template("login.html")


@app.route("/logout")
def logout():
    client = current_client()
    if client:
        CLIENTS.pop(session["token"], None)
        log(f"Пользователь {client['user']!r} завершил сеанс.")
    session.clear()
    return redirect(url_for("login"))


# ----------------------------------------------------------------------------
# Главная страница
# ----------------------------------------------------------------------------
@app.route("/")
@login_required
def main():
    client = current_client()
    return render_template("main.html", db_user=client["user"])


# ----------------------------------------------------------------------------
# Страница просмотра таблиц (с фильтрами, в т.ч. по нескольким колонкам)
# ----------------------------------------------------------------------------
@app.route("/view")
@login_required
def view():
    table = request.args.get("table", "")
    rows = None
    error = None
    applied_filters: list[tuple[str, str]] = []

    if table:
        check_table(table)
        # Группа однотипных значений: пары (колонка, значение) из формы.
        fcols = request.args.getlist("filter_col")
        fvals = request.args.getlist("filter_val")
        where_parts: list[str] = []
        params: list[str] = []
        for col, val in zip(fcols, fvals):
            val = val.strip()
            if not val:
                continue
            check_column(table, col)          # имя колонки — только из белого списка
            where_parts.append(f"{col} = %s")  # имя из белого списка, значение — параметром
            params.append(val)
            applied_filters.append((col, val))

        sql = f"SELECT * FROM {table}"
        if where_parts:
            sql += " WHERE " + " AND ".join(where_parts)
        sql += " ORDER BY id"

        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(sql, params)  # все значения передаются параметрами
                rows = cur.fetchall()
            log(f"Просмотр «{table}» ({len(applied_filters)} фильтров): получено {len(rows)} строк")
        except psycopg.Error as exc:
            log(f"Ошибка при чтении таблицы «{table}»: {exc}", error=True)
            error = "Не удалось выполнить запрос. Подробности — в логах."

    return render_template(
        "view.html",
        table=table,
        columns=list(TABLES[table]["columns"]) if table else [],
        rows=rows,
        error=error,
        applied_filters=applied_filters,
    )


# ----------------------------------------------------------------------------
# Страницы добавления
# ----------------------------------------------------------------------------
def form_fields(table: str, cols: list[str]) -> list[dict]:
    """Описания полей формы для колонок (тип input, обязательность)."""
    fields = []
    for col in cols:
        ctype = TABLES[table]["columns"][col]
        field = {"name": col, "required": col not in OPTIONAL_COLS}
        if col == "status":
            field["type"] = "select"
            field["choices"] = ORDER_STATUSES
        elif col == "order_date":
            field["type"] = "datetime-local"
        elif ctype in ("int", "number"):
            field["type"] = "number"
            field["step"] = "0.01" if ctype == "number" else None
        else:
            field["type"] = "text"
        fields.append(field)
    return fields


def _insert_one_row(cur: psycopg.Cursor, table: str, values: dict[str, str]) -> int:
    """INSERT одной строки: имена колонок из белого списка, значения — параметрами."""
    cols = list(values)
    sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id"
    cur.execute(sql, tuple(values.values()))
    return cur.fetchone()["id"]


@app.route("/insert")
@login_required
def insert_page():
    return render_template("insert.html")


@app.route("/insert/<table>", methods=["GET", "POST"])
@login_required
def insert_table(table: str):
    check_table(table)
    cols = [c for c in TABLES[table]["insertable"]]
    fields = form_fields(table, cols)

    if request.method == "POST":
        values: dict[str, str] = {}
        for col in cols:
            val = request.form.get(col, "").strip()
            if val or col not in OPTIONAL_COLS:
                if not val:
                    flash(f"Поле «{col}» обязательно для заполнения.", "error")
                    return render_template("insert_table.html", table=table, fields=fields)
                values[col] = val
        try:
            with get_conn() as conn, conn.cursor() as cur:
                new_id = _insert_one_row(cur, table, values)
                conn.commit()
            flash(f"В «{table}» добавлена строка с id={new_id}.", "success")
            log(f"INSERT INTO {table} — id={new_id}")
            return redirect(url_for("view", table=table))
        except psycopg.Error as exc:
            log(f"Ошибка при вставке в «{table}»: {exc}", error=True)
            flash("Не удалось выполнить вставку. Подробности — в логах.", "error")

    return render_template("insert_table.html", table=table, fields=fields)


@app.route("/insert/order/items", methods=["GET", "POST"])
@login_required
def insert_order_items():
    """Вставка заказа и сразу нескольких его позиций (orders -> order_items) в одной транзакции."""
    if request.method == "POST":
        customer_id = request.form.get("customer_id", "").strip()
        order_date = request.form.get("order_date", "").strip()
        status = request.form.get("status", "new").strip()

        if not customer_id:
            flash("Укажите customer_id.", "error")
            return render_template("insert_order_items.html", statuses=ORDER_STATUSES)

        # Группа однотипных значений: списки позиций заказа из формы.
        book_ids = request.form.getlist("item_book_id")
        quantities = request.form.getlist("item_quantity")
        unit_prices = request.form.getlist("item_unit_price")

        items: list[tuple[str, str, str]] = []
        for b, q, p in zip(book_ids, quantities, unit_prices):
            b, q, p = b.strip(), q.strip(), p.strip()
            if not (b or q or p):          # пропускаем пустые строки формы
                continue
            if not (b and q and p):
                flash("Заполните все поля позиции заказа.", "error")
                return render_template("insert_order_items.html", statuses=ORDER_STATUSES)
            items.append((b, q, p))

        if not items:
            flash("Добавьте хотя бы одну позицию заказа.", "error")
            return render_template("insert_order_items.html", statuses=ORDER_STATUSES)

        order_values = {"customer_id": customer_id, "status": status}
        if order_date:
            order_values["order_date"] = order_date

        item_sql = (
            "INSERT INTO order_items (order_id, book_id, quantity, unit_price) "
            "VALUES (%s, %s, %s, %s)"
        )

        try:
            with get_conn() as conn, conn.cursor() as cur:
                order_id = _insert_one_row(cur, "orders", order_values)
                # Все значения позиций передаются параметрами одной группы.
                cur.executemany(item_sql, [(str(order_id), *it) for it in items])
                conn.commit()
            flash(f"Заказ id={order_id} сохранён вместе с {len(items)} позициями.", "success")
            log(f"INSERT INTO orders (id={order_id}) + {len(items)} строк в order_items")
            return redirect(url_for("view", table="orders"))
        except psycopg.Error as exc:
            log(f"Ошибка при вставке заказа с позициями: {exc}", error=True)
            flash("Не удалось выполнить вставку. Подробности — в логах.", "error")

    return render_template("insert_order_items.html", statuses=ORDER_STATUSES)


@app.route("/insert/bulk/<table>", methods=["GET", "POST"])
@login_required
def insert_bulk(table: str):
    """Вставка нескольких строк в одну таблицу: группа строк передаётся через executemany."""
    check_table(table)
    cols = [c for c in TABLES[table]["insertable"]]

    if request.method == "POST":
        raw = request.form.get("rows", "")
        rows: list[tuple] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            vals = [v.strip() for v in line.split("|")]
            if len(vals) != len(cols):
                flash(f"Строка «{line[:50]}…» содержит {len(vals)} значений вместо {len(cols)}.", "error")
                return render_template("insert_bulk.html", table=table, cols=cols, raw=raw)
            rows.append(tuple(vals))

        if not rows:
            flash("Введите хотя бы одну строку.", "error")
            return render_template("insert_bulk.html", table=table, cols=cols, raw=raw)

        sql = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})"
        try:
            with get_conn() as conn, conn.cursor() as cur:
                # Группа однотипных значений: все строки передаются параметрами executemany.
                cur.executemany(sql, rows)
                conn.commit()
            flash(f"В «{table}» вставлено строк: {len(rows)}.", "success")
            log(f"Массовая INSERT INTO {table}: {len(rows)} строк")
            return redirect(url_for("view", table=table))
        except psycopg.Error as exc:
            log(f"Ошибка при массовой вставке в «{table}»: {exc}", error=True)
            flash("Не удалось выполнить вставку. Подробности — в логах.", "error")

    return render_template("insert_bulk.html", table=table, cols=cols)


# ----------------------------------------------------------------------------
# Страницы обновления
# ----------------------------------------------------------------------------
@app.route("/update")
@login_required
def update_page():
    return render_template("update.html")


@app.route("/update/one/<table>", methods=["GET", "POST"])
@login_required
def update_one(table: str):
    """Обновление одной записи по id; набор полей (col=value) — группа однотипных значений."""
    check_table(table)
    cols = list(TABLES[table]["updateable"])
    fields = form_fields(table, cols)

    if request.method == "POST":
        id_val = request.form.get("id", "").strip()
        if not id_val:
            flash("Укажите id записи.", "error")
            return render_template("update_one.html", table=table, fields=fields)

        # Пары (колонка, значение) из формы — группа однотипных значений.
        ucols = request.form.getlist("update_col")
        uvals = request.form.getlist("update_val")
        updates: list[tuple[str, str]] = []
        for col, val in zip(ucols, uvals):
            val = val.strip()
            if not val:
                continue
            check_column(table, col, allowed=cols)  # имя колонки — только из белого списка
            updates.append((col, val))

        if not updates:
            flash("Укажите хотя бы одно поле для обновления.", "error")
            return render_template("update_one.html", table=table, fields=fields)

        set_clause = ", ".join(f"{col} = %s" for col, _ in updates)
        params = [val for _, val in updates] + [id_val]
        sql = f"UPDATE {table} SET {set_clause} WHERE id = %s"

        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(sql, params)  # все значения — параметрами
                affected = cur.rowcount
                conn.commit()
            flash(f"Обновлено строк: {affected}.", "success")
            log(f"UPDATE {table} по id={id_val}: обновлено {affected} строк")
            return redirect(url_for("view", table=table))
        except psycopg.Error as exc:
            log(f"Ошибка при обновлении «{table}»: {exc}", error=True)
            flash("Не удалось выполнить обновление. Подробности — в логах.", "error")

    return render_template("update_one.html", table=table, fields=fields)


@app.route("/update/many/<table>", methods=["GET", "POST"])
@login_required
def update_many(table: str):
    """Массовое обновление: UPDATE ... WHERE col = ANY(%s) — список значений передаётся ОДНИМ параметром."""
    check_table(table)
    cols = list(TABLES[table]["updateable"])

    if request.method == "POST":
        set_col = request.form.get("set_col", "")
        set_val = request.form.get("set_val", "").strip()
        filter_col = request.form.get("filter_col", "")
        raw_vals = request.form.get("filter_vals", "")

        check_column(table, set_col, allowed=cols)
        check_column(table, filter_col)

        filter_vals = [v.strip() for v in raw_vals.replace(",", "\n").splitlines() if v.strip()]
        if not filter_vals or not set_val:
            flash("Укажите новое значение и хотя бы одно значение фильтра.", "error")
            return render_template("update_many.html", table=table, cols=cols)

        # Группа однотипных значений (список id/значений фильтра) передаётся
        # одним параметром = ANY(%s) — никакой склейки строк в SQL.
        sql = f"UPDATE {table} SET {set_col} = %s WHERE {filter_col} = ANY(%s)"
        try:
            with get_conn() as conn, conn.cursor() as cur:
                cur.execute(sql, [set_val, filter_vals])
                affected = cur.rowcount
                conn.commit()
            flash(f"Обновлено строк: {affected}.", "success")
            log(f"Массовый UPDATE {table}: SET {set_col}, фильтр по {filter_col} ({len(filter_vals)} значений), обновлено {affected}")
            return redirect(url_for("view", table=table))
        except psycopg.Error as exc:
            log(f"Ошибка при массовом обновлении «{table}»: {exc}", error=True)
            flash("Не удалось выполнить обновление. Подробности — в логах.", "error")

    return render_template("update_many.html", table=table, cols=cols)


# ----------------------------------------------------------------------------
# Обработка ошибок
# ----------------------------------------------------------------------------
@app.errorhandler(400)
def handle_bad_request(exc):
    return render_template("error.html", message=exc.description), 400


@app.errorhandler(401)
def handle_unauthorized(exc):
    return render_template("error.html", message=exc.description), 401


@app.errorhandler(404)
def handle_not_found(_exc):
    return render_template("error.html", message="Страница не найдена."), 404


@app.errorhandler(500)
def handle_server_error(_exc):
    log("Внутренняя ошибка сервера", error=True)
    return render_template("error.html", message="Внутренняя ошибка сервера."), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000)
