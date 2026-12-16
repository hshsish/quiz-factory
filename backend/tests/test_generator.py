import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.main import build_quiz

SOURCES = [
 {"title":"Материал A", "url":"https://example.org/a", "text":"Планета Земля обращается вокруг Солнца за один год. Луна является естественным спутником Земли и обращается вокруг нашей планеты."},
 {"title":"Материал B", "url":"https://example.org/b", "text":"Марс известен как Красная планета из-за оксида железа на поверхности. Юпитер является крупнейшей планетой Солнечной системы."},
]

def test_all_five_mechanics_create_five_linked_questions():
    mechanics = ["rapid", "true_false", "image", "source", "choice"]
    for mechanic in mechanics:
        questions = build_quiz("Космос", SOURCES, mechanic, mechanic, 2)
        assert len(questions) == 5
        assert len({q["id"] for q in questions}) == 5
        for q in questions:
            assert q["source_url"] in {s["url"] for s in SOURCES}
            assert q["source_title"]
            assert 0 <= q["correct_index"] < len(q["options"])
            assert len(q["options"]) >= 2
            assert q["verified"] is False

def test_true_false_has_two_options():
    questions = build_quiz("Космос", SOURCES, "Проверь факты", "true_false", 1)
    assert all(set(q["options"]) == {"Верно", "Неверно"} for q in questions)
    answers = {q["options"][q["correct_index"]] for q in questions}
    assert answers == {"Верно", "Неверно"}

def test_attempt_updates_adaptation_and_persists(tmp_path, monkeypatch):
    import json, sqlite3
    from fastapi.testclient import TestClient
    from app import main

    test_db = tmp_path / "test.sqlite3"
    monkeypatch.setattr(main, "DB", test_db)
    main.init_db()
    with main.db() as con:
        con.execute(
            "INSERT INTO topics VALUES(?,?,?,?,?,?)",
            ("topic-1", "Космос", None, "Нет данных", json.dumps(SOURCES, ensure_ascii=False), "2026-01-01T00:00:00+00:00"),
        )
    client = TestClient(main.app)
    generated = client.post("/api/topics/topic-1/generate")
    assert generated.status_code == 200
    quizzes = generated.json()["quizzes"]
    assert len(quizzes) == 5
    quiz = quizzes[0]
    answers = [
        {"question_id": q["id"], "answer_index": q["correct_index"]}
        for q in quiz["questions"]
    ]
    result = client.post(f"/api/quizzes/{quiz['id']}/attempt", json={"answers": answers})
    assert result.status_code == 200
    assert result.json()["score"] == 5
    assert result.json()["total"] == 5
    adaptation = client.get("/api/adaptation")
    assert adaptation.status_code == 200
    assert adaptation.json()["total_answered"] == 5

def test_image_mechanic_uses_image_and_source_title_choices():
    sources = [
        {"title": "Материал с иллюстрацией", "url": "https://example.org/image", "text": "Космический телескоп наблюдает далёкие галактики и помогает учёным изучать раннюю Вселенную.", "image": "https://example.org/space.jpg"},
        {"title": "Другой материал", "url": "https://example.org/other", "text": "Планеты вращаются вокруг звёзд и образуют планетные системы."},
    ]
    questions = build_quiz("Космос", sources, "Изображение", "image", 2)
    image_questions = [q for q in questions if q["image"]]
    assert image_questions
    for question in image_questions:
        assert question["image"] == "https://example.org/space.jpg"
        assert question["options"][question["correct_index"]] == "Материал с иллюстрацией"

