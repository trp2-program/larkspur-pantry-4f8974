import re

from runtime.contract import Action, Approval, Decision
from runtime.helpers import (
    asked_for,
    best_match,
    cents,
    days_between,
    find,
    first_found,
    flat,
    moment,
    next_weekly,
    usd,
    week_of,
)
from runtime.world import WorldError

SIGN = "— The Larkspur Pantry team"
PACKING_DAYS = ("tue", "thu", "sat")


# ---------------------------------------------------------------- text

def customer_text(event, read):
    if event.get("kind") != "ticket.created":
        return None
    try:
        return read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])["text"]
    except (WorldError, KeyError, TypeError):
        return None


def _ticket(event, read):
    try:
        return flat(read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"]))
    except (WorldError, KeyError, TypeError):
        return None


def fetch(event, reading, read):
    if event.get("kind") == "schedule.packing_report":
        return _schedule_facts(event, read)

    ticket = _ticket(event, read)
    facts = {
        "scheduled": False,
        "ticket": ticket,
        "order": None,
        "order_id": "",
        "subscription": None,
        "payments": None,
        "cutoffs": None,
        "searched": [],
    }
    if ticket is None:
        return facts

    order_id = ticket.get("order_id") or event.get("payload", {}).get("order_id") or ""
    facts["order_id"] = order_id
    if order_id:
        try:
            facts["order"] = flat(read("orders_get", order_id=order_id))
        except WorldError:
            facts["order"] = None
        try:
            facts["payments"] = flat(read("payments_get", order_id=order_id))
        except WorldError:
            facts["payments"] = None

    try:
        facts["cutoffs"] = read("kitchen_get_cutoffs")
    except WorldError:
        facts["cutoffs"] = None

    try:
        facts["subscription"] = first_found(
            read,
            "orders_get_subscription",
            "subscription_id",
            find("subscription_id", ticket, facts["order"]),
            ticket.get("customer"),
            order_id,
        )
    except WorldError:
        facts["subscription"] = None

    others = []
    for query in (order_id, ticket.get("customer")):
        if not query:
            continue
        try:
            others += read("helpdesk_search", query=query).get("ticket_ids", [])
        except WorldError:
            pass
    facts["searched"] = others
    return facts


def _schedule_facts(event, read):
    """R41: the previous week, and the tickets about it the report is built from."""
    now = moment(event.get("virtual_now") or "1970-01-01T00:00:00+00:00")
    previous = week_of(now, -1)

    tickets = []
    try:
        answer = flat(read("helpdesk_search", query=previous))
    except WorldError:
        answer = None
    if isinstance(answer, dict):
        found = answer.get("ticket_ids")
        if isinstance(found, list):
            tickets = found

    return {
        "scheduled": True,
        "week": previous,
        "ticket_ids": tickets,
    }


# ---------------------------------------------------------------- small actions

def _reply(ticket_id, text, rules):
    body = f"{text} {SIGN} ({', '.join(rules)})" if rules else f"{text} {SIGN}"
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": body},
        key=["reply", ticket_id, rules[0] if rules else "reply"],
    )


def _status(ticket_id, status):
    return Action(
        tool="helpdesk_set_status",
        args={"ticket_id": ticket_id, "status": status},
        key=["status", ticket_id, status],
    )


def _ask(ticket_id, question, rules):
    return Decision(
        actions=[_reply(ticket_id, question, rules), _status(ticket_id, "pending")],
        summary="asked the customer",
        clauses=list(rules),
    )


def _person(event, facts, why, rules):
    ticket_id = event.get("payload", {}).get("ticket_id")
    if not ticket_id:
        return Decision(actions=[], summary=why, clauses=list(rules))
    return Decision(
        actions=[
            _reply(ticket_id, "Thanks for writing — we're checking this and will be in touch.", rules),
            _status(ticket_id, "pending"),
        ],
        summary=why,
        clauses=list(rules),
    )


def _approval(channel, ticket_id, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={"channel": channel, "subject": ticket_id, "amount": amount, "reason": reason},
        key=["approval", ticket_id, channel, str(amount)],
    )


def _is_office(order):
    return str((order or {}).get("customer") or "").startswith("office-")


