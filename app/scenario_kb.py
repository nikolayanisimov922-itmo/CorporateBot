"""«🎬 Сценарий ролика»: база знаний, подбор образцов, паспорта проектов, история.

База знаний — папка content_kb/ (в git): brand, rules, facts, style, performance,
competitors, references, examples/chat_scripts.json, prompts/01…07.
Рабочие данные — data/content/ (не в git): паспорта проектов и история сценариев.
Маркетолог может править md-файлы — бот перечитывает их при каждом запросе.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import re

KB = pathlib.Path("content_kb")
DATA = pathlib.Path("data") / "content"
PROJECTS = DATA / "projects"
HISTORY = DATA / "history"

CORE_FILES = ["brand.md", "andrey_principles.md", "rules.md", "facts.md", "style.md", "performance.md",
              "competitors.md"]


def read(name: str) -> str:
    f = KB / name
    return f.read_text(encoding="utf-8") if f.exists() else ""


def prompt(name: str) -> str:
    return read(f"prompts/{name}")


def core_context() -> str:
    """Все основные файлы базы одним блоком (для кэша промпта)."""
    parts = [f"===== {n} =====\n{read(n)}" for n in CORE_FILES if read(n)]
    tr = KB / "transcripts" / "ivan_guidelines.md"  # выжимка из голосовых, если уже сделана
    if tr.exists():
        parts.append(f"===== transcripts/ivan_guidelines.md =====\n{tr.read_text(encoding='utf-8')}")
    return "\n\n".join(parts)


# --- образцы сценариев --------------------------------------------------------------------

_FORMAT_WORDS = {
    "tour": ["come closer", "guess", "behind", "look", "detail"],
    "features": ["features", "ideas", "worth", "steal", "five", "three", "tips"],
    "client": ["family", "client", "they wanted", "she", "he ", "children", "kids"],
    "process": ["book", "process", "every project", "drawings", "documentation", "album"],
    "research": ["quotes", "companies", "collected", "%", "research", "estimate"],
    "founder": ["years ago", "i charged", "i started", "my "],
    "truth": ["save money", "mistake", "what happens", "never", "truth"],
    "community": ["you paid", "residents", "owners", "community", "creek", "hills", "ranches"],
    "offer": ["we offer", "full-service", "dm us", "message us", "book a"],
}
_GOAL_WORDS = {
    "followers": ["story", "family", "years ago", "every project", "follow"],
    "saves": ["save", "ideas", "features", "checklist", "before renovation", "list"],
    "leads": ["dm", "message", "offer", "book", "consultation", "send us"],
}


def _latin_share(text: str) -> float:
    lat = len(re.findall(r"[A-Za-z]", text))
    cyr = len(re.findall(r"[А-Яа-яЁё]", text))
    return lat / max(1, lat + cyr)


def examples(request: dict, n: int = 8) -> list[dict]:
    """5–8 образцов из 162: сценарии на английском, ближе всего к цели, теме и акцентам."""
    try:
        items = json.loads(read("examples/chat_scripts.json") or "[]")
    except json.JSONDecodeError:
        return []
    goal = request.get("goal") or "mixed"
    words = " ".join([request.get("topic") or "", " ".join(request.get("accents") or []),
                      request.get("footage_notes") or ""]).lower()
    query = set(re.findall(r"[a-zа-яё]{4,}", words))
    scored = []
    for it in items:
        text = it.get("text") or ""
        if not (150 <= len(text) <= 4000) or _latin_share(text) < 0.55:
            continue  # не сценарий: заметки, ссылки на созвоны, русские обсуждения
        low = text.lower()
        score = 2.0 if "ivan" in (it.get("author") or "").lower() else 0.0
        score += sum(1.0 for w in _GOAL_WORDS.get(goal, []) if w in low)
        score += 0.5 * sum(1 for ws in _FORMAT_WORDS.values() for w in ws if w in low) ** 0.5
        score += sum(0.7 for w in query if w in low)
        scored.append((score, it))
    scored.sort(key=lambda x: -x[0])
    return [it for _, it in scored[:n]]


def examples_block(request: dict) -> str:
    ex = examples(request)
    return "\n\n".join(f"--- Образец {i} ({e.get('author')}, {e.get('date')}) ---\n{e.get('text')}"
                       for i, e in enumerate(ex, 1))


# --- паспорта проектов ----------------------------------------------------------------------

def passport_path(number: str) -> pathlib.Path:
    return PROJECTS / f"{number.upper()}.md"


def load_passport(number: str) -> tuple[str | None, dict]:
    md, meta = passport_path(number), passport_path(number).with_suffix(".json")
    if not md.exists():
        return None, {}
    try:
        return md.read_text(encoding="utf-8"), json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
    except (OSError, json.JSONDecodeError):
        return None, {}


def save_passport(number: str, text: str, meta: dict) -> None:
    PROJECTS.mkdir(parents=True, exist_ok=True)
    passport_path(number).write_text(text, encoding="utf-8")
    passport_path(number).with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


def other_passports(limit: int = 5, chars: int = 5000) -> str:
    """Для сценария без проекта: уже разобранные проекты, чтобы бот подобрал подходящий кейс."""
    files = sorted(PROJECTS.glob("*.md"), key=lambda f: f.stat().st_mtime, reverse=True)[:limit] if PROJECTS.exists() else []
    return "\n\n".join(f"===== Паспорт {f.stem} =====\n{f.read_text(encoding='utf-8')[:chars]}" for f in files)


# --- история -------------------------------------------------------------------------------

class History:
    """Один файл на сессию: запрос, все версии сценариев, правки."""

    def __init__(self, user_id: int, project: str | None) -> None:
        HISTORY.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        self.path = HISTORY / f"{stamp}_{user_id}_{(project or 'topic').upper()}.json"
        self.data: dict = {"user": user_id, "project": project, "events": []}

    def add(self, kind: str, **payload) -> None:
        self.data["events"].append({"at": dt.datetime.now().isoformat(timespec="seconds"), "kind": kind, **payload})
        try:
            self.path.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass


def used_hooks(project: str | None, limit: int = 30) -> list[str]:
    """Хуки прошлых сценариев по этому проекту — чтобы не повторяться."""
    if not project or not HISTORY.exists():
        return []
    hooks = []
    for f in sorted(HISTORY.glob(f"*_{project.upper()}.json"), reverse=True)[:20]:
        try:
            ev = json.loads(f.read_text(encoding="utf-8")).get("events", [])
        except (OSError, json.JSONDecodeError):
            continue
        for e in ev:
            for v in e.get("variants") or []:
                m = re.search(r"HOOK\s*\n(.+)", v)
                if m:
                    hooks.append(m.group(1).strip())
    return list(dict.fromkeys(hooks))[:limit]
