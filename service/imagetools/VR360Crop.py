from __future__ import annotations
import os
import math
import torch
import numpy as np
from PIL import Image
import json
import base64
from io import BytesIO

import folder_paths


def _resolve_input_file(rel_path):
    """解析前端上传的截图文件（input/cj_canvas/），并做路径包含校验（同 ImageEditNode._resolve_canvas_file）"""
    if not rel_path or ".." in rel_path:
        return None
    input_dir = folder_paths.get_directory_by_type("input")
    if not input_dir:
        return None
    input_dir = os.path.abspath(input_dir)
    path = os.path.abspath(os.path.join(input_dir, rel_path))
    if os.path.commonpath((input_dir, path)) != input_dir or not os.path.isfile(path):
        return None
    return path


def _parse_crop_data(crop_data):
    """crop_data 是前端维护的 JSON 串（截图文件引用 + 视角），解析失败一律当空"""
    if not crop_data or crop_data == "empty" or not str(crop_data).strip():
        return {}
    try:
        data = json.loads(crop_data)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"[VR360Crop] crop_data 解析失败: {e}")
        return {}


class VR360Crop:
    @classmethod
    def INPUT_TYPES(s):
        return {
            "required": {
                "output_width": ("INT", {"default": 1024, "min": 64, "max": 4096, "step": 8}),
                "output_height": ("INT", {"default": 512, "min": 64, "max": 4096, "step": 8}),
                "crop_data": ("STRING", {"default": "empty"}),
            },
            "optional": {
                "image": ("IMAGE", {"tooltip": "2:1 等距柱状全景图。连接上游图片时按面板里的当前视角在服务端实时投影裁剪（当轮生效）；不连接则用面板上传的全景截图兜底"}),
            },
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "crop_panorama"

    OUTPUT_NODE = False

    CATEGORY = "luy/图像处理"
    DESCRIPTION = "360全景图片裁剪为指定视角的图片：拖拽旋转 + 滚轮缩放选视角。连接上游全景图时按视角实时投影裁剪"

    def crop_panorama(self, output_width=1024, output_height=512, crop_data="empty", image=None):
        out_w = max(1, int(output_width))
        out_h = max(1, int(output_height))
        data = _parse_crop_data(crop_data)
        ui = {"vr360_input_image": [self._encode_input_image(image)] if image is not None else []}

        # ① 连接了上游图片：直接用面板记录的视角在服务端实时投影裁剪。
        #    不能依赖面板截图（浏览器渲染 → 上传 → 下一轮才进 crop_data），否则永远慢一轮，看起来就是“传了没用”。
        if image is not None:
            view = data.get("view") if isinstance(data.get("view"), dict) else {}
            tensor = self._equirect_view(
                image,
                out_w,
                out_h,
                float(view.get("yaw_rad", 0.0) or 0.0),
                float(view.get("pitch_rad", 0.0) or 0.0),
                float(view.get("fov_deg", 75.0) or 75.0),
            )
            return {"result": (tensor,), "ui": ui}

        # ② 没连图片：沿用面板上传/截取的图片（旧工作流）
        pil_img = self._pil_from_crop_data(data)
        if pil_img is None:
            pil_img = Image.new("RGB", (out_w, out_h), (0, 0, 0))
        elif pil_img.size != (out_w, out_h):
            pil_img = pil_img.resize((out_w, out_h), Image.LANCZOS)
        return {"result": (self._pil_to_tensor(pil_img),), "ui": ui}

    # ------------------------------------------------------------------ 视角裁剪

    def _equirect_view(self, tensor, out_w, out_h, yaw_rad, pitch_rad, fov_deg):
        """把 2:1 等距柱状全景图按 three.js 球面（面板预览）同一套映射投影成平面视图。

        映射与 three.js SphereGeometry + PerspectiveCamera(rotation.order='YXZ') 一致：
          uv.x = phi / 2π（phi = atan2(z, -x)），uv.y = 1 - theta/π（theta = acos(y)），
          相机方向 = Ry(yaw) · Rx(pitch) · (ndc.x·tan(fov/2)·aspect, ndc.y·tan(fov/2), -1)
        """
        img = tensor[0] if tensor.dim() == 4 else tensor
        pano = img.detach().to("cpu").numpy().astype(np.float32)
        if pano.ndim == 2:
            pano = np.repeat(pano[:, :, None], 3, axis=2)
        if pano.shape[-1] == 1:
            pano = np.repeat(pano, 3, axis=2)
        elif pano.shape[-1] > 3:
            pano = pano[:, :, :3]

        src_h, src_w = pano.shape[:2]
        fov = min(179.0, max(1.0, float(fov_deg)))
        half_v = math.tan(math.radians(fov) / 2.0)
        half_h = half_v * (out_w / float(out_h))

        ndc_x = (np.arange(out_w, dtype=np.float32) + 0.5) * (2.0 / out_w) - 1.0
        ndc_y = 1.0 - (np.arange(out_h, dtype=np.float32) + 0.5) * (2.0 / out_h)
        dx_all = (ndc_x * half_h)[None, :]
        cp, sp = math.cos(pitch_rad), math.sin(pitch_rad)
        cy, sy = math.cos(yaw_rad), math.sin(yaw_rad)

        out = np.empty((out_h, out_w, 3), dtype=np.float32)
        chunk = 256  # 分块，避免 4K 输出一次生成十几张全尺寸浮点数组
        for y0 in range(0, out_h, chunk):
            y1 = min(out_h, y0 + chunk)
            rows = y1 - y0
            dx = np.broadcast_to(dx_all, (rows, out_w))
            dy = np.broadcast_to((ndc_y[y0:y1] * half_v)[:, None], (rows, out_w))
            dz = -np.ones((rows, out_w), dtype=np.float32)

            # 先绕 X 轴俯仰，再绕 Y 轴偏航（three.js YXZ 欧拉顺序）
            ry1 = dy * cp - dz * sp
            rz1 = dy * sp + dz * cp
            rx2 = dx * cy + rz1 * sy
            rz2 = -dx * sy + rz1 * cy

            norm = np.sqrt(rx2 * rx2 + ry1 * ry1 + rz2 * rz2)
            theta = np.arccos(np.clip(ry1 / norm, -1.0, 1.0))
            phi = np.arctan2(rz2, -rx2)

            tu = (phi / (2.0 * math.pi)) % 1.0
            tv = theta / math.pi

            # 双线性采样：水平环绕，垂直夹取
            fx = tu * src_w - 0.5
            fy = tv * src_h - 0.5
            fx0 = np.floor(fx)
            fy0 = np.floor(fy)
            ax = (fx - fx0).astype(np.float32)
            ay = (fy - fy0).astype(np.float32)
            ix0 = fx0.astype(np.int64) % src_w
            ix1 = (ix0 + 1) % src_w
            iy0 = np.clip(fy0.astype(np.int64), 0, src_h - 1)
            iy1 = np.clip(fy0.astype(np.int64) + 1, 0, src_h - 1)

            w00 = ((1.0 - ax) * (1.0 - ay))[:, :, None]
            w10 = (ax * (1.0 - ay))[:, :, None]
            w01 = ((1.0 - ax) * ay)[:, :, None]
            w11 = (ax * ay)[:, :, None]
            out[y0:y1] = (
                pano[iy0, ix0] * w00
                + pano[iy0, ix1] * w10
                + pano[iy1, ix0] * w01
                + pano[iy1, ix1] * w11
            )

        np.clip(out, 0.0, 1.0, out=out)
        return torch.from_numpy(out).unsqueeze(0)

    # ------------------------------------------------------------------ 旧截图路径

    def _pil_from_crop_data(self, data):
        if not isinstance(data, dict) or not data:
            return None
        # 优先使用上传到服务器的截图文件（新格式，widget 不再持久化 base64），
        # 旧工作流内嵌的 image_base64 仍兼容
        file_ref = data.get("image_file")
        if file_ref:
            path = _resolve_input_file(file_ref)
            if path is None:
                print(f"[VR360Crop] 截图文件不存在: {file_ref}")
                return None
            with Image.open(path) as im:
                return im.convert("RGB")
        final_base64 = data.get("image_base64", "")
        if final_base64:
            try:
                img_data = base64.b64decode(final_base64.split(",")[-1])
                return Image.open(BytesIO(img_data)).convert("RGB")
            except Exception as e:
                print(f"[VR360Crop] 截图 base64 解码失败: {e}")
        return None

    def _pil_to_tensor(self, pil_img):
        image_np = np.array(pil_img)
        if image_np.dtype != np.uint8:
            image_np = image_np.astype(np.uint8)
        image_np = image_np.astype(np.float32) / 255.0
        if len(image_np.shape) == 2:
            image_np = np.stack([image_np, image_np, image_np], axis=-1)
        elif image_np.shape[-1] == 4:
            image_np = image_np[:, :, :3]
        return torch.from_numpy(image_np).unsqueeze(0)

    def _encode_input_image(self, tensor):
        if tensor is None:
            return ""
        if tensor.dim() == 4:
            img_np = (tensor[0].cpu().numpy() * 255).astype(np.uint8)
        else:
            img_np = (tensor.cpu().numpy() * 255).astype(np.uint8)
        pil_img = Image.fromarray(img_np).convert("RGB")
        buffered = BytesIO()
        pil_img.save(buffered, format="PNG")
        return base64.b64encode(buffered.getvalue()).decode("utf-8")
