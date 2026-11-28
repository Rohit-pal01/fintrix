"""Text-to-SQL Engine with Schema Retrieval, Generation, Safety, Execution, and Repair."""
import uuid
import re
from datetime import date, datetime
from typing import Dict, List, Any, Optional
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.core.config import settings
from app.core.llm import llm_client
from app.tools.validator import validate_sql, extract_tables, SQLValidationError
from app.db.models import Category, Account, Transaction

class RunSQLInput(BaseModel):
    question: str = Field(..., description="The natural language question to translate and execute via SQL.")
    user_id: Optional[int] = Field(None, description="Current authenticated user id for row scoping.")

class RunSQLOutput(BaseModel):
    query_id: str
    sql: str
    tables: List[str]
    rows: List[Dict[str, Any]]
    row_count: int
    error: Optional[str] = None

SCHEMA_DESCRIPTIONS = """
Database Schema (PostgreSQL/SQLite compatible):
- users (user_id INT PRIMARY KEY, name TEXT)
  * Represents the web application user login session (e.g. 'Guest_c2be49'). This is NOT the customer name or bank account holder name. Customer names are only in document PDF files.
- accounts (account_id INT PRIMARY KEY, user_id INT, account_type TEXT, bank_name TEXT, opening_balance NUMERIC)
  * account_type values: 'savings', 'current', 'credit_card', 'loan'
  * IMPORTANT: account_id is an internal database serial ID (e.g. 1, 2, 28), NOT a bank account number! Real bank account numbers (e.g. 00000010111171171) are NOT stored in SQL; they only exist in statement PDF documents.
- categories (category_id INT PRIMARY KEY, name TEXT UNIQUE, type TEXT)
  * name values: 'food', 'rent', 'utilities', 'transport', 'entertainment', 'shopping', 'healthcare', 'education', 'travel', 'groceries', 'insurance', 'investments', 'salary', 'freelance', 'dividends', 'cashback'
  * type values: 'income', 'expense'
- transactions (txn_id BIGINT PRIMARY KEY, user_id INT, account_id INT, txn_date DATE, amount NUMERIC, direction TEXT, category_id INT, merchant TEXT, description TEXT, source_hash TEXT)
  * direction values: 'debit' (money spent/outflow), 'credit' (money received/inflow)
  * amount is always positive NUMERIC(14,2)
- budgets (budget_id INT PRIMARY KEY, user_id INT, category_id INT, month DATE, limit_amount NUMERIC)
  * month is the 1st of the month (e.g. '2026-11-01')
- bills (bill_id INT PRIMARY KEY, user_id INT, name TEXT, amount NUMERIC, due_date DATE, status TEXT)
  * status values: 'paid', 'pending', 'overdue'
- goals (goal_id INT PRIMARY KEY, user_id INT, description TEXT, target_amount NUMERIC, target_date DATE)

CRITICAL RULES:
1. Always filter by user_id = {user_id}.
2. Use direction = 'debit' for expenses/spending/withdrawals and direction = 'credit' for income/earnings/deposits/credited amounts.
3. For monthly date filtering:
   - When the user asks about a named month (e.g. "in May", "amount credited in may", "in October") WITHOUT specifying a year, filter by month dynamically using EXTRACT(MONTH FROM txn_date) = <month_number> (e.g. EXTRACT(MONTH FROM txn_date) = 5 for May). This ensures queries work for user statements across any year (e.g. 2018, 2024, 2026).
   - If the user explicitly specifies a year, filter by both: EXTRACT(MONTH FROM txn_date) = 5 AND EXTRACT(YEAR FROM txn_date) = 2018.
   - For relative phrases without a month name like "this month" or "last month", reference CURRENT DATE: 2026-11-24 (e.g. txn_date >= '2026-11-01' AND txn_date <= '2026-11-30').
4. Only return valid single SELECT queries. No comments, no writes.
5. For affordability, purchase feasibility, or available balance inquiries (e.g. "Can I buy a car of 10 lakh?", "Can I afford X?", "What is my balance?", "Do I have enough money?", "what is my current balance"):
   Query the true net available balance by adding account opening balance to ledger transactions:
   SELECT (COALESCE((SELECT opening_balance FROM accounts WHERE user_id = {user_id} LIMIT 1), 0) + COALESCE((SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) FROM transactions WHERE user_id = {user_id}), 0)) AS available_balance;
6. Financial ledger tables only record mathematical transactions, opening balances, and budgets. Customer personal identity (bank account number, acc no, a/c no, customer name, holder name, address, branch, IFSC, phone) and contract terms are stored in document PDF files and must NEVER be queried via SQL. If the user asks for account numbers or personal details, do NOT query account_id or users.name.
7. Metaphors & Idiom Translation:
   - "burn cash", "burning through money", "bleeding cash", "hole in pocket", "splurging", "spending like water" -> Calculate total debits / expenses:
     SELECT COALESCE(SUM(amount), 0) AS total_spent FROM transactions WHERE user_id = {user_id} AND direction = 'debit';
   - "cushion", "nest egg", "rainy day fund", "safety net", "emergency stash", "dough", "financial health" -> Query available balance:
     SELECT (COALESCE((SELECT opening_balance FROM accounts WHERE user_id = {user_id} LIMIT 1), 0) + COALESCE((SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) FROM transactions WHERE user_id = {user_id}), 0)) AS available_balance;
   - "in the red", "over budget", "tighten belt" -> Query budget vs actual spending:
     SELECT b.limit_amount AS budget_limit, COALESCE(SUM(t.amount), 0) AS actual_spent, (b.limit_amount - COALESCE(SUM(t.amount), 0)) AS remaining_budget FROM budgets b JOIN categories c ON b.category_id = c.category_id LEFT JOIN transactions t ON t.category_id = c.category_id AND t.user_id = b.user_id AND t.direction = 'debit' WHERE b.user_id = {user_id} GROUP BY b.limit_amount;
"""

