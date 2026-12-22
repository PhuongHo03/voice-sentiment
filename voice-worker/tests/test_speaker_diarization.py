import numpy as np

from app.ai.speaker_diarization import SAMPLE_RATE, SpeakerDiarizationClient


def _segment(start: float, end: float) -> dict:
    return {"start_seconds": start, "end_seconds": end}


def _chunk(segments: list[dict], idx: int, seconds: float = 10.0) -> tuple[float, float]:
    """Start and end, in seconds, of the audio used for segment idx. Each sample holds its own position."""
    audio = np.arange(int(seconds * SAMPLE_RATE), dtype=np.float32)
    start, end = (int(segments[idx][key] * SAMPLE_RATE) for key in ("start_seconds", "end_seconds"))
    chunk = SpeakerDiarizationClient._get_padded_chunk(audio, segments, idx, start, end, (end - start) / SAMPLE_RATE)
    return round(chunk[0] / SAMPLE_RATE, 2), round((chunk[-1] + 1) / SAMPLE_RATE, 2)


def test_short_segment_is_not_padded_into_its_neighbours():
    segments = [_segment(0.0, 3.0), _segment(3.2, 3.8), _segment(4.0, 8.0)]

    assert _chunk(segments, 1) == (3.0, 4.0)


def test_short_segment_borrows_at_most_one_second_of_silence():
    segments = [_segment(0.0, 1.0), _segment(5.0, 5.5), _segment(9.0, 9.9)]

    assert _chunk(segments, 1) == (4.0, 6.5)
    assert _chunk([_segment(0.2, 0.8)], 0) == (0.0, 1.8)


def test_overlapping_neighbours_never_shrink_the_segment():
    segments = [_segment(0.0, 5.3), _segment(5.0, 5.6), _segment(5.5, 9.0)]

    assert _chunk(segments, 1) == (5.0, 5.6)


def test_long_segment_is_used_as_it_is():
    assert _chunk([_segment(1.0, 4.0), _segment(6.0, 7.0)], 0) == (1.0, 4.0)


def test_clusters_two_voices_even_when_one_dominates():
    rng = np.random.RandomState(0)
    voices = np.eye(16, dtype=np.float32)[:2]
    truth = np.array([0] * 40 + [1] * 3)
    embeddings = voices[truth] + rng.normal(scale=0.12, size=(43, 16)).astype(np.float32)
    embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)

    labels = SpeakerDiarizationClient._spherical_kmeans(embeddings, np.ones(43, dtype=bool))

    assert len(set(labels[:40])) == 1 and len(set(labels[40:])) == 1 and labels[0] != labels[-1]


def test_kmeans_handles_too_few_segments():
    one = np.ones((1, 4), dtype=np.float32)
    assert SpeakerDiarizationClient._spherical_kmeans(one[:0], np.array([], dtype=bool)).size == 0
    assert SpeakerDiarizationClient._spherical_kmeans(one, np.array([True])).tolist() == [0]


def test_identical_voices_collapse_to_one_speaker(monkeypatch):
    same = np.ones(8, dtype=np.float32) / np.sqrt(8)
    monkeypatch.setattr(SpeakerDiarizationClient, "_extract_embedding", classmethod(lambda cls, chunk: same))

    labels = SpeakerDiarizationClient().diarize(np.zeros(SAMPLE_RATE * 10), [_segment(0, 3), _segment(4, 7)])

    assert labels == ["Speaker 0", "Speaker 0"]


def test_labels_follow_the_voice(monkeypatch):
    voices = {0: np.array([1.0, 0.0], dtype=np.float32), 1: np.array([0.0, 1.0], dtype=np.float32)}
    audio = np.concatenate([np.full(SAMPLE_RATE * 2, i % 2, dtype=np.float32) for i in range(5)])
    monkeypatch.setattr(
        SpeakerDiarizationClient, "_extract_embedding", classmethod(lambda cls, chunk: voices[int(np.median(chunk))])
    )

    labels = SpeakerDiarizationClient().diarize(audio, [_segment(i * 2, i * 2 + 2) for i in range(5)])

    assert labels[0] == labels[2] == labels[4] != labels[1] == labels[3]