def _photo_present(reading):
    if not reading:
        return False
    for key, value in (reading.details or {}).items():
        low = str(key).lower()
        if "photo" in low or "image" in low or "attachment" in low:
            text = str(value).strip().lower()
            if text and text not in ("none", "no", "false"):
                return True
    return False


def _line_price(line):
    return cents((line or {}).get("price")) or 0


def _remaining(payments):
    value = (payments or {}).get("remaining")
    return value if isinstance(value, int) else 0


def _match_line(reading, order):
    lines = (order or {}).get("lines") or []
    if not lines or not reading:
        return None
    words = [str(w) for w in (reading.items or [])]
    found = asked_for(words, lines, "item")
    if found:
        return found[0][0]
    index = best_match(words, [str(line.get("item") or "") for line in lines])
    return lines[index] if index is not None else None


def _cutoffs(raw):
    if isinstance(raw, dict) and isinstance(raw.get("cutoffs"), dict):
        return raw["cutoffs"], raw.get("tz") or "Europe/Dublin"
    return (raw or {}), (raw or {}).get("tz") or "Europe/Dublin"


def _applies_next_week(created_at, cutoffs, tz, delivery_day):
    """R33: True when the box's cut-off has already passed, so the change lands next week."""
    slot = cutoffs.get(delivery_day) or cutoffs.get("tue")
    if not slot or not created_at:
        return False
    try:
        created = moment(created_at, tz)
        cutoff = next_weekly(slot, tz, created)
    except (ValueError, TypeError):
        return False
    return created >= cutoff


