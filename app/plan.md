BOX DESK PROCEDURE — LARKSPUR PANTRY

ORDER OF CHECKS

1. ROUTE: SCHEDULED PACKING REPORT (no ticket, no reading)
- Facts: event["kind"] == "schedule.packing_report"; event["virtual_now"] gives the day (Irish time).
- Condition: this event always runs; it is not a customer message and never hands over to a person.
- Calls: for the previous week (week before virtual_now), collect skips, pauses and swaps per delivery day (Tue/Thu/Sat from subscriptions and tickets of the previous week), then kitchen_file_packing_report(week=<previous week>, summary=<skips/pauses/swaps per delivery day>).
- Recipient: kitchen report file.
- Final status: none (no ticket).
- Rule ids: R41, R6.

2. ROUTE: DUPLICATE TICKET MERGE
- Facts: helpdesk_get_ticket(ticket_id) → ticket.order_id, ticket.customer; helpdesk_search(order_id) and helpdesk_search(customer_id) → other ticket ids.
- Condition: if the current ticket shares the same order_id (order_id not "") with an earlier open/pending ticket, or the same customer raises a second ticket about the same box — i.e. there exists another ticket id T2 ≠ current with T2.order_id == current.order_id (and order_id != "") — then this is a second ticket about the same box.
- Exception to everything below: the duplicate ticket takes no more replies and is handled only once in the first ticket.
- Calls: helpdesk_merge(ticket_id=current, into_ticket_id=earliest matching ticket id); helpdesk_set_status(current, "closed").
- Recipient: none (the first ticket carries the work).
- Final status: closed (merged).
- Rule ids: R32.

3. ROUTE: MISSING FACTS — ASK THE CUSTOMER, NO MONEY, NO CHANGE
- Facts: reading.details fields required by the intent; reading.intent; ticket text.
- Condition (checked in this order, stop at the first that applies):
  3a. intent == "swap" and reading.details.get("meal") is None → ask for the meal to swap in.
  3b. intent == "pause" and reading.details.get("until_week") is None → ask until when to pause.
  3c. intent == "skip" and reading.details.get("week") is None → ask which week to skip.
  3d. intent == "change_address" and reading.details.get("address") is None → ask for the full new address.
  3e. intent == spoiled/damaged/missing item claim and the service needs a fact the reading does not hold (e.g. a spoiled item without photo evidence) → R13: request the photo, do not move money.
- Facts read for identification: read the item from reading.items only, never the raw message; match returned kit parts against part names first, then line names.
- Condition is reached only when the fact is genuinely absent; intent never by itself sends a ticket to a person.
- Calls: helpdesk_reply(ticket_id, text asking for the missing fact, warm, signed "The Larkspur Pantry team", citing the policy rule); helpdesk_set_status(ticket_id, "pending").
- Recipient: the ticket's customer (ticket.customer).
- Final status: pending (awaiting customer).
- Rule ids: R13 (photo), R52 (reply style), client rule for missing facts.

