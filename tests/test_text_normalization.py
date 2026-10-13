from types import SimpleNamespace

import src.text_recognizer as text_recognizer_module


def test_normalize_text_removes_non_ascii_alphanumeric_and_uppercases_letters():
    assert text_recognizer_module.normalize_text("a.b_12") == "AB12"
    assert text_recognizer_module.normalize_text("ab-12") == "AB12"
    assert text_recognizer_module.normalize_text("AB 12") == "AB12"


def test_normalize_text_returns_empty_for_text_without_ascii_alphanumeric():
    assert text_recognizer_module.normalize_text(" -_。 ") == ""


def test_normalized_candidates_share_the_same_candidate_statistics():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{
            "lines": [
                {"text": "1234-567 A", "confidence": 0.90},
                {"text": "1234567A", "confidence": 0.95},
            ],
        }],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == ("1234567A",)
    assert result[4] == (0.95,)


def test_empty_normalized_text_does_not_enter_candidate_statistics():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [{"text": "- _ .", "confidence": 0.99}]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == ()
    assert result[3] == "没有可靠的 20 位文字；没有可靠的 3 位文字；没有可靠的 2 位文字；没有可靠的 8 位文字"
