# PaySplit API

**An automated salary distribution backend built with FastAPI, Python and PostgreSQL.**

PaySplit is a backend API that enables users to receive their salary into a dedicated salary account and automatically distribute the funds according to predefined financial rules. Users can allocate portions of their salary to personal wallets and beneficiaries, while the system manages transaction records, ledger entries, payment processing and reconciliation.

**Live API:** https://paysplit-api.pxxl.click  
**Interactive API Documentation:** https://paysplit-api.pxxl.click/docs  
**Alternative API Documentation:** https://paysplit-api.pxxl.click/redoc

---

## Table of Contents

- [Overview](#overview)
- [Core Features](#core-features)
- [How It Works](#how-it-works)
- [Technology Stack](#technology-stack)
- [Architecture](#architecture)
- [Getting Started](#getting-started)
- [Environment Configuration](#environment-configuration)
- [API Documentation](#api-documentation)
- [Database Migrations](#database-migrations)
- [Running Tests](#running-tests)
- [Deployment](#deployment)
- [Security and Reliability](#security-and-reliability)

---

## Overview

PaySplit addresses the challenge of manually managing salary payments and recurring financial allocations.

Instead of manually transferring money after receiving a salary, users can configure allocation rules in advance. When an eligible salary payment is received, PaySplit processes the configured rules and distributes the funds accordingly.

The system is designed around:

- Automated salary distribution.
- Configurable wallet and beneficiary allocations.
- Identity verification and access control.
- Reliable payment processing.
- Double-entry financial ledger management.
- Transaction tracking and reconciliation.

PaySplit is delivered as a RESTful API. Its endpoints can be accessed through the interactive Swagger documentation or external HTTP clients.

## Core Features

### 1. Authentication and Account Management
- User registration and login.
- JWT-based authentication.
- Email verification.
- Password reset functionality.
- User profile management.

### 2. Identity Verification (KYC)
- Identity verification integration with Prembly.
- Support for identity verification workflows involving BVN and NIN.
- Liveness verification integration.
- Administrative KYC review and approval.
- KYC enforcement before restricted financial operations.

### 3. Salary Account Provisioning
- Dedicated salary account provisioning through the payment provider integration.
- Salary account information retrieval.
- Salary account balance tracking.
- Salary account provisioning restricted to eligible, KYC-approved users.

### 4. Wallet Management
- Creation and management of user wallets.
- Wallet balance tracking.
- Salary allocation into designated wallets.
- Ledger-backed financial records.

### 5. Beneficiary Management
- Beneficiary creation and management.
- Supported bank listing.
- Bank account resolution and name verification.
- Verification when bank details are created or updated.

### 6. Automated Salary Splitting
- Configurable salary distribution rules.
- Fixed-amount allocations.
- Percentage-based allocations.
- Wallet and beneficiary destinations.
- Split previews and manual execution.
- Automatic processing when eligible salary payments are received.

### 7. Payment Processing
- Flutterwave payment integration.
- Salary payment webhook processing.
- Webhook signature verification.
- Beneficiary transfer processing.
- Idempotency protections against duplicate processing.
- Transfer status tracking.

### 8. Financial Ledger
- Double-entry ledger architecture.
- Transaction recording.
- Account balance tracking.
- Financial consistency checks.
- Reversal handling for failed transfers.

### 9. Reconciliation
- Background reconciliation of pending transfers.
- Provider status verification.
- Settlement of confirmed successful transfers.
- Reversal of confirmed failed transfers.
- Handling of uncertain transactions without automatically resending potentially completed payments.
- Administrative reconciliation endpoints and exception monitoring.

### 10. Transaction History and Documents
- Paginated transaction history.
- Transaction filtering and search.
- CSV account statements.
- PDF account statements.
- PDF transaction receipts.

### 11. Notifications and Background Processing
- Email notifications through Resend.
- Notification event tracking.
- Email outbox processing.
- Scheduled reconciliation and notification jobs.

### 12. Administrative Operations
- KYC review and management.
- Reconciliation monitoring.
- Administrative financial operations and oversight.

---

## How It Works

The main salary distribution workflow follows these stages:

1. **Registration:** A user creates an account and verifies their email address.
2. **Identity verification:** The user completes the required KYC process.
3. **Salary account:** An eligible user provisions a dedicated salary account.
4. **Wallet and beneficiary setup:** The user creates wallets and adds verified beneficiaries.
5. **Allocation rules:** The user configures fixed-amount or percentage-based distribution rules.
6. **Salary payment:** The payment provider sends a salary payment notification through the configured webhook.
7. **Automatic distribution:** PaySplit validates the payment and processes the eligible allocation rules.
8. **Ledger recording:** Financial movements are recorded in the double-entry ledger.
9. **Reconciliation:** Background jobs verify outstanding transfers against provider records.
10. **Transaction tracking:** Users can access transaction history, statements and receipts.

The expected salary date is an estimate and does not independently trigger a salary split. Actual processing is tied to confirmed salary payment events.

---

## Technology Stack

| Technology | Purpose |
|---|---|
| Python | Primary programming language |
| FastAPI | REST API framework |
| SQLAlchemy | Database ORM |
| PostgreSQL | Production relational database |
| SQLite | Local development database option |
| Alembic | Database migration management |
| Pydantic | Data validation and settings |
| JWT | Authentication |
| Flutterwave | Payment and transfer integration |
| Prembly | Identity verification integration |
| Resend | Email delivery |
| APScheduler | Background scheduled jobs |
| ReportLab | PDF document generation |
| Pytest | Automated testing |
| Docker | Application containerization |
| Pxxl | Application hosting and deployment |

---

## Architecture

The application follows a modular backend structure.

```text
paysplit-api/
│
├── app/
│   ├── routers/
│   │   ├── auth.py
│   │   ├── beneficiaries.py
│   │   ├── dashboard.py
│   │   ├── kyc.py
│   │   ├── notifications.py
│   │   ├── profile.py
│   │   ├── rules.py
│   │   ├── splits.py
│   │   ├── transactions.py
│   │   ├── wallets.py
│   │   └── webhooks.py
│   │
│   ├── main.py
│   ├── config.py
│   ├── db.py
│   ├── documents.py
│   ├── ledger.py
│   └── scheduler.py
│
├── migrations/
│   └── versions/
│
├── tests/
│
├── .env.example
├── alembic.ini
├── Dockerfile
├── requirements.txt
└── README.md
```

The application separates API routes, business logic, database operations, payment integrations, background jobs and automated tests.

---

## Getting Started

### Prerequisites

Ensure you have the following installed:

- Python 3.12
- Git
- PostgreSQL (for PostgreSQL-based development) or SQLite
- A terminal or command-line interface

### 1. Clone the Repository

```bash
git clone https://github.com/prince-dev147/paysplit-api.git
```

Navigate into the project:

```bash
cd paysplit-api
```

### 2. Create a Virtual Environment

**Windows PowerShell:**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

**Linux/macOS:**

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 3. Install Dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure Environment Variables

Create a local environment file:

**Windows PowerShell:**

```powershell
Copy-Item .env.example .env
```

**Linux/macOS:**

```bash
cp .env.example .env
```

Open `.env` and configure the required values.

### 5. Run Database Migrations

```bash
alembic upgrade head
```

The application also initializes missing application tables during startup.

### 6. Start the Application

```bash
uvicorn app.main:app --reload
```

The API will be available at:

```text
http://127.0.0.1:8000
```

Open the interactive API documentation:

```text
http://127.0.0.1:8000/docs
```

---

## Environment Configuration

PaySplit uses environment variables for application settings and external service credentials.

| Variable | Description |
|---|---|
| `ENVIRONMENT` | Application environment |
| `DATABASE_URL` | Database connection string |
| `JWT_SECRET` | Secret used for JWT authentication |
| `FRONTEND_BASE_URL` | Frontend base URL for application links |
| `RATE_LIMIT_ENABLED` | Enables or disables rate limiting |
| `ADMIN_EMAIL` | Initial administrator email |
| `ADMIN_PASSWORD` | Initial administrator password |
| `FLUTTERWAVE_SECRET_KEY` | Flutterwave API secret |
| `FLUTTERWAVE_WEBHOOK_HASH` | Flutterwave webhook verification secret |
| `PAYOUT_MODE` | Payment execution mode |
| `PREMBLY_SECRET_KEY` | Prembly secret API key |
| `PREMBLY_PUBLIC_KEY` | Prembly public API key |
| `RESEND_API_KEY` | Resend email API key |
| `EMAIL_FROM` | Sender email address |

Refer to `.env.example` for the configuration template.

**Security requirements:**
- Never commit `.env` to GitHub.
- Use strong, randomly generated secrets.
- Production `JWT_SECRET` must contain at least 32 characters.
- Keep payment and identity verification credentials private.
- Configure provider webhook credentials correctly.

---

## API Documentation

PaySplit uses FastAPI's automatically generated OpenAPI documentation.

The interactive documentation provides access to available endpoints, request schemas, response formats and API testing.

**Production documentation:**

- Swagger UI: https://paysplit-api.pxxl.click/docs
- ReDoc: https://paysplit-api.pxxl.click/redoc
- OpenAPI schema: https://paysplit-api.pxxl.click/openapi.json

The API is organized into functional groups, including:

- Authentication
- KYC
- Profile
- Salary accounts
- Wallets
- Beneficiaries
- Split rules
- Split execution
- Transactions
- Webhooks
- Notifications
- Administration
- Reconciliation

### Health Check

The application exposes a health endpoint:

```http
GET /health
```

Example response:

```json
{
  "status": "ok",
  "environment": "production"
}
```

---

## Database Migrations

PaySplit uses Alembic to manage database schema versions.

Generate a migration after changing SQLAlchemy models:

```bash
alembic revision --autogenerate -m "describe schema change"
```

Review the generated migration before applying it.

Apply pending migrations:

```bash
alembic upgrade head
```

The deployment configuration runs pending migrations through its pre-deployment command.

---

## Running Tests

PaySplit uses Pytest for automated testing.

Run the test suite:

```bash
pytest -q
```

The tests cover key application areas, including:

- Authentication and account operations.
- KYC and access enforcement.
- Wallets and beneficiaries.
- Salary splitting and allocation rules.
- Payment processing and webhook handling.
- Ledger integrity.
- Reconciliation.
- Notifications.
- Transaction documents.

---

## Deployment

The application is deployed on Pxxl and uses PostgreSQL through Neon.

**Production API:**

https://paysplit-api.pxxl.click

The deployment uses:

- Python 3.12.
- Dependencies installed from `requirements.txt`.
- Alembic pre-deployment migrations.
- Uvicorn as the ASGI application server.
- Environment-based configuration.
- PostgreSQL for persistent application data.

The application includes a Dockerfile for containerized deployment.

---

## Security and Reliability

PaySplit incorporates several safeguards for financial operations:

- JWT-protected user endpoints.
- KYC enforcement for restricted operations.
- Verified beneficiary bank details.
- Webhook signature verification.
- Idempotent payment processing.
- Double-entry ledger recording.
- Transaction reversal handling.
- Reconciliation of uncertain and pending transfers.
- Environment-based secrets management.
- API rate limiting.

Financial amounts are represented as integer kobo to avoid floating-point precision errors.

Percentage-based allocation rules use basis points:

```text
10% = 1000 basis points
```

---

## Project Status

PaySplit is an actively developed backend API project. Its core modules include authentication, identity verification, salary account provisioning, automated salary allocation, payment processing, ledger management, reconciliation and transaction documentation.

The project includes an automated test suite and a deployed API with interactive documentation.

---

## Author

**Prince Odeje**

GitHub: [@prince-dev147](https://github.com/prince-dev147)

**Repository:** https://github.com/prince-dev147/paysplit-api

---

*PaySplit — Automating how salary is distributed, recorded and reconciled.*