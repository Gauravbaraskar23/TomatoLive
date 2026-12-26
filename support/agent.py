"""AI support: "where is my order?" / "why is it late?"

GROUNDING RULES
  * Every fact comes from a tool call against real data (support/tools.py). The model has no
    other source and is told to say "I don't know" when a tool returns nothing.
  * With ANTHROPIC_API_KEY set, Claude runs a tool-use loop. Without a key (or if the API
    fails) a deterministic rule engine calls the SAME tools and writes the answer from a
    template. Either way the response lists every tool call that was made.
  * Hallucination guard: if the LLM claims "delivered"/"cancelled" but the data says otherwise,
    its text is discarded and the deterministic answer is used instead.
"""
import json
import logging
import re
import uuid
from datetime import datetime

from django.conf import settings

from accounts.models import Role
from common.errors import NotFound
from orders.models import Order

from . import tools

log = logging.getLogger(__name__)
UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
DELAY_RE = re.compile(r"\b(late|delay|delayed|slow|long|why|stuck|still|not (yet )?(here|arrived)|taking)\b", re.I)
WHERE_RE = re.compile(r"\b(where|status|track|tracking|eta|when|arrive|arrival|location|how far|update)\b", re.I)

SYSTEM_PROMPT = (
    "You are Tomato's order-support assistant. Answer the customer's question about their order "
    "using ONLY data returned by the tools. Call get_order_status first; call get_live_tracking for "
    "where/ETA questions and analyze_delay for lateness questions. Never guess or invent a status, "
    "time, rider detail or reason. If a tool returns an error or the data does not contain the answer, "
    "say you cannot see that information. Be brief (2-3 sentences), friendly, and give times in minutes."
)


def get_client():  # separate function so tests can substitute a fake
    import anthropic

    return anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY)


# --------------------------------------------------------------------------- order resolution
def resolve_order_id(principal, question, order_id):
    if order_id:
        return str(order_id)
    m = UUID_RE.search(question or "")
    if m:
        return m.group(0)
    if principal.role == Role.CUSTOMER:
        qs = Order.objects.filter(customer_id=principal.id).order_by("-created_at")
        active = qs.exclude(status__in=["DELIVERED", "CANCELLED"]).first()
        latest = active or qs.first()
        return str(latest.id) if latest else None
    return None


def classify_intent(question):
    q = question or ""
    if DELAY_RE.search(q) and not re.search(r"\bwhere\b", q, re.I):
        return "delay"
    if WHERE_RE.search(q) or DELAY_RE.search(q):
        return "where"
    return "other"


# --------------------------------------------------------------------------- deterministic answers
def _mins(seconds):
    return max(1, round(seconds / 60))


def _clock(iso):
    return datetime.fromisoformat(iso).strftime("%H:%M UTC")


def compose_where(st, tr):
    s = st["status"]
    short = st["order_id"][:8]
    if s == "CANCELLED":
        who = f" by the {st['cancelled_by']}" if st.get("cancelled_by") else ""
        why = f" Reason: {st['cancel_reason']}." if st.get("cancel_reason") else ""
        return f"Order {short} was cancelled{who}.{why}"
    if s == "DELIVERED":
        return f"Order {short} was delivered at {_clock(st['delivered_at'])}." if st.get("delivered_at") else f"Order {short} was delivered."
    eta = f" Estimated arrival in about {_mins(tr['eta_seconds'])} min ({_clock(tr['eta_at'])})." if tr.get("eta_seconds") is not None else ""
    if s == "PLACED":
        pay = "Payment is confirmed; we are waiting for the restaurant to accept it." if st["payment_status"] == "PAID" \
            else "We have not received payment confirmation yet, so the restaurant has not been notified."
        return f"Order {short} is placed. {pay}"
    if s == "ACCEPTED":
        return f"The restaurant accepted order {short} and is preparing it.{eta}"
    lost = ""
    loc = tr.get("rider_location")
    if loc and not loc.get("online"):
        lost = " We lost the rider's GPS signal for a moment; tracking will resume when it returns."
    if s == "READY":
        if st["rider_assigned"]:
            return f"Order {short} is ready and a rider is on the way to pick it up.{eta}{lost}"
        return f"Order {short} is ready and we are finding a rider nearby."
    if s == "PICKED_UP":
        return f"Your rider has picked up order {short} and is on the way to you.{eta}{lost}"
    return f"Order {short} is {s}."


