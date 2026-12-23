"""A whole backend for tests: the real app over SQLite, with the queue, cache and file store kept in memory."""
import io
import os
from collections import defaultdict
from datetime import datetime, timezone
from types import SimpleNamespace

for key, value in {
    "DATABASE_URL": "postgresql+psycopg://voice:voice@localhost/voice_sentiment",
    "REDIS_URL": "redis://localhost:6379",
    "RABBITMQ_URL": "amqp://guest:guest@localhost:5672",
    "MINIO_ENDPOINT": "localhost:9000",
    "MINIO_ACCESS_KEY": "test",
    "MINIO_SECRET_KEY": "test",
    "JWT_SECRET": "only-for-tests-and-long-enough-for-hs256",
}.items():
    os.environ.setdefault(key, value)

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.configs import cache as cache_module
from app.configs import queue as queue_module
from app.configs import storage as storage_module
from app.configs.session import get_session
from app.main import app
from app.models.models import AnalysisJobModel, AnalysisResultModel, Base, RoleModel
from app.services import auth_service as auth_module
from app.services import file_service as file_module


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(element, compiler, **kw):
    return "JSON"


class MemoryRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def setex(self, key, seconds, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


class MemoryStore:
    """The part of the MinIO client the backend uses."""

    def __init__(self):
        self.objects = {}

    def bucket_exists(self, bucket):
        return True

    def put_object(self, bucket, key, data, length, content_type):
        self.objects[key] = data.read()

    def list_objects(self, bucket, prefix, recursive):
        now = datetime.now(timezone.utc)
        return [SimpleNamespace(object_name=k, size=len(v), last_modified=now, etag="e") for k, v in self.objects.items() if k.startswith(prefix)]

    def presigned_get_object(self, bucket, key, expires):
        return f"http://minio:9000/{bucket}/{key}?signed"

    def stat_object(self, bucket, key):
        return SimpleNamespace(size=len(self.objects[key]))

    def get_object(self, bucket, key, offset=0, length=0):
        body = io.BytesIO(self.objects[key][offset:offset + length])
        return SimpleNamespace(stream=lambda size: iter(lambda: body.read(size), b""), close=lambda: None, release_conn=lambda: None)

    def remove_object(self, bucket, key):
        self.objects.pop(key, None)


class Broker:
    """Stands in for RabbitMQ. While `down` is set every connection is refused."""

    def __init__(self):
        self.down = False
        self.queues = defaultdict(list)

    def connect(self, params):
        if self.down:
            raise ConnectionError("broker is down")
        channel = SimpleNamespace(basic_publish=lambda exchange, queue, body, props: self.queues[queue].append(body))
        return SimpleNamespace(channel=lambda: channel, close=lambda: None)


@pytest.fixture
def world(monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    event.listen(engine, "connect", lambda connection, _: connection.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, autoflush=False)
    redis, store, broker = MemoryRedis(), MemoryStore(), Broker()

    monkeypatch.setattr(cache_module.redis.Redis, "from_url", lambda *a, **k: redis)
    monkeypatch.setattr(storage_module, "Minio", lambda *a, **k: store)
    monkeypatch.setattr(file_module, "Minio", lambda *a, **k: store)
    monkeypatch.setattr(queue_module.pika, "BlockingConnection", broker.connect)
    real_gensalt = auth_module.bcrypt.gensalt
    monkeypatch.setattr(auth_module.bcrypt, "gensalt", lambda rounds: real_gensalt(rounds=4))  # the real cost takes 0.25 s a login

    def session():
        with session_factory() as db:
            yield db

    app.dependency_overrides[get_session] = session
    with session_factory() as db:
        db.add_all([RoleModel(id="admin", name="Admin"), RoleModel(id="employee", name="Employee")])
        db.commit()
    yield SimpleNamespace(client=TestClient(app), db=session_factory, redis=redis, store=store, broker=broker)
    app.dependency_overrides.clear()
    engine.dispose()


@pytest.fixture
def people(world):
    """Two active employees and an admin, with headers that sign each one in."""
    from app.repositories.admin_repository import AdminRepository

    out = {}
    for name in ("lan", "minh", "sep"):
        login = {"email": f"{name}@example.com", "password": "mat-khau-thu"}
        user_id = world.client.post("/api/auth/register", json={"username": name, **login}).json()["id"]
        with world.db() as db:
            repository = AdminRepository(db)
            user = repository.update_user_status(repository.get_user(user_id), True)
            if name == "sep":
                repository.replace_user_role(user, "admin")
        token = world.client.post("/api/auth/login", json=login).json()["access_token"]
        out[name] = SimpleNamespace(id=user_id, token=token, headers={"Authorization": f"Bearer {token}"})
    return SimpleNamespace(**out)


@pytest.fixture
def finish(world):
    """Stores a result for a job, as the worker does when it completes one."""

    def _finish(job_id, sentiment="positive", confidence=0.9, score=80):
        with world.db() as db:
            db.get(AnalysisJobModel, job_id).status = "completed"
            db.add(AnalysisResultModel(
                job_id=job_id, transcript_json=[{"speaker": "Nhân viên", "text": "Em chào anh"}], summary_json=["Khách hỏi giá"],
                sentiment=sentiment, sentiment_reason="Lời nói vui vẻ", confidence=confidence, agent_score=score,
            ))
            db.commit()
        world.redis.data.clear()

    return _finish
