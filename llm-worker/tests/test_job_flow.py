"""One job from queue message to stored result, with a scripted model server and voice server over HTTP."""
import json
import re
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.ai import llm_client
from app.ai.llm_client import LlmTextAnalyticsClient
from app.configs.config import settings
from app.models.models import AnalysisJobModel, AnalysisResultModel, Base
from app.repositories.analysis_repository import SqlAlchemyAnalysisRepository
from app.services import analyze_job
from app.services.analyze_job import AnalyzeJob


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(element, compiler, **kw):
    return "JSON"


AGENT, CUSTOMER, SYSTEM = "Nhân viên", "Khách hàng", "Hệ thống"
CALL = [
    ("Speaker 1", "Tổng đài xin nghe, em có thể hỗ trợ gì cho anh ạ?"),
    ("Speaker 0", "Tôi muốn khiếu nại, đơn hàng của tôi bị lỗi."),
    ("Speaker 1", "Dạ em xin lỗi anh, em kiểm tra đơn hàng giúp anh ngay."),
    ("Speaker 0", "Tôi cần đổi trả trước thứ sáu."),
    ("Speaker 1", "Em ghi nhận, bên em sẽ đổi hàng cho anh vào thứ năm."),
]
RUBRIC = {"greeting": 8, "problem_understanding": 18, "empathy": 16, "solution_quality": 22, "process_compliance": 13, "closing": 9}


def turns(lines, seconds=5):
    return [{"speaker": s, "text": t, "start_seconds": i * seconds, "end_seconds": (i + 1) * seconds} for i, (s, t) in enumerate(lines)]


class ModelServer:
    """Answers each kind of prompt the way a well-behaved model does. A test replaces the answers it is about."""

    def __init__(self):
        self.requests, self.down, self.refuse_json_mode, self.voice = [], set(), False, (200, turns(CALL))
        self.bodies, self.refuse_schema = [], False
        self.answers = {
            "roles": {"Speaker 0": CUSTOMER, "Speaker 1": AGENT},
            "refine": {"speaker_labels": []},
            "facts": lambda indexes: {
                "customer_needs": [{"text": f"Nhu cầu ở lượt {indexes[-1]}", "evidence_turns": [indexes[-1], 99999, "x"]}],
                "outcome": {"status": "resolved", "description": "Đổi hàng thứ năm", "evidence_turns": [indexes[-1]]},
            },
            "summary": {"summary": ["Khách đổi hàng lỗi"], "detailed_summary": {
                "overview": "Khách báo hàng lỗi.",
                "action_items": [{"owner": AGENT, "task": "Đổi hàng", "deadline": "thứ năm", "priority": "HIGH", "evidence_turns": [4]}, {"owner": AGENT, "task": ""}],
            }},
            "evaluation": {"sentiment": "Negative", "sentiment_reason": "Khách bực vì hàng lỗi", "confidence": 0.9,
                           "agent_score_breakdown": {k: {"score": v, "reason": "tốt"} for k, v in RUBRIC.items()},
                           "quality_notes": ["Xin lỗi kịp thời"], "agent_advice": ["Thank you for listening", "Hỏi mã đơn sớm hơn"]},
            "single_pass": {"summary": ["Khách đổi hàng"], "sentiment": "negative", "confidence": 0.7, "agent_score": 72},
        }

    def kind(self, prompt):
        for mark, kind in (("phân tích Ý ĐỊNH CỐT LÕI", "roles"), ("phân vai theo ngữ nghĩa", "refine"), ("CHỈ là trích xuất sự thật", "facts"),
                           ("viết call notes", "summary"), ("trưởng nhóm QA", "evaluation"), ("bộ sửa định dạng JSON", "repair")):
            if mark in prompt:
                return kind
        return "single_pass"

    def __call__(self, request):
        host = request.url.host
        if host == "voice-worker":
            status, heard = self.voice
            return httpx.Response(status, json={"turns": heard})
        if host in self.down:
            raise httpx.ConnectError("refused", request=request)
        body = json.loads(request.content)
        prompt = body["messages"][1]["content"]
        kind = self.kind(prompt)
        self.requests.append((host, kind))
        self.bodies.append((kind, body))
        if self.refuse_schema and body.get("response_format", {}).get("type") == "json_schema":
            return httpx.Response(400, json={"error": "json_schema is not supported"})
        if self.refuse_json_mode and "response_format" in body:
            return httpx.Response(400, json={"error": "response_format is not supported"})
        answer = self.answers[kind]
        if callable(answer):
            answer = answer([int(i) for i in re.findall(r"^Index (\d+)", prompt, flags=re.M)])
        content = answer if isinstance(answer, str) else "```json\n" + json.dumps(answer, ensure_ascii=False) + "\n```"
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    def asked(self, kind):
        return sum(1 for _, k in self.requests if k == kind)


