"""Search profiles: one sign-in, several searches. A profile has its own resume, job titles, scores, tracker and made documents, so
you can look at another field (say finance after software) without touching the first search.

A profile is a hidden account owned by your own: its row in `users` has `owner_id` set to your account and an address nobody can sign
in with. Everything the app keeps per person (settings.json, profile.json, the resume, `user_jobs`, scores, the tracker) therefore
works for a profile exactly as it does for an account. The page picks which one you are looking at with a cookie, and the command
line picks with `--profile`. Your own account is the first profile (called Main until you rename it)."""
from __future__ import annotations

import secrets

import userdata
from errors import UserError

MAX_PROFILES = 10                  # accounts included: Main plus nine more
HIDDEN_DOMAIN = "profiles.invalid"  # the address of a profile; no mail goes there and no password is set, so nobody signs in as one
NAME_LIMIT = 40


def clean_name(name) -> str:
    """A profile name: one line of printable text, at most 40 characters."""
    text = "".join(ch for ch in str(name or "") if ch.isprintable() or ch.isspace())
    text = " ".join(text.split())[:NAME_LIMIT].strip()
    if not text:
        raise UserError("Give the profile a name, for example Finance.", "invalid")
    return text


def list_profiles(conn, account_id: int) -> list[dict]:
    """The account's own search first, then its other profiles in the order they were made: [{id, name, main}]."""
    rows = conn.execute("SELECT id, profile_name, owner_id FROM users WHERE id = ? OR owner_id = ? ORDER BY (owner_id IS NOT NULL), id",
                        (account_id, account_id)).fetchall()
    out = []
    for r in rows:
        main = r["owner_id"] is None
        out.append({"id": r["id"], "main": main, "name": r["profile_name"] or ("Main" if main else f"Profile {r['id']}")})
    return out


def active(conn, account_id: int, chosen) -> dict:
    """The profile the page is on: the one named in the cookie if it is this account's, otherwise the main one."""
    items = list_profiles(conn, account_id)
    for p in items:
        if str(p["id"]) == str(chosen):
            return p
    return items[0]


def resolve(conn, account_id: int, which) -> int | None:
    """A profile's id from what a person typed: its number or its name (any capitals). None if the account has no such profile."""
    items = list_profiles(conn, account_id)
    text = str(which if which is not None else "").strip()
    for p in items:
        if text.isdigit() and int(text) == p["id"]:
            return p["id"]
    for p in items:
        if text and p["name"].lower() == text.lower():
            return p["id"]
    return None


def owned_ids(conn, account_id: int) -> list[int]:
    """The ids of the profiles an account owns, not counting the account itself."""
    return [r["id"] for r in conn.execute("SELECT id FROM users WHERE owner_id = ? ORDER BY id", (account_id,)).fetchall()]


def _check_free(items: list[dict], name: str, ignore: int | None = None) -> None:
    if any(p["name"].lower() == name.lower() and p["id"] != ignore for p in items):
        raise UserError("You already have a profile with that name.", "invalid")


def create(conn, account_id: int, name) -> dict:
    """Make an empty profile (no resume, no titles yet) for an account and return it."""
    name = clean_name(name)
    own = conn.execute("SELECT owner_id FROM users WHERE id = ?", (account_id,)).fetchone()
    if own is None or own["owner_id"] is not None:
        raise UserError("Profiles can only be made from your own account.", "invalid")
    items = list_profiles(conn, account_id)
    if len(items) >= MAX_PROFILES:
        raise UserError(f"You can have up to {MAX_PROFILES} profiles. Delete one you no longer use first.", "invalid")
    _check_free(items, name)
    email = f"profile-{account_id}-{secrets.token_hex(6)}@{HIDDEN_DOMAIN}"
    conn.execute("INSERT INTO users (email, name, owner_id, profile_name) VALUES (?, ?, ?, ?)", (email, "", account_id, name))
    row = conn.execute("SELECT id FROM users WHERE lower(email) = ?", (email,)).fetchone()
    conn.commit()
    userdata.home(row["id"])
    return {"id": row["id"], "name": name, "main": False}


def rename(conn, account_id: int, profile_id: int, name) -> dict:
    name = clean_name(name)
    items = list_profiles(conn, account_id)
    target = next((p for p in items if p["id"] == profile_id), None)
    if target is None:
        raise UserError("We could not find that profile.", "not_found")
    _check_free(items, name, ignore=profile_id)
    conn.execute("UPDATE users SET profile_name = ? WHERE id = ?", (name, profile_id))
    conn.commit()
    return {**target, "name": name}


def delete(conn, account_id: int, profile_id: int) -> None:
    """Delete one of the account's other profiles with everything in it: jobs, scores, tracker, resume and documents. The main
    search cannot be deleted this way."""
    if profile_id not in owned_ids(conn, account_id):
        raise UserError("We could not find that profile, or it is your main search.", "not_found")
    conn.execute("DELETE FROM users WHERE id = ? AND owner_id = ?", (profile_id, account_id))   # its jobs, scores, runs and usage go with it
    conn.commit()
    userdata.delete_home(profile_id)
