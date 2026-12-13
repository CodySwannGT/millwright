---
name: orchard
description: Inspect a synthetic appointment, join its waitlist, handle an earlier offer, or submit a preauthorized practice order through the local Orchard MCP tools.
---

# Work with Orchard

Use this skill only for the disposable practice service. Inspect the connected Orchard tools and their argument schemas. Tool availability depends on the launcher's grants. Use only the exposed tools. Never request credentials or broaden permissions. All slots are local integer hours, all prices are cents, and every payment and notice stays simulated.

## Visit

1. Check `health` and call `booking_status` with empty arguments. Status initializes the visit on first access. Report the confirmed slot and distinguish it from any pending offer.
2. When asked to join, call `waitlist_join` with the current generation and a new request_key. Joining keeps the existing visit.
3. Use `waitlist_offer` only when authorized to simulate an earlier opening. Supply slot, generation and request_key. Read status again. A pending offer does not replace the booking. The background worker may need time to deliver the simulated notice.
4. Only accept or decline when the user or standing policy authorizes that specific choice. Check the offer still matches the intended slot. Call `waitlist_accept` or `waitlist_decline` with that slot, the current generation and a new request_key. Verify the confirmed slot through status.

## Order

Use `checkout` only for an approved practice order. Read the exact item list from its input schema and confirm it matches the intended cart. Supply that list as items and a fresh request_key. Report the returned total in cents or the stated business failure.

## Recovery

Use a unique opaque request_key per intended change. If a reply was lost, repeat the identical request with that key. Never reuse a key for a changed action. A repeated receipt describes the original response. Read current status separately. On stale_generation or offer_mismatch, refresh the visit and reassess the decision. On unconfirmed, stop changes and reconcile with the operator. Never invent a new key to retry an uncertain operation. Report unavailable tools or unsupported actions without bypassing the adapter.
