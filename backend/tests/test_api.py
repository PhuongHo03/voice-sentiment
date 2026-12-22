"""The backend's rules, checked through its HTTP API."""
import json
import os
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.models.models import AnalysisJobModel
from app.services import admin_service, job_recovery_service

WAV = ("cuoc-goi.wav", bytes(range(256)) * 8, "audio/wav")


def send_text(world, person, text="Khách hỏi giá, nhân viên báo giá."):
    return world.client.post("/api/analysis/text", json={"text": text}, headers=person.headers)


def job_in_db(world, job_id):
    with world.db() as db:
        return db.get(AnalysisJobModel, job_id)


# Accounts

def test_new_account_waits_for_an_admin(world):
    account = {"username": "moi", "email": "moi@example.com", "password": "mat-khau-thu"}
    created = world.client.post("/api/auth/register", json=account)
    assert created.status_code == 201
    assert (created.json()["is_active"], created.json()["role_id"]) == (False, "employee")
    assert "password" not in created.text
    assert world.client.post("/api/auth/login", json=account).status_code == 403


def test_register_refuses_a_name_or_email_in_use(world, people):
    taken_name = {"username": "lan", "email": "khac@example.com", "password": "mat-khau-thu"}
    taken_email = {"username": "khac", "email": "lan@example.com", "password": "mat-khau-thu"}
    assert world.client.post("/api/auth/register", json=taken_name).status_code == 400
    assert world.client.post("/api/auth/register", json=taken_email).status_code == 400


def test_register_ignores_a_requested_role(world):
    account = {"username": "gian", "email": "gian@example.com", "password": "mat-khau-thu", "role_id": "admin", "is_active": True}
    created = world.client.post("/api/auth/register", json=account).json()
    assert (created["role_id"], created["is_active"]) == ("employee", False)


