"""
QueryMind (simple edition): ask SQLite questions in plain English.

One file, Python standard library only. No Docker, Postgres, ChromaDB or
embedding models: the full schema is small, so it goes straight into the prompt.

Run:  python app.py      then open http://127.0.0.1:8000
"""
import json
import os
import re
import sqlite3
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# ── Hardcoded settings (environment variables override them) ────────────────
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "deepseek")
LLM_MODEL = os.environ.get("LLM_MODEL", "deepseek-v4.1-flash")
DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://opencode.ai/inference/openai/v1")

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
MAX_ROWS = 1000
LLM_TIMEOUT = 120  # seconds

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
SQL_DIR = ROOT / "database"
DATA_DIR = ROOT / "data"
SCHEMAS = ["ecommerce", "library"]  # each one is database/<name>.sql -> data/<name>.db

BLOCKED_WORDS = [
    "password", "passwd", "secret", "credential", "credentials",
    "api_key", "apikey", "token", "private_key", "sqlite_master",
]
FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|pragma|vacuum|reindex|truncate)\b",
    re.IGNORECASE,
)


# ── Database ────────────────────────────────────────────────────────────────
def db_path(schema):
    return DATA_DIR / f"{schema}.db"


def build_databases():
    """Create data/<schema>.db from database/<schema>.sql the first time."""
    DATA_DIR.mkdir(exist_ok=True)
    for schema in SCHEMAS:
        path = db_path(schema)
        if path.exists():
            continue
        conn = sqlite3.connect(path)
        try:
            conn.executescript((SQL_DIR / f"{schema}.sql").read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()
        print(f"Built {path.relative_to(ROOT)}")


def connect_readonly(schema):
    return sqlite3.connect(f"file:{db_path(schema)}?mode=ro", uri=True)


def schema_text(schema):
    """CREATE TABLE statements plus a couple of example rows per table."""
    conn = connect_readonly(schema)
    try:
        parts = []
        tables = conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for name, create_sql in tables:
            cur = conn.execute(f'SELECT * FROM "{name}" LIMIT 2')
            cols = [d[0] for d in cur.description]
            sample = "\n".join("--   " + json.dumps(dict(zip(cols, row)), default=str) for row in cur.fetchall())
            parts.append(f"{create_sql};\n-- example rows:\n{sample}")
        return "\n\n".join(parts), [name for name, _ in tables]
    finally:
        conn.close()


# ── LLM ─────────────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are an expert SQLite analyst. Convert the user's question into ONE SQLite query.

Rules:
- Use only the tables and columns in the schema below. Never invent columns.
- Read-only: a single SELECT (CTEs with WITH are fine). No INSERT/UPDATE/DELETE/DDL/PRAGMA.
- SQLite dialect: use date('now'), datetime('now', '-30 days'), strftime(), julianday(); no ILIKE, no ::casts, no INTERVAL.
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


def execute(schema, sql):
    conn = connect_readonly(schema)  # the DB file is opened read-only, so writes cannot happen
    try:
        cur = conn.execute(sql)
        columns = [d[0] for d in cur.description or []]
        tidy = lambda v: round(v, 2) if isinstance(v, float) else v  # hide float noise like 2999.9700000003
        rows = [dict(zip(columns, map(tidy, row))) for row in cur.fetchmany(MAX_ROWS)]
        return columns, rows
    finally:
        conn.close()


def tables_used(sql, tables):
    return [t for t in tables if re.search(rf"\b{re.escape(t)}\b", sql, re.IGNORECASE)]


def run_query(question, schema, max_attempts=3):
    """Generate SQL, validate, execute; on failure send the error back and retry."""
    start = time.monotonic()
    schema_sql, tables = schema_text(schema)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT.format(schema=schema, schema_sql=schema_sql)},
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
                columns, rows = execute(schema, sql)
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
            except sqlite3.Error as e:
                error_type, error_message = "execution_error", str(e)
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
                "schemas_available": SCHEMAS,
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

    def do_POST(self):
        if self.path.split("?", 1)[0] != "/query":
            return self.send_json(404, {"detail": "Not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
            question = str(req.get("question", "")).strip()
            schema = str(req.get("schema_name", "ecommerce"))
            max_attempts = int(req.get("max_attempts", 3))
        except (ValueError, TypeError):
            return self.send_json(422, {"detail": "Invalid JSON body."})
        if not question or len(question) > 2000:
            return self.send_json(422, {"detail": "question must be 1-2000 characters."})
        if schema not in SCHEMAS:
            return self.send_json(400, {"detail": f"Unknown schema '{schema}'. Available: {SCHEMAS}"})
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
    print(f"QueryMind running on http://{HOST}:{PORT}  (provider={LLM_PROVIDER}, model={LLM_MODEL})")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
