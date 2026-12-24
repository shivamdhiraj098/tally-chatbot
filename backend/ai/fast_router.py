"""Zero-AI Instant Natural-Language Router for Everyday Tally Queries (English, Hindi & Hinglish).

Answers 95% of daily owner queries (Party Ledgers, Debtors/Receivables, Creditors/Payables,
Cash/Bank, P&L, Balance Sheet, Sales/Purchases, Daybook/Today's entries, Stock, GST, Dashboard)
in ~1-2 seconds with ZERO Gemini API calls and a matching high-res PNG visual dashboard attached!

Complex analytical / comparison questions automatically pass through to Gemini AI.
"""

from __future__ import annotations

import os
import re
from datetime import date, timedelta
from typing import Optional

from rapidfuzz import fuzz, process
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.accounting.engine import TallyAccountingEngine
from backend.db.engine import get_database_diagnostics
from backend.db.schema import Company, Ledger
from backend.visuals.charts import generate_visual_by_type
from backend.visuals.pdf_reports import generate_pdf_by_type
from shared.formatting import format_inr_short

# Queries with analytical reasoning, specific months/dates, breakdowns, or specific voucher/expense filters
# MUST pass through to Gemini AI instead of being hijacked by generic FY fast-router templates.
_COMPLEX_QUERY_RE = re.compile(
    r"\b(why|compare|comparison|versus|vs\.?|difference|explain|analyze|analyse|"
    r"reason|forecast|predict|growth|percentage\s+change|kyun|kyon|kaise|antar|tulna|"
    r"between\s+\w+\s+and|more\s+than|less\s+than|greater\s+than|above\s+\d|below\s+\d|"
    r"highest|lowest|top\s+\d+|bottom\s+\d+|last\s+\d+|best\s+selling|most\s+sold|"
    r"product[- ]?wise|item[- ]?wise|party[- ]?wise|customer[- ]?wise|supplier[- ]?wise|month[- ]?wise|"
    r"january|jan|february|feb|march|mar|april|apr|may|june|jun|july|jul|"
    r"august|aug|september|sep|sept|october|oct|november|nov|december|dec|"
    r"last\s+month|this\s+month|prev(?:ious)?\s+month|this\s+week|last\s+week|quarter|q[1-4]|"
    r"received|paid|payment|payments|receipt|receipts|contra|journal|"
    r"salary|salaries|rent|electricity|freight|diesel|commission|wages|interest)\b",
    re.IGNORECASE,
)

# Simple greetings / polite closings handled instantly (0 AI calls, matches user's language)
_EN_GREETING_RE = re.compile(
    r"^(hi+|hello+|hey+|good\s+(?:morning|afternoon|evening)|gm|ge|ga)[\s!.,?]*$",
    re.IGNORECASE,
)
_HI_GREETING_RE = re.compile(
    r"^(namaste|namaskar|ram\s+ram|pranam|jai\s+shri\s+ram)[\s!.,?]*$",
    re.IGNORECASE,
)
_THANKS_RE = re.compile(
    r"^(thanks?|thank\s+you|thx|ok|okay|ok\s+thanks?|great|nice|got\s+it|dhanyawad|shukriya)[\s!.,?]*$",
    re.IGNORECASE,
)

# Explicit PDF export intent (English, Hindi, Hinglish)
_WANTS_PDF_RE = re.compile(
    r"\b(pdf|in\s+pdf|as\s+pdf|pdf\s+format|pdf\s+file|pdf\s+report|"
    r"pdf\s+bhejo|pdf\s+do|pdf\s+me|pdf\s+mein|export\s+pdf|download\s+pdf)\b",
    re.IGNORECASE,
)

# Explicit full/complete list intent (auto-switches to multi-page PDF when row count overflows Telegram)
_WANTS_FULL_LIST_RE = re.compile(
    r"\b(list\s+of\s+all|all\s+\d+\s+|all\s+debtors|all\s+creditors|all\s+parties|"
    r"all\s+customers|all\s+suppliers|all\s+entries|all\s+vouchers|all\s+transactions|"
    r"all\s+items|all\s+stock|full\s+list|complete\s+list|entire\s+list|"
    r"full\s+ledger|complete\s+ledger|full\s+statement|complete\s+statement|"
    r"full\s+daybook|full\s+stock|full\s+report|sabhi|saare|sare|pura|poora|puri|poori)\b",
    re.IGNORECASE,
)

AUTO_PDF_PARTY_THRESHOLD = 10
AUTO_PDF_LIST_THRESHOLD = 15


def wants_pdf_request(text: str) -> bool:
    """Return True when the user explicitly requests output in PDF format."""
    return bool(_WANTS_PDF_RE.search(text or ""))


def wants_full_list_request(text: str) -> bool:
    """Return True when the user asks for an untruncated / full list of rows."""
    return bool(_WANTS_FULL_LIST_RE.search(text or ""))


