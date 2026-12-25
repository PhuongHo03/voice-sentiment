"""From an uploaded file to labelled turns, with real FFmpeg and a scripted speech model."""
import io
import wave
from types import SimpleNamespace

import numpy as np
import pytest

from app.ai import speaker_diarization, whisper_stt_client
from app.ai.speaker_diarization import SAMPLE_RATE, SpeakerDiarizationClient
from app.ai.whisper_stt_client import WhisperSpeechToTextClient
from app.configs.config import settings


def tone(seconds, hz, rate=SAMPLE_RATE):
    return 0.5 * np.sin(2 * np.pi * hz * np.arange(int(seconds * rate)) / rate)


def wav_file(samples, rate=SAMPLE_RATE, channels=1):
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(channels)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes((np.repeat(samples, channels) * 32767).astype("<i2").tobytes())
    return out.getvalue()


def words(*spoken):
    return [SimpleNamespace(word=f" {text}", start=start, end=end) for text, start, end in spoken]


class Whisper:
    def __init__(self, *segments):
        self.segments, self.asked = segments, None

    def transcribe(self, audio, **options):
        self.asked = options
        return iter(self.segments), SimpleNamespace(language="vi", language_probability=0.99)


@pytest.fixture
def client(monkeypatch):
    """A client whose voice model tells speakers apart by the pitch of their tone."""
    def by_pitch(cls, chunk):
        if len(chunk) < 0.3 * SAMPLE_RATE:
            return None
        hz = np.argmax(np.abs(np.fft.rfft(chunk))) * SAMPLE_RATE / len(chunk)
        return np.array([1.0, 0.05, 0.0] if hz < 300 else [0.05, 1.0, 0.0], dtype=np.float32)

    monkeypatch.setattr(SpeakerDiarizationClient, "_extract_embedding", classmethod(by_pitch))
    return WhisperSpeechToTextClient()


CALL = np.concatenate([tone(2, 200), tone(2, 440), tone(2, 200)])


def test_a_call_becomes_turns_split_at_pauses_and_labelled_by_voice(client):
    client._model = Whisper(
        SimpleNamespace(words=words(("Em", 0.0, 0.5), ("chào", 0.5, 1.0), ("anh.", 1.0, 1.9), ("Tôi", 2.1, 2.5), ("cần", 2.5, 3.0), ("hỏi", 3.0, 3.8))),
        SimpleNamespace(words=words(("Dạ", 4.1, 4.5), ("vâng.", 4.5, 5.8))),
    )
    assert client.transcribe(wav_file(CALL)) == [
        {"speaker": "Speaker 0", "text": "Em chào anh.", "start_seconds": 0.0, "end_seconds": 1.9},
        {"speaker": "Speaker 1", "text": "Tôi cần hỏi", "start_seconds": 2.1, "end_seconds": 3.8},
        {"speaker": "Speaker 0", "text": "Dạ vâng.", "start_seconds": 4.1, "end_seconds": 5.8},
    ]
    assert client._model.asked["language"] == "vi" and client._model.asked["vad_filter"]


def test_only_a_real_pause_splits_a_turn(client):
    client._model = Whisper(SimpleNamespace(words=words(("Số", 0.0, 0.3), ("3.", 0.3, 0.5), ("Đúng", 0.6, 0.9), ("không", 1.6, 1.9), ("ạ", 2.8, 3.0))))
    assert [t["text"] for t in client.transcribe(wav_file(CALL))] == ["Số 3. Đúng không", "ạ"]


def test_a_segment_without_word_times_is_kept_whole(client):
    client._model = Whisper(SimpleNamespace(words=None, text=" Alo ", start=0.0, end=1.0), SimpleNamespace(words=None, text="  ", start=1.0, end=2.0))
    assert [(t["text"], t["end_seconds"]) for t in client.transcribe(wav_file(CALL))] == [("Alo", 1.0)]


def test_silence_gives_no_turns(client):
    client._model = Whisper()
    assert client.transcribe(wav_file(np.zeros(SAMPLE_RATE))) == []


def test_text_survives_when_telling_voices_apart_fails(client, monkeypatch):
    monkeypatch.setattr(client._diarizer, "diarize", lambda *a: 1 / 0)
    client._model = Whisper(SimpleNamespace(words=words(("Alo", 0.0, 1.0))))
    assert client.transcribe(wav_file(CALL)) == [{"speaker": "Speaker 0", "text": "Alo", "start_seconds": 0.0, "end_seconds": 1.0}]


@pytest.mark.parametrize("audio", [b"", b"khong phai am thanh"])
def test_a_file_that_is_not_audio_is_an_error(client, audio):
    with pytest.raises(RuntimeError, match="Whisper ASR failed"):
        client.transcribe(audio)


