# AI Helpdesk Bot

A multi-company AI helpdesk platform that combines conversational AI, company-specific knowledge retrieval, historical ticket intelligence, and structured support-ticket workflows.

Repository: https://github.com/dharn0907/AI-Helpdesk-Bot

## Project at a glance

The platform has three main user-facing applications backed by a Python API:

- **Customer chat** – lets customers ask general questions and get support.
- **Agent frontend** – provides the support-agent interface.
- **Internal platform dashboard** – provides platform-level administration and monitoring.
- **FastAPI backend** – handles conversations, AI orchestration, knowledge retrieval, ticket workflows, authentication, and persistence.

The application is designed for multiple client companies. Company and chatbot context must be applied to knowledge retrieval and ticket operations so one tenant's information is not exposed to another.

## Main capabilities

### Conversational AI

- Maintains conversation context and routes customer messages to the appropriate workflow.
- Uses a first-level BERT intent classifier together with LLM-based conversation understanding.
- Uses a configurable Gemini model for response generation and selected interpretation tasks; the model is selected through backend configuration/environment settings.
- Uses company bot instructions to guide tone, scope, and handoff behavior.
- Uses Zep memory integration for conversation context where configured.

### Separate knowledge sources

The knowledge-base workflow supports separate knowledge sources for different purposes:

- **General KB** – company, product, and service information for ordinary questions.
- **Ticket KB** – support policies, troubleshooting, returns/replacements, and issue-resolution material used in support workflows.

The intended routing is to retrieve from the source relevant to the current request rather than loading every knowledge record for every message. Uploaded knowledge and retrieval must remain scoped to the relevant company/chatbot.

### Support investigation and ticket intake

The support workflow is designed to establish that the customer has a genuine support issue before creating a ticket. Depending on the company's intake configuration, it can:

1. Recognize a support request or complaint.
2. Collect the customer details required by that company (for example, email or phone).
3. Ask relevant follow-up questions to understand what happened.
4. Validate the issue against the company's supported business domain and available context.
5. Check for related or duplicate tickets.
6. Create a support ticket when the information is sufficient and the workflow permits it.

Ticket intake requirements and conversation behavior are configurable through company settings where supported. A customer asking a general question, greeting the bot, or discussing an unrelated order action should not automatically be treated as a request to cancel a support ticket.

### Historical ticket intelligence

- Uses semantic retrieval to find relevant previous support cases.
- Can retrieve approved/resolved solutions to help answer similar customer problems.
- Uses similarity and duplicate-detection checks to reduce unnecessary repeat tickets.
- Retrieval results are supporting context, not proof that two customer issues have the same cause.

### Company and platform management

- Company-specific chatbot configuration and knowledge management.
- Company-scoped ticket and conversation operations.
- Company authentication and administration routes.
- Internal administration APIs and a separate internal dashboard.

### MCP integration

The project includes a Model Context Protocol (MCP) server for exposing selected helpdesk capabilities to compatible clients. The server validates company/chatbot scope for operations that access tenant data.

## Architecture

```mermaid
flowchart TD
    C[Customer] --> UI[Customer Chat]
    A[Support Agent] --> AF[Agent Frontend]
    UI --> API[FastAPI Backend]
    AF --> API
    ID[Internal Dashboard] --> IA[Internal Admin APIs]
    IA --> API
    API --> CONV[Conversation State and Memory]
    CONV --> INTENT[BERT Intent Classification]
    INTENT --> LLM[LLM Conversation Understanding]
    LLM --> ROUTE{Request Type}
    ROUTE -->|General question| GKB[General Knowledge Base]
    ROUTE -->|Support issue| TKB[Ticket Knowledge Base]
    ROUTE -->|Ticket workflow| INTAKE[Customer Details and Issue Investigation]
    GKB --> RESP[Response Generation]
    TKB --> RESP
    INTAKE --> CHECK[Issue Validation and Duplicate Checks]
    CHECK --> TICKET[Ticket Records]
    RESP --> UI
    API <--> MCP[MCP Client / MCP Server]
    API <--> DB[(Database)]
```

## Technology stack

