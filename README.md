# QueryMind: simple edition

Ask questions about **your own database** (SQLite, PostgreSQL or MySQL) in plain English. An LLM (DeepSeek through an OpenAI-compatible API) writes the SQL, the app checks it, runs it read-only, and shows the results with the SQL used.

![QueryMind answering a question](docs/screenshot.png)

This is a stripped-down version of [Saksham-Palmia/querymind](https://github.com/Saksham-Palmia/querymind) (MIT):

| Original | This version |
| --- | --- |
| Docker Compose | none, just `python app.py` |
| PostgreSQL only | SQLite samples built in, plus your own SQLite / PostgreSQL / MySQL |
| ChromaDB + sentence-transformers schema retrieval | the whole schema goes in the prompt (it's small) |
| LangGraph / LangChain agents | one plain retry loop |
| FastAPI + ~15 pip packages | Python standard library only, **no `pip install`** (one optional driver for Postgres/MySQL) |
| `.env` config | hardcoded at the top of `app.py` |

## Run

Requires Python 3.9+.

```bash
python app.py
```

Open http://127.0.0.1:8000. On first start it builds `data/ecommerce.db` and `data/library.db` from `database/*.sql`. Delete `data/` to reset them.

## Config

At the top of `app.py`:

```python
LLM_PROVIDER = "deepseek"
LLM_MODEL = "deepseek-v4.1-flash"
DEEPSEEK_API_KEY = ""          # put your key here, or export DEEPSEEK_API_KEY
DEEPSEEK_BASE_URL = "https://opencode.ai/inference/openai/v1"
```

Each one can be overridden by an environment variable with the same name. So can `HOST` and `PORT`.

## Use your own database

Click **+ Connect database** in the sidebar. You have three options.

**1. Upload a SQLite file.** Pick a `.db` or `.sqlite` file. No setup needed. It's saved in `data/uploads/` and comes back after a restart.

**2. Paste a connection URL.** It's kept in memory until the server restarts.

| Database | URL | Extra install |
| --- | --- | --- |
| PostgreSQL | `postgresql://user:password@host:5432/dbname` | `pip install psycopg2-binary` |
| MySQL / MariaDB | `mysql://user:password@host:3306/dbname` | `pip install pymysql` |
| SQLite file on the server | `sqlite:///path/to/file.db` (or just the path) | none |

URL-encode special characters in the password (`@` is `%40`, `:` is `%3A`). For a Unix socket in Postgres, add `?host=/var/run/postgresql`. All non-system Postgres schemas are read; tables outside `public` show as `schema.table`.

**3. Hardcode it in `app.py`.** It loads on every start:

```python
DATABASES = {
    "shop": "postgresql://readonly:secret@localhost:5432/shop",
    "crm":  "mysql://readonly:secret@localhost:3306/crm",
}
```

Don't commit real passwords to a public repo. Use `os.environ["SHOP_DB_URL"]` instead.

**What happens when you connect.** QueryMind reads the table and column names, the foreign keys, and 2 example rows per table (first 40 tables). That text goes to the LLM with each question. Your data stays in your database, but the schema and those example rows are sent to the LLM provider.

### Safety

- Every connection is **read-only at the database level**:
  - SQLite opens the file in `mode=ro`.
  - PostgreSQL uses `default_transaction_read_only=on`.
  - MySQL uses `SET SESSION TRANSACTION READ ONLY`.

  A `DELETE` or `CREATE` fails even if it gets past the checks. This was tested with users who do have write permission.
- Generated SQL must also be a single `SELECT`/`WITH` with no write or file-access keywords.
- Statements time out after 15 s (Postgres/MySQL), and results are capped at 1,000 rows.
- Still, **give it a read-only database user**: `GRANT SELECT` only.
- The server listens on `127.0.0.1` by default. If you set `HOST=0.0.0.0`, anyone who can reach it can connect databases and run queries, so don't do that on a shared network.

![Querying your own PostgreSQL database](docs/own-database.png)

## How a query works

```
question -> prompt (schema + example rows) -> LLM -> SQL
         -> validate (single SELECT/WITH, no write keywords)
         -> run on a read-only SQLite connection
         -> on error: send the error back to the LLM and retry (up to max_attempts, default 3)
```

## API

```bash
curl -X POST http://127.0.0.1:8000/query \
  -H "Content-Type: application/json" \
  -d '{"question":"Which products have low stock?","schema_name":"ecommerce","max_attempts":3}'
```

| Endpoint | Body | Does |
| --- | --- | --- |
| `POST /query` | `{"question", "schema_name", "max_attempts"}` | ask a question |
| `POST /connect` | `{"name", "url"}` | add a database by URL |
| `POST /upload?name=mydb` | raw SQLite file bytes | add an uploaded SQLite file |
| `POST /disconnect` | `{"name"}` | remove a database you added (your database itself is untouched) |
| `GET /health` | | lists databases, their dialect and tables |

```bash
curl -X POST http://127.0.0.1:8000/connect -H "Content-Type: application/json" \
  -d '{"name":"shop","url":"postgresql://readonly:secret@localhost:5432/shop"}'
curl -X POST "http://127.0.0.1:8000/upload?name=movies" --data-binary @movies.db
```

## Sample data

- **ecommerce**: customers, categories, products, orders, order_items, reviews, payments
- **library**: books, members, loans, fines
