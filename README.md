# AgentX

AgentX is an Autonomous Multi-Tool AI Agent project intended to use OpenAI and the Model Context Protocol (MCP).

## Development phase

Phases 1–11 provide the project setup, MCP servers, planning and execution,
monitoring, document intelligence, remote MCP configuration, and security
controls. Phase 12 integrates and prepares the existing application for
deployment; external production services and deployment verification remain
outstanding as described below.

## Tech stack

Python, OpenAI SDK, MCP SDK, python-dotenv, Streamlit, pandas, openpyxl, and ReportLab.

## Installation

Create and activate a virtual environment in PowerShell, then install dependencies.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

## Environment setup

Optionally copy the example file and fill in credentials when needed.

```powershell
Copy-Item .env.example .env
```

Existing environment variables take precedence over `.env`. Keep `.env` private
and never commit it. OpenAI credentials are needed for natural-language task
planning; provider credentials are needed only for their corresponding tools.

## Startup

```powershell
python -m streamlit run ui/app.py
```

For a credential-presence check that never prints values, run `python main.py`.
The read-only execution monitor is available separately with
`python -m streamlit run ui/monitor.py`.

## Tests

```powershell
python -m unittest discover -s tests
```

## Phase 2 MCP servers

Run each server from the project root in its own process. These commands use stdio, so an MCP client should launch them and communicate over stdin and stdout.

```powershell
python -m mcp_servers.research_server
python -m mcp_servers.travel_server
python -m mcp_servers.document_server
python -m mcp_servers.utility_server
```

| Server | Tools |
| --- | --- |
| Research | `web_search`, `extract_webpage`, `summarize_sources` |
| Travel | `search_flights`, `compare_flights`, `get_airline_details` |
| Documents | `create_pdf`, `create_excel`, `save_report` |
| Utilities | `calculate`, `get_current_date`, `format_data` |