def compose_delay(st, tr, dl):
    short = st["order_id"][:8]
    if st["status"] == "CANCELLED":
        return f"Order {short} was cancelled, so it will not be delivered."
    if not dl["is_late"]:
        tail = ""
        if tr.get("eta_seconds") and st["status"] not in ("DELIVERED",):
            tail = f" Current estimate: about {_mins(tr['eta_seconds'])} min."
        done = "was delivered on time" if st["status"] == "DELIVERED" else f"is not late (promised by {_clock(dl['promised_at'])})"
        return f"Order {short} {done}.{tail}"
    late_min = _mins(dl["late_by_seconds"])
    verb = "arrived" if st["status"] == "DELIVERED" else "is running"
    extra = ""
    if dl["reason"] == "NO_RIDER_AVAILABLE" and dl["evidence"]["offers_expired_or_declined"]:
        extra = f" {dl['evidence']['offers_expired_or_declined']} rider(s) did not take it before we found one."
    eta = f" Current estimate: about {_mins(tr['eta_seconds'])} min." if tr.get("eta_seconds") and st["status"] != "DELIVERED" else ""
    return (f"Order {short} {verb} about {late_min} min later than promised. "
            f"Main reason: {dl['reason_text']}.{extra}{eta}")


def rule_based(principal, question, order_id):
    calls = []

    def call(name):
        out = tools.run_tool(principal, name, {"order_id": order_id})
        calls.append({"tool": name, "input": {"order_id": order_id}, "ok": "error" not in out})
        return out

    intent = classify_intent(question)
    st = call("get_order_status")
    if "error" in st:
        raise NotFound("Order not found", code="ORDER_NOT_FOUND")
    tr = call("get_live_tracking")
    dl = call("analyze_delay") if intent == "delay" else None
    answer = compose_delay(st, tr, dl) if dl else compose_where(st, tr)
    return answer, calls, {"status": st["status"], "eta_seconds": tr.get("eta_seconds"),
                           "delay": ({k: dl[k] for k in ("is_late", "late_by_seconds", "reason")} if dl else None)}, intent


# --------------------------------------------------------------------------- LLM path
def llm_answer(principal, question, order_id):
    client = get_client()
    messages = [{"role": "user", "content": f"Order id: {order_id}\nCustomer question: {question}"}]
    calls, facts = [], {}
    for _ in range(5):
        resp = client.messages.create(model=settings.ANTHROPIC_MODEL, max_tokens=500, system=SYSTEM_PROMPT,
                                      tools=tools.TOOL_SPECS, messages=messages)
        if resp.stop_reason != "tool_use":
            text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text").strip()
            return text, calls, facts
        messages.append({"role": "assistant", "content": resp.content})
        results = []
        for block in resp.content:
            if getattr(block, "type", "") == "tool_use":
                out = tools.run_tool(principal, block.name, block.input)
                calls.append({"tool": block.name, "input": dict(block.input), "ok": "error" not in out})
                if block.name == "get_order_status" and "status" in out:
                    facts["status"] = out["status"]
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(out)})
        messages.append({"role": "user", "content": results})
    raise RuntimeError("tool loop did not finish")


def _contradicts(text, status):
    """True if the LLM text claims a terminal state the data does not show."""
    t = text.lower()
    negated = re.search(r"not (yet )?(been )?delivered|will be delivered|not cancel", t)
    says_delivered = re.search(r"\b(was|has been|is) delivered\b", t) and not negated
    says_cancelled = re.search(r"\b(was|has been|is) cancel+ed\b", t) and not negated
    return bool((says_delivered and status != "DELIVERED") or (says_cancelled and status != "CANCELLED"))


def ask(principal, question, order_id=None):
    oid = resolve_order_id(principal, question, order_id)
    if not oid:
        return {"answer": "I could not find an order to look up. Please share your order id.",
                "order_id": None, "intent": classify_intent(question), "mode": "none", "tool_calls": [], "facts": {}}
    try:
        uuid.UUID(oid)
    except ValueError:
        raise NotFound("Order not found", code="ORDER_NOT_FOUND")

    intent = classify_intent(question)
    if intent == "other":
        return {"answer": "I can help with where your order is and why it may be late. Ask me about either.",
                "order_id": oid, "intent": intent, "mode": "none", "tool_calls": [], "facts": {}}

    # Always compute the grounded rule-based result first: it is the source of truth for the
    # status facts and the fallback if the LLM is unavailable or contradicts the data.
    answer, calls, facts, intent = rule_based(principal, question, oid)
    mode = "rules"
    if settings.ANTHROPIC_API_KEY:
        try:
            text, llm_calls, _ = llm_answer(principal, question, oid)
            if text and not _contradicts(text, facts["status"]):
                answer, calls, mode = text, llm_calls, "llm"
            else:
                log.warning("LLM answer rejected by grounding guard")
        except Exception:
            log.exception("LLM support failed; using rule-based answer")
    return {"answer": answer, "order_id": oid, "intent": intent, "mode": mode, "tool_calls": calls, "facts": facts}
