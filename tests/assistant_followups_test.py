"""Ask DUMBBEL: the "FOLLOW_UPS: a | b" line is taken out of the reply wherever the model puts it, and the answer
itself is never lost (the bug where only follow-ups showed in an empty bubble). No database needed:
    python tests/assistant_followups_test.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.routers.assistant import SYSTEM, clean_reply, plain_answer  # noqa: E402
from app.services.assistant_facts import split_follow_ups  # noqa: E402

fails = []


def expect(n, got, want):
    ok = got == want
    print("OK  " if ok else "FAIL", n, got if ok else f"got {got!r} want {want!r}")
    ok or fails.append(n)


b, f = split_follow_ups("FOLLOW_UPS: Ask for referrals? | Run an offer?\n\n1. Ask your regulars.\n2. Run a 15-day offer.")
expect("follow-ups first: answer kept", b, "1. Ask your regulars.\n2. Run a 15-day offer.")
expect("follow-ups first: questions", f, ["Ask for referrals?", "Run an offer?"])
b, f = split_follow_ups("Revenue is up **20%**.\n\n**FOLLOW_UPS:** Why? | What next?")
expect("bold marker", (b, f), ("Revenue is up **20%**.", ["Why?", "What next?"]))
b, f = split_follow_ups("1. Follow up: call members who left.\nFOLLOW_UPS: Who left? | Who owes dues?")
expect("'Follow up:' inside the answer stays", b, "1. Follow up: call members who left.")
b, f = split_follow_ups("Plain answer, no follow-ups.")
expect("no marker", (b, f), ("Plain answer, no follow-ups.", []))
b, f = split_follow_ups("FOLLOW_UPS: one? | two?")
expect("only follow-ups → empty answer (the API then answers from the numbers)", b, "")
ideas = plain_answer({"numbers": {"members_not_visited_10_days": 12, "expiring_next_7_days": 5}, "score": {}}, "How can I get more new members?")
expect("growth question gets ideas, not a how-to line", ("Ideas that fit" in ideas, "**12**" in ideas), (True, True))
b, f = split_follow_ups(clean_reply("<one plain sentence that answers directly, key number in **bold**>\n\nHow to record a payment:\n1. Go to **Payments**.\nFOLLOW_UPS: How do I void? | Who owes?"))
expect("copied template line removed, real answer kept", b, "How to record a payment:\n1. Go to **Payments**.")
expect("instructions have no <placeholder> to copy", "<" in SYSTEM, False)
print("\nFAILS:", fails or "none")
sys.exit(1 if fails else 0)
