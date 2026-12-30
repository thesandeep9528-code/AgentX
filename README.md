# AgentX

AgentX is an Autonomous Multi-Tool AI Agent project intended to use OpenAI and the Model Context Protocol (MCP).

## Development phase

Phase 1 initialized the project structure and environment configuration. Phase 2 adds four independent MCP servers. Agent planning, client orchestration, and the UI remain future work.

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

Existing environment variables take precedence over `.env`. Credentials are optional in Phase 1. Keep `.env` private and never commit it.

## Startup

```powershell
python main.py
```

The startup status displays whether each credential is configured without printing its value.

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

Set `WEB_SEARCH_API_KEY` to a [Brave Search API](https://api-dashboard.search.brave.com/documentation/services/web-search) key for web search. Webpage extraction accepts public HTTPS URLs. Summaries use the first three sentences of supplied text.

Set `AMADEUS_CLIENT_ID` and `AMADEUS_CLIENT_SECRET` for [Amadeus Self-Service](https://developers.amadeus.com/) requests. Travel uses the Amadeus test endpoint, whose inventory may be limited. Search returns provider offers for one adult. Airline lookup accepts a two-character IATA code. Missing credentials produce structured errors.

Reports are saved under `generated_reports/` using simple filenames. Existing files are never overwritten. Excel input is a list of rows.

The test suite includes real stdio MCP sessions for all four servers, local report generation, and mocked provider responses. Live provider verification requires valid credentials.

## Phase 3 planning

The planner discovers tools from the four MCP servers and requests a JSON plan from OpenAI. It validates tool names, literal arguments, dependencies, and the step limit. Planning never executes tools.

Set `OPENAI_API_KEY` in your private `.env` or environment. Optional settings are `MODEL_NAME` (default `gpt-4.1-mini`) and `AGENTX_MAX_PLAN_STEPS` (default 12, range 1–100).

```powershell
python -m agent.planner "Calculate the total of 1200, 2500 and 800."
python -m unittest discover -s tests -v
```

Plans include a generated task ID, status, objective, steps, and clarification questions. A clarification response has no steps. Each step names its server and tool and declares dependencies. Steps at the same dependency depth are marked parallel when there are multiple steps. These markings are planning metadata only.

Dependent arguments can reference a direct dependency using `{"$from_step":"s1","path":"/results"}`. Optional `"format":"json"` describes serialization to text. Optional `"format":"rows","fields":["title","url"]` describes a header row and ordered values from a list of objects. These references are declarative. A future executor must resolve them and validate the resulting arguments before calling a tool. Their actual result values cannot be verified during planning.

The live OpenAI test runs when a key is configured and may incur API charges. Without a key, it is skipped. The example scenarios use mocked model responses alongside real MCP discovery.
