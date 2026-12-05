

import os
import json
import re
import hashlib
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote
from datetime import datetime, timezone

import requests
import streamlit as st
from google import genai
from google.genai import types, errors


# =====================================================
# 1. CONFIGURATION
# =====================================================

st.set_page_config(
    page_title="SignalDesk AI",
    page_icon="🎯",
    layout="wide"
)

# Keep the primary model configurable in Streamlit Cloud / environment variables.
# Gemini 3.8 Flash remains the primary model; the fallback is used only for
# temporary service-capacity errors (503), not for invalid keys or bad requests.
MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")
FALLBACK_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.6-flash")
TRANSIENT_HTTP_CODES = {408, 429, 500, 502, 503, 504}

try:
    API_KEY = st.secrets.get(
        "GEMINI_API_KEY",
        os.getenv("GEMINI_API_KEY", "")
    )
except Exception:
    API_KEY = os.getenv("GEMINI_API_KEY", "")


# =====================================================
# 1A. AUTHENTICATION AND PRIVATE WORKSPACES
# =====================================================
try:
    SUPABASE_URL = st.secrets["SUPABASE_URL"]
    SUPABASE_KEY = st.secrets["SUPABASE_PUBLISHABLE_KEY"]
except Exception:
    st.error("Supabase is not configured yet. Add SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY to Streamlit Community Cloud → App settings → Secrets.")
    st.stop()

from supabase import create_client

# Keep Supabase auth state isolated per Streamlit browser session.
if "_sd_supabase_client" not in st.session_state:
    st.session_state["_sd_supabase_client"] = create_client(SUPABASE_URL, SUPABASE_KEY)
supabase = st.session_state["_sd_supabase_client"]

DAILY_REPORT_LIMIT = 3

def daily_report_count(user_id):
    day_start = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    ).isoformat()
    rows = (supabase.table("reports")
            .select("id")
            .eq("user_id", user_id)
            .gte("created_at", day_start)
            .limit(DAILY_REPORT_LIMIT + 1)
            .execute().data or [])
    return len(rows)

def persist_auth_session(session):
    st.session_state["sd_access_token"] = session.access_token
    st.session_state["sd_refresh_token"] = session.refresh_token

def current_user():
    access = st.session_state.get("sd_access_token")
    refresh = st.session_state.get("sd_refresh_token")
    if not access or not refresh:
        return None
    try:
        response = supabase.auth.set_session(access, refresh)
        if response and getattr(response, "session", None):
            persist_auth_session(response.session)
        return supabase.auth.get_user().user
    except Exception:
        st.session_state.pop("sd_access_token", None)
        st.session_state.pop("sd_refresh_token", None)
        return None

def save_report_for_user(report, user_id):
    supabase.table("reports").insert({
        "user_id": user_id,
        "company": report.get("company", "Unknown"),
        "industry": report.get("industry", ""),
        "product_sold": report.get("product_sold", ""),
        "status": report.get("status", "unknown"),
        "report": report
    }).execute()

def load_user_reports():
    return (supabase.table("reports")
            .select("id, company, industry, product_sold, status, created_at, report")
            .order("created_at", desc=True)
            .limit(30)
            .execute().data or [])

user = current_user()
if user is None:
    st.markdown('<div class="sd-eyebrow">AI-POWERED CRM ENRICHMENT WORKSPACE</div>', unsafe_allow_html=True)
    st.markdown('<div class="sd-title">Welcome to SignalDesk AI</div>', unsafe_allow_html=True)
    st.markdown('<div class="sd-description">Create an account to keep your research private and available when you return.</div>', unsafe_allow_html=True)
    auth_mode = st.radio("Account", ["Sign in", "Create account", "Forgot password"], horizontal=True)

    if auth_mode == "Forgot password":
        st.caption("Enter your account email. We will send a recovery code so you can set a new password.")
        with st.form("signaldesk_reset_request_form"):
            reset_email = st.text_input("Account email address", value="").strip()
            reset_submit = st.form_submit_button("Send recovery email", type="primary", use_container_width=True)
        if reset_submit:
            try:
                if not reset_email or "@" not in reset_email:
                    st.error("Enter a valid email address.")
                else:
                    supabase.auth.reset_password_for_email(
                        reset_email,
                        options={"redirect_to": "https://signaldesk-ai-lrjbtizd6e2wgzxqm8yccv.streamlit.app"}
                    )
                    st.session_state["sd_reset_email"] = reset_email
                    st.success("If an account exists for that address, a recovery email has been sent. Check your inbox and spam folder.")
            except Exception as exc:
                st.error(f"Could not send the recovery email: {exc}")

        with st.form("signaldesk_reset_complete_form"):
            st.markdown("**Already received the recovery email?**")
            recovery_email = st.text_input("Account email", value=st.session_state.get("sd_reset_email", ""))
            recovery_code = st.text_input("6-digit recovery code", max_chars=6)
            new_password = st.text_input("New password", type="password")
            confirm_password = st.text_input("Confirm new password", type="password")
            complete_reset = st.form_submit_button("Set new password", type="primary", use_container_width=True)
        if complete_reset:
            try:
                if not recovery_email or not recovery_code or not new_password:
                    st.error("Complete all fields.")
                elif new_password != confirm_password:
                    st.error("The passwords do not match.")
                elif len(new_password) < 8:
                    st.error("Use a password with at least 8 characters.")
                else:
                    verified = supabase.auth.verify_otp({
                        "email": recovery_email.strip(),
                        "token": recovery_code.strip(),
                        "type": "recovery"
                    })
                    if getattr(verified, "session", None):
                        persist_auth_session(verified.session)
                    supabase.auth.update_user({"password": new_password})
                    st.session_state.pop("sd_reset_email", None)
                    st.success("Password updated. You can now sign in with your new password.")
            except Exception as exc:
                st.error(f"Password reset failed: {exc}")

    else:
        with st.form("signaldesk_auth_form"):
            email = st.text_input("Email address")
            password = st.text_input("Password", type="password")
            auth_submit = st.form_submit_button(auth_mode, type="primary", use_container_width=True)
        if auth_submit:
            try:
                if auth_mode == "Create account":
                    result = supabase.auth.sign_up({"email": email.strip(), "password": password})
                    if getattr(result, "session", None):
                        persist_auth_session(result.session)
                        st.success("Account created. You are signed in.")
                        st.rerun()
                    else:
                        st.success("Account created. Check your email for the confirmation link, then return here to sign in.")
                else:
                    result = supabase.auth.sign_in_with_password({"email": email.strip(), "password": password})
                    if result.session:
                        persist_auth_session(result.session)
                        st.rerun()
            except Exception as exc:
                st.error(f"Authentication failed: {exc}")
    st.caption("Each account has its own private reports. Passwords are handled by Supabase Auth. Live beta usage is limited to 3 reports per account per UTC day.")
    st.stop()

