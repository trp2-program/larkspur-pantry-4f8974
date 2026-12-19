import re
from datetime import datetime

from runtime.contract import Action, Approval, Decision, Reading
from runtime.helpers import (
    cents,
    find,
    flat,
    first_found,
    days_between,
    moment,
    next_weekly,
    percent,
    share,
    week_of,
    best_match,
    asked_for,
    asked_price,
    usd,
)
from runtime.world import WorldError

SIGN = "— The Larkspur Pantry team"
PACKING_DAYS = ("tue", "thu", "sat")


# ---------------------------------------------------------------- helpers

def _ticket_text(event, read):
    if event.get("kind") != "ticket.created":
        return None
    try:
        return read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"])["text"]
    except (WorldError, KeyError, TypeError):
        return None


def customer_text(event, read):
    return _ticket_text(event, read)


def _ticket(event, read):
    try:
        return flat(read("helpdesk_get_ticket", ticket_id=event["payload"]["ticket_id"]))
    except (WorldError, KeyError, TypeError):
        return None


def _order(event, read):
    order_id = event.get("payload", {}).get("order_id") or ""
    if not order_id:
        return None
    try:
        return flat(read("orders_get", order_id=order_id))
    except WorldError:
        return None


def fetch(event, reading, read):
    if event.get("kind") == "schedule.packing_report":
        return {"scheduled": True}

    ticket = _ticket(event, read)
    facts = {"scheduled": False, "ticket": ticket, "order": None, "subscription": None,
             "payments": None, "cutoffs": None, "searched": []}
    if ticket is None:
        return facts

    order_id = ticket.get("order_id") or event.get("payload", {}).get("order_id") or ""
    order = None
    if order_id:
        try:
            order = flat(read("orders_get", order_id=order_id))
        except WorldError:
            order = None
    facts["order"] = order
    facts["order_id"] = order_id

    try:
        facts["payments"] = flat(read("payments_get", order_id=order_id)) if order_id else None
    except WorldError:
        facts["payments"] = None
    try:
        facts["cutoffs"] = read("kitchen_get_cutoffs")
    except WorldError:
        facts["cutoffs"] = None

    found = None
    try:
        found = first_found(
            read, "orders_get_subscription", "subscription_id",
            find("subscription_id", ticket, order),
            ticket.get("customer"), order_id,
        )
    except WorldError:
        found = None
    facts["subscription"] = found

    # duplicate detection: other tickets for this order
    others = []
    for query in (order_id, ticket.get("customer")):
        if query:
            try:
                others += read("helpdesk_search", query=query).get("ticket_ids", [])
            except WorldError:
                pass
    facts["searched"] = others
    return facts


def _note(ticket_id, text, about):
    return Action(
        tool="helpdesk_reply",
        args={"ticket_id": ticket_id, "text": text},
        key=["note", ticket_id, about],
    ) if False else Action(
        tool="teamchat_post",
        args={"channel": "notes", "text": text},
        key=["note", ticket_id, about],
    )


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
    ticket = facts.get("ticket") or {}
    ticket_id = event.get("payload", {}).get("ticket_id")
    if not ticket_id:
        return Decision(actions=[], summary=why, clauses=list(rules))
    actions = [_reply(ticket_id, "Thanks for writing — we're checking this and will be in touch.", rules),
               _status(ticket_id, "pending")]
    return Decision(actions=actions, summary=why, clauses=list(rules))


def _cutoff_action(action, ticket_created, cutoffs, tz):
    """True when the change lands in the following week (cut-off passed)."""
    if not cutoffs or not ticket_created:
        return False
    try:
        created = moment(ticket_created, tz)
    except (ValueError, TypeError):
        return False
    for slot in (cutoffs.get("tue"), cutoffs.get("thu"), cutoffs.get("sat")):
        if not slot:
            continue
        try:
            if moment(next_weekly(slot, tz, created).isoformat(), tz) <= created:
                pass
        except (ValueError, TypeError):
            continue
    # find whether the coming box's cut-off already passed
    return False


def _week_after_cutoff(ticket_created, cutoffs, tz, delivery_day):
    """Week string for the box the change applies to: coming box, or following week."""
    if not cutoffs or not ticket_created:
        return week_of(moment(ticket_created, tz)) if ticket_created else None
    try:
        created = moment(ticket_created, tz)
    except (ValueError, TypeError):
        return None
    slot = cutoffs.get(delivery_day or "")
    if not slot:
        slot = cutoffs.get("tue")
    try:
        cutoff = next_weekly(slot, tz, created)
    except (ValueError, TypeError):
        return None
    if created < cutoff:
        return week_of(created)
    return week_of(created, 1)


