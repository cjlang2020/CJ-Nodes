# 兼容不同版本的ComfyUI
import torch
from comfy.utils import common_upscale
import numpy as np
import json
import re
from PIL import Image, ImageDraw
from typing import Any

try:
    from comfy.nodes import BaseNode
except ImportError:
    class BaseNode:
        pass

class MaskedImage2Png(BaseNode):
    """
    输入一张图片和一个遮罩，输出仅保留遮罩区域的图片
    （可选择保留透明通道或使用黑色背景）；遮罩为多帧时取整批
    联合边界框统一裁剪，保证所有帧输出同尺寸
    """
    def __init__(self):
        pass

    @classmethod
    def INPUT_TYPES(cls):
        """定义输入类型：图片、遮罩、是否保留透明通道"""
        return {
            "required": {
                "image": ("IMAGE",),  # 输入图片 [批次, 高度, 宽度, 3]
                "mask": ("MASK",),   # 输入遮罩 [批次, 高度, 宽度]
                "keep_alpha": ("BOOLEAN", {"default": True}),  # 是否保留透明通道
            }
        }

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "apply_mask"
    CATEGORY = "luy/图片处理"

    def apply_mask(self, image: torch.Tensor, mask: torch.Tensor, keep_alpha: bool):
        """
        应用遮罩并裁剪到遮罩实际大小
        - 保留透明通道：非遮罩区域透明（RGBA）
        - 不保留透明通道：非遮罩区域为纯黑色（RGB）
        """
        # 统一设备（使用图片所在设备）
        device = image.device
        mask = mask.to(device)

        # 确保图片和遮罩尺寸一致
        if image.shape[1:3] != mask.shape[1:3]:
            mask_4d = mask.unsqueeze(-1)  # 扩展为4维 [batch, h, w, 1]
            scaled_mask = common_upscale(
                mask_4d,
                image.shape[2],  # 目标宽度
                image.shape[1],  # 目标高度
                "nearest-exact",
                None
            ).to(device)  # 确保上采样后的遮罩在同一设备
            mask = scaled_mask.squeeze(-1)  # 还原为3维 [batch, h, w]

        # 应用遮罩到RGB通道（非遮罩区域变为0）
        mask_3ch = mask.unsqueeze(-1).repeat(1, 1, 1, 3).to(device)  # [batch, h, w, 3]
        masked_rgb = image * mask_3ch  # 遮罩区域保留原图颜色，其他区域为0（黑色）

        batch_size = mask.shape[0]
        result_images = []

        # 先求整批遮罩的联合边界框：视频里人物移动会导致每帧各自裁剪的尺寸不同，
        # torch.cat 无法拼接尺寸不一的帧；统一用联合框裁剪保证所有帧同尺寸
        boxes = []
        for b in range(batch_size):
            non_zero = torch.nonzero(mask[b] > 0.5)  # 值>0.5视为有效
            if non_zero.numel() > 0:
                boxes.append((non_zero.min(dim=0).values, non_zero.max(dim=0).values))

        if not boxes:
            # 整批都无有效遮罩区域，每帧返回1x1空图像
            channels = 4 if keep_alpha else 3
            for b in range(batch_size):
                empty = torch.zeros((1, 1, channels), device=device)
                result_images.append(empty.unsqueeze(0))
        else:
            mins = torch.stack([b[0] for b in boxes]).min(dim=0).values
            maxs = torch.stack([b[1] for b in boxes]).max(dim=0).values
            # 转换为整数坐标（确保切片正确）
            min_y, min_x = int(mins[0]), int(mins[1])
            max_y, max_x = int(maxs[0]), int(maxs[1])

            for b in range(batch_size):
                current_rgb = masked_rgb[b]  # [h, w, 3]
                # 用同一联合框裁剪，保证批次内所有帧尺寸一致
                cropped_rgb = current_rgb[min_y:max_y+1, min_x:max_x+1, :]

                if keep_alpha:
                    # 裁剪Alpha通道并合并（非遮罩区域透明）
                    current_alpha = mask[b].unsqueeze(-1)  # [h, w, 1]
                    cropped_alpha = current_alpha[min_y:max_y+1, min_x:max_x+1, :]  # [h_crop, w_crop, 1]
                    result = torch.cat([cropped_rgb, cropped_alpha], dim=-1)  # [h_crop, w_crop, 4]
                else:
                    # 不保留Alpha通道（非遮罩区域已为黑色）
                    result = cropped_rgb  # [h_crop, w_crop, 3]

                result_images.append(result.unsqueeze(0))

        # 合并所有批次结果
        final_result = torch.cat(result_images, dim=0)
        return (final_result,)