def test_image_questions_without_media_are_not_publishable(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setattr(main, "DB", tmp_path / "image.sqlite3")
    main.init_db()
    sources = [{"title": "Без картинки", "url": "https://example.org/a",
                "text": "Космический аппарат исследует дальние области Солнечной системы и передаёт научные данные на Землю. Учёные используют полученные измерения для изучения планет, астероидов и межпланетной среды."}]
    with main.db() as con:
        con.execute("INSERT INTO topics VALUES(?,?,?,?,?,?)", (
            "t-image", "Космос", None, "Нет данных", json.dumps(sources), "2026-01-01T00:00:00Z"))
    client = TestClient(main.app)
    generated = client.post("/api/topics/t-image/generate").json()
    image_quiz = next(q for q in generated["quizzes"] if q["mechanic"] == "image")
    assert all(q["media_required"] and not q["media_available"] for q in image_quiz["questions"])
    for q in image_quiz["questions"]:
        q["verified"] = True
        client.put(f"/api/quizzes/{image_quiz['id']}/questions/{q['id']}", json={
            "question": q["question"], "options": q["options"],
            "correct_index": q["correct_index"], "explanation": q["explanation"], "verified": True
        })
    response = client.post(f"/api/quizzes/{image_quiz['id']}/publish-ready")
    assert response.status_code == 409


def test_publish_requires_editor_verification(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setattr(main, "DB", tmp_path / "publish.sqlite3")
    main.init_db()
    with main.db() as con:
        con.execute("INSERT INTO topics VALUES(?,?,?,?,?,?)", (
            "t-pub", "Космос", None, "Нет данных", json.dumps(SOURCES), "2026-01-01T00:00:00Z"))
    client = TestClient(main.app)
    generated = client.post("/api/topics/t-pub/generate").json()
    quiz = generated["quizzes"][0]
    response = client.post(f"/api/quizzes/{quiz['id']}/publish-ready")
    assert response.status_code == 409


def test_multiple_choice_rotates_correct_answer_position():
    questions = build_quiz("Космос", SOURCES, "Викторина", "choice", 2)
    positions = {q["correct_index"] for q in questions}
    assert len(positions) > 1


def test_true_false_contains_true_and_false_source_attributions():
    questions = build_quiz("Космос", SOURCES, "Проверь факты", "true_false", 2)
    answers = [q["options"][q["correct_index"]] for q in questions]
    assert "Верно" in answers and "Неверно" in answers

def test_player_payload_never_exposes_answer_key_and_editor_revisions_are_audited(tmp_path, monkeypatch):
    import json
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setattr(main, "DB", tmp_path / "audit.sqlite3")
    main.init_db()
    with main.db() as con:
        con.execute("INSERT INTO topics VALUES(?,?,?,?,?,?)", (
            "t-audit", "Космос", None, "Нет данных", json.dumps(SOURCES), "2026-01-01T00:00:00Z"))
    client = TestClient(main.app)
    generated = client.post("/api/topics/t-audit/generate").json()
    quiz = generated["quizzes"][0]
    q = quiz["questions"][0]

    player = client.get(f"/api/quizzes/{quiz['id']}/play")
    assert player.status_code == 200
    assert "correct_index" not in player.json()["questions"][0]

    editor = client.get(f"/api/quizzes/{quiz['id']}/editor")
    assert editor.status_code == 200
    assert "correct_index" in editor.json()["questions"][0]
    payload = editor.json()["questions"][0]
    payload["question"] = payload["question"] + " (уточнено)"
    saved = client.put(f"/api/quizzes/{quiz['id']}/questions/{q['id']}", json={
        "question": payload["question"], "options": payload["options"],
        "correct_index": payload["correct_index"], "explanation": payload["explanation"],
        "verified": False,
    })
    assert saved.status_code == 200
    revisions = client.get(f"/api/quizzes/{quiz['id']}/questions/{q['id']}/revisions")
    assert revisions.status_code == 200
    assert len(revisions.json()) == 1
    assert "evidence_excerpt" in revisions.json()[0]["snapshot"]


def test_adaptation_reset_restores_initial_parameters_and_keeps_attempt_history(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main

    monkeypatch.setattr(main, "DB", tmp_path / "reset.sqlite3")
    main.init_db()
    with main.db() as con:
        con.execute("UPDATE adaptation SET level=5, correct_streak=1, total_answered=12, correct_answered=10 WHERE id=1")
        con.execute("INSERT INTO topics VALUES(?,?,?,?,?,?)", (
            "t-reset", "Космос", None, "Нет данных", "[]", "2026-01-01T00:00:00Z"))
        con.execute("INSERT INTO quizzes VALUES(?,?,?,?,?,?,?,?)", (
            "q-reset", "t-reset", "Тест", "choice", "draft", "[]", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))
        con.execute("INSERT INTO attempts VALUES(?,?,?,?,?,?)", (
            "a-reset", "q-reset", 1, 1, "[]", "2026-01-01T00:00:00Z"))

    client = TestClient(main.app)
    response = client.post("/api/adaptation/reset")
    assert response.status_code == 200
    data = response.json()
    assert data["level"] == 2
    assert data["correct_streak"] == 0
    assert data["total_answered"] == 0
    assert data["correct_answered"] == 0
    assert data["attempts"] == 1
    assert data["reset"] is True
    assert client.get("/api/adaptation").json()["level"] == 2
