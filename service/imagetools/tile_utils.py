"""分块放大（分块裁切 / 分块合并）的共享算法。

不含节点类（不会被 nodes.py 当节点加载），只放纯函数：

- `pick_axis` / `grid_positions`：按「tile 尺寸必须是 8 的倍数」求最少浪费的网格
- `axis_weight`：互补的 smoothstep 过渡权重（1→0 / 0→1，两侧严格和为 1）
- `lowpass`：降采样+升采样实现的低频提取（比真高斯快一两个数量级）
"""

from __future__ import annotations

import json
import math

import numpy as np
import torch
import torch.nn.functional as F

INFO_VERSION = 1


# ----------------------------------------------------------------- 网格数学

def ceil8(v) -> int:
    """向上取整到 8 的倍数（最小 8）：VAE 下采样 8×，尺寸必须对齐"""
    v = int(math.ceil(float(v)))
    return max(8, (v + 7) // 8 * 8)


def pick_axis(length: int, overlap: int, max_tile: int, min_tile: int):
    """给一个轴挑 (块数 n, 块长 tile)，目标：覆盖住整轴且**总像素最少**。

    约束：tile ≤ max_tile（工作流的尺寸上限）、tile ≥ min_tile、相邻块重叠 ≥ overlap。
    n 块总覆盖长度 = n*tile - (n-1)*overlap，要 ≥ length → tile ≥ (length + (n-1)*overlap)/n。
    """
    length = max(1, int(length))
    max_tile = max(8, ceil8(max_tile))
    min_tile = max(8, min(ceil8(min_tile), max_tile))
    overlap = max(0, int(overlap))
    if overlap >= max_tile:
        overlap = max(8, max_tile // 8)

    if length <= min_tile:
        return 1, ceil8(max(length, min_tile))

    best = None
    n_max = int(math.ceil(length / max(1, max_tile - overlap))) + 3
    for n in range(1, n_max + 1):
        tile = ceil8((length + (n - 1) * overlap) / n)
        if tile < min_tile:
            tile = ceil8(min_tile)
        if tile > max_tile:
            continue
        if n > 1 and (length - tile) / (n - 1) < 1:
            continue
        cost = n * tile
        if best is None or cost < best[0] or (cost == best[0] and n < best[1]):
            best = (cost, n, tile)

    if best is None:  # 兜底：贴着 max_tile 铺
        n = max(1, int(math.ceil((length - max_tile) / max(1, max_tile - overlap))) + 1)
        return n, max_tile
    return best[1], best[2]


def grid_positions(length: int, tile: int, overlap_min: int):
    """块起点（均匀摊开，最后一块贴住右/下边缘），保证相邻重叠 ≥ overlap_min"""
    length, tile = int(length), int(tile)
    if length <= tile:
        return [0]
    ov = max(1, min(int(overlap_min), tile - 1))
    n = max(2, int(math.ceil((length - tile) / max(1, tile - ov))) + 1)
    step = (length - tile) / (n - 1)
    pos = []
    for i in range(n):
        p = int(round(i * step))
        p = max(0, min(p, length - tile))
        if not pos or p > pos[-1]:
            pos.append(p)
    if len(pos) < 2:
        pos = [0, length - tile]
    return pos


# ----------------------------------------------------------------- 合成权重

def smoothstep(t):
    t = np.clip(t, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def axis_weight(n: int, ov_before: float, ov_after: float, feather: float):
    """一维权重：块内 n 个像素的权重。

    - 有邻居的一侧做 0→1（或 1→0）过渡，过渡带居中于重叠区，宽度 = 重叠 × feather
    - 无邻居的一侧恒 1（图像外边界不能压暗）
    - 与邻居的权重严格互补（平滑步 s(t) + s(1-t) = 1）
    """
    x = np.arange(n, dtype=np.float32)
    w = np.ones(n, dtype=np.float32)
    f = float(feather) if feather and feather > 0 else 1.0
    if ov_before and ov_before > 0:
        length = max(1.0, ov_before * f)
        a = (ov_before - length) / 2.0
        w = np.minimum(w, smoothstep((x - a) / length))
    if ov_after and ov_after > 0:
        length = max(1.0, ov_after * f)
        a = (ov_after - length) / 2.0
        d = (n - 1) - x
        w = np.minimum(w, smoothstep((d - a) / length))
    return w


def tile_weight(out_w: int, out_h: int, ov_left, ov_right, ov_up, ov_down, feather: float):
    """二维权重 = 两个一维权重的外积（各轴互补 → 各块权重之和恒为 1，角落也成立）"""
    wx = axis_weight(out_w, ov_left, ov_right, feather)
    wy = axis_weight(out_h, ov_up, ov_down, feather)
    w = np.outer(wy, wx).astype(np.float32)
    return np.clip(w, 0.0, 1.0)


# ----------------------------------------------------------------- 低频

def lowpass(x: torch.Tensor, radius: int):
    """低频提取：按 radius 降采样（area）再双线性升回原尺寸。

    x: (H, W, C) float32 → 同形状。radius ≤ 1 时原样返回。
    """
    r = int(radius)
    if r <= 1:
        return x
    h, w, c = x.shape
    dh = max(1, h // r)
    dw = max(1, w // r)
    t = x.permute(2, 0, 1).unsqueeze(0)  # 1,C,H,W
    t = F.interpolate(t, size=(dh, dw), mode="area")
    t = F.interpolate(t, size=(h, w), mode="bilinear", align_corners=False)
    return t[0].permute(1, 2, 0)


# ----------------------------------------------------------------- 杂项

def parse_info(tiles_info):
    """解析上游「分块裁切」给的几何信息，失败时给出能直接照着做的中文提示"""
    raw = "" if tiles_info is None else str(tiles_info).strip()
    if not raw:
        raise ValueError(
            "tiles_info 为空：这个输入必须接收上游「Luy-图片分块裁切」节点的 tiles_info（STRING）输出，"
            "手动填这个框没用（每次执行都会被上游覆盖）。请在分块裁切节点右上角的第 2 个输出点上拖一根线到本节点的 tiles_info 输入。"
        )
    try:
        info = json.loads(raw)
    except Exception as e:
        raise ValueError(
            f"tiles_info 不是合法 JSON（{e}）；开头是：{raw[:80]!r}。"
            "请确认连的是「Luy-图片分块裁切」的 tiles_info 输出，而不是其他字符串/手填内容。"
        )
    if not isinstance(info, dict) or "positions" not in info:
        raise ValueError(
            f"tiles_info 内容不对（缺 positions 字段）：{str(info)[:80]}；请重新连接分块裁切节点的 tiles_info 输出"
        )
    return info


def match_channels(x: torch.Tensor, c: int):
    """把参考图的通道数对齐到主图（取前 c 个 / 单通道复制）。通道在最后一维，批维无关"""
    if x.shape[-1] == c:
        return x
    if x.shape[-1] > c:
        return x[..., :c]
    reps = (c + x.shape[-1] - 1) // x.shape[-1]
    factors = [1] * x.dim()
    factors[-1] = reps
    return x.repeat(*factors)[..., :c]