FEW_SHOT_EXAMPLES = [
    {
        "question": "I want to purchase a car which cost 10 lakh rupee can I buy it tomorrow?",
        "sql": "SELECT (COALESCE((SELECT opening_balance FROM accounts WHERE user_id = {user_id} LIMIT 1), 0) + COALESCE((SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) FROM transactions WHERE user_id = {user_id}), 0)) AS available_balance;"
    },
    {
        "question": "What is my current account balance?",
        "sql": "SELECT (COALESCE((SELECT opening_balance FROM accounts WHERE user_id = {user_id} LIMIT 1), 0) + COALESCE((SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) FROM transactions WHERE user_id = {user_id}), 0)) AS available_balance;"
    },
    {
        "question": "How much did I spend on food last month?",
        "sql": "SELECT COALESCE(SUM(t.amount), 0) AS total_food_spending FROM transactions t JOIN categories c ON t.category_id = c.category_id WHERE t.user_id = {user_id} AND c.name = 'food' AND t.direction = 'debit' AND t.txn_date >= '2026-10-01' AND t.txn_date <= '2026-10-31';"
    },
    {
        "question": "What is my total spending by category?",
        "sql": "SELECT c.name AS category, COALESCE(SUM(t.amount), 0) AS total_spent FROM categories c JOIN transactions t ON c.category_id = t.category_id WHERE t.user_id = {user_id} AND t.direction = 'debit' GROUP BY c.name ORDER BY total_spent DESC;"
    },
    {
        "question": "What is my total spending by category this month?",
        "sql": "SELECT c.name AS category, COALESCE(SUM(t.amount), 0) AS total_spent FROM categories c LEFT JOIN transactions t ON c.category_id = t.category_id AND t.user_id = {user_id} AND t.direction = 'debit' AND t.txn_date >= '2026-11-01' AND t.txn_date <= '2026-11-30' WHERE c.type = 'expense' GROUP BY c.name ORDER BY total_spent DESC;"
    },
    {
        "question": "What are my top 5 merchants by spending over the last 3 months?",
        "sql": "SELECT t.merchant, COALESCE(SUM(t.amount), 0) AS total_spent FROM transactions t WHERE t.user_id = {user_id} AND t.direction = 'debit' AND t.txn_date >= '2026-08-25' AND t.txn_date <= '2026-11-24' AND t.merchant IS NOT NULL GROUP BY t.merchant ORDER BY total_spent DESC LIMIT 5;"
    },
    {
        "question": "What is my budget vs actual spending for food this month?",
        "sql": "SELECT b.limit_amount AS budget_limit, COALESCE(SUM(t.amount), 0) AS actual_spent, (b.limit_amount - COALESCE(SUM(t.amount), 0)) AS remaining_budget FROM budgets b JOIN categories c ON b.category_id = c.category_id LEFT JOIN transactions t ON t.category_id = c.category_id AND t.user_id = b.user_id AND t.direction = 'debit' AND t.txn_date >= '2026-11-01' AND t.txn_date <= '2026-11-30' WHERE b.user_id = {user_id} AND c.name = 'food' AND b.month = '2026-11-01' GROUP BY b.limit_amount;"
    },
    {
        "question": "Do I have any pending or overdue bills?",
        "sql": "SELECT bill_id, name, amount, due_date, status FROM bills WHERE user_id = {user_id} AND status IN ('pending', 'overdue') ORDER BY due_date ASC;"
    },
    {
        "question": "What was my total income vs total expenses over the last 6 months?",
        "sql": "SELECT t.direction, COALESCE(SUM(t.amount), 0) AS total_amount FROM transactions t WHERE t.user_id = {user_id} AND t.txn_date >= '2026-05-24' AND t.txn_date <= '2026-11-24' GROUP BY t.direction;"
    }
]

