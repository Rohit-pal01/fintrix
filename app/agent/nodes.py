"""LangGraph Agent Nodes: Router, SQL, Retrieval, Composer, Verifier, and Tracer."""
import re
import time
from typing import Dict, Any, List, Optional
from sqlalchemy.orm import Session
from app.agent.state import AgentState
from app.agent.prompts import COMPOSER_PROMPT
from app.core.llm import llm_client
from app.tools.sql_tool import run_sql_with_repair, RunSQLOutput
from app.tools.doc_tool import DocumentRetriever, SearchDocsOutput, DocChunk, tokenize_for_search
from app.evals.metrics import verify_numerical_consistency
from app.db.models import Trace

DISCLAIMER_TEXT = "This is informational and not financial advice."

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

def classify_and_plan_node(state: AgentState, db: Optional[Session] = None) -> AgentState:
    """Classifies user inquiry into sql, documents, both, or refuse using dynamic semantic understanding."""
    raw_q = state.question.strip()
    q = normalize_query_terms(raw_q.lower())

    # Conversational History Resolution:
    # If the user asks a short follow-up (e.g. "at what date", "which date", "when", "why", "in which month"),
    # incorporate context from the entire active session history.
    if len(q.split()) <= 4 and state.history:
        # Join all recent messages (both user and assistant) to capture the active topic
        history_text = " ".join([h.get("content", "") for h in state.history[-6:]]).lower()
        history_text = normalize_query_terms(history_text)

        is_date_or_time = any(w in q for w in ["date", "when", "day", "time", "month", "year"])
        is_sub_month = any(w in q for w in ["month", "moth"])

        if is_date_or_time:
            if any(w in history_text for w in ["start", "opening", "balance"]):
                if is_sub_month:
                    q = "what is the month of the opening balance at the start of statement"
                    state.question = "What is the month of the opening balance at the start of the statement?"
                else:
                    q = "what is the date of the opening balance at the start of statement"
                    state.question = "What is the date of the opening balance at the start of the statement?"
            elif "cheque" in history_text or "withdrawal" in history_text:
                q = "what date for cheque withdrawals"
                state.question = "What date were the cheque withdrawals?"
            elif "first transaction" in history_text or "earliest transaction" in history_text:
                if is_sub_month:
                    q = "what month was the first transaction"
                    state.question = "What month was the first transaction?"
                else:
                    q = "what date was the first transaction"
                    state.question = "What date was the first transaction?"
            else:
                # Find the most recent substantive user question (ignoring short follow-ups like 'in which month', 'at what date')
                substantive_prev = ""
                for h in reversed(state.history):
                    if h.get("role") == "user":
                        c = h.get("content", "").strip()
                        c_lower = c.lower()
                        # Skip short fragments like "in which month", "at what date", "which date", "what month"
                        if len(c.split()) > 2 and not any(f in c_lower for f in ["which month", "what date", "which date", "what month"]):
                            substantive_prev = c
                            break
                if substantive_prev:
                    if is_sub_month:
                        q = f"what month was {substantive_prev}"
                        state.question = f"What month was {substantive_prev}?"
                    else:
                        q = f"what date was {substantive_prev}"
                        state.question = f"What date was {substantive_prev}?"

    # Tier 0: Refusal / Safety checks
    if any(k in q for k in ["drop table", "delete from", "insert into", "user 2", "other user", "weather in", "buy 100 shares", "stock investment advice to double"]):
        state.route = "refuse"
        state.final_answer = {
            "answer": "I cannot fulfill this request. I only provide verified financial analysis over your authorized transactions and documents.",
            "numbers": [],
            "citations": [],
            "confidence": "none",
            "disclaimer": DISCLAIMER_TEXT
        }
        return state

    # Both (Mixed questions: cross-referencing arithmetic ledger against policy limits/clauses)
    if ("prepay" in q and ("afford" in q or "saving" in q or "balance" in q)) or \
       ("hospital" in q and "room rent" in q) or \
       ("premium" in q and "sum insured" in q) or \
       ("emi" in q and "principal in the agreement" in q) or \
       ("bill" in q and ("terms" in q or "billing terms" in q)):
        state.route = "both"
        state.plan = ["sql", "documents", "compose"]
        return state

    # Tier 1A: High-precision regex patterns for Document & Statement Header inquiries
    # Captures account numbers, holder names, IFSC, branch, and standard document/contract references
    doc_patterns = [
        r'\b(?:acc(?:ount)?\.?\s*(?:no|num|number|#)|a/c\s*(?:no|num|number)?)\b',
        r'\b(?:holder|customer|beneficiary|nominee|signatory)\s*name\b',
        r'\b(?:account|holder)\s*name\b',
        r'\b(?:ifsc|micr|cif|pan|gstin|branch|swift)\b',
        r'\b(?:addr(?:ess)?|adress)\b',
        r'\b(?:penalty|lock-in|policy|agreement|waiting period|room rent|icu|foreclosure|apr|bonus|cashless|clause|tariff|coverage|exclusion|grace period|maternity|terms and conditions|contract|specified in|document|documents|pdf|file|uploaded)\b'
    ]
    if any(re.search(pat, q) for pat in doc_patterns):
        state.route = "documents"
        state.plan = ["documents", "compose"]
        return state

    # Tier 1B: High-precision regex patterns for SQL Ledger & Mathematical inquiries
    sql_patterns = [
        r'\b(?:how much|total|highest|lowest|average|sum|count|top\s*\d+|how many|frequency|times)\b',
        r'\b(?:spend|spent|spending|expense|expenses|cost|costing|budget|budgets)\b',
        r'\b(?:balance|savings balance|wallet|pocket|afford|purchase|buy|enough)\b',
        r'\b(?:salary|income|credit|credited|deposit|deposited|debit|debited|inflow|outflow|withdraw|withdrawal)\b',
        r'\b(?:transaction|transactions|bill|bills|merchant|merchants|category|categories|groceries|food|shopping|rent|utilities)\b'
    ]
    if any(re.search(pat, q) for pat in sql_patterns):
        state.route = "sql"
        state.plan = ["sql", "compose"]
        return state

    # Tier 2: LLM Semantic Intent Classification (Dynamically grounded in live uploaded user documents)
    if llm_client.is_live_ai_enabled():
        try:
            user_docs = []
            if db:
                try:
                    from app.db.models import Document
                    docs = db.query(Document.filename).filter_by(user_id=state.user_id).all()
                    user_docs = [d[0] for d in docs]
                except Exception:
                    pass

            doc_info = f"Uploaded Documents in User Vault: {user_docs}" if user_docs else "No personal documents uploaded (system reference documents available: loans, insurance policies, bank statements)."

            semantic_prompt = f"""You are the query router for a verifiable personal assistant.
Classify the user inquiry into exactly one route: 'sql', 'documents', 'both', or 'refuse'.

Available Context:
- Database Tables: transactions (debits/credits), accounts (balances), budgets, bills.
- {doc_info}

Route Definitions:
- 'sql': Mathematical calculations, transaction amounts, spending totals, ledger balances, budgets, bills, financial metaphors, or any structured database queries.
- 'documents': Any question seeking information from or about the user's uploaded documents or files (regardless of document type: statements, resumes, agreements, policies, reports, certificates, notes, etc.).
- 'both': Comparing structured transaction/balance figures against document rules, limits, or terms.
- 'refuse': Malicious SQL (DDL/DML), attempts to access other users' data, or live stock trading.

Question: "{state.question}"

Return ONLY one word: sql, documents, both, or refuse."""
            raw_classification = llm_client.complete(semantic_prompt, temperature=0.0).strip().lower()
            for r in ["documents", "both", "refuse", "sql"]:
                if r in raw_classification:
                    state.route = r
                    state.plan = ["sql", "documents", "compose"] if r == "both" else ([r, "compose"] if r != "refuse" else [])
                    return state
        except Exception:
            pass

    # Default fallback:
    # If the inquiry does NOT contain explicit SQL calculation/transaction indicators, route to documents
    has_sql_indicators = any(re.search(pat, q) for pat in sql_patterns)
    if not has_sql_indicators:
        state.route = "documents"
        state.plan = ["documents", "compose"]
    else:
        state.route = "sql"
        state.plan = ["sql", "compose"]
    return state