_BULK_DEBTORS_STATEMENTS_RE = re.compile(
    r"\b(?:all|sabhi|saare|sare|full|complete)\s+(?:sundry\s+)?(?:debtors?|debotrs?|debters?|receivables?)\s+(?:ka\s+)?(?:statements?|statments?|staments?|ledgers?|khata)\b"
    r"|\b(?:statements?|statments?)\s+(?:of\s+)?(?:all\s+)?(?:sundry\s+)?(?:debtors?|debotrs?)\b"
    r"|\b(?:debtors?|debotrs?)\s+(?:statements?|statments?|ledgers)\b",
    re.IGNORECASE,
)

_BULK_CREDITORS_STATEMENTS_RE = re.compile(
    r"\b(?:all|sabhi|saare|sare|full|complete)\s+(?:sundry\s+)?(?:creditors?|payables?)\s+(?:ka\s+)?(?:statements?|statments?|staments?|ledgers?|khata)\b"
    r"|\b(?:statements?|statments?)\s+(?:of\s+)?(?:all\s+)?(?:sundry\s+)?creditors?\b"
    r"|\bcreditors?\s+(?:statements?|statments?|ledgers)\b",
    re.IGNORECASE,
)


def match_bulk_party_statements_query(text: str) -> Optional[str]:
    """Return 'debtors' or 'creditors' when the user asks for individual statements of all parties."""
    raw = (text or "").strip()
    if not raw or len(raw) > 200:
        return None
    if _BULK_DEBTORS_STATEMENTS_RE.search(raw):
        return "debtors"
    if _BULK_CREDITORS_STATEMENTS_RE.search(raw):
        return "creditors"
    return None


# Noise words stripped when extracting a party/ledger name from free text
_LEDGER_STOPWORDS = {
    "ledger", "ledgers", "statement", "stament", "statment", "stmt", "account", "ac", "a/c",
    "khata", "hisab", "hisaab", "balance", "bal", "party", "customer", "supplier", "vendor",
    "show", "give", "get", "tell", "send", "me", "my", "our", "the", "of", "for", "in", "as",
    "ka", "ki", "ke", "ko", "se", "mein", "batao", "dikhao", "bhejo", "chahiye", "do", "de",
    "please", "pls", "plz", "detail", "details", "summary", "report", "full", "all",
    "complete", "entire", "list", "outstanding", "pending", "due", "bill", "bills",
    "pdf", "format", "file", "export", "download", "sabhi", "saare", "sare", "pura", "poora",
    "puri", "poori",
}


def _extract_company_hint(session: Session, text_low: str) -> Optional[str]:
    """Return matched company name if user explicitly mentioned one, else None (auto-selects if 1 company)."""
    companies = list(
        session.execute(select(Company).where(Company.is_active.is_(True))).scalars()
    )
    if not companies:
        return None
    if len(companies) == 1:
        return companies[0].name
    for c in companies:
        # Match significant words from company name
        words = [w for w in re.split(r"[^a-z0-9]+", c.name_lower) if len(w) >= 4]
        if c.name_lower in text_low or any(w in text_low for w in words[:2]):
            return c.name
    return None


def _extract_overdue_days(text_low: str) -> int:
    m = re.search(r"(?:>|over|more\s+than|above|plus|\+)?\s*(\d{1,3})\s*(?:\+\s*)?(?:days?|din)\b", text_low)
    return int(m.group(1)) if m else 0


def _try_fuzzy_ledger(
    session: Session, company_name: Optional[str], raw_query: str, min_score: int = 70
) -> Optional[tuple[str, str]]:
    """Try to resolve a party/ledger name inside the target company. Returns (company_name, ledger_name)."""
    engine = TallyAccountingEngine(session)
    comp, err = engine.resolve_company(company_name)
    if err or comp is None:
        return None

    # Remove noise/command words to isolate the party name
    tokens = [t for t in re.split(r"[^a-zA-Z0-9&./-]+", raw_query.strip()) if t]
    cleaned_tokens = [t for t in tokens if t.lower() not in _LEDGER_STOPWORDS]
    candidate = " ".join(cleaned_tokens).strip()
    if len(candidate) < 3:
        return None

    ledgers = list(
        session.execute(select(Ledger).where(Ledger.company_id == comp.id)).scalars()
    )
    if not ledgers:
        return None

    q_low = candidate.lower()
    # 1. Exact or substring match
    for ldg in ledgers:
        if ldg.name_lower == q_low:
            return comp.name, ldg.name
    sub = [l for l in ledgers if q_low in l.name_lower]
    if len(sub) == 1:
        return comp.name, sub[0].name

    # 2. Fuzzy match (prefer token_set_ratio for partial Indian firm names like "Das tractor" -> "Shri Das Tractors Janjgir Champa")
    pool = sub if sub else ledgers
    choices = {l.id: l.name_lower for l in pool}
    best = process.extractOne(q_low, choices, scorer=fuzz.token_set_ratio)
    if best and best[1] >= min_score:
        id_map = {l.id: l for l in pool}
        return comp.name, id_map[best[2]].name
    return None


def _has_any(text_low: str, keywords: tuple[str, ...]) -> bool:
    for kw in keywords:
        if " " in kw:
            if kw in text_low:
                return True
        else:
            if re.search(rf"\b{re.escape(kw)}\b", text_low):
                return True
    return False


