import io
import logging
import re
import subprocess

import numpy as np
from faster_whisper import WhisperModel

from app.configs.config import settings
from app.ai.speaker_diarization import SpeakerDiarizationClient

logger = logging.getLogger(__name__)


class WhisperSpeechToTextClient:
    def __init__(self):
        # The default is CPU with int8 quantization, which keeps the memory footprint small.
        self.model_size = settings.whisper_model
        self._model = None
        self._diarizer = SpeakerDiarizationClient()

    @property
    def model(self) -> WhisperModel:
        if self._model is None:
            logger.info(
                f"Initializing faster-whisper model '{self.model_size}' "
                f"on {settings.whisper_device} ({settings.whisper_compute_type})..."
            )
            try:
                self._model = WhisperModel(
                    self.model_size,
                    device=settings.whisper_device,
                    compute_type=settings.whisper_compute_type,
                )
                logger.info("faster-whisper model loaded successfully!")
            except Exception as e:
                logger.error(f"Failed to load faster-whisper model: {str(e)}")
                raise
        return self._model

    def normalize_to_wav(self, audio_bytes: bytes) -> bytes:
        """
        Normalizes any input audio (mp3, webm, wav, etc.) to 16kHz, mono, 16-bit PCM WAV
        using ffmpeg through a subprocess.
        """
        if not audio_bytes:
            raise ValueError("Audio content is empty.")

        cmd = [
            "ffmpeg",
            "-y",                    # overwrite output files
            "-i", "pipe:0",          # read input from stdin
            "-f", "wav",             # output format wav
            "-acodec", "pcm_s16le",  # 16-bit signed PCM
            "-ac", "1",              # mono channel
            "-ar", "16000",          # 16000 Hz sample rate
            "pipe:1"                 # write output to stdout
        ]

        try:
            logger.info("Starting FFmpeg audio normalization...")
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE
            )
            stdout, stderr = process.communicate(input=audio_bytes)

            if process.returncode != 0:
                error_msg = stderr.decode("utf-8", errors="ignore")
                logger.error(f"FFmpeg failed with code {process.returncode}: {error_msg}")
                raise RuntimeError(f"FFmpeg audio normalization failed: {error_msg}")

            logger.info(f"Successfully normalized audio. Original size: {len(audio_bytes)} bytes, Output size: {len(stdout)} bytes")
            return stdout
        except FileNotFoundError as exc:
            logger.error("FFmpeg executable not found. Ensure FFmpeg is installed in the system/container path.")
            raise RuntimeError("FFmpeg executable is not found in PATH.") from exc
        except Exception as exc:
            logger.error(f"Error during audio normalization: {str(exc)}")
            raise

    @staticmethod
    def _wav_bytes_to_float32(wav_bytes: bytes) -> np.ndarray:
        """
        Parse a 16-bit PCM WAV byte-string (output of ffmpeg) into a float32 numpy array
        normalized to [-1.0, +1.0].  This avoids any extra runtime dependency.
        """
        # FFmpeg puts a tag block before the samples, so the header is longer than the standard 44 bytes.
        data_chunk = wav_bytes.find(b"data", 12)
        start = data_chunk + 8 if data_chunk >= 0 else 44
        n_samples = (len(wav_bytes) - start) // 2  # 16-bit = 2 bytes per sample
        return np.frombuffer(wav_bytes, dtype="<i2", count=n_samples, offset=start).astype(np.float32) / 32768.0

    def transcribe(self, audio: bytes) -> list[dict]:
        """
        Transcribes the given audio bytes using faster-whisper, then runs ONNX-based
        speaker diarization (WeSpeaker ResNet34) to assign 'Speaker 0'/'Speaker 1' labels
        to each segment based on voice embeddings — not naive alternating.
        """
        logger.info(f"Starting local faster-whisper transcription on {settings.whisper_device}...")
        try:
            # 1. Normalize audio to standard WAV format (16kHz, mono, 16-bit PCM)
            normalized_wav = self.normalize_to_wav(audio)

            audio_file = io.BytesIO(normalized_wav)

            # 2. Parse language code from voice_language_code setting (e.g. 'vi-VN' -> 'vi')
            lang = None
            if settings.voice_language_code and settings.voice_language_code.lower() != "auto":
                lang = settings.voice_language_code.split("-")[0]

            if lang:
                logger.info(f"Transcribing audio with explicit language: {lang} (Configured: {settings.voice_language_code})")
            else:
                logger.info("Transcribing audio with AUTOMATIC language detection...")

            # 3. Run Whisper ASR with stable VAD parameters (1000ms) for high-quality, context-aware transcription,
            # and enable word_timestamps to allow precise word-level turn boundary detection.
            segments, info = self.model.transcribe(
                audio_file,
                language=lang,
                beam_size=5,
                word_timestamps=True,
                vad_filter=True,
                vad_parameters=dict(
                    min_silence_duration_ms=1000,
                    min_speech_duration_ms=250
                ),
            )

            if not lang and info:
                logger.info(f"Auto-detected language: '{info.language}' with probability {info.language_probability:.2f}")

            # 4. Collect words and group them into clean speaker turns based on punctuation and conversational pauses
            raw_segments = []
            
            for segment in segments:
                words = getattr(segment, "words", None)
                if not words:
                    # Fallback if word timestamps are missing for some reason
                    text_str = segment.text.strip()
                    if text_str:
                        raw_segments.append({
                            "text": text_str,
                            "start_seconds": round(segment.start, 2),
                            "end_seconds": round(segment.end, 2),
                        })
                    continue
                
                words_list = list(words)
                n_words = len(words_list)
                current_words = []
                
                for idx, word in enumerate(words_list):
                    current_words.append(word)
                    
                    word_text = word.word.strip()
                    
                    # Rule 1: Ends with punctuation (. ? !) and gap to next word > 0.15s (very fast turns)
                    # Rule 2: Or gap to next word > 0.8s (large pause representing turn change)
                    has_split = False
                    if idx + 1 < n_words:
                        next_word = words_list[idx + 1]
                        gap = next_word.start - word.end
                        
                        has_sentence_end = any(word_text.endswith(p) for p in (".", "?", "!"))
                        if has_sentence_end and gap > 0.15:
                            has_split = True
                        elif gap > 0.8:
                            has_split = True
                            
                    if has_split:
                        text_str = " ".join(w.word.strip() for w in current_words)
                        text_str = re.sub(r'\s+', ' ', text_str).strip()
                        if text_str:
                            raw_segments.append({
                                "text": text_str,
                                "start_seconds": round(current_words[0].start, 2),
                                "end_seconds": round(current_words[-1].end, 2),
                            })
                        current_words = []
                        
                # Flush any remaining words at the end of the segment
                if current_words:
                    text_str = " ".join(w.word.strip() for w in current_words)
                    text_str = re.sub(r'\s+', ' ', text_str).strip()
                    if text_str:
                        raw_segments.append({
                            "text": text_str,
                            "start_seconds": round(current_words[0].start, 2),
                            "end_seconds": round(current_words[-1].end, 2),
                        })
            
            logger.info(f"faster-whisper transcription completed. Found {len(raw_segments)} segments after word-level splitting.")

            if not raw_segments:
                return []

            # 5. Run ONNX speaker diarization
            #    Convert WAV bytes → float32 array for diarization model
            try:
                wav_float32 = self._wav_bytes_to_float32(normalized_wav)
                speaker_labels = self._diarizer.diarize(wav_float32, raw_segments)
                logger.info("ONNX speaker diarization completed successfully.")
            except Exception as diar_err:
                # Non-fatal: if diarization fails, fall back to "Speaker 0" for all
                logger.warning(f"Speaker diarization failed (falling back to default): {diar_err}")
                speaker_labels = ["Speaker 0"] * len(raw_segments)

            # 6. Assemble final turn list
            turns = []
            for seg, spk_label in zip(raw_segments, speaker_labels):
                turns.append({
                    "speaker": spk_label,   # "Speaker 0" or "Speaker 1" — LLM will map to roles
                    "text": seg["text"],
                    "start_seconds": seg["start_seconds"],
                    "end_seconds": seg["end_seconds"],
                })

            return turns

        except Exception as e:
            logger.error(f"Error during faster-whisper transcription: {str(e)}")
            raise RuntimeError(f"Whisper ASR failed: {str(e)}") from e
