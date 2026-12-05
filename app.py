"""
QueryMind (simple edition): ask SQLite questions in plain English.

One file, Python standard library only. No Docker, Postgres, ChromaDB or
embedding models: the full schema is small, so it goes straight into the prompt.

Run:   python app.py          then open http://127.0.0.1:8000
Eval:  python app.py --eval   scores the model on database/eval.json
"""
import hashlib
import json
import os
import re
import sys
import sqlite3
import time
from decimal import Decimal
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

try:  # optional: only needed when a postgresql:// URL is entered in the UI
    import psycopg
except ImportError:
    psycopg = None

# ── Hardcoded settings (environment variables override them) ────────────────
# Load .env (KEY=VALUE lines) without overriding real environment variables.
_env = Path(__file__).with_name(".env")
if _env.exists():
    for _line in _env.read_text().splitlines():
        if "=" in _line and not _line.lstrip().startswith("#"):
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "groq")
LLM_MODEL = os.environ.get("GROQ_MODEL_NAME", "openai/gpt-oss-120b")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_BASE_URL = os.environ.get("GROQ_BASE_URL", "https://api.groq.com/openai/v1")  # any OpenAI-compatible URL, e.g. Ollama
LOCAL_LLM = urlsplit(GROQ_BASE_URL).hostname in ("localhost", "127.0.0.1", "::1")

HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
MAX_ROWS = 1000
MAX_HISTORY = 6  # chat turns sent back to the model for follow-up questions
LLM_TIMEOUT = 120  # seconds

ROOT = Path(__file__).resolve().parent
WEB_DIR = ROOT / "web"
SQL_DIR = ROOT / "database"
DATA_DIR = ROOT / "data"
MEMORY_DB = DATA_DIR / "memory.db"  # saved examples + business definitions
EVAL_SET = SQL_DIR / "eval.json"
EVAL_RESULTS = DATA_DIR / "eval.json"
SCHEMAS = ["ecommerce", "library"]  # each one is database/<name>.sql -> data/<name>.db
MAX_TABLES = 50  # shortcut: whole schema goes in the prompt, so huge live DBs are cut to 50 tables; add retrieval if that bites
DB_ERRORS = (sqlite3.Error, psycopg.Error) if psycopg else (sqlite3.Error,)

BLOCKED_WORDS = [
    "password", "passwd", "secret", "credential", "credentials",
    "api_key", "apikey", "token", "private_key", "sqlite_master", "pg_shadow", "pg_authid",
]
FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|replace|attach|detach|pragma|vacuum|reindex|truncate"
    r"|copy|grant|revoke|pg_read_file|pg_read_binary_file|pg_ls_dir|lo_import|lo_export|dblink)\b",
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


def connect_readonly(schema, url=None):
    """Return (connection, dialect). url is sqlite:///abs/path.db or postgresql://...; empty means a bundled sample."""
    if not url:
        return sqlite3.connect(f"file:{db_path(schema)}?mode=ro", uri=True), "sqlite"
    if url.startswith("sqlite:///"):
        path = Path(url[len("sqlite://"):]).expanduser()
        if not path.is_file():
            raise ValueError(f"SQLite file not found: {path}")
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True), "sqlite"
    if url.startswith(("postgresql://", "postgres://")):
        if psycopg is None:
            raise ValueError("Postgres support needs psycopg: pip install 'psycopg[binary]'")
        try:
            # Every statement runs in a read-only transaction with a time limit.
            conn = psycopg.connect(url, autocommit=True, connect_timeout=10,
                                   options="-c default_transaction_read_only=on -c statement_timeout=15000")
        except psycopg.Error as e:
            raise ValueError(f"Could not connect to the database: {str(e).strip()}") from None
        return conn, "postgresql"
    raise ValueError("Database URL must start with sqlite:/// or postgresql://")


def quote(name):
    return '"' + name.replace('"', '""') + '"'