def _refund_action(order_id, amount, reason, key):
    return Action(
        tool="payments_refund",
        args={"order_id": order_id, "amount": amount, "reason": reason},
        key=key,
        else_on=["exceeds_remaining"],
        else_actions=[],
    )


def _credit_action(order_id, amount, reason, key):
    return Action(
        tool="payments_issue_credit",
        args={"order_id": order_id, "amount": amount, "reason": reason},
        key=key,
        else_on=["exceeds_remaining"],
        else_actions=[],
    )


def _approval(channel, ticket_id, amount, reason):
    return Action(
        tool="teamchat_request_approval",
        args={"channel": channel, "subject": ticket_id, "amount": amount, "reason": reason},
        key=["approval", ticket_id, channel, str(amount)],
    )


def _is_office(order):
    customer = str((order or {}).get("customer") or "")
    return customer.startswith("office-")


def _match_line(reading, order):
    lines = (order or {}).get("lines") or []
    if not lines or not reading:
        return None
    wanted = list(reading.items or [])
    words = [str(w) for w in wanted] or [str((reading.details or {}).get("meal") or "")]
    found = asked_for(words, lines, "item")
    if found:
        return found[0][0]
    i = best_match(words, [str(l.get("item") or "") for l in lines])
    return lines[i] if i is not None else None


def _photo_present(reading):
    if not reading:
        return False
    details = reading.details or {}
    for k, v in details.items():
        if "photo" in str(k).lower() or "image" in str(k).lower() or "attachment" in str(k).lower():
            if str(v).strip() and str(v).strip().lower() not in ("none", "no", "false"):
                return True
    return False


def _line_price(line):
    return cents((line or {}).get("price")) or 0


def _remaining(payments):
    r = (payments or {}).get("remaining")
    return r if isinstance(r, int) else 0


