"""
QueryMind (simple edition): ask your database questions in plain English.

One file, Python standard library only. No Docker, ChromaDB or embedding
models: the schema goes straight into the prompt.

Databases you can query:
  * the two bundled SQLite samples (ecommerce, library)
  * any SQLite file you upload from the web page
  * PostgreSQL / MySQL / SQLite by connection URL, from the web page
    or hardcoded in DATABASES below
    (PostgreSQL needs `pip install psycopg2-binary`, MySQL needs `pip install pymysql`)

Run:  python app.py      then open http://127.0.0.1:8000
"""
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

# ── Hardcoded settings (environment variables override them) ────────────────
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "deepseek")
LLM_MODEL = os.environ.get("LLM_MODEL", "deepseek-v4.1-flash")
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://opencode.ai/inference/openai/v1")

# Your own databases, loaded at every start. Use a read-only database user.
#   "shop":  "postgresql://readonly:pass@localhost:5432/shop",
#   "crm":   "mysql://readonly:pass@localhost:3306/crm",
#   "local": "sqlite:///path/to/file.db",
DATABASES = {
}

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
MAX_ROWS = 1000
LLM_TIMEOUT = 120          # seconds
QUERY_TIMEOUT_MS = 15000   # per SQL statement, PostgreSQL/MySQL
MAX_UPLOAD_MB = 200
MAX_SAMPLE_TABLES = 40     # tables that get example rows in the prompt

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
SQL_DIR = ROOT / "database"
DATA_DIR = ROOT / "data"
UPLOAD_DIR = DATA_DIR / "uploads"
BUILTIN = ["ecommerce", "library"]  # database/<name>.sql -> data/<name>.db
NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")

BLOCKED_WORDS = [
    "password", "passwd", "secret", "credential", "credentials",
    "api_key", "apikey", "token", "private_key", "sqlite_master",
]
# The connection is read-only anyway; this is a second layer.
FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|pragma|vacuum|reindex|truncate|grant|revoke"
    r"|copy|call|merge|lock|outfile|dumpfile|load_file|pg_read_file|pg_read_binary_file|pg_ls_dir"
    r"|lo_import|lo_export|dblink|pg_sleep|sleep|benchmark)\b",
    re.IGNORECASE,
)

DIALECT_HINTS = {
    "sqlite": "SQLite dialect: use date('now'), datetime('now', '-30 days'), strftime(), julianday(); "
              "no ILIKE, no ::casts, no INTERVAL.",
    "postgresql": "PostgreSQL dialect: NOW() - INTERVAL '30 days', DATE_TRUNC, ILIKE and ::casts are fine. "
                  "Qualify tables exactly as listed (schema.table when shown).",
    "mysql": "MySQL dialect: NOW() - INTERVAL 30 DAY, DATE_FORMAT(), backticks for odd identifiers; "
             "no ILIKE, no ::casts, no FULL OUTER JOIN.",
}