def schema_text(schema, url=None, samples=True):
    """CREATE TABLE statements (plus 2 example rows per table unless samples=False), table names, dialect."""
    conn, dialect = connect_readonly(schema, url)
    try:
        if dialect == "sqlite":
            tables = [(name, create_sql, quote(name)) for name, create_sql in conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()]
        else:
            columns = {}
            for sch, table, col, col_type in conn.execute(
                "SELECT table_schema, table_name, column_name, data_type FROM information_schema.columns "
                "WHERE table_schema NOT IN ('pg_catalog', 'information_schema') "
                "ORDER BY table_schema, table_name, ordinal_position"
            ).fetchall():
                columns.setdefault((sch, table), []).append(f"  {quote(col)} {col_type}")
            tables = []
            for (sch, table), cols in columns.items():
                name = table if sch == "public" else f"{sch}.{table}"
                tables.append((name, f"CREATE TABLE {name} (\n" + ",\n".join(cols) + "\n)", f"{quote(sch)}.{quote(table)}"))
        tables = tables[:MAX_TABLES]
        parts = []
        for name, create_sql, ref in tables:
            if not samples:  # private mode: the model sees structure only, never row values
                parts.append(f"{create_sql};")
                continue
            try:
                cur = conn.execute(f"SELECT * FROM {ref} LIMIT 2")
                cols = [d[0] for d in cur.description]
                sample = "\n".join("--   " + json.dumps(dict(zip(cols, row)), default=str) for row in cur.fetchall())
            except DB_ERRORS:
                sample = "--   (no read access)"
            parts.append(f"{create_sql};\n-- example rows:\n{sample}")
        return "\n\n".join(parts), [name for name, _, _ in tables], dialect
    finally:
        conn.close()


# ── Memory: saved examples and business definitions ─────────────────────────
def source_key(schema, url=None):
    """Stable id for a data source. URLs are hashed without the password, so no credentials are stored."""
    if not url:
        return f"sample:{schema}"
    u = urlsplit(url)
    return "url:" + hashlib.sha256(f"{u.scheme}://{u.username or ''}@{u.hostname or ''}:{u.port or ''}{u.path}".encode()).hexdigest()[:16]


def memory():
    DATA_DIR.mkdir(exist_ok=True)
    conn = sqlite3.connect(MEMORY_DB)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS examples (source TEXT, question TEXT, sql TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY (source, question));
        CREATE TABLE IF NOT EXISTS glossary (source TEXT PRIMARY KEY, text TEXT);
    """)
    return conn


def words(text):
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


def similar_examples(source, question, k=3):
    """Saved question->SQL pairs most like this question (word overlap)."""
    # shortcut: word-overlap ranking over the latest 500 examples; switch to embeddings if a source collects thousands
    conn = memory()
    try:
        rows = conn.execute("SELECT question, sql FROM examples WHERE source = ? ORDER BY created_at DESC LIMIT 500",
                            (source,)).fetchall()
    finally:
        conn.close()
    target = words(question)
    score = lambda q: len(target & words(q)) / len(target | words(q)) if target | words(q) else 0
    scored = [(score(q), q, sql) for q, sql in rows]
    return [(q, sql) for score, q, sql in sorted(scored, reverse=True)[:k] if score >= 0.2]


def save_example(source, question, sql):
    conn = memory()
    try:
        conn.execute("INSERT OR REPLACE INTO examples (source, question, sql) VALUES (?, ?, ?)", (source, question, sql))
        conn.commit()
        return conn.execute("SELECT COUNT(*) FROM examples WHERE source = ?", (source,)).fetchone()[0]
    finally:
        conn.close()


def forget_example(source, question):
    conn = memory()
    try:
        conn.execute("DELETE FROM examples WHERE source = ? AND question = ?", (source, question))
        conn.commit()
    finally:
        conn.close()


def get_glossary(source):
    conn = memory()
    try:
        row = conn.execute("SELECT text FROM glossary WHERE source = ?", (source,)).fetchone()
        return row[0] if row else ""
    finally:
        conn.close()


def set_glossary(source, text):
    conn = memory()
    try:
        conn.execute("INSERT OR REPLACE INTO glossary (source, text) VALUES (?, ?)", (source, text))
        conn.commit()
    finally:
        conn.close()


# ── LLM ─────────────────────────────────────────────────────────────────────
SYSTEM_PROMPT = """You are an expert {dialect} analyst. Convert the user's question into ONE {dialect} query.