@pytest.fixture
def model(monkeypatch):
    server, real = ModelServer(), httpx.Client
    monkeypatch.setattr(llm_client.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(server), **kw))
    for name, value in {"llm_api_base_url": "https://api/v1", "llm_api_model": "lon", "llm_api_key": "khoa",
                        "llm_local_base_url": "local:11434/v1", "llm_local_model": "nho", "enable_detailed_summary": True}.items():
        monkeypatch.setattr(settings, name, value)
    return server


def analyze(lines):
    return LlmTextAnalyticsClient().analyze(turns(lines))


def test_a_recorded_call_gets_roles_facts_summary_and_score(model):
    result = analyze(CALL)
    assert [t["speaker"] for t in result["transcript"]] == [AGENT, CUSTOMER, AGENT, CUSTOMER, AGENT]
    assert (result["sentiment"], result["agent_score"], result["confidence"]) == ("negative", sum(RUBRIC.values()), 0.9)
    assert result["agent_advice"] == ["Hỏi mã đơn sớm hơn"]
    assert result["analysis_metadata"]["model_name"] == "lon"
    assert result["analysis_metadata"]["facts"]["customer_needs"][0]["evidence_turns"] == [4]
    assert result["detailed_summary"]["customer_needs"] == ["Nhu cầu ở lượt 4"]
    assert result["detailed_summary"]["outcome"] == "Đổi hàng thứ năm"
    assert result["detailed_summary"]["action_items"] == [
        {"owner": AGENT, "task": "Đổi hàng", "deadline": "thứ năm", "priority": "high", "evidence_turns": [4]}]


@pytest.mark.parametrize("answer", [{"Speaker 0": AGENT, "Speaker 1": AGENT}, {"Speaker 0": "Quản lý"}, "không phải JSON"])
def test_roles_come_from_the_wording_when_the_model_gives_none(model, answer):
    model.answers["roles"] = model.answers["repair"] = answer
    assert [t["speaker"] for t in analyze(CALL)["transcript"]] == [AGENT, CUSTOMER, AGENT, CUSTOMER, AGENT]


def test_refinement_fixes_single_turns_and_ignores_unknown_labels(model):
    model.answers["refine"] = {"speaker_labels": [{"index": 1, "speaker": AGENT}, {"index": 2, "speaker": "Robot"}, "rác", {"index": 77, "speaker": AGENT}]}
    assert [t["speaker"] for t in analyze(CALL)["transcript"]] == [AGENT, AGENT, AGENT, CUSTOMER, AGENT]


def test_recorded_adverts_are_left_out_of_the_analysis(model):
    advert = [("Speaker 1", "You are listening to an inbound call recording."), ("Speaker 1", "Visit our website for more services.")]
    result = analyze(advert + CALL)
    assert [t["speaker"] for t in result["transcript"]][:3] == [SYSTEM, SYSTEM, AGENT]
    assert result["analysis_metadata"]["facts"]["customer_needs"][0]["evidence_turns"] == [6]


