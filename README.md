# LedgrFlow

**Your money, simplified.** A personal finance tracker for daily expenses, income, bills and debts, built as an installable Progressive Web App.

Live app: https://financetrackerapp.pythonanywhere.com

This repository is a public snapshot of the app's source, published for portfolio review. Internal notes and deployment details are not included, and no secrets are stored here: every key is read from the environment.

## What it does

- **Quick recording** of expenses and income
- **Bills and debts** with due dates, reminders and a calendar feed
- **Budgets and analytics** with charts by category and period
- **Private and secure**: hashed passwords, CSRF protection, rate limits, an optional app lock and account deletion
- **Installable** on iOS and Android as a PWA, with web push notifications

## Stack

Python and Flask, SQLite, server-rendered templates with Bootstrap, Chart.js and Turbo, a service worker for the PWA, and Brevo for password-reset email.

## Run it locally

Requires Python 3.12.

```bash
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env          # then fill in SECRET_KEY
export LEDGRFLOW_DEV=1        # local HTTP; leave unset in production
flask --app app run
```

`.env.example` documents every setting. Only `SECRET_KEY` is required; email, web push and the owner dashboard switch on when their settings are present.

## Tests

```bash
pytest -q
```

The suite covers authentication, permissions, money arithmetic, recurring schedules, the calendar feed, security headers and XSS escaping.

---

Built by Eli John Fajilagot with Claude and ChatGPT/Codex. Portfolio: https://elijohnf-portfolio.netlify.app