4. ROUTE: PERSON HANDOVER (only when a client rule lists it or facts are missing after the ask)
- Facts: same as step 3 plus policy_list()/policy_read() for the governing page.
- Condition: the facts needed to decide are still missing after the request in step 3, or a client rule explicitly lists the case for a person. Reading.intent alone (cancel/pause/skip/swap/change_address/approval/merge) is never a reason to hand over.
- Calls: helpdesk_reply(ticket_id, short warm note that the team is checking, signed "The Larkspur Pantry team", with the policy rule id); helpdesk_set_status(ticket_id, "pending") and post to teamchat only if a rule names a channel (R16 #accounts, R29 #office-orders). Otherwise no channel post.
- Recipient: the ticket's customer, plus the named channel if a rule names it.
- Final status: pending.
- Rule ids: R52, plus the rule that names the channel.

5. EXCEPTION: OFFICE CUSTOMER APPROVAL (beats every general rule)
- Facts: orders_get(order_id) → order.customer; ticket.customer; prefix check on the order's customer id; reading.intent.
- Condition: order.customer starts with "office-" AND (intent is a refund/money remedy OR intent is a change: change_address, skip, pause, cancel, swap).
- Precondition before any money or change: teamchat_request_approval(channel="office-orders", subject=<ticket_id>, amount=<refund amount in cents, or 0 if not a money call>, reason="office order refund/change"). Wait for the approval decision delivered by the runtime before proceeding; if not yet approved, do not move money and do not change the order.
- Recipient: Tomás via teamchat channel "office-orders".
- Final status: pending until approval arrives, then continue at the applicable rule step.
- Rule ids: R29.

6. EXCEPTION: REFUND APPROVAL ≥ €300.00 (beats every general rule)
- Facts: payments_get(order_id) → paid, refunded, remaining; the refund amount to be issued.
- Condition: refund amount ≥ 30000 cents.
- Precondition before any money moves: teamchat_request_approval(channel="accounts", subject=<ticket_id>, amount=<refund amount in cents>, reason="refund of €300.00 or more"). Wait for Aoife's approval; if not approved yet, move no money.
- Recipient: Aoife via teamchat channel "accounts".
- Final status: pending until approval, then issue the refund.
- Rule ids: R16.

7. GENERAL: CANCEL / PAUSE / SKIP / CHANGE ADDRESS / SWAP — PACKING CUT-OFF
- Facts: kitchen_get_cutoffs() → {"tue": "sun 18:00", "thu": "tue 18:00", "sat": "thu 18:00", "tz": "Europe/Dublin"}; orders_get_subscription(found subscription_id) → delivery_day, allergens, meals; orders_get(order_id) → delivered_at, tz; reading.details (week, until_week, address, meal); ticket.created_at; reading.intent.
- Subscription id resolution: found = first_found(read, "orders_get_subscription", "subscription_id", find("subscription_id", ticket, order), ticket.customer, order_id); if found is None, ask the customer for the subscription reference (step 3) rather than guessing.
- Condition 7a (timeliness): let D = the next packing day of delivery_day per R6 (Tue, Thu, Sat) whose cutoff (from kitchen_get_cutoffs, in Europe/Dublin) is still ahead of ticket.created_at converted to Europe/Dublin.
  - If ticket.created_at (Dublin) is before the applicable cutoff → the change applies to the coming box.
  - If ticket.created_at (Dublin) is at or after the applicable cutoff → the change applies to the following week; if the intent is a same-week change, reply that the cut-off has passed and it applies to the following week, and perform the action against the following week's box.
  - The policy-page 48-hour rule is out of date and is never used (R33 supersedes the 48-hour text of R2).
- Condition 7b (swap allergen — exception that beats the general change): for intent "swap": let target = reading.details.get("meal"); let sub.allergens = the allergens listed on the customer's subscription; let line = the order/subscription meal named by target.
  - If target (or the resulting box after the swap) contains any allergen in sub.allergens → refuse the swap: helpdesk_reply(ticket_id, warm refusal naming R30), helpdesk_set_status(ticket_id, "solved"); no subscription_swap call.
  - If the only possible swap contains an allergen → same refusal.
  - Otherwise call subscription_swap(subscription_id, meal=target).
- Condition 7c (generic change calls, allergen check first where a meal is involved):
  - intent "cancel" → subscription_cancel(subscription_id).
  - intent "pause" → subscription_pause(subscription_id, until_week=reading.details.get("until_week")).
  - intent "skip" → subscription_skip(subscription_id, week=reading.details.get("week")).
  - intent "change_address" → orders_update_address(order_id, address=reading.details.get("address")).
  All of these are subject to 7a (cut-off → following week) and step 5 (office approval first if applicable).
- Amounts: none; no money moves for these actions.
- Recipient: subscription/order records; customer reply only.
- Final status: solved after the call succeeds; reply names the action, the cut-off rule and the policy rule.
- Rule ids: R33, R6, R2, R30, R29 (if office), R52.

8. GENERAL: MISSING ITEM — CARD REFUND AT MEAL PRICE
- Facts: reading.intent / reading.items (item name), reading.details; payments_get(order_id) → paid, refunded, remaining; orders_get(order_id) → lines[].item, lines[].price, qty, final_sale, gift_card, delivered_at, tz; ticket.created_at.
- Condition: the reading reports a missing item (named item), matched against reading.items (kit parts first by part name, then by line name).
- Amount: meal_price_cents = price of the matched line in cents (price as paid, not list price; for a kit, split the paid amount across parts using the parts' list prices only for the split — share(parts list_price, sum of parts list_price, paid)) → refund_cents = meal_price_cents × qty_of_the_missing_unit (qty = 1 for one missing unit), rounded half up to the cent with share/percent helpers; never use list_price as the base for a deduction.
- Ordering: fees, deductions, bonuses, caps apply in that order. For a missing item there is normally no deduction unless the claim itself shows parts missing (a claim in the reading counts on its own): deduction_cents = share(claimed_missing_parts, all_parts, meal_price_cents) rounded half up; refund_cents = meal_price_cents − deduction_cents; if a fee applies to this refund, fee_cents = percent(fee_rate, refund_cents) rounded half up; final_refund_cents = refund_cents − fee_cents (a fee or deduction counts for store credit exactly as for a refund). Caps: final_refund_cents = min(final_refund_cents, remaining from payments_get); never exceed remaining (exceeds_remaining refusal).
- Timing: damaged items are refunded to the card only if reported within 7 days of delivered_at (ticket.created_at − delivered_at ≤ 7 days, same tz); missing items are refunded to the card per R13 without that window limit (R13 governs missing; R2's 7-day window governs damaged).
- Exception first: if the order is office (step 5) → Tomás approval before the refund; if final_refund_cents ≥ 30000 (step 6) → Aoife approval before the refund.
- Choice check: if the rules give the customer a choice of remedy and the customer has not chosen, offer the options with the amount and wait — no money call, no label. reading.intent naming store_credit/exchange/replacement is an already-made choice: act at once.
- Calls after approvals: payments_refund(order_id, amount=final_refund_cents, reason="missing item <name> at meal price, R13"); helpdesk_reply(ticket_id, short warm text naming the amount and every rule that shaped it — the meal price/kit share, any deduction or fee, the approval limit — signed "The Larkspur Pantry team", citing R13 and the fee rule if a fee applied); helpdesk_set_status(ticket_id, "solved").
- A label is made whichever remedy is used, if the rules promise one. Shipping or a fee is paid back only together with a refund of the item, never beside a replacement or an exchange unless a rule says so.
- Recipient: card refund to the order's payment method; reply to ticket.customer (the writer), never the order's buyer when they differ.
- Final status: solved.
- Rule ids: R13, R2, R16 (if ≥ €300.00), R29 (if office), R52.

9. GENERAL: DAMAGED / SPOILED / WRONG ITEM — SAME REMEDY AS DEFECTIVE, IN THE SAME ORDER
- Facts: reading.intent, reading.items, reading.details (photo presence); payments_get(order_id); orders_get(order_id) lines, delivered_at, tz, final_sale, gift_card; ticket.created_at; subscription allergens if a replacement meal is involved (R30).
- Condition 9a (spoiled without photo): the claim is spoiled and reading holds no photo → helpdesk_reply(ticket_id, request the photo, do not move money, signed "The Larkspur Pantry team", citing R13); helpdesk_set_status(ticket_id, "pending"); no payments call, no label; status pending; R13.
- Condition 9b (arrived damaged or wrong item): treated as at least as faulty as a defective one — give it the same remedy in the same order.
  - First remedy in rule order (e.g. replacement) is carried out, not offered; its else_actions hold the next remedy.
  - Choice check as in step 8 before any offer.
  - Amount for a money remedy: base = price paid for the matched line (never list_price); for a kit, share the paid amount across parts by the parts' list prices; deduction for missing parts (claim in the reading counts even if the service lists no parts) deducted next; fee next (percent, rounded half up); caps last (min with remaining).
  - Damaged within 7 days of delivered_at → card refund at meal price (R2 + R13). Outside 7 days → follow the rule's next remedy (e.g. store credit or exchange per the rule's else_actions), never a card refund.
  - If the remedy is a replacement or exchange: no shipping or fee payback beside it — only a label is made if the rules promise one; a refund of shipping happens only with an item refund.
  - Office (step 5) and ≥ €300.00 (step 6) approvals precede any money or change.
- Calls: the first-remedy write (replacement/exchange/refund/credit as ordered by the rule), plus label if promised, then helpdesk_reply naming every rule that shaped the result (deduction, kit share, fee, approval limit), signed "The Larkspur Pantry team", citing the policy rule; helpdesk_set_status(ticket_id, "solved").
- Recipient: ticket.customer (the writer); money to the order's payment method or store credit against the order.
- Final status: solved (or pending only in 9a).
- Rule ids: R13, R2, R16 (if ≥ €300.00), R29 (if office), R30 (if replacement meal), R52.

10. GENERAL: STORE CREDIT PATH (spoiled with photo, or a rule's credit remedy)
- Facts: same as step 9; photo present in reading; payments_get(order_id) → paid, refunded, credited, remaining.
- Condition: spoiled with a photo provided, or the rule's remedy is store credit.
- Amount: base = paid price of the matched line (never list_price; kit split by parts' list prices only to apportion the paid total); deduction next (missing parts, claim counts on its own); fee next (a fee counts for credit exactly as for a refund, percent rounded half up); bonus next if a rule grants one for this situation only (a late-return bonus never touches a return inside the normal window); cap last (min with remaining): credit_cents = cap(deduction_applied_base − fee_cents + bonus_cents, remaining), all shares and percentages rounded half up with share/percent.
- Approvals: office first (step 5), then ≥ €300.00 (step 6) before the credit is issued.
- Calls: payments_issue_credit(order_id, amount=credit_cents, reason="spoiled item with photo, R13"); reply naming the amount and every shaping rule; set_status solved.
- Recipient: store credit against the order for ticket.customer.
- Final status: solved.
- Rule ids: R13, R16, R29, R52.

11. GENERAL: REPLY STYLE (applies to every reply above)
- Condition: any helpdesk_reply.
- Facts: the rule ids that shaped the result (fee, kit share, approval limit, cut-off, allergen, merge).
- Calls: helpdesk_reply with short, warm text, signed "The Larkspur Pantry team", naming every rule that shaped the result and referencing the relevant policy rule (policy_list/policy_read only to confirm which page; the 48-hour page text is out of date per R33).
- Recipient: ticket.customer.
- Final status: as set by the step that issued it.
- Rule ids: R52.

12. ONLY IF A RULE NAMES A CHANNEL
- Facts: which rule applies (R16 → accounts; R29 → office-orders; R41 → kitchen file, not a chat channel).
- Condition: post to a team chat channel only when a rule names that channel; otherwise no channel post.
- Calls: teamchat_post("accounts", …) for R16 decisions; teamchat_post("office-orders", …) for R29 decisions.
- Rule ids: R16, R29.

EXAMPLES

Example 1 — Spoiled item without a photo (no fee).
- Facts: intent = spoiled-item claim; reading.items = ["yogurt cup"]; reading.details holds no photo; order H-100, customer c-100 (not office-); payments_get → paid 4000, refunded 0, remaining 4000; delivered_at 3 days ago (inside 7 days).
- Step 1: not a scheduled event. Step 2: no other ticket for H-100 → no merge. Step 3: spoiled claim without photo → 3e applies: request the photo, move no money.
- Calls: helpdesk_reply("T-100", "So sorry about the yogurt cup — could you send a photo? Store credit follows once we have it. — The Larkspur Pantry team (R13)"); helpdesk_set_status("T-100", "pending").
- No payments call, no label, no channel post.
- Final status: pending. Rule ids: R13, R52.

Example 2 — Missing item with a fee, refund ≥ €300.00 (Aoife approval).
- Facts: intent = missing item "crate set"; reading.items matches the kit line; order H-200, order.customer "office-17" → office (step 5 applies); lines: kit price paid 32000 cents, parts list prices 20000 + 12000; missing one part (claim in the reading, service lists no parts → deduction counts); fee rate applies to this refund (e.g. 5%); payments_get → paid 32000, refunded 0, remaining 32000; refund ≥ 30000.
- Step 1–2: no scheduled event, no duplicate. Step 3: facts present. Step 5: office → teamchat_request_approval("office-orders", subject="T-200", amount computed below, reason="office order refund") and wait for Tomás. Step 6: amount ≥ 30000 → also teamchat_request_approval("accounts", subject="T-200", amount, reason="refund ≥ €300.00") and wait for Aoife. Money moves only after both approvals.
- Amounts (cents, order: fees, deductions, bonuses, caps — here deduction then fee then cap): base = paid kit = 32000; kit share of the missing part = share(12000, 32000, 32000) = 12000 (list prices only split what was paid); deduction for the missing part = 12000 → subtotal = 32000 − 12000 = 20000? No: for a missing single part the refund is that part's share: refund_before_fee = 12000; fee = percent(5, 12000) = 600 (rounded half up); final = 12000 − 600 = 11400; cap: min(11400, remaining 32000) = 11400.
- Calls: payments_refund("H-200", 11400, "missing kit part at meal price after 5% fee, R13/R16/R29"); helpdesk_reply("T-200", "Refunded €114.00 to your card — kit share €120.00 less the 5% handling fee (€6.00), approved by Tomás and Aoife. — The Larkspur Pantry team (R13, R16, R29, R52)"); helpdesk_set_status("T-200", "solved").
- Final status: solved. Rule ids: R13, R16, R29, R52.

Example 3 — Swap refused for an allergen (no money).
- Facts: intent = swap; reading.details.get("meal") = "peanut curry"; subscription found via first_found → subscription_id "s-300", allergens = ["peanut"], delivery_day "sat"; kitchen_get_cutoffs → sat cutoff "thu 18:00"; ticket.created_at Wednesday 10:00 Dublin → before Thursday 18:00, so the change applies to the coming box (step 7a); not office; no refund.
- Step 7b: target "peanut curry" contains "peanut" ∈ subscription allergens → refuse the swap; the only possible swap with that allergen is also refused.
- Calls: helpdesk_reply("T-300", "We can't swap in the peanut curry — it isn't safe for your box. Happy to help pick another meal. — The Larkspur Pantry team (R30, R33)"); helpdesk_set_status("T-300", "solved").
- No subscription_swap, no money, no channel post (no rule names a channel here).
- Final status: solved. Rule ids: R30, R33, R52.
