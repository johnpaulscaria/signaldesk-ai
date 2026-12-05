# SignalDesk AI

AI-assisted account research and sales intelligence prototype.

## Streamlit Community Cloud setup

Add these secrets in App settings → Secrets:

```toml
SUPABASE_URL = "https://njiofnywjbwinfqsmtdt.supabase.co"
SUPABASE_PUBLISHABLE_KEY = "YOUR_SUPABASE_PUBLISHABLE_KEY"
# Optional: without this, users can use Demo mode without Gemini API calls.
GEMINI_API_KEY = "YOUR_GEMINI_API_KEY"
```

Use only the Supabase publishable key in this app. Never add a service-role or secret key.

Users create an account with email and password. Reports are stored in Supabase and protected by row-level security so each user can access only their own records. Enable email confirmation in Supabase Auth for account verification.

Gemini is optional: Demo mode uses sample data and does not call an AI API. Live analysis requires a Gemini API key and is subject to that provider's usage limits.

## Local setup

```bash
pip install -r requirements.txt
streamlit run app.py
```

Set the same values in `.streamlit/secrets.toml` for local development.