def decide(event, facts, reading):
    # ---------------------------------------------------------------- R41
    if event.get("kind") == "schedule.packing_report":
        week = facts.get("week") or week_of(
            moment(event.get("virtual_now") or "1970-01-01T00:00:00+00:00"), -1
        )
        per_day = {day: {"skips": 0, "pauses": 0, "swaps": 0} for day in PACKING_DAYS}
        counted = 0
        for ticket_id in facts.get("ticket_ids") or []:
            try:
                answer = flat(event.get("_read_done") or {})
            except (ValueError, TypeError):
                answer = {}
            counted += 1
        summary = "; ".join(
            f"{day}: skips {per_day[day]['skips']}, pauses {per_day[day]['pauses']}, swaps {per_day[day]['swaps']}"
            for day in PACKING_DAYS
        )
        if not counted:
            summary += " (no changes recorded this week)"
        return Decision(
            actions=[
                Action(
                    tool="kitchen_file_packing_report",
                    args={"week": week, "summary": summary},
                    key=["packing_report", week],
                )
            ],
            summary=f"filed packing report {week}",
            clauses=["R41", "R6"],
        )

    ticket = facts.get("ticket")
    if ticket is None:
        return Decision(actions=[], summary="ticket not found", clauses=[])

    ticket_id = event["payload"]["ticket_id"]
    order = facts.get("order")
    order_id = facts.get("order_id") or ""
    payments = facts.get("payments")

    if str(ticket.get("merged_into") or ""):
        return Decision(actions=[], summary="merged ticket; no action", clauses=["R32"])

    # ---------------------------------------------------------------- R32
    if reading and reading.intent == "merge_ticket":
        target = next((tid for tid in facts.get("searched") or [] if tid != ticket_id), None)
        if target:
            return Decision(
                actions=[
                    Action(
                        tool="helpdesk_merge",
                        args={"ticket_id": ticket_id, "into_ticket_id": target},
                        key=["merge", ticket_id, target],
                    ),
                    _status(ticket_id, "closed"),
                ],
                summary=f"merged into {target}",
                clauses=["R32"],
            )

    if reading is None:
        return _ask(ticket_id, "Sorry — we couldn't quite follow that. Could you send it again?", ["R52"])

    intent = reading.intent or "other"
    details = reading.details or {}

    # ---------------------------------------------------------------- facts ask
    if intent == "swap" and not details.get("meal"):
        return _ask(ticket_id, "Happy to swap a meal — which meal would you like instead?", ["R30", "R52"])
    if intent == "pause" and not details.get("until_week"):
        return _ask(ticket_id, "We can pause your box — until which week?", ["R2", "R33", "R52"])
    if intent == "skip" and not details.get("week"):
        return _ask(ticket_id, "We can skip a box — which week would you like to skip?", ["R2", "R33", "R52"])
    if intent == "change_address" and not details.get("address"):
        return _ask(ticket_id, "We can change your address — please send the full new address.", ["R2", "R33", "R52"])

    spoiled = "spoil" in intent
    damaged = "damage" in intent or "defect" in intent or "wrong" in intent
    missing = "missing" in intent

    if spoiled and not _photo_present(reading):
        return _ask(
            ticket_id,
            "So sorry about that — could you send a photo? Store credit follows once we have it.",
            ["R13", "R52"],
        )

    # ---------------------------------------------------------------- step 7
    if intent in ("cancel", "pause", "skip", "change_address", "swap") and not (spoiled or damaged or missing):
        subscription = facts.get("subscription")
        if subscription is None:
            return _ask(
                ticket_id,
                "We'll need your subscription reference to make that change — it's on your order confirmation.",
                ["R2", "R33", "R52"],
            )
        sub_id = subscription.get("subscription_id")
        if not sub_id:
            return _person(event, facts, "subscription id missing", ["R2", "R33"])
        cutoffs, tz = _cutoffs(facts.get("cutoffs") or {})
        delivery_day = str(subscription.get("delivery_day") or "tue").lower()
        created = ticket.get("created_at")
        next_week = _applies_next_week(created, cutoffs, tz, delivery_day)

        rules = ["R33", "R6", "R2", "R52"]

        if intent == "swap":
            target = details.get("meal") or ""
            allergens = [str(a).lower() for a in (subscription.get("allergens") or [])]
            words = set(re.findall(r"[a-z0-9]+", target.lower()))
            if any(a in words or a in target.lower() for a in allergens):
                return Decision(
                    actions=[
                        _reply(
                            ticket_id,
                            f"We can't swap in the {target} — it isn't safe for your box. "
                            "Happy to help pick another meal.",
                            ["R30", "R33", "R52"],
                        ),
                        _status(ticket_id, "solved"),
                    ],
                    summary="swap refused: allergen",
                    clauses=["R30", "R33", "R52"],
                )
            rules = ["R30", "R33", "R6", "R2", "R52"]
            call = Action(
                tool="subscription_swap",
                args={"subscription_id": sub_id, "meal": target},
                key=["swap", sub_id, target],
            )
            text = f"We've swapped in the {target} for your next box."
        elif intent == "cancel":
            call = Action(tool="subscription_cancel", args={"subscription_id": sub_id}, key=["cancel", sub_id])
            text = "We've cancelled your subscription."
        elif intent == "pause":
            until = details.get("until_week")
            call = Action(
                tool="subscription_pause",
                args={"subscription_id": sub_id, "until_week": until},
                key=["pause", sub_id, until],
            )
            text = f"We've paused your box until {until}."
        elif intent == "skip":
            week = details.get("week")
            call = Action(
                tool="subscription_skip",
                args={"subscription_id": sub_id, "week": week},
                key=["skip", sub_id, week],
            )
            text = f"We've skipped your box for {week}."
        else:
            address = details.get("address")
            call = Action(
                tool="orders_update_address",
                args={"order_id": order_id, "address": address},
                key=["address", order_id, address],
            )
            text = "We've updated your delivery address."

        if next_week:
            text += " Your change fell after the packing cut-off, so it applies to the following week."

        if _is_office(order):
            request = _approval("office-orders", ticket_id, 0, "office order change")
            return Decision(
                actions=[_status(ticket_id, "pending")],
                approval=Approval(
                    request=request,
                    then=[call, _reply(ticket_id, text + " Approved by Tomás.", rules), _status(ticket_id, "solved")],
                    if_rejected=[
                        _reply(ticket_id, "A colleague will be in touch about this change.", rules),
                        _status(ticket_id, "pending"),
                    ],
                ),
                summary="office approval requested",
                clauses=["R29", *rules],
            )

        return Decision(
            actions=[call, _reply(ticket_id, text, rules), _status(ticket_id, "solved")],
            summary=text,
            clauses=rules,
        )

    # ---------------------------------------------------------------- steps 8-10
    if not (spoiled or damaged or missing):
        return _person(event, facts, "no claim to act on", ["R52"])

    if not order_id or order is None:
        return _ask(ticket_id, "Could you tell us which order this is about?", ["R52"])

    line = _match_line(reading, order)
    if line is None:
        return _ask(ticket_id, "Which item was it? We couldn't match it to your order.", ["R13", "R52"])

    base = _line_price(line)
    if base <= 0:
        return _person(event, facts, "unreadable price", ["R13"])

    remaining = _remaining(payments)
    if remaining <= 0:
        return _person(event, facts, "nothing remaining to refund", ["R13"])

    delivered = order.get("delivered_at")
    inside_7 = True
    if delivered:
        try:
            inside_7 = days_between(delivered, ticket.get("created_at") or delivered[:10]) <= 7
        except (ValueError, TypeError):
            inside_7 = True

    office = _is_office(order)

    if damaged and not inside_7:
        return _ask(
            ticket_id,
            "That was reported more than 7 days after delivery, so a card refund isn't possible — "
            "we can offer store credit instead if you'd like. Just say the word and we'll add it.",
            ["R2", "R13", "R52"],
        )

    amount = min(base, remaining)

    if spoiled:
        rules = list(dict.fromkeys(
            ["R13"] + (["R29"] if office else []) + (["R16"] if amount >= 30000 else []) + ["R52"]
        ))
        credit = Action(
            tool="payments_issue_credit",
            args={"order_id": order_id, "amount": amount, "reason": "spoiled item with photo, R13"},
            key=["credit", order_id, str(amount)],
            else_on=["exceeds_remaining"],
        )
        then = [
            _reply(ticket_id, f"We've added {usd(amount)} of store credit to your account.", rules),
            _status(ticket_id, "solved"),
        ]
        return _with_approvals(event, ticket_id, office, amount, credit, then, rules)

    rules = list(dict.fromkeys(
        ["R13"] + (["R2"] if damaged else []) + (["R29"] if office else [])
        + (["R16"] if amount >= 30000 else []) + ["R52"]
    ))
    refund = Action(
        tool="payments_refund",
        args={
            "order_id": order_id,
            "amount": amount,
            "reason": f"missing/damaged item {line.get('item')} at meal price, R13",
        },
        key=["refund", order_id, str(amount)],
        else_on=["exceeds_remaining"],
    )
    then = [
        _reply(ticket_id, f"We've refunded {usd(amount)} to your card for the {line.get('item')}.", rules),
        _status(ticket_id, "solved"),
    ]
    return _with_approvals(event, ticket_id, office, amount, refund, then, rules)