Rules:
- Use only the tables and columns in the schema below. Never invent columns.
- Read-only: a single SELECT (CTEs with WITH are fine). No INSERT/UPDATE/DELETE/DDL/PRAGMA.
{dialect_rules}
- Give columns readable aliases. ROUND money values to 2 decimals. Add LIMIT 100 unless the question asks for everything or a single aggregate.
{clarify_rule}
- Otherwise reply with the SQL inside one ```sql code block, then ONE line after it:
  EXPLANATION: <plain-English description of exactly what the query computes: filters, time ranges, grouping, and any assumption you made>

Database: {schema}
Schema:
{schema_sql}
{context}"""
CLARIFY_RULE = """- If the question is genuinely ambiguous (a reasonable analyst could not pick a sensible default) or cannot be answered from this schema, do NOT guess. Reply with ONE line only:
  CLARIFY: <a short question to the user, offering 2-3 concrete interpretations>
  Only do this when needed; for mild ambiguity pick the common interpretation and state it in the EXPLANATION."""
NO_CLARIFY_RULE = "- Always answer with SQL; pick the most common interpretation and state it in the EXPLANATION."
DIALECT_RULES = {
    "sqlite": "- SQLite dialect: use date('now'), datetime('now', '-30 days'), strftime(), julianday(); no ILIKE, no ::casts, no INTERVAL.",
    "postgresql": "- PostgreSQL dialect: use now(), INTERVAL '30 days', date_trunc(), ILIKE and ::casts as needed. Quote mixed-case identifiers.",
}


def call_llm(messages):
    if not GROQ_API_KEY and not LOCAL_LLM:
        raise RuntimeError("GROQ_API_KEY is not set. Put it in .env or export it.")
    body = json.dumps({"model": LLM_MODEL, "messages": messages, "temperature": 0}).encode()
    req = urllib.request.Request(
        GROQ_BASE_URL.rstrip("/") + "/chat/completions",
        data=body,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {GROQ_API_KEY or 'local'}",
            "User-Agent": "querymind-simple/1.0",
        },
    )
    for retry in range(4):
        try:
            with urllib.request.urlopen(req, timeout=LLM_TIMEOUT) as resp:
                data = json.load(resp)
            break
        except urllib.error.HTTPError as e:
            if e.code != 429 or retry == 3:
                raise_llm_error(e)
            # Rate limited: wait as long as the API asks (capped), then retry.
            wait = e.headers.get("Retry-After", "")
            time.sleep(min(float(wait) if wait.replace(".", "", 1).isdigit() else 2 ** retry, 30))
        except urllib.error.URLError as e:
            raise RuntimeError(f"Could not reach the LLM at {GROQ_BASE_URL}: {e.reason}") from None
    return data["choices"][0]["message"].get("content") or ""


def raise_llm_error(e):
    detail = e.read().decode(errors="replace")[:300]
    raise RuntimeError(f"LLM request failed ({e.code}): {detail}") from None


def parse_reply(text):
    """Split a model reply into (sql, explanation, clarifying_question)."""
    clarify = re.search(r"^\s*CLARIFY:\s*(.+)", text, re.MULTILINE | re.IGNORECASE)
    match = re.search(r"```(?:sql)?\s*(.*?)```", text, re.DOTALL | re.IGNORECASE)
    if clarify and not match:
        return "", "", clarify.group(1).strip()
    text = re.sub(r"[\u00a0\u202f\u2007]", " ", text)  # models sometimes emit no-break spaces that render as glued words
    explanation = re.search(r"^\s*EXPLANATION:\s*(.+)", text, re.MULTILINE | re.IGNORECASE)
    sql = match.group(1) if match else re.split(r"^\s*EXPLANATION:", text, flags=re.MULTILINE | re.IGNORECASE)[0]
    return sql.strip().rstrip(";").strip(), explanation.group(1).strip() if explanation else "", ""


def build_context(glossary, examples):
    parts = []
    if glossary.strip():
        parts.append("Business definitions (follow these exactly):\n" + glossary.strip())
    if examples:
        parts.append("Verified examples for this database (a user confirmed these are correct):\n" +
                     "\n\n".join(f"Q: {q}\n```sql\n{sql}\n```" for q, sql in examples))
    return "\n" + "\n\n".join(parts) + "\n" if parts else ""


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


def execute(schema, sql, url=None):
    conn, _ = connect_readonly(schema, url)  # read-only connection, so writes cannot happen
    try:
        cur = conn.execute(sql)
        columns = [d[0] for d in cur.description or []]
        tidy = lambda v: round(float(v), 2) if isinstance(v, (float, Decimal)) else v  # hide float noise like 2999.9700000003
        rows = [dict(zip(columns, map(tidy, row))) for row in cur.fetchmany(MAX_ROWS)]
        return columns, rows
    finally:
        conn.close()


def tables_used(sql, tables):
    return [t for t in tables if re.search(rf"\b{re.escape(t)}\b", sql, re.IGNORECASE)]


def run_query(question, schema, max_attempts=3, url=None, private=False, allow_clarify=True, use_memory=True, history=()):
    """Generate SQL, validate, execute; on failure send the error back and retry."""
    start = time.monotonic()
    schema_sql, tables, dialect = schema_text(schema, url, samples=not private)
    source = source_key(schema, url)
    examples = similar_examples(source, question) if use_memory else []
    context = build_context(get_glossary(source) if use_memory else "", examples)
    prompt = SYSTEM_PROMPT.format(dialect=dialect, dialect_rules=DIALECT_RULES[dialect],
                                  clarify_rule=CLARIFY_RULE if allow_clarify else NO_CLARIFY_RULE,
                                  schema="live" if url else schema, schema_sql=schema_sql, context=context)
    messages = [{"role": "system", "content": prompt}]
    for turn in history:  # earlier turns of the chat, so follow-ups like "and in Canada?" make sense
        reply = f"CLARIFY: {turn['clarification']}" if turn.get("clarification") else f"```sql\n{turn.get('sql', '')}\n```"
        messages += [{"role": "user", "content": turn["question"]}, {"role": "assistant", "content": reply}]
    messages.append({"role": "user", "content": question})
    sql, explanation, error_type, error_message = "", "", None, None
    extra = {"dialect": dialect, "private": private, "examples_used": len(examples), "explanation": "", "clarification": None}
    attempt = 0
    for attempt in range(1, max_attempts + 1):
        reply = call_llm(messages)
        sql, explanation, clarification = parse_reply(reply)
        extra["explanation"] = explanation
        if clarification:  # the model chose to ask instead of guessing
            extra["clarification"] = clarification
            error_type, error_message = "needs_clarification", clarification
            break
        problem = validate(sql)
        if problem:
            error_type, error_message = "validation_failed", problem
        else:
            try:
                columns, rows = execute(schema, sql, url)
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
                    **extra,
                    "error_type": None,
                    "error_message": None,
                }
            except DB_ERRORS as e:
                error_type, error_message = "execution_error", str(e)
        # Self-correction: show the model what went wrong and ask again.
        messages += [
            {"role": "assistant", "content": reply},
            {"role": "user", "content": f"That query failed: {error_message}\nFix it. Reply in the same format: the SQL block, then the EXPLANATION line."},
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
        **extra,
        "error_type": error_type,
        "error_message": error_message,
    }


# ── Accuracy evaluation ─────────────────────────────────────────────────────
def results_match(gold_rows, pred_rows):
    """Execution match: same row count, and every gold column's values appear as some predicted column."""
    # shortcut: columns are compared independently (extra columns and column order are allowed); fine for this eval set
    norm = lambda v: str(round(float(v), 2)) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else str(v)
    columns = lambda rows: [sorted(map(norm, col)) for col in zip(*rows)]
    return len(gold_rows) == len(pred_rows) and all(c in columns(pred_rows) for c in columns(gold_rows))


def run_eval():
    cases = json.loads(EVAL_SET.read_text(encoding="utf-8"))
    results = []
    for case in cases:
        _, gold = execute(case["schema"], case["sql"])
        try:
            r = run_query(case["question"], case["schema"], allow_clarify=False, use_memory=False)
        except RuntimeError as e:
            r = {"success": False, "sql": "", "attempts": 0, "latency_ms": 0, "error_message": str(e), "api_error": True}
        passed = r["success"] and results_match([tuple(x.values()) for x in gold], [tuple(x.values()) for x in r["rows"]])
        results.append({"schema": case["schema"], "question": case["question"], "passed": passed,
                        "api_error": r.get("api_error", False),
                        "attempts": r["attempts"], "latency_ms": r["latency_ms"], "sql": r["sql"],
                        "error": r.get("error_message") or ("" if passed else "Result differs from the expected answer")})
        print(f"{'PASS' if passed else 'ERROR' if r.get('api_error') else 'FAIL'}  [{case['schema']}] {case['question']}")
    scored = [r for r in results if not r["api_error"]]  # API outages are reported, not counted as wrong answers
    n = len(scored) or 1
    summary = {
        "model": LLM_MODEL,
        "run_at": time.strftime("%Y-%m-%d %H:%M"),
        "cases": len(results),
        "api_errors": len(results) - len(scored),
        "accuracy": round(sum(r["passed"] for r in scored) / n, 3),
        "first_attempt_accuracy": round(sum(r["passed"] and r["attempts"] == 1 for r in scored) / n, 3),
        "rescued_by_correction": sum(r["passed"] and r["attempts"] > 1 for r in scored),
        "avg_latency_ms": round(sum(r["latency_ms"] for r in scored) / n, 1),
        "results": results,
    }
    DATA_DIR.mkdir(exist_ok=True)
    EVAL_RESULTS.write_text(json.dumps(summary, indent=2, default=str))
    print(f"\nAccuracy {summary['accuracy']:.0%} ({sum(r['passed'] for r in scored)}/{len(scored)}), "
          f"first try {summary['first_attempt_accuracy']:.0%}, rescued by self-correction: {summary['rescued_by_correction']}, "
          f"API errors: {summary['api_errors']}")
    return summary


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
        if path == "/eval":
            if not EVAL_RESULTS.exists():
                return self.send_json(404, {"detail": "No accuracy run yet. Run: python app.py --eval"})
            return self.send_json(200, json.loads(EVAL_RESULTS.read_text()))
        if path == "/health":
            return self.send_json(200, {
                "status": "ok",
                "schemas_available": SCHEMAS,
                "live_configured": bool(GROQ_API_KEY) or LOCAL_LLM,
                "local_llm": LOCAL_LLM,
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

    def read_source(self):
        """Parse the JSON body; return (body, schema, url) or send an error and return None."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            schema = str(body.get("schema_name", "ecommerce"))
            url = str(body.get("database_url") or "").strip()
        except (ValueError, TypeError, AttributeError):
            return self.send_json(422, {"detail": "Invalid JSON body."})
        if len(url) > 1000:
            return self.send_json(422, {"detail": "database_url is too long."})
        if not url and schema not in SCHEMAS:
            return self.send_json(400, {"detail": f"Unknown schema '{schema}'. Available: {SCHEMAS}"})
        return body, schema, url

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/feedback":
            return self.feedback()
        if path == "/glossary":
            return self.glossary()
        if path != "/query":
            return self.send_json(404, {"detail": "Not found"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
            question = str(req.get("question", "")).strip()
            schema = str(req.get("schema_name", "ecommerce"))
            max_attempts = int(req.get("max_attempts", 3))
            url = str(req.get("database_url") or "").strip()
            private = bool(req.get("private", False))
            history = [{k: str(t.get(k) or "")[:4000] for k in ("question", "sql", "clarification")}
                       for t in (req.get("history") or [])[-MAX_HISTORY:] if isinstance(t, dict) and t.get("question")]
        except (ValueError, TypeError, AttributeError):
            return self.send_json(422, {"detail": "Invalid JSON body."})
        if not question or len(question) > 2000:
            return self.send_json(422, {"detail": "question must be 1-2000 characters."})
        if len(url) > 1000:
            return self.send_json(422, {"detail": "database_url is too long."})
        if not url and schema not in SCHEMAS:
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
            return self.send_json(200, run_query(question, schema, max_attempts, url or None, private, history=history))
        except ValueError as e:
            return self.send_json(400, {"detail": str(e)})
        except RuntimeError as e:
            return self.send_json(503, {"detail": str(e)})

    def feedback(self):
        """A thumbs-up saves the question->SQL pair as an example for similar questions; thumbs-down removes it."""
        parsed = self.read_source()
        if not parsed:
            return
        body, schema, url = parsed
        question, sql = str(body.get("question", "")).strip(), str(body.get("sql", "")).strip()
        if not question or len(question) > 2000:
            return self.send_json(422, {"detail": "question must be 1-2000 characters."})
        source = source_key(schema, url)
        if not body.get("helpful"):
            forget_example(source, question)
            return self.send_json(200, {"saved": False})
        if validate(sql):  # only safe, read-only SQL ever goes back into a prompt
            return self.send_json(422, {"detail": "Only a valid SELECT query can be saved."})
        return self.send_json(200, {"saved": True, "examples": save_example(source, question, sql)})

    def glossary(self):
        """Read the business definitions for a source, or save them when 'text' is sent."""
        parsed = self.read_source()
        if not parsed:
            return
        body, schema, url = parsed
        source = source_key(schema, url)
        if "text" in body:
            text = str(body["text"])
            if len(text) > 4000:
                return self.send_json(422, {"detail": "Keep definitions under 4,000 characters."})
            set_glossary(source, text)
        return self.send_json(200, {"text": get_glossary(source)})

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} - {fmt % args}")


if __name__ == "__main__":
    build_databases()
    if "--eval" in sys.argv:
        run_eval()
        sys.exit(0)
    print(f"QueryMind running on http://{HOST}:{PORT}  (provider={LLM_PROVIDER}, model={LLM_MODEL})")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