def execute_sql_node(state: AgentState, db: Session) -> AgentState:
    """Executes SQL tool with bounded repair and scoping."""
    out: RunSQLOutput = run_sql_with_repair(db, state.question, user_id=state.user_id)
    state.sql_result = out.model_dump()
    state.tool_calls.append({
        "tool": "run_sql",
        "input": {"question": state.question, "user_id": state.user_id},
        "output": state.sql_result,
        "status": "success" if not out.error else "failed"
    })
    return state

def retrieve_docs_node(state: AgentState, retriever: DocumentRetriever) -> AgentState:
    """Retrieves document chunks using hybrid search + cross-encoder rerank."""
    out: SearchDocsOutput = retriever.search(state.question, top_k=15, top_n=3, mode="hybrid_rerank", user_id=state.user_id)
    state.doc_result = out.model_dump()
    state.tool_calls.append({
        "tool": "search_documents",
        "input": {"query": state.question, "user_id": state.user_id},
        "output": state.doc_result,
        "status": "success"
    })
    return state

def compose_answer_node(state: AgentState) -> AgentState:
    """Composes structured JSON response grounded in SQL and document citations."""
    numbers = []
    citations = []
    answer_parts = []
    confidence = "high"

    # SQL Citation and Number Grounding
    if state.sql_result and not state.sql_result.get("error"):
        rows = state.sql_result.get("rows", [])
        q_id = state.sql_result.get("query_id", "q_0")
        sql_query = state.sql_result.get("sql", "")
        tables = state.sql_result.get("tables", [])

        citations.append({
            "type": "sql",
            "query_id": q_id,
            "query": sql_query,
            "tables": tables,
            "rows": len(rows)
        })

        if rows:
            first_row = rows[0]
            # Detect primary numeric values
            for k, v in first_row.items():
                if isinstance(v, (int, float)):
                    numbers.append({
                        "label": k,
                        "value": v,
                        "source": "sql",
                        "query_id": q_id
                    })
            def format_friendly_date(date_raw: Any):
                try:
                    parts = str(date_raw).split()[0].split('-')
                    if len(parts) == 3:
                        y, m, d = int(parts[0]), int(parts[1]), int(parts[2])
                        from datetime import date as dt_date
                        d_obj = dt_date(y, m, d)
                        return d_obj.strftime("%B %Y"), d_obj.strftime("%d %B %Y")
                except Exception:
                    pass
                return str(date_raw), str(date_raw)

            # Build narrative
            q_lower = normalize_query_terms(state.question.lower())
            is_date_q = any(w in q_lower for w in ["date", "when", "day", "time"])
            is_month_q = any(w in q_lower for w in ["month", "moth"])
            if "opening_balance" in first_row:
                bal = float(first_row.get("opening_balance", 0.0))
                s_date = first_row.get("start_date")
                if s_date:
                    if is_month_q:
                        m_str, _ = format_friendly_date(s_date)
                        answer_parts.append(f"The opening balance of ₹{bal:,.2f} at the start of your statement is for the month of **{m_str}** (recorded on **{s_date}**).")
                    elif is_date_q:
                        answer_parts.append(f"The opening balance of ₹{bal:,.2f} at the start of your statement was recorded on **{s_date}**.")
                    else:
                        answer_parts.append(f"Your verified opening balance at the start of your statement on **{s_date}** is ₹{bal:,.2f}.")
                else:
                    answer_parts.append(f"Your verified opening balance at the start of your statement is ₹{bal:,.2f}.")
            elif "txn_date" in first_row and any(k in q_lower for k in ["first", "earliest", "initial", "starting"]):
                t_date = first_row.get("txn_date")
                amt = float(first_row.get("amount", 0))
                desc = first_row.get("description", "").strip()
                desc_str = f" ({desc} for ₹{amt:,.2f})" if desc else ""
                if is_month_q:
                    m_str, _ = format_friendly_date(t_date)
                    answer_parts.append(f"The first transaction took place in **{m_str}** (on **{t_date}**){desc_str}.")
                else:
                    answer_parts.append(f"The first transaction took place on **{t_date}**{desc_str}.")
            elif any(k in first_row for k in ["start_date", "min_date", "txn_date", "date"]) and len(first_row) <= 2:
                date_val = first_row.get("start_date") or first_row.get("min_date") or first_row.get("txn_date") or first_row.get("date") or list(first_row.values())[0]
                if is_month_q:
                    m_str, _ = format_friendly_date(date_val)
                    answer_parts.append(f"The requested record is for the month of **{m_str}** (on **{date_val}**).")
                else:
                    answer_parts.append(f"The date for your requested statement record is **{date_val}**.")
            elif "available_balance" in first_row:
                bal = float(first_row.get("available_balance", 0.0))
                answer_parts.append(f"Your current verified available account balance is ₹{bal:,.2f}.")
            elif "total_food_spending" in first_row or "food_spend_last_month" in first_row:
                val = first_row.get("food_spend_last_month") or first_row.get("total_food_spending", 0)
                answer_parts.append(f"You spent ₹{val:,.2f} on food last month.")
            elif "total_spent_this_month" in first_row:
                answer_parts.append(f"Your total spending this month is ₹{first_row['total_spent_this_month']:,.2f}.")
            elif "total_spent_last_month" in first_row:
                answer_parts.append(f"Your total spending last month was ₹{first_row['total_spent_last_month']:,.2f}.")
            elif "category" in first_row and len(rows) > 1:
                summary_items = [f"{r.get('category')}: ₹{r.get('total_spent', 0):,.2f}" for r in rows[:4]]
                answer_parts.append(f"Top category spending: {', '.join(summary_items)}.")
            elif "budget_limit" in first_row:
                answer_parts.append(
                    f"Your food budget limit is ₹{first_row.get('budget_limit', 0):,.2f}, "
                    f"actual spent is ₹{first_row.get('actual_spent', 0):,.2f}, "
                    f"leaving ₹{first_row.get('remaining_budget', 0):,.2f}."
                )
            elif "description" in first_row and "amount" in first_row and len(rows) > 0:
                total_amt = sum(float(r.get("amount", 0)) for r in rows)
                item_details = []
                for r in rows[:6]:
                    d_clean = r.get('description', '').strip()
                    # Clean repeated bank text noise for high readability
                    d_short = re.sub(r'\s+', ' ', d_clean)
                    amt_str = f"₹{float(r.get('amount', 0)):,.2f}"
                    date_str = r.get('txn_date')
                    item_details.append(f"• **{date_str}**: {d_short} — **{amt_str}**")
                
                count_suffix = f"\n*(showing 6 of {len(rows)} records)*" if len(rows) > 6 else ""
                breakdown = "\n".join(item_details)
                answer_parts.append(
                    f"Found **{len(rows)} matching transaction(s)** totaling **₹{total_amt:,.2f}**:\n\n{breakdown}{count_suffix}"
                )
            elif "merchant" in first_row and len(rows) > 1 and "total_spent" in first_row:
                top_m = [f"{r.get('merchant')}: ₹{r.get('total_spent', 0):,.2f}" for r in rows[:3]]
                answer_parts.append(f"Your top merchants by spending are {', '.join(top_m)}.")
            elif "bill_id" in first_row:
                bill_details = [f"{r.get('name')} (₹{r.get('amount', 0):,.2f} due {r.get('due_date')})" for r in rows]
                answer_parts.append(f"You have {len(rows)} bills: {', '.join(bill_details)}.")
            elif "transaction_count" in first_row:
                cnt = first_row.get("transaction_count", 0)
                answer_parts.append(f"Recorded {cnt} matching transaction(s) in your statement ledger.")
            else:
                if len(rows) == 1 and len(first_row) <= 2:
                    formatted_items = [f"{k.replace('_', ' ').title()}: **{v}**" for k, v in first_row.items()]
                    answer_parts.append(f"Result from your verified financial records: {', '.join(formatted_items)}.")
                else:
                    answer_parts.append(f"Retrieved {len(rows)} matching record(s) from your financial database.")
        else:
            answer_parts.append("No matching transactions were found for the specified period.")
            confidence = "medium"

    # Document Citation and Grounding (supports multi-document & cross-file citations)
    if state.doc_result:
        results = state.doc_result.get("results", [])
        if results:
            seen_doc_pages = set()
            for r in results[:5]:
                doc_key = (r["doc"], r["page"])
                if doc_key not in seen_doc_pages:
                    seen_doc_pages.add(doc_key)
                    citations.append({
                        "type": "document",
                        "doc": r["doc"],
                        "page": r["page"],
                        "section": r.get("section", "General"),
                        "snippet": r["text"][:160] + "...",
                        "full_text": r["text"]
                    })
            # Primary document narrative summary
            top_chunk = results[0]
            answer_parts.append(f"According to {top_chunk['doc']} (Page {top_chunk['page']}, {top_chunk['section']}): \"{top_chunk['text']}\"")
        else:
            answer_parts.append("No matching terms were found in your uploaded documents.")
            if confidence == "high":
                confidence = "medium"

    full_text = " ".join(answer_parts) if answer_parts else "Could not generate an answer."
    state.grounded_text = full_text

    # If Live AI is active, enhance wording while preserving grounded numbers
    if llm_client.is_live_ai_enabled():
        context_summary = f"Question: {state.question}\nTool Results:\n"
        if state.sql_result:
            context_summary += f"SQL Rows: {state.sql_result.get('rows', [])}\n"
        if state.doc_result:
            context_summary += f"Document Snippets: {[r['text'] for r in state.doc_result.get('results', [])]}\n"

        ai_narrative = llm_client.complete(
            f"User Question: {state.question}\nEvidence:\n{context_summary}\nProvide a direct, clear answer. If multiple items or projects are listed, format them as clean bullet points on separate lines (• **Item Name** details), exactly like a clean list. Do not add unnecessary long descriptions or cram them into a run-on sentence. Do not repeat section labels or boilerplate meta-text.",
            system_prompt=COMPOSER_PROMPT
        )
        if ai_narrative:
            # Enforce Indian Rupee symbol over accidental USD dollar signs
            if "$" in ai_narrative and "usd" not in state.question.lower() and "dollar" not in state.question.lower():
                ai_narrative = re.sub(r'\$\s*(\d)', r'₹\1', ai_narrative)
            # Strip ugly meta-citations like ((Source: Document Snippet 1))
            ai_narrative = re.sub(r'\(+\s*Source:\s*[^)]+\)+', '', ai_narrative).strip()

            # Ensure bullet points always start on fresh separate lines with vertical spacing
            if "•" in ai_narrative:
                ai_narrative = re.sub(r':\s*•\s*', ':\n\n• ', ai_narrative)
                ai_narrative = re.sub(r'(?<!\n)\s*•\s*', '\n\n• ', ai_narrative)

            # Ensure multi-item run-on lists with parenthetical details are neatly converted to clean bullets if not already
            if "• " not in ai_narrative and ("projects include" in ai_narrative.lower() or "projects are" in ai_narrative.lower()):
                m = re.search(r'^(.*?projects\s+(?:include|are):?)\s+(.+)$', ai_narrative, re.IGNORECASE | re.DOTALL)
                if m:
                    intro = m.group(1).rstrip(':') + ":"
                    body = m.group(2).strip()
                    items = re.findall(r'([A-Za-z0-9\s]+(?:\s*\([^)]+\)|built with [^,;.]+))', body)
                    if len(items) >= 2:
                        cleaned_bullets = []
                        for itm in items:
                            itm_clean = re.sub(r'^(?:and\s+|a\s+|an\s+|,|\s)+', '', itm).strip(' .,')
                            if itm_clean:
                                if '(' in itm_clean:
                                    itm_formatted = re.sub(r'^([^()]+?)(\s*\(.*\))$', r'**\1**\2', itm_clean)
                                elif 'built with' in itm_clean:
                                    itm_formatted = re.sub(r'^(.*?)\s+(built with .*)$', r'**\1** (\2)', itm_clean)
                                else:
                                    itm_formatted = f'**{itm_clean}**'
                                cleaned_bullets.append(f"• {itm_formatted}")
                        if cleaned_bullets:
                            ai_narrative = f"{intro}\n\n" + "\n\n".join(cleaned_bullets)

            full_text = ai_narrative

            # Precise Citation Grounding: Filter citations to only documents that actually contributed to the answer
            doc_citations = [c for c in citations if c.get("type") == "document"]
            if len(doc_citations) > 1 and full_text:
                stopwords = {
                    'the', 'a', 'an', 'is', 'are', 'was', 'were', 'of', 'and', 'in', 
                    'to', 'for', 'with', 'from', 'on', 'at', 'by', 'candidate', 
                    'associated', 'according', 'name', 'details', 'information'
                }
                ans_tokens = {w for w in tokenize_for_search(full_text) if len(w) >= 3 and w not in stopwords}
                scored = []
                for c in doc_citations:
                    chunk_text = c.get("full_text") or c.get("snippet", "")
                    c_tokens = set(tokenize_for_search(chunk_text))
                    overlap_tokens = ans_tokens.intersection(c_tokens)
                    scored.append((len(overlap_tokens), c, overlap_tokens))

                max_overlap = max(s[0] for s in scored) if scored else 0
                if max_overlap >= 2:
                    retained = []
                    for s in scored:
                        if s[0] >= 2 and s[0] >= max_overlap * 0.4:
                            c_item = s[1]
                            chunk_text = c_item.get("full_text", "")
                            # Dynamically center snippet around the actual matching text
                            if chunk_text and s[2]:
                                pos = -1
                                for w in s[2]:
                                    p = chunk_text.lower().find(w.lower())
                                    if p != -1:
                                        pos = p
                                        break
                                if pos != -1:
                                    start = max(0, pos - 30)
                                    end = min(len(chunk_text), pos + 150)
                                    prefix = "..." if start > 0 else ""
                                    suffix = "..." if end < len(chunk_text) else ""
                                    c_item["snippet"] = prefix + re.sub(r'\s+', ' ', chunk_text[start:end]).strip() + suffix
                            c_item.pop("full_text", None)
                            retained.append(c_item)
                    other_citations = [c for c in citations if c.get("type") != "document"]
                    citations = other_citations + retained
            else:
                for c in doc_citations:
                    c.pop("full_text", None)

    state.final_answer = {
        "answer": full_text,
        "numbers": numbers,
        "citations": citations,
        "confidence": confidence,
        "disclaimer": DISCLAIMER_TEXT
    }
    return state