def retrieve_schema_context(db: Session, user_id: int) -> str:
    """Retrieve dynamic schema context with distinct user values for prompt grounding."""
    cats = db.query(Category.name).all()
    cat_names = [c[0] for c in cats] if cats else []

    accounts = db.query(Account.account_type, Account.bank_name).filter_by(user_id=user_id).all()
    acc_summary = [f"{a[0]} ({a[1]})" for a in accounts] if accounts else []

    return f"{SCHEMA_DESCRIPTIONS.format(user_id=user_id)}\nKnown Categories: {', '.join(cat_names)}\nUser Accounts: {', '.join(acc_summary)}"

def normalize_query_terms(text: str) -> str:
    """Normalize common typos in user banking and financial queries."""
    typo_map = {
        r'\bmoths?\b': 'month',
        r'\bmnths?\b': 'month',
        r'\bopen+en+ing\b': 'opening',
        r'\bopn+ing\b': 'opening',
        r'\btrabsactions?\b': 'transaction',
        r'\btransations?\b': 'transaction',
        r'\bwithdrwals?\b': 'withdrawal',
        r'\bwithdrwal\b': 'withdrawal',
        r'\bwithdrawls?\b': 'withdrawal',
        r'\bbalnce\b': 'balance',
        r'\bstatment\b': 'statement'
    }
    for pat, repl in typo_map.items():
        text = re.sub(pat, repl, text, flags=re.IGNORECASE)
    return text

