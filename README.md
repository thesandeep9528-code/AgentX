# AgentX

AgentX is an Autonomous Multi-Tool AI Agent project intended to use OpenAI and the Model Context Protocol (MCP).

## Development phase

Phase 1 initializes the project structure and environment configuration. MCP servers, agent logic, tool calling, and the UI are reserved for future phases.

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
