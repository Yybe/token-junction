"""Starting data: our two internal teams, the demo prompts, the eval dataset and mock orders."""
from . import config, prompts, teams

AGENT_PROMPT = """You are {{brand}}'s refund assistant. Be short and friendly.
1. Look up the order with get_order before anything else. If the customer gave no order id, ask for it.
2. If the food was late, cold, wrong, damaged or missing, call issue_refund. The tool checks the policy.
3. If the tool says a human must decide, call escalate_to_human.
4. Tell the customer what happened, in at most three sentences. Never promise a refund the tool did not confirm.
5. Never say you passed the case on to a person unless escalate_to_human returned a ticket."""

DECISION_V1 = "You make refund decisions for {{brand}}. Answer with one word: approve, deny or escalate."
DECISION_V2 = """You make refund decisions for {{brand}}. Apply these rules in order:
1. Delivered more than 7 days ago, not delivered yet, already refunded, or the customer just changed their mind: deny.
2. Otherwise, if the order is above 1000 rupees: escalate.
3. Otherwise, if the food was late, cold, wrong, damaged or missing: approve.
Answer with one word: approve, deny or escalate."""

DECISIONS = [
    ("Order of 450 rupees, delivered 1 day ago. The pizza arrived cold.", "approve"),
    ("Order of 320 rupees, delivered today. Two items were missing.", "approve"),
    ("Order of 780 rupees, delivered 3 days ago. I got someone else's food.", "approve"),
    ("Order of 990 rupees, delivered 6 days ago. The container was broken and leaking.", "approve"),
    ("Order of 2400 rupees, delivered today. Half of the party order was missing.", "escalate"),
    ("Order of 1500 rupees, delivered 2 days ago. All of it arrived two hours late and cold.", "escalate"),
    ("Order of 300 rupees, delivered 12 days ago. The soup was cold.", "deny"),
    ("Order of 3000 rupees, delivered 30 days ago. Items were missing.", "deny"),
    ("Order of 250 rupees, delivered today. I am just not hungry any more.", "deny"),
    ("Order of 600 rupees, still in transit. I want my money back now.", "deny"),
]

ORDERS = [  # id, item, amount, status, delivered days ago, phone
    ("TOM-1001", "Paneer tikka pizza", 450, "delivered", 1, "9876543210"),
    ("TOM-1002", "Family biryani pack", 2400, "delivered", 0, "9123456780"),
    ("TOM-1003", "Tomato soup", 180, "delivered", 12, "9988776655"),
    ("TOM-1004", "Masala dosa", 220, "in_transit", None, "9012345678"),
    ("TOM-1005", "Veg thali", 320, "delivered", 2, "9345678901"),
]


async def run(db):
    for name, key in (("refund-agent", config.AGENT_API_KEY), ("evals", config.EVALS_API_KEY)):
        await db.execute("INSERT INTO teams (name, policy) VALUES ($1, 'fastest') ON CONFLICT DO NOTHING", name)
        team_id = await db.fetchval("SELECT id FROM teams WHERE name = $1", name)
        if key:
            await teams.create_key(db, team_id, key=key)
    if not await db.fetchval("SELECT count(*) FROM prompts"):
        await prompts.add_version(db, "refund-decision", DECISION_V1)
        await prompts.add_version(db, "refund-decision", DECISION_V2)
    # A changed prompt in the code becomes a new version once. Whatever is promoted later stays live.
    if not await db.fetchval("SELECT 1 FROM prompts WHERE name = 'refund-agent' AND template = $1", AGENT_PROMPT):
        await prompts.promote(db, "refund-agent", await prompts.add_version(db, "refund-agent", AGENT_PROMPT))
    items = [{"variables": {"brand": "Tomato"}, "input": text, "expected": label} for text, label in DECISIONS]
    await db.execute("INSERT INTO datasets VALUES ('refund-decisions', $1) ON CONFLICT DO NOTHING", items)
    await db.executemany("INSERT INTO orders VALUES ($1, $2, $3, $4, $5, $6) ON CONFLICT DO NOTHING", ORDERS)