with st.sidebar:
    st.caption(f"Signed in as {user.email or 'SignalDesk user'}")
    if st.button("Sign out", use_container_width=True):
        try:
            supabase.auth.sign_out()
        finally:
            st.session_state.pop("sd_access_token", None)
            st.session_state.pop("sd_refresh_token", None)
            st.session_state.pop("latest_report", None)
            st.rerun()
    with st.expander("Your saved research", expanded=False):
        try:
            saved_reports = load_user_reports()
            if saved_reports:
                report_ids = [row["id"] for row in saved_reports]
                report_lookup = {row["id"]: row for row in saved_reports}
                selected_report_id = st.selectbox(
                    "Recent reports",
                    report_ids,
                    format_func=lambda rid: (
                        report_lookup[rid]["company"] + " · " +
                        report_lookup[rid]["created_at"][:10]
                    )
                )
                if st.button("Open saved report", use_container_width=True):
                    st.session_state["latest_report"] = report_lookup[selected_report_id]["report"]
                    st.session_state["_saved_report_started_at"] = st.session_state["latest_report"].get("started_at")
                    st.rerun()
            else:
                st.caption("Your completed research reports will appear here.")
        except Exception as exc:
            st.caption(f"Could not load saved reports: {exc}")

# Custom visual system
st.markdown("""
<style>
@import url('https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;600;700&family=Manrope:wght@500;600;700;800&display=swap');
:root {
  --sd-bg:#080a11; --sd-panel:#101522; --sd-panel-2:#171e2e;
  --sd-border:rgba(157,169,199,.16); --sd-ink:#f2f4fb; --sd-muted:#9aa6bd;
  --sd-purple:#9a8cff; --sd-cyan:#75ddf5; --sd-green:#55dfad;
}
html, body, [class*="css"] { font-family:'DM Sans',sans-serif; }
.stApp { background:radial-gradient(ellipse at 78% -12%, rgba(91,76,180,.22) 0%, transparent 38%), radial-gradient(ellipse at 5% 35%, rgba(35,105,139,.10) 0%, transparent 32%), #080a11; color:var(--sd-ink); }
[data-testid="stHeader"] { background:rgba(8,10,17,.78); backdrop-filter:blur(16px); }
.block-container { max-width:1500px; padding-top:2.1rem; padding-bottom:4rem; }
[data-testid="stSidebar"] { background:linear-gradient(180deg,#0e1220,#090c14); border-right:1px solid var(--sd-border); }
[data-testid="stSidebar"] .block-container { padding-top:1.6rem; }
[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p,
[data-testid="stSidebar"] label { color:var(--sd-ink); }
.sd-brand { display:flex; align-items:center; gap:12px; margin-bottom:1.5rem; }
.sd-logo { background:linear-gradient(135deg,#b4aaff 0%,#7566ef 48%,#477dff 100%); color:#fff; border-radius:15px; width:46px; height:46px; display:flex; align-items:center; justify-content:center; font-size:23px; box-shadow:0 8px 28px #7568e555; }
.sd-brand-name { font-family:Manrope,sans-serif; font-weight:800; font-size:1.38rem; letter-spacing:-.7px; color:#f7f8ff; }
.sd-subtitle,.sd-muted { color:var(--sd-muted); font-size:.88rem; }
.sd-eyebrow { text-transform:uppercase; letter-spacing:2.4px; font-size:.69rem; color:var(--sd-cyan); font-weight:800; }
.sd-title { font-family:Manrope,sans-serif; font-size:2.35rem; font-weight:800; letter-spacing:-1.25px; color:#f7f8ff; margin:.22rem 0 .35rem; }
.sd-description { color:var(--sd-muted); margin-bottom:1.35rem; line-height:1.65; }
.sd-card { background:linear-gradient(145deg,rgba(23,30,47,.92),rgba(13,18,30,.96)); border:1px solid var(--sd-border); border-radius:20px; padding:22px 24px; box-shadow:0 18px 48px rgba(0,0,0,.22), inset 0 1px 0 rgba(255,255,255,.025); height:100%; transition:border-color .2s ease, transform .2s ease; }
.sd-card:hover { border-color:rgba(154,140,255,.34); transform:translateY(-2px); }
.sd-card-title { font-family:Manrope,sans-serif; font-size:1rem; font-weight:750; color:#f0f2ff; margin-bottom:9px; }
.sd-agent-icon { width:42px; height:42px; display:flex; align-items:center; justify-content:center; border-radius:13px; background:#24213e; color:var(--sd-purple); font-size:21px; margin-bottom:12px; border:1px solid #39335f; }
.sd-pill { display:inline-block; padding:4px 10px; border-radius:99px; background:#25213e; color:#b9b0ff; border:1px solid #3b3561; font-size:.75rem; font-weight:700; }
.sd-opportunity { padding:13px 0; border-bottom:1px solid #252b3a; }
.sd-opportunity:last-child { border-bottom:0; }
.stButton > button, .stDownloadButton > button, .stFormSubmitButton > button { border-radius:12px; min-height:46px; font-weight:700; border:1px solid var(--sd-border); background:linear-gradient(145deg,#1a2132,#131a28); color:#edf0fa; transition:all .18s ease; }
.stButton > button[kind="primary"], .stFormSubmitButton > button[kind="primary"] { background:linear-gradient(105deg,#8c7cf6,#5878f5); border:0; color:white; box-shadow:0 8px 24px #6256e644; }
.stButton > button:hover, .stDownloadButton > button:hover { border-color:var(--sd-purple); color:white; transform:translateY(-1px); }
[data-testid="stMetric"] { background:linear-gradient(145deg,rgba(24,31,48,.96),rgba(14,19,31,.96)); border:1px solid var(--sd-border); padding:18px 20px; border-radius:18px; box-shadow:0 12px 30px rgba(0,0,0,.18); }
[data-testid="stMetricLabel"] { color:var(--sd-muted); }
[data-testid="stMetricValue"] { color:#f4f5ff; font-family:Manrope,sans-serif; font-weight:800; }
[data-baseweb="tab-list"] { gap:8px; background:transparent; }
[data-baseweb="tab"] { background:#121725; border:1px solid #252c3d; border-radius:10px 10px 0 0; padding:10px 16px; color:#b7c0d5; }
[data-baseweb="tab"][aria-selected="true"] { background:#24213e; color:#d7d1ff; border-color:#484078; }
[data-testid="stExpander"] { background:#111521; border:1px solid var(--sd-border); border-radius:12px; }
[data-testid="stExpander"] summary, [data-testid="stExpander"] p { color:var(--sd-ink); }
[data-testid="stTextInput"] input, [data-testid="stTextArea"] textarea { background:#0e1320; color:#f0f2ff; border:1px solid #30374b; border-radius:10px; }
[data-testid="stSelectbox"] div[data-baseweb="select"] > div { background:#0e1320; color:#f0f2ff; border-color:#30374b; }
[data-testid="stForm"] { background:rgba(17,21,33,.76); border:1px solid var(--sd-border); border-radius:18px; padding:20px; }
[data-testid="stAlert"] { background:#151b29; border:1px solid var(--sd-border); color:var(--sd-ink); }
[data-testid="stCaptionContainer"] { color:var(--sd-muted); }
hr { border-color:var(--sd-border); }
[data-testid="stProgress"] > div > div { background:linear-gradient(90deg,#8d7cf6,#69d8f4); }
[data-testid="stStatusWidget"] { border:1px solid var(--sd-border); border-radius:16px; background:rgba(17,22,35,.78); }
[data-testid="stForm"] { box-shadow:0 14px 36px rgba(0,0,0,.16); }
@media (max-width:800px) { .sd-title {font-size:1.75rem;} .sd-card {padding:16px;} .block-container {padding-top:1.2rem;} }
</style>
""", unsafe_allow_html=True)

