"""Memory: plain markdown files the owner can read and edit by hand.

    memory/standing.md        standing orders from the owner        -> loaded into EVERY turn
    memory/index.md           one line per topic note               -> loaded into EVERY turn
    memory/notes/<topic>.md   the facts themselves                  -> read on demand (recall)
    memory/journal/<day>.md   what happened, one line per turn      -> written by the harness

Two tiers keep the prompt small: the agent always sees the short index and pulls details only
when a topic is relevant. Size limits stop memory from growing until it crowds out the task;
the nightly "tidy" timer asks the agent to consolidate.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

LIMITS = {"standing.md": 2000, "index.md": 2000, "note": 4000}


def slug(topic: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")
    if not s:
        raise ValueError("topic needs letters or digits")
    return s[:48]


class Memory:
    def __init__(self, root: str | Path, clock=None):
        self.root = Path(root)
        self.notes = self.root / "notes"
        self.journal_dir = self.root / "journal"
        for d in (self.root, self.notes, self.journal_dir):
            d.mkdir(parents=True, exist_ok=True)
        for name, text in (("standing.md", "# Standing orders\n"), ("index.md", "# Memory index\n")):
            if not (self.root / name).exists():
                (self.root / name).write_text(text)
        self.clock = clock

    def _today(self) -> datetime:
        return datetime.fromtimestamp(self.clock()) if self.clock else datetime.now()

    # ----- what every turn sees -------------------------------------------------------------
    def context(self) -> str:
        standing = (self.root / "standing.md").read_text().strip()
        index = (self.root / "index.md").read_text().strip()
        return f"{standing}\n\n{index}\n\n(Details live in notes; use the recall tool to read them.)"

    # ----- tools ----------------------------------------------------------------------------
    def remember(self, topic: str, fact: str) -> str:
        name = slug(topic)
        path = self.notes / f"{name}.md"
        stamp = self._today().strftime("%Y-%m-%d")
        body = path.read_text() if path.exists() else f"# {topic}\n"
        line = f"- {fact.strip()} (noted {stamp})"
        if line.split(" (")[0] in body:
            return f"already remembered under {name}"
        new = body.rstrip("\n") + "\n" + line + "\n"
        if len(new) > LIMITS["note"]:
            raise ValueError(f"note {name} would exceed {LIMITS['note']} chars; consolidate it first")
        path.write_text(new)
        index = (self.root / "index.md").read_text()
        if f"notes/{name}.md" not in index:
            entry = f"- [{topic}](notes/{name}.md) - {fact.strip()[:70]}\n"
            if len(index) + len(entry) > LIMITS["index.md"]:
                raise ValueError("memory index is full; merge topics before adding new ones")
            (self.root / "index.md").write_text(index.rstrip("\n") + "\n" + entry)
        return f"saved to notes/{name}.md"

    def recall(self, query: str, limit: int = 12) -> str:
        words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2]
        files = sorted(self.notes.glob("*.md")) + sorted(self.journal_dir.glob("*.md"))[-7:]
        if not words:  # no keywords: list the topics
            return "\n".join(f"{p.stem}: {p.read_text().count(chr(10)) - 1} fact(s)" for p in self.notes.glob("*.md")) or "memory is empty"
        notes, journal = [], []
        for p in files:
            is_note = p.parent == self.notes
            for line in p.read_text().splitlines():
                score = sum(w in line.lower() for w in words) + sum(w in p.stem for w in words)
                if score and not line.startswith("#"):
                    (notes if is_note else journal).append((score, f"{p.relative_to(self.root)}: {line.strip()[:160]}"))
        hits = sorted(notes, key=lambda h: -h[0]) + sorted(journal, key=lambda h: -h[0])[:3]   # facts first
        return "\n".join(h for _, h in hits[:limit]) or f"nothing in memory matches {query!r}"

    def forget(self, topic: str, contains: str) -> str:
        path = self.notes / f"{slug(topic)}.md"
        if not path.exists():
            return f"no note called {topic!r}"
        lines = path.read_text().splitlines()
        keep = [l for l in lines if l.startswith("#") or contains.lower() not in l.lower()]
        removed = len(lines) - len(keep)
        path.write_text("\n".join(keep) + "\n")
        return f"removed {removed} line(s) from notes/{path.name}"

    # ----- written by the harness, not the agent --------------------------------------------
    def journal(self, line: str) -> None:
        day = self._today()
        path = self.journal_dir / f"{day:%Y-%m-%d}.md"
        if not path.exists():
            path.write_text(f"# Journal {day:%Y-%m-%d}\n")
        with path.open("a") as f:
            f.write(f"- {day:%H:%M} {line}\n")

    def oversized(self) -> list[str]:
        out = [n for n in ("standing.md", "index.md") if len((self.root / n).read_text()) > LIMITS[n]]
        out += [f"notes/{p.name}" for p in self.notes.glob("*.md") if len(p.read_text()) > LIMITS["note"]]
        return out

    def files(self) -> dict[str, str]:
        out = {"standing.md": (self.root / "standing.md").read_text(), "index.md": (self.root / "index.md").read_text()}
        for p in sorted(self.notes.glob("*.md")):
            out[f"notes/{p.name}"] = p.read_text()
        for p in sorted(self.journal_dir.glob("*.md"))[-1:]:
            out[f"journal/{p.name}"] = p.read_text()
        return out
