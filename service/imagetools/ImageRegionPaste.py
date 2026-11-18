from __future__ import annotations

import logging

import torch
import torch.nn.functional as F

from tile_utils import match_channels

try:
    from comfy.nodes import BaseNode
except ImportError:
    class BaseNode:  # 兼容独立运行 / 调试
        pass


logger = logging.getLogger(__name__)

# 小图尺寸与 width/height 不一致时的贴合方式
FIT_MODES = ["拉伸到指定尺寸", "等比缩放后居中裁切"]
# 羽化权重曲线
FEATHER_MODES = ["平滑(S形)", "线性"]


def _edge_ramp(n: int, feather: int, smooth: bool) -> torch.Tensor:
    """长度 n 的一维羽化权重：两端为 0，向中间升到 1。

    feather 会被夹到 n//2，保证中心区域权重恒为 1（否则小图会整体半透明）。
    """
    if feather <= 0 or n <= 1:
        return torch.ones(max(1, n), dtype=torch.float32)
    f = max(1, min(int(feather), n // 2))
    x = torch.arange(n, dtype=torch.float32)
    w = torch.minimum((x + 1.0) / f, (n - x) / f).clamp_(0.0, 1.0)
    if smooth:
        w = w * w * (3.0 - 2.0 * w)  # smoothstep
    return w


def _resize_nhwc(tensor: torch.Tensor, tw: int, th: int) -> torch.Tensor:
    """(N,H,W,C) → (N,th,tw,C)；有边只有 1 像素时退回双线性（bicubic 对单像素边会振铃）"""
    _, h0, w0, _ = tensor.shape
    interp = "bicubic" if min(h0, w0) > 1 else "bilinear"
    x = tensor.permute(0, 3, 1, 2).float()  # N,C,H,W
    x = F.interpolate(x, size=(th, tw), mode=interp, align_corners=False)
    return x.permute(0, 2, 3, 1).contiguous()


def _fit_size(tensor: torch.Tensor, tw: int, th: int, mode: str) -> torch.Tensor:
    """把小图 (h, w, c) 变成精确的 (th, tw, c)"""
    _, h0, w0, _ = tensor.shape
    tw, th = max(1, tw), max(1, th)
    if (w0, h0) == (tw, th):
        return tensor.float()
    if mode == FIT_MODES[0]:  # 直接拉伸
        return _resize_nhwc(tensor, tw, th).clamp_(0.0, 1.0)
    # 等比放大到铺满目标框（cover），再居中裁掉溢出
    scale = max(tw / w0, th / h0)
    nw, nh = max(tw, int(round(w0 * scale))), max(th, int(round(h0 * scale)))
    x = _resize_nhwc(tensor, nw, nh)
    ox, oy = (nw - tw) // 2, (nh - th) // 2
    return x[:, oy:oy + th, ox:ox + tw, :].clamp_(0.0, 1.0)


def _blend_weight(rh: int, rw: int, feather: int, smooth: bool, device) -> torch.Tensor:
    """二维羽化权重 (rh, rw, 1)：四个边各自衰减，取最小值（角部自然过渡）"""
    wy = _edge_ramp(rh, feather, smooth).to(device)
    wx = _edge_ramp(rw, feather, smooth).to(device)
    w2d = torch.minimum(wy[:, None].expand(rh, rw), wx[None, :].expand(rh, rw))
    return w2d.unsqueeze(-1)


class ImageRegionPaste(BaseNode):
    """
    区域贴回：把「截取/重绘」的小图按 x, y, width, height 精准盖回原始大图，
    四边按羽化值渐变混合，输出尺寸恒等于图1（原始大图）。

    典型链路：Luy-图片编辑节点（裁剪出区域 + 生成后重绘）→ 本节点 → 完整大图。
    x/y/width/height 直接接「Luy-图片编辑节点」的 crop_x / crop_y / crop_width / crop_height。
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "original": ("IMAGE", {"tooltip": "图1：原始大图，输出尺寸与它完全一致"}),
                "patch": ("IMAGE", {"tooltip": "图2：被截取（且已处理）的小图"}),
                "x": ("INT", {
                    "default": 0, "min": -16384, "max": 16384, "step": 1,
                    "tooltip": "截取区域在大图上的左上角 X（接「图片编辑节点」的 crop_x）；越界部分自动裁掉",
                }),
                "y": ("INT", {
                    "default": 0, "min": -16384, "max": 16384, "step": 1,
                    "tooltip": "截取区域在大图上的左上角 Y（接 crop_y）",
                }),
                "width": ("INT", {
                    "default": 512, "min": 1, "max": 16384, "step": 1,
                    "tooltip": "截取区域宽度（接 crop_width）",
                }),
                "height": ("INT", {
                    "default": 512, "min": 1, "max": 16384, "step": 1,
                    "tooltip": "截取区域高度（接 crop_height）",
                }),
                "feather": ("INT", {
                    "default": 8, "min": 0, "max": 512, "step": 1,
                    "tooltip": "边沿羽化宽度（像素）。0 = 硬边直接覆盖；越大接缝越柔和（会自动夹到不超过小图短边的 1/2）",
                }),
                "fit_mode": (FIT_MODES, {
                    "tooltip": "小图实际尺寸与 width/height 不符时的贴合方式（VAE/放大链路常会带来几像素误差）",
                }),
                "feather_mode": (FEATHER_MODES, {"tooltip": "羽化权重曲线；S 形两端更平、中间过渡更快"}),
            },
        }

    RETURN_TYPES = ("IMAGE", "MASK")
    RETURN_NAMES = ("image", "paste_mask")
    FUNCTION = "paste_back"
    CATEGORY = "luy/图片处理"
    DESCRIPTION = ("按 x/y/width/height 把截取的小图精准盖回原始大图（四边羽化过渡），"
                   "输出尺寸等于图1，同时输出贴回区域的羽化蒙版")

    def paste_back(self, original, patch, x, y, width, height,
                   feather=8, fit_mode=FIT_MODES[0], feather_mode=FEATHER_MODES[0]):
        # 通道/尺寸整形统一走 NHWC，最后按输入原本布局换回来
        transposed = original.dim() == 3
        if transposed:
            original = original.unsqueeze(0)
        if patch.dim() == 3:
            patch = patch.unsqueeze(0)
        if original.dim() != 4 or patch.dim() != 4:
            raise ValueError("original / patch 必须是 4D 张量 (batch, height, width, channels)")

        B, H, W, C = original.shape
        smooth = feather_mode == FEATHER_MODES[0]
        tw = max(1, int(width))
        th = max(1, int(height))

        # ---- 批次对齐：单帧自动广播到对方帧数 ----
        bo, bp = B, patch.shape[0]
        if bo != bp:
            if bo == 1:
                original = original.expand(bp, -1, -1, -1)
                B = bp
            elif bp == 1:
                patch = patch.expand(bo, -1, -1, -1)
            else:
                B = min(bo, bp)
                original, patch = original[:B], patch[:B]
                logger.warning(f"图1({bo}帧) 与 图2({bp}帧) 帧数都大于 1 且不相等，按 {B} 帧处理")

        # ---- 小图整形成 width×height ----
        patch = _fit_size(patch.contiguous(), tw, th, fit_mode)
        patch = match_channels(patch, C)
        rh, rw = patch.shape[1], patch.shape[2]

        # ---- 目标矩形夹取到大图内 ----
        x0, y0 = int(x), int(y)
        cx0, cy0 = max(0, x0), max(0, y0)
        cx1, cy1 = min(W, x0 + rw), min(H, y0 + rh)
        out = original.clone()

        if cx1 <= cx0 or cy1 <= cy0:
            logger.warning(
                f"贴回区域 (x={x0}, y={y0}, {rw}x{rh}) 完全落在大图 {W}x{H} 之外，原图原样输出")
            mask = torch.zeros((B, H, W), dtype=torch.float32, device=original.device)
            if transposed:
                return (out[0], mask[0])
            return (out, mask)

        # 越界时同时裁小图（保持像素一一对应）
        sx0, sy0 = cx0 - x0, cy0 - y0
        vis_w, vis_h = cx1 - cx0, cy1 - cy0
        piece = patch[:, sy0:sy0 + vis_h, sx0:sx0 + vis_w, :]

        # 羽化权重用「完整小图」算，再按同样方式裁可见部分 → 被大图边界截断的那几条边不会多出羽化带
        weight_full = _blend_weight(rh, rw, feather, smooth, patch.device)
        weight = weight_full[sy0:sy0 + vis_h, sx0:sx0 + vis_w, :]

        region = out[:, cy0:cy1, cx0:cx1, :]
        w4 = weight.unsqueeze(0)  # 1, h, w, 1
        out[:, cy0:cy1, cx0:cx1, :] = region * (1.0 - w4) + piece * w4

        mask = torch.zeros((B, H, W), dtype=torch.float32, device=original.device)
        mask[:, cy0:cy1, cx0:cx1] = weight[:, :, 0]

        logger.info(
            f"区域贴回完成: 大图 {W}x{H} | 区域 x={x0} y={y0} {rw}x{rh}（有效 {vis_w}x{vis_h}）| "
            f"羽化 {feather}px {'S形' if smooth else '线性'}")
        if transposed:
            return (out[0], mask[0])
        return (out, mask)
