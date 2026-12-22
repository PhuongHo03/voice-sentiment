import os

# Fixed values, so a developer's or CI's own settings cannot change what the fake servers answer.
os.environ.update({
    "DATABASE_URL": "postgresql+psycopg://voice:voice@localhost/voice_sentiment",
    "REDIS_URL": "redis://localhost:6379",
    "RABBITMQ_URL": "amqp://guest:guest@localhost:5672",
    "MINIO_ENDPOINT": "localhost:9000",
    "MINIO_ACCESS_KEY": "test",
    "MINIO_SECRET_KEY": "test",
    "VOICE_SERVER_URL": "http://voice-worker:8000",
})
