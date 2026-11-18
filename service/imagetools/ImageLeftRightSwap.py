from __future__ import annotations

import torch

try:
    from comfy.nodes import BaseNode
except ImportError:
    class BaseNode:  # 兼容独立运行 / 调试
        pass


class ImageLeftRightSwap(BaseNode):
    """
    图片左右互换 + 中线黑条
    1. 沿垂直中线把图片切成左右两半，互换位置再拼回（宽高不变）
    2. 以新图中线为中心，向左、右各填充 gap 像素的黑色竖条
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "输入图片，支持批次（多帧）"}),
                "gap": ("INT", {
                    "default": 20,
                    "min": 0,
                    "max": 4096,
                    "step": 1,
                    "tooltip": "从正中线向左、向右各填充黑色的像素数（总宽度 = gap × 2，0 = 不填充）",
                }),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "swap_and_fill"
    CATEGORY = "luy/图片处理"
    DESCRIPTION = "垂直中线切成左右两半并互换，随后在正中线向左右各填充指定像素宽度的黑色竖条"

    def swap_and_fill(self, image: torch.Tensor, gap: int = 20):
        if image.dim() == 3:  # (H, W, C) 容错
            image = image.unsqueeze(0)
        if image.dim() != 4:
            raise ValueError(
                f"输入图片应为 4D 张量 (batch, height, width, channels)，实际维度: {image.dim()}"
            )

        batch, height, width, channels = image.shape
        half = width // 2

        # 左右互换：右半 + 左半（宽度为奇数时右半多 1 像素，拼回后总宽度不变）
        swapped = torch.cat((image[:, :, half:, :], image[:, :, :half, :]), dim=2)

        gap = max(0, int(gap))
        if gap > 0 and width > 0:
            center = width // 2
            x0 = max(0, center - gap)
            x1 = min(width, center + gap)
            if x1 > x0:
                if channels == 4:
                    # RGBA：只把 RGB 涂黑，保留原 alpha，避免出现透明洞
                    swapped[:, :, x0:x1, :3] = 0.0
                else:
                    swapped[:, :, x0:x1, :] = 0.0

        return (swapped,)