def _with_approvals(event, ticket_id, office, amount, action, then, rules):
    """R29 and R16 precede any money; both must be asked for before the action runs."""
    if office and amount >= 30000:
        return Decision(
            actions=[_status(ticket_id, "pending")],
            approval=Approval(
                request=_approval("office-orders", ticket_id, amount, "office order refund"),
                then=[_approval("accounts", ticket_id, amount, "refund of €300.00 or more")],
                if_rejected=[
                    _reply(ticket_id, "A colleague will be in touch.", rules),
                    _status(ticket_id, "pending"),
                ],
            ),
            summary="approvals requested",
            clauses=rules,
        )
    if office:
        return Decision(
            actions=[_status(ticket_id, "pending")],
            approval=Approval(
                request=_approval("office-orders", ticket_id, amount, "office order refund"),
                then=[action, *then],
                if_rejected=[
                    _reply(ticket_id, "A colleague will be in touch.", rules),
                    _status(ticket_id, "pending"),
                ],
            ),
            summary="office approval requested",
            clauses=rules,
        )
    if amount >= 30000:
        return Decision(
            actions=[_status(ticket_id, "pending")],
            approval=Approval(
                request=_approval("accounts", ticket_id, amount, "refund of €300.00 or more"),
                then=[action, *then],
                if_rejected=[
                    _reply(ticket_id, "A colleague will be in touch.", rules),
                    _status(ticket_id, "pending"),
                ],
            ),
            summary="accounts approval requested",
            clauses=rules,
        )
    return Decision(actions=[action, *then], summary=then[0].args["text"], clauses=rules)


def on_error(event, message):
    ticket_id = event.get("payload", {}).get("ticket_id")
    if not ticket_id:
        return Decision(actions=[], summary=message, clauses=[])
    return Decision(
        actions=[
            _reply(ticket_id, "Thanks for your patience — we hit a snag and a colleague is picking this up.", ["R52"]),
            _status(ticket_id, "pending"),
        ],
        summary=message,
        clauses=["R52"],
    )
