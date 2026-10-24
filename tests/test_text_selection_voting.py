"""验证正式文字终选的完整内容投票、证据关联和 8 位规则。"""

from types import SimpleNamespace

import pytest

from src.exceptions import OCRProcessingError
from src.text_recognizer import TextRecognizer


def select_text(frame_lines):
    """将分帧的模拟 REC 行交给正式文字终选，返回结果及原始帧。"""
    # 按输入顺序创建带周期身份的来源帧。
    frames = tuple(
        SimpleNamespace(cycle_id="cycle-1", frame_id=f"frame-{number}")
        for number in range(1, len(frame_lines) + 1)
    )

    # 保留每条 REC 行及其所在图片，不合并相同内容。
    frame_results = []
    for frame, lines in zip(frames, frame_lines):
        recognized_lines = [
            {
                "text": text,
                "confidence": confidence,
            }
            for text, confidence in lines
        ]
        frame_results.append({
            "frame_id": frame.frame_id,
            "blocks": [{"lines": recognized_lines}],
        })

    # 跳过模型初始化，执行生产代码中的完整终选。
    recognizer = TextRecognizer.__new__(TextRecognizer)
    recognizer.final_text_min_confidence = 0.9
    return (
        recognizer.generate_final_text_and_images(frame_results, frames),
        frames,
    )


@pytest.mark.parametrize(
    "winner, loser", [("ABCDEFGHI", "ABCDEFGHIJKLM"), ("001", "007"), ("14", "19")]
)
def test_majority_wins_over_higher_confidence_in_same_image(winner, loser):
    # 同图内每行独立计票，少数内容具有更高置信度。
    result, frames = select_text([[(winner, 0.9)] * 10 + [(loser, 0.99)] * 2])

    assert result[0] == (winner,)
    assert result[1] == frames
    assert result[4] == (0.9,)


@pytest.mark.parametrize("text", ["ABCDEFGHI", "001", "14"])
def test_single_qualified_vote_is_selected(text):
    result, frames = select_text([[(text, 0.95)]])

    assert result[0] == (text,)
    assert result[1] == frames
    assert result[2] == (("frame-1",),)
    assert result[4] == (0.95,)


@pytest.mark.parametrize(
    "category, first_text, second_text",
    [(">8 位", "ABCDEFGHI", "BCDEFGHIJ"), ("3 位", "001", "007"), ("2 位", "14", "19")],
)
def test_tied_votes_require_review_regardless_of_confidence(category, first_text, second_text):
    result, frames = select_text([[(second_text, 0.99), (first_text, 0.95)]])

    assert result[0] == ()
    assert result[1] == ()
    assert result[2] == ()
    assert result[4] == ()
    assert (
        f"{category}文字存在冲突，最高票数并列："
        f"{first_text}（1 票）、{second_text}（1 票），无法确定最终结果。"
    ) in result[3]


@pytest.mark.parametrize("reverse_order", [False, True])
def test_review_lists_only_highest_ties_in_stable_order(reverse_order):
    # 三个最高票内容并列，低票内容不进入冲突说明。
    lines = [("011", 0.95), ("007", 0.96), ("001", 0.97)] * 2 + [("099", 0.99)]
    result, frames = select_text([list(reversed(lines)) if reverse_order else lines])

    assert result[0] == ()
    assert (
        "3 位文字存在冲突，最高票数并列："
        "001（2 票）、007（2 票）、011（2 票），无法确定最终结果。"
    ) in result[3]
    assert "099" not in result[3]


@pytest.mark.parametrize(
    "accepted, rejected", [("ABCDEFGHI", "BCDEFGHIJ"), ("001", "007"), ("14", "19")]
)
def test_confidence_threshold_includes_exactly_point_nine(accepted, rejected):
    result, frames = select_text([[(rejected, 0.89999)] * 10, [(accepted, 0.9)]])

    assert result[0] == (accepted,)
    assert result[1] == (frames[1],)
    assert result[4] == (0.9,)


@pytest.mark.parametrize(
    "text, reason",
    [("ABCDEFGHI", "没有可靠的长文本"), ("001", "3 位文字最高置信度不足"), ("14", "2 位文字最高置信度不足")],
)
def test_no_qualified_votes_keeps_existing_review_reason(text, reason):
    result, frames = select_text([[(text, 0.89999), (text, 0.8)]])

    assert result[0] == ()
    assert result[1] == ()
    assert reason in result[3]


def test_normalized_full_contents_share_votes_without_combining_characters():
    # 清洗后两行内容一致，其他内容分别计票。
    result, frames = select_text([[
        ("ab-c def ghi", 0.91), ("ABCDEFGHI", 0.92), ("ABCDXXXXX", 0.99),
        ("0-0 1", 0.93), ("001", 0.94), ("007", 0.99),
        ("1-4", 0.95), ("14", 0.96), ("19", 0.99),
    ]])

    assert result[0] == ("ABCDEFGHI", "001", "14")
    assert result[4] == (0.92, 0.94, 0.96)
    assert result[1] == frames


