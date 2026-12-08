"""验证正式文字终选的完整内容投票、证据关联和复核规则。"""

from types import SimpleNamespace

import pytest

from src.exceptions import OCRProcessingError
from src.text_recognizer import TextRecognizer, normalize_text


def select_text(frame_lines, *, frame_bounds=None):
    """将分帧的模拟 REC 行交给正式文字终选，返回结果及原始帧。"""
    # 按输入顺序创建带周期身份的来源帧。
    frames = tuple(
        SimpleNamespace(cycle_id="cycle-1", frame_id=f"frame-{number}")
        for number in range(1, len(frame_lines) + 1)
    )

    # 默认给四类文字各自一列，指定坐标时使用传入的横向范围。
    left_by_length = {
        8: 80,
        3: 160,
        2: 240,
    }
    frame_results = []
    for frame_index, (frame, lines) in enumerate(zip(frames, frame_lines)):
        recognized_lines = []
        for line_index, (text, confidence) in enumerate(lines):
            left = left_by_length.get(len(normalize_text(text)), 0)
            right = left + 40
            if frame_bounds is not None:
                left, right = frame_bounds[frame_index][line_index]

            # 每条模拟行放入独立的 OCR block。
            top = line_index * 100
            recognized_lines.append({
                "text": text,
                "confidence": confidence,
                "bbox": [left, top, right, top + 20],
            })

        frame_results.append({
            "frame_id": frame.frame_id,
            "blocks": [{"lines": [line]} for line in recognized_lines],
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

    assert result.recognized_lines == (winner,)
    assert result.selected_frames == frames
    assert result.recognized_confidences == (0.9,)


@pytest.mark.parametrize("text", ["ABCDEFGHI", "001", "14"])
def test_single_qualified_vote_is_selected(text):
    result, frames = select_text([[(text, 0.95)]])

    assert result.recognized_lines == (text,)
    assert result.selected_frames == frames
    assert result.line_frame_ids == (("frame-1",),)
    assert result.recognized_confidences == (0.95,)


@pytest.mark.parametrize(
    "first, second, review_reason",
    [
        ("ABCDEFGHI", "BCDEFGHIJ", "缺少 8位"),
        ("001", "007", "缺少 >8位；缺少 8位"),
        ("14", "19", "缺少 >8位；缺少 8位"),
    ],
)
@pytest.mark.parametrize("higher_score", [False, True])
def test_tied_votes_choose_confidence_then_text_and_actual_frame(first, second, review_reason, higher_score):
    result, frames = select_text([[(second, 0.99)], [(first, 0.95 if higher_score else 0.99)]])
    winner = second if higher_score else first
    source = frames[0] if higher_score else frames[1]
    assert result.recognized_lines == (winner,)
    assert result.selected_frames == (source,)
    assert result.line_frame_ids == ((source.frame_id,),)
    assert result.recognized_confidences == (0.99,)
    assert result.review_reason == review_reason


@pytest.mark.parametrize("reverse_order", [False, True])
def test_higher_confidence_cannot_outweigh_vote_count(reverse_order):
    lines = [("011", 0.95), ("007", 0.96), ("001", 0.97)] * 2 + [("099", 0.99)]
    result, _ = select_text([list(reversed(lines)) if reverse_order else lines])
    assert result.recognized_lines == ("001",)
    assert result.review_reason == "缺少 >8位；缺少 8位"


@pytest.mark.parametrize(
    "accepted, rejected", [("ABCDEFGHI", "BCDEFGHIJ"), ("001", "007"), ("14", "19")]
)
def test_confidence_threshold_includes_exactly_point_nine(accepted, rejected):
    result, frames = select_text([[(rejected, 0.89999)] * 10, [(accepted, 0.9)]])

    assert result.recognized_lines == (accepted,)
    assert result.selected_frames == (frames[1],)
    assert result.recognized_confidences == (0.9,)


@pytest.mark.parametrize("text", ["ABCDEFGHI", "001", "14"])
def test_no_qualified_votes_summarizes_all_missing_categories(text):
    result, frames = select_text([[(text, 0.89999), (text, 0.8)]])

    assert result.recognized_lines == ()
    assert result.selected_frames == ()
    assert result.review_reason == "未识别出有效文字"


def test_damaged_lines_are_excluded_before_tiebreaking():
    # 每类只有两条完好行，各得一票。
    result, _ = select_text([[
        ("ab-c def ghi", 0.91), ("ABCDEFGHI", 0.92), ("ABCDXXXXX", 0.99),
        ("0-0 1", 0.93), ("001", 0.94), ("007", 0.99),
        ("1-4", 0.95), ("14", 0.96), ("19", 0.99),
    ]])

    assert result.recognized_lines == ("ABCDXXXXX", "007", "19")
    assert result.backup_lines == ("ABCDEFGHI",)
    assert result.review_reason == "缺少 8位"


def test_winner_confidence_and_actual_source_stay_aligned_and_images_are_deduplicated():
    # 多帧支持同一内容，最高置信度相同的来源保留先出现的图片。
    result, frames = select_text([
        [("ABCDEFGHI", 0.9), ("001", 0.91), ("14", 0.97)],
        [("ABCDEFGHI", 0.96), ("001", 0.95), ("1234567A", 0.95)],
        [("ABCDEFGHI", 0.96), ("001", 0.95), ("14", 0.92), ("007", 0.99)],
    ])

    assert result.recognized_lines == ("ABCDEFGHI", "1234567A", "001", "14")
    assert result.recognized_confidences == (0.96, 0.95, 0.95, 0.97)
    assert result.line_frame_ids == (("frame-2",), ("frame-2",), ("frame-2",), ("frame-1",))
    assert result.selected_frames == (frames[1], frames[0])
    assert result.review_reason is None


def test_tied_category_preserves_other_categories_and_their_evidence():
    result, frames = select_text([
        [("ABCDEFGHI", 0.95), ("1234567A", 0.9), ("001", 0.95)],
        [("007", 0.99), ("14", 0.9)],
    ])

    assert result.recognized_lines == ("ABCDEFGHI", "1234567A", "007", "14")
    assert result.recognized_confidences == (0.95, 0.9, 0.99, 0.9)
    assert result.line_frame_ids == (("frame-1",), ("frame-1",), ("frame-2",), ("frame-2",))
    assert result.selected_frames == frames
    assert result.review_reason is None


def test_tied_categories_select_official_lines_in_display_order():
    result, frames = select_text([[
        ("BCDEFGHIJ", 0.95), ("ABCDEFGHI", 0.96), ("007", 0.95), ("001", 0.96),
        ("19", 0.95), ("14", 0.96), ("1234567A", 0.9),
    ]])

    assert result.recognized_lines == ("ABCDEFGHI", "1234567A", "001", "14")
    assert result.backup_lines == ("BCDEFGHIJ",)
    assert result.review_reason is None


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

    assert result.recognized_lines == ()
    assert result.review_reason == "未识别出有效文字"


def test_eight_character_winners_keep_nonconsecutive_numbers_and_actual_evidence():
    # 两个相邻编号和一个远端编号分别使用自身最高置信度来源。
    result, frames = select_text([
        [("1234567A", 0.9), ("1234568A", 0.91), ("1234569A", 0.89999)],
        [("1234567A", 0.95), ("9999999B", 0.99), ("12345678", 1.0)],
    ])

    assert result.recognized_lines == ("1234567A", "1234568A", "9999999B")
    assert result.recognized_confidences == (0.95, 0.91, 0.99)
    assert result.line_frame_ids == (("frame-2",), ("frame-1",), ("frame-2",))
    assert result.selected_frames == (frames[1], frames[0])


def test_eight_character_candidate_at_unified_threshold_is_preserved():
    result, frames = select_text([[("1234567A", 0.9), ("1234568A", 0.89999)]])

    assert result.recognized_lines == ("1234567A",)
    assert result.recognized_confidences == (0.9,)
    assert result.selected_frames == frames


def test_low_confidence_duplicate_does_not_supply_eight_character_evidence():
    # 第一张图片中的低置信度编号不作为后续合格编号的证据。
    result, frames = select_text([
        [("0000001A", 0.5)],
        [("0000010B", 0.95), ("0000020C", 0.95), ("0000030D", 0.95)],
        [("0000001A", 0.95)],
    ])

    # 所有不连续编号按完整编号升序输出，各自保留实际来源。
    assert result.recognized_lines == ("0000001A", "0000010B", "0000020C", "0000030D")
    assert result.recognized_confidences == (0.95,) * 4
    assert result.line_frame_ids == (("frame-3",), ("frame-2",), ("frame-2",), ("frame-2",))
    assert result.selected_frames == (frames[2], frames[1])


@pytest.mark.parametrize(
    "challenger_lines, winner, confidence",
    [
        ([("9000000A", 0.92)] * 5 + [("0000001A", 0.99)], "9000000A", 0.92),
        (
            [("9000000A", 0.9), ("9000000A", 0.99)] + [("0000001A", 0.95)] * 2,
            "9000000A",
            0.99,
        ),
        ([("0000001B", 0.95), ("0000001A", 0.95)], "0000001A", 0.95),
        (
            [("4226152-e", 0.9), ("4226152 E", 0.91), ("4226152E", 0.92)]
            + [("0000001A", 0.99)] * 2,
            "0000001A",
            0.99,
        ),
        (
            [("0000001A", 0.89999)] * 10
            + [("0000001A", 0.99), ("9000000A", 0.9), ("9000000A", 0.9)],
            "9000000A",
            0.9,
        ),
    ],
    ids=["count", "confidence", "text", "normalization", "filter_before_count"],
)
@pytest.mark.parametrize("reverse_order", [False, True])
def test_eight_character_ranking_at_six_result_limit(
    challenger_lines,
    winner,
    confidence,
    reverse_order,
):
    # 五个高票编号占据前五名，另外两个编号争夺最后一个名额。
    leading_texts = tuple(f"{number * 1000000:07d}A" for number in range(1, 6))
    leading_lines = [(text, 0.99) for text in leading_texts for occurrence in range(10)]
    lines = leading_lines + challenger_lines
    result, frames = select_text([list(reversed(lines)) if reverse_order else lines])

    # 先验证入选内容，再验证保存顺序及对应置信度。
    expected_texts = tuple(sorted((*leading_texts, winner)))
    assert result.recognized_lines == expected_texts
    assert result.recognized_confidences == tuple(
        confidence if text == winner else 0.99 for text in expected_texts
    )
    assert result.line_frame_ids == (("frame-1",),) * 6
    assert result.selected_frames == frames
    assert result.review_reason == "缺少 >8位"


@pytest.mark.parametrize("candidate_count", [0, 1, 5, 6, 7])
def test_eight_character_count_limit_preserves_review_behavior(candidate_count):
    # 其他类别各有唯一结果，8 位编号全部不连续且完全同分。
    texts = tuple(f"{number * 10:07d}A" for number in range(candidate_count))
    lines = [(text, 0.95) for text in reversed(texts)]
    lines.extend([("ABCDEFGHI", 0.96), ("001", 0.97), ("14", 0.98)])
    result, frames = select_text([lines])

    # 长码已经入选，八位编号最多保留六个，缺少编号时增加复核原因。
    selected_count = min(candidate_count, 6)
    assert result.recognized_lines == ("ABCDEFGHI", *texts[:6], "001", "14")
    assert result.recognized_confidences == (0.96, *((0.95,) * selected_count), 0.97, 0.98)
    assert result.line_frame_ids == (("frame-1",),) * (selected_count + 3)
    assert result.selected_frames == frames
    assert result.review_reason == ("缺少 8位" if candidate_count == 0 else None)


@pytest.mark.parametrize(
    "invalid_text",
    ["123456A", "12345678A", "A1234567", "123A5678", "12345678", "ABCDEFGH"],
)
def test_invalid_eight_character_format_cannot_take_a_result_slot(invalid_text):
    # 六个合格编号与多条错误长度或错误位置的候选同时输入。
    texts = tuple(f"{number * 10:07d}A" for number in range(6))
    lines = [(text, 0.9) for text in texts] + [(invalid_text, 0.99)] * 10
    result, frames = select_text([lines])

    # 长于八位的内容仍归入长文本，其余错误格式不产生结果。
    expected_long_texts = (invalid_text,) if len(invalid_text) > 8 else ()
    assert result.recognized_lines == (*expected_long_texts, *texts)
    assert result.recognized_confidences == (0.99,) * len(expected_long_texts) + (0.9,) * 6
    assert result.line_frame_ids == (("frame-1",),) * len(result.recognized_lines)
    assert result.selected_frames == frames


def test_eight_character_evidence_ties_keep_first_source_and_frame_order():
    # 同一编号跨帧出现，最高分并列时保留原始输入中最早的来源。
    result, frames = select_text([
        [("0000000Z", 0.91), ("0000010B", 0.999123)],
        [("0000000Z", 0.987654), ("0000000A", 0.95)],
        [("0000000Z", 0.987654), ("0000000A", 0.95), ("0000010B", 0.999123)],
    ])

    # 按数字及末尾字母升序对齐文字、原始分数和来源，重复图片只保存一次。
    assert result.recognized_lines == ("0000000A", "0000000Z", "0000010B")
    assert result.recognized_confidences == (0.95, 0.987654, 0.999123)
    assert result.line_frame_ids == (("frame-2",), ("frame-2",), ("frame-1",))
    assert result.selected_frames == (frames[1], frames[0])


def test_missing_serial_preserves_tied_long_text_winner_and_backup():
    # 长文字进入投票后并列，其他类别在统一过滤阶段即缺少可靠候选。
    result, frames = select_text([[
        ("ABCDEFGHI", 0.95), ("BCDEFGHIJ", 0.95), ("001", 0.89999),
        ("A1", 0.99), ("1234567A", 0.89999),
    ]])

    assert result.recognized_lines == ("ABCDEFGHI",)
    assert result.backup_lines == ("BCDEFGHIJ",)
    assert result.review_reason == "缺少 8位"


@pytest.mark.parametrize("bridge", [("001", 0.89), ("AB", 0.99), ("0/01", 0.99)])
def test_unqualified_bridge_cannot_join_two_columns(bridge):
    # 中间框未通过单行检查，两端仍各自归列。
    result, _ = select_text(
        [[("ABCDEFGHI", 0.99), bridge, ("14", 0.99)]],
        frame_bounds=[[(0, 100), (80, 120), (100, 160)]],
    )
    assert result.recognized_lines == ("ABCDEFGHI", "14")


@pytest.mark.parametrize("right_edge, expected", [(120, ("001",)), (119, ("001", "14"))])
def test_qualified_bridge_joins_at_half_width_across_separate_blocks(right_edge, expected):
    # 窄桥接框和左框同属 3 位，右框达到半宽重叠时才并入该列。
    result, _ = select_text(
        [[("001", 0.9), ("001", 0.9), ("14", 0.99)]],
        frame_bounds=[[(0, 100), (80, right_edge), (100, 160)]],
    )
    assert result.recognized_lines == expected


def test_narrow_rows_vote_even_inside_a_much_wider_box():
    result, _ = select_text(
        [[("ABCD12345", 0.99), ("007", 0.9), ("007", 0.92)]],
        frame_bounds=[[(0, 100), (21, 40), (21, 40)]],
    )
    assert result.recognized_lines == ("007",)


def test_zero_and_negative_width_boxes_are_discarded():
    result, _ = select_text(
        [[("ABCDEFGHI", 0.95), ("1234567A", 0.99), ("007", 0.99)]],
        frame_bounds=[[(0, 40), (40, 40), (80, 70)]],
    )
    assert result.recognized_lines == ("ABCDEFGHI",)


@pytest.mark.parametrize(
    "lines, expected",
    [
        ([("001", 0.9), ("001", 0.91), ("14", 0.99), ("1234567A", 0.99)], ("ABCDEFGHI", "001")),
        ([("001", 0.9), ("14", 0.99)], ("ABCDEFGHI",)),
        ([("001", 0.9)] * 2 + [("14", 0.99)] * 2 + [("1234567A", 0.99)], ("ABCDEFGHI",)),
    ],
    ids=["unique-highest-count", "two-way-tie", "tie-with-lower-count"],
)
def test_majority_or_tie_affects_only_its_own_column(lines, expected):
    # 在邻列保留独立的长文字。
    result, _ = select_text(
        [lines + [("ABCDEFGHI", 0.98)]],
        frame_bounds=[[(0, 40)] * len(lines) + [(70, 110)]],
    )
    assert result.recognized_lines == expected


@pytest.mark.parametrize("row_count", [1, 2])
def test_separate_columns_can_repeat_categories_or_appear_in_any_order(row_count):
    # 两个独立列的 001 各投一票，合计胜过另一列的 007。
    texts = ["14", "001", "ABCDEFGHI", "007", "001", "1234567A"]
    lines = [(text, 0.95) for text in texts for _ in range(row_count)]
    bounds = [(index * 60, index * 60 + 40) for index in range(len(texts)) for _ in range(row_count)]
    result, _ = select_text([lines], frame_bounds=[bounds])
    assert result.recognized_lines == ("ABCDEFGHI", "1234567A", "001", "14")
    assert result.review_reason is None


@pytest.mark.parametrize(
    "texts, expected_reason",
    [
        ((), "未识别出有效文字"),
        (("1234567A",), "缺少 >8位"),
        (("BATCH000A",), "缺少 8位"),
        (("003",), "缺少 >8位；缺少 8位"),
        (("14",), "缺少 >8位；缺少 8位"),
        (("BATCH000A", "1234567A"), None),
        (("BATCH000A", "1234567A", "003"), None),
        (("BATCH000A", "1234567A", "14"), None),
        (("BATCH000A", "1234567A", "003", "14"), None),
    ],
)
def test_review_requires_both_long_text_and_eight_character_number(texts, expected_reason):
    result, _ = select_text([[(text, 0.95) for text in texts]])

    assert result.recognized_lines == texts
    assert result.review_reason == expected_reason


def test_long_text_losing_its_column_vote_does_not_satisfy_review_requirement():
    result, _ = select_text(
        [[("BATCH000A", 0.99), ("003", 0.95), ("003", 0.95), ("1234567A", 0.95)]],
        frame_bounds=[[(0, 40), (0, 40), (0, 40), (60, 100)]],
    )

    assert result.recognized_lines == ("1234567A", "003")
    assert result.review_reason == "缺少 >8位"


def test_backup_limits_ranking_and_evidence_are_independent():
    # 正式长文本和六个编号在第一张图获得足够票数。
    serials = [f"{number:07d}A" for number in range(1, 7)]
    official_lines = [(text, 0.90) for text in ["BATCH000A", *serials, "003", "14"]] * 4

    # 第二张图提供落选项，同时覆盖票数、置信度和同分文字顺序。
    backups = (
        [("0000007A", 0.96), ("BATCH000B", 0.91)] * 3
        + [("BATCH000C", 0.97), ("0000008A", 0.95)] * 2
        + [("0000010A", 0.99), ("0000009A", 0.99), ("BATCH000E", 0.98), ("BATCH000D", 0.98)]
        + [("007", 0.99), ("15", 0.99), ("INVALID8", 0.99), ("TOOLOW000", 0.89)]
    )
    result, frames = select_text([official_lines, backups])

    # 每类各留三条，两类合并后仍按实际票序排列。
    assert result.recognized_lines == ("BATCH000A", *serials, "003", "14")
    assert result.backup_lines == ("0000007A", "BATCH000B", "BATCH000C", "0000008A", "0000009A", "BATCH000D")
    assert result.selected_frames == (frames[0],)
    assert result.line_frame_ids == ((frames[0].frame_id,),) * len(result.recognized_lines)
    assert result.review_reason is None


def test_column_rejection_precedes_backup_selection():
    result, _ = select_text(
        [[("BATCH000A", 0.9), ("1234567A", 0.9)], [("BATCH000B", 0.99), ("14", 0.99)]],
        frame_bounds=[[(0, 40), (60, 100)], [(0, 40), (0, 40)]],
    )
    assert result.recognized_lines == ("BATCH000A", "1234567A")
    assert result.backup_lines == ()