def _return_pdf_response(
    engine: TallyAccountingEngine,
    report_type: str,
    *,
    company_query: Optional[str] = None,
    ledger_query: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    as_of_date: Optional[date] = None,
    voucher_type: Optional[str] = None,
    min_overdue_days: int = 0,
    auto_overflow_note: Optional[str] = None,
) -> tuple[str, list[tuple[bytes, str]]]:
    """Generate a complete multi-page PDF and return (caption, [(pdf_bytes, filename)])."""
    pdf_bytes, filename, caption, _summary = generate_pdf_by_type(
        engine,
        report_type=report_type,
        company_query=company_query,
        ledger_query=ledger_query,
        from_date=from_date,
        to_date=to_date,
        as_of_date=as_of_date,
        voucher_type=voucher_type,
        min_overdue_days=min_overdue_days,
    )
    if pdf_bytes is None:
        return caption, []
    if auto_overflow_note:
        caption = f"{auto_overflow_note}\n\n{caption}"
    return caption, [(pdf_bytes, filename)]


def try_fast_route(
    session: Session, user_message: str
) -> Optional[tuple[str, list[tuple[bytes, str]]]]:
    """Attempt an instant (<2s, 0-Gemini-token) structured answer + PNG visual or PDF report.

    Returns `(formatted_text, [(media_bytes, label_or_filename)])` if matched, or `None` to fall back to Gemini AI.
    """
    raw = (user_message or "").strip()
    if not raw or len(raw) > 200:
        return None

    text_low = raw.lower()

    # Fast 1-query check for active companies (avoids 6+ SQL queries from list_companies() on every message!)
    active_companies = list(
        session.execute(
            select(Company.name, Company.last_sync_at)
            .where(Company.is_active.is_(True))
            .order_by(Company.name)
        ).all()
    )
    if not active_companies:
        db_diag = get_database_diagnostics()
        if os.getenv("RENDER") and not db_diag["persistent"]:
            return (
                "**Database Configuration Error:** Render is currently running on temporary SQLite instead of your Supabase database, so data resets on every restart.\n\n"
                "Fix: Add your Supabase Session Pooler URI as `DATABASE_URL` in Render → Environment and save.",
                [],
            )
        return (
            "No Tally companies are synced in the database yet. "
            "Please make sure TallyPrime and your office sync agent are running.",
            [],
        )

    # Instant zero-AI greeting / polite closing (matches user language & never misfires on fuzzy ledger)
    comp_label = active_companies[0][0] if len(active_companies) == 1 else f"{len(active_companies)} synced companies"
    if _EN_GREETING_RE.match(raw):
        return (
            f"Hello! I'm your Tally AI Assistant for **{comp_label}**.\n\n"
            "Ask me anything, for example:\n"
            "• `todays billing` or `todays entries and accounts`\n"
            "• `balance sheet`, `profit and loss`, `cash balance`\n"
            "• `all debtors` or `<party name> ledger`\n"
            "• Add `pdf` to any query for a full printable PDF, or use `/notify` for daily alerts.",
            [],
        )
    if _HI_GREETING_RE.match(raw):
        return (
            f"Namaste! Main aapka Tally AI Assistant hoon (**{comp_label}**).\n\n"
            "Aap kuch bhi pooch sakte hain:\n"
            "• `aaj ki billing` ya `aaj ki entry`\n"
            "• `balance sheet`, `profit and loss`, `cash balance`\n"
            "• `all debtors` ya kisi party ka khata (`<party name> ledger`)\n"
            "• Full report ke liye kisi bhi message me `pdf` likh dein!",
            [],
        )
    if _THANKS_RE.match(raw):
        return ("You're welcome! Ask anytime when you need any Tally report, ledger, or PDF.", [])

    if _COMPLEX_QUERY_RE.search(text_low):
        return None

    wants_pdf = wants_pdf_request(text_low)
    wants_full = wants_full_list_request(text_low)

    engine = TallyAccountingEngine(session)
    company_hint = _extract_company_hint(session, text_low)

    # ------------------------------------------------------------------
    # 0. All Debtors / Creditors Dedicated Party Statements PDF (1+ Page per Party)
    # ------------------------------------------------------------------
    bulk_group = match_bulk_party_statements_query(raw)
    if bulk_group == "debtors":
        return _return_pdf_response(
            engine,
            "debtors_statements",
            company_query=company_hint,
        )
    if bulk_group == "creditors":
        return _return_pdf_response(
            engine,
            "creditors_statements",
            company_query=company_hint,
        )

    # ------------------------------------------------------------------
    # 1. Debtors / Receivables / Ageing
    # ------------------------------------------------------------------
    if _has_any(
        text_low,
        (
            "debtor", "debtors", "receivable", "receivables", "ageing", "aging",
            "overdue", "udhari", "lena hai", "baki paisa", "baaki paisa", "sundry debtors",
            "all debtors", "debtors list",
        ),
    ):
        overdue_days = _extract_overdue_days(text_low)
        res = engine.get_outstanding_bills(
            company_hint, "receivables", min_overdue_days=overdue_days, limit=5
        )
        if "error" in res:
            return res["error"], []

        party_count = int(res.get("party_count", 0))
        if wants_pdf or (wants_full and party_count > AUTO_PDF_PARTY_THRESHOLD):
            note = (
                None
                if wants_pdf
                else f"Full list of all **{party_count} debtors** exceeds Telegram's message limit — complete multi-page PDF attached!"
            )
            return _return_pdf_response(
                engine,
                "receivables",
                company_query=res["company_name"],
                min_overdue_days=overdue_days,
                auto_overflow_note=note,
            )

        png, _, _ = generate_visual_by_type(engine, "receivables_ageing", company_query=res["company_name"])
        top_lines = [
            f"{i}. {p['party_name']}: **{format_inr_short(p['outstanding'])}**"
            for i, p in enumerate(res.get("top_parties", [])[:5], start=1)
        ]
        age = res.get("billwise_ageing", {})
        over_90 = age.get("over_90_days", {}).get("amount", 0)
        lines = [
            f"**{res['company_name']}** — Receivables ({party_count} Debtors)",
            f"• **Total Outstanding:** {res['total_outstanding_short']} ({res['total_outstanding_formatted']})",
        ]
        if over_90 > 0:
            lines.append(f"• **Overdue >90 Days:** {format_inr_short(over_90)}")
        if top_lines:
            lines.append("\n**Top Debtors:**\n" + "\n".join(top_lines))
        if party_count > AUTO_PDF_PARTY_THRESHOLD:
            lines.append(f"\n_Tip: Reply \"all debtors pdf\" for the complete {party_count}-party PDF._")
        lines.append(f"\n_Data as of: {res.get('last_sync_at') or 'N/A'}_")
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 2. Creditors / Payables (skip when asking about GST payable!)
    # ------------------------------------------------------------------
    if not _has_any(text_low, ("gst", "cgst", "sgst", "igst", "tax")) and _has_any(
        text_low,
        ("creditor", "creditors", "payable", "payables", "dena hai", "dena baki", "sundry creditors"),
    ):
        overdue_days = _extract_overdue_days(text_low)
        res = engine.get_outstanding_bills(
            company_hint, "payables", min_overdue_days=overdue_days, limit=5
        )
        if "error" in res:
            return res["error"], []

        party_count = int(res.get("party_count", 0))
        if wants_pdf or (wants_full and party_count > AUTO_PDF_PARTY_THRESHOLD):
            note = (
                None
                if wants_pdf
                else f"Full list of all **{party_count} creditors** exceeds Telegram's message limit — complete multi-page PDF attached!"
            )
            return _return_pdf_response(
                engine,
                "payables",
                company_query=res["company_name"],
                min_overdue_days=overdue_days,
                auto_overflow_note=note,
            )

        png, _, _ = generate_visual_by_type(engine, "payables_ageing", company_query=res["company_name"])
        top_lines = [
            f"{i}. {p['party_name']}: **{format_inr_short(p['outstanding'])}**"
            for i, p in enumerate(res.get("top_parties", [])[:5], start=1)
        ]
        lines = [
            f"**{res['company_name']}** — Payables ({party_count} Creditors)",
            f"• **Total Payable:** {res['total_outstanding_short']} ({res['total_outstanding_formatted']})",
        ]
        if top_lines:
            lines.append("\n**Top Creditors:**\n" + "\n".join(top_lines))
        if party_count > AUTO_PDF_PARTY_THRESHOLD:
            lines.append(f"\n_Tip: Reply \"all creditors pdf\" for the complete {party_count}-party PDF._")
        lines.append(f"\n_Data as of: {res.get('last_sync_at') or 'N/A'}_")
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 2b. Daily Billing Summary (Bills Count + Products per Bill)
    # ------------------------------------------------------------------
    if _has_any(
        text_low,
        (
            "today's billing", "todays billing", "today billing", "billing today",
            "today's billings", "todays billings", "today billings", "billings today",
            "how many bills", "how many billing", "how many billings", "number of bills",
            "number of billings", "bills today", "today's bills", "todays bills", "today bills",
            "yesterday billing", "yesterday's billing", "yesterday bills", "yesterday's bills",
            "daily billing", "aaj ki billing", "aaj ke bill", "aaj kitne bill", "kal ki billing",
        ),
    ):
        today_dt = engine.today_local()
        target_dt: Optional[date] = None
        if _has_any(text_low, ("today", "today's", "todays", "aaj")):
            target_dt = today_dt
        elif _has_any(text_low, ("yesterday", "yesterday's", "kal")):
            target_dt = today_dt - timedelta(days=1)

        bill = engine.get_daily_billing(company_hint, from_date=target_dt, to_date=target_dt, limit=25)
        if "error" in bill:
            return bill["error"], []

        empty_today_note = None
        if bill["bill_count"] == 0 and target_dt is not None:
            latest_b = engine.get_daily_billing(bill["company_name"], limit=25)
            empty_today_note = (
                f"No billing recorded on **{bill['period']}** yet — showing latest billing day (**{latest_b['period']}**):"
            )
            bill = latest_b
            target_dt = None

        if wants_pdf or (wants_full and bill["bill_count"] > AUTO_PDF_PARTY_THRESHOLD):
            note = (
                empty_today_note
                if wants_pdf
                else f"All **{bill['bill_count']} bills** for {bill['period']} — complete PDF attached!"
            )
            return _return_pdf_response(
                engine,
                "daily_billing",
                company_query=bill["company_name"],
                from_date=target_dt,
                to_date=target_dt,
                auto_overflow_note=note,
            )

        png, _, _ = generate_visual_by_type(
            engine,
            "daybook",
            company_query=bill["company_name"],
            from_date=target_dt,
            to_date=target_dt,
            voucher_type="Sales",
        )
        if bill["bill_count"] == 0:
            lines = [
                f"**{bill['company_name']}** — Daily Billing ({bill['period']})",
                "No sales bills recorded yet.",
                f"\n_Data as of: {bill.get('last_sync_at') or 'N/A'}_",
            ]
            return "\n".join(lines), ([(png, lines[0])] if png else [])

        prod_count = bill["unique_product_count"]
        total_qty = bill["total_product_qty"]
        prod_line = (
            f"• **Products Billed:** {total_qty:g} units across {prod_count} product(s)"
            if prod_count > 0
            else "• **Products Billed:** Accounting-only invoices (no stock item lines)"
        )

        b_lines = []
        for idx_b, b in enumerate(bill["bills"][:6], start=1):
            vno = f" ({b['voucher_number']})" if b.get("voucher_number") else ""
            if b["products"]:
                p_str = ", ".join(
                    f"{p['item_name']} ({p['quantity']:g}{(' ' + p['unit']) if p.get('unit') else ''})"
                    for p in b["products"][:3]
                )
                if len(b["products"]) > 3:
                    p_str += f" +{len(b['products']) - 3} more"
                b_lines.append(f"{idx_b}. {b['party']}{vno}: **{b['short']}** — {p_str}")
            else:
                b_lines.append(f"{idx_b}. {b['party']}{vno}: **{b['short']}**")

        lines = []
        if empty_today_note:
            lines.append(empty_today_note)
        lines.extend(
            [
                f"**{bill['company_name']}** — Daily Billing ({bill['period']})",
                f"• **Total Bills:** **{bill['bill_count']}** | **Total Value:** **{bill['total_billing_short']}** ({bill['total_billing_formatted']})",
                prod_line,
                "\n" + "\n".join(b_lines),
            ]
        )
        if bill["bill_count"] > 6:
            lines.append(f"_Showing 6 of {bill['bill_count']} bills — reply \"todays billing pdf\" for all._")
        lines.append(f"\n_Data as of: {bill.get('last_sync_at') or 'N/A'}_")
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 3. Daybook / Today's or Yesterday's Entries (with Account & Statement Format)
    # ------------------------------------------------------------------
    if _has_any(
        text_low,
        (
            "today's entries", "todays entries", "today entries", "today entry",
            "entries made today", "entry made today", "how many entries", "entries today",
            "aaj ki entry", "aaj ke entries", "aaj kitni entry", "aaj ka", "daybook", "day book",
            "yesterday entries", "yesterday's entries", "entries yesterday", "kal ki entry",
            "recent entries", "latest entries",
        ),
    ):
        today_dt = engine.today_local()
        target_dt: Optional[date] = None
        if _has_any(text_low, ("today", "today's", "todays", "aaj")):
            target_dt = today_dt
        elif _has_any(text_low, ("yesterday", "yesterday's", "kal")):
            target_dt = today_dt - timedelta(days=1)

        asks_accounts = _has_any(
            text_low,
            ("account", "accounts", "ledger", "format", "balance sheet", "b/sheet", "p&l", "p and l", "which", "kis", "konsa"),
        )

        db = engine.get_daybook(company_hint, from_date=target_dt, to_date=target_dt, limit=8)
        if "error" in db:
            return db["error"], []

        if wants_pdf:
            if db["total_vouchers"] == 0 and target_dt is not None:
                return _return_pdf_response(
                    engine,
                    "daybook",
                    company_query=db["company_name"],
                    auto_overflow_note=f"No entries recorded on {db['period']} yet — attached the latest active Daybook PDF instead.",
                )
            return _return_pdf_response(
                engine,
                "daybook",
                company_query=db["company_name"],
                from_date=target_dt,
                to_date=target_dt,
            )

        if wants_full and db["total_vouchers"] > AUTO_PDF_LIST_THRESHOLD:
            return _return_pdf_response(
                engine,
                "daybook",
                company_query=db["company_name"],
                from_date=target_dt,
                to_date=target_dt,
                auto_overflow_note=f"All **{db['total_vouchers']} daybook entries** exceed Telegram's message limit — complete PDF attached!",
            )

        def _format_daybook_block(db_data: dict, detailed_accts: bool) -> list[str]:
            by_type = ", ".join(f"{k}: {v['count']}" for k, v in db_data["summary_by_type"].items())
            out = [
                f"**{db_data['company_name']}** — Daybook ({db_data['period']})",
                f"• **Total Entries:** {db_data['total_vouchers']} ({by_type})",
            ]
            stmt_sum = db_data.get("summary_by_statement") or {}
            if detailed_accts and stmt_sum:
                parts = []
                for st_name, st_info in stmt_sum.items():
                    grps = ", ".join(st_info["groups"][:4])
                    parts.append(f"**{st_name}** ({grps})")
                out.append("• **Format / Statements:** " + " + ".join(parts))

            v_lines = []
            max_show = 3 if detailed_accts else 5
            for v in db_data["vouchers"][:max_show]:
                vno = f" #{v['voucher_number']}" if v.get("voucher_number") else ""
                if detailed_accts and v.get("accounts"):
                    acct_tags = ", ".join(
                        f"{a['side']} {a['ledger_name']} [{'P&L' if a['statement'] == 'Profit & Loss' else 'B/S'}]"
                        for a in v["accounts"][:3]
                    )
                    if len(v["accounts"]) > 3:
                        acct_tags += f" +{len(v['accounts']) - 3} more"
                    v_lines.append(f"• **{v['voucher_type']}{vno}** ({format_inr_short(v['amount'])}): {acct_tags}")
                else:
                    v_lines.append(
                        f"• {v['voucher_type']} | {v.get('party') or v.get('narration') or '—'}: **{v['formatted']}**"
                    )
            if v_lines:
                out.append("\n" + "\n".join(v_lines))
            if db_data["total_vouchers"] > max_show:
                out.append(
                    f"_Showing {max_show} of {db_data['total_vouchers']} entries — reply \"daybook pdf\" for all._"
                )
            out.append(f"\n_Data as of: {db_data.get('last_sync_at') or 'N/A'}_")
            return out

        png, _, _ = generate_visual_by_type(
            engine, "daybook", company_query=db["company_name"], from_date=target_dt, to_date=target_dt
        )
        if db["total_vouchers"] == 0:
            latest_db = engine.get_daybook(db["company_name"], limit=5)
            png_latest, _, _ = generate_visual_by_type(engine, "daybook", company_query=db["company_name"])
            if asks_accounts and latest_db.get("total_vouchers", 0) > 0:
                lines = [f"No entries recorded on **{db['period']}** yet — latest entries (**{latest_db['period']}**):"]
                lines.extend(_format_daybook_block(latest_db, detailed_accts=True))
                return "\n".join(lines), ([(png_latest, lines[0])] if png_latest else [])

            latest_period = latest_db.get("period", "N/A")
            lines = [
                f"**{db['company_name']}** — Daybook ({db['period']})",
                f"No entries recorded on {db['period']} yet.",
                f"• Latest entries in Tally are from **{latest_period}** ({latest_db.get('total_vouchers', 0)} vouchers).",
                f"\n_Data as of: {db.get('last_sync_at') or 'N/A'}_",
            ]
            return "\n".join(lines), ([(png_latest, lines[0])] if png_latest else [])

        lines = _format_daybook_block(db, detailed_accts=asks_accounts)
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 4. Explicit Party Ledger Query ("Das tractor ledger", "Sharma ka khata")
    # ------------------------------------------------------------------
    if _has_any(text_low, ("ledger", "statement", "stament", "statment", "khata", "hisab", "hisaab")):
        matched = _try_fuzzy_ledger(session, company_hint, raw, min_score=65)
        if matched:
            c_name, l_name = matched
            stmt = engine.get_ledger_statement(c_name, l_name, limit=5)
            if "error" not in stmt:
                if wants_pdf or (wants_full and stmt["total_transactions"] > AUTO_PDF_LIST_THRESHOLD):
                    note = (
                        None
                        if wants_pdf
                        else f"Full statement has **{stmt['total_transactions']} entries** — complete multi-page Ledger PDF attached!"
                    )
                    return _return_pdf_response(
                        engine,
                        "ledger",
                        company_query=c_name,
                        ledger_query=l_name,
                        auto_overflow_note=note,
                    )
                png, _, _ = generate_visual_by_type(engine, "ledger_statement", company_query=c_name, ledger_query=l_name)
                lines = [
                    f"**{stmt['ledger_name']}** ({c_name})",
                    f"• **Opening:** {stmt['opening_balance']} | **Closing:** **{stmt['closing_balance']}**",
                    f"• **Total Dr:** {stmt['period_debit_formatted']} | **Total Cr:** {stmt['period_credit_formatted']}",
                    f"• **Entries:** {stmt['total_transactions']} in {stmt['period']}",
                    f"\n_Data as of: {stmt.get('last_sync_at') or 'N/A'}_",
                ]
                return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 5. Cash & Bank Balance
    # ------------------------------------------------------------------
    if _has_any(text_low, ("cash", "cashbook", "cash book", "bank", "bank balance", "paisa kitna", "liquid")):
        if wants_pdf:
            return _return_pdf_response(engine, "cash_bank", company_query=company_hint)
        cb = engine.get_cash_and_bank_balances(company_hint)
        if "error" in cb:
            return cb["error"], []
        png, _, _ = generate_visual_by_type(engine, "cash_bank", company_query=company_hint)
        cons = cb["consolidated"]
        sync_ts = max((c.get("last_sync_at") or "" for c in cb["companies"]), default="N/A")
        lines = [
            f"**Cash & Bank Position** (as of {cb['as_of_date']})",
            f"• **Cash-in-Hand:** {cons['total_cash_formatted']}",
            f"• **Bank Accounts:** {cons['total_bank_formatted']}",
            f"• **Bank OD/OCC:** {cons['total_od_formatted']}",
            f"• **Net Liquid Funds:** **{cons['net_liquid_formatted']}** ({cons['net_liquid_short']})",
            f"\n_Data as of: {sync_ts}_",
        ]
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 6. Profit & Loss / Expenses
    # ------------------------------------------------------------------
    if _has_any(text_low, ("profit", "loss", "pnl", "p&l", "p & l", "expense", "expenses", "kharcha", "munafa", "nuksan")):
        if wants_pdf:
            return _return_pdf_response(engine, "pnl", company_query=company_hint)
        pnl = engine.get_profit_and_loss(company_hint)
        if "error" in pnl:
            return pnl["error"], []
        png, _, _ = generate_visual_by_type(engine, "pnl_expenses", company_query=pnl["company_name"])
        tr = pnl["trading_account"]
        pl = pnl["profit_and_loss"]
        lines = [
            f"**{pnl['company_name']}** — Profit & Loss ({pnl['financial_year']})",
            f"• **Sales:** {tr['sales_formatted']} | **Purchases:** {tr['purchases_formatted']}",
            f"• **Gross Profit:** {tr['gross_profit_formatted']} ({tr['gross_margin_pct']}%)",
            f"• **Indirect Expenses:** {pl['indirect_expenses_formatted']}",
            f"• **{pl['status']}:** **{pl['net_profit_formatted']}** ({pl['net_margin_pct']}%)",
            f"\n_Data as of: {pnl.get('last_sync_at') or 'N/A'}_",
        ]
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 7. Trial Balance
    # ------------------------------------------------------------------
    if _has_any(text_low, ("trial balance", "trialbalance", "tb")):
        if wants_pdf or wants_full:
            return _return_pdf_response(engine, "trial_balance", company_query=company_hint)
        tb = engine.get_trial_balance(company_hint)
        if "error" in tb:
            return tb["error"], []
        png, _, _ = generate_visual_by_type(engine, "balance_sheet", company_query=tb["company_name"])
        status = "Balanced (₹0 diff)" if tb["is_balanced"] else f"Diff: ₹{tb['difference']}"
        lines = [
            f"**{tb['company_name']}** — Trial Balance ({tb['period']})",
            f"• **Total Debit:** **{tb['total_debit_formatted']}**",
            f"• **Total Credit:** **{tb['total_credit_formatted']}**",
            f"• **Status:** {status} ({len(tb['groups'])} groups)",
            f"\n_Tip: Reply \"trial balance pdf\" for the full group-wise PDF._",
            f"_Data as of: {tb.get('last_sync_at') or 'N/A'}_",
        ]
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 8. Balance Sheet
    # ------------------------------------------------------------------
    if _has_any(text_low, ("balance sheet", "balancesheet", "bs", "assets", "liabilities")):
        if wants_pdf:
            return _return_pdf_response(engine, "balance_sheet", company_query=company_hint)
        bs = engine.get_balance_sheet(company_hint)
        if "error" in bs:
            return bs["error"], []
        png, _, _ = generate_visual_by_type(engine, "balance_sheet", company_query=bs["company_name"])
        bc = bs["balance_check"]
        status = "Tallied (₹0 diff)" if bc["is_tallied"] else f"Diff: ₹{bc['difference']}"
        lines = [
            f"**{bs['company_name']}** — Balance Sheet ({bs['as_of_date']})",
            f"• **Total Assets:** **{bs['assets']['total_formatted']}** ({bs['assets']['total_short']})",
            f"• **Liabilities & Equity:** **{bs['liabilities_and_equity']['total_formatted']}**",
            f"• **Check:** {status}",
            f"\n_Data as of: {bs.get('last_sync_at') or 'N/A'}_",
        ]
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 9. Sales & Purchases Summary
    # ------------------------------------------------------------------
    if _has_any(text_low, ("sales", "sale", "revenue", "turnover", "bikri", "purchase", "purchases", "kharidi")):
        mode = "purchase" if _has_any(text_low, ("purchase", "purchases", "kharidi")) and not _has_any(text_low, ("sales", "sale", "bikri")) else "sales"
        if wants_pdf:
            return _return_pdf_response(engine, mode, company_query=company_hint)
        res = engine.get_sales_purchase_summary(company_hint, mode=mode, group_by="month")
        if "error" in res:
            return res["error"], []
        if wants_full and res.get("voucher_count", 0) > AUTO_PDF_LIST_THRESHOLD:
            return _return_pdf_response(
                engine,
                mode,
                company_query=res["company_name"],
                auto_overflow_note=f"Complete {mode} breakdown ({res['voucher_count']} vouchers) attached as PDF!",
            )
        png, _, _ = generate_visual_by_type(engine, "sales_trend", company_query=res["company_name"])
        recent_m = res.get("breakdown", [])[-4:]
        m_lines = [f"• {r['key']}: **{r['formatted']}** ({r['voucher_count']} bills)" for r in recent_m]
        lines = [
            f"**{res['company_name']}** — {res['mode']}",
            f"• **FY Total:** **{res['total_short']}** ({res['voucher_count']} vouchers)",
            "\n" + "\n".join(m_lines),
            f"\n_Data as of: {res.get('last_sync_at') or 'N/A'}_",
        ]
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 10. Stock / Inventory
    # ------------------------------------------------------------------
    if _has_any(text_low, ("stock", "inventory", "maal", "godown")):
        st = engine.get_stock_summary(company_hint, limit=5)
        if "error" in st:
            return st["error"], []
        if wants_pdf or (wants_full and st["item_count"] > AUTO_PDF_LIST_THRESHOLD):
            note = (
                None
                if wants_pdf
                else f"Complete list of all **{st['item_count']} stock items** exceeds Telegram's message limit — full PDF attached!"
            )
            return _return_pdf_response(
                engine,
                "stock",
                company_query=st["company_name"],
                auto_overflow_note=note,
            )
        png, _, _ = generate_visual_by_type(engine, "executive_dashboard", company_query=st["company_name"])
        top_i = [f"• {i['name']}: {i['closing_qty']:g} {i['unit'] or ''} (**{i['formatted_value']}**)" for i in st["items"][:5]]
        lines = [
            f"**{st['company_name']}** — Stock Summary ({st['item_count']} items)",
            f"• **Total Stock Value:** **{st['total_stock_short']}** ({st['total_stock_formatted']})",
        ]
        if top_i:
            lines.append("\n" + "\n".join(top_i))
        lines.append(f"\n_Data as of: {st.get('last_sync_at') or 'N/A'}_")
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 11. GST Summary
    # ------------------------------------------------------------------
    if _has_any(text_low, ("gst", "cgst", "sgst", "igst", "tax")):
        if wants_pdf:
            return _return_pdf_response(engine, "gst", company_query=company_hint)
        gst = engine.get_gst_summary(company_hint)
        if "error" in gst:
            return gst["error"], []
        png, _, _ = generate_visual_by_type(engine, "executive_dashboard", company_query=gst["company_name"])
        lines = [
            f"**{gst['company_name']}** — GST Summary ({gst['period']})",
            f"• **Output GST:** {gst['output_gst_formatted']}",
            f"• **Input ITC:** {gst['input_gst_formatted']}",
            f"• **{gst['status']}:** **{gst['net_gst_formatted']}**",
            f"\n_Data as of: {gst.get('last_sync_at') or 'N/A'}_",
        ]
        return "\n".join(lines), ([(png, lines[0])] if png else [])

    # ------------------------------------------------------------------
    # 12. Dashboard / Business Overview / Summary
    # ------------------------------------------------------------------
    if _has_any(text_low, ("dashboard", "overview", "summary", "business status", "report", "kaisa chal raha")):
        if wants_pdf:
            return _return_pdf_response(engine, "overview", company_query=company_hint)
        png, caption, _ = generate_visual_by_type(engine, "executive_dashboard", company_query=company_hint)
        if png:
            return caption, [(png, caption)]

    # ------------------------------------------------------------------
    # 13. Direct Party Name Lookup (even without typing the word "ledger"!)
    #     High threshold (82%) so normal questions still fall through to Gemini AI.
    # ------------------------------------------------------------------
    matched_direct = _try_fuzzy_ledger(session, company_hint, raw, min_score=82)
    if matched_direct:
        c_name, l_name = matched_direct
        stmt = engine.get_ledger_statement(c_name, l_name, limit=5)
        if "error" not in stmt:
            if wants_pdf or (wants_full and stmt["total_transactions"] > AUTO_PDF_LIST_THRESHOLD):
                note = (
                    None
                    if wants_pdf
                    else f"Full statement has **{stmt['total_transactions']} entries** — complete multi-page Ledger PDF attached!"
                )
                return _return_pdf_response(
                    engine,
                    "ledger",
                    company_query=c_name,
                    ledger_query=l_name,
                    auto_overflow_note=note,
                )
            png, _, _ = generate_visual_by_type(engine, "ledger_statement", company_query=c_name, ledger_query=l_name)
            lines = [
                f"**{stmt['ledger_name']}** ({c_name})",
                f"• **Opening:** {stmt['opening_balance']} | **Closing:** **{stmt['closing_balance']}**",
                f"• **Total Dr:** {stmt['period_debit_formatted']} | **Total Cr:** {stmt['period_credit_formatted']}",
                f"• **Entries:** {stmt['total_transactions']} in {stmt['period']}",
                f"\n_Data as of: {stmt.get('last_sync_at') or 'N/A'}_",
            ]
            return "\n".join(lines), ([(png, lines[0])] if png else [])

    return None
