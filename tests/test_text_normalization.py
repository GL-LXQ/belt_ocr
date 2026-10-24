from types import SimpleNamespace

import pytest

import src.text_recognizer as text_recognizer_module


def test_normalize_text_removes_non_ascii_alphanumeric_and_uppercases_letters():
    assert text_recognizer_module.normalize_text("a.b_12") == "AB12"
    assert text_recognizer_module.normalize_text("ab-12") == "AB12"
    assert text_recognizer_module.normalize_text("AB 12") == "AB12"


def test_normalize_text_returns_empty_for_text_without_ascii_alphanumeric():
    assert text_recognizer_module.normalize_text(" -_。 ") == ""


def test_normalized_candidates_share_the_same_candidate_statistics():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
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
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [{"text": "- _ .", "confidence": 0.99}]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == ()
    assert result[3] == "没有可靠的长文本；没有可靠的 3 位文字；没有可靠的 2 位文字；没有可靠的 8 位文字"


@pytest.mark.parametrize("character_length", [9, 16, 18, 20, 22])
def test_text_longer_than_eight_characters_is_long_text(character_length):
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    recognized_text = "A" * character_length
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [{"text": recognized_text, "confidence": 0.9}]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == (recognized_text,)
    assert result[4] == (0.9,)
    assert result[2] == (("frame-1",),)


def test_eight_characters_are_not_long_text():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [{"text": "1234567A", "confidence": 0.9}]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == ("1234567A",)
    assert result[3] == "没有可靠的长文本；没有可靠的 3 位文字；没有可靠的 2 位文字"


def test_long_text_filters_low_confidence_before_voting():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    first_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    second_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-2")
    frame_results = [
        {
            "frame_id": "frame-1",
            "blocks": [{"lines": [{"text": "A" * 22, "confidence": 0.89999}]}],
        },
        {
            "frame_id": "frame-2",
            "blocks": [{"lines": [{"text": "B" * 16, "confidence": 0.9}]}],
        },
    ]

    result = recognizer.generate_final_text_and_images(
        frame_results,
        (first_frame, second_frame),
    )

    assert result[0] == ("B" * 16,)
    assert result[1] == (second_frame,)
    assert result[4] == (0.9,)


def test_long_text_prefers_more_votes_over_length_and_confidence():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    first_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    second_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-2")
    frame_results = [
        {
            "frame_id": "frame-1",
            "blocks": [{"lines": [
                {"text": "A" * 16, "confidence": 0.9},
                {"text": "A" * 16, "confidence": 0.95},
            ]}],
        },
        {
            "frame_id": "frame-2",
            "blocks": [{"lines": [{"text": "B" * 22, "confidence": 0.99}]}],
        },
    ]

    result = recognizer.generate_final_text_and_images(
        frame_results,
        (first_frame, second_frame),
    )

    assert result[0] == ("A" * 16,)
    assert result[1] == (first_frame,)
    assert result[4] == (0.95,)


def test_long_text_filters_unqualified_content_and_keeps_other_categories_order():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [
            {"text": "A" * 16, "confidence": 0.81},
            {"text": "B" * 16, "confidence": 0.91},
            {"text": "1234567A", "confidence": 0.9},
            {"text": "123", "confidence": 0.9},
            {"text": "12", "confidence": 0.9},
        ]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == ("B" * 16, "1234567A", "123", "12")
    assert result[4] == (0.91, 0.9, 0.9, 0.9)
    assert result[2] == (("frame-1",),) * 4


def test_no_reliable_long_text_requests_manual_review():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [{"text": "A" * 9, "confidence": 0.79}]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result[0] == ()
    assert result[3] == "没有可靠的长文本；没有可靠的 3 位文字；没有可靠的 2 位文字；没有可靠的 8 位文字"