Set `TAVILY_API_KEY` for Tavily search, or `WEB_SEARCH_API_KEY` for a [Brave Search API](https://api-dashboard.search.brave.com/documentation/services/web-search) key. Tavily is preferred when both are configured. Webpage extraction accepts public HTTPS URLs. Summaries use the first three sentences of supplied text.

Set `SERPAPI_KEY` to enable real one-way Google Flights searches through SerpApi. Results include actual provider prices, airlines, itinerary details, and any booking URLs or tokens supplied by SerpApi. Flight comparison does not need provider credentials. `get_airline_details` remains an optional Amadeus Self-Service lookup and requires both `AMADEUS_CLIENT_ID` and `AMADEUS_CLIENT_SECRET`; missing provider credentials disable only the corresponding tools. SerpApi is called through the existing `httpx` dependency, so no additional SDK is needed.

Reports are saved under `generated_reports/` using simple filenames. Existing files are never overwritten. Excel input is a list of rows.

The test suite includes real stdio MCP sessions for all four servers, local report generation, and mocked provider responses. Live provider verification requires valid credentials.

## Phase 3 planning

The planner discovers tools from the four MCP servers and requests a JSON plan from OpenAI. It validates tool names, literal arguments, dependencies, and the step limit. The planner itself never executes tools.

Set `OPENAI_API_KEY` in your private `.env` or environment. Optional settings are `MODEL_NAME` (default `gpt-4.1-mini`) and `AGENTX_MAX_PLAN_STEPS` (default 12, range 1–100).

```powershell
python -m agent.planner "Calculate the total of 1200, 2500 and 800."
python -m unittest discover -s tests -v
```

## Phase 11 security and deployment readiness

User accounts use scrypt password hashes and opaque database-backed sessions.
Task history is scoped to the authenticated account. Production task queues,
session stores, and object storage require PostgreSQL and private S3-compatible
storage. Unknown remote MCP tools require approval. See
[`security/SECURITY_AUDIT.md`](security/SECURITY_AUDIT.md) and the deployment
checklist and Vercel audit under `deployment/`.

Run local checks with

```powershell
python -m security.security_audit
python -m deployment.vercel_audit
python -m unittest discover -s tests -v
```

The project is not production-ready while no shared history/event store exists, the
worker/MCP/UI services are not hosted, and the dependency advisory for
Pillow 13.0.0 remains unresolved. Production task streaming is disabled until
the shared event store is implemented.

Plans include a generated task ID, status, objective, steps, and clarification questions. A clarification response has no steps. Each step names its server and tool and declares dependencies. Steps at the same dependency depth are marked parallel when there are multiple steps. These markings are planning metadata only.

Dependent arguments can reference a direct dependency using `{"$from_step":"s1","path":"/results"}`. Optional `"format":"json"` serializes a result to text. Optional `"format":"rows","fields":["title","url"]` creates a header row and ordered values from a list of objects. The executor resolves these references and validates the resulting arguments before calling a tool. Their actual result values cannot be verified during planning.

The live OpenAI test runs when a key is configured and may incur API charges. Without a key, it is skipped. The example scenarios use mocked model responses alongside real MCP discovery.

## Phase 4 execution

The executor runs validated plans through live stdio MCP sessions. It schedules ready steps concurrently, resolves references from completed steps, and skips dependents of failed steps. A planning and assessment loop can request additional plans until the objective is complete, clarification is needed, or the iteration limit is reached.

```powershell
python -m agent.executor --instruction "Calculate the total of 1200, 2500 and 800."
python -m agent.executor --plan-file plan.json
python -m unittest discover -s tests -v
```

Instruction execution requires an OpenAI key. A saved Phase 3 plan can execute without one if its tools have the credentials they need. Execution may create report files and call external APIs.

The defaults are `AGENTX_MAX_EXECUTION_ITERATIONS=3`, `AGENTX_TOOL_TIMEOUT_SECONDS=60`, and `AGENTX_MAX_TOOL_RETRIES=2`. Retries apply to explicit transient tool failures. Timeouts and disconnections can leave the outcome unknown, so the executor does not automatically retry them.

SQLite records are stored in `database/agentx_execution.sqlite3`. They include actual invocation inputs and outputs and may contain sensitive information. The database is excluded from Git. In-process consumers can subscribe to structured events through `EventManager.subscribe()`. Slow subscribers can detect dropped events using sequence numbers.

Live provider and OpenAI tests require credentials. Automated execution tests use real MCP sessions for local tools and explicit fixtures for external search and flight responses.

## Phase 5 monitoring

Start the read-only monitor from the project root in one terminal.

```powershell
python -m streamlit run ui/monitor.py
```

Run an execution in another terminal.

```powershell
python -m agent.executor --instruction "Calculate the total of 1200, 2500 and 800."
python -m agent.executor --plan-file plan.json
```

The instruction command requires an OpenAI key. A saved plan can run independently of OpenAI. Each saved task ID should be unique in the execution database.

### Event flow

1. The executor emits events around actual step transitions, MCP calls, retries and task completion.
2. The MCP server manager reports connection attempts, discoveries, actual pings and disconnections.
3. The event manager redacts and bounds monitoring payloads, delivers events to asynchronous subscribers, and journals them in the existing SQLite database.
4. The Streamlit view reads the journal and execution records through a read-only connection. It reconstructs the timeline and step dependencies from recorded activity.

Live updates use Streamlit's [fragment refresh](https://docs.streamlit.io/develop/api-reference/execution-flow/st.fragment) every two seconds while enabled. This is local SQLite polling across processes, so updates can lag by roughly one interval. Turning live updates off stops the timer. Closing the browser leaves the executor running, and reopening the view loads persisted history. The monitor does not launch tasks.

Server connections are reported as stale when no successful interaction has been recorded for 60 seconds. A process crash can leave a task marked running in the last recorded state. History from earlier phases remains available, including legacy invocation records without timeline events.

Monitoring storage failures produce a warning and disable persistence for that run while execution continues. Keep the database private. New records redact common credential fields and configured secrets, and the view also redacts legacy records. Unrecognized secrets in arbitrary text may still require manual review.

Run the regression and monitoring tests with `python -m unittest discover -s tests -v`.

## Phase 6 application

Activate the environment and start the main interface from the project root.

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
python -m streamlit run ui/app.py
```

Skip the copy command if `.env` already exists. Set `OPENAI_API_KEY` privately before submitting a task. Web search accepts `TAVILY_API_KEY` or `WEB_SEARCH_API_KEY` (Brave Search). Flight search uses `SERPAPI_KEY`; Amadeus credentials remain optional for airline details.

The interface submits a durable SQLite job and starts a separate worker. The worker discovers MCP tools, plans and validates steps, executes calls through stdio, and processes the recorded results. The interface reads the execution journal for progress and displays verified report downloads. Closing the browser leaves the worker running while the machine remains available. A worker or machine interruption can leave a stale job requiring a new submission.

Clarification creates a linked job with the original context and completed results. Review the new instruction before continuing. The planner is instructed to avoid repeating completed actions.

### Action approvals

Reviewed local research, travel lookup, utility, and report tools can run automatically. The approval policy in `agent/approval.py` requires explicit approval for every other tool. Each approval is bound to a particular step and argument digest, expires after 15 minutes, and can be rejected in the interface. A command-line execution without an approval handler refuses such actions. Review new server tools before adding them to the automatic policy.

### Results and history

The result processor uses recorded tool outputs for the final response and source list. PDF, Excel and text downloads are offered only for existing files inside `generated_reports/`. Legacy task history remains available. The database and generated reports are local and excluded from Git.

Run Phase 6 tests with

```powershell
python -m unittest discover -s tests -p test_application.py -v
python -m unittest discover -s tests -v
```

Automated integration tests use real local MCP servers and report generation. Model responses and external search responses are controlled test fixtures. Live OpenAI and provider requests require configured credentials.

## Phase 7 autonomous correction

The executor plans from the original instruction and discovered MCP schemas, executes
validated steps over stdio, then evaluates the recorded evidence. The evaluator
validates structured model assessments and checks outputs, requested report files,
source attribution and basic consistency. Conflicting evidence is reported.
Model confidence is advisory and does not establish correctness.

When evidence is incomplete, the correction layer classifies failures and supplies
the next planning round with the observed results and recovery options. Plans can
reference completed steps from earlier rounds. Identical attempted calls are
blocked, and only reviewed read-only tools are eligible for automatic transient
retries. External actions still require explicit approval. Missing information
can pause a task for clarification, with completed steps recovered from its
recorded parent task on continuation.

`AGENTX_MAX_EXECUTION_ITERATIONS` bounds planning and correction rounds.
Task-scoped plans, steps, evaluations, corrections and final status are stored in
the existing local SQLite database. Monitoring displays actual evaluation and
correction events. Keep the database private because task content may be sensitive.
Source consistency checks are basic and cannot independently verify every claim.

Run the Phase 7 tests and full regression with

```powershell
python -m unittest discover -s tests -p test_phase7.py -v
python -m unittest discover -s tests -v
```

The tests use scripted model responses and local MCP sessions. Live model and
external provider calls require the corresponding credentials.

## Phase 8 research and source intelligence

The planner decomposes research objectives into queries and selects discovered MCP
tools. Tavily supplies real search results when `TAVILY_API_KEY` is configured;
Brave Search is also supported with `WEB_SEARCH_API_KEY`. `web_search` accepts a query string or a JSON array of up to five
queries. The HTTPS extractor preserves available page metadata and restricts
requests to public addresses, bounded downloads and redirects.

The executor passes actual search and extraction results to
`services/research_engine.py`. It deduplicates URLs, groups similar content,
assesses observable source properties and matches claims against extracted text.
Research context and gaps feed the Phase 7 evaluator and replanner. Requested
research PDFs and Excel workbooks are rendered from collected evidence and
written through the document MCP server. Research events appear in the activity
timeline. Task-scoped metadata and verification results are stored in SQLite.
Extracted text is archived by content hash under the ignored
`database/research_sources/` directory, with short excerpts and references in
execution records.

### Research limitations

Text matching establishes what a source says, not whether it is true. Search
snippets remain unverified until extraction. Domain reputation is unknown unless
independently established, and similar pages may share an original report.
Different URLs alone do not establish independent corroboration. Contradiction
detection uses limited textual and numeric comparisons and can miss paraphrases.
Dates and authors may be absent or inaccurate. Review important claims against
primary sources. The local archive may contain sensitive page content.

Run the offline tests with

```powershell
python -m unittest discover -s tests -p test_phase8.py -v
python -m unittest discover -s tests -v
```

To opt into live public-page and Brave tests

```powershell
$env:AGENTX_LIVE_RESEARCH = "1"
python -m unittest discover -s tests -p test_phase8.py -k live -v
Remove-Item Env:AGENTX_LIVE_RESEARCH
```

Live search requires a Brave key and may consume provider quota. Live webpage
tests require outbound HTTPS access. Offline provider fixtures exercise the MCP
execution path without claiming to be real web evidence.

## Phase 10 remote MCP and deployment preparation

Local development keeps the existing stdio MCP servers. Remote integrations
use the official MCP Python SDK's Streamable HTTP transport and are configured
in `config/mcp_servers.yaml`. Entries are disabled by default. Configure an
HTTPS endpoint and, when required, an environment variable name for a bearer
token. Keep token values in the deployment secret store, never in YAML. Remote
server names qualify tools in the registry, so two servers can safely expose a
tool with the same name. Descriptions and results from remote servers are
untrusted input; existing schema validation and the Phase 6 approval gate still
apply. OAuth flows and GitHub, Gmail, Calendar, Slack, Notion, and other named
providers are not implemented or claimed as working integrations.

For local development, leave `AGENTX_ENABLE_LOCAL_MCP=1` and add a remote YAML
entry only when its actual server is available. Start AgentX as before:

```powershell
python -m streamlit run ui/app.py
```

The separate FastAPI entrypoint is `api/index.py` and can be inspected locally
with `uvicorn api.index:app --host 127.0.0.1 --port 8000`. It exposes
`GET /api/health`, authenticated `POST /api/tasks`, and authenticated task
status and history reads. Register or log in to create a session before using
task routes; the API uses an HttpOnly session cookie. Submit requests with a
unique `Idempotency-Key` header. Task submissions go to the
configured durable queue; an independently deployed worker must claim and
execute queued jobs. No in-memory background task is presented as durable.
When external object storage is configured, generated reports return a
`storage://reports/...` reference that the authenticated
`GET /api/files/reports/{key}` route can retrieve.
Apply edge-level rate limiting in production because the API's small local
request guard does not coordinate across serverless instances.

Run a worker in a separate long-lived service after configuring the same queue
backend and database:

```powershell
python -m services.task_worker
```

The worker leases jobs from PostgreSQL in production. An expired running task
is failed for review rather than replayed because the prior tool outcome may be
unknown. Interactive approval responses are not yet connected to the stateless
task API; gated tools fail closed in that worker path until a shared approval
service is added. The local Streamlit worker uses its SQLite approval store.

### Production infrastructure and limits

`services/storage_interface.py` provides local SQLite and PostgreSQL plus
S3-compatible object storage adapters. `services/task_queue.py` provides a
durable local SQLite queue and a PostgreSQL queue using leased `SKIP LOCKED`
claims. Apply `database/postgres_schema.sql` before using the PostgreSQL
adapters. Production mode (`VERCEL=1` or `AGENTX_ENV=production`) rejects local
storage and local queue selections. Configure `DATABASE_URL`,
`AGENTX_STORAGE_BACKEND=postgres_s3`, `AGENTX_QUEUE_BACKEND=postgres`,
`AGENTX_OBJECT_STORAGE_BUCKET`, and the cloud provider's credentials in the
deployment secret store. Use managed PostgreSQL and a separately hosted
S3-compatible object service. These adapters are not provisioned by this
repository.

The current Streamlit interface, Phase 9 upload paths, report paths, and
execution/event history remain local-development components. They have not
been migrated to the new production storage adapters. Do not deploy those
flows to ephemeral serverless filesystem storage. The new API is a backend
starting point, not a Vercel frontend replacement. A Vercel frontend migration
can keep the Streamlit app for local use and add a separate React/Next.js UI
that calls the stateless API. The root `vercel.json` routes requests to
`api/index.py` with `@vercel/python`; its build and FastAPI adapter behavior
have not been verified on a deployed Vercel project.

Remote MCP servers must be hosted separately with HTTPS, their own
authentication, health checks, and capacity limits. This repository does not
host, provision, or provide credentials for any remote provider. Health checks
probe configured MCP endpoints and external adapters; they do not infer that
an unconfigured service is healthy.

The local event stream uses persisted SQLite event-journal row IDs as SSE
`Last-Event-ID` cursors, so a local client can reconnect and request missed
events. The production SSE route intentionally returns 503 until a shared
PostgreSQL event repository is wired into the executor. Vercel function
duration and streaming limits vary by plan and deployment settings; verify
them against the selected plan, and use a separately hosted worker/event
service for long tasks and cross-instance streaming. No production worker or
shared event repository is included yet.

Install dependencies and run the Phase 10 and full suites with:

```powershell
python -m pip install -r requirements.txt
python -m unittest tests.test_phase10 -v
python -m unittest discover -s tests -v
```

## Phase 9 document understanding

The main AgentX interface accepts multiple PDF, DOCX, TXT, CSV, XLSX, PPTX, and
JSON files up to `AGENTX_MAX_DOCUMENT_SIZE_MB` each. The interface validates the file content before
starting a job and shows filenames, with a remove action for pending uploads.
Files are stored under a random per-task directory in the ignored
`database/uploads/` tree. The planner receives opaque document IDs and the task
ID. MCP tools enforce task ownership and never accept an arbitrary filesystem
path.

The document MCP server exposes `inspect_document`, `search_document`,
`extract_document_data`, and `compare_documents_tool`. It extracts page,
slide, sheet, table, or section locations, then splits text into overlapping
chunks. Search retrieves matching chunks for document questions. The client can
ask OpenAI to summarize or answer from those retrieved passages. Citations must
match a retrieved location and exact passage. Tables and document comparisons
keep references to their original files. Upload, validation, extraction,
retrieval, analysis, and comparison events appear in the activity timeline.
Chunk size, chunk overlap, and upload limit are configurable with
`AGENTX_DOCUMENT_CHUNK_SIZE`, `AGENTX_DOCUMENT_CHUNK_OVERLAP`, and
`AGENTX_MAX_DOCUMENT_SIZE_MB`.

PDF text extraction does not include OCR for scanned pages. Password-protected
or corrupt documents are reported as extraction failures. PPTX speaker notes
and embedded images are not extracted. Very large Office archive expansions
are rejected. Questions and comparisons use text retrieval and ordering, so
visual formatting, meaning-level changes, and complex spreadsheet formulas may
be missed. OpenAI interpretations are labeled separately from extracted text.
Uploaded document text is treated as untrusted input. Upload and research
archives are local sensitive data, excluded from Git, and should be removed
according to your retention needs.

Install document dependencies and run Phase 9 tests with

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -p test_phase9.py -v
python -m unittest discover -s tests -v
```

## Phase 12 integration and deployment status

The local Streamlit UI, local application worker, planner, executor, MCP
discovery, execution history, and approval prompt are wired together. API
requests use authenticated sessions and queue tasks for a separately running
worker. The API request-size middleware now applies its configured body limit
for valid `Content-Length` values as well as the streaming body limit.

The deployment configuration is present in `vercel.json`, and
`deployment/vercel_audit.py` records which requirements remain blocked. The
configuration has not been built or deployed to Vercel. Production still needs
a shared execution/event history repository, separately hosted queue worker,
remote MCP servers, Streamlit UI, PostgreSQL, private object storage, and an
edge rate limiter. Production SSE remains disabled until shared event storage
is available. Interactive approvals are supported in the local Streamlit flow;
the production queue worker currently fails closed for approval-gated tools.

Live OpenAI, Brave Search, Amadeus, PostgreSQL, object storage, remote MCP, and
full UI/API end-to-end workflows require credentials or services not available
in this workspace. The Phase 12 checks run here are summarized in the delivery
report; a passing local check does not establish production readiness.

## Phase 14 basic persistent memory

`services/memory_store.py` stores owner-scoped conversation turns, named user
preferences, and completed task summaries. It uses PostgreSQL through the
existing `DATABASE_URL` in production and `AGENTX_MEMORY_DB` SQLite storage in
local development. Apply the updated `database/postgres_schema.sql` before
using production memory. Memory is loaded into the planner's existing context
on each task; preferences are guidance, while prior summaries are not treated
as evidence for new factual claims. The local UI exposes saved memory and a
clear action; authenticated API clients can use `GET /api/memory`,
`PUT /api/memory/preferences`, and `DELETE /api/memory`.

Run memory tests with:

```powershell
python -m unittest tests.test_memory -v
```

## Simple voice interaction

The main Streamlit app offers one-shot browser speech recognition when the
browser supports the Web Speech API. Select **Start voice input**, speak, then
review or edit the transcript in the normal task instruction field before
running it through the existing AgentX pipeline. If the browser speech service
cannot connect, the same recording falls back to transcription through the
existing OpenAI credential (`OPENAI_API_KEY`); stop recording to submit the
audio. A separate recorded-audio fallback is also available. Stop and retry
controls and microphone error messages are included.

Completed assistant responses have an optional **Speak response** button using
the browser's SpeechSynthesis API. This voice playback does not call an external
speech provider. OpenAI is only used for the recorded-audio transcription
fallback; no new provider or credential is required.

Run voice service and planner handoff tests with:

```powershell
python -m unittest tests.test_voice -v
```

## Workspace UI

The main workspace and execution monitor use Streamlit (`ui/app.py` and
`ui/monitor.py`). They run with `python -m streamlit run ui/app.py` and
`python -m streamlit run ui/monitor.py`. Streamlit is hosted separately from
the Vercel FastAPI function in `api/index.py`. If the UI must be served from
Vercel, a React/Next.js frontend would need to be built against the existing
authenticated API; that framework migration has not been performed.