class ExtractMaskRegion(BaseNode):
    def __init__(self):
        pass

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "mask": ("MASK",),
            }
        }

    RETURN_TYPES = ("MASK", "INT", "INT",)
    RETURN_NAMES = ("最小遮罩区域", "offset_x", "offset_y",)
    FUNCTION = "extract_region"
    CATEGORY = "luy/图片处理"

    def extract_region(self, mask: torch.Tensor):
        device = mask.device
        batch_size = mask.shape[0]
        result_masks = []
        offset_x_list = []
        offset_y_list = []

        for b in range(batch_size):
            current_mask = mask[b]
            non_zero = torch.nonzero(current_mask > 0.5)
            if non_zero.numel() == 0:
                empty = torch.zeros((1, 1), device=device)
                result_masks.append(empty.unsqueeze(0))
                offset_x_list.append(0)
                offset_y_list.append(0)
                continue

            min_y, min_x = non_zero.min(dim=0).values
            max_y, max_x = non_zero.max(dim=0).values
            min_y, min_x = int(min_y), int(min_x)
            max_y, max_x = int(max_y), int(max_x)

            cropped_mask = current_mask[min_y:max_y+1, min_x:max_x+1]
            result_masks.append(cropped_mask.unsqueeze(0))
            offset_x_list.append(min_x)
            offset_y_list.append(min_y)

        final_mask = torch.cat(result_masks, dim=0)
        return (final_mask, offset_x_list[0], offset_y_list[0])

class CompositeRepaintedImage(BaseNode):
    def __init__(self):
        pass

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "mask": ("MASK",),
                "repainted": ("IMAGE",),
                "offset_x": ("INT", {"default": 0, "min": 0, "max": 99999}),
                "offset_y": ("INT", {"default": 0, "min": 0, "max": 99999}),
                "feather": ("INT", {"default": 5, "min": 0, "max": 50}),
            }
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("合成图",)
    FUNCTION = "composite"
    CATEGORY = "luy/图片处理"

    def composite(self, image, mask, repainted, offset_x, offset_y, feather):
        device = image.device
        B = image.shape[0]
        H, W = image.shape[1], image.shape[2]
        results = []

        for b in range(B):
            current_img = image[b]
            current_mask = mask[b]
            current_repainted = repainted[b]

            if current_mask.shape[0] != H or current_mask.shape[1] != W:
                mask_4d = current_mask.unsqueeze(0).unsqueeze(-1)
                scaled_mask = common_upscale(mask_4d, W, H, "nearest-exact", None).to(device)
                current_mask = scaled_mask[0, :, :, 0]

            hard_mask = (current_mask > 0.5).float()
            if feather > 0:
                blurred = self._gaussian_blur_mask(hard_mask, feather)
                blend = torch.clamp(2.0 * blurred - 1.0, 0.0, 1.0) * hard_mask
            else:
                blend = hard_mask

            canvas = current_img.clone()
            rh, rw = current_repainted.shape[0], current_repainted.shape[1]

            paste_y_start = max(0, offset_y)
            paste_x_start = max(0, offset_x)
            paste_y_end = min(H, offset_y + rh)
            paste_x_end = min(W, offset_x + rw)

            src_y_start = paste_y_start - offset_y
            src_x_start = paste_x_start - offset_x
            src_y_end = src_y_start + (paste_y_end - paste_y_start)
            src_x_end = src_x_start + (paste_x_end - paste_x_start)

            if paste_y_end > paste_y_start and paste_x_end > paste_x_start:
                canvas[paste_y_start:paste_y_end, paste_x_start:paste_x_end] = \
                    current_repainted[src_y_start:src_y_end, src_x_start:src_x_end]

            blend_3ch = blend.unsqueeze(-1).repeat(1, 1, 3)
            result = current_img * (1 - blend_3ch) + canvas * blend_3ch
            results.append(result.unsqueeze(0))

        return (torch.cat(results, dim=0),)

    def _gaussian_blur_mask(self, mask, feather):
        sigma = feather / 3.0
        kernel_size = int(sigma * 6) + 1
        if kernel_size % 2 == 0:
            kernel_size += 1
        kernel_size = max(3, kernel_size)

        x = torch.arange(kernel_size, device=mask.device) - kernel_size // 2
        kernel_1d = torch.exp(-0.5 * (x / sigma).pow(2))
        kernel_1d = kernel_1d / kernel_1d.sum()

        kernel_2d = kernel_1d[:, None] * kernel_1d[None, :]
        kernel_2d = kernel_2d.view(1, 1, kernel_size, kernel_size)

        pad = kernel_size // 2
        mask_4d = mask.unsqueeze(0).unsqueeze(0)
        mask_padded = torch.nn.functional.pad(mask_4d, [pad] * 4, mode='reflect')
        blurred = torch.nn.functional.conv2d(mask_padded, kernel_2d)
        return blurred[0, 0]

