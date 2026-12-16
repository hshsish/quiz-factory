"""Quiz Factory API.

A deliberately small, layered FastAPI application for the take-home exercise.
External facts are never marked as editor-verified automatically.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

log = logging.getLogger("quiz_factory")
BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "quiz_factory.db"
# Alias retained for test fixtures and local developer overrides.
DB = DB_PATH
APP_VERSION = "2.0.0"

app = FastAPI(title="Quiz Factory API", version=APP_VERSION, description="Source-grounded quiz authoring prototype")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "OPTIONS"],
    allow_headers=["Content-Type"],
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db():
    """One short-lived connection per request; WAL + busy timeout improve local concurrency."""
    con = sqlite3.connect(DB, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 10000")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db() -> None:
    with db() as con:
        con.execute("PRAGMA journal_mode = WAL")
        con.executescript("""
        CREATE TABLE IF NOT EXISTS topics (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, popularity REAL,
            popularity_reason TEXT NOT NULL, sources TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS quizzes (
            id TEXT PRIMARY KEY, topic_id TEXT NOT NULL REFERENCES topics(id) ON DELETE CASCADE,
            title TEXT NOT NULL, mechanic TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'draft',
            questions TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS attempts (
            id TEXT PRIMARY KEY, quiz_id TEXT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
            score INTEGER NOT NULL, total INTEGER NOT NULL, answers TEXT NOT NULL, created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS question_revisions (
            id TEXT PRIMARY KEY,
            quiz_id TEXT NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
            question_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            snapshot TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            UNIQUE(quiz_id, question_id, revision)
        );
        CREATE TABLE IF NOT EXISTS adaptation (
            id INTEGER PRIMARY KEY CHECK(id=1), level INTEGER NOT NULL CHECK(level BETWEEN 1 AND 5),
            correct_streak INTEGER NOT NULL DEFAULT 0, total_answered INTEGER NOT NULL DEFAULT 0,
            correct_answered INTEGER NOT NULL DEFAULT 0
        );
        INSERT OR IGNORE INTO adaptation(id, level, correct_streak, total_answered, correct_answered)
        VALUES(1, 2, 0, 0, 0);
        """)
        # Safe additive migration for databases created by the original prototype.
        cols = {r["name"] for r in con.execute("PRAGMA table_info(quizzes)")}
        if "updated_at" not in cols:
            con.execute("ALTER TABLE quizzes ADD COLUMN updated_at TEXT")
            con.execute("UPDATE quizzes SET updated_at=created_at WHERE updated_at IS NULL")


init_db()


class TopicIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    query: str = Field(min_length=2, max_length=160)


class AnswerItem(BaseModel):
    question_id: str = Field(min_length=1, max_length=64)
    answer_index: int = Field(ge=0, le=5)


class AnswerIn(BaseModel):
    answers: list[AnswerItem] = Field(min_length=1, max_length=30)

    @model_validator(mode="after")
    def unique_questions(self):
        ids = [a.question_id for a in self.answers]
        if len(ids) != len(set(ids)):
            raise ValueError("На вопрос можно дать только один ответ")
        return self


class QuestionUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    question: str = Field(min_length=5, max_length=500)
    options: list[str] = Field(min_length=2, max_length=6)
    correct_index: int = Field(ge=0, le=5)
    explanation: str = Field(default="", max_length=1000)
    verified: bool = False

    @field_validator("options")
    @classmethod
    def valid_options(cls, values: list[str]) -> list[str]:
        cleaned = [v.strip() for v in values]
        if any(not v for v in cleaned):
            raise ValueError("Варианты ответа не должны быть пустыми")
        if len({v.casefold() for v in cleaned}) != len(cleaned):
            raise ValueError("Варианты ответа должны отличаться")
        return cleaned

    @model_validator(mode="after")
    def correct_index_in_range(self):
        if self.correct_index >= len(self.options):
            raise ValueError("Индекс правильного ответа выходит за пределы вариантов")
        return self


async def search_topic(query: str) -> tuple[list[dict[str, Any]], float | None, str]:
    sources: list[dict[str, Any]] = []
    popularity: float | None = None
    popularity_reason = "Нет подтверждённых данных о популярности: внешний сервис не вернул статистику."
    headers = {"User-Agent": "QuizFactory/2.0 (educational prototype; contact: demo@example.invalid)"}
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), follow_redirects=True, headers=headers) as client:
        try:
            response = await client.get("https://ru.wikipedia.org/w/api.php", params={
                "action": "query", "format": "json", "generator": "search", "gsrsearch": query,
                "gsrlimit": 8, "prop": "extracts|pageimages|info", "exintro": 1,
                "explaintext": 1, "piprop": "thumbnail", "pithumbsize": 700, "inprop": "url",
            })
            response.raise_for_status()
            pages = response.json().get("query", {}).get("pages", {})
            for page in pages.values():
                extract = (page.get("extract") or "").strip()
                if len(extract) < 80:
                    continue
                sources.append({
                    "title": page.get("title", "Материал"),
                    "url": page.get("fullurl") or f"https://ru.wikipedia.org/?curid={page.get('pageid')}",
                    "text": extract[:6000],
                    "image": (page.get("thumbnail") or {}).get("source"),
                    "provider": "Wikipedia",
                })
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("Wikipedia lookup failed: %s", exc)
        try:
            response = await client.get("https://api.gdeltproject.org/api/v2/doc/doc", params={
                "query": query, "mode": "ArtList", "format": "json", "maxrecords": 50,
                "sort": "HybridRel",
            })
            response.raise_for_status()
            articles = response.json().get("articles", [])
            if articles:
                count = len(articles)
                # This is deliberately a raw sample count, not a normalized popularity score.
                popularity = float(count)
                popularity_reason = (
                    f"GDELT вернул {count} публикаций в ограниченной выборке (до 50 результатов). "
                    "Это размер выборки, а не абсолютный рейтинг популярности."
                )
                for article in articles[:5]:
                    url = article.get("url")
                    if url and urlparse(url).scheme in {"http", "https"}:
                        sources.append({
                            "title": article.get("title") or "Публикация",
                            "url": url,
                            "text": article.get("seendate") or "Публикация из GDELT",
                            "image": article.get("socialimage"),
                            "provider": "GDELT",
                        })
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            log.warning("GDELT lookup failed: %s", exc)
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in sources:
        url = source.get("url", "")
        if url and urlparse(url).scheme in {"http", "https"} and url not in seen:
            seen.add(url)
            unique.append(source)
    if not unique:
        raise HTTPException(status_code=503, detail="Источники временно недоступны. Проверьте соединение и повторите поиск.")
    return unique[:12], popularity, popularity_reason


def extract_facts(sources: list[dict[str, Any]]) -> list[tuple[int, str]]:
    facts: list[tuple[int, str]] = []
    seen: set[str] = set()
    for index, source in enumerate(sources):
        text = re.sub(r"\s+", " ", source.get("text") or "")
        for sentence in re.split(r"(?<=[.!?])\s+", text):
            clean = sentence.strip(" \n\t—-•")
            key = clean.casefold()
            if 55 <= len(clean) <= 450 and key not in seen:
                seen.add(key)
                facts.append((index, clean))
    return facts


def build_quiz(topic: str, sources: list[dict[str, Any]], title: str, mechanic: str, level: int) -> list[dict[str, Any]]:
    """Build five source-grounded questions without inventing unsupported facts.

    This is an extractive generator, not an LLM. Every correct answer is derived
    from retrieved source text or source metadata and remains unverified until
    an editor checks it.
    """
    facts = extract_facts(sources)
    if len(facts) < 2:
        raise HTTPException(status_code=422, detail="Нужно минимум два проверяемых фрагмента из источников.")

    # Prefer different source passages and vary the selected passage by difficulty.
    ordered = sorted(facts, key=lambda item: (len(item[1]), item[0]), reverse=(level >= 4))
    image_sources = [s for s in sources if s.get("image") and s.get("url")]
    questions: list[dict[str, Any]] = []

    for i in range(5):
        source_index, fact = ordered[(i * 2 + level - 1) % len(ordered)]
        source = sources[source_index]
        options: list[str]
        correct: int
        image_url = None
        media_required = mechanic == "image"

        if mechanic == "true_false":
            # The proposition is whether a quoted passage belongs to a named source.
            # Alternate matching and deliberately mismatched source attribution.
            candidates = [idx for idx, item in enumerate(sources) if idx != source_index]
            is_true = (i % 2 == 0) or not candidates
            target_source = source if is_true else sources[candidates[(i + level) % len(candidates)]]
            question = f"Фрагмент «{fact[:180]}…» содержится в материале «{target_source.get('title', 'Источник')}»?"
            options = ["Верно", "Неверно"]
            correct = 0 if is_true else 1
            explanation = f"Фрагмент взят из материала «{source.get('title', 'Источник')}». Сверьте его с первоисточником."
        elif mechanic == "source":
            labels = list(dict.fromkeys(str(s.get("title", "Источник")) for s in sources))
            if source.get("title") not in labels:
                labels.append(source.get("title", "Источник"))
            labels = labels[:5]
            correct_label = str(source.get("title", "Источник"))
            options = labels[:]
            correct = options.index(correct_label)
            # Rotate answer position so it is not systematically option A.
            shift = (i + level) % len(options)
            options = options[shift:] + options[:shift]
            correct = (correct - shift) % len(options)
            question = f"Из какого материала взят этот фрагмент? «{fact[:180]}…»"
            image_url = None
            explanation = f"Фрагмент найден в источнике «{correct_label}». Откройте ссылку и проверьте контекст."
        elif mechanic == "image":
            if not image_sources:
                options = ["Медиа отсутствует", "Нужна иллюстрация из источника"]
                correct = 0
                question = "Для этого вопроса пока нет изображения. Добавьте иллюстрацию из проверенного источника."
                image_url = None
                explanation = "Вопрос заблокирован для публикации, пока редактор не добавит и не проверит изображение."
            else:
                image_source = image_sources[i % len(image_sources)]
                source_index = sources.index(image_source)
                source = image_source
                labels = list(dict.fromkeys(str(s.get("title", "Источник")) for s in sources))[:5]
                correct_label = str(source.get("title", "Источник"))
                if correct_label not in labels:
                    labels[-1:] = [correct_label]
                options = labels
                correct = options.index(correct_label)
                shift = (i + level) % len(options)
                options = options[shift:] + options[:shift]
                correct = (correct - shift) % len(options)
                question = "Из какого материала взята эта иллюстрация?"
                image_url = source.get("image")
                explanation = "Изображение получено из указанного источника. Редактор должен проверить, что оно соответствует материалу."
        else:
            # Extractive multiple-choice: one correct source-backed excerpt and distractors
            # from other passages. The answer position rotates to prevent position bias.
            candidates = [text[:220] for idx, (_, text) in enumerate(ordered) if text[:220] != fact[:220]]
            options = [fact[:220]] + candidates[:3]
            if len(options) < 2:
                raise HTTPException(status_code=422, detail="Недостаточно разных фрагментов для вариантов ответа.")
            correct = 0
            shift = (i + level) % len(options)
            options = options[shift:] + options[:shift]
            correct = (correct - shift) % len(options)
            image_url = None
            question = (f"Быстрый раунд: какой фрагмент подтверждается материалом «{source.get('title', 'Источник')}»?"
                        if mechanic == "rapid" else f"Какой фрагмент содержится в материале «{source.get('title', 'Источник')}»?")
            explanation = f"Правильный фрагмент взят из «{source.get('title', 'Источник')}». Остальные варианты извлечены из других фрагментов найденных материалов."

        questions.append({
            "id": str(uuid.uuid4()), "question": question, "options": options,
            "correct_index": correct, "explanation": explanation, "source_index": source_index,
            "source_url": source.get("url"), "source_title": source.get("title"),
            "evidence_excerpt": fact,
            "image": image_url, "difficulty": level, "verified": False, "mechanic": mechanic,
            "media_required": media_required, "media_available": bool(image_url),
        })
    return questions


@app.get("/api/health")
def health():
    return {"status": "ok", "version": APP_VERSION}


@app.post("/api/topics/search")
async def topics_search(body: TopicIn):
    sources, popularity, reason = await search_topic(body.query)
    topic_id = str(uuid.uuid4())
    with db() as con:
        con.execute("INSERT INTO topics VALUES(?,?,?,?,?,?)", (
            topic_id, body.query, popularity, reason, json.dumps(sources, ensure_ascii=False), utc_now()
        ))
    return {"id": topic_id, "title": body.query, "popularity": popularity,
            "popularity_reason": reason, "sources": sources}


@app.get("/api/topics")
def topics_list():
    with db() as con:
        rows = con.execute("SELECT * FROM topics ORDER BY created_at DESC").fetchall()
    return [{**dict(row), "sources": json.loads(row["sources"])} for row in rows]


@app.post("/api/topics/{topic_id}/generate")
def generate(topic_id: str):
    with db() as con:
        topic = con.execute("SELECT * FROM topics WHERE id=?", (topic_id,)).fetchone()
        if not topic:
            raise HTTPException(status_code=404, detail="Тема не найдена")
        sources = json.loads(topic["sources"])
        level = con.execute("SELECT level FROM adaptation WHERE id=1").fetchone()["level"]
        specs = [("Быстрый раунд", "rapid"), ("Проверь факты", "true_false"),
                 ("Угадай по изображению", "image"), ("Внимательный читатель", "source"),
                 ("Викторина по теме", "choice")]
        quizzes = []
        for title, mechanic in specs:
            questions = build_quiz(topic["title"], sources, title, mechanic, level)
            quiz_id = str(uuid.uuid4())
            now = utc_now()
            con.execute("INSERT INTO quizzes(id,topic_id,title,mechanic,status,questions,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                        (quiz_id, topic_id, title, mechanic, "draft", json.dumps(questions, ensure_ascii=False), now, now))
            quizzes.append({"id": quiz_id, "title": title, "mechanic": mechanic,
                            "status": "draft", "questions": questions})
    return {"quizzes": quizzes, "adaptation": {"level": level, "reason": "Уровень применяется при создании следующего набора."}}


@app.get("/api/quizzes")
def quizzes_list():
    with db() as con:
        rows = con.execute("SELECT q.*, t.title AS topic FROM quizzes q JOIN topics t ON t.id=q.topic_id ORDER BY q.created_at DESC").fetchall()
    return [{**dict(row), "questions": json.loads(row["questions"])} for row in rows]


def _quiz_payload(quiz_id: str) -> dict[str, Any]:
    with db() as con:
        row = con.execute("SELECT q.*,t.title AS topic,t.sources FROM quizzes q JOIN topics t ON t.id=q.topic_id WHERE q.id=?", (quiz_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Опросник не найден")
    data = dict(row)
    data["questions"] = json.loads(data["questions"])
    data["sources"] = json.loads(data["sources"])
    return data


@app.get("/api/quizzes/{quiz_id}")
def quiz_get(quiz_id: str):
    """Player-safe representation: never disclose answer keys to the browser."""
    data = _quiz_payload(quiz_id)
    for question in data["questions"]:
        question.pop("correct_index", None)
        question.pop("verified", None)
    return data


@app.get("/api/quizzes/{quiz_id}/editor")
def quiz_editor_get(quiz_id: str):
    """Editor representation includes answer keys; in production protect with auth/RBAC."""
    return _quiz_payload(quiz_id)


@app.get("/api/quizzes/{quiz_id}/play")
def quiz_play_get(quiz_id: str):
    """Explicit player payload with no answer key or editorial verification flag."""
    data = _quiz_payload(quiz_id)
    for question in data["questions"]:
        question.pop("correct_index", None)
        question.pop("verified", None)
    return data


@app.get("/api/quizzes/{quiz_id}/questions/{question_id}/revisions")
def question_revisions(quiz_id: str, question_id: str):
    with db() as con:
        exists = con.execute("SELECT 1 FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="Опросник не найден")
        rows = con.execute(
            "SELECT revision, snapshot, changed_at FROM question_revisions WHERE quiz_id=? AND question_id=? ORDER BY revision DESC",
            (quiz_id, question_id),
        ).fetchall()
    return [{**dict(row), "snapshot": json.loads(row["snapshot"])} for row in rows]


@app.put("/api/quizzes/{quiz_id}/questions/{question_id}")
def update_question(quiz_id: str, question_id: str, body: QuestionUpdate):
    with db() as con:
        row = con.execute("SELECT questions FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Опросник не найден")
        questions = json.loads(row["questions"])
        target = next((q for q in questions if q["id"] == question_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="Вопрос не найден")
        current_revision = con.execute(
            "SELECT COALESCE(MAX(revision), 0) AS revision FROM question_revisions WHERE quiz_id=? AND question_id=?",
            (quiz_id, question_id),
        ).fetchone()["revision"]
        con.execute(
            "INSERT INTO question_revisions(id,quiz_id,question_id,revision,snapshot,changed_at) VALUES(?,?,?,?,?,?)",
            (str(uuid.uuid4()), quiz_id, question_id, current_revision + 1,
             json.dumps(target, ensure_ascii=False), utc_now()),
        )
        target.update({"question": body.question, "options": body.options,
                       "correct_index": body.correct_index, "explanation": body.explanation,
                       "verified": body.verified})
        con.execute("UPDATE quizzes SET questions=?,status='draft',updated_at=? WHERE id=?",
                    (json.dumps(questions, ensure_ascii=False), utc_now(), quiz_id))
    return {"saved": True, "questions": questions, "verified": body.verified, "status": "draft"}


@app.post("/api/quizzes/{quiz_id}/publish-ready")
def publish_ready(quiz_id: str):
    with db() as con:
        row = con.execute("SELECT questions FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Опросник не найден")
        questions = json.loads(row["questions"])
        invalid = [
            q["id"] for q in questions
            if (not q.get("verified") or not q.get("source_url")
                or (q.get("media_required") and not q.get("image")))
        ]
        if invalid:
            raise HTTPException(status_code=409, detail={"message": "Проверьте факты и источники каждого вопроса.", "question_ids": invalid})
        con.execute("UPDATE quizzes SET status='ready',updated_at=? WHERE id=?", (utc_now(), quiz_id))
    return {"status": "ready"}


@app.post("/api/quizzes/{quiz_id}/attempt")
def create_attempt(quiz_id: str, body: AnswerIn):
    with db() as con:
        row = con.execute("SELECT questions FROM quizzes WHERE id=?", (quiz_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Опросник не найден")
        questions = json.loads(row["questions"])
        by_id = {q["id"]: q for q in questions}
        submitted = {answer.question_id: answer.answer_index for answer in body.answers}
        unknown = set(submitted) - set(by_id)
        if unknown:
            raise HTTPException(status_code=422, detail="Ответ содержит неизвестный вопрос")
        if set(submitted) != set(by_id):
            raise HTTPException(status_code=422, detail="Ответьте на все вопросы перед завершением")
        for question_id, index in submitted.items():
            if index >= len(by_id[question_id]["options"]):
                raise HTTPException(status_code=422, detail="Индекс ответа не соответствует вариантам вопроса")
        score = sum(submitted[q["id"]] == q["correct_index"] for q in questions)
        total = len(questions)
        attempt_id = str(uuid.uuid4())
        previous = con.execute("SELECT * FROM adaptation WHERE id=1").fetchone()
        streak = previous["correct_streak"] + 1 if score >= max(1, total - 1) else 0
        if streak >= 2:
            level = min(5, previous["level"] + 1)
            streak = 0
            reason = "Два сильных результата подряд: сложность следующего набора повышена."
        elif score <= total // 3:
            level = max(1, previous["level"] - 1)
            reason = "Результат ниже порога: сложность следующего набора снижена."
        else:
            level = previous["level"]
            reason = "Результат в целевом диапазоне: уровень сохранён."
        answers_json = json.dumps([{"question_id": qid, "answer_index": idx} for qid, idx in submitted.items()])
        con.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?)", (attempt_id, quiz_id, score, total, answers_json, utc_now()))
        con.execute("UPDATE adaptation SET level=?,correct_streak=?,total_answered=?,correct_answered=? WHERE id=1",
                    (level, streak, previous["total_answered"] + total, previous["correct_answered"] + score))
    return {"attempt_id": attempt_id, "score": score, "total": total,
            "percent": round(score / total * 100) if total else 0,
            "answered": total, "adaptation": {"level": level, "previous_level": previous["level"],
            "correct_streak": streak, "reason": reason}}


@app.post("/api/adaptation/reset")
def reset_adaptation():
    """Restore the adaptive engine to its documented initial state.

    Attempt history is intentionally retained for audit; only adaptive
    parameters and their accumulated counters are reset.
    """
    with db() as con:
        con.execute(
            "UPDATE adaptation SET level=2, correct_streak=0, total_answered=0, correct_answered=0 WHERE id=1"
        )
        row = con.execute("SELECT * FROM adaptation WHERE id=1").fetchone()
        attempts = con.execute("SELECT COUNT(*) AS count FROM attempts").fetchone()["count"]
    data = dict(row)
    data["attempts"] = attempts
    data["level_label"] = ["", "Лёгкая", "Обычная", "Средняя", "Сложная", "Экспертная"][data["level"]]
    data["accuracy"] = 0
    data["reset"] = True
    return data


@app.get("/api/adaptation")
def adaptation():
    with db() as con:
        row = con.execute("SELECT * FROM adaptation WHERE id=1").fetchone()
        attempts = con.execute("SELECT COUNT(*) AS count FROM attempts").fetchone()["count"]
    data = dict(row)
    data["attempts"] = attempts
    data["level_label"] = ["", "Лёгкая", "Обычная", "Средняя", "Сложная", "Экспертная"][data["level"]]
    data["accuracy"] = round(data["correct_answered"] / data["total_answered"] * 100) if data["total_answered"] else 0
    return data