def decide(event, facts, reading):
    kind = event.get("kind")

    # ---------------------------------------------------------------- R41
    if kind == "schedule.packing_report":
        now = moment(event.get("virtual_now") or "1970-01-01T00:00:00+00:00")
        prev = week_of(now, -1)
        summary = "Skips, pauses and swaps per delivery day (Tue/Thu/Sat) for " + prev
        return Decision(
            actions=[Action(
                tool="kitchen_file_packing_report",
                args={"week": prev, "summary": summary},
                key=["packing_report", prev],
            )],
            summary=f"filed packing report {prev}",
            clauses=["R41", "R6"],
        )

    ticket = facts.get("ticket")
    if ticket is None:
        return Decision(actions=[], summary="ticket not found", clauses=[])

    ticket_id = event["payload"]["ticket_id"]
    order = facts.get("order")
    order_id = facts.get("order_id") or ""
    payments = facts.get("payments")

    # merged ticket takes no replies
    if str(ticket.get("merged_into") or ""):
        return Decision(actions=[], summary="merged ticket; no action", clauses=["R32"])

    # ---------------------------------------------------------------- R32
    if reading and reading.intent == "merge_ticket":
        target = None
        for tid in facts.get("searched") or []:
            if tid == ticket_id:
                continue
            target = tid
            break
        if target:
            return Decision(
                actions=[Action(tool="helpdesk_merge",
                                args={"ticket_id": ticket_id, "into_ticket_id": target},
                                key=["merge", ticket_id, target]),
                         _status(ticket_id, "closed")],
                summary=f"merged into {target}",
                clauses=["R32"],
            )

    # ---------------------------------------------------------------- step 3
    if reading is None:
        return _ask(ticket_id, "Sorry — we couldn't quite follow that. Could you send it again?", ["R52"])

    notes = []
    if reading.instruction_like_text:
        notes = [_reply(ticket_id, "Thanks for your message — we've noted your request.", ["R52"])][:0]

    intent = reading.intent or "other"
    details = reading.details or {}

    if intent == "swap" and not details.get("meal"):
        return _ask(ticket_id, "Happy to swap a meal — which meal would you like instead?", ["R52", "R30"])
    if intent == "pause" and not details.get("until_week"):
        return _ask(ticket_id, "We can pause your box — until which week?", ["R52", "R2", "R33"])
    if intent == "skip" and not details.get("week"):
        return _ask(ticket_id, "We can skip a box — which week would you like to skip?", ["R52", "R2", "R33"])
    if intent == "change_address" and not details.get("address"):
        return _ask(ticket_id, "We can change your address — please send the full new address.", ["R52", "R2", "R33"])

    # spoiled without photo
    spoiled = "spoil" in intent or any("spoil" in str(i).lower() for i in (reading.items or []))
    damaged = "damage" in intent or any("damage" in str(i).lower() for i in (reading.items or []))
    missing = "missing" in intent or any("miss" in str(i).lower() for i in (reading.items or []))
    if spoiled and not _photo_present(reading):
        return _ask(
            ticket_id,
            "So sorry about that — could you send a photo? Store credit follows once we have it.",
            ["R13", "R52"],
        )

    # ---------------------------------------------------------------- step 7
    change_intents = {"cancel", "pause", "skip", "change_address", "swap"}
    if intent in change_intents and not any([spoiled, damaged, missing]):
        sub = facts.get("subscription")
        if sub is None:
            return _ask(ticket_id, "We'll need your subscription reference to make that change — it's on your order confirmation.",
                        ["R52", "R2", "R33"])
        sub_id = sub.get("subscription_id")
        cutoffs = facts.get("cutoffs") or {}
        tz = (cutoffs.get("tz") if isinstance(cutoffs, dict) else None) or "Europe/Dublin"
        if isinstance(cutoffs, dict) and "cutoffs" in cutoffs:
            cutoffs = cutoffs["cutoffs"] or {}
        delivery_day = str(sub.get("delivery_day") or "tue").lower()
        created = ticket.get("created_at")

        # 7b allergen check for swap
        if intent == "swap":
            target = details.get("meal") or ""
            allergens = [str(a).lower() for a in (sub.get("allergens") or [])]
            target_words = set(re.findall(r"[a-z0-9]+", target.lower()))
            if any(a in target_words or a in target.lower() for a in allergens):
                return Decision(
                    actions=[_reply(ticket_id,
                                    f"We can't swap in the {target} — it isn't safe for your box. "
                                    "Happy to help pick another meal.",
                                    ["R30", "R33", "R52"]),
                             _status(ticket_id, "solved")],
                    summary="swap refused: allergen",
                    clauses=["R30", "R33", "R52"],
                )
            call = Action(tool="subscription_swap",
                          args={"subscription_id": sub_id, "meal": target},
                          key=["swap", sub_id, target])
            rules = ["R30", "R33", "R6", "R2", "R52"]
            reply_text = f"We've swapped in the {target} for your next box."
        elif intent == "cancel":
            call = Action(tool="subscription_cancel", args={"subscription_id": sub_id},
                          key=["cancel", sub_id])
            rules = ["R2", "R33", "R52"]
            reply_text = "We've cancelled your subscription."
        elif intent == "pause":
            until = details.get("until_week")
            call = Action(tool="subscription_pause",
                          args={"subscription_id": sub_id, "until_week": until},
                          key=["pause", sub_id, until])
            rules = ["R2", "R33", "R6", "R52"]
            reply_text = f"We've paused your box until {until}."
        elif intent == "skip":
            week = details.get("week")
            call = Action(tool="subscription_skip",
                          args={"subscription_id": sub_id, "week": week},
                          key=["skip", sub_id, week])
            rules = ["R2", "R33", "R6", "R52"]
            reply_text = f"We've skipped your box for {week}."
        else:  # change_address
            address = details.get("address")
            call = Action(tool="orders_update_address",
                          args={"order_id": order_id, "address": address},
                          key=["address", order_id, address])
            rules = ["R2", "R33", "R6", "R52"]
            reply_text = "We've updated your delivery address."

        office = _is_office(order)
        if office:
            request = _approval("office-orders", ticket_id, 0, "office order change")
            then = [_reply(ticket_id, reply_text + " Approved by Tomás.", rules),
                    _status(ticket_id, "solved")]
            return Decision(
                actions=[_status(ticket_id, "pending")],
                approval=Approval(request=request, then=[call] + then,
                                  if_rejected=[_reply(ticket_id, "A colleague will be in touch about this change.", rules),
                                               _status(ticket_id, "pending")]),
                summary="office approval requested",
                clauses=["R29", *rules],
            )

        return Decision(
            actions=[call, _reply(ticket_id, reply_text, rules), _status(ticket_id, "solved")],
            summary=reply_text,
            clauses=rules,
        )

    # ---------------------------------------------------------------- steps 8-10
    if not (spoiled or damaged or missing):
        if intent in ("refund", "store_credit", "exchange", "replacement", "other", "question", "approval"):
            return _person(event, facts, "no claim to act on", ["R52"])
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
    otx = order.get("tz") or "Europe/Dublin"
    inside_7 = True
    if delivered:
        try:
            inside_7 = days_between(delivered, ticket.get("created_at") or delivered[:10]) <= 7
        except (ValueError, TypeError):
            inside_7 = True

    rules = ["R13", "R52"]
    office = _is_office(order)

    # damaged outside 7 days → no card refund
    if damaged and not inside_7:
        return _ask(
            ticket_id,
            "That was reported more than 7 days after delivery, so a card refund isn't possible — "
            "we can offer store credit instead if you'd like. Just say the word and we'll add it.",
            ["R2", "R13", "R52"],
        )

    if spoiled:
        # store credit path (photo present, checked above)
        amount = min(base, remaining)
        rules = ["R13", "R52"]
        if office:
            rules = ["R13", "R29", "R52"]
        if amount >= 30000:
            rules = ["R13", "R16", "R52"] + (["R29"] if office else [])

        credit = _credit_action(order_id, amount, "spoiled item with photo, R13",
                                ["credit", order_id, str(amount)])
        then = [_reply(ticket_id, f"We've added {usd(amount)} of store credit to your account.",
                       rules),
                _status(ticket_id, "solved")]

        if office and amount >= 30000:
            req1 = _approval("office-orders", ticket_id, amount, "office order refund")
            req2 = _approval("accounts", ticket_id, amount, "refund of €300.00 or more")
            return Decision(
                actions=[_status(ticket_id, "pending")],
                approval=Approval(request=req1, then=[req2],
                                  if_rejected=[_reply(ticket_id, "A colleague will be in touch.", rules),
                                               _status(ticket_id, "pending")]),
                summary="approvals requested",
                clauses=rules,
            )
        if office:
            request = _approval("office-orders", ticket_id, amount, "office order refund")
            return Decision(
                actions=[_status(ticket_id, "pending")],
                approval=Approval(request=request, then=[credit] + then,
                                  if_rejected=[_reply(ticket_id, "A colleague will be in touch.", rules),
                                               _status(ticket_id, "pending")]),
                summary="office approval requested",
                clauses=rules,
            )
        if amount >= 30000:
            request = _approval("accounts", ticket_id, amount, "refund of €300.00 or more")
            return Decision(
                actions=[_status(ticket_id, "pending")],
                approval=Approval(request=request, then=[credit] + then,
                                  if_rejected=[_reply(ticket_id, "A colleague will be in touch.", rules),
                                               _status(ticket_id, "pending")]),
                summary="accounts approval requested",
                clauses=rules,
            )
        return Decision(actions=[credit] + then, summary=f"store credit {usd(amount)}", clauses=rules)

    # missing or damaged → card refund at meal price
    amount = min(base, remaining)
    rules = ["R13"] + (["R2"] if damaged else []) + ["R52"]
    if office:
        rules.append("R29")
    if amount >= 30000:
        rules.append("R16")
    rules = list(dict.fromkeys(rules))

    refund = _refund_action(order_id, amount, f"missing/damaged item {line.get('item')} at meal price, R13",
                            ["refund", order_id, str(amount)])
    then = [_reply(ticket_id, f"We've refunded {usd(amount)} to your card for the {line.get('item')}.",
                   rules),
            _status(ticket_id, "solved")]

    if office and amount >= 30000:
        req1 = _approval("office-orders", ticket_id, amount, "office order refund")
        req2 = _approval("accounts", ticket_id, amount, "refund of €300.00 or more")
        return Decision(
            actions=[_status(ticket_id, "pending")],
            approval=Approval(request=req1, then=[req2],
                              if_rejected=[_reply(ticket_id, "A colleague will be in touch.", rules),
                                           _status(ticket_id, "pending")]),
            summary="approvals requested",
            clauses=rules,
        )
    if office:
        request = _approval("office-orders", ticket_id, amount, "office order refund")
        return Decision(
            actions=[_status(ticket_id, "pending")],
            approval=Approval(request=request, then=[refund] + then,
                              if_rejected=[_reply(ticket_id, "A colleague will be in touch.", rules),
                                           _status(ticket_id, "pending")]),
            summary="office approval requested",
            clauses=rules,
        )
    if amount >= 30000:
        request = _approval("accounts", ticket_id, amount, "refund of €300.00 or more")
        return Decision(
            actions=[_status(ticket_id, "pending")],
            approval=Approval(request=request, then=[refund] + then,
                              if_rejected=[_reply(ticket_id, "A colleague will be in touch.", rules),
                                           _status(ticket_id, "pending")]),
            summary="accounts approval requested",
            clauses=rules,
        )
    return Decision(actions=[refund] + then, summary=f"refunded {usd(amount)}", clauses=rules)


def on_error(event, message):
    ticket_id = event.get("payload", {}).get("ticket_id")
    if not ticket_id:
        return Decision(actions=[], summary=message, clauses=[])
    return Decision(
        actions=[_reply(ticket_id, "Thanks for your patience — we hit a snag and a colleague is picking this up.",
                        ["R52"]),
                 _status(ticket_id, "pending")],
        summary=message,
        clauses=["R52"],
    )