class MaskColorFill(BaseNode):
    def __init__(self):
        pass

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "mask": ("MASK",),
                "foreground_color": ("STRING", {"default": "#0000FF", "multiline": False}),
                "background_color": ("STRING", {"default": "#000000", "multiline": False}),
            }
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "fill_color"
    CATEGORY = "luy/图片处理"

    def fill_color(self, mask: torch.Tensor, foreground_color: str, background_color: str):
        device = mask.device
        batch_size = mask.shape[0]

        fg_rgb = self._parse_color(foreground_color, device)
        bg_rgb = self._parse_color(background_color, device)

        result_images = []
        for b in range(batch_size):
            current_mask = mask[b]
            h, w = current_mask.shape

            result = torch.ones(h, w, 3, device=device) * bg_rgb
            mask_bool = current_mask > 0.5
            result[mask_bool] = fg_rgb

            result_images.append(result.unsqueeze(0))

        return (torch.cat(result_images, dim=0),)

    @staticmethod
    def _parse_color(color_str: str, device):
        color_str = color_str.strip()
        if color_str.startswith('#'):
            hex_color = color_str.lstrip('#')
            r = int(hex_color[0:2], 16) / 255.0
            g = int(hex_color[2:4], 16) / 255.0
            b = int(hex_color[4:6], 16) / 255.0
        elif ',' in color_str:
            parts = color_str.split(',')
            r = int(parts[0].strip()) / 255.0
            g = int(parts[1].strip()) / 255.0
            b = int(parts[2].strip()) / 255.0
        else:
            r, g, b = 0.0, 0.0, 0.0
        return torch.tensor([r, g, b], device=device)