# Demo mode requires no API calls.
demo_mode = st.toggle(
    "Demo mode — use sample data without calling Gemini",
    value=False,
    help="Use this mode to demonstrate the dashboard without consuming API quota."
)

if not demo_mode and not API_KEY:
    st.warning(
        "Live AI research is not enabled yet. The app owner must add "
        "GEMINI_API_KEY in Streamlit Cloud → App settings → Secrets. "
        "Public users do not need their own API key."
    )
    st.stop()


# =====================================================
# 2. CACHED AI CALLS
# =====================================================

@st.cache_data(ttl=86400, max_entries=100)
def cached_ai_response(prompt, model, key_fingerprint, _api_key):
    """
    Cache identical prompts for 24 hours.
    The API key itself is not stored in the cache key;
    only its fingerprint is used.
    """
    api_key = _api_key

    if not api_key:
        raise RuntimeError("Gemini API key is unavailable.")

    # The Google Gen AI SDK supports bounded exponential-backoff retries.
    # This handles temporary 429/5xx errors without creating an unbounded loop.
    retry_options = types.HttpRetryOptions(
        attempts=2,
        initial_delay=0.7,
        max_delay=4.0,
        http_status_codes=sorted(TRANSIENT_HTTP_CODES)
    )
    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(retry_options=retry_options)
    )

    try:
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                max_output_tokens=2500,
                temperature=0.2
            )
        )
    except errors.APIError as exc:
        status_code = getattr(exc, "code", None)

        # 503 is a capacity/availability problem. Try the configured
        # fallback model once after the SDK's bounded retries are exhausted.
        if status_code == 503 and FALLBACK_MODEL and FALLBACK_MODEL != model:
            try:
                response = client.models.generate_content(
                    model=FALLBACK_MODEL,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        max_output_tokens=2500,
                        temperature=0.2
                    )
                )
            except Exception as fallback_exc:
                raise RuntimeError(
                    f"Primary model '{model}' returned HTTP 503 after retries. "
                    f"Fallback model '{FALLBACK_MODEL}' also failed: "
                    f"{type(fallback_exc).__name__}: {fallback_exc}"
                ) from fallback_exc
        else:
            raise

    if not getattr(response, "text", None):
        raise ValueError(
            f"The AI model '{model}' returned an empty response. "
            "Please retry or check the model/API configuration."
        )

    return response.text


def ask_agent(prompt):
    if not API_KEY:
        raise RuntimeError("Gemini API key is missing.")

    fingerprint = hashlib.sha256(API_KEY.encode()).hexdigest()[:16]
    return cached_ai_response(prompt, MODEL, fingerprint, API_KEY)


def parse_json(text):
    text = (text or "").strip()
    text = re.sub(
        r"^```(?:json)?\s*", "", text,
        flags=re.IGNORECASE
    )
    text = re.sub(r"\s*```$", "", text)

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for opening, closing in [("{", "}"), ("[", "]")]:
            start = text.find(opening)
            end = text.rfind(closing)

            if start >= 0 and end > start:
                return json.loads(text[start:end + 1])

        raise ValueError("AI response was not valid JSON.")