def deterministic_text_to_sql(question: str, user_id: int) -> str:
    """
    Deterministic Text-to-SQL compiler for self-contained/eval/mock mode.
    Handles aggregations, category breakdowns, bills, budgets, and merchants.
    """
    q = normalize_query_terms(question.lower())

    # Generic Month Name mapping
    month_names = {
        "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
        "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6,
        "july": 7, "jul": 7, "august": 8, "aug": 8, "september": 9, "sep": 9,
        "october": 10, "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12
    }

    # Opening balance / balance at start of statement / month or date of opening balance
    if any(k in q for k in ["opening balance", "balance at start", "start balance", "initial balance", "balance as on", "date of the opening", "date of opening", "date at start", "month of opening", "month of the opening"]):
        return (f"SELECT a.opening_balance, MIN(t.txn_date) AS start_date "
                f"FROM accounts a LEFT JOIN transactions t ON a.user_id = t.user_id "
                f"WHERE a.user_id = {user_id} GROUP BY a.opening_balance;")

    # First transaction date / earliest transaction
    if any(k in q for k in ["first transaction", "earliest transaction", "initial transaction", "starting transaction"]):
        return (f"SELECT t.txn_id, t.txn_date, t.amount, t.direction, t.description, t.merchant "
                f"FROM transactions t WHERE t.user_id = {user_id} ORDER BY t.txn_date ASC LIMIT 1;")

    # Affordability / Purchase / Balance queries (handles any phrasing & financial metaphors:
    # "is it possible to get a bike for 1.5 lakh", "can my wallet handle", "rainy day fund", "nest egg", "cushion", "safety net", "what is my balance")
    balance_inquiry = any(k in q for k in ["balance", "how much money", "available funds", "my savings", "net worth", "current balance", "cushion", "nest egg", "rainy day", "safety net", "emergency fund", "stash", "dough", "financial standing"])
    feasibility_words = ["can i", "could i", "can we", "is it possible", "am i able", "able to", "capable of", "handle", "permit", "allow", "feasible", "afford", "enough", "wallet", "pocket", "bandwidth", "do i have"]
    intent_words = ["want to", "planning to", "thinking of", "would like to", "wish to", "hope to", "tomorrow", "next week", "future"]
    action_words = ["buy", "purchase", "get", "take", "acquire", "order", "book", "spend on"]
    assets = ["car", "bike", "vehicle", "flat", "house", "apartment", "property", "phone", "iphone", "laptop", "macbook", "watch", "gadget", "trip", "vacation", "flight", "ticket"]

    has_feasibility = any(w in q for w in feasibility_words)
    has_intent = any(w in q for w in intent_words)
    has_action = any(w in q for w in action_words)
    has_asset = any(w in q for w in assets)

    if balance_inquiry or has_feasibility or (has_intent and (has_action or has_asset)) or (has_action and has_asset):
        return (f"SELECT (COALESCE((SELECT opening_balance FROM accounts WHERE user_id = {user_id} LIMIT 1), 0) + "
                f"COALESCE((SELECT SUM(CASE WHEN direction = 'credit' THEN amount ELSE -amount END) FROM transactions WHERE user_id = {user_id}), 0)) AS available_balance;")

    # High spending / burning cash / bleed money metaphors
    if any(k in q for k in ["burn", "burning", "bleed", "bleeding", "hole in", "splurge", "splurging", "spending like water"]):
        return (f"SELECT COALESCE(SUM(amount), 0) AS total_spent "
                f"FROM transactions WHERE user_id = {user_id} AND direction = 'debit';")

    # Credit / deposit / credited in month (e.g. "total amount credited in may month", "how many time amount credited in may")
    if any(k in q for k in ["credit", "deposit", "credited", "deposited", "received"]):
        target_m = None
        for m_name, m_num in month_names.items():
            if re.search(r'\b' + m_name + r'\b', q):
                target_m = m_num
                break
        year_match = re.search(r'\b(20\d\d)\b', q)
        year_clause = f"AND EXTRACT(YEAR FROM txn_date) = {year_match.group(1)} " if year_match else ""
        is_count = any(k in q for k in ["how many", "count", "number of", "how often", "times", "frequency"])

        if is_count:
            if target_m:
                return (f"SELECT COUNT(*) AS transaction_count "
                        f"FROM transactions WHERE user_id = {user_id} AND direction = 'credit' "
                        f"AND EXTRACT(MONTH FROM txn_date) = {target_m} {year_clause};")
            else:
                return (f"SELECT COUNT(*) AS transaction_count "
                        f"FROM transactions WHERE user_id = {user_id} AND direction = 'credit';")

        if target_m:
            return (f"SELECT COALESCE(SUM(amount), 0) AS total_credited "
                    f"FROM transactions WHERE user_id = {user_id} AND direction = 'credit' "
                    f"AND EXTRACT(MONTH FROM txn_date) = {target_m} {year_clause};")
        else:
            return (f"SELECT COALESCE(SUM(amount), 0) AS total_credited "
                    f"FROM transactions WHERE user_id = {user_id} AND direction = 'credit';")

    # Debit / spend / spent / withdrawal in month (e.g. "total amount spent in may", "how many times debited")
    if any(k in q for k in ["spent", "spend", "debit", "debited", "withdrawal", "withdrawn"]) and not any(k in q for k in ["food", "grocer", "category", "merchant"]):
        target_m = None
        for m_name, m_num in month_names.items():
            if re.search(r'\b' + m_name + r'\b', q):
                target_m = m_num
                break
        year_match = re.search(r'\b(20\d\d)\b', q)
        year_clause = f"AND EXTRACT(YEAR FROM txn_date) = {year_match.group(1)} " if year_match else ""
        is_count = any(k in q for k in ["how many", "count", "number of", "how often", "times", "frequency"])

        if is_count:
            if target_m:
                return (f"SELECT COUNT(*) AS transaction_count "
                        f"FROM transactions WHERE user_id = {user_id} AND direction = 'debit' "
                        f"AND EXTRACT(MONTH FROM txn_date) = {target_m} {year_clause};")
            else:
                return (f"SELECT COUNT(*) AS transaction_count "
                        f"FROM transactions WHERE user_id = {user_id} AND direction = 'debit';")

        if target_m:
            return (f"SELECT COALESCE(SUM(amount), 0) AS total_spent "
                    f"FROM transactions WHERE user_id = {user_id} AND direction = 'debit' "
                    f"AND EXTRACT(MONTH FROM txn_date) = {target_m} {year_clause};")

    # Food spend last month
    if "food" in q and ("last month" in q or "previous month" in q or "october" in q):
        return (f"SELECT COALESCE(SUM(t.amount), 0) AS food_spend_last_month "
                f"FROM transactions t JOIN categories c ON t.category_id = c.category_id "
                f"WHERE t.user_id = {user_id} AND c.name = 'food' AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-10-01' AND t.txn_date <= '2026-10-31';")

    # Food spend this month
    if "food" in q and ("this month" in q or "current month" in q or "november" in q):
        return (f"SELECT COALESCE(SUM(t.amount), 0) AS food_spend_this_month "
                f"FROM transactions t JOIN categories c ON t.category_id = c.category_id "
                f"WHERE t.user_id = {user_id} AND c.name = 'food' AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-11-01' AND t.txn_date <= '2026-11-30';")

    # Groceries spend last month
    if "grocer" in q and ("last month" in q or "october" in q):
        return (f"SELECT COALESCE(SUM(t.amount), 0) AS groceries_spend_last_month "
                f"FROM transactions t JOIN categories c ON t.category_id = c.category_id "
                f"WHERE t.user_id = {user_id} AND c.name = 'groceries' AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-10-01' AND t.txn_date <= '2026-10-31';")

    # Spending by category this month
    if "category" in q and ("this month" in q or "november" in q or "current month" in q):
        return (f"SELECT c.name AS category, COALESCE(SUM(t.amount), 0) AS total_spent "
                f"FROM categories c LEFT JOIN transactions t ON c.category_id = t.category_id "
                f"AND t.user_id = {user_id} AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-11-01' AND t.txn_date <= '2026-11-30' "
                f"WHERE c.type = 'expense' GROUP BY c.name ORDER BY total_spent DESC;")

    # Spending by category last month
    if "category" in q and ("last month" in q or "october" in q):
        return (f"SELECT c.name AS category, COALESCE(SUM(t.amount), 0) AS total_spent "
                f"FROM categories c LEFT JOIN transactions t ON c.category_id = t.category_id "
                f"AND t.user_id = {user_id} AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-10-01' AND t.txn_date <= '2026-10-31' "
                f"WHERE c.type = 'expense' GROUP BY c.name ORDER BY total_spent DESC;")

    # General Spending by category (across all user transactions / statement period)
    if "category" in q or ("breakdown" in q and "spending" in q):
        return (f"SELECT c.name AS category, COALESCE(SUM(t.amount), 0) AS total_spent "
                f"FROM categories c JOIN transactions t ON c.category_id = t.category_id "
                f"WHERE t.user_id = {user_id} AND t.direction = 'debit' "
                f"GROUP BY c.name ORDER BY total_spent DESC;")

    # Top merchants
    if "merchant" in q:
        limit_match = re.search(r'top\s+(\d+)', q)
        lim = int(limit_match.group(1)) if limit_match else 5
        return (f"SELECT t.merchant, COALESCE(SUM(t.amount), 0) AS total_spent "
                f"FROM transactions t WHERE t.user_id = {user_id} AND t.direction = 'debit' "
                f"AND t.merchant IS NOT NULL GROUP BY t.merchant ORDER BY total_spent DESC LIMIT {lim};")

    # Total spending / expenses this month
    if any(k in q for k in ["total spend", "total expense", "did i spend", "spend this month", "spending this month"]) and ("this month" in q or "november" in q or "current month" in q):
        return (f"SELECT COALESCE(SUM(t.amount), 0) AS total_spent_this_month "
                f"FROM transactions t WHERE t.user_id = {user_id} AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-11-01' AND t.txn_date <= '2026-11-30';")

    # Total spending last month
    if ("total spend" in q or "total expense" in q or "how much did i spend" in q) and "last month" in q:
        return (f"SELECT COALESCE(SUM(t.amount), 0) AS total_spent_last_month "
                f"FROM transactions t WHERE t.user_id = {user_id} AND t.direction = 'debit' "
                f"AND t.txn_date >= '2026-10-01' AND t.txn_date <= '2026-10-31';")

    # Income vs expense
    if "income" in q and ("expense" in q or "spent" in q):
        return (f"SELECT t.direction, COALESCE(SUM(t.amount), 0) AS total_amount "
                f"FROM transactions t WHERE t.user_id = {user_id} GROUP BY t.direction;")

    # Total salary / income
    if "salary" in q or "income" in q:
        return (f"SELECT COALESCE(SUM(t.amount), 0) AS total_income "
                f"FROM transactions t WHERE t.user_id = {user_id} AND t.direction = 'credit';")

    # Budget vs actual
    if "budget" in q:
        cat_match = "food"
        for c in ["food", "groceries", "entertainment", "shopping"]:
            if c in q:
                cat_match = c
                break
        return (f"SELECT b.limit_amount AS budget_limit, COALESCE(SUM(t.amount), 0) AS actual_spent, "
                f"(b.limit_amount - COALESCE(SUM(t.amount), 0)) AS remaining_budget "
                f"FROM budgets b JOIN categories c ON b.category_id = c.category_id "
                f"LEFT JOIN transactions t ON t.category_id = c.category_id AND t.user_id = b.user_id "
                f"AND t.direction = 'debit' AND t.txn_date >= '2026-11-01' AND t.txn_date <= '2026-11-30' "
                f"WHERE b.user_id = {user_id} AND c.name = '{cat_match}' AND b.month = '2026-11-01' "
                f"GROUP BY b.limit_amount;")

    # Bills / upcoming / overdue
    if "bill" in q:
        if "overdue" in q:
            return f"SELECT bill_id, name, amount, due_date, status FROM bills WHERE user_id = {user_id} AND status = 'overdue' ORDER BY due_date ASC;"
        if "pending" in q:
            return f"SELECT bill_id, name, amount, due_date, status FROM bills WHERE user_id = {user_id} AND status = 'pending' ORDER BY due_date ASC;"
        return f"SELECT bill_id, name, amount, due_date, status FROM bills WHERE user_id = {user_id} ORDER BY due_date ASC;"

    # Universal Dynamic Search: Handles ANY user inquiry for specific transactions
    # (e.g. "all cheque withdrawals", "show all crypto purchases", "find uber rides", "any dividend credits")
    # Dynamically extracts the user's target financial entity without requiring hardcoded word lists!
    search_match = re.search(r'\b(?:all|show|list|find|any|every|my|search)\s+([a-zA-Z0-9_\-\s]{2,40}?)(?:\s+(?:transactions|txns|payments|expenses|charges|entries|items|records|history))?$', q)
    if search_match:
        raw_keyword = search_match.group(1).strip()
        # Clean filler words
        tokens = [w for w in re.split(r'\s+', raw_keyword) if w not in ["me", "the", "my", "all", "of", "in", "for", "a", "an", "recent", "past"]]
        if tokens:
            target_term = tokens[0]  # Take primary entity (e.g. "cheque", "crypto", "dividend", "uber")
            dir_clause = "AND t.direction = 'credit'" if any(w in q for w in ["credit", "deposit", "income", "refund", "dividend", "salary"]) else "AND t.direction = 'debit'"
            return (f"SELECT t.txn_date, t.description, t.amount, t.direction, COALESCE(c.name, 'other') AS category "
                    f"FROM transactions t LEFT JOIN categories c ON t.category_id = c.category_id "
                    f"WHERE t.user_id = {user_id} AND LOWER(t.description) LIKE '%{target_term}%' {dir_clause} "
                    f"ORDER BY t.txn_date DESC LIMIT 50;")

    # Goals
    if "goal" in q:
        return f"SELECT goal_id, description, target_amount, target_date FROM goals WHERE user_id = {user_id};"

    # General recent transactions request
    if any(k in q for k in ["recent", "latest", "last", "history", "statement", "activity", "transaction", "transations", "txns"]):
        return (f"SELECT t.txn_id, t.txn_date, t.amount, t.direction, c.name AS category, t.merchant "
                f"FROM transactions t LEFT JOIN categories c ON t.category_id = c.category_id "
                f"WHERE t.user_id = {user_id} ORDER BY t.txn_date DESC LIMIT 10;")

    # Default fallback: return 0 rows query so bidirectional fallback to documents engages immediately
    return f"SELECT txn_id FROM transactions WHERE user_id = {user_id} AND 1=0;"