class DrawImageBbox(BaseNode):
    def __init__(self):
        pass

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "bbox": ("STRING", {"default": "[0,0,100,100]", "description": "边界框坐标，格式为[x1,y1,x2,y2]"}),
            }
        }

    RETURN_TYPES = ("IMAGE", "IMAGE",)
    RETURN_NAMES = ("BBOX线框图", "裁切图",)
    FUNCTION = "draw_bbox"
    CATEGORY = "luy/图片处理"

    def draw_bbox(self, image: Any, bbox: str) -> tuple[torch.Tensor, torch.Tensor]:
        # 解析边界框坐标（增强容错性）
        try:
            bbox = bbox.replace("'", '"').replace(" ", "")
            bbox = bbox[1:-1].lstrip().rstrip() if bbox.startswith('[') and bbox.endswith(']') else bbox.lstrip().rstrip()
            bbox_coords = json.loads(bbox)
            if len(bbox_coords) != 4:
                raise ValueError("边界框必须包含4个值：[x1, y1, x2, y2]")
            x1, y1, x2, y2 = map(int, bbox_coords)
        except (json.JSONDecodeError, ValueError) as e:
            nums = re.findall(r'\d+', bbox)
            if len(nums) >= 4:
                x1, y1, x2, y2 = map(int, nums[:4])
            else:
                raise ValueError(f"边界框格式错误：{str(e)}。请使用[x1,y1,x2,y2]格式")

        # 处理图像格式
        try:
            if isinstance(image, torch.Tensor):
                img_np = image.cpu().numpy()
            else:
                img_np = np.array(image)

            if img_np.ndim == 4:
                img_np = img_np[0]
            elif img_np.ndim != 3:
                raise ValueError(f"不支持的图像维度：{img_np.ndim}，期望3或4维")

            if img_np.dtype == np.float32 or img_np.max() <= 1.0:
                img_np = (img_np * 255).astype(np.uint8)
            elif img_np.dtype != np.uint8:
                img_np = img_np.astype(np.uint8)

            # 获取图片尺寸并计算缩放比例
            img_height, img_width = img_np.shape[0], img_np.shape[1]
            scale_w = img_width / 1000.0
            scale_h = img_height / 1000.0

            # 缩放并修正边界框坐标
            scaled_x1 = int(round(x1 * scale_w))
            scaled_y1 = int(round(y1 * scale_h))
            scaled_x2 = int(round(x2 * scale_w))
            scaled_y2 = int(round(y2 * scale_h))

            # 确保坐标有效（防止越界和顺序错误）
            scaled_x1 = max(0, min(scaled_x1, img_width))
            scaled_y1 = max(0, min(scaled_y1, img_height))
            scaled_x2 = max(0, min(scaled_x2, img_width))
            scaled_y2 = max(0, min(scaled_y2, img_height))
            scaled_x1, scaled_x2 = min(scaled_x1, scaled_x2), max(scaled_x1, scaled_x2)
            scaled_y1, scaled_y2 = min(scaled_y1, scaled_y2), max(scaled_y1, scaled_y2)

            # 转换为PIL图像（保留原始图像用于裁切）
            pil_img_original = Image.fromarray(img_np)

            # 绘制线框图（单独处理，不影响原始图像）
            pil_img_with_bbox = pil_img_original.copy()
            draw = ImageDraw.Draw(pil_img_with_bbox)
            line_width = max(1, min(5, int((img_height + img_width) // 200)))
            draw.rectangle([(scaled_x1, scaled_y1), (scaled_x2, scaled_y2)],
                          outline="red", width=line_width)

            # 直接用原始图像裁切（无红线）
            cropped_img = pil_img_original.crop((scaled_x1, scaled_y1, scaled_x2, scaled_y2))

        except Exception as e:
            raise TypeError(f"图像处理失败：{str(e)}")

        # 转换线框图为标准格式（保持与输入图像相同设备）
        bbox_img_np = np.array(pil_img_with_bbox).astype(np.float32) / 255.0
        bbox_tensor = torch.from_numpy(bbox_img_np).unsqueeze(0).to(image.device if isinstance(image, torch.Tensor) else torch.device("cpu"))

        # 转换裁切图为标准格式（保持与输入图像相同设备）
        cropped_img_np = np.array(cropped_img).astype(np.float32) / 255.0
        cropped_tensor = torch.from_numpy(cropped_img_np).unsqueeze(0).to(image.device if isinstance(image, torch.Tensor) else torch.device("cpu"))

        return (bbox_tensor, cropped_tensor)