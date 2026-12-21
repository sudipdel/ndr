# Discovery note: Dellivery NDR rescue

## Users
- **Customer:** had a failed cash-on-delivery attempt. Writes in English, Hinglish, Hindi or Tamil.
- **NDR desk (40 people, lead Fatima):** follows up failures, takes over hard chats.
- **Ops head (Ritu):** needs rescue numbers and cost per rescued shipment.

## Today's process
The desk calls customers from a spreadsheet. It reaches about 35%, usually after the shipment is already marked for return. About 18% of COD shipments fail first time; each return costs the brand INR 150-200.

## Success metrics (4 weeks)
| Metric | Target |
|---|---|
| RTO rate on pilot brands | from 31% to below 24% |
| Re-attempt success | above 70% |
| Median time to resolve | under 2 hours |
| First contact after failed attempt | within 30 minutes |
| Cost per rescued shipment | at most INR 10 (above that needs a finance case) |

**Rescued** means a re-attempt, address update or prepaid switch accepted by the TMS. It is only a leading indicator; final success is the parcel being delivered.

## Scope
- Poll the NDR feed (the webhook drops events).
- Chat in four languages, confirm before any write, send one reminder, then hand to the desk.
- Actions: re-attempt, address update (pincode checked first), prepaid, RTO, opt-out.
- Ops console with timeline, takeover and metrics.

## Not in scope
Real WhatsApp, payment collection (the TMS sends the link), refunds or discounts, route planning.

## Rules
- Re-attempt: today to 3 days ahead (IST), no Sunday; morning, afternoon or evening.
- STOP: call opt-out, never message again.
- Abuse: close politely, no write. A firm "I never ordered this": mark RTO after confirming.
- No customer phone numbers or addresses in third-party AI logs.

## Risks
| Risk | Mitigation |
|---|---|
| Write succeeds but the response is lost, causing a double booking | Same Idempotency-Key on every retry |
| 30 requests/minute against a large backlog | One shared rate limiter; customer writes before background polling |
| Address replies contain personal data | Extract address and pincode in our own code; mask before any LLM call |
| Wrong pincode | Check the pincode endpoint; ask again |
| Misread intent | Confirm back before writing; human takeover |
| Free hosting sleeps | Test a cold start before submitting |