# ── Databases ───────────────────────────────────────────────────────────────
class Source:
    """One queryable database: SQLite file, PostgreSQL or MySQL, opened read-only."""

    def __init__(self, name, url, kind="url"):
        self.name, self.url, self.kind = name, url.strip(), kind  # kind: builtin | config | upload | url
        scheme = self.url.split("://", 1)[0].lower() if "://" in self.url else "sqlite"
        if scheme == "sqlite":
            self.dialect = "sqlite"
            raw = self.url[len("sqlite:///"):] if self.url.lower().startswith("sqlite:///") else self.url
            path = Path(raw).expanduser()
            self.path = path if path.is_absolute() else ROOT / path
        elif scheme in ("postgres", "postgresql", "postgresql+psycopg2"):
            self.dialect = "postgresql"
            self.url = "postgresql://" + self.url.split("://", 1)[1]
        elif scheme in ("mysql", "mysql+pymysql", "mariadb"):
            self.dialect = "mysql"
        else:
            raise ValueError("Use a postgresql://, mysql:// or sqlite:/// URL (or a path to a .db file).")
        self.schema_sql, self.tables = "", []

    # connections
    def connect(self):
        if self.dialect == "sqlite":
            if not self.path.is_file():
                raise ValueError(f"SQLite file not found: {self.path}")
            return sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro", uri=True, check_same_thread=False)
        if self.dialect == "postgresql":
            try:
                import psycopg2 as driver
            except ImportError:
                try:
                    import psycopg as driver
                except ImportError:
                    raise ValueError("PostgreSQL needs a driver: pip install psycopg2-binary") from None
            return driver.connect(self.url, connect_timeout=10, options=(
                f"-c default_transaction_read_only=on -c statement_timeout={QUERY_TIMEOUT_MS}"))
        try:
            import pymysql
        except ImportError:
            raise ValueError("MySQL needs a driver: pip install pymysql") from None
        u = urlsplit(self.url)
        conn = pymysql.connect(host=u.hostname or "localhost", port=u.port or 3306,
                               user=unquote(u.username or ""), password=unquote(u.password or ""),
                               database=u.path.lstrip("/") or None, connect_timeout=10, read_timeout=60,
                               charset="utf8mb4")
        with conn.cursor() as cur:
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            try:
                cur.execute(f"SET SESSION MAX_EXECUTION_TIME={QUERY_TIMEOUT_MS}")
            except Exception:
                pass  # MariaDB / old MySQL
        return conn

    def quote(self, ident):
        if self.dialect == "mysql":
            return "`" + ident.replace("`", "``") + "`"
        return ".".join('"' + part.replace('"', '""') + '"' for part in ident.split(".", 1)) \
            if self.dialect == "postgresql" else '"' + ident.replace('"', '""') + '"'

    # schema
    def _introspect(self, cur):
        """Return ({table: [(column, type)]}, [(table, column, ref_table, ref_column)])."""
        cols, fks = {}, []
        if self.dialect == "sqlite":
            cur.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view') "
                        "AND name NOT LIKE 'sqlite_%' ORDER BY name")
            for (table,) in cur.fetchall():
                cur.execute(f"PRAGMA table_info({self.quote(table)})")
                cols[table] = [(r[1], r[2] or "") for r in cur.fetchall()]
                cur.execute(f"PRAGMA foreign_key_list({self.quote(table)})")
                fks += [(table, r[3], r[2], r[4]) for r in cur.fetchall()]
        elif self.dialect == "postgresql":
            cur.execute("""
                SELECT c.table_schema, c.table_name, c.column_name, c.data_type
                FROM information_schema.columns c
                WHERE c.table_schema NOT IN ('pg_catalog', 'information_schema')
                  AND c.table_schema NOT LIKE 'pg_%'
                ORDER BY c.table_schema, c.table_name, c.ordinal_position""")
            name = lambda s, t: t if s == "public" else f"{s}.{t}"
            for schema, table, column, dtype in cur.fetchall():
                cols.setdefault(name(schema, table), []).append((column, dtype))
            cur.execute("""
                SELECT tc.table_schema, tc.table_name, kcu.column_name,
                       ccu.table_schema, ccu.table_name, ccu.column_name
                FROM information_schema.table_constraints tc
                JOIN information_schema.key_column_usage kcu
                  ON tc.constraint_name = kcu.constraint_name AND tc.table_schema = kcu.table_schema
                JOIN information_schema.constraint_column_usage ccu
                  ON tc.constraint_name = ccu.constraint_name AND tc.table_schema = ccu.constraint_schema
                WHERE tc.constraint_type = 'FOREIGN KEY'""")
            fks = [(name(s, t), c, name(rs, rt), rc) for s, t, c, rs, rt, rc in cur.fetchall()]
        else:
            cur.execute("""
                SELECT table_name, column_name, column_type FROM information_schema.columns
                WHERE table_schema = DATABASE() ORDER BY table_name, ordinal_position""")
            for table, column, dtype in cur.fetchall():
                cols.setdefault(table, []).append((column, dtype))
            cur.execute("""
                SELECT table_name, column_name, referenced_table_name, referenced_column_name
                FROM information_schema.key_column_usage
                WHERE table_schema = DATABASE() AND referenced_table_name IS NOT NULL""")
            fks = list(cur.fetchall())
        return cols, fks

    def load(self):
        """Read the schema once and cache it as prompt text."""
        conn = self.connect()
        try:
            cur = conn.cursor()
            cols, fks = self._introspect(cur)
            if not cols:
                raise ValueError("Connected, but found no tables this user can read.")
            parts = []
            for i, (table, columns) in enumerate(cols.items()):
                text = f"TABLE {table} (" + ", ".join(f"{c} {t}".strip() for c, t in columns) + ")"
                links = [f"{c} -> {rt}.{rc}" for t, c, rt, rc in fks if t == table]
                if links:
                    text += "\n  foreign keys: " + ", ".join(links)
                if i < MAX_SAMPLE_TABLES:
                    try:
                        cur.execute(f"SELECT * FROM {self.quote(table)} LIMIT 2")
                        names = [d[0] for d in cur.description]
                        for row in cur.fetchall():
                            row = {k: (v[:60] if isinstance(v, str) else v) for k, v in zip(names, row)}
                            text += "\n  example: " + json.dumps(row, default=str)
                    except Exception:
                        conn.rollback()  # e.g. no SELECT permission on this table
                parts.append(text)
            self.schema_sql = "\n\n".join(parts)
            self.tables = [[table, len(columns)] for table, columns in cols.items()]
            return self
        finally:
            conn.close()

    def execute(self, sql):
        conn = self.connect()
        try:
            cur = conn.cursor()
            cur.execute(sql)
            columns = [d[0] for d in cur.description or []]
            rows = [dict(zip(columns, map(tidy, row))) for row in cur.fetchmany(MAX_ROWS)]
            return columns, rows
        finally:
            try:
                conn.rollback()
            finally:
                conn.close()

    def info(self):
        return {"dialect": self.dialect, "kind": self.kind, "tables": self.tables}


