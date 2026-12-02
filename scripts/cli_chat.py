"""Interactive local CLI chat for testing Tally AI Q&A before/alongside Telegram."""

from __future__ import annotations

import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from backend.accounting.engine import TallyAccountingEngine
from backend.ai.agent import TallyAIAgent
from backend.db.engine import get_db_session, init_db


def main() -> None:
    init_db()
    agent = TallyAIAgent()
    print("=" * 64)
    print("  Tally AI Financial Assistant — Local CLI Chat")
    print("=" * 64)
    print("Commands: /companies, /overview, /cash, /clear, /quit")
    if not agent.is_configured:
        print("Note: GEMINI_API_KEY is not set in .env yet (slash commands still work!).")
    print()

    while True:
        try:
            q = input("You > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nBye!")
            break
        if not q:
            continue
        if q.lower() in ("/quit", "/exit", "quit", "exit"):
            break
        if q.lower() == "/clear":
            agent.clear_history("cli")
            print("Assistant > Memory cleared.\n")
            continue

        with get_db_session() as session:
            eng = TallyAccountingEngine(session)
            if q.lower() == "/companies":
                data = eng.list_companies()
                for c in data["companies"]:
                    print(f" - {c['name']} ({c['voucher_count']} vouchers, synced {c['last_sync_at']})")
                print()
                continue
            if q.lower() == "/overview":
                ov = eng.get_multi_company_overview()
                print("Consolidated:", ov.get("consolidated_totals"))
                for c in ov.get("companies", []):
                    print(" ", c)
                print()
                continue
            if q.lower() == "/cash":
                res = eng.get_cash_and_bank_balances()
                print("Consolidated Cash & Bank:", res.get("consolidated"))
                print()
                continue

            ans = agent.ask(session, q, session_key="cli")
            print(f"\nAssistant >\n{ans}\n")


if __name__ == "__main__":
    sys.exit(main() or 0)