def test_winner_confidence_and_actual_source_stay_aligned_and_images_are_deduplicated():
    # 多帧支持同一内容，最高置信度相同的来源保留先出现的图片。
    result, frames = select_text([
        [("ABCDEFGHI", 0.9), ("001", 0.91), ("14", 0.97)],
        [("ABCDEFGHI", 0.96), ("001", 0.95), ("1234567A", 0.95)],
        [("ABCDEFGHI", 0.96), ("001", 0.95), ("14", 0.92), ("007", 0.99)],
    ])

    assert result[0] == ("ABCDEFGHI", "1234567A", "001", "14")
    assert result[4] == (0.96, 0.95, 0.95, 0.97)
    assert result[2] == (("frame-2",), ("frame-2",), ("frame-2",), ("frame-1",))
    assert result[1] == (frames[1], frames[0])
    assert result[3] is None


def test_tied_category_preserves_other_categories_and_their_evidence():
    result, frames = select_text([
        [("ABCDEFGHI", 0.95), ("1234567A", 0.9), ("001", 0.95)],
        [("007", 0.99), ("14", 0.9)],
    ])

    assert result[0] == ("ABCDEFGHI", "1234567A", "14")
    assert result[4] == (0.95, 0.9, 0.9)
    assert result[2] == (("frame-1",), ("frame-1",), ("frame-2",))
    assert result[1] == frames
    assert result[3] == "3 位文字存在冲突，最高票数并列：001（1 票）、007（1 票），无法确定最终结果。"


def test_multiple_conflicts_follow_existing_reason_merge_order():
    result, frames = select_text([[
        ("BCDEFGHIJ", 0.95), ("ABCDEFGHI", 0.96), ("007", 0.95), ("001", 0.96),
        ("19", 0.95), ("14", 0.96), ("1234567A", 0.9),
    ]])

    assert result[0] == ("1234567A",)
    assert result[3].split("；") == [
        ">8 位文字存在冲突，最高票数并列：ABCDEFGHI（1 票）、BCDEFGHIJ（1 票），无法确定最终结果。",
        "3 位文字存在冲突，最高票数并列：001（1 票）、007（1 票），无法确定最终结果。",
        "2 位文字存在冲突，最高票数并列：14（1 票）、19（1 票），无法确定最终结果。",
    ]


@pytest.mark.parametrize("text", ["ABCDEFGHI", "001", "14", "1234567A"])
@pytest.mark.parametrize("confidence", [True, None, "0.99", float("nan"), float("inf"), -float("inf")])
def test_invalid_model_confidence_still_raises(text, confidence):
    with pytest.raises(OCRProcessingError, match="置信度不是有限数值"):
        select_text([[(text, 0.95), (text, confidence)]])


def test_invalid_lengths_and_non_numeric_short_text_are_excluded():
    result, frames = select_text([[
        ("A1", 0.99), ("1A2", 0.99), ("1", 0.99), ("1234", 0.99),
        ("12345678", 0.99), ("ABCDEFGH", 0.99),
    ]])

    assert result[0] == ()
    assert "没有格式正确的 3 位文字" in result[3]
    assert "没有格式正确的 2 位文字" in result[3]
    assert "没有可靠的 8 位文字" in result[3]


def test_eight_character_deduplication_sequence_and_shared_evidence_unchanged():
    # 8 位使用统一门槛，保留去重、连续编号和共同证据图片。
    result, frames = select_text([
        [("1234567A", 0.9), ("1234568A", 0.91), ("1234569A", 0.89999)],
        [("1234567A", 0.95), ("9999999B", 0.99), ("12345678", 1.0)],
    ])

    assert result[0] == ("1234567A", "1234568A")
    assert result[4] == (0.95, 0.91)
    assert result[2] == (("frame-2",), ("frame-2",))
    assert result[1] == (frames[1],)


def test_eight_character_candidate_at_unified_threshold_is_preserved():
    result, frames = select_text([[("1234567A", 0.9), ("1234568A", 0.89999)]])

    assert result[0] == ("1234567A",)
    assert result[4] == (0.9,)
    assert result[1] == frames


def test_low_confidence_duplicate_does_not_take_eight_character_sort_position():
    # 第一张图片中的低置信度编号不应占据后续同分候选的排序位置。
    result, frames = select_text([
        [("0000001A", 0.5)],
        [("0000010B", 0.95), ("0000020C", 0.95), ("0000030D", 0.95)],
        [("0000001A", 0.95)],
    ])

    # 没有连续编号时，按合格候选首次出现的顺序保留前三条。
    assert result[0] == ("0000010B", "0000020C", "0000030D")
    assert result[4] == (0.95,) * 3
    assert result[2] == (("frame-2",),) * 3
    assert result[1] == (frames[1],)


def test_review_reasons_keep_category_order_after_shared_filtering():
    # 长文字进入投票后并列，其他类别在统一过滤阶段即缺少可靠候选。
    result, frames = select_text([[
        ("ABCDEFGHI", 0.95), ("BCDEFGHIJ", 0.95), ("001", 0.89999),
        ("A1", 0.99), ("1234567A", 0.89999),
    ]])

    assert result[0] == ()
    assert result[3].split("；") == [
        ">8 位文字存在冲突，最高票数并列：ABCDEFGHI（1 票）、BCDEFGHIJ（1 票），无法确定最终结果。",
        "3 位文字最高置信度不足",
        "没有格式正确的 2 位文字",
        "没有可靠的 8 位文字",
    ]
