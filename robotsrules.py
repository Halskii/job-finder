"""A robots.txt reader that understands the `*` and `$` wildcards sites really use.

Python's own `urllib.robotparser` treats `*` inside a path as an ordinary character and drops a trailing `$`, so a rule such as
`Disallow: /jobs/*candidate` (iCIMS career portals write exactly that) would block nothing. `Robots` reads the file itself and matches the way
RFC 9309 and Google describe: the rules of the group naming the agent (else the `*` group), the longest matching path wins, and Allow beats
Disallow when they are as long. A rule with an empty path blocks nothing. `Crawl-delay` is read too.

    rules = Robots(); rules.parse(text.splitlines()); rules.can_fetch("job-finder", url); rules.crawl_delay("job-finder")
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit


def _matches(pattern: str, target: str) -> bool:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    return re.match("^" + re.escape(body).replace(r"\*", ".*") + ("$" if anchored else ""), target) is not None


class Robots:
    def __init__(self) -> None:
        self.groups: list[dict] = []     # {"agents": [lowercase names], "rules": [(path, allowed)], "delay": float | None}

    def parse(self, lines) -> None:
        self.groups, group, collecting = [], None, False
        for raw in lines:
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            field, value = (part.strip() for part in line.split(":", 1))
            field = field.lower()
            if field == "user-agent":
                if group is None or not collecting:      # a user-agent line right after rules starts a new group
                    group = {"agents": [], "rules": [], "delay": None}
                    self.groups.append(group)
                group["agents"].append(value.lower())
                collecting = True
            elif field in ("allow", "disallow") and group is not None:
                collecting = False
                if value:
                    group["rules"].append((unquote(value), field == "allow"))
            elif field == "crawl-delay" and group is not None:
                collecting = False
                try:
                    group["delay"] = float(value)
                except ValueError:
                    pass

    def _group(self, agent: str):
        name = agent.split("/")[0].strip().lower()
        named = [g for g in self.groups if any(a != "*" and a in name for a in g["agents"])]
        everyone = [g for g in self.groups if "*" in g["agents"]]
        return (named or everyone or [None])[0]

    def can_fetch(self, useragent: str, url: str) -> bool:
        parts = urlsplit(url)
        target = unquote(parts.path or "/") + (("?" + unquote(parts.query)) if parts.query else "")
        group = self._group(useragent)
        best: tuple[int, bool] | None = None
        for path, allowed in (group["rules"] if group else []):
            if _matches(path, target) and (best is None or (len(path), allowed) > best):
                best = (len(path), allowed)
        return True if best is None else best[1]

    def crawl_delay(self, useragent: str) -> float | None:
        group = self._group(useragent)
        return group["delay"] if group else None
