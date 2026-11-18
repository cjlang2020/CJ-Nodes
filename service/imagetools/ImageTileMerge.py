from __future__ import annotations

import torch
import torch.nn.functional as F

from tile_utils import lowpass, match_channels, parse_info, tile_weight

try:
    from comfy.nodes import BaseNode
except ImportError:
    class BaseNode:
        pass


BLEND_MODES = ["高低频分离(推荐)", "羽化平均"]
COLOR_MODES = ["关", "低频对齐原图"]


class ImageTileMerge(BaseNode):
    """
    分块合并：把逐块放大后的块按 tiles_info 的坐标拼回大图。

    两种合成模式：
    - 高低频分离（推荐）：低频用「宽羽化平均」（无补丁状明暗），高频用「窄羽化平均」
      （过渡带窄 → 两块细节不一致时也不会糊/重影）。对扩散式放大器尤其稳。
    - 羽化平均：全程宽羽化加权平均，卷积类放大器（ESRGAN 等，平移等变）下最锐利。
    **不是** alpha 叠加，而是「权重归一化平均」：重叠区权重严格互补，四块交汇处也一样，与叠加顺序无关。
    """

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "tiles": ("IMAGE", {"tooltip": "放大后的块（batch），顺序必须与分块裁切时一致；块边长之比 = 放大倍数"}),
                "tiles_info": ("STRING", {"default": "", "multiline": False, "tooltip": "【必须连线】接「图片分块裁切」的 tiles_info 输出（JSON，含块坐标/重叠），手填无效"}),
                "blend_mode": (BLEND_MODES, {"tooltip": "卷积类放大器用「羽化平均」最锐；扩散/VAE 类用「高低频分离」防重影"}),
                "blend_feather": ("FLOAT", {
                    "default": 1.0, "min": 0.05, "max": 1.0, "step": 0.05,
                    "tooltip": "宽羽化：过渡带占重叠区的比例（1.0 = 整个重叠区）",
                }),
                "detail_feather": ("FLOAT", {
                    "default": 0.15, "min": 0.02, "max": 1.0, "step": 0.02,
                    "tooltip": "窄羽化：高低频分离模式下高频部分的过渡比例，越小越不易重影",
                }),
                "low_radius": ("INT", {
                    "default": 48, "min": 2, "max": 512, "step": 2,
                    "tooltip": "低频半径（输出像素）：越大越只处理整体明暗，越小越会把结构差异也抹平",
                }),
                "color_match": (COLOR_MODES, {
                    "tooltip": "开：把每块的「低频明暗/色偏」对齐到原图（消除补丁式明暗差异，会让整体色调贴近原图）",
                }),
            },
            "optional": {
                "source": ("IMAGE", {"tooltip": "原图（接「图片分块裁切」的 source 输出），仅用于低频对齐与尺寸基准"}),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "merge"
    CATEGORY = "luy/图片处理"
    DESCRIPTION = "把逐块放大的块按坐标拼回大图：权重归一化羽化（非 alpha 叠加）+ 可选高频取窄过渡 + 低频对齐原图"

    def merge(self, tiles: torch.Tensor, tiles_info: str,
              blend_mode: str = "高低频分离(推荐)", blend_feather: float = 1.0,
              detail_feather: float = 0.15, low_radius: int = 48,
              color_match: str = "关", source: torch.Tensor | None = None):

        if tiles.dim() == 3:
            tiles = tiles.unsqueeze(0)
        if tiles.dim() != 4:
            raise ValueError(f"tiles 应为 4D 张量 (batch, h, w, c)，实际维度 {tiles.dim()}")

        info = parse_info(tiles_info)
        tw, th = int(info["tile_w"]), int(info["tile_h"])
        nx, ny = int(info["nx"]), int(info["ny"])
        positions = [tuple(p) for p in info["positions"]]
        tpi = int(info.get("tiles_per_image") or len(positions))

        n_tiles, oh, ow, c = tiles.shape
        if tpi <= 0 or n_tiles % tpi != 0:
            raise ValueError(f"块数量 {n_tiles} 不是每张图块数 {tpi} 的整数倍（中间的节点是否改变了 batch？）")
        n_img = n_tiles // tpi

        sx, sy = ow / float(tw), oh / float(th)
        if abs(sx - sy) > 0.01 * max(sx, sy):
            print(f"[ImageTileMerge] 警告：块放大后非等比 (x{sx:.3f} / y{sy:.3f})，按各自比例拼接")

        src_w, src_h = int(info["src_w"]), int(info["src_h"])
        out_w, out_h = max(1, int(round(src_w * sx))), max(1, int(round(src_h * sy)))
        geom = self._geometry(info, sx, sy, ow, oh, nx, ny, positions, tw, th)
        canvas_w = max(int(info.get("pad_w", src_w) * sx), out_w, max(g[0] + ow for g in geom))
        canvas_h = max(int(info.get("pad_h", src_h) * sy), out_h, max(g[1] + oh for g in geom))
        canvas_w, canvas_h = int(canvas_w), int(canvas_h)

        # 合并是在 CPU 上用 float32 整幅累加：提醒大图的内存占用（模式 B 约需 3 份画布）
        est_gb = canvas_w * canvas_h * c * 4 * (3.0 if blend_mode == BLEND_MODES[0] else 1.4) / 1e9
        if est_gb > 2.0:
            print(f"[ImageTileMerge] ⚠ 画布 {canvas_w}x{canvas_h}，预计内存 {est_gb:.1f}GB；"
                  f"吃不下就换「羽化平均」或用更小的源区域/降级分辨率")

        do_color = (color_match == COLOR_MODES[1]) and source is not None
        if color_match == COLOR_MODES[1] and source is None:
            print("[ImageTileMerge] 未接 source，低频对齐已忽略")

        weights = {}
        results = []
        for i in range(n_img):
            chunk = tiles[i * tpi:(i + 1) * tpi]
            ref = None
            if do_color:
                ref = self._make_ref(source, i, canvas_w, canvas_h, c)

            wide, wsum_w = self._accumulate(chunk, geom, blend_feather, canvas_h, canvas_w, c,
                                            ref, int(low_radius), weights)
            wide = wide / wsum_w.clamp(min=1e-6)
            if blend_mode == BLEND_MODES[1]:
                out = wide
            else:
                narrow, wsum_n = self._accumulate(chunk, geom, detail_feather, canvas_h, canvas_w, c,
                                                  ref, int(low_radius), weights)
                narrow = narrow / wsum_n.clamp(min=1e-6)
                r = int(low_radius)
                out = lowpass(wide, r) + (narrow - lowpass(narrow, r))

            out = out[:out_h, :out_w].clamp_(0.0, 1.0)
            results.append(out)

        print(f"[ImageTileMerge] {n_img} 张 x {tpi} 块 -> {out_w}x{out_h}（块 {ow}x{oh}，倍数 x{sx:.3f}）")
        return (torch.stack(results, dim=0),)

    # ------------------------------------------------------------------ 内部

    def _geometry(self, info, sx, sy, ow, oh, nx, ny, positions, tw, th):
        """每块的输出坐标 + 四侧重叠（输出像素）"""
        geom = []
        for idx, (px, py) in enumerate(positions):
            ix, iy = idx % nx, idx // nx
            ovl = ovr = ovu = ovd = 0.0
            if ix > 0:
                ovl = (positions[idx - 1][0] + tw - px) * sx
            if ix < nx - 1:
                ovr = (px + tw - positions[idx + 1][0]) * sx
            if iy > 0:
                ovu = (positions[idx - nx][1] + th - py) * sy
            if iy < ny - 1:
                ovd = (py + th - positions[idx + nx][1]) * sy
            geom.append((int(round(px * sx)), int(round(py * sy)),
                         max(0.0, ovl), max(0.0, ovr), max(0.0, ovu), max(0.0, ovd)))
        return geom

    def _accumulate(self, chunk, geom, feather, canvas_h, canvas_w, c, ref, low_radius, cache):
        acc = torch.zeros(canvas_h, canvas_w, c, dtype=torch.float32)
        wsum = torch.zeros(canvas_h, canvas_w, 1, dtype=torch.float32)
        for (ox, oy, ovl, ovr, ovu, ovd), tile in zip(geom, chunk):
            h = min(tile.shape[0], canvas_h - oy)
            w = min(tile.shape[1], canvas_w - ox)
            if h <= 0 or w <= 0:
                continue
            piece = tile[:h, :w].float()
            if ref is not None:
                rc = ref[oy:oy + h, ox:ox + w]
                piece = piece + (lowpass(rc, low_radius) - lowpass(piece, low_radius))
            key = (tile.shape[1], tile.shape[0], round(ovl, 2), round(ovr, 2),
                   round(ovu, 2), round(ovd, 2), round(float(feather), 3))
            wgt = cache.get(key)
            if wgt is None:
                wgt = torch.from_numpy(
                    tile_weight(tile.shape[1], tile.shape[0], ovl, ovr, ovu, ovd, feather)
                )[..., None]
                cache[key] = wgt
            acc[oy:oy + h, ox:ox + w] += piece * wgt[:h, :w]
            wsum[oy:oy + h, ox:ox + w] += wgt[:h, :w]
        return acc, wsum

    def _make_ref(self, source, i, canvas_w, canvas_h, c):
        src = source.unsqueeze(0) if source.dim() == 3 else source
        src = src[min(i, src.shape[0] - 1)]
        src = match_channels(src.float(), c).permute(2, 0, 1).unsqueeze(0)
        src = F.interpolate(src, size=(canvas_h, canvas_w), mode="bilinear", align_corners=False)
        return src[0].permute(1, 2, 0)
