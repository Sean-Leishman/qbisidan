"""The local reader's own logic: which lines of on-screen text are kept. The models are stubbed."""
from types import SimpleNamespace
from unittest.mock import patch

from src.scrapers import local_media


def test_repeats_and_unsure_lines_are_dropped():
    pages = {
        b"1": SimpleNamespace(txts=("The Harp", "Covent Garden", "smudge"), scores=(0.99, 0.95, 0.3)),
        b"2": SimpleNamespace(txts=("The Harp.", "The Marksman"), scores=(0.99, 0.99)),
        b"3": SimpleNamespace(txts=None, scores=None),
    }
    with patch.object(local_media, "_ocr", return_value=pages.get):
        assert local_media.read_pictures([b"1", b"2", b"3"]) == "Slide 1: The Harp | Covent Garden\n\nSlide 2: The Marksman"


def test_subtitles_of_the_speech_are_dropped():
    screen = SimpleNamespace(txts=("OWN THEBANK", "MONDRAGON"), scores=(0.99, 0.99))
    spoken = local_media._key("When the people own the bank.")
    assert local_media._new_lines(lambda _: screen, None, [], spoken) == ["MONDRAGON"]