def ask_agent_json(prompt):
    return parse_json(ask_agent(prompt))


# =====================================================
# 3. PUBLIC NEWS RETRIEVAL
# =====================================================

@st.cache_data(ttl=3600, max_entries=100)
def fetch_public_evidence(company, industry, limit=6):
    """Fetch both public RSS feeds concurrently and merge unique records."""
    query = quote(f'"{company}" {industry}')
    feeds = [
        ("Google News", "https://news.google.com/rss/search?q=" + query + "&hl=en-IN&gl=IN&ceid=IN:en"),
        ("Bing News", "https://www.bing.com/news/search?q=" + query + "&format=rss")
    ]

    def fetch_feed(provider, url):
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0 SignalDeskAI/1.0"},
            timeout=5
        )
        response.raise_for_status()
        root = ET.fromstring(response.content)
        articles = []
        for item in root.findall(".//item"):
            title = item.findtext("title", "").strip()
            link = item.findtext("link", "").strip()
            published = item.findtext("pubDate", "").strip()
            source = item.find("source")
            if title and link:
                articles.append({
                    "title": title,
                    "url": link,
                    "published": published,
                    "publisher": source.text.strip() if source is not None and source.text else provider
                })
            if len(articles) >= limit:
                break
        return articles

    articles, failures, seen = [], [], set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(fetch_feed, provider, url): provider for provider, url in feeds}
        for future in as_completed(futures):
            provider = futures[future]
            try:
                for article in future.result():
                    if article["url"] not in seen:
                        seen.add(article["url"])
                        articles.append(article)
            except Exception as exc:
                failures.append(f"{provider}: {type(exc).__name__}: {exc}")

    if not articles and failures:
        raise RuntimeError("News retrieval failed: " + " | ".join(failures))
    return articles[:limit]

# =====================================================
# 4. AGENT 1 — SIGNAL HUNTER
# =====================================================

def signal_hunter(company, industry, product):
    prompt = f"""
    You are Agent 1: Signal Hunter.

    Company: {company}
    Industry: {industry}
    Product sold: {product}

    Suggest five potential buying signals to investigate.
    These are hypotheses, not verified company facts.

    Return a JSON array of objects containing:
    signal, why_it_matters, evidence_needed, confidence.

    Do not invent company news or events.
    """

    result = ask_agent_json(prompt)

    if not isinstance(result, list):
        raise ValueError("Signal Hunter must return a JSON array.")

    return result


# =====================================================
# 5. AGENT 2 — COMPANY ANALYST
# =====================================================

def company_analyst(company, industry, product, signals):
    prompt = f"""
    You are Agent 2: Company Analyst.

    Company: {company}
    Industry: {industry}
    Product: {product}

    Potential signals:
    {json.dumps(signals, ensure_ascii=False)}

    Analyze business relevance. Score each opportunity from
    1 to 10, explain its possible implication, identify the
    evidence gap and recommend a research action.

    A relevance score is not purchase probability.
    Treat all unverified signals as hypotheses.

    Return a JSON object containing:
    company, product_sold, opportunities,
    overall_assessment, recommended_next_step.

    Each opportunity should contain:
    signal, business_implication, relevance_score,
    evidence_status, evidence_gap, next_research_action.
    """

    return ask_agent_json(prompt)


# =====================================================
# 6. AGENT 3 — EVIDENCE AUDITOR
# =====================================================

def evidence_auditor(company, analyst, sources):
    prompt = f"""
    You are Agent 3: Evidence Auditor.

    Company: {company}

    Analyst report:
    {json.dumps(analyst, ensure_ascii=False)}

    Retrieved public sources:
    {json.dumps(sources, ensure_ascii=False)}

    Audit each opportunity using only these source records.

    Allowed evidence statuses:
    supported, partially_supported, unsupported,
    no_relevant_source.

    Return a JSON object containing:
    company, audited_opportunities,
    overall_evidence_quality, research_gaps,
    recommended_follow_up.

    Each audited opportunity must contain:
    signal, evidence_status, supporting_sources,
    evidence_explanation, unsupported_assumptions,
    follow_up_needed.

    Copy source URLs exactly from the supplied records.
    A headline is not proof of buying intent.
    Do not claim to have read full articles.
    If there are no sources, use no_relevant_source.
    """

    return ask_agent_json(prompt)


# =====================================================
# 7. AGENT 4 — SALES STRATEGIST
# =====================================================

def sales_strategist(company, industry, product, audit):
    prompt = f"""
    You are Agent 4: Sales Strategist.

    Company: {company}
    Industry: {industry}
    Product: {product}

    Final evidence audit:
    {json.dumps(audit, ensure_ascii=False)}

    Return a JSON object containing:
    company, opportunity_priority, rationale,
    discovery_questions, next_action,
    outreach_draft, evidence_caveat.

    Prioritize evidence-backed opportunities.
    If evidence is weak, recommend more research.
    Never invent company facts or contact details.
    Do not contact anyone or send messages.
    """

    return ask_agent_json(prompt)



# =====================================================
# 7A. TWO-STAGE AGENT ORCHESTRATION
# =====================================================