def tidy(value):
    """Make values JSON-friendly and hide float noise like 2999.9700000003."""
    if isinstance(value, Decimal):
        value = float(value)
    if isinstance(value, float):
        return round(value, 2)
    if isinstance(value, (bytes, bytearray, memoryview)):
        return f"<{len(value)} bytes>"
    return value


SOURCES = {}
SOURCES_LOCK = threading.Lock()


def add_source(source):
    source.load()
    with SOURCES_LOCK:
        SOURCES[source.name] = source
    return source


def build_databases():
    """Create the bundled sample DBs the first time, then register every source."""
    DATA_DIR.mkdir(exist_ok=True)
    UPLOAD_DIR.mkdir(exist_ok=True)
    for name in BUILTIN:
        path = DATA_DIR / f"{name}.db"
        if not path.exists():
            conn = sqlite3.connect(path)
            try:
                conn.executescript((SQL_DIR / f"{name}.sql").read_text(encoding="utf-8"))
                conn.commit()
            finally:
                conn.close()
            print(f"Built {path.relative_to(ROOT)}")
        add_source(Source(name, str(path), "builtin"))
    entries = [(n, u, "config") for n, u in DATABASES.items()]
    entries += [(p.stem, str(p), "upload") for p in sorted(UPLOAD_DIR.glob("*.db"))]
    for name, url, kind in entries:
        try:
            add_source(Source(name, url, kind))
            print(f"Loaded database '{name}' ({SOURCES[name].dialect}, {len(SOURCES[name].tables)} tables)")
        except Exception as e:
            print(f"Skipped database '{name}': {e}")


# ── LLM ─────────────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are an expert {dialect_name} analyst. Convert the user's question into ONE {dialect_name} query.

Rules:
- Use only the tables and columns in the schema below. Never invent columns.
- Read-only: a single SELECT (CTEs with WITH are fine). No INSERT/UPDATE/DELETE/DDL/PRAGMA.
- {dialect_hint}
- Give columns readable aliases. ROUND money values to 2 decimals. Add LIMIT 100 unless the question asks for everything or a single aggregate.
- Reply with the SQL only, inside one ```sql code block. No explanation.

Database: {schema}
Schema:
{schema_sql}
"""


def call_llm(messages):
    if not DEEPSEEK_API_KEY:
        raise RuntimeError("DEEPSEEK_API_KEY is not set. Put it in app.py or export it.")
    body = json.dumps({"model": LLM_MODEL, "messages": messages, "temperature": 0}).encode()
    req = urllib.request.Request(
        DEEPSEEK_BASE_URL.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
            "User-Agent": "querymind-simple/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"LLM request failed ({e.code}): {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"Could not reach the LLM at {DEEPSEEK_BASE_URL}: {e.reason}") from None
    return data["choices"][0]["message"].get("content") or ""


def extract_sql(text):
    match = re.search(r"```(?:sql)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    sql = (match.group(1) if match else text).strip()
    return sql.rstrip(";").strip()


