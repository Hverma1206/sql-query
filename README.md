# QueryMind: simple edition

Ask questions about a database in plain English. An LLM (Groq, or any OpenAI-compatible API) writes the SQL, the app checks it, runs it read-only, and answers in a chat with the results, the SQL, and a plain-English explanation.

## What makes it different

Most text-to-SQL tools focus on translation. QueryMind focuses on whether you can trust the answer:

- **Explains every answer.** Each result comes with a one-line plain-English description of what the query computed, so you can spot a wrong interpretation without reading SQL.
- **Asks instead of guessing.** If a question is ambiguous or can't be answered from the schema, it asks a clarifying question. Reply in the chat and it continues.
- **Follow-up questions.** "Only show the ones with more than 2" works, because recent turns are sent with each question.
- **Learns from your feedback.** Marking an answer *Correct* saves the question and SQL. Similar questions later get it as an example. Marking it *Wrong* removes it.
- **Business definitions.** Write terms like `active customer = ordered in the last 90 days` in Settings. They're added to every prompt for that database.
- **Private mode.** Sends only table and column names to the model, never row values. Point `GROQ_BASE_URL` at a local model (e.g. Ollama) and nothing leaves your machine.
- **Measured accuracy.** `python app.py --eval` scores the model on a fixed test set and the result shows in Settings.
- **One file, no installs.** Python standard library only. Postgres support is the one optional package.

![QueryMind answering a question](docs/screenshot.png)

This is a stripped-down version of [Saksham-Palmia/querymind](https://github.com/Saksham-Palmia/querymind) (MIT):

| Original | This version |
| --- | --- |
| Docker Compose | none, just `python app.py` |
| PostgreSQL | SQLite (built-in) |
| ChromaDB + sentence-transformers schema retrieval | the whole schema goes in the prompt (it's small) |
| LangGraph / LangChain agents | one plain retry loop |
| FastAPI + ~15 pip packages | Python standard library only, **no `pip install`** |
| `.env` config | a tiny stdlib `.env` reader in `app.py` |

## Run

Requires Python 3.9+.

```bash
python app.py
```

Open http://127.0.0.1:8000. On first start it builds `data/ecommerce.db` and `data/library.db` from `database/*.sql`. Delete `data/` to reset them.

## Config

Put these in `.env` next to `app.py` (it's gitignored):

```
LLM_PROVIDER=groq
GROQ_API_KEY=gsk_...
GROQ_MODEL_NAME=openai/gpt-oss-120b
```

Real environment variables take precedence over `.env`. `GROQ_BASE_URL`, `HOST` and `PORT` can be overridden too. Other keys in `.env` (Postgres, Chroma, OpenAI) are ignored by this app.

## Connect your own database

Open **Settings** and use the *Your database* box. Leave it empty to query the bundled samples, or enter:

- `sqlite:////absolute/path/to/file.db` for a SQLite file on the machine running `app.py`
- `postgresql://user:password@host:5432/dbname` for Postgres. This needs one extra package: `pip install "psycopg[binary]"`

The connection is read-only: SQLite files open in `mode=ro`, and Postgres runs each statement in a read-only transaction with a 15 s timeout. Only the first 50 tables go into the prompt. The URL is sent to the local server with each query and is never stored. Anyone who can reach the server can make it open local SQLite files or connect to any host, so keep `HOST=127.0.0.1` (the default).

## Local model (nothing leaves your machine)

```
GROQ_BASE_URL=http://localhost:11434/v1
GROQ_MODEL_NAME=qwen2.5-coder:7b
```

No API key is needed when the URL is `localhost`. Combine with Private mode for fully offline use.

## Accuracy

```bash
python app.py --eval
```

Runs the questions in `database/eval.json` against the sample databases and compares results with the expected answers (same rows; extra columns are allowed). Results are saved to `data/eval.json` and shown in Settings. Rate-limit errors are retried and reported separately, not counted as wrong answers. Add your own cases to `database/eval.json`.

## Tests

```bash
python -m unittest test_app
```

Offline checks for reply parsing, result matching, memory, chat history and SQL validation. No API calls.

## How a query works

```
question (+ recent chat turns, business definitions, similar saved examples)
         -> prompt (schema + example rows, or schema only in private mode) -> LLM
         -> SQL + explanation, or a clarifying question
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

Optional fields: `database_url`, `private` (true/false), `history` (list of `{question, sql}` or `{question, clarification}`).

- `POST /feedback` with `{question, sql, helpful}` saves or removes an example.
- `POST /glossary` with `{schema_name}` reads definitions; add `text` to save them.
- `GET /eval` returns the last accuracy run.
- `GET /health` lists the schemas and shows whether a key is configured.

Saved examples and definitions live in `data/memory.db`. URLs are stored only as a hash without the password.

## Sample data

- **ecommerce**: customers, categories, products, orders, order_items, reviews, payments
- **library**: books, members, loans, fines

To add your own: drop a `database/<name>.sql` file and add `<name>` to `SCHEMAS` in `app.py`.
