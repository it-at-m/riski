# RISKI Backend

## Quick Start

1. **Install dependencies**

    ```powershell
    uv sync
    ```

2. **Copy the local config template**

    ```powershell
    Copy-Item .\.env.example .\.env -Force
    ```

3. **Run the application**

    ```powershell
    uv run main.py
    ```

4. **Run the tests (coverage enabled by default)**

    ```powershell
    uv run pytest
    ```
## MCP integration

FastMCP runs in the existing FastAPI process, using Streamable HTTP at `/mcp` (default port 8080). The default tool `retrieve_munich_ris_documents` wraps the new read-only `POST /api/retrieval` endpoint and shares the agent's retrieval implementation, database, embedding model and timeout configuration. It returns relevance-filtered documents and linked Stadtratsanträge by default, not the agent's generated answer. The existing AG-UI stream is unchanged. Set `check_documents=false` to return unfiltered similarity candidates instead. The REST/MCP check reuses the agent's `check_document` node, relevance model, Langfuse prompt (including its local fallback) and 10,000-character snippet. Its semaphore limits concurrent checks across REST/MCP requests according to `RISKI_BACKEND__CHECK_DOCUMENT_MAX_CONCURRENCY`; agent concurrency is separate. The original checker retains documents on handled LLM/prompt failures (fail-open); `is_checked` means attempted, not necessarily successfully verified. Read `relevance_reason` for the decision or fallback explanation. `candidate_count` and `excluded_count` refer only to this search, not the full RIS corpus.

### Install and run

The new dependency is pinned to the same FastMCP version as the supplied DLF reference. **Regenerate `uv.lock` before building**: this backend-only archive cannot resolve its local dependency `../riski-core`. In the complete repository:

```sh
cd riski-backend
uv lock
uv sync --locked
uv run main.py
uv run pytest
```

### Client configuration (MUCGPT)

```yaml
MCP:
  SOURCES:
    RISKI:
      url: "http://host.docker.internal:8080/mcp"
      transport: "streamable_http"
```

Use `http://localhost:8080/mcp` for a client running directly on the same host, or the RISKI service hostname on a shared container network. The server must bind to a reachable interface for external clients.

### REST example

```sh
curl -X POST http://localhost:8080/api/retrieval \
  -H 'Content-Type: application/json' \
  -d '{"query":"Radverkehr in München","result":"full","check_documents":true}'
```

`minimal` (default) returns references with null `page_content`; `full` includes retrieved text. Cite the returned RIS source references when available; the API uses the stored metadata `id` and does not fabricate missing URLs. Results are limited by the existing `top_k_docs` configuration.

### Endpoint allowlist

Set `MCP_ENDPOINTS` in the environment (or the `.env` loaded by `main.py`). Default:

```dotenv
MCP_ENDPOINTS='[{"method":"POST","path":"/api/retrieval"}]'
```

`[]` exposes no MCP tools or resources; it does not disable REST routes. Only exact method/path pairs from OpenAPI are accepted. Invalid entries fail at app creation. Restart after changes. Do not expose the streaming AG-UI endpoint as an ordinary MCP tool. Keep existing API routes and `/mcp` behind appropriate platform authentication, authorization and rate limits. No new authentication mechanism is included. Disabling Swagger does not disable MCP.