def research_and_analyse(company, industry, product):
    """Stage 1: preserve Signal Hunter and Company Analyst roles in one model call."""
    prompt = f"""
    You are coordinating two specialist agents for account research.

    TARGET
    Company: {company}
    Industry: {industry}
    Offering: {product}

    AGENT 1 — SIGNAL HUNTER
    Identify the three strongest plausible buying-signal hypotheses worth investigating.
    Keep every field concise. Do not claim these are real company events. For each include:
    signal, why_it_matters, evidence_needed, confidence.

    AGENT 2 — COMPANY ANALYST
    Evaluate each signal against the offering. Return only the three strongest opportunities. Keep explanations concise. For each opportunity include:
    signal, business_implication, relevance_score (1-10),
    evidence_status (initially unverified), evidence_gap,
    next_research_action.
    Include an overall_assessment and recommended_next_step.

    Return ONLY valid JSON with this exact structure:
    {{
      "signals": [{{"signal":"", "why_it_matters":"", "evidence_needed":"", "confidence":"low"}}],
      "analysis": {{
        "company": "{company}",
        "product_sold": "{product}",
        "opportunities": [],
        "overall_assessment": "",
        "recommended_next_step": ""
      }}
    }}
    Treat signals as hypotheses. A relevance score is not purchase probability.
    """

    result = ask_agent_json(prompt)
    if not isinstance(result, dict) or not isinstance(result.get("signals"), list) or not isinstance(result.get("analysis"), dict):
        raise ValueError("Research stage returned an unexpected JSON structure.")
    return result["signals"], result["analysis"]


def verify_and_recommend(company, industry, product, analyst, sources):
    """Stage 2: preserve Evidence Auditor and Sales Strategist roles in one model call."""
    compact_sources = [
        {key: item.get(key, "") for key in ("title", "url", "published", "publisher")}
        for item in sources[:6]
    ]
    prompt = f"""
    You are coordinating two specialist agents. Use only the supplied material.

    COMPANY: {company}
    INDUSTRY: {industry}
    OFFERING: {product}

    COMPANY ANALYST OUTPUT:
    {json.dumps(analyst, ensure_ascii=False)}

    PUBLIC NEWS RECORDS (up to six headlines and metadata only; not full article text):
    {json.dumps(compact_sources, ensure_ascii=False)}

    AGENT 3 — EVIDENCE AUDITOR
    Audit every opportunity against the supplied records. Allowed statuses:
    supported, partially_supported, unsupported, no_relevant_source.
    For each include: signal, evidence_status, supporting_sources (exact URLs
    from supplied records only), evidence_explanation, unsupported_assumptions,
    follow_up_needed. Also include overall_evidence_quality, research_gaps,
    recommended_follow_up. A headline is not proof of buying intent.
    Do not claim to have read full articles.

    AGENT 4 — SALES STRATEGIST
    Use the evidence audit to create: opportunity_priority, rationale,
    discovery_questions, next_action, outreach_draft, evidence_caveat.
    Prioritise evidence-backed opportunities. If evidence is weak, recommend
    further research. Never invent company facts or contact details.

    Return ONLY valid JSON:
    {{
      "audit": {{
        "company": "{company}",
        "audited_opportunities": [],
        "overall_evidence_quality": "",
        "research_gaps": [],
        "recommended_follow_up": ""
      }},
      "strategy": {{
        "company": "{company}",
        "opportunity_priority": "",
        "rationale": "",
        "discovery_questions": [],
        "next_action": "",
        "outreach_draft": "",
        "evidence_caveat": ""
      }}
    }}
    """

    result = ask_agent_json(prompt)
    if not isinstance(result, dict) or not isinstance(result.get("audit"), dict) or not isinstance(result.get("strategy"), dict):
        raise ValueError("Verification stage returned an unexpected JSON structure.")
    return result["audit"], result["strategy"]


# =====================================================
# 8. DEMO DATA — ZERO API CALLS
# =====================================================

def build_demo_report(company, industry, product):
    sources = [
        {
            "title": "Sample source: Industrial efficiency initiative",
            "url": "https://example.com/sample-industrial-efficiency",
            "published": "Sample date — replace with a real article",
            "publisher": "Demonstration data"
        },
        {
            "title": "Sample source: Facility expansion announcement",
            "url": "https://example.com/sample-facility-expansion",
            "published": "Sample date — replace with a real article",
            "publisher": "Demonstration data"
        }
    ]

    signals = [
        {
            "signal": "Potential facility expansion",
            "why_it_matters": "A new facility could create an opportunity to review energy use.",
            "evidence_needed": "A verified company announcement.",
            "confidence": "low"
        },
        {
            "signal": "Potential energy-efficiency initiative",
            "why_it_matters": "Efficiency programs may create demand for audits.",
            "evidence_needed": "A published company target or initiative.",
            "confidence": "low"
        }
    ]

    opportunities = [
        {
            "signal": "Potential facility expansion",
            "business_implication": "A new facility could require energy performance assessment.",
            "relevance_score": 7,
            "evidence_status": "unverified",
            "evidence_gap": "No real company announcement has been checked.",
            "next_research_action": "Search official company releases."
        },
        {
            "signal": "Potential energy-efficiency initiative",
            "business_implication": "An efficiency program could create a need for energy audits.",
            "relevance_score": 6,
            "evidence_status": "unverified",
            "evidence_gap": "No verified company target has been checked.",
            "next_research_action": "Review the company's sustainability report."
        }
    ]

    audit = {
        "company": company,
        "audited_opportunities": [
            {
                "signal": item["signal"],
                "evidence_status": "no_relevant_source",
                "supporting_sources": [],
                "evidence_explanation": (
                    "Demonstration only. No real evidence "
                    "was retrieved or verified."
                ),
                "unsupported_assumptions": (
                    "The company may have this need."
                ),
                "follow_up_needed": item["evidence_gap"]
            }
            for item in opportunities
        ],
        "overall_evidence_quality": "demo_only",
        "research_gaps": [
            "Verify company announcements.",
            "Find evidence of a relevant business need."
        ],
        "recommended_follow_up": (
            "Review official company sources before outreach."
        )
    }

    sales = {
        "company": company,
        "opportunity_priority": "Unverified — research first",
        "rationale": (
            "These illustrative opportunities are not verified "
            "facts about the target company."
        ),
        "discovery_questions": [
            "What energy-efficiency objectives are currently in place?",
            "Are there new facilities or major upgrades planned?",
            "How is energy performance currently measured?"
        ],
        "next_action": (
            "Research official company announcements before outreach."
        ),
        "outreach_draft": (
            f"Hello, I work with organizations on {product}. "
            "I would be interested in learning how your team "
            "approaches energy performance and efficiency."
        ),
        "evidence_caveat": (
            "DEMO DATA — not verified research about this company."
        )
    }

    return {
        "company": company,
        "industry": industry,
        "product_sold": product,
        "status": "demo",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "steps": {
            "signal_hunter": signals,
            "company_analyst": {
                "company": company,
                "product_sold": product,
                "opportunities": opportunities,
                "overall_assessment": "Illustrative demo only.",
                "recommended_next_step": "Verify public evidence."
            },
            "public_sources": sources,
            "evidence_auditor": audit,
            "sales_strategist": sales
        },
        "errors": []
    }