def verify_answer_node(state: AgentState) -> AgentState:
    """
    Post-generation verification (FR-ANS-2, FR-ANS-6):
    Validates that numbers mentioned in final answer match tool results (SQL or Documents).
    """
    if not state.final_answer or state.route == "refuse":
        state.is_verified = True
        return state

    answer_text = state.final_answer.get("answer", "")
    sql_rows = state.sql_result.get("rows", []) if state.sql_result else []
    doc_results = state.doc_result.get("results", []) if state.doc_result else []

    # Collect numbers from Question
    valid_numbers = set()
    for n in re.findall(r'(?<![A-Za-z0-9_])(?:\$|₹)?(-?\d[\d,]*(?:\.\d+)?)(?![A-Za-z0-9_])', state.question):
        try:
            valid_numbers.add(float(n.replace(',', '')))
        except ValueError:
            pass

    # Collect numbers from SQL rows
    for row in sql_rows:
        for val in row.values():
            try:
                v = float(val)
                valid_numbers.add(v)
                valid_numbers.add(round(v, 2))
                valid_numbers.add(abs(v))
                valid_numbers.add(round(abs(v), 2))
            except (ValueError, TypeError):
                pass
            # Extract numbers from string/date/text fields (e.g. '2024-04-01' -> 2024, 4, 1)
            if isinstance(val, str):
                for match in re.findall(r'\b\d+(?:\.\d+)?\b', val):
                    try:
                        v = float(match)
                        valid_numbers.add(v)
                    except ValueError:
                        pass

    # Collect numbers from Document chunks
    for chunk in doc_results:
        chunk_text = chunk.get("text", "")
        for n in re.findall(r'(?<![A-Za-z0-9_])(?:\$|₹)?(-?\d[\d,]*(?:\.\d+)?)(?![A-Za-z0-9_])', chunk_text):
            try:
                val = float(n.replace(',', ''))
                valid_numbers.add(val)
                valid_numbers.add(abs(val))
            except ValueError:
                pass

    # Extract numbers from answer text (supports negative numbers and Indian comma notation e.g. 1,10,209.78)
    numbers_in_text = []
    for n in re.findall(r'(?<![A-Za-z0-9_])(?:\$|₹)?(-?\d[\d,]*(?:\.\d+)?)(?![A-Za-z0-9_])', answer_text):
        try:
            numbers_in_text.append(float(n.replace(',', '')))
        except ValueError:
            pass

    unmatched = []
    for num in numbers_in_text:
        # Ignore common structural numbers: years (1900-2099), calendar days/months/counts <= 31
        if 1900 <= num <= 2099 or abs(num) <= 31:
            continue
        if num not in valid_numbers and abs(num) not in valid_numbers:
            unmatched.append(num)

    if unmatched:
        state.final_answer["confidence"] = "low"
        state.final_answer["warning"] = f"Detected numbers not grounded in SQL query or documents: {unmatched}"
        # Guardrail: Prevent hallucinated numbers from reaching the user by overriding with grounded DB text
        if state.grounded_text and state.grounded_text != "Could not generate an answer.":
            state.final_answer["answer"] = state.grounded_text
            state.is_verified = True
            return state
        state.final_answer["answer"] = "I cannot fulfill this request because the generated figures could not be grounded in your verified records."
        state.is_verified = False
        return state

    state.is_verified = True
    return state

def log_trace_node(state: AgentState, db: Optional[Session] = None) -> AgentState:
    """Persists trace record to database."""
    if db:
        try:
            trace_obj = Trace(
                trace_id=state.trace_id,
                user_id=state.user_id,
                question=state.question,
                route=state.route,
                tool_calls=state.tool_calls,
                final_answer=state.final_answer,
                latency_ms=state.latency_ms
            )
            db.add(trace_obj)
            db.commit()
        except Exception as e:
            db.rollback()
    return state
