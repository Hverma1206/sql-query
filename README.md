# QueryMind: simple edition

Ask questions about a database in plain English. An LLM (DeepSeek through an OpenAI-compatible API) writes the SQL, the app checks it, runs it read-only, and shows the results with the SQL used.

![QueryMind answering a question](docs/screenshot.png)

This is a stripped-down version of [Saksham-Palmia/querymind](https://github.com/Saksham-Palmia/querymind) (MIT):

| Original | This version |
| --- | --- |
| Docker Compose | none, just `python app.py` |
| PostgreSQL | SQLite (built-in) |
| ChromaDB + sentence-transformers schema retrieval | the whole schema goes in the prompt (it's small) |
| LangGraph / LangChain agents | one plain retry loop |
| FastAPI + ~15 pip packages | Python standard library only, **no `pip install`** |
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

`GET /health` lists the schemas and shows whether a key is configured.

## Sample data

- **ecommerce**: customers, categories, products, orders, order_items, reviews, payments
- **library**: books, members, loans, fines

To add your own: drop a `database/<name>.sql` file and add `<name>` to `SCHEMAS` in `app.py`.