# =====================================================
# 9. WORKFLOW ORCHESTRATOR
# =====================================================

def run_signaldesk(company, industry, product):
    started = time.perf_counter()
    report = {
        "company": company,
        "industry": industry,
        "product_sold": product,
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "steps": {},
        "timings": {},
        "errors": []
    }

    current_stage = "Initialising"
    try:
        with st.status("Running four specialist agents in two coordinated stages…", expanded=True) as status:
            # Start public evidence retrieval while the first AI stage runs.
            current_stage = "Parallel research + news retrieval"
            st.write("**Stage 1 of 2 · Discover & analyse**")
            st.caption("Signal Hunter and Company Analyst are coordinated in one model request; news feeds run in parallel.")
            stage_started = time.perf_counter()
            with ThreadPoolExecutor(max_workers=1) as pool:
                news_future = pool.submit(fetch_public_evidence, company, industry)
                signals, analyst = research_and_analyse(company, industry, product)
                report["timings"]["stage_1_seconds"] = round(time.perf_counter() - stage_started, 2)
                report["steps"]["signal_hunter"] = signals
                report["steps"]["company_analyst"] = analyst

                current_stage = "Public news retrieval"
                try:
                    sources = news_future.result()
                except Exception as exc:
                    sources = []
                    report["errors"].append(
                        f"Public news retrieval warning: {type(exc).__name__}: {exc}"
                    )
                report["steps"]["public_sources"] = sources

            current_stage = "Verify & recommend"
            st.write("**Stage 2 of 2 · Verify & recommend**")
            st.caption("Evidence Auditor and Sales Strategist now work from the same verified research context.")
            stage_started = time.perf_counter()
            audit, sales = verify_and_recommend(company, industry, product, analyst, sources)
            report["timings"]["stage_2_seconds"] = round(time.perf_counter() - stage_started, 2)
            report["steps"]["evidence_auditor"] = audit
            report["steps"]["sales_strategist"] = sales

            report["timings"]["total_seconds"] = round(time.perf_counter() - started, 2)
            report["status"] = "completed"
            status.update(label=f"Research completed in {report['timings']['total_seconds']:.1f}s", state="complete")

    except Exception as exc:
        report["timings"]["total_seconds"] = round(time.perf_counter() - started, 2)
        report["status"] = "failed"
        report["failed_stage"] = current_stage
        report["errors"].append(
            f"{current_stage}: {type(exc).__name__}: {exc}"
        )

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    return report

# =====================================================
# 10. DASHBOARD — REDESIGNED UI
# =====================================================

with st.sidebar:
    st.markdown("""
    <div class="sd-brand">
      <div class="sd-logo">↗</div>
      <div><div class="sd-brand-name">SignalDesk AI</div><div class="sd-muted">Sales intelligence</div></div>
    </div>
    """, unsafe_allow_html=True)
    st.markdown("**WORKSPACE**")
    section = st.radio(
        "Navigation",
        ["Dashboard", "Company Research", "Agent Workflow", "Opportunities", "Evidence & Sources", "Reports"],
        label_visibility="collapsed",
        index=0
    )
    st.divider()
    st.markdown("**RESEARCH SETTINGS**")
    st.caption(f"Primary model: `{MODEL}`")
    st.caption(f"Fallback model: `{FALLBACK_MODEL}`")
    if demo_mode:
        st.success("Demo mode · No API calls")
    else:
        st.info("Live mode · Gemini API")
    st.caption("Research outputs are decision support, not verified buying intent.")

st.markdown('<div class="sd-eyebrow">AI-POWERED CRM ENRICHMENT</div>', unsafe_allow_html=True)
st.markdown('<div class="sd-title">Turn company records into sales intelligence.</div>', unsafe_allow_html=True)
st.markdown('<div class="sd-description">Enrich a target account with public signals, company context, evidence checks and actionable sales recommendations — an intelligence layer designed to complement your CRM.</div>', unsafe_allow_html=True)

with st.container(border=True):
    st.markdown('<div class="sd-card-title">⌕ &nbsp; Research a company</div>', unsafe_allow_html=True)
    with st.form("research_form"):
        c1, c2 = st.columns([1, 1])
        with c1:
            company = st.text_input("Target company", placeholder="e.g. Infosys")
        with c2:
            industry = st.text_input("Industry", value="IT services and data centers")
        product = st.text_input("What are you selling?", value="Industrial energy audits", placeholder="Product or service")
        st.caption("Privacy: do not enter personal data or confidential customer/CRM records. Prompts are processed by the configured AI provider; verify generated signals against the linked public sources.")
        submitted = st.form_submit_button("✦  Enrich this account", type="primary", use_container_width=True)

if submitted:
    if not company.strip() or not industry.strip() or not product.strip():
        st.warning("Complete all three fields to start research.")
    elif not demo_mode and daily_report_count(user.id) >= DAILY_REPORT_LIMIT:
        st.warning(f"Free beta limit reached: {DAILY_REPORT_LIMIT} live reports per account per UTC day. Please try again tomorrow.")
    elif demo_mode:
        st.session_state["latest_report"] = build_demo_report(company.strip(), industry.strip(), product.strip())
    else:
        st.session_state["latest_report"] = run_signaldesk(company.strip(), industry.strip(), product.strip())

    saved_report = st.session_state.get("latest_report", {})
    if saved_report.get("status") in ("completed", "demo") and st.session_state.get("_saved_report_started_at") != saved_report.get("started_at"):
        try:
            save_report_for_user(saved_report, user.id)
            st.session_state["_saved_report_started_at"] = saved_report.get("started_at")
            st.toast("Report saved to your private workspace.")
        except Exception as exc:
            st.warning(f"Report ran, but could not be saved: {exc}")

