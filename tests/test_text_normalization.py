from types import SimpleNamespace

import pytest

import src.text_recognizer as text_recognizer_module


def create_recognized_line(text, confidence, bbox=None):
    """构造带坐标的模拟识别行。"""
    return {
        "text": text,
        "confidence": confidence,
        "bbox": bbox if bbox is not None else [0, 0, 80, 20],
    }


@pytest.mark.parametrize(
    "text",
    ["ab-12", "a.b12", "ab_12", "ab|12", "ab中12", "ab１２", "é12", "2449/8/ VEGA X 6EPJ1152"],
)
def test_normalize_text_rejects_entire_line_with_non_whitelisted_characters(text):
    assert text_recognizer_module.normalize_text(text) == ""


@pytest.mark.parametrize("text", ["ab 12", "\taB\n1\u00a02 ", "AB12"])
def test_normalize_text_removes_whitespace_and_uppercases_letters(text):
    assert text_recognizer_module.normalize_text(text) == "AB12"


def test_normalize_text_returns_empty_for_text_without_ascii_alphanumeric():
    assert text_recognizer_module.normalize_text(" -_。 ") == ""


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2449787 VEGA × 6EPJ1152", "2449787VEGAX6EPJ1152"),
        ("12345678×", "12345678X"),
        ("vega × 10×20", "VEGAX10X20"),
    ],
)
def test_normalize_text_maps_multiplication_sign_to_x_for_long_text(text, expected):
    assert text_recognizer_module.normalize_text(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "1234567×",
        " 1234567 × ",
        "12×",
        "1×",
        "2449/8/ VEGA × 6EPJ1152",
        "2449787-VEGA × 6EPJ1152",
    ],
)
def test_normalize_text_rejects_multiplication_sign_in_short_or_damaged_lines(text):
    assert text_recognizer_module.normalize_text(text) == ""


def test_long_text_with_multiplication_sign_votes_with_letter_x():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{
            "lines": [
                create_recognized_line("2449/8/ VEGA X 6EPJ1152", 0.91, [0, 0, 200, 20]),
                create_recognized_line("2449787 VEGA × 6EPJ1152", 0.98, [0, 30, 200, 50]),
                create_recognized_line("2449787 VEGA X 6EPJ1152", 0.96, [0, 60, 200, 80]),
                create_recognized_line("1234567×", 0.99, [250, 0, 330, 20]),
                create_recognized_line("1234567A", 0.95, [250, 30, 330, 50]),
            ],
        }],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == ("2449787VEGAX6EPJ1152", "1234567A")
    assert result.recognized_confidences == (0.98, 0.95)
    assert result.review_reason is None


def test_damaged_line_cannot_supply_confidence_for_valid_line_in_same_block():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{
            "lines": [
                create_recognized_line("1234-567 A", 0.99),
                create_recognized_line("1234567 a", 0.95, [0, 30, 80, 50]),
            ],
        }],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == ("1234567A",)
    assert result.recognized_confidences == (0.95,)


def test_empty_normalized_text_does_not_enter_candidate_statistics():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [create_recognized_line("- _ .", 0.99)]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == ()
    assert result.review_reason == "未识别出有效文字"


@pytest.mark.parametrize("character_length", [9, 16, 18, 20, 22])
def test_text_longer_than_eight_characters_is_long_text(character_length):
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    recognized_text = "A" * character_length
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [create_recognized_line(recognized_text, 0.9)]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == (recognized_text,)
    assert result.recognized_confidences == (0.9,)
    assert result.line_frame_ids == (("frame-1",),)


def test_eight_characters_are_not_long_text():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [create_recognized_line("1234567A", 0.9)]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == ("1234567A",)
    assert result.review_reason == "缺少 >8位"


def test_long_text_filters_low_confidence_before_voting():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    first_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    second_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-2")
    frame_results = [
        {
            "frame_id": "frame-1",
            "blocks": [{"lines": [create_recognized_line("A" * 22, 0.89999)]}],
        },
        {
            "frame_id": "frame-2",
            "blocks": [{"lines": [create_recognized_line("B" * 16, 0.9)]}],
        },
    ]

    result = recognizer.generate_final_text_and_images(
        frame_results,
        (first_frame, second_frame),
    )

    assert result.recognized_lines == ("B" * 16,)
    assert result.selected_frames == (second_frame,)
    assert result.recognized_confidences == (0.9,)


def test_long_text_prefers_more_votes_over_length_and_confidence():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    first_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    second_frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-2")
    frame_results = [
        {
            "frame_id": "frame-1",
            "blocks": [{"lines": [
                create_recognized_line("A" * 16, 0.9),
                create_recognized_line("A" * 16, 0.95, [0, 30, 80, 50]),
            ]}],
        },
        {
            "frame_id": "frame-2",
            "blocks": [{"lines": [create_recognized_line("B" * 22, 0.99)]}],
        },
    ]

    result = recognizer.generate_final_text_and_images(
        frame_results,
        (first_frame, second_frame),
    )

    assert result.recognized_lines == ("A" * 16,)
    assert result.selected_frames == (first_frame,)
    assert result.recognized_confidences == (0.95,)


def test_long_text_filters_unqualified_content_and_keeps_other_categories_order():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [
            create_recognized_line("A" * 16, 0.81),
            create_recognized_line("B" * 16, 0.91, [0, 30, 80, 50]),
            create_recognized_line("1234567A", 0.9, [100, 0, 150, 20]),
            create_recognized_line("123", 0.9, [170, 0, 200, 20]),
            create_recognized_line("12", 0.9, [220, 0, 240, 20]),
        ]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == ("B" * 16, "1234567A", "123", "12")
    assert result.recognized_confidences == (0.91, 0.9, 0.9, 0.9)
    assert result.line_frame_ids == (("frame-1",),) * 4


def test_no_reliable_long_text_requests_manual_review():
    recognizer = text_recognizer_module.TextRecognizer.__new__(text_recognizer_module.TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    frame = SimpleNamespace(cycle_id="cycle-1", frame_id="frame-1")
    frame_results = [{
        "frame_id": "frame-1",
        "blocks": [{"lines": [create_recognized_line("A" * 9, 0.79)]}],
    }]

    result = recognizer.generate_final_text_and_images(frame_results, (frame,))

    assert result.recognized_lines == ()
    assert result.review_reason == "未识别出有效文字"