# ── Validation + execution ──────────────────────────────────────────────────
def validate(sql):
    """Return an error message, or None if the SQL looks safe to run."""
    if not sql:
        return "The model returned no SQL."
    if ";" in sql:
        return "Only one SQL statement is allowed."
    if not re.match(r"^\s*(select|with)\b", sql, re.IGNORECASE):
        return "Only SELECT queries are allowed."
    stripped = re.sub(r"'(?:[^']|'')*'", "''", sql)  # ignore words inside string literals
    if FORBIDDEN_SQL.search(stripped):
        return "The query contains a write/DDL keyword, which is not allowed."
    return None


def tables_used(sql, tables):
    names = [t for t, _ in tables]
    return [t for t in names if re.search(rf"(?<![\w.]){re.escape(t)}\b", sql, re.IGNORECASE)]


def run_query(question, schema, max_attempts=3):
    """Generate SQL, validate, execute; on failure send the error back and retry."""
    start = time.monotonic()
    source = SOURCES[schema]
    tables = source.tables
    dialect_name = {"sqlite": "SQLite", "postgresql": "PostgreSQL", "mysql": "MySQL"}[source.dialect]
    prompt = SYSTEM_PROMPT.format(dialect_name=dialect_name, dialect_hint=DIALECT_HINTS[source.dialect],
                                  schema=schema, schema_sql=source.schema_sql)
    messages = [
        {"role": "system", "content": prompt},
        {"role": "user", "content": question},
    ]
    sql, error_type, error_message = "", None, None
    attempt = 0
    for attempt in range(1, max_attempts + 1):
        reply = call_llm(messages)
        sql = extract_sql(reply)
        problem = validate(sql)
        if problem:
            error_type, error_message = "validation_failed", problem
        else:
            try:
                columns, rows = source.execute(sql)
                return {
                    "sql": sql,
                    "success": True,
                    "attempts": attempt,
                    "first_attempt_success": attempt == 1,
                    "latency_ms": round((time.monotonic() - start) * 1000, 2),
                    "schema_tables_used": tables_used(sql, tables),
                    "correction_applied": attempt > 1,
                    "rows": rows,
                    "columns": columns,
                    "row_count": len(rows),
                    "error_type": None,
                    "error_message": None,
                }
            except Exception as e:  # any database error goes back to the model
                error_type, error_message = "execution_error", str(e).strip().splitlines()[0][:500]
        # Self-correction: show the model what went wrong and ask again.
        messages += [
            {"role": "assistant", "content": reply},
            {"role": "user", "content": f"That query failed: {error_message}\nFix it and reply with the corrected SQL only."},
        ]
    return {
        "sql": sql,
        "success": False,
        "attempts": attempt,
        "first_attempt_success": False,
        "latency_ms": round((time.monotonic() - start) * 1000, 2),
        "schema_tables_used": tables_used(sql, tables),
        "correction_applied": attempt > 1,
        "rows": [],
        "columns": [],
        "row_count": 0,
        "error_type": error_type,
        "error_message": error_message,
    }