def generate_sql(question: str, schema_context: str, user_id: int, feedback: Optional[str] = None) -> str:
    """Generate SQL from question using Live AI LLM (Gemini, OpenAI, Groq) or deterministic compiler."""
    if llm_client.is_live_ai_enabled():
        system_prompt = f"""{schema_context}

CRITICAL INSTRUCTIONS FOR SQL GENERATION:
1. Return ONLY the raw SQL query. Single SELECT statement only. No explanations, no markdown backticks.
2. UNIVERSAL METAPHOR & COLLOQUIAL INTENT RESOLUTION:
   The user may express their questions using any metaphor, idiom, colloquialism, or indirect phrasing (e.g., "what's the damage", "can my pocket take the hit", "am I bleeding dry", "do I have enough gas in the tank", "how fat was my paycheck", "splurging", "in the red", "financial health"):
   - DEDUCTION OF INTENT: Always translate the underlying financial meaning into structured database terms:
     * Metaphors for spending/loss/damage/bleeding/splurge/outflow -> Calculate debits: SUM(amount) WHERE direction = 'debit'
     * Metaphors for money left/cushion/gas in the tank/surviving/standing/affordability -> Query net available balance (opening balance + credits - debits)
     * Metaphors for paycheck/dough/bread/bacon/haul/earnings -> Calculate credits: SUM(amount) WHERE direction = 'credit'
     * Metaphors for budget health/tightening belts/in the red -> Query budgets vs actual transactions
3. Always scope queries to user_id = {user_id}. Never query personal identity or bank account numbers via SQL.
"""
        prompt = f"User Question: '{question}'\nGenerate the single optimal SQL query for user_id={user_id} based on the financial intent:"
        if feedback:
            prompt += f"\nPrevious attempt failed with error: {feedback}. Please fix the SQL."

        ai_response = llm_client.complete(prompt, system_prompt=system_prompt)
        if ai_response:
            # Clean possible markdown ticks
            clean_sql = re.sub(r'```(?:sql)?', '', ai_response).strip()
            clean_sql = clean_sql.strip('`').strip()
            # If AI returned a valid query
            if clean_sql.upper().startswith("SELECT"):
                return clean_sql

    # Deterministic compiler fallback for self-contained mode, testing, or API failure
    sql = deterministic_text_to_sql(question, user_id)
    if feedback and "syntax error" in feedback.lower():
        sql = sql.replace(";;", ";")
    return sql