| Area | Technology |
|---|---|
| Customer chat | React, Vite, JavaScript |
| Agent frontend | React, Vite, React Router |
| Internal dashboard | React, Vite |
| Backend/API | Python, FastAPI, Uvicorn |
| Intent classification | BERT via Hugging Face Transformers and PyTorch |
| LLM | Gemini API, selected through configuration |
| Semantic retrieval | Sentence Transformers / embeddings |
| Conversation memory | Zep integration (when configured) |
| Database | SQLAlchemy with the configured database; PostgreSQL is used in the deployment setup |
| MCP | Python MCP SDK / FastMCP |
| OCR | Backend image/OCR services (dependency/configuration dependent) |

## Repository structure

```text
AI-Helpdesk-Bot/
├── backend/
│   ├── main.py
│   ├── ai_models/             # Intent model and training code
│   ├── data/                  # Model training data (where included)
│   ├── database/              # Database connection and ORM models
│   ├── mcp_server/            # MCP server
│   ├── routes/                # FastAPI route modules
│   ├── services/              # LLM, retrieval, ticket, memory, and support logic
│   ├── tests/                 # Backend tests
│   └── requirements.txt
├── frontend/                  # Customer-facing chat application
├── agent-frontend/             # Support-agent application
├── internal-dashboard/         # Internal platform dashboard
└── README.md
```

The repository may contain additional modules and assets. Local virtual environments, secrets, model checkpoints, and generated files should not be committed unless intentionally versioned.

## Requirements

- Windows 10/11 (the commands below use PowerShell; adapt paths/commands for other operating systems).
- Python 3.11 for the current development setup.
- Node.js and npm.
- Git.
- Access credentials for the configured Gemini model and other external services used by your environment.
- Database credentials and a reachable database.
- Optional/configuration-dependent services such as Zep and OCR dependencies.

## Setup

### 1. Clone the repository

```powershell
git clone https://github.com/dharn0907/AI-Helpdesk-Bot.git
cd AI-Helpdesk-Bot
```

### 2. Create or activate the backend environment

```powershell
cd backend
py -3.11 -m venv venv
.\venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt
```

The dependency manifest may not include every optional or locally used package yet. If startup reports a missing module, install the corresponding project dependency and keep the dependency manifest in sync.

### 3. Configure environment variables

Create the backend `.env` file in the location expected by the backend configuration. Configure the required values for:

- Gemini API credentials and the selected model.
- Database connection.
- Zep or other memory services, if enabled.
- Any other integrations enabled in your deployment.

Use placeholder values in any example environment file. Never commit API keys, passwords, OTP secrets, SMTP credentials, or production connection strings.


#### Optional GPT fallback

Gemini remains the primary provider. The backend lazily invokes GPT only when a Gemini request fails, times out, returns an empty response, or fails the relevant structured-output validation. The fallback is integrated into knowledge-retrieval planning, conversation classification, customer-response generation, and company-domain validation.

To enable GPT fallback, add these entries to the backend `.env` file:

```env
OPENAI_API_KEY=your_openai_api_key
OPENAI_MODEL=gpt-4o-mini
```

Use a model available to your OpenAI API account. The OpenAI API is usage-billed; ChatGPT subscription access does not include API credits. Keep the real key private and do not commit it.

If either variable is absent, the application continues using Gemini and its existing safe handling for invalid responses. GPT is initialized only when fallback is needed, with a 30-second request timeout.

### 4. Install frontend dependencies

Open a separate PowerShell terminal for each frontend:

```powershell
cd D:\bot\AI-Helpdesk-Bot\frontend
npm install
```

```powershell
cd D:\bot\AI-Helpdesk-Bot\agent-frontend
npm install
```

```powershell
cd D:\bot\AI-Helpdesk-Bot\internal-dashboard
npm install
```

## Run locally

Start each required process in its own terminal.

### Backend API

