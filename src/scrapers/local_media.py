"""Speech and on-screen text, read on this machine.

No API, so a reel's page never depends on credits or a daily limit. It reads words only:
handwriting comes out garbled, and a dish or a view with no caption on it goes unmentioned.
"""
import re
from difflib import SequenceMatcher

THREADS = 4  # the homelab box runs everything else too
MODEL_DIR = "data/models"  # on the volume in the container, so a rebuild doesn't download it again
MAX_FRAMES = 60
MIN_CONFIDENCE = 0.7


def transcribe(video_path: str) -> str:
    import av
    from faster_whisper import WhisperModel

    with av.open(video_path) as container:
        if not container.streams.audio:
            return ""
    model = WhisperModel("small", device="cpu", compute_type="int8", cpu_threads=THREADS, download_root=MODEL_DIR)
    # The voice filter keeps it from inventing lyrics over music.
    segments, _ = model.transcribe(video_path, beam_size=1, vad_filter=True, condition_on_previous_text=False)
    return " ".join(segment.text.strip() for segment in segments)


def read_screen(video_path: str, spoken: str = "") -> str:
    """One bullet per moment that shows new text. Subtitles of what's `spoken` are left out."""
    import av

    ocr, seen, moments = _ocr(), [], []
    with av.open(video_path) as container:
        length = float(container.duration or 0) / av.time_base
        step, due = max(2.0, length / MAX_FRAMES), 0.0
        for frame in container.decode(video=0):
            if frame.time is None or frame.time < due:
                continue
            due = frame.time + step
            width = min(frame.width, 720)
            picture = frame.to_ndarray(format="bgr24", width=width, height=frame.height * width // frame.width)
            if lines := _new_lines(ocr, picture, seen, _key(spoken)):
                moments.append("- " + " | ".join(lines))
    return "\n".join(moments)


def read_pictures(pictures: list[bytes]) -> str:
    ocr, seen = _ocr(), []
    slides = [(n, _new_lines(ocr, picture, seen)) for n, picture in enumerate(pictures, 1)]
    return "\n\n".join(f"Slide {n}: " + " | ".join(lines) for n, lines in slides if lines)


def _ocr():
    from rapidocr import RapidOCR
    return RapidOCR(params={"Global.log_level": "error", "Global.use_cls": False, "Det.limit_side_len": 544,
                            "EngineConfig.onnxruntime.intra_op_num_threads": THREADS})


def _key(line: str) -> str:
    return re.sub(r"\W", "", line.lower())


def _new_lines(ocr, picture, seen: list[str], spoken: str = "") -> list[str]:
    result, lines = ocr(picture), []
    for line, score in zip(result.txts or (), result.scores or ()):
        key = _key(line)
        if score < MIN_CONFIDENCE or len(key) < 3 or key in spoken:
            continue
        if any(SequenceMatcher(None, key, old).ratio() > 0.8 for old in seen):
            continue
        seen.append(key)
        lines.append(line.strip())
    return lines