def test_login_says_the_same_for_a_wrong_password_and_an_unknown_email(world, people):
    wrong = world.client.post("/api/auth/login", json={"email": "lan@example.com", "password": "sai"})
    unknown = world.client.post("/api/auth/login", json={"email": "khong-co@example.com", "password": "sai"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()


def test_me_needs_a_valid_token_of_an_active_account(world, people):
    assert world.client.get("/api/auth/me", headers=people.lan.headers).json()["username"] == "lan"
    assert world.client.get("/api/auth/me").status_code in (401, 403)
    assert world.client.get("/api/auth/me", headers={"Authorization": "Bearer sai"}).status_code == 401
    world.client.patch(f"/api/admin/users/{people.lan.id}/status", json={"is_active": False}, headers=people.sep.headers)
    assert world.client.get("/api/auth/me", headers=people.lan.headers).status_code == 400


# Submitting work

def test_text_job_is_saved_queued_and_readable(world, people):
    accepted = send_text(world, people.lan).json()
    assert accepted["status"] == "pending"
    queued = json.loads(world.broker.queues["analysis.jobs"][0])
    assert queued == {"job_id": accepted["job_id"], "input_type": "text", "text": "Khách hỏi giá, nhân viên báo giá.", "owner_id": people.lan.id}
    assert world.client.get(f"/api/analysis/{accepted['job_id']}", headers=people.lan.headers).json()["status"] == "pending"


def test_audio_job_stores_the_file_under_its_owner(world, people):
    accepted = world.client.post("/api/analysis/audio", files={"file": WAV}, headers=people.lan.headers).json()
    job = job_in_db(world, accepted["job_id"])
    assert job.audio_object_key.startswith(f"uploads/{people.lan.id}/")
    assert world.store.objects[job.audio_object_key] == WAV[1]


@pytest.mark.parametrize("path", ["/api/analysis/audio", "/api/files/upload"])
def test_other_file_types_are_refused(world, people, path):
    bad = {"file": ("virus.exe", b"MZ", "application/octet-stream")}
    assert world.client.post(path, files=bad, headers=people.lan.headers).status_code == 400
    assert world.store.objects == {}


def test_empty_text_is_refused(world, people):
    assert send_text(world, people.lan, "").status_code == 422


def test_job_the_queue_refused_can_be_retried(world, people):
    world.broker.down = True
    assert send_text(world, people.lan).status_code == 503
    job_id = world.client.get("/api/analysis", headers=people.lan.headers).json()["sessions"][0]["job_id"]
    assert job_in_db(world, job_id).status == "failed"
    assert world.client.post(f"/api/analysis/{job_id}/retry", headers=people.lan.headers).status_code == 503

    world.broker.down = False
    assert world.client.post(f"/api/analysis/{job_id}/retry", headers=people.lan.headers).json()["status"] == "pending"
    assert json.loads(world.broker.queues["analysis.jobs"][0])["job_id"] == job_id


def test_existing_file_can_be_analysed_only_by_its_owner(world, people):
    key = world.client.post("/api/files/upload", files={"file": WAV}, headers=people.lan.headers).json()["object_key"]
    body = {"object_key": key, "name": "Gọi lại"}
    assert world.client.post("/api/analysis/audio-from-key", json=body, headers=people.minh.headers).status_code == 403
    accepted = world.client.post("/api/analysis/audio-from-key", json=body, headers=people.lan.headers).json()
    assert job_in_db(world, accepted["job_id"]).name == "Gọi lại"


# Reading, changing and removing work

def test_no_one_reaches_another_persons_job(world, people):
    job_id = send_text(world, people.lan).json()["job_id"]
    other = people.minh.headers
    assert world.client.get(f"/api/analysis/{job_id}", headers=other).status_code == 403
    assert world.client.patch(f"/api/analysis/{job_id}", json={"name": "x"}, headers=other).status_code == 403
    assert world.client.post(f"/api/analysis/{job_id}/retry", headers=other).status_code == 403
    assert world.client.delete(f"/api/analysis/{job_id}", headers=other).status_code == 403
    assert world.client.get("/api/analysis", headers=other).json()["total"] == 0
    assert world.client.get("/api/analysis/khong-co", headers=other).status_code == 404


def test_result_rename_and_delete(world, people, finish):
    job_id = send_text(world, people.lan).json()["job_id"]
    finish(job_id)
    shown = world.client.get(f"/api/analysis/{job_id}", headers=people.lan.headers).json()
    assert (shown["status"], shown["result"]["sentiment"], shown["result"]["agent_score"]) == ("completed", "positive", 80)
    renamed = world.client.patch(f"/api/analysis/{job_id}", json={"name": "Khách cũ"}, headers=people.lan.headers).json()
    assert renamed["name"] == "Khách cũ"
    assert world.client.delete(f"/api/analysis/{job_id}", headers=people.lan.headers).status_code == 200
    assert world.client.get(f"/api/analysis/{job_id}", headers=people.lan.headers).status_code == 404


def test_list_is_newest_first_and_paged(world, people):
    for n in range(3):
        job_id = send_text(world, people.lan, f"cuộc {n}").json()["job_id"]
        with world.db() as db:
            db.get(AnalysisJobModel, job_id).created_at = datetime(2026, 1, 1 + n, tzinfo=timezone.utc)
            db.commit()
    page = world.client.get("/api/analysis?limit=2&offset=1", headers=people.lan.headers).json()
    assert (page["total"], [s["name"] for s in page["sessions"]]) == (3, ["cuộc 1", "cuộc 0"])


@pytest.mark.parametrize("query", ["limit=0", "limit=-1", "limit=100000", "offset=-1"])
def test_list_refuses_pages_out_of_bounds(world, people, query):
    assert world.client.get(f"/api/analysis?{query}", headers=people.lan.headers).status_code == 422


def test_stats_count_only_ones_own_results(world, people, finish):
    for sentiment, confidence, score in (("positive", 0.8, 70), ("negative", 0.6, 90)):
        finish(send_text(world, people.lan).json()["job_id"], sentiment, confidence, score)
    finish(send_text(world, people.minh).json()["job_id"])
    stats = world.client.get("/api/analysis/stats", headers=people.lan.headers).json()
    assert stats["total_jobs"] == 2
    assert stats["sentiment_distribution"] == {"positive": 1, "neutral": 0, "negative": 1}
    assert (stats["average_confidence"], stats["average_agent_score"]) == (0.7, 80.0)
    assert sum(day["count"] for day in stats["weekly_trends"]) == 2
    assert world.client.get("/api/analysis/stats", headers=people.lan.headers).json() == stats  # from the cache


# Retrying and recovering

def set_job(world, job_id, **values):
    with world.db() as db:
        job = db.get(AnalysisJobModel, job_id)
        for name, value in values.items():
            setattr(job, name, value)
        db.commit()


def test_retry_only_when_it_makes_sense(world, people, finish):
    def retry(**state):
        job_id = send_text(world, people.lan).json()["job_id"]
        set_job(world, job_id, **state)
        return world.client.post(f"/api/analysis/{job_id}/retry", headers=people.lan.headers).status_code

    now = datetime.now(timezone.utc)
    assert retry(status="pending") == 400
    assert retry(status="processing", last_heartbeat_at=now) == 409
    assert retry(status="processing", last_heartbeat_at=now - timedelta(hours=1)) == 200
    assert retry(status="failed", attempt_count=1) == 200
    assert retry(status="failed", attempt_count=3) == 400
    done = send_text(world, people.lan).json()["job_id"]
    finish(done)
    assert world.client.post(f"/api/analysis/{done}/retry", headers=people.lan.headers).status_code == 400


def test_recovery_requeues_only_abandoned_jobs(world, people, monkeypatch):
    monkeypatch.setattr(job_recovery_service, "SessionLocal", world.db)
    now = datetime.now(timezone.utc)
    ids = [send_text(world, people.lan, f"cuộc {n}").json()["job_id"] for n in range(4)]
    set_job(world, ids[0], status="processing", last_heartbeat_at=now - timedelta(hours=1), attempt_count=1)
    set_job(world, ids[1], status="processing", last_heartbeat_at=now, attempt_count=1)
    set_job(world, ids[2], status="processing", last_heartbeat_at=now - timedelta(hours=1), attempt_count=3)
    world.broker.queues.clear()
    assert job_recovery_service.run_stuck_job_recovery_once() == 1
    assert [json.loads(m)["job_id"] for m in world.broker.queues["analysis.jobs"]] == [ids[0]]


# Files

def upload(world, person):
    return world.client.post("/api/files/upload", files={"file": WAV}, headers=person.headers).json()["object_key"]


def test_files_are_listed_and_linked_only_for_their_owner(world, people):
    key = upload(world, people.lan)
    assert [f["object_key"] for f in world.client.get("/api/files", headers=people.lan.headers).json()["files"]] == [key]
    assert world.client.get("/api/files", headers=people.minh.headers).json()["total"] == 0
    assert world.client.get("/api/files/url", params={"object_key": key}, headers=people.lan.headers).json()["url"].startswith("http://localhost:9000/")
    assert world.client.get("/api/files/url", params={"object_key": key}, headers=people.minh.headers).status_code == 403


def stream(world, key, token, range_header=None):
    return world.client.get("/api/files/stream", params={"object_key": key, "token": token}, headers={"Range": range_header} if range_header else {})


def test_stream_needs_the_owners_token(world, people):
    key = upload(world, people.lan)
    assert stream(world, key, people.lan.token).content == WAV[1]
    assert stream(world, key, people.minh.token).status_code == 403
    assert stream(world, key, "sai").status_code == 401
    assert world.client.get("/api/files/stream", params={"object_key": key}).status_code == 401
    assert stream(world, f"uploads/{people.lan.id}/khong-co.wav", people.lan.token).status_code == 404


def test_stream_stops_for_a_disabled_account(world, people):
    key = upload(world, people.lan)
    world.client.patch(f"/api/admin/users/{people.lan.id}/status", json={"is_active": False}, headers=people.sep.headers)
    assert stream(world, key, people.lan.token).status_code == 401


@pytest.mark.parametrize("asked, start, stop", [
    ("bytes=0-99", 0, 100), ("bytes=2000-", 2000, 2048), ("bytes=2000-9999", 2000, 2048), ("bytes=-48", 2000, 2048), ("bytes=-9999", 0, 2048),
])
def test_stream_sends_the_range_asked_for(world, people, asked, start, stop):
    answer = stream(world, upload(world, people.lan), people.lan.token, asked)
    assert (answer.status_code, answer.content) == (206, WAV[1][start:stop])
    assert answer.headers["content-range"] == f"bytes {start}-{stop - 1}/2048"


@pytest.mark.parametrize("asked, status", [("bytes=2048-", 416), ("bytes=10-5", 200), ("bytes=a-b", 200), ("bytes=-", 200)])
def test_stream_handles_ranges_it_cannot_send(world, people, asked, status):
    answer = stream(world, upload(world, people.lan), people.lan.token, asked)
    assert answer.status_code == status
    if status == 200:
        assert answer.content == WAV[1]


def test_file_in_use_cannot_be_deleted(world, people):
    job_id = world.client.post("/api/analysis/audio", files={"file": WAV}, headers=people.lan.headers).json()["job_id"]
    key = job_in_db(world, job_id).audio_object_key
    delete = lambda who: world.client.delete("/api/files", params={"object_key": key}, headers=who.headers).status_code
    assert delete(people.minh) == 403
    assert delete(people.lan) == 409
    set_job(world, job_id, status="failed")
    assert delete(people.lan) == 409
    world.client.delete(f"/api/analysis/{job_id}", headers=people.lan.headers)
    assert delete(people.lan) == 200
    assert key not in world.store.objects


# Admin

def test_admin_pages_are_closed_to_employees(world, people):
    for path in ("employees", "users", "metrics", "logs/llm-worker", f"employees/{people.lan.id}/stats", f"employees/{people.lan.id}/sessions"):
        assert world.client.get(f"/api/admin/{path}", headers=people.lan.headers).status_code == 403
    assert world.client.patch(f"/api/admin/users/{people.lan.id}/role", json={"role_id": "admin"}, headers=people.lan.headers).status_code == 403


def test_admin_sees_each_employees_work(world, people, finish):
    job_id = send_text(world, people.lan).json()["job_id"]
    finish(job_id, score=75)
    admin = people.sep.headers
    lan = next(e for e in world.client.get("/api/admin/employees", headers=admin).json()["employees"] if e["username"] == "lan")
    assert (lan["total_jobs"], lan["average_score"], lan["sentiment_distribution"]["positive"]) == (1, 75.0, 1)
    assert world.client.get(f"/api/admin/employees/{people.lan.id}/stats", headers=admin).json()["total_jobs"] == 1
    assert world.client.get(f"/api/admin/employees/{people.lan.id}/sessions", headers=admin).json()["sessions"][0]["agent_score"] == 75
    detail = f"/api/admin/employees/{{}}/sessions/{job_id}"
    assert world.client.get(detail.format(people.lan.id), headers=admin).json()["result"]["agent_score"] == 75
    assert world.client.get(detail.format(people.minh.id), headers=admin).status_code == 404
    assert world.client.get("/api/admin/employees/khong-co/stats", headers=admin).status_code == 404
    assert {u["username"] for u in world.client.get("/api/admin/users", headers=admin).json()["users"]} == {"lan", "minh", "sep"}


def test_admin_changes_roles_but_not_their_own(world, people):
    change = lambda who, role: world.client.patch(f"/api/admin/users/{who}/role", json={"role_id": role}, headers=people.sep.headers)
    assert change(people.lan.id, "admin").json()["user"]["role_id"] == "admin"
    assert change(people.lan.id, "vua").status_code == 400
    assert change("khong-co", "admin").status_code == 404
    assert change(people.sep.id, "employee").status_code == 400
    off = {"is_active": False}
    assert world.client.patch(f"/api/admin/users/{people.sep.id}/status", json=off, headers=people.sep.headers).status_code == 400
    assert world.client.patch("/api/admin/users/khong-co/status", json=off, headers=people.sep.headers).status_code == 404


def prometheus(values):
    def answer(request):
        query = request.url.params["query"]
        if query.startswith("up{"):
            result = [{"metric": {"job": job}, "value": [0, value]} for job, value in values["up"].items()]
        else:
            result = next(([{"metric": {}, "value": [0, v]}] for part, v in values.items() if part != "up" and part in query), [])
        return httpx.Response(200, json={"status": "success", "data": {"result": result}})
    return httpx.MockTransport(answer)


def test_metrics_page_names_the_services_that_are_down(world, people, monkeypatch):
    up = {job: "1" for job in ("backend", "voice-worker", "llm-worker", "postgres", "redis", "rabbitmq", "nginx")} | {"minio": "0"}
    real = httpx.Client
    transport = prometheus({"up": up, "probe_success": "99.95", "histogram_quantile": "0.25", "pg_database_size_bytes": "5242880", "cert_expiry": "432000"})
    monkeypatch.setattr(admin_service.httpx, "Client", lambda: real(transport=transport))
    metrics = world.client.get("/api/admin/metrics", headers=people.sep.headers).json()
    cards = {card["label"]: card for card in metrics["cards"]}
    assert (cards["Targets online"]["value"], cards["Targets online"]["status"]) == ("8/9", "error")
    assert [alert["message"] for alert in metrics["alerts"]] == ["Dịch vụ minio đã mất kết nối!"]
    assert (cards["API P95"]["value"], cards["Postgres size"]["value"], cards["HTTP Availability"]["status"]) == ("250ms", "5.0 MB", "ok")
    assert (cards["SSL Certificate"]["value"], cards["SSL Certificate"]["status"]) == ("5 ngày", "error")


def test_metrics_page_survives_without_prometheus(world, people, monkeypatch):
    def refuse(request):
        raise httpx.ConnectError("refused")
    real = httpx.Client
    monkeypatch.setattr(admin_service.httpx, "Client", lambda: real(transport=httpx.MockTransport(refuse)))
    metrics = world.client.get("/api/admin/metrics", headers=people.sep.headers).json()
    assert not any(service["up"] for service in metrics["serviceHealth"])


def test_worker_logs_show_the_last_lines_of_known_workers(world, people, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    real_exists = os.path.exists
    monkeypatch.setattr(os.path, "exists", lambda path: not str(path).startswith("/app/logs") and real_exists(path))
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "llm-worker.log").write_text("một\nhai\nba\n", encoding="utf-8")
    admin = people.sep.headers
    assert world.client.get("/api/admin/logs/llm-worker?lines=2", headers=admin).json()["logs"] == "hai\nba\n"
    assert "does not exist" in world.client.get("/api/admin/logs/voice-worker", headers=admin).json()["logs"]
    assert world.client.get("/api/admin/logs/passwd", headers=admin).status_code == 400


def test_health_and_metrics_answer(world):
    assert world.client.get("/health").status_code == 200
    assert "voice_sentiment_http_requests_total" in world.client.get("/metrics").text