@pytest.mark.parametrize("length", [44, 45, 46, 85, 86, 200])
def test_evidence_is_kept_through_the_whole_of_a_long_call(model, length):
    analysis = analyze([(CALL[i % 5][0], f"{CALL[i % 5][1]} Lượt {i}.") for i in range(length)])
    cited = [need["evidence_turns"] for need in analysis["analysis_metadata"]["facts"]["customer_needs"]]
    assert all(cited)
    assert cited[-1] == [length - 1]
    assert model.asked("facts") == 1 + max(0, -(-(length - 45) // 40))


def test_a_call_with_too_little_said_is_not_scored(model):
    result = analyze([("Speaker 0", "Alo?")])
    assert (result["agent_score"], result["confidence"], model.requests) == (None, 0.0, [])


def test_text_input_is_analysed_too(model):
    result = LlmTextAnalyticsClient().analyze([{"speaker": "unknown", "text": " ".join(t for _, t in CALL)}])
    assert result["detailed_summary"]["overview"] == "Khách báo hàng lỗi."
    assert result["agent_score"] == 50  # no turn is known to be the agent's, and the customer is unhappy


@pytest.mark.parametrize("given, score", [(72, 72), ("88.6", 88), (300, 100), (None, None), ("cao", None)])
def test_score_is_the_models_own_or_missing(model, given, score):
    model.answers["evaluation"] = {"sentiment": "neutral", "agent_score": given}
    result = analyze(CALL)
    assert (result["agent_score"], result["confidence"]) == (score, 0.0)
    assert result["agent_score_breakdown"] is None if score is None else sum(c["score"] for c in result["agent_score_breakdown"].values()) == score


def test_levels_in_words_become_points(model):
    levels = {"greeting": "Tốt", "problem_understanding": "xuất sắc", "empathy": "kém", "solution_quality": "đạt", "process_compliance": "rất kém", "closing": "tốt"}
    model.answers["evaluation"]["agent_score_breakdown"] = {k: {"reason": "dẫn chứng", "level": v} for k, v in levels.items()}
    result = analyze(CALL)
    points = {k: c["score"] for k, c in result["agent_score_breakdown"].items()}
    assert points == {"greeting": 8, "problem_understanding": 20, "empathy": 7, "solution_quality": 15, "process_compliance": 2, "closing": 8}
    assert result["agent_score"] == sum(points.values())


def test_a_single_pass_level_becomes_points(model):
    model.answers["facts"] = model.answers["repair"] = "hỏng"
    model.answers["single_pass"] = {"summary": ["x"], "sentiment": "neutral", "confidence": 0.7, "agent_level": "đạt"}
    assert analyze(CALL)["agent_score"] == 60


def test_scoring_prompts_show_no_sample_score_to_copy(model):
    analyze(CALL)
    model.answers["facts"] = model.answers["repair"] = "hỏng"
    analyze(CALL)
    asked = [b["messages"][1]["content"] for kind, b in model.bodies if kind in ("evaluation", "single_pass")]
    assert len(asked) == 2
    for prompt in asked:
        assert not re.search(r'"(agent_score|score|confidence)":\s*[\d.]+', prompt)


def test_every_request_limits_the_answer_length(model):
    analyze(CALL)
    assert {b["max_tokens"] for _, b in model.bodies} == {settings.llm_max_output_tokens}


def test_a_server_without_json_schema_gets_plain_json_mode(model):
    model.refuse_schema = True
    assert analyze(CALL)["agent_score"] == sum(RUBRIC.values())
    assert [b["response_format"]["type"] for kind, b in model.bodies if kind == "evaluation"] == ["json_schema", "json_object"]


def test_single_pass_takes_over_when_a_step_fails(model):
    model.answers["facts"] = model.answers["repair"] = "hỏng"
    result = analyze(CALL)
    assert (result["agent_score"], result["analysis_metadata"]["pipeline_mode"]) == (72, "legacy_single_pass")


@pytest.mark.parametrize("lines", [CALL, [("unknown", " ".join(t for _, t in CALL))]])
def test_nothing_is_invented_when_no_model_answers(model, lines):
    model.down = {"api", "local"}
    with pytest.raises(RuntimeError, match="All LLM providers failed"):
        analyze(lines)


def test_no_provider_configured_is_an_error(model, monkeypatch):
    for name in ("llm_api_model", "llm_local_model", "llm_model"):
        monkeypatch.setattr(settings, name, "")
    with pytest.raises(RuntimeError, match="No LLM provider configured"):
        analyze(CALL)


def test_the_second_provider_answers_when_the_first_is_down(model):
    model.down = {"api"}
    assert analyze(CALL)["analysis_metadata"]["model_name"] == "nho"
    assert {host for host, _ in model.requests} == {"local"}


def test_a_server_without_json_mode_still_works(model):
    model.refuse_json_mode = True
    assert analyze(CALL)["agent_score"] == sum(RUBRIC.values())


# The job around it

@pytest.fixture
def work(model, monkeypatch):
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    db.add_all([
        AnalysisJobModel(id="j1", input_type="audio", status="pending", audio_object_key="uploads/u/a.wav"),
        AnalysisJobModel(id="j2", input_type="text", status="pending", submitted_text="x"),
    ])
    db.commit()
    cache = SimpleNamespace(status={}, cleared=[])
    cache.set_status = lambda job_id, payload, owner_id=None: cache.status.update({(owner_id, job_id): payload})
    cache.delete_stats = cache.cleared.append
    job = AnalyzeJob(SqlAlchemyAnalysisRepository(db), SimpleNamespace(read=lambda key: b"am thanh"), cache, LlmTextAnalyticsClient())
    monkeypatch.setattr(analyze_job, "SessionLocal", lambda: nullcontext(db))
    return SimpleNamespace(job=job, db=db, cache=cache)


AUDIO = {"job_id": "j1", "owner_id": "u", "input_type": "audio", "audio_object_key": "uploads/u/a.wav"}


def test_audio_job_is_transcribed_analysed_and_stored(model, work):
    work.job.execute(AUDIO)
    job, result = work.db.get(AnalysisJobModel, "j1"), work.db.query(AnalysisResultModel).one()
    assert (job.status, job.attempt_count, job.error_message) == ("completed", 1, None)
    assert job.started_at and job.completed_at
    assert (result.agent_score, result.sentiment, len(result.transcript_json)) == (sum(RUBRIC.values()), "negative", 5)
    assert work.cache.status[("u", "j1")]["status"] == "completed"
    assert work.cache.cleared == ["u"]


def test_a_second_run_replaces_the_result_instead_of_adding_one(model, work):
    text = {"job_id": "j2", "input_type": "text", "text": " ".join(t for _, t in CALL)}
    work.job.execute(text)
    model.answers["evaluation"] = {**model.answers["evaluation"], "sentiment": "neutral"}
    work.job.execute(text)
    result = work.db.query(AnalysisResultModel).one()
    assert (result.sentiment, work.db.get(AnalysisJobModel, "j2").attempt_count) == ("neutral", 2)


@pytest.mark.parametrize("break_it", ["voice", "model"])
def test_a_job_that_cannot_be_done_is_marked_failed_with_the_reason(model, work, break_it):
    if break_it == "voice":
        model.voice = (503, [])
    else:
        model.down = {"api", "local"}
    with pytest.raises(RuntimeError):
        work.job.execute(AUDIO)
    job = work.db.get(AnalysisJobModel, "j1")
    assert (job.status, work.db.query(AnalysisResultModel).count()) == ("failed", 0)
    assert job.failed_at and job.error_message == work.cache.status[("u", "j1")]["error_message"]


def test_a_job_deleted_while_running_leaves_nothing_behind(model, work):
    work.job.execute({**AUDIO, "job_id": "khong-co"})
    assert work.db.query(AnalysisResultModel).count() == 0


def test_heartbeat_marks_only_running_jobs(work):
    repository = SqlAlchemyAnalysisRepository(work.db)
    repository.touch_heartbeat("j1")
    assert work.db.get(AnalysisJobModel, "j1").last_heartbeat_at is None
    repository.mark_processing("j1")
    repository.touch_heartbeat("j1")
    assert work.db.get(AnalysisJobModel, "j1").last_heartbeat_at is not None
