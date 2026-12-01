# ruff: noqa
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://apache.org
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import json
from typing import Any, Literal

from google.adk import Agent, Context, Event, Workflow
from google.adk.apps import App, ResumabilityConfig
from google.adk.events import RequestInput
from google.adk.models import Gemini
from google.adk.workflow import START
from google.genai import types
from pydantic import BaseModel, Field

MODEL = "gemini-3-flash-preview"
AUTO_APPROVE_THRESHOLD = 100.0


# --- Data Contracts ---
class ExpenseReport(BaseModel):
    amount: float
    submitter: str
    category: str
    description: str
    date: str


class RiskAssessment(BaseModel):
    risk_level: Literal["low", "medium", "high"] = Field(
        description="Overall policy/fraud risk level for this expense."
    )
    summary: str = Field(
        description="Concise 1-2 sentence risk analysis for the human approver."
    )
    flags: list[str] = Field(
        default_factory=list,
        description="Specific policy or anomaly flags, if any.",
    )


# --- Helper ---
def _extract_input_text(node_input: Any, ctx: Context) -> str:
    """Extracts user message text from ADK Context or direct node_input."""
    # 1. Primary path for chat / playground messages
    user_content = getattr(ctx, "user_content", None)
    if user_content and getattr(user_content, "parts", None):
        texts = [p.text for p in user_content.parts if getattr(p, "text", None)]
        if texts:
            return "\n".join(texts).strip()

    # 2. Fallback if passed directly as node_input (dict, Content, or str)
    if isinstance(node_input, dict):
        return json.dumps(node_input)
    if hasattr(node_input, "parts") and node_input.parts:
        texts = [p.text for p in node_input.parts if getattr(p, "text", None)]
        if texts:
            return "\n".join(texts).strip()
    if node_input is not None:
        return str(node_input).strip()

    return ""


# --- Graph Nodes ---
def parse_and_route_expense(node_input: Any, ctx: Context) -> Event:
    """Deterministic Python gate: parses JSON and enforces the $100 threshold."""
    raw_text = _extract_input_text(node_input, ctx)

    # Strip optional markdown code fences if pasted from chat
    if raw_text.startswith("```"):
        lines = [line for line in raw_text.splitlines() if not line.startswith("```")]
        raw_text = "\n".join(lines).strip()

    try:
        data = json.loads(raw_text)
        expense = ExpenseReport(**data)
    except Exception as exc:
        return Event(
            route="INVALID",
            output=f"Invalid expense JSON payload: {exc}",
        )

    expense_dict = expense.model_dump()
    ctx.state["expense"] = expense_dict

    if expense.amount < AUTO_APPROVE_THRESHOLD:
        return Event(route="AUTO_APPROVE", output=expense_dict)

    prompt = (
        f"Review this expense report requiring approval (>= ${AUTO_APPROVE_THRESHOLD:.0f}):\n"
        f"- Amount: ${expense.amount:.2f}\n"
        f"- Submitter: {expense.submitter}\n"
        f"- Category: {expense.category}\n"
        f"- Description: {expense.description}\n"
        f"- Date: {expense.date}"
    )
    return Event(route="NEEDS_REVIEW", output=prompt)


def invalid_payload(node_input: str) -> Event:
    """Terminates immediately when input JSON is malformed."""
    return Event(
        message=f"❌ {node_input}\nExpected JSON with: amount, submitter, category, description, date.",
        output={"status": "error", "reason": node_input},
    )


def auto_approve(node_input: dict[str, Any]) -> Event:
    """Auto-approves expenses under $100 with zero LLM involvement."""
    msg = (
        f"✅ AUTO-APPROVED (under ${AUTO_APPROVE_THRESHOLD:.0f} threshold — 0 LLM calls)\n"
        f"• Submitter: {node_input['submitter']}\n"
        f"• Amount: ${node_input['amount']:.2f}\n"
        f"• Category: {node_input['category']}\n"
        f"• Description: {node_input['description']}\n"
        f"• Date: {node_input['date']}"
    )
    return Event(
        message=msg,
        output={"status": "approved", "method": "auto", "expense": node_input},
    )


