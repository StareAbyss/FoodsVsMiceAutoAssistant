"""整幅BGR画面质量检查；全像素计算，不用稀疏取样替代原有阈值。"""

import math

import cv2
import numpy as np


def bgr_global_std(image):
    """用通道内及通道间方差还原全部BGR元素的标准差，忽略BGRA的透明通道。

    Args:
        image: 非空uint8 BGR/BGRA截图；也支持非连续裁剪数组。

    Returns:
        float: 与``image[:, :, :3].std()``数学等价的总体标准差。
            接近业务阈值1时回退原算法，避免浮点舍入改变拒绝/接受判断。

    Raises:
        ValueError: 不是支持的截图数组，不能以缺失画面放行操作。
    """
    if (not isinstance(image, np.ndarray) or image.dtype != np.uint8 or image.ndim != 3 or
            image.shape[2] not in (3, 4) or not image.shape[0] or not image.shape[1]):
        raise ValueError("截图质量检查需要非空uint8 BGR/BGRA数组")
    means, deviations = cv2.meanStdDev(image)
    means, deviations = means[:3, 0], deviations[:3, 0]
    center = float(means.mean())
    variance = float(np.mean(deviations * deviations) + np.mean((means - center) ** 2))
    result = math.sqrt(max(0.0, variance))
    return float(image[:, :, :3].std()) if abs(result - 1.0) <= 1e-8 else result
