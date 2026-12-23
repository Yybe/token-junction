"""Prompt registry: versioned templates with {{variables}} and one live version per name."""
import re

VARIABLE = re.compile(r"\{\{\s*(\w+)\s*\}\}")


class PromptError(Exception):
    pass


def render(template, variables):
    missing = set(VARIABLE.findall(template)) - set(variables)
    if missing:
        raise PromptError(f"missing prompt variables: {', '.join(sorted(missing))}")
    return VARIABLE.sub(lambda match: str(variables[match.group(1)]), template)


async def load(db, name, version=None):
    """The asked version, or the live one. Read from Postgres on every use, so a promotion is instant."""
    row = await db.fetchrow(
        "SELECT p.version, p.template FROM prompts p LEFT JOIN live_prompts l ON l.name = p.name "
        "WHERE p.name = $1 AND p.version = coalesce($2, l.version)", name, version)
    if row is None:
        raise PromptError(f"no prompt '{name}'" + (f" version {version}" if version else " is live"))
    return row


async def apply(db, body):
    """Turns "prompt": {"name", "variables", "version"?} into a system message. Returns (body, "name@version")."""
    wanted = body.pop("prompt", None)
    if not wanted:
        return body, None
    if not isinstance(wanted, dict) or not isinstance(wanted.get("name"), str):
        raise PromptError("prompt must be an object with a name")
    row = await load(db, wanted["name"], wanted.get("version"))
    text = render(row["template"], wanted.get("variables") or {})
    return {**body, "messages": [{"role": "system", "content": text}, *body["messages"]]}, \
        f"{wanted['name']}@{row['version']}"


async def add_version(db, name, template):
    """Versions are never edited, only added. The first version goes live by itself."""
    version = await db.fetchval(
        "INSERT INTO prompts (name, version, template) "
        "SELECT $1, coalesce(max(version), 0) + 1, $2 FROM prompts WHERE name = $1 RETURNING version", name, template)
    await db.execute("INSERT INTO live_prompts (name, version) VALUES ($1, $2) ON CONFLICT DO NOTHING", name, version)
    return version


async def promote(db, name, version):
    await load(db, name, version)  # raises if it does not exist
    await db.execute("UPDATE live_prompts SET version = $2, promoted_at = now() WHERE name = $1", name, version)