risk_reviewer = Agent(
    name="risk_reviewer",
    model=Gemini(
        model=MODEL,
        retry_options=types.HttpRetryOptions(attempts=3),
    ),
    mode="single_turn",
    output_schema=RiskAssessment,
    instruction=(
        "You are an enterprise expense risk analyst. Evaluate the submitted expense "
        "for policy compliance, vague descriptions, duplicate/split-transaction indicators, "
        "or unusual amounts for the given category. Return a structured risk assessment."
    ),
)


def request_human_approval(node_input: Any, ctx: Context):
    """Pauses the workflow and surfaces the LLM risk analysis for human sign-off."""
    expense = ctx.state.get("expense", {})
    if isinstance(node_input, BaseModel):
        assessment = node_input.model_dump()
    elif isinstance(node_input, dict):
        assessment = node_input
    else:
        assessment = json.loads(str(node_input))

    ctx.state["risk_assessment"] = assessment
    flags_text = ", ".join(assessment.get("flags", [])) or "None"

    prompt_msg = (
        f"⏸️ HUMAN APPROVAL REQUIRED (Amount: ${expense.get('amount', 0):.2f} >= ${AUTO_APPROVE_THRESHOLD:.0f})\n"
        f"• Submitter: {expense.get('submitter')}\n"
        f"• Category: {expense.get('category')} | Date: {expense.get('date')}\n"
        f"• Description: {expense.get('description')}\n"
        f"• AI Risk Level: {assessment.get('risk_level', 'unknown').upper()}\n"
        f"• AI Risk Summary: {assessment.get('summary')}\n"
        f"• Flags: {flags_text}\n\n"
        f"Reply with 'approve' or 'reject' (you may also include a note)."
    )
    yield RequestInput(
        message=prompt_msg,
        payload={"expense": expense, "risk_assessment": assessment},
    )


def finalize_decision(node_input: Any, ctx: Context) -> Event:
    """Processes the human reviewer's reply after workflow resumption."""
    expense = ctx.state.get("expense", {})
    assessment = ctx.state.get("risk_assessment", {})

    # 1. Read the resumed input directly from node_input (not ctx.user_content!)
    decision_text = ""
    if isinstance(node_input, dict):
        decision_text = str(node_input.get("response") or node_input.get("text") or json.dumps(node_input))
    elif hasattr(node_input, "parts") and node_input.parts:
        decision_text = "\n".join(p.text for p in node_input.parts if getattr(p, "text", None))
    elif node_input is not None:
        decision_text = str(node_input)

    # 2. Fallback: grab the most recent user message from session history
    if not decision_text.strip():
        session = getattr(ctx, "session", None)
        for ev in reversed(getattr(session, "events", []) or []):
            content = getattr(ev, "content", None)
            if getattr(content, "role", None) == "user" and getattr(content, "parts", None):
                texts = [p.text for p in content.parts if getattr(p, "text", None)]
                if texts:
                    decision_text = "\n".join(texts)
                    break

    decision_text = decision_text.strip()
    lowered = decision_text.lower()

    if "approve" in lowered and "reject" not in lowered:
        status = "approved"
        icon = "✅"
    else:
        status = "rejected"
        icon = "🚫"

    msg = (
        f"{icon} Expense {status.upper()} by human reviewer.\n"
        f"• Submitter: {expense.get('submitter')}\n"
        f"• Amount: ${expense.get('amount', 0):.2f}\n"
        f"• Reviewer Note: {decision_text}"
    )
    return Event(
        message=msg,
        output={
            "status": status,
            "method": "human_review",
            "reviewer_reply": decision_text,
            "expense": expense,
            "risk_assessment": assessment,
        },
    )



# --- ADK 2.0 Graph Definition ---
root_agent = Workflow(
    # Keep in sync with create_params.root_agent_name in agents-cli-manifest.yaml
    name="ambient_expense_agent",
    edges=[
        (START, parse_and_route_expense),
        (
            parse_and_route_expense,
            {
                "AUTO_APPROVE": auto_approve,
                "NEEDS_REVIEW": risk_reviewer,
                "INVALID": invalid_payload,
            },
        ),
        (risk_reviewer, request_human_approval, finalize_decision),
    ],
)

app = App(
    root_agent=root_agent,
    name="app",
    resumability_config=ResumabilityConfig(is_resumable=True),
)