def test_missing_ffmpeg_is_named_in_the_error(client, monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError("ffmpeg")
    monkeypatch.setattr(whisper_stt_client.subprocess, "Popen", missing)
    with pytest.raises(RuntimeError, match="FFmpeg executable is not found"):
        client.transcribe(wav_file(CALL))


def test_any_recording_is_brought_to_the_models_format_without_extra_samples(client):
    for rate, channels in ((8000, 1), (44100, 2)):
        samples = client._wav_bytes_to_float32(client.normalize_to_wav(wav_file(tone(2, 300, rate), rate, channels)))
        assert abs(len(samples) - 2 * SAMPLE_RATE) <= 2
        assert samples.dtype == np.float32
        assert np.argmax(np.abs(np.fft.rfft(samples))) * SAMPLE_RATE / len(samples) == pytest.approx(300, abs=1)
        assert np.abs(samples[:40]).max() < 0.5  # header text read as sound would be a click at the start


def test_the_speech_model_is_loaded_once_and_on_first_use(monkeypatch):
    loaded = []
    monkeypatch.setattr(whisper_stt_client, "WhisperModel", lambda size, **kw: loaded.append((size, kw)) or object())
    client = WhisperSpeechToTextClient()
    assert loaded == []
    assert client.model is client.model
    assert loaded == [(settings.whisper_model, {"device": "cpu", "compute_type": "int8"})]


# The voice model itself

@pytest.fixture
def voice_model(monkeypatch, tmp_path):
    """An ONNX session stand-in that records its input, and a model folder of its own."""
    seen = []
    session = SimpleNamespace(
        get_inputs=lambda: [SimpleNamespace(name="feats", shape=[1, None, 80], type="tensor(float)")],
        get_outputs=lambda: [SimpleNamespace(name="embs", shape=[1, 256])],
        run=lambda _, feeds: seen.append(feeds["feats"]) or [np.full((1, 256), 3.0)],
    )
    import onnxruntime
    monkeypatch.setattr(onnxruntime, "InferenceSession", lambda *a, **k: session)
    monkeypatch.setattr(speaker_diarization, "MODELS_DIR", tmp_path / "models")
    monkeypatch.setattr(speaker_diarization, "ONNX_MODEL_PATH", tmp_path / "models" / "model.onnx")
    monkeypatch.setattr(SpeakerDiarizationClient, "_session", None)
    return SimpleNamespace(seen=seen, path=tmp_path / "models" / "model.onnx")


def test_an_embedding_is_unit_length_and_made_from_80_centred_bands(voice_model, monkeypatch):
    monkeypatch.setattr(speaker_diarization.urllib.request, "urlopen", lambda url, timeout: io.BytesIO(b"model"))
    noise = np.random.default_rng(0).normal(scale=0.1, size=SAMPLE_RATE).astype(np.float32)
    embedding = SpeakerDiarizationClient._extract_embedding(noise)
    assert np.linalg.norm(embedding) == pytest.approx(1.0)
    assert voice_model.path.read_bytes() == b"model"
    (features,) = voice_model.seen
    assert features.shape == (1, 98, 80)
    assert np.abs(features.mean(axis=1)).max() < 1e-3
    assert SpeakerDiarizationClient._extract_embedding(noise[:1000]) is None


def test_the_full_size_model_is_fetched_when_the_small_one_is_gone(voice_model, monkeypatch):
    asked = []

    def fetch(url, timeout):
        asked.append(url)
        if len(asked) == 1:
            raise OSError("404")
        return io.BytesIO(b"lon")
    monkeypatch.setattr(speaker_diarization.urllib.request, "urlopen", fetch)
    SpeakerDiarizationClient._get_session()
    assert asked == [speaker_diarization.ONNX_DOWNLOAD_URL, speaker_diarization.ONNX_DOWNLOAD_URL_FALLBACK]


def test_no_model_at_all_is_an_error(voice_model, monkeypatch):
    def refuse(url, timeout):
        raise OSError("offline")
    monkeypatch.setattr(speaker_diarization.urllib.request, "urlopen", refuse)
    with pytest.raises(RuntimeError, match="All download URLs"):
        SpeakerDiarizationClient._get_session()


def segments(*spans):
    return [{"start_seconds": a, "end_seconds": b} for a, b in spans]


def test_one_voice_is_one_speaker(client):
    assert set(client._diarizer.diarize(tone(6, 200).astype(np.float32), segments((0, 2), (2, 4), (4, 6)))) == {"Speaker 0"}


def test_two_voices_with_only_short_turns_are_still_told_apart(client):
    audio = np.concatenate([tone(0.7, 200), tone(0.7, 440)] * 2).astype(np.float32)
    labels = client._diarizer.diarize(audio, segments((0, 0.7), (0.7, 1.4), (1.4, 2.1), (2.1, 2.8)))
    assert labels[0] == labels[2] != labels[1] == labels[3]


def test_turns_too_short_to_judge_get_the_default(client):
    assert client._diarizer.diarize(np.zeros(100, dtype=np.float32), segments((0, 0.001), (0.002, 0.003))) == ["Speaker 0"] * 2


def test_the_installed_pyav_can_decode_audio_for_faster_whisper():
    """The scripted model above never decodes, so an incompatible PyAV would only show up in production."""
    from faster_whisper import decode_audio

    audio = decode_audio(io.BytesIO(wav_file(tone(0.5, 200))), sampling_rate=SAMPLE_RATE)
    assert len(audio) == pytest.approx(SAMPLE_RATE * 0.5, abs=SAMPLE_RATE * 0.05)
