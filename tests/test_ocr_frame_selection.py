import pytest

from src.text_recognizer import select_frame_indices


@pytest.mark.parametrize(
    ("frame_count", "expected_indices"),
    [
        (0, []),
        (1, [0]),
        (23, list(range(23))),
        (24, list(range(24))),
        (25, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24]),
        (30, [0, 1, 3, 4, 5, 6, 8, 9, 10, 11, 13, 14, 15, 16, 18, 19, 20, 21, 23, 24, 25, 26, 28, 29]),
        (41, [0, 2, 4, 5, 7, 9, 11, 12, 14, 16, 17, 19, 21, 23, 24, 26, 28, 29, 31, 33, 35, 36, 38, 40]),
        (48, list(range(1, 48, 2))),
        (49, list(range(1, 48, 2))),
        (150, [3, 9, 15, 21, 28, 34, 40, 46, 53, 59, 65, 71, 78, 84, 90, 96, 103, 109, 115, 121, 128, 134, 140, 146]),
    ],
)
def test_select_frame_indices_returns_expected_uniform_indices(frame_count, expected_indices):
    assert select_frame_indices(frame_count) == expected_indices


@pytest.mark.parametrize("frame_count", [25, 30, 41, 48, 49, 150])
def test_select_frame_indices_returns_24_legal_sorted_unique_indices(frame_count):
    indices = select_frame_indices(frame_count)

    assert len(indices) == 24
    assert indices == sorted(set(indices))
    assert all(0 <= index < frame_count for index in indices)

    # 相邻索引的间隔只相差至多一个位置，中点取整误差小于一。
    gaps = [right - left for left, right in zip(indices, indices[1:])]
    assert max(gaps) - min(gaps) <= 1
    for position, index in enumerate(indices):
        midpoint = (position + .5) * frame_count / 24
        assert 0 <= midpoint - index < 1
