from __future__ import annotations

import json

import torch
import torch.nn.functional as F

from tile_utils import INFO_VERSION, ceil8, grid_positions, pick_axis

try:
    from comfy.nodes import BaseNode
except ImportError:
    class BaseNode:
        pass


PAD_MODES = ["边缘复制", "镜像"]


class ImageTileSplit(BaseNode):
    """
    分块裁切：把任意尺寸图片切成若干「工作流能吃的块尺寸」的小图（带重叠），
    供逐块放大后交给「图片分块合并」拼回大图。

    - 自动模式：按 8 的倍数挑最省算力的块尺寸（不写死 1024）
    - 尺寸不够一块时向右/下补边（边缘复制 / 镜像），合并时再精确裁掉
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "原图，支持批次（多张各自分块，块按图顺序排成一批）"}),
                "overlap": ("INT", {
                    "default": 128, "min": 0, "max": 1024, "step": 8,
                    "tooltip": "相邻块的最小重叠（原图像素）。建议 ≥ 块尺寸的 1/8；越大接缝越稳、计算越贵",
                }),
                "tile_mode": (["自动(最少浪费)", "固定尺寸"], {
                    "tooltip": "自动：按上面 overlap 与下面 max_tile 求最省的块尺寸；固定：用 tile_width/tile_height",
                }),
                "max_tile": ("INT", {
                    "default": 1024, "min": 64, "max": 8192, "step": 8,
                    "tooltip": "自动模式的块尺寸上限（= 放大工作流能吃的最大边长）",
                }),
                "tile_width": ("INT", {"default": 1024, "min": 64, "max": 8192, "step": 8,
                                       "tooltip": "固定尺寸模式的块宽"}),
                "tile_height": ("INT", {"default": 1024, "min": 64, "max": 8192, "step": 8,
                                        "tooltip": "固定尺寸模式的块高"}),
                "min_tile": ("INT", {"default": 512, "min": 8, "max": 4096, "step": 8,
                                     "tooltip": "自动模式的块尺寸下限（小图会被补边到这个尺寸）"}),
                "pad_mode": (PAD_MODES, {"tooltip": "补边方式；结果会被合并节点精确裁掉，只有块内部的填充会参与放大"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "STRING", "IMAGE")
    RETURN_NAMES = ("tiles", "tiles_info", "source")
    FUNCTION = "split"
    CATEGORY = "luy/图片处理"
    DESCRIPTION = "把任意尺寸图片切成带重叠的等尺寸小块（8 倍数对齐，最少浪费），供逐块放大后再合并"

    def split(self, image: torch.Tensor, overlap: int = 128, tile_mode: str = "自动(最少浪费)",
              max_tile: int = 1024, tile_width: int = 1024, tile_height: int = 1024,
              min_tile: int = 512, pad_mode: str = "边缘复制"):

        if image.dim() == 3:
            image = image.unsqueeze(0)
        if image.dim() != 4:
            raise ValueError(f"输入图片应为 4D 张量 (batch, h, w, c)，实际维度 {image.dim()}")

        batch, src_h, src_w, _ = image.shape

        if tile_mode == "固定尺寸":
            tw = ceil8(tile_width)
            th = ceil8(tile_height)
            if overlap >= min(tw, th):
                raise ValueError(f"overlap({overlap}) 必须小于块尺寸（{tw}x{th}）")
        else:
            _, tw = pick_axis(src_w, overlap, max_tile, min_tile)
            _, th = pick_axis(src_h, overlap, max_tile, min_tile)

        xs = grid_positions(src_w, tw, overlap)
        ys = grid_positions(src_h, th, overlap)
        pad_w = max(src_w, xs[-1] + tw)
        pad_h = max(src_h, ys[-1] + th)

        if pad_w > src_w or pad_h > src_h:
            pw = pad_w - src_w
            ph = pad_h - src_h
            if pad_mode == "镜像":
                mode = "reflect"
                pw = min(pw, max(0, src_w - 1))
                ph = min(ph, max(0, src_h - 1))
                padded = F.pad(image, (0, 0, 0, pw, 0, ph), mode=mode) if (pw or ph) else image
                # reflect 不够时再补一轮 replicate
                if padded.shape[2] < pad_w or padded.shape[1] < pad_h:
                    padded = F.pad(padded, (0, 0, 0, pad_w - padded.shape[2], 0, pad_h - padded.shape[1]),
                                   mode="replicate")
            else:
                padded = F.pad(image, (0, 0, 0, pw, 0, ph), mode="replicate")
        else:
            padded = image

        positions = [[int(x), int(y)] for y in ys for x in xs]
        tiles = []
        for i in range(batch):
            for (x, y) in positions:
                tiles.append(padded[i, y:y + th, x:x + tw, :])
        tiles_t = torch.stack(tiles, dim=0)

        info = {
            "version": INFO_VERSION,
            "src_w": int(src_w),
            "src_h": int(src_h),
            "pad_w": int(pad_w),
            "pad_h": int(pad_h),
            "tile_w": int(tw),
            "tile_h": int(th),
            "overlap": int(overlap),
            "nx": len(xs),
            "ny": len(ys),
            "positions": positions,
            "tiles_per_image": len(positions),
            "batch": int(batch),
        }
        print(f"[ImageTileSplit] {src_w}x{src_h} x{batch} -> {len(xs)}x{len(ys)} 块 "
              f"({tw}x{th}，共 {tiles_t.shape[0]} 张，补边 {pad_w - src_w}x{pad_h - src_h})")
        return (tiles_t, json.dumps(info, ensure_ascii=False), image)