# ── HTTP server ─────────────────────────────────────────────────────────────
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
                 ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, payload):
        body = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            return self.send_json(200, {
                "status": "ok",
                "schemas_available": list(SOURCES),
                "sources": {name: src.info() for name, src in SOURCES.items()},
                "live_configured": bool(DEEPSEEK_API_KEY),
                "provider": LLM_PROVIDER,
                "model": LLM_MODEL,
            })
        file = (WEB_DIR / (path.lstrip("/") or "index.html")).resolve()
        if file.is_dir():
            file = file / "index.html"
        if WEB_DIR not in file.parents or not file.is_file():
            return self.send_json(404, {"detail": "Not found"})
        body = file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(file.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_POST(self):
        path, _, query = self.path.partition("?")
        routes = {"/query": self.post_query, "/connect": self.post_connect,
                  "/upload": self.post_upload, "/disconnect": self.post_disconnect}
        if path not in routes:
            return self.send_json(404, {"detail": "Not found"})
        return routes[path](parse_qs(query))

    def post_connect(self, _query):
        """Body: {"name": "shop", "url": "postgresql://user:pass@host/db"}. Kept in memory only."""
        try:
            req = self.read_json()
            name, url = str(req.get("name", "")).strip(), str(req.get("url", "")).strip()
        except (ValueError, TypeError):
            return self.send_json(422, {"detail": "Invalid JSON body."})
        if not NAME_RE.match(name):
            return self.send_json(422, {"detail": "Name: 1-40 letters, digits, - or _."})
        if name in BUILTIN:
            return self.send_json(409, {"detail": f"'{name}' is a built-in sample. Pick another name."})
        if not url:
            return self.send_json(422, {"detail": "Connection URL is required."})
        try:
            source = add_source(Source(name, url, "url"))
        except Exception as e:
            return self.send_json(400, {"detail": f"Could not connect: {str(e).strip().splitlines()[0][:300]}"})
        return self.send_json(200, {"name": name, **source.info()})

    def post_upload(self, query):
        """Raw SQLite file in the body, name in ?name=. Saved to data/uploads/<name>.db."""
        name = (query.get("name") or [""])[0].strip()
        if not NAME_RE.match(name):
            return self.send_json(422, {"detail": "Name: 1-40 letters, digits, - or _."})
        if name in BUILTIN:
            return self.send_json(409, {"detail": f"'{name}' is a built-in sample. Pick another name."})
        length = int(self.headers.get("Content-Length") or 0)
        if not 0 < length <= MAX_UPLOAD_MB * 1024 * 1024:
            return self.send_json(413, {"detail": f"Upload a SQLite file up to {MAX_UPLOAD_MB} MB."})
        data = self.rfile.read(length)
        if not data.startswith(b"SQLite format 3\x00"):
            return self.send_json(422, {"detail": "That is not a SQLite database file (.db / .sqlite)."})
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        path, tmp = UPLOAD_DIR / f"{name}.db", UPLOAD_DIR / f".{name}.uploading"
        tmp.write_bytes(data)
        try:
            Source(name, str(tmp), "upload").load()  # check it opens before replacing anything
        except Exception as e:
            tmp.unlink(missing_ok=True)
            return self.send_json(400, {"detail": f"Could not read that database: {e}"})
        tmp.replace(path)
        source = add_source(Source(name, str(path), "upload"))
        return self.send_json(200, {"name": name, **source.info()})

    def post_disconnect(self, _query):
        try:
            name = str(self.read_json().get("name", ""))
        except (ValueError, TypeError):
            return self.send_json(422, {"detail": "Invalid JSON body."})
        with SOURCES_LOCK:
            source = SOURCES.get(name)
            if not source or source.kind == "builtin":
                return self.send_json(400, {"detail": "Only databases you added can be removed."})
            del SOURCES[name]
        if source.kind == "upload":
            source.path.unlink(missing_ok=True)
        note = " It is in DATABASES in app.py, so it comes back on restart." if source.kind == "config" else ""
        return self.send_json(200, {"removed": name, "note": note})

    def post_query(self, _query):
        try:
            req = self.read_json()
            question = str(req.get("question", "")).strip()
            schema = str(req.get("schema_name", "ecommerce"))
            max_attempts = int(req.get("max_attempts", 3))
        except (ValueError, TypeError):
            return self.send_json(422, {"detail": "Invalid JSON body."})
        if not question or len(question) > 2000:
            return self.send_json(422, {"detail": "question must be 1-2000 characters."})
        if schema not in SOURCES:
            return self.send_json(400, {"detail": f"Unknown database '{schema}'. Available: {list(SOURCES)}"})
        if not 1 <= max_attempts <= 5:
            return self.send_json(422, {"detail": "max_attempts must be between 1 and 5."})
        if any(word in question.lower() for word in BLOCKED_WORDS):
            return self.send_json(200, {
                "sql": "", "success": False, "attempts": 0, "first_attempt_success": False,
                "latency_ms": 0.0, "schema_tables_used": [], "correction_applied": False,
                "rows": [], "columns": [], "row_count": 0,
                "error_type": "blocked", "error_message": "This query was blocked for safety reasons.",
            })
        try:
            return self.send_json(200, run_query(question, schema, max_attempts))
        except RuntimeError as e:
            return self.send_json(503, {"detail": str(e)})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")


if __name__ == "__main__":
    build_databases()
    if HOST not in ("127.0.0.1", "localhost"):
        print("WARNING: anyone who can reach this server can connect databases and run queries.")
    print(f"QueryMind running on http://{HOST}:{PORT}  (provider={LLM_PROVIDER}, model={LLM_MODEL})")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
