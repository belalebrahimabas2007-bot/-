import os
import secrets
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

_import_db = tempfile.TemporaryDirectory()
with mock.patch.dict(os.environ, {
    "DATABASE_URL": "",
    "ENGAZ_DB_PATH": str(Path(_import_db.name) / "import.sqlite3"),
    "ENGAZ_ADMIN_USERNAME": "",
    "ENGAZ_ADMIN_PASSWORD": "",
}):
    from server import main


class ApiTests(unittest.TestCase):
    def setUp(self):
        database = self.enterContext(tempfile.TemporaryDirectory())
        engine = main.create_engine("sqlite:///" + str(Path(database) / "test.sqlite3"))
        self.addCleanup(engine.dispose)
        self.enterContext(mock.patch.object(main, "engine", engine))
        main.metadata.create_all(engine)
        with engine.begin() as connection:
            connection.execute(main.insert(main.academic_years).values(label="2026-2027", active=1))
        main.apply_initial_subscription_price()
        with mock.patch.dict(os.environ, {
            "ENGAZ_ADMIN_USERNAME": "testadmin",
            "ENGAZ_ADMIN_PASSWORD": "test-password-at-least-12",
        }):
            main.admin_seed()
        self.client = self.enterContext(TestClient(main.app))

    def login(self, username, password):
        r = self.client.post("/api/login", json={"username": username, "password": password, "grade": "ninth"})
        self.assertEqual(r.status_code, 200, r.text)
        return {"Authorization": "Bearer " + r.json()["token"]}

    def test_notification_history_pagination(self):
        phone = f"+96399{uuid.uuid4().int % 10000000:07d}"
        password = secrets.token_urlsafe(18)
        response = self.client.post("/api/register", json={
            "phone": phone, "password": password, "grade": "ninth",
            "full_name": "طالب تجريبي", "governorate": "دمشق",
            "birth_year": 2009, "gender": "male",
        })
        self.assertEqual(response.status_code, 200)
        student = self.login(phone, password)
        with main.engine.begin() as connection:
            user_id = connection.execute(main.select(main.users.c.id).where(
                main.users.c.role == "student")).scalar_one()
            for index in range(205):
                main.push_notice(connection, user_id, f"Notice {index}", "Local test")
        ids = []
        cursor = None
        while True:
            path = "/api/notifications?limit=50"
            if cursor is not None:
                path += f"&before_id={cursor}"
            page = self.client.get(path, headers=student).json()
            if not page:
                break
            ids.extend(row["id"] for row in page)
            cursor = page[-1]["id"]
        self.assertEqual(len(ids), 205)
        self.assertEqual(ids, sorted(set(ids), reverse=True))
        self.assertEqual(self.client.get("/api/notifications?limit=0", headers=student).status_code, 422)

    def test_student_review_cycle(self):
        username = "+963912345678"
        password = "student-long-password"
        r = self.client.post("/api/register", json={"phone": username, "password": password, "grade": "ninth",
            "full_name": "طالب تجريبي", "governorate": "دمشق", "birth_year": 2009, "gender": "male"})
        self.assertEqual(r.status_code, 200, r.text)
        admin = self.login("testadmin", "test-password-at-least-12")
        self.assertEqual(self.client.post("/api/subjects", json={"title": "رياضيات", "grade": "ninth"}, headers=admin).status_code, 200)
        subjects = self.client.get("/api/subjects", headers=admin).json()
        subject_id = subjects[-1]["id"]
        self.assertEqual(self.client.post("/api/lessons", json={"subject_id": subject_id, "title": "درس تجريبي"}, headers=admin).status_code, 200)
        lesson_id = self.client.get("/api/subjects", headers=admin).json()[-1]["lessons"][-1]["id"]
        student = self.login(username, password)
        self.assertEqual(self.client.get("/api/subjects", headers=student).status_code, 403)
        request = self.client.post("/api/activation/request",
            json={"payment_reference": "test-payment-reference"}, headers=student)
        self.assertEqual(request.status_code, 200, request.text)
        decision = self.client.post(f"/api/admin/activations/{request.json()['request_id']}/decide",
            json={"approve": True}, headers=admin)
        self.assertEqual(decision.status_code, 200, decision.text)
        redeem = self.client.post("/api/activation/redeem",
            json={"code": decision.json()["code"]}, headers=student)
        self.assertEqual(redeem.status_code, 200, redeem.text)
        self.assertEqual(self.client.post("/api/activation/redeem",
            json={"code": decision.json()["code"]}, headers=student).status_code, 400)
        self.assertTrue(self.client.get("/api/activation/status", headers=student).json()["active"])
        plan = self.client.get("/api/plan/today", headers=student)
        self.assertEqual(plan.status_code, 200, plan.text)
        self.assertEqual(plan.json()["new_lessons_per_day"], 3)
        self.assertEqual(plan.json()["estimated_days"], 1)
        self.assertIn(lesson_id, [lesson["id"] for lesson in plan.json()["new_lessons"]])
        self.assertEqual(self.client.post("/api/study-sessions",
            json={"duration_seconds": 300}, headers=student).status_code, 200)
        self.assertEqual(self.client.get("/api/study-sessions/stats",
            headers=student).json()["total_seconds"], 300)
        timed = {"client_id": "42afcc53-5cd1-4a41-aa64-823f06ac33a1",
            "lesson_id": lesson_id, "duration_seconds": 120, "ended_at": main.utcnow().isoformat()}
        for _ in range(2):
            response = self.client.post("/api/study-sessions", json=timed, headers=student)
            self.assertEqual(response.status_code, 200, response.text)
        timing = self.client.get("/api/study-sessions/stats", headers=student).json()
        self.assertEqual(timing["total_seconds"], 420)
        self.assertEqual(timing["by_subject"], {str(subject_id): 120})
        self.assertEqual(len(timing["daily"]), 7)
        self.assertEqual(sum(day["seconds"] for day in timing["daily"]), 420)
        self.assertEqual(self.client.post(f"/api/lessons/{lesson_id}/complete", headers=student).status_code, 200)
        reviews = self.client.get("/api/reviews", headers=student).json()
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["stage"], 1)
        self.assertGreaterEqual(datetime.fromisoformat(reviews[0]["due_at"]) - main.utcnow(),
            timedelta(days=3, minutes=-1))
        plan = self.client.get("/api/plan/today", headers=student).json()
        self.assertNotIn(lesson_id, [lesson["id"] for lesson in plan["new_lessons"]])
        self.assertFalse(plan["reviews"])
        with main.engine.begin() as connection:
            connection.execute(main.update(main.reviews).where(main.reviews.c.lesson_id == lesson_id)
                .values(due_at=main.utcnow()-timedelta(minutes=1)))
        plan = self.client.get("/api/plan/today", headers=student).json()
        self.assertEqual([r["lesson_id"] for r in plan["reviews"]], [lesson_id])
        self.assertEqual(self.client.post(f"/api/reviews/{lesson_id}/1/complete", json={"rating": "أتقنت الدرس"}, headers=student).status_code, 200)
        reviews = self.client.get("/api/reviews", headers=student).json()
        self.assertEqual(len(reviews), 2)
        first = next(row for row in reviews if row["stage"] == 1)
        second = next(row for row in reviews if row["stage"] == 2)
        self.assertEqual(datetime.fromisoformat(second["due_at"]) -
            datetime.fromisoformat(first["completed_at"]), timedelta(days=10))
        self.assertEqual(self.client.post(f"/api/reviews/{lesson_id}/2/complete", json={"rating": "أتقنت الدرس"}, headers=student).status_code, 200)
        self.assertEqual(len(self.client.get("/api/reviews", headers=student).json()), 2)

        # Seed a backlog larger than today's capacity across two subjects.
        with main.engine.begin() as connection:
            user_id = connection.execute(main.select(main.users.c.id).where(
                main.users.c.username == username)).scalar_one()
            year = main.active_year(connection)
            science = connection.execute(main.insert(main.subjects).values(
                grade="ninth", title="العلوم", academic_year_id=year)).inserted_primary_key[0]
            for subject in (subject_id, science):
                for index in range(6):
                    new_id = connection.execute(main.insert(main.lessons).values(
                        subject_id=subject, title=f"درس {index}")).inserted_primary_key[0]
                    if index < 3:
                        connection.execute(main.insert(main.progress).values(
                            user_id=user_id, lesson_id=new_id, completed_at=main.utcnow()))
                        connection.execute(main.insert(main.reviews).values(
                            user_id=user_id, lesson_id=new_id, stage=1,
                            due_at=main.utcnow()-timedelta(days=2-index)))
        plan = self.client.get("/api/plan/today", headers=student).json()
        self.assertEqual((len(plan["new_lessons"]), len(plan["reviews"])), (3, 3))
        self.assertEqual(len({r["subject"] for r in plan["reviews"]}), 2)
        shorter = self.client.get("/api/plan/today?hours=1", headers=student).json()
        self.assertEqual(shorter["new_lessons_per_day"], 1)
        self.assertEqual(shorter["estimated_days"], 6)
        self.assertEqual(plan["new_lessons_per_day"], 3)
        self.assertEqual(plan["estimated_days"], 2)
        self.assertEqual((len(shorter["new_lessons"]), len(shorter["reviews"])), (1, 1))


        self.assertEqual(self.client.post("/api/full-review", json={"days": 3}, headers=student).status_code, 409)
        deferred = plan["reviews"][0]
        path = f"/api/reviews/{deferred['lesson_id']}/{deferred['stage']}/postpone"
        tomorrow = (main.study_day() + timedelta(days=1)).isoformat()
        self.assertEqual(self.client.post(path, json={"due_date": tomorrow}, headers=student).status_code, 200)
        self.assertEqual(self.client.post(path, json={"due_date": tomorrow}, headers=student).status_code, 200)
        current_plan = self.client.get("/api/plan/today", headers=student).json()
        self.assertNotIn(deferred["lesson_id"], [r["lesson_id"] for r in current_plan["reviews"]])
        self.assertEqual(len(current_plan["reviews"]), 3)
        postponed = next(r for r in self.client.get("/api/reviews", headers=student).json()
            if r["lesson_id"] == deferred["lesson_id"])
        self.assertEqual(postponed["original_due_at"], deferred["due_at"])
        self.assertEqual(len(postponed["postponements"]), 1)
        self.assertEqual(datetime.fromisoformat(postponed["due_at"]).astimezone(
            main.STUDY_TIME_ZONE).date().isoformat(), tomorrow)

        for lesson in self.client.get("/api/subjects", headers=student).json():
            for item in lesson["lessons"]:
                if not item["completed"]:
                    self.assertEqual(self.client.post(f"/api/lessons/{item['id']}/complete",
                        headers=student).status_code, 200)
        cycle_response = self.client.post("/api/full-review", json={"days": 4}, headers=student)
        self.assertEqual(cycle_response.status_code, 200, cycle_response.text)
        cycle_id = cycle_response.json()["id"]
        self.assertEqual(self.client.post("/api/full-review", json={"days": 5},
            headers=student).json()["id"], cycle_id)
        cycle = self.client.get("/api/plan/today", headers=student).json()["full_review"]
        for hours, capacity in [(0.5, 1), (1, 1), (3, 3), (12, 12)]:
            estimate = self.client.get(f"/api/plan/today?hours={hours}", headers=student).json()
            self.assertEqual(estimate["new_lessons_per_day"], capacity)
            self.assertEqual(estimate["estimated_days"], 0)
            self.assertTrue(estimate["full_review"]["tasks"])
        self.assertEqual(cycle["total"], 13)
        self.assertGreater(len(cycle["tasks"]), 0)
        task = cycle["tasks"][0]
        before = self.client.get("/api/reviews", headers=student).json()
        complete_url = f"/api/full-review/{cycle_id}/lessons/{task['lesson_id']}/complete"
        self.assertEqual(self.client.post(complete_url, headers=student).status_code, 200)
        self.assertEqual(self.client.post(complete_url, headers=student).status_code, 200)
        self.assertEqual(self.client.get("/api/reviews", headers=student).json(), before)
        updated = self.client.get("/api/plan/today", headers=student).json()["full_review"]
        self.assertEqual(updated["completed"], 1)
        self.assertNotIn(task["lesson_id"], [r["lesson_id"] for r in updated["tasks"]])
        limited = self.client.get("/api/plan/today?hours=1", headers=student).json()["full_review"]
        self.assertFalse(limited["fits_target"])
        self.assertLessEqual(len(limited["tasks"]), len(updated["tasks"]))

if __name__ == "__main__":
    unittest.main()