```powershell
cd D:\bot\AI-Helpdesk-Bot\backend
.\venv\Scripts\python.exe -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

- API base URL: http://127.0.0.1:8000
- API documentation (when enabled): http://127.0.0.1:8000/docs

### Customer chat

```powershell
cd D:\bot\AI-Helpdesk-Bot\frontend
npm run dev
```

Open the local URL printed by Vite.

### Agent frontend

```powershell
cd D:\bot\AI-Helpdesk-Bot\agent-frontend
npm run dev
```

Open the local URL printed by Vite.

### Internal dashboard

```powershell
cd D:\bot\AI-Helpdesk-Bot\internal-dashboard
npm run dev
```

Open the local URL printed by Vite. The internal dashboard currently uses Vite's configured host/port settings; use the URL shown in its terminal.

### MCP server

The MCP server is a separate process when the running backend/client configuration requires it:

```powershell
cd D:\bot\AI-Helpdesk-Bot\backend
.\venv\Scripts\python.exe -m mcp_server.server
```

The MCP server is configured for local port `8001`. Start it in a separate terminal and check its output for startup errors.

## Train the first-level intent classifier

The repository contains training code for the BERT first-level intent classifier under `backend/ai_models`. Training uses the dataset configured by the training script and writes model artifacts to the configured model directory.

Before training:

- Activate the backend virtual environment.
- Confirm the training dataset exists at the path expected by the script.
- Ensure the required ML packages are installed.
- Keep a backup of a working model checkpoint before replacing it.

Use the training script or PowerShell helper provided in the current branch. Training duration depends on dataset size, hardware, and whether CUDA is available.

## Tests and validation

Run backend tests from the backend directory using the project's virtual environment:

```powershell
cd D:\bot\AI-Helpdesk-Bot\backend
.\venv\Scripts\python.exe -m pytest
```

For a focused ticket-conversation test, if the test module exists in the checkout:

```powershell
.\venv\Scripts\python.exe -m pytest tests\test_ticket_conversation.py -q
```

Useful syntax/import check:

```powershell
.\venv\Scripts\python.exe -m compileall -q .
```

Run the relevant frontend build before shipping frontend changes:

```powershell
npm run build
```

## Configuration and data safety

- Keep secrets in environment variables or local `.env` files.
- Do not commit customer personal data, production database dumps, credentials, or private uploaded knowledge-base files.
- Scope company data access by the authenticated company and the relevant chatbot.
- Test tenant isolation when changing knowledge retrieval, ticket retrieval, or MCP tools.
- Treat LLM output and retrieved historical content as untrusted input; validate important workflow decisions in backend logic.
- Keep local virtual environments, caches, and generated model files out of Git unless intentionally required.

## Troubleshooting

### Backend fails to start

- Run it from the `backend` directory.
- Use `backend\venv\Scripts\python.exe`, not an unrelated global Python installation.
- Check missing dependencies, environment variables, database connectivity, and the traceback.
- Confirm port `8000` is not already in use.

### Frontend cannot reach the API

- Confirm the backend is running on the expected host and port.
- Check the frontend API base URL and CORS configuration.
- Inspect the browser console and Network panel for the failing request.

### BERT model loads on CPU instead of CUDA

- Check that the active virtual environment has a CUDA-enabled PyTorch build compatible with the installed NVIDIA driver.
- Run the application with the backend virtual-environment Python.
- Review startup logs to confirm the device selected by the classifier.

### Gemini requests fail

- Confirm the API key and selected model are configured correctly.
- Check provider availability, quota, and network connectivity.
- A temporary provider-side 5xx response may require retrying later or selecting another supported model.

### MCP server does not start

- Run the command from the `backend` directory.
- Use the virtual-environment Python executable.
- Confirm the MCP package is installed and port `8001` is available.

## Important implementation notes

- The README describes the intended application architecture; exact optional integrations depend on environment configuration.
- Do not assume that a ticket should be created from a vague message alone. Complaint validation and required intake details are part of the support workflow.
- A customer order cancellation and cancellation of a helpdesk ticket are different actions and must be interpreted separately.
- A similar historical ticket should not be treated as an exact match without checking the current customer's issue.
- Tenant isolation is a core requirement for all company-scoped data.

## Development workflow

1. Create or switch to a feature branch.
2. Make a focused change and add/update tests for the affected workflow.
3. Run the relevant backend tests and frontend build.
4. Review the diff for secrets, customer data, generated files, and unrelated changes.
5. Commit with a descriptive message and push the branch.

## Project

**AI Helpdesk Bot**  
https://github.com/dharn0907/AI-Helpdesk-Bot
