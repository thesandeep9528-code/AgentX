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