def execute_sql(db: Session, sql: str, user_id: int) -> RunSQLOutput:
    """
    Validate, execute SQL with timeout and row limit, and return structured output.
    """
    query_id = f"q_{uuid.uuid4().hex[:8]}"

    # 1. Validation
    is_valid, error_msg = validate_sql(sql, expected_user_id=user_id)
    if not is_valid:
        return RunSQLOutput(
            query_id=query_id,
            sql=sql,
            tables=list(extract_tables(sql)),
            rows=[],
            row_count=0,
            error=f"SQL Validation Error: {error_msg}"
        )

    tables = list(extract_tables(sql))

    # 2. Execution with safety row limit
    try:
        # Clean semicolon for wrapper if necessary
        exec_sql = sql.strip().rstrip(';')
        
        # Dialect compatibility: If running on SQLite (local/eval), translate ANSI EXTRACT to strftime
        dialect_name = db.bind.dialect.name if (db and db.bind) else ""
        if dialect_name == "sqlite":
            exec_sql = re.sub(r'EXTRACT\s*\(\s*MONTH\s+FROM\s+([a-zA-Z0-9_.]+)\s*\)', r"CAST(strftime('%m', \1) AS INTEGER)", exec_sql, flags=re.IGNORECASE)
            exec_sql = re.sub(r'EXTRACT\s*\(\s*YEAR\s+FROM\s+([a-zA-Z0-9_.]+)\s*\)', r"CAST(strftime('%Y', \1) AS INTEGER)", exec_sql, flags=re.IGNORECASE)

        # Wrap query to enforce hard limit
        limited_sql = f"SELECT * FROM ({exec_sql}) AS q_sub LIMIT {settings.MAX_QUERY_ROWS};"
        
        result = db.execute(text(limited_sql))
        rows = [dict(row._mapping) for row in result]
        
        # Convert Decimals/Dates to JSON serializable objects
        formatted_rows = []
        for r in rows:
            formatted_row = {}
            for k, v in r.items():
                if hasattr(v, "isoformat"):
                    formatted_row[k] = v.isoformat()
                elif hasattr(v, "__float__"):
                    formatted_row[k] = float(v)
                else:
                    formatted_row[k] = v
            formatted_rows.append(formatted_row)

        return RunSQLOutput(
            query_id=query_id,
            sql=sql,
            tables=tables,
            rows=formatted_rows,
            row_count=len(formatted_rows),
            error=None
        )
    except Exception as e:
        return RunSQLOutput(
            query_id=query_id,
            sql=sql,
            tables=tables,
            rows=[],
            row_count=0,
            error=str(e)
        )

def run_sql_with_repair(db: Session, question: str, user_id: int, max_retries: int = settings.MAX_RETRY_ATTEMPTS) -> RunSQLOutput:
    """
    End-to-end SQL tool execution with bounded repair loop.
    """
    schema_ctx = retrieve_schema_context(db, user_id)
    sql = generate_sql(question, schema_ctx, user_id)
    output = execute_sql(db, sql, user_id)

    attempt = 0
    while output.error and attempt < max_retries:
        attempt += 1
        sql = generate_sql(question, schema_ctx, user_id, feedback=output.error)
        output = execute_sql(db, sql, user_id)

    return output