if "latest_report" not in st.session_state:
    st.markdown("### Your research workspace")
    a, b, c, d = st.columns(4)
    cards = [
        (a, "⌕", "Research agent", "Finds potential company signals"),
        (b, "◈", "Analysis agent", "Connects signals to your offer"),
        (c, "✓", "Evidence auditor", "Checks available source records"),
        (d, "◎", "Sales strategist", "Suggests next steps and outreach"),
    ]
    for col, icon, title, desc in cards:
        with col:
            st.markdown(f'<div class="sd-card"><div class="sd-agent-icon">{icon}</div><div class="sd-card-title">{title}</div><div class="sd-muted">{desc}</div><br><span class="sd-pill">Ready to run</span></div>', unsafe_allow_html=True)
    st.markdown("<br>", unsafe_allow_html=True)
    left, right = st.columns([1.15, 1])
    with left:
        st.markdown('<div class="sd-card"><div class="sd-card-title">How SignalDesk works</div><p class="sd-muted">One research request passes through four specialist stages. Each stage adds context before the final sales recommendation is produced.</p><div class="sd-opportunity"><b>01 &nbsp; Discover</b><br><span class="sd-muted">Generate buying-signal hypotheses to investigate.</span></div><div class="sd-opportunity"><b>02 &nbsp; Analyze</b><br><span class="sd-muted">Assess relevance to your product or service.</span></div><div class="sd-opportunity"><b>03 &nbsp; Audit</b><br><span class="sd-muted">Compare opportunities with retrieved public news records.</span></div><div class="sd-opportunity"><b>04 &nbsp; Recommend</b><br><span class="sd-muted">Create discovery questions and a suggested next action.</span></div></div>', unsafe_allow_html=True)
    with right:
        st.markdown('<div class="sd-card"><div class="sd-card-title">Built for better prospecting</div><div class="sd-opportunity"><b>Less manual searching</b><br><span class="sd-muted">Start with a structured company brief instead of a blank page.</span></div><div class="sd-opportunity"><b>Evidence-aware research</b><br><span class="sd-muted">See when source records are missing or don’t support a claim.</span></div><div class="sd-opportunity"><b>Practical sales outputs</b><br><span class="sd-muted">Get opportunity notes, discovery questions and an outreach draft.</span></div><br><span class="sd-pill">Public beta · CRM enrichment</span></div>', unsafe_allow_html=True)

