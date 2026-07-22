# BBA Paper Browser

A small read-only website for browsing BBA paper databases.

The first version supports:

- switching between General, Metabolomics, Proteomics, and Transcriptomics;
- browsing paper metadata;
- searching by title, DOI, PMCID, PMID, or journal;
- opening a paper detail page;
- viewing authors, identifiers, metrics, and artifacts;
- downloading existing paper artifacts when a file URI or source URL is available.
- optional global AI chat backed by DeepSeek, restricted to stored database content.

## Local setup

```bash
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy config.example.json config.json
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Open:

```text
http://127.0.0.1:8000
```

## Configuration

Do not commit `config.json`. It may contain server paths or credentials.

Use `config.example.json` as the public template.

Optional access protection can be enabled with the `BBA_BROWSER_PASSWORD`
environment variable. Keep the real password on the server, not in GitHub.

Optional AI chat can be enabled with:

```bash
DEEPSEEK_API_KEY=your-server-side-key
DEEPSEEK_BASE_URL=https://api.deepseek.com
DEEPSEEK_MODEL=deepseek-v4-flash
```

The chat feature retrieves stored paper context first and asks the model to
answer only from that context. If no context is found or no API key is set, it
returns a JSON refusal instead of inventing an answer.
