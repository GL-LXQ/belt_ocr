from math import ceil
from pathlib import Path
import cv2
import numpy as np

#True: 边缘存在疑似文字
def should_exclude(
    image: np.ndarray,
    *,
    edge_ratio: float = 0.03,
    belt_y: tuple[int, int] | None = None,
    debug_path: str | Path | None = None,
) -> bool:
    #合法性检测
    gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY) if image.ndim == 3 else image
    if not 0 < edge_ratio < 0.5:
        raise ValueError("edge_ratio 必须大于 0 且小于 0.5")
    height, width = gray.shape
    top, bottom = belt_y
    if not 0 <= top < bottom <= height:
        raise ValueError("belt_y 必须是有效的 (上边, 下边) 像素行范围")

    #可调参数  主要就是调这些
    band = gray[top:bottom]  #剪裁 
    sigma = max(2.0, width / 160) #高斯模糊标准差 现在可能有点小 后续可以调到 3 5 8
    edge_width = max(4, round(width * edge_ratio)) # 左右边缘各检测多少像素

    min_height = max(4, round(height * 0.006)) # 连通域最小高度
    min_area = max(6, round(20 * (width / 1280) ** 2)) # 连通域最小面积
    halo = ceil(5 * sigma)
    debug = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR) if debug_path is not None else None
    hits = []

    #算法简单来说就是 高斯模糊去除背景 然后二值化 然后连通域分析 满足阈值就认定是字符。
    for left in (True, False):
  
        region = band[:, :edge_width + halo] if left else band[:, -edge_width - halo:]
        blurred = cv2.GaussianBlur(region, (0, 0), sigma)
        contrast = cv2.subtract(region, blurred)
        edge = contrast[:, :edge_width] if left else contrast[:, -edge_width:]
        side = np.uint8(edge > 35)
        offset = 0 if left else width - edge_width
        if debug is not None:
            debug_side = debug[top:bottom, offset:offset + edge_width]
            debug_side[side != 0] = (255, 255, 0)
        _, _, stats, _ = cv2.connectedComponentsWithStats(side)
        for x, y, component_width, component_height, area in stats[1:]:
            if (
                area >= min_area
                and component_height >= min_height
                and component_width <= 2 * component_height
            ):
                if debug is None:
                    return True
                hits.append((offset + x, top + y, component_width, component_height))


    #用来调试的 以后确认好参数了 可以直接删除掉
    if debug is not None:
        green = (0, 255, 0)
        for x in (edge_width, width - edge_width):
            cv2.line(debug, (x, top), (x, bottom - 1), green, 1)
        for y in (top, bottom - 1):
            cv2.line(debug, (0, y), (width - 1, y), green, 1)
        for x, y, box_width, box_height in hits:
            cv2.rectangle(
                debug, (x, y), (x + box_width - 1, y + box_height - 1),
                (0, 0, 255), 2,
            )
        _write_debug(debug_path, debug)
    return bool(hits)


def _write_debug(path: str | Path, image: np.ndarray) -> None:
    suffix = Path(path).suffix.lower()
    ok, encoded = cv2.imencode(suffix, image)

    if not ok:
        raise ValueError(f"调试图编码失败：{path}")

    encoded.tofile(str(path))