if "latest_report" in st.session_state:
    report = st.session_state["latest_report"]
    steps = report.get("steps", {})
    if report.get("status") == "failed":
        st.error("The workflow did not complete.")
        for error in report.get("errors", []):
            st.write(error)
        error_text = " ".join(report.get("errors", [])).upper()
        if "503" in error_text or "UNAVAILABLE" in error_text:
            st.warning(
                "The primary Gemini model was temporarily unavailable. "
                "SignalDesk now retries transient API failures and attempts "
                "the configured fallback model. If both models are unavailable, "
                "wait a little and try again, or enable Demo mode."
            )
        elif any(marker in error_text for marker in ["429", "RESOURCE_EXHAUSTED", "QUOTA"]):
            st.warning(
                "Gemini returned a rate-limit or quota error. A 429 is different "
                "from a 503: check the API project's usage and limits. "
                "Enable Demo mode to explore the dashboard without API calls."
            )
        if report.get("failed_stage"):
            st.caption(f"Failed at: {report['failed_stage']}")
    else:
        is_demo = report.get("status") == "demo"
        if is_demo:
            st.warning("DEMO MODE — the examples below are illustrative, not verified facts about the selected company.")
        else:
            st.success("Research workflow completed. Review the evidence before using findings in outreach.")

        analyst = steps.get("company_analyst", {})
        audit = steps.get("evidence_auditor", {})
        sales = steps.get("sales_strategist", {})
        sources = steps.get("public_sources", [])
        opportunities = analyst.get("opportunities", [])
        gaps = audit.get("research_gaps", [])
        if isinstance(gaps, str):
            gaps = [gaps] if gaps.strip() else []
        audited = audit.get("audited_opportunities", [])

        st.markdown(f'<div class="sd-eyebrow">ACCOUNT OVERVIEW</div><div class="sd-title">{report.get("company", "Company research")}</div><div class="sd-description">{report.get("industry", "")} &nbsp; · &nbsp; Offering: {report.get("product_sold", "")}</div>', unsafe_allow_html=True)
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Potential opportunities", len(opportunities))
        m2.metric("Public news records", len(sources))
        m3.metric("Research gaps", len(gaps))
        supported_count = sum(1 for x in audited if x.get("evidence_status") == "supported")
        m4.metric("Supported findings", supported_count)

        st.markdown("### Agent workflow")
        agent_cols = st.columns(4)
        agent_data = [
            ("⌕", "Research agent", "Potential signals", "signal_hunter" in steps),
            ("◈", "Analysis agent", "Business relevance", "company_analyst" in steps),
            ("✓", "Evidence auditor", "Source screening", "evidence_auditor" in steps),
            ("◎", "Sales strategist", "Next-step planning", "sales_strategist" in steps),
        ]
        for col, (ico, name, desc, complete) in zip(agent_cols, agent_data):
            with col:
                status_text = "Completed" if complete else "Not run"
                st.markdown(f'<div class="sd-card"><div class="sd-agent-icon">{ico}</div><div class="sd-card-title">{name}</div><div class="sd-muted">{desc}</div><br><span class="sd-pill">{"✓ " if complete else "○ "}{status_text}</span></div>', unsafe_allow_html=True)

        st.markdown("<br>", unsafe_allow_html=True)
        tab_overview, tab_opportunities, tab_evidence, tab_strategy, tab_log = st.tabs(["Overview", "Opportunities", "Evidence & Sources", "Sales Strategy", "Execution Log"])
        with tab_overview:
            left, right = st.columns([1.15, 1])
            with left:
                st.markdown('<div class="sd-card-title">Top opportunities</div>', unsafe_allow_html=True)
                if opportunities:
                    for idx, item in enumerate(sorted(opportunities, key=lambda x: float(x.get("relevance_score", 0) or 0), reverse=True)[:5], 1):
                        score = item.get("relevance_score", "N/A")
                        st.markdown(f'<div class="sd-opportunity"><b><span style="color:#6d5ce8">{idx:02d}</span> &nbsp; {item.get("signal", "Potential opportunity")}</b><br><span class="sd-muted">{item.get("business_implication", "Potential relevance to your offering.")}</span><br><span class="sd-pill">Relevance: {score}/10</span></div>', unsafe_allow_html=True)
                else:
                    st.info("No opportunity records in this report.")
            with right:
                st.markdown('<div class="sd-card-title">Sales recommendation</div>', unsafe_allow_html=True)
                st.write(sales.get("next_action", "No next action provided."))
                st.markdown("**Why this approach?**")
                st.write(sales.get("rationale", "No rationale provided."))
                st.markdown("**Evidence caveat**")
                st.caption(sales.get("evidence_caveat", "Treat unverified signals as hypotheses."))
            st.markdown("### Recent public records")
            if sources:
                for source in sources[:5]:
                    st.markdown(f"- [{source.get('title', 'Open source')}]({source.get('url', '#')})")
                    st.caption(f"{source.get('publisher', 'Publisher unavailable')} · {source.get('published', 'Date unavailable')}")
            else:
                st.info("No public news records were retrieved. Treat signals as hypotheses.")

        with tab_opportunities:
            if not opportunities:
                st.info("No opportunities to display.")
            for index, item in enumerate(opportunities, 1):
                with st.expander(f"{index}. {item.get('signal', 'Potential opportunity')}  ·  Score {item.get('relevance_score', 'N/A')}/10"):
                    st.markdown("**Business implication**")
                    st.write(item.get("business_implication", "Not provided."))
                    st.markdown("**Evidence gap**")
                    st.write(item.get("evidence_gap", "Not provided."))
                    st.markdown("**Suggested research action**")
                    st.write(item.get("next_research_action", "Not provided."))
                    st.caption("Relevance score is not purchase probability.")

        with tab_evidence:
            st.markdown("### Evidence quality")
            st.write(audit.get("overall_evidence_quality", "Not assessed"))
            st.markdown("### Research gaps")
            if gaps:
                for gap in gaps:
                    st.markdown(f"- {gap}")
            else:
                st.caption("No research gaps were returned by the auditor.")
            st.markdown("### Audited opportunities")
            for item in audited:
                status = item.get("evidence_status", "unassessed")
                st.markdown(f"**{item.get('signal', 'Signal')}** &nbsp; · &nbsp; `{status}`")
                st.write(item.get("evidence_explanation", "No explanation provided."))
                if item.get("unsupported_assumptions"):
                    st.caption("Assumptions: " + str(item["unsupported_assumptions"]))
                for url in item.get("supporting_sources", []):
                    if isinstance(url, str) and url.startswith("https://"):
                        st.markdown(f"[Open cited source]({url})")
                st.divider()
            st.markdown("### Retrieved public news")
            if sources:
                for source in sources:
                    st.markdown(f"**[{source.get('title', 'Open source')}]({source.get('url', '#')})**")
                    st.caption(f"{source.get('publisher', 'Publisher unavailable')} · {source.get('published', 'Date unavailable')}")
            else:
                st.info("No news records retrieved. Do not treat generated signals as verified facts.")

        with tab_strategy:
            c1, c2 = st.columns([1, 1])
            with c1:
                st.markdown('<div class="sd-card-title">Recommended next action</div>', unsafe_allow_html=True)
                st.write(sales.get("next_action", "Not provided."))
                st.markdown('<div class="sd-card-title">Rationale</div>', unsafe_allow_html=True)
                st.write(sales.get("rationale", "Not provided."))
            with c2:
                st.markdown('<div class="sd-card-title">Discovery questions</div>', unsafe_allow_html=True)
                questions = sales.get("discovery_questions", [])
                if isinstance(questions, list):
                    for question in questions:
                        st.markdown(f"- {question}")
                else:
                    st.write(questions)
            st.markdown("### Outreach draft")
            st.text_area("Review and edit before using", value=str(sales.get("outreach_draft", "")), height=160, key="outreach_review")
            st.caption(sales.get("evidence_caveat", "Verify relevant facts before outreach."))

        with tab_log:
            st.markdown("### Execution summary")
            st.write("Status:", report.get("status"))
            st.write("Started:", report.get("started_at"))
            st.write("Finished:", report.get("finished_at", "Not recorded"))
            st.write("Warnings:", report.get("errors", []))
            st.write("Completed stages:", list(steps.keys()))
            timings = report.get("timings", {})
            if timings:
                st.markdown("**Performance breakdown**")
                t1, t2, t3 = st.columns(3)
                t1.metric("Stage 1 · Discover", f"{timings.get('stage_1_seconds', 0):.1f}s")
                t2.metric("Stage 2 · Verify", f"{timings.get('stage_2_seconds', 0):.1f}s")
                t3.metric("Total runtime", f"{timings.get('total_seconds', 0):.1f}s")
            with st.expander("View full JSON report"):
                st.json(report)

        st.divider()
        st.download_button("↓  Download full JSON report", data=json.dumps(report, indent=2, ensure_ascii=False), file_name="signaldesk_report.json", mime="application/json", type="primary